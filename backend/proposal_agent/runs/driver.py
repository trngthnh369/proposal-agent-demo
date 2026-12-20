"""Drive one graph segment and project its outcome onto the run (CC1 write ordering).

A segment is either the start (brief to the review interrupt or a terminal state) or a
resume after a claimed review decision. The driver runs it with `durability="sync"`, so when
`ainvoke` returns every checkpoint of the segment is durable; only then does it write the
status, event and projections through `transitions`. P6's executor (`runs/service.py`) wraps
this with the queue, the semaphore and the active-time clock; the reconciler reuses `project`.

Outcome mapping:
- pending review interrupt -> `awaiting_review` (draft and gate projection);
- state outcome `failed` (validation exhausted, candidate failing its gates) -> `failed`;
- state outcome `rejected` / `completed` -> `rejected` / `completed`;
- `DeliveryError`, or any error once the run is `delivering` -> `delivery_failed`
  (retryable: remote records may exist, so never `failed`);
- `CandidateMismatch` -> `failed` with reason `candidate_mismatch`;
- the execution budget ran out (CC1) -> reason `deadline`: `failed` while drafting or before
  delivery, `delivery_failed` once `delivering`;
- any other error -> `failed` with reason `internal_error (<ExceptionType>)`; the message is
  logged, not stored, because it may carry driver or provider text (CC5).

The budget (`budget_s`) bounds `ainvoke` only, never the projection, so a deadline can not
cancel a status transaction half way. A cancellation from outside (shutdown) propagates and
writes nothing: the reconciler picks the run up on the next start.

Delivery attempts (CC1): a segment that may end a delivery carries the `delivery_attempt` it
started at; an outcome for an attempt a `retry-delivery` already superseded is dropped
(`Superseded`), never written over the newer attempt.

Errors outside the graph (a database error while projecting, for example) go through `settle`,
which is checkpoint-first: a checkpoint that already holds the review interrupt or a terminal
outcome is projected, never overwritten with `failed`; only a run whose checkpoint shows no
outcome gets the error.
"""

from __future__ import annotations

import asyncio
import logging
from enum import StrEnum
from typing import Any, Final, cast

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from proposal_agent.api.test_hooks import PausePoint, TestPauseController
from proposal_agent.domain.candidate import derived_totals
from proposal_agent.domain.schemas import GateResult, Proposal, RetrievalMode
from proposal_agent.graph.build import CandidateMismatch
from proposal_agent.graph.checkpointer import GRAPH_DURABILITY
from proposal_agent.graph.state import (
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    OUTCOME_REJECTED,
    RunState,
)
from proposal_agent.integrations.delivery import DeliveryError
from proposal_agent.obs.tracing import LangSmithTracer, TraceRecord, disable_implicit_tracing
from proposal_agent.runs import transitions
from proposal_agent.runs.transitions import Outcome, RunStatus, StaleDeliveryAttempt

logger = logging.getLogger(__name__)

REASON_CANDIDATE_MISMATCH = "candidate_mismatch"
REASON_DELIVERY = "delivery_error"
REASON_DEADLINE = "deadline"
REASON_NO_OUTCOME = "internal_error (graph ended without an outcome)"

# What a segment returns when its outcome was dropped for a superseded delivery attempt.
Superseded = None
SegmentResult = Outcome | None


def thread_config(run_id: str) -> RunnableConfig:
    """One LangGraph thread per run; the run id is the thread id."""
    return {"configurable": {"thread_id": run_id}}


# Errors that say the database was unreachable for a while, not that the run is wrong
# (`psycopg_pool.PoolTimeout` is an `OperationalError`). Retried, never written as a failure.
TRANSIENT_DB_ERRORS: Final = (psycopg.OperationalError,)


def internal_error_reason(exc: BaseException) -> str:
    if isinstance(exc, UnwrittenOutcome):
        return exc.reason
    return f"internal_error ({type(exc).__name__})"


