"""Fixed-question deterministic Scope Assistant."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from apiscope.analysis.analysis_context import AnalysisContext
from apiscope.analysis.quality_gate import GatePolicy, evaluate_quality_gate
from apiscope.analysis.run_metrics import case_evidence
from apiscope.core.logging_config import redact_sensitive_text
from apiscope.core.safety import ExecutionSafetyPolicy, OperationRisk

QUESTIONS = (
    ("run_overview", "Summarize this run"),
    ("tested_scope", "What scope was tested?"),
    ("run_failures", "What failed or was blocked?"),
    ("comparison_regressions", "What changed from the baseline?"),
    ("coverage_gaps", "Where is documented coverage missing?"),
    ("mutation_survivors", "Which mutation targets survived?"),
    ("quality_gate", "Does this run meet the release policy?"),
    ("next_actions", "What should be addressed next?"),
)
REQUIRED_SELECTORS = {
    "comparison_regressions": ["baseline_run_id"],
    "coverage_gaps": ["spec_path"],
    "mutation_survivors": ["run_id"],
}
OPTIONAL_SELECTORS = ["baseline_run_id", "spec_path", "module", "mutation_report_id"]


def _label(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 160:
        return None
    clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    clean = "".join(
        char if ord(char) >= 32 and ord(char) != 127 else " " for char in clean
    )
    if re.search(r"(?i)\b(?:https?|ftp)://|^//", clean) or re.match(
        r"^(?:[A-Za-z]:[\\/]|/[^ ]+$)", clean
    ):
        return None
    redacted = redact_sensitive_text(clean).strip()
    return redacted[:160] or None


def _route_label(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 240 or not value.startswith("/"):
        return None
    if value.startswith("//") or "\\" in value or "?" in value or "#" in value:
        return None
    if any(part in {".", ".."} for part in value.split("/")):
        return None
    return redact_sensitive_text(value)[:240]


def _method(value: Any) -> str | None:
    if isinstance(value, str) and value.upper() in {
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "HEAD",
        "OPTIONS",
    }:
        return value.upper()
    return None


def _comparison_projection(
    value: dict[str, Any], baseline_id: str, current_id: str
) -> dict[str, Any]:
    context = value.get("context", {})
    return {
        "context": {
            "environment_match": context.get("environment_match"),
            "selection_match": context.get("selection_match"),
            "run_completeness": {
                "baseline_complete": context.get("run_completeness", {}).get(
                    "baseline_complete"
                ),
                "current_complete": context.get("run_completeness", {}).get(
                    "current_complete"
                ),
            },
            "limitations": [str(x) for x in context.get("limitations", [])[:30]],
        },
        "summary": {
            key: value.get("summary", {}).get(key) for key in value.get("summary", {})
        },
        "total_items": value.get("total_items"),
        "truncated": value.get("truncated"),
        "items": [
            {
                "identity": {
                    "test_name": _label(item.get("identity", {}).get("test_name")),
                    "module": _label(item.get("identity", {}).get("module")),
                    "baseline_row_index": item.get("identity", {}).get(
                        "row_index_baseline"
                    ),
                    "current_row_index": item.get("identity", {}).get(
                        "row_index_current"
                    ),
                },
                "category": item.get("category"),
                "baseline": _case_projection(item.get("baseline")),
                "current": _case_projection(item.get("current")),
                "navigation": {
                    "baseline": _case_navigation(
                        baseline_id, item.get("navigation", {}).get("baseline")
                    ),
                    "current": _case_navigation(
                        current_id, item.get("navigation", {}).get("current")
                    ),
                },
                "observed_transition": item.get("observed_transition"),
                "reason_codes": [
                    str(reason) for reason in item.get("reason_codes", [])[:10]
                ],
                "latency": item.get("latency"),
            }
            for item in value.get("items", [])[:1000]
            if isinstance(item, dict)
        ],
        "latency_drift": _latency_projection(value.get("latency_drift")),
    }


def _case_projection(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        key: value.get(key)
        for key in (
            "case_index",
            "status",
            "verified",
            "assertion_passed",
            "assertion_evaluation_error",
            "dispatch_attempted",
            "policy_blocked",
            "status_code",
            "elapsed_ms",
            "outcome",
        )
    }


def _case_navigation(run_id: str, value: Any) -> dict[str, Any] | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id) or not isinstance(value, dict):
        return None
    index = value.get("case_index")
    row_index = value.get("row_index")
    if type(index) is not int or index < 0:
        return None
    route = f"/api/runs/{quote(run_id, safe='')}/cases/definition?case_index={index}"
    if row_index is not None:
        if type(row_index) is not int or row_index < 0:
            return None
        route += f"&row_index={row_index}"
    return {
        "run_id": run_id,
        "case_index": index,
        "row_index": row_index,
        "path": route,
    }


def _latency_projection(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result = {
        key: value.get(key)
        for key in (
            "total_groups",
            "truncated",
            "statistical_regressions",
            "insufficient_data_groups",
        )
    }
    result["groups"] = [
        {
            "test_name": _label(group.get("identity", {}).get("test_name")),
            "module": _label(group.get("identity", {}).get("module")),
            "summary_metrics": group.get("analysis", {}).get("summary_metrics"),
            "comparisons": [
                {
                    "method": item.get("method"),
                    "metrics": item.get("metrics"),
                    "verdict": item.get("verdict"),
                    "confidence": item.get("confidence"),
                }
                for item in group.get("analysis", {}).get("comparisons", [])[:20]
            ],
        }
        for group in value.get("groups", [])[:100]
        if isinstance(group, dict)
    ]
    result["groups_truncated"] = bool(value.get("truncated"))
    return result


def _coverage_projection(value: dict[str, Any], run_id: str) -> dict[str, Any]:
    summary = value.get("summary", {})
    return {
        "spec_status": value.get("spec_status"),
        "coverage_status": value.get("coverage_status"),
        "limitations": [str(x) for x in value.get("limitations", [])[:30]],
        "summary": {
            "documented_operations": summary.get("documented_operations"),
            "untested_operations": summary.get("untested_operations"),
            "presence_counts": summary.get("presence_counts"),
            "rollup_counts": summary.get("rollup_counts"),
            "rates": summary.get("rates"),
        },
        "truncated": value.get("truncated"),
        "module_filter": _label(value.get("module_filter"))
        if value.get("module_filter")
        else None,
        "multi_origin_detected": bool(value.get("multi_origin_detected")),
        "operations": [
            {
                "method": _method(item.get("method")),
                "route_template": _route_label(item.get("route_template")),
                "rollup": item.get("rollup"),
                "presence": item.get("presence"),
                "case_references": [
                    {
                        "test_name": _label(ref.get("test_name")),
                        "module": _label(ref.get("module")),
                        "case_index": ref.get("case_index"),
                        "row_index": ref.get("row_index"),
                        "navigation": _case_navigation(
                            run_id,
                            {
                                "case_index": ref.get("case_index"),
                                "row_index": ref.get("row_index"),
                            },
                        ),
                    }
                    for ref in item.get("case_references", [])[:50]
                ],
            }
            for item in value.get("operations", [])[:1000]
            if isinstance(item, dict)
        ],
        "unmapped_requests": [
            {
                "case_index": item.get("case_index"),
                "test_name": _label(item.get("test_name")),
                "module": _label(item.get("module")),
                "method": _method(item.get("method")),
                "match_status": item.get("match_status"),
                "row_index": item.get("row_index"),
                "navigation": _case_navigation(run_id, item),
            }
            for item in value.get("unmapped_requests", [])[:1000]
            if isinstance(item, dict)
        ],
    }


def _mutation(context: AnalysisContext) -> dict[str, Any] | None:
    record = context.mutation_record
    if record is None:
        return {
            "selection_status": context.mutation_selection_status,
            "available_report_ids": context.available_mutation_report_ids or [],
            "corrupt_report_ids": context.corrupt_mutation_report_ids or [],
            "listing_truncated": context.mutation_listing_truncated,
            "complete": False,
            "killed_count": None,
            "survived_count": None,
            "score": None,
        }
    counts = record.report["outcome_counts"]
    killed, survived = counts.get("killed", 0), counts.get("survived", 0)
    target_counts = record.report["targets"]
    navigation = {
        item["target_id"]: item
        for item in (record.target_navigation or [])
        if isinstance(item, dict) and isinstance(item.get("target_id"), str)
    }
    survivors = []
    for target_id, outcomes in sorted(target_counts.items()):
        survived_for_target = (
            outcomes.get("survived", 0) if isinstance(outcomes, dict) else 0
        )
        if type(survived_for_target) is not int or survived_for_target <= 0:
            continue
        item = {"target_id": target_id, "survived_count": survived_for_target}
        if (
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", record.report_id)
            and re.fullmatch(r"[a-f0-9]{16}", target_id)
            and target_id in navigation
        ):
            item["navigation"] = (
                f"/api/mutation-reports/{quote(record.report_id, safe='')}/targets/"
                f"{quote(target_id, safe='')}"
            )
        survivors.append(item)
    return {
        "report_id": record.report_id,
        "complete": record.complete,
        "score": record.oracle_kill_score if killed + survived > 0 else None,
        "killed_count": killed,
        "survived_count": survived,
        "targets": survivors[:200],
        "targets_truncated": len(survivors) > 200,
        "partial_reason_codes": [] if record.complete else ["campaign_incomplete"],
    }


def answer(
    context: AnalysisContext, question_id: str, policy: GatePolicy | None = None
) -> dict[str, Any]:
    if question_id not in dict(QUESTIONS):
        raise ValueError("invalid_question")
    cases = [case_evidence(case) for case in context.run.results]
    paired = list(zip(context.run.results, cases, strict=True))
    outcomes = (
        "verified_pass",
        "unverified_pass",
        "assertion_failure",
        "unverified_failure",
        "execution_error",
        "extraction_failure",
        "evaluation_error",
        "pre_dispatch_error",
        "cleanup_failure",
        "blocked",
        "skipped",
        "unknown",
    )
    outcome_counts = {
        name: sum(item["outcome"] == name for item in cases) for name in outcomes
    }
    failures = [
        (index, case, item)
        for index, (case, item) in enumerate(paired)
        if item["outcome"] not in {"verified_pass", "unverified_pass"}
    ]
    mutation = _mutation(context)
    recommendations: list[dict[str, str]] = []
    if any(
        item["outcome"]
        in {
            "assertion_failure",
            "unverified_failure",
            "execution_error",
            "extraction_failure",
            "evaluation_error",
            "pre_dispatch_error",
            "cleanup_failure",
        }
        for item in cases
    ):
        critical = any(
            case["outcome"]
            in {
                "execution_error",
                "extraction_failure",
                "evaluation_error",
                "pre_dispatch_error",
                "cleanup_failure",
            }
            for case in cases
        )
        recommendations.append(
            {
                "priority": "CRITICAL" if critical else "HIGH",
                "code": "review_run_failures",
                "summary": "Review confirmed assertion, execution, extraction, evaluation, or cleanup failures.",
            }
        )
    if any(case["outcome"] == "unverified_pass" for case in cases):
        recommendations.append(
            {
                "priority": "HIGH",
                "code": "strengthen_assertions",
                "summary": "Add or repair assertions for passing tests without verified assertion evidence.",
            }
        )
    if context.run.timed_out is not False:
        recommendations.append(
            {
                "priority": "HIGH",
                "code": "resolve_incomplete_run",
                "summary": "Investigate the incomplete or timed out run before relying on its scope.",
            }
        )
    if any(item["outcome"] == "blocked" for item in cases):
        recommendations.append(
            {
                "priority": "HIGH",
                "code": "review_blocked_cases",
                "summary": "Review blocked cases and the policy evidence before interpreting run scope.",
            }
        )
    if any(item["outcome"] == "unknown" for item in cases):
        recommendations.append(
            {
                "priority": "HIGH",
                "code": "resolve_unknown_execution_evidence",
                "summary": "Resolve unknown dispatch or execution evidence before relying on the affected cases.",
            }
        )
    if context.comparison and context.comparison.get("summary", {}).get(
        "regression", 0
    ):
        recommendations.append(
            {
                "priority": "CRITICAL",
                "code": "review_regressions",
                "summary": "Investigate regressions against the baseline.",
            }
        )
    if context.coverage:
        missing = context.coverage.get("summary", {}).get("untested_operations")
        if isinstance(missing, int) and missing:
            recommendations.append(
                {
                    "priority": "MEDIUM",
                    "code": "cover_untested_operations",
                    "summary": "Add verified tests for untested documented operations.",
                }
            )
        safety = ExecutionSafetyPolicy.read_only()
        risky_unverified = []
        for operation in context.coverage.get("operations", []):
            if not isinstance(operation, dict) or operation.get("presence", {}).get(
                "assertion_verified_passed"
            ):
                continue
            risk = safety.classify_operation(
                operation.get("method", ""), operation.get("route_template", "")
            )
            if risk in {
                OperationRisk.MUTATING,
                OperationRisk.DESTRUCTIVE,
                OperationRisk.UNKNOWN,
            }:
                risky_unverified.append(
                    (
                        risk.value,
                        operation.get("method"),
                        operation.get("route_template"),
                    )
                )
        if risky_unverified:
            recommendations.append(
                {
                    "priority": "HIGH",
                    "code": "review_risky_coverage",
                    "summary": "Review mutating or higher-risk documented operations for approved isolated-environment coverage.",
                }
            )
    if context.comparison:
        summary = context.comparison.get("summary", {})
        if summary.get("definition_changed", 0) or summary.get("incomparable", 0):
            recommendations.append(
                {
                    "priority": "MEDIUM",
                    "code": "review_comparison_scope",
                    "summary": "Review definition changes and incomparable cases before attributing run differences.",
                }
            )
        latency = context.comparison.get("latency_drift", {})
        if latency.get("statistical_regressions", 0):
            recommendations.append(
                {
                    "priority": "MEDIUM",
                    "code": "review_latency_regressions",
                    "summary": "Review statistical latency regression evidence.",
                }
            )
    if context.mutation_selection_status in {
        "missing",
        "ambiguous",
        "truncated",
        "corrupt",
    }:
        recommendations.append(
            {
                "priority": "HIGH",
                "code": "resolve_mutation_selection",
                "summary": "Select one valid run-linked mutation report before interpreting mutation strength.",
            }
        )
    if mutation and mutation["survived_count"]:
        recommendations.append(
            {
                "priority": "MEDIUM",
                "code": "review_surviving_mutants",
                "summary": "Review surviving mutation targets.",
            }
        )
        for target in mutation.get("targets", []):
            recommendations.append(
                {
                    "priority": "HIGH",
                    "code": "surviving_mutation_target",
                    "target_id": target["target_id"],
                    "summary": f"Review mutation target {target['target_id']} with {target['survived_count']} surviving mutants.",
                }
            )
    unique = {(item["code"], item.get("target_id")): item for item in recommendations}
    priority_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "INFO": 3}
    recommendations = sorted(
        unique.values(),
        key=lambda item: (
            priority_order[item["priority"]],
            item["code"],
            item.get("target_id", ""),
        ),
    )
    details: dict[str, Any] = {}
    confidence = "complete"
    limitations: list[str] = []
    if question_id == "run_overview":
        summary = {
            "run_id": context.run.run_id,
            "total": context.run.total_tests,
            "passed": context.run.passed_tests,
            "verified_passes": sum(
                item["outcome"] == "verified_pass" for item in cases
            ),
            "unverified_passes": sum(
                item["outcome"] == "unverified_pass" for item in cases
            ),
            "failed": context.run.failed_tests,
            "errors": context.run.error_tests,
            "blocked": context.run.blocked_tests,
            "evidence_blocked": outcome_counts["blocked"],
            "skipped": outcome_counts["skipped"],
            "unknown": outcome_counts["unknown"],
            "timed_out": context.run.timed_out,
        }
        if not cases:
            confidence = "insufficient"
            limitations.append("run_has_no_cases")
        elif context.run.timed_out is not False:
            confidence = "partial"
            limitations.append("run_incomplete_or_timeout_unknown")
        elif any(
            item["outcome"] in {"blocked", "skipped", "unknown"} for item in cases
        ):
            confidence = "partial"
            limitations.append("run_contains_blocked_skipped_or_unknown_cases")
    elif question_id == "tested_scope":
        summary = {
            "case_count": len(cases),
            "modules": sorted(
                {
                    label
                    for case in context.run.results
                    if (label := _label(case.module))
                }
            ),
            "verified_passes": sum(
                item["outcome"] == "verified_pass" for item in cases
            ),
        }
        if not cases:
            confidence = "insufficient"
            limitations.append("run_has_no_cases")
        elif context.run.timed_out is not False:
            confidence = "partial"
            limitations.append("run_incomplete_or_timeout_unknown")
    elif question_id == "run_failures":
        details["failures"] = [
            {
                "test_name": _label(case.test_name),
                "module": _label(case.module),
                "outcome": item["outcome"],
                "row_index": case.row_index
                if type(case.row_index) is int and case.row_index >= 0
                else None,
                "case_index": index,
                "navigation": _case_navigation(
                    context.run.run_id,
                    {"case_index": index, "row_index": case.row_index},
                ),
            }
            for index, case, item in failures[:1000]
        ]
        summary = {
            "failure_count": len(failures),
            "outcome_counts": outcome_counts,
            "details_truncated": len(failures) > 1000,
        }
        if not cases:
            confidence = "insufficient"
            limitations.append("run_has_no_cases")
        elif (
            any(item["outcome"] == "unknown" for item in cases)
            or context.run.timed_out is not False
        ):
            confidence = "partial"
            limitations.append("failure_evidence_incomplete_or_unknown")
    elif question_id == "comparison_regressions":
        details["comparison"] = (
            _comparison_projection(
                context.comparison, context.baseline.run_id, context.run.run_id
            )
            if context.comparison and context.baseline
            else None
        )
        summary = {"comparison_available": context.comparison is not None}
        if context.comparison is None:
            confidence = "insufficient"
            limitations.append("baseline_not_provided")
        else:
            comparison_context = context.comparison.get("context", {})
            completeness = comparison_context.get("run_completeness", {})
            comparison_summary = context.comparison.get("summary", {})
            if (
                comparison_context.get("environment_match") is False
                or comparison_context.get("selection_match") is False
            ):
                confidence = "insufficient"
                limitations.append("comparison_scope_incompatible")
            elif comparison_summary.get("incomparable", 0):
                confidence = "insufficient"
                limitations.append("comparison_contains_incomparable_cases")
            elif not (
                completeness.get("baseline_complete") is True
                and completeness.get("current_complete") is True
            ):
                confidence = "partial"
                limitations.append("comparison_run_completeness_uncertain")
            elif (
                comparison_summary.get("definition_changed", 0)
                or comparison_summary.get("added", 0)
                or comparison_summary.get("removed", 0)
                or context.comparison.get("truncated")
            ):
                confidence = "partial"
                limitations.append("comparison_scope_or_details_changed")
    elif question_id == "coverage_gaps":
        details["coverage"] = (
            _coverage_projection(context.coverage, context.run.run_id)
            if context.coverage
            else None
        )
        summary = {"coverage_available": context.coverage is not None}
        if context.coverage is None:
            confidence = "insufficient"
            limitations.append("spec_not_provided")
        elif context.coverage.get("spec_status") != "valid":
            confidence = "insufficient"
            limitations.extend(context.coverage.get("limitations", [])[:30])
        elif any(context.coverage.get("truncated", {}).values()):
            confidence = "partial"
            limitations.append("coverage_details_truncated")
        elif (
            context.coverage.get("module_filter")
            or context.coverage.get("multi_origin_detected")
            or any(
                limitation != "spec_not_bound_to_run_history"
                for limitation in context.coverage.get("limitations", [])
            )
        ):
            confidence = "partial"
            limitations.extend(
                limitation
                for limitation in context.coverage.get("limitations", [])
                if limitation != "spec_not_bound_to_run_history"
            )
    elif question_id == "mutation_survivors":
        details["mutation"] = mutation
        summary = {
            "mutation_available": mutation is not None
            and mutation.get("score") is not None
        }
        if mutation is None or mutation.get("score") is None:
            confidence = "insufficient"
            limitations.append(
                "mutation_report_"
                + (context.mutation_selection_status or "unavailable")
            )
        elif mutation.get("complete") is not True or mutation.get("targets_truncated"):
            confidence = "partial"
            limitations.extend(mutation.get("partial_reason_codes", []))
            if mutation.get("targets_truncated"):
                limitations.append("mutation_survivor_details_truncated")
    elif question_id == "quality_gate":
        details["gate"] = evaluate_quality_gate(
            context.run,
            policy or GatePolicy(),
            comparison=context.comparison,
            coverage=context.coverage,
            mutation=mutation,
        )
        summary = {"verdict": details["gate"]["verdict"]}
        if summary["verdict"] == "INCONCLUSIVE":
            confidence = "insufficient"
            limitations.extend(
                criterion["reason_code"]
                for criterion in details["gate"]["criteria"]
                if criterion["verdict"] == "INCONCLUSIVE"
            )
    else:
        details["recommendations"] = recommendations[:50]
        summary = {"recommendation_count": len(recommendations)}
        # An empty recommendation list is not proof that every analysis domain
        # was assessed. Keep next_actions conservative when optional evidence is
        # absent or the run itself contains unknown execution/assertion state.
        if not cases:
            confidence = "insufficient"
            limitations.append("run_has_no_cases")
        elif any(item["outcome"] in {"unknown", "unverified_pass"} for item in cases):
            confidence = "partial"
            limitations.append("run_contains_unknown_or_unverified_evidence")
        elif context.run.timed_out is not False:
            confidence = "partial"
            limitations.append("run_incomplete_or_timeout_unknown")
        if context.comparison is None:
            limitations.append("comparison_evidence_unavailable")
            if confidence != "insufficient":
                confidence = "partial"
        else:
            cmp_context = context.comparison.get("context", {})
            cmp_complete = (
                cmp_context.get("run_completeness", {})
                if isinstance(cmp_context, dict)
                else {}
            )
            cmp_summary = context.comparison.get("summary", {})
            if (
                cmp_context.get("environment_match") is False
                or cmp_context.get("selection_match") is False
                or cmp_context.get("comparable_context") is False
            ):
                limitations.append("comparison_scope_incompatible")
                if confidence != "insufficient":
                    confidence = "partial"
            elif cmp_summary.get("incomparable", 0):
                limitations.append("comparison_contains_incomparable_cases")
                if confidence != "insufficient":
                    confidence = "partial"
            elif not (
                isinstance(cmp_complete, dict)
                and cmp_complete.get("baseline_complete") is True
                and cmp_complete.get("current_complete") is True
            ):
                limitations.append("comparison_run_completeness_uncertain")
                if confidence != "insufficient":
                    confidence = "partial"
            elif (
                cmp_summary.get("definition_changed", 0)
                or cmp_summary.get("added", 0)
                or cmp_summary.get("removed", 0)
                or context.comparison.get("truncated")
            ):
                limitations.append("comparison_scope_or_details_changed")
                if confidence != "insufficient":
                    confidence = "partial"
        if context.coverage is None:
            limitations.append("coverage_evidence_unavailable")
            if confidence != "insufficient":
                confidence = "partial"
        else:
            cov_status = context.coverage.get("coverage_status")
            cov_raw_limitations = context.coverage.get("limitations", [])
            cov_limitations = [
                limitation
                for limitation in cov_raw_limitations
                if limitation != "spec_not_bound_to_run_history"
            ]
            if context.coverage.get("spec_status") != "valid":
                limitations.extend(cov_raw_limitations[:30] or ["spec_invalid"])
                if confidence != "insufficient":
                    confidence = "partial"
            elif (
                cov_status not in {"assessed", "partial"}
                or (cov_status == "partial" and not cov_raw_limitations)
                or any(context.coverage.get("truncated", {}).values())
                or context.coverage.get("module_filter")
                or context.coverage.get("multi_origin_detected")
                or cov_limitations
            ):
                limitations.extend(cov_limitations or ["coverage_incomplete_or_scoped"])
                if confidence != "insufficient":
                    confidence = "partial"
        if mutation is None or mutation.get("score") is None:
            limitations.append("mutation_evidence_unavailable")
            if confidence != "insufficient":
                confidence = "partial"
        elif mutation.get("complete") is not True or mutation.get("targets_truncated"):
            limitations.extend(
                mutation.get("partial_reason_codes", ["campaign_incomplete"])
            )
            if mutation.get("targets_truncated"):
                limitations.append("mutation_survivor_details_truncated")
            if confidence != "insufficient":
                confidence = "partial"
        next_gate = evaluate_quality_gate(
            context.run,
            policy or GatePolicy(),
            comparison=context.comparison,
            coverage=context.coverage,
            mutation=mutation,
        )
        if next_gate.get("verdict") == "INCONCLUSIVE":
            limitations.extend(
                criterion["reason_code"]
                for criterion in next_gate.get("criteria", [])
                if criterion.get("verdict") == "INCONCLUSIVE"
                and criterion.get("reason_code")
            )
            if confidence != "insufficient":
                confidence = "partial"
        if len(limitations) > 3:
            confidence = "partial" if confidence != "insufficient" else confidence
        # A historically persisted PASSED status without assertion evidence is
        # unknown verification, not a confirmed pass.
        if any(
            case.status == "PASSED"
            and case.assertion_passed is None
            and case.assertion_evaluation_error is None
            for case in context.run.results
        ):
            confidence = "partial"
            limitations.append("historical_assertion_verification_unknown")
        limitations = list(dict.fromkeys(limitations))
    if cases and all(item["outcome"] == "unverified_pass" for item in cases):
        confidence = "insufficient"
        limitations.append("no_usable_verified_assertion_evidence")
    elif (
        any(item["outcome"] == "unverified_pass" for item in cases)
        and confidence == "complete"
    ):
        confidence = "partial"
        limitations.append("passing_cases_lack_verified_assertion_evidence")
    if question_id == "run_overview":
        answer_summary = (
            f"{context.run.total_tests} tests were recorded; "
            f"{summary['verified_passes']} have verified passing assertions, "
            f"{summary['unverified_passes']} passed without verified assertions, "
            f"and {context.run.failed_tests + context.run.error_tests} failed or errored."
        )
    elif question_id == "tested_scope":
        answer_summary = (
            f"Evidence is available for {summary['case_count']} cases across "
            f"{len(summary['modules'])} named modules."
        )
    elif question_id == "run_failures":
        answer_summary = f"{summary['failure_count']} cases have failure, blocked, skipped, or unverified-failure evidence."
    elif question_id == "comparison_regressions":
        count = (context.comparison or {}).get("summary", {}).get("regression")
        answer_summary = (
            "A baseline comparison is unavailable."
            if count is None
            else f"The comparison reports {count} assertion regressions."
        )
    elif question_id == "coverage_gaps":
        gaps = (context.coverage or {}).get("summary", {}).get("untested_operations")
        answer_summary = (
            "Documented coverage could not be assessed."
            if gaps is None
            else f"{gaps} documented operations have no observed case evidence."
        )
    elif question_id == "mutation_survivors":
        survived = (mutation or {}).get("survived_count")
        answer_summary = (
            "Mutation evidence is unavailable or ambiguous."
            if survived is None
            else f"{survived} mutants survived; assertions may not detect those behavioral changes."
        )
    elif question_id == "quality_gate":
        answer_summary = f"The release quality gate is {details['gate']['verdict']}."
    else:
        answer_summary = (
            f"{len(recommendations)} evidence-backed next actions are available."
        )
    truncated = len(recommendations) > 50
    if question_id == "run_failures":
        truncated = truncated or len(failures) > 1000
    elif question_id == "comparison_regressions" and context.comparison:
        truncated = (
            truncated
            or bool(context.comparison.get("truncated"))
            or bool(context.comparison.get("latency_drift", {}).get("truncated"))
        )
    elif question_id == "coverage_gaps" and context.coverage:
        truncated = truncated or any(context.coverage.get("truncated", {}).values())
    if truncated:
        limitations.append("answer_details_truncated")
    navigation_targets: list[Any] = [
        entry["navigation"]
        for entry in details.get("failures", [])
        if entry.get("navigation")
    ]
    comparison_details = details.get("comparison") or {}
    for item in comparison_details.get("items", []):
        for side in ("baseline", "current"):
            target = item.get("navigation", {}).get(side)
            if target:
                navigation_targets.append(target)
    coverage_details = details.get("coverage") or {}
    for operation in coverage_details.get("operations", []):
        navigation_targets.extend(
            ref["navigation"]
            for ref in operation.get("case_references", [])
            if ref.get("navigation")
        )
    for item in coverage_details.get("unmapped_requests", []):
        if item.get("navigation"):
            navigation_targets.append(item["navigation"])
    navigation_targets.extend(
        target["navigation"]
        for target in (mutation or {}).get("targets", [])
        if target.get("navigation")
    )
    unique_navigation = []
    seen_navigation = set()
    for target in navigation_targets:
        identity = target if isinstance(target, str) else target.get("path")
        if identity and identity not in seen_navigation:
            seen_navigation.add(identity)
            unique_navigation.append(target)
    navigation_truncated = len(unique_navigation) > 1000
    return {
        "question_id": question_id,
        "answer_summary": answer_summary,
        "summary_details": summary,
        "confidence": confidence,
        "evidence": details,
        "limitations": limitations,
        "recommendations": recommendations[:50],
        "navigation": unique_navigation[:1000],
        "details_truncated": truncated
        or bool((mutation or {}).get("targets_truncated"))
        or navigation_truncated,
    }
