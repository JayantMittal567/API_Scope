"""Server-managed public execution authorization and single bounded cloud worker."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import HTTPException

from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.cancellation import JobCanceledError
from apiscope.core.exceptions import InvalidRequestError
from apiscope.core.executor import (
    RequestExecutor,
    TargetAccessPolicy,
    mark_dispatch_evidence,
    mark_policy_blocked,
    parse_target_origin,
)
from apiscope.core.logging_config import mask_public_headers, redact_sensitive_text
from apiscope.core.models import HttpMethod, HttpRequest, HttpResponse
from apiscope.core.provenance import canonical_fingerprint
from apiscope.core.results import CaseResult, RunResult
from apiscope.core.run_service import RunService
from apiscope.core.safety import ExecutionSafetyPolicy
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    CloudRepository,
    JobPersistenceError,
    JobRecord,
    JobRepository,
    JobStateConflictError,
)
from apiscope.definitions.collection import (
    TestCollection,
    parse_collection,
)
from apiscope.definitions.environment import Environment
from apiscope.definitions.models import DefinitionStatus
from apiscope.definitions.yaml_loader import parse_test_definition
from apiscope.web.pinned_transport import PinnedPublicTransport, _public_ip
from apiscope.web.suite_workspace import _lock as file_lock

logger = logging.getLogger("apiscope.web.cloud_public")

PUBLIC_WORKER_LEASE_ID = "__cloud_public_worker__"
PUBLIC_RESULT_ORIGIN = "cloud_public_executed"
_VIRTUAL_ROOT = Path("__apiscope_public_snapshot__")
_MAX_SNAPSHOT_YAML_BYTES = 4 * 1024 * 1024

_public_registry_lock = threading.Lock()
_active_public_roots: set[str] = set()


def normalize_public_origin(raw_origin: str | None) -> str | None:
    """Normalize an exact http(s) public origin; return None if invalid or non-public."""
    if not isinstance(raw_origin, str):
        return None
    text = raw_origin.strip()
    if not text or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return None
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").casefold()
    if scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        return None
    hostname = (parsed.hostname or "").encode("idna").decode().casefold()
    if not hostname or hostname in {"localhost", "localhost.localdomain"}:
        return None
    if hostname.endswith(".localhost") or hostname.endswith(".local"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    if not (1 <= port <= 65535):
        return None
    try:
        ipaddress.ip_address(hostname)
        if not _public_ip(hostname):
            return None
    except ValueError:
        pass
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_part}:{port}"


@dataclass(frozen=True)
class PublicExecutionConfig:
    """Server startup configuration controlling optional public execution."""

    enabled: bool = False
    allowed_origins: frozenset[str] = frozenset()
    allowed_projects: frozenset[str] = frozenset()
    require_project_binding: bool = False

    @classmethod
    def from_env(cls) -> PublicExecutionConfig:
        enabled = os.getenv(
            "APISCOPE_CLOUD_PUBLIC_EXECUTION_ENABLED", "false"
        ).strip().casefold() in {"true", "1", "yes"}
        raw_origins = os.getenv("APISCOPE_CLOUD_PUBLIC_ALLOWED_ORIGINS", "")
        origins: set[str] = set()
        for item in raw_origins.split(","):
            norm = normalize_public_origin(item)
            if norm is not None:
                origins.add(norm)
        raw_projects = os.getenv("APISCOPE_CLOUD_PUBLIC_ALLOWED_PROJECTS", "")
        projects = frozenset(p.strip() for p in raw_projects.split(",") if p.strip())
        require_binding = os.getenv(
            "APISCOPE_CLOUD_PUBLIC_REQUIRE_PROJECT_BINDING", "false"
        ).strip().casefold() in {"true", "1", "yes"}
        return cls(
            enabled=enabled,
            allowed_origins=frozenset(origins),
            allowed_projects=projects,
            require_project_binding=require_binding,
        )


def authorize_public_project_execution(
    project_row: Any,
    cloud_repo: CloudRepository,
    public_config: PublicExecutionConfig,
    *,
    expected_origin: str | None = None,
) -> str:
    """Enforce disabled-by-default and server-managed exact-origin authorization."""
    if not public_config.enabled:
        raise HTTPException(403, detail={"code": "public_execution_disabled"})
    if project_row is None:
        raise HTTPException(403, detail={"code": "public_origin_not_authorized"})
    try:
        cfg = json.loads(project_row["config_json"])
    except Exception:
        raise HTTPException(
            403, detail={"code": "public_origin_not_authorized"}
        ) from None
    if cfg.get("target_mode") != "public":
        raise HTTPException(403, detail={"code": "public_origin_not_authorized"})
    norm_origin = normalize_public_origin(cfg.get("target_origin"))
    if norm_origin is None:
        raise HTTPException(403, detail={"code": "public_origin_not_authorized"})
    if expected_origin is not None:
        expected_norm = normalize_public_origin(expected_origin)
        if expected_norm != norm_origin:
            raise HTTPException(403, detail={"code": "public_origin_not_authorized"})

    project_id = str(project_row["project_id"])
    if cloud_repo.is_public_origin_authorized(project_id, norm_origin):
        return norm_origin
    # Environment allowlisting is also server-admin managed; require both exact
    # project and origin entries so an origin alone never authorizes all tenants.
    if (
        norm_origin in public_config.allowed_origins
        and project_id in public_config.allowed_projects
        and not cloud_repo.has_public_project_bindings(project_id)
    ):
        return norm_origin
    raise HTTPException(403, detail={"code": "public_origin_not_authorized"})


class PublicTargetAccessPolicy(TargetAccessPolicy):
    """Exact-origin TargetAccessPolicy that blocks redirects to any non-authorized origin."""

    def __init__(self, authorized_origin: str) -> None:
        norm = normalize_public_origin(authorized_origin)
        if norm is None:
            raise ValueError("Invalid authorized public origin")
        parsed = urllib.parse.urlsplit(norm)
        scheme = parsed.scheme.casefold()
        host = (parsed.hostname or "").casefold()
        port = parsed.port or (443 if scheme == "https" else 80)
        super().__init__(
            allow_private_networks=False,
            allowed_targets=[norm],
            resolve_dns=False,
        )
        # Never allow process-level env vars to widen public targets.
        self.allowed_hosts = frozenset()
        self.allowed_target_origins = frozenset({(scheme, host, port)})

    def validate_url(self, url: str) -> None:
        if not isinstance(url, str) or not url.strip():
            raise mark_policy_blocked(
                InvalidRequestError("Request URL cannot be empty.")
            )
        try:
            parsed = urllib.parse.urlsplit(url.strip())
        except ValueError as exc:
            raise mark_policy_blocked(
                InvalidRequestError(f"Malformed URL: {exc}")
            ) from exc
        if parsed.username is not None or parsed.password is not None:
            raise mark_policy_blocked(
                InvalidRequestError("Request URLs cannot contain userinfo credentials.")
            )
        target = parse_target_origin(url)
        if target is None or target not in self.allowed_target_origins:
            raise mark_policy_blocked(
                InvalidRequestError(
                    "Destination origin is not authorized for public cloud execution."
                )
            )
        super().validate_url(url)


def build_public_transport(origin: str) -> httpx.BaseTransport:
    """Default connection-time IP-pinned public transport factory."""
    return PinnedPublicTransport([origin])


_ALLOWED_PUBLIC_COLLECTION_HEADERS = frozenset({"accept", "user-agent", "content-type"})
_ALLOWED_PUBLIC_DISPATCH_HEADERS = frozenset(
    {
        "host",
        "accept",
        "accept-encoding",
        "connection",
        "user-agent",
        "content-type",
        "x-correlation-id",
    }
)
_BASE_URL_TEMPLATE_RE = re.compile(r"^\{\{\s*base_url\s*\}\}(?P<rest>.*)$")


def _resolve_public_template_url(raw_url: str, authorized_origin: str) -> str:
    """Resolve only {{base_url}} prefix against frozen authorized origin and reject other templates."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("Public cloud request URL cannot be empty.")
    text = raw_url.strip()
    match = _BASE_URL_TEMPLATE_RE.match(text)
    if match:
        rest = match.group("rest")
        if "{{" in rest or "}}" in rest:
            raise ValueError(
                "Public cloud execution only supports the {{base_url}} placeholder."
            )
        if rest and not rest.startswith("/"):
            raise ValueError(
                "Public cloud {{base_url}} placeholder cannot alter destination authority or query."
            )
        text = f"{authorized_origin}{rest}"
    elif "{{" in text or "}}" in text:
        raise ValueError(
            "Public cloud execution only supports the {{base_url}} placeholder."
        )

    parsed_url = urllib.parse.urlsplit(text)
    if (
        parsed_url.scheme.casefold() not in {"http", "https"}
        or not parsed_url.hostname
        or parsed_url.query
        or parsed_url.fragment
        or parsed_url.username is not None
        or parsed_url.password is not None
    ):
        raise ValueError("Public cloud request URLs cannot contain query or userinfo.")
    if parse_target_origin(text) != parse_target_origin(authorized_origin):
        raise ValueError("Public cloud job contains a mixed or unauthorized origin.")
    return text


