# 2026-12-22 — B3 final audit corrections (B3-A01, B3-A02)
- B3-A01: added atomic validated nftables input/forward guards scoped to `apiscope0`, exact DNS exceptions, host/private/metadata/WireServer blocks, established-flow handling, systemd boot ordering, and verification/rollback guidance; pinned transport rejects WireServer literals and DNS answers.
- B3-A02: staging now requires PowerShell 7+, gives a PowerShell 5.1 error, uses `pwsh.exe`, cleans temporary key/cert/config/stage files and child processes, and restores `APISCOPE_AGENT_CONFIG`.
- Verification: focused transport/discovery **23 passed**; full backend **1406 passed, 2 Windows skips**; full agent **38 passed**; Ruff, formatting (291 files), compileall, diff check, staging cleanup and isolated bridge input packet checks passed.
- Fresh cumulative review archive and SHA-256 are recorded in the completion response; live VM forwarding/Azure packet checks remain a deployment gate and public execution remains disabled.
# 2026-12-22 — Phase 4B B3 final directed completion (C1–C6)
- Fixed discovery cookie leakage, aggregate deadline checks during stream/validation, and bounded public DNS lookup; added exact HTTPS trusted frontend origin with session CSRF and production validation; published the backend only on host loopback.
- Rebuilt the Windows x64 runner with PyInstaller 6.15.0; verified help/version/status/target authorization and synthetic trusted-CA HTTPS pairing plus idle start/claim/stop lifecycle. Artifact: 21,472,013 bytes, SHA-256 `08bb9a5d163d4a54c5ae8bc9f6d9dfe6f944fe13bb6e78bad5955260f27de97e`.
- Final backend suite: **1404 passed, 2 skipped in 154.92s**; agent suite: **38 passed in 2.51s**. Ruff lint/format, compileall and diff checks passed.
- Production Docker image built and smoke-tested: non-root UID 10001, healthy probe, single app worker, loopback-only port, cloud mode and persistent data across recreation. Synthetic backup/isolated restore verified user/project isolation, spec/profile/suite/history, SQLite integrity and active runner persistence.
- Final ZIP: `E:\APIScope\ApiScope-Phase-4B-B3-Final-Corrected-20261222-172500.zip` (integrity, all 23 manifest entries, included-file parity passed). Azure nftables egress installation/security checks and deployment remain pending by instruction; public execution remains disabled.
# 2026-12-22 — Phase 4B B2.2 Final Audit & Directed Corrections (B22-F01–F04)
- Completed independent acceptance audit and resolved B22-F01 through B22-F04 across `src/apiscope/web/cloud_public.py`, `src/apiscope/web/cloud_runner.py`, `src/apiscope/web/cloud.py`, `src/apiscope/data/repositories.py`, `src/apiscope/generators/ai_generator.py`, `src/apiscope/planning/service.py`, and `src/apiscope/planning/ai_planner.py`.
- Redirects are disabled (`follow_redirects=False`) and cookies are stripped/blocked at both `_PublicRequestExecutor` and `_PublicPolicyTransport` boundaries in public mode; public lease expiry/cancellation/result-evidence invariants are enforced atomically; `{{base_url}}` and compiled empty GET bodies execute safely; cloud AI accounting charges once via startup-frozen `LLMConfig` and isolated caches.
- Consolidated 9-file B2.2 gate (with directed F01–F04 regressions) plus shared AI/planning unit tests, scoped Ruff lint/format, `compileall`, and CRLF-aware `git diff --check` verified after final edits. Public cloud execution remains disabled by default; cumulative B2.2 review archive created outside the repository with verified SHA-256 and worktree parity.

# 2026-12-22 — B2.2 implementation completion
- Retained and integrated AGY public execution schema/repository/worker/authorization components with Codex C1/C2 changes; added exact-origin admin binding/revocation and worker lifecycle wiring.
- Public mode defaults off; public requests are read-only, credential-free, single-origin and IP-pinned at connect time. Public/local claims are isolated; cancellation, restart uncertainty and atomic evidence persistence are implemented.
- Consolidated focused cloud/B1/B2/analysis/public gate: **125 passed**; scoped Ruff, format, compileall and diff checks passed.
- Final cumulative review archive: `E:\APIScope\ApiScope-Phase-4B-B2.2-Review-20261222-140018.zip`; includes all changed/new files, cumulative diff and SHA-256 manifest, with integrity and worktree parity verified. No commit or push.
# 2026-12-22 — B2.2 recovery continuation (partial)
- Added project case-definition and mutation-target list APIs, plus explicit AI opt-in fields for project suite generation and plan creation.
- AI configuration is captured at cloud app startup; deterministic fallback/status is returned, generated tests remain proposed, and suite generation uses the shared AdvisorBudget reservation.
- Consolidated existing cloud/B1/B2 focused gate: **108 passed**; scoped Ruff, format, compileall and diff checks passed.
- B2.2 remains incomplete: AI work still runs under workspace locks, AI-specific mocked/isolation/accounting tests and per-user/project quotas are missing, and public execution remains safely disabled pending IP-pinned connection-time transport.
- No final B2.2 archive or acceptance claim; branch/HEAD preserved and changes remain uncommitted.
# 2026-12-22 — Phase 4B Final B1/B2 Audit Corrections (B-01–B-04)
- Fixed B-01 (`cloud_runner.py`), B-02 (`definitions/environment.py`, `cloud.py`, `cloud_runner.py`, `apiscope_agent/secrets.py`), B-03 (`cloud_runner.py`, `apiscope_agent/snapshot.py`, `executor.py`, `sanitizer.py`), and B-04 (`apiscope_agent/executor.py`) on `feat/v1-projects-local-runner` (`397fceedf13c34b1cb40bff2d38ae89830bbd9a8`).
- Added directed B-01–B-04 regressions in `tests/integration/test_cloud_runner_b2.py`, `ApiScope-agent/tests/test_secrets.py`, `ApiScope-agent/tests/test_snapshots.py`, and `ApiScope-agent/tests/test_runner_lifecycle.py`.
- Verification after final code edits: server gate (**107 passed in 43.09s**), runner gate (**38 passed in 1.98s**), scoped `ruff check` & `ruff format --check` (**28** files), `compileall`, and CRLF-aware `git diff --check` passed (full repo suite deferred to B3).
- Updated `.ai/HANDOFF.md` and `.ai/REPORT.md`, and produced one final cumulative review ZIP outside the repository.

# 2026-12-22 — Phase 4B Directed B2 Server & Runner Corrections (F01–F05)
- Fixed F01–F05 across `src/apiscope/data/repositories.py`, `src/apiscope/web/cloud.py`, `src/apiscope/web/cloud_runner.py`, `ApiScope-agent/src/apiscope_agent/runner.py`, `ApiScope-agent/tests/test_runner_lifecycle.py`, and `tests/integration/test_cloud_runner_b2.py`.
- Added directed regressions for F01 revocation races (`claim`/`heartbeat`/`progress`/`result`), F02 nested sensitive evidence & progress, F03 pre-expired/malformed/mid-suite/renewed runner lease deadlines, F04 Manual Lab omitted defaults, F05 empty completion rejection, plus actual `create_web_app` + `ApiScope-agent` E2E execution of all 4 job types.
- Post-edit verification: server gate passed, runner gate (`ApiScope-agent/tests`) passed, scoped Ruff/format/compileall/diff checks passed (full repo suite deferred to B3).
- Updated `.ai/PHASE_4B_API_CONTRACT.md`, `.ai/HANDOFF.md`, `.ai/REPORT.md`, and produced cumulative B2 server + runner review ZIP outside repo.

# 2026-12-22 — Phase 4B B2.1 Runner Server Implementation Complete
- Completed S1–S5 across `src/apiscope/data/repositories.py`, `src/apiscope/web/cloud.py`, `src/apiscope/web/cloud_runner.py`, `src/apiscope/web/analysis_api.py`, and `tests/integration/test_cloud_runner_b2.py` on `feat/v1-projects-local-runner` (`397fceedf13c34b1cb40bff2d38ae89830bbd9a8`), leaving `ApiScope-agent/` untouched.
- Implemented project-owned job enqueue/list/detail/cancel (`suite_run`, server-compiled `contextual_suite`, `manual_lab`, `mutation_campaign`), immutable SHA-256 snapshots, `ExecutionSafetyPolicy` + `target_mode="local"` gating, bearer + `X-ApiScope-Contract: 1.0` runner `claim`/`heartbeat`/`progress`/`result`, global/user/project/runner capacity bounds, bounded/sanitized result ingestion, single-transaction SQLite persistence + idempotent receipts, revocation/expiry/startup reconciliation without requeue, and project-scoped A5–A7 + mutation report routes.
- Consolidated focused gate (7 test modules): **102 passed**; scoped `ruff check`, `ruff format --check`, `compileall`, and CRLF-aware `git diff --check` passed (full suite deferred to B3).
- Updated `.ai/PHASE_4B_API_CONTRACT.md`, `.ai/HANDOFF.md`, `.ai/REPORT.md`, and generated timestamped review ZIP outside repo; all changes remain unstaged.

# 2026-12-22 — Phase 4B B1 Final Targeted Corrections (R01–R04)
- R01–R04 fixed: `create_web_app()` honors `APISCOPE_MODE=cloud` without `app_config` and fails closed on invalid/loopback config; `custom_positive` preserves `first_expected_status` while unsupported invariant types emit explicit limitations; `parse_openapi_spec` shares one aggregate `$ref` expansion budget; malformed `Origin`/`target_origin` URLs return sanitized `403`/`422`.
- Focused affected B1 gate (12 files): **162 passed**; scoped Ruff check/format and CRLF-aware diff check passed (full suite deferred to B3).
- Final cumulative B1 archive path and SHA-256 recorded in the completion response; changes remain unstaged on `feat/v1-projects-local-runner`.

