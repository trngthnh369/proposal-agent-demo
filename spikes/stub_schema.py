"""Spike 5 stub: a cut-down Proposal carrying the schema features the real one will use.

Decimal money, numeric bounds, min-items, an enum, an optional field, nested models ($defs).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

Category = Literal["platform", "integration", "frontend", "data_migration", "qa"]


class ScopeItem(BaseModel):
    id: str = Field(pattern=r"^S[0-9]+$")
    title: str = Field(min_length=3, max_length=120)
    category: Category


class LineItem(BaseModel):
    scope_item_id: str
    description: str
    hours: float = Field(ge=0, le=1000)
    rate_usd: Decimal = Field(ge=0, decimal_places=2)


class Proposal(BaseModel):
    title: str
    scope_items: list[ScopeItem] = Field(min_length=1)
    line_items: list[LineItem] = Field(min_length=2)
    assumptions: list[str]
    notes: str | None = None
    total_usd: Decimal


# Candidate LLM-facing DTO (ADR-005): plain JSON types only. Money is a number, there are no
# bounds the provider might drop silently; the domain model re-validates and converts to Decimal.
class ScopeItemDraft(BaseModel):
    id: str
    title: str
    category: Category


class LineItemDraft(BaseModel):
    scope_item_id: str
    description: str
    hours: float
    rate_usd: float


class ProposalDraft(BaseModel):
    title: str
    scope_items: list[ScopeItemDraft]
    line_items: list[LineItemDraft]
    assumptions: list[str]
    notes: str | None
    total_usd: float
