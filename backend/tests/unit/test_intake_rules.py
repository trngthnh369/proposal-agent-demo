from __future__ import annotations

from typing import Any

import pytest
from data_files import ALL_BRIEFS, EVAL_BRIEFS, SAMPLE_BRIEFS

from proposal_agent.domain.intake_rules import extract_intake
from proposal_agent.domain.schemas import SampleBrief

# Expected intake per committed brief (exclude_defaults form). The texts are frozen after P2:
# P3 embeds them and P7 reuses them with fault flags.
EXPECTED: dict[str, dict[str, Any]] = {
    "sample-01": {
        "source_platform": "magento",
        "target_platform": "shopify_plus",
        "sku_count": 5000,
        "integrations": ["erp"],
        "seo": True,
        "deadline": "within 16 weeks",
        "requested_capabilities": [
            "platform_setup",
            "data_migration",
            "erp_integration",
            "seo_migration",
        ],
    },
    "sample-02": {
        "source_platform": "woocommerce",
        "target_platform": "bigcommerce",
        "sku_count": 1200,
        "integrations": ["payment", "shipping"],
        "deadline": "by end of Q3",
        "requested_capabilities": [
            "platform_setup",
            "data_migration",
            "theme_build",
            "payment_integration",
            "shipping_integration",
        ],
    },
    "sample-03": {
        "source_platform": "shopify_plus",
        "sku_count": 800,
        "integrations": ["crm", "pim"],
        "requested_capabilities": ["theme_build", "crm_integration", "pim_integration"],
    },
    "sample-04": {
        "source_platform": "magento",
        "target_platform": "bigcommerce",
        "sku_count": 12000,
        "integrations": ["erp", "crm"],
        "seo": True,
        "deadline": "in 6 months",
        "requested_capabilities": [
            "platform_setup",
            "data_migration",
            "erp_integration",
            "crm_integration",
            "seo_migration",
        ],
    },
    "sample-05": {
        "source_platform": "bigcommerce",
        "sku_count": 2500,
        "seo": True,
        "deadline": "before Black Friday",
        "requested_capabilities": ["theme_build", "seo_migration"],
    },
    "eval-01": {
        "source_platform": "shopify",
        "target_platform": "magento",
        "sku_count": 7500,
        "integrations": ["erp"],
        "seo": True,
        "deadline": "within 5 months",
        "requested_capabilities": [
            "platform_setup",
            "data_migration",
            "erp_integration",
            "seo_migration",
        ],
    },
    "eval-02": {
        "source_platform": "woocommerce",
        "target_platform": "bigcommerce",
        "sku_count": 3200,
        "requested_capabilities": ["platform_setup", "data_migration", "theme_build"],
        "out_of_scope_requests": ["paid_ads_management"],
    },
    "eval-03": {
        "source_platform": "magento",
        "target_platform": "shopify_plus",
        "sku_count": 900,
        "integrations": ["payment"],
        "requested_capabilities": ["platform_setup", "data_migration", "payment_integration"],
        "out_of_scope_requests": ["hardware"],
    },
    "eval-04": {"out_of_scope_requests": ["native_mobile_app", "product_photography"]},
    "eval-05": {"target_platform": "shopify_plus", "requested_capabilities": ["platform_setup"]},
    # Non-English: platform names and "ERP" are still found; the Spanish SKU count and
    # deadline are not (English-only rules, by design).
    "eval-06": {
        "source_platform": "magento",
        "target_platform": "shopify_plus",
        "integrations": ["erp"],
        "requested_capabilities": ["platform_setup", "data_migration", "erp_integration"],
    },
    "eval-07": {
        "source_platform": "magento",
        "target_platform": "bigcommerce",
        "sku_count": 4400,
        "integrations": ["pim", "shipping"],
        "seo": True,
        "requested_capabilities": [
            "platform_setup",
            "data_migration",
            "pim_integration",
            "shipping_integration",
            "seo_migration",
        ],
    },
    "eval-08": {
        "source_platform": "shopify_plus",
        "sku_count": 650,
        "integrations": ["crm"],
        "requested_capabilities": ["theme_build", "crm_integration"],
    },
    "eval-09": {
        "source_platform": "bigcommerce",
        "target_platform": "magento",
        "sku_count": 50000,
        "integrations": ["erp", "pim", "payment"],
        "seo": True,
        "deadline": "by end of Q2",
        "requested_capabilities": [
            "platform_setup",
            "data_migration",
            "erp_integration",
            "pim_integration",
            "payment_integration",
            "seo_migration",
        ],
    },
    "eval-10": {
        "source_platform": "woocommerce",
        "target_platform": "shopify_plus",
        "sku_count": 900,
        "deadline": "within 8 weeks",
        "requested_capabilities": ["platform_setup", "data_migration"],
    },
}


