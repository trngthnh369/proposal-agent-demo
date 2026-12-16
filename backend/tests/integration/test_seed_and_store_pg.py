"""Seed diffing and the Postgres chunk store on a real pgvector (stub embedder, no model)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import psycopg
import pytest
from support.data_files import LIBRARY_DIR
from support.pg import ScratchDb

from proposal_agent.cli.pg_seed_backend import PostgresSeedBackend
from proposal_agent.cli.seed import SeedSummary, seed
from proposal_agent.domain.schemas import RetrievalMode
from proposal_agent.embeddings import EmbedderError, StubEmbedder
from proposal_agent.retrieval import Retriever, RetrieverConfig
from proposal_agent.retrieval.pg_store import PostgresChunkStore

DIM = 16
STUB = StubEmbedder(dimension=DIM)


async def _seed(
    conn: psycopg.AsyncConnection, library_dir: Path = LIBRARY_DIR, embedder=STUB
) -> SeedSummary:
    async with conn.transaction():
        return await seed(
            backend=PostgresSeedBackend(conn), embedder=embedder, library_dir=library_dir
        )


async def _scalar(conn: psycopg.AsyncConnection, query: str, *params: object) -> object:
    cur = await conn.execute(query, params)
    row = await cur.fetchone()
    assert row is not None
    return row[0]


@pytest.fixture
def migrated(scratch_db: ScratchDb) -> ScratchDb:
    scratch_db.migrate(DIM)
    return scratch_db


@pytest.fixture
def library_copy(tmp_path: Path) -> Path:
    target = tmp_path / "library"
    target.mkdir()
    for path in LIBRARY_DIR.glob("L*.json"):
        shutil.copy(path, target / path.name)
    return target


async def test_seeding_twice_changes_nothing(migrated: ScratchDb, conn) -> None:
    first = await _seed(conn)
    second = await _seed(conn)

    assert first.proposals_upserted == 25 and first.vectors_computed > 0
    assert first.hours_ranges_upserted > 0
    assert second.writes == 0
    assert second.vectors_computed == 0
    assert second.vectors_reused == first.vectors_computed
    # Every chunk carries a vector of the embedder's dimension (Risk 3).
    missing = await _scalar(
        conn,
        "SELECT count(*) FROM library_chunks WHERE embedding IS NULL "
        "OR vector_dims(embedding) <> %s OR dimension <> %s",
        DIM,
        DIM,
    )
    assert missing == 0


async def test_changed_prose_updates_its_chunk_text_and_vector(
    migrated: ScratchDb, conn, library_copy: Path
) -> None:
    await _seed(conn, library_copy)
    before = await _scalar(
        conn, "SELECT embedding::text FROM library_chunks WHERE id = 'L001:summary'"
    )

    path = library_copy / "L001.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["proposal"]["summary"] = "A rewritten summary about a candle seller moving carts."
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    summary = await _seed(conn, library_copy)

    assert summary.vectors_computed == 1
    assert summary.chunks_upserted == 1
    text, after = await (
        await conn.execute(
            "SELECT text, embedding::text FROM library_chunks WHERE id = 'L001:summary'"
        )
    ).fetchone()
    assert text == "A rewritten summary about a candle seller moving carts."
    assert after != before


async def test_a_removed_source_record_is_removed(
    migrated: ScratchDb, conn, library_copy: Path
) -> None:
    await _seed(conn, library_copy)
    (library_copy / "L025.json").unlink()
    summary = await _seed(conn, library_copy)

    assert summary.proposals_deleted == 1
    assert summary.chunks_deleted > 0
    assert summary.line_items_deleted > 0
    for table in ("library_proposals", "library_chunks", "library_line_items"):
        column = "id" if table == "library_proposals" else "proposal_id"
        count = await _scalar(conn, f"SELECT count(*) FROM {table} WHERE {column} = 'L025'")  # noqa: S608
        assert count == 0, table


async def test_a_new_model_identity_recomputes_every_vector(migrated: ScratchDb, conn) -> None:
    first = await _seed(conn)
    upgraded = StubEmbedder(dimension=DIM, revision="r2")
    second = await _seed(conn, embedder=upgraded)

    assert second.vectors_computed == first.vectors_computed
    stale = await _scalar(conn, "SELECT count(*) FROM library_chunks WHERE model_revision <> 'r2'")
    assert stale == 0


async def test_unmanaged_rows_survive_the_seed(migrated: ScratchDb, conn) -> None:
    await conn.execute(
        "INSERT INTO library_proposals (id, client_name, industry, source_platform, "
        "target_platform, sku_count, payload, payload_hash, managed_by) "
        "VALUES ('X001', 'n', 'i', 's', 't', 1, '{}', 'h', 'manual')"
    )
    await _seed(conn)
    assert await _scalar(conn, "SELECT count(*) FROM library_proposals WHERE id = 'X001'") == 1


async def test_a_failed_seed_leaves_nothing_behind(migrated: ScratchDb, conn) -> None:
    class BreaksAfterFirstBatch:
        """Embeds the first proposal, then dies: the seed must roll back as a whole."""

        model_id, revision, dimension = STUB.model_id, STUB.revision, DIM

        def __init__(self) -> None:
            self.calls = 0

        async def embed_documents(self, texts):
            self.calls += 1
            if self.calls > 1:
                raise EmbedderError("model died")
            return await STUB.embed_documents(texts)

        async def embed_queries(self, texts):
            return await STUB.embed_queries(texts)

    with pytest.raises(EmbedderError):
        await _seed(conn, embedder=BreaksAfterFirstBatch())
    assert await _scalar(conn, "SELECT count(*) FROM library_proposals") == 0
    assert await _scalar(conn, "SELECT count(*) FROM library_chunks") == 0


async def test_vector_search_binds_vectors_and_applies_the_threshold(
    migrated: ScratchDb, conn
) -> None:
    await _seed(conn)
    store = PostgresChunkStore(conn)
    text = await _scalar(conn, "SELECT text FROM library_chunks WHERE id = 'L007:summary'")
    [query] = await STUB.embed_queries([str(text)])

    hits = await store.vector_search([query], limit=5, min_cosine=0.99)

    assert [hit.proposal_id for hit in hits] == ["L007"]
    assert hits[0].score == pytest.approx(1.0, abs=1e-5)
    assert await store.vector_search([[-value for value in query]], limit=5, min_cosine=0.99) == []


async def test_lexical_search_matches_a_long_multi_sentence_brief(
    migrated: ScratchDb, conn
) -> None:
    await _seed(conn)
    store = PostgresChunkStore(conn)
    brief = (
        "Hello team. Our cats love tuna and we sell nothing of the sort. "
        "We need to replatform to BigCommerce before spring. Thanks for reading."
    )
    hits = await store.lexical_search(brief, limit=10)
    assert hits, "an OR query must match on the one shared lexeme"


async def test_lexical_search_survives_hostile_text(migrated: ScratchDb, conn) -> None:
    await _seed(conn)
    store = PostgresChunkStore(conn)
    hostile = "'); DROP TABLE runs; -- \"Shopify & | ! <-> :* \\ (( or OR - -migration"
    hits = await store.lexical_search(hostile, limit=10)
    assert hits
    assert await store.lexical_search("!!! ''' 42", limit=10) == []
    assert await _scalar(conn, "SELECT count(*) FROM runs") == 0


async def test_load_proposals_returns_line_items_with_decimal_money(
    migrated: ScratchDb, conn
) -> None:
    await _seed(conn)
    [proposal] = await PostgresChunkStore(conn).load_proposals(["L003"])
    assert proposal.proposal_id == "L003"
    assert proposal.line_items
    assert all(item.rate.as_tuple().exponent == -2 for item in proposal.line_items)


class FailingEmbedder(StubEmbedder):
    async def embed_queries(self, texts):
        raise EmbedderError("inference failed")


async def test_embedder_failure_gives_lexical_fallback_or_catalog_baseline(
    migrated: ScratchDb, conn
) -> None:
    await _seed(conn)
    retriever = Retriever(
        embedder=FailingEmbedder(dimension=DIM),
        chunk_store=PostgresChunkStore(conn),
        config=RetrieverConfig(min_cosine=0.66),
    )

    matched = await retriever.retrieve("Move our WooCommerce shop to Shopify Plus.")
    unmatched = await retriever.retrieve("Zyxx qwop flarn blorpt vintz.")

    assert matched.mode is RetrievalMode.LEXICAL_FALLBACK
    assert matched.items and matched.items[0].line_items
    assert unmatched.mode is RetrievalMode.CATALOG_BASELINE
