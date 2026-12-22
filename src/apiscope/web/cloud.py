"""Minimal cloud account and project API. Execution and legacy routes are absent."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from apiscope.analysis.deep_advisor import load_config as load_advisor_config
from apiscope.core.config import AppConfig
from apiscope.core.exceptions import ConfigurationError
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    CloudRepository,
    JobNotFoundError,
    JobRepository,
    JobStateConflictError,
    PlanningApprovalRepository,
    RunnerPairingLimitError,
    RunRepository,
    initialize_database,
)
from apiscope.definitions.collection import parse_collection
from apiscope.definitions.environment import parse_secret_reference
from apiscope.generators.openapi_importer import load_openapi_spec
from apiscope.generators.project_profile import (
    MAX_PROFILE_FILE_BYTES,
    parse_project_profile,
)
from apiscope.generators.rule_generator import RuleBasedGenerator
from apiscope.generators.service import dump_tests_to_yaml
from apiscope.intelligence.models import profile_to_intelligence_report
from apiscope.planning.approval_service import (
    ApprovalError,
    PlanningApprovalService,
    StalePlanError,
)
from apiscope.planning.service import TestPlanningService
from apiscope.web.analysis_api import create_analysis_router
from apiscope.web.auth import (
    SESSION_COOKIE,
    hash_password,
    session_times,
    token_hash,
    verify_password,
)
from apiscope.web.cloud_runner import (
    CloudRunnerCoordinator,
    ManualLabJobEnqueueRequest,
    MutationJobEnqueueRequest,
    RunnerClaimRequest,
    RunnerHeartbeatRequest,
    RunnerProgressRequest,
    SuiteJobEnqueueRequest,
    _valid_uuid,
    parse_strict_json_bytes,
    serialize_project_job,
)
from apiscope.web.manual_lab import _survivors_for_target
from apiscope.web.security import (
    generate_session_csrf_token,
    resolve_csrf_secret,
    verify_session_csrf_token,
)
from apiscope.web.suite_workspace import (
    SuiteCreate,
    SuiteWrite,
    bounded_yaml_load,
    create_suite_router,
)
from apiscope.web.suite_workspace import _lock as file_lock
from apiscope.web.suite_workspace import _revision as suite_revision
from apiscope.web.suite_workspace import _safe_ref as safe_suite_ref

_MAX_ENV_BYTES = 256 * 1024
_MAX_BODY_DEFAULT = 2 * 1024 * 1024
_MAX_BODY_SPEC = 6 * 1024 * 1024
_MAX_BODY_RUNNER_CONTROL = 32 * 1024
_CLOUD_FORBIDDEN_DIRS = {"plans"}
_CLOUD_FORBIDDEN_FILES = {"profile.yaml", "profile.yml"}


class Registration(BaseModel):
    display_name: StrictStr = Field(min_length=1, max_length=100)
    email: StrictStr = Field(min_length=3, max_length=254)
    password: StrictStr = Field(min_length=12, max_length=256)
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(BaseModel):
    email: StrictStr = Field(min_length=3, max_length=254)
    password: StrictStr = Field(min_length=1, max_length=256)
    model_config = ConfigDict(extra="forbid", strict=True)


class ProjectInput(BaseModel):
    name: StrictStr = Field(min_length=1, max_length=120)
    target_mode: StrictStr = "public"
    target_origin: StrictStr | None = Field(default=None, max_length=2048)
    model_config = ConfigDict(extra="forbid", strict=True)


class ContentInput(BaseModel):
    content: StrictStr = Field(min_length=1, max_length=5_242_880)
    model_config = ConfigDict(extra="forbid", strict=True)


class EnvironmentInput(BaseModel):
    name: StrictStr = Field(min_length=1, max_length=100)
    variables: dict[str, StrictStr] = Field(default_factory=dict, max_length=200)
    model_config = ConfigDict(extra="forbid", strict=True)


class ProjectPlanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    plan_id: StrictStr = Field(min_length=1, max_length=100)
    expected_plan_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    scenario_ids: list[StrictStr] = Field(min_length=1, max_length=100)
    reason: StrictStr | None = Field(default=None, max_length=500)
    ttl_days: int = Field(default=7, ge=1, le=30)


class GenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    module: StrictStr | None = Field(default=None, max_length=200)
    suite_path: StrictStr = Field(
        default="suites/generated.yaml", min_length=1, max_length=200
    )
    expected_suite_hash: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    overwrite: StrictBool = False


class PairingCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: StrictStr = Field(min_length=1, max_length=100)


class RunnerPairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pairing_code: StrictStr = Field(min_length=36, max_length=128)
    contract_version: StrictStr
    agent_version: StrictStr = Field(min_length=1, max_length=64)
    platform: StrictStr = Field(min_length=1, max_length=64)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink() or target.is_symlink():
        raise HTTPException(422, detail={"code": "invalid_workspace_reference"})
    temp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def create_cloud_app(config: AppConfig) -> FastAPI:
    if (
        config.deployment_mode != "cloud"
        or config.host in {"127.0.0.1", "localhost", "::1"}
        or not Path(config.data_root).is_absolute()
    ):
        raise ConfigurationError(
            "Cloud mode requires non-loopback bind and validated absolute persistent storage."
        )
    root = Path(config.data_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise ConfigurationError("Cloud data root cannot be a symlink.")
    db_path = root / "cloud.db"
    ttl = 28800
    try:
        secret = resolve_csrf_secret(os.getenv("APISCOPE_CSRF_SECRET"))
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    if not os.getenv("APISCOPE_CSRF_SECRET"):
        raise ConfigurationError("Cloud mode requires APISCOPE_CSRF_SECRET.")
    app = FastAPI(title="ApiScope Cloud Foundation")
    cloud_repo = CloudRepository(DatabaseManager(db_path))
    coordinator = CloudRunnerCoordinator(
        data_root=root,
        cloud_repo=cloud_repo,
        server_environment=config.environment,
    )
    coordinator.reconcile_startup()
    attempts: dict[str, list[float]] = {"register": [], "login": []}

    @app.exception_handler(RequestValidationError)
    async def sanitized_validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        # Never echo passwords, tokens, secret references, or raw payloads.
        return JSONResponse(
            {"detail": {"code": "invalid_request"}},
            status_code=422,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.middleware("http")
    async def security_headers_and_body_bounds(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH"}:
            path = request.url.path
            if path.endswith("/specification"):
                max_bytes = _MAX_BODY_SPEC
            elif path.startswith("/api/runners/") and not path.endswith("/result"):
                max_bytes = _MAX_BODY_RUNNER_CONTROL
            else:
                max_bytes = _MAX_BODY_DEFAULT
            raw_len = request.headers.get("content-length")
            if raw_len is not None:
                try:
                    if int(raw_len) > max_bytes:
                        return JSONResponse(
                            {"detail": {"code": "payload_too_large"}},
                            status_code=413,
                            headers={
                                "Cache-Control": "no-store",
                                "X-Content-Type-Options": "nosniff",
                            },
                        )
                except ValueError:
                    return JSONResponse(
                        {"detail": {"code": "invalid_request"}},
                        status_code=422,
                        headers={
                            "Cache-Control": "no-store",
                            "X-Content-Type-Options": "nosniff",
                        },
                    )
            buf = bytearray()
            async for chunk in request.stream():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return JSONResponse(
                        {"detail": {"code": "payload_too_large"}},
                        status_code=413,
                        headers={
                            "Cache-Control": "no-store",
                            "X-Content-Type-Options": "nosniff",
                        },
                    )
            body_bytes = bytes(buf)
            if path.startswith("/api/runners/") and body_bytes:
                try:
                    parse_strict_json_bytes(body_bytes)
                except Exception:
                    return JSONResponse(
                        {"detail": {"code": "invalid_request"}},
                        status_code=422,
                        headers={
                            "Cache-Control": "no-store",
                            "X-Content-Type-Options": "nosniff",
                        },
                    )
            request._body = body_bytes
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def repo() -> CloudRepository:
        return cloud_repo

    def rate_limit(kind: str) -> None:
        now = time.monotonic()
        recent = [stamp for stamp in attempts[kind] if now - stamp < 60]
        if len(recent) >= (5 if kind == "register" else 10):
            attempts[kind] = recent
            raise HTTPException(429, detail={"code": "rate_limited"})
        recent.append(now)
        attempts[kind] = recent

    def current(request: Request):
        token = request.cookies.get(SESSION_COOKIE, "")
        if not token:
            raise HTTPException(401, detail={"code": "authentication_required"})
        user = repo().user_for_session(token_hash(token), datetime.now(UTC).isoformat())
        if user is None:
            raise HTTPException(401, detail={"code": "authentication_required"})
        request.state.user_id = user["user_id"]
        return user

    def check_csrf(request: Request) -> None:
        origin = request.headers.get("origin")
        host = request.headers.get("host")
        if origin is not None:
            try:
                parsed = urllib.parse.urlsplit(origin)
            except ValueError:
                raise HTTPException(403, detail={"code": "csrf_invalid"}) from None
            if (
                not host
                or not parsed.scheme
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
                or parsed.scheme.casefold() != request.url.scheme.casefold()
                or parsed.netloc.casefold() != host.casefold()
            ):
                raise HTTPException(403, detail={"code": "csrf_invalid"})
        if not verify_session_csrf_token(
            request.headers.get("x-csrf-token"),
            secret,
            token_hash(request.cookies.get(SESSION_COOKIE, "")),
            ttl,
        ):
            raise HTTPException(403, detail={"code": "csrf_invalid"})

    def suite_secret_for(project_id: str) -> bytes:
        return hmac.new(
            secret.encode("utf-8"),
            f"suite-revision:{project_id}".encode(),
            hashlib.sha256,
        ).digest()

    @app.post("/api/auth/register", status_code=201)
    def register(payload: Registration):
        rate_limit("register")
        display_name = payload.display_name.strip()
        if not display_name or _has_control_chars(display_name):
            raise HTTPException(422, detail={"code": "invalid_display_name"})
        check_password = payload.password
        if _has_control_chars(check_password) or not (
            re.search(r"[A-Z]", check_password)
            and re.search(r"[a-z]", check_password)
            and re.search(r"\d", check_password)
        ):
            raise HTTPException(422, detail={"code": "invalid_password"})
        email = payload.email.strip().casefold()
        if _has_control_chars(email) or not re.fullmatch(
            r"[^\s@]+@[^\s@]+\.[^\s@]+", email
        ):
            raise HTTPException(422, detail={"code": "invalid_email"})
        salt, digest = hash_password(check_password)
        now = datetime.now(UTC).isoformat()
        if not repo().create_user(
            str(uuid.uuid4()), display_name, email, salt, digest, now
        ):
            raise HTTPException(409, detail={"code": "account_unavailable"})
        return {"status": "created", "email_verified": False}

    @app.post("/api/auth/login")
    def login(payload: Login, response: Response):
        rate_limit("login")
        user = repo().user_by_email(payload.email.strip().casefold())
        ok = bool(
            user
            and verify_password(payload.password, user["salt"], user["password_hash"])
        )
        if not ok:
            raise HTTPException(401, detail={"code": "invalid_credentials"})
        token = secrets.token_urlsafe(32)
        created, expires = session_times(ttl)
        repo().create_cloud_session(
            token_hash(token), user["user_id"], created, expires
        )
        response.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            secure=True,
            samesite="strict",
            path="/",
            max_age=ttl,
        )
        return {
            "user": {
                "id": user["user_id"],
                "display_name": user["display_name"],
                "email": user["email"],
            }
        }

    @app.get("/api/auth/me")
    def me(request: Request):
        user = current(request)
        csrf = generate_session_csrf_token(
            secret, token_hash(request.cookies[SESSION_COOKIE])
        )
        return {
            "user": {
                "id": user["user_id"],
                "display_name": user["display_name"],
                "email": user["email"],
            },
            "csrf_token": csrf,
        }

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        current(request)
        check_csrf(request)
        repo().revoke_cloud_session(token_hash(request.cookies[SESSION_COOKIE]))
        response.delete_cookie(
            SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict"
        )
        return {"status": "logged_out"}

    def project_data(payload: ProjectInput) -> str:
        name = payload.name.strip()
        if not name or _has_control_chars(name):
            raise HTTPException(422, detail={"code": "invalid_project_name"})
        if payload.target_mode not in {"public", "local"}:
            raise HTTPException(422, detail={"code": "invalid_target_mode"})
        target_origin = payload.target_origin
        if target_origin is not None:
            origin = target_origin.strip()
            if not origin or _has_control_chars(origin):
                raise HTTPException(422, detail={"code": "invalid_target_origin"})
            try:
                parsed = urllib.parse.urlsplit(origin)
            except ValueError:
                raise HTTPException(
                    422, detail={"code": "invalid_target_origin"}
                ) from None
            if (
                parsed.scheme.casefold() not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise HTTPException(422, detail={"code": "invalid_target_origin"})
            target_origin = origin
        return json.dumps(
            {
                "target_mode": payload.target_mode,
                "target_origin": target_origin,
            },
            separators=(",", ":"),
        )

    def project_view(row: Any) -> dict[str, Any]:
        return {
            "id": row["project_id"],
            "name": row["name"],
            "configuration": json.loads(row["config_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def owned_root(project_id: str, request: Request) -> Path:
        user = current(request)
        row = repo().project(project_id, user["user_id"])
        if row is None:
            raise HTTPException(404, detail={"code": "not_found"})
        if not re.fullmatch(r"[0-9a-f-]{36}", project_id):
            raise HTTPException(404, detail={"code": "not_found"})
        path = root / "projects" / project_id
        path.mkdir(parents=True, exist_ok=True)
        if path.parent.is_symlink():
            raise HTTPException(404, detail={"code": "not_found"})
        resolved = path.resolve()
        if resolved.parent != (root / "projects").resolve() or path.is_symlink():
            raise HTTPException(404, detail={"code": "not_found"})
        return resolved

    def suite_endpoint(project_id: str, workspace: Path, path: str, method: str):
        router = create_suite_router(
            workspace,
            revision_secret=suite_secret_for(project_id),
            extra_forbidden_dirs=_CLOUD_FORBIDDEN_DIRS,
            extra_forbidden_files=_CLOUD_FORBIDDEN_FILES,
        )
        route = next(
            (r for r in router.routes if r.path == path and method in r.methods), None
        )
        if route is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return route.endpoint

    @app.post("/api/projects", status_code=201)
    def create_project(payload: ProjectInput, request: Request):
        user = current(request)
        check_csrf(request)
        configuration = project_data(payload)
        project_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        if not repo().create_project(
            project_id, user["user_id"], payload.name.strip(), configuration, now
        ):
            raise HTTPException(429, detail={"code": "project_limit_reached"})
        project_root = root / "projects" / project_id
        project_root.mkdir(parents=True, exist_ok=True)
        initialize_database(project_root / "history.sqlite")
        return {
            "id": project_id,
            "name": payload.name.strip(),
            "configuration": json.loads(configuration),
            "created_at": now,
            "updated_at": now,
        }

    @app.get("/api/projects")
    def list_projects(request: Request):
        user = current(request)
        return {
            "projects": [project_view(row) for row in repo().projects(user["user_id"])]
        }

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: str, request: Request):
        user = current(request)
        row = repo().project(project_id, user["user_id"])
        if row is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return project_view(row)

    @app.put("/api/projects/{project_id}")
    def update_project(project_id: str, payload: ProjectInput, request: Request):
        user = current(request)
        check_csrf(request)
        if not re.fullmatch(r"[0-9a-f-]{36}", project_id):
            raise HTTPException(404, detail={"code": "not_found"})
        configuration = project_data(payload)
        now = datetime.now(UTC).isoformat()
        if not repo().update_project(
            project_id,
            user["user_id"],
            payload.name.strip(),
            configuration,
            now,
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        return project_view(repo().project(project_id, user["user_id"]))

    @app.put("/api/projects/{project_id}/specification")
    def save_spec(project_id: str, payload: ContentInput, request: Request):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        path = workspace / "specs" / "openapi.yaml"
        with file_lock(workspace):
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.parent.is_symlink() or path.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_specification"})
            temporary = path.with_name(f"openapi.yaml.{secrets.token_hex(8)}.pending")
            try:
                raw = payload.content.encode("utf-8")
                temporary.write_bytes(raw)
                load_openapi_spec(temporary.name, temporary.parent)
                os.replace(temporary, path)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise HTTPException(
                    422, detail={"code": "invalid_specification"}
                ) from None
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return {
            "reference": "specs/openapi.yaml",
            "sha256": digest,
        }

    @app.get("/api/projects/{project_id}/specification")
    def get_spec(project_id: str, request: Request):
        workspace = owned_root(project_id, request)
        path = workspace / "specs" / "openapi.yaml"
        with file_lock(workspace):
            if path.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_specification"})
            if not path.is_file():
                return {"state": "empty", "specification": None}
            try:
                load_openapi_spec("specs/openapi.yaml", workspace)
                return {
                    "state": "available",
                    "specification": path.read_text(encoding="utf-8"),
                }
            except Exception:
                raise HTTPException(
                    422, detail={"code": "invalid_specification"}
                ) from None

    @app.put("/api/projects/{project_id}/profile")
    def save_profile(project_id: str, payload: ContentInput, request: Request):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        raw = payload.content.encode("utf-8")
        if len(raw) > MAX_PROFILE_FILE_BYTES:
            raise HTTPException(422, detail={"code": "invalid_profile"})
        try:
            parsed = parse_project_profile(bounded_yaml_load(raw))
        except Exception:
            raise HTTPException(422, detail={"code": "invalid_profile"}) from None
        path = workspace / "profile.yaml"
        with file_lock(workspace):
            _atomic_write_bytes(path, raw)
        return {"profile": parsed.to_dict()}

    @app.get("/api/projects/{project_id}/profile")
    def get_profile(project_id: str, request: Request):
        workspace = owned_root(project_id, request)
        path = workspace / "profile.yaml"
        with file_lock(workspace):
            if path.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_profile"})
            if not path.is_file():
                return {"state": "empty", "profile": None}
            try:
                if path.stat().st_size > MAX_PROFILE_FILE_BYTES:
                    raise ValueError
                raw = path.read_bytes()
                return {
                    "state": "available",
                    "profile": parse_project_profile(bounded_yaml_load(raw)).to_dict(),
                }
            except Exception:
                raise HTTPException(422, detail={"code": "invalid_profile"}) from None

    @app.get("/api/projects/{project_id}/suites")
    def project_suites(project_id: str, request: Request):
        workspace = owned_root(project_id, request)
        return suite_endpoint(project_id, workspace, "/api/suites", "GET")()

    @app.post("/api/projects/{project_id}/suites", status_code=201)
    def create_suite(project_id: str, payload: SuiteCreate, request: Request):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        return suite_endpoint(project_id, workspace, "/api/suites", "POST")(payload)

    @app.put("/api/projects/{project_id}/suites/tests")
    def edit_suite(project_id: str, payload: SuiteWrite, request: Request):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        return suite_endpoint(project_id, workspace, "/api/suites/tests", "PUT")(
            payload
        )

    @app.get("/api/projects/{project_id}/suites/detail")
    def suite_detail(project_id: str, suite_path: str, request: Request):
        workspace = owned_root(project_id, request)
        return suite_endpoint(project_id, workspace, "/api/suites/detail", "GET")(
            suite_path
        )

    @app.put("/api/projects/{project_id}/environments/{name}")
    def save_environment(
        project_id: str, name: str, payload: EnvironmentInput, request: Request
    ):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        if name != payload.name or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
            raise HTTPException(422, detail={"code": "invalid_environment"})
        for key, value in payload.variables.items():
            if (
                not key.strip()
                or _has_control_chars(key)
                or parse_secret_reference(value) is None
            ):
                raise HTTPException(422, detail={"code": "secret_reference_required"})
        path = workspace / "environments" / f"{name}.json"
        encoded = json.dumps(
            {"name": name, "secret_references": payload.variables},
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) > _MAX_ENV_BYTES:
            raise HTTPException(422, detail={"code": "invalid_environment"})
        with file_lock(workspace):
            _atomic_write_bytes(path, encoded)
        return {"name": name, "secret_references": payload.variables}

    @app.get("/api/projects/{project_id}/environments")
    def list_environments(project_id: str, request: Request):
        workspace = owned_root(project_id, request)
        folder = workspace / "environments"
        items: list[dict[str, Any]] = []
        with file_lock(workspace):
            if not folder.exists() or folder.is_symlink():
                return {"items": []}
            for path in sorted(folder.glob("*.json"))[:200]:
                if not path.is_file() or path.is_symlink():
                    continue
                try:
                    if path.stat().st_size > _MAX_ENV_BYTES:
                        continue
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(loaded, dict) or not isinstance(
                        loaded.get("secret_references"), dict
                    ):
                        continue
                    items.append(
                        {
                            "name": path.stem,
                            "secret_references": loaded["secret_references"],
                        }
                    )
                except Exception:
                    continue
        return {"items": items}

    def _input_fingerprints(workspace: Path) -> tuple[str, str]:
        spec = workspace / "specs" / "openapi.yaml"
        if not spec.is_file() or spec.is_symlink():
            raise HTTPException(409, detail={"code": "stale_plan"})
        spec_sha = hashlib.sha256(spec.read_bytes()).hexdigest()
        profile = workspace / "profile.yaml"
        if profile.is_symlink():
            raise HTTPException(422, detail={"code": "invalid_profile"})
        profile_sha = (
            hashlib.sha256(profile.read_bytes()).hexdigest()
            if profile.is_file()
            else "none"
        )
        return spec_sha, profile_sha

    def _plan_meta_path(workspace: Path, plan_id: str) -> Path:
        return workspace / "plans" / f"{plan_id}.meta.json"

    def _load_plan_meta(workspace: Path, plan_id: str) -> dict[str, Any] | None:
        meta_path = _plan_meta_path(workspace, plan_id)
        if not meta_path.is_file() or meta_path.is_symlink():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def load_owned_plan(workspace: Path, plan_id: str):
        if not re.fullmatch(r"plan_[0-9a-f]{32}", plan_id):
            raise HTTPException(404, detail={"code": "plan_not_found"})
        path = workspace / "plans" / f"{plan_id}.json"
        if not path.is_file() or path.is_symlink():
            raise HTTPException(404, detail={"code": "plan_not_found"})
        plan = TestPlanningService().load_plan(path)
        if plan.plan_id != plan_id:
            raise HTTPException(404, detail={"code": "plan_not_found"})
        return path, plan

    def project_approval_service(workspace: Path):
        manager = DatabaseManager(workspace / "approvals.sqlite")
        return manager, PlanningApprovalService(
            PlanningApprovalRepository(manager), workspace
        )

    @app.post("/api/projects/{project_id}/plans")
    def create_project_plan(project_id: str, request: Request):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        spec = workspace / "specs" / "openapi.yaml"
        with file_lock(workspace):
            if spec.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_specification"})
            if not spec.is_file():
                raise HTTPException(
                    409, detail={"code": "project_specification_required"}
                )
            try:
                load_openapi_spec("specs/openapi.yaml", workspace)
                profile_path = workspace / "profile.yaml"
                if profile_path.is_symlink():
                    raise ValueError("invalid_profile")
                intel = None
                if profile_path.is_file():
                    if profile_path.stat().st_size > MAX_PROFILE_FILE_BYTES:
                        raise ValueError("profile_too_large")
                    profile = parse_project_profile(
                        bounded_yaml_load(profile_path.read_bytes())
                    )
                    intel = profile_to_intelligence_report(profile)
                spec_sha, profile_sha = _input_fingerprints(workspace)
                plan = TestPlanningService().plan_tests(
                    spec_path=spec,
                    intelligence_path=intel,
                    enable_ai=False,
                )
                plan.contract_ref = "specs/openapi.yaml"
                plan.intelligence_ref = "profile.yaml" if intel is not None else ""
                folder = workspace / "plans"
                folder.mkdir(exist_ok=True)
                _atomic_write_bytes(
                    folder / f"{plan.plan_id}.json",
                    json.dumps(plan.to_dict(), indent=2).encode("utf-8"),
                )
                manager, approval_service = project_approval_service(workspace)
                try:
                    plan = approval_service.apply_approvals(plan)
                    plan_hash, _ = approval_service.fingerprint(plan)
                finally:
                    manager.close()
                limitations = [
                    item
                    for item in plan.missing_prerequisites
                    if isinstance(item, str) and item.startswith("limitation:")
                ]
                _atomic_write_bytes(
                    _plan_meta_path(workspace, plan.plan_id),
                    json.dumps(
                        {
                            "spec_sha256": spec_sha,
                            "profile_sha256": profile_sha,
                            "plan_hash": plan_hash,
                            "limitations": limitations,
                        },
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
                return {
                    **plan.to_dict(),
                    "plan_hash": plan_hash,
                    "stale": False,
                    "limitations": limitations,
                }
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    422, detail={"code": "project_planning_failed"}
                ) from None

    @app.post("/api/projects/{project_id}/suites/generate", status_code=201)
    def generate_project_suite(
        project_id: str, payload: GenerationRequest, request: Request
    ):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        if payload.module is not None and _has_control_chars(payload.module):
            raise HTTPException(422, detail={"code": "invalid_module"})
        target_path = safe_suite_ref(
            workspace,
            payload.suite_path,
            writing=True,
            forbidden_dirs=_CLOUD_FORBIDDEN_DIRS,
            forbidden_files=_CLOUD_FORBIDDEN_FILES,
        )
        project_secret = suite_secret_for(project_id)
        spec = workspace / "specs" / "openapi.yaml"
        with file_lock(workspace), file_lock(target_path):
            if spec.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_specification"})
            if not spec.is_file():
                raise HTTPException(
                    409, detail={"code": "project_specification_required"}
                )
            profile_path = workspace / "profile.yaml"
            if profile_path.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_profile"})
            if profile_path.is_file():
                try:
                    if profile_path.stat().st_size > MAX_PROFILE_FILE_BYTES:
                        raise ValueError
                    parse_project_profile(bounded_yaml_load(profile_path.read_bytes()))
                except Exception:
                    raise HTTPException(
                        422, detail={"code": "invalid_profile"}
                    ) from None
            if target_path.is_symlink():
                raise HTTPException(422, detail={"code": "invalid_workspace_reference"})
            exists = target_path.is_file()
            current_hash = (
                suite_revision(target_path.read_bytes(), project_secret)
                if exists
                else None
            )
            if exists:
                if (
                    payload.overwrite is not True
                    or payload.expected_suite_hash is None
                    or current_hash is None
                    or not hmac.compare_digest(
                        payload.expected_suite_hash, current_hash
                    )
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "code": "suite_exists",
                            "suite_path": payload.suite_path,
                            "current_suite_hash": current_hash,
                        },
                    )
            elif payload.expected_suite_hash is not None:
                raise HTTPException(409, detail={"code": "stale_suite_revision"})
            try:
                loaded_spec = load_openapi_spec("specs/openapi.yaml", workspace)
                tests = RuleBasedGenerator().generate_tests(
                    loaded_spec, module=payload.module
                )
                if not tests:
                    raise ValueError("no_tests_generated")
                coll_name = f"{loaded_spec.title} Generated Suite"
                coll_module = (
                    payload.module.strip()
                    if payload.module and payload.module.strip()
                    else (
                        loaded_spec.endpoints[0].module
                        if loaded_spec.endpoints
                        else "default"
                    )
                )
                yaml_content = dump_tests_to_yaml(
                    tests, collection_name=coll_name, module=coll_module
                )
                encoded = yaml_content.encode("utf-8")
                proposed = bounded_yaml_load(encoded)
                if not isinstance(proposed, dict):
                    raise ValueError("invalid_generated_suite")
                parse_collection(proposed, load_tests=False)
                _atomic_write_bytes(target_path, encoded)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    422, detail={"code": "project_generation_failed"}
                ) from None
            return {
                "suite_path": payload.suite_path,
                "suite_hash": suite_revision(encoded, project_secret),
                "name": coll_name,
                "module": coll_module,
                "test_count": len(tests),
            }

    @app.get("/api/projects/{project_id}/plans/{plan_id}")
    def get_project_plan(project_id: str, plan_id: str, request: Request):
        workspace = owned_root(project_id, request)
        with file_lock(workspace):
            _, plan = load_owned_plan(workspace, plan_id)
            meta = _load_plan_meta(workspace, plan_id)
            limitations = meta.get("limitations", []) if isinstance(meta, dict) else []
            try:
                spec_sha, profile_sha = _input_fingerprints(workspace)
            except HTTPException:
                spec_sha, profile_sha = "", ""
            inputs_match = (
                meta is not None
                and hmac.compare_digest(str(meta.get("spec_sha256", "")), spec_sha)
                and hmac.compare_digest(
                    str(meta.get("profile_sha256", "")), profile_sha
                )
            )
            manager, approval_service = project_approval_service(workspace)
            try:
                plan = approval_service.apply_approvals(plan)
                if inputs_match:
                    plan_hash, _ = approval_service.fingerprint(plan)
                    hash_matches = hmac.compare_digest(
                        str(meta.get("plan_hash", "")), plan_hash
                    )
                else:
                    hash_matches = False
            finally:
                manager.close()
            if not (inputs_match and hash_matches):
                return {
                    **plan.to_dict(),
                    "plan_hash": None,
                    "stale": True,
                    "limitations": limitations,
                }
            return {
                **plan.to_dict(),
                "plan_hash": meta["plan_hash"],
                "stale": False,
                "limitations": limitations,
            }

    def make_decision(
        project_id: str, payload: ProjectPlanDecision, request: Request, revoke: bool
    ):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        with file_lock(workspace):
            path, plan = load_owned_plan(workspace, payload.plan_id)
            meta = _load_plan_meta(workspace, payload.plan_id)
            spec_sha, profile_sha = _input_fingerprints(workspace)
            if (
                meta is None
                or not hmac.compare_digest(str(meta.get("spec_sha256", "")), spec_sha)
                or not hmac.compare_digest(
                    str(meta.get("profile_sha256", "")), profile_sha
                )
                or not hmac.compare_digest(
                    str(meta.get("plan_hash", "")), payload.expected_plan_hash
                )
            ):
                raise HTTPException(409, detail={"code": "stale_plan"})
            manager, approval_service = project_approval_service(workspace)
            try:
                args = (
                    plan,
                    path.relative_to(workspace).as_posix(),
                    payload.scenario_ids,
                    payload.expected_plan_hash,
                    token_hash(request.cookies[SESSION_COOKIE]),
                )
                if revoke:
                    records = approval_service.revoke_scenarios(
                        *args, reason=payload.reason
                    )
                else:
                    records = approval_service.approve_scenarios(
                        *args, ttl_days=payload.ttl_days, reason=payload.reason
                    )
                return {
                    "decisions": [
                        {
                            "approval_id": record.approval_id,
                            "scenario_id": record.scenario_id,
                            "decision": record.decision,
                            "decided_at": record.decided_at.isoformat(),
                            "expires_at": record.expires_at.isoformat()
                            if record.expires_at
                            else None,
                        }
                        for record in records
                    ]
                }
            except StalePlanError:
                raise HTTPException(409, detail={"code": "stale_plan"}) from None
            except ApprovalError:
                raise HTTPException(422, detail={"code": "invalid_approval"}) from None
            finally:
                manager.close()

    @app.post("/api/projects/{project_id}/plans/approve")
    def approve_project_plan(
        project_id: str, payload: ProjectPlanDecision, request: Request
    ):
        return make_decision(project_id, payload, request, False)

    @app.post("/api/projects/{project_id}/plans/revoke")
    def revoke_project_plan(
        project_id: str, payload: ProjectPlanDecision, request: Request
    ):
        return make_decision(project_id, payload, request, True)

    @app.post("/api/projects/{project_id}/runners/pairing-codes", status_code=201)
    def create_pairing_code(
        project_id: str, payload: PairingCodeRequest, request: Request
    ):
        owned_root(project_id, request)
        check_csrf(request)
        name = payload.name.strip()
        if not name or _has_control_chars(name):
            raise HTTPException(422, detail={"code": "invalid_runner_name"})
        now = datetime.now(UTC)
        code = "agp_" + secrets.token_urlsafe(32)
        expires = datetime.fromtimestamp(now.timestamp() + 600, UTC)
        if not repo().create_pairing_code(
            token_hash(code),
            project_id,
            request.state.user_id,
            name,
            now.isoformat(),
            expires.isoformat(),
        ):
            raise HTTPException(409, detail={"code": "pairing_limit_reached"})
        return {"pairing_code": code, "name": name, "expires_at": expires.isoformat()}

    @app.get("/api/projects/{project_id}/runners")
    def list_project_runners(project_id: str, request: Request):
        owned_root(project_id, request)
        return {"items": [dict(row) for row in repo().runners_for_project(project_id)]}

    @app.post("/api/projects/{project_id}/runners/{runner_id}/revoke")
    def revoke_project_runner(project_id: str, runner_id: str, request: Request):
        owned_root(project_id, request)
        check_csrf(request)
        now = datetime.now(UTC).isoformat()
        if not coordinator.revoke_runner(project_id, runner_id, now):
            raise HTTPException(404, detail={"code": "runner_not_found"})
        return {"runner_id": runner_id, "status": "REVOKED", "revoked_at": now}

    @app.post("/api/runners/pair", status_code=201)
    def pair_runner(payload: RunnerPairRequest, request: Request):
        header_ver = request.headers.get("x-apiscope-contract")
        if header_ver is not None and header_ver != "1.0":
            raise HTTPException(426, detail={"code": "contract_version_unsupported"})
        if payload.contract_version != "1.0":
            raise HTTPException(426, detail={"code": "contract_version_unsupported"})
        token = "asr_" + secrets.token_urlsafe(32)
        runner_id = str(uuid.uuid4())
        try:
            row = repo().redeem_pairing_code(
                token_hash(payload.pairing_code),
                datetime.now(UTC).isoformat(),
                runner_id,
                token_hash(token),
                payload.agent_version,
                payload.platform,
            )
        except RunnerPairingLimitError:
            raise HTTPException(409, detail={"code": "pairing_limit_reached"}) from None
        if row is None:
            raise HTTPException(401, detail={"code": "invalid_pairing_code"})
        configuration = json.loads(row["config_json"])
        return {
            "runner_id": runner_id,
            "project_id": row["project_id"],
            "runner_token": token,
            "contract_version": "1.0",
            "target_mode": configuration["target_mode"],
            "target_origin": configuration["target_origin"],
            "poll_policy": {
                "base_interval_s": 2,
                "max_interval_s": 15,
                "jitter_ratio": 0.2,
            },
            "heartbeat_interval_s": 15,
            "lease_ttl_s": 60,
        }

    def authenticate_runner(request: Request):
        if request.headers.get("x-apiscope-contract") != "1.0":
            raise HTTPException(426, detail={"code": "contract_version_unsupported"})
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise HTTPException(401, detail={"code": "runner_unauthorized"})
        raw_token = auth[len("Bearer ") :]
        if not raw_token:
            raise HTTPException(401, detail={"code": "runner_unauthorized"})
        digest = token_hash(raw_token)
        runner = repo().runner_by_token(digest)
        if runner is None or not hmac.compare_digest(runner["token_hash"], digest):
            raise HTTPException(401, detail={"code": "runner_unauthorized"})
        repo().touch_runner_seen(runner["runner_id"], datetime.now(UTC).isoformat())
        return runner

    @app.post("/api/runners/claim")
    def claim_runner_job(payload: RunnerClaimRequest, request: Request):
        _ = payload
        runner = authenticate_runner(request)
        return coordinator.claim_next_job(runner)

    @app.post("/api/runners/jobs/{job_id}/heartbeat")
    def heartbeat_runner_job(
        job_id: str, payload: RunnerHeartbeatRequest, request: Request
    ):
        runner = authenticate_runner(request)
        return coordinator.heartbeat_job(runner, job_id, payload)

    @app.post("/api/runners/jobs/{job_id}/progress")
    def progress_runner_job(
        job_id: str, payload: RunnerProgressRequest, request: Request
    ):
        runner = authenticate_runner(request)
        return coordinator.progress_job(runner, job_id, payload)

    @app.post("/api/runners/jobs/{job_id}/result")
    async def submit_runner_job_result(job_id: str, request: Request):
        runner = authenticate_runner(request)
        raw_body = await request.body()
        return coordinator.submit_result(runner, job_id, raw_body)

    def owned_project_and_root(project_id: str, request: Request) -> tuple[Any, Path]:
        workspace = owned_root(project_id, request)
        row = repo().project(project_id, request.state.user_id)
        if row is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return row, workspace

    @app.post("/api/projects/{project_id}/jobs/suite", status_code=202)
    def enqueue_project_suite_job(
        project_id: str, payload: SuiteJobEnqueueRequest, request: Request
    ):
        row, workspace = owned_project_and_root(project_id, request)
        check_csrf(request)
        record = coordinator.enqueue_suite_or_contextual(
            project_row=row,
            workspace=workspace,
            payload=payload,
            load_plan_fn=load_owned_plan,
            load_plan_meta_fn=_load_plan_meta,
            input_fingerprints_fn=_input_fingerprints,
        )
        return {
            "job_id": record.job_id,
            "status": record.status,
            "job_type": record.job_type,
        }

    @app.post("/api/projects/{project_id}/jobs/manual-lab", status_code=202)
    def enqueue_project_manual_lab_job(
        project_id: str, payload: ManualLabJobEnqueueRequest, request: Request
    ):
        row, workspace = owned_project_and_root(project_id, request)
        check_csrf(request)
        record = coordinator.enqueue_manual_lab(
            project_row=row, workspace=workspace, payload=payload
        )
        return {
            "job_id": record.job_id,
            "status": record.status,
            "job_type": record.job_type,
        }

    @app.post("/api/projects/{project_id}/jobs/mutation", status_code=202)
    def enqueue_project_mutation_job(
        project_id: str, payload: MutationJobEnqueueRequest, request: Request
    ):
        row, workspace = owned_project_and_root(project_id, request)
        check_csrf(request)
        record = coordinator.enqueue_mutation(
            project_row=row, workspace=workspace, payload=payload
        )
        return {
            "job_id": record.job_id,
            "status": record.status,
            "job_type": record.job_type,
        }

    @app.get("/api/projects/{project_id}/jobs")
    def list_project_jobs(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=50),
    ):
        workspace = owned_root(project_id, request)
        db_file = workspace / "history.sqlite"
        if not db_file.is_file():
            return {"items": [], "truncated": False}
        coordinator.reconcile_project(project_id)
        mgr = DatabaseManager(db_file, read_only=True)
        try:
            records = JobRepository(mgr, initialize=False).list_jobs(limit=limit + 1)
        finally:
            mgr.close()
        truncated = len(records) > limit
        return {
            "items": [serialize_project_job(rec) for rec in records[:limit]],
            "truncated": truncated,
        }

    @app.get("/api/projects/{project_id}/jobs/{job_id}")
    def get_project_job(project_id: str, job_id: str, request: Request):
        workspace = owned_root(project_id, request)
        if not _valid_uuid(job_id):
            raise HTTPException(404, detail={"code": "not_found"})
        db_file = workspace / "history.sqlite"
        if not db_file.is_file():
            raise HTTPException(404, detail={"code": "not_found"})
        coordinator.reconcile_project(project_id)
        mgr = DatabaseManager(db_file, read_only=True)
        try:
            record = JobRepository(mgr, initialize=False).get_job(job_id)
        finally:
            mgr.close()
        if record is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return serialize_project_job(record)

    @app.post("/api/projects/{project_id}/jobs/{job_id}/cancel")
    def cancel_project_job(project_id: str, job_id: str, request: Request):
        workspace = owned_root(project_id, request)
        check_csrf(request)
        if not _valid_uuid(job_id):
            raise HTTPException(404, detail={"code": "not_found"})
        db_file = workspace / "history.sqlite"
        if not db_file.is_file():
            raise HTTPException(404, detail={"code": "not_found"})
        coordinator.reconcile_project(project_id)
        with file_lock(workspace):
            mgr = DatabaseManager(db_file)
            try:
                record = JobRepository(mgr).cancel_project_job(job_id)
            except JobNotFoundError:
                raise HTTPException(404, detail={"code": "not_found"}) from None
            except JobStateConflictError:
                raise HTTPException(
                    409, detail={"code": "job_not_cancelable"}
                ) from None
            finally:
                mgr.close()
            if record.status == "CANCELED":
                repo().remove_active_lease(job_id)
        return {"job_id": record.job_id, "status": record.status}

    @app.get("/api/projects/{project_id}/mutation-reports/{report_id}")
    def get_project_mutation_report(project_id: str, report_id: str, request: Request):
        workspace = owned_root(project_id, request)
        if not _valid_uuid(report_id):
            raise HTTPException(404, detail={"code": "report_not_found"})
        db_file = workspace / "history.sqlite"
        if not db_file.is_file():
            raise HTTPException(404, detail={"code": "report_not_found"})
        mgr = DatabaseManager(db_file, read_only=True)
        try:
            record = JobRepository(mgr, initialize=False).get_mutation_report(report_id)
        except Exception:
            raise HTTPException(503, detail={"code": "history_unavailable"}) from None
        finally:
            mgr.close()
        if record is None:
            raise HTTPException(404, detail={"code": "report_not_found"})
        report = dict(record.report)
        report["run_id"] = record.run_id
        report["target_navigation"] = (
            [
                {k: v for k, v in item.items() if k != "source_fingerprint"}
                for item in (record.target_navigation or [])
            ]
            if record.target_navigation is not None
            else None
        )
        return report

    @app.get(
        "/api/projects/{project_id}/mutation-reports/{report_id}/targets/{target_id}"
    )
    def get_project_mutation_target(
        project_id: str, report_id: str, target_id: str, request: Request
    ):
        workspace = owned_root(project_id, request)
        if not _valid_uuid(report_id) or not re.fullmatch(r"[a-f0-9]{16}", target_id):
            raise HTTPException(404, detail={"code": "target_not_found"})
        db_file = workspace / "history.sqlite"
        if not db_file.is_file():
            raise HTTPException(404, detail={"code": "target_not_found"})
        mgr = DatabaseManager(db_file, read_only=True)
        try:
            record = JobRepository(mgr, initialize=False).get_mutation_report(report_id)
            if record is None:
                raise HTTPException(404, detail={"code": "target_not_found"})
            item = next(
                (
                    entry
                    for entry in (record.target_navigation or [])
                    if entry["target_id"] == target_id
                ),
                None,
            )
            if item is None:
                raise HTTPException(404, detail={"code": "target_not_found"})
            safe_item = {k: v for k, v in item.items() if k != "source_fingerprint"}
            if not record.run_id:
                return {
                    "target": safe_item,
                    "source_state": "no_provenance",
                    "case_index": None,
                    "navigation": None,
                    "surviving_categories": _survivors_for_target(
                        record.report, target_id
                    ),
                }
            run = RunRepository(mgr, initialize=False).get_run(record.run_id)
        finally:
            mgr.close()
        if run is None:
            return {
                "target": safe_item,
                "source_state": "no_provenance",
                "case_index": None,
                "navigation": None,
            }
        indices = [
            idx
            for idx, case in enumerate(run.results)
            if case.test_name == item["test_name"]
            and case.module == item["module"]
            and case.row_index == item["row_index"]
            and case.source_ref == item.get("source_ref")
            and case.source_fingerprint == item.get("source_fingerprint")
        ]
        if len(indices) != 1:
            return {
                "target": safe_item,
                "source_state": "ambiguous" if indices else "no_provenance",
                "case_index": None,
                "navigation": None,
            }
        case_index = indices[0]
        return {
            "target": safe_item,
            "source_state": "available" if item.get("source_ref") else "no_provenance",
            "case_index": case_index,
            "navigation": {
                "run_id": record.run_id,
                "case_index": case_index,
                "row_index": item["row_index"],
            },
        }

    def _resolve_project_analysis_context(request: Request) -> tuple[Path, Path]:
        project_id = request.path_params.get("project_id", "")
        workspace = owned_root(project_id, request)
        return workspace, workspace / "history.sqlite"

    app.include_router(
        create_analysis_router(
            config,
            load_advisor_config(),
            api_prefix="/api/projects/{project_id}",
            resolve_context=_resolve_project_analysis_context,
            on_post=check_csrf,
        )
    )

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    return app
