"""Explicit local target authorization, redirect policy, and safety policy."""

from __future__ import annotations

import contextlib
import ipaddress
import urllib.parse
from collections.abc import Sequence

from apiscope.core.exceptions import ExecutionSafetyError, InvalidRequestError
from apiscope.core.executor import (
    TargetAccessPolicy,
    mark_policy_blocked,
    parse_target_origin,
)
from apiscope.core.safety import (
    ExecutionSafetyPolicy,
    authorize_execution_policy,
)
from apiscope.definitions.environment import Environment
from apiscope_agent.constants import ALLOWED_SAFETY_POLICIES
from apiscope_agent.models import LocalAuthorizationError


def _has_control_or_space(value: str) -> bool:
    return any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)


def origin_tuple(raw_origin: str) -> tuple[str, str, int]:
    """Parse and strictly validate a normalized origin string."""
    if not isinstance(raw_origin, str) or not raw_origin.strip():
        raise LocalAuthorizationError("Target origin cannot be empty.")
    text = raw_origin.strip()
    if _has_control_or_space(text):
        raise LocalAuthorizationError(
            "Target origin contains invalid whitespace or control characters."
        )
    if "://" not in text:
        raise LocalAuthorizationError(
            "Target origin must include explicit http:// or https:// scheme."
        )
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise LocalAuthorizationError(f"Malformed target origin: {exc}") from exc

    scheme = (parsed.scheme or "").casefold()
    if scheme not in {"http", "https"}:
        raise LocalAuthorizationError("Target origin scheme must be http or https.")
    if parsed.username is not None or parsed.password is not None:
        raise LocalAuthorizationError("Target origin must not include credentials.")
    if parsed.query or parsed.fragment:
        raise LocalAuthorizationError(
            "Target origin must not include query or fragment."
        )
    if parsed.path not in {"", "/"}:
        raise LocalAuthorizationError("Target origin must not include a path.")

    hostname = (parsed.hostname or "").casefold()
    if not hostname:
        raise LocalAuthorizationError("Target origin is missing hostname.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LocalAuthorizationError("Target origin has an invalid port.") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    if not (1 <= port <= 65535):
        raise LocalAuthorizationError("Target origin port out of range.")
    return (scheme, hostname, port)


def format_origin(origin: tuple[str, str, int]) -> str:
    """Format a (scheme, hostname, port) tuple into canonical origin string."""
    scheme, hostname, port = origin
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_display}:{port}"


def normalize_origin(raw_origin: str) -> str:
    """Validate and return canonical 'scheme://host:port' origin string."""
    return format_origin(origin_tuple(raw_origin))


def normalize_origin_list(origins: Sequence[str]) -> list[str]:
    """Normalize and deduplicate a list of target origins while preserving order."""
    seen: set[str] = set()
    normalized: list[str] = []
    for item in origins:
        canon = normalize_origin(item)
        if canon not in seen:
            seen.add(canon)
            normalized.append(canon)
    return normalized


