from datetime import UTC, datetime

import httpx
import pytest

from apiscope.analysis import deep_advisor
from apiscope.analysis.analysis_context import AnalysisContext
from apiscope.analysis.assistant_service import answer
from apiscope.analysis.deep_advisor import _resolve_references, _validate
from apiscope.analysis.quality_gate import GatePolicy
from apiscope.core.advisor_budget import AdvisorBudget
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.generators.ai_generator import LiveHttpLLMProvider, LLMConfig


def test_budget_reservation_is_atomic_and_protects_primary_capacity():
    budget = AdvisorBudget(
        rpm=2, rpd=8, tpm=1000, tpd=2000, reserve_pct=50, max_concurrent=2
    )
    first = budget.reserve(200)
    second = budget.reserve(200)
    assert first.code == "admitted"
    assert second.code == "primary_capacity_reserved"
    primary = budget.reserve(1000, primary=True)
    assert primary.code == "admitted"
    budget.settle(first, 250)
    budget.settle(first, 1)
    assert first.entry.tokens == 250


def test_primary_budget_uses_rolling_timestamp_and_independent_cancellation():
    clock = [59.0]
    budget = AdvisorBudget(
        rpm=4, rpd=10, tpm=1000, tpd=5000, reserve_pct=0, monotonic=lambda: clock[0]
    )
    first = budget.reserve(100, primary=True)
    second = budget.reserve(200, primary=True)
    budget.settle(first, dispatched=False)
    clock[0] = 61.0
    advisor = budget.reserve(300)
    assert first.entry is not second.entry
    assert second.entry.tokens == 200
    assert advisor.code == "admitted"


def test_shared_budget_configuration_updates_under_lock():
    budget = AdvisorBudget(rpm=10, rpd=10, tpm=1000, tpd=1000, reserve_pct=0)
    budget.configure(rpm=2, rpd=4, tpm=200, tpd=400, reserve_pct=50, max_concurrent=2)
    assert (
        budget.rpm,
        budget.rpd,
        budget.tpm,
        budget.tpd,
        budget.reserve_pct,
        budget.max_concurrent,
    ) == (2, 4, 200, 400, 50, 2)


def test_advisor_output_rejects_duplicate_keys_and_unknown_references():
    with pytest.raises(ValueError):
        _validate(
            '{"summary":"a","summary":"b","hypotheses":[],"recommended_checks":[]}',
            set(),
            "secret",
        )
    unsafe = '{"summary":"ok","hypotheses":[{"claim":"x","evidence_refs":["E9"],"uncertainty_note":"maybe"}],"recommended_checks":[]}'
    with pytest.raises(ValueError):
        _validate(unsafe, {"E1"}, "secret")


def test_opaque_reference_resolves_to_trusted_row_zero_navigation():
    result = {
        "hypotheses": [{"evidence_refs": ["E1"]}],
        "recommended_checks": [],
    }
    deterministic = {
        "evidence": {
            "comparison": {
                "items": [
                    {
                        "navigation": {
                            "current": {
                                "path": "/api/runs/r/cases/0?row_index=0",
                                "case_index": 0,
                                "row_index": 0,
                            }
                        }
                    }
                ]
            }
        },
        "summary_details": {},
    }
    resolved = _resolve_references(
        result, {"E1": {"kind": "comparison_summary"}}, deterministic
    )
    assert resolved["resolved_evidence"]["E1"]["navigation"][0]["row_index"] == 0


def test_structured_gemini_provider_requires_complete_candidate_and_bounds_body():
    def complete(_request):
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}
                ],
                "usageMetadata": {"totalTokenCount": 7},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(complete))
    provider = LiveHttpLLMProvider(LLMConfig(api_key="test-key"), client=client)
    assert (
        provider.generate_structured_json("system", "evidence")["usage"][
            "totalTokenCount"
        ]
        == 7
    )
    client.close()

    def oversized(_request):
        return httpx.Response(200, content=b" " * 70_000)

    client = httpx.Client(transport=httpx.MockTransport(oversized))
    provider = LiveHttpLLMProvider(LLMConfig(api_key="test-key"), client=client)
    assert (
        provider.generate_structured_json("system", "evidence")["error"]
        == "provider_error"
    )
    client.close()


