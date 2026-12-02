# Efficiency

CodeKiln minimizes LLM spend, Docker rebuilds, host CPU/RAM contention, and frontend payload overhead across both local laptops and `$0` hosted deployments.

## Measured Optimizations

| Area | Optimization | Impact / Implementation |
|---|---|---|
| **Deterministic-first pipeline** | AST import graph, slot selection, Jaccard diversity, edit diff building, RTM audit, and blind-reader lint all run locally with **zero LLM calls** before synthesis or execution | `src/codekiln/planner/`, `src/codekiln/synthesis/edits.py`, `src/codekiln/validation/blind_reader.py` |
| **Shared verifier image cache** | `verifier_image_tag()` content-addresses `environment/` (`codekiln/verifier:env-<hash>`) instead of tagging per task name, so all 5 `click` packages share **one 356 MB image** across `codekiln solve` trials instead of 5 redundant builds | `src/codekiln/validation/verifier_sandbox.py` |
| **Low-lag concurrency & timeouts** | Default `sandbox_concurrency = 1` (`CODEKILN_SANDBOX_CONCURRENCY`) prevents 4–8 parallel `pytest` containers from thrashing 15–16 GB hosts; `harbor_timeout_s = 900` prevents hung trials; `worker.py` enforces the cap on queued jobs | `src/codekiln/config.py`, `src/codekiln/validation/harbor_runner.py`, `src/codekiln/worker.py` |
| **Zero temp tree accumulation** | `mutation_probe.py`, `red_team.py`, and `variation_matrix.py` clean up copied task directories in `finally:` immediately after reading trial rewards | `src/codekiln/validation/mutation_probe.py`, `src/codekiln/validation/red_team.py`, `src/codekiln/evaluation/variation_matrix.py` |
| **Budget & context capping** | Append-only `billing_ledger.csv` enforces hard `--max-budget-usd` pre-call circuit breaking; Repo Scout packs and repair evidence are bounded (2,500 chars, latest reply only) to fit free-tier per-minute token caps; `$0` Groq/Gemini free tiers metered end-to-end | `src/codekiln/billing/ledger.py`, `src/codekiln/repair.py`, `src/codekiln/synthesis/scout.py` |
| **SQLite WAL & indexing** | `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, and composite indexes on `task_candidates(run_id, status)`, `validation_executions(candidate_id, phase)`, `jobs(status, id)`, and `jobs(created_by, id)` | `src/codekiln/db.py` |
| **Lightweight web & static output** | Portal applies `GZipMiddleware`, caches `/app.css` and `/app.js`, and uses zero third-party UI/chart frameworks; `samples/factory_report.html` is a single **18 KB** zero-JS offline HTML file hosted for **$0** on GitHub Pages | `src/codekiln/portal.py`, `src/codekiln/templates/report.html`, `.github/workflows/pages.yml` |
