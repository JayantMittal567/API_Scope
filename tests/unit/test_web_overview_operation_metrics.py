"""Phase 2A correction tests: evidence-based operation metrics (Blocker 1).

Verifies that overview coverage metrics are derived from recorded case evidence,
count unique operations rather than raw rows, keep categories mutually exclusive,
and never fabricate zero coverage when a denominator or evidence is unavailable.

Dispatch evidence is a response status code or the explicit executor dispatch
marker. A correlation ID is assigned before execution and is never dispatch
evidence on its own.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import RunRepository
from apiscope.web.app import DashboardConfig, create_web_app
from apiscope.web.data_loader import get_overview_data
from tests.conftest import AuthenticatedTestClient as TestClient

_SPEC = """
openapi: 3.0.0
info:
  title: Metrics API
  version: 1.0.0
paths:
  /health:
    get:
      operationId: getHealth
      responses:
        "200":
          description: ok
  /items:
    get:
      operationId: listItems
      responses:
        "200":
          description: ok
    post:
      operationId: createItem
      responses:
        "201":
          description: created
  /items/{item_id}:
    delete:
      operationId: deleteItem
      responses:
        "204":
          description: deleted
"""

_SPEC_MUTATIONS_ONLY = """
openapi: 3.0.0
info:
  title: Mutations Only API
  version: 1.0.0
paths:
  /items:
    post:
      operationId: createItem
      responses:
        "201":
          description: created
"""

_SPEC_READONLY_ONLY = """
openapi: 3.0.0
info:
  title: Read Only API
  version: 1.0.0
paths:
  /health:
    get:
      operationId: getHealth
      responses:
        "200":
          description: ok
