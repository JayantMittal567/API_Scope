"""Authenticated, read-only run comparison and operation coverage APIs."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response

from apiscope.analysis.coverage_service import CoverageAnalysisService
from apiscope.analysis.run_comparison import RunComparisonService
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobRepository, RunRepository


def create_analysis_router(config: Any) -> APIRouter:
    router = APIRouter()
    root = Path(config.base_dir).resolve()

    def manager() -> DatabaseManager:
        return DatabaseManager(config.db_path, read_only=True)

    @router.get("/api/runs")
    def list_runs(response: Response, limit: int = Query(default=50, ge=1, le=100)):
        try:
            db = manager()
            try:
                rows = RunRepository(db, initialize=False).list_runs(limit=limit + 1)
            finally:
                db.close()
        except Exception:
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        truncated = len(rows) > limit
        items = rows[:limit]
        response.headers["Cache-Control"] = "no-store"
        return {
            "items": items,
            "returned_count": len(items),
            "limit": limit,
            "truncated": truncated,
        }

    @router.get("/api/runs/compare")
    def compare_runs(
        response: Response,
        baseline_run_id: str = Query(min_length=1, max_length=128),
        current_run_id: str = Query(min_length=1, max_length=128),
    ):
        if baseline_run_id == current_run_id:
            raise HTTPException(422, detail={"code": "same_run_selected"})
        db = manager()
        try:
            repo = RunRepository(db, initialize=False)
            baseline, current = (
                repo.get_run(
                    baseline_run_id, max_cases=10_000, include_assertions=False
                ),
                repo.get_run(
                    current_run_id, max_cases=10_000, include_assertions=False
                ),
            )
        except ValueError as exc:
            if str(exc) == "analysis_limit_exceeded":
                raise HTTPException(
                    413, detail={"code": "analysis_limit_exceeded"}
                ) from None
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        finally:
            db.close()
        if baseline is None or current is None:
            raise HTTPException(404, detail={"code": "run_not_found"})
        try:
            result = RunComparisonService().compare(baseline, current)
        except ValueError as exc:
            if str(exc) == "analysis_limit_exceeded":
                raise HTTPException(
                    413, detail={"code": "analysis_limit_exceeded"}
                ) from None
            raise
        response.headers["Cache-Control"] = "no-store"
        return {"baseline": _summary(baseline), "current": _summary(current), **result}

    @router.get("/api/coverage")
    def coverage(
        response: Response,
        run_id: str = Query(min_length=1, max_length=128),
        spec_path: str | None = Query(default=None, max_length=240),
        module: str | None = Query(default=None, max_length=200),
    ):
        db = manager()
        try:
            runs = RunRepository(db, initialize=False)
            run = runs.get_run(run_id, max_cases=10_000, include_assertions=False)
            if run is None:
                raise HTTPException(404, detail={"code": "run_not_found"})
            reports, report_truncated = JobRepository(
                db, initialize=False
            ).list_mutation_reports_for_run(run_id, 20)
        except HTTPException:
            raise
        except ValueError as exc:
            if str(exc) == "analysis_limit_exceeded":
                raise HTTPException(
                    413, detail={"code": "analysis_limit_exceeded"}
                ) from None
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        finally:
            db.close()
        try:
            result = CoverageAnalysisService(root).analyze(
                run, spec_path, module, reports, report_truncated
            )
        except ValueError as exc:
            if str(exc) == "invalid_workspace_reference":
                raise HTTPException(
                    422, detail={"code": "invalid_workspace_reference"}
                ) from None
            if str(exc) == "analysis_limit_exceeded":
                raise HTTPException(
                    413, detail={"code": "analysis_limit_exceeded"}
                ) from None
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        response.headers["Cache-Control"] = "no-store"
        return result

    return router


def _summary(run: Any) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat(),
        "environment_name": run.environment_name,
        "duration_ms": run.duration_ms
        if isinstance(run.duration_ms, (int, float))
        and math.isfinite(run.duration_ms)
        and run.duration_ms >= 0
        else None,
        "total_tests": run.total_tests,
        "passed_tests": run.passed_tests,
        "failed_tests": run.failed_tests,
        "error_tests": run.error_tests,
        "skipped_tests": run.skipped_tests,
        "blocked_tests": run.blocked_tests,
        "timed_out": run.timed_out,
        "has_warnings": run.has_warnings,
        "source_provenance_available": bool(run.source_fingerprints),
        "environment_provenance_available": run.environment_fingerprint is not None,
        "selection_provenance_available": run.selection_fingerprint is not None,
    }
