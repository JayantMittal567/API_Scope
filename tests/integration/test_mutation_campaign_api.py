from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx

from apiscope.core.executor import RequestExecutor
from apiscope.core.run_service import RunService
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobPersistenceError, JobRepository
from apiscope.web import DashboardConfig, create_web_app
from tests.conftest import AuthenticatedTestClient


def _suite(path: Path) -> None:
    path.write_text(
        "name: mutating oracle\nmodule: sample\ntests:\n"
        "  - name: health\n    module: sample\n    request:\n"
        "      method: GET\n      url: https://api.example.com/health\n"
        "    assertions:\n      - type: status\n        equals: 200\n",
        encoding="utf-8",
    )


def test_mutation_submission_strict_values_and_private_snapshot(tmp_path, monkeypatch):
    from apiscope.jobs.manager import JobManager, JobManagerState

    _suite(tmp_path / "suite.yaml")
    monkeypatch.setattr(
        JobManager,
        "start",
        lambda manager: setattr(manager, "_state", JobManagerState.RUNNING),
    )
    config = DashboardConfig(
        db_path=tmp_path / "jobs.db", base_dir=tmp_path, output_dir=tmp_path / "out"
    )
    with AuthenticatedTestClient(create_web_app(config)) as client:
        invalid = [
            {"suite_path": "suite.yaml", "max_candidates": True},
            {"suite_path": "suite.yaml", "max_candidates": 1.0},
            {"suite_path": "suite.yaml", "timeout_seconds": "1"},
            {"suite_path": "suite.yaml", "timeout_seconds": 60.1},
            {"suite_path": "suite.yaml", "unexpected": True},
        ]
        responses = [
            client.post("/api/jobs/mutation-campaign", json=item) for item in invalid
        ]
        non_finite = client.post(
            "/api/jobs/mutation-campaign",
            content='{"suite_path":"suite.yaml","timeout_seconds":NaN}',
            headers={"content-type": "application/json"},
        )
        valid = client.post(
            "/api/jobs/mutation-campaign",
            json={
                "suite_path": "suite.yaml",
                "max_candidates": 0,
                "timeout_seconds": 1,
            },
        )
        report_404 = client.get(
            "/api/mutation-reports/12345678-1234-5678-1234-567812345678"
        )
    assert all(response.status_code == 422 for response in responses)
    assert non_finite.status_code == 422
    assert valid.status_code == 202
    record = valid.json()
    assert record["job_type"] == "mutation_campaign"
    assert "payload" not in record
    assert report_404.status_code == 404


def test_mutation_submission_auth_csrf_and_production_fencing(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from apiscope.jobs.manager import JobManager, JobManagerState

    _suite(tmp_path / "suite.yaml")
    monkeypatch.setattr(
        JobManager,
        "start",
        lambda manager: setattr(manager, "_state", JobManagerState.RUNNING),
    )
    app = create_web_app(
        DashboardConfig(
            db_path=tmp_path / "auth.db",
            base_dir=tmp_path,
            output_dir=tmp_path / "out",
            environment_name="test",
            allow_mutation=True,
        )
    )
    with TestClient(app) as anonymous:
        unauthorized = anonymous.post(
            "/api/jobs/mutation-campaign", json={"suite_path": "suite.yaml"}
        )
    with AuthenticatedTestClient(app) as client:
        assert client.get("/api/jobs").status_code == 200
        missing_csrf = super(AuthenticatedTestClient, client).request(
            "POST",
            "/api/jobs/mutation-campaign",
            json={"suite_path": "suite.yaml"},
        )
        production = client.post(
            "/api/jobs/mutation-campaign",
            json={
                "suite_path": "suite.yaml",
                "environment_name": "production",
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert unauthorized.status_code == 401
    assert missing_csrf.status_code == 403
    assert production.status_code == 403


def test_empty_mutation_selection_fails_before_dispatch_or_run_save(
    tmp_path, monkeypatch
):
    from apiscope.core.run_service import RunService
    from apiscope.definitions.collection import TestCollection

    _suite(tmp_path / "suite.yaml")
    requests = []
    failed = threading.Event()
    original_fail = JobRepository.fail_job

    def fail_and_signal(repository, *args, **kwargs):
        result = original_fail(repository, *args, **kwargs)
        failed.set()
        return result

    monkeypatch.setattr(JobRepository, "fail_job", fail_and_signal)
    monkeypatch.setattr(
        TestCollection,
        "load_all_tests",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("snapshot reload")
        ),
    )

    def factory(sleep_func):
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"ok": True})

        return RunService(
            executor=RequestExecutor(
                transport=httpx.MockTransport(handler), sleep_func=sleep_func
            )
        )

    config = DashboardConfig(
        db_path=tmp_path / "empty-selection.db",
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
    )
    app = create_web_app(config, run_service_factory=factory)
    with AuthenticatedTestClient(app) as client:
        submitted = client.post(
            "/api/jobs/mutation-campaign",
            json={"suite_path": "suite.yaml", "module": "missing-module"},
        )
        assert submitted.status_code == 202
        assert failed.wait(5), "empty selection did not fail"
        job = client.get(f"/api/jobs/{submitted.json()['job_id']}").json()
    assert job["status"] == "FAILED"
    assert job["error_code"] == "empty_test_selection"
    assert job["run_id"] is None
    assert not requests


