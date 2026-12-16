# HANDOFF.md

- **Task:** Phase 2A — Final Evidence-Integrity Corrections (`feat/v1-phase-2a-dashboard-config`, baseline HEAD `7f7c096`)
- **State:** `REVIEW_GPT`
- **Active Owner:** `REVIEW_GPT`
- **Modified files (exact, this pass):** `src/apiscope/web/data_loader.py`, `src/apiscope/web/templates.py`, `src/apiscope/core/executor.py`, `src/apiscope/execution/service.py`, `src/apiscope/execution/models.py`, `tests/unit/test_web_overview_operation_metrics.py`, `tests/unit/test_dispatch_evidence.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- **1 — list_runs failure vs empty history (`web/data_loader.py`, `web/templates.py`):** a successfully retrieved empty list is genuinely "no runs recorded" (every documented operation untested, `data_state="no_run"`, unchanged). When `repo.list_runs()` raises, `run_history_available=False`, `evidence_available=False`, `data_state="history_unavailable"` and every coverage count and percentage is `None` (Not assessed) with an empty issue summary — no false no-run state and no fabricated zero coverage.
- **2 — unknown per-case dispatch evidence (`web/data_loader.py`, `web/templates.py`):** `_dispatch_evidence_state()` returns attempted (response code present, or marker `True`), not-dispatched (marker `False`, or SKIPPED/BLOCKED) or unknown (attemptable status, no response code, marker `None`). An operation whose only evidence is unknown is excluded from attempted, blocked and untested, counted in `unknown_dispatch_ops`, and makes coverage Not Assessed with an explicit message; known attempted evidence for the same operation still wins, so valid metrics are preserved when all relevant evidence is known. This covers legacy persisted rows (NULL column) and unmarked custom executor exceptions.
- **3 — workflow propagation (`execution/models.py`, `execution/service.py`):** `WorkflowStepResult.dispatch_attempted: bool | None` is captured from `DISPATCH_ATTEMPTED_ATTRIBUTE` in both the action and cleanup exception handlers (`None` when the exception carries no marker), set to `True` when a response is received, included in `to_dict()`, and passed through `to_case_result()` into `CaseResult`, so workflow `RunResult`s persist and round-trip the evidence. Dispatch is never inferred from correlation IDs.
- **4 — PoolTimeout evidence (`core/executor.py`):** `httpx.PoolTimeout` is handled before the generic timeout branch and marks dispatch only when an earlier attempt in the same execution already reached the transport (`dispatched_any`); `httpx.InvalidURL` and the loop-exhaustion fallback preserve prior evidence instead of erasing it. ConnectTimeout, ReadTimeout, WriteTimeout, network failures and valid responses keep their existing classification, and retry behaviour is unchanged.
- **Preserved unchanged:** Blockers 2 and 3 (StockPile artifact isolation and `/artifacts` scoping; `serve` → `create_web_app` → `RunService` → `RequestExecutor` config injection), the nullable `case_results.dispatch_attempted` migration and its True/False/NULL round-trip, the execution safety policy, and network retry behaviour.
- **Tests (45 in this pass, none weakened or deleted):** `tests/unit/test_web_overview_operation_metrics.py` (26 — adds successful empty history, `list_runs()` raising, unknown evidence from an unmarked exception, unknown evidence from a legacy NULL row, and unknown evidence not hiding a known attempted operation); `tests/unit/test_dispatch_evidence.py` (19 — adds single pre-dispatch PoolTimeout, PoolTimeout after an earlier dispatched attempt, workflow action pre-dispatch rejection `False`, workflow post-dispatch network failure `True`, cleanup failure after dispatch `True`, cleanup rejection before dispatch `False`, unmarked workflow executor exception `None`, and `to_dict()` / `to_run_result()` / SQLite retention of the marker).
- **Verification via `.venv`:** `ruff check .` All checks passed; `ruff format --check .` 207 files already formatted; `pytest tests -q` 827 passed, 0 warnings with `NO_PROXY`/`no_proxy` unset; as-is this shell shows 81 failed / 743 passed — every failure is caused by the inherited `NO_PROXY=localhost,.localhost,127.0.0.1,127.0.0.0/8,[::1],::1` breaking `httpx` client construction (`InvalidURL: Invalid port: ':1]'`) plus CLI exit-code assertions downstream of the same error. The user's global environment was not modified.
- **Remaining limitations:** (1) workflow-level timeout gate steps (`WorkflowExecutionResult` steps created when the workflow deadline expires before an action runs) still carry `None` and therefore classify as unknown, which honestly makes coverage Not Assessed for such runs; (2) `AppConfig.db_path` default remains `apiscope.db` while the dashboard default stays `.apiscope/history.db`; (3) `GEMINI_MODEL` remains unsupported and undocumented; (4) coverage denominators require an explicitly configured specification.
- **Phase 2A is not declared approved** — GPT reviews the corrected source before AGY performs the independent final audit.
- **No staging, commit, push, reset, clean, or stash was performed**; the working tree contains only the files listed above plus the files from the previous Phase 2A passes.

## Historical — Phase 1B (Core Python Bug Fixes & Hardening)

- **Task:** Phase 1B — Core Python Bug Fixes & Hardening (`feat/v1-phase-1b-core-hardening`, baseline HEAD `145b3cb`)
- **State:** `REVIEW_AGY`
- **Active Owner:** `REVIEW_GPT`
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
- **Active Owner:** `REVIEW_GPT`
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
- Readiness checks the configured DB file read-only, executes `SELECT 1`, and verifies the `runs`, `case_results`, `assertion_results`, and `web_sessions` tables.
- Startup initializes the configured database once; initialization errors leave the app degraded and `/healthz` returns `503`.
- `:memory:` is not supported for this readiness lifecycle because the startup connection closes before requests are served.
## Dispatch-Evidence Completion Pass

- Redirect-hop `_dispatch_hop()` exceptions retain `dispatch_attempted=True` after a prior 3xx response; initial-hop PoolTimeout remains `False` absent an earlier attempt.
- Setup/test deadline gates and synthetic pre-execution CaseResults are explicitly non-dispatch (`False`) through conversion and coverage classification.
- Verification: Ruff passed; formatting passed (207 files); focused dispatch/workflow tests 46 passed; full suite 827 passed (66.00s). No Phase 2A approval is declared.
- Next: GPT source-diff inspection, followed by AGY independent audit. Preserve all current worktree changes.
- Final dispatch-evidence check: setup/test deadline gates set `False` in `execution/service.py`; synthetic gates set `False` in both `WorkflowExecutionResult.to_run_result()` and multi-workflow aggregation. This pass did not find a None propagation gap.
- Latest full-suite result: 827 passed, 0 warnings with `NO_PROXY` and `no_proxy` unset. `git diff --check` reports line-ending/CRLF additions in `src/apiscope/cli/main.py` and `src/apiscope/web/templates.py`, plus one extra blank line at EOF in `.ai/REPORT.md`; do not normalize unrelated line endings.
## Phase 2B-1 — Single-Operator Authentication and Sessions

- **State:** `REVIEW_AGY`
- **Active Owner:** `Antigravity (agy)`
- **Implemented:** salted scrypt password verifier; loopback one-time password and non-loopback explicit-password enforcement; SQLite hashed-token sessions; login/logout and centralized route protection; safe local `next` redirects; config, Docker/CI credential provisioning and real-login test clients.
- **Public routes:** `GET /healthz`, `GET /login`, `POST /login`. All other registered routes require a valid session. Browser GET unauthenticated responses redirect 303; APIs and downloads return 401 JSON.
- **Schema/settings:** `web_sessions(token_hash TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)`; default 28800-second absolute TTL, accepted range 300–86400. Env: `APISCOPE_AUTH_PASSWORD`, `APISCOPE_SESSION_TTL_SECONDS`, `APISCOPE_COOKIE_SECURE`.
- **Verification:** Ruff passed; format passed (209 files); focused web suite 95 passed; full suite 831 passed, no warnings.
- **Scope remaining:** Transitional CSRF is preserved but not complete. Phase 2B-2 session-bound CSRF and Phase 2B-3 outbound mutation-safety remain pending. Do not begin those subphases before review.

## Phase 2B-1 GPT Review Corrections

- Docker CI now checks public `/healthz`, unauthenticated `/api/health` = 401, then authenticates with the disposable CI password and checks empty-history `/api/health` = 404 using the retained session cookie.
- Unset and empty passwords are treated as unconfigured. Loopback generates the one-time password; non-loopback rejects. `APISCOPE_COOKIE_SECURE` accepts true/false, 1/0, yes/no and rejects malformed values.
- Added tests for both password absence forms across bind classes, secure-cookie parsing, session fixation, token-hash-only persistence, cookie attributes, storage failures, fail-closed authentication and secret non-disclosure.
- 2B-2 CSRF redesign and 2B-3 mutation-safety remain pending. Phase 2B-1 is awaiting GPT review, then AGY audit.
- Verification: Ruff passed; format check passed (209 files); full test suite 844 passed, 0 warnings; `docker compose config -q` passed. Docker daemon is unavailable, so local runtime smoke was not executed.

## Phase 2B-1 Final GPT Review Corrections

- Database readiness now requires `web_sessions`; an otherwise complete legacy schema missing it reports unavailable through the unchanged `/healthz` response contract.
- Logout revocation storage failures return generic 503 without a success redirect or cookie-clearing header.
- Unauthenticated approval is tested with raw lifespan-enabled TestClient (401); authenticated planning/approval stays separate.
- Verification: Ruff passed; format passed (209 files); focused tests 60 passed; full suite 846 passed, 0 warnings. Pending GPT review and AGY audit; no approval declared.


## Phase 2B-1 Final Security Hardening

- Whitespace-only passwords are rejected; meaningful spaces are preserved and minimum length remains 16. Direct factory use without resolved bind configuration requires an explicit password. CLI-resolved loopback retains ephemeral provisioning; non-loopback still requires a configured password.
- Regression tests cover 16-space rejection, meaningful-space success, minimum length, direct factory fail-closed behavior, and both CLI bind cases.
- Historical readiness contract now lists `runs`, `case_results`, `assertion_results`, and `web_sessions` as required tables.
- Verification: Ruff passed; formatting passed (209 files); focused auth/CLI tests 32 passed; full suite 850 passed, 0 warnings. Pending final GPT review; no Phase 2B-1 approval declared.
