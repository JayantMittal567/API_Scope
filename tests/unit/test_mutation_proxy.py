import hashlib
import json
import socket
import urllib.request
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

import apiscope.trust.mutation_proxy as mutation_proxy
from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.assertions.models import AssertionResult, AssertionSummary
from apiscope.core.executor import RequestExecutor
from apiscope.core.models import BearerAuth, HttpRequest, HttpResponse
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.core.run_service import RunService
from apiscope.core.safety import ExecutionSafetyPolicy
from apiscope.definitions.collection import TestCollection
from apiscope.definitions.environment import Environment
from apiscope.definitions.models import TestDefinition, TestRequestDefinition
from apiscope.trust.mutation_proxy import (
    MutantOutcome,
    OfflineReplayExecutor,
    ReplayExchange,
    ReplayMismatchError,
    _iter_json_mutations,
    classify_mutant_outcome,
    generate_candidates,
    run_mutation_campaign,
)


def _case(
    *,
    rules=(),
    body='{"name":"ok","enabled":true}',
    status=CaseStatus.PASSED,
    assertion_passed=True,
    errors=(),
):
    return CaseResult(
        test_name="read item",
        module="items",
        tags=[],
        status=status,
        verified=True,
        method="GET",
        url="https://example.test/items/1",
        status_code=200,
        elapsed_ms=1.0,
        request_headers={},
        assertion_results=[
            {"passed": True, "evaluation_error": False, "status": "PASS"} for _ in rules
        ],
        extracted_variables={},
        extraction_errors=list(errors),
        assertion_passed=assertion_passed,
        dispatch_attempted=True,
        response_body=body,
        response_headers={
            "Content-Type": "application/json",
            "X-Oracle": "stable",
        },
    )


def _fixture(body='{"name":"ok","enabled":true}', rules=None):
    default_rules = [
        {"type": "status", "equals": 200},
        {"type": "jsonpath", "path": "$.name", "equals": "ok"},
    ]
    actual_rules = default_rules if rules is None else rules
    definition = TestDefinition(
        name="read item",
        module="items",
        request=TestRequestDefinition(method="GET", url="https://example.test/items/1"),
        assertions=actual_rules,
    )
    collection = TestCollection(name="items-suite", module="items", tests=[definition])
    request = definition.to_http_request()
    response = HttpResponse(
        status_code=200,
        headers={"Content-Type": "application/json", "X-Oracle": "stable"},
        body=body,
    )
    exchange = ReplayExchange(
        "read item",
        "items",
        None,
        0,
        request,
        response,
        generated_correlation_id=True,
    )
    now = datetime.now(UTC)
    baseline = RunResult(
        "baseline",
        None,
        now,
        now,
        1,
        1,
        1,
        0,
        0,
        0,
        [_case(rules=actual_rules, body=body)],
    )
    return collection, baseline, exchange


def _captured_baseline(collection, responses, *, environment=None, data_rows=None):
    class Recorder:
        def __init__(self):
            self.requests = []
            self.position = 0

        def execute(self, request, **kwargs):
            _ = kwargs.get("safety_policy"), kwargs.get("environment")
            self.requests.append(request)
            response = responses[self.position]
            self.position += 1
            return response

    recorder = Recorder()
    baseline = RunService(executor=recorder).run_collection(
        collection,
        environment=environment,
        data_rows=data_rows,
        safety_policy=ExecutionSafetyPolicy.read_only(),
    )
    exchanges = [
        ReplayExchange(
            case.test_name,
            case.module,
            case.row_index,
            ordinal,
            request,
            responses[ordinal],
            generated_correlation_id=True,
        )
        for ordinal, (case, request) in enumerate(
            zip(baseline.results, recorder.requests, strict=True)
        )
    ]
    return baseline, exchanges


def test_generation_is_deterministic_bounded_and_does_not_mutate_capture():
    collection, baseline, exchange = _fixture()
    original = exchange.response.body
    left_batch = generate_candidates([exchange], max_candidates=8)
    right_batch = generate_candidates([exchange], max_candidates=8)
    left, omitted_left = left_batch
    right, omitted_right = right_batch
    assert [m.mutation_id for m in left] == [m.mutation_id for m in right]
    assert [m.location for m in left] == [m.location for m in right]
    assert len(left) == 8 and left_batch.truncated and right_batch.truncated
    assert omitted_left == omitted_right == 0
    assert exchange.response.body == original
    assert any(m.category == "status" for m in left)
    assert any(m.category == "json" for m in left)


