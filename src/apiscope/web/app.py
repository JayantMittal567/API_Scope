"""FastAPI application factory and route definitions for ApiScope Web Dashboard.

Covers: FR-46, FR-47, FR-48, NFR-02, NFR-03, NFR-04, NFR-06.
Task 27: Professional Dashboard, Guided Project Analysis & Evidence-Driven UX.
"""

from __future__ import annotations

import html
import json
import math
import os
import secrets
import sqlite3
import sys
import urllib.parse
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from apiscope.analysis.deep_advisor import load_config as load_advisor_config
from apiscope.analysis.health_models import ModuleHealthReport
from apiscope.analysis.health_service import HealthService
from apiscope.analysis.silent_failure_service import (
    SilentFailureReport,
    SilentFailureService,
    load_app_log,
)
from apiscope.analysis.zombie_service import (
    ZombieReport,
    ZombieService,
    load_access_log,
)
from apiscope.core.config import AppConfig
from apiscope.core.config import load_config as load_app_config
from apiscope.core.exceptions import (
    ApiScopeError,
    ConfigurationError,
    DefinitionError,
    ExecutionSafetyError,
    PathTraversalError,
)
from apiscope.core.logging_config import get_logger, redact_sensitive_text
from apiscope.core.results import RunResult
from apiscope.core.run_service import RunService
from apiscope.core.safety import authorize_execution_policy
from apiscope.core.suite_loader import load_suite_safely as _load_suite_safely
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    MalformedApprovalRecordError,
    PlanningApprovalRepository,
    RunRepository,
    SessionRepository,
    check_database_readiness,
    initialize_database,
)
from apiscope.definitions.collection import (
    validate_safe_path,
)
from apiscope.definitions.environment import load_environment
from apiscope.generators.ai_generator import AiGeneratorService, LLMConfig
from apiscope.generators.openapi_importer import OpenAPISpec, load_openapi_spec
from apiscope.orchestration.models import GuidedWorkflowOptions
from apiscope.orchestration.service import GuidedWorkflowService
from apiscope.planning.approval_service import (
    ApprovalError,
    ApprovalStorageError,
    PlanningApprovalService,
    StalePlanError,
)
from apiscope.planning.service import TestPlanningService
from apiscope.reports.report_service import ReportFormat, ReportService
from apiscope.web.analysis_api import create_analysis_router
from apiscope.web.auth import (
    SESSION_COOKIE,
    hash_password,
    is_loopback_host,
    session_times,
    token_hash,
    verify_password,
)
from apiscope.web.data_loader import (
    find_artifact_path,
    get_execution_data,
    get_guided_data,
    get_intelligence_data,
    get_overview_data,
    get_planning_data,
    get_trust_data,
    resolve_planning_plan_path,
)
from apiscope.web.jobs import create_jobs_router
from apiscope.web.manual_lab import create_manual_lab_router
from apiscope.web.middleware import CsrfAuthMiddleware
from apiscope.web.security import (
    generate_login_csrf_tokens,
    generate_session_csrf_token,
    resolve_csrf_secret,
    sanitize_display_context,
    validate_artifact_filename,
)
from apiscope.web.suite_workspace import create_suite_router
from apiscope.web.templates import create_jinja_environment

logger = get_logger("web")


def _safe_next(value: str) -> str:
    """Accept only local absolute paths, rejecting protocol-relative redirects."""
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    return urllib.parse.urlunsplit(
        ("", "", parsed.path or "/", parsed.query, parsed.fragment)
    )


@dataclass(frozen=True)
class DashboardConfig:
    """Configuration parameters for the ApiScope Web Dashboard."""

    db_path: Path = Path(".apiscope/history.db")
    base_dir: Path = Path(".")
    spec_path: Path | None = None
    access_log_path: Path | None = None
    app_log_path: Path | None = None
    health_probe_path: Path | None = None
    baseline_p95_ms: float | None = None
    # Task 27 additions:
    repo_path: Path | None = None
    output_dir: Path = Path(".apiscope")
    ai_api_key: str | None = None
    target_origin: str | None = None
    environment_name: str = "test"
    is_isolated_env: bool = False
    allow_mutation: bool = False
    csrf_secret: str | None = field(default=None, repr=False)

    __test__ = False


class TriggerRunRequest(BaseModel):
    """Payload schema for triggering an on-demand test execution run."""

    suite_path: str
    env_file: str | None = None
    module: str | None = None
    tags: list[str] | None = None
    data_file: str | None = None
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False

    model_config = ConfigDict(extra="forbid")

    __test__ = False


class ApproveSuiteRequest(BaseModel):
    """Payload schema for approving proposed test definitions in a suite."""

    suite_path: str
    output_path: str | None = None

    __test__ = False


class PlanningDecisionRequest(BaseModel):
    expected_plan_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    scenario_ids: list[StrictStr] = Field(min_length=1, max_length=100)
    reason: StrictStr | None = Field(default=None, max_length=500)

    model_config = ConfigDict(extra="forbid")

    @field_validator("scenario_ids")
    @classmethod
    def validate_scenario_ids(cls, value: list[str]) -> list[str]:
        if any(not item for item in value) or len(set(value)) != len(value):
            raise ValueError("scenario_ids must be non-empty and unique")
        return value

    __test__ = False


class PlanningApprovalRequest(PlanningDecisionRequest):
    ttl_days: StrictInt = Field(default=7, ge=1, le=30)
    __test__ = False


class PlanningRevocationRequest(PlanningDecisionRequest):
    __test__ = False


class AiGenerateSuiteRequest(BaseModel):
    """Payload schema for triggering AI test suite generation."""

    spec_path: str
    profile_path: str
    output_path: str
    provider: str = "gemini"
    model: str | None = None
    api_key: str | None = None
    module: str | None = None

    __test__ = False


