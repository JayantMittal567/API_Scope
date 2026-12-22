"""Authenticated, read-only run comparison and operation coverage APIs."""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)
from starlette.concurrency import run_in_threadpool

from apiscope.analysis.analysis_context import load_analysis_context
from apiscope.analysis.assistant_service import (
    OPTIONAL_SELECTORS,
    QUESTIONS,
    REQUIRED_SELECTORS,
    answer,
)
from apiscope.analysis.coverage_service import CoverageAnalysisService
from apiscope.analysis.deep_advisor import AdvisorConfig, deep_analyze
from apiscope.analysis.quality_gate import GatePolicy, evaluate_quality_gate
from apiscope.analysis.run_comparison import RunComparisonService
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobRepository, RunRepository
from apiscope.reports.analysis_export import (
    analysis_document,
    render_json,
    render_markdown,
)


class DeepAnalyzeRequest(BaseModel):
    question_id: StrictStr = Field(min_length=1, max_length=64)
    run_id: StrictStr = Field(min_length=1, max_length=128)
    baseline_run_id: StrictStr | None = Field(default=None, max_length=128)
    spec_path: StrictStr | None = Field(default=None, max_length=240)
    module: StrictStr | None = Field(default=None, max_length=200)
    mutation_report_id: StrictStr | None = Field(default=None, max_length=128)
    require_baseline: StrictBool = False
    allow_blocked: StrictBool = False
    max_unverified_passes: StrictInt = Field(default=0, ge=0, le=1_000_000)
    max_regressions: StrictInt = Field(default=0, ge=0, le=1_000_000)
    min_verified_coverage_pct: StrictInt | StrictFloat | None = Field(
        default=None, ge=0, le=100
    )
    min_oracle_kill_score: StrictInt | StrictFloat | None = Field(
        default=None, ge=0, le=100
    )
    model_config = ConfigDict(extra="forbid", strict=True)

    __test__ = False


