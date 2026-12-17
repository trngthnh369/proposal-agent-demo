"""P6 executor behaviour: execution budgets, admission, SSE replay, delivery attempts.

Budgets are tens of seconds: a warm mock-mode segment takes under one second, but the first
segment of a freshly started app on a loaded machine has taken over 8 s, and a budget test
must not fail on drafting speed. The SSE test serves the app with a real uvicorn server on a
loopback port in the test's own event loop, so the stream is read incrementally over TCP and
the client really disconnects mid-run.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import psycopg
import pytest
import uvicorn
from pydantic import BaseModel
from support.data_files import SAMPLE_BRIEFS
from support.pg import ScratchDb
from support.runtime_app import STUB_EMBEDDER, AppEnv, app_env, wait_until

from proposal_agent.api.app import create_app
from proposal_agent.api.runtime import RuntimeOverrides
from proposal_agent.graph.barrier import NodeBarrier
from proposal_agent.llm.mock_provider import MockProvider
from proposal_agent.llm.provider import CallContext, Message, StructuredResult, TextResult
from proposal_agent.runs import transitions
from proposal_agent.runs.service import RunService
from proposal_agent.runs.transitions import IllegalTransition, Outcome, StaleDeliveryAttempt

IN_SCOPE_BRIEF = SAMPLE_BRIEFS[0].text
HOLD_MARKER = "Hold this run in drafting."


class GatedProvider:
    """The mock provider, except drafting waits on `release` for briefs carrying the marker,
    or sleeps `delay_s` before every call."""

    provider_name = "scripted"
    requested_model = "mock-composer"
    simulated = True

    def __init__(self, delay_s: float = 0.0) -> None:
        self._inner = MockProvider()
        self.release = asyncio.Event()
        self.holding = 0
        self.delay_s = delay_s

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult:
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if any(HOLD_MARKER in m.content for m in messages):
            self.holding += 1
            await self.release.wait()
        return await self._inner.generate_structured(schema, messages, max_tokens, ctx)

    async def generate_text(
        self, messages: Sequence[Message], stop: Sequence[str], max_tokens: int, ctx: CallContext
    ) -> TextResult:
        raise NotImplementedError


@pytest.fixture
async def env(scratch_db: ScratchDb) -> AsyncIterator[AppEnv]:
    async with app_env(scratch_db) as environment:
        yield environment


async def _accrued(env: AppEnv, run_id: str) -> float:
    ((value,),) = await env.rows("SELECT active_elapsed_s FROM runs WHERE id = %s", run_id)
    return float(value)


async def test_run_left_in_review_longer_than_the_budget_is_approved(env: AppEnv) -> None:
    budget = 20.0
    async with env.running(run_deadline_mock_s=budget) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        await asyncio.sleep(budget + 1.0)

        response = await client.review(run_id)
        assert response.status_code == 200
        assert await _accrued(env, run_id) < budget  # the claim reset the segment clock
        view = await client.wait_for(run_id, {"completed"})
    assert view["failure_reason"] is None


async def test_recovered_run_is_not_failed_for_time_spent_down(env: AppEnv) -> None:
    budget = 30.0
    barrier = NodeBarrier("draft")
    async with env.running(run_deadline_mock_s=budget, barrier=barrier) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await wait_until(lambda: _reached(barrier))
        await asyncio.sleep(0.6)  # at least one persisted tick
    accrued = await _accrued(env, run_id)
    assert 0 < accrued < budget
    # Wall-clock columns must not matter: only the persisted active time does.
    await env.rows(
        "UPDATE runs SET segment_started_at = now() - interval '1 day' WHERE id = %s", run_id
    )
    await asyncio.sleep(budget + 0.5)  # "down" for longer than the whole budget

    async with env.running(run_deadline_mock_s=budget) as client:
        (recovery,) = client.runtime.recovery.recoveries
        assert recovery.accrued_s == pytest.approx(accrued)
        view = await client.wait_for(run_id, {"awaiting_review"})
    assert view["failure_reason"] is None


async def test_drafting_over_the_budget_fails_with_deadline(env: AppEnv) -> None:
    provider = GatedProvider()  # never released: drafting blocks until the deadline
    async with env.running(run_deadline_mock_s=20.0, provider=provider) as client:
        run_id = await client.create(f"{IN_SCOPE_BRIEF} {HOLD_MARKER}")
        view = await client.wait_for(run_id, {"failed"}, timeout_s=90)
    assert provider.holding == 1  # the deadline hit during the model call
    assert view["failure_reason"] == "deadline"
    statuses = await env.rows(
        "SELECT status FROM llm_calls WHERE run_id = %s AND kind = 'structured'", run_id
    )
    assert statuses == [("cancelled",)]
    assert (await env.events(run_id))[-1] == "failed"


class ExplodingProvider(GatedProvider):
    """A provider whose SDK error message carries header and key-like text (CC5)."""

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult:
        raise RuntimeError(f"upstream 529; Authorization: Bearer {LEAK_MARKER}")


# Built from parts so no literal in the repo looks like a scoped key to secret scanners.
LEAK_MARKER = "sk-" + "test-not-a-real-key-0000"


async def test_provider_error_fails_the_run_without_leaking_its_message(env: AppEnv) -> None:
    async with env.running(provider=ExplodingProvider()) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        view = await client.wait_for(run_id, {"failed"})
        run_text = (await client.http.get(f"/api/runs/{run_id}")).text
        events_text = (await client.http.get(f"/api/runs/{run_id}/events")).text
        ledger_text = (await client.http.get(f"/api/runs/{run_id}/ledger")).text
    assert view["failure_reason"] == "internal_error (RuntimeError)"
    for text in (run_text, events_text, ledger_text):
        assert LEAK_MARKER not in text and "Authorization" not in text
    stored = await env.rows(
        "SELECT failure_reason FROM runs WHERE id = %s "
        "UNION ALL SELECT payload::text FROM run_events WHERE run_id = %s",
        run_id,
        run_id,
    )
    assert all(LEAK_MARKER not in str(row[0]) for row in stored)


async def test_delivery_over_the_budget_is_delivery_failed_then_retry_completes(
    env: AppEnv,
) -> None:
    env.gate.hold_path = "/rest/api/3/issue"
    env.gate.hold_after = 1  # the epic is created, then delivery stalls past the budget
    async with env.running(run_deadline_mock_s=20.0) as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        assert (await client.review(run_id)).status_code == 200
        failed = await client.wait_for(run_id, {"delivery_failed"}, timeout_s=90)
        assert failed["failure_reason"] == "deadline"
        assert [r[0] for r in await env.mock_records(run_id)] == ["epic"]

        env.gate.hold_path = None
        env.gate.released.set()
        response = await client.http.post(f"/api/runs/{run_id}/retry-delivery", json={})
        assert response.status_code == 202
        assert response.json() == {
            "run_id": run_id,
            "status": "delivering",
            "delivery_attempt": 1,
        }
        again = await client.http.post(f"/api/runs/{run_id}/retry-delivery", json={})
        assert again.status_code == 409  # one atomic claim
        done = await client.wait_for(run_id, {"completed"})
    records = await env.mock_records(run_id)
    assert [r[0] for r in records].count("epic") == 1
    assert len({r[1] for r in records}) == len(records)
    assert [t["external_id"] for t in done["task_refs"]] == [r[1] for r in records]
    lifecycle = [e for e in await env.events(run_id) if not e.startswith("node_")]
    assert lifecycle == [
        "awaiting_review",
        "delivering",
        "delivery_failed",
        "delivering",
        "tasks_created",
        "completed",
    ]


async def test_full_queue_answers_429_while_recovered_runs_still_execute(env: AppEnv) -> None:
    held_brief = f"{IN_SCOPE_BRIEF} {HOLD_MARKER}"
    async with env.running() as client:
        reviewed = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(reviewed, {"awaiting_review"})
        async with client.pool.connection() as conn:
            # Written straight to the table, so only the next start's recovery executes it.
            recovered = await transitions.create_run(conn, brief=held_brief, fault=None)

    provider = GatedProvider()
    # More slots than queue places, so the bound under test is the queue, not the slots.
    async with env.running(
        provider=provider, run_concurrency=3, run_queue_max=2, db_pool_max_size=10
    ) as client:
        await wait_until(lambda: _holding(provider, 1))  # the recovered run is executing
        assert client.runtime.service.pending_new == 0  # and takes no queue place

        first = await client.create(held_brief)
        second = await client.create(held_brief)
        await wait_until(lambda: _holding(provider, 3))
        refused = await client.http.post("/api/runs", json={"brief": IN_SCOPE_BRIEF})
        assert refused.status_code == 429
        assert refused.json() == {"error": "run_queue_full"}
        assert client.runtime.service.pending_new == 2

        # The bound is for new runs only: a review decision is still accepted.
        assert (await client.review(reviewed)).status_code == 200

        provider.release.set()
        for run_id in (recovered, first, second):
            await client.wait_for(run_id, {"awaiting_review"})
        await client.wait_for(reviewed, {"completed"})
        assert client.runtime.service.pending_new == 0
        accepted = await client.http.post("/api/runs", json={"brief": IN_SCOPE_BRIEF})
        assert accepted.status_code == 202
    rows = await env.rows("SELECT count(*) FROM runs")
    assert rows == [(5,)]


async def _holding(provider: GatedProvider, count: int) -> bool:
    return provider.holding >= count


async def test_sse_reconnect_with_last_event_id_resumes_without_gaps(env: AppEnv) -> None:
    barrier = NodeBarrier("draft")
    async with httpx.AsyncClient(transport=env.gate, base_url="http://mock") as delivery_http:
        app = create_app(
            overrides=RuntimeOverrides(
                settings=env.settings(),
                embedder=STUB_EMBEDDER,
                delivery_http=delivery_http,
                barrier=barrier,
            )
        )
        config = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="on", log_level="warning")
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve())
        try:
            await wait_until(lambda: _started(server), timeout_s=120)
            port = server.servers[0].sockets[0].getsockname()[1]
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
                created = await http.post("/api/runs", json={"brief": IN_SCOPE_BRIEF})
                run_id = created.json()["run_id"]
                await wait_until(lambda: _reached(barrier))

                cut = 2
                first = await _read_events(http, run_id, None, stop=lambda e: e["id"] == cut)
                assert [e["id"] for e in first] == [1, 2]

                barrier.release()
                await wait_until(lambda: _status_is(http, run_id, "awaiting_review"))

                async def approve() -> None:
                    body = {
                        "expected_version": 1,
                        "submission_id": "sse-test-1",
                        "decision": "approve",
                    }
                    response = await http.post(f"/api/runs/{run_id}/review", json=body)
                    assert response.status_code == 200

                rest = await _read_events(
                    http,
                    run_id,
                    cut,
                    on_event=lambda e: approve() if e["event"] == "awaiting_review" else None,
                )
        finally:
            server.should_exit = True
            await serving

    ids = [e["id"] for e in rest]
    assert ids == list(range(cut + 1, cut + 1 + len(ids)))
    assert rest[-1]["event"] == "completed"
    seqs = await env.rows("SELECT seq, type FROM run_events WHERE run_id = %s ORDER BY seq", run_id)
    assert [(e["id"], e["event"]) for e in first + rest] == [(int(s), t) for s, t in seqs]
    delivering = next(e for e in rest if e["event"] == "delivering")
    assert delivering["data"] == {"version": 1}


async def test_stale_delivery_outcome_never_overrides_an_accepted_retry(
    scratch_db: ScratchDb,
) -> None:
    scratch_db.migrate(16)
    async with await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as conn:
        run_id = await transitions.create_run(conn, brief=IN_SCOPE_BRIEF, fault=None)
        await conn.execute(
            "UPDATE runs SET status = 'delivery_failed', delivery_attempt = 1, "
            "active_elapsed_s = 7.5 WHERE id = %s",
            (run_id,),
        )

        assert await transitions.claim_retry_delivery(conn, run_id) == 2
        assert await transitions.claim_retry_delivery(conn, run_id) is None
        cur = await conn.execute(
            "SELECT status, delivery_attempt, active_elapsed_s FROM runs WHERE id = %s", (run_id,)
        )
        assert await cur.fetchone() == ("delivering", 2, 0.0)

        with pytest.raises(StaleDeliveryAttempt):
            await transitions.finish(
                conn, run_id, Outcome.DELIVERY_FAILED, reason="late", delivery_attempt=1
            )
        await transitions.finish(conn, run_id, Outcome.COMPLETED, delivery_attempt=2)
        cur = await conn.execute("SELECT status, failure_reason FROM runs WHERE id = %s", (run_id,))
        assert await cur.fetchone() == ("completed", None)

        await transitions.record_active_time(conn, run_id, 99.0, delivery_attempt=2)  # terminal
        cur = await conn.execute("SELECT active_elapsed_s FROM runs WHERE id = %s", (run_id,))
        assert await cur.fetchone() == (0.0,)


async def test_a_late_clock_tick_never_overwrites_the_reset_of_a_newer_claim(
    scratch_db: ScratchDb,
) -> None:
    scratch_db.migrate(16)
    async with await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as conn:
        run_id = await transitions.create_run(conn, brief=IN_SCOPE_BRIEF, fault=None)

        async def accrued() -> float:
            cur = await conn.execute("SELECT active_elapsed_s FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
            assert row is not None
            return float(row[0])

        # Drafting: its ticks land while `running`, and stop landing once a review claim
        # moved the run on (here straight to `resuming`, as the claim statement does).
        await transitions.mark_running(conn, run_id)
        await transitions.record_active_time(conn, run_id, 4.0, delivery_attempt=None)
        assert await accrued() == 4.0
        await conn.execute(
            "UPDATE runs SET status = 'resuming', active_elapsed_s = 0 WHERE id = %s", (run_id,)
        )
        await transitions.record_active_time(conn, run_id, 25.0, delivery_attempt=None)
        assert await accrued() == 0.0

        # Decision and delivery segments: bound to the attempt they started at.
        await transitions.record_active_time(conn, run_id, 3.0, delivery_attempt=0)
        assert await accrued() == 3.0
        await conn.execute("UPDATE runs SET status = 'delivery_failed' WHERE id = %s", (run_id,))
        assert await transitions.claim_retry_delivery(conn, run_id) == 1
        await transitions.record_active_time(conn, run_id, 28.0, delivery_attempt=0)
        assert await accrued() == 0.0
        await transitions.record_active_time(conn, run_id, 2.0, delivery_attempt=1)
        assert await accrued() == 2.0


class FlakyProjection:
    """`transitions.publish_draft` that raises `error` for its first `failures` calls."""

    def __init__(self, error: Exception, failures: int) -> None:
        self._real = transitions.publish_draft
        self._error = error
        self.failures = failures
        self.calls = 0

    async def __call__(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        if self.calls <= self.failures:
            raise self._error
        return await self._real(*args, **kwargs)


async def test_a_transient_error_while_publishing_the_draft_still_ends_in_review(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = FlakyProjection(psycopg.OperationalError("server closed the connection"), 2)
    monkeypatch.setattr(transitions, "publish_draft", flaky)
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        view = await client.wait_for(run_id, {"awaiting_review", "failed"})
        assert view["status"] == "awaiting_review"
        assert view["failure_reason"] is None
        assert view["proposal"] is not None
        assert flaky.calls == 3
        assert (await client.review(run_id)).status_code == 200
        await client.wait_for(run_id, {"completed"})
    lifecycle = [e for e in await env.events(run_id) if not e.startswith("node_")]
    assert lifecycle == ["awaiting_review", "delivering", "tasks_created", "completed"]


async def test_a_draft_that_cannot_be_published_fails_with_the_error_type(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transitions, "publish_draft", FlakyProjection(ValueError("bad"), 99))
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        view = await client.wait_for(run_id, {"failed"})
    assert view["failure_reason"] == "internal_error (ValueError)"
    assert (await env.events(run_id))[-1] == "failed"


async def test_a_database_outage_settles_the_run_once_the_database_is_back(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The segment's write, then settle retries after 0.5, 1 and 2 s, all refused; the next
    # one finds the database back. No retry window: an outage of any length ends this way.
    flaky = FlakyProjection(psycopg.OperationalError("connection refused"), 4)
    monkeypatch.setattr(transitions, "publish_draft", flaky)
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await wait_until(lambda: _calls_at_least(flaky, 2))
        assert await env.status(run_id) == "running"  # never written as a guessed failure
        assert client.runtime.service.pending_new == 0  # the queue place is already free
        view = await client.wait_for(run_id, {"awaiting_review", "failed"})
    assert view["status"] == "awaiting_review"
    assert flaky.calls == 5


async def test_shutdown_during_a_database_outage_leaves_the_run_to_recovery(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = FlakyProjection(psycopg.OperationalError("connection refused"), 99)
    monkeypatch.setattr(transitions, "publish_draft", flaky)
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await wait_until(lambda: _calls_at_least(flaky, 2))  # the segment, then the settle
    # Shutdown cancelled the settle retry and wrote nothing.
    assert await env.status(run_id) == "running"
    monkeypatch.undo()

    async with env.running() as client:  # the reconciler publishes the durable draft
        assert run_id in client.runtime.recovery.published
        view = await client.wait_for(run_id, {"awaiting_review"})
    assert view["failure_reason"] is None


async def _calls_at_least(flaky: FlakyProjection, count: int) -> bool:
    return flaky.calls >= count


async def test_settle_of_a_failed_resume_never_republishes_the_old_review(env: AppEnv) -> None:
    # A resume that crashed before its first checkpoint leaves the review interrupt in the
    # checkpoint; for a `resuming` run that is not a fresh draft, so settle records the error.
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        await env.rows("UPDATE runs SET status = 'resuming' WHERE id = %s", run_id)
        outcome = await client.runtime.driver.settle(run_id, "internal_error (Boom)", 0)
        view = (await client.http.get(f"/api/runs/{run_id}")).json()
    assert outcome is Outcome.FAILED
    assert (view["status"], view["failure_reason"]) == ("failed", "internal_error (Boom)")


async def test_a_late_drafting_settle_never_ends_a_run_a_review_took_over(env: AppEnv) -> None:
    # The draft was published but its acknowledgement was lost; while the settle waited out
    # the outage, the reviewer approved. The drafting segment no longer owns the run.
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        await env.rows("UPDATE runs SET status = 'resuming' WHERE id = %s", run_id)
        with pytest.raises(IllegalTransition):
            await client.runtime.driver.settle(run_id, "internal_error (OperationalError)")
    assert await env.status(run_id) == "resuming"


async def test_a_resume_whose_attempt_cannot_be_read_still_ends(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(self: RunService, run_id: str) -> int:
        raise LookupError(run_id)

    monkeypatch.setattr(RunService, "_delivery_attempt", unreadable)
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        assert (await client.review(run_id)).status_code == 200
        view = await client.wait_for(run_id, {"failed"})
    assert view["failure_reason"] == "internal_error (LookupError)"


class FlakyFinish:
    """`transitions.finish` that raises a transient error on its first call."""

    def __init__(self) -> None:
        self._real = transitions.finish
        self.calls = 0

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1
        if self.calls == 1:
            raise psycopg.OperationalError("server closed the connection")
        await self._real(*args, **kwargs)


async def test_a_deadline_keeps_its_reason_when_its_write_is_interrupted(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = FlakyFinish()
    monkeypatch.setattr(transitions, "finish", flaky)
    provider = GatedProvider()  # never released: drafting blocks until the deadline
    async with env.running(run_deadline_mock_s=20.0, provider=provider) as client:
        run_id = await client.create(f"{IN_SCOPE_BRIEF} {HOLD_MARKER}")
        view = await client.wait_for(run_id, {"failed"}, timeout_s=90)
    assert flaky.calls == 2
    assert view["failure_reason"] == "deadline"


async def _read_events(
    http: httpx.AsyncClient,
    run_id: str,
    last_event_id: int | None,
    *,
    stop: Any = None,
    on_event: Any = None,
) -> list[dict[str, Any]]:
    """Read SSE events until `stop(event)` is true or the server ends the stream."""
    headers = {"Last-Event-ID": str(last_event_id)} if last_event_id is not None else {}
    events: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    async with (
        asyncio.timeout(60),
        http.stream("GET", f"/api/runs/{run_id}/events", headers=headers) as response,
    ):
        assert response.status_code == 200
        async for line in response.aiter_lines():
            if line.startswith(":"):
                continue  # keepalive comment
            if not line:
                if "id" in current:
                    event = {
                        "id": int(current["id"]),
                        "event": current.get("event"),
                        "data": json.loads(current.get("data", "{}")),
                    }
                    events.append(event)
                    if on_event is not None:
                        pending = on_event(event)
                        if pending is not None:
                            await pending
                    if stop is not None and stop(event):
                        return events
                current = {}
                continue
            key, _, value = line.partition(":")
            current[key] = value.lstrip(" ")
    return events


async def _reached(barrier: NodeBarrier) -> bool:
    return barrier.reached.is_set()


async def _started(server: uvicorn.Server) -> bool:
    return bool(server.started)


async def _status_is(http: httpx.AsyncClient, run_id: str, status: str) -> bool:
    response = await http.get(f"/api/runs/{run_id}")
    return bool(response.json()["status"] == status)