def test_authenticated_mutation_campaign_runs_live_once_then_offline_and_persists(
    tmp_path, monkeypatch
):

    _suite(tmp_path / "suite.yaml")
    calls = []
    committed = threading.Event()
    finalization_attempts = []
    original_complete = JobRepository.complete_mutation_campaign

    def complete_and_signal(repository, *args, **kwargs):
        finalization_attempts.append(True)
        if len(finalization_attempts) == 1:
            try:
                raise sqlite3.OperationalError("database is locked")
            except sqlite3.OperationalError as exc:
                raise JobPersistenceError("transient report lock") from exc
        result = original_complete(repository, *args, **kwargs)
        committed.set()
        return result

    monkeypatch.setattr(
        JobRepository, "complete_mutation_campaign", complete_and_signal
    )

    def factory(sleep_func):
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"ok": True})

        return RunService(
            executor=RequestExecutor(
                transport=httpx.MockTransport(handler), sleep_func=sleep_func
            )
        )

    config = DashboardConfig(
        db_path=tmp_path / "jobs.db", base_dir=tmp_path, output_dir=tmp_path / "out"
    )
    app = create_web_app(config, run_service_factory=factory)
    with AuthenticatedTestClient(app) as client:
        submitted = client.post(
            "/api/jobs/mutation-campaign",
            json={
                "suite_path": "suite.yaml",
                "max_candidates": 2,
                "timeout_seconds": 10,
            },
        )
        assert submitted.status_code == 202, submitted.text
        assert committed.wait(5), "worker did not persist a mutation report"
        job = client.get(f"/api/jobs/{submitted.json()['job_id']}").json()
        summary = job["result_summary"]
        report = client.get(f"/api/mutation-reports/{summary['mutation_report_id']}")
        db = DatabaseManager(config.db_path)
        try:
            with db.connection() as conn:
                conn.execute("DELETE FROM runs WHERE run_id=?", (job["run_id"],))
        finally:
            db.close()
        detached_job = client.get(f"/api/jobs/{submitted.json()['job_id']}").json()
        detached_report = client.get(
            f"/api/mutation-reports/{summary['mutation_report_id']}"
        ).json()
    assert job["status"] == "COMPLETED"
    assert len(calls) == 1
    assert len(finalization_attempts) == 2
    assert report.status_code == 200
    result = report.json()
    assert result["oracle_kill_score"] == 100.0
    assert result["complete"] is False
    assert len(result["target_navigation"]) == 1
    assert result["target_navigation"][0]["target_id"] in result["targets"]
    assert result["target_navigation"][0]["source_ref"] == "suite.yaml"
    assert "source_fingerprint" not in result["target_navigation"][0]
    assert job["run_id"] == summary["run_id"]
    assert detached_job["run_id"] is None
    assert "run_id" not in detached_job["result_summary"]
    assert detached_report["run_id"] is None