def _has_non_empty_body(body: Any) -> bool:
    if body is None:
        return False
    if isinstance(body, (dict, list, tuple, set, str, bytes, bytearray)):
        return len(body) > 0
    return True


def _validate_public_http_request(request: HttpRequest, authorized_origin: str) -> None:
    """Enforce strict public-mode restrictions after variable resolution."""
    if request.method not in {HttpMethod.GET, HttpMethod.HEAD, HttpMethod.OPTIONS}:
        raise mark_policy_blocked(
            InvalidRequestError(
                "Public cloud execution supports read-only methods only."
            )
        )
    if request.auth is not None or _has_non_empty_body(request.body):
        raise mark_policy_blocked(
            InvalidRequestError(
                "Public cloud execution does not accept request auth or bodies."
            )
        )
    if request.params:
        raise mark_policy_blocked(
            InvalidRequestError(
                "Public cloud execution does not accept query parameters."
            )
        )
    try:
        _resolve_public_template_url(request.url, authorized_origin)
    except ValueError as exc:
        raise mark_policy_blocked(InvalidRequestError(str(exc))) from exc
    for key in request.headers:
        name = str(key).casefold().replace("_", "-")
        if name not in _ALLOWED_PUBLIC_DISPATCH_HEADERS:
            raise mark_policy_blocked(
                InvalidRequestError(
                    f"Header '{name}' is prohibited in public cloud execution."
                )
            )


