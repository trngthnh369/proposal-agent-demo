"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse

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


def create_app() -> FastAPI:
    # Validate settings now, so a bad configuration (for example live mode without a key)
    # stops the process at startup instead of failing every request.
    get_settings()
    app = FastAPI(
        title="Proposal agent",
        version="0.1.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    @app.get("/api/healthz")
    async def healthz(
        settings: Annotated[Settings, Depends(get_settings)],
        db_ping: Annotated[DbPing, Depends(get_db_ping)],
    ) -> JSONResponse:
        db_ok = await db_ping()
        body = {
            "status": "ok" if db_ok else "degraded",
            "mode": settings.app_mode.value,
            "db": "ok" if db_ok else "error",
        }
        return JSONResponse(body, status_code=200 if db_ok else 503)

    return app


app = create_app()
