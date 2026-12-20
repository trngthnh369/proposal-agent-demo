"""Unit tests for the mock service, on an in-memory store (no database).

The Postgres store, racing duplicates and the `mock_svc` boundary are covered by the backend
integration suite (`backend/tests/integration/test_review_delivery.py`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import (
    FingerprintMismatch,
    MockConfig,
    NewRecord,
    RecordRow,
    ResponseBuilder,
    StoredResponse,
    create_app,
)

TOKEN = "unit-test-credential"  # noqa: S105 - a test value, not a secret
AUTH = {"Authorization": f"Bearer {TOKEN}"}
RUN_ID = "11111111-2222-3333-4444-555555555555"


@dataclass
class MemoryStore:
    """Same key semantics as the Postgres store, for route-level tests only."""

    entries: dict[str, tuple[str, StoredResponse]] = field(default_factory=dict)
    records: list[RecordRow] = field(default_factory=list)
    healthy: bool = True

    async def create(self, record: NewRecord, build: ResponseBuilder) -> StoredResponse:
        if record.key in self.entries:
            stored_fingerprint, stored = self.entries[record.key]
            if stored_fingerprint != record.fingerprint:
                raise FingerprintMismatch(record.key)
            return StoredResponse(stored.status_code, stored.body, replayed=True)
        record_id = len(self.records) + 1
        external_id = f"{record.id_prefix}{record_id}"
        self.records.append(
            RecordRow(external_id, record.target.value, record.run_id, record.payload, _NOW)
        )
        stored = StoredResponse(record.status_code, build(record_id, external_id), False)
        self.entries[record.key] = (record.fingerprint, stored)
        return stored

    async def list_records(self, run_id: str | None, limit: int) -> list[RecordRow]:
        return [r for r in reversed(self.records) if run_id is None or r.run_id == run_id][:limit]

    async def ping(self) -> None:
        if not self.healthy:
            raise ConnectionError("down")


_NOW = datetime(2026, 12, 16, tzinfo=UTC)


def _client(
    store: MemoryStore, *, faults: bool = False, startup_delay_s: float = 0.0
) -> TestClient:
    config = MockConfig(
        conninfo="unused",
        service_token=TOKEN,
        faults_enabled=faults,
        startup_delay_s=startup_delay_s,
    )
    return TestClient(create_app(config, store=store))


def _epic(summary: str = "Replatform", run_id: str = RUN_ID) -> dict[str, Any]:
    return {
        "fields": {
            "project": {"key": "DEMO"},
            "issuetype": {"name": "Epic"},
            "summary": summary,
            "description": "Approved proposal.",
        },
        "properties": [
            {
                "key": "proposal_agent",
                "value": {"run_id": run_id, "proposal_id": "p1", "version": 1, "item_id": "epic"},
            }
        ],
    }


def _deal() -> dict[str, Any]:
    return {
        "run_id": RUN_ID,
        "proposal_id": "p1",
        "version": 1,
        "stage": "proposal_approved",
        "total_hours": "120.00",
        "total_usd": "16800.00",
        "epic_key": {"key": "DEMO-1"},
    }


def _post(client: TestClient, path: str, body: dict[str, Any], key: str, **headers: str) -> Any:
    return client.post(path, json=body, headers={**AUTH, "Idempotency-Key": key, **headers})


def test_healthz_reports_the_store() -> None:
    store = MemoryStore()
    with _client(store) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        store.healthy = False
        assert client.get("/healthz").status_code == 503


def test_payload_page_renders_without_records() -> None:
    with _client(MemoryStore()) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "Mock Jira and CRM payloads" in response.text
    assert "No records yet" in response.text


def test_issue_create_returns_a_jira_like_record_and_replays_it() -> None:
    with _client(MemoryStore()) as client:
        first = _post(client, "/rest/api/3/issue", _epic(), "k1")
        again = _post(client, "/rest/api/3/issue", _epic(), "k1")
    assert first.status_code == 201
    assert first.json() == {"id": "1", "key": "DEMO-1", "self": "/rest/api/3/issue/1"}
    assert again.status_code == 201 and again.json() == first.json()
    assert again.headers["Idempotent-Replayed"] == "true"


def test_key_reuse_with_a_different_payload_is_422() -> None:
    with _client(MemoryStore()) as client:
        assert _post(client, "/rest/api/3/issue", _epic(), "k1").status_code == 201
        reused = _post(client, "/rest/api/3/issue", _epic("Changed"), "k1")
    assert reused.status_code == 422
    assert reused.json()["error"] == "idempotency key reused with a different request"


def test_deal_update_returns_a_deal_id() -> None:
    with _client(MemoryStore()) as client:
        response = _post(client, "/webhooks/deal", _deal(), "d1")
    assert response.status_code == 200
    assert response.json() == {"id": "DEAL-1", "status": "updated"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": ""}])
def test_write_routes_reject_requests_without_the_service_credential(
    headers: dict[str, str],
) -> None:
    store = MemoryStore()
    with _client(store) as client:
        for path, body in (("/rest/api/3/issue", _epic()), ("/webhooks/deal", _deal())):
            response = client.post(path, json=body, headers={"Idempotency-Key": "k", **headers})
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"] == "Bearer"
        # The credential is checked before the body: a bad body still gets 401.
        assert client.post("/webhooks/deal", content=b"{", headers=headers).status_code == 401
    assert store.records == []


def test_missing_idempotency_key_and_invalid_bodies_are_refused() -> None:
    with _client(MemoryStore()) as client:
        no_key = client.post("/rest/api/3/issue", json=_epic(), headers=AUTH)
        bad_key = _post(client, "/rest/api/3/issue", _epic(), "has space")
        extra = _post(client, "/webhooks/deal", {**_deal(), "owner": "x"}, "d1")
        bad_amount = _post(client, "/webhooks/deal", {**_deal(), "total_usd": "1e9"}, "d2")
    assert no_key.status_code == 400 and bad_key.status_code == 400
    assert extra.status_code == 422 and bad_amount.status_code == 422
    assert "input" not in extra.json()["details"][0]  # values are never echoed back


def test_fault_switch_is_absent_unless_enabled() -> None:
    with _client(MemoryStore()) as client:
        response = client.post("/_fail_next?mode=before&target=epic", headers=AUTH)
    assert response.status_code in (404, 405)


def test_fault_switch_needs_the_credential() -> None:
    with _client(MemoryStore(), faults=True) as client:
        assert client.post("/_fail_next?mode=before&target=epic").status_code == 401


def test_before_fault_fails_the_next_matching_write_without_storing() -> None:
    store = MemoryStore()
    with _client(store, faults=True) as client:
        assert client.post("/_fail_next?mode=before&target=epic", headers=AUTH).status_code == 204
        assert _post(client, "/webhooks/deal", _deal(), "d1").status_code == 200  # other target
        assert _post(client, "/rest/api/3/issue", _epic(), "k1").status_code == 503
        assert len(store.records) == 1
        retried = _post(client, "/rest/api/3/issue", _epic(), "k1")
    assert retried.status_code == 201 and len(store.records) == 2


def test_after_commit_fault_stores_then_loses_the_response() -> None:
    store = MemoryStore()
    with _client(store, faults=True) as client:
        client.post("/_fail_next?mode=after_commit&target=deal", headers=AUTH)
        lost = _post(client, "/webhooks/deal", _deal(), "d1")
        retried = _post(client, "/webhooks/deal", _deal(), "d1")
    assert lost.status_code == 502
    assert retried.status_code == 200 and retried.json()["id"] == "DEAL-1"
    assert len(store.records) == 1


def test_payload_page_escapes_html_and_filters_by_run_id() -> None:
    other_run = "99999999-2222-3333-4444-555555555555"
    with _client(MemoryStore()) as client:
        _post(client, "/rest/api/3/issue", _epic("<script>alert(1)</script>"), "k1")
        _post(client, "/rest/api/3/issue", _epic("Other run", run_id=other_run), "k2")
        page = client.get(f"/?run_id={RUN_ID}")
        bad_filter = client.get("/?run_id=<x>")
    assert "<script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "Other run" not in page.text
    assert bad_filter.status_code == 422


def test_oversized_bodies_are_refused_before_parsing() -> None:
    store = MemoryStore()
    with _client(store) as client:
        big = b"{" + b" " * (64 * 1024) + b"}"
        headers = {**AUTH, "Idempotency-Key": "k1", "Content-Type": "application/json"}
        response = client.post("/webhooks/deal", content=big, headers=headers)
    assert response.status_code == 413 and store.records == []


def test_payload_page_truncates_long_payloads() -> None:
    with _client(MemoryStore()) as client:
        epic = _epic()
        epic["fields"]["description"] = "x" * 20_000
        _post(client, "/rest/api/3/issue", epic, "k1")
        page = client.get("/")
    assert "(truncated)" in page.text and "x" * 5000 not in page.text


def test_fault_switch_count_queues_multiple_faults() -> None:
    store = MemoryStore()
    with _client(store, faults=True) as client:
        res = client.post("/_fail_next?mode=before&target=epic&count=2", headers=AUTH)
        assert res.status_code == 204
        assert _post(client, "/rest/api/3/issue", _epic(), "k1").status_code == 503
        assert _post(client, "/rest/api/3/issue", _epic(), "k1").status_code == 503
        assert _post(client, "/rest/api/3/issue", _epic(), "k1").status_code == 201
    assert len(store.records) == 1


def test_startup_delay_is_honored_only_when_faults_enabled() -> None:
    with _client(MemoryStore(), faults=False, startup_delay_s=10.0) as client:
        assert client.get("/healthz").status_code == 200
    with _client(MemoryStore(), faults=True, startup_delay_s=10.0) as client:
        res = client.get("/healthz")
        assert res.status_code == 503
        assert res.json() == {"status": "starting"}
