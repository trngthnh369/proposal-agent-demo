"""Postgres-backed ChunkStore (P3).

Implements the `ChunkStore` protocol on top of `library_chunks` + `library_line_items`
using pgvector for cosine similarity and tsvector for FTS.

Unit tests use the in-memory `FakeStore` in `tests/unit/test_retrieval.py`; this module is
covered by `tests/integration/test_seed_and_store_pg.py` against a real pgvector container.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Awaitable, Callable, Sequence
from decimal import Decimal
from typing import TypeVar

import numpy as np
import psycopg
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg.sql import SQL
from psycopg_pool import AsyncConnectionPool

from proposal_agent.domain.schemas import Capability, Category, RetrievedLineItem
from proposal_agent.retrieval import (
    ChunkHit,
    ChunkStore,
    ChunkStoreError,
    ChunkStoreUnavailable,
    RetrievedProposal,
    lexical_query,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _unavailable(exc: psycopg.Error) -> ChunkStoreUnavailable:
    """A lost or refused connection (`OperationalError`, `PoolTimeout` included) is not a
    retrieval result: the retriever must not fall back on it. Driver text stays in the log."""
    logger.warning("chunk store: database unavailable: %s", exc)
    return ChunkStoreUnavailable(type(exc).__name__)


class PostgresChunkStore(ChunkStore):
    """Reads chunks and library line items from the application Postgres database."""

    def __init__(self, conn: psycopg.AsyncConnection, *, vector_registered: bool = False) -> None:
        self._conn = conn
        self._vector_registered = vector_registered

    @property
    def vector_registered(self) -> bool:
        """Whether pgvector's dumpers are registered on this store's connection."""
        return self._vector_registered

    async def _ensure_vector_type(self) -> None:
        """Register pgvector's dumpers once per connection; numpy arrays then bind as `vector`."""
        if not self._vector_registered:
            await register_vector_async(self._conn)
            self._vector_registered = True

    async def vector_search(
        self,
        query_vectors: Sequence[Sequence[float]],
        *,
        limit: int,
        min_cosine: float,
    ) -> list[ChunkHit]:
        """Return the best accepted chunk hit per proposal across every query chunk.

        pgvector's `<=>` operator returns cosine DISTANCE (1 - similarity). The SQL computes
        `1 - distance` and keeps rows at or above the threshold (acceptance before fusion);
        the best score per parent proposal across the query chunks wins (long briefs, CC7).
        Ranking is exact: no ANN index on a 25-proposal corpus.
        """
        if not query_vectors:
            return []
        hits: dict[str, ChunkHit] = {}
        try:
            await self._ensure_vector_type()
            async with self._conn.cursor(row_factory=dict_row) as cur:
                for vector in query_vectors:
                    # A plain list would bind as float8[], for which `<=>` does not exist.
                    query = np.asarray(vector, dtype=np.float32)
                    await cur.execute(
                        SQL(
                            """
                            SELECT c.id AS chunk_id,
                                   c.proposal_id,
                                   1 - (c.embedding <=> %(q)s) AS cosine
                            FROM library_chunks c
                            WHERE c.embedding IS NOT NULL
                              AND 1 - (c.embedding <=> %(q)s) >= %(min_cosine)s
                            ORDER BY c.embedding <=> %(q)s
                            LIMIT %(limit)s;
                            """
                        ),
                        {"q": query, "min_cosine": min_cosine, "limit": limit},
                    )
                    for row in await cur.fetchall():
                        chunk_hit = ChunkHit(
                            chunk_id=row["chunk_id"],
                            proposal_id=row["proposal_id"],
                            score=float(row["cosine"]),
                        )
                        existing = hits.get(chunk_hit.proposal_id)
                        if existing is None or chunk_hit.score > existing.score:
                            hits[chunk_hit.proposal_id] = chunk_hit
        except psycopg.OperationalError as exc:
            raise _unavailable(exc) from exc
        except psycopg.Error as exc:
            raise ChunkStoreError(f"vector search failed: {exc}") from exc
        return sorted(hits.values(), key=lambda hit: -hit.score)[:limit]

    async def lexical_search(
        self,
        query_text: str,
        *,
        limit: int,
    ) -> list[ChunkHit]:
        """FTS: an OR over the brief's words against `library_chunks.text_tsv` (CC6).

        `lexical_query` strips every operator character before `websearch_to_tsquery` sees the
        text, and the value is a bound parameter. A hit needs at least one matching lexeme.
        """
        terms = lexical_query(query_text)
        if not terms:
            return []
        try:
            async with self._conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    SQL(
                        """
                        SELECT c.id AS chunk_id,
                               c.proposal_id,
                               ts_rank_cd(c.text_tsv, query) AS score
                        FROM library_chunks c,
                             websearch_to_tsquery('english', %s) AS query
                        WHERE c.text_tsv @@ query
                        ORDER BY score DESC
                        LIMIT %s;
                        """
                    ),
                    (terms, limit),
                )
                return [
                    ChunkHit(
                        chunk_id=row["chunk_id"],
                        proposal_id=row["proposal_id"],
                        score=float(row["score"]),
                    )
                    for row in await cur.fetchall()
                ]
        except psycopg.OperationalError as exc:
            raise _unavailable(exc) from exc
        except psycopg.Error as exc:
            raise ChunkStoreError(f"lexical search failed: {exc}") from exc

    async def load_proposals(
        self,
        proposal_ids: Sequence[str],
    ) -> list[RetrievedProposal]:
        if not proposal_ids:
            return []
        try:
            async with self._conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    SQL(
                        """
                        SELECT id, client_name, industry
                        FROM library_proposals
                        WHERE id = ANY(%s);
                        """
                    ),
                    (list(proposal_ids),),
                )
                proposals = {row["id"]: row for row in await cur.fetchall()}

                await cur.execute(
                    SQL(
                        """
                        SELECT proposal_id, id, scope_item_id, capability, category,
                               description, hours, rate
                        FROM library_line_items
                        WHERE proposal_id = ANY(%s)
                        ORDER BY proposal_id, id;
                        """
                    ),
                    (list(proposal_ids),),
                )
                lines_by_proposal: dict[str, list[RetrievedLineItem]] = {}
                for row in await cur.fetchall():
                    lines_by_proposal.setdefault(row["proposal_id"], []).append(
                        RetrievedLineItem(
                            source_proposal_id=row["proposal_id"],
                            capability=Capability(row["capability"]),
                            category=Category(row["category"]),
                            description=row["description"],
                            hours=Decimal(str(row["hours"])),
                            rate=Decimal(str(row["rate"])),
                            score=1.0,
                        )
                    )
        except psycopg.OperationalError as exc:
            raise _unavailable(exc) from exc
        except psycopg.Error as exc:
            raise ChunkStoreError(f"load proposals failed: {exc}") from exc

        return [
            RetrievedProposal(
                proposal_id=row["id"],
                client_name=row["client_name"],
                industry=row["industry"],
                score=0.0,
                line_items=tuple(lines_by_proposal.get(row["id"], [])),
            )
            for row in proposals.values()
        ]


