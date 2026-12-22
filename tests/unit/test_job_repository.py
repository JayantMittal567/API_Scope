import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    JobEventError,
    JobPayloadError,
    JobPersistenceError,
    JobQueueFullError,
    JobRepository,
    JobStateConflictError,
    check_database_readiness,
)


@pytest.fixture
def repo(tmp_path):
    manager = DatabaseManager(tmp_path / "jobs.db")
    repository = JobRepository(manager)
    yield repository
    manager.close()


def create(repo, **kwargs):
    return repo.create_job(
        "suite_run",
        {"workspace_ref": ".", "suite_path": "suite.yaml"},
        "READ_ONLY",
        "session:0123456789abcdef",
        **kwargs,
    )


def test_schema_and_lifecycle(repo):
    queued = create(repo)
    assert queued.status == "QUEUED"
    assert check_database_readiness(repo.db_manager.db_path)
    claimed = repo.claim_next_queued()
    assert claimed.status == "RUNNING"
    repo.update_progress(claimed.job_id, 500, None, "working")
    completed = repo.complete_job(claimed.job_id, {"summary": "ok"})
    assert completed.status == "COMPLETED"
    assert [
        e["event_type"] for e in repo.list_events_after(queued.job_id, 0).events
    ] == ["QUEUED", "RUNNING", "PROGRESS", "COMPLETED"]


def test_public_job_claim_separation_cancellation_and_restart_recovery(repo):
    job = repo.enqueue_runner_job(
        "suite_run",
        {"suite_path": "suite.yaml"},
        "READ_ONLY",
        "user:0123456789abcdef",
        snapshot_sha256="a" * 64,
        inputs_snapshot_json='{"suite_content":"{}"}',
        execution_target_origin="https://api.example.test:443",
        environment_snapshot_json=None,
        execution_mode="public",
    )
    assert repo.claim_next_runner_job("local-runner") is None
    claimed = repo.claim_next_public_job()
    assert claimed is not None
    assert claimed.job_id == job.job_id
    assert claimed.execution_mode == "public"

    canceled = repo.cancel_project_job(job.job_id)
    assert canceled.status == "CANCELING"
    finished = repo.complete_public_job(
        job.job_id,
        attempt_id=claimed.attempt_id,
        snapshot_sha256="a" * 64,
        terminal_status="CANCELED",
        error_code="job_canceled",
        error_message="canceled",
        outcome_uncertain=False,
        result_summary={"execution_mode": "public"},
    )
    assert finished.status == "CANCELED"
    assert finished.result_origin == "cloud_public_executed"

    interrupted = repo.enqueue_runner_job(
        "suite_run",
        {"suite_path": "suite.yaml"},
        "READ_ONLY",
        "user:0123456789abcdef",
        snapshot_sha256="b" * 64,
        inputs_snapshot_json='{"suite_content":"{}"}',
        execution_target_origin="https://api.example.test:443",
        environment_snapshot_json=None,
        execution_mode="public",
    )
    started = repo.claim_next_public_job()
    assert started is not None and started.job_id == interrupted.job_id
    recovered = repo.reconcile_public_jobs()
    assert recovered == [interrupted.job_id]
    state = repo.get_job(interrupted.job_id)
    assert state.status == "FAILED"
    assert state.outcome_uncertain is True
    assert repo.claim_next_public_job() is None


def test_cancel_race_and_idempotency(repo):
    job = create(repo)
    running = repo.claim_next_queued()
    canceled = repo.request_cancel(running.job_id)
    assert canceled.status == "CANCELING"
    assert repo.request_cancel(running.job_id).status == "CANCELING"
    with pytest.raises(JobStateConflictError):
        repo.complete_job(running.job_id, {})
    assert repo.mark_canceled(running.job_id).status == "CANCELED"
    assert repo.request_cancel(job.job_id).status == "CANCELED"


def test_queue_capacity_and_parallel_claims(repo):
    barrier = Barrier(30)

    def submit(_):
        barrier.wait()
        try:
            create(repo)
            return True
        except JobQueueFullError:
            return False

    with ThreadPoolExecutor(max_workers=30) as pool:
        accepted = list(pool.map(submit, range(30)))
    assert sum(accepted) == 20
    assert len(repo.list_jobs(limit=100)) == 20
    assert (
        sum(
            len(repo.list_events_after(job.job_id, 0).events)
            for job in repo.list_jobs(limit=100)
        )
        == 20
    )


