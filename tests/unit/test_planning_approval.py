import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import (
    MalformedApprovalRecordError,
    PlanningApprovalRecord,
    PlanningApprovalRepository,
)
from apiscope.definitions.models import DefinitionStatus
from apiscope.planning.approval_service import (
    ApprovalError,
    ApprovalStorageError,
    EffectiveApprovalState,
    PlanningApprovalService,
    compute_contract_hash,
    compute_plan_hash,
    compute_scenario_hash,
)
from apiscope.planning.models import (
    ScenarioCategory,
    ScenarioOrigin,
    TestPlan,
    TestScenario,
)


def make_plan():
    scenario = TestScenario(
        "s1",
        "proposal",
        "desc",
        ScenarioCategory.WORKFLOW_STATE_TRANSITION,
        origin=ScenarioOrigin.AI_PROPOSED,
        approval_status=DefinitionStatus.PROPOSED,
    )
    return TestPlan("plan_1", "title", "1", scenarios=[scenario])


def make_two_scenario_plan():
    plan = make_plan()
    from copy import deepcopy

    extra = deepcopy(plan.scenarios[0])
    extra.scenario_id = "s2"
    plan.scenarios.append(extra)
    return plan


def test_fingerprints_ignore_approval_overlay_and_capture_content():
    plan = make_plan()
    first = compute_plan_hash(plan)
    scenario_hash = compute_scenario_hash(plan.scenarios[0])
    plan.scenarios[0].approval_status = DefinitionStatus.APPROVED
    assert compute_plan_hash(plan) == first
    assert compute_scenario_hash(plan.scenarios[0]) == scenario_hash
    plan.scenarios[0].title = "changed"
    assert compute_scenario_hash(plan.scenarios[0]) != scenario_hash
    assert compute_plan_hash(plan) != first


def test_generated_plan_hash_ignores_recomputed_approval_summary(tmp_path):
    from apiscope.planning.service import TestPlanningService

    spec = tmp_path / "summary-spec.yaml"
    spec.write_text(
        "openapi: 3.0.0\ninfo:\n  title: Summary API\n  version: '1'\npaths:\n  /health:\n    get:\n      responses:\n        '200':\n          description: ok\n",
        encoding="utf-8",
    )
    plan = TestPlanningService().plan_tests(spec_path=spec)
    assert plan.summary["approval_summary"]
    before = compute_plan_hash(plan)
    plan.scenarios[0].approval_status = DefinitionStatus.PROPOSED
    counts = {}
    for scenario in plan.scenarios:
        key = scenario.approval_status.value
        counts[key] = counts.get(key, 0) + 1
    plan.summary["approval_summary"] = counts
    assert compute_plan_hash(plan) == before
    plan.title = "Meaningful title edit"
    assert compute_plan_hash(plan) != before


def test_approval_persists_and_apply_ignores_serialized_claim(tmp_path):
    manager = DatabaseManager(tmp_path / "approvals.db")
    repo = PlanningApprovalRepository(manager)
    service = PlanningApprovalService(repo)
    plan = make_plan()
    expected = service.fingerprint(plan)[0]
    service.approve_scenarios(plan, "plan.json", ["s1"], expected, "hashed-session")
    assert service.evaluate_plan(plan)["s1"] == EffectiveApprovalState.APPROVED
    plan.scenarios[0].approval_status = DefinitionStatus.APPROVED
    empty = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(tmp_path / "other.db"))
    )
    assert (
        empty.apply_approvals(plan).scenarios[0].approval_status
        == DefinitionStatus.PROPOSED
    )
    assert plan.scenarios[0].approval_status == DefinitionStatus.APPROVED
    manager.close()


def test_replacement_and_revocation_keep_history(tmp_path):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "history.db"))
    now = datetime.now(UTC)

    def record(decision="APPROVED"):
        return PlanningApprovalRecord(
            str(uuid4()),
            "p",
            "s",
            decision,
            True,
            "ph",
            "sh",
            None,
            "plan",
            "session:abc",
            None,
            now,
            now + timedelta(days=1) if decision == "APPROVED" else None,
        )

    repo.approve_scenario(record())
    revoked = record("REVOKED")
    repo.revoke_scenario(revoked)
    assert repo.get_current("p", "s").decision == "REVOKED"
    assert any(row.superseded_by for row in repo.get_history("p", "s"))
    repo.approve_scenario(record())
    assert repo.get_current("p", "s").decision == "APPROVED"
    assert len(repo.get_history("p", "s")) == 3


