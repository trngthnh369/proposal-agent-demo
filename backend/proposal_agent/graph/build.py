"""The LangGraph run (plan: Graph). Nodes close over `GraphDeps`; state is JSON-safe.

    intake -> retrieve -> draft -> validate --(invalid, < 3 attempts)--> draft
                                      |--(invalid, 3 attempts)--> END (outcome failed)
                                      `--(valid)--> gates -> review (interrupt only)
    review -> apply_edits --(reject)--> END (outcome rejected)
                          |--(approve over failing stored gates)--> END (outcome failed)
                          |--(approve, no edits)--> create_tasks
                          `--(approve with edits)--> gates -> create_tasks -> END (completed)

- `review` holds nothing but `interrupt()`: LangGraph re-runs an interrupted node from its
  top on resume (ADR-001). The resume value is `{"decision_id": <review_decisions.id>}`;
  `apply_edits` loads that stored decision, so recovery resumes with exactly what P5 stored.
- `apply_edits` recomputes the candidate from the stored edits and fails loudly
  (`CandidateMismatch`) unless it equals the candidate version and payload hash bound in the
  decision (CC2).
- Graph nodes never write `runs.status`, with one exception: `create_tasks` calls
  `transitions.begin_delivery` first, which persists the approved version before any
  external call (CC4) and reflects the durable checkpoint taken before the node.
- Progress events (`node_started`, `node_finished`, `attempt_failed`) are informational and
  may repeat when a node re-runs after a crash.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from proposal_agent.api.test_hooks import PausePoint, TestPauseController
from proposal_agent.domain.candidate import (
    candidate_from_edit,
    candidate_payload_hash,
    derived_totals,
    proposal_payload,
)
from proposal_agent.domain.catalog import capabilities_for_proposal
from proposal_agent.domain.gates import GateContext, advisory_flags, blocking_failures, run_gates
from proposal_agent.domain.intake_rules import extract_intake
from proposal_agent.domain.llm_dto import IntakeDto, parse_llm_intake, parse_llm_proposal
from proposal_agent.domain.schemas import (
    Category,
    Fault,
    GateResult,
    HoursRange,
    IntakeResult,
    Proposal,
    ProposalEdit,
    RetrievedLineItem,
)
from proposal_agent.domain.totals import compute_totals
from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.graph.drafters import Drafter, DraftRequest
from proposal_agent.graph.queries import load_decision, load_hours_ranges
from proposal_agent.graph.state import (
    MAX_DRAFT_ATTEMPTS,
    NODE_APPLY_EDITS,
    NODE_CREATE_TASKS,
    NODE_DRAFT,
    NODE_GATES,
    NODE_INTAKE,
    NODE_RETRIEVE,
    NODE_REVIEW,
    NODE_VALIDATE,
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    OUTCOME_REJECTED,
    AttemptResult,
    RunState,
)
from proposal_agent.integrations.delivery import (
    DEAL_ITEM_ID,
    EPIC_ITEM_ID,
    DeliveryCall,
    DeliveryClient,
    DeliveryTarget,
    idempotency_key,
)
from proposal_agent.llm.ledger import LedgerScope, ledger_scope
from proposal_agent.llm.prompts import build_intake_messages
from proposal_agent.llm.provider import CallContext, LLMProvider, ProviderError, StopReason
from proposal_agent.retrieval import Retriever
from proposal_agent.runs import transitions
from proposal_agent.runs.transitions import EventType

logger = logging.getLogger(__name__)
LIVE_INTAKE_MAX_TOKENS = 1024

DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"
REASON_VALIDATION = "validation_failed: no schema-valid draft after 3 attempts"
REASON_CANDIDATE_GATES = "candidate_rejected_by_gates: the approved version fails its gates"
_MAX_ERROR_CHARS = 300
BRIEF_EXCERPT_CHARS = 500

Node = Callable[[RunState], Awaitable[dict[str, Any]]]


class CandidateMismatch(RuntimeError):
    """`apply_edits` produced a version other than the one bound in the stored decision."""


@dataclass(frozen=True)
class GraphDeps:
    pool: AsyncConnectionPool[AsyncConnection]
    drafter: Drafter
    # Takes its own pooled connection per query (`PooledChunkStore`): the node holds none
    # while the brief is embedded and the embedding call is ledgered.
    retriever: Retriever
    delivery: DeliveryClient
    barrier: NodeBarrier | None = None
    pause: TestPauseController | None = None
    # Live mode sets a ledgered provider for structured intake with rules fallback (P10).
    intake_provider: LLMProvider | None = None


def build_graph(
    deps: GraphDeps,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None,
    testing_enabled: bool,
) -> CompiledStateGraph[RunState, None, RunState, RunState]:
    if deps.barrier is not None and not testing_enabled:
        raise ValueError("the graph barrier is a test hook and needs TESTING_ENABLED=1")
    if deps.pause is not None and not testing_enabled:
        raise ValueError("the pause hook is a test hook and needs TESTING_ENABLED=1")
    nodes = _Nodes(deps)
    graph = StateGraph(RunState)
    for name, node in (
        (NODE_INTAKE, nodes.intake),
        (NODE_RETRIEVE, nodes.retrieve),
        (NODE_DRAFT, nodes.draft),
        (NODE_VALIDATE, nodes.validate),
        (NODE_GATES, nodes.gates),
        (NODE_REVIEW, nodes.review),
        (NODE_APPLY_EDITS, nodes.apply_edits),
        (NODE_CREATE_TASKS, nodes.create_tasks),
    ):
        # The review node stays bare: no events, no barrier, nothing before interrupt().
        action: Any = node if name == NODE_REVIEW else nodes.wrap(name, node)
        graph.add_node(name, action)
    graph.add_edge(START, NODE_INTAKE)
    graph.add_edge(NODE_INTAKE, NODE_RETRIEVE)
    graph.add_edge(NODE_RETRIEVE, NODE_DRAFT)
    graph.add_edge(NODE_DRAFT, NODE_VALIDATE)
    graph.add_conditional_edges(NODE_VALIDATE, _after_validate, [NODE_DRAFT, NODE_GATES, END])
    graph.add_conditional_edges(NODE_GATES, _after_gates, [NODE_REVIEW, NODE_CREATE_TASKS, END])
    graph.add_edge(NODE_REVIEW, NODE_APPLY_EDITS)
    graph.add_conditional_edges(
        NODE_APPLY_EDITS, _after_apply_edits, [NODE_GATES, NODE_CREATE_TASKS, END]
    )
    graph.add_edge(NODE_CREATE_TASKS, END)
    return graph.compile(checkpointer=checkpointer)


def _after_validate(state: RunState) -> str:
    if state.get("outcome") == OUTCOME_FAILED:
        return END
    if state.get("validation_errors"):
        return NODE_DRAFT
    return NODE_GATES


def _after_gates(state: RunState) -> str:
    if state.get("outcome") == OUTCOME_FAILED:
        return END
    if state.get("review_decision_id") is None:
        return NODE_REVIEW
    return NODE_CREATE_TASKS


def _after_apply_edits(state: RunState) -> str:
    if state.get("outcome") in (OUTCOME_REJECTED, OUTCOME_FAILED):
        return END
    return NODE_GATES if state.get("edited") else NODE_CREATE_TASKS


class _Nodes:
    def __init__(self, deps: GraphDeps) -> None:
        self._deps = deps

    def wrap(self, name: str, node: Node) -> Node:
        async def wrapped(state: RunState) -> dict[str, Any]:
            if self._deps.barrier is not None:
                await self._deps.barrier.wait_before(name)
            if self._deps.pause is not None:
                await self._deps.pause.wait_if(f"before_node:{name}", state.get("run_id"))
            await self._event(state, EventType.NODE_STARTED, {"node": name})
            token = ledger_scope.set(LedgerScope(run_id=state["run_id"], node=name))
            try:
                update = await node(state)
            finally:
                ledger_scope.reset(token)
            await self._event(state, EventType.NODE_FINISHED, {"node": name})
            return update

        return wrapped

    async def _event(self, state: RunState, event: EventType, payload: Mapping[str, Any]) -> None:
        async with self._deps.pool.connection() as conn:
            await transitions.append_event(conn, state["run_id"], event, payload)

    async def intake(self, state: RunState) -> dict[str, Any]:
        brief = state["brief"]
        provider = self._deps.intake_provider
        if provider is None:
            return {"intake": extract_intake(brief).model_dump(mode="json")}
        ctx = CallContext(node=NODE_INTAKE, run_id=state["run_id"])
        try:
            result = await provider.generate_structured(
                IntakeDto,
                build_intake_messages(brief),
                LIVE_INTAKE_MAX_TOKENS,
                ctx,
            )
            if result.stop_reason is not StopReason.END_TURN:
                raise ValueError(f"intake stopped with {result.stop_reason.value}")
            parsed = parse_llm_intake(result.raw_text)
        except (ProviderError, ValidationError, ValueError) as exc:
            logger.warning(
                "live intake failed for run %s (%s); falling back to rules",
                state["run_id"],
                type(exc).__name__,
            )
            return {"intake": extract_intake(brief).model_dump(mode="json")}
        return {"intake": parsed.model_dump(mode="json")}

    async def retrieve(self, state: RunState) -> dict[str, Any]:
        intake = IntakeResult.model_validate(state["intake"])
        capabilities = capabilities_for_proposal(intake.requested_capabilities)
        result = await self._deps.retriever.retrieve(state["brief"], capabilities=capabilities)
        async with self._deps.pool.connection() as conn:
            ranges = await load_hours_ranges(conn)
        # result.reason may hold raw driver or embedder text (P3 security note): it never
        # enters state, events or the interrupt payload; the retriever logs the failures.
        retrieved = [
            line.model_dump(mode="json") for item in result.items for line in item.line_items
        ]
        similar = [
            {
                "id": item.proposal_id,
                "title": item.client_name,
                "industry": item.industry,
                "score": round(item.score, 4),
            }
            for item in result.items
        ]
        return {
            "retrieved": retrieved,
            "similar": similar,
            "retrieval_mode": result.mode.value,
            "hours_ranges": {str(k): v.model_dump(mode="json") for k, v in ranges.items()},
        }

    async def draft(self, state: RunState) -> dict[str, Any]:
        attempt = state.get("attempts", 0) + 1
        fault = state.get("fault")
        output = await self._deps.drafter.draft(
            DraftRequest(
                run_id=state["run_id"],
                attempt=attempt,
                brief=state["brief"],
                intake=IntakeResult.model_validate(state["intake"]),
                retrieved=tuple(
                    RetrievedLineItem.model_validate(item) for item in state["retrieved"]
                ),
                hours_ranges=_ranges(state),
                fault=Fault(fault) if fault else None,
                previous_errors=tuple(state.get("validation_errors", ())),
            )
        )
        applied = list(state.get("applied_llm_calls", []))
        if output.llm_call_id is not None:
            applied.append(output.llm_call_id)
        return {
            "attempts": attempt,
            "raw_output": output.raw_text,
            "stop_reason": output.stop_reason.value,
            "applied_llm_calls": applied,
        }

    async def validate(self, state: RunState) -> dict[str, Any]:
        attempt = state["attempts"]
        proposal, errors = _parse(state["raw_output"], StopReason(state["stop_reason"]))
        results: list[AttemptResult] = [
            *state.get("attempt_results", []),
            {"attempt": attempt, "valid": not errors, "errors": errors},
        ]
        if proposal is not None:
            return {
                "proposal": proposal_payload(proposal),
                "version": 1,
                "attempt_results": results,
                "validation_errors": [],
            }
        await self._event(
            state, EventType.ATTEMPT_FAILED, {"attempt": attempt, "error_count": len(errors)}
        )
        update: dict[str, Any] = {"attempt_results": results, "validation_errors": errors}
        if attempt >= MAX_DRAFT_ATTEMPTS:
            update |= {"outcome": OUTCOME_FAILED, "failure_reason": REASON_VALIDATION}
        return update

    async def gates(self, state: RunState) -> dict[str, Any]:
        is_draft = state.get("review_decision_id") is None
        results = run_gates(
            Proposal.model_validate(state["proposal"]),
            GateContext(
                intake=IntakeResult.model_validate(state["intake"]),
                hours_ranges=_ranges(state),
                is_draft=is_draft,
            ),
        )
        update: dict[str, Any] = {"gate_results": [r.model_dump(mode="json") for r in results]}
        if not is_draft:
            # P5 checked the candidate before claiming; failing here means the stored
            # decision and the graph disagree, which must not deliver silently.
            unapproved_flags = advisory_flags(results) and not state.get("advisory_override")
            if blocking_failures(results) or unapproved_flags:
                update |= {"outcome": OUTCOME_FAILED, "failure_reason": REASON_CANDIDATE_GATES}
        return update

    async def review(self, state: RunState) -> dict[str, Any]:
        answer = interrupt({"version": state["version"]})
        return {"review_decision_id": str(answer["decision_id"])}

    async def apply_edits(self, state: RunState) -> dict[str, Any]:
        async with self._deps.pool.connection() as conn:
            stored = await load_decision(conn, state["run_id"], state["review_decision_id"])
        if stored.expected_version != state["version"]:
            raise CandidateMismatch(
                f"decision targets version {stored.expected_version}, run is at {state['version']}"
            )
        if stored.decision == DECISION_REJECT:
            return {"decision": DECISION_REJECT, "outcome": OUTCOME_REJECTED}
        if stored.decision != DECISION_APPROVE:
            raise CandidateMismatch(f"unknown stored decision {stored.decision!r}")
        update: dict[str, Any] = {
            "decision": DECISION_APPROVE,
            "advisory_override": stored.advisory_override,
            "edited": stored.edits is not None,
        }
        if stored.edits is None:
            # Approve as is: the draft's stored gate results decide (CC2). P5 checks them
            # before claiming; a decision that disagrees must not deliver silently.
            results = [GateResult.model_validate(r) for r in state["gate_results"]]
            if blocking_failures(results) or (
                advisory_flags(results) and not stored.advisory_override
            ):
                return update | {
                    "outcome": OUTCOME_FAILED,
                    "failure_reason": REASON_CANDIDATE_GATES,
                }
            return update
        candidate = candidate_from_edit(ProposalEdit.model_validate(stored.edits))
        version = state["version"] + 1
        if (
            stored.candidate_version != version
            or stored.candidate_payload_hash != candidate_payload_hash(candidate)
        ):
            raise CandidateMismatch(
                "the edited candidate differs from the version bound in the review decision"
            )
        return update | {"proposal": proposal_payload(candidate), "version": version}

    async def create_tasks(self, state: RunState) -> dict[str, Any]:
        run_id = state["run_id"]
        version = state["version"]
        proposal = Proposal.model_validate(state["proposal"])
        gate_results = (
            [GateResult.model_validate(r) for r in state["gate_results"]]
            if state.get("edited")
            else None
        )
        async with self._deps.pool.connection() as conn:
            proposal_id = await transitions.begin_delivery(
                conn,
                run_id,
                version=version,
                proposal=state["proposal"],
                totals=derived_totals(proposal),
                gate_results=gate_results,
                advisory_override=bool(state.get("advisory_override")),
            )
        if self._deps.pause is not None:
            await self._deps.pause.wait_if(PausePoint.AFTER_BEGIN_DELIVERY, run_id)
        refs = []
        epic_key: str | None = None
        for call in _delivery_calls(run_id, proposal_id, version, proposal, state["brief"]):
            if call.target is not DeliveryTarget.EPIC:
                # Issues hang under the epic and the deal names it. An epic replay returns
                # the same external id, so a retry rebuilds identical payloads (CC4).
                call = replace(call, payload={**call.payload, "epic_key": epic_key})
            ref = await self._deps.delivery.create(call)
            if ref.target is DeliveryTarget.EPIC:
                epic_key = ref.external_id
                if self._deps.pause is not None:
                    await self._deps.pause.wait_if(PausePoint.AFTER_EPIC_DELIVERY, run_id)
            refs.append(
                {"target": ref.target.value, "item_id": ref.item_id, "external_id": ref.external_id}
            )
        return {"task_refs": refs, "outcome": OUTCOME_COMPLETED}


def _ranges(state: RunState) -> dict[Category, HoursRange]:
    return {
        Category(key): HoursRange.model_validate(value)
        for key, value in state.get("hours_ranges", {}).items()
    }


def _parse(raw: str, stop: StopReason) -> tuple[Proposal | None, list[str]]:
    """Parse one attempt; a refusal or max-tokens stop is an invalid attempt."""
    if stop in (StopReason.REFUSAL, StopReason.MAX_TOKENS):
        return None, [f"The model stopped with {stop.value} before a complete answer."]
    try:
        return parse_llm_proposal(raw), []
    except ValidationError as exc:
        # include_input=False: never echo model output back verbatim (CC6).
        return None, [
            f"{'.'.join(str(part) for part in error['loc']) or '(root)'}: {error['msg']}"[
                :_MAX_ERROR_CHARS
            ]
            for error in exc.errors(include_url=False, include_input=False)
        ]


def _delivery_calls(
    run_id: str, proposal_id: str, version: int, proposal: Proposal, brief: str
) -> list[DeliveryCall]:
    """Epic, one issue per scope item, one deal update; payloads from the approved version.

    The epic also carries a deterministic excerpt of the run's stored brief, so the sales
    context travels with it; the excerpt is the same on every retry.
    """
    totals = derived_totals(proposal)

    def call(target: DeliveryTarget, item_id: str, payload: dict[str, Any]) -> DeliveryCall:
        return DeliveryCall(
            run_id=run_id,
            proposal_id=proposal_id,
            version=version,
            target=target,
            item_id=item_id,
            idempotency_key=idempotency_key(proposal_id, version, target, item_id),
            payload=payload,
        )

    calls = [
        call(
            DeliveryTarget.EPIC,
            EPIC_ITEM_ID,
            {"summary": proposal.summary, "brief_excerpt": _excerpt(brief)},
        )
    ]
    for scope in proposal.scope_items:
        lines = [line for line in proposal.line_items if line.scope_item_id == scope.id]
        calls.append(
            call(
                DeliveryTarget.ISSUE,
                scope.id,
                {
                    "title": scope.title,
                    "description": scope.description,
                    "hours": str(compute_totals(lines).total_hours),
                },
            )
        )
    calls.append(
        call(
            DeliveryTarget.DEAL,
            DEAL_ITEM_ID,
            {"total_hours": str(totals.total_hours), "total_usd": str(totals.total_usd)},
        )
    )
    return calls


def _excerpt(brief: str) -> str:
    if len(brief) <= BRIEF_EXCERPT_CHARS:
        return brief
    return brief[: BRIEF_EXCERPT_CHARS - 3] + "..."
