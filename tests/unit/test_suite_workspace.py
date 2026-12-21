from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apiscope.web.suite_workspace import create_suite_router


def _test(name: str = "gets item") -> dict:
    return {
        "name": name,
        "module": "items",
        "request": {"method": "GET", "url": "/items"},
        "assertions": [{"type": "status", "equals": 200}],
    }


def test_inline_suite_lifecycle_and_stale_conflict(tmp_path: Path) -> None:
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)
    created = client.post(
        "/api/suites",
        json={"suite_path": "suite.yaml", "name": "Items", "module": "items"},
    )
    assert created.status_code == 200
    version = created.json()["suite_hash"]
    added = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "suite.yaml",
            "expected_suite_hash": version,
            "test": _test(),
            "confirm_assertions": True,
        },
    )
    assert added.status_code == 200
    assert (
        client.get("/api/suites/detail", params={"suite_path": "suite.yaml"}).json()[
            "tests"
        ][0]["name"]
        == "gets item"
    )
    stale = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "suite.yaml",
            "expected_suite_hash": version,
            "test": _test("other"),
            "confirm_assertions": True,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_suite_revision"


def test_include_suite_is_explicitly_read_only(tmp_path: Path) -> None:
    (tmp_path / "suite.yaml").write_text(
        "name: Include\nmodule: items\ntests: [case.yaml]\n", encoding="utf-8"
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    response = TestClient(app).get(
        "/api/suites/detail", params={"suite_path": "suite.yaml"}
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "unsupported_read_only_collection"


def test_protected_credentials_are_redacted_preserved_and_references_required(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "name: Items\nmodule: items\ntests:\n- name: gets item\n  module: items\n"
        "  request:\n    method: GET\n    url: /items\n"
        "    auth: {type: bearer, token: '{{api_token}}'}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)
    detail = client.get("/api/suites/detail", params={"suite_path": "suite.yaml"})
    test = detail.json()["tests"][0]
    assert test["request"]["auth"] == {
        "type": "bearer",
        "token": {"protected": True, "redacted": True},
    }
    test["assertions"][0]["equals"] = 201
    result = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "suite.yaml",
            "expected_suite_hash": detail.json()["suite_hash"],
            "original_name": "gets item",
            "test": test,
            "confirm_assertions": True,
        },
    )
    assert result.status_code == 200, result.text
    assert "{{api_token}}" in suite.read_text(encoding="utf-8")
    assert "protected" not in suite.read_text(encoding="utf-8")


def test_proposal_cannot_be_promoted_and_bad_paths_rejected(tmp_path: Path) -> None:
    (tmp_path / "suite.yaml").write_text(
        "name: Items\nmodule: items\ntests:\n- name: proposal\n  module: items\n"
        "  source: ai-generated\n  status: proposed\n"
        "  request: {method: GET, url: /items}\n  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)
    detail = client.get(
        "/api/suites/detail", params={"suite_path": "suite.yaml"}
    ).json()
    test = detail["tests"][0]
    test["status"] = "approved"
    response = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "suite.yaml",
            "expected_suite_hash": detail["suite_hash"],
            "original_name": "proposal",
            "test": test,
            "confirm_assertions": True,
        },
    )
    assert response.status_code == 422
    assert "status: proposed" in (tmp_path / "suite.yaml").read_text(encoding="utf-8")
    assert (
        client.get(
            "/api/suites/detail", params={"suite_path": "../outside.yaml"}
        ).status_code
        == 422
    )


def test_suite_edit_identity_rename_module_remove_and_revision(tmp_path: Path) -> None:
    suite = tmp_path / "suite.yml"
    suite.write_text(
        "name: Items\nmodule: items\ntags: [keep]\ncustom: retained\ntests:\n"
        "- name: old\n  module: alpha\n  request: {method: GET, url: /old}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path, b"revision-key"))
    client = TestClient(app)
    detail = client.get("/api/suites/detail", params={"suite_path": "suite.yml"}).json()
    renamed = {
        **_test("new"),
        "module": "beta",
        "source": "handwritten",
        "status": "approved",
    }
    result = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "suite.yml",
            "expected_suite_hash": detail["suite_hash"],
            "original_name": "old",
            "original_module": "alpha",
            "test": renamed,
            "confirm_assertions": True,
        },
    )
    assert result.status_code == 200, result.text
    content = suite.read_text(encoding="utf-8")
    assert "custom: retained" in content and "tags:" in content
    assert "name: new" in content and "module: beta" in content
    before = suite.read_bytes()
    removal = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "suite.yml",
            "expected_suite_hash": result.json()["suite_hash"],
            "operation": "remove",
            "test": {},
        },
    )
    assert removal.status_code == 422
    assert suite.read_bytes() == before