def test_validation_and_timezone_rules(tmp_path):
    service = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(tmp_path / "validation.db"))
    )
    plan = make_plan()
    expected = service.fingerprint(plan)[0]
    for ids in ([], ["s1", "s1"], ["missing"]):
        with pytest.raises(ApprovalError):
            service.approve_scenarios(plan, "p", ids, expected, "session")
    for ttl in (0, 31, True, False, 1.5):
        with pytest.raises(ApprovalError):
            service.approve_scenarios(
                plan, "p", ["s1"], expected, "session", ttl_days=ttl
            )
    with pytest.raises(ApprovalError, match="timezone-aware"):
        service.evaluate_plan(plan, datetime.now())
    with pytest.raises(ApprovalError, match="timezone-aware"):
        service.approve_scenarios(
            plan, "p", ["s1"], expected, "session", now=datetime.now()
        )
    approved = service.approve_scenarios(
        plan, "p", ["s1"], expected, "session", now=datetime.now(UTC)
    )
    assert approved[0].decided_at.tzinfo is UTC


def test_intrinsic_deterministic_status_is_preserved(tmp_path):
    from apiscope.planning.models import ScenarioOrigin

    plan = make_plan()
    scenario = plan.scenarios[0]
    scenario.origin = ScenarioOrigin.DETERMINISTIC
    scenario.approval_status = DefinitionStatus.PROPOSED
    service = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(tmp_path / "intrinsic.db"))
    )
    assert service.evaluate_plan(plan)["s1"] == EffectiveApprovalState.PROPOSED
    scenario.approval_status = DefinitionStatus.APPROVED
    assert service.evaluate_plan(plan)["s1"] == EffectiveApprovalState.APPROVED


def test_approval_state_stale_expired_and_storage_failure(tmp_path, monkeypatch):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "states.db"))
    service = PlanningApprovalService(repo)
    plan = make_plan()
    expected, _ = service.fingerprint(plan)
    now = datetime.now(UTC)
    service.approve_scenarios(plan, "p", ["s1"], expected, "session", now=now)
    assert (
        service.evaluate_plan(plan, now + timedelta(days=8))["s1"]
        == EffectiveApprovalState.EXPIRED
    )
    plan.scenarios[0].title = "new scenario content"
    assert service.evaluate_plan(plan, now)["s1"] == EffectiveApprovalState.STALE
    monkeypatch.setattr(
        repo,
        "list_current_for_plan",
        lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError("offline")),
    )
    assert (
        service.evaluate_plan(plan)["s1"] == EffectiveApprovalState.STORAGE_UNAVAILABLE
    )


def test_missing_approval_and_contract_mismatch_are_not_approved(tmp_path):
    contract = tmp_path / "spec.json"
    contract.write_text('{"paths":{}}', encoding="utf-8")
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "contract-state.db"))
    service = PlanningApprovalService(repo, tmp_path)
    plan = make_plan()
    plan.contract_ref = "spec.json"
    assert service.evaluate_plan(plan)["s1"] == EffectiveApprovalState.PROPOSED
    now = datetime.now(UTC)
    plan_hash, contract_hash = service.fingerprint(plan)
    record = PlanningApprovalRecord(
        str(uuid4()),
        plan.plan_id,
        "s1",
        "APPROVED",
        True,
        plan_hash,
        compute_scenario_hash(plan.scenarios[0]),
        "wrong-contract-hash",
        "p",
        "session:id",
        None,
        now,
        now + timedelta(days=1),
    )
    repo.approve_scenario(record)
    assert service.evaluate_plan(plan, now)["s1"] == EffectiveApprovalState.STALE
    record.approval_id = str(uuid4())
    record.scenario_hash = "wrong-scenario-hash"
    record.contract_hash = contract_hash
    repo.approve_scenario(record)
    assert service.evaluate_plan(plan, now)["s1"] == EffectiveApprovalState.STALE


def test_evaluation_uses_one_current_approval_snapshot(tmp_path, monkeypatch):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "snapshot.db"))
    service = PlanningApprovalService(repo)
    plan = make_two_scenario_plan()
    expected = service.fingerprint(plan)[0]
    service.approve_scenarios(plan, "p", ["s1", "s2"], expected, "session")
    original = repo.list_current_for_plan
    reads = []

    def read_once(plan_id):
        reads.append(plan_id)
        return original(plan_id)

    monkeypatch.setattr(repo, "list_current_for_plan", read_once)
    states = service.evaluate_plan(plan)
    assert reads == [plan.plan_id]
    assert states == {
        "s1": EffectiveApprovalState.APPROVED,
        "s2": EffectiveApprovalState.APPROVED,
    }


def test_snapshot_read_failure_marks_every_proposal_unavailable(tmp_path, monkeypatch):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "snapshot-failure.db"))
    service = PlanningApprovalService(repo)
    plan = make_two_scenario_plan()
    plan.scenarios[1].origin = ScenarioOrigin.DETERMINISTIC
    plan.scenarios[1].approval_status = DefinitionStatus.PROPOSED
    monkeypatch.setattr(
        repo,
        "list_current_for_plan",
        lambda _: (_ for _ in ()).throw(sqlite3.OperationalError("offline")),
    )
    states = service.evaluate_plan(plan)
    assert states == {
        "s1": EffectiveApprovalState.STORAGE_UNAVAILABLE,
        "s2": EffectiveApprovalState.PROPOSED,
    }


