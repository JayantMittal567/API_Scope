# ApiScope Context

- **Project**: ApiScope (`apiscope`, `pyproject.toml` v0.1.0, `Python >= 3.11`, ~90 modules, ~711–722 tests) — offline-first API verification, diagnostics & governance platform.
- **Core Pipeline**: 11-stage `GuidedWorkflowService` (`intelligence`, `contract`, `planning`, `compiler`, `fixtures`, `execution`, `investigation`, `analysis` S1–S8/latency/inventory/health, `trust`, `reports`).
- **Layering**: Strict 4-tier downward-only imports: Presentation (`cli/`, `web/`) -> Services (`orchestration`, `intelligence`, `contract`, `planning`, `compiler`, `fixtures`, `execution`, `investigation`, `analysis`, `trust`, `reports`, `generators`, `benchmarking`, `security_probes`) -> Core (`core/`, `definitions/`) -> Data (`data/`).
- **Persistence**: All SQL lives strictly in `src/apiscope/data/repositories.py` (SQLite WAL mode, foreign keys enabled via `DatabaseManager`).
- **Determinism Invariant**: AI only proposes (`status: proposed`); deterministic `AssertionEngine` decides pass/fail (`empty assertions => verified=False`).
- **Core/Service Security**: `ExecutionSafetyPolicy` (`READ_ONLY` default, `prod`/`production`/`live` mutation fencing), `TargetAccessPolicy` (SSRF + per-hop 3xx redirect checks + cross-origin auth stripping), `validate_safe_path`, `redact_sensitive_text`, `SensitiveDataFormatter`.
