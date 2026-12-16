from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from proposal_agent.domain.gates import (
    GATES,
    GateContext,
    advisory_flags,
    blocking_failures,
    run_gates,
)
from proposal_agent.domain.schemas import (
    Category,
    GateName,
    GateResult,
    GateTier,
    HoursRange,
    IntakeResult,
    OutOfScopeService,
    Proposal,
)

QA_BAND = {Category.QA: HoursRange(category=Category.QA, p10=Decimal(5), p90=Decimal(20))}
IN_SCOPE = IntakeResult(requested_capabilities=("qa",))  # type: ignore[arg-type]


def _line(line_id: str = "L1", **overrides: Any) -> dict[str, Any]:
    return {
        "id": line_id,
        "scope_item_id": "S1",
        "category": "qa",
        "description": "Regression testing",
        "hours": "10",
        "rate": "100",
    } | overrides


def _proposal(**overrides: Any) -> Proposal:
    data = {
        "summary": "Draft",
        "scope_items": [{"id": "S1", "title": "QA", "description": "Testing"}],
        "line_items": [_line()],
        "stated_totals": {"total_hours": "10", "total_usd": "1000"},
    } | overrides
    return Proposal.model_validate(data)


def _ctx(
    intake: IntakeResult = IN_SCOPE,
    *,
    is_draft: bool = True,
    ranges: dict[Category, HoursRange] | None = None,
) -> GateContext:
    return GateContext(
        intake=intake, hours_ranges=QA_BAND if ranges is None else ranges, is_draft=is_draft
    )


def _result(proposal: Proposal, ctx: GateContext, gate: GateName) -> GateResult:
    (result,) = [r for r in run_gates(proposal, ctx) if r.gate is gate]
    return result


def test_a_clean_draft_passes_every_gate() -> None:
    results = run_gates(_proposal(), _ctx())
    assert [r.gate for r in results] == [g.name for g in GATES]
    assert all(r.passed for r in results)
    assert blocking_failures(results) == advisory_flags(results) == ()


def test_registry_lists_blocking_gates_first_with_labels() -> None:
    tiers = [g.tier for g in GATES]
    assert tiers == sorted(tiers, key=lambda t: t is GateTier.ADVISORY)
    assert all(g.label for g in GATES)
    assert len({g.name for g in GATES}) == len(GATES)


def test_has_scope_items_fails_on_an_empty_draft() -> None:
    empty = _proposal(
        scope_items=[], line_items=[], stated_totals={"total_hours": 0, "total_usd": 0}
    )
    result = _result(empty, _ctx(IntakeResult()), GateName.HAS_SCOPE_ITEMS)
    assert (result.passed, result.tier) == (False, GateTier.BLOCKING)
    assert result.details == (
        "The draft has no scope items.",
        "The draft has no line items, so nothing is priced.",
        "The brief names no service the agency offers.",
    )


def test_has_scope_items_explains_an_out_of_scope_only_brief() -> None:
    intake = IntakeResult(out_of_scope_requests=(OutOfScopeService.NATIVE_MOBILE_APP,))
    empty = _proposal(
        scope_items=[], line_items=[], stated_totals={"total_hours": 0, "total_usd": 0}
    )
    result = _result(empty, _ctx(intake), GateName.HAS_SCOPE_ITEMS)
    assert not result.passed
    assert result.details[-1] == (
        "The brief asks only for services the agency does not offer: native mobile apps."
    )


def test_has_scope_items_blocks_invented_scope_on_an_out_of_scope_only_draft() -> None:
    intake = IntakeResult(out_of_scope_requests=(OutOfScopeService.NATIVE_MOBILE_APP,))
    result = _result(_proposal(), _ctx(intake), GateName.HAS_SCOPE_ITEMS)
    assert not result.passed
    assert "may have invented them" in result.details[0]
    assert result.details[-1].endswith("native mobile apps.")


