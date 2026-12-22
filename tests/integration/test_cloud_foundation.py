from fastapi.testclient import TestClient

from apiscope.core.config import load_config
from apiscope.web.app import create_web_app


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "s" * 40)
    config = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "cloud-data"),
        }
    )
    return TestClient(create_web_app(app_config=config), base_url="https://testserver")


def _register(client, email):
    return client.post(
        "/api/auth/register",
        json={"display_name": "Owner", "email": email, "password": "LongPassword123"},
    )


def test_cloud_accounts_projects_are_isolated_and_legacy_routes_absent(
    tmp_path, monkeypatch
):
    one = _client(tmp_path, monkeypatch)
    two = _client(tmp_path, monkeypatch)
    assert _register(one, " Alice@Example.com ").status_code == 201
    assert _register(two, "bob@example.com").status_code == 201
    assert _register(one, "alice@example.com").status_code == 409
    assert (
        one.post(
            "/api/auth/login",
            json={"email": "alice@example.com", "password": "LongPassword123"},
        ).status_code
        == 200
    )
    csrf = one.get("/api/auth/me").json()["csrf_token"]
    created = one.post(
        "/api/projects",
        json={"name": "Same", "target_mode": "local"},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201
    project_id = created.json()["id"]
    assert two.get(f"/api/projects/{project_id}").status_code == 401
    assert (
        two.post(
            "/api/auth/login",
            json={"email": "bob@example.com", "password": "LongPassword123"},
        ).status_code
        == 200
    )
    assert two.get(f"/api/projects/{project_id}").status_code == 404
    assert one.get("/api/projects").json()["projects"][0]["name"] == "Same"
    spec = "openapi: 3.0.0\ninfo: {title: Example, version: '1'}\npaths:\n  /health:\n    get:\n      responses:\n        '200': {description: ok}\n"
    saved = one.put(
        f"/api/projects/{project_id}/specification",
        json={"content": spec},
        headers={"X-CSRF-Token": csrf},
    )
    assert saved.status_code == 200
    assert two.get(f"/api/projects/{project_id}/specification").status_code == 404
    context = (
        "project_name: Example\ndomain: commerce\nnotes: [protect customer orders]\n"
    )
    assert (
        one.put(
            f"/api/projects/{project_id}/profile",
            json={"content": context},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    generated_suite = one.post(
        f"/api/projects/{project_id}/suites/generate",
        json={},
        headers={"X-CSRF-Token": csrf},
    )
    assert generated_suite.status_code == 201
    assert generated_suite.json()["suite_path"] == "suites/generated.yaml"
    generated = one.post(
        f"/api/projects/{project_id}/plans", headers={"X-CSRF-Token": csrf}
    )
    assert generated.status_code == 200
    plan = generated.json()
    assert plan["contract_ref"] == "specs/openapi.yaml"
    assert plan["scenarios"]
    scenario_id = plan["scenarios"][0]["scenario_id"]
    decision_payload = {
        "plan_id": plan["plan_id"],
        "expected_plan_hash": plan["plan_hash"],
        "scenario_ids": [scenario_id],
    }
    approved = one.post(
        f"/api/projects/{project_id}/plans/approve",
        json=decision_payload,
        headers={"X-CSRF-Token": csrf},
    )
    assert approved.status_code == 200
    stale = one.post(
        f"/api/projects/{project_id}/plans/revoke",
        json={**decision_payload, "expected_plan_hash": "0" * 64},
        headers={"X-CSRF-Token": csrf},
    )
    assert stale.status_code == 409
    revoked = one.post(
        f"/api/projects/{project_id}/plans/revoke",
        json=decision_payload,
        headers={"X-CSRF-Token": csrf},
    )
    assert revoked.status_code == 200
    assert revoked.json()["decisions"][0]["decision"] == "REVOKED"
    changed_spec = spec.replace("Example", "Changed")
    one.put(
        f"/api/projects/{project_id}/specification",
        json={"content": changed_spec},
        headers={"X-CSRF-Token": csrf},
    )
    stale_after_change = one.post(
        f"/api/projects/{project_id}/plans/approve",
        json=decision_payload,
        headers={"X-CSRF-Token": csrf},
    )
    assert stale_after_change.status_code == 409
    suite = one.post(
        f"/api/projects/{project_id}/suites",
        json={"suite_path": "suites/core.yaml", "name": "Core", "module": "api"},
        headers={"X-CSRF-Token": csrf},
    )
    assert suite.status_code == 201
    assert one.get(f"/api/projects/{project_id}/suites").json()["items"]
    env = one.put(
        f"/api/projects/{project_id}/environments/test",
        json={"name": "test", "variables": {"TOKEN": "secretref:local/token"}},
        headers={"X-CSRF-Token": csrf},
    )
    assert env.status_code == 200
    environment_bytes = (
        tmp_path / "cloud-data" / "projects" / project_id / "environments" / "test.json"
    ).read_bytes()
    assert b"secretref:local/token" in environment_bytes
    assert b"real-secret-value" not in environment_bytes
    assert one.post("/api/lab/execute", json={}).status_code == 404
    assert one.get("/api/workspace/readiness").status_code == 404


def test_cloud_requires_secure_configuration_and_password_policy(tmp_path, monkeypatch):
    monkeypatch.delenv("APISCOPE_CSRF_SECRET", raising=False)
    config = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "data"),
        }
    )
    import pytest

    from apiscope.core.exceptions import ConfigurationError

    with pytest.raises(ConfigurationError):
        create_web_app(app_config=config)
    client = _client(tmp_path, monkeypatch)
    response = _register(client, "weak@example.com")
    assert response.status_code == 201
    assert (
        client.post(
            "/api/auth/register",
            json={
                "display_name": "x",
                "email": "bad2@example.com",
                "password": "alllowercase123",
            },
        ).status_code
        == 422
    )


