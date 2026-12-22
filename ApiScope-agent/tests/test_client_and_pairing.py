"""Tests for outbound HTTPS client, pairing, TLS enforcement, and contract versioning."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from apiscope_agent.client import CloudRunnerClient
from apiscope_agent.config import load_runner_config
from apiscope_agent.constants import CONTRACT_HEADER, CONTRACT_VERSION
from apiscope_agent.models import (
    ContractVersionMismatchError,
    LocalAuthorizationError,
    RunnerError,
    RunnerUnauthorizedError,
)
from tests.mock_cloud import MockCloudState, build_mock_cloud_app, make_cloud_transport


def test_pairing_success_and_single_use_rejection() -> None:
    state = MockCloudState()
    app = build_mock_cloud_app(state)
    code = state.create_pairing_code("dev-laptop")

    with CloudRunnerClient(
        "https://cloud.apiscope.test", transport=make_cloud_transport(app)
    ) as client:
        paired = client.pair(code)
        assert paired.project_id == state.project_id
        assert paired.contract_version == CONTRACT_VERSION
        assert paired.runner_token.startswith("asr_")
        assert client.runner_token == paired.runner_token

        # Single-use pairing code cannot be reused
        with pytest.raises(RunnerError) as exc_info:
            client.pair(code)
        assert exc_info.value.error_code == "invalid_pairing_code"


def test_pairing_limit_reached_returns_conflict() -> None:
    state = MockCloudState()
    state.max_active_runners = 1
    app = build_mock_cloud_app(state)
    c1 = state.create_pairing_code("r1")
    c2 = state.create_pairing_code("r2")

    with CloudRunnerClient(
        "https://cloud.apiscope.test", transport=make_cloud_transport(app)
    ) as client:
        client.pair(c1)
        with pytest.raises(RunnerError) as exc_info:
            client.pair(c2)
        assert exc_info.value.error_code == "pairing_limit_reached"


def test_contract_version_mismatch_on_426_and_pair_response() -> None:
    state = MockCloudState()
    app = build_mock_cloud_app(state)
    code = state.create_pairing_code()

    # Case 1: Server returns 426 contract_version_unsupported
    state.reject_contract_header = True
    with (
        CloudRunnerClient(
            "https://cloud.apiscope.test", transport=make_cloud_transport(app)
        ) as client,
        pytest.raises(ContractVersionMismatchError),
    ):
        client.pair(code)

    # Case 2: Server returns mismatched contract_version in pair payload
    state.reject_contract_header = False
    state.force_contract_version_in_pair = "2.0"
    with (
        CloudRunnerClient(
            "https://cloud.apiscope.test", transport=make_cloud_transport(app)
        ) as client,
        pytest.raises(ContractVersionMismatchError),
    ):
        client.pair(code)


def test_explicit_contract_header_and_no_cookies_sent() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(200, json={"job": None, "retry_after_s": 2})

    with CloudRunnerClient(
        "https://cloud.apiscope.test",
        runner_token="asr_testtoken",
        transport=httpx.MockTransport(handler),
    ) as client:
        client.claim()

    assert len(seen_headers) == 1
    hdrs = seen_headers[0]
    assert hdrs.get(CONTRACT_HEADER) == CONTRACT_VERSION
    assert hdrs.get("Authorization") == "Bearer asr_testtoken"
    assert "cookie" not in {k.lower() for k in hdrs}
    assert "x-csrf-token" not in {k.lower() for k in hdrs}


def test_insecure_http_cloud_url_and_disabled_tls_rejected(tmp_path: Path) -> None:
    with pytest.raises(LocalAuthorizationError) as exc_info:
        CloudRunnerClient("http://cloud.apiscope.test")
    assert exc_info.value.error_code == "insecure_cloud_url"

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "cloud_url: https://cloud.example\ntls_verify: false\n", encoding="utf-8"
    )
    with pytest.raises(RunnerError) as cfg_exc:
        load_runner_config(cfg_file)
    assert cfg_exc.value.error_code == "insecure_tls_forbidden"


def test_revoked_token_raises_unauthorized() -> None:
    state = MockCloudState()
    app = build_mock_cloud_app(state)
    code = state.create_pairing_code()

    with CloudRunnerClient(
        "https://cloud.apiscope.test", transport=make_cloud_transport(app)
    ) as client:
        paired = client.pair(code)
        state.revoke_runner(paired.runner_id)
        with pytest.raises(RunnerUnauthorizedError):
            client.claim()
