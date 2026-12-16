"""Integration coverage for password login and server-side session enforcement."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from apiscope.cli.main import app as cli_app
from apiscope.core.config import AppConfig
from apiscope.core.exceptions import ConfigurationError
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import SessionRepository
from apiscope.web.app import DashboardConfig, create_web_app
from apiscope.web.auth import (
    hash_password,
    is_loopback_host,
    token_hash,
    verify_password,
)
from apiscope.web.security import generate_session_csrf_token
from tests.conftest import TEST_CSRF_SECRET

PASSWORD = "test-password-long-enough"


def _session_headers(token: str) -> dict[str, str]:
    return {
        "X-CSRF-Token": generate_session_csrf_token(TEST_CSRF_SECRET, token_hash(token))
    }


def _login(client: TestClient, password: str, **fields: str):
    page = client.get("/login")
    import re

    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    return client.post(
        "/login", data={"password": password, "csrf_token": csrf, **fields}
    )


def test_login_session_and_logout_revoke(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    db_path = tmp_path / "sessions.db"
    app = create_web_app(DashboardConfig(db_path=db_path))
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/login").status_code == 200
        assert client.get("/api/trends").status_code == 401
        assert client.get("/").status_code == 303
        bad = _login(client, "incorrect password")
        assert bad.status_code == 401
        login = _login(client, PASSWORD, next="//evil.test")
        assert login.status_code == 303
        assert login.headers["location"] == "/"
        token = client.cookies["apiscope_session"]
        assert "HttpOnly" in login.headers["set-cookie"]
        assert "SameSite=lax" in login.headers["set-cookie"]
        manager = DatabaseManager(db_path)
        try:
            assert (
                SessionRepository(manager).valid(
                    token_hash(token), "9999-12-31T00:00:00+00:00"
                )
                is False
            )
            assert SessionRepository(manager).valid(
                token_hash(token), "2000-01-01T00:00:00+00:00"
            )
        finally:
            manager.close()
        assert client.get("/").status_code == 200
        assert (
            client.post("/logout", headers=_session_headers(token)).status_code == 303
        )
        assert client.get("/api/trends").status_code == 401


def test_loopback_host_classification() -> None:
    assert all(is_loopback_host(host) for host in ("localhost", "127.0.0.8", "::1"))
    assert not any(
        is_loopback_host(host) for host in ("0.0.0.0", "192.168.1.2", "dashboard.local")
    )


def test_whitespace_password_rejected_and_meaningful_spaces_accepted(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", " " * 16)
    with pytest.raises(ConfigurationError, match="only whitespace"):
        create_web_app(DashboardConfig(db_path=tmp_path / "spaces-only.db"))

    password = "meaningful spaces "
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", password)
    app = create_web_app(DashboardConfig(db_path=tmp_path / "meaningful-spaces.db"))
    with TestClient(app, follow_redirects=False) as client:
        response = _login(client, password)
    assert response.status_code == 303


def test_password_minimum_length_remains_16_characters(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "x" * 15)
    with pytest.raises(ConfigurationError, match="at least 16 characters"):
        create_web_app(DashboardConfig(db_path=tmp_path / "short-password.db"))
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "x" * 16)
    assert create_web_app(DashboardConfig(db_path=tmp_path / "minimum-password.db"))


def test_direct_factory_requires_explicit_password_but_accepts_valid_password(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("APISCOPE_AUTH_PASSWORD", raising=False)
    with pytest.raises(ConfigurationError, match="without resolved bind configuration"):
        create_web_app(DashboardConfig(db_path=tmp_path / "factory-no-password.db"))
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    assert create_web_app(DashboardConfig(db_path=tmp_path / "factory-password.db"))


def test_cli_bind_configuration_preserves_ephemeral_and_non_loopback_policy(
    monkeypatch,
) -> None:
    monkeypatch.delenv("APISCOPE_AUTH_PASSWORD", raising=False)
    runner = CliRunner()
    loopback = runner.invoke(cli_app, ["serve", "--check-only", "--host", "127.0.0.1"])
    assert loopback.exit_code == 0
    assert loopback.output.count("ApiScope one-time dashboard password:") == 1

    non_loopback = runner.invoke(
        cli_app, ["serve", "--check-only", "--host", "0.0.0.0"]
    )
    assert non_loopback.exit_code != 0
    assert "APISCOPE_AUTH_PASSWORD" in non_loopback.output


def test_password_hash_is_salted_and_non_loopback_requires_explicit_password(
    tmp_path: Path, monkeypatch
) -> None:
    salt1, digest1 = hash_password(PASSWORD)
    salt2, digest2 = hash_password(PASSWORD)
    assert salt1 != salt2 and digest1 != digest2
    assert verify_password(PASSWORD, salt1, digest1)
    monkeypatch.delenv("APISCOPE_AUTH_PASSWORD", raising=False)
    with pytest.raises(ConfigurationError, match="required for non-loopback"):
        create_web_app(
            DashboardConfig(db_path=tmp_path / "nonloopback.db"),
            app_config=AppConfig(host="0.0.0.0"),
        )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True),
        ("false", False),
        ("1", True),
        ("0", False),
        ("yes", True),
        ("no", False),
    ],
)
def test_cookie_secure_accepts_explicit_boolean_forms(
    tmp_path: Path, monkeypatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    monkeypatch.setenv("APISCOPE_COOKIE_SECURE", value)
    app = create_web_app(DashboardConfig(db_path=tmp_path / f"{value}.db"))
    with TestClient(
        app,
        follow_redirects=False,
        base_url="https://testserver" if expected else "http://testserver",
    ) as client:
        response = _login(client, PASSWORD)
    assert ("; Secure" in response.headers["set-cookie"]) is expected


def test_cookie_secure_rejects_malformed_value(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    monkeypatch.setenv("APISCOPE_COOKIE_SECURE", "sometimes")
    with pytest.raises(ConfigurationError, match="APISCOPE_COOKIE_SECURE"):
        create_web_app(DashboardConfig(db_path=tmp_path / "bad-cookie-config.db"))


@pytest.mark.parametrize("password", [None, ""])
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_unset_or_empty_password_binding_policy(
    tmp_path: Path, monkeypatch, capsys, password: str | None, host: str
) -> None:
    if password is None:
        monkeypatch.delenv("APISCOPE_AUTH_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", password)
    if host == "0.0.0.0":
        with pytest.raises(ConfigurationError, match="required for non-loopback"):
            create_web_app(
                DashboardConfig(db_path=tmp_path / f"{host}-{password}.db"),
                app_config=AppConfig(host=host),
            )
        assert capsys.readouterr().err == ""
    else:
        create_web_app(
            DashboardConfig(db_path=tmp_path / f"loop-{password}.db"),
            app_config=AppConfig(host=host),
        )
        captured = capsys.readouterr().err
        assert captured.count("ApiScope one-time dashboard password:") == 1


def test_session_fixation_replaced_raw_token_hash_only_and_cookie_attributes(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    db_path = tmp_path / "fixation.db"
    app = create_web_app(DashboardConfig(db_path=db_path))
    with TestClient(app, follow_redirects=False) as client:
        first = _login(client, PASSWORD)
        old_token = client.cookies["apiscope_session"]
        second = _login(client, PASSWORD)
        new_token = client.cookies["apiscope_session"]
        assert first.status_code == second.status_code == 303
        assert new_token != old_token
        cookie = second.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=lax" in cookie
        assert "Path=/" in cookie and "Max-Age=28800" in cookie
        manager = DatabaseManager(db_path)
        try:
            sessions = SessionRepository(manager)
            now = datetime.now(UTC).isoformat()
            assert not sessions.valid(token_hash(old_token), now)
            assert sessions.valid(token_hash(new_token), now)
            with manager.connection() as conn:
                values = {
                    row[0]
                    for row in conn.execute("SELECT token_hash FROM web_sessions")
                }
            assert values == {token_hash(new_token)}
            assert old_token not in values and new_token not in values
        finally:
            manager.close()


def test_session_storage_failures_fail_closed_and_do_not_leak_secrets(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    app = create_web_app(DashboardConfig(db_path=tmp_path / "storage-failure.db"))
    with TestClient(app, follow_redirects=False) as client:
        bad = _login(client, PASSWORD + "wrong")
        assert bad.status_code == 401
        assert PASSWORD not in bad.text
        assert PASSWORD not in caplog.text
        monkeypatch.setattr(
            SessionRepository,
            "create",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sqlite3.OperationalError("disk error")
            ),
        )
        failed_login = _login(client, PASSWORD)
        assert failed_login.status_code == 503
        assert "set-cookie" not in failed_login.headers
        token = "forged-session-token"
        client.cookies.set("apiscope_session", token)
        monkeypatch.setattr(
            SessionRepository,
            "valid",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sqlite3.OperationalError("disk error")
            ),
        )
        denied = client.get("/api/trends")
        assert denied.status_code == 401
        assert token not in denied.text and PASSWORD not in denied.text
        assert token not in caplog.text and PASSWORD not in caplog.text


def test_logout_storage_failure_does_not_claim_success(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    app = create_web_app(DashboardConfig(db_path=tmp_path / "logout-failure.db"))
    with TestClient(app, follow_redirects=False) as client:
        assert _login(client, PASSWORD).status_code == 303
        monkeypatch.setattr(
            SessionRepository,
            "revoke",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sqlite3.OperationalError("storage unavailable")
            ),
        )
        response = client.post(
            "/logout", headers=_session_headers(client.cookies["apiscope_session"])
        )
        assert response.status_code == 503
        assert response.json() == {"error": "Session storage unavailable"}
        assert "location" not in response.headers
        assert "set-cookie" not in response.headers


def test_every_registered_route_is_public_only_by_explicit_allowlist(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", PASSWORD)
    app = create_web_app(DashboardConfig(db_path=tmp_path / "routes.db"))
    with TestClient(app, follow_redirects=False) as client:
        for route in app.routes:
            if not isinstance(route, APIRoute):
                continue
            path = route.path.replace("{filename:path}", "missing.json").replace(
                "{run_id}", "missing-run"
            )
            for method in route.methods - {"HEAD", "OPTIONS"}:
                response = client.request(method, path)
                if (path, method) in {
                    ("/healthz", "GET"),
                    ("/login", "GET"),
                    ("/login", "POST"),
                }:
                    if (path, method) == ("/login", "POST"):
                        assert response.text != '{"error":"Authentication required"}'
                    else:
                        assert response.status_code != 401, (method, path)
                elif method == "GET" and not (
                    path.startswith("/api/")
                    or path.startswith("/artifacts/")
                    or path.endswith("/download")
                ):
                    assert response.status_code == 303, (method, path)
                else:
                    assert response.status_code == 401, (method, path)