def test_runner_pairing_is_single_use_project_owned_and_revocable(
    tmp_path, monkeypatch
):
    client = _client(tmp_path, monkeypatch)
    _register(client, "runner@example.com")
    client.post(
        "/api/auth/login",
        json={"email": "runner@example.com", "password": "LongPassword123"},
    )
    csrf = client.get("/api/auth/me").json()["csrf_token"]
    project = client.post(
        "/api/projects", json={"name": "Runner project"}, headers={"X-CSRF-Token": csrf}
    ).json()
    pairing = client.post(
        f"/api/projects/{project['id']}/runners/pairing-codes",
        json={"name": "Agent"},
        headers={"X-CSRF-Token": csrf},
    )
    assert pairing.status_code == 201
    body = {
        "pairing_code": pairing.json()["pairing_code"],
        "contract_version": "1.0",
        "agent_version": "0.1.0",
        "platform": "test",
    }
    paired = client.post("/api/runners/pair", json=body)
    assert paired.status_code == 201
    assert paired.json()["project_id"] == project["id"]
    assert client.post("/api/runners/pair", json=body).status_code == 401
    runners = client.get(f"/api/projects/{project['id']}/runners").json()["items"]
    assert len(runners) == 1
    revoked = client.post(
        f"/api/projects/{project['id']}/runners/{runners[0]['runner_id']}/revoke",
        json={},
        headers={"X-CSRF-Token": csrf},
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "REVOKED"


def _authed_project(tmp_path, monkeypatch, email="owner@example.com"):
    client = _client(tmp_path, monkeypatch)
    assert _register(client, email).status_code == 201
    assert (
        client.post(
            "/api/auth/login",
            json={"email": email, "password": "LongPassword123"},
        ).status_code
        == 200
    )
    csrf = client.get("/api/auth/me").json()["csrf_token"]
    project = client.post(
        "/api/projects",
        json={"name": "Orders", "target_mode": "local"},
        headers={"X-CSRF-Token": csrf},
    )
    assert project.status_code == 201
    return client, csrf, project.json()["id"]


def test_cloud_logout_csrf_and_session_revocation(tmp_path, monkeypatch):
    client, csrf, _ = _authed_project(tmp_path, monkeypatch)
    saved_cookie = client.cookies.get("apiscope_session")
    assert saved_cookie

    # Missing, wrong CSRF, and unrelated Origin must not revoke the session.
    assert client.post("/api/auth/logout").status_code == 403
    assert (
        client.post("/api/auth/logout", headers={"X-CSRF-Token": "wrong"}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/auth/logout",
            headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert client.get("/api/auth/me").status_code == 200

    # Valid logout revokes server session, clears cookie, and blocks token reuse.
    ok = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert ok.status_code == 200
    assert ok.json()["status"] == "logged_out"
    assert client.get("/api/auth/me").status_code == 401
    client.cookies.set("apiscope_session", saved_cookie)
    assert client.get("/api/auth/me").status_code == 401


def test_cloud_suite_revisions_and_full_lifecycle(tmp_path, monkeypatch):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}

    created = client.post(
        f"/api/projects/{project_id}/suites",
        json={"suite_path": "suites/core.yaml", "name": "Core", "module": "api"},
        headers=headers,
    )
    assert created.status_code == 201
    h0 = created.json()["suite_hash"]

    d1 = client.get(
        f"/api/projects/{project_id}/suites/detail?suite_path=suites/core.yaml"
    )
    d2 = client.get(
        f"/api/projects/{project_id}/suites/detail?suite_path=suites/core.yaml"
    )
    assert d1.status_code == 200 and d2.status_code == 200
    assert d1.json()["suite_hash"] == h0 == d2.json()["suite_hash"]

    test_def = {
        "name": "Check Health",
        "module": "api",
        "request": {"method": "GET", "url": "https://example.test/health"},
        "assertions": [{"type": "status", "equals": 200}],
    }
    added = client.put(
        f"/api/projects/{project_id}/suites/tests",
        json={
            "suite_path": "suites/core.yaml",
            "expected_suite_hash": h0,
            "confirm_assertions": True,
            "test": test_def,
        },
        headers=headers,
    )
    assert added.status_code == 200
    h1 = added.json()["suite_hash"]
    assert h1 != h0

    # Stale prior revision is rejected; unchanged reads keep new revision.
    stale_add = client.put(
        f"/api/projects/{project_id}/suites/tests",
        json={
            "suite_path": "suites/core.yaml",
            "expected_suite_hash": h0,
            "confirm_assertions": True,
            "test": {**test_def, "name": "Stale"},
        },
        headers=headers,
    )
    assert stale_add.status_code == 409
    d3 = client.get(
        f"/api/projects/{project_id}/suites/detail?suite_path=suites/core.yaml"
    )
    assert d3.json()["suite_hash"] == h1

    updated = client.put(
        f"/api/projects/{project_id}/suites/tests",
        json={
            "suite_path": "suites/core.yaml",
            "expected_suite_hash": h1,
            "original_name": "Check Health",
            "original_module": "api",
            "confirm_assertions": True,
            "test": {**test_def, "name": "Check Health Renamed"},
        },
        headers=headers,
    )
    assert updated.status_code == 200
    h2 = updated.json()["suite_hash"]
    assert h2 != h1
    d4 = client.get(
        f"/api/projects/{project_id}/suites/detail?suite_path=suites/core.yaml"
    )
    assert d4.json()["suite_hash"] == h2

    removed = client.put(
        f"/api/projects/{project_id}/suites/tests",
        json={
            "suite_path": "suites/core.yaml",
            "expected_suite_hash": h2,
            "operation": "remove",
            "original_name": "Check Health Renamed",
            "original_module": "api",
        },
        headers=headers,
    )
    assert removed.status_code == 200
    assert removed.json()["tests"] == 0

    # Cloud-reserved workspace paths cannot be touched via suite APIs.
    for reserved in ("plans/evil.yaml", "profile.yaml"):
        bad = client.post(
            f"/api/projects/{project_id}/suites",
            json={"suite_path": reserved, "name": "Bad", "module": "api"},
            headers=headers,
        )
        assert bad.status_code == 422


def test_cloud_csrf_and_origin_enforcement_across_endpoints(tmp_path, monkeypatch):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    spec = "openapi: 3.0.0\ninfo: {title: Demo, version: '1'}\npaths:\n  /ping:\n    get:\n      responses:\n        '200': {description: ok}\n"
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )

    calls = [
        ("POST", "/api/projects", {"name": "Blocked", "target_mode": "local"}),
        (
            "PUT",
            f"/api/projects/{project_id}",
            {"name": "Hacked", "target_mode": "local"},
        ),
        (
            "PUT",
            f"/api/projects/{project_id}/specification",
            {"content": spec.replace("Demo", "Pwned")},
        ),
        (
            "PUT",
            f"/api/projects/{project_id}/profile",
            {"content": "project_name: Pwned\n"},
        ),
        (
            "POST",
            f"/api/projects/{project_id}/suites",
            {"suite_path": "suites/x.yaml", "name": "X", "module": "m"},
        ),
        (
            "PUT",
            f"/api/projects/{project_id}/environments/prod",
            {"name": "prod", "variables": {"K": "secretref:a"}},
        ),
        ("POST", f"/api/projects/{project_id}/suites/generate", {}),
        ("POST", f"/api/projects/{project_id}/plans", None),
    ]
    for method, path, body in calls:
        no_csrf = client.request(method, path, json=body)
        bad_origin = client.request(
            method,
            path,
            json=body,
            headers={"X-CSRF-Token": csrf, "Origin": "https://attacker.example"},
        )
        assert no_csrf.status_code == 403, (method, path)
        assert bad_origin.status_code == 403, (method, path)

    root = tmp_path / "cloud-data" / "projects" / project_id
    assert not (root / "profile.yaml").exists()
    assert not (root / "suites" / "generated.yaml").exists()
    assert not (root / "plans").exists()


def test_cloud_stale_plan_after_spec_or_profile_change_cannot_rebind(
    tmp_path, monkeypatch
):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    spec_v1 = "openapi: 3.0.0\ninfo: {title: V1, version: '1'}\npaths:\n  /ping:\n    get:\n      responses:\n        '200': {description: ok}\n"
    profile_v1 = "project_name: Orders\ndomain: commerce\n"
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec_v1},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": profile_v1},
            headers=headers,
        ).status_code
        == 200
    )

    plan_resp = client.post(f"/api/projects/{project_id}/plans", headers=headers)
    assert plan_resp.status_code == 200
    plan = plan_resp.json()
    plan_id = plan["plan_id"]
    orig_hash = plan["plan_hash"]
    scn_id = plan["scenarios"][0]["scenario_id"]

    # Modifying spec makes plan stale; GET does NOT rebind or mint a new approvable hash.
    spec_v2 = spec_v1.replace("V1", "V2")
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec_v2},
            headers=headers,
        ).status_code
        == 200
    )
    refreshed = client.get(f"/api/projects/{project_id}/plans/{plan_id}")
    assert refreshed.status_code == 200
    assert refreshed.json()["stale"] is True
    assert refreshed.json()["plan_hash"] is None
    assert (
        client.post(
            f"/api/projects/{project_id}/plans/approve",
            json={
                "plan_id": plan_id,
                "expected_plan_hash": orig_hash,
                "scenario_ids": [scn_id],
            },
            headers=headers,
        ).status_code
        == 409
    )

    # Restoring spec v1 but changing profile ALSO keeps the plan stale and unapprovable.
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec_v1},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": profile_v1 + "notes: [changed]\n"},
            headers=headers,
        ).status_code
        == 200
    )
    refreshed_prof = client.get(f"/api/projects/{project_id}/plans/{plan_id}")
    assert refreshed_prof.json()["stale"] is True
    assert (
        client.post(
            f"/api/projects/{project_id}/plans/approve",
            json={
                "plan_id": plan_id,
                "expected_plan_hash": orig_hash,
                "scenario_ids": [scn_id],
            },
            headers=headers,
        ).status_code
        == 409
    )


