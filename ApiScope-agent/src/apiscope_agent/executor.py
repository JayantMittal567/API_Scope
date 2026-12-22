"""Job execution adapter reusing installed ApiScope core engine and offline mutation proxy."""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

import httpx

from apiscope.core.cancellation import JobCanceledError
from apiscope.core.exceptions import DefinitionError, ExecutionSafetyError
from apiscope.core.executor import RequestExecutor
from apiscope.core.results import RunResult
from apiscope.core.run_service import RunService
from apiscope.data.repositories import (
    _validate_mutation_report_shape,
    validate_target_navigation,
)
from apiscope.definitions.collection import TestCollection
from apiscope.definitions.environment import Environment
from apiscope.trust.mutation_proxy import (
    MAX_CAMPAIGN_SECONDS,
    CaptureLimitError,
    ReplayCapture,
    ReplayExchange,
    run_mutation_campaign,
)
from apiscope_agent.models import (
    ExecutionOutcome,
    JobClaimSnapshot,
    LocalAuthorizationError,
    SecretResolutionError,
    SnapshotIntegrityError,
)
from apiscope_agent.policy import (
    RunnerTargetAccessPolicy,
    authorize_job_target,
    build_job_safety_policy,
)
from apiscope_agent.sanitizer import build_result_submission, sanitize_run_result
from apiscope_agent.secrets import LocalSecretResolver
from apiscope_agent.snapshot import (
    VIRTUAL_SNAPSHOT_ROOT,
    PreparedJob,
    verify_and_prepare_job,
)


def _filter_collection(
    collection: TestCollection,
    *,
    module: str | None,
    tags: list[str] | None,
) -> TestCollection:
    selected = copy.deepcopy(collection)
    selected.test_files = []
    mod_filter = (
        module.strip().casefold() if isinstance(module, str) and module.strip() else ""
    )
    tags_provided = bool(tags)
    tag_filter = {
        t.strip().casefold() for t in (tags or []) if isinstance(t, str) and t.strip()
    }
    selected.tests = [
        item
        for item in selected.tests
        if (not mod_filter or item.module.strip().casefold() == mod_filter)
        and (
            not tags_provided
            or (
                bool(tag_filter)
                and any(t.strip().casefold() in tag_filter for t in item.tags)
            )
        )
    ]
    return selected


def _mutation_target_navigation(
    exchanges: Sequence[ReplayExchange],
    baseline: RunResult,
) -> list[dict[str, Any]]:
    navigation: list[dict[str, Any]] = []
    seen: set[str] = set()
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


class _DispatchTrackingTransport(httpx.BaseTransport):
    """Minimal transport observer recording whether any target HTTP dispatch occurred."""

    def __init__(self, inner: httpx.BaseTransport | None) -> None:
        self._owns_inner = inner is None
        self._inner = inner if inner is not None else httpx.HTTPTransport()
        self.dispatched = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.dispatched = True
        return self._inner.handle_request(request)

    def close(self) -> None:
        if self._owns_inner:
            self._inner.close()


