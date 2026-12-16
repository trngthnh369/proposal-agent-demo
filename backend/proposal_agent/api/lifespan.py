"""Startup sequence for the api container (P3).

Order, under one Postgres advisory lock held on a long-lived connection:

1. `pg_try_advisory_lock(API_STARTUP_LOCK_KEY)` on a dedicated connection; failing means
   another api instance is running, so this one exits fast (`StartupLockHeld`). A cluster
   that still trusts TCP connections (a pre-P3 volume) is refused (`InsecureDatabaseAuth`).
2. `LocalEmbedder(...)` loads the pinned model from the baked cache dir (CC5: no network) and
   checks its revision; it goes first because the migration sizes the vector column from it.
3. `alembic upgrade head` in a worker thread, with the URL, the model dimension and the
   `mock_svc` password handed over as Alembic attributes (no environment mutation).
4. The LangGraph checkpointer (`AsyncPostgresSaver`, own pool) runs `setup()`, which creates
   or migrates its checkpoint tables; the application pool opens next to it (P4).
5. `cli.seed.seed(...)` upserts the library in one transaction.
6. Only then does readiness turn green. Any failure before that exits the process with
   readiness red, so a fresh volume never serves unseeded data.

The lock is held for the process lifetime: the api is the single executor (CC1). The
connection is stored on `app.state`; closing it at shutdown releases the lock.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import psycopg
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI

from alembic import command
from proposal_agent.cli.pg_seed_backend import PostgresSeedBackend
from proposal_agent.cli.seed import seed
from proposal_agent.config import Settings, get_settings
from proposal_agent.embeddings import Embedder, LocalEmbedder
from proposal_agent.graph.checkpointer import open_checkpointer, open_db_pool

logger = logging.getLogger(__name__)

# Chosen once and pinned; fits a signed BIGINT. The hex spells a tag so `pg_locks` reads show
# what is held.
API_STARTUP_LOCK_KEY = 0x7076614C_61676F72
ALEMBIC_INI_PATH = Path(__file__).resolve().parents[2] / "alembic.ini"


class StartupLockHeld(RuntimeError):
    """Another instance already holds the API startup lock; this process must exit."""


class InsecureDatabaseAuth(RuntimeError):
    """The cluster still trusts TCP connections without a password (a pre-P3 volume)."""


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan: boot the data plane, then yield; release the lock on shutdown."""
    settings = get_settings()
    conninfo = settings.database_url.get_secret_value()
    conn = await psycopg.AsyncConnection.connect(conninfo, autocommit=True)
    stack = AsyncExitStack()
    try:
        await _acquire_startup_lock(conn)
        await _refuse_trust_auth(conn)
        embedder = await asyncio.to_thread(_load_embedder, settings)
        logger.info(
            "embedder loaded: model_id=%s revision=%s dim=%s",
            embedder.model_id,
            embedder.revision,
            embedder.dimension,
        )
        await asyncio.to_thread(run_migrations, settings, embedder.dimension)
        checkpointer = await stack.enter_async_context(open_checkpointer(conninfo))
        await checkpointer.setup()
        db_pool = await stack.enter_async_context(open_db_pool(conninfo))
        async with conn.transaction():
            summary = await seed(backend=PostgresSeedBackend(conn), embedder=embedder)
        logger.info("seed complete: %s", summary)
    except BaseException:
        await stack.aclose()
        await conn.close()
        raise

    app.state.embedder = embedder
    app.state.db_conn = conn
    app.state.checkpointer = checkpointer
    app.state.db_pool = db_pool
    app.state.ready = True
    try:
        yield
    finally:
        app.state.ready = False
        await stack.aclose()
        await conn.close()


async def _acquire_startup_lock(conn: psycopg.AsyncConnection) -> None:
    async with conn.cursor() as cur:
        await cur.execute("SELECT pg_try_advisory_lock(%s);", (API_STARTUP_LOCK_KEY,))
        row = await cur.fetchone()
        if row is None or not row[0]:
            raise StartupLockHeld(
                "another api instance holds the startup advisory lock; this process exits"
            )


async def _refuse_trust_auth(conn: psycopg.AsyncConnection) -> None:
    """Fail startup when pg_hba trusts TCP connections from other hosts (CC4).

    `POSTGRES_HOST_AUTH_METHOD` only applies when a volume is first initialised, so a volume
    created before P3 keeps `trust` and would let any container connect as `postgres`
    without a password while everything else looks healthy.
    """
    try:
        async with conn.cursor() as cur:
            # Loopback rules are reachable only from inside the db container itself.
            await cur.execute(
                "SELECT count(*) FROM pg_hba_file_rules "
                "WHERE auth_method = 'trust' AND type <> 'local' "
                "AND coalesce(address, '') NOT IN ('127.0.0.1', '::1', 'localhost', 'samehost');"
            )
            row = await cur.fetchone()
    except psycopg.errors.InsufficientPrivilege:
        logger.warning("cannot read pg_hba_file_rules; skipping the trust-auth check")
        return
    if row is not None and row[0]:
        raise InsecureDatabaseAuth(
            "the database still trusts TCP connections without a password (a pre-P3 "
            "volume); recreate it once with `docker compose down -v`"
        )


def _load_embedder(settings: Settings) -> Embedder:
    return LocalEmbedder(
        settings.library_embedding_model,
        cache_dir=settings.model_cache_dir,
        expected_revision=settings.library_embedding_revision,
    )


def run_migrations(settings: Settings, embedding_dimension: int) -> None:
    """Run `alembic upgrade head` (sync; callers on the event loop offload it to a thread)."""
    cfg = AlembicConfig(str(ALEMBIC_INI_PATH))
    cfg.attributes["database_url"] = settings.database_url.get_secret_value()
    cfg.attributes["embedding_dimension"] = str(embedding_dimension)
    cfg.attributes["mock_db_password"] = settings.mock_db_password.get_secret_value()
    command.upgrade(cfg, "head")
