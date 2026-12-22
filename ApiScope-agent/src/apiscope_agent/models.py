"""Domain and wire models for the ApiScope Local Runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)


class RunnerError(Exception):
    """Base exception for ApiScope Local Runner failures."""

    def __init__(self, message: str, error_code: str = "runner_error") -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code


class ContractVersionMismatchError(RunnerError):
    """Raised when the cloud server rejects or mismatches contract version 1.0."""

    def __init__(self, message: str) -> None:
        super().__init__(message, error_code="contract_version_unsupported")


class RunnerUnauthorizedError(RunnerError):
    """Raised when the runner token is revoked or unauthorized (HTTP 401)."""

    def __init__(
        self, message: str = "Runner credentials rejected or revoked."
    ) -> None:
        super().__init__(message, error_code="runner_unauthorized")


class AttemptConflictError(RunnerError):
    """Raised when a job attempt lease expired, conflicted, or was reaped (HTTP 409)."""

    def __init__(
        self, message: str = "Job attempt lease conflicted or expired."
    ) -> None:
        super().__init__(message, error_code="attempt_conflict")


class CloudCommunicationError(RunnerError):
    """Raised for transient network or 5xx errors talking to the cloud API."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = True,
        error_code: str = "cloud_communication_error",
    ) -> None:
        super().__init__(message, error_code=error_code)
        self.status_code = status_code
        self.retryable = retryable


class LocalAuthorizationError(RunnerError):
    """Raised when target origin or execution policy fails local authorization."""

    def __init__(
        self, message: str, error_code: str = "local_target_not_authorized"
    ) -> None:
        super().__init__(message, error_code=error_code)


class SnapshotIntegrityError(RunnerError):
    """Raised when a claimed job snapshot fails hash or structural verification."""

    def __init__(
        self, message: str, error_code: str = "snapshot_integrity_failed"
    ) -> None:
        super().__init__(message, error_code=error_code)


class SecretResolutionError(RunnerError):
    """Raised when a secretref:<key> reference cannot be resolved locally."""

    def __init__(
        self, message: str, error_code: str = "secret_resolution_failed"
    ) -> None:
        super().__init__(message, error_code=error_code)


class PollPolicy(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_interval_s: float = Field(default=2.0, gt=0.0, le=60.0)
    max_interval_s: float = Field(default=15.0, gt=0.0, le=300.0)
    jitter_ratio: float = Field(default=0.2, ge=0.0, le=0.5)


class PairResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    runner_id: StrictStr
    project_id: StrictStr
    runner_token: StrictStr
    contract_version: StrictStr
    target_mode: StrictStr = "local"
    target_origin: StrictStr | None = None
    poll_policy: PollPolicy = Field(default_factory=PollPolicy)
    heartbeat_interval_s: float = Field(default=15.0, gt=0.0, le=60.0)
    lease_ttl_s: float = Field(default=60.0, gt=0.0, le=600.0)


class JobClaimSnapshot(BaseModel):
    """Wire payload for a claimed job returned by POST /api/runners/claim."""

    model_config = ConfigDict(extra="allow")

    job_id: StrictStr = Field(min_length=1, max_length=128)
    attempt_id: StrictStr = Field(min_length=1, max_length=128)
    job_type: Literal[
        "suite_run", "contextual_suite", "manual_lab", "mutation_campaign"
    ]
    lease_expires_at: StrictStr
    snapshot_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    inputs_snapshot: dict[str, Any]
    execution_target_origin: StrictStr | None = None
    safety_policy: StrictStr | None = None
    environment_snapshot: dict[str, Any] | None = None


class ClaimResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    job: JobClaimSnapshot | None = None
    retry_after_s: float = Field(default=2.0, ge=0.0, le=300.0)


class HeartbeatResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    job_id: StrictStr
    attempt_id: StrictStr
    status: StrictStr
    cancel_requested: StrictBool
    lease_expires_at: StrictStr


class ProgressResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    accepted: StrictBool
    cancel_requested: StrictBool


class ResultAckResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    accepted: StrictBool
    duplicate: StrictBool
    final_status: StrictStr
    result_origin: StrictStr = "runner_reported"
    run_id: StrictStr | None = None
    mutation_report_id: StrictStr | None = None


@dataclass
class RunnerConfig:
    """Persisted local runner configuration and pairing credentials."""

    cloud_url: str | None = None
    runner_id: str | None = None
    project_id: str | None = None
    runner_token: str | None = field(default=None, repr=False)
    contract_version: str = "1.0"
    allowed_targets: list[str] = field(default_factory=list)
    secrets_file: str | None = None
    ca_bundle: str | None = None
    read_only: bool = False
    poll_base_interval_s: float = 2.0
    poll_max_interval_s: float = 15.0
    poll_jitter_ratio: float = 0.2
    heartbeat_interval_s: float = 15.0
    lease_ttl_s: float = 60.0
    request_timeout_s: float = 30.0

    def is_paired(self) -> bool:
        return bool(
            self.cloud_url and self.runner_id and self.project_id and self.runner_token
        )

    def masked_token(self) -> str | None:
        if not self.runner_token:
            return None
        prefix = self.runner_token[:8] if len(self.runner_token) >= 8 else "asr_"
        return f"{prefix}...****"

    def to_safe_summary(self) -> dict[str, Any]:
        return {
            "paired": self.is_paired(),
            "cloud_url": self.cloud_url,
            "runner_id": self.runner_id,
            "project_id": self.project_id,
            "runner_token": self.masked_token(),
            "contract_version": self.contract_version,
            "allowed_targets": list(self.allowed_targets),
            "secrets_file": self.secrets_file,
            "ca_bundle": self.ca_bundle,
            "read_only": self.read_only,
            "heartbeat_interval_s": self.heartbeat_interval_s,
            "lease_ttl_s": self.lease_ttl_s,
        }


@dataclass
class RunnerStatusState:
    """Local runtime status snapshot persisted to status.json (no secrets)."""

    state: str = "stopped"
    pid: int | None = None
    runner_id: str | None = None
    project_id: str | None = None
    cloud_url: str | None = None
    authorized_targets: list[str] = field(default_factory=list)
    active_job_id: str | None = None
    active_attempt_id: str | None = None
    last_job_id: str | None = None
    last_terminal_status: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    outcome_uncertain: bool = False
    token_revoked: bool = False
    updated_at: str | None = None
    jobs_completed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "pid": self.pid,
            "runner_id": self.runner_id,
            "project_id": self.project_id,
            "cloud_url": self.cloud_url,
            "authorized_targets": list(self.authorized_targets),
            "active_job_id": self.active_job_id,
            "active_attempt_id": self.active_attempt_id,
            "last_job_id": self.last_job_id,
            "last_terminal_status": self.last_terminal_status,
            "last_error_code": self.last_error_code,
            "last_error_message": self.last_error_message,
            "outcome_uncertain": self.outcome_uncertain,
            "token_revoked": self.token_revoked,
            "updated_at": self.updated_at,
            "jobs_completed": self.jobs_completed,
        }


@dataclass
class ExecutionOutcome:
    """Sanitized outcome produced by executing one claimed job."""

    terminal_status: Literal["COMPLETED", "FAILED", "CANCELED"]
    error_code: str | None = None
    error_message: str | None = None
    run_payload: dict[str, Any] | None = None
    mutation_payload: dict[str, Any] | None = None
    evidence_omitted: bool = False
    omitted_evidence_reasons: list[str] = field(default_factory=list)
    policy_blocked: bool = False
    dispatch_attempted: bool = False
    # Used for finite numeric checks when constructing submission
    raw_extra: StrictInt | StrictFloat | None = None
