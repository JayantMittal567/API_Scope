import gzip
import zlib
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apiscope.core.executor import RequestExecutor, TargetAccessPolicy
from apiscope.core.run_service import RunService
from apiscope.web import DashboardConfig, create_web_app
from apiscope.web.manual_lab import create_manual_lab_router
from tests.conftest import AuthenticatedTestClient


def _app(tmp_path: Path, handler):
    config = SimpleNamespace(
        base_dir=tmp_path,
        allow_mutation=False,
        environment_name="test",
        db_path=tmp_path / "history.db",
    )
    service = RunService(
        executor=RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(allowed_hosts={"api.example.com"}),
        )
    )
    app = FastAPI()
    app.include_router(create_manual_lab_router(config, service))
    return TestClient(app)


def _payload(assertions=None):
    return {
        "definition": {
            "name": "Manual read",
            "module": "manual",
            "request": {"method": "GET", "url": "https://api.example.com/items"},
            "assertions": assertions or [],
        }
    }


def test_manual_http_500_is_response_and_no_assertions_are_unverified(tmp_path: Path):
    client = _app(
        tmp_path, lambda _request: httpx.Response(500, text="failure details")
    )
    response = client.post("/api/lab/execute", json=_payload())
    assert response.status_code == 200
    data = response.json()
    assert data["transport_state"] == "response_received", data.get("error")
    assert data["http_response"]["status"] == 500
    assert data["assertion_state"] == "unverified"
    assert data["verified"] is False


def test_invalid_assertions_do_not_dispatch(tmp_path: Path):
    sent = []
    client = _app(tmp_path, lambda request: sent.append(request) or httpx.Response(200))
    response = client.post("/api/lab/execute", json=_payload([{"type": "bogus"}]))
    assert response.status_code == 422
    assert sent == []


def test_manual_request_rejects_client_governance_fields(tmp_path: Path):
    client = _app(tmp_path, lambda _request: httpx.Response(200))
    payload = _payload()
    payload["definition"]["status"] = "approved"
    assert client.post("/api/lab/execute", json=payload).status_code == 422


def test_manual_server_production_fences_selected_development(tmp_path: Path):
    sent = []
    env_file = tmp_path / "dev.yaml"
    env_file.write_text(
        "name: development\nis_production: false\nvariables: {}\n", encoding="utf-8"
    )
    config = SimpleNamespace(
        base_dir=tmp_path,
        allow_mutation=True,
        environment_name=" Production ",
        db_path=tmp_path / "history.db",
    )
    service = RunService(
        executor=RequestExecutor(
            transport=httpx.MockTransport(
                lambda request: sent.append(request) or httpx.Response(200)
            )
        )
    )
    app = FastAPI()
    app.include_router(create_manual_lab_router(config, service))
    response = TestClient(app).post(
        "/api/lab/execute",
        json={
            **_payload(),
            "env_file": "dev.yaml",
            "allow_mutation": True,
            "confirm_isolated_env": True,
        },
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "execution_blocked"
    assert sent == []


def test_manual_policy_denial_does_not_expose_url_credentials(tmp_path: Path):
    cases = [
        (
            {
                "method": "DELETE",
                "url": "https://api.example.com/items?tenant_key=synthetic-query-secret",
                "auth": {
                    "type": "api_key",
                    "name": "tenant_key",
                    "location": "query",
                    "value": "synthetic-query-secret",
                },
            },
            "synthetic-query-secret",
        ),
        (
            {
                "method": "DELETE",
                "url": "https://api.example.com/items/synthetic-path-secret",
            },
            "synthetic-path-secret",
        ),
    ]
    sent = []
    client = _app(
        tmp_path,
        lambda request: sent.append(request) or httpx.Response(204),
    )
    for request, credential in cases:
        payload = _payload()
        payload["definition"]["request"] = request
        response = client.post("/api/lab/execute", json=payload)
        assert response.status_code == 403
        detail = response.json()["detail"]
        assert detail["code"] == "execution_blocked"
        assert credential not in detail["reason"]
        assert request["url"] not in detail["reason"]
        assert "DELETE" in detail["reason"]
        assert "DESTRUCTIVE" in detail["reason"]
        assert "READ_ONLY" in detail["reason"]
    assert sent == []


def test_manual_cookie_state_isolated_between_executions(tmp_path: Path):
    received = []

    def handler(request):
        received.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "lab=private; Path=/"})

    client = _app(tmp_path, handler)
    assert (
        client.post("/api/lab/execute", json=_payload()).json()["transport_state"]
        == "response_received"
    )
    assert (
        client.post("/api/lab/execute", json=_payload()).json()["transport_state"]
        == "response_received"
    )
    assert received == [None, None]


