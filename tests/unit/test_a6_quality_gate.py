from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from apiscope.analysis.analysis_context import AnalysisContext, load_analysis_context
from apiscope.analysis.assistant_service import QUESTIONS, answer
from apiscope.analysis.coverage_service import CoverageAnalysisService
from apiscope.analysis.quality_gate import GatePolicy, evaluate_quality_gate
from apiscope.analysis.run_comparison import RunComparisonService
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobRepository, RunRepository
from apiscope.reports.analysis_export import render_json, render_markdown


def make_run(cases):
    now = datetime.now(UTC)
    return RunResult(
        "run-a",
        "test",
        now,
        now,
        1,
        len(cases),
        sum(c.status == CaseStatus.PASSED for c in cases),
        sum(c.status == CaseStatus.FAILED for c in cases),
        sum(c.status == CaseStatus.ERROR for c in cases),
        sum(c.status == CaseStatus.SKIPPED for c in cases),
        cases,
        blocked_tests=sum(c.status == CaseStatus.BLOCKED for c in cases),
    )


def case(
    status, *, verified=False, passed=None, dispatch=True, code=200, blocked=False
):
    return CaseResult(
        "test",
        "module",
        [],
        status,
        verified,
        "GET",
        "http://example.test",
        code,
        1,
        {},
        {},
        [],
        {},
        [],
        dispatch_attempted=dispatch,
        assertion_passed=passed,
        assertion_evaluation_error=False,
        policy_blocked=blocked,
    )


def test_verified_run_passes_and_skipped_criterion_is_reported():
    result = evaluate_quality_gate(
        make_run(
            [
                case(CaseStatus.PASSED, verified=True, passed=True),
                case(CaseStatus.SKIPPED, dispatch=False, code=None),
            ]
        ),
        GatePolicy(),
    )
    assert result["verdict"] == "PASS"
    assert result["criteria"][0]["verdict"] == "PASS"
    assert result["criteria"][3]["verdict"] == "SKIPPED"


def test_empty_blocked_and_unverified_runs_do_not_pass_silently():
    assert (
        evaluate_quality_gate(make_run([]), GatePolicy())["criteria"][0]["verdict"]
        == "INCONCLUSIVE"
    )
    result = evaluate_quality_gate(
        make_run([case(CaseStatus.PASSED, verified=False, passed=None)]), GatePolicy()
    )
    assert result["verdict"] == "FAIL"
    blocked = evaluate_quality_gate(
        make_run([case(CaseStatus.BLOCKED, dispatch=False, code=None, blocked=True)]),
        GatePolicy(),
    )
    assert blocked["verdict"] == "INCONCLUSIVE"


def test_policy_rejects_bool_numbers_nan_and_unknown_fields():
    for values in (
        {"max_regressions": True},
        {"min_mutation_score": float("nan")},
        [],
        {"other": 1},
    ):
        with pytest.raises(ValueError):
            GatePolicy.from_mapping(values)


def test_regression_failure_takes_precedence_over_inconclusive_evidence():
    result = evaluate_quality_gate(
        make_run([case(CaseStatus.PASSED, verified=True, passed=True)]),
        GatePolicy(require_baseline=True),
        comparison={
            "summary": {
                "regression": 1,
                "definition_changed": 0,
                "incomparable": 0,
                "added": 0,
                "removed": 0,
            },
            "context": {
                "environment_match": True,
                "selection_match": True,
                "run_completeness": {
                    "baseline_complete": True,
                    "current_complete": True,
                },
            },
        },
    )
    assert result["criteria"][3]["verdict"] == "FAIL"


def test_all_fixed_assistant_questions_return_deterministic_text_summaries():
    run = make_run([case(CaseStatus.PASSED, verified=True, passed=True)])
    context = AnalysisContext(run)
    for question_id, _ in QUESTIONS:
        first = answer(context, question_id)
        second = answer(context, question_id)
        assert first == second
        assert isinstance(first["answer_summary"], str)
        assert first["question_id"] == question_id


