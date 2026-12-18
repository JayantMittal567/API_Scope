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