def create_web_app(
    config: DashboardConfig | None = None,
    run_service: RunService | None = None,
    app_config: AppConfig | None = None,
    run_service_factory: Callable[[Callable[[float], None]], RunService] | None = None,
) -> FastAPI:
    """Create and configure the FastAPI web dashboard application.

    Args:
        config: Optional dashboard configuration settings.
        run_service: Optional RunService instance for suite execution.
        app_config: Optional already-resolved application configuration. When
            provided it is injected into the default RunService so downstream
            components never re-read and re-validate overridden environment
            values.

    Returns:
        Configured FastAPI application instance.
    """
    cfg = config or DashboardConfig()
    if app_config is None:
        raw_mode = os.getenv("APISCOPE_MODE", "local").strip().lower()
        if raw_mode != "local":
            app_config = load_app_config()
    if app_config is not None:
        if app_config.deployment_mode not in {"local", "cloud"}:
            raise ConfigurationError("APISCOPE_MODE must be local or cloud.")
        if app_config.deployment_mode == "cloud":
            from apiscope.web.cloud import create_cloud_app

            return create_cloud_app(app_config)
    explicit_csrf_secret = os.getenv("APISCOPE_CSRF_SECRET")
    if explicit_csrf_secret is None:
        explicit_csrf_secret = cfg.csrf_secret
    try:
        csrf_secret = resolve_csrf_secret(explicit_csrf_secret)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    configured_password = os.getenv("APISCOPE_AUTH_PASSWORD")
    if configured_password and not configured_password.strip():
        raise ConfigurationError(
            "APISCOPE_AUTH_PASSWORD cannot contain only whitespace."
        )
    if not configured_password:
        if app_config is None:
            raise ConfigurationError(
                "APISCOPE_AUTH_PASSWORD is required when create_web_app() is called without resolved bind configuration."
            )
        bind_host = app_config.host
        if not is_loopback_host(bind_host):
            raise ConfigurationError(
                "APISCOPE_AUTH_PASSWORD (minimum 16 characters) is required for non-loopback binds."
            )
        configured_password = secrets.token_urlsafe(24)
        print(
            f"ApiScope one-time dashboard password: {configured_password}",
            file=sys.stderr,
        )
    if len(configured_password) < 16:
        raise ConfigurationError(
            "APISCOPE_AUTH_PASSWORD must be at least 16 characters."
        )
    password_salt, password_digest = hash_password(configured_password)
    del configured_password
    ttl_raw = os.getenv("APISCOPE_SESSION_TTL_SECONDS", "28800")
    try:
        session_ttl = int(ttl_raw)
    except ValueError as exc:
        raise ConfigurationError(
            "APISCOPE_SESSION_TTL_SECONDS must be an integer from 300 to 86400."
        ) from exc
    if not 300 <= session_ttl <= 86400:
        raise ConfigurationError(
            "APISCOPE_SESSION_TTL_SECONDS must be an integer from 300 to 86400."
        )
    cookie_secure_raw = os.getenv("APISCOPE_COOKIE_SECURE", "false").strip().lower()
    if cookie_secure_raw not in {"true", "false", "1", "0", "yes", "no"}:
        raise ConfigurationError(
            "APISCOPE_COOKIE_SECURE must be one of true, false, 1, 0, yes, or no."
        )
    cookie_secure = cookie_secure_raw in {"true", "1", "yes"}
    runner = run_service or RunService(config=app_config)
    jinja_env = create_jinja_environment()

    def render_authenticated(
        request: Request,
        template_name: str,
        context: dict[str, Any],
        *,
        status_code: int = status.HTTP_200_OK,
    ) -> HTMLResponse:
        session_hash = getattr(request.state, "session_hash", None)
        if not isinstance(session_hash, str):
            raise RuntimeError("Authenticated session hash is unavailable")
        render_context = {
            **context,
            "csrf_token": generate_session_csrf_token(csrf_secret, session_hash),
        }
        rendered = jinja_env.get_template(template_name).render(**render_context)
        return HTMLResponse(content=rendered, status_code=status_code)

    def resolve_active_plan() -> tuple[Path, Any, PlanningApprovalService, str, dict]:
        plan_path = resolve_planning_plan_path(
            cfg.base_dir, cfg.output_dir, cfg.spec_path
        )
        if plan_path is None:
            raise FileNotFoundError("No active plan")
        safe_plan = plan_path.resolve()
        safe_plan = validate_safe_path(safe_plan.parent, safe_plan.name)
        plan = TestPlanningService().load_plan(safe_plan)
        workspace_root = cfg.base_dir.resolve()
        manager = DatabaseManager(cfg.db_path)
        try:
            repository = PlanningApprovalRepository(manager)
            approval_service = PlanningApprovalService(repository, workspace_root)
            expected_hash, _ = approval_service.fingerprint(plan)
            states = approval_service.evaluate_plan(plan)
        finally:
            manager.close()
        return safe_plan, plan, approval_service, expected_hash, states

    async def parse_planning_decision(
        request: Request, schema: type[PlanningDecisionRequest]
    ) -> tuple[PlanningDecisionRequest, bool]:
        content_type = request.headers.get("content-type", "").split(";", 1)[0]
        wants_html = (
            "text/html" in request.headers.get("accept", "")
            and content_type != "application/json"
        )
        if content_type == "application/json":
            try:
                payload = await request.json()
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=422, detail="Invalid request body"
                ) from exc
        else:
            form = urllib.parse.parse_qs(
                (await request.body()).decode("utf-8", errors="strict"),
                keep_blank_values=True,
            )
            payload = {
                key: values if key == "scenario_ids" else values[-1]
                for key, values in form.items()
            }
            payload.pop("csrf_token", None)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Invalid planning decision")
        return schema.model_validate(payload), wants_html

    def effective_planning_data() -> dict[str, Any]:
        plan_path = resolve_planning_plan_path(
            cfg.base_dir, cfg.output_dir, cfg.spec_path
        )
        data = get_planning_data(cfg.base_dir, cfg.output_dir, cfg.spec_path)
        if plan_path is None:
            data.update(
                storage_available=True,
                expected_plan_hash="",
                plan_ref="",
                approvable_count=0,
            )
            return data
        plan = TestPlanningService().load_plan(plan_path)
        workspace_root = cfg.base_dir.resolve()
        storage_available = True
        try:
            manager = DatabaseManager(cfg.db_path)
            try:
                repository = PlanningApprovalRepository(manager)
                service = PlanningApprovalService(repository, workspace_root)
                expected_hash, _ = service.fingerprint(plan)
                states = service.evaluate_plan(plan)
                records = repository.list_current_for_plan(plan.plan_id)
            finally:
                manager.close()
        except (sqlite3.Error, OSError, MalformedApprovalRecordError):
            storage_available = False
            expected_hash = ""
            records = []
            states = {
                scenario.scenario_id: "STORAGE_UNAVAILABLE"
                for scenario in plan.scenarios
                if scenario.origin.value == "AI_PROPOSED"
            }
        storage_available = storage_available and not any(
            state == "STORAGE_UNAVAILABLE" for state in states.values()
        )
        raw = plan.to_dict()
        current_records = {record.scenario_id: record for record in records}
        scenarios = []
        for scenario in plan.scenarios:
            values = scenario.to_dict()
            values.update(
                name=scenario.title,
                title=scenario.title,
                status=states.get(scenario.scenario_id, scenario.approval_status.value),
                oracle_provenance=(
                    scenario.steps[0].oracle_type.value if scenario.steps else "UNKNOWN"
                ),
                fixtures=scenario.test_data_requirements,
                approval_expires_at=(
                    current_records[scenario.scenario_id].expires_at.isoformat()
                    if scenario.scenario_id in current_records
                    and current_records[scenario.scenario_id].expires_at
                    else None
                ),
            )
            scenarios.append(values)
        approved_count = sum(s["status"] == "APPROVED" for s in scenarios)
        proposed_count = sum(s["status"] != "APPROVED" for s in scenarios)
        summary = {
            "scenarios_by_origin": {"DETERMINISTIC": 0, "AI_PROPOSED": 0},
            "scenarios_by_category": {},
            "scenarios_by_priority": {},
            **plan.summary,
        }
        data.update(
            plan_id=plan.plan_id,
            title=plan.title,
            summary=summary,
            scenarios=scenarios[:100],
            total_scenarios=len(plan.scenarios),
            approved_count=approved_count,
            proposed_count=proposed_count,
            expected_plan_hash=expected_hash,
            plan_ref=plan_path.name,
            storage_available=storage_available,
            approvable_count=sum(
                scenario["origin"] == "AI_PROPOSED"
                and scenario["status"] not in {"APPROVED", "STORAGE_UNAVAILABLE"}
                for scenario in scenarios
            ),
            raw_plan=raw,
        )
        return data

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Initialize persistence and the single-process SQLite job worker."""
        _app.state.job_manager = None
        _app.state.shutting_down = False
        try:
            initialize_database(cfg.db_path)
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Database initialization failed (%s); starting in degraded mode",
                type(exc).__name__,
            )
        else:
            from apiscope.jobs.manager import JobManager

            manager = JobManager(cfg, app_config, run_service_factory)
            try:
                manager.start()
            except Exception as exc:
                logger.warning(
                    "Job manager startup failed (%s); starting in degraded mode",
                    type(exc).__name__,
                )
            else:
                _app.state.job_manager = manager
        try:
            yield
        finally:
            _app.state.shutting_down = True
            manager = getattr(_app.state, "job_manager", None)
            if manager is not None:
                try:
                    manager.stop(timeout=2.0)
                finally:
                    _app.state.job_manager = None

    app = FastAPI(
        title="ApiScope Dashboard",
        description="Automated API Testing, Health Monitoring & Trust Diagnostics",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def analysis_no_store(request: Request, call_next):
        response = await call_next(request)
        analysis_paths = {
            "/api/runs",
            "/api/runs/compare",
            "/api/coverage",
            "/api/assistant/questions",
            "/api/assistant/answer",
            "/api/assistant/deep-analyze",
            "/api/quality-gate",
            "/api/analysis/export",
        }
        if request.url.path in analysis_paths:
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(RequestValidationError)
    async def safe_validation_error(request: Request, exc: RequestValidationError):
        if request.url.path in {
            "/api/assistant/questions",
            "/api/assistant/answer",
            "/api/assistant/deep-analyze",
            "/api/quality-gate",
            "/api/analysis/export",
        }:
            return JSONResponse(
                {"detail": {"code": "invalid_request"}},
                status_code=422,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        def json_safe(value: Any) -> Any:
            if isinstance(value, float) and not math.isfinite(value):
                return "[non-finite number]"
            if isinstance(value, BaseException):
                return type(value).__name__
            if isinstance(value, dict):
                return {key: json_safe(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [json_safe(item) for item in value]
            return value

        return JSONResponse({"detail": json_safe(exc.errors())}, status_code=422)

    app.include_router(create_jobs_router(cfg))
    app.include_router(create_analysis_router(cfg, load_advisor_config()))
    app.include_router(
        create_suite_router(cfg.base_dir.resolve(), csrf_secret.encode())
    )
    app.include_router(create_manual_lab_router(cfg, runner))

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str = "/") -> Response:
        safe_next = _safe_next(next)
        csrf_cookie, csrf_token = generate_login_csrf_tokens(
            csrf_secret, request.cookies.get("apiscope_login_csrf")
        )
        response = HTMLResponse(
            f'<html><body><h1>ApiScope Login</h1><form method="post" action="/login"><input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}"><input type="hidden" name="next" value="{html.escape(safe_next, quote=True)}"><label>Password <input type="password" name="password" required></label><button>Sign in</button></form></body></html>'
        )
        response.set_cookie(
            "apiscope_login_csrf",
            csrf_cookie,
            httponly=True,
            samesite="lax",
            path="/login",
            max_age=1800,
            secure=cookie_secure,
        )
        return response

    @app.post("/login")
    async def login(request: Request) -> Response:
        form = urllib.parse.parse_qs(
            (await request.body()).decode("utf-8", errors="replace")
        )
        password = form.get("password", [""])[0]
        if not verify_password(password, password_salt, password_digest):
            return HTMLResponse(
                "<html><body><p>Invalid username or password.</p><a href='/login'>Try again</a></body></html>",
                status_code=401,
            )
        old = request.cookies.get(SESSION_COOKIE, "")
        db = DatabaseManager(cfg.db_path)
        try:
            sessions = SessionRepository(db)
            if old:
                sessions.revoke(token_hash(old))
            token = secrets.token_urlsafe(32)
            created, expires = session_times(session_ttl)
            sessions.create(token_hash(token), created, expires)
        except (sqlite3.Error, OSError):
            return JSONResponse(
                status_code=503, content={"error": "Session storage unavailable"}
            )
        finally:
            db.close()
        response = RedirectResponse(
            _safe_next(form.get("next", ["/"])[0]), status_code=303
        )
        response.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=session_ttl,
            secure=cookie_secure,
        )
        response.delete_cookie(
            "apiscope_login_csrf",
            path="/login",
            httponly=True,
            samesite="lax",
            secure=cookie_secure,
        )
        return response

    @app.post("/logout")
    def logout(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            try:
                db = DatabaseManager(cfg.db_path)
                try:
                    SessionRepository(db).revoke(token_hash(token))
                finally:
                    db.close()
            except (sqlite3.Error, OSError):
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"error": "Session storage unavailable"},
                )
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(
            SESSION_COOKIE,
            path="/",
            httponly=True,
            samesite="lax",
            secure=cookie_secure,
        )
        return response

    def _get_db_and_repo() -> tuple[DatabaseManager, RunRepository]:
        db_mgr = DatabaseManager(cfg.db_path)
        repo = RunRepository(db_mgr)
        return db_mgr, repo

    @app.get("/healthz")
    def readiness_probe() -> JSONResponse:
        """Report application and SQLite database readiness for container health checks."""
        if check_database_readiness(cfg.db_path):
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "ok", "database": "ready"},
            )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unavailable", "database": "error"},
        )

    # -------------------------------------------------------------------------
    # HTML Views
    # -------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview_page(request: Request) -> HTMLResponse:
        """Render the landing overview dashboard with operation metrics and recent runs."""
        db_mgr, repo = _get_db_and_repo()
        try:
            overview_data = get_overview_data(
                cfg_base_dir=cfg.base_dir,
                cfg_output_dir=cfg.output_dir,
                cfg_spec_path=cfg.spec_path,
                repo=repo,
                target_origin=cfg.target_origin,
                environment_name=cfg.environment_name,
            )
        finally:
            db_mgr.close()

        return render_authenticated(
            request,
            "overview.html",
            {"data": overview_data, "active_tab": "overview"},
        )

    @app.get("/guided", response_class=HTMLResponse)
    def guided_page(request: Request) -> HTMLResponse:
        """Render the 11-stage guided workflow visualizer and configuration panel."""
        guided_data = get_guided_data(
            cfg_base_dir=cfg.base_dir,
            cfg_output_dir=cfg.output_dir,
            cfg_spec_path=cfg.spec_path,
            target_origin=cfg.target_origin,
            environment_name=cfg.environment_name,
        )
        return render_authenticated(
            request,
            "guided.html",
            {"data": guided_data, "active_tab": "guided"},
        )

    @app.post("/api/guided/run")
    async def run_guided_api(request: Request) -> Response:
        """Run guided workflow preview or execution with CSRF validation and safety fences."""
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                body = await request.json()
            except Exception:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"error": "Malformed JSON payload"},
                )
        else:
            raw_body = (await request.body()).decode("utf-8", errors="replace")
            parsed = urllib.parse.parse_qs(raw_body)
            body = {k: v[0] if v else "" for k, v in parsed.items()}

        allowed_fields = {
            "spec_path",
            "repo_path",
            "target_origin",
            "environment_name",
            "allow_mutation",
            "confirm_isolated_env",
            # URL-encoded dashboard forms include their middleware-verified token.
            "csrf_token",
        }
        if not isinstance(body, dict) or body.keys() - allowed_fields:
            return JSONResponse(status_code=422, content={"error": "Invalid request"})
        if any(
            field in body and not isinstance(body[field], str)
            for field in (
                "spec_path",
                "repo_path",
                "target_origin",
                "environment_name",
                "csrf_token",
            )
        ):
            return JSONResponse(status_code=422, content={"error": "Invalid request"})

        def parse_checkbox(field: str) -> bool:
            value = body.get(field, False)
            if type(value) is bool:
                return value
            if value in ("true", "false"):
                return value == "true"
            raise ValueError(f"Invalid {field}")

        try:
            allow_mutation = parse_checkbox("allow_mutation")
            confirm_isolated_env = parse_checkbox("confirm_isolated_env")
        except ValueError:
            return JSONResponse(status_code=422, content={"error": "Invalid request"})

        # Extract and validate parameters after centralized authentication/CSRF checks.
        spec_path = body.get("spec_path") or (
            str(cfg.spec_path) if cfg.spec_path else None
        )
        if not spec_path:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": "OpenAPI specification path is required"},
            )

        try:
            safe_spec = validate_safe_path(
                base_dir=cfg.base_dir, ref_path=str(spec_path)
            )
        except PathTraversalError as pte:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": str(pte)},
            )

        repo_path = body.get("repo_path")
        safe_repo = None
        if repo_path:
            try:
                safe_repo = validate_safe_path(
                    base_dir=cfg.base_dir, ref_path=str(repo_path)
                )
            except PathTraversalError as pte:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"error": str(pte)},
                )

        target_origin = body.get("target_origin") or cfg.target_origin
        environment_name = (
            body.get("environment_name") or cfg.environment_name or "test"
        )

        try:
            execution_policy = authorize_execution_policy(
                server_allow_mutation=cfg.allow_mutation,
                request_allow_mutation=allow_mutation,
                confirm_isolated_env=confirm_isolated_env,
                environment_name=environment_name,
                environment_is_production=False,
            )
        except ExecutionSafetyError:
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"error": "Mutation not authorized"},
            )

        options = GuidedWorkflowOptions(
            spec_path=safe_spec,
            repo_path=safe_repo,
            output_dir=cfg.output_dir,
            target_origin=target_origin,
            environment_name=environment_name,
            is_isolated_env=confirm_isolated_env,
            confirm_isolated_env=confirm_isolated_env,
            allow_mutation=execution_policy.allow_mutations,
            execute=False,  # Default to safe offline preview
            preview_only=True,
            approval_db_path=cfg.db_path,
            approval_workspace_root=cfg.base_dir,
        )

        try:
            workflow_svc = GuidedWorkflowService()
            result = workflow_svc.run_guided_workflow(options)
        except Exception as exc:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(exc))},
            )

        if (
            "text/html" in request.headers.get("accept", "")
            and "application/json" not in content_type
        ):
            return RedirectResponse(
                url="/guided", status_code=status.HTTP_303_SEE_OTHER
            )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=sanitize_display_context(result.manifest.to_dict()),
        )

    @app.get("/intelligence", response_class=HTMLResponse)
    def intelligence_page(request: Request) -> HTMLResponse:
        """Render discovered project modules, domain entities, and endpoint inventory."""
        intel_data = get_intelligence_data(
            cfg_base_dir=cfg.base_dir,
            cfg_output_dir=cfg.output_dir,
            cfg_spec_path=cfg.spec_path,
        )
        return render_authenticated(
            request,
            "intelligence.html",
            {"data": intel_data, "active_tab": "intelligence"},
        )

    @app.get("/planning", response_class=HTMLResponse)
    def planning_page(request: Request) -> HTMLResponse:
        """Render planned test scenarios, oracle provenance, and human review status."""
        try:
            plan_data = effective_planning_data()
        except (
            OSError,
            DefinitionError,
            PathTraversalError,
            ApprovalError,
            json.JSONDecodeError,
        ):
            plan_data = get_planning_data(cfg.base_dir, cfg.output_dir, cfg.spec_path)
            plan_data.update(
                storage_available=False,
                expected_plan_hash="",
                approvable_count=0,
                scenarios=[
                    {**scenario, "status": "STORAGE_UNAVAILABLE"}
                    if scenario.get("origin") == "AI_PROPOSED"
                    else scenario
                    for scenario in plan_data.get("scenarios", [])
                ],
            )
        return render_authenticated(
            request,
            "planning.html",
            {"data": plan_data, "active_tab": "planning"},
        )

    @app.post("/api/planning/approve")
    async def approve_planning_api(request: Request) -> Response:
        try:
            payload, wants_html = await parse_planning_decision(
                request, PlanningApprovalRequest
            )
            plan_path, plan, approval_service, expected, states = resolve_active_plan()
            scenario_origins = {
                scenario.scenario_id: scenario.origin.value
                for scenario in plan.scenarios
            }
            if any(
                scenario_origins.get(scenario_id) != "AI_PROPOSED"
                for scenario_id in payload.scenario_ids
            ):
                raise ApprovalError("Only AI-proposed scenarios can be approved")
            if "STORAGE_UNAVAILABLE" in states.values():
                return JSONResponse(
                    status_code=503,
                    content={"error": "Planning approval storage unavailable"},
                )
            if not secrets.compare_digest(payload.expected_plan_hash, expected):
                return JSONResponse(
                    status_code=409,
                    content={"error": "Plan changed; reload before deciding"},
                )
            session_hash = getattr(request.state, "session_hash", None)
            records = approval_service.approve_scenarios(
                plan,
                plan_path.name,
                payload.scenario_ids,
                payload.expected_plan_hash,
                session_hash,
                ttl_days=payload.ttl_days,
                reason=payload.reason,
            )
            if wants_html:
                return RedirectResponse("/planning", status_code=303)
            return JSONResponse(
                content={
                    "status": "success",
                    "decision": "APPROVED",
                    "approval_ids": [r.approval_id for r in records],
                }
            )
        except ValidationError:
            return JSONResponse(
                status_code=422,
                content={"error": "Invalid planning decision"},
            )
        except UnicodeDecodeError:
            return JSONResponse(
                status_code=422, content={"error": "Invalid request body"}
            )
        except json.JSONDecodeError:
            return JSONResponse(
                status_code=400, content={"error": "Active plan is invalid"}
            )
        except FileNotFoundError:
            return JSONResponse(status_code=404, content={"error": "No active plan"})
        except StalePlanError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        except PathTraversalError:
            return JSONResponse(
                status_code=400, content={"error": "Plan or contract path is unsafe"}
            )
        except ApprovalError as exc:
            return JSONResponse(status_code=422, content={"error": str(exc)})
        except DefinitionError:
            return JSONResponse(
                status_code=400, content={"error": "Active plan is invalid"}
            )
        except (ApprovalStorageError, sqlite3.Error, OSError):
            return JSONResponse(
                status_code=503,
                content={"error": "Planning approval storage unavailable"},
            )

    @app.post("/api/planning/revoke")
    async def revoke_planning_api(request: Request) -> Response:
        try:
            payload, wants_html = await parse_planning_decision(
                request, PlanningRevocationRequest
            )
            plan_path, plan, approval_service, expected, states = resolve_active_plan()
            scenario_origins = {
                scenario.scenario_id: scenario.origin.value
                for scenario in plan.scenarios
            }
            if any(
                scenario_origins.get(scenario_id) != "AI_PROPOSED"
                for scenario_id in payload.scenario_ids
            ):
                raise ApprovalError("Only AI-proposed scenarios can be revoked")
            if "STORAGE_UNAVAILABLE" in states.values():
                return JSONResponse(
                    status_code=503,
                    content={"error": "Planning approval storage unavailable"},
                )
            if not secrets.compare_digest(payload.expected_plan_hash, expected):
                return JSONResponse(
                    status_code=409,
                    content={"error": "Plan changed; reload before deciding"},
                )
            session_hash = getattr(request.state, "session_hash", None)
            records = approval_service.revoke_scenarios(
                plan,
                plan_path.name,
                payload.scenario_ids,
                payload.expected_plan_hash,
                session_hash,
                reason=payload.reason,
            )
            if wants_html:
                return RedirectResponse("/planning", status_code=303)
            return JSONResponse(
                content={
                    "status": "success",
                    "decision": "REVOKED",
                    "approval_ids": [r.approval_id for r in records],
                }
            )
        except ValidationError:
            return JSONResponse(
                status_code=422,
                content={"error": "Invalid planning decision"},
            )
        except UnicodeDecodeError:
            return JSONResponse(
                status_code=422, content={"error": "Invalid request body"}
            )
        except json.JSONDecodeError:
            return JSONResponse(
                status_code=400, content={"error": "Active plan is invalid"}
            )
        except FileNotFoundError:
            return JSONResponse(status_code=404, content={"error": "No active plan"})
        except StalePlanError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        except PathTraversalError:
            return JSONResponse(
                status_code=400, content={"error": "Plan or contract path is unsafe"}
            )
        except ApprovalError as exc:
            return JSONResponse(status_code=422, content={"error": str(exc)})
        except DefinitionError:
            return JSONResponse(
                status_code=400, content={"error": "Active plan is invalid"}
            )
        except (ApprovalStorageError, sqlite3.Error, OSError):
            return JSONResponse(
                status_code=503,
                content={"error": "Planning approval storage unavailable"},
            )

    @app.get("/execution", response_class=HTMLResponse)
    def execution_page(request: Request, run_id: str | None = None) -> HTMLResponse:
        """Render execution preview, read-only vs mutating status, and test case results."""
        db_mgr, repo = _get_db_and_repo()
        try:
            exec_data = get_execution_data(
                cfg_base_dir=cfg.base_dir,
                cfg_output_dir=cfg.output_dir,
                cfg_spec_path=cfg.spec_path,
                repo=repo,
                run_id=run_id,
            )
        finally:
            db_mgr.close()

        return render_authenticated(
            request,
            "execution.html",
            {"data": exec_data, "active_tab": "execution"},
        )

    @app.get("/trust", response_class=HTMLResponse)
    def trust_page(request: Request) -> HTMLResponse:
        """Render 11 defensible diagnostic categories, verified observations, and gaps."""
        db_mgr, repo = _get_db_and_repo()
        try:
            trust_data = get_trust_data(
                cfg_base_dir=cfg.base_dir,
                cfg_output_dir=cfg.output_dir,
                cfg_spec_path=cfg.spec_path,
                repo=repo,
                baseline_p95_ms=cfg.baseline_p95_ms,
            )
        finally:
            db_mgr.close()

        return render_authenticated(
            request,
            "trust.html",
            {"data": trust_data, "active_tab": "trust"},
        )

    @app.get("/artifacts/{filename:path}")
    def get_artifact_file(filename: str) -> Response:
        """Securely download generated analysis artifacts with strict path traversal checks."""
        try:
            validate_artifact_filename(filename)
        except PathTraversalError as pte:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": str(pte)},
            )

        search_dirs = [
            cfg.output_dir,
            cfg.base_dir / ".apiscope",
            cfg.base_dir / ".apiscope" / "reports",
        ]
        target_file = find_artifact_path(filename, search_dirs)
        if target_file is None or not target_file.is_file():
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"error": f"Artifact '{filename}' not found"},
            )

        suffix = target_file.suffix.lower()
        if suffix == ".json":
            media_type = "application/json; charset=utf-8"
        elif suffix in (".yaml", ".yml"):
            media_type = "application/yaml; charset=utf-8"
        elif suffix == ".html":
            media_type = "text/html; charset=utf-8"
        elif suffix == ".xml":
            media_type = "application/xml; charset=utf-8"
        else:
            media_type = "text/plain; charset=utf-8"

        content = target_file.read_bytes()
        headers = {
            "Content-Disposition": f'attachment; filename="{target_file.name}"',
        }
        return Response(content=content, media_type=media_type, headers=headers)

    @app.get("/runs", response_class=HTMLResponse)
    def runs_page(request: Request, module: str | None = None) -> HTMLResponse:
        """Render the test execution runs history and trends overview page."""
        db_mgr, repo = _get_db_and_repo()
        try:
            runs = repo.list_runs(limit=50, module=module)
            trends = repo.get_trends(limit=20, module=module)
        finally:
            db_mgr.close()

        return render_authenticated(
            request,
            "runs.html",
            {
                "runs": runs,
                "total_runs": len(runs),
                "latest_run": runs[0] if runs else None,
                "trends": trends,
                "active_tab": "runs",
            },
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_detail_page(request: Request, run_id: str) -> HTMLResponse:
        """Render detailed execution breakdown and diagnostics for a specific run."""
        db_mgr, repo = _get_db_and_repo()
        try:
            run_result = repo.get_run(run_id)
        finally:
            db_mgr.close()

        if run_result is None:
            return render_authenticated(
                request,
                "error.html",
                {
                    "status_code": 404,
                    "error_title": "Run Not Found",
                    "error_message": f"Run ID '{run_id}' not found in database.",
                    "active_tab": "runs",
                },
                status_code=status.HTTP_404_NOT_FOUND,
            )

        return render_authenticated(
            request,
            "run_detail.html",
            {"run": run_result, "active_tab": "runs"},
        )

    @app.get("/runs/{run_id}/download")
    def download_report(
        run_id: str,
        format: str = Query("json", description="Report format: json, junit, html"),
    ) -> Response:
        """Download an execution report file in JSON, JUnit XML, or HTML format."""
        db_mgr, repo = _get_db_and_repo()
        try:
            service = ReportService(repo)
            rendered = service.generate_report(run_id=run_id, report_format=format)
        except ConfigurationError as exc:
            msg = str(exc)
            if "not found" in msg.lower():
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": f"Run ID '{run_id}' not found"},
                )
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": msg},
            )
        finally:
            db_mgr.close()

        fmt_clean = format.strip().lower()
        if fmt_clean == ReportFormat.JSON.value:
            media_type = "application/json; charset=utf-8"
            filename = f"apiscope-report-{run_id}.json"
        elif fmt_clean == ReportFormat.JUNIT.value:
            media_type = "application/xml; charset=utf-8"
            filename = f"apiscope-report-{run_id}.xml"
        elif fmt_clean == ReportFormat.HTML.value:
            media_type = "text/html; charset=utf-8"
            filename = f"apiscope-report-{run_id}.html"
        else:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": f"Unsupported report format '{format}'"},
            )

        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        return Response(content=rendered, media_type=media_type, headers=headers)

    @app.get("/health", response_class=HTMLResponse)
    def health_page(
        request: Request,
        module: str | None = None,
        run_id: str | None = None,
    ) -> HTMLResponse:
        """Render evidence-based module health verdicts, warnings, and coverage."""
        db_mgr, repo = _get_db_and_repo()
        try:
            run_result = repo.get_run(run_id) if run_id else repo.get_latest_run()
        finally:
            db_mgr.close()

        if run_result is None:
            return render_authenticated(
                request, "health.html", {"reports": [], "active_tab": "health"}
            )

        openapi_spec: OpenAPISpec | None = None
        if cfg.spec_path is not None and cfg.spec_path.exists():
            try:
                openapi_spec = load_openapi_spec(cfg.spec_path)
            except Exception:
                openapi_spec = None

        zombie_findings: list[Any] | None = None
        if (
            cfg.spec_path is not None
            and cfg.access_log_path is not None
            and cfg.spec_path.exists()
            and cfg.access_log_path.exists()
            and openapi_spec is not None
        ):
            try:
                entries = load_access_log(cfg.access_log_path)
                z_rep = ZombieService().analyze(
                    openapi_spec=openapi_spec,
                    access_entries=entries,
                    run_result=run_result,
                )
                zombie_findings = z_rep.findings
            except Exception:
                zombie_findings = None

        silent_signals: list[Any] | None = None
        if (
            cfg.app_log_path is not None
            or cfg.health_probe_path is not None
            or cfg.baseline_p95_ms is not None
            or run_result is not None
        ):
            try:
                app_entries = (
                    load_app_log(cfg.app_log_path)
                    if cfg.app_log_path and cfg.app_log_path.exists()
                    else None
                )
                probe_payload: dict[str, Any] | None = None
                if cfg.health_probe_path and cfg.health_probe_path.exists():
                    raw_p = cfg.health_probe_path.read_text(encoding="utf-8-sig")
                    probe_payload = json.loads(raw_p)

                sf_rep = SilentFailureService().analyze(
                    run_result=run_result,
                    app_log_entries=app_entries,
                    health_probe_payload=probe_payload,
                    baseline_p95_by_module=cfg.baseline_p95_ms,
                )
                silent_signals = sf_rep.signals
            except Exception:
                silent_signals = None

        health_svc = HealthService()
        reports: list[ModuleHealthReport] = []
        if module:
            clean_m = module.strip()
            m_lower = clean_m.lower()
            m_zombies = (
                [f for f in zombie_findings if f.module.strip().lower() == m_lower]
                if zombie_findings
                else []
            )
            m_silents = (
                [s for s in silent_signals if s.module.strip().lower() == m_lower]
                if silent_signals
                else []
            )
            rep = health_svc.evaluate_module(
                module=clean_m,
                run_result=run_result,
                openapi_spec=openapi_spec,
                baseline_p95_ms=cfg.baseline_p95_ms,
                zombie_count=len(m_zombies),
                zombie_evidence=[f.details for f in m_zombies] if m_zombies else None,
                silent_failure_count=len(m_silents),
                silent_failure_evidence=[
                    f"{s.description}: {s.evidence}" for s in m_silents
                ]
                if m_silents
                else None,
            )
            reports.append(rep)
        else:
            reports = health_svc.evaluate_all_modules(
                run_result=run_result,
                openapi_spec=openapi_spec,
                baseline_p95_ms=cfg.baseline_p95_ms,
                zombie_findings=zombie_findings,
                silent_signals=silent_signals,
            )

        return render_authenticated(
            request,
            "health.html",
            {"reports": reports, "active_tab": "health"},
        )

    @app.get("/zombies", response_class=HTMLResponse)
    def zombies_page(request: Request) -> HTMLResponse:
        """Render zombie endpoints breakdown (M9) and silent failure signals (M10)."""
        db_mgr, repo = _get_db_and_repo()
        try:
            latest_run = repo.get_latest_run()
        finally:
            db_mgr.close()

        zombie_report: ZombieReport | None = None
        if (
            cfg.spec_path is not None
            and cfg.access_log_path is not None
            and cfg.spec_path.exists()
            and cfg.access_log_path.exists()
        ):
            try:
                spec = load_openapi_spec(cfg.spec_path)
                entries = load_access_log(cfg.access_log_path)
                zombie_report = ZombieService().analyze(
                    openapi_spec=spec,
                    access_entries=entries,
                    run_result=latest_run,
                )
            except Exception:
                zombie_report = None

        silent_report: SilentFailureReport | None = None
        if (
            cfg.app_log_path is not None
            or cfg.health_probe_path is not None
            or cfg.baseline_p95_ms is not None
            or latest_run is not None
        ):
            try:
                app_entries = (
                    load_app_log(cfg.app_log_path)
                    if cfg.app_log_path and cfg.app_log_path.exists()
                    else None
                )
                probe_payload: dict[str, Any] | None = None
                if cfg.health_probe_path and cfg.health_probe_path.exists():
                    raw_p = cfg.health_probe_path.read_text(encoding="utf-8-sig")
                    probe_payload = json.loads(raw_p)

                silent_report = SilentFailureService().analyze(
                    run_result=latest_run,
                    app_log_entries=app_entries,
                    health_probe_payload=probe_payload,
                    baseline_p95_by_module=cfg.baseline_p95_ms,
                )
            except Exception:
                silent_report = None

        return render_authenticated(
            request,
            "zombies.html",
            {
                "zombie_report": zombie_report,
                "silent_report": silent_report,
                "active_tab": "zombies",
            },
        )

    # -------------------------------------------------------------------------
    # REST API Endpoints
    # -------------------------------------------------------------------------

    @app.post("/api/runs", status_code=status.HTTP_201_CREATED)
    def trigger_run_api(payload: TriggerRunRequest) -> JSONResponse:
        """Trigger an on-demand test suite run, save to SQLite, and return JSON."""
        # 1. Security validation against base_dir (NFR-04)
        try:
            validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.suite_path)
            if payload.env_file:
                validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.env_file)
            if payload.data_file:
                validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.data_file)
        except PathTraversalError as pte:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": str(pte)},
            )

        # 2. Load collection and environment
        try:
            collection = _load_suite_safely(payload.suite_path, cfg.base_dir)
            environment = None
            if payload.env_file:
                safe_env = validate_safe_path(
                    base_dir=cfg.base_dir, ref_path=payload.env_file
                )
                environment = load_environment(safe_env)
        except ApiScopeError as err:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(err))},
            )

        environment_name = environment.name if environment else cfg.environment_name
        try:
            execution_policy = authorize_execution_policy(
                server_allow_mutation=cfg.allow_mutation,
                request_allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=environment_name,
                environment_is_production=(
                    environment.is_production if environment else False
                ),
                server_environment_name=cfg.environment_name,
            )
        except ExecutionSafetyError:
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"error": "Mutation not authorized"},
            )

        # 3. Execute collection
        try:
            run_result: RunResult = runner.run_collection(
                collection=collection,
                environment=environment,
                module=payload.module,
                tags=payload.tags,
                data_file=payload.data_file,
                environment_file=payload.env_file,
                base_dir=cfg.base_dir,
                safety_policy=execution_policy,
            )
        except ApiScopeError as err:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(err))},
            )
        except Exception as err:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(err))},
            )

        if run_result.total_tests == 0:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": "No tests matched the specified filters"},
            )

        # 4. Persist to SQLite
        db_mgr, repo = _get_db_and_repo()
        try:
            repo.save_run(run_result)
        finally:
            db_mgr.close()

        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content=run_result.to_dict(),
        )

    @app.get("/api/trends")
    def get_trends_api(
        limit: int = Query(20, ge=1, le=500, description="Max history points"),
        module: str | None = None,
    ) -> JSONResponse:
        """Fetch chronological execution trends JSON for Chart.js."""
        db_mgr, repo = _get_db_and_repo()
        try:
            trends = repo.get_trends(limit=limit, module=module)
            return JSONResponse(content=trends.to_dict())
        except ConfigurationError as exc:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": str(exc)},
            )
        finally:
            db_mgr.close()

    @app.get("/api/health")
    def get_health_api(
        module: str | None = None,
        run_id: str | None = None,
    ) -> JSONResponse:
        """Fetch module health verdict JSON report."""
        db_mgr, repo = _get_db_and_repo()
        try:
            run_result = repo.get_run(run_id) if run_id else repo.get_latest_run()
        finally:
            db_mgr.close()

        if run_result is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"error": "No test runs available to evaluate module health"},
            )

        openapi_spec: OpenAPISpec | None = None
        if cfg.spec_path is not None and cfg.spec_path.exists():
            try:
                openapi_spec = load_openapi_spec(cfg.spec_path)
            except Exception:
                openapi_spec = None

        zombie_findings: list[Any] | None = None
        if (
            cfg.spec_path is not None
            and cfg.access_log_path is not None
            and cfg.spec_path.exists()
            and cfg.access_log_path.exists()
            and openapi_spec is not None
        ):
            try:
                entries = load_access_log(cfg.access_log_path)
                z_rep = ZombieService().analyze(
                    openapi_spec=openapi_spec,
                    access_entries=entries,
                    run_result=run_result,
                )
                zombie_findings = z_rep.findings
            except Exception:
                zombie_findings = None

        silent_signals: list[Any] | None = None
        if (
            cfg.app_log_path is not None
            or cfg.health_probe_path is not None
            or cfg.baseline_p95_ms is not None
            or run_result is not None
        ):
            try:
                app_entries = (
                    load_app_log(cfg.app_log_path)
                    if cfg.app_log_path and cfg.app_log_path.exists()
                    else None
                )
                probe_payload: dict[str, Any] | None = None
                if cfg.health_probe_path and cfg.health_probe_path.exists():
                    raw_p = cfg.health_probe_path.read_text(encoding="utf-8-sig")
                    probe_payload = json.loads(raw_p)

                sf_rep = SilentFailureService().analyze(
                    run_result=run_result,
                    app_log_entries=app_entries,
                    health_probe_payload=probe_payload,
                    baseline_p95_by_module=cfg.baseline_p95_ms,
                )
                silent_signals = sf_rep.signals
            except Exception:
                silent_signals = None

        health_svc = HealthService()
        reports: list[ModuleHealthReport] = []
        if module:
            clean_m = module.strip()
            m_lower = clean_m.lower()
            m_zombies = (
                [f for f in zombie_findings if f.module.strip().lower() == m_lower]
                if zombie_findings
                else []
            )
            m_silents = (
                [s for s in silent_signals if s.module.strip().lower() == m_lower]
                if silent_signals
                else []
            )
            rep = health_svc.evaluate_module(
                module=clean_m,
                run_result=run_result,
                openapi_spec=openapi_spec,
                baseline_p95_ms=cfg.baseline_p95_ms,
                zombie_count=len(m_zombies),
                zombie_evidence=[f.details for f in m_zombies] if m_zombies else None,
                silent_failure_count=len(m_silents),
                silent_failure_evidence=[
                    f"{s.description}: {s.evidence}" for s in m_silents
                ]
                if m_silents
                else None,
            )
            reports.append(rep)
        else:
            reports = health_svc.evaluate_all_modules(
                run_result=run_result,
                openapi_spec=openapi_spec,
                baseline_p95_ms=cfg.baseline_p95_ms,
                zombie_findings=zombie_findings,
                silent_signals=silent_signals,
            )

        return JSONResponse(
            content={
                "run_id": run_result.run_id,
                "reports": [r.to_dict() for r in reports],
            }
        )

    @app.post("/api/approve", status_code=status.HTTP_200_OK)
    def approve_suite_api(payload: ApproveSuiteRequest) -> JSONResponse:
        """Approve proposed test definitions in a suite and promote to approved."""
        try:
            validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.suite_path)
            if payload.output_path:
                validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.output_path)
            service = AiGeneratorService()
            collection = service.approve_suite(
                suite_path=payload.suite_path,
                output_path=payload.output_path,
                base_dir=cfg.base_dir,
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": "success",
                    "approved_count": len(collection),
                    "suite_path": payload.suite_path,
                },
            )
        except ApiScopeError as exc:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(exc))},
            )
        except Exception as exc:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(exc))},
            )

    @app.post("/api/ai-generate", status_code=status.HTTP_201_CREATED)
    def ai_generate_api(payload: AiGenerateSuiteRequest) -> JSONResponse:
        """Trigger AI test generation via live LLM or fallback synthesis."""
        try:
            validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.spec_path)
            validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.profile_path)
            validate_safe_path(base_dir=cfg.base_dir, ref_path=payload.output_path)

            llm_cfg = LLMConfig.from_env(
                provider=payload.provider,
                api_key=payload.api_key,
                model=payload.model,
            )
            service = AiGeneratorService(config=llm_cfg)
            collection = service.generate_ai_suite(
                spec_path=payload.spec_path,
                profile_path=payload.profile_path,
                output_path=payload.output_path,
                module=payload.module,
                base_dir=cfg.base_dir,
            )
            return JSONResponse(
                status_code=status.HTTP_201_CREATED,
                content={
                    "status": "success",
                    "generated_count": len(collection),
                    "output_path": payload.output_path,
                },
            )
        except ApiScopeError as exc:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(exc))},
            )
        except Exception as exc:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": redact_sensitive_text(str(exc))},
            )

    app.add_middleware(
        CsrfAuthMiddleware,
        db_path=str(cfg.db_path),
        csrf_secret=csrf_secret,
        session_ttl=session_ttl,
        cookie_secure=cookie_secure,
    )
    return app
