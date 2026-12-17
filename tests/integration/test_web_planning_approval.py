import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import PlanningApprovalRepository
from apiscope.definitions.models import DefinitionStatus
from apiscope.planning.approval_service import PlanningApprovalService
from apiscope.planning.models import (
    ScenarioCategory,
    ScenarioOrigin,
    TestPlan,
    TestScenario,
)
from apiscope.planning.service import TestPlanningService
from apiscope.web.app import DashboardConfig, create_web_app
from tests.conftest import AuthenticatedTestClient


def _write_plan(output: Path, scenario_ids=("ai-1",)) -> TestPlan:
    output.mkdir(parents=True, exist_ok=True)
    plan = TestPlan(
        "plan-web",
        "Approval Dashboard",
        "1",
        scenarios=[
            TestScenario(
                scenario_id,
                f"Scenario {scenario_id}",
                "AI proposal",
                ScenarioCategory.WORKFLOW_STATE_TRANSITION,
                origin=ScenarioOrigin.AI_PROPOSED,
                approval_status=DefinitionStatus.APPROVED,
            )
            for scenario_id in scenario_ids
        ],
    )
    TestPlanningService().save_plan(plan, output / "test_plan.json")
    return plan


def _client(tmp_path, scenario_ids=("ai-1",)):
    output = tmp_path / "artifacts"
    plan = _write_plan(output, scenario_ids)
    db_path = tmp_path / "history.db"
    app = create_web_app(
        DashboardConfig(db_path=db_path, base_dir=tmp_path, output_dir=output)
    )
    return AuthenticatedTestClient(app), plan, db_path


def test_dashboard_approval_persists_across_app_restart_and_revokes(tmp_path):
    client, plan, db_path = _client(tmp_path)
    with client:
        page = client.get("/planning")
        assert page.status_code == 200
        assert "plan-web" in page.text
        assert "Scenario ai-1" in page.text
        assert "PROPOSED" in page.text
        expected = PlanningApprovalService(
            PlanningApprovalRepository(DatabaseManager(db_path))
        ).fingerprint(plan)[0]
        approved = client.post(
            "/api/planning/approve",
            json={"expected_plan_hash": expected, "scenario_ids": ["ai-1"]},
        )
        assert approved.status_code == 200, approved.text
        approval_id = approved.json()["approval_ids"][0]
        with DatabaseManager(db_path) as manager:
            record = PlanningApprovalRepository(manager).get_current("plan-web", "ai-1")
        assert record.approval_id == approval_id
        assert record.decision == "APPROVED"
        assert record.actor_session_id.startswith("session:")
        approved_page = client.get("/planning").text
        assert approved_page.count("APPROVED") >= 1
        assert "Expires " in approved_page

    restarted = create_web_app(
        DashboardConfig(
            db_path=db_path, base_dir=tmp_path, output_dir=tmp_path / "artifacts"
        )
    )
    with AuthenticatedTestClient(restarted) as client:
        assert "APPROVED" in client.get("/planning").text
        expected = PlanningApprovalService(
            PlanningApprovalRepository(DatabaseManager(db_path))
        ).fingerprint(plan)[0]
        revoked = client.post(
            "/api/planning/revoke",
            json={"expected_plan_hash": expected, "scenario_ids": ["ai-1"]},
        )
        assert revoked.status_code == 200, revoked.text
        assert client.get("/planning").text.count("REVOKED") >= 1