def segment_statuses(
    delivery_attempt: int | None, *, drafting: bool | None = None
) -> frozenset[RunStatus]:
    """The statuses a segment owns while it runs (CC1).

    A drafting segment owns `queued` / `running`; a segment after a claimed decision or a
    delivery retry owns `resuming` / `delivering` at its attempt. Every executor path
    (`RunService`) passes `delivery_attempt` None exactly for drafting, so that is the default
    reading; `drafting` overrides it where the attempt could not be read.
    """
    is_drafting = delivery_attempt is None if drafting is None else drafting
    return transitions.DRAFTING_STATUSES if is_drafting else transitions.DECISION_STATUSES


class UnwrittenOutcome(RuntimeError):
    """The segment ended with `reason`, but a transient database error stopped the write."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"outcome not written: {reason}")
        self.reason = reason


class Shape(StrEnum):
    """Where a run's durable checkpoint stands (CC1: the checkpoint decides)."""

    NONE = "no_checkpoint"
    MID = "mid_graph"
    INTERRUPT = "pending_interrupt"
    TERMINAL = "terminal"


def shape_of(snapshot: StateSnapshot) -> Shape:
    if snapshot.created_at is None:
        return Shape.NONE
    if snapshot.interrupts:
        return Shape.INTERRUPT
    if not snapshot.next and cast(RunState, snapshot.values).get("outcome"):
        return Shape.TERMINAL
    return Shape.MID