def test_cloud_non_destructive_suite_generation(tmp_path, monkeypatch):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    spec = "openapi: 3.0.0\ninfo: {title: Gen, version: '1'}\npaths:\n  /items:\n    get:\n      responses:\n        '200': {description: ok}\n"
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers=headers,
        ).status_code
        == 200
    )
    first = client.post(
        f"/api/projects/{project_id}/suites/generate", json={}, headers=headers
    )
    assert first.status_code == 201
    h1 = first.json()["suite_hash"]
    assert first.json()["ai_status"] == "deterministic"

    # User adds a custom handwritten regression test to generated.yaml.
    custom = client.put(
        f"/api/projects/{project_id}/suites/tests",
        json={
            "suite_path": "suites/generated.yaml",
            "expected_suite_hash": h1,
            "confirm_assertions": True,
            "test": {
                "name": "User Keep Me",
                "module": "items",
                "request": {"method": "GET", "url": "https://example.test/items"},
                "assertions": [{"type": "status", "equals": 200}],
            },
        },
        headers=headers,
    )
    assert custom.status_code == 200
    h_user = custom.json()["suite_hash"]

    # Re-generating without confirmation returns 409 and preserves user test.
    conflict = client.post(
        f"/api/projects/{project_id}/suites/generate", json={}, headers=headers
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "suite_exists"
    detail = client.get(
        f"/api/projects/{project_id}/suites/detail?suite_path=suites/generated.yaml"
    )
    assert any(t["name"] == "User Keep Me" for t in detail.json()["tests"])
    stale = client.post(
        f"/api/projects/{project_id}/suites/generate",
        json={"overwrite": True, "expected_suite_hash": h1},
        headers=headers,
    )
    assert stale.status_code == 409
    replaced = client.post(
        f"/api/projects/{project_id}/suites/generate",
        json={"overwrite": True, "expected_suite_hash": h_user},
        headers=headers,
    )
    assert replaced.status_code == 201
    assert replaced.json()["suite_hash"] != h_user


def test_cloud_ai_opt_in_without_server_key_falls_back_deterministically(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    spec = "openapi: 3.0.0\ninfo: {title: Gen, version: '1'}\npaths:\n  /items:\n    get:\n      responses:\n        '200': {description: ok}\n"
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers=headers,
        ).status_code
        == 200
    )
    generated = client.post(
        f"/api/projects/{project_id}/suites/generate",
        json={"ai_opt_in": True},
        headers=headers,
    )
    assert generated.status_code == 201
    assert generated.json()["ai_status"] == "unavailable"
    planned = client.post(
        f"/api/projects/{project_id}/plans", json={"ai_opt_in": True}, headers=headers
    )
    assert planned.status_code == 200
    assert planned.json()["ai_status"] == "unavailable"