def test_suite_discovery_prunes_and_lists_yml_with_hmac_revision(
    tmp_path: Path,
) -> None:
    for directory in (".venv", "benchmarks", "sample_app", "specs", "environments"):
        target = tmp_path / directory
        target.mkdir()
        (target / "bad.yaml").write_text("not: a suite\n", encoding="utf-8")
    (tmp_path / "good.yml").write_text(
        "name: Good\nmodule: good\ntests: []\n", encoding="utf-8"
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path, b"stable-public-independent-key"))
    client = TestClient(app)
    listed = client.get("/api/suites").json()
    assert [item["suite_path"] for item in listed["items"]] == ["good.yml"]
    digest = listed["items"][0]["suite_hash"]
    import hashlib

    assert digest != hashlib.sha256((tmp_path / "good.yml").read_bytes()).hexdigest()


def test_new_suite_and_edit_reject_credential_literals_without_file_damage(
    tmp_path: Path,
) -> None:
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)
    created = client.post(
        "/api/suites",
        json={"suite_path": "secret.yaml", "name": "Secret", "module": "items"},
    )
    detail = client.get(
        "/api/suites/detail", params={"suite_path": "secret.yaml"}
    ).json()
    unsafe = {
        **_test(),
        "request": {
            "method": "GET",
            "url": "/items",
            "headers": {"X-Api-Key": "literal-secret"},
        },
    }
    response = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "secret.yaml",
            "expected_suite_hash": detail["suite_hash"],
            "test": unsafe,
            "confirm_assertions": True,
        },
    )
    assert created.status_code == 200
    assert response.status_code == 422
    assert (
        (tmp_path / "secret.yaml").read_text(encoding="utf-8").endswith("tests: []\n")
    )


def test_custom_api_key_query_literal_is_rejected_without_file_change(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "query.yaml"
    suite.write_text("name: Query\nmodule: items\ntests: []\n", encoding="utf-8")
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)
    digest = client.get(
        "/api/suites/detail", params={"suite_path": "query.yaml"}
    ).json()["suite_hash"]
    original = suite.read_bytes()
    test = {
        **_test(),
        "request": {
            "method": "GET",
            "url": "/items?tenant_key=literal-secret",
            "auth": {
                "type": "api_key",
                "name": "tenant_key",
                "location": "query",
                "value": "{{tenant_key}}",
            },
        },
    }
    response = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "query.yaml",
            "expected_suite_hash": digest,
            "test": test,
            "confirm_assertions": True,
        },
    )
    assert response.status_code == 422
    assert suite.read_bytes() == original


def test_custom_api_key_query_projection_preserves_saved_literal(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "query.yaml"
    suite.write_text(
        "name: Query\nmodule: items\ntests:\n- name: gets item\n  module: items\n"
        "  request:\n    method: GET\n"
        "    url: /items?tenant_key=literal-secret\n"
        "    auth: {type: api_key, name: tenant_key, location: query, value: '{{tenant_key}}'}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)
    detail = client.get(
        "/api/suites/detail", params={"suite_path": "query.yaml"}
    ).json()
    projected = detail["tests"][0]
    assert projected["request"]["url"] == {"protected": True, "redacted": True}
    projected["assertions"][0]["equals"] = 201
    response = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "query.yaml",
            "expected_suite_hash": detail["suite_hash"],
            "original_name": "gets item",
            "test": projected,
            "confirm_assertions": True,
        },
    )
    assert response.status_code == 200, response.text
    assert "tenant_key=literal-secret" in suite.read_text(encoding="utf-8")


