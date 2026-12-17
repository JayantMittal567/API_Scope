"""Data loaders, artifact inspectors, and metric calculators for ApiScope Web Dashboard.

Provides robust, offline-safe data access for Guided Workflow, Project Intelligence,
Test Planning & Review, Execution Previews, Trust Diagnostics, and Operation Coverage.

Loaders never synthesize metrics or findings. When no recorded run and no explicitly
configured artifact exists, they return an explicit, structured empty state so an
unexecuted workflow is never presented as successful.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.repositories import RunRepository
from apiscope.generators.openapi_importer import load_openapi_spec
from apiscope.orchestration.models import StageStatus, WorkflowStage
from apiscope.planning.models import ScenarioOrigin, TestPlan
from apiscope.trust.models import DiagnosticVerdict
from apiscope.web.security import sanitize_display_context, validate_artifact_filename

_READONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

STATE_NO_RUN = "no_run"
STATE_NO_FINDINGS = "no_findings"
STATE_FINDINGS = "findings"
STATE_HISTORY_UNAVAILABLE = "history_unavailable"

NO_RUN_MESSAGE = "No data yet — run an analysis first."
NO_FINDINGS_MESSAGE = "No findings recorded yet."
HISTORY_UNAVAILABLE_MESSAGE = (
    "Recorded run history is unavailable — it could not be read from the database."
)

_NEVER_ATTEMPTED_STATUSES = frozenset({CaseStatus.SKIPPED, CaseStatus.BLOCKED})
_ATTEMPTABLE_STATUSES = frozenset(
    {
        CaseStatus.PASSED,
        CaseStatus.FAILED,
        CaseStatus.ERROR,
        CaseStatus.CLEANUP_FAILED,
    }
)

_EVIDENCE_ATTEMPTED = "attempted"
_EVIDENCE_NOT_DISPATCHED = "not_dispatched"
_EVIDENCE_UNKNOWN = "unknown"

_PATH_PARAM_PATTERN = re.compile(r"\{[^{}]*\}")


def _is_stockpile_spec(cfg_spec_path: Path | None) -> bool:
    """Return True only when the user explicitly configured a StockPile spec."""
    return bool(
        cfg_spec_path is not None and cfg_spec_path.name.lower().startswith("stockpile")
    )


def _artifact_names(
    generic_name: str,
    stockpile_name: str,
    cfg_spec_path: Path | None,
) -> list[str]:
    """Order artifact candidates generic-first, allowing StockPile names only for
    an explicitly configured StockPile specification."""
    names = [generic_name]
    if _is_stockpile_spec(cfg_spec_path):
        names.append(stockpile_name)
    return names


def _first_existing_artifact(names: list[str], search_dirs: list[Path]) -> Path | None:
    """Return the first existing artifact among the ordered candidate names."""
    for name in names:
        found = find_artifact_path(name, search_dirs)
        if found is not None and found.is_file():
            return found
    return None


def resolve_planning_plan_path(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
) -> Path | None:
    """Resolve the active plan using the dashboard's normal artifact search order."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)
    return _first_existing_artifact(
        _artifact_names("test_plan.json", "stockpile_test_plan.json", cfg_spec_path),
        search_dirs,
    )


def _dispatch_evidence_state(case: CaseResult) -> str:
    """Classify the recorded dispatch evidence of a single case.

    A response status code proves a response was received, and the explicit executor
    marker proves whether the request reached the HTTP transport. A missing marker on
    an attemptable case is unknown evidence — never "not dispatched" — so it must not be
    reported as untested or blocked. A correlation ID is assigned before execution and
    is never dispatch evidence on its own.
    """
    if (
        case.status in _NEVER_ATTEMPTED_STATUSES
        or case.status not in _ATTEMPTABLE_STATUSES
    ):
        return _EVIDENCE_NOT_DISPATCHED
    if case.status_code is not None:
        return _EVIDENCE_ATTEMPTED
    marker = getattr(case, "dispatch_attempted", None)
    if marker is True:
        return _EVIDENCE_ATTEMPTED
    if marker is False:
        return _EVIDENCE_NOT_DISPATCHED
    return _EVIDENCE_UNKNOWN


