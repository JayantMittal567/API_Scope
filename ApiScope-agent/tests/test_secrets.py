"""Tests for exclusive local secret resolution and sanitization."""

from __future__ import annotations

from pathlib import Path

import pytest

from apiscope_agent.models import SecretResolutionError
from apiscope_agent.sanitizer import sanitize_text, sanitize_url_origin_path
from apiscope_agent.secrets import LocalSecretResolver, load_local_secrets_file


def test_secret_resolution_from_file_env_and_prompt(tmp_path: Path) -> None:
    sec_file = tmp_path / "secrets.yaml"
    sec_file.write_text(
        "secrets:\n  FILE_KEY: file_secret_value_123\n", encoding="utf-8"
    )
    file_map = load_local_secrets_file(sec_file)

    prompted_keys: list[str] = []

    def fake_prompt(key: str) -> str:
        prompted_keys.append(key)
        return "prompted_secret_789"

    resolver = LocalSecretResolver(
        local_secrets=file_map,
        environ={
            "ENV_KEY": "env_secret_456",
            "APISCOPE_SECRET_PREFIX_KEY": "prefixed_secret_abc",
        },
        allow_prompt=True,
        prompt_func=fake_prompt,
    )

    env, secret_values = resolver.build_runtime_environment(
        {
            "name": "local-dev",
            "secret_references": {
                "api_key": "secretref:FILE_KEY",
                "bearer_token": "secretref:ENV_KEY",
                "alt_key": "secretref:prefix.key",
                "interactive_tok": "secretref:PROMPT_KEY",
            },
            "variables": {"region": "dev"},
        },
        default_base_url="http://127.0.0.1:8080",
    )

    assert env is not None
    assert env.get("api_key") == "file_secret_value_123"
    assert env.get("bearer_token") == "env_secret_456"
    assert env.get("alt_key") == "prefixed_secret_abc"
    assert env.get("interactive_tok") == "prompted_secret_789"
    assert env.get("base_url") == "http://127.0.0.1:8080"
    assert env.secrets == {"api_key", "bearer_token", "alt_key", "interactive_tok"}
    assert prompted_keys == ["PROMPT_KEY"]
    # Second resolution uses in-memory cache without re-prompting
    assert resolver.resolve_key("secretref:PROMPT_KEY") == "prompted_secret_789"
    assert prompted_keys == ["PROMPT_KEY"]
    assert "file_secret_value_123" in secret_values


def test_secret_resolution_fails_closed_on_missing_or_plaintext_ref() -> None:
    resolver = LocalSecretResolver(local_secrets={}, environ={}, allow_prompt=False)
    with pytest.raises(SecretResolutionError):
        resolver.build_runtime_environment(
            {
                "name": "local",
                "secret_references": {"token": "secretref:MISSING_TOKEN"},
            }
        )

    # Plaintext value inside secret_references is rejected
    with pytest.raises(SecretResolutionError):
        resolver.build_runtime_environment(
            {
                "name": "local",
                "secret_references": {"token": "plaintext_not_secretref"},
            }
        )


def test_secret_redaction_and_url_query_stripping() -> None:
    resolver = LocalSecretResolver(
        local_secrets={"SHORT": "abc", "LONG": "super_secret_token_xyz"},
        environ={},
    )
    env, secrets = resolver.build_runtime_environment(
        {
            "name": "local",
            "secret_references": {
                "short_tok": "secretref:SHORT",
                "long_tok": "secretref:LONG",
            },
        }
    )

    reasons: set[str] = set()
    clean_url = sanitize_url_origin_path(
        "https://user:super_secret_token_xyz@127.0.0.1:8080/items/1?api_key=abc&q=1#frag",
        env=env,
        secret_values=secrets,
        reasons=reasons,
    )
    assert clean_url == "https://127.0.0.1:8080/items/1"
    assert "url_query_or_userinfo_omitted" in reasons

    clean_msg = sanitize_text(
        "Failed with Authorization: Bearer super_secret_token_xyz",
        env=env,
        secret_values=secrets,
        max_bytes=512,
        reasons=reasons,
    )
    assert "super_secret_token_xyz" not in (clean_msg or "")
    assert "secrets_redacted" in reasons

    short_msg = sanitize_text(
        "short secret abc leaked",
        env=env,
        secret_values=secrets,
        max_bytes=512,
        reasons=reasons,
    )
    assert "abc" not in (short_msg or "")


def test_secretref_namespaced_grammar_and_process_secret_isolation(
    tmp_path: Path,
) -> None:
    outside_file = tmp_path / "passwd"
    outside_file.write_text("do-not-read-as-path", encoding="utf-8")

    resolver = LocalSecretResolver(
        local_secrets={
            "qa/api_token": "qa_secret_value_123",
            "svc:v1/alt_key": "alt_secret_value_456",
        },
        environ={
            "ENV_KEY": "allowed_env_secret",
            "APISCOPE_SECRET_QA_ENV_TOKEN": "scoped_env_secret",
            "APISCOPE_CSRF_SECRET": "server-csrf-secret-never-expose",
            "GEMINI_API_KEY": "llm-key-never-expose",
            "AWS_SECRET_ACCESS_KEY": "aws-secret-never-expose",
            "PATH": "/usr/bin",
        },
        allow_prompt=False,
    )

    # Valid opaque namespaced keys resolve in memory
    assert resolver.resolve_key("secretref:qa/api_token") == "qa_secret_value_123"
    assert resolver.resolve_key("secretref:svc:v1/alt_key") == "alt_secret_value_456"
    assert resolver.resolve_key("secretref:qa/env_token") == "scoped_env_secret"
    assert resolver.resolve_key("secretref:ENV_KEY") == "allowed_env_secret"

    # Malformed or path-like secret references are rejected
    for bad_ref in (
        "secretref:",
        "secretref:/etc/passwd",
        "secretref:../passwd",
        "secretref:qa/../prod",
        "secretref:qa/./key",
        "secretref:qa//key",
        "secretref:qa/",
        "secretref:qa\\key",
        "secretref:qa key",
        "secretref:qa/key?x=1",
        f"secretref:{outside_file.as_posix()}",
    ):
        with pytest.raises(SecretResolutionError):
            resolver.resolve_key(bad_ref)

    # Unrelated process secrets cannot be accessed via unprefixed env lookup
    for blocked_env_ref in (
        "secretref:APISCOPE_CSRF_SECRET",
        "secretref:GEMINI_API_KEY",
        "secretref:AWS_SECRET_ACCESS_KEY",
        "secretref:PATH",
    ):
        with pytest.raises(SecretResolutionError):
            resolver.resolve_key(blocked_env_ref)
