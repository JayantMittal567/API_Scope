"""Deterministic comparison of persisted RunService evidence."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import PurePosixPath
from typing import Any

from apiscope.analysis.latency_drift import LatencyDriftAnalyzer
from apiscope.analysis.run_metrics import case_evidence
from apiscope.core.results import CaseResult, RunResult

_LIMIT = 10_000


def _identity(case: CaseResult) -> tuple[str, str, str | None]:
    return (
        case.test_name.strip().casefold(),
        case.module.strip().casefold(),
        case.source_ref,
    )


def _outcome(case: CaseResult) -> str:
    return str(case_evidence(case)["outcome"])


def _index(
    cases: list[CaseResult],
) -> dict[tuple[str, str, str | None], list[tuple[int, CaseResult]]]:
    result: dict[tuple[str, str, str | None], list[tuple[int, CaseResult]]] = (
        defaultdict(list)
    )
    for index, case in enumerate(cases):
        result[_identity(case)].append((index, case))
    return result


class RunComparisonService:
    """Compare factual run outcomes without inferring equivalence from hashes alone."""

    def compare(self, baseline: RunResult, current: RunResult) -> dict[str, Any]:
        if len(baseline.results) > _LIMIT or len(current.results) > _LIMIT:
            raise ValueError("analysis_limit_exceeded")
        env_match = (
            None
            if baseline.environment_fingerprint is None
            or current.environment_fingerprint is None
            else baseline.environment_fingerprint == current.environment_fingerprint
        )
        selection_match = (
            None
            if baseline.selection_fingerprint is None
            or current.selection_fingerprint is None
            else baseline.selection_fingerprint == current.selection_fingerprint
        )
        limitations: list[str] = []
        if env_match is None:
            limitations.append("environment_identity_unknown")
        elif not env_match:
            limitations.append("environment_mismatch")
        if selection_match is None:
            limitations.append("selection_identity_unknown")
        elif not selection_match:
            limitations.append("selection_changed")
        completeness = {
            "baseline_timed_out": baseline.timed_out,
            "current_timed_out": current.timed_out,
            "baseline_complete": baseline.timed_out is False,
            "current_complete": current.timed_out is False,
        }
        if baseline.timed_out is not False or current.timed_out is not False:
            limitations.append("run_completeness_unknown_or_partial")
        scope_complete = (
            env_match is True
            and selection_match is True
            and baseline.timed_out is False
            and current.timed_out is False
        )

        left, right = _index(baseline.results), _index(current.results)
        items: list[dict[str, Any]] = []
        consumed_right: set[int] = set()
        categories = Counter()
        latency_groups: dict[
            tuple[Any, ...], tuple[list[CaseResult], list[CaseResult]]
        ] = {}
        for key in sorted(left, key=repr):
            left_rows = left[key]
            right_rows = right.get(key, [])
            pairs: list[
                tuple[
                    tuple[int, CaseResult] | None,
                    tuple[int, CaseResult] | None,
                    bool,
                    list[str],
                ]
            ] = []
            paired_right: set[int] = set()
            if not right_rows:
                pairs.extend(
                    (row, None, False, ["missing_current_counterpart"])
                    for row in left_rows
                )
            else:
                left_plain = [x for x in left_rows if x[1].row_index is None]
                right_plain = [x for x in right_rows if x[1].row_index is None]
                left_param = [x for x in left_rows if x[1].row_index is not None]
                right_param = [x for x in right_rows if x[1].row_index is not None]
                if len(left_plain) == len(right_plain) == 1:
                    pairs.append((left_plain[0], right_plain[0], True, []))
                    paired_right.add(right_plain[0][0])
                else:
                    pairs.extend(
                        (row, None, False, ["ambiguous_test_identity"])
                        for row in left_plain
                    )
                    pairs.extend(
                        (None, row, False, ["ambiguous_test_identity"])
                        for row in right_plain
                    )
                    paired_right.update(row[0] for row in right_plain)
                if left_param or right_param:
                    by_l: dict[str, list[tuple[int, CaseResult]]] = defaultdict(list)
                    by_r: dict[str, list[tuple[int, CaseResult]]] = defaultdict(list)
                    for row in left_param:
                        if row[1].parameter_fingerprint:
                            by_l[row[1].parameter_fingerprint].append(row)
                    for row in right_param:
                        if row[1].parameter_fingerprint:
                            by_r[row[1].parameter_fingerprint].append(row)
                    used_l: set[int] = set()
                    used_r: set[int] = set()
                    consumed_l: set[int] = set()
                    consumed_r: set[int] = set()
                    for fp in sorted(set(by_l) | set(by_r)):
                        ls, rs = by_l.get(fp, []), by_r.get(fp, [])
                        if len(ls) == len(rs) == 1:
                            pairs.append((ls[0], rs[0], True, []))
                            used_l.add(ls[0][0])
                            used_r.add(rs[0][0])
                            consumed_l.add(ls[0][0])
                            consumed_r.add(rs[0][0])
                            paired_right.add(rs[0][0])
                        elif len(ls) > 1 or len(rs) > 1:
                            for row in ls:
                                pairs.append(
                                    (
                                        row,
                                        None,
                                        False,
                                        ["ambiguous_parameter_fingerprint"],
                                    )
                                )
                                used_l.add(row[0])
                                consumed_l.add(row[0])
                            for row in rs:
                                pairs.append(
                                    (
                                        None,
                                        row,
                                        False,
                                        ["ambiguous_parameter_fingerprint"],
                                    )
                                )
                                paired_right.add(row[0])
                                used_r.add(row[0])
                                consumed_r.add(row[0])
                        else:
                            # A unique fingerprint on only one side is a missing counterpart.
                            for row in ls:
                                pairs.append(
                                    (row, None, False, ["missing_current_counterpart"])
                                )
                                used_l.add(row[0])
                                consumed_l.add(row[0])
                            for row in rs:
                                pairs.append(
                                    (None, row, False, ["missing_baseline_counterpart"])
                                )
                                paired_right.add(row[0])
                                used_r.add(row[0])
                                consumed_r.add(row[0])
                    legacy_l = [
                        x
                        for x in left_param
                        if x[0] not in consumed_l and x[1].parameter_fingerprint is None
                    ]
                    legacy_r = [
                        x
                        for x in right_param
                        if x[0] not in consumed_r and x[1].parameter_fingerprint is None
                    ]
                    lrows, rrows = defaultdict(list), defaultdict(list)
                    for row in legacy_l:
                        lrows[row[1].row_index].append(row)
                    for row in legacy_r:
                        rrows[row[1].row_index].append(row)
                    for row_index in set(lrows) & set(rrows):
                        if len(lrows[row_index]) == len(rrows[row_index]) == 1:
                            pairs.append(
                                (
                                    lrows[row_index][0],
                                    rrows[row_index][0],
                                    False,
                                    ["legacy_row_identity_unverified"],
                                )
                            )
                            paired_right.add(rrows[row_index][0][0])
                            used_l.add(lrows[row_index][0][0])
                            used_r.add(rrows[row_index][0][0])
                    for row in left_param:
                        if row[0] not in used_l:
                            pairs.append(
                                (row, None, False, ["parameter_identity_incomplete"])
                            )
                    for row in right_param:
                        if row[0] not in used_r:
                            pairs.append(
                                (None, row, False, ["parameter_identity_incomplete"])
                            )
                            paired_right.add(row[0])

            for base_row, curr_row, row_confident, reasons in pairs:
                base = base_row[1] if base_row else None
                curr = curr_row[1] if curr_row else None
                if curr_row:
                    consumed_right.add(curr_row[0])
                before = _outcome(base) if base else None
                after = _outcome(curr) if curr else None
                transition = f"{before or 'absent'}->{after or 'absent'}"
                category = "incomparable"
                observed = transition
                if base is None or curr is None:
                    if scope_complete and reasons in (
                        ["missing_current_counterpart"],
                        ["missing_baseline_counterpart"],
                    ):
                        category = "added" if base is None else "removed"
                        reasons = [
                            "current_only_observed_case"
                            if base is None
                            else "baseline_only_observed_case"
                        ]
                    else:
                        reasons.append(
                            "run_scope_does_not_establish_addition_or_removal"
                        )
                elif not row_confident:
                    category = "incomparable"
                elif (
                    base.source_fingerprint is None
                    or curr.source_fingerprint is None
                    or _safe_source_ref(base.source_ref) is None
                    or _safe_source_ref(curr.source_ref) is None
                ):
                    reasons.append("definition_provenance_missing")
                elif base.source_fingerprint != curr.source_fingerprint:
                    category = "definition_changed"
                elif env_match is not True:
                    reasons.append("environment_not_comparable")
                elif not _origin(base.url) or not _origin(curr.url):
                    reasons.append("request_origin_unknown")
                elif _origin(base.url) != _origin(curr.url):
                    reasons.append("request_origin_mismatch")
                elif before == after == "verified_pass":
                    category = "unchanged"
                elif before == "verified_pass" and after == "assertion_failure":
                    category = "regression"
                    reasons.append("assertion_regression")
                elif before == "assertion_failure" and after == "verified_pass":
                    category = "improvement"
                    reasons.append("assertion_improvement")
                elif before == "verified_pass" and after in {
                    "execution_error",
                    "cleanup_failure",
                }:
                    observed = "verified_pass->execution_breakage"
                    reasons.append("execution_breakage_not_assertion_regression")
                elif before == after and before in {
                    "assertion_failure",
                    "execution_error",
                    "cleanup_failure",
                    "evaluation_error",
                }:
                    category = "unchanged"
                elif before == after and before in {"unverified_pass"}:
                    reasons.append("verification_unconfirmed")
                elif before in {"blocked", "skipped", "unknown"} or after in {
                    "blocked",
                    "skipped",
                    "unknown",
                }:
                    reasons.append("blocked_skipped_or_unknown_transition")
                else:
                    reasons.append("outcomes_not_comparable")
                factual_latency = _latency(
                    base, curr, env_match is True and row_confident
                )
                if (
                    factual_latency is not None
                    and base is not None
                    and curr is not None
                ):
                    latency_key = (
                        key,
                        base.source_fingerprint,
                        baseline.environment_fingerprint,
                        _origin(base.url),
                        base.method.upper(),
                        base.status_code,
                    )
                    base_group, current_group = latency_groups.setdefault(
                        latency_key, ([], [])
                    )
                    base_group.append(_latency_case(base))
                    current_group.append(_latency_case(curr))
                categories[category] += 1
                items.append(
                    {
                        "identity": {
                            "test_name": (base or curr).test_name,
                            "module": (base or curr).module,
                            "source_ref": _safe_source_ref((base or curr).source_ref),
                            "row_index_baseline": base.row_index if base else None,
                            "row_index_current": curr.row_index if curr else None,
                        },
                        "baseline": _case_public(
                            base, base_row[0] if base_row else None
                        ),
                        "current": _case_public(
                            curr, curr_row[0] if curr_row else None
                        ),
                        "category": category,
                        "observed_transition": observed,
                        "reason_codes": sorted(set(reasons)),
                        "latency": factual_latency,
                        "navigation": {
                            "baseline": _navigation(baseline.run_id, base_row, base),
                            "current": _navigation(current.run_id, curr_row, curr),
                        },
                    }
                )
        for index, case in enumerate(current.results):
            if index not in consumed_right:
                category = (
                    "added"
                    if scope_complete and _identity(case) not in left
                    else "incomparable"
                )
                categories[category] += 1
                items.append(
                    {
                        "identity": {
                            "test_name": case.test_name,
                            "module": case.module,
                            "source_ref": _safe_source_ref(case.source_ref),
                            "row_index_current": case.row_index,
                        },
                        "baseline": None,
                        "current": _case_public(case, index),
                        "category": category,
                        "observed_transition": f"absent->{_outcome(case)}",
                        "reason_codes": ["current_only_observed_case"]
                        if category == "added"
                        else ["ambiguous_or_unmatched_current_occurrence"],
                        "latency": None,
                        "navigation": {
                            "baseline": None,
                            "current": _navigation(current.run_id, (index, case), case),
                        },
                    }
                )
        items.sort(
            key=lambda x: (
                x["identity"].get("test_name", "").casefold(),
                x["identity"].get("module", "").casefold(),
                x["identity"].get("source_ref") or "",
                x["identity"].get("row_index_baseline", -1)
                if x["identity"].get("row_index_baseline") is not None
                else -1,
                x["identity"].get("row_index_current", -1)
                if x["identity"].get("row_index_current") is not None
                else -1,
            )
        )
        latency_groups_report = []
        latency_group_total = len(latency_groups)
        statistical_regressions = 0
        insufficient_data_groups = 0
        analyzer = LatencyDriftAnalyzer()
        for identity, (base_group, current_group) in sorted(
            latency_groups.items(), key=lambda item: repr(item[0])
        ):
            report = analyzer.compare_case_samples(
                base_group,
                current_group,
                baseline.run_id,
                current.run_id,
                baseline.environment_name,
                current.environment_name,
                grouping_keys=(
                    ["matched-test"] * len(base_group),
                    ["matched-test"] * len(current_group),
                ),
            )
            raw_report = report.to_dict()
            statistical_regressions += report.regressions_count
            insufficient_data_groups += int(report.insufficient_data_count > 0)
            safe_analysis = {
                "summary_metrics": raw_report["summary_metrics"],
                "comparisons": [
                    {
                        "method": comparison.method,
                        "sample_counts": {
                            "baseline": comparison.baseline_samples,
                            "current": comparison.current_samples,
                        },
                        "metrics": {
                            "baseline_median_ms": comparison.baseline_median_ms,
                            "current_median_ms": comparison.current_median_ms,
                            "baseline_p95_ms": comparison.baseline_p95_ms,
                            "current_p95_ms": comparison.current_p95_ms,
                            "abs_change_ms": comparison.abs_change_ms,
                            "rel_change_pct": comparison.rel_change_pct,
                        },
                        "verdict": comparison.verdict.value,
                        "confidence": comparison.confidence,
                    }
                    for comparison in report.comparisons
                ],
            }
            if len(latency_groups_report) < 1000:
                test_identity = identity[0]
                latency_groups_report.append(
                    {
                        "identity": {
                            "test_name": test_identity[0],
                            "module": test_identity[1],
                            "source_ref": _safe_source_ref(test_identity[2]),
                        },
                        "analysis": safe_analysis,
                    }
                )
        return {
            "context": {
                "environment_match": env_match,
                "selection_match": selection_match,
                "run_completeness": completeness,
                "definition_provenance": "available_or_item_scoped",
                "row_identity_confidence": "mixed",
                "origin_compatibility": "item_scoped",
                "secret_values_excluded": True,
                "limitations": sorted(set(limitations)),
            },
            "summary": {
                name: categories.get(name, 0)
                for name in (
                    "regression",
                    "improvement",
                    "unchanged",
                    "definition_changed",
                    "added",
                    "removed",
                    "incomparable",
                )
            },
            "items": items[:1000],
            "total_items": len(items),
            "truncated": len(items) > 1000,
            "latency_drift": {
                "groups": latency_groups_report,
                "total_groups": latency_group_total,
                "truncated": latency_group_total > 1000,
                "statistical_regressions": statistical_regressions,
                "insufficient_data_groups": insufficient_data_groups,
            },
        }


def _case_public(case: CaseResult | None, index: int | None) -> dict[str, Any] | None:
    if case is None:
        return None
    evidence = case_evidence(case)
    return {
        "case_index": index,
        "status": evidence["status"],
        "verified": evidence["verified"],
        "assertion_passed": evidence["assertion_passed"],
        "assertion_evaluation_error": evidence["assertion_evaluation_error"],
        "dispatch_attempted": evidence["dispatch_attempted"],
        "policy_blocked": evidence["policy_blocked"],
        "status_code": evidence["status_code"],
        "elapsed_ms": case.elapsed_ms
        if isinstance(case.elapsed_ms, (int, float))
        and math.isfinite(case.elapsed_ms)
        and case.elapsed_ms >= 0
        else None,
        "outcome": evidence["outcome"],
        "source_ref": _safe_source_ref(case.source_ref),
    }


def _navigation(
    run_id: str, row: tuple[int, CaseResult] | None, case: CaseResult | None
) -> dict[str, Any] | None:
    if row is None or case is None:
        return None
    query = f"case_index={row[0]}"
    if case.row_index is not None:
        query += f"&row_index={case.row_index}"
    return {
        "run_id": run_id,
        "case_index": row[0],
        "row_index": case.row_index,
        "source_resolution_path": f"/api/runs/{run_id}/cases/definition?{query}",
    }


def _latency(
    base: CaseResult | None, curr: CaseResult | None, compatible: bool
) -> dict[str, Any] | None:
    if base is None or curr is None or not compatible:
        return None
    a, b = base.elapsed_ms, curr.elapsed_ms
    if (
        not isinstance(a, (int, float))
        or not math.isfinite(a)
        or not isinstance(b, (int, float))
        or not math.isfinite(b)
    ):
        return None
    if (
        a < 0
        or b < 0
        or base.source_fingerprint is None
        or base.source_fingerprint != curr.source_fingerprint
        or _origin(base.url) != _origin(curr.url)
        or not _origin(base.url)
        or base.method.upper() != curr.method.upper()
        or base.status_code != curr.status_code
        or _outcome(base) != "verified_pass"
        or _outcome(curr) != "verified_pass"
    ):
        return None
    delta = b - a
    relative = None if a == 0 else delta / a * 100.0
    if not math.isfinite(delta) or (
        relative is not None and not math.isfinite(relative)
    ):
        return None
    return {
        "baseline_ms": a,
        "current_ms": b,
        "delta_ms": delta,
        "relative_change_pct": relative,
    }


def _origin(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
        if not parsed.scheme or not parsed.hostname:
            return ""
        scheme = parsed.scheme.casefold()
        port = parsed.port
        if port == (443 if scheme == "https" else 80 if scheme == "http" else None):
            port = None
        return f"{scheme}://{parsed.hostname.casefold()}" + (f":{port}" if port else "")
    except ValueError:
        return ""


def _latency_case(case: CaseResult) -> CaseResult:
    from dataclasses import replace
    from urllib.parse import urlsplit

    parsed = urlsplit(case.url)
    return replace(case, url=f"{parsed.scheme}://{parsed.netloc}{parsed.path}")


def _safe_source_ref(value: str | None) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or "\\" in value
        or "\x00" in value
        or ":" in value.split("/", 1)[0]
    ):
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return None
    return path.as_posix()
