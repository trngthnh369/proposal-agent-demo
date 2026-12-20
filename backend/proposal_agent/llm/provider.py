"""The LLM provider protocol every model call goes through (plan: data flow and contracts).

Adapters (mock here; Anthropic and OpenAI in P10) implement `LLMProvider`; the ledger wrapper
in `ledger.py` implements it too, so callers never know whether a call is recorded.

`CallContext` carries the call identity the ledger needs (run, node) and the validate attempt
the mock provider's faults depend on. `draft_inputs` is the structured form of the drafting
prompt: live adapters ignore it and send only the messages; the keyless mock composer reads
it instead of parsing the prompt back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel

from proposal_agent.domain.schemas import (
    Category,
    Fault,
    HoursRange,
    IntakeResult,
    RetrievedLineItem,
)

Role = Literal["system", "user", "assistant"]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str


class StopReason(StrEnum):
    END_TURN = "end_turn"
    MAX_TOKENS = "max_tokens"
    STOP_SEQUENCE = "stop_sequence"
    REFUSAL = "refusal"


class ProviderError(RuntimeError):
    """Typed error chain for live LLM adapters (never includes keys or raw headers)."""


class ProviderAuthError(ProviderError):
    """Authentication or authorization failed at the provider."""


class ProviderRateLimitError(ProviderError):
    """Provider returned HTTP 429 rate limiting."""


class ProviderUnavailableError(ProviderError):
    """Provider connection failure, timeout, or 5xx error."""


class ProviderRequestError(ProviderError):
    """Non-retryable 4xx request error from the provider."""


@dataclass(frozen=True)
class Usage:
    """Token usage of one call, attributed to the model that actually answered."""

    response_model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def cache_tokens(self) -> int:
        return self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True)
class StructuredResult:
    """Model output for a schema-constrained call.

    `raw_text` is always the text the model produced (the validate node parses it through the
    DTO and the domain model); `parsed` is set when the SDK already parsed it. A refusal or a
    max-tokens stop is an invalid attempt, never an exception. `call_id` is the ledger row id,
    set by the ledger wrapper.
    """

    raw_text: str
    stop_reason: StopReason
    usage: Usage
    parsed: BaseModel | None = None
    call_id: str | None = None


@dataclass(frozen=True)
class TextResult:
    text: str
    stop_reason: StopReason
    usage: Usage
    call_id: str | None = None


@dataclass(frozen=True)
class DraftInputs:
    """Structured inputs of a drafting prompt (read by the mock provider only)."""

    intake: IntakeResult
    retrieved: tuple[RetrievedLineItem, ...]
    hours_ranges: Mapping[Category, HoursRange]


@dataclass(frozen=True)
class CallContext:
    """Who is calling: ledger identity plus what the mock provider needs.

    `attempt` is the validate attempt of the graph (1-3); it is NOT the ledger attempt, which
    the ledger allocates per (run, node) so a retried call after a crash gets a fresh number.
    """

    node: str
    run_id: str | None = None
    attempt: int = 1
    fault: Fault | None = None
    draft_inputs: DraftInputs | None = None


class LLMProvider(Protocol):
    @property
    def provider_name(self) -> str: ...

    @property
    def requested_model(self) -> str: ...

    @property
    def simulated(self) -> bool: ...

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult: ...

    async def generate_text(
        self,
        messages: Sequence[Message],
        stop: Sequence[str],
        max_tokens: int,
        ctx: CallContext,
    ) -> TextResult: ...