def test_cloud_ai_opt_in_uses_mocked_provider_and_keeps_tests_proposed(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "server-test-key-never-returned")
    monkeypatch.setenv("APISCOPE_LLM_PROVIDER", "gemini")
    from apiscope.generators import ai_generator

    calls = []

    class MockProvider:
        def __init__(self, config):
            assert config.api_key == "server-test-key-never-returned"

        def generate_yaml(self, system_prompt, user_prompt):
            calls.append((system_prompt, user_prompt))
            return (
                "name: Proposed health check\nmodule: commerce\n"
                "tests:\n  - name: Proposed health check\n"
                "    request: {method: GET, url: /health}\n"
                "    assertions: [{type: status, equals: 200}]\n"
            )

    monkeypatch.setattr(ai_generator, "LiveHttpLLMProvider", MockProvider)
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={
                "content": "openapi: 3.0.0\ninfo: {title: Test, version: '1'}\npaths:\n  /health:\n    get:\n      responses:\n        '200': {description: ok}\n"
            },
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={
                "content": "project_name: Test\ndomain: commerce\nnotes: [role aware]\n"
            },
            headers=headers,
        ).status_code
        == 200
    )
    generated = client.post(
        f"/api/projects/{project_id}/suites/generate",
        json={"ai_opt_in": True},
        headers=headers,
    )
    assert generated.status_code == 201
    assert generated.json()["ai_status"] == "enabled"
    detail = client.get(
        f"/api/projects/{project_id}/suites/detail?suite_path=suites/generated.yaml"
    ).json()
    assert detail["tests"][0]["status"] == "proposed"
    assert detail["tests"][0]["source"] == "ai-generated"
    assert calls
    assert "server-test-key-never-returned" not in generated.text


def test_cloud_ai_plan_uses_mocked_gemini_and_remains_approvable(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "server-plan-key")
    monkeypatch.setenv("APISCOPE_LLM_API_KEY", "server-plan-key")
    from apiscope.core import advisor_budget
    from apiscope.planning import service as planning_service
    from apiscope.planning.models import AIUsageRecord

    monkeypatch.setattr(advisor_budget, "_shared", None)

    calls = []

    class MockPlanner:
        def __init__(self, **kwargs):
            calls.append(kwargs["config"].api_key)

        def plan_project_scenarios(self, **_kwargs):
            usage = AIUsageRecord()
            usage.status = "COMPLETED"
            return [], usage

    monkeypatch.setattr(planning_service, "GeminiTestPlanner", MockPlanner)
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    spec = (
        "openapi: 3.0.0\ninfo: {title: Plan, version: '1'}\npaths:\n"
        "  /health:\n    get:\n      responses:\n        '200': {description: ok}\n"
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers=headers,
        ).status_code
        == 200
    )
    plan = client.post(
        f"/api/projects/{project_id}/plans", json={"ai_opt_in": True}, headers=headers
    )
    assert plan.status_code == 200
    assert plan.json()["ai_status"] == "enabled", plan.json().get("ai_usage")
    assert calls == ["server-plan-key"]
    first = plan.json()["scenarios"][0]
    approved = client.post(
        f"/api/projects/{project_id}/plans/approve",
        json={
            "plan_id": plan.json()["plan_id"],
            "expected_plan_hash": plan.json()["plan_hash"],
            "scenario_ids": [first["scenario_id"]],
        },
        headers=headers,
    )
    assert approved.status_code == 200