def test_manual_gzip_body_is_decoded_once_and_headers_kept(tmp_path: Path):
    encoded = gzip.compress(b'{"ok":true}')
    client = _app(
        tmp_path,
        lambda _request: httpx.Response(
            200,
            headers={"content-encoding": "gzip", "content-type": "application/json"},
            content=encoded,
        ),
    )
    response = client.post("/api/lab/execute", json=_payload())
    assert response.status_code == 200
    assert response.json()["http_response"]["body_preview"] == '{"ok":true}'
    assert response.json()["http_response"]["headers"]["content-encoding"] == "gzip"


def test_manual_deflate_body_is_decoded_once_and_headers_kept(tmp_path: Path):
    encoded = zlib.compress(b'{"ok":true}')
    client = _app(
        tmp_path,
        lambda _request: httpx.Response(
            200,
            headers={"content-encoding": "deflate", "content-type": "application/json"},
            content=encoded,
        ),
    )
    response = client.post("/api/lab/execute", json=_payload())
    assert response.status_code == 200
    assert response.json()["http_response"]["body_preview"] == '{"ok":true}'
    assert response.json()["http_response"]["headers"]["content-encoding"] == "deflate"


def test_manual_rejects_boolean_timeout_before_dispatch(tmp_path: Path):
    sent = []
    client = _app(tmp_path, lambda request: sent.append(request) or httpx.Response(200))
    payload = _payload()
    payload["definition"]["request"]["timeout"] = True
    assert client.post("/api/lab/execute", json=payload).status_code == 422
    assert sent == []


def test_real_app_auth_csrf_suite_to_lab_save_flow(tmp_path: Path):
    sent = []
    config = DashboardConfig(db_path=tmp_path / "history.db", base_dir=tmp_path)
    executor = RequestExecutor(
        transport=httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(200)
        ),
        policy=TargetAccessPolicy(allowed_hosts={"api.example.com"}),
    )
    app = create_web_app(config, run_service=RunService(executor=executor))
    with TestClient(app) as anonymous:
        assert anonymous.post("/api/lab/execute", json=_payload()).status_code == 401
        assert (
            anonymous.post(
                "/api/suites",
                json={"suite_path": "lab.yaml", "name": "Lab", "module": "items"},
            ).status_code
            == 401
        )
    with AuthenticatedTestClient(app) as client:
        created = client.post(
            "/api/suites",
            json={"suite_path": "lab.yaml", "name": "Lab", "module": "items"},
        )
        assert created.status_code == 200
        definition = {
            "name": "manual case",
            "module": "items",
            "request": {"method": "GET", "url": "https://api.example.com/items"},
            "assertions": [{"type": "status", "equals": 200}],
        }
        added = client.put(
            "/api/suites/tests",
            json={
                "suite_path": "lab.yaml",
                "expected_suite_hash": created.json()["suite_hash"],
                "test": definition,
                "confirm_assertions": True,
            },
        )
        assert added.status_code == 200
        lab = client.post("/api/lab/execute", json={"definition": definition})
        assert lab.status_code == 200 and lab.json()["assertion_state"] == "passed"
        expected = {**definition, "assertions": [{"type": "status", "equals": 201}]}
        saved = client.put(
            "/api/suites/tests",
            json={
                "suite_path": "lab.yaml",
                "expected_suite_hash": added.json()["suite_hash"],
                "original_name": "manual case",
                "original_module": "items",
                "test": expected,
                "confirm_assertions": True,
            },
        )
        assert saved.status_code == 200
        assert len(sent) == 1
        # The application CSRF middleware rejects an unsafe request that omits the token.
        response = super(AuthenticatedTestClient, client).request(
            "POST",
            "/api/suites",
            json={"suite_path": "no-token.yaml", "name": "No", "module": "items"},
        )
        assert response.status_code == 403
        assert not (tmp_path / "no-token.yaml").exists()


