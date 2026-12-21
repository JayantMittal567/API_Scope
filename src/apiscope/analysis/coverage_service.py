"""Offline operation coverage against one current workspace OpenAPI document."""

from __future__ import annotations

import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from apiscope.analysis.path_normalizer import (
    _spec_path_specificity,
    compile_spec_path_regex,
    extract_url_path,
)
from apiscope.analysis.run_metrics import case_evidence
from apiscope.core.results import RunResult
from apiscope.definitions.collection import validate_safe_path

_MAX_CASES = 10_000
_MAX_SPEC_BYTES = 5 * 1024 * 1024
_MAX_SPEC_NODES = 40_000
_MAX_SPEC_DEPTH = 50
_MAX_OPERATIONS = 2_000
_MAX_REF_EXPANSION_WORK = 10_000
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_OPS = (
    "attempted",
    "completed",
    "attempted_no_response",
    "passed",
    "assertion_verified_passed",
    "unverified_passed",
    "unverified_failure",
    "extraction_failed",
    "pre_dispatch_error",
    "assertion_failed",
    "evaluation_error",
    "execution_error_cleanup_failed",
    "blocked",
    "skipped",
    "unknown_evidence",
    "mixed_outcome",
)
_ROLLUPS = (
    "failed_or_error",
    "mixed_partial",
    "passed_verified",
    "passed_unverified",
    "attempted_no_response",
    "blocked_only",
    "skipped_only",
    "unknown_or_partial",
    "no_mapped_cases",
)


def match_operation(
    method: str, url: str, operations: list[tuple[str, str]]
) -> tuple[str, tuple[str, str] | None]:
    method = str(method or "").upper()
    path = extract_url_path(url)
    method_candidates = [
        (m, p)
        for m, p in operations
        if m == method and (p == path or compile_spec_path_regex(p).fullmatch(path))
    ]
    if not method_candidates:
        if any(
            p == path or compile_spec_path_regex(p).fullmatch(path)
            for _, p in operations
        ):
            return "method_not_documented", None
        return "undocumented", None
    exact = [
        item for item in method_candidates if "{" not in item[1] and item[1] == path
    ]
    if exact:
        return ("matched", exact[0]) if len(exact) == 1 else ("ambiguous", None)
    best = max(_spec_path_specificity(item[1]) for item in method_candidates)
    winners = [
        item for item in method_candidates if _spec_path_specificity(item[1]) == best
    ]
    return ("matched", winners[0]) if len(winners) == 1 else ("ambiguous", None)


def _compile_operations(operations: list[tuple[str, str]]):
    return [
        (method, path, compile_spec_path_regex(path), _spec_path_specificity(path))
        for method, path in operations
    ]


def _match_compiled(method: str, url: str, compiled):
    method = str(method or "").upper()
    path = extract_url_path(url)
    matching = [
        (m, p, specificity)
        for m, p, regex, specificity in compiled
        if p == path or regex.fullmatch(path)
    ]
    method_matches = [
        (m, p, specificity) for m, p, specificity in matching if m == method
    ]
    if not method_matches:
        return ("method_not_documented", None) if matching else ("undocumented", None)
    exact = [(m, p) for m, p, _ in method_matches if "{" not in p and p == path]
    if exact:
        return ("matched", exact[0]) if len(exact) == 1 else ("ambiguous", None)
    best = max(x[2] for x in method_matches)
    winners = [(m, p) for m, p, score in method_matches if score == best]
    return ("matched", winners[0]) if len(winners) == 1 else ("ambiguous", None)


