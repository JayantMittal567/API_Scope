# SPEC.md — ApiScope 1.0 Flagship Roadmap

- [ ] **Step 1:** Fix `Dockerfile` (`--db`, `0.0.0.0:${PORT:-8000}`, stdlib `HEALTHCHECK`), add `docker-smoke` CI job, fix `definitions/models.py` (`ApiKeyAuth.location`), `analysis/latency_drift.py` precedence, `README.md` flag drift, dead `data/repository.py` & duplicate return in `benchmarking/service.py`.
- [ ] **Step 2:** Remove fake StockPile fallbacks in `web/data_loader.py`, reconcile `.env.example`/`core/config.py`, wire `APISCOPE_CSRF_SECRET` + auth + CSRF + `confirm_isolated_env`, fix no-op `/api/planning/approve`, add SQLite async job runner + SSE/polling.
- [ ] **Step 3:** Black-Box API Mutation Proxy (`Oracle Kill Score`) in `src/apiscope/trust/mutation_proxy.py`.
- [ ] **Step 4:** Opt-in OWASP API Security Pack (`src/apiscope/security_probes/`).
- [ ] **Step 5:** Concurrency, Retry & Idempotency Prober (`src/apiscope/execution/`).
- [ ] **Step 6:** Manual Bug-Hunting Workbench (`POST /api/workbench/execute`, `POST /api/workbench/promote`) & JSON read APIs (`src/apiscope/web/`).
- [ ] **Step 7:** React + TS + Vite + Tailwind + shadcn/ui Control Plane (`frontend/`).
- [ ] **Step 8:** 3-stage Docker build (Node + Python), bump `1.0.0`, full `pytest` + benchmark check, deploy live.