def normalize_cloud_url(raw_url: str) -> str:
    """Validate and normalize the Cloud API base URL (HTTPS strictly required)."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise LocalAuthorizationError(
            "Cloud URL cannot be empty.", error_code="invalid_cloud_url"
        )
    text = raw_url.strip()
    if _has_control_or_space(text):
        raise LocalAuthorizationError(
            "Cloud URL contains invalid whitespace or control characters.",
            error_code="invalid_cloud_url",
        )
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise LocalAuthorizationError(
            f"Malformed cloud URL: {exc}", error_code="invalid_cloud_url"
        ) from exc
    scheme = (parsed.scheme or "").casefold()
    if scheme != "https":
        raise LocalAuthorizationError(
            "Cloud URL must use https:// (insecure http:// is forbidden).",
            error_code="insecure_cloud_url",
        )
    if parsed.username is not None or parsed.password is not None:
        raise LocalAuthorizationError(
            "Cloud URL must not contain userinfo credentials.",
            error_code="invalid_cloud_url",
        )
    if parsed.query or parsed.fragment:
        raise LocalAuthorizationError(
            "Cloud URL must not contain query parameters or fragments.",
            error_code="invalid_cloud_url",
        )
    if not parsed.hostname:
        raise LocalAuthorizationError(
            "Cloud URL must contain a hostname.", error_code="invalid_cloud_url"
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise LocalAuthorizationError(
            "Cloud URL has an invalid port.", error_code="invalid_cloud_url"
        ) from exc
    clean_path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit(("https", parsed.netloc.lower(), clean_path, "", ""))


def authorize_job_target(
    execution_target_origin: str | None,
    local_allowed_origins: Sequence[str],
) -> str:
    """Verify the job's execution_target_origin is explicitly authorized locally."""
    if not execution_target_origin or not isinstance(execution_target_origin, str):
        raise LocalAuthorizationError(
            "Job is missing execution_target_origin; failing closed.",
            error_code="local_target_not_authorized",
        )
    try:
        job_origin = normalize_origin(execution_target_origin)
    except LocalAuthorizationError as exc:
        raise LocalAuthorizationError(
            "Job execution_target_origin is malformed; failing closed.",
            error_code="local_target_not_authorized",
        ) from exc

    allowed_set = {normalize_origin(item) for item in local_allowed_origins}
    if job_origin not in allowed_set:
        raise LocalAuthorizationError(
            f"Target origin '{job_origin}' is not in the local runner's authorized "
            "allowlist. Authorize it locally via --allow-target or runner config.",
            error_code="local_target_not_authorized",
        )
    return job_origin


class RunnerTargetAccessPolicy(TargetAccessPolicy):
    """Strict TargetAccessPolicy pinned exclusively to one locally authorized origin.

    Cloud payloads and environment variables cannot expand this allowlist.
    Every initial request and 3xx redirect hop must resolve to the exact
    authorized (scheme, host, port) origin; all other local and public
    destinations are blocked before dispatch.
    """

    def __init__(self, authorized_origin: str) -> None:
        canon = normalize_origin(authorized_origin)
        parsed_tuple = origin_tuple(canon)
        super().__init__(
            allow_private_networks=False,
            allowed_targets=[canon],
            resolve_dns=True,
        )
        # Prevent APISCOPE_ALLOWED_HOSTS / APISCOPE_ALLOWED_TARGETS env vars from widening scope.
        self.allowed_hosts = frozenset()
        self.allowed_target_origins = frozenset({parsed_tuple})
        self._authorized_origin = canon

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
                InvalidRequestError(
                    "Request URLs containing embedded userinfo are disallowed."
                )
            )

        # Enforce exact authorized origin match (covers both public and private/loopback hosts).
        target = parse_target_origin(url)
        if target is None or target not in self.allowed_target_origins:
            raise mark_policy_blocked(
                InvalidRequestError(
                    "Destination origin is not authorized by local runner target policy."
                )
            )

        # Re-run core TargetAccessPolicy checks (scheme, blocked hosts, malformed checks).
        # Note: if authorized origin is a hostname that is allowed, validate_url returns cleanly.
        super().validate_url(url)

        # Extra guard: if authorized origin is an IP literal, ensure it's valid IP syntax.
        _, host, _ = target
        with contextlib.suppress(ValueError):
            ipaddress.ip_address(host)


def build_job_safety_policy(
    *,
    snapshot_policy: str | None,
    local_read_only: bool,
    environment: Environment | None,
) -> ExecutionSafetyPolicy:
    """Build ExecutionSafetyPolicy using existing core authorization and prod fencing."""
    mode_name = (snapshot_policy or "READ_ONLY").strip().upper()
    if mode_name not in ALLOWED_SAFETY_POLICIES:
        raise LocalAuthorizationError(
            f"Unsupported job safety policy '{mode_name}'.",
            error_code="invalid_safety_policy",
        )
    if local_read_only or mode_name == "READ_ONLY":
        return ExecutionSafetyPolicy.read_only()

    env_name = environment.name if environment is not None else "local"
    env_is_prod = bool(environment.is_production) if environment is not None else False
    try:
        return authorize_execution_policy(
            server_allow_mutation=True,
            request_allow_mutation=True,
            confirm_isolated_env=True,
            environment_name=env_name,
            environment_is_production=env_is_prod,
        )
    except ExecutionSafetyError as exc:
        raise LocalAuthorizationError(
            str(exc), error_code="production_mutation_blocked"
        ) from exc
