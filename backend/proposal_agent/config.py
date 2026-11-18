"""Runtime settings, read from environment variables (and an optional local .env).

Every value has a mock-mode default, so a clean clone starts with no .env at all.
Provider keys are SecretStr: they never appear in repr, logs or error messages.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppMode(StrEnum):
    MOCK = "mock"
    LIVE = "live"


class LlmProvider(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"


class Settings(BaseSettings):
    # env_ignore_empty: `.env.example` lists every variable with an empty value, and an empty
    # value must mean "use the default", not an empty model name or key.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore"
    )

    app_mode: AppMode = AppMode.MOCK
    # The compose db accepts local connections without a password: it has no published port
    # and is reachable only on the internal compose network (see docker-compose.yml).
    database_url: SecretStr = SecretStr("postgresql://postgres@db:5432/proposal_agent")

    llm_provider: LlmProvider = LlmProvider.ANTHROPIC
    anthropic_model: str = "claude-sonnet-5-5"
    openai_model: str = "gpt-6-luna"
    embedding_model: str = "openai/text-embedding-3-small"

    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    langsmith_api_key: SecretStr | None = None

    # CC5 limits.
    brief_min_chars: int = Field(default=20, ge=1)
    brief_max_chars: int = Field(default=20_000, ge=1)
    run_queue_max: int = Field(default=8, ge=1)
    llm_max_tokens: int = Field(default=8_192, ge=256)
    run_deadline_mock_s: float = Field(default=30.0, gt=0)
    run_deadline_live_s: float = Field(default=300.0, gt=0)

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.brief_min_chars > self.brief_max_chars:
            raise ValueError("brief_min_chars must not exceed brief_max_chars")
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
        if self.llm_provider is LlmProvider.ANTHROPIC:
            return self.anthropic_model
        return self.openai_model

    @property
    def run_deadline_s(self) -> float:
        if self.app_mode is AppMode.LIVE:
            return self.run_deadline_live_s
        return self.run_deadline_mock_s


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
