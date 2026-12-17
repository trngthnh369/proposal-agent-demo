"""CC1 recovery table: drive a real run to each state, restart the app in-process, check.

Each test runs the app (full lifespan) on a scratch database, brings a run to one row's
state with the graph barrier, a held delivery request, or a raw graph segment that skips the
driver's projection (the exact state a crash between checkpoint and status write leaves),
then leaves the app context (a process stop: tasks cancelled, nothing written) and starts a
new app on the same database, whose reconciler must take the documented action. Only
`runs.status` (or a missing event) is ever adjusted by hand, and only where a row needs a
mismatch the graph cannot produce on its own.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from langgraph.types import Command
from support.data_files import SAMPLE_BRIEFS
from support.pg import ScratchDb
from support.runtime_app import AppEnv, Client, app_env, wait_until

from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.graph.checkpointer import GRAPH_DURABILITY
from proposal_agent.graph.state import RunState
from proposal_agent.runs import reconciler as reconciler_module
from proposal_agent.runs import transitions
from proposal_agent.runs.driver import thread_config
from proposal_agent.runs.review import CheckpointReviewSource, ReviewRequest, ReviewService

IN_SCOPE_BRIEF = SAMPLE_BRIEFS[0].text


class NoScheduler:
    """Claims without resuming: the state a crash right after the review commit leaves."""

    async def resume(self, run_id: str, decision_id: str) -> None:
        return None


@pytest.fixture
async def env(scratch_db: ScratchDb) -> AsyncIterator[AppEnv]:
    async with app_env(scratch_db) as environment:
        yield environment


async def _insert_run(client: Client, *, running: bool = False, fault: str | None = None) -> str:
    async with client.pool.connection() as conn:
        run_id = await transitions.create_run(conn, brief=IN_SCOPE_BRIEF, fault=fault)
        if running:
            await transitions.mark_running(conn, run_id)
    return run_id


async def _raw_segment(client: Client, run_id: str, graph_input: Any) -> None:
    """Run a graph segment WITHOUT the driver: checkpoints are durable, no status is written."""
    graph = client.runtime.driver.graph
    await graph.ainvoke(graph_input, thread_config(run_id), durability=GRAPH_DURABILITY)


def _initial(run_id: str, fault: str | None = None) -> RunState:
    return {"run_id": run_id, "brief": IN_SCOPE_BRIEF, "fault": fault, "attempts": 0}


async def _claim_without_resume(client: Client, run_id: str, **fields: Any) -> str:
    runtime = client.runtime
    service = ReviewService(
        runtime.pool, CheckpointReviewSource(runtime.driver.graph), NoScheduler()
    )
    values = {"expected_version": 1, "submission_id": uuid.uuid4().hex, "decision": "approve"}
    result = await service.submit(run_id, ReviewRequest.model_validate(values | fields))
    assert result.status_code == 200, result.body
    assert result.decision_id is not None
    return result.decision_id


def _assert_unique_delivery(records: list[tuple[str, str]]) -> None:
    targets = [r[0] for r in records]
    assert targets[0] == "epic" and targets[-1] == "deal" and targets.count("epic") == 1
    assert len({r[1] for r in records}) == len(records)


async def test_queued_and_running_runs_without_a_checkpoint_are_started_again(
    env: AppEnv,
) -> None:
    async with env.running() as client:
        queued = await _insert_run(client)
        running = await _insert_run(client, running=True)
    assert await env.status(running) == "running"

    async with env.running() as client:
        assert {r.run_id for r in client.runtime.recovery.recoveries} == {queued, running}
        for run_id in (queued, running):
            view = await client.wait_for(run_id, {"awaiting_review"})
            assert view["attempts"] == [{"attempt": 1, "valid": True, "errors": []}]


async def test_running_run_mid_graph_resumes_from_its_checkpoint(env: AppEnv) -> None:
    barrier = NodeBarrier("draft")
    async with env.running(barrier=barrier) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await wait_until(lambda: _is_set(barrier))
    assert await env.status(run_id) == "running"

    async with env.running() as client:
        await client.wait_for(run_id, {"awaiting_review"})
    events = await env.events(run_id)
    started = [e for e in events if e == "node_started"]
    assert started, events
    nodes = await env.rows(
        "SELECT payload->>'node' FROM run_events WHERE run_id = %s AND type = 'node_started'",
        run_id,
    )
    # intake and retrieve ran once before the stop; only the barrier node onward ran again.
    names = [n[0] for n in nodes]
    assert names.count("intake") == 1 and names.count("retrieve") == 1
    assert names.count("draft") == 1
    assert events.count("awaiting_review") == 1


async def test_running_run_at_a_pending_review_is_published_without_rerunning(
    env: AppEnv,
) -> None:
    async with env.running() as client:
        run_id = await _insert_run(client, running=True)
        await _raw_segment(client, run_id, _initial(run_id))
    assert await env.status(run_id) == "running"
    assert await env.rows("SELECT id FROM proposals WHERE run_id = %s", run_id) == []

    async with env.running() as client:
        assert client.runtime.recovery.published == [run_id]
        view = await client.run(run_id)
        assert view["status"] == "awaiting_review" and view["proposal"]["version"] == 1
        ((llm_calls,),) = await env.rows(
            "SELECT count(*) FROM llm_calls WHERE run_id = %s AND kind <> 'embedding'", run_id
        )
        assert llm_calls == 1  # not drafted again
        response = await client.review(run_id)
        assert response.status_code == 200
        await client.wait_for(run_id, {"completed"})
    assert (await env.events(run_id)).count("awaiting_review") == 1


async def test_awaiting_review_is_left_as_is_and_can_be_approved_after_restart(
    env: AppEnv,
) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})

    async with env.running() as client:
        assert client.runtime.recovery.left == [run_id]
        assert client.runtime.recovery.recoveries == []
        assert (await client.review(run_id)).status_code == 200
        await client.wait_for(run_id, {"completed"})
    _assert_unique_delivery(await env.mock_records(run_id))


async def test_resuming_at_review_resumes_with_the_stored_decision(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        decision_id = await _claim_without_resume(client, run_id)
    assert await env.status(run_id) == "resuming"
    # The claim statement itself reset the segment clock (no ticker runs for this run here).
    assert await env.rows("SELECT active_elapsed_s FROM runs WHERE id = %s", run_id) == [(0.0,)]

    async with env.running() as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.decision_id == decision_id and recovery.wait_for_delivery
        await client.wait_for(run_id, {"completed"})
    ((decisions,),) = await env.rows(
        "SELECT count(*) FROM review_decisions WHERE run_id = %s", run_id
    )
    assert decisions == 1
    _assert_unique_delivery(await env.mock_records(run_id))


async def test_resuming_past_review_continues_without_reapplying_the_decision(
    env: AppEnv,
) -> None:
    barrier = NodeBarrier("apply_edits")
    async with env.running(barrier=barrier) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        draft = (await client.run(run_id))["proposal"]["proposal"]
        edits = {k: v for k, v in draft.items() if k != "stated_totals"}
        edits["summary"] = "Edited by the reviewer before a crash."
        assert (await client.review(run_id, edits=edits)).status_code == 200
        await wait_until(lambda: _is_set(barrier))
    assert await env.status(run_id) == "resuming"

    async with env.running() as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.kind == "continue"
        view = await client.wait_for(run_id, {"completed"})
    assert view["current_version"] == 2
    assert view["proposal"]["proposal"]["summary"] == "Edited by the reviewer before a crash."
    versions = await env.rows("SELECT version FROM proposals WHERE run_id = %s", run_id)
    assert sorted(v[0] for v in versions) == [1, 2]
    _assert_unique_delivery(await env.mock_records(run_id))


async def test_delivering_run_redelivers_with_the_same_keys_after_the_target_is_ready(
    env: AppEnv,
) -> None:
    env.gate.hold_path = "/rest/api/3/issue"
    env.gate.hold_after = 1  # the epic goes through, the first issue is held
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        assert (await client.review(run_id)).status_code == 200
        await wait_until(lambda: _is_set_event(env.gate.held))
    assert await env.status(run_id) == "delivering"
    (epic_before,) = await env.mock_records(run_id)

    env.gate.hold_path = None
    env.gate.healthz_failures = 3  # compose starts the mock after the api
    env.gate.healthz_calls = 0
    async with env.running() as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.wait_for_delivery and recovery.delivery_attempt == 0
        await client.wait_for(run_id, {"completed"})
    assert env.gate.healthz_calls >= 4
    records = await env.mock_records(run_id)
    _assert_unique_delivery(records)
    assert records[0] == epic_before


async def test_terminal_checkpoints_are_copied_to_a_nonterminal_status(env: AppEnv) -> None:
    async with env.running() as client:
        # Completed in the checkpoint, the status still `delivering`.
        done = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(done, {"awaiting_review"})
        decision_id = await _claim_without_resume(client, done)
        await _raw_segment(client, done, Command(resume={"decision_id": decision_id}))
        # Failed in the checkpoint (validation exhausted), the status still `running`.
        failed = await _insert_run(client, running=True, fault="invalid_json_always")
        await _raw_segment(client, failed, _initial(failed, "invalid_json_always"))
    assert await env.status(done) == "delivering"
    assert await env.status(failed) == "running"

    async with env.running() as client:
        assert sorted(client.runtime.recovery.copied) == sorted([done, failed])
        assert client.runtime.recovery.recoveries == []
        done_view = await client.run(done)
        failed_view = await client.run(failed)
    assert done_view["status"] == "completed" and done_view["task_refs"]
    assert failed_view["status"] == "failed"
    assert failed_view["failure_reason"].startswith("validation_failed")
    done_events = await env.events(done)
    assert done_events[-2:] == ["tasks_created", "completed"]
    assert (await env.events(failed))[-1] == "failed"
    _assert_unique_delivery(await env.mock_records(done))


async def test_terminal_run_missing_its_terminal_event_gets_it_on_startup(env: AppEnv) -> None:
    async with env.running() as client:
        done = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(done, {"awaiting_review"})
        assert (await client.review(done)).status_code == 200
        await client.wait_for(done, {"completed"})
        failed = await client.create(IN_SCOPE_BRIEF, fault="invalid_json_always")
        await client.wait_for(failed, {"failed"})
    await env.rows(
        "DELETE FROM run_events WHERE (run_id = %s AND type IN ('completed', 'tasks_created')) "
        "OR (run_id = %s AND type = 'failed')",
        done,
        failed,
    )

    async with env.running() as client:
        assert sorted(client.runtime.recovery.repaired_events) == sorted([done, failed])
    assert (await env.events(done))[-2:] == ["tasks_created", "completed"]
    ((payload,),) = await env.rows(
        "SELECT payload FROM run_events WHERE run_id = %s AND type = 'failed'", failed
    )
    assert payload["repaired"] is True and payload["reason"].startswith("validation_failed")
    ((tasks,),) = await env.rows(
        "SELECT payload FROM run_events WHERE run_id = %s AND type = 'tasks_created'", done
    )
    assert len(tasks["tasks"]) == len(await env.mock_records(done))


async def test_queued_run_with_a_checkpoint_is_marked_running_and_continued(
    env: AppEnv,
) -> None:
    barrier = NodeBarrier("draft")
    async with env.running(barrier=barrier) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await wait_until(lambda: _is_set(barrier))
    # Mismatch the graph cannot produce on its own: a checkpoint under a `queued` row.
    await env.rows("UPDATE runs SET status = 'queued' WHERE id = %s", run_id)

    async with env.running() as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.kind == "continue"
        await client.wait_for(run_id, {"awaiting_review"})
    nodes = await env.rows(
        "SELECT payload->>'node' FROM run_events WHERE run_id = %s AND type = 'node_started'",
        run_id,
    )
    assert [n[0] for n in nodes].count("intake") == 1


async def test_delivery_failed_is_left_and_a_crashed_retry_recovers_at_its_attempt(
    env: AppEnv,
) -> None:
    env.gate.hold_path = "/rest/api/3/issue"
    env.gate.hold_after = 1  # the epic goes through, then the first issue stalls
    async with env.running(run_deadline_mock_s=8.0) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        assert (await client.review(run_id)).status_code == 200
        await client.wait_for(run_id, {"delivery_failed"}, timeout_s=40)

    env.gate.held = asyncio.Event()
    env.gate.hold_after = 0  # the retry replays the epic, then the first issue stalls
    async with env.running() as client:
        assert client.runtime.recovery.left == [run_id]
        assert client.runtime.recovery.recoveries == []
        response = await client.http.post(f"/api/runs/{run_id}/retry-delivery", json={})
        assert response.status_code == 202 and response.json()["delivery_attempt"] == 1
        await wait_until(lambda: _is_set_event(env.gate.held))
    assert await env.status(run_id) == "delivering"

    env.gate.hold_path = None
    async with env.running() as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.delivery_attempt == 1 and recovery.wait_for_delivery
        view = await client.wait_for(run_id, {"completed"})
    assert view["delivery_attempt"] == 1
    _assert_unique_delivery(await env.mock_records(run_id))


async def test_resuming_reject_recovers_without_waiting_for_the_delivery_target(
    env: AppEnv,
) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        await _claim_without_resume(client, run_id, decision="reject")

    env.gate.healthz_failures = 10_000  # the mock service never becomes ready
    env.gate.healthz_calls = 0
    async with env.running(delivery_ready_timeout_s=120.0) as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.kind == "resume" and not recovery.wait_for_delivery
        await client.wait_for(run_id, {"rejected"}, timeout_s=30)
    assert env.gate.healthz_calls == 0
    assert await env.mock_records(run_id) == []


async def test_unknown_combination_is_ended_and_others_still_recover(env: AppEnv) -> None:
    async with env.running() as client:
        odd = await _insert_run(client)
        odd_delivering = await _insert_run(client)
        fine = await _insert_run(client)
    # `awaiting_review` and `delivering` with no checkpoint are not in the recovery table: no
    # executor would ever pick them up, so they end instead of staying active forever.
    await env.rows("UPDATE runs SET status = 'awaiting_review' WHERE id = %s", odd)
    await env.rows("UPDATE runs SET status = 'delivering' WHERE id = %s", odd_delivering)

    async with env.running() as client:
        assert client.runtime.recovery.unknown == [odd, odd_delivering]
        assert [r.run_id for r in client.runtime.recovery.recoveries] == [fine]
        await client.wait_for(fine, {"awaiting_review"})
        view = (await client.http.get(f"/api/runs/{odd}")).json()
        delivering_view = (await client.http.get(f"/api/runs/{odd_delivering}")).json()
    assert (view["status"], view["failure_reason"]) == ("failed", "recovery_unknown")
    assert await env.events(odd) == ["failed"]
    # CC1: delivery trouble is never `failed`; the user keeps retry-delivery.
    assert (delivering_view["status"], delivering_view["failure_reason"]) == (
        "delivery_failed",
        "recovery_unknown",
    )
    assert await env.events(odd_delivering) == ["delivery_failed"]

    async with env.running() as client:  # ended once: the next start finds nothing to do
        assert client.runtime.recovery.unknown == [odd_delivering]  # resting, left as is
    assert await env.status(odd_delivering) == "delivery_failed"
    assert await env.events(odd_delivering) == ["delivery_failed"]


async def test_an_unexpected_error_leaves_the_run_untouched_for_a_later_start(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with env.running() as client:
        broken = await _insert_run(client)

    async def unreadable(*args: Any, **kwargs: Any) -> int:
        raise ValueError("checkpoint written by another version")

    monkeypatch.setattr(reconciler_module, "mark_unapplied", unreadable)
    async with env.running() as client:
        assert client.runtime.recovery.errored == [broken]
        assert client.runtime.recovery.unknown == []
        assert client.runtime.recovery.recoveries == []
    assert await env.status(broken) == "queued"  # never ended on an error it cannot judge
    monkeypatch.undo()

    async with env.running() as client:  # a later start (or a rollback) still recovers it
        await client.wait_for(broken, {"awaiting_review"})


async def _is_set(barrier: NodeBarrier) -> bool:
    return barrier.reached.is_set()


async def _is_set_event(event: Any) -> bool:
    return bool(event.is_set())
