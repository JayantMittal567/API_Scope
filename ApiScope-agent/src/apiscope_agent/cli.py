"""Lightweight foreground CLI for pairing, starting, stopping, and inspecting ApiScope runner."""

from __future__ import annotations

import json
import signal
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

from apiscope.core.logging_config import redact_sensitive_text
from apiscope_agent import __version__
from apiscope_agent.client import CloudRunnerClient
from apiscope_agent.config import (
    atomic_write_text,
    default_config_path,
    is_pid_running,
    load_runner_config,
    pid_file_path,
    read_status_state,
    save_runner_config,
    stop_signal_path,
)
from apiscope_agent.executor import JobExecutor
from apiscope_agent.models import RunnerError
from apiscope_agent.policy import normalize_cloud_url, normalize_origin_list
from apiscope_agent.runner import RunnerAgent
from apiscope_agent.secrets import LocalSecretResolver, load_local_secrets_file

app = typer.Typer(
    name="apiscope-agent",
    no_args_is_help=True,
    help="ApiScope Local Runner CLI — outbound-only execution agent.",
)


def _fail(exc: Exception) -> typer.Exit:
    msg = redact_sensitive_text(str(exc))
    typer.secho(f"Error: {msg}", fg=typer.colors.RED, err=True)
    return typer.Exit(code=1)


def _read_pid(path: Path) -> int | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


@app.command()
def version() -> None:
    """Print the apiscope-agent CLI version."""
    typer.echo(f"apiscope-agent {__version__}")


@app.command()
def pair(
    cloud_url: Annotated[
        str,
        typer.Option(
            "--cloud-url", help="Base HTTPS URL of the ApiScope Cloud server."
        ),
    ],
    code: Annotated[
        str | None,
        typer.Option(
            "--code", "--pairing-code", help="Single-use pairing code (agp_...)."
        ),
    ] = None,
    allow_target: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-target",
            help="Explicitly authorized local target origin (repeatable, e.g. http://127.0.0.1:8080).",
        ),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option("--config", help="Path to local runner config YAML."),
    ] = None,
    secrets_file: Annotated[
        Path | None,
        typer.Option(
            "--secrets-file", help="Optional path to local secrets YAML/JSON."
        ),
    ] = None,
    ca_bundle: Annotated[
        Path | None,
        typer.Option("--ca-bundle", help="Optional custom CA certificate PEM bundle."),
    ] = None,
) -> None:
    """Pair this local runner with an ApiScope Cloud project using a single-use code."""
    cfg_path = (config_file or default_config_path()).expanduser()
    try:
        existing = load_runner_config(cfg_path)
        norm_cloud = normalize_cloud_url(cloud_url)
        pairing_code = code
        if not pairing_code:
            pairing_code = typer.prompt("Pairing code", hide_input=True)

        ca_path_str = str(ca_bundle.expanduser()) if ca_bundle else existing.ca_bundle
        if ca_path_str and not Path(ca_path_str).is_file():
            raise RunnerError(
                f"CA bundle not found: '{ca_path_str}'", error_code="invalid_config"
            )

        merged_targets = normalize_origin_list(
            list(existing.allowed_targets) + list(allow_target or [])
        )

        with CloudRunnerClient(norm_cloud, ca_bundle=ca_path_str) as client:
            paired = client.pair(pairing_code)

        existing.cloud_url = norm_cloud
        existing.runner_id = paired.runner_id
        existing.project_id = paired.project_id
        existing.runner_token = paired.runner_token
        existing.contract_version = paired.contract_version
        existing.allowed_targets = merged_targets
        if secrets_file is not None:
            existing.secrets_file = str(secrets_file.expanduser())
        existing.ca_bundle = ca_path_str
        existing.poll_base_interval_s = paired.poll_policy.base_interval_s
        existing.poll_max_interval_s = paired.poll_policy.max_interval_s
        existing.poll_jitter_ratio = paired.poll_policy.jitter_ratio
        existing.heartbeat_interval_s = paired.heartbeat_interval_s
        existing.lease_ttl_s = paired.lease_ttl_s

        save_runner_config(cfg_path, existing)
    except Exception as exc:
        raise _fail(exc) from None

    typer.secho(
        f"Paired runner '{existing.runner_id}' with project '{existing.project_id}'.",
        fg=typer.colors.GREEN,
    )
    typer.echo(f"Config saved to: {cfg_path}")
    if not existing.allowed_targets:
        typer.secho(
            "Warning: no local targets authorized yet. Authorize your target origin "
            "before starting jobs via 'apiscope-agent allow-target <origin>' or "
            "'apiscope-agent start --allow-target <origin>'.",
            fg=typer.colors.YELLOW,
        )


