"""Authenticated background-job APIs and bounded SSE delivery."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import re
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)
from starlette.background import BackgroundTask

from apiscope.core.exceptions import (
    DefinitionError,
    ExecutionSafetyError,
    PathTraversalError,
)
from apiscope.core.logging_config import redact_sensitive_text
from apiscope.core.safety import PRODUCTION_ENVIRONMENTS, authorize_execution_policy
from apiscope.core.suite_loader import load_suite_safely
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    TERMINAL_JOB_STATUSES,
    JobEventError,
    JobEventPage,
    JobNotFoundError,
    JobPayloadError,
    JobPersistenceError,
    JobQueueFullError,
    JobRecord,
    JobRepository,
    JobStateConflictError,
    PlanningApprovalRepository,
    SessionRepository,
)
from apiscope.definitions.environment import load_environment
from apiscope.jobs.mutation_inputs import load_mutation_inputs
from apiscope.planning.approval_service import (
    ApprovalError,
    PlanningApprovalService,
    StalePlanError,
)
from apiscope.planning.models import TestPlan

logger = logging.getLogger("apiscope.web.jobs")
_SQLITE_MAX_INT = 2**63 - 1
_TERMINAL_STATUSES = TERMINAL_JOB_STATUSES
_ACTIVE_STATUSES = ("QUEUED", "RUNNING", "CANCELING")
_STREAM_LIMIT = 16
_STREAM_LIFETIME_SECONDS = 60.0
_STREAM_POLL_SECONDS = 0.5
_STREAM_HEARTBEAT_SECONDS = 15.0
_STREAM_AUTH_RECHECK_SECONDS = 5.0
_EVENT_PAGE_SIZE = 100
_EVENT_TYPE_ALLOWLIST = {
    "QUEUED",
    "RUNNING",
    "PROGRESS",
    "CANCELING",
    "CANCELED",
    "COMPLETED",
    "FAILED",
    "INFO",
    "WARNING",
}
_ERROR_MESSAGES = {
    "empty_test_selection": "No test cases matched the selected filters.",
    "run_persistence_failed": "The test run could not be saved.",
    "run_execution_failed": "The test suite could not be completed.",
    "guided_preview_failed": "The guided preview could not be completed.",
    "job_execution_failed": "The background job could not be completed.",
    "interrupted_by_restart": "The job was interrupted when the application restarted.",
}
_SUMMARY_FIELDS = {
    "run_id",
    "environment_name",
    "total_tests",
    "passed_tests",
    "failed_tests",
    "error_tests",
    "skipped_tests",
    "blocked_tests",
    "has_warnings",
    "all_passed",
    "duration_ms",
    "workflow_id",
    "overall_status",
    "artifact_dir",
    "manifest_file",
    "allow_mutation",
    "preview_only",
    "stage_statuses",
    "next_actions",
    "warning_count",
    "error_count",
    "summary_truncated",
    "mutation_report_id",
    "oracle_kill_score",
    "complete",
    "candidate_count",
    "killed_count",
    "survived_count",
    "excluded_count",
    "reason_code",
}


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SuiteRunJobRequest(_StrictRequest):
    suite_path: StrictStr
    env_file: StrictStr | None = None
    module: StrictStr | None = None
    tags: list[StrictStr] | None = None
    data_file: StrictStr | None = None
    environment_name: StrictStr | None = None
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False


class MutationCampaignJobRequest(SuiteRunJobRequest):
    max_candidates: StrictInt = 100
    timeout_seconds: StrictInt | StrictFloat = 60

    @model_validator(mode="after")
    def validate_campaign_limits(self) -> MutationCampaignJobRequest:
        if not 0 <= self.max_candidates <= 100:
            raise ValueError("max_candidates must be from 0 to 100")
        if (
            type(self.timeout_seconds) not in (int, float)
            or (
                isinstance(self.timeout_seconds, float)
                and not math.isfinite(self.timeout_seconds)
            )
            or not 0 < self.timeout_seconds <= 60
        ):
            raise ValueError("timeout_seconds must be greater than 0 and at most 60")
        return self


class GuidedPreviewJobRequest(_StrictRequest):
    spec_path: StrictStr
    repo_path: StrictStr | None = None
    plan_ref: StrictStr | None = None
    fingerprint: StrictStr | None = None
    target_origin: StrictStr | None = None
    environment_name: StrictStr | None = None
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False

    @model_validator(mode="after")
    def validate_plan_pair(self) -> GuidedPreviewJobRequest:
        if bool(self.plan_ref) != bool(self.fingerprint):
            raise ValueError("plan_ref and fingerprint must be supplied together")
        if self.fingerprint and not re.fullmatch(r"[0-9a-f]{64}", self.fingerprint):
            raise ValueError("fingerprint must be a lowercase SHA-256 digest")
        return self


class _StreamLimiter:
    def __init__(self, limit: int = _STREAM_LIMIT) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._active = 0

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def acquire(self) -> _StreamLease | None:
        with self._lock:
            if self._active >= self.limit:
                return None
            self._active += 1
        return _StreamLease(self)

    def _release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


class _StreamLease:
    def __init__(self, limiter: _StreamLimiter) -> None:
        self._limiter = limiter
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._limiter._release()


class _StreamCleanup:
    def __init__(self, lease: _StreamLease, database: DatabaseManager | None) -> None:
        self.lease = lease
        self.database = database
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            if self.database is not None:
                self.database.close()
        finally:
            self.lease.release()


def _valid_job_id(value: str) -> str | None:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _parse_decimal(value: str, *, maximum: int = _SQLITE_MAX_INT) -> int | None:
    if not re.fullmatch(r"[0-9]+", value):
        return None
    parsed = int(value)
    return parsed if parsed <= maximum else None


def _safe_text(value: Any, max_bytes: int) -> str:
    if not isinstance(value, str):
        return ""
    text = redact_sensitive_text(value)
    text = re.sub(r"(?i)\b[A-Z]:[\\/][^\s]+", "[path]", text)
    text = re.sub(r"\\\\[^\s]+", "[path]", text)
    encoded = text.encode("utf-8", errors="replace")[:max_bytes]
    return encoded.decode("utf-8", errors="ignore")


def _safe_summary(record: JobRecord) -> dict[str, Any] | None:
    if not record.result_json:
        return None
    try:
        raw = json.loads(record.result_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    result = {key: value for key, value in raw.items() if key in _SUMMARY_FIELDS}
    for key in ("run_id", "environment_name", "workflow_id", "overall_status"):
        if key in result:
            result[key] = _safe_text(result[key], 256)
    for key in (
        "total_tests",
        "passed_tests",
        "failed_tests",
        "error_tests",
        "skipped_tests",
        "blocked_tests",
        "warning_count",
        "error_count",
        "candidate_count",
        "killed_count",
        "survived_count",
        "excluded_count",
    ):
        if key in result and (type(result[key]) is not int or result[key] < 0):
            result.pop(key, None)
    for key in (
        "has_warnings",
        "all_passed",
        "allow_mutation",
        "preview_only",
        "summary_truncated",
    ):
        if key in result and type(result[key]) is not bool:
            result.pop(key, None)
    if "duration_ms" in result and (
        isinstance(result["duration_ms"], bool)
        or not isinstance(result["duration_ms"], (int, float))
        or not math.isfinite(result["duration_ms"])
        or result["duration_ms"] < 0
    ):
        result.pop("duration_ms", None)
    if "oracle_kill_score" in result and (
        result["oracle_kill_score"] is not None
        and (
            type(result["oracle_kill_score"]) not in (int, float)
            or not math.isfinite(result["oracle_kill_score"])
            or not 0 <= result["oracle_kill_score"] <= 100
        )
    ):
        result.pop("oracle_kill_score", None)
    if "complete" in result and type(result["complete"]) is not bool:
        result.pop("complete", None)
    if (
        "mutation_report_id" in result
        and _valid_job_id(result["mutation_report_id"]) is None
    ):
        result.pop("mutation_report_id", None)
    if "reason_code" in result and result["reason_code"] is not None:
        result["reason_code"] = _safe_text(result["reason_code"], 128)
    if record.job_type == "mutation_campaign":
        if record.run_id is None:
            result.pop("run_id", None)
        else:
            result["run_id"] = _safe_text(record.run_id, 128)
    expected_artifact = f"jobs/{record.job_id}"
    if result.get("artifact_dir") != expected_artifact:
        result.pop("artifact_dir", None)
    expected_manifest = f"{expected_artifact}/workflow_manifest.json"
    if result.get("manifest_file") != expected_manifest:
        result.pop("manifest_file", None)
    if isinstance(result.get("stage_statuses"), dict):
        result["stage_statuses"] = {
            _safe_text(key, 64): _safe_text(value, 64)
            for key, value in list(result["stage_statuses"].items())[:11]
            if isinstance(key, str) and isinstance(value, str)
        }
    else:
        result.pop("stage_statuses", None)
    if isinstance(result.get("next_actions"), list):
        result["next_actions"] = [
            _safe_text(item, 256)
            for item in result["next_actions"][:10]
            if isinstance(item, str)
        ]
    else:
        result.pop("next_actions", None)
    return result


def _serialize_job(record: JobRecord) -> dict[str, Any]:
    return {
        "job_id": record.job_id,
        "job_type": record.job_type,
        "status": record.status,
        "safety_mode": record.safety_mode,
        "progress_current": record.progress_current,
        "progress_total": record.progress_total,
        "progress_message": _safe_text(record.progress_message, 512),
        "run_id": _safe_text(record.run_id, 128) if record.run_id else None,
        "cancel_requested": record.cancel_requested,
        "result_summary": _safe_summary(record),
        "error_code": _safe_text(record.error_code, 128) if record.error_code else None,
        "error_message": (
            _ERROR_MESSAGES.get(record.error_code, "The job failed.")
            if record.error_code
            else None
        ),
        "events_truncated_before_id": record.events_truncated_before_id,
        "created_at": record.created_at,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
        "updated_at": record.updated_at,
    }


def _serialize_event(event: dict[str, Any]) -> dict[str, Any]:
    event_type = event.get("event_type")
    if event_type not in _EVENT_TYPE_ALLOWLIST:
        event_type = "INFO"
    data: dict[str, Any] = {}
    raw_data = event.get("data_json")
    if isinstance(raw_data, str):
        try:
            parsed = json.loads(raw_data)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for field in ("current", "total"):
                value = parsed.get(field)
                if value is None or (type(value) is int and value >= 0):
                    data[field] = value
    return {
        "event_id": event.get("event_id"),
        "event_type": event_type,
        "status": _safe_text(event.get("status"), 32),
        "message": _safe_text(event.get("message"), 1024),
        "data": data,
        "created_at": _safe_text(event.get("created_at"), 64),
    }


def _serialize_event_page(
    job_id: str, page: JobEventPage, cursor: int, truncated_before: int
) -> dict[str, Any]:
    events = [_serialize_event(event) for event in page.events]
    next_cursor = events[-1]["event_id"] if events else cursor
    return {
        "job_id": job_id,
        "events": events,
        "history_incomplete": page.history_incomplete,
        "events_truncated_before_id": truncated_before,
        "next_after_event_id": next_cursor,
    }


def _sse_event(name: str, data: dict[str, Any], event_id: int | None = None) -> str:
    output = []
    if event_id is not None:
        output.append(f"id: {event_id}")
    output.append(f"event: {name}")
    output.append(
        "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    )
    return "\n".join(output) + "\n\n"


def _is_transient_database_error(exc: JobPersistenceError) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, sqlite3.OperationalError):
            code = getattr(cause, "sqlite_errorcode", None)
            if code is not None and (code & 0xFF) in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                return True
            message = str(cause).lower()
            return "locked" in message or "busy" in message
        cause = cause.__cause__
    return False


def create_jobs_router(config: Any) -> APIRouter:
    router = APIRouter()
    stream_limiter = _StreamLimiter()

    def manager_for(request: Request):
        return getattr(request.app.state, "job_manager", None)

    @contextmanager
    def repository_for(request: Request) -> Iterator[JobRepository]:
        manager = manager_for(request)
        if manager is not None:
            yield manager.repository
            return
        database = DatabaseManager(config.db_path)
        try:
            yield JobRepository(database)
        finally:
            database.close()

    def open_repository(
        request: Request,
    ) -> tuple[JobRepository, DatabaseManager | None]:
        manager = manager_for(request)
        if manager is not None:
            return manager.repository, None
        database = DatabaseManager(config.db_path)
        try:
            return JobRepository(database), database
        except Exception:
            database.close()
            raise

    def require_manager(request: Request):
        manager = manager_for(request)
        if (
            manager is None
            or getattr(manager.state, "value", manager.state) != "RUNNING"
        ):
            return None
        return manager

    def safe_path(manager: Any, value: str | None, expected_kind: str = "file"):
        if value is None:
            return None
        if not value.strip():
            raise PathTraversalError("Job path cannot be empty")
        return manager._safe_path(
            Path(config.base_dir).resolve(), value, expected_kind=expected_kind
        )

    @router.post("/api/jobs/suite-run", status_code=202)
    def submit_suite_job(payload: SuiteRunJobRequest, request: Request):
        manager = require_manager(request)
        if manager is None:
            return JSONResponse(
                {"error": "Background job service is unavailable"}, status_code=503
            )
        try:
            suite_path = safe_path(manager, payload.suite_path)
            environment_path = safe_path(manager, payload.env_file)
            safe_path(manager, payload.data_file)
            suite = load_suite_safely(suite_path, Path(config.base_dir))
            _ = suite
            loaded_environment = (
                load_environment(environment_path) if environment_path else None
            )
            requested_environment = (
                payload.environment_name
                or (loaded_environment.name if loaded_environment else None)
                or config.environment_name
                or "test"
            )
            server_environment = config.environment_name or "test"
            is_production = bool(
                loaded_environment and loaded_environment.is_production
            ) or bool(
                {
                    server_environment.strip().lower(),
                    requested_environment.strip().lower(),
                    (loaded_environment.name if loaded_environment else "")
                    .strip()
                    .lower(),
                }
                & PRODUCTION_ENVIRONMENTS
            )
            policy = authorize_execution_policy(
                server_allow_mutation=config.allow_mutation,
                request_allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=(
                    loaded_environment.name
                    if loaded_environment
                    else requested_environment
                ),
                environment_is_production=is_production,
            )
            job_payload: dict[str, Any] = {
                "workspace_ref": "default",
                "suite_path": payload.suite_path.strip(),
                "environment_name": requested_environment.strip(),
                "allow_mutation": payload.allow_mutation,
                "confirm_isolated_env": payload.confirm_isolated_env,
            }
            for key, value in (
                ("env_file", payload.env_file),
                ("module", payload.module),
                ("tags", payload.tags),
                ("data_file", payload.data_file),
            ):
                if value is not None and value != "":
                    job_payload[key] = value if key == "tags" else value.strip()
        except PathTraversalError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ExecutionSafetyError:
            return JSONResponse({"error": "Mutation not authorized"}, status_code=403)
        except (DefinitionError, ValueError, OSError) as exc:
            return JSONResponse({"error": _safe_text(str(exc), 1024)}, status_code=400)

        actor_id = _actor_id(request)
        if actor_id is None:
            return JSONResponse({"error": "Authentication required"}, status_code=401)
        try:
            job = manager.repository.create_job(
                "suite_run", job_payload, policy.mode.value, actor_id
            )
        except JobQueueFullError:
            return JSONResponse(
                {"error": "Background job queue is full"},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        except JobPayloadError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except JobPersistenceError:
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        try:
            manager.notify_new_job()
        except Exception as exc:
            logger.warning("Job wake notification failed (%s)", type(exc).__name__)
        return JSONResponse(_serialize_job(job), status_code=202)

    @router.post("/api/jobs/mutation-campaign", status_code=202)
    def submit_mutation_campaign(payload: MutationCampaignJobRequest, request: Request):
        manager = require_manager(request)
        if manager is None:
            return JSONResponse(
                {"error": "Background job service is unavailable"}, status_code=503
            )
        try:
            inputs = load_mutation_inputs(
                Path(config.base_dir).resolve(),
                payload.suite_path,
                payload.env_file,
                payload.data_file,
            )
            requested_environment = (
                payload.environment_name
                or (inputs.environment.name if inputs.environment else None)
                or config.environment_name
                or "test"
            ).strip()
            server_environment = (config.environment_name or "test").strip()
            loaded = inputs.environment
            is_production = bool(loaded and loaded.is_production) or bool(
                {server_environment.lower(), requested_environment.lower()}
                & PRODUCTION_ENVIRONMENTS
            )
            policy = authorize_execution_policy(
                server_allow_mutation=config.allow_mutation,
                request_allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=loaded.name if loaded else requested_environment,
                environment_is_production=is_production,
            )
            if policy.mode.value == "PERMIT_ALL":
                raise ExecutionSafetyError("PERMIT_ALL is not allowed for web jobs")
            job_payload: dict[str, Any] = {
                "workspace_ref": "default",
                "suite_path": payload.suite_path.strip(),
                "environment_name": requested_environment,
                "allow_mutation": payload.allow_mutation,
                "confirm_isolated_env": payload.confirm_isolated_env,
                "max_candidates": payload.max_candidates,
                "timeout_seconds": payload.timeout_seconds,
                "input_manifest": inputs.manifest,
            }
            for key, value in (
                ("env_file", payload.env_file),
                ("module", payload.module),
                ("tags", payload.tags),
                ("data_file", payload.data_file),
            ):
                if value is not None and value != "":
                    job_payload[key] = value if key == "tags" else value.strip()
        except PathTraversalError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ExecutionSafetyError:
            return JSONResponse({"error": "Mutation not authorized"}, status_code=403)
        except (DefinitionError, ValueError, OSError) as exc:
            return JSONResponse({"error": _safe_text(str(exc), 1024)}, status_code=400)

        actor_id = _actor_id(request)
        if actor_id is None:
            return JSONResponse({"error": "Authentication required"}, status_code=401)
        try:
            job = manager.repository.create_job(
                "mutation_campaign", job_payload, policy.mode.value, actor_id
            )
        except JobQueueFullError:
            return JSONResponse(
                {"error": "Background job queue is full"},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        except JobPayloadError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except JobPersistenceError:
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        try:
            manager.notify_new_job()
        except Exception as exc:
            logger.warning("Job wake notification failed (%s)", type(exc).__name__)
        return JSONResponse(_serialize_job(job), status_code=202)

    @router.post("/api/jobs/guided-preview", status_code=202)
    def submit_guided_job(payload: GuidedPreviewJobRequest, request: Request):
        manager = require_manager(request)
        if manager is None:
            return JSONResponse(
                {"error": "Background job service is unavailable"}, status_code=503
            )
        if (
            payload.environment_name is not None
            and not payload.environment_name.strip()
        ):
            return JSONResponse(
                {"error": "Environment name cannot be empty"}, status_code=422
            )
        try:
            safe_path(manager, payload.spec_path)
            safe_path(manager, payload.repo_path, expected_kind="dir")
            safe_plan = (
                safe_path(manager, payload.plan_ref) if payload.plan_ref else None
            )
            server_environment = (config.environment_name or "test").strip()
            if not server_environment:
                raise ExecutionSafetyError("Invalid configured environment")
            environment_name = (
                payload.environment_name.strip()
                if payload.environment_name is not None
                else server_environment
            )
            is_production = bool(
                {
                    server_environment.lower(),
                    environment_name.lower(),
                }
                & PRODUCTION_ENVIRONMENTS
            )
            policy = authorize_execution_policy(
                server_allow_mutation=config.allow_mutation,
                request_allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=environment_name,
                environment_is_production=is_production,
            )
            if policy.mode.value == "PERMIT_ALL":
                raise ExecutionSafetyError("PERMIT_ALL is not allowed for web jobs")
            if safe_plan is not None:
                plan = TestPlan.from_dict(
                    json.loads(safe_plan.read_text(encoding="utf-8"))
                )
                approval_db = DatabaseManager(config.db_path)
                try:
                    approval_service = PlanningApprovalService(
                        PlanningApprovalRepository(approval_db),
                        Path(config.base_dir).resolve(),
                    )
                    current_fingerprint, _ = approval_service.fingerprint(plan)
                finally:
                    approval_db.close()
                if not hmac.compare_digest(current_fingerprint, payload.fingerprint):
                    return JSONResponse(
                        {"error": "Planning fingerprint is stale"}, status_code=409
                    )
            job_payload: dict[str, Any] = {
                "workspace_ref": "default",
                "spec_path": payload.spec_path.strip(),
                "environment_name": environment_name,
                "confirm_isolated_env": payload.confirm_isolated_env,
            }
            for key, value in (
                ("repo_path", payload.repo_path),
                ("plan_ref", payload.plan_ref),
                ("fingerprint", payload.fingerprint),
                ("target_origin", payload.target_origin),
            ):
                if value is not None and value != "":
                    job_payload[key] = value.strip()
        except PathTraversalError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ExecutionSafetyError:
            return JSONResponse({"error": "Mutation not authorized"}, status_code=403)
        except StalePlanError as exc:
            return JSONResponse({"error": _safe_text(str(exc), 1024)}, status_code=409)
        except (ApprovalError, DefinitionError, ValueError, OSError) as exc:
            return JSONResponse({"error": _safe_text(str(exc), 1024)}, status_code=400)
        except (JobPersistenceError, sqlite3.Error):
            return JSONResponse(
                {"error": "Planning approval storage is unavailable"}, status_code=503
            )

        actor_id = _actor_id(request)
        if actor_id is None:
            return JSONResponse({"error": "Authentication required"}, status_code=401)
        try:
            job = manager.repository.create_job(
                "guided_preview", job_payload, policy.mode.value, actor_id
            )
        except JobQueueFullError:
            return JSONResponse(
                {"error": "Background job queue is full"},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        except JobPayloadError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except JobPersistenceError:
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        try:
            manager.notify_new_job()
        except Exception as exc:
            logger.warning("Job wake notification failed (%s)", type(exc).__name__)
        return JSONResponse(_serialize_job(job), status_code=202)

    @router.get("/api/jobs")
    def list_jobs(request: Request, limit: str = "20"):
        parsed_limit = _parse_decimal(limit, maximum=100)
        if parsed_limit is None or parsed_limit < 1:
            return JSONResponse({"error": "Invalid recent-job limit"}, status_code=422)
        try:
            with repository_for(request) as repository:
                active_records = []
                terminal_records = []
                for state in _ACTIVE_STATUSES:
                    active_records.extend(repository.list_jobs(status=state, limit=20))
                for state in sorted(_TERMINAL_STATUSES):
                    terminal_records.extend(
                        repository.list_jobs(status=state, limit=parsed_limit)
                    )
        except (JobPersistenceError, sqlite3.Error, OSError):
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        by_id: dict[str, JobRecord] = {}
        for record in (*active_records, *terminal_records):
            current = by_id.get(record.job_id)
            if current is None or record.updated_at >= current.updated_at:
                by_id[record.job_id] = record
        records = list(by_id.values())
        records.sort(key=lambda item: (item.created_at, item.job_id), reverse=True)
        active = [item for item in records if item.status in _ACTIVE_STATUSES]
        recent = [item for item in records if item.status in _TERMINAL_STATUSES][
            :parsed_limit
        ]
        return JSONResponse(
            {
                "active": [_serialize_job(item) for item in active],
                "recent": [_serialize_job(item) for item in recent],
            },
            status_code=200,
        )

    @router.get("/api/jobs/{job_id}")
    def get_job(job_id: str, request: Request):
        normalized_id = _valid_job_id(job_id)
        if normalized_id is None:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        try:
            with repository_for(request) as repository:
                record = repository.get_job(normalized_id)
        except (JobPersistenceError, sqlite3.Error, OSError):
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        if record is None:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        return JSONResponse(_serialize_job(record))

    @router.get("/api/mutation-reports/{report_id}")
    def get_mutation_report(report_id: str, request: Request):
        normalized_id = _valid_job_id(report_id)
        if normalized_id is None:
            return JSONResponse({"error": "Mutation report not found"}, status_code=404)
        try:
            with repository_for(request) as repository:
                record = repository.get_mutation_report(normalized_id)
        except (JobPersistenceError, sqlite3.Error, OSError):
            return JSONResponse(
                {"error": "Mutation report is unavailable"}, status_code=503
            )
        if record is None:
            return JSONResponse({"error": "Mutation report not found"}, status_code=404)
        report = dict(record.report)
        report["run_id"] = record.run_id
        report["target_navigation"] = (
            [
                {
                    key: value
                    for key, value in item.items()
                    if key != "source_fingerprint"
                }
                for item in (record.target_navigation or [])
            ]
            if record.target_navigation is not None
            else None
        )
        return JSONResponse(report)

    @router.get("/api/jobs/{job_id}/events")
    def get_events(request: Request, job_id: str):
        if request.query_params.keys() - {"after_event_id", "limit"}:
            return JSONResponse({"error": "Invalid event query"}, status_code=400)
        if any(
            len(request.query_params.getlist(key)) > 1
            for key in ("after_event_id", "limit")
        ):
            return JSONResponse({"error": "Invalid event query"}, status_code=400)
        normalized_id = _valid_job_id(job_id)
        if normalized_id is None:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        cursor_text = request.query_params.get("after_event_id", "0")
        cursor = _parse_decimal(cursor_text)
        if cursor is None:
            return JSONResponse({"error": "Invalid event cursor"}, status_code=400)
        limit_text = request.query_params.get("limit", "100")
        page_limit = _parse_decimal(limit_text, maximum=500)
        if page_limit is None or page_limit < 1:
            return JSONResponse({"error": "Invalid event limit"}, status_code=422)
        try:
            with repository_for(request) as repository:
                record = repository.get_job(normalized_id)
                if record is None:
                    return JSONResponse({"error": "Job not found"}, status_code=404)
                latest = repository.latest_event_id(normalized_id)
                if latest is None:
                    return JSONResponse({"error": "Job not found"}, status_code=404)
                if cursor > latest:
                    return JSONResponse(
                        {"error": "Event cursor is ahead of job history"},
                        status_code=400,
                    )
                page = repository.list_events_after(normalized_id, cursor, page_limit)
        except (JobPersistenceError, sqlite3.Error, OSError):
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        except JobEventError:
            return JSONResponse({"error": "Invalid event query"}, status_code=422)
        return JSONResponse(
            _serialize_event_page(
                normalized_id, page, cursor, record.events_truncated_before_id
            )
        )

    @router.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, request: Request):
        normalized_id = _valid_job_id(job_id)
        if normalized_id is None:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        manager = require_manager(request)
        if manager is None:
            return JSONResponse(
                {"error": "Background job service is unavailable"}, status_code=503
            )
        try:
            record = manager.cancel_job(normalized_id)
        except JobNotFoundError:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        except JobStateConflictError:
            return JSONResponse(
                {"error": "Job can no longer be canceled"}, status_code=409
            )
        except JobPersistenceError:
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        return JSONResponse(_serialize_job(record))

    @router.get("/api/jobs/{job_id}/events/stream")
    async def stream_job_events(request: Request, job_id: str):
        if request.query_params.keys() - {"after_event_id"}:
            return JSONResponse({"error": "Invalid event query"}, status_code=400)
        if len(request.query_params.getlist("after_event_id")) > 1:
            return JSONResponse({"error": "Invalid event query"}, status_code=400)
        normalized_id = _valid_job_id(job_id)
        if normalized_id is None:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        header_cursor = request.headers.get("last-event-id")
        query_cursor = request.query_params.get("after_event_id")
        explicit_cursor = header_cursor if header_cursor is not None else query_cursor
        cursor = _parse_decimal(explicit_cursor) if explicit_cursor is not None else 0
        if cursor is None:
            return JSONResponse({"error": "Invalid event cursor"}, status_code=400)

        database = None
        try:
            repository, database = await anyio.to_thread.run_sync(
                partial(open_repository, request)
            )
            record = await anyio.to_thread.run_sync(repository.get_job, normalized_id)
            if record is None:
                if database is not None:
                    await anyio.to_thread.run_sync(database.close)
                return JSONResponse({"error": "Job not found"}, status_code=404)
            latest = await anyio.to_thread.run_sync(
                repository.latest_event_id, normalized_id
            )
            if latest is None:
                if database is not None:
                    await anyio.to_thread.run_sync(database.close)
                return JSONResponse({"error": "Job not found"}, status_code=404)
        except (JobPersistenceError, sqlite3.Error, OSError):
            if database is not None:
                await anyio.to_thread.run_sync(database.close)
            return JSONResponse(
                {"error": "Job storage is unavailable"}, status_code=503
            )
        except Exception as exc:
            if database is not None:
                await anyio.to_thread.run_sync(database.close)
            logger.warning("Job stream initialization failed (%s)", type(exc).__name__)
            return JSONResponse({"error": "Job stream is unavailable"}, status_code=503)

        lease = stream_limiter.acquire()
        if lease is None:
            if database is not None:
                await anyio.to_thread.run_sync(database.close)
            return JSONResponse(
                {"error": "Job stream capacity is full"},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        cleanup = _StreamCleanup(lease, database)
        session_hash = getattr(request.state, "session_hash", None)
        recover_future = cursor > latest

        async def database_call(function: Callable, *args):
            for attempt, delay in enumerate((0.0, 0.1, 0.3)):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    return await anyio.to_thread.run_sync(partial(function, *args))
                except JobPersistenceError as exc:
                    if not _is_transient_database_error(exc) or attempt == 2:
                        raise
            raise RuntimeError("Database retry loop ended unexpectedly")

        async def stream() -> AsyncIterator[str]:
            nonlocal cursor
            started = time.monotonic()
            last_heartbeat = started
            last_auth_check = started
            history_notice_sent = False

            async def emit_page_events(page: JobEventPage):
                nonlocal cursor
                for event in page.events:
                    safe_event = _serialize_event(event)
                    event_id = safe_event.get("event_id")
                    if not isinstance(event_id, int) or event_id <= cursor:
                        continue
                    cursor = event_id
                    yield _sse_event("job_event", safe_event, event_id)

            async def drain_all():
                nonlocal cursor, history_notice_sent
                while True:
                    page = await database_call(
                        repository.list_events_after,
                        normalized_id,
                        cursor,
                        _EVENT_PAGE_SIZE,
                    )
                    if page.history_incomplete and not history_notice_sent:
                        history_notice_sent = True
                        current_job = await database_call(
                            repository.get_job, normalized_id
                        )
                        boundary = (
                            current_job.events_truncated_before_id
                            if current_job is not None
                            else record.events_truncated_before_id
                        )
                        yield _sse_event(
                            "history_incomplete",
                            {
                                "job_id": normalized_id,
                                "events_truncated_before_id": boundary,
                            },
                        )
                        if current_job is not None:
                            yield _sse_event(
                                "job_snapshot", _serialize_job(current_job)
                            )
                    else:
                        boundary = record.events_truncated_before_id
                    had_events = False
                    async for serialized in emit_page_events(page):
                        had_events = True
                        yield serialized
                    if not had_events:
                        if page.history_incomplete:
                            cursor = max(cursor, boundary)
                            continue
                        break

            try:
                if recover_future:
                    yield _sse_event(
                        "history_incomplete",
                        {"job_id": normalized_id, "reason": "cursor_ahead"},
                    )
                    current = await database_call(repository.get_job, normalized_id)
                    if current is None:
                        yield _sse_event(
                            "stream_error",
                            {
                                "code": "job_unavailable",
                                "message": "Job is no longer available.",
                            },
                        )
                        return
                    yield _sse_event("job_snapshot", _serialize_job(current))
                    cursor = latest
                else:
                    async for item in drain_all():
                        yield item
                    current = await database_call(repository.get_job, normalized_id)
                    if current is None:
                        yield _sse_event(
                            "stream_error",
                            {
                                "code": "job_unavailable",
                                "message": "Job is no longer available.",
                            },
                        )
                        return
                    yield _sse_event("job_snapshot", _serialize_job(current))

                while time.monotonic() - started < _STREAM_LIFETIME_SECONDS:
                    if await request.is_disconnected():
                        return
                    if getattr(request.app.state, "shutting_down", False):
                        return
                    if (
                        time.monotonic() - last_auth_check
                        >= _STREAM_AUTH_RECHECK_SECONDS
                    ):
                        valid = await anyio.to_thread.run_sync(
                            _session_is_valid, config.db_path, session_hash
                        )
                        last_auth_check = time.monotonic()
                        if not valid:
                            yield _sse_event(
                                "stream_error",
                                {
                                    "code": "authentication_expired",
                                    "message": "Authentication expired.",
                                },
                            )
                            return
                    page = await database_call(
                        repository.list_events_after,
                        normalized_id,
                        cursor,
                        _EVENT_PAGE_SIZE,
                    )
                    if page.history_incomplete and not history_notice_sent:
                        history_notice_sent = True
                        current_job = await database_call(
                            repository.get_job, normalized_id
                        )
                        boundary = (
                            current_job.events_truncated_before_id
                            if current_job is not None
                            else record.events_truncated_before_id
                        )
                        yield _sse_event(
                            "history_incomplete",
                            {
                                "job_id": normalized_id,
                                "events_truncated_before_id": boundary,
                            },
                        )
                        if current_job is not None:
                            yield _sse_event(
                                "job_snapshot", _serialize_job(current_job)
                            )
                    else:
                        boundary = record.events_truncated_before_id
                    had_events = False
                    async for serialized in emit_page_events(page):
                        had_events = True
                        yield serialized
                    if not had_events and page.history_incomplete:
                        cursor = max(cursor, boundary)
                    if len(page.events) == _EVENT_PAGE_SIZE:
                        continue
                    current = await database_call(repository.get_job, normalized_id)
                    if current is None:
                        yield _sse_event(
                            "stream_error",
                            {
                                "code": "job_unavailable",
                                "message": "Job is no longer available.",
                            },
                        )
                        return
                    if current.status in _TERMINAL_STATUSES:
                        # The terminal transition and final event commit atomically.
                        # Drain again after observing terminal state to close the read/commit race.
                        async for item in drain_all():
                            yield item
                        final = await database_call(repository.get_job, normalized_id)
                        if final is not None:
                            yield _sse_event("job_done", _serialize_job(final))
                        return
                    now = time.monotonic()
                    if (
                        not had_events
                        and now - last_heartbeat >= _STREAM_HEARTBEAT_SECONDS
                    ):
                        yield ": keepalive\n\n"
                        last_heartbeat = now
                    await asyncio.sleep(_STREAM_POLL_SECONDS)
                yield _sse_event(
                    "stream_error",
                    {
                        "code": "stream_expired",
                        "message": "Reconnect to continue receiving job updates.",
                    },
                )
            except JobPersistenceError as exc:
                logger.warning(
                    "Job event stream database failure (%s)", type(exc).__name__
                )
                yield _sse_event(
                    "stream_error",
                    {
                        "code": "storage_unavailable",
                        "message": "Job updates are temporarily unavailable.",
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Job event stream stopped (%s)", type(exc).__name__)
                yield _sse_event(
                    "stream_error",
                    {
                        "code": "stream_failed",
                        "message": "Live updates stopped; refresh job status.",
                    },
                )
            finally:
                await anyio.to_thread.run_sync(cleanup.close)

        headers = {
            "Cache-Control": "no-cache, no-store",
            "Pragma": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
        return StreamingResponse(
            stream(),
            media_type="text/event-stream; charset=utf-8",
            headers=headers,
            background=BackgroundTask(cleanup.close),
        )

    return router


def _actor_id(request: Request) -> str | None:
    session_hash = getattr(request.state, "session_hash", None)
    if not isinstance(session_hash, str):
        return None
    from apiscope.planning.approval_service import derive_actor_id

    return derive_actor_id(session_hash)


def _session_is_valid(db_path: str | Path, session_hash: str | None) -> bool:
    if not isinstance(session_hash, str):
        return False
    from datetime import UTC, datetime

    database = DatabaseManager(db_path)
    try:
        return SessionRepository(database).valid(
            session_hash, datetime.now(UTC).isoformat()
        )
    except (sqlite3.Error, OSError, JobPersistenceError):
        return False
    finally:
        database.close()
