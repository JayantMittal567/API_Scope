# HANDOFF.md

- **Task:** Step 1 — Phase 1A (Docker, Healthcheck and CI)
- **State:** `REVIEW_AGY`
- **Active Owner:** `Antigravity (agy)`
- **Allowed Files:** `Dockerfile`, `compose.yaml`, `.github/workflows/ci.yml`, `.ai/REPORT.md`, `.ai/HANDOFF.md`
- **Completed (awaiting independent audit):** Phase 1A-prep `GET /healthz` readiness endpoint plus the startup database initialization blocker fix — `src/apiscope/data/repositories.py`, `src/apiscope/web/app.py`, `tests/integration/test_web_healthz.py`.
- **Handoff Notes:** The fresh-startup SQLite initialization defect is addressed: a FastAPI lifespan now runs `initialize_database(config.db_path)` before serving, so a nonexistent configured database is initialized once at startup instead of being reported unavailable. Startup failures on `(sqlite3.Error, OSError)` log a sanitized warning and start the app degraded (`/healthz` → `503`); `TypeError`/`AttributeError`/`RuntimeError` still propagate and fail startup. Docker/compose/CI wiring has not started; do not begin Phase 1B work until this audit closes.

## `/healthz` Contract

`GET /healthz` reports ApiScope application + configured SQLite database readiness only. It never evaluates module health, zombies, or silent failures (`/api/health` keeps that responsibility and still returns 404 when no runs exist).

| Outcome | HTTP | Body |
| --- | --- | --- |
| Database present, readable, initialized | `200` | `{"status": "ok", "database": "ready"}` |
| Missing, unreadable, corrupt, or uninitialized | `503` | `{"status": "unavailable", "database": "error"}` |

- Response is always JSON with exactly the two keys `status` and `database`; no paths, SQL, stack traces, or credentials are exposed.
- Readiness = configured DB file exists, opens read-only, answers `SELECT 1`, and contains the `runs`, `case_results`, and `assertion_results` tables.
- A fresh initialized database with zero runs is ready (`200`); the probe never creates an empty database to disguise an unavailable one.
- Startup lifespan initializes the configured database once before serving; a database that cannot be initialized (directory path, corrupt file, denied access) leaves the app degraded and `/healthz` reports `503`.
- Known limitation: `:memory:` cannot be served after the startup connection closes, so it reports `503`; no long-lived connection is held to mask this.
