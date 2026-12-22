from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException

from apiscope.web.cloud_discovery import (
    DISCOVERY_PATHS,
    MAX_DISCOVERY_BYTES,
    discover_openapi,
)

JSON_SPEC = b'{"openapi":"3.0.0","info":{"title":"Found","version":"1"},"paths":{"/health":{"get":{"responses":{"200":{"description":"ok"}}}}}}'
YAML_SPEC = b"openapi: 3.0.0\ninfo: {title: YAML, version: '1'}\npaths: {/health: {get: {responses: {'200': {description: ok}}}}}\n"


def _transport(handler):
    return httpx.MockTransport(handler)


def test_discovery_valid_json_and_stable_metadata():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, dict(request.headers)))
        return httpx.Response(200, content=JSON_SPEC)

    result = discover_openapi(
        "https://api.example.test", transport_factory=lambda _: _transport(handler)
    )
    assert result["state"] == "discovered"
    assert result["source_path"] == "/openapi.json"
    assert result["operation_count"] == 1
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert "cookie" not in calls[0][2]
    assert "authorization" not in calls[0][2]
    assert "?" not in calls[0][1]


def test_discovery_falls_back_in_order_to_valid_yaml():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/openapi.json":
            return httpx.Response(404)
        if request.url.path == "/openapi.yaml":
            return httpx.Response(200, content=YAML_SPEC)
        raise AssertionError("discovery did not stop at valid document")

    result = discover_openapi(
        "https://api.example.test", transport_factory=lambda _: _transport(handler)
    )
    assert result["source_path"] == "/openapi.yaml"
    assert calls == list(DISCOVERY_PATHS[:2])


@pytest.mark.parametrize(
    ("responses", "code", "attempts"),
    [
        ([404] * 5, "specification_not_found", 5),
        ([200] * 5, "invalid_specification", 5),
    ],
)
def test_discovery_has_five_attempt_ceiling_and_deterministic_errors(
    responses, code, attempts
):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        status = responses[len(calls) - 1]
        return httpx.Response(status, content=b"not an OpenAPI document")

    with pytest.raises(HTTPException) as error:
        discover_openapi(
            "https://api.example.test", transport_factory=lambda _: _transport(handler)
        )
    assert error.value.detail == {"code": code}
    assert len(calls) == attempts
    assert tuple(calls) == DISCOVERY_PATHS


def test_discovery_rejects_oversized_body_before_parsing():
    def handler(_request):
        return httpx.Response(200, content=b"x" * (MAX_DISCOVERY_BYTES + 1))

    with pytest.raises(HTTPException) as error:
        discover_openapi(
            "https://api.example.test", transport_factory=lambda _: _transport(handler)
        )
    assert error.value.status_code == 413
    assert error.value.detail == {"code": "discovery_response_too_large"}


def test_discovery_never_follows_redirects():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(
            302, headers={"Location": "https://other.example.test/openapi.json"}
        )

    with pytest.raises(HTTPException) as error:
        discover_openapi(
            "https://api.example.test", transport_factory=lambda _: _transport(handler)
        )
    assert error.value.detail == {"code": "discovery_redirect_blocked"}
    assert calls == ["/openapi.json"]


def test_discovery_bounds_timeout_attempts():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise httpx.ReadTimeout("mock timeout", request=request)

    with pytest.raises(HTTPException) as error:
        discover_openapi(
            "https://api.example.test", transport_factory=lambda _: _transport(handler)
        )
    assert error.value.detail == {"code": "discovery_timeout"}
    assert len(calls) == 5


def test_discovery_strips_set_cookie_before_next_dispatch():
    calls = []

    def handler(request):
        calls.append((request.url.path, request.headers.get("cookie")))
        if request.url.path == DISCOVERY_PATHS[0]:
            return httpx.Response(404, headers={"set-cookie": "session=private"})
        return httpx.Response(200, content=YAML_SPEC)

    result = discover_openapi(
        "https://api.example.test", transport_factory=lambda _: _transport(handler)
    )
    assert result["source_path"] == DISCOVERY_PATHS[1]
    assert calls == [(DISCOVERY_PATHS[0], None), (DISCOVERY_PATHS[1], None)]


def test_discovery_stops_during_slow_stream_at_aggregate_deadline():
    clock = [0.0]
    calls = []

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            yield YAML_SPEC[:20]
            clock[0] += 8.1
            yield YAML_SPEC[20:]

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, stream=SlowStream())

    with pytest.raises(HTTPException) as error:
        discover_openapi(
            "https://api.example.test",
            transport_factory=lambda _: _transport(handler),
            monotonic=lambda: clock[0],
        )
    assert error.value.detail == {"code": "discovery_timeout"}
    assert calls == [DISCOVERY_PATHS[0]]


def test_discovery_rejects_exhausted_deadline_before_fallback():
    clock = [0.0]
    calls = []

    def handler(request):
        calls.append(request.url.path)
        clock[0] += 8.1
        return httpx.Response(404)

    with pytest.raises(HTTPException) as error:
        discover_openapi(
            "https://api.example.test",
            transport_factory=lambda _: _transport(handler),
            monotonic=lambda: clock[0],
        )
    assert error.value.detail == {"code": "discovery_timeout"}
    assert calls == [DISCOVERY_PATHS[0]]