@pytest.mark.parametrize(
    ("budget", "expected", "truncated"), [(4, 4, False), (3, 3, True), (0, 0, True)]
)
def test_candidate_budget_truncates_only_after_unique_overflow(
    budget, expected, truncated
):
    exchange = ReplayExchange(
        "case",
        "module",
        None,
        0,
        HttpRequest("GET", "https://example.test"),
        HttpResponse(204, {"X-Test": "value"}, ""),
    )
    batch = generate_candidates([exchange], budget)
    assert len(batch.candidates) == expected
    assert batch.truncated is truncated


def test_zero_budget_with_no_eligible_candidate_is_not_truncated():
    batch = generate_candidates([], 0)
    assert batch.candidates == ()
    assert batch.truncated is False


def test_equivalent_candidates_after_exact_budget_do_not_mark_truncated(monkeypatch):
    exchange = ReplayExchange(
        "case",
        "module",
        None,
        0,
        HttpRequest("GET", "https://example.test"),
        HttpResponse(200, {"Content-Type": "application/json"}, "[]"),
    )
    monkeypatch.setattr(
        mutation_proxy,
        "_iter_json_mutations",
        lambda value: iter([("same", (), value), ("same-again", (), value)]),
    )
    batch = generate_candidates([exchange], 5)
    assert len(batch.candidates) == 5
    assert batch.truncated is False


def test_omitted_mutants_make_campaign_partial_without_changing_score_denominator():
    collection, _, _ = _fixture()
    collection.tests[0].assertions = [{"type": "status", "equals": 200}]
    body = '{"value":"' + ("x" * 65524) + '"}'
    baseline, exchanges = _captured_baseline(
        collection,
        [HttpResponse(200, {"Content-Type": "application/json"}, body)],
    )
    report = run_mutation_campaign(collection, baseline, exchanges)
    assert report.candidates_omitted > 0
    assert report.complete is False
    assert report.campaign_reason == "candidate_omissions"
    assert report.oracle_kill_score == round(
        100 * report.killed / (report.killed + report.survived), 2
    )
    limited = run_mutation_campaign(collection, baseline, exchanges, max_candidates=5)
    assert limited.complete is False
    assert limited.truncated is True
    assert limited.candidates_omitted > 0
    assert limited.campaign_reason == "candidate_limit_reached"