# 2026-12-22 — Phase 4B B1 Audit & Repair Batch
- Fixed B1-F01–F07 and workspace/resource bounds across `web/cloud.py`, `web/suite_workspace.py`, `generators/openapi_importer.py`, `generators/project_profile.py`, `intelligence/models.py`, `planning/service.py`, `planning/deterministic_planner.py`, and `tests/integration/test_cloud_foundation.py`.
- Enforced single-arg logout CSRF + strict Origin checks across all mutating endpoints (including `POST /plans`), project-bound HMAC suite revisions, immutable spec/profile plan creation binding, atomic non-destructive `suites/generate` conflict checks, sanitized validation errors with `no-store`/`nosniff` and body caps, and explicit `ProjectProfile -> ProjectIntelligenceReport` planning with context scenarios and limitations.
- Consolidated affected test gate: **158 passed** (cloud foundation, auth, CSRF, suite workspace, planning approvals/service, OpenAPI importer, project profile/intelligence, repositories); scoped Ruff/format, compileall, and CRLF-aware diff checks passed (full suite reserved for B3).
- Verified cumulative review archive path, inventory, parity, and SHA-256 are recorded in the completion response; changes remain unstaged on `feat/v1-projects-local-runner`.

# 2026-12-21 — A7 Final AGY Repair Batch
- Completed remaining A7/AGY repairs across `core/advisor_budget.py`, `generators/ai_generator.py`, `analysis/deep_advisor.py`, `analysis/assistant_service.py`, and `tests/unit/test_a7_deep_advisor.py`: rolling-window folding with single-fold guard on expired unsettled entries, independent per-reservation cancellation, frozen startup budget enforcement, `QuotaFailure` violation/mixed-tool-part rejection, finite non-shortening `Retry-After`/`RetryInfo` cooldowns with single half-open recovery probe and concurrency-safe cooldown preservation, full 8-question bounded evidence (`criterion_id`) & `E0` navigation, strict usage & dispatch accounting, DEL/surrogate/scheme output filtering, local-context cache isolation, exception-safe slot/`_inflight`/probe cleanup with fallback on post-provider errors, and A6 `next_actions` completeness/gate confidence checks aligned to `coverage_status="assessed"|"partial"`.
- Verification after final edits: `test_a7_deep_advisor.py` + `test_analysis_api.py` (**24 passed**); scoped Ruff check and format check passed (prior 7-file gate before residual 4-fix batch: 90 passed; earlier full suite before directed corrections: 1,326 passed, 1 skipped).
- Final cumulative review archive `E:\APIScope\ApiScope-Phase-A7-AGY-Final-Review.zip` verified for ZIP integrity, repository parity, baseline diff, metadata, and SHA-256 checksums.

# 2026-12-21 — A7 Directed Correction
- Fixed mutation projection to reuse A6 validated report counts; captured server advisor configuration at app construction and masked its key representation.
- Added explicit JSON schema instructions, bounded combined prompt sizing, stricter non-200 provider classification, and retained historical A7 verification results separately.
- Focused A7/A6/API/provider/planning gate: **84 passed**; scoped Ruff, formatting and CRLF-aware diff checks passed.
- Earlier full suite (before this correction): 1,326 passed, 1 skipped; no full suite was rerun as directed. Corrected review ZIP details are in the completion response.

# 2026-12-21 — Phase A7 Optional Gemini Deep Analysis
- Added the authenticated strict deep-analysis POST with unchanged deterministic A6 answer, bounded evidence projection, validated advisory-only Gemini output, safe fallbacks, TTL/LRU cache, shared rolling budget and cooldown.
- Corrected A6 historical unknown assertion confidence and conservative `next_actions`; added mocked provider, budget, cache, output-validation and authenticated API regressions.
- Focused A7/A6/API/provider checks: **46 passed**. Full suite: **1,326 passed, 1 skipped in 194.81s** (existing Windows symlink skip); Ruff, 252-file format, compileall and CRLF-aware diff checks passed.
- Work remains unstaged and uncommitted. Cumulative review ZIP verification details are in the completion response.

# 2026-12-21 — A6 Consolidated Final Corrections
- Corrected coverage percentages, baseline-missing verdicts, status-consistent gate counts, historical verification, assistant projections/navigation/confidence, corrupt mutation selection, strict selector/policy handling, CLI parity/path safety, and substantive escaped exports.
- Added behavioral regressions for real A5 coverage/comparison structures, every case-evidence outcome, mutation ambiguity with corrupt siblings, policy parity, Markdown/JSON bounds and injection, CLI exit behavior, and destination path checks.
- Focused A6/A5 gate: **84 passed**. Final full suite: **1,316 passed, 1 skipped in 196.67s**; Ruff, 249-file format, compileall, and CRLF-aware diff checks passed.
- Corrected cumulative archive and verified inventory, ZIP integrity, both synthetic log fixtures, and per-file worktree byte parity; no stage, commit, push, reset, stash, or clean.

# 2026-12-21 — A5 Directed Final Acceptance Repairs
- Fixed latency identity projection and full-scope aggregate statistics; tightened shared blocked/failed evidence, mutation navigation allowlist/size validation, run-list duration/provenance projection, zero-baseline latency verdicts, and bounded operation-only OpenAPI reference processing.
- Added regressions for exact latency identity and fingerprint secrecy, a 1,001-group tail regression, blocked contradictory evidence and coverage failure classes, corrupt oversized/extra-key navigation with valid sibling isolation, nonfinite run listing, zero baseline, and aggregate reference budget.
- Affected A5/repository/job/latency/OpenAPI/API/RunService/inventory tests: 143 passed. Scoped Ruff/format, compilation and CRLF-aware diff checks passed.
- Prior full repository gate remains 1,288 passed, 1 skipped; it predates this directed follow-up and was not rerun per request.
- Fresh archive: E:\APIScope\ApiScope-Phase-A5-Final-Review.zip; no stage, commit, push, reset, stash, or clean.

# 2026-12-21 — A5 Consolidated Final Corrections
- Corrected conservative shared execution evidence, exact source case indexes, one-to-one parameter matching, reusable latency statistics, coverage attribution/rollups, strict mutation navigation validation, non-initializing SQLite reads, and pre-hydration/detail/spec bounds.
- Added regressions for contradictory/legacy evidence, RunService extraction and assertionless outcomes, filtered navigation, duplicate/mixed identities, parameterized latency, bounded comparison details, unsafe metadata, read-only GETs, and exact 503/413 contracts.
- Focused A5/repository/job/API/RunService/latency/inventory gate: 130 passed before final full-suite run. Final full suite: 1,288 passed, 1 skipped in 186.92s. Ruff check passed; format check passed (243 files); compileall and CRLF-aware diff check passed.
- Review archive requested at E:\APIScope\ApiScope-Phase-A5-Corrected-Review.zip; no stage, commit, push, reset, stash, or clean.

# 2026-12-21 — Phase A5 Run Comparison, Coverage and Mutation Evidence
- Added nullable policy-blocked evidence persistence, bounded run summaries, exact run-scoped mutation-report lookup with corrupt-report isolation, and read-only authenticated run comparison/coverage APIs.
- Added deterministic comparison identities/outcomes/context, safe navigation, per-case latency deltas with grouped LatencyDriftAnalyzer statistics, and method-aware current-workspace OpenAPI operation coverage with distinct rollups and separate mutation evidence.
- Focused A5 persistence, comparison, coverage, API, latency and endpoint-inventory regressions: 74 passed. Final full suite: 1,275 passed, 1 skipped; Ruff, format (243 files), compileall and CRLF-aware diff check passed.
- A6 assistant/release readiness/exports, A7 conditional Gemini analysis, frontend work and deployment remain deferred; no Git staging/history operation was performed.

# 2026-12-21 — Policy Denial Diagnostic Confidentiality
- Removed raw request URLs from shared execution-policy denial text; diagnostics retain safe method, risk, policy mode, and concise denial explanation.
- Added custom query API-key and URL-path credential regressions: Manual Lab returns 403 without dispatch or credential disclosure; a persisted RunService denial retains safe `skip_reason` and `dispatch_attempted=false`.
- Focused gate: 73 passed across mutation authorization, RunService, and Manual Lab; file-scoped Ruff and format checks passed.
- Cumulative A1–A4 review ZIP regenerated and verified with per-file SHA-256 inventory and byte equality; archive metadata contains the focused verification results.

# 2026-12-21 — Phase 4A1–A4 Directed Remaining Corrections
- Completed credential projection/restoration in `web/suite_workspace.py` and `web/manual_lab.py` (new/switched `api_key` auth references, case-insensitive custom header names, `request.params` query keys, cookie API-key consistency, recursive validation of new list elements, and `_project_test` historical resolution).
- Fixed update rename collision checks (`409 duplicate_test_identity`), normalized update identity handling, and full suite/test validation in `_read()` so invalid suites are marked non-editable and excluded from `/api/workspace/readiness` while empty suites remain editable.
- Added structured `policy_blocked` evidence across `core/results.py`, `core/executor.py`, `core/run_service.py`, and `web/manual_lab.py` to distinguish pre-dispatch `403 execution_blocked`, `not_dispatched` (e.g., missing variables), `blocked_after_dispatch`, `transport_error`, and `response_received` without fragile message substring matching or misusing `dispatch_attempted=False`.
- Moved Manual Lab synchronous validation, semaphore-guarded execution, and cleanup to `run_in_threadpool` after bounded async body streaming so `/healthz` stays responsive under active Manual Lab load while enforcing the 4-request concurrency ceiling.
- Verification: focused regression suite 127 passed in 8.80s; final full `pytest tests -q` 1,265 passed, 1 skipped in 180.63s (Windows symlink fixture unavailable); Ruff, format check (237 files), `compileall`, and CRLF-aware `git diff --check` passed. Cumulative review archive and `review/metadata.json` updated with latest verification results and preserved `sample_app/logs/access.log` and `sample_app/logs/app.log`.

