"""Immutable job snapshot verification and in-memory materialization."""

from __future__ import annotations

import hashlib
import hmac
import math
import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.exceptions import DefinitionError
from apiscope.core.provenance import canonical_fingerprint
from apiscope.definitions.collection import TestCollection, parse_collection
from apiscope.definitions.data_loader import MAX_DATA_ROWS, parse_data_rows_content
from apiscope.definitions.yaml_loader import parse_test_definition
from apiscope.trust.mutation_proxy import (
    MAX_CANDIDATES as ENGINE_MAX_MUTATION_CANDIDATES,
)
from apiscope_agent.models import JobClaimSnapshot, SnapshotIntegrityError

_MAX_SNAPSHOT_YAML_BYTES = 4 * 1024 * 1024
VIRTUAL_SNAPSHOT_ROOT = Path("__apiscope_snapshot__")
_VIRTUAL_ROOT = VIRTUAL_SNAPSHOT_ROOT


@dataclass(frozen=True)
class PreparedJob:
    """Verified, immutable in-memory job execution plan."""

    job_id: str
    attempt_id: str
    job_type: str
    snapshot_sha256: str
    execution_target_origin: str | None
    safety_policy: str
    environment_snapshot: dict[str, Any] | None
    collection: TestCollection
    data_rows: list[dict[str, Any]] | None = None
    module: str | None = None
    tags: list[str] | None = None
    timeout_seconds: float = 300.0
    max_candidates: int = ENGINE_MAX_MUTATION_CANDIDATES
    source_fingerprints: dict[str, str] = field(default_factory=dict)
    environment_fingerprint: str | None = None
    selection_fingerprint: str | None = None


