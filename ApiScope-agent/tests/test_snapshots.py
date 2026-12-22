"""Tests for immutable snapshot integrity verification and in-memory execution."""

from __future__ import annotations

import hashlib

import httpx
import pytest

from apiscope.compiler.service import TestPlanCompiler
from apiscope.core.provenance import canonical_fingerprint
from apiscope.planning.service import TestPlanningService
from apiscope_agent.executor import JobExecutor
from apiscope_agent.models import JobClaimSnapshot, SnapshotIntegrityError
from apiscope_agent.secrets import LocalSecretResolver
from apiscope_agent.snapshot import verify_and_prepare_job


def test_tampered_snapshot_rejected_before_dispatch() -> None:
    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "collection": {
            "name": "Suite",
            "module": "items",
            "tests": [
                {
                    "name": "get items",
                    "module": "items",
                    "request": {"method": "GET", "url": "{{base_url}}/items"},
                    "assertions": [{"type": "status", "equals": 200}],
                }
            ],
        },
    }
    tampered_inputs = dict(inputs)
    tampered_inputs["safety_policy"] = "PERMIT_MUTATIONS"

    claim = JobClaimSnapshot(
        job_id="job-tamper",
        attempt_id="att-1",
        job_type="suite_run",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),  # digest of original!
        inputs_snapshot=tampered_inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="PERMIT_MUTATIONS",
    )

    with pytest.raises(SnapshotIntegrityError):
        verify_and_prepare_job(claim)

    dispatched: list[str] = []
    executor = JobExecutor(
        allowed_targets=["http://127.0.0.1:8080"],
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(
            lambda r: (dispatched.append(str(r.url)), httpx.Response(200))[1]
        ),
    )
    outcome, submission = executor.execute_claim(
        claim, should_abort=lambda: False, on_progress=lambda *_a: None
    )
    assert outcome.terminal_status == "FAILED"
    assert outcome.error_code == "snapshot_integrity_failed"
    assert submission["error_code"] == "snapshot_integrity_failed"
    assert dispatched == []


def test_suite_run_with_referenced_files_loads_purely_in_memory() -> None:
    suite_yaml = (
        "name: Modular Suite\nmodule: items\ntests:\n  - cases/get_items.yaml\n"
    )
    case_yaml = (
        "name: list items\n"
        "module: items\n"
        "request:\n"
        "  method: GET\n"
        "  url: '{{base_url}}/items'\n"
        "assertions:\n"
        "  - type: status\n"
        "    equals: 200\n"
    )
    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "suite_path": "suites/main.yaml",
        "suite_content": suite_yaml,
        "files": {"suites/cases/get_items.yaml": case_yaml},
        "file_hashes": {
            "suites/cases/get_items.yaml": hashlib.sha256(
                case_yaml.encode("utf-8")
            ).hexdigest()
        },
    }
    claim = JobClaimSnapshot(
        job_id="job-refs",
        attempt_id="att-1",
        job_type="suite_run",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="READ_ONLY",
    )

    prepared = verify_and_prepare_job(claim)
    assert len(prepared.collection.tests) == 1
    assert prepared.collection.tests[0].name == "list items"
    assert prepared.collection.test_files == []


def test_contextual_suite_never_replans_or_recompiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_call(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Runner must never re-plan or recompile contextual suites")

    monkeypatch.setattr(TestPlanningService, "plan_tests", forbid_call)
    monkeypatch.setattr(TestPlanCompiler, "compile_plan", forbid_call)

    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "compiled_collection": {
            "name": "Compiled Suite: Orders",
            "module": "orders",
            "tags": ["compiled-suite"],
            "tests": [
                {
                    "name": "[scn_1] GET /orders",
                    "module": "orders",
                    "tags": ["orders", "risk:read_only"],
                    "source": "rule-generated",
                    "status": "approved",
                    "request": {"method": "GET", "url": "{{base_url}}/orders"},
                    "assertions": [{"type": "status", "equals": 200}],
                }
            ],
        },
    }
    claim = JobClaimSnapshot(
        job_id="job-ctx",
        attempt_id="att-1",
        job_type="contextual_suite",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="READ_ONLY",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/orders"
        return httpx.Response(200, json={"items": []})

    executor = JobExecutor(
        allowed_targets=["http://127.0.0.1:8080"],
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(handler),
    )
    outcome, submission = executor.execute_claim(
        claim, should_abort=lambda: False, on_progress=lambda *_a: None
    )
    assert outcome.terminal_status == "COMPLETED"
    assert submission["run"]["passed_tests"] == 1


def test_dot_slash_normalized_paths_and_utf8_bom_crlf_snapshots() -> None:
    suite_text = (
        "name: BOM Suite\r\nmodule: items\r\ntests:\r\n  - ./cases/item.yaml\r\n"
    )
    case_text = (
        "name: bom item\r\n"
        "module: items\r\n"
        "request:\r\n"
        "  method: GET\r\n"
        "  url: '{{base_url}}/items'\r\n"
        "assertions:\r\n"
        "  - type: status\r\n"
        "    equals: 200\r\n"
    )
    bom_disk_sha = hashlib.sha256(
        b"\xef\xbb\xbf" + suite_text.encode("utf-8")
    ).hexdigest()
    inputs = {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "suite_path": "./suites/main.yaml",
        "suite_content": "\ufeff" + suite_text,
        "files": {"suites/cases/item.yaml": case_text},
        "file_hashes": {
            "suites/main.yaml": hashlib.sha256(
                ("\ufeff" + suite_text).encode("utf-8")
            ).hexdigest(),
            "suites/cases/item.yaml": hashlib.sha256(
                case_text.encode("utf-8")
            ).hexdigest(),
        },
        "source_fingerprints": {"suites/main.yaml": bom_disk_sha},
    }
    claim = JobClaimSnapshot(
        job_id="job-bom",
        attempt_id="att-1",
        job_type="suite_run",
        lease_expires_at="2026-12-22T18:00:00+00:00",
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="READ_ONLY",
    )

    prepared = verify_and_prepare_job(claim)
    assert len(prepared.collection.tests) == 1
    assert prepared.collection.tests[0].name == "bom item"
    assert prepared.source_fingerprints["suites/main.yaml"] == bom_disk_sha

    # Traversal inside snapshot paths remains rejected
    for bad_path in (
        "../evil.yaml",
        "suites/../evil.yaml",
        "/etc/passwd",
        "C:/evil.yaml",
    ):
        bad_inputs = {**inputs, "suite_path": bad_path}
        bad_claim = JobClaimSnapshot(
            job_id="job-bad-path",
            attempt_id="att-1",
            job_type="suite_run",
            lease_expires_at="2026-12-22T18:00:00+00:00",
            snapshot_sha256=canonical_fingerprint(bad_inputs),
            inputs_snapshot=bad_inputs,
            execution_target_origin="http://127.0.0.1:8080",
            safety_policy="READ_ONLY",
        )
        with pytest.raises(SnapshotIntegrityError):
            verify_and_prepare_job(bad_claim)
