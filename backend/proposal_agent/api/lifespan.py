"""Startup sequence for the api container (P3, P4, P6).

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
6. P6 runtime: the provider (mock in mock mode), the delivery clients, the graph, the driver,
   the executor and the review service; then the reconciler classifies every nonterminal run
   (CC1 recovery table) and writes what it can synchronously, and the executor receives the
   segments to run. They start in the background: recovered delivery waits for the mock
   service, which compose starts only once this api is healthy.
7. Only then does readiness turn green. Any failure before that exits the process with
   readiness red, so a fresh volume never serves unseeded data.

The lock is held for the process lifetime: the api is the single executor (CC1). The
connection is stored on `app.state`; closing it at shutdown releases the lock. Shutdown
first cancels the run tasks without writing any status (the next start recovers them).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
import psycopg
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI

from alembic import command
from proposal_agent.api.runtime import Runtime, RuntimeOverrides
from proposal_agent.cli.pg_seed_backend import PostgresSeedBackend
from proposal_agent.cli.seed import seed
from proposal_agent.config import AppMode, LlmProvider, Settings, get_settings
from proposal_agent.domain.catalog import CatalogBaselineEstimates
from proposal_agent.embeddings import Embedder, LocalEmbedder
from proposal_agent.graph.barrier import barrier_from_settings
from proposal_agent.graph.build import GraphDeps, build_graph
from proposal_agent.graph.checkpointer import open_checkpointer, open_db_pool
from proposal_agent.graph.drafters.native import NativeDrafter
from proposal_agent.integrations.client import (
    build_delivery,
    delivery_target_ready,
    integration_http,
)
from proposal_agent.llm.anthropic_provider import AnthropicProvider
from proposal_agent.llm.ledger import LedgeredEmbedder, LedgeredProvider, PgLedgerStore
from proposal_agent.llm.mock_provider import MockProvider
from proposal_agent.llm.openai_provider import OpenAIProvider
from proposal_agent.llm.provider import LLMProvider
from proposal_agent.obs.tracing import build_tracer
from proposal_agent.retrieval import Retriever, RetrieverConfig
from proposal_agent.retrieval.pg_store import PooledChunkStore
from proposal_agent.runs.driver import RunDriver
from proposal_agent.runs.reconciler import Reconciler
from proposal_agent.runs.review import CheckpointReviewSource, ReviewService
from proposal_agent.runs.service import RunService

logger = logging.getLogger(__name__)

# Chosen once and pinned; fits a signed BIGINT. The hex spells a tag so `pg_locks` reads show
# what is held.
API_STARTUP_LOCK_KEY = 0x7076614C_61676F72
ALEMBIC_INI_PATH = Path(__file__).resolve().parents[2] / "alembic.ini"


class StartupLockHeld(RuntimeError):
    """Another instance already holds the API startup lock; this process must exit."""


class InsecureDatabaseAuth(RuntimeError):
    """The cluster still trusts TCP connections without a password (a pre-P3 volume)."""


class LiveModeUnavailable(RuntimeError):
    """`APP_MODE=live` has no provider adapter yet (P10); refuse instead of mocking silently."""


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan: boot the data plane, then yield; release the lock on shutdown."""
    overrides: RuntimeOverrides = getattr(app.state, "overrides", None) or RuntimeOverrides()
    settings = overrides.settings or get_settings()
    conninfo = settings.database_url.get_secret_value()
    conn = await psycopg.AsyncConnection.connect(conninfo, autocommit=True)
    stack = AsyncExitStack()
    service: RunService | None = None
    try:
        await _acquire_startup_lock(conn)
        await _refuse_trust_auth(conn)
        embedder: Embedder
        if overrides.embedder is not None:
            embedder = overrides.embedder
        else:
            embedder = await asyncio.to_thread(_load_embedder, settings)
        logger.info(
            "embedder loaded: model_id=%s revision=%s dim=%s",
            embedder.model_id,
            embedder.revision,
            embedder.dimension,
        )
        await asyncio.to_thread(run_migrations, settings, embedder.dimension)
        checkpointer = await stack.enter_async_context(
            open_checkpointer(conninfo, max_size=settings.db_pool_max_size)
        )
        await checkpointer.setup()
        db_pool = await stack.enter_async_context(
            open_db_pool(conninfo, max_size=settings.db_pool_max_size)
        )
        async with conn.transaction():
            summary = await seed(backend=PostgresSeedBackend(conn), embedder=embedder)
        logger.info("seed complete: %s", summary)
        corpus_version = await _corpus_version(conn)

        provider = overrides.provider or build_provider(settings)
        http: httpx.AsyncClient
        if overrides.delivery_http is not None:
            http = overrides.delivery_http
        else:
            http = await stack.enter_async_context(integration_http(settings))
        ledger_store = PgLedgerStore(db_pool)
        ledgered_provider = LedgeredProvider(provider, ledger_store)
        ledgered_embedder = LedgeredEmbedder(embedder, ledger_store)
        retriever_config = RetrieverConfig(
            min_cosine=settings.retrieval_min_cosine,
            max_parent_proposals=settings.retrieval_parent_limit,
            per_mode_candidates=settings.retrieval_candidates_per_mode,
            force_mode=settings.retrieval_force_mode,
        )
        pause = getattr(app.state, "test_pause", None)
        deps = GraphDeps(
            pool=db_pool,
            drafter=NativeDrafter(ledgered_provider, max_tokens=settings.llm_max_tokens),
            retriever=Retriever(
                embedder=ledgered_embedder,
                chunk_store=PooledChunkStore(db_pool),
                config=retriever_config,
                catalog_baseline=CatalogBaselineEstimates(),
            ),
            delivery=build_delivery(settings, http),
            barrier=overrides.barrier or barrier_from_settings(settings),
            pause=pause,
            intake_provider=ledgered_provider if settings.app_mode is AppMode.LIVE else None,
        )
        graph = build_graph(
            deps, checkpointer=checkpointer, testing_enabled=settings.testing_enabled
        )
        tracer = build_tracer(settings)
        driver = RunDriver(graph, db_pool, pause=pause, tracer=tracer)

        async def ready_probe(client: httpx.AsyncClient = http) -> bool:
            return await delivery_target_ready(client)

        service = RunService(db_pool, driver, settings, delivery_ready=ready_probe, pause=pause)
        review = ReviewService(db_pool, CheckpointReviewSource(graph), service)
        report = await Reconciler(db_pool, driver).reconcile()
        service.recover(report.recoveries)
    except BaseException:
        if service is not None:
            await service.aclose()
        await stack.aclose()
        await conn.close()
        raise

    app.state.embedder = embedder
    app.state.db_conn = conn
    app.state.checkpointer = checkpointer
    app.state.db_pool = db_pool
    app.state.runtime = Runtime(
        settings=settings,
        pool=db_pool,
        driver=driver,
        service=service,
        review=review,
        embedder=embedder,
        corpus_version=corpus_version,
        recovery=report,
    )
    app.state.ready = True
    try:
        yield
    finally:
        app.state.ready = False
        try:
            await service.aclose()
            await stack.aclose()
        finally:
            # Always release the advisory lock, even if a pool fails to close.
            await conn.close()


