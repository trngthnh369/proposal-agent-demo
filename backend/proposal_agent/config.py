"""Runtime settings, read from environment variables (and an optional local .env).

Every value has a mock-mode default, so a clean clone starts with no .env at all.
Provider keys are SecretStr: they never appear in repr, logs or error messages.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

from proposal_agent.domain.schemas import RetrievalMode
from proposal_agent.graph.state import BARRIER_NODES


class AppMode(StrEnum):
    MOCK = "mock"
    LIVE = "live"


class LlmProvider(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"


# Defaults chosen so a clean clone starts in mock mode with no .env at all. Passwords have no
# default here: the demo values live only in the tracked `demo-credentials.conf` (compose env_file).
DEFAULT_DB_USER = "postgres"
DEFAULT_DB_HOST = "db"
DEFAULT_DB_NAME = "proposal_agent"
DEFAULT_MODEL_CACHE_DIR = "/opt/models"
# Pool connections kept free of running segments for requests, SSE polls and reviews.
DB_POOL_HEADROOM = 4
DEFAULT_LIBRARY_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
# Hugging Face snapshot commit of the fastembed weights for that model (ADR-003). The
# Dockerfile ENV carries the same pair; `test_dockerfile_pins_the_settings_model` keeps them equal.
DEFAULT_LIBRARY_EMBEDDING_REVISION = "aa8f8b060edb00e03bfdd08813a2949946c8ba55"


class Settings(BaseSettings):
    # env_ignore_empty: `.env.example` lists every variable with an empty value, and an empty
    # value must mean "use the default", not an empty model name or key.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore"
    )

    app_mode: AppMode = AppMode.MOCK
    # Database connection, built from parts (`database_url`). The passwords are required and
    # have no default: compose passes them from `demo-credentials.conf`, tests and CI read the
    # same file, so a missing value fails at startup instead of falling back to a literal (CC4).
    db_host: str = DEFAULT_DB_HOST
    db_port: int = Field(default=5432, ge=1, le=65535)
    db_name: str = DEFAULT_DB_NAME
    db_user: str = DEFAULT_DB_USER
    postgres_password: SecretStr
    # Service-role password for the `mock_svc` role in the mock schema (CC4).
    mock_db_password: SecretStr

    llm_provider: LlmProvider = LlmProvider.ANTHROPIC
    llm_model_override: str | None = Field(default=None, validation_alias="LLM_MODEL")
    anthropic_model: str = "claude-sonnet-5-5"
    anthropic_effort: Literal["low", "medium", "high"] = "low"
    openai_model: str = "gpt-6-luna"

    # P3 switched embeddings from OpenRouter to a local fastembed model (owner decision
    # 2026-12-15, ADR-003). Model id plus snapshot revision are the pin; the dimension is read
    # from the loaded model, not from configuration.
    library_embedding_model: str = DEFAULT_LIBRARY_EMBEDDING_MODEL
    library_embedding_revision: str = DEFAULT_LIBRARY_EMBEDDING_REVISION
    model_cache_dir: str = DEFAULT_MODEL_CACHE_DIR

    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    langsmith_api_key: SecretStr | None = None
    langsmith_tracing: bool = False
    langsmith_capture_text: bool = False
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    langsmith_project: str = "proposal-agent-demo"

    # CC5 limits.
    brief_min_chars: int = Field(default=20, ge=1)
    brief_max_chars: int = Field(default=20_000, ge=1)
    run_queue_max: int = Field(default=8, ge=1)
    llm_max_tokens: int = Field(default=8_192, ge=256)
    run_deadline_mock_s: float = Field(default=30.0, gt=0)
    run_deadline_live_s: float = Field(default=300.0, gt=0)

    # P6 runtime (CC1). One API worker executes every run: at most `run_concurrency` graph
    # segments at a time (new, resumed and recovered work share the slots); `run_queue_max`
    # bounds the new runs admitted by `POST /api/runs` and not yet past their first segment.
    run_concurrency: int = Field(default=2, ge=1, le=32)
    # Size of each Postgres pool (application and checkpointer). A segment holds at most two
    # application connections at once (its node or event write, and the active-time tick),
    # and requests, SSE polls and reviews need a few more: `_check` enforces
    # `db_pool_max_size >= 2 * run_concurrency + DB_POOL_HEADROOM`.
    db_pool_max_size: int = Field(default=8, ge=4, le=100)
    # Accrued active time is persisted this often while a segment runs (CC1: 5 s).
    active_time_persist_s: float = Field(default=5.0, gt=0, le=60)
    # Recovered delivery waits up to this long for the delivery target's /healthz; the wait
    # is not counted against the delivery budget (compose starts the mock after the api).
    delivery_ready_timeout_s: float = Field(default=60.0, ge=0, le=600)
    delivery_ready_poll_s: float = Field(default=1.0, gt=0, le=30)
    # SSE: how often the stream reads new run events, and the keepalive ping interval.
    sse_poll_s: float = Field(default=0.25, gt=0, le=10)
    sse_ping_s: float = Field(default=15.0, gt=0, le=300)
    # Request body cap for every API request (CC5); nginx applies the same 256 KiB.
    request_body_max_bytes: int = Field(default=262_144, ge=1024)
    # Git SHA baked into the image at build time (`APP_GIT_SHA` build arg); "dev" otherwise.
    app_git_sha: str = Field(default="dev", pattern=r"^[A-Za-z0-9._-]{1,64}$")

    # P5 delivery (CC4). The destination is fixed by configuration, never by a payload; the
    # route paths live in the clients. The service credential is a demo value set in
    # docker-compose.yml; it has no default here, and building the delivery client without it
    # fails loudly (`integrations.client.open_delivery`).
    integrations_base_url: str = "http://mock-integrations:8000"
    mock_service_token: SecretStr | None = None
    jira_project_key: str = Field(default="DEMO", pattern=r"^[A-Z][A-Z0-9]{1,9}$")
    delivery_max_attempts: int = Field(default=4, ge=1, le=10)
    delivery_backoff_s: float = Field(default=0.25, ge=0, le=10)
    delivery_backoff_max_s: float = Field(default=2.0, ge=0, le=60)
    delivery_timeout_s: float = Field(default=10.0, gt=0, le=120)

    # P3 retrieval tunables. The minimum cosine was measured with bge-small-en-v1.5 over the
    # sample and probe briefs (ADR-003): in-domain >= 0.73, no-shared-keyword paraphrase 0.69,
    # adjacent off-domain 0.63, recipe 0.44.
    retrieval_min_cosine: float = Field(default=0.66, ge=0.0, le=1.0)
    retrieval_parent_limit: int = Field(default=5, ge=1, le=50)
    retrieval_candidates_per_mode: int = Field(default=25, ge=1, le=500)
    # Test-only override; rejected by `_check` unless `testing_enabled` is also true (CC7).
    retrieval_force_mode: RetrievalMode | None = None
    # Test-only graph barrier (P4): pause every run before this node; needs testing_enabled.
    graph_barrier_node: str | None = None
    testing_enabled: bool = False

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.brief_min_chars > self.brief_max_chars:
            raise ValueError("brief_min_chars must not exceed brief_max_chars")
        if self.db_pool_max_size < 2 * self.run_concurrency + DB_POOL_HEADROOM:
            raise ValueError(
                f"DB_POOL_MAX_SIZE must be >= 2 * RUN_CONCURRENCY + {DB_POOL_HEADROOM} "
                "(two connections per running segment plus requests and SSE)"
            )
        if self.retrieval_candidates_per_mode < self.retrieval_parent_limit:
            raise ValueError("retrieval_candidates_per_mode must be >= retrieval_parent_limit")
        if self.retrieval_force_mode is not None and not self.testing_enabled:
            raise ValueError("RETRIEVAL_FORCE_MODE needs TESTING_ENABLED=1 (CC7)")
        if self.graph_barrier_node is not None and not self.testing_enabled:
            raise ValueError("GRAPH_BARRIER_NODE needs TESTING_ENABLED=1 (P4 test hook)")
        if self.graph_barrier_node is not None and self.graph_barrier_node not in BARRIER_NODES:
            raise ValueError(f"GRAPH_BARRIER_NODE must be one of {', '.join(BARRIER_NODES)}")
        if self.app_mode is AppMode.LIVE:
            key = {
                LlmProvider.ANTHROPIC: self.anthropic_api_key,
                LlmProvider.OPENAI: self.openai_api_key,
            }[self.llm_provider]
            if key is None or not key.get_secret_value():
                name = f"{self.llm_provider.value.upper()}_API_KEY"
                provider = self.llm_provider.value
                raise ValueError(f"APP_MODE=live with LLM_PROVIDER={provider} needs {name}")
        return self

    @property
    def llm_model(self) -> str:
        if self.llm_model_override:
            return self.llm_model_override
        if self.llm_provider is LlmProvider.ANTHROPIC:
            return self.anthropic_model
        return self.openai_model

    @property
    def run_deadline_s(self) -> float:
        if self.app_mode is AppMode.LIVE:
            return self.run_deadline_live_s
        return self.run_deadline_mock_s

    @property
    def langsmith_enabled(self) -> bool:
        """CC5: tracing only in live mode with tracing on AND a key; the key alone never does."""
        key = self.langsmith_api_key
        return (
            self.app_mode is AppMode.LIVE
            and self.langsmith_tracing
            and key is not None
            and bool(key.get_secret_value())
        )

    @property
    def database_url(self) -> SecretStr:
        """libpq URL assembled from the parts; URL.create escapes every component."""
        url = URL.create(
            "postgresql",
            username=self.db_user,
            password=self.postgres_password.get_secret_value(),
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )
        return SecretStr(url.render_as_string(hide_password=False))

    @property
    def model_cache_path(self) -> Path:
        return Path(self.model_cache_dir)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