def test_mutation_target_navigation_uses_exact_target_and_handles_missing_or_ambiguous(
    tmp_path: Path, monkeypatch
):
    from types import SimpleNamespace

    import apiscope.web.manual_lab as manual_lab

    target_a = "a" * 16
    target_b = "b" * 16
    navigation = [
        {
            "target_id": target_a,
            "test_name": "health",
            "module": "api",
            "row_index": 0,
            "ordinal": 0,
            "source_ref": "suite.yaml",
            "source_fingerprint": "f" * 64,
        },
        {
            "target_id": target_b,
            "test_name": "health",
            "module": "api",
            "row_index": 1,
            "ordinal": 1,
            "source_ref": "suite.yaml",
            "source_fingerprint": "f" * 64,
        },
    ]
    record = SimpleNamespace(
        target_navigation=navigation,
        report={
            "mutants": [
                {"target": target_a, "category": "status", "outcome": "SURVIVED"},
                {"target": target_a, "category": "body", "outcome": "SURVIVED"},
                {"target": target_b, "category": "body", "outcome": "KILLED"},
            ]
        },
        run_id="run-1",
    )
    run_case = SimpleNamespace(
        test_name="health",
        module="api",
        row_index=0,
        source_ref="suite.yaml",
        source_fingerprint="f" * 64,
    )

    class Manager:
        def __init__(self, _path):
            pass

        def close(self):
            pass

    class Jobs:
        def __init__(self, _manager):
            pass

        def get_mutation_report(self, _report_id):
            return record

    class Runs:
        def __init__(self, _manager):
            pass

        def get_run(self, _run_id):
            return SimpleNamespace(results=[run_case])

    monkeypatch.setattr(manual_lab, "DatabaseManager", Manager)
    monkeypatch.setattr(manual_lab, "JobRepository", Jobs)
    monkeypatch.setattr(manual_lab, "RunRepository", Runs)
    app = FastAPI()
    app.include_router(
        create_manual_lab_router(
            SimpleNamespace(base_dir=tmp_path, db_path=tmp_path / "history.db"),
            SimpleNamespace(),
        )
    )
    client = TestClient(app)
    listing = client.get(f"/api/mutation-reports/{'c' * 16}-report/targets")
    assert listing.status_code == 200
    assert listing.json()["targets"][0]["surviving_categories"] == {
        "status": 1,
        "body": 1,
    }
    assert listing.json()["targets"][1]["surviving_categories"] == {}

    detail = client.get(f"/api/mutation-reports/{'c' * 16}-report/targets/{target_a}")
    assert detail.status_code == 200
    assert detail.json()["navigation"]["row_index"] == 0
    assert "case_index=0&row_index=0" in detail.json()["source_resolution_path"]
    assert "source_fingerprint" not in detail.json()["target"]

    record.run_id = None
    deleted = client.get(f"/api/mutation-reports/{'c' * 16}-report/targets/{target_a}")
    assert deleted.status_code == 200
    assert deleted.json()["source_state"] == "no_provenance"
    assert deleted.json()["navigation"] is None

    record.run_id = "run-1"
    duplicate_case = SimpleNamespace(**vars(run_case))
    Runs.get_run = lambda *_args: SimpleNamespace(results=[run_case, duplicate_case])
    ambiguous = client.get(
        f"/api/mutation-reports/{'c' * 16}-report/targets/{target_a}"
    )
    assert ambiguous.status_code == 200
    assert ambiguous.json()["source_state"] == "ambiguous"
    assert ambiguous.json()["navigation"] is None


