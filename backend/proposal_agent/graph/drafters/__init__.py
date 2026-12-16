"""The `Drafter` seam: the `draft` node calls one of these (ADR-001).

Only the native drafter ships in the first release; a CrewAI drafter can be added later
behind the same protocol without touching the graph (owner decision 2026-12-15).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from proposal_agent.domain.schemas import (
    Category,
    Fault,
    HoursRange,
    IntakeResult,
    RetrievedLineItem,
)
from proposal_agent.llm.provider import StopReason


@dataclass(frozen=True)
class DraftRequest:
    run_id: str
    attempt: int
    brief: str
    intake: IntakeResult
    retrieved: tuple[RetrievedLineItem, ...]
    hours_ranges: Mapping[Category, HoursRange]
    fault: Fault | None
    previous_errors: Sequence[str] = ()


@dataclass(frozen=True)
class DraftOutput:
    raw_text: str
    stop_reason: StopReason
    llm_call_id: str | None


class Drafter(Protocol):
    async def draft(self, request: DraftRequest) -> DraftOutput: ...
