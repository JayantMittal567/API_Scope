# Phase 2C-2 Persistent Planning Approval Integration

## Current status

- **State:** Implementation complete; Phase 2C-2 is pending GPT source review and AGY independent audit. The Stage 2C-1 implementation at baseline `94df813` was reused without changes.
- **Web API:** `/api/planning/approve` and `/api/planning/revoke` use one configured artifact resolver for `/planning` and POST requests. Requests require a lowercase SHA-256 fingerprint, 1–100 unique scenario IDs, optional reason up to 500 characters; approval TTL is a strict integer from 1–30 (default 7). Only AI-proposed scenarios are eligible. The server reloads the plan, fingerprints plan plus contract, compares with constant-time comparison, and stores a pseudonymous session identity. HTML form CSRF is removed only after centralized middleware validation; repeated IDs are preserved. Stale plan returns 409, bad input 422, unsafe/invalid active plan 400, missing plan 404 and storage errors 503.
- **Dashboard:** Model-backed loading uses scenario `title` and `approval_status`; serialized AI status is not trusted. It shows plan ID, short effective fingerprint, effective statuses and expiry, with per-scenario and approve-all forms. Storage errors disable controls and show `STORAGE_UNAVAILABLE` for AI proposals.
- **GPT correction pass:** Individual approval forms omit the redundant `ttl_days` field and use the strict schema default of 7; JSON TTL remains strict. Guided workflow emits the human-review warning only when an AI proposal is not effectively approved; storage failure retains its separate warning and fails closed.
- **Snapshot observation:** Planning-page status evaluation and expiry display currently use separate repository reads. A concurrent approval/revocation between those reads can make a displayed expiry briefly inconsistent with its status. Sharing the Phase 2C-1 evaluation snapshot would require changing that protected service API; this pass documents the narrow race rather than duplicating approval-state logic in the web layer.
- **Correction verification:** focused web approval/guided workflow tests 24 passed in 4.88s; Ruff passed; format check passed (218 files); full suite 971 passed in 89.24s. The review ZIP was regenerated with the full `94df813` diff and current Git state.
- **Final CLI corrections:** CLI approval fingerprinting uses the trusted invocation workspace (`Path.cwd()`), matching plan-generation path semantics rather than deriving a root from the plan file. CLI compile/prepare/guided share one DB resolver: explicit `APISCOPE_DB_PATH` wins; otherwise the existing initialized `.apiscope/history.db` is reused; a missing DB remains absent and proposals stay blocked. README documents matching custom `serve --db` paths through `APISCOPE_DB_PATH`.
- **Guided contract root:** `GuidedWorkflowOptions.approval_workspace_root` carries the trusted workspace boundary. Web sets `DashboardConfig.base_dir`, CLI sets its validated invocation cwd, and direct service callers can set it explicitly; omitted direct-call values safely fall back to cwd. `validate_safe_path()` still rejects external contracts. Guided review warnings now display the count of AI proposals actually not approved.
- **Final guided verification:** focused guided/CLI/web approval tests 53 passed in 16.83s; Ruff check passed; format check passed (218 files); full suite 976 passed in 133.14s; CRLF-aware diff check passed. The workspace regression covers approval through Stage 3, compilation in Stage 4, fixture preparation in Stage 5, unchanged proposal JSON, preview-only behavior, and external-contract rejection.
- **Final CLI verification:** focused CLI, web approval and guided workflow tests 42 passed in 13.29s; Ruff check passed; format check passed (218 files); full suite 975 passed in 128.20s; CRLF-aware diff check passed. The default DB regression persists an approval for a plan stored separately from its in-workspace contract; an out-of-workspace contract remains blocked.
- **Pipeline:** CLI compile/prepare and guided Stage 3–5 apply `PlanningApprovalService` overlays to independent copies. Compiler and fixture service remain database-free and receive `include_proposed=False`; original plans are not rewritten. Guided review counts effective states, records approval states/storage configuration, and stays preview-only. CLI uses one shared database resolver: explicit `APISCOPE_DB_PATH` wins; otherwise the existing initialized `.apiscope/history.db` is reused; a missing or unready database is not created and AI proposals stay blocked. Custom dashboard `serve --db` paths require the same `APISCOPE_DB_PATH` for separate CLI invocations. `--include-proposed` remains a warned, explicit diagnostic override for compile/prepare only. Run/dry-run paths have no TestPlan to fingerprint and receive no overlay.
- **Security audit:** No execution permission is granted by approval. Existing authentication/CSRF middleware remains in place. Browser requests contain no plan path. The existing resolver constrains discovered artifacts to configured search roots; contract fingerprinting uses the configured workspace boundary. Production, target-access, redirect, mutation and guided-preview policies were not changed.
- **Verification via `.venv`:** focused web approval/guided/CLI suite: 30 passed in 9.06s; Ruff check passed; Ruff format check passed (218 files); full `pytest tests -q`: 970 passed in 101.14s; `git -c core.whitespace=cr-at-eol diff --check` passed. The ordinary `git diff --check` reports CRLF added-line whitespace in CRLF files; no source whitespace errors remain under the repository CRLF setting.
- **Review bundle:** `%TEMP%\apiscope-phase2c2-review.zip` contains complete diff against `94df813`, full changed/new files, Git state, actual verification output, implementation summary and limitations. ZIP integrity verified.
- **Files:** CLI, orchestration models/service, planning models, web app/data loader/templates; compiler CLI and CSRF integration tests, guided workflow, guided CLI, preview-safety and professional dashboard tests, new web planning approval integration tests, README, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- **Git:** branch `feat/v1-phase-2b-auth-csrf-mutation`, HEAD `94df813a691af571faf44a305914d43d375282d5`; changes remain unstaged and uncommitted. No stage, commit, push, reset, clean or stash operations. Next roadmap phase is 2D after review approval.

