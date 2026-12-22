# Phase 4B B2.0 — Shared HTTPS Runner Contract

**Status:** Finalized Contract (B2.0)  
**Contract Version:** `1.0` (`X-ApiScope-Contract: 1.0`)  
**Scope:** Outbound-only HTTPS runner protocol (`ApiScope-agent/` ↔ Cloud API), immutable local execution snapshots, bounded sanitized evidence ingestion, and project-scoped reconnection of A5–A7 analysis.  
**Disabled in B2:** Public cloud execution (`target_mode="public"` without an authorized local runner remains disabled with `403 public_execution_disabled` until its separate connect-time SSRF acceptance gate passes), live AI/Gemini calls on the runner (`enable_ai=False`, Gemini capacity preserved for cloud contextual generation), and portable B3 agent packaging.

---

## 1. Security Model, Pairing & Runner Credentials

### 1.1 Pairing Codes (Project-Bound, Single-Use, Expiring)
- Generated only by an authenticated project owner via session cookie + `X-CSRF-Token` (+ `Origin` validation).
- Format: opaque random token `agp_<32+ URL-safe chars>` (≥ 192 bits entropy).
- Persistence (`cloud.db` → `cloud_pairing_codes`):
  - `code_hash` (`TEXT PRIMARY KEY`, SHA-256 hex of raw code; raw code returned once and never stored).
  - `project_id` (`TEXT NOT NULL REFERENCES cloud_projects(project_id) ON DELETE CASCADE`).
  - `created_by_user_id` (`TEXT NOT NULL`).
  - `runner_name` (`TEXT NOT NULL`, 1–100 non-control chars).
  - `created_at`, `expires_at` (`created_at + 600s` — 10-minute TTL).
  - `used_at` (`TEXT NULL`).
- Single-use exchange executes an atomic `UPDATE cloud_pairing_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL AND expires_at > ?`; `rowcount != 1` returns `401 {"detail": {"code": "invalid_pairing_code"}}`.

### 1.2 Runner Tokens (Revocable, Hashed) & Revocation Synchronization
- Issued once on `POST /api/runners/pair`:
  - `runner_id`: UUIDv4.
  - `runner_token`: opaque secret `asr_<43 URL-safe chars>` (256 bits entropy).
- Persistence (`cloud.db` → `cloud_runners`):
  - `runner_id` (`TEXT PRIMARY KEY`), `project_id` (`TEXT NOT NULL REFERENCES cloud_projects ON DELETE CASCADE`), `user_id` (`TEXT NOT NULL`), `name` (`TEXT NOT NULL`), `token_hash` (`TEXT NOT NULL UNIQUE`, SHA-256 hex), `contract_version` (`TEXT NOT NULL`), `agent_version` (`TEXT NOT NULL`), `platform` (`TEXT NOT NULL`), `status` (`ACTIVE` | `REVOKED`), `reconciliation_pending` (`INTEGER NOT NULL DEFAULT 0`), `created_at`, `last_seen_at`, `revoked_at` (`TEXT NULL`).
- Authentication on all `/api/runners/*` endpoints except `/pair`:
  - `Authorization: Bearer <runner_token>` (constant-time SHA-256 digest match where `status='ACTIVE' AND revoked_at IS NULL`).
  - `X-ApiScope-Contract: 1.0`. No session cookies or CSRF headers on runner endpoints.
- **Serialized Revocation & Restart Reconciliation:**
  - All runner revocations and job lease transitions (`claim`, `heartbeat`, `progress`, `result`, `cancel`, `revoke`) serialize under a per-project lock (`file_lock(project_root)`).
  - On `POST /api/projects/{project_id}/runners/{runner_id}/revoke`, the server marks the runner `REVOKED` + `reconciliation_pending=1` in `cloud.db`, transitions any non-terminal `CLAIMED`/`RUNNING`/`CANCELING` jobs leased by `runner_id` inside `{project_root}/history.sqlite` (`CANCELING` → `CANCELED`; `CLAIMED`/`RUNNING` → `FAILED` with `error_code="runner_revoked_outcome_unknown"`, `outcome_uncertain=1`), clears matching entries in `cloud_active_leases`, and clears `reconciliation_pending=0`.
  - On startup (and before admitting runner claims for a project), the cloud reconciles any `REVOKED` runner with `reconciliation_pending=1` or remaining active leases in `history.sqlite` using the exact same transition rule.

