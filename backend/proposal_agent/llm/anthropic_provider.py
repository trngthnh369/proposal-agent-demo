"""Anthropic Messages API adapter implementing `LLMProvider` (P10, ADR-005).

Uses `AsyncAnthropic` with `messages.create()` and `output_config.format` built via
`anthropic.transform_schema()`, explicit `output_config.effort`, server-side refusal fallback
(`fallbacks: "default"`), and ephemeral prompt caching on the stable system + catalog prefix.
Custom HTTP clients and mock transports use `httpx2` (anthropic 2.x).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

import anthropic
import httpx2
from pydantic import BaseModel, ValidationError

from proposal_agent.llm.provider import (
    CallContext,
    Message,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
    StopReason,
    StructuredResult,
    TextResult,
    Usage,
)

EffortLevel = Literal["low", "medium", "high"]

_STOP_REASON_MAP: dict[str, StopReason] = {
    "end_turn": StopReason.END_TURN,
    "max_tokens": StopReason.MAX_TOKENS,
    "stop_sequence": StopReason.STOP_SEQUENCE,
    "refusal": StopReason.REFUSAL,
}


def _split_messages(
    messages: Sequence[Message],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system_blocks: list[dict[str, Any]] = []
    chat_messages: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "system":
            system_blocks.append(
                {
                    "type": "text",
                    "text": msg.content,
                    "cache_control": {"type": "ephemeral"},
                }
            )
        else:
            chat_messages.append({"role": msg.role, "content": msg.content})
    return system_blocks, chat_messages


def _extract_text(content: Sequence[Any]) -> str:
    parts = [block.text for block in content if getattr(block, "type", None) == "text"]
    return "".join(parts)


def _map_stop_reason(raw: str | None) -> StopReason:
    if raw is None:
        return StopReason.END_TURN
    return _STOP_REASON_MAP.get(raw, StopReason.END_TURN)


def _map_usage(response: Any) -> Usage:
    u = response.usage
    return Usage(
        response_model=str(response.model),
        input_tokens=int(u.input_tokens or 0),
        output_tokens=int(u.output_tokens or 0),
        cache_read_tokens=int(getattr(u, "cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(getattr(u, "cache_creation_input_tokens", 0) or 0),
    )


def _translate_error(exc: Exception) -> ProviderError:
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return ProviderAuthError(f"anthropic auth error ({type(exc).__name__})")
    if isinstance(exc, anthropic.RateLimitError):
        return ProviderRateLimitError("anthropic rate limit exceeded")
    if isinstance(
        exc,
        (
            anthropic.APITimeoutError,
            anthropic.APIConnectionError,
            anthropic.InternalServerError,
        ),
    ):
        return ProviderUnavailableError(f"anthropic unavailable ({type(exc).__name__})")
    if isinstance(exc, anthropic.APIStatusError):
        return ProviderRequestError(f"anthropic request failed (HTTP {exc.status_code})")
    return ProviderError(f"anthropic call failed ({type(exc).__name__})")


class AnthropicProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str = "claude-sonnet-5-5",
        effort: EffortLevel = "low",
        http_client: httpx2.AsyncClient | None = None,
        max_retries: int = 2,
        timeout: float = 120.0,
    ) -> None:
        self._model = model
        self._effort = effort
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            http_client=http_client,
            max_retries=max_retries,
            timeout=timeout,
        )

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def requested_model(self) -> str:
        return self._model

    @property
    def simulated(self) -> bool:
        return False

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult:
        system_blocks, chat_messages = _split_messages(messages)
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": chat_messages,
            "output_config": {
                "effort": self._effort,
                "format": {
                    "type": "json_schema",
                    "schema": anthropic.transform_schema(schema),
                },
            },
            "extra_body": {"fallbacks": "default"},
        }
        if system_blocks:
            kwargs["system"] = system_blocks
        try:
            # Use `messages.create()` with `transform_schema` so refusal / max_tokens / partial
            # JSON returns `stop_reason` and `raw_text` cleanly instead of raising inside the
            # SDK's post-parser before the graph's validate node can retry.
            response = await self._client.messages.create(**kwargs)
        except anthropic.APIError as exc:
            raise _translate_error(exc) from exc
        stop = _map_stop_reason(response.stop_reason)
        raw_text = _extract_text(response.content)
        parsed: BaseModel | None = None
        if stop is StopReason.END_TURN and raw_text:
            try:
                parsed = schema.model_validate_json(raw_text)
            except ValidationError:
                parsed = None
        return StructuredResult(
            raw_text=raw_text,
            stop_reason=stop,
            usage=_map_usage(response),
            parsed=parsed,
        )

    async def generate_text(
        self,
        messages: Sequence[Message],
        stop: Sequence[str],
        max_tokens: int,
        ctx: CallContext,
    ) -> TextResult:
        system_blocks, chat_messages = _split_messages(messages)
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": chat_messages,
        }
        if system_blocks:
            kwargs["system"] = system_blocks
        if stop:
            kwargs["stop_sequences"] = list(stop)
        try:
            response = await self._client.messages.create(**kwargs)
        except anthropic.APIError as exc:
            raise _translate_error(exc) from exc
        return TextResult(
            text=_extract_text(response.content),
            stop_reason=_map_stop_reason(response.stop_reason),
            usage=_map_usage(response),
        )
