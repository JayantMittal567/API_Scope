"""Web security helpers: CSRF protection, path validation, and secret sanitization (Task 27).

Enforces mandatory web security requirements:
- Protection against Cross-Site Request Forgery (CSRF) on state-changing dashboard actions.
- Path traversal prevention on artifact and report downloads.
- Recursive secret redaction to prevent accidental exposure of tokens/credentials.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import time
import urllib.parse
from typing import Any

from apiscope.core.exceptions import PathTraversalError
from apiscope.core.logging_config import redact_sensitive_text

LOGIN_CSRF_COOKIE = "apiscope_login_csrf"
LOGIN_CSRF_TTL_SECONDS = 1800
CSRF_FUTURE_SKEW_SECONDS = 60


def resolve_csrf_secret(explicit_secret: str | None = None) -> str:
    """Validate a configured CSRF key or create one random process-local key."""
    if explicit_secret is None or explicit_secret == "":
        return (
            base64.urlsafe_b64encode(secrets.token_bytes(32))
            .decode("ascii")
            .rstrip("=")
        )
    if not explicit_secret.strip():
        raise ValueError("APISCOPE_CSRF_SECRET cannot contain only whitespace.")
    if len(explicit_secret) < 32:
        raise ValueError("APISCOPE_CSRF_SECRET must contain at least 32 characters.")
    return explicit_secret


def _mac(secret: str, domain: str, payload: str) -> str:
    return hmac.new(
        secret.encode(), f"{domain}{payload}".encode(), hashlib.sha256
    ).hexdigest()


def _valid_timestamp(timestamp: str, max_age_seconds: int, now: int) -> bool:
    if not timestamp.isascii() or not timestamp.isdecimal() or len(timestamp) > 12:
        return False
    issued = int(timestamp)
    return now - issued <= max_age_seconds and issued <= now + CSRF_FUTURE_SKEW_SECONDS


def generate_session_csrf_token(
    secret: str, session_token_hash: str, *, now: int | None = None
) -> str:
    """Create an independently usable CSRF token bound to a hashed session ID."""
    issued = str(int(time.time()) if now is None else now)
    nonce = secrets.token_urlsafe(18)
    payload = f"{session_token_hash}:{issued}.{nonce}"
    return f"{issued}.{nonce}.{_mac(secret, 'session:', payload)}"


def verify_session_csrf_token(
    token: str | None,
    secret: str,
    session_token_hash: str,
    max_age_seconds: int,
    *,
    now: int | None = None,
) -> bool:
    """Verify token structure, session binding, MAC and bounded timestamp."""
    if not isinstance(token, str):
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    issued, nonce, supplied = parts
    if not re.fullmatch(r"[A-Za-z0-9_-]+", nonce) or len(nonce) > 128:
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", supplied):
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", session_token_hash):
        return False
    if not _valid_timestamp(
        issued, max_age_seconds, int(time.time()) if now is None else now
    ):
        return False
    expected = _mac(secret, "session:", f"{session_token_hash}:{issued}.{nonce}")
    return hmac.compare_digest(supplied, expected)


def generate_login_csrf_cookie(
    secret: str, *, binding_id: str | None = None, now: int | None = None
) -> str:
    """Generate a signed pre-authentication binding cookie."""
    binding = binding_id or secrets.token_urlsafe(24)
    issued = str(int(time.time()) if now is None else now)
    return f"{binding}.{issued}.{_mac(secret, 'login_cookie:', f'{binding}:{issued}')}"


def verify_login_csrf_cookie(
    cookie: str | None, secret: str, *, now: int | None = None
) -> str | None:
    """Verify a login binding cookie and return its binding ID only if valid."""
    if not isinstance(cookie, str):
        return None
    parts = cookie.split(".")
    if len(parts) != 3:
        return None
    binding, issued, supplied = parts
    if not re.fullmatch(r"[A-Za-z0-9_-]+", binding) or len(binding) > 128:
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", supplied):
        return None
    current = int(time.time()) if now is None else now
    if not _valid_timestamp(issued, LOGIN_CSRF_TTL_SECONDS, current):
        return None
    expected = _mac(secret, "login_cookie:", f"{binding}:{issued}")
    return binding if hmac.compare_digest(supplied, expected) else None


def generate_login_csrf_form_token(
    secret: str, binding_id: str, *, now: int | None = None
) -> str:
    """Generate a form token bound to a verified login cookie binding."""
    issued = str(int(time.time()) if now is None else now)
    nonce = secrets.token_urlsafe(18)
    payload = f"{binding_id}:{issued}.{nonce}"
    return f"{issued}.{nonce}.{_mac(secret, 'login_form:', payload)}"


def generate_login_csrf_tokens(
    secret: str, existing_cookie: str | None = None, *, now: int | None = None
) -> tuple[str, str]:
    """Return a valid reusable binding cookie and a newly signed form token."""
    binding = verify_login_csrf_cookie(existing_cookie, secret, now=now)
    cookie = (
        existing_cookie
        if binding is not None and existing_cookie is not None
        else generate_login_csrf_cookie(secret, now=now)
    )
    binding = verify_login_csrf_cookie(cookie, secret, now=now)
    assert binding is not None
    return cookie, generate_login_csrf_form_token(secret, binding, now=now)


def verify_login_csrf_form_token(
    token: str | None,
    cookie: str | None,
    secret: str,
    *,
    now: int | None = None,
) -> bool:
    """Verify a form token against the signed binding cookie and login TTL."""
    binding = verify_login_csrf_cookie(cookie, secret, now=now)
    if binding is None or not isinstance(token, str):
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    issued, nonce, supplied = parts
    current = int(time.time()) if now is None else now
    if not re.fullmatch(r"[A-Za-z0-9_-]+", nonce) or len(nonce) > 128:
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", supplied):
        return False
    if not _valid_timestamp(issued, LOGIN_CSRF_TTL_SECONDS, current):
        return False
    expected = _mac(secret, "login_form:", f"{binding}:{issued}.{nonce}")
    return hmac.compare_digest(supplied, expected)


def _origin_tuple(value: str, *, require_origin: bool) -> tuple[str, str, int] | None:
    if (
        not value
        or value != value.strip()
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        if any(char.isspace() for char in parsed.netloc):
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if require_origin and (parsed.path or parsed.query or parsed.fragment):
            return None
        hostname = parsed.hostname.lower().rstrip(".")
        if not hostname or "," in hostname:
            return None
        try:
            hostname = ipaddress.ip_address(hostname).compressed
        except ValueError:
            # Numeric dotted hosts are IPv4 literals, not DNS names. Reject
            # malformed literals such as 999.1.1.1 instead of treating them
            # as ordinary hostnames.
            if ":" in hostname or re.fullmatch(r"[0-9.]+", hostname):
                return None
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme.lower() == "https" else 80
        if not 1 <= port <= 65535:
            return None
        return parsed.scheme.lower(), hostname, port
    except (ValueError, UnicodeError):
        return None


def validate_origin_referer(
    expected_host: str,
    request_scheme: str,
    origin: str | None,
    referer: str | None,
) -> bool:
    """Check supplied Origin/Referer against trusted ASGI scheme and Host."""
    if (
        not expected_host
        or expected_host != expected_host.strip()
        or "," in expected_host
    ):
        return False
    expected = _origin_tuple(f"{request_scheme}://{expected_host}", require_origin=True)
    if expected is None:
        return False
    if origin is not None:
        parsed_origin = _origin_tuple(origin, require_origin=True)
        if parsed_origin is None or parsed_origin != expected:
            return False
    if referer is not None:
        parsed_referer = _origin_tuple(referer, require_origin=False)
        if parsed_referer is None or parsed_referer != expected:
            return False
    return True


def generate_csrf_token(secret: str, session_id: str = "apiscope-local") -> str:
    """Generate a time-stamped, HMAC-signed CSRF token.

    Args:
        secret: Application or session secret key.
        session_id: Optional session identifier.

    Returns:
        URL-safe, signed CSRF token string.
    """
    ts = str(int(time.time()))
    payload = f"{session_id}:{ts}"
    signature = hmac.new(
        secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    raw = f"{payload}:{signature}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8")


def verify_csrf_token(
    token: str | None,
    secret: str,
    max_age_seconds: int = 86400,
) -> bool:
    """Verify that a CSRF token has a valid HMAC signature and has not expired.

    Args:
        token: The token string submitted via form or header.
        secret: Application or session secret key.
        max_age_seconds: Maximum allowed token lifetime (defaults to 24 hours).

    Returns:
        True if the token is authentic and within TTL, False otherwise.
    """
    if not token or not isinstance(token, str):
        return False

    try:
        raw = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        parts = raw.split(":")
        if len(parts) != 3:
            return False

        session_id, ts_str, signature = parts
        token_ts = int(ts_str)

        # Check expiry
        now = int(time.time())
        if now - token_ts > max_age_seconds or token_ts > now + 300:
            return False

        # Re-compute expected signature
        payload = f"{session_id}:{ts_str}"
        expected = hmac.new(
            secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(signature, expected)
    except Exception:
        return False


def validate_artifact_filename(filename: str) -> str:
    """Validate that a requested artifact filename is a safe, simple basename.

    Rejects directory separators, path traversal sequences ('..'), and null bytes.

    Args:
        filename: Requested artifact filename.

    Returns:
        Sanitized filename if valid.

    Raises:
        PathTraversalError: If traversal characters or invalid formats are detected.
    """
    if not filename or not isinstance(filename, str):
        raise PathTraversalError("Invalid empty artifact filename")

    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        raise PathTraversalError(
            f"Illegal path traversal characters in filename: '{filename}'"
        )

    clean = filename.strip()
    if clean.startswith("."):
        raise PathTraversalError(
            f"Access to hidden or dotfiles is forbidden: '{filename}'"
        )

    return clean


def sanitize_display_context(data: Any) -> Any:
    """Recursively redact sensitive text (tokens, passwords, keys) across data structures."""
    if isinstance(data, str):
        return redact_sensitive_text(data)
    elif isinstance(data, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in data.items():
            k_clean = redact_sensitive_text(k) if isinstance(k, str) else k
            k_lower = str(k).lower() if isinstance(k, str) else ""
            if any(
                s in k_lower
                for s in (
                    "token",
                    "password",
                    "secret",
                    "api_key",
                    "apikey",
                    "credential",
                )
            ):
                sanitized[k_clean] = "***"
            else:
                sanitized[k_clean] = sanitize_display_context(v)
        return sanitized
    elif isinstance(data, list):
        return [sanitize_display_context(item) for item in data]
    elif isinstance(data, tuple):
        return tuple(sanitize_display_context(item) for item in data)
    elif hasattr(data, "to_dict") and callable(data.to_dict):
        try:
            return sanitize_display_context(data.to_dict())
        except Exception:
            return data
    return data
