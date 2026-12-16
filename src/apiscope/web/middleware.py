"""Pure ASGI authentication, CSRF and response security boundary."""

from __future__ import annotations

import sqlite3
import urllib.parse
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import SessionRepository
from apiscope.web.auth import SESSION_COOKIE, token_hash
from apiscope.web.security import (
    LOGIN_CSRF_COOKIE,
    validate_origin_referer,
    verify_login_csrf_cookie,
    verify_login_csrf_form_token,
    verify_session_csrf_token,
)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_CSRF_BODY_BYTES = 64 * 1024
SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
    (b"pragma", b"no-cache"),
)


class CsrfAuthMiddleware:
    """Authenticate first, validate unsafe requests, and add security headers."""

    def __init__(
        self,
        app: Any,
        *,
        db_path: str,
        csrf_secret: str,
        session_ttl: int,
        cookie_secure: bool,
    ) -> None:
        self.app = app
        self.db_path = db_path
        self.csrf_secret = csrf_secret
        self.session_ttl = session_ttl
        self.cookie_secure = cookie_secure

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def secured_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                names = {key.lower() for key, _ in headers}
                headers.extend(
                    (key, value) for key, value in SECURITY_HEADERS if key not in names
                )
                message["headers"] = headers
            await send(message)

        path = scope.get("path", "/")
        method = scope.get("method", "GET").upper()
        is_login_submission = path == "/login" and method == "POST"
        public = (path, method) in {
            ("/healthz", "GET"),
            ("/login", "GET"),
            ("/login", "POST"),
        }
        cookies = _parse_cookies(scope.get("headers", []))
        session = cookies.get(SESSION_COOKIE, "")
        session_id_hash: str | None = None

        if not public:
            try:
                db = DatabaseManager(self.db_path)
                try:
                    valid = bool(
                        session
                        and SessionRepository(db).valid(
                            token_hash(session), datetime.now(UTC).isoformat()
                        )
                    )
                finally:
                    db.close()
            except (sqlite3.Error, OSError):
                valid = False
            if not valid:
                await self._unauthenticated(scope, receive, secured_send, path, method)
                return
            session_id_hash = token_hash(session)
            scope.setdefault("state", {})["session_hash"] = session_id_hash

        if method not in SAFE_METHODS:
            valid_origin = _validate_request_origin(scope)
            if not valid_origin:
                await _json_error(
                    scope, receive, secured_send, 403, "Invalid request origin"
                )
                return

            headers = scope.get("headers", [])
            csrf_headers = [
                value for name, value in headers if name.lower() == b"x-csrf-token"
            ]
            if len(csrf_headers) > 1:
                await _json_error(
                    scope, receive, secured_send, 403, "Invalid CSRF token"
                )
                return
            header_token = csrf_headers[0].decode("latin-1") if csrf_headers else None
            body_token: str | None = None
            downstream_receive = receive
            if header_token is None or is_login_submission:
                collected = await _collect_body(receive)
                if collected is None:
                    await _json_error(
                        scope, receive, secured_send, 400, "Invalid request body"
                    )
                    return
                events, body = collected
                if len(body) > MAX_CSRF_BODY_BYTES:
                    await _json_error(
                        scope, receive, secured_send, 413, "Request body too large"
                    )
                    return
                downstream_receive = _replay_receive(events, receive)
                content_type = (
                    _header(headers, b"content-type").split(";", 1)[0].strip().lower()
                )
                if content_type == "application/x-www-form-urlencoded":
                    values = urllib.parse.parse_qs(
                        body.decode("utf-8", errors="replace"),
                        keep_blank_values=True,
                    ).get("csrf_token", [])
                    if len(values) == 1:
                        body_token = values[0]
                elif content_type == "multipart/form-data":
                    request = Request(scope, receive=_replay_receive(events, receive))
                    try:
                        form = await request.form(max_files=5, max_fields=100)
                        values = form.getlist("csrf_token")
                        if len(values) == 1 and isinstance(values[0], str):
                            body_token = values[0]
                    except Exception:
                        body_token = None
                    finally:
                        await request.close()

            if is_login_submission:
                binding = verify_login_csrf_cookie(
                    cookies.get(LOGIN_CSRF_COOKIE), self.csrf_secret
                )
                if not binding or not verify_login_csrf_form_token(
                    body_token, cookies.get(LOGIN_CSRF_COOKIE), self.csrf_secret
                ):
                    await _json_error(
                        scope, receive, secured_send, 403, "Invalid CSRF token"
                    )
                    return
            elif session_id_hash is None or not verify_session_csrf_token(
                header_token or body_token,
                self.csrf_secret,
                session_id_hash,
                self.session_ttl,
            ):
                await _json_error(
                    scope, receive, secured_send, 403, "Invalid CSRF token"
                )
                return

        await self.app(
            scope,
            downstream_receive if method not in SAFE_METHODS else receive,
            secured_send,
        )

    async def _unauthenticated(
        self, scope: dict[str, Any], receive: Any, send: Any, path: str, method: str
    ) -> None:
        if (
            path.startswith("/api/")
            or path.startswith("/artifacts/")
            or path.endswith("/download")
            or method != "GET"
        ):
            await _json_error(scope, receive, send, 401, "Authentication required")
            return
        query = scope.get("query_string", b"").decode("latin-1")
        target = path + ("?" + query if query else "")
        location = "/login?next=" + urllib.parse.quote(target, safe="/?=&")
        await RedirectResponse(location, status_code=303)(scope, receive, send)


