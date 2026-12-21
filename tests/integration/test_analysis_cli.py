import json
from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from apiscope.cli.main import _analysis_output_path, app
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.data.connection import DatabaseManager
from apiscope.data.repositories import RunRepository


def _seed(path):
    now = datetime.now(UTC)
    case = CaseResult(
        "get item",
        "items",
        [],
        CaseStatus.PASSED,
        True,
        "GET",
        "https://api.example.test/items/1",
        200,
        2,
        {},
        {},
        [],
        {},
        [],
        dispatch_attempted=True,
        assertion_passed=True,
        assertion_evaluation_error=False,
    )
    run = RunResult("run-cli", "test", now, now, 2, 1, 1, 0, 0, 0, [case])
    db = DatabaseManager(path)
    try:
        RunRepository(db).save_run(run)
    finally:
        db.close()


def test_cli_gate_and_export_share_custom_policy_verdict(tmp_path):
    db = tmp_path / "history.db"
    _seed(db)
    runner = CliRunner()
    gate = runner.invoke(
        app, ["gate", "--run-id", "run-cli", "--db", str(db), "--require-baseline"]
    )
    assert gate.exit_code == 2
    gate_data = json.loads(gate.stdout)
    assert gate_data["verdict"] == "INCONCLUSIVE"

    exported = runner.invoke(
        app,
        [
            "export-analysis",
            "--run-id",
            "run-cli",
            "--db",
            str(db),
            "--require-baseline",
        ],
    )
    assert exported.exit_code == 0
    document = json.loads(exported.stdout)
    assert len(document["answers"]) == 8
    gate_answer = next(
        item for item in document["answers"] if item["question_id"] == "quality_gate"
    )
    assert gate_answer["summary_details"]["verdict"] == gate_data["verdict"]

    markdown = runner.invoke(
        app,
        [
            "export-analysis",
            "--run-id",
            "run-cli",
            "--db",
            str(db),
            "--format",
            "markdown",
            "--require-baseline",
        ],
    )
    assert markdown.exit_code == 0
    assert "Tested scope" in markdown.stdout
    assert "Quality gate" in markdown.stdout
    assert "regressions\\_baseline\\_missing" in markdown.stdout


def test_cli_invalid_a6_options_exit_three_without_traceback(tmp_path):
    db = tmp_path / "history.db"
    _seed(db)
    result = CliRunner().invoke(
        app,
        [
            "gate",
            "--run-id",
            "run-cli",
            "--db",
            str(db),
            "--max-regressions",
            "bad",
        ],
    )
    assert result.exit_code == 3
    assert "Traceback" not in result.output
    assert json.loads(result.stderr)["error"] == "invalid_a6_argument"


def test_cli_export_path_checks_traversal_existing_extension_and_symlink_parent(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    assert _analysis_output_path(Path("fresh.json"), "json") == tmp_path / "fresh.json"
    for path, format in (
        (Path("../outside.json"), "json"),
        (Path("missing/child.json"), "json"),
        (Path("wrong.md"), "json"),
    ):
        try:
            _analysis_output_path(path, format)
        except ValueError:
            pass
        else:
            raise AssertionError("unsafe path was accepted")
    (tmp_path / "existing.json").write_text("present", encoding="utf-8")
    try:
        _analysis_output_path(Path("existing.json"), "json")
    except ValueError:
        pass
    else:
        raise AssertionError("existing destination was accepted")

    parent = tmp_path / "linked"
    parent.mkdir()
    original = Path.is_symlink
    monkeypatch.setattr(
        Path, "is_symlink", lambda self: self == parent or original(self)
    )
    try:
        _analysis_output_path(Path("linked/new.json"), "json")
    except ValueError:
        pass
    else:
        raise AssertionError("symlink parent was accepted")
