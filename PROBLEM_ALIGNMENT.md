# Problem Statement Alignment

**Challenge:** Innodata Frontier AI Hackathon 2026 — **Track 1: Coding Task Factory** (*"Using a supplied working software repository, build one reusable strategy for generating realistic feature-development tasks suitable for evaluating AI coding systems."*).

## Brief-to-Product Alignment Map

| Track Requirement / Rubric Criterion | How CodeKiln Delivers It | Evidence & Files |
|---|---|---|
| **One reusable strategy on a supplied repo** | Deterministic AST import-graph planner + forward subsystem seeds + Repo Scout context packs + edit-based synthesis + evidence-guided repair + Harbor gate | `src/codekiln/planner/`, `src/codekiln/synthesis/`, `src/codekiln/factory.py` |
| **Feature tasks only, from unmodified base commit** | Reverse extraction only locates target modules (never strips upstream code); target pinned to `pallets/click` 8.5.1 (`cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`); contamination firewall checks later releases | `src/codekiln/planner/reverse_extract.py`, `src/codekiln/validation/firewall.py` |
| **Harbor 0.25 task interface (`nop -> 0.0`, `oracle -> 1.0`)** | Emits valid `schema_version = "1.4"` Harbor tasks with `instruction.md`, `task.toml`, orphan-commit `Dockerfile`, `solve.sh`, `tests/test.sh`, `reward.py`, `fail_to_pass.json`, `pass_to_pass.json` | `src/codekiln/packaging/harbor.py`, `samples/harbor_logs/` (5/5 `nop=0.0`, `oracle=1.0`, 2,434/2,434 P2P green) |
| **Validation evidence & anti-gaming (25%)** | 3-state execution gate (`A x1`, `B x3`, `C x3`), flakiness quarantine, 4-class + adversarial mutation probes (`>= 80%` semantic kill), 4-attack red team (`20/20` blocked), isolated hardened verifier | `src/codekiln/validation/`, `samples/*/mutation_dossier.json`, `samples/red_team/` |
| **Meaningful variation (20%)** | By construction (5 categories, L1–L3 dial, Jaccard < 0.4 AST diversity) + by execution (`5 × 5` cross-task oracle matrix = `1.00` diagonal / `0.00` off-diagonal) + 3-model solve spread (`53.3% / 26.7% / 0.0%`) | `src/codekiln/evaluation/variation_matrix.py`, `samples/variation_matrix.json`, `samples/solve/` |
| **Originality, repeatability & clarity (30%)** | Host-only secrets, edit-builder (no raw LLM diffs), execution-guided repair, resumable SQLite ledger, MCP server (`codekiln mcp`), team portal + worker, `$0` GitHub Pages showcase | `src/codekiln/portal.py`, `src/codekiln/mcp_server.py`, `samples/factory_report.html`, `docs/TECHNICAL.md` |
