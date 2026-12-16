## 2026-12-16 — Phase 1A CI Smoke Corrections
- Files changed for this correction: `.github/workflows/ci.yml`, `.ai/REPORT.md`.
- Exported `APISCOPE_HOST_PORT=18000` before both Compose starts; Compose maps loopback host 18000 to container 8000, while custom PORT=9090 remains unchanged.
- Fixed SQLite sentinel insertion to supply all required `runs` columns; same project named volume is reused across recreation and sentinel is queried afterward.
- Verified workflow/Compose syntax with `docker compose config -q`; temporary SQLite insert, close/reopen, and sentinel query passed.
- Ruff passed; format check passed (204 files); focused healthz tests 20 passed. Docker runtime was not verified because the local Docker daemon is unavailable.
## 2026-12-16 — Phase 1A Completion: Docker, Compose & CI
- Files changed: `Dockerfile`, `compose.yaml`, `.github/workflows/ci.yml`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- Dockerfile: non-root UID/GID 10001, runtime `PORT` with verified `--db`, stdlib `/healthz` check; Compose uses one localhost-bound service and named SQLite volume.
- CI implements image/config validation, fresh readiness and empty `/api/health`, UID/database checks, SQLite sentinel persistence across recreation, custom port, bounded shutdown, and failure diagnostics/cleanup; not run locally.
- Verification: Ruff passed; format check passed (204 files); healthz focused tests 20 passed; full suite 742 passed in 55.77s.
- Docker Compose config validation passed; Docker daemon unavailable (`docker info` engine pipe error), so local image build and runtime smoke remain unverified.
# REPORT.md — Append-Only Execution Log (Newest on Top)

## 2026-12-16 — Phase 1A-prep Blocker Fix: Startup Database Initialization (`feat/v1-flagship-prep`)
- Files changed: `src/apiscope/data/repositories.py` (new `initialize_database()`), `src/apiscope/web/app.py` (FastAPI lifespan), `tests/integration/test_web_healthz.py` (7 new tests), `.ai/REPORT.md`, `.ai/HANDOFF.md`; no other files touched.
- Design: `initialize_database(db_path)` reuses `DatabaseManager` + `RunRepository` idempotent schema init and closes every SQLite resource in a `finally`; a lifespan in `create_web_app()` calls it before `yield`, catches only `(sqlite3.Error, OSError)`, logs a sanitized warning (exception class name only) and starts degraded — no connection is retained for the app lifetime and `/healthz` stays read-only.
- Tests added (13 existing preserved unchanged): fresh-startup 200 as first request, `/api/health` 404 after startup, degraded 503 for directory/corrupt DB paths with leak assertions, 3 startup/shutdown cycles with Windows cleanup, `TypeError` propagation out of lifespan, `:memory:` unavailable, probe does not create/modify a database.
- Ruff/format: `ruff check .` All checks passed; `ruff format --check .` 204 files already formatted.
- Tests: focused `tests/integration/test_web_healthz.py` 20 passed; `pytest tests -q` 742 passed (735 baseline + 7 new) with `NO_PROXY` unset — as-is this shell shows the same 64 pre-existing `httpx` `InvalidURL` failures caused by `NO_PROXY=...,[::1],::1`.

## 2026-12-16 — Phase 1A-prep: Lightweight `/healthz` Database Readiness (`feat/v1-flagship-prep`)
- Added `check_database_readiness()` to `src/apiscope/data/repositories.py`: read-only URI probe (`SELECT 1` + required-table check), never creates a database, catches only `sqlite3.Error`/`OSError`.
- Added `GET /healthz` to `src/apiscope/web/app.py`: 200 `{"status":"ok","database":"ready"}` / 503 `{"status":"unavailable","database":"error"}`; no SQL, no HealthService/ZombieService/SilentFailureService; `/api/health` unchanged (404 on empty DB).
- Added `tests/integration/test_web_healthz.py` (13 tests: empty/populated DB, access errors, corrupt/missing DB, `/api/health` 404, JSON structure, no path/exception leaks, no analysis services, no SQL in web layer).
- Verified via `.venv`: focused tests 13 passed; `ruff check .` passed; `ruff format --check .` 204 files formatted; `pytest tests -q` 735 passed (722 baseline + 13 new) when `NO_PROXY` is unset — the shell's `NO_PROXY=...,[::1],::1` breaks `httpx` and causes 64 unrelated pre-existing failures.
- Next: human review of `/healthz` (`State: REVIEW_HEALTHZ`) before any Docker/compose/CI work.

## 2026-12-15 — Control Plane Setup & Targeted Cleanup (`feat/v1-flagship-prep`)
- Created `.ai/` control plane (`CONTEXT.md`, `RULES.md`, `REVIEWER.md`, `SPEC.md`, `HANDOFF.md`, `REPORT.md`, `DECISIONS.md`) and replaced root `AGENTS.md`/`GEMINI.md` with pointers; removed root `SPEC.md`.
- Deleted unreferenced `test_out/` (added to `.gitignore`), `TASK_29_RELEASE_ENGINEERING_REPORT.md`, `examples/stockpile_env.yaml`, and 6 unreferenced files in `stockpile_tests/`; kept 13 referenced StockPile files.
- Verified via `.venv`: `ruff check .` (passed), `ruff format --check .` (200 files formatted), `pytest tests -q` (722 passed in 52.68s, 0 warnings).
- Next: Review and approve Step 1 implementation plan in `.ai/HANDOFF.md` (`State: PLAN_REVIEW`).