# 2026-12-21 — Phase 4A1–A4 Consolidated Foundation Correction
- Corrected the server production authorization floor, protected suite credential projection/restoration and atomic suite editing/discovery bounds, Manual Lab HTTP decoding/client isolation/strict limits, historical and target-specific navigation, and nullable persistence/provenance evidence.
- Added regression coverage for synchronous and Manual Lab production fencing with zero dispatch, credential references and custom API-key query round trips, suite lifecycle/integrity, compressed responses, authentication/CSRF, and timeout/assertion evidence; findings F01–F12 and AGY-01–06 are mapped in `.ai/HANDOFF.md`.
- Verification: final full `pytest tests -q` passed 1,259 tests with 1 existing Windows symlink skip in 192.01s; repository Ruff check passed; format check passed (237 files); `compileall` passed; CRLF-aware `git diff --check` passed. Final Manual Lab and navigation-focused run passed 11 tests.
- Windows symlink fixture remains unavailable on this host. Changes remain unstaged and uncommitted; archive verification includes the exact tracked synthetic `sample_app/logs/access.log` and `sample_app/logs/app.log` fixtures.

# 2026-12-20 — Phase 4A-1 Provenance and Persistence
- Added nullable run/case provenance, loaded-definition fingerprints, workspace-relative references, and non-secret environment, selection, and parameter identities; mutation baselines persist their immutable loaded-input manifest and explicit target navigation.
- Added idempotent SQLite migrations for legacy run/case/report schemas. Historical records remain NULL for missing provenance; no heuristic reconstruction or report scoring/lifecycle changes.
- Preserved the existing authentication round-trip implementation. Updated synchronous API/CLI runs, background suite jobs, mutation campaigns, report retrieval, and repository persistence.
- Focused affected tests: 170 passed, 1 skipped (Windows symlink creation unavailable). Scoped Ruff passed; format check passed (18 files); `git -c core.whitespace=cr-at-eol diff --check` passed.
- Remaining Phase 4A work: suite management, regression-save flow, Manual Lab, comparison, coverage/intelligence, assistant, Gemini advisor, exports, frontend API contract, and broader verification; no full regression suite or review ZIP run/created.

# 2026-12-20 — Phase 4A partial checkpoint
- Read-only preflight matched the requested baseline: `feat/v1-manual-lab-frontend`, HEAD `0338c9e929be86afb929a22d7657cc245652d62a`, initially clean.
- Added YAML parse/serialization round-trip support for bearer, basic, and API-key auth using existing auth models; added parameterized round-trip regression coverage.
- Focused verification: `.venv` pytest `tests/unit/test_definitions.py -q` — 49 passed; scoped Ruff check and CRLF-aware diff check passed. Initial run had a pytest collection error from imported serializer, fixed by aliasing the test import.
- Phase 4A-1/2/3 remain incomplete: provenance/migrations, suite management, manual lab, comparison, coverage/intelligence, Gemini, exports, broad API integration and consolidated verification are not implemented in this checkpoint.
- No Git staging/history operations or archive creation. Resume from the above baseline and continue Phase 4A; no audit or completion claim is made.

# ApiScope Batch 3C Final Scoped Repair — 2026-12-20
- Replaced synthetic redaction runtime variables with per-row contextual credential state; short credentials now receive provenance-aware masking after execution, including sensitive assertion diagnostics and structured previews.
- Moved qualification progress emission to immediately before campaign execution and made nonempty whitespace-only direct-worker tag filters fail closed.
- Regressions: user variable preservation/missing resolution, short one-to-three-character credential evidence/persistence and raw chaining, row isolation, qualification-stage observation, and direct worker whitespace tags.
- Verification: six-file focused gate 176 passed, 1 skipped; final full suite 1,232 passed, 1 skipped in 179.34s; Ruff, format (231 files), compileall, and CRLF-aware diff check passed.
- Limits: existing Windows symlink test unavailable; synchronous assertion/evaluation work remains cooperatively timed; historical rows remain unchanged.

# ApiScope Batch 3C Consolidated Final Correction — 2026-12-20
- C3-01–08 corrected immutable selection, shared credential classification/redaction, lifecycle callback boundaries, strict report integrity, bounded input reads, report completeness/progress, and overflow-safe numeric handling.
- Added regressions for empty selection before dispatch/save/reload, bounded input overflow, unknown-total progress, callback propagation, and consistent report fixtures; focused coverage exercises API, RunService redaction, repository validation, and offline replay.
- Verification: focused 170 passed, 1 skipped; full suite 1,226 passed, 1 skipped in 172.73s; Ruff passed; format passed (231 files); compileall passed; CRLF-aware diff check passed.
- Limits: Windows symlink test unavailable; synchronous assertion and evaluation work remains cooperative. Worktree remains unstaged on `feat/step-3-mutation-testing` at `3e64453189418352aa4eb58eacc4b87910857877`.

# ApiScope Batch 3C Final Integration — 2026-12-20
- Integrated trusted single-invocation RunService capture, immutable hashed inputs, offline-only mutation qualification/evaluation, strict APIs, existing worker/progress/SSE, and Runs report controls.
- Added atomic mutation-report storage and idempotent pre-worker SQLite job-type migration; baseline run links detach safely, and report retrieval validates bounded strict JSON.
- Verification: focused 166 passed, 1 skipped; full suite 1,222 passed, 1 skipped; Ruff, format (231 files), compileall, SQL/layering scan, and CRLF-aware diff check passed.
- Limits: existing Windows symlink fixture unavailable; synchronous assertion/evaluation work remains cooperatively timed; old unknown custom credential headers cannot be retroactively identified; Review ZIP: ApiScope-Step-3C-Review-20261220-171251.zip.
# 2026-12-20 — Batch 3B Final Directed Corrections
- R-01 fixed exact-budget truncation, zero-budget behavior, unique omitted-mutant accounting, partial campaign status and deterministic reason precedence; score denominator remains KILLED + SURVIVED only.
- R-02 moved contextual URL/body/header evidence comparison to the successful unmutated RunService replay, added environment binding, and tested parameterized auth, row-specific extracted secrets, environment echoes, tampered evidence and zero network use. Timeout uses a controlled monotonic clock.
- Verification: requested focused gate 259 passed; Ruff check and format check passed; `py_compile` passed; CRLF-aware diff check passed. Deterministic timeout test repeated 20 times. No full suite rerun (per directed scope).
- Scope limitation: existing RunService public `response_headers` does not mask `X-Api-Key` or `X-Custom-Session`; this pass keeps those values out of mutation reports and does not modify out-of-scope RunService behavior.
- Files: `src/apiscope/trust/mutation_proxy.py`, `tests/unit/test_mutation_proxy.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`; branch/HEAD retained at `feat/step-3-mutation-testing` / `19376f44ed4ae4ca2469e81c709123dad23a8b06`.
# 2026-12-20 — Batch 3B Consolidated Correctness and Safety Corrections
- Hardened offline mutation scoring, baseline evidence requalification, ordered prefix replay, request matching, candidate limits, JSON path handling, coherent HTTP mutations, correlation policy, and safe provenance; generation exclusions now expose bounded-depth/work gaps and make scores partial.
- Added end-to-end regressions for real RunService replay, clean-baseline replay, target-only scoring, request identity, network call counters, timeout/cancellation, limits, evidence failures, and deterministic 8-killed/5-survived scoring.
- Verification: focused execution/safety/assertion/mutation batch 233 passed, 1 skipped; full `pytest tests -q` 1,186 passed, 1 skipped in 136.72s; Ruff check and format check passed (229 files); compileall and CRLF-aware diff check passed.
- Files: `src/apiscope/trust/mutation_proxy.py`, `tests/unit/test_mutation_proxy.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`; corrected cumulative review archive created outside the repository.
- Branch/HEAD retained: `feat/step-3-mutation-testing` / `19376f44ed4ae4ca2469e81c709123dad23a8b06`; changes remain unstaged and uncommitted.
## 2026-12-20 — Batch 3B Offline Mutation Engine
- Baseline `feat/step-3-mutation-testing` at `19376f44ed4ae4ca2469e81c709123dad23a8b06`; preflight confirmed clean worktree and empty index.
- Added bounded deterministic status, JSON value/type/structure and eligible-header mutation generation; baseline qualification; ordered exact offline replay through RunService and AssertionEngine; conservative classification and count-weighted Oracle Kill Score.
- Focused final gate: 267 passed, 1 skipped. Mutation-proxy tests: 16 passed. Full suite: 1,166 passed, 1 skipped in 107.33s. Ruff, format (229 files), compileall and CRLF-aware diff check passed; Windows symlink fixture unavailable.
- Files: new `src/apiscope/trust/mutation_proxy.py`, new `tests/unit/test_mutation_proxy.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`. Trusted captures are caller-supplied; no live capture or redirect/retry trace acquisition, persistence, web, job, UI, or Batch 3C integration.

# 2026-12-19 - Batch 3A execution safety and result diagnostics
- Enforced per-hop operation policy and production fencing. Shared explicit-policy and legacy-flag resolution across execution and preview.
- Added assertion rule validation, evaluator-error counts, independent assertion outcomes and timeout warnings. Failed producers invalidate seeded variables.
- Verified 261 focused tests and 1,098 full-suite tests passed. Each run skipped the existing Windows symlink fixture. Ruff, format, compileall and diff checks passed.
- Review uses branch feat/step-3-mutation-testing at 9a659ec7d18547b95f03721097663d7e2315269d. All changes are unstaged.

