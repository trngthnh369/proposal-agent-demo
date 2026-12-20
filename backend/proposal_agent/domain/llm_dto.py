"""The LLM-facing proposal schema (ADR-005: provisional, pending one live call per provider).

The model fills these plain-typed classes: money and hours are JSON numbers, there are no
bounds, patterns or defaults (a provider may drop them silently), every field is required.
`to_proposal` converts to the domain `Proposal`, which rounds money and enforces the bounds.

Field names and nesting mirror the domain model one to one (a parity test guards this). If the
live check shows the domain schema can be sent as is, switch `LLM_PROPOSAL_SCHEMA` to
`Proposal` and drop these classes; callers only use the names exported below.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from proposal_agent.domain.schemas import (
    Capability,
    Category,
    IntakeResult,
    Integration,
    OutOfScopeService,
    Platform,
    Proposal,
)


class _Dto(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScopeItemDto(_Dto):
    id: str = Field(description="Short id such as S1; letters, digits, '-' or '_' only")
    title: str
    description: str


class LineItemDto(_Dto):
    id: str = Field(description="Short id such as L1; letters, digits, '-' or '_' only")
    scope_item_id: str = Field(description="id of the scope item this line belongs to")
    category: Category
    description: str
    hours: float = Field(description="Estimated hours, zero or more")
    rate: float = Field(description="USD per hour, zero or more")


class TotalsDto(_Dto):
    total_hours: float = Field(description="Sum of the line item hours")
    total_usd: float = Field(description="Sum of hours times rate over the line items")


class ProposalDto(_Dto):
    summary: str
    scope_items: list[ScopeItemDto]
    line_items: list[LineItemDto]
    assumptions: list[str]
    risks: list[str]
    exclusions: list[str]
    stated_totals: TotalsDto


LLM_PROPOSAL_SCHEMA = ProposalDto


def to_proposal(dto: ProposalDto) -> Proposal:
    """DTO to domain: the domain validators convert floats to Decimal and enforce bounds."""
    return Proposal.model_validate(dto.model_dump())


def parse_llm_proposal(raw_json: str) -> Proposal:
    """Parse model output text into a domain proposal.

    Raises:
        pydantic.ValidationError: when the text is not valid JSON, does not match the DTO, or
            breaks a domain rule. The validate node feeds these errors back to the model.
    """
    return to_proposal(ProposalDto.model_validate_json(raw_json))


def to_dto(proposal: Proposal) -> ProposalDto:
    """Domain to DTO, for the mock provider and few-shot examples. Needs stated totals."""
    if proposal.stated_totals is None:
        raise ValueError("a proposal sent as model output must state its totals")
    return ProposalDto.model_validate(proposal.model_dump(mode="json"))


class IntakeDto(_Dto):
    source_platform: Platform | None
    target_platform: Platform | None
    sku_count: int | None
    integrations: list[Integration]
    seo: bool
    deadline: str | None
    requested_capabilities: list[Capability]
    out_of_scope_requests: list[OutOfScopeService]


def to_intake(dto: IntakeDto) -> IntakeResult:
    """Convert plain-typed intake DTO to domain IntakeResult."""
    return IntakeResult.model_validate(dto.model_dump())


def parse_llm_intake(raw_json: str) -> IntakeResult:
    """Parse model intake JSON into a validated IntakeResult."""
    return to_intake(IntakeDto.model_validate_json(raw_json))