def test_contextual_redaction_comes_from_unmutated_run_service_replay():
    definitions = [
        TestDefinition(
            "get first",
            "chain",
            TestRequestDefinition(
                "GET",
                "https://example.test/first?environment={{api_token}}",
                auth=BearerAuth("{{client_id}}"),
            ),
            extract={"session_token": "$.session"},
            assertions=[{"type": "status", "equals": 200}],
        ),
        TestDefinition(
            "get second",
            "chain",
            TestRequestDefinition(
                "GET", "https://example.test/second?session={{session_token}}"
            ),
            assertions=[{"type": "status", "equals": 200}],
        ),
    ]
    collection = TestCollection("context-suite", "chain", tests=definitions)
    rows = [{"client_id": "row-auth-a"}, {"client_id": "row-auth-b"}]
    environment = Environment("staging", {"api_token": "environment-token-sentinel"})
    responses = []
    for index in range(2):
        responses.extend(
            [
                HttpResponse(
                    200,
                    {
                        "Content-Type": "application/json",
                        "X-Api-Key": f"header-api-sentinel-{index}",
                        "X-Custom-Session": f"header-session-sentinel-{index}",
                    },
                    json.dumps(
                        {
                            "session": f"extracted-session-sentinel-{index}",
                            "echo": "environment-token-sentinel",
                        }
                    ),
                ),
                HttpResponse(
                    200,
                    {"Content-Type": "application/json"},
                    '{"ok":true}',
                ),
            ]
        )
    baseline, exchanges = _captured_baseline(
        collection, responses, environment=environment, data_rows=rows
    )
    report = run_mutation_campaign(
        collection, baseline, exchanges, environment=environment, data_rows=rows
    )
    assert report.oracle_kill_score is not None
    public = json.dumps(report.to_dict())
    for secret in [
        "row-auth-a",
        "row-auth-b",
        "environment-token-sentinel",
        "extracted-session-sentinel-0",
        "extracted-session-sentinel-1",
        "header-api-sentinel-0",
        "header-api-sentinel-1",
        "header-session-sentinel-0",
        "header-session-sentinel-1",
    ]:
        assert secret not in public


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        ("url", "baseline_requalification_failed"),
        ("body", "baseline_requalification_failed"),
        ("headers", "baseline_requalification_failed"),
        ("status", "capture_response_mismatch"),
        ("request", "baseline_replay_ReplayMismatchError"),
    ],
)
def test_public_or_capture_evidence_tampering_fails_before_scoring(
    monkeypatch, tamper, reason
):
    collection, baseline, exchange = _fixture()
    if tamper == "url":
        baseline = replace(
            baseline,
            results=[replace(baseline.results[0], url="https://tampered.test/")],
        )
    elif tamper == "body":
        baseline = replace(
            baseline, results=[replace(baseline.results[0], response_body="tampered")]
        )
    elif tamper == "headers":
        baseline = replace(
            baseline,
            results=[
                replace(baseline.results[0], response_headers={"X-Tampered": "yes"})
            ],
        )
    elif tamper == "status":
        baseline = replace(
            baseline,
            results=[replace(baseline.results[0], status_code=201)],
        )
    else:
        exchange = replace(
            exchange, request=HttpRequest("GET", "https://tampered.test/")
        )

    calls = 0

    def forbidden_network(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("Network executor must not be used")

    monkeypatch.setattr(RequestExecutor, "execute", forbidden_network)
    report = run_mutation_campaign(collection, baseline, [exchange])
    assert report.campaign_reason == reason
    assert report.oracle_kill_score is None
    assert report.killed == report.survived == report.candidates_generated == 0
    assert calls == 0


@pytest.mark.parametrize(
    ("baseline_name", "supplied_name", "expected_reason"),
    [
        (None, "staging", "baseline_environment_mismatch"),
        ("staging", None, "baseline_environment_mismatch"),
        ("staging", "production", "baseline_environment_mismatch"),
    ],
)
def test_baseline_environment_binding_rejects_mismatches(
    baseline_name, supplied_name, expected_reason
):
    collection, baseline, exchange = _fixture()
    baseline = replace(baseline, environment_name=baseline_name)
    environment = Environment(supplied_name) if supplied_name is not None else None
    report = run_mutation_campaign(
        collection, baseline, [exchange], environment=environment
    )
    assert report.campaign_reason == expected_reason
    assert report.oracle_kill_score is None
    assert report.candidates_generated == 0


def test_matching_environment_is_accepted_but_production_policy_still_applies():
    collection, _, _ = _fixture()
    environment = Environment("staging")
    baseline, exchanges = _captured_baseline(
        collection,
        [HttpResponse(200, {"Content-Type": "application/json"}, '{"name":"ok"}')],
        environment=environment,
    )
    assert (
        run_mutation_campaign(
            collection, baseline, exchanges, environment=environment
        ).oracle_kill_score
        is not None
    )

    collection, baseline, exchange = _fixture()
    environment = Environment("production", is_production=True)
    definition = collection.tests[0]
    definition.request.method = "POST"
    baseline = replace(
        baseline,
        environment_name="production",
        results=[
            replace(baseline.results[0], method="POST", url=definition.request.url)
        ],
    )
    exchange = replace(exchange, request=HttpRequest("POST", definition.request.url))
    report = run_mutation_campaign(
        collection, baseline, [exchange], environment=environment
    )
    assert report.campaign_reason == "baseline_replay_ReplayMismatchError"
    assert report.oracle_kill_score is None


def test_credential_headers_are_not_mutated_or_exposed_in_candidate_repr():
    _, _, exchange = _fixture()
    exchange.response.headers["X-Api-Key"] = "dummy-secret-value"
    exchange.response.headers["X-Trace"] = "trace-value"
    candidates, _ = generate_candidates([exchange], max_candidates=50)
    header_mutants = [item for item in candidates if item.category == "header"]
    assert all("api-key" not in item.location for item in header_mutants)
    assert any("x-trace" in item.location for item in header_mutants)
    assert all("dummy-secret-value" not in repr(item) for item in candidates)


def test_end_to_end_campaign_scores_genuine_kills_and_survivors():
    collection, baseline, exchange = _fixture()
    report = run_mutation_campaign(
        collection,
        baseline,
        [exchange],
        max_candidates=30,
        safety_policy=ExecutionSafetyPolicy.read_only(),
    )
    assert report.killed > 0
    assert report.survived > 0
    assert (report.candidates_generated, report.killed, report.survived) == (13, 8, 5)
    expected = round(100 * report.killed / (report.killed + report.survived), 2)
    assert report.oracle_kill_score == expected == 61.54
    assert report.to_dict()["oracle_kill_score"] == expected
    assert all(
        item.outcome in {MutantOutcome.KILLED, MutantOutcome.SURVIVED}
        for item in report.mutants
    )


def test_baseline_with_no_assertions_is_not_scored():
    collection, baseline, exchange = _fixture(rules=[])
    collection.tests[0].assertions = []
    report = run_mutation_campaign(collection, baseline, [exchange])
    assert report.oracle_kill_score is None
    assert report.excluded == {}
    assert report.campaign_reason == "baseline_assertions_missing"


def test_baseline_extraction_failure_is_rejected():
    collection, baseline, exchange = _fixture()
    baseline = RunResult(
        baseline.run_id,
        baseline.environment_name,
        baseline.started_at,
        baseline.finished_at,
        baseline.duration_ms,
        1,
        0,
        1,
        0,
        0,
        [
            _case(
                status=CaseStatus.FAILED,
                assertion_passed=False,
                errors=["missing value"],
            )
        ],
    )
    report = run_mutation_campaign(collection, baseline, [exchange])
    assert report.oracle_kill_score is None
    assert report.excluded == {}
    assert report.campaign_reason == "baseline_diagnostic_failure"


@pytest.mark.parametrize(
    ("case_status", "assertion_passed", "timed_out", "missing_capture", "reason"),
    [
        (CaseStatus.FAILED, False, False, False, "baseline_case_not_verified_pass"),
        (CaseStatus.PASSED, True, True, False, "baseline_timed_out"),
        (CaseStatus.PASSED, True, False, True, "replay_evidence_incomplete"),
    ],
)
def test_baseline_rejections_are_structured(
    case_status, assertion_passed, timed_out, missing_capture, reason
):
    collection, baseline, exchange = _fixture()
    changed = _case(status=case_status, assertion_passed=assertion_passed)
    baseline = RunResult(
        baseline.run_id,
        baseline.environment_name,
        baseline.started_at,
        baseline.finished_at,
        baseline.duration_ms,
        1,
        int(case_status == CaseStatus.PASSED),
        int(case_status == CaseStatus.FAILED),
        0,
        0,
        [changed],
        timed_out=timed_out,
    )
    report = run_mutation_campaign(
        collection, baseline, [] if missing_capture else [exchange]
    )
    assert report.oracle_kill_score is None
    assert report.excluded == {}
    assert report.campaign_reason == reason


def test_invalid_baseline_assertion_definition_is_rejected():
    collection, baseline, exchange = _fixture()
    collection.tests[0].assertions = [{"type": "unknown", "x": 1}]
    report = run_mutation_campaign(collection, baseline, [exchange])
    assert report.oracle_kill_score is None
    assert report.excluded == {}
    assert report.campaign_reason == "baseline_assertions_invalid"


def test_missing_prerequisite_is_rejected():
    collection, baseline, exchange = _fixture()
    collection.tests.append(
        TestDefinition(
            "prerequisite",
            "items",
            TestRequestDefinition(method="GET", url="https://example.test/auth"),
            assertions=[{"type": "status", "equals": 200}],
        )
    )
    report = run_mutation_campaign(collection, baseline, [exchange])
    assert report.oracle_kill_score is None
    assert report.excluded == {}
    assert report.campaign_reason == "baseline_prerequisite_missing"


def test_cancellation_does_not_claim_campaign_completion():
    collection, baseline, exchange = _fixture()
    report = run_mutation_campaign(
        collection, baseline, [exchange], should_abort=lambda: True
    )
    assert report.complete is False
    assert report.oracle_kill_score is None
    assert report.excluded == {}
    assert report.campaign_reason == "campaign_canceled"


def test_timing_only_target_is_not_counted_as_survived():
    collection, baseline, exchange = _fixture(
        rules=[{"type": "max_time_ms", "value": 100}]
    )
    report = run_mutation_campaign(collection, baseline, [exchange])
    assert report.oracle_kill_score is None
    assert report.campaign_reason == "timing_only_baseline"


def test_mixed_timing_and_functional_assertions_only_score_functional_detection():
    collection, baseline, exchange = _fixture(
        rules=[
            {"type": "max_time_ms", "value": 100},
            {"type": "status", "equals": 200},
        ]
    )
    report = run_mutation_campaign(collection, baseline, [exchange], max_candidates=20)
    assert report.oracle_kill_score is not None
    assert all(
        item.reason_code != "target_assertions_passed"
        or item.outcome == MutantOutcome.SURVIVED
        for item in report.mutants
    )


def test_replay_mismatch_fails_closed_without_network_fallback():
    _, _, exchange = _fixture()
    replay = OfflineReplayExecutor([exchange])
    with pytest.raises(ReplayMismatchError):
        replay.execute(HttpRequest(method="GET", url="https://other.test/"))


def test_request_matching_preserves_query_order_types_and_correlation_policy():
    response = HttpResponse(200)
    request = HttpRequest("GET", "https://example.test/", params={"a": True, "b": 1})
    capture = ReplayExchange("n", "m", None, 0, request, response)
    replay = OfflineReplayExecutor([capture])
    with pytest.raises(ReplayMismatchError):
        replay.execute(
            HttpRequest("GET", "https://example.test/", params={"a": 1, "b": True})
        )

    with_corr = HttpRequest(
        "GET", "https://example.test/", headers={"X-Correlation-ID": "caller-value"}
    )
    strict_capture = ReplayExchange("n", "m", None, 0, with_corr, response)
    with pytest.raises(ReplayMismatchError):
        OfflineReplayExecutor([strict_capture]).execute(
            HttpRequest(
                "GET",
                "https://example.test/",
                headers={"X-Correlation-ID": "different"},
            )
        )
    generated_capture = replace(strict_capture, generated_correlation_id=True)
    assert (
        OfflineReplayExecutor([generated_capture])
        .execute(
            HttpRequest(
                "GET",
                "https://example.test/",
                headers={"X-Correlation-ID": "generated"},
            )
        )
        .status_code
        == 200
    )


def test_campaign_uses_only_replay_executor(monkeypatch):
    collection, baseline, exchange = _fixture()
    calls = {"executor": 0, "transport": 0, "dns": 0}

    def forbidden(*_args, **_kwargs):
        calls["executor"] += 1

    def forbidden_transport(*_args, **_kwargs):
        calls["transport"] += 1

    def forbidden_dns(*_args, **_kwargs):
        calls["dns"] += 1

    def forbidden_retrieval(*_args, **_kwargs):
        calls["retrieval"] = calls.get("retrieval", 0) + 1

    monkeypatch.setattr(RequestExecutor, "execute", forbidden)
    monkeypatch.setattr(httpx.Client, "request", forbidden_transport)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden_dns)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden_retrieval)
    report = run_mutation_campaign(collection, baseline, [exchange], max_candidates=5)
    assert report.candidates_generated == 5
    assert report.killed > 0 and report.survived > 0
    assert report.killed + report.survived == 5
    assert calls == {"executor": 0, "transport": 0, "dns": 0}
    assert calls.get("retrieval", 0) == 0


