"""Run event stream (P6 SSE contract).

Events are written by `runs.transitions` only (lifecycle events with their status
transition, progress events through `append_event`), each with a per-run monotonic `seq`
allocated under the run row lock. This module reads them: the SSE endpoint polls
`run_events` for `seq > last id`, so a live stream and a `Last-Event-ID` replay are the same
query and a reconnect never skips or repeats an event.

The stream ends after a terminal event (`completed`, `rejected`, `failed`), or when the run
is terminal and every event has been sent. Other statuses keep it open (a run in
`awaiting_review` or `delivery_failed` continues after a user action); keepalive pings
cover the idle time.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from sse_starlette import ServerSentEvent

from proposal_agent.runs.transitions import TERMINAL_STATUSES, EventType

TERMINAL_EVENTS = frozenset({EventType.COMPLETED, EventType.REJECTED, EventType.FAILED})
EVENT_BATCH = 500


@dataclass(frozen=True)
class RunEvent:
    seq: int
    type: str
    payload: dict[str, Any]


async def read_events(
    conn: AsyncConnection, run_id: str, after_seq: int, limit: int = EVENT_BATCH
) -> list[RunEvent]:
    cur = await conn.execute(
        "SELECT seq, type, payload FROM run_events WHERE run_id = %s AND seq > %s "
        "ORDER BY seq LIMIT %s",
        (run_id, after_seq, limit),
    )
    return [RunEvent(int(r[0]), str(r[1]), dict(r[2])) for r in await cur.fetchall()]


async def run_is_terminal(conn: AsyncConnection, run_id: str) -> bool:
    cur = await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))
    row = await cur.fetchone()
    return row is None or row[0] in {s.value for s in TERMINAL_STATUSES}


async def event_stream(
    pool: AsyncConnectionPool[AsyncConnection],
    run_id: str,
    after_seq: int,
    *,
    poll_s: float,
) -> AsyncIterator[ServerSentEvent]:
    """Yield the run's events after `after_seq`, then follow new ones until terminal.

    A client disconnect cancels this generator (sse-starlette listens for it), which ends
    the polling at the next await.
    """
    last = after_seq
    while True:
        async with pool.connection() as conn:
            # Status first, events second: a terminal status and its event commit together, so
            # a run seen terminal here has its terminal event visible to the read below.
            # (Reading events first could miss an event committed between the two reads.)
            terminal_run = await run_is_terminal(conn, run_id)
            batch = await read_events(conn, run_id, last)
        terminal_run = terminal_run and not batch
        for event in batch:
            last = event.seq
            yield ServerSentEvent(
                data=json.dumps(event.payload, separators=(",", ":")),
                event=event.type,
                id=str(event.seq),
            )
            if event.type in TERMINAL_EVENTS:
                return
        if terminal_run:
            return
        if not batch:
            await asyncio.sleep(poll_s)
