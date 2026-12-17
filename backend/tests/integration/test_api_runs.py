"""P6 HTTP API against the real app: every route, its error paths and concurrent approves.

The app runs its full lifespan on a scratch database (stub embedder unless marked `model`),
with `mock-integrations` in process; requests go through httpx `AsyncClient`.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from pydantic import SecretStr
from support.data_files import SAMPLE_BRIEFS
from support.pg import ScratchDb
from support.runtime_app import AppEnv, app_env

from proposal_agent.config import AppMode
from proposal_agent.embeddings import LocalEmbedder
from proposal_agent.llm.mock_provider import MockProvider

IN_SCOPE_BRIEF = SAMPLE_BRIEFS[0].text
OUT_OF_SCOPE_BRIEF = (
    "We want you to manage our paid ads campaigns and build a native mobile app for iOS "
    "and Android."
)
MISSING_RUN = "00000000-0000-4000-8000-000000000000"


@pytest.fixture
async def env(scratch_db: ScratchDb) -> AsyncIterator[AppEnv]:
    async with app_env(scratch_db) as environment:
        yield environment


async def test_run_lifecycle_over_http_from_brief_to_delivered_tasks(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        view = await client.wait_for(run_id, {"awaiting_review"})

        assert view["current_version"] == 1
        assert view["proposal"]["version"] == 1
        assert view["proposal"]["proposal"]["scope_items"]
        assert view["proposal"]["total_usd"] and view["proposal"]["total_hours"]
        assert {g["gate"] for g in view["gate_results"]} >= {"has_scope_items"}
        assert all(g["label"] for g in view["gate_results"])
        assert view["retrieval_mode"] in {"vector", "lexical_fallback", "catalog_baseline"}
        assert view["attempts"] == [{"attempt": 1, "valid": True, "errors": []}]
        assert view["task_refs"] == [] and view["failure_reason"] is None
        assert view["trace_url"] is None

        response = await client.review(run_id)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "resuming"
        done = await client.wait_for(run_id, {"completed"})

        records = await env.mock_records(run_id)
        assert [t["external_id"] for t in done["task_refs"]] == [r[1] for r in records]
        assert records[0][0] == "epic" and records[-1][0] == "deal"

        ledger = (await client.http.get(f"/api/runs/{run_id}/ledger")).json()
        assert [(c["node"], c["status"]) for c in ledger["llm_calls"]] == [("draft", "ok")]
        assert ledger["embedding_calls"], "the brief embedding is ledgered separately"
        assert {c["node"] for c in ledger["embedding_calls"]} == {"retrieve"}
        assert all(c["kind"] == "embedding" for c in ledger["embedding_calls"])
        groups = {(t["node"], t["group"]) for t in ledger["node_totals"]}
        assert groups == {("draft", "llm"), ("retrieve", "embedding")}
        draft_total = next(t for t in ledger["node_totals"] if t["node"] == "draft")
        assert draft_total["calls"] == 1 and Decimal(draft_total["cost_usd"]) == 0

        meta = (await client.http.get("/api/meta")).json()
        assert meta["mode"] == "mock" and meta["langsmith_enabled"] is False
        assert meta["embedding_model"] == "stub-embed-v1" and meta["app_version"] == "dev"
        assert len(meta["corpus_version"]) == 16
        assert (meta["brief_min_chars"], meta["brief_max_chars"]) == (20, 20_000)

        samples = (await client.http.get("/api/samples")).json()
        assert [s["id"] for s in samples][:1] == ["sample-01"]


async def test_invalid_create_requests_are_422_without_a_run(env: AppEnv) -> None:
    cases = [
        ({"brief": "too short"}, "brief_too_short"),
        ({"brief": "   " + "a" * 10 + "   "}, "brief_too_short"),
        ({"brief": "x" * 20_001}, "brief_too_long"),
        ({"brief": IN_SCOPE_BRIEF, "fault": "drop_tables"}, "request_validation_failed"),
        ({"text": IN_SCOPE_BRIEF}, "request_validation_failed"),
    ]
    async with env.running() as client:
        for body, error in cases:
            response = await client.http.post("/api/runs", json=body)
            assert response.status_code == 422, body
            assert response.json()["error"] == error
    assert await env.rows("SELECT id FROM runs") == []
    assert await env.rows("SELECT id FROM llm_calls") == []


async def test_fault_in_live_mode_is_422(env: AppEnv) -> None:
    async with env.running(
        provider=MockProvider(),
        app_mode=AppMode.LIVE,
        anthropic_api_key=SecretStr("not-a-real-key"),
    ) as client:
        response = await client.http.post(
            "/api/runs", json={"brief": IN_SCOPE_BRIEF, "fault": "invalid_json_first"}
        )
        assert response.status_code == 422
        assert response.json()["error"] == "fault_not_allowed_in_live_mode"
        meta = (await client.http.get("/api/meta")).json()
        assert meta["mode"] == "live" and meta["langsmith_enabled"] is False


async def test_unknown_run_is_404_on_every_run_route(env: AppEnv) -> None:
    body = {"expected_version": 1, "submission_id": str(uuid.uuid4()), "decision": "approve"}
    routes = [
        ("GET", ""),
        ("GET", "/ledger"),
        ("GET", "/events"),
        ("POST", "/retry-delivery"),
        ("POST", "/review"),
    ]
    async with env.running() as client:
        for run_id in (MISSING_RUN, "not-a-uuid"):
            for method, suffix in routes:
                response = await client.http.request(
                    method, f"/api/runs/{run_id}{suffix}", json=body if method == "POST" else None
                )
                assert response.status_code == 404, (method, suffix, run_id)
                assert response.json()["error"] == "run_not_found"


async def test_blocked_draft_approve_is_409_with_gate_results_then_reject_ends_it(
    env: AppEnv,
) -> None:
    async with env.running() as client:
        run_id = await client.create(OUT_OF_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})

        response = await client.review(run_id, advisory_override=True)
        assert response.status_code == 409
        body = response.json()
        assert body["error"] == "blocking_gates_failed"
        assert any(not g["passed"] and g["tier"] == "blocking" for g in body["gate_results"])

        edits_on_reject = await client.review(
            run_id, decision="reject", edits={"summary": "x", "scope_items": []}
        )
        assert edits_on_reject.status_code == 422

        rejected = await client.review(run_id, decision="reject")
        assert rejected.status_code == 200
        await client.wait_for(run_id, {"rejected"})
    assert await env.mock_records(run_id) == []


async def test_two_concurrent_approves_claim_once_and_deliver_once(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})

        first, second = await asyncio.gather(client.review(run_id), client.review(run_id))

        codes = sorted([first.status_code, second.status_code])
        assert codes == [200, 409], (first.text, second.text)
        loser = first if first.status_code == 409 else second
        assert loser.json()["error"] == "run_not_awaiting_review_at_expected_version"
        await client.wait_for(run_id, {"completed"})
        ((decisions,),) = await env.rows(
            "SELECT count(*) FROM review_decisions WHERE run_id = %s", run_id
        )
        assert decisions == 1
    records = await env.mock_records(run_id)
    assert len({r[1] for r in records}) == len(records)


async def test_replayed_submission_returns_the_stored_answer(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})
        submission = str(uuid.uuid4())

        first = await client.review(run_id, submission_id=submission)
        await client.wait_for(run_id, {"completed"})
        again = await client.review(run_id, submission_id=submission)

        assert first.status_code == again.status_code == 200
        assert again.json() == first.json()


async def test_retry_delivery_outside_delivery_failed_is_409(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        await client.wait_for(run_id, {"awaiting_review"})

        response = await client.http.post(f"/api/runs/{run_id}/retry-delivery", json={})

        assert response.status_code == 409
        assert response.json() == {"error": "run_not_delivery_failed", "status": "awaiting_review"}


async def test_invalid_json_always_fails_with_a_short_reason(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF, fault="invalid_json_always")
        view = await client.wait_for(run_id, {"failed"})
    assert view["failure_reason"].startswith("validation_failed")
    assert [a["valid"] for a in view["attempts"]] == [False, False, False]
    assert view["proposal"] is None


async def test_invalid_last_event_id_is_422(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF)
        for value in (b"abc", bytes([0xB2]), b"1" * 19, b"-1"):
            response = await client.http.get(
                f"/api/runs/{run_id}/events", headers={"Last-Event-ID": value}
            )
            assert response.status_code == 422, value
            assert response.json()["error"] == "invalid_last_event_id"


async def test_events_of_a_finished_run_replay_in_order_and_end(env: AppEnv) -> None:
    async with env.running() as client:
        run_id = await client.create(IN_SCOPE_BRIEF, fault="invalid_json_always")
        await client.wait_for(run_id, {"failed"})
        response = await client.http.get(f"/api/runs/{run_id}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    ids = [int(line[3:].strip()) for line in response.text.splitlines() if line.startswith("id:")]
    assert ids == list(range(1, len(ids) + 1))
    assert "event: failed" in response.text


@pytest.mark.model
async def test_sample_brief_as_the_ui_sends_it_is_vector_and_warm_run_is_fast(
    scratch_db: ScratchDb, local_embedder: LocalEmbedder
) -> None:
    async with (
        app_env(scratch_db, dim=local_embedder.dimension) as environment,
        environment.running(embedder=local_embedder) as client,
    ):
        sample = (await client.http.get("/api/samples")).json()[0]
        warmup = await client.create(sample["text"])
        await client.wait_for(warmup, {"awaiting_review"}, timeout_s=60)

        started = time.perf_counter()
        response = await client.http.post("/api/runs", json={"brief": sample["text"]})
        run_id = response.json()["run_id"]
        view = await client.wait_for(run_id, {"awaiting_review"}, timeout_s=30)
        elapsed = time.perf_counter() - started
        ledger = (await client.http.get(f"/api/runs/{run_id}/ledger")).json()

    assert response.status_code == 202
    assert view["retrieval_mode"] == "vector"
    assert view["similar_proposals"] and all(p["score"] > 0 for p in view["similar_proposals"])
    calls = [
        (c["node"], c["kind"], c["latency_ms"])
        for c in ledger["embedding_calls"] + ledger["llm_calls"]
    ]
    assert elapsed < 5.0, f"POST to awaiting_review took {elapsed:.2f} s; calls (ms): {calls}"