class _PublicPolicyTransport(httpx.BaseTransport):
    """Fail-closed dispatch boundary blocking cookies, queries, bodies, and off-origin URLs."""

    def __init__(
        self,
        inner: httpx.BaseTransport,
        authorized_origin: str,
        *,
        should_abort: Callable[[], bool] | None = None,
        own_inner: bool = True,
    ) -> None:
        self._inner = inner
        self._authorized_origin = authorized_origin
        self._authorized_target = parse_target_origin(authorized_origin)
        self._should_abort = should_abort
        self._own_inner = own_inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._should_abort is not None and self._should_abort():
            raise JobCanceledError("Public execution aborted")
        if str(request.method).upper() not in {"GET", "HEAD", "OPTIONS"}:
            raise mark_dispatch_evidence(
                mark_policy_blocked(
                    InvalidRequestError(
                        "Public cloud execution supports read-only methods only."
                    )
                ),
                False,
            )
        parsed = urllib.parse.urlsplit(str(request.url))
        if (
            parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise mark_dispatch_evidence(
                mark_policy_blocked(
                    InvalidRequestError(
                        "Public cloud dispatch blocked query, fragment, or userinfo."
                    )
                ),
                False,
            )
        if parse_target_origin(str(request.url)) != self._authorized_target:
            raise mark_dispatch_evidence(
                mark_policy_blocked(
                    InvalidRequestError(
                        "Public cloud dispatch blocked unauthorized destination origin."
                    )
                ),
                False,
            )
        if request.content:
            raise mark_dispatch_evidence(
                mark_policy_blocked(
                    InvalidRequestError(
                        "Public cloud dispatch does not allow request bodies."
                    )
                ),
                False,
            )
        for key in request.headers:
            name = str(key).casefold().replace("_", "-")
            if name not in _ALLOWED_PUBLIC_DISPATCH_HEADERS:
                raise mark_dispatch_evidence(
                    mark_policy_blocked(
                        InvalidRequestError(
                            f"Public cloud dispatch blocked prohibited header '{name}'."
                        )
                    ),
                    False,
                )
        return self._inner.handle_request(request)

    def close(self) -> None:
        if self._own_inner:
            self._inner.close()


class _PublicRequestExecutor(RequestExecutor):
    """Public RequestExecutor enforcing post-substitution restrictions, no cookies, no redirects."""

    def __init__(
        self,
        *,
        authorized_origin: str,
        transport: httpx.BaseTransport,
        safety_policy: ExecutionSafetyPolicy,
        should_abort: Callable[[], bool] | None = None,
        own_transport: bool = True,
    ) -> None:
        self.authorized_origin = authorized_origin
        self._raw_transport = transport
        self._should_abort = should_abort
        wrapped_transport = _PublicPolicyTransport(
            transport,
            authorized_origin,
            should_abort=should_abort,
            own_inner=own_transport,
        )
        client = httpx.Client(
            transport=wrapped_transport,
            trust_env=False,
        )
        super().__init__(
            policy=PublicTargetAccessPolicy(authorized_origin),
            client=client,
            safety_policy=safety_policy,
        )
        # Own client lifecycle locally so RunService.close() tears it down cleanly.
        self._external_client = False
        self._client.cookies.clear()

    def isolated_copy(
        self, safety_policy: ExecutionSafetyPolicy | None = None
    ) -> _PublicRequestExecutor:
        return _PublicRequestExecutor(
            authorized_origin=self.authorized_origin,
            transport=self._raw_transport,
            safety_policy=safety_policy
            or self.safety_policy
            or ExecutionSafetyPolicy.read_only(),
            should_abort=self._should_abort,
            own_transport=False,
        )

    def execute(
        self,
        request: HttpRequest,
        safety_policy: ExecutionSafetyPolicy | None = None,
        environment: Environment | None = None,
        should_abort: Callable[[], bool] | None = None,
    ) -> HttpResponse:
        self._client.cookies.clear()
        try:
            if should_abort is not None and should_abort():
                raise JobCanceledError("Request execution canceled")
            _validate_public_http_request(request, self.authorized_origin)
        except Exception as exc:
            if not isinstance(exc, JobCanceledError):
                mark_dispatch_evidence(exc, False)
            raise
        # Public cloud mode disables automatic HTTP redirects to prevent
        # redirect-driven query injection and state drift, and strips empty bodies.
        safe_request = request
        if safe_request.follow_redirects:
            safe_request = replace(safe_request, follow_redirects=False)
        if safe_request.body is not None and not _has_non_empty_body(safe_request.body):
            safe_request = replace(safe_request, body=None)
        try:
            return super().execute(
                safe_request,
                safety_policy=safety_policy,
                environment=environment,
                should_abort=should_abort,
            )
        finally:
            self._client.cookies.clear()


def _safe_rel_key(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("Snapshot file reference must be a non-empty string.")
    clean = ref.strip().replace("\\", "/")
    if (
        "\x00" in clean
        or clean.startswith("/")
        or ":" in clean.split("/", 1)[0]
        or ".." in clean.split("/")
    ):
        raise ValueError(f"Unsafe snapshot path reference '{ref}'.")
    return clean


def _validate_public_collection(
    collection: TestCollection,
    authorized_origin: str,
    *,
    module: str | None = None,
    tags: list[str] | None = None,
) -> None:
    norm_origin = normalize_public_origin(authorized_origin)
    if norm_origin is None:
        raise ValueError("Invalid authorized public origin.")
    selected = list(collection.tests)
    if module:
        selected = [t for t in selected if t.module == module]
    if tags:
        req_tags = {str(tag) for tag in tags}
        selected = [t for t in selected if req_tags.intersection(t.tags)]
    if not selected:
        raise ValueError("Public cloud job has no executable tests matching selection.")
    for test in selected:
        if test.status == DefinitionStatus.PROPOSED:
            raise ValueError(
                "Public cloud execution does not allow unapproved proposed tests."
            )
        req = test.request
        method = str(req.method).upper()
        if method not in {"GET", "HEAD", "OPTIONS"}:
            raise ValueError("Public cloud execution supports read-only methods only.")
        if req.auth is not None or _has_non_empty_body(req.body):
            raise ValueError(
                "Public cloud execution does not accept request auth or bodies."
            )
        if req.params:
            raise ValueError(
                "Public cloud execution does not accept request parameters."
            )
        _resolve_public_template_url(req.url, norm_origin)
        for key, value in req.headers.items():
            name = str(key).casefold().replace("_", "-")
            if name not in _ALLOWED_PUBLIC_COLLECTION_HEADERS:
                raise ValueError(
                    "Public cloud execution does not accept arbitrary request headers."
                )
            if isinstance(value, str) and "{{" in value:
                raise ValueError(
                    "Public cloud execution does not resolve credential variables."
                )
            if name in {"cookie", "authorization", "proxy-authorization"}:
                raise ValueError(
                    "Public cloud execution does not accept cookie or authorization headers."
                )


def _collection_from_public_snapshot(
    job_type: str, inputs: dict[str, Any]
) -> tuple[TestCollection, float]:
    """Materialize TestCollection purely from verified snapshot bytes (no disk/AI)."""
    timeout_raw = inputs.get("timeout_seconds", 300.0)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, (int, float))
        or not math.isfinite(timeout_raw)
        or not (5.0 <= float(timeout_raw) <= 900.0)
    ):
        raise ValueError("Snapshot timeout_seconds out of bounds.")
    timeout_seconds = float(timeout_raw)
    authorized_origin = normalize_public_origin(inputs.get("execution_target_origin"))
    if authorized_origin is None:
        raise ValueError("Snapshot target origin is not authorized.")
    selected_module = (
        str(inputs["module"]) if isinstance(inputs.get("module"), str) else None
    )
    raw_tags = inputs.get("tags")
    selected_tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else None

    if job_type == "manual_lab":
        raw_def = inputs.get("definition")
        if not isinstance(raw_def, dict):
            raise ValueError("manual_lab snapshot missing definition.")
        definition_data = dict(raw_def)
        definition_data["source"] = "handwritten"
        definition_data["status"] = "approved"
        parsed = parse_test_definition(definition_data)
        if parsed.assertions and AssertionEngine().validate_rules(parsed.assertions):
            raise ValueError("manual_lab definition has invalid assertions.")
        coll = TestCollection(name="Manual Lab", module=parsed.module, tests=[parsed])
        req = definition_data.get("request", {})
        req_timeout = float(req.get("timeout", 30.0))
        req_retries = int(req.get("max_retries", 0))
        _validate_public_collection(coll, authorized_origin)
        return coll, min(timeout_seconds, req_timeout * (req_retries + 1) + 5.0, 60.0)

    yaml_text = inputs.get("compiled_suite_yaml") or inputs.get("suite_content")
    if not isinstance(yaml_text, str):
        raise ValueError("Snapshot missing suite YAML content.")
    if len(yaml_text.encode("utf-8")) > _MAX_SNAPSHOT_YAML_BYTES:
        raise ValueError("Snapshot suite YAML exceeds size limit.")
    data = yaml.safe_load(yaml_text)
    if not isinstance(data, dict):
        raise ValueError("Snapshot suite YAML is not a mapping.")

    suite_path_str = _safe_rel_key(str(inputs.get("suite_path") or "suite.yaml"))
    virtual_suite_path = _VIRTUAL_ROOT / suite_path_str

    raw_files = inputs.get("files") or {}
    if not isinstance(raw_files, dict):
        raise ValueError("Snapshot 'files' must be a mapping.")
    normalized_files: dict[str, str] = {}
    for k, v in raw_files.items():
        rel = _safe_rel_key(str(k))
        if not isinstance(v, str):
            raise ValueError("Snapshot file content must be a string.")
        normalized_files[rel] = v

    file_hashes = inputs.get("file_hashes")
    if isinstance(file_hashes, dict):
        for rel, expected_hash in file_hashes.items():
            clean_rel = _safe_rel_key(str(rel))
            content = normalized_files.get(clean_rel)
            if content is None and clean_rel == suite_path_str:
                content = yaml_text
            if content is None:
                raise ValueError(f"Snapshot missing hashed file '{clean_rel}'.")
            actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if not isinstance(expected_hash, str) or not hmac.compare_digest(
                actual_hash, expected_hash
            ):
                raise ValueError(f"Snapshot file hash mismatch for '{clean_rel}'.")

    if "tests" in data:
        coll = parse_collection(
            data,
            file_path=virtual_suite_path,
            base_dir=virtual_suite_path.parent,
            load_tests=False,
        )
        loaded = list(coll.tests)
        for test_def in loaded:
            test_def.file_path = virtual_suite_path
        loaded_names = {t.name for t in loaded}
        base_rel = Path(suite_path_str).parent
        for ref in coll.test_files:
            ref_clean = _safe_rel_key(ref)
            candidate_rel = (
                (base_rel / ref_clean).as_posix() if str(base_rel) != "." else ref_clean
            )
            content = normalized_files.get(candidate_rel)
            if content is None:
                content = normalized_files.get(ref_clean)
            if content is None:
                raise ValueError(
                    f"Referenced test '{ref_clean}' missing from snapshot."
                )
            test_data = yaml.safe_load(content)
            vpath = _VIRTUAL_ROOT / candidate_rel
            test_def = parse_test_definition(test_data, file_path=vpath)
            if test_def.name not in loaded_names:
                loaded.append(test_def)
                loaded_names.add(test_def.name)
        coll.tests = loaded
        coll.test_files = []
        coll.base_dir = _VIRTUAL_ROOT
        _validate_public_collection(
            coll,
            authorized_origin,
            module=selected_module,
            tags=selected_tags,
        )
        return coll, timeout_seconds

    if "request" in data:
        test_def = parse_test_definition(data, file_path=virtual_suite_path)
        coll = TestCollection(
            name=test_def.name,
            module=test_def.module,
            tags=list(test_def.tags),
            tests=[test_def],
            base_dir=_VIRTUAL_ROOT,
            file_path=virtual_suite_path,
        )
        _validate_public_collection(
            coll,
            authorized_origin,
            module=selected_module,
            tags=selected_tags,
        )
        return coll, timeout_seconds

    raise ValueError("Snapshot YAML must contain 'tests' or 'request'.")