def build_provider(settings: Settings) -> LLMProvider:
    if settings.app_mode is AppMode.MOCK:
        return MockProvider()
    if settings.llm_provider is LlmProvider.ANTHROPIC:
        key = settings.anthropic_api_key
        if key is None or not key.get_secret_value():
            raise LiveModeUnavailable("APP_MODE=live with LLM_PROVIDER=anthropic needs a key")
        return AnthropicProvider(
            api_key=key.get_secret_value(),
            model=settings.llm_model,
            effort=settings.anthropic_effort,
        )
    if settings.llm_provider is LlmProvider.OPENAI:
        key = settings.openai_api_key
        if key is None or not key.get_secret_value():
            raise LiveModeUnavailable("APP_MODE=live with LLM_PROVIDER=openai needs a key")
        return OpenAIProvider(api_key=key.get_secret_value(), model=settings.llm_model)
    raise LiveModeUnavailable(f"unsupported LLM_PROVIDER: {settings.llm_provider}")


async def _corpus_version(conn: psycopg.AsyncConnection) -> str:
    """sha256 over the seeded library's ids and content hashes (GET /api/meta)."""
    cur = await conn.execute("SELECT id, payload_hash FROM library_proposals ORDER BY id")
    digest = hashlib.sha256()
    for row in await cur.fetchall():
        digest.update(f"{row[0]}:{row[1]}\n".encode())
    return digest.hexdigest()[:16]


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