# 2026-12-18 — Phase 2D-3 Consolidated Corrections
- Fixed live SSE progress updates and guarded dashboard status/progress against stale, malformed, or terminal-regressing events.
- Applied the guided worker's server/request production floor before persistence; blank environments and mutation requests without confirmation are rejected.
- Added cursor-aware EventSource reconnects, bounded paginated history recovery, a Node behavior harness, and HTTP/API/SSE regressions; focused batch: 67 passed.
- Final gate: 1,055 passed, 1 skipped in 109.89s; Ruff, formatting (227 files), compileall, and CRLF-aware diff check passed. Corrected cumulative ZIP: `E:\APIScope\ApiScope-Phase-2D-3-Corrected-Review-20261218-171746.zip`.

# 2026-12-18 — Phase 2D-3 Background Jobs API and Dashboard
- Added authenticated suite/guided job submission, operator-wide status/history/cancel APIs, strict cursors and bounded SSE replay with terminal-event draining.
- Added shared Runs/Guided background controls, active/recent panels, safe DOM event rendering, reconnect/polling recovery, and a finite Uvicorn shutdown timeout.
- Final gate: 1,043 passed, 1 skipped (Windows symlink creation unavailable); Ruff, formatting, compileall, and CRLF-aware diff check passed.
- Cumulative review ZIP: `E:\APIScope\ApiScope-Phase-2D-3-Review-20261218-163607.zip`; created outside the repository. No stage, commit, push, reset, clean, or stash.

# 2026-12-18 — Targeted Phase 2D-2 Worker Read Hardening
- Added bounded retries for transient post-claim and cancellation-conflict `get_job()` reads; permanent errors are not retried, and retry waits stop promptly on shutdown.
- Exhausted post-claim reads are logged, leave the claimed row RUNNING for startup recovery, clean active-job registration, and stop the worker from claiming another job; verified retry success executes once and cancellation remains cooperative.
- Targeted worker tests: `tests/unit/test_job_manager.py` — 33 passed, 1 skipped (Windows symlink creation unavailable). Ruff, format, and `py_compile` passed on the two changed Python files.
- Commands: `pytest tests/unit/test_job_manager.py -q`; file-scoped `ruff check`, `ruff format --check`, and `py_compile` for `manager.py` and `test_job_manager.py`. No full suite or repository-wide checks run.
- Initial dirty worktree preserved; branch/HEAD remain `feat/v1-phase-2b-auth-csrf-mutation` / `c22fdb2304e869adb6ea6def96d39c5135b3b818`; cumulative review ZIP: `E:\APIScope\ApiScope-Phase-2D-2-Worker-Hardening-Review-20261218-100644.zip`.

# 2026-12-18 — Phase 2D-2 Consolidated Corrections and Final Verification
- Corrected lifecycle locking/cleanup, progress cancellation conflicts, cancellation ownership and retry interruption, empty-selection cancellation races, guided-stage skipped progress, production-floor authorization, cross-platform path kinds, UTF-8 byte limits, and permanent persistence-error classification.
- Added regressions for blocked SQLite shutdown, terminal operation lock release, cancellation races/retry interruption, suite/guided permanent progress-write failures, path and environment validation, 5/50/150-case persistence behavior, guided stage progress, lifespan exception cleanup, and Unicode persistence errors.
- Final verification via `.venv`: full suite 1,026 passed, 1 skipped (Windows symlink creation unavailable); Ruff and formatting passed; compileall passed; architecture/SQL scan found no new upward imports or SQLite calls outside the data layer; CRLF-aware diff check passed.
- Files: all cumulative uncommitted Phase 2D-1 and 2D-2 paths listed in `.ai/HANDOFF.md`. Branch `feat/v1-phase-2b-auth-csrf-mutation`, HEAD `c22fdb2304e869adb6ea6def96d39c5135b3b818`; no staging, commit, push, reset, clean, or stash.
- Review ZIP: created outside the repository at `E:\APIScope`; full inventory and known limitations are recorded in `.ai/HANDOFF.md`.

# 2026-12-17 — Phase 2C-2 Final Guided Workspace Correction
- Added trusted `approval_workspace_root` to guided options: web uses configured base_dir, CLI uses invocation cwd, and direct callers use explicit root or safe cwd fallback; contract containment remains enforced.
- Guided review warning now reports the count of AI proposals still unapproved. Tests cover Stage 3 approval, Stage 4 compilation, Stage 5 fixtures, unchanged source plan, preview-only execution, and external contract rejection.
- Verification via `.venv`: focused guided/CLI/web approval tests 53 passed; Ruff passed; format check passed (218 files); full suite 976 passed in 133.14s; CRLF-aware diff check passed.
- Regenerated `%TEMP%\apiscope-phase2c2-review.zip` against `94df813` with complete diff, all changed/new files, Git state and actual verification outputs; Phase 2C-2 remains pending GPT/AGY review.
# 2026-12-17 — Phase 2C-2 Final CLI Integration Corrections
- CLI plan fingerprints now use the trusted invocation workspace root; approved plans in output directories can reference in-workspace contracts while outside contracts remain blocked.
- Centralized CLI DB resolution: APISCOPE_DB_PATH wins; otherwise reuse only an existing ready `.apiscope/history.db`; compile, prepare and guided share the result without creating a missing database. README documents custom `serve --db` sharing.
- Verification via `.venv`: focused CLI/web approval/guided tests 42 passed; Ruff passed; format check passed (218 files); full suite 975 passed in 128.20s; CRLF-aware diff check passed.
- Regenerated `%TEMP%\apiscope-phase2c2-review.zip` against `94df813`, including complete diff, all changed/new files, Git state and actual verification outputs; Phase 2C-2 remains pending GPT/AGY review.
# 2026-12-17 — Phase 2C-2 GPT Review Corrections
- Removed the individual approval form's redundant TTL field so HTML uses the strict default; invalid form values and JSON boolean/string/float TTL values remain rejected.
- Guided human-review warning now depends on effective AI approval state; storage-unavailable warning remains separate and proposals stay blocked. Documented the page's two-read status/expiry race without changing Phase 2C-1.
- Verification via `.venv`: focused web/guided tests 24 passed; Ruff passed; format check passed (218 files); full suite 971 passed in 89.24s.
- Regenerated `%TEMP%\apiscope-phase2c2-review.zip` with full baseline `94df813` diff, changed/new files, Git state and actual verification output; Phase 2C-2 remains pending GPT/AGY review.
# 2026-12-17 — Phase 2C-2 Persistent Planning Approval Integration
- Reused committed Phase 2C-1 persistence/fingerprinting; integrated shared plan resolution, strict approve/revoke APIs, dashboard effective states and CSRF-protected forms.
- Added approval overlays to CLI compile/prepare and guided stages 3–5; proposals fail closed without configured/available storage, and guided remains preview-only.
- Verification via `.venv`: focused web/guided/CLI tests 30 passed; Ruff check passed; format check passed (218 files); full suite 970 passed in 101.14s; CRLF-aware diff check passed.
- Review ZIP `%TEMP%\apiscope-phase2c2-review.zip` contains the full `94df813` diff, all changed/new files, Git state, verification, summary and limitations; pending GPT review and AGY audit.
# 2026-12-17 — Phase 2C-1 Invalid Decision Hardening
- `PlanningApprovalRepository._from_row()` now accepts only APPROVED/REVOKED and raises `MalformedApprovalRecordError` for any corrupted persisted decision.
- The existing single-snapshot evaluation maps malformed decisions to STORAGE_UNAVAILABLE for all AI proposals and preserves deterministic intrinsic statuses.
- Added a direct SQLite corruption regression with check constraints disabled, verifying no AI promotion and intact deterministic status.
- Verification via `.venv`: focused approval/planning/repository tests 54 passed; Ruff check and format check passed (217 files); full suite 960 passed in 130.27s.
- Files: repositories.py, test_planning_approval.py, HANDOFF.md, REPORT.md. Stage 2C-2 untouched; pending final GPT review and AGY confirmation.

# 2026-12-17 — Phase 2C-1 Final Audit Hardening
- Repository row decoding now rejects missing, empty, malformed, or timezone-naive required timestamps and enforces approval/revocation expiry invariants.
- Approval evaluation maps malformed persisted records to STORAGE_UNAVAILABLE for every AI proposal from the failed snapshot while preserving deterministic intrinsic states; never-approved revocation maps to ApprovalError.
- Added direct-SQL corruption regressions for decided_at/expires_at, complete history rejection, fail-closed overlays, and revocation error consistency.
- Verification via `.venv`: focused approval/planning/repository tests 53 passed; Ruff check and format check passed (217 files); full suite 959 passed in 125.69s.
- Files: repositories.py, approval_service.py, test_planning_approval.py, HANDOFF.md, REPORT.md. No Stage 2C-2 work; pending final GPT review and AGY confirmation.

# 2026-12-17 — Phase 2C-1 GPT Review: Fingerprint and Snapshot Fixes
- Excluded approval-derived `approval_summary` and `by_approval` aggregates from effective plan hashing while preserving meaningful summary fields.
- Changed approval evaluation to one `list_current_for_plan()` snapshot; SQLite/OS read failures now mark every AI proposal unavailable while deterministic intrinsic status remains intact.
- Added regressions for realistic generated summaries, meaningful edits, one-read behavior, total fail-closed snapshots, and approved/stale/expired/revoked states.
- Verification via `.venv`: focused tests 46 passed; Ruff check passed; Ruff format check passed (217 files); full suite 952 passed in 137.98s.
- Files: approval_service.py, test_planning_approval.py, REPORT.md, HANDOFF.md. Stage 2C-2 remains out of scope; awaiting GPT review and AGY audit.

