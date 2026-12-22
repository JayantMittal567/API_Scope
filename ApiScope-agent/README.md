# ApiScope Local Runner (`apiscope-agent`)

Lightweight, outbound-only HTTPS foreground runner for **ApiScope Cloud** (`Contract v1.0`).

The local runner pairs with an ApiScope Cloud project using a single-use pairing code, polls for immutable job snapshots over TLS, resolves `secretref:<key>` credentials strictly in local memory, enforces explicit local target-origin authorization and redirect revalidation, executes suites/contextual collections/manual checks/offline mutation campaigns using the installed `apiscope` engine, and uploads bounded, sanitized evidence without raw response bodies, raw captures, or credentials.

---

## 1. Installation

Requires **Python 3.11+** and the core `apiscope` package installed from the repository root.

From the repository root virtual environment (Windows PowerShell):

```powershell
# 1. Install core apiscope package (editable)
E:\APIScope\API_Scope\.venv\Scripts\python.exe -m pip install -e E:\APIScope\API_Scope

# 2. Install ApiScope-agent (editable) with dev tools
E:\APIScope\API_Scope\.venv\Scripts\python.exe -m pip install --no-build-isolation -e E:\APIScope\API_Scope\ApiScope-agent[dev]
```

Or on Linux / macOS:

```bash
python -m pip install -e /path/to/API_Scope
python -m pip install --no-build-isolation -e /path/to/API_Scope/ApiScope-agent[dev]
```

Verify installation:

```powershell
apiscope-agent version
```

---

## 2. Configuration

By default, configuration and runtime state are stored at `~/.apiscope-agent/config.yaml` (override with `--config` or `APISCOPE_AGENT_CONFIG`).

See:
- [`config.example.yaml`](config.example.yaml) — sample runner config without real secrets
- [`secrets.example.yaml`](secrets.example.yaml) — sample local secrets mapping for `secretref:<key>`
- [`.env.example`](.env.example) — sample environment variable overrides

### Security Guarantees
- **HTTPS only + TLS verification always enabled:** `http://` cloud URLs and `tls_verify: false` are rejected. Use `--ca-bundle` for private/custom CAs.
- **Explicit local target authorization:** Pairing with a cloud project never grants permission to hit arbitrary local or private URLs. You must authorize exact origins locally (`--allow-target http://127.0.0.1:8080` or `allowed_targets` in `config.yaml`).
- **Redirect revalidation:** Every `3xx` redirect hop is revalidated against the job's authorized target origin; cross-origin, private-IP, and external redirects are blocked.
- **Local-only credentials:** `secretref:<key>` placeholders resolve in order:
  1. Local `secrets_file` (YAML/JSON)
  2. Process environment variable (`<key>` or `APISCOPE_SECRET_<NORMALIZED_KEY>`)
  3. Secure interactive `getpass` prompt (when attached to a TTY and `--prompt-secrets` is active)

---

## 3. CLI Usage

### Pair with a cloud project
Generate a single-use pairing code (`agp_...`) from your ApiScope Cloud project, then run:

```powershell
apiscope-agent pair `
  --cloud-url https://apiscope-cloud.example.com `
  --code agp_your_single_use_pairing_code `
  --allow-target http://127.0.0.1:8080
```

### Manage authorized local target origins
```powershell
apiscope-agent allow-target http://localhost:3000
apiscope-agent revoke-target http://localhost:3000
```

### Start the runner (foreground)
```powershell
apiscope-agent start --allow-target http://127.0.0.1:8080 --secrets-file .\secrets.yaml
```

Useful flags:
- `--once`: Run a single claim/execute/submit cycle (or single idle poll) and exit.
- `--max-jobs N`: Stop cleanly after processing `N` jobs.
- `--read-only`: Enforce local `READ_ONLY` execution regardless of job policy.
- `--prompt-secrets` / `--no-prompt-secrets`: Control interactive secret prompts.

### Inspect status
```powershell
apiscope-agent status
apiscope-agent status --json
```

### Stop a running foreground runner gracefully
From another terminal:
```powershell
apiscope-agent stop
```
Or press `Ctrl+C` in the runner terminal. Active jobs cooperate with cancellation and clean up PID/state files.

---

## 4. Troubleshooting

| Symptom / Error Code | Cause | Resolution |
|---|---|---|
| `Cloud URL must use https://` | `http://` was passed to `--cloud-url` or `config.yaml`. | Use an `https://` cloud URL (and `--ca-bundle` if using an internal CA). |
| `invalid_pairing_code` (HTTP 401) | Pairing code expired (10 min TTL), was already used, or was mistyped. | Generate a fresh single-use pairing code in ApiScope Cloud and re-run `pair`. |
| `contract_version_unsupported` (HTTP 426) | Runner contract (`1.0`) does not match the cloud server. | Upgrade `apiscope-agent` and `apiscope` to compatible versions. |
| `local_target_not_authorized` | Job's `execution_target_origin` is missing or does not match your local `allowed_targets` (e.g., project target was edited in cloud). | Verify the target URL and authorize it explicitly with `apiscope-agent allow-target <origin>`. |
| `secret_resolution_failed` | A `secretref:<key>` could not be found in `secrets_file`, environment variables, or interactive prompt. | Export `<key>` / `APISCOPE_SECRET_<KEY>`, add it to `--secrets-file`, or run with `--prompt-secrets` in an interactive terminal. |
| `snapshot_integrity_failed` | Job `inputs_snapshot` SHA-256 did not match `snapshot_sha256`. | Do not execute; inspect cloud/proxy integrity and re-enqueue the job. |
| `runner_unauthorized` / `Token Revoked: yes` | Runner token was revoked on ApiScope Cloud. | The runner stops accepting work automatically. Generate a new pairing code and re-run `apiscope-agent pair`. |
| `attempt_conflict` / `Outcome Uncertain: yes` | Runner disconnected or exceeded lease TTL (`60s`) before heartbeat/result ack. | Check network connectivity to the cloud; target requests are never automatically re-run. Inspect job status in the cloud UI. |
| `Another runner process is already active` | Another `apiscope-agent start` process holds `runner.pid` for this config. | Run `apiscope-agent stop` or use a separate `--config` path. |

---

## 5. Development & Verification

Run scoped static checks and the agent test suite from `ApiScope-agent/`:

```powershell
E:\APIScope\API_Scope\.venv\Scripts\python.exe -m ruff check .
E:\APIScope\API_Scope\.venv\Scripts\python.exe -m ruff format --check .
E:\APIScope\API_Scope\.venv\Scripts\python.exe -m pytest -v
```
