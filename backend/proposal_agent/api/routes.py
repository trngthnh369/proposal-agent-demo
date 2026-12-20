"""P6 HTTP routes: samples, meta, runs, run events (SSE), review, retry-delivery, ledger.

Every handler answers from stored state: `runs` and its projections for status, proposal
and gates, the LangGraph checkpoint for per-run details only the graph holds (similar
proposals, per-attempt validation, task references). Stored failure reasons are short codes
written by the driver (no driver, provider or header text, CC5).
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from sse_starlette import EventSourceResponse

from proposal_agent.api.runtime import Runtime, get_runtime
from proposal_agent.api.schemas import (
    AttemptView,
    ErrorBody,
    LedgerCall,
    LedgerView,
    MetaView,
    NodeTotal,
    ProposalView,
    RetryAccepted,
    ReviewAccepted,
    RunCreate,
    RunCreated,
    RunView,
    SampleView,
    SimilarProposal,
    TaskRefView,
)
from proposal_agent.config import AppMode
from proposal_agent.domain.gates import GATES
from proposal_agent.domain.schemas import (
    GateName,
    GateResult,
    GateTier,
    Proposal,
    RetrievalMode,
    SampleBrief,
)
from proposal_agent.domain.text import canonical_text
from proposal_agent.graph.state import RunState
from proposal_agent.llm.ledger import LLM_CALL_KINDS, CallKind, CallStatus
from proposal_agent.runs.driver import thread_config
from proposal_agent.runs.events import event_stream
from proposal_agent.runs.review import ReviewRequest
from proposal_agent.runs.service import QueueFull
from proposal_agent.runs.transitions import RunStatus

SAMPLE_DIR = Path(__file__).resolve().parents[3] / "data" / "briefs" / "samples"

ERROR_NOT_FOUND = "run_not_found"
ERROR_BRIEF_TOO_SHORT = "brief_too_short"
ERROR_BRIEF_TOO_LONG = "brief_too_long"
ERROR_FAULT_IN_LIVE = "fault_not_allowed_in_live_mode"
ERROR_QUEUE_FULL = "run_queue_full"
ERROR_NOT_RETRYABLE = "run_not_delivery_failed"
ERROR_LAST_EVENT_ID = "invalid_last_event_id"

_EVENT_ID_RE = re.compile(r"[0-9]{1,18}")
_LABELS = {gate.name: gate.label for gate in GATES}
_ORDER = {gate.name: index for index, gate in enumerate(GATES)}

RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
router = APIRouter(prefix="/api")


def _error(status_code: int, error: str, **fields: Any) -> JSONResponse:
    return JSONResponse({"error": error, **fields}, status_code=status_code)


def _responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {code: {"model": ErrorBody} for code in codes}


def _canonical(run_id: str) -> str | None:
    try:
        return str(uuid.UUID(run_id))
    except ValueError:
        return None


def load_samples(directory: Path = SAMPLE_DIR) -> list[SampleView]:
    briefs = [
        SampleBrief.model_validate_json(path.read_bytes())
        for path in sorted(directory.glob("*.json"))
    ]
    return [SampleView(id=b.id, title=b.title, text=b.text) for b in briefs]


@router.get("/samples", response_model=list[SampleView])
async def samples() -> list[SampleView]:
    return load_samples()


@router.get("/meta", response_model=MetaView)
async def meta(runtime: RuntimeDep) -> MetaView:
    settings = runtime.settings
    return MetaView(
        mode=settings.app_mode.value,
        embedding_model=runtime.embedder.model_id,
        embedding_revision=runtime.embedder.revision,
        corpus_version=runtime.corpus_version,
        app_version=settings.app_git_sha,
        langsmith_enabled=settings.langsmith_enabled,
        brief_min_chars=settings.brief_min_chars,
        brief_max_chars=settings.brief_max_chars,
    )


@router.post(
    "/runs",
    status_code=202,
    response_model=RunCreated,
    responses=_responses(415, 422, 429),
)
async def create_run(body: RunCreate, runtime: RuntimeDep) -> Any:
    settings = runtime.settings
    brief = canonical_text(body.brief)
    if len(brief) < settings.brief_min_chars:
        return _error(422, ERROR_BRIEF_TOO_SHORT, min_chars=settings.brief_min_chars)
    if len(brief) > settings.brief_max_chars:
        return _error(422, ERROR_BRIEF_TOO_LONG, max_chars=settings.brief_max_chars)
    if body.fault is not None and settings.app_mode is AppMode.LIVE:
        return _error(422, ERROR_FAULT_IN_LIVE)
    try:
        run_id = await runtime.service.submit(brief, body.fault.value if body.fault else None)
    except QueueFull:
        return _error(429, ERROR_QUEUE_FULL)
    return JSONResponse({"run_id": run_id}, status_code=202)


@router.get("/runs/{run_id}", response_model=RunView, responses=_responses(404))
async def get_run(run_id: str, runtime: RuntimeDep) -> Any:
    canonical = _canonical(run_id)
    if canonical is None:
        return _error(404, ERROR_NOT_FOUND)
    # One snapshot for the run row, its current proposal version and that version's gates:
    # the pool is autocommit, so separate statements could pair a status with a version
    # published in between. The proposal is the run's `current_version`, which every
    # projection sets in the transaction that writes the version.
    async with runtime.pool.connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur = await conn.execute(
            "SELECT status, current_version, retrieval_mode, delivery_attempt, failure_reason, "
            "trace_url, created_at, updated_at FROM runs WHERE id = %s",
            (canonical,),
        )
        run = await cur.fetchone()
        if run is None:
            return _error(404, ERROR_NOT_FOUND)
        cur = await conn.execute(
            "SELECT id, version, payload, total_hours, total_usd, advisory_override "
            "FROM proposals WHERE run_id = %s AND version = %s",
            (canonical, run[1]),
        )
        proposal_row = await cur.fetchone()
        gate_rows: list[tuple[Any, ...]] = []
        if proposal_row is not None:
            cur = await conn.execute(
                "SELECT gate, tier, passed, details FROM gate_results WHERE proposal_id = %s",
                (proposal_row[0],),
            )
            gate_rows = list(await cur.fetchall())
    # Read after the row: a status is written only once its checkpoint is durable (CC1), so
    # the checkpoint read here is never behind the status above (task references included).
    snapshot = await runtime.driver.graph.aget_state(thread_config(canonical))
    values = cast(RunState, snapshot.values) if snapshot.created_at is not None else {}

    proposal = None
    if proposal_row is not None:
        proposal = ProposalView(
            version=proposal_row[1],
            proposal=Proposal.model_validate(proposal_row[2]),
            total_hours=proposal_row[3],
            total_usd=proposal_row[4],
            advisory_override=proposal_row[5],
        )
    gates = sorted(
        (
            GateResult(
                gate=GateName(row[0]),
                tier=GateTier(row[1]),
                label=_LABELS[GateName(row[0])],
                passed=row[2],
                details=tuple(row[3]),
            )
            for row in gate_rows
        ),
        key=lambda g: _ORDER[g.gate],
    )
    mode = run[2] or values.get("retrieval_mode")
    raw_trace = run[5]
    safe_trace = (
        raw_trace if isinstance(raw_trace, str) and raw_trace.startswith("https://") else None
    )
    view = RunView(
        run_id=canonical,
        status=run[0],
        current_version=run[1],
        proposal=proposal,
        gate_results=gates,
        retrieval_mode=RetrievalMode(mode) if mode else None,
        similar_proposals=[SimilarProposal(**s) for s in values.get("similar", [])],
        attempts=[AttemptView(**dict(a)) for a in values.get("attempt_results", [])],
        task_refs=[TaskRefView(**t) for t in values.get("task_refs", [])],
        delivery_attempt=run[3],
        trace_url=safe_trace,
        failure_reason=run[4],
        created_at=run[6],
        updated_at=run[7],
    )
    return view


@router.get("/runs/{run_id}/events", responses=_responses(404, 422))
async def run_events(
    run_id: str,
    runtime: RuntimeDep,
    last_event_id: Annotated[str | None, Header()] = None,
) -> Any:
    canonical = _canonical(run_id)
    if canonical is None:
        return _error(404, ERROR_NOT_FOUND)
    after = 0
    if last_event_id is not None and last_event_id.strip():
        value = last_event_id.strip()
        # ASCII digits only ('²'.isdigit() is true but int() rejects it), bounded to a BIGINT.
        if not _EVENT_ID_RE.fullmatch(value):
            return _error(422, ERROR_LAST_EVENT_ID)
        after = int(value)
    async with runtime.pool.connection() as conn:
        cur = await conn.execute("SELECT 1 FROM runs WHERE id = %s", (canonical,))
        if await cur.fetchone() is None:
            return _error(404, ERROR_NOT_FOUND)
    return EventSourceResponse(
        event_stream(
            runtime.pool,
            canonical,
            after,
            poll_s=runtime.settings.sse_poll_s,
        ),
        ping=runtime.settings.sse_ping_s,
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/runs/{run_id}/review",
    response_model=ReviewAccepted,
    responses=_responses(404, 409, 415, 422),
)
async def review(run_id: str, body: ReviewRequest, runtime: RuntimeDep) -> Any:
    result = await runtime.review.submit(run_id, body)
    return JSONResponse(result.body, status_code=result.status_code)


@router.post(
    "/runs/{run_id}/retry-delivery",
    status_code=202,
    response_model=RetryAccepted,
    responses=_responses(404, 409, 415),
)
async def retry_delivery(run_id: str, runtime: RuntimeDep) -> Any:
    canonical = _canonical(run_id)
    if canonical is None:
        return _error(404, ERROR_NOT_FOUND)
    attempt = await runtime.service.retry_delivery(canonical)
    if attempt is None:
        async with runtime.pool.connection() as conn:
            cur = await conn.execute("SELECT status FROM runs WHERE id = %s", (canonical,))
            row = await cur.fetchone()
        if row is None:
            return _error(404, ERROR_NOT_FOUND)
        return _error(409, ERROR_NOT_RETRYABLE, status=row[0])
    body = RetryAccepted(
        run_id=canonical, status=RunStatus.DELIVERING.value, delivery_attempt=attempt
    )
    return JSONResponse(body.model_dump(mode="json"), status_code=202)


@router.get("/runs/{run_id}/ledger", response_model=LedgerView, responses=_responses(404))
async def ledger(run_id: str, runtime: RuntimeDep) -> Any:
    canonical = _canonical(run_id)
    if canonical is None:
        return _error(404, ERROR_NOT_FOUND)
    async with runtime.pool.connection() as conn:
        cur = await conn.execute("SELECT 1 FROM runs WHERE id = %s", (canonical,))
        if await cur.fetchone() is None:
            return _error(404, ERROR_NOT_FOUND)
        async with conn.cursor(row_factory=dict_row) as dict_cur:
            await dict_cur.execute(
                "SELECT id::text AS id, node, kind, provider, requested_model, response_model, "
                "input_tokens, output_tokens, cache_tokens, cost_usd, simulated, latency_ms, "
                "attempt, status, created_at FROM llm_calls WHERE run_id = %s "
                "ORDER BY created_at, node, attempt",
                (canonical,),
            )
            rows = await dict_cur.fetchall()
    calls = [LedgerCall(**row) for row in rows]
    llm = [c for c in calls if c.kind in LLM_CALL_KINDS]
    embedding = [c for c in calls if c.kind == CallKind.EMBEDDING]
    return LedgerView(
        run_id=canonical,
        llm_calls=llm,
        embedding_calls=embedding,
        node_totals=_node_totals(llm, "llm") + _node_totals(embedding, "embedding"),
    )


def _node_totals(calls: list[LedgerCall], group: Literal["llm", "embedding"]) -> list[NodeTotal]:
    by_node: dict[str, list[LedgerCall]] = defaultdict(list)
    for call in calls:
        by_node[call.node].append(call)
    totals = []
    for node, items in by_node.items():
        priced = [c for c in items if c.status == CallStatus.OK]
        totals.append(
            NodeTotal(
                node=node,
                group=group,
                calls=len(items),
                input_tokens=sum(c.input_tokens or 0 for c in items),
                output_tokens=sum(c.output_tokens or 0 for c in items),
                # A successful call with an unknown model price makes the total unknown
                # rather than understated; failed and cancelled calls carry no cost.
                cost_usd=None
                if any(c.cost_usd is None for c in priced)
                else sum((c.cost_usd or Decimal(0) for c in items), Decimal(0)),
                latency_ms=sum(c.latency_ms or 0 for c in items),
            )
        )
    return totals