def _parse_cookies(headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    cookie_headers = [
        value.decode("latin-1") for name, value in headers if name.lower() == b"cookie"
    ]
    parsed: dict[str, str] = {}
    for header in cookie_headers:
        cookie = SimpleCookie()
        try:
            cookie.load(header)
        except Exception:
            continue
        parsed.update({name: morsel.value for name, morsel in cookie.items()})
    return parsed


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> str:
    values = [value.decode("latin-1") for key, value in headers if key.lower() == name]
    return values[0] if len(values) == 1 else ""


def _validate_request_origin(scope: dict[str, Any]) -> bool:
    headers = scope.get("headers", [])
    hosts = [value for name, value in headers if name.lower() == b"host"]
    origins = [value for name, value in headers if name.lower() == b"origin"]
    referers = [value for name, value in headers if name.lower() == b"referer"]
    if len(hosts) != 1 or len(origins) > 1 or len(referers) > 1:
        return False
    try:
        host = hosts[0].decode("ascii")
        origin = origins[0].decode("latin-1") if origins else None
        referer = referers[0].decode("latin-1") if referers else None
    except UnicodeDecodeError:
        return False
    if any(
        any(ord(char) < 32 or ord(char) == 127 for char in value)
        for value in (host, origin or "", referer or "")
    ):
        return False
    return validate_origin_referer(host, scope.get("scheme", ""), origin, referer)


async def _collect_body(receive: Any) -> tuple[list[dict[str, Any]], bytes] | None:
    events: list[dict[str, Any]] = []
    chunks: list[bytes] = []
    total = 0
    while True:
        event = await receive()
        if event["type"] == "http.disconnect":
            return None
        if event["type"] != "http.request":
            continue
        copied = dict(event)
        body = copied.get("body", b"")
        chunks.append(body)
        total += len(body)
        events.append(copied)
        if total > MAX_CSRF_BODY_BYTES:
            return events, b"x" * (MAX_CSRF_BODY_BYTES + 1)
        if not copied.get("more_body", False):
            return events, b"".join(chunks)


def _replay_receive(events: list[dict[str, Any]], receive: Any) -> Any:
    iterator = iter(events)

    async def replay() -> dict[str, Any]:
        try:
            return next(iterator)
        except StopIteration:
            return await receive()

    return replay


async def _json_error(
    scope: dict[str, Any], receive: Any, send: Any, code: int, message: str
) -> None:
    await JSONResponse({"error": message}, status_code=code)(scope, receive, send)