def test_run_delete_sets_null_and_events_cascade(repo):
    with repo.db_manager.connection() as conn:
        conn.execute(
            "INSERT INTO runs(run_id,started_at,finished_at,duration_ms,total_tests,passed_tests,failed_tests,error_tests,skipped_tests) VALUES('r','x','x',0,0,0,0,0,0)"
        )
    job = create(repo)
    repo.claim_next_queued()
    job = repo.complete_job(job.job_id, {}, run_id="r")
    with repo.db_manager.connection() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        conn.execute("DELETE FROM runs WHERE run_id='r'")
        assert (
            conn.execute(
                "SELECT run_id FROM jobs WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            is None
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            == 3
        )
    with repo.db_manager.connection() as conn:
        conn.execute("DELETE FROM jobs WHERE job_id=?", (job.job_id,))
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            == 0
        )


def test_concurrent_claims(repo):
    for _ in range(8):
        create(repo)
    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed = list(pool.map(lambda _: repo.claim_next_queued(), range(8)))
    assert len({j.job_id for j in claimed if j}) == 8


def test_completed_suite_job_attaches_run_atomically(repo):
    with repo.db_manager.connection() as conn:
        conn.execute(
            "INSERT INTO runs(run_id,started_at,finished_at,duration_ms,total_tests,passed_tests,failed_tests,error_tests,skipped_tests) VALUES('attached','x','x',0,0,0,0,0,0)"
        )
    job = create(repo)
    repo.claim_next_queued()
    done = repo.complete_job(job.job_id, {}, run_id="attached")
    assert done.run_id == "attached"
    failed = create(repo)
    repo.claim_next_queued()
    with pytest.raises(JobPersistenceError):
        repo.complete_job(failed.job_id, {}, run_id="missing")
    assert repo.get_job(failed.job_id).status == "RUNNING"
    with repo.db_manager.connection() as conn:
        conn.execute("DELETE FROM runs WHERE run_id='attached'")
        assert (
            conn.execute(
                "SELECT run_id FROM jobs WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            is None
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=?", (job.job_id,)
            ).fetchone()[0]
            == 3
        )


def test_progress_only_atomic_and_monotonic_total(repo):
    job = repo.claim_next_queued() if create(repo) else None
    with pytest.raises(JobEventError):
        repo.append_event(job.job_id, "PROGRESS", "fake")
    repo.update_progress(job.job_id, 4, 10)
    repo.update_progress(job.job_id, 4, 12)
    for total in (None, 8):
        with pytest.raises(ValueError):
            repo.update_progress(job.job_id, 4, total)
    assert repo.list_events_after(job.job_id, 0).events[-1]["event_type"] == "PROGRESS"
    repo.complete_job(job.job_id, {})
    for event in ("PROGRESS", "INFO", "COMPLETED"):
        with pytest.raises(JobEventError):
            repo.append_event(job.job_id, event, "forged")


def test_payload_actor_mode_and_event_validation(repo):
    with pytest.raises(JobPayloadError):
        repo.create_job(
            "suite_run",
            {"workspace_ref": ".", "unknown": 1},
            "READ_ONLY",
            "session:0123456789abcdef",
        )
    with pytest.raises(JobPayloadError):
        repo.create_job(
            "suite_run",
            {"workspace_ref": True},
            "READ_ONLY",
            "session:0123456789abcdef",
        )
    with pytest.raises(JobPayloadError):
        repo.create_job(
            "suite_run",
            {"workspace_ref": "."},
            "ALLOW_MUTATION",
            "session:0123456789abcdef",
        )
    with pytest.raises(JobPayloadError):
        repo.create_job("suite_run", {"workspace_ref": "."}, "READ_ONLY", None)
    with pytest.raises(JobPayloadError):
        repo.create_job(
            "guided_preview",
            {"workspace_ref": ".", "spec_path": "spec.yaml", "fingerprint": "bad"},
            "READ_ONLY",
            "session:0123456789abcdef",
        )
    job = create(repo)
    for value in ([], "x", 2, False, float("nan")):
        with pytest.raises(JobEventError):
            repo.append_event(job.job_id, "INFO", "message", value)


def test_event_and_progress_insert_failures_roll_back(repo):
    with repo.db_manager.connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_queued BEFORE INSERT ON job_events WHEN NEW.event_type='QUEUED' BEGIN SELECT RAISE(ABORT, 'reject'); END"
        )
    with pytest.raises(JobPersistenceError):
        create(repo)
    assert repo.list_jobs() == []
    with repo.db_manager.connection() as conn:
        conn.execute("DROP TRIGGER reject_queued")
    job = create(repo)
    repo.claim_next_queued()
    with repo.db_manager.connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_progress BEFORE INSERT ON job_events WHEN NEW.event_type='PROGRESS' BEGIN SELECT RAISE(ABORT, 'reject'); END"
        )
    with pytest.raises(JobPersistenceError):
        repo.update_progress(job.job_id, 2, None)
    assert repo.get_job(job.job_id).progress_current == 0


