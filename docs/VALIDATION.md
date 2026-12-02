# Real-Run Validation Report (Issue #113)

Real (non-mocked) end-to-end validation executed on branch `validation/real-run` (branched from `origin/main` at `db16a69`) with Python `3.12`, Docker (with Buildx and Compose), and `harbor==0.25.0`.

## Summary

| Stage | Scope | Verdict | Notes |
| --- | --- | --- | --- |
| 1B | Factory Docker image (`codekiln:val`) + dry-run + Harbor | **PASSED** | `nop = 0.000` (2m 25s), `oracle = 1.000` (27s), 0 exceptions |
| 2 | `codekiln from-commit` + `codekiln verify` | **PASSED** (fixed) | Added local repo `git archive` packaging (`7/7` Harbor trials passed) |
| 3A | `jsoncpp` / `ctest` adapter (`Json::Value::isScalar()`) | **PASSED** (fixed) | Fixed C++ feature-test build & CTest JUnit ID matching (`nop = 0.0`, `oracle = 1.0`) |
| 3B | `zod` / `vitest` adapter (`colinhacks/zod`) | **BLOCKED / FAILED** | Stopped after 2 tries: upstream `packageManager: "nub@0.8.3"` conflicts with `pnpm-lock.yaml`; kept `node_test.sh` test-path fix |
| 4 | `codekiln portal` + `codekiln worker --once` + Gemini API | **PASSED** (fixed) | Fixed Gemini 2.5/3 120s timeout (`reasoning_effort="low"`); real job cleared Harbor verify and failed mutation gate (`67% < 80%`, `$0.0054`) |
| 5 | `pallets/click` `8.5.1` L1/L3 factory run (`--max-budget-usd 2`) | **COMPLETED** (fixed) | Run 1 (`slots=6`): `0/6` packaged (`$0.0480`); fixed `edits.py` method/symbol shadowing defect; Run 2 (`slots=3`): `3/3` synthesized cleanly (`$0.0038`), halted during `B-3` (`samples/` unchanged) |

---

## Stage 1B: Factory Docker Image & In-Container Harbor (**PASSED**)

- `docker build -t codekiln:val .` succeeded (`image id 571469aeca86`, `1.13GB`).
- `docker run --rm codekiln:val --help` exited `0`.
- `scripts/demo_run.sh --dry-run --out /tmp/val-dryrun` pinned `pallets/click` at `cf19179e8e2f` (`run_id=1`, `8` new candidates at `DIVERSITY_OK`).
- Running Harbor inside `codekiln:val` against `samples/click-parse-bool`:
  - `nop`: Mean `0.000`, `0` exceptions, `2m 25s`, `reward.txt` = `0.0`.
  - `oracle`: Mean `1.000`, `0` exceptions, `27s`, `reward.txt` = `1.0`.

## Stage 2: `from-commit` on Harbor (**PASSED** after fix)

- **Failure found**: `codekiln from-commit /tmp/val-stage2/repo <SHA>` failed with `unsupported repo url '/tmp/val-stage2/repo'` because `src/codekiln/packaging/harbor.py` required `https://` and `Dockerfile.j2` ran `git clone {{ repo_url }}`.
- **Fix & test**:
  - Added `_archive_local_base` in `src/codekiln/packaging/harbor.py` (exports `base_commit` via `git archive` without `.git` into `environment/base`, checks symlinks/path traversal, sets task metadata `repo` to `local://<slug>` to avoid host-path leaks).
  - Updated `src/codekiln/templates/harbor/Dockerfile.j2` to copy `base/` and conditionally install Python packages (`pip install --no-cache-dir -e .` + `pytest`).
  - Added `test_cli_stages_local_repo_without_remote_origin` in `tests/unit/test_from_commit.py`.
- **Operational note**: Modifying an existing test file with a top-level import of the added symbol breaks Phase A baseline collection (`STATE_A: base tests do not all pass`). Placing the new test in a standalone file (`tests/test_shout.py`) passed cleanly.
- **Verification**: `codekiln from-commit` + `codekiln verify` on `add-shout-helper` reached `STATE_C_ALL_PASS` (`p2p=1 quarantined=0 trials=7`).

## Stage 3: Multi-Stack Adapters

### 3A: C++ / CTest (`open-source-parsers/jsoncpp`) (**PASSED** after fixes)
- Pinned commit: `93acc7b155048f1a66c43235cc205519f1e7a6ea` (`Json::Value::isScalar()`).
- **Failure found**: CMake/CTest ran 4 passing tests, but `reward.txt` stayed `0.0` because `/app/tests/feature/*.cpp` were not compiled into CTest and CTest `--output-junit` emits `classname="<test>" name="<test>"` while `fail_to_pass.json` contains bare test names.
- **Fixes & tests**:
  - Updated `src/codekiln/templates/harbor/cpp_test.sh` to compile `/app/tests/feature/*.cpp` against `/app/include` and `libjsoncpp*.a`, outputting `/logs/verifier/feature_junit.xml`.
  - Updated `src/codekiln/templates/harbor/reward_junit.py` to accept 1+ JUnit XMLs, map bare CTest test IDs when `f"{n}::{n}"` is present, and default missing F2P cases to `"failed"`.
  - Added regression assertions in `tests/unit/test_multi_stack_adapters.py`.
- **Verification**: Harbor on `pkg-jsoncpp` yielded `nop` = `0.0` (`25s`, `0` exceptions) and `oracle` = `1.0` (`42s`, `0` exceptions).

