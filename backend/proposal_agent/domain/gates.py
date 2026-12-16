"""Quality gates over a proposal: pure functions, two tiers (plan.md, Graph).

Blocking gates must pass before approval; the reviewer fixes them with an edit.
Advisory gates can be approved over only with `advisory_override` (CC2).
Adding a gate: `.claude/skills/add-gate/SKILL.md`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from proposal_agent.domain.catalog import NOT_OFFERED
from proposal_agent.domain.schemas import (
    Category,
    GateName,
    GateResult,
    GateTier,
    HoursRange,
    IntakeResult,
    Proposal,
)
from proposal_agent.domain.totals import compute_totals

Outcome = tuple[bool, tuple[str, ...]]


@dataclass(frozen=True)
class GateContext:
    """Inputs a gate may read besides the proposal.

    `is_draft` is True for a model draft and False for a version built from a reviewer edit,
    whose totals are recomputed rather than stated.
    """

    intake: IntakeResult
    hours_ranges: Mapping[Category, HoursRange]
    is_draft: bool


@dataclass(frozen=True)
class Gate:
    name: GateName
    tier: GateTier
    label: str
    check: Callable[[Proposal, GateContext], Outcome]


def _not_offered(intake: IntakeResult) -> str:
    return ", ".join(NOT_OFFERED[service] for service in intake.out_of_scope_requests)


def _no_offered_service(intake: IntakeResult) -> str:
    if intake.out_of_scope_requests:
        return (
            f"The brief asks only for services the agency does not offer: {_not_offered(intake)}."
        )
    return "The brief names no service the agency offers."


def has_scope_items(proposal: Proposal, ctx: GateContext) -> Outcome:
    """Blocks an empty draft, and a draft that invents scope the brief never asked for (CC3).

    The second rule applies to drafts only: a reviewer edit that adds scope overrides intake
    and is judged by the other gates.
    """
    no_capability = not ctx.intake.requested_capabilities
    if ctx.is_draft and no_capability and proposal.scope_items:
        return False, (
            "The draft lists scope items, but intake found no service the agency offers in "
            "the brief; the model may have invented them.",
            _no_offered_service(ctx.intake),
        )
    problems: list[str] = []
    if not proposal.scope_items:
        problems.append("The draft has no scope items.")
    if not proposal.line_items:
        problems.append("The draft has no line items, so nothing is priced.")
    if not problems:
        return True, ()
    if no_capability:
        problems.append(_no_offered_service(ctx.intake))
    return False, tuple(problems)


def totals_consistent(proposal: Proposal, ctx: GateContext) -> Outcome:
    if not ctx.is_draft:
        return True, ("Not applicable: totals are recomputed from the line items after an edit.",)
    stated = proposal.stated_totals
    if stated is None:
        return False, ("The draft states no totals.",)
    computed = compute_totals(proposal.line_items)
    problems: list[str] = []
    if stated.total_hours != computed.total_hours:
        problems.append(
            f"Stated total hours {stated.total_hours:,.2f} differ from the line items "
            f"({computed.total_hours:,.2f})."
        )
    if stated.total_usd != computed.total_usd:
        problems.append(
            f"Stated total USD {stated.total_usd:,.2f} differs from the line items "
            f"({computed.total_usd:,.2f})."
        )
    return not problems, tuple(problems)


def line_items_mapped(proposal: Proposal, ctx: GateContext) -> Outcome:
    scope_ids = {item.id for item in proposal.scope_items}
    problems = tuple(
        f"Line item {item.id} references unknown scope item {item.scope_item_id}."
        for item in proposal.line_items
        if item.scope_item_id not in scope_ids
    )
    return not problems, problems


def hours_in_library_range(proposal: Proposal, ctx: GateContext) -> Outcome:
    problems: list[str] = []
    unchecked: set[Category] = set()
    for item in proposal.line_items:
        band = ctx.hours_ranges.get(item.category)
        if band is None:
            unchecked.add(item.category)
        elif not band.p10 <= item.hours <= band.p90:
            problems.append(
                f"Line item {item.id} ({item.category}): {item.hours:,.2f} hours is outside "
                f"the library range {band.p10:,.2f}-{band.p90:,.2f}."
            )
    notes = [
        f"No library range for category {category}; not checked."
        for category in Category
        if category in unchecked
    ]
    return not problems, (*problems, *notes)


def out_of_scope_requests(proposal: Proposal, ctx: GateContext) -> Outcome:
    if not ctx.intake.out_of_scope_requests:
        return True, ()
    return False, (
        f"The brief asks for services the agency does not offer: {_not_offered(ctx.intake)}. "
        "Confirm they are listed as exclusions before approving.",
    )


GATES: tuple[Gate, ...] = (
    Gate(GateName.HAS_SCOPE_ITEMS, GateTier.BLOCKING, "Has priced scope", has_scope_items),
    Gate(GateName.TOTALS_CONSISTENT, GateTier.BLOCKING, "Totals add up", totals_consistent),
    Gate(
        GateName.LINE_ITEMS_MAPPED,
        GateTier.BLOCKING,
        "Every line item maps to a scope item",
        line_items_mapped,
    ),
    Gate(
        GateName.HOURS_IN_LIBRARY_RANGE,
        GateTier.ADVISORY,
        "Hours within the library p10-p90 range",
        hours_in_library_range,
    ),
    Gate(
        GateName.OUT_OF_SCOPE_REQUESTS,
        GateTier.ADVISORY,
        "No out-of-scope requests",
        out_of_scope_requests,
    ),
)


def run_gates(proposal: Proposal, ctx: GateContext) -> tuple[GateResult, ...]:
    """Run every gate, blocking first, and return one result per gate."""
    results = []
    for gate in GATES:
        passed, details = gate.check(proposal, ctx)
        results.append(
            GateResult(
                gate=gate.name, tier=gate.tier, label=gate.label, passed=passed, details=details
            )
        )
    return tuple(results)


def blocking_failures(results: Iterable[GateResult]) -> tuple[GateResult, ...]:
    return tuple(r for r in results if r.tier is GateTier.BLOCKING and not r.passed)


def advisory_flags(results: Iterable[GateResult]) -> tuple[GateResult, ...]:
    return tuple(r for r in results if r.tier is GateTier.ADVISORY and not r.passed)