def test_planning_api_validates_stale_duplicates_and_extra_fields(tmp_path):
    client, plan, db_path = _client(tmp_path, ("ai-1", "ai-2"))
    expected = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(db_path))
    ).fingerprint(plan)[0]
    with client:
        assert client.post("/api/planning/approve", json={}).status_code == 422
        assert (
            client.post(
                "/api/planning/approve",
                json={"expected_plan_hash": expected, "scenario_ids": ["ai-1", "ai-1"]},
            ).status_code
            == 422
        )
        for invalid_ttl in (True, "7", 7.0):
            assert (
                client.post(
                    "/api/planning/approve",
                    json={
                        "expected_plan_hash": expected,
                        "scenario_ids": ["ai-1"],
                        "ttl_days": invalid_ttl,
                    },
                ).status_code
                == 422
            )
        assert (
            client.post(
                "/api/planning/approve",
                json={"expected_plan_hash": expected, "scenario_ids": ["missing"]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/planning/approve",
                json={"expected_plan_hash": "0" * 64, "scenario_ids": ["ai-1"]},
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/planning/approve",
                json={
                    "expected_plan_hash": expected,
                    "scenario_ids": ["ai-1"],
                    "plan_path": "../x",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/planning/approve",
                json={
                    "expected_plan_hash": expected,
                    "scenario_ids": ["ai-1"],
                    "ttl_days": True,
                },
            ).status_code
            == 422
        )


def test_html_approval_form_supports_repeated_scenario_ids(tmp_path):
    client, plan, db_path = _client(tmp_path, ("ai-1", "ai-2"))
    expected = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(db_path))
    ).fingerprint(plan)[0]
    with client:
        page = client.get("/planning").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = client.post(
            "/api/planning/approve",
            content=urlencode(
                [
                    ("csrf_token", csrf),
                    ("expected_plan_hash", expected),
                    ("scenario_ids", "ai-1"),
                    ("scenario_ids", "ai-2"),
                ]
            ),
            headers={
                "accept": "text/html",
                "content-type": "application/x-www-form-urlencoded",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        with DatabaseManager(db_path) as manager:
            records = PlanningApprovalRepository(manager).list_current_for_plan(
                "plan-web"
            )
        assert {record.scenario_id for record in records} == {"ai-1", "ai-2"}


def test_individual_html_approval_uses_default_ttl_and_rejects_invalid_form_ttl(
    tmp_path,
):
    client, _, db_path = _client(tmp_path)
    with client:
        page = client.get("/planning").text
        individual_form = next(
            form
            for form in re.findall(
                r'<form method="POST" action="/api/planning/approve"[^>]*>.*?</form>',
                page,
                re.DOTALL,
            )
            if ">Approve</button>" in form
        )
        assert 'name="ttl_days"' not in individual_form
        form_values = [
            (name, value)
            for name, value in re.findall(
                r'<input type="hidden" name="([^"]+)" value="([^"]*)">',
                individual_form,
            )
        ]
        csrf = next(value for name, value in form_values if name == "csrf_token")
        expected_hash = next(
            value for name, value in form_values if name == "expected_plan_hash"
        )
        assert csrf
        assert re.fullmatch(r"[0-9a-f]{64}", expected_hash)
        invalid = client.post(
            "/api/planning/approve",
            content=urlencode(form_values + [("ttl_days", "7x")]),
            headers={
                "accept": "text/html",
                "content-type": "application/x-www-form-urlencoded",
            },
            follow_redirects=False,
        )
        assert invalid.status_code == 422

        response = client.post(
            "/api/planning/approve",
            content=urlencode(form_values),
            headers={
                "accept": "text/html",
                "content-type": "application/x-www-form-urlencoded",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        with DatabaseManager(db_path) as manager:
            record = PlanningApprovalRepository(manager).get_current("plan-web", "ai-1")
        assert record.decision == "APPROVED"
        assert record.expires_at - record.decided_at == timedelta(days=7)
        assert record.expires_at > datetime.now(UTC)


def test_contract_edit_after_render_rejects_approval_as_stale(tmp_path):
    output = tmp_path / "artifacts"
    plan = _write_plan(output)
    contract = tmp_path / "contract.yaml"
    contract.write_text("openapi: 3.0.0\n", encoding="utf-8")
    plan.contract_ref = contract.name
    TestPlanningService().save_plan(plan, output / "test_plan.json")
    db_path = tmp_path / "history.db"
    client = AuthenticatedTestClient(
        create_web_app(
            DashboardConfig(db_path=db_path, base_dir=tmp_path, output_dir=output)
        )
    )
    expected = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(db_path)), tmp_path
    ).fingerprint(plan)[0]
    contract.write_text("openapi: 3.1.0\n", encoding="utf-8")

    with client:
        response = client.post(
            "/api/planning/approve",
            json={"expected_plan_hash": expected, "scenario_ids": ["ai-1"]},
        )
    assert response.status_code == 409


def test_storage_read_failure_disables_controls_and_fails_closed(tmp_path, monkeypatch):
    client, _, _ = _client(tmp_path)

    def unavailable(*_args, **_kwargs):
        raise sqlite3.OperationalError("private database path")

    monkeypatch.setattr(
        PlanningApprovalRepository, "list_current_for_plan", unavailable
    )
    with client:
        page = client.get("/planning")
        assert page.status_code == 200
        assert "STORAGE_UNAVAILABLE" in page.text
        assert "Approval storage unavailable" in page.text
        assert 'action="/api/planning/approve"' not in page.text


def test_storage_write_failure_returns_generic_503(tmp_path, monkeypatch):
    client, plan, db_path = _client(tmp_path)
    expected = PlanningApprovalService(
        PlanningApprovalRepository(DatabaseManager(db_path))
    ).fingerprint(plan)[0]

    def unavailable(*_args, **_kwargs):
        raise sqlite3.OperationalError("private database path")

    monkeypatch.setattr(
        PlanningApprovalRepository, "approve_scenarios_batch", unavailable
    )
    with client:
        response = client.post(
            "/api/planning/approve",
            json={"expected_plan_hash": expected, "scenario_ids": ["ai-1"]},
        )
    assert response.status_code == 503
    assert "private database path" not in response.text
    assert str(tmp_path) not in response.text


def test_planning_approval_requires_authentication_and_csrf(tmp_path):
    output = tmp_path / "artifacts"
    _write_plan(output)
    app = create_web_app(
        DashboardConfig(
            db_path=tmp_path / "history.db", base_dir=tmp_path, output_dir=output
        )
    )
    with TestClient(app) as client:
        unauthenticated = client.post(
            "/api/planning/approve",
            json={"expected_plan_hash": "0" * 64, "scenario_ids": ["ai-1"]},
        )
        assert unauthenticated.status_code == 401

    client, _, _ = _client(tmp_path)
    with client:
        response = client.post(
            "/api/planning/approve",
            json={"expected_plan_hash": "0" * 64, "scenario_ids": ["ai-1"]},
            headers={"x-csrf-token": "invalid"},
        )
    assert response.status_code == 403
