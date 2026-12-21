"""Read-only evidence loading shared by quality gates and assistant answers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apiscope.analysis.coverage_service import CoverageAnalysisService
from apiscope.analysis.run_comparison import RunComparisonService
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobRepository, RunRepository


@dataclass
class AnalysisContext:
    run: Any
    baseline: Any = None
    comparison: dict[str, Any] | None = None
    coverage: dict[str, Any] | None = None
    mutation_record: Any = None
    mutation_selection_status: str = "not_requested"
    available_mutation_report_ids: list[str] | None = None
    corrupt_mutation_report_ids: list[str] | None = None
    mutation_listing_truncated: bool = False


def load_analysis_context(
    db_path: str | Path,
    workspace_root: str | Path,
    run_id: str,
    *,
    baseline_run_id: str | None = None,
    spec_path: str | None = None,
    module: str | None = None,
    mutation_report_id: str | None = None,
) -> AnalysisContext:
    id_pattern = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
    if not isinstance(run_id, str) or not id_pattern.fullmatch(run_id):
        raise ValueError("invalid_selector")
    for selector in (baseline_run_id, mutation_report_id):
        if selector is not None and (
            not isinstance(selector, str) or not id_pattern.fullmatch(selector)
        ):
            raise ValueError("invalid_selector")
    for selector in (spec_path, module):
        if selector is not None and (
            not isinstance(selector, str) or not selector.strip()
        ):
            raise ValueError("invalid_selector")
    if baseline_run_id is not None and baseline_run_id == run_id:
        raise ValueError("same_run_selected")
    db = DatabaseManager(db_path, read_only=True)
    try:
        runs = RunRepository(db, initialize=False)
        run = runs.get_run(run_id, max_cases=10_000, include_assertions=False)
        if run is None:
            raise LookupError("run_not_found")
        context = AnalysisContext(run)
        if baseline_run_id:
            baseline = runs.get_run(
                baseline_run_id, max_cases=10_000, include_assertions=False
            )
            if baseline is None:
                raise LookupError("baseline_run_not_found")
            context.baseline = baseline
            context.comparison = RunComparisonService().compare(baseline, run)

        jobs = JobRepository(db, initialize=False)
        reports: list[Any] | None = None
        truncated = False
        if spec_path or not mutation_report_id:
            reports, truncated = jobs.list_mutation_reports_for_run(run_id, 20)
            context.available_mutation_report_ids = [
                item.report_id if not isinstance(item, dict) else item["report_id"]
                for item in reports[:20]
                if isinstance(
                    item.report_id
                    if not isinstance(item, dict)
                    else item.get("report_id"),
                    str,
                )
                and id_pattern.fullmatch(
                    item.report_id
                    if not isinstance(item, dict)
                    else item.get("report_id", "")
                )
            ]
            context.corrupt_mutation_report_ids = [
                item["report_id"]
                for item in reports
                if isinstance(item, dict)
                and isinstance(item.get("report_id"), str)
                and id_pattern.fullmatch(item["report_id"])
            ]
            context.mutation_listing_truncated = truncated
        if spec_path:
            context.coverage = CoverageAnalysisService(Path(workspace_root)).analyze(
                run, spec_path, module, reports, truncated
            )
        if mutation_report_id:
            record = jobs.get_mutation_report(mutation_report_id)
            if record is None:
                raise LookupError("mutation_report_not_found")
            if record.run_id != run_id:
                raise ValueError("mutation_report_run_mismatch")
            context.mutation_record = record
            context.mutation_selection_status = "selected"
        else:
            records = reports or []
            valid = [record for record in records if not isinstance(record, dict)]
            if truncated:
                context.mutation_selection_status = "truncated"
            elif not records:
                context.mutation_selection_status = "missing"
            elif len(records) > 1:
                context.mutation_selection_status = "ambiguous"
            elif len(valid) == 1:
                context.mutation_record = valid[0]
                context.mutation_selection_status = "selected"
            else:
                context.mutation_selection_status = "corrupt"
        return context
    finally:
        db.close()
