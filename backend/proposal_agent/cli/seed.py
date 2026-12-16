"""`python -m proposal_agent.cli.seed`: upsert the library into Postgres (P3).

Idempotent: calling `seed()` twice on an unchanged input produces zero writes beyond the
initial hash lookups. Deletes only rows marked `managed_by = 'library_seed'` so other
writers (future phases) are not disturbed.

Logical steps per run:

1. Load the committed library JSON files and the `compute_hours_ranges` hour bands (P2 note).
2. Compute `canonical_text(...)` + `content_hash` for every chunk.
3. For each chunk whose `(content_hash, model_id, model_revision)` is unchanged in the DB,
   reuse the existing vector. For changed or new chunks, embed in batch.
4. Upsert `library_proposals`, `library_chunks`, `library_line_items` and the `hours_ranges`
   snapshot in one transaction; remove managed rows no longer in the source.

The module exposes a `SeedBackend` protocol so unit tests can run the seed against an in-
memory fake without needing Postgres.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from proposal_agent.domain.ranges import compute_hours_ranges
from proposal_agent.domain.schemas import HoursRange, LibraryProposal, LineItem
from proposal_agent.domain.text import canonical_text
from proposal_agent.embeddings import Embedder, StubEmbedder

logger = logging.getLogger(__name__)

DEFAULT_LIBRARY_DIR = Path(__file__).resolve().parents[3] / "data" / "library"


@dataclass(frozen=True)
class ProposalPayload:
    """Serialised library proposal as stored in `library_proposals.payload` (JSONB)."""

    proposal_id: str
    client_name: str
    industry: str
    source_platform: str
    target_platform: str
    sku_count: int
    payload: dict[str, object]
    payload_hash: str


@dataclass(frozen=True)
class ChunkPayload:
    """One row destined for `library_chunks`."""

    chunk_id: str
    proposal_id: str
    kind: str  # 'summary' | 'scope_item' | 'line_item' | 'assumption'
    text: str  # canonical
    content_hash: str
    model_id: str
    model_revision: str
    dimension: int


@dataclass(frozen=True)
class LineItemPayload:
    chunk_id: str  # unused but matches storage; the real primary key is (proposal_id, id).
    proposal_id: str
    line_id: str
    scope_item_id: str
    capability: str
    category: str
    description: str
    hours: Decimal
    rate: Decimal


@dataclass
class SeedSummary:
    """Per-run counts; `vectors_reused` + `vectors_computed` == total chunk count."""

    proposals_upserted: int = 0
    proposals_deleted: int = 0
    chunks_upserted: int = 0
    chunks_deleted: int = 0
    line_items_upserted: int = 0
    line_items_deleted: int = 0
    vectors_computed: int = 0
    vectors_reused: int = 0
    hours_ranges_upserted: int = 0
    writes: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self.writes = (
            self.proposals_upserted
            + self.proposals_deleted
            + self.chunks_upserted
            + self.chunks_deleted
            + self.line_items_upserted
            + self.line_items_deleted
            + self.hours_ranges_upserted
        )


class SeedBackend(Protocol):
    """Backing store the seed talks to. Postgres is one implementation; tests use a fake."""

    async def existing_vector_keys(
        self,
    ) -> dict[str, tuple[str, str, str]]: ...

    """Returns `{chunk_id: (content_hash, model_id, model_revision)}` for every managed chunk."""

    async def upsert_proposal(self, proposal: ProposalPayload) -> bool: ...

    """Returns True when the row changed (insert or payload_hash change)."""

    async def upsert_chunk(
        self,
        chunk: ChunkPayload,
        embedding: Sequence[float],
    ) -> bool: ...

    async def upsert_line_item(self, line_item: LineItemPayload) -> bool: ...

    async def upsert_hours_range(self, hours_range: HoursRange) -> bool: ...

    async def delete_stale(
        self,
        *,
        proposal_ids: set[str],
        chunk_ids: set[str],
        line_item_keys: set[tuple[str, str]],
    ) -> tuple[int, int, int]: ...

    """Delete managed rows not present in these sets. Returns (proposals, chunks, line_items)."""


def _stable_hash(text: str) -> str:
    return hashlib.sha256(canonical_text(text).encode("utf-8")).hexdigest()


def _proposal_payload(entry: LibraryProposal) -> ProposalPayload:
    payload = entry.model_dump(mode="json")
    payload_hash = _stable_hash(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    return ProposalPayload(
        proposal_id=entry.id,
        client_name=entry.client_name,
        industry=entry.industry,
        source_platform=entry.source_platform.value,
        target_platform=entry.target_platform.value,
        sku_count=entry.sku_count,
        payload=payload,
        payload_hash=payload_hash,
    )


def _chunk_texts(entry: LibraryProposal) -> list[tuple[str, str, str]]:
    """Explode one library proposal into (chunk_id, kind, text) tuples.

    One summary chunk, one chunk per scope item (title + description) and one chunk per
    assumption. Line items are stored as their own table rows and are also joined to the
    summary chunk so a terms-only search still returns proposals missing a scope-item match.
    """
    chunks: list[tuple[str, str, str]] = [
        (f"{entry.id}:summary", "summary", entry.proposal.summary),
    ]
    for scope in entry.proposal.scope_items:
        text = f"{scope.title}. {scope.description}"
        chunks.append((f"{entry.id}:scope:{scope.id}", "scope_item", text))
    for index, assumption in enumerate(entry.proposal.assumptions):
        chunks.append((f"{entry.id}:assumption:{index}", "assumption", assumption))
    return chunks


def _line_item_payloads(entry: LibraryProposal) -> list[LineItemPayload]:
    """One LineItemPayload per `library_line_items` row; carries the capability (P2 note)."""
    result: list[LineItemPayload] = []
    for line in entry.proposal.line_items:
        capability = entry.capability_by_scope_item[line.scope_item_id]
        result.append(
            LineItemPayload(
                chunk_id=f"{entry.id}:line:{line.id}",
                proposal_id=entry.id,
                line_id=line.id,
                scope_item_id=line.scope_item_id,
                capability=capability.value,
                category=line.category.value,
                description=line.description,
                hours=line.hours,
                rate=line.rate,
            )
        )
    return result


def _load_library(library_dir: Path) -> list[LibraryProposal]:
    paths = sorted(library_dir.glob("L*.json"))
    if not paths:
        raise FileNotFoundError(f"no library files under {library_dir}")
    return [LibraryProposal.model_validate_json(path.read_bytes()) for path in paths]


async def seed(
    *,
    backend: SeedBackend,
    embedder: Embedder,
    library_dir: Path = DEFAULT_LIBRARY_DIR,
) -> SeedSummary:
    """Upsert the committed library into the backend; returns a per-run summary.

    The seed is **the** writer of `managed_by = 'library_seed'` rows: removing a source row
    removes the matching DB row on the next run (success criterion).
    """
    summary = SeedSummary()
    library = _load_library(library_dir)
    existing_keys = await backend.existing_vector_keys()

    kept_proposal_ids: set[str] = set()
    kept_chunk_ids: set[str] = set()
    kept_line_item_keys: set[tuple[str, str]] = set()

    model_id = embedder.model_id
    model_revision = embedder.revision
    dimension = embedder.dimension

    for entry in library:
        kept_proposal_ids.add(entry.id)
        proposal_payload = _proposal_payload(entry)
        if await backend.upsert_proposal(proposal_payload):
            summary.proposals_upserted += 1

        chunk_rows = _chunk_texts(entry)
        to_embed: list[ChunkPayload] = []
        reuse_rows: list[ChunkPayload] = []
        for chunk_id, kind, raw_text in chunk_rows:
            kept_chunk_ids.add(chunk_id)
            text = canonical_text(raw_text)
            content_hash = _stable_hash(text)
            payload = ChunkPayload(
                chunk_id=chunk_id,
                proposal_id=entry.id,
                kind=kind,
                text=text,
                content_hash=content_hash,
                model_id=model_id,
                model_revision=model_revision,
                dimension=dimension,
            )
            existing = existing_keys.get(chunk_id)
            if existing == (content_hash, model_id, model_revision):
                reuse_rows.append(payload)
            else:
                to_embed.append(payload)

        if to_embed:
            vectors = await embedder.embed_documents([chunk.text for chunk in to_embed])
            summary.vectors_computed += len(vectors)
        else:
            vectors = []

        for chunk, vector in zip(to_embed, vectors, strict=True):
            if await backend.upsert_chunk(chunk, vector):
                summary.chunks_upserted += 1
        # Reused chunks need nothing stored; their vectors are already correct.
        summary.vectors_reused += len(reuse_rows)

        for line_payload in _line_item_payloads(entry):
            kept_line_item_keys.add((line_payload.proposal_id, line_payload.line_id))
            if await backend.upsert_line_item(line_payload):
                summary.line_items_upserted += 1

    # P2 obligation: compute_hours_ranges from the library's line items and store.
    all_line_items: list[LineItem] = [
        line for entry in library for line in entry.proposal.line_items
    ]
    for hours_range in compute_hours_ranges(all_line_items).values():
        if await backend.upsert_hours_range(hours_range):
            summary.hours_ranges_upserted += 1

    deleted_p, deleted_c, deleted_li = await backend.delete_stale(
        proposal_ids=kept_proposal_ids,
        chunk_ids=kept_chunk_ids,
        line_item_keys=kept_line_item_keys,
    )
    summary.proposals_deleted = deleted_p
    summary.chunks_deleted = deleted_c
    summary.line_items_deleted = deleted_li
    summary.__post_init__()
    return summary


# ------------------------------------------------------------------------------------------
# CLI entry point. Used by the api container's startup script and for manual runs.
# ------------------------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Seed the library into Postgres (P3).")
    parser.add_argument("--library-dir", type=Path, default=DEFAULT_LIBRARY_DIR)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run against a StubEmbedder and a fake backend; do not touch Postgres",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.dry_run:
        from proposal_agent.cli._fake_seed_backend import FakeSeedBackend

        backend: SeedBackend = FakeSeedBackend()
        embedder: Embedder = StubEmbedder()
        summary = asyncio.run(
            seed(backend=backend, embedder=embedder, library_dir=args.library_dir)
        )
        logger.info("dry-run summary: %s", summary)
        return 0

    # Real Postgres backend is wired in the api container's startup sequence (see
    # `proposal_agent.api.app`). This CLI exists for dry-runs and for the startup script to
    # call the module; a direct DB connection is intentionally the startup code's job so the
    # advisory lock, alembic upgrade and seed share one connection (CC1).
    print(
        "seed: use the api container's startup sequence to seed; this CLI supports --dry-run only",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
