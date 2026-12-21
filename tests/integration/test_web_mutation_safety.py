"""Web execution authorization and mutation containment regressions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from apiscope.core.executor import RequestExecutor, TargetAccessPolicy
from apiscope.core.run_service import RunService
from apiscope.web import DashboardConfig, create_web_app
from tests.conftest import AuthenticatedTestClient


def _suite(tmp_path: Path, method: str = "DELETE") -> Path:
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "name: mutation probe\n"
        "module: users\n"
        "tests:\n"
        "  - name: operation\n"
        "    module: users\n"
        "    request:\n"
        f"      method: {method}\n"
        "      url: https://api.example.invalid/users/1\n"
        "    assertions:\n"
        "      - type: status\n"
        "        equals: 204\n",
        encoding="utf-8",
    )
    return suite


def _client(
    tmp_path: Path, *, allow_mutation: bool, executor: MagicMock | RequestExecutor
):
    cfg = DashboardConfig(
        db_path=tmp_path / "history.db",
        base_dir=tmp_path,
        allow_mutation=allow_mutation,
    )
    return AuthenticatedTestClient(
        create_web_app(cfg, run_service=RunService(executor=executor))
    )


def test_server_ceiling_blocks_injected_permissive_run_service(tmp_path: Path) -> None:
    executor = MagicMock()
    # The injected service's default policy is permissive. The server ceiling wins.
    with _client(tmp_path, allow_mutation=False, executor=executor) as client:
        response = client.post(
            "/api/runs",
            json={
                "suite_path": str(_suite(tmp_path, "POST")),
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert response.status_code == 403
    executor.execute.assert_not_called()


def test_server_production_blocks_selected_development_for_sync_run(
    tmp_path: Path,
) -> None:
    sent = []
    suite = _suite(tmp_path, "POST")
    environment_file = tmp_path / "development.yaml"
    environment_file.write_text(
        "name: development\nis_production: false\nvariables: {}\n",
        encoding="utf-8",
    )
    cfg = DashboardConfig(
        db_path=tmp_path / "history.db",
        base_dir=tmp_path,
        allow_mutation=True,
        environment_name=" Production ",
    )
    executor = RequestExecutor(
        transport=httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(200)
        ),
        policy=TargetAccessPolicy(allowed_hosts={"api.example.invalid"}),
    )
    with AuthenticatedTestClient(
        create_web_app(cfg, run_service=RunService(executor=executor))
    ) as client:
        response = client.post(
            "/api/runs",
            json={
                "suite_path": suite.name,
                "env_file": environment_file.name,
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert response.status_code == 403
    assert sent == []


def test_authorized_web_mutation_still_blocks_destructive_operation(
    tmp_path: Path,
) -> None:
    executor = MagicMock()
    with _client(tmp_path, allow_mutation=True, executor=executor) as client:
        response = client.post(
            "/api/runs",
            json={
                "suite_path": str(_suite(tmp_path)),
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert response.status_code == 201
    assert response.json()["skipped_tests"] == 1
    executor.execute.assert_not_called()


@pytest.mark.parametrize("environment_name", ["prod", "production", "live"])
def test_production_aliases_block_web_mutation_before_outbound_call(
    tmp_path: Path, environment_name: str
) -> None:
    executor = MagicMock()
    env_file = tmp_path / "environment.yaml"
    env_file.write_text(f"name: {environment_name}\n", encoding="utf-8")
    with _client(tmp_path, allow_mutation=True, executor=executor) as client:
        response = client.post(
            "/api/runs",
            json={
                "suite_path": str(_suite(tmp_path, "POST")),
                "env_file": str(env_file),
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert response.status_code == 403
    executor.execute.assert_not_called()


def test_loaded_production_metadata_blocks_web_mutation(tmp_path: Path) -> None:
    executor = MagicMock()
    env_file = tmp_path / "environment.yaml"
    env_file.write_text("name: staging\nis_production: true\n", encoding="utf-8")
    with _client(tmp_path, allow_mutation=True, executor=executor) as client:
        response = client.post(
            "/api/runs",
            json={
                "suite_path": str(_suite(tmp_path, "POST")),
                "env_file": str(env_file),
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert response.status_code == 403
    executor.execute.assert_not_called()


@pytest.mark.parametrize(
    "extra_payload",
    [
        {"allow_mutation": "true"},
        {"unexpected": "value"},
    ],
)
def test_run_api_rejects_non_boolean_flags_and_extra_fields(
    tmp_path: Path, extra_payload: dict[str, object]
) -> None:
    executor = MagicMock()
    payload: dict[str, object] = {"suite_path": str(_suite(tmp_path, "GET"))}
    payload.update(extra_payload)
    with _client(tmp_path, allow_mutation=True, executor=executor) as client:
        response = client.post("/api/runs", json=payload)
    assert response.status_code == 422
    executor.execute.assert_not_called()


def test_guided_run_remains_preview_only_even_when_mutation_is_authorized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import apiscope.web.app as web_app

    seen: list[object] = []

    class PreviewOnlyWorkflow:
        def run_guided_workflow(self, options):
            seen.append(options)
            return SimpleNamespace(manifest=SimpleNamespace(to_dict=lambda: {}))

    monkeypatch.setattr(web_app, "GuidedWorkflowService", PreviewOnlyWorkflow)
    cfg = DashboardConfig(
        db_path=tmp_path / "guided.db",
        base_dir=Path.cwd(),
        spec_path=Path("sample_app/openapi.yaml"),
        allow_mutation=True,
    )
    with AuthenticatedTestClient(create_web_app(cfg)) as client:
        response = client.post(
            "/api/guided/run",
            json={
                "spec_path": "sample_app/openapi.yaml",
                "environment_name": "staging",
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )

    assert response.status_code == 200
    assert len(seen) == 1
    assert seen[0].execute is False
    assert seen[0].preview_only is True
    assert seen[0].approval_workspace_root == cfg.base_dir
    assert seen[0].approval_workspace_root == cfg.base_dir


def test_guided_run_rejects_unexpected_fields(tmp_path: Path) -> None:
    cfg = DashboardConfig(db_path=tmp_path / "guided-extra.db", base_dir=Path.cwd())
    with AuthenticatedTestClient(create_web_app(cfg)) as client:
        response = client.post(
            "/api/guided/run",
            json={"spec_path": "sample_app/openapi.yaml", "extra": True},
        )
    assert response.status_code == 422


def test_web_run_checks_redirect_at_dispatch(tmp_path):
    calls = []

    def redirect(request):
        calls.append(request.url.path)
        return httpx.Response(307, headers={"Location": "/reset"})

    with (
        RequestExecutor(transport=httpx.MockTransport(redirect)) as executor,
        _client(tmp_path, allow_mutation=True, executor=executor) as client,
    ):
        response = client.post(
            "/api/runs",
            json={
                "suite_path": str(_suite(tmp_path, "POST")),
                "allow_mutation": True,
                "confirm_isolated_env": True,
            },
        )
    assert response.status_code == 201
    assert response.json()["error_tests"] == 1
    assert calls == ["/users/1"]
