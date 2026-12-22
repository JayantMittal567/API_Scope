"""Outbound-only HTTPS client for ApiScope Cloud Runner protocol (v1.0)."""

from __future__ import annotations

import json
import platform
import time
from collections.abc import Callable
from typing import Any

import httpx

from apiscope_agent import __version__
from apiscope_agent.constants import (
    CONTRACT_HEADER,
    CONTRACT_VERSION,
    DEFAULT_HTTP_CONNECT_TIMEOUT_S,
    DEFAULT_HTTP_POOL_TIMEOUT_S,
    DEFAULT_HTTP_READ_TIMEOUT_S,
    DEFAULT_HTTP_WRITE_TIMEOUT_S,
    MAX_CONTROL_BODY_BYTES,
    RESULT_RETRY_BACKOFFS_S,
)
from apiscope_agent.models import (
    AttemptConflictError,
    ClaimResponse,
    CloudCommunicationError,
    ContractVersionMismatchError,
    HeartbeatResponse,
    PairResponse,
    ProgressResponse,
    ResultAckResponse,
    RunnerError,
    RunnerUnauthorizedError,
)
from apiscope_agent.policy import normalize_cloud_url


def _extract_error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except Exception:
        return None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, dict) and isinstance(detail.get("code"), str):
            return detail["code"]
        if isinstance(payload.get("code"), str):
            return payload["code"]
    return None


