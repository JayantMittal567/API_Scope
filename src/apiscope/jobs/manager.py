"""Single-threaded SQLite job consumer with cooperative cancellation."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from apiscope.core.cancellation import JobCanceledError
from apiscope.core.config import AppConfig
from apiscope.core.exceptions import (
    DefinitionError,
    ExecutionSafetyError,
    PathTraversalError,
)
from apiscope.core.logging_config import redact_sensitive_text
from apiscope.core.run_service import RunService
from apiscope.core.safety import (
    PRODUCTION_ENVIRONMENTS,
    ExecutionMode,
    authorize_execution_policy,
)
from apiscope.core.suite_loader import load_suite_safely
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    JobPersistenceError,
    JobRecord,
    JobRepository,
    JobStateConflictError,
    PlanningApprovalRepository,
    RunRepository,
)
from apiscope.definitions.collection import validate_safe_path
from apiscope.definitions.environment import Environment, load_environment
from apiscope.jobs.mutation_inputs import load_mutation_inputs
from apiscope.orchestration.models import GuidedWorkflowOptions
from apiscope.orchestration.service import GuidedWorkflowService
from apiscope.planning.approval_service import PlanningApprovalService
from apiscope.planning.models import TestPlan
from apiscope.trust.mutation_proxy import (
    CaptureLimitError,
    ReplayCapture,
    run_mutation_campaign,
)

logger = logging.getLogger("apiscope.jobs")
_registry_lock = threading.Lock()
_active_database_paths: set[str] = set()


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text to a UTF-8 byte limit without splitting a code point."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


class JobManagerState(StrEnum):
    NEW = "NEW"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    STOPPED_LINGERING = "STOPPED_LINGERING"


class JobManager:
    """Own one daemon worker for a database path within this process."""

    def __init__(
        self,
        dashboard_config: Any,
        app_config: AppConfig | None,
        run_service_factory: Callable[[Callable[[float], None]], RunService]
        | None = None,
        *,
        repository: JobRepository | None = None,
        poll_interval: float = 1.0,
        run_repository_factory: Callable[
            [DatabaseManager], RunRepository
        ] = RunRepository,
        guided_service_factory: Callable[
            [], GuidedWorkflowService
        ] = GuidedWorkflowService,
    ) -> None:
        self.cfg = dashboard_config
        self.app_config = app_config
        self.db_path = str(dashboard_config.db_path)
        self._canonical_db_path = os.path.normcase(
            str(Path(self.db_path).resolve())
            if self.db_path != ":memory:"
            else ":memory:"
        )
        self._db_manager = DatabaseManager(self.db_path)
        self.repository = repository or JobRepository(self._db_manager)
        self.run_repository_factory = run_repository_factory
        self.guided_service_factory = guided_service_factory
        self.run_service_factory = run_service_factory
        self.poll_interval = min(5.0, max(0.05, poll_interval))
        self.wake_event = threading.Event()
        self.stop_event = threading.Event()
        self.active_jobs: dict[str, threading.Event] = {}
        self._active_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._state = JobManagerState.NEW
        self._thread: threading.Thread | None = None
        self._registered = False
        self._starting = False

    @property
    def state(self) -> JobManagerState:
        with self._lifecycle_lock:
            return self._state

    @property
    def worker_thread(self) -> threading.Thread | None:
        return self._thread

    def start(self) -> None:
        if self.db_path == ":memory:":
            raise RuntimeError("Background jobs require a file-backed database")
        with self._lifecycle_lock:
            if self._state != JobManagerState.NEW:
                raise RuntimeError(f"JobManager cannot start from {self._state}")
            with _registry_lock:
                if self._canonical_db_path in _active_database_paths:
                    raise RuntimeError("A JobManager already owns this database path")
                _active_database_paths.add(self._canonical_db_path)
                self._registered = True
            self._starting = True
        try:
            self.repository.recover_interrupted_jobs()
            try:
                self.repository.prune_terminal_jobs()
            except Exception as exc:
                logger.warning("Terminal job pruning failed: %s", type(exc).__name__)
            stopped_during_start = False
            with self._lifecycle_lock:
                self._starting = False
                if self.stop_event.is_set():
                    self._state = JobManagerState.STOPPED
                    self._release_registration()
                    stopped_during_start = True
                else:
                    self._state = JobManagerState.RUNNING
                    self._thread = threading.Thread(
                        target=self._worker_main,
                        name="apiscope-job-worker",
                        daemon=True,
                    )
                    self._thread.start()
            if stopped_during_start:
                raise RuntimeError("JobManager was stopped during startup")
        except Exception:
            with self._lifecycle_lock:
                self._starting = False
                self._release_registration()
                self._state = JobManagerState.STOPPED
            self._db_manager.close()
            raise

    def _release_registration(self) -> None:
        if self._registered:
            with _registry_lock:
                _active_database_paths.discard(self._canonical_db_path)
            self._registered = False

    def notify_new_job(self) -> None:
        self.wake_event.set()

    def cancel_job(self, job_id: str) -> JobRecord:
        result = self.repository.request_cancel(job_id)
        if result.status == "CANCELING":
            with self._active_lock:
                signal = self.active_jobs.get(job_id)
                if signal is not None:
                    signal.set()
        self.wake_event.set()
        return result

    def _worker_main(self) -> None:
        try:
            while not self.stop_event.is_set():
                try:
                    self._worker_loop()
                    return
                except JobCanceledError:
                    if self.stop_event.is_set():
                        return
                except Exception as exc:
                    logger.error(
                        "Job worker loop recovered from %s", type(exc).__name__
                    )
                try:
                    self._interruptible_wait(1.0)
                except JobCanceledError:
                    return
        finally:
            with self._lifecycle_lock:
                self._state = JobManagerState.STOPPED
                self._release_registration()
            self._db_manager.close()

    def _worker_loop(self) -> None:
        while True:
            if self.stop_event.is_set():
                return
            self.wake_event.clear()
            if self.stop_event.is_set():
                return
            with self._lifecycle_lock:
                if self.stop_event.is_set() or self._state != JobManagerState.RUNNING:
                    return
            if self.stop_event.is_set():
                return
            try:
                job = self.repository.claim_next_queued()
            except JobPersistenceError as exc:
                self._log_database_failure("claim", exc)
                self._interruptible_wait(1.0)
                continue
            if job is None:
                self.wake_event.wait(self.poll_interval)
                continue
            signal = threading.Event()
            with self._active_lock:
                self.active_jobs[job.job_id] = signal
            try:
                if self.stop_event.is_set():
                    return
                try:
                    latest = self._get_job_with_retry(job.job_id)
                except JobCanceledError:
                    return
                except JobPersistenceError as exc:
                    self._log_database_failure(
                        "claimed job lookup; leaving it for startup recovery", exc
                    )
                    return
                if latest is None:
                    logger.warning(
                        "Claimed job disappeared before execution; stopping worker"
                    )
                    return
                if latest.cancel_requested or latest.status == "CANCELING":
                    signal.set()
                with self._lifecycle_lock:
                    execution_authorized = (
                        not self.stop_event.is_set()
                        and self._state == JobManagerState.RUNNING
                    )
                if not execution_authorized:
                    return
                self._execute_job(latest, signal)
            except Exception as exc:
                self._handle_job_exception(job.job_id, signal, exc)
            finally:
                with self._active_lock:
                    self.active_jobs.pop(job.job_id, None)

    def _interruptible_wait(
        self, delay: float, should_abort: Callable[[], bool] | None = None
    ) -> None:
        remaining = delay
        while remaining > 0:
            if self.stop_event.is_set() or (should_abort and should_abort()):
                raise JobCanceledError("Job interrupted")
            chunk = min(0.1, remaining)
            if self.stop_event.wait(chunk):
                raise JobCanceledError("Server shutdown")
            remaining -= chunk
        if should_abort and should_abort():
            raise JobCanceledError("Job cancellation requested")

    def _should_abort(self, signal: threading.Event) -> bool:
        return signal.is_set() or self.stop_event.is_set()

    def _get_job_with_retry(self, job_id: str) -> JobRecord | None:
        """Read a job state with bounded retries for transient SQLite locks."""
        delays = (0.0, 0.2, 0.5)
        for index, delay in enumerate(delays):
            if delay:
                self._interruptible_wait(delay)
            try:
                return self.repository.get_job(job_id)
            except JobPersistenceError as exc:
                if not self._is_transient(exc) or index == len(delays) - 1:
                    raise
        raise RuntimeError("Job state retry loop ended unexpectedly")

    def _progress_callback(
        self,
        job_id: str,
        signal: threading.Event,
        *,
        persist_every_update: bool = False,
    ) -> Callable[[int, int, str], None]:
        last_write = [0.0]

        def report(current: int, total: int | None, message: str) -> None:
            if self._should_abort(signal):
                raise JobCanceledError("Job cancellation requested")
            now = time.monotonic()
            if (
                not persist_every_update
                and total is not None
                and total > 50
                and current != 1
                and current != total
                and now - last_write[0] < 0.25
            ):
                return
            try:
                self.repository.update_progress(
                    job_id,
                    current,
                    total,
                    _truncate_utf8(redact_sensitive_text(message), 512),
                )
                last_write[0] = now
            except JobStateConflictError as exc:
                latest = self._get_job_with_retry(job_id)
                if latest is None:
                    raise
                if (
                    latest.status in {"CANCELING", "CANCELED"}
                    or latest.cancel_requested
                ):
                    signal.set()
                    raise JobCanceledError("Job cancellation requested") from exc
                raise
            except JobPersistenceError as exc:
                if self._is_transient(exc):
                    logger.warning("Job progress persistence temporarily unavailable")
                    return
                raise

        return report

    def _safe_path(
        self,
        root: Path,
        ref: str,
        *,
        expected_kind: Literal["file", "dir"] = "file",
    ) -> Path:
        if not isinstance(ref, str):
            raise PathTraversalError("Job path must be a string")
        ref = ref.strip()
        if not ref:
            raise PathTraversalError("Job path cannot be empty")
        posix = PurePosixPath(ref)
        windows = PureWindowsPath(ref)
        native = Path(ref)
        if (
            posix.is_absolute()
            or windows.is_absolute()
            or windows.drive
            or windows.root
            or native.is_absolute()
        ):
            raise PathTraversalError(
                "Absolute or drive-relative job paths are forbidden"
            )
        if ".." in posix.parts or ".." in windows.parts or ".." in native.parts:
            raise PathTraversalError("Path traversal is forbidden")
        try:
            safe = validate_safe_path(base_dir=root, ref_path=ref).resolve(strict=True)
        except (OSError, ValueError) as exc:
            raise PathTraversalError("Job input path is missing or invalid") from exc
        trusted = root.resolve()
        try:
            safe.relative_to(trusted)
        except ValueError as exc:
            raise PathTraversalError("Job path escapes its trusted workspace") from exc
        if expected_kind == "file" and not safe.is_file():
            raise PathTraversalError("Expected a regular job input file")
        if expected_kind == "dir" and not safe.is_dir():
            raise PathTraversalError("Expected a job input directory")
        return safe

    def _authorize(
        self,
        job: JobRecord,
        environment: Environment,
        request_mutation: bool,
        confirmed: bool,
    ):
        if job.safety_mode == ExecutionMode.PERMIT_ALL.value:
            raise ExecutionSafetyError("PERMIT_ALL is not allowed for web jobs")
        policy = authorize_execution_policy(
            server_allow_mutation=self.cfg.allow_mutation,
            request_allow_mutation=request_mutation,
            confirm_isolated_env=confirmed,
            environment_name=environment.name,
            environment_is_production=environment.is_production,
            server_environment_name=self.cfg.environment_name,
        )
        if policy.mode.value != job.safety_mode:
            raise ExecutionSafetyError(
                "Stored safety mode no longer matches current authorization"
            )
        policy.allow_destructive = False
        return policy

    def _environment(
        self,
        requested_name: Any,
        loaded: Environment | None = None,
    ) -> Environment:
        server_name = self.cfg.environment_name or "test"
        if not isinstance(server_name, str) or not server_name.strip():
            raise ExecutionSafetyError("Invalid configured environment")
        if requested_name is not None and (
            not isinstance(requested_name, str) or not requested_name.strip()
        ):
            raise ExecutionSafetyError("Invalid requested environment")
        requested = (
            requested_name.strip()
            if requested_name is not None
            else server_name.strip()
        )
        current_name = loaded.name if loaded is not None else requested
        names = {
            server_name.strip().lower(),
            requested.lower(),
            current_name.strip().lower(),
        }
        is_production = bool(loaded and loaded.is_production) or bool(
            names & PRODUCTION_ENVIRONMENTS
        )
        return Environment(
            name=current_name,
            variables=dict(loaded.variables) if loaded else {},
            secrets=set(loaded.secrets) if loaded else set(),
            is_production=is_production,
        )

    def _execute_job(self, job: JobRecord, signal: threading.Event) -> None:
        if self._should_abort(signal):
            raise JobCanceledError("Job stopped before execution began")
        try:
            uuid.UUID(job.job_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Invalid persisted job identifier") from exc
        payload = json.loads(job.payload_json)
        if payload.get("workspace_ref") != "default":
            raise PathTraversalError("Unsupported workspace reference")
        base = Path(self.cfg.base_dir).resolve()

        def should_abort() -> bool:
            return self._should_abort(signal)

        if job.job_type == "suite_run":
            progress = self._progress_callback(job.job_id, signal)
            self._execute_suite(job, payload, base, progress, should_abort, signal)
        elif job.job_type == "guided_preview":
            progress = self._progress_callback(
                job.job_id, signal, persist_every_update=True
            )
            self._execute_guided(job, payload, base, progress, should_abort, signal)
        elif job.job_type == "mutation_campaign":
            progress = self._progress_callback(job.job_id, signal)
            self._execute_mutation(job, payload, base, progress, should_abort, signal)
        else:
            raise ValueError("Unsupported job type")

    def _execute_mutation(self, job, payload, base, progress, should_abort, signal):
        deadline = time.monotonic() + float(payload["timeout_seconds"])
        captures = ReplayCapture()
        service = None
        baseline_run_id = None
        qualified = [False]
        try:
            inputs = load_mutation_inputs(
                base,
                payload["suite_path"],
                payload.get("env_file"),
                payload.get("data_file"),
            )
            if inputs.manifest != payload.get("input_manifest"):
                raise ValueError("mutation_inputs_changed")
            if should_abort():
                raise JobCanceledError("Job cancellation requested")
            environment = self._environment(
                payload.get("environment_name"), inputs.environment
            )
            policy = self._authorize(
                job,
                environment,
                payload.get("allow_mutation", False),
                payload.get("confirm_isolated_env", False),
            )
            selected_collection = copy.deepcopy(inputs.collection)
            selected_collection.test_files = []
            module_filter = payload.get("module")
            module_filter = module_filter.strip().casefold() if module_filter else ""
            tag_filter = {
                tag.strip().casefold()
                for tag in (payload.get("tags") or [])
                if tag.strip()
            }
            tags_provided = bool(payload.get("tags"))
            selected_collection.tests = [
                item
                for item in selected_collection.tests
                if (
                    not module_filter or item.module.strip().casefold() == module_filter
                )
                and (
                    not tags_provided
                    or bool(tag_filter)
                    and any(tag.strip().casefold() in tag_filter for tag in item.tags)
                )
            ]
            if not selected_collection.tests:
                self._finalize(
                    "fail",
                    job.job_id,
                    "empty_test_selection",
                    "No tests matched the selected module and tags",
                    signal,
                )
                return

            progress(0, None, "Running baseline suite")

            def baseline_abort() -> bool:
                return should_abort() or time.monotonic() >= deadline

            service = self._make_service(signal)
            if time.monotonic() >= deadline:
                self._finalize(
                    "fail",
                    job.job_id,
                    "baseline_timed_out",
                    "Baseline exceeded the campaign time budget",
                    signal,
                )
                return
            baseline = service.run_collection(
                collection=selected_collection,
                environment=environment,
                module=payload.get("module"),
                tags=payload.get("tags"),
                data_rows=inputs.data_rows,
                base_dir=base,
                safety_policy=policy,
                should_abort=baseline_abort,
                capture_observer=captures,
            )
            baseline = replace(baseline, source_fingerprints=dict(inputs.manifest))
            if should_abort():
                raise JobCanceledError("Job cancellation requested")
            if time.monotonic() >= deadline:
                self._finalize(
                    "fail",
                    job.job_id,
                    "baseline_timed_out",
                    "Baseline exceeded the campaign time budget",
                    signal,
                )
                return
            try:
                baseline_run_id = self.run_repository_factory(
                    self._db_manager
                ).save_run(baseline, baseline.has_warnings)
            except Exception as exc:
                self._finalize(
                    "fail",
                    job.job_id,
                    "run_persistence_failed",
                    _truncate_utf8(redact_sensitive_text(str(exc)), 2048),
                    signal,
                    independent=True,
                )
                return

            def report_progress(current, total, message):
                progress(current, total, message)

            progress_total = [0]
            processed = [0]

            def discover_progress(total: int) -> None:
                progress_total[0] = total
                progress(0, total, "Evaluating offline mutants")

            def advance_progress() -> None:
                processed[0] += 1
                progress(processed[0], progress_total[0], "Evaluating offline mutants")

            progress(0, None, "Qualifying baseline")
            report = run_mutation_campaign(
                selected_collection,
                baseline,
                tuple(captures.exchanges),
                max_candidates=payload["max_candidates"],
                safety_policy=policy,
                should_abort=should_abort,
                environment=environment,
                data_rows=inputs.data_rows,
                timeout_seconds=payload["timeout_seconds"],
                deadline_at=deadline,
                on_qualified=lambda: qualified.__setitem__(0, True),
                on_candidates_discovered=discover_progress,
                on_candidate_processed=advance_progress,
            )
            if should_abort():
                raise JobCanceledError("Job cancellation requested")
            if not qualified[0]:
                code = (
                    "baseline_timed_out"
                    if time.monotonic() >= deadline
                    else "baseline_qualification_failed"
                )
                self._finalize(
                    "fail",
                    job.job_id,
                    code,
                    "Baseline did not qualify for mutation testing",
                    signal,
                )
                return
            report_data = report.to_dict()
            report_id = str(uuid.uuid4())
            outcomes = report_data["outcome_counts"]
            candidate_counts = report_data["candidate_counts"]
            excluded_counts = outcomes["excluded"]
            summary = {
                "mutation_report_id": report_id,
                "run_id": baseline_run_id,
                "oracle_kill_score": report_data.get("oracle_kill_score"),
                "complete": report_data["complete"],
                "candidate_count": candidate_counts["generated"],
                "killed_count": outcomes["killed"],
                "survived_count": outcomes["survived"],
                "excluded_count": sum(excluded_counts.values()),
                "reason_code": report_data.get("campaign_reason"),
            }
            self._finalize_mutation(
                job.job_id,
                report_id,
                baseline_run_id,
                report_data,
                summary,
                signal,
                self._mutation_target_navigation(captures.exchanges, baseline),
            )
        except JobCanceledError:
            if self.stop_event.is_set():
                return
            if signal.is_set():
                raise
            if time.monotonic() >= deadline and not qualified[0]:
                self._finalize(
                    "fail",
                    job.job_id,
                    "baseline_timed_out",
                    "Baseline exceeded the campaign time budget",
                    signal,
                )
            else:
                raise
        except CaptureLimitError as exc:
            self._finalize(
                "fail",
                job.job_id,
                exc.reason_code,
                "Baseline capture exceeded a safety limit",
                signal,
            )
        except JobPersistenceError:
            raise
        except Exception as exc:
            code = (
                "mutation_inputs_invalid"
                if isinstance(
                    exc,
                    (
                        ValueError,
                        DefinitionError,
                        PathTraversalError,
                        ExecutionSafetyError,
                    ),
                )
                else "mutation_campaign_failed"
            )
            message = (
                "Mutation inputs or authorization are invalid"
                if code == "mutation_inputs_invalid"
                else "Mutation campaign failed"
            )
            self._finalize("fail", job.job_id, code, message, signal, independent=True)
        finally:
            captures.clear()
            if service is not None:
                try:
                    service.close()
                except Exception as exc:
                    logger.warning("RunService close failed (%s)", type(exc).__name__)

    @staticmethod
    def _mutation_target_navigation(exchanges, baseline):
        navigation = []
        seen = set()
        for exchange in exchanges:
            identity = json.dumps(
                [
                    exchange.test_name,
                    exchange.module,
                    exchange.row_index,
                    exchange.ordinal,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            target_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
            if target_id in seen:
                continue
            seen.add(target_id)
            case = next(
                (
                    item
                    for item in baseline.results
                    if item.test_name == exchange.test_name
                    and item.module == exchange.module
                    and item.row_index == exchange.row_index
                ),
                None,
            )
            navigation.append(
                {
                    "target_id": target_id,
                    "test_name": exchange.test_name,
                    "module": exchange.module,
                    "row_index": exchange.row_index,
                    "ordinal": exchange.ordinal,
                    "source_ref": case.source_ref if case else None,
                    "source_fingerprint": case.source_fingerprint if case else None,
                }
            )
        return navigation

    def _finalize_mutation(
        self, job_id, report_id, run_id, report, summary, signal, target_navigation
    ):
        if signal.is_set():
            self._finalize("cancel", job_id, None, None, signal)
            return
        for delay in (0.0, 0.2, 0.5):
            if delay:
                self._interruptible_wait(delay, lambda: signal.is_set())
            if self.stop_event.is_set():
                return
            try:
                self.repository.complete_mutation_campaign(
                    job_id,
                    report_id,
                    run_id,
                    report,
                    summary,
                    target_navigation=target_navigation,
                )
                return
            except JobStateConflictError:
                latest = self._get_job_with_retry(job_id)
                if latest and (latest.status == "CANCELING" or latest.cancel_requested):
                    signal.set()
                    self._finalize("cancel", job_id, None, None, signal)
                    return
                raise
            except JobPersistenceError as exc:
                if not self._is_transient(exc) or delay == 0.5:
                    self._finalize(
                        "fail",
                        job_id,
                        "mutation_report_persistence_failed",
                        "Mutation report could not be saved",
                        signal,
                        independent=True,
                    )
                    return

    def _make_service(self, signal: threading.Event) -> RunService:
        def sleep(delay: float) -> None:
            self._interruptible_wait(delay, lambda: signal.is_set())

        if self.run_service_factory:
            return self.run_service_factory(sleep)
        return RunService(config=self.app_config, sleep_func=sleep)

    def _execute_suite(
        self, job, payload, base, progress, should_abort, signal
    ) -> None:
        for key in ("suite_path", "env_file", "data_file"):
            if payload.get(key) is not None:
                self._safe_path(base, payload[key])
        suite = load_suite_safely(payload["suite_path"], base)
        loaded_environment = (
            load_environment(self._safe_path(base, payload["env_file"]))
            if payload.get("env_file")
            else None
        )
        environment = self._environment(
            payload.get("environment_name"), loaded_environment
        )
        allow_mutation = payload.get("allow_mutation", False)
        confirmed = payload.get("confirm_isolated_env", False)
        if type(allow_mutation) is not bool or type(confirmed) is not bool:
            raise ExecutionSafetyError("Invalid mutation authorization flags")
        policy = self._authorize(
            job,
            environment,
            allow_mutation,
            confirmed,
        )
        service = None
        try:
            service = self._make_service(signal)
            result = service.run_collection(
                collection=suite,
                environment=environment,
                module=payload.get("module"),
                tags=payload.get("tags"),
                data_file=self._safe_path(base, payload["data_file"])
                if payload.get("data_file")
                else None,
                environment_file=payload.get("env_file"),
                base_dir=base,
                safety_policy=policy,
                on_progress=progress,
                should_abort=should_abort,
            )
            if should_abort():
                raise JobCanceledError("Job canceled before run persistence")
            if result.total_tests == 0:
                self._finalize(
                    "fail",
                    job.job_id,
                    "empty_test_selection",
                    "No test cases were selected",
                    signal,
                )
                return
            try:
                run_repo = self.run_repository_factory(self._db_manager)
                run_repo.save_run(result, result.has_warnings)
            except Exception as exc:
                self._finalize(
                    "fail",
                    job.job_id,
                    "run_persistence_failed",
                    _truncate_utf8(redact_sensitive_text(str(exc)), 2048),
                    signal,
                    independent=True,
                )
                return
            if should_abort():
                raise JobCanceledError("Job canceled after run persistence")
            summary = self._run_summary(result)
            self._finalize(
                "complete",
                job.job_id,
                self._bounded_summary(summary),
                result.run_id,
                signal,
            )
        except JobCanceledError:
            raise
        except JobPersistenceError:
            raise
        except Exception:
            self._finalize(
                "fail",
                job.job_id,
                "run_execution_failed",
                "Suite execution failed",
                signal,
                independent=True,
            )
        finally:
            if service is not None:
                try:
                    service.close()
                except Exception as exc:
                    logger.warning("RunService close failed: %s", type(exc).__name__)

    @staticmethod
    def _run_summary(result) -> dict[str, Any]:
        return {
            "run_id": _truncate_utf8(str(result.run_id), 128),
            "environment_name": _truncate_utf8(
                redact_sensitive_text(result.environment_name or ""), 128
            ),
            "total_tests": result.total_tests,
            "passed_tests": result.passed_tests,
            "failed_tests": result.failed_tests,
            "error_tests": result.error_tests,
            "skipped_tests": result.skipped_tests,
            "blocked_tests": result.blocked_tests,
            "has_warnings": result.has_warnings,
            "all_passed": result.all_passed,
            "duration_ms": result.duration_ms,
        }

    @staticmethod
    def _bounded_summary(summary: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(
            summary, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        if len(encoded.encode("utf-8")) <= 16 * 1024:
            return summary
        compact = dict(summary)
        compact.pop("next_actions", None)
        compact.pop("stage_statuses", None)
        compact["summary_truncated"] = True
        encoded = json.dumps(
            compact, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        return (
            compact
            if len(encoded.encode("utf-8")) <= 16 * 1024
            else {"summary_truncated": True}
        )

    def _execute_guided(
        self, job, payload, base, progress, should_abort, signal
    ) -> None:
        spec = self._safe_path(base, payload["spec_path"])
        repo = (
            self._safe_path(base, payload["repo_path"], expected_kind="dir")
            if payload.get("repo_path")
            else None
        )
        plan_path = (
            self._safe_path(base, payload["plan_ref"])
            if payload.get("plan_ref")
            else None
        )
        fingerprint = payload.get("fingerprint")
        if bool(plan_path) != bool(fingerprint):
            raise ValueError("Plan reference and fingerprint must be supplied together")
        if plan_path is not None:
            plan_model = TestPlan.from_dict(
                json.loads(plan_path.read_text(encoding="utf-8"))
            )
            approval_db = DatabaseManager(self.cfg.db_path)
            try:
                approval_service = PlanningApprovalService(
                    PlanningApprovalRepository(approval_db), base
                )
                current_fingerprint, _ = approval_service.fingerprint(plan_model)
            finally:
                approval_db.close()
            if not hmac.compare_digest(current_fingerprint, fingerprint):
                raise ValueError("The submitted planning fingerprint is stale")
        env = self._environment(payload.get("environment_name"))
        confirmed = payload.get("confirm_isolated_env", False)
        if type(confirmed) is not bool:
            raise ExecutionSafetyError("Invalid isolated-environment confirmation")
        mode = job.safety_mode
        policy = self._authorize(
            job,
            env,
            mode == ExecutionMode.PERMIT_MUTATIONS.value,
            confirmed,
        )
        output_root = Path(self.cfg.output_dir).resolve()
        jobs_root = output_root / "jobs"
        if jobs_root.is_symlink():
            raise PathTraversalError("Jobs artifact root cannot be a symlink")
        jobs_root.mkdir(parents=True, exist_ok=True)
        if jobs_root.resolve().parent != output_root:
            raise PathTraversalError("Jobs artifact root escapes output directory")
        job_dir = jobs_root / job.job_id
        if job_dir.is_symlink() or job_dir.exists():
            raise PathTraversalError("Job artifact directory already exists")
        job_dir.mkdir(exist_ok=False)
        try:
            job_dir.resolve().relative_to(output_root)
        except ValueError as exc:
            raise PathTraversalError(
                "Job artifact directory escapes output directory"
            ) from exc
        options = GuidedWorkflowOptions(
            spec_path=spec,
            repo_path=repo,
            output_dir=job_dir,
            target_origin=payload.get("target_origin"),
            environment_name=env.name,
            is_isolated_env=confirmed,
            confirm_isolated_env=confirmed,
            allow_mutation=policy.allow_mutations,
            allow_destructive=False,
            execute=False,
            preview_only=True,
            enable_ai=False,
            approval_db_path=self.cfg.db_path,
            approval_workspace_root=base,
            existing_plan_file=plan_path,
        )
        try:
            result = self.guided_service_factory().run_guided_workflow(
                options, on_progress=progress, should_abort=should_abort
            )
            if should_abort():
                raise JobCanceledError("Job canceled before workflow finalization")
            manifest_file = (
                "workflow_manifest.json"
                if (job_dir / "workflow_manifest.json").is_file()
                else None
            )
            summary = {
                "workflow_id": _truncate_utf8(result.manifest.workflow_id, 128),
                "overall_status": _truncate_utf8(result.manifest.overall_status, 64),
                "artifact_dir": f"jobs/{job.job_id}",
                "manifest_file": f"jobs/{job.job_id}/{manifest_file}"
                if manifest_file
                else None,
                "allow_mutation": policy.allow_mutations,
                "preview_only": True,
                "stage_statuses": {
                    key: value.status.value
                    for key, value in result.manifest.stage_records.items()
                },
                "next_actions": [
                    _truncate_utf8(redact_sensitive_text(x), 256)
                    for x in result.manifest.next_actions[:10]
                ],
                "warning_count": len(result.manifest.warnings),
                "error_count": len(result.manifest.errors),
            }
            self._finalize(
                "complete", job.job_id, self._bounded_summary(summary), None, signal
            )
        except JobCanceledError:
            raise
        except JobPersistenceError:
            raise
        except Exception:
            self._finalize(
                "fail",
                job.job_id,
                "guided_preview_failed",
                "Guided preview failed",
                signal,
                independent=True,
            )

    def _finalize(
        self,
        operation: str,
        job_id: str,
        result,
        run_id,
        signal,
        independent: bool = False,
    ) -> None:
        if signal.is_set() and operation == "complete":
            operation = "cancel"
            result = None
            run_id = None
        attempts = (0.0, 0.2, 0.5)
        for delay in attempts:
            if delay:
                try:
                    self._interruptible_wait(delay, lambda: signal.is_set())
                except JobCanceledError:
                    if self.stop_event.is_set():
                        return
                    if not signal.is_set() or operation == "cancel":
                        return
                    operation = "cancel"
                    result = None
                    run_id = None
            with self._lifecycle_lock:
                authorized = (
                    not self.stop_event.is_set()
                    and self._state == JobManagerState.RUNNING
                )
            if not authorized:
                return
            try:
                if operation == "complete":
                    self.repository.complete_job(job_id, result, run_id=run_id)
                elif operation == "cancel":
                    self.repository.mark_canceled(job_id)
                else:
                    self.repository.fail_job(
                        job_id,
                        _truncate_utf8(redact_sensitive_text(str(result)), 128),
                        _truncate_utf8(
                            redact_sensitive_text(
                                run_id if isinstance(run_id, str) else "Job failed"
                            ),
                            2048,
                        ),
                        independent_failure=independent,
                    )
                return
            except JobPersistenceError as exc:
                if not self._is_transient(exc) or delay == attempts[-1]:
                    self._log_database_failure("terminal update", exc)
                    return
            except JobStateConflictError:
                if self.stop_event.is_set():
                    return
                try:
                    latest = self.repository.get_job(job_id)
                except JobPersistenceError as exc:
                    self._log_database_failure("terminal conflict lookup", exc)
                    return
                if (
                    latest is not None
                    and (
                        latest.status in {"CANCELING", "CANCELED"}
                        or latest.cancel_requested
                    )
                    and operation != "cancel"
                    and not independent
                    and not self.stop_event.is_set()
                ):
                    signal.set()
                    try:
                        self.repository.mark_canceled(job_id)
                    except (JobPersistenceError, JobStateConflictError) as exc:
                        if isinstance(exc, JobPersistenceError):
                            self._log_database_failure("cancel finalization", exc)
                return

    @staticmethod
    def _is_transient(exc: JobPersistenceError) -> bool:
        cause: BaseException | None = exc
        while cause is not None:
            if isinstance(cause, sqlite3.OperationalError):
                code = getattr(cause, "sqlite_errorcode", None)
                if code is not None and (code & 0xFF) in {
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                }:
                    return True
                text = str(cause).lower()
                return "locked" in text or "busy" in text
            cause = cause.__cause__
        return False

    @staticmethod
    def _log_database_failure(operation: str, exc: JobPersistenceError) -> None:
        logger.warning(
            "Job database %s failed (%s)",
            operation,
            type(exc.__cause__).__name__ if exc.__cause__ else type(exc).__name__,
        )

    def _handle_job_exception(
        self, job_id: str, signal: threading.Event, exc: Exception
    ) -> None:
        if isinstance(exc, JobCanceledError):
            if signal.is_set() and not self.stop_event.is_set():
                self._finalize("cancel", job_id, None, None, signal)
            return
        if isinstance(exc, JobPersistenceError):
            self._log_database_failure("job execution", exc)
            return
        self._finalize(
            "fail",
            job_id,
            "job_execution_failed",
            "Job execution failed",
            signal,
            independent=True,
        )

    def stop(self, timeout: float = 2.0) -> None:
        self.stop_event.set()
        self.wake_event.set()
        with self._lifecycle_lock:
            if self._state == JobManagerState.STOPPED:
                return
            if self._state == JobManagerState.NEW:
                if self._starting:
                    self._state = JobManagerState.STOPPING
                    thread = None
                else:
                    self._state = JobManagerState.STOPPED
                    self._release_registration()
                    thread = None
            elif self._state == JobManagerState.STOPPING:
                thread = self._thread
            else:
                self._state = JobManagerState.STOPPING
                thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, timeout))
        close_here = False
        with self._lifecycle_lock:
            if self._starting:
                return
            if thread is None or not thread.is_alive():
                self._state = JobManagerState.STOPPED
                self._release_registration()
                close_here = thread is None and not self._starting
            else:
                self._state = JobManagerState.STOPPED_LINGERING
        if close_here:
            self._db_manager.close()
