"""Postgres pools and the LangGraph checkpointer on the shared database (CC1, ADR-001).

Durability mode: every graph segment runs with `durability="sync"`, so the checkpoint of a
step is written before the next step starts and before `ainvoke` returns. That is what lets
the driver write a status only after the checkpoint it reflects is durable (CC1 ordering).

The saver needs dict rows, autocommit and no prepared statements on its connections, so it
gets its own small pool; application queries use a separate pool with default tuple rows.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final, Literal

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

GRAPH_DURABILITY: Final[Literal["sync"]] = "sync"


@asynccontextmanager
async def open_db_pool(
    conninfo: str, *, max_size: int
) -> AsyncIterator[AsyncConnectionPool[AsyncConnection]]:
    """Application pool: autocommit connections, tuple rows."""
    pool: AsyncConnectionPool[AsyncConnection] = AsyncConnectionPool(
        conninfo, min_size=1, max_size=max_size, kwargs={"autocommit": True}, open=False
    )
    await pool.open(wait=True)
    try:
        yield pool
    finally:
        await pool.close()


@asynccontextmanager
async def open_checkpointer(conninfo: str, *, max_size: int) -> AsyncIterator[AsyncPostgresSaver]:
    """An `AsyncPostgresSaver` on its own pool. Call `setup()` once at startup."""
    kwargs: dict[str, Any] = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
    pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
        conninfo, min_size=1, max_size=max_size, kwargs=kwargs, open=False
    )
    await pool.open(wait=True)
    try:
        yield AsyncPostgresSaver(pool)
    finally:
        await pool.close()
