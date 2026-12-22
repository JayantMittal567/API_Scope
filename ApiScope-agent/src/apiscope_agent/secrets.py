"""Exclusive in-memory local secret resolution for secretref:<key> references."""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from apiscope.definitions.environment import Environment, parse_secret_reference
from apiscope_agent.constants import SECRETREF_PREFIX
from apiscope_agent.models import SecretResolutionError

_MAX_SECRETS_FILE_BYTES = 1_048_576
_DIRECT_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_PROCESS_ENV_PREFIXES = (
    "APISCOPE_",
    "GEMINI_",
    "OPENAI_",
    "GROQ_",
    "AWS_",
    "AZURE_",
    "GOOGLE_",
    "GCP_",
    "GITHUB_",
    "NPM_",
    "DOCKER_",
    "SSH_",
    "KUBE",
)
_RESERVED_PROCESS_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "USERNAME",
        "USERPROFILE",
        "SHELL",
        "PWD",
        "COMSPEC",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "LANG",
        "LC_ALL",
        "TERM",
        "HOSTNAME",
        "OS",
    }
)


def _validate_secret_key(raw_ref: str) -> str:
    key = parse_secret_reference(raw_ref)
    if key is None:
        raise SecretResolutionError(
            "Invalid secret reference key format; refusing resolution."
        )
    return key


def _is_allowed_direct_env_key(key: str) -> bool:
    if not _DIRECT_ENV_KEY_RE.fullmatch(key):
        return False
    upper = key.upper()
    if upper in _RESERVED_PROCESS_ENV_NAMES:
        return False
    return not upper.startswith(_RESERVED_PROCESS_ENV_PREFIXES)


def load_local_secrets_file(path: Path) -> dict[str, str]:
    """Load key->secret mapping from a local YAML or JSON file (never synced to cloud)."""
    resolved = path.expanduser()
    if resolved.is_symlink():
        raise SecretResolutionError("Secrets file cannot be a symlink.")
    if not resolved.is_file():
        raise SecretResolutionError(f"Local secrets file not found: '{resolved}'.")
    raw_bytes = resolved.read_bytes()
    if len(raw_bytes) > _MAX_SECRETS_FILE_BYTES:
        raise SecretResolutionError("Local secrets file exceeds 1 MiB limit.")

    try:
        text = raw_bytes.decode("utf-8")
        if resolved.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = yaml.safe_load(text)
    except Exception as exc:
        raise SecretResolutionError(f"Malformed local secrets file: {exc}") from exc

    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SecretResolutionError("Local secrets file must contain a mapping.")
    if "secrets" in data and isinstance(data["secrets"], dict) and len(data) == 1:
        data = data["secrets"]

    result: dict[str, str] = {}
    for k, v in data.items():
        if not isinstance(k, str) or not k.strip():
            raise SecretResolutionError("Secret key names must be non-empty strings.")
        if v is None:
            continue
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            raise SecretResolutionError(f"Secret value for '{k}' must be scalar.")
        val = str(v)
        if val:
            result[k.strip()] = val
    return result