def _extract_operations(
    document: Any, *, expansion_work_limit: int = _MAX_REF_EXPANSION_WORK
) -> list[tuple[str, str]]:
    """Extract Path Item operations without expanding unrelated schemas."""
    if not isinstance(document, dict):
        raise ValueError("invalid OpenAPI document")
    version = document.get("openapi")
    info = document.get("info")
    paths = document.get("paths")
    if (
        not isinstance(version, str)
        or not version.startswith(("3.0", "3.1"))
        or not isinstance(info, dict)
        or not str(info.get("title", "")).strip()
        or not str(info.get("version", "")).strip()
        or not isinstance(paths, dict)
        or not paths
    ):
        raise ValueError("invalid OpenAPI document")

    work = 0

    def resolve_path_item(item: Any, active: frozenset[str]) -> dict[str, Any]:
        nonlocal work
        if not isinstance(item, dict):
            raise ValueError("invalid OpenAPI Path Item")
        ref = item.get("$ref")
        if ref is None:
            return item
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in active:
            raise ValueError("unsupported or cyclic Path Item reference")
        tokens = ref[2:].split("/")
        work += 1 + len(tokens)
        if work > expansion_work_limit:
            raise ValueError("OpenAPI reference expansion budget exceeded")
        target: Any = document
        for token in tokens:
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and token in target:
                target = target[token]
            elif (
                isinstance(target, list)
                and token.isdigit()
                and int(token) < len(target)
            ):
                target = target[int(token)]
            else:
                raise ValueError("unresolvable Path Item reference")
        resolved = resolve_path_item(target, active | {ref})
        return {**resolved, **{k: v for k, v in item.items() if k != "$ref"}}

    operations = []
    for route, raw_item in paths.items():
        if not isinstance(route, str) or not route.startswith("/"):
            raise ValueError("invalid OpenAPI route")
        item = resolve_path_item(raw_item, frozenset())
        for method, operation in item.items():
            normalized = str(method).upper()
            if normalized not in _METHODS:
                continue
            if not isinstance(operation, dict):
                raise ValueError("invalid documented OpenAPI operation")
            operations.append((normalized, extract_url_path(route)))
    return operations


