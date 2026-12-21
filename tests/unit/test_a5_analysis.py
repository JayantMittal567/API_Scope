import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from apiscope.analysis.coverage_service import (
    CoverageAnalysisService,
    _extract_operations,
    match_operation,
)
from apiscope.analysis.run_comparison import RunComparisonService
from apiscope.core.results import CaseResult, CaseStatus, RunResult


def _case(
    name="get item",
    *,
    status=CaseStatus.PASSED,
    verified=True,
    assertion_passed=True,
    row=None,
    parameter=None,
    elapsed=10.0,
    url="https://api.example.test/items/1",
):
    return CaseResult(
        test_name=name,
        module="items",
        tags=[],
        status=status,
        verified=verified,
        method="GET",
        url=url,
        status_code=200 if status in {CaseStatus.PASSED, CaseStatus.FAILED} else None,
        elapsed_ms=elapsed,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        row_index=row,
        dispatch_attempted=status in {CaseStatus.PASSED, CaseStatus.FAILED},
        assertion_passed=assertion_passed,
        assertion_evaluation_error=False,
        source_ref="tests/items.yaml",
        source_fingerprint="a" * 64,
        parameter_fingerprint=parameter,
    )


def _run(run_id, cases, *, timed_out=False):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return RunResult(
        run_id,
        "test",
        now,
        now,
        1.0,
        len(cases),
        sum(c.status == CaseStatus.PASSED for c in cases),
        sum(c.status == CaseStatus.FAILED for c in cases),
        0,
        0,
        cases,
        timed_out=timed_out,
        environment_fingerprint="e" * 64,
        selection_fingerprint="s" * 64,
    )


def test_a5_comparison_reports_assertion_regression_and_safe_navigation():
    baseline = _run("base", [_case()])
    current = _run(
        "now", [_case(status=CaseStatus.FAILED, assertion_passed=False, elapsed=12.0)]
    )
    report = RunComparisonService().compare(baseline, current)
    assert report["summary"]["regression"] == 1
    item = report["items"][0]
    assert item["reason_codes"] == ["assertion_regression"]
    assert item["navigation"]["baseline"]["case_index"] == 0
    assert item["latency"] is None
    assert report["context"]["secret_values_excluded"] is True


def test_a5_coverage_deduplicates_rows_and_keeps_mixed_presence(tmp_path: Path):
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: Items, version: '1'}\npaths:\n"
        "  /items/{id}:\n    get:\n      responses: {'200': {description: ok}}\n"
        "  /items: {post: {responses: {'201': {description: created}}}}\n",
        encoding="utf-8",
    )
    cases = [
        _case(row=0, parameter="1" * 64),
        _case(
            row=1,
            parameter="2" * 64,
            status=CaseStatus.FAILED,
            assertion_passed=False,
            url="https://api.example.test/items/2",
        ),
    ]
    result = CoverageAnalysisService(tmp_path).analyze(_run("run", cases), "api.yaml")
    assert result["summary"]["documented_operations"] == 2
    assert result["summary"]["presence_counts"]["attempted"] == 1
    assert result["operations"][0]["rollup"] == "failed_or_error"
    assert sum(result["summary"]["rollup_counts"].values()) == 2
    assert result["summary"]["rates"]["attempted"] == 50.0
    assert result["limitations"] == ["spec_not_bound_to_run_history"]


def test_a5_method_aware_coverage_match_and_ambiguity():
    assert match_operation(
        "POST", "https://api.test/items/1", [("GET", "/items/{id}")]
    ) == ("method_not_documented", None)
    assert match_operation(
        "GET", "/x/items", [("GET", "/x/{item}"), ("GET", "/x/{name}")]
    ) == ("ambiguous", None)


def test_a5_parameter_rows_match_by_unique_fingerprint_not_row_order():
    baseline = _run(
        "base",
        [
            _case(row=0, parameter="1" * 64),
            _case(row=1, parameter="2" * 64, url="https://api.example.test/items/2"),
        ],
    )
    current = _run(
        "now",
        [
            _case(row=0, parameter="2" * 64, url="https://api.example.test/items/2"),
            _case(row=1, parameter="1" * 64),
        ],
    )
    report = RunComparisonService().compare(baseline, current)
    by_baseline_row = {
        item["identity"]["row_index_baseline"]: item for item in report["items"]
    }
    assert by_baseline_row[0]["identity"]["row_index_current"] == 1
    assert by_baseline_row[0]["current"]["case_index"] == 1
    assert report["summary"]["unchanged"] == 2


def test_a5_contradictory_dispatch_and_response_is_unknown_evidence():
    case = replace(_case(), dispatch_attempted=False)
    from apiscope.analysis.run_metrics import case_evidence

    evidence = case_evidence(case)
    assert evidence["outcome"] == "unknown"
    assert evidence["uncertain_dispatch"] is True