def test_campaign_evaluation_errors_are_excluded_even_when_assertions_fail(monkeypatch):
    collection, baseline, exchange = _fixture()
    original = AssertionEngine.evaluate
    calls = 0

    def evaluate(self, response, rules):
        nonlocal calls
        calls += 1
        actual = original(self, response, rules)
        if calls == 1:
            return actual
        failures = [
            AssertionResult(
                "injected",
                False,
                "valid",
                None,
                "evaluator failed",
                evaluation_error=True,
            )
            for _ in rules
        ]
        return AssertionSummary(
            len(failures), 0, len(failures), False, True, failures, "evaluation failed"
        )

    monkeypatch.setattr(AssertionEngine, "evaluate", evaluate)
    report = run_mutation_campaign(collection, baseline, [exchange], max_candidates=5)
    assert report.oracle_kill_score is None
    assert report.killed == report.survived == 0
    assert report.excluded == {"target_diagnostic_failure": 5}


def test_environment_authentication_and_chaining_replay_through_run_service():
    producer = TestDefinition(
        "issue token",
        "auth",
        TestRequestDefinition("GET", "{{base}}/token"),
        assertions=[{"type": "status", "equals": 200}],
        extract={"token": "$.token"},
    )
    consumer = TestDefinition(
        "read item",
        "items",
        TestRequestDefinition("GET", "{{base}}/item", auth=BearerAuth("{{token}}")),
        assertions=[{"type": "status", "equals": 200}],
    )
    collection = TestCollection("chain", "suite", tests=[producer, consumer])
    environment = Environment(
        name="production",
        variables={"base": "https://example.test"},
        is_production=True,
    )
    responses = [
        HttpResponse(
            200, {"Content-Type": "application/json"}, '{"token":"dummy-token"}'
        ),
        HttpResponse(200, {"Content-Type": "application/json"}, '{"ok":true}'),
    ]
    baseline, exchanges = _captured_baseline(
        collection, responses, environment=environment
    )
    report = run_mutation_campaign(
        collection,
        baseline,
        exchanges,
        environment=environment,
        safety_policy=ExecutionSafetyPolicy.read_only(),
        max_candidates=100,
    )
    assert report.killed > 0
    assert report.survived > 0
    assert environment.variables == {"base": "https://example.test"}
    assert exchanges[1].request.auth.get_token() == "dummy-token"


