"""Reads the graph needs from Postgres (parameterised SQL only, CC6)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection

from proposal_agent.domain.schemas import Category, HoursRange


async def load_hours_ranges(conn: AsyncConnection) -> dict[Category, HoursRange]:
    """The p10-p90 bands the seed wrote from `compute_hours_ranges` (P2 note)."""
    cur = await conn.execute("SELECT category, p10, p90 FROM hours_ranges")
    rows = await cur.fetchall()
    return {
        Category(row[0]): HoursRange(category=Category(row[0]), p10=row[1], p90=row[2])
        for row in rows
    }


@dataclass(frozen=True)
class StoredDecision:
    """The fields of a `review_decisions` row recovery and `apply_edits` need (CC2)."""

    decision: str
    edits: dict[str, Any] | None
    advisory_override: bool
    expected_version: int
    candidate_version: int | None
    candidate_payload_hash: str | None


async def load_decision(conn: AsyncConnection, run_id: str, decision_id: str) -> StoredDecision:
    cur = await conn.execute(
        "SELECT decision, edits, advisory_override, expected_version, candidate_version, "
        "candidate_payload_hash FROM review_decisions WHERE id = %s AND run_id = %s",
        (decision_id, run_id),
    )
    row = await cur.fetchone()
    if row is None:
        raise LookupError(f"review decision {decision_id} not found for run {run_id}")
    return StoredDecision(
        decision=row[0],
        edits=row[1],
        advisory_override=row[2],
        expected_version=row[3],
        candidate_version=row[4],
        candidate_payload_hash=row[5],
    )
