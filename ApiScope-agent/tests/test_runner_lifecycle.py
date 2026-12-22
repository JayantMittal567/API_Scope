"""End-to-end lifecycle tests: heartbeats, progress, cancel, retries, disconnects, revocation."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from apiscope.core.provenance import canonical_fingerprint
from apiscope_agent.client import CloudRunnerClient
from apiscope_agent.executor import JobExecutor
from apiscope_agent.models import RunnerConfig
from apiscope_agent.runner import RunnerAgent
from apiscope_agent.secrets import LocalSecretResolver
from tests.mock_cloud import MockCloudState, build_mock_cloud_app, make_cloud_transport


class _DropFirstResultTransport(httpx.BaseTransport):
    """Wraps ASGI transport to simulate a TCP drop AFTER the server committed /result."""

    def __init__(self, inner: httpx.BaseTransport, *, drop_once: bool = False) -> None:
        self.inner = inner
        self.drop_once = drop_once

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        if self.drop_once and request.url.path.endswith("/result"):
            self.drop_once = False
            raise httpx.ReadTimeout(
                "Simulated connection drop after server commit", request=request
            )
        return response

    def close(self) -> None:
        self.inner.close()


def _make_suite_inputs(num_tests: int = 1, path: str = "/ping") -> dict[str, Any]:
    return {
        "execution_target_origin": "http://127.0.0.1:8080",
        "safety_policy": "READ_ONLY",
        "collection": {
            "name": "Lifecycle Suite",
            "module": "core",
            "tests": [
                {
                    "name": f"check {i}",
                    "module": "core",
                    "request": {"method": "GET", "url": f"{{{{base_url}}}}{path}"},
                    "assertions": [{"type": "status", "equals": 200}],
                }
                for i in range(num_tests)
            ],
        },
    }


def _pair_agent(
    state: MockCloudState,
    *,
    target_handler: Any,
    transport_wrapper: httpx.BaseTransport | None = None,
    result_backoffs: tuple[float, ...] = (0.01, 0.01, 0.01),
) -> tuple[RunnerAgent, CloudRunnerClient]:
    app = build_mock_cloud_app(state)
    cloud_transport = transport_wrapper or make_cloud_transport(app)
    client = CloudRunnerClient(
        "https://cloud.apiscope.test",
        transport=cloud_transport,
        sleep_func=lambda _s: None,
    )
    code = state.create_pairing_code("test-runner")
    paired = client.pair(code)
    cfg = RunnerConfig(
        cloud_url="https://cloud.apiscope.test",
        runner_id=paired.runner_id,
        project_id=paired.project_id,
        runner_token=paired.runner_token,
        allowed_targets=["http://127.0.0.1:8080"],
        poll_base_interval_s=paired.poll_policy.base_interval_s,
        poll_max_interval_s=paired.poll_policy.max_interval_s,
        poll_jitter_ratio=paired.poll_policy.jitter_ratio,
        heartbeat_interval_s=paired.heartbeat_interval_s,
        lease_ttl_s=paired.lease_ttl_s,
    )
    executor = JobExecutor(
        allowed_targets=cfg.allowed_targets,
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(target_handler),
    )
    agent = RunnerAgent(
        config=cfg,
        client=client,
        executor=executor,
        result_retry_backoffs_s=result_backoffs,
        sleep_func=lambda _s: None,
    )
    return agent, client


def test_concurrent_heartbeats_and_monotonic_progress() -> None:
    state = MockCloudState()
    state.heartbeat_interval_s = 0.03
    state.lease_ttl_s = 5.0

    def slow_target(_req: httpx.Request) -> httpx.Response:
        time.sleep(0.06)
        return httpx.Response(200, json={"ok": True})

    inputs = _make_suite_inputs(num_tests=3)
    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
    )

    agent, client = _pair_agent(state, target_handler=slow_target)
    with client:
        final = agent.run_forever(once=True)

    assert final.jobs_completed == 1
    assert job.status == "COMPLETED"
    assert job.heartbeat_count >= 2
    seqs = [e["seq"] for e in job.progress_events]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)


def test_cooperative_cancellation_via_heartbeat_and_progress() -> None:
    # 1. Cancel signaled via heartbeat
    state1 = MockCloudState()
    state1.heartbeat_interval_s = 0.02
    state1.auto_cancel_after_heartbeats = 1
    dispatched1 = 0

    def slow_target(_req: httpx.Request) -> httpx.Response:
        nonlocal dispatched1
        dispatched1 += 1
        time.sleep(0.05)
        return httpx.Response(200)

    job1 = state1.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=_make_suite_inputs(num_tests=5),
        execution_target_origin="http://127.0.0.1:8080",
    )
    agent1, client1 = _pair_agent(state1, target_handler=slow_target)
    with client1:
        agent1.run_forever(once=True)
    assert job1.status == "CANCELED"
    assert dispatched1 < 5

    # 2. Cancel signaled via progress
    state2 = MockCloudState()
    state2.auto_cancel_on_progress_seq = 2
    dispatched2 = 0

    def fast_target(_req: httpx.Request) -> httpx.Response:
        nonlocal dispatched2
        dispatched2 += 1
        return httpx.Response(200)

    job2 = state2.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=_make_suite_inputs(num_tests=5),
        execution_target_origin="http://127.0.0.1:8080",
    )
    agent2, client2 = _pair_agent(state2, target_handler=fast_target)
    with client2:
        agent2.run_forever(once=True)
    assert job2.status == "CANCELED"
    assert dispatched2 < 5


def test_idempotent_result_retry_and_no_duplicate_target_execution() -> None:
    state = MockCloudState()
    # Two transient 503s followed by a dropped ack after commit -> retry gets duplicate=True
    state.result_transient_failures = [503, 503]
    app = build_mock_cloud_app(state)
    faulty_transport = _DropFirstResultTransport(
        make_cloud_transport(app), drop_once=True
    )

    target_hits = 0

    def target_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal target_hits
        target_hits += 1
        return httpx.Response(200, json={"ok": True})

    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=_make_suite_inputs(num_tests=1),
        execution_target_origin="http://127.0.0.1:8080",
    )

    agent, client = _pair_agent(
        state,
        target_handler=target_handler,
        transport_wrapper=faulty_transport,
    )
    with client:
        final = agent.run_forever(once=True)

    # Target endpoint must be invoked ONLY ONCE despite 3 communication failures on /result!
    assert target_hits == 1
    assert final.jobs_completed == 1
    assert final.outcome_uncertain is False
    assert job.status == "COMPLETED"
    assert len(job.submitted_payloads) == 1


def test_exhausted_result_retries_marks_outcome_uncertain_without_rerun() -> None:
    state = MockCloudState()
    state.result_transient_failures = [503, 503, 503, 503]
    target_hits = 0

    def target_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal target_hits
        target_hits += 1
        return httpx.Response(200)

    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=_make_suite_inputs(num_tests=1),
        execution_target_origin="http://127.0.0.1:8080",
    )
    agent, client = _pair_agent(state, target_handler=target_handler)
    with client:
        final = agent.run_forever(once=True)

    assert target_hits == 1
    assert final.outcome_uncertain is True
    assert final.last_error_code == "cloud_communication_error"
    assert job.status == "CLAIMED" or job.status == "RUNNING"


def test_expired_lease_disconnect_marks_uncertain_and_blocks_late_result() -> None:
    state = MockCloudState()
    target_hits = 0

    def target_and_expire(_req: httpx.Request) -> httpx.Response:
        nonlocal target_hits
        target_hits += 1
        # Simulate disconnect long enough that server reaps the lease before /result
        for jid in list(state.jobs):
            state.force_expire_job_lease(jid)
        return httpx.Response(200)

    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=_make_suite_inputs(num_tests=1),
        execution_target_origin="http://127.0.0.1:8080",
    )
    agent, client = _pair_agent(state, target_handler=target_and_expire)
    with client:
        final = agent.run_forever(once=True)

    assert target_hits == 1
    assert job.status == "FAILED"
    assert job.error_code == "runner_lease_expired_outcome_unknown"
    assert final.outcome_uncertain is True
    assert final.last_error_code == "attempt_conflict"


def test_revoked_token_stops_accepting_work_immediately() -> None:
    state = MockCloudState()
    job1_hits = 0

    def target_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal job1_hits
        job1_hits += 1
        # Revoke token while job is executing
        for rid in list(state.runners):
            state.revoke_runner(rid)
        return httpx.Response(200)

    inputs = _make_suite_inputs(num_tests=1)
    j1 = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        snapshot_sha256=canonical_fingerprint(inputs),
    )
    j2 = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        snapshot_sha256=canonical_fingerprint(inputs),
    )

    agent, client = _pair_agent(state, target_handler=target_handler)
    with client:
        final = agent.run_forever(once=False, max_jobs=5)

    assert job1_hits == 1
    assert final.token_revoked is True
    assert final.state == "revoked"
    assert final.outcome_uncertain is True
    assert j1.error_code == "runner_revoked_outcome_unknown"
    # Second job remained untouched in queue; runner never claimed again
    assert j2.status == "QUEUED"


def test_cloud_target_drift_fails_closed_end_to_end() -> None:
    state = MockCloudState()
    target_hits = 0

    def target_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal target_hits
        target_hits += 1
        return httpx.Response(200)

    # Cloud project target_origin was edited to port 9090; runner only allows 8080
    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot={
            "execution_target_origin": "http://127.0.0.1:9090",
            "safety_policy": "READ_ONLY",
            "collection": {
                "name": "Drift Suite",
                "module": "core",
                "tests": [
                    {
                        "name": "probe",
                        "module": "core",
                        "request": {"method": "GET", "url": "{{base_url}}/ping"},
                        "assertions": [{"type": "status", "equals": 200}],
                    }
                ],
            },
        },
        execution_target_origin="http://127.0.0.1:9090",
    )

    agent, client = _pair_agent(state, target_handler=target_handler)
    with client:
        final = agent.run_forever(once=True)

    assert target_hits == 0
    assert job.status == "FAILED"
    assert job.error_code == "local_target_not_authorized"
    assert final.last_terminal_status == "FAILED"
    assert final.last_error_code == "local_target_not_authorized"


def test_pre_expired_or_malformed_claim_lease_dispatches_zero_target_requests() -> None:
    from apiscope_agent.models import JobClaimSnapshot

    for bad_deadline, expected_status, expected_code in (
        (
            (datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
            "LEASE_EXPIRED",
            "attempt_conflict",
        ),
        ("not-a-timestamp", "LEASE_INVALID", "invalid_lease_deadline"),
        ("2026-12-22T18:00:00", "LEASE_INVALID", "invalid_lease_deadline"),
    ):
        state = MockCloudState()
        target_hits = 0

        def target_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal target_hits
            target_hits += 1
            return httpx.Response(200)

        agent, client = _pair_agent(state, target_handler=target_handler)
        inputs = _make_suite_inputs(num_tests=2)
        claim = JobClaimSnapshot(
            job_id="11111111-1111-4111-8111-111111111111",
            attempt_id="22222222-2222-4222-8222-222222222222",
            job_type="suite_run",
            lease_expires_at=bad_deadline,
            snapshot_sha256=canonical_fingerprint(inputs),
            inputs_snapshot=inputs,
            execution_target_origin="http://127.0.0.1:8080",
            safety_policy="READ_ONLY",
        )
        with client:
            cont = agent.process_claimed_job(claim)
        assert cont is True
        assert target_hits == 0
        assert agent.status.outcome_uncertain is False
        assert agent.status.last_terminal_status == expected_status
        assert agent.status.last_error_code == expected_code


def test_lease_deadline_expires_mid_suite_prevents_subsequent_dispatches() -> None:
    state = MockCloudState()
    state.heartbeat_interval_s = 10.0  # Keep heartbeat quiet so local deadline governs
    target_hits = 0
    now_box = [datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)]

    def target_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal target_hits
        target_hits += 1
        # Advance clock past the 30s lease after the 1st target request
        now_box[0] = now_box[0] + timedelta(seconds=31)
        return httpx.Response(200)

    inputs = _make_suite_inputs(num_tests=5)
    app = build_mock_cloud_app(state)
    client = CloudRunnerClient(
        "https://cloud.apiscope.test",
        transport=make_cloud_transport(app),
        sleep_func=lambda _s: None,
    )
    code = state.create_pairing_code("deadline-runner")
    paired = client.pair(code)
    cfg = RunnerConfig(
        cloud_url="https://cloud.apiscope.test",
        runner_id=paired.runner_id,
        project_id=paired.project_id,
        runner_token=paired.runner_token,
        allowed_targets=["http://127.0.0.1:8080"],
        heartbeat_interval_s=10.0,
        lease_ttl_s=30.0,
    )
    executor = JobExecutor(
        allowed_targets=cfg.allowed_targets,
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(target_handler),
    )
    agent = RunnerAgent(
        config=cfg,
        client=client,
        executor=executor,
        sleep_func=lambda _s: None,
        now_func=lambda: now_box[0],
    )
    from apiscope_agent.models import JobClaimSnapshot

    claim = JobClaimSnapshot(
        job_id="33333333-3333-4333-8333-333333333333",
        attempt_id="44444444-4444-4444-8444-444444444444",
        job_type="suite_run",
        lease_expires_at=(now_box[0] + timedelta(seconds=30)).isoformat(),
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        safety_policy="READ_ONLY",
    )
    with client:
        cont = agent.process_claimed_job(claim)
    assert cont is True
    assert target_hits == 1
    assert agent.status.outcome_uncertain is True
    assert agent.status.last_terminal_status == "LEASE_EXPIRED"
    assert agent.status.last_error_code == "attempt_conflict"


def test_heartbeat_renewed_deadline_extends_execution_safely() -> None:
    state = MockCloudState()
    state.heartbeat_interval_s = 0.02
    state.lease_ttl_s = 1.0
    target_hits = 0

    def slow_target(_req: httpx.Request) -> httpx.Response:
        nonlocal target_hits
        target_hits += 1
        time.sleep(0.05)
        return httpx.Response(200)

    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=_make_suite_inputs(num_tests=3),
        execution_target_origin="http://127.0.0.1:8080",
    )
    agent, client = _pair_agent(state, target_handler=slow_target)
    with client:
        final = agent.run_forever(once=True)
    assert target_hits == 3
    assert final.jobs_completed == 1
    assert job.status == "COMPLETED"
    assert job.heartbeat_count >= 1


def test_b04_mid_suite_revocation_marks_outcome_uncertain_with_zero_subsequent_dispatches() -> (
    None
):
    state = MockCloudState()
    state.heartbeat_interval_s = 0.02
    dispatched: list[str] = []

    def target_handler(req: httpx.Request) -> httpx.Response:
        dispatched.append(str(req.url))
        # Revoke token immediately after the first target dispatch; sleep long enough
        # for the heartbeat thread to observe 401 before test 2 can dispatch.
        for rid in list(state.runners):
            state.revoke_runner(rid)
        time.sleep(0.08)
        return httpx.Response(200)

    inputs = _make_suite_inputs(num_tests=4)
    job = state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        snapshot_sha256=canonical_fingerprint(inputs),
    )

    agent, client = _pair_agent(state, target_handler=target_handler)
    with client:
        final = agent.run_forever(once=False, max_jobs=5)

    assert len(dispatched) == 1
    assert final.state == "revoked"
    assert final.token_revoked is True
    assert final.outcome_uncertain is True
    assert job.status == "FAILED"
    assert job.error_code == "runner_revoked_outcome_unknown"


def test_b04_pre_dispatch_policy_rejection_keeps_dispatch_attempted_false() -> None:
    state = MockCloudState()
    dispatched: list[str] = []

    inputs = {
        "execution_target_origin": "http://127.0.0.1:9090",
        "safety_policy": "READ_ONLY",
        "collection": {
            "name": "Blocked Suite",
            "module": "core",
            "tests": [
                {
                    "name": "blocked",
                    "module": "core",
                    "request": {"method": "GET", "url": "{{base_url}}/ping"},
                    "assertions": [{"type": "status", "equals": 200}],
                }
            ],
        },
    }
    state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:9090",
        snapshot_sha256=canonical_fingerprint(inputs),
    )

    executor = JobExecutor(
        allowed_targets=["http://127.0.0.1:8080"],
        secret_resolver=LocalSecretResolver(),
        target_transport=httpx.MockTransport(
            lambda r: (dispatched.append(str(r.url)), httpx.Response(200))[1]
        ),
    )
    from apiscope_agent.models import JobClaimSnapshot

    claim = JobClaimSnapshot(
        job_id="55555555-5555-4555-8555-555555555555",
        attempt_id="66666666-6666-4666-8666-666666666666",
        job_type="suite_run",
        lease_expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
        snapshot_sha256=canonical_fingerprint(inputs),
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:9090",
        safety_policy="READ_ONLY",
    )
    outcome, submission = executor.execute_claim(
        claim, should_abort=lambda: False, on_progress=lambda *_a: None
    )
    assert dispatched == []
    assert outcome.dispatch_attempted is False
    assert outcome.policy_blocked is True
    assert submission["terminal_status"] == "FAILED"
    assert submission["error_code"] == "local_target_not_authorized"


def test_b04_mid_mutation_baseline_revocation_marks_outcome_uncertain() -> None:
    state = MockCloudState()
    state.heartbeat_interval_s = 0.02
    dispatched: list[str] = []

    def target_handler(req: httpx.Request) -> httpx.Response:
        dispatched.append(str(req.url))
        for rid in list(state.runners):
            state.revoke_runner(rid)
        time.sleep(0.08)
        return httpx.Response(200, json={"ok": True})

    inputs = _make_suite_inputs(num_tests=3)
    inputs["max_candidates"] = 10
    inputs["timeout_seconds"] = 30
    state.enqueue_job(
        job_type="mutation_campaign",
        inputs_snapshot=inputs,
        execution_target_origin="http://127.0.0.1:8080",
        snapshot_sha256=canonical_fingerprint(inputs),
    )

    agent, client = _pair_agent(state, target_handler=target_handler)
    with client:
        final = agent.run_forever(once=False, max_jobs=5)

    assert len(dispatched) == 1
    assert final.state == "revoked"
    assert final.token_revoked is True
    assert final.outcome_uncertain is True