def test_historical_case_index_uses_actual_run_length(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    import apiscope.web.manual_lab as manual_lab

    class Manager:
        def __init__(self, _path):
            pass

        def close(self):
            pass

    class Runs:
        def __init__(self, _manager):
            pass

        def get_run(self, _run_id):
            return SimpleNamespace(
                results=[SimpleNamespace(source_ref=None, source_fingerprint=None)]
                * 1001
            )

    monkeypatch.setattr(manual_lab, "DatabaseManager", Manager)
    monkeypatch.setattr(manual_lab, "RunRepository", Runs)
    app = FastAPI()
    app.include_router(
        create_manual_lab_router(
            SimpleNamespace(base_dir=tmp_path, db_path=tmp_path / "history.db"),
            SimpleNamespace(),
        )
    )
    client = TestClient(app)
    valid = client.get("/api/runs/run-1/cases/definition?case_index=1000")
    invalid = client.get("/api/runs/run-1/cases/definition?case_index=1001")
    assert valid.status_code == 200 and valid.json()["state"] == "no_provenance"
    assert invalid.status_code == 404


def test_historical_source_resolution_redacts_custom_api_keys(
    tmp_path: Path, monkeypatch
):
    import apiscope.web.manual_lab as manual_lab

    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "name: Auth\nmodule: api\ntests:\n"
        "- name: secret_case\n  module: api\n"
        "  request:\n"
        "    method: GET\n    url: https://api.example.com/items\n"
        "    headers:\n      x-custom-tenant: saved-hdr-secret\n"
        "    params:\n      tenant_key: saved-qry-secret\n"
        "    auth: {type: api_key, location: query, name: tenant_key, value: '{{q_ref}}'}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )
    suite_hdr = tmp_path / "suite_hdr.yaml"
    suite_hdr.write_text(
        "name: Hdr\nmodule: api\ntests:\n"
        "- name: hdr_case\n  module: api\n"
        "  request:\n"
        "    method: GET\n    url: https://api.example.com/items\n"
        "    headers:\n      x-custom-tenant: saved-hdr-secret\n"
        "    auth: {type: api_key, location: header, name: X-Custom-Tenant, value: '{{h_ref}}'}\n"
        "  assertions: [{type: status, equals: 200}]\n",
        encoding="utf-8",
    )

    from apiscope.core.provenance import canonical_fingerprint
    from apiscope.definitions.collection import load_collection

    cases = []
    for ref in ("suite.yaml", "suite_hdr.yaml"):
        item = load_collection(tmp_path / ref, base_dir=tmp_path).tests[0]
        fp = canonical_fingerprint(
            {
                "name": item.name,
                "module": item.module,
                "tags": item.tags,
                "request": item.request,
                "extract": item.extract,
                "assertions": item.assertions,
                "source": item.source,
                "status": item.status,
            }
        )
        cases.append(
            SimpleNamespace(
                source_ref=ref,
                source_fingerprint=fp,
                row_index=None,
                test_name=item.name,
                module=item.module,
            )
        )

    class Manager:
        def __init__(self, _path):
            pass

        def close(self):
            pass

    class Runs:
        def __init__(self, _manager):
            pass

        def get_run(self, _run_id):
            return SimpleNamespace(results=cases)

    monkeypatch.setattr(manual_lab, "DatabaseManager", Manager)
    monkeypatch.setattr(manual_lab, "RunRepository", Runs)
    app = FastAPI()
    app.include_router(
        create_manual_lab_router(
            SimpleNamespace(base_dir=tmp_path, db_path=tmp_path / "history.db"),
            SimpleNamespace(),
        )
    )
    client = TestClient(app)

    res_query = client.get("/api/runs/run-1/cases/definition?case_index=0")
    assert res_query.status_code == 200
    assert "saved-qry-secret" not in res_query.text
    assert res_query.json()["definition"]["request"]["params"]["tenant_key"] == {
        "protected": True,
        "redacted": True,
    }

    res_header = client.get("/api/runs/run-1/cases/definition?case_index=1")
    assert res_header.status_code == 200
    assert "saved-hdr-secret" not in res_header.text
    assert res_header.json()["definition"]["request"]["headers"]["x-custom-tenant"] == {
        "protected": True,
        "redacted": True,
    }


def test_manual_execution_state_classification(tmp_path: Path):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, str(request.url)))
        if request.url.path == "/redirect-reset":
            return httpx.Response(307, headers={"Location": "/reset"})
        if request.url.path == "/connect-error":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(500, text="server fail")

    config = SimpleNamespace(
        base_dir=tmp_path,
        allow_mutation=True,
        environment_name="staging",
        db_path=tmp_path / "history.db",
    )
    service = RunService(
        executor=RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(allowed_hosts={"api.example.com"}),
        )
    )
    app = FastAPI()
    app.include_router(create_manual_lab_router(config, service))
    client = TestClient(app)

    # 1. Destructive DELETE under mutation-only policy -> HTTP 403 execution_blocked, 0 dispatches.
    delete_resp = client.post(
        "/api/lab/execute",
        json={
            "definition": {
                "name": "Del",
                "module": "manual",
                "request": {
                    "method": "DELETE",
                    "url": "https://api.example.com/items/1",
                },
            },
            "allow_mutation": True,
            "confirm_isolated_env": True,
        },
    )
    assert delete_resp.status_code == 403
    assert delete_resp.json()["detail"]["code"] == "execution_blocked"

    # 2. Risky GET (/reset) under mutation-only policy -> HTTP 403 execution_blocked, 0 dispatches.
    risky_get_resp = client.post(
        "/api/lab/execute",
        json={
            "definition": {
                "name": "Risky GET",
                "module": "manual",
                "request": {
                    "method": "GET",
                    "url": "https://api.example.com/reset",
                },
            },
            "allow_mutation": True,
            "confirm_isolated_env": True,
        },
    )
    assert risky_get_resp.status_code == 403
    assert risky_get_resp.json()["detail"]["code"] == "execution_blocked"

    # 3. Missing required variable -> HTTP 200 not_dispatched with safe reason, 0 dispatches.
    missing_var_resp = client.post(
        "/api/lab/execute",
        json={
            "definition": {
                "name": "Missing var",
                "module": "manual",
                "request": {
                    "method": "GET",
                    "url": "https://api.example.com/items/{{missing_id}}",
                },
            },
        },
    )
    assert missing_var_resp.status_code == 200
    missing_body = missing_var_resp.json()
    assert missing_body["transport_state"] == "not_dispatched"
    assert missing_body["error"] and "missing_id" in missing_body["error"]
    assert sent == []

    # 4. Attempted transport failure -> HTTP 200 transport_error.
    transport_resp = client.post(
        "/api/lab/execute",
        json={
            "definition": {
                "name": "Conn fail",
                "module": "manual",
                "request": {
                    "method": "GET",
                    "url": "https://api.example.com/connect-error",
                },
            },
        },
    )
    assert transport_resp.status_code == 200
    assert transport_resp.json()["transport_state"] == "transport_error"
    assert transport_resp.json()["error"]

    # 5. Redirect denial after earlier dispatch -> HTTP 200 blocked_after_dispatch.
    redirect_resp = client.post(
        "/api/lab/execute",
        json={
            "definition": {
                "name": "Redirect deny",
                "module": "manual",
                "request": {
                    "method": "POST",
                    "url": "https://api.example.com/redirect-reset",
                    "follow_redirects": True,
                },
            },
            "allow_mutation": True,
            "confirm_isolated_env": True,
        },
    )
    assert redirect_resp.status_code == 200
    assert redirect_resp.json()["transport_state"] == "blocked_after_dispatch"
    assert redirect_resp.json()["error"]

    # 6. HTTP 500 -> HTTP 200 response_received.
    status_500_resp = client.post(
        "/api/lab/execute",
        json={
            "definition": {
                "name": "Http 500",
                "module": "manual",
                "request": {
                    "method": "GET",
                    "url": "https://api.example.com/boom",
                },
            },
        },
    )
    assert status_500_resp.status_code == 200
    assert status_500_resp.json()["transport_state"] == "response_received"
    assert status_500_resp.json()["http_response"]["status"] == 500


