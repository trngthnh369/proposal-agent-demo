"""Spike 1: the backend dependency set resolves in one environment.

Kept as a regression guard: it fails when an upgrade drops below the recorded versions,
or when crewai lifts its openai<3 cap (then ADR-004's pin can be revisited).
"""

from __future__ import annotations

from importlib.metadata import requires, version

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

RECORDED = {
    "langgraph": "1.2.22",
    "langgraph-checkpoint-postgres": "3.2.1",
    "crewai": "1.15.41",
    "anthropic": "2.10.0",
    "openai": "2.54.0",
    "psycopg": "3.3.9",
    "fastapi": "0.163.2",
}


@pytest.mark.parametrize(("package", "minimum"), sorted(RECORDED.items()))
def test_installed_version_is_at_least_recorded(package: str, minimum: str) -> None:
    assert Version(version(package)) >= Version(minimum)


def test_crewai_caps_openai_below_3() -> None:
    reqs = [Requirement(r) for r in requires("crewai") or []]
    openai_reqs = [r for r in reqs if r.name == "openai" and r.marker is None]
    assert openai_reqs, "crewai no longer depends on openai directly"
    assert not openai_reqs[0].specifier.contains("3.0.0"), (
        "crewai now allows openai 3.x: revisit the openai<3 pin in ADR-004"
    )
