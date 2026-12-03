# Code Quality

CodeKiln separates **host decision logic** (deterministic planning, edit-based diff construction, static gates, SQLite ledger) from **untrusted sandbox execution** (Harbor 0.25 + Docker). Models only propose; Python code and execution results decide every state transition.

## Measured Audit

| Metric | Measured Result | Enforcement |
|---|---|---|
| Source files / lines | **73** files / **10,486** lines in `src/` | Tracked in repo |
| Test files / lines | **60** files / **7,476** lines in `tests/` | `pytest` |
| Static lint (`ruff check .`) | **0 errors, 0 warnings** | `.github/workflows/ci.yml` |
| Cyclomatic complexity (`C901`) | **All functions <= 15** (`cli.py` and `portal.py` <= 10) | `pyproject.toml` `[tool.ruff.lint]` |
| Strict typing (`mypy`) | **0 issues in 73 source files** (`strict = true`) | `.github/workflows/ci.yml` |
| Pre-commit hooks | Ruff lint/format, Mypy, YAML/size/whitespace | `.pre-commit-config.yaml` |
| Longest modules | `src/codekiln/cli.py` (1,483 lines), `src/codekiln/portal.py` (531 lines) | Decomposed into named helpers |
| Test suite & line coverage | **490 passed**, **90.70%** line coverage (`>= 90%` gate) | `.github/workflows/ci.yml` |

## Architecture & Engineering Principles

- **Single source of truth (`src/codekiln/config.py`, `src/codekiln/states.py`):** Settings, HTTP status codes, portal security caps, and the candidate state machine (`State` enum & `PIPELINE`) are defined once and imported across CLI, portal, worker, and tests.
- **Typed boundaries (`src/codekiln/synthesis/models.py`, `src/codekiln/ingestion/profiler.py`, `src/codekiln/portal.py`):** Untrusted repository manifests (`tomllib`), LLM JSON specs (`from_dict` / `validate`), and portal payloads (`JobIn` / `LoginIn` Pydantic models) are parsed and validated at the boundary.
- **Edit-based patch synthesis (`src/codekiln/synthesis/edits.py`):** Models specify structured symbol-anchored edits (`add_import`, `insert_after`, `append`, `new_file`); deterministic AST + `difflib` + `git apply --check` code builds and proves the patch.
- **No silent error swallowing:** Fallbacks in `doctor.py`, `report_builder.py`, `factory.py`, `pipeline.py`, `repair.py`, `llm_router.py`, and `runner.py` log structured diagnostics via `logging.getLogger(__name__)`.
- **Pluggable ports & adapters (`src/codekiln/packaging/adapters.py`, `src/codekiln/validation/cloud_fleet.py`, `src/codekiln/validation/gate_runner.py`):** Harbor runners, stack adapters (`python`, `node`, `cpp`), and sandbox backends (`docker`, `modal`, `daytona`) are injected behind narrow interfaces so the full state machine runs unit-tested without Docker.

See [`docs/DECISIONS.md`](docs/DECISIONS.md) for the Architecture Decision Records behind each choice.
