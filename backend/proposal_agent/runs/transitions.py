"""The only writer of `runs.status`, run events and the proposal / gate-result projections (CC1).

P5 (review service) and P6 (executor, reconciler) reuse these functions; nothing else writes
those tables.

Write ordering (CC1): a status transition and its lifecycle event commit in one transaction,
and only after the checkpoint they reflect is durable. Callers therefore call the outcome
functions after the graph segment returned (the driver runs graphs with `durability="sync"`).
The one transition made inside a node, `begin_delivery`, runs at the top of `create_tasks`
and reflects the already durable checkpoint taken before that node; it is idempotent, so a
re-run of the node after a crash changes nothing.

Every function takes a connection and opens `conn.transaction()`: on its own it commits, and
inside a caller's transaction (P5 inserts the decision row and claims in one transaction) it
becomes a savepoint.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from enum import StrEnum
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from proposal_agent.domain.candidate import payload_hash
from proposal_agent.domain.schemas import GateResult, GateTier, RetrievalMode, Totals


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    RESUMING = "resuming"
    DELIVERING = "delivering"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    DELIVERY_FAILED = "delivery_failed"


TERMINAL_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.REJECTED, RunStatus.FAILED})


class EventType(StrEnum):
    """Run event types (P6 SSE contract). The lifecycle ones carry the status name."""

    NODE_STARTED = "node_started"
    NODE_FINISHED = "node_finished"
    ATTEMPT_FAILED = "attempt_failed"
    AWAITING_REVIEW = "awaiting_review"
    DELIVERING = "delivering"
    TASKS_CREATED = "tasks_created"
    DELIVERY_FAILED = "delivery_failed"
    FAILED = "failed"
    COMPLETED = "completed"
    REJECTED = "rejected"


PROGRESS_EVENTS = frozenset(
    {EventType.NODE_STARTED, EventType.NODE_FINISHED, EventType.ATTEMPT_FAILED}
)


class Outcome(StrEnum):
    """What a graph segment ended with; `status_for_outcome` maps it to `runs.status`."""

    AWAITING_REVIEW = "awaiting_review"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    DELIVERY_FAILED = "delivery_failed"


_OUTCOME_STATUS = {
    Outcome.AWAITING_REVIEW: RunStatus.AWAITING_REVIEW,
    Outcome.COMPLETED: RunStatus.COMPLETED,
    Outcome.REJECTED: RunStatus.REJECTED,
    Outcome.FAILED: RunStatus.FAILED,
    Outcome.DELIVERY_FAILED: RunStatus.DELIVERY_FAILED,
}

# Which statuses each terminal-ish outcome may be reached from.
_FINISH_FROM: Mapping[RunStatus, tuple[RunStatus, ...]] = {
    RunStatus.COMPLETED: (RunStatus.DELIVERING,),
    RunStatus.REJECTED: (RunStatus.RESUMING,),
    RunStatus.FAILED: (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.RESUMING),
    RunStatus.DELIVERY_FAILED: (RunStatus.DELIVERING,),
}

# Columns a transition may set besides status; a fixed allowlist, never caller-supplied names.
_UPDATABLE = frozenset({"failure_reason", "current_version", "retrieval_mode"})


def status_for_outcome(outcome: Outcome) -> RunStatus:
    return _OUTCOME_STATUS[outcome]


class IllegalTransition(RuntimeError):
    """The run is not in a status the requested transition starts from."""


class ProjectionConflict(RuntimeError):
    """A proposal version already exists with a different payload (fails loudly)."""


async def create_run(conn: AsyncConnection, *, brief: str, fault: str | None) -> str:
    """Insert a `queued` run with its brief and fault (P6 recovery re-enqueues from them)."""
    async with conn.transaction():
        cur = await conn.execute(
            "INSERT INTO runs (status, brief, fault) VALUES (%s, %s, %s) RETURNING id",
            (RunStatus.QUEUED.value, brief, fault),
        )
        row = await cur.fetchone()
    if row is None:  # pragma: no cover - INSERT ... RETURNING always returns a row
        raise RuntimeError("runs insert returned no row")
    return str(row[0])


async def mark_running(conn: AsyncConnection, run_id: str) -> None:
    await _transition(conn, run_id, RunStatus.RUNNING, (RunStatus.QUEUED,))


async def append_event(
    conn: AsyncConnection, run_id: str, event_type: EventType, payload: Mapping[str, Any]
) -> int:
    """Append a progress event; lifecycle events are written only with their transition."""
    if event_type not in PROGRESS_EVENTS:
        raise ValueError(f"{event_type} is a lifecycle event; write it through a transition")
    async with conn.transaction():
        await _lock_run(conn, run_id)
        return await _insert_event(conn, run_id, event_type, payload)


async def publish_draft(
    conn: AsyncConnection,
    run_id: str,
    *,
    version: int,
    proposal: Mapping[str, Any],
    totals: Totals,
    gate_results: Sequence[GateResult],
    retrieval_mode: RetrievalMode | None,
) -> str:
    """Project a draft awaiting review: proposal version, gate rows, run fields, event.

    Called when the checkpoint holds the pending review interrupt (after a graph segment, or
    by the P6 reconciler for a `running` run found in that state). Returns the proposal row id.
    """
    async with conn.transaction():
        proposal_id = await _upsert_version(conn, run_id, version, proposal, totals, False)
        await _replace_gate_rows(conn, run_id, proposal_id, gate_results)
        await _transition(
            conn,
            run_id,
            RunStatus.AWAITING_REVIEW,
            (RunStatus.RUNNING,),
            event=EventType.AWAITING_REVIEW,
            payload={"version": version, **_gate_summary(gate_results)},
            fields={
                "current_version": version,
                "retrieval_mode": retrieval_mode.value if retrieval_mode else None,
            },
        )
    return proposal_id


async def claim_for_resume(conn: AsyncConnection, run_id: str, expected_version: int) -> bool:
    """CC2 claim: `awaiting_review` at `expected_version` -> `resuming`, in the caller's tx.

    Returns False when no row was claimed (stale version or a decision already taken); the
    P5 service answers 409 then. No event: the next lifecycle event comes from the outcome.
    """
    async with conn.transaction():
        cur = await conn.execute(
            "UPDATE runs SET status = %s, updated_at = now() "
            "WHERE id = %s AND status = %s AND current_version = %s",
            (
                RunStatus.RESUMING.value,
                run_id,
                RunStatus.AWAITING_REVIEW.value,
                expected_version,
            ),
        )
    return cur.rowcount == 1


async def begin_delivery(
    conn: AsyncConnection,
    run_id: str,
    *,
    version: int,
    proposal: Mapping[str, Any],
    totals: Totals,
    gate_results: Sequence[GateResult] | None,
    advisory_override: bool,
) -> str:
    """Persist the approved version (CC4: before any external call) and enter `delivering`.

    Idempotent: a re-run after a crash finds the same version and status and writes nothing
    new; a different payload for the version raises `ProjectionConflict`. `gate_results` is
    None for an approval without edits (the draft's stored results stand). The advisory
    override is stored on the approved version. Returns the proposal row id.
    """
    async with conn.transaction():
        status = await _lock_run(conn, run_id)
        proposal_id = await _upsert_version(
            conn, run_id, version, proposal, totals, advisory_override
        )
        if advisory_override:
            await conn.execute(
                "UPDATE proposals SET advisory_override = true WHERE id = %s", (proposal_id,)
            )
        if gate_results is not None:
            await _replace_gate_rows(conn, run_id, proposal_id, gate_results)
        if status is not RunStatus.DELIVERING:
            await _transition(
                conn,
                run_id,
                RunStatus.DELIVERING,
                (RunStatus.RESUMING,),
                event=EventType.DELIVERING,
                payload={"version": version},
                fields={"current_version": version},
            )
    return proposal_id


async def finish(
    conn: AsyncConnection,
    run_id: str,
    outcome: Outcome,
    *,
    reason: str | None = None,
    task_refs: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Write a segment outcome other than `awaiting_review` (see `publish_draft`).

    `completed` also writes a `tasks_created` event with the task references, in the same
    transaction as the terminal event.
    """
    status = status_for_outcome(outcome)
    if status is RunStatus.AWAITING_REVIEW:
        raise ValueError("use publish_draft for awaiting_review")
    async with conn.transaction():
        if status is RunStatus.COMPLETED:
            await _lock_run(conn, run_id)
            await _insert_event(conn, run_id, EventType.TASKS_CREATED, {"tasks": list(task_refs)})
        fields: dict[str, Any] = {}
        payload: dict[str, Any] = {}
        if reason is not None:
            fields["failure_reason"] = reason
            payload["reason"] = reason
        await _transition(
            conn,
            run_id,
            status,
            _FINISH_FROM[status],
            event=EventType(status.value),
            payload=payload,
            fields=fields,
        )


async def _lock_run(conn: AsyncConnection, run_id: str) -> RunStatus:
    cur = await conn.execute("SELECT status FROM runs WHERE id = %s FOR UPDATE", (run_id,))
    row = await cur.fetchone()
    if row is None:
        raise IllegalTransition(f"run {run_id} does not exist")
    return RunStatus(row[0])


async def _transition(
    conn: AsyncConnection,
    run_id: str,
    to: RunStatus,
    allowed_from: Collection[RunStatus],
    *,
    event: EventType | None = None,
    payload: Mapping[str, Any] | None = None,
    fields: Mapping[str, Any] | None = None,
) -> None:
    extra = dict(fields or {})
    unknown = set(extra) - _UPDATABLE
    if unknown:
        raise ValueError(f"not updatable by a transition: {sorted(unknown)}")
    assignments: list[sql.Composable] = [sql.SQL("status = %(to)s"), sql.SQL("updated_at = now()")]
    assignments += [sql.SQL("{} = %({})s").format(sql.Identifier(k), sql.SQL(k)) for k in extra]
    query = sql.SQL(
        "UPDATE runs SET {} WHERE id = %(id)s AND status = ANY(%(from)s) RETURNING id"
    ).format(sql.SQL(", ").join(assignments))
    params = {"to": to.value, "id": run_id, "from": [s.value for s in allowed_from], **extra}
    async with conn.transaction():
        cur = await conn.execute(query, params)
        if await cur.fetchone() is None:
            current = await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))
            row = await current.fetchone()
            found = row[0] if row else "missing"
            raise IllegalTransition(f"run {run_id}: {found} -> {to} is not allowed")
        if event is not None:
            await _insert_event(conn, run_id, event, payload or {})


