"""FastAPI application factory. The lifespan boots the data plane before serving (P3)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse

from proposal_agent.api.lifespan import lifespan
from proposal_agent.config import Settings, get_settings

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


def create_app(*, enable_lifespan: bool = True) -> FastAPI:
    """Build the FastAPI app.

    `enable_lifespan=False` is for tests that only exercise the HTTP layer without the
    advisory lock, alembic upgrade and library seed. Production wiring always runs the full
    lifespan.
    """
    # Validate settings now, so a bad configuration (for example live mode without a key)
    # stops the process at startup instead of failing every request.
    get_settings()
    app = FastAPI(
        title="Proposal agent",
        version="0.1.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan if enable_lifespan else None,
    )
    app.state.ready = False

    @app.get("/api/healthz")
    async def healthz(
        settings: Annotated[Settings, Depends(get_settings)],
        db_ping: Annotated[DbPing, Depends(get_db_ping)],
    ) -> JSONResponse:
        db_ok = await db_ping()
        ready = getattr(app.state, "ready", False)
        body = {
            "status": "ok" if (db_ok and ready) else "degraded",
            "mode": settings.app_mode.value,
            "db": "ok" if db_ok else "error",
            "ready": ready,
        }
        return JSONResponse(body, status_code=200 if (db_ok and ready) else 503)

    return app


app = create_app()
