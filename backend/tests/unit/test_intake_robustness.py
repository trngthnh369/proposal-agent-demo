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
        ("We sell 3 000 skus", 3000),
        ("2 400 products, about 1 200 more later", 2400),
        # Known limit: "phase 2 400 SKUs" reads as 2,400 (same shape as "3 000 SKUs").
        ("In 2024 800 SKUs were added", 800),
        ("-5 skus", None),
        ("1 000.5 skus", None),
        ("000 000 skus", None),
        ("50 new products and 5,000 SKUs in total", 5000),
    ],
)
def test_sku_count_edge_formats(text: str, expected: int | None) -> None:
    assert extract_intake(text).sku_count == expected


def test_selling_hardware_is_not_a_hardware_request() -> None:
    assert extract_intake("We sell hardware and need a Shopify store.").out_of_scope_requests == ()


@pytest.mark.parametrize(
    ("text", "source", "target"),
    [
        (
            "We created our store using Magento years ago and now want to move to Shopify.",
            "magento",
            "shopify",
        ),
        (
            "Our agency developed the site with Magento. We want to migrate to Shopify Plus.",
            "magento",
            "shopify_plus",
        ),
        ("We developed our store on Magento in 2019 and want Shopify.", "magento", "shopify"),
        (
            "Our current store was created with WooCommerce; migrate to Shopify.",
            "woocommerce",
            "shopify",
        ),
        ("Create a migration plan with Magento to Shopify", "magento", "shopify"),
        (
            "Our developers created a custom module with Magento 2; we plan to move to BigCommerce",
            "magento",
            "bigcommerce",
        ),
    ],
)
def test_past_tense_build_verbs_do_not_steal_the_target(
    text: str, source: str, target: str
) -> None:
    result = extract_intake(text)
    assert (result.source_platform, result.target_platform) == (source, target)


def test_negated_erp_build_and_migration() -> None:
    erp = extract_intake("We don't need to build an ERP, just a theme refresh.")
    assert erp.out_of_scope_requests == ()
    assert (
        "data_migration"
        not in extract_intake("Not looking to migrate; we want a redesign.").requested_capabilities
    )
