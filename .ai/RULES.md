# RULES.md — Shared Engineering Rules for ApiScope

## 0. Agent Workflow Protocol
- Read `.ai/CONTEXT.md`, `.ai/SPEC.md`, `.ai/DECISIONS.md`, `.ai/HANDOFF.md` first.
- Never edit `.ai/RULES.md` or `.ai/DECISIONS.md`.
- On completion, prepend a 5-line entry to `.ai/REPORT.md` and update `.ai/HANDOFF.md`.

## 1. Core Mission & Fundamental Invariant
- **Mission**: ApiScope is an offline-first API verification, diagnostics, and governance platform (`Python >= 3.11`).
- **Fundamental Invariant**: AI/LLMs assist **planning and understanding only** (`ai_planner.py`, `ai_enricher.py`, `ai_generator.py`). **Deterministic Python** exclusively controls HTTP execution, security policy enforcement, assertion evaluation (`AssertionEngine`), and evidence-backed health/trust verdicts.

## 2. Strict Layered Architecture
Dependencies must flow strictly downward with zero backward imports:
1. **Presentation**: `src/apiscope/cli/`, `src/apiscope/web/`
2. **Services**: `orchestration`, `intelligence`, `contract`, `planning`, `compiler`, `fixtures`, `execution`, `investigation`, `analysis`, `trust`, `reports`, `generators`, `benchmarking`, `security_probes`
3. **Core**: `src/apiscope/core/`, `src/apiscope/definitions/`
4. **Data**: `src/apiscope/data/`

## 3. Persistence Rule
- **All SQL queries belong strictly in `src/apiscope/data/repositories.py`** (SQLite WAL mode with foreign keys enabled via `DatabaseManager`).
- Never embed raw SQL (`CREATE`, `SELECT`, `INSERT`, `UPDATE`, `DELETE`) in web routes (`web/`), CLI handlers (`cli/`), or application services.

## 4. Security Rule (Enforced at Core/Service Layer — Never UI-Only)
- **Execution Safety (`ExecutionSafetyPolicy`)**: Default to `READ_ONLY`. Block mutating operations unless explicitly permitted, and **unconditionally block mutations** against `prod`, `production`, `live`.
- **SSRF Protection (`TargetAccessPolicy`)**: Block loopback, private, and link-local IP ranges unless explicitly allowlisted. Re-validate every HTTP `3xx` redirect hop and strip cross-origin auth headers.
- **Path Traversal Prevention**: Validate all file reads, writes, and artifact downloads with `validate_safe_path()` (and `validate_artifact_filename()` for web downloads).
- **Secret Redaction**: Sanitize outputs via `redact_sensitive_text()`, `SensitiveDataFormatter`, and masked auth `__repr__` across logs, SQLite history, reports, CLI output, and web responses.
- **Web Security**: Enforce HMAC-signed CSRF validation on state-changing routes and keep Jinja2 `autoescape=True`.

## 5. Code Quality & Protected Paths
- Keep implementations concise and modular. No speculative abstractions, unused wrapper classes, duplicate logic, or hardcoded production secrets. Preserve existing unrelated comments/docstrings.
- **Protected Paths (DO NOT MODIFY unless explicitly instructed)**: `benchmarks/task28/`, referenced StockPile artifacts, `sample_app/` fixtures, and Git history/stashes (`git push`, rebase, reset, stash apply/drop forbidden).

## 6. Mandatory Verification Gate
Before completing any task, run via `.venv` and pass with 0 lint errors, clean formatting, 0 test failures, and 0 warnings:
- `.\.venv\Scripts\python.exe -m ruff check .`
- `.\.venv\Scripts\python.exe -m ruff format --check .`
- `.\.venv\Scripts\python.exe -m pytest tests -q`
