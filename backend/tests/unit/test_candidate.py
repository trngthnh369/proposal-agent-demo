"""Reviewer candidates: derived totals and a stable payload hash (CC2, CC3)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from proposal_agent.domain.candidate import (
    candidate_from_edit,
    candidate_payload_hash,
    derived_totals,
)
from proposal_agent.domain.schemas import ProposalEdit


def _edit(hours: str = "10") -> dict[str, Any]:
    return {
        "summary": "Edited",
        "scope_items": [{"id": "S1", "title": "QA", "description": "Testing"}],
        "line_items": [
            {
                "id": "L1",
                "scope_item_id": "S1",
                "category": "qa",
                "description": "Regression testing",
                "hours": hours,
                "rate": "100",
            }
        ],
    }


def test_a_candidate_states_no_totals_and_derives_them() -> None:
    candidate = candidate_from_edit(ProposalEdit.model_validate(_edit("12.345")))
    assert candidate.stated_totals is None
    totals = derived_totals(candidate)
    assert (totals.total_hours, totals.total_usd) == (Decimal("12.35"), Decimal("1235.00"))


def test_the_payload_hash_is_stable_and_sensitive_to_amounts() -> None:
    first = candidate_payload_hash(candidate_from_edit(ProposalEdit.model_validate(_edit())))
    again = candidate_payload_hash(candidate_from_edit(ProposalEdit.model_validate(_edit("10.0"))))
    other = candidate_payload_hash(candidate_from_edit(ProposalEdit.model_validate(_edit("11"))))
    assert first == again != other
    assert len(first) == 64
