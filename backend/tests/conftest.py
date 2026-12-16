from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# The demo-only database passwords live in one tracked file, `demo-credentials.conf` at the
# repo root (CC4). Load it before any test module imports the app, so Settings finds them in
# the environment; a value already set in the environment (CI, a developer shell) wins.
DEMO_CREDENTIALS = Path(__file__).resolve().parents[2] / "demo-credentials.conf"
for line in DEMO_CREDENTIALS.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#"):
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())

if sys.platform == "win32":
    # psycopg's async mode rejects the default ProactorEventLoop (docs/decisions.md, Windows note).
    def pytest_asyncio_loop_factories(config: object, item: object) -> dict[str, type]:
        return {"selector": asyncio.SelectorEventLoop}
