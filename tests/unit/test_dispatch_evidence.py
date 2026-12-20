"""Unit tests for explicit dispatch-attempt evidence.

A correlation ID is assigned before execution and proves nothing about whether a
request reached the HTTP transport. These tests pin the executor marker contract,
the RunService recording of that marker, and the repository round-trip that keeps
the evidence (including unknown/legacy values) intact.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from apiscope.core.exceptions import (
    ExecutionSafetyError,
    InvalidRequestError,
    NetworkExecutionError,
    RequestTimeoutError,
)
from apiscope.core.executor import (
    DISPATCH_ATTEMPTED_ATTRIBUTE,
    RequestExecutor,
    TargetAccessPolicy,
)
from apiscope.core.models import HttpRequest
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.core.run_service import RunService
from apiscope.core.safety import ExecutionSafetyPolicy
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import RunRepository
from apiscope.definitions.collection import TestCollection
from apiscope.definitions.environment import Environment
from apiscope.definitions.models import TestDefinition, TestRequestDefinition
from apiscope.execution.models import (
    WorkflowExecutionResult,
    WorkflowStepResult,
    WorkflowStepType,
)
from apiscope.execution.service import WorkflowExecutionService
from apiscope.fixtures.models import StatefulWorkflow, WorkflowAction

LEGACY_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE runs (
        run_id TEXT PRIMARY KEY,
        environment_name TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        duration_ms REAL NOT NULL,
        total_tests INTEGER NOT NULL,
        passed_tests INTEGER NOT NULL,
        failed_tests INTEGER NOT NULL,
        error_tests INTEGER NOT NULL,
        skipped_tests INTEGER NOT NULL,
        has_warnings INTEGER NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE case_results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        case_order INTEGER NOT NULL,
        test_name TEXT NOT NULL,
        module TEXT NOT NULL,
        tags_json TEXT NOT NULL,
        status TEXT NOT NULL,
        verified INTEGER NOT NULL,
        method TEXT NOT NULL,
        url TEXT NOT NULL,
        status_code INTEGER,
        elapsed_ms REAL,
        request_headers_json TEXT NOT NULL,
        response_headers_json TEXT NOT NULL,
        extracted_variables_json TEXT NOT NULL,
        extraction_errors_json TEXT NOT NULL,
        error_message TEXT,
        skip_reason TEXT,
        row_index INTEGER
    );
    """,
    """
    CREATE TABLE assertion_results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        case_result_id INTEGER NOT NULL,
        assertion_order INTEGER NOT NULL,
        rule_type TEXT NOT NULL,
        passed INTEGER NOT NULL,
        expected_json TEXT,
        actual_json TEXT,
        message TEXT NOT NULL
    );
    """,
)


def _test_def(name: str, method: str, url: str) -> TestDefinition:
    return TestDefinition(
        name=name,
        module="evidence",
        request=TestRequestDefinition(method=method, url=url),
    )


def _collection(*tests: TestDefinition) -> TestCollection:
    return TestCollection(
        name="Dispatch Evidence", module="evidence", tests=list(tests)
    )


def _case(name: str, dispatch_attempted: bool | None) -> CaseResult:
    return CaseResult(
        test_name=name,
        module="evidence",
        tags=[],
        status=CaseStatus.ERROR,
        verified=False,
        method="GET",
        url="https://api.example.com/evidence",
        status_code=None,
        elapsed_ms=None,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        error_message=None,
        skip_reason=None,
        row_index=None,
        response_body="",
        correlation_id=f"corr-{name}",
        dispatch_attempted=dispatch_attempted,
    )


def _run(cases: list[CaseResult]) -> RunResult:
    started = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    return RunResult(
        run_id="run-evidence",
        environment_name="staging",
        started_at=started,
        finished_at=started,
        duration_ms=1.0,
        total_tests=len(cases),
        passed_tests=0,
        failed_tests=0,
        error_tests=len(cases),
        skipped_tests=0,
        results=cases,
    )