---

## Phase 2C-1 Final GPT Review Correction — Persisted Decision Validation

- `_from_row()` explicitly validates that persisted decisions are exactly `APPROVED` or `REVOKED`; malformed values raise `MalformedApprovalRecordError`.
- `evaluate_plan()` handles that error at the single snapshot read, setting every AI proposal to `STORAGE_UNAVAILABLE` while preserving deterministic intrinsic decisions.
- Added regression that corrupts a decision through a connection with `PRAGMA ignore_check_constraints=ON`; verifies all proposals fail closed, deterministic status remains intact, overlay does not approve AI proposals, and history rejects the row.
- Verification via `.venv`: focused approval/planning/repository suite 54 passed; Ruff passed; formatting passed (217 files); full suite 960 passed in 130.27s.
- Regenerated `%TEMP%\apiscope-phase2c1-review.zip` with complete baseline diff, changed/new files, Git status, and actual verification results; integrity passed. No staging, commit, push, reset, clean, or stash. Pending final GPT review and AGY confirmation.

## Phase 2C-1 Final Audit Hardening — 2026-12-17

- Repository deserialization requires nonempty, valid, timezone-aware `decided_at`; APPROVED requires valid timezone-aware `expires_at`; REVOKED requires SQL NULL expiry. Malformed rows raise `MalformedApprovalRecordError`; `get_history()` propagates it instead of returning partial records.
- `evaluate_plan()` catches that specific malformed-record error only around the one list read and marks all AI proposals `STORAGE_UNAVAILABLE`, retaining deterministic intrinsic state. Service translates the dedicated no-current-decision revocation exception into `ApprovalError`.
- Verification via `.venv`: approval/planning/repository focused tests 53 passed; Ruff check passed; format check passed (217 files); full suite 959 passed in 125.69s.
- Review ZIP `%TEMP%\apiscope-phase2c1-review.zip` regenerated and integrity checked; contains full diff against `84e4915`, changed/new files, Git state and verification results.
- No Stage 2C-2 implementation or Git history/worktree operations (stage/commit/push/reset/clean/stash). Phase 2C-1 awaits final GPT review and AGY confirmation.

## Phase 2C-1 GPT Second Review Corrections — 2026-12-17

