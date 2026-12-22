"""SQLite repositories and trend analysis providers for ApiScope.

Persists test run outcomes, per-case execution telemetry, and assertion details
using raw SQLite transactions, deterministic connection management, and Windows
filesystem-safe connection closure.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apiscope.core.exceptions import ConfigurationError
from apiscope.core.logging_config import mask_public_headers
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.reports.models import TrendPoint, TrendSummary

MAX_HISTORY_LIMIT: int = 500

REQUIRED_TABLES: frozenset[str] = frozenset(
    {
        "runs",
        "case_results",
        "assertion_results",
        "web_sessions",
        "planning_approvals",
        "jobs",
        "job_events",
        "mutation_reports",
    }
)

JOB_TYPES = frozenset({"suite_run", "guided_preview", "mutation_campaign"})
JOB_STATUSES = frozenset(
    {"QUEUED", "RUNNING", "CANCELING", "COMPLETED", "FAILED", "CANCELED"}
)
TERMINAL_JOB_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELED"})
JOB_PAYLOAD_FIELDS = {
    "suite_run": frozenset(
        {
            "workspace_ref",
            "suite_path",
            "env_file",
            "module",
            "tags",
            "data_file",
            "environment_name",
            "allow_mutation",
            "confirm_isolated_env",
        }
    ),
    "guided_preview": frozenset(
        {
            "workspace_ref",
            "plan_ref",
            "fingerprint",
            "spec_path",
            "repo_path",
            "target_origin",
            "environment_name",
            "confirm_isolated_env",
        }
    ),
    "mutation_campaign": frozenset(
        {
            "workspace_ref",
            "suite_path",
            "env_file",
            "module",
            "tags",
            "data_file",
            "environment_name",
            "allow_mutation",
            "confirm_isolated_env",
            "max_candidates",
            "timeout_seconds",
            "input_manifest",
        }
    ),
}
JOB_INFO_EVENT_TYPES = frozenset({"INFO", "WARNING"})
JOB_PAYLOAD_MAX = 65536
JOB_RESULT_MAX = 16384
JOB_EVENT_DATA_MAX = 8192


def validate_target_navigation(value: Any) -> list[dict[str, Any]] | None:
    """Validate bounded target navigation before persistence or public projection."""
    if value is None:
        return None
    required = {
        "target_id",
        "test_name",
        "module",
        "row_index",
        "ordinal",
        "source_ref",
        "source_fingerprint",
    }
    allowed = required
    if not isinstance(value, list) or len(value) > 1000:
        raise ValueError("invalid target navigation")
    seen: set[str] = set()
    normalized = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not set(item) <= allowed
            or not required <= set(item)
        ):
            raise ValueError("invalid target navigation")
        if not all(
            isinstance(item[k], str) and item[k]
            for k in ("target_id", "test_name", "module")
        ):
            raise ValueError("invalid target navigation")
        if item["target_id"] in seen:
            raise ValueError("invalid target navigation")
        seen.add(item["target_id"])
        if item["row_index"] is not None and (
            type(item["row_index"]) is not int or item["row_index"] < 0
        ):
            raise ValueError("invalid target navigation")
        if type(item["ordinal"]) is not int or item["ordinal"] < 0:
            raise ValueError("invalid target navigation")
        ref = item["source_ref"]
        if ref is not None and (
            not isinstance(ref, str)
            or not ref
            or len(ref) > 512
            or "\\" in ref
            or "\x00" in ref
            or ref.startswith("/")
            or ".." in ref.split("/")
            or ":" in ref.split("/", 1)[0]
        ):
            raise ValueError("invalid target navigation")
        if item["source_fingerprint"] is not None and not isinstance(
            item["source_fingerprint"], str
        ):
            raise ValueError("invalid target navigation")
        normalized.append(dict(item))
    return normalized


def _public_duration(value: Any) -> float | int | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return value


def _source_provenance_available(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(path, str)
            and bool(path)
            and isinstance(fingerprint, str)
            and bool(fingerprint)
            for path, fingerprint in value.items()
        )
    )


class JobError(Exception):
    """Base exception for job persistence contracts."""


class JobNotFoundError(JobError):
    pass


class JobStateConflictError(JobError):
    pass


class JobQueueFullError(JobError):
    pass


class JobPayloadError(JobError):
    pass


class JobEventError(JobError):
    pass


class JobPersistenceError(JobError):
    pass


@dataclass(frozen=True)
class JobRecord:
    job_id: str
    job_type: str
    status: str
    payload_json: str
    safety_mode: str
    actor_session_id: str
    progress_current: int
    progress_total: int | None
    progress_message: str
    run_id: str | None
    result_json: str | None
    error_code: str | None
    error_message: str | None
    cancel_requested: bool
    events_truncated_before_id: int
    created_at: str
    started_at: str | None
    finished_at: str | None
    updated_at: str


@dataclass(frozen=True)
class JobEventPage:
    events: tuple[dict[str, Any], ...]
    history_incomplete: bool


@dataclass(frozen=True)
class MutationReportRecord:
    report_id: str
    job_id: str
    run_id: str | None
    baseline_fingerprint: str
    oracle_kill_score: float | None
    complete: bool
    report: dict[str, Any]
    created_at: str
    target_navigation: list[dict[str, Any]] | None = None


def _finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Non-finite report number")
    return parsed


def _validate_mutation_report_shape(report: dict[str, Any]) -> None:
    required = {
        "schema_version",
        "catalogue_version",
        "baseline_fingerprint",
        "target_identity",
        "settings",
        "complete",
        "score_is_partial",
        "campaign_reason",
        "generation_exclusions",
        "candidate_counts",
        "outcome_counts",
        "oracle_kill_score",
        "targets",
        "mutants",
    }
    if set(report) != required:
        raise JobPayloadError("Invalid mutation report shape")
    if (
        report["schema_version"] != "1.0"
        or report["catalogue_version"] != "1.0"
        or not isinstance(report["baseline_fingerprint"], str)
        or not report["baseline_fingerprint"]
        or not isinstance(report["target_identity"], str)
        or type(report["complete"]) is not bool
        or type(report["score_is_partial"]) is not bool
        or report["score_is_partial"]
        != (report["oracle_kill_score"] is not None and not report["complete"])
        or report["campaign_reason"] is not None
        and not isinstance(report["campaign_reason"], str)
        or not isinstance(report["settings"], dict)
        or not isinstance(report["generation_exclusions"], dict)
        or not isinstance(report["targets"], dict)
        or not isinstance(report["mutants"], list)
        or len(report["mutants"]) > 100
        or any(
            not isinstance(key, str) or type(value) is not int or value < 0
            for key, value in report["generation_exclusions"].items()
        )
        or any(
            not isinstance(name, str)
            or not isinstance(counts, dict)
            or set(counts) != {"killed", "survived", "excluded"}
            or any(type(value) is not int or value < 0 for value in counts.values())
            for name, counts in report["targets"].items()
        )
    ):
        raise JobPayloadError("Invalid mutation report fields")
    candidate_counts = report["candidate_counts"]
    if (
        not isinstance(candidate_counts, dict)
        or set(candidate_counts) != {"generated", "omitted_lower_bound", "truncated"}
        or any(
            type(candidate_counts[key]) is not int or candidate_counts[key] < 0
            for key in ("generated", "omitted_lower_bound")
        )
        or type(candidate_counts["truncated"]) is not bool
    ):
        raise JobPayloadError("Invalid mutation candidate counts")
    outcomes = report["outcome_counts"]
    if (
        not isinstance(outcomes, dict)
        or set(outcomes) != {"killed", "survived", "excluded"}
        or any(
            type(outcomes[key]) is not int or outcomes[key] < 0
            for key in ("killed", "survived")
        )
        or not isinstance(outcomes["excluded"], dict)
        or any(
            not isinstance(key, str) or type(value) is not int or value < 0
            for key, value in outcomes["excluded"].items()
        )
    ):
        raise JobPayloadError("Invalid mutation outcome counts")
    score = report["oracle_kill_score"]
    if score is not None and (
        type(score) not in (int, float)
        or (isinstance(score, float) and not math.isfinite(score))
        or not 0 <= score <= 100
    ):
        raise JobPayloadError("Invalid mutation score")
    if any(
        not isinstance(mutant, dict)
        or set(mutant)
        != {"mutation_id", "target", "category", "outcome", "reason_code", "diagnostic"}
        or any(not isinstance(mutant.get(field), str) for field in mutant)
        or len(mutant["diagnostic"].encode("utf-8")) > 240
        for mutant in report["mutants"]
    ):
        raise JobPayloadError("Invalid mutation diagnostics")
    if any(
        item["outcome"]
        not in {
            "KILLED",
            "SURVIVED",
            "UNSUPPORTED",
            "EQUIVALENT",
            "INCONCLUSIVE",
            "TIMED_OUT",
            "CANCELED",
        }
        for item in report["mutants"]
    ):
        raise JobPayloadError("Invalid mutation outcome")

    settings = report["settings"]
    simple_settings = {"max_candidates", "timeout_seconds"}
    full_settings = simple_settings | {
        "safety_mode",
        "allow_mutations",
        "allow_destructive",
        "environment_fingerprint",
    }
    if set(settings) not in (simple_settings, full_settings):
        raise JobPayloadError("Invalid mutation settings")
    max_candidates = settings.get("max_candidates")
    timeout = settings.get("timeout_seconds")
    if (
        type(max_candidates) is not int
        or not 0 <= max_candidates <= 100
        or type(timeout) not in (int, float)
        or (isinstance(timeout, float) and not math.isfinite(timeout))
        or not 0 < timeout <= 60
    ):
        raise JobPayloadError("Invalid mutation settings")
    if "safety_mode" in settings and (
        settings["safety_mode"] not in {"READ_ONLY", "PERMIT_MUTATIONS", "PERMIT_ALL"}
        or type(settings["allow_mutations"]) is not bool
        or type(settings["allow_destructive"]) is not bool
        or settings["environment_fingerprint"] is not None
        and (
            not isinstance(settings["environment_fingerprint"], str)
            or len(settings["environment_fingerprint"]) > 64
        )
    ):
        raise JobPayloadError("Invalid mutation settings")
    if report["schema_version"] != "1.0" or report["catalogue_version"] != "1.0":
        raise JobPayloadError("Unsupported mutation report version")
    mutants = report["mutants"]
    identifiers = [item["mutation_id"] for item in mutants]
    if len(set(identifiers)) != len(identifiers):
        raise JobPayloadError("Duplicate mutation identifiers")
    candidate_counts = report["candidate_counts"]
    outcomes = report["outcome_counts"]
    if (
        candidate_counts["generated"] != len(mutants)
        or candidate_counts["generated"] > max_candidates
    ):
        raise JobPayloadError("Mutation candidate count mismatch")
    actual_killed = sum(item["outcome"] == "KILLED" for item in mutants)
    actual_survived = sum(item["outcome"] == "SURVIVED" for item in mutants)
    actual_excluded: dict[str, int] = {}
    actual_targets: dict[str, dict[str, int]] = {}
    for item in mutants:
        bucket = actual_targets.setdefault(
            item["target"], {"killed": 0, "survived": 0, "excluded": 0}
        )
        if item["outcome"] == "KILLED":
            bucket["killed"] += 1
        elif item["outcome"] == "SURVIVED":
            bucket["survived"] += 1
        else:
            bucket["excluded"] += 1
            actual_excluded[item["reason_code"]] = (
                actual_excluded.get(item["reason_code"], 0) + 1
            )
    if (outcomes["killed"], outcomes["survived"], outcomes["excluded"]) != (
        actual_killed,
        actual_survived,
        actual_excluded,
    ):
        raise JobPayloadError("Mutation outcome count mismatch")
    if report["targets"] != actual_targets:
        raise JobPayloadError("Mutation target count mismatch")
    denominator = actual_killed + actual_survived
    expected_score = (
        round(100 * actual_killed / denominator, 2) if denominator else None
    )
    if report["oracle_kill_score"] != expected_score:
        raise JobPayloadError("Mutation score mismatch")
    if report["complete"] and (
        candidate_counts["truncated"]
        or candidate_counts["omitted_lower_bound"]
        or any(
            reason != "equivalent_or_duplicate"
            for reason in report["generation_exclusions"]
        )
        or any(
            item["outcome"] in {"INCONCLUSIVE", "TIMED_OUT", "CANCELED"}
            for item in mutants
        )
    ):
        raise JobPayloadError("Complete report contains incomplete campaign evidence")


def _job_timestamp(value: datetime | None = None) -> str:
    value = value or datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Job timestamps must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _migrate_case_results_columns(conn: sqlite3.Connection) -> None:
    """Add migrated case_results columns to legacy schemas.

    Columns are detected before ALTER TABLE so repeated initialization stays
    idempotent. A duplicate-column error is tolerated only when the column is
    present afterwards, which happens when another process migrates the same
    database concurrently; every other SQLite error propagates to the caller.
    """
    migrations = (
        (
            "response_body",
            "ALTER TABLE case_results ADD COLUMN "
            "response_body TEXT NOT NULL DEFAULT ''",
        ),
        (
            "correlation_id",
            "ALTER TABLE case_results ADD COLUMN "
            "correlation_id TEXT NOT NULL DEFAULT ''",
        ),
        (
            "dispatch_attempted",
            "ALTER TABLE case_results ADD COLUMN dispatch_attempted INTEGER",
        ),
        (
            "policy_blocked",
            "ALTER TABLE case_results ADD COLUMN policy_blocked INTEGER",
        ),
        ("source_ref", "ALTER TABLE case_results ADD COLUMN source_ref TEXT"),
        (
            "source_fingerprint",
            "ALTER TABLE case_results ADD COLUMN source_fingerprint TEXT",
        ),
        (
            "parameter_fingerprint",
            "ALTER TABLE case_results ADD COLUMN parameter_fingerprint TEXT",
        ),
        (
            "assertion_passed",
            "ALTER TABLE case_results ADD COLUMN assertion_passed INTEGER",
        ),
        (
            "assertion_evaluation_error",
            "ALTER TABLE case_results ADD COLUMN assertion_evaluation_error INTEGER",
        ),
    )

    def existing_columns() -> set[str]:
        return {row[1] for row in conn.execute("PRAGMA table_info(case_results)")}

    for column, statement in migrations:
        if column in existing_columns():
            continue
        try:
            conn.execute(statement)
        except sqlite3.OperationalError:
            if column not in existing_columns():
                raise


def _migrate_run_provenance_columns(conn: sqlite3.Connection) -> None:
    """Add nullable provenance columns; legacy records remain explicitly unknown."""
    for column in (
        "source_fingerprints_json",
        "environment_fingerprint",
        "selection_fingerprint",
    ):
        existing = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        if column in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError:
            if column not in {
                row[1] for row in conn.execute("PRAGMA table_info(runs)")
            }:
                raise
    columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
    if "timed_out" not in columns:
        conn.execute("ALTER TABLE runs ADD COLUMN timed_out INTEGER")


def _jobs_table_sql(table_name: str = "jobs") -> str:
    if table_name not in {"jobs", "jobs_mutation_new"}:
        raise ValueError("Invalid jobs table name")
    return f"""CREATE TABLE IF NOT EXISTS {table_name} (
        job_id TEXT PRIMARY KEY,
        job_type TEXT NOT NULL CHECK(job_type IN ('suite_run','guided_preview','mutation_campaign')),
        status TEXT NOT NULL CHECK(status IN ('QUEUED','RUNNING','CANCELING','COMPLETED','FAILED','CANCELED')),
        payload_json TEXT NOT NULL,
        safety_mode TEXT NOT NULL CHECK(safety_mode IN ('READ_ONLY','PERMIT_MUTATIONS','PERMIT_ALL')),
        actor_session_id TEXT NOT NULL,
        progress_current INTEGER NOT NULL DEFAULT 0 CHECK(progress_current >= 0),
        progress_total INTEGER CHECK(progress_total IS NULL OR progress_total >= 0),
        progress_message TEXT NOT NULL DEFAULT '',
        run_id TEXT,
        result_json TEXT,
        error_code TEXT,
        error_message TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
        events_truncated_before_id INTEGER NOT NULL DEFAULT 0 CHECK(events_truncated_before_id >= 0),
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        updated_at TEXT NOT NULL,
        CHECK(progress_total IS NULL OR progress_current <= progress_total),
        CHECK((status IN ('COMPLETED','FAILED','CANCELED') AND finished_at IS NOT NULL) OR
              (status IN ('QUEUED','RUNNING','CANCELING') AND finished_at IS NULL)),
        FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE SET NULL
    )"""


def _create_mutation_report_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mutation_reports (
            report_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            run_id TEXT,
            baseline_fingerprint TEXT NOT NULL,
            oracle_kill_score REAL CHECK(
                oracle_kill_score IS NULL OR
                (typeof(oracle_kill_score) IN ('real','integer') AND
                 oracle_kill_score >= 0 AND oracle_kill_score <= 100)
            ),
            complete INTEGER NOT NULL CHECK(complete IN (0,1)),
            report_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            target_navigation_json TEXT,
            FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE,
            FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE SET NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mutation_reports_created "
        "ON mutation_reports(created_at DESC, report_id DESC)"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(mutation_reports)")}
    if "target_navigation_json" not in columns:
        conn.execute(
            "ALTER TABLE mutation_reports ADD COLUMN target_navigation_json TEXT"
        )


def _migrate_jobs_for_mutation_campaign(conn: sqlite3.Connection) -> None:
    """Reliably extend the jobs CHECK constraint before worker recovery starts."""
    if conn.in_transaction:
        raise sqlite3.OperationalError(
            "Job schema migration requires an idle connection"
        )
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
    ).fetchone()
    if row is None:
        return
    schema_sql = row[0] or ""
    if "mutation_campaign" in schema_sql:
        return
    if not all(kind in schema_sql for kind in ("suite_run", "guided_preview")):
        raise sqlite3.DatabaseError("Unsupported existing jobs schema")
    indexes = [
        item[0]
        for item in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='jobs' "
            "AND sql IS NOT NULL ORDER BY name"
        )
    ]
    conn.execute("PRAGMA foreign_keys=OFF")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
        raise sqlite3.DatabaseError("Could not disable foreign keys for migration")
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
        if current is not None and "mutation_campaign" in (current[0] or ""):
            _create_mutation_report_schema(conn)
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.IntegrityError(
                    "Foreign key check failed after concurrent job migration"
                )
            conn.commit()
            return
        conn.execute(_jobs_table_sql("jobs_mutation_new"))
        columns = [
            "job_id",
            "job_type",
            "status",
            "payload_json",
            "safety_mode",
            "actor_session_id",
            "progress_current",
            "progress_total",
            "progress_message",
            "run_id",
            "result_json",
            "error_code",
            "error_message",
            "cancel_requested",
            "events_truncated_before_id",
            "created_at",
            "started_at",
            "finished_at",
            "updated_at",
        ]
        names = ",".join(columns)
        conn.execute(f"INSERT INTO jobs_mutation_new({names}) SELECT {names} FROM jobs")
        conn.execute("DROP TABLE jobs")
        conn.execute("ALTER TABLE jobs_mutation_new RENAME TO jobs")
        for statement in indexes:
            conn.execute(statement)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_created "
            "ON jobs(created_at DESC, job_id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_status_type ON jobs(status, job_type)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_claim "
            "ON jobs(status, created_at, job_id)"
        )
        _create_mutation_report_schema(conn)
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError("Foreign key check failed after job migration")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise sqlite3.DatabaseError("Could not restore foreign key enforcement")


def initialize_schema(conn: sqlite3.Connection) -> None:
    """Create ApiScope database tables and indexes if they do not exist.

    Args:
        conn: Open SQLite connection.
    """
    _migrate_jobs_for_mutation_campaign(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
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
            has_warnings INTEGER NOT NULL DEFAULT 0,
            source_fingerprints_json TEXT,
            environment_fingerprint TEXT,
            selection_fingerprint TEXT,
            timed_out INTEGER
        );
        """
    )

    _migrate_run_provenance_columns(conn)

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS case_results (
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
            row_index INTEGER,
            response_body TEXT NOT NULL DEFAULT '',
            correlation_id TEXT NOT NULL DEFAULT '',
            dispatch_attempted INTEGER,
            policy_blocked INTEGER,
            FOREIGN KEY (run_id) REFERENCES runs (run_id) ON DELETE CASCADE
        );
        """
    )

    _migrate_case_results_columns(conn)

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assertion_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_result_id INTEGER NOT NULL,
            assertion_order INTEGER NOT NULL,
            rule_type TEXT NOT NULL,
            passed INTEGER NOT NULL,
            expected_json TEXT,
            actual_json TEXT,
            message TEXT NOT NULL,
            evaluation_error INTEGER,
            FOREIGN KEY (case_result_id) REFERENCES case_results (id) ON DELETE CASCADE
        );
        """
    )

    columns = {row[1] for row in conn.execute("PRAGMA table_info(assertion_results)")}
    if "evaluation_error" not in columns:
        conn.execute(
            "ALTER TABLE assertion_results ADD COLUMN evaluation_error INTEGER"
        )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_case_results_run_id ON case_results (run_id);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_case_results_module ON case_results (module);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_assertion_results_case_id "
        "ON assertion_results (case_result_id);"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs (started_at);")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS web_sessions (token_hash TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS planning_approvals (
        approval_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, scenario_id TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('APPROVED','REVOKED')),
        is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
        plan_hash TEXT NOT NULL, scenario_hash TEXT NOT NULL, contract_hash TEXT,
        plan_ref TEXT NOT NULL, actor_session_id TEXT NOT NULL, reason TEXT,
        decided_at TEXT NOT NULL, expires_at TEXT, superseded_by TEXT, superseded_at TEXT,
        CHECK ((decision='APPROVED' AND expires_at IS NOT NULL) OR
               (decision='REVOKED' AND expires_at IS NULL)),
        FOREIGN KEY (superseded_by) REFERENCES planning_approvals(approval_id)
    )""")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_planning_approvals_current_unique ON planning_approvals(plan_id,scenario_id) WHERE is_current=1"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_planning_approvals_plan_current ON planning_approvals(plan_id,is_current)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_planning_approvals_history ON planning_approvals(plan_id,scenario_id,decided_at DESC)"
    )
    conn.execute(_jobs_table_sql())
    conn.execute("""CREATE TABLE IF NOT EXISTS job_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK(event_type IN ('QUEUED','RUNNING','PROGRESS','CANCELING','CANCELED','COMPLETED','FAILED','INFO','WARNING')),
        status TEXT NOT NULL CHECK(status IN ('QUEUED','RUNNING','CANCELING','COMPLETED','FAILED','CANCELED')),
        message TEXT NOT NULL, data_json TEXT NOT NULL, created_at TEXT NOT NULL,
        FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC, job_id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_type ON jobs(status, job_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, created_at, job_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_job_events_job_event ON job_events(job_id, event_id)"
    )
    _create_mutation_report_schema(conn)


