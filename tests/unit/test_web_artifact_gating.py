"""Phase 2A correction tests: StockPile artifact isolation (Blocker 2).

Stale StockPile-named artifacts must never contaminate an unrelated project's
dashboard, while an explicitly configured StockPile specification keeps loading
its demo artifacts. The /artifacts route must not serve arbitrary project files.
"""

from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path

from apiscope.web.app import DashboardConfig, create_web_app
from tests.conftest import AuthenticatedTestClient as TestClient

_GENERIC_PLAN = {
    "plan_id": "PLAN-GENERIC-1",
    "title": "Generic Plan",
    "summary": {
        "total_scenarios": 1,
        "total_contract_operations": 1,
        "scenarios_by_category": {"CONTRACT": 1},
        "scenarios_by_priority": {"HIGH": 1},
        "scenarios_by_origin": {"DETERMINISTIC": 1, "AI_PROPOSED": 0},
        "approval_summary": {"approved": 1, "proposed": 0},
    },
    "scenarios": [
        {
            "scenario_id": "SC-GENERIC-1",
            "name": "Generic scenario",
            "operation_id": "getHealth",
            "category": "CONTRACT",
            "priority": "HIGH",
            "origin": "DETERMINISTIC",
            "approved": True,
        }
    ],
}

_STALE_STOCKPILE_PLAN = {
    "plan_id": "PLAN-STALE-STOCKPILE",
    "title": "Stale StockPile Plan",
    "summary": {
        "total_scenarios": 205,
        "total_contract_operations": 60,
        "scenarios_by_category": {"CONTRACT": 205},
        "scenarios_by_priority": {"HIGH": 205},
        "scenarios_by_origin": {"DETERMINISTIC": 205, "AI_PROPOSED": 0},
        "approval_summary": {"approved": 205, "proposed": 0},
    },
    "scenarios": [
        {
            "scenario_id": "SC-STALE-1",
            "name": "Stale StockPile scenario",
            "operation_id": "listExpenses",
            "category": "CONTRACT",
            "priority": "HIGH",
            "origin": "DETERMINISTIC",
            "approved": True,
        }
    ],
}

_GENERIC_INTEL = """
project:
  name: Generic Project
  version: 2.0.0
  source_language: python
modules:
  - name: generic_module
    description: Generic module
    endpoints: []
    entities: []
entities: []
endpoints:
  - method: GET
    path: /health
    operation_id: getHealth
    inferred_module: generic_module
    requires_auth: false
    evidence:
      - confidence: 0.99
warnings: []
limitations: []
"""

_STALE_STOCKPILE_INTEL = """
project:
  name: Stale StockPile
  version: 9.9.9
  source_language: python
modules:
  - name: expenses
    description: Stale StockPile module
    endpoints: []
    entities: []
entities: []
endpoints:
  - method: GET
    path: /expenses
    operation_id: listExpenses
    inferred_module: expenses
    requires_auth: true
    evidence:
      - confidence: 0.9
warnings: []
limitations: []
"""

_MINIMAL_SPEC = """
openapi: 3.0.0
info:
  title: Unrelated API
  version: 1.0.0
paths:
  /health:
    get:
      operationId: getHealth
      responses:
        "200":
          description: ok
"""


def _write_stale_stockpile_artifacts(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "stockpile_openapi.yaml").write_text(_MINIMAL_SPEC, encoding="utf-8")
    (directory / "stockpile_test_plan.json").write_text(
        json.dumps(_STALE_STOCKPILE_PLAN), encoding="utf-8"
    )
    (directory / "stockpile_intelligence_report.yaml").write_text(
        _STALE_STOCKPILE_INTEL, encoding="utf-8"
    )


def _visible_html_text(markup: str) -> str:
    """Return visible page text without script/style or dynamic meta attributes."""

    class VisibleTextParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.hidden_depth = 0
            self.parts: list[str] = []

        def handle_starttag(
            self, tag: str, _attrs: list[tuple[str, str | None]]
        ) -> None:
            if tag in {"script", "style"}:
                self.hidden_depth += 1

        def handle_endtag(self, tag: str) -> None:
            if tag in {"script", "style"} and self.hidden_depth:
                self.hidden_depth -= 1

        def handle_data(self, data: str) -> None:
            if not self.hidden_depth:
                self.parts.append(data)

    parser = VisibleTextParser()
    parser.feed(markup)
    return " ".join(parser.parts)