class TestExecutorDispatchEvidence:
    """Executor-level marker contract around the transport boundary."""

    def test_target_policy_rejection_before_dispatch_is_not_attempted(self) -> None:
        """A rejection raised before _dispatch_hop() must never claim a dispatch."""
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200)

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(blocked_hosts={"blocked.example.com"}),
        )

        with pytest.raises(InvalidRequestError) as exc_info:
            executor.execute(
                HttpRequest(method="GET", url="https://blocked.example.com/items")
            )

        assert calls == []
        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is False

    def test_safety_policy_rejection_before_dispatch_is_not_attempted(self) -> None:
        """A safety-policy rejection happens before any transport call."""
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200)

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            safety_policy=ExecutionSafetyPolicy.read_only(),
        )

        with pytest.raises(ExecutionSafetyError) as exc_info:
            executor.execute(
                HttpRequest(method="POST", url="https://api.example.com/items")
            )

        assert calls == []
        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is False

    def test_network_failure_after_dispatch_is_attempted(self) -> None:
        """A genuine transport failure without a response is still an attempt."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        executor = RequestExecutor(transport=httpx.MockTransport(handler))

        with pytest.raises(NetworkExecutionError) as exc_info:
            executor.execute(HttpRequest(method="GET", url="https://api.example.com/x"))

        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is True

    def test_timeout_after_dispatch_is_attempted(self) -> None:
        """A timeout raised by the transport counts as a dispatched attempt."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        executor = RequestExecutor(transport=httpx.MockTransport(handler))

        with pytest.raises(RequestTimeoutError) as exc_info:
            executor.execute(HttpRequest(method="GET", url="https://api.example.com/x"))

        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is True

    def test_response_received_carries_no_error_marker(self) -> None:
        """A completed exchange returns normally; RunService marks it attempted."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        executor = RequestExecutor(transport=httpx.MockTransport(handler))
        response = executor.execute(
            HttpRequest(method="GET", url="https://api.example.com/x")
        )

        assert response.status_code == 200


class TestRunServiceDispatchEvidence:
    """RunService must record the executor marker on every case result."""

    def test_pre_dispatch_rejection_records_not_attempted(self) -> None:
        """A pre-dispatch rejection keeps its correlation ID but is not attempted."""

        def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("transport must not be reached")

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(blocked_hosts={"blocked.example.com"}),
        )
        service = RunService(executor=executor)

        result = service.run_collection(
            _collection(_test_def("Blocked", "GET", "https://blocked.example.com/x"))
        )

        case = result.results[0]
        assert case.status == CaseStatus.ERROR
        assert case.status_code is None
        assert case.dispatch_attempted is False
        assert case.correlation_id

    def test_network_failure_after_dispatch_records_attempted(self) -> None:
        """A dispatched request that never got a response is counted as attempted."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        service = RunService(
            executor=RequestExecutor(transport=httpx.MockTransport(handler))
        )

        result = service.run_collection(
            _collection(_test_def("Unreachable", "GET", "https://api.example.com/x"))
        )

        case = result.results[0]
        assert case.status == CaseStatus.ERROR
        assert case.status_code is None
        assert case.dispatch_attempted is True
        assert case.correlation_id

    def test_received_response_records_attempted(self) -> None:
        """Both passing and failing HTTP responses remain attempted."""

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/boom"):
                return httpx.Response(500, json={"error": "boom"})
            return httpx.Response(200, json={"ok": True})

        service = RunService(
            executor=RequestExecutor(transport=httpx.MockTransport(handler))
        )

        result = service.run_collection(
            _collection(
                _test_def("Ok", "GET", "https://api.example.com/ok"),
                _test_def("Boom", "GET", "https://api.example.com/boom"),
            )
        )

        assert [case.dispatch_attempted for case in result.results] == [True, True]
        assert [case.status_code for case in result.results] == [200, 500]
        assert all(case.correlation_id for case in result.results)

    def test_unmarked_executor_exception_records_unknown_evidence(self) -> None:
        """An exception without a marker must not fabricate dispatch evidence."""

        class _UnmarkedExecutor:
            def execute(
                self, _request: HttpRequest, **_authorization
            ) -> httpx.Response:
                raise RuntimeError("custom executor failure")

        service = RunService(executor=_UnmarkedExecutor())

        result = service.run_collection(
            _collection(_test_def("Unknown", "GET", "https://api.example.com/x"))
        )

        case = result.results[0]
        assert case.status == CaseStatus.ERROR
        assert case.dispatch_attempted is None
        assert case.correlation_id