def _normalize_case_path(url: str) -> str:
    """Return the normalized path component of a recorded case URL."""
    if not url:
        return ""
    path = urlsplit(url).path or ""
    if not path.startswith("/"):
        path = f"/{path}"
    if len(path) > 1:
        path = path.rstrip("/")
    return path


def _path_matcher(path_template: str) -> re.Pattern[str]:
    """Build a matcher for an OpenAPI path template such as ``/orders/{order_id}``."""
    parts: list[str] = []
    last_index = 0
    for match in _PATH_PARAM_PATTERN.finditer(path_template):
        parts.append(re.escape(path_template[last_index : match.start()]))
        parts.append(r"[^/]+")
        last_index = match.end()
    parts.append(re.escape(path_template[last_index:]))
    return re.compile("^" + "".join(parts) + "$")


class _OperationIndex:
    """Resolve recorded case results onto documented OpenAPI operations."""

    def __init__(self, documented_ops: list[tuple[str, str]]) -> None:
        self._exact: dict[tuple[str, str], tuple[str, str]] = {}
        self._templated: list[tuple[str, re.Pattern[str], tuple[str, str]]] = []
        for method, path in documented_ops:
            key = (method.upper(), path)
            self._exact[key] = key
            if "{" in path:
                self._templated.append((method.upper(), _path_matcher(path), key))

    def resolve(self, method: str, url: str) -> tuple[str, str] | None:
        """Return the documented operation key for a case, or None when unmapped."""
        method_upper = (method or "GET").upper()
        path = _normalize_case_path(url)
        exact = self._exact.get((method_upper, path))
        if exact is not None:
            return exact
        for pattern_method, pattern, key in self._templated:
            if pattern_method == method_upper and pattern.match(path):
                return key
        return None


def _coverage_pct(numerator: int, denominator: int) -> float | None:
    """Return a bounded coverage percentage, or None when not assessable."""
    if denominator <= 0:
        return None
    return round(min(100.0, (numerator / denominator) * 100), 1)


def _resolve_state(has_run: bool, has_artifact: bool, item_count: int) -> str:
    """Classify dashboard content as no run, real run without findings, or findings."""
    if item_count > 0:
        return STATE_FINDINGS
    if has_run or has_artifact:
        return STATE_NO_FINDINGS
    return STATE_NO_RUN


def _empty_message(
    state: str,
    no_run_message: str = NO_RUN_MESSAGE,
    no_findings_message: str = NO_FINDINGS_MESSAGE,
) -> str:
    """Return the truthful message that matches the resolved data state."""
    if state == STATE_HISTORY_UNAVAILABLE:
        return HISTORY_UNAVAILABLE_MESSAGE
    if state == STATE_NO_RUN:
        return no_run_message
    if state == STATE_NO_FINDINGS:
        return no_findings_message
    return ""


def find_artifact_path(
    filename: str,
    search_dirs: list[Path | None],
) -> Path | None:
    """Safely locate an artifact file across allowed search directories.

    Blocks any path traversal attempts. Returns the first existing match or None.
    """
    try:
        validate_artifact_filename(filename)
    except Exception:
        return None

    for search_dir in search_dirs:
        if search_dir is None:
            continue
        candidate = (search_dir / filename).resolve()
        # Verify the candidate resolves within search_dir
        try:
            resolved_base = search_dir.resolve()
            candidate.relative_to(resolved_base)
            if candidate.is_file():
                return candidate
        except (ValueError, RuntimeError):
            continue
    return None


def _get_search_directories(
    cfg_output_dir: Path | None,
    cfg_base_dir: Path,
    cfg_spec_path: Path | None,
) -> list[Path]:
    """Assemble prioritized search directories for artifact loading.

    Only explicitly configured locations are searched: the configured output
    directory, the directory of the configured specification, and the application's
    own ``.apiscope`` artifact directories.
    """
    dirs: list[Path] = []
    if cfg_output_dir and cfg_output_dir.exists():
        dirs.append(cfg_output_dir)

    if cfg_spec_path and cfg_spec_path.parent.exists():
        dirs.append(cfg_spec_path.parent)

    dot_apiscope = cfg_base_dir / ".apiscope"
    if dot_apiscope.exists() and dot_apiscope not in dirs:
        dirs.append(dot_apiscope)

    reports_dir = dot_apiscope / "reports"
    if reports_dir.exists() and reports_dir not in dirs:
        dirs.append(reports_dir)

    return dirs