def _safe_rel_key(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise SnapshotIntegrityError(
            "Snapshot file reference must be a non-empty string."
        )
    clean = ref.strip().replace("\\", "/")
    parts = clean.split("/")
    if "\x00" in clean or clean.startswith("/") or ":" in parts[0] or ".." in parts:
        raise SnapshotIntegrityError(f"Unsafe snapshot path reference '{ref}'.")
    normalized = posixpath.normpath(clean)
    if normalized in {"", "."} or normalized.startswith("../") or normalized == "..":
        raise SnapshotIntegrityError(f"Unsafe snapshot path reference '{ref}'.")
    return normalized


def _safe_yaml_dict(content: str, label: str) -> dict[str, Any]:
    if not isinstance(content, str):
        raise SnapshotIntegrityError(f"{label} must be a YAML string.")
    if len(content.encode("utf-8")) > _MAX_SNAPSHOT_YAML_BYTES:
        raise SnapshotIntegrityError(f"{label} exceeds maximum snapshot byte limit.")
    try:
        parsed = yaml.safe_load(content.lstrip("\ufeff"))
    except Exception as exc:
        raise SnapshotIntegrityError(f"Malformed YAML in {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SnapshotIntegrityError(f"{label} must decode to a mapping.")
    return parsed


def _collection_from_snapshot(inputs: dict[str, Any]) -> TestCollection:
    """Materialize a TestCollection purely from snapshot bytes/dicts (never disk)."""
    if "collection" in inputs and isinstance(inputs["collection"], dict):
        raw_coll = dict(inputs["collection"])
        raw_coll.pop("test_files", None)
        coll = parse_collection(raw_coll, load_tests=False)
        coll.test_files = []
        return coll

    if "compiled_collection" in inputs and isinstance(
        inputs["compiled_collection"], dict
    ):
        raw_coll = dict(inputs["compiled_collection"])
        raw_coll.pop("test_files", None)
        coll = parse_collection(raw_coll, load_tests=False)
        coll.test_files = []
        return coll

    yaml_text = inputs.get("compiled_suite_yaml") or inputs.get("suite_content")
    if not isinstance(yaml_text, str):
        raise SnapshotIntegrityError(
            "Snapshot is missing frozen suite/collection content."
        )

    data = _safe_yaml_dict(yaml_text, "suite_content")
    suite_path_str = _safe_rel_key(str(inputs.get("suite_path") or "suite.yaml"))
    virtual_suite_path = _VIRTUAL_ROOT / suite_path_str

    raw_files = inputs.get("files") or {}
    if not isinstance(raw_files, dict):
        raise SnapshotIntegrityError("Snapshot 'files' must be a mapping.")
    normalized_files: dict[str, str] = {}
    for k, v in raw_files.items():
        rel = _safe_rel_key(str(k))
        if not isinstance(v, str):
            raise SnapshotIntegrityError(
                f"Snapshot file '{rel}' content must be a string."
            )
        normalized_files[rel] = v

    # Verify raw file byte hashes if provided
    file_hashes = inputs.get("file_hashes")
    if isinstance(file_hashes, dict):
        for rel, expected_hash in file_hashes.items():
            clean_rel = _safe_rel_key(str(rel))
            content = normalized_files.get(clean_rel)
            if content is None and clean_rel == suite_path_str:
                content = yaml_text
            if content is None:
                raise SnapshotIntegrityError(
                    f"Snapshot missing hashed file '{clean_rel}'."
                )
            actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if not isinstance(expected_hash, str) or not hmac.compare_digest(
                actual_hash, expected_hash
            ):
                raise SnapshotIntegrityError(
                    f"Snapshot file hash mismatch for '{clean_rel}'."
                )

    if "tests" in data:
        coll = parse_collection(
            data,
            file_path=virtual_suite_path,
            base_dir=virtual_suite_path.parent,
            load_tests=False,
        )
        loaded = list(coll.tests)
        loaded_names = {t.name for t in loaded}
        base_rel = Path(suite_path_str).parent
        for ref in coll.test_files:
            ref_clean = _safe_rel_key(ref)
            candidate_rel = (
                posixpath.normpath((base_rel / ref_clean).as_posix())
                if str(base_rel) != "."
                else ref_clean
            )
            content = normalized_files.get(candidate_rel)
            if content is None:
                content = normalized_files.get(ref_clean)
            if content is None:
                raise SnapshotIntegrityError(
                    f"Referenced test file '{ref_clean}' missing from immutable snapshot."
                )
            test_data = _safe_yaml_dict(content, f"referenced test '{ref_clean}'")
            test_def = parse_test_definition(
                test_data, file_path=_VIRTUAL_ROOT / candidate_rel
            )
            if test_def.name not in loaded_names:
                loaded.append(test_def)
                loaded_names.add(test_def.name)
        coll.tests = loaded
        coll.test_files = []
        return coll

    if "request" in data:
        test_def = parse_test_definition(data, file_path=virtual_suite_path)
        return TestCollection(
            name=test_def.name,
            module=test_def.module,
            tags=list(test_def.tags),
            tests=[test_def],
            base_dir=_VIRTUAL_ROOT,
            file_path=virtual_suite_path,
        )

    raise SnapshotIntegrityError("Snapshot YAML must contain 'tests' or 'request'.")


def _parse_manual_lab_snapshot(inputs: dict[str, Any]) -> tuple[TestCollection, float]:
    raw_def = inputs.get("definition")
    if not isinstance(raw_def, dict):
        raise SnapshotIntegrityError(
            "manual_lab snapshot missing 'definition' mapping."
        )

    definition_data = dict(raw_def)
    forbidden = {"source", "status", "file_path"}.intersection(definition_data)
    allowed_definition = {"name", "module", "request", "tags", "extract", "assertions"}
    if forbidden or (set(definition_data) - allowed_definition):
        raise SnapshotIntegrityError(
            "manual_lab definition contains disallowed fields."
        )

    req = definition_data.get("request")
    allowed_request = {
        "method",
        "url",
        "headers",
        "params",
        "body",
        "body_type",
        "timeout",
        "max_retries",
        "follow_redirects",
        "retry_non_idempotent",
        "auth",
    }
    if not isinstance(req, dict) or (set(req) - allowed_request):
        raise SnapshotIntegrityError("manual_lab request contains disallowed fields.")

    req_copy = dict(req)
    timeout = req_copy.get("timeout", 30.0)
    retries = req_copy.get("max_retries", 0)
    if timeout is None:
        timeout = 30.0
        req_copy["timeout"] = timeout
    if retries is None:
        retries = 0
        req_copy["max_retries"] = retries

    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not (0 < timeout <= 60)
    ):
        raise SnapshotIntegrityError("manual_lab request timeout must be in (0, 60].")
    if (
        type(retries) is not int
        or not (0 <= retries <= 3)
        or timeout * (retries + 1) > 60
    ):
        raise SnapshotIntegrityError("manual_lab retry budget exceeds 60s limit.")

    auth = req_copy.get("auth")
    if auth is not None:
        if not isinstance(auth, dict):
            raise SnapshotIntegrityError("manual_lab auth must be a mapping.")
        auth_type = auth.get("type")
        auth_fields = {
            "bearer": {"type", "token"},
            "basic": {"type", "username", "password"},
            "api_key": {"type", "name", "location", "value"},
        }
        if auth_type not in auth_fields or set(auth) != auth_fields[auth_type]:
            raise SnapshotIntegrityError("manual_lab auth contains invalid fields.")

    definition_data["request"] = req_copy
    definition_data["source"] = "handwritten"
    definition_data["status"] = "approved"
    try:
        definition = parse_test_definition(definition_data)
    except DefinitionError as exc:
        raise SnapshotIntegrityError(f"Invalid manual_lab definition: {exc}") from exc

    if definition.assertions and AssertionEngine().validate_rules(
        definition.assertions
    ):
        raise SnapshotIntegrityError(
            "manual_lab definition has invalid assertion rules."
        )

    coll = TestCollection(
        name="Manual Lab",
        module=definition.module,
        tests=[definition],
    )
    return coll, min(float(timeout) * (retries + 1) + 5.0, 60.0)


def verify_and_prepare_job(claim: JobClaimSnapshot) -> PreparedJob:
    """Verify snapshot_sha256 and parse immutable job inputs without disk/AI calls."""
    inputs = claim.inputs_snapshot
    if not isinstance(inputs, dict) or not inputs:
        raise SnapshotIntegrityError("Claimed job is missing inputs_snapshot.")

    computed_sha = canonical_fingerprint(inputs)
    if not hmac.compare_digest(computed_sha, claim.snapshot_sha256):
        raise SnapshotIntegrityError(
            "Snapshot SHA-256 verification failed; refusing execution."
        )

    # Verify outer claim envelope agrees with hashed inputs_snapshot fields if duplicated.
    if (
        "job_type" in inputs
        and inputs["job_type"] is not None
        and inputs["job_type"] != claim.job_type
    ):
        raise SnapshotIntegrityError("Snapshot job_type mismatch with claim envelope.")

    exec_origin = inputs.get("execution_target_origin")
    if (
        claim.execution_target_origin is not None
        and exec_origin is not None
        and claim.execution_target_origin != exec_origin
    ):
        raise SnapshotIntegrityError(
            "Snapshot execution_target_origin mismatch with claim envelope."
        )
    effective_origin = (
        exec_origin if exec_origin is not None else claim.execution_target_origin
    )

    snap_policy = inputs.get("safety_policy")
    if (
        claim.safety_policy is not None
        and snap_policy is not None
        and claim.safety_policy != snap_policy
    ):
        raise SnapshotIntegrityError(
            "Snapshot safety_policy mismatch with claim envelope."
        )
    effective_policy = str(
        snap_policy if snap_policy is not None else (claim.safety_policy or "READ_ONLY")
    )

    env_snap = inputs.get("environment_snapshot")
    if (
        claim.environment_snapshot is not None
        and env_snap is not None
        and claim.environment_snapshot != env_snap
    ):
        raise SnapshotIntegrityError(
            "Snapshot environment_snapshot mismatch with claim envelope."
        )
    effective_env_snap = (
        env_snap if env_snap is not None else claim.environment_snapshot
    )

    # Parse data rows purely from snapshot if present
    data_rows: list[dict[str, Any]] | None = None
    if inputs.get("data_rows") is not None:
        raw_rows = inputs["data_rows"]
        if (
            not isinstance(raw_rows, list)
            or not raw_rows
            or len(raw_rows) > MAX_DATA_ROWS
        ):
            raise SnapshotIntegrityError(
                "Snapshot data_rows must be a bounded non-empty list."
            )
        if not all(isinstance(r, dict) for r in raw_rows):
            raise SnapshotIntegrityError("Snapshot data_rows entries must be mappings.")
        data_rows = [dict(r) for r in raw_rows]
    elif inputs.get("data_content") is not None:
        data_content = inputs["data_content"]
        data_fmt = str(inputs.get("data_format") or ".json").lower()
        if not isinstance(data_content, str):
            raise SnapshotIntegrityError("Snapshot data_content must be a string.")
        try:
            data_rows = parse_data_rows_content(data_content, data_fmt, "snapshot_data")
        except DefinitionError as exc:
            raise SnapshotIntegrityError(
                f"Invalid snapshot data_content: {exc}"
            ) from exc

    module = inputs.get("module")
    if module is not None:
        module = str(module)
    raw_tags = inputs.get("tags")
    tags: list[str] | None = None
    if raw_tags is not None:
        if not isinstance(raw_tags, list) or not all(
            isinstance(t, str) for t in raw_tags
        ):
            raise SnapshotIntegrityError("Snapshot tags must be a list of strings.")
        tags = list(raw_tags)

    timeout_raw = inputs.get("timeout_seconds", 300.0)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, (int, float))
        or not math.isfinite(timeout_raw)
        or not (5.0 <= float(timeout_raw) <= 900.0)
    ):
        raise SnapshotIntegrityError(
            "Snapshot timeout_seconds must be within [5, 900]."
        )
    timeout_seconds = float(timeout_raw)

    max_candidates = ENGINE_MAX_MUTATION_CANDIDATES
    if claim.job_type == "manual_lab":
        collection, lab_timeout = _parse_manual_lab_snapshot(inputs)
        timeout_seconds = min(timeout_seconds, lab_timeout)
    elif claim.job_type == "mutation_campaign":
        raw_mc = inputs.get("max_candidates", ENGINE_MAX_MUTATION_CANDIDATES)
        if type(raw_mc) is not int or not (1 <= raw_mc <= 200):
            raise SnapshotIntegrityError(
                "mutation_campaign max_candidates must be an integer in [1, 200]."
            )
        max_candidates = min(raw_mc, ENGINE_MAX_MUTATION_CANDIDATES)
        if timeout_seconds < 10.0:
            raise SnapshotIntegrityError(
                "mutation_campaign timeout_seconds must be >= 10."
            )
        collection = _collection_from_snapshot(inputs)
    else:
        # suite_run or contextual_suite (already compiled server-side)
        collection = _collection_from_snapshot(inputs)

    raw_src_fp = inputs.get("source_fingerprints")
    source_fingerprints: dict[str, str] = {}
    if isinstance(raw_src_fp, dict):
        source_fingerprints = {
            str(k): str(v)
            for k, v in raw_src_fp.items()
            if isinstance(k, str) and isinstance(v, str)
        }

    env_fp = inputs.get("environment_fingerprint")
    if env_fp is None and isinstance(effective_env_snap, dict):
        env_fp = effective_env_snap.get("environment_fingerprint")
    sel_fp = inputs.get("selection_fingerprint")

    return PreparedJob(
        job_id=claim.job_id,
        attempt_id=claim.attempt_id,
        job_type=claim.job_type,
        snapshot_sha256=claim.snapshot_sha256,
        execution_target_origin=effective_origin,
        safety_policy=effective_policy,
        environment_snapshot=effective_env_snap,
        collection=collection,
        data_rows=data_rows,
        module=module,
        tags=tags,
        timeout_seconds=timeout_seconds,
        max_candidates=max_candidates,
        source_fingerprints=source_fingerprints,
        environment_fingerprint=str(env_fp) if isinstance(env_fp, str) else None,
        selection_fingerprint=str(sel_fp) if isinstance(sel_fp, str) else None,
    )
