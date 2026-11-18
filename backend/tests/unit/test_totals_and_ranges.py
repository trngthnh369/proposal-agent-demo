from __future__ import annotations

from decimal import Decimal

import pytest

from proposal_agent.domain.ranges import (
    clamp_hours,
    compute_hours_ranges,
    percentile,
)
from proposal_agent.domain.schemas import Category, HoursRange, LineItem
from proposal_agent.domain.totals import compute_totals, line_amount


def _line(line_id: str, hours: str, rate: str, category: str = "qa") -> LineItem:
    return LineItem.model_validate(
        {
            "id": line_id,
            "scope_item_id": "S1",
            "category": category,
            "description": "x",
            "hours": hours,
            "rate": rate,
        }
    )


def test_line_amounts_round_half_up_and_totals_sum_the_rounded_lines() -> None:
    # 0.33 h * 1.50 = 0.495 -> 0.50 per line; summing unrounded would give 1.49 for three.
    lines = [_line(f"L{i}", "0.33", "1.50") for i in range(3)]
    assert line_amount(lines[0]) == Decimal("0.50")
    totals = compute_totals(lines)
    assert totals.total_usd == Decimal("1.50")
    assert totals.total_hours == Decimal("0.99")


def test_totals_of_no_lines_are_zero() -> None:
    totals = compute_totals([])
    assert (totals.total_hours, totals.total_usd) == (Decimal("0.00"), Decimal("0.00"))


def test_percentile_matches_linear_interpolation() -> None:
    values = [Decimal(v) for v in ("10", "20", "30", "40", "50")]
    assert percentile(values, Decimal("0.10")) == Decimal("14.00")
    assert percentile(values, Decimal("0.90")) == Decimal("46.00")
    assert percentile([Decimal("7")], Decimal("0.90")) == Decimal("7.00")


@pytest.mark.parametrize(("values", "fraction"), [([], "0.5"), ([Decimal(1)], "1.5")])
def test_percentile_rejects_bad_input(values: list[Decimal], fraction: str) -> None:
    with pytest.raises(ValueError):
        percentile(values, Decimal(fraction))


def test_ranges_are_computed_per_category_present() -> None:
    lines = [
        _line("L1", "10", "1"),
        _line("L2", "30", "1"),
        _line("L3", "50", "1", category="pm"),
    ]
    ranges = compute_hours_ranges(lines)
    assert list(ranges) == [Category.QA, Category.PM]
    assert (ranges[Category.QA].p10, ranges[Category.QA].p90) == (
        Decimal("12.00"),
        Decimal("28.00"),
    )
    assert ranges[Category.PM].p10 == ranges[Category.PM].p90 == Decimal("50.00")


def test_clamp_keeps_values_inside_the_band_and_ignores_missing_bands() -> None:
    band = HoursRange(category=Category.QA, p10=Decimal(10), p90=Decimal(20))
    assert clamp_hours(Decimal(5), band) == Decimal(10)
    assert clamp_hours(Decimal(25), band) == Decimal(20)
    assert clamp_hours(Decimal(15), band) == Decimal(15)
    assert clamp_hours(Decimal(999), None) == Decimal(999)
