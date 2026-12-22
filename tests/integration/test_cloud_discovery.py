from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from apiscope.core.config import load_config
from apiscope.core.exceptions import ConfigurationError
from apiscope.web import cloud
from apiscope.web.app import create_web_app

ADMIN_TOKEN = "discovery-admin-token-" + "x" * 32
SPEC = '{"openapi":"3.0.0","info":{"title":"Found","version":"1"},"paths":{"/health":{"get":{"responses":{"200":{"description":"ok"}}}}}}'


def _client(tmp_path, monkeypatch, *, enabled=True):
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "discovery-test-secret-" + "x" * 32)
    monkeypatch.setenv("APISCOPE_CLOUD_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("APISCOPE_CLOUD_PUBLIC_EXECUTION_ENABLED", str(enabled).lower())
    config = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "cloud-data"),
        }
    )
    return TestClient(create_web_app(app_config=config), base_url="https://testserver")


def _login(client: TestClient, email: str):
    registered = client.post(
        "/api/auth/register",
        json={"display_name": "User", "email": email, "password": "LongPassword123"},
    )
    assert registered.status_code in {201, 409}
    login = client.post(
        "/api/auth/login", json={"email": email, "password": "LongPassword123"}
    )
    assert login.status_code == 200
    assert "httponly" in login.headers["set-cookie"].casefold()
    assert "secure" in login.headers["set-cookie"].casefold()
    return client.get("/api/auth/me").json()["csrf_token"]


def _project(client, csrf):
    response = client.post(
        "/api/projects",
        json={
            "name": "Public API",
            "target_mode": "public",
            "target_origin": "https://api.example.test",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 201
    return response.json()["id"]


def _bind(client, project_id):
    return client.post(
        f"/api/admin/projects/{project_id}/public-origin",
        json={"origin": "https://api.example.test"},
        headers={"X-ApiScope-Admin-Token": ADMIN_TOKEN},
    )


def test_route_requires_public_execution_admin_binding_csrf_and_ownership(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, monkeypatch, enabled=False)
    csrf = _login(client, "discovery-owner@example.com")
    project_id = _project(client, csrf)
    denied = client.post(
        f"/api/projects/{project_id}/specification/discover",
        headers={"X-CSRF-Token": csrf},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "public_execution_disabled"
    assert (
        client.post(
            f"/api/projects/{project_id}/specification/discover",
            headers={"X-CSRF-Token": "bad"},
        ).json()["detail"]["code"]
        == "csrf_invalid"
    )

    enabled_client = _client(tmp_path, monkeypatch, enabled=True)
    csrf = _login(enabled_client, "discovery-owner@example.com")
    assert _bind(enabled_client, project_id).status_code == 200
    monkeypatch.setattr(
        cloud,
        "build_public_transport",
        lambda _origin: httpx.MockTransport(
            lambda _request: httpx.Response(200, content=SPEC)
        ),
    )
    result = enabled_client.post(
        f"/api/projects/{project_id}/specification/discover",
        headers={"X-CSRF-Token": csrf},
    )
    assert result.status_code == 200
    assert result.json()["source_path"] == "/openapi.json"

    other = TestClient(enabled_client.app, base_url="https://testserver")
    other_csrf = _login(other, "discovery-other@example.com")
    isolated = other.post(
        f"/api/projects/{project_id}/specification/discover",
        headers={"X-CSRF-Token": other_csrf},
    )
    assert isolated.status_code == 404
    assert isolated.json()["detail"]["code"] == "not_found"


def test_existing_specification_is_preserved_and_conflict_hash_returned(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client, "discovery-existing@example.com")
    project_id = _project(client, csrf)
    assert _bind(client, project_id).status_code == 200
    saved = client.put(
        f"/api/projects/{project_id}/specification",
        json={"content": SPEC},
        headers={"X-CSRF-Token": csrf},
    )
    assert saved.status_code == 200
    result = client.post(
        f"/api/projects/{project_id}/specification/discover",
        headers={"X-CSRF-Token": csrf},
    )
    assert result.status_code == 409
    assert result.json()["detail"] == {
        "code": "specification_exists",
        "current_sha256": saved.json()["sha256"],
    }
    assert (
        client.get(f"/api/projects/{project_id}/specification").json()["specification"]
        == SPEC
    )


def test_trusted_frontend_origin_allows_session_csrf_but_rejects_other_origins(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "APISCOPE_TRUSTED_FRONTEND_ORIGIN", "https://frontend.example.test"
    )
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client, "frontend-origin@example.com")
    good_headers = {
        "Origin": "https://frontend.example.test",
        "X-CSRF-Token": csrf,
    }
    created = client.post(
        "/api/projects",
        json={"name": "Proxy project", "target_mode": "local"},
        headers=good_headers,
    )
    assert created.status_code == 201
    denied = client.post(
        "/api/projects",
        json={"name": "Rejected", "target_mode": "local"},
        headers={**good_headers, "Origin": "https://evil.example.test"},
    )
    assert denied.status_code == 403
    malformed = client.post(
        "/api/projects",
        json={"name": "Rejected", "target_mode": "local"},
        headers={**good_headers, "Origin": "https://frontend.example.test/path"},
    )
    assert malformed.status_code == 403
    no_token = client.post(
        "/api/projects",
        json={"name": "Rejected", "target_mode": "local"},
        headers={"Origin": "https://frontend.example.test"},
    )
    assert no_token.status_code == 403


def test_production_cloud_requires_a_valid_trusted_https_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("APISCOPE_ENV", "production")
    monkeypatch.delenv("APISCOPE_TRUSTED_FRONTEND_ORIGIN", raising=False)
    config = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "production-data"),
        }
    )
    with pytest.raises(ConfigurationError, match="TRUSTED_FRONTEND_ORIGIN"):
        create_web_app(app_config=config)
    monkeypatch.setenv("APISCOPE_TRUSTED_FRONTEND_ORIGIN", "http://frontend.test")
    with pytest.raises(ConfigurationError, match="exact HTTPS origin"):
        create_web_app(app_config=config)
