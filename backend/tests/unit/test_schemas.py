from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from proposal_agent.domain.money import parse_amount, round_2dp, to_decimal
from proposal_agent.domain.schemas import (
    MAX_LINE_HOURS,
    MAX_LINE_ITEMS,
    MAX_RATE_USD,
    MAX_TOTAL,
    Brief,
    HoursRange,
    IntakeResult,
    LibraryProposal,
    LineItem,
    Proposal,
    ProposalEdit,
    RetrievedLineItem,
)
from proposal_agent.domain.text import canonical_text


def _line(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "L1",
        "scope_item_id": "S1",
        "category": "qa",
        "description": "Regression testing",
        "hours": "10",
        "rate": "100",
    } | overrides


def _proposal(**overrides: Any) -> dict[str, Any]:
    return {
        "summary": "Draft",
        "scope_items": [{"id": "S1", "title": "QA", "description": "Testing"}],
        "line_items": [_line()],
    } | overrides


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1.005, "1.01"),  # float converted via repr, so the binary error does not round down
        ("2.675", "2.68"),
        (Decimal("0.004"), "0.00"),
        (Decimal("0.005"), "0.01"),
        (7, "7.00"),
        (" 12.5 ", "12.50"),
    ],
)
def test_amounts_round_half_up_to_two_places(value: object, expected: str) -> None:
    assert parse_amount(value, maximum=Decimal(1000)) == Decimal(expected)


@pytest.mark.parametrize(
    "value", ["NaN", "Infinity", "-Infinity", float("nan"), float("inf"), "abc", True, None, []]
)
def test_non_finite_and_non_numeric_values_are_rejected(value: object) -> None:
    with pytest.raises(ValueError, match="number"):
        to_decimal(value)


@pytest.mark.parametrize("hours", ["-0.01", -1, "1E+999", str(MAX_LINE_HOURS + 1)])
def test_line_item_rejects_negative_and_unbounded_hours(hours: object) -> None:
    with pytest.raises(ValidationError) as excinfo:
        LineItem.model_validate(_line(hours=hours))
    assert excinfo.value.errors()[0]["loc"] == ("hours",)


def test_line_item_accepts_the_bounds_inclusive() -> None:
    item = LineItem.model_validate(_line(hours=str(MAX_LINE_HOURS), rate=0))
    assert item.hours == MAX_LINE_HOURS
    assert item.rate == Decimal("0.00")


@pytest.mark.parametrize("item_id", ["", "L:1", "L 1", "x" * 33, "L1/2"])
def test_item_ids_exclude_colons_and_other_key_breaking_characters(item_id: str) -> None:
    with pytest.raises(ValidationError):
        LineItem.model_validate(_line(id=item_id))


def test_duplicate_scope_and_line_ids_are_rejected() -> None:
    scope = {"id": "S1", "title": "QA", "description": "Testing"}
    with pytest.raises(ValidationError, match="duplicate scope item ids: S1"):
        Proposal.model_validate(_proposal(scope_items=[scope, scope]))
    with pytest.raises(ValidationError, match="duplicate line item ids: L1"):
        Proposal.model_validate(_proposal(line_items=[_line(), _line()]))


def test_empty_proposal_and_dangling_reference_are_well_formed_for_the_gates() -> None:
    # Completeness is a blocking gate, not a model rule (see schemas.py docstring).
    assert Proposal.model_validate(_proposal(scope_items=[], line_items=[])).line_items == ()
    dangling = Proposal.model_validate(_proposal(line_items=[_line(scope_item_id="S9")]))
    assert dangling.line_items[0].scope_item_id == "S9"


def test_proposal_edit_has_no_totals_field() -> None:
    with pytest.raises(ValidationError, match="stated_totals"):
        ProposalEdit.model_validate(_proposal(stated_totals={"total_hours": 10, "total_usd": 1000}))
    proposal = ProposalEdit.model_validate(_proposal()).to_proposal()
    assert proposal.stated_totals is None


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError, match="extra"):
        LineItem.model_validate(_line(amount=1000))


def test_brief_text_is_canonical_and_must_not_be_blank() -> None:
    assert Brief(text="  Café\r\nline two\r ").text == "Café\nline two"
    with pytest.raises(ValidationError):
        Brief(text=" \r\n ")


def test_canonical_text_normalises_line_endings_and_unicode() -> None:
    assert canonical_text("a\r\nb\rc\n") == "a\nb\nc"
    assert canonical_text("é") == "é"


def test_intake_rejects_duplicates_and_negative_sku_counts() -> None:
    with pytest.raises(ValidationError, match="duplicate integrations"):
        IntakeResult(integrations=("erp", "erp"))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        IntakeResult(sku_count=-1)


def test_hours_range_must_be_ordered() -> None:
    with pytest.raises(ValidationError, match="p10 must not exceed p90"):
        HoursRange(category="qa", p10=10, p90=5)  # type: ignore[arg-type]


def test_retrieved_score_must_be_finite() -> None:
    with pytest.raises(ValidationError):
        RetrievedLineItem(
            source_proposal_id="L001",
            capability="qa",  # type: ignore[arg-type]
            category="qa",  # type: ignore[arg-type]
            description="x",
            hours=1,  # type: ignore[arg-type]
            rate=1,  # type: ignore[arg-type]
            score=float("nan"),
        )


def test_library_entry_must_map_every_scope_item_to_a_capability() -> None:
    with pytest.raises(ValidationError, match="capability_by_scope_item"):
        LibraryProposal.model_validate(
            {
                "id": "L001",
                "client_name": "Example Demo Store",
                "industry": "toys",
                "source_platform": "magento",
                "target_platform": "bigcommerce",
                "sku_count": 100,
                "capability_by_scope_item": {},
                "proposal": _proposal(),
                "prose_status": "placeholder",
            }
        )


def test_round_2dp_is_half_up_not_bankers() -> None:
    assert round_2dp(Decimal("0.125")) == Decimal("0.13")
    assert round_2dp(Decimal("0.135")) == Decimal("0.14")


@pytest.mark.parametrize("value", ["-0", -0.0, "-0E+3", Decimal("-0.00")])
def test_negative_zero_becomes_plain_zero(value: object) -> None:
    result = parse_amount(value, maximum=Decimal(10))
    assert str(result) == "0.00"


# Arabic-Indic three and fullwidth one, built at run time (ruff RUF001 on literal look-alikes).
@pytest.mark.parametrize("value", ["1_000", chr(0x0663), chr(0xFF11), "1e", ".", "0x10"])
def test_only_plain_ascii_number_strings_are_accepted(value: str) -> None:
    with pytest.raises(ValueError, match="plain decimal notation"):
        to_decimal(value)


@pytest.mark.parametrize("value", [True, 3.0, "12"])
def test_sku_count_is_a_strict_integer(value: object) -> None:
    with pytest.raises(ValidationError):
        IntakeResult(sku_count=value)  # type: ignore[arg-type]


def test_the_largest_valid_quote_still_fits_the_total_bound() -> None:
    assert MAX_LINE_ITEMS * MAX_LINE_HOURS * MAX_RATE_USD <= MAX_TOTAL