def test_new_and_switched_api_key_auth_require_references_and_preserve_bytes(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "auth.yaml"
    suite.write_text("name: Auth\nmodule: items\ntests: []\n", encoding="utf-8")
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)

    digest = client.get(
        "/api/suites/detail", params={"suite_path": "auth.yaml"}
    ).json()["suite_hash"]
    before = suite.read_bytes()
    new_literal = {
        **_test("key-case"),
        "request": {
            "method": "GET",
            "url": "/items",
            "auth": {
                "type": "api_key",
                "name": "X-Custom",
                "location": "header",
                "value": "raw-api-key",
            },
        },
    }
    rejected = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "auth.yaml",
            "expected_suite_hash": digest,
            "test": new_literal,
            "confirm_assertions": True,
        },
    )
    assert rejected.status_code == 422
    assert suite.read_bytes() == before

    new_ref = {
        **_test("key-case"),
        "request": {
            "method": "GET",
            "url": "/items",
            "auth": {
                "type": "api_key",
                "name": "X-Custom",
                "location": "header",
                "value": "{{custom_key}}",
            },
        },
    }
    accepted = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "auth.yaml",
            "expected_suite_hash": digest,
            "test": new_ref,
            "confirm_assertions": True,
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert "{{custom_key}}" in suite.read_text(encoding="utf-8")

    # Switching auth type from bearer to api_key cannot introduce a literal value.
    bearer = {
        **_test("bearer-case"),
        "request": {
            "method": "GET",
            "url": "/items",
            "auth": {"type": "bearer", "token": "{{bearer_tok}}"},
        },
    }
    added_bearer = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "auth.yaml",
            "expected_suite_hash": accepted.json()["suite_hash"],
            "test": bearer,
            "confirm_assertions": True,
        },
    )
    assert added_bearer.status_code == 200
    before_switch = suite.read_bytes()
    switched_literal = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "auth.yaml",
            "expected_suite_hash": added_bearer.json()["suite_hash"],
            "original_name": "bearer-case",
            "test": {
                **_test("bearer-case"),
                "request": {
                    "method": "GET",
                    "url": "/items",
                    "auth": {
                        "type": "api_key",
                        "name": "X-Custom",
                        "location": "header",
                        "value": "switched-literal",
                    },
                },
            },
            "confirm_assertions": True,
        },
    )
    assert switched_literal.status_code == 422
    assert suite.read_bytes() == before_switch


def test_custom_header_case_variants_params_cookie_and_list_credentials(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "creds.yaml"
    suite.write_text(
        "name: Creds\nmodule: items\ntests:\n"
        "- name: header case\n  module: items\n"
        "  request:\n"
        "    method: GET\n    url: /items\n"
        "    headers:\n      x-custom-tenant: saved-header-secret\n"
        "    auth: {type: api_key, location: header, name: X-Custom-Tenant, value: '{{hdr_key}}'}\n"
        "  assertions: [{type: status, equals: 200}]\n"
        "- name: query params\n  module: items\n"
        "  request:\n"
        "    method: GET\n    url: /items\n"
        "    params:\n      tenant_key: saved-param-secret\n"
        "    auth: {type: api_key, location: query, name: tenant_key, value: '{{qry_key}}'}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)

    detail = client.get("/api/suites/detail", params={"suite_path": "creds.yaml"})
    assert detail.status_code == 200
    body = detail.json()
    assert "saved-header-secret" not in detail.text
    assert "saved-param-secret" not in detail.text
    header_test, param_test = body["tests"]
    assert header_test["request"]["headers"]["x-custom-tenant"] == {
        "protected": True,
        "redacted": True,
    }
    assert param_test["request"]["params"]["tenant_key"] == {
        "protected": True,
        "redacted": True,
    }

    # Updating unrelated assertion preserves saved custom header/param secrets and spelling.
    header_test["assertions"][0]["equals"] = 201
    updated_header = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "creds.yaml",
            "expected_suite_hash": body["suite_hash"],
            "original_name": "header case",
            "test": header_test,
            "confirm_assertions": True,
        },
    )
    assert updated_header.status_code == 200, updated_header.text
    assert "x-custom-tenant: saved-header-secret" in suite.read_text(encoding="utf-8")

    param_test["assertions"][0]["equals"] = 201
    updated_param = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "creds.yaml",
            "expected_suite_hash": updated_header.json()["suite_hash"],
            "original_name": "query params",
            "test": param_test,
            "confirm_assertions": True,
        },
    )
    assert updated_param.status_code == 200, updated_param.text
    assert "tenant_key: saved-param-secret" in suite.read_text(encoding="utf-8")

    # Case-variant custom header literal, query param literal, cookie literal, and list-element password all fail closed.
    current_hash = updated_param.json()["suite_hash"]
    before = suite.read_bytes()
    bad_payloads = [
        {
            **_test("case-hdr-lit"),
            "request": {
                "method": "GET",
                "url": "/items",
                "headers": {"X-CUSTOM-TENANT": "raw"},
                "auth": {
                    "type": "api_key",
                    "location": "header",
                    "name": "X-Custom-Tenant",
                    "value": "{{hdr_key}}",
                },
            },
        },
        {
            **_test("param-lit"),
            "request": {
                "method": "GET",
                "url": "/items",
                "params": {"tenant_key": "raw"},
                "auth": {
                    "type": "api_key",
                    "location": "query",
                    "name": "tenant_key",
                    "value": "{{qry_key}}",
                },
            },
        },
        {
            **_test("cookie-lit"),
            "request": {
                "method": "GET",
                "url": "/items",
                "auth": {
                    "type": "api_key",
                    "location": "cookie",
                    "name": "session_sid",
                    "value": "raw-cookie-key",
                },
            },
        },
        {
            **_test("list-password"),
            "request": {
                "method": "POST",
                "url": "/users",
                "body": [{"password": "raw-list-password"}],
            },
        },
    ]
    for bad in bad_payloads:
        resp = client.put(
            "/api/suites/tests",
            json={
                "suite_path": "creds.yaml",
                "expected_suite_hash": current_hash,
                "test": bad,
                "confirm_assertions": True,
            },
        )
        assert resp.status_code == 422, bad["name"]
        assert suite.read_bytes() == before

    # Cookie-located API key with variable reference is accepted and redacted in detail.
    cookie_ok = {
        **_test("cookie-ref"),
        "request": {
            "method": "GET",
            "url": "/items",
            "headers": {"Cookie": "{{session_cookie}}"},
            "auth": {
                "type": "api_key",
                "location": "cookie",
                "name": "session_sid",
                "value": "{{cookie_key}}",
            },
        },
    }
    accepted_cookie = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "creds.yaml",
            "expected_suite_hash": current_hash,
            "test": cookie_ok,
            "confirm_assertions": True,
        },
    )
    assert accepted_cookie.status_code == 200, accepted_cookie.text
    after_detail = client.get("/api/suites/detail", params={"suite_path": "creds.yaml"})
    assert "{{cookie_key}}" not in after_detail.text
    assert "{{session_cookie}}" not in after_detail.text


