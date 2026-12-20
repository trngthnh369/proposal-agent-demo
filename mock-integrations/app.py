"""Mock Jira and CRM endpoints with durable records and idempotency (P5, CC4).

- `POST /rest/api/3/issue` (Jira-like: an epic, or a task under an epic) and
  `POST /webhooks/deal` (CRM deal update) need the service credential
  (`Authorization: Bearer <MOCK_SERVICE_TOKEN>`) and an `Idempotency-Key` header.
- A record and its idempotency entry are written in one transaction in the `mock` schema,
  as the `mock_svc` role (it can touch nothing else). The same key with the same request
  fingerprint returns the stored response and external id, also for a racing duplicate (the
  loser re-reads after the unique conflict); the same key with another fingerprint is 422.
- `GET /` lists stored payloads, filterable by `run_id`; every value is autoescaped (CC6).
- `POST /_fail_next` exists only when `MOCK_FAULTS_ENABLED=true` (test configuration):
  `mode=before` answers the next matching write with 503 before processing,
  `mode=after_commit` stores it and then answers 502, the way a proxy reports a response lost
  after the upstream committed.

The reviewer's browser reaches this service only through the web proxy at `/mock/`, which
allows GET and denies everything else, including the fault switch.

Run with `uvicorn app:create_app --factory`; configuration comes from the environment
(`MockConfig.from_env`), and the connection URL is built from parts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Protocol

import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

logger = logging.getLogger(__name__)

ISSUE_ROUTE = "/rest/api/3/issue"
DEAL_ROUTE = "/webhooks/deal"
MAX_BODY_BYTES = 64 * 1024
PAGE_LIMIT = 50
PAGE_PAYLOAD_CHARS = 4000
ISSUE_PREFIX = "DEMO-"
DEAL_PREFIX = "DEAL-"

RefId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9:_-]{1,200}$")]
Amount = Annotated[str, StringConstraints(pattern=r"^\d{1,12}(\.\d{1,2})?$")]


class Target(StrEnum):
    EPIC = "epic"
    ISSUE = "issue"
    DEAL = "deal"


class FaultMode(StrEnum):
    BEFORE = "before"
    AFTER_COMMIT = "after_commit"


# Request bodies: strict models, so the fingerprint covers exactly what was validated.


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class KeyRef(_Strict):
    key: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9]{1,9}(-\d{1,12})?$")]


class IssueType(_Strict):
    name: Literal["Epic", "Task"]


class ProposalRef(_Strict):
    run_id: RefId
    proposal_id: RefId
    version: int = Field(ge=1, le=1_000_000)
    item_id: RefId


class EntityProperty(_Strict):
    key: Literal["proposal_agent"]
    value: ProposalRef


class IssueFields(_Strict):
    project: KeyRef
    issuetype: IssueType
    summary: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    description: Annotated[str, StringConstraints(max_length=32_000)] = ""
    parent: KeyRef | None = None
    labels: tuple[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")], ...] = (
        Field(default=(), max_length=20)
    )


class IssueCreate(_Strict):
    fields: IssueFields
    properties: tuple[EntityProperty] = Field(min_length=1, max_length=1)


class DealUpdate(_Strict):
    run_id: RefId
    proposal_id: RefId
    version: int = Field(ge=1, le=1_000_000)
    stage: Literal["proposal_approved"]
    total_hours: Amount
    total_usd: Amount
    epic_key: KeyRef | None = None


# Configuration and storage.


@dataclass(frozen=True)
class MockConfig:
    conninfo: str
    service_token: str
    faults_enabled: bool = False
    startup_delay_s: float = 0.0

    @classmethod
    def from_env(cls) -> MockConfig:
        """Read the environment; a missing password or credential fails loudly."""
        conninfo = make_conninfo(
            host=os.environ.get("DB_HOST", "db"),
            port=os.environ.get("DB_PORT", "5432"),
            dbname=os.environ.get("DB_NAME", "proposal_agent"),
            user=os.environ.get("DB_USER", "mock_svc"),
            password=_required_env("MOCK_DB_PASSWORD"),
        )
        raw_delay = os.environ.get("MOCK_STARTUP_DELAY_S", "0")
        try:
            startup_delay_s = max(0.0, float(raw_delay))
        except ValueError as exc:
            raise RuntimeError("MOCK_STARTUP_DELAY_S must be a number") from exc
        return cls(
            conninfo=conninfo,
            service_token=_required_env("MOCK_SERVICE_TOKEN"),
            faults_enabled=os.environ.get("MOCK_FAULTS_ENABLED", "").lower() == "true",
            startup_delay_s=startup_delay_s,
        )


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} must be set")
    return value


@dataclass(frozen=True)
class NewRecord:
    key: str
    fingerprint: str
    target: Target
    run_id: str
    payload: dict[str, Any]
    id_prefix: str
    status_code: int


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]
    replayed: bool


@dataclass(frozen=True)
class RecordRow:
    external_id: str
    target: str
    run_id: str
    payload: dict[str, Any]
    created_at: datetime


class FingerprintMismatch(Exception):
    """The idempotency key was used before with a different request."""


ResponseBuilder = Callable[[int, str], dict[str, Any]]


class RecordStore(Protocol):
    async def create(self, record: NewRecord, build: ResponseBuilder) -> StoredResponse: ...

    async def list_records(self, run_id: str | None, limit: int) -> list[RecordRow]: ...

    async def ping(self) -> None: ...


class PgRecordStore:
    """Records and idempotency entries in the `mock` schema (parameterised SQL only)."""

    def __init__(self, pool: AsyncConnectionPool[psycopg.AsyncConnection]) -> None:
        self._pool = pool

    async def create(self, record: NewRecord, build: ResponseBuilder) -> StoredResponse:
        stored = await self._lookup(record)
        if stored is not None:
            return stored
        try:
            async with self._pool.connection() as conn, conn.transaction():
                cur = await conn.execute(
                    "INSERT INTO mock.records (id, external_id, target, run_id, payload) "
                    "SELECT n, %s::text || n::text, %s, %s, %s "
                    "FROM (SELECT nextval('mock.record_seq') AS n) AS s "
                    "RETURNING id, external_id",
                    (record.id_prefix, record.target.value, record.run_id, Jsonb(record.payload)),
                )
                row = await cur.fetchone()
                if row is None:  # pragma: no cover - INSERT ... RETURNING returns a row
                    raise RuntimeError("records insert returned no row")
                body = build(int(row[0]), str(row[1]))
                await conn.execute(
                    "INSERT INTO mock.idempotency_keys "
                    "(key, fingerprint, record_id, status_code, response) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (record.key, record.fingerprint, row[0], record.status_code, Jsonb(body)),
                )
        except psycopg.errors.UniqueViolation:
            # A racing request with the same key committed first: answer with its entry.
            stored = await self._lookup(record)
            if stored is None:
                raise
            return stored
        return StoredResponse(record.status_code, body, replayed=False)

    async def _lookup(self, record: NewRecord) -> StoredResponse | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT fingerprint, status_code, response FROM mock.idempotency_keys "
                "WHERE key = %s",
                (record.key,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        if row[0] != record.fingerprint:
            raise FingerprintMismatch(record.key)
        return StoredResponse(int(row[1]), dict(row[2]), replayed=True)

    async def list_records(self, run_id: str | None, limit: int) -> list[RecordRow]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT external_id, target, run_id, payload, created_at FROM mock.records "
                "WHERE %(run_id)s::text IS NULL OR run_id = %(run_id)s "
                "ORDER BY id DESC LIMIT %(limit)s",
                {"run_id": run_id, "limit": limit},
            )
            rows = await cur.fetchall()
        return [RecordRow(r[0], r[1], r[2], dict(r[3]), r[4]) for r in rows]

    async def ping(self) -> None:
        async with self._pool.connection(timeout=3) as conn:
            await conn.execute("SELECT 1 FROM mock.idempotency_keys LIMIT 0")


@dataclass
class FaultSwitch:
    """Queued faults per target, consumed one at a time by matching writes."""

    pending: dict[Target, deque[FaultMode]] = field(default_factory=dict)

    def arm(self, target: Target, mode: FaultMode, count: int = 1) -> None:
        queue = self.pending.setdefault(target, deque())
        for _ in range(count):
            queue.append(mode)

    def take(self, target: Target) -> FaultMode | None:
        queue = self.pending.get(target)
        if not queue:
            return None
        return queue.popleft()


def fingerprint(route: str, body: BaseModel) -> str:
    """sha256 over the route and the canonical JSON of the validated body."""
    canonical = json.dumps(
        body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(f"{route}\n{canonical}".encode()).hexdigest()


PAGE = Environment(autoescape=True).from_string("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Mock integrations</title>
<style>
body { font-family: system-ui, sans-serif; margin: 2rem; color: #1f2933; }
table { border-collapse: collapse; margin-top: 1rem; }
th, td { border: 1px solid #cbd2d9; padding: 0.4rem 0.6rem; text-align: left; vertical-align: top; }
pre { white-space: pre-wrap; word-break: break-word; max-width: 60rem; margin: 0; }
</style>
</head>
<body>
<h1>Mock Jira and CRM payloads</h1>
<form method="get">
<label>Run id <input name="run_id" value="{{ run_id or '' }}" size="40"></label>
<button type="submit">Filter</button>
</form>
{% if records %}
<table>
<thead><tr><th>External id</th><th>Target</th><th>Run id</th><th>Created</th>
<th>Payload</th></tr></thead>
<tbody>
{% for r in records %}
<tr><td>{{ r.external_id }}</td><td>{{ r.target }}</td><td>{{ r.run_id }}</td>
<td>{{ r.created_at }}</td><td><pre>{{ r.payload_json }}</pre></td></tr>
{% endfor %}
</tbody>
</table>
{% else %}
<p>No records yet. Approved proposals create records here.</p>
{% endif %}
</body>
</html>
""")


