"""Drive one graph segment and project its outcome onto the run (CC1 write ordering).

A segment is either the start (brief to the review interrupt or a terminal state) or a
resume after a claimed review decision. The driver runs it with `durability="sync"`, so when
`ainvoke` returns every checkpoint of the segment is durable; only then does it write the
status, event and projections through `transitions`. P6's executor wraps this with the queue,
the semaphore and the execution budgets; the reconciler reuses `project`.

Outcome mapping:
- pending review interrupt -> `awaiting_review` (draft and gate projection);
- state outcome `failed` (validation exhausted, candidate failing its gates) -> `failed`;
- state outcome `rejected` / `completed` -> `rejected` / `completed`;
- `DeliveryError`, or any error once the run is `delivering` -> `delivery_failed`
  (retryable: remote records may exist, so never `failed`);
- `CandidateMismatch` -> `failed` with reason `candidate_mismatch`;
- any other error -> `failed` with reason `internal_error (<ExceptionType>)`; the message is
  logged, not stored, because it may carry driver text.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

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
from proposal_agent.runs import transitions
from proposal_agent.runs.transitions import Outcome, RunStatus

logger = logging.getLogger(__name__)

REASON_CANDIDATE_MISMATCH = "candidate_mismatch"
REASON_DELIVERY = "delivery_error"
REASON_NO_OUTCOME = "internal_error (graph ended without an outcome)"


def thread_config(run_id: str) -> RunnableConfig:
    """One LangGraph thread per run; the run id is the thread id."""
    return {"configurable": {"thread_id": run_id}}


class RunDriver:
    def __init__(
        self,
        graph: CompiledStateGraph[RunState, None, RunState, RunState],
        pool: AsyncConnectionPool[AsyncConnection],
    ) -> None:
        self._graph = graph
        self._pool = pool

    async def start(self, run_id: str) -> Outcome:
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
        return await self._segment(run_id, initial)

    async def has_checkpoint(self, run_id: str) -> bool:
        snapshot = await self._graph.aget_state(thread_config(run_id))
        return snapshot.created_at is not None

    async def continue_from_checkpoint(self, run_id: str) -> Outcome:
        """Re-run from the latest checkpoint with no new input (P6 recovery, CC1 table).

        The caller has already set the matching status (for example `running`, or
        `delivering` for a delivery retry); the checkpoint decides where the graph resumes.
        """
        return await self._segment(run_id, None)

    async def resume(self, run_id: str, decision_id: str) -> Outcome:
        """Resume a run already claimed (`resuming`, CC2) with its stored decision."""
        return await self._segment(run_id, Command(resume={"decision_id": decision_id}))

    async def _segment(self, run_id: str, graph_input: RunState | Command[Any] | None) -> Outcome:
        try:
            await self._graph.ainvoke(
                graph_input, thread_config(run_id), durability=GRAPH_DURABILITY
            )
        except DeliveryError:
            logger.warning("delivery failed for run %s", run_id, exc_info=True)
            return await self._finish_error(run_id, REASON_DELIVERY)
        except CandidateMismatch:
            logger.error("candidate mismatch for run %s", run_id, exc_info=True)
            return await self._finish_error(run_id, REASON_CANDIDATE_MISMATCH)
        except Exception as exc:
            logger.exception("graph segment failed for run %s", run_id)
            return await self._finish_error(run_id, f"internal_error ({type(exc).__name__})")
        return await self.project(run_id)

    async def project(self, run_id: str) -> Outcome:
        """Write the outcome the durable checkpoint shows (also used by P6 recovery)."""
        snapshot = await self._graph.aget_state(thread_config(run_id))
        values = cast(RunState, snapshot.values)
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
                    conn, run_id, Outcome.COMPLETED, task_refs=values.get("task_refs", [])
                )
                return Outcome.COMPLETED
            if outcome == OUTCOME_REJECTED:
                await transitions.finish(conn, run_id, Outcome.REJECTED)
                return Outcome.REJECTED
            reason = values.get("failure_reason") if outcome == OUTCOME_FAILED else None
        return await self._finish_error(run_id, reason or REASON_NO_OUTCOME)

    async def _finish_error(self, run_id: str, reason: str) -> Outcome:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
            delivering = row is not None and row[0] == RunStatus.DELIVERING.value
            outcome = Outcome.DELIVERY_FAILED if delivering else Outcome.FAILED
            await transitions.finish(conn, run_id, outcome, reason=reason)
        return outcome
