# HANDOFF.md

- **Task:** Phase 1B — Core Python Bug Fixes & Hardening (`feat/v1-phase-1b-core-hardening`, baseline HEAD `145b3cb`)
- **State:** `REVIEW_AGY`
- **Active Owner:** `Antigravity (agy)`
- **Completed changes (all independently reproduced before editing):**
  1. `src/apiscope/data/repositories.py` — legacy `case_results` migration no longer swallows failures: new `_migrate_case_results_columns()` detects existing columns before `ALTER TABLE`, propagates every SQLite error, and tolerates a duplicate-column error only when the column is present afterwards (concurrent migrator race).
  2. `src/apiscope/definitions/models.py` — `TestDefinition.to_http_request()` now resolves `ApiKeyAuth.value` through the resolver and rebuilds the auth object instead of crashing on the non-string branch.
  3. `README.md` — four proven-incorrect CLI flags corrected against `.venv` `--help`: `guided --env-name`→`--environment`, `serve --db-path`→`--db`, `plan-tests --use-ai`→`--ai`, prose `--allow-mutations`→`--allow-mutation`. No CLI code changed.
- **Skipped / not reproduced:** latency environment comparison (`src/apiscope/analysis/latency_drift.py`) — a 7-case truth table (strict/non-strict × origin/env match, `None`, empty) matched the documented intent, so no source change was made; only characterization tests were added.
- **Explicitly deferred (untouched, per instruction):** `src/apiscope/data/repository.py`, `BaseRepository` and its re-export in `src/apiscope/data/__init__.py`; the duplicate return in `src/apiscope/benchmarking/service.py`.
- **Tests added:** 5 in `tests/unit/test_repositories.py` (legacy migration, idempotent re-init, read-only failure propagation, concurrent-race tolerance, repository round-trip), 2 in `tests/unit/test_definitions.py` (header/query API key resolution with end-to-end placement), 7 parametrized characterization cases in `tests/unit/test_latency_drift.py`.
- **Verification:** `ruff check .` All checks passed; `ruff format --check .` 204 files already formatted; `pytest tests -q` 756 passed (742 baseline + 14 new) with `NO_PROXY` unset; as-is this shell shows 64 failed / 692 passed, identical to the pre-existing baseline failures caused by `NO_PROXY=...,[::1],::1` breaking `httpx`.
- **Remaining limitations:** the concurrent-migration race is exercised by a connection proxy, not by real multi-process contention; migration remains forward-only (no down-migration); `NO_PROXY` shell pollution must be unset to reproduce the full green suite.
- **No staging, commit, or push was performed**; working tree contains only the six modified files listed above.

## Historical — Phase 1A (Docker, Healthcheck and CI)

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