def test_events_retention_boundary_and_interleaving(repo):
    first = create(repo)
    other = create(repo)
    repo.claim_next_queued()
    running = repo.claim_next_queued()
    initial = repo.list_events_after(first.job_id, 0).events[0]["event_id"]
    for i in range(510):
        repo.append_event(first.job_id, "INFO", f"event {i}")
    page = repo.list_events_after(first.job_id, 0, 500)
    assert len(page.events) == 500
    assert page.events[0]["event_id"] == initial
    assert page.history_incomplete
    boundary = repo.get_job(first.job_id).events_truncated_before_id
    assert not repo.list_events_after(first.job_id, boundary).history_incomplete
    assert not repo.list_events_after(other.job_id, 0).history_incomplete
    with repo.db_manager.connection() as conn:
        conn.execute(
            "DELETE FROM job_events WHERE job_id=? AND event_type='QUEUED'",
            (running.job_id,),
        )
    with pytest.raises(JobPersistenceError):
        repo.append_event(running.job_id, "INFO", "must fail")


def test_latest_event_id_is_job_scoped_and_handles_missing_jobs(repo):
    first = create(repo)
    second = create(repo)
    first_event = repo.append_event(first.job_id, "INFO", "first event")
    second_event = repo.append_event(second.job_id, "INFO", "second event")
    assert repo.latest_event_id(first.job_id) == first_event
    assert repo.latest_event_id(second.job_id) == second_event
    assert repo.latest_event_id("00000000-0000-0000-0000-000000000000") is None


def test_failure_and_recovery(repo):
    running = repo.claim_next_queued() if create(repo) else None
    assert repo.fail_job(running.job_id, "worker_error", "safe").status == "FAILED"
    cancel = create(repo)
    running = repo.claim_next_queued()
    repo.request_cancel(running.job_id)
    with pytest.raises(JobStateConflictError):
        repo.fail_job(running.job_id, "worker_error", "safe")
    assert (
        repo.fail_job(
            running.job_id, "worker_error", "safe", independent_failure=True
        ).status
        == "FAILED"
    )
    recovery = create(repo)
    repo.claim_next_queued()
    with repo.db_manager.connection() as conn:
        conn.execute(
            "UPDATE jobs SET status='CANCELING' WHERE job_id=?", (recovery.job_id,)
        )
    assert repo.recover_interrupted_jobs() == 1
    assert repo.recover_interrupted_jobs() == 0
    assert repo.get_job(recovery.job_id).error_code == "interrupted_by_restart"
    assert repo.get_job(cancel.job_id).status == "FAILED"
    untouched = create(repo)
    assert repo.get_job(untouched.job_id).status == "QUEUED"


def test_prune_terminal_jobs_is_explicit_and_cascades(repo):
    from datetime import UTC, datetime, timedelta

    job = create(repo, now=datetime.now(UTC) - timedelta(days=31))
    repo.request_cancel(job.job_id, now=datetime.now(UTC) - timedelta(days=31))
    assert repo.prune_terminal_jobs() == 1
    assert repo.get_job(job.job_id) is None
    assert repo.list_jobs() == []


def test_terminal_pruning_keeps_newest_200_and_active_jobs(repo):
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 1, 1, tzinfo=UTC)
    ids = []
    for i in range(201):
        job = create(repo, now=base + timedelta(seconds=i))
        repo.request_cancel(job.job_id, now=base + timedelta(seconds=i))
        ids.append(job.job_id)
    active = create(repo, now=base + timedelta(days=10))
    assert repo.prune_terminal_jobs(now=base + timedelta(days=10)) == 1
    assert repo.get_job(ids[0]) is None
    assert repo.get_job(ids[-1]) is not None
    assert repo.get_job(active.job_id).status == "QUEUED"


def test_recovery_event_failure_rolls_back_all_jobs(repo):
    first = create(repo)
    second = create(repo)
    repo.claim_next_queued()
    repo.claim_next_queued()
    with repo.db_manager.connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_failed BEFORE INSERT ON job_events WHEN NEW.event_type='FAILED' BEGIN SELECT RAISE(ABORT, 'reject'); END"
        )
    with pytest.raises(JobPersistenceError):
        repo.recover_interrupted_jobs()
    assert repo.get_job(first.job_id).status == "RUNNING"
    assert repo.get_job(second.job_id).status == "RUNNING"