"""


def _write_spec(tmp_path: Path, content: str = _SPEC) -> Path:
    spec_path = tmp_path / "openapi.yaml"
    spec_path.write_text(content, encoding="utf-8")
    return spec_path


def _case(
    name: str,
    method: str,
    url: str,
    status: CaseStatus,
    *,
    status_code: int | None = None,
    correlation_id: str = "",
    dispatch_attempted: bool | None = None,
    error_message: str | None = None,
    skip_reason: str | None = None,
) -> CaseResult:
    return CaseResult(
        test_name=name,
        module="metrics",
        tags=[],
        status=status,
        verified=status is CaseStatus.PASSED,
        method=method,
        url=url,
        status_code=status_code,
        elapsed_ms=1.0,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        error_message=error_message,
        skip_reason=skip_reason,
        correlation_id=correlation_id,
        dispatch_attempted=dispatch_attempted,
    )


def _run(cases: list[CaseResult], run_id: str = "run-metrics-1") -> RunResult:
    now = datetime.now(UTC)
    return RunResult(
        run_id=run_id,
        environment_name="test",
        started_at=now,
        finished_at=now,
        duration_ms=1.0,
        total_tests=len(cases),
        passed_tests=sum(1 for c in cases if c.status is CaseStatus.PASSED),
        failed_tests=sum(1 for c in cases if c.status is CaseStatus.FAILED),
        error_tests=sum(1 for c in cases if c.status is CaseStatus.ERROR),
        skipped_tests=sum(1 for c in cases if c.status is CaseStatus.SKIPPED),
        results=cases,
    )


def _overview(
    tmp_path: Path,
    cases: list[CaseResult],
    *,
    spec_content: str | None = _SPEC,
    save_run: bool = True,
) -> dict[str, Any]:
    db_path = tmp_path / "metrics.db"
    spec_path = _write_spec(tmp_path, spec_content) if spec_content else None
    with DatabaseManager(db_path) as mgr:
        repo = RunRepository(mgr)
        if save_run:
            repo.save_run(_run(cases))
        return get_overview_data(tmp_path, None, spec_path, repo)


class _StubRepo:
    """Repository stub whose persisted run evidence can be made unavailable."""

    def __init__(
        self,
        runs: list[dict[str, Any]],
        run: RunResult | None = None,
        *,
        raises: bool = False,
        list_raises: bool = False,
    ) -> None:
        self._runs = runs
        self._run = run
        self._raises = raises
        self._list_raises = list_raises

    def list_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        if self._list_raises:
            raise RuntimeError("run history could not be read")
        return list(self._runs)[:limit]

    def get_run(self, run_id: str) -> RunResult | None:
        if self._raises:
            raise RuntimeError(f"persisted run evidence for '{run_id}' is unavailable")
        return self._run


def _stub_overview(tmp_path: Path, repo: _StubRepo) -> dict[str, Any]:
    spec_path = _write_spec(tmp_path)
    return get_overview_data(tmp_path, None, spec_path, repo)


# ---------------------------------------------------------------------------
# Attempted-operation semantics
# ---------------------------------------------------------------------------


def test_executed_readonly_and_mutating_operations_are_attempted(
    tmp_path: Path,
) -> None:
    """PASSED, FAILED, and dispatched ERROR cases count as attempted operations."""
    data = _overview(
        tmp_path,
        [
            _case(
                "health", "GET", "http://t/health", CaseStatus.PASSED, status_code=200
            ),
            _case(
                "create", "POST", "http://t/items", CaseStatus.FAILED, status_code=500
            ),
            _case(
                "delete",
                "DELETE",
                "http://t/items/42",
                CaseStatus.ERROR,
                correlation_id="corr-abc",
                dispatch_attempted=True,
                error_message="transport failure after dispatch",
            ),
        ],
    )

    assert data["coverage_assessed"] is True
    assert data["total_documented"] == 4
    assert data["readonly_total"] == 2
    assert data["mutation_total"] == 2
    assert data["attempted_ops"] == 3
    assert data["attempted_readonly_ops"] == 1
    assert data["attempted_mutation_ops"] == 2
    assert data["passed_ops"] == 1
    assert data["failed_ops"] == 2
    assert data["blocked_ops"] == 0
    assert data["untested_ops"] == 1
    assert data["readonly_pct"] == 50.0
    assert data["mutation_pct"] == 100.0
    assert data["overall_pct"] == 75.0


def test_pre_dispatch_rejection_is_not_attempted(tmp_path: Path) -> None:
    """A target-policy rejection before dispatch must never count as attempted."""
    data = _overview(
        tmp_path,
        [
            _case(
                "create",
                "POST",
                "http://t/items",
                CaseStatus.ERROR,
                correlation_id="corr-pre-dispatch",
                dispatch_attempted=False,
                error_message="Access to blocked host is denied by target access policy.",
            )
        ],
    )

    assert data["attempted_ops"] == 0
    assert data["failed_ops"] == 0
    assert data["untested_ops"] == 4
    assert data["overall_pct"] == 0.0


def test_correlation_id_alone_is_not_dispatch_evidence(tmp_path: Path) -> None:
    """A correlation ID without dispatch evidence proves no request was sent."""
    data = _overview(
        tmp_path,
        [
            _case(
                "create",
                "POST",
                "http://t/items",
                CaseStatus.ERROR,
                correlation_id="corr-trace-only",
                dispatch_attempted=False,
                error_message="required variable missing",
            )
        ],
    )

    assert data["attempted_ops"] == 0
    assert data["untested_ops"] == 4


def test_unknown_dispatch_evidence_is_never_untested_or_blocked(
    tmp_path: Path,
) -> None:
    """An attemptable case without a marker and without a response is unknown."""
    data = _overview(
        tmp_path,
        [
            _case(
                "create",
                "POST",
                "http://t/items",
                CaseStatus.ERROR,
                correlation_id="corr-trace-only",
                error_message="custom executor failure without dispatch marker",
            )
        ],
    )

    assert data["coverage_assessed"] is False
    assert data["dispatch_evidence_complete"] is False
    assert data["unknown_dispatch_ops"] == 1
    assert data["attempted_ops"] is None
    assert data["blocked_ops"] is None
    assert data["untested_ops"] is None
    assert data["overall_pct"] is None
    assert data["issue_summaries"] == []


def test_legacy_persisted_row_without_marker_is_unknown(tmp_path: Path) -> None:
    """A legacy row read back with NULL evidence must not be reported as untested."""
    db_path = tmp_path / "legacy_metrics.db"
    spec_path = _write_spec(tmp_path)
    with DatabaseManager(db_path) as mgr:
        repo = RunRepository(mgr)
        repo.save_run(
            _run(
                [
                    _case(
                        "create",
                        "POST",
                        "http://t/items",
                        CaseStatus.ERROR,
                        error_message="legacy row without dispatch evidence",
                    )
                ]
            )
        )
        data = get_overview_data(tmp_path, None, spec_path, repo)

    assert data["coverage_assessed"] is False
    assert data["dispatch_evidence_complete"] is False
    assert data["unknown_dispatch_ops"] == 1
    assert data["untested_ops"] is None


def test_unknown_evidence_does_not_hide_known_attempted_operation(
    tmp_path: Path,
) -> None:
    """Known dispatch evidence for an operation wins over an unknown sibling case."""
    data = _overview(
        tmp_path,
        [
            _case(
                "create-known",
                "POST",
                "http://t/items",
                CaseStatus.FAILED,
                status_code=500,
            ),
            _case(
                "create-unknown",
                "POST",
                "http://t/items",
                CaseStatus.ERROR,
                error_message="custom executor failure without dispatch marker",
            ),
        ],
    )

    assert data["coverage_assessed"] is True
    assert data["dispatch_evidence_complete"] is True
    assert data["unknown_dispatch_ops"] == 0
    assert data["attempted_ops"] == 1
    assert data["failed_ops"] == 1


def test_transport_failure_after_dispatch_is_attempted(tmp_path: Path) -> None:
    """A genuine network attempt without a response still counts as attempted."""
    data = _overview(
        tmp_path,
        [
            _case(
                "health",
                "GET",
                "http://t/health",
                CaseStatus.ERROR,
                correlation_id="corr-network",
                dispatch_attempted=True,
                error_message="Network error executing HTTP GET",
            )
        ],
    )

    assert data["attempted_ops"] == 1
    assert data["attempted_readonly_ops"] == 1
    assert data["failed_ops"] == 1
    assert data["readonly_pct"] == 50.0


def test_blocked_operation_without_executed_case_is_blocked(tmp_path: Path) -> None:
    """Observed BLOCKED evidence with no executed case marks the operation blocked."""
    data = _overview(
        tmp_path,
        [
            _case(
                "create",
                "POST",
                "http://t/items",
                CaseStatus.BLOCKED,
                error_message="mutation not authorized",
            )
        ],
    )

    assert data["attempted_ops"] == 0
    assert data["blocked_ops"] == 1
    assert data["untested_ops"] == 3
    assert data["overall_pct"] == 0.0


def test_skipped_operation_stays_untested_and_is_not_blocked(tmp_path: Path) -> None:
    """A merely SKIPPED operation must remain untested, never blocked."""
    data = _overview(
        tmp_path,
        [
            _case(
                "health",
                "GET",
                "http://t/health",
                CaseStatus.SKIPPED,
                skip_reason="missing variable",
            )
        ],
    )

    assert data["attempted_ops"] == 0
    assert data["blocked_ops"] == 0
    assert data["untested_ops"] == 4


def test_blocked_evidence_with_executed_case_is_not_blocked(tmp_path: Path) -> None:
    """An operation with both BLOCKED and executed evidence counts as attempted."""
    data = _overview(
        tmp_path,
        [
            _case(
                "create-blocked",
                "POST",
                "http://t/items",
                CaseStatus.BLOCKED,
                error_message="mutation not authorized",
            ),
            _case(
                "create-executed",
                "POST",
                "http://t/items",
                CaseStatus.PASSED,
                status_code=201,
            ),
        ],
    )

    assert data["attempted_ops"] == 1
    assert data["blocked_ops"] == 0
    assert data["untested_ops"] == 3
    assert data["mutation_pct"] == 50.0


def test_multiple_cases_for_one_operation_do_not_inflate_coverage(
    tmp_path: Path,
) -> None:
    """Several scenarios for the same operation count once; percentages stay <= 100."""
    data = _overview(
        tmp_path,
        [
            _case(
                "health-1", "GET", "http://t/health", CaseStatus.PASSED, status_code=200
            ),
            _case(
                "health-2",
                "GET",
                "http://t/health?verbose=true",
                CaseStatus.PASSED,
                status_code=200,
            ),
            _case(
                "health-3",
                "GET",
                "http://t/health/",
                CaseStatus.FAILED,
                status_code=503,
            ),
            _case(
                "items-1", "GET", "http://t/items", CaseStatus.PASSED, status_code=200
            ),
            _case(
                "items-2",
                "GET",
                "http://t/items?page=2",
                CaseStatus.PASSED,
                status_code=200,
            ),
        ],
    )

    assert data["attempted_ops"] == 2
    assert data["attempted_readonly_ops"] == 2
    assert data["readonly_pct"] == 100.0
    assert data["overall_pct"] == 50.0
    assert data["untested_ops"] == 2
    for key in ("readonly_pct", "mutation_pct", "overall_pct"):
        assert data[key] is not None
        assert 0.0 <= data[key] <= 100.0


def test_templated_operation_resolves_to_single_documented_operation(
    tmp_path: Path,
) -> None:
    """Concrete paths map onto their documented path template exactly once."""
    data = _overview(
        tmp_path,
        [
            _case(
                "delete-1",
                "DELETE",
                "http://t/items/1",
                CaseStatus.PASSED,
                status_code=204,
            ),
            _case(
                "delete-2",
                "DELETE",
                "http://t/items/2",
                CaseStatus.PASSED,
                status_code=204,
            ),
        ],
    )

    assert data["attempted_ops"] == 1
    assert data["attempted_mutation_ops"] == 1
    assert data["mutation_pct"] == 50.0


def test_unmapped_attempted_case_is_excluded_from_denominators(
    tmp_path: Path,
) -> None:
    """Attempted cases outside the documented contract are reported separately."""
    data = _overview(
        tmp_path,
        [
            _case(
                "undocumented",
                "GET",
                "http://t/undocumented",
                CaseStatus.PASSED,
                status_code=200,
            )
        ],
    )

    assert data["unmapped_attempted_ops"] == 1
    assert data["attempted_ops"] == 0
    assert data["untested_ops"] == 4
    assert data["overall_pct"] == 0.0


# ---------------------------------------------------------------------------
# CLEANUP_FAILED classification
# ---------------------------------------------------------------------------


def test_dispatched_cleanup_failure_counts_as_attempted(tmp_path: Path) -> None:
    """A cleanup operation dispatched and then failed must count as attempted."""
    data = _overview(
        tmp_path,
        [
            _case(
                "cleanup-delete",
                "DELETE",
                "http://t/items/42",
                CaseStatus.CLEANUP_FAILED,
                dispatch_attempted=True,
                error_message="Network error executing HTTP DELETE",
            )
        ],
    )

    assert data["attempted_ops"] == 1
    assert data["attempted_mutation_ops"] == 1
    assert data["failed_ops"] == 1
    assert data["untested_ops"] == 3


def test_cleanup_failure_before_dispatch_is_not_attempted(tmp_path: Path) -> None:
    """A cleanup operation that failed before dispatch must not count."""
    data = _overview(
        tmp_path,
        [
            _case(
                "cleanup-delete",
                "DELETE",
                "http://t/items/42",
                CaseStatus.CLEANUP_FAILED,
                dispatch_attempted=False,
                error_message="mutation not authorized",
            )
        ],
    )

    assert data["attempted_ops"] == 0
    assert data["failed_ops"] == 0
    assert data["untested_ops"] == 4


def test_cleanup_failure_with_response_counts_as_attempted(tmp_path: Path) -> None:
    """A cleanup response with an unexpected status proves the request was sent."""
    data = _overview(
        tmp_path,
        [
            _case(
                "cleanup-delete",
                "DELETE",
                "http://t/items/42",
                CaseStatus.CLEANUP_FAILED,
                status_code=500,
                error_message="Cleanup DELETE returned unexpected status 500",
            )
        ],
    )

    assert data["attempted_ops"] == 1
    assert data["failed_ops"] == 1


# ---------------------------------------------------------------------------
# Denominators and evidence availability
# ---------------------------------------------------------------------------


def test_zero_readonly_denominator_reports_unavailable_not_zero(
    tmp_path: Path,
) -> None:
    """A category with no documented operations reports None instead of 0%."""
    data = _overview(
        tmp_path,
        [_case("create", "POST", "http://t/items", CaseStatus.PASSED, status_code=201)],
        spec_content=_SPEC_MUTATIONS_ONLY,
    )

    assert data["readonly_total"] == 0
    assert data["readonly_pct"] is None
    assert data["mutation_pct"] == 100.0
    assert data["overall_pct"] == 100.0


def test_without_configured_spec_coverage_is_not_assessed(tmp_path: Path) -> None:
    """Without a configured specification no coverage denominator may be invented."""
    data = _overview(
        tmp_path,
        [_case("health", "GET", "http://t/health", CaseStatus.PASSED, status_code=200)],
        spec_content=None,
    )

    assert data["coverage_assessed"] is False
    assert data["untested_ops"] is None
    assert data["readonly_pct"] is None
    assert data["mutation_pct"] is None
    assert data["overall_pct"] is None
    assert data["attempted_ops"] == 1


def test_no_recorded_run_leaves_every_operation_untested(tmp_path: Path) -> None:
    """A configured specification with no run reports every operation untested."""
    data = _overview(tmp_path, [], save_run=False)

    assert data["has_run"] is False
    assert data["evidence_available"] is True
    assert data["coverage_assessed"] is True
    assert data["attempted_ops"] == 0
    assert data["blocked_ops"] == 0
    assert data["untested_ops"] == 4
    assert data["overall_pct"] == 0.0


def test_retrieved_run_with_zero_cases_reports_empty_run(tmp_path: Path) -> None:
    """A successfully retrieved run with no case results is reported accurately."""
    data = _overview(tmp_path, [])

    assert data["has_run"] is True
    assert data["evidence_available"] is True
    assert data["coverage_assessed"] is True
    assert data["attempted_ops"] == 0
    assert data["blocked_ops"] == 0
    assert data["untested_ops"] == 4


def test_successful_empty_history_is_genuinely_no_runs(tmp_path: Path) -> None:
    """A successfully retrieved empty history still reports every operation untested."""
    repo = _StubRepo([])
    data = _stub_overview(tmp_path, repo)

    assert data["run_history_available"] is True
    assert data["evidence_available"] is True
    assert data["has_run"] is False
    assert data["data_state"] == "no_run"
    assert data["coverage_assessed"] is True
    assert data["attempted_ops"] == 0
    assert data["untested_ops"] == 4
    assert data["overall_pct"] == 0.0


def test_list_runs_failure_is_not_an_empty_history(tmp_path: Path) -> None:
    """A failing history read must never present a no-run state or zero coverage."""
    repo = _StubRepo([], list_raises=True)
    data = _stub_overview(tmp_path, repo)

    assert data["run_history_available"] is False
    assert data["evidence_available"] is False
    assert data["coverage_assessed"] is False
    assert data["data_state"] == "history_unavailable"
    assert data["attempted_ops"] is None
    assert data["blocked_ops"] is None
    assert data["passed_ops"] is None
    assert data["failed_ops"] is None
    assert data["untested_ops"] is None
    assert data["readonly_pct"] is None
    assert data["mutation_pct"] is None
    assert data["overall_pct"] is None
    assert data["issue_summaries"] == []


def test_unavailable_run_evidence_is_not_assessed(tmp_path: Path) -> None:
    """A recorded run whose evidence cannot be retrieved must not show zero coverage."""
    repo = _StubRepo([{"run_id": "run-broken-1"}], run=None, raises=True)
    data = _stub_overview(tmp_path, repo)

    assert data["has_run"] is True
    assert data["evidence_available"] is False
    assert data["coverage_assessed"] is False
    assert data["attempted_ops"] is None
    assert data["blocked_ops"] is None
    assert data["passed_ops"] is None
    assert data["failed_ops"] is None
    assert data["untested_ops"] is None
    assert data["readonly_pct"] is None
    assert data["mutation_pct"] is None
    assert data["overall_pct"] is None
    assert data["issue_summaries"] == []


def test_missing_run_result_is_not_assessed(tmp_path: Path) -> None:
    """A recorded run whose persisted result is absent must not show zero coverage."""
    repo = _StubRepo([{"run_id": "run-missing-1"}], run=None)
    data = _stub_overview(tmp_path, repo)

    assert data["evidence_available"] is False
    assert data["coverage_assessed"] is False
    assert data["attempted_ops"] is None
    assert data["untested_ops"] is None
    assert data["overall_pct"] is None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _render_overview(tmp_path: Path, spec_content: str) -> str:
    db_path = tmp_path / "render.db"
    spec_path = _write_spec(tmp_path, spec_content)
    with DatabaseManager(db_path) as mgr:
        RunRepository(mgr).save_run(
            _run(
                [
                    _case(
                        "health",
                        "GET",
                        "http://t/health",
                        CaseStatus.PASSED,
                        status_code=200,
                    )
                ]
            )
        )
    cfg = DashboardConfig(
        db_path=db_path,
        base_dir=tmp_path,
        output_dir=tmp_path / "artifacts",
        spec_path=spec_path,
    )
    client = TestClient(create_web_app(cfg))
    response = client.get("/")
    assert response.status_code == 200
    return response.text


def test_mutations_only_spec_renders_not_assessed_readonly_metric(
    tmp_path: Path,
) -> None:
    """A zero-denominator category renders Not assessed instead of 0 / 0."""
    html = _render_overview(tmp_path, _SPEC_MUTATIONS_ONLY)

    assert "Read-Only Operations (Not assessed)" in html
    assert "0 / 0" not in html
    assert "Mutating Operations (0 / 1)" in html


def test_readonly_only_spec_renders_not_assessed_mutating_metric(
    tmp_path: Path,
) -> None:
    """A zero-denominator category renders Not assessed instead of 0 / 0."""
    html = _render_overview(tmp_path, _SPEC_READONLY_ONLY)

    assert "Mutating Operations (Not assessed)" in html
    assert "0 / 0" not in html
    assert "Read-Only Operations (1 / 1)" in html
