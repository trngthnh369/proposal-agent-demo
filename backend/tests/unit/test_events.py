"""SSE stream termination (P6): a terminal event committed between two reads is still sent."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from proposal_agent.runs import events
from proposal_agent.runs.events import RunEvent, event_stream


class CommitBetweenReads:
    """Simulates the run committing `completed` (status and event in one transaction) right
    after the stream's first database read, whichever read that is."""

    def __init__(self) -> None:
        self.committed = False
        self.reads = 0

    def _after_read(self) -> None:
        self.reads += 1
        self.committed = True

    async def read_events(self, conn: Any, run_id: str, after_seq: int) -> list[RunEvent]:
        visible = (
            [RunEvent(seq=3, type="completed", payload={})]
            if self.committed and after_seq < 3
            else []
        )
        self._after_read()
        return visible

    async def run_is_terminal(self, conn: Any, run_id: str) -> bool:
        terminal = self.committed
        self._after_read()
        return terminal


class FakePool:
    @asynccontextmanager
    async def connection(self) -> AsyncIterator[object]:
        yield object()


async def test_terminal_event_committed_between_the_two_reads_is_still_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = CommitBetweenReads()
    monkeypatch.setattr(events, "read_events", db.read_events)
    monkeypatch.setattr(events, "run_is_terminal", db.run_is_terminal)

    sent = [
        event
        async for event in event_stream(FakePool(), "run", 2, poll_s=0.001)  # type: ignore[arg-type]
    ]

    assert [(e.id, e.event) for e in sent] == [("3", "completed")]


async def test_stream_of_a_drained_terminal_run_ends_without_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_events(conn: Any, run_id: str, after_seq: int) -> list[RunEvent]:
        return []

    async def terminal(conn: Any, run_id: str) -> bool:
        return True

    monkeypatch.setattr(events, "read_events", no_events)
    monkeypatch.setattr(events, "run_is_terminal", terminal)

    sent = [e async for e in event_stream(FakePool(), "run", 9, poll_s=0.001)]  # type: ignore[arg-type]

    assert sent == []
