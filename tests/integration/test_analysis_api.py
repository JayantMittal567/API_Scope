from dataclasses import replace
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import RunRepository
from apiscope.web import DashboardConfig, create_web_app
from tests.conftest import AuthenticatedTestClient


def _run(run_id: str, passed: bool) -> RunResult:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    case = CaseResult(
        test_name="get item",
        module="items",
        tags=[],
        status=CaseStatus.PASSED if passed else CaseStatus.FAILED,
        verified=passed,
        method="GET",
        url="https://api.example.test/items/1",
        status_code=200,
        elapsed_ms=10.0,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=passed,
        assertion_evaluation_error=False,
        source_ref="tests/items.yaml",
        source_fingerprint="a" * 64,
    )
    return RunResult(
        run_id,
        "test",
        now,
        now,
        10.0,
        1,
        int(passed),
        int(not passed),
        0,
        0,
        [case],
        timed_out=False,
        source_fingerprints={"tests/items.yaml": "a" * 64},
        environment_fingerprint="e" * 64,
        selection_fingerprint="s" * 64,
    )


def test_a5_authenticated_analysis_endpoints_and_coverage(tmp_path):
    db_path = tmp_path / "analysis.db"
    db = DatabaseManager(db_path)
    try:
        repo = RunRepository(db)
        repo.save_run(_run("baseline", True))
        repo.save_run(_run("current", False))
    finally:
        db.close()
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: Items, version: '1'}\npaths:\n"
        "  /items/{id}: {get: {responses: {'200': {description: ok}}}}\n",
        encoding="utf-8",
    )
    app = create_web_app(DashboardConfig(db_path=db_path, base_dir=tmp_path))
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/runs").status_code == 401
    with AuthenticatedTestClient(app) as client:
        runs = client.get("/api/runs?limit=1")
        comparison = client.get(
            "/api/runs/compare?baseline_run_id=baseline&current_run_id=current"
        )
        coverage = client.get("/api/coverage?run_id=current&spec_path=api.yaml")
        same = client.get(
            "/api/runs/compare?baseline_run_id=current&current_run_id=current"
        )
        missing = client.get("/api/coverage?run_id=missing")
        unavailable = client.get("/api/coverage?run_id=current")
        unsafe = client.get("/api/coverage?run_id=current&spec_path=../outside.yaml")
        questions = client.get("/api/assistant/questions")
        gate = client.get("/api/quality-gate?run_id=baseline")
        answer = client.get(
            "/api/assistant/answer?run_id=current&question_id=run_failures"
        )
        missing_selector = client.get(
            "/api/assistant/answer?run_id=current&question_id=coverage_gaps"
        )
        export = client.get("/api/analysis/export?run_id=current&format=markdown")
        missing_baseline_gate = client.get(
            "/api/quality-gate?run_id=baseline&require_baseline=true"
        )
        assistant_gate = client.get(
            "/api/assistant/answer?run_id=baseline&question_id=quality_gate&require_baseline=true"
        )
        gate_export = client.get(
            "/api/analysis/export?run_id=baseline&format=json&require_baseline=true"
        )
        bad_format = client.get("/api/analysis/export?run_id=baseline&format=pdf")
        invalid_question_before_run_lookup = client.get(
            "/api/assistant/answer?run_id=missing&question_id=unlisted"
        )
        blank_selector = client.get("/api/quality-gate?run_id=baseline&module=%20%20")
        custom_gate = client.get(
            "/api/quality-gate?run_id=current&baseline_run_id=baseline&max_regressions=1"
        )
        custom_assistant = client.get(
            "/api/assistant/answer?run_id=current&question_id=quality_gate&baseline_run_id=baseline&max_regressions=1"
        )
        custom_export = client.get(
            "/api/analysis/export?run_id=current&format=json&baseline_run_id=baseline&max_regressions=1"
        )
    assert runs.status_code == 200 and runs.headers["cache-control"] == "no-store"
    assert runs.json()["returned_count"] == 1 and runs.json()["truncated"] is True
    assert comparison.status_code == 200
    assert comparison.json()["summary"]["regression"] == 1
    assert "source_fingerprint" not in comparison.text

    assert coverage.status_code == 200
    assert coverage.json()["summary"]["documented_operations"] == 1
    assert coverage.json()["summary"]["presence_counts"]["assertion_failed"] == 1
    assert (
        same.status_code == 422 and same.json()["detail"]["code"] == "same_run_selected"
    )
    assert (
        missing.status_code == 404
        and missing.json()["detail"]["code"] == "run_not_found"
    )
    assert unsafe.status_code == 422
    assert unsafe.json()["detail"]["code"] == "invalid_workspace_reference"
    assert len(questions.json()["questions"]) == 8
    assert gate.status_code == 200 and gate.json()["verdict"] == "PASS"
    assert answer.status_code == 200
    assert missing_selector.status_code == 422
    assert (
        export.status_code == 200
        and "attachment; filename=" in export.headers["content-disposition"]
    )
    for response in (questions, gate, answer, export):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
    assert missing_baseline_gate.status_code == 200
    assert missing_baseline_gate.json()["verdict"] == "INCONCLUSIVE"
    assert assistant_gate.json()["evidence"]["gate"]["verdict"] == "INCONCLUSIVE"
    exported_gate = next(
        item
        for item in gate_export.json()["answers"]
        if item["question_id"] == "quality_gate"
    )
    assert exported_gate["summary_details"]["verdict"] == "INCONCLUSIVE"
    assert bad_format.status_code == 422
    assert bad_format.json()["detail"]["code"] == "unsupported_format"
    assert invalid_question_before_run_lookup.status_code == 422
    assert (
        invalid_question_before_run_lookup.json()["detail"]["code"]
        == "invalid_question"
    )
    assert blank_selector.status_code == 422
    assert blank_selector.json()["detail"]["code"] == "invalid_selector"
    assert bad_format.headers["cache-control"] == "no-store"
    assert bad_format.headers["x-content-type-options"] == "nosniff"
    assert custom_gate.json()["verdict"] == "FAIL"
    assert (
        custom_assistant.json()["evidence"]["gate"]["verdict"]
        == custom_gate.json()["verdict"]
    )
    custom_export_gate = next(
        item
        for item in custom_export.json()["answers"]
        if item["question_id"] == "quality_gate"
    )
    assert (
        custom_export_gate["summary_details"]["verdict"]
        == custom_gate.json()["verdict"]
    )
    assert unsafe.headers["cache-control"] == "no-store"
    assert unavailable.status_code == 200
    assert unavailable.json()["coverage_status"] == "unavailable"
    assert unavailable.json()["summary"]["rates"]["attempted"] is None


