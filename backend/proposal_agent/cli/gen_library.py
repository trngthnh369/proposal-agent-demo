"""Generate the synthetic proposal library: `data/library/L001.json` ... (seeded, reproducible).

Clients are obviously fictional ("<word> <word> Demo Store"). Hours per line are drawn around
the catalog baselines on an integer grid and computed in Decimal, so the same seed writes
byte-identical files on every OS. Summary and assumption prose are placeholders until P3.

    uv run python -m proposal_agent.cli.gen_library            # write
    uv run python -m proposal_agent.cli.gen_library --check    # exit 1 if files are stale

Run it from a source checkout (the default output is <repo>/data/library) or pass --out.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from proposal_agent.domain.catalog import (
    OFFERED_TARGET_PLATFORMS,
    RATES_USD,
    SERVICES,
    capabilities_for_proposal,
)
from proposal_agent.domain.schemas import (
    Capability,
    LibraryProposal,
    LineItem,
    Platform,
    Proposal,
    ScopeItem,
)
from proposal_agent.domain.totals import compute_totals

DEFAULT_SEED = 20261117
DEFAULT_COUNT = 25
DEFAULT_OUT = Path(__file__).resolve().parents[3] / "data" / "library"
FILE_PATTERN = re.compile(r"^L\d{3}\.json$")
PROSE_PLACEHOLDER = "[prose pending: written in P3]"

SOURCE_PLATFORMS = (
    Platform.MAGENTO,
    Platform.SHOPIFY,
    Platform.BIGCOMMERCE,
    Platform.WOOCOMMERCE,
)
INDUSTRIES = (
    "apparel",
    "home goods",
    "outdoor gear",
    "pet supplies",
    "beauty",
    "furniture",
    "sporting goods",
    "kitchenware",
    "toys",
    "garden supplies",
)
NAME_FIRST = (
    "Amber", "Birch", "Cobalt", "Dune", "Ember", "Fern", "Granite", "Harbor", "Iris", "Juniper",
    "Kestrel", "Lumen", "Maple", "Nimbus", "Orchid", "Pebble", "Quill", "Russet", "Sable",
    "Thistle",
)  # fmt: skip
NAME_SECOND = (
    "Kettle", "Lantern", "Meadow", "Anchor", "Compass", "Willow", "Summit", "Harvest", "Prism",
    "Canyon",
)  # fmt: skip
OPTIONAL_CAPABILITIES = (
    (Capability.THEME_BUILD, 70),
    (Capability.SEO_MIGRATION, 60),
)
INTEGRATION_CAPABILITIES = (
    Capability.ERP_INTEGRATION,
    Capability.CRM_INTEGRATION,
    Capability.PIM_INTEGRATION,
    Capability.PAYMENT_INTEGRATION,
    Capability.SHIPPING_INTEGRATION,
)
# Hours factor drawn as an integer percentage, so no float ever reaches the data.
FACTOR_MIN_PCT = 70
FACTOR_MAX_PCT = 140
HALF_HOUR = Decimal("0.5")


def _hours(baseline: Decimal, share: Decimal, factor_pct: int) -> Decimal:
    raw = baseline * share * Decimal(factor_pct) / 100
    halves = (raw / HALF_HOUR).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return max(halves * HALF_HOUR, Decimal(1))


def _capabilities(rng: random.Random) -> tuple[Capability, ...]:
    wanted = [Capability.PLATFORM_SETUP, Capability.DATA_MIGRATION]
    wanted += [cap for cap, pct in OPTIONAL_CAPABILITIES if rng.randrange(100) < pct]
    wanted += rng.sample(INTEGRATION_CAPABILITIES, rng.randrange(3))
    return capabilities_for_proposal(tuple(wanted))


def generate_library(seed: int = DEFAULT_SEED, count: int = DEFAULT_COUNT) -> list[LibraryProposal]:
    """Build `count` library proposals from one seeded random stream."""
    rng = random.Random(seed)  # noqa: S311 - reproducible synthetic data, not security
    names = [f"{first} {second}" for first in NAME_FIRST for second in NAME_SECOND]
    if count > len(names):
        raise ValueError(f"count must not exceed {len(names)}")
    chosen_names = rng.sample(names, count)
    library = []
    for index in range(count):
        source = rng.choice(SOURCE_PLATFORMS)
        target = rng.choice([p for p in OFFERED_TARGET_PLATFORMS if p is not source])
        sku_count = rng.randrange(5, 201) * 100
        industry = rng.choice(INDUSTRIES)
        scope_items: list[ScopeItem] = []
        line_items: list[LineItem] = []
        capability_by_scope: dict[str, Capability] = {}
        for capability in _capabilities(rng):
            service = SERVICES[capability]
            scope_id = f"S{len(scope_items) + 1}"
            scope_items.append(
                ScopeItem(id=scope_id, title=service.title, description=service.description)
            )
            capability_by_scope[scope_id] = capability
            for template in service.lines:
                factor = rng.randint(FACTOR_MIN_PCT, FACTOR_MAX_PCT)
                line_items.append(
                    LineItem(
                        id=f"L{len(line_items) + 1}",
                        scope_item_id=scope_id,
                        category=service.category,
                        description=template.description,
                        hours=_hours(service.baseline_hours, template.share, factor),
                        rate=RATES_USD[service.category],
                    )
                )
        proposal = Proposal(
            summary=PROSE_PLACEHOLDER,
            scope_items=tuple(scope_items),
            line_items=tuple(line_items),
            assumptions=(PROSE_PLACEHOLDER,),
            risks=(),
            exclusions=("Third-party licence and hosting fees.",),
            stated_totals=compute_totals(line_items),
        )
        library.append(
            LibraryProposal(
                id=f"L{index + 1:03d}",
                client_name=f"{chosen_names[index]} Demo Store",
                industry=industry,
                source_platform=source,
                target_platform=target,
                sku_count=sku_count,
                capability_by_scope_item=capability_by_scope,
                proposal=proposal,
                prose_status="placeholder",
            )
        )
    return library


def render(entry: LibraryProposal) -> bytes:
    """Stable JSON bytes: UTF-8, two-space indent, LF, trailing newline."""
    text = json.dumps(entry.model_dump(mode="json"), indent=2, ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def rendered_files(seed: int, count: int) -> dict[str, bytes]:
    return {f"{entry.id}.json": render(entry) for entry in generate_library(seed, count)}


def write_library(out_dir: Path, seed: int = DEFAULT_SEED, count: int = DEFAULT_COUNT) -> None:
    """Write the library and remove stale generated files (only names matching L###.json)."""
    files = rendered_files(seed, count)
    out_dir.mkdir(parents=True, exist_ok=True)
    for path in out_dir.iterdir():
        if FILE_PATTERN.match(path.name) and path.name not in files:
            path.unlink()
    for name, content in files.items():
        (out_dir / name).write_bytes(content)


def stale_files(out_dir: Path, seed: int = DEFAULT_SEED, count: int = DEFAULT_COUNT) -> list[str]:
    """Names whose content differs from a fresh generation, plus missing and extra files."""
    files = rendered_files(seed, count)
    existing = (
        {p.name for p in out_dir.iterdir() if FILE_PATTERN.match(p.name)}
        if out_dir.is_dir()
        else set()
    )
    stale = [
        name
        for name, content in files.items()
        if name not in existing or (out_dir / name).read_bytes() != content
    ]
    return sorted(stale + sorted(existing - set(files)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true", help="exit 1 if the files are stale")
    args = parser.parse_args(argv)
    if not args.out.parent.is_dir():
        # The default path assumes a source checkout; an installed package has no data/ dir.
        parser.error(f"{args.out.parent} does not exist: run from a source checkout or pass --out")
    if args.check:
        stale = stale_files(args.out, args.seed, args.count)
        for name in stale:
            print(f"stale: {name}", file=sys.stderr)
        return 1 if stale else 0
    write_library(args.out, args.seed, args.count)
    print(f"wrote {args.count} proposals to {args.out} (seed {args.seed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