def test_concurrent_cancel_and_failure_are_atomic(repo):
    job = create(repo)
    running = repo.claim_next_queued()
    barrier = Barrier(2)

    def cancel():
        barrier.wait()
        try:
            return repo.request_cancel(running.job_id).status
        except JobStateConflictError:
            return "CONFLICT"

    def fail():
        barrier.wait()
        try:
            return repo.fail_job(
                running.job_id, "failure", "safe", independent_failure=True
            ).status
        except JobStateConflictError:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(cancel), pool.submit(fail)]
        results = [future.result() for future in outcomes]
    assert repo.get_job(job.job_id).status in {"CANCELING", "FAILED"}
    assert results.count("FAILED") + results.count("CANCELING") >= 1


def _mutation_job(repo):
    manifest = {"suite.yaml": "0" * 64}
    return repo.create_job(
        "mutation_campaign",
        {
            "workspace_ref": "default",
            "suite_path": "suite.yaml",
            "max_candidates": 100,
            "timeout_seconds": 60,
            "input_manifest": manifest,
        },
        "READ_ONLY",
        "session:0123456789abcdef",
    )


def _mutation_report(fingerprint="f" * 64):
    return {
        "schema_version": "1.0",
        "catalogue_version": "1.0",
        "baseline_fingerprint": fingerprint,
        "target_identity": "target",
        "settings": {"max_candidates": 100, "timeout_seconds": 60},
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
        "targets": {"target": {"killed": 1, "survived": 0, "excluded": 0}},
        "mutants": [
            {
                "mutation_id": "m-1",
                "target": "target",
                "category": "status",
                "outcome": "KILLED",
                "reason_code": "assertion_failed",
                "diagnostic": "",
            }
        ],
    }


def test_atomic_mutation_report_completion_and_null_run_reference(repo):
    job = _mutation_job(repo)
    running = repo.claim_next_queued()
    report_id = "5e7006b1-1172-4b62-b149-92cdb77a9b3e"
    report = _mutation_report()
    completed = repo.complete_mutation_campaign(
        running.job_id,
        report_id,
        None,
        report,
        {
            "mutation_report_id": report_id,
            "run_id": None,
            "oracle_kill_score": 100.0,
            "complete": True,
            "candidate_count": 1,
            "killed_count": 1,
            "survived_count": 0,
            "excluded_count": 0,
            "reason_code": None,
        },
        target_navigation=[
            {
                "target_id": "target-a",
                "test_name": "case-a",
                "module": "api",
                "row_index": 0,
                "ordinal": 0,
                "source_ref": "suite.yaml",
                "source_fingerprint": "a" * 64,
            },
            {
                "target_id": "target-b",
                "test_name": "case-a",
                "module": "api",
                "row_index": 1,
                "ordinal": 2,
                "source_ref": "suite.yaml",
                "source_fingerprint": "a" * 64,
            },
        ],
    )
    assert completed.status == "COMPLETED"
    stored = repo.get_mutation_report(report_id)
    assert stored is not None
    assert stored.job_id == job.job_id and stored.run_id is None
    assert stored.report == report
    assert stored.target_navigation is not None
    assert [item["target_id"] for item in stored.target_navigation] == [
        "target-a",
        "target-b",
    ]
    assert [item["row_index"] for item in stored.target_navigation] == [0, 1]
    assert [
        event["event_type"] for event in repo.list_events_after(job.job_id, 0).events
    ] == [
        "QUEUED",
        "RUNNING",
        "COMPLETED",
    ]
    with pytest.raises(JobStateConflictError):
        repo.complete_mutation_campaign(
            job.job_id,
            report_id,
            None,
            report,
            {
                "mutation_report_id": report_id,
                "run_id": None,
                "oracle_kill_score": 100.0,
                "complete": True,
                "candidate_count": 1,
                "killed_count": 1,
                "survived_count": 0,
                "excluded_count": 0,
                "reason_code": None,
            },
        )


@pytest.mark.parametrize(
    "source_ref",
    [
        "../secret.yaml",
        "C:/secret.yaml",
        "\\\\server\\share.yaml",
        "/private/suite.yaml",
    ],
)
def test_mutation_navigation_rejects_unsafe_source_refs(repo, source_ref):
    _mutation_job(repo)
    running = repo.claim_next_queued()
    with pytest.raises(JobPayloadError):
        repo.complete_mutation_campaign(
            running.job_id,
            "5e7006b1-1172-4b62-b149-92cdb77a9b3e",
            None,
            _mutation_report(),
            {
                "mutation_report_id": "5e7006b1-1172-4b62-b149-92cdb77a9b3e",
                "run_id": None,
                "oracle_kill_score": 100.0,
                "complete": True,
                "candidate_count": 1,
                "killed_count": 1,
                "survived_count": 0,
                "excluded_count": 0,
                "reason_code": None,
            },
            target_navigation=[
                {
                    "target_id": "target",
                    "test_name": "case",
                    "module": "api",
                    "row_index": 0,
                    "ordinal": 0,
                    "source_ref": source_ref,
                    "source_fingerprint": "a" * 64,
                }
            ],
        )