# 2026-12-17 — Phase 2C-1 GPT Review Corrections
- Corrected intrinsic approval evaluation, nonempty/unique/known ID validation, strict TTL checks, and timezone-aware timestamp validation.
- Approval records are no longer mutated; repository writes preserve supplied UUIDs, return persisted rows, and keep insert-before-supersede ordering under immediate transactions.
- Expanded tests for stale/missing/expired states, deterministic status, contract changes and unsafe paths, rollback injection, database failures, concurrency, and plan identity.
- Verification via `.venv`: focused approval/planning/repository tests passed (42); Ruff check and format check passed; full suite passed (948 in 93.79s). Stage 2C-2 remains unimplemented.
- Files: approval_service.py, repositories.py, test_planning_approval.py, HANDOFF.md, REPORT.md. Awaiting GPT review and AGY audit.

## 2026-12-16 — Phase 2B-3 Stage B Web Mutation Authorization
- Added FastAPI-independent `authorize_execution_policy`; web authorization is read-only by default, requires server opt-in plus isolated-environment confirmation for ordinary mutations, and denies production aliases/metadata.
- Added strict request flags/extra-field rejection, loaded YAML `is_production` metadata (default false for legacy YAML), explicit `safety_policy` propagation, and `serve --allow-mutation` (default off); destructive/unknown requests stay blocked and guided remains preview-only.
- Focused authorization/web/CLI/safety/SSRF/redirect checks: 114 passed. Full suite: 935 passed, 0 warnings; Ruff check passed; Ruff format check passed (215 files).
- Files: README, safety.py, environment.py, web/app.py, cli/main.py, test_web_trigger_and_cli_serve.py, test_web_professional_dashboard.py, new test_web_mutation_safety.py, new test_mutation_authorization.py, HANDOFF.md. Stage B awaits GPT/AGY review.

## 2026-12-16 — Phase 2B-3 Stage A Policy Permission Decoupling
- `ExecutionSafetyPolicy.allow_destructive` now accepts `None` for legacy inference or explicit `True`/`False`; destructive evaluation depends only on that resolved permission.
- Ordinary MUTATING permission remains independent; UNKNOWN and production mutations remain blocked, and classification/overrides are unchanged.
- Added truth-table, independent-permission, clone, legacy mode and production regression tests; CLI callers retain inferred destructive behavior when they omit the argument.
- Focused tests: 38 passed; full suite: 911 passed, 0 warnings; Ruff check passed; format check passed (213 files). Phase 2B-3 Stage A awaits GPT review before Stage B.

## 2026-12-16 — Phase 2B-2C CSRF Token Flake Correction
- Updated `test_stale_stockpile_artifacts_are_ignored_without_stockpile_spec` to inspect visible planning HTML text via `html.parser`, excluding dynamic meta attributes and script/style content.
- Preserved stale-artifact guarantees by asserting the stale plan ID/title, scenario ID/name, operation ID, and counts `205`/`60` are absent while the no-plan state remains visible.
- Repeated the affected test 30 times: 30/30 passed; artifact-gating file: 5 passed; no production/security code changed.
- Verification via `.venv`: Ruff passed; format check passed (213 files); full suite passed (900 passed, 0 warnings). Phase 2B-2C awaits GPT and AGY verification.

## 2026-12-16 — Phase 2B-2C Dashboard CSRF Integration
- Added `render_authenticated()` using only validated `request.state.session_hash`; covered all authenticated pages and the run-not-found 404, with public login isolated.
- Inventory: login POST, logout POST, guided POST, conditional planning approval POST, and JS-only GET-default trigger form; one `/api/runs` POST now uses `apiscopeFetch()`, with no XHR or other fetch calls.
- Added shared session token meta/logout form, same-origin unsafe fetch protection, removed unused legacy helpers, enabled Jinja HTML-safe `tojson`, and verified no-store behavior.
- Verification via `.venv`: Ruff passed, format passed (213 files), full suite passed (900 passed, 0 warnings); Phase 2B-3 remains pending and this phase awaits GPT/AGY review.

## 2026-12-16 — Phase 2B-2B Targeted GPT Review Corrections
- `CsrfAuthMiddleware` now treats only `POST /login` as a login submission; every other unsafe `/login` method uses authenticated session-bound CSRF, while POST login behavior is unchanged.
- Multipart form inspection retains and closes its temporary Starlette `Request` in `finally`; body size limits and parsing semantics remain unchanged.
- Added regressions for `PUT /login` rejecting the login form token and accepting a session token, and chunked URL-encoded form token extraction with exact downstream body replay.
- Verification via `.venv`: Ruff check passed; format check passed (212 files); full `pytest tests -q` passed (895 passed, 0 warnings); no Git history operations performed.

## 2026-12-16 — Phase 2B-2B Centralized CSRF Middleware and Login Protection
- Added pure ASGI authentication-before-CSRF enforcement for every unsafe method, session-bound tokens, strict Origin/Referer checks, duplicate-header rejection, security response headers, and signed login-CSRF cookie/form validation.
- Files: `src/apiscope/web/app.py`, `src/apiscope/web/security.py`, new `src/apiscope/web/middleware.py`, `tests/conftest.py`, `tests/integration/test_web_auth.py`, new `tests/integration/test_web_csrf_middleware.py`, `tests/unit/test_web_csrf_unit.py`, `tests/unit/test_web_professional_dashboard.py`.
- Integration tests cover middleware ordering, future methods, login/session token cases, unchanged URL-encoded/chunked/JSON bodies, 413 oversized forms, unsupported content, duplicate headers, origins, and security headers on success/errors/downloads.
- Verification via `.venv`: Ruff passed; format check passed (212 files); focused auth/middleware tests 65 passed; full suite 893 passed, 0 warnings.
- Phase 2B-2B awaits GPT source review, then AGY audit; dashboard-wide forms/JavaScript remain 2B-2C. No approval declared.