class CoverageAnalysisService:
    def __init__(self, workspace_root: Path):
        self.root = workspace_root.resolve()

    def analyze(
        self,
        run: RunResult,
        spec_path: str | None = None,
        module: str | None = None,
        mutation_reports: list[Any] | None = None,
        mutation_truncated: bool = False,
    ) -> dict[str, Any]:
        if len(run.results) > _MAX_CASES:
            raise ValueError("analysis_limit_exceeded")
        module = module.strip() if isinstance(module, str) else None
        module = module or None
        base = {
            "run_id": run.run_id,
            "spec_path": spec_path,
            "spec_context": "current_workspace_spec",
            "spec_status": "unavailable",
            "coverage_status": "unavailable",
            "limitations": [],
            "module_filter": module,
            "multi_origin_detected": False,
            "summary": {
                "documented_operations": None,
                "untested_operations": None,
                "presence_scope": "observed_run_scope",
                "rollup_scope": "documented_operation_scope",
                "rollups_available": True,
                "presence_counts": dict.fromkeys(_OPS, 0),
                "rollup_counts": dict.fromkeys(_ROLLUPS),
                "rates": dict.fromkeys(
                    (
                        "attempted",
                        "completed",
                        "passed_presence",
                        "assertion_verified_presence",
                        "verified_of_attempted",
                    )
                ),
                "safety_breakdown": {
                    "read_only": 0,
                    "mutating": 0,
                    "destructive": 0,
                    "unknown": 0,
                },
            },
            "operations": [],
            "unmapped_requests": [],
            "mutation_evidence": _mutation_evidence(
                mutation_reports or [], mutation_truncated
            ),
            "truncated": {"operations": False, "unmapped_requests": False},
        }
        if not spec_path:
            base["limitations"] = ["spec_not_provided", "spec_not_bound_to_run_history"]
            return base
        pure = Path(spec_path)
        if (
            pure.is_absolute()
            or "\\" in spec_path
            or ":" in spec_path
            or ".." in spec_path.split("/")
            or urllib.parse.urlsplit(spec_path).scheme
            or spec_path.startswith("//")
        ):
            raise ValueError("invalid_workspace_reference")
        try:
            path = validate_safe_path(self.root, spec_path)
        except Exception:
            raise ValueError("invalid_workspace_reference") from None
        try:
            if (
                path.suffix.casefold() not in {".yaml", ".yml", ".json"}
                or not path.is_file()
            ):
                raise ValueError
            with path.open("rb") as stream:
                raw = stream.read(_MAX_SPEC_BYTES + 1)
            if len(raw) > _MAX_SPEC_BYTES:
                raise ValueError
            _check_spec_structure(raw)
            text = raw.decode("utf-8-sig")
            # Parse precisely the bounded bytes already read above.
            spec_obj = yaml.safe_load(text)
            operations = sorted(set(_extract_operations(spec_obj)))
        except Exception:
            base["spec_status"] = "invalid_or_missing"
            base["limitations"] = [
                "spec_invalid_or_missing",
                "spec_not_bound_to_run_history",
            ]
            return base
        if len(operations) > _MAX_OPERATIONS:
            raise ValueError("analysis_limit_exceeded")
        compiled_operations = _compile_operations(operations)
        base["spec_status"] = "empty" if not operations else "valid"
        base["limitations"] = ["spec_not_bound_to_run_history"]
        if not operations:
            base["coverage_status"] = "empty_spec"
            base["summary"]["documented_operations"] = 0
            base["summary"]["rollup_counts"] = dict.fromkeys(_ROLLUPS, 0)
            return base

        selected = [
            (index, case)
            for index, case in enumerate(run.results)
            if module is None or case.module.strip().casefold() == module.casefold()
        ]
        selected_indexes = {id(case): index for index, case in selected}
        origins = {_origin(case.url) for _, case in selected}
        multi = len(origins) > 1 or "" in origins
        base["multi_origin_detected"] = multi
        if multi:
            base["limitations"].append("multiple_unmapped_deployment_origins")
        if module:
            base["limitations"].append("module_filter_has_no_spec_denominator_mapping")
            base["summary"]["presence_scope"] = "filtered_observed_module_scope"
            base["summary"]["rollup_scope"] = "unavailable_filtered_scope"
            base["summary"]["rollups_available"] = False
        mapped: dict[tuple[str, str], list[tuple[Any, dict[str, Any], str]]] = (
            defaultdict(list)
        )
        unmapped = []
        uncertain = False
        ambiguous = False
        for index, case in selected:
            evidence = case_evidence(case)
            uncertain |= evidence["uncertain_dispatch"] or (
                evidence["dispatch_attempted"] is True
                and evidence["status_code"] is None
                and evidence["outcome"] == "unknown"
            )
            match, operation = _match_compiled(
                case.method, case.url, compiled_operations
            )
            if match != "matched" or operation is None:
                unmapped.append(
                    {
                        "case_index": index,
                        "test_name": case.test_name,
                        "module": case.module,
                        "method": case.method,
                        "match_status": match,
                        "source_ref": _safe_source_ref(case.source_ref),
                        "row_index": case.row_index,
                    }
                )
                ambiguous |= match == "ambiguous"
                continue
            mapped[operation].append((case, evidence, _origin(case.url)))
        if ambiguous:
            base["limitations"].append("ambiguous_operation_match")
        if uncertain:
            base["limitations"].append("unknown_dispatch_evidence")
        if run.timed_out is not False:
            base["limitations"].append("run_incomplete_or_timeout_unknown")
        base["summary"]["documented_operations"] = len(operations)
        presence = {name: set() for name in _OPS}
        rollups = dict.fromkeys(_ROLLUPS, 0)
        details = []
        safety = base["summary"]["safety_breakdown"]
        for method, template in operations:
            entries = mapped.get((method, template), [])
            outs = [item[1]["outcome"] for item in entries]
            by_origin: dict[str, list[str]] = defaultdict(list)
            for _, evidence, origin in entries:
                by_origin[origin or "unknown"].append(evidence["outcome"])
            for origin_outcomes in by_origin.values():
                if len(set(origin_outcomes)) > 1:
                    presence["mixed_outcome"].add((method, template))
            for case, evidence, _ in entries:
                key = (method, template)
                if evidence["attempted"]:
                    presence["attempted"].add(key)
                if evidence["completed"]:
                    presence["completed"].add(key)
                if evidence["attempted"] and not evidence["completed"]:
                    presence["attempted_no_response"].add(key)
                outcome = evidence["outcome"]
                map_name = {
                    "verified_pass": "passed",
                    "unverified_pass": "passed",
                    "unverified_failure": "unverified_failure",
                    "extraction_failure": "extraction_failed",
                    "pre_dispatch_error": "pre_dispatch_error",
                    "assertion_failure": "assertion_failed",
                    "evaluation_error": "evaluation_error",
                    "execution_error": "execution_error_cleanup_failed",
                    "cleanup_failure": "execution_error_cleanup_failed",
                    "blocked": "blocked",
                    "skipped": "skipped",
                    "unknown": "unknown_evidence",
                }.get(outcome)
                if map_name:
                    presence[map_name].add(key)
                if outcome == "verified_pass":
                    presence["assertion_verified_passed"].add(key)
                if outcome == "unverified_pass":
                    presence["unverified_passed"].add(key)
                if (
                    outcome == "blocked"
                    and getattr(case, "policy_blocked", None) is not True
                ):
                    presence["skipped"].add(key)
            if any(
                x in outs
                for x in (
                    "assertion_failure",
                    "unverified_failure",
                    "extraction_failure",
                    "pre_dispatch_error",
                    "evaluation_error",
                    "execution_error",
                    "cleanup_failure",
                )
            ):
                rollup = "failed_or_error"
            elif "verified_pass" in outs and any(x != "verified_pass" for x in outs):
                rollup = "mixed_partial"
            elif outs and all(x == "verified_pass" for x in outs):
                rollup = "passed_verified"
            elif "unverified_pass" in outs and all(
                x in {"unverified_pass"} for x in outs
            ):
                rollup = "passed_unverified"
            elif any(e["attempted"] and not e["completed"] for _, e, _ in entries):
                rollup = "attempted_no_response"
            elif outs and all(x == "blocked" for x in outs):
                rollup = "blocked_only"
            elif outs and all(x == "skipped" for x in outs):
                rollup = "skipped_only"
            elif not outs:
                rollup = "no_mapped_cases"
            else:
                rollup = "unknown_or_partial"
            rollups[rollup] += 1
            from apiscope.core.safety import ExecutionSafetyPolicy

            risk = (
                ExecutionSafetyPolicy.read_only()
                .classify_operation(method, template)
                .value.lower()
            )
            safety[
                "read_only"
                if risk == "read_only"
                else "mutating"
                if risk == "mutating"
                else "destructive"
                if risk == "destructive"
                else "unknown"
            ] += 1
            details.append(
                {
                    "method": method,
                    "route_template": template,
                    "rollup": rollup,
                    "presence": {
                        name: (method, template) in presence[name] for name in _OPS
                    },
                    "origins": sorted(by_origin),
                    "origin_outcomes": {
                        origin: dict(Counter(values))
                        for origin, values in sorted(by_origin.items())
                    },
                    "case_count": len(entries),
                    "case_references": [
                        {
                            "test_name": c.test_name,
                            "module": c.module,
                            "row_index": c.row_index,
                            "case_index": selected_indexes[id(c)],
                            "source_ref": _safe_source_ref(c.source_ref),
                        }
                        for c, _, _ in entries[:50]
                    ],
                    "case_references_truncated": len(entries) > 50,
                }
            )
        counts = {name: len(values) for name, values in presence.items()}
        global_assessable = not (
            module or multi or uncertain or ambiguous or run.timed_out is not False
        )
        attempted = counts["attempted"]
        passed = counts["passed"]
        verified = counts["assertion_verified_passed"]
        denom = len(operations)
        rates = {
            "attempted": _pct(attempted, denom) if global_assessable else None,
            "completed": _pct(counts["completed"], denom)
            if global_assessable
            else None,
            "passed_presence": _pct(passed, denom) if global_assessable else None,
            "assertion_verified_presence": _pct(verified, denom)
            if global_assessable
            else None,
            "verified_of_attempted": _pct(verified, attempted)
            if global_assessable
            else None,
        }
        base["summary"].update(
            {
                "presence_counts": counts,
                "rollup_counts": rollups,
                "rates": rates,
                "untested_operations": len(operations)
                - len(set().union(*presence.values()))
                if global_assessable
                else None,
            }
        )
        if module:
            base["summary"]["rollup_counts"] = dict.fromkeys(_ROLLUPS)
        # Keep scope rollups mutually exclusive; filtered observations are explicitly labeled.
        base["operations"] = details[:1000]
        base["unmapped_requests"] = unmapped[:1000]
        base["truncated"] = {
            "operations": len(details) > 1000,
            "unmapped_requests": len(unmapped) > 1000,
        }
        base["coverage_status"] = "partial" if base["limitations"] else "assessed"
        if module:
            base["coverage_status"] = "filtered_observed_scope"
        return base


