"""Tests for explicit local target authorization, redirect revalidation, and safety policies."""

from __future__ import annotations

import httpx
import pytest

from apiscope.core.exceptions import InvalidRequestError
from apiscope.core.executor import RequestExecutor
from apiscope.core.models import BearerAuth, HttpMethod, HttpRequest
from apiscope.core.provenance import canonical_fingerprint
from apiscope.definitions.environment import Environment
from apiscope_agent.executor import JobExecutor
from apiscope_agent.models import JobClaimSnapshot, LocalAuthorizationError
from apiscope_agent.policy import (
    RunnerTargetAccessPolicy,
    authorize_job_target,
    build_job_safety_policy,
    normalize_origin,
)
from apiscope_agent.secrets import LocalSecretResolver


def test_origin_normalization_and_validation() -> None:
    assert normalize_origin("http://localhost") == "http://localhost:80"
    assert normalize_origin("https://API.Local.Test/") == "https://api.local.test:443"
    assert normalize_origin("http://[::1]:8080") == "http://[::1]:8080"

    for bad in [
        "localhost:8080",
        "ftp://localhost:8080",
        "http://user:pass@localhost:8080",
        "http://localhost:8080/api",
        "http://localhost:8080?x=1",
    ]:
        with pytest.raises(LocalAuthorizationError):
            normalize_origin(bad)


def test_cloud_target_drift_and_missing_origin_fail_closed() -> None:
    with pytest.raises(LocalAuthorizationError) as exc1:
        authorize_job_target(None, ["http://127.0.0.1:8080"])
    assert exc1.value.error_code == "local_target_not_authorized"

    # User changed cloud project target_origin to port 9090 without renewing local auth
    with pytest.raises(LocalAuthorizationError) as exc2:
        authorize_job_target("http://127.0.0.1:9090", ["http://127.0.0.1:8080"])
    assert exc2.value.error_code == "local_target_not_authorized"


def test_env_vars_cannot_widen_runner_target_access_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "APISCOPE_ALLOWED_TARGETS", "http://127.0.0.1:9999,https://evil.test"
    )
    monkeypatch.setenv("APISCOPE_ALLOWED_HOSTS", "169.254.169.254,evil.test")

    policy = RunnerTargetAccessPolicy("http://127.0.0.1:8080")
    policy.validate_url("http://127.0.0.1:8080/health")

    for forbidden in [
        "http://127.0.0.1:9999/admin",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.1/internal",
        "https://evil.test/exfil",
        "https://127.0.0.1:8080/scheme-mismatch",
    ]:
        with pytest.raises(InvalidRequestError) as exc_info:
            policy.validate_url(forbidden)
        assert getattr(exc_info.value, "policy_blocked", False) is True


def test_redirect_revalidation_blocks_unauthorized_hop_and_allows_same_origin() -> None:
    dispatched_urls: list[str] = []

    def target_handler(request: httpx.Request) -> httpx.Response:
        dispatched_urls.append(str(request.url))
        if request.url.path == "/redirect-evil":
            return httpx.Response(
                302, headers={"Location": "http://127.0.0.1:9999/secret"}
            )
        if request.url.path == "/redirect-public":
            return httpx.Response(
                302, headers={"Location": "https://attacker.example/collect"}
            )
        if request.url.path == "/redirect-same":
            return httpx.Response(
                302, headers={"Location": "http://127.0.0.1:8080/final"}
            )
        if request.url.path == "/final":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    policy = RunnerTargetAccessPolicy("http://127.0.0.1:8080")
    executor = RequestExecutor(
        policy=policy, transport=httpx.MockTransport(target_handler)
    )
    try:
        # Same-origin redirect succeeds
        resp = executor.execute(
            HttpRequest(
                method=HttpMethod.GET,
                url="http://127.0.0.1:8080/redirect-same",
                auth=BearerAuth(token="tok_local"),
            )
        )
        assert resp.status_code == 200
        assert "http://127.0.0.1:8080/final" in dispatched_urls

        # Redirect to unauthorized local port is blocked after dispatch before hitting hop
        with pytest.raises(InvalidRequestError) as exc_local:
            executor.execute(
                HttpRequest(
                    method=HttpMethod.GET, url="http://127.0.0.1:8080/redirect-evil"
                )
            )
        assert getattr(exc_local.value, "dispatch_attempted", None) is True
        assert getattr(exc_local.value, "policy_blocked", False) is True
        assert not any("9999" in u for u in dispatched_urls)

        # Redirect to external public host is also blocked before hitting hop
        with pytest.raises(InvalidRequestError) as exc_pub:
            executor.execute(
                HttpRequest(
                    method=HttpMethod.GET, url="http://127.0.0.1:8080/redirect-public"
                )
            )
        assert getattr(exc_pub.value, "dispatch_attempted", None) is True
        assert getattr(exc_pub.value, "policy_blocked", False) is True
        assert not any("attacker.example" in u for u in dispatched_urls)
    finally:
        executor.close()


def test_job_with_unauthorized_test_url_cannot_expand_allowlist() -> None:
    dispatched: list[str] = []

    def target_handler(request: httpx.Request) -> httpx.Response:
        dispatched.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "collection": {
            "name": "SSRF Probe",
            "module": "sec",
            "tests": [
                {
                    "name": "unauthorized metadata call",
                    "module": "sec",
                    "request": {
                        "method": "GET",
                        "url": "http://169.254.169.254/latest/meta-data",
                    },
                    "assertions": [{"type": "status", "equals": 200}],
                }
            ],
        },
    }
    claim = JobClaimSnapshot(
        job_id="job-ssrf",
        attempt_id="att-1",
        job_type="suite_run",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="READ_ONLY",
    )

    executor = JobExecutor(
        allowed_targets=["http://127.0.0.1:8080"],
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(target_handler),
    )
    outcome, submission = executor.execute_claim(
        claim,
        should_abort=lambda: False,
        on_progress=lambda *_a: None,
    )
    assert dispatched == []
    assert outcome.policy_blocked is True
    assert outcome.dispatch_attempted is False
    case = submission["run"]["cases"][0]
    assert case["policy_blocked"] is True
    assert case["dispatch_attempted"] is False


def test_production_environment_blocks_mutations() -> None:
    prod_env = Environment(name="production", variables={}, is_production=True)
    with pytest.raises(LocalAuthorizationError) as exc_info:
        build_job_safety_policy(
            snapshot_policy="PERMIT_MUTATIONS",
            local_read_only=False,
            environment=prod_env,
        )
    assert exc_info.value.error_code == "production_mutation_blocked"

    with pytest.raises(LocalAuthorizationError):
        build_job_safety_policy(
            snapshot_policy="PERMIT_ALL",
            local_read_only=False,
            environment=Environment(name="local", variables={}),
        )