def test_has_scope_items_lets_a_reviewer_edit_add_scope_past_intake() -> None:
    intake = IntakeResult(out_of_scope_requests=(OutOfScopeService.NATIVE_MOBILE_APP,))
    result = _result(_proposal(), _ctx(intake, is_draft=False), GateName.HAS_SCOPE_ITEMS)
    assert result.passed


def test_has_scope_items_fails_on_scope_without_line_items() -> None:
    result = _result(_proposal(line_items=[]), _ctx(), GateName.HAS_SCOPE_ITEMS)
    assert result.details == ("The draft has no line items, so nothing is priced.",)


def test_totals_consistent_flags_hours_and_usd_differences() -> None:
    wrong = _proposal(stated_totals={"total_hours": "10.01", "total_usd": "999.99"})
    result = _result(wrong, _ctx(), GateName.TOTALS_CONSISTENT)
    assert not result.passed
    assert result.details == (
        "Stated total hours 10.01 differ from the line items (10.00).",
        "Stated total USD 999.99 differs from the line items (1,000.00).",
    )


def test_totals_consistent_compares_after_half_up_rounding() -> None:
    # 1.005 h rounds half-up to 1.01 h, so 1.01 h and USD 101.0 stated as floats match.
    draft = _proposal(
        line_items=[_line(hours="1.005")], stated_totals={"total_hours": 1.01, "total_usd": 101.0}
    )
    assert _result(draft, _ctx(), GateName.TOTALS_CONSISTENT).passed


def test_a_draft_without_stated_totals_fails() -> None:
    result = _result(_proposal(stated_totals=None), _ctx(), GateName.TOTALS_CONSISTENT)
    assert (result.passed, result.details) == (False, ("The draft states no totals.",))


def test_totals_gate_is_not_applicable_after_an_edit() -> None:
    edited = _proposal(stated_totals=None)
    result = _result(edited, _ctx(is_draft=False), GateName.TOTALS_CONSISTENT)
    assert result.passed
    assert result.details[0].startswith("Not applicable")


def test_line_items_mapped_reports_each_dangling_reference() -> None:
    lines = [_line("L1"), _line("L2", scope_item_id="S9")]
    result = _result(
        _proposal(line_items=lines, stated_totals={"total_hours": 20, "total_usd": 2000}),
        _ctx(),
        GateName.LINE_ITEMS_MAPPED,
    )
    assert (result.passed, result.details) == (
        False,
        ("Line item L2 references unknown scope item S9.",),
    )


@pytest.mark.parametrize(
    ("hours", "passed"), [("5", True), ("20", True), ("4.99", False), ("20.01", False)]
)
def test_hours_range_is_inclusive_at_both_ends(hours: str, passed: bool) -> None:
    proposal = _proposal(line_items=[_line(hours=hours)], stated_totals=None)
    result = _result(proposal, _ctx(), GateName.HOURS_IN_LIBRARY_RANGE)
    assert result.passed is passed
    assert result.tier is GateTier.ADVISORY


def test_hours_range_message_and_unchecked_categories() -> None:
    lines = [_line("L1", hours="40"), _line("L2", category="pm")]
    proposal = _proposal(line_items=lines, stated_totals=None)
    result = _result(proposal, _ctx(), GateName.HOURS_IN_LIBRARY_RANGE)
    assert result.details == (
        "Line item L1 (qa): 40.00 hours is outside the library range 5.00-20.00.",
        "No library range for category pm; not checked.",
    )


def test_out_of_scope_requests_is_an_advisory_flag() -> None:
    intake = IntakeResult(
        requested_capabilities=("qa",),  # type: ignore[arg-type]
        out_of_scope_requests=(OutOfScopeService.HARDWARE, OutOfScopeService.ERP_BUILD),
    )
    results = run_gates(_proposal(), _ctx(intake))
    (flag,) = advisory_flags(results)
    assert flag.gate is GateName.OUT_OF_SCOPE_REQUESTS
    assert "hardware supply, building an ERP system" in flag.details[0]
    assert blocking_failures(results) == ()
