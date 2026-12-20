import json
import shutil
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from apiscope.core.cancellation import JobCanceledError
from apiscope.core.exceptions import ExecutionSafetyError, PathTraversalError
from apiscope.core.executor import RequestExecutor
from apiscope.core.results import RunResult
from apiscope.core.run_service import RunService
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    JobPersistenceError,
    JobRepository,
    JobStateConflictError,
)
from apiscope.jobs.manager import JobManager, JobManagerState, _truncate_utf8
from apiscope.jobs.mutation_inputs import load_mutation_inputs


def make_manager(tmp_path, manager_type=JobManager, **kwargs):
    db_path = tmp_path / "jobs.db"
    base = tmp_path / "workspace"
    output = tmp_path / "output"
    base.mkdir(exist_ok=True)
    output.mkdir(exist_ok=True)
    cfg = SimpleNamespace(
        db_path=db_path,
        base_dir=base,
        output_dir=output,
        allow_mutation=False,
        is_isolated_env=False,
        environment_name="test",
    )
    manager = manager_type(cfg, None, **kwargs)
    return manager, JobRepository(DatabaseManager(db_path))


def enqueue(repo, label="suite.yaml"):
    return repo.create_job(
        "suite_run",
        {"workspace_ref": "default", "suite_path": label},
        "READ_ONLY",
        "session:0123456789abcdef",
    )


def test_manager_starts_once_and_releases_database_guard(tmp_path):
    manager, _ = make_manager(tmp_path)
    manager.start()
    assert manager.state == JobManagerState.RUNNING
    with pytest.raises(RuntimeError):
        manager.start()
    other, _ = make_manager(tmp_path)
    with pytest.raises(RuntimeError):
        other.start()
    manager.stop()
    assert manager.state == JobManagerState.STOPPED
    other.start()
    other.stop()


def test_mutation_input_overflow_is_rejected_before_parse(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "suite.yaml").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    with pytest.raises(Exception, match="size limit"):
        load_mutation_inputs(workspace, "suite.yaml", None, None)


def test_mutation_progress_accepts_unknown_total(tmp_path):
    manager, repo = make_manager(tmp_path)
    job = enqueue(repo)
    running = repo.claim_next_queued()
    callback = manager._progress_callback(job.job_id, threading.Event())
    callback(0, None, "Running baseline suite")
    latest = repo.get_job(job.job_id)
    assert running.status == "RUNNING"
    assert latest.progress_current == 0 and latest.progress_total is None
    assert latest.progress_message == "Running baseline suite"


def test_direct_worker_whitespace_tag_selection_fails_without_baseline_or_report(
    tmp_path, monkeypatch
):
    manager, repo = make_manager(tmp_path)
    suite_path = manager.cfg.base_dir / "suite.yaml"
    suite_path.write_text(
        "name: selection\nmodule: sample\ntests:\n"
        "  - name: health\n    module: sample\n    tags: [smoke]\n"
        "    request:\n      method: GET\n      url: https://api.example.com/health\n"
        "    assertions:\n      - type: status\n        equals: 200\n",
        encoding="utf-8",
    )
    inputs = load_mutation_inputs(manager.cfg.base_dir, "suite.yaml", None, None)
    payload = {
        "workspace_ref": "default",
        "suite_path": "suite.yaml",
        "tags": ["   "],
        "max_candidates": 10,
        "timeout_seconds": 10,
        "input_manifest": inputs.manifest,
    }
    accepted_payload = {**payload, "tags": []}
    job = repo.create_job(
        "mutation_campaign",
        accepted_payload,
        "READ_ONLY",
        "session:0123456789abcdef",
    )
    running = repo.claim_next_queued()
    manager._state = JobManagerState.RUNNING
    service_calls = []
    run_saves = []
    monkeypatch.setattr(
        manager, "_make_service", lambda *_args: service_calls.append(True)
    )
    monkeypatch.setattr(
        manager,
        "run_repository_factory",
        lambda *_args: run_saves.append(True),
    )
    signal = threading.Event()
    manager._execute_mutation(
        running,
        payload,
        manager.cfg.base_dir,
        lambda *_args: None,
        lambda: False,
        signal,
    )
    latest = repo.get_job(job.job_id)
    assert latest.status == "FAILED"
    assert latest.error_code == "empty_test_selection"
    assert latest.run_id is None
    assert not service_calls and not run_saves
    with repo.db_manager.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM mutation_reports").fetchone()[0] == 0


