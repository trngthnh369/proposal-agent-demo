"""P5 review service (CC2) and idempotent delivery (CC4) against Postgres and the mock app.

Each test gets a fresh database: migrated, seeded with the stub embedder, the LangGraph
checkpointer set up, and `mock-integrations/app.py` running in process as `mock_svc` with
faults enabled. Runs are driven by the real graph on the mock provider, decisions go through
`ReviewService`, and delivery uses the real Jira and CRM clients over `httpx.ASGITransport`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import BaseModel, SecretStr
from support.data_files import SAMPLE_BRIEFS
from support.mock_app import load_mock_module
from support.pg import ScratchDb, mock_password, url_with

from proposal_agent.cli.pg_seed_backend import PostgresSeedBackend
from proposal_agent.cli.seed import seed
from proposal_agent.domain.catalog import CatalogBaselineEstimates
from proposal_agent.domain.schemas import Proposal
from proposal_agent.embeddings import StubEmbedder
from proposal_agent.graph.build import GraphDeps, build_graph
from proposal_agent.graph.checkpointer import open_checkpointer, open_db_pool
from proposal_agent.graph.drafters.native import NativeDrafter
from proposal_agent.integrations.client import build_delivery
from proposal_agent.llm.ledger import LedgeredProvider, PgLedgerStore
from proposal_agent.llm.mock_provider import MockProvider
from proposal_agent.llm.provider import (
    CallContext,
    LLMProvider,
    Message,
    StructuredResult,
    TextResult,
)
from proposal_agent.retrieval import Retriever, RetrieverConfig
from proposal_agent.retrieval.pg_store import PooledChunkStore
from proposal_agent.runs import transitions
from proposal_agent.runs.driver import RunDriver
from proposal_agent.runs.review import (
    ERROR_ADVISORY,
    ERROR_BLOCKING,
    ERROR_EDITS_ON_REJECT,
    ERROR_NOT_CLAIMABLE,
    ERROR_SUBMISSION_CONFLICT,
    CheckpointReviewSource,
    ReviewRequest,
    ReviewResult,
    ReviewService,
    request_hash,
)
from proposal_agent.runs.transitions import Outcome

DIM = 16
STUB_EMBEDDER = StubEmbedder(dimension=DIM)
TOKEN = "integration-credential"  # noqa: S105 - a test value, not a secret
AUTH = {"Authorization": f"Bearer {TOKEN}"}
IN_SCOPE_BRIEF = SAMPLE_BRIEFS[0].text
OUT_OF_SCOPE_BRIEF = (
    "We want you to manage our paid ads campaigns and build a native mobile app for iOS "
    "and Android."
)
MOCK = load_mock_module()


class WrongTotalsProvider:
    """The mock composer's draft, with stated totals that do not add up (CC3 gate test)."""

    provider_name = "scripted"
    requested_model = "scripted-model"
    simulated = True

    def __init__(self) -> None:
        self._inner = MockProvider()

    async def generate_structured(
        self,
        schema: type[BaseModel],
        messages: Sequence[Message],
        max_tokens: int,
        ctx: CallContext,
    ) -> StructuredResult:
        result = await self._inner.generate_structured(schema, messages, max_tokens, ctx)
        draft = json.loads(result.raw_text)
        draft["stated_totals"]["total_usd"] = str(float(draft["stated_totals"]["total_usd"]) + 100)
        return dataclasses.replace(result, raw_text=json.dumps(draft))

    async def generate_text(
        self, messages: Sequence[Message], stop: Sequence[str], max_tokens: int, ctx: CallContext
    ) -> TextResult:
        raise NotImplementedError


@dataclass
class InlineScheduler:
    """The P5 `RunScheduler`: resumes in the caller's task (P6 replaces it with the executor)."""

    driver: RunDriver | None
    resumed: list[tuple[str, str]] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)

    async def resume(self, run_id: str, decision_id: str) -> None:
        self.resumed.append((run_id, decision_id))
        if self.driver is not None:
            self.outcomes.append(await self.driver.resume(run_id, decision_id))


class FlakyTransport(httpx.AsyncBaseTransport):
    """Connection refused for one path while `failing`; everything else reaches the mock."""

    def __init__(self, inner: httpx.AsyncBaseTransport, fail_path: str) -> None:
        self._inner = inner
        self._fail_path = fail_path
        self.failing = True

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.failing and request.url.path == self._fail_path:
            raise httpx.ConnectError("connection refused", request=request)
        return await self._inner.handle_async_request(request)