def test_stale_stockpile_artifacts_do_not_override_generic_artifacts(
    tmp_path: Path,
) -> None:
    """Generic project artifacts must win over stale StockPile-named files."""
    out_dir = tmp_path / "artifacts"
    out_dir.mkdir()
    _write_stale_stockpile_artifacts(out_dir)
    (out_dir / "test_plan.json").write_text(json.dumps(_GENERIC_PLAN), encoding="utf-8")
    (out_dir / "intelligence_report.yaml").write_text(_GENERIC_INTEL, encoding="utf-8")

    spec_path = tmp_path / "openapi.yaml"
    spec_path.write_text(_MINIMAL_SPEC, encoding="utf-8")

    cfg = DashboardConfig(
        db_path=tmp_path / "generic.db",
        base_dir=tmp_path,
        output_dir=out_dir,
        spec_path=spec_path,
    )
    client = TestClient(create_web_app(cfg))

    planning = client.get("/planning").text
    assert "SC-GENERIC-1" in planning
    assert "Generic scenario" in planning
    assert "SC-STALE-1" not in planning
    assert "Stale StockPile scenario" not in planning

    intel = client.get("/intelligence").text
    assert "generic_module" in intel
    assert "Stale StockPile" not in intel
    assert "expenses" not in intel


def test_stale_stockpile_artifacts_are_ignored_without_stockpile_spec(
    tmp_path: Path,
) -> None:
    """Without an explicit StockPile specification, StockPile names are never used."""
    out_dir = tmp_path / "artifacts"
    _write_stale_stockpile_artifacts(out_dir)

    cfg = DashboardConfig(
        db_path=tmp_path / "unrelated.db",
        base_dir=tmp_path,
        output_dir=out_dir,
    )
    client = TestClient(create_web_app(cfg))

    planning = client.get("/planning").text
    planning_content = _visible_html_text(planning)
    assert "No test plan available" in planning_content
    for stale_value in (
        "PLAN-STALE-STOCKPILE",
        "Stale StockPile Plan",
        "SC-STALE-1",
        "Stale StockPile scenario",
        "listExpenses",
        "205",
        "60",
    ):
        assert stale_value not in planning_content

    intel = client.get("/intelligence").text
    assert "No project intelligence available" in intel
    assert "Stale StockPile" not in intel
    assert "expenses" not in intel

    overview = client.get("/").text
    assert "OpenAPI definition" not in overview


def test_stale_stockpile_artifacts_in_apiscope_dir_do_not_leak(tmp_path: Path) -> None:
    """A stale StockPile artifact in .apiscope must not contaminate another project."""
    dot_dir = tmp_path / ".apiscope"
    _write_stale_stockpile_artifacts(dot_dir)

    cfg = DashboardConfig(
        db_path=tmp_path / "dot.db",
        base_dir=tmp_path,
        output_dir=tmp_path / "artifacts",
    )
    client = TestClient(create_web_app(cfg))

    assert "No test plan available" in client.get("/planning").text
    assert "No project intelligence available" in client.get("/intelligence").text


def test_explicit_stockpile_specification_still_loads_demo_artifacts(
    tmp_path: Path,
) -> None:
    """An explicitly configured StockPile spec keeps its StockPile-named artifacts."""
    out_dir = tmp_path / "artifacts"
    _write_stale_stockpile_artifacts(out_dir)
    spec_path = out_dir / "stockpile_openapi.yaml"

    cfg = DashboardConfig(
        db_path=tmp_path / "stockpile.db",
        base_dir=tmp_path,
        output_dir=out_dir,
        spec_path=spec_path,
    )
    client = TestClient(create_web_app(cfg))

    planning = client.get("/planning").text
    assert "SC-STALE-1" in planning
    assert "Stale StockPile scenario" in planning
    assert "No test plan available" not in planning

    intel = client.get("/intelligence").text
    assert "expenses" in intel
    assert "generic_module" not in intel


def test_artifacts_route_cannot_serve_project_root_or_stockpile_tests(
    tmp_path: Path,
) -> None:
    """Only configured artifact directories may be served by /artifacts."""
    out_dir = tmp_path / "artifacts"
    out_dir.mkdir()
    (out_dir / "legit_report.json").write_text('{"ok": true}', encoding="utf-8")

    dot_dir = tmp_path / ".apiscope"
    dot_dir.mkdir()
    (dot_dir / "trust_assessment_report.json").write_text("{}", encoding="utf-8")

    stockpile_dir = tmp_path / "stockpile_tests"
    stockpile_dir.mkdir()
    (stockpile_dir / "stockpile_openapi.yaml").write_text(
        _MINIMAL_SPEC, encoding="utf-8"
    )

    (tmp_path / "project_root_secret.json").write_text(
        '{"secret": true}', encoding="utf-8"
    )

    cfg = DashboardConfig(
        db_path=tmp_path / "artifacts.db",
        base_dir=tmp_path,
        output_dir=out_dir,
    )
    client = TestClient(create_web_app(cfg))

    assert client.get("/artifacts/legit_report.json").status_code == 200
    assert client.get("/artifacts/trust_assessment_report.json").status_code == 200

    assert client.get("/artifacts/project_root_secret.json").status_code == 404
    assert client.get("/artifacts/stockpile_openapi.yaml").status_code == 404