---

## 2. Exact HTTP API Inventory

All `/api/*` responses set `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. All request models use `ConfigDict(extra="forbid", strict=True)`. Validation errors return sanitized `422 {"detail": {"code": "invalid_request"}}`.

### 2.1 Runner Management Endpoints (User Auth + Ownership + CSRF on Writes)

| Method & Path | Auth / CSRF | Request Body | Responses |
|---|---|---|---|
| `POST /api/projects/{project_id}/runners/pairing-codes` | Session + Owner + CSRF | `{"name": str(1..100)}` | `201 {"pairing_code": "agp_...", "name": str, "expires_at": iso}` · `401/403/404/409/422/429` |
| `GET /api/projects/{project_id}/runners` | Session + Owner | — | `200 {"items": [{"runner_id", "name", "status", "contract_version", "agent_version", "platform", "created_at", "last_seen_at", "revoked_at"}]}` · `401/404` |
| `POST /api/projects/{project_id}/runners/{runner_id}/revoke` | Session + Owner + CSRF | `{}` | `200 {"runner_id": str, "status": "REVOKED", "revoked_at": iso}` · `401/403/404` |

### 2.2 Project Execution & Analysis Endpoints (User Auth + Ownership + CSRF on Writes)

Requests fail with `403 {"detail": {"code": "public_execution_disabled"}}` unless project `target_mode == "local"`. `PERMIT_ALL` is rejected (`422`). Safety policy uses `ExecutionSafetyPolicy.authorize_execution_policy(...)`.

| Method & Path | Auth / CSRF | Purpose / Key Fields | Responses |
|---|---|---|---|
| `POST /api/projects/{project_id}/jobs/suite` | Session + Owner + CSRF | Enqueue suite or compiled contextual plan: `{"suite_path": str\|None, "plan_id": str\|None, "expected_plan_hash": str\|None, "environment_name": str\|None, "module": str\|None, "tags": list[str]\|None, "allow_mutation": bool=false, "confirm_isolated_env": bool=false, "timeout_seconds": int(5..900)=300}` (if `plan_id` is set, `suite_path` is null and `expected_plan_hash` is required) | `202 {"job_id", "status": "QUEUED", "job_type": "suite_run"\|"contextual_suite"}` · `403/404/409/422/429` |
| `POST /api/projects/{project_id}/jobs/manual-lab` | Session + Owner + CSRF | Enqueue Manual Lab request (`ManualExecuteRequest` fields excluding `file_path`/`source`/`status`; `timeout * (max_retries + 1) <= 60`, optional `environment_name`) | `202 {"job_id", "status": "QUEUED", "job_type": "manual_lab"}` · `403/404/409/422/429` |
| `POST /api/projects/{project_id}/jobs/mutation` | Session + Owner + CSRF | Enqueue offline mutation campaign (`suite_path`, optional `environment_name`/`module`/`tags`, `max_candidates` 1..200, `timeout_seconds` 10..900, `allow_mutation`, `confirm_isolated_env`) | `202 {"job_id", "status": "QUEUED", "job_type": "mutation_campaign"}` · `403/404/409/422/429` |
| `GET /api/projects/{project_id}/jobs` | Session + Owner | List project jobs from `{project_root}/history.sqlite` (`limit` 1..50), sanitized status/progress/`result_origin`/`outcome_uncertain`/`run_id`/`mutation_report_id` | `200 {"items": [...], "truncated": bool}` |
| `GET /api/projects/{project_id}/jobs/{job_id}` | Session + Owner | Get project job status, progress, `outcome_uncertain`, `result_origin`, `run_id`, `mutation_report_id` | `200 {...}` · `404` |
| `POST /api/projects/{project_id}/jobs/{job_id}/cancel` | Session + Owner + CSRF | `QUEUED` → immediate `CANCELED`; `CLAIMED`/`RUNNING` → `CANCELING` + `cancel_requested=1` | `200 {"job_id", "status": ...}` · `404/409` |
| Project-scoped A5–A7 routes | Session + Owner (+ CSRF on `POST`) | Reconnects `analysis_api.py` routes under `/api/projects/{project_id}/...` (`runs`, `runs/compare`, `coverage`, `assistant/questions`, `assistant/answer`, `assistant/deep-analyze`, `quality-gate`, `analysis/export`, `mutation-reports/{report_id}`, `mutation-reports/{report_id}/targets/{target_id}`) strictly over `{project_root}/history.sqlite` (`read_only=True`) and `project_root` | Same status codes (`200/404/413/422/503`) |

### 2.3 Runner Protocol Endpoints (Outbound-Only HTTPS from `ApiScope-agent/`)

| Method & Path | Auth | Body Limit | Request Schema | Response Schema & Status Codes |
|---|---|---|---|---|
| `POST /api/runners/pair` | Pairing code | `32 KiB` | `{"pairing_code": str, "contract_version": "1.0", "agent_version": str(1..64), "platform": str(1..64)}` | `201 {"runner_id": uuid, "project_id": uuid, "runner_token": "asr_...", "contract_version": "1.0", "target_mode": "local", "target_origin": str\|None, "poll_policy": {"base_interval_s": 2, "max_interval_s": 15, "jitter_ratio": 0.2}, "heartbeat_interval_s": 15, "lease_ttl_s": 60}` · `401 invalid_pairing_code` · `409 pairing_limit_reached` · `422` · `426 contract_version_unsupported` |
| `POST /api/runners/claim` | Bearer + `X-ApiScope-Contract: 1.0` | `32 KiB` | `{"agent_version": str(1..64)}` | `200 {"job": JobClaimSnapshot \| None, "retry_after_s": 2}` · `401 runner_unauthorized` · `409 runner_busy` (if runner already holds active lease) · `426 contract_version_unsupported` |
| `POST /api/runners/jobs/{job_id}/heartbeat` | Bearer + Contract | `32 KiB` | `{"attempt_id": uuid}` | `200 {"job_id": uuid, "attempt_id": uuid, "status": "RUNNING"\|"CANCELING", "cancel_requested": bool, "lease_expires_at": iso}` · `401/404/409 attempt_conflict` |
| `POST /api/runners/jobs/{job_id}/progress` | Bearer + Contract | `32 KiB` | `{"attempt_id": uuid, "seq": int(>=1), "current": int(>=0), "total": int(>=0)\|None, "stage": str(1..64), "message": str(0..240)}` | `200 {"accepted": true, "cancel_requested": bool}` · `401/404/409 attempt_conflict` · `422` |
| `POST /api/runners/jobs/{job_id}/result` | Bearer + Contract | `2 MiB` | `JobResultSubmission` (§7) | `200 {"accepted": true, "duplicate": bool, "final_status": "COMPLETED"\|"FAILED"\|"CANCELED", "result_origin": "runner_reported", "run_id": str\|None, "mutation_report_id": str\|None}` · `401/404/409 attempt_conflict` · `413/422` |

---

## 3. Immutable Snapshots, Server-Side Plan Compilation & Single-DB Transactions

1. **Enqueue & Server-Side Contextual Compilation (`{project_root}/history.sqlite`):**
   - Cloud validates inputs under `file_lock(project_root)` and freezes an immutable job snapshot inside `{project_root}/history.sqlite`:
     - `suite_run`: verified `suite_path`, suite YAML + referenced test/data files, `module`, `tags`, `source_fingerprints`, `selection_fingerprint`.
     - `contextual_suite`: validates `plan_id` against creation `spec_sha256` & `profile_sha256` (`409 stale_plan` if changed), applies `PlanningApprovalService` approvals with `expected_plan_hash`, compiles **server-side** via `TestPlanCompiler.compile_plan(..., include_proposed=False)`, and embeds the frozen compiled collection + approvals, independent oracles, fixture requirements, and provenance in `inputs_snapshot`. Runner executes only this frozen collection and **never** re-plans.
     - `manual_lab`: validated single-test `definition` snapshot (`ManualExecuteRequest`).
     - `mutation_campaign`: verified suite snapshot + `max_candidates` + `timeout_seconds`.
     - All jobs embed `execution_target_origin` (exact normalized project `target_origin` at enqueue time), `environment_snapshot` (`secretref:*` placeholders only + non-secret `environment_fingerprint`), `safety_policy` (`READ_ONLY` | `PERMIT_MUTATIONS`), and `snapshot_sha256`.
2. **Atomic Leasing & One-Database Persistence (`history.sqlite` + `cloud_active_leases` Coordination):**
   - **Single-Transaction Rule:** Every job status transition, lease claim, heartbeat, progress update, cancellation, idempotency receipt (`attempt_id`, `idempotency_key`), `RunResult` (`runs`/`case_results`/`assertion_results`), and `MutationReport` (`mutation_reports`) executes inside **one `BEGIN IMMEDIATE` SQLite transaction on `{project_root}/history.sqlite`**. Never claim atomicity across `cloud.db` and `history.sqlite`.
   - `cloud.db` holds a lightweight `cloud_active_leases(job_id PRIMARY KEY, project_id, user_id, runner_id, lease_expires_at)` index solely to enforce cross-project global (`4`) and per-user (`2`) active lease caps before committing the claim in `history.sqlite` (cleaned up on completion/fail/cancel/reap/startup reconciliation).
   - Lease rules on `/claim`: runner must hold `0` active leases (`one lease per runner`), global active leases `< 4`, user active leases `< 2`, project active leases `< 2`. Claim sets `status='CLAIMED'`, `runner_id`, `attempt_id=UUIDv4`, `lease_expires_at = now + 60s`.
3. **Heartbeat, Monotonic Progress & Cancellation:**
   - Heartbeat (`15s` interval) extends `lease_expires_at = now + 60s` while `status IN ('CLAIMED','RUNNING','CANCELING')`.
   - Progress enforces `seq > last_progress_seq` (duplicate/older `seq` is acknowledged idempotently without regression), `current >= last_current`, `total is None or current <= total`, message truncated safely `<= 240` UTF-8 bytes.
   - Cooperative cancellation sets `cancel_requested=1` (`RUNNING` → `CANCELING`); runner learns on next `/heartbeat` or `/progress`, aborts remaining steps/mutants via `should_abort()`, and submits `/result` (`terminal_status="CANCELED"`).
4. **Idempotent Result Submission:**
   - Server verifies active lease (`runner_id`, `attempt_id`, `snapshot_sha256`) inside `BEGIN IMMEDIATE` on `history.sqlite`:
     - Unseen terminal result: persists `run` (+ `mutation` if applicable) + `idempotency_key` + `terminal_status` + `result_origin='runner_reported'` in that single `history.sqlite` transaction, then removes the slot from `cloud_active_leases`.
     - Exact duplicate retry `(attempt_id, idempotency_key)`: returns `200 {"accepted": true, "duplicate": true, ...}` with zero duplicate writes.
     - Mismatched `attempt_id`, expired/reaped lease, or conflicting payload: `409 attempt_conflict`.

---

## 4. Disconnect Handling (At-Most-Once Claim)

- A job that leaves `QUEUED` **never** transitions back to `QUEUED` after runner disconnect, crash, lease timeout, restart, or revocation.
- Lease reaper (invoked on claim/list/status reads and server startup):
  - Expired `CANCELING` lease → `CANCELED` (`error_code="runner_disconnected_during_cancel"`).
  - Expired `CLAIMED`/`RUNNING` lease → `FAILED` (`error_code="runner_lease_expired_outcome_unknown"`, `outcome_uncertain=1`).
- Any late `/result` after reaping/revocation fails with `409 attempt_conflict`. Runner retries transient `/result` network failures (`1s, 2s, 4s`) within the active lease using the same `(attempt_id, idempotency_key)`.

---

## 5. Exclusive Local Authorization, Credentials & Redirect Safety

- **Explicit Local Origin Authorization:** Pairing with a cloud project **never** grants permission to hit arbitrary localhost, loopback, or private-network endpoints. `ApiScope-agent/` MUST require explicit local operator authorization of the exact normalized target origin `(scheme, host, port)` (e.g. CLI `--allow-target` or local runner config outside cloud storage).
- **Cloud Target Drift:** Each job includes `execution_target_origin`. If `execution_target_origin` is missing or does not exactly match the runner's locally authorized normalized origin(s) (including after the user edits the project's `target_origin` in the cloud without renewing local authorization), the runner **fails closed before any dispatch** (`policy_blocked=True`, `dispatch_attempted=False`, `error_code="local_target_not_authorized"`).
- **Redirect Revalidation:** Runner configures `TargetAccessPolicy(allow_private_networks=False, allowed_targets=authorized_local_origins, resolve_dns=True)` on `RequestExecutor`, revalidating every `3xx` redirect hop against the authorized target origin and stripping auth/credential headers across cross-origin attempts.
- **Exclusive Local Credential Resolution:** `secretref:<key>` values are resolved strictly in memory inside `ApiScope-agent/` (never persisted or sent to cloud); execution uses `ExecutionSafetyPolicy.authorize_execution_policy(...)`.

---

## 6. Runner Location & Engine Reuse

- Agent lives at `E:\APIScope\API_Scope\ApiScope-agent\` as a separate package consuming the workspace's installed core `apiscope` package (editable install for B2 development; portable packaging deferred to B3).
- `ApiScope-agent/` must **not** duplicate core engine files, refactor root dependencies, start a local web server, or invoke AI/Gemini modules.
- Execution reuses existing engine entrypoints in memory directly from the immutable snapshot:
  - `parse_collection(...)` → `RunService(...).run_collection(...)` for `suite_run`, `contextual_suite` (pre-compiled), and `manual_lab`.
  - Baseline `RunService` capture + `run_mutation_campaign(...)` (`trust/mutation_proxy.py`) offline for `mutation_campaign`.

---

## 7. Bounded Sanitized Evidence & Wire Schemas

Runner results are strictly **runner-reported** (`result_origin="runner_reported"`). Runners **MUST NOT** upload raw `ReplayCapture` exchanges, raw response bodies, plaintext credential values, or sensitive request/response headers. Every diagnostic string passes `Environment.redact_secrets()` + `redact_sensitive_text()` + `mask_public_headers()` on the runner and is re-validated/bounded server-side on ingestion:

```json
{
  "attempt_id": "uuid",
  "idempotency_key": "job_id:attempt_id",
  "snapshot_sha256": "64-hex",
  "terminal_status": "COMPLETED | FAILED | CANCELED",
  "error_code": "str(<=64) | null",
  "error_message": "sanitized str(<=2048 bytes) | null",
  "evidence_omitted": "bool",
  "omitted_evidence_reasons": ["raw_response_body_omitted | raw_capture_omitted | sensitive_headers_masked | ..."],
  "run": {
    "run_id": "uuid",
    "environment_name": "str | null",
    "started_at": "iso-8601-utc",
    "finished_at": "iso-8601-utc",
    "duration_ms": "finite float >= 0",
    "total_tests": "int >= 0",
    "passed_tests": "int >= 0",
    "failed_tests": "int >= 0",
    "error_tests": "int >= 0",
    "skipped_tests": "int >= 0",
    "blocked_tests": "int >= 0",
    "timed_out": "bool",
    "has_warnings": "bool",
    "source_fingerprints": {"rel_ref": "64-hex"},
    "environment_fingerprint": "64-hex | null",
    "selection_fingerprint": "64-hex | null",
    "cases": [
      {
        "test_name": "str", "module": "str", "tags": ["str"],
        "status": "PASSED|FAILED|ERROR|SKIPPED|BLOCKED|CLEANUP_FAILED",
        "verified": "bool", "method": "str",
        "url": "sanitized origin+path only (no query/userinfo)",
        "status_code": "int | null", "elapsed_ms": "finite float | null",
        "request_headers": {"masked": "str"}, "response_headers": {"masked": "str"},
        "assertion_results": [{"type": "str", "passed": "bool", "expected": "sanitized bounded", "actual": "sanitized bounded", "message": "sanitized str(<=512)", "evaluation_error": "bool"}],
        "extracted_variables": {"non_secret_key": "sanitized str|num|bool|null"},
        "extraction_errors": ["sanitized str(<=240)"],
        "error_message": "sanitized str(<=2048) | null",
        "skip_reason": "sanitized str(<=512) | null",
        "row_index": "int | null",
        "correlation_id": "str",
        "dispatch_attempted": "bool | null", "assertion_passed": "bool | null",
        "assertion_evaluation_error": "bool | null", "policy_blocked": "bool",
        "source_ref": "str | null", "source_fingerprint": "64-hex | null", "parameter_fingerprint": "64-hex | null"
      }
    ]
  },
  "mutation": {
    "report_id": "uuid",
    "report": "MutationReport v1.0 dict passing _validate_mutation_report_shape()",
    "result_summary": "exact summary matching report counts & score",
    "target_navigation": "list validated by validate_target_navigation() | null"
  }
}
```

- **Server Ingestion Checks:** Reject non-finite JSON (`NaN`/`Infinity`), enforce `response_body = ""` (never accept raw `response_body` on the wire), enforce `len(cases) <= 2000`, verify status count consistency across `run` vs `cases`, validate `mutation` via `_validate_mutation_report_shape()` & `validate_target_navigation()`, enforce `omitted_evidence_reasons` bounded strings, and mark any omitted evidence explicitly (`evidence_omitted=True` whenever headers/bodies/captures/secrets were stripped or bounded).

---

## 8. Persistence Split & A5–A7 Reconnection

- **`cloud.db`:** Accounts, sessions, project registry, pairing codes, revocable runner records, and `cloud_active_leases` (global/per-user active slot tracking).
- **`{data_root}/projects/{project_id}/approvals.sqlite`:** B1 plan approvals (`PlanningApprovalRepository`).
- **`{data_root}/projects/{project_id}/history.sqlite`:** Project job queue (`jobs` extended with B2 runner/lease/snapshot/idempotency columns), `job_events`, `runs`, `case_results`, `assertion_results`, and `mutation_reports` — using the existing `DatabaseManager`, `RunRepository`, and `JobRepository` schemas so A5–A7 (`RunComparisonService`, `CoverageAnalysisService`, `evaluate_quality_gate`, `answer`, `analysis_document`, `deep_analyze` with frozen server `AdvisorConfig`) reconnect natively inside each owned project UUID directory (`read_only=True`).

---

## 9. Limits, Concurrency & Polling Bounds (1 GB Azure VM)

| Scope | Limit | Behavior / Rationale |
|---|---|---|
| Global active leases | **4** max across entire server | Protects single 1 GB VM SQLite/memory budget |
| Per-runner active leases | **1** max per runner (`409 runner_busy`) | Deterministic single-job isolation per runner |
| Per-user limits | **2** active leases · **20** queued jobs · **10** projects · **10** active runners | Prevents single-tenant starvation across projects |
| Per-project limits | **2** active leases · **20** queued jobs · **5** active runners · **5** active pairing codes | Bounded project footprint; excess queue returns `429` |
| Idle polling + jitter | Base `2s`, `±20%` jitter, backoff `2s → 4s → 8s → 15s` when idle | Minimizes idle polling traffic; resets to `2s` on claim or `retry_after_s` |
| Heartbeat / Lease TTL | Heartbeat `15s` · Lease TTL `60s` | Tolerates transient network hiccups without stalling failure detection |
| Wire & result bounds | `/pair`/`/claim`/`/heartbeat`/`/progress` ≤ `32 KiB`; `/result` ≤ `2 MiB`; `<= 2,000` cases; `<= 500` events/job; report/nav ≤ `256 KiB` | Deterministic bounded memory on 1 GB VM |
| Job runtime ceiling | Suite/contextual/mutation `5–900s`; Manual Lab `<= 60s` | Prevents runaway jobs |

---

## 10. Parallel File Ownership

| Workstream | Permitted Files / Directories | Prohibited Changes |
|---|---|---|
| **Backend Agent (Cloud B2)** | `src/apiscope/data/repositories.py`, `src/apiscope/web/cloud.py` (and `src/apiscope/web/cloud_*.py` helpers if split), minimal project-scoped adapter in `src/apiscope/web/analysis_api.py` / `src/apiscope/analysis/analysis_context.py`, `.ai/PHASE_4B_API_CONTRACT.md`, `.ai/HANDOFF.md`, `.ai/REPORT.md`, `tests/integration/test_cloud_*.py`, `tests/unit/test_cloud_*.py` | Must NOT edit `ApiScope-agent/`, core execution/safety (`core/executor.py`, `core/run_service.py`, `core/safety.py`), `trust/`, AI modules, or this contract |
| **Runner Agent (`ApiScope-agent/`)** | `E:\APIScope\API_Scope\ApiScope-agent\**` (`pyproject.toml`, `src/apiscope_agent/**`, `tests/**`) | Must NOT edit `src/apiscope/**`, `.ai/**`, or root `tests/**`; consumes installed core `apiscope` modules directly |
