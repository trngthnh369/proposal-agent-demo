"""Deterministic mock composer: the keyless stand-in for the drafting model.

It returns model output TEXT (JSON in the LLM-facing DTO shape), so mock runs go through the same
`parse_llm_proposal` seam as live output. Same inputs always give the same bytes.

- One scope item per capability the intake found, plus QA and project management; an empty
  intake gives an empty proposal, which the `has_scope_items` gate then blocks at review.
- Line items come from retrieved library items for the same capability (best score first);
  a capability with no retrieved item uses catalog baselines labelled "(catalog baseline)" (CC7).
- Every hour value is clamped into its category's p10-p90 band, so a clean run raises no
  advisory hours flag. Fault `hours_out_of_range` instead pushes the first banded line above
  p90, and raises when line items exist but no drafted category has a band.
- Fault `invalid_json_first` returns schema-invalid output on attempt 1 only; the mock provider
  uses `invalid_output` and `empty_output` for the `invalid_json_always` and `empty_draft` faults.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal

from proposal_agent.domain.catalog import (
    BASELINE_LABEL,
    NOT_OFFERED,
    PLATFORM_NAMES,
    RATES_USD,
    SERVICES,
    capabilities_for_proposal,
)
from proposal_agent.domain.llm_dto import to_dto
from proposal_agent.domain.money import round_2dp
from proposal_agent.domain.ranges import clamp_hours
from proposal_agent.domain.schemas import (
    MAX_LINE_HOURS,
    Capability,
    Category,
    Fault,
    HoursRange,
    IntakeResult,
    LineItem,
    Proposal,
    RetrievedLineItem,
    ScopeItem,
)
from proposal_agent.domain.totals import compute_totals

STANDARD_EXCLUSION = "Third-party licence and hosting fees."
RISKS = {
    Capability.DATA_MIGRATION: "Source data may need cleanup before import.",
    Capability.ERP_INTEGRATION: "ERP API limits may slow the first full inventory sync.",
    Capability.SEO_MIGRATION: "Organic traffic may dip for a few weeks after launch.",
    Capability.THEME_BUILD: "Late design changes would move the theme build schedule.",
}
# Far enough above p90 that the advisory gate must flag it, still within the domain bound.
OUT_OF_RANGE_FACTOR = Decimal(2)


def compose(
    intake: IntakeResult,
    retrieved: Iterable[RetrievedLineItem],
    hours_ranges: Mapping[Category, HoursRange],
    *,
    fault: Fault | None = None,
    attempt: int = 1,
) -> str:
    """Return the model output text for one drafting attempt (attempts count from 1)."""
    if fault is Fault.INVALID_JSON_FIRST and attempt == 1:
        return invalid_output()
    proposal = build_proposal(
        intake, retrieved, hours_ranges, hours_out_of_range=fault is Fault.HOURS_OUT_OF_RANGE
    )
    return to_dto(proposal).model_dump_json()


def build_proposal(
    intake: IntakeResult,
    retrieved: Iterable[RetrievedLineItem],
    hours_ranges: Mapping[Category, HoursRange],
    *,
    hours_out_of_range: bool = False,
) -> Proposal:
    by_capability: defaultdict[Capability, list[RetrievedLineItem]] = defaultdict(list)
    for item in retrieved:
        by_capability[item.capability].append(item)

    capabilities = capabilities_for_proposal(intake.requested_capabilities)
    scope_items: list[ScopeItem] = []
    line_items: list[LineItem] = []
    for capability in capabilities:
        service = SERVICES[capability]
        scope_id = f"S{len(scope_items) + 1}"
        scope_items.append(
            ScopeItem(id=scope_id, title=service.title, description=service.description)
        )
        for category, description, hours, rate in _lines(
            capability, by_capability.get(capability, [])
        ):
            line_items.append(
                LineItem(
                    id=f"L{len(line_items) + 1}",
                    scope_item_id=scope_id,
                    category=category,
                    description=description,
                    hours=clamp_hours(hours, hours_ranges.get(category)),
                    rate=rate,
                )
            )
    if hours_out_of_range:
        line_items = _push_one_out_of_range(line_items, hours_ranges)

    return Proposal(
        summary=_summary(intake, scope_items),
        scope_items=tuple(scope_items),
        line_items=tuple(line_items),
        assumptions=_assumptions(intake, bool(scope_items)),
        risks=tuple(RISKS[c] for c in capabilities if c in RISKS),
        exclusions=(
            *(f"Not offered: {NOT_OFFERED[s]}." for s in intake.out_of_scope_requests),
            STANDARD_EXCLUSION,
        ),
        stated_totals=compute_totals(line_items),
    )


def _lines(
    capability: Capability, candidates: list[RetrievedLineItem]
) -> list[tuple[Category, str, Decimal, Decimal]]:
    """Up to one line per catalog template from retrieval, else the labelled baselines."""
    service = SERVICES[capability]
    ranked = sorted(
        candidates, key=lambda c: (-c.score, c.source_proposal_id, c.description, c.hours)
    )
    picked: list[tuple[Category, str, Decimal, Decimal]] = []
    seen: set[str] = set()
    for item in ranked:
        if item.description not in seen and len(picked) < len(service.lines):
            seen.add(item.description)
            picked.append((item.category, item.description, item.hours, item.rate))
    if picked:
        return picked
    return [
        (
            service.category,
            f"{template.description} {BASELINE_LABEL}",
            round_2dp(service.baseline_hours * template.share),
            RATES_USD[service.category],
        )
        for template in service.lines
    ]


def _push_one_out_of_range(
    line_items: list[LineItem], hours_ranges: Mapping[Category, HoursRange]
) -> list[LineItem]:
    for index, item in enumerate(line_items):
        band = hours_ranges.get(item.category)
        if band is not None:
            hours = min(round_2dp(band.p90 * OUT_OF_RANGE_FACTOR + 1), MAX_LINE_HOURS)
            # model_validate, not model_copy(update=...): the copy would skip the validators.
            pushed = LineItem.model_validate(item.model_dump() | {"hours": hours})
            return [*line_items[:index], pushed, *line_items[index + 1 :]]
    if not line_items:
        return line_items  # nothing is drafted, so there is nothing to push
    # Failing loudly beats a demo toggle that silently does nothing (for example when the
    # seed left the hour ranges empty).
    raise ValueError("fault hours_out_of_range needs a library hour band for a drafted category")


def _summary(intake: IntakeResult, scope_items: list[ScopeItem]) -> str:
    if not scope_items:
        asked = ", ".join(NOT_OFFERED[s] for s in intake.out_of_scope_requests)
        reason = f" It asks for services the agency does not offer: {asked}." if asked else ""
        return f"No in-scope work was found in the brief.{reason}"
    target = intake.target_platform or intake.source_platform
    where = f" on {PLATFORM_NAMES[target]}" if target is not None else ""
    titles = ", ".join(item.title.lower() for item in scope_items)
    return f"Draft proposal{where} covering {titles}."


def _assumptions(intake: IntakeResult, has_scope: bool) -> tuple[str, ...]:
    if not has_scope:
        return ()
    notes = []
    if intake.source_platform is not None and intake.target_platform is not None:
        notes.append(
            f"The store moves from {PLATFORM_NAMES[intake.source_platform]} to "
            f"{PLATFORM_NAMES[intake.target_platform]}."
        )
    if intake.sku_count is not None:
        notes.append(f"The catalog holds about {intake.sku_count:,} SKUs.")
    if intake.deadline is not None:
        notes.append(f"Requested timing: {intake.deadline}.")
    notes.append("Rates are the agency standard rates per category.")
    return tuple(notes)


def empty_output() -> str:
    """A schema-valid draft with no scope and no line items (fault `empty_draft`)."""
    empty = Proposal(
        summary="Draft proposal.",
        scope_items=(),
        line_items=(),
        stated_totals=compute_totals(()),
    )
    return to_dto(empty).model_dump_json()


def invalid_output() -> str:
    """Valid JSON that breaks the DTO: no line items, totals as text."""
    payload: dict[str, object] = {
        "summary": "Draft proposal.",
        "scope_items": [],
        "assumptions": [],
        "risks": [],
        "exclusions": [],
        "stated_totals": "about forty hours",
    }
    return json.dumps(payload)
