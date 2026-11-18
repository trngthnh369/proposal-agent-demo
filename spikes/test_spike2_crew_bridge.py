"""Spike 2: CrewAI in a worker thread, LLM calls bridged to the main event loop.

Proves, against a real Postgres ledger:
- one ledger row per LLM call, and the loop stays responsive while the crew runs;
- a cancel flag set between calls or during a call stops the crew, and nothing from the
  crew is still running (or writes a row) after the worker thread exits; same for a timeout;
- a provider error is raised once, not retried by CrewAI; an empty reply raises;
- `max_iter` bounds a crew that never produces a usable answer;
- the prompt and stop sequence CrewAI sends (the text format the P7 mock must match);
- telemetry is off and no non-local connection is attempted.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

import psycopg
import pytest
from crewai.llms.base_llm import EmptyLLMResponseError
from crewai.telemetry.telemetry import Telemetry

from crew_bridge import BridgeLLM, CrewCancelledError, build_crew

FAST_S = 0.05
SLOW_S = 2.0
TICK_S = 0.01
FINAL_REPLY = "Catalog migration - 24 hours\nCheckout customisation - 16 hours"
REACT_REPLY = "Thought: I need a tool\nAction: search\nAction Input: {}"


class LedgerProvider:
    """Async fake provider: one `llm_calls` row per completed call, written on the main loop."""

    def __init__(
        self,
        conn: psycopg.AsyncConnection,
        run_id: str,
        reply: str = FINAL_REPLY,
        latency_s: float = FAST_S,
        error: Exception | None = None,
    ) -> None:
        self.conn = conn
        self.run_id = run_id
        self.reply = reply
        self.latency_s = latency_s
        self.error = error
        self.calls = 0
        self.in_flight = 0
        self.seen: list[tuple[list[dict[str, str]], list[str]]] = []
        self.call_started = asyncio.Event()
        self.first_call_done = asyncio.Event()
        self._lock = asyncio.Lock()

    async def __call__(self, messages: list[dict[str, str]], stop: list[str]) -> str:
        async with self._lock:
            self.calls += 1
            self.in_flight += 1
            self.seen.append((messages, stop))
            self.call_started.set()
            try:
                await asyncio.sleep(self.latency_s)
                if self.error is not None:
                    raise self.error
                await self.conn.execute(
                    "INSERT INTO llm_calls (run_id, call_no, prompt_chars) VALUES (%s, %s, %s)",
                    (self.run_id, self.calls, sum(len(m["content"]) for m in messages)),
                )
                self.first_call_done.set()
                return self.reply
            finally:
                self.in_flight -= 1


@pytest.fixture
async def ledger(pg_dsn: str):
    conn = await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True)
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS llm_calls ("
        " id bigserial PRIMARY KEY, run_id text NOT NULL, call_no int NOT NULL,"
        " prompt_chars int NOT NULL, created_at timestamptz NOT NULL DEFAULT now())"
    )
    yield conn
    await conn.close()


async def _rows(conn: psycopg.AsyncConnection, run_id: str) -> int:
    cur = await conn.execute("SELECT count(*) FROM llm_calls WHERE run_id = %s", (run_id,))
    row = await cur.fetchone()
    assert row is not None
    return int(row[0])


def _llm(provider: LedgerProvider, cancel: threading.Event | None = None, **kw) -> BridgeLLM:
    return BridgeLLM(
        loop=asyncio.get_running_loop(), provider=provider, cancel=cancel or threading.Event(), **kw
    )


async def _kickoff(llm: BridgeLLM, max_iter: int = 3):
    crew = build_crew(llm, max_iter=max_iter)
    return await asyncio.wait_for(
        asyncio.to_thread(crew.kickoff, inputs={"brief": "Replatform a store."}), timeout=90
    )


async def test_one_ledger_row_per_call_and_the_loop_stays_responsive(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()))
    ticks = 0
    stop_ticking = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop_ticking.is_set():
            ticks += 1
            await asyncio.sleep(TICK_S)

    tick_task = asyncio.create_task(ticker())
    result = await _kickoff(_llm(provider))
    stop_ticking.set()
    await tick_task

    assert "Catalog migration" in str(result)
    assert provider.calls == 2  # one call per task when the agent has no tools
    assert await _rows(ledger, provider.run_id) == provider.calls
    # Two 50 ms calls; a blocked loop would barely tick. Loose floor for Windows timers.
    assert ticks >= 3


async def test_cancel_between_calls_stops_the_crew(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()))
    cancel = threading.Event()
    crew_run = asyncio.create_task(_kickoff(_llm(provider, cancel)))
    await provider.first_call_done.wait()
    cancel.set()

    with pytest.raises(CrewCancelledError):
        await crew_run

    rows_at_exit = await _rows(ledger, provider.run_id)
    await asyncio.sleep(FAST_S * 4)
    assert rows_at_exit == provider.calls == 1
    assert await _rows(ledger, provider.run_id) == rows_at_exit


async def test_cancel_during_a_call_abandons_it_before_the_thread_exits(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()), latency_s=SLOW_S)
    cancel = threading.Event()
    crew_run = asyncio.create_task(_kickoff(_llm(provider, cancel)))
    await provider.call_started.wait()
    started = time.monotonic()
    cancel.set()

    with pytest.raises(CrewCancelledError):
        await crew_run

    assert time.monotonic() - started < SLOW_S / 2  # did not wait for the call to finish
    assert provider.in_flight == 0  # the provider coroutine has settled
    await asyncio.sleep(SLOW_S)
    assert provider.calls == 1
    assert await _rows(ledger, provider.run_id) == 0  # the abandoned call never wrote a row


async def test_a_call_timeout_abandons_the_call_and_is_not_retried(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()), latency_s=SLOW_S)

    with pytest.raises(TimeoutError):
        await _kickoff(_llm(provider, timeout_s=0.2))

    assert provider.in_flight == 0
    await asyncio.sleep(SLOW_S)
    assert provider.calls == 1
    assert await _rows(ledger, provider.run_id) == 0


async def test_a_provider_error_is_raised_once_not_retried(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()), error=RuntimeError("provider down"))

    with pytest.raises(RuntimeError, match="provider down"):
        await _kickoff(_llm(provider))

    assert provider.calls == 1


async def test_an_empty_reply_raises(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()), reply="")

    with pytest.raises(EmptyLLMResponseError):
        await _kickoff(_llm(provider))


async def test_max_iter_bounds_a_crew_that_never_answers(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    max_iter = 3
    provider = LedgerProvider(ledger, str(uuid.uuid4()), reply=REACT_REPLY)

    await _kickoff(_llm(provider), max_iter=max_iter)

    # Observed with crewai 1.15: max_iter attempts plus one forced final answer per task.
    assert 2 < provider.calls <= 2 * (max_iter + 1)
    assert await _rows(ledger, provider.run_id) == provider.calls


async def test_prompt_format_and_stop_sequence_sent_by_crewai(
    ledger: psycopg.AsyncConnection, no_network: list[str]
) -> None:
    provider = LedgerProvider(ledger, str(uuid.uuid4()))

    result = await _kickoff(_llm(provider))

    messages, stop = provider.seen[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[0]["content"].startswith("You are Estimator.")
    assert messages[1]["content"].rstrip().endswith("Provide your complete response:")
    assert stop == ["\nObservation:"]
    # A plain text reply, without ReAct markers, is taken as the final answer.
    assert str(result) == FINAL_REPLY


def test_crewai_telemetry_is_disabled() -> None:
    assert Telemetry._is_telemetry_disabled()
