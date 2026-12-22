"""Cloud B2 project job management, immutable snapshots, runner protocol, and bounded result ingestion."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import threading
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from apiscope.compiler.service import TestPlanCompiler
from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.exceptions import (
    DefinitionError,
    ExecutionSafetyError,
    PathTraversalError,
)
from apiscope.core.logging_config import (
    REDACTED_HEADER_VALUE,
    is_sensitive_header_name,
    redact_sensitive_text,
)
from apiscope.core.provenance import canonical_fingerprint
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.core.safety import PRODUCTION_ENVIRONMENTS, authorize_execution_policy
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    TERMINAL_JOB_STATUSES,
    CloudRepository,
    JobNotFoundError,
    JobPayloadError,
    JobPersistenceError,
    JobQueueFullError,
    JobRecord,
    JobRepository,
    JobStateConflictError,
    PlanningApprovalRepository,
    _validate_mutation_report_shape,
    validate_target_navigation,
)
from apiscope.definitions.environment import parse_secret_reference
from apiscope.definitions.yaml_loader import parse_test_definition
from apiscope.generators.service import dump_tests_to_yaml
from apiscope.jobs.mutation_inputs import load_mutation_inputs
from apiscope.planning.approval_service import (
    ApprovalError,
    PlanningApprovalService,
    StalePlanError,
)
from apiscope.web.cloud_public import (
    PublicExecutionConfig,
    _collection_from_public_snapshot,
    authorize_public_project_execution,
)
from apiscope.web.suite_workspace import _lock as file_lock
from apiscope.web.suite_workspace import _safe_ref as safe_suite_ref

MAX_GLOBAL_ACTIVE_LEASES = 4
MAX_USER_ACTIVE_LEASES = 2
MAX_PROJECT_ACTIVE_LEASES = 2
MAX_RUNNER_ACTIVE_LEASES = 1
MAX_USER_QUEUED_JOBS = 20
MAX_PROJECT_QUEUED_JOBS = 20
LEASE_TTL_SECONDS = 60
HEARTBEAT_INTERVAL_SECONDS = 15
POLL_BASE_INTERVAL_S = 2
POLL_MAX_INTERVAL_S = 15
POLL_JITTER_RATIO = 0.2
MAX_CASES_PER_RUN = 2000
MAX_ENV_BYTES = 256 * 1024

_FORBIDDEN_RESULT_KEYS = frozenset(
    {
        "response_body",
        "raw_body",
        "raw_response",
        "replay_capture",
        "captures",
        "exchanges",
    }
)
_SECRET_VAR_TERMS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "passwd",
    "credential",
)
_UNREDACTED_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:bearer|basic)\s+(?!\*\*\*(?:\s|$))\S+"),
    re.compile(r"(?i)https?://[^:\s/]+:(?!\*\*\*@)[^@\s/]+@"),
    re.compile(
        r"""(?i)\b(?:password|secret|token|api[_-]?key|apikey)\s*[:=]\s*['"]?(?!\*\*\*['"]?(?:\s|$))[^\s,'"&]+"""
    ),
    re.compile(r"\b(?:asr_|agp_)[A-Za-z0-9_-]{12,}"),
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_ENV_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_VALID_CASE_STATUSES = frozenset({s.value for s in CaseStatus})


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def parse_strict_json_bytes(raw: bytes) -> Any:
    """Parse JSON bytes rejecting NaN, Infinity, and -Infinity."""

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"Non-finite JSON constant: {token}")

    return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)


def _contains_unredacted_secret(text: str) -> bool:
    if any(pat.search(text) for pat in _UNREDACTED_SECRET_PATTERNS):
        return True
    cleaned = text.replace("***", "SAFE_MASK")
    return redact_sensitive_text(cleaned) != cleaned


_STRUCTURAL_KEY_MAP_PATHS = frozenset(
    {
        ("run", "source_fingerprints"),
        ("mutation", "report", "targets"),
    }
)


def _validate_evidence_tree(
    value: Any,
    *,
    max_depth: int = 16,
    max_nodes: int = 4000,
) -> None:
    """Bounded recursive check rejecting nested raw captures, non-finite numbers, and unredacted secrets."""
    stack: list[tuple[Any, int, bool, tuple[str, ...]]] = [(value, 0, False, ())]
    visited = 0
    while stack:
        node, depth, in_secret_ctx, path = stack.pop()
        visited += 1
        if depth > max_depth or visited > max_nodes:
            raise HTTPException(422, detail={"code": "invalid_request"})
        if node is None or isinstance(node, bool | int):
            continue
        if isinstance(node, float):
            if not math.isfinite(node):
                raise HTTPException(422, detail={"code": "invalid_request"})
            continue
        if isinstance(node, str):
            if _contains_unredacted_secret(node):
                raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
            if in_secret_ctx and node and node != REDACTED_HEADER_VALUE:
                raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
            continue
        if isinstance(node, list):
            for item in node:
                stack.append((item, depth + 1, in_secret_ctx, path))
            continue
        if isinstance(node, dict):
            skip_key_secret_ctx = path in _STRUCTURAL_KEY_MAP_PATHS
            for k, v in node.items():
                if not isinstance(k, str) or len(k) > 256 or _has_control_chars(k):
                    raise HTTPException(422, detail={"code": "invalid_request"})
                if k.casefold() in _FORBIDDEN_RESULT_KEYS:
                    raise HTTPException(422, detail={"code": "raw_body_forbidden"})
                if _contains_unredacted_secret(k):
                    raise HTTPException(
                        422, detail={"code": "sensitive_evidence_rejected"}
                    )
                child_secret = in_secret_ctx or (
                    not skip_key_secret_ctx
                    and (is_sensitive_header_name(k) or _is_secret_var_name(k))
                )
                stack.append((v, depth + 1, child_secret, (*path, k)))
            continue
        raise HTTPException(422, detail={"code": "invalid_request"})


def _is_secret_var_name(name: str) -> bool:
    low = name.casefold()
    return any(term in low for term in _SECRET_VAR_TERMS)


def _valid_uuid(value: str) -> bool:
    try:
        UUID(value)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _normalize_target_origin(raw_origin: str | None) -> str | None:
    if raw_origin is None:
        return None
    parsed = urllib.parse.urlsplit(raw_origin.strip())
    scheme = parsed.scheme.casefold()
    hostname = (parsed.hostname or "").casefold()
    if scheme not in {"http", "https"} or not hostname:
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_part}:{port}"


class SuiteJobEnqueueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    suite_path: StrictStr | None = Field(default=None, min_length=1, max_length=240)
    plan_id: StrictStr | None = Field(default=None, min_length=1, max_length=100)
    expected_plan_hash: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    environment_name: StrictStr | None = Field(
        default=None, min_length=1, max_length=100
    )
    module: StrictStr | None = Field(default=None, max_length=200)
    tags: list[StrictStr] | None = Field(default=None, max_length=100)
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False
    timeout_seconds: StrictInt = Field(default=300, ge=5, le=900)

    @model_validator(mode="after")
    def validate_mode_xor(self) -> SuiteJobEnqueueRequest:
        if (self.suite_path is None) == (self.plan_id is None):
            raise ValueError("Provide exactly one of suite_path or plan_id")
        if self.plan_id is not None and self.expected_plan_hash is None:
            raise ValueError("expected_plan_hash is required with plan_id")
        if self.suite_path is not None and self.expected_plan_hash is not None:
            raise ValueError("expected_plan_hash is only valid with plan_id")
        if self.module is not None and _has_control_chars(self.module):
            raise ValueError("Invalid module")
        if self.tags is not None and any(
            not t.strip() or len(t.encode("utf-8")) > 128 or _has_control_chars(t)
            for t in self.tags
        ):
            raise ValueError("Invalid tags")
        return self


class ManualLabJobEnqueueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    definition: dict[str, Any]
    environment_name: StrictStr | None = Field(
        default=None, min_length=1, max_length=100
    )
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False


class MutationJobEnqueueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    suite_path: StrictStr = Field(min_length=1, max_length=240)
    environment_name: StrictStr | None = Field(
        default=None, min_length=1, max_length=100
    )
    module: StrictStr | None = Field(default=None, max_length=200)
    tags: list[StrictStr] | None = Field(default=None, max_length=100)
    max_candidates: StrictInt = Field(default=100, ge=1, le=200)
    timeout_seconds: StrictInt = Field(default=300, ge=10, le=900)
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False

    @model_validator(mode="after")
    def validate_filters(self) -> MutationJobEnqueueRequest:
        if self.module is not None and _has_control_chars(self.module):
            raise ValueError("Invalid module")
        if self.tags is not None and any(
            not t.strip() or len(t.encode("utf-8")) > 128 or _has_control_chars(t)
            for t in self.tags
        ):
            raise ValueError("Invalid tags")
        return self


class RunnerClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agent_version: StrictStr = Field(min_length=1, max_length=64)


class RunnerHeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    attempt_id: StrictStr = Field(min_length=1, max_length=128)


class RunnerProgressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    attempt_id: StrictStr = Field(min_length=1, max_length=128)
    seq: StrictInt = Field(ge=1)
    current: StrictInt = Field(ge=0)
    total: StrictInt | None = Field(default=None, ge=0)
    stage: StrictStr = Field(min_length=1, max_length=64)
    message: StrictStr = Field(max_length=240)


def _load_project_env_snapshot(
    workspace: Path, environment_name: str | None
) -> tuple[dict[str, Any] | None, str | None, str, bool]:
    if environment_name is None:
        return None, None, "local", False
    clean_name = environment_name.strip()
    if not _SAFE_ENV_RE.fullmatch(clean_name):
        raise HTTPException(422, detail={"code": "invalid_environment"})
    is_prod = clean_name.casefold() in PRODUCTION_ENVIRONMENTS
    env_file = workspace / "environments" / f"{clean_name}.json"
    refs: dict[str, str] = {}
    if env_file.is_symlink():
        raise HTTPException(422, detail={"code": "invalid_environment"})
    if env_file.is_file():
        try:
            if env_file.stat().st_size > MAX_ENV_BYTES:
                raise ValueError("too_large")
            loaded = json.loads(env_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or not isinstance(
                loaded.get("secret_references"), dict
            ):
                raise ValueError("invalid_shape")
            for k, v in loaded["secret_references"].items():
                if (
                    not isinstance(k, str)
                    or not isinstance(v, str)
                    or parse_secret_reference(v) is None
                ):
                    raise ValueError("invalid_secretref")
                refs[k] = v
        except Exception:
            raise HTTPException(422, detail={"code": "invalid_environment"}) from None
    env_fp = canonical_fingerprint({"name": clean_name, "secret_references": refs})
    snapshot = {
        "name": clean_name,
        "is_production": is_prod,
        "secret_references": refs,
        "environment_fingerprint": env_fp,
    }
    return snapshot, env_fp, clean_name, is_prod


def _authorize_cloud_safety(
    *,
    allow_mutation: bool,
    confirm_isolated_env: bool,
    environment_name: str,
    is_prod: bool,
    server_env: str,
) -> str:
    server_allow = os.getenv(
        "APISCOPE_CLOUD_ALLOW_MUTATIONS", "true"
    ).strip().casefold() not in {"false", "0", "no"}
    try:
        policy = authorize_execution_policy(
            server_allow_mutation=server_allow,
            request_allow_mutation=allow_mutation,
            confirm_isolated_env=confirm_isolated_env,
            environment_name=environment_name,
            environment_is_production=is_prod,
            server_environment_name=server_env,
        )
    except ExecutionSafetyError:
        raise HTTPException(403, detail={"code": "mutation_not_authorized"}) from None
    if policy.mode.value == "PERMIT_ALL":
        raise HTTPException(422, detail={"code": "invalid_request"})
    return policy.mode.value


def _read_suite_snapshot_fields(
    workspace: Path, suite_path: str
) -> tuple[str, str, dict[str, str], dict[str, str], dict[str, str]]:
    resolved_suite = safe_suite_ref(
        workspace,
        suite_path,
        writing=False,
        forbidden_dirs={"plans"},
        forbidden_files={"profile.yaml", "profile.yml"},
    )
    if resolved_suite.is_symlink():
        raise HTTPException(422, detail={"code": "invalid_workspace_reference"})
    if not resolved_suite.is_file():
        raise HTTPException(404, detail={"code": "suite_not_found"})
    try:
        inputs = load_mutation_inputs(workspace, suite_path, None, None)
    except PathTraversalError:
        raise HTTPException(
            422, detail={"code": "invalid_workspace_reference"}
        ) from None
    except DefinitionError:
        raise HTTPException(422, detail={"code": "invalid_suite"}) from None

    if not inputs.collection.tests:
        raise HTTPException(422, detail={"code": "empty_test_selection"})

    root = workspace.resolve()
    suite_rel = resolved_suite.resolve().relative_to(root).as_posix()
    suite_content = ""
    extra_files: dict[str, str] = {}
    file_hashes: dict[str, str] = {}
    for rel in inputs.manifest:
        raw_text = (root / rel).read_bytes().decode("utf-8-sig")
        file_hashes[rel] = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        if rel == suite_rel:
            suite_content = raw_text
        else:
            extra_files[rel] = raw_text
    return suite_rel, suite_content, extra_files, file_hashes, dict(inputs.manifest)


def _validate_manual_definition(raw_def: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw_def, dict):
        raise HTTPException(422, detail={"code": "invalid_request"})
    definition_data = dict(raw_def)
    forbidden = {"source", "status", "file_path"}.intersection(definition_data)
    allowed_def = {"name", "module", "request", "tags", "extract", "assertions"}
    if forbidden or (set(definition_data) - allowed_def):
        raise HTTPException(422, detail={"code": "invalid_request"})
    req = definition_data.get("request")
    allowed_req = {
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
    if not isinstance(req, dict) or (set(req) - allowed_req):
        raise HTTPException(422, detail={"code": "invalid_request"})
    req_copy = dict(req)
    raw_timeout = req_copy.get("timeout")
    timeout = 30.0 if raw_timeout is None else raw_timeout
    raw_retries = req_copy.get("max_retries")
    retries = 0 if raw_retries is None else raw_retries
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not (0 < timeout <= 60)
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})
    if (
        type(retries) is not int
        or not (0 <= retries <= 3)
        or timeout * (retries + 1) > 60
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})
    req_copy["timeout"] = float(timeout)
    req_copy["max_retries"] = retries
    auth = req_copy.get("auth")
    if auth is not None:
        if not isinstance(auth, dict):
            raise HTTPException(422, detail={"code": "invalid_request"})
        auth_type = auth.get("type")
        auth_fields = {
            "bearer": {"type", "token"},
            "basic": {"type", "username", "password"},
            "api_key": {"type", "name", "location", "value"},
        }
        if auth_type not in auth_fields or set(auth) != auth_fields[auth_type]:
            raise HTTPException(422, detail={"code": "invalid_request"})
    clean_def = dict(definition_data)
    clean_def["request"] = req_copy
    parse_payload = {**clean_def, "source": "handwritten", "status": "approved"}
    try:
        parsed = parse_test_definition(parse_payload)
    except DefinitionError:
        raise HTTPException(422, detail={"code": "invalid_request"}) from None
    if parsed.assertions and AssertionEngine().validate_rules(parsed.assertions):
        raise HTTPException(422, detail={"code": "invalid_request"})
    return clean_def


def _validate_sanitized_submission(
    raw: Any, *, expected_job_type: str
) -> tuple[dict[str, Any], RunResult | None, dict[str, Any] | None, dict[str, Any]]:
    """Validate §7 JobResultSubmission strictly; reject raw captures, bodies, and credentials."""
    if not isinstance(raw, dict):
        raise HTTPException(422, detail={"code": "invalid_request"})
    allowed_top = {
        "attempt_id",
        "idempotency_key",
        "snapshot_sha256",
        "terminal_status",
        "error_code",
        "error_message",
        "evidence_omitted",
        "omitted_evidence_reasons",
        "run",
        "mutation",
    }
    if _FORBIDDEN_RESULT_KEYS.intersection(raw):
        raise HTTPException(422, detail={"code": "raw_body_forbidden"})
    if set(raw) - allowed_top:
        raise HTTPException(422, detail={"code": "invalid_request"})
    _validate_evidence_tree(raw)

    attempt_id = raw.get("attempt_id")
    idem_key = raw.get("idempotency_key")
    snap_sha = raw.get("snapshot_sha256")
    terminal = raw.get("terminal_status")
    err_code = raw.get("error_code")
    err_msg = raw.get("error_message")
    evidence_omitted = raw.get("evidence_omitted")
    reasons = raw.get("omitted_evidence_reasons")

    if (
        not isinstance(attempt_id, str)
        or not _valid_uuid(attempt_id)
        or not isinstance(idem_key, str)
        or not idem_key
        or len(idem_key) > 256
        or not isinstance(snap_sha, str)
        or not re.fullmatch(r"[0-9a-f]{64}", snap_sha)
        or terminal not in TERMINAL_JOB_STATUSES
        or type(evidence_omitted) is not bool
        or not isinstance(reasons, list)
        or len(reasons) > 32
        or any(
            not isinstance(r, str) or not r or len(r) > 128 or _has_control_chars(r)
            for r in reasons
        )
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    if err_code is not None and (
        not isinstance(err_code, str)
        or not err_code.strip()
        or len(err_code) > 64
        or _has_control_chars(err_code)
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    if err_msg is not None:
        if not isinstance(err_msg, str) or len(err_msg.encode("utf-8")) > 2048:
            raise HTTPException(422, detail={"code": "invalid_request"})
        if _contains_unredacted_secret(err_msg):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})

    run_raw = raw.get("run")
    mut_raw = raw.get("mutation")
    run_obj: RunResult | None = None
    summary: dict[str, Any] = {
        "result_origin": "runner_reported",
        "evidence_omitted": evidence_omitted,
        "omitted_evidence_reasons": list(reasons),
    }

    if run_raw is not None:
        run_obj = _validate_and_build_run(run_raw)
        summary.update(
            {
                "run_id": run_obj.run_id,
                "environment_name": run_obj.environment_name,
                "total_tests": run_obj.total_tests,
                "passed_tests": run_obj.passed_tests,
                "failed_tests": run_obj.failed_tests,
                "error_tests": run_obj.error_tests,
                "skipped_tests": run_obj.skipped_tests,
                "blocked_tests": run_obj.blocked_tests,
                "has_warnings": run_obj.has_warnings,
                "all_passed": (
                    run_obj.failed_tests == 0
                    and run_obj.error_tests == 0
                    and run_obj.blocked_tests == 0
                ),
                "duration_ms": run_obj.duration_ms,
            }
        )

    mut_data: dict[str, Any] | None = None
    if mut_raw is not None:
        if expected_job_type != "mutation_campaign":
            raise HTTPException(422, detail={"code": "invalid_request"})
        if not isinstance(mut_raw, dict) or _FORBIDDEN_RESULT_KEYS.intersection(
            mut_raw
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})
        report_id = mut_raw.get("report_id")
        report = mut_raw.get("report")
        res_sum = mut_raw.get("result_summary")
        nav_raw = mut_raw.get("target_navigation")
        if (
            not isinstance(report_id, str)
            or not _valid_uuid(report_id)
            or not isinstance(report, dict)
            or not isinstance(res_sum, dict)
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})
        try:
            _validate_mutation_report_shape(report)
            validated_nav = validate_target_navigation(nav_raw)
        except (JobPayloadError, ValueError):
            raise HTTPException(422, detail={"code": "invalid_request"}) from None

        if len(
            json.dumps(report, separators=(",", ":")).encode("utf-8")
        ) > 256 * 1024 or (
            validated_nav is not None
            and len(json.dumps(validated_nav, separators=(",", ":")).encode("utf-8"))
            > 256 * 1024
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})

        expected_run_id = run_obj.run_id if run_obj is not None else None
        score = report.get("oracle_kill_score")
        complete = report.get("complete")
        if (
            res_sum.get("mutation_report_id") != report_id
            or res_sum.get("run_id") != expected_run_id
            or res_sum.get("oracle_kill_score") != score
            or res_sum.get("complete") is not complete
            or res_sum.get("candidate_count") != report["candidate_counts"]["generated"]
            or res_sum.get("killed_count") != report["outcome_counts"]["killed"]
            or res_sum.get("survived_count") != report["outcome_counts"]["survived"]
            or res_sum.get("excluded_count")
            != sum(report["outcome_counts"]["excluded"].values())
            or res_sum.get("reason_code") != report.get("campaign_reason")
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})
        mut_data = {
            "report_id": report_id,
            "report": report,
            "result_summary": res_sum,
            "target_navigation": validated_nav,
        }
        summary.update(
            {
                "mutation_report_id": report_id,
                "oracle_kill_score": score,
                "complete": complete,
                "candidate_count": res_sum["candidate_count"],
                "killed_count": res_sum["killed_count"],
                "survived_count": res_sum["survived_count"],
                "excluded_count": res_sum["excluded_count"],
                "reason_code": res_sum.get("reason_code"),
            }
        )

    if terminal == "COMPLETED":
        if run_obj is None:
            raise HTTPException(422, detail={"code": "missing_required_evidence"})
        if expected_job_type == "mutation_campaign" and mut_data is None:
            raise HTTPException(422, detail={"code": "missing_required_evidence"})

    return raw, run_obj, mut_data, summary


def _validate_and_build_run(run_raw: Any) -> RunResult:
    if not isinstance(run_raw, dict):
        raise HTTPException(422, detail={"code": "invalid_request"})
    if _FORBIDDEN_RESULT_KEYS.intersection(run_raw):
        raise HTTPException(422, detail={"code": "raw_body_forbidden"})

    run_id = run_raw.get("run_id")
    if not isinstance(run_id, str) or not _SAFE_ID_RE.fullmatch(run_id):
        raise HTTPException(422, detail={"code": "invalid_request"})

    env_name = run_raw.get("environment_name")
    if env_name is not None and (
        not isinstance(env_name, str)
        or len(env_name) > 100
        or _has_control_chars(env_name)
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    try:
        started_at = datetime.fromisoformat(str(run_raw.get("started_at", "")))
        finished_at = datetime.fromisoformat(str(run_raw.get("finished_at", "")))
    except ValueError:
        raise HTTPException(422, detail={"code": "invalid_request"}) from None

    duration_ms = run_raw.get("duration_ms")
    if (
        isinstance(duration_ms, bool)
        or not isinstance(duration_ms, (int, float))
        or not math.isfinite(duration_ms)
        or duration_ms < 0
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    cases_raw = run_raw.get("cases")
    if not isinstance(cases_raw, list) or len(cases_raw) > MAX_CASES_PER_RUN:
        raise HTTPException(422, detail={"code": "invalid_request"})

    timed_out = run_raw.get("timed_out")
    has_warnings = run_raw.get("has_warnings")
    if type(timed_out) is not bool or type(has_warnings) is not bool:
        raise HTTPException(422, detail={"code": "invalid_request"})

    src_fps = run_raw.get("source_fingerprints")
    if src_fps is not None and (
        not isinstance(src_fps, dict)
        or len(src_fps) > 128
        or any(
            not isinstance(k, str)
            or not isinstance(v, str)
            or not re.fullmatch(r"[0-9a-f]{64}", v)
            for k, v in src_fps.items()
        )
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    for fp_field in ("environment_fingerprint", "selection_fingerprint"):
        fp_val = run_raw.get(fp_field)
        if fp_val is not None and (
            not isinstance(fp_val, str) or not re.fullmatch(r"[0-9a-f]{64}", fp_val)
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})

    cases: list[CaseResult] = []
    for item in cases_raw:
        cases.append(_validate_and_build_case(item))

    passed = sum(1 for c in cases if c.status == CaseStatus.PASSED)
    failed = sum(1 for c in cases if c.status == CaseStatus.FAILED)
    errors = sum(
        1 for c in cases if c.status in {CaseStatus.ERROR, CaseStatus.CLEANUP_FAILED}
    )
    skipped = sum(1 for c in cases if c.status == CaseStatus.SKIPPED)
    blocked = sum(1 for c in cases if c.status == CaseStatus.BLOCKED)

    if (
        run_raw.get("total_tests") != len(cases)
        or run_raw.get("passed_tests") != passed
        or run_raw.get("failed_tests") != failed
        or run_raw.get("error_tests") != errors
        or run_raw.get("skipped_tests") != skipped
        or run_raw.get("blocked_tests") != blocked
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    return RunResult(
        run_id=run_id,
        environment_name=env_name,
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=float(duration_ms),
        total_tests=len(cases),
        passed_tests=passed,
        failed_tests=failed,
        error_tests=errors,
        skipped_tests=skipped,
        blocked_tests=blocked,
        has_warnings=has_warnings,
        timed_out=timed_out,
        results=cases,
        source_fingerprints=dict(src_fps) if src_fps is not None else None,
        environment_fingerprint=run_raw.get("environment_fingerprint"),
        selection_fingerprint=run_raw.get("selection_fingerprint"),
    )


def _validate_headers_map(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, dict) or len(raw_headers) > 100:
        raise HTTPException(422, detail={"code": "invalid_request"})
    out: dict[str, str] = {}
    for k, v in raw_headers.items():
        if (
            not isinstance(k, str)
            or not isinstance(v, str)
            or len(v.encode("utf-8")) > 512
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})
        if is_sensitive_header_name(k):
            if v != REDACTED_HEADER_VALUE:
                raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
        elif _contains_unredacted_secret(v):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
        out[k] = v
    return out


def _validate_and_build_case(raw_case: Any) -> CaseResult:
    if not isinstance(raw_case, dict):
        raise HTTPException(422, detail={"code": "invalid_request"})
    if _FORBIDDEN_RESULT_KEYS.intersection(raw_case):
        raise HTTPException(422, detail={"code": "raw_body_forbidden"})

    status_str = raw_case.get("status")
    if not isinstance(status_str, str) or status_str not in _VALID_CASE_STATUSES:
        raise HTTPException(422, detail={"code": "invalid_request"})
    if (
        type(raw_case.get("verified")) is not bool
        or type(raw_case.get("policy_blocked")) is not bool
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    url = raw_case.get("url")
    if not isinstance(url, str) or len(url) > 2048:
        raise HTTPException(422, detail={"code": "invalid_request"})
    if url:
        try:
            parsed_url = urllib.parse.urlsplit(url)
        except ValueError:
            raise HTTPException(422, detail={"code": "invalid_request"}) from None
        if (
            parsed_url.username is not None
            or parsed_url.password is not None
            or parsed_url.query
            or parsed_url.fragment
        ):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
        if _contains_unredacted_secret(url):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})

    elapsed = raw_case.get("elapsed_ms")
    if elapsed is not None and (
        isinstance(elapsed, bool)
        or not isinstance(elapsed, (int, float))
        or not math.isfinite(elapsed)
        or elapsed < 0
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    req_headers = _validate_headers_map(raw_case.get("request_headers", {}))
    resp_headers = _validate_headers_map(raw_case.get("response_headers", {}))

    extracted = raw_case.get("extracted_variables", {})
    if not isinstance(extracted, dict) or len(extracted) > 200:
        raise HTTPException(422, detail={"code": "invalid_request"})
    for k, v in extracted.items():
        if not isinstance(k, str) or _is_secret_var_name(k):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
        if v is not None and not isinstance(v, (str, int, float, bool)):
            raise HTTPException(422, detail={"code": "invalid_request"})
        if isinstance(v, float) and not math.isfinite(v):
            raise HTTPException(422, detail={"code": "invalid_request"})
        if isinstance(v, str) and (
            len(v.encode("utf-8")) > 512 or _contains_unredacted_secret(v)
        ):
            raise HTTPException(
                422,
                detail={
                    "code": "sensitive_evidence_rejected"
                    if _contains_unredacted_secret(v)
                    else "invalid_request"
                },
            )

    ext_errors = raw_case.get("extraction_errors", [])
    if not isinstance(ext_errors, list) or len(ext_errors) > 100:
        raise HTTPException(422, detail={"code": "invalid_request"})
    for err in ext_errors:
        if not isinstance(err, str) or len(err.encode("utf-8")) > 240:
            raise HTTPException(422, detail={"code": "invalid_request"})
        if _contains_unredacted_secret(err):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})

    assertions_raw = raw_case.get("assertion_results", [])
    if not isinstance(assertions_raw, list) or len(assertions_raw) > 200:
        raise HTTPException(422, detail={"code": "invalid_request"})
    normalized_assertions: list[dict[str, Any]] = []
    for ar in assertions_raw:
        if not isinstance(ar, dict) or _FORBIDDEN_RESULT_KEYS.intersection(ar):
            raise HTTPException(422, detail={"code": "invalid_request"})
        ar_type = ar.get("type")
        msg = ar.get("message", "")
        if (
            not isinstance(ar_type, str)
            or not ar_type
            or len(ar_type) > 64
            or type(ar.get("passed")) is not bool
            or type(ar.get("evaluation_error")) is not bool
            or not isinstance(msg, str)
            or len(msg.encode("utf-8")) > 512
        ):
            raise HTTPException(422, detail={"code": "invalid_request"})
        if _contains_unredacted_secret(msg):
            raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})
        for val_key in ("expected", "actual"):
            val = ar.get(val_key)
            if isinstance(val, str):
                if len(val.encode("utf-8")) > 512:
                    raise HTTPException(422, detail={"code": "invalid_request"})
                if _contains_unredacted_secret(val):
                    raise HTTPException(
                        422, detail={"code": "sensitive_evidence_rejected"}
                    )
        normalized_assertions.append(
            {
                "rule_type": ar_type,
                "assertion_type": ar_type,
                "passed": ar["passed"],
                "expected": ar.get("expected"),
                "actual": ar.get("actual"),
                "message": msg,
                "evaluation_error": ar["evaluation_error"],
            }
        )

    for text_field, max_b in (("error_message", 2048), ("skip_reason", 512)):
        txt = raw_case.get(text_field)
        if txt is not None:
            if not isinstance(txt, str) or len(txt.encode("utf-8")) > max_b:
                raise HTTPException(422, detail={"code": "invalid_request"})
            if _contains_unredacted_secret(txt):
                raise HTTPException(422, detail={"code": "sensitive_evidence_rejected"})

    tags = raw_case.get("tags", [])
    if (
        not isinstance(tags, list)
        or len(tags) > 100
        or not all(isinstance(t, str) for t in tags)
    ):
        raise HTTPException(422, detail={"code": "invalid_request"})

    return CaseResult(
        test_name=str(raw_case.get("test_name") or ""),
        module=str(raw_case.get("module") or "default"),
        tags=list(tags),
        status=CaseStatus(status_str),
        verified=bool(raw_case["verified"]),
        method=str(raw_case.get("method") or "GET"),
        url=url,
        status_code=raw_case.get("status_code"),
        elapsed_ms=float(elapsed) if elapsed is not None else None,
        request_headers=req_headers,
        response_headers=resp_headers,
        assertion_results=normalized_assertions,
        extracted_variables=dict(extracted),
        extraction_errors=list(ext_errors),
        error_message=raw_case.get("error_message"),
        skip_reason=raw_case.get("skip_reason"),
        row_index=raw_case.get("row_index"),
        response_body="",
        correlation_id=str(raw_case.get("correlation_id") or ""),
        dispatch_attempted=raw_case.get("dispatch_attempted"),
        assertion_passed=raw_case.get("assertion_passed"),
        assertion_evaluation_error=raw_case.get("assertion_evaluation_error"),
        policy_blocked=bool(raw_case["policy_blocked"]),
        source_ref=raw_case.get("source_ref"),
        source_fingerprint=raw_case.get("source_fingerprint"),
        parameter_fingerprint=raw_case.get("parameter_fingerprint"),
    )


def serialize_project_job(record: JobRecord) -> dict[str, Any]:
    """Project-safe job status projection (never exposes snapshots or actor IDs)."""
    summary = None
    if record.result_json:
        try:
            parsed = json.loads(record.result_json)
            if isinstance(parsed, dict):
                summary = parsed
        except ValueError:
            summary = None
    return {
        "job_id": record.job_id,
        "job_type": record.job_type,
        "status": record.status,
        "safety_mode": record.safety_mode,
        "progress_current": record.progress_current,
        "progress_total": record.progress_total,
        "progress_message": record.progress_message,
        "cancel_requested": record.cancel_requested,
        "execution_mode": record.execution_mode or "local",
        "result_origin": record.result_origin,
        "outcome_uncertain": record.outcome_uncertain,
        "run_id": record.run_id,
        "mutation_report_id": record.mutation_report_id,
        "result_summary": summary,
        "error_code": record.error_code,
        "error_message": record.error_message,
        "created_at": record.created_at,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
        "updated_at": record.updated_at,
    }


class CloudRunnerCoordinator:
    """Coordinates project job snapshots, runner leases, reconciliation, and ingestion."""

    def __init__(
        self,
        *,
        data_root: Path,
        cloud_repo: CloudRepository,
        server_environment: str,
        public_config: PublicExecutionConfig | None = None,
    ) -> None:
        self.root = data_root
        self.cloud_repo = cloud_repo
        self.server_environment = server_environment
        self.public_config = public_config or PublicExecutionConfig()
        self._claim_lock = threading.Lock()

    def project_workspace(self, project_id: str) -> Path:
        return (self.root / "projects" / project_id).resolve()

    def reconcile_project(
        self, project_id: str, *, now: datetime | None = None
    ) -> None:
        if not re.fullmatch(r"[0-9a-f-]{36}", project_id):
            return
        workspace = self.project_workspace(project_id)
        if not workspace.is_dir() or workspace.is_symlink():
            self.cloud_repo.sync_project_active_leases(project_id, set())
            for rid in self.cloud_repo.revoked_runners_for_project(project_id):
                self.cloud_repo.clear_runner_reconciliation(rid)
            return
        db_path = workspace / "history.sqlite"
        with file_lock(workspace):
            revoked_ids = self.cloud_repo.revoked_runners_for_project(project_id)
            if db_path.is_file():
                reconcile_at = now or datetime.now(UTC)
                mgr = DatabaseManager(db_path)
                try:
                    jrepo = JobRepository(mgr)
                    transitioned = jrepo.reconcile_runner_leases(
                        revoked_ids, now=reconcile_at
                    )
                    transitioned.extend(jrepo.reconcile_public_leases(now=reconcile_at))
                    active_ids = jrepo.active_lease_job_ids()
                finally:
                    mgr.close()
                self.cloud_repo.remove_active_leases_for_jobs(transitioned)
                self.cloud_repo.sync_project_active_leases(project_id, active_ids)
            else:
                self.cloud_repo.sync_project_active_leases(project_id, set())
            for rid in revoked_ids:
                self.cloud_repo.clear_runner_reconciliation(rid)

    def reconcile_startup(self) -> None:
        for project_id in self.cloud_repo.pending_reconciliations():
            self.reconcile_project(project_id)
        for project in self.cloud_repo.list_all_projects():
            pid = project["project_id"]
            workspace = self.project_workspace(pid)
            db_path = workspace / "history.sqlite"
            if not db_path.is_file() or workspace.is_symlink():
                continue
            with file_lock(workspace):
                mgr = DatabaseManager(db_path)
                try:
                    transitioned = JobRepository(mgr).reconcile_public_jobs()
                finally:
                    mgr.close()
                self.cloud_repo.remove_active_leases_for_jobs(transitioned)

    def _resolve_execution_target(
        self,
        project_row: Any,
        *,
        allow_mutation: bool,
        job_type: str,
    ) -> tuple[str, str | None]:
        config = json.loads(project_row["config_json"])
        mode = config.get("target_mode")
        if mode == "local":
            return "local", _normalize_target_origin(config.get("target_origin"))
        if mode == "public":
            if not self.public_config.enabled:
                raise HTTPException(403, detail={"code": "public_execution_disabled"})
            if job_type == "mutation_campaign" or allow_mutation:
                raise HTTPException(403, detail={"code": "public_mutation_disabled"})
            origin = authorize_public_project_execution(
                project_row, self.cloud_repo, self.public_config
            )
            return "public", origin
        raise HTTPException(403, detail={"code": "public_execution_disabled"})

    def _check_user_queue_limit(self, user_id: str) -> None:
        if (
            self.cloud_repo.count_queued_user_jobs(user_id, self.root)
            >= MAX_USER_QUEUED_JOBS
        ):
            raise HTTPException(429, detail={"code": "queue_limit_reached"})

    def _enqueue(
        self,
        *,
        user_id: str,
        workspace: Path,
        job_type: str,
        payload_meta: dict[str, Any],
        safety_mode: str,
        inputs_snapshot: dict[str, Any],
        execution_target_origin: str | None,
        environment_snapshot: dict[str, Any] | None,
        execution_mode: str = "local",
    ) -> JobRecord:
        self._check_user_queue_limit(user_id)
        snapshot_sha256 = canonical_fingerprint(inputs_snapshot)
        inputs_json = json.dumps(
            inputs_snapshot,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        env_json = (
            json.dumps(
                environment_snapshot,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            if environment_snapshot is not None
            else None
        )
        actor = f"user:{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}"
        mgr = DatabaseManager(workspace / "history.sqlite")
        try:
            jrepo = JobRepository(mgr)
            return jrepo.enqueue_runner_job(
                job_type,
                payload_meta,
                safety_mode,
                actor,
                snapshot_sha256=snapshot_sha256,
                inputs_snapshot_json=inputs_json,
                execution_target_origin=execution_target_origin,
                environment_snapshot_json=env_json,
                execution_mode=execution_mode,
                max_active=MAX_PROJECT_QUEUED_JOBS,
            )
        except JobQueueFullError:
            raise HTTPException(429, detail={"code": "queue_limit_reached"}) from None
        except JobPayloadError:
            raise HTTPException(422, detail={"code": "invalid_request"}) from None
        finally:
            mgr.close()

    def enqueue_suite_or_contextual(
        self,
        *,
        project_row: Any,
        workspace: Path,
        payload: SuiteJobEnqueueRequest,
        load_plan_fn: Any,
        load_plan_meta_fn: Any,
        input_fingerprints_fn: Any,
    ) -> JobRecord:
        job_kind = "suite_run" if payload.suite_path is not None else "contextual_suite"
        execution_mode, exec_origin = self._resolve_execution_target(
            project_row, allow_mutation=payload.allow_mutation, job_type=job_kind
        )
        env_snap, env_fp, env_name, is_prod = _load_project_env_snapshot(
            workspace, payload.environment_name
        )
        safety_mode = (
            "READ_ONLY"
            if execution_mode == "public"
            else _authorize_cloud_safety(
                allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=env_name,
                is_prod=is_prod,
                server_env=self.server_environment,
            )
        )
        selection_fp = canonical_fingerprint(
            {"module": payload.module, "tags": payload.tags}
        )
        with file_lock(workspace):
            if payload.suite_path is not None:
                (
                    suite_rel,
                    suite_content,
                    extra_files,
                    file_hashes,
                    source_fps,
                ) = _read_suite_snapshot_fields(workspace, payload.suite_path)
                inputs_snapshot: dict[str, Any] = {
                    "job_type": "suite_run",
                    "suite_path": suite_rel,
                    "suite_content": suite_content,
                    "files": extra_files,
                    "file_hashes": file_hashes,
                    "module": payload.module,
                    "tags": payload.tags,
                    "timeout_seconds": payload.timeout_seconds,
                    "execution_target_origin": exec_origin,
                    "safety_policy": safety_mode,
                    "environment_snapshot": env_snap,
                    "environment_fingerprint": env_fp,
                    "source_fingerprints": source_fps,
                    "selection_fingerprint": selection_fp,
                }
                if execution_mode == "public":
                    try:
                        _collection_from_public_snapshot("suite_run", inputs_snapshot)
                    except Exception:
                        raise HTTPException(
                            422, detail={"code": "public_request_unsupported"}
                        ) from None
                return self._enqueue(
                    user_id=project_row["user_id"],
                    workspace=workspace,
                    job_type="suite_run",
                    payload_meta={
                        "suite_path": suite_rel,
                        "module": payload.module,
                        "tags": payload.tags,
                        "environment_name": payload.environment_name,
                        "timeout_seconds": payload.timeout_seconds,
                    },
                    safety_mode=safety_mode,
                    inputs_snapshot=inputs_snapshot,
                    execution_target_origin=exec_origin,
                    environment_snapshot=env_snap,
                    execution_mode=execution_mode,
                )

            # Contextual suite: validate plan & compile server-side
            assert (
                payload.plan_id is not None and payload.expected_plan_hash is not None
            )
            _, plan = load_plan_fn(workspace, payload.plan_id)
            meta = load_plan_meta_fn(workspace, payload.plan_id)
            spec_sha, profile_sha = input_fingerprints_fn(workspace)
            if (
                meta is None
                or not hmac.compare_digest(str(meta.get("spec_sha256", "")), spec_sha)
                or not hmac.compare_digest(
                    str(meta.get("profile_sha256", "")), profile_sha
                )
            ):
                raise HTTPException(409, detail={"code": "stale_plan"})
            app_mgr = DatabaseManager(workspace / "approvals.sqlite")
            try:
                approval_svc = PlanningApprovalService(
                    PlanningApprovalRepository(app_mgr), workspace
                )
                approved_plan = approval_svc.apply_approvals(plan)
                current_hash, _ = approval_svc.fingerprint(approved_plan)
            except (StalePlanError, ApprovalError):
                raise HTTPException(409, detail={"code": "stale_plan"}) from None
            finally:
                app_mgr.close()
            if not hmac.compare_digest(current_hash, payload.expected_plan_hash):
                raise HTTPException(409, detail={"code": "stale_plan"})

            compiled_coll, compilation_report = TestPlanCompiler().compile_plan(
                approved_plan,
                spec_path=workspace / "specs" / "openapi.yaml",
                include_proposed=False,
            )
            if not compiled_coll.tests:
                raise HTTPException(422, detail={"code": "no_executable_tests"})
            compiled_yaml = dump_tests_to_yaml(
                compiled_coll.tests,
                collection_name=compiled_coll.name,
                module=compiled_coll.module,
            )
            src_fps = {"specs/openapi.yaml": spec_sha, "plan": current_hash}
            inputs_snapshot = {
                "job_type": "contextual_suite",
                "plan_id": payload.plan_id,
                "plan_hash": current_hash,
                "spec_sha256": spec_sha,
                "profile_sha256": profile_sha,
                "compiled_suite_yaml": compiled_yaml,
                "suite_path": f"plans/{payload.plan_id}.compiled.yaml",
                "compilation_summary": {
                    "compiled_scenarios": compilation_report.compiled_count,
                    "needs_review_scenarios": compilation_report.needs_review_count,
                    "needs_fixture_scenarios": compilation_report.needs_fixture_count,
                    "blocked_scenarios": compilation_report.blocked_count,
                },
                "module": payload.module,
                "tags": payload.tags,
                "timeout_seconds": payload.timeout_seconds,
                "execution_target_origin": exec_origin,
                "safety_policy": safety_mode,
                "environment_snapshot": env_snap,
                "environment_fingerprint": env_fp,
                "source_fingerprints": src_fps,
                "selection_fingerprint": selection_fp,
            }
            if execution_mode == "public":
                try:
                    _collection_from_public_snapshot(
                        "contextual_suite", inputs_snapshot
                    )
                except Exception:
                    raise HTTPException(
                        422, detail={"code": "public_request_unsupported"}
                    ) from None
            return self._enqueue(
                user_id=project_row["user_id"],
                workspace=workspace,
                job_type="contextual_suite",
                payload_meta={
                    "plan_id": payload.plan_id,
                    "plan_hash": current_hash,
                    "module": payload.module,
                    "tags": payload.tags,
                    "environment_name": payload.environment_name,
                    "timeout_seconds": payload.timeout_seconds,
                },
                safety_mode=safety_mode,
                inputs_snapshot=inputs_snapshot,
                execution_target_origin=exec_origin,
                environment_snapshot=env_snap,
                execution_mode=execution_mode,
            )

    def enqueue_manual_lab(
        self,
        *,
        project_row: Any,
        workspace: Path,
        payload: ManualLabJobEnqueueRequest,
    ) -> JobRecord:
        execution_mode, exec_origin = self._resolve_execution_target(
            project_row, allow_mutation=payload.allow_mutation, job_type="manual_lab"
        )
        clean_def = _validate_manual_definition(payload.definition)
        env_snap, env_fp, env_name, is_prod = _load_project_env_snapshot(
            workspace, payload.environment_name
        )
        safety_mode = (
            "READ_ONLY"
            if execution_mode == "public"
            else _authorize_cloud_safety(
                allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=env_name,
                is_prod=is_prod,
                server_env=self.server_environment,
            )
        )
        req = clean_def["request"]
        timeout_s = max(
            5.0,
            min(float(req["timeout"]) * (int(req["max_retries"]) + 1) + 5.0, 60.0),
        )
        inputs_snapshot = {
            "job_type": "manual_lab",
            "definition": clean_def,
            "timeout_seconds": timeout_s,
            "execution_target_origin": exec_origin,
            "safety_policy": safety_mode,
            "environment_snapshot": env_snap,
            "environment_fingerprint": env_fp,
            "source_fingerprints": {},
            "selection_fingerprint": canonical_fingerprint(clean_def),
        }
        if execution_mode == "public":
            try:
                _collection_from_public_snapshot("manual_lab", inputs_snapshot)
            except Exception:
                raise HTTPException(
                    422, detail={"code": "public_request_unsupported"}
                ) from None
        with file_lock(workspace):
            return self._enqueue(
                user_id=project_row["user_id"],
                workspace=workspace,
                job_type="manual_lab",
                payload_meta={
                    "name": clean_def.get("name"),
                    "module": clean_def.get("module"),
                    "environment_name": payload.environment_name,
                },
                safety_mode=safety_mode,
                inputs_snapshot=inputs_snapshot,
                execution_target_origin=exec_origin,
                environment_snapshot=env_snap,
                execution_mode=execution_mode,
            )

    def enqueue_mutation(
        self,
        *,
        project_row: Any,
        workspace: Path,
        payload: MutationJobEnqueueRequest,
    ) -> JobRecord:
        _, exec_origin = self._resolve_execution_target(
            project_row,
            allow_mutation=payload.allow_mutation,
            job_type="mutation_campaign",
        )
        env_snap, env_fp, env_name, is_prod = _load_project_env_snapshot(
            workspace, payload.environment_name
        )
        safety_mode = _authorize_cloud_safety(
            allow_mutation=payload.allow_mutation,
            confirm_isolated_env=payload.confirm_isolated_env,
            environment_name=env_name,
            is_prod=is_prod,
            server_env=self.server_environment,
        )
        selection_fp = canonical_fingerprint(
            {"module": payload.module, "tags": payload.tags}
        )
        with file_lock(workspace):
            (
                suite_rel,
                suite_content,
                extra_files,
                file_hashes,
                source_fps,
            ) = _read_suite_snapshot_fields(workspace, payload.suite_path)
            inputs_snapshot = {
                "job_type": "mutation_campaign",
                "suite_path": suite_rel,
                "suite_content": suite_content,
                "files": extra_files,
                "file_hashes": file_hashes,
                "module": payload.module,
                "tags": payload.tags,
                "max_candidates": payload.max_candidates,
                "timeout_seconds": payload.timeout_seconds,
                "execution_target_origin": exec_origin,
                "safety_policy": safety_mode,
                "environment_snapshot": env_snap,
                "environment_fingerprint": env_fp,
                "source_fingerprints": source_fps,
                "selection_fingerprint": selection_fp,
            }
            return self._enqueue(
                user_id=project_row["user_id"],
                workspace=workspace,
                job_type="mutation_campaign",
                payload_meta={
                    "suite_path": suite_rel,
                    "module": payload.module,
                    "tags": payload.tags,
                    "max_candidates": payload.max_candidates,
                    "timeout_seconds": payload.timeout_seconds,
                    "environment_name": payload.environment_name,
                },
                safety_mode=safety_mode,
                inputs_snapshot=inputs_snapshot,
                execution_target_origin=exec_origin,
                environment_snapshot=env_snap,
            )

    def _require_active_runner(self, runner_id: str) -> None:
        if not self.cloud_repo.is_runner_active(runner_id):
            raise HTTPException(401, detail={"code": "runner_unauthorized"})

    def revoke_runner(self, project_id: str, runner_id: str, now: str) -> bool:
        workspace = self.project_workspace(project_id)
        with self._claim_lock, file_lock(workspace):
            if not self.cloud_repo.revoke_runner(project_id, runner_id, now):
                return False
            self.reconcile_project(project_id)
            return True

    def claim_next_job(self, runner: Any) -> dict[str, Any]:
        project_id = runner["project_id"]
        user_id = runner["user_id"]
        runner_id = runner["runner_id"]
        workspace = self.project_workspace(project_id)
        with self._claim_lock, file_lock(workspace):
            self._require_active_runner(runner_id)
            now = datetime.now(UTC)
            for active_pid in {
                project_id,
                *self.cloud_repo.active_lease_projects(),
            }:
                if active_pid != project_id:
                    self.reconcile_project(active_pid, now=now)
            self.reconcile_project(project_id, now=now)

            g_cnt, u_cnt, p_cnt, r_cnt = self.cloud_repo.active_lease_counts(
                project_id, user_id, runner_id
            )
            if r_cnt >= MAX_RUNNER_ACTIVE_LEASES:
                raise HTTPException(409, detail={"code": "runner_busy"})
            if (
                g_cnt >= MAX_GLOBAL_ACTIVE_LEASES
                or u_cnt >= MAX_USER_ACTIVE_LEASES
                or p_cnt >= MAX_PROJECT_ACTIVE_LEASES
            ):
                return {"job": None, "retry_after_s": POLL_BASE_INTERVAL_S}

            db_path = workspace / "history.sqlite"
            if not db_path.is_file():
                return {"job": None, "retry_after_s": POLL_BASE_INTERVAL_S}

            mgr = DatabaseManager(db_path)
            try:
                jrepo = JobRepository(mgr)
                claimed = jrepo.claim_next_runner_job(
                    runner_id, lease_ttl_s=LEASE_TTL_SECONDS, now=now
                )
            finally:
                mgr.close()
            if claimed is None:
                return {"job": None, "retry_after_s": POLL_BASE_INTERVAL_S}
            assert claimed.lease_expires_at is not None
            self.cloud_repo.add_active_lease(
                claimed.job_id,
                project_id,
                user_id,
                runner_id,
                claimed.lease_expires_at,
            )
            inputs_snapshot = json.loads(claimed.inputs_snapshot_json or "{}")
            env_snapshot = (
                json.loads(claimed.environment_snapshot_json)
                if claimed.environment_snapshot_json
                else None
            )
            return {
                "job": {
                    "job_id": claimed.job_id,
                    "attempt_id": claimed.attempt_id,
                    "job_type": claimed.job_type,
                    "lease_expires_at": claimed.lease_expires_at,
                    "snapshot_sha256": claimed.snapshot_sha256,
                    "inputs_snapshot": inputs_snapshot,
                    "execution_target_origin": claimed.execution_target_origin,
                    "safety_policy": claimed.safety_mode,
                    "environment_snapshot": env_snapshot,
                },
                "retry_after_s": POLL_BASE_INTERVAL_S,
            }

    def heartbeat_job(
        self, runner: Any, job_id: str, payload: RunnerHeartbeatRequest
    ) -> dict[str, Any]:
        if not _valid_uuid(job_id):
            raise HTTPException(404, detail={"code": "not_found"})
        project_id = runner["project_id"]
        workspace = self.project_workspace(project_id)
        db_path = workspace / "history.sqlite"
        if not db_path.is_file():
            raise HTTPException(404, detail={"code": "not_found"})
        now = datetime.now(UTC)
        with file_lock(workspace):
            self._require_active_runner(runner["runner_id"])
            self.reconcile_project(project_id, now=now)
            mgr = DatabaseManager(db_path)
            try:
                jrepo = JobRepository(mgr)
                updated = jrepo.heartbeat_runner_job(
                    job_id,
                    runner["runner_id"],
                    payload.attempt_id,
                    lease_ttl_s=LEASE_TTL_SECONDS,
                    now=now,
                )
            except JobNotFoundError:
                raise HTTPException(404, detail={"code": "not_found"}) from None
            except JobStateConflictError:
                raise HTTPException(409, detail={"code": "attempt_conflict"}) from None
            finally:
                mgr.close()
            assert updated.lease_expires_at is not None
            self.cloud_repo.update_active_lease(job_id, updated.lease_expires_at)
        return {
            "job_id": updated.job_id,
            "attempt_id": updated.attempt_id,
            "status": "CANCELING" if updated.cancel_requested else "RUNNING",
            "cancel_requested": updated.cancel_requested,
            "lease_expires_at": updated.lease_expires_at,
        }

    def progress_job(
        self, runner: Any, job_id: str, payload: RunnerProgressRequest
    ) -> dict[str, Any]:
        if not _valid_uuid(job_id):
            raise HTTPException(404, detail={"code": "not_found"})
        if _has_control_chars(payload.stage) or _has_control_chars(payload.message):
            raise HTTPException(422, detail={"code": "invalid_request"})
        _validate_evidence_tree({"stage": payload.stage, "message": payload.message})
        project_id = runner["project_id"]
        workspace = self.project_workspace(project_id)
        db_path = workspace / "history.sqlite"
        if not db_path.is_file():
            raise HTTPException(404, detail={"code": "not_found"})
        now = datetime.now(UTC)
        with file_lock(workspace):
            self._require_active_runner(runner["runner_id"])
            self.reconcile_project(project_id, now=now)
            mgr = DatabaseManager(db_path)
            try:
                jrepo = JobRepository(mgr)
                updated, _ = jrepo.progress_runner_job(
                    job_id,
                    runner["runner_id"],
                    payload.attempt_id,
                    seq=payload.seq,
                    current=payload.current,
                    total=payload.total,
                    stage=payload.stage,
                    message=payload.message,
                    now=now,
                )
            except JobNotFoundError:
                raise HTTPException(404, detail={"code": "not_found"}) from None
            except JobStateConflictError:
                raise HTTPException(409, detail={"code": "attempt_conflict"}) from None
            except JobPayloadError:
                raise HTTPException(422, detail={"code": "invalid_request"}) from None
            except JobPersistenceError:
                raise HTTPException(
                    503, detail={"code": "history_unavailable"}
                ) from None
            finally:
                mgr.close()
        return {"accepted": True, "cancel_requested": updated.cancel_requested}

    def submit_result(
        self, runner: Any, job_id: str, raw_body: bytes
    ) -> dict[str, Any]:
        if not _valid_uuid(job_id):
            raise HTTPException(404, detail={"code": "not_found"})
        try:
            raw_json = parse_strict_json_bytes(raw_body)
        except Exception:
            raise HTTPException(422, detail={"code": "invalid_request"}) from None

        project_id = runner["project_id"]
        workspace = self.project_workspace(project_id)
        db_path = workspace / "history.sqlite"
        if not db_path.is_file():
            raise HTTPException(404, detail={"code": "not_found"})

        now = datetime.now(UTC)
        with file_lock(workspace):
            self._require_active_runner(runner["runner_id"])
            self.reconcile_project(project_id, now=now)
            mgr = DatabaseManager(db_path)
            try:
                jrepo = JobRepository(mgr)
                existing = jrepo.get_job(job_id)
                if existing is None:
                    raise HTTPException(404, detail={"code": "not_found"})
                validated_raw, run_obj, mut_data, summary = (
                    _validate_sanitized_submission(
                        raw_json, expected_job_type=existing.job_type
                    )
                )
                payload_sha = canonical_fingerprint(validated_raw)
                record, is_dup = jrepo.submit_runner_result(
                    job_id,
                    runner["runner_id"],
                    attempt_id=validated_raw["attempt_id"],
                    idempotency_key=validated_raw["idempotency_key"],
                    snapshot_sha256=validated_raw["snapshot_sha256"],
                    terminal_status=validated_raw["terminal_status"],
                    error_code=validated_raw.get("error_code"),
                    error_message=validated_raw.get("error_message"),
                    result_summary=summary,
                    result_payload_sha256=payload_sha,
                    run_result=run_obj,
                    mutation_data=mut_data,
                    now=now,
                )
            except HTTPException:
                raise
            except JobNotFoundError:
                raise HTTPException(404, detail={"code": "not_found"}) from None
            except JobStateConflictError:
                raise HTTPException(409, detail={"code": "attempt_conflict"}) from None
            except JobPayloadError:
                raise HTTPException(422, detail={"code": "invalid_request"}) from None
            except JobPersistenceError:
                raise HTTPException(
                    503, detail={"code": "history_unavailable"}
                ) from None
            finally:
                mgr.close()
            self.cloud_repo.remove_active_lease(job_id)
        return {
            "accepted": True,
            "duplicate": is_dup,
            "final_status": record.status,
            "result_origin": record.result_origin or "runner_reported",
            "run_id": record.run_id,
            "mutation_report_id": record.mutation_report_id,
        }
