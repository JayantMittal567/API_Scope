"""Directed Phase 4B B2.1 integration tests for cloud runner protocol, admission, ingestion, and recovery."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from fastapi.testclient import TestClient

from apiscope.core.config import load_config
from apiscope.core.provenance import canonical_fingerprint
from apiscope.data.connection import DatabaseManager
from apiscope.web.app import create_web_app


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "b2-test-csrf-secret-" + "x" * 32)
    cfg = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "cloud-data"),
        }
    )
    return TestClient(create_web_app(app_config=cfg), base_url="https://testserver")


def _register_and_login(
    client: TestClient, email: str, display_name: str = "User"
) -> str:
    reg = client.post(
        "/api/auth/register",
        json={
            "display_name": display_name,
            "email": email,
            "password": "LongPassword123",
        },
    )
    assert reg.status_code == 201
    login = client.post(
        "/api/auth/login",
        json={"email": email, "password": "LongPassword123"},
    )
    assert login.status_code == 200
    return client.get("/api/auth/me").json()["csrf_token"]


def _create_local_project(
    client: TestClient,
    csrf: str,
    *,
    name: str = "Local Project",
    target_mode: str = "local",
    target_origin: str | None = "http://127.0.0.1:8081",
) -> str:
    res = client.post(
        "/api/projects",
        json={
            "name": name,
            "target_mode": target_mode,
            "target_origin": target_origin,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert res.status_code == 201
    return res.json()["id"]


def _pair_runner(
    client: TestClient, csrf: str, project_id: str, name: str = "runner-1"
) -> dict:
    pairing = client.post(
        f"/api/projects/{project_id}/runners/pairing-codes",
        json={"name": name},
        headers={"X-CSRF-Token": csrf},
    )
    assert pairing.status_code == 201
    paired = client.post(
        "/api/runners/pair",
        json={
            "pairing_code": pairing.json()["pairing_code"],
            "contract_version": "1.0",
            "agent_version": "0.1.0",
            "platform": "Windows-AMD64",
        },
        headers={"X-ApiScope-Contract": "1.0"},
    )
    assert paired.status_code == 201
    return paired.json()


def _runner_headers(token: str, contract: str = "1.0") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-ApiScope-Contract": contract,
    }


def _seed_suite(client: TestClient, csrf: str, project_id: str) -> str:
    created = client.post(
        f"/api/projects/{project_id}/suites",
        json={"suite_path": "suites/core.yaml", "name": "Core", "module": "orders"},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201
    added = client.put(
        f"/api/projects/{project_id}/suites/tests",
        json={
            "suite_path": "suites/core.yaml",
            "expected_suite_hash": created.json()["suite_hash"],
            "confirm_assertions": True,
            "test": {
                "name": "Get Health",
                "module": "orders",
                "request": {"method": "GET", "url": "{{base_url}}/health"},
                "assertions": [{"type": "status", "equals": 200}],
            },
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert added.status_code == 200
    return "suites/core.yaml"


def _sample_run_payload(
    *,
    run_id: str = "run-001",
    url: str = "http://127.0.0.1:8081/health",
    status: str = "PASSED",
    verified: bool = True,
    source_ref: str | None = "suites/core.yaml",
    source_fp: str | None = None,
) -> dict:
    now = datetime.now(UTC)
    src_fps = {source_ref: source_fp or ("a" * 64)} if source_ref is not None else {}
    return {
        "run_id": run_id,
        "environment_name": "local",
        "started_at": (now - timedelta(seconds=1)).isoformat(),
        "finished_at": now.isoformat(),
        "duration_ms": 12.5,
        "total_tests": 1,
        "passed_tests": 1 if status == "PASSED" else 0,
        "failed_tests": 1 if status == "FAILED" else 0,
        "error_tests": 1 if status in {"ERROR", "CLEANUP_FAILED"} else 0,
        "skipped_tests": 1 if status == "SKIPPED" else 0,
        "blocked_tests": 1 if status == "BLOCKED" else 0,
        "timed_out": False,
        "has_warnings": False,
        "source_fingerprints": src_fps,
        "environment_fingerprint": "b" * 64,
        "selection_fingerprint": "c" * 64,
        "cases": [
            {
                "test_name": "Get Health",
                "module": "orders",
                "tags": ["smoke"],
                "status": status,
                "verified": verified,
                "method": "GET",
                "url": url,
                "status_code": 200 if status == "PASSED" else 500,
                "elapsed_ms": 12.5,
                "request_headers": {
                    "Authorization": "***",
                    "Accept": "application/json",
                },
                "response_headers": {"Content-Type": "application/json"},
                "assertion_results": [
                    {
                        "type": "status",
                        "passed": status == "PASSED",
                        "expected": 200,
                        "actual": 200 if status == "PASSED" else 500,
                        "message": "status check",
                        "evaluation_error": False,
                    }
                ],
                "extracted_variables": {"item_id": "ord-1"},
                "extraction_errors": [],
                "error_message": None,
                "skip_reason": None,
                "row_index": None,
                "correlation_id": "corr-1",
                "dispatch_attempted": True,
                "assertion_passed": status == "PASSED",
                "assertion_evaluation_error": False,
                "policy_blocked": False,
                "source_ref": source_ref,
                "source_fingerprint": source_fp or ("a" * 64),
                "parameter_fingerprint": None,
            }
        ],
    }


def _sample_mutation_payload(
    *, report_id: str, run_id: str, source_fp: str = "a" * 64
) -> dict:
    target_id = hashlib.sha256(
        json.dumps(["Get Health", "orders", None, 0], separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()[:16]
    report = {
        "schema_version": "1.0",
        "catalogue_version": "1.0",
        "baseline_fingerprint": "d" * 64,
        "target_identity": "orders",
        "settings": {"max_candidates": 100, "timeout_seconds": 30.0},
        "complete": True,
        "score_is_partial": False,
        "campaign_reason": None,
        "generation_exclusions": {},
        "candidate_counts": {
            "generated": 1,
            "omitted_lower_bound": 0,
            "truncated": False,
        },
        "outcome_counts": {"killed": 1, "survived": 0, "excluded": {}},
        "oracle_kill_score": 100.0,
        "targets": {target_id: {"killed": 1, "survived": 0, "excluded": 0}},
        "mutants": [
            {
                "mutation_id": "mut-1",
                "target": target_id,
                "category": "status",
                "outcome": "KILLED",
                "reason_code": "status_mismatch",
                "diagnostic": "Killed by status assertion",
            }
        ],
    }
    summary = {
        "mutation_report_id": report_id,
        "run_id": run_id,
        "oracle_kill_score": 100.0,
        "complete": True,
        "candidate_count": 1,
        "killed_count": 1,
        "survived_count": 0,
        "excluded_count": 0,
        "reason_code": None,
    }
    nav = [
        {
            "target_id": target_id,
            "test_name": "Get Health",
            "module": "orders",
            "row_index": None,
            "ordinal": 0,
            "source_ref": "suites/core.yaml",
            "source_fingerprint": source_fp,
        }
    ]
    return {
        "report_id": report_id,
        "report": report,
        "result_summary": summary,
        "target_navigation": nav,
    }


def test_cross_tenant_isolation_and_public_execution_disabled(tmp_path, monkeypatch):
    alice = _make_client(tmp_path, monkeypatch)
    bob = _make_client(tmp_path, monkeypatch)
    csrf_a = _register_and_login(alice, "alice@example.com", "Alice")
    csrf_b = _register_and_login(bob, "bob@example.com", "Bob")

    pub_id = _create_local_project(
        alice,
        csrf_a,
        name="Public",
        target_mode="public",
        target_origin="https://api.example.com",
    )
    assert (
        alice.post(
            f"/api/projects/{pub_id}/jobs/suite",
            json={"suite_path": "suites/core.yaml"},
            headers={"X-CSRF-Token": csrf_a},
        ).status_code
        == 403
    )

    local_id = _create_local_project(alice, csrf_a, name="Local")
    suite_path = _seed_suite(alice, csrf_a, local_id)
    runner_a = _pair_runner(alice, csrf_a, local_id, "alice-runner")

    # Safety policy gates: mutation requires confirm_isolated_env and non-prod env
    assert (
        alice.post(
            f"/api/projects/{local_id}/jobs/suite",
            json={
                "suite_path": suite_path,
                "allow_mutation": True,
                "confirm_isolated_env": False,
            },
            headers={"X-CSRF-Token": csrf_a},
        ).status_code
        == 403
    )
    assert (
        alice.post(
            f"/api/projects/{local_id}/jobs/suite",
            json={
                "suite_path": suite_path,
                "allow_mutation": True,
                "confirm_isolated_env": True,
                "environment_name": "production",
            },
            headers={"X-CSRF-Token": csrf_a},
        ).status_code
        == 403
    )

    enqueued = alice.post(
        f"/api/projects/{local_id}/jobs/suite",
        json={"suite_path": suite_path},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert enqueued.status_code == 202
    job_id = enqueued.json()["job_id"]

    # Bob cannot access Alice's project jobs, runners, or A5-A7 routes
    for method, url in (
        ("POST", f"/api/projects/{local_id}/jobs/suite"),
        ("POST", f"/api/projects/{local_id}/jobs/{job_id}/cancel"),
        ("GET", f"/api/projects/{local_id}/jobs"),
        ("GET", f"/api/projects/{local_id}/jobs/{job_id}"),
        ("GET", f"/api/projects/{local_id}/runs"),
        ("GET", f"/api/projects/{local_id}/assistant/questions"),
    ):
        resp = bob.request(
            method,
            url,
            json={"suite_path": suite_path}
            if method == "POST" and "suite" in url
            else None,
            headers={"X-CSRF-Token": csrf_b} if method == "POST" else None,
        )
        assert resp.status_code == 404

    # Bob's runner cannot heartbeat/submit on Alice's job
    bob_proj = _create_local_project(bob, csrf_b, name="BobLocal")
    runner_b = _pair_runner(bob, csrf_b, bob_proj, "bob-runner")
    claim_a = alice.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(runner_a["runner_token"]),
    )
    assert claim_a.status_code == 200 and claim_a.json()["job"] is not None
    attempt_a = claim_a.json()["job"]["attempt_id"]
    assert (
        bob.post(
            f"/api/runners/jobs/{job_id}/heartbeat",
            json={"attempt_id": attempt_a},
            headers=_runner_headers(runner_b["runner_token"]),
        ).status_code
        == 404
    )


def test_concurrent_claims_and_capacity_limits(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "cap@example.com")
    proj1 = _create_local_project(client, csrf, name="P1")
    proj2 = _create_local_project(client, csrf, name="P2")
    _seed_suite(client, csrf, proj1)
    _seed_suite(client, csrf, proj2)

    r1 = _pair_runner(client, csrf, proj1, "r1")
    r2 = _pair_runner(client, csrf, proj1, "r2")
    r3 = _pair_runner(client, csrf, proj1, "r3")
    r4 = _pair_runner(client, csrf, proj2, "r4")

    # Enqueue 1 job on proj1 and race r1 vs r2 -> at most 1 wins
    j1 = client.post(
        f"/api/projects/{proj1}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]

    barrier = Barrier(2)

    def _do_claim(tok: str):
        barrier.wait()
        return client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(tok),
        ).json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_do_claim, [r1["runner_token"], r2["runner_token"]]))
    claimed_jobs = [res["job"] for res in results if res["job"] is not None]
    assert len(claimed_jobs) == 1
    assert claimed_jobs[0]["job_id"] == j1

    # Runner holding active lease gets 409 runner_busy
    winner_tok = (
        r1["runner_token"] if results[0]["job"] is not None else r2["runner_token"]
    )
    idle_tok = (
        r2["runner_token"] if results[0]["job"] is not None else r1["runner_token"]
    )
    assert (
        client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(winner_tok),
        ).status_code
        == 409
    )

    # Enqueue 2 more jobs on proj1 and 1 on proj2: user cap = 2 active leases
    client.post(
        f"/api/projects/{proj1}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    )
    client.post(
        f"/api/projects/{proj1}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    )
    client.post(
        f"/api/projects/{proj2}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    )
    # 2nd claim succeeds (user now at 2/2)
    second = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(idle_tok),
    )
    assert second.json()["job"] is not None
    # 3rd claim on proj1 and claim on proj2 both blocked by user cap (2)
    assert (
        client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(r3["runner_token"]),
        ).json()["job"]
        is None
    )
    assert (
        client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(r4["runner_token"]),
        ).json()["job"]
        is None
    )

    # Per-project runner limit = 5
    _pair_runner(client, csrf, proj1, "r5")
    _pair_runner(client, csrf, proj1, "r6")
    p_code = client.post(
        f"/api/projects/{proj1}/runners/pairing-codes",
        json={"name": "over-limit"},
        headers={"X-CSRF-Token": csrf},
    ).json()["pairing_code"]
    assert (
        client.post(
            "/api/runners/pair",
            json={
                "pairing_code": p_code,
                "contract_version": "1.0",
                "agent_version": "0.1.0",
                "platform": "test",
            },
            headers={"X-ApiScope-Contract": "1.0"},
        ).status_code
        == 409
    )


def test_global_lease_limit_and_queue_limit(tmp_path, monkeypatch):
    c1 = _make_client(tmp_path, monkeypatch)
    c2 = _make_client(tmp_path, monkeypatch)
    c3 = _make_client(tmp_path, monkeypatch)
    u1 = _register_and_login(c1, "u1@example.com")
    u2 = _register_and_login(c2, "u2@example.com")
    u3 = _register_and_login(c3, "u3@example.com")

    runners = []
    for client_u, csrf_u, idx in ((c1, u1, 1), (c2, u2, 2), (c3, u3, 3)):
        pid = _create_local_project(client_u, csrf_u, name=f"Proj{idx}")
        _seed_suite(client_u, csrf_u, pid)
        for j in range(2):
            r = _pair_runner(client_u, csrf_u, pid, f"r-{idx}-{j}")
            enq = client_u.post(
                f"/api/projects/{pid}/jobs/suite",
                json={"suite_path": "suites/core.yaml"},
                headers={"X-CSRF-Token": csrf_u},
            )
            assert enq.status_code == 202
            runners.append((client_u, r["runner_token"]))

    # 4 claims succeed globally; 5th hits global cap = 4
    claimed = 0
    for client_u, tok in runners[:4]:
        res = client_u.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(tok),
        )
        assert res.json()["job"] is not None
        claimed += 1
    assert claimed == 4
    fifth = c3.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(runners[4][1]),
    )
    assert fifth.json()["job"] is None


def test_expired_lease_stale_attempt_and_cancel_races(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "lease@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    runner = _pair_runner(client, csrf, pid)
    tok = runner["runner_token"]

    # 1. Expired CLAIMED lease -> FAILED(runner_lease_expired_outcome_unknown, outcome_uncertain=True)
    jid1 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    claim1 = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    attempt1 = claim1["attempt_id"]

    hist_db = tmp_path / "cloud-data" / "projects" / pid / "history.sqlite"
    with sqlite3.connect(hist_db) as conn:
        conn.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE job_id=?",
            ((datetime.now(UTC) - timedelta(seconds=5)).isoformat(), jid1),
        )

    # Reading job reaps expired lease; never requeued; late heartbeat/result get 409
    detail1 = client.get(f"/api/projects/{pid}/jobs/{jid1}").json()
    assert detail1["status"] == "FAILED"
    assert detail1["error_code"] == "runner_lease_expired_outcome_unknown"
    assert detail1["outcome_uncertain"] is True
    assert (
        client.post(
            f"/api/runners/jobs/{jid1}/heartbeat",
            json={"attempt_id": attempt1},
            headers=_runner_headers(tok),
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/runners/jobs/{jid1}/result",
            json={
                "attempt_id": attempt1,
                "idempotency_key": f"{jid1}:{attempt1}",
                "snapshot_sha256": claim1["snapshot_sha256"],
                "terminal_status": "COMPLETED",
                "error_code": None,
                "error_message": None,
                "evidence_omitted": False,
                "omitted_evidence_reasons": [],
                "run": _sample_run_payload(run_id="run-late-expired"),
                "mutation": None,
            },
            headers=_runner_headers(tok),
        ).status_code
        == 409
    )
    # Claiming again does NOT redispatch jid1
    assert (
        client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(tok),
        ).json()["job"]
        is None
    )

    # 2. Queued cancel is immediate; active cancel flows through heartbeat & progress
    jid_q = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    assert (
        client.post(
            f"/api/projects/{pid}/jobs/{jid_q}/cancel",
            headers={"X-CSRF-Token": csrf},
        ).json()["status"]
        == "CANCELED"
    )

    jid2 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    claim2 = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    attempt2 = claim2["attempt_id"]

    # Wrong attempt_id rejected
    assert (
        client.post(
            f"/api/runners/jobs/{jid2}/heartbeat",
            json={"attempt_id": attempt1},
            headers=_runner_headers(tok),
        ).status_code
        == 409
    )

    # Progress monotonic + mutation total=None allowed
    p1 = client.post(
        f"/api/runners/jobs/{jid2}/progress",
        json={
            "attempt_id": attempt2,
            "seq": 1,
            "current": 0,
            "total": 2,
            "stage": "baseline",
            "message": "Starting",
        },
        headers=_runner_headers(tok),
    )
    assert p1.status_code == 200 and p1.json()["cancel_requested"] is False
    # Duplicate seq is idempotent
    assert (
        client.post(
            f"/api/runners/jobs/{jid2}/progress",
            json={
                "attempt_id": attempt2,
                "seq": 1,
                "current": 0,
                "total": 2,
                "stage": "baseline",
                "message": "Dup",
            },
            headers=_runner_headers(tok),
        ).status_code
        == 200
    )
    # Cancel active job -> CANCELING; heartbeat observes cancel_requested=True
    assert (
        client.post(
            f"/api/projects/{pid}/jobs/{jid2}/cancel",
            headers={"X-CSRF-Token": csrf},
        ).json()["status"]
        == "CANCELING"
    )
    hb = client.post(
        f"/api/runners/jobs/{jid2}/heartbeat",
        json={"attempt_id": attempt2},
        headers=_runner_headers(tok),
    ).json()
    assert hb["status"] == "CANCELING" and hb["cancel_requested"] is True
    # Submit terminal CANCELED
    res_cancel = client.post(
        f"/api/runners/jobs/{jid2}/result",
        json={
            "attempt_id": attempt2,
            "idempotency_key": f"{jid2}:{attempt2}",
            "snapshot_sha256": claim2["snapshot_sha256"],
            "terminal_status": "CANCELED",
            "error_code": "job_canceled",
            "error_message": "Canceled cooperatively",
            "evidence_omitted": False,
            "omitted_evidence_reasons": [],
            "run": None,
            "mutation": None,
        },
        headers=_runner_headers(tok),
    )
    assert (
        res_cancel.status_code == 200
        and res_cancel.json()["final_status"] == "CANCELED"
    )


def test_revoked_credentials_and_restart_reconciliation(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "rev@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    r1 = _pair_runner(client, csrf, pid, "r1")
    r2 = _pair_runner(client, csrf, pid, "r2")

    jid1 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    claim1 = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r1["runner_token"]),
    ).json()["job"]

    # Revoke r1 while job1 is CLAIMED -> transitions immediately to FAILED(runner_revoked_outcome_unknown)
    rev = client.post(
        f"/api/projects/{pid}/runners/{r1['runner_id']}/revoke",
        json={},
        headers={"X-CSRF-Token": csrf},
    )
    assert rev.status_code == 200
    j1_state = client.get(f"/api/projects/{pid}/jobs/{jid1}").json()
    assert j1_state["status"] == "FAILED"
    assert j1_state["error_code"] == "runner_revoked_outcome_unknown"
    assert j1_state["outcome_uncertain"] is True

    # Revoked token fails closed with 401; bad contract header fails with 426
    assert (
        client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(r1["runner_token"]),
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/runners/claim",
            json={"agent_version": "0.1.0"},
            headers=_runner_headers(r2["runner_token"], contract="2.0"),
        ).status_code
        == 426
    )
    assert (
        client.post(
            f"/api/runners/jobs/{jid1}/heartbeat",
            json={"attempt_id": claim1["attempt_id"]},
            headers=_runner_headers(r1["runner_token"]),
        ).status_code
        == 401
    )

    # Simulate crash during revocation before reconciliation + restart recovery
    jid2 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r2["runner_token"]),
    )
    cloud_db = tmp_path / "cloud-data" / "cloud.db"
    with sqlite3.connect(cloud_db) as conn:
        conn.execute(
            "UPDATE cloud_runners SET status='REVOKED', revoked_at=?, reconciliation_pending=1 WHERE runner_id=?",
            (datetime.now(UTC).isoformat(), r2["runner_id"]),
        )

    # Reboot server (fresh create_web_app) -> reconciles pending revocation on startup
    restarted = _make_client(tmp_path, monkeypatch)
    _ = restarted.post(
        "/api/auth/login",
        json={"email": "rev@example.com", "password": "LongPassword123"},
    )
    j2_after = restarted.get(f"/api/projects/{pid}/jobs/{jid2}").json()
    assert j2_after["status"] == "FAILED"
    assert j2_after["error_code"] == "runner_revoked_outcome_unknown"
    assert j2_after["outcome_uncertain"] is True
    with sqlite3.connect(cloud_db) as conn:
        pending = conn.execute(
            "SELECT reconciliation_pending FROM cloud_runners WHERE runner_id=?",
            (r2["runner_id"],),
        ).fetchone()[0]
        leases = conn.execute("SELECT COUNT(*) FROM cloud_active_leases").fetchone()[0]
        assert pending == 0
        assert leases == 0


def test_duplicate_conflicting_atomic_rollback_and_a5_a7_reconnection(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "ingest@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    runner = _pair_runner(client, csrf, pid)
    tok = runner["runner_token"]

    # Enqueue mutation_campaign
    enq = client.post(
        f"/api/projects/{pid}/jobs/mutation",
        json={
            "suite_path": "suites/core.yaml",
            "max_candidates": 50,
            "timeout_seconds": 60,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert enq.status_code == 202
    jid = enq.json()["job_id"]
    claim = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    attempt_id = claim["attempt_id"]
    snap_sha = claim["snapshot_sha256"]

    # Verify snapshot integrity & immutability even if suite on disk is modified later
    assert canonical_fingerprint(claim["inputs_snapshot"]) == snap_sha
    detail = client.get(
        f"/api/projects/{pid}/suites/detail?suite_path=suites/core.yaml"
    ).json()
    client.put(
        f"/api/projects/{pid}/suites/tests",
        json={
            "suite_path": "suites/core.yaml",
            "expected_suite_hash": detail["suite_hash"],
            "confirm_assertions": True,
            "test": {
                "name": "Extra Test",
                "module": "orders",
                "request": {"method": "GET", "url": "http://127.0.0.1:8081/extra"},
                "assertions": [{"type": "status", "equals": 200}],
            },
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert canonical_fingerprint(claim["inputs_snapshot"]) == snap_sha

    report_id = "11111111-2222-4333-8444-555555555555"
    run_id = "run-mut-001"
    run_payload = _sample_run_payload(run_id=run_id)
    mut_payload = _sample_mutation_payload(report_id=report_id, run_id=run_id)
    submission = {
        "attempt_id": attempt_id,
        "idempotency_key": f"{jid}:{attempt_id}",
        "snapshot_sha256": snap_sha,
        "terminal_status": "COMPLETED",
        "error_code": None,
        "error_message": None,
        "evidence_omitted": True,
        "omitted_evidence_reasons": [
            "raw_response_body_omitted",
            "raw_capture_omitted",
        ],
        "run": run_payload,
        "mutation": mut_payload,
    }

    # Atomic rollback check: fail during mutation_reports insert -> zero run rows committed
    import apiscope.data.repositories as repo_mod

    orig_validate = repo_mod._validate_mutation_report_shape

    def _boom(_report):
        raise sqlite3.OperationalError("injected atomic rollback")

    monkeypatch.setattr(repo_mod, "_validate_mutation_report_shape", _boom)
    res_fail = client.post(
        f"/api/runners/jobs/{jid}/result",
        json=submission,
        headers=_runner_headers(tok),
    )
    assert res_fail.status_code == 503
    monkeypatch.setattr(repo_mod, "_validate_mutation_report_shape", orig_validate)

    hist_db = tmp_path / "cloud-data" / "projects" / pid / "history.sqlite"
    mgr = DatabaseManager(hist_db, read_only=True)
    try:
        with mgr.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM case_results").fetchone()[0] == 0
            assert (
                conn.execute("SELECT COUNT(*) FROM mutation_reports").fetchone()[0] == 0
            )
            assert (
                conn.execute(
                    "SELECT status FROM jobs WHERE job_id=?", (jid,)
                ).fetchone()[0]
                == "CLAIMED"
            )
    finally:
        mgr.close()

    # Now submit validly
    ok = client.post(
        f"/api/runners/jobs/{jid}/result",
        json=submission,
        headers=_runner_headers(tok),
    )
    assert ok.status_code == 200
    assert ok.json()["duplicate"] is False
    assert ok.json()["result_origin"] == "runner_reported"
    assert ok.json()["run_id"] == run_id
    assert ok.json()["mutation_report_id"] == report_id

    # Duplicate retry returns duplicate=True with no extra writes
    dup = client.post(
        f"/api/runners/jobs/{jid}/result",
        json=submission,
        headers=_runner_headers(tok),
    )
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True

    # Conflicting payload with same attempt_id + idempotency_key -> 409 attempt_conflict
    conflict_sub = {**submission, "terminal_status": "FAILED"}
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=conflict_sub,
            headers=_runner_headers(tok),
        ).status_code
        == 409
    )

    # Verify A5-A7 project-scoped routes reconnect natively over project history.sqlite
    assert (
        client.get(f"/api/projects/{pid}/runs").json()["items"][0]["run_id"] == run_id
    )
    rep = client.get(f"/api/projects/{pid}/mutation-reports/{report_id}")
    assert rep.status_code == 200 and rep.json()["oracle_kill_score"] == 100.0
    target_id = mut_payload["target_navigation"][0]["target_id"]
    targ = client.get(
        f"/api/projects/{pid}/mutation-reports/{report_id}/targets/{target_id}"
    )
    assert targ.status_code == 200 and targ.json()["case_index"] == 0
    gate = client.get(f"/api/projects/{pid}/quality-gate?run_id={run_id}")
    assert gate.status_code == 200
    qlist = client.get(f"/api/projects/{pid}/assistant/questions")
    assert qlist.status_code == 200
    ans = client.get(
        f"/api/projects/{pid}/assistant/answer?run_id={run_id}&question_id=mutation_survivors"
    )
    assert ans.status_code == 200


def test_contextual_suite_server_compilation_and_manual_lab_snapshot(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "ctx@example.com")
    pid = _create_local_project(client, csrf)
    runner = _pair_runner(client, csrf, pid)
    tok = runner["runner_token"]

    # Save spec, profile, and secretref-only environment
    spec = "openapi: 3.0.0\ninfo: {title: Shop, version: '1'}\npaths:\n  /items:\n    get:\n      responses:\n        '200': {description: ok}\n"
    assert (
        client.put(
            f"/api/projects/{pid}/specification",
            json={"content": spec},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/projects/{pid}/environments/qa",
            json={"name": "qa", "variables": {"API_TOKEN": "secretref:qa/api_token"}},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    plan = client.post(
        f"/api/projects/{pid}/plans", headers={"X-CSRF-Token": csrf}
    ).json()

    # Stale plan hash rejected
    assert (
        client.post(
            f"/api/projects/{pid}/jobs/suite",
            json={"plan_id": plan["plan_id"], "expected_plan_hash": "0" * 64},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 409
    )

    # Enqueue contextual_suite -> server compiles into compiled_suite_yaml
    ctx_job = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={
            "plan_id": plan["plan_id"],
            "expected_plan_hash": plan["plan_hash"],
            "environment_name": "qa",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert ctx_job.status_code == 202
    assert ctx_job.json()["job_type"] == "contextual_suite"

    claim_ctx = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    assert claim_ctx["job_type"] == "contextual_suite"
    assert "compiled_suite_yaml" in claim_ctx["inputs_snapshot"]
    assert (
        claim_ctx["environment_snapshot"]["secret_references"]["API_TOKEN"]
        == "secretref:qa/api_token"
    )
    assert (
        canonical_fingerprint(claim_ctx["inputs_snapshot"])
        == claim_ctx["snapshot_sha256"]
    )

    # Complete contextual job with valid run evidence, then enqueue manual_lab
    ctx_res = client.post(
        f"/api/runners/jobs/{claim_ctx['job_id']}/result",
        json={
            "attempt_id": claim_ctx["attempt_id"],
            "idempotency_key": f"{claim_ctx['job_id']}:{claim_ctx['attempt_id']}",
            "snapshot_sha256": claim_ctx["snapshot_sha256"],
            "terminal_status": "COMPLETED",
            "error_code": None,
            "error_message": None,
            "evidence_omitted": False,
            "omitted_evidence_reasons": [],
            "run": _sample_run_payload(
                run_id="run-ctx-001",
                url="http://127.0.0.1:8081/items",
                source_ref=None,
            ),
            "mutation": None,
        },
        headers=_runner_headers(tok),
    )
    assert ctx_res.status_code == 200

    lab = client.post(
        f"/api/projects/{pid}/jobs/manual-lab",
        json={
            "definition": {
                "name": "Probe",
                "module": "items",
                "request": {
                    "method": "GET",
                    "url": "http://127.0.0.1:8081/items",
                    "timeout": 10,
                    "max_retries": 1,
                },
                "assertions": [{"type": "status", "equals": 200}],
            }
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert lab.status_code == 202
    assert lab.json()["job_type"] == "manual_lab"


def test_malformed_oversized_and_sensitive_result_evidence_rejected(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "sec@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    runner = _pair_runner(client, csrf, pid)
    tok = runner["runner_token"]

    jid = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    claim = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    attempt_id = claim["attempt_id"]
    snap_sha = claim["snapshot_sha256"]

    # Control endpoint > 32 KiB -> 413
    assert (
        client.post(
            "/api/runners/claim",
            content=b'{"agent_version":"' + (b"x" * 33000) + b'"}',
            headers={**_runner_headers(tok), "Content-Type": "application/json"},
        ).status_code
        == 413
    )

    # Result endpoint > 2 MiB -> 413
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            content=b'{"padding":"' + (b"a" * (2 * 1024 * 1024 + 10)) + b'"}',
            headers={**_runner_headers(tok), "Content-Type": "application/json"},
        ).status_code
        == 413
    )

    # Non-finite NaN JSON -> 422
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            content=b'{"attempt_id":"x","duration_ms":NaN}',
            headers={**_runner_headers(tok), "Content-Type": "application/json"},
        ).status_code
        == 422
    )

    base_sub = {
        "attempt_id": attempt_id,
        "idempotency_key": f"{jid}:{attempt_id}",
        "snapshot_sha256": snap_sha,
        "terminal_status": "COMPLETED",
        "error_code": None,
        "error_message": None,
        "evidence_omitted": True,
        "omitted_evidence_reasons": ["raw_response_body_omitted"],
        "run": _sample_run_payload(run_id="run-bad"),
        "mutation": None,
    }

    # 1. Raw response_body in case -> 422 raw_body_forbidden
    bad_body = json.loads(json.dumps(base_sub))
    bad_body["run"]["cases"][0]["response_body"] = '{"secret": 1}'
    r = client.post(
        f"/api/runners/jobs/{jid}/result", json=bad_body, headers=_runner_headers(tok)
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "raw_body_forbidden"

    # 2. Raw replay_capture -> 422
    bad_cap = {**base_sub, "replay_capture": []}
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=bad_cap,
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )

    # 3. Unmasked Authorization header -> 422 sensitive_evidence_rejected
    bad_hdr = json.loads(json.dumps(base_sub))
    bad_hdr["run"]["cases"][0]["request_headers"]["Authorization"] = "Bearer real-jwt"
    r_hdr = client.post(
        f"/api/runners/jobs/{jid}/result", json=bad_hdr, headers=_runner_headers(tok)
    )
    assert (
        r_hdr.status_code == 422
        and r_hdr.json()["detail"]["code"] == "sensitive_evidence_rejected"
    )

    # 4. Secret-named extracted variable -> 422 sensitive_evidence_rejected
    bad_var = json.loads(json.dumps(base_sub))
    bad_var["run"]["cases"][0]["extracted_variables"]["api_key"] = "val"
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=bad_var,
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )

    # 5. URL with query param -> 422 sensitive_evidence_rejected
    bad_url = json.loads(json.dumps(base_sub))
    bad_url["run"]["cases"][0]["url"] = "http://127.0.0.1:8081/health?token=leak"
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=bad_url,
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )

    # 6. Raw Bearer token in error_message -> 422
    bad_msg = {**base_sub, "error_message": "Failed with Bearer abcdef123456"}
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=bad_msg,
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )

    # 7. Mutation payload on suite_run -> 422
    bad_mut = {
        **base_sub,
        "mutation": _sample_mutation_payload(
            report_id="11111111-2222-4333-8444-555555555555", run_id="run-bad"
        ),
    }
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=bad_mut,
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )

    # 8. Invalid target_navigation (traversal) on a mutation job -> 422
    enq_mut = client.post(
        f"/api/projects/{pid}/jobs/mutation",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    # Complete jid first so runner is free
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/result",
            json=base_sub,
            headers=_runner_headers(tok),
        ).status_code
        == 200
    )
    claim_mut = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    bad_nav = _sample_mutation_payload(
        report_id="22222222-2222-4333-8444-555555555555", run_id="run-mut-bad"
    )
    bad_nav["target_navigation"][0]["source_ref"] = "../etc/passwd"
    assert (
        client.post(
            f"/api/runners/jobs/{enq_mut}/result",
            json={
                "attempt_id": claim_mut["attempt_id"],
                "idempotency_key": f"{enq_mut}:{claim_mut['attempt_id']}",
                "snapshot_sha256": claim_mut["snapshot_sha256"],
                "terminal_status": "COMPLETED",
                "error_code": None,
                "error_message": None,
                "evidence_omitted": True,
                "omitted_evidence_reasons": ["raw_capture_omitted"],
                "run": _sample_run_payload(run_id="run-mut-bad"),
                "mutation": bad_nav,
            },
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )


def test_queue_user_limits_progress_bounds_and_canceling_expiry(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "limits@example.com")
    projects = [_create_local_project(client, csrf, name=f"P{i}") for i in range(10)]
    # 11th project hits per-user cap = 10 -> 429
    assert (
        client.post(
            "/api/projects",
            json={"name": "P10", "target_mode": "local"},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 429
    )

    # 10 active runners across projects hits per-user active runner limit = 10 -> 11th returns 409
    for idx, pid in enumerate(projects[:2]):
        for r_i in range(5):
            _pair_runner(client, csrf, pid, f"r-{idx}-{r_i}")
    over_code = client.post(
        f"/api/projects/{projects[2]}/runners/pairing-codes",
        json={"name": "r-over"},
        headers={"X-CSRF-Token": csrf},
    ).json()["pairing_code"]
    assert (
        client.post(
            "/api/runners/pair",
            json={
                "pairing_code": over_code,
                "contract_version": "1.0",
                "agent_version": "0.1.0",
                "platform": "test",
            },
            headers={"X-ApiScope-Contract": "1.0"},
        ).status_code
        == 409
    )

    # Per-user queued job limit = 20 across projects -> 21st returns 429
    _seed_suite(client, csrf, projects[0])
    _seed_suite(client, csrf, projects[1])
    for _ in range(10):
        assert (
            client.post(
                f"/api/projects/{projects[0]}/jobs/suite",
                json={"suite_path": "suites/core.yaml"},
                headers={"X-CSRF-Token": csrf},
            ).status_code
            == 202
        )
    for _ in range(10):
        assert (
            client.post(
                f"/api/projects/{projects[1]}/jobs/suite",
                json={"suite_path": "suites/core.yaml"},
                headers={"X-CSRF-Token": csrf},
            ).status_code
            == 202
        )
    assert (
        client.post(
            f"/api/projects/{projects[1]}/jobs/suite",
            json={"suite_path": "suites/core.yaml"},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 429
    )

    # Revoke one runner on P0 so user drops to 9/10 active runners, then pair on P2
    p0_runners = client.get(f"/api/projects/{projects[0]}/runners").json()["items"]
    assert (
        client.post(
            f"/api/projects/{projects[0]}/runners/{p0_runners[0]['runner_id']}/revoke",
            json={},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )

    # Progress monotonicity + UTF-8 truncation + CANCELING lease expiry
    r_p2 = _pair_runner(client, csrf, projects[2], "r-p2")
    # First free one user queued job by canceling a job in P0
    first_job = client.get(f"/api/projects/{projects[0]}/jobs").json()["items"][0][
        "job_id"
    ]
    assert (
        client.post(
            f"/api/projects/{projects[0]}/jobs/{first_job}/cancel",
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )

    _seed_suite(client, csrf, projects[2])
    jid = client.post(
        f"/api/projects/{projects[2]}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    claim = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r_p2["runner_token"]),
    ).json()["job"]
    attempt = claim["attempt_id"]

    # seq 1 sets current=2, total=5
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/progress",
            json={
                "attempt_id": attempt,
                "seq": 1,
                "current": 2,
                "total": 5,
                "stage": "baseline",
                "message": "é" * 200,
            },
            headers=_runner_headers(r_p2["runner_token"]),
        ).status_code
        == 200
    )
    job_mid = client.get(f"/api/projects/{projects[2]}/jobs/{jid}").json()
    assert len(job_mid["progress_message"].encode("utf-8")) <= 240

    # Decreasing current or current > total rejected with 422
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/progress",
            json={
                "attempt_id": attempt,
                "seq": 2,
                "current": 1,
                "total": 5,
                "stage": "baseline",
                "message": "regress",
            },
            headers=_runner_headers(r_p2["runner_token"]),
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/progress",
            json={
                "attempt_id": attempt,
                "seq": 3,
                "current": 6,
                "total": 5,
                "stage": "baseline",
                "message": "over",
            },
            headers=_runner_headers(r_p2["runner_token"]),
        ).status_code
        == 422
    )
    # total=None after known total allowed (used by mutation qualifying stage)
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/progress",
            json={
                "attempt_id": attempt,
                "seq": 4,
                "current": 2,
                "total": None,
                "stage": "qualifying",
                "message": "Qualifying",
            },
            headers=_runner_headers(r_p2["runner_token"]),
        ).status_code
        == 200
    )

    # Cancel active job -> CANCELING; expire lease -> transitions to CANCELED
    assert (
        client.post(
            f"/api/projects/{projects[2]}/jobs/{jid}/cancel",
            headers={"X-CSRF-Token": csrf},
        ).json()["status"]
        == "CANCELING"
    )
    hist_db = tmp_path / "cloud-data" / "projects" / projects[2] / "history.sqlite"
    with sqlite3.connect(hist_db) as conn:
        conn.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE job_id=?",
            ((datetime.now(UTC) - timedelta(seconds=5)).isoformat(), jid),
        )
    done = client.get(f"/api/projects/{projects[2]}/jobs/{jid}").json()
    assert done["status"] == "CANCELED"
    assert done["error_code"] == "runner_disconnected_during_cancel"
    assert done["outcome_uncertain"] is False


def test_f01_revocation_races_with_claim_heartbeat_progress_and_result(
    tmp_path, monkeypatch
):
    from apiscope.data.repositories import CloudRepository

    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "f01@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    r1 = _pair_runner(client, csrf, pid, "r1")
    r2 = _pair_runner(client, csrf, pid, "r2")

    jid1 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]

    # Race 1: revoke r1 AFTER authenticate_runner succeeds and BEFORE claim_next_job enters lock
    orig_touch = CloudRepository.touch_runner_seen
    revoke_target = {"runner_id": None}

    def touch_and_revoke(self, runner_id: str, now: str) -> None:
        orig_touch(self, runner_id, now)
        if runner_id == revoke_target["runner_id"]:
            revoke_target["runner_id"] = None
            self.revoke_runner(pid, runner_id, now)

    monkeypatch.setattr(CloudRepository, "touch_runner_seen", touch_and_revoke)

    revoke_target["runner_id"] = r1["runner_id"]
    race_claim = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r1["runner_token"]),
    )
    assert race_claim.status_code == 401
    assert race_claim.json()["detail"]["code"] == "runner_unauthorized"

    cloud_db = tmp_path / "cloud-data" / "cloud.db"
    with sqlite3.connect(cloud_db) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM cloud_active_leases").fetchone()[0] == 0
        )
    assert client.get(f"/api/projects/{pid}/jobs/{jid1}").json()["status"] == "QUEUED"

    # Race 2: claim legitimately with r2, then revoke after auth on heartbeat, progress, and result
    claimed = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r2["runner_token"]),
    ).json()["job"]
    attempt = claimed["attempt_id"]

    revoke_target["runner_id"] = r2["runner_id"]
    hb_race = client.post(
        f"/api/runners/jobs/{jid1}/heartbeat",
        json={"attempt_id": attempt},
        headers=_runner_headers(r2["runner_token"]),
    )
    assert hb_race.status_code == 401

    # Re-pair r3, claim jid2, test progress race; re-pair r4, claim jid3, test result race
    r3 = _pair_runner(client, csrf, pid, "r3")
    jid2 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    c2 = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r3["runner_token"]),
    ).json()["job"]
    revoke_target["runner_id"] = r3["runner_id"]
    prog_race = client.post(
        f"/api/runners/jobs/{jid2}/progress",
        json={
            "attempt_id": c2["attempt_id"],
            "seq": 1,
            "current": 0,
            "total": 1,
            "stage": "executing",
            "message": "ok",
        },
        headers=_runner_headers(r3["runner_token"]),
    )
    assert prog_race.status_code == 401

    r4 = _pair_runner(client, csrf, pid, "r4")
    jid3 = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    c3 = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(r4["runner_token"]),
    ).json()["job"]
    revoke_target["runner_id"] = r4["runner_id"]
    res_race = client.post(
        f"/api/runners/jobs/{jid3}/result",
        json={
            "attempt_id": c3["attempt_id"],
            "idempotency_key": f"{jid3}:{c3['attempt_id']}",
            "snapshot_sha256": c3["snapshot_sha256"],
            "terminal_status": "COMPLETED",
            "error_code": None,
            "error_message": None,
            "evidence_omitted": False,
            "omitted_evidence_reasons": [],
            "run": _sample_run_payload(run_id="run-race-3"),
            "mutation": None,
        },
        headers=_runner_headers(r4["runner_token"]),
    )
    assert res_race.status_code == 401
    # Ensure no run or lease persisted from revoked result submission
    assert client.get(f"/api/projects/{pid}/runs").json()["items"] == []


def test_f02_nested_sensitive_evidence_and_progress_rejected(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "f02@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    runner = _pair_runner(client, csrf, pid)
    tok = runner["runner_token"]

    jid = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    claim = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    attempt = claim["attempt_id"]
    snap_sha = claim["snapshot_sha256"]

    # Secret inside progress message -> 422
    assert (
        client.post(
            f"/api/runners/jobs/{jid}/progress",
            json={
                "attempt_id": attempt,
                "seq": 1,
                "current": 0,
                "total": 1,
                "stage": "executing",
                "message": "Using Bearer secret-token-value",
            },
            headers=_runner_headers(tok),
        ).status_code
        == 422
    )

    def _submit_with_actual(actual_val):
        run_p = _sample_run_payload(run_id="run-f02")
        run_p["cases"][0]["assertion_results"][0]["actual"] = actual_val
        return client.post(
            f"/api/runners/jobs/{jid}/result",
            json={
                "attempt_id": attempt,
                "idempotency_key": f"{jid}:{attempt}",
                "snapshot_sha256": snap_sha,
                "terminal_status": "COMPLETED",
                "error_code": None,
                "error_message": None,
                "evidence_omitted": True,
                "omitted_evidence_reasons": ["raw_response_body_omitted"],
                "run": run_p,
                "mutation": None,
            },
            headers=_runner_headers(tok),
        )

    # Nested raw response_body and nested plaintext credentials -> 422, zero persistence
    for bad_val, expected_code in (
        ({"nested": {"response_body": "raw-html"}}, "raw_body_forbidden"),
        ({"auth": {"api_key": "live-secret-123"}}, "sensitive_evidence_rejected"),
        ([{"password": "hunter2"}], "sensitive_evidence_rejected"),
        ({"msg": "Authorization: real-secret"}, "sensitive_evidence_rejected"),
    ):
        resp = _submit_with_actual(bad_val)
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == expected_code

    hist_db = tmp_path / "cloud-data" / "projects" / pid / "history.sqlite"
    mgr = DatabaseManager(hist_db, read_only=True)
    try:
        with mgr.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
            assert (
                conn.execute(
                    "SELECT idempotency_key FROM jobs WHERE job_id=?", (jid,)
                ).fetchone()[0]
                is None
            )
    finally:
        mgr.close()

    # Legitimate structured assertion values + masked credentials are accepted
    good = _submit_with_actual({"user": "alice", "api_key": "***", "token_count": 3})
    assert good.status_code == 200
    assert good.json()["final_status"] == "COMPLETED"


def test_f05_empty_successful_completion_rejected_while_failed_canceled_allowed(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path, monkeypatch)
    csrf = _register_and_login(client, "f05@example.com")
    pid = _create_local_project(client, csrf)
    _seed_suite(client, csrf, pid)
    runner = _pair_runner(client, csrf, pid)
    tok = runner["runner_token"]

    # 1. suite_run COMPLETED with run=None -> 422
    j_suite = client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    c_suite = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    bad_suite = client.post(
        f"/api/runners/jobs/{j_suite}/result",
        json={
            "attempt_id": c_suite["attempt_id"],
            "idempotency_key": f"{j_suite}:{c_suite['attempt_id']}",
            "snapshot_sha256": c_suite["snapshot_sha256"],
            "terminal_status": "COMPLETED",
            "error_code": None,
            "error_message": None,
            "evidence_omitted": False,
            "omitted_evidence_reasons": [],
            "run": None,
            "mutation": None,
        },
        headers=_runner_headers(tok),
    )
    assert bad_suite.status_code == 422
    assert bad_suite.json()["detail"]["code"] == "missing_required_evidence"

    # Legitimate FAILED with run=None is preserved
    ok_fail = client.post(
        f"/api/runners/jobs/{j_suite}/result",
        json={
            "attempt_id": c_suite["attempt_id"],
            "idempotency_key": f"{j_suite}:{c_suite['attempt_id']}",
            "snapshot_sha256": c_suite["snapshot_sha256"],
            "terminal_status": "FAILED",
            "error_code": "local_target_not_authorized",
            "error_message": "Target not authorized",
            "evidence_omitted": False,
            "omitted_evidence_reasons": [],
            "run": None,
            "mutation": None,
        },
        headers=_runner_headers(tok),
    )
    assert ok_fail.status_code == 200 and ok_fail.json()["final_status"] == "FAILED"

    # 2. mutation_campaign COMPLETED with run present but mutation=None -> 422
    j_mut = client.post(
        f"/api/projects/{pid}/jobs/mutation",
        json={"suite_path": "suites/core.yaml"},
        headers={"X-CSRF-Token": csrf},
    ).json()["job_id"]
    c_mut = client.post(
        "/api/runners/claim",
        json={"agent_version": "0.1.0"},
        headers=_runner_headers(tok),
    ).json()["job"]
    bad_mut = client.post(
        f"/api/runners/jobs/{j_mut}/result",
        json={
            "attempt_id": c_mut["attempt_id"],
            "idempotency_key": f"{j_mut}:{c_mut['attempt_id']}",
            "snapshot_sha256": c_mut["snapshot_sha256"],
            "terminal_status": "COMPLETED",
            "error_code": None,
            "error_message": None,
            "evidence_omitted": True,
            "omitted_evidence_reasons": ["raw_capture_omitted"],
            "run": _sample_run_payload(run_id="run-mut-no-rep"),
            "mutation": None,
        },
        headers=_runner_headers(tok),
    )
    assert bad_mut.status_code == 422
    assert bad_mut.json()["detail"]["code"] == "missing_required_evidence"

    # Legitimate CANCELED with run=None, mutation=None is preserved
    ok_cancel = client.post(
        f"/api/runners/jobs/{j_mut}/result",
        json={
            "attempt_id": c_mut["attempt_id"],
            "idempotency_key": f"{j_mut}:{c_mut['attempt_id']}",
            "snapshot_sha256": c_mut["snapshot_sha256"],
            "terminal_status": "CANCELED",
            "error_code": "job_canceled",
            "error_message": "Canceled",
            "evidence_omitted": False,
            "omitted_evidence_reasons": [],
            "run": None,
            "mutation": None,
        },
        headers=_runner_headers(tok),
    )
    assert (
        ok_cancel.status_code == 200 and ok_cancel.json()["final_status"] == "CANCELED"
    )


def test_f04_and_e2e_actual_server_runner_all_four_job_types(tmp_path, monkeypatch):
    import sys

    agent_src = Path(__file__).resolve().parents[2] / "ApiScope-agent" / "src"
    if not agent_src.is_dir():
        pytest.skip("ApiScope-agent/src not available")
    if str(agent_src) not in sys.path:
        sys.path.insert(0, str(agent_src))

    import anyio
    import httpx
    from apiscope_agent.client import CloudRunnerClient
    from apiscope_agent.executor import JobExecutor
    from apiscope_agent.models import RunnerConfig
    from apiscope_agent.runner import RunnerAgent
    from apiscope_agent.secrets import LocalSecretResolver

    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "e2e-cloud-csrf-secret-" + "x" * 24)
    cfg = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "cloud-data"),
        }
    )
    cloud_app = create_web_app(app_config=cfg)
    cloud_client_test = TestClient(cloud_app, base_url="https://testserver")

    csrf = _register_and_login(cloud_client_test, "e2e@example.com")
    pid = _create_local_project(
        cloud_client_test, csrf, name="E2E", target_origin="http://127.0.0.1:8081"
    )
    suite_path = _seed_suite(cloud_client_test, csrf, pid)
    spec = "openapi: 3.0.0\ninfo: {title: E2E, version: '1'}\npaths:\n  /health:\n    get:\n      responses:\n        '200': {description: ok}\n"
    assert (
        cloud_client_test.put(
            f"/api/projects/{pid}/specification",
            json={"content": spec},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    plan = cloud_client_test.post(
        f"/api/projects/{pid}/plans", headers={"X-CSRF-Token": csrf}
    ).json()

    pairing = cloud_client_test.post(
        f"/api/projects/{pid}/runners/pairing-codes",
        json={"name": "e2e-agent"},
        headers={"X-CSRF-Token": csrf},
    ).json()["pairing_code"]

    # Enqueue all 4 job types, including F04 Manual Lab WITHOUT timeout or max_retries
    j_suite = cloud_client_test.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": suite_path},
        headers={"X-CSRF-Token": csrf},
    )
    j_ctx = cloud_client_test.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"plan_id": plan["plan_id"], "expected_plan_hash": plan["plan_hash"]},
        headers={"X-CSRF-Token": csrf},
    )
    j_lab = cloud_client_test.post(
        f"/api/projects/{pid}/jobs/manual-lab",
        json={
            "definition": {
                "name": "Lab No Timeout",
                "module": "orders",
                "request": {
                    "method": "GET",
                    "url": "http://127.0.0.1:8081/health",
                },
                "assertions": [{"type": "status", "equals": 200}],
            }
        },
        headers={"X-CSRF-Token": csrf},
    )
    j_mut = cloud_client_test.post(
        f"/api/projects/{pid}/jobs/mutation",
        json={"suite_path": suite_path, "max_candidates": 10, "timeout_seconds": 30},
        headers={"X-CSRF-Token": csrf},
    )
    for resp in (j_suite, j_ctx, j_lab, j_mut):
        assert resp.status_code == 202

    class _SyncCloudASGI(httpx.BaseTransport):
        def __init__(self, app):
            self._asgi = httpx.ASGITransport(app=app)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            async def _go():
                req = httpx.Request(
                    method=request.method,
                    url=request.url,
                    headers=request.headers,
                    content=request.read(),
                )
                r = await self._asgi.handle_async_request(req)
                body = await r.aread()
                await r.aclose()
                return httpx.Response(
                    status_code=r.status_code,
                    headers=r.headers,
                    content=body,
                    request=request,
                )

            return anyio.run(_go)

    def target_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith("http://127.0.0.1:8081/")
        return httpx.Response(200, json={"status": "ok"})

    runner_client = CloudRunnerClient(
        "https://testserver",
        transport=_SyncCloudASGI(cloud_app),
        sleep_func=lambda _s: None,
    )
    with runner_client:
        paired = runner_client.pair(pairing)
        rcfg = RunnerConfig(
            cloud_url="https://testserver",
            runner_id=paired.runner_id,
            project_id=paired.project_id,
            runner_token=paired.runner_token,
            allowed_targets=["http://127.0.0.1:8081"],
            poll_base_interval_s=0.01,
            poll_max_interval_s=0.05,
            heartbeat_interval_s=15.0,
            lease_ttl_s=60.0,
        )
        executor = JobExecutor(
            allowed_targets=rcfg.allowed_targets,
            secret_resolver=LocalSecretResolver(),
            target_transport=httpx.MockTransport(target_handler),
        )
        agent = RunnerAgent(
            config=rcfg,
            client=runner_client,
            executor=executor,
            sleep_func=lambda _s: None,
        )
        status = agent.run_forever(once=False, max_jobs=4)

    assert status.jobs_completed == 4
    for resp in (j_suite, j_ctx, j_lab, j_mut):
        job_state = cloud_client_test.get(
            f"/api/projects/{pid}/jobs/{resp.json()['job_id']}"
        ).json()
        assert job_state["status"] == "COMPLETED"
        assert job_state["result_origin"] == "runner_reported"
        assert job_state["run_id"] is not None
    mut_state = cloud_client_test.get(
        f"/api/projects/{pid}/jobs/{j_mut.json()['job_id']}"
    ).json()
    assert mut_state["mutation_report_id"] is not None


def test_b01_b02_b03_cloud_runner_regressions(tmp_path, monkeypatch):
    import sys

    agent_src = Path(__file__).resolve().parents[2] / "ApiScope-agent" / "src"
    if not agent_src.is_dir():
        pytest.skip("ApiScope-agent/src not available")
    if str(agent_src) not in sys.path:
        sys.path.insert(0, str(agent_src))

    import anyio
    import httpx
    from apiscope_agent.client import CloudRunnerClient
    from apiscope_agent.executor import JobExecutor
    from apiscope_agent.models import RunnerConfig
    from apiscope_agent.runner import RunnerAgent
    from apiscope_agent.secrets import LocalSecretResolver

    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "b01-b03-csrf-secret-" + "x" * 24)
    cfg = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "cloud-data"),
        }
    )
    cloud_app = create_web_app(app_config=cfg)
    cloud_client = TestClient(cloud_app, base_url="https://testserver")

    csrf = _register_and_login(cloud_client, "b01b03@example.com")
    pid = _create_local_project(
        cloud_client, csrf, name="B01-B03", target_origin="http://127.0.0.1:8081"
    )
    project_root = tmp_path / "cloud-data" / "projects" / pid

    # B-02: Valid namespaced secretrefs accepted; malformed traversal secretrefs rejected
    assert (
        cloud_client.put(
            f"/api/projects/{pid}/environments/qa",
            json={
                "name": "qa",
                "variables": {
                    "API_TOKEN": "secretref:qa/api_token",
                    "ALT_KEY": "secretref:svc:v1/alt_key",
                },
            },
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    for bad_ref in (
        "secretref:../etc/passwd",
        "secretref:qa/../prod",
        "secretref:/etc/passwd",
        "secretref:qa/./key",
        "secretref:qa//key",
        "secretref:qa\\key",
        "secretref:bad key",
    ):
        assert (
            cloud_client.put(
                f"/api/projects/{pid}/environments/bad",
                json={"name": "bad", "variables": {"API_TOKEN": bad_ref}},
                headers={"X-CSRF-Token": csrf},
            ).status_code
            == 422
        )

    # B-01: Suite path containing secret keyword ('suites/auth_tokens.yaml')
    cr_tok = cloud_client.post(
        f"/api/projects/{pid}/suites",
        json={
            "suite_path": "suites/auth_tokens.yaml",
            "name": "Auth Tokens",
            "module": "auth",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert cr_tok.status_code == 201
    assert (
        cloud_client.put(
            f"/api/projects/{pid}/suites/tests",
            json={
                "suite_path": "suites/auth_tokens.yaml",
                "expected_suite_hash": cr_tok.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": "Token Check",
                    "module": "auth",
                    "request": {
                        "method": "GET",
                        "url": "{{base_url}}/token-check",
                        "auth": {"type": "bearer", "token": "{{API_TOKEN}}"},
                    },
                    "assertions": [{"type": "status", "equals": 200}],
                },
            },
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )

    # B-03: Suite with UTF-8 BOM + CRLF + referenced test file + './' relative path
    (project_root / "suites" / "cases").mkdir(parents=True, exist_ok=True)
    ref_bytes = (
        b"\xef\xbb\xbf"
        b"name: Referenced BOM Case\r\n"
        b"module: auth\r\n"
        b"request:\r\n"
        b"  method: GET\r\n"
        b"  url: '{{base_url}}/bom-case'\r\n"
        b"  auth:\r\n"
        b"    type: api_key\r\n"
        b"    name: X-Alt-Key\r\n"
        b"    location: header\r\n"
        b"    value: '{{ALT_KEY}}'\r\n"
        b"assertions:\r\n"
        b"  - type: status\r\n"
        b"    equals: 200\r\n"
    )
    (project_root / "suites" / "cases" / "bom_case.yaml").write_bytes(ref_bytes)
    main_bytes = (
        b"\xef\xbb\xbf"
        b"name: BOM Modular Suite\r\n"
        b"module: auth\r\n"
        b"tests:\r\n"
        b"  - ./cases/bom_case.yaml\r\n"
    )
    (project_root / "suites" / "bom_main.yaml").write_bytes(main_bytes)

    # Spec + Plan for B-02 contextual_suite
    spec = "openapi: 3.0.0\ninfo: {title: Auth, version: '1'}\npaths:\n  /token-check:\n    get:\n      responses:\n        '200': {description: ok}\n"
    assert (
        cloud_client.put(
            f"/api/projects/{pid}/specification",
            json={"content": spec},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    plan = cloud_client.post(
        f"/api/projects/{pid}/plans", headers={"X-CSRF-Token": csrf}
    ).json()

    # Traversal attempts remain rejected
    assert (
        cloud_client.post(
            f"/api/projects/{pid}/jobs/suite",
            json={"suite_path": "../secret.yaml"},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 422
    )

    j_tok = cloud_client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "suites/auth_tokens.yaml", "environment_name": "qa"},
        headers={"X-CSRF-Token": csrf},
    )
    j_bom = cloud_client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={"suite_path": "./suites/bom_main.yaml", "environment_name": "qa"},
        headers={"X-CSRF-Token": csrf},
    )
    j_ctx = cloud_client.post(
        f"/api/projects/{pid}/jobs/suite",
        json={
            "plan_id": plan["plan_id"],
            "expected_plan_hash": plan["plan_hash"],
            "environment_name": "qa",
        },
        headers={"X-CSRF-Token": csrf},
    )
    j_mut = cloud_client.post(
        f"/api/projects/{pid}/jobs/mutation",
        json={
            "suite_path": "./suites/auth_tokens.yaml",
            "environment_name": "qa",
            "max_candidates": 10,
            "timeout_seconds": 30,
        },
        headers={"X-CSRF-Token": csrf},
    )
    for resp in (j_tok, j_bom, j_ctx, j_mut):
        assert resp.status_code == 202

    pairing = cloud_client.post(
        f"/api/projects/{pid}/runners/pairing-codes",
        json={"name": "b01-b03-agent"},
        headers={"X-CSRF-Token": csrf},
    ).json()["pairing_code"]

    class _SyncCloudASGI(httpx.BaseTransport):
        def __init__(self, app):
            self._asgi = httpx.ASGITransport(app=app)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            async def _go():
                req = httpx.Request(
                    method=request.method,
                    url=request.url,
                    headers=request.headers,
                    content=request.read(),
                )
                r = await self._asgi.handle_async_request(req)
                body = await r.aread()
                await r.aclose()
                return httpx.Response(
                    status_code=r.status_code,
                    headers=r.headers,
                    content=body,
                    request=request,
                )

            return anyio.run(_go)

    secret_token_val = "live-qa-bearer-secret-987654"
    secret_alt_val = "live-alt-apikey-secret-54321"

    def target_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token-check":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/bom-case":
            assert request.headers.get("X-Alt-Key") == secret_alt_val
            return httpx.Response(200, json={"bom": True})
        return httpx.Response(404)

    runner_client = CloudRunnerClient(
        "https://testserver",
        transport=_SyncCloudASGI(cloud_app),
        sleep_func=lambda _s: None,
    )
    with runner_client:
        paired = runner_client.pair(pairing)
        rcfg = RunnerConfig(
            cloud_url="https://testserver",
            runner_id=paired.runner_id,
            project_id=paired.project_id,
            runner_token=paired.runner_token,
            allowed_targets=["http://127.0.0.1:8081"],
            poll_base_interval_s=0.01,
            poll_max_interval_s=0.05,
        )
        resolver = LocalSecretResolver(
            local_secrets={
                "qa/api_token": secret_token_val,
                "svc:v1/alt_key": secret_alt_val,
            }
        )
        executor = JobExecutor(
            allowed_targets=rcfg.allowed_targets,
            secret_resolver=resolver,
            target_transport=httpx.MockTransport(target_handler),
        )
        agent = RunnerAgent(
            config=rcfg,
            client=runner_client,
            executor=executor,
            sleep_func=lambda _s: None,
        )
        status = agent.run_forever(once=False, max_jobs=4)

    assert status.jobs_completed == 4
    for resp in (j_tok, j_bom, j_ctx, j_mut):
        job_data = cloud_client.get(
            f"/api/projects/{pid}/jobs/{resp.json()['job_id']}"
        ).json()
        assert job_data["status"] == "COMPLETED"
        assert job_data["run_id"] is not None

    # Confirm original BOM provenance preserved separately and no plaintext secret persisted anywhere
    hist_db = project_root / "history.sqlite"
    hist_bytes = hist_db.read_bytes()
    assert secret_token_val.encode("utf-8") not in hist_bytes
    assert secret_alt_val.encode("utf-8") not in hist_bytes
    bom_run_id = cloud_client.get(
        f"/api/projects/{pid}/jobs/{j_bom.json()['job_id']}"
    ).json()["run_id"]
    run_detail = cloud_client.get(f"/api/projects/{pid}/runs/{bom_run_id}")
    assert run_detail.status_code == 200
    assert "suites/bom_main.yaml" in run_detail.json()["source_fingerprints"]
    assert (
        cloud_client.get(
            f"/api/projects/{pid}/runs/{bom_run_id}/cases/definition?case_index=0"
        ).status_code
        == 200
    )
    mutation_report_id = cloud_client.get(
        f"/api/projects/{pid}/jobs/{j_mut.json()['job_id']}"
    ).json()["mutation_report_id"]
    targets = cloud_client.get(
        f"/api/projects/{pid}/mutation-reports/{mutation_report_id}/targets"
    )
    assert targets.status_code == 200
    assert len(targets.json()["targets"]) <= 200
    assert (
        cloud_client.get(
            f"/api/projects/{pid}/jobs/{j_bom.json()['job_id']}/events?after_event_id=0&limit=3"
        ).status_code
        == 200
    )
    with sqlite3.connect(hist_db) as conn:
        fps_json = conn.execute(
            "SELECT source_fingerprints_json FROM runs WHERE run_id=?",
            (bom_run_id,),
        ).fetchone()[0]
    fps = json.loads(fps_json)
    assert fps["suites/bom_main.yaml"] == hashlib.sha256(main_bytes).hexdigest()
    assert fps["suites/cases/bom_case.yaml"] == hashlib.sha256(ref_bytes).hexdigest()


def test_authorized_public_worker_executes_readonly_job_with_mock_transport(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("APISCOPE_CLOUD_PUBLIC_EXECUTION_ENABLED", "true")
    admin_token = "public-admin-token-" + "x" * 40
    monkeypatch.setenv("APISCOPE_CLOUD_ADMIN_TOKEN", admin_token)
    monkeypatch.delenv("APISCOPE_CLOUD_PUBLIC_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("APISCOPE_CLOUD_PUBLIC_ALLOWED_PROJECTS", raising=False)
    from apiscope.web import cloud

    observed = []

    def target(request: httpx.Request) -> httpx.Response:
        observed.append((request.method, str(request.url)))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        cloud,
        "build_public_transport",
        lambda _origin: httpx.MockTransport(target),
    )
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "public-worker-test-secret-" + "x" * 32)
    cfg = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(tmp_path / "cloud-data"),
        }
    )
    with TestClient(
        create_web_app(app_config=cfg), base_url="https://testserver"
    ) as client:
        csrf = _register_and_login(client, "public-worker@example.com")
        project_id = _create_local_project(
            client,
            csrf,
            name="Public target",
            target_mode="public",
            target_origin="https://api.example.test",
        )
        headers = {"X-CSRF-Token": csrf}
        denied = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/public.yaml"},
            headers=headers,
        )
        assert denied.status_code == 403
        assert (
            client.post(
                f"/api/admin/projects/{project_id}/public-origin",
                json={"origin": "https://api.example.test"},
                headers={"X-ApiScope-Admin-Token": "bad"},
            ).status_code
            == 403
        )
        bound = client.post(
            f"/api/admin/projects/{project_id}/public-origin",
            json={"origin": "https://api.example.test"},
            headers={"X-ApiScope-Admin-Token": admin_token},
        )
        assert bound.status_code == 200
        created = client.post(
            f"/api/projects/{project_id}/suites",
            json={
                "suite_path": "suites/public.yaml",
                "name": "Public",
                "module": "public",
            },
            headers=headers,
        )
        assert created.status_code == 201
        written = client.put(
            f"/api/projects/{project_id}/suites/tests",
            json={
                "suite_path": "suites/public.yaml",
                "expected_suite_hash": created.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": "read health",
                    "module": "public",
                    "request": {
                        "method": "GET",
                        "url": "https://api.example.test/health",
                    },
                    "assertions": [{"type": "status", "equals": 200}],
                },
            },
            headers=headers,
        )
        assert written.status_code == 200
        queued = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/public.yaml", "timeout_seconds": 10},
            headers=headers,
        )
        assert queued.status_code == 202
        job_id = queued.json()["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = client.get(f"/api/projects/{project_id}/jobs/{job_id}").json()[
                "status"
            ]
            if status in {"COMPLETED", "FAILED", "CANCELED"}:
                break
            time.sleep(0.02)
        job = client.get(f"/api/projects/{project_id}/jobs/{job_id}").json()
        assert job["status"] == "COMPLETED", job
        assert job["result_origin"] == "cloud_public_executed"
        assert job["execution_mode"] == "public"
        run_data = client.get(f"/api/projects/{project_id}/runs/{job['run_id']}").json()
        assert observed == [("GET", "https://api.example.test/health")], [
            (case["status"], case.get("error_message"), case.get("url"))
            for case in run_data["results"]
        ]
        client.app.state.cloud_public_worker.stop()
        queued_again = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/public.yaml", "timeout_seconds": 10},
            headers=headers,
        )
        assert queued_again.status_code == 202
        revoked = client.post(
            f"/api/admin/projects/{project_id}/public-origin/revoke",
            json={"origin": "https://api.example.test"},
            headers={"X-ApiScope-Admin-Token": admin_token},
        )
        assert revoked.status_code == 200
        canceled = client.get(
            f"/api/projects/{project_id}/jobs/{queued_again.json()['job_id']}"
        ).json()
        assert canceled["status"] == "CANCELED"


def test_b22_public_generated_and_contextual_suites_plus_f01_f02_lifecycle(
    tmp_path, monkeypatch
):
    import threading

    monkeypatch.setenv("APISCOPE_CLOUD_PUBLIC_EXECUTION_ENABLED", "true")
    admin_token = "public-audit-admin-" + "x" * 32
    monkeypatch.setenv("APISCOPE_CLOUD_ADMIN_TOKEN", admin_token)
    monkeypatch.delenv("APISCOPE_CLOUD_PUBLIC_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("APISCOPE_CLOUD_PUBLIC_ALLOWED_PROJECTS", raising=False)
    monkeypatch.setenv("APISCOPE_CSRF_SECRET", "public-audit-secret-" + "x" * 32)
    from apiscope.data.connection import DatabaseManager
    from apiscope.data.repositories import JobRepository, JobStateConflictError
    from apiscope.web import cloud

    dispatched: list[tuple[str, str, dict[str, str]]] = []
    slow_gate = threading.Event()
    in_step1 = threading.Event()

    def target(request: httpx.Request) -> httpx.Response:
        dispatched.append(
            (
                request.method,
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
            )
        )
        if request.url.path == "/redirect-step":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://api.example.test/leaked?token=abc",
                    "Set-Cookie": "session=public_secret; Path=/",
                },
            )
        if request.url.path == "/slow-step-1":
            in_step1.set()
            slow_gate.wait(timeout=3.0)
            return httpx.Response(200, json={"step": 1})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        cloud,
        "build_public_transport",
        lambda _origin: httpx.MockTransport(target),
    )
    data_root = tmp_path / "cloud-data"
    cfg = load_config(
        overrides={
            "deployment_mode": "cloud",
            "host": "0.0.0.0",
            "data_root": str(data_root),
        }
    )
    with TestClient(
        create_web_app(app_config=cfg), base_url="https://testserver"
    ) as client:
        csrf = _register_and_login(client, "public-audit@example.com")
        project_id = _create_local_project(
            client,
            csrf,
            name="Public Audit Target",
            target_mode="public",
            target_origin="https://api.example.test",
        )
        headers = {"X-CSRF-Token": csrf}
        assert (
            client.post(
                f"/api/admin/projects/{project_id}/public-origin",
                json={"origin": "https://api.example.test"},
                headers={"X-ApiScope-Admin-Token": admin_token},
            ).status_code
            == 200
        )

        # 1. Read-only GET spec -> deterministic generation uses {{base_url}}/health
        ro_spec = (
            "openapi: 3.0.0\ninfo: {title: PublicRead, version: '1'}\n"
            "paths:\n  /health:\n    get:\n      responses:\n        '200': {description: ok}\n"
        )
        assert (
            client.put(
                f"/api/projects/{project_id}/specification",
                json={"content": ro_spec},
                headers=headers,
            ).status_code
            == 200
        )
        gen = client.post(
            f"/api/projects/{project_id}/suites/generate",
            json={
                "suite_path": "suites/det.yaml",
                "overwrite": True,
                "ai_opt_in": False,
            },
            headers=headers,
        )
        assert gen.status_code == 201
        det_detail = client.get(
            f"/api/projects/{project_id}/suites/detail?suite_path=suites/det.yaml"
        ).json()
        # Filter out unsupported negative tests synthesized for GET /health if any,
        # OR verify positive generated test executes cleanly with {{base_url}}.
        ro_positive = [
            t
            for t in det_detail["tests"]
            if str(t["request"]["method"]).upper() == "GET"
            and not t["request"].get("params")
            and "positive" in t.get("tags", [])
        ]
        assert ro_positive
        created_ro = client.post(
            f"/api/projects/{project_id}/suites",
            json={
                "suite_path": "suites/det-ro.yaml",
                "name": "Generated RO",
                "module": ro_positive[0]["module"],
            },
            headers=headers,
        )
        assert created_ro.status_code == 201
        client.put(
            f"/api/projects/{project_id}/suites/tests",
            json={
                "suite_path": "suites/det-ro.yaml",
                "expected_suite_hash": created_ro.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": ro_positive[0]["name"],
                    "module": ro_positive[0]["module"],
                    "request": {
                        "method": "GET",
                        "url": ro_positive[0]["request"]["url"],
                    },
                    "assertions": [{"type": "status", "equals": 200}],
                },
            },
            headers=headers,
        )
        q_det = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/det-ro.yaml", "timeout_seconds": 10},
            headers=headers,
        )
        assert q_det.status_code == 202
        det_job_id = q_det.json()["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get(f"/api/projects/{project_id}/jobs/{det_job_id}").json()[
                "status"
            ] in {"COMPLETED", "FAILED", "CANCELED"}:
                break
            time.sleep(0.02)
        det_job = client.get(f"/api/projects/{project_id}/jobs/{det_job_id}").json()
        assert det_job["status"] == "COMPLETED", det_job
        assert any(u == "https://api.example.test/health" for _, u, _ in dispatched)

        # 2. Contextual compilation with {{base_url}} executes end-to-end
        dispatched.clear()
        plan = client.post(
            f"/api/projects/{project_id}/plans",
            json={"ai_opt_in": False},
            headers=headers,
        )
        assert plan.status_code == 200
        first_scn = next(
            s
            for s in plan.json()["scenarios"]
            if all(st["method"].upper() == "GET" for st in s["steps"])
        )
        approved = client.post(
            f"/api/projects/{project_id}/plans/approve",
            json={
                "plan_id": plan.json()["plan_id"],
                "expected_plan_hash": plan.json()["plan_hash"],
                "scenario_ids": [first_scn["scenario_id"]],
            },
            headers=headers,
        )
        assert approved.status_code == 200
        plan_detail = client.get(
            f"/api/projects/{project_id}/plans/{plan.json()['plan_id']}"
        ).json()
        q_ctx = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={
                "plan_id": plan.json()["plan_id"],
                "expected_plan_hash": plan_detail["plan_hash"],
                "timeout_seconds": 10,
            },
            headers=headers,
        )
        assert q_ctx.status_code == 202, q_ctx.json()
        ctx_id = q_ctx.json()["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get(f"/api/projects/{project_id}/jobs/{ctx_id}").json()[
                "status"
            ] in {"COMPLETED", "FAILED", "CANCELED"}:
                break
            time.sleep(0.02)
        ctx_job = client.get(f"/api/projects/{project_id}/jobs/{ctx_id}").json()
        assert ctx_job["status"] == "COMPLETED", ctx_job
        assert any(u == "https://api.example.test/health" for _, u, _ in dispatched)

        # 3. Full RuleBasedGenerator suite with unsupported negative/POST tests is rejected cleanly (never silent partial/empty COMPLETED)
        q_unsupported = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/det.yaml", "timeout_seconds": 10},
            headers=headers,
        )
        if any(
            str(t["request"]["method"]).upper() not in {"GET", "HEAD", "OPTIONS"}
            or bool(t["request"].get("params"))
            for t in det_detail["tests"]
        ):
            assert q_unsupported.status_code == 422
            assert (
                q_unsupported.json()["detail"]["code"] == "public_request_unsupported"
            )

        # 4. B22-F01 redirect + cookie forwarding blocked end-to-end
        dispatched.clear()
        s_redir = client.post(
            f"/api/projects/{project_id}/suites",
            json={
                "suite_path": "suites/redir-cookie.yaml",
                "name": "RedirCookie",
                "module": "public",
            },
            headers=headers,
        )
        assert s_redir.status_code == 201
        r1 = client.put(
            f"/api/projects/{project_id}/suites/tests",
            json={
                "suite_path": "suites/redir-cookie.yaml",
                "expected_suite_hash": s_redir.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": "redirect and set cookie",
                    "module": "public",
                    "request": {
                        "method": "GET",
                        "url": "{{base_url}}/redirect-step",
                    },
                    "assertions": [{"type": "status", "equals": 302}],
                },
            },
            headers=headers,
        )
        assert r1.status_code == 200
        r2 = client.put(
            f"/api/projects/{project_id}/suites/tests",
            json={
                "suite_path": "suites/redir-cookie.yaml",
                "expected_suite_hash": r1.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": "follow up request",
                    "module": "public",
                    "request": {
                        "method": "GET",
                        "url": "{{base_url}}/follow-up",
                    },
                    "assertions": [{"type": "status", "equals": 200}],
                },
            },
            headers=headers,
        )
        assert r2.status_code == 200
        q_rc = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/redir-cookie.yaml", "timeout_seconds": 10},
            headers=headers,
        )
        assert q_rc.status_code == 202
        rc_id = q_rc.json()["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get(f"/api/projects/{project_id}/jobs/{rc_id}").json()[
                "status"
            ] in {"COMPLETED", "FAILED", "CANCELED"}:
                break
            time.sleep(0.02)
        assert (
            client.get(f"/api/projects/{project_id}/jobs/{rc_id}").json()["status"]
            == "COMPLETED"
        )
        assert [u for _, u, _ in dispatched] == [
            "https://api.example.test/redirect-step",
            "https://api.example.test/follow-up",
        ]
        assert all("cookie" not in hdrs for _, _, hdrs in dispatched)

        # 5. B22-F02 heartbeat failure stops subsequent requests and cleans active leases
        dispatched.clear()
        in_step1.clear()
        slow_gate.clear()
        s_hb = client.post(
            f"/api/projects/{project_id}/suites",
            json={
                "suite_path": "suites/hb-stop.yaml",
                "name": "HbStop",
                "module": "public",
            },
            headers=headers,
        )
        assert s_hb.status_code == 201
        h1 = client.put(
            f"/api/projects/{project_id}/suites/tests",
            json={
                "suite_path": "suites/hb-stop.yaml",
                "expected_suite_hash": s_hb.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": "slow step 1",
                    "module": "public",
                    "request": {"method": "GET", "url": "{{base_url}}/slow-step-1"},
                    "assertions": [{"type": "status", "equals": 200}],
                },
            },
            headers=headers,
        )
        h2 = client.put(
            f"/api/projects/{project_id}/suites/tests",
            json={
                "suite_path": "suites/hb-stop.yaml",
                "expected_suite_hash": h1.json()["suite_hash"],
                "confirm_assertions": True,
                "test": {
                    "name": "step 2 should not run",
                    "module": "public",
                    "request": {"method": "GET", "url": "{{base_url}}/step-2"},
                    "assertions": [{"type": "status", "equals": 200}],
                },
            },
            headers=headers,
        )
        assert h2.status_code == 200

        client.app.state.cloud_public_worker.heartbeat_interval_s = 0.05

        def fail_hb(_self, *_args, **_kwargs):
            raise JobStateConflictError("attempt_conflict")

        monkeypatch.setattr(JobRepository, "heartbeat_public_job", fail_hb)
        q_hb = client.post(
            f"/api/projects/{project_id}/jobs/suite",
            json={"suite_path": "suites/hb-stop.yaml", "timeout_seconds": 10},
            headers=headers,
        )
        assert q_hb.status_code == 202
        hb_job_id = q_hb.json()["job_id"]
        assert in_step1.wait(timeout=3.0)
        time.sleep(0.15)
        slow_gate.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get(f"/api/projects/{project_id}/jobs/{hb_job_id}").json()[
                "status"
            ] in {"COMPLETED", "FAILED", "CANCELED"}:
                break
            time.sleep(0.02)
        hb_job = client.get(f"/api/projects/{project_id}/jobs/{hb_job_id}").json()
        assert hb_job["status"] == "FAILED"
        assert hb_job["error_code"] == "public_lease_lost"
        assert hb_job["outcome_uncertain"] is True
        assert all(u != "https://api.example.test/step-2" for _, u, _ in dispatched)

        mgr = DatabaseManager(data_root / "cloud.db")
        try:
            with mgr.connection() as conn:
                lease_cnt = conn.execute(
                    "SELECT COUNT(*) FROM cloud_active_leases"
                ).fetchone()[0]
                assert lease_cnt == 0
        finally:
            mgr.close()