class JobExecutor:
    """Executes one claimed immutable job using ApiScope's existing engine."""

    def __init__(
        self,
        *,
        allowed_targets: Sequence[str],
        secret_resolver: LocalSecretResolver,
        local_read_only: bool = False,
        target_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.allowed_targets = list(allowed_targets)
        self.secret_resolver = secret_resolver
        self.local_read_only = local_read_only
        self.target_transport = target_transport

    def execute_claim(
        self,
        claim: JobClaimSnapshot,
        *,
        should_abort: Callable[[], bool],
        on_progress: Callable[[int, int | None, str, str], None],
    ) -> tuple[ExecutionOutcome, dict[str, Any]]:
        """Verify, authorize, execute once, and build sanitized submission payload."""
        reasons: set[str] = set()
        env: Environment | None = None
        secret_values: list[str] = []

        def finish(
            outcome: ExecutionOutcome,
        ) -> tuple[ExecutionOutcome, dict[str, Any]]:
            submission = build_result_submission(
                job_id=claim.job_id,
                attempt_id=claim.attempt_id,
                snapshot_sha256=claim.snapshot_sha256,
                terminal_status=outcome.terminal_status,
                error_code=outcome.error_code,
                error_message=outcome.error_message,
                run_payload=outcome.run_payload,
                mutation_payload=outcome.mutation_payload,
                env=env,
                secret_values=secret_values,
                reasons=reasons | set(outcome.omitted_evidence_reasons),
            )
            return outcome, submission

        # 1. Verify immutable snapshot hash and structure
        try:
            prepared = verify_and_prepare_job(claim)
        except SnapshotIntegrityError as exc:
            return finish(
                ExecutionOutcome(
                    terminal_status="FAILED",
                    error_code=exc.error_code,
                    error_message=exc.message,
                    dispatch_attempted=False,
                )
            )

        # 2. Enforce explicit local target authorization before any secret resolution or dispatch
        try:
            authorized_origin = authorize_job_target(
                prepared.execution_target_origin,
                self.allowed_targets,
            )
        except LocalAuthorizationError as exc:
            return finish(
                ExecutionOutcome(
                    terminal_status="FAILED",
                    error_code=exc.error_code,
                    error_message=exc.message,
                    policy_blocked=True,
                    dispatch_attempted=False,
                )
            )

        # 3. Resolve secretref:<key> purely in memory
        try:
            env, secret_values = self.secret_resolver.build_runtime_environment(
                prepared.environment_snapshot,
                default_base_url=authorized_origin,
            )
        except SecretResolutionError as exc:
            return finish(
                ExecutionOutcome(
                    terminal_status="FAILED",
                    error_code=exc.error_code,
                    error_message=exc.message,
                    dispatch_attempted=False,
                )
            )

        # 4. Build strict target access & safety policies
        try:
            target_policy = RunnerTargetAccessPolicy(authorized_origin)
            safety_policy = build_job_safety_policy(
                snapshot_policy=prepared.safety_policy,
                local_read_only=self.local_read_only,
                environment=env,
            )
        except LocalAuthorizationError as exc:
            return finish(
                ExecutionOutcome(
                    terminal_status="FAILED",
                    error_code=exc.error_code,
                    error_message=exc.message,
                    policy_blocked=True,
                    dispatch_attempted=False,
                )
            )

        if should_abort():
            return finish(
                ExecutionOutcome(
                    terminal_status="CANCELED",
                    error_code="job_canceled",
                    error_message="Job canceled before execution started.",
                    dispatch_attempted=False,
                )
            )

        if prepared.job_type == "mutation_campaign":
            return finish(
                self._run_mutation(
                    prepared=prepared,
                    env=env,
                    secret_values=secret_values,
                    target_policy=target_policy,
                    safety_policy=safety_policy,
                    should_abort=should_abort,
                    on_progress=on_progress,
                    reasons=reasons,
                )
            )

        return finish(
            self._run_collection_job(
                prepared=prepared,
                env=env,
                secret_values=secret_values,
                target_policy=target_policy,
                safety_policy=safety_policy,
                should_abort=should_abort,
                on_progress=on_progress,
                reasons=reasons,
            )
        )

    def _make_run_service(
        self,
        *,
        target_policy: RunnerTargetAccessPolicy,
        safety_policy: Any,
        max_duration_s: float,
        transport: httpx.BaseTransport | None = None,
    ) -> RunService:
        req_executor = RequestExecutor(
            policy=target_policy,
            transport=transport if transport is not None else self.target_transport,
            safety_policy=safety_policy,
        )
        return RunService(
            executor=req_executor,
            safety_policy=safety_policy,
            max_run_duration_seconds=max_duration_s,
        )

    def _run_collection_job(
        self,
        *,
        prepared: PreparedJob,
        env: Environment | None,
        secret_values: list[str],
        target_policy: RunnerTargetAccessPolicy,
        safety_policy: Any,
        should_abort: Callable[[], bool],
        on_progress: Callable[[int, int | None, str, str], None],
        reasons: set[str],
    ) -> ExecutionOutcome:
        tracker = _DispatchTrackingTransport(self.target_transport)
        service = self._make_run_service(
            target_policy=target_policy,
            safety_policy=safety_policy,
            max_duration_s=prepared.timeout_seconds,
            transport=tracker,
        )
        try:
            on_progress(0, len(prepared.collection.tests), "executing", "Running tests")
            base_dir = (
                VIRTUAL_SNAPSHOT_ROOT
                if prepared.collection.file_path is not None
                else None
            )
            run_result = service.run_collection(
                collection=prepared.collection,
                environment=env,
                module=prepared.module,
                tags=prepared.tags,
                data_rows=prepared.data_rows,
                base_dir=base_dir,
                include_proposed=False,
                safety_policy=safety_policy,
                on_progress=lambda cur, tot, msg: on_progress(
                    cur, tot, "executing", str(msg or "")
                ),
                should_abort=should_abort,
            )
        except JobCanceledError:
            return ExecutionOutcome(
                terminal_status="CANCELED",
                error_code="job_canceled",
                error_message="Job canceled during execution.",
                dispatch_attempted=tracker.dispatched,
            )
        except (DefinitionError, ExecutionSafetyError) as exc:
            return ExecutionOutcome(
                terminal_status="FAILED",
                error_code="execution_failed",
                error_message=str(exc),
                policy_blocked=isinstance(exc, ExecutionSafetyError),
                dispatch_attempted=tracker.dispatched,
            )
        finally:
            service.close()

        dispatch_attempted = tracker.dispatched or any(
            c.dispatch_attempted is True for c in run_result.results
        )
        policy_blocked = any(bool(c.policy_blocked) for c in run_result.results)
        if dispatch_attempted:
            reasons.add("raw_response_body_omitted")

        run_payload = sanitize_run_result(
            run_result,
            env=env,
            secret_values=secret_values,
            snapshot_source_fingerprints=prepared.source_fingerprints,
            snapshot_env_fingerprint=prepared.environment_fingerprint,
            snapshot_selection_fingerprint=prepared.selection_fingerprint,
            reasons=reasons,
        )
        return ExecutionOutcome(
            terminal_status="COMPLETED",
            run_payload=run_payload,
            evidence_omitted=bool(reasons),
            omitted_evidence_reasons=sorted(reasons),
            policy_blocked=policy_blocked,
            dispatch_attempted=dispatch_attempted,
        )

    def _run_mutation(
        self,
        *,
        prepared: PreparedJob,
        env: Environment | None,
        secret_values: list[str],
        target_policy: RunnerTargetAccessPolicy,
        safety_policy: Any,
        should_abort: Callable[[], bool],
        on_progress: Callable[[int, int | None, str, str], None],
        reasons: set[str],
    ) -> ExecutionOutcome:
        selected = _filter_collection(
            prepared.collection,
            module=prepared.module,
            tags=prepared.tags,
        )
        if not selected.tests:
            return ExecutionOutcome(
                terminal_status="FAILED",
                error_code="empty_test_selection",
                error_message="No tests matched the selected module and tags.",
                dispatch_attempted=False,
            )

        deadline = time.monotonic() + prepared.timeout_seconds
        captures = ReplayCapture()
        tracker = _DispatchTrackingTransport(self.target_transport)
        service = self._make_run_service(
            target_policy=target_policy,
            safety_policy=safety_policy,
            max_duration_s=prepared.timeout_seconds,
            transport=tracker,
        )
        qualified = [False]
        reasons.add("raw_capture_omitted")

        def baseline_abort() -> bool:
            return should_abort() or time.monotonic() >= deadline

        try:
            on_progress(0, len(selected.tests), "baseline", "Running baseline suite")
            base_dir = VIRTUAL_SNAPSHOT_ROOT if selected.file_path is not None else None
            baseline = service.run_collection(
                collection=selected,
                environment=env,
                module=prepared.module,
                tags=prepared.tags,
                data_rows=prepared.data_rows,
                base_dir=base_dir,
                include_proposed=False,
                safety_policy=safety_policy,
                should_abort=baseline_abort,
                capture_observer=captures,
            )
            if prepared.source_fingerprints:
                baseline = replace(
                    baseline, source_fingerprints=dict(prepared.source_fingerprints)
                )

            dispatch_attempted = tracker.dispatched or any(
                c.dispatch_attempted is True for c in baseline.results
            )
            if dispatch_attempted:
                reasons.add("raw_response_body_omitted")

            if should_abort():
                raise JobCanceledError("Job canceled after baseline")
            if time.monotonic() >= deadline:
                return ExecutionOutcome(
                    terminal_status="FAILED",
                    error_code="baseline_timed_out",
                    error_message="Baseline exceeded the campaign time budget.",
                    run_payload=sanitize_run_result(
                        baseline,
                        env=env,
                        secret_values=secret_values,
                        snapshot_source_fingerprints=prepared.source_fingerprints,
                        snapshot_env_fingerprint=prepared.environment_fingerprint,
                        snapshot_selection_fingerprint=prepared.selection_fingerprint,
                        reasons=reasons,
                    ),
                    dispatch_attempted=dispatch_attempted,
                )

            run_payload = sanitize_run_result(
                baseline,
                env=env,
                secret_values=secret_values,
                snapshot_source_fingerprints=prepared.source_fingerprints,
                snapshot_env_fingerprint=prepared.environment_fingerprint,
                snapshot_selection_fingerprint=prepared.selection_fingerprint,
                reasons=reasons,
            )

            total_candidates = [0]
            processed_candidates = [0]

            def on_discovered(total: int) -> None:
                total_candidates[0] = total
                on_progress(0, total, "mutation", "Evaluating offline mutants")

            def on_processed() -> None:
                processed_candidates[0] += 1
                on_progress(
                    processed_candidates[0],
                    total_candidates[0],
                    "mutation",
                    "Evaluating offline mutants",
                )

            on_progress(0, None, "qualifying", "Qualifying baseline")
            remaining_s = max(
                0.1, min(deadline - time.monotonic(), MAX_CAMPAIGN_SECONDS)
            )
            report = run_mutation_campaign(
                selected,
                baseline,
                tuple(captures.exchanges),
                max_candidates=prepared.max_candidates,
                safety_policy=safety_policy,
                should_abort=should_abort,
                environment=env,
                data_rows=prepared.data_rows,
                timeout_seconds=remaining_s,
                deadline_at=deadline,
                on_qualified=lambda: qualified.__setitem__(0, True),
                on_candidates_discovered=on_discovered,
                on_candidate_processed=on_processed,
            )

            if should_abort():
                raise JobCanceledError("Job canceled during mutation campaign")

            if not qualified[0]:
                code = (
                    "baseline_timed_out"
                    if time.monotonic() >= deadline
                    else "baseline_qualification_failed"
                )
                return ExecutionOutcome(
                    terminal_status="FAILED",
                    error_code=code,
                    error_message="Baseline did not qualify for mutation testing.",
                    run_payload=run_payload,
                    dispatch_attempted=dispatch_attempted,
                )

            report_data = report.to_dict()
            _validate_mutation_report_shape(report_data)

            report_id = str(uuid.uuid4())
            outcomes = report_data["outcome_counts"]
            candidate_counts = report_data["candidate_counts"]
            excluded_counts = outcomes["excluded"]
            result_summary = {
                "mutation_report_id": report_id,
                "run_id": run_payload["run_id"],
                "oracle_kill_score": report_data.get("oracle_kill_score"),
                "complete": report_data["complete"],
                "candidate_count": candidate_counts["generated"],
                "killed_count": outcomes["killed"],
                "survived_count": outcomes["survived"],
                "excluded_count": sum(excluded_counts.values()),
                "reason_code": report_data.get("campaign_reason"),
            }
            target_nav = validate_target_navigation(
                _mutation_target_navigation(captures.exchanges, baseline)
            )
            mutation_payload = {
                "report_id": report_id,
                "report": report_data,
                "result_summary": result_summary,
                "target_navigation": target_nav,
            }
            return ExecutionOutcome(
                terminal_status="COMPLETED",
                run_payload=run_payload,
                mutation_payload=mutation_payload,
                evidence_omitted=True,
                omitted_evidence_reasons=sorted(reasons),
                dispatch_attempted=dispatch_attempted,
            )
        except JobCanceledError:
            return ExecutionOutcome(
                terminal_status="CANCELED",
                error_code="job_canceled",
                error_message="Mutation campaign canceled.",
                dispatch_attempted=tracker.dispatched,
            )
        except CaptureLimitError as exc:
            return ExecutionOutcome(
                terminal_status="FAILED",
                error_code=exc.reason_code,
                error_message="Baseline capture exceeded a safety limit.",
                dispatch_attempted=tracker.dispatched,
            )
        except Exception as exc:
            return ExecutionOutcome(
                terminal_status="FAILED",
                error_code="mutation_campaign_failed",
                error_message=f"Mutation campaign failed: {type(exc).__name__}",
                dispatch_attempted=tracker.dispatched,
            )
        finally:
            captures.clear()
            service.close()