class CloudRunnerClient:
    """Secure outbound-only HTTPS client talking to /api/runners/*."""

    def __init__(
        self,
        cloud_url: str,
        *,
        runner_token: str | None = None,
        ca_bundle: str | None = None,
        timeout_s: float = DEFAULT_HTTP_READ_TIMEOUT_S,
        transport: httpx.BaseTransport | None = None,
        sleep_func: Callable[[float], None] = time.sleep,
        agent_version: str = __version__,
    ) -> None:
        self.cloud_url = normalize_cloud_url(cloud_url)
        self.runner_token = runner_token
        self.agent_version = agent_version[:64]
        self.sleep_func = sleep_func

        bounded_timeout = max(1.0, min(float(timeout_s), 60.0))
        verify: bool | str = ca_bundle if ca_bundle else True
        if verify is False:  # pragma: no cover - defensive guard
            raise ValueError("TLS verification cannot be disabled.")

        self._client = httpx.Client(
            base_url=self.cloud_url,
            verify=verify,
            follow_redirects=False,
            transport=transport,
            timeout=httpx.Timeout(
                connect=min(DEFAULT_HTTP_CONNECT_TIMEOUT_S, bounded_timeout),
                read=bounded_timeout,
                write=min(DEFAULT_HTTP_WRITE_TIMEOUT_S, bounded_timeout),
                pool=min(DEFAULT_HTTP_POOL_TIMEOUT_S, bounded_timeout),
            ),
            headers={
                CONTRACT_HEADER: CONTRACT_VERSION,
                "User-Agent": f"apiscope-agent/{self.agent_version}",
                "Accept": "application/json",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> CloudRunnerClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _auth_headers(self) -> dict[str, str]:
        if not self.runner_token:
            raise RunnerUnauthorizedError(
                "Runner is not paired (missing runner token)."
            )
        return {"Authorization": f"Bearer {self.runner_token}"}

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        authenticated: bool = True,
        max_response_bytes: int = MAX_CONTROL_BODY_BYTES,
    ) -> dict[str, Any]:
        headers = self._auth_headers() if authenticated else {}
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        headers["Content-Type"] = "application/json"

        try:
            response = self._client.post(path, content=encoded, headers=headers)
        except httpx.TimeoutException as exc:
            raise CloudCommunicationError(
                f"Cloud request timed out on {path}: {type(exc).__name__}",
                retryable=True,
            ) from exc
        except httpx.TransportError as exc:
            raise CloudCommunicationError(
                f"Cloud transport failure on {path}: {type(exc).__name__}",
                retryable=True,
            ) from exc

        if len(response.content) > max_response_bytes:
            raise CloudCommunicationError(
                f"Cloud response on {path} exceeded {max_response_bytes} byte limit.",
                status_code=response.status_code,
                retryable=False,
            )

        code = _extract_error_code(response)
        status = response.status_code

        if status == 426 or code == "contract_version_unsupported":
            raise ContractVersionMismatchError(
                "Cloud rejected runner contract version "
                f"'{CONTRACT_VERSION}'; upgrade or align agent version."
            )
        if status == 401:
            if code == "invalid_pairing_code":
                raise RunnerError(
                    "Invalid or expired pairing code.",
                    error_code="invalid_pairing_code",
                )
            raise RunnerUnauthorizedError(
                f"Runner token rejected by cloud ({code or 'runner_unauthorized'})."
            )
        if status == 409:
            if code == "attempt_conflict":
                raise AttemptConflictError(
                    "Cloud rejected stale or expired job attempt."
                )
            raise RunnerError(
                f"Cloud conflict on {path}: {code or 'conflict'}",
                error_code=code or "conflict",
            )
        if status in {404, 413, 422}:
            raise RunnerError(
                f"Cloud rejected request on {path} (HTTP {status}: {code or 'rejected'}).",
                error_code=code or f"http_{status}",
            )
        if 500 <= status <= 599 or status == 429:
            raise CloudCommunicationError(
                f"Transient cloud error HTTP {status} on {path}.",
                status_code=status,
                retryable=True,
            )
        if not (200 <= status < 300):
            raise CloudCommunicationError(
                f"Unexpected cloud status HTTP {status} on {path}.",
                status_code=status,
                retryable=False,
            )

        try:
            body = response.json()
        except Exception as exc:
            raise CloudCommunicationError(
                f"Invalid JSON response from cloud on {path}.",
                status_code=status,
                retryable=True,
            ) from exc
        if not isinstance(body, dict):
            raise CloudCommunicationError(
                f"Unexpected non-object JSON response on {path}.",
                status_code=status,
                retryable=False,
            )
        return body

    def pair(self, pairing_code: str) -> PairResponse:
        """Exchange a single-use pairing code for a revocable runner credential."""
        code_clean = pairing_code.strip()
        if not code_clean:
            raise RunnerError(
                "Pairing code cannot be empty.", error_code="invalid_pairing_code"
            )

        plat = f"{platform.system()}-{platform.machine()}"[:64]
        raw = self._post_json(
            "/api/runners/pair",
            {
                "pairing_code": code_clean,
                "contract_version": CONTRACT_VERSION,
                "agent_version": self.agent_version,
                "platform": plat,
            },
            authenticated=False,
        )
        parsed = PairResponse.model_validate(raw)
        if parsed.contract_version != CONTRACT_VERSION:
            raise ContractVersionMismatchError(
                f"Cloud returned contract version '{parsed.contract_version}', "
                f"expected '{CONTRACT_VERSION}'."
            )
        self.runner_token = parsed.runner_token
        return parsed

    def claim(self) -> ClaimResponse:
        """Poll cloud for an immutable queued job."""
        raw = self._post_json(
            "/api/runners/claim",
            {"agent_version": self.agent_version},
            authenticated=True,
        )
        return ClaimResponse.model_validate(raw)

    def heartbeat(self, job_id: str, attempt_id: str) -> HeartbeatResponse:
        """Renew active job lease and retrieve cooperative cancellation state."""
        raw = self._post_json(
            f"/api/runners/jobs/{job_id}/heartbeat",
            {"attempt_id": attempt_id},
            authenticated=True,
        )
        return HeartbeatResponse.model_validate(raw)

    def progress(
        self,
        job_id: str,
        *,
        attempt_id: str,
        seq: int,
        current: int,
        total: int | None,
        stage: str,
        message: str,
    ) -> ProgressResponse:
        """Send monotonic progress update and check cancellation flag."""
        raw = self._post_json(
            f"/api/runners/jobs/{job_id}/progress",
            {
                "attempt_id": attempt_id,
                "seq": seq,
                "current": current,
                "total": total,
                "stage": stage,
                "message": message,
            },
            authenticated=True,
        )
        return ProgressResponse.model_validate(raw)

    def submit_result(
        self,
        job_id: str,
        submission: dict[str, Any],
        *,
        retry_backoffs_s: tuple[float, ...] = RESULT_RETRY_BACKOFFS_S,
        should_stop_retrying: Callable[[], bool] | None = None,
    ) -> ResultAckResponse:
        """Idempotently submit sanitized job result with bounded retry on transient errors.

        Never retries 401/404/409/413/422/426; only retries transient network/5xx/429
        failures using the exact same attempt_id and idempotency_key.
        """
        path = f"/api/runners/jobs/{job_id}/result"
        attempts = (0.0, *retry_backoffs_s)
        last_exc: Exception | None = None

        for idx, delay in enumerate(attempts):
            if idx > 0:
                if should_stop_retrying is not None and should_stop_retrying():
                    break
                if delay > 0:
                    self.sleep_func(delay)
                if should_stop_retrying is not None and should_stop_retrying():
                    break
            try:
                raw = self._post_json(path, submission, authenticated=True)
                return ResultAckResponse.model_validate(raw)
            except CloudCommunicationError as exc:
                last_exc = exc
                if not exc.retryable:
                    raise
                continue

        assert last_exc is not None
        raise last_exc
