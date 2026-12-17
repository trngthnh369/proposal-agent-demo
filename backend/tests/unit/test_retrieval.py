from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg
import pytest

from proposal_agent.domain.schemas import (
    Capability,
    Category,
    RetrievalMode,
    RetrievedLineItem,
)
from proposal_agent.domain.text import canonical_text
from proposal_agent.embeddings import EmbedderError, StubEmbedder
from proposal_agent.retrieval import (
    LEXICAL_TERM_LIMIT,
    MAX_QUERY_CHUNKS,
    QUERY_CHUNK_CHAR_LIMIT,
    ChunkHit,
    ChunkStore,
    ChunkStoreError,
    ChunkStoreUnavailable,
    RetrievalResult,
    RetrievedProposal,
    Retriever,
    RetrieverConfig,
    chunk_brief,
    lexical_query,
    reciprocal_rank_fusion,
)
from proposal_agent.retrieval.pg_store import PostgresChunkStore


@dataclass
class FakeStore(ChunkStore):
    """In-memory ChunkStore for retriever tests.

    Vector search returns proposals in the configured `vector_rank` order with the matching
    cosine; lexical search returns `lexical_rank`.
    """

    vector_rank: list[ChunkHit]
    lexical_rank: list[ChunkHit]
    proposals: dict[str, RetrievedProposal]
    vector_min_cosine: float = 0.30
    raise_on_vector: bool = False
    raise_on_lexical: bool = False

    async def vector_search(
        self,
        query_vectors: Sequence[Sequence[float]],
        *,
        limit: int,
        min_cosine: float,
    ) -> list[ChunkHit]:
        if self.raise_on_vector:
            raise ChunkStoreError("vector store down")
        return [hit for hit in self.vector_rank if hit.score >= min_cosine][:limit]

    async def lexical_search(
        self,
        query_text: str,
        *,
        limit: int,
    ) -> list[ChunkHit]:
        if self.raise_on_lexical:
            raise ChunkStoreError("lexical store down")
        # "match" when any query token appears in the brief; here we trust the caller to pass
        # briefs that match the lexical rank list.
        return self.lexical_rank[:limit]

    async def load_proposals(
        self,
        proposal_ids: Sequence[str],
    ) -> list[RetrievedProposal]:
        return [
            self.proposals[identifier]
            for identifier in proposal_ids
            if identifier in self.proposals
        ]


def _proposal(proposal_id: str) -> RetrievedProposal:
    line = RetrievedLineItem(
        source_proposal_id=proposal_id,
        capability=Capability.DATA_MIGRATION,
        category=Category.MIGRATION,
        description="Data migration",
        hours="30",
        rate="125",
        score=0.9,
    )
    return RetrievedProposal(
        proposal_id=proposal_id,
        client_name=f"{proposal_id} Demo Store",
        industry="toys",
        score=0.0,
        line_items=(line,),
    )


# ----- chunk_brief -----------------------------------------------------------------------


def test_chunk_brief_returns_one_chunk_for_short_text() -> None:
    assert chunk_brief("hello world") == ["hello world"]


def test_chunk_brief_returns_overlapping_chunks_for_long_text() -> None:
    text = ("a" * QUERY_CHUNK_CHAR_LIMIT) + ("b" * 500)
    chunks = chunk_brief(text)
    assert len(chunks) >= 2
    assert all(len(chunk) <= QUERY_CHUNK_CHAR_LIMIT for chunk in chunks)
    # The last chunk must contain the tail so a requirement at the end is covered.
    assert chunks[-1].endswith("b")


def test_chunk_brief_gives_a_short_last_paragraph_its_own_chunk() -> None:
    filler = "Unrelated words about the weather. " * 60
    requirement = "Move the WooCommerce shop to Shopify Plus."
    chunks = chunk_brief(f"{filler}\n\n{requirement}")
    assert chunks[-1] == requirement
    assert all(len(chunk) <= QUERY_CHUNK_CHAR_LIMIT for chunk in chunks)


def test_chunk_brief_bounds_the_chunk_count_for_many_tiny_paragraphs() -> None:
    chunks = chunk_brief("a\n\n" * 6_666)
    assert 1 < len(chunks) <= MAX_QUERY_CHUNKS
    assert all(len(chunk) <= QUERY_CHUNK_CHAR_LIMIT for chunk in chunks)