@dataclass
class Env:
    pool: Any
    saver: Any
    http: httpx.AsyncClient
    transport: httpx.AsyncBaseTransport
    scratch_db: ScratchDb

    def driver(
        self, provider: LLMProvider | None = None, http: httpx.AsyncClient | None = None
    ) -> RunDriver:
        settings = self.scratch_db.settings().model_copy(
            update={
                "integrations_base_url": "http://mock",
                "mock_service_token": SecretStr(TOKEN),
                "delivery_backoff_s": 0.0,
                "delivery_backoff_max_s": 0.0,
            }
        )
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
            delivery=build_delivery(settings, http or self.http),
        )
        graph = build_graph(deps, checkpointer=self.saver, testing_enabled=True)
        return RunDriver(graph, self.pool)

    def service(self, driver: RunDriver, *, run: bool = True) -> tuple[ReviewService, Any]:
        scheduler = InlineScheduler(driver if run else None)
        source = CheckpointReviewSource(driver._graph)
        return ReviewService(self.pool, source, scheduler), scheduler

    async def run_to_review(
        self, driver: RunDriver, brief: str = IN_SCOPE_BRIEF, fault: str | None = None
    ) -> str:
        async with self.pool.connection() as conn:
            run_id = await transitions.create_run(conn, brief=brief, fault=fault)
        assert await driver.start(run_id) is Outcome.AWAITING_REVIEW
        return run_id

    async def rows(self, query: str, *params: object) -> list[tuple[Any, ...]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(query, params)
            return await cur.fetchall()

    async def status(self, run_id: str) -> str:
        ((status,),) = await self.rows("SELECT status FROM runs WHERE id = %s", run_id)
        return str(status)

    async def draft(self, run_id: str) -> dict[str, Any]:
        ((payload,),) = await self.rows(
            "SELECT payload FROM proposals WHERE run_id = %s AND version = 1", run_id
        )
        return dict(payload)

    async def mock_records(self, run_id: str) -> list[tuple[str, str, dict[str, Any]]]:
        rows = await self.rows(
            "SELECT target, external_id, payload FROM mock.records WHERE run_id = %s ORDER BY id",
            run_id,
        )
        return [(r[0], r[1], r[2]) for r in rows]

    async def fail_next(self, mode: str, target: str) -> None:
        response = await self.http.post(f"/_fail_next?mode={mode}&target={target}", headers=AUTH)
        assert response.status_code == 204


async def _lock_waiter(env: Env, statement_prefix: str) -> None:
    """Return once some backend is blocked on a lock while running `statement_prefix`."""
    while True:
        rows = await env.rows(
            "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE %s",
            statement_prefix + "%",
        )
        if rows:
            return
        await asyncio.sleep(0.05)


def _edits_from(draft: dict[str, Any]) -> dict[str, Any]:
    edits = {k: v for k, v in draft.items() if k != "stated_totals"}
    edits["line_items"] = [dict(line) for line in draft["line_items"]]
    return edits


def _request(**fields: Any) -> ReviewRequest:
    values: dict[str, Any] = {
        "expected_version": 1,
        "submission_id": uuid.uuid4().hex,
        "decision": "approve",
    }
    return ReviewRequest.model_validate(values | fields)


@pytest.fixture
async def env(scratch_db: ScratchDb) -> AsyncIterator[Env]:
    scratch_db.migrate(DIM)
    async with await psycopg.AsyncConnection.connect(scratch_db.url, autocommit=True) as conn:
        async with conn.transaction():
            await seed(backend=PostgresSeedBackend(conn), embedder=STUB_EMBEDDER)
    mock_conninfo = url_with(scratch_db.url, username="mock_svc", password=mock_password())
    mock_app = MOCK.create_app(
        MOCK.MockConfig(conninfo=mock_conninfo, service_token=TOKEN, faults_enabled=True)
    )
    transport = httpx.ASGITransport(app=mock_app)
    async with (
        open_checkpointer(scratch_db.url, max_size=8) as saver,
        open_db_pool(scratch_db.url, max_size=8) as pool,
        mock_app.router.lifespan_context(mock_app),
        httpx.AsyncClient(transport=transport, base_url="http://mock") as http,
    ):
        await saver.setup()
        yield Env(pool=pool, saver=saver, http=http, transport=transport, scratch_db=scratch_db)


async def test_approve_delivers_epic_issues_and_deal_visible_on_the_mock_page(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)
    other_run = await env.run_to_review(driver)

    result = await service.submit(run_id, _request())

    assert result.status_code == 200 and result.body["status"] == "resuming"
    assert scheduler.outcomes == [Outcome.COMPLETED]
    assert await env.status(run_id) == "completed"
    scope_items = Proposal.model_validate(await env.draft(run_id)).scope_items
    records = await env.mock_records(run_id)
    assert [r[0] for r in records] == ["epic", *["issue"] * len(scope_items), "deal"]
    epic_key = records[0][1]
    assert all(r[2]["fields"]["parent"] == {"key": epic_key} for r in records[1:-1])
    assert records[-1][2]["epic_key"] == {"key": epic_key}
    ((task_refs,),) = await env.rows(
        "SELECT payload FROM run_events WHERE run_id = %s AND type = 'tasks_created'", run_id
    )
    assert [t["external_id"] for t in task_refs["tasks"]] == [r[1] for r in records]

    page = await env.http.get("/", params={"run_id": run_id})
    assert page.status_code == 200
    assert all(external_id in page.text for _, external_id, _ in records)
    assert other_run not in page.text


@pytest.mark.parametrize(
    ("brief", "fault"), [(OUT_OF_SCOPE_BRIEF, None), (IN_SCOPE_BRIEF, "empty_draft")]
)
async def test_reject_of_a_blocked_draft_ends_rejected(
    env: Env, brief: str, fault: str | None
) -> None:
    driver = env.driver()
    service, _ = env.service(driver)
    run_id = await env.run_to_review(driver, brief=brief, fault=fault)
    blocked = await env.rows(
        "SELECT gate FROM gate_results WHERE run_id = %s AND tier = 'blocking' AND NOT passed",
        run_id,
    )
    assert blocked  # the draft cannot be approved as is

    result = await service.submit(run_id, _request(decision="reject"))

    assert result.status_code == 200
    assert await env.status(run_id) == "rejected"
    assert await env.mock_records(run_id) == []


async def test_edits_sent_with_a_reject_are_422(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)

    edits = _edits_from(await env.draft(run_id))
    result = await service.submit(run_id, _request(decision="reject", edits=edits))

    assert result == ReviewResult(422, {"error": ERROR_EDITS_ON_REJECT})
    assert scheduler.resumed == [] and await env.status(run_id) == "awaiting_review"


async def test_approve_as_is_with_wrong_stated_totals_is_409(env: Env) -> None:
    driver = env.driver(WrongTotalsProvider())
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)

    result = await service.submit(run_id, _request(advisory_override=True))

    assert result.status_code == 409 and result.body["error"] == ERROR_BLOCKING
    failed = [g["gate"] for g in result.body["gate_results"] if not g["passed"]]
    assert "totals_consistent" in failed
    assert scheduler.resumed == [] and await env.status(run_id) == "awaiting_review"