def test_worker_fifo_single_thread_and_wakeup(tmp_path):
    started = threading.Event()
    both_seen = threading.Event()
    release = threading.Event()
    seen = []

    class RecordingManager(JobManager):
        def _execute_job(self, job, _signal):
            seen.append(job.job_id)
            if len(seen) == 2:
                both_seen.set()
            if len(seen) == 1:
                started.set()
                release.wait(2)

    manager, repo = make_manager(tmp_path, RecordingManager, poll_interval=5)
    first = enqueue(repo)
    second = enqueue(repo)
    manager.start()
    manager.notify_new_job()
    assert started.wait(2)
    release.set()
    manager.wake_event.set()
    assert both_seen.wait(2)
    assert seen == [first.job_id, second.job_id]
    manager.stop()


def test_mutation_cancel_during_baseline_reaches_canceled_terminal_state(tmp_path):
    manager, repo = make_manager(tmp_path)
    manager._state = JobManagerState.RUNNING
    suite_path = manager.cfg.base_dir / "suite.yaml"
    suite_path.write_text(
        "name: cancellation suite\nmodule: sample\ntests:\n"
        "  - name: health\n    module: sample\n    request:\n"
        "      method: GET\n      url: https://api.example.com/health\n"
        "    assertions:\n      - type: status\n        equals: 200\n",
        encoding="utf-8",
    )
    inputs = load_mutation_inputs(manager.cfg.base_dir, "suite.yaml", None, None)
    job = repo.create_job(
        "mutation_campaign",
        {
            "workspace_ref": "default",
            "suite_path": "suite.yaml",
            "environment_name": "test",
            "allow_mutation": False,
            "confirm_isolated_env": False,
            "max_candidates": 10,
            "timeout_seconds": 10,
            "input_manifest": inputs.manifest,
        },
        "READ_ONLY",
        "session:0123456789abcdef",
    )
    running = repo.claim_next_queued()
    entered = threading.Event()
    release = threading.Event()

    class BlockingService:
        def run_collection(self, **_kwargs):
            entered.set()
            assert release.wait(2)
            raise JobCanceledError("baseline interrupted")

        def close(self):
            return None

    manager.run_service_factory = lambda _sleep: BlockingService()
    signal = threading.Event()
    errors = []

    def execute():
        try:
            manager._execute_job(running, signal)
        except Exception as exc:
            errors.append(exc)
            manager._handle_job_exception(job.job_id, signal, exc)

    thread = threading.Thread(target=execute)
    thread.start()
    assert entered.wait(2)
    repo.request_cancel(job.job_id)
    signal.set()
    release.set()
    thread.join(2)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], JobCanceledError)
    assert repo.get_job(job.job_id).status == "CANCELED"
    assert repo.get_mutation_report("00000000-0000-0000-0000-000000000000") is None


def test_mutation_cancel_during_offline_campaign_persists_no_report(
    tmp_path, monkeypatch
):
    import apiscope.jobs.manager as manager_module

    manager, repo = make_manager(tmp_path, poll_interval=0.05)
    suite_path = manager.cfg.base_dir / "suite.yaml"
    suite_path.write_text(
        "name: offline cancellation\nmodule: sample\ntests:\n"
        "  - name: health\n    module: sample\n    request:\n"
        "      method: GET\n      url: https://api.example.com/health\n"
        "    assertions:\n      - type: status\n        equals: 200\n",
        encoding="utf-8",
    )
    inputs = load_mutation_inputs(manager.cfg.base_dir, "suite.yaml", None, None)
    job = repo.create_job(
        "mutation_campaign",
        {
            "workspace_ref": "default",
            "suite_path": "suite.yaml",
            "environment_name": "test",
            "allow_mutation": False,
            "confirm_isolated_env": False,
            "max_candidates": 10,
            "timeout_seconds": 10,
            "input_manifest": inputs.manifest,
        },
        "READ_ONLY",
        "session:0123456789abcdef",
    )
    requests = []
    campaign_entered = threading.Event()
    release_campaign = threading.Event()
    canceled = threading.Event()
    original_mark = JobRepository.mark_canceled

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    manager.run_service_factory = lambda sleep: RunService(
        executor=RequestExecutor(
            transport=httpx.MockTransport(handler), sleep_func=sleep
        )
    )

    def blocked_campaign(*_args, **kwargs):
        campaign_entered.set()
        assert release_campaign.wait(3)
        assert kwargs["should_abort"]()
        raise JobCanceledError("offline campaign canceled")

    def mark_and_signal(repository, *args, **kwargs):
        result = original_mark(repository, *args, **kwargs)
        canceled.set()
        return result

    monkeypatch.setattr(manager_module, "run_mutation_campaign", blocked_campaign)
    monkeypatch.setattr(JobRepository, "mark_canceled", mark_and_signal)
    manager.start()
    try:
        manager.notify_new_job()
        assert campaign_entered.wait(5)
        manager.cancel_job(job.job_id)
        release_campaign.set()
        assert canceled.wait(5)
        assert repo.get_job(job.job_id).status == "CANCELED"
        assert len(requests) == 1
        with repo.db_manager.connection() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM mutation_reports WHERE job_id=?",
                    (job.job_id,),
                ).fetchone()[0]
                == 0
            )
    finally:
        release_campaign.set()
        manager.stop()


