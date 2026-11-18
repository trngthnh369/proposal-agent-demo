from __future__ import annotations

import pytest
from pydantic import ValidationError

from proposal_agent.config import AppMode, LlmProvider, Settings

SETTINGS_ENV = (
    "APP_MODE",
    "LLM_PROVIDER",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SETTINGS_ENV:
        monkeypatch.delenv(name, raising=False)


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


def test_defaults_are_mock_mode_without_any_env() -> None:
    settings = _settings()
    assert settings.app_mode is AppMode.MOCK
    assert settings.llm_model == "claude-sonnet-5-5"
    assert settings.run_deadline_s == 30.0


def test_live_mode_without_the_provider_key_fails_at_startup() -> None:
    with pytest.raises(ValidationError, match="needs ANTHROPIC_API_KEY"):
        _settings(app_mode="live")


def test_live_mode_checks_the_selected_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "x" * 24)
    settings = _settings(app_mode="live", llm_provider="openai")
    assert settings.llm_provider is LlmProvider.OPENAI
    assert settings.llm_model == "gpt-6-luna"
    assert settings.run_deadline_s == 300.0


def test_keys_never_appear_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    value = "k" * 32
    monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    assert value not in repr(_settings())


def test_empty_values_from_env_example_fall_back_to_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("APP_MODE", "LLM_PROVIDER", "ANTHROPIC_MODEL", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "")
    settings = _settings()
    assert settings.app_mode is AppMode.MOCK
    assert settings.anthropic_model == "claude-sonnet-5-5"
    assert settings.anthropic_api_key is None


def test_brief_limits_must_be_ordered() -> None:
    with pytest.raises(ValidationError):
        _settings(brief_min_chars=500, brief_max_chars=100)