def test_mutation_report_completion_rolls_back_on_terminal_event_failure(repo):
    job = _mutation_job(repo)
    running = repo.claim_next_queued()
    with repo.db_manager.connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_mutation_completed BEFORE INSERT ON job_events "
            "WHEN NEW.event_type='COMPLETED' BEGIN SELECT RAISE(ABORT,'reject'); END"
        )
    report_id = "afeb5671-f223-47af-87bd-fc2c07d55d2f"
    with pytest.raises(JobPersistenceError):
        repo.complete_mutation_campaign(
            running.job_id,
            report_id,
            None,
            _mutation_report(),
            {
                "mutation_report_id": report_id,
                "run_id": None,
                "oracle_kill_score": 100.0,
                "complete": True,
                "candidate_count": 1,
                "killed_count": 1,
                "survived_count": 0,
                "excluded_count": 0,
                "reason_code": None,
            },
        )
    assert repo.get_job(job.job_id).status == "RUNNING"
    assert repo.get_mutation_report(report_id) is None


def test_mutation_report_size_and_strict_json_are_rejected(repo):
    job = _mutation_job(repo)
    running = repo.claim_next_queued()
    report = _mutation_report()
    report["diagnostic"] = "é" * 140_000
    with pytest.raises(JobPayloadError):
        repo.complete_mutation_campaign(
            running.job_id,
            "cc5ec9bb-9725-48e9-918b-5abf6e20509f",
            None,
            report,
            {
                "mutation_report_id": "cc5ec9bb-9725-48e9-918b-5abf6e20509f",
                "run_id": None,
                "oracle_kill_score": 100.0,
                "complete": True,
                "candidate_count": 1,
                "killed_count": 1,
                "survived_count": 0,
                "excluded_count": 0,
                "reason_code": None,
            },
        )
    assert repo.get_job(job.job_id).status == "RUNNING"


def test_corrupt_persisted_mutation_report_fails_closed(repo):
    from apiscope.data.repositories import JobPersistenceError

    job = _mutation_job(repo)
    running = repo.claim_next_queued()
    report_id = "3a1a05dd-04a7-4358-917e-ffb60a5cf584"
    repo.complete_mutation_campaign(
        running.job_id,
        report_id,
        None,
        _mutation_report(),
        {
            "mutation_report_id": report_id,
            "run_id": None,
            "oracle_kill_score": 100.0,
            "complete": True,
            "candidate_count": 1,
            "killed_count": 1,
            "survived_count": 0,
            "excluded_count": 0,
            "reason_code": None,
        },
    )
    with repo.db_manager.connection() as conn:
        conn.execute(
            "UPDATE mutation_reports SET report_json=? WHERE report_id=?",
            ('{"oracle_kill_score":100,"diagnostic":"private raw data"}', report_id),
        )
    with pytest.raises(JobPersistenceError, match="Stored mutation report is invalid"):
        repo.get_mutation_report(report_id)
    assert repo.get_job(job.job_id).status == "COMPLETED"


