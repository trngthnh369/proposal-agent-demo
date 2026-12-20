"""FastAPI application factory. The lifespan boots the data plane before serving (P3, P6)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from proposal_agent.api.guards import RequestGuards, validation_error_handler
from proposal_agent.api.lifespan import lifespan
from proposal_agent.api.routes import router
from proposal_agent.api.runtime import RuntimeOverrides
from proposal_agent.api.test_hooks import TestPauseController, build_test_router
from proposal_agent.config import Settings, get_settings
from proposal_agent.runs.service import ServiceClosed

DB_PING_TIMEOUT_S = 3

DbPing = Callable[[], Awaitable[bool]]


def get_db_ping(settings: Annotated[Settings, Depends(get_settings)]) -> DbPing:
    async def ping() -> bool:
        try:
            async with await psycopg.AsyncConnection.connect(
                settings.database_url.get_secret_value(), connect_timeout=DB_PING_TIMEOUT_S
            ) as conn:
                await conn.execute("SELECT 1")
        except psycopg.Error:
            return False
        return True

    return ping


async def _startup_lock_alive(app: FastAPI) -> bool:
    """The advisory-lock connection is still usable (P3 note: P6 owns liveness).

    If that connection dropped, the single-executor lock is gone while a separate db ping
    still succeeds; readiness must turn red then.
    """
    conn: psycopg.AsyncConnection | None = getattr(app.state, "db_conn", None)
    if conn is None:
        return True
    if conn.closed or conn.broken:
        return False
    try:
        async with asyncio.timeout(DB_PING_TIMEOUT_S):
            await conn.execute("SELECT 1")
    except (psycopg.Error, TimeoutError):
        return False
    return True


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101 - registered for that type
    error = exc.detail if isinstance(exc.detail, str) else "http_error"
    return JSONResponse({"error": error}, status_code=exc.status_code, headers=exc.headers)


async def _service_closed(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse({"error": "shutting_down"}, status_code=503)


def create_app(
    *, enable_lifespan: bool = True, overrides: RuntimeOverrides | None = None
) -> FastAPI:
    """Build the FastAPI app.

    `enable_lifespan=False` is for tests that only exercise the HTTP layer without the
    advisory lock, alembic upgrade and library seed. `overrides` is the test seam for the
    full lifespan (scratch database, stub embedder, in-process mock service). Production
    wiring always runs the full lifespan with neither.
    """
    # Validate settings now, so a bad configuration (for example live mode without a key)
    # stops the process at startup instead of failing every request.
    settings = overrides.settings if overrides and overrides.settings else get_settings()
    app = FastAPI(
        title="Proposal agent",
        version="0.1.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan if enable_lifespan else None,
    )
    app.state.ready = False
    app.state.overrides = overrides
    app.state.test_pause = None
    app.add_middleware(RequestGuards, max_bytes=settings.request_body_max_bytes)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(ServiceClosed, _service_closed)
    app.include_router(router)
    if settings.testing_enabled:
        pause = TestPauseController()
        app.state.test_pause = pause
        app.include_router(build_test_router(pause))

    @app.get("/api/healthz")
    async def healthz(
        settings: Annotated[Settings, Depends(get_settings)],
        db_ping: Annotated[DbPing, Depends(get_db_ping)],
    ) -> JSONResponse:
        db_ok = await db_ping()
        ready = getattr(app.state, "ready", False) and await _startup_lock_alive(app)
        body = {
            "status": "ok" if (db_ok and ready) else "degraded",
            "mode": settings.app_mode.value,
            "db": "ok" if db_ok else "error",
            "ready": ready,
        }
        return JSONResponse(body, status_code=200 if (db_ok and ready) else 503)

    return app


app = create_app()
