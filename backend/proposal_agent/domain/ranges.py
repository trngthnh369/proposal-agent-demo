"""Library hour bands: the p10-p90 range of line-item hours per category.

This is the one definition of the band. The seed (P3) must call `compute_hours_ranges` on the
library line items instead of re-deriving it in SQL, so the composer clamp and the advisory gate
can never disagree at the edges.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from decimal import Decimal

from proposal_agent.domain.money import round_2dp
from proposal_agent.domain.schemas import Category, HoursRange, LineItem

P10 = Decimal("0.10")
P90 = Decimal("0.90")


def percentile(sorted_values: Sequence[Decimal], fraction: Decimal) -> Decimal:
    """Linear-interpolation percentile (the `percentile_cont` method), rounded to 2 places.

    Raises:
        ValueError: when there are no values or the fraction is outside [0, 1].
    """
    if not sorted_values:
        raise ValueError("percentile of an empty sequence")
    if not Decimal(0) <= fraction <= Decimal(1):
        raise ValueError("fraction must be between 0 and 1")
    position = fraction * (len(sorted_values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = position - lower
    low_value = sorted_values[lower]
    return round_2dp(low_value + (sorted_values[upper] - low_value) * weight)


def compute_hours_ranges(line_items: Iterable[LineItem]) -> dict[Category, HoursRange]:
    """Band per category that has at least one line item, in category order."""
    hours: defaultdict[Category, list[Decimal]] = defaultdict(list)
    for item in line_items:
        hours[item.category].append(item.hours)
    ranges: dict[Category, HoursRange] = {}
    for category in Category:
        values = sorted(hours.get(category, ()))
        if values:
            ranges[category] = HoursRange(
                category=category, p10=percentile(values, P10), p90=percentile(values, P90)
            )
    return ranges


def clamp_hours(value: Decimal, band: HoursRange | None) -> Decimal:
    """Clamp hours into the band; unchanged when the category has no band."""
    if band is None:
        return value
    return min(max(value, band.p10), band.p90)