def test_rename_collision_normalized_variants_and_invalid_suite_readiness(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "dups.yaml"
    suite.write_text(
        "name: Dups\nmodule: alpha\ntests:\n"
        "- name: a\n  module: alpha\n  request: {method: GET, url: /a}\n"
        "  assertions: [{type: status, equals: 200}]\n"
        "- name: b\n  module: alpha\n  request: {method: GET, url: /b}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    invalid = tmp_path / "invalid.yaml"
    invalid.write_text(
        "name: Broken\nmodule: alpha\ntests:\n"
        "- name: empty_req\n  module: alpha\n  request: {}\n",
        encoding="utf-8",
    )
    empty_valid = tmp_path / "empty.yaml"
    empty_valid.write_text(
        "name: EmptyValid\nmodule: alpha\ntests: []\n",
        encoding="utf-8",
    )

    app = FastAPI()
    app.include_router(create_suite_router(tmp_path))
    client = TestClient(app)

    listed = client.get("/api/suites").json()
    by_path = {item["suite_path"]: item for item in listed["items"]}
    assert by_path["dups.yaml"]["editable"] is True
    assert by_path["empty.yaml"]["editable"] is True
    assert by_path["invalid.yaml"]["editable"] is False
    readiness = client.get("/api/workspace/readiness").json()
    assert readiness["suites"] == 2
    assert (
        client.get(
            "/api/suites/detail", params={"suite_path": "invalid.yaml"}
        ).status_code
        == 422
    )

    detail = client.get("/api/suites/detail", params={"suite_path": "dups.yaml"}).json()
    before = suite.read_bytes()
    for variant_name, variant_module in (("b", "alpha"), (" B ", " ALPHA ")):
        collision = client.put(
            "/api/suites/tests",
            json={
                "suite_path": "dups.yaml",
                "expected_suite_hash": detail["suite_hash"],
                "original_name": "a",
                "original_module": "alpha",
                "test": {**_test(variant_name), "module": variant_module},
                "confirm_assertions": True,
            },
        )
        assert collision.status_code == 409
        assert collision.json()["detail"]["code"] == "duplicate_test_identity"
        assert suite.read_bytes() == before

    # Moving 'a' to module 'beta' with name 'b' does not collide with (b, alpha).
    moved = client.put(
        "/api/suites/tests",
        json={
            "suite_path": "dups.yaml",
            "expected_suite_hash": detail["suite_hash"],
            "original_name": "a",
            "original_module": "alpha",
            "test": {**_test("b"), "module": "beta"},
            "confirm_assertions": True,
        },
    )
    assert moved.status_code == 200, moved.text
