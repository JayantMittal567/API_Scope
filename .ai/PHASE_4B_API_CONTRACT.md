# Phase 4B B1 Cloud API Contract

Cloud mode is selected with `APISCOPE_MODE=cloud` (honored by both `create_web_app()` directly and resolved `AppConfig`), requires a non-loopback host, an explicit `APISCOPE_CSRF_SECRET`, and an absolute persistent `APISCOPE_DATA_ROOT`, and fails closed otherwise. It exposes only `/healthz`, account endpoints, and project metadata endpoints. Legacy dashboard, workspace, planning, analysis, jobs, and all execution routes are absent and uninitialized in cloud mode.

## Accounts

- `POST /api/auth/register` — 201; display name 1–100 non-empty non-control chars, email normalized with strip/casefold and unique, password 12–256 chars with uppercase, lowercase and digit. 409 is a generic account conflict; 422 returns sanitized codes (`invalid_request`, `invalid_password`, `invalid_email`, `invalid_display_name`) without echoing inputs. Email ownership is not verified.
- `POST /api/auth/login` — 200; generic 401 for incorrect account/password; 429 after bounded process-local attempts. Sets `apiscope_session` as Secure, HttpOnly, SameSite=Strict, path `/`, eight-hour expiry.
- `GET /api/auth/me` — 200 authenticated user projection and session-bound `csrf_token`; 401 when unauthenticated. Use the token in `X-CSRF-Token` for state-changing requests.
- `POST /api/auth/logout` — 200 revokes the server-side session and clears the cookie; requires matching same-scheme/host `Origin` when supplied and session CSRF token. Missing/invalid CSRF returns 403 without revoking the session.

All `/api/*` cloud responses set `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`; Pydantic validation errors return sanitized `422 {"detail": {"code": "invalid_request"}}`. Request bodies are capped (6 MiB on `/specification`, 2 MiB otherwise; `413 payload_too_large`).

## Projects

- `POST /api/projects` — 201; authenticated, CSRF protected; server creates UUID identity and UUID directory under data root. Configuration accepts `target_mode` (`public` or `local`) and an optional validated `http(s)` target origin, stored without dispatch.
- `GET /api/projects` — 200 lists only projects owned by the session user.
- `GET /api/projects/{project_id}` — 200 or indistinguishable 404 for missing/other-user project.
- `PUT /api/projects/{project_id}` — 200 updates project metadata/configuration; same 404 ownership behavior.
- `GET|PUT /api/projects/{project_id}/specification` — bounded OpenAPI content (YAML node/depth and `$ref` expansion limits) validated through the existing importer and atomically stored under the owned UUID directory; GET reports an explicit empty state.
- `GET|PUT /api/projects/{project_id}/profile` — bounded YAML atomically saved and parsed through the existing `parse_project_profile` validator; GET reports an explicit empty state.
- `GET|POST /api/projects/{project_id}/suites`, `GET /api/projects/{project_id}/suites/detail`, and `PUT /api/projects/{project_id}/suites/tests` — delegate to the existing revision-aware suite workspace router rooted at that owned project UUID directory using a stable project-bound HMAC revision secret and protecting cloud-reserved `plans/`, `profile.yaml`, `specs/`, and `environments/` paths.
- `GET|PUT /api/projects/{project_id}/environments` and `/environments/{name}` — metadata only, atomically persisted; values must be non-empty `secretref:...` references. Plaintext values are rejected.
- `POST /api/projects/{project_id}/suites/generate` — authenticated, CSRF protected; deterministically generates tests from the project's validated OpenAPI spec (`suite_path` defaults to `suites/generated.yaml`). Rejects overwriting existing suites with `409 suite_exists` (returning `current_suite_hash`) unless `overwrite: true` and matching `expected_suite_hash` are supplied.
- `POST /api/projects/{project_id}/plans` and `GET /api/projects/{project_id}/plans/{plan_id}` — authenticated (`POST` CSRF protected) deterministic planning through `TestPlanningService` with AI disabled. Stored `ProjectProfile` roles, state transitions, and business invariants are mapped via `profile_to_intelligence_report` into deterministic scenarios, surfacing unmatched endpoints, IDOR checks, denylists, and free-text notes as explicit `limitations`. Plans persist creation `spec_sha256`, `profile_sha256`, and `plan_hash`; `GET` returns `stale: true, plan_hash: null` when either input changes without silently rebinding.
- `POST /api/projects/{project_id}/plans/approve` and `/plans/revoke` — authenticated, CSRF protected, using `PlanningApprovalService` in project-local `approvals.sqlite` under per-project workspace locks. Requests verify unchanged creation spec/profile fingerprints and current `expected_plan_hash`; stale plans/inputs return `409 stale_plan`, and unknown project/plan references return `404`.

Cloud execution, remote runner calls, AI generation, jobs, reports, artifacts and project-scoped run analysis are unavailable in B1. The latter is intentionally deferred to B2 alongside project-owned execution persistence; no local history is exposed and empty project histories are not fabricated. No target HTTP dispatch or AI provider call is made by these project APIs.

## B1 boundaries

Rate limits are process-local and reset on restart. Project workspace content is stored below server-controlled UUID directories; local records are never adopted. CSRF secret must be configured through `APISCOPE_CSRF_SECRET`; no cloud secret vault is provided. Deployment still requires TLS termination and persistent mounted storage.