def test_lingering_worker_retains_path_guard_until_exit(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class LingeringManager(JobManager):
        def _execute_job(self, _job, _signal):
            entered.set()
            release.wait(3)

    manager, repo = make_manager(tmp_path, LingeringManager)
    enqueue(repo)
    manager.start()
    manager.notify_new_job()
    assert entered.wait(2)
    manager.stop(timeout=0.01)
    assert manager.state == JobManagerState.STOPPED_LINGERING
    other, _ = make_manager(tmp_path)
    with pytest.raises(RuntimeError):
        other.start()
    release.set()
    manager.worker_thread.join(2)
    assert manager.state == JobManagerState.STOPPED
    other.start()
    other.stop()


def test_shutdown_does_not_claim_queued_jobs(tmp_path):
    manager, repo = make_manager(tmp_path)
    queued = enqueue(repo)
    manager.stop()
    assert repo.get_job(queued.job_id).status == "QUEUED"


def test_fallback_polling_discovers_new_sqlite_job(tmp_path):
    executed = threading.Event()

    class PollingManager(JobManager):
        def _execute_job(self, _job, _signal):
            executed.set()

    manager, repo = make_manager(tmp_path, PollingManager, poll_interval=0.05)
    manager.start()
    enqueue(repo)
    assert executed.wait(2)
    manager.stop()


def test_memory_database_does_not_start_worker(tmp_path):
    cfg = SimpleNamespace(
        db_path=":memory:",
        base_dir=tmp_path,
        output_dir=tmp_path,
        allow_mutation=False,
        is_isolated_env=False,
        environment_name="test",
    )
    manager = JobManager(cfg, None)
    with pytest.raises(RuntimeError):
        manager.start()
    assert manager.worker_thread is None


def test_suite_job_persists_run_and_compact_summary(tmp_path):
    entered = threading.Event()
    closed = threading.Event()
    worker_ids = []

    class FakeRunService:
        def run_collection(self, **kwargs):
            worker_ids.append(threading.get_ident())
            kwargs["on_progress"](1, 1, "case done")
            now = datetime.now(UTC)
            return RunResult(
                run_id="run-job-test",
                environment_name="test",
                started_at=now,
                finished_at=now,
                duration_ms=2.0,
                total_tests=1,
                passed_tests=1,
                failed_tests=0,
                error_tests=0,
                skipped_tests=0,
                results=[],
            )

        def close(self):
            worker_ids.append(threading.get_ident())
            closed.set()

    class ObservedManager(JobManager):
        def _finalize(self, *args, **kwargs):
            super()._finalize(*args, **kwargs)
            if args and args[0] == "complete":
                entered.set()

    manager, repo = make_manager(
        tmp_path,
        ObservedManager,
        run_service_factory=lambda _sleep: FakeRunService(),
        poll_interval=0.05,
    )
    workspace = tmp_path / "workspace"
    shutil.copy(
        Path.cwd() / "examples" / "m4_chaining_suite.yaml", workspace / "suite.yaml"
    )
    job = repo.create_job(
        "suite_run",
        {"workspace_ref": "default", "suite_path": "suite.yaml"},
        "READ_ONLY",
        "session:0123456789abcdef",
    )
    manager.start()
    manager.notify_new_job()
    assert entered.wait(3)
    assert closed.wait(2)
    completed = repo.get_job(job.job_id)
    assert completed.status == "COMPLETED"
    assert completed.run_id == "run-job-test"
    summary = json.loads(completed.result_json)
    assert set(summary) == {
        "run_id",
        "environment_name",
        "total_tests",
        "passed_tests",
        "failed_tests",
        "error_tests",
        "skipped_tests",
        "blocked_tests",
        "has_warnings",
        "all_passed",
        "duration_ms",
    }
    assert len(set(worker_ids)) == 1
    manager.stop()


def test_unicode_run_persistence_failure_is_bounded_and_not_reexecuted(tmp_path):
    failed = threading.Event()
    executions = []
    long_error = "測試é🙂" * 2000

    class FakeRunService:
        def run_collection(self, **_kwargs):
            executions.append(threading.get_ident())
            now = datetime.now(UTC)
            return RunResult(
                run_id="run-no-save",
                environment_name="test",
                started_at=now,
                finished_at=now,
                duration_ms=1,
                total_tests=1,
                passed_tests=0,
                failed_tests=1,
                error_tests=0,
                skipped_tests=0,
                results=[],
            )

        def close(self):
            pass

    class FailingRunRepository:
        def __init__(self, _db):
            pass

        def save_run(self, *_args, **_kwargs):
            raise OSError(long_error)

    class ObservedManager(JobManager):
        def _finalize(self, *args, **kwargs):
            super()._finalize(*args, **kwargs)
            if args and args[0] == "fail":
                failed.set()

    manager, repo = make_manager(
        tmp_path,
        ObservedManager,
        run_service_factory=lambda _sleep: FakeRunService(),
        run_repository_factory=FailingRunRepository,
        poll_interval=0.05,
    )
    shutil.copy(
        Path.cwd() / "examples" / "m4_chaining_suite.yaml",
        tmp_path / "workspace" / "suite.yaml",
    )
    job = enqueue(repo)
    manager.start()
    manager.notify_new_job()
    assert failed.wait(3)
    record = repo.get_job(job.job_id)
    assert record.status == "FAILED"
    assert record.error_code == "run_persistence_failed"
    assert len(record.error_message.encode("utf-8")) <= 2048
    assert len(executions) == 1
    manager.stop()


def test_guided_job_forces_preview_and_isolates_artifacts(tmp_path):
    finished = threading.Event()
    observed = {}

    class FakeGuidedService:
        def run_guided_workflow(self, options, **kwargs):
            observed["options"] = options
            observed["kwargs"] = kwargs
            Path(options.output_dir, "workflow_manifest.json").write_text("{}")
            manifest = SimpleNamespace(
                workflow_id="wf-test",
                overall_status="COMPLETED",
                stage_records={},
                next_actions=["review"],
                warnings=[],
                errors=[],
            )
            return SimpleNamespace(manifest=manifest)

    class ObservedManager(JobManager):
        def _finalize(self, *args, **kwargs):
            super()._finalize(*args, **kwargs)
            if args and args[0] == "complete":
                finished.set()

    manager, repo = make_manager(
        tmp_path,
        ObservedManager,
        guided_service_factory=FakeGuidedService,
        poll_interval=0.05,
    )
    (tmp_path / "workspace" / "openapi.yaml").write_text("openapi: 3.0.0")
    (tmp_path / "workspace" / "repo").mkdir()
    job = repo.create_job(
        "guided_preview",
        {
            "workspace_ref": "default",
            "spec_path": "openapi.yaml",
            "repo_path": "repo",
        },
        "READ_ONLY",
        "session:0123456789abcdef",
    )
    manager.start()
    manager.notify_new_job()
    assert finished.wait(3)
    manager.stop()
    options = observed["options"]
    assert options.execute is False
    assert options.preview_only is True
    assert options.enable_ai is False
    assert options.confirm_isolated_env is False
    assert Path(options.output_dir).parent.name == "jobs"
    assert Path(options.output_dir).name == job.job_id
    summary = json.loads(repo.get_job(job.job_id).result_json)
    assert summary["artifact_dir"] == f"jobs/{job.job_id}"
    assert summary["manifest_file"] == f"jobs/{job.job_id}/workflow_manifest.json"


def test_cancel_signals_active_job_and_finalizes_operator_cancellation(tmp_path):
    registered = threading.Event()
    finalized = threading.Event()

    class CancelManager(JobManager):
        def _execute_job(self, _job, signal):
            registered.set()
            assert signal.wait(2)
            raise JobCanceledError("operator canceled")

        def _finalize(self, *args, **kwargs):
            super()._finalize(*args, **kwargs)
            finalized.set()

    manager, repo = make_manager(tmp_path, CancelManager)
    job = enqueue(repo)
    manager.start()
    manager.notify_new_job()
    assert registered.wait(2)
    assert manager.cancel_job(job.job_id).status == "CANCELING"
    assert finalized.wait(2)
    assert repo.get_job(job.job_id).status == "CANCELED"
    manager.stop()


def test_claimed_job_transient_read_retries_then_executes_once(tmp_path):
    executed = []

    class ReadRepository:
        def __init__(self, underlying):
            self.underlying = underlying
            self.reads = 0

        def __getattr__(self, name):
            return getattr(self.underlying, name)

        def get_job(self, job_id):
            self.reads += 1
            if self.reads == 1:
                error = JobPersistenceError("temporary database lock")
                error.__cause__ = sqlite3.OperationalError("database is locked")
                raise error
            return self.underlying.get_job(job_id)

    class ExecutionSpy(JobManager):
        def _execute_job(self, job, _signal):
            executed.append(job.job_id)

    manager, repo = make_manager(tmp_path, ExecutionSpy, poll_interval=0.05)
    read_repo = ReadRepository(repo)
    manager.repository = read_repo
    job = enqueue(repo)
    manager.start()
    manager.notify_new_job()
    deadline = time.monotonic() + 2
    while not executed and time.monotonic() < deadline:
        time.sleep(0.01)
    manager.stop()
    assert read_repo.reads == 2
    assert executed == [job.job_id]


def test_claimed_job_exhausted_reads_stay_running_and_stop_claiming(tmp_path):
    class ReadRepository:
        def __init__(self, underlying):
            self.underlying = underlying
            self.reads = 0
            self.claims = 0

        def __getattr__(self, name):
            return getattr(self.underlying, name)

        def claim_next_queued(self):
            self.claims += 1
            return self.underlying.claim_next_queued()

        def get_job(self, _job_id):
            self.reads += 1
            error = JobPersistenceError("database remains locked")
            error.__cause__ = sqlite3.OperationalError("database is locked")
            raise error

    executed = []

    class ExecutionSpy(JobManager):
        def _execute_job(self, job, _signal):
            executed.append(job.job_id)

    manager, repo = make_manager(tmp_path, ExecutionSpy, poll_interval=0.05)
    read_repo = ReadRepository(repo)
    manager.repository = read_repo
    job = enqueue(repo)
    manager.start()
    manager.notify_new_job()
    manager.worker_thread.join(2)
    assert not manager.worker_thread.is_alive()
    assert read_repo.reads == 3
    assert read_repo.claims == 1
    assert executed == []
    assert not manager.active_jobs
    assert repo.get_job(job.job_id).status == "RUNNING"


def test_progress_conflict_retries_transient_read_and_observes_cancellation(
    tmp_path,
):
    manager, repo = make_manager(tmp_path)
    job = enqueue(repo)
    repo.claim_next_queued()
    repo.request_cancel(job.job_id)

    class ConflictRepository:
        def __init__(self, underlying):
            self.underlying = underlying
            self.reads = 0

        def update_progress(self, *_args):
            raise JobStateConflictError("progress requires RUNNING state")

        def get_job(self, job_id):
            self.reads += 1
            if self.reads == 1:
                error = JobPersistenceError("temporary database lock")
                error.__cause__ = sqlite3.OperationalError("database is locked")
                raise error
            return self.underlying.get_job(job_id)

    conflict_repo = ConflictRepository(repo)
    manager.repository = conflict_repo
    signal = threading.Event()
    callback = manager._progress_callback(job.job_id, signal)
    with pytest.raises(JobCanceledError):
        callback(1, 1, "case")
    assert conflict_repo.reads == 2
    assert signal.is_set()
    assert repo.get_job(job.job_id).status == "CANCELING"


def test_shutdown_interrupts_post_claim_read_retry_wait(tmp_path, monkeypatch):
    wait_entered = threading.Event()
    executed = []

    class ReadRepository:
        def __init__(self, underlying):
            self.underlying = underlying

        def __getattr__(self, name):
            return getattr(self.underlying, name)

        def get_job(self, _job_id):
            error = JobPersistenceError("temporary database lock")
            error.__cause__ = sqlite3.OperationalError("database is locked")
            raise error

    class ExecutionSpy(JobManager):
        def _execute_job(self, job, _signal):
            executed.append(job.job_id)

    manager, repo = make_manager(tmp_path, ExecutionSpy, poll_interval=0.05)
    manager.repository = ReadRepository(repo)
    job = enqueue(repo)
    original_wait = manager._interruptible_wait

    def observed_wait(delay, should_abort=None):
        wait_entered.set()
        return original_wait(delay, should_abort)

    monkeypatch.setattr(manager, "_interruptible_wait", observed_wait)
    manager.start()
    manager.notify_new_job()
    assert wait_entered.wait(2)
    started = time.monotonic()
    manager.stop(timeout=1)
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert not executed
    assert not manager.active_jobs
    assert repo.get_job(job.job_id).status == "RUNNING"


@pytest.mark.parametrize(
    "ref",
    [
        "C:foo",
        " C:foo",
        "C:\\foo",
        "\\\\server\\share\\x",
        "//server/share/x",
        "/etc/passwd",
        "\\foo",
        "../x",
        "   ",
    ],
)
def test_job_paths_reject_cross_platform_unsafe_forms(tmp_path, ref):
    manager, _ = make_manager(tmp_path)
    with pytest.raises(PathTraversalError):
        manager._safe_path(tmp_path / "workspace", ref)


def test_job_path_kind_and_symlink_containment(tmp_path):
    manager, _ = make_manager(tmp_path)
    root = tmp_path / "workspace"
    target = root / "input.yaml"
    target.write_text("data", encoding="utf-8")
    directory = root / "repo"
    directory.mkdir()
    assert manager._safe_path(root, "repo", expected_kind="dir") == directory.resolve()
    with pytest.raises(PathTraversalError):
        manager._safe_path(root, "repo", expected_kind="file")
    with pytest.raises(PathTraversalError):
        manager._safe_path(root, "input.yaml", expected_kind="dir")
    with pytest.raises(PathTraversalError):
        manager._safe_path(root, "missing.yaml")
    outside = tmp_path / "outside.yaml"
    outside.write_text("private", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    try:
        (root / "link.yaml").symlink_to(outside)
        (root / "repo-link").symlink_to(outside_dir, target_is_directory=True)
        with pytest.raises(PathTraversalError):
            manager._safe_path(root, "link.yaml")
        with pytest.raises(PathTraversalError):
            manager._safe_path(root, "repo-link", expected_kind="dir")
    except OSError:
        pytest.skip("Symlink creation is unavailable")


def test_environment_resolution_uses_server_and_request_production_floor(tmp_path):
    manager, repo = make_manager(tmp_path)
    manager.cfg.allow_mutation = True
    manager.cfg.is_isolated_env = True
    job = repo.create_job(
        "guided_preview",
        {
            "workspace_ref": "default",
            "spec_path": "spec.yaml",
            "confirm_isolated_env": True,
        },
        "PERMIT_MUTATIONS",
        "session:0123456789abcdef",
    )
    policy = manager._authorize(job, manager._environment("staging"), True, True)
    assert policy.allow_mutations is True
    assert manager._environment("staging").name == "staging"
    loaded_production = SimpleNamespace(
        name="staging", variables={}, secrets=set(), is_production=True
    )
    with pytest.raises(ExecutionSafetyError):
        manager._authorize(
            job, manager._environment("staging", loaded_production), True, True
        )
    with pytest.raises(ExecutionSafetyError):
        manager._authorize(job, manager._environment("staging"), True, False)
    manager.cfg.allow_mutation = False
    with pytest.raises(ExecutionSafetyError):
        manager._authorize(job, manager._environment("staging"), True, True)
    manager.cfg.allow_mutation = True
    with pytest.raises(ExecutionSafetyError):
        manager._authorize(job, manager._environment("prod"), True, True)
    manager.cfg.environment_name = "production"
    with pytest.raises(ExecutionSafetyError):
        manager._authorize(job, manager._environment("test"), True, True)
    manager.cfg.environment_name = "test"
    with pytest.raises(ExecutionSafetyError):
        manager._authorize(
            repo.create_job(
                "guided_preview",
                {"workspace_ref": "default", "spec_path": "spec.yaml"},
                "PERMIT_ALL",
                "session:0123456789abcdef",
            ),
            manager._environment("staging"),
            True,
            True,
        )


def test_progress_persistence_modes_and_utf8_limits(tmp_path, monkeypatch):
    manager, repo = make_manager(tmp_path)
    jobs = [enqueue(repo) for _ in range(3)]
    for _job in jobs:
        repo.claim_next_queued()
    persisted = []

    class CaptureRepository:
        def update_progress(self, job_id, current, total, message):
            persisted.append((job_id, current, total, message))

        def get_job(self, job_id):
            return repo.get_job(job_id)

    manager.repository = CaptureRepository()
    signal = threading.Event()
    fast = manager._progress_callback(jobs[0].job_id, signal)
    for current in range(1, 6):
        fast(current, 5, "测试-é-🙂")
    assert len([row for row in persisted if row[0] == jobs[0].job_id]) == 5
    for current in range(1, 51):
        fast(current, 50, "case")
    assert len([row for row in persisted if row[0] == jobs[0].job_id]) == 55
    long_message = "測試é🙂" * 300
    fast(5, 5, long_message)
    stored = persisted[-1][3]
    assert len(stored.encode("utf-8")) <= 512
    assert stored.encode("utf-8").decode("utf-8") == stored

    every = manager._progress_callback(
        jobs[1].job_id, signal, persist_every_update=True
    )
    for current in range(1, 12):
        every(current, 11, f"stage {current}")
    assert len([row for row in persisted if row[0] == jobs[1].job_id]) == 11

    clock = [100.0]
    monkeypatch.setattr("apiscope.jobs.manager.time.monotonic", lambda: clock[0])
    large = manager._progress_callback(jobs[2].job_id, signal)
    for current in range(1, 151):
        large(current, 150, "case")
        clock[0] += 0.01
    large_updates = [row[1] for row in persisted if row[0] == jobs[2].job_id]
    assert large_updates[0] == 1
    assert large_updates[-1] == 150
    assert len(large_updates) < 150
    assert _truncate_utf8("🙂" * 1000, 512).encode("utf-8").decode("utf-8")
    assert len(_truncate_utf8("🙂" * 1000, 512).encode("utf-8")) <= 512


def test_nontransient_progress_persistence_error_propagates_for_suite_and_guided(
    tmp_path,
):
    manager, _repo = make_manager(tmp_path)
    shutil.copy(
        Path.cwd() / "examples" / "m4_chaining_suite.yaml",
        Path(manager.cfg.base_dir) / "suite.yaml",
    )
    suite_error = JobPersistenceError("permanent progress failure")
    guided_error = JobPersistenceError("permanent progress failure")

    class BrokenRunService:
        def run_collection(self, **kwargs):
            kwargs["on_progress"](1, 1, "case")

        def close(self):
            pass

    manager.run_service_factory = lambda _sleep: BrokenRunService()
    manager.repository = SimpleNamespace(
        update_progress=lambda *_args: (_ for _ in ()).throw(suite_error)
    )
    signal = threading.Event()
    progress = manager._progress_callback("suite-id", signal)
    with pytest.raises(JobPersistenceError) as suite_caught:
        manager._execute_suite(
            SimpleNamespace(job_id="suite-id", safety_mode="READ_ONLY"),
            {"suite_path": "suite.yaml"},
            Path(manager.cfg.base_dir),
            progress,
            lambda: False,
            signal,
        )
    assert suite_caught.value is suite_error

    class BrokenGuidedService:
        def run_guided_workflow(self, _options, **kwargs):
            kwargs["on_progress"](1, 11, "stage")

    manager.guided_service_factory = BrokenGuidedService
    manager.repository = SimpleNamespace(
        update_progress=lambda *_args: (_ for _ in ()).throw(guided_error)
    )
    (Path(manager.cfg.base_dir) / "spec.yaml").write_text(
        "openapi: 3.0.0", encoding="utf-8"
    )
    progress = manager._progress_callback(
        "guided-id", signal, persist_every_update=True
    )
    with pytest.raises(JobPersistenceError) as guided_caught:
        manager._execute_guided(
            SimpleNamespace(job_id="guided-id", safety_mode="READ_ONLY"),
            {"spec_path": "spec.yaml", "confirm_isolated_env": False},
            Path(manager.cfg.base_dir),
            progress,
            lambda: False,
            signal,
        )
    assert guided_caught.value is guided_error


def test_progress_cancellation_conflict_is_cooperative(tmp_path):
    manager, repo = make_manager(tmp_path)
    manager.repository = repo
    job = enqueue(repo)
    repo.claim_next_queued()
    entered = threading.Event()
    proceed = threading.Event()

    class PausedRepository:
        def __getattr__(self, name):
            return getattr(repo, name)

        def update_progress(self, *args):
            entered.set()
            assert proceed.wait(2)
            return repo.update_progress(*args)

        def get_job(self, job_id):
            return repo.get_job(job_id)

    manager.repository = PausedRepository()
    signal = threading.Event()
    callback = manager._progress_callback(job.job_id, signal)
    errors = []

    def update():
        try:
            callback(1, 1, "case")
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=update)
    thread.start()
    assert entered.wait(2)
    repo.request_cancel(job.job_id)
    proceed.set()
    thread.join(2)
    assert len(errors) == 1
    assert isinstance(errors[0], JobCanceledError)
    assert signal.is_set()
    assert repo.get_job(job.job_id).status == "CANCELING"
    manager._state = JobManagerState.RUNNING
    manager._handle_job_exception(job.job_id, signal, errors[0])
    assert repo.get_job(job.job_id).status == "CANCELED"


def test_shutdown_returns_while_claim_is_blocked_and_never_executes_claim(tmp_path):
    claim_entered = threading.Event()
    release_claim = threading.Event()
    executed = threading.Event()

    class BlockingRepository:
        def __init__(self, underlying):
            self.underlying = underlying

        def __getattr__(self, name):
            return getattr(self.underlying, name)

        def claim_next_queued(self):
            claim_entered.set()
            assert release_claim.wait(2)
            return self.underlying.claim_next_queued()

    class ExecutionSpy(JobManager):
        def _execute_job(self, _job, _signal):
            executed.set()

    manager, repo = make_manager(tmp_path, ExecutionSpy, poll_interval=5)
    manager.repository = BlockingRepository(repo)
    job = enqueue(repo)
    manager.start()
    assert claim_entered.wait(2)
    manager.stop(timeout=0.1)
    assert manager.stop_event.is_set()
    assert manager.wake_event.is_set()
    assert manager.state == JobManagerState.STOPPED_LINGERING
    release_claim.set()
    manager.worker_thread.join(2)
    assert not executed.is_set()
    assert repo.get_job(job.job_id).status == "RUNNING"


def test_terminal_operation_does_not_hold_lifecycle_lock_during_database_write(
    tmp_path,
):
    write_entered = threading.Event()
    release_write = threading.Event()

    class BlockingRepository:
        def __init__(self, underlying):
            self.underlying = underlying

        def __getattr__(self, name):
            return getattr(self.underlying, name)

        def complete_job(self, *args, **kwargs):
            write_entered.set()
            assert release_write.wait(2)
            return self.underlying.complete_job(*args, **kwargs)

    class CompleteManager(JobManager):
        def _execute_job(self, job, signal):
            self._finalize("complete", job.job_id, {}, None, signal)

    manager, repo = make_manager(tmp_path, CompleteManager)
    job = enqueue(repo)
    manager.repository = BlockingRepository(repo)
    manager.start()
    manager.notify_new_job()
    assert write_entered.wait(2)
    manager.stop(timeout=0.1)
    assert manager.stop_event.is_set()
    assert manager.state == JobManagerState.STOPPED_LINGERING
    release_write.set()
    manager.worker_thread.join(2)
    assert repo.get_job(job.job_id).status == "COMPLETED"


def test_empty_selection_failure_race_finalizes_cancel_once(tmp_path):
    manager, repo = make_manager(tmp_path)
    job = enqueue(repo)
    repo.claim_next_queued()
    repo.request_cancel(job.job_id)
    manager._state = JobManagerState.RUNNING
    signal = threading.Event()
    manager._finalize("fail", job.job_id, "empty_test_selection", "No tests", signal)
    assert signal.is_set()
    assert repo.get_job(job.job_id).status == "CANCELED"


def test_independent_failure_during_cancel_remains_failed(tmp_path):
    manager, repo = make_manager(tmp_path)
    job = enqueue(repo)
    repo.claim_next_queued()
    repo.request_cancel(job.job_id)
    manager._state = JobManagerState.RUNNING
    manager._finalize(
        "fail",
        job.job_id,
        "unexpected",
        "Independent error",
        threading.Event(),
        independent=True,
    )
    assert repo.get_job(job.job_id).status == "FAILED"


def test_transient_database_error_classifier_distinguishes_permanent_errors(tmp_path):
    manager, _repo = make_manager(tmp_path)
    transient = JobPersistenceError("database busy")
    transient.__cause__ = sqlite3.OperationalError("database is locked")
    permanent = JobPersistenceError("schema is invalid")
    permanent.__cause__ = sqlite3.OperationalError("no such table: jobs")
    assert manager._is_transient(transient)
    assert not manager._is_transient(permanent)


def test_cancellation_interrupts_terminal_retry_backoff_and_finalizes_once(
    tmp_path, monkeypatch
):
    manager, repo = make_manager(tmp_path)
    manager.repository = repo
    job = enqueue(repo)
    repo.claim_next_queued()
    manager._state = JobManagerState.RUNNING
    signal = threading.Event()
    canceled = []
    original_mark_canceled = repo.mark_canceled
    original_complete = repo.complete_job
    attempts = []

    def fail_first_completion(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            error = JobPersistenceError("database busy")
            error.__cause__ = sqlite3.OperationalError("database is locked")
            raise error
        return original_complete(*args, **kwargs)

    def mark_canceled(job_id):
        canceled.append(job_id)
        return original_mark_canceled(job_id)

    repo.mark_canceled = mark_canceled
    repo.complete_job = fail_first_completion

    def cancel_during_wait(_delay, should_abort=None):
        _ = should_abort
        signal.set()
        repo.request_cancel(job.job_id)
        raise JobCanceledError("cancellation during retry backoff")

    monkeypatch.setattr(manager, "_interruptible_wait", cancel_during_wait)
    manager._finalize("complete", job.job_id, {}, None, signal)
    assert canceled == [job.job_id]
    assert repo.get_job(job.job_id).status == "CANCELED"


def test_suite_job_checks_redirect_at_dispatch(tmp_path):
    calls = []
    finalized = threading.Event()

    class ObservedManager(JobManager):
        def _finalize(self, *args, **kwargs):
            super()._finalize(*args, **kwargs)
            finalized.set()

    def redirect(request):
        calls.append(request.url.path)
        return httpx.Response(302, headers={"Location": "/reset"})

    with RequestExecutor(transport=httpx.MockTransport(redirect)) as executor:
        manager, repo = make_manager(
            tmp_path,
            ObservedManager,
            run_service_factory=lambda _sleep: RunService(executor=executor),
        )
        (tmp_path / "workspace" / "suite.yaml").write_text(
            "name: suite\nmodule: core\ntests:\n- name: read\n  module: core\n  request: {method: GET, url: 'https://api.example.com/items'}\n  assertions: [{type: status, equals: 200}]\n",
            encoding="utf8",
        )
        job = enqueue(repo)
        manager.start()
        try:
            manager.notify_new_job()
            assert finalized.wait(5)
            assert json.loads(repo.get_job(job.job_id).result_json)["error_tests"] == 1
            assert calls == ["/items"]
        finally:
            manager.stop()