## 2026-12-16 — Phase 2B-2A CSRF Primitives and Configuration
- Added validated `APISCOPE_CSRF_SECRET` resolution (32-byte ephemeral process key when absent/empty; explicit values require 32+ non-whitespace characters) and masked `DashboardConfig.csrf_secret` representation; legacy route helpers now use the resolved app-lifetime key.
- Added pure session-bound and login double-submit CSRF generation/verification helpers with HMAC-SHA256 domain separation, bounded timestamps, constant-time MAC comparison, independent tab tokens and reusable pre-auth binding cookies.
- Added pure strict Origin/Referer validation for trusted scheme + host, normalized effective ports and IPv6; no proxy-header trust or route enforcement was introduced.
- Verification via `.venv`: Ruff passed; format check passed (210 files); focused CSRF/web security tests 50 passed; full suite 879 passed, 0 warnings.
- CSRF enforcement is not yet universal; middleware/templates remain for 2B-2B/2B-2C. Multi-worker deployments must configure a shared explicit CSRF secret. This substep awaits GPT review.
## 2026-12-16 — Phase 2B-1 Final Security Hardening
- Rejects whitespace-only passwords while retaining meaningful spaces and the 16-character minimum; direct `create_web_app()` calls without resolved bind config now require an explicit password, while CLI-resolved loopback still generates an ephemeral one and non-loopback still rejects missing credentials.
- Tests cover sixteen-space rejection, meaningful embedded/trailing spaces, minimum length, direct factory fail-closed behavior, and CLI loopback/non-loopback policy.
- Updated historical `/healthz` readiness documentation to include all required tables: `runs`, `case_results`, `assertion_results`, `web_sessions`.
- Verification via `.venv`: Ruff passed; formatting passed (209 files); focused auth/CLI tests 32 passed; full suite 850 passed, 0 warnings.
- Phase 2B-1 remains subject to final GPT review; 2B-2 and 2B-3 remain deferred.
## 2026-12-16 — Phase 2B-1 Final GPT Review Corrections
- `REQUIRED_TABLES` now includes `web_sessions`; readiness fails for otherwise valid databases missing the authentication session table. `/healthz` response format is unchanged.
- Logout now returns generic HTTP 503 on SQLite/OS revocation errors without success redirect or cookie-clearing response.
- Planning approval regression now uses a raw lifespan-enabled TestClient and asserts unauthenticated 401; authenticated approval flow remains separate.
- Verification via `.venv`: Ruff passed; format check passed (209 files); focused healthz/auth/professional-dashboard tests 60 passed; full suite 846 passed, 0 warnings.
- Phase 2B-1 remains pending GPT source review and AGY independent audit; 2B-2 and 2B-3 remain deferred.
## 2026-12-16 — Phase 2B-1 GPT Review Corrections
- Corrected Docker smoke to assert unauthenticated `/api/health` is 401, log in using disposable CI credentials, retain the cookie jar, and assert authenticated empty-history `/api/health` remains 404; `/healthz` unchanged.
- Empty/unset auth passwords now follow loopback ephemeral/non-loopback reject policy; malformed `APISCOPE_COOKIE_SECURE` now raises `ConfigurationError` (valid true/false, 1/0, yes/no; default false).
- Added auth regressions for empty/unset bind configurations, cookie flags, session fixation, hash-only persistence, storage/auth DB failure closure, and secret leakage.
- Verification via `.venv`: Ruff passed; formatting passed (209 files); full suite 844 passed, 0 warnings. `docker compose config -q` passed; Docker daemon unavailable, so runtime smoke was not run.
- Scope remains Phase 2B-1; session-bound CSRF redesign (2B-2) and mutation safety (2B-3) remain deferred. No approval declared.
## 2026-12-16 — Phase 2B-1 Single-Operator Authentication
- Implemented password verification with salted scrypt, loopback-only ephemeral credentials, bind-host enforcement, SQLite `web_sessions` hashed-token storage, absolute TTL, and login/logout routes with protected-route middleware.
- Public routes: `GET /healthz`, `GET /login`, `POST /login`; every other registered route requires a valid server-side session. Login redirects are restricted to safe local paths.
- New settings: `APISCOPE_AUTH_PASSWORD`, `APISCOPE_SESSION_TTL_SECONDS` (300–86400; default 28800), and `APISCOPE_COOKIE_SECURE`; `.env.example`, Compose password forwarding, and disposable CI smoke credentials updated.
- Existing web tests now authenticate through the real login endpoint; new auth integration tests cover every registered route, login/logout, session expiry and loopback/non-loopback handling.
- Verification: Ruff passed; formatting passed (209 files); full suite 831 passed. Phase 2B-2 universal session-bound CSRF and Phase 2B-3 mutation-safety work remain pending; Docker runtime status was not independently verified in this pass.
## 2026-12-16 — Phase 2A Dispatch-Evidence Final Corrections
- Files changed this pass: `src/apiscope/core/executor.py`, `src/apiscope/execution/service.py`, `src/apiscope/execution/models.py`, `tests/unit/test_dispatch_evidence.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- Redirect hop exceptions now preserve prior successful dispatch evidence; initial hop semantics and retries remain unchanged. Workflow deadline and synthetic pre-execution gates carry `False` through CaseResult conversion.
- Regression coverage includes redirect PoolTimeout/InvalidURL, initial PoolTimeout, setup/test deadline gates, and synthetic gate conversion/coverage classification.
- Verification via `.venv`: Ruff passed; format check passed (207 files); focused dispatch/workflow tests 46 passed; full suite 827 passed in 66.00s.
- No known NO_PROXY retry needed; no tests or application behavior outside authorized evidence semantics changed. Phase 2A remains pending GPT review and AGY audit.
## 2026-12-16 — Phase 2A Final Evidence-Integrity Corrections (`feat/v1-phase-2a-dashboard-config`)
- Run-history availability is now explicit: `repo.list_runs()` raising sets `run_history_available=False`, `evidence_available=False`, coverage counts/percentages `None` (Not assessed) and `data_state="history_unavailable"`; a successfully retrieved empty list keeps the genuine no-run behaviour with every documented operation untested.
- Unknown per-case dispatch evidence is never classified as untested or blocked: `_dispatch_evidence_state()` returns attempted (response code or marker `True`), not-dispatched (marker `False`, or SKIPPED/BLOCKED) or unknown (attemptable status, no response code, marker `None`). Operations whose only evidence is unknown are excluded from attempted/blocked/untested, counted in `unknown_dispatch_ops`, and make coverage Not Assessed with an explicit template message; known evidence for the same operation still wins, so valid metrics are preserved when all relevant evidence is known.
- Workflow execution propagates the marker: `WorkflowStepResult.dispatch_attempted: bool | None` is captured from `DISPATCH_ATTEMPTED_ATTRIBUTE` in both the action and cleanup exception handlers (`None` when the exception carries no marker), set to `True` when a response is received, included in `to_dict()`, and passed through `to_case_result()` into `CaseResult` — so workflow `RunResult`s persist and round-trip the evidence. Correlation IDs are still never used as evidence.
- PoolTimeout evidence corrected: `httpx.PoolTimeout` is handled before the generic timeout branch and marks dispatch only if an earlier attempt in the same execution already reached the transport (`dispatched_any`); `httpx.InvalidURL` and the loop-exhaustion fallback likewise preserve prior evidence instead of erasing it. ConnectTimeout, ReadTimeout, WriteTimeout, network failures and valid responses keep their existing classification.
- Files modified: `src/apiscope/web/data_loader.py`, `src/apiscope/web/templates.py`, `src/apiscope/core/executor.py`, `src/apiscope/execution/service.py`, `src/apiscope/execution/models.py`, `tests/unit/test_web_overview_operation_metrics.py`, `tests/unit/test_dispatch_evidence.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`. Blockers 2 and 3, the nullable SQLite migration and the True/False/NULL round-trip are unchanged.
- Tests: 26 in `tests/unit/test_web_overview_operation_metrics.py` (adds successful empty history, `list_runs()` raising, unknown evidence from an unmarked exception and from a legacy NULL row, and unknown evidence not hiding a known attempted operation) and 19 in `tests/unit/test_dispatch_evidence.py` (adds single pre-dispatch PoolTimeout, PoolTimeout after an earlier dispatched attempt, workflow action pre-dispatch rejection `False`, workflow post-dispatch network failure `True`, cleanup failure after dispatch `True`, cleanup rejection before dispatch `False`, unmarked workflow executor exception `None`, and `to_dict()`/`to_run_result()`/SQLite retention). No existing test was weakened or deleted.
- Verification via `.venv`: `ruff check .` All checks passed; `ruff format --check .` 207 files already formatted; `pytest tests -q` 824 passed, 0 warnings with `NO_PROXY`/`no_proxy` unset; as-is this shell shows 81 failed / 743 passed, all caused by the inherited `NO_PROXY=...,[::1],::1` breaking `httpx` (`InvalidURL: Invalid port: ':1]'`) plus downstream CLI exit-code assertions. No staging, commit, push, reset, clean, or stash performed.

## 2026-12-16 — Phase 2A Final Metric Evidence Corrections (`feat/v1-phase-2a-dashboard-config`)
- Dispatch evidence is now explicit, not inferred from correlation IDs: `RequestExecutor` attaches `dispatch_attempted` to every exception it raises (False for safety-policy, target-policy and request-preparation rejections raised before `_dispatch_hop()` and for `httpx.InvalidURL`; True for timeouts, network errors, `TooManyRedirects`, retry exhaustion and all redirect-phase errors after a response was received), and `RunService` records it on `CaseResult` (True on every received response, tri-state `bool | None` so unmarked/custom executor failures stay unknown rather than fabricated).
- Persistence: new nullable `case_results.dispatch_attempted INTEGER` column, idempotent migration in `_migrate_case_results_columns`, and `save_run`/`get_run` round-trip that preserves True/False/NULL; all SQL remains in `src/apiscope/data/repositories.py`.
- Attempted semantics (`web/data_loader.py`): attempted = status in {PASSED, FAILED, ERROR, CLEANUP_FAILED} **and** dispatch evidence (`status_code is not None` or `dispatch_attempted is True`); `SKIPPED`/`BLOCKED` never attempted; a correlation ID alone is never evidence; `CLEANUP_FAILED` is classified by actual dispatch evidence instead of being excluded unconditionally.
- Run evidence availability: `evidence_available` is False when no run is recorded, when `repo.get_run()` raises, or when it returns `None` for a recorded run; coverage is then "Not assessed" with all operation counts and percentages `None` instead of fabricated zeros. No-run and no-findings states are unchanged, and a successfully retrieved zero-case run is still reported as an observed empty run.
- Template: a method category with zero documented operations renders "Not assessed" for the whole numerator/denominator metric instead of `0 / 0`; valid categories and overall coverage are unchanged.
- Files modified: `src/apiscope/core/executor.py`, `src/apiscope/core/results.py`, `src/apiscope/core/run_service.py`, `src/apiscope/data/repositories.py`, `src/apiscope/web/data_loader.py`, `src/apiscope/web/templates.py`, `tests/unit/test_web_overview_operation_metrics.py`, `tests/unit/test_dispatch_evidence.py` (new), `.ai/REPORT.md`, `.ai/HANDOFF.md`. Blockers 2 and 3 and their tests were not reopened.
- Tests: 21 in `tests/unit/test_web_overview_operation_metrics.py` (rewritten, including pre-dispatch rejection, correlation-ID-alone, post-dispatch transport failure, dispatched vs pre-dispatch `CLEANUP_FAILED`, unavailable persisted evidence, retrieved zero-case run, mutations-only and read-only-only rendering) and 11 new in `tests/unit/test_dispatch_evidence.py` (executor marker contract, RunService recording incl. unknown evidence, repository round-trip and legacy-column read). No existing test was weakened or deleted.
- Verification via `.venv`: `ruff check .` All checks passed; `ruff format --check .` 207 files already formatted; `pytest tests -q` 811 passed, 0 warnings with `NO_PROXY`/`no_proxy` unset; as-is this shell shows 81 failed / 730 passed, all caused by the inherited `NO_PROXY=...,[::1],::1` breaking `httpx` (`InvalidURL: Invalid port: ':1]'`) plus CLI exit-code assertions downstream of it. No staging, commit, push, reset, clean, or stash performed.

## 2026-12-16 — Phase 2A Targeted Corrections: AGY Audit Blockers 1–3 (`feat/v1-phase-2a-dashboard-config`)
- Blockers fixed: (1) overview coverage metrics are derived from recorded case evidence per unique operation instead of fabricated/inferred values; (2) StockPile-named artifacts and `/artifacts` project-root + `stockpile_tests` serving are removed unless a StockPile specification is explicitly configured; (3) the already-resolved `AppConfig` is injected CLI `serve` → `create_web_app(app_config=...)` → `RunService(config=...)` → `RequestExecutor(config=...)`, so an overridden invalid environment value is never re-read or re-validated downstream.
- Files modified: `src/apiscope/web/data_loader.py`, `src/apiscope/web/templates.py`, `src/apiscope/web/app.py`, `src/apiscope/core/run_service.py`, `src/apiscope/cli/main.py`, `tests/unit/test_web_overview_operation_metrics.py` (new), `tests/unit/test_web_artifact_gating.py` (new), `tests/integration/test_web_trigger_and_cli_serve.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- Metric semantics: attempted = status in {PASSED, FAILED, ERROR} **and** dispatch evidence (`status_code is not None` or non-empty `correlation_id`); SKIPPED/BLOCKED/CLEANUP_FAILED never attempted; operations identified by (METHOD, documented path template) so multiple scenarios cannot inflate coverage; blocked only when BLOCKED evidence exists with no executed case; SKIPPED stays untested; categories mutually exclusive; percentages capped at 100 and `None` ("Not assessed") when no specification or denominator exists.
- Tests added: 21 (11 metric-semantics cases, 5 artifact-isolation and `/artifacts` scoping cases, 5 end-to-end `serve --check-only` precedence and injected-config cases); no existing test was weakened.
- Verification: `ruff check .` All checks passed; `ruff format --check .` 206 files already formatted; `pytest tests -q` 790 passed, 0 warnings with `NO_PROXY`/`no_proxy` unset; as-is this shell shows 79 failed / 711 passed, all caused by the inherited `NO_PROXY=...,[::1],::1` breaking `httpx` (`InvalidURL: Invalid port: ':1]'`) — 60 direct and 19 CLI exit-code assertions downstream of the same error. No staging, commit, push, reset, clean, or stash performed.

