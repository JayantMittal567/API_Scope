# HANDOFF.md

- **Task:** Step 1 — Phase 1A (Docker, Healthcheck and CI)
- **State:** `REVIEW_AGY`
- **Active Owner:** `Antigravity (agy)`
- **Completed infrastructure files:** `Dockerfile`, `compose.yaml`, `.github/workflows/ci.yml`; control-plane completion recorded in `.ai/REPORT.md` and this file.
- **CLI verification:** `serve --host`, `--port` (`-p`), and `--db`; fresh `/api/health` remains 404, while `/healthz` returns the exact ready JSON after startup DB initialization.
- **Verification:** Ruff passed; formatting passed (204 files); `tests/integration/test_web_healthz.py` 20 passed; full `tests` suite 742 passed (55.77s); `docker compose config -q` passed.
- **Docker runtime:** Docker CLI/Compose are installed, but the Docker daemon is unavailable (Linux engine named pipe missing). Local build and container smoke/persistence/custom-port/shutdown checks were not run; CI implements these checks.
- **Next:** Independent AGY audit of Phase 1A. Do not begin Phase 1B until the Phase 1A audit is complete.

## `/healthz` Contract

`GET /healthz` reports application and configured SQLite readiness only. It does not evaluate module health, zombies, or silent failures; `/api/health` retains that responsibility and returns 404 when no runs exist.

| Outcome | HTTP | Body |
| --- | --- | --- |
| Database present, readable, initialized | `200` | `{"status": "ok", "database": "ready"}` |
| Missing, unreadable, corrupt, or uninitialized | `503` | `{"status": "unavailable", "database": "error"}` |

- The JSON response always has exactly `status` and `database`; it exposes no paths, SQL, stack traces, or credentials.
- Readiness checks the configured DB file read-only, executes `SELECT 1`, and verifies the `runs`, `case_results`, and `assertion_results` tables.
- Startup initializes the configured database once; initialization errors leave the app degraded and `/healthz` returns `503`.
- `:memory:` is not supported for this readiness lifecycle because the startup connection closes before requests are served.
