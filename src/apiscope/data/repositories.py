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
    }
)

JOB_TYPES = frozenset({"suite_run", "guided_preview"})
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
}
JOB_INFO_EVENT_TYPES = frozenset({"INFO", "WARNING"})
JOB_PAYLOAD_MAX = 65536
JOB_RESULT_MAX = 16384
JOB_EVENT_DATA_MAX = 8192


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
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY, job_type TEXT NOT NULL CHECK(job_type IN ('suite_run','guided_preview')),
        status TEXT NOT NULL CHECK(status IN ('QUEUED','RUNNING','CANCELING','COMPLETED','FAILED','CANCELED')),
        payload_json TEXT NOT NULL, safety_mode TEXT NOT NULL CHECK(safety_mode IN ('READ_ONLY','PERMIT_MUTATIONS','PERMIT_ALL')), actor_session_id TEXT NOT NULL,
        progress_current INTEGER NOT NULL DEFAULT 0 CHECK(progress_current >= 0),
        progress_total INTEGER CHECK(progress_total IS NULL OR progress_total >= 0),
        progress_message TEXT NOT NULL DEFAULT '', run_id TEXT,
        result_json TEXT, error_code TEXT, error_message TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
        events_truncated_before_id INTEGER NOT NULL DEFAULT 0 CHECK(events_truncated_before_id >= 0),
        created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, updated_at TEXT NOT NULL,
        CHECK(progress_total IS NULL OR progress_current <= progress_total),
        CHECK((status IN ('COMPLETED','FAILED','CANCELED') AND finished_at IS NOT NULL) OR
              (status IN ('QUEUED','RUNNING','CANCELING') AND finished_at IS NULL)),
        FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE SET NULL
    )""")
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


class JobRepository:
    """Transactional SQLite persistence for asynchronous job state and events."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db_manager = db_manager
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
            if job_type == "suite_run"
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
                if details["job_type"] != "suite_run":
                    raise JobStateConflictError("Only suite_run jobs can attach a run")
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
