"""Review submission service (CC2): replay, decision table, decision row and claim.

Order of a submission, each step only when the previous one did not answer:

1. Request shape: `reject` with edits -> 422.
2. Replay BEFORE any claim: a stored row with the same `(run_id, submission_id)` and the same
   request hash -> 200 with the stored response, whatever the run status now is; the same
   pair with another request -> 409.
3. The run must be `awaiting_review` at `expected_version`, with the checkpoint holding the
   pending review interrupt at that version -> otherwise 409.
4. Decision table, on the checkpoint state (the same intake, hours ranges and stored gate
   results the graph re-checks after resume, so a 200 never ends in a gate failure):
   - `reject` -> claimed with no gate check;
   - `approve` without edits -> the draft's stored gate results decide;
   - `approve` with edits -> the candidate built by `domain.candidate` from the edits, with
     derived totals, through the pure gates (`is_draft=False`);
   blocking failures -> 409 with the gate results; advisory flags without
   `advisory_override` -> 409 with the advisory results. Nothing is claimed on a 409.
5. One transaction: insert the decision row (decision, canonical edits, override, request
   hash, candidate version and payload hash, immutable response), THEN the conditional claim
   (`transitions.claim_for_resume`). Inserting first matters: the loser of a race on the same
   submission id fails on the unique key, rolls back, re-reads the winner's row and answers
   with it (never a 500, never a 409). Zero rows claimed rolls the whole transaction back,
   decision row included, and re-checks replay before answering 409.
6. After commit only, `RunScheduler.resume(run_id, decision_id)`; never on a replay. If that
   call fails, the run stays `resuming` with its stored decision; the P6 reconciler resumes
   such runs (CC1 recovery table), since a client retry only replays.

`runs.status` is written only through `runs.transitions` (CC1).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

import psycopg
from langgraph.graph.state import CompiledStateGraph
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from proposal_agent.domain.candidate import (
    candidate_from_edit,
    candidate_payload_hash,
    payload_hash,
)
from proposal_agent.domain.gates import GateContext, advisory_flags, blocking_failures, run_gates
from proposal_agent.domain.schemas import (
    Category,
    GateResult,
    HoursRange,
    IntakeResult,
    Proposal,
    ProposalEdit,
)
from proposal_agent.graph.state import RunState
from proposal_agent.runs import transitions
from proposal_agent.runs.driver import thread_config
from proposal_agent.runs.transitions import RunStatus

DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"

ERROR_EDITS_ON_REJECT = "edits_not_allowed_on_reject"
ERROR_SUBMISSION_CONFLICT = "submission_id_reused_with_a_different_request"
ERROR_NOT_CLAIMABLE = "run_not_awaiting_review_at_expected_version"
ERROR_BLOCKING = "blocking_gates_failed"
ERROR_ADVISORY = "advisory_override_required"
ERROR_NOT_FOUND = "run_not_found"
ERROR_INVALID_EDITS = "edits_do_not_form_a_valid_proposal"


class ReviewRequest(BaseModel):
    """`POST /api/runs/{id}/review` body (P6 serves it)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_version: int = Field(ge=1, le=1_000_000)
    submission_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    decision: Literal["approve", "reject"]
    edits: ProposalEdit | None = None
    advisory_override: bool = False


@dataclass(frozen=True)
class ReviewResult:
    status_code: int
    body: dict[str, Any]
    decision_id: str | None = None
    replayed: bool = False


@dataclass(frozen=True)
class ReviewInputs:
    """What the reviewer saw: the checkpoint state at the pending review interrupt."""

    version: int
    proposal: Proposal
    gate_results: tuple[GateResult, ...]
    intake: IntakeResult
    hours_ranges: Mapping[Category, HoursRange]


class RunScheduler(Protocol):
    """Resumes a claimed run: inline in P5 tests, the P6 executor in production."""

    async def resume(self, run_id: str, decision_id: str) -> None: ...


class ReviewStateSource(Protocol):
    async def review_inputs(self, run_id: str) -> ReviewInputs | None: ...


class CheckpointReviewSource:
    """Reads `ReviewInputs` from the run's LangGraph checkpoint."""

    def __init__(self, graph: CompiledStateGraph[RunState, None, RunState, RunState]) -> None:
        self._graph = graph

    async def review_inputs(self, run_id: str) -> ReviewInputs | None:
        snapshot = await self._graph.aget_state(thread_config(run_id))
        if not snapshot.interrupts:
            return None
        values = cast(RunState, snapshot.values)
        return ReviewInputs(
            version=values["version"],
            proposal=Proposal.model_validate(values["proposal"]),
            gate_results=tuple(GateResult.model_validate(r) for r in values["gate_results"]),
            intake=IntakeResult.model_validate(values["intake"]),
            hours_ranges={
                Category(key): HoursRange.model_validate(value)
                for key, value in values.get("hours_ranges", {}).items()
            },
        )


@dataclass(frozen=True)
class _Claim:
    candidate_version: int | None
    candidate_payload_hash: str | None


class _NotClaimed(Exception):
    """Raised inside the transaction to roll back the decision row."""


def request_hash(request: ReviewRequest) -> str:
    """sha256 over the validated, canonical request (the submission id is the key, not data)."""
    return payload_hash(request.model_dump(mode="json", exclude={"submission_id"}))


