"""What the lifespan builds and the routes use, plus the injection seam for tests."""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from fastapi import HTTPException, Request
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from proposal_agent.config import Settings
from proposal_agent.embeddings import Embedder
from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.llm.provider import LLMProvider
from proposal_agent.runs.driver import RunDriver
from proposal_agent.runs.reconciler import ReconcileReport
from proposal_agent.runs.review import ReviewService
from proposal_agent.runs.service import RunService


@dataclass(frozen=True)
class RuntimeOverrides:
    """Test seam: replaces what the lifespan would otherwise build from settings.

    Production never sets it (`create_app()` without overrides). Tests pass a scratch
    database's settings, the stub embedder, a scripted provider, an HTTP client bound to the
    in-process mock service and a graph barrier.
    """

    settings: Settings | None = None
    embedder: Embedder | None = None
    provider: LLMProvider | None = None
    delivery_http: httpx.AsyncClient | None = None
    barrier: NodeBarrier | None = None


@dataclass(frozen=True)
class Runtime:
    settings: Settings
    pool: AsyncConnectionPool[AsyncConnection]
    driver: RunDriver
    service: RunService
    review: ReviewService
    embedder: Embedder
    corpus_version: str
    recovery: ReconcileReport


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime | None = getattr(request.app.state, "runtime", None)
    if runtime is None or not getattr(request.app.state, "ready", False):
        raise HTTPException(status_code=503, detail="not_ready")
    return runtime