def test_a5_evidence_rejects_assertionless_failure_extraction_and_predispatch_errors():
    from apiscope.analysis.run_metrics import case_evidence

    assertionless = replace(_case(status=CaseStatus.FAILED), assertion_passed=None)
    extraction = replace(_case(), extraction_errors=["missing variable"])
    predispatch = replace(
        _case(status=CaseStatus.ERROR), status_code=None, dispatch_attempted=False
    )
    assert case_evidence(assertionless)["outcome"] != "assertion_failure"
    assert case_evidence(extraction)["outcome"] == "extraction_failure"
    assert case_evidence(predispatch)["outcome"] == "pre_dispatch_error"


def test_a5_coverage_retains_original_case_index_after_module_filter(tmp_path):
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: T, version: '1'}\npaths:\n"
        "  /items/{id}: {get: {responses: {'200': {description: ok}}}}\n",
        encoding="utf-8",
    )
    other = replace(_case(), module="other", url="https://api.example.test/else")
    wanted = replace(_case(), module="items", row_index=0)
    result = CoverageAnalysisService(tmp_path).analyze(
        _run("r", [other, wanted]), "api.yaml", "items"
    )
    assert result["operations"][0]["case_references"][0]["case_index"] == 1
    assert result["operations"][0]["case_references"][0]["row_index"] == 0
    assert (
        result["operations"][0]["case_references"][0]["case_index"]
        != result["operations"][0]["case_references"][0]["row_index"]
    )
    assert result["summary"]["rollups_available"] is False
    assert all(value is None for value in result["summary"]["rollup_counts"].values())


def test_a5_unavailable_spec_has_consistent_nullable_summary(tmp_path):
    service = CoverageAnalysisService(tmp_path)
    result = service.analyze(_run("r", [_case()]), None)
    assert result["summary"]["untested_operations"] is None
    invalid = service.analyze(_run("r", [_case()]), "missing.yaml")
    assert invalid["summary"]["untested_operations"] is None
    assert invalid["summary"]["rates"]["attempted"] is None


def test_a5_parameter_identity_plain_and_parameterized_are_independent():
    baseline = _run("b", [_case(), _case(row=0, parameter="1" * 64)])
    current = _run("c", [_case(), _case(row=0, parameter="1" * 64)])
    result = RunComparisonService().compare(baseline, current)
    assert result["summary"]["unchanged"] == 2


def test_a5_duplicate_parameter_fingerprints_never_pair_confidently():
    baseline = _run(
        "b", [_case(row=0, parameter="1" * 64), _case(row=1, parameter="1" * 64)]
    )
    current = _run("c", [_case(row=0, parameter="1" * 64)])
    result = RunComparisonService().compare(baseline, current)
    assert result["summary"]["unchanged"] == 0
    assert all(item["category"] == "incomparable" for item in result["items"])


def test_a5_latency_groups_compatible_parameter_samples():
    baseline = _run(
        "b", [_case(row=i, parameter=f"{i:064x}", elapsed=10.0) for i in range(5)]
    )
    current = _run(
        "c",
        [
            _case(
                row=i,
                parameter=f"{i:064x}",
                elapsed=40.0,
                url=f"https://api.example.test/items/{i}",
            )
            for i in range(5)
        ],
    )
    result = RunComparisonService().compare(baseline, current)
    assert result["latency_drift"]["statistical_regressions"] == 1
    assert result["latency_drift"]["groups"][0]["identity"] == {
        "test_name": "get item",
        "module": "items",
        "source_ref": "tests/items.yaml",
    }
    serialized = json.dumps(result)
    for fingerprint in ("a" * 64, "e" * 64, *[f"{i:064x}" for i in range(5)]):
        assert fingerprint not in serialized
    zero_base = _run(
        "zero-base",
        [_case(row=i, parameter=f"{i:064x}", elapsed=0.0) for i in range(5)],
    )
    positive = _run(
        "positive",
        [
            _case(
                row=i,
                parameter=f"{i:064x}",
                elapsed=50.0,
                url=f"https://api.example.test/items/{i}",
            )
            for i in range(5)
        ],
    )
    zero_report = RunComparisonService().compare(zero_base, positive)
    group_analysis = zero_report["latency_drift"]["groups"][0]["analysis"]
    assert group_analysis["summary_metrics"]["regressions_count"] == 0
    assert group_analysis["summary_metrics"]["insufficient_data_count"] == 1
    assert zero_report["items"][0]["latency"]["relative_change_pct"] is None


