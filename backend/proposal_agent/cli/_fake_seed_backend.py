"""In-memory SeedBackend used by `seed --dry-run` and the unit tests.

Non-public (leading underscore) because the shape is a test fixture, not a public contract.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from proposal_agent.cli.seed import (
    ChunkPayload,
    LineItemPayload,
    ProposalPayload,
    SeedBackend,
)
from proposal_agent.domain.schemas import HoursRange


@dataclass
class FakeSeedBackend(SeedBackend):
    proposals: dict[str, ProposalPayload] = field(default_factory=dict)
    chunks: dict[str, tuple[ChunkPayload, tuple[float, ...]]] = field(default_factory=dict)
    line_items: dict[tuple[str, str], LineItemPayload] = field(default_factory=dict)
    hours_ranges: dict[str, HoursRange] = field(default_factory=dict)

    async def existing_vector_keys(self) -> dict[str, tuple[str, str, str]]:
        return {
            chunk_id: (chunk.content_hash, chunk.model_id, chunk.model_revision)
            for chunk_id, (chunk, _vector) in self.chunks.items()
        }

    async def upsert_proposal(self, proposal: ProposalPayload) -> bool:
        current = self.proposals.get(proposal.proposal_id)
        if current and current.payload_hash == proposal.payload_hash:
            return False
        self.proposals[proposal.proposal_id] = proposal
        return True

    async def upsert_chunk(
        self,
        chunk: ChunkPayload,
        embedding: Sequence[float],
    ) -> bool:
        current = self.chunks.get(chunk.chunk_id)
        if (
            current
            and current[0].content_hash == chunk.content_hash
            and current[0].model_id == chunk.model_id
            and current[0].model_revision == chunk.model_revision
        ):
            return False
        self.chunks[chunk.chunk_id] = (chunk, tuple(embedding))
        return True

    async def upsert_line_item(self, line_item: LineItemPayload) -> bool:
        key = (line_item.proposal_id, line_item.line_id)
        current = self.line_items.get(key)
        if current == line_item:
            return False
        self.line_items[key] = line_item
        return True

    async def upsert_hours_range(self, hours_range: HoursRange) -> bool:
        key = hours_range.category.value
        current = self.hours_ranges.get(key)
        if current == hours_range:
            return False
        self.hours_ranges[key] = hours_range
        return True

    async def delete_stale(
        self,
        *,
        proposal_ids: set[str],
        chunk_ids: set[str],
        line_item_keys: set[tuple[str, str]],
    ) -> tuple[int, int, int]:
        deleted_p = [pid for pid in self.proposals if pid not in proposal_ids]
        for pid in deleted_p:
            del self.proposals[pid]
        deleted_c = [cid for cid in self.chunks if cid not in chunk_ids]
        for cid in deleted_c:
            del self.chunks[cid]
        deleted_li = [key for key in self.line_items if key not in line_item_keys]
        for key in deleted_li:
            del self.line_items[key]
        return len(deleted_p), len(deleted_c), len(deleted_li)
