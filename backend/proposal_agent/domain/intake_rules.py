"""Deterministic keyword and regex intake: used in mock mode and as the live-mode fallback.

The rules are English-only on purpose. A brief in another language still yields the platform
names it mentions; everything else is left empty, and retrieval then falls back to lexical or
catalog-baseline mode (CC7), labelled in the UI.

`extract_intake` is total over brief text: every number it captures is bounded in the pattern
and checked against the model limit, so no brief can make it raise.
"""

from __future__ import annotations

import re
from decimal import Decimal

from proposal_agent.domain.schemas import (
    MAX_SKU_COUNT,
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
# Cue priority, highest first (see `_platforms`): direction words ("to", "from") decide on their
# own; an intent verb ("build ... on X") can only fill an empty target; weak source cues ("on",
# "our") can only fill an empty source. The verb forms are present or -ing only, so "we created
# our store using Magento" describes the old store and does not make Magento the target.
_TARGET_CUE = re.compile(rf"\b(?:to|onto|into|new)\s+{_ARTICLE}$", _FLAGS)
_VERB_TARGET_CUE = re.compile(
    rf"\b(?:build|building|launch|launching|set\s+up|setting\s+up|create|creating|develop"
    rf"|developing)\s+(?:\w+\s+){{0,3}}(?:on|using|with)\s+{_ARTICLE}$",
    _FLAGS,
)
_STRONG_SOURCE_CUE = re.compile(
    rf"\b(?:from|off|leaving|currently\s+on|(?:runs?|running|live|lives)\s+on)\s+{_ARTICLE}$",
    _FLAGS,
)
_WEAK_SOURCE_CUE = re.compile(
    rf"\b(?:on|our|run|runs|running|using|current|existing|legacy)\s+{_ARTICLE}$", _FLAGS
)

# Every repeat is bounded: digit runs, so a pasted run of digits cannot build a huge number,
# and the gaps, because two adjacent unbounded `\s*` around an optional group backtrack
# quadratically (a 20,000-space brief took about 30 s).
_SKU = re.compile(
    r"(?<![\d.,-])"
    r"(\d{1,3}(?:,\d{3}){1,3}|\d{1,3}(?:\.\d{3}){1,3}|\d{1,3}(?: \d{3}){1,3}(?!\d)"
    r"|\d{1,9}(?:\.\d{1,3})?)"
    r"\s{0,3}(k\b|thousand\b)?\s{0,3}(?:(?:active|live)\s{1,3})?(?:skus?|products?|items)\b",
    _FLAGS,
)

# "no data migration needed", "we don't need a mobile app": removed before the rules run.
# Only a few filler words may sit between the negation and the noun, so "without losing SEO"
# and "with no loss of SEO" still ask for SEO.
_APOSTROPHE = f"['{chr(0x2019)}]?"
_NEGATED = re.compile(
    rf"\b(?:no\s+need\s+for|no\s+longer\s+need|no|without"
    rf"|(?:do|does|did|would|could)(?:\s+not|n{_APOSTROPHE}t)\s+need"
    rf"|(?:will\s+not|won{_APOSTROPHE}t)\s+need|not\s+(?:need|want|require)"
    rf"|not\s+looking\s+to)\s+"
    rf"(?:to\s+(?:build|develop|create|do)\s+)?"
    rf"(?:(?:a|an|any|the|new|custom|more|data|separate|extra|further|our|own)\s+){{0,2}}"
    rf"(?:migrat\w*|imports?|redesign\w*|themes?|seo|redirects?"
    rf"|(?:(?:native|ios|android|mobile)\s+)*apps?|(?:paid\s+)?ads|hardware"
    rf"|(?:product\s+)?photo\w*|erp|crm|pim)\b",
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
        # A retailer's own "hardware store" is not a request to supply hardware.
        OutOfScopeService.HARDWARE,
        re.compile(
            r"\b(?:(?:supply|supplying|source|procure|provide)\w*\s+(?:\w+\s+){0,2}"
            r"hardware|hardware\s+(?:supply|procurement)|pos\s+terminals?|barcode\s+scanners?"
            r"|receipt\s+printers?)\b",
            _FLAGS,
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
    r"\b(?:migrat\w*|replatform\w*|import(?:s|ed|ing)?|move\w*\s+(?:\w+\s+){0,3}"
    r"(?:catalog|products|customers|data))\b",
    _FLAGS,
)
_THEME = re.compile(
    r"\b(?:themes?|redesign\w*|storefront\s+design|new\s+design|look\s+and\s+feel)\b", _FLAGS
)
_SETUP = re.compile(r"\b(?:new\s+store|launch\w*|store\s+setup|replatform\w*)\b", _FLAGS)

_NUMBER_WORDS = r"\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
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
    asked = _NEGATED.sub(" ", brief)
    source, target = _platforms(brief)
    out_of_scope = tuple(svc for svc, pattern in _OUT_OF_SCOPE if pattern.search(asked))
    # An ERP build request must not also count as an ERP integration.
    integration_text = _ERP_BUILD.sub(" ", asked)
    integrations = tuple(k for k, pattern in _INTEGRATIONS if pattern.search(integration_text))
    seo = bool(_SEO.search(asked))
    deadline_match = _DEADLINE.search(brief)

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

    Pass 1 applies direction cues ("to", "from"); pass 2 lets an intent verb ("build ... on")
    fill an empty target; pass 3 lets weak source cues ("on", "our") fill an empty source. The
    mentions still unassigned fill the remaining slots in text order: with two platforms the
    first is the source; a single platform with no cue is the target (the platform the agency
    builds).
    """
    mentions = sorted(
        (match.start(), platform)
        for platform, pattern in _PLATFORMS
        for match in pattern.finditer(brief)
    )
    cues = [(platform, brief[max(0, start - _CUE_WINDOW) : start]) for start, platform in mentions]
    source: Platform | None = None
    target: Platform | None = None
    for platform, before in cues:
        if target is None and _TARGET_CUE.search(before):
            target = platform
        elif source is None and _STRONG_SOURCE_CUE.search(before):
            source = platform
    if target is None:
        target = next(
            (p for p, before in cues if p != source and _VERB_TARGET_CUE.search(before)), None
        )
    if source is None:
        source = next(
            (p for p, before in cues if p != target and _WEAK_SOURCE_CUE.search(before)), None
        )

    remaining: list[Platform] = []
    for _, platform in mentions:
        if platform not in (source, target) and platform not in remaining:
            remaining.append(platform)
    if source is None and target is None and len(remaining) >= 2:
        return remaining[0], remaining[1]
    for platform in remaining:
        if target is None:
            target = platform
        elif source is None:
            source = platform
    return source, target


def _sku_count(brief: str) -> int | None:
    """Largest SKU count mentioned, ignoring values above the model limit (typos).

    The largest wins because briefs often mention a subset first ("50 new products and 5,000
    SKUs in total").
    """
    counts = [
        count
        for match in _SKU.finditer(brief)
        # A zero count comes from a malformed separator ("1 000.5"), never from a real catalog.
        if 0 < (count := _parse_count(match.group(1), match.group(2))) <= MAX_SKU_COUNT
    ]
    return max(counts, default=None)


def _parse_count(number: str, multiplier: str | None) -> int:
    # Space-grouped thousands are always grouping ("3 000"); with a "k" a dot is a decimal point.
    if " " in number or (multiplier is None and re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", number)):
        number = re.sub(r"[., ]", "", number)
    value = Decimal(number.replace(",", ""))
    if multiplier is not None:
        value *= 1000
    return int(value)
