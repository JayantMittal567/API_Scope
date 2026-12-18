import pytest
from fastapi.testclient import TestClient

from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobPersistenceError, JobRepository
from apiscope.jobs.manager import JobManager, JobManagerState
from apiscope.web import DashboardConfig, create_web_app


def app_config(tmp_path):
    return DashboardConfig(
        db_path=tmp_path / "history.db",
        base_dir=tmp_path,
        output_dir=tmp_path / "output",
    )


def test_lifespan_starts_manager_and_recovers_before_serving(tmp_path, monkeypatch):
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "correct-horse-battery-staple")
    cfg = app_config(tmp_path)
    db = DatabaseManager(cfg.db_path)
    repo = JobRepository(db)
    queued = repo.create_job(
        "suite_run",
        {"workspace_ref": "default", "suite_path": "suite.yaml"},
        "READ_ONLY",
        "session:0123456789abcdef",
    )
    repo.claim_next_queued()
    with TestClient(create_web_app(config=cfg)) as client:
        manager = client.app.state.job_manager
        assert manager is not None
        assert repo.get_job(queued.job_id).status == "FAILED"
    assert client.app.state.job_manager is None
    db.close()


def test_database_initialization_failure_is_degraded(tmp_path, monkeypatch):
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "correct-horse-battery-staple")
    blocked = tmp_path / "blocked"
    blocked.write_text("file", encoding="utf-8")
    cfg = DashboardConfig(db_path=blocked / "history.db", base_dir=tmp_path)
    with TestClient(create_web_app(config=cfg)) as client:
        assert client.app.state.job_manager is None


def test_recovery_failure_prevents_worker_start(tmp_path, monkeypatch):
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "correct-horse-battery-staple")

    def fail_recovery(_self, now=None):
        _ = now
        raise JobPersistenceError("recovery failed")

    monkeypatch.setattr(JobRepository, "recover_interrupted_jobs", fail_recovery)
    with TestClient(create_web_app(config=app_config(tmp_path))) as client:
        assert client.app.state.job_manager is None


def test_pruning_failure_does_not_prevent_worker_start(tmp_path, monkeypatch):
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "correct-horse-battery-staple")

    def fail_pruning(_self, now=None):
        _ = now
        raise JobPersistenceError("pruning failed")

    monkeypatch.setattr(JobRepository, "prune_terminal_jobs", fail_pruning)
    with TestClient(create_web_app(config=app_config(tmp_path))) as client:
        manager = client.app.state.job_manager
        assert manager is not None
        assert manager.state.value == "RUNNING"


def test_lifespan_exception_still_stops_manager_and_releases_path(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("APISCOPE_AUTH_PASSWORD", "correct-horse-battery-staple")
    cfg = app_config(tmp_path)
    app = create_web_app(config=cfg)
    manager = None
    with (
        pytest.raises(RuntimeError, match="injected lifespan failure"),
        TestClient(app) as client,
    ):
        manager = client.app.state.job_manager
        assert manager is not None
        raise RuntimeError("injected lifespan failure")
    assert manager is not None
    assert manager.state == JobManagerState.STOPPED
    replacement = JobManager(cfg, None)
    replacement.start()
    replacement.stop()
