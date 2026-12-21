"""Integration tests for M4 RunService component.

Tests end-to-end request chaining, secret protection (RAW at runtime,
MASKED in results), broken chain skip logic, and fault tolerance.
"""

import json
from datetime import UTC, datetime

import httpx
import pytest

from apiscope.core.cancellation import JobCanceledError
from apiscope.core.exceptions import DefinitionError, VariableResolutionError
from apiscope.core.executor import RequestExecutor, TargetAccessPolicy
from apiscope.core.models import ApiKeyAuth, BasicAuth, BearerAuth
from apiscope.core.results import CaseStatus
from apiscope.core.run_service import RunService
from apiscope.core.safety import ExecutionSafetyPolicy
from apiscope.core.variables import VariableResolver
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import RunRepository
from apiscope.definitions.collection import TestCollection, load_collection
from apiscope.definitions.environment import Environment
from apiscope.definitions.models import (
    TestDefinition,
    TestRequestDefinition,
)
from apiscope.trust.mutation_proxy import CaptureLimitError, ReplayCapture


def test_three_step_request_chain_passes_and_resolves_types() -> None:
    """Covers: FR-16, FR-18, NFR-06

    Verify that a 3-step chained suite loads from YAML, extracts variables
    across steps, preserves native types, and completes deterministically.
    """
    recorded_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append(request)
        url_str = str(request.url)

        if url_str == "https://api.example.com/users" and request.method == "POST":
            return httpx.Response(
                201,
                json={"id": 8801, "token": "alice-jwt-token-999", "status": "ACTIVE"},
            )

        if url_str == "https://api.example.com/orders" and request.method == "POST":
            assert request.headers.get("authorization") == "Bearer alice-jwt-token-999"
            body = json.loads(request.content.decode("utf-8"))
            assert body["user_id"] == "8801" or body["user_id"] == 8801
            return httpx.Response(
                201,
                json={"order_id": "ord-5555", "confirmed": True},
            )

        if (
            url_str == "https://api.example.com/orders/ord-5555"
            and request.method == "GET"
        ):
            assert request.headers.get("authorization") == "Bearer alice-jwt-token-999"
            return httpx.Response(200, json={"status": "CONFIRMED"})

        return httpx.Response(404, json={"error": "not found"})

    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))

    fixed_time = datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)
    service = RunService(
        executor=executor,
        clock=lambda: fixed_time,
        id_generator=lambda: "fixed-run-uuid-001",
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    collection = load_collection("examples/m4_chaining_suite.yaml")
    progress: list[tuple[int, int, str]] = []
    run_result = service.run_collection(
        collection,
        on_progress=lambda current, total, message: progress.append(
            (current, total, message)
        ),
    )

    assert run_result.run_id == "fixed-run-uuid-001"
    assert run_result.all_passed is True
    assert run_result.total_tests == 3
    assert run_result.passed_tests == 3
    assert len(recorded_requests) == 3
    assert [entry[:2] for entry in progress] == [(1, 3), (2, 3), (3, 3)]
    assert progress[-1][2] == "Get Order"

    # Step 1 asserts
    step1 = run_result.results[0]
    assert step1.test_name == "Create User"
    assert step1.status == CaseStatus.PASSED
    assert step1.extracted_variables["user_id"] == 8801
    assert step1.extracted_variables["auth_token"] == "***"  # Sensitive key masked

    # Step 2 asserts
    step2 = run_result.results[1]
    assert step2.test_name == "Create Order"
    assert step2.status == CaseStatus.PASSED
    assert step2.extracted_variables["order_id"] == "ord-5555"
    assert step2.request_headers["Authorization"] == "***"

    # Step 3 asserts
    step3 = run_result.results[2]
    assert step3.test_name == "Get Order"
    assert step3.status == CaseStatus.PASSED
    assert step3.status_code == 200


def test_run_service_cooperative_abort_prevents_first_request() -> None:
    requests = []
    executor = RequestExecutor(
        transport=httpx.MockTransport(
            lambda request: requests.append(request) or httpx.Response(200)
        )
    )
    service = RunService(executor=executor)
    with pytest.raises(JobCanceledError):
        service.run_collection(
            load_collection("examples/m4_chaining_suite.yaml"),
            should_abort=lambda: True,
        )
    assert requests == []


def test_provenance_uses_loaded_definition_when_file_changes_during_execution(
    tmp_path,
) -> None:
    from apiscope.core.provenance import canonical_fingerprint

    source = tmp_path / "suite.yaml"
    source.write_text("loaded definition", encoding="utf-8")
    definition = TestDefinition(
        name="identity",
        module="api",
        request=TestRequestDefinition(method="GET", url="https://api.example.com"),
        file_path=source,
    )
    expected_fingerprint = canonical_fingerprint(
        {
            "name": definition.name,
            "module": definition.module,
            "tags": definition.tags,
            "request": definition.request,
            "extract": definition.extract,
            "assertions": definition.assertions,
            "source": definition.source,
            "status": definition.status,
        }
    )
    calls = []

    def handler(_request):
        calls.append(True)
        source.write_text("changed after load", encoding="utf-8")
        return httpx.Response(200, json={"ok": True})

    service = RunService(
        executor=RequestExecutor(transport=httpx.MockTransport(handler))
    )
    result = service.run_collection(
        TestCollection("suite", "api", tests=[definition], base_dir=tmp_path),
        data_rows=[{"case": "one"}, {"case": "two"}],
        base_dir=tmp_path,
    )
    assert len(calls) == 2
    assert result.source_fingerprints == {"suite.yaml": expected_fingerprint}
    assert [case.source_fingerprint for case in result.results] == [
        expected_fingerprint,
        expected_fingerprint,
    ]
    assert [case.parameter_fingerprint for case in result.results][0] != [
        case.parameter_fingerprint for case in result.results
    ][1]
    assert source.read_text(encoding="utf-8") == "changed after load"


def test_secret_chaining_raw_at_runtime_and_masked_in_results() -> None:
    """Covers: FR-16, FR-18, NFR-03

    Verify that extracted secrets are sent RAW during HTTP execution,
    while all output results and serialized dictionaries mask them as '***'.
    """
    received_auth_header: list[str] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str == "https://api.example.com/login":
            return httpx.Response(200, json={"token": "secret-jwt-999"})
        if url_str == "https://api.example.com/secure-data":
            auth = request.headers.get("authorization", "")
            received_auth_header.append(auth)
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    test1 = TestDefinition(
        name="Login",
        module="auth",
        request=TestRequestDefinition(
            method="POST", url="https://api.example.com/login"
        ),
        extract={"token": "$.token"},
        assertions=[{"type": "status", "equals": 200}],
    )
    test2 = TestDefinition(
        name="Get Secure Data",
        module="data",
        request=TestRequestDefinition(
            method="GET",
            url="https://api.example.com/secure-data",
            headers={"Authorization": "Bearer {{token}}"},
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(
        name="Secret Chain",
        module="auth",
        tests=[test1, test2],
    )

    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    run_result = service.run_collection(collection)

    # Side A: Sent RAW at runtime to target server
    assert len(received_auth_header) == 1
    assert received_auth_header[0] == "Bearer secret-jwt-999"

    # Side B: Masked in all stored and serialized result copies
    res1 = run_result.results[0]
    res2 = run_result.results[1]

    assert res1.extracted_variables["token"] == "***"
    assert res2.request_headers["Authorization"] == "***"

    serialized = json.dumps(run_result.to_dict())
    assert "secret-jwt-999" not in serialized
    assert "***" in serialized


def test_broken_chain_skips_dependent_step_but_runs_independent_step() -> None:
    """Covers: FR-16, FR-18, NFR-02

    Verify that when an upstream test fails, tests depending on its extracted
    variables are marked SKIPPED while independent tests still run.
    """

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str == "https://api.example.com/create":
            # Upstream test fails
            return httpx.Response(500, json={"error": "Database error"})
        if url_str == "https://api.example.com/health":
            # Independent health check succeeds
            return httpx.Response(200, json={"status": "healthy"})
        return httpx.Response(404)

    step1 = TestDefinition(
        name="Create Item",
        module="items",
        request=TestRequestDefinition(
            method="POST", url="https://api.example.com/create"
        ),
        extract={"item_id": "$.id"},
        assertions=[{"type": "status", "equals": 201}],
    )
    step2 = TestDefinition(
        name="Use Item",
        module="items",
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/items/{{item_id}}"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )
    step3 = TestDefinition(
        name="Health Check",
        module="system",
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/health"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(
        name="Chain Skip Suite", module="items", tests=[step1, step2, step3]
    )
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    run_result = service.run_collection(collection)

    assert run_result.total_tests == 3
    assert run_result.passed_tests == 1
    assert run_result.failed_tests == 1
    assert run_result.skipped_tests == 1

    # Step 1 failed
    assert run_result.results[0].status == CaseStatus.FAILED
    from apiscope.analysis.run_metrics import case_evidence

    assert case_evidence(run_result.results[0])["outcome"] == "extraction_failure"

    # Step 2 skipped because upstream item_id failed
    assert run_result.results[1].status == CaseStatus.SKIPPED
    assert (
        "upstream chained variable '{{item_id}}' was not extracted"
        in run_result.results[1].skip_reason
    )

    # Step 3 independent step executed and passed
    assert run_result.results[2].status == CaseStatus.PASSED


def test_extraction_failure_marks_test_failed_and_skips_dependent_step() -> None:
    """Covers: FR-16, FR-18, NFR-02

    Verify that when an upstream HTTP request succeeds and assertions pass
    but extraction fails, the test is marked FAILED and dependents SKIPPED.
    """

    def mock_handler(_request: httpx.Request) -> httpx.Response:
        # Returns 200 matching assertion, but missing 'user_id' field in body
        return httpx.Response(200, json={"status": "created_without_id"})

    step1 = TestDefinition(
        name="Step 1",
        module="auth",
        request=TestRequestDefinition(
            method="POST", url="https://api.example.com/step1"
        ),
        extract={"user_id": "$.user_id"},
        assertions=[{"type": "status", "equals": 200}],
    )
    step2 = TestDefinition(
        name="Step 2",
        module="auth",
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/users/{{user_id}}"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(
        name="Extraction Fail Suite", module="auth", tests=[step1, step2]
    )
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    run_result = service.run_collection(collection)

    assert run_result.results[0].status == CaseStatus.FAILED
    assert "matched no values in response" in run_result.results[0].error_message
    assert run_result.results[1].status == CaseStatus.SKIPPED
    assert (
        "upstream chained variable '{{user_id}}' was not extracted"
        in run_result.results[1].skip_reason
    )


def test_undefined_non_chained_variable_marks_test_error() -> None:
    """Covers: FR-18, NFR-02

    Verify that referencing a variable that was never part of any extraction rule
    records CaseStatus.ERROR without crashing suite execution.
    """
    test1 = TestDefinition(
        name="Bad Variable Test",
        module="misc",
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/items/{{unknown_var_123}}"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(name="Error Suite", module="misc", tests=[test1])
    service = RunService()

    run_result = service.run_collection(collection)

    assert run_result.total_tests == 1
    assert run_result.error_tests == 1
    assert run_result.results[0].status == CaseStatus.ERROR
    assert (
        "Missing required variable: 'unknown_var_123'"
        in run_result.results[0].error_message
    )


def test_network_timeout_and_ssrf_block_mark_test_error_without_crashing_run() -> None:
    """Covers: FR-18, NFR-02, NFR-04

    Verify that network transport timeouts and SSRF policy violations result in
    CaseStatus.ERROR while allowing remaining tests in the suite to execute.
    """

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "timeout" in url_str:
            raise httpx.ConnectTimeout("Connection timed out after 30s")
        return httpx.Response(200, json={"ok": True})

    test_timeout = TestDefinition(
        name="Timeout Test",
        module="net",
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/timeout"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )
    test_ssrf = TestDefinition(
        name="SSRF Test",
        module="security",
        request=TestRequestDefinition(method="GET", url="http://192.168.1.1/admin"),
        assertions=[{"type": "status", "equals": 200}],
    )
    test_ok = TestDefinition(
        name="Healthy Test",
        module="net",
        request=TestRequestDefinition(method="GET", url="https://api.example.com/ok"),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(
        name="Resilience Suite",
        module="net",
        tests=[test_timeout, test_ssrf, test_ok],
    )

    policy = TargetAccessPolicy(allow_private_networks=False)
    executor = RequestExecutor(
        policy=policy, transport=httpx.MockTransport(mock_handler)
    )
    service = RunService(executor=executor)

    run_result = service.run_collection(collection)

    assert run_result.total_tests == 3
    assert run_result.error_tests == 2
    assert run_result.passed_tests == 1

    assert run_result.results[0].status == CaseStatus.ERROR
    assert "timed out" in run_result.results[0].error_message.lower()

    assert run_result.results[1].status == CaseStatus.ERROR
    assert "private" in run_result.results[1].error_message.lower()

    assert run_result.results[2].status == CaseStatus.PASSED


def test_data_driven_execution_with_csv_and_json_isolates_rows() -> None:
    """Covers: FR-17, FR-18

    Verify that data-driven test execution iterates across CSV and JSON rows,
    records row_index, and isolates variable context between rows.
    """
    seen_items: list[tuple[str, int, bool]] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_items.append((body["sku"], body["qty"], body["exp"]))
        return httpx.Response(
            200, json={"status": "SAVED", "row_id": f"id-{body['sku']}"}
        )

    test_case = TestDefinition(
        name="Process Order Row",
        module="orders",
        request=TestRequestDefinition(
            method="POST",
            url="https://api.example.com/orders/batch",
            body={"sku": "{{item_sku}}", "qty": "{{quantity}}", "exp": "{{expedited}}"},
        ),
        extract={"extracted_id": "$.row_id"},
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(name="Order Batch", module="orders", tests=[test_case])
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    # 1. Run with examples/m4_orders_data.csv
    seen_items.clear()
    csv_run = service.run_collection(
        collection,
        data_file="examples/m4_orders_data.csv",
    )

    assert csv_run.total_tests == 3
    assert csv_run.all_passed is True
    assert [r.row_index for r in csv_run.results] == [0, 1, 2]
    assert seen_items == [
        ("0042", 3, True),
        ("007", 1, False),
        (999, 10, True),  # 999 without leading zero coerced to int in CSV
    ]

    # Verify extracted_id is row-specific
    assert csv_run.results[0].extracted_variables["extracted_id"] == "id-0042"
    assert csv_run.results[1].extracted_variables["extracted_id"] == "id-007"
    assert csv_run.results[2].extracted_variables["extracted_id"] == "id-999"

    # 2. Run with examples/m4_orders_data.json
    seen_items.clear()
    json_run = service.run_collection(
        collection,
        data_file="examples/m4_orders_data.json",
    )

    assert json_run.total_tests == 3
    assert json_run.all_passed is True
    assert [r.row_index for r in json_run.results] == [0, 1, 2]
    assert seen_items == [
        ("0042", 3, True),
        ("007", 1, False),
        ("999", 10, True),  # "999" is explicit string in JSON
    ]


def test_run_service_filters_by_module_and_tags() -> None:
    """Covers: FR-18

    Verify that RunService applies module filtering and tag filtering correctly
    before execution.
    """

    def mock_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    t1 = TestDefinition(
        name="User Auth",
        module="auth",
        tags=["smoke", "core"],
        request=TestRequestDefinition(method="GET", url="https://api.example.com/auth"),
        assertions=[{"type": "status", "equals": 200}],
    )
    t2 = TestDefinition(
        name="User Profile",
        module="users",
        tags=["core"],
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/users"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )
    t3 = TestDefinition(
        name="Create Invoice",
        module="billing",
        tags=["slow", "finance"],
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/invoice"
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(name="Filter Suite", module="all", tests=[t1, t2, t3])
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    # Filter by module
    module_run = service.run_collection(collection, module="auth")
    assert module_run.total_tests == 1
    assert module_run.results[0].test_name == "User Auth"

    # Filter by tags
    tag_run = service.run_collection(collection, tags=["slow"])
    assert tag_run.total_tests == 1
    assert tag_run.results[0].test_name == "Create Invoice"

    # Both data_rows and data_file conflict
    with pytest.raises(DefinitionError, match="Specify either data_rows or data_file"):
        service.run_collection(collection, data_rows=[{"a": 1}], data_file="dummy.csv")


def test_run_duration_limit_skips_remaining_tests_when_exceeded() -> None:
    """Covers: FR-18, NFR-02

    Verify that when suite run duration exceeds max_run_duration_seconds,
    remaining tests are marked SKIPPED with an explanatory skip_reason.
    """
    call_count = 0
    start_time = datetime(2026, 11, 12, 10, 0, 0, tzinfo=UTC)
    expired_time = datetime(2026, 11, 12, 10, 5, 1, tzinfo=UTC)  # +301 seconds

    def fake_clock() -> datetime:
        nonlocal call_count
        call_count += 1
        # Start and first test at start_time, second test advances past 300s limit
        if call_count <= 2:
            return start_time
        return expired_time

    def mock_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    t1 = TestDefinition(
        name="Fast Test",
        module="core",
        request=TestRequestDefinition(method="GET", url="https://api.example.com/t1"),
        assertions=[{"type": "status", "equals": 200}],
    )
    t2 = TestDefinition(
        name="Timed Out Test",
        module="core",
        request=TestRequestDefinition(method="GET", url="https://api.example.com/t2"),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(name="Timeout Suite", module="core", tests=[t1, t2])
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        clock=fake_clock,
        max_run_duration_seconds=300.0,
    )

    run_result = service.run_collection(collection)

    assert run_result.total_tests == 2
    assert run_result.passed_tests == 1
    assert run_result.skipped_tests == 1
    assert run_result.results[0].status == CaseStatus.PASSED
    assert run_result.results[1].status == CaseStatus.SKIPPED
    assert "Run duration exceeded maximum limit" in run_result.results[1].skip_reason


def test_run_service_with_environment_variables_and_secrets() -> None:
    """Covers: FR-18, NFR-03

    Verify that an explicit Environment with secret keys propagates into the run,
    resolves raw at runtime, and masks secrets in results and environment_name.
    """

    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-secret") == "my-top-secret"
        return httpx.Response(200, json={"message": "welcome"})

    env = Environment(
        name="staging",
        variables={
            "base_url": "https://api.example.com",
            "top_secret": "my-top-secret",
        },
        secrets={"top_secret"},
    )

    test = TestDefinition(
        name="Env Test",
        module="core",
        request=TestRequestDefinition(
            method="GET",
            url="{{base_url}}/items",
            headers={"x-secret": "{{top_secret}}"},
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(name="Env Suite", module="core", tests=[test])
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    run_result = service.run_collection(collection, environment=env)

    assert run_result.environment_name == "staging"
    assert run_result.all_passed is True
    res = run_result.results[0]
    assert res.request_headers["x-secret"] == "***"


def test_run_service_empty_assertions_fails_unverified() -> None:
    """Covers: FR-18, NFR-02

    Verify that a test case with zero assertions is marked CaseStatus.FAILED
    as unverified.
    """

    def mock_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    test = TestDefinition(
        name="No Assertions Test",
        module="core",
        request=TestRequestDefinition(
            method="GET", url="https://api.example.com/check"
        ),
        assertions=[],  # 0 assertions
    )

    collection = TestCollection(name="Unverified Suite", module="core", tests=[test])
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    run_result = service.run_collection(collection)

    assert run_result.total_tests == 1
    assert run_result.failed_tests == 1
    assert run_result.results[0].status == CaseStatus.FAILED
    assert "unverified" in run_result.results[0].error_message.lower()
    from apiscope.analysis.run_metrics import case_evidence

    assert case_evidence(run_result.results[0])["outcome"] == "unverified_failure"


def test_run_service_nested_list_and_templated_dict_keys() -> None:
    """Covers: FR-16, FR-18

    Verify that variable discovery and resolution works through nested list bodies
    and templated dictionary keys.
    """
    captured_body: list[dict] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_body.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"id": 100})

    test = TestDefinition(
        name="List and Dict Keys Test",
        module="core",
        request=TestRequestDefinition(
            method="POST",
            url="https://api.example.com/bulk",
            body={
                "{{prefix}}_key": "value",
                "items": ["{{item_1}}", "{{item_2}}"],
            },
        ),
        assertions=[{"type": "status", "equals": 200}],
    )

    collection = TestCollection(name="Complex Body Suite", module="core", tests=[test])
    executor = RequestExecutor(transport=httpx.MockTransport(mock_handler))
    service = RunService(
        executor=executor,
        safety_policy=ExecutionSafetyPolicy.permissive(),
    )

    run_result = service.run_collection(
        collection,
        data_rows=[{"prefix": "dynamic", "item_1": "apple", "item_2": "banana"}],
    )

    assert run_result.all_passed is True
    assert len(captured_body) == 1
    assert captured_body[0]["dynamic_key"] == "value"
    assert captured_body[0]["items"] == ["apple", "banana"]


@pytest.mark.parametrize(
    "rules,assertion_passed",
    [
        ([{"type": "status", "equals": 200}], True),
        ([{"type": "status", "equals": 404}], False),
        ([{"type": "status"}], None),
        ([], None),
    ],
)
def test_failed_producer_invalidates_seed_and_fresh_producer_restores_it(
    rules, assertion_passed
):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(
            200, json={"id": "fresh"} if request.url.path == "/fresh" else {}
        )

    ok = [{"type": "status", "equals": 200}]

    def step(path, assertions, extract=False):
        return TestDefinition(
            name=path,
            module="items",
            request=TestRequestDefinition(
                method="GET", url="https://api.example.com/" + path
            ),
            assertions=assertions,
            extract={"item_id": "$.id"} if extract else {},
        )

    cases = [
        step("missing", rules, True),
        step("before/{{item_id}}", ok),
        step("health", ok),
        step("fresh", ok, True),
        step("after/{{item_id}}", ok),
    ]
    suite = TestCollection(name="recovery", module="items", tests=cases)
    service = RunService(
        executor=RequestExecutor(transport=httpx.MockTransport(handler))
    )
    run = service.run_collection(
        suite, environment=Environment(name="test", variables={"item_id": "default"})
    )
    assert paths == ["/missing", "/health", "/fresh", "/after/fresh"]
    assert run.results[0].status == CaseStatus.FAILED
    assert run.results[0].extraction_errors
    assert run.results[0].to_dict()["assertion_passed"] is assertion_passed
    assert run.results[1].status == CaseStatus.SKIPPED
    assert not run.timed_out


@pytest.mark.parametrize("operation", ["dry_run", "run_collection"])
@pytest.mark.parametrize("legacy", [True, False])
def test_conflicting_legacy_flag_rejected(operation, legacy):
    suite = load_collection("examples/m4_chaining_suite.yaml")
    service = RunService()
    try:
        with pytest.raises(ValueError, match="conflicts"):
            getattr(service, operation)(
                suite,
                allow_mutation=legacy,
                safety_policy=ExecutionSafetyPolicy(
                    allow_mutations=True, allow_destructive=False
                ),
            )
    finally:
        service.close()


def test_duration_exhaustion_sets_serialized_warnings():
    start = datetime(2026, 12, 18, tzinfo=UTC)
    late = start.replace(hour=1)
    ticks = iter([start, start])
    with RequestExecutor(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    ) as executor:
        service = RunService(executor=executor, clock=lambda: next(ticks, late))
        cases = [
            TestDefinition(
                name=str(i),
                module="core",
                request=TestRequestDefinition(
                    method="GET", url="https://api.example.com/ok"
                ),
                assertions=[{"type": "status", "equals": 200}],
            )
            for i in range(2)
        ]
        result = service.run_collection(
            TestCollection(name="timeout", module="core", tests=cases)
        )
    assert result.skipped_tests == 1
    assert result.to_dict()["timed_out"] and result.has_warnings
    assert not result.all_passed


def test_persisted_policy_denial_keeps_safe_structured_evidence(tmp_path):
    credential = "synthetic-persisted-query-secret"
    definition = TestDefinition(
        name="blocked delete",
        module="items",
        request=TestRequestDefinition(
            method="DELETE",
            url=f"https://api.example.com/items?tenant_key={credential}",
            auth=ApiKeyAuth(name="tenant_key", value=credential, location="query"),
        ),
    )
    sent = []
    service = RunService(
        executor=RequestExecutor(
            transport=httpx.MockTransport(
                lambda request: sent.append(request) or httpx.Response(204)
            )
        )
    )
    run = service.run_collection(
        TestCollection(name="blocked", module="items", tests=[definition]),
        safety_policy=ExecutionSafetyPolicy.read_only(),
    )
    case = run.results[0]
    assert case.policy_blocked is True
    assert case.dispatch_attempted is False
    assert case.skip_reason is not None
    assert credential not in case.skip_reason
    assert "https://api.example.com" not in case.skip_reason
    assert "DELETE" in case.skip_reason and "DESTRUCTIVE" in case.skip_reason
    assert credential not in run.to_dict()["results"][0]["skip_reason"]
    assert sent == []

    database = DatabaseManager(tmp_path / "safe-policy-denial.db")
    try:
        repository = RunRepository(database)
        repository.save_run(run)
        stored = repository.get_run(run.run_id)
        assert stored is not None
        persisted = stored.results[0]
        assert persisted.dispatch_attempted is False
        assert persisted.skip_reason == case.skip_reason
        assert credential not in persisted.to_dict()["skip_reason"]
    finally:
        database.close()


@pytest.mark.parametrize(
    "env_name", ["prod", "production", "live", "restricted", "test"]
)
def test_matching_explicit_and_legacy_permissions_preserve_environment_fence(env_name):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"id": 1})

    policy = ExecutionSafetyPolicy(
        allow_mutations=True,
        allow_destructive=True,
        blocked_environments={"restricted"},
        endpoint_overrides={"/item": "READ_ONLY"},
    )
    case = TestDefinition(
        name="remove",
        module="core",
        request=TestRequestDefinition(
            method="DELETE", url="https://api.example.com/item"
        ),
        extract={"id": "$.id"},
        assertions=[{"type": "status", "equals": 201}],
    )
    suite = TestCollection(name="matching", module="core", tests=[case])
    with RequestExecutor(transport=httpx.MockTransport(handler)) as executor:
        service = RunService(executor=executor)
        options = {
            "safety_policy": policy,
            "allow_mutation": True,
            "environment": Environment(name=env_name),
        }
        preview = service.dry_run(suite, **options)
        result = service.run_collection(suite, **options).results[0]
    assert preview.executable_count == int(env_name == "test")
    if env_name == "test":
        assert calls == ["DELETE"] and result.assertion_passed is False
        assert not result.extraction_errors
    else:
        assert calls == [] and result.status == CaseStatus.SKIPPED


def test_single_value_extractor_missing_output_invalidates_seed():
    class MissingExtractor:
        def extract(self, _response, _expression):
            return None

    suite = load_collection("examples/m4_chaining_suite.yaml")
    first = suite.tests[0]
    with RequestExecutor(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                201, json={"id": 1, "token": "sample", "status": "ACTIVE"}
            )
        )
    ) as executor:
        result = RunService(
            executor=executor, extractor=MissingExtractor()
        ).run_collection(
            suite,
            environment=Environment(
                name="test", variables=dict.fromkeys(first.extract, "seed")
            ),
            allow_mutation=True,
        )
    assert result.results[0].status == CaseStatus.FAILED
    assert result.results[0].extraction_errors
    assert result.results[1].status == CaseStatus.SKIPPED


@pytest.mark.parametrize(
    "auth",
    [
        BearerAuth(token="{{credential}}"),
        ApiKeyAuth(name="X-Key", value="{{credential}}"),
        BasicAuth(username="{{credential}}", password="{{credential}}"),
    ],
)
def test_auth_dependencies_and_row_isolation(auth):
    observed = []

    def handler(request):
        observed.append(request.url.path)
        if request.url.path.startswith("/fresh/"):
            return httpx.Response(200, json={"token": request.url.path.split("/")[-1]})
        if request.url.path == "/authorized":
            assert request.headers.get("authorization") or request.headers.get("x-key")
        return httpx.Response(200, json={})

    def case(name, path, authorization=None, extract=False):
        return TestDefinition(
            name=name,
            module="auth",
            request=TestRequestDefinition(
                method="GET", url="https://example.com/" + path, auth=authorization
            ),
            extract={"credential": "$.token"} if extract else {},
            assertions=[{"type": "status", "equals": 200}],
        )

    suite = TestCollection(
        name="auth",
        module="auth",
        tests=[
            case("undefined", "undefined", auth),
            case("producer", "missing", extract=True),
            case("dependent", "dependent", auth),
            case("independent", "public"),
            case("recover", "fresh/{{row}}", extract=True),
            case("authorized", "authorized", auth),
        ],
    )
    with RequestExecutor(transport=httpx.MockTransport(handler)) as executor:
        service = RunService(executor=executor)
        preview = service.dry_run(suite)
        run = service.run_collection(
            suite, data_rows=[{"row": "dummy-a"}, {"row": "dummy-b"}]
        )
    assert "credential" in preview.missing_variables
    assert observed == [
        "/missing",
        "/public",
        "/fresh/dummy-a",
        "/authorized",
        "/missing",
        "/public",
        "/fresh/dummy-b",
        "/authorized",
    ]
    for offset in (0, 6):
        assert run.results[offset].status == CaseStatus.ERROR
        assert run.results[offset + 2].status == CaseStatus.SKIPPED
        assert (
            run.results[offset].dispatch_attempted
            is run.results[offset + 2].dispatch_attempted
            is False
        )
        assert run.results[offset + 5].status == CaseStatus.PASSED


def test_auth_resolution_error_is_sanitized_and_independent_case_runs():
    class FailingResolver(VariableResolver):
        def resolve(self, _template, _context):
            raise VariableResolutionError("sensitive dummy credential")

    cases = [
        TestDefinition(
            name=name,
            module="auth",
            request=TestRequestDefinition(
                method="GET", url=f"https://example.com/{name}", auth=auth
            ),
            assertions=[{"type": "status", "equals": 200}],
        )
        for name, auth in [("first", BearerAuth("dummy")), ("independent", None)]
    ]
    calls = []
    progress = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200)

    with RequestExecutor(transport=httpx.MockTransport(handler)) as executor:
        result = RunService(
            executor=executor, resolver=FailingResolver()
        ).run_collection(
            TestCollection(name="auth", module="auth", tests=cases),
            on_progress=lambda current, _total, _message: progress.append(current),
        )
    assert calls == ["/independent"] and progress == [1, 2]
    assert result.results[0].status == CaseStatus.ERROR
    assert result.results[0].dispatch_attempted is False
    assert "sensitive dummy credential" not in json.dumps(result.to_dict())


def test_sensitive_header_names_are_masked_in_public_and_persisted_run_results(
    tmp_path,
):
    raw_values = {
        "request_api": "unknown-request-api-sentinel",
        "request_session": "unknown-request-session-sentinel",
        "response_api": "unknown-response-api-sentinel",
        "response_session": "unknown-response-session-sentinel",
        "response_session_id": "unknown-session-id-sentinel",
    }
    sent_requests = []

    def handler(request):
        sent_requests.append(dict(request.headers))
        return httpx.Response(
            200,
            headers={
                "X-Api-Key": raw_values["response_api"],
                "x-CuStOm-SeSsIoN": raw_values["response_session"],
                "X-Session-Id": raw_values["response_session_id"],
                "X-Trace": "ordinary-response-value",
            },
            json={"ok": True},
        )

    definition = TestDefinition(
        "header redaction",
        "security",
        TestRequestDefinition(
            "GET",
            "https://example.test/resource",
            headers={
                "X-Custom-Key": raw_values["request_api"],
                "X-CUSTOM-SESSION": raw_values["request_session"],
                "X-Trace": "ordinary-request-value",
            },
            auth=ApiKeyAuth("x-custom-key", "custom-auth-sentinel"),
        ),
        assertions=[{"type": "status", "equals": 200}],
    )
    collection = TestCollection("header-security", "security", tests=[definition])
    with RequestExecutor(transport=httpx.MockTransport(handler)) as executor:
        run = RunService(executor=executor).run_collection(collection)

    case = run.results[0]
    assert case.status == CaseStatus.PASSED
    assert sent_requests[0]["x-custom-key"] == "custom-auth-sentinel"
    assert sent_requests[0]["x-custom-session"] == raw_values["request_session"]
    assert case.request_headers["X-Custom-Key"] == "***"
    assert case.request_headers["X-CUSTOM-SESSION"] == "***"
    assert case.request_headers["X-Trace"] == "ordinary-request-value"
    assert case.response_headers["x-api-key"] == "***"
    assert case.response_headers["x-custom-session"] == "***"
    assert case.response_headers["x-session-id"] == "***"
    assert case.response_headers["x-trace"] == "ordinary-response-value"

    db = DatabaseManager(tmp_path / "headers.db")
    try:
        repo = RunRepository(db)
        repo.save_run(run)
        # Simulate an older row written before header-name classification.
        with db.connection() as conn:
            conn.execute(
                "UPDATE case_results SET request_headers_json=?, response_headers_json=? WHERE run_id=?",
                (
                    json.dumps(
                        {"X-Api-Key": raw_values["request_api"], "X-Trace": "keep"}
                    ),
                    json.dumps(
                        {
                            "X-Api-Key": raw_values["response_api"],
                            "X-Custom-Session": raw_values["response_session"],
                            "X-Session-Id": raw_values["response_session_id"],
                            "X-Trace": "keep-response",
                        }
                    ),
                    run.run_id,
                ),
            )
        historical = repo.get_run(run.run_id)
        assert historical is not None
        assert historical.results[0].request_headers == {
            "X-Api-Key": "***",
            "X-Trace": "keep",
        }
        assert historical.results[0].response_headers == {
            "X-Api-Key": "***",
            "X-Custom-Session": "***",
            "X-Session-Id": "***",
            "X-Trace": "keep-response",
        }
        public = json.dumps(historical.to_dict())
        assert all(value not in public for value in raw_values.values())
        with db.connection() as conn:
            stored = conn.execute(
                "SELECT response_headers_json FROM case_results WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        assert raw_values["response_api"] in stored
    finally:
        db.close()


def test_sensitive_custom_api_key_header_is_masked_for_blocked_and_error_cases():
    definition = TestDefinition(
        "blocked header redaction",
        "security",
        TestRequestDefinition(
            "POST",
            "https://example.test/resource",
            headers={"X-Priv-Key": "custom-header-sentinel", "X-Trace": "safe"},
            auth=ApiKeyAuth("x-priv-key", "auth-sentinel"),
        ),
        assertions=[{"type": "status", "equals": 200}],
    )
    collection = TestCollection("header-security", "security", tests=[definition])
    blocked = RunService(executor=object()).run_collection(collection)
    assert blocked.results[0].status == CaseStatus.SKIPPED
    assert blocked.results[0].request_headers["X-Priv-Key"] == "***"
    assert blocked.results[0].request_headers["X-Trace"] == "safe"

    class FailedExecutor:
        def execute(self, request, **kwargs):
            _ = request, kwargs
            raise RuntimeError("transport failed")

        def close(self):
            return None

    failed = RunService(executor=FailedExecutor()).run_collection(
        collection, safety_policy=ExecutionSafetyPolicy.permissive()
    )
    assert failed.results[0].status == CaseStatus.ERROR
    assert failed.results[0].request_headers["X-Priv-Key"] == "***"
    assert failed.results[0].request_headers["X-Trace"] == "safe"


def test_run_service_capture_tracks_rows_correlation_provenance_and_logical_calls():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    collection = TestCollection(
        name="capture suite",
        module="capture",
        tests=[
            TestDefinition(
                name="generated correlation",
                module="capture",
                request=TestRequestDefinition(
                    method="GET", url="https://api.example.com/items/{{item}}"
                ),
                assertions=[{"type": "status", "equals": 200}],
            ),
            TestDefinition(
                name="caller correlation",
                module="capture",
                request=TestRequestDefinition(
                    method="GET",
                    url="https://api.example.com/items/{{item}}/detail",
                    headers={"X-Correlation-ID": "caller-fixed"},
                ),
                assertions=[{"type": "status", "equals": 200}],
            ),
        ],
    )
    capture = ReplayCapture()
    with RequestExecutor(transport=httpx.MockTransport(handler)) as executor:
        result = RunService(
            executor=executor,
            correlation_id_generator=lambda: "generated-fixed",
        ).run_collection(
            collection,
            data_rows=[{"item": "one"}, {"item": "two"}],
            capture_observer=capture,
        )

    assert result.all_passed
    assert len(calls) == len(capture.exchanges) == 4
    assert [item.ordinal for item in capture.exchanges] == [0, 1, 2, 3]
    assert [item.row_index for item in capture.exchanges] == [0, 0, 1, 1]
    assert [item.generated_correlation_id for item in capture.exchanges] == [
        True,
        False,
        True,
        False,
    ]
    assert capture.exchanges[0].request.headers["X-Correlation-ID"] == "generated-fixed"
    assert capture.exchanges[1].request.headers["X-Correlation-ID"] == "caller-fixed"
    capture.clear()
    assert capture.exchanges == [] and capture.retained_bytes == 0


def test_capture_limit_stops_baseline_dispatch_before_next_case():
    from apiscope.trust.mutation_proxy import MAX_RESPONSE_BYTES

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text="x" * (MAX_RESPONSE_BYTES + 1))

    collection = TestCollection(
        name="oversized capture",
        module="capture",
        tests=[
            TestDefinition(
                name=f"case {index}",
                module="capture",
                request=TestRequestDefinition(
                    method="GET", url=f"https://api.example.com/{index}"
                ),
                assertions=[{"type": "status", "equals": 200}],
            )
            for index in range(2)
        ],
    )
    capture = ReplayCapture()
    with (
        RequestExecutor(transport=httpx.MockTransport(handler)) as executor,
        pytest.raises(CaptureLimitError, match="capture_response_body_limit"),
    ):
        RunService(executor=executor).run_collection(
            collection, capture_observer=capture
        )
    assert len(calls) == 1
    assert capture.exchanges == []
    capture.clear()


def test_redaction_bookkeeping_preserves_user_variables_and_missing_resolution():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/discover":
            return httpx.Response(200, headers={"X-Session": "credential-A"})
        return httpx.Response(200)

    discover = TestDefinition(
        "discover",
        "redaction",
        TestRequestDefinition("GET", "https://example.test/discover"),
        assertions=[{"type": "status", "equals": 200}],
    )
    consume = TestDefinition(
        "consume",
        "redaction",
        TestRequestDefinition("GET", "https://example.test/{{__apiscope_redaction_0}}"),
        assertions=[{"type": "status", "equals": 200}],
    )
    collection = TestCollection("redaction", "redaction", tests=[discover, consume])
    environment = Environment("test", {"__apiscope_redaction_0": "legitimate-value"})
    run = RunService(
        executor=RequestExecutor(transport=httpx.MockTransport(handler))
    ).run_collection(collection, environment=environment)
    assert run.total_tests == 2
    assert requests[-1].url.path == "/legitimate-value"
    assert len(requests) == 2

    requests.clear()
    missing = RunService(
        executor=RequestExecutor(transport=httpx.MockTransport(handler))
    ).run_collection(TestCollection("missing", "redaction", tests=[consume]))
    assert missing.results[0].status == CaseStatus.ERROR
    assert not requests


@pytest.mark.parametrize("credential", ["x", "ab", "xyz"])
def test_short_sensitive_credentials_are_masked_after_evaluation_and_persistence(
    tmp_path, credential
):
    raw_responses = []
    requests = []

    def handler(request):
        requests.append(request)
        current = len(requests)
        response = httpx.Response(
            200,
            headers={
                "X-Session": credential if current == 1 else f"other-{credential}"
            },
            json={
                "credential": credential if current == 1 else f"other-{credential}",
                "nested": {"echo": credential, "safe": "stable"},
            },
        )
        raw_responses.append(response)
        return response

    passing = TestDefinition(
        "passing header",
        "redaction",
        TestRequestDefinition("GET", "https://example.test/pass"),
        extract={
            "ordinary_alias": "$.credential",
            "safe_alias": "$.nested.safe",
        },
        assertions=[
            {"type": "header_exists", "name": "X-Session"},
            {"type": "header_equals", "name": "X-Session", "equals": credential},
        ],
    )
    failing = TestDefinition(
        "failing header",
        "redaction",
        TestRequestDefinition(
            "GET",
            "https://example.test/{{ordinary_alias}}",
            headers={"X-Use": "{{ordinary_alias}}"},
        ),
        assertions=[
            {"type": "header_equals", "name": "X-Session", "equals": "different"}
        ],
    )
    run = RunService(
        executor=RequestExecutor(transport=httpx.MockTransport(handler))
    ).run_collection(
        TestCollection("short-secrets", "redaction", tests=[passing, failing])
    )
    assert run.results[0].assertion_passed is True
    assert run.results[1].assertion_passed is False
    assert run.results[1].request_headers["X-Use"] == "***"
    assert run.results[1].assertion_results[0]["actual"] == "***"
    assert run.results[1].assertion_results[0]["expected"] == "***"
    assert run.results[0].assertion_results[0]["passed"] is True
    assert run.results[0].assertion_results[0]["actual"] == "***"
    assert run.results[0].assertion_results[1]["passed"] is True
    assert run.results[0].assertion_results[1]["expected"] == "***"
    assert (
        run.results[0].assertion_results[1]["message"]
        == "Sensitive header assertion evaluated."
    )
    assert run.results[0].extracted_variables["ordinary_alias"] == "***"
    assert run.results[0].extracted_variables["safe_alias"] == "stable"
    assert run.results[1].error_message == "1 of 1 assertions failed"
    preview = json.loads(run.results[0].response_body)
    assert preview["credential"] == "***"
    assert preview["nested"] == {"echo": "***", "safe": "stable"}
    assert json.loads(run.results[1].response_body)["nested"]["echo"] == "***"
    assert requests[1].url.path == f"/{credential}"
    assert raw_responses[0].headers["X-Session"] == credential
    assert raw_responses[0].json()["credential"] == credential

    database = DatabaseManager(tmp_path / f"short-{len(credential)}.db")
    try:
        repository = RunRepository(database)
        repository.save_run(run)
        stored = repository.get_run(run.run_id)
        assert stored is not None
        assert stored.results[0].assertion_results[0]["actual"] == "***"
        assert stored.results[0].extracted_variables["ordinary_alias"] == "***"
        assert stored.results[0].extracted_variables["safe_alias"] == "stable"
        assert json.loads(stored.results[0].response_body)["credential"] == "***"
    finally:
        database.close()


def test_contextual_credentials_reset_between_parameter_rows():
    credential = "row-secret-value"

    def handler(request):
        if request.url.path == "/first":
            return httpx.Response(
                200,
                headers={"X-Session": credential},
                json={"echo": credential},
            )
        return httpx.Response(200, json={"echo": credential})

    definition = TestDefinition(
        "row isolation",
        "redaction",
        TestRequestDefinition("GET", "https://example.test/{{path}}"),
        assertions=[{"type": "status", "equals": 200}],
    )
    run = RunService(
        executor=RequestExecutor(transport=httpx.MockTransport(handler))
    ).run_collection(
        TestCollection("row-isolation", "redaction", tests=[definition]),
        data_rows=[{"path": "first"}, {"path": "second"}],
    )
    assert json.loads(run.results[0].response_body)["echo"] == "***"
    assert json.loads(run.results[1].response_body)["echo"] == credential
