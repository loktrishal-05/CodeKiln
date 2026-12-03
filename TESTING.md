# Testing & Validation

CodeKiln combines fast deterministic unit/integration tests with real Harbor 0.25 Docker execution gates.

## Automated Verification Summary

- **Total tests:** **491 passed** (`tests/unit/` + `tests/integration/`) in ~5–8s without Docker required.
- **Coverage gate:** **90.70%** line coverage across `5,959` statements (`--cov-fail-under=90` enforced in `.github/workflows/ci.yml`).
- **Cross-OS CI:** `.github/workflows/ci.yml` tests Ubuntu, macOS, and Windows, verifies wheel packaging in a clean venv, checks `scripts/demo_run.sh`, guards against files > 1 MB or tracked secrets, and smoke-builds the factory `Dockerfile`.

## Test Suites (`tests/`)

| Suite | What It Proves |
|---|---|
| `tests/unit/test_planner.py`, `test_difficulty.py`, `test_scout.py`, `test_profiler.py` | Deterministic AST import graph, L1–L3 balancing, Jaccard < 0.4 diversity, symlink/manifest safety |
| `tests/unit/test_synthesis.py`, `test_edits.py`, `test_six_slot_synthesis.py`, `test_from_commit.py`, `test_ideator.py` | Contract-first spec validation, RTM coverage, edit-based diff generation, symbol-shadowing rejection |
| `tests/unit/test_llm_router.py`, `test_repair.py`, `test_billing.py`, `test_cost_resume.py`, `test_privacy.py` | Retries/backoff, key redaction, bounded repair context, hard USD budget breaker, `--private` egress guard |
| `tests/unit/test_three_state_gate.py`, `test_verify.py`, `test_gate_runner.py`, `test_mutation_probe.py`, `test_adversarial_mutants.py`, `test_test_critic.py` | 3-state gate (A/B/C), flakiness quarantine, 4-class + adversarial mutation probes, alternative implementation critic |
| `tests/unit/test_harbor_package.py`, `test_harbor_runner.py`, `test_package_hardening.py`, `test_red_team.py`, `test_verifier_sandbox.py`, `test_parsers.py` | Harbor 1.4 layout, Linux `--cap-drop ALL` verifier permissions, shared image tagging, XXE/DOCTYPE XML rejection, red-team cheat blocking |
| `tests/unit/test_portal.py`, `test_oidc.py`, `test_users.py`, `test_jobs_and_worker.py`, `test_storage.py`, `test_accessibility.py` | Portal auth, job cancel, CSP/CSRF/413/429 security probes, OIDC RS256/ES256 PKCE, S3 manifest verification, WCAG 2.2 AA structure |
| `tests/unit/test_report_builder.py`, `test_variation_matrix.py`, `test_host_solver.py`, `test_calibration.py`, `test_irt.py`, `test_doctor.py` | Offline HTML escaping, 5x5 matrix distinctness, host-side solve rate grading, Rasch calibration |
| `tests/integration/test_multi_stack_pipeline.py` | End-to-end pipeline across Python, Node/vitest, and C++/ctest stacks |

## Real Execution Evidence (`samples/`)

- **Harbor `nop` / `oracle`:** All 5 packages in `samples/` score `0.0` (`nop`) and `1.0` (`oracle`) with all **2,434** `pallets/click` regression tests green (`samples/harbor_logs/`).
- **Cross-task matrix:** `5 × 5` matrix scores `1.00` on the diagonal and `0.00` across all 20 off-diagonal cells (`samples/variation_matrix.json`).
- **Red team & isolated verifier:** `20 / 20` cheat trials scored `0.0` (`samples/red_team/`); `codekiln verify-isolated --oracle` verified `reward=1.0` on live Linux Docker.
- **3-model solve rates (`samples/solve/`):** 45 isolated trials (re-run Dec 4) across `openai/gpt-oss-120b` (`7/15`, `46.7%`), `qwen/qwen3.8-27b` (`4/15`, `26.7%`), and `openai/gpt-oss-20b` (`1/15`, `6.7%`; 10 attempts produced no usable patch) with 0 crashes.

## Commands

```bash
ruff check .
mypy
pytest --cov=codekiln --cov-report=term-missing --cov-fail-under=90
codekiln doctor
```
