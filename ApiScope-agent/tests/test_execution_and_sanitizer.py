"""Engine regression tests for suite_run, manual_lab, mutation_campaign, and sanitization."""

from __future__ import annotations

import json

import httpx

from apiscope.core.provenance import canonical_fingerprint
from apiscope.data.repositories import (
    _validate_mutation_report_shape,
    validate_target_navigation,
)
from apiscope_agent.executor import JobExecutor
from apiscope_agent.models import JobClaimSnapshot
from apiscope_agent.secrets import LocalSecretResolver


def test_suite_execution_sanitizes_headers_bodies_queries_and_secrets() -> None:
    secret_tok = "tok_live_local_999888777"
    raw_body_marker = "SENSITIVE_RAW_BODY_DO_NOT_UPLOAD"

    def target_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {secret_tok}"
        assert request.url.params.get("debug_token") == secret_tok
        return httpx.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Set-Cookie": "sid=cookie_secret_xyz",
                "X-Trace": "ok",
            },
            json={"id": 42, "marker": raw_body_marker, "token": secret_tok},
        )

    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "environment_snapshot": {
            "name": "local-dev",
            "secret_references": {"api_token": "secretref:API_TOKEN"},
        },
        "collection": {
            "name": "Sanitization Suite",
            "module": "users",
            "tests": [
                {
                    "name": "get profile",
                    "module": "users",
                    "request": {
                        "method": "GET",
                        "url": "{{base_url}}/profile?debug_token={{api_token}}",
                        "headers": {"X-Custom-Token": "{{api_token}}"},
                        "auth": {"type": "bearer", "token": "{{api_token}}"},
                    },
                    "extract": {"user_id": "$.id", "leaked_token": "$.token"},
                    "assertions": [
                        {"type": "status", "equals": 200},
                        {"type": "jsonpath", "path": "$.id", "equals": 42},
                    ],
                }
            ],
        },
    }
    claim = JobClaimSnapshot(
        job_id="job-san",
        attempt_id="att-1",
        job_type="suite_run",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="READ_ONLY",
        environment_snapshot=inputs["environment_snapshot"],
    )

    resolver = LocalSecretResolver(local_secrets={"API_TOKEN": secret_tok})
    executor = JobExecutor(
        allowed_targets=["http://127.0.0.1:8080"],
        secret_resolver=resolver,
        target_transport=httpx.MockTransport(target_handler),
    )
    outcome, submission = executor.execute_claim(
        claim, should_abort=lambda: False, on_progress=lambda *_a: None
    )

    assert outcome.terminal_status == "COMPLETED"
    assert submission["evidence_omitted"] is True
    assert "raw_response_body_omitted" in submission["omitted_evidence_reasons"]
    assert "sensitive_headers_masked" in submission["omitted_evidence_reasons"]
    assert "url_query_or_userinfo_omitted" in submission["omitted_evidence_reasons"]

    wire_text = json.dumps(submission, allow_nan=False)
    assert secret_tok not in wire_text
    assert "cookie_secret_xyz" not in wire_text
    assert raw_body_marker not in wire_text

    case = submission["run"]["cases"][0]
    assert "response_body" not in case
    assert case["url"] == "http://127.0.0.1:8080/profile"
    assert case["request_headers"]["X-Custom-Token"] == "***"
    resp_hdrs_lower = {k.lower(): v for k, v in case["response_headers"].items()}
    assert resp_hdrs_lower["set-cookie"] == "***"
    assert case["extracted_variables"] == {"user_id": 42}
    assert case["status"] == "PASSED"


def test_manual_lab_job_executes_using_run_service_and_assertion_engine() -> None:
    def target_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/items":
            return httpx.Response(201, json={"created": True})
        return httpx.Response(404)

    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "PERMIT_MUTATIONS",
        "definition": {
            "name": "manual create",
            "module": "manual",
            "request": {
                "method": "POST",
                "url": "{{base_url}}/items",
                "body": {"name": "widget"},
                "body_type": "json",
                "timeout": 10.0,
                "max_retries": 0,
            },
            "assertions": [
                {"type": "status", "equals": 201},
                {"type": "jsonpath", "path": "$.created", "equals": True},
            ],
        },
    }
    claim = JobClaimSnapshot(
        job_id="job-lab",
        attempt_id="att-1",
        job_type="manual_lab",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="PERMIT_MUTATIONS",
    )

    executor = JobExecutor(
        allowed_targets=["http://127.0.0.1:8080"],
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(target_handler),
    )
    outcome, submission = executor.execute_claim(
        claim, should_abort=lambda: False, on_progress=lambda *_a: None
    )
    assert outcome.terminal_status == "COMPLETED"
    assert submission["run"]["passed_tests"] == 1
    assert submission["run"]["cases"][0]["status_code"] == 201


def test_mutation_campaign_runs_offline_and_never_uploads_captures() -> None:
    live_calls = 0

    def target_handler(request: httpx.Request) -> httpx.Response:
        nonlocal live_calls
        live_calls += 1
        assert request.url.path == "/items/1"
        return httpx.Response(200, json={"id": 1, "active": True, "name": "alpha"})

    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "max_candidates": 20,
        "timeout_seconds": 30,
        "collection": {
            "name": "Mutation Suite",
            "module": "items",
            "tests": [
                {
                    "name": "get item",
                    "module": "items",
                    "request": {"method": "GET", "url": "{{base_url}}/items/1"},
                    "assertions": [
                        {"type": "status", "equals": 200},
                        {"type": "jsonpath", "path": "$.id", "equals": 1},
                    ],
                }
            ],
        },
    }
    claim = JobClaimSnapshot(
        job_id="job-mut",
        attempt_id="att-1",
        job_type="mutation_campaign",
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
        claim, should_abort=lambda: False, on_progress=lambda *_a: None
    )

    # Exactly 1 live baseline request; all mutants evaluated offline
    assert live_calls == 1
    assert outcome.terminal_status == "COMPLETED"
    assert "raw_capture_omitted" in submission["omitted_evidence_reasons"]
    assert "raw_response_body_omitted" in submission["omitted_evidence_reasons"]

    mut = submission["mutation"]
    assert mut is not None
    _validate_mutation_report_shape(mut["report"])
    validate_target_navigation(mut["target_navigation"])
    assert mut["result_summary"]["killed_count"] > 0
    assert mut["result_summary"]["oracle_kill_score"] is not None
    assert "exchanges" not in json.dumps(submission)