@app.command("allow-target")
def allow_target_cmd(
    origin: Annotated[
        str, typer.Argument(help="Local target origin (e.g. http://127.0.0.1:8080).")
    ],
    config_file: Annotated[
        Path | None,
        typer.Option("--config", help="Path to local runner config YAML."),
    ] = None,
) -> None:
    """Authorize a local target origin in the runner configuration."""
    cfg_path = (config_file or default_config_path()).expanduser()
    try:
        cfg = load_runner_config(cfg_path)
        cfg.allowed_targets = normalize_origin_list([*cfg.allowed_targets, origin])
        save_runner_config(cfg_path, cfg)
    except Exception as exc:
        raise _fail(exc) from None
    typer.secho(
        f"Authorized local target origins: {', '.join(cfg.allowed_targets)}",
        fg=typer.colors.GREEN,
    )


@app.command("revoke-target")
def revoke_target_cmd(
    origin: Annotated[str, typer.Argument(help="Local target origin to remove.")],
    config_file: Annotated[
        Path | None,
        typer.Option("--config", help="Path to local runner config YAML."),
    ] = None,
) -> None:
    """Remove a local target origin from the runner authorization allowlist."""
    cfg_path = (config_file or default_config_path()).expanduser()
    try:
        cfg = load_runner_config(cfg_path)
        target_norm = normalize_origin_list([origin])[0]
        cfg.allowed_targets = [t for t in cfg.allowed_targets if t != target_norm]
        save_runner_config(cfg_path, cfg)
    except Exception as exc:
        raise _fail(exc) from None
    typer.secho(
        f"Removed '{target_norm}' from authorized local targets.", fg=typer.colors.GREEN
    )


