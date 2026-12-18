"""Authenticated job API and SSE integration coverage."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

import apiscope.web.jobs as web_jobs
from apiscope.data.repositories import JobPersistenceError, JobRepository
from apiscope.jobs.manager import JobManager, JobManagerState
from apiscope.web import DashboardConfig, create_web_app
from apiscope.web.jobs import _StreamCleanup, _StreamLimiter
from apiscope.web.templates import create_jinja_environment
from tests.conftest import AuthenticatedTestClient


def _config(tmp_path: Path, **overrides) -> DashboardConfig:
    return DashboardConfig(
        db_path=tmp_path / "jobs.db",
        base_dir=tmp_path,
        output_dir=tmp_path / "output",
        **overrides,
    )


def _idle_manager(monkeypatch) -> None:
    """Keep submitted jobs deterministic while exercising the real repository."""

    def start(manager: JobManager) -> None:
        manager._state = JobManagerState.RUNNING

    monkeypatch.setattr(JobManager, "start", start)


def _suite(tmp_path: Path) -> Path:
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "name: background suite\nmodule: users\ntests:\n"
        "  - name: health check\n"
        "    module: users\n"
        "    request:\n"
        "      method: GET\n"
        "      url: https://api.example.invalid/health\n"
        "    assertions:\n"
        "      - type: status\n"
        "        equals: 200\n",
        encoding="utf-8",
    )
    return suite


def test_job_routes_require_authentication_and_post_csrf(tmp_path: Path) -> None:
    app = create_web_app(_config(tmp_path))
    with TestClient(app) as client:
        job_id = "12345678-1234-5678-1234-567812345678"
        responses = [
            client.get("/api/jobs"),
            client.get(f"/api/jobs/{job_id}"),
            client.get(f"/api/jobs/{job_id}/events"),
            client.get(f"/api/jobs/{job_id}/events/stream"),
        ]
    assert [response.status_code for response in responses] == [401, 401, 401, 401]


def test_job_mutation_rejects_missing_csrf_token(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        assert client.get("/api/jobs").status_code == 200
        response = super(AuthenticatedTestClient, client).request(
            "POST", "/api/jobs/suite-run", json={"suite_path": "suite.yaml"}
        )
    assert response.status_code == 403


def test_submission_returns_503_when_worker_did_not_start(tmp_path: Path, monkeypatch):
    _suite(tmp_path)

    def fail_start(_manager):
        raise RuntimeError("worker unavailable")

    monkeypatch.setattr(JobManager, "start", fail_start)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        response = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
    assert response.status_code == 503


def test_guided_and_cancel_routes_reject_missing_csrf(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: test, version: '1'}\n", encoding="utf-8"
    )
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        assert client.get("/api/jobs").status_code == 200
        guided = super(AuthenticatedTestClient, client).request(
            "POST", "/api/jobs/guided-preview", json={"spec_path": "api.yaml"}
        )
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        canceled = super(AuthenticatedTestClient, client).request(
            "POST", f"/api/jobs/{queued.json()['job_id']}/cancel"
        )
    assert guided.status_code == canceled.status_code == 403


def test_suite_job_strict_input_safe_projection_and_cancel(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        extra = client.post(
            "/api/jobs/suite-run",
            json={"suite_path": "suite.yaml", "unexpected": "value"},
        )
        wrong_type = client.post(
            "/api/jobs/suite-run",
            json={"suite_path": "suite.yaml", "allow_mutation": "false"},
        )
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        assert extra.status_code == 422
        assert wrong_type.status_code == 422
        assert queued.status_code == 202
        record = queued.json()
        job_id = record["job_id"]
        assert record["status"] == "QUEUED"
        assert "payload" not in record
        assert "actor_session_id" not in record

        listed = client.get("/api/jobs")
        detail = client.get(f"/api/jobs/{job_id}")
        canceled = client.post(f"/api/jobs/{job_id}/cancel")
        events = client.get(f"/api/jobs/{job_id}/events")

    assert listed.status_code == detail.status_code == events.status_code == 200
    assert [job["job_id"] for job in listed.json()["active"]] == [job_id]
    assert "suite_path" not in detail.json()
    assert canceled.status_code == 200
    assert canceled.json()["status"] == "CANCELED"
    assert events.json()["events"][0]["event_type"] == "QUEUED"


def test_guided_preview_submission_and_operator_wide_listing(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    spec = tmp_path / "api.yaml"
    spec.write_text(
        "openapi: 3.0.0\ninfo: {title: test, version: '1'}\n", encoding="utf-8"
    )
    app = create_web_app(_config(tmp_path))
    with AuthenticatedTestClient(app) as first:
        submitted = first.post(
            "/api/jobs/guided-preview", json={"spec_path": "api.yaml"}
        )
    assert submitted.status_code == 202
    job_id = submitted.json()["job_id"]
    with AuthenticatedTestClient(app) as second:
        listed = second.get("/api/jobs")
        detail = second.get(f"/api/jobs/{job_id}")
    assert listed.status_code == detail.status_code == 200
    assert [job["job_id"] for job in listed.json()["active"]] == [job_id]
    assert detail.json()["job_type"] == "guided_preview"


def test_guided_production_floor_rejects_before_persistence(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: test, version: '1'}\n", encoding="utf-8"
    )
    original_create = JobRepository.create_job
    created = []
    notified = []

    def track_create(repository, *args, **kwargs):
        created.append(args[0])
        return original_create(repository, *args, **kwargs)

    def track_notify(_manager):
        notified.append(True)

    monkeypatch.setattr(JobRepository, "create_job", track_create)
    monkeypatch.setattr(JobManager, "notify_new_job", track_notify)
    cases = [
        ("production", "test"),
        ("prod", "test"),
        ("test", "production"),
    ]
    for server_environment, request_environment in cases:
        config = _config(
            tmp_path,
            environment_name=server_environment,
            allow_mutation=True,
        )
        with AuthenticatedTestClient(create_web_app(config)) as client:
            response = client.post(
                "/api/jobs/guided-preview",
                json={
                    "spec_path": "api.yaml",
                    "environment_name": request_environment,
                    "allow_mutation": True,
                    "confirm_isolated_env": True,
                },
            )
        assert response.status_code == 403
    assert created == []
    assert notified == []


def test_guided_whitespace_environment_rejected_and_nonproduction_mutation_allowed(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: test, version: '1'}\n", encoding="utf-8"
    )
    config = _config(tmp_path, environment_name="test", allow_mutation=True)
    with AuthenticatedTestClient(create_web_app(config)) as client:
        blank = client.post(
            "/api/jobs/guided-preview",
            json={"spec_path": "api.yaml", "environment_name": "   "},
        )
        unconfirmed = client.post(
            "/api/jobs/guided-preview",
            json={
                "spec_path": "api.yaml",
                "environment_name": "staging",
                "allow_mutation": True,
            },
        )
        permit_all = client.post(
            "/api/jobs/guided-preview",
            json={
                "spec_path": "api.yaml",
                "allow_mutation": True,
                "confirm_isolated_env": True,
                "safety_mode": "PERMIT_ALL",
            },
        )
        safe = client.post(
            "/api/jobs/guided-preview",
            json={
                "spec_path": "api.yaml",
                "environment_name": " staging ",
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert blank.status_code == 422
    assert unconfirmed.status_code == 403
    assert permit_all.status_code == 422
    assert safe.status_code == 202
    assert safe.json()["safety_mode"] == "PERMIT_MUTATIONS"


def test_running_cancel_signals_manager_and_repeated_queued_cancel_is_idempotent(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        queued_id = queued.json()["job_id"]
        manager = client.app.state.job_manager
        manager.repository.claim_next_queued()
        signal = threading.Event()
        manager.active_jobs[queued_id] = signal
        first = client.post(f"/api/jobs/{queued_id}/cancel")
        repeated = client.post(f"/api/jobs/{queued_id}/cancel")

        next_queued = client.post(
            "/api/jobs/suite-run", json={"suite_path": "suite.yaml"}
        )
        queued_cancel = client.post(f"/api/jobs/{next_queued.json()['job_id']}/cancel")
        queued_repeat = client.post(f"/api/jobs/{next_queued.json()['job_id']}/cancel")
    assert first.json()["status"] == "CANCELING"
    assert repeated.json()["status"] == "CANCELING"
    assert signal.is_set()
    assert queued_cancel.json()["status"] == "CANCELED"
    assert queued_repeat.json()["status"] == "CANCELED"


def test_completed_and_failed_jobs_cannot_be_canceled(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        manager = client.app.state.job_manager
        job_ids = []
        for status in ("COMPLETED", "FAILED"):
            record = manager.repository.create_job(
                "suite_run",
                {"workspace_ref": "default", "suite_path": "suite.yaml"},
                "READ_ONLY",
                "session:0123456789abcdef",
            )
            manager.repository.claim_next_queued()
            if status == "COMPLETED":
                manager.repository.complete_job(record.job_id, {})
            else:
                manager.repository.fail_job(record.job_id, "failed", "failure")
            job_ids.append(record.job_id)
        responses = [client.post(f"/api/jobs/{job_id}/cancel") for job_id in job_ids]
    assert [response.status_code for response in responses] == [409, 409]


def test_notification_failure_after_persistence_still_returns_accepted(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)

    def fail_notify(_manager):
        raise RuntimeError("wake channel unavailable")

    monkeypatch.setattr(JobManager, "notify_new_job", fail_notify)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        response = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        listed = client.get("/api/jobs")
    assert response.status_code == 202
    assert response.json()["job_id"] in [
        job["job_id"] for job in listed.json()["active"]
    ]


def test_active_jobs_are_not_hidden_by_newer_terminal_jobs(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        manager = client.app.state.job_manager
        old_active = manager.repository.create_job(
            "suite_run",
            {"workspace_ref": "default", "suite_path": "suite.yaml"},
            "READ_ONLY",
            "session:0123456789abcdef",
        )
        manager.repository.claim_next_queued()
        for _ in range(21):
            terminal = manager.repository.create_job(
                "suite_run",
                {"workspace_ref": "default", "suite_path": "suite.yaml"},
                "READ_ONLY",
                "session:0123456789abcdef",
            )
            manager.repository.claim_next_queued()
            manager.repository.complete_job(terminal.job_id, {})
        listed = client.get("/api/jobs?limit=20")
    assert old_active.job_id in [job["job_id"] for job in listed.json()["active"]]
    assert len(listed.json()["recent"]) == 20


def test_corrupt_result_json_is_omitted_from_public_job_detail(
    tmp_path: Path, monkeypatch
):
    from dataclasses import replace

    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        manager = client.app.state.job_manager
        record = manager.repository.create_job(
            "suite_run",
            {"workspace_ref": "default", "suite_path": "suite.yaml"},
            "READ_ONLY",
            "session:0123456789abcdef",
        )
        manager.repository.claim_next_queued()
        manager.repository.complete_job(record.job_id, {"passed_tests": 1})
        original_get = JobRepository.get_job

        def corrupt_result(repository, job_id):
            current = original_get(repository, job_id)
            return replace(current, result_json='{"secret_path":"C:\\\\private"')

        monkeypatch.setattr(JobRepository, "get_job", corrupt_result)
        response = client.get(f"/api/jobs/{record.job_id}")
    assert response.status_code == 200
    assert response.json()["result_summary"] is None
    assert "secret_path" not in response.text


def test_queue_full_maps_to_retryable_http_response(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    from apiscope.data.repositories import JobQueueFullError

    def full(*_args, **_kwargs):
        raise JobQueueFullError("full")

    monkeypatch.setattr(JobRepository, "create_job", full)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        response = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "5"


def test_terminal_sse_replays_events_and_uses_safe_headers(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    app = create_web_app(_config(tmp_path))
    with AuthenticatedTestClient(app) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        client.post(f"/api/jobs/{job_id}/cancel")
        response = client.get(f"/api/jobs/{job_id}/events/stream")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache, no-store"
    assert response.headers["x-accel-buffering"] == "no"
    assert "event: job_event" in response.text
    assert "event: job_done" in response.text
    assert '"payload"' not in response.text
    assert '"actor_session_id"' not in response.text


def test_event_cursor_validation_and_future_cursor_recovery(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        client.post(f"/api/jobs/{job_id}/cancel")
        bad = client.get(f"/api/jobs/{job_id}/events?after_event_id=-1")
        duplicate = client.get(
            f"/api/jobs/{job_id}/events?after_event_id=0&after_event_id=1"
        )
        ahead = client.get(f"/api/jobs/{job_id}/events?after_event_id=999999")
        recovered = client.get(
            f"/api/jobs/{job_id}/events/stream?after_event_id=999999"
        )
        header_precedence = client.get(
            f"/api/jobs/{job_id}/events/stream?after_event_id=999999",
            headers={"Last-Event-ID": "0"},
        )
    assert bad.status_code == 400
    assert duplicate.status_code == 400
    assert ahead.status_code == 400
    assert recovered.status_code == 200
    assert "event: history_incomplete" in recovered.text
    assert "event: job_snapshot" in recovered.text
    assert "event: job_done" in recovered.text
    assert "event: history_incomplete" not in header_precedence.text
    assert "event: job_event" in header_precedence.text


def test_terminal_event_committed_between_empty_read_and_status_read(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    original = JobRepository.list_events_after
    did_complete = False

    def complete_after_empty_read(repository, job_id, after_event_id, limit=100):
        nonlocal did_complete
        page = original(repository, job_id, after_event_id, limit)
        if not page.events and not did_complete:
            did_complete = True
            repository.complete_job(job_id, {"total_tests": 1, "passed_tests": 1})
        return page

    monkeypatch.setattr(JobRepository, "list_events_after", complete_after_empty_read)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        manager = client.app.state.job_manager
        manager.repository.claim_next_queued()
        response = client.get(f"/api/jobs/{job_id}/events/stream")
    assert did_complete
    assert "event: job_event" in response.text
    assert '"event_type":"COMPLETED"' in response.text
    assert "event: job_done" in response.text


def test_sse_retries_transient_sqlite_busy_read(tmp_path: Path, monkeypatch):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    original = JobRepository.list_events_after
    attempts = 0
    transient_failures = 0

    def busy_once(repository, job_id, after_event_id, limit=100):
        nonlocal attempts, transient_failures
        attempts += 1
        if attempts == 1:
            transient_failures += 1
            raise JobPersistenceError(
                "temporary database lock"
            ) from sqlite3.OperationalError("database is locked")
        return original(repository, job_id, after_event_id, limit)

    monkeypatch.setattr(JobRepository, "list_events_after", busy_once)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        client.post(f"/api/jobs/{job_id}/cancel")
        response = client.get(f"/api/jobs/{job_id}/events/stream")
    assert transient_failures == 1
    assert attempts >= 2
    assert response.status_code == 200
    assert "event: job_done" in response.text


def test_sse_session_expiration_closes_with_sanitized_event(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    monkeypatch.setattr(web_jobs, "_STREAM_AUTH_RECHECK_SECONDS", 0)
    monkeypatch.setattr(web_jobs, "_session_is_valid", lambda *_args: False)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        client.app.state.job_manager.repository.claim_next_queued()
        response = client.get(f"/api/jobs/{job_id}/events/stream")
    assert response.status_code == 200
    assert '"code":"authentication_expired"' in response.text
    assert "session:" not in response.text


def test_http_sse_capacity_rejects_seventeenth_and_releases_terminal_streams(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    app = create_web_app(_config(tmp_path))
    condition = threading.Condition()
    opened = 0
    failures = []
    cleanups = []
    releases = []
    original_cleanup = _StreamCleanup.close
    original_release = _StreamLimiter._release

    def track_cleanup(cleanup):
        cleanups.append(True)
        original_cleanup(cleanup)

    def track_release(limiter):
        original_release(limiter)
        releases.append(limiter.active)

    monkeypatch.setattr(_StreamCleanup, "close", track_cleanup)
    monkeypatch.setattr(_StreamLimiter, "_release", track_release)

    with AuthenticatedTestClient(app) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        assert client.get("/api/jobs").status_code == 200

        def hold_stream():
            nonlocal opened
            announced = False
            try:
                with client.stream(
                    "GET", f"/api/jobs/{job_id}/events/stream"
                ) as response:
                    if response.status_code != 200:
                        failures.append(response.status_code)
                        return
                    for _chunk in response.iter_bytes():
                        if not announced:
                            announced = True
                            with condition:
                                opened += 1
                                condition.notify_all()
            except Exception as exc:  # pragma: no cover - captured for thread reporting
                failures.append(type(exc).__name__)

        with ThreadPoolExecutor(max_workers=16) as executor:
            futures = [executor.submit(hold_stream) for _ in range(16)]
            with condition:
                all_opened = condition.wait_for(lambda: opened >= 16, timeout=15)
            assert all_opened, (opened, failures)
            rejected = client.get(f"/api/jobs/{job_id}/events/stream")
            repository = client.app.state.job_manager.repository
            repository.claim_next_queued()
            repository.complete_job(job_id, {})
            for future in futures:
                future.result(timeout=5)
        assert rejected.status_code == 429
        assert rejected.headers["retry-after"] == "5"
        assert not failures
    assert len(cleanups) >= 16
    assert len(releases) == 16
    assert releases[-1] == 0
    with AuthenticatedTestClient(app) as released_client:
        released = released_client.get(f"/api/jobs/{job_id}/events/stream")
    assert released.status_code == 200, released.text
    assert "event: job_done" in released.text


def test_stream_limiter_rejects_at_capacity_and_cleanup_releases_once():
    limiter = _StreamLimiter(limit=2)
    first = limiter.acquire()
    second = limiter.acquire()
    assert first is not None and second is not None
    assert limiter.acquire() is None
    cleanup = _StreamCleanup(first, None)
    cleanup.close()
    cleanup.close()
    assert limiter.active == 1
    second.release()
    assert limiter.active == 0


def test_stream_replay_after_retention_includes_first_retained_event(
    tmp_path: Path, monkeypatch
):
    _idle_manager(monkeypatch)
    _suite(tmp_path)
    with AuthenticatedTestClient(create_web_app(_config(tmp_path))) as client:
        queued = client.post("/api/jobs/suite-run", json={"suite_path": "suite.yaml"})
        job_id = queued.json()["job_id"]
        repository = client.app.state.job_manager.repository
        for index in range(510):
            repository.append_event(job_id, "INFO", f"event {index}")
        canceled = client.post(f"/api/jobs/{job_id}/cancel")
        boundary = canceled.json()["events_truncated_before_id"]
        retained = repository.list_events_after(job_id, boundary, 1).events[0][
            "event_id"
        ]
        response = client.get(f"/api/jobs/{job_id}/events/stream?after_event_id=0")
    import re

    event_ids = [int(value) for value in re.findall(r"(?m)^id: (\d+)$", response.text)]
    assert "event: history_incomplete" in response.text
    assert event_ids
    assert retained in event_ids


def test_shared_dashboard_contains_background_actions_and_safe_rendering():
    env = create_jinja_environment()
    sources = "\n".join(env.loader.mapping.values())
    assert "Run in Background" in sources
    assert "Run Preview in Background" in sources
    assert "new EventSource" in sources
    assert "setTimeout(resolve,delay)" in sources
    assert "item.textContent" in sources
    assert "innerHTML" not in sources


def test_dashboard_live_progress_reconnect_and_paginated_recovery():
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("Node.js is required for live dashboard behavior tests")
    html = (
        create_jinja_environment()
        .get_template("base.html")
        .render(csrf_token="token", active_tab="runs")
    )
    marker = html.index("const jobPanels")
    script_start = html.rfind("<script>", 0, marker) + len("<script>")
    script_end = html.index("</script>", marker)
    dashboard_script = html[script_start:script_end]
    harness = r"""
