"""Hybrid retrieval (CC7, P3). One entry point `Retriever.retrieve(brief)` returns a
`RetrievalResult` with a mode and ranked parent proposals.

The three modes:

- `vector`: the embedder works and at least one vector candidate passes the minimum cosine
  threshold; final ranks come from reciprocal rank fusion with the accepted FTS candidates.
- `lexical_fallback`: the embedder (or the vector search) failed, and FTS matched at least one
  lexeme. Reported in the UI as a labelled mode.
- `catalog_baseline`: no candidate was accepted. With a working embedder that means no vector
  candidate cleared the threshold: an OR query over the brief's lexemes matches stray words
  in almost any brief, so FTS alone never overrides the model's "off-domain" verdict. The
  drafter then uses catalog default estimates.

Acceptance happens BEFORE fusion: a vector candidate counts only at or above the minimum
cosine, an FTS candidate only with a matching lexeme.

The `ChunkStore` protocol lets unit tests inject an in-memory store without a running
Postgres. The Postgres backing is added by `PostgresChunkStore` under this package.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from proposal_agent.domain.schemas import (
    Capability,
    RetrievalMode,
    RetrievedLineItem,
)
from proposal_agent.domain.text import canonical_text
from proposal_agent.embeddings import Embedder, EmbedderError

logger = logging.getLogger(__name__)

# One query chunk is at most this many characters, so long briefs are covered even if the
# critical sentence falls in the last paragraph (Success criterion: 20,000-char brief). The
# limit is well below bge-small's 512-token window, so a chunk never exceeds the model's
# context.
QUERY_CHUNK_CHAR_LIMIT = 1200
QUERY_CHUNK_OVERLAP = 120
# Upper bound on paragraph chunks per brief; each chunk costs one embedding and one query.
MAX_QUERY_CHUNKS = 32
# Reciprocal rank fusion constant (Cormack, Clarke, Buettcher 2009); higher values dampen the
# influence of the top ranks.
RRF_CONSTANT = 60
# Upper bound on distinct lexical query terms; a 20,000-character brief has far fewer unique
# words, so the cap only guards the database against a pathological input.
LEXICAL_TERM_LIMIT = 2048
_WORD_RE = re.compile(r"[^\W_]+")
_PARAGRAPH_BREAK_RE = re.compile(r"\n\s*\n")


class ChunkStoreError(RuntimeError):
    """Raised when the backing store cannot answer a retrieval request."""


class ChunkStoreUnavailable(RuntimeError):
    """The database failed under the store (any `OperationalError`: no or a lost connection,
    a pool timeout, but also a statement timeout or a full disk): not a retrieval result.

    Deliberately not a `ChunkStoreError`: the retriever never degrades to another mode on it,
    because a lexical or catalog draft made during a database blip would look like a real
    answer. It propagates, and the run fails with the error's type as its reason.
    """


@dataclass(frozen=True)
class ChunkHit:
    """One candidate chunk from vector or FTS search, with the parent proposal context."""

    chunk_id: str
    proposal_id: str
    score: float  # higher is better: cosine similarity (vector) or ts_rank (lexical)


@dataclass(frozen=True)
class RetrievedProposal:
    """One parent proposal returned to the drafter, with its line items and a fused score."""

    proposal_id: str
    client_name: str
    industry: str
    score: float
    line_items: tuple[RetrievedLineItem, ...]


@dataclass(frozen=True)
class RetrievalResult:
    mode: RetrievalMode
    items: tuple[RetrievedProposal, ...]
    reason: str | None = None


class ChunkStore(Protocol):
    """Minimal surface the retriever needs from storage."""

    async def vector_search(
        self,
        query_vectors: Sequence[Sequence[float]],
        *,
        limit: int,
        min_cosine: float,
    ) -> list[ChunkHit]: ...

    async def lexical_search(
        self,
        query_text: str,
        *,
        limit: int,
    ) -> list[ChunkHit]: ...

    async def load_proposals(
        self,
        proposal_ids: Sequence[str],
    ) -> list[RetrievedProposal]: ...


def chunk_brief(text: str) -> list[str]:
    """Split a brief into query chunks within `QUERY_CHUNK_CHAR_LIMIT` (CC7, long briefs).

    A brief that fits is one chunk. A longer brief is split on blank lines into paragraphs,
    and only a paragraph that is itself too long is cut into overlapping windows. Paragraph
    boundaries matter: a short requirement embedded together with a screen of unrelated text
    loses most of its similarity, so a requirement in the last paragraph must get a chunk of
    its own. The retriever keeps the best score per candidate across chunks.

    The chunk count is bounded: a brief with more than `MAX_QUERY_CHUNKS` paragraph chunks
    (for example thousands of one-line paragraphs) is windowed as a whole instead, which
    still covers every character with at most about 20 chunks for the 20,000-character cap.
    """
    normalised = canonical_text(text)
    if len(normalised) <= QUERY_CHUNK_CHAR_LIMIT:
        return [normalised] if normalised else []
    chunks: list[str] = []
    for paragraph in _PARAGRAPH_BREAK_RE.split(normalised):
        paragraph = paragraph.strip()
        if paragraph:
            chunks.extend(_windows(paragraph))
    if len(chunks) > MAX_QUERY_CHUNKS:
        return _windows(normalised)
    return chunks


def _windows(text: str) -> list[str]:
    if len(text) <= QUERY_CHUNK_CHAR_LIMIT:
        return [text]
    windows: list[str] = []
    step = QUERY_CHUNK_CHAR_LIMIT - QUERY_CHUNK_OVERLAP
    start = 0
    while True:
        end = start + QUERY_CHUNK_CHAR_LIMIT
        windows.append(text[start:end])
        if end >= len(text):
            return windows
        start += step


def lexical_query(text: str) -> str:
    """Build a `websearch_to_tsquery` input that ORs every word of `text` (CC6).

    Only Unicode letters and digits survive tokenisation, so no tsquery operator, quote or
    negation reaches the parser; the word "or" (an operator in websearch syntax) and pure
    numbers (quantities, not topics) are dropped; words are de-duplicated in first-seen order
    and capped at `LEXICAL_TERM_LIMIT`. An empty string means "no usable term".
    """
    seen: dict[str, None] = {}
    for word in _WORD_RE.findall(canonical_text(text).lower()):
        if word == "or" or word.isdigit() or word in seen:
            continue
        seen[word] = None
        if len(seen) >= LEXICAL_TERM_LIMIT:
            break
    return " or ".join(seen)


def reciprocal_rank_fusion(
    ranked_lists: Iterable[Sequence[str]],
    *,
    k: int = RRF_CONSTANT,
) -> list[tuple[str, float]]:
    """Fuse several ranked ID lists with Reciprocal Rank Fusion.

    Each list is interpreted best-first. The fused score of ID `x` across lists is
    `sum(1 / (k + rank(x, list)))`, where rank is 1-based; items absent from a list contribute
    nothing. Output is sorted by descending score, ties broken by first appearance (stable).
    """
    scores: dict[str, float] = defaultdict(float)
    first_rank: dict[str, int] = {}
    for ranked in ranked_lists:
        for rank_index, identifier in enumerate(ranked, start=1):
            scores[identifier] += 1.0 / (k + rank_index)
            first_rank.setdefault(identifier, rank_index)
    return sorted(scores.items(), key=lambda pair: (-pair[1], first_rank[pair[0]]))


@dataclass
class RetrieverConfig:
    """Tunables, measured in P3 and recorded in ADR-003.

    - `min_cosine` is the minimum cosine similarity a chunk must clear to be accepted; with a
      working embedder and no accepted chunk the mode is `catalog_baseline`.
    - `max_parent_proposals` is the fused list length the drafter sees.
    - `per_mode_candidates` is how wide each search is BEFORE fusion; it should be larger than
      `max_parent_proposals` so fusion has room to re-rank.
    """

    min_cosine: float = 0.66
    max_parent_proposals: int = 5
    per_mode_candidates: int = 25
    force_mode: RetrievalMode | None = None


class CatalogBaseline(Protocol):
    """Shapes catalog default estimates when retrieval finds nothing (CC7).

    P4's drafter owns the real implementation; P3 keeps the seam so the retriever can return
    a non-empty catalog_baseline result when the drafter has one.
    """

    def lines_for(
        self,
        capabilities: Sequence[Capability],
    ) -> Sequence[RetrievedLineItem]: ...


class Retriever:
    """Orchestrates vector + FTS retrieval, acceptance before fusion, and mode selection."""

    def __init__(
        self,
        *,
        embedder: Embedder,
        chunk_store: ChunkStore,
        config: RetrieverConfig | None = None,
        catalog_baseline: CatalogBaseline | None = None,
    ) -> None:
        self._embedder = embedder
        self._store = chunk_store
        self._config = config or RetrieverConfig()
        self._catalog_baseline = catalog_baseline

    @property
    def config(self) -> RetrieverConfig:
        return self._config

    async def retrieve(
        self,
        brief: str,
        *,
        capabilities: Iterable[Capability] = (),
    ) -> RetrievalResult:
        """Retrieve candidate parent proposals for `brief`.

        Runs the intake-derived `capabilities` through to the catalog-baseline fallback, so a
        brief that matches nothing still produces a draft. The acceptance thresholds, chunking
        and fusion are explained at module level.
        """
        force = self._config.force_mode
        if force is RetrievalMode.CATALOG_BASELINE:
            return self._make_catalog_result(capabilities, reason="forced")

        query_chunks = chunk_brief(brief)
        if not query_chunks:
            return self._make_catalog_result(capabilities, reason="empty brief")

        vector_hits: list[ChunkHit] = []
        vector_error: str | None = None
        if force is RetrievalMode.LEXICAL_FALLBACK:
            vector_error = "forced"
        else:
            try:
                query_vectors = await self._embedder.embed_queries(query_chunks)
                vector_hits = await self._store.vector_search(
                    query_vectors,
                    limit=self._config.per_mode_candidates,
                    min_cosine=self._config.min_cosine,
                )
            except (EmbedderError, ChunkStoreError) as exc:
                vector_error = str(exc)
                logger.warning("vector retrieval failed, falling back: %s", exc)
            # Anything else (a database error in the embedding ledger, a bug) propagates and
            # fails the run: only the two documented errors may turn into a fallback mode.

        try:
            lexical_hits = await self._store.lexical_search(
                brief,
                limit=self._config.per_mode_candidates,
            )
        except ChunkStoreError as exc:
            logger.warning("lexical retrieval failed: %s", exc)
            lexical_hits = []

        if force is RetrievalMode.VECTOR or vector_hits:
            mode = RetrievalMode.VECTOR
        elif vector_error is not None and lexical_hits:
            mode = RetrievalMode.LEXICAL_FALLBACK
        elif vector_error is not None:
            return self._make_catalog_result(
                capabilities, reason=f"no lexical match ({vector_error})"
            )
        else:
            return self._make_catalog_result(capabilities, reason="no vector candidate accepted")

        fused = self._fuse(vector_hits, lexical_hits, mode=mode)
        if not fused:
            return self._make_catalog_result(capabilities, reason="fusion empty")

        top = fused[: self._config.max_parent_proposals]
        top_ids = [proposal_id for proposal_id, _ in top]
        proposals = await self._store.load_proposals(top_ids)
        # The store loads proposal content only; the score shown to the reviewer is the
        # fused reciprocal-rank score that ordered them.
        ordered = [
            replace(p, score=dict(top)[p.proposal_id]) for p in _reorder_by(proposals, top_ids)
        ]
        reason_prefix = "forced" if force is not None else "accepted"
        return RetrievalResult(
            mode=mode,
            items=tuple(ordered),
            reason=f"{reason_prefix}: {len(proposals)} proposal(s)",
        )

    def _fuse(
        self,
        vector_hits: Sequence[ChunkHit],
        lexical_hits: Sequence[ChunkHit],
        *,
        mode: RetrievalMode,
    ) -> list[tuple[str, float]]:
        """Collapse chunk hits to parent-proposal ranked lists, de-duplicated, then fused.

        In `vector` mode the lexical list only re-ranks parents the vector search accepted:
        an OR query matches a stray word in most chunks, so it must not add proposals the
        model judged unrelated.
        """
        best_vector = _best_chunk_per_proposal(vector_hits)
        best_lexical = _best_chunk_per_proposal(lexical_hits)
        ranked_vector = _rank_by_score(best_vector)
        ranked_lexical = _rank_by_score(best_lexical)
        if mode is RetrievalMode.VECTOR:
            reranker = [proposal_id for proposal_id in ranked_lexical if proposal_id in best_vector]
            fused = reciprocal_rank_fusion([ranked_vector, reranker])
        else:
            fused = reciprocal_rank_fusion([ranked_lexical])
        return list(fused)

    def _make_catalog_result(
        self,
        capabilities: Iterable[Capability],
        *,
        reason: str,
    ) -> RetrievalResult:
        if self._catalog_baseline is None:
            return RetrievalResult(mode=RetrievalMode.CATALOG_BASELINE, items=(), reason=reason)
        baseline_items = tuple(self._catalog_baseline.lines_for(tuple(capabilities)))
        if not baseline_items:
            return RetrievalResult(mode=RetrievalMode.CATALOG_BASELINE, items=(), reason=reason)
        proposal = RetrievedProposal(
            proposal_id="catalog_baseline",
            client_name="(catalog baseline)",
            industry="(catalog baseline)",
            score=0.0,
            line_items=baseline_items,
        )
        return RetrievalResult(
            mode=RetrievalMode.CATALOG_BASELINE, items=(proposal,), reason=reason
        )


def _best_chunk_per_proposal(hits: Iterable[ChunkHit]) -> dict[str, float]:
    best: dict[str, float] = {}
    for hit in hits:
        current = best.get(hit.proposal_id)
        if current is None or hit.score > current:
            best[hit.proposal_id] = hit.score
    return best


def _rank_by_score(mapping: dict[str, float]) -> list[str]:
    return sorted(mapping, key=lambda proposal_id: -mapping[proposal_id])


def _reorder_by(
    proposals: Sequence[RetrievedProposal],
    order: Sequence[str],
) -> list[RetrievedProposal]:
    by_id = {proposal.proposal_id: proposal for proposal in proposals}
    return [by_id[identifier] for identifier in order if identifier in by_id]


__all__ = [
    "LEXICAL_TERM_LIMIT",
    "MAX_QUERY_CHUNKS",
    "QUERY_CHUNK_CHAR_LIMIT",
    "RRF_CONSTANT",
    "CatalogBaseline",
    "ChunkHit",
    "ChunkStore",
    "ChunkStoreError",
    "ChunkStoreUnavailable",
    "RetrievalResult",
    "RetrievedProposal",
    "Retriever",
    "RetrieverConfig",
    "chunk_brief",
    "lexical_query",
    "reciprocal_rank_fusion",
]
