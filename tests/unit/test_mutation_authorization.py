from __future__ import annotations

from types import SimpleNamespace

import pytest

from apiscope.core.exceptions import DefinitionError, ExecutionSafetyError
from apiscope.core.models import HttpMethod, HttpRequest
from apiscope.core.safety import (
    ExecutionMode,
    ExecutionSafetyPolicy,
    authorize_execution_policy,
)
from apiscope.definitions.environment import Environment


def test_read_only_authorization_needs_no_confirmation() -> None:
    policy = authorize_execution_policy(
        server_allow_mutation=False,
        request_allow_mutation=False,
        confirm_isolated_env=False,
        environment_name="production",
        environment_is_production=False,
    )
    assert policy.mode == ExecutionMode.READ_ONLY
    assert not policy.allow_mutations
    assert policy.evaluate(
        request=HttpRequest(method=HttpMethod.GET, url="https://api.example/users")
    ).permitted
    assert not policy.evaluate(
        request=HttpRequest(method=HttpMethod.POST, url="https://api.example/users")
    ).permitted


@pytest.mark.parametrize(
    ("server", "confirm", "name", "metadata"),
    [
        (False, True, "staging", False),
        (True, False, "staging", False),
        (True, True, "production", False),
        (True, True, "staging", True),
        (True, True, " LIVE ", False),
    ],
)
def test_mutation_authorization_rejects_denied_cases(server, confirm, name, metadata):
    with pytest.raises(ExecutionSafetyError):
        authorize_execution_policy(
            server_allow_mutation=server,
            request_allow_mutation=True,
            confirm_isolated_env=confirm,
            environment_name=name,
            environment_is_production=metadata,
        )


def test_authorized_web_policy_allows_mutation_but_not_destructive() -> None:
    policy = authorize_execution_policy(
        server_allow_mutation=True,
        request_allow_mutation=True,
        confirm_isolated_env=True,
        environment_name="staging",
        environment_is_production=False,
    )
    assert policy.evaluate(
        request=HttpRequest(method=HttpMethod.POST, url="https://api.example/users")
    ).permitted
    assert not policy.evaluate(
        request=HttpRequest(method=HttpMethod.DELETE, url="https://api.example/users/1")
    ).permitted
    assert not policy.evaluate(
        request=HttpRequest(method=HttpMethod.GET, url="https://api.example/reset")
    ).permitted
    assert not policy.evaluate(
        request=SimpleNamespace(method="TRACE", url="https://api.example/users")
    ).permitted
    assert not policy.evaluate(
        request=HttpRequest(method=HttpMethod.POST, url="https://api.example/users"),
        environment=Environment(name="staging", is_production=True),
    ).permitted


@pytest.mark.parametrize("bad", ["true", 1, [], None])
def test_authorization_requires_actual_booleans(bad):
    with pytest.raises(ExecutionSafetyError):
        authorize_execution_policy(
            server_allow_mutation=bad,
            request_allow_mutation=False,
            confirm_isolated_env=False,
            environment_name="staging",
            environment_is_production=False,
        )


def test_explicit_environment_production_metadata_loads(tmp_path):
    from apiscope.definitions.environment import load_environment

    path = tmp_path / "production.yaml"
    path.write_text("name: staging\nis_production: true\n", encoding="utf-8")
    assert load_environment(path).is_production
    path.write_text("name: staging\n", encoding="utf-8")
    assert load_environment(path).is_production is False
    path.write_text("name: staging\nis_production: 'true'\n", encoding="utf-8")
    with pytest.raises(DefinitionError):
        load_environment(path)


def test_stage_a_explicit_destructive_false_is_respected():
    policy = ExecutionSafetyPolicy(
        mode=ExecutionMode.PERMIT_ALL,
        allow_mutations=True,
        allow_destructive=False,
    )
    assert policy.allow_mutations and not policy.allow_destructive
    assert policy.clone(mode=ExecutionMode.PERMIT_MUTATIONS).allow_mutations
    assert not policy.clone(mode=ExecutionMode.PERMIT_MUTATIONS).allow_destructive


@pytest.mark.parametrize(
    ("method", "url", "credential", "risk"),
    [
        (
            "DELETE",
            "https://api.example.com/items?tenant_key=synthetic-query-secret",
            "synthetic-query-secret",
            "DESTRUCTIVE",
        ),
        (
            "DELETE",
            "https://api.example.com/items/synthetic-path-secret",
            "synthetic-path-secret",
            "DESTRUCTIVE",
        ),
    ],
)
def test_policy_denial_diagnostic_omits_url_and_credentials(
    method, url, credential, risk
):
    policy = ExecutionSafetyPolicy.read_only()
    result = policy.evaluate(request=SimpleNamespace(method=method, url=url))

    assert not result.permitted
    assert result.risk.value == risk
    assert result.reason is not None
    assert method in result.reason
    assert risk in result.reason
    assert policy.mode.value in result.reason
    assert credential not in result.reason
    assert url not in result.reason
