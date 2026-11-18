"""Deterministic keyword and regex intake: used in mock mode and as the live-mode fallback.

The rules are English-only on purpose. A brief in another language still yields the platform
names it mentions; everything else is left empty, and retrieval then falls back to lexical or
catalog-baseline mode (CC7), labelled in the UI.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from proposal_agent.domain.schemas import (
    Capability,
    IntakeResult,
    Integration,
    OutOfScopeService,
    Platform,
)
from proposal_agent.domain.text import canonical_text

_FLAGS = re.IGNORECASE

# Shopify Plus is listed before Shopify, and Shopify refuses a following "plus", so one mention
# never counts as both.
_PLATFORMS: tuple[tuple[Platform, re.Pattern[str]], ...] = (
    (Platform.SHOPIFY_PLUS, re.compile(r"\bshopify[\s-]*plus\b", _FLAGS)),
    (Platform.SHOPIFY, re.compile(r"\bshopify\b(?![\s-]*plus\b)", _FLAGS)),
    (Platform.MAGENTO, re.compile(r"\b(?:magento(?:\s*2)?|adobe\s+commerce)\b", _FLAGS)),
    (Platform.BIGCOMMERCE, re.compile(r"\bbig\s?commerce\b", _FLAGS)),
    (Platform.WOOCOMMERCE, re.compile(r"\bwoo\s?commerce\b", _FLAGS)),
)
_CUE_WINDOW = 40
_ARTICLE = r"(?:(?:a|an|the|our|its|their)\s+)?"
_TARGET_CUE = re.compile(rf"\b(?:to|onto|into|new)\s+{_ARTICLE}$", _FLAGS)
_SOURCE_CUE = re.compile(
    rf"\b(?:from|off|on|run|runs|running|using|our|current|currently\s+on|existing|legacy)"
    rf"\s+{_ARTICLE}$",
    _FLAGS,
)

_SKU = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d{1,3}(?:\.\d{3})+|\d+(?:\.\d+)?)\s*(k\b|thousand\b)?"
    r"\s*(?:active\s+|live\s+)?(?:skus?|products?|items)\b",
    _FLAGS,
)

# A request to build an ERP is out of scope; any other ERP mention is an integration.
_ERP_BUILD = re.compile(
    r"\b(?:build|develop|create|write)\w*\s+(?:(?:a|an|our|the|its|their)\s+)?"
    r"(?:(?:own|new|custom|bespoke)\s+)*erp\b",
    _FLAGS,
)
_OUT_OF_SCOPE: tuple[tuple[OutOfScopeService, re.Pattern[str]], ...] = (
    (OutOfScopeService.ERP_BUILD, _ERP_BUILD),
    (
        OutOfScopeService.PAID_ADS_MANAGEMENT,
        re.compile(
            r"\b(?:paid\s+(?:ads|advertising|search|social)|ppc|ad\s+campaigns?"
            r"|run(?:ning)?\s+(?:our\s+|their\s+|the\s+)?ads)\b",
            _FLAGS,
        ),
    ),
    (
        OutOfScopeService.HARDWARE,
        re.compile(
            r"\b(?:hardware|pos\s+terminals?|barcode\s+scanners?|receipt\s+printers?)\b", _FLAGS
        ),
    ),
    (
        OutOfScopeService.NATIVE_MOBILE_APP,
        re.compile(r"\b(?:native\s+)?(?:ios|android|mobile)\s+apps?\b", _FLAGS),
    ),
    (
        OutOfScopeService.PRODUCT_PHOTOGRAPHY,
        re.compile(r"\b(?:product\s+)?photo(?:graphy|\s*shoots?)\b", _FLAGS),
    ),
)

_INTEGRATIONS: tuple[tuple[Integration, re.Pattern[str]], ...] = (
    (Integration.ERP, re.compile(r"\berp\b", _FLAGS)),
    (Integration.CRM, re.compile(r"\bcrm\b", _FLAGS)),
    (Integration.PIM, re.compile(r"\b(?:pim|product\s+information\s+management)\b", _FLAGS)),
    (
        Integration.PAYMENT,
        re.compile(r"\bpayment\s+(?:gateway|provider|processor)s?\b", _FLAGS),
    ),
    (
        Integration.SHIPPING,
        re.compile(
            r"\b(?:shipping\s+(?:rates?|integration|providers?|carriers?)|fulfil?ment|3pl)\b",
            _FLAGS,
        ),
    ),
)
_INTEGRATION_CAPABILITY = {
    Integration.ERP: Capability.ERP_INTEGRATION,
    Integration.CRM: Capability.CRM_INTEGRATION,
    Integration.PIM: Capability.PIM_INTEGRATION,
    Integration.PAYMENT: Capability.PAYMENT_INTEGRATION,
    Integration.SHIPPING: Capability.SHIPPING_INTEGRATION,
}

_SEO = re.compile(r"\b(?:seo|search\s+rankings?|redirects?|organic\s+(?:traffic|search))\b", _FLAGS)
_MIGRATION = re.compile(
    r"\b(?:migrat\w*|replatform\w*|import\w*|move\w*\s+(?:\w+\s+){0,3}"
    r"(?:catalog|products|customers|data))\b",
    _FLAGS,
)
_THEME = re.compile(
    r"\b(?:theme|redesign\w*|storefront\s+design|new\s+design|look\s+and\s+feel)\b", _FLAGS
)
_SETUP = re.compile(r"\b(?:new\s+store|launch\w*|store\s+setup|replatform\w*)\b", _FLAGS)
# "no data migration needed", "without a redesign": removed before the capability rules run.
_NEGATED = re.compile(
    r"\b(?:no|without)\s+(?:\w+\s+){0,2}(?:migrat\w*|import\w*|redesign\w*|theme)\b", _FLAGS
)

_NUMBER_WORDS = r"\d+|one|two|three|four|five|six|eight|ten|twelve"
_MONTHS = r"january|february|march|april|may|june|july|august|september|october|november|december"
_DEADLINE = re.compile(
    rf"\b(?:(?:within|in)\s+(?:{_NUMBER_WORDS})\s+(?:weeks?|months?)"
    rf"|by\s+(?:the\s+)?(?:end\s+of\s+)?(?:q[1-4]|{_MONTHS}|black\s+friday|the\s+holidays)"
    rf"|before\s+(?:black\s+friday|the\s+holidays|{_MONTHS}))\b",
    _FLAGS,
)


def extract_intake(text: str) -> IntakeResult:
    """Extract the structured intake from a brief, deterministically."""
    brief = canonical_text(text)
    source, target = _platforms(brief)
    out_of_scope = tuple(svc for svc, pattern in _OUT_OF_SCOPE if pattern.search(brief))
    # An ERP build request must not also count as an ERP integration.
    integration_text = _ERP_BUILD.sub(" ", brief)
    integrations = tuple(k for k, pattern in _INTEGRATIONS if pattern.search(integration_text))
    seo = bool(_SEO.search(brief))
    deadline_match = _DEADLINE.search(brief)
    asked = _NEGATED.sub(" ", brief)

    wanted: set[Capability] = {_INTEGRATION_CAPABILITY[kind] for kind in integrations}
    if target is not None or _SETUP.search(asked):
        wanted.add(Capability.PLATFORM_SETUP)
    if (source is not None and target is not None and source != target) or _MIGRATION.search(asked):
        wanted.add(Capability.DATA_MIGRATION)
    if _THEME.search(asked):
        wanted.add(Capability.THEME_BUILD)
    if seo:
        wanted.add(Capability.SEO_MIGRATION)

    return IntakeResult(
        source_platform=source,
        target_platform=target,
        sku_count=_sku_count(brief),
        integrations=integrations,
        seo=seo,
        deadline=deadline_match.group(0) if deadline_match else None,
        requested_capabilities=tuple(c for c in Capability if c in wanted),
        out_of_scope_requests=out_of_scope,
    )


def _platforms(brief: str) -> tuple[Platform | None, Platform | None]:
    """Source and target platform from cue words just before each mention.

    Mentions without a cue fill the remaining slots in text order: with two platforms the first
    is the source; a single platform with no cue is the target (the platform the agency builds).
    """
    mentions = sorted(
        (match.start(), platform)
        for platform, pattern in _PLATFORMS
        for match in pattern.finditer(brief)
    )
    source: Platform | None = None
    target: Platform | None = None
    uncued: list[Platform] = []
    for start, platform in mentions:
        before = brief[max(0, start - _CUE_WINDOW) : start]
        if target is None and _TARGET_CUE.search(before):
            target = platform
        elif source is None and _SOURCE_CUE.search(before):
            source = platform
        elif platform not in uncued:
            uncued.append(platform)
    remaining = [p for p in uncued if p not in (source, target)]
    if source is None and target is None and len(remaining) >= 2:
        return remaining[0], remaining[1]
    for platform in remaining:
        if target is None:
            target = platform
        elif source is None:
            source = platform
    return source, target


def _sku_count(brief: str) -> int | None:
    match = _SKU.search(brief)
    if match is None:
        return None
    number, multiplier = match.group(1), match.group(2)
    if multiplier is None and re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", number):
        number = re.sub(r"[.,]", "", number)
    try:
        value = Decimal(number.replace(",", ""))
    except InvalidOperation:  # pragma: no cover - the regex only admits digits and separators
        return None
    if multiplier is not None:
        value *= 1000
    return int(value)
