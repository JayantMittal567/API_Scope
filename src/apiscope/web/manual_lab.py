"""Manual Lab execution and provenance-backed investigation endpoints."""

from __future__ import annotations

import math
import re
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr
from starlette.concurrency import run_in_threadpool

from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.exceptions import ApiScopeError, ExecutionSafetyError
from apiscope.core.logging_config import redact_sensitive_text
from apiscope.core.provenance import canonical_fingerprint
from apiscope.core.safety import authorize_execution_policy
from apiscope.core.suite_loader import load_suite_safely
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import JobRepository, RunRepository
from apiscope.definitions.collection import TestCollection, validate_safe_path
from apiscope.definitions.environment import load_environment
from apiscope.definitions.yaml_loader import parse_test_definition
from apiscope.generators.service import test_definition_to_dict

_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_REPORT_ID = _RUN_ID
_lab_lock = threading.BoundedSemaphore(4)


def _survivors_for_target(report: dict[str, Any], target_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for mutant in report.get("mutants", []):
        if mutant.get("target") == target_id and mutant.get("outcome") == "SURVIVED":
            category = str(mutant.get("category", "unknown"))[:80]
            counts[category] = counts.get(category, 0) + 1
    return counts


class ManualExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: dict[str, Any]
    env_file: StrictStr | None = Field(default=None, max_length=240)
    allow_mutation: StrictBool = False
    confirm_isolated_env: StrictBool = False


def create_manual_lab_router(config: Any, run_service: Any) -> APIRouter:
    router = APIRouter()
    root = Path(config.base_dir).resolve()

    def _execute_sync(raw_bytes: bytes) -> dict[str, Any]:
        try:
            payload = ManualExecuteRequest.model_validate_json(raw_bytes, strict=True)
        except Exception:
            raise HTTPException(
                422, detail={"code": "invalid_manual_request"}
            ) from None
        try:
            definition_data = dict(payload.definition)
            forbidden = {"source", "status", "file_path"}.intersection(definition_data)
            allowed_definition = {
                "name",
                "module",
                "request",
                "tags",
                "extract",
                "assertions",
            }
            if forbidden or set(definition_data) - allowed_definition:
                raise ValueError
            req = definition_data.get("request")
            allowed_request = {
                "method",
                "url",
                "headers",
                "params",
                "body",
                "body_type",
                "timeout",
                "max_retries",
                "follow_redirects",
                "retry_non_idempotent",
                "auth",
            }
            if not isinstance(req, dict) or set(req) - allowed_request:
                raise ValueError
            timeout = req.get("timeout", 30.0)
            retries = req.get("max_retries", 0)
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout)
                or not 0 < timeout <= 60
            ):
                raise ValueError
            if (
                type(retries) is not int
                or not 0 <= retries <= 3
                or timeout * (retries + 1) > 60
            ):
                raise ValueError
            if definition_data.get("request", {}).get("timeout") is None:
                req["timeout"] = 30.0
            if definition_data.get("request", {}).get("max_retries") is None:
                req["max_retries"] = 0
            auth = req.get("auth")
            if isinstance(auth, dict):
                auth_type = auth.get("type")
                auth_fields = {
                    "bearer": {"type", "token"},
                    "basic": {"type", "username", "password"},
                    "api_key": {"type", "name", "location", "value"},
                }
                if auth_type not in auth_fields or set(auth) != auth_fields[auth_type]:
                    raise ValueError
            definition_data["source"] = "handwritten"
            definition_data["status"] = "approved"
            definition = parse_test_definition(definition_data)
            if definition.assertions and AssertionEngine().validate_rules(
                definition.assertions
            ):
                raise ValueError
            environment = None
            if payload.env_file:
                path = validate_safe_path(root, payload.env_file)
                if (
                    path.suffix.lower() not in {".yaml", ".yml"}
                    or path.stat().st_size > 1_000_000
                ):
                    raise ValueError
                environment = load_environment(path)
            policy = authorize_execution_policy(
                server_allow_mutation=bool(config.allow_mutation),
                request_allow_mutation=payload.allow_mutation,
                confirm_isolated_env=payload.confirm_isolated_env,
                environment_name=environment.name
                if environment
                else config.environment_name,
                environment_is_production=bool(
                    environment and environment.is_production
                ),
                server_environment_name=config.environment_name,
            )
        except ExecutionSafetyError as exc:
            raise HTTPException(
                403,
                detail={
                    "code": "execution_blocked",
                    "reason": redact_sensitive_text(str(exc))
                    or "Execution blocked by safety policy",
                },
            ) from None
        except Exception:
            raise HTTPException(
                422, detail={"code": "invalid_manual_request"}
            ) from None
        if not _lab_lock.acquire(blocking=False):
            raise HTTPException(429, detail={"code": "manual_lab_busy"})
        try:
            collection = TestCollection(
                "Manual Lab", definition.module, tests=[definition], base_dir=root
            )
            manual_service = run_service.isolated_for_manual(policy)
            try:
                result = manual_service.run_collection(
                    collection,
                    environment=environment,
                    safety_policy=policy,
                    include_proposed=False,
                )
            finally:
                manual_service.close()
            case = result.results[0] if result.results else None
            if case is None:
                return {
                    "transport_state": "not_dispatched",
                    "http_response": None,
                    "verified": False,
                    "error": "No case result",
                }
            evidence = case.to_dict()
            is_policy_blocked = bool(
                case.policy_blocked or case.status.value == "BLOCKED"
            )
            safe_error = (
                redact_sensitive_text(case.error_message or case.skip_reason or "")
                or None
            )
            if is_policy_blocked and case.dispatch_attempted is not True:
                raise HTTPException(
                    403,
                    detail={
                        "code": "execution_blocked",
                        "reason": safe_error
                        or "Operation blocked by execution safety policy",
                    },
                )
            if case.status_code is not None:
                transport_state = "response_received"
            elif is_policy_blocked and case.dispatch_attempted is True:
                transport_state = "blocked_after_dispatch"
            elif case.dispatch_attempted is True:
                transport_state = "transport_error"
            else:
                transport_state = "not_dispatched"
                if safe_error is None:
                    safe_error = "Request was not dispatched"
            return {
                "transport_state": transport_state,
                "http_response": None
                if case.status_code is None
                else {
                    "status": case.status_code,
                    "headers": evidence["response_headers"],
                    "body_preview": evidence["response_body"],
                    "truncated": None,
                    "preview_limit_bytes": 4096,
                },
                "elapsed_ms": case.elapsed_ms,
                "request": {
                    "method": case.method,
                    "url": case.url,
                    "headers": evidence["request_headers"],
                },
                "assertions": evidence["assertion_results"],
                "assertion_state": "unverified"
                if not definition.assertions
                else (
                    "passed"
                    if case.assertion_passed
                    else "failed"
                    if case.assertion_passed is False
                    else "error"
                ),
                "verified": case.verified,
                "extracted": evidence["extracted_variables"],
                "extraction_errors": evidence["extraction_errors"],
                "error": safe_error,
            }
        except ApiScopeError:
            raise HTTPException(
                503, detail={"code": "manual_execution_unavailable"}
            ) from None
        finally:
            _lab_lock.release()

    @router.post("/api/lab/execute")
    async def execute(request: Request) -> dict[str, Any]:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 65_536:
                raise HTTPException(413, detail={"code": "request_too_large"})
        return await run_in_threadpool(_execute_sync, bytes(raw))

    @router.get("/api/runs/{run_id}/cases/definition")
    def resolve_case(
        run_id: str, case_index: int, row_index: int | None = None
    ) -> dict[str, Any]:
        if not _RUN_ID.fullmatch(run_id) or case_index < 0:
            raise HTTPException(404, detail={"code": "case_not_found"})
        manager = DatabaseManager(config.db_path)
        try:
            run = RunRepository(manager).get_run(run_id)
        finally:
            manager.close()
        if run is None or case_index >= len(run.results):
            raise HTTPException(404, detail={"code": "case_not_found"})
        case = run.results[case_index]
        if row_index is not None and case.row_index != row_index:
            raise HTTPException(404, detail={"code": "case_not_found"})
        if not case.source_ref or not case.source_fingerprint:
            return {
                "state": "no_provenance",
                "definition": None,
                "unresolved": ["source provenance unavailable"],
            }
        try:
            validate_safe_path(root, case.source_ref)
            collection = load_suite_safely(case.source_ref, root)
            candidates = [
                item
                for item in collection.tests
                if item.name == case.test_name
                and item.module.casefold() == case.module.casefold()
            ]
            if len(candidates) != 1:
                return {
                    "state": "changed" if candidates else "missing",
                    "definition": None,
                    "unresolved": [
                        "source identity is ambiguous"
                        if candidates
                        else "source definition missing"
                    ],
                    "requires_acknowledgment": bool(candidates),
                }
            current = candidates[0]
            payload_dict = test_definition_to_dict(current)
            fingerprint = canonical_fingerprint(
                {
                    "name": current.name,
                    "module": current.module,
                    "tags": current.tags,
                    "request": current.request,
                    "extract": current.extract,
                    "assertions": current.assertions,
                    "source": current.source,
                    "status": current.status,
                }
            )
            state = "current" if fingerprint == case.source_fingerprint else "changed"
            governance = {
                "source": payload_dict.pop("source", None),
                "status": payload_dict.pop("status", None),
            }
            from apiscope.web.suite_workspace import _project_test

            suite_path = None
            try:
                import yaml

                source_doc = yaml.safe_load(Path(root / case.source_ref).read_bytes())
                if (
                    isinstance(source_doc, dict)
                    and isinstance(source_doc.get("tests"), list)
                    and all(isinstance(item, dict) for item in source_doc["tests"])
                ):
                    suite_path = case.source_ref
            except Exception:
                suite_path = None

            unresolved = (
                ["parameter values are not stored in run provenance"]
                if case.row_index is not None
                else []
            )
            return {
                "state": state,
                "definition": _project_test(payload_dict),
                "governance": governance,
                "executable": False,
                "source_ref": case.source_ref,
                "suite_path": suite_path,
                "unresolved": unresolved,
                "row_index": case.row_index,
                "requires_acknowledgment": state != "current" or bool(unresolved),
            }
        except FileNotFoundError:
            return {
                "state": "missing",
                "definition": None,
                "unresolved": ["source file missing"],
            }
        except Exception:
            return {
                "state": "missing",
                "definition": None,
                "unresolved": ["source unavailable"],
            }

    @router.get("/api/mutation-reports/{report_id}/targets")
    def mutation_targets(report_id: str) -> dict[str, Any]:
        if not _REPORT_ID.fullmatch(report_id):
            raise HTTPException(404, detail={"code": "report_not_found"})
        manager = DatabaseManager(config.db_path)
        try:
            record = JobRepository(manager).get_mutation_report(report_id)
        finally:
            manager.close()
        if record is None:
            raise HTTPException(404, detail={"code": "report_not_found"})
        nav = record.target_navigation or []
        targets = []
        for item in nav[:200]:
            surviving = _survivors_for_target(record.report, item["target_id"])
            targets.append(
                {
                    "target_id": item["target_id"],
                    "test_name": item["test_name"],
                    "module": item["module"],
                    "row_index": item["row_index"],
                    "source_state": "no_provenance"
                    if not item.get("source_ref")
                    else "available",
                    "surviving_categories": surviving,
                    "hint": "Review whether mutated fields are required"
                    if surviving
                    else None,
                }
            )
        return {"report_id": report_id, "targets": targets, "truncated": len(nav) > 200}

    @router.get("/api/mutation-reports/{report_id}/targets/{target_id}")
    def mutation_target(report_id: str, target_id: str) -> dict[str, Any]:
        if not _REPORT_ID.fullmatch(report_id) or not re.fullmatch(
            r"[a-f0-9]{16}", target_id
        ):
            raise HTTPException(404, detail={"code": "target_not_found"})
        manager = DatabaseManager(config.db_path)
        try:
            record = JobRepository(manager).get_mutation_report(report_id)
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
            if not record.run_id:
                return {
                    "target": {
                        key: value
                        for key, value in item.items()
                        if key != "source_fingerprint"
                    },
                    "source_state": "no_provenance",
                    "case_index": None,
                    "navigation": None,
                }
            run = RunRepository(manager).get_run(record.run_id)
        finally:
            manager.close()
        safe_item = {
            key: value for key, value in item.items() if key != "source_fingerprint"
        }
        if run is None:
            return {
                "target": safe_item,
                "source_state": "no_provenance",
                "case_index": None,
                "navigation": None,
            }
        indices = [
            index
            for index, case in enumerate(run.results)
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
        query = f"case_index={case_index}"
        if item["row_index"] is not None:
            query += f"&row_index={item['row_index']}"
        return {
            "target": safe_item,
            "source_state": "available" if item.get("source_ref") else "no_provenance",
            "case_index": case_index,
            "navigation": {
                "run_id": record.run_id,
                "case_index": case_index,
                "row_index": item["row_index"],
            },
            "source_resolution_path": f"/api/runs/{record.run_id}/cases/definition?{query}",
        }

    return router