# ---------------------------------------------------------------------------
# 1. Overview Data Loader
# ---------------------------------------------------------------------------


def get_overview_data(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
    repo: RunRepository,
    target_origin: str | None = None,
    environment_name: str = "test",
) -> dict[str, Any]:
    """Compile landing overview metrics, operation coverage, and recent runs."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)

    # 1. Inspect recent runs from SQLite
    runs: list[dict[str, Any]] = []
    run_history_available = True
    try:
        runs = repo.list_runs(limit=10)
    except Exception:
        # A failed history read is not an empty history; it must never be presented
        # as "no runs recorded" with fabricated zero coverage.
        runs = []
        run_history_available = False

    latest_run = runs[0] if runs else None
    has_run = bool(runs)

    # 2. Documented operations come only from the explicitly configured spec
    documented_ops: list[tuple[str, str]] = []
    project_name = "ApiScope Project"
    api_version = "v1"
    has_spec = False

    if cfg_spec_path is not None and cfg_spec_path.is_file():
        try:
            spec = load_openapi_spec(cfg_spec_path)
            project_name = spec.title or project_name
            api_version = spec.version or api_version
            documented_ops = [(ep.method.upper(), ep.path) for ep in spec.endpoints]
            has_spec = True
        except Exception:
            documented_ops = []

    total_documented = len(documented_ops)
    readonly_total = sum(
        1 for method, _ in documented_ops if method in _READONLY_METHODS
    )
    mutation_total = total_documented - readonly_total
    operation_index = _OperationIndex(documented_ops) if has_spec else None

    # 3. Operation-level evidence from the latest recorded run only
    attempted_keys: set[tuple[str, str]] = set()
    failed_attempted_keys: set[tuple[str, str]] = set()
    blocked_keys: set[tuple[str, str]] = set()
    unknown_keys: set[tuple[str, str]] = set()
    unmapped_attempted_ops = 0
    evidence_available = run_history_available

    if runs:
        latest_id = (
            runs[0].get("run_id")
            if isinstance(runs[0], dict)
            else getattr(runs[0], "run_id", None)
        )
        full_run: RunResult | None = None
        if not latest_id:
            evidence_available = False
        else:
            try:
                full_run = repo.get_run(latest_id)
            except Exception:
                full_run = None
            if full_run is None:
                # A recorded run whose persisted evidence cannot be retrieved must
                # never be presented as measured zero coverage.
                evidence_available = False

        for case in full_run.results if full_run else []:
            method = (case.method or "GET").upper()
            evidence_state = _dispatch_evidence_state(case)
            if operation_index is not None:
                key = operation_index.resolve(method, case.url)
                if key is None:
                    if evidence_state == _EVIDENCE_ATTEMPTED:
                        unmapped_attempted_ops += 1
                    continue
            else:
                key = (method, _normalize_case_path(case.url))

            if evidence_state == _EVIDENCE_ATTEMPTED:
                attempted_keys.add(key)
                if case.status is not CaseStatus.PASSED:
                    failed_attempted_keys.add(key)
            elif evidence_state == _EVIDENCE_UNKNOWN:
                unknown_keys.add(key)
            elif case.status is CaseStatus.BLOCKED:
                blocked_keys.add(key)

    unknown_only_keys = unknown_keys - attempted_keys
    blocked_only_keys = blocked_keys - attempted_keys - unknown_only_keys
    passed_keys = attempted_keys - failed_attempted_keys
    documented_set = set(documented_ops)
    unknown_dispatch_ops = len(unknown_only_keys & documented_set)
    dispatch_evidence_complete = unknown_dispatch_ops == 0
    coverage_assessed = has_spec and evidence_available and dispatch_evidence_complete

    if coverage_assessed:
        attempted_documented = attempted_keys & documented_set
        blocked_documented = blocked_only_keys & documented_set
        untested_documented = documented_set - attempted_documented - blocked_documented

        attempted_ops = len(attempted_documented)
        blocked_ops = len(blocked_documented)
        untested_ops: int | None = len(untested_documented)
        passed_ops = len(passed_keys & documented_set)
        failed_ops = len(failed_attempted_keys & documented_set)
        attempted_readonly_ops = sum(
            1 for method, _ in attempted_documented if method in _READONLY_METHODS
        )
        attempted_mutation_ops = attempted_ops - attempted_readonly_ops
        readonly_pct = _coverage_pct(attempted_readonly_ops, readonly_total)
        mutation_pct = _coverage_pct(attempted_mutation_ops, mutation_total)
        overall_pct = _coverage_pct(attempted_ops, total_documented)
    elif not evidence_available or not dispatch_evidence_complete:
        # Execution evidence is unavailable or unknown, so no operation count may be
        # asserted as measured coverage.
        attempted_ops = None
        blocked_ops = None
        untested_ops = None
        passed_ops = None
        failed_ops = None
        attempted_readonly_ops = None
        attempted_mutation_ops = None
        readonly_pct = None
        mutation_pct = None
        overall_pct = None
        unmapped_attempted_ops = 0
    else:
        attempted_ops = len(attempted_keys)
        blocked_ops = len(blocked_only_keys)
        untested_ops = None
        passed_ops = len(passed_keys)
        failed_ops = len(failed_attempted_keys)
        attempted_readonly_ops = sum(
            1 for method, _ in attempted_keys if method in _READONLY_METHODS
        )
        attempted_mutation_ops = attempted_ops - attempted_readonly_ops
        readonly_pct = None
        mutation_pct = None
        overall_pct = None

    # 4. Check for outstanding reviews in a genuine test plan artifact
    outstanding_reviews = 0
    has_plan = False
    plan_file = _first_existing_artifact(
        _artifact_names("test_plan.json", "stockpile_test_plan.json", cfg_spec_path),
        search_dirs,
    )
    if plan_file is not None:
        try:
            p_data = json.loads(plan_file.read_text(encoding="utf-8"))
            approval = p_data.get("summary", {}).get("approval_summary", {})
            outstanding_reviews = int(approval.get("proposed", 0) or 0)
            has_plan = True
        except Exception:
            pass

    # 5. Issue summaries derived from recorded evidence only
    issue_summaries: list[dict[str, Any]] = []
    if isinstance(failed_ops, int) and failed_ops > 0:
        issue_summaries.append(
            {
                "category": "Deterministic Failures",
                "count": failed_ops,
                "severity": "HIGH",
                "description": f"{failed_ops} operation(s) failed deterministic assertions.",
            }
        )
    if isinstance(blocked_ops, int) and blocked_ops > 0:
        issue_summaries.append(
            {
                "category": "Blocked Operations",
                "count": blocked_ops,
                "severity": "INFO",
                "description": (
                    f"{blocked_ops} operation(s) recorded BLOCKED evidence with no "
                    "executed case."
                ),
            }
        )
    if outstanding_reviews > 0:
        issue_summaries.append(
            {
                "category": "Proposed Scenarios Pending Review",
                "count": outstanding_reviews,
                "severity": "WARNING",
                "description": f"{outstanding_reviews} proposed test scenario(s) require human authorization.",
            }
        )

    state = _resolve_state(
        has_run=has_run,
        has_artifact=has_plan,
        item_count=failed_ops if isinstance(failed_ops, int) else 0,
    )
    if not run_history_available:
        # Run history could not be read, so a "no run recorded" state would be false.
        state = STATE_HISTORY_UNAVAILABLE

    return sanitize_display_context(
        {
            "project_name": project_name,
            "api_version": api_version,
            "target_origin": target_origin or "http://localhost:8080",
            "environment_name": environment_name,
            "latest_run": latest_run,
            "runs": runs,
            "has_run": has_run,
            "has_spec": has_spec,
            "coverage_assessed": coverage_assessed,
            "evidence_available": evidence_available,
            "run_history_available": run_history_available,
            "dispatch_evidence_complete": dispatch_evidence_complete,
            "unknown_dispatch_ops": unknown_dispatch_ops,
            "total_documented": total_documented,
            "readonly_total": readonly_total,
            "mutation_total": mutation_total,
            "attempted_ops": attempted_ops,
            "attempted_readonly_ops": attempted_readonly_ops,
            "attempted_mutation_ops": attempted_mutation_ops,
            "unmapped_attempted_ops": unmapped_attempted_ops,
            "passed_ops": passed_ops,
            "failed_ops": failed_ops,
            "blocked_ops": blocked_ops,
            "untested_ops": untested_ops,
            "readonly_pct": readonly_pct,
            "mutation_pct": mutation_pct,
            "overall_pct": overall_pct,
            "outstanding_reviews": outstanding_reviews,
            "issue_summaries": issue_summaries,
            "data_state": state,
            "empty_message": _empty_message(state),
        }
    )


# ---------------------------------------------------------------------------
# 2. Project Intelligence Data Loader
# ---------------------------------------------------------------------------


def get_intelligence_data(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
) -> dict[str, Any]:
    """Load discovered modules, domain entities, and endpoint inventory."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)

    project_name = "ApiScope Project"
    api_version = "v1"
    source_language = "unknown"
    modules: list[dict[str, Any]] = []
    entities: list[dict[str, Any]] = []
    endpoints: list[dict[str, Any]] = []
    discrepancies: list[str] = []
    limitations: list[str] = []
    has_report = False

    # Look for an authentic intelligence report
    intel_file = _first_existing_artifact(
        _artifact_names(
            "intelligence_report.yaml",
            "stockpile_intelligence_report.yaml",
            cfg_spec_path,
        ),
        search_dirs,
    )

    if intel_file and intel_file.is_file():
        try:
            data = yaml.safe_load(intel_file.read_text(encoding="utf-8")) or {}
            proj = data.get("project", {}) or {}
            project_name = proj.get("name", project_name)
            api_version = proj.get("version", api_version)
            source_language = proj.get("source_language", source_language)

            raw_mods = data.get("modules", []) or []
            for m in raw_mods:
                if isinstance(m, dict):
                    modules.append(
                        {
                            "name": m.get("name", ""),
                            "description": m.get("description", ""),
                            "endpoints_count": len(m.get("endpoints", []) or []),
                            "entities_count": len(m.get("entities", []) or []),
                        }
                    )

            raw_ents = data.get("entities", []) or []
            for e in raw_ents:
                if isinstance(e, dict):
                    entities.append(
                        {
                            "name": e.get("name", ""),
                            "fields_count": len(e.get("fields", []) or []),
                        }
                    )

            raw_eps = data.get("endpoints", []) or []
            for ep in raw_eps:
                if isinstance(ep, dict):
                    evidence = ep.get("evidence") or []
                    first_evidence = evidence[0] if evidence else {}
                    endpoints.append(
                        {
                            "method": ep.get("method", "GET").upper(),
                            "path": ep.get("path", ""),
                            "operation_id": ep.get("operation_id", ""),
                            "module": ep.get("inferred_module", "default"),
                            "requires_auth": ep.get("requires_auth", False),
                            "provenance": "VERIFIED_SPEC"
                            if evidence
                            else "PROPOSED_INFERRED",
                            "ast_confidence": first_evidence.get("confidence", 0.85)
                            if evidence
                            else 0.85,
                        }
                    )

            discrepancies = data.get("warnings", []) or []
            limitations = data.get("limitations", []) or []
            has_report = True
        except Exception:
            pass

    # Fallback to the explicitly configured OpenAPI spec when no report exists
    has_spec = False
    if not endpoints and cfg_spec_path and cfg_spec_path.is_file():
        try:
            spec = load_openapi_spec(cfg_spec_path)
            project_name = spec.title or project_name
            api_version = spec.version or api_version
            for ep in spec.endpoints:
                tags = getattr(ep, "tags", None) or []
                endpoints.append(
                    {
                        "method": ep.method.upper(),
                        "path": ep.path,
                        "operation_id": ep.operation_id or "",
                        "module": tags[0]
                        if tags
                        else (getattr(ep, "module", "") or "default"),
                        "requires_auth": bool(getattr(ep, "requires_auth", False)),
                        "provenance": "VERIFIED_SPEC",
                        "ast_confidence": 1.0,
                    }
                )
            has_spec = True
        except Exception:
            pass

    state = _resolve_state(
        has_run=False, has_artifact=has_report or has_spec, item_count=len(endpoints)
    )

    return sanitize_display_context(
        {
            "project_name": project_name,
            "api_version": api_version,
            "source_language": source_language,
            "modules": modules,
            "entities": entities,
            "endpoints": endpoints,
            "total_endpoints": len(endpoints),
            "total_modules": len(modules),
            "total_entities": len(entities),
            "discrepancies": discrepancies,
            "limitations": limitations,
            "has_report": has_report,
            "has_spec": has_spec,
            "data_state": state,
            "empty_message": _empty_message(
                state,
                "No project intelligence available — run an analysis first.",
            ),
        }
    )


