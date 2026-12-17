"""Export the API's OpenAPI document for the frontend's generated types (P6, P7).

    python -m proposal_agent.cli.export_openapi            # write frontend/openapi.json
    python -m proposal_agent.cli.export_openapi --check    # exit 1 when the file is stale

Builds the app without its lifespan, so no database or model is needed; settings are still
validated (the demo passwords come from `demo-credentials.conf`, as for the tests).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from proposal_agent.api.app import create_app

DEFAULT_OUT = Path(__file__).resolve().parents[3] / "frontend" / "openapi.json"


def openapi_document() -> dict[str, Any]:
    return create_app(enable_lifespan=False).openapi()


def render(document: dict[str, Any]) -> str:
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true", help="fail if the file is stale")
    args = parser.parse_args(argv)
    text = render(openapi_document())
    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.exists() else ""
        if current != text:
            sys.stderr.write(f"{args.out} is stale; run python -m {__spec__.name}\n")
            return 1
        return 0
    args.out.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
