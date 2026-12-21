"""Deterministic release quality gate over persisted run analysis."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from apiscope.analysis.run_metrics import case_evidence
from apiscope.core.results import RunResult


@dataclass(frozen=True)
class QualityGatePolicy:
    require_baseline: bool = False
    allow_blocked: bool = False
    max_unverified_passes: int = 0
    max_regressions: int = 0
    min_verified_coverage_pct: float | None = None
    min_oracle_kill_score: float | None = None

    def __post_init__(self) -> None:
        self._validate(self.to_dict())

    @staticmethod
    def _validate(values: dict[str, Any]) -> None:
        for name in ("require_baseline", "allow_blocked"):
            if type(values[name]) is not bool:
                raise ValueError("invalid_policy")
        for name in ("max_unverified_passes", "max_regressions"):
            value = values[name]
            if type(value) is not int or not 0 <= value <= 1_000_000:
                raise ValueError("invalid_policy")
        for name in ("min_verified_coverage_pct", "min_oracle_kill_score"):
            value = values[name]
            if value is None:
                continue
            if type(value) not in (int, float):
                raise ValueError("invalid_policy")
            if type(value) is int and not 0 <= value <= 100:
                raise ValueError("invalid_policy")
            if type(value) is float and (
                not math.isfinite(value) or not 0 <= value <= 100
            ):
                raise ValueError("invalid_policy")

    @classmethod
    def from_mapping(cls, values: dict[str, Any] | None = None) -> QualityGatePolicy:
        if values is None:
            values = {}
        if not isinstance(values, dict):
            raise ValueError("invalid_policy")
        allowed = set(cls.__dataclass_fields__)
        if set(values) - allowed:
            raise ValueError("invalid_policy")
        defaults = cls()
        parsed: dict[str, Any] = {}
        for key in ("require_baseline", "allow_blocked"):
            value = values.get(key, getattr(defaults, key))
            if type(value) is not bool:
                raise ValueError("invalid_policy")
            parsed[key] = value
        for key in ("max_unverified_passes", "max_regressions"):
            value = values.get(key, getattr(defaults, key))
            if type(value) is not int or not 0 <= value <= 1_000_000:
                raise ValueError("invalid_policy")
            parsed[key] = value
        for key in ("min_verified_coverage_pct", "min_oracle_kill_score"):
            value = values.get(key)
            parsed[key] = value
        cls._validate({**defaults.to_dict(), **parsed})
        return cls(**parsed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "require_baseline": self.require_baseline,
            "allow_blocked": self.allow_blocked,
            "max_unverified_passes": self.max_unverified_passes,
            "max_regressions": self.max_regressions,
            "min_verified_coverage_pct": self.min_verified_coverage_pct,
            "min_oracle_kill_score": self.min_oracle_kill_score,
        }


def evaluate_quality_gate(
    run: RunResult,
    policy: QualityGatePolicy,
    *,
    comparison: dict[str, Any] | None = None,
    coverage: dict[str, Any] | None = None,
    mutation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    evidence = [case_evidence(case) for case in run.results]
    blocked = sum(item["outcome"] == "blocked" for item in evidence)
    unverified = sum(
        item["outcome"] == "unverified_pass"
        and case.assertion_evaluation_error is False
        for case, item in zip(run.results, evidence, strict=True)
    )
    unknown_verification_count = sum(
        item["outcome"] in {"verified_pass", "unverified_pass"}
        and (
            case.assertion_evaluation_error is None
            or (
                case.assertion_passed is None
                and case.assertion_evaluation_error is not False
            )
        )
        for case, item in zip(run.results, evidence, strict=True)
    )
    criteria: list[dict[str, Any]] = []

    def add(name: str, status: str, observed: Any, threshold: Any, explanation: str):
        criteria.append(
            {
                "criterion_id": name,
                "enabled": status != "SKIPPED",
                "verdict": status,
                "observed_value": observed,
                "threshold": threshold,
                "reason_code": f"{name}_{status.casefold()}",
                "explanation": explanation,
            }
        )

    known_failure = any(
        item["outcome"]
        in {
            "assertion_failure",
            "execution_error",
            "extraction_failure",
            "evaluation_error",
            "pre_dispatch_error",
            "cleanup_failure",
            "unverified_failure",
        }
        for item in evidence
    )
    usable_passes = sum(
        item["outcome"] in {"verified_pass", "unverified_pass"} for item in evidence
    )
    unknown = any(
        item["outcome"] in {"unknown", "execution_error_cleanup_failed"}
        for item in evidence
    )
    raw_statuses = [getattr(case.status, "value", case.status) for case in run.results]
    count_mismatch = run.total_tests != len(evidence)
    expected_counts = {
        "passed_tests": sum(status == "PASSED" for status in raw_statuses),
        "failed_tests": sum(status == "FAILED" for status in raw_statuses),
        "error_tests": sum(status == "ERROR" for status in raw_statuses),
        "skipped_tests": sum(status == "SKIPPED" for status in raw_statuses),
        "blocked_tests": sum(status == "BLOCKED" for status in raw_statuses),
    }
    count_mismatch = count_mismatch or any(
        getattr(run, field) != count for field, count in expected_counts.items()
    )
    run_status = (
        "FAIL"
        if known_failure
        else (
            "INCONCLUSIVE"
            if (
                not evidence
                or usable_passes == 0
                or unknown
                or count_mismatch
                or run.timed_out is not False
                or (blocked and not policy.allow_blocked)
                or unknown_verification_count > 0
            )
            else "PASS"
        )
    )
    add(
        "run_outcome",
        run_status,
        {
            "timed_out": run.timed_out,
            "failed": run.failed_tests,
            "errors": run.error_tests,
        },
        None,
        "Known execution or assertion failures were observed."
        if run_status == "FAIL"
        else "Run evidence is incomplete, inconsistent, blocked, or has no usable pass."
        if run_status == "INCONCLUSIVE"
        else "Run completed with usable passing evidence and no known failures.",
    )
    verification_status = (
        "FAIL"
        if unverified > policy.max_unverified_passes
        else (
            "INCONCLUSIVE"
            if unknown_verification_count > 0 or usable_passes == 0
            else "PASS"
        )
    )
    add(
        "assertion_verification",
        verification_status,
        unverified,
        policy.max_unverified_passes,
        "Unknown historical verification evidence prevents assessment."
        if verification_status == "INCONCLUSIVE"
        else "Unverified passing count exceeds policy."
        if verification_status == "FAIL"
        else "Unverified passing count is within policy.",
    )
    add(
        "blocked_cases",
        "PASS" if policy.allow_blocked or blocked == 0 else "INCONCLUSIVE",
        blocked,
        0 if not policy.allow_blocked else None,
        "Blocked cases are excluded from the gate by policy."
        if policy.allow_blocked or blocked == 0
        else "Blocked cases prevent complete gate assessment.",
    )

    regressions = None
    if comparison is not None:
        regressions = comparison.get("summary", {}).get("regression")
    if comparison is not None or policy.require_baseline:
        status = (
            "INCONCLUSIVE"
            if regressions is None
            else ("FAIL" if regressions > policy.max_regressions else "PASS")
        )
        cmp_context = comparison.get("context", {}) if comparison else {}
        complete = cmp_context.get("run_completeness", {})
        compatible = (
            cmp_context.get("environment_match") is True
            and cmp_context.get("selection_match") is True
            and complete.get("baseline_complete") is True
            and complete.get("current_complete") is True
            and (comparison or {}).get("summary", {}).get("definition_changed") == 0
            and (comparison or {}).get("summary", {}).get("incomparable") == 0
            and (comparison or {}).get("summary", {}).get("added") == 0
            and (comparison or {}).get("summary", {}).get("removed") == 0
        )
        if status == "PASS" and not compatible:
            status = "INCONCLUSIVE"
        if comparison is None:
            status = "INCONCLUSIVE"
            reason = "regressions_baseline_missing"
        else:
            reason = f"regressions_{status.casefold()}"
        add(
            "regressions",
            status,
            regressions,
            policy.max_regressions,
            "A compatible baseline is required to assess assertion regressions."
            if status == "INCONCLUSIVE"
            else "Regression threshold exceeded."
            if status == "FAIL"
            else "Regression count is within the configured threshold.",
        )
        criteria[-1]["reason_code"] = reason
    else:
        add(
            "regressions",
            "SKIPPED",
            None,
            policy.max_regressions,
            "Baseline comparison was not requested.",
        )

    if policy.min_verified_coverage_pct is not None:
        coverage_data = coverage or {}
        rate = (
            coverage_data.get("summary", {})
            .get("rates", {})
            .get("assertion_verified_presence")
        )
        observed = (
            rate
            if type(rate) in (int, float) and math.isfinite(rate) and 0 <= rate <= 100
            else None
        )
        assessable = (
            coverage_data.get("spec_status") == "valid"
            and type(coverage_data.get("summary", {}).get("documented_operations"))
            is int
            and coverage_data["summary"]["documented_operations"] > 0
            and coverage_data.get("module_filter") is None
            and not coverage_data.get("multi_origin_detected", False)
            and "unknown_dispatch_evidence" not in coverage_data.get("limitations", [])
            and "ambiguous_operation_match" not in coverage_data.get("limitations", [])
            and run.timed_out is False
        )
        status = (
            "INCONCLUSIVE"
            if observed is None or not assessable
            else ("PASS" if observed >= policy.min_verified_coverage_pct else "FAIL")
        )
        add(
            "coverage",
            status,
            observed,
            policy.min_verified_coverage_pct,
            "Coverage rate is unavailable or globally unassessable."
            if status == "INCONCLUSIVE"
            else "Coverage is below the configured threshold."
            if status == "FAIL"
            else "Coverage meets the configured threshold.",
        )
    else:
        add("coverage", "SKIPPED", None, None, "Coverage threshold was not configured.")

    if policy.min_oracle_kill_score is not None:
        mutation_data = mutation or {}
        score = mutation_data.get("score")
        assessable = (
            mutation_data.get("complete") is True
            and type(mutation_data.get("killed_count")) is int
            and type(mutation_data.get("survived_count")) is int
            and mutation_data["killed_count"] + mutation_data["survived_count"] > 0
            and type(score) in (int, float)
            and math.isfinite(score)
            and 0 <= score <= 100
        )
        status = (
            "INCONCLUSIVE"
            if not assessable
            else ("PASS" if score >= policy.min_oracle_kill_score else "FAIL")
        )
        add(
            "mutation",
            status,
            score,
            policy.min_oracle_kill_score,
            "Mutation score is unavailable or unassessable."
            if status == "INCONCLUSIVE"
            else "Mutation score is below the configured threshold."
            if status == "FAIL"
            else "Mutation score meets the configured threshold.",
        )
    else:
        add("mutation", "SKIPPED", None, None, "Mutation threshold was not configured.")

    statuses = {item["verdict"] for item in criteria}
    verdict = (
        "FAIL"
        if "FAIL" in statuses
        else ("INCONCLUSIVE" if "INCONCLUSIVE" in statuses else "PASS")
    )
    return {"verdict": verdict, "policy": policy.to_dict(), "criteria": criteria}


GatePolicy = QualityGatePolicy
