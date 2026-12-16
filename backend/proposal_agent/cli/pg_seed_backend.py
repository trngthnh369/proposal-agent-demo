"""Postgres-backed SeedBackend (P3).

Uses psycopg 3 async; pgvector's async adapter binds numpy float32 arrays as `vector`. The
startup lifespan runs the whole seed inside one transaction on the connection that holds the
advisory lock, so a failed seed leaves the previous library intact.

Covered by `tests/integration/test_seed_and_store_pg.py`; unit tests use `FakeSeedBackend`.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import numpy as np
import psycopg
from pgvector.psycopg import register_vector_async
from psycopg.sql import SQL
from psycopg.types.json import Json

from proposal_agent.cli.seed import ChunkPayload, LineItemPayload, ProposalPayload, SeedBackend
from proposal_agent.domain.schemas import HoursRange

logger = logging.getLogger(__name__)


class PostgresSeedBackend(SeedBackend):
    def __init__(self, conn: psycopg.AsyncConnection) -> None:
        self._conn = conn
        self._vector_registered = False

    async def _ensure_vector_type(self) -> None:
        if not self._vector_registered:
            await register_vector_async(self._conn)
            self._vector_registered = True

    async def existing_vector_keys(self) -> dict[str, tuple[str, str, str]]:
        async with self._conn.cursor() as cur:
            await cur.execute(
                SQL(
                    "SELECT id, content_hash, model_id, model_revision FROM library_chunks "
                    "WHERE managed_by = %s;"
                ),
                ("library_seed",),
            )
            return {row[0]: (row[1], row[2], row[3]) for row in await cur.fetchall()}

    async def upsert_proposal(self, proposal: ProposalPayload) -> bool:
        async with self._conn.cursor() as cur:
            await cur.execute(
                SQL(
                    """
                    INSERT INTO library_proposals (
                        id, client_name, industry, source_platform, target_platform,
                        sku_count, payload, payload_hash, managed_by, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, now())
                    ON CONFLICT (id) DO UPDATE SET
                        client_name     = EXCLUDED.client_name,
                        industry        = EXCLUDED.industry,
                        source_platform = EXCLUDED.source_platform,
                        target_platform = EXCLUDED.target_platform,
                        sku_count       = EXCLUDED.sku_count,
                        payload         = EXCLUDED.payload,
                        payload_hash    = EXCLUDED.payload_hash,
                        updated_at      = now()
                    WHERE library_proposals.payload_hash IS DISTINCT FROM EXCLUDED.payload_hash
                    RETURNING id;
                    """
                ),
                (
                    proposal.proposal_id,
                    proposal.client_name,
                    proposal.industry,
                    proposal.source_platform,
                    proposal.target_platform,
                    proposal.sku_count,
                    Json(proposal.payload),
                    proposal.payload_hash,
                    "library_seed",
                ),
            )
            return (await cur.fetchone()) is not None

    async def upsert_chunk(self, chunk: ChunkPayload, embedding: Sequence[float]) -> bool:
        await self._ensure_vector_type()
        async with self._conn.cursor() as cur:
            await cur.execute(
                SQL(
                    """
                    INSERT INTO library_chunks (
                        id, proposal_id, kind, text, content_hash,
                        embedding, dimension, model_id, model_revision, managed_by, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (id) DO UPDATE SET
                        proposal_id    = EXCLUDED.proposal_id,
                        kind           = EXCLUDED.kind,
                        text           = EXCLUDED.text,
                        content_hash   = EXCLUDED.content_hash,
                        embedding      = EXCLUDED.embedding,
                        dimension      = EXCLUDED.dimension,
                        model_id       = EXCLUDED.model_id,
                        model_revision = EXCLUDED.model_revision,
                        updated_at     = now()
                    WHERE library_chunks.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                       OR library_chunks.model_id IS DISTINCT FROM EXCLUDED.model_id
                       OR library_chunks.model_revision IS DISTINCT FROM EXCLUDED.model_revision
                    RETURNING id;
                    """
                ),
                (
                    chunk.chunk_id,
                    chunk.proposal_id,
                    chunk.kind,
                    chunk.text,
                    chunk.content_hash,
                    np.asarray(embedding, dtype=np.float32),
                    chunk.dimension,
                    chunk.model_id,
                    chunk.model_revision,
                    "library_seed",
                ),
            )
            return (await cur.fetchone()) is not None

    async def upsert_line_item(self, line_item: LineItemPayload) -> bool:
        async with self._conn.cursor() as cur:
            await cur.execute(
                SQL(
                    """
                    INSERT INTO library_line_items (
                        id, proposal_id, scope_item_id, capability, category,
                        description, hours, rate, managed_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (proposal_id, id) DO UPDATE SET
                        scope_item_id = EXCLUDED.scope_item_id,
                        capability    = EXCLUDED.capability,
                        category      = EXCLUDED.category,
                        description   = EXCLUDED.description,
                        hours         = EXCLUDED.hours,
                        rate          = EXCLUDED.rate
                    WHERE library_line_items.description IS DISTINCT FROM EXCLUDED.description
                       OR library_line_items.hours IS DISTINCT FROM EXCLUDED.hours
                       OR library_line_items.rate IS DISTINCT FROM EXCLUDED.rate
                       OR library_line_items.capability IS DISTINCT FROM EXCLUDED.capability
                       OR library_line_items.category IS DISTINCT FROM EXCLUDED.category
                       OR library_line_items.scope_item_id IS DISTINCT FROM EXCLUDED.scope_item_id
                    RETURNING id;
                    """
                ),
                (
                    line_item.line_id,
                    line_item.proposal_id,
                    line_item.scope_item_id,
                    line_item.capability,
                    line_item.category,
                    line_item.description,
                    line_item.hours,
                    line_item.rate,
                    "library_seed",
                ),
            )
            return (await cur.fetchone()) is not None

    async def upsert_hours_range(self, hours_range: HoursRange) -> bool:
        async with self._conn.cursor() as cur:
            await cur.execute(
                SQL(
                    """
                    INSERT INTO hours_ranges (category, p10, p90, managed_by, updated_at)
                    VALUES (%s, %s, %s, %s, now())
                    ON CONFLICT (category) DO UPDATE SET
                        p10 = EXCLUDED.p10,
                        p90 = EXCLUDED.p90,
                        updated_at = now()
                    WHERE hours_ranges.p10 IS DISTINCT FROM EXCLUDED.p10
                       OR hours_ranges.p90 IS DISTINCT FROM EXCLUDED.p90
                    RETURNING category;
                    """
                ),
                (
                    hours_range.category.value,
                    hours_range.p10,
                    hours_range.p90,
                    "library_seed",
                ),
            )
            return (await cur.fetchone()) is not None

    async def delete_stale(
        self,
        *,
        proposal_ids: set[str],
        chunk_ids: set[str],
        line_item_keys: set[tuple[str, str]],
    ) -> tuple[int, int, int]:
        async with self._conn.cursor() as cur:
            # library_chunks.ON DELETE CASCADE on library_proposals would wipe chunks when the
            # proposal row is removed; we delete chunks first anyway so counts are accurate.
            await cur.execute(
                SQL(
                    "DELETE FROM library_chunks WHERE managed_by = %s "
                    "AND NOT (id = ANY(%s::text[])) RETURNING id;"
                ),
                ("library_seed", sorted(chunk_ids)),
            )
            deleted_chunks = len(await cur.fetchall())

            await cur.execute(
                SQL(
                    """
                    DELETE FROM library_line_items li
                    WHERE li.managed_by = %s
                      AND NOT EXISTS (
                          SELECT 1
                          FROM unnest(%s::text[], %s::text[]) AS keep(proposal_id, id)
                          WHERE keep.proposal_id = li.proposal_id AND keep.id = li.id
                      )
                    RETURNING li.id;
                    """
                ),
                (
                    "library_seed",
                    [proposal_id for proposal_id, _ in sorted(line_item_keys)],
                    [line_id for _, line_id in sorted(line_item_keys)],
                ),
            )
            deleted_line_items = len(await cur.fetchall())

            await cur.execute(
                SQL(
                    "DELETE FROM library_proposals WHERE managed_by = %s "
                    "AND NOT (id = ANY(%s::text[])) RETURNING id;"
                ),
                ("library_seed", sorted(proposal_ids)),
            )
            deleted_proposals = len(await cur.fetchall())
        return deleted_proposals, deleted_chunks, deleted_line_items


__all__ = ["PostgresSeedBackend"]