def test_campaign_deadline_before_baseline_qualification_fails_without_dispatch(
    tmp_path, monkeypatch
):
    import apiscope.jobs.manager as manager_module

    _suite(tmp_path / "suite.yaml")
    failed = threading.Event()
    requests = []
    original_fail = JobRepository.fail_job

    def fail_and_signal(repository, *args, **kwargs):
        result = original_fail(repository, *args, **kwargs)
        failed.set()
        return result

    monkeypatch.setattr(JobRepository, "fail_job", fail_and_signal)
    clock_values = iter((0.0, 2.0))
    monkeypatch.setattr(
        manager_module,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock_values, 2.0)),
    )

    def factory(sleep_func):
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"ok": True})

        service = RunService(
            executor=RequestExecutor(
                transport=httpx.MockTransport(handler), sleep_func=sleep_func
            )
        )
        return service

    config = DashboardConfig(
        db_path=tmp_path / "deadline.db",
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
    )
    app = create_web_app(config, run_service_factory=factory)
    with AuthenticatedTestClient(app) as client:
        submitted = client.post(
            "/api/jobs/mutation-campaign",
            json={"suite_path": "suite.yaml", "timeout_seconds": 1},
        )
        assert submitted.status_code == 202, submitted.text
        observed = failed.wait(5)
        persisted = app.state.job_manager.repository.get_job(submitted.json()["job_id"])
        assert observed, f"worker remained {persisted.status}; {persisted.error_code}"
        job = client.get(f"/api/jobs/{submitted.json()['job_id']}").json()
        payload = json.loads(
            app.state.job_manager.repository.get_job(job["job_id"]).payload_json
        )
    assert job["status"] == "FAILED"
    assert job["error_code"] == "baseline_timed_out"
    assert payload["timeout_seconds"] == 1
    assert requests == []
    assert job["result_summary"] is None


def test_qualified_timed_out_campaign_completes_with_partial_report(
    tmp_path, monkeypatch
):
    import apiscope.jobs.manager as manager_module
    from apiscope.trust.mutation_proxy import MutationReport

    _suite(tmp_path / "suite.yaml")
    requests = []
    committed = threading.Event()
    qualification_started = threading.Event()
    release_qualification = threading.Event()
    original_complete = JobRepository.complete_mutation_campaign

    def complete_and_signal(repository, *args, **kwargs):
        result = original_complete(repository, *args, **kwargs)
        committed.set()
        return result

    monkeypatch.setattr(
        JobRepository, "complete_mutation_campaign", complete_and_signal
    )

    def timed_out_campaign(*_args, **kwargs):
        qualification_started.set()
        assert release_qualification.wait(5)
        kwargs["on_qualified"]()
        return MutationReport(
            "1.0",
            "1.0",
            "f" * 64,
            "target",
            False,
            0,
            0,
            False,
            0,
            0,
            {},
            None,
            (),
            {"max_candidates": 100, "timeout_seconds": 10},
            "campaign_timed_out",
        )

    monkeypatch.setattr(manager_module, "run_mutation_campaign", timed_out_campaign)

    def factory(sleep_func):
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"ok": True})

        return RunService(
            executor=RequestExecutor(
                transport=httpx.MockTransport(handler), sleep_func=sleep_func
            )
        )

    config = DashboardConfig(
        db_path=tmp_path / "partial.db",
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
    )
    app = create_web_app(config, run_service_factory=factory)
    with AuthenticatedTestClient(app) as client:
        submitted = client.post(
            "/api/jobs/mutation-campaign",
            json={"suite_path": "suite.yaml", "timeout_seconds": 10},
        )
        assert submitted.status_code == 202
        assert qualification_started.wait(5), "worker did not enter qualification"
        progress_job = client.get(f"/api/jobs/{submitted.json()['job_id']}").json()
        assert progress_job["progress_message"] == "Qualifying baseline"
        assert progress_job["progress_current"] == 0
        assert progress_job["progress_total"] is None
        release_qualification.set()
        assert committed.wait(5), "worker did not persist the qualified partial report"
        job = client.get(f"/api/jobs/{submitted.json()['job_id']}").json()
        summary = job["result_summary"]
        report = client.get(
            f"/api/mutation-reports/{summary['mutation_report_id']}"
        ).json()
    assert job["status"] == "COMPLETED"
    assert summary["oracle_kill_score"] is None
    assert summary["complete"] is False
    assert report["campaign_reason"] == "campaign_timed_out"
    assert len(requests) == 1
