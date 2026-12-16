"""Password and server-side session primitives for the dashboard."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from datetime import UTC, datetime, timedelta

SESSION_COOKIE = "apiscope_session"


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def hash_password(password: str) -> tuple[bytes, bytes]:
    salt = secrets.token_bytes(16)
    return salt, hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def verify_password(password: str, salt: bytes, digest: bytes) -> bool:
    return hmac.compare_digest(
        hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1), digest
    )


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def session_times(ttl: int) -> tuple[str, str]:
    now = datetime.now(UTC)
    return now.isoformat(), (now + timedelta(seconds=ttl)).isoformat()