def test_cloud_sanitized_validation_errors_and_no_store_headers(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    bad_reg = client.post(
        "/api/auth/register",
        json={
            "display_name": "Owner",
            "email": "leak@example.com",
            "password": "shortSec1",
        },
    )
    assert bad_reg.status_code == 422
    assert bad_reg.json() == {"detail": {"code": "invalid_request"}}
    assert "shortSec1" not in bad_reg.text
    assert bad_reg.headers["cache-control"] == "no-store"
    assert bad_reg.headers["x-content-type-options"] == "nosniff"

    bad_policy = client.post(
        "/api/auth/register",
        json={
            "display_name": "Owner",
            "email": "leak2@example.com",
            "password": "alllowercasepassword-secret",
        },
    )
    assert bad_policy.status_code == 422
    assert "alllowercasepassword-secret" not in bad_policy.text

    bad_json = client.post(
        "/api/auth/login",
        content=b"{not-valid-json-secret-token",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json.status_code == 422
    assert bad_json.json() == {"detail": {"code": "invalid_request"}}
    assert bad_json.headers["cache-control"] == "no-store"

    # Plaintext environment secret rejected without echoing secret.
    authed, csrf, project_id = _authed_project(tmp_path, monkeypatch, "env@example.com")
    bad_env = authed.put(
        f"/api/projects/{project_id}/environments/dev",
        json={"name": "dev", "variables": {"API_KEY": "plaintext-token-never-echo"}},
        headers={"X-CSRF-Token": csrf},
    )
    assert bad_env.status_code == 422
    assert "plaintext-token-never-echo" not in bad_env.text


def test_cloud_profile_adapter_generates_context_scenarios_and_limitations(
    tmp_path, monkeypatch
):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    spec = (
        "openapi: 3.0.0\n"
        "info: {title: Orders API, version: '1'}\n"
        "paths:\n"
        "  /api/orders/{order_id}/submit:\n"
        "    post:\n"
        "      parameters:\n"
        "        - {name: order_id, in: path, required: true, schema: {type: string}}\n"
        "      responses:\n"
        "        '200': {description: submitted}\n"
        "  /api/orders/{order_id}:\n"
        "    delete:\n"
        "      parameters:\n"
        "        - {name: order_id, in: path, required: true, schema: {type: string}}\n"
        "      responses:\n"
        "        '204': {description: deleted}\n"
    )
    profile = (
        "project_name: Orders Platform\n"
        "domain: commerce\n"
        "roles:\n"
        "  - role_name: viewer\n"
        "    token_variable: '{viewer_token}'\n"
        "    forbidden_endpoints:\n"
        "      - DELETE /api/orders/{order_id}\n"
        "state_transitions:\n"
        "  - entity: Order\n"
        "    description: Cannot submit cancelled order\n"
        "    endpoint: POST /api/orders/{order_id}/submit\n"
        "    invalid_state_id: 99\n"
        "    invalid_state_name: CANCELLED\n"
        "    expected_status_range: [409]\n"
        "business_invariants:\n"
        "  - rule_id: inv_single_submit\n"
        "    module: commerce\n"
        "    description: Order submission is single-use\n"
        "    endpoint: POST /api/orders/{order_id}/submit\n"
        "    rule_type: single_use\n"
        "  - rule_id: inv_unmatched\n"
        "    module: commerce\n"
        "    description: Rule for missing endpoint\n"
        "    endpoint: POST /api/missing\n"
        "    rule_type: single_use\n"
        "sensitive_fields_denylist: [card_number]\n"
        "notes: [Protect customer refunds]\n"
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": profile},
            headers=headers,
        ).status_code
        == 200
    )
    plan = client.post(f"/api/projects/{project_id}/plans", headers=headers)
    assert plan.status_code == 200
    body = plan.json()
    categories = {s["category"] for s in body["scenarios"]}
    titles = [s["title"] for s in body["scenarios"]]
    assert "AUTH_SECURITY" in categories
    assert "WORKFLOW_STATE_TRANSITION" in categories
    assert "DOMAIN_INVARIANT" in categories
    assert any("Role Restriction (viewer forbidden)" in t for t in titles)
    assert any("State Transition (CANCELLED)" in t for t in titles)
    assert any("Business Invariant (inv_single_submit)" in t for t in titles)
    assert (
        "limitation:unmatched_business_rule_endpoint:inv_unmatched:POST /api/missing"
        in body["limitations"]
    )
    assert (
        "limitation:free_text_profile_notes_not_converted_to_oracles"
        in body["limitations"]
    )
    assert (
        "limitation:sensitive_fields_denylist_requires_execution_scan"
        in body["limitations"]
    )


def test_cloud_yaml_and_ref_expansion_resource_bounds(tmp_path, monkeypatch):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}

    # YAML alias billion-laughs expansion and excessive depth fail safely.
    bomb_yaml = (
        "project_name: Bomb\n"
        "domain: d\n"
        "notes:\n"
        "  - &a0 ['x', 'x', 'x', 'x', 'x']\n"
        + "".join(
            f"  - &a{i + 1} [*a{i}, *a{i}, *a{i}, *a{i}, *a{i}]\n" for i in range(10)
        )
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": bomb_yaml},
            headers=headers,
        ).status_code
        == 422
    )
    nested_bomb = (
        "project_name: Bomb\ndomain: d\nnotes: " + ("[" * 60) + "'x'" + ("]" * 60)
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": nested_bomb},
            headers=headers,
        ).status_code
        == 422
    )

    # Diamond $ref amplification in OpenAPI spec fails deterministically.
    diamond = {
        "openapi": "3.0.0",
        "info": {"title": "RefBomb", "version": "1"},
        "paths": {
            "/x": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/N0"}
                            }
                        }
                    },
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
        "components": {"schemas": {}},
    }
    for i in range(18):
        diamond["components"]["schemas"][f"N{i}"] = {
            "type": "object",
            "properties": {
                "a": {"$ref": f"#/components/schemas/N{i + 1}"},
                "b": {"$ref": f"#/components/schemas/N{i + 1}"},
            },
        }
    diamond["components"]["schemas"]["N18"] = {"type": "string"}
    import json as _json

    ref_resp = client.put(
        f"/api/projects/{project_id}/specification",
        json={"content": _json.dumps(diamond)},
        headers=headers,
    )
    assert ref_resp.status_code == 422