class PooledChunkStore(ChunkStore):
    """A `PostgresChunkStore` that borrows a pooled connection for each query only.

    The graph's retrieve node uses this one: the retriever embeds the brief between its
    queries, and the embedding ledger takes a pooled connection of its own, so holding one
    connection across the whole retrieval would nest two acquisitions per running segment.
    """

    def __init__(self, pool: AsyncConnectionPool[psycopg.AsyncConnection]) -> None:
        self._pool = pool
        # Pooled connections already carrying pgvector's dumpers (registered once each).
        self._registered: weakref.WeakSet[psycopg.AsyncConnection] = weakref.WeakSet()

    async def vector_search(
        self,
        query_vectors: Sequence[Sequence[float]],
        *,
        limit: int,
        min_cosine: float,
    ) -> list[ChunkHit]:
        return await self._with_store(
            lambda store: store.vector_search(query_vectors, limit=limit, min_cosine=min_cosine)
        )

    async def lexical_search(self, query_text: str, *, limit: int) -> list[ChunkHit]:
        return await self._with_store(lambda store: store.lexical_search(query_text, limit=limit))

    async def load_proposals(self, proposal_ids: Sequence[str]) -> list[RetrievedProposal]:
        return await self._with_store(lambda store: store.load_proposals(proposal_ids))

    async def _with_store(self, op: Callable[[PostgresChunkStore], Awaitable[_T]]) -> _T:
        # Query errors are already mapped by `PostgresChunkStore`; a psycopg error here comes
        # from taking or returning the connection (`PoolTimeout` included).
        try:
            async with self._pool.connection() as conn:
                store = PostgresChunkStore(conn, vector_registered=conn in self._registered)
                result = await op(store)
                if store.vector_registered:
                    self._registered.add(conn)
                return result
        except ChunkStoreError:
            raise
        except psycopg.Error as exc:
            raise _unavailable(exc) from exc


__all__ = ["PooledChunkStore", "PostgresChunkStore"]
