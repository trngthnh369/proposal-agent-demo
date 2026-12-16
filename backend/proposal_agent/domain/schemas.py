"""Domain models: briefs, intake, proposals, totals and gate results (CC3, ADR-005).

Layering (docs/decisions.md, ADR-005 and the P2 note):
- These models enforce well-formedness of each object: types, finite non-negative bounded
  numbers rounded half-up to two places, unique IDs and an ID charset without ':' (CC4 keys
  are colon-delimited).
- Completeness across objects (at least one scope item and one line item, every line item
  pointing at an existing scope item) is checked by the blocking gates in `gates.py`, so an
  empty or out-of-scope-only draft reaches review with an explanation instead of failing
  validation.
- The model never fills these classes directly: it fills the plain DTO in `llm_dto.py`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from decimal import Decimal
from enum import StrEnum
from functools import partial
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from proposal_agent.domain.money import parse_amount
from proposal_agent.domain.text import canonical_text

MAX_LINE_HOURS = Decimal("5000")
MAX_RATE_USD = Decimal("1000")
MAX_TOTAL = Decimal("1000000000")
MAX_SCOPE_ITEMS = 50
MAX_LINE_ITEMS = 200
MAX_NOTES = 30
MAX_SKU_COUNT = 10_000_000


class Category(StrEnum):
    """Estimate category of a line item; hour ranges are learned per category."""

    SETUP = "setup"
    MIGRATION = "migration"
    THEME = "theme"
    INTEGRATION = "integration"
    SEO = "seo"
    QA = "qa"
    PM = "pm"


class Platform(StrEnum):
    MAGENTO = "magento"
    SHOPIFY = "shopify"
    SHOPIFY_PLUS = "shopify_plus"
    BIGCOMMERCE = "bigcommerce"
    WOOCOMMERCE = "woocommerce"


class Integration(StrEnum):
    ERP = "erp"
    CRM = "crm"
    PIM = "pim"
    PAYMENT = "payment"
    SHIPPING = "shipping"


class Capability(StrEnum):
    """A service the agency offers; the catalog maps each one to a category and baseline."""

    PLATFORM_SETUP = "platform_setup"
    DATA_MIGRATION = "data_migration"
    THEME_BUILD = "theme_build"
    ERP_INTEGRATION = "erp_integration"
    CRM_INTEGRATION = "crm_integration"
    PIM_INTEGRATION = "pim_integration"
    PAYMENT_INTEGRATION = "payment_integration"
    SHIPPING_INTEGRATION = "shipping_integration"
    SEO_MIGRATION = "seo_migration"
    QA = "qa"
    PROJECT_MANAGEMENT = "project_management"


class OutOfScopeService(StrEnum):
    """A service the agency does not offer; a brief asking for one raises an advisory flag."""

    ERP_BUILD = "erp_build"
    PAID_ADS_MANAGEMENT = "paid_ads_management"
    HARDWARE = "hardware"
    NATIVE_MOBILE_APP = "native_mobile_app"
    PRODUCT_PHOTOGRAPHY = "product_photography"


class GateTier(StrEnum):
    BLOCKING = "blocking"
    ADVISORY = "advisory"


class GateName(StrEnum):
    HAS_SCOPE_ITEMS = "has_scope_items"
    TOTALS_CONSISTENT = "totals_consistent"
    LINE_ITEMS_MAPPED = "line_items_mapped"
    HOURS_IN_LIBRARY_RANGE = "hours_in_library_range"
    OUT_OF_SCOPE_REQUESTS = "out_of_scope_requests"


class RetrievalMode(StrEnum):
    VECTOR = "vector"
    LEXICAL_FALLBACK = "lexical_fallback"
    CATALOG_BASELINE = "catalog_baseline"


class Fault(StrEnum):
    """Demo and eval fault flags honoured by the mock provider (mock mode only).

    `invalid_json_always` fails every drafting attempt (the `failed` path); `empty_draft`
    returns a valid draft with no scope or line items for an in-scope brief (P7 repair test).
    """

    INVALID_JSON_FIRST = "invalid_json_first"
    INVALID_JSON_ALWAYS = "invalid_json_always"
    HOURS_OUT_OF_RANGE = "hours_out_of_range"
    EMPTY_DRAFT = "empty_draft"


ItemId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,32}$")]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
BriefText = Annotated[
    str, AfterValidator(canonical_text), StringConstraints(min_length=1, max_length=20_000)
]
Hours = Annotated[Decimal, BeforeValidator(partial(parse_amount, maximum=MAX_LINE_HOURS))]
RateUsd = Annotated[Decimal, BeforeValidator(partial(parse_amount, maximum=MAX_RATE_USD))]
Total = Annotated[Decimal, BeforeValidator(partial(parse_amount, maximum=MAX_TOTAL))]


class DomainModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _duplicates(values: Iterable[str]) -> list[str]:
    return sorted(value for value, count in Counter(values).items() if count > 1)


def _require_unique[T](values: tuple[T, ...], what: str) -> tuple[T, ...]:
    duplicated = _duplicates(str(value) for value in values)
    if duplicated:
        raise ValueError(f"duplicate {what}: {', '.join(duplicated)}")
    return values


class Brief(DomainModel):
    """A pasted brief. The 20-character minimum of CC5 is a setting enforced by the API."""

    text: BriefText


class SampleBrief(DomainModel):
    """A sample or eval brief file: `data/briefs/samples/*.json`, `eval/briefs/*.json`."""

    id: ItemId
    title: ShortText
    text: BriefText


class IntakeResult(DomainModel):
    source_platform: Platform | None = None
    target_platform: Platform | None = None
    sku_count: int | None = Field(default=None, strict=True, ge=0, le=MAX_SKU_COUNT)
    integrations: tuple[Integration, ...] = ()
    seo: bool = False
    deadline: ShortText | None = None
    requested_capabilities: tuple[Capability, ...] = ()
    out_of_scope_requests: tuple[OutOfScopeService, ...] = ()

    @model_validator(mode="after")
    def _unique_lists(self) -> Self:
        _require_unique(self.integrations, "integrations")
        _require_unique(self.requested_capabilities, "capabilities")
        _require_unique(self.out_of_scope_requests, "out-of-scope requests")
        return self


class ScopeItem(DomainModel):
    id: ItemId
    title: ShortText
    description: LongText


class LineItem(DomainModel):
    id: ItemId
    scope_item_id: ItemId
    category: Category
    description: LongText
    hours: Hours
    rate: RateUsd = Field(description="USD per hour")


class Totals(DomainModel):
    total_hours: Total
    total_usd: Total


class ProposalBody(DomainModel):
    """Fields shared by a proposal and a reviewer edit; neither carries computed totals."""

    summary: LongText
    scope_items: tuple[ScopeItem, ...] = Field(max_length=MAX_SCOPE_ITEMS)
    line_items: tuple[LineItem, ...] = Field(max_length=MAX_LINE_ITEMS)
    assumptions: tuple[LongText, ...] = Field(default=(), max_length=MAX_NOTES)
    risks: tuple[LongText, ...] = Field(default=(), max_length=MAX_NOTES)
    exclusions: tuple[LongText, ...] = Field(default=(), max_length=MAX_NOTES)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        _require_unique(tuple(item.id for item in self.scope_items), "scope item ids")
        _require_unique(tuple(item.id for item in self.line_items), "line item ids")
        return self


class Proposal(ProposalBody):
    """A proposal version. `stated_totals` is what the model claimed; None after an edit."""

    stated_totals: Totals | None = None


class ProposalEdit(ProposalBody):
    """Reviewer input (CC3): no totals field; `extra="forbid"` rejects one if sent."""

    def to_proposal(self) -> Proposal:
        # Re-validates on purpose, and leaves stated_totals unset: an edit states no totals.
        return Proposal.model_validate(self.model_dump())


class GateResult(DomainModel):
    gate: GateName
    tier: GateTier
    label: str
    passed: bool
    details: tuple[str, ...] = ()


class HoursRange(DomainModel):
    """The p10-p90 band of library hours for one category (see `ranges.py`)."""

    category: Category
    p10: Hours
    p90: Hours

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.p10 > self.p90:
            raise ValueError("p10 must not exceed p90")
        return self


class RetrievedLineItem(DomainModel):
    """A library line item returned by retrieval (P3), input to the drafters."""

    source_proposal_id: ItemId
    capability: Capability
    category: Category
    description: LongText
    hours: Hours
    rate: RateUsd
    score: float = Field(allow_inf_nan=False)


class LibraryProposal(DomainModel):
    """One synthetic past proposal in `data/library/` (generated by `cli/gen_library.py`)."""

    id: ItemId
    client_name: ShortText
    industry: ShortText
    source_platform: Platform
    target_platform: Platform
    sku_count: int = Field(strict=True, ge=0, le=MAX_SKU_COUNT)
    capability_by_scope_item: dict[ItemId, Capability]
    proposal: Proposal
    prose_status: Literal["placeholder", "frozen"]

    @model_validator(mode="after")
    def _capabilities_cover_scope(self) -> Self:
        scope_ids = {item.id for item in self.proposal.scope_items}
        if set(self.capability_by_scope_item) != scope_ids:
            raise ValueError("capability_by_scope_item must name every scope item exactly once")
        return self
