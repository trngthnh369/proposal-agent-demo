from __future__ import annotations

import asyncio
import sys

if sys.platform == "win32":
    # psycopg's async mode rejects the default ProactorEventLoop (docs/decisions.md, Windows note).
    def pytest_asyncio_loop_factories(config: object, item: object) -> dict[str, type]:
        return {"selector": asyncio.SelectorEventLoop}
