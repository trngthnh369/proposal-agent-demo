"""Ledger wrapper: one row per call, status on every exit path, cost on the response model."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest

from proposal_agent.llm.ledger import CallFinish, CallStart, CallStatus, LedgeredProvider
from proposal_agent.llm.prices import cost_usd
from proposal_agent.llm.provider import (
    CallContext,
    Message,
    StopReason,
    StructuredResult,
    TextResult,
    Usage,
)

USAGE = Usage(response_model="claude-sonnet-5-5", input_tokens=1000, output_tokens=500)


class FakeStore:
    def __init__(self) -> None:
        self.started: list[CallStart] = []
        self.finished: dict[str, CallFinish] = {}

    async def start(self, call: CallStart) -> tuple[str, int]:
        self.started.append(call)
        return f"row-{len(self.started)}", len(self.started)

    async def finish(self, call_id: str, result: CallFinish) -> None:
        await asyncio.sleep(0)  # a real write yields to the loop
        self.finished[call_id] = result


class FakeProvider:
    provider_name = "anthropic"
    requested_model = "claude-sonnet-5-5"
    simulated = False

    def __init__(self, behaviour: Any = None) -> None:
        self.behaviour = behaviour
        self.started = asyncio.Event()

    async def generate_structured(
        self, schema: Any, messages: Sequence[Message], max_tokens: int, ctx: CallContext
    ) -> StructuredResult:
        self.started.set()
        if self.behaviour == "hang":
            await asyncio.sleep(3600)
        if isinstance(self.behaviour, BaseException):
            raise self.behaviour
        return StructuredResult(raw_text="{}", stop_reason=StopReason.END_TURN, usage=USAGE)

    async def generate_text(
        self, messages: Sequence[Message], stop: Sequence[str], max_tokens: int, ctx: CallContext
    ) -> TextResult:
        return TextResult(text="hi", stop_reason=StopReason.END_TURN, usage=USAGE)


CTX = CallContext(node="draft", run_id="run-1", attempt=2)


async def test_a_successful_call_records_usage_cost_and_its_row_id() -> None:
    store = FakeStore()
    provider = LedgeredProvider(FakeProvider(), store)

    result = await provider.generate_structured(dict, [], 100, CTX)

    assert result.call_id == "row-1"
    (start,) = store.started
    assert (start.run_id, start.node, start.provider, start.simulated) == (
        "run-1",
        "draft",
        "anthropic",
        False,
    )
    finish = store.finished["row-1"]
    assert finish.status is CallStatus.OK and finish.usage == USAGE
    assert finish.cost_usd == Decimal("0.007000")  # 1000 * $2/M + 500 * $10/M


async def test_text_calls_are_recorded_too() -> None:
    store = FakeStore()
    result = await LedgeredProvider(FakeProvider(), store).generate_text([], [], 10, CTX)
    assert result.call_id == "row-1" and store.finished["row-1"].status is CallStatus.OK


@pytest.mark.parametrize(
    ("error", "status"),
    [(TimeoutError(), CallStatus.TIMEOUT), (RuntimeError("boom"), CallStatus.ERROR)],
)
async def test_failed_calls_are_recorded_and_reraised(
    error: BaseException, status: CallStatus
) -> None:
    store = FakeStore()
    with pytest.raises(type(error)):
        await LedgeredProvider(FakeProvider(error), store).generate_structured(dict, [], 1, CTX)
    assert store.finished["row-1"].status is status
    assert store.finished["row-1"].usage is None and store.finished["row-1"].cost_usd is None


async def test_a_cancelled_call_still_lands_its_cancelled_row() -> None:
    store = FakeStore()
    inner = FakeProvider("hang")
    task = asyncio.create_task(LedgeredProvider(inner, store).generate_structured(dict, [], 1, CTX))
    await inner.started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.01)  # the shielded write finishes after the cancellation

    assert store.finished["row-1"].status is CallStatus.CANCELLED


def test_unknown_response_model_has_unknown_cost_not_zero() -> None:
    usage = Usage(response_model="some-future-model", input_tokens=10, output_tokens=10)
    assert cost_usd(usage) is None


def test_mock_model_costs_a_known_zero() -> None:
    usage = Usage(response_model="mock-composer", input_tokens=10, output_tokens=10)
    assert cost_usd(usage) == Decimal("0")


def test_cache_tokens_are_priced_at_their_own_rates() -> None:
    usage = Usage(
        response_model="claude-sonnet-5-5",
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=1_000_000,
        cache_write_tokens=1_000_000,
    )
    assert cost_usd(usage) == Decimal("2.600000")
    assert usage.cache_tokens == 2_000_000