def test_vector_mode_lexical_hits_never_add_unaccepted_proposals() -> None:
    store = FakeStore(
        vector_rank=[ChunkHit("c1", "L001", 0.80), ChunkHit("c2", "L002", 0.70)],
        lexical_rank=[ChunkHit("c3", "L009", 0.90), ChunkHit("c4", "L002", 0.20)],
        proposals={pid: _proposal(pid) for pid in ("L001", "L002", "L009")},
    )
    retriever = Retriever(
        embedder=StubEmbedder(), chunk_store=store, config=RetrieverConfig(min_cosine=0.66)
    )
    result = _run(retriever.retrieve("Migrate Shopify to BigCommerce"))
    assert result.mode is RetrievalMode.VECTOR
    assert [item.proposal_id for item in result.items] == ["L002", "L001"]


def test_chunk_brief_canonicalises_input() -> None:
    chunks = chunk_brief("\r\n  cafe  ")
    assert chunks == ["cafe"]


# ----- reciprocal_rank_fusion -------------------------------------------------------------


def test_reciprocal_rank_fusion_prefers_items_appearing_in_both_lists() -> None:
    vector = ["A", "B", "C"]
    lexical = ["B", "A", "D"]
    fused = reciprocal_rank_fusion([vector, lexical])
    ranked = [identifier for identifier, _ in fused]
    assert ranked[:2] == ["A", "B"] or ranked[:2] == ["B", "A"]  # two shared items first
    assert set(ranked[2:]) == {"C", "D"}


def test_reciprocal_rank_fusion_is_stable_under_ties() -> None:
    fused = reciprocal_rank_fusion([["X", "Y"], ["X", "Y"]])
    assert [identifier for identifier, _ in fused] == ["X", "Y"]


# ----- Retriever ---------------------------------------------------------------------------


def _run(coroutine):
    return asyncio.run(coroutine)


def test_retriever_returns_vector_mode_when_a_candidate_passes_threshold() -> None:
    store = FakeStore(
        vector_rank=[
            ChunkHit("c1", "L001", 0.82),
            ChunkHit("c2", "L002", 0.55),
        ],
        lexical_rank=[ChunkHit("c3", "L002", 0.11)],
        proposals={"L001": _proposal("L001"), "L002": _proposal("L002")},
    )
    retriever = Retriever(
        embedder=StubEmbedder(), chunk_store=store, config=RetrieverConfig(min_cosine=0.50)
    )
    result = _run(retriever.retrieve("Migrate Shopify to BigCommerce"))
    assert result.mode is RetrievalMode.VECTOR
    # RRF: L002 is in both lists, so the lexical re-rank lifts it above L001.
    assert [item.proposal_id for item in result.items] == ["L002", "L001"]
    # Each item carries the fused score that ordered it (shown in the UI, P6).
    assert result.items[0].score == pytest.approx(1 / 62 + 1 / 61)  # vector #2, lexical #1
    assert result.items[1].score == pytest.approx(1 / 61)  # vector #1 only


def test_retriever_falls_back_to_lexical_when_embedder_raises() -> None:
    @dataclass
    class FailingEmbedder:
        model_id: str = "stub"
        revision: str = "r1"
        dimension: int = 8

        async def embed_documents(self, texts):
            raise EmbedderError("embed boom")

        async def embed_queries(self, texts):
            raise EmbedderError("embed boom")

    store = FakeStore(
        vector_rank=[],
        lexical_rank=[ChunkHit("c1", "L003", 0.42)],
        proposals={"L003": _proposal("L003")},
    )
    retriever = Retriever(embedder=FailingEmbedder(), chunk_store=store)
    result = _run(retriever.retrieve("anything with a tsquery-safe matching lexeme"))
    assert result.mode is RetrievalMode.LEXICAL_FALLBACK
    assert [item.proposal_id for item in result.items] == ["L003"]


def test_retriever_returns_catalog_baseline_when_no_candidate_matches() -> None:
    store = FakeStore(vector_rank=[], lexical_rank=[], proposals={})
    retriever = Retriever(embedder=StubEmbedder(), chunk_store=store)
    result = _run(retriever.retrieve("completely off-topic request about a cake recipe"))
    assert result.mode is RetrievalMode.CATALOG_BASELINE
    assert result.items == ()


def test_retriever_returns_catalog_baseline_when_no_vector_candidate_passes() -> None:
    # Embedder healthy, vector hit below the threshold: a stray lexical match must not rescue
    # the brief, because an OR query over its words matches almost anything (CC7).
    store = FakeStore(
        vector_rank=[ChunkHit("c1", "L001", 0.10)],
        lexical_rank=[ChunkHit("c2", "L001", 0.5)],
        proposals={"L001": _proposal("L001")},
    )
    retriever = Retriever(
        embedder=StubEmbedder(),
        chunk_store=store,
        config=RetrieverConfig(min_cosine=0.30),
    )
    result = _run(retriever.retrieve("brief"))
    assert result.mode is RetrievalMode.CATALOG_BASELINE
    assert result.items == ()


