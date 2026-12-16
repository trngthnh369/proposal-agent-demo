"""Reviewer candidates (CC2, CC3): one pure way to turn an edit into a proposal version.

The P5 review service and the graph's `apply_edits` node both call these functions, so the
candidate version and payload hash stored with a review decision are exactly what the graph
produces on resume; a mismatch fails the run loudly.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from proposal_agent.domain.schemas import Proposal, ProposalEdit, Totals
from proposal_agent.domain.totals import compute_totals


def candidate_from_edit(edit: ProposalEdit) -> Proposal:
    """The proposal a reviewer edit produces: no stated totals, they are derived (CC3)."""
    return edit.to_proposal()


def derived_totals(proposal: Proposal) -> Totals:
    """Server-side totals of any version: recomputed from the line items, never stated."""
    return compute_totals(proposal.line_items)


def proposal_payload(proposal: Proposal) -> dict[str, Any]:
    """JSON-safe payload of a proposal: Decimal amounts become their 2-place strings."""
    return proposal.model_dump(mode="json")


def payload_hash(payload: dict[str, Any]) -> str:
    """sha256 over canonical JSON (sorted keys, no whitespace, UTF-8)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def candidate_payload_hash(proposal: Proposal) -> str:
    """The hash stored on a review decision and compared by `apply_edits`."""
    return payload_hash(proposal_payload(proposal))
