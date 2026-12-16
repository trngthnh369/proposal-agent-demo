"""Synthetic services catalog: offered services, baseline estimates, services not offered.

Rates and hours are invented for the demo. Baselines feed the library generator (P2) and the
`catalog_baseline` retrieval mode (CC7), where they are labelled as catalog defaults.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

from proposal_agent.domain.money import round_2dp
from proposal_agent.domain.schemas import (
    Capability,
    Category,
    OutOfScopeService,
    Platform,
    RetrievedLineItem,
)

BASELINE_LABEL = "(catalog baseline)"

OFFERED_TARGET_PLATFORMS: tuple[Platform, ...] = (
    Platform.MAGENTO,
    Platform.SHOPIFY_PLUS,
    Platform.BIGCOMMERCE,
)

PLATFORM_NAMES = MappingProxyType(
    {
        Platform.MAGENTO: "Magento",
        Platform.SHOPIFY: "Shopify",
        Platform.SHOPIFY_PLUS: "Shopify Plus",
        Platform.BIGCOMMERCE: "BigCommerce",
        Platform.WOOCOMMERCE: "WooCommerce",
    }
)

RATES_USD = MappingProxyType(
    {
        Category.SETUP: Decimal("140.00"),
        Category.MIGRATION: Decimal("125.00"),
        Category.THEME: Decimal("130.00"),
        Category.INTEGRATION: Decimal("150.00"),
        Category.SEO: Decimal("120.00"),
        Category.QA: Decimal("100.00"),
        Category.PM: Decimal("135.00"),
    }
)


@dataclass(frozen=True)
class LineTemplate:
    """One standard line of a service; `share` is its part of the service baseline hours."""

    description: str
    share: Decimal


@dataclass(frozen=True)
class Service:
    capability: Capability
    category: Category
    title: str
    description: str
    baseline_hours: Decimal
    lines: tuple[LineTemplate, ...]


def _service(
    capability: Capability,
    category: Category,
    title: str,
    description: str,
    baseline_hours: str,
    *lines: tuple[str, str],
) -> Service:
    templates = tuple(LineTemplate(text, Decimal(share)) for text, share in lines)
    if sum(t.share for t in templates) != Decimal(1):
        raise ValueError(f"line shares of {capability} must add up to 1")
    return Service(capability, category, title, description, Decimal(baseline_hours), templates)


_SERVICES = (
    _service(
        Capability.PLATFORM_SETUP,
        Category.SETUP,
        "Platform setup",
        "Configure the new store: catalog structure, checkout, taxes and staff accounts.",
        "60",
        ("Store configuration and catalog structure", "0.6"),
        ("Checkout, tax and payment settings", "0.4"),
    ),
    _service(
        Capability.DATA_MIGRATION,
        Category.MIGRATION,
        "Data migration",
        "Move products, customers and order history from the current platform.",
        "90",
        ("Product and category import", "0.6"),
        ("Customer and order history import", "0.4"),
    ),
    _service(
        Capability.THEME_BUILD,
        Category.THEME,
        "Theme design and build",
        "Design and build the storefront theme for desktop and mobile.",
        "160",
        ("Theme design", "0.4"),
        ("Theme build and responsive testing", "0.6"),
    ),
    _service(
        Capability.ERP_INTEGRATION,
        Category.INTEGRATION,
        "ERP integration",
        "Connect the store to the existing ERP for orders, inventory and prices.",
        "120",
        ("Order and inventory sync with the ERP", "0.7"),
        ("ERP sync error handling and alerts", "0.3"),
    ),
    _service(
        Capability.CRM_INTEGRATION,
        Category.INTEGRATION,
        "CRM integration",
        "Send customer and order events to the existing CRM.",
        "60",
        ("Customer and order sync to the CRM", "1"),
    ),
    _service(
        Capability.PIM_INTEGRATION,
        Category.INTEGRATION,
        "PIM integration",
        "Feed product data from the existing PIM into the store.",
        "70",
        ("Product data feed from the PIM", "1"),
    ),
    _service(
        Capability.PAYMENT_INTEGRATION,
        Category.INTEGRATION,
        "Payment gateway integration",
        "Connect and test the payment gateway, refunds included.",
        "30",
        ("Payment gateway setup and testing", "1"),
    ),
    _service(
        Capability.SHIPPING_INTEGRATION,
        Category.INTEGRATION,
        "Shipping integration",
        "Connect live shipping rates and fulfilment status updates.",
        "40",
        ("Shipping rates and fulfilment sync", "1"),
    ),
    _service(
        Capability.SEO_MIGRATION,
        Category.SEO,
        "SEO migration",
        "Keep search rankings through the move: redirects, metadata and structured data.",
        "50",
        ("URL redirect map", "0.6"),
        ("Metadata and structured data carry-over", "0.4"),
    ),
    _service(
        Capability.QA,
        Category.QA,
        "Quality assurance",
        "Functional, regression and user acceptance testing before launch.",
        "60",
        ("Functional and regression testing", "0.7"),
        ("User acceptance testing support", "0.3"),
    ),
    _service(
        Capability.PROJECT_MANAGEMENT,
        Category.PM,
        "Project management",
        "Planning, weekly status reporting and launch coordination.",
        "50",
        ("Project management and reporting", "1"),
    ),
)

SERVICES = MappingProxyType({service.capability: service for service in _SERVICES})

# Added to every proposal that has at least one other in-scope service.
STANDARD_CAPABILITIES: tuple[Capability, ...] = (Capability.QA, Capability.PROJECT_MANAGEMENT)

NOT_OFFERED = MappingProxyType(
    {
        OutOfScopeService.ERP_BUILD: "building an ERP system",
        OutOfScopeService.PAID_ADS_MANAGEMENT: "paid ads management",
        OutOfScopeService.HARDWARE: "hardware supply",
        OutOfScopeService.NATIVE_MOBILE_APP: "native mobile apps",
        OutOfScopeService.PRODUCT_PHOTOGRAPHY: "product photography",
    }
)


def capabilities_for_proposal(requested: tuple[Capability, ...]) -> tuple[Capability, ...]:
    """Requested capabilities plus the standard ones, in catalog order.

    An empty request stays empty: QA and project management alone are not a proposal.
    """
    if not requested:
        return ()
    wanted = set(requested) | set(STANDARD_CAPABILITIES)
    return tuple(capability for capability in Capability if capability in wanted)


CATALOG_BASELINE_SOURCE = "catalog_baseline"


def baseline_line_items(capabilities: Sequence[Capability]) -> tuple[RetrievedLineItem, ...]:
    """Catalog default estimates for `capabilities`, labelled as such (CC7 catalog_baseline).

    One line per catalog template, hours = service baseline times the template share, at the
    category's standard rate. Unknown or repeated capabilities are ignored.
    """
    lines: list[RetrievedLineItem] = []
    for capability in dict.fromkeys(capabilities):
        service = SERVICES.get(capability)
        if service is None:
            continue
        for template in service.lines:
            lines.append(
                RetrievedLineItem(
                    source_proposal_id=CATALOG_BASELINE_SOURCE,
                    capability=capability,
                    category=service.category,
                    description=f"{template.description} {BASELINE_LABEL}",
                    hours=round_2dp(service.baseline_hours * template.share),
                    rate=RATES_USD[service.category],
                    score=0.0,
                )
            )
    return tuple(lines)


class CatalogBaselineEstimates:
    """The `retrieval.CatalogBaseline` used for catalog_baseline drafts (P3 seam)."""

    def lines_for(self, capabilities: Sequence[Capability]) -> Sequence[RetrievedLineItem]:
        return baseline_line_items(capabilities)