def test_create_web_app_honors_cloud_env_without_app_config_and_fails_closed(
    tmp_path, monkeypatch
):
    import pytest

    from apiscope.core.exceptions import ConfigurationError

    monkeypatch.setenv("APISCOPE_MODE", "cloud")
    monkeypatch.setenv("APISCOPE_HOST", "0.0.0.0")
    monkeypatch.setenv("APISCOPE_DATA_ROOT", str(tmp_path / "env-cloud"))
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "s" * 40)
    monkeypatch.delenv("APISCOPE_AUTH_PASSWORD", raising=False)

    cloud_only = TestClient(create_web_app(), base_url="https://testserver")
    assert cloud_only.get("/healthz").status_code == 200
    assert (
        cloud_only.post(
            "/api/auth/register",
            json={
                "display_name": "Direct",
                "email": "direct@example.com",
                "password": "LongPassword123",
            },
        ).status_code
        == 201
    )
    for legacy in (
        "/login",
        "/api/workspace/readiness",
        "/api/lab/execute",
        "/api/jobs",
    ):
        assert cloud_only.get(legacy).status_code == 404

    # Invalid cloud config (loopback bind, relative data root, invalid mode) fails closed.
    monkeypatch.setenv("APISCOPE_HOST", "127.0.0.1")
    with pytest.raises(ConfigurationError):
        create_web_app()
    monkeypatch.setenv("APISCOPE_HOST", "0.0.0.0")
    monkeypatch.setenv("APISCOPE_DATA_ROOT", "relative/cloud")
    with pytest.raises(ConfigurationError):
        create_web_app()
    monkeypatch.setenv("APISCOPE_DATA_ROOT", str(tmp_path / "env-cloud"))
    monkeypatch.setenv("APISCOPE_MODE", "staging")
    with pytest.raises(ConfigurationError):
        create_web_app()


def test_contextual_oracles_step_expectations_and_unsupported_rules(
    tmp_path, monkeypatch
):
    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    spec = (
        "openapi: 3.0.0\n"
        "info: {title: Checkout, version: '1'}\n"
        "paths:\n"
        "  /api/orders/{order_id}/confirm:\n"
        "    post:\n"
        "      parameters:\n"
        "        - {name: order_id, in: path, required: true, schema: {type: string}}\n"
        "      responses:\n"
        "        '201': {description: confirmed}\n"
        "  /api/orders/{order_id}/cancel:\n"
        "    post:\n"
        "      parameters:\n"
        "        - {name: order_id, in: path, required: true, schema: {type: string}}\n"
        "      responses:\n"
        "        '200': {description: cancelled}\n"
    )
    profile = (
        "project_name: Checkout\n"
        "domain: commerce\n"
        "business_invariants:\n"
        "  - rule_id: inv_pos_created\n"
        "    module: commerce\n"
        "    description: Confirming valid order returns 201\n"
        "    endpoint: POST /api/orders/{order_id}/confirm\n"
        "    rule_type: custom_positive\n"
        "    first_expected_status: 201\n"
        "    repeat_expected_status_range: [400, 409]\n"
        "  - rule_id: inv_neg_cancel\n"
        "    module: commerce\n"
        "    description: Invalid cancel rejected with 422\n"
        "    endpoint: POST /api/orders/{order_id}/cancel\n"
        "    rule_type: custom_negative\n"
        "    first_expected_status: 200\n"
        "    repeat_expected_status_range: [422]\n"
        "  - rule_id: inv_single\n"
        "    module: commerce\n"
        "    description: Confirm once only\n"
        "    endpoint: POST /api/orders/{order_id}/confirm\n"
        "    rule_type: single_use\n"
        "    first_expected_status: 201\n"
        "    repeat_expected_status_range: [409]\n"
        "  - rule_id: inv_idem\n"
        "    module: commerce\n"
        "    description: Cancel idempotently\n"
        "    endpoint: POST /api/orders/{order_id}/cancel\n"
        "    rule_type: idempotency\n"
        "    first_expected_status: 200\n"
        "    repeat_expected_status_range: [409]\n"
        "  - rule_id: inv_unsupported\n"
        "    module: commerce\n"
        "    description: Ambiguous custom heuristic\n"
        "    endpoint: POST /api/orders/{order_id}/confirm\n"
        "    rule_type: custom_unsupported_heuristic\n"
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": profile},
            headers=headers,
        ).status_code
        == 200
    )
    resp = client.post(f"/api/projects/{project_id}/plans", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    by_rule = {
        s.get("related_rule"): s for s in body["scenarios"] if s.get("related_rule")
    }

    assert by_rule["inv_pos_created"]["steps"][0]["expected_status"] == ["201"]
    assert len(by_rule["inv_pos_created"]["steps"]) == 1

    assert by_rule["inv_neg_cancel"]["steps"][0]["expected_status"] == ["422"]
    assert len(by_rule["inv_neg_cancel"]["steps"]) == 1

    assert [st["expected_status"] for st in by_rule["inv_single"]["steps"]] == [
        ["201"],
        ["409"],
    ]
    assert [st["expected_status"] for st in by_rule["inv_idem"]["steps"]] == [
        ["200"],
        ["200"],
    ]
    assert "inv_unsupported" not in by_rule
    assert (
        "limitation:unsupported_business_rule:inv_unsupported:custom_unsupported_heuristic"
        in body["limitations"]
    )


def test_openapi_shared_expansion_budget_across_multiple_refs(tmp_path, monkeypatch):
    import json as _json

    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}

    def _build_spec(endpoint_count: int) -> str:
        schemas = {"Leaf": {"type": "string"}}
        for i in range(12):
            nxt = "Leaf" if i == 11 else f"L{i + 1}"
            schemas[f"L{i}"] = {
                "type": "object",
                "properties": {
                    "a": {"$ref": f"#/components/schemas/{nxt}"},
                    "b": {"$ref": f"#/components/schemas/{nxt}"},
                },
            }
        paths = {}
        for idx in range(endpoint_count):
            paths[f"/e{idx}"] = {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/L0"}
                            }
                        }
                    },
                    "responses": {"200": {"description": "ok"}},
                }
            }
        return _json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "SharedBudget", "version": "1"},
                "paths": paths,
                "components": {"schemas": schemas},
            }
        )

    # Single endpoint fits well within MAX_REF_EXPANDED_NODES (50,000).
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": _build_spec(1)},
            headers=headers,
        ).status_code
        == 200
    )
    # Four independent endpoints individually fit (< 20k each) but exceed 50k collectively.
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": _build_spec(4)},
            headers=headers,
        ).status_code
        == 422
    )


