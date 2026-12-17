"""Startup reconciler: the CC1 recovery table for every nonterminal run (P6).

Runs under the api's startup advisory lock, after the migration and seed and BEFORE the API
turns ready. With a single executor, a process start proves every earlier executor is gone,
so every nonterminal run is inspected whatever its age (no leases, CC1).

`runs.status` selects the runs; the LangGraph checkpoint decides where each one resumes.
Each run is classified by status x checkpoint shape:

| status | no checkpoint | mid-graph | pending review interrupt | terminal |
|---|---|---|---|---|
| queued | START | mark running, CONTINUE | mark running, publish | copy outcome |
| running | requeue, START | CONTINUE | publish draft + `awaiting_review` | copy outcome |
| awaiting_review | unknown | unknown | leave | copy outcome |
| resuming | unknown | CONTINUE (decision applied) | RESUME, stored decision | copy outcome |
| delivering | unknown | CONTINUE, persisted attempt | unknown | copy outcome |
| delivery_failed | unknown | leave (user retries) | unknown | copy outcome |

- "publish", "copy outcome" and the terminal-event repair are written here, synchronously,
  before readiness. START / CONTINUE / RESUME are returned as `Recovery` items for the
  executor, which runs them under the shared semaphore after readiness.
- Delivery-bound recoveries (`resuming`, `delivering`) wait for the delivery target first.
- Before a CONTINUE that may re-run `draft`, ledger rows the checkpoint never applied are
  reclassified `unapplied` (P4 obligation).
- A run the table cannot place (an "unknown" cell, or a projection conflict: a stored version
  with another payload) would never be picked up by any executor, so it ends with reason
  `recovery_unknown` and its event: `delivery_failed` if it was delivering (CC1: delivery
  trouble is never `failed`, remote records may exist), `failed` otherwise; a run already in
  `delivery_failed` is left (the user can retry). The client sees the end instead of a run
  that stays active forever.
- Any other error while reconciling a row (an unreadable or schema-mismatched checkpoint, a
  closed connection) says nothing about the run itself: the row is left exactly as it was and
  logged (`report.errored`), so a rollback or the next start can still recover it. A terminal
  checkpoint is therefore never ended as `recovery_unknown`. One bad row never blocks startup
  for the others. A transient database error fails startup, and the restart policy retries
  the whole classification.
- Terminal runs whose terminal event is missing get it (CC1 write-ordering repair).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, cast

from langgraph.types import StateSnapshot
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from proposal_agent.graph.build import DECISION_REJECT
from proposal_agent.graph.state import NODE_DRAFT, RunState
from proposal_agent.llm.ledger import mark_unapplied
from proposal_agent.runs import transitions
from proposal_agent.runs.driver import (
    TRANSIENT_DB_ERRORS,
    RunDriver,
    Shape,
    shape_of,
    thread_config,
)
from proposal_agent.runs.transitions import (
    NONTERMINAL_STATUSES,
    TERMINAL_STATUSES,
    Outcome,
    ProjectionConflict,
    RunStatus,
)

logger = logging.getLogger(__name__)

REASON_RECOVERY_UNKNOWN: Final = "recovery_unknown"


class RecoveryKind(StrEnum):
    START = "start"
    CONTINUE = "continue"
    RESUME = "resume"


@dataclass(frozen=True)
class Recovery:
    """Work for the executor: one segment to run for a recovered run."""

    run_id: str
    kind: RecoveryKind
    accrued_s: float = 0.0
    decision_id: str | None = None
    delivery_attempt: int | None = None
    wait_for_delivery: bool = False


@dataclass(frozen=True)
class ReconcileReport:
    recoveries: list[Recovery]
    published: list[str]
    copied: list[str]
    left: list[str]
    unknown: list[str]
    repaired_events: list[str]
    errored: list[str]


class UnknownRecoveryState(RuntimeError):
    """A status x checkpoint combination the recovery table does not cover."""


@dataclass(frozen=True)
class _Row:
    run_id: str
    status: RunStatus
    accrued_s: float
    delivery_attempt: int
    current_version: int


class Reconciler:
    def __init__(self, pool: AsyncConnectionPool[AsyncConnection], driver: RunDriver) -> None:
        self._pool = pool
        self._driver = driver

    async def reconcile(self) -> ReconcileReport:
        report = ReconcileReport([], [], [], [], [], [], [])
        for row in await self._nonterminal_rows():
            try:
                await self._classify(row, report)
            except (UnknownRecoveryState, ProjectionConflict) as exc:
                logger.error("recovery: %s; ending it as %s", exc, REASON_RECOVERY_UNKNOWN)
                await self._end_unreconcilable(row, report)
            except TRANSIENT_DB_ERRORS:
                # A transient database failure is not a bad row: fail startup so the restart
                # policy retries the whole classification instead of stranding the run.
                raise
            except Exception:
                # Not a verdict on the run: leave it untouched for a rollback or the next start,
                # and keep serving every other run.
                logger.exception("recovery: run %s could not be reconciled; left as is", row.run_id)
                report.errored.append(row.run_id)
        report.repaired_events.extend(await self._repair_terminal_events())
        logger.info(
            "recovery: %d to execute, %d published, %d copied, %d left, %d unknown, "
            "%d errored, %d terminal events repaired",
            len(report.recoveries),
            len(report.published),
            len(report.copied),
            len(report.left),
            len(report.unknown),
            len(report.errored),
            len(report.repaired_events),
        )
        return report

    async def _classify(self, row: _Row, report: ReconcileReport) -> None:
        snapshot = await self._driver.graph.aget_state(thread_config(row.run_id))
        shape = shape_of(snapshot)
        status = row.status
        run_id = row.run_id

        if shape is Shape.TERMINAL:
            await self._driver.project(run_id, repair=True)
            report.copied.append(run_id)
            return
        match status, shape:
            case RunStatus.QUEUED, Shape.NONE:
                await self._mark_unapplied(run_id, snapshot)
                report.recoveries.append(Recovery(run_id, RecoveryKind.START))
            case RunStatus.RUNNING, Shape.NONE:
                async with self._pool.connection() as conn:
                    await transitions.requeue(conn, run_id)
                await self._mark_unapplied(run_id, snapshot)
                report.recoveries.append(Recovery(run_id, RecoveryKind.START))
            case ((RunStatus.QUEUED | RunStatus.RUNNING), (Shape.MID | Shape.INTERRUPT)):
                if status is RunStatus.QUEUED:
                    async with self._pool.connection() as conn:
                        await transitions.mark_running(conn, run_id)
                if shape is Shape.INTERRUPT:
                    await self._driver.project(run_id)
                    report.published.append(run_id)
                    return
                await self._mark_unapplied(run_id, snapshot)
                report.recoveries.append(
                    Recovery(run_id, RecoveryKind.CONTINUE, accrued_s=row.accrued_s)
                )
            case RunStatus.AWAITING_REVIEW, Shape.INTERRUPT:
                report.left.append(run_id)
            case RunStatus.RESUMING, Shape.INTERRUPT:
                decision_id, decision = await self._claimed_decision(row)
                report.recoveries.append(
                    Recovery(
                        run_id,
                        RecoveryKind.RESUME,
                        accrued_s=row.accrued_s,
                        decision_id=decision_id,
                        delivery_attempt=row.delivery_attempt,
                        # A reject never delivers, so it never waits for the mock service.
                        wait_for_delivery=decision != DECISION_REJECT,
                    )
                )
            case ((RunStatus.RESUMING | RunStatus.DELIVERING), Shape.MID):
                state_decision = cast(RunState, snapshot.values).get("decision")
                report.recoveries.append(
                    Recovery(
                        run_id,
                        RecoveryKind.CONTINUE,
                        accrued_s=row.accrued_s,
                        delivery_attempt=row.delivery_attempt,
                        wait_for_delivery=state_decision != DECISION_REJECT,
                    )
                )
            case RunStatus.DELIVERY_FAILED, Shape.MID:
                report.left.append(run_id)
            case _:
                raise UnknownRecoveryState(f"run {run_id}: status {status} with {shape}")

    async def _end_unreconcilable(self, row: _Row, report: ReconcileReport) -> None:
        """End a run no executor would ever pick up, with reason `recovery_unknown`.

        `delivery_failed` for a run that was delivering (CC1: remote records may exist and the
        user keeps `retry-delivery`), `failed` otherwise; `delivery_failed` is already a
        resting state and is left as it is.
        """
        report.unknown.append(row.run_id)
        if row.status is RunStatus.DELIVERY_FAILED:
            return
        outcome = Outcome.DELIVERY_FAILED if row.status is RunStatus.DELIVERING else Outcome.FAILED
        try:
            async with self._pool.connection() as conn:
                await transitions.finish(
                    conn, row.run_id, outcome, reason=REASON_RECOVERY_UNKNOWN, repair=True
                )
        except TRANSIENT_DB_ERRORS:
            raise
        except Exception:
            logger.exception("recovery: could not end run %s; left as is", row.run_id)

    async def _nonterminal_rows(self) -> list[_Row]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id::text, status, active_elapsed_s, delivery_attempt, current_version "
                "FROM runs WHERE status = ANY(%s) ORDER BY created_at, id",
                ([s.value for s in NONTERMINAL_STATUSES],),
            )
            rows = await cur.fetchall()
        return [_Row(r[0], RunStatus(r[1]), float(r[2]), int(r[3]), int(r[4])) for r in rows]

    async def _claimed_decision(self, row: _Row) -> tuple[str, str]:
        """The decision row whose claim moved the run to `resuming` (CC2: one per version)."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id::text, decision FROM review_decisions WHERE run_id = %s "
                "AND expected_version = %s ORDER BY created_at DESC LIMIT 1",
                (row.run_id, row.current_version),
            )
            found = await cur.fetchone()
        if found is None:
            raise UnknownRecoveryState(f"run {row.run_id}: resuming with no stored decision")
        return str(found[0]), str(found[1])

    async def _mark_unapplied(self, run_id: str, snapshot: StateSnapshot) -> None:
        applied: list[Any] = []
        if snapshot.created_at is not None:
            applied = list(cast(RunState, snapshot.values).get("applied_llm_calls", []))
        async with self._pool.connection() as conn:
            count = await mark_unapplied(conn, run_id, NODE_DRAFT, [str(a) for a in applied])
        if count:
            logger.info("run %s: %d ledger rows reclassified unapplied", run_id, count)

    async def _repair_terminal_events(self) -> list[str]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT r.id::text FROM runs r WHERE r.status = ANY(%s) AND NOT EXISTS "
                "(SELECT 1 FROM run_events e WHERE e.run_id = r.id AND e.type = r.status)",
                ([s.value for s in TERMINAL_STATUSES],),
            )
            run_ids = [str(r[0]) for r in await cur.fetchall()]
        repaired = []
        for run_id in run_ids:
            snapshot = await self._driver.graph.aget_state(thread_config(run_id))
            values = cast(RunState, snapshot.values) if snapshot.created_at else {}
            async with self._pool.connection() as conn:
                if await transitions.repair_terminal_event(
                    conn, run_id, task_refs=values.get("task_refs", [])
                ):
                    repaired.append(run_id)
        return repaired
