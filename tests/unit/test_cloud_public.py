from __future__ import annotations

import pytest

from apiscope.web.cloud_public import (
    PublicExecutionConfig,
    _collection_from_public_snapshot,
    normalize_public_origin,
)


def _snapshot(request: str) -> dict:
    return {
        "suite_path": "suite.yaml",
        "suite_content": (
            "name: Public\nmodule: public\ntests:\n"
            "  - name: request\n    module: public\n    request: "
            + request
            + "\n    assertions: [{type: status, equals: 200}]\n"
        ),
        "files": {},
        "file_hashes": {},
        "execution_target_origin": "https://api.example.test:443",
        "timeout_seconds": 10,
    }


def test_public_mode_is_disabled_by_default_and_origin_normalizes():
    assert PublicExecutionConfig().enabled is False
    assert normalize_public_origin("https://API.Example.Test/") == (
        "https://api.example.test:443"
    )


@pytest.mark.parametrize(
    "definition",
    [
        "{method: POST, url: 'https://api.example.test/x'}",
        "{method: GET, url: 'https://other.example.test/x'}",
        "{method: GET, url: 'https://api.example.test/x?token=secret'}",
        "{method: GET, url: 'https://api.example.test/x', headers: {Authorization: 'Bearer secret'}}",
        "{method: GET, url: 'https://api.example.test/x', auth: {type: bearer, token: secret}}",
    ],
)
def test_public_snapshot_rejects_mutations_credentials_and_mixed_origins(definition):
    with pytest.raises(ValueError):
        _collection_from_public_snapshot("suite_run", _snapshot(definition))


def test_public_snapshot_accepts_exact_origin_read_only_request():
    collection, timeout = _collection_from_public_snapshot(
        "suite_run",
        _snapshot("{method: GET, url: 'https://api.example.test/health'}"),
    )
    assert len(collection.tests) == 1
    assert timeout == 10


def test_b22_f03_public_snapshot_resolves_base_url_and_rejects_unsupported_suites():
    for url_tmpl in ("'{{base_url}}/health'", "'{{ base_url }}/v1/status'"):
        collection, _ = _collection_from_public_snapshot(
            "suite_run",
            _snapshot(f"{{method: GET, url: {url_tmpl}}}"),
        )
        assert len(collection.tests) == 1

    for bad_req in (
        "{method: GET, url: '{{base_url}}@evil.example/health'}",
        "{method: GET, url: '{{base_url}}/users/{{user_id}}'}",
        "{method: GET, url: '{{other_base}}/health'}",
        "{method: GET, url: '{{base_url}}/health?token=secret'}",
        "{method: GET, url: 'https://api.example.test/{{dynamic_path}}'}",
    ):
        with pytest.raises(ValueError):
            _collection_from_public_snapshot("suite_run", _snapshot(bad_req))

    empty_selection = _snapshot("{method: GET, url: '{{base_url}}/health'}")
    empty_selection["module"] = "nonexistent-module"
    with pytest.raises(ValueError):
        _collection_from_public_snapshot("suite_run", empty_selection)

    proposed_only = {
        "suite_path": "suite.yaml",
        "suite_content": (
            "name: Proposed\nmodule: public\ntests:\n"
            "  - name: unapproved\n    module: public\n    status: proposed\n"
            "    request: {method: GET, url: '{{base_url}}/health'}\n"
            "    assertions: [{type: status, equals: 200}]\n"
        ),
        "files": {},
        "file_hashes": {},
        "execution_target_origin": "https://api.example.test:443",
        "timeout_seconds": 10,
    }
    with pytest.raises(ValueError):
        _collection_from_public_snapshot("suite_run", proposed_only)


def test_b22_f01_public_executor_blocks_cookies_redirects_and_runtime_substitutions():
    import httpx

    from apiscope.core.exceptions import InvalidRequestError
    from apiscope.core.models import HttpMethod, HttpRequest
    from apiscope.core.results import CaseStatus
    from apiscope.core.run_service import RunService
    from apiscope.core.safety import ExecutionSafetyPolicy
    from apiscope.definitions.environment import Environment
    from apiscope.web.cloud_public import _PublicRequestExecutor

    dispatched: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        dispatched.append(
            (
                request.method,
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
            )
        )
        if request.url.path == "/redirect-and-cookie":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://api.example.test/leaked?token=secret",
                    "Set-Cookie": "sid=supersecret; Path=/; HttpOnly",
                },
            )
        return httpx.Response(200, json={"ok": True})

    executor = _PublicRequestExecutor(
        authorized_origin="https://api.example.test:443",
        transport=httpx.MockTransport(handler),
        safety_policy=ExecutionSafetyPolicy.read_only(),
    )
    run_svc = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.read_only(),
    )
    snap = {
        "suite_path": "suite.yaml",
        "suite_content": (
            "name: RedirectAndCookie\nmodule: public\ntests:\n"
            "  - name: step1\n    module: public\n"
            "    request: {method: GET, url: '{{base_url}}/redirect-and-cookie'}\n"
            "    assertions: [{type: status, equals: 302}]\n"
            "  - name: step2\n    module: public\n"
            "    request: {method: GET, url: '{{base_url}}/after'}\n"
            "    assertions: [{type: status, equals: 200}]\n"
        ),
        "files": {},
        "file_hashes": {},
        "execution_target_origin": "https://api.example.test:443",
        "timeout_seconds": 10,
    }
    collection, _ = _collection_from_public_snapshot("suite_run", snap)
    try:
        result = run_svc.run_collection(
            collection=collection,
            environment=Environment(
                name="public", variables={"base_url": "https://api.example.test:443"}
            ),
            safety_policy=ExecutionSafetyPolicy.read_only(),
        )
    finally:
        run_svc.close()

    assert result.total_tests == 2
    assert all(c.status == CaseStatus.PASSED for c in result.results)
    assert [u for _, u, _ in dispatched] == [
        "https://api.example.test/redirect-and-cookie",
        "https://api.example.test/after",
    ]
    assert all("cookie" not in hdrs for _, _, hdrs in dispatched)

    # Direct runtime substitution / header / query injection is blocked before transport.
    dispatched.clear()
    guard_exec = _PublicRequestExecutor(
        authorized_origin="https://api.example.test:443",
        transport=httpx.MockTransport(handler),
        safety_policy=ExecutionSafetyPolicy.read_only(),
    )
    try:
        for bad_req in (
            HttpRequest(method=HttpMethod.GET, url="https://api.example.test/x?a=1"),
            HttpRequest(
                method=HttpMethod.GET,
                url="https://api.example.test/x",
                headers={"Cookie": "sid=secret"},
            ),
            HttpRequest(method=HttpMethod.GET, url="https://other.example.test/x"),
        ):
            with pytest.raises(InvalidRequestError):
                guard_exec.execute(bad_req)
    finally:
        guard_exec.close()
    assert dispatched == []
