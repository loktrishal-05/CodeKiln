# Security

CodeKiln enforces five trust boundaries (`docs/SPEC.md`) so neither untrusted target repositories, untrusted model-generated patches, nor web portal requests can leak secrets or compromise the host.

## Trust Boundaries & Controls

| Boundary | Control | Implementation |
|---|---|---|
| **1. Untrusted repo ingestion** | No target code executed; `core.hooksPath=/dev/null`, `protocol.ext.allow=never`, `core.autocrlf=false`, `--no-hardlinks`, zip-slip & symlink escape checks, 2 MB manifest cap | `src/codekiln/ingestion/repo_loader.py`, `src/codekiln/ingestion/profiler.py` |
| **2. Isolated execution plane** | Harbor runs with `network_mode = "no-network"`; isolated verifier adds `--network none --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 --memory 4g --cpus 2` | `src/codekiln/templates/harbor/task.toml.j2`, `src/codekiln/validation/verifier_sandbox.py` |
| **3. Host-only secrets** | LLM keys stay in git-ignored `.env` (`repr=False` on `ModelConfig`), stripped from worker child env (`CODEKILN_PORTAL_TOKEN`, `CODEKILN_OIDC_CLIENT_SECRET`), key-shaped tokens redacted in error logs, CI blocks tracked `.env`/keys/DBs | `src/codekiln/synthesis/llm_router.py`, `src/codekiln/worker.py`, `.github/workflows/ci.yml` |
| **4. Anti-gaming & tampering** | Target repo `.git` replaced with single orphan commit; editable install checked; `validate_agent_diff()` blocks edits to `tests/`, `conftest.py`, `pyproject.toml`, `sitecustomize.py`, `.pth`, workflows; 4-vector red team (20/20 blocked); SHA-256 strict manifest verification on `publish`/`fetch` | `src/codekiln/packaging/scrubber.py`, `src/codekiln/validation/red_team.py`, `src/codekiln/storage.py` |
| **5. Portal & parser hardening** | Strict CSP (`default-src 'self'`, zero `'unsafe-inline'`), `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, HSTS over HTTPS; same-origin `Origin` guard (`403` on cross-site/malformed); `16 KB` body limit (`413`); per-IP sliding-window rate limits (`429`); SHA-256 hashed tokens & OIDC RS256/ES256 + S256 PKCE; JUnit XML rejects `<!DOCTYPE`/`<!ENTITY` (`XXE` defense) | `src/codekiln/portal.py`, `src/codekiln/users.py`, `src/codekiln/oidc.py`, `src/codekiln/validation/parsers.py` |

## Static Analysis & Supply Chain

- **Dependency vulnerability audit:** `pip-audit` reports **0 known vulnerabilities** in production dependencies and runs in `.github/workflows/ci.yml`.
- **Code scanning:** `.github/workflows/codeql.yml` runs GitHub CodeQL analysis on Python and GitHub Actions on every push and PR.
- **Prompt injection fencing:** Repo-derived context passed to LLMs is wrapped in `<untrusted_repo_content>` tags and prompts treat repo text as untrusted data (`src/codekiln/synthesis/spec_generator.py`).
