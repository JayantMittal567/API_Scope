"""Bounded OpenAPI discovery from an authorized public project origin."""

from __future__ import annotations

import hashlib
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import httpx
from fastapi import HTTPException

from apiscope.generators.openapi_importer import load_openapi_spec
from apiscope.web.cloud_public import build_public_transport

DISCOVERY_PATHS = (
    "/openapi.json",
    "/openapi.yaml",
    "/v3/api-docs",
    "/swagger/v1/swagger.json",
    "/api-docs",
)
MAX_DISCOVERY_BYTES = 2 * 1024 * 1024
DISCOVERY_TOTAL_TIMEOUT = 8.0
DISCOVERY_ATTEMPT_TIMEOUT = 2.0


class _DiscoveryPolicyTransport(httpx.BaseTransport):
    """Enforce credential-free requests and responses at actual dispatch."""

    def __init__(self, transport: httpx.BaseTransport) -> None:
        self._transport = transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        response = self._transport.handle_request(request)
        response.headers.pop("set-cookie", None)
        return response

    def close(self) -> None:
        self._transport.close()


def discover_openapi(
    origin: str,
    *,
    transport_factory: Callable[[str], httpx.BaseTransport] = build_public_transport,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    """Fetch at most five conventional documents and return a validated candidate.

    Discovery never writes project files. The caller can import the returned
    candidate through the existing revision-aware specification workflow.
    """
    started = monotonic()
    transport = _DiscoveryPolicyTransport(transport_factory(origin))
    last_error = "specification_not_found"

    def check_deadline() -> None:
        if monotonic() - started >= DISCOVERY_TOTAL_TIMEOUT:
            raise HTTPException(422, detail={"code": "discovery_timeout"})

    try:
        with httpx.Client(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(DISCOVERY_ATTEMPT_TIMEOUT),
            cookies=httpx.Cookies(),
        ) as client:
            for path in DISCOVERY_PATHS:
                remaining = DISCOVERY_TOTAL_TIMEOUT - (monotonic() - started)
                if remaining <= 0:
                    last_error = "discovery_timeout"
                    break
                try:
                    with client.stream(
                        "GET",
                        origin.rstrip("/") + path,
                        headers={
                            "Accept": "application/json, application/yaml, text/yaml"
                        },
                        timeout=min(DISCOVERY_ATTEMPT_TIMEOUT, remaining),
                    ) as response:
                        if 300 <= response.status_code < 400:
                            raise HTTPException(
                                422, detail={"code": "discovery_redirect_blocked"}
                            )
                        if response.status_code in {404, 410}:
                            continue
                        if response.status_code != 200:
                            last_error = "discovery_not_found"
                            continue
                        content_length = response.headers.get("content-length")
                        if content_length:
                            try:
                                if int(content_length) > MAX_DISCOVERY_BYTES:
                                    raise HTTPException(
                                        413,
                                        detail={"code": "discovery_response_too_large"},
                                    )
                            except ValueError:
                                pass
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            check_deadline()
                            body.extend(chunk)
                            if len(body) > MAX_DISCOVERY_BYTES:
                                raise HTTPException(
                                    413, detail={"code": "discovery_response_too_large"}
                                )
                except HTTPException:
                    raise
                except httpx.TimeoutException:
                    last_error = "discovery_timeout"
                    continue
                except httpx.HTTPError:
                    last_error = "discovery_not_found"
                    continue

                check_deadline()
                try:
                    text = bytes(body).decode("utf-8-sig")
                    with tempfile.TemporaryDirectory(
                        prefix="apiscope-discovery-"
                    ) as temp:
                        path_on_disk = Path(temp) / "openapi.yaml"
                        path_on_disk.write_text(text, encoding="utf-8")
                        spec = load_openapi_spec(path_on_disk.name, Path(temp))
                except Exception:
                    last_error = "invalid_specification"
                    continue
                check_deadline()
                return {
                    "state": "discovered",
                    "source_path": path,
                    "content": text,
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "title": spec.title,
                    "version": spec.version,
                    "operation_count": len(spec.endpoints),
                }
    finally:
        transport.close()
    raise HTTPException(422, detail={"code": last_error})