async def test_a_blocking_edit_is_409_and_claims_nothing_then_a_fixed_edit_is_approved(
    env: Env,
) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)
    edits = _edits_from(await env.draft(run_id))
    broken = json.loads(json.dumps(edits))
    broken["line_items"][0]["scope_item_id"] = "S99"

    refused = await service.submit(run_id, _request(edits=broken))

    assert refused.status_code == 409 and refused.body["error"] == ERROR_BLOCKING
    mapped = next(g for g in refused.body["gate_results"] if g["gate"] == "line_items_mapped")
    assert mapped["passed"] is False and "S99" in mapped["details"][0]
    assert await env.status(run_id) == "awaiting_review"
    assert await env.rows("SELECT id FROM review_decisions WHERE run_id = %s", run_id) == []

    fixed = await service.submit(run_id, _request(edits=edits))

    assert fixed.status_code == 200 and fixed.body["version"] == 2
    assert scheduler.outcomes == [Outcome.COMPLETED]
    ((version,),) = await env.rows("SELECT current_version FROM runs WHERE id = %s", run_id)
    assert version == 2


async def test_an_advisory_edit_needs_the_override_which_is_stored_on_that_version(
    env: Env,
) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)
    edits = _edits_from(await env.draft(run_id))
    edits["line_items"][0]["hours"] = "4000"  # far outside the library p10-p90 band

    refused = await service.submit(run_id, _request(edits=edits))

    assert refused.status_code == 409 and refused.body["error"] == ERROR_ADVISORY
    assert [r["gate"] for r in refused.body["advisory_results"]] == ["hours_in_library_range"]
    assert scheduler.resumed == []

    accepted = await service.submit(run_id, _request(edits=edits, advisory_override=True))

    assert accepted.status_code == 200
    assert scheduler.outcomes == [Outcome.COMPLETED]
    rows = await env.rows(
        "SELECT version, advisory_override FROM proposals WHERE run_id = %s ORDER BY version",
        run_id,
    )
    assert rows == [(1, False), (2, True)]
    ((stored_override, candidate_version),) = await env.rows(
        "SELECT advisory_override, candidate_version FROM review_decisions WHERE run_id = %s",
        run_id,
    )
    assert (stored_override, candidate_version) == (True, 2)