# ---------------------------------------------------------------------------
# 3. Guided Workflow Data Loader
# ---------------------------------------------------------------------------


def get_guided_data(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
    target_origin: str | None = None,
    environment_name: str = "test",
) -> dict[str, Any]:
    """Load the 11 guided workflow stages from a recorded workflow manifest."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)

    stages_def: list[dict[str, Any]] = [
        {
            "stage": WorkflowStage.PROJECT_INSPECTION.value,
            "title": "Stage 01: Project Inspection",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Inspects project structure, OpenAPI specs, and source AST.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.CONTRACT_ANALYSIS.value,
            "title": "Stage 02: Contract Analysis",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Normalizes canonical contract and evaluates quality metrics.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.TEST_PLANNING.value,
            "title": "Stage 03: Test Planning",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Synthesizes deterministic and AI-assisted scenario plans.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.TEST_COMPILATION.value,
            "title": "Stage 04: Test Compilation",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Evidence-gated compilation of planned scenarios into executable tests.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.FIXTURE_PREPARATION.value,
            "title": "Stage 05: Fixture Preparation",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Resolves parameter fixtures, dependencies, and stateful workflows.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.EXECUTION_PREVIEW.value,
            "title": "Stage 06: Execution Preview",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Generates dry-run execution preview without target network calls.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.CONTROLLED_EXECUTION.value,
            "title": "Stage 07: Controlled Execution",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Dispatches approved tests against authorized target with safety fencing.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.FAILURE_INVESTIGATION.value,
            "title": "Stage 08: Failure Investigation",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Investigates execution failures and separates test issues from bugs.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.SILENT_FAILURE_AND_COVERAGE_DIAGNOSTICS.value,
            "title": "Stage 09: Silent Failure & Coverage",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Detects silent failure signals S1–S8 and maps endpoint coverage.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.TRUST_ASSESSMENT.value,
            "title": "Stage 10: Trust Assessment",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Issues defensible, evidence-backed diagnostic verdicts.",
            "warnings": [],
            "artifacts": [],
        },
        {
            "stage": WorkflowStage.REPORT_EXPORT.value,
            "title": "Stage 11: Report Export",
            "status": StageStatus.NOT_STARTED.value,
            "duration_ms": 0.0,
            "summary": "Exports complete audit trail, manifest, and diagnostic reports.",
            "warnings": [],
            "artifacts": [],
        },
    ]

    # Stage statuses come exclusively from a recorded workflow manifest.
    has_manifest = False
    manifest_file = find_artifact_path("workflow_manifest.json", search_dirs)
    if manifest_file and manifest_file.is_file():
        try:
            m_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            m_stages = m_data.get("stages", {}) or {}
            for s in stages_def:
                s_key = s["stage"]
                if s_key in m_stages:
                    rec = m_stages[s_key] or {}
                    s["status"] = rec.get("status", s["status"])
                    s["duration_ms"] = rec.get("duration_ms", 0.0) or 0.0
                    s["summary"] = rec.get("summary", s["summary"])
                    s["warnings"] = rec.get("warnings", []) or []
                    if rec.get("artifact_paths"):
                        s["artifacts"] = [
                            Path(p).name for p in rec.get("artifact_paths", [])
                        ]
            has_manifest = True
        except Exception:
            pass

    started_stages = sum(
        1 for s in stages_def if s["status"] != StageStatus.NOT_STARTED.value
    )
    state = _resolve_state(
        has_run=False, has_artifact=has_manifest, item_count=started_stages
    )

    return sanitize_display_context(
        {
            "stages": stages_def,
            "target_origin": target_origin or "http://localhost:8080",
            "environment_name": environment_name,
            "spec_path": str(cfg_spec_path) if cfg_spec_path else "",
            "has_manifest": has_manifest,
            "data_state": state,
            "empty_message": _empty_message(
                state,
                "No guided workflow has been executed yet — every stage is not started.",
            ),
        }
    )


# ---------------------------------------------------------------------------
# 4. Test Planning Data Loader
# ---------------------------------------------------------------------------


def get_planning_data(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
) -> dict[str, Any]:
    """Load planned test scenarios, categories, priorities, and approval states."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)

    plan_file = _first_existing_artifact(
        _artifact_names("test_plan.json", "stockpile_test_plan.json", cfg_spec_path),
        search_dirs,
    )

    title = "Test Plan"
    plan_id = ""
    default_summary: dict[str, Any] = {
        "total_scenarios": 0,
        "total_contract_operations": 0,
        "scenarios_by_category": {},
        "scenarios_by_priority": {},
        "scenarios_by_origin": {"DETERMINISTIC": 0, "AI_PROPOSED": 0},
        "approval_summary": {"approved": 0, "proposed": 0},
    }
    summary: dict[str, Any] = {
        key: (dict(value) if isinstance(value, dict) else value)
        for key, value in default_summary.items()
    }
    missing_prerequisites: list[str] = []
    scenarios: list[dict[str, Any]] = []
    has_plan = False

    if plan_file and plan_file.is_file():
        try:
            data = json.loads(plan_file.read_text(encoding="utf-8"))
            plan = TestPlan.from_dict(data)
            plan_id = plan.plan_id
            title = plan.title

            raw_summary = plan.summary
            if isinstance(raw_summary, dict):
                summary.update(raw_summary)
            for nested_key in (
                "scenarios_by_category",
                "scenarios_by_priority",
                "scenarios_by_origin",
                "approval_summary",
            ):
                if not isinstance(summary.get(nested_key), dict):
                    summary[nested_key] = dict(default_summary[nested_key])

            missing_prerequisites = plan.missing_prerequisites

            for sc in plan.scenarios[:100]:  # Cap display at 100 scenarios for UX
                scenarios.append(
                    {
                        "scenario_id": sc.scenario_id,
                        "name": sc.title,
                        "title": sc.title,
                        "operation_id": ", ".join(sc.target_endpoints),
                        "category": sc.category.value,
                        "priority": sc.priority.value,
                        "origin": sc.origin.value,
                        "status": (
                            "PROPOSED"
                            if sc.origin == ScenarioOrigin.AI_PROPOSED
                            else sc.approval_status.value.upper()
                        ),
                        "oracle_provenance": (
                            sc.steps[0].oracle_type.value if sc.steps else "UNKNOWN"
                        ),
                        "fixtures": list(sc.test_data_requirements),
                        "unsupported_assumptions": list(sc.missing_dependencies),
                    }
                )
            has_plan = True
        except Exception:
            pass

    approval_summary = summary.get("approval_summary", {})
    state = _resolve_state(
        has_run=False, has_artifact=has_plan, item_count=len(scenarios)
    )

    return sanitize_display_context(
        {
            "plan_id": plan_id,
            "title": title,
            "summary": summary,
            "missing_prerequisites": missing_prerequisites[:20],
            "scenarios": scenarios,
            "total_scenarios": summary.get("total_scenarios", len(scenarios)),
            "approved_count": approval_summary.get("approved", 0),
            "proposed_count": approval_summary.get("proposed", 0),
            "has_plan": has_plan,
            "approvable_count": 0,
            "storage_available": True,
            "expected_plan_hash": "",
            "data_state": state,
            "empty_message": _empty_message(
                state,
                "No test plan available — run an analysis first.",
            ),
        }
    )