def test_revoked_approval_state_remains_revoked(tmp_path):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "revoked-state.db"))
    service = PlanningApprovalService(repo)
    plan = make_plan()
    expected = service.fingerprint(plan)[0]
    service.approve_scenarios(plan, "p", ["s1"], expected, "session")
    service.revoke_scenarios(plan, "p", ["s1"], expected, "session")
    assert service.evaluate_plan(plan)["s1"] == EffectiveApprovalState.REVOKED


def test_revoking_never_approved_scenario_raises_domain_error(tmp_path):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "never-approved.db"))
    service = PlanningApprovalService(repo)
    plan = make_plan()
    expected = service.fingerprint(plan)[0]
    with pytest.raises(ApprovalError, match="without a current approval"):
        service.revoke_scenarios(plan, "p", ["s1"], expected, "session")


def test_invalid_persisted_decision_fails_snapshot_closed(tmp_path):
    manager = DatabaseManager(tmp_path / "invalid-decision.db")
    repo = PlanningApprovalRepository(manager)
    service = PlanningApprovalService(repo)
    plan = make_two_scenario_plan()
    from copy import deepcopy

    deterministic = deepcopy(plan.scenarios[0])
    deterministic.scenario_id = "deterministic"
    deterministic.origin = ScenarioOrigin.DETERMINISTIC
    deterministic.approval_status = DefinitionStatus.APPROVED
    plan.scenarios.append(deterministic)
    expected = service.fingerprint(plan)[0]
    service.approve_scenarios(plan, "p", ["s1", "s2"], expected, "session")
    with manager.connection() as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute(
            "UPDATE planning_approvals SET decision='CORRUPTED' "
            "WHERE plan_id=? AND scenario_id='s1' AND is_current=1",
            (plan.plan_id,),
        )

    states = service.evaluate_plan(plan)
    assert states == {
        "s1": EffectiveApprovalState.STORAGE_UNAVAILABLE,
        "s2": EffectiveApprovalState.STORAGE_UNAVAILABLE,
        "deterministic": EffectiveApprovalState.APPROVED,
    }
    overlaid = service.apply_approvals(plan)
    assert all(
        scenario.approval_status != DefinitionStatus.APPROVED
        for scenario in overlaid.scenarios
        if scenario.origin == ScenarioOrigin.AI_PROPOSED
    )
    assert overlaid.scenarios[-1].approval_status == DefinitionStatus.APPROVED
    with pytest.raises(MalformedApprovalRecordError, match="decision is invalid"):
        repo.get_history(plan.plan_id)


@pytest.mark.parametrize(
    ("column", "corrupt_value"),
    [
        ("decided_at", ""),
        ("decided_at", "not-an-iso-date"),
        ("decided_at", "2026-12-17T10:30:00"),
        ("expires_at", ""),
        ("expires_at", "not-an-iso-date"),
        ("expires_at", "2026-12-24T10:30:00"),
    ],
)
def test_malformed_persisted_timestamps_fail_snapshot_closed(
    tmp_path, column, corrupt_value
):
    manager = DatabaseManager(tmp_path / f"corrupt-{column}-{len(corrupt_value)}.db")
    repo = PlanningApprovalRepository(manager)
    service = PlanningApprovalService(repo)
    plan = make_two_scenario_plan()
    from copy import deepcopy

    deterministic = deepcopy(plan.scenarios[0])
    deterministic.scenario_id = "deterministic"
    deterministic.origin = ScenarioOrigin.DETERMINISTIC
    deterministic.approval_status = DefinitionStatus.PROPOSED
    plan.scenarios.append(deterministic)
    expected = service.fingerprint(plan)[0]
    service.approve_scenarios(plan, "p", ["s1", "s2"], expected, "session")
    with manager.connection() as conn:
        conn.execute(
            f"UPDATE planning_approvals SET {column}=? WHERE plan_id=? AND scenario_id=? AND is_current=1",
            (corrupt_value, plan.plan_id, "s1"),
        )

    states = service.evaluate_plan(plan)
    assert states["s1"] == EffectiveApprovalState.STORAGE_UNAVAILABLE
    assert states["s2"] == EffectiveApprovalState.STORAGE_UNAVAILABLE
    assert states[deterministic.scenario_id] == EffectiveApprovalState.PROPOSED
    overlaid = service.apply_approvals(plan)
    assert all(
        scenario.approval_status == DefinitionStatus.PROPOSED
        for scenario in overlaid.scenarios
    )
    with pytest.raises(MalformedApprovalRecordError):
        repo.get_history(plan.plan_id)