def _sanitize_public_case(
    case: CaseResult, *, source_fps: dict[str, str]
) -> CaseResult:
    """Strip raw response bodies, query strings, userinfo, and sensitive headers."""
    clean_url = case.url
    if clean_url:
        try:
            parsed = urllib.parse.urlsplit(clean_url)
            if parsed.scheme and parsed.hostname:
                host = (
                    f"[{parsed.hostname}]"
                    if ":" in parsed.hostname
                    else parsed.hostname
                )
                netloc = f"{host}:{parsed.port}" if parsed.port else host
                clean_url = urllib.parse.urlunsplit(
                    (parsed.scheme, netloc, parsed.path, "", "")
                )
            else:
                clean_url = parsed.path
        except ValueError:
            clean_url = redact_sensitive_text(clean_url.split("?", 1)[0])

    resolved_ref = case.source_ref
    if (
        resolved_ref is not None
        and resolved_ref not in source_fps
        and len(source_fps) == 1
    ):
        resolved_ref = next(iter(source_fps))
    resolved_fp = (
        source_fps.get(resolved_ref, case.source_fingerprint)
        if resolved_ref is not None
        else case.source_fingerprint
    )

    def sanitize(value: Any, depth: int = 0) -> Any:
        if depth > 8:
            return "[omitted]"
        if isinstance(value, str):
            return redact_sensitive_text(value)[:2048]
        if isinstance(value, dict):
            projected: dict[str, Any] = {}
            for key, item in list(value.items())[:200]:
                key_text = str(key)[:128]
                normalized = key_text.casefold().replace("_", "-")
                if any(
                    part in normalized
                    for part in (
                        "authorization",
                        "cookie",
                        "password",
                        "secret",
                        "token",
                        "api-key",
                        "credential",
                    )
                ):
                    projected[key_text] = "[redacted]"
                else:
                    projected[key_text] = sanitize(item, depth + 1)
            return projected
        if isinstance(value, (list, tuple)):
            return [sanitize(item, depth + 1) for item in value[:200]]
        if value is None or type(value) in {bool, int, float}:
            return value
        return redact_sensitive_text(str(value))[:2048]

    return replace(
        case,
        url=clean_url,
        request_headers=mask_public_headers(case.request_headers),
        response_headers=mask_public_headers(case.response_headers),
        response_body="",
        assertion_results=[sanitize(item) for item in case.assertion_results[:200]],
        extracted_variables={},
        extraction_errors=[
            redact_sensitive_text(str(item))[:240]
            for item in case.extraction_errors[:200]
        ],
        error_message=(
            redact_sensitive_text(case.error_message)[:2048]
            if case.error_message
            else None
        ),
        skip_reason=(
            redact_sensitive_text(case.skip_reason)[:512] if case.skip_reason else None
        ),
        source_ref=resolved_ref,
        source_fingerprint=resolved_fp,
    )