def test_retriever_returns_catalog_baseline_when_embedder_fails_and_fts_misses() -> None:
    store = FakeStore(
        vector_rank=[ChunkHit("c1", "L001", 0.99)],
        lexical_rank=[],
        proposals={"L001": _proposal("L001")},
        raise_on_vector=True,
    )
    retriever = Retriever(embedder=StubEmbedder(), chunk_store=store)
    result = _run(retriever.retrieve("brief"))
    assert result.mode is RetrievalMode.CATALOG_BASELINE
    assert "no lexical match" in (result.reason or "")


class UnreachableStore(FakeStore):
    """A store whose database cannot be reached at all (no pooled connection)."""

    async def vector_search(
        self, query_vectors: Sequence[Sequence[float]], *, limit: int, min_cosine: float
    ) -> list[ChunkHit]:
        raise ChunkStoreUnavailable("PoolTimeout")


def test_retriever_never_degrades_when_the_store_is_unreachable() -> None:
    store = UnreachableStore(
        vector_rank=[], lexical_rank=[ChunkHit("c1", "L001", 0.5)], proposals={}
    )
    retriever = Retriever(embedder=StubEmbedder(), chunk_store=store)
    with pytest.raises(ChunkStoreUnavailable):
        _run(retriever.retrieve("brief about a storefront"))


class _DroppedConnection:
    """A psycopg connection stand-in whose server went away mid-query."""

    def cursor(self, **kwargs: object) -> _DroppedConnection:
        return self

    async def __aenter__(self) -> _DroppedConnection:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, *args: object) -> None:
        raise psycopg.OperationalError("server closed the connection unexpectedly")


def test_a_connection_lost_mid_query_is_unavailable_not_an_empty_result() -> None:
    store = PostgresChunkStore(_DroppedConnection())  # type: ignore[arg-type]
    with pytest.raises(ChunkStoreUnavailable) as excinfo:
        _run(store.lexical_search("storefront migration", limit=5))
    assert str(excinfo.value) == "OperationalError"  # no driver text


def test_lexical_query_strips_operators_and_joins_words_with_or() -> None:
    query = lexical_query('Shopify & "BigCommerce" | !migrate -SEO <-> stock:* or OR 4000')
    assert query == "shopify or bigcommerce or migrate or seo or stock"


def test_lexical_query_deduplicates_and_caps_terms() -> None:
    words = " ".join(f"word{index}x" for index in range(LEXICAL_TERM_LIMIT + 50))
    terms = lexical_query(f"{words} word0x word0x").split(" or ")
    assert len(terms) == LEXICAL_TERM_LIMIT
    assert len(set(terms)) == LEXICAL_TERM_LIMIT


def test_lexical_query_is_empty_for_text_without_words() -> None:
    assert lexical_query("!!! 123 -- ''") == ""


def test_retriever_respects_force_mode_setting() -> None:
    store = FakeStore(
        vector_rank=[ChunkHit("c1", "L001", 0.99)],
        lexical_rank=[],
        proposals={"L001": _proposal("L001")},
    )
    retriever = Retriever(
        embedder=StubEmbedder(),
        chunk_store=store,
        config=RetrieverConfig(force_mode=RetrievalMode.CATALOG_BASELINE),
    )
    result = _run(retriever.retrieve("brief"))
    assert result.mode is RetrievalMode.CATALOG_BASELINE


def test_retriever_handles_hostile_tsquery_characters_in_brief() -> None:
    # The brief contains `&`, `|`, `!`, `'` and `"`: it must reach the store without raising.
    store = FakeStore(vector_rank=[], lexical_rank=[], proposals={})
    retriever = Retriever(embedder=StubEmbedder(), chunk_store=store)
    result = _run(retriever.retrieve("looking for 'a' & \"b\" | !c"))
    assert result.mode is RetrievalMode.CATALOG_BASELINE


def test_canonical_text_normalises_whitespace_and_nfc() -> None:
    # Combining accent + "e" vs precomposed "e-with-acute" must round-trip equal.
    combining = "café"
    precomposed = "café"
    assert canonical_text(combining) == canonical_text(precomposed)


def test_retrieval_result_is_a_frozen_dataclass() -> None:
    from dataclasses import FrozenInstanceError

    result = RetrievalResult(mode=RetrievalMode.VECTOR, items=())
    with pytest.raises(FrozenInstanceError):
        result.mode = RetrievalMode.CATALOG_BASELINE  # type: ignore[misc]
