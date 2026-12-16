"""The keyless mock provider: wraps the deterministic mock composer (P2).

It reads the structured drafting inputs from `CallContext.draft_inputs` (live adapters send
only the messages) and honours the fault flags:
- `invalid_json_first`: schema-invalid output on validate attempt 1, valid afterwards;
- `invalid_json_always`: schema-invalid output on every attempt (the `failed` path);
- `hours_out_of_range`: one line pushed above its p90 band; the composer's `ValueError` for
  a draft with line items but no banded category is surfaced, not swallowed (P2 obligation);
- `empty_draft`: a schema-valid draft with no scope and no line items, even for an in-scope
  brief (P7 repair test).
Usage is simulated (about four characters per token) on the `mock-composer` model, and the
ledger marks its rows `simulated`.
"""

from __future__ import annotations

from collections.abc import Sequence
from math import ceil

from pydantic import BaseModel

from proposal_agent.domain.schemas import Fault
from proposal_agent.llm import mock_composer
from proposal_agent.llm.prices import MOCK_MODEL
from proposal_agent.llm.provider import (
    CallContext,
    Message,
    StopReason,
    StructuredResult,
    TextResult,
    Usage,
)

MOCK_TEXT_REPLY = "Mock reply."
_CHARS_PER_TOKEN = 4


class MockProvider:
    provider_name = "mock"
    requested_model = MOCK_MODEL
    simulated = True

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult:
        inputs = ctx.draft_inputs
        if inputs is None:
            raise ValueError("the mock provider drafts only from CallContext.draft_inputs")
        if ctx.fault is Fault.INVALID_JSON_ALWAYS:
            text = mock_composer.invalid_output()
        elif ctx.fault is Fault.EMPTY_DRAFT:
            text = mock_composer.empty_output()
        else:
            text = mock_composer.compose(
                inputs.intake,
                inputs.retrieved,
                inputs.hours_ranges,
                fault=ctx.fault,
                attempt=ctx.attempt,
            )
        return StructuredResult(
            raw_text=text, stop_reason=StopReason.END_TURN, usage=_usage(messages, text)
        )

    async def generate_text(
        self,
        messages: Sequence[Message],
        stop: Sequence[str],
        max_tokens: int,
        ctx: CallContext,
    ) -> TextResult:
        return TextResult(
            text=MOCK_TEXT_REPLY,
            stop_reason=StopReason.END_TURN,
            usage=_usage(messages, MOCK_TEXT_REPLY),
        )


def _tokens(text: str) -> int:
    return ceil(len(text) / _CHARS_PER_TOKEN)


def _usage(messages: Sequence[Message], output: str) -> Usage:
    return Usage(
        response_model=MOCK_MODEL,
        input_tokens=sum(_tokens(message.content) for message in messages),
        output_tokens=_tokens(output),
    )
