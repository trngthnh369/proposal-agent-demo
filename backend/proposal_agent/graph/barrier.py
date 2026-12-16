"""Test-only barrier: pauses a run before a chosen node (P6 recovery tests, P8 kill matrix).

Enabled only in test configuration: `Settings.graph_barrier_node` is rejected unless
`TESTING_ENABLED=1`, and `build_graph` refuses a barrier when testing is off. In-process
tests wait on `reached` and call `release()`; P8 kills the paused container instead.
"""

from __future__ import annotations

import asyncio

from proposal_agent.config import Settings
from proposal_agent.graph.state import BARRIER_NODES


class NodeBarrier:
    def __init__(self, node: str) -> None:
        if node not in BARRIER_NODES:
            raise ValueError(f"not a graph node the barrier can pause before: {node}")
        self.node = node
        self.reached = asyncio.Event()
        self._released = asyncio.Event()

    async def wait_before(self, node: str) -> None:
        if node != self.node or self._released.is_set():
            return
        self.reached.set()
        await self._released.wait()

    def release(self) -> None:
        self._released.set()


def barrier_from_settings(settings: Settings) -> NodeBarrier | None:
    if settings.graph_barrier_node is None:
        return None
    return NodeBarrier(settings.graph_barrier_node)
