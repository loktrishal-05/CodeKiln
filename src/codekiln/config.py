from pydantic_settings import BaseSettings, SettingsConfigDict

# Central HTTP status & portal security limits (single source of truth across API, portal & tests).
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_PAYLOAD_TOO_LARGE = 413
HTTP_UNPROCESSABLE = 422
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503

PORTAL_MAX_BODY_BYTES = 16_384
PORTAL_RATE_LIMIT_WINDOW_S = 60
PORTAL_RATE_LIMIT_MAX_REQUESTS = 60
PORTAL_LOGIN_RATE_LIMIT = 15
PORTAL_FETCH_TIMEOUT_MS = 15_000


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CODEKILN_", env_file=".env", extra="ignore")

    max_budget_usd: float = 5.0
    db_path: str = "codekiln.sqlite"
    # OpenAI-compatible chat endpoint; the key stays on the host (never in a container).
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_reasoning_effort: str = ""
    # Private mode for EVERY model-calling command: a remote host is refused unless named here.
    private: bool = False
    allow_egress: str = ""  # comma-separated model hosts allowed to see repo text
    sandbox_memory: str = "4g"
    sandbox_cpus: int = 2
    sandbox_timeout_s: int = 120
    sandbox_concurrency: int = 1
    harbor_timeout_s: int = 900
    sandbox_backend: str = "docker"
    flake_runs: int = 3
    mutant_kill_threshold: float = 0.8
    billing_ledger: str = "billing_ledger.csv"
    # USD per 1k tokens; defaults are gpt-4o-mini rates, override per provider.
    llm_input_usd_per_1k: float = 0.00015
    llm_output_usd_per_1k: float = 0.0006
