"""CLI tests for pairing, target authorization, start, stop, and status."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from apiscope_agent import cli
from apiscope_agent.config import pid_file_path, stop_signal_path
from tests.mock_cloud import MockCloudState, build_mock_cloud_app, make_cloud_transport

runner = CliRunner()


def test_cli_pair_allow_target_status_start_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = MockCloudState()
    app = build_mock_cloud_app(state)
    code = state.create_pairing_code("cli-runner")
    cfg_path = tmp_path / "agent" / "config.yaml"

    state.enqueue_job(
        job_type="suite_run",
        inputs_snapshot={
            "execution_target_origin": "http://127.0.0.1:8080",
            "safety_policy": "READ_ONLY",
            "collection": {
                "name": "CLI Suite",
                "module": "cli",
                "tests": [
                    {
                        "name": "health",
                        "module": "cli",
                        "request": {"method": "GET", "url": "{{base_url}}/health"},
                        "assertions": [{"type": "status", "equals": 200}],
                    }
                ],
            },
        },
        execution_target_origin="http://127.0.0.1:8080",
    )

    real_client_cls = cli.CloudRunnerClient
    real_exec_cls = cli.JobExecutor

    def patched_client(*args: object, **kwargs: object) -> Any:
        kwargs["transport"] = make_cloud_transport(app)
        return real_client_cls(*args, **kwargs)

    def patched_exec(*args: object, **kwargs: object) -> Any:
        kwargs["target_transport"] = httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"status": "ok"})
        )
        return real_exec_cls(*args, **kwargs)

    monkeypatch.setattr(cli, "CloudRunnerClient", patched_client)
    monkeypatch.setattr(cli, "JobExecutor", patched_exec)

    res_pair = runner.invoke(
        cli.app,
        [
            "pair",
            "--cloud-url",
            "https://cloud.apiscope.test",
            "--code",
            code,
            "--config",
            str(cfg_path),
        ],
    )
    assert res_pair.exit_code == 0, res_pair.output
    assert "asr_" not in res_pair.output  # Never leak full runner token

    res_allow = runner.invoke(
        cli.app,
        ["allow-target", "http://127.0.0.1:8080", "--config", str(cfg_path)],
    )
    assert res_allow.exit_code == 0, res_allow.output
    assert "http://127.0.0.1:8080" in res_allow.output

    res_start = runner.invoke(
        cli.app,
        ["start", "--config", str(cfg_path), "--once", "--no-prompt-secrets"],
    )
    assert res_start.exit_code == 0, res_start.output
    assert "Runner exited cleanly" in res_start.output

    res_status = runner.invoke(
        cli.app,
        ["status", "--config", str(cfg_path), "--json"],
    )
    assert res_status.exit_code == 0, res_status.output
    parsed_status = json.loads(res_status.output)
    assert parsed_status["config"]["paired"] is True
    assert parsed_status["config"]["runner_token"].endswith("...****")
    assert parsed_status["runtime"]["jobs_completed"] == 1
    assert parsed_status["runtime"]["last_terminal_status"] == "COMPLETED"

    res_revoke = runner.invoke(
        cli.app,
        ["revoke-target", "http://127.0.0.1:8080", "--config", str(cfg_path)],
    )
    assert res_revoke.exit_code == 0

    # Stop command when no runner PID is active cleans up cleanly
    pid_file_path(cfg_path).write_text("99999999", encoding="utf-8")
    res_stop = runner.invoke(cli.app, ["stop", "--config", str(cfg_path)])
    assert res_stop.exit_code == 0
    assert not pid_file_path(cfg_path).exists()
    assert not stop_signal_path(cfg_path).exists()


def test_cli_start_requires_pairing(tmp_path: Path) -> None:
    cfg_path = tmp_path / "missing.yaml"
    res = runner.invoke(cli.app, ["start", "--config", str(cfg_path), "--once"])
    assert res.exit_code == 1
    assert "not paired" in res.output.lower()
