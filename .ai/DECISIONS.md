# DECISIONS.md — Locked Architectural Decisions

1. **4-Tier Layering:** Dependencies strictly flow downward: Presentation (`cli/`, `web/`) -> Services -> Core (`core/`, `definitions/`) -> Data (`data/`), with all SQL isolated in `src/apiscope/data/repositories.py`.
2. **SQLite WAL for v1:** Use SQLite in WAL mode with foreign keys enabled via `DatabaseManager` as the v1 persistence engine (including async job state in Step 2).
3. **Deterministic Oracles Over LLM Judges:** AI/LLMs are restricted to planning and proposal generation (`status: proposed`); deterministic Python (`AssertionEngine`, safety policies, trust engine) exclusively governs execution and pass/fail verdicts.
4. **Single-Container FastAPI + React Deploy:** Package the FastAPI backend and compiled React frontend into a single non-root container image for v1.0 deployment.
5. **Frontend Built Last Against Frozen JSON APIs:** Build the React control plane (`frontend/`, Step 7) only after the backend JSON/SSE APIs and workbench endpoints (Steps 2–6) are finalized and frozen.