class ReviewService:
    def __init__(
        self,
        pool: AsyncConnectionPool[AsyncConnection],
        state: ReviewStateSource,
        scheduler: RunScheduler,
    ) -> None:
        self._pool = pool
        self._state = state
        self._scheduler = scheduler

    async def submit(self, run_id: str, request: ReviewRequest) -> ReviewResult:
        if request.decision == DECISION_REJECT and request.edits is not None:
            return ReviewResult(422, {"error": ERROR_EDITS_ON_REJECT})
        canonical = _canonical_uuid(run_id)
        if canonical is None:
            return ReviewResult(404, {"error": ERROR_NOT_FOUND})
        # The checkpoint thread id and stored responses use the canonical spelling.
        run_id = canonical
        digest = request_hash(request)
        replay = await self._replay(run_id, request.submission_id, digest)
        if replay is not None:
            return replay

        run = await self._run(run_id)
        if run is None:
            return ReviewResult(404, {"error": ERROR_NOT_FOUND})
        status, current_version = run
        if status != RunStatus.AWAITING_REVIEW.value or current_version != request.expected_version:
            return _not_claimable(status, current_version)
        inputs = await self._state.review_inputs(run_id)
        if inputs is None or inputs.version != current_version:
            return _not_claimable(status, current_version)

        verdict = _decide(request, inputs)
        if isinstance(verdict, ReviewResult):
            return verdict

        decision_id = str(uuid.uuid4())
        body = {
            "run_id": run_id,
            "decision_id": decision_id,
            "submission_id": request.submission_id,
            "decision": request.decision,
            "advisory_override": request.advisory_override,
            "version": verdict.candidate_version or request.expected_version,
            "status": RunStatus.RESUMING.value,
        }
        try:
            await self._insert_and_claim(run_id, decision_id, request, digest, verdict, body)
        except psycopg.errors.UniqueViolation:
            replay = await self._replay(run_id, request.submission_id, digest)
            if replay is None:  # pragma: no cover - the conflicting row committed
                raise
            return replay
        except _NotClaimed:
            replay = await self._replay(run_id, request.submission_id, digest)
            if replay is not None:
                return replay
            current = await self._run(run_id)
            status, current_version = current if current is not None else ("missing", 0)
            return _not_claimable(status, current_version)

        await self._scheduler.resume(run_id, decision_id)
        return ReviewResult(200, body, decision_id)

    async def _replay(self, run_id: str, submission_id: str, digest: str) -> ReviewResult | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id::text, request_hash, response FROM review_decisions "
                "WHERE run_id = %s AND submission_id = %s",
                (run_id, submission_id),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        if row[1] != digest:
            return ReviewResult(409, {"error": ERROR_SUBMISSION_CONFLICT})
        return ReviewResult(200, dict(row[2]), decision_id=row[0], replayed=True)

    async def _run(self, run_id: str) -> tuple[str, int] | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT status, current_version FROM runs WHERE id = %s", (run_id,)
            )
            row = await cur.fetchone()
        return (str(row[0]), int(row[1])) if row is not None else None

    async def _insert_and_claim(
        self,
        run_id: str,
        decision_id: str,
        request: ReviewRequest,
        digest: str,
        claim: _Claim,
        body: Mapping[str, Any],
    ) -> None:
        edits = request.edits.model_dump(mode="json") if request.edits is not None else None
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO review_decisions (id, run_id, submission_id, decision, edits, "
                "advisory_override, request_hash, expected_version, candidate_version, "
                "candidate_payload_hash, response) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    decision_id,
                    run_id,
                    request.submission_id,
                    request.decision,
                    Jsonb(edits) if edits is not None else None,
                    request.advisory_override,
                    digest,
                    request.expected_version,
                    claim.candidate_version,
                    claim.candidate_payload_hash,
                    Jsonb(dict(body)),
                ),
            )
            if not await transitions.claim_for_resume(conn, run_id, request.expected_version):
                raise _NotClaimed


def _decide(request: ReviewRequest, inputs: ReviewInputs) -> ReviewResult | _Claim:
    """The CC2 decision table; a `ReviewResult` is a refusal, a `_Claim` lets it proceed."""
    if request.decision == DECISION_REJECT:
        return _Claim(None, None)
    if request.edits is None:
        refusal = _gate_refusal(inputs.gate_results, request.advisory_override)
        return refusal or _Claim(None, None)
    try:
        candidate = candidate_from_edit(request.edits)
    except ValidationError as exc:  # defensive: the edit model validates the same rules
        details = exc.errors(include_url=False, include_input=False, include_context=False)
        return ReviewResult(422, {"error": ERROR_INVALID_EDITS, "details": details})
    results = run_gates(
        candidate,
        GateContext(intake=inputs.intake, hours_ranges=inputs.hours_ranges, is_draft=False),
    )
    refusal = _gate_refusal(results, request.advisory_override)
    return refusal or _Claim(inputs.version + 1, candidate_payload_hash(candidate))


def _gate_refusal(results: Sequence[GateResult], override: bool) -> ReviewResult | None:
    if blocking_failures(results):
        return ReviewResult(
            409,
            {"error": ERROR_BLOCKING, "gate_results": [r.model_dump(mode="json") for r in results]},
        )
    flags = advisory_flags(results)
    if flags and not override:
        return ReviewResult(
            409,
            {
                "error": ERROR_ADVISORY,
                "advisory_results": [r.model_dump(mode="json") for r in flags],
            },
        )
    return None


def _not_claimable(status: str, current_version: int) -> ReviewResult:
    return ReviewResult(
        409, {"error": ERROR_NOT_CLAIMABLE, "status": status, "current_version": current_version}
    )


def _canonical_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None
