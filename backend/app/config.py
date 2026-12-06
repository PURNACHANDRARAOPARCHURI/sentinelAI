"""Central settings. Everything comes from env vars; no secrets in code."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    data_backend: Literal["managed", "selfhost", "memory"] = "managed"
    cors_origins: str = "http://localhost:5173"

    # --- database: API uses pooled, migrations/workers use direct
    neon_pooled_url: str | None = None
    neon_direct_url: str | None = None
    database_url: str | None = None
    database_direct_url: str | None = None
    db_pooled_prepared_statements: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 3

    # --- redis
    upstash_redis_url: str | None = None
    redis_url: str | None = None
    upstash_monthly_command_budget: int = 500_000

    # --- qdrant
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = None

    # --- hugging face
    hf_token: str | None = None
    hf_model_repo: str | None = None
    artifacts_dir: str = "artifacts"
    # fine-tuned RAG embedder (ml/finetune/train_embed.py output); empty -> stock bge-small
    embed_model_dir: str | None = None

    # --- llm
    # local  = llama.cpp (Qwen3-4B, data stays on this server)
    # remote = any OpenAI-compatible endpoint at llm_base_url
    # grok   = xAI Grok API (third party, data leaves the server -> egress privacy gate, see app/llm/egress.py)
    # gemini = Google Gemini API, OpenAI-compatible endpoint (third party -> same egress privacy gate)
    llm_provider: Literal["local", "remote", "grok", "gemini", "none"] = "local"
    llm_base_url: str = "http://llama:8080/v1"
    llm_api_key: str = "not-needed"
    llm_model: str = "qwen3-4b-instruct"
    llm_max_tokens: int = 96  # 2 sentences + JSON wrapper; Indian-format numbers are token-hungry
    # remote / grok: fall back to the local llama.cpp model (then the template) when the API fails/blocks
    llm_fallback_local: bool = True
    llm_remote_max_tokens: int = 300  # reasoning models spend tokens before the answer
    grok_api_key: str | None = None
    grok_base_url: str = "https://api.x.ai/v1"
    grok_model: str = "grok-3-mini"
    # Grok via OpenRouter (free ':free' models when offered): GROK_BASE_URL=https://openrouter.ai/api/v1
    #   GROK_MODEL=x-ai/<model>:free  GROK_API_KEY=<OpenRouter key>. Some free models reject strict JSON schema ->
    #   set LLM_REMOTE_JSON_SCHEMA=false (the reply is still parsed and checked by the guardrails).
    llm_remote_json_schema: bool = True
    # Google Gemini (free tier: an API key from Google AI Studio). Free-tier prompts may be used by Google to
    # improve its products - which is why only the egress gate's de-identified payload is ever sent.
    gemini_api_key: str | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = "gemini-3.1-flash-lite"  # 2.5 models are closed to new API users
    # "none" | "low" | ... ; None = model default. Thinking spends output tokens before the answer.
    gemini_reasoning_effort: str | None = None
    # egress gate: refuse to call a third-party LLM unless Presidio is loaded (fail closed)
    egress_require_presidio: bool = True
    # Presidio + spaCy NER in the output guardrails (~95 MB RAM). Off only in the 512 MB demo image, where
    # explanations are templated and the regex PII masking still runs.
    guardrails_presidio: bool = True

    # --- auth
    jwt_secret: str = Field(default="dev-secret-change-me-dev-secret-change-me")
    # key for the PAN / Aadhaar duplicate-detection HMAC (falls back to JWT_SECRET; set separately in prod)
    kyc_hmac_key: str | None = None
    jwt_access_ttl_min: int = 15
    jwt_refresh_ttl_days: int = 7

    # --- notifications
    smtp_host: str = "mailhog"
    smtp_port: int = 1025
    # Gmail: SMTP_HOST=smtp.gmail.com SMTP_PORT=587 SMTP_STARTTLS=true SMTP_USER=<you@gmail.com>
    #        SMTP_PASSWORD=<16-char Google App Password>  (never the account password)
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = False
    smtp_from: str = "SentinelAI Bank <no-reply@sentinel.local>"
    # SMS gateway: mailhog = dev inbox (each SMS is a mail to <number>@sms.sentinel.local, view at :8025)
    #              http    = POST {"to","text"} to SMS_HTTP_URL with Bearer SMS_HTTP_TOKEN (any provider/relay)
    #              log     = masked log line only (CI)
    sms_provider: Literal["mailhog", "http", "log"] = "mailhog"
    sms_http_url: str | None = None
    sms_http_token: str | None = None
    alert_email: str = "ops@sentinel.local"

    # --- scheduler
    neon_warmup_windows: str = ""

    # --- timeouts (seconds) and budgets, section 5 / 9 of the spec
    redis_timeout_s: float = 0.150
    qdrant_timeout_s: float = 0.600
    neon_timeout_s: float = 2.0
    memory_db_timeout_s: float = 5.0  # DATA_BACKEND=memory (SQLite); raise it on very small CPUs (demo image)
    llm_timeout_s: float = 45.0  # async (decision already returned); 4B Q4 on a small CPU needs ~10-30 s
    agent_timeout_s: float = 0.800
    guardrail_budget_s: float = 0.150
    fast_path_threshold: float = 0.30

    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    otel_exporter_otlp_endpoint: str | None = None

    @model_validator(mode="after")
    def _resolve(self) -> Settings:
        # DATABASE_URL (selfhost) wins over the Neon variables (managed).
        self.database_url = self.database_url or self.neon_pooled_url or self.neon_direct_url
        self.database_direct_url = self.database_direct_url or self.neon_direct_url or self.database_url
        self.redis_url = self.redis_url or self.upstash_redis_url
        return self

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def is_managed(self) -> bool:
        return self.data_backend == "managed"


@lru_cache
def get_settings() -> Settings:
    return Settings()