async def test_a_non_canonical_run_id_is_resolved_and_an_unknown_one_is_404(env: Env) -> None:
    driver = env.driver()
    service, _ = env.service(driver, run=False)
    run_id = await env.run_to_review(driver)

    result = await service.submit(run_id.replace("-", "").upper(), _request())
    missing = await service.submit(str(uuid.uuid4()), _request())
    garbage = await service.submit("not-a-run", _request())

    assert result.status_code == 200 and result.body["run_id"] == run_id
    assert missing.status_code == 404 and garbage.status_code == 404


async def test_a_stale_expected_version_is_409(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)

    result = await service.submit(run_id, _request(expected_version=2))

    assert result.status_code == 409
    assert result.body == {
        "error": ERROR_NOT_CLAIMABLE,
        "status": "awaiting_review",
        "current_version": 1,
    }
    assert scheduler.resumed == []


async def test_an_identical_resubmission_returns_the_stored_result_after_the_run_moved_on(
    env: Env,
) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)
    request = _request()

    first = await service.submit(run_id, request)
    assert await env.status(run_id) == "completed"
    again = await service.submit(run_id, request)

    assert again.status_code == 200 and again.replayed
    assert again.body == first.body and again.decision_id == first.decision_id
    assert len(scheduler.resumed) == 1


async def test_the_same_submission_id_with_a_different_payload_is_409(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver, run=False)
    run_id = await env.run_to_review(driver)
    first = await service.submit(run_id, _request(submission_id="click-0001"))
    assert first.status_code == 200

    changed = await service.submit(
        run_id, _request(submission_id="click-0001", advisory_override=True)
    )

    assert changed == ReviewResult(409, {"error": ERROR_SUBMISSION_CONFLICT})
    assert len(scheduler.resumed) == 1


async def test_two_concurrent_requests_sharing_a_submission_id_both_get_the_stored_result(
    env: Env,
) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver, run=False)
    run_id = await env.run_to_review(driver)
    request = _request()

    results = await asyncio.gather(*(service.submit(run_id, request) for _ in range(2)))

    assert [r.status_code for r in results] == [200, 200]
    assert results[0].body == results[1].body
    assert len(scheduler.resumed) == 1
    assert await env.status(run_id) == "resuming"


async def test_a_unique_conflict_on_the_submission_id_rereads_the_committed_row(
    env: Env,
) -> None:
    """Deterministic race: the winner's row is uncommitted while the service checks replay."""
    driver = env.driver()
    service, scheduler = env.service(driver, run=False)
    run_id = await env.run_to_review(driver)
    request = _request()
    winner_response = {"winner": True}

    async with await psycopg.AsyncConnection.connect(env.scratch_db.url) as winner:
        await winner.execute(
            "INSERT INTO review_decisions (run_id, submission_id, decision, request_hash, "
            "expected_version, response) VALUES (%s, %s, 'approve', %s, 1, %s)",
            (run_id, request.submission_id, request_hash(request), Jsonb(winner_response)),
        )
        assert await transitions.claim_for_resume(winner, run_id, 1)
        loser = asyncio.create_task(service.submit(run_id, request))
        # Proof the loser passed its replay check and now waits on the unique key.
        await asyncio.wait_for(_lock_waiter(env, "INSERT INTO review_decisions"), timeout=10)
        assert not loser.done()
        await winner.commit()

    result = await asyncio.wait_for(loser, timeout=10)
    assert result.status_code == 200 and result.replayed
    assert result.body == winner_response
    assert scheduler.resumed == []  # the winner owns the resume


async def test_two_concurrent_approves_with_different_ids_resume_exactly_once(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver, run=False)
    run_id = await env.run_to_review(driver)

    results = await asyncio.gather(*(service.submit(run_id, _request()) for _ in range(4)))

    assert sorted(r.status_code for r in results) == [200, 409, 409, 409]
    assert len(scheduler.resumed) == 1
    assert len(await env.rows("SELECT id FROM review_decisions WHERE run_id = %s", run_id)) == 1


async def test_delivery_retried_after_a_before_fault_creates_no_duplicate(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)
    await env.fail_next("before", "issue")

    assert (await service.submit(run_id, _request())).status_code == 200

    assert scheduler.outcomes == [Outcome.COMPLETED]
    scope_items = Proposal.model_validate(await env.draft(run_id)).scope_items
    records = await env.mock_records(run_id)
    item_ids = [r[2]["properties"][0]["value"]["item_id"] for r in records if r[0] != "deal"]
    assert item_ids == ["epic", *(item.id for item in scope_items)]  # each stored once
    assert len(await env.rows("SELECT key FROM mock.idempotency_keys")) == len(records)


