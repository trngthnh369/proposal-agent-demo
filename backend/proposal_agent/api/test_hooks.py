"""Test-only pause hooks for compose-level kill and fault tests (P8).

Mounted only when `TESTING_ENABLED=1` and excluded from OpenAPI. Hardening tests call these
routes inside the compose network via `docker compose exec`; nginx never proxies `/_test/`.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, Response

from proposal_agent.graph.state import BARRIER_NODES


class PausePoint(StrEnum):
    BEFORE_START_SEGMENT = "before_start_segment"
    BEFORE_PROJECT = "before_project"
    AFTER_REVIEW_CLAIM = "after_review_claim"
    AFTER_RETRY_DELIVERY_CLAIM = "after_retry_delivery_claim"
    AFTER_BEGIN_DELIVERY = "after_begin_delivery"
    AFTER_EPIC_DELIVERY = "after_epic_delivery"


_VALID_NODE_POINTS = frozenset(f"before_node:{node}" for node in BARRIER_NODES)
_VALID_ENUM_POINTS = frozenset(point.value for point in PausePoint)
VALID_PAUSE_POINTS = _VALID_ENUM_POINTS | _VALID_NODE_POINTS


def is_valid_pause_point(point: str) -> bool:
    return point in VALID_PAUSE_POINTS


class TestPauseController:
    """Single-slot async gate that holds a run at one named seam until released."""

    __test__ = False

    def __init__(self) -> None:
        self._target: str | None = None
        self._run_id: str | None = None
        self._reached = False
        self._released = asyncio.Event()
        self._released.set()

    def arm(self, point: str) -> None:
        if not is_valid_pause_point(point):
            raise ValueError(f"invalid pause point: {point}")
        self._target = point
        self._run_id = None
        self._reached = False
        self._released = asyncio.Event()

    def disarm(self) -> None:
        self._target = None
        self._released.set()

    def status(self) -> dict[str, Any]:
        return {
            "point": self._target,
            "reached": self._reached,
            "run_id": self._run_id,
        }

    async def wait_if(self, point: str, run_id: str | None = None) -> None:
        if self._target != point or self._released.is_set():
            return
        self._run_id = run_id
        self._reached = True
        await self._released.wait()


def build_test_router(controller: TestPauseController) -> APIRouter:
    """Build `/_test/pause` routes (must only be mounted with `TESTING_ENABLED=1`)."""
    router = APIRouter(prefix="/_test", include_in_schema=False)

    @router.post("/pause", status_code=204)
    async def arm_pause(point: str = Query(..., min_length=1, max_length=64)) -> Response:
        if not is_valid_pause_point(point):
            return JSONResponse({"error": "invalid_pause_point"}, status_code=422)
        controller.arm(point)
        return Response(status_code=204)

    @router.delete("/pause", status_code=204)
    async def disarm_pause() -> Response:
        controller.disarm()
        return Response(status_code=204)

    @router.get("/pause")
    async def pause_status() -> JSONResponse:
        return JSONResponse(controller.status())

    return router