def create_analysis_router(
    config: Any,
    advisor_config: AdvisorConfig | None = None,
    *,
    api_prefix: str = "/api",
    resolve_context: Callable[[Request], tuple[Path, Path]] | None = None,
    on_post: Callable[[Request], None] | None = None,
) -> APIRouter:
    router = APIRouter()
    base_prefix = api_prefix.rstrip("/")

    def targets(request: Request) -> tuple[Path, Path]:
        if resolve_context is not None:
            root_path, db_path = resolve_context(request)
            return root_path.resolve(), Path(db_path)
        return Path(config.base_dir).resolve(), Path(config.db_path)

    @router.get(f"{base_prefix}/runs")
    def list_runs(
        request: Request,
        response: Response,
        limit: int = Query(default=50, ge=1, le=100),
    ):
        _, db_path = targets(request)
        try:
            db = DatabaseManager(db_path, read_only=True)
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

    @router.get(f"{base_prefix}/runs/compare")
    def compare_runs(
        request: Request,
        response: Response,
        baseline_run_id: str = Query(min_length=1, max_length=128),
        current_run_id: str = Query(min_length=1, max_length=128),
    ):
        if baseline_run_id == current_run_id:
            raise HTTPException(422, detail={"code": "same_run_selected"})
        _, db_path = targets(request)
        db = DatabaseManager(db_path, read_only=True)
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

    @router.get(f"{base_prefix}/coverage")
    def coverage(
        request: Request,
        response: Response,
        run_id: str = Query(min_length=1, max_length=128),
        spec_path: str | None = Query(default=None, max_length=240),
        module: str | None = Query(default=None, max_length=200),
    ):
        root, db_path = targets(request)
        db = DatabaseManager(db_path, read_only=True)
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

    def context(
        request: Request,
        run_id: str,
        baseline_run_id: str | None,
        spec_path: str | None,
        module: str | None,
        mutation_report_id: str | None,
    ):
        root, db_path = targets(request)
        try:
            return load_analysis_context(
                db_path,
                root,
                run_id,
                baseline_run_id=baseline_run_id,
                spec_path=spec_path,
                module=module,
                mutation_report_id=mutation_report_id,
            )
        except LookupError as exc:
            raise HTTPException(404, detail={"code": str(exc)}) from None
        except ValueError as exc:
            code = str(exc)
            if code == "analysis_limit_exceeded":
                raise HTTPException(413, detail={"code": code}) from None
            allowed = {
                "invalid_selector",
                "same_run_selected",
                "mutation_report_run_mismatch",
                "invalid_workspace_reference",
            }
            if code in allowed:
                raise HTTPException(422, detail={"code": code}) from None
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None

    @router.get(f"{base_prefix}/assistant/questions")
    def assistant_questions(request: Request, response: Response):
        targets(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return {
            "questions": [
                {
                    "question_id": key,
                    "label": label,
                    "required_selectors": REQUIRED_SELECTORS.get(key, ["run_id"]),
                    "optional_selectors": OPTIONAL_SELECTORS,
                }
                for key, label in QUESTIONS
            ]
        }

    @router.get(f"{base_prefix}/assistant/answer")
    def assistant_answer(
        request: Request,
        response: Response,
        run_id: str = Query(min_length=1, max_length=128),
        question_id: str = Query(min_length=1, max_length=64),
        baseline_run_id: str | None = Query(default=None, max_length=128),
        spec_path: str | None = Query(default=None, max_length=240),
        module: str | None = Query(default=None, max_length=200),
        mutation_report_id: str | None = Query(default=None, max_length=128),
        require_baseline: bool = False,
        allow_blocked: bool = False,
        max_unverified_passes: int = Query(default=0, ge=0, le=1_000_000),
        max_regressions: int = Query(default=0, ge=0, le=1_000_000),
        min_verified_coverage_pct: float | None = Query(default=None, ge=0, le=100),
        min_oracle_kill_score: float | None = Query(default=None, ge=0, le=100),
    ):
        if question_id not in dict(QUESTIONS):
            raise HTTPException(422, detail={"code": "invalid_question"})
        if question_id == "comparison_regressions" and baseline_run_id is None:
            raise HTTPException(422, detail={"code": "baseline_required"})
        if question_id == "coverage_gaps" and spec_path is None:
            raise HTTPException(422, detail={"code": "spec_path_required"})
        try:
            policy = GatePolicy.from_mapping(
                {
                    "require_baseline": require_baseline,
                    "allow_blocked": allow_blocked,
                    "max_unverified_passes": max_unverified_passes,
                    "max_regressions": max_regressions,
                    "min_verified_coverage_pct": min_verified_coverage_pct,
                    "min_oracle_kill_score": min_oracle_kill_score,
                }
            )
            ctx = context(
                request, run_id, baseline_run_id, spec_path, module, mutation_report_id
            )
            result = answer(ctx, question_id, policy)
        except ValueError as exc:
            raise HTTPException(
                422,
                detail={
                    "code": str(exc)
                    if str(exc) == "invalid_policy"
                    else "invalid_question"
                },
            ) from None
        response.headers.update(
            {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        )
        return result

    @router.post(f"{base_prefix}/assistant/deep-analyze")
    async def deep_analysis(
        request: Request, payload: DeepAnalyzeRequest, response: Response
    ):
        targets(request)
        if on_post is not None:
            on_post(request)
        if payload.question_id not in dict(QUESTIONS):
            raise HTTPException(422, detail={"code": "invalid_question"})
        if (
            payload.question_id == "comparison_regressions"
            and payload.baseline_run_id is None
        ):
            raise HTTPException(422, detail={"code": "baseline_required"})
        if payload.question_id == "coverage_gaps" and payload.spec_path is None:
            raise HTTPException(422, detail={"code": "spec_path_required"})
        try:
            policy = GatePolicy.from_mapping(
                {
                    "require_baseline": payload.require_baseline,
                    "allow_blocked": payload.allow_blocked,
                    "max_unverified_passes": payload.max_unverified_passes,
                    "max_regressions": payload.max_regressions,
                    "min_verified_coverage_pct": payload.min_verified_coverage_pct,
                    "min_oracle_kill_score": payload.min_oracle_kill_score,
                }
            )
        except ValueError:
            raise HTTPException(422, detail={"code": "invalid_policy"}) from None

        def analyze_request():
            ctx = context(
                request,
                payload.run_id,
                payload.baseline_run_id,
                payload.spec_path,
                payload.module,
                payload.mutation_report_id,
            )
            deterministic_answer = answer(ctx, payload.question_id, policy)
            return deterministic_answer, deep_analyze(
                ctx, payload.question_id, policy, deterministic_answer, advisor_config
            )

        deterministic, advisory = await run_in_threadpool(analyze_request)
        response.headers.update(
            {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        )
        return {"deterministic_answer": deterministic, "deep_analysis": advisory}

    @router.get(f"{base_prefix}/quality-gate")
    def quality_gate(
        request: Request,
        response: Response,
        run_id: str = Query(min_length=1, max_length=128),
        baseline_run_id: str | None = Query(default=None, max_length=128),
        spec_path: str | None = Query(default=None, max_length=240),
        module: str | None = Query(default=None, max_length=200),
        mutation_report_id: str | None = Query(default=None, max_length=128),
        require_baseline: bool = False,
        allow_blocked: bool = False,
        max_unverified_passes: int = Query(default=0, ge=0, le=1_000_000),
        max_regressions: int = Query(default=0, ge=0, le=1_000_000),
        min_verified_coverage_pct: float | None = Query(default=None, ge=0, le=100),
        min_oracle_kill_score: float | None = Query(default=None, ge=0, le=100),
    ):
        try:
            policy = GatePolicy.from_mapping(
                {
                    "require_baseline": require_baseline,
                    "allow_blocked": allow_blocked,
                    "max_unverified_passes": max_unverified_passes,
                    "max_regressions": max_regressions,
                    "min_verified_coverage_pct": min_verified_coverage_pct,
                    "min_oracle_kill_score": min_oracle_kill_score,
                }
            )
            ctx = context(
                request, run_id, baseline_run_id, spec_path, module, mutation_report_id
            )
            result = evaluate_quality_gate(
                ctx.run,
                policy,
                comparison=ctx.comparison,
                coverage=ctx.coverage,
                mutation=(
                    answer(ctx, "mutation_survivors")["evidence"].get("mutation")
                ),
            )
        except ValueError as exc:
            raise HTTPException(422, detail={"code": str(exc)}) from None
        response.headers.update(
            {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        )
        return result

    @router.get(f"{base_prefix}/analysis/export")
    def analysis_export(
        request: Request,
        response: Response,
        run_id: str = Query(min_length=1, max_length=128),
        format: str = Query(default="json", max_length=16),
        baseline_run_id: str | None = Query(default=None, max_length=128),
        spec_path: str | None = Query(default=None, max_length=240),
        module: str | None = Query(default=None, max_length=200),
        mutation_report_id: str | None = Query(default=None, max_length=128),
        require_baseline: bool = False,
        allow_blocked: bool = False,
        max_unverified_passes: int = Query(default=0, ge=0, le=1_000_000),
        max_regressions: int = Query(default=0, ge=0, le=1_000_000),
        min_verified_coverage_pct: float | None = Query(default=None, ge=0, le=100),
        min_oracle_kill_score: float | None = Query(default=None, ge=0, le=100),
    ):
        if format not in {"json", "markdown"}:
            raise HTTPException(422, detail={"code": "unsupported_format"})
        try:
            policy = GatePolicy.from_mapping(
                {
                    "require_baseline": require_baseline,
                    "allow_blocked": allow_blocked,
                    "max_unverified_passes": max_unverified_passes,
                    "max_regressions": max_regressions,
                    "min_verified_coverage_pct": min_verified_coverage_pct,
                    "min_oracle_kill_score": min_oracle_kill_score,
                }
            )
        except ValueError as exc:
            raise HTTPException(422, detail={"code": str(exc)}) from None
        ctx = context(
            request, run_id, baseline_run_id, spec_path, module, mutation_report_id
        )
        try:
            document = analysis_document(ctx, policy)
            content = (
                render_json(document) if format == "json" else render_markdown(document)
            )
        except ValueError as exc:
            if str(exc) == "export_too_large":
                raise HTTPException(413, detail={"code": "export_too_large"}) from None
            raise HTTPException(503, detail={"code": "analysis_unavailable"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "analysis_unavailable"}) from None
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'attachment; filename="apiscope-analysis.{"json" if format == "json" else "md"}"',
            }
        )
        return Response(
            content,
            media_type="application/json" if format == "json" else "text/markdown",
            headers=dict(response.headers),
        )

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