class CloudPublicWorker:
    """Single bounded background worker for authorized public cloud jobs."""

    def __init__(
        self,
        *,
        data_root: Path,
        cloud_repo: CloudRepository,
        public_config: PublicExecutionConfig,
        claim_lock: threading.Lock,
        transport_factory: Callable[[str], httpx.BaseTransport] | None = None,
        poll_interval_s: float = 0.2,
        heartbeat_interval_s: float = 15.0,
        lease_ttl_s: int = 60,
        max_global_leases: int = 4,
        max_user_leases: int = 2,
        max_project_leases: int = 2,
    ) -> None:
        self.root = data_root.resolve()
        self._canonical_root = os.path.normcase(str(self.root))
        self.cloud_repo = cloud_repo
        self.public_config = public_config
        self._claim_lock = claim_lock
        self.transport_factory = transport_factory or build_public_transport
        self.poll_interval_s = max(0.02, min(poll_interval_s, 5.0))
        self.heartbeat_interval_s = max(0.05, min(heartbeat_interval_s, 30.0))
        self.lease_ttl_s = max(10, lease_ttl_s)
        self.max_global_leases = max_global_leases
        self.max_user_leases = max_user_leases
        self.max_project_leases = max_project_leases

        self.wake_event = threading.Event()
        self.stop_event = threading.Event()
        self._cancel_lock = threading.Lock()
        self._cancel_signals: dict[str, threading.Event] = {}
        self._project_cursor = 0
        self._thread: threading.Thread | None = None
        self._registered = False

    def project_workspace(self, project_id: str) -> Path:
        return (self.root / "projects" / project_id).resolve()

    def recover_interrupted(self) -> None:
        """Mark interrupted public jobs FAILED/CANCELED on startup without redispatch."""
        for project in self.cloud_repo.list_all_projects():
            project_id = project["project_id"]
            workspace = self.project_workspace(project_id)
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

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with _public_registry_lock:
            if self._canonical_root in _active_public_roots:
                raise RuntimeError("A CloudPublicWorker already owns this data root")
            _active_public_roots.add(self._canonical_root)
            self._registered = True
        try:
            self.stop_event.clear()
            self.recover_interrupted()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="apiscope-cloud-public-worker",
                daemon=True,
            )
            self._thread.start()
        except Exception:
            self._release_registration()
            raise

    def stop(self, timeout_s: float = 5.0) -> None:
        self.stop_event.set()
        self.wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_s)
        if thread is None or not thread.is_alive():
            self._thread = None
            self._release_registration()

    def _release_registration(self) -> None:
        if self._registered:
            with _public_registry_lock:
                _active_public_roots.discard(self._canonical_root)
            self._registered = False

    def notify_new_job(self) -> None:
        self.wake_event.set()

    def notify_cancel(self, job_id: str) -> None:
        with self._cancel_lock:
            ev = self._cancel_signals.get(job_id)
            if ev is not None:
                ev.set()
        self.wake_event.set()

    def _run_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                self.wake_event.clear()
                if self.stop_event.is_set():
                    break
                try:
                    did_work = self.process_next_job()
                except Exception as exc:
                    logger.error(
                        "Cloud public worker recovered from %s", type(exc).__name__
                    )
                    did_work = False
                if not did_work and not self.stop_event.is_set():
                    self.wake_event.wait(self.poll_interval_s)
        finally:
            self._thread = None
            self._release_registration()

    def _claim_next_project_job(self) -> tuple[Any, Path, JobRecord] | None:
        if not self.public_config.enabled:
            return None
        projects = self.cloud_repo.list_all_projects()
        if not projects:
            return None
        n = len(projects)
        start_idx = self._project_cursor % n
        ordered = [projects[(start_idx + offset) % n] for offset in range(n)]
        for offset, project_row in enumerate(ordered):
            project_id = project_row["project_id"]
            user_id = project_row["user_id"]
            workspace = self.project_workspace(project_id)
            db_path = workspace / "history.sqlite"
            if not db_path.is_file() or workspace.is_symlink():
                continue
            with self._claim_lock, file_lock(workspace):
                revoked_ids = self.cloud_repo.revoked_runners_for_project(project_id)
                mgr = DatabaseManager(db_path)
                try:
                    jrepo = JobRepository(mgr)
                    transitioned = jrepo.reconcile_runner_leases(revoked_ids)
                    transitioned.extend(jrepo.reconcile_public_leases())
                    active_ids = jrepo.active_lease_job_ids()
                finally:
                    mgr.close()
                self.cloud_repo.remove_active_leases_for_jobs(transitioned)
                self.cloud_repo.sync_project_active_leases(project_id, active_ids)
                for rid in revoked_ids:
                    self.cloud_repo.clear_runner_reconciliation(rid)

                g_cnt, u_cnt, p_cnt, _ = self.cloud_repo.active_lease_counts(
                    project_id, user_id, PUBLIC_WORKER_LEASE_ID
                )
                if (
                    g_cnt >= self.max_global_leases
                    or u_cnt >= self.max_user_leases
                    or p_cnt >= self.max_project_leases
                ):
                    continue
                mgr = DatabaseManager(db_path)
                try:
                    claimed = JobRepository(mgr).claim_next_public_job(
                        lease_ttl_s=self.lease_ttl_s
                    )
                finally:
                    mgr.close()
                if claimed is None:
                    continue
                assert claimed.lease_expires_at is not None
                self.cloud_repo.add_active_lease(
                    claimed.job_id,
                    project_id,
                    user_id,
                    PUBLIC_WORKER_LEASE_ID,
                    claimed.lease_expires_at,
                )
                self._project_cursor = (start_idx + offset + 1) % n
                return project_row, workspace, claimed
        return None

    def process_next_job(self) -> bool:
        """Claim and execute at most one queued public job; return True if one was claimed."""
        if self.stop_event.is_set():
            return False
        claimed_bundle = self._claim_next_project_job()
        if claimed_bundle is None:
            return False
        project_row, workspace, job = claimed_bundle
        cancel_signal = threading.Event()
        with self._cancel_lock:
            self._cancel_signals[job.job_id] = cancel_signal
        try:
            self._execute_claimed_job(project_row, workspace, job, cancel_signal)
        except Exception as exc:
            logger.error(
                "Public job %s aborted after claim: %s", job.job_id, type(exc).__name__
            )
            with file_lock(workspace):
                mgr = DatabaseManager(workspace / "history.sqlite")
                try:
                    JobRepository(mgr).complete_public_job(
                        job.job_id,
                        attempt_id=job.attempt_id or "",
                        snapshot_sha256=job.snapshot_sha256 or "",
                        terminal_status="FAILED",
                        error_code="public_worker_interrupted",
                        error_message="Public execution worker stopped unexpectedly.",
                        outcome_uncertain=True,
                        result_summary={
                            "result_origin": PUBLIC_RESULT_ORIGIN,
                            "execution_mode": "public",
                            "outcome_uncertain": True,
                        },
                    )
                except (JobStateConflictError, JobPersistenceError):
                    pass
                finally:
                    mgr.close()
        finally:
            with self._cancel_lock:
                self._cancel_signals.pop(job.job_id, None)
            self.cloud_repo.remove_active_lease(job.job_id)
        return True

    def _execute_claimed_job(
        self,
        project_row: Any,
        workspace: Path,
        job: JobRecord,
        cancel_signal: threading.Event,
    ) -> None:
        db_path = workspace / "history.sqlite"
        project_id = str(project_row["project_id"])
        attempt_id = job.attempt_id or ""
        snap_sha = job.snapshot_sha256 or ""

        def fail_or_cancel(
            *,
            terminal_status: str,
            error_code: str | None,
            error_message: str | None,
            outcome_uncertain: bool = False,
            run_result: RunResult | None = None,
            summary: dict[str, Any] | None = None,
        ) -> None:
            final_summary = summary or {
                "result_origin": PUBLIC_RESULT_ORIGIN,
                "execution_mode": "public",
                **({"run_id": run_result.run_id} if run_result is not None else {}),
            }
            with file_lock(workspace):
                mgr = DatabaseManager(db_path)
                try:
                    jrepo = JobRepository(mgr)
                    try:
                        jrepo.complete_public_job(
                            job.job_id,
                            attempt_id=attempt_id,
                            snapshot_sha256=snap_sha,
                            terminal_status=terminal_status,
                            error_code=error_code,
                            error_message=error_message,
                            outcome_uncertain=outcome_uncertain,
                            result_summary=final_summary,
                            run_result=run_result,
                        )
                    except JobStateConflictError:
                        current = jrepo.get_job(job.job_id)
                        if (
                            terminal_status == "COMPLETED"
                            and current is not None
                            and (
                                current.status == "CANCELING"
                                or current.cancel_requested
                            )
                        ):
                            jrepo.complete_public_job(
                                job.job_id,
                                attempt_id=attempt_id,
                                snapshot_sha256=snap_sha,
                                terminal_status="CANCELED",
                                error_code="job_canceled",
                                error_message="Public execution canceled concurrently with completion.",
                                outcome_uncertain=True,
                                result_summary={
                                    "result_origin": PUBLIC_RESULT_ORIGIN,
                                    "execution_mode": "public",
                                    "execution_completed_before_cancel": True,
                                },
                                run_result=None,
                            )
                        else:
                            raise
                except (JobStateConflictError, JobPersistenceError) as exc:
                    logger.warning(
                        "Failed finalizing public job %s: %s",
                        job.job_id,
                        type(exc).__name__,
                    )
                finally:
                    mgr.close()

        # 1. Verify immutable snapshot hash and structure
        try:
            inputs = json.loads(job.inputs_snapshot_json or "{}")
            if (
                not isinstance(inputs, dict)
                or canonical_fingerprint(inputs) != snap_sha
            ):
                fail_or_cancel(
                    terminal_status="FAILED",
                    error_code="snapshot_integrity_failed",
                    error_message="Job snapshot failed verification.",
                )
                return
            if job.job_type not in {"suite_run", "contextual_suite", "manual_lab"}:
                fail_or_cancel(
                    terminal_status="FAILED",
                    error_code="public_request_unsupported",
                    error_message="Job type is not supported for public execution.",
                )
                return
            collection, timeout_seconds = _collection_from_public_snapshot(
                job.job_type, inputs
            )
        except ValueError as exc:
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="public_request_unsupported",
                error_message=redact_sensitive_text(str(exc))[:240]
                or "Public request is not supported.",
            )
            return
        except Exception:
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="snapshot_integrity_failed",
                error_message="Job snapshot failed verification.",
            )
            return

        # 2. Re-verify project authorization and exact target origin before dispatch
        latest_project = self.cloud_repo.project_by_id(project_id)
        try:
            authorized_origin = authorize_public_project_execution(
                latest_project,
                self.cloud_repo,
                self.public_config,
                expected_origin=job.execution_target_origin,
            )
        except HTTPException as exc:
            detail_code = (
                exc.detail.get("code")
                if isinstance(exc.detail, dict)
                else "public_origin_not_authorized"
            )
            fail_or_cancel(
                terminal_status="FAILED",
                error_code=str(detail_code),
                error_message="Public target origin is no longer authorized.",
            )
            return

        # 3. Check if already canceled before starting transport
        with file_lock(workspace):
            mgr = DatabaseManager(db_path)
            try:
                current_rec = JobRepository(mgr).get_job(job.job_id)
                if current_rec is not None and (
                    current_rec.cancel_requested or current_rec.status == "CANCELING"
                ):
                    cancel_signal.set()
            finally:
                mgr.close()
        if cancel_signal.is_set():
            fail_or_cancel(
                terminal_status="CANCELED",
                error_code="job_canceled",
                error_message="Job canceled before execution started.",
            )
            return
        if self.stop_event.is_set():
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="interrupted_by_restart",
                error_message="Public execution job interrupted by shutdown.",
                outcome_uncertain=True,
            )
            return

        # 4. Concurrent lease heartbeat + DB cancel check thread
        hb_stop = threading.Event()
        lease_lost = threading.Event()
        deadline = time.monotonic() + timeout_seconds

        def heartbeat_loop() -> None:
            while not hb_stop.wait(self.heartbeat_interval_s):
                if (
                    self.stop_event.is_set()
                    or cancel_signal.is_set()
                    or lease_lost.is_set()
                ):
                    break
                try:
                    with file_lock(workspace):
                        mgr = DatabaseManager(db_path)
                        try:
                            updated = JobRepository(mgr).heartbeat_public_job(
                                job.job_id,
                                attempt_id,
                                lease_ttl_s=self.lease_ttl_s,
                            )
                        finally:
                            mgr.close()
                        if updated.lease_expires_at is not None:
                            self.cloud_repo.update_active_lease(
                                job.job_id, updated.lease_expires_at
                            )
                        if updated.cancel_requested or updated.status == "CANCELING":
                            cancel_signal.set()
                            break
                except Exception:
                    lease_lost.set()
                    cancel_signal.set()
                    break

        hb_thread = threading.Thread(
            target=heartbeat_loop,
            name=f"public-hb-{job.job_id[:8]}",
            daemon=True,
        )
        hb_thread.start()

        def should_abort() -> bool:
            return (
                cancel_signal.is_set()
                or lease_lost.is_set()
                or self.stop_event.is_set()
                or time.monotonic() >= deadline
            )

        def on_progress(current: int, total: int | None, message: str) -> None:
            if should_abort():
                raise JobCanceledError("Job cancellation or lease loss requested")
            try:
                with file_lock(workspace):
                    mgr = DatabaseManager(db_path)
                    try:
                        jrepo = JobRepository(mgr)
                        cur_rec = jrepo.get_job(job.job_id)
                        if cur_rec is not None and (
                            cur_rec.cancel_requested or cur_rec.status == "CANCELING"
                        ):
                            cancel_signal.set()
                            raise JobCanceledError("Job cancellation requested")
                        jrepo.progress_public_job(
                            job.job_id,
                            attempt_id,
                            current=current,
                            total=total,
                            stage="executing",
                            message=redact_sensitive_text(str(message or "")),
                        )
                    finally:
                        mgr.close()
            except JobCanceledError:
                raise
            except JobStateConflictError:
                lease_lost.set()
                cancel_signal.set()
                raise JobCanceledError("Public lease lost during progress") from None
            except Exception:
                lease_lost.set()
                cancel_signal.set()
                raise JobCanceledError("Failed persisting progress") from None

        # 5. Execute via _PublicRequestExecutor + RunService + ExecutionSafetyPolicy.read_only()
        raw_env = inputs.get("environment_snapshot")
        env_name = (
            str(raw_env.get("name"))
            if isinstance(raw_env, dict) and raw_env.get("name")
            else "public"
        )
        env_is_prod = (
            bool(raw_env.get("is_production", False))
            if isinstance(raw_env, dict)
            else False
        )
        runtime_env = Environment(
            name=env_name,
            variables={"base_url": authorized_origin},
            secrets=set(),
            is_production=env_is_prod,
        )
        safety_policy = ExecutionSafetyPolicy.read_only()
        transport = self.transport_factory(authorized_origin)
        req_executor = _PublicRequestExecutor(
            authorized_origin=authorized_origin,
            transport=transport,
            safety_policy=safety_policy,
            should_abort=should_abort,
        )
        run_service = RunService(
            executor=req_executor,
            safety_policy=safety_policy,
            max_run_duration_seconds=timeout_seconds,
        )
        try:
            run_result = run_service.run_collection(
                collection=collection,
                environment=runtime_env,
                module=inputs.get("module"),
                tags=inputs.get("tags"),
                include_proposed=False,
                safety_policy=safety_policy,
                on_progress=on_progress,
                should_abort=should_abort,
            )
        except JobCanceledError:
            hb_stop.set()
            hb_thread.join(timeout=2.0)
            if self.stop_event.is_set() and not (
                cancel_signal.is_set() and not lease_lost.is_set()
            ):
                fail_or_cancel(
                    terminal_status="FAILED",
                    error_code="interrupted_by_restart",
                    error_message="Public execution job interrupted by shutdown.",
                    outcome_uncertain=True,
                )
            elif lease_lost.is_set():
                fail_or_cancel(
                    terminal_status="FAILED",
                    error_code="public_lease_lost",
                    error_message="Public execution lease was lost during execution.",
                    outcome_uncertain=True,
                )
            elif not cancel_signal.is_set() and time.monotonic() >= deadline:
                fail_or_cancel(
                    terminal_status="FAILED",
                    error_code="execution_timed_out",
                    error_message="Public execution exceeded the job timeout.",
                )
            else:
                fail_or_cancel(
                    terminal_status="CANCELED",
                    error_code="job_canceled",
                    error_message="Public execution canceled.",
                )
            return
        except Exception as exc:
            hb_stop.set()
            hb_thread.join(timeout=2.0)
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="public_execution_failed",
                error_message=redact_sensitive_text(
                    f"Public execution failed: {type(exc).__name__}"
                ),
            )
            return
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)
            run_service.close()

        # Re-check lease/cancellation/shutdown before committing result
        if lease_lost.is_set():
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="public_lease_lost",
                error_message="Public execution lease was lost before completion.",
                outcome_uncertain=True,
            )
            return
        if cancel_signal.is_set():
            fail_or_cancel(
                terminal_status="CANCELED",
                error_code="job_canceled",
                error_message="Public execution canceled before completion.",
            )
            return
        if self.stop_event.is_set():
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="interrupted_by_restart",
                error_message="Public execution interrupted by shutdown.",
                outcome_uncertain=True,
            )
            return

        source_fps = (
            dict(inputs.get("source_fingerprints"))
            if isinstance(inputs.get("source_fingerprints"), dict)
            else dict(run_result.source_fingerprints or {})
        )
        sanitized_cases = [
            _sanitize_public_case(c, source_fps=source_fps) for c in run_result.results
        ]
        sanitized_run = replace(
            run_result,
            results=sanitized_cases,
            source_fingerprints=source_fps or None,
            environment_fingerprint=inputs.get("environment_fingerprint")
            or run_result.environment_fingerprint,
            selection_fingerprint=inputs.get("selection_fingerprint")
            or run_result.selection_fingerprint,
        )
        summary = {
            "result_origin": PUBLIC_RESULT_ORIGIN,
            "execution_mode": "public",
            "run_id": sanitized_run.run_id,
            "environment_name": sanitized_run.environment_name,
            "total_tests": sanitized_run.total_tests,
            "passed_tests": sanitized_run.passed_tests,
            "failed_tests": sanitized_run.failed_tests,
            "error_tests": sanitized_run.error_tests,
            "skipped_tests": sanitized_run.skipped_tests,
            "blocked_tests": sanitized_run.blocked_tests,
            "has_warnings": sanitized_run.has_warnings,
            "all_passed": sanitized_run.all_passed,
            "duration_ms": sanitized_run.duration_ms,
        }
        if sanitized_run.timed_out or time.monotonic() >= deadline:
            fail_or_cancel(
                terminal_status="FAILED",
                error_code="execution_timed_out",
                error_message="Public execution exceeded the job timeout.",
                run_result=sanitized_run,
                summary=summary,
            )
            return

        fail_or_cancel(
            terminal_status="COMPLETED",
            error_code=None,
            error_message=None,
            run_result=sanitized_run,
            summary=summary,
        )