def test_a7_deep_analysis_preserves_deterministic_fallback_and_rejects_extra(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "a7.db"
    db = DatabaseManager(db_path)
    try:
        RunRepository(db).save_run(_run("a7run", True))
    finally:
        db.close()
    app = create_web_app(DashboardConfig(db_path=db_path, base_dir=tmp_path))
    monkeypatch.setenv("APISCOPE_ADVISOR_ENABLED", "false")
    (tmp_path / ".env").write_text(
        "APISCOPE_ADVISOR_ENABLED=true\nAPISCOPE_ADVISOR_API_KEY=workspace-key\n",
        encoding="utf-8",
    )
    with TestClient(app) as anonymous:
        unauthenticated = anonymous.post(
            "/api/assistant/deep-analyze",
            json={"run_id": "a7run", "question_id": "run_overview"},
        )
    assert unauthenticated.status_code == 401
    with AuthenticatedTestClient(app) as client:
        deterministic = client.get(
            "/api/assistant/answer?run_id=a7run&question_id=run_overview"
        )
        deep = client.post(
            "/api/assistant/deep-analyze",
            json={"run_id": "a7run", "question_id": "run_overview"},
        )
        invalid = client.post(
            "/api/assistant/deep-analyze",
            json={
                "run_id": "a7run",
                "question_id": "run_overview",
                "api_key": "seed-secret",
            },
        )
        missing_csrf = TestClient.request(
            client,
            "POST",
            "/api/assistant/deep-analyze",
            json={"run_id": "a7run", "question_id": "run_overview"},
        )
    assert deep.status_code == 200
    assert deep.json()["deterministic_answer"] == deterministic.json()
    assert deep.json()["deep_analysis"]["status"] == "advisor_disabled"
    assert deep.headers["cache-control"] == "no-store"
    assert deep.headers["x-content-type-options"] == "nosniff"
    assert invalid.status_code == 422 and "seed-secret" not in invalid.text
    assert missing_csrf.status_code == 403


def test_a7_authenticated_post_uses_mocked_gemini_and_keeps_a6_answer(
    tmp_path, monkeypatch
):
    from apiscope.analysis import deep_advisor

    db_path = tmp_path / "a7-success.db"
    db = DatabaseManager(db_path)
    try:
        RunRepository(db).save_run(_run("success-run", True))
    finally:
        db.close()

    class Provider:
        def __init__(self, config):
            pass

        def generate_structured_json(self, _system, _prompt, *, max_output_tokens):
            _ = max_output_tokens
            return {
                "text": '{"summary":"Review aggregate evidence.","hypotheses":[{"claim":"Additional coverage may help.","evidence_refs":["E0"],"uncertainty_note":"This is a hypothesis."}],"recommended_checks":[]}',
                "usage": {
                    "totalTokenCount": 45,
                    "promptTokenCount": 25,
                    "candidatesTokenCount": 20,
                },
            }

    monkeypatch.setenv("APISCOPE_ADVISOR_ENABLED", "true")
    monkeypatch.setenv("APISCOPE_ADVISOR_API_KEY", "mock-api-key")
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", Provider)
    deep_advisor._cache.clear()
    app = create_web_app(DashboardConfig(db_path=db_path, base_dir=tmp_path))
    with AuthenticatedTestClient(app) as client:
        expected = client.get(
            "/api/assistant/answer?run_id=success-run&question_id=run_overview"
        )
        response = client.post(
            "/api/assistant/deep-analyze",
            json={"run_id": "success-run", "question_id": "run_overview"},
        )
    assert response.status_code == 200
    assert response.json()["deterministic_answer"] == expected.json()
    assert response.json()["deep_analysis"]["status"] == "success"
    assert response.json()["deep_analysis"]["result"]["origin"] == "ai_hypothesis"
    assert response.json()["deep_analysis"]["result"]["authoritative"] is False


def test_analysis_get_does_not_create_missing_database(tmp_path):
    db_path = tmp_path / "missing" / "history.db"
    app = create_web_app(DashboardConfig(db_path=db_path, base_dir=tmp_path))
    with AuthenticatedTestClient(app) as client:
        # Startup owns schema creation; analysis must not be the creator.
        assert db_path.exists()
        before = db_path.stat().st_size
        response = client.get("/api/runs")
        assert response.status_code == 200
        assert db_path.stat().st_size == before


def test_analysis_get_keeps_database_schema_and_rows_unchanged(tmp_path):
    db_path = tmp_path / "readonly.db"
    db = DatabaseManager(db_path)
    try:
        RunRepository(db).save_run(_run("only", True))
    finally:
        db.close()
    app = create_web_app(DashboardConfig(db_path=db_path, base_dir=tmp_path))
    with AuthenticatedTestClient(app) as client:
        # Session setup may write auth state before the analytical requests.
        snapshot_db = DatabaseManager(db_path, read_only=True)
        try:
            with snapshot_db.connection() as conn:
                before = (
                    conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM case_results").fetchone()[0],
                    tuple(
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                        )
                    ),
                )
        finally:
            snapshot_db.close()
        response = client.get("/api/runs")
        compare = client.get(
            "/api/runs/compare?baseline_run_id=only&current_run_id=other"
        )
    assert response.status_code == 200
    assert compare.status_code == 404
    snapshot_db = DatabaseManager(db_path, read_only=True)
    try:
        with snapshot_db.connection() as conn:
            after = (
                conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM case_results").fetchone()[0],
                tuple(
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                    )
                ),
            )
    finally:
        snapshot_db.close()
    assert after == before


def test_run_list_sanitizes_nonfinite_duration_and_empty_provenance(tmp_path):
    db_path = tmp_path / "invalid-summary.db"
    db = DatabaseManager(db_path)
    try:
        RunRepository(db).save_run(
            replace(
                _run("unsafe-summary", True),
                duration_ms=float("inf"),
                source_fingerprints={},
            )
        )
    finally:
        db.close()
    app = create_web_app(DashboardConfig(db_path=db_path, base_dir=tmp_path))
    with AuthenticatedTestClient(app) as client:
        response = client.get("/api/runs")
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["duration_ms"] is None
    assert item["source_provenance_available"] is False