### 3B: TypeScript / Vitest (`colinhacks/zod`) (**BLOCKED / FAILED**)
- Pinned commit: `d40c329910436e528d3c26cb1b9179e05abebf05`.
- **Blockers after 2 honest tries**: Upstream `package.json` configures `"packageManager": "nub@0.8.3"` alongside `pnpm-lock.yaml` and `"workspaces"` without `pnpm-workspace.yaml`.
  1. `corepack enable` + `npm install -g pnpm@10` failed with `EEXIST` on `/usr/local/bin/pnpm`.
  2. `npm_config_manage_package_manager_versions=false pnpm install --frozen-lockfile` failed (`This project is configured to use nub`), and `npm install -g nub && nub install` failed (`nub: not found`).
- **Outcome**: Reverted `src/codekiln/templates/harbor/node.Dockerfile.j2`; retained feature test directory handling (`packages/zod/src/v4/classic/tests/feature`) in `src/codekiln/templates/harbor/node_test.sh`.

## Stage 4: Portal + Worker + Live Gemini API (**PASSED** after fix)

- **LLM findings & fix**:
  - `gemini-2.5-flash` returned HTTP 404 for new accounts (deprecated in favor of `gemini-3.8-flash`); `gemini-3.8-flash` and `gemini-flash-latest` returned HTTP 503 (`high demand`); `gemini-3-flash-preview` completed trivial JSON probes in `1.95s` but hit the 120s socket timeout on full synthesis prompts due to unbounded default reasoning (`5.92s` with `reasoning_effort="low"`).
  - Added `llm_reasoning_effort` (`CODEKILN_LLM_REASONING_EFFORT`) to `Settings` (`src/codekiln/config.py`), `reasoning_effort` + automatic `"low"` default on `generativelanguage.googleapis.com` for `gemini-2.5*`/`gemini-3*` models in `src/codekiln/synthesis/llm_router.py`, `_model_config` in `src/codekiln/cli.py`, and regression test `test_gemini_reasoning_models_default_to_low_effort` in `tests/unit/test_llm_router.py`.
- **Operational note**: When `codekiln portal --ledger-csv <custom>` uses a non-default CSV path, pass matching `CODEKILN_BILLING_LEDGER` to `codekiln worker` so child `factory` processes write to the ledger read by `/api/runs/<id>`.
- **Verification**:
  - Started `codekiln portal` (`/healthz` returned `{"status":"ok"}`), submitted job `1` via `POST /api/jobs` (`pallets/click` @ `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, `slots=1`, `max_budget_usd=1`), and ran `codekiln worker --once`.
  - Job `1` completed (`status="DONE"`, `run_id=1`, `exit_code=1`): candidate `click-regex-param-type` cleared `BLIND_READER_OK` and `STATE_C_ALL_PASS` (`3` Gemini calls, `14,378` input tokens, `5,405` output tokens, `$0.0053997` spent) and was accurately rejected at the mutation gate (`mutation: semantic kill rate 67% below 80%`).

## Stage 5: `pallets/click` `8.5.1` L1/L3 Factory Run

- **Target**: `https://github.com/pallets/click` @ `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`, model `gemini-3-flash-preview`, `--max-budget-usd 2`.
- **Run 1 (`--slots 6`: 3 L1 + 3 L3)**: `0 packaged, 6 rejected, 0 unfinished, $0.0480 spent`:
  - `click-hex-int-type` (`L1`): `REJECTED` (`mutation: partial mutant survived`; `100%` semantic kill rate; `HEX_INT` singleton untested).
  - `click-help-list` (`L1`): `REJECTED` (`STATE_C: reference patch fails: ['tests/test_help_list.py::test_write_list_wrapping_alignment']`).
  - `click-context-exit-stack` (`L3`): `REJECTED` (`mutation: semantic kill rate 67% below 80%`).
  - `click-interspersed-args` (`L3`): `REJECTED` (`STATE_C` regression: `insert_after` added duplicate `__init__` methods on `OptionParser` and `Command`).
  - `click-shell-completion-metadata` (`L1`): `REJECTED` (`STATE_C` regression: `insert_after` added duplicate `__init__` on `CompletionItem`).
  - `click-progress-bar-label-update` (`L3`): `REJECTED` (`STATE_C` regression: `insert_after` added duplicate `update` on `ProgressBar`).
- **Fix & test**:
  - Added `_check_python_edits`, `_def_counts`, and `_is_overload` in `src/codekiln/synthesis/edits.py` (and clarified rule 4 in `src/codekiln/synthesis/spec_generator.py`) so Python edits that fail syntax checks or shadow existing module symbols or class methods raise `SynthesisError` immediately before Docker trials.
  - Added `test_edits_reject_redefining_existing_symbols_or_methods` in `tests/unit/test_edits.py`.
- **Run 2 (`--slots 3`: 2 L1 + 1 L3)**:
  - All 3 candidates (`click-regex-param-type` [`L1`], `click-context-exit-stack` [`L3`], `click-help-preformatted` [`L1`]) synthesized cleanly with zero symbol/method shadowing (`BLIND_READER_OK`, `3` Gemini calls, `9,093` input tokens, `4,069` output tokens, `$0.0038` spent) and entered Harbor verification (`A-0`..`B-3`) before the run was halted.
  - `samples/` remains unmodified because no candidate cleared all gates end-to-end.