@dataclass
class PlanningApprovalRecord:
    approval_id: str
    plan_id: str
    scenario_id: str
    decision: str
    is_current: bool
    plan_hash: str
    scenario_hash: str
    contract_hash: str | None
    plan_ref: str
    actor_session_id: str
    reason: str | None
    decided_at: datetime
    expires_at: datetime | None
    superseded_by: str | None = None
    superseded_at: datetime | None = None


class MalformedApprovalRecordError(ValueError):
    """A persisted planning approval violates its timestamp invariants."""


class ApprovalNotFoundError(ValueError):
    """A revocation was requested for a scenario without a current decision."""


class PlanningApprovalRepository:
    """SQLite persistence for planning approval decisions."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db_manager = db_manager
        with db_manager.connection() as conn:
            initialize_schema(conn)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> PlanningApprovalRecord:
        def dt(
            value: str | None, field: str, required: bool = False
        ) -> datetime | None:
            if value is None:
                if required:
                    raise MalformedApprovalRecordError(
                        f"Stored approval {field} is missing"
                    )
                return None
            if not value:
                raise MalformedApprovalRecordError(f"Stored approval {field} is empty")
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as exc:
                raise MalformedApprovalRecordError(
                    f"Stored approval {field} is invalid"
                ) from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise MalformedApprovalRecordError(
                    f"Stored approval {field} is not timezone-aware"
                )
            return parsed

        decision = row["decision"]
        if decision not in {"APPROVED", "REVOKED"}:
            raise MalformedApprovalRecordError("Stored approval decision is invalid")
        expires_at = row["expires_at"]
        if decision == "APPROVED" and not expires_at:
            raise MalformedApprovalRecordError(
                "Stored approved decision is missing expires_at"
            )
        if decision == "REVOKED" and expires_at is not None:
            raise MalformedApprovalRecordError(
                "Stored revoked decision must not have expires_at"
            )

        return PlanningApprovalRecord(
            row["approval_id"],
            row["plan_id"],
            row["scenario_id"],
            decision,
            bool(row["is_current"]),
            row["plan_hash"],
            row["scenario_hash"],
            row["contract_hash"],
            row["plan_ref"],
            row["actor_session_id"],
            row["reason"],
            dt(row["decided_at"], "decided_at", required=True),
            dt(expires_at, "expires_at", required=decision == "APPROVED"),
            row["superseded_by"],
            dt(row["superseded_at"], "superseded_at"),
        )

    def _write(
        self, records: list[PlanningApprovalRecord]
    ) -> list[PlanningApprovalRecord]:
        with self.db_manager.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            result = []
            for record in records:
                for timestamp in (record.decided_at, record.expires_at):
                    if timestamp is not None and (
                        timestamp.tzinfo is None or timestamp.utcoffset() is None
                    ):
                        raise ValueError("Approval timestamps must be timezone-aware")
                if not record.approval_id:
                    raise ValueError("Approval ID is required")
                old = conn.execute(
                    "SELECT approval_id FROM planning_approvals WHERE plan_id=? AND scenario_id=? AND is_current=1",
                    (record.plan_id, record.scenario_id),
                ).fetchone()
                if record.decision == "REVOKED" and old is None:
                    raise ApprovalNotFoundError(
                        "scenario has no current approval to revoke"
                    )
                if record.decision == "REVOKED" and old:
                    current = conn.execute(
                        "SELECT decision FROM planning_approvals WHERE approval_id=?",
                        (old[0],),
                    ).fetchone()
                    if current[0] == "REVOKED":
                        result.append(
                            self._from_row(
                                conn.execute(
                                    "SELECT * FROM planning_approvals WHERE approval_id=?",
                                    (old[0],),
                                ).fetchone()
                            )
                        )
                        continue
                conn.execute(
                    "INSERT INTO planning_approvals(approval_id,plan_id,scenario_id,decision,is_current,plan_hash,scenario_hash,contract_hash,plan_ref,actor_session_id,reason,decided_at,expires_at) VALUES(?,?,?,?,0,?,?,?,?,?,?,?,?)",
                    (
                        record.approval_id,
                        record.plan_id,
                        record.scenario_id,
                        record.decision,
                        record.plan_hash,
                        record.scenario_hash,
                        record.contract_hash,
                        record.plan_ref,
                        record.actor_session_id,
                        record.reason,
                        record.decided_at.astimezone(UTC).isoformat(),
                        record.expires_at.astimezone(UTC).isoformat()
                        if record.expires_at
                        else None,
                    ),
                )
                if old:
                    conn.execute(
                        "UPDATE planning_approvals SET is_current=0,superseded_by=?,superseded_at=? WHERE approval_id=?",
                        (
                            record.approval_id,
                            record.decided_at.astimezone(UTC).isoformat(),
                            old[0],
                        ),
                    )
                conn.execute(
                    "UPDATE planning_approvals SET is_current=1 WHERE approval_id=?",
                    (record.approval_id,),
                )
                row = conn.execute(
                    "SELECT * FROM planning_approvals WHERE approval_id=?",
                    (record.approval_id,),
                ).fetchone()
                result.append(self._from_row(row))
            return result

    def approve_scenario(
        self, record: PlanningApprovalRecord
    ) -> PlanningApprovalRecord:
        return self._write([record])[0]

    def approve_scenarios_batch(
        self, records: list[PlanningApprovalRecord]
    ) -> list[PlanningApprovalRecord]:
        return self._write(records)

    def revoke_scenario(self, record: PlanningApprovalRecord) -> PlanningApprovalRecord:
        return self._write([replace(record, decision="REVOKED", expires_at=None)])[0]

    def get_current(
        self, plan_id: str, scenario_id: str
    ) -> PlanningApprovalRecord | None:
        with self.db_manager.connection() as conn:
            row = conn.execute(
                "SELECT * FROM planning_approvals WHERE plan_id=? AND scenario_id=? AND is_current=1",
                (plan_id, scenario_id),
            ).fetchone()
            return self._from_row(row) if row else None

    def list_current_for_plan(self, plan_id: str) -> list[PlanningApprovalRecord]:
        with self.db_manager.connection() as conn:
            return [
                self._from_row(r)
                for r in conn.execute(
                    "SELECT * FROM planning_approvals WHERE plan_id=? AND is_current=1",
                    (plan_id,),
                )
            ]

    def get_history(
        self, plan_id: str, scenario_id: str | None = None
    ) -> list[PlanningApprovalRecord]:
        with self.db_manager.connection() as conn:
            query = "SELECT * FROM planning_approvals WHERE plan_id=?"
            args: tuple[Any, ...] = (plan_id,)
            if scenario_id is not None:
                query += " AND scenario_id=?"
                args += (scenario_id,)
            query += " ORDER BY decided_at DESC"
            return [self._from_row(r) for r in conn.execute(query, args)]


class SessionRepository:
    """Persist hashed dashboard session tokens in the application database."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db_manager = db_manager

    def create(self, token_hash: str, created_at: str, expires_at: str) -> None:
        with self.db_manager.connection() as conn:
            conn.execute(
                "DELETE FROM web_sessions WHERE expires_at <= ?", (created_at,)
            )
            conn.execute(
                "INSERT INTO web_sessions(token_hash, created_at, expires_at) VALUES (?, ?, ?)",
                (token_hash, created_at, expires_at),
            )

    def valid(self, token_hash: str, now: str) -> bool:
        with self.db_manager.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM web_sessions WHERE token_hash=? AND expires_at>?",
                (token_hash, now),
            ).fetchone()
            return row is not None

    def revoke(self, token_hash: str) -> None:
        with self.db_manager.connection() as conn:
            conn.execute("DELETE FROM web_sessions WHERE token_hash=?", (token_hash,))