def test_manual_execution_does_not_block_event_loop_and_enforces_concurrency(
    tmp_path: Path,
):
    import asyncio
    import re
    import threading
    from urllib.parse import urlencode

    from apiscope.web.auth import token_hash
    from apiscope.web.security import generate_session_csrf_token
    from tests.conftest import TEST_CSRF_SECRET, TEST_DASHBOARD_PASSWORD

    entered = threading.Event()
    release = threading.Event()
    seen_cookies: list[tuple[str, str | None]] = []
    cookies_lock = threading.Lock()
    barrier = threading.Barrier(4)
    four_entered = threading.Event()
    hold_four = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hold-one":
            entered.set()
            assert release.wait(timeout=5.0)
            return httpx.Response(200)
        if request.url.path.startswith("/hold-four"):
            tag = request.url.path.rsplit("/", 1)[-1]
            with cookies_lock:
                seen_cookies.append((tag, request.headers.get("cookie")))
            try:
                idx = barrier.wait(timeout=5.0)
                if idx == 0:
                    four_entered.set()
            except threading.BrokenBarrierError:
                pass
            assert hold_four.wait(timeout=5.0)
            return httpx.Response(200, headers={"set-cookie": f"lab={tag}; Path=/"})
        return httpx.Response(200)

    config = DashboardConfig(db_path=tmp_path / "history.db", base_dir=tmp_path)
    executor = RequestExecutor(
        transport=httpx.MockTransport(handler),
        policy=TargetAccessPolicy(allowed_hosts={"api.example.com"}),
    )
    app = create_web_app(config, run_service=RunService(executor=executor))

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client,
        ):
            login_page = await client.get("/login")
            csrf_token = re.search(
                r'name="csrf_token" value="([^"]+)"', login_page.text
            ).group(1)
            login_resp = await client.post(
                "/login",
                content=urlencode(
                    {"password": TEST_DASHBOARD_PASSWORD, "csrf_token": csrf_token}
                ),
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            assert login_resp.status_code in {200, 303}, login_resp.text
            session_cookie = client.cookies.get("apiscope_session")
            assert session_cookie
            headers = {
                "X-CSRF-Token": generate_session_csrf_token(
                    TEST_CSRF_SECRET, token_hash(session_cookie)
                )
            }

            # 1. Event loop remains responsive to /healthz while a Manual Lab request is held open.
            held_task = asyncio.create_task(
                client.post(
                    "/api/lab/execute",
                    headers=headers,
                    json={
                        "definition": {
                            "name": "Hold one",
                            "module": "manual",
                            "request": {
                                "method": "GET",
                                "url": "https://api.example.com/hold-one",
                            },
                        }
                    },
                )
            )
            while not entered.is_set():
                await asyncio.sleep(0.01)
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert not held_task.done()
            release.set()
            held_resp = await held_task
            assert held_resp.status_code == 200
            assert held_resp.json()["transport_state"] == "response_received"

            # 2. 4-slot semaphore rejects 5th concurrent request with 429 and releases cleanly after completion.
            concurrent_tasks = [
                asyncio.create_task(
                    client.post(
                        "/api/lab/execute",
                        headers=headers,
                        json={
                            "definition": {
                                "name": f"Hold {i}",
                                "module": "manual",
                                "request": {
                                    "method": "GET",
                                    "url": f"https://api.example.com/hold-four/{i}",
                                },
                            }
                        },
                    )
                )
                for i in range(4)
            ]
            while not four_entered.is_set():
                await asyncio.sleep(0.01)
            fifth = await client.post(
                "/api/lab/execute",
                headers=headers,
                json=_payload(),
            )
            assert fifth.status_code == 429
            assert fifth.json()["detail"]["code"] == "manual_lab_busy"

            hold_four.set()
            responses = await asyncio.gather(*concurrent_tasks)
            assert all(resp.status_code == 200 for resp in responses)
            assert sorted(tag for tag, _ in seen_cookies) == ["0", "1", "2", "3"]
            assert all(cookie is None for _, cookie in seen_cookies)

            # Semaphore must be fully released for subsequent executions without leaking prior cookies.
            follow_up = await client.post(
                "/api/lab/execute",
                headers=headers,
                json=_payload(),
            )
            assert follow_up.status_code == 200
            assert follow_up.json()["transport_state"] == "response_received"

    asyncio.run(scenario())
