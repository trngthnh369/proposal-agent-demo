"""Windows host check: async psycopg and the event loop type.

On Windows the default asyncio loop is the ProactorEventLoop, which psycopg's async mode
does not support. The backend must create a SelectorEventLoop when it runs on a Windows
host outside Docker (uvicorn `--loop` setting or `asyncio.run(..., loop_factory=...)`).
"""

from __future__ import annotations

import asyncio
import sys

import psycopg
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only host check")


async def _select_one(dsn: str) -> int:
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cur = await conn.execute("SELECT 1")
        row = await cur.fetchone()
        assert row is not None
        return int(row[0])


def test_async_psycopg_rejects_the_proactor_loop(pg_dsn: str) -> None:
    with pytest.raises(psycopg.InterfaceError, match="ProactorEventLoop"):
        asyncio.run(_select_one(pg_dsn), loop_factory=asyncio.ProactorEventLoop)


def test_async_psycopg_works_on_a_selector_loop(pg_dsn: str) -> None:
    assert asyncio.run(_select_one(pg_dsn), loop_factory=asyncio.SelectorEventLoop) == 1
