"""Per-model prices in USD per million tokens, keyed by the RESPONSE model (ADR-002).

A model missing from the table has an unknown cost: the ledger stores NULL, never 0, so the
eval reports it as unknown. The mock composer is listed with zero rates: its calls are
simulated and cost nothing, which is a known value.

Sources (read 2026-12-16 / 2026-11-18):
- claude-sonnet-5-5: https://platform.claude.com/docs/en/about-claude/pricing (base input,
  5-minute cache write, cache hit, output).
- gpt-6-luna: OpenAI pricing page, Standard tier (docs/decisions.md, ADR-005); no cache rates
  recorded, so cached tokens are priced at the input rate.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType

from proposal_agent.llm.provider import Usage

MOCK_MODEL = "mock-composer"
_MILLION = Decimal(1_000_000)
# llm_calls.cost_usd is NUMERIC(10, 6).
_COST_PLACES = Decimal("0.000001")


@dataclass(frozen=True)
class ModelPrice:
    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write: Decimal


def _price(input_: str, output: str, cache_read: str, cache_write: str) -> ModelPrice:
    return ModelPrice(Decimal(input_), Decimal(output), Decimal(cache_read), Decimal(cache_write))


PRICES = MappingProxyType(
    {
        "claude-sonnet-5-5": _price("2", "10", "0.10", "2.50"),
        "gpt-6-luna": _price("0.10", "0.50", "0.10", "0.10"),
        MOCK_MODEL: _price("0", "0", "0", "0"),
    }
)


def cost_usd(usage: Usage) -> Decimal | None:
    """Cost of one call on its response model; None when the model has no known price."""
    price = PRICES.get(usage.response_model)
    if price is None:
        return None
    total = (
        price.input * usage.input_tokens
        + price.output * usage.output_tokens
        + price.cache_read * usage.cache_read_tokens
        + price.cache_write * usage.cache_write_tokens
    ) / _MILLION
    return total.quantize(_COST_PLACES, rounding=ROUND_HALF_UP)