def test_mutation_navigation_size_and_allowlist_corruption_isolated(repo):
    import json

    with repo.db_manager.connection() as conn:
        conn.execute(
            "INSERT INTO runs(run_id,started_at,finished_at,duration_ms,total_tests,passed_tests,failed_tests,error_tests,skipped_tests) VALUES('nav-run','a','a',0,0,0,0,0,0)"
        )

    report_ids = [
        "5e7006b1-1172-4b62-b149-92cdb77a9b41",
        "5e7006b1-1172-4b62-b149-92cdb77a9b42",
        "5e7006b1-1172-4b62-b149-92cdb77a9b43",
    ]
    nav = [
        {
            "target_id": "target",
            "test_name": "case",
            "module": "api",
            "row_index": 0,
            "ordinal": 0,
            "source_ref": "suite.yaml",
            "source_fingerprint": "a" * 64,
        }
    ]
    for report_id in report_ids:
        _mutation_job(repo)
        running = repo.claim_next_queued()
        repo.complete_mutation_campaign(
            running.job_id,
            report_id,
            "nav-run",
            _mutation_report(),
            {
                "mutation_report_id": report_id,
                "run_id": "nav-run",
                "oracle_kill_score": 100.0,
                "complete": True,
                "candidate_count": 1,
                "killed_count": 1,
                "survived_count": 0,
                "excluded_count": 0,
                "reason_code": None,
            },
            target_navigation=nav,
        )
    with repo.db_manager.connection() as conn:
        conn.execute(
            "UPDATE mutation_reports SET target_navigation_json=? WHERE report_id=?",
            (
                json.dumps([{**nav[0], "test_id": {"secret": "private"}}]),
                report_ids[0],
            ),
        )
        conn.execute(
            "UPDATE mutation_reports SET target_navigation_json=? WHERE report_id=?",
            (json.dumps(nav) + " " * (256 * 1024), report_ids[1]),
        )
    records, truncated = repo.list_mutation_reports_for_run("nav-run")
    assert truncated is False
    by_id = {
        record["report_id"] if isinstance(record, dict) else record.report_id: record
        for record in records
    }
    assert by_id[report_ids[0]]["integrity_status"] == "corrupt"
    assert by_id[report_ids[1]]["integrity_status"] == "corrupt"
    assert by_id[report_ids[2]].target_navigation == nav


def test_mutation_cancellation_wins_atomic_report_completion(repo):
    job = _mutation_job(repo)
    running = repo.claim_next_queued()
    repo.request_cancel(job.job_id)
    report_id = "8ab89f1b-1adb-481c-a6af-80351e17c66f"
    with pytest.raises(JobStateConflictError):
        repo.complete_mutation_campaign(
            running.job_id,
            report_id,
            None,
            _mutation_report(),
            {
                "mutation_report_id": report_id,
                "run_id": None,
                "oracle_kill_score": 100.0,
                "complete": True,
                "candidate_count": 1,
                "killed_count": 1,
                "survived_count": 0,
                "excluded_count": 0,
                "reason_code": None,
            },
        )
    assert repo.get_job(job.job_id).status == "CANCELING"
    assert repo.get_mutation_report(report_id) is None


def test_terminal_job_pruning_cascades_mutation_report(repo):
    job = _mutation_job(repo)
    running = repo.claim_next_queued()
    report_id = "1b6ef120-a476-468f-82ca-ff08f42d5c99"
    repo.complete_mutation_campaign(
        running.job_id,
        report_id,
        None,
        _mutation_report(),
        {
            "mutation_report_id": report_id,
            "run_id": None,
            "oracle_kill_score": 100.0,
            "complete": True,
            "candidate_count": 1,
            "killed_count": 1,
            "survived_count": 0,
            "excluded_count": 0,
            "reason_code": None,
        },
    )
    with repo.db_manager.connection() as conn:
        conn.execute(
            "UPDATE jobs SET finished_at='2000-01-01T00:00:00.000000Z' WHERE job_id=?",
            (job.job_id,),
        )
    assert repo.prune_terminal_jobs() == 1
    assert repo.get_job(job.job_id) is None
    assert repo.get_mutation_report(report_id) is None


