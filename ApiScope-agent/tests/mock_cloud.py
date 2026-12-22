"""Exact Phase 4B B2.0 wire-contract mocked Cloud server for runner tests."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from apiscope.core.provenance import canonical_fingerprint
from apiscope.data.repositories import (
    _validate_mutation_report_shape,
    validate_target_navigation,
)


class PairBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pairing_code: StrictStr = Field(min_length=1, max_length=128)
    contract_version: StrictStr = Field(min_length=1, max_length=16)
    agent_version: StrictStr = Field(min_length=1, max_length=64)
    platform: StrictStr = Field(min_length=1, max_length=64)


class ClaimBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agent_version: StrictStr = Field(min_length=1, max_length=64)


class HeartbeatBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    attempt_id: StrictStr = Field(min_length=1, max_length=128)


class ProgressBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    attempt_id: StrictStr = Field(min_length=1, max_length=128)
    seq: StrictInt = Field(ge=1)
    current: StrictInt = Field(ge=0)
    total: StrictInt | None = Field(default=None, ge=0)
    stage: StrictStr = Field(min_length=1, max_length=64)
    message: StrictStr = Field(max_length=240)


@dataclass
class MockJobRecord:
    job_id: str
    job_type: str
    inputs_snapshot: dict[str, Any]
    snapshot_sha256: str
    execution_target_origin: str | None = None
    safety_policy: str = "READ_ONLY"
    environment_snapshot: dict[str, Any] | None = None
    status: str = "QUEUED"
    runner_id: str | None = None
    attempt_id: str | None = None
    lease_expires_at: datetime | None = None
    cancel_requested: bool = False
    last_seq: int = 0
    last_current: int = 0
    progress_events: list[dict[str, Any]] = field(default_factory=list)
    heartbeat_count: int = 0
    idempotency_keys: set[str] = field(default_factory=set)
    submitted_payloads: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None
    mutation_report_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    outcome_uncertain: bool = False


class MockCloudState:
    """In-memory stateful simulation of ApiScope Cloud B2.0 runner protocol."""

    def __init__(self, *, project_id: str | None = None) -> None:
        self.lock = threading.Lock()
        self.project_id = project_id or str(uuid.uuid4())
        self.pairing_codes: dict[str, dict[str, Any]] = {}
        self.runners: dict[str, dict[str, Any]] = {}
        self.token_to_runner: dict[str, str] = {}
        self.jobs: dict[str, MockJobRecord] = {}
        self.queue: list[str] = []
        self.max_active_runners = 5
        self.lease_ttl_s = 60.0
        self.heartbeat_interval_s = 15.0
        # Fault injection knobs for tests
        self.force_contract_version_in_pair: str | None = None
        self.reject_contract_header: bool = False
        self.result_transient_failures: list[int] = []  # e.g. [503]
        self.drop_response_after_commit_once: bool = False
        self.auto_cancel_after_heartbeats: int | None = None
        self.auto_cancel_on_progress_seq: int | None = None

    def create_pairing_code(
        self,
        name: str = "local-dev",
        *,
        expires_in_s: float = 600.0,
        code: str | None = None,
    ) -> str:
        raw = code or f"agp_{secrets.token_urlsafe(24)}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        now = datetime.now(UTC)
        with self.lock:
            self.pairing_codes[digest] = {
                "name": name,
                "used": False,
                "expires_at": now + timedelta(seconds=expires_in_s),
            }
        return raw

    def enqueue_job(
        self,
        *,
        job_type: str,
        inputs_snapshot: dict[str, Any],
        execution_target_origin: str | None = None,
        safety_policy: str = "READ_ONLY",
        environment_snapshot: dict[str, Any] | None = None,
        snapshot_sha256: str | None = None,
        job_id: str | None = None,
    ) -> MockJobRecord:
        jid = job_id or str(uuid.uuid4())
        digest = snapshot_sha256 or canonical_fingerprint(inputs_snapshot)
        rec = MockJobRecord(
            job_id=jid,
            job_type=job_type,
            inputs_snapshot=inputs_snapshot,
            snapshot_sha256=digest,
            execution_target_origin=execution_target_origin,
            safety_policy=safety_policy,
            environment_snapshot=environment_snapshot,
        )
        with self.lock:
            self.jobs[jid] = rec
            self.queue.append(jid)
        return rec

    def revoke_runner(self, runner_id: str) -> None:
        with self.lock:
            runner = self.runners[runner_id]
            runner["status"] = "REVOKED"
            runner["revoked_at"] = datetime.now(UTC).isoformat()
            for job in self.jobs.values():
                if job.runner_id == runner_id and job.status in {
                    "CLAIMED",
                    "RUNNING",
                    "CANCELING",
                }:
                    if job.status == "CANCELING":
                        job.status = "CANCELED"
                    else:
                        job.status = "FAILED"
                        job.error_code = "runner_revoked_outcome_unknown"
                        job.outcome_uncertain = True

    def expire_leases(self, now: datetime | None = None) -> None:
        ref = now or datetime.now(UTC)
        with self.lock:
            for job in self.jobs.values():
                if (
                    job.status in {"CLAIMED", "RUNNING", "CANCELING"}
                    and job.lease_expires_at is not None
                    and ref >= job.lease_expires_at
                ):
                    if job.status == "CANCELING":
                        job.status = "CANCELED"
                        job.error_code = "runner_disconnected_during_cancel"
                    else:
                        job.status = "FAILED"
                        job.error_code = "runner_lease_expired_outcome_unknown"
                        job.outcome_uncertain = True

    def force_expire_job_lease(self, job_id: str) -> None:
        with self.lock:
            job = self.jobs[job_id]
            job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        self.expire_leases()

    def request_cancel(self, job_id: str) -> None:
        with self.lock:
            job = self.jobs[job_id]
            job.cancel_requested = True
            if job.status in {"CLAIMED", "RUNNING"}:
                job.status = "CANCELING"


def build_mock_cloud_app(state: MockCloudState) -> FastAPI:
    """Create a FastAPI app enforcing the exact B2.0 runner wire contract."""
    app = FastAPI()

    @app.exception_handler(RequestValidationError)
    async def validation_err(
        _req: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            {"detail": {"code": "invalid_request"}},
            status_code=422,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.middleware("http")
    async def bounds_and_headers(request: Request, call_next):
        max_bytes = (
            2 * 1024 * 1024 if request.url.path.endswith("/result") else 32 * 1024
        )
        body = await request.body()
        if len(body) > max_bytes:
            return JSONResponse(
                {"detail": {"code": "payload_too_large"}},
                status_code=413,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        # Reject NaN/Infinity in JSON body
        if body:
            try:
                json.loads(
                    body.decode("utf-8"),
                    parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
                )
            except Exception:
                return JSONResponse(
                    {"detail": {"code": "invalid_request"}},
                    status_code=422,
                    headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                    },
                )
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    def check_contract(request: Request) -> None:
        if (
            state.reject_contract_header
            or request.headers.get("X-ApiScope-Contract") != "1.0"
        ):
            raise HTTPException(426, detail={"code": "contract_version_unsupported"})

    def authenticate_runner(request: Request) -> dict[str, Any]:
        check_contract(request)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise HTTPException(401, detail={"code": "runner_unauthorized"})
        raw_tok = auth[len("Bearer ") :]
        tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        with state.lock:
            for digest, rid in state.token_to_runner.items():
                if hmac.compare_digest(digest, tok_hash):
                    runner = state.runners[rid]
                    if runner["status"] != "ACTIVE":
                        raise HTTPException(401, detail={"code": "runner_unauthorized"})
                    runner["last_seen_at"] = datetime.now(UTC).isoformat()
                    return runner
        raise HTTPException(401, detail={"code": "runner_unauthorized"})

    @app.post("/api/runners/pair", status_code=201)
    def pair(payload: PairBody, request: Request):
        check_contract(request)
        if payload.contract_version != "1.0" or state.reject_contract_header:
            raise HTTPException(426, detail={"code": "contract_version_unsupported"})
        code_hash = hashlib.sha256(payload.pairing_code.encode("utf-8")).hexdigest()
        now = datetime.now(UTC)
        with state.lock:
            entry = state.pairing_codes.get(code_hash)
            if entry is None or entry["used"] or now >= entry["expires_at"]:
                raise HTTPException(401, detail={"code": "invalid_pairing_code"})
            active_count = sum(
                1 for r in state.runners.values() if r["status"] == "ACTIVE"
            )
            if active_count >= state.max_active_runners:
                raise HTTPException(409, detail={"code": "pairing_limit_reached"})
            entry["used"] = True
            runner_id = str(uuid.uuid4())
            raw_token = f"asr_{secrets.token_urlsafe(32)}"
            tok_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            state.runners[runner_id] = {
                "runner_id": runner_id,
                "project_id": state.project_id,
                "name": entry["name"],
                "status": "ACTIVE",
                "contract_version": payload.contract_version,
                "agent_version": payload.agent_version,
                "platform": payload.platform,
                "last_seen_at": now.isoformat(),
            }
            state.token_to_runner[tok_hash] = runner_id
        return {
            "runner_id": runner_id,
            "project_id": state.project_id,
            "runner_token": raw_token,
            "contract_version": state.force_contract_version_in_pair or "1.0",
            "target_mode": "local",
            "target_origin": None,
            "poll_policy": {
                "base_interval_s": 0.05,
                "max_interval_s": 0.2,
                "jitter_ratio": 0.1,
            },
            "heartbeat_interval_s": state.heartbeat_interval_s,
            "lease_ttl_s": state.lease_ttl_s,
        }

    @app.post("/api/runners/claim")
    def claim(payload: ClaimBody, request: Request):
        _ = payload
        runner = authenticate_runner(request)
        state.expire_leases()
        now = datetime.now(UTC)
        with state.lock:
            has_active = any(
                j.runner_id == runner["runner_id"]
                and j.status in {"CLAIMED", "RUNNING", "CANCELING"}
                for j in state.jobs.values()
            )
            if has_active:
                raise HTTPException(409, detail={"code": "runner_busy"})
            while state.queue:
                jid = state.queue.pop(0)
                job = state.jobs[jid]
                if job.status != "QUEUED":
                    continue
                job.status = "CLAIMED"
                job.runner_id = runner["runner_id"]
                job.attempt_id = str(uuid.uuid4())
                job.lease_expires_at = now + timedelta(seconds=state.lease_ttl_s)
                return {
                    "job": {
                        "job_id": job.job_id,
                        "attempt_id": job.attempt_id,
                        "job_type": job.job_type,
                        "lease_expires_at": job.lease_expires_at.isoformat(),
                        "snapshot_sha256": job.snapshot_sha256,
                        "inputs_snapshot": job.inputs_snapshot,
                        "execution_target_origin": job.execution_target_origin,
                        "safety_policy": job.safety_policy,
                        "environment_snapshot": job.environment_snapshot,
                    },
                    "retry_after_s": 0.05,
                }
        return {"job": None, "retry_after_s": 0.05}

    @app.post("/api/runners/jobs/{job_id}/heartbeat")
    def heartbeat(job_id: str, payload: HeartbeatBody, request: Request):
        runner = authenticate_runner(request)
        state.expire_leases()
        now = datetime.now(UTC)
        with state.lock:
            job = state.jobs.get(job_id)
            if job is None:
                raise HTTPException(404, detail={"code": "not_found"})
            if (
                job.runner_id != runner["runner_id"]
                or job.attempt_id != payload.attempt_id
                or job.status not in {"CLAIMED", "RUNNING", "CANCELING"}
            ):
                raise HTTPException(409, detail={"code": "attempt_conflict"})
            if job.status == "CLAIMED":
                job.status = "RUNNING"
            job.heartbeat_count += 1
            if (
                state.auto_cancel_after_heartbeats is not None
                and job.heartbeat_count >= state.auto_cancel_after_heartbeats
            ):
                job.cancel_requested = True
                job.status = "CANCELING"
            job.lease_expires_at = now + timedelta(seconds=state.lease_ttl_s)
            return {
                "job_id": job.job_id,
                "attempt_id": job.attempt_id,
                "status": "CANCELING" if job.cancel_requested else "RUNNING",
                "cancel_requested": job.cancel_requested,
                "lease_expires_at": job.lease_expires_at.isoformat(),
            }

    @app.post("/api/runners/jobs/{job_id}/progress")
    def progress(job_id: str, payload: ProgressBody, request: Request):
        runner = authenticate_runner(request)
        state.expire_leases()
        with state.lock:
            job = state.jobs.get(job_id)
            if job is None:
                raise HTTPException(404, detail={"code": "not_found"})
            if (
                job.runner_id != runner["runner_id"]
                or job.attempt_id != payload.attempt_id
                or job.status not in {"CLAIMED", "RUNNING", "CANCELING"}
            ):
                raise HTTPException(409, detail={"code": "attempt_conflict"})
            if job.status == "CLAIMED":
                job.status = "RUNNING"
            if payload.seq > job.last_seq:
                if payload.current < job.last_current:
                    raise HTTPException(422, detail={"code": "invalid_request"})
                if payload.total is not None and payload.current > payload.total:
                    raise HTTPException(422, detail={"code": "invalid_request"})
                job.last_seq = payload.seq
                job.last_current = payload.current
                job.progress_events.append(payload.model_dump())
                if (
                    state.auto_cancel_on_progress_seq is not None
                    and payload.seq >= state.auto_cancel_on_progress_seq
                ):
                    job.cancel_requested = True
                    job.status = "CANCELING"
            return {"accepted": True, "cancel_requested": job.cancel_requested}

    @app.post("/api/runners/jobs/{job_id}/result")
    def submit_result(job_id: str, payload: dict[str, Any], request: Request):
        runner = authenticate_runner(request)
        state.expire_leases()

        with state.lock:
            if state.result_transient_failures:
                code = state.result_transient_failures.pop(0)
                raise HTTPException(code, detail={"code": "transient_error"})

            job = state.jobs.get(job_id)
            if job is None:
                raise HTTPException(404, detail={"code": "not_found"})

            attempt_id = payload.get("attempt_id")
            idem_key = payload.get("idempotency_key")
            snap_sha = payload.get("snapshot_sha256")
            if (
                not isinstance(attempt_id, str)
                or not isinstance(idem_key, str)
                or not isinstance(snap_sha, str)
            ):
                raise HTTPException(422, detail={"code": "invalid_request"})

            if idem_key in job.idempotency_keys and attempt_id == job.attempt_id:
                return {
                    "accepted": True,
                    "duplicate": True,
                    "final_status": job.status,
                    "result_origin": "runner_reported",
                    "run_id": job.run_id,
                    "mutation_report_id": job.mutation_report_id,
                }

            if (
                job.runner_id != runner["runner_id"]
                or job.attempt_id != attempt_id
                or job.snapshot_sha256 != snap_sha
                or job.status not in {"CLAIMED", "RUNNING", "CANCELING"}
            ):
                raise HTTPException(409, detail={"code": "attempt_conflict"})

            terminal = payload.get("terminal_status")
            if terminal not in {"COMPLETED", "FAILED", "CANCELED"}:
                raise HTTPException(422, detail={"code": "invalid_request"})

            run_data = payload.get("run")
            if run_data is not None:
                if not isinstance(run_data, dict):
                    raise HTTPException(422, detail={"code": "invalid_request"})
                cases = run_data.get("cases")
                if not isinstance(cases, list) or len(cases) > 2000:
                    raise HTTPException(422, detail={"code": "invalid_request"})
                for case in cases:
                    if "response_body" in case:
                        raise HTTPException(422, detail={"code": "raw_body_forbidden"})
                if run_data.get("total_tests") != len(cases):
                    raise HTTPException(422, detail={"code": "invalid_request"})
                job.run_id = run_data.get("run_id")

            mut_data = payload.get("mutation")
            if mut_data is not None:
                if not isinstance(mut_data, dict):
                    raise HTTPException(422, detail={"code": "invalid_request"})
                _validate_mutation_report_shape(mut_data["report"])
                validate_target_navigation(mut_data.get("target_navigation"))
                job.mutation_report_id = mut_data.get("report_id")

            job.idempotency_keys.add(idem_key)
            job.submitted_payloads.append(payload)
            job.status = terminal
            job.error_code = payload.get("error_code")
            job.error_message = payload.get("error_message")

            drop_once = state.drop_response_after_commit_once
            if drop_once:
                state.drop_response_after_commit_once = False

        if drop_once:
            # Simulate network failure after server already committed
            raise httpx.ReadTimeout("Simulated response drop after server commit")

        return {
            "accepted": True,
            "duplicate": False,
            "final_status": job.status,
            "result_origin": "runner_reported",
            "run_id": job.run_id,
            "mutation_report_id": job.mutation_report_id,
        }

    return app


class SyncASGITransport(httpx.BaseTransport):
    """Thread-safe synchronous httpx.BaseTransport wrapping a FastAPI ASGI app."""

    def __init__(self, app: FastAPI) -> None:
        self._asgi = httpx.ASGITransport(app=app)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        async def _dispatch() -> httpx.Response:
            async_req = httpx.Request(
                method=request.method,
                url=request.url,
                headers=request.headers,
                content=request.read(),
            )
            resp = await self._asgi.handle_async_request(async_req)
            body = await resp.aread()
            await resp.aclose()
            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                content=body,
                request=request,
            )

        return anyio.run(_dispatch)

    def close(self) -> None:
        return None


def make_cloud_transport(app: FastAPI) -> httpx.BaseTransport:
    """Wrap the mock FastAPI server in a synchronous ASGI transport."""
    return SyncASGITransport(app)