class TestPoolTimeoutDispatchEvidence:
    """A pool timeout means no connection was acquired, so nothing was sent."""

    def test_single_pool_timeout_is_not_attempted(self) -> None:
        """A pool-acquisition timeout alone must not count as a dispatched request."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.PoolTimeout("no connection available", request=request)

        executor = RequestExecutor(transport=httpx.MockTransport(handler))

        with pytest.raises(RequestTimeoutError) as exc_info:
            executor.execute(HttpRequest(method="GET", url="https://api.example.com/x"))

        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is False

    def test_pool_timeout_after_dispatched_attempt_preserves_evidence(self) -> None:
        """An earlier dispatched attempt must not be erased by a later pool timeout."""
        attempts: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise httpx.ReadTimeout("read timed out", request=request)
            raise httpx.PoolTimeout("no connection available", request=request)

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            backoff_factor=0.0,
            sleep_func=lambda _seconds: None,
        )

        with pytest.raises(RequestTimeoutError) as exc_info:
            executor.execute(
                HttpRequest(
                    method="GET",
                    url="https://api.example.com/x",
                    max_retries=1,
                )
            )

        assert len(attempts) == 2
        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is True

    @pytest.mark.parametrize("failure", ["pool_timeout", "invalid_url"])
    def test_redirect_hop_failure_preserves_prior_dispatch(self, failure: str) -> None:
        executor = RequestExecutor(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(302, headers={"Location": "/next"})
            )
        )
        calls = 0

        def dispatch(*_args: object, **_kwargs: object) -> tuple[httpx.Response, float]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(302, headers={"Location": "/next"}), 0.0
            if failure == "pool_timeout":
                from apiscope.core.executor import mark_dispatch_evidence

                raise mark_dispatch_evidence(RequestTimeoutError("pool timeout"), False)
            from apiscope.core.executor import mark_dispatch_evidence

            raise mark_dispatch_evidence(InvalidRequestError("invalid URL"), False)

        executor._dispatch_hop = dispatch  # type: ignore[method-assign]
        with pytest.raises((RequestTimeoutError, InvalidRequestError)) as exc_info:
            executor.execute(
                HttpRequest(method="GET", url="https://api.example.com/start")
            )
        assert calls == 2
        assert getattr(exc_info.value, DISPATCH_ATTEMPTED_ATTRIBUTE) is True


def _workflow_action(
    step_number: int,
    name: str,
    action_type: str,
    method: str,
    url: str,
    *,
    extract: dict[str, str] | None = None,
    assertions: list[dict] | None = None,
    risk: str = "risk:read_only",
    body: dict | None = None,
) -> WorkflowAction:
    return WorkflowAction(
        step_number=step_number,
        name=name,
        action_type=action_type,
        method=method,
        url=url,
        headers={},
        body=body,
        extract=extract or {},
        assertions=assertions or [],
        risk=risk,
    )


class TestWorkflowDispatchEvidence:
    """Workflow execution must propagate the executor dispatch marker."""

    def test_deadline_gate_and_synthetic_gate_are_not_dispatched(self) -> None:
        from datetime import timedelta

        from apiscope.web.data_loader import _dispatch_evidence_state

        for step_type in ("SETUP", "TEST"):
            tick = datetime(2026, 12, 16, tzinfo=UTC)

            def clock() -> datetime:
                nonlocal tick
                tick += timedelta(seconds=2)
                return tick

            service = WorkflowExecutionService(clock=clock)
            action = _workflow_action(
                1, "Deadline", step_type, "GET", "https://api.example.com/x"
            )
            workflow = StatefulWorkflow(
                workflow_id=f"wf_{step_type.lower()}_deadline",
                title="Deadline",
                description="",
                setup_steps=[action] if step_type == "SETUP" else [],
                test_steps=[action] if step_type == "TEST" else [],
            )
            result = service.execute_workflow(workflow, timeout_seconds=1)
            step = (
                result.setup_results if step_type == "SETUP" else result.test_results
            )[0]
            case = step.to_case_result(workflow.workflow_id)
            assert case.dispatch_attempted is False
            assert _dispatch_evidence_state(case) == "not_dispatched"

        gated = WorkflowExecutionResult(
            workflow_id="wf_gate",
            title="Gate",
            status=CaseStatus.BLOCKED,
            started_at="2026-12-16T00:00:00+00:00",
            finished_at="2026-12-16T00:00:00+00:00",
            duration_ms=0,
            target_origin="https://api.example.com",
        )
        assert gated.to_run_result().results[0].dispatch_attempted is False

    def test_action_pre_dispatch_rejection_is_not_attempted(self) -> None:
        """A target-policy rejection before dispatch records explicit False."""

        def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError("transport must not be reached")

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(blocked_hosts={"blocked.example.com"}),
        )
        service = WorkflowExecutionService(executor=executor)
        workflow = StatefulWorkflow(
            workflow_id="wf_pre_dispatch",
            title="Pre-dispatch rejection",
            description="",
            test_steps=[
                _workflow_action(
                    1, "Blocked", "TEST", "GET", "https://blocked.example.com/items"
                )
            ],
        )

        result = service.execute_workflow(
            workflow=workflow,
            allow_mutation=False,
            confirm_isolated_env=False,
        )

        step = result.test_results[0]
        assert step.status is CaseStatus.ERROR
        assert step.dispatch_attempted is False
        assert step.correlation_id

    def test_action_network_failure_after_dispatch_is_attempted(self) -> None:
        """A dispatched action that never got a response records True."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        service = WorkflowExecutionService(
            executor=RequestExecutor(transport=httpx.MockTransport(handler))
        )
        workflow = StatefulWorkflow(
            workflow_id="wf_network_failure",
            title="Network failure",
            description="",
            test_steps=[
                _workflow_action(
                    1, "Unreachable", "TEST", "GET", "https://api.example.com/items"
                )
            ],
        )

        result = service.execute_workflow(
            workflow=workflow,
            allow_mutation=False,
            confirm_isolated_env=False,
        )

        step = result.test_results[0]
        assert step.status is CaseStatus.ERROR
        assert step.dispatch_attempted is True

    def _lifecycle_workflow(self, cleanup_url: str) -> StatefulWorkflow:
        return StatefulWorkflow(
            workflow_id="wf_lifecycle",
            title="Lifecycle",
            description="",
            setup_steps=[
                _workflow_action(
                    1,
                    "Create Category",
                    "SETUP",
                    "POST",
                    "http://localhost:8080/api/categories",
                    extract={"categoryId": "$.id"},
                    assertions=[{"type": "status", "equals": 201}],
                    risk="risk:mutating",
                    body={"name": "Electronics"},
                )
            ],
            test_steps=[
                _workflow_action(
                    2,
                    "Get Category",
                    "TEST",
                    "GET",
                    "http://localhost:8080/api/categories/{{categoryId}}",
                    assertions=[{"type": "status", "equals": 200}],
                )
            ],
            cleanup_steps=[
                _workflow_action(
                    3,
                    "Delete Category",
                    "CLEANUP",
                    "DELETE",
                    cleanup_url,
                    risk="risk:destructive",
                )
            ],
        )

    def test_cleanup_failure_after_dispatch_is_attempted(self) -> None:
        """A cleanup DELETE that reached the transport and failed records True."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(201, json={"id": "cat_1"})
            if request.method == "GET":
                return httpx.Response(200, json={"id": "cat_1"})
            raise httpx.ConnectError("connection refused", request=request)

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(allowed_targets=["http://localhost:8080"]),
        )
        service = WorkflowExecutionService(executor=executor)

        result = service.execute_workflow(
            workflow=self._lifecycle_workflow(
                "http://localhost:8080/api/categories/{{categoryId}}"
            ),
            allow_mutation=True,
            confirm_isolated_env=True,
        )

        assert len(result.cleanup_results) == 1
        cleanup_step = result.cleanup_results[0]
        assert cleanup_step.status is CaseStatus.CLEANUP_FAILED
        assert cleanup_step.dispatch_attempted is True

    def test_cleanup_rejection_before_dispatch_is_not_attempted(self) -> None:
        """A cleanup DELETE rejected by target policy records explicit False."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(201, json={"id": "cat_1"})
            return httpx.Response(200, json={"id": "cat_1"})

        executor = RequestExecutor(
            transport=httpx.MockTransport(handler),
            policy=TargetAccessPolicy(
                allowed_targets=["http://localhost:8080"],
                blocked_hosts={"blocked.example.com"},
            ),
        )
        service = WorkflowExecutionService(executor=executor)

        result = service.execute_workflow(
            workflow=self._lifecycle_workflow(
                "https://blocked.example.com/api/categories/{{categoryId}}"
            ),
            allow_mutation=True,
            confirm_isolated_env=True,
        )

        assert len(result.cleanup_results) == 1
        cleanup_step = result.cleanup_results[0]
        assert cleanup_step.status is CaseStatus.CLEANUP_FAILED
        assert cleanup_step.dispatch_attempted is False

    def test_unmarked_executor_exception_remains_unknown(self) -> None:
        """An exception without a marker must stay unknown, never False."""

        class _UnmarkedExecutor:
            def execute(
                self, _request: HttpRequest, **_authorization
            ) -> httpx.Response:
                raise RuntimeError("custom executor failure")

        service = WorkflowExecutionService(executor=_UnmarkedExecutor())
        workflow = StatefulWorkflow(
            workflow_id="wf_unknown",
            title="Unknown evidence",
            description="",
            test_steps=[
                _workflow_action(
                    1, "Unknown", "TEST", "GET", "https://api.example.com/items"
                )
            ],
        )

        result = service.execute_workflow(
            workflow=workflow,
            allow_mutation=False,
            confirm_isolated_env=False,
        )

        step = result.test_results[0]
        assert step.status is CaseStatus.ERROR
        assert step.dispatch_attempted is None

    def test_run_result_and_repository_retain_marker(self, tmp_path: Path) -> None:
        """Workflow step markers survive to_dict, RunResult conversion, and SQLite."""
        steps = [
            WorkflowStepResult(
                step_number=1,
                name="dispatched",
                step_type=WorkflowStepType.TEST,
                status=CaseStatus.ERROR,
                method="GET",
                url="http://t/a",
                dispatch_attempted=True,
            ),
            WorkflowStepResult(
                step_number=2,
                name="rejected",
                step_type=WorkflowStepType.TEST,
                status=CaseStatus.ERROR,
                method="GET",
                url="http://t/b",
                dispatch_attempted=False,
            ),
            WorkflowStepResult(
                step_number=3,
                name="unknown",
                step_type=WorkflowStepType.TEST,
                status=CaseStatus.ERROR,
                method="GET",
                url="http://t/c",
                dispatch_attempted=None,
            ),
        ]
        workflow_result = WorkflowExecutionResult(
            workflow_id="wf_markers",
            title="Markers",
            status=CaseStatus.ERROR,
            started_at="2026-12-16T10:00:00+00:00",
            finished_at="2026-12-16T10:00:01+00:00",
            duration_ms=1.0,
            target_origin="http://t",
            test_results=steps,
        )

        assert [s.to_dict()["dispatch_attempted"] for s in steps] == [True, False, None]

        run_result = workflow_result.to_run_result(run_id="run-wf-markers")
        assert [c.dispatch_attempted for c in run_result.results] == [True, False, None]

        db_mgr = DatabaseManager(tmp_path / "wf_markers.db")
        try:
            repo = RunRepository(db_mgr)
            repo.save_run(run_result)
            fetched = repo.get_run("run-wf-markers")
        finally:
            db_mgr.close()

        assert fetched is not None
        assert [c.dispatch_attempted for c in fetched.results] == [True, False, None]