def _origin(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        if not p.scheme or not p.hostname:
            return ""
        host = p.hostname.casefold()
        port = p.port
        scheme = p.scheme.casefold()
        if port == (443 if scheme == "https" else 80 if scheme == "http" else None):
            port = None
        return f"{scheme}://{host}" + (f":{port}" if port else "")
    except ValueError:
        return ""


def _check_spec_structure(raw: bytes) -> None:
    root = yaml.compose(raw, Loader=yaml.SafeLoader)
    stack = [(root, 0, frozenset())]
    count = 0
    while stack:
        node, depth, ancestors = stack.pop()
        if node is None:
            continue
        count += 1
        if count > _MAX_SPEC_NODES or depth > _MAX_SPEC_DEPTH or id(node) in ancestors:
            raise ValueError("spec structure exceeds analysis bounds")
        following = ancestors | {id(node)}
        children = getattr(node, "value", ())
        if isinstance(children, list):
            for child in children:
                if isinstance(child, tuple):
                    stack.extend((part, depth + 1, following) for part in child)
                else:
                    stack.append((child, depth + 1, following))


def _pct(n: int, d: int) -> float | None:
    return round(n * 100 / d, 2) if d else None


def _safe_source_ref(value: str | None) -> str | None:
    if not isinstance(value, str) or not value or "\\" in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return None
    return path.as_posix()


def _mutation_evidence(records: list[Any], truncated: bool) -> dict[str, Any]:
    result = []
    for record in records:
        if isinstance(record, dict):
            result.append(
                {
                    "report_id": record["report_id"],
                    "integrity_status": "corrupt",
                    "complete": None,
                    "oracle_kill_score": None,
                    "scored_count": None,
                    "killed_count": None,
                    "survived_count": None,
                    "excluded_count": None,
                    "target_navigation": None,
                }
            )
            continue
        report = record.report
        counts = report["outcome_counts"]
        excluded = counts.get("excluded", {})
        navigation = [
            {
                key: item[key]
                for key in (
                    "target_id",
                    "test_name",
                    "module",
                    "row_index",
                    "ordinal",
                    "source_ref",
                )
                if key in item
            }
            for item in (record.target_navigation or [])[:200]
        ]
        result.append(
            {
                "report_id": record.report_id,
                "integrity_status": "valid",
                "complete": record.complete,
                "state": "complete" if record.complete else "partial",
                "oracle_kill_score": record.oracle_kill_score,
                "scored_count": counts.get("killed", 0) + counts.get("survived", 0),
                "killed_count": counts.get("killed", 0),
                "survived_count": counts.get("survived", 0),
                "excluded_count": sum(excluded.values()),
                "partial_reasons": []
                if record.complete
                else [report.get("campaign_reason")],
                "target_navigation": navigation,
            }
        )
    return {"reports": result, "truncated": truncated}
