"""Local runner configuration, state persistence, and process control files."""

from __future__ import annotations

import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from apiscope_agent.constants import CONTRACT_VERSION
from apiscope_agent.models import RunnerConfig, RunnerError, RunnerStatusState
from apiscope_agent.policy import normalize_cloud_url, normalize_origin_list

MAX_CONFIG_BYTES = 1_048_576


def default_config_path() -> Path:
    """Resolve the default local runner configuration path."""
    override = os.environ.get("APISCOPE_AGENT_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".apiscope-agent" / "config.yaml"


def state_dir_for(config_path: Path) -> Path:
    """Return the directory holding local state, PID, stop signal, and status."""
    return config_path.expanduser().resolve().parent


def status_file_path(config_path: Path) -> Path:
    return state_dir_for(config_path) / "status.json"


def pid_file_path(config_path: Path) -> Path:
    return state_dir_for(config_path) / "runner.pid"


def stop_signal_path(config_path: Path) -> Path:
    return state_dir_for(config_path) / "stop.signal"


def atomic_write_text(path: Path, content: str, *, mode: int = 0o600) -> None:
    """Atomically write a UTF-8 file inside its parent directory without following symlinks."""
    resolved_parent = path.expanduser().resolve().parent
    resolved_parent.mkdir(parents=True, exist_ok=True)
    if resolved_parent.is_symlink():
        raise RunnerError(
            "Refusing to write inside symlinked directory.", error_code="unsafe_path"
        )
    target = resolved_parent / path.name
    if target.is_symlink():
        raise RunnerError(
            "Refusing to overwrite symlinked config/state file.",
            error_code="unsafe_path",
        )

    temp = resolved_parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    try:
        temp.write_text(content, encoding="utf-8")
        if os.name != "nt":
            os.chmod(temp, mode)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def load_runner_config(config_path: Path) -> RunnerConfig:
    """Load and validate local runner configuration from YAML."""
    path = config_path.expanduser()
    if path.is_symlink():
        raise RunnerError("Config path cannot be a symlink.", error_code="unsafe_path")
    if not path.is_file():
        return RunnerConfig()

    raw_bytes = path.read_bytes()
    if len(raw_bytes) > MAX_CONFIG_BYTES:
        raise RunnerError(
            "Runner configuration exceeds 1 MiB limit.", error_code="invalid_config"
        )
    try:
        data = yaml.safe_load(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise RunnerError(
            f"Malformed runner configuration YAML: {exc}", error_code="invalid_config"
        ) from exc

    if data is None:
        return RunnerConfig()
    if not isinstance(data, dict):
        raise RunnerError(
            "Runner configuration must be a YAML mapping.", error_code="invalid_config"
        )

    if data.get("tls_verify") is False or data.get("insecure") is True:
        raise RunnerError(
            "Disabling TLS verification is strictly forbidden.",
            error_code="insecure_tls_forbidden",
        )

    cloud_url = data.get("cloud_url")
    if cloud_url is not None:
        cloud_url = normalize_cloud_url(str(cloud_url))

    raw_targets = data.get("allowed_targets") or []
    if not isinstance(raw_targets, list) or not all(
        isinstance(t, str) for t in raw_targets
    ):
        raise RunnerError(
            "'allowed_targets' must be a list of origin strings.",
            error_code="invalid_config",
        )
    allowed_targets = normalize_origin_list(raw_targets)

    ca_bundle = data.get("ca_bundle")
    if ca_bundle is not None:
        ca_bundle = str(ca_bundle).strip() or None
        if ca_bundle and not Path(ca_bundle).expanduser().is_file():
            raise RunnerError(
                f"Configured ca_bundle does not exist: '{ca_bundle}'",
                error_code="invalid_config",
            )

    secrets_file = data.get("secrets_file")
    if secrets_file is not None:
        secrets_file = str(secrets_file).strip() or None

    return RunnerConfig(
        cloud_url=cloud_url,
        runner_id=_opt_str(data.get("runner_id")),
        project_id=_opt_str(data.get("project_id")),
        runner_token=_opt_str(data.get("runner_token")),
        contract_version=str(data.get("contract_version") or CONTRACT_VERSION),
        allowed_targets=allowed_targets,
        secrets_file=secrets_file,
        ca_bundle=ca_bundle,
        read_only=bool(data.get("read_only", False)),
        poll_base_interval_s=float(data.get("poll_base_interval_s", 2.0)),
        poll_max_interval_s=float(data.get("poll_max_interval_s", 15.0)),
        poll_jitter_ratio=float(data.get("poll_jitter_ratio", 0.2)),
        heartbeat_interval_s=float(data.get("heartbeat_interval_s", 15.0)),
        lease_ttl_s=float(data.get("lease_ttl_s", 60.0)),
        request_timeout_s=float(data.get("request_timeout_s", 30.0)),
    )


def save_runner_config(config_path: Path, config: RunnerConfig) -> None:
    """Persist local runner configuration safely without storing target secrets."""
    payload: dict[str, Any] = {
        "cloud_url": config.cloud_url,
        "runner_id": config.runner_id,
        "project_id": config.project_id,
        "runner_token": config.runner_token,
        "contract_version": config.contract_version,
        "allowed_targets": normalize_origin_list(config.allowed_targets),
        "secrets_file": config.secrets_file,
        "ca_bundle": config.ca_bundle,
        "read_only": bool(config.read_only),
        "poll_base_interval_s": float(config.poll_base_interval_s),
        "poll_max_interval_s": float(config.poll_max_interval_s),
        "poll_jitter_ratio": float(config.poll_jitter_ratio),
        "heartbeat_interval_s": float(config.heartbeat_interval_s),
        "lease_ttl_s": float(config.lease_ttl_s),
        "request_timeout_s": float(config.request_timeout_s),
    }
    atomic_write_text(config_path, yaml.safe_dump(payload, sort_keys=False), mode=0o600)


def write_status_state(config_path: Path, status: RunnerStatusState) -> None:
    status.updated_at = datetime.now(UTC).isoformat()
    atomic_write_text(
        status_file_path(config_path),
        json.dumps(status.to_dict(), indent=2),
        mode=0o600,
    )


def read_status_state(config_path: Path) -> RunnerStatusState | None:
    path = status_file_path(config_path)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return RunnerStatusState(
        state=str(raw.get("state", "unknown")),
        pid=raw.get("pid") if isinstance(raw.get("pid"), int) else None,
        runner_id=raw.get("runner_id"),
        project_id=raw.get("project_id"),
        cloud_url=raw.get("cloud_url"),
        authorized_targets=list(raw.get("authorized_targets") or []),
        active_job_id=raw.get("active_job_id"),
        active_attempt_id=raw.get("active_attempt_id"),
        last_job_id=raw.get("last_job_id"),
        last_terminal_status=raw.get("last_terminal_status"),
        last_error_code=raw.get("last_error_code"),
        last_error_message=raw.get("last_error_message"),
        outcome_uncertain=bool(raw.get("outcome_uncertain", False)),
        token_revoked=bool(raw.get("token_revoked", False)),
        updated_at=raw.get("updated_at"),
        jobs_completed=int(raw.get("jobs_completed", 0)),
    )


def is_pid_running(pid: int | None) -> bool:
    """Check whether a local process PID appears alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(exit_code)
            ):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