def test_every_committed_brief_has_an_expectation() -> None:
    assert sorted(b.id for b in ALL_BRIEFS) == sorted(EXPECTED)


@pytest.mark.parametrize("brief", ALL_BRIEFS, ids=lambda b: b.id)
def test_intake_rules_on_committed_briefs(brief: SampleBrief) -> None:
    result = extract_intake(brief.text)
    assert result.model_dump(mode="json", exclude_defaults=True) == EXPECTED[brief.id]


def test_brief_set_has_the_required_shapes() -> None:
    assert len(SAMPLE_BRIEFS) >= 5
    assert len(EVAL_BRIEFS) == 10
    eval_results = {b.id: extract_intake(b.text) for b in EVAL_BRIEFS}
    mixed = [
        i for i, r in eval_results.items() if r.out_of_scope_requests and r.requested_capabilities
    ]
    only_out = [
        i
        for i, r in eval_results.items()
        if r.out_of_scope_requests and not r.requested_capabilities
    ]
    assert len(mixed) >= 2
    assert len(only_out) >= 1
    # Sample briefs feed the zero-advisory criterion, so none asks for out-of-scope work.
    assert not any(extract_intake(b.text).out_of_scope_requests for b in SAMPLE_BRIEFS)
    assert all(20 <= len(b.text) <= 20_000 for b in (*SAMPLE_BRIEFS, *EVAL_BRIEFS))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We have 5k SKUs", 5000),
        ("about 1.5k products", 1500),
        ("4,000 products", 4000),
        ("3.000 products", 3000),
        ("12 thousand items", 12000),
        ("650 live SKUs", 650),
        ("300 changed URLs", None),
    ],
)
def test_sku_count_formats(text: str, expected: int | None) -> None:
    assert extract_intake(text).sku_count == expected


def test_erp_build_is_out_of_scope_and_not_an_integration() -> None:
    result = extract_intake("Please build a custom ERP for our warehouse team.")
    assert result.out_of_scope_requests == ("erp_build",)
    assert result.integrations == ()


def test_erp_build_and_erp_sync_in_one_brief_count_as_both() -> None:
    result = extract_intake("Keep the ERP sync for orders, and develop our own new ERP later.")
    assert result.out_of_scope_requests == ("erp_build",)
    assert result.integrations == ("erp",)


def test_negated_work_is_not_requested() -> None:
    result = extract_intake("Our Shopify Plus store needs CRM sync, no data migration needed.")
    assert "data_migration" not in result.requested_capabilities


def test_shopify_and_shopify_plus_are_distinct() -> None:
    result = extract_intake("Move from Shopify to Shopify Plus.")
    assert (result.source_platform, result.target_platform) == ("shopify", "shopify_plus")


def test_a_single_platform_without_a_cue_is_the_target() -> None:
    assert extract_intake("Magento build for a toy shop").target_platform == "magento"


def test_brief_with_no_signal_yields_an_empty_intake() -> None:
    result = extract_intake("Hello, we would like to talk about something next week.")
    assert result.model_dump(exclude_defaults=True) == {}