async def test_a_lost_epic_response_is_recovered_on_retry_without_a_duplicate(env: Env) -> None:
    driver = env.driver()
    service, scheduler = env.service(driver)
    run_id = await env.run_to_review(driver)
    await env.fail_next("after_commit", "epic")

    assert (await service.submit(run_id, _request())).status_code == 200

    assert scheduler.outcomes == [Outcome.COMPLETED]
    records = await env.mock_records(run_id)
    epics = [r for r in records if r[0] == "epic"]
    assert len(epics) == 1
    assert all(r[2]["fields"]["parent"]["key"] == epics[0][1] for r in records if r[0] == "issue")


async def test_a_failed_delivery_retried_with_the_same_keys_sends_identical_payloads(
    env: Env,
) -> None:
    flaky = FlakyTransport(env.transport, fail_path="/webhooks/deal")
    async with httpx.AsyncClient(transport=flaky, base_url="http://mock") as http:
        driver = env.driver(http=http)
        service, scheduler = env.service(driver)
        run_id = await env.run_to_review(driver)

        assert (await service.submit(run_id, _request())).status_code == 200
        assert scheduler.outcomes == [Outcome.DELIVERY_FAILED]  # deal unreachable, retries spent
        first = await env.mock_records(run_id)
        fingerprints = dict(await env.rows("SELECT key, fingerprint FROM mock.idempotency_keys"))
        assert [r[0] for r in first] == ["epic", *["issue"] * (len(first) - 1)]

        # What P6 retry-delivery will do: re-run create_tasks from the checkpoint.
        flaky.failing = False
        await env.rows("UPDATE runs SET status = 'delivering' WHERE id = %s RETURNING id", run_id)
        assert await driver.continue_from_checkpoint(run_id) is Outcome.COMPLETED

    after = await env.mock_records(run_id)
    assert after[: len(first)] == first and [r[0] for r in after[len(first) :]] == ["deal"]
    again = dict(await env.rows("SELECT key, fingerprint FROM mock.idempotency_keys"))
    assert {k: again[k] for k in fingerprints} == fingerprints  # replayed, never a 422


async def test_key_reuse_and_duplicates_at_the_mock(env: Env) -> None:
    body = {
        "run_id": "11111111-2222-3333-4444-555555555555",
        "proposal_id": "p1",
        "version": 1,
        "stage": "proposal_approved",
        "total_hours": "10.00",
        "total_usd": "1400.00",
    }
    headers = {**AUTH, "Idempotency-Key": "p1:1:deal:deal"}

    racing = await asyncio.gather(
        *(env.http.post("/webhooks/deal", json=body, headers=headers) for _ in range(3))
    )
    duplicate = await env.http.post("/webhooks/deal", json=body, headers=headers)
    reused = await env.http.post(
        "/webhooks/deal", json=body | {"total_usd": "1500.00"}, headers=headers
    )

    ids = {r.json()["id"] for r in [*racing, duplicate]}
    assert [r.status_code for r in racing] == [200, 200, 200] and len(ids) == 1
    assert duplicate.headers["Idempotent-Replayed"] == "true"
    assert reused.status_code == 422
    assert len(await env.rows("SELECT id FROM mock.records")) == 1


async def test_brief_html_renders_escaped_on_the_mock_payload_page(env: Env) -> None:
    driver = env.driver()
    service, _ = env.service(driver)
    hostile = "<script>alert('brief')</script>\n\n" + IN_SCOPE_BRIEF
    run_id = await env.run_to_review(driver, brief=hostile)

    assert (await service.submit(run_id, _request())).status_code == 200

    page = await env.http.get("/", params={"run_id": run_id})
    assert "<script>" not in page.text
    assert "&lt;script&gt;alert(&#39;brief&#39;)&lt;/script&gt;" in page.text


async def test_write_routes_without_the_service_credential_are_rejected(env: Env) -> None:
    epic = {
        "fields": {"project": {"key": "DEMO"}, "issuetype": {"name": "Epic"}, "summary": "x"},
        "properties": [
            {
                "key": "proposal_agent",
                "value": {"run_id": "r1", "proposal_id": "p1", "version": 1, "item_id": "epic"},
            }
        ],
    }
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        for path, body in (("/rest/api/3/issue", epic), ("/webhooks/deal", {})):
            response = await env.http.post(
                path, json=body, headers={**headers, "Idempotency-Key": "k1"}
            )
            assert response.status_code == 401
    assert await env.rows("SELECT id FROM mock.records") == []
