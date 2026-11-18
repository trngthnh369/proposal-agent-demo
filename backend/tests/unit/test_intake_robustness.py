"""Intake rules on hostile and tricky English: speed, negation scope, cues, number formats."""

from __future__ import annotations

import time

import pytest

from proposal_agent.domain.intake_rules import extract_intake

RIGHT_QUOTE = chr(0x2019)


@pytest.mark.parametrize(
    "text",
    [
        "1" + " " * 19_998 + "x",
        "5" + "\n" * 19_998 + "k",
        "1 " * 9_999,
        "build " * 3_300,
        "no a " * 4_000,
        "on " * 6_600,
        "move " * 4_000,
        "shopify " * 2_500,
        "within " * 2_800,
        "supply " * 2_800,
    ],
    ids=[
        "digit-spaces",
        "digit-newlines",
        "digit-pairs",
        "build",
        "no-a",
        "on",
        "move",
        "platform",
        "within",
        "supply",
    ],
)
def test_extract_intake_is_fast_on_adversarial_briefs(text: str) -> None:
    # Briefs reach 20,000 characters (CC5); every rule must stay near-linear on them.
    started = time.perf_counter()
    extract_intake(text)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("text", "seo", "migration"),
    [
        ("Migrate to Shopify without losing SEO rankings.", True, True),
        ("Move from Magento to Shopify with no loss of SEO.", True, True),
        ("Move to Shopify with no downtime during migration.", False, True),
    ],
)
def test_negation_does_not_swallow_a_real_request(text: str, seo: bool, migration: bool) -> None:
    result = extract_intake(text)
    assert result.seo is seo
    assert ("data_migration" in result.requested_capabilities) is migration


@pytest.mark.parametrize(
    "text",
    [
        "The client doesn't need a mobile app.",
        "They won't need a mobile app.",
        "We do not need any mobile apps.",
        f"The client doesn{RIGHT_QUOTE}t need a mobile app.",
    ],
)
def test_negation_variants(text: str) -> None:
    assert extract_intake(text).out_of_scope_requests == ()


def test_no_longer_need_an_erp_integration() -> None:
    assert extract_intake("We no longer need an ERP integration.").integrations == ()


def test_build_using_a_platform_makes_it_the_target() -> None:
    assert extract_intake("Build our store using Shopify.").target_platform == "shopify"
    assert extract_intake("Create a new store on Shopify Plus.").target_platform == "shopify_plus"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We sell 3 000 skus", None),
        ("-5 skus", None),
        ("50 new products and 5,000 SKUs in total", 5000),
    ],
)
def test_sku_count_edge_formats(text: str, expected: int | None) -> None:
    assert extract_intake(text).sku_count == expected


def test_selling_hardware_is_not_a_hardware_request() -> None:
    assert extract_intake("We sell hardware and need a Shopify store.").out_of_scope_requests == ()
