"""Mock Jira and CRM endpoints (P1 skeleton; records and idempotency arrive in P4).

The reviewer's browser reaches this service only through the web proxy at `/mock/`, which
allows GET and denies everything else, including the `/_fail_next` fault switch.
"""

from __future__ import annotations

from fastapi import FastAPI, Response
from fastapi.responses import HTMLResponse

app = FastAPI(title="Mock integrations", docs_url=None, redoc_url=None, openapi_url=None)

PAYLOAD_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Mock integrations</title></head>
<body>
<h1>Mock Jira and CRM payloads</h1>
<p>No records yet. Approved proposals create records here.</p>
</body>
</html>
"""


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def payload_page() -> str:
    return PAYLOAD_PAGE


@app.post("/_fail_next", status_code=204)
async def fail_next() -> Response:
    # Fault injection for tests (P4). Reachable on the internal network only.
    return Response(status_code=204)
