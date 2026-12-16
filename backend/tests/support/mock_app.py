"""Load `mock-integrations/app.py` in process for the backend integration suite (P5).

The mock is its own uv project; the backend dev group carries the packages its import needs
(fastapi, psycopg, jinja2). It runs over `httpx.ASGITransport`, connected as `mock_svc`, so
the suite exercises the real Postgres store without a second process (a uvicorn subprocess on
Windows would also hit the Proactor loop that async psycopg rejects).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

MOCK_APP_PATH = Path(__file__).resolve().parents[3] / "mock-integrations" / "app.py"
MODULE_NAME = "mock_integrations_app"


def load_mock_module() -> ModuleType:
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    spec = importlib.util.spec_from_file_location(MODULE_NAME, MOCK_APP_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {MOCK_APP_PATH}")
    module = importlib.util.module_from_spec(spec)
    # Registered before exec so pydantic and dataclasses resolve the module's annotations.
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module