@dataclass
class LocalSecretResolver:
    """Resolves secretref:<key> purely in memory from local sources or secure prompts."""

    local_secrets: dict[str, str] = field(default_factory=dict, repr=False)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)
    allow_prompt: bool = False
    prompt_func: Callable[[str], str] | None = field(default=None, repr=False)
    _prompt_cache: dict[str, str] = field(default_factory=dict, repr=False)

    def resolve_key(self, secret_ref: str) -> str:
        """Resolve a single 'secretref:<key>' reference in memory."""
        key = _validate_secret_key(secret_ref)

        # 1. Explicit local secrets mapping / file
        if key in self.local_secrets and self.local_secrets[key]:
            return self.local_secrets[key]

        # 2. Session-local in-memory prompt cache
        if key in self._prompt_cache and self._prompt_cache[key]:
            return self._prompt_cache[key]

        # 3. Local process environment variables (guarded against unrelated process secrets)
        if _is_allowed_direct_env_key(key):
            env_val = self.environ.get(key)
            if env_val:
                return env_val

        normalized = re.sub(r"[^A-Za-z0-9]", "_", key).upper()
        prefixed_val = self.environ.get(f"APISCOPE_SECRET_{normalized}")
        if prefixed_val:
            return prefixed_val

        # 4. Secure interactive prompt (only when enabled & TTY or test prompt injected)
        if self.allow_prompt and (self.prompt_func is not None or sys.stdin.isatty()):
            prompter = self.prompt_func or (
                lambda k: getpass.getpass(f"Enter local secret for '{k}': ")
            )
            entered = prompter(key)
            if isinstance(entered, str) and entered:
                self._prompt_cache[key] = entered
                return entered

        raise SecretResolutionError(
            f"Secret reference '{secret_ref}' could not be resolved locally. "
            "Set it in your local environment, secrets file, or run interactively."
        )

    def build_runtime_environment(
        self,
        environment_snapshot: dict[str, Any] | None,
        *,
        default_base_url: str | None = None,
    ) -> tuple[Environment | None, list[str]]:
        """Build an in-memory Environment from a snapshot and return resolved secret values.

        Plaintext secrets in environment_snapshot.secret_references are rejected.
        """
        if environment_snapshot is None:
            if default_base_url:
                return (
                    Environment(
                        name="local",
                        variables={"base_url": default_base_url},
                        secrets=set(),
                        is_production=False,
                    ),
                    [],
                )
            return None, []

        if not isinstance(environment_snapshot, dict):
            raise SecretResolutionError("environment_snapshot must be a mapping.")

        raw_name = environment_snapshot.get("name")
        env_name = (
            str(raw_name).strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else "local"
        )
        is_prod = environment_snapshot.get("is_production", False)
        if type(is_prod) is not bool:
            raise SecretResolutionError(
                "environment_snapshot.is_production must be boolean."
            )

        resolved_vars: dict[str, Any] = {}
        secret_names: set[str] = set()
        resolved_secret_values: list[str] = []

        raw_secrets = environment_snapshot.get("secrets") or []
        if not isinstance(raw_secrets, (list, set, tuple)):
            raise SecretResolutionError("environment_snapshot.secrets must be a list.")
        declared_secrets = {str(s).strip() for s in raw_secrets if str(s).strip()}

        # Support B1 cloud format (`secret_references`) and/or `variables` dict
        secret_refs = environment_snapshot.get("secret_references")
        if secret_refs is not None:
            if not isinstance(secret_refs, dict):
                raise SecretResolutionError(
                    "environment_snapshot.secret_references must be a mapping."
                )
            for var_name, ref_value in secret_refs.items():
                if not isinstance(var_name, str) or not var_name.strip():
                    raise SecretResolutionError(
                        "Invalid variable name in secret_references."
                    )
                if not isinstance(ref_value, str) or not ref_value.startswith(
                    SECRETREF_PREFIX
                ):
                    raise SecretResolutionError(
                        f"Variable '{var_name}' in secret_references must use secretref:<key>."
                    )
                secret_val = self.resolve_key(ref_value)
                resolved_vars[var_name] = secret_val
                secret_names.add(var_name)
                resolved_secret_values.append(secret_val)

        raw_variables = environment_snapshot.get("variables")
        if raw_variables is not None:
            if not isinstance(raw_variables, dict):
                raise SecretResolutionError(
                    "environment_snapshot.variables must be a mapping."
                )
            for var_name, val in raw_variables.items():
                if not isinstance(var_name, str) or not var_name.strip():
                    raise SecretResolutionError(
                        "Invalid variable name in environment_snapshot."
                    )
                if isinstance(val, str) and val.startswith(SECRETREF_PREFIX):
                    secret_val = self.resolve_key(val)
                    resolved_vars[var_name] = secret_val
                    secret_names.add(var_name)
                    resolved_secret_values.append(secret_val)
                else:
                    if var_name in declared_secrets:
                        raise SecretResolutionError(
                            f"Declared secret '{var_name}' must use a secretref:<key> placeholder."
                        )
                    resolved_vars[var_name] = val

        secret_names.update(declared_secrets)
        if (
            default_base_url
            and "base_url" not in resolved_vars
            and "base_url" not in secret_names
        ):
            resolved_vars["base_url"] = default_base_url

        env = Environment(
            name=env_name,
            variables=resolved_vars,
            secrets=secret_names,
            is_production=is_prod,
        )
        # Deduplicate longest-first for safe text redaction
        unique_secrets = sorted(
            {s for s in resolved_secret_values if s},
            key=len,
            reverse=True,
        )
        return env, unique_secrets
