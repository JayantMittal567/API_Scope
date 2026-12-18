"""End-to-end tests for the centralized ASGI authentication and CSRF boundary."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request
from fastapi.testclient import TestClient

from apiscope.web.app import DashboardConfig, create_web_app
from apiscope.web.auth import token_hash
from apiscope.web.security import (
    generate_login_csrf_cookie,
    generate_login_csrf_form_token,
    generate_session_csrf_token,
    verify_login_csrf_cookie,
)
from tests.conftest import TEST_CSRF_SECRET, AuthenticatedTestClient

PASSWORD = "test-dashboard-password-for-suite"
SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
    "cache-control": "no-store",
    "pragma": "no-cache",
}


def _app(tmp_path: Path):
    app = create_web_app(DashboardConfig(db_path=tmp_path / "csrf.db"))

    async def echo(request: Request):
        return {"body": (await request.body()).decode("utf-8")}

    for method in ("POST", "PUT", "PATCH", "DELETE"):
        app.add_api_route(f"/api/future-{method.lower()}", echo, methods=[method])
    return app


def _login(client: TestClient, *, password: str = PASSWORD, next_path: str = "/"):
    page = client.get("/login")
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match
    return client.post(
        "/login",
        data={"password": password, "next": next_path, "csrf_token": match.group(1)},
        follow_redirects=False,
    )


def _csrf(client: TestClient, *, issued_at: int | None = None) -> str:
    if "apiscope_session" not in client.cookies:
        client.get("/")
    token = client.cookies["apiscope_session"]
    return generate_session_csrf_token(
        TEST_CSRF_SECRET, token_hash(token), **({"now": issued_at} if issued_at else {})
    )


def test_authentication_runs_before_csrf_and_valid_token_reaches_future_route(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as anonymous:
        denied = anonymous.post("/api/future-post")
        assert denied.status_code == 401
        assert denied.json() == {"error": "Authentication required"}
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        missing = client.post("/api/future-post", headers={"X-CSRF-Token": ""})
        assert missing.status_code == 403
        accepted = client.post("/api/future-post", content="kept")
        assert accepted.status_code == 200
        assert accepted.json() == {"body": "kept"}


def test_all_future_unsafe_methods_are_automatically_protected(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            rejected = client.request(
                method,
                f"/api/future-{method.lower()}",
                headers={"X-CSRF-Token": "bad"},
            )
            assert rejected.status_code == 403
            accepted = client.request(method, f"/api/future-{method.lower()}")
            assert accepted.status_code == 200


def test_authenticated_csrf_rejects_tampered_expired_wrong_session_and_login_tokens(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        client.get("/")
        session = client.cookies["apiscope_session"]
        expired = generate_session_csrf_token(
            TEST_CSRF_SECRET, token_hash(session), now=1
        )
        other_session = generate_session_csrf_token(TEST_CSRF_SECRET, "a" * 64)
        client.get("/login")
        login_cookie = client.cookies["apiscope_login_csrf"]
        binding = verify_login_csrf_cookie(login_cookie, TEST_CSRF_SECRET)
        assert binding
        login_token = generate_login_csrf_form_token(TEST_CSRF_SECRET, binding)
        tokens = ["tampered", expired, other_session, login_token]
        for token in tokens:
            response = client.post("/api/future-post", headers={"X-CSRF-Token": token})
            assert response.status_code == 403


def test_origin_policy_and_same_origin_or_missing_origin(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        token = _csrf(client)
        for headers in (
            {"X-CSRF-Token": token, "Origin": "https://evil.example"},
            {"X-CSRF-Token": token, "Origin": "null"},
            {"X-CSRF-Token": token, "Referer": "not a url"},
            {
                "X-CSRF-Token": token,
                "Origin": "http://testserver",
                "Referer": "http://evil.example/",
            },
            {
                "X-CSRF-Token": token,
                "Origin": "https://testserver",
                "X-Forwarded-Proto": "https",
            },
        ):
            assert client.post("/api/future-post", headers=headers).status_code == 403
        assert (
            client.post(
                "/api/future-post",
                headers={"X-CSRF-Token": token, "Origin": "http://testserver"},
            ).status_code
            == 200
        )
        assert (
            client.post("/api/future-post", headers={"X-CSRF-Token": token}).status_code
            == 200
        )


def test_origin_validation_rejects_duplicate_and_control_character_headers(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        token = _csrf(client)
        with TestClient(app, follow_redirects=False) as raw:
            raw.cookies.update(client.cookies)
            duplicate_origin = raw.post(
                "/api/future-post",
                headers=[
                    ("X-CSRF-Token", token),
                    ("Origin", "http://testserver"),
                    ("Origin", "http://testserver"),
                ],
            )
            duplicate_host = raw.post(
                "/api/future-post",
                headers=[
                    ("X-CSRF-Token", token),
                    ("Host", "testserver"),
                    ("Host", "evil.example"),
                ],
            )
            assert duplicate_origin.status_code == 403
            assert duplicate_host.status_code == 403


def test_duplicate_csrf_headers_and_unsupported_body_are_rejected(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        token = _csrf(client)
        with TestClient(app, follow_redirects=False) as raw:
            raw.cookies.update(client.cookies)
            duplicate = raw.post(
                "/api/future-post",
                headers=[("X-CSRF-Token", token), ("X-CSRF-Token", token)],
            )
            assert duplicate.status_code == 403
            unsupported = raw.post(
                "/api/future-post",
                content=b"payload",
                headers={"Content-Type": "application/octet-stream"},
            )
            assert unsupported.status_code == 403


def test_urlencoded_form_body_is_replayed_exactly(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        token = _csrf(client)
        body = urlencode({"csrf_token": token, "value": "unchanged + body"})
        with TestClient(app, follow_redirects=False) as raw:
            raw.cookies.update(client.cookies)
            response = raw.post(
                "/api/future-post",
                content=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert response.status_code == 200
            assert response.json() == {"body": body}


def test_put_login_uses_authenticated_session_csrf(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def put_login(request: Request):
        return {"body": (await request.body()).decode("utf-8")}

    app.add_api_route("/login", put_login, methods=["PUT"])
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        client.get("/")
        page = client.get("/login")
        login_token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(
            1
        )
        with TestClient(app, follow_redirects=False) as raw:
            raw.cookies.update(client.cookies)
            rejected = raw.put("/login", data={"csrf_token": login_token})
            assert rejected.status_code == 403

        session_token = _csrf(client)
        accepted = client.put("/login", headers={"X-CSRF-Token": session_token})
        assert accepted.status_code == 200
        assert accepted.json() == {"body": ""}


def test_json_body_with_header_and_chunked_body_are_preserved(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        json_body = '{"value":"unchanged"}'
        response = client.post(
            "/api/future-post",
            content=json_body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 200
        assert response.json() == {"body": json_body}

        chunk_form_body = ""

        async def run_chunked() -> list[dict[str, object]]:
            nonlocal chunk_form_body
            token = _csrf(client)
            chunk_form_body = urlencode(
                {"csrf_token": token, "value": "chunked + body"}
            )
            midpoint = len(chunk_form_body) // 2
            payloads = [
                chunk_form_body[:midpoint].encode(),
                chunk_form_body[midpoint:].encode(),
            ]
            events = iter(
                [
                    {"type": "http.request", "body": payloads[0], "more_body": True},
                    {"type": "http.request", "body": payloads[1], "more_body": False},
                ]
            )
            messages: list[dict[str, object]] = []

            async def receive():
                return next(events)

            async def send(message):
                messages.append(message)

            session = client.cookies["apiscope_session"]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/future-post",
                "raw_path": b"/api/future-post",
                "query_string": b"",
                "root_path": "",
                "server": ("testserver", 80),
                "client": ("testclient", 50000),
                "headers": [
                    (b"host", b"testserver"),
                    (b"cookie", f"apiscope_session={session}".encode()),
                    (b"x-csrf-token", token.encode()),
                    (b"content-length", str(len(chunk_form_body)).encode()),
                    (b"content-type", b"application/x-www-form-urlencoded"),
                ],
            }
            await app(scope, receive, send)
            return messages

        messages = asyncio.run(run_chunked())
        assert messages[0]["status"] == 200
        payload = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        assert json.loads(payload) == {"body": chunk_form_body}


def test_chunked_form_token_is_extracted_and_original_body_replayed(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        token = _csrf(client)
        body = urlencode({"csrf_token": token, "value": "chunked form body"})
        midpoint = len(body) // 2
        payloads = [body[:midpoint].encode(), body[midpoint:].encode()]
        events = iter(
            [
                {"type": "http.request", "body": payloads[0], "more_body": True},
                {"type": "http.request", "body": payloads[1], "more_body": False},
            ]
        )
        messages: list[dict[str, object]] = []

        async def receive():
            return next(events)

        async def send(message):
            messages.append(message)

        session = client.cookies["apiscope_session"]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/future-post",
            "raw_path": b"/api/future-post",
            "query_string": b"",
            "root_path": "",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "headers": [
                (b"host", b"testserver"),
                (b"cookie", f"apiscope_session={session}".encode()),
                (b"content-length", str(len(body)).encode()),
                (b"content-type", b"application/x-www-form-urlencoded"),
            ],
        }
        asyncio.run(app(scope, receive, send))

        assert messages[0]["status"] == 200
        payload = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        assert json.loads(payload) == {"body": body}


def test_oversized_inspected_form_returns_413(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as raw:
        assert _login(raw).status_code == 303
        response = raw.post(
            "/api/future-post",
            data={"csrf_token": "x", "value": "a" * (64 * 1024)},
        )
        assert response.status_code == 413


def test_login_csrf_enforced_multi_tab_reused_and_cookie_cleared(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        first = client.get("/login")
        first_token = re.search(r'name="csrf_token" value="([^"]+)"', first.text).group(
            1
        )
        first_cookie_header = first.headers["set-cookie"]
        assert "HttpOnly" in first_cookie_header
        assert "SameSite=lax" in first_cookie_header
        assert "Path=/login" in first_cookie_header
        assert "Max-Age=1800" in first_cookie_header
        cookie_before = client.cookies["apiscope_login_csrf"]
        second = client.get("/login")
        second_token = re.search(
            r'name="csrf_token" value="([^"]+)"', second.text
        ).group(1)
        assert client.cookies["apiscope_login_csrf"] == cookie_before
        assert (
            client.post(
                "/login", data={"password": PASSWORD, "csrf_token": first_token}
            ).status_code
            == 303
        )
        # A second open tab remains bound to the same reusable pre-auth cookie.
        client.cookies.delete("apiscope_session")
        client.cookies.set("apiscope_login_csrf", cookie_before, path="/login")
        again = client.post(
            "/login", data={"password": PASSWORD, "csrf_token": second_token}
        )
        assert again.status_code == 303
        assert 'apiscope_login_csrf=""' in again.headers["set-cookie"]


def test_login_csrf_rejects_missing_tampered_and_foreign_origin(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        cookie = client.cookies["apiscope_login_csrf"]
        client.cookies.delete("apiscope_login_csrf")
        assert (
            client.post(
                "/login", data={"password": PASSWORD, "csrf_token": token}
            ).status_code
            == 403
        )
        client.cookies.set(
            "apiscope_login_csrf",
            cookie[:-1] + ("0" if cookie[-1] != "0" else "1"),
            path="/login",
        )
        assert (
            client.post(
                "/login", data={"password": PASSWORD, "csrf_token": token}
            ).status_code
            == 403
        )
        client.cookies.set("apiscope_login_csrf", cookie, path="/login")
        assert client.post("/login", data={"password": PASSWORD}).status_code == 403
        assert (
            client.post(
                "/login", data={"password": PASSWORD, "csrf_token": token + "x"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/login",
                data={"password": PASSWORD, "csrf_token": token},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )


def test_login_csrf_rejects_mismatched_and_expired_bindings(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/login")
        form = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        expired_cookie = generate_login_csrf_cookie(TEST_CSRF_SECRET, now=1)
        expired_form = generate_login_csrf_form_token(
            TEST_CSRF_SECRET,
            verify_login_csrf_cookie(expired_cookie, TEST_CSRF_SECRET, now=1),
            now=1,
        )
        client.cookies.set("apiscope_login_csrf", expired_cookie, path="/login")
        assert (
            client.post(
                "/login", data={"password": PASSWORD, "csrf_token": expired_form}
            ).status_code
            == 403
        )
        fresh_cookie = generate_login_csrf_cookie(TEST_CSRF_SECRET)
        client.cookies.set("apiscope_login_csrf", fresh_cookie, path="/login")
        assert (
            client.post(
                "/login", data={"password": PASSWORD, "csrf_token": form}
            ).status_code
            == 403
        )


def test_central_security_headers_cover_success_and_error_responses(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as anonymous:
        responses = [
            anonymous.get("/healthz"),
            anonymous.get("/login"),
            anonymous.get("/api/trends"),
        ]
        assert responses[2].status_code == 401
        assert anonymous.get("/artifacts/missing.zip").status_code == 401
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        responses.extend(
            [
                client.get("/"),
                client.get("/api/trends"),
                client.get("/artifacts/missing.zip"),
                client.post("/api/future-post", headers={"X-CSRF-Token": "bad"}),
                client.post("/logout"),
            ]
        )
        assert responses[-2].status_code == 403
        for response in responses:
            for header, value in SECURITY_HEADERS.items():
                assert response.headers.get(header) == value, (response.url, header)