## 2026-12-16 — Phase 2A: Honest Dashboard Data & Configuration Reconciliation (`feat/v1-phase-2a-dashboard-config`, baseline HEAD `7f7c096`)
- Scope: removed every fabricated dashboard fallback (StockPile 60/30/30 operation counts, canned completed stages, "90 unresolved fixtures", 30/30 preview counts, canned trust findings, implicit `stockpile_tests/*` loading) and reconciled runtime configuration to `APISCOPE_DB_PATH`/`APISCOPE_HOST`/`APISCOPE_PORT` with explicit CLI > environment > default precedence; Gemini/OpenAI/Groq provider configuration preserved untouched.
- Files modified: `src/apiscope/web/data_loader.py`, `src/apiscope/web/templates.py` (empty-state safety only), `src/apiscope/core/config.py`, `src/apiscope/cli/main.py` (`serve` defaults only), `.env.example`, `tests/unit/test_web_professional_dashboard.py`, `tests/unit/test_core.py`, `tests/unit/test_ai_generator.py`, `tests/integration/test_web_trigger_and_cli_serve.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- Tests: 13 added (5 dashboard honesty/empty-state, 5 configuration, 2 CLI serve precedence, 1 Gemini preservation); 2 existing assertions that depended on fabricated fallback data were updated and documented; `pytest tests -q` 769 passed (756 baseline + 13 new) with `NO_PROXY` unset, and 70 failed / 699 passed as-is — the 64 pre-existing `NO_PROXY`/`httpx` environment failures plus the 6 new tests that build a web app or invoke `serve`.
- Ruff: `ruff check .` All checks passed; `ruff format --check .` 204 files already formatted.
- Preservation: no changes to auth/CSRF logic, `POST /api/planning/approve`, `/healthz`, `/api/health`, Dockerfile/Compose/CI, execution safety policy, async/SSE, `src/apiscope/data/repository.py`, `src/apiscope/benchmarking/service.py`, `benchmarks/task28/`, `sample_app/`, or StockPile fixtures; no staging, commit, push, reset, clean, or stash performed.

## 2026-12-16 — Phase 1B: Core Python Bug Fixes & Hardening (`feat/v1-phase-1b-core-hardening`, baseline HEAD `145b3cb`)
- Verified defects fixed: swallowed SQLite migration errors in `initialize_schema()` (now propagates, idempotent, race-tolerant) and `ApiKeyAuth` crash in `TestDefinition.to_http_request()`; latency environment guard probed and found correct (not reproduced, no source change).
- Files modified: `src/apiscope/data/repositories.py`, `src/apiscope/definitions/models.py`, `README.md` (4 incorrect CLI flags: `--env-name`→`--environment`, `--db-path`→`--db`, `--use-ai`→`--ai`, `--allow-mutations`→`--allow-mutation`, each confirmed against `.venv` `--help`), `.ai/REPORT.md`, `.ai/HANDOFF.md`.
- Tests added: 5 in `tests/unit/test_repositories.py`, 2 in `tests/unit/test_definitions.py`, 7 parametrized characterization cases in `tests/unit/test_latency_drift.py` (14 total).
- Verification: `ruff check .` All checks passed; `ruff format --check .` 204 files already formatted; `pytest tests -q` 756 passed (742 baseline + 14 new) with `NO_PROXY` unset, and 64 failed / 692 passed as-is — identical to the pre-existing `NO_PROXY`/`httpx` environment failures.
- Deferred as instructed (untouched): `src/apiscope/data/repository.py` + `BaseRepository` re-export, duplicate return in `src/apiscope/benchmarking/service.py`; no staging, commit, or push performed.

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

## 2026-12-21 — Phase 4A A4 Manual Lab and Investigation Foundation
- A3 dependency check found weak two-test coverage, protected auth projection writes failed validation, sensitive legacy values could be replaced, proposal `status`/`source` could be client-edited, and create DTO was permissive. Fixed protected projection restoration, new credential-reference enforcement, immutable approval metadata, strict create DTO, and expanded A3 suite tests (now 4 cases). No A3 route authentication bypass was found; all endpoints register behind the existing global session/CSRF middleware.
- Added `POST /api/lab/execute` through existing `RunService`/`RequestExecutor`, strict DTO, pre-dispatch assertion validation, current server mutation ceiling and environment production fence, existing SSRF/redirect controls, four-request concurrency bound, ephemeral outcomes, and a 10 MB streaming response cap in the executor. Added historical case source resolution with `current`/`changed`/`missing`/`no_provenance`, and bounded mutation-target navigation with target/run relationship checks and advisory survivor categories. A3 save remains an explicit separate `PUT` operation.
- Focused A1–A4 batch: 141 passed. Full `.venv` suite: 1,244 passed, 1 skipped in 183.73s. Skip: existing Windows symlink creation unavailable. Full Ruff passed, format passed (237 files), compileall passed, targeted architecture/SQL scan showed no web SQL or upward core imports, and CRLF-aware diff check passed.
- Contract extended at `.ai/PHASE_4A_API_CONTRACT.md`; `.env.example` CSRF note corrected. Limitations: manual requests are synchronous and not guaranteed cancelable after dispatch; parameter row values are not stored, so source resolution reports that prerequisite; only inline A3 collections are writable; generic app-specific secret detection remains incomplete; source resolution describes the current source and does not reconstruct historical credentials.
- Cumulative A1–A4 review archive and final hash are recorded in HANDOFF after packaging. Branch `feat/v1-manual-lab-frontend`, HEAD `0338c9e929be86afb929a22d7657cc245652d62a`; no stage/commit/push/reset/clean/stash.
- Archive verified at `E:\APIScope\ApiScope-Phase-4A1-A4-Foundation-Review-20261221-131508.zip`. It contains 282 repository files plus baseline diff and metadata. Protected `benchmarks/task28` was inspected (5 files, 146,565 bytes), omitted from packaging, and no tests reference it.

## 2026-12-21 — Phase 4A Batch A3 Workspace Suite API
- Added authenticated router endpoints for suite discovery/detail/create/inline test add-update-remove, environment/specification discovery, and workspace readiness. Inline suite edits use SHA-256 full-file optimistic revisions, normalized process-local path locks, same-directory temporary replacement, and explicit read-only responses for referenced-file collections.
- Suite responses redact values under recognized sensitive field names. Regression writes require `confirm_assertions=true`, nonempty rules accepted by `AssertionEngine.validate_rules()`, and reject duplicate/ambiguous identities. Added `.ai/PHASE_4A_API_CONTRACT.md` with request/response examples and current limits.
- Focused test: `.\.venv\Scripts\python.exe -m pytest tests/unit/test_suite_workspace.py -q` — 2 passed. Scoped Ruff check and formatting passed for `suite_workspace.py`, `app.py`, and its test.
- Changed/new: `src/apiscope/web/suite_workspace.py`, `src/apiscope/web/app.py`, `tests/unit/test_suite_workspace.py`, `.ai/PHASE_4A_API_CONTRACT.md`, `.ai/REPORT.md`, `.ai/HANDOFF.md`. Existing dirty A1/A2 work preserved; branch `feat/v1-manual-lab-frontend`, HEAD `0338c9e929be86afb929a22d7657cc245652d62a`; no staging/history operations.
- Limits: A3 currently edits inline YAML collections only; discovery uses conventional `environments/` and `specs/` directories. Generic application secrets and concurrent external filesystem writers are not covered. A4 can connect Manual Lab regression-save UI to the implemented write contract after review.

## 2026-12-20 — Batch 3A Consolidated Final Corrections (F-01–F-06)
- Confirmed branch `feat/step-3-mutation-testing`, baseline HEAD `9a659ec7d18547b95f03721097663d7e2315269d`, and preserved all 16 expected unstaged Batch 3A paths. Existing implementation in the six authorized findings was audited and regression coverage retained/expanded in the cumulative worktree; no Batch 3B/3C work.
- F-01 bounded path decoding/normalization classifies raw and normalized paths conservatively, including overrides and production fencing; F-02 strips API-key, proxy authorization, authorization, cookies, and auth objects across origins persistently; F-03 JSON equality distinguishes booleans recursively while preserving numeric equality; F-04 request variable discovery includes builder-resolved auth fields with structured skip/error behavior; F-05 schema validation/evaluation uses local-only, bounded, cycle-safe reference handling; F-06 baseline UTF-8 rocket literal matches Git and remains intact.
- Focused regression gate: 217 passed. Full gate: 1,150 passed, 1 skipped in 154.83s. Existing Windows symlink fixture skipped because symlink creation is unavailable. Ruff check, format check (227 files), compileall, and CRLF-aware diff check passed.
- Changed worktree includes the existing 15 implementation/test files plus this report and HANDOFF; no staging, commit, push, reset, clean, or stash. Corrected cumulative review ZIP is recorded in HANDOFF.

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
# 2026-12-17 — Phase 2C-1 SQLite Planning Approvals
- Added SQLite planning approval schema, indexes/readiness inclusion, 5-second connection busy timeout, typed repository with immediate replacement transactions, and UUID4 plan IDs.
- Added canonical SHA-256 plan/scenario/contract fingerprints and SQLite-backed approval service with expiration, revocation, pseudonymous actors, stale checks, fail-closed AI proposal overlays, and safe contract path resolution.
- Added `tests/unit/test_planning_approval.py`. Verification via `.venv`: `ruff check .` passed; `ruff format --check .` passed (217 files); `pytest tests -q` passed (938 passed, 0 warnings). Stage 2C-2 web/dashboard/workflow integration remains outstanding; contract references are interpreted as workspace-root relative paths (absolute in-root paths are accepted).
- Files: connection.py, repositories.py, planning/service.py, new planning/approval_service.py, new test_planning_approval.py, REPORT.md, HANDOFF.md.
# 2026-12-18 — Phase 2D-1 SQLite Job Persistence Foundation
- Added `JobRecord`, job lifecycle/error contracts, `jobs`/`job_events` schema and indexes, queue creation/claiming, cancellation, completion/failure, progress, replay, recovery, and explicit terminal/event retention in `repositories.py`.
- Added focused file-backed tests for schema readiness, lifecycle, cancellation ordering, concurrent claims, queue capacity, and `ON DELETE SET NULL` with FK enforcement.
- Verification: focused job tests 5 passed; full `pytest tests -q` 981 passed in 131.36s; Ruff passed; format check passed (219 files); `git diff --check` passed.
- Files: `src/apiscope/data/repositories.py`, `tests/unit/test_job_repository.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`. Branch `feat/v1-phase-2b-auth-csrf-mutation`, HEAD `c22fdb2304e869adb6ea6def96d39c5135b3b818`; unstaged and uncommitted.
- Deferred: no worker/API/SSE implementation. Broader required edge-case coverage (event pruning/replay boundaries, recovery/pruning age cap, injected rollback failures, and capacity concurrency) is not yet present in tests; data-layer validation does not sanitize caller-provided error strings.
# 2026-12-18 — Phase 2D-1 Consolidated Corrections
- Corrected job event integrity, atomic failure and completion with optional run attachment, canonical `ExecutionMode` safety values, typed job payload allowlists, monotonic progress totals, and fail-closed event retention; added the queue claim index and consistent SQLite error wrapping.
- Expanded focused tests for concurrent queue capacity and cancellation/failure, recovery rollback, pruning, event retention/boundaries, payload validation, progress event restrictions, run FK attachment, and transaction rollback.
- Verification pending final batch in this correction turn.
- Files: `src/apiscope/data/repositories.py`, `tests/unit/test_job_repository.py`, `.ai/REPORT.md`, `.ai/HANDOFF.md`; review archive will be written to the repository parent as specified.
- Branch/HEAD retained: `feat/v1-phase-2b-auth-csrf-mutation` / `c22fdb2304e869adb6ea6def96d39c5135b3b818`; no Git history operations.
- Final correction verification: focused job tests 15 passed; full `pytest tests -q` 991 passed in 151.08s; Ruff check passed; format check passed (219 files); compileall passed; CRLF-aware diff check passed. Architecture/layering checks are not configured in repository CI.
# 2026-12-18 — Phase 2D-2 Background Job Execution
- Added a single daemon JobManager worker per canonical file-backed DB path, SQLite FIFO consumption, wake/polling, operator cancellation signals, guarded lifecycle and bounded lingering shutdown; wired startup recovery/pruning into FastAPI lifespan.
- Added cooperative `JobCanceledError`, RunService case progress/abort and owned-executor cleanup, GuidedWorkflowService stage callbacks/abort, and extracted the safe suite loader into core.
- Worker revalidates paths and current safety permissions, checks current planning fingerprints/approval storage, isolates guided artifacts, forces offline/no-AI preview, persists bounded summaries and run references, and retries only transient terminal writes.
- Verification: focused execution/lifespan batch 113 passed; full `pytest tests -q` 1005 passed in 152.82s; Ruff and format checks passed (225 files); compileall and architecture/layering scan passed; CRLF-aware diff check passed. Known run-save/completion crash window and single-process worker limitation are documented in HANDOFF; HTTP job APIs remain Phase 2D-3.
- Files include new cancellation/suite-loader/jobs modules and manager/lifespan/service tests, plus updates to executor, RunService, GuidedWorkflowService, web app, and this documentation. Original uncommitted Phase 2D-1 files are retained in the cumulative review archive.
# 2026-12-21 — Phase A6 deterministic analysis
- Added read-only evidence context, strict quality-gate policy/evaluation, eight fixed Scope Assistant handlers, evidence-linked recommendations, and safe bounded JSON/Markdown renderers.
- Added authenticated assistant, gate and export endpoints plus `apiscope gate` and `apiscope export-analysis` with structured result codes and workspace-safe no-clobber output.
- Documented A6 route schemas, selectors, policy semantics, limitations and CLI behavior in `.ai/PHASE_4A_API_CONTRACT.md`.
- Focused A6/A5 regression gate: 83 passed. Final full suite: 1,315 passed, 1 skipped in 199.95s; Ruff check, 249-file format check, compileall, and CRLF-aware diff check passed.
- Corrected cumulative review ZIP, per-file hash inventory, ZIP integrity and worktree byte parity are recorded in the completion response; branch/HEAD retained and no stage, commit, push, reset, stash or clean operation was performed.
# 2026-12-22 — Phase 4B B1 Final Completion Scope
- Added deterministic project-owned suite generation and planning, loading the owned OpenAPI spec and project profile through existing generator/planning services with AI disabled.
- Persisted plan approvals and revocations in a project-local SQLite repository; preserved plan/spec fingerprints, session actor provenance and stale-plan rejection.
- Regression coverage includes project and plan isolation, context/spec inputs, generated suites/plans, approval/revocation, changed-fingerprint rejection, unavailable execution route and local auth/planning regressions.
- Directed focused batch: **75 passed**; scoped Ruff/format and CRLF-aware diff passed. Full suite intentionally not run.
- Project run analysis/comparison/coverage/mutation/quality/assistant/export is intentionally deferred to B2 with project-owned execution persistence; no B2 implementation or live execution was added.
# 2026-12-22 — B2.1 Runner Server (partial)
- Added project-owned expiring hashed pairing codes, atomic single-use redemption, hashed runner credentials, listing and revocation; contract version is checked at pair time.
- Left `ApiScope-agent/` untouched. Public target execution remains unavailable.
- Focused cloud regression file: **15 passed**; scoped checks and protocol-wide affected gate remain to be run.
- B2.1 is incomplete: claim/heartbeat/progress/result, same-history.sqlite atomic job/run/report persistence, job lifecycle routes, limits and restart/revocation reconciliation are outstanding.
- Observed baseline HEAD differed from requested accepted B1 HEAD; preserved the current branch and worktree without reset.
# 2026-12-22 — B2.1 Runner Server (partial)
- Added project-owned expiring hashed pairing codes, atomic single-use redemption, hashed runner credentials, listing and revocation; contract version is checked at pair time.
- Left `ApiScope-agent/` untouched. Public target execution remains unavailable.
- Focused cloud regression file: **15 passed**; scoped checks and protocol-wide affected gate remain to be run.
- B2.1 is incomplete: claim/heartbeat/progress/result, same-history.sqlite atomic job/run/report persistence, job lifecycle routes, limits and restart/revocation reconciliation are outstanding.
- Observed baseline HEAD differed from requested accepted B1 HEAD; preserved the current branch and worktree without reset.
# 2026-12-22 — Phase 4B B3 directed completion (C1–C6)
- Fixed discovery cookie carryover at transport dispatch, enforced aggregate deadlines during stream/validation and bounded public DNS resolution; added cookie, slow-stream, exhausted-deadline and DNS tests. Added exact HTTPS trusted frontend origin with session CSRF, production startup validation, secure cookie/session settings, and loopback proxy binding.
- Fresh Windows x64 runner built with PyInstaller 6.15.0; help/version/status/target authorization and synthetic trusted-CA HTTPS pairing plus idle start/claim/stop lifecycle passed. SHA-256 `08bb9a5d163d4a54c5ae8bc9f6d9dfe6f944fe13bb6e78bad5955260f27de97e`.
- Built and smoke-tested production Docker image: cloud config, non-root UID 10001, healthy probe, single Uvicorn process, 127.0.0.1-only port and persistent volume across recreation. Public execution remained disabled.
- Added nftables Docker-forwarding egress guard, backup and isolated restore scripts. Synthetic backup/restore verified multiple users/projects, spec/profile/suite, SQLite integrity, tenant isolation and active runner persistence. Full backend **1404 passed, 2 skipped**; agent **38 passed**; Ruff/format/compileall/diff checks passed.
- Live Azure egress installation/verification and deployment remain pending by instruction; no live changes. Synthetic populated-run backup/restore: `E:\APIScope\b3-backup-evidence\apiscope-20261222-173125` → `E:\APIScope\b3-restore-evidence\restored`; `synthetic-backup-run-1` read back successfully. Final cumulative ZIP: `E:\APIScope\ApiScope-Phase-4B-B3-Final-Corrected-20261222-172500.zip` (integrity, manifest and worktree parity passed; archive SHA-256 is in final response).