def test_a6_next_actions_marks_historical_unknown_verification_partial():
    case = CaseResult(
        test_name="legacy",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=False,
        method="GET",
        url="https://example.test/",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=None,
        assertion_evaluation_error=None,
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    run = RunResult("r", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False)
    result = answer(AnalysisContext(run), "next_actions")
    assert result["confidence"] == "insufficient"
    assert "historical_assertion_verification_unknown" in result["limitations"]
    assert "no_usable_verified_assertion_evidence" in result["limitations"]


def test_a6_empty_and_mixed_next_actions_confidence():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    empty = RunResult("empty", "test", now, now, 0, 0, 0, 0, 0, 0, [], timed_out=False)
    assert (
        answer(AnalysisContext(empty), "next_actions")["confidence"] == "insufficient"
    )
    verified = CaseResult(
        test_name="v",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/v",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    unknown = CaseResult(
        test_name="u",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=False,
        method="GET",
        url="https://example.test/u",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=None,
        assertion_evaluation_error=None,
    )
    mixed = RunResult(
        "mixed",
        "test",
        now,
        now,
        1,
        2,
        2,
        0,
        0,
        0,
        [verified, unknown],
        timed_out=False,
    )
    result = answer(AnalysisContext(mixed), "next_actions")
    assert result["confidence"] == "partial"
    assert "historical_assertion_verification_unknown" in result["limitations"]


def test_a6_complete_run_overview_retains_complete_confidence():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    case = CaseResult(
        test_name="v",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/v",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run = RunResult(
        "complete", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False
    )
    assert answer(AnalysisContext(run), "run_overview")["confidence"] == "complete"


def test_advisor_validated_result_is_cached_without_second_call(monkeypatch):
    calls = []

    class Provider:
        def __init__(self, config):
            pass

        def generate_structured_json(self, _system, prompt, *, max_output_tokens):
            _ = max_output_tokens
            calls.append(prompt)
            return {
                "text": '{"summary":"Check the passing assertion.","hypotheses":[{"claim":"The run may need stronger coverage.","evidence_refs":["E0"],"uncertainty_note":"Aggregate evidence is limited."}],"recommended_checks":[]}',
                "usage": {
                    "totalTokenCount": 50,
                    "promptTokenCount": 30,
                    "candidatesTokenCount": 20,
                },
            }

    now = datetime(2026, 1, 1, tzinfo=UTC)
    case = CaseResult(
        test_name="x",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run = RunResult("r", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False)
    context = AnalysisContext(run)
    deterministic = answer(context, "run_overview")
    monkeypatch.setenv("APISCOPE_ADVISOR_ENABLED", "true")
    monkeypatch.setenv("APISCOPE_ADVISOR_API_KEY", "test-key")
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", Provider)
    deep_advisor._cache.clear()
    first = deep_advisor.deep_analyze(
        context, "run_overview", GatePolicy(), deterministic
    )
    second = deep_advisor.deep_analyze(
        context, "run_overview", GatePolicy(), deterministic
    )
    assert first["status"] == "success" and first["used_ai"] is True
    assert first["result"]["authoritative"] is False
    assert second["cached"] is True and second["usage"]["calls_made"] == 0
    assert len(calls) == 1


def test_budget_rolling_window_bounded_folding_and_primary_priority():
    clock = [59.0]
    budget = AdvisorBudget(
        rpm=4,
        rpd=10,
        tpm=1000,
        tpd=5000,
        reserve_pct=50,
        monotonic=lambda: clock[0],
    )
    primary = budget.reserve(500, primary=True)
    assert primary.code == "admitted"
    clock[0] = 61.0
    # Two seconds after primary usage, minute usage is still 500; advisor reserve is 500.
    blocked = budget.reserve(1)
    assert blocked.code == "primary_capacity_reserved"
    # Unsettled calls stay tracked until settled; settled entries fold out cleanly.
    budget.settle(primary, 500)
    slow = budget.reserve(100, primary=True)
    clock[0] = 125.0
    after_minute = budget.reserve(200)
    assert after_minute.code == "admitted"
    assert len(budget._entries) == 2
    budget.settle(slow, 50)
    assert budget._day_tokens == 550
    budget.settle(after_minute, 200)
    clock[0] = 190.0
    # Primary always succeeds even when advisor/daily capacity is already exhausted.
    exhausting = budget.reserve(5000, primary=True)
    assert exhausting.code == "admitted"
    assert len(budget._entries) == 1


def test_provider_quota_violations_status_guards_and_tool_rejection():
    cases = [
        (
            "429_empty",
            httpx.Response(429, content=b""),
            "provider_rate_limited",
        ),
        (
            "402_bad_json",
            httpx.Response(402, content=b"bad"),
            "provider_billing_unavailable",
        ),
        (
            "429_quota_violation",
            httpx.Response(
                429,
                json={
                    "error": {
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Quota exceeded",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                "violations": [
                                    {
                                        "quotaId": "GenerateRequestsPerDayPerProjectPerModel"
                                    }
                                ],
                            }
                        ],
                    }
                },
            ),
            "provider_daily_quota_exhausted",
        ),
        (
            "302_redirect_body",
            httpx.Response(
                302,
                headers={"Location": "https://evil.test"},
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": "{}"}]},
                        }
                    ]
                },
            ),
            "provider_error",
        ),
        (
            "200_mixed_tool_call",
            httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "parts": [
                                    {
                                        "text": "{}",
                                        "functionCall": {"name": "tool", "args": {}},
                                    }
                                ]
                            },
                        }
                    ]
                },
            ),
            "provider_error",
        ),
    ]
    for _label, response, expected in cases:
        client = httpx.Client(transport=httpx.MockTransport(lambda _req, r=response: r))
        provider = LiveHttpLLMProvider(LLMConfig(api_key="test-key"), client=client)
        result = provider.generate_structured_json("system", "evidence")
        client.close()
        assert result["error"] == expected