class CloudRepository:
    """Project-bound cloud account persistence; legacy rows are never adopted."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        with self.db.connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS cloud_users (
                    user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE, salt BLOB NOT NULL, password_hash BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cloud_sessions (
                    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES cloud_users(user_id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cloud_projects (
                    project_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES cloud_users(user_id) ON DELETE CASCADE,
                    name TEXT NOT NULL, config_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
            """)

    def create_user(
        self,
        user_id: str,
        display_name: str,
        email: str,
        salt: bytes,
        digest: bytes,
        now: str,
    ) -> bool:
        with self.db.connection() as conn:
            try:
                conn.execute(
                    "INSERT INTO cloud_users VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, display_name, email, salt, digest, now),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def user_by_email(self, email: str) -> sqlite3.Row | None:
        with self.db.connection() as conn:
            return conn.execute(
                "SELECT * FROM cloud_users WHERE email=?", (email,)
            ).fetchone()

    def user_for_session(self, digest: str, now: str) -> sqlite3.Row | None:
        with self.db.connection() as conn:
            return conn.execute(
                "SELECT u.* FROM cloud_users u JOIN cloud_sessions s USING(user_id) WHERE s.token_hash=? AND s.expires_at>?",
                (digest, now),
            ).fetchone()

    def create_cloud_session(
        self, digest: str, user_id: str, created: str, expires: str
    ) -> None:
        with self.db.connection() as conn:
            conn.execute("DELETE FROM cloud_sessions WHERE expires_at<=?", (created,))
            conn.execute(
                "INSERT INTO cloud_sessions VALUES (?, ?, ?, ?)",
                (digest, user_id, created, expires),
            )

    def revoke_cloud_session(self, digest: str) -> None:
        with self.db.connection() as conn:
            conn.execute("DELETE FROM cloud_sessions WHERE token_hash=?", (digest,))

    def create_project(
        self, project_id: str, user_id: str, name: str, config_json: str, now: str
    ) -> None:
        with self.db.connection() as conn:
            conn.execute(
                "INSERT INTO cloud_projects VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, user_id, name, config_json, now, now),
            )

    def projects(self, user_id: str) -> list[sqlite3.Row]:
        with self.db.connection() as conn:
            return list(
                conn.execute(
                    "SELECT * FROM cloud_projects WHERE user_id=? ORDER BY created_at",
                    (user_id,),
                )
            )

    def project(self, project_id: str, user_id: str) -> sqlite3.Row | None:
        with self.db.connection() as conn:
            return conn.execute(
                "SELECT * FROM cloud_projects WHERE project_id=? AND user_id=?",
                (project_id, user_id),
            ).fetchone()

    def update_project(
        self, project_id: str, user_id: str, name: str, config_json: str, now: str
    ) -> bool:
        with self.db.connection() as conn:
            cur = conn.execute(
                "UPDATE cloud_projects SET name=?, config_json=?, updated_at=? WHERE project_id=? AND user_id=?",
                (name, config_json, now, project_id, user_id),
            )
            return cur.rowcount == 1


class JobRepository:
    """Transactional SQLite persistence for asynchronous job state and events."""

    def __init__(self, db_manager: DatabaseManager, *, initialize: bool = True) -> None:
        self.db_manager = db_manager
        if initialize and not db_manager.read_only:
            with db_manager.connection() as conn:
                initialize_schema(conn)

    @contextmanager
    def _connection(self):
        try:
            with self.db_manager.connection() as conn:
                yield conn
        except sqlite3.Error as exc:
            raise JobPersistenceError("Job database operation failed") from exc

    @staticmethod
    def _json(value: Any, limit: int, label: str) -> str:
        try:
            encoded = json.dumps(
                value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
        except (TypeError, ValueError, RecursionError) as exc:
            raise JobPayloadError(f"Invalid {label}") from exc
        if len(encoded.encode("utf-8")) > limit:
            raise JobPayloadError(f"{label} exceeds size limit")
        return encoded

    @staticmethod
    def _record(row: sqlite3.Row | None) -> JobRecord | None:
        if row is None:
            return None
        return JobRecord(
            row["job_id"],
            row["job_type"],
            row["status"],
            row["payload_json"],
            row["safety_mode"],
            row["actor_session_id"],
            row["progress_current"],
            row["progress_total"],
            row["progress_message"],
            row["run_id"],
            row["result_json"],
            row["error_code"],
            row["error_message"],
            bool(row["cancel_requested"]),
            row["events_truncated_before_id"],
            row["created_at"],
            row["started_at"],
            row["finished_at"],
            row["updated_at"],
        )

    @staticmethod
    def _event(
        conn: sqlite3.Connection,
        job_id: str,
        event_type: str,
        message: str,
        data: Any = None,
        now: str | None = None,
    ) -> int:
        if event_type not in {
            "QUEUED",
            "RUNNING",
            "PROGRESS",
            "CANCELING",
            "CANCELED",
            "COMPLETED",
            "FAILED",
            "INFO",
            "WARNING",
        }:
            raise JobEventError("Invalid event type")
        if not isinstance(message, str) or len(message.encode("utf-8")) > 1024:
            raise JobEventError("Invalid event message")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise JobEventError("Event data must be an object")
        data_json = JobRepository._json(data, JOB_EVENT_DATA_MAX, "event data")
        row = conn.execute(
            "SELECT status FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise JobNotFoundError(job_id)
        if event_type in TERMINAL_JOB_STATUSES and row["status"] != event_type:
            raise JobEventError(
                "Terminal lifecycle events require a matching job transition"
            )
        if event_type == "QUEUED" and row["status"] != "QUEUED":
            raise JobEventError("Queued event status mismatch")
        if event_type == "RUNNING" and row["status"] != "RUNNING":
            raise JobEventError("Running event status mismatch")
        if event_type == "CANCELING" and row["status"] != "CANCELING":
            raise JobEventError("Canceling event status mismatch")
        if (
            event_type in JOB_INFO_EVENT_TYPES
            and row["status"] in TERMINAL_JOB_STATUSES
        ):
            raise JobEventError("Cannot append information to terminal job")
        cur = conn.execute(
            "INSERT INTO job_events(job_id,event_type,status,message,data_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                job_id,
                event_type,
                row["status"],
                message,
                data_json,
                now or _job_timestamp(),
            ),
        )
        initial = conn.execute(
            "SELECT event_id FROM job_events WHERE job_id=? AND event_type='QUEUED' ORDER BY event_id LIMIT 2",
            (job_id,),
        ).fetchall()
        if len(initial) != 1:
            raise JobPersistenceError("Job must have exactly one initial QUEUED event")
        initial_id = initial[0][0]
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT event_id FROM job_events WHERE job_id=? AND event_id>? ORDER BY event_id DESC LIMIT -1 OFFSET 499",
                (job_id, initial_id),
            )
        ]
        if ids:
            conn.execute(
                "DELETE FROM job_events WHERE job_id=? AND event_id IN ({})".format(
                    ",".join("?" for _ in ids)
                ),
                (job_id, *ids),
            )
            conn.execute(
                "UPDATE jobs SET events_truncated_before_id=MAX(events_truncated_before_id,?) WHERE job_id=?",
                (max(ids), job_id),
            )
        return int(cur.lastrowid)

    def create_job(
        self,
        job_type: str,
        payload: dict[str, Any],
        safety_mode: str,
        actor_session_id: str,
        *,
        now: datetime | None = None,
    ) -> JobRecord:
        if (
            not isinstance(job_type, str)
            or job_type not in JOB_TYPES
            or not isinstance(payload, dict)
            or set(payload) - JOB_PAYLOAD_FIELDS[job_type]
        ):
            raise JobPayloadError("Invalid job payload")
        if not isinstance(actor_session_id, str) or not re.fullmatch(
            r"session:[0-9a-f]{16}", actor_session_id
        ):
            raise JobPayloadError("Invalid actor session identifier")
        if not isinstance(safety_mode, str) or safety_mode not in {
            "READ_ONLY",
            "PERMIT_MUTATIONS",
            "PERMIT_ALL",
        }:
            raise JobPayloadError("Invalid safety mode")
        self._validate_job_payload(job_type, payload)
        payload_json = self._json(payload, JOB_PAYLOAD_MAX, "job payload")
        stamp = _job_timestamp(now)
        try:
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if (
                    conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE status IN ('QUEUED','RUNNING','CANCELING')"
                    ).fetchone()[0]
                    >= 20
                ):
                    raise JobQueueFullError("Job queue is full")
                for _ in range(3):
                    job_id = str(uuid.uuid4())
                    try:
                        conn.execute(
                            "INSERT INTO jobs(job_id,job_type,status,payload_json,safety_mode,actor_session_id,created_at,updated_at) VALUES(?,?,'QUEUED',?,?,?,?,?)",
                            (
                                job_id,
                                job_type,
                                payload_json,
                                safety_mode,
                                actor_session_id,
                                stamp,
                                stamp,
                            ),
                        )
                        break
                    except sqlite3.IntegrityError:
                        if conn.execute(
                            "SELECT 1 FROM jobs WHERE job_id=?", (job_id,)
                        ).fetchone():
                            continue
                        raise
                else:
                    raise JobPersistenceError("Could not allocate job ID")
                self._event(conn, job_id, "QUEUED", "Job queued", now=stamp)
                return self._record(
                    conn.execute(
                        "SELECT * FROM jobs WHERE job_id=?", (job_id,)
                    ).fetchone()
                )
        except JobError:
            raise
        except sqlite3.Error as exc:
            raise JobPersistenceError("Could not create job") from exc

    @staticmethod
    def _validate_job_payload(job_type: str, payload: dict[str, Any]) -> None:
        required = (
            {"workspace_ref", "suite_path"}
            if job_type in {"suite_run", "mutation_campaign"}
            else {"workspace_ref", "spec_path"}
        )
        if not required.issubset(payload):
            raise JobPayloadError("Payload is missing required fields")
        if any(not isinstance(k, str) for k in payload):
            raise JobPayloadError("Payload keys must be strings")
        string_fields = JOB_PAYLOAD_FIELDS[job_type] - {
            "tags",
            "allow_mutation",
            "confirm_isolated_env",
            "max_candidates",
            "timeout_seconds",
            "input_manifest",
        }
        for field in string_fields:
            if field in payload:
                value = payload[field]
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or len(value.encode("utf-8")) > 4096
                ):
                    raise JobPayloadError(f"Invalid {field}")
        for field in {"allow_mutation", "confirm_isolated_env"} & payload.keys():
            if type(payload[field]) is not bool:
                raise JobPayloadError(f"Invalid {field}")
        if job_type == "mutation_campaign":
            candidates = payload.get("max_candidates", 100)
            timeout = payload.get("timeout_seconds", 60.0)
            if type(candidates) is not int or not 0 <= candidates <= 100:
                raise JobPayloadError("Invalid max_candidates")
            if (
                type(timeout) not in (int, float)
                or (isinstance(timeout, float) and not math.isfinite(timeout))
                or not 0 < timeout <= 60
            ):
                raise JobPayloadError("Invalid timeout_seconds")
            manifest = payload.get("input_manifest")
            if (
                not isinstance(manifest, dict)
                or not manifest
                or len(manifest) > 128
                or any(
                    not isinstance(path, str)
                    or not path
                    or len(path.encode("utf-8")) > 4096
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    for path, digest in manifest.items()
                )
            ):
                raise JobPayloadError("Invalid input manifest")
        if "tags" in payload:
            tags = payload["tags"]
            if (
                not isinstance(tags, list)
                or len(tags) > 100
                or any(
                    not isinstance(tag, str)
                    or not tag.strip()
                    or len(tag.encode("utf-8")) > 128
                    for tag in tags
                )
            ):
                raise JobPayloadError("Invalid tags")
        if (
            job_type == "guided_preview"
            and "fingerprint" in payload
            and not re.fullmatch(r"[0-9a-f]{64}", payload["fingerprint"])
        ):
            raise JobPayloadError("Invalid fingerprint")
        for field in {
            "workspace_ref",
            "suite_path",
            "env_file",
            "data_file",
            "plan_ref",
            "spec_path",
            "repo_path",
        } & payload.keys():
            value = payload[field]
            path = Path(value)
            if path.is_absolute() or ".." in path.parts:
                raise JobPayloadError(f"{field} must be workspace relative")

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connection() as conn:
            return self._record(
                conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            )

    def list_jobs(
        self, status: str | None = None, job_type: str | None = None, limit: int = 100
    ) -> list[JobRecord]:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise ValueError("Invalid limit")
        if status is not None and status not in JOB_STATUSES:
            raise ValueError("Invalid status")
        if job_type is not None and job_type not in JOB_TYPES:
            raise ValueError("Invalid job type")
        query = "SELECT * FROM jobs"
        clauses = []
        args = []
        if status:
            clauses.append("status=?")
            args.append(status)
        if job_type:
            clauses.append("job_type=?")
            args.append(job_type)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC, job_id DESC LIMIT ?"
        args.append(limit)
        with self._connection() as conn:
            return [self._record(r) for r in conn.execute(query, args)]

    def _transition(
        self,
        job_id: str,
        source: str | frozenset[str],
        target: str,
        event: str,
        *,
        cancel: int | None = None,
        result: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        run_id: str | None = None,
        independent_failure: bool = False,
        now: datetime | None = None,
    ) -> JobRecord:
        stamp = _job_timestamp(now)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            allowed = {source} if isinstance(source, str) else source
            if row["status"] not in allowed:
                raise JobStateConflictError(
                    f"Cannot transition {row['status']} to {target}"
                )
            if (
                target == "FAILED"
                and row["status"] == "CANCELING"
                and not independent_failure
            ):
                raise JobStateConflictError(
                    "Failure during cancellation must be independent"
                )
            if run_id is not None:
                details = conn.execute(
                    "SELECT job_type,run_id FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if details["job_type"] not in {"suite_run", "mutation_campaign"}:
                    raise JobStateConflictError(
                        "Only suite_run and mutation_campaign jobs can attach a run"
                    )
                if details["run_id"] is not None and details["run_id"] != run_id:
                    raise JobStateConflictError(
                        "Job already references a different run"
                    )
            conn.execute(
                "UPDATE jobs SET status=?,updated_at=?,finished_at=?,cancel_requested=COALESCE(?,cancel_requested),result_json=?,error_code=?,error_message=?,run_id=COALESCE(?,run_id) WHERE job_id=? AND status=?",
                (
                    target,
                    stamp,
                    stamp if target in TERMINAL_JOB_STATUSES else None,
                    cancel,
                    result,
                    error_code,
                    error_message,
                    run_id,
                    job_id,
                    row["status"],
                ),
            )
            self._event(conn, job_id, event, event.lower().replace("_", " "), now=stamp)
            return self._record(
                conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            )

    def claim_next_queued(self, now: datetime | None = None) -> JobRecord | None:
        stamp = _job_timestamp(now)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT job_id FROM jobs WHERE status='QUEUED' ORDER BY created_at,job_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE jobs SET status='RUNNING',started_at=?,updated_at=? WHERE job_id=? AND status='QUEUED'",
                (stamp, stamp, row[0]),
            )
            self._event(conn, row[0], "RUNNING", "Job started", now=stamp)
            return self._record(
                conn.execute("SELECT * FROM jobs WHERE job_id=?", (row[0],)).fetchone()
            )

    def request_cancel(self, job_id: str, now: datetime | None = None) -> JobRecord:
        stamp = _job_timestamp(now)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            if row[0] in {"CANCELING", "CANCELED"}:
                return self._record(
                    conn.execute(
                        "SELECT * FROM jobs WHERE job_id=?", (job_id,)
                    ).fetchone()
                )
            if row[0] not in {"QUEUED", "RUNNING"}:
                raise JobStateConflictError("Job is already terminal")
            target = "CANCELED" if row[0] == "QUEUED" else "CANCELING"
            conn.execute(
                "UPDATE jobs SET status=?,cancel_requested=1,updated_at=?,finished_at=? WHERE job_id=?",
                (target, stamp, stamp if target == "CANCELED" else None, job_id),
            )
            self._event(conn, job_id, target, "Job cancellation requested", now=stamp)
            return self._record(
                conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            )

    def update_progress(
        self,
        job_id: str,
        current: int,
        total: int | None,
        message: str = "",
        now: datetime | None = None,
    ) -> JobRecord:
        if (
            isinstance(current, bool)
            or not isinstance(current, int)
            or current < 0
            or (
                total is not None
                and (
                    isinstance(total, bool)
                    or not isinstance(total, int)
                    or total < current
                )
            )
        ):
            raise ValueError("Invalid progress")
        if not isinstance(message, str) or len(message.encode("utf-8")) > 512:
            raise ValueError("Invalid progress message")
        stamp = _job_timestamp(now)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            if row["status"] != "RUNNING":
                raise JobStateConflictError("Progress requires RUNNING state")
            if (
                current < row["progress_current"]
                or (row["progress_total"] is not None and total is None)
                or (row["progress_total"] is not None and total < row["progress_total"])
                or (
                    row["progress_total"] is not None
                    and total < row["progress_current"]
                )
            ):
                raise ValueError("Progress cannot decrease or lose its known total")
            conn.execute(
                "UPDATE jobs SET progress_current=?,progress_total=?,progress_message=?,updated_at=? WHERE job_id=?",
                (current, total, message, stamp, job_id),
            )
            self._event(
                conn,
                job_id,
                "PROGRESS",
                message,
                {"current": current, "total": total},
                stamp,
            )
            return self._record(
                conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            )

    def complete_job(
        self,
        job_id: str,
        result: dict[str, Any],
        now: datetime | None = None,
        *,
        run_id: str | None = None,
    ) -> JobRecord:
        current = self.get_job(job_id)
        if current is not None and current.job_type == "mutation_campaign":
            raise JobStateConflictError(
                "Mutation campaigns require atomic report finalization"
            )
        encoded = self._json(result, JOB_RESULT_MAX, "result summary")
        if not isinstance(result, dict):
            raise JobPayloadError("Result summary must be an object")
        return self._transition(
            job_id,
            "RUNNING",
            "COMPLETED",
            "COMPLETED",
            result=encoded,
            run_id=run_id,
            now=now,
        )

    def complete_mutation_campaign(
        self,
        job_id: str,
        report_id: str,
        run_id: str | None,
        report: dict[str, Any],
        result_summary: dict[str, Any],
        target_navigation: list[dict[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> JobRecord:
        """Atomically attach a mutation report and complete its owning job."""
        if not isinstance(report_id, str) or not re.fullmatch(
            r"[0-9a-fA-F-]{36}", report_id
        ):
            raise JobPayloadError("Invalid mutation report identifier")
        if not isinstance(report, dict) or not isinstance(result_summary, dict):
            raise JobPayloadError("Invalid mutation report data")
        _validate_mutation_report_shape(report)
        encoded = self._json(report, 256 * 1024, "mutation report")
        summary_json = self._json(result_summary, JOB_RESULT_MAX, "result summary")
        try:
            target_navigation = validate_target_navigation(target_navigation)
        except ValueError as exc:
            raise JobPayloadError("Invalid mutation target navigation") from exc
        target_navigation_json = (
            self._json(target_navigation, 256 * 1024, "mutation target navigation")
            if target_navigation is not None
            else None
        )
        fingerprint = report.get("baseline_fingerprint")
        score = report.get("oracle_kill_score")
        complete = report.get("complete")
        if (
            not isinstance(fingerprint, str)
            or not fingerprint
            or len(fingerprint) > 128
            or type(complete) is not bool
            or (
                score is not None
                and (
                    type(score) not in (int, float)
                    or (isinstance(score, float) and not math.isfinite(score))
                    or not 0 <= score <= 100
                )
            )
        ):
            raise JobPayloadError("Invalid mutation report fields")
        if (
            result_summary.get("mutation_report_id") != report_id
            or result_summary.get("run_id") != run_id
            or result_summary.get("oracle_kill_score") != score
            or result_summary.get("complete") is not complete
            or result_summary.get("candidate_count")
            != report["candidate_counts"]["generated"]
            or result_summary.get("killed_count") != report["outcome_counts"]["killed"]
            or result_summary.get("survived_count")
            != report["outcome_counts"]["survived"]
            or result_summary.get("excluded_count")
            != sum(report["outcome_counts"]["excluded"].values())
            or result_summary.get("reason_code") != report["campaign_reason"]
        ):
            raise JobPayloadError("Mutation report summary mismatch")
        stamp = _job_timestamp(now)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT job_type,status,cancel_requested,run_id FROM jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            if row["job_type"] != "mutation_campaign":
                raise JobStateConflictError("Job is not a mutation campaign")
            if row["status"] != "RUNNING" or row["cancel_requested"]:
                raise JobStateConflictError("Mutation job cannot be completed")
            if row["run_id"] is not None and row["run_id"] != run_id:
                raise JobStateConflictError("Mutation job references another run")
            conn.execute(
                "INSERT INTO mutation_reports(report_id,job_id,run_id,baseline_fingerprint,oracle_kill_score,complete,report_json,created_at,target_navigation_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    report_id,
                    job_id,
                    run_id,
                    fingerprint,
                    score,
                    int(complete),
                    encoded,
                    stamp,
                    target_navigation_json,
                ),
            )
            cursor = conn.execute(
                "UPDATE jobs SET status='COMPLETED',updated_at=?,finished_at=?,run_id=COALESCE(?,run_id),result_json=? WHERE job_id=? AND status='RUNNING' AND cancel_requested=0",
                (stamp, stamp, run_id, summary_json, job_id),
            )
            if cursor.rowcount != 1:
                raise JobStateConflictError("Mutation job completion lost a race")
            self._event(
                conn, job_id, "COMPLETED", "Mutation campaign completed", now=stamp
            )
            return self._record(
                conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            )

    def get_mutation_report(self, report_id: str) -> MutationReportRecord | None:
        try:
            with self._connection() as conn:
                row = conn.execute(
                    "SELECT report_id,job_id,run_id,baseline_fingerprint,oracle_kill_score,complete,report_json,created_at,target_navigation_json FROM mutation_reports WHERE report_id=?",
                    (report_id,),
                ).fetchone()
                if row is None:
                    return None
                if len(row["report_json"].encode("utf-8")) > 256 * 1024:
                    raise JobPersistenceError("Stored mutation report is invalid")

                def reject_constant(_value: str) -> None:
                    raise ValueError("Non-finite report number")

                report = json.loads(
                    row["report_json"],
                    parse_constant=reject_constant,
                    parse_float=lambda value: _finite_json_float(value),
                )
                navigation_raw = row["target_navigation_json"]
                if navigation_raw is not None and (
                    not isinstance(navigation_raw, str)
                    or len(navigation_raw.encode("utf-8")) > 256 * 1024
                ):
                    raise JobPersistenceError(
                        "Stored mutation target navigation is invalid"
                    )
                navigation = (
                    validate_target_navigation(
                        json.loads(
                            navigation_raw,
                            parse_constant=reject_constant,
                            parse_float=lambda value: _finite_json_float(value),
                        )
                    )
                    if navigation_raw is not None
                    else None
                )
                try:
                    _validate_mutation_report_shape(report)
                except JobPayloadError as exc:
                    raise JobPersistenceError(
                        "Stored mutation report is invalid"
                    ) from exc
                if (
                    not isinstance(report, dict)
                    or report.get("baseline_fingerprint") != row["baseline_fingerprint"]
                    or report.get("oracle_kill_score") != row["oracle_kill_score"]
                    or report.get("complete") is not bool(row["complete"])
                ):
                    raise JobPersistenceError("Stored mutation report is invalid")
                return MutationReportRecord(
                    row["report_id"],
                    row["job_id"],
                    row["run_id"],
                    row["baseline_fingerprint"],
                    row["oracle_kill_score"],
                    bool(row["complete"]),
                    report,
                    row["created_at"],
                    navigation,
                )
        except (ValueError, TypeError, UnicodeError) as exc:
            raise JobPersistenceError("Stored mutation report is invalid") from exc

    def list_mutation_reports_for_run(
        self, run_id: str, limit: int = 20
    ) -> tuple[list[MutationReportRecord | dict[str, Any]], bool]:
        """List validated reports linked to exactly one run, isolating corrupt rows."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise JobPayloadError("Mutation report limit must be between 1 and 20")
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT report_id FROM mutation_reports WHERE run_id=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (run_id, limit + 1),
            ).fetchall()
        truncated = len(rows) > limit
        records: list[MutationReportRecord | dict[str, Any]] = []
        for row in rows[:limit]:
            report_id = row["report_id"]
            try:
                record = self.get_mutation_report(report_id)
            except JobPersistenceError:
                records.append(
                    {
                        "report_id": report_id,
                        "integrity_status": "corrupt",
                        "oracle_kill_score": None,
                        "target_navigation": None,
                    }
                )
            else:
                if record is not None:
                    navigation = record.target_navigation
                    try:
                        navigation = validate_target_navigation(navigation)
                    except ValueError:
                        records.append(
                            {
                                "report_id": report_id,
                                "integrity_status": "corrupt",
                                "oracle_kill_score": None,
                                "target_navigation": None,
                            }
                        )
                    else:
                        records.append(record)
        return records, truncated

    def fail_job(
        self,
        job_id: str,
        error_code: str,
        error_message: str,
        *,
        independent_failure: bool = False,
        now: datetime | None = None,
    ) -> JobRecord:
        if (
            not isinstance(error_message, str)
            or len(error_message.encode("utf-8")) > 2048
        ):
            raise JobPayloadError("Invalid error message")
        if (
            not isinstance(error_code, str)
            or not error_code.strip()
            or len(error_code.encode("utf-8")) > 128
        ):
            raise JobPayloadError("Invalid error code")
        return self._transition(
            job_id,
            frozenset({"RUNNING", "CANCELING"}),
            "FAILED",
            "FAILED",
            error_code=error_code,
            error_message=error_message,
            independent_failure=independent_failure,
            now=now,
        )

    def mark_canceled(self, job_id: str, now: datetime | None = None) -> JobRecord:
        return self._transition(
            job_id, "CANCELING", "CANCELED", "CANCELED", cancel=1, now=now
        )

    def append_event(
        self,
        job_id: str,
        event_type: str,
        message: str,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> int:
        if event_type not in JOB_INFO_EVENT_TYPES:
            raise JobEventError(
                "Progress and lifecycle events require their atomic operation"
            )
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._event(
                conn, job_id, event_type, message, data, _job_timestamp(now)
            )

    def list_events_after(
        self, job_id: str, after_event_id: int, limit: int = 100
    ) -> JobEventPage:
        if (
            isinstance(after_event_id, bool)
            or not isinstance(after_event_id, int)
            or after_event_id < 0
        ):
            raise ValueError("Invalid event cursor")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 500
        ):
            raise ValueError("Invalid event limit")
        with self._connection() as conn:
            row = conn.execute(
                "SELECT events_truncated_before_id FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            events = tuple(
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM job_events WHERE job_id=? AND event_id>? ORDER BY event_id LIMIT ?",
                    (job_id, after_event_id, limit),
                )
            )
            return JobEventPage(events, row[0] > 0 and after_event_id < row[0])

    def latest_event_id(self, job_id: str) -> int | None:
        """Return the latest retained event ID for a job, or None if missing."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT (SELECT MAX(event_id) FROM job_events WHERE job_id=j.job_id) FROM jobs j WHERE j.job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            return int(row[0]) if row[0] is not None else 0

    def recover_interrupted_jobs(self, now: datetime | None = None) -> int:
        stamp = _job_timestamp(now)
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = list(
                conn.execute(
                    "SELECT job_id FROM jobs WHERE status IN ('RUNNING','CANCELING') ORDER BY job_id"
                )
            )
            for row in rows:
                conn.execute(
                    "UPDATE jobs SET status='FAILED',error_code='interrupted_by_restart',error_message='Job interrupted by restart',finished_at=?,updated_at=? WHERE job_id=?",
                    (stamp, stamp, row[0]),
                )
                self._event(
                    conn, row[0], "FAILED", "Job interrupted by restart", now=stamp
                )
            return len(rows)

    def prune_terminal_jobs(self, now: datetime | None = None) -> int:
        from datetime import timedelta

        current = now or datetime.now(UTC)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("Timestamp must be timezone-aware")
        cutoff = _job_timestamp(current - timedelta(days=30))
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM jobs WHERE status IN ('COMPLETED','FAILED','CANCELED') AND (finished_at < ? OR job_id IN (SELECT job_id FROM jobs WHERE status IN ('COMPLETED','FAILED','CANCELED') ORDER BY finished_at DESC,created_at DESC,job_id DESC LIMIT -1 OFFSET 200))",
                (cutoff,),
            )
            return conn.execute("SELECT changes()").fetchone()[0]


def initialize_database(db_path: str | Path) -> None:
    """Create the configured SQLite database file and required schema when absent.

    Reuses the idempotent schema initialization performed by RunRepository and
    releases every SQLite resource before returning.

    Args:
        db_path: Path to the configured SQLite database file.

    Raises:
        sqlite3.Error: If the database cannot be opened or initialized.
        OSError: If the filesystem denies access to the database location.
    """
    db_manager = DatabaseManager(db_path)
    try:
        RunRepository(db_manager)
    finally:
        db_manager.close()


def check_database_readiness(db_path: str | Path) -> bool:
    """Report whether the configured SQLite database is present, readable and initialized.

    The probe opens the database read-only so a missing, unreadable or corrupt
    configured database is never masked by a newly created empty file.

    Args:
        db_path: Path to the configured SQLite database file.

    Returns:
        True when the database is reachable and contains the ApiScope schema.
    """
    path = Path(db_path)
    if not path.is_file():
        return False

    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            conn.execute("SELECT 1").fetchone()
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False

    return REQUIRED_TABLES.issubset(tables)


class RunRepository:
    """Repository managing persistence and retrieval of test runs in SQLite."""

    def __init__(self, db_manager: DatabaseManager, *, initialize: bool = True) -> None:
        """Initialize RunRepository and verify schema existence.

        Args:
            db_manager: DatabaseManager handling SQLite connections.
        """
        self.db_manager = db_manager
        if initialize and not db_manager.read_only:
            with self.db_manager.connection() as conn:
                initialize_schema(conn)

    def save_run(self, run_result: RunResult, has_warnings: bool = False) -> str:
        """Persist a RunResult, its cases, and assertion results atomically.

        Args:
            run_result: The aggregated test run execution result.
            has_warnings: Whether the run produced non-fatal warnings.

        Returns:
            The persisted run_id string.
        """
        started_at_str = (
            run_result.started_at.isoformat()
            if isinstance(run_result.started_at, datetime)
            else str(run_result.started_at)
        )
        finished_at_str = (
            run_result.finished_at.isoformat()
            if isinstance(run_result.finished_at, datetime)
            else str(run_result.finished_at)
        )

        with self.db_manager.connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, environment_name, started_at, finished_at,
                    duration_ms, total_tests, passed_tests, failed_tests,
                    error_tests, skipped_tests, has_warnings, source_fingerprints_json,
                    environment_fingerprint, selection_fingerprint
                    , timed_out
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_result.run_id,
                    run_result.environment_name,
                    started_at_str,
                    finished_at_str,
                    run_result.duration_ms,
                    run_result.total_tests,
                    run_result.passed_tests,
                    run_result.failed_tests,
                    run_result.error_tests,
                    run_result.skipped_tests,
                    1 if (has_warnings or run_result.has_warnings) else 0,
                    json.dumps(run_result.source_fingerprints)
                    if run_result.source_fingerprints is not None
                    else None,
                    run_result.environment_fingerprint,
                    run_result.selection_fingerprint,
                    None if run_result.timed_out is None else int(run_result.timed_out),
                ),
            )

            for case_order, case in enumerate(run_result.results):
                cursor = conn.execute(
                    """
                    INSERT INTO case_results (
                        run_id, case_order, test_name, module, tags_json,
                        status, verified, method, url, status_code,
                        elapsed_ms, request_headers_json, response_headers_json,
                        extracted_variables_json, extraction_errors_json,
                        error_message, skip_reason, row_index, response_body,
                        correlation_id, dispatch_attempted, policy_blocked, source_ref,
                        source_fingerprint, parameter_fingerprint
                        , assertion_passed, assertion_evaluation_error
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        run_result.run_id,
                        case_order,
                        case.test_name,
                        case.module,
                        json.dumps(list(case.tags)),
                        (
                            case.status.value
                            if hasattr(case.status, "value")
                            else str(case.status)
                        ),
                        1 if case.verified else 0,
                        case.method,
                        case.url,
                        case.status_code,
                        case.elapsed_ms,
                        json.dumps(dict(case.request_headers)),
                        json.dumps(dict(case.response_headers)),
                        json.dumps(dict(case.extracted_variables)),
                        json.dumps(list(case.extraction_errors)),
                        case.error_message,
                        case.skip_reason,
                        case.row_index,
                        getattr(case, "response_body", "") or "",
                        getattr(case, "correlation_id", "") or "",
                        (
                            None
                            if getattr(case, "dispatch_attempted", None) is None
                            else (1 if case.dispatch_attempted else 0)
                        ),
                        (
                            None
                            if getattr(case, "policy_blocked", None) is None
                            else (1 if case.policy_blocked else 0)
                        ),
                        case.source_ref,
                        case.source_fingerprint,
                        case.parameter_fingerprint,
                        None
                        if case.assertion_passed is None
                        else int(case.assertion_passed),
                        None
                        if case.assertion_evaluation_error is None
                        else int(case.assertion_evaluation_error),
                    ),
                )
                case_id = cursor.lastrowid

                for assertion_order, assertion in enumerate(case.assertion_results):
                    rule_type = assertion.get("rule_type") or assertion.get(
                        "assertion_type", "unknown"
                    )
                    passed = 1 if assertion.get("passed") else 0
                    expected_json = json.dumps(assertion.get("expected"))
                    actual_json = json.dumps(assertion.get("actual"))
                    message = str(assertion.get("message", ""))
                    conn.execute(
                        """
                        INSERT INTO assertion_results (
                            case_result_id, assertion_order, rule_type,
                            passed, expected_json, actual_json, message, evaluation_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            case_id,
                            assertion_order,
                            rule_type,
                            passed,
                            expected_json,
                            actual_json,
                            message,
                            None
                            if assertion.get("evaluation_error") is None
                            else int(assertion["evaluation_error"]),
                        ),
                    )

        return run_result.run_id

    def get_run(
        self,
        run_id: str,
        *,
        max_cases: int | None = None,
        include_assertions: bool = True,
    ) -> RunResult | None:
        """Retrieve a complete RunResult by unique run_id.

        Args:
            run_id: Unique test run identifier.

        Returns:
            Reconstructed RunResult if found, None otherwise.
        """
        with self.db_manager.connection() as conn:
            run_row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if not run_row:
                return None

            if (
                max_cases is not None
                and conn.execute(
                    "SELECT COUNT(*) FROM case_results WHERE run_id = ?", (run_id,)
                ).fetchone()[0]
                > max_cases
            ):
                raise ValueError("analysis_limit_exceeded")

            case_rows = conn.execute(
                "SELECT * FROM case_results WHERE run_id = ? ORDER BY case_order ASC",
                (run_id,),
            ).fetchall()

            case_results: list[CaseResult] = []
            for c_row in case_rows:
                case_id = c_row["id"]
                a_rows = (
                    conn.execute(
                        "SELECT * FROM assertion_results WHERE case_result_id = ? "
                        "ORDER BY assertion_order ASC",
                        (case_id,),
                    ).fetchall()
                    if include_assertions
                    else []
                )

                assertion_dicts: list[dict[str, Any]] = []
                for a_row in a_rows:
                    try:
                        expected_val = json.loads(a_row["expected_json"])
                    except Exception:
                        expected_val = a_row["expected_json"]
                    try:
                        actual_val = json.loads(a_row["actual_json"])
                    except Exception:
                        actual_val = a_row["actual_json"]

                    assertion_dicts.append(
                        {
                            "rule_type": a_row["rule_type"],
                            "assertion_type": a_row["rule_type"],
                            "passed": bool(a_row["passed"]),
                            "expected": expected_val,
                            "actual": actual_val,
                            "message": a_row["message"],
                            "evaluation_error": (
                                None
                                if a_row["evaluation_error"] is None
                                else bool(a_row["evaluation_error"])
                            ),
                        }
                    )

                case_results.append(
                    CaseResult(
                        test_name=c_row["test_name"],
                        module=c_row["module"],
                        tags=json.loads(c_row["tags_json"]),
                        status=CaseStatus(c_row["status"]),
                        verified=bool(c_row["verified"]),
                        method=c_row["method"],
                        url=c_row["url"],
                        status_code=c_row["status_code"],
                        elapsed_ms=c_row["elapsed_ms"],
                        request_headers=mask_public_headers(
                            json.loads(c_row["request_headers_json"])
                        ),
                        response_headers=mask_public_headers(
                            json.loads(c_row["response_headers_json"])
                        ),
                        assertion_results=assertion_dicts,
                        extracted_variables=json.loads(
                            c_row["extracted_variables_json"]
                        ),
                        extraction_errors=json.loads(c_row["extraction_errors_json"]),
                        error_message=c_row["error_message"],
                        skip_reason=c_row["skip_reason"],
                        row_index=c_row["row_index"],
                        response_body=dict(c_row).get("response_body", ""),
                        correlation_id=dict(c_row).get("correlation_id", ""),
                        dispatch_attempted=(
                            None
                            if dict(c_row).get("dispatch_attempted") is None
                            else bool(dict(c_row)["dispatch_attempted"])
                        ),
                        policy_blocked=(
                            None
                            if dict(c_row).get("policy_blocked") is None
                            else bool(c_row["policy_blocked"])
                        ),
                        assertion_passed=(
                            None
                            if dict(c_row).get("assertion_passed") is None
                            else bool(c_row["assertion_passed"])
                        ),
                        assertion_evaluation_error=(
                            None
                            if dict(c_row).get("assertion_evaluation_error") is None
                            else bool(c_row["assertion_evaluation_error"])
                        ),
                        source_ref=dict(c_row).get("source_ref"),
                        source_fingerprint=dict(c_row).get("source_fingerprint"),
                        parameter_fingerprint=dict(c_row).get("parameter_fingerprint"),
                    )
                )

        started_at = datetime.fromisoformat(run_row["started_at"])
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)

        finished_at = datetime.fromisoformat(run_row["finished_at"])
        if finished_at.tzinfo is None:
            finished_at = finished_at.replace(tzinfo=UTC)

        blocked_count = sum(1 for c in case_results if c.status == CaseStatus.BLOCKED)
        has_warnings = bool(dict(run_row).get("has_warnings", 0))

        return RunResult(
            run_id=run_row["run_id"],
            environment_name=run_row["environment_name"],
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=run_row["duration_ms"],
            total_tests=run_row["total_tests"],
            passed_tests=run_row["passed_tests"],
            failed_tests=run_row["failed_tests"],
            error_tests=run_row["error_tests"],
            skipped_tests=run_row["skipped_tests"],
            has_warnings=has_warnings,
            blocked_tests=blocked_count,
            results=case_results,
            source_fingerprints=(
                json.loads(run_row["source_fingerprints_json"])
                if dict(run_row).get("source_fingerprints_json") is not None
                else None
            ),
            environment_fingerprint=dict(run_row).get("environment_fingerprint"),
            selection_fingerprint=dict(run_row).get("selection_fingerprint"),
            timed_out=(
                None
                if dict(run_row).get("timed_out") is None
                else bool(run_row["timed_out"])
            ),
        )

    def get_latest_run(self) -> RunResult | None:
        """Retrieve the most recent RunResult.

        Returns:
            The most recent RunResult if any exists, None otherwise.
        """
        with self.db_manager.connection() as conn:
            row = conn.execute(
                "SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            run_id = row["run_id"]
        return self.get_run(run_id)

    def list_runs(
        self, limit: int = 50, module: str | None = None
    ) -> list[dict[str, Any]]:
        """List summary dictionaries of historical test runs.

        Args:
            limit: Maximum number of runs to return (1 to 500).
            module: Optional module name filter.

        Returns:
            List of run summary dictionaries ordered newest first.

        Raises:
            ConfigurationError: If limit is less than 1 or exceeds MAX_HISTORY_LIMIT.
        """
        if limit <= 0 or limit > MAX_HISTORY_LIMIT:
            raise ConfigurationError(
                f"History limit must be between 1 and {MAX_HISTORY_LIMIT}"
            )

        with self.db_manager.connection() as conn:
            if module is not None and module.strip():
                rows = conn.execute(
                    """
                    SELECT DISTINCT r.run_id, r.environment_name, r.started_at,
                           r.finished_at, r.duration_ms, r.total_tests,
                           r.passed_tests, r.failed_tests, r.error_tests,
                           r.skipped_tests, r.has_warnings, r.timed_out,
                           r.source_fingerprints_json, r.environment_fingerprint,
                           r.selection_fingerprint,
                           (SELECT COUNT(*) FROM mutation_reports mr WHERE mr.run_id=r.run_id) AS mutation_report_count
                    FROM runs r
                    JOIN case_results c ON r.run_id = c.run_id
                    WHERE LOWER(c.module) = LOWER(?)
                    ORDER BY r.started_at DESC, r.rowid DESC
                    LIMIT ?
                    """,
                    (module.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT r.run_id, r.environment_name, r.started_at, r.finished_at,
                           r.duration_ms, r.total_tests, r.passed_tests, r.failed_tests,
                           r.error_tests, r.skipped_tests, r.has_warnings, r.timed_out,
                           r.source_fingerprints_json, r.environment_fingerprint,
                           r.selection_fingerprint,
                           (SELECT COUNT(*) FROM mutation_reports mr WHERE mr.run_id=r.run_id) AS mutation_report_count
                    FROM runs r
                    ORDER BY r.started_at DESC, r.rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        return [
            {
                "run_id": r["run_id"],
                "environment_name": r["environment_name"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "duration_ms": _public_duration(r["duration_ms"]),
                "total_tests": r["total_tests"],
                "passed_tests": r["passed_tests"],
                "failed_tests": r["failed_tests"],
                "error_tests": r["error_tests"],
                "skipped_tests": r["skipped_tests"],
                "has_warnings": bool(r["has_warnings"]),
                "timed_out": None if r["timed_out"] is None else bool(r["timed_out"]),
                "source_provenance_available": _source_provenance_available(
                    r["source_fingerprints_json"]
                ),
                "environment_provenance_available": r["environment_fingerprint"]
                is not None,
                "selection_provenance_available": r["selection_fingerprint"]
                is not None,
                "mutation_report_count": r["mutation_report_count"],
            }
            for r in rows
        ]

    def get_trends(self, limit: int = 20, module: str | None = None) -> TrendSummary:
        """Calculate historical trend metrics ordered chronologically.

        Args:
            limit: Maximum number of recent runs to evaluate (1 to 500).
            module: Optional module name to filter metrics.

        Returns:
            TrendSummary with chronological TrendPoints.
        """
        if limit <= 0 or limit > MAX_HISTORY_LIMIT:
            raise ConfigurationError(
                f"History limit must be between 1 and {MAX_HISTORY_LIMIT}"
            )

        recent_runs = self.list_runs(limit=limit, module=module)
        # Sort chronologically (oldest to newest)
        chrono_runs = list(reversed(recent_runs))

        points: list[TrendPoint] = []
        all_latencies: list[float] = []

        with self.db_manager.connection() as conn:
            for r in chrono_runs:
                run_id = r["run_id"]
                if module is not None and module.strip():
                    case_rows = conn.execute(
                        "SELECT status, elapsed_ms FROM case_results "
                        "WHERE run_id = ? AND LOWER(module) = LOWER(?)",
                        (run_id, module.strip()),
                    ).fetchall()
                else:
                    case_rows = conn.execute(
                        "SELECT status, elapsed_ms FROM case_results WHERE run_id = ?",
                        (run_id,),
                    ).fetchall()

                total = len(case_rows)
                passed = sum(1 for c in case_rows if c["status"] == "PASSED")
                latencies = [
                    float(c["elapsed_ms"])
                    for c in case_rows
                    if c["elapsed_ms"] is not None
                ]

                pass_rate = round((passed / total) * 100.0, 2) if total > 0 else 0.0

                if latencies:
                    avg_lat = round(sum(latencies) / len(latencies), 2)
                    sorted_lat = sorted(latencies)
                    p95_idx = int(math.ceil(0.95 * len(sorted_lat))) - 1
                    p95_idx = max(0, min(p95_idx, len(sorted_lat) - 1))
                    p95_lat = round(sorted_lat[p95_idx], 2)
                    all_latencies.extend(latencies)
                else:
                    avg_lat = 0.0
                    p95_lat = 0.0

                points.append(
                    TrendPoint(
                        run_id=run_id,
                        started_at=r["started_at"],
                        total_tests=total,
                        passed_tests=passed,
                        pass_rate_pct=pass_rate,
                        avg_elapsed_ms=avg_lat,
                        p95_elapsed_ms=p95_lat,
                    )
                )

        total_tests_sum = sum(p.total_tests for p in points)
        passed_tests_sum = sum(p.passed_tests for p in points)
        overall_pass_rate = (
            round((passed_tests_sum / total_tests_sum) * 100.0, 2)
            if total_tests_sum > 0
            else 0.0
        )
        overall_avg_lat = (
            round(sum(all_latencies) / len(all_latencies), 2) if all_latencies else 0.0
        )

        return TrendSummary(
            module=module.strip() if module and module.strip() else None,
            run_count=len(points),
            points=points,
            overall_pass_rate_pct=overall_pass_rate,
            overall_avg_elapsed_ms=overall_avg_lat,
        )