- Plan hashing now removes only approval-derived summary keys (`approval_summary`, the source's actual key, and `by_approval`); other summary content remains fingerprinted.
- `evaluate_plan()` reads current decisions once per plan and evaluates all AI proposals from that snapshot. A SQLite or OS read failure marks every AI proposal `STORAGE_UNAVAILABLE`; intrinsic deterministic approval status is evaluated independently.
- Verification via `.venv`: focused approval/planning/repository suite 46 passed; Ruff passed; format check passed (217 files); full suite 952 passed in 137.98s.
- Review ZIP regenerated at `%TEMP%\apiscope-phase2c1-review.zip`; includes complete diff from `84e4915`, all changed/new files, verification and Git state; archive integrity passed.
- Stage 2C-2 is not implemented. No staging, commit, push, reset, clean, or stash operations. Stage 2C-1 remains pending GPT review and AGY audit.

## Phase 2C-1 GPT Review Corrections — 2026-12-17

- Intrinsic approval now follows `approval_status`; deterministic scenarios marked proposed stay proposed. Empty, duplicate, and unknown scenario IDs reject; boolean and out-of-range TTL values reject.
- Injected datetimes and persisted timestamps must be timezone-aware. Service/repository do not mutate caller-owned records; persisted IDs are preserved and returned from SQLite. Replacement and revocation batches stay atomic and insert before supersession links.
- Added tests for approval state mismatches, contract fingerprint changes and invalid paths, plan identity load/save, timezone rules, rollback injection, read/write failures, and concurrent file-backed operations.
- Verification via `.venv`: focused approval/planning/repository tests 42 passed; Ruff check passed; Ruff format check passed (217 files); full suite 948 passed in 93.79s.
- Stage 2C-2 remains outstanding. Stage 2C-1 awaits GPT source review and AGY independent audit. No staging, commit, push, reset, clean, or stash operations performed.

# HANDOFF.md

## Historical — Phase 2B-3 Stage B Web Mutation Authorization

- **Implementation:** Added FastAPI-independent `authorize_execution_policy`. Web requests default to read-only; ordinary mutation permission requires the `serve --allow-mutation` server opt-in, a strict boolean request flag, and isolated-environment confirmation. `prod`, `production`, `live`, and YAML `is_production: true` environments reject requested mutations. Web policies always set destructive permission false; unknown methods and risky GET endpoints remain blocked.
- **Environment compatibility:** `Environment.is_production` defaults to false, preserving existing YAML configurations. `load_environment()` validates the optional YAML boolean and propagates it into the environment used by `/api/runs` before authorization.
- **Route containment:** `/api/runs` rejects extra fields and non-boolean flags, authorizes before execution, and passes only the explicit `safety_policy` to `RunService.run_collection()` (never the legacy `allow_mutation` argument). `/api/guided/run` applies the shared authorization rules, rejects unexpected/malformed fields, and remains forced to `execute=False, preview_only=True`. The server permission ceiling is enforced even for an injected permissive RunService. Existing CSRF, target access, redirect, cross-origin credential stripping, and path protections remain in place.
- **CLI and tests:** `serve --allow-mutation` is explicit and defaults off; no environment variable controls this permission. Added authorization truth-table, YAML metadata, request validation, injected-service, zero-outbound, destructive-blocking, guided-preview, and CLI default/opt-in tests. Existing SSRF/redirect regression tests were included in focused verification.
- **Verification:** Focused authorization/web/CLI/safety/SSRF/redirect checks: 114 passed in 22.52s. Required Ruff check passed; format check passed (215 files); final full `pytest tests -q` passed (935 passed, no warning summary) in 121.82s. `git -c core.whitespace=cr-at-eol diff --check` exited 0; Git printed line-ending notices for the two Markdown notes. Phase 2B-3 Stage B awaits GPT and AGY review; do not proceed to later phases.
- **Review bundle:** `%TEMP%\apiscope-phase2b3-stageb-review.zip` contains changed files, untracked files, baseline diff, Git state, verification outputs, summary, and limitations.
- **Git:** Branch `feat/v1-phase-2b-auth-csrf-mutation`, HEAD `2354dedd76b6d856c493651698c33d8de101d990`. No staging, commit, push, reset, clean, or stash operations performed.

## Historical — Phase 2B-2C Dashboard Template and JavaScript CSRF Integration

- **Phase 2B-3 Stage A:** `ExecutionSafetyPolicy` now accepts `allow_destructive: bool | None`; `None` preserves legacy inference, explicit false independently blocks destructive operations. Evaluation checks destructive permission only for DESTRUCTIVE risk. MUTATING still checks only mutation permission; UNKNOWN and production fencing remain unchanged.
- **Compatibility:** all in-repository callers reviewed. CLI/orchestration callers omitting `allow_destructive` retain the prior mutation-implies-destructive behavior; explicit CLI and workflow destructive options remain honored. `clone()` copies resolved independent booleans, while explicit clone overrides change only the requested permission. No CLI, web, or workflow source was changed.
- **Tests and verification:** `tests/unit/test_execution_safety_policy.py` 38 passed; full suite 911 passed, 0 warnings; Ruff passed; format check passed (213 files). Stage A awaits GPT review. Do not begin Stage B before review.
- **Stage A files:** `src/apiscope/core/safety.py`, `tests/unit/test_execution_safety_policy.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.

- **State:** `REVIEW_GPT`; audit owner `REVIEW_GPT`. Implementation is complete and awaits GPT review followed by AGY's independent read-only audit. Phase 2B-2C is not approved.
- **Final flaky-test correction:** in `tests/unit/test_web_artifact_gating.py::test_stale_stockpile_artifacts_are_ignored_without_stockpile_spec`, the `205 not in planning` check now parses visible HTML text with standard-library `HTMLParser`, excluding dynamic meta attributes and script/style content. It still checks absence of stale plan ID/title, scenario ID/name, `listExpenses`, and stale counts 205/60, and retains the visible no-plan assertion.
- **Correction verification:** affected test repeated in 30 independent pytest runs: 30/30 passed. Full `tests/unit/test_web_artifact_gating.py`: 5 passed. Repository Ruff check passed; format check passed (213 files); full suite passed (900 passed, 0 warnings).
- **Correction files:** `tests/unit/test_web_artifact_gating.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`. No production authentication, CSRF, or middleware code changed in this correction.
- **Preflight:** branch `feat/v1-phase-2b-auth-csrf-mutation`, HEAD `7fdaca949e1a4cc1aa544723a81c0d516d4b27b1`; initial worktree was clean. Earlier Phase 2B work was present.
- **Central rendering:** `render_authenticated(request, template_name, context, status_code=200)` reads only `request.state.session_hash`, creates a fresh context copy, and adds a `generate_session_csrf_token()` token. All authenticated dashboard pages use it, including `/runs/{run_id}` 404 and `/health` empty-state paths. `GET /login` stays standalone and has only its signed login form token.
- **Trusted state integration:** preflight found the ASGI middleware validated the session but did not populate request state. After successful session validation it now places that trusted session hash in `scope["state"]`; the hash comes from the already validated session cookie. Authentication and CSRF ordering remain unchanged. This is the only middleware change.
- **Actual template inventory:** public login form `POST /login` retains login CSRF; shared navigation now has `POST /logout` with a session token; guided form is `POST /api/guided/run` with a session token; planning approval is conditional `POST /api/planning/approve` with a session token; runs trigger form has no method/action and a `type=button` control, so it remains a JS action and has no form-submission token. No GET form was given a token.
- **JavaScript request inventory:** exactly one dashboard request call existed, the state-changing `POST /api/runs`; it now calls shared `apiscopeFetch()`. No `XMLHttpRequest`, safe fetch call, or direct unsafe fetch bypass exists. The helper normalizes methods, preserves options/headers/body/credentials, adds the token only to same-origin unsafe requests, rejects missing tokens or cross-origin unsafe destinations before fetch, leaves safe requests unmodified, and has no retry behavior. FormData is passed through without a manual Content-Type.
- **Legacy CSRF evidence:** `generate_csrf_token()` and `verify_csrf_token()` implementations, their obsolete unit test, and stale test callers were removed/migrated. Repository search finds no legacy helper names or `apiscope-web-dashboard-csrf-secret`. Current `csrf_secret` app config remains because it resolves the active Phase 2B-2A signing key; login helpers and `validate_artifact_filename()` remain.
- **JSON/cache:** the custom plain `json.dumps` `tojson` override and unsafe `trends_json|safe` path were removed in favor of Jinja's HTML-safe built-in filter. Tests round-trip `</script>`, `<script>`, ampersands, quotes, backslashes and Unicode. Existing middleware supplies `Cache-Control: no-store`; tests cover every required authenticated route (including the run-not-found page) and `/login`.
- **Tests:** added `tests/integration/test_web_csrf_templates.py` (6 tests for rendered token binding/isolation, login isolation, form tokens and submission, JS runtime behavior, token leakage, and safe JSON); updated existing XSS assertions to distinguish trusted shared script markup from unescaped malicious values; migrated old CSRF unit callers. Focused set passed: 9 passed. Full suite passed: 900 passed, 0 warnings.
- **Verification via `.venv`:** `ruff check .` passed; `ruff format --check .` passed (213 files); `pytest tests -q` passed (900 passed). `git -c core.whitespace=cr-at-eol diff --check` passed; ordinary `git diff --check` flags CRLF on added lines in the existing CRLF template file.
- **Exact changed files:** `src/apiscope/web/app.py`, `src/apiscope/web/middleware.py`, `src/apiscope/web/security.py`, `src/apiscope/web/templates.py`, `tests/integration/test_web_csrf_templates.py`, `tests/unit/test_web_dashboard.py`, `tests/unit/test_web_professional_dashboard.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- **Completion boundary:** dashboard CSRF template/JavaScript integration only. Phase 2B-3 mutation safety remains pending. Phase 2C persistence and Phase 2D asynchronous jobs are not implemented. No dependencies added; `.env.example` and other existing Phase 2B functionality are preserved.
- **Git:** no staging, commit, push, reset, clean, or stash operations performed.

## Phase 2B-2B Targeted GPT Review Corrections — 2026-12-16

- **State:** `REVIEW_GPT` — these corrections are complete; Phase 2B-2B remains unapproved pending GPT and AGY reviews.
- **Middleware:** only `POST /login` selects login cookie/form CSRF and unconditional login-body buffering. Other unsafe methods at `/login` use authenticated session-bound CSRF; POST login flow, auth-before-CSRF order, origin checks, token formats, and 64 KiB limit are unchanged.
- **Multipart resources:** temporary Starlette `Request` used for multipart inspection is retained and `close()` is awaited in `finally`, including parsing failures.
- **Regression tests:** `test_put_login_uses_authenticated_session_csrf` dynamically registers `PUT /login`, rejects a valid login form token, and accepts a valid session token; `test_chunked_form_token_is_extracted_and_original_body_replayed` verifies chunked URL-encoded body token extraction and exact replay without a CSRF header.
- **Verification via `.venv`:** `ruff check .` passed; `ruff format --check .` passed (212 files); `pytest tests -q` passed (895 passed, 0 warnings). Focused middleware suite: 15 passed.
- **Files changed for this correction pass:** `src/apiscope/web/middleware.py`, `tests/integration/test_web_csrf_middleware.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`. Existing `.env.example` modification and all prior Phase 2B work are preserved.
- **Git:** no staging, commit, push, reset, clean, or stash operations performed. Phase 2B-2C and 2B-3 remain deferred.

## Previous — Phase 2B-2B Centralized ASGI CSRF Middleware

- **State:** `REVIEW_GPT` — implementation complete and awaiting GPT source review; not approved. After review, AGY performs the independent audit.
- **Implemented files:** `src/apiscope/web/app.py`, `src/apiscope/web/security.py`, new `src/apiscope/web/middleware.py`, `tests/conftest.py`, `tests/integration/test_web_auth.py`, `tests/integration/test_web_csrf_middleware.py`, `tests/unit/test_web_csrf_unit.py`, and `tests/unit/test_web_professional_dashboard.py`. Existing Phase 2A/2B-1/2B-2A changes are preserved.
- **Boundary:** pure ASGI middleware authenticates protected requests before CSRF validation. `GET`, `HEAD`, and `OPTIONS` skip CSRF; all other methods require validated Origin/Referer plus a session-bound token, except public `POST /login`, which verifies its signed pre-auth cookie/form pair. `/api/guided/run` and `/api/planning/approve` no longer perform legacy route-level CSRF checks. Existing auth/session semantics remain in place.
- **Login and headers:** `GET /login` reuses a valid signed binding cookie, mints a form token, and sets HttpOnly, SameSite=Lax, `/login`, 1800-second cookie attributes; successful login clears it. The ASGI response path adds nosniff, frame denial, same-origin referrer policy, and no-store headers, including boundary-generated 401/403 responses and downloads.
- **Body/origin handling:** URL-encoded and supported multipart forms can provide `csrf_token`; buffering is capped at 64 KiB and buffered ASGI events replay unchanged, including chunked bodies. JSON is not read when a token header is supplied. Unsupported bodies without a header reject; duplicate CSRF/Origin/Host values, control characters, malformed IP literals and cross-origin values reject. Scheme comes from ASGI, not forwarded headers.
- **Verification via `.venv`:** Ruff passed; format check passed (212 files); focused auth/middleware suite 65 passed; full suite 893 passed, 0 warnings. Body-preservation, 413, auth ordering, login multi-tab, session binding, duplicate-header, origin, security-header and no-regression tests are included.
- **Remaining 2B-2C work:** global dashboard form token/meta integration and general JavaScript fetch headers remain deferred. Phase 2B-3 mutation-safety is untouched. Do not declare Phase 2B-2B approved before review.
- **Git:** no staging, commit, push, reset, clean, or stash operations were performed.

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

## Phase 2B-2A — CSRF Primitives and Configuration

- **Implemented:** `resolve_csrf_secret()`; `generate_session_csrf_token()` / `verify_session_csrf_token()`; `generate_login_csrf_cookie()`, `verify_login_csrf_cookie()`, `generate_login_csrf_form_token()`, `generate_login_csrf_tokens()` (valid binding reuse), `verify_login_csrf_form_token()`; `validate_origin_referer()`.
- CSRF signing key is resolved once per app. Missing/empty configuration creates a random 32-byte process-local key; explicit nonempty values must be at least 32 characters and not whitespace-only. `DashboardConfig.csrf_secret` is excluded from repr. Multi-worker deployments need an explicitly shared secret.
- Session tokens bind to session SHA-256 identifiers; login cookie/form and authenticated-session tokens use distinct HMAC domains. Login binding lifetime is 30 minutes; session CSRF uses configured session TTL. Origin helper validates scheme/host/effective port, rejects malformed origins, and treats both absent headers as “continue token validation.”
- Verification: Ruff passed; formatting passed (210 files); focused CSRF/web security tests 50 passed; full suite 879 passed, 0 warnings.
- **Not implemented in this substep:** ASGI middleware, template/JS changes, universal enforcement and security headers. CSRF enforcement is not yet universal; these remain in 2B-2B/2B-2C. This substep is pending GPT source review.
# Current — Phase 2C-1 SQLite Persistence & Planning Approval Service

- **Preflight:** branch `feat/v1-phase-2b-auth-csrf-mutation`, HEAD `84e4915f76f71f8dcbdb5a5a6f70333bbef936e4`, clean worktree before edits.
- **Implementation:** Added `planning_approvals` schema/indexes/readiness, SQLite timeout and typed repository; approvals/revocations use `BEGIN IMMEDIATE`, preserve history, and update supersession links after inserting the replacement row. New generated plans use `plan_<uuid4 hex>`.
- **Service:** Canonical SHA-256 fingerprints include contract bytes; `contract_ref` is populated from input spec/report path in `TestPlanningService`, so it is resolved from the configured workspace root (default current working directory) via `validate_safe_path`. Missing/unsafe files fail closed. AI proposals only become approved through a matching, unexpired SQLite decision; deterministic scenarios retain their model status. Approval API uses hashed session identity input.
- **Verification:** `.\.venv\Scripts\python.exe -m ruff check .` passed; `.\.venv\Scripts\python.exe -m ruff format --check .` passed (217 files); `.\.venv\Scripts\python.exe -m pytest tests -q` passed (948 passed in 80.89s). Focused approval/planning/repository tests: 41 passed. Review ZIP: `%TEMP%\apiscope-phase2c1-review.zip` (integrity verified).
- **Remaining:** Stage 2C-2 web approval/revocation endpoints, dashboard/data-loader integration, workflow/compiler/fixture integration, and CLI integration are intentionally not implemented. Tests now cover validation, timezones, approval states, contract changes/invalid references, UUID identity preservation, transaction rollback injection, storage errors, concurrent writers, and supersession history. Gaps remain around exhaustive multi-process contention and filesystem-specific symlink cases.
- **Git:** No staging, commit, push, reset, clean, or stash operations performed. Stage 2C-1 awaits GPT source review and AGY audit.
