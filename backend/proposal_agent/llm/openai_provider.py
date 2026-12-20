"""OpenAI Chat Completions adapter implementing `LLMProvider` (P10, ADR-005).

Uses `AsyncOpenAI` with strict JSON-schema structured output (`chat.completions.parse`).
Subtracts `prompt_tokens_details.cached_tokens` from `prompt_tokens` so `cost_usd` never
double-counts cached input tokens (P4 handoff obligation). Custom HTTP clients and mock
transports use `httpx2` (openai 3.x).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx2
import openai
from pydantic import BaseModel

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


def _format_messages(messages: Sequence[Message]) -> list[dict[str, str]]:
    return [{"role": m.role, "content": m.content} for m in messages]


def _map_stop_reason(finish_reason: str | None, *, refusal: str | None = None) -> StopReason:
    if refusal:
        return StopReason.REFUSAL
    if finish_reason == "length":
        return StopReason.MAX_TOKENS
    if finish_reason == "content_filter":
        return StopReason.REFUSAL
    return StopReason.END_TURN


def _map_usage(completion: Any) -> Usage:
    u = completion.usage
    if u is None:
        return Usage(response_model=str(completion.model), input_tokens=0, output_tokens=0)
    prompt_tokens = int(getattr(u, "prompt_tokens", 0) or 0)
    details = getattr(u, "prompt_tokens_details", None)
    cached_tokens = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    # OpenAI includes cached tokens in `prompt_tokens`; subtract to avoid double counting.
    billable_input = max(0, prompt_tokens - cached_tokens)
    return Usage(
        response_model=str(completion.model),
        input_tokens=billable_input,
        output_tokens=int(getattr(u, "completion_tokens", 0) or 0),
        cache_read_tokens=cached_tokens,
    )


def _translate_error(exc: Exception) -> ProviderError:
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return ProviderAuthError(f"openai auth error ({type(exc).__name__})")
    if isinstance(exc, openai.RateLimitError):
        return ProviderRateLimitError("openai rate limit exceeded")
    if isinstance(
        exc,
        (openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError),
    ):
        return ProviderUnavailableError(f"openai unavailable ({type(exc).__name__})")
    if isinstance(exc, openai.APIStatusError):
        return ProviderRequestError(f"openai request failed (HTTP {exc.status_code})")
    return ProviderError(f"openai call failed ({type(exc).__name__})")


class OpenAIProvider:
    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-6-luna",
        http_client: httpx2.AsyncClient | None = None,
        max_retries: int = 2,
        timeout: float = 120.0,
    ) -> None:
        self._model = model
        self._client = openai.AsyncOpenAI(
            api_key=api_key,
            http_client=http_client,
            max_retries=max_retries,
            timeout=timeout,
        )

    @property
    def provider_name(self) -> str:
        return "openai"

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
        try:
            completion = await self._client.chat.completions.parse(
                model=self._model,
                messages=_format_messages(messages),  # type: ignore[arg-type]
                max_completion_tokens=max_tokens,
                response_format=schema,
            )
        except openai.APIError as exc:
            raise _translate_error(exc) from exc
        choice = completion.choices[0]
        message = choice.message
        stop = _map_stop_reason(choice.finish_reason, refusal=message.refusal)
        raw_text = message.content or ""
        parsed = message.parsed
        if not raw_text and parsed is not None:
            raw_text = parsed.model_dump_json()
        return StructuredResult(
            raw_text=raw_text,
            stop_reason=stop,
            usage=_map_usage(completion),
            parsed=parsed if stop is StopReason.END_TURN else None,
        )

    async def generate_text(
        self,
        messages: Sequence[Message],
        stop: Sequence[str],
        max_tokens: int,
        ctx: CallContext,
    ) -> TextResult:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": _format_messages(messages),
            "max_completion_tokens": max_tokens,
        }
        if stop:
            kwargs["stop"] = list(stop)
        try:
            completion = await self._client.chat.completions.create(**kwargs)
        except openai.APIError as exc:
            raise _translate_error(exc) from exc
        choice = completion.choices[0]
        message = choice.message
        return TextResult(
            text=message.content or "",
            stop_reason=_map_stop_reason(choice.finish_reason, refusal=message.refusal),
            usage=_map_usage(completion),
        )
