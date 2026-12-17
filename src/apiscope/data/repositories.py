"""SQLite repositories and trend analysis providers for ApiScope.

Persists test run outcomes, per-case execution telemetry, and assertion details
using raw SQLite transactions, deterministic connection management, and Windows
filesystem-safe connection closure.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apiscope.core.exceptions import ConfigurationError
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.reports.models import TrendPoint, TrendSummary

MAX_HISTORY_LIMIT: int = 500

REQUIRED_TABLES: frozenset[str] = frozenset(
    {"runs", "case_results", "assertion_results", "web_sessions", "planning_approvals"}
)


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


def initialize_schema(conn: sqlite3.Connection) -> None:
    """Create ApiScope database tables and indexes if they do not exist.

    Args:
        conn: Open SQLite connection.
    """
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
            has_warnings INTEGER NOT NULL DEFAULT 0
        );
        """
    )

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
            FOREIGN KEY (case_result_id) REFERENCES case_results (id) ON DELETE CASCADE
        );
        """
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

    def __init__(self, db_manager: DatabaseManager) -> None:
        """Initialize RunRepository and verify schema existence.

        Args:
            db_manager: DatabaseManager handling SQLite connections.
        """
        self.db_manager = db_manager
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
                    error_tests, skipped_tests, has_warnings
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if has_warnings else 0,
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
                        correlation_id, dispatch_attempted
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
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
                            passed, expected_json, actual_json, message
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            case_id,
                            assertion_order,
                            rule_type,
                            passed,
                            expected_json,
                            actual_json,
                            message,
                        ),
                    )

        return run_result.run_id

    def get_run(self, run_id: str) -> RunResult | None:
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

            case_rows = conn.execute(
                "SELECT * FROM case_results WHERE run_id = ? ORDER BY case_order ASC",
                (run_id,),
            ).fetchall()

            case_results: list[CaseResult] = []
            for c_row in case_rows:
                case_id = c_row["id"]
                a_rows = conn.execute(
                    "SELECT * FROM assertion_results WHERE case_result_id = ? "
                    "ORDER BY assertion_order ASC",
                    (case_id,),
                ).fetchall()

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
                        request_headers=json.loads(c_row["request_headers_json"]),
                        response_headers=json.loads(c_row["response_headers_json"]),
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
                           r.skipped_tests, r.has_warnings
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
                    SELECT run_id, environment_name, started_at, finished_at,
                           duration_ms, total_tests, passed_tests, failed_tests,
                           error_tests, skipped_tests, has_warnings
                    FROM runs
                    ORDER BY started_at DESC, rowid DESC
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
                "duration_ms": r["duration_ms"],
                "total_tests": r["total_tests"],
                "passed_tests": r["passed_tests"],
                "failed_tests": r["failed_tests"],
                "error_tests": r["error_tests"],
                "skipped_tests": r["skipped_tests"],
                "has_warnings": bool(r["has_warnings"]),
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
