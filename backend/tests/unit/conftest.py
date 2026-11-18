from __future__ import annotations

import pytest
from support.data_files import LIBRARY_DIR

from proposal_agent.domain.ranges import compute_hours_ranges
from proposal_agent.domain.schemas import (
    Category,
    HoursRange,
    LibraryProposal,
    RetrievedLineItem,
)


@pytest.fixture(scope="session")
def library() -> list[LibraryProposal]:
    return [
        LibraryProposal.model_validate_json(path.read_bytes())
        for path in sorted(LIBRARY_DIR.glob("L*.json"))
    ]


@pytest.fixture(scope="session")
def hours_ranges(library: list[LibraryProposal]) -> dict[Category, HoursRange]:
    return compute_hours_ranges(item for entry in library for item in entry.proposal.line_items)


@pytest.fixture(scope="session")
def retrieved(library: list[LibraryProposal]) -> list[RetrievedLineItem]:
    """Stand-in for P3 retrieval: every library line item, scored by library order."""
    items = []
    for rank, entry in enumerate(library):
        for line in entry.proposal.line_items:
            items.append(
                RetrievedLineItem(
                    source_proposal_id=entry.id,
                    capability=entry.capability_by_scope_item[line.scope_item_id],
                    category=line.category,
                    description=line.description,
                    hours=line.hours,
                    rate=line.rate,
                    score=1.0 - rank / 100,
                )
            )
    return items
