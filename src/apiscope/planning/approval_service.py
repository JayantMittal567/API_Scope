"""Deterministic fingerprints and SQLite-backed planning approvals."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from apiscope.core.exceptions import PathTraversalError
from apiscope.data.repositories import (
    ApprovalNotFoundError,
    MalformedApprovalRecordError,
    PlanningApprovalRecord,
    PlanningApprovalRepository,
)
from apiscope.definitions.collection import validate_safe_path
from apiscope.definitions.models import DefinitionStatus
from apiscope.planning.models import ScenarioOrigin, TestPlan


class EffectiveApprovalState(StrEnum):
    APPROVED = "APPROVED"
    PROPOSED = "PROPOSED"
    STALE = "STALE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"


class ApprovalError(ValueError):
    """Invalid planning approval request or fingerprint."""


class StalePlanError(ApprovalError):
    """The submitted plan fingerprint no longer matches the plan."""


class ApprovalStorageError(RuntimeError):
    """Approval persistence is unavailable."""


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _scenario_content(scenario: object) -> dict:
    data = scenario.to_dict()
    data.pop("approval_status", None)
    for transient in (
        "approval_overlay",
        "approval_metadata",
        "effective_approval_state",
    ):
        data.pop(transient, None)
    return data


def compute_scenario_hash(scenario: object) -> str:
    return _digest(_scenario_content(scenario))


def compute_contract_hash(
    plan: TestPlan, workspace_root: Path | None = None
) -> str | None:
    if not plan.contract_ref:
        return None
    root = (workspace_root or Path.cwd()).resolve()
    try:
        path = validate_safe_path(root, plan.contract_ref)
    except (OSError, ValueError, PathTraversalError) as exc:
        raise ApprovalError(
            "Referenced contract file is unavailable or unsafe"
        ) from exc
    if not path.is_file():
        raise ApprovalError("Referenced contract file is unavailable")
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ApprovalError("Referenced contract file is unavailable") from exc


def compute_plan_hash(plan: TestPlan, contract_hash: str | None = None) -> str:
    data = plan.to_dict()
    data.pop("generated_at", None)
    data.pop("ai_usage", None)
    summary = data.get("summary")
    if isinstance(summary, dict):
        summary = dict(summary)
        summary.pop("approval_summary", None)
        summary.pop("by_approval", None)
        data["summary"] = summary
    data["scenarios"] = [_scenario_content(s) for s in plan.scenarios]
    return _digest({"plan_content": data, "contract_hash": contract_hash})


def derive_actor_id(session_hash: str) -> str:
    return "session:" + hashlib.sha256(session_hash.encode("utf-8")).hexdigest()[:16]


class PlanningApprovalService:
    def __init__(
        self, repository: PlanningApprovalRepository, workspace_root: Path | None = None
    ):
        self.repository = repository
        self.workspace_root = workspace_root

    def fingerprint(self, plan: TestPlan) -> tuple[str, str | None]:
        contract_hash = compute_contract_hash(plan, self.workspace_root)
        return compute_plan_hash(plan, contract_hash), contract_hash

    def evaluate_plan(
        self, plan: TestPlan, now: datetime | None = None
    ) -> dict[str, EffectiveApprovalState]:
        now = _aware_utc(now) if now is not None else datetime.now(UTC)
        plan_hash, contract_hash = self.fingerprint(plan)
        result = {}
        ai_scenarios = []
        for scenario in plan.scenarios:
            if scenario.origin != ScenarioOrigin.AI_PROPOSED:
                result[scenario.scenario_id] = (
                    EffectiveApprovalState.APPROVED
                    if scenario.approval_status == DefinitionStatus.APPROVED
                    else EffectiveApprovalState.PROPOSED
                )
                continue
            ai_scenarios.append(scenario)

        if not ai_scenarios:
            return result
        try:
            records = self.repository.list_current_for_plan(plan.plan_id)
        except (sqlite3.Error, OSError, MalformedApprovalRecordError):
            result.update(
                {
                    scenario.scenario_id: EffectiveApprovalState.STORAGE_UNAVAILABLE
                    for scenario in ai_scenarios
                }
            )
            return result
        current_by_scenario = {record.scenario_id: record for record in records}

        for scenario in ai_scenarios:
            record = current_by_scenario.get(scenario.scenario_id)
            if record is None:
                state = EffectiveApprovalState.PROPOSED
            elif record.decision == "REVOKED":
                state = EffectiveApprovalState.REVOKED
            elif (
                record.plan_hash != plan_hash
                or record.scenario_hash != compute_scenario_hash(scenario)
                or record.contract_hash != contract_hash
            ):
                state = EffectiveApprovalState.STALE
            elif record.expires_at is None or now >= record.expires_at:
                state = EffectiveApprovalState.EXPIRED
            else:
                state = EffectiveApprovalState.APPROVED
            result[scenario.scenario_id] = state
        return result

    def _decide(
        self,
        plan,
        plan_ref,
        scenario_ids,
        expected_plan_hash,
        actor_session_hash,
        decision,
        ttl_days,
        reason,
        now,
    ):
        if not scenario_ids:
            raise ApprovalError("At least one scenario ID is required")
        if len(set(scenario_ids)) != len(scenario_ids):
            raise ApprovalError("Duplicate scenario IDs are not allowed")
        if decision == "APPROVED" and (
            isinstance(ttl_days, bool)
            or not isinstance(ttl_days, int)
            or not 1 <= ttl_days <= 30
        ):
            raise ApprovalError("ttl_days must be between 1 and 30")
        now = _aware_utc(now) if now is not None else datetime.now(UTC)
        plan_hash, contract_hash = self.fingerprint(plan)
        if not hmac.compare_digest(plan_hash, expected_plan_hash):
            raise StalePlanError("Plan changed; reload before deciding")
        scenarios = {s.scenario_id: s for s in plan.scenarios}
        if any(sid not in scenarios for sid in scenario_ids):
            raise ApprovalError("Unknown scenario ID")
        records = [
            PlanningApprovalRecord(
                str(uuid4()),
                plan.plan_id,
                sid,
                decision,
                True,
                plan_hash,
                compute_scenario_hash(scenarios[sid]),
                contract_hash,
                plan_ref,
                derive_actor_id(actor_session_hash),
                reason,
                now,
                now + timedelta(days=ttl_days) if decision == "APPROVED" else None,
            )
            for sid in scenario_ids
        ]
        try:
            return self.repository.approve_scenarios_batch(records)
        except ApprovalNotFoundError as exc:
            raise ApprovalError(
                "Cannot revoke a scenario without a current approval"
            ) from exc
        except Exception as exc:
            import sqlite3

            if isinstance(exc, (sqlite3.Error, OSError)):
                raise ApprovalStorageError(
                    "Unable to persist planning decision"
                ) from exc
            raise

    def approve_scenarios(
        self,
        plan,
        plan_ref,
        scenario_ids,
        expected_plan_hash,
        actor_session_hash,
        ttl_days=7,
        reason=None,
        now=None,
    ):
        return self._decide(
            plan,
            plan_ref,
            scenario_ids,
            expected_plan_hash,
            actor_session_hash,
            "APPROVED",
            ttl_days,
            reason,
            now,
        )

    def revoke_scenarios(
        self,
        plan,
        plan_ref,
        scenario_ids,
        expected_plan_hash,
        actor_session_hash,
        reason=None,
        now=None,
    ):
        return self._decide(
            plan,
            plan_ref,
            scenario_ids,
            expected_plan_hash,
            actor_session_hash,
            "REVOKED",
            7,
            reason,
            now,
        )

    def apply_approvals(self, plan: TestPlan, now: datetime | None = None) -> TestPlan:
        copy = TestPlan.from_dict(deepcopy(plan.to_dict()))
        states = self.evaluate_plan(copy, now)
        for scenario in copy.scenarios:
            if scenario.origin == ScenarioOrigin.AI_PROPOSED:
                scenario.approval_status = (
                    DefinitionStatus.APPROVED
                    if states[scenario.scenario_id] == EffectiveApprovalState.APPROVED
                    else DefinitionStatus.PROPOSED
                )
        return copy


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ApprovalError("Datetime values must be timezone-aware")
    return value.astimezone(UTC)
