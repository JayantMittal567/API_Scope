"""Bounded, sanitized evidence construction for JobResultSubmission (§7)."""

from __future__ import annotations

import json
import math
import urllib.parse
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from apiscope.core.logging_config import (
    REDACTED_HEADER_VALUE,
    is_sensitive_header_name,
    mask_public_headers,
    redact_sensitive_text,
)
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.definitions.environment import Environment
from apiscope_agent.constants import (
    MAX_ASSERTION_MESSAGE_BYTES,
    MAX_ASSERTION_VALUE_BYTES,
    MAX_CASES_PER_RUN,
    MAX_ERROR_CODE_CHARS,
    MAX_ERROR_MESSAGE_BYTES,
    MAX_EXTRACTED_VALUE_BYTES,
    MAX_EXTRACTION_ERROR_BYTES,
    MAX_RESULT_BODY_BYTES,
    MAX_SKIP_REASON_BYTES,
)

_SECRET_KEY_TERMS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "passwd",
    "credential",
)


def _is_secret_key(key: str) -> bool:
    low = key.casefold()
    return any(term in low for term in _SECRET_KEY_TERMS)


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate text cleanly at UTF-8 byte boundary."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated, True


def sanitize_text(
    text: str | None,
    *,
    env: Environment | None,
    secret_values: Sequence[str],
    max_bytes: int,
    reasons: set[str],
) -> str | None:
    """Redact environment secrets, local secret values, and patterns; bound UTF-8 bytes."""
    if text is None:
        return None
    raw = str(text)
    sanitized = raw
    if env is not None:
        sanitized = env.redact_secrets(sanitized)
    for secret in secret_values:
        if not secret:
            continue
        if len(secret) >= 4:
            if secret in sanitized:
                sanitized = sanitized.replace(secret, "***")
        elif sanitized == secret or secret in sanitized:
            sanitized = "***"
    sanitized = redact_sensitive_text(sanitized)
    if sanitized != raw:
        reasons.add("secrets_redacted")
    bounded, was_truncated = truncate_utf8(sanitized, max_bytes)
    if was_truncated:
        reasons.add("diagnostic_text_truncated")
    return bounded


def sanitize_url_origin_path(
    url: str,
    *,
    env: Environment | None,
    secret_values: Sequence[str],
    reasons: set[str],
) -> str:
    """Return origin + path only (no query, fragment, or userinfo), with secrets redacted."""
    raw = str(url or "")
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        cleaned = sanitize_text(
            raw.split("?", 1)[0].split("#", 1)[0],
            env=env,
            secret_values=secret_values,
            max_bytes=2048,
            reasons=reasons,
        )
        return cleaned or ""

    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        reasons.add("url_query_or_userinfo_omitted")

    if parsed.scheme and parsed.hostname:
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        origin_path = urllib.parse.urlunsplit(
            (parsed.scheme, netloc, parsed.path, "", "")
        )
    else:
        origin_path = parsed.path

    cleaned = sanitize_text(
        origin_path,
        env=env,
        secret_values=secret_values,
        max_bytes=2048,
        reasons=reasons,
    )
    return cleaned or ""


def sanitize_headers(
    headers: Mapping[str, Any],
    *,
    env: Environment | None,
    secret_values: Sequence[str],
    reasons: set[str],
) -> dict[str, str]:
    """Mask sensitive header names and redact any secret values from remaining headers."""
    public = mask_public_headers(dict(headers))
    cleaned: dict[str, str] = {}
    for k, v in public.items():
        if is_sensitive_header_name(k) or v == REDACTED_HEADER_VALUE:
            cleaned[str(k)] = REDACTED_HEADER_VALUE
            reasons.add("sensitive_headers_masked")
        else:
            safe_val = sanitize_text(
                str(v),
                env=env,
                secret_values=secret_values,
                max_bytes=512,
                reasons=reasons,
            )
            cleaned[str(k)] = safe_val or ""
    return cleaned


def _sanitize_scalar_or_json(
    value: Any,
    *,
    env: Environment | None,
    secret_values: Sequence[str],
    max_bytes: int,
    reasons: set[str],
) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return sanitize_text(
            value,
            env=env,
            secret_values=secret_values,
            max_bytes=max_bytes,
            reasons=reasons,
        )
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        encoded = str(value)
    return sanitize_text(
        encoded,
        env=env,
        secret_values=secret_values,
        max_bytes=max_bytes,
        reasons=reasons,
    )


