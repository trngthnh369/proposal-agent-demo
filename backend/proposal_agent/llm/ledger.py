"""The ledger wrapper: every LLM call writes one `llm_calls` row (ADR-002).

Row lifecycle, one row per SDK invocation:
1. Before the call, a row is inserted and committed with status `interrupted`, so a hard kill
   mid-call leaves an `interrupted` row rather than nothing.
2. After the call it is updated to `ok` (with usage, response model, cost and latency),
   `error`, `timeout` or `cancelled`. The cancelled update runs under `asyncio.shield`, so a
   cancelled run still records its call (ADR-004 consequence).
3. On recovery, an `ok` row whose result never reached the checkpoint is reclassified
   `unapplied` (`mark_unapplied`); its usage and cost are kept.

Attempt identity: every row carries `(run_id, node, attempt)`. The ledger allocates the
attempt as the next number for that (run, node), so a call retried after a crash never
reuses the number of the call it replaces. It is independent of the graph's validate attempt.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from proposal_agent.embeddings import Embedder
from proposal_agent.llm.prices import cost_usd
from proposal_agent.llm.provider import (
    CallContext,
    LLMProvider,
    Message,
    StructuredResult,
    TextResult,
    Usage,
)


class CallStatus(StrEnum):
    INTERRUPTED = "interrupted"
    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    UNAPPLIED = "unapplied"


class CallKind(StrEnum):
    STRUCTURED = "structured"
    TEXT = "text"
    # Local embedding inference (ADR-002: every LLM and embedding call gets a row).
    EMBEDDING = "embedding"


LLM_CALL_KINDS = frozenset({CallKind.STRUCTURED, CallKind.TEXT})


@dataclass(frozen=True)
class LedgerScope:
    """The run and node a call belongs to, for calls whose API carries no `CallContext`."""

    run_id: str
    node: str


# Set by the graph's node wrapper for the duration of a node; the embedder reads it, since
# the retriever API has no call context. Unset (seed, startup) means: not ledgered.
ledger_scope: ContextVar[LedgerScope | None] = ContextVar("ledger_scope", default=None)


@dataclass(frozen=True)
class CallStart:
    run_id: str | None
    node: str
    kind: CallKind
    provider: str
    requested_model: str
    simulated: bool


@dataclass(frozen=True)
class CallFinish:
    status: CallStatus
    latency_ms: int
    usage: Usage | None = None
    cost_usd: Decimal | None = None


class LedgerStore(Protocol):
    async def start(self, call: CallStart) -> tuple[str, int]:
        """Insert and commit an `interrupted` row; return (row id, ledger attempt)."""
        ...

    async def finish(self, call_id: str, result: CallFinish) -> None: ...


class LedgeredProvider:
    """An `LLMProvider` that records every call of the wrapped provider."""

    def __init__(self, inner: LLMProvider, store: LedgerStore) -> None:
        self._inner = inner
        self._store = store

    @property
    def provider_name(self) -> str:
        return self._inner.provider_name

    @property
    def requested_model(self) -> str:
        return self._inner.requested_model

    @property
    def simulated(self) -> bool:
        return self._inner.simulated

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult:
        call_id, started = await self._begin(ctx, CallKind.STRUCTURED)
        try:
            result = await self._inner.generate_structured(schema, messages, max_tokens, ctx)
        except BaseException as exc:
            await self._record_failure(call_id, started, exc)
            raise
        await self._record_ok(call_id, started, result.usage)
        return replace(result, call_id=call_id)

    async def generate_text(
        self,
        messages: Sequence[Message],
        stop: Sequence[str],
        max_tokens: int,
        ctx: CallContext,
    ) -> TextResult:
        call_id, started = await self._begin(ctx, CallKind.TEXT)
        try:
            result = await self._inner.generate_text(messages, stop, max_tokens, ctx)
        except BaseException as exc:
            await self._record_failure(call_id, started, exc)
            raise
        await self._record_ok(call_id, started, result.usage)
        return replace(result, call_id=call_id)

    async def _begin(self, ctx: CallContext, kind: CallKind) -> tuple[str, float]:
        call_id, _attempt = await self._store.start(
            CallStart(
                run_id=ctx.run_id,
                node=ctx.node,
                kind=kind,
                provider=self._inner.provider_name,
                requested_model=self._inner.requested_model,
                simulated=self._inner.simulated,
            )
        )
        return call_id, time.perf_counter()

    async def _record_ok(self, call_id: str, started: float, usage: Usage) -> None:
        # Shielded: a deadline cancelling the task during this write must not lose the usage
        # and cost of a call that already succeeded (and was paid for).
        await asyncio.shield(
            self._store.finish(
                call_id,
                CallFinish(
                    status=CallStatus.OK,
                    latency_ms=_elapsed_ms(started),
                    usage=usage,
                    cost_usd=cost_usd(usage),
                ),
            )
        )

    async def _record_failure(self, call_id: str, started: float, exc: BaseException) -> None:
        await _record_failure(self._store, call_id, started, exc)


class LedgeredEmbedder:
    """An `Embedder` that records one `embedding` row per call made inside a graph node.

    Local inference has a known zero cost; token counts are not reported by the model, so
    they stay NULL. Calls outside a node (`ledger_scope` unset, for example the seed) pass
    through unrecorded.
    """

    def __init__(self, inner: Embedder, store: LedgerStore) -> None:
        self._inner = inner
        self._store = store

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    @property
    def revision(self) -> str:
        return self._inner.revision

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._recorded(self._inner.embed_documents, texts)

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._recorded(self._inner.embed_queries, texts)

    async def _recorded(
        self,
        call: Callable[[Sequence[str]], Awaitable[list[list[float]]]],
        texts: Sequence[str],
    ) -> list[list[float]]:
        scope = ledger_scope.get()
        if scope is None:
            return await call(texts)
        call_id, _attempt = await self._store.start(
            CallStart(
                run_id=scope.run_id,
                node=scope.node,
                kind=CallKind.EMBEDDING,
                provider="local",
                requested_model=self._inner.model_id,
                simulated=False,
            )
        )
        started = time.perf_counter()
        try:
            vectors = await call(texts)
        except BaseException as exc:
            await _record_failure(self._store, call_id, started, exc)
            raise
        await asyncio.shield(
            self._store.finish(
                call_id,
                CallFinish(
                    status=CallStatus.OK, latency_ms=_elapsed_ms(started), cost_usd=Decimal(0)
                ),
            )
        )
        return vectors


async def _record_failure(
    store: LedgerStore, call_id: str, started: float, exc: BaseException
) -> None:
    if isinstance(exc, asyncio.CancelledError):
        status = CallStatus.CANCELLED
    elif isinstance(exc, TimeoutError):
        status = CallStatus.TIMEOUT
    else:
        status = CallStatus.ERROR
    finish = store.finish(call_id, CallFinish(status=status, latency_ms=_elapsed_ms(started)))
    if status is CallStatus.CANCELLED:
        # The task is being cancelled; shield the write so the row still lands.
        await asyncio.shield(finish)
    else:
        await finish


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


class PgLedgerStore:
    """`LedgerStore` on Postgres. Each write commits on its own (autocommit pool)."""

    def __init__(self, pool: AsyncConnectionPool[AsyncConnection]) -> None:
        self._pool = pool

    async def start(self, call: CallStart) -> tuple[str, int]:
        async with self._pool.connection() as conn, conn.transaction():
            # Serialise attempt allocation per run (a run executes one node at a time, the
            # lock only guards against a misbehaving caller).
            if call.run_id is not None:
                await conn.execute("SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (call.run_id,))
            cur = await conn.execute(
                """
                INSERT INTO llm_calls
                    (run_id, node, kind, provider, requested_model, simulated, attempt, status)
                SELECT %(run_id)s, %(node)s, %(kind)s, %(provider)s, %(model)s, %(simulated)s,
                       coalesce(max(attempt), 0) + 1, %(status)s
                FROM llm_calls
                WHERE run_id IS NOT DISTINCT FROM %(run_id)s AND node = %(node)s
                RETURNING id, attempt
                """,
                {
                    "run_id": call.run_id,
                    "node": call.node,
                    "kind": call.kind.value,
                    "provider": call.provider,
                    "model": call.requested_model,
                    "simulated": call.simulated,
                    "status": CallStatus.INTERRUPTED.value,
                },
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - INSERT ... RETURNING always returns a row
            raise RuntimeError("llm_calls insert returned no row")
        return str(row[0]), int(row[1])

    async def finish(self, call_id: str, result: CallFinish) -> None:
        usage = result.usage
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                UPDATE llm_calls SET
                    status = %s, latency_ms = %s, response_model = %s, input_tokens = %s,
                    output_tokens = %s, cache_tokens = %s, cost_usd = %s
                WHERE id = %s
                """,
                (
                    result.status.value,
                    result.latency_ms,
                    usage.response_model if usage else None,
                    usage.input_tokens if usage else None,
                    usage.output_tokens if usage else None,
                    usage.cache_tokens if usage else None,
                    result.cost_usd,
                    call_id,
                ),
            )


async def mark_unapplied(
    conn: AsyncConnection, run_id: str, node: str, applied_ids: Sequence[str]
) -> int:
    """Reclassify `ok` rows of one node whose result never reached the checkpoint (recovery).

    `applied_ids` are the ledger row ids the checkpoint state records as applied for `node`
    (`applied_llm_calls` for `draft`). Scoped by node so a node that records its applied calls
    differently is never swept. Usage and cost stay on the row. Returns the rows reclassified.
    """
    cur = await conn.execute(
        "UPDATE llm_calls SET status = %s "
        "WHERE run_id = %s AND node = %s AND status = %s AND NOT (id::text = ANY(%s))",
        (CallStatus.UNAPPLIED.value, run_id, node, CallStatus.OK.value, list(applied_ids)),
    )
    return cur.rowcount