async def _insert_event(
    conn: AsyncConnection, run_id: str, event_type: EventType, payload: Mapping[str, Any]
) -> int:
    """Insert the next event of a run; callers hold the run row lock, so seq is gap-free."""
    cur = await conn.execute(
        "INSERT INTO run_events (run_id, seq, type, payload) "
        "SELECT %(id)s, coalesce(max(seq), 0) + 1, %(type)s, %(payload)s "
        "FROM run_events WHERE run_id = %(id)s RETURNING seq",
        {"id": run_id, "type": event_type.value, "payload": Jsonb(dict(payload))},
    )
    row = await cur.fetchone()
    if row is None:  # pragma: no cover - INSERT ... RETURNING always returns a row
        raise RuntimeError("run_events insert returned no row")
    return int(row[0])


async def _upsert_version(
    conn: AsyncConnection,
    run_id: str,
    version: int,
    proposal: Mapping[str, Any],
    totals: Totals,
    advisory_override: bool,
) -> str:
    digest = payload_hash(dict(proposal))
    await conn.execute(
        "INSERT INTO proposals "
        "(run_id, version, payload, payload_hash, total_hours, total_usd, advisory_override) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (run_id, version) DO NOTHING",
        (
            run_id,
            version,
            Jsonb(dict(proposal)),
            digest,
            totals.total_hours,
            totals.total_usd,
            advisory_override,
        ),
    )
    cur = await conn.execute(
        "SELECT id, payload_hash FROM proposals WHERE run_id = %s AND version = %s",
        (run_id, version),
    )
    row = await cur.fetchone()
    if row is None:  # pragma: no cover - the row was just inserted or already existed
        raise RuntimeError("proposal version vanished")
    if row[1] != digest:
        raise ProjectionConflict(
            f"run {run_id} version {version} already holds a different payload"
        )
    return str(row[0])


async def _replace_gate_rows(
    conn: AsyncConnection, run_id: str, proposal_id: str, results: Sequence[GateResult]
) -> None:
    await conn.execute("DELETE FROM gate_results WHERE proposal_id = %s", (proposal_id,))
    for result in results:
        await conn.execute(
            "INSERT INTO gate_results (run_id, proposal_id, gate, tier, passed, details) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                run_id,
                proposal_id,
                result.gate.value,
                result.tier.value,
                result.passed,
                Jsonb(list(result.details)),
            ),
        )


def _gate_summary(results: Sequence[GateResult]) -> dict[str, list[str]]:
    return {
        "blocking_failures": [
            r.gate.value for r in results if r.tier is GateTier.BLOCKING and not r.passed
        ],
        "advisory_flags": [
            r.gate.value for r in results if r.tier is GateTier.ADVISORY and not r.passed
        ],
    }