def test_contract_content_changes_and_bad_references_fail_closed(tmp_path):
    contract = tmp_path / "contract.json"
    contract.write_text('{"paths":{}}', encoding="utf-8")
    plan = make_plan()
    plan.contract_ref = "contract.json"
    service = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(tmp_path / "contract.db")), tmp_path
    )
    before = service.fingerprint(plan)[0]
    contract.write_text('{"paths":{"/new":{}}}', encoding="utf-8")
    assert service.fingerprint(plan)[0] != before
    for ref in ("../secret.json", "missing.json"):
        plan.contract_ref = ref
        with pytest.raises(ApprovalError):
            compute_contract_hash(plan, tmp_path)


def test_batch_write_rolls_back_after_injected_failure(tmp_path):
    manager = DatabaseManager(tmp_path / "atomic.db")
    repo = PlanningApprovalRepository(manager)
    with manager.connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON planning_approvals WHEN NEW.scenario_id='s2' BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
    now = datetime.now(UTC)
    records = [
        PlanningApprovalRecord(
            f"approval-{sid}",
            "p",
            sid,
            "APPROVED",
            True,
            "ph",
            "sh",
            None,
            "plan",
            "session:id",
            None,
            now,
            now + timedelta(days=1),
        )
        for sid in ("s1", "s2")
    ]
    with pytest.raises(sqlite3.IntegrityError):
        repo.approve_scenarios_batch(records)
    assert repo.list_current_for_plan("p") == []


def test_concurrent_approval_and_revocation_are_serialized(tmp_path):
    db_path = tmp_path / "concurrent.db"
    repo = PlanningApprovalRepository(DatabaseManager(db_path))
    now = datetime.now(UTC)
    initial = PlanningApprovalRecord(
        "initial",
        "p",
        "s",
        "APPROVED",
        True,
        "ph",
        "sh",
        None,
        "plan",
        "session:id",
        None,
        now,
        now + timedelta(days=1),
    )
    repo.approve_scenario(initial)

    def decide(index):
        repository = PlanningApprovalRepository(DatabaseManager(db_path))
        decision = "REVOKED" if index % 2 else "APPROVED"
        record = PlanningApprovalRecord(
            f"decision-{index}",
            "p",
            "s",
            decision,
            True,
            "ph",
            "sh",
            None,
            "plan",
            "session:id",
            None,
            now,
            now + timedelta(days=1) if decision == "APPROVED" else None,
        )
        return repository.approve_scenarios_batch([record])[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(decide, range(20)))
    assert len([r for r in repo.get_history("p", "s") if r.is_current]) == 1
    assert len(repo.get_history("p", "s")) <= 21
    assert len(repo.get_history("p", "s")) >= 2


def test_repository_rejects_naive_record_timestamp_and_does_not_mutate(tmp_path):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "naive.db"))
    naive = PlanningApprovalRecord(
        "kept-id",
        "p",
        "s",
        "APPROVED",
        True,
        "ph",
        "sh",
        None,
        "plan",
        "session:id",
        None,
        datetime.now(),
        datetime.now() + timedelta(days=1),
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        repo.approve_scenario(naive)
    assert naive.approval_id == "kept-id"


def test_service_write_failure_is_domain_error(tmp_path, monkeypatch):
    repo = PlanningApprovalRepository(DatabaseManager(tmp_path / "write-failure.db"))
    service = PlanningApprovalService(repo)
    plan = make_plan()
    expected = service.fingerprint(plan)[0]
    monkeypatch.setattr(
        repo,
        "approve_scenarios_batch",
        lambda _: (_ for _ in ()).throw(
            sqlite3.OperationalError("database unavailable")
        ),
    )
    with pytest.raises(ApprovalStorageError, match="Unable to persist"):
        service.approve_scenarios(plan, "p", ["s1"], expected, "session")


def test_generated_plan_ids_are_unique_and_legacy_id_roundtrips(tmp_path):
    from apiscope.planning.service import TestPlanningService

    spec = tmp_path / "spec.yaml"
    spec.write_text(
        "openapi: 3.0.0\ninfo:\n  title: Same\n  version: '1'\npaths:\n  /health:\n    get:\n      responses:\n        '200':\n          description: ok\n",
        encoding="utf-8",
    )
    service = TestPlanningService()
    first = service.plan_tests(spec_path=spec)
    second = service.plan_tests(spec_path=spec)
    assert first.plan_id.startswith("plan_") and len(first.plan_id) == 37
    assert first.plan_id != second.plan_id
    legacy = make_plan()
    legacy.plan_id = "legacy-plan-id"
    path = tmp_path / "legacy.json"
    service.save_plan(legacy, path)
    assert service.load_plan(path).plan_id == "legacy-plan-id"