def test_a5_openapi_operation_reference_budget_is_aggregate_and_bounded():
    document = {
        "openapi": "3.1.0",
        "info": {"title": "T", "version": "1"},
        "paths": {
            f"/items/{i}": {"$ref": "#/components/pathItems/Item"} for i in range(3)
        },
        "components": {
            "pathItems": {
                "Item": {"get": {"responses": {"200": {"description": "ok"}}}}
            }
        },
    }
    with pytest.raises(ValueError, match="budget"):
        _extract_operations(document, expansion_work_limit=5)


def test_a5_latency_aggregate_includes_regressions_after_detail_cap():
    baseline_cases, current_cases = [], []
    for index in range(1001):
        name = f"case {index:04d}"
        for row in range(5):
            fp = f"{index:032x}{row:032x}"
            baseline_cases.append(_case(name, row=row, parameter=fp, elapsed=10.0))
            current_cases.append(
                _case(
                    name,
                    row=row,
                    parameter=fp,
                    elapsed=50.0 if index == 1000 else 10.0,
                    url=f"https://api.example.test/items/{index}/{row}",
                )
            )
    result = RunComparisonService().compare(
        _run("base", baseline_cases), _run("current", current_cases)
    )
    latency = result["latency_drift"]
    assert latency["total_groups"] == 1001
    assert latency["truncated"] is True
    assert len(latency["groups"]) == 1000
    assert latency["statistical_regressions"] == 1


def test_a5_policy_and_blocked_failure_evidence_cannot_regress():
    blocked_failure = replace(
        _case(status=CaseStatus.BLOCKED, verified=False, assertion_passed=False),
        policy_blocked=True,
        dispatch_attempted=False,
        status_code=None,
    )
    result = RunComparisonService().compare(
        _run("base", [_case()]), _run("current", [blocked_failure])
    )
    assert result["summary"]["regression"] == 0
    assert result["items"][0]["current"]["outcome"] == "blocked"


def test_a5_coverage_keeps_failure_classes_and_rejects_invalid_pass(tmp_path):
    from apiscope.analysis.run_metrics import case_evidence

    routes = ["/blocked", "/skipped", "/extract", "/pre", "/unverified", "/bad"]
    paths = "\n".join(
        f"  {path}: {{get: {{responses: {{'200': {{description: ok}}}}}}}}"
        for path in routes
    )
    (tmp_path / "api.yaml").write_text(
        f"openapi: 3.0.0\ninfo: {{title: T, version: '1'}}\npaths:\n{paths}\n",
        encoding="utf-8",
    )
    blocked = replace(
        _case(status=CaseStatus.BLOCKED, verified=False, assertion_passed=False),
        url="https://api.example.test/blocked",
        status_code=None,
        dispatch_attempted=False,
        policy_blocked=True,
    )
    skipped = replace(
        _case(status=CaseStatus.SKIPPED, verified=False, assertion_passed=False),
        url="https://api.example.test/skipped",
        status_code=None,
        dispatch_attempted=False,
    )
    extracted = replace(
        _case(status=CaseStatus.FAILED, assertion_passed=False),
        url="https://api.example.test/extract",
        extraction_errors=["missing value"],
    )
    pre = replace(
        _case(status=CaseStatus.ERROR, verified=False, assertion_passed=None),
        url="https://api.example.test/pre",
        status_code=None,
        dispatch_attempted=False,
    )
    unverified = replace(
        _case(status=CaseStatus.FAILED, verified=False, assertion_passed=None),
        url="https://api.example.test/unverified",
    )
    invalid_pass = replace(_case(), url="https://api.example.test/bad", status_code=99)
    cases = [blocked, skipped, extracted, pre, unverified, invalid_pass]
    assert [case_evidence(c)["outcome"] for c in cases] == [
        "blocked",
        "skipped",
        "extraction_failure",
        "pre_dispatch_error",
        "unverified_failure",
        "unknown",
    ]
    result = CoverageAnalysisService(tmp_path).analyze(_run("run", cases), "api.yaml")
    presence = result["summary"]["presence_counts"]
    assert presence["passed"] == 0
    assert presence["extraction_failed"] == 1
    assert presence["pre_dispatch_error"] == 1
    assert presence["unverified_failure"] == 1
    assert result["summary"]["rollup_counts"]["failed_or_error"] == 3


def test_a5_comparison_caps_details_but_counts_entire_scope():
    baseline = _run(
        "b",
        [
            _case(name=f"case {i}", url=f"https://api.example.test/items/{i}")
            for i in range(1001)
        ],
    )
    current = _run(
        "c",
        [
            _case(name=f"case {i}", url=f"https://api.example.test/items/{i}")
            for i in range(1001)
        ],
    )
    report = RunComparisonService().compare(baseline, current)
    assert len(report["items"]) == 1000
    assert report["total_items"] == 1001
    assert report["truncated"] is True
    assert report["summary"]["unchanged"] == 1001