def _finite_non_negative(value: float | int | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def sanitize_case_result(
    case: CaseResult,
    *,
    env: Environment | None,
    secret_values: Sequence[str],
    reasons: set[str],
) -> dict[str, Any]:
    """Convert CaseResult to §7 sanitized wire case dict without raw response body."""
    if case.response_body:
        reasons.add("raw_response_body_omitted")

    sanitized_assertions: list[dict[str, Any]] = []
    for item in case.assertion_results:
        entry = dict(item) if isinstance(item, dict) else item.to_dict()
        sanitized_assertions.append(
            {
                "type": str(
                    entry.get("type") or entry.get("assertion_type") or "unknown"
                )[:64],
                "passed": bool(entry.get("passed", False)),
                "expected": _sanitize_scalar_or_json(
                    entry.get("expected"),
                    env=env,
                    secret_values=secret_values,
                    max_bytes=MAX_ASSERTION_VALUE_BYTES,
                    reasons=reasons,
                ),
                "actual": _sanitize_scalar_or_json(
                    entry.get("actual"),
                    env=env,
                    secret_values=secret_values,
                    max_bytes=MAX_ASSERTION_VALUE_BYTES,
                    reasons=reasons,
                ),
                "message": sanitize_text(
                    str(entry.get("message", "")),
                    env=env,
                    secret_values=secret_values,
                    max_bytes=MAX_ASSERTION_MESSAGE_BYTES,
                    reasons=reasons,
                )
                or "",
                "evaluation_error": bool(entry.get("evaluation_error", False)),
            }
        )

    safe_extracted: dict[str, Any] = {}
    env_secrets = env.secrets if env is not None else set()
    for k, v in case.extracted_variables.items():
        key_str = str(k)
        if key_str in env_secrets or _is_secret_key(key_str):
            reasons.add("secrets_redacted")
            continue
        safe_extracted[key_str] = _sanitize_scalar_or_json(
            v,
            env=env,
            secret_values=secret_values,
            max_bytes=MAX_EXTRACTED_VALUE_BYTES,
            reasons=reasons,
        )

    safe_extraction_errors = [
        sanitize_text(
            err,
            env=env,
            secret_values=secret_values,
            max_bytes=MAX_EXTRACTION_ERROR_BYTES,
            reasons=reasons,
        )
        or ""
        for err in case.extraction_errors
    ]

    return {
        "test_name": str(case.test_name),
        "module": str(case.module),
        "tags": [str(t) for t in case.tags],
        "status": case.status.value,
        "verified": bool(case.verified),
        "method": str(case.method),
        "url": sanitize_url_origin_path(
            case.url, env=env, secret_values=secret_values, reasons=reasons
        ),
        "status_code": case.status_code,
        "elapsed_ms": _finite_non_negative(case.elapsed_ms),
        "request_headers": sanitize_headers(
            case.request_headers, env=env, secret_values=secret_values, reasons=reasons
        ),
        "response_headers": sanitize_headers(
            case.response_headers, env=env, secret_values=secret_values, reasons=reasons
        ),
        "assertion_results": sanitized_assertions,
        "extracted_variables": safe_extracted,
        "extraction_errors": safe_extraction_errors,
        "error_message": sanitize_text(
            case.error_message,
            env=env,
            secret_values=secret_values,
            max_bytes=MAX_ERROR_MESSAGE_BYTES,
            reasons=reasons,
        ),
        "skip_reason": sanitize_text(
            case.skip_reason,
            env=env,
            secret_values=secret_values,
            max_bytes=MAX_SKIP_REASON_BYTES,
            reasons=reasons,
        ),
        "row_index": case.row_index,
        "correlation_id": str(case.correlation_id or ""),
        "dispatch_attempted": case.dispatch_attempted,
        "assertion_passed": case.assertion_passed,
        "assertion_evaluation_error": case.assertion_evaluation_error,
        "policy_blocked": bool(case.policy_blocked),
        "source_ref": case.source_ref,
        "source_fingerprint": case.source_fingerprint,
        "parameter_fingerprint": case.parameter_fingerprint,
    }


def sanitize_run_result(
    run: RunResult,
    *,
    env: Environment | None,
    secret_values: Sequence[str],
    snapshot_source_fingerprints: dict[str, str] | None = None,
    snapshot_env_fingerprint: str | None = None,
    snapshot_selection_fingerprint: str | None = None,
    reasons: set[str],
) -> dict[str, Any]:
    """Serialize RunResult into §7 bounded sanitized wire format."""
    raw_cases = list(run.results)
    if len(raw_cases) > MAX_CASES_PER_RUN:
        raw_cases = raw_cases[:MAX_CASES_PER_RUN]
        reasons.add("cases_truncated")

    serialized_cases = [
        sanitize_case_result(c, env=env, secret_values=secret_values, reasons=reasons)
        for c in raw_cases
    ]

    passed = sum(1 for c in raw_cases if c.status == CaseStatus.PASSED)
    failed = sum(1 for c in raw_cases if c.status == CaseStatus.FAILED)
    errors = sum(
        1
        for c in raw_cases
        if c.status in {CaseStatus.ERROR, CaseStatus.CLEANUP_FAILED}
    )
    skipped = sum(1 for c in raw_cases if c.status == CaseStatus.SKIPPED)
    blocked = sum(1 for c in raw_cases if c.status == CaseStatus.BLOCKED)

    duration = _finite_non_negative(run.duration_ms)
    if duration is None:
        duration = 0.0

    started_iso = (
        run.started_at.astimezone(UTC).isoformat()
        if isinstance(run.started_at, datetime)
        else str(run.started_at)
    )
    finished_iso = (
        run.finished_at.astimezone(UTC).isoformat()
        if isinstance(run.finished_at, datetime)
        else str(run.finished_at)
    )

    source_fps = dict(snapshot_source_fingerprints or run.source_fingerprints or {})
    env_fp = run.environment_fingerprint or snapshot_env_fingerprint
    sel_fp = run.selection_fingerprint or snapshot_selection_fingerprint

    return {
        "run_id": str(run.run_id),
        "environment_name": run.environment_name,
        "started_at": started_iso,
        "finished_at": finished_iso,
        "duration_ms": duration,
        "total_tests": len(serialized_cases),
        "passed_tests": passed,
        "failed_tests": failed,
        "error_tests": errors,
        "skipped_tests": skipped,
        "blocked_tests": blocked,
        "timed_out": bool(run.timed_out),
        "has_warnings": bool(run.has_warnings),
        "source_fingerprints": source_fps,
        "environment_fingerprint": env_fp,
        "selection_fingerprint": sel_fp,
        "cases": serialized_cases,
    }


def build_result_submission(
    *,
    job_id: str,
    attempt_id: str,
    snapshot_sha256: str,
    terminal_status: str,
    error_code: str | None = None,
    error_message: str | None = None,
    run_payload: dict[str, Any] | None = None,
    mutation_payload: dict[str, Any] | None = None,
    env: Environment | None = None,
    secret_values: Sequence[str] = (),
    reasons: set[str] | None = None,
) -> dict[str, Any]:
    """Assemble and size-check the §7 JobResultSubmission wire payload."""
    omitted_reasons = set(reasons or set())
    safe_code = error_code[:MAX_ERROR_CODE_CHARS] if error_code else None
    safe_message = sanitize_text(
        error_message,
        env=env,
        secret_values=secret_values,
        max_bytes=MAX_ERROR_MESSAGE_BYTES,
        reasons=omitted_reasons,
    )
    reason_list = sorted(omitted_reasons)

    submission: dict[str, Any] = {
        "attempt_id": attempt_id,
        "idempotency_key": f"{job_id}:{attempt_id}",
        "snapshot_sha256": snapshot_sha256,
        "terminal_status": terminal_status,
        "error_code": safe_code,
        "error_message": safe_message,
        "evidence_omitted": bool(reason_list),
        "omitted_evidence_reasons": reason_list,
        "run": run_payload,
        "mutation": mutation_payload,
    }

    encoded = json.dumps(
        submission, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if len(encoded) > MAX_RESULT_BODY_BYTES:
        # Shrink assertion actual/expected if near the 2 MiB wire cap while keeping counts intact.
        if isinstance(submission.get("run"), dict) and isinstance(
            submission["run"].get("cases"), list
        ):
            for case in submission["run"]["cases"]:
                for ar in case.get("assertion_results", []):
                    ar["actual"] = None
                    ar["expected"] = None
            omitted_reasons.add("large_assertion_values_omitted")
            submission["evidence_omitted"] = True
            submission["omitted_evidence_reasons"] = sorted(omitted_reasons)
            encoded = json.dumps(
                submission, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        if len(encoded) > MAX_RESULT_BODY_BYTES:
            raise ValueError("Sanitized result payload exceeds 2 MiB wire limit.")

    return submission