class RunDriver:
    def __init__(
        self,
        graph: CompiledStateGraph[RunState, None, RunState, RunState],
        pool: AsyncConnectionPool[AsyncConnection],
        *,
        pause: TestPauseController | None = None,
        tracer: LangSmithTracer | None = None,
    ) -> None:
        self._graph = graph
        self._pool = pool
        self._pause = pause
        self._tracer = tracer

    @property
    def graph(self) -> CompiledStateGraph[RunState, None, RunState, RunState]:
        return self._graph

    async def start(self, run_id: str, *, budget_s: float | None = None) -> SegmentResult:
        """`queued` -> `running` -> segment -> projected outcome.

        Refuses a run whose thread already has a checkpoint: starting it again would merge a
        fresh initial state into it; use `continue_from_checkpoint` instead.
        """
        if await self.has_checkpoint(run_id):
            raise RuntimeError(f"run {run_id} already has a checkpoint; continue it instead")
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT brief, fault FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
            if row is None:
                raise LookupError(f"run {run_id} not found")
            await transitions.mark_running(conn, run_id)
        initial: RunState = {"run_id": run_id, "brief": row[0], "fault": row[1], "attempts": 0}
        return await self._segment(run_id, initial, budget_s=budget_s)

    async def has_checkpoint(self, run_id: str) -> bool:
        snapshot = await self._graph.aget_state(thread_config(run_id))
        return snapshot.created_at is not None

    async def continue_from_checkpoint(
        self,
        run_id: str,
        *,
        budget_s: float | None = None,
        delivery_attempt: int | None = None,
    ) -> SegmentResult:
        """Re-run from the latest checkpoint with no new input (P6 recovery, CC1 table).

        The caller has already set the matching status (for example `running`, or
        `delivering` for a delivery retry); the checkpoint decides where the graph resumes.
        """
        return await self._segment(
            run_id, None, budget_s=budget_s, delivery_attempt=delivery_attempt
        )

    async def resume(
        self,
        run_id: str,
        decision_id: str,
        *,
        budget_s: float | None = None,
        delivery_attempt: int | None = None,
    ) -> SegmentResult:
        """Resume a run already claimed (`resuming`, CC2) with its stored decision."""
        return await self._segment(
            run_id,
            Command(resume={"decision_id": decision_id}),
            budget_s=budget_s,
            delivery_attempt=delivery_attempt,
        )

    async def _segment(
        self,
        run_id: str,
        graph_input: RunState | Command[Any] | None,
        *,
        budget_s: float | None,
        delivery_attempt: int | None = None,
    ) -> SegmentResult:
        reason: str | None = None
        try:
            async with asyncio.timeout(budget_s) as budget:
                # CC5: never allow LangGraph's bundled langsmith client to auto-export traces.
                with disable_implicit_tracing():
                    await self._graph.ainvoke(
                        graph_input, thread_config(run_id), durability=GRAPH_DURABILITY
                    )
        except TimeoutError:
            if budget.expired():
                logger.warning("run %s exceeded its execution budget", run_id)
                reason = REASON_DEADLINE
            else:
                logger.exception("graph segment timed out inside a node for run %s", run_id)
                reason = internal_error_reason(TimeoutError())
        except DeliveryError:
            logger.warning("delivery failed for run %s", run_id, exc_info=True)
            reason = REASON_DELIVERY
        except CandidateMismatch:
            logger.error("candidate mismatch for run %s", run_id, exc_info=True)
            reason = REASON_CANDIDATE_MISMATCH
        except Exception as exc:
            logger.exception("graph segment failed for run %s", run_id)
            reason = internal_error_reason(exc)
        if reason is None:
            if self._pause is not None:
                await self._pause.wait_if(PausePoint.BEFORE_PROJECT, run_id)
            outcome = await self.project(run_id, delivery_attempt=delivery_attempt)
            await self._maybe_export_trace(run_id, status=outcome.value if outcome else "unknown")
            return outcome
        await self._maybe_export_trace(run_id, status="error", error_type=reason)
        try:
            return await self.finish_error(run_id, reason, delivery_attempt)
        except TRANSIENT_DB_ERRORS as exc:
            # Keep the reason for the executor's settle retry instead of losing it to the
            # database error that interrupted the write.
            raise UnwrittenOutcome(reason) from exc

    async def _maybe_export_trace(
        self, run_id: str, *, status: str, error_type: str | None = None
    ) -> None:
        if self._tracer is None:
            return
        try:
            snapshot = await self._graph.aget_state(thread_config(run_id))
            values = cast(RunState, snapshot.values) if snapshot.created_at is not None else {}
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT provider, requested_model, node, latency_ms, input_tokens, "
                    "output_tokens, cache_tokens, cost_usd FROM llm_calls "
                    "WHERE run_id = %s AND kind <> 'embedding' ORDER BY created_at",
                    (run_id,),
                )
                rows = list(await cur.fetchall())
            providers = sorted({str(r[0]) for r in rows if r[0]})
            models = sorted({str(r[1]) for r in rows if r[1]})
            nodes = tuple(dict.fromkeys(str(r[2]) for r in rows if r[2]))
            timings: dict[str, int] = {}
            in_tok = out_tok = cache_tok = 0
            cost_sum = 0.0
            cost_unknown = False
            for row in rows:
                node_name = str(row[2])
                timings[node_name] = timings.get(node_name, 0) + int(row[3] or 0)
                in_tok += int(row[4] or 0)
                out_tok += int(row[5] or 0)
                cache_tok += int(row[6] or 0)
                if row[7] is None:
                    cost_unknown = True
                else:
                    cost_sum += float(row[7])
            record = TraceRecord(
                run_id=run_id,
                mode="live",
                provider=providers[0] if providers else "unknown",
                model=models[0] if models else "unknown",
                node_names=nodes,
                timings_ms=timings,
                token_counts={"input": in_tok, "output": out_tok, "cache": cache_tok},
                cost_usd=None if (cost_unknown or not rows) else round(cost_sum, 6),
                status=status,
                error_type=error_type,
                brief_text=values.get("brief"),
                output_text=values.get("raw_output"),
            )
            trace_url = await self._tracer.export_run(record)
            if trace_url:
                async with self._pool.connection() as conn:
                    await transitions.set_trace_url(conn, run_id, trace_url)
        except Exception:
            logger.warning("run %s: trace export skipped after error", run_id, exc_info=True)

    async def project(
        self, run_id: str, *, delivery_attempt: int | None = None, repair: bool = False
    ) -> SegmentResult:
        """Write the outcome the durable checkpoint shows (also used by P6 recovery).

        `repair=True` (reconciler): a terminal checkpoint is copied whatever nonterminal
        status the run row holds (CC1 table, last row).
        """
        snapshot = await self._graph.aget_state(thread_config(run_id))
        values = cast(RunState, snapshot.values)
        try:
            async with self._pool.connection() as conn:
                if snapshot.interrupts:
                    proposal = Proposal.model_validate(values["proposal"])
                    mode = values.get("retrieval_mode")
                    await transitions.publish_draft(
                        conn,
                        run_id,
                        version=values["version"],
                        proposal=values["proposal"],
                        totals=derived_totals(proposal),
                        gate_results=[GateResult.model_validate(r) for r in values["gate_results"]],
                        retrieval_mode=RetrievalMode(mode) if mode else None,
                    )
                    return Outcome.AWAITING_REVIEW
                outcome = values.get("outcome")
                if outcome == OUTCOME_COMPLETED:
                    await transitions.finish(
                        conn,
                        run_id,
                        Outcome.COMPLETED,
                        task_refs=values.get("task_refs", []),
                        delivery_attempt=delivery_attempt,
                        repair=repair,
                    )
                    return Outcome.COMPLETED
                if outcome == OUTCOME_REJECTED:
                    await transitions.finish(conn, run_id, Outcome.REJECTED, repair=repair)
                    return Outcome.REJECTED
                reason = values.get("failure_reason") if outcome == OUTCOME_FAILED else None
                if repair and outcome == OUTCOME_FAILED:
                    await transitions.finish(
                        conn, run_id, Outcome.FAILED, reason=reason, repair=True
                    )
                    return Outcome.FAILED
        except StaleDeliveryAttempt:
            logger.warning("run %s: dropped the outcome of a superseded delivery", run_id)
            return Superseded
        return await self.finish_error(run_id, reason or REASON_NO_OUTCOME, delivery_attempt)

    async def settle(
        self,
        run_id: str,
        reason: str,
        delivery_attempt: int | None = None,
        *,
        drafting: bool | None = None,
    ) -> SegmentResult:
        """Record a segment that ended with an error outside the graph (checkpoint-first).

        A terminal checkpoint, or a review interrupt on a `running` run, is projected as it
        stands, so an error after a durable draft never turns a reviewable run into `failed`;
        otherwise the run gets `reason` (`failed`, or `delivery_failed` while delivering).
        Safe to repeat: a transition that already committed makes the repeat raise
        `IllegalTransition`, and nothing is written twice. The error is written only from the
        statuses the crashed segment owned (`segment_statuses`): a settle retried after the
        run moved on (a review claimed it, a retry-delivery took it) writes nothing.
        """
        snapshot = await self._graph.aget_state(thread_config(run_id))
        shape = shape_of(snapshot)
        # A pending review interrupt is a fresh draft only while the run is `running`; for a
        # `resuming` run it is the review the failed resume never got past.
        if shape is Shape.TERMINAL or (
            shape is Shape.INTERRUPT and await self._status(run_id) is RunStatus.RUNNING
        ):
            return await self.project(run_id, delivery_attempt=delivery_attempt)
        owned = segment_statuses(delivery_attempt, drafting=drafting)
        return await self.finish_error(run_id, reason, delivery_attempt, owned=owned)

    async def _status(self, run_id: str) -> RunStatus | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
        return RunStatus(row[0]) if row is not None else None

    async def finish_error(
        self,
        run_id: str,
        reason: str,
        delivery_attempt: int | None = None,
        *,
        owned: frozenset[RunStatus] | None = None,
    ) -> SegmentResult:
        """`delivery_failed` when the run is `delivering`, `failed` otherwise (CC1).

        `owned` (a late write, `settle`): only from the statuses the failed segment owned
        (`segment_statuses`); the segment's own error path writes while it still owns the run.
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
            delivering = row is not None and row[0] == RunStatus.DELIVERING.value
            outcome = Outcome.DELIVERY_FAILED if delivering else Outcome.FAILED
            try:
                await transitions.finish(
                    conn,
                    run_id,
                    outcome,
                    reason=reason,
                    delivery_attempt=delivery_attempt,
                    only_from=owned,
                )
            except StaleDeliveryAttempt:
                logger.warning("run %s: dropped the failure of a superseded delivery", run_id)
                return Superseded
        return outcome
