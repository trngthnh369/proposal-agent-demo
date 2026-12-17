"""The real P6 app on a scratch database, for API, recovery, budget and SSE tests.

`AppEnv.running(...)` enters the app's full lifespan (advisory lock, migration, checkpointer,
seed, runtime, reconciler) with `RuntimeOverrides`: the scratch database's settings, the
stub embedder, an optional scripted provider and graph barrier, and an HTTP client bound to
`mock-integrations/app.py` running in process as `mock_svc`. Leaving the context is a
process stop: run tasks are cancelled and nothing is written. Entering it again is a restart.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import psycopg
from fastapi import FastAPI
from pydantic import SecretStr

from proposal_agent.api.app import create_app
from proposal_agent.api.runtime import Runtime, RuntimeOverrides
from proposal_agent.config import Settings
from proposal_agent.embeddings import Embedder, StubEmbedder
from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.llm.provider import LLMProvider
from support.mock_app import load_mock_module
from support.pg import ScratchDb, mock_password, url_with

DIM = 16
STUB_EMBEDDER = StubEmbedder(dimension=DIM)
TOKEN = "integration-credential"  # noqa: S105 - a test value, not a secret
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MOCK = load_mock_module()
TERMINAL = frozenset({"completed", "rejected", "failed"})


class GatedTransport(httpx.AsyncBaseTransport):
    """Wraps the mock app's transport: can hold requests to a path, or report not ready."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.hold_path: str | None = None
        self.hold_after = 0
        self.released = asyncio.Event()
        self.held = asyncio.Event()
        self.healthz_failures = 0
        self.healthz_calls = 0
        self.delay_s = 0.0
        self.seen: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/healthz":
            self.healthz_calls += 1
            if self.healthz_failures > 0:
                self.healthz_failures -= 1
                return httpx.Response(503)
        else:
            self.seen.append(path)
        if path == self.hold_path:
            if self.hold_after > 0:
                self.hold_after -= 1
            else:
                self.held.set()
                await self.released.wait()
        if self.delay_s and path != "/healthz":
            await asyncio.sleep(self.delay_s)
        return await self._inner.handle_async_request(request)


@dataclass
class AppEnv:
    scratch_db: ScratchDb
    mock_transport: httpx.AsyncBaseTransport
    gate: GatedTransport = field(init=False)

    def __post_init__(self) -> None:
        self.gate = GatedTransport(self.mock_transport)

    def settings(self, **updates: Any) -> Settings:
        values: dict[str, Any] = {
            "testing_enabled": True,
            "integrations_base_url": "http://mock",
            "mock_service_token": SecretStr(TOKEN),
            "delivery_backoff_s": 0.0,
            "delivery_backoff_max_s": 0.0,
            "delivery_ready_poll_s": 0.05,
            "active_time_persist_s": 0.2,
            "sse_poll_s": 0.05,
        }
        values.update(updates)
        return self.scratch_db.settings().model_copy(update=values)

    @asynccontextmanager
    async def running(
        self,
        *,
        provider: LLMProvider | None = None,
        barrier: NodeBarrier | None = None,
        embedder: Embedder = STUB_EMBEDDER,
        **settings: Any,
    ) -> AsyncIterator[Client]:
        async with httpx.AsyncClient(
            transport=self.gate, base_url="http://mock", follow_redirects=False
        ) as delivery_http:
            app = create_app(
                overrides=RuntimeOverrides(
                    settings=self.settings(**settings),
                    embedder=embedder,
                    provider=provider,
                    delivery_http=delivery_http,
                    barrier=barrier,
                )
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as http,
            ):
                yield Client(app=app, http=http, pool=app.state.runtime.pool)

    async def rows(self, query: str, *params: object) -> list[tuple[Any, ...]]:
        async with await psycopg.AsyncConnection.connect(
            self.scratch_db.url, autocommit=True
        ) as conn:
            cur = await conn.execute(query, params)
            return await cur.fetchall() if cur.description else []

    async def status(self, run_id: str) -> str:
        ((status,),) = await self.rows("SELECT status FROM runs WHERE id = %s", run_id)
        return str(status)

    async def mock_records(self, run_id: str) -> list[tuple[str, str]]:
        rows = await self.rows(
            "SELECT target, external_id FROM mock.records WHERE run_id = %s ORDER BY id", run_id
        )
        return [(r[0], r[1]) for r in rows]

    async def events(self, run_id: str) -> list[str]:
        rows = await self.rows("SELECT type FROM run_events WHERE run_id = %s ORDER BY seq", run_id)
        return [r[0] for r in rows]


@dataclass
class Client:
    app: FastAPI
    http: httpx.AsyncClient
    pool: Any

    @property
    def runtime(self) -> Runtime:
        runtime: Runtime = self.app.state.runtime
        return runtime

    async def create(self, brief: str, fault: str | None = None) -> str:
        body: dict[str, Any] = {"brief": brief}
        if fault is not None:
            body["fault"] = fault
        response = await self.http.post("/api/runs", json=body)
        assert response.status_code == 202, response.text
        return str(response.json()["run_id"])

    async def run(self, run_id: str) -> dict[str, Any]:
        response = await self.http.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        return dict(response.json())

    async def wait_for(
        self, run_id: str, statuses: Iterable[str], timeout_s: float = 90.0
    ) -> dict[str, Any]:
        wanted = set(statuses)
        async with asyncio.timeout(timeout_s):
            while True:
                view = await self.run(run_id)
                if view["status"] in wanted:
                    return view
                await asyncio.sleep(0.1)

    async def review(self, run_id: str, version: int = 1, **fields: Any) -> httpx.Response:
        body: dict[str, Any] = {
            "expected_version": version,
            "submission_id": str(uuid.uuid4()),
            "decision": "approve",
        }
        body.update(fields)
        return await self.http.post(f"/api/runs/{run_id}/review", json=body)


async def wait_until(predicate: Callable[[], Awaitable[bool]], timeout_s: float = 30.0) -> None:
    """Poll a condition that lives outside this task (database rows, a server flag)."""
    async with asyncio.timeout(timeout_s):
        while not await predicate():  # noqa: ASYNC110 - polls external state, no event to await
            await asyncio.sleep(0.05)


@asynccontextmanager
async def app_env(scratch_db: ScratchDb, dim: int = DIM) -> AsyncIterator[AppEnv]:
    """Migrate the scratch database, start the mock service on it, yield the env."""
    scratch_db.migrate(dim)
    mock_conninfo = url_with(scratch_db.url, username="mock_svc", password=mock_password())
    mock_app = MOCK.create_app(
        MOCK.MockConfig(conninfo=mock_conninfo, service_token=TOKEN, faults_enabled=True)
    )
    async with mock_app.router.lifespan_context(mock_app):
        yield AppEnv(scratch_db=scratch_db, mock_transport=httpx.ASGITransport(app=mock_app))
