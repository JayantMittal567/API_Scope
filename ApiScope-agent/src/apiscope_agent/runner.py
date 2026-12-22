"""Foreground runner loop: claiming, heartbeats, progress, cancellation, and idempotent submission."""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from apiscope.core.logging_config import redact_sensitive_text
from apiscope_agent.client import CloudRunnerClient
from apiscope_agent.config import (
    atomic_write_text,
    pid_file_path,
    stop_signal_path,
    write_status_state,
)
from apiscope_agent.constants import (
    MAX_PROGRESS_MESSAGE_BYTES,
    MAX_STAGE_CHARS,
    RESULT_RETRY_BACKOFFS_S,
)
from apiscope_agent.executor import JobExecutor
from apiscope_agent.models import (
    AttemptConflictError,
    CloudCommunicationError,
    ContractVersionMismatchError,
    JobClaimSnapshot,
    RunnerConfig,
    RunnerError,
    RunnerStatusState,
    RunnerUnauthorizedError,
)
from apiscope_agent.sanitizer import truncate_utf8

logger = logging.getLogger("apiscope_agent.runner")


def _parse_lease_deadline(raw_ts: str | None) -> datetime | None:
    """Parse an ISO-8601 timezone-aware lease deadline into UTC, or return None if invalid."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw_ts.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


class MonotonicProgressSender:
    """Thread-safe monotonic progress forwarder that checks cooperative cancel."""

    def __init__(
        self,
        *,
        client: CloudRunnerClient,
        job_id: str,
        attempt_id: str,
        cancel_event: threading.Event,
        revoked_event: threading.Event,
        lease_lost_event: threading.Event,
    ) -> None:
        self._client = client
        self._job_id = job_id
        self._attempt_id = attempt_id
        self._cancel_event = cancel_event
        self._revoked_event = revoked_event
        self._lease_lost_event = lease_lost_event
        self._lock = threading.Lock()
        self._seq = 0
        self._last_current = 0

    def send(
        self,
        current: int,
        total: int | None,
        stage: str,
        message: str,
    ) -> None:
        with self._lock:
            self._seq += 1
            seq = self._seq
            safe_current = max(self._last_current, max(0, int(current)))
            safe_total: int | None = None
            if total is not None:
                safe_total = max(0, int(total))
                safe_current = min(safe_current, safe_total)
            self._last_current = safe_current

        safe_stage = (stage or "running").strip()[:MAX_STAGE_CHARS] or "running"
        cleaned_msg = redact_sensitive_text(message or "")
        safe_msg, _ = truncate_utf8(cleaned_msg, MAX_PROGRESS_MESSAGE_BYTES)

        try:
            resp = self._client.progress(
                self._job_id,
                attempt_id=self._attempt_id,
                seq=seq,
                current=safe_current,
                total=safe_total,
                stage=safe_stage,
                message=safe_msg,
            )
            if resp.cancel_requested:
                self._cancel_event.set()
        except RunnerUnauthorizedError:
            self._revoked_event.set()
            self._cancel_event.set()
        except AttemptConflictError:
            self._lease_lost_event.set()
            self._cancel_event.set()
        except (CloudCommunicationError, RunnerError) as exc:
            logger.debug(
                "Non-fatal progress update error: %s", redact_sensitive_text(str(exc))
            )


class RunnerAgent:
    """Coordinates foreground runner polling, execution, heartbeats, and lifecycle state."""

    def __init__(
        self,
        *,
        config: RunnerConfig,
        client: CloudRunnerClient,
        executor: JobExecutor,
        config_path: Path | None = None,
        result_retry_backoffs_s: tuple[float, ...] = RESULT_RETRY_BACKOFFS_S,
        sleep_func: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        now_func: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.executor = executor
        self.config_path = config_path
        self.result_retry_backoffs_s = result_retry_backoffs_s
        self.sleep_func = sleep_func
        self._rng = rng or random.Random()
        self._now_func = now_func or (lambda: datetime.now(UTC))
        self.stop_event = threading.Event()
        self.status = RunnerStatusState(
            state="starting",
            pid=os.getpid(),
            runner_id=config.runner_id,
            project_id=config.project_id,
            cloud_url=config.cloud_url,
            authorized_targets=list(executor.allowed_targets),
        )

    def _persist_status(self) -> None:
        if self.config_path is not None:
            try:
                write_status_state(self.config_path, self.status)
            except Exception as exc:
                logger.debug("Failed to write status state: %s", type(exc).__name__)

    def _check_stop_requested(self) -> bool:
        if self.stop_event.is_set():
            return True
        if self.config_path is not None and stop_signal_path(self.config_path).exists():
            self.stop_event.set()
            return True
        return False

    def request_stop(self) -> None:
        self.stop_event.set()

    def _compute_idle_wait(
        self, current_interval_s: float, retry_after_s: float
    ) -> float:
        base = max(current_interval_s, retry_after_s)
        jitter_ratio = max(0.0, min(self.config.poll_jitter_ratio, 0.5))
        factor = 1.0 + self._rng.uniform(-jitter_ratio, jitter_ratio)
        return max(0.01, min(self.config.poll_max_interval_s, base * factor))

    def _interruptible_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while not self._check_stop_requested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            step = min(remaining, 0.25)
            self.sleep_func(step)

    def process_claimed_job(self, claim: JobClaimSnapshot) -> bool:
        """Execute one claimed job with concurrent heartbeat and idempotent submission.

        Returns True if the runner may continue accepting future jobs, or False if the
        runner was revoked or encountered a fatal protocol mismatch.
        """
        initial_deadline = _parse_lease_deadline(claim.lease_expires_at)
        if initial_deadline is None:
            self.status.state = "idle"
            self.status.active_job_id = None
            self.status.active_attempt_id = None
            self.status.last_job_id = claim.job_id
            self.status.outcome_uncertain = False
            self.status.last_terminal_status = "LEASE_INVALID"
            self.status.last_error_code = "invalid_lease_deadline"
            self.status.last_error_message = (
                "Claimed job had a malformed lease deadline; refusing target dispatch."
            )
            self._persist_status()
            return True

        if self._now_func() >= initial_deadline:
            self.status.state = "idle"
            self.status.active_job_id = None
            self.status.active_attempt_id = None
            self.status.last_job_id = claim.job_id
            self.status.outcome_uncertain = False
            self.status.last_terminal_status = "LEASE_EXPIRED"
            self.status.last_error_code = "attempt_conflict"
            self.status.last_error_message = (
                "Claimed job lease was already expired before target dispatch."
            )
            self._persist_status()
            return True

        self.status.state = "executing"
        self.status.active_job_id = claim.job_id
        self.status.active_attempt_id = claim.attempt_id
        self._persist_status()

        cancel_event = threading.Event()
        revoked_event = threading.Event()
        lease_lost_event = threading.Event()
        hb_stop = threading.Event()
        lease_lock = threading.Lock()
        lease_deadline = [initial_deadline]

        def _is_lease_expired() -> bool:
            with lease_lock:
                deadline = lease_deadline[0]
            if self._now_func() >= deadline:
                lease_lost_event.set()
                return True
            return False

        def _update_lease_deadline(raw_ts: str | None) -> bool:
            parsed = _parse_lease_deadline(raw_ts)
            if parsed is None or self._now_func() >= parsed:
                lease_lost_event.set()
                cancel_event.set()
                return False
            with lease_lock:
                if parsed > lease_deadline[0]:
                    lease_deadline[0] = parsed
            return True

        def should_abort() -> bool:
            if _is_lease_expired():
                return True
            return (
                cancel_event.is_set()
                or revoked_event.is_set()
                or lease_lost_event.is_set()
                or self._check_stop_requested()
            )

        hb_interval = max(0.01, float(self.config.heartbeat_interval_s))
        lease_ttl = max(1.0, float(self.config.lease_ttl_s))
        last_hb_ok = [time.monotonic()]

        def heartbeat_worker() -> None:
            while not hb_stop.wait(hb_interval):
                if should_abort():
                    break
                try:
                    hb = self.client.heartbeat(claim.job_id, claim.attempt_id)
                    last_hb_ok[0] = time.monotonic()
                    if not _update_lease_deadline(hb.lease_expires_at):
                        break
                    if hb.cancel_requested or hb.status.upper() == "CANCELING":
                        cancel_event.set()
                        break
                except RunnerUnauthorizedError:
                    revoked_event.set()
                    cancel_event.set()
                    break
                except AttemptConflictError:
                    lease_lost_event.set()
                    cancel_event.set()
                    break
                except ContractVersionMismatchError:
                    cancel_event.set()
                    break
                except (CloudCommunicationError, RunnerError) as exc:
                    logger.warning(
                        "Heartbeat failed for job %s: %s",
                        claim.job_id,
                        redact_sensitive_text(str(exc)),
                    )
                    if (
                        _is_lease_expired()
                        or time.monotonic() - last_hb_ok[0] >= lease_ttl
                    ):
                        lease_lost_event.set()
                        cancel_event.set()
                        break

        hb_thread = threading.Thread(
            target=heartbeat_worker,
            name=f"heartbeat-{claim.job_id[:8]}",
            daemon=True,
        )
        hb_thread.start()

        progress_sender = MonotonicProgressSender(
            client=self.client,
            job_id=claim.job_id,
            attempt_id=claim.attempt_id,
            cancel_event=cancel_event,
            revoked_event=revoked_event,
            lease_lost_event=lease_lost_event,
        )

        try:
            # Target requests are executed at most ONCE here; never re-run on /result failure.
            outcome, submission = self.executor.execute_claim(
                claim,
                should_abort=should_abort,
                on_progress=progress_sender.send,
            )
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2.0)

        self.status.active_job_id = None
        self.status.active_attempt_id = None
        self.status.last_job_id = claim.job_id

        if revoked_event.is_set():
            self.status.state = "revoked"
            self.status.token_revoked = True
            self.status.outcome_uncertain = bool(outcome.dispatch_attempted)
            self.status.last_terminal_status = "REVOKED"
            self.status.last_error_code = "runner_unauthorized"
            self.status.last_error_message = (
                "Runner token was revoked during execution; outcome uncertain."
            )
            self._persist_status()
            return False

        if lease_lost_event.is_set() or _is_lease_expired():
            self.status.state = "idle"
            self.status.outcome_uncertain = True
            self.status.last_terminal_status = "LEASE_EXPIRED"
            self.status.last_error_code = "attempt_conflict"
            self.status.last_error_message = "Job lease expired or conflicted before result submission; outcome uncertain."
            self._persist_status()
            return True

        try:
            ack = self.client.submit_result(
                claim.job_id,
                submission,
                retry_backoffs_s=self.result_retry_backoffs_s,
                should_stop_retrying=lambda: (
                    revoked_event.is_set()
                    or lease_lost_event.is_set()
                    or _is_lease_expired()
                ),
            )
            self.status.state = "idle"
            self.status.last_terminal_status = ack.final_status
            self.status.last_error_code = outcome.error_code
            self.status.last_error_message = outcome.error_message
            self.status.outcome_uncertain = False
            self.status.jobs_completed += 1
            self._persist_status()
            return True
        except RunnerUnauthorizedError:
            self.status.state = "revoked"
            self.status.token_revoked = True
            self.status.outcome_uncertain = bool(outcome.dispatch_attempted)
            self.status.last_terminal_status = "REVOKED"
            self.status.last_error_code = "runner_unauthorized"
            self.status.last_error_message = (
                "Runner token was revoked prior to result acknowledgment."
            )
            self._persist_status()
            return False
        except AttemptConflictError:
            self.status.state = "idle"
            self.status.outcome_uncertain = True
            self.status.last_terminal_status = "LEASE_EXPIRED"
            self.status.last_error_code = "attempt_conflict"
            self.status.last_error_message = (
                "Cloud rejected late result due to expired or conflicting lease."
            )
            self._persist_status()
            return True
        except ContractVersionMismatchError as exc:
            self.status.state = "stopped"
            self.status.outcome_uncertain = True
            self.status.last_error_code = exc.error_code
            self.status.last_error_message = exc.message
            self._persist_status()
            return False
        except (CloudCommunicationError, RunnerError) as exc:
            self.status.state = "idle"
            self.status.outcome_uncertain = True
            self.status.last_terminal_status = "SUBMISSION_UNCERTAIN"
            self.status.last_error_code = exc.error_code
            self.status.last_error_message = redact_sensitive_text(exc.message)
            self._persist_status()
            return True

    def run_once(self) -> tuple[bool, bool]:
        """Run a single claim attempt (and execute if a job is returned).

        Returns (claimed_job, should_continue).
        """
        if self._check_stop_requested():
            return False, False
        claim_resp = self.client.claim()
        if claim_resp.job is None:
            return False, True
        should_continue = self.process_claimed_job(claim_resp.job)
        return True, should_continue

    def run_forever(
        self,
        *,
        once: bool = False,
        max_jobs: int | None = None,
    ) -> RunnerStatusState:
        """Run foreground polling and execution loop until stopped, revoked, or capped."""
        if not self.config.is_paired():
            raise RunnerError(
                "Runner is not paired. Run 'apiscope-agent pair' first.",
                error_code="runner_not_paired",
            )

        pid_path = pid_file_path(self.config_path) if self.config_path else None
        sig_path = stop_signal_path(self.config_path) if self.config_path else None
        if sig_path is not None:
            sig_path.unlink(missing_ok=True)
        if pid_path is not None:
            atomic_write_text(pid_path, str(os.getpid()), mode=0o600)

        idle_interval = max(0.01, float(self.config.poll_base_interval_s))
        handled_jobs = 0

        self.status.state = "idle"
        self.status.token_revoked = False
        self._persist_status()

        try:
            while not self._check_stop_requested():
                try:
                    claim_resp = self.client.claim()
                except RunnerUnauthorizedError as exc:
                    self.status.state = "revoked"
                    self.status.token_revoked = True
                    self.status.last_error_code = exc.error_code
                    self.status.last_error_message = exc.message
                    self._persist_status()
                    break
                except ContractVersionMismatchError as exc:
                    self.status.state = "stopped"
                    self.status.last_error_code = exc.error_code
                    self.status.last_error_message = exc.message
                    self._persist_status()
                    break
                except (CloudCommunicationError, RunnerError) as exc:
                    self.status.state = "idle"
                    self.status.last_error_code = exc.error_code
                    self.status.last_error_message = redact_sensitive_text(exc.message)
                    self._persist_status()
                    if once:
                        break
                    wait_s = self._compute_idle_wait(idle_interval, 0.0)
                    idle_interval = min(
                        self.config.poll_max_interval_s,
                        idle_interval * 2.0,
                    )
                    self._interruptible_sleep(wait_s)
                    continue

                if claim_resp.job is None:
                    if once:
                        break
                    wait_s = self._compute_idle_wait(
                        idle_interval, claim_resp.retry_after_s
                    )
                    idle_interval = min(
                        self.config.poll_max_interval_s,
                        idle_interval * 2.0,
                    )
                    self._interruptible_sleep(wait_s)
                    continue

                idle_interval = max(0.01, float(self.config.poll_base_interval_s))
                keep_running = self.process_claimed_job(claim_resp.job)
                handled_jobs += 1
                if not keep_running or once:
                    break
                if max_jobs is not None and handled_jobs >= max_jobs:
                    break
        finally:
            if self.status.state not in {"revoked"}:
                self.status.state = "stopped"
            self.status.pid = None
            self.status.active_job_id = None
            self.status.active_attempt_id = None
            self._persist_status()
            if sig_path is not None:
                sig_path.unlink(missing_ok=True)
            if pid_path is not None:
                pid_path.unlink(missing_ok=True)

        return self.status
