"""P4 graph runs on the mock provider against a real Postgres (checkpointer, ledger, projections).

Each test gets a fresh database, a fresh run and a stub delivery client; review decision rows
are inserted directly (the P5 review service does this in production), then the run is
claimed with `transitions.claim_for_resume` and resumed.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from support.data_files import SAMPLE_BRIEFS
from support.pg import ScratchDb

from proposal_agent.cli.pg_seed_backend import PostgresSeedBackend
from proposal_agent.cli.seed import seed
from proposal_agent.domain.candidate import candidate_from_edit, candidate_payload_hash
from proposal_agent.domain.catalog import CatalogBaselineEstimates
from proposal_agent.domain.schemas import GateName, Proposal, ProposalEdit
from proposal_agent.domain.totals import compute_totals
from proposal_agent.embeddings import StubEmbedder
from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.graph.build import (
    REASON_CANDIDATE_GATES,
    REASON_VALIDATION,
    GraphDeps,
    build_graph,
)
from proposal_agent.graph.checkpointer import open_checkpointer, open_db_pool
from proposal_agent.graph.drafters.native import NativeDrafter
from proposal_agent.integrations.delivery import (
    DeliveryCall,
    DeliveryError,
    DeliveryTarget,
    TaskRef,
)
from proposal_agent.llm.ledger import LedgeredProvider, PgLedgerStore, mark_unapplied
from proposal_agent.llm.mock_provider import MockProvider
from proposal_agent.llm.provider import (
    CallContext,
    LLMProvider,
    Message,
    StopReason,
    StructuredResult,
    TextResult,
    Usage,
)
from proposal_agent.retrieval import Retriever, RetrieverConfig
from proposal_agent.retrieval.pg_store import PooledChunkStore
from proposal_agent.runs import transitions
from proposal_agent.runs.driver import RunDriver, thread_config
from proposal_agent.runs.transitions import Outcome

DIM = 16
STUB_EMBEDDER = StubEmbedder(dimension=DIM)
IN_SCOPE_BRIEF = SAMPLE_BRIEFS[0].text
OUT_OF_SCOPE_BRIEF = (
    "We want you to manage our paid ads campaigns and build a native mobile app for iOS "
    "and Android."
)


@dataclass
class StubDelivery:
    calls: list[DeliveryCall] = field(default_factory=list)
    fail_on: DeliveryTarget | None = None

    async def create(self, call: DeliveryCall) -> TaskRef:
        if call.target is self.fail_on:
            raise DeliveryError("stub delivery failure")
        self.calls.append(call)
        return TaskRef(call.target, call.item_id, f"EXT-{len(self.calls)}")


class RefusingProvider:
    """A scripted model that refuses every drafting call."""

    provider_name = "scripted"
    requested_model = "scripted-model"
    simulated = True

    async def generate_structured(
        self, schema: Any, messages: Sequence[Message], max_tokens: int, ctx: CallContext
    ) -> StructuredResult:
        return StructuredResult(
            raw_text="",
            stop_reason=StopReason.REFUSAL,
            usage=Usage(response_model="scripted-model", input_tokens=1, output_tokens=0),
        )

    async def generate_text(
        self, messages: Sequence[Message], stop: Sequence[str], max_tokens: int, ctx: CallContext
    ) -> TextResult:
        raise NotImplementedError


class InventingProvider:
    """A scripted model that invents scope items for any brief (CC3 gate test)."""

    provider_name = "scripted"
    requested_model = "scripted-model"
    simulated = True

    async def generate_structured(
        self, schema: Any, messages: Sequence[Message], max_tokens: int, ctx: CallContext
    ) -> StructuredResult:
        draft = {
            "summary": "Invented work.",
            "scope_items": [{"id": "S1", "title": "Setup", "description": "Store setup."}],
            "line_items": [
                {
                    "id": "L1",
                    "scope_item_id": "S1",
                    "category": "setup",
                    "description": "Store setup",
                    "hours": 10,
                    "rate": 140,
                }
            ],
            "assumptions": [],
            "risks": [],
            "exclusions": [],
            "stated_totals": {"total_hours": 10, "total_usd": 1400},
        }
        return StructuredResult(
            raw_text=json.dumps(draft),
            stop_reason=StopReason.END_TURN,
            usage=Usage(response_model="scripted-model", input_tokens=1, output_tokens=1),
        )

    async def generate_text(
        self, messages: Sequence[Message], stop: Sequence[str], max_tokens: int, ctx: CallContext
    ) -> TextResult:
        raise NotImplementedError


@dataclass
class Harness:
    pool: Any
    checkpointer: Any
    delivery: StubDelivery

    def driver(
        self, provider: LLMProvider | None = None, barrier: NodeBarrier | None = None
    ) -> RunDriver:
        ledgered = LedgeredProvider(provider or MockProvider(), PgLedgerStore(self.pool))
        deps = GraphDeps(
            pool=self.pool,
            drafter=NativeDrafter(ledgered, max_tokens=4096),
            retriever=Retriever(
                embedder=STUB_EMBEDDER,
                chunk_store=PooledChunkStore(self.pool),
                config=RetrieverConfig(),
                catalog_baseline=CatalogBaselineEstimates(),
            ),
            delivery=self.delivery,
            barrier=barrier,
        )
        graph = build_graph(deps, checkpointer=self.checkpointer, testing_enabled=True)
        return RunDriver(graph, self.pool)

    async def new_run(self, brief: str = IN_SCOPE_BRIEF, fault: str | None = None) -> str:
        async with self.pool.connection() as conn:
            return await transitions.create_run(conn, brief=brief, fault=fault)

    async def rows(self, query: str, *params: object) -> list[tuple[Any, ...]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(query, params)
            return await cur.fetchall()

    async def status(self, run_id: str) -> tuple[str, str | None]:
        ((status, reason),) = await self.rows(
            "SELECT status, failure_reason FROM runs WHERE id = %s", run_id
        )
        return status, reason

    async def decide(
        self,
        run_id: str,
        decision: str,
        *,
        edits: dict[str, Any] | None = None,
        advisory_override: bool = False,
        candidate_hash: str | None = None,
    ) -> str:
        """Insert a decision row and claim the run (what the P5 service does, CC2)."""
        candidate_version = None
        if edits is not None:
            candidate_version = 2
            if candidate_hash is None:
                candidate = candidate_from_edit(ProposalEdit.model_validate(edits))
                candidate_hash = candidate_payload_hash(candidate)
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "INSERT INTO review_decisions (run_id, submission_id, decision, edits, "
                "advisory_override, request_hash, expected_version, candidate_version, "
                "candidate_payload_hash, response) "
                "VALUES (%s, %s, %s, %s, %s, 'hash', 1, %s, %s, '{}') RETURNING id",
                (
                    run_id,
                    uuid.uuid4().hex,
                    decision,
                    Jsonb(edits) if edits is not None else None,
                    advisory_override,
                    candidate_version,
                    candidate_hash,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            assert await transitions.claim_for_resume(conn, run_id, 1)
        return str(row[0])

    async def ledger(self, run_id: str) -> list[tuple[Any, ...]]:
        return await self.rows(
            "SELECT node, attempt, status, simulated, response_model, cost_usd, input_tokens "
            "FROM llm_calls WHERE run_id = %s ORDER BY attempt",
            run_id,
        )

    async def events(self, run_id: str) -> list[str]:
        rows = await self.rows("SELECT type FROM run_events WHERE run_id = %s ORDER BY seq", run_id)
        return [row[0] for row in rows]

    async def gate(self, run_id: str, version: int, gate: GateName) -> tuple[bool, list[str]]:
        ((passed, details),) = await self.rows(
            "SELECT g.passed, g.details FROM gate_results g JOIN proposals p "
            "ON p.id = g.proposal_id WHERE p.run_id = %s AND p.version = %s AND g.gate = %s",
            run_id,
            version,
            gate.value,
        )
        return passed, details


@pytest.fixture
async def harness(scratch_db: ScratchDb) -> AsyncIterator[Harness]:
    scratch_db.migrate(DIM)
    async with await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as conn:
        async with conn.transaction():
            await seed(backend=PostgresSeedBackend(conn), embedder=STUB_EMBEDDER)
    async with (
        open_checkpointer(scratch_db.url, max_size=8) as saver,
        open_db_pool(scratch_db.url, max_size=8) as pool,
    ):
        await saver.setup()
        yield Harness(pool=pool, checkpointer=saver, delivery=StubDelivery())


async def _current_proposal(h: Harness, run_id: str) -> dict[str, Any]:
    ((payload,),) = await h.rows(
        "SELECT payload FROM proposals WHERE run_id = %s ORDER BY version DESC LIMIT 1", run_id
    )
    return payload


async def test_happy_path_reaches_review_then_delivers_each_item_once(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()

    assert await driver.start(run_id) is Outcome.AWAITING_REVIEW
    assert await harness.status(run_id) == ("awaiting_review", None)
    ((version, mode),) = await harness.rows(
        "SELECT current_version, retrieval_mode FROM runs WHERE id = %s", run_id
    )
    assert version == 1 and mode is not None
    ledger = await harness.ledger(run_id)
    assert [(r[0], r[1], r[2], r[3], r[4]) for r in ledger] == [
        ("draft", 1, "ok", True, "mock-composer")
    ]
    assert ledger[0][5] == 0 and ledger[0][6] > 0  # simulated: known zero cost, real counts

    assert (
        await harness.rows("SELECT gate FROM gate_results WHERE run_id = %s AND NOT passed", run_id)
        == []
    )  # a clean draft: approved below without any override
    decision_id = await harness.decide(run_id, "approve")
    assert await driver.resume(run_id, decision_id) is Outcome.COMPLETED

    assert await harness.status(run_id) == ("completed", None)
    proposal = Proposal.model_validate(await _current_proposal(harness, run_id))
    targets = [call.target for call in harness.delivery.calls]
    assert targets == [
        DeliveryTarget.EPIC,
        *[DeliveryTarget.ISSUE] * len(proposal.scope_items),
        DeliveryTarget.DEAL,
    ]
    keys = [call.idempotency_key for call in harness.delivery.calls]
    assert len(set(keys)) == len(keys)
    ((proposal_id,),) = await harness.rows(
        "SELECT id::text FROM proposals WHERE run_id = %s AND version = 1", run_id
    )
    assert keys[0] == f"{proposal_id}:1:epic:epic"
    assert keys[1] == f"{proposal_id}:1:issue:{proposal.scope_items[0].id}"
    lifecycle = [e for e in await harness.events(run_id) if not e.startswith("node_")]
    assert lifecycle == ["awaiting_review", "delivering", "tasks_created", "completed"]
    snapshot = await driver._graph.aget_state(thread_config(run_id))
    assert snapshot.next == () and snapshot.values["outcome"] == "completed"


async def test_invalid_json_first_retries_once_and_reaches_review(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run(fault="invalid_json_first")

    assert await driver.start(run_id) is Outcome.AWAITING_REVIEW

    ledger = await harness.ledger(run_id)
    assert [(r[0], r[1], r[2]) for r in ledger] == [("draft", 1, "ok"), ("draft", 2, "ok")]
    snapshot = await driver._graph.aget_state(thread_config(run_id))
    assert [r["valid"] for r in snapshot.values["attempt_results"]] == [False, True]
    assert snapshot.values["applied_llm_calls"] and len(snapshot.values["applied_llm_calls"]) == 2
    assert (await harness.events(run_id)).count("attempt_failed") == 1


async def test_invalid_json_always_fails_after_three_attempts(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run(fault="invalid_json_always")

    assert await driver.start(run_id) is Outcome.FAILED

    assert await harness.status(run_id) == ("failed", REASON_VALIDATION)
    assert [r[1] for r in await harness.ledger(run_id)] == [1, 2, 3]
    assert (await harness.events(run_id))[-1] == "failed"
    snapshot = await driver._graph.aget_state(thread_config(run_id))
    assert snapshot.next == () and snapshot.values["outcome"] == "failed"  # terminal checkpoint


@pytest.mark.parametrize("provider", [None, InventingProvider()], ids=["mock", "invented-scope"])
async def test_out_of_scope_only_brief_blocks_at_review(
    harness: Harness, provider: LLMProvider | None
) -> None:
    driver = harness.driver(provider)
    run_id = await harness.new_run(brief=OUT_OF_SCOPE_BRIEF)

    assert await driver.start(run_id) is Outcome.AWAITING_REVIEW

    passed, details = await harness.gate(run_id, 1, GateName.HAS_SCOPE_ITEMS)
    assert not passed
    assert details[-1] == (
        "The brief asks only for services the agency does not offer: "
        "paid ads management, native mobile apps."
    )
    assert len(await harness.ledger(run_id)) == 1


async def test_edited_hours_produce_recomputed_totals_in_a_new_version(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)
    draft = await _current_proposal(harness, run_id)
    edits = {k: v for k, v in draft.items() if k != "stated_totals"}
    edits["line_items"] = [dict(line) for line in draft["line_items"]]
    edits["line_items"][0]["hours"] = str(Proposal.model_validate(draft).line_items[0].hours + 3)

    decision_id = await harness.decide(run_id, "approve", edits=edits, advisory_override=True)
    assert await driver.resume(run_id, decision_id) is Outcome.COMPLETED

    ((version, hours, usd, payload),) = await harness.rows(
        "SELECT version, total_hours, total_usd, payload FROM proposals "
        "WHERE run_id = %s ORDER BY version DESC LIMIT 1",
        run_id,
    )
    expected = compute_totals(ProposalEdit.model_validate(edits).line_items)
    assert version == 2
    assert (hours, usd) == (expected.total_hours, expected.total_usd)
    assert payload["stated_totals"] is None
    assert harness.delivery.calls[0].idempotency_key.split(":")[1] == "2"
    ((current,),) = await harness.rows("SELECT current_version FROM runs WHERE id = %s", run_id)
    assert current == 2


async def test_candidate_hash_mismatch_fails_the_run_loudly(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)
    draft = await _current_proposal(harness, run_id)
    edits = {k: v for k, v in draft.items() if k != "stated_totals"}

    decision_id = await harness.decide(run_id, "approve", edits=edits, candidate_hash="0" * 64)
    assert await driver.resume(run_id, decision_id) is Outcome.FAILED

    assert await harness.status(run_id) == ("failed", "candidate_mismatch")
    assert harness.delivery.calls == []


async def test_reject_ends_the_run_rejected_without_delivery(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run(brief=OUT_OF_SCOPE_BRIEF)
    await driver.start(run_id)

    decision_id = await harness.decide(run_id, "reject")
    assert await driver.resume(run_id, decision_id) is Outcome.REJECTED

    assert await harness.status(run_id) == ("rejected", None)
    assert harness.delivery.calls == []


async def test_delivery_error_maps_to_delivery_failed(harness: Harness) -> None:
    harness.delivery.fail_on = DeliveryTarget.DEAL
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)

    decision_id = await harness.decide(run_id, "approve", advisory_override=True)
    assert await driver.resume(run_id, decision_id) is Outcome.DELIVERY_FAILED

    assert await harness.status(run_id) == ("delivery_failed", "delivery_error")
    snapshot = await driver._graph.aget_state(thread_config(run_id))
    assert snapshot.next == ("create_tasks",)  # retry re-runs create_tasks from here


async def test_hours_fault_without_bands_surfaces_the_composer_error(harness: Harness) -> None:
    await harness.rows("DELETE FROM hours_ranges RETURNING category")
    driver = harness.driver()
    run_id = await harness.new_run(fault="hours_out_of_range")

    assert await driver.start(run_id) is Outcome.FAILED

    assert await harness.status(run_id) == ("failed", "internal_error (ValueError)")
    assert [r[2] for r in await harness.ledger(run_id)] == ["error"]


async def test_barrier_pauses_before_a_node_on_a_durable_checkpoint(harness: Harness) -> None:
    barrier = NodeBarrier("draft")
    driver = harness.driver(barrier=barrier)
    run_id = await harness.new_run()

    task = asyncio.create_task(driver.start(run_id))
    await asyncio.wait_for(barrier.reached.wait(), timeout=30)
    snapshot = await driver._graph.aget_state(thread_config(run_id))
    assert snapshot.next == ("draft",)
    assert await harness.status(run_id) == ("running", None)
    assert await harness.ledger(run_id) == []

    barrier.release()
    assert await asyncio.wait_for(task, timeout=30) is Outcome.AWAITING_REVIEW


async def test_unapplied_ok_rows_are_reclassified_on_recovery(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)
    # A call that succeeded but whose result never reached the checkpoint.
    await harness.rows(
        "INSERT INTO llm_calls (run_id, node, kind, provider, requested_model, attempt, "
        "status, cost_usd) VALUES (%s, 'draft', 'structured', 'mock', 'mock-composer', 2, "
        "'ok', 0) RETURNING id",
        run_id,
    )
    snapshot = await driver._graph.aget_state(thread_config(run_id))

    async with harness.pool.connection() as conn:
        changed = await mark_unapplied(conn, run_id, "draft", snapshot.values["applied_llm_calls"])

    assert changed == 1
    assert [r[2] for r in await harness.ledger(run_id)] == ["ok", "unapplied"]


async def test_a_wrong_transition_is_refused(harness: Harness) -> None:
    run_id = await harness.new_run()
    async with harness.pool.connection() as conn:
        with pytest.raises(transitions.IllegalTransition):
            await transitions.finish(conn, run_id, Outcome.COMPLETED)
        assert not await transitions.claim_for_resume(conn, run_id, 1)
    assert await harness.status(run_id) == ("queued", None)


async def test_approving_a_blocked_draft_as_is_fails_instead_of_delivering(
    harness: Harness,
) -> None:
    driver = harness.driver()
    run_id = await harness.new_run(brief=OUT_OF_SCOPE_BRIEF)
    await driver.start(run_id)

    decision_id = await harness.decide(run_id, "approve", advisory_override=True)
    assert await driver.resume(run_id, decision_id) is Outcome.FAILED

    assert await harness.status(run_id) == ("failed", REASON_CANDIDATE_GATES)
    assert harness.delivery.calls == []


async def test_an_edit_that_breaks_a_blocking_gate_fails_instead_of_delivering(
    harness: Harness,
) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)
    draft = await _current_proposal(harness, run_id)
    edits = {k: v for k, v in draft.items() if k != "stated_totals"}
    edits["line_items"] = [dict(line) for line in draft["line_items"]]
    edits["line_items"][0]["scope_item_id"] = "S99"  # dangling reference: blocking gate

    decision_id = await harness.decide(run_id, "approve", edits=edits, advisory_override=True)
    assert await driver.resume(run_id, decision_id) is Outcome.FAILED

    assert await harness.status(run_id) == ("failed", REASON_CANDIDATE_GATES)
    assert harness.delivery.calls == []


async def test_a_refusal_counts_as_an_invalid_attempt(harness: Harness) -> None:
    driver = harness.driver(RefusingProvider())
    run_id = await harness.new_run()

    assert await driver.start(run_id) is Outcome.FAILED

    assert await harness.status(run_id) == ("failed", REASON_VALIDATION)
    snapshot = await driver._graph.aget_state(thread_config(run_id))
    assert all("refusal" in r["errors"][0] for r in snapshot.values["attempt_results"])
    assert len(await harness.ledger(run_id)) == 3


async def test_empty_draft_fault_reaches_review_blocked(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run(fault="empty_draft")

    assert await driver.start(run_id) is Outcome.AWAITING_REVIEW

    passed, details = await harness.gate(run_id, 1, GateName.HAS_SCOPE_ITEMS)
    assert not passed and details[0] == "The draft has no scope items."


async def test_delivery_retry_reruns_create_tasks_with_the_same_keys(harness: Harness) -> None:
    harness.delivery.fail_on = DeliveryTarget.DEAL
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)
    decision_id = await harness.decide(run_id, "approve")
    assert await driver.resume(run_id, decision_id) is Outcome.DELIVERY_FAILED
    first_keys = [call.idempotency_key for call in harness.delivery.calls]

    # What P6's retry-delivery claim will do through transitions (not built in P4).
    await harness.rows("UPDATE runs SET status = 'delivering' WHERE id = %s RETURNING id", run_id)
    harness.delivery.fail_on = None
    harness.delivery.calls.clear()
    assert await driver.continue_from_checkpoint(run_id) is Outcome.COMPLETED

    retry_keys = [call.idempotency_key for call in harness.delivery.calls]
    assert retry_keys[: len(first_keys)] == first_keys
    assert retry_keys[-1].endswith(":deal:deal")
    assert len(await harness.rows("SELECT id FROM proposals WHERE run_id = %s", run_id)) == 1
    lifecycle = [e for e in await harness.events(run_id) if not e.startswith("node_")]
    assert lifecycle.count("delivering") == 1  # begin_delivery re-ran without a new event


async def test_begin_delivery_refuses_a_different_payload_for_a_version(
    harness: Harness,
) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)
    await harness.decide(run_id, "approve")
    draft = await _current_proposal(harness, run_id)
    totals = compute_totals(Proposal.model_validate(draft).line_items)

    async with harness.pool.connection() as conn:
        first = await transitions.begin_delivery(
            conn,
            run_id,
            version=1,
            proposal=draft,
            totals=totals,
            gate_results=None,
            advisory_override=False,
        )
        again = await transitions.begin_delivery(
            conn,
            run_id,
            version=1,
            proposal=draft,
            totals=totals,
            gate_results=None,
            advisory_override=False,
        )
        with pytest.raises(transitions.ProjectionConflict):
            await transitions.begin_delivery(
                conn,
                run_id,
                version=1,
                proposal=draft | {"summary": "Changed."},
                totals=totals,
                gate_results=None,
                advisory_override=False,
            )

    assert first == again
    assert await harness.status(run_id) == ("delivering", None)


async def test_start_refuses_a_run_that_already_has_a_checkpoint(harness: Harness) -> None:
    driver = harness.driver()
    run_id = await harness.new_run()
    await driver.start(run_id)

    with pytest.raises(RuntimeError, match="already has a checkpoint"):
        await driver.start(run_id)


async def test_ledger_attempts_continue_after_a_lost_call(harness: Harness) -> None:
    """A call interrupted by a crash keeps its row; the retried call gets the next attempt."""
    run_id = await harness.new_run()
    store = PgLedgerStore(harness.pool)
    ledgered = LedgeredProvider(MockProvider(), store)
    # Simulate the crash: the row was committed as interrupted and never finished.
    await harness.rows(
        "INSERT INTO llm_calls (run_id, node, kind, provider, requested_model, attempt, "
        "status, simulated) VALUES (%s, 'draft', 'structured', 'mock', 'mock-composer', 1, "
        "'interrupted', true) RETURNING id",
        run_id,
    )
    with pytest.raises(ValueError, match="draft_inputs"):
        await ledgered.generate_structured(dict, [], 1, CallContext(node="draft", run_id=run_id))

    assert [(r[1], r[2]) for r in await harness.ledger(run_id)] == [
        (1, "interrupted"),
        (2, "error"),
    ]