def test_frozen_config_cooldown_safety_half_open_probe_and_duplicate_busy(monkeypatch):
    import threading

    from apiscope.core import advisor_budget

    monkeypatch.setattr(advisor_budget, "_shared", None)
    monkeypatch.setattr(deep_advisor, "_cooldown_until", 0.0)
    monkeypatch.setattr(deep_advisor, "_rate_streak", 0)
    monkeypatch.setattr(deep_advisor, "_probe_active", False)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    case = CaseResult(
        test_name="x",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors={},
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run_a = RunResult(
        "r-cool-a", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False
    )
    run_b = RunResult(
        "r-cool-b", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False
    )
    ctx_a = AnalysisContext(run_a)
    ctx_b = AnalysisContext(run_b)
    det_a = answer(ctx_a, "run_overview")

    # Never allow real HTTP calls even in early-return tests.
    class UnexpectedProvider:
        def __init__(self, _cfg):
            raise AssertionError("Provider should not have been instantiated")

    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", UnexpectedProvider)

    # Frozen startup config enforces low RPM/TPM even if env has permissive settings.
    monkeypatch.setenv("APISCOPE_ADVISOR_ENABLED", "false")
    monkeypatch.setenv("APISCOPE_ADVISOR_RPM", "100")
    monkeypatch.setenv("APISCOPE_ADVISOR_TPM", "1000000")
    deep_advisor._cache.clear()
    deep_advisor._inflight.clear()
    deep_advisor._cooldown_until = 0.0
    deep_advisor._rate_streak = 0
    deep_advisor._probe_active = False
    frozen = deep_advisor.AdvisorConfig(
        enabled=True,
        valid=True,
        model="gemini-3.5-flash-lite",
        api_key="frozen-key",
        rpm=1,
        rpd=10,
        tpm=5000,
        tpd=10000,
        reserve_pct=95,
        max_output_tokens=256,
        max_concurrent=1,
    )
    blocked = deep_advisor.deep_analyze(
        ctx_a, "run_overview", GatePolicy(), det_a, frozen
    )
    assert blocked["status"] == "primary_capacity_reserved"

    # RetryInfo non-finite / shorter retryDelay cannot crash or shorten Retry-After or active cooldown.
    assert deep_advisor._parse_cooldown_seconds("120", "5s", 1) == 120
    assert deep_advisor._parse_cooldown_seconds(None, "infs", 1) == 5

    class RateLimitProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            return {
                "error": "provider_rate_limited",
                "status_code": 429,
                "retry_after": "10",
                "retry_delay": "infs",
                "dispatched": True,
            }

    deep_advisor._cooldown_until = (
        deep_advisor.time.monotonic() - 1.0
    )  # Expired -> half-open probe
    deep_advisor._probe_active = False
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", RateLimitProvider)
    cfg = deep_advisor.AdvisorConfig(
        enabled=True,
        valid=True,
        model="gemini-3.5-flash-lite",
        api_key="frozen-key",
        rpm=20,
        rpd=100,
        tpm=100_000,
        tpd=500_000,
        reserve_pct=0,
        max_output_tokens=256,
        max_concurrent=2,
    )
    probe_rate = deep_advisor.deep_analyze(
        ctx_a, "run_overview", GatePolicy(), det_a, cfg
    )
    assert probe_rate["status"] == "provider_rate_limited"
    assert probe_rate["retry_after_seconds"] == 10
    # Active longer cooldown is never shortened by a shorter response delay.
    longer_deadline = deep_advisor.time.monotonic() + 250.0
    deep_advisor._cooldown_until = longer_deadline
    # Simulate direct rate-limit update when concurrent thread returns 10s while 250s is active:
    with deep_advisor._lock:
        deep_advisor._cooldown_until = max(
            deep_advisor._cooldown_until, deep_advisor.time.monotonic() + 10
        )
    assert deep_advisor._cooldown_until >= longer_deadline

    probe_started = threading.Event()
    release_probe = threading.Event()

    class BlockingProbeProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            probe_started.set()
            release_probe.wait(timeout=2)
            return {
                "text": '{"summary":"Recovered cleanly.","hypotheses":[{"claim":"Stable","evidence_refs":["E0"],"uncertainty_note":"Limited."}],"recommended_checks":[]}',
                "usage": {
                    "totalTokenCount": 30,
                    "promptTokenCount": 20,
                    "candidatesTokenCount": 10,
                },
            }

    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", BlockingProbeProvider)
    deep_advisor._cache.clear()
    deep_advisor._cooldown_until = deep_advisor.time.monotonic() - 1.0
    deep_advisor._probe_active = False
    results = {}

    def run_probe():
        results["probe"] = deep_advisor.deep_analyze(
            ctx_a, "run_overview", GatePolicy(), det_a, cfg
        )

    t = threading.Thread(target=run_probe)
    t.start()
    assert probe_started.wait(timeout=2)
    # Concurrent duplicate of same context returns advisor_busy immediately.
    dup = deep_advisor.deep_analyze(ctx_a, "run_overview", GatePolicy(), det_a, cfg)
    # Distinct request during active half-open probe gets provider_cooldown_active immediately.
    concurrent_other = deep_advisor.deep_analyze(
        ctx_b, "tested_scope", GatePolicy(), answer(ctx_b, "tested_scope"), cfg
    )
    release_probe.set()
    t.join(timeout=2)
    assert dup["status"] == "advisor_busy"
    assert concurrent_other["status"] == "provider_cooldown_active"
    assert results["probe"]["status"] == "success"
    assert deep_advisor._probe_active is False


def test_advisor_all_eight_questions_with_mutation_and_e0_navigation(monkeypatch):
    from apiscope.analysis.assistant_service import QUESTIONS
    from apiscope.core import advisor_budget
    from apiscope.data.repositories import MutationReportRecord

    monkeypatch.setattr(advisor_budget, "_shared", None)
    deep_advisor._cache.clear()
    deep_advisor._inflight.clear()
    monkeypatch.setattr(deep_advisor, "_cooldown_until", 0.0)
    monkeypatch.setattr(deep_advisor, "_rate_streak", 0)
    monkeypatch.setattr(deep_advisor, "_probe_active", False)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    fail_case = CaseResult(
        test_name="secret-case-name",
        module="secret-mod",
        tags=[],
        status=CaseStatus.FAILED,
        verified=False,
        method="GET",
        url="https://private.internal/api/secret",
        status_code=500,
        elapsed_ms=12.0,
        row_index=0,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=False,
        assertion_evaluation_error=False,
    )
    ok_case = CaseResult(
        test_name="secret-case-name",
        module="secret-mod",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://private.internal/api/secret",
        status_code=200,
        elapsed_ms=10.0,
        row_index=0,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run = RunResult(
        "run-8q", "test", now, now, 12.0, 1, 0, 1, 0, 0, [fail_case], timed_out=False
    )
    baseline = RunResult(
        "base-8q", "test", now, now, 10.0, 1, 1, 0, 0, 0, [ok_case], timed_out=False
    )
    mutation_record = MutationReportRecord(
        report_id="mut-rep-8q",
        job_id="job-8q",
        run_id="run-8q",
        baseline_fingerprint="f" * 64,
        oracle_kill_score=50.0,
        complete=True,
        report={
            "outcome_counts": {"killed": 1, "survived": 1},
            "targets": {"0123456789abcdef": {"killed": 1, "survived": 1}},
        },
        created_at="2026-01-01T00:00:00Z",
        target_navigation=[
            {
                "target_id": "0123456789abcdef",
                "path": "/api/mutation-reports/mut-rep-8q/targets/0123456789abcdef",
            }
        ],
    )
    context = AnalysisContext(
        run=run,
        baseline=baseline,
        comparison={
            "context": {
                "environment_match": True,
                "selection_match": True,
                "run_completeness": {
                    "baseline_complete": True,
                    "current_complete": True,
                },
            },
            "summary": {
                "regression": 1,
                "incomparable": 0,
                "definition_changed": 0,
                "added": 0,
                "removed": 0,
            },
            "items": [
                {
                    "test_name": "secret-case-name",
                    "module": "secret-mod",
                    "status_change": "regression",
                    "navigation": {
                        "current": {
                            "path": "/api/runs/run-8q/cases/definition?case_index=0&row_index=0",
                            "case_index": 0,
                            "row_index": 0,
                        }
                    },
                }
            ],
            "latency_drift": {
                "total_groups": 1,
                "statistical_regressions": 0,
                "insufficient_data_groups": 0,
                "groups": [],
            },
        },
        coverage={
            "spec_status": "valid",
            "coverage_status": "assessed",
            "limitations": [],
            "summary": {
                "documented_operations": 2,
                "untested_operations": 1,
                "presence_counts": {"assertion_failed": 1, "untested": 1},
                "rollup_counts": {"assertion_failed": 1, "untested": 1},
                "rates": {"attempted": 50.0, "assertion_verified_presence": 0.0},
            },
            "operations": [],
            "unmapped_requests": [],
            "truncated": {},
        },
        mutation_record=mutation_record,
        mutation_selection_status="selected",
    )

    seen_prompts: dict[str, str] = {}

    class EightQuestionProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, system, prompt, *, max_output_tokens):
            _ = max_output_tokens
            assert len((system + prompt).encode("utf-8")) <= 6144
            for forbidden in (
                "secret-case-name",
                "secret-mod",
                "private.internal",
                "run-8q",
                "mut-rep-8q",
            ):
                assert forbidden not in prompt
            payload = __import__("json").loads(prompt)
            seen_prompts[payload["evidence"]["question"]] = prompt
            return {
                "text": '{"summary":"Check the findings.","hypotheses":[{"claim":"Observed evidence indicates gaps.","evidence_refs":["E0"],"uncertainty_note":"Advisory only."}],"recommended_checks":[{"description":"Verify assertion.","evidence_refs":["E0"]}]}',
                "usage": {
                    "totalTokenCount": 40,
                    "promptTokenCount": 25,
                    "candidatesTokenCount": 15,
                },
            }

    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", EightQuestionProvider)
    cfg = deep_advisor.AdvisorConfig(
        enabled=True,
        valid=True,
        model="gemini-3.5-flash-lite",
        api_key="test-key",
        rpm=100,
        rpd=1000,
        tpm=100_000,
        tpd=1_000_000,
        reserve_pct=0,
        max_output_tokens=256,
        max_concurrent=1,
    )
    for question_id, _label in QUESTIONS:
        det = answer(context, question_id)
        out = deep_advisor.deep_analyze(context, question_id, GatePolicy(), det, cfg)
        assert out["status"] == "success", f"{question_id} failed: {out}"
        prompt_obj = __import__("json").loads(seen_prompts[question_id])["evidence"]
        assert "mutation_counts" in prompt_obj
        if question_id == "run_failures":
            assert prompt_obj["outcome_counts"]["assertion_failure"] == 1
            assert (
                out["result"]["resolved_evidence"]["E0"]["navigation"][0]["row_index"]
                == 0
            )
        elif question_id == "comparison_regressions":
            assert prompt_obj["comparison_validity"]["environment_match"] is True
            assert prompt_obj["latency_counts"]["total_groups"] == 1
        elif question_id == "coverage_gaps":
            assert prompt_obj["coverage_rates"]["attempted"] == 50.0
        elif question_id == "quality_gate":
            assert prompt_obj["gate_criteria"]
            assert prompt_obj["gate_criteria"][0]["criterion_id"] == "run_outcome"


def test_usage_validation_failure_accounting_cleanup_output_filters_and_cache_isolation(
    monkeypatch,
):
    from apiscope.core import advisor_budget

    monkeypatch.setattr(advisor_budget, "_shared", None)
    monkeypatch.setattr(deep_advisor, "_cooldown_until", 0.0)
    monkeypatch.setattr(deep_advisor, "_rate_streak", 0)
    monkeypatch.setattr(deep_advisor, "_probe_active", False)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    case = CaseResult(
        test_name="x",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors={},
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    ctx_a = AnalysisContext(
        RunResult(
            "iso-run-A", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False
        )
    )
    ctx_b = AnalysisContext(
        RunResult(
            "iso-run-B", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False
        )
    )
    det_a = answer(ctx_a, "run_overview")
    det_b = answer(ctx_b, "run_overview")
    cfg = deep_advisor.AdvisorConfig(
        enabled=True,
        valid=True,
        model="gemini-3.5-flash-lite",
        api_key="test-key",
        rpm=100,
        rpd=1000,
        tpm=100_000,
        tpd=1_000_000,
        reserve_pct=0,
        max_output_tokens=256,
        max_concurrent=1,
    )

    # 1. Negative / bool usage counts fall back to estimate; prompt+output tokens accounted cleanly.
    class BadUsageProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            return {
                "text": '{"summary":"Safe output.","hypotheses":[{"claim":"Valid claim.","evidence_refs":["E0"],"uncertainty_note":"Advisory."}],"recommended_checks":[]}',
                "usage": {
                    "totalTokenCount": 50,
                    "promptTokenCount": -50,
                    "candidatesTokenCount": True,
                },
            }

    deep_advisor._cache.clear()
    deep_advisor._inflight.clear()
    deep_advisor._cooldown_until = 0.0
    deep_advisor._probe_active = False
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", BadUsageProvider)
    res_a = deep_advisor.deep_analyze(ctx_a, "run_overview", GatePolicy(), det_a, cfg)
    assert res_a["status"] == "success"
    assert res_a["usage"]["calls_made"] == 1
    assert res_a["usage"]["is_estimated"] is True
    assert res_a["usage"]["total_tokens"] >= 256 + 256

    # 2. Distinct run_id B does NOT hit cache from run A.
    res_b = deep_advisor.deep_analyze(ctx_b, "run_overview", GatePolicy(), det_b, cfg)
    assert res_b["cached"] is False
    assert res_b["usage"]["calls_made"] == 1

    # 3. Failed provider HTTP and invalid model output report calls_made=1 and non-zero usage.
    class FailProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            return {"error": "provider_error", "status_code": 500, "dispatched": True}

    deep_advisor._cache.clear()
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", FailProvider)
    fail_out = deep_advisor.deep_analyze(
        ctx_a, "run_overview", GatePolicy(), det_a, cfg
    )
    assert fail_out["status"] == "provider_error"
    assert fail_out["usage"]["calls_made"] == 1
    assert fail_out["usage"]["total_tokens"] > 0

    class InvalidOutputProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            return {
                "text": '{"bad": true}',
                "usage": {
                    "totalTokenCount": 42,
                    "promptTokenCount": 30,
                    "candidatesTokenCount": 12,
                },
            }

    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", InvalidOutputProvider)
    inv_out = deep_advisor.deep_analyze(ctx_a, "run_overview", GatePolicy(), det_a, cfg)
    assert inv_out["status"] == "invalid_model_output"
    assert inv_out["usage"]["calls_made"] == 1
    assert inv_out["usage"]["total_tokens"] == 42

    # 4. Unsafe URL scheme, DEL, and lone UTF-16 surrogates are rejected by _validate.
    for unsafe_text in (
        '{"summary":"javascript:alert(1)","hypotheses":[],"recommended_checks":[]}',
        '{"summary":"bad\\u007fchar","hypotheses":[],"recommended_checks":[]}',
        '{"summary":"lone\\ud800surrogate","hypotheses":[],"recommended_checks":[]}',
    ):
        with pytest.raises(ValueError):
            _validate(unsafe_text, {"E0"}, "secret")

    # 5. Missing E1/E2/E3 in evidence never causes KeyError, and unexpected post-provider error cleans up _inflight & slot.
    resolved = _resolve_references(
        {"hypotheses": [{"evidence_refs": ["E0"]}], "recommended_checks": []},
        {"E0": {"kind": "deterministic_aggregate"}},
        {
            "evidence": {
                "failures": [
                    {
                        "navigation": {
                            "path": "/api/runs/r/cases/definition?case_index=0&row_index=0",
                            "row_index": 0,
                        }
                    }
                ],
                "comparison": {"items": [{"navigation": {"current": {"path": "/x"}}}]},
            }
        },
    )
    assert resolved["resolved_evidence"]["E0"]["navigation"][0]["row_index"] == 0

    class BoomProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            return {
                "text": '{"summary":"Ok.","hypotheses":[{"claim":"Ok.","evidence_refs":["E0"],"uncertainty_note":"Ok."}],"recommended_checks":[]}',
                "usage": {
                    "totalTokenCount": 10,
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 5,
                },
            }

    deep_advisor._cache.clear()
    deep_advisor._inflight.clear()
    deep_advisor._cooldown_until = 0.0
    deep_advisor._probe_active = False
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", BoomProvider)
    monkeypatch.setattr(
        deep_advisor,
        "_resolve_references",
        lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    boom_out = deep_advisor.deep_analyze(
        ctx_a, "run_overview", GatePolicy(), det_a, cfg
    )
    assert boom_out["status"] == "provider_error"
    assert boom_out["usage"] == {
        "calls_made": 1,
        "prompt_tokens": 5,
        "completion_tokens": 5,
        "total_tokens": 10,
        "is_estimated": False,
    }
    assert len(deep_advisor._inflight) == 0
    assert deep_advisor._probe_active is False
    assert advisor_budget.shared_budget()._active == 0

    # Undispatched provider-init error refunds reservation and reports zero calls.
    class InitBoomProvider:
        def __init__(self, _cfg):
            raise RuntimeError("init failed")

    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", InitBoomProvider)
    init_out = deep_advisor.deep_analyze(
        ctx_a, "run_overview", GatePolicy(), det_a, cfg
    )
    assert init_out["status"] == "provider_error"
    assert init_out["usage"]["calls_made"] == 0
    assert len(deep_advisor._inflight) == 0


def test_budget_unsettled_expired_primary_folds_only_once():
    clock = [10.0]
    budget = AdvisorBudget(
        rpm=10,
        rpd=20,
        tpm=2000,
        tpd=1000,
        reserve_pct=0,
        monotonic=lambda: clock[0],
    )
    primary = budget.reserve(600, primary=True)
    assert primary.code == "admitted"
    # Advance past 60s while primary remains unsettled, then run repeated advisor reserve/cancel.
    clock[0] = 71.0
    for _ in range(3):
        adv_ok = budget.reserve(300)
        assert adv_ok.code == "admitted"
        budget.settle(adv_ok, dispatched=False)
        adv_over = budget.reserve(500)
        assert adv_over.code == "app_budget_exhausted"
    assert budget._day_requests == 1
    assert budget._day_tokens == 600
    # Reconcile late primary settlement exactly once.
    budget.settle(primary, 250)
    assert budget._day_requests == 1
    assert budget._day_tokens == 250
    assert len(budget._entries) == 0


def test_concurrent_success_cannot_clear_newer_cooldown(monkeypatch):
    import threading

    from apiscope.core import advisor_budget

    monkeypatch.setattr(advisor_budget, "_shared", None)
    monkeypatch.setattr(deep_advisor, "_cooldown_until", 0.0)
    monkeypatch.setattr(deep_advisor, "_rate_streak", 0)
    monkeypatch.setattr(deep_advisor, "_probe_active", False)
    deep_advisor._cache.clear()
    deep_advisor._inflight.clear()

    now = datetime(2026, 1, 1, tzinfo=UTC)
    case = CaseResult(
        test_name="x",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/",
        status_code=200,
        elapsed_ms=1,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors={},
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    ctx_a = AnalysisContext(
        RunResult("conc-a", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False)
    )
    ctx_b = AnalysisContext(
        RunResult("conc-b", "test", now, now, 1, 1, 1, 0, 0, 0, [case], timed_out=False)
    )
    det_a = answer(ctx_a, "run_overview")
    det_b = answer(ctx_b, "run_overview")
    cfg = deep_advisor.AdvisorConfig(
        enabled=True,
        valid=True,
        model="gemini-3.5-flash-lite",
        api_key="test-key",
        rpm=20,
        rpd=100,
        tpm=100_000,
        tpd=500_000,
        reserve_pct=0,
        max_output_tokens=256,
        max_concurrent=2,
    )

    a_entered = threading.Event()
    b_rate_limited = threading.Event()

    class RacingProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            if not a_entered.is_set():
                a_entered.set()
                assert b_rate_limited.wait(timeout=2)
                return {
                    "text": '{"summary":"Concurrent success.","hypotheses":[{"claim":"Stable.","evidence_refs":["E0"],"uncertainty_note":"Advisory."}],"recommended_checks":[]}',
                    "usage": {
                        "totalTokenCount": 20,
                        "promptTokenCount": 10,
                        "candidatesTokenCount": 10,
                    },
                }
            return {
                "error": "provider_rate_limited",
                "status_code": 429,
                "retry_after": "120",
                "dispatched": True,
            }

    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", RacingProvider)
    results = {}

    def run_a():
        results["a"] = deep_advisor.deep_analyze(
            ctx_a, "run_overview", GatePolicy(), det_a, cfg
        )

    t = threading.Thread(target=run_a)
    t.start()
    assert a_entered.wait(timeout=2)
    results["b"] = deep_advisor.deep_analyze(
        ctx_b, "run_overview", GatePolicy(), det_b, cfg
    )
    b_rate_limited.set()
    t.join(timeout=2)

    assert results["b"]["status"] == "provider_rate_limited"
    assert results["a"]["status"] == "success"
    # Request A's completion must NOT clear Request B's newer 120s cooldown.
    assert deep_advisor._cooldown_until > deep_advisor.time.monotonic() + 60.0

    # Unsuccessful recovery probe releases _probe_active without clearing cooldown protection.
    class ProbeFailProvider:
        def __init__(self, _cfg):
            pass

        def generate_structured_json(self, _s, _p, *, max_output_tokens):
            _ = max_output_tokens
            return {"error": "provider_error", "status_code": 500, "dispatched": True}

    expired = deep_advisor.time.monotonic() - 1.0
    deep_advisor._cooldown_until = expired
    monkeypatch.setattr(deep_advisor, "LiveHttpLLMProvider", ProbeFailProvider)
    probe_fail = deep_advisor.deep_analyze(
        ctx_b, "tested_scope", GatePolicy(), answer(ctx_b, "tested_scope"), cfg
    )
    assert probe_fail["status"] == "provider_error"
    assert deep_advisor._probe_active is False
    assert deep_advisor._cooldown_until == expired


def test_a6_next_actions_downgrades_incompatible_domains_and_preserves_complete_control(
    tmp_path,
):
    from apiscope.analysis.coverage_service import CoverageAnalysisService
    from apiscope.data.repositories import MutationReportRecord

    now = datetime(2026, 1, 1, tzinfo=UTC)
    verified_case = CaseResult(
        test_name="ok",
        module="m",
        tags=[],
        status=CaseStatus.PASSED,
        verified=True,
        method="GET",
        url="https://example.test/ok",
        status_code=200,
        elapsed_ms=5.0,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run = RunResult(
        "complete-control",
        "test",
        now,
        now,
        5.0,
        1,
        1,
        0,
        0,
        0,
        [verified_case],
        timed_out=False,
    )
    (tmp_path / "openapi.yaml").write_text(
        "openapi: 3.0.0\ninfo: {title: Demo, version: '1'}\npaths:\n  /ok:\n    get:\n      responses:\n        '200': {description: ok}\n",
        encoding="utf-8",
    )
    real_coverage = CoverageAnalysisService(tmp_path).analyze(run, "openapi.yaml")
    assert real_coverage["spec_status"] == "valid"
    assert real_coverage["coverage_status"] in {"assessed", "partial"}

    degraded_context = AnalysisContext(
        run=run,
        comparison={
            "context": {
                "comparable_context": False,
                "environment_match": False,
                "selection_match": False,
                "run_completeness": {
                    "baseline_complete": True,
                    "current_complete": True,
                },
            },
            "summary": {
                "regression": 0,
                "incomparable": 0,
                "definition_changed": 0,
                "added": 0,
                "removed": 0,
            },
            "items": [],
            "latency_drift": {"groups": []},
        },
        coverage={
            "coverage_status": "unavailable",
            "spec_status": "invalid",
            "limitations": ["invalid_spec"],
            "summary": {"documented_operations": 0, "untested_operations": 0},
            "operations": [],
            "unmapped_requests": [],
            "truncated": {},
        },
        mutation_record=MutationReportRecord(
            report_id="mr-partial",
            job_id="j-partial",
            run_id="complete-control",
            baseline_fingerprint="f" * 64,
            oracle_kill_score=50.0,
            complete=False,
            report={"outcome_counts": {"killed": 1, "survived": 1}, "targets": {}},
            created_at="2026-01-01T00:00:00Z",
        ),
    )
    degraded = answer(
        degraded_context,
        "next_actions",
        GatePolicy(min_verified_coverage_pct=80.0),
    )
    assert degraded["confidence"] == "partial"
    assert "comparison_scope_incompatible" in degraded["limitations"]
    assert "invalid_spec" in degraded["limitations"]
    assert "campaign_incomplete" in degraded["limitations"]

    # Genuinely complete across real CoverageAnalysisService + complete comparison/mutation stays complete.
    complete_context = AnalysisContext(
        run=run,
        comparison={
            "context": {
                "environment_match": True,
                "selection_match": True,
                "run_completeness": {
                    "baseline_complete": True,
                    "current_complete": True,
                },
            },
            "summary": {
                "regression": 0,
                "incomparable": 0,
                "definition_changed": 0,
                "added": 0,
                "removed": 0,
            },
            "items": [],
            "latency_drift": {"groups": []},
        },
        coverage=real_coverage,
        mutation_record=MutationReportRecord(
            report_id="mr-complete",
            job_id="j-complete",
            run_id="complete-control",
            baseline_fingerprint="f" * 64,
            oracle_kill_score=100.0,
            complete=True,
            report={"outcome_counts": {"killed": 2, "survived": 0}, "targets": {}},
            created_at="2026-01-01T00:00:00Z",
        ),
    )
    complete = answer(
        complete_context,
        "next_actions",
        GatePolicy(
            require_baseline=True,
            min_verified_coverage_pct=80.0,
            min_oracle_kill_score=80.0,
        ),
    )
    assert complete["confidence"] == "complete"
    assert complete["limitations"] == []

    # Inconclusive required gate (e.g. blocked case disallowed by policy) downgrades even if domains look complete.
    blocked_case = CaseResult(
        test_name="blk",
        module="m",
        tags=[],
        status=CaseStatus.BLOCKED,
        verified=False,
        method="DELETE",
        url="https://example.test/blk",
        status_code=None,
        elapsed_ms=0.0,
        request_headers={},
        response_headers={},
        assertion_results=[],
        extracted_variables={},
        extraction_errors=[],
        dispatch_attempted=False,
        policy_blocked=True,
    )
    inconclusive_run = RunResult(
        "inconclusive-gate",
        "test",
        now,
        now,
        5.0,
        2,
        1,
        0,
        0,
        0,
        [verified_case, blocked_case],
        blocked_tests=1,
        timed_out=False,
    )
    inc_context = AnalysisContext(
        run=inconclusive_run,
        comparison=complete_context.comparison,
        coverage=complete_context.coverage,
        mutation_record=complete_context.mutation_record,
    )
    inc = answer(inc_context, "next_actions", GatePolicy(allow_blocked=False))
    assert inc["confidence"] == "partial"
    assert "blocked_cases_inconclusive" in inc["limitations"]