class TestRepositoryDispatchEvidence:
    """Persistence must preserve the tri-state evidence value."""

    def test_roundtrip_preserves_true_false_and_unknown(self, tmp_path: Path) -> None:
        db_mgr = DatabaseManager(tmp_path / "evidence.db")
        try:
            repo = RunRepository(db_mgr)
            repo.save_run(
                _run(
                    [
                        _case("dispatched", True),
                        _case("rejected", False),
                        _case("unknown", None),
                    ]
                )
            )
            fetched = repo.get_run("run-evidence")
        finally:
            db_mgr.close()

        assert fetched is not None
        assert [case.dispatch_attempted for case in fetched.results] == [
            True,
            False,
            None,
        ]

    def test_legacy_rows_without_column_read_as_unknown(self, tmp_path: Path) -> None:
        db_path = tmp_path / "legacy_evidence.db"
        conn = sqlite3.connect(db_path)
        try:
            for statement in LEGACY_SCHEMA:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO runs (run_id, environment_name, started_at, finished_at, "
                "duration_ms, total_tests, passed_tests, failed_tests, error_tests, "
                "skipped_tests, has_warnings) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "run-legacy",
                    "staging",
                    "2026-12-16T10:00:00+00:00",
                    "2026-12-16T10:00:01+00:00",
                    1.0,
                    1,
                    0,
                    0,
                    1,
                    0,
                    0,
                ),
            )
            conn.execute(
                "INSERT INTO case_results (run_id, case_order, test_name, module, "
                "tags_json, status, verified, method, url, status_code, elapsed_ms, "
                "request_headers_json, response_headers_json, "
                "extracted_variables_json, extraction_errors_json, error_message, "
                "skip_reason, row_index) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?)",
                (
                    "run-legacy",
                    0,
                    "Legacy case",
                    "evidence",
                    "[]",
                    "ERROR",
                    0,
                    "GET",
                    "https://api.example.com/legacy",
                    None,
                    None,
                    "{}",
                    "{}",
                    "{}",
                    "[]",
                    "legacy failure",
                    None,
                    None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        db_mgr = DatabaseManager(db_path)
        try:
            repo = RunRepository(db_mgr)
            fetched = repo.get_run("run-legacy")
        finally:
            db_mgr.close()

        assert fetched is not None
        assert fetched.results[0].dispatch_attempted is None


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_authorizes_transformed_operation(method, code):
    calls = []
    checked = []

    class RecordingPolicy(ExecutionSafetyPolicy):
        def validate_request(self, request, environment=None):
            checked.append((request.method.value, request.body, environment))
            super().validate_request(request, environment)

    def handler(request):
        calls.append(request)
        return httpx.Response(code, headers={"Location": "/reset"})

    policy = RecordingPolicy(
        allow_mutations=method != "GET",
        allow_destructive=False,
        endpoint_overrides={"/safe": "MUTATING"} if method == "DELETE" else None,
    )
    environment = Environment(name="test")
    original_body = "payload" if method != "GET" else None
    executor = RequestExecutor(transport=httpx.MockTransport(handler))
    with pytest.raises(ExecutionSafetyError) as caught:
        executor.execute(
            HttpRequest(
                method=method, url="https://api.example.com/safe", body=original_body
            ),
            policy,
            environment,
        )
    rewritten = code == 303 or (method == "POST" and code in (301, 302))
    assert checked == [
        (method, original_body, environment),
        (
            "GET" if rewritten else method,
            None if rewritten else original_body,
            environment,
        ),
    ]
    assert [r.url.path for r in calls] == ["/safe"]
    assert caught.value.dispatch_attempted