# ---------------------------------------------------------------------------
# 5. Execution Preview & Results Data Loader
# ---------------------------------------------------------------------------


def get_execution_data(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
    repo: RunRepository,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Load execution preview (read-only vs mutating) and recorded test run results."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)

    # 1. Preview metrics come only from a genuine execution preview artifact.
    preview_available = False
    readonly_count = 0
    mutating_count = 0
    preview_status = "No execution preview available — run an analysis first."

    preview_file = find_artifact_path("execution_preview.json", search_dirs)
    if preview_file and preview_file.is_file():
        try:
            preview = json.loads(preview_file.read_text(encoding="utf-8"))
            readonly_count = int(preview.get("readonly_operations_count", 0) or 0)
            mutating_count = int(preview.get("mutating_operations_count", 0) or 0)
            authorized = bool(preview.get("is_execution_authorized", False))
            preview_status = (
                f"Recorded preview: {readonly_count} read-only operation(s), "
                f"{mutating_count} mutating operation(s); execution authorized: "
                f"{'yes' if authorized else 'no'}."
            )
            preview_available = True
        except Exception:
            preview_status = "Execution preview artifact could not be parsed."

    # 2. Run result from the configured database only
    target_run: RunResult | None = (
        repo.get_run(run_id) if run_id else repo.get_latest_run()
    )

    cases_data: list[dict[str, Any]] = []
    if target_run:
        for c in target_run.results:
            cases_data.append(
                {
                    "name": c.test_name,
                    "method": c.method.upper() if c.method else "GET",
                    "url": c.url,
                    "status": c.status.value,
                    "status_code": c.status_code,
                    "elapsed_ms": round(c.elapsed_ms, 2),
                    "assertions": c.assertion_results,
                    "extracted_variables": c.extracted_variables,
                    "error_message": c.error_message,
                }
            )

    state = _resolve_state(
        has_run=target_run is not None,
        has_artifact=preview_available,
        item_count=len(cases_data),
    )

    return sanitize_display_context(
        {
            "readonly_count": readonly_count,
            "mutating_count": mutating_count,
            "preview_available": preview_available,
            "preview_status": preview_status,
            "target_run": target_run,
            "cases": cases_data,
            "total_cases": len(cases_data),
            "passed_cases": sum(
                1 for c in cases_data if c.get("status") in ("PASSED", "passed")
            ),
            "failed_cases": sum(
                1
                for c in cases_data
                if c.get("status") in ("FAILED", "failed", "ERROR", "error")
            ),
            "has_run": target_run is not None,
            "data_state": state,
            "empty_message": _empty_message(
                state,
                "No execution data yet — run an analysis first.",
                "No execution cases recorded for this run.",
            ),
        }
    )


# ---------------------------------------------------------------------------
# 6. Trust & Diagnostics Data Loader
# ---------------------------------------------------------------------------


def get_trust_data(
    cfg_base_dir: Path,
    cfg_output_dir: Path | None,
    cfg_spec_path: Path | None,
    repo: RunRepository,
    baseline_p95_ms: float | None = None,
) -> dict[str, Any]:
    """Compile evidence-backed trust assessment findings and defensible verdicts."""
    search_dirs = _get_search_directories(cfg_output_dir, cfg_base_dir, cfg_spec_path)

    verdict_counts: dict[str, int] = {v.value: 0 for v in DiagnosticVerdict}
    findings: list[dict[str, Any]] = []
    evidence_sources: list[str] = []
    evidence_limitations: list[str] = []
    remaining_verification_gaps: list[str] = []
    has_artifact = False

    latest_run = repo.get_latest_run()
    target_run_id = latest_run.run_id if latest_run else None

    trust_file = find_artifact_path("trust_assessment_report.json", search_dirs)
    if trust_file and trust_file.is_file():
        try:
            data = json.loads(trust_file.read_text(encoding="utf-8"))
            for verdict, count in (data.get("verdict_counts") or {}).items():
                verdict_counts[verdict] = count
            findings = list(data.get("findings") or [])
            evidence_sources = list(data.get("evidence_sources_evaluated") or [])
            evidence_limitations = list(data.get("evidence_limitations") or [])
            remaining_verification_gaps = list(
                data.get("remaining_verification_gaps") or []
            )
            has_artifact = True
        except Exception:
            pass

    if not evidence_sources and latest_run is not None:
        evidence_sources = ["Recorded test run results"]

    deduplicated_count = len(findings)
    state = _resolve_state(
        has_run=latest_run is not None,
        has_artifact=has_artifact,
        item_count=deduplicated_count,
    )

    return sanitize_display_context(
        {
            "run_id": target_run_id,
            "verdict_counts": verdict_counts,
            "deduplicated_findings_count": deduplicated_count,
            "findings": findings,
            "evidence_sources": evidence_sources,
            "evidence_limitations": evidence_limitations,
            "remaining_verification_gaps": remaining_verification_gaps,
            "has_baseline_latency": baseline_p95_ms is not None,
            "baseline_p95_ms": baseline_p95_ms,
            "has_run": latest_run is not None,
            "has_artifact": has_artifact,
            "data_state": state,
            "empty_message": _empty_message(
                state,
                "No trust assessment available — run an analysis first.",
            ),
        }
    )