@app.command()
def start(
    config_file: Annotated[
        Path | None,
        typer.Option("--config", help="Path to local runner config YAML."),
    ] = None,
    allow_target: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-target",
            help="Explicitly authorized local target origin for this run (repeatable).",
        ),
    ] = None,
    secrets_file: Annotated[
        Path | None,
        typer.Option("--secrets-file", help="Path to local secrets YAML/JSON."),
    ] = None,
    ca_bundle: Annotated[
        Path | None,
        typer.Option("--ca-bundle", help="Optional custom CA certificate PEM bundle."),
    ] = None,
    prompt_secrets: Annotated[
        bool | None,
        typer.Option(
            "--prompt-secrets/--no-prompt-secrets",
            help="Prompt interactively for unresolved secretref keys when attached to a TTY.",
        ),
    ] = None,
    read_only: Annotated[
        bool,
        typer.Option("--read-only", help="Enforce local READ_ONLY execution policy."),
    ] = False,
    once: Annotated[
        bool,
        typer.Option(
            "--once", help="Poll once (and execute at most one job), then exit."
        ),
    ] = False,
    max_jobs: Annotated[
        int | None,
        typer.Option("--max-jobs", min=1, help="Stop after executing N jobs."),
    ] = None,
) -> None:
    """Start the local runner in the foreground."""
    cfg_path = (config_file or default_config_path()).expanduser()
    try:
        cfg = load_runner_config(cfg_path)
        if not cfg.is_paired():
            raise RunnerError(
                "Runner is not paired. Run 'apiscope-agent pair --cloud-url ... --code ...' first.",
                error_code="runner_not_paired",
            )

        pid_path = pid_file_path(cfg_path)
        existing_pid = _read_pid(pid_path)
        if existing_pid is not None and is_pid_running(existing_pid):
            raise RunnerError(
                f"Another runner process is already active (PID {existing_pid}).",
                error_code="runner_already_running",
            )

        authorized_targets = normalize_origin_list(
            list(cfg.allowed_targets) + list(allow_target or [])
        )
        if not authorized_targets:
            typer.secho(
                "Warning: no local target origins are authorized; all jobs will fail closed "
                "until a target is authorized with --allow-target.",
                fg=typer.colors.YELLOW,
            )

        effective_secrets_path = secrets_file or (
            Path(cfg.secrets_file) if cfg.secrets_file else None
        )
        local_secrets = (
            load_local_secrets_file(effective_secrets_path)
            if effective_secrets_path is not None
            else {}
        )
        allow_prompt = (
            prompt_secrets if prompt_secrets is not None else sys.stdin.isatty()
        )
        resolver = LocalSecretResolver(
            local_secrets=local_secrets,
            allow_prompt=allow_prompt,
        )
        effective_ca = str(ca_bundle.expanduser()) if ca_bundle else cfg.ca_bundle
        effective_read_only = read_only or cfg.read_only

        executor = JobExecutor(
            allowed_targets=authorized_targets,
            secret_resolver=resolver,
            local_read_only=effective_read_only,
        )

        with CloudRunnerClient(
            cfg.cloud_url or "",
            runner_token=cfg.runner_token,
            ca_bundle=effective_ca,
            timeout_s=cfg.request_timeout_s,
        ) as client:
            agent = RunnerAgent(
                config=cfg,
                client=client,
                executor=executor,
                config_path=cfg_path,
            )

            def _handle_sig(_signum: int, _frame: object) -> None:
                agent.request_stop()

            prev_int = signal.getsignal(signal.SIGINT)
            prev_term = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)
            try:
                typer.echo(
                    f"Starting ApiScope runner '{cfg.runner_id}' "
                    f"(targets={authorized_targets or ['<none>']}, read_only={effective_read_only})"
                )
                final_state = agent.run_forever(once=once, max_jobs=max_jobs)
            finally:
                signal.signal(signal.SIGINT, prev_int)
                signal.signal(signal.SIGTERM, prev_term)

        if final_state.token_revoked:
            typer.secho(
                "Runner stopped: cloud token was revoked. Re-pair with a new pairing code.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=2)
        typer.echo(f"Runner exited cleanly (state={final_state.state}).")
    except typer.Exit:
        raise
    except Exception as exc:
        raise _fail(exc) from None


@app.command()
def stop(
    config_file: Annotated[
        Path | None,
        typer.Option("--config", help="Path to local runner config YAML."),
    ] = None,
    wait_seconds: Annotated[
        float,
        typer.Option(
            "--wait-seconds",
            min=0.0,
            max=60.0,
            help="Seconds to wait for graceful exit.",
        ),
    ] = 5.0,
) -> None:
    """Signal a running foreground runner process to stop gracefully."""
    cfg_path = (config_file or default_config_path()).expanduser()
    pid_path = pid_file_path(cfg_path)
    sig_path = stop_signal_path(cfg_path)

    pid = _read_pid(pid_path)
    if pid is None or not is_pid_running(pid):
        pid_path.unlink(missing_ok=True)
        sig_path.unlink(missing_ok=True)
        typer.echo("No active foreground runner process found.")
        return

    try:
        atomic_write_text(sig_path, "stop\n", mode=0o600)
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline and is_pid_running(pid):
            time.sleep(0.1)
        if not is_pid_running(pid):
            typer.secho(
                f"Runner process (PID {pid}) stopped gracefully.", fg=typer.colors.GREEN
            )
        else:
            typer.secho(
                f"Stop signal written for PID {pid}; process is finishing cooperative shutdown.",
                fg=typer.colors.YELLOW,
            )
    except Exception as exc:
        raise _fail(exc) from None


@app.command()
def status(
    config_file: Annotated[
        Path | None,
        typer.Option("--config", help="Path to local runner config YAML."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable status JSON (no secrets)."),
    ] = False,
) -> None:
    """Inspect local runner pairing, authorization, and process status."""
    cfg_path = (config_file or default_config_path()).expanduser()
    try:
        cfg = load_runner_config(cfg_path)
    except Exception as exc:
        raise _fail(exc) from None

    runtime = read_status_state(cfg_path)
    pid = _read_pid(pid_file_path(cfg_path))
    alive = is_pid_running(pid)

    payload = {
        "config_path": str(cfg_path),
        "config": cfg.to_safe_summary(),
        "process_running": alive,
        "pid": pid if alive else None,
        "runtime": runtime.to_dict() if runtime else None,
    }
    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return

    typer.echo(f"Config: {cfg_path}")
    typer.echo(f"Paired: {'yes' if cfg.is_paired() else 'no'}")
    if cfg.is_paired():
        typer.echo(f"Cloud URL: {cfg.cloud_url}")
        typer.echo(f"Runner ID: {cfg.runner_id}")
        typer.echo(f"Project ID: {cfg.project_id}")
        typer.echo(f"Token: {cfg.masked_token()}")
    typer.echo(
        f"Authorized Targets: {', '.join(cfg.allowed_targets) if cfg.allowed_targets else '<none>'}"
    )
    typer.echo(f"Process Running: {'yes (PID ' + str(pid) + ')' if alive else 'no'}")
    if runtime:
        typer.echo(f"Last State: {runtime.state}")
        if runtime.last_job_id:
            typer.echo(
                f"Last Job: {runtime.last_job_id} ({runtime.last_terminal_status})"
            )
        if runtime.outcome_uncertain:
            typer.secho("Outcome Uncertain: yes", fg=typer.colors.YELLOW)
        if runtime.token_revoked:
            typer.secho("Token Revoked: yes (re-pair required)", fg=typer.colors.RED)
        if runtime.last_error_code:
            typer.echo(
                f"Last Error: {runtime.last_error_code}"
                + (
                    f" — {runtime.last_error_message}"
                    if runtime.last_error_message
                    else ""
                )
            )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
