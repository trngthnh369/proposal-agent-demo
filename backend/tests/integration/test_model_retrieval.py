"""P3 success criteria with the real pinned model: the api startup path, then retrieval modes.

Needs `INTEGRATION_DB_HOST` and `MODEL_CACHE_DIR` (see conftest.py).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from support.data_files import REPO_ROOT, SAMPLE_BRIEFS
from support.pg import ScratchDb

from proposal_agent.api.lifespan import StartupLockHeld, lifespan
from proposal_agent.config import get_settings
from proposal_agent.domain.schemas import RetrievalMode
from proposal_agent.embeddings import LocalEmbedder
from proposal_agent.retrieval import Retriever, RetrieverConfig
from proposal_agent.retrieval.pg_store import PostgresChunkStore

pytestmark = pytest.mark.model

PROBES = {
    path.stem: json.loads(path.read_text(encoding="utf-8"))["text"]
    for path in sorted((REPO_ROOT / "data" / "briefs" / "probes").glob("*.json"))
}
FILLER = (
    "Tomorrow will be windy along the coast with light rain in the afternoon and clearing "
    "skies by evening. "
)


@asynccontextmanager
async def booted(
    scratch_db: ScratchDb, local_embedder: LocalEmbedder, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[FastAPI]:
    """Run the real api lifespan; `local_embedder` guarantees MODEL_CACHE_DIR holds the pin."""
    monkeypatch.setenv("DB_HOST", scratch_db.host)
    monkeypatch.setenv("DB_PORT", str(scratch_db.port))
    monkeypatch.setenv("DB_NAME", scratch_db.name)
    # Since P6 the lifespan builds the delivery clients, which need the service credential
    # (compose sets it); nothing is delivered in these tests.
    monkeypatch.setenv("MOCK_SERVICE_TOKEN", "integration-credential")
    get_settings.cache_clear()
    app = FastAPI()
    try:
        async with lifespan(app):
            yield app
    finally:
        get_settings.cache_clear()


async def test_startup_migrates_seeds_and_holds_the_lock(
    scratch_db: ScratchDb, local_embedder: LocalEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with booted(scratch_db, local_embedder, monkeypatch) as app:
        assert app.state.ready is True
        conn = app.state.db_conn
        cur = await conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE vector_dims(embedding) = %s "
            "AND model_revision = %s) FROM library_chunks",
            (local_embedder.dimension, local_embedder.revision),
        )
        total, good = await cur.fetchone()
        assert total > 0 and good == total

        with pytest.raises(StartupLockHeld):
            async with lifespan(FastAPI()):
                pass


async def test_retrieval_modes_with_the_real_model(
    scratch_db: ScratchDb, local_embedder: LocalEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with booted(scratch_db, local_embedder, monkeypatch) as app:
        store = PostgresChunkStore(app.state.db_conn)
        retriever = Retriever(
            embedder=app.state.embedder,
            chunk_store=store,
            config=RetrieverConfig(min_cosine=get_settings().retrieval_min_cosine),
        )

        for brief in SAMPLE_BRIEFS:
            result = await retriever.retrieve(brief.text)
            assert result.mode is RetrievalMode.VECTOR, brief.id

        # Relevant, but shares no lexeme with the library: only the vector path finds it.
        paraphrase = PROBES["probe-08"]
        assert await store.lexical_search(paraphrase, limit=5) == []
        assert (await retriever.retrieve(paraphrase)).mode is RetrievalMode.VECTOR

        for off_domain in ("probe-06", "probe-07"):
            result = await retriever.retrieve(PROBES[off_domain])
            assert result.mode is RetrievalMode.CATALOG_BASELINE, off_domain

        hostile = "Shopify & \"BigCommerce' | !migration <-> :* (( -- or"
        assert (await retriever.retrieve(hostile)).mode in set(RetrievalMode)

        # 20,000 characters with the requirement only in the last paragraph.
        requirement = PROBES["probe-03"]
        expected = (await retriever.retrieve(requirement)).items[0].proposal_id
        padding = FILLER * ((20_000 - len(requirement) - 2) // len(FILLER))
        long_brief = f"{padding}\n\n{requirement}"
        assert 19_000 < len(long_brief) <= 20_000
        result = await retriever.retrieve(long_brief)
        assert result.mode is RetrievalMode.VECTOR
        assert result.items[0].proposal_id == expected