def test_coverage_gate_consumes_real_a5_percent_units(tmp_path):
    (tmp_path / "spec.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: API, version: '1'}\npaths:\n"
        "  /items/{id}: {get: {responses: {'200': {description: ok}}}}\n"
        "  /items: {post: {responses: {'201': {description: created}}}}\n",
        encoding="utf-8",
    )
    passing = CaseResult(
        "get item",
        "items",
        [],
        CaseStatus.PASSED,
        True,
        "GET",
        "https://api.example.test/items/1",
        200,
        2,
        {},
        {},
        [],
        {},
        [],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run = make_run([passing])
    coverage = CoverageAnalysisService(tmp_path).analyze(run, "spec.yaml")
    result = evaluate_quality_gate(
        run, GatePolicy(min_verified_coverage_pct=80), coverage=coverage
    )
    criterion = next(
        item for item in result["criteria"] if item["criterion_id"] == "coverage"
    )
    assert coverage["summary"]["rates"]["assertion_verified_presence"] == 50.0
    assert criterion["observed_value"] == 50.0
    assert criterion["verdict"] == "FAIL"
    equal = evaluate_quality_gate(
        run, GatePolicy(min_verified_coverage_pct=50), coverage=coverage
    )
    assert (
        next(item for item in equal["criteria"] if item["criterion_id"] == "coverage")[
            "verdict"
        ]
        == "PASS"
    )
    zero = evaluate_quality_gate(
        run, GatePolicy(min_verified_coverage_pct=0), coverage=coverage
    )
    assert (
        next(item for item in zero["criteria"] if item["criterion_id"] == "coverage")[
            "verdict"
        ]
        == "PASS"
    )
    full = evaluate_quality_gate(
        run, GatePolicy(min_verified_coverage_pct=100), coverage=coverage
    )
    assert (
        next(item for item in full["criteria"] if item["criterion_id"] == "coverage")[
            "verdict"
        ]
        == "FAIL"
    )
    no_rate = {
        **coverage,
        "summary": {
            **coverage["summary"],
            "rates": {
                **coverage["summary"]["rates"],
                "assertion_verified_presence": None,
            },
        },
    }
    invalid_rate = {
        **coverage,
        "summary": {
            **coverage["summary"],
            "rates": {
                **coverage["summary"]["rates"],
                "assertion_verified_presence": True,
            },
        },
    }
    for invalid in (no_rate, invalid_rate):
        criterion = next(
            item
            for item in evaluate_quality_gate(
                run, GatePolicy(min_verified_coverage_pct=0), coverage=invalid
            )["criteria"]
            if item["criterion_id"] == "coverage"
        )
        assert (
            criterion["verdict"] == "INCONCLUSIVE"
            and criterion["observed_value"] is None
        )
    assistant = answer(AnalysisContext(run, coverage=coverage), "coverage_gaps")
    details = assistant["evidence"]["coverage"]
    assert details["summary"]["rates"]["assertion_verified_presence"] == 50.0
    assert details["operations"][0]["route_template"] == "/items/{id}"
    assert details["operations"][0]["case_references"][0]["navigation"][
        "path"
    ].endswith("case_index=0")


def test_missing_baseline_is_inconclusive_without_masking_known_failure():
    passing = make_run([case(CaseStatus.PASSED, verified=True, passed=True)])
    gate = evaluate_quality_gate(passing, GatePolicy(require_baseline=True))
    regression = next(
        item for item in gate["criteria"] if item["criterion_id"] == "regressions"
    )
    assert regression["verdict"] == "INCONCLUSIVE"
    assert regression["reason_code"] == "regressions_baseline_missing"
    failing = make_run([case(CaseStatus.FAILED, verified=False, passed=False)])
    assert (
        evaluate_quality_gate(failing, GatePolicy(require_baseline=True))["verdict"]
        == "FAIL"
    )


def test_policy_blocked_skip_uses_raw_status_counters():
    verified = case(CaseStatus.PASSED, verified=True, passed=True)
    blocked_skip = case(CaseStatus.SKIPPED, dispatch=False, code=None, blocked=True)
    run = make_run([verified, blocked_skip])
    assert run.skipped_tests == 1 and run.blocked_tests == 0
    assert (
        evaluate_quality_gate(run, GatePolicy(allow_blocked=False))["verdict"]
        == "INCONCLUSIVE"
    )
    assert (
        evaluate_quality_gate(run, GatePolicy(allow_blocked=True))["verdict"] == "PASS"
    )


def test_historical_unknown_verification_is_inconclusive_but_modern_unverified_fails():
    historical = case(CaseStatus.PASSED, verified=False, passed=None)
    historical = CaseResult(
        **{**historical.__dict__, "assertion_evaluation_error": None}
    )
    assert (
        evaluate_quality_gate(make_run([historical]), GatePolicy())["verdict"]
        == "INCONCLUSIVE"
    )
    modern = case(CaseStatus.PASSED, verified=False, passed=None)
    assert evaluate_quality_gate(make_run([modern]), GatePolicy())["verdict"] == "FAIL"


def test_assistant_classifies_each_actual_outcome_and_preserves_row_zero():
    failed = replace(case(CaseStatus.FAILED, passed=False), row_index=0)
    blocked = case(CaseStatus.BLOCKED, dispatch=False, code=None, blocked=True)
    skipped = case(CaseStatus.SKIPPED, dispatch=False, code=None)
    unknown = replace(
        case(CaseStatus.PASSED, verified=False),
        dispatch_attempted=None,
        status_code=None,
    )
    run = make_run([failed, blocked, skipped, unknown])
    result = answer(AnalysisContext(run), "run_failures")
    details = result["evidence"]["failures"]
    assert [item["case_index"] for item in details] == [0, 1, 2, 3]
    assert [item["outcome"] for item in details] == [
        "assertion_failure",
        "blocked",
        "skipped",
        "unknown",
    ]
    assert details[0]["navigation"]["path"].endswith("case_index=0&row_index=0")
    assert result["summary_details"]["outcome_counts"]["blocked"] == 1


def test_assistant_counts_each_case_evidence_outcome_without_relabeling():
    cases = [
        case(CaseStatus.PASSED, verified=True, passed=True),
        case(CaseStatus.PASSED, verified=False, passed=None),
        case(CaseStatus.FAILED, passed=False),
        case(CaseStatus.FAILED, passed=None),
        case(CaseStatus.ERROR),
        replace(case(CaseStatus.PASSED), extraction_errors=["missing variable"]),
        replace(case(CaseStatus.PASSED), assertion_evaluation_error=True),
        case(CaseStatus.ERROR, dispatch=False, code=None),
        case(CaseStatus.CLEANUP_FAILED),
        case(CaseStatus.BLOCKED, dispatch=False, code=None, blocked=True),
        case(CaseStatus.SKIPPED, dispatch=False, code=None),
        replace(case(CaseStatus.PASSED), dispatch_attempted=None, status_code=None),
    ]
    result = answer(AnalysisContext(make_run(cases)), "run_failures")
    expected = {
        "verified_pass",
        "unverified_pass",
        "assertion_failure",
        "unverified_failure",
        "execution_error",
        "extraction_failure",
        "evaluation_error",
        "pre_dispatch_error",
        "cleanup_failure",
        "blocked",
        "skipped",
        "unknown",
    }
    assert expected == set(result["summary_details"]["outcome_counts"])
    assert result["summary_details"]["outcome_counts"]["assertion_failure"] == 1
    assert result["summary_details"]["outcome_counts"]["blocked"] == 1


def test_display_labels_keep_legitimate_names_and_reject_raw_urls():
    cases = [
        replace(case(CaseStatus.FAILED, passed=False), test_name="GET /items"),
        replace(case(CaseStatus.FAILED, passed=False), test_name="user@v1"),
        replace(
            case(CaseStatus.FAILED, passed=False),
            test_name="https://user:secret@example.test/a",
        ),
    ]
    result = answer(AnalysisContext(make_run(cases)), "run_failures")
    names = [item["test_name"] for item in result["evidence"]["failures"]]
    assert names[0] == "GET /items"
    assert names[1] == "user@v1"
    assert names[2] is None


def test_failure_aggregates_survive_detail_truncation():
    failed = case(CaseStatus.FAILED, passed=False)
    result = answer(AnalysisContext(make_run([failed] * 1001)), "run_failures")
    assert result["summary_details"]["failure_count"] == 1001
    assert len(result["evidence"]["failures"]) == 1000
    assert result["details_truncated"] is True
    assert "answer_details_truncated" in result["limitations"]


def test_comparison_projection_uses_real_a5_nested_contract():
    baseline = replace(
        make_run(
            [
                replace(
                    case(CaseStatus.PASSED, verified=True, passed=True),
                    source_ref="suite.yaml",
                    source_fingerprint="f" * 64,
                )
            ]
        ),
        source_fingerprints={"suite.yaml": "f" * 64},
        environment_fingerprint="e" * 64,
        selection_fingerprint="s" * 64,
    )
    current = replace(
        make_run(
            [
                replace(
                    case(CaseStatus.FAILED, verified=False, passed=False),
                    source_ref="suite.yaml",
                    source_fingerprint="f" * 64,
                )
            ]
        ),
        source_fingerprints={"suite.yaml": "f" * 64},
        environment_fingerprint="e" * 64,
        selection_fingerprint="s" * 64,
    )
    comparison = RunComparisonService().compare(baseline, current)
    result = answer(
        AnalysisContext(current, baseline=baseline, comparison=comparison),
        "comparison_regressions",
    )
    projected = result["evidence"]["comparison"]
    assert projected["summary"]["regression"] == 1
    assert projected["items"][0]["reason_codes"] == ["assertion_regression"]
    assert projected["items"][0]["navigation"]["baseline"]["path"].endswith(
        "case_index=0"
    )
    assert result["navigation"]


def test_missing_mutation_reports_do_not_invent_zero_survivors():
    context = AnalysisContext(
        make_run([case(CaseStatus.PASSED, verified=True, passed=True)]),
        mutation_selection_status="ambiguous",
        available_mutation_report_ids=["one", "two"],
        corrupt_mutation_report_ids=["two"],
    )
    result = answer(context, "mutation_survivors")
    mutation = result["evidence"]["mutation"]
    assert mutation["survived_count"] is None and mutation["killed_count"] is None
    assert mutation["available_report_ids"] == ["one", "two"]
    assert "0 mutants survived" not in result["answer_summary"]


def test_mutation_auto_selection_counts_corrupt_siblings(tmp_path, monkeypatch):
    run = make_run([case(CaseStatus.PASSED, verified=True, passed=True)])
    db_path = tmp_path / "history.db"
    manager = DatabaseManager(db_path)
    try:
        RunRepository(manager).save_run(run)
    finally:
        manager.close()
    valid = SimpleNamespace(
        report_id="11111111-1111-4111-8111-111111111111", run_id=run.run_id
    )

    def list_reports(_self, _run_id, _limit=20):
        return (
            [
                valid,
                {
                    "report_id": "22222222-2222-4222-8222-222222222222",
                    "integrity_status": "corrupt",
                },
            ],
            False,
        )

    monkeypatch.setattr(JobRepository, "list_mutation_reports_for_run", list_reports)
    context = load_analysis_context(db_path, tmp_path, run.run_id)
    assert context.mutation_selection_status == "ambiguous"
    assert context.available_mutation_report_ids == [
        valid.report_id,
        "22222222-2222-4222-8222-222222222222",
    ]
    assert context.corrupt_mutation_report_ids == [
        "22222222-2222-4222-8222-222222222222"
    ]
    result = answer(context, "mutation_survivors")
    assert result["evidence"]["mutation"]["score"] is None
    assert result["evidence"]["mutation"]["survived_count"] is None


def test_surviving_mutation_target_links_only_with_valid_navigation():
    report_id = "11111111-1111-4111-8111-111111111111"
    target_id = "0123456789abcdef"
    report = {
        "outcome_counts": {"killed": 1, "survived": 1},
        "targets": {target_id: {"killed": 0, "survived": 1}},
    }
    record = SimpleNamespace(
        report_id=report_id,
        report=report,
        complete=True,
        oracle_kill_score=50.0,
        target_navigation=[
            {
                "target_id": target_id,
                "test_name": "case",
                "module": "api",
                "row_index": 0,
                "ordinal": 0,
                "source_ref": "suite.yaml",
                "source_fingerprint": "f" * 64,
            }
        ],
    )
    result = answer(
        AnalysisContext(
            make_run([case(CaseStatus.PASSED, verified=True, passed=True)]),
            mutation_record=record,
            mutation_selection_status="selected",
        ),
        "mutation_survivors",
    )
    target = result["evidence"]["mutation"]["targets"][0]
    assert target["survived_count"] == 1
    assert target["navigation"].endswith(f"/{target_id}")
    assert target["navigation"] in result["navigation"]


def test_export_renderers_are_strict_bounded_and_escape_markdown():
    with pytest.raises(ValueError):
        render_json({"value": float("nan")})
    malicious = {
        "run_id": "run-1",
        "answers": [
            {
                "question_id": "run_overview",
                "answer_summary": "<script>alert(`x`)</script>\x1b[31mred\x1b[0m",
                "limitations": [],
                "recommendations": [],
                "evidence": {},
            }
        ],
    }
    markdown = render_markdown(malicious)
    assert "<script>" not in markdown and "\x1b" not in markdown
    assert "\\`x\\`" in markdown
    with pytest.raises(ValueError):
        render_json({"content": "x" * (2 * 1024 * 1024 + 1)})
    huge_markdown = {
        "run_id": "run-1",
        "answers": [
            {
                "question_id": "run_overview",
                "answer_summary": "x" * (1024 * 1024 + 1),
                "limitations": [],
                "recommendations": [],
                "evidence": {},
            }
        ],
    }
    with pytest.raises(ValueError):
        render_markdown(huge_markdown)
