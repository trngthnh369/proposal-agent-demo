"""Request guards for the single-user local demo (CC5): body cap, JSON-only POSTs, safe 422s.

There is no auth by design and no CORS middleware (same origin only). Requiring
`application/json` on every POST, including the bodyless `retry-delivery`, means a page on
another site cannot send a "simple" cross-origin request: a JSON POST needs a CORS preflight,
which this API never answers.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

JSON_MEDIA_TYPE = "application/json"
ERROR_TOO_LARGE = "request_body_too_large"
ERROR_MEDIA_TYPE = "unsupported_media_type"
ERROR_VALIDATION = "request_validation_failed"


async def _send_error(send: Send, status: int, error: str) -> None:
    body = json.dumps({"error": error}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", JSON_MEDIA_TYPE.encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class RequestGuards:
    """Pure ASGI middleware: 413 past `max_bytes` actually read, 415 for non-JSON POSTs."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if scope["method"] == "POST" and scope["path"].startswith("/api/"):
            media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != JSON_MEDIA_TYPE:
                await _send_error(send, 415, ERROR_MEDIA_TYPE)
                return
        declared = headers.get("content-length", "")
        # Bounded length first: int() refuses digit strings past Python's 4300-digit limit.
        if (
            declared.isascii()
            and declared.isdecimal()
            and (len(declared) > 18 or int(declared) > self._max_bytes)
        ):
            await _send_error(send, 413, ERROR_TOO_LARGE)
            return

        received = 0
        started = False
        rejected = False

        async def limited_receive() -> Message:
            # FastAPI turns any exception while reading the body into a 400, so the cap
            # answers 413 itself and tells the app the client went away.
            nonlocal received, started, rejected
            message = await receive()
            if message["type"] == "http.request" and not rejected:
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    rejected = True
                    if not started:
                        started = True
                        await _send_error(send, 413, ERROR_TOO_LARGE)
                    return {"type": "http.disconnect"}
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if rejected:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        await self._app(scope, limited_receive, tracking_send)


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """FastAPI's default 422 echoes the rejected `input` (a 20,000-character brief, for
    example); answer with locations and messages only."""
    errors: list[dict[str, Any]] = []
    if isinstance(exc, RequestValidationError):
        errors = [
            {
                "loc": list(error.get("loc", ())),
                "msg": str(error.get("msg", "")),
                "type": error.get("type"),
            }
            for error in exc.errors()
        ]
    return JSONResponse({"error": ERROR_VALIDATION, "details": errors}, status_code=422)