def _create_pre_3c_database(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            """CREATE TABLE runs(
                run_id TEXT PRIMARY KEY, environment_name TEXT, started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL, duration_ms REAL NOT NULL,
                total_tests INTEGER NOT NULL, passed_tests INTEGER NOT NULL,
                failed_tests INTEGER NOT NULL, error_tests INTEGER NOT NULL,
                skipped_tests INTEGER NOT NULL, has_warnings INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.execute(
            """CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                job_type TEXT NOT NULL CHECK(job_type IN ('suite_run','guided_preview')),
                status TEXT NOT NULL CHECK(status IN ('QUEUED','RUNNING','CANCELING','COMPLETED','FAILED','CANCELED')),
                payload_json TEXT NOT NULL,
                safety_mode TEXT NOT NULL CHECK(safety_mode IN ('READ_ONLY','PERMIT_MUTATIONS','PERMIT_ALL')),
                actor_session_id TEXT NOT NULL,
                progress_current INTEGER NOT NULL DEFAULT 0 CHECK(progress_current >= 0),
                progress_total INTEGER CHECK(progress_total IS NULL OR progress_total >= 0),
                progress_message TEXT NOT NULL DEFAULT '', run_id TEXT,
                result_json TEXT, error_code TEXT, error_message TEXT,
                cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
                events_truncated_before_id INTEGER NOT NULL DEFAULT 0 CHECK(events_truncated_before_id >= 0),
                created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, updated_at TEXT NOT NULL,
                CHECK(progress_total IS NULL OR progress_current <= progress_total),
                CHECK((status IN ('COMPLETED','FAILED','CANCELED') AND finished_at IS NOT NULL) OR
                          (status IN ('QUEUED','RUNNING','CANCELING') AND finished_at IS NULL)),
                FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE SET NULL
            )"""
        )
        conn.execute(
            "CREATE INDEX idx_jobs_created ON jobs(created_at DESC,job_id DESC)"
        )
        conn.execute("CREATE INDEX idx_jobs_status_type ON jobs(status,job_type)")
        conn.execute("CREATE INDEX idx_jobs_claim ON jobs(status,created_at,job_id)")
        conn.execute(
            """CREATE TABLE job_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            )"""
        )
        conn.execute(
            "INSERT INTO runs(run_id,started_at,finished_at,duration_ms,total_tests,passed_tests,failed_tests,error_tests,skipped_tests) VALUES('legacy-run','a','a',0,0,0,0,0,0)"
        )
        conn.execute(
            """INSERT INTO jobs(
                job_id,job_type,status,payload_json,safety_mode,actor_session_id,
                run_id,created_at,updated_at
            ) VALUES('legacy-job','suite_run','QUEUED','{}','READ_ONLY',
                     'session:0123456789abcdef','legacy-run','a','a')"""
        )
        conn.execute(
            "INSERT INTO job_events(event_id,job_id,event_type,status,message,data_json,created_at) VALUES(101,'legacy-job','QUEUED','QUEUED','queued','{}','a')"
        )
        conn.execute("UPDATE sqlite_sequence SET seq=900 WHERE name='job_events'")
        conn.commit()
    finally:
        conn.close()


def test_pre_3c_job_schema_migration_preserves_events_runs_and_sequence(tmp_path):
    path = tmp_path / "pre-3c.db"
    _create_pre_3c_database(path)
    manager = DatabaseManager(path)
    repository = JobRepository(manager)
    try:
        assert repository.get_job("legacy-job").run_id == "legacy-run"
        page = repository.list_events_after("legacy-job", 0)
        assert [event["event_id"] for event in page.events] == [101]
        with manager.connection() as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            table_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
            ).fetchone()[0]
            assert "mutation_campaign" in table_sql
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        repository.append_event("legacy-job", "INFO", "continued")
        events = repository.list_events_after("legacy-job", 0).events
        assert events[-1]["event_id"] == 901
        assert check_database_readiness(str(path))
        JobRepository(manager)
        assert repository.get_job("legacy-job").run_id == "legacy-run"
    finally:
        manager.close()


def test_pre_3c_migration_failure_rolls_back_and_restores_foreign_keys(
    tmp_path, monkeypatch
):
    import apiscope.data.repositories as repository_module

    path = tmp_path / "pre-3c-rollback.db"
    _create_pre_3c_database(path)

    def fail_schema(_conn):
        raise sqlite3.OperationalError("injected migration failure")

    monkeypatch.setattr(
        repository_module, "_create_mutation_report_schema", fail_schema
    )
    manager = DatabaseManager(path)
    with pytest.raises(sqlite3.OperationalError):
        JobRepository(manager)
    try:
        with manager.connection() as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            table_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
            ).fetchone()[0]
            assert "mutation_campaign" not in table_sql
            assert (
                conn.execute(
                    "SELECT run_id FROM jobs WHERE job_id='legacy-job'"
                ).fetchone()[0]
                == "legacy-run"
            )
            assert (
                conn.execute(
                    "SELECT event_id FROM job_events WHERE job_id='legacy-job'"
                ).fetchone()[0]
                == 101
            )
    finally:
        manager.close()


def test_b22_f02_public_lease_expiry_cancel_race_and_result_requirements(repo):
    from datetime import UTC, datetime, timedelta

    from apiscope.core.results import RunResult

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    sample_run = RunResult(
        run_id="public-run-1",
        environment_name="public",
        started_at=t0,
        finished_at=t0 + timedelta(seconds=1),
        duration_ms=100.0,
        total_tests=1,
        passed_tests=1,
        failed_tests=0,
        error_tests=0,
        skipped_tests=0,
        results=[],
    )

    expired_job = repo.enqueue_runner_job(
        "suite_run",
        {"suite_path": "suite.yaml"},
        "READ_ONLY",
        "user:0123456789abcdef",
        snapshot_sha256="c" * 64,
        inputs_snapshot_json='{"suite_content":"{}"}',
        execution_target_origin="https://api.example.test:443",
        environment_snapshot_json=None,
        execution_mode="public",
        now=t0,
    )
    claimed_expired = repo.claim_next_public_job(lease_ttl_s=10, now=t0)
    assert claimed_expired is not None
    after_expiry = t0 + timedelta(seconds=20)
    with pytest.raises(JobStateConflictError, match="attempt_conflict"):
        repo.heartbeat_public_job(
            expired_job.job_id, claimed_expired.attempt_id, now=after_expiry
        )
    with pytest.raises(JobStateConflictError, match="attempt_conflict"):
        repo.progress_public_job(
            expired_job.job_id,
            claimed_expired.attempt_id,
            current=1,
            total=1,
            stage="executing",
            message="late",
            now=after_expiry,
        )
    with pytest.raises(JobStateConflictError, match="attempt_conflict"):
        repo.complete_public_job(
            expired_job.job_id,
            attempt_id=claimed_expired.attempt_id,
            snapshot_sha256="c" * 64,
            terminal_status="COMPLETED",
            error_code=None,
            error_message=None,
            outcome_uncertain=False,
            result_summary={"execution_mode": "public"},
            run_result=sample_run,
            now=after_expiry,
        )
    reaped = repo.reconcile_public_leases(now=after_expiry)
    assert reaped == [expired_job.job_id]
    final_expired = repo.get_job(expired_job.job_id)
    assert final_expired.status == "FAILED"
    assert final_expired.error_code == "public_lease_expired_outcome_unknown"
    assert final_expired.outcome_uncertain is True

    canceled_job = repo.enqueue_runner_job(
        "suite_run",
        {"suite_path": "suite.yaml"},
        "READ_ONLY",
        "user:0123456789abcdef",
        snapshot_sha256="d" * 64,
        inputs_snapshot_json='{"suite_content":"{}"}',
        execution_target_origin="https://api.example.test:443",
        environment_snapshot_json=None,
        execution_mode="public",
        now=t0,
    )
    claimed_cancel = repo.claim_next_public_job(lease_ttl_s=60, now=t0)
    assert claimed_cancel is not None
    repo.cancel_project_job(canceled_job.job_id, now=t0 + timedelta(seconds=2))
    with pytest.raises(JobStateConflictError, match="attempt_conflict"):
        repo.complete_public_job(
            canceled_job.job_id,
            attempt_id=claimed_cancel.attempt_id,
            snapshot_sha256="d" * 64,
            terminal_status="COMPLETED",
            error_code=None,
            error_message=None,
            outcome_uncertain=False,
            result_summary={"execution_mode": "public"},
            run_result=sample_run,
            now=t0 + timedelta(seconds=3),
        )
    final_canceled = repo.complete_public_job(
        canceled_job.job_id,
        attempt_id=claimed_cancel.attempt_id,
        snapshot_sha256="d" * 64,
        terminal_status="CANCELED",
        error_code="job_canceled",
        error_message="canceled",
        outcome_uncertain=False,
        result_summary={"execution_mode": "public"},
        now=t0 + timedelta(seconds=3),
    )
    assert final_canceled.status == "CANCELED"

    completed_job = repo.enqueue_runner_job(
        "suite_run",
        {"suite_path": "suite.yaml"},
        "READ_ONLY",
        "user:0123456789abcdef",
        snapshot_sha256="e" * 64,
        inputs_snapshot_json='{"suite_content":"{}"}',
        execution_target_origin="https://api.example.test:443",
        environment_snapshot_json=None,
        execution_mode="public",
        now=t0,
    )
    claimed_ok = repo.claim_next_public_job(lease_ttl_s=60, now=t0)
    assert claimed_ok is not None
    with pytest.raises(JobPayloadError, match="run evidence"):
        repo.complete_public_job(
            completed_job.job_id,
            attempt_id=claimed_ok.attempt_id,
            snapshot_sha256="e" * 64,
            terminal_status="COMPLETED",
            error_code=None,
            error_message=None,
            outcome_uncertain=False,
            result_summary={"execution_mode": "public"},
            run_result=None,
            now=t0 + timedelta(seconds=5),
        )
    persisted = repo.complete_public_job(
        completed_job.job_id,
        attempt_id=claimed_ok.attempt_id,
        snapshot_sha256="e" * 64,
        terminal_status="COMPLETED",
        error_code=None,
        error_message=None,
        outcome_uncertain=False,
        result_summary={"execution_mode": "public", "run_id": "public-run-1"},
        run_result=sample_run,
        now=t0 + timedelta(seconds=5),
    )
    assert persisted.status == "COMPLETED"
    assert persisted.run_id == "public-run-1"