def render_page(records: list[RecordRow], run_id: str | None) -> str:
    rows = [
        {
            "external_id": r.external_id,
            "target": r.target,
            "run_id": r.run_id,
            "created_at": r.created_at.isoformat(timespec="seconds"),
            "payload_json": _clip(
                json.dumps(r.payload, indent=2, sort_keys=True, ensure_ascii=False)
            ),
        }
        for r in records
    ]
    return PAGE.render(records=rows, run_id=run_id)


def _clip(text: str) -> str:
    """Bound each payload on the page (the page itself is capped at PAGE_LIMIT rows)."""
    if len(text) <= PAGE_PAYLOAD_CHARS:
        return text
    return text[:PAGE_PAYLOAD_CHARS] + "\n... (truncated)"


async def _bounded_body(request: Request) -> bytes | None:
    """Read at most MAX_BODY_BYTES: refuse on the declared length, then count while streaming."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            return None
    return bytes(raw)


def _error(status_code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=status_code)


def create_app(config: MockConfig | None = None, store: RecordStore | None = None) -> FastAPI:
    """Build the app; without a store, the lifespan opens a pool as `mock_svc`."""
    cfg = config or MockConfig.from_env()
    faults = FaultSwitch()
    expected_auth = f"Bearer {cfg.service_token}".encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.ready_at = (
            time.monotonic() + cfg.startup_delay_s
            if (cfg.faults_enabled and cfg.startup_delay_s > 0)
            else 0.0
        )
        if store is not None:
            app.state.store = store
            yield
            return
        pool: AsyncConnectionPool[psycopg.AsyncConnection] = AsyncConnectionPool(
            cfg.conninfo, min_size=1, max_size=4, timeout=5, kwargs={"autocommit": True}, open=False
        )
        # wait=False: the service starts even while the database or schema is not ready yet;
        # /healthz stays red until it is.
        await pool.open(wait=False)
        app.state.store = PgRecordStore(pool)
        try:
            yield
        finally:
            await pool.close()

    app = FastAPI(
        title="Mock integrations",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    def authorized(request: Request) -> bool:
        given = request.headers.get("authorization", "").encode()
        return hmac.compare_digest(given, expected_auth)

    def unauthorized() -> JSONResponse:
        response = _error(401, "service credential required")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response

    async def handle_write(
        request: Request,
        route: str,
        model: type[IssueCreate] | type[DealUpdate],
    ) -> Response:
        # Order: credential, idempotency key, body, fault, store. Nothing reaches the store
        # without the credential.
        if not authorized(request):
            return unauthorized()
        key = request.headers.get("idempotency-key", "")
        try:
            key = _validate_key(key)
        except ValidationError:
            return _error(400, "a valid Idempotency-Key header is required")
        raw = await _bounded_body(request)
        if raw is None:
            return _error(413, "request body too large")
        try:
            body = model.model_validate_json(raw)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_input=False, include_context=False)
            return _error(422, "invalid request body", details=errors)
        target, run_id, prefix, status, build = _describe(body)
        mode = faults.take(target) if cfg.faults_enabled else None
        if mode is FaultMode.BEFORE:
            return _error(503, "injected fault before processing")
        record = NewRecord(
            key=key,
            fingerprint=fingerprint(route, body),
            target=target,
            run_id=run_id,
            payload=body.model_dump(mode="json"),
            id_prefix=prefix,
            status_code=status,
        )
        try:
            stored = await request.app.state.store.create(record, build)
        except FingerprintMismatch:
            return _error(422, "idempotency key reused with a different request")
        if mode is FaultMode.AFTER_COMMIT:
            return _error(502, "injected fault: response lost after commit")
        response = JSONResponse(stored.body, status_code=stored.status_code)
        if stored.replayed:
            response.headers["Idempotent-Replayed"] = "true"
        return response

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        if time.monotonic() < getattr(request.app.state, "ready_at", 0.0):
            return JSONResponse({"status": "starting"}, status_code=503)
        try:
            await request.app.state.store.ping()
        except Exception:
            logger.warning("mock store not ready", exc_info=True)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/", response_class=HTMLResponse)
    async def payload_page(
        request: Request,
        run_id: Annotated[str | None, Query(max_length=64, pattern=r"^[A-Za-z0-9_-]*$")] = None,
    ) -> HTMLResponse:
        wanted = run_id or None
        try:
            records = await request.app.state.store.list_records(wanted, PAGE_LIMIT)
        except Exception:
            logger.warning("mock store not ready", exc_info=True)
            return HTMLResponse("<p>Mock store not ready.</p>", status_code=503)
        return HTMLResponse(render_page(records, wanted))

    @app.post(ISSUE_ROUTE)
    async def create_issue(request: Request) -> Response:
        return await handle_write(request, ISSUE_ROUTE, IssueCreate)

    @app.post(DEAL_ROUTE)
    async def update_deal(request: Request) -> Response:
        return await handle_write(request, DEAL_ROUTE, DealUpdate)

    if cfg.faults_enabled:

        @app.post("/_fail_next", status_code=204)
        async def fail_next(
            request: Request,
            mode: FaultMode,
            target: Target,
            count: Annotated[int, Query(ge=1, le=20)] = 1,
        ) -> Response:
            if not authorized(request):
                return unauthorized()
            faults.arm(target, mode, count=count)
            return Response(status_code=204)

    return app


class _KeyModel(BaseModel):
    key: IdempotencyKey


def _validate_key(key: str) -> str:
    return _KeyModel(key=key).key


def _describe(
    body: IssueCreate | DealUpdate,
) -> tuple[Target, str, str, int, ResponseBuilder]:
    """Target, run id, external id prefix, status code and response shape of a write."""
    if isinstance(body, IssueCreate):
        target = Target.EPIC if body.fields.issuetype.name == "Epic" else Target.ISSUE

        def issue_response(record_id: int, external_id: str) -> dict[str, Any]:
            return {
                "id": str(record_id),
                "key": external_id,
                "self": f"{ISSUE_ROUTE}/{record_id}",
            }

        return target, body.properties[0].value.run_id, ISSUE_PREFIX, 201, issue_response

    def deal_response(record_id: int, external_id: str) -> dict[str, Any]:
        return {"id": external_id, "status": "updated"}

    return Target.DEAL, body.run_id, DEAL_PREFIX, 200, deal_response