const vm=require('node:vm');
class Element {
  constructor(tag='div'){this.tag=tag;this.children=[];this.dataset={};this.style={};this.attributes={};this.handlers={};this.disabled=false;this.className='';this._text='';this.classList={add:(name)=>{this.className+=' '+name;}};}
  appendChild(child){this.children.push(child);return child;}
  replaceChildren(...children){this.children=[...children];this._text='';}
  setAttribute(name,value){this.attributes[name]=String(value);}
  addEventListener(name,handler){this.handlers[name]=handler;}
  set textContent(value){this._text=String(value);this.children=[];}
  get textContent(){return this._text+this.children.map(child=>child.textContent).join('');}
}
const active=new Element('div'), recent=new Element('div');
const panel={querySelector(selector){if(selector==='[data-active-jobs]')return active;if(selector==='[data-recent-jobs]')return recent;return new Element('p');}};
const document={hidden:false,querySelectorAll:()=>[panel],querySelector:()=>null,createElement:(tag)=>new Element(tag),addEventListener(){}};
const job={job_id:'job-1',job_type:'suite_run',status:'QUEUED',progress_current:0,progress_total:10,progress_message:'queued',cancel_requested:false,created_at:'2026-01-01T00:00:00Z',updated_at:'2026-01-01T00:00:00Z'};
const sources=[];
class FakeEventSource {
  static OPEN=1;
  constructor(url){this.url=url;this.readyState=1;this.handlers={};this.closed=false;sources.push(this);}
  addEventListener(name,handler){this.handlers[name]=handler;}
  close(){this.closed=true;this.readyState=2;}
  emit(name,value){this.handlers[name]({data:JSON.stringify(value)});}
}
let pages=[];const requests=[];
async function apiscopeFetch(url){
  requests.push(url);
  if(url==='/api/jobs?limit=20')return {ok:true,status:200,json:async()=>({active:[job],recent:[]})};
  if(url.includes('/events?'))return {ok:true,status:200,json:async()=>pages.shift()};
  if(url.startsWith('/api/jobs/'))return {ok:true,status:200,json:async()=>job};
  throw new Error('unexpected request '+url);
}
const window={apiScopeJobs:new Map(),__API_SCOPE_JOB_TEST_HOOKS__:true};
const context={window,document,EventSource:FakeEventSource,apiscopeFetch,setInterval(){return 1;},setTimeout(){return 1;},clearTimeout(){},console,encodeURIComponent,Number,Map,Set,Promise};
vm.runInNewContext(process.argv[1],context);
(async()=>{
  await new Promise(resolve=>setImmediate(resolve));
  const hooks=window.apiScopeJobTestHooks;
  const source=sources[0];
  const message='progress <img src=x onerror=alert(1)>';
  source.emit('job_event',{event_id:12,event_type:'PROGRESS',status:'RUNNING',message,data:{current:3,total:10}});
  let current=window.apiScopeJobs.get('job-1');
  const rendered=active.children[0];
  const flat=[];function walk(node){flat.push(node);node.children.forEach(walk);}walk(rendered);
  const width=flat.find(node=>node.className.includes('progress-fill')).style.width;
  const immediatelyRendered=rendered.textContent.includes('RUNNING')&&rendered.textContent.includes(message)&&rendered.textContent.includes('3 / 10')&&width==='30%';
  source.emit('job_event',{event_id:11,event_type:'QUEUED',status:'QUEUED',message:'old',data:{}});
  source.emit('job_event',{event_id:13,event_type:'PROGRESS',status:'RUNNING',message:'unknown total',data:{current:4,total:null}});
  source.emit('job_event',{event_id:14,event_type:'PROGRESS',status:'RUNNING',message:'invalid',data:{current:-1,total:10}});
  source.emit('job_event',{event_id:15,event_type:'PROGRESS',status:'RUNNING',message:'older progress',data:{current:2,total:5}});
  current=window.apiScopeJobs.get('job-1');
  const progressSafe=current.progress_current===4&&current.progress_total===10&&current.progress_message==='unknown total'&&current.status==='RUNNING';
  source.close();hooks.streams.delete('job-1');hooks.connect('job-1');
  const reconnectUrl=sources[1].url;
  const nativeReconnectCompatible=typeof sources[1].onerror==='function';
  sources[1].emit('job_event',{event_id:16,event_type:'COMPLETED',status:'COMPLETED',message:'done',data:{}});
  sources[1].emit('job_event',{event_id:17,event_type:'RUNNING',status:'RUNNING',message:'late',data:{}});
  const terminalProtected=window.apiScopeJobs.get('job-1').status==='COMPLETED';
  for(const [id,status] of [['job-failed','FAILED'],['job-canceled','CANCELED']]){
    window.apiScopeJobs.set(id,{...job,job_id:id,status});
    hooks.processJobEvent(id,{event_id:1,event_type:'RUNNING',status:'RUNNING',message:'late replay',data:{}});
  }
  const allTerminalProtected=['job-failed','job-canceled'].every(id=>window.apiScopeJobs.get(id).status!=='RUNNING');
  window.apiScopeJobs.set('job-snapshot',{...job,job_id:'job-snapshot',status:'RUNNING',progress_current:8,progress_total:10,progress_message:'authoritative snapshot'});
  hooks.processJobEvent('job-snapshot',{event_id:1,event_type:'PROGRESS',status:'RUNNING',message:'old replay',data:{current:2,total:10}});
  const snapshotProtected=window.apiScopeJobs.get('job-snapshot').progress_current===8&&window.apiScopeJobs.get('job-snapshot').progress_message==='authoritative snapshot';
  window.apiScopeJobs.set('job-zero',{...job,job_id:'job-zero',status:'QUEUED',progress_current:0,progress_total:null});
  hooks.processJobEvent('job-zero',{event_id:1,event_type:'PROGRESS',status:'RUNNING',message:'zero steps',data:{current:0,total:0}});
  const zeroTotalSafe=window.apiScopeJobs.get('job-zero').progress_total===0;

  window.apiScopeJobs.set('job-2',{...job,job_id:'job-2',status:'COMPLETED'});
  const event=(id)=>({event_id:id,event_type:'INFO',status:'COMPLETED',message:'event '+id,data:{}});
  pages=[
    {events:Array.from({length:100},(_,i)=>event(i+1)),history_incomplete:false,next_after_event_id:100},
    {events:Array.from({length:100},(_,i)=>event(i+101)),history_incomplete:false,next_after_event_id:200},
    {events:[],history_incomplete:false,next_after_event_id:200}
  ];
  const recovered=await hooks.recoverEvents('job-2');
  const duplicateRejected=!hooks.processJobEvent('job-2',event(200));
  const pageRequests=requests.filter(url=>url.includes('/job-2/events?'));
  const recoveredWithoutDuplicates=recovered.complete&&duplicateRejected&&hooks.lastEventIds.get('job-2')===200&&pageRequests.length===3&&pageRequests[0].includes('after_event_id=0')&&pageRequests[1].includes('after_event_id=100')&&pageRequests[2].includes('after_event_id=200');
  process.stdout.write(JSON.stringify({immediatelyRendered,progressSafe,terminalProtected,allTerminalProtected,snapshotProtected,zeroTotalSafe,reconnectUrl,nativeReconnectCompatible,recoveredWithoutDuplicates}));
})().catch(error=>{process.stderr.write(String(error.stack||error));process.exit(1);});
"""
    result = subprocess.run(
        [node, "-e", harness, dashboard_script],
        capture_output=True,
        text=True,
        check=True,
    )
    observed = json.loads(result.stdout)
    assert observed["immediatelyRendered"] is True
    assert observed["progressSafe"] is True
    assert observed["terminalProtected"] is True
    assert observed["allTerminalProtected"] is True
    assert observed["snapshotProtected"] is True
    assert observed["zeroTotalSafe"] is True
    assert observed["reconnectUrl"].endswith("?after_event_id=15")
    assert observed["nativeReconnectCompatible"] is True
    assert observed["recoveredWithoutDuplicates"] is True