def test_cloud_malformed_target_origin_and_csrf_origin_return_422_and_403(
    tmp_path, monkeypatch
):
    client, csrf, _ = _authed_project(tmp_path, monkeypatch)

    bad_origin = client.post(
        "/api/projects",
        json={
            "name": "BadTarget",
            "target_mode": "public",
            "target_origin": "http://[",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert bad_origin.status_code == 422
    assert bad_origin.json() == {"detail": {"code": "invalid_target_origin"}}
    assert len(client.get("/api/projects").json()["projects"]) == 1

    bad_csrf_origin = client.post(
        "/api/projects",
        json={"name": "ShouldNotCreate", "target_mode": "local"},
        headers={"X-CSRF-Token": csrf, "Origin": "https://["},
    )
    assert bad_csrf_origin.status_code == 403
    assert bad_csrf_origin.json() == {"detail": {"code": "csrf_invalid"}}
    assert len(client.get("/api/projects").json()["projects"]) == 1

    bad_logout_origin = client.post(
        "/api/auth/logout",
        headers={"X-CSRF-Token": csrf, "Origin": "https://["},
    )
    assert bad_logout_origin.status_code == 403
    assert client.get("/api/auth/me").status_code == 200


def test_b22_f04_ai_single_accounting_frozen_config_failures_and_stale_inputs(
    tmp_path, monkeypatch
):
    import httpx

    from apiscope.core import advisor_budget
    from apiscope.generators import ai_generator

    monkeypatch.setattr(advisor_budget, "_shared", None)
    monkeypatch.setenv("GEMINI_API_KEY", "startup-frozen-gemini-key")
    monkeypatch.setenv("APISCOPE_LLM_API_KEY", "startup-frozen-gemini-key")
    monkeypatch.delenv("APISCOPE_LLM_PROVIDER", raising=False)

    provider_requests: list[tuple[str, str]] = []
    mode = {"behavior": "plan_valid"}
    RealProvider = ai_generator.LiveHttpLLMProvider

    class TransportBoundProvider(RealProvider):
        def __init__(self, config, client=None, **_kwargs):
            def handler(request: httpx.Request) -> httpx.Response:
                provider_requests.append(
                    (request.headers.get("x-goog-api-key", ""), str(request.url))
                )
                b = mode["behavior"]
                if b == "http_500":
                    return httpx.Response(500, json={"error": "upstream"})
                if b == "malformed":
                    return httpx.Response(
                        200,
                        json={
                            "candidates": [
                                {
                                    "content": {
                                        "parts": [{"text": "not { valid yaml or json"}]
                                    }
                                }
                            ],
                            "usageMetadata": {"totalTokenCount": 400},
                        },
                    )
                if b == "suite_valid":
                    yaml_body = (
                        "name: AI Health\nmodule: core\ntests:\n"
                        "  - name: AI get health\n    module: core\n"
                        "    request: {method: GET, url: '{{base_url}}/health'}\n"
                        "    assertions: [{type: status, equals: 200}]\n"
                    )
                    return httpx.Response(
                        200,
                        json={
                            "candidates": [
                                {"content": {"parts": [{"text": yaml_body}]}}
                            ],
                            "usageMetadata": {"totalTokenCount": 550},
                        },
                    )
                scenarios_json = (
                    '{"scenarios":[{"title":"Health workflow","category":"positive",'
                    '"priority":"P1","target_endpoints":["GET /health"],'
                    '"steps":[{"step_number":1,"method":"GET","path":"/health"}]}]}'
                )
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {"content": {"parts": [{"text": scenarios_json}]}}
                        ],
                        "usageMetadata": {"totalTokenCount": 420},
                    },
                )

            super().__init__(
                config, client=client, transport=httpx.MockTransport(handler)
            )

    monkeypatch.setattr(ai_generator, "LiveHttpLLMProvider", TransportBoundProvider)
    monkeypatch.setattr(
        "apiscope.planning.ai_planner.LiveHttpLLMProvider", TransportBoundProvider
    )

    client, csrf, project_id = _authed_project(tmp_path, monkeypatch)
    headers = {"X-CSRF-Token": csrf}

    # Mutate environment AFTER startup: cloud planning/generation must still use startup-frozen config.
    monkeypatch.setenv("GEMINI_API_KEY", "mutated-later-key")
    monkeypatch.setenv("APISCOPE_LLM_API_KEY", "mutated-later-key")
    monkeypatch.setenv("APISCOPE_LLM_PROVIDER", "openai")

    spec = (
        "openapi: 3.0.0\ninfo: {title: AuditSpec, version: '1'}\n"
        "paths:\n  /health:\n    get:\n      responses:\n        '200': {description: ok}\n"
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/specification",
            json={"content": spec},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{project_id}/profile",
            json={"content": "project_name: Audit\ndomain: core\nnotes: [test]\n"},
            headers=headers,
        ).status_code
        == 200
    )

    budget = advisor_budget.shared_budget()
    budget.configure(
        rpm=10, rpd=100, tpm=100_000, tpd=100_000, reserve_pct=0, max_concurrent=2
    )

    # 1. Single accounting per provider dispatch & frozen startup key used
    ok_plan = client.post(
        f"/api/projects/{project_id}/plans", json={"ai_opt_in": True}, headers=headers
    )
    assert ok_plan.status_code == 200
    assert ok_plan.json()["ai_status"] == "enabled"
    assert len(provider_requests) == 1
    assert provider_requests[0][0] == "startup-frozen-gemini-key"
    assert "generativelanguage.googleapis.com" in provider_requests[0][1]
    # Reconciled: exactly 1 entry in shared_budget (no duplicate primary=True charge), _active settled to 0
    assert len(budget._entries) == 1
    assert budget._entries[0].tokens == 420
    assert budget._active == 0

    # 2. Malformed output falls back cleanly and releases active slot
    mode["behavior"] = "malformed"
    bad_plan = client.post(
        f"/api/projects/{project_id}/plans", json={"ai_opt_in": True}, headers=headers
    )
    assert bad_plan.status_code == 200
    assert bad_plan.json()["ai_status"] == "provider_or_output_error"
    assert budget._active == 0

    # 3. Provider HTTP 500 on suite generation falls back cleanly and settles active slot
    mode["behavior"] = "http_500"
    err_suite = client.post(
        f"/api/projects/{project_id}/suites/generate",
        json={"suite_path": "suites/err.yaml", "ai_opt_in": True},
        headers=headers,
    )
    assert err_suite.status_code == 201
    assert err_suite.json()["ai_status"] == "provider_or_output_error"
    assert budget._active == 0

    # 4. Budget exhaustion blocks dispatch (cannot bypass via primary=True)
    calls_before_exhaust = len(provider_requests)
    budget.configure(reserve_pct=100)
    exhausted = client.post(
        f"/api/projects/{project_id}/plans", json={"ai_opt_in": True}, headers=headers
    )
    assert exhausted.status_code == 200
    assert exhausted.json()["ai_status"] == "budget_exhausted"
    assert len(provider_requests) == calls_before_exhaust
    budget.configure(reserve_pct=0, rpm=100, rpd=1000, tpm=500_000, tpd=500_000)

    # 5. Stale generation inputs fail 409 without overwriting
    mode["behavior"] = "suite_valid"

    class MutatingProvider(TransportBoundProvider):
        def generate_yaml(self, system_prompt, user_prompt):
            res = super().generate_yaml(system_prompt, user_prompt)
            # Simulate concurrent profile update before final atomic suite write
            client.put(
                f"/api/projects/{project_id}/profile",
                json={
                    "content": "project_name: Audit\ndomain: updated\nnotes: [race]\n"
                },
                headers=headers,
            )
            return res

    monkeypatch.setattr(ai_generator, "LiveHttpLLMProvider", MutatingProvider)
    stale = client.post(
        f"/api/projects/{project_id}/suites/generate",
        json={"suite_path": "suites/stale.yaml", "ai_opt_in": True},
        headers=headers,
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_generation_inputs"
    assert budget._active == 0

    # 6. Second tenant isolated: cannot plan or generate against first user's project
    client2 = TestClient(client.app, base_url="https://testserver")
    assert _register(client2, "other-ai-tenant@example.com").status_code == 201
    assert (
        client2.post(
            "/api/auth/login",
            json={
                "email": "other-ai-tenant@example.com",
                "password": "LongPassword123",
            },
        ).status_code
        == 200
    )
    csrf2 = client2.get("/api/auth/me").json()["csrf_token"]
    denied = client2.post(
        f"/api/projects/{project_id}/plans",
        json={"ai_opt_in": True},
        headers={"X-CSRF-Token": csrf2},
    )
    assert denied.status_code in (403, 404)
