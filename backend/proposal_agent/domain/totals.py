"""The single totals computation (CC3): used by drafts, reviewer edits and every gate."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from proposal_agent.domain.money import ZERO, round_2dp
from proposal_agent.domain.schemas import LineItem, Totals


def line_amount(item: LineItem) -> Decimal:
    """USD amount of one line: hours times rate, rounded half-up at line level."""
    return round_2dp(item.hours * item.rate)


def compute_totals(line_items: Iterable[LineItem]) -> Totals:
    """Total hours and USD; the USD total is the sum of the rounded line amounts."""
    hours = ZERO
    usd = ZERO
    for item in line_items:
        hours += item.hours
        usd += line_amount(item)
    return Totals(total_hours=hours, total_usd=usd)