def test_parameterized_rows_keep_identity_and_use_fresh_context():
    definition = TestDefinition(
        "read item",
        "items",
        TestRequestDefinition("GET", "https://example.test/items/{{id}}"),
        assertions=[{"type": "status", "equals": 200}],
    )
    collection = TestCollection("rows", "items", tests=[definition])
    rows = [{"id": "one"}, {"id": "two"}]
    responses = [HttpResponse(200, {"X-Row": "ok"}, "plain") for _ in rows]
    baseline, exchanges = _captured_baseline(collection, responses, data_rows=rows)
    report = run_mutation_campaign(
        collection, baseline, exchanges, data_rows=rows, max_candidates=20
    )
    assert report.killed > 0 and report.survived > 0
    target_ids = set(report.to_dict()["targets"])
    assert len(target_ids) == 2
    assert rows == [{"id": "one"}, {"id": "two"}]


def test_producer_kill_replays_prefix_without_unrelated_downstream_case():
    producer = TestDefinition(
        "issue token",
        "auth",
        TestRequestDefinition("GET", "https://example.test/token"),
        assertions=[{"type": "status", "equals": 200}],
        extract={"token": "$.token"},
    )
    consumer = TestDefinition(
        "use token",
        "items",
        TestRequestDefinition(
            "GET", "https://example.test/items", auth=BearerAuth("{{token}}")
        ),
        assertions=[{"type": "status", "equals": 200}],
    )
    collection = TestCollection("chain", "suite", tests=[producer, consumer])
    responses = [
        HttpResponse(200, {"Content-Type": "application/json"}, '{"token":"value"}'),
        HttpResponse(200, {}, "ok"),
    ]
    baseline, exchanges = _captured_baseline(collection, responses)
    report = run_mutation_campaign(collection, baseline, exchanges, max_candidates=100)
    expected_target = hashlib.sha256(
        json.dumps(
            ["issue token", "auth", None, 0], separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()[:16]
    assert report.to_dict()["targets"][expected_target]["killed"] > 0


def test_failed_target_extraction_is_not_a_kill():
    definition = TestDefinition(
        "read item",
        "items",
        TestRequestDefinition("GET", "https://example.test/items"),
        assertions=[{"type": "status", "equals": 200}],
        extract={"required": "$.required"},
    )
    collection = TestCollection("extract", "items", tests=[definition])
    baseline, exchanges = _captured_baseline(
        collection,
        [HttpResponse(200, {"Content-Type": "application/json"}, '{"required":"ok"}')],
    )
    report = run_mutation_campaign(collection, baseline, exchanges, max_candidates=100)
    assert any(item.outcome == MutantOutcome.INCONCLUSIVE for item in report.mutants)
    assert all(
        item.reason_code != "target_assertion_failed"
        or item.outcome == MutantOutcome.KILLED
        for item in report.mutants
    )


def test_changed_assertion_and_changed_request_fail_requalification():
    collection, baseline, exchange = _fixture()
    collection.tests[0].assertions[1]["equals"] = "different"
    changed_assertions = run_mutation_campaign(collection, baseline, [exchange])
    assert changed_assertions.campaign_reason == "baseline_requalification_failed"

    collection, baseline, exchange = _fixture()
    collection.tests[0].request.url = "https://example.test/changed"
    changed_request = run_mutation_campaign(collection, baseline, [exchange])
    assert changed_request.campaign_reason == "baseline_replay_ReplayMismatchError"


def test_evaluation_error_and_extraction_failure_never_score_as_kills():
    collection, _, exchange = _fixture()
    failed_eval = replace(
        _case(
            rules=collection.tests[0].assertions,
            status=CaseStatus.FAILED,
            assertion_passed=False,
        ),
        assertion_results=[{"passed": False, "evaluation_error": True}],
    )
    run = RunResult(
        "mutant",
        None,
        datetime.now(UTC),
        datetime.now(UTC),
        1,
        1,
        0,
        1,
        0,
        0,
        [failed_eval],
    )
    outcome, _ = classify_mutant_outcome(
        run,
        exchange,
        mutation_applied=True,
        replay_consumed=True,
        expected_assertion_count=1,
    )
    assert outcome == MutantOutcome.INCONCLUSIVE

    extracted = replace(
        failed_eval,
        assertion_results=[{"passed": False, "evaluation_error": False}],
        extraction_errors=["missing"],
    )
    run = replace(run, results=[extracted])
    outcome, _ = classify_mutant_outcome(
        run,
        exchange,
        mutation_applied=True,
        replay_consumed=True,
        expected_assertion_count=1,
    )
    assert outcome == MutantOutcome.INCONCLUSIVE


def test_capture_evidence_requires_dispatch_and_rejects_ordinals_and_counts():
    collection, baseline, exchange = _fixture()
    undispatched = replace(
        baseline, results=[replace(baseline.results[0], dispatch_attempted=False)]
    )
    assert (
        run_mutation_campaign(collection, undispatched, [exchange]).campaign_reason
        == "baseline_case_not_verified_pass"
    )

    bad_counts = replace(baseline, passed_tests=0)
    assert (
        run_mutation_campaign(collection, bad_counts, [exchange]).campaign_reason
        == "baseline_counts_inconsistent"
    )

    invalid_ordinal = replace(exchange, ordinal=1)
    assert (
        run_mutation_campaign(collection, baseline, [invalid_ordinal]).campaign_reason
        == "capture_ordinals_invalid"
    )


def test_json_paths_keep_root_empty_and_escaped_keys_unambiguous():
    value = {"": {"a/b": {"~key": [1, {"": True}]}}}
    changes = list(_iter_json_mutations(value))
    locations = [
        location
        for _, tokens, _ in changes
        for location in ["/" + "/".join(str(t) for t in tokens)]
    ]
    assert "/" in locations
    assert any(tokens == ("", "a/b") for _, tokens, _ in changes)
    assert any(tokens == ("", "a/b", "~key", 1, "") for _, tokens, _ in changes)
    root_changes = list(_iter_json_mutations(7))
    assert any(tokens == () for _, tokens, _ in root_changes)


def test_numeric_equivalence_nonfinite_and_oversized_response_handling():
    large = HttpResponse(200, {"Content-Type": "application/json"}, "1e30")
    batch = generate_candidates(
        [
            ReplayExchange(
                "n", "m", None, 0, HttpRequest("GET", "https://e.test"), large
            )
        ],
        50,
    )
    assert all(candidate.body != "1e+30" for candidate in batch.candidates)

    nonfinite = HttpResponse(200, {"Content-Type": "application/json"}, "1e9999")
    batch = generate_candidates(
        [
            ReplayExchange(
                "n", "m", None, 0, HttpRequest("GET", "https://e.test"), nonfinite
            )
        ],
        50,
    )
    assert batch.exclusions == {"invalid_json_capture": 1}

    oversized = HttpResponse(
        200, {"Content-Type": "text/plain", "X-Test": "v"}, "x" * 65537
    )
    batch = generate_candidates(
        [
            ReplayExchange(
                "n", "m", None, 0, HttpRequest("GET", "https://e.test"), oversized
            )
        ],
        50,
    )
    assert not batch.candidates and batch.exclusions == {"oversized_response": 1}


def test_status_204_and_header_mutations_keep_http_representation_coherent():
    response = HttpResponse(
        200,
        {
            "Content-Type": "application/json",
            "Content-Length": "7",
            "Connection": "keep-alive",
            "X-App": "stable",
        },
        '{"x":1}',
    )
    exchange = ReplayExchange(
        "n", "m", None, 0, HttpRequest("GET", "https://e.test"), response
    )
    batch = generate_candidates([exchange], 100)
    no_content = next(
        candidate for candidate in batch.candidates if candidate.status_code == 204
    )
    assert no_content.body == ""
    assert not any(
        key.lower() in {"content-length", "connection"} for key, _ in no_content.headers
    )
    assert all(
        candidate.location != "header/connection" for candidate in batch.candidates
    )
    assert all(
        candidate.location != "header/content-length" for candidate in batch.candidates
    )
    assert response.body == '{"x":1}' and response.headers["Content-Length"] == "7"


def test_plain_text_status_and_header_mutations_do_not_mark_incomplete():
    response = HttpResponse(200, {"X-App": "stable"}, "plain")
    batch = generate_candidates(
        [
            ReplayExchange(
                "n", "m", None, 0, HttpRequest("GET", "https://e.test"), response
            )
        ],
        100,
    )
    assert any(candidate.category == "status" for candidate in batch.candidates)
    assert any(candidate.category == "header" for candidate in batch.candidates)
    assert not batch.truncated and not batch.exclusions


@pytest.mark.parametrize("invalid", [True, -1, 101])
def test_campaign_limit_rejects_invalid_values(invalid):
    _, _, exchange = _fixture()
    with pytest.raises(ValueError):
        generate_candidates([exchange], invalid)


def test_processed_callback_failure_propagates_without_evaluating_next_candidate():
    collection, baseline, exchange = _fixture()
    calls = []

    def fail_callback():
        calls.append("callback")
        raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        run_mutation_campaign(
            collection,
            baseline,
            [exchange],
            max_candidates=10,
            on_candidate_processed=fail_callback,
        )
    assert calls == ["callback"]


def test_json_generation_stops_at_limit_before_sibling_copies(monkeypatch):
    import apiscope.trust.mutation_proxy as mutation_proxy

    response = HttpResponse(
        200,
        {"Content-Type": "application/json"},
        json.dumps({f"field-{i}": i for i in range(80)}),
    )
    exchange = ReplayExchange(
        "n", "m", None, 0, HttpRequest("GET", "https://e.test"), response
    )
    calls = 0
    original_edit = mutation_proxy._edit

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_edit(*args, **kwargs)

    monkeypatch.setattr(mutation_proxy, "_edit", counted)
    batch = generate_candidates([exchange], 3)
    assert len(batch.candidates) == 3
    assert batch.truncated is True
    assert calls == 0


def test_campaign_timeout_during_candidate_discovery_uses_controlled_clock(monkeypatch):
    collection, baseline, exchange = _fixture()
    clock = {"now": 0.0}
    monkeypatch.setattr(mutation_proxy, "_monotonic", lambda: clock["now"])
    original_generate = mutation_proxy.generate_candidates

    def expire_during_generation(*args, **kwargs):
        clock["now"] = 5.0
        return original_generate(*args, **kwargs)

    monkeypatch.setattr(mutation_proxy, "generate_candidates", expire_during_generation)
    for _ in range(20):
        clock["now"] = 0.0
        deadline = run_mutation_campaign(
            collection, baseline, [exchange], timeout_seconds=5.0
        )
        assert clock["now"] >= 5.0
        assert deadline.complete is False
        assert deadline.campaign_reason == "campaign_timed_out"


def test_campaign_cancellation_during_candidate_discovery_is_sticky(monkeypatch):
    collection, baseline, exchange = _fixture()
    cancel = {"now": False, "calls": 0}
    original_generate = mutation_proxy.generate_candidates

    def cancel_during_generation(*args, **kwargs):
        cancel["now"] = True
        return original_generate(*args, **kwargs)

    monkeypatch.setattr(mutation_proxy, "generate_candidates", cancel_during_generation)

    def should_abort():
        cancel["calls"] += 1
        should_cancel = cancel["now"]
        cancel["now"] = False
        return should_cancel

    canceled = run_mutation_campaign(
        collection, baseline, [exchange], should_abort=should_abort
    )
    assert canceled.complete is False
    assert canceled.campaign_reason == "campaign_canceled"
    assert cancel["calls"] >= 1


def test_different_baseline_run_ids_change_provenance_and_report_hides_payloads():
    collection, baseline, exchange = _fixture(body='{"name":"dummy-secret"}')
    collection.tests[0].assertions = [{"type": "status", "equals": 200}]
    baseline = replace(
        baseline,
        results=[
            replace(
                baseline.results[0],
                assertion_results=[{"passed": True, "evaluation_error": False}],
            )
        ],
    )
    first = run_mutation_campaign(collection, baseline, [exchange])
    second = run_mutation_campaign(
        collection, replace(baseline, run_id="other-run"), [exchange]
    )
    assert first.baseline_fingerprint != second.baseline_fingerprint
    assert "dummy-secret" not in json.dumps(first.to_dict())


def test_boolean_mutations_preserve_boolean_number_distinction():
    _, _, exchange = _fixture('{"enabled":true}', [{"type": "status", "equals": 200}])
    candidates, _ = generate_candidates([exchange], max_candidates=50)
    enabled = [candidate for candidate in candidates if "enabled" in candidate.location]
    assert any('"enabled":false' in candidate.body for candidate in enabled)
    assert any('"enabled":3' in candidate.body for candidate in enabled)


def test_json_depth_and_work_limits_are_explicitly_reported():
    deep = 0
    for _ in range(18):
        deep = [deep]
    response = HttpResponse(
        200,
        {"Content-Type": "application/json"},
        json.dumps(deep),
    )
    exchange = ReplayExchange(
        "n", "m", None, 0, HttpRequest("GET", "https://e.test"), response
    )
    batch = generate_candidates([exchange], 100)
    assert batch.exclusions == {"json_depth_exceeded": 1}

    limited = list(_iter_json_mutations(["x"] * 250))
    assert any(operator == "__work_limit__" for operator, _, _ in limited)
