"""Jira and CRM delivery clients over a mock transport (P5, CC4): retries, headers, routing."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from proposal_agent.config import Settings
from proposal_agent.integrations.client import build_delivery
from proposal_agent.integrations.delivery import (
    DeliveryCall,
    DeliveryError,
    DeliveryTarget,
    idempotency_key,
)
from proposal_agent.integrations.http import RetryPolicy

BASE = "http://integrations.test"
TOKEN = "unit-credential"  # noqa: S105 - a test value, not a secret


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "integrations_base_url": BASE,
        "mock_service_token": SecretStr(TOKEN),
        "delivery_max_attempts": 3,
        "delivery_backoff_s": 0.5,
        "delivery_backoff_max_s": 0.75,
    }
    return Settings(**(values | overrides))


def _call(target: DeliveryTarget, item_id: str, payload: dict[str, Any]) -> DeliveryCall:
    return DeliveryCall(
        run_id="11111111-2222-3333-4444-555555555555",
        proposal_id="p-1",
        version=2,
        target=target,
        item_id=item_id,
        idempotency_key=idempotency_key("p-1", 2, target, item_id),
        payload=payload,
    )


EPIC = _call(DeliveryTarget.EPIC, "epic", {"summary": "Replatform.", "brief_excerpt": "Brief."})
ISSUE = _call(
    DeliveryTarget.ISSUE,
    "S1",
    {"title": "Setup", "description": "Store setup.", "hours": "12.00", "epic_key": "DEMO-1"},
)
DEAL = _call(
    DeliveryTarget.DEAL,
    "deal",
    {"total_hours": "12.00", "total_usd": "1680.00", "epic_key": "DEMO-1"},
)

Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def body(self, index: int) -> dict[str, Any]:
        return dict(json.loads(self.requests[index].content))


async def _deliver(recorder: Recorder, call: DeliveryCall, **settings: Any) -> str:
    transport = httpx.MockTransport(recorder.handler)
    async with httpx.AsyncClient(base_url=BASE, transport=transport) as http:
        delivery = build_delivery(_settings(**settings), http, sleep=recorder.sleep)
        ref = await delivery.create(call)
    assert ref.target is call.target and ref.item_id == call.item_id
    return ref.external_id


def _issue_answer(key: str = "DEMO-7") -> httpx.Response:
    return httpx.Response(201, json={"id": "7", "key": key, "self": "/rest/api/3/issue/7"})


async def test_epic_posts_a_jira_body_with_credential_and_key() -> None:
    recorder = Recorder(_issue_answer("DEMO-1"))

    assert await _deliver(recorder, EPIC) == "DEMO-1"

    request = recorder.requests[0]
    assert str(request.url) == f"{BASE}/rest/api/3/issue"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Idempotency-Key"] == "p-1:2:epic:epic"
    fields = recorder.body(0)["fields"]
    assert fields["issuetype"] == {"name": "Epic"} and fields["project"] == {"key": "DEMO"}
    assert "parent" not in fields and "Brief." in fields["description"]
    assert recorder.body(0)["properties"][0]["value"] == {
        "run_id": EPIC.run_id,
        "proposal_id": "p-1",
        "version": 2,
        "item_id": "epic",
    }


async def test_issue_hangs_under_the_epic() -> None:
    recorder = Recorder(_issue_answer())

    assert await _deliver(recorder, ISSUE) == "DEMO-7"

    fields = recorder.body(0)["fields"]
    assert fields["issuetype"] == {"name": "Task"} and fields["parent"] == {"key": "DEMO-1"}
    assert fields["summary"] == "Setup" and "12.00" in fields["description"]


async def test_deal_goes_to_the_crm_webhook() -> None:
    recorder = Recorder(httpx.Response(200, json={"id": "DEAL-3", "status": "updated"}))

    assert await _deliver(recorder, DEAL) == "DEAL-3"

    assert str(recorder.requests[0].url) == f"{BASE}/webhooks/deal"
    assert recorder.body(0) == {
        "run_id": DEAL.run_id,
        "proposal_id": "p-1",
        "version": 2,
        "stage": "proposal_approved",
        "total_hours": "12.00",
        "total_usd": "1680.00",
        "epic_key": {"key": "DEMO-1"},
    }


async def test_5xx_and_connection_loss_are_retried_with_the_same_key_and_body() -> None:
    recorder = Recorder(
        httpx.Response(503),
        httpx.ConnectError("refused"),
        _issue_answer(),
    )

    assert await _deliver(recorder, ISSUE) == "DEMO-7"

    assert len(recorder.requests) == 3
    assert {r.headers["Idempotency-Key"] for r in recorder.requests} == {"p-1:2:issue:S1"}
    assert {r.content for r in recorder.requests} == {recorder.requests[0].content}
    assert recorder.sleeps == [0.5, 0.75]  # exponential backoff, capped


async def test_giving_up_after_the_last_attempt_raises_delivery_error() -> None:
    recorder = Recorder(httpx.Response(502), httpx.ReadTimeout("slow"), httpx.Response(500))

    with pytest.raises(DeliveryError, match=r"after 3 attempts \(HTTP 500\)"):
        await _deliver(recorder, DEAL)
    assert len(recorder.requests) == 3


@pytest.mark.parametrize("status", [400, 401, 409, 422])
async def test_4xx_is_not_retried(status: int) -> None:
    recorder = Recorder(httpx.Response(status, json={"error": "secret detail"}))

    with pytest.raises(DeliveryError) as raised:
        await _deliver(recorder, EPIC)

    assert len(recorder.requests) == 1 and recorder.sleeps == []
    assert "secret detail" not in str(raised.value)  # response bodies never reach messages


async def test_answers_without_an_id_are_delivery_errors() -> None:
    for answer, call in (
        (httpx.Response(201, json={"id": "1"}), EPIC),
        (httpx.Response(200, json=["DEAL-1"]), DEAL),
        (httpx.Response(200, text="not json"), DEAL),
    ):
        with pytest.raises(DeliveryError):
            await _deliver(Recorder(answer), call)


def test_building_without_the_service_credential_fails_loudly() -> None:
    with pytest.raises(ValueError, match="MOCK_SERVICE_TOKEN"):
        build_delivery(_settings(mock_service_token=None), httpx.AsyncClient())


def test_retry_delay_is_capped() -> None:
    policy = RetryPolicy(max_attempts=5, backoff_s=0.25, backoff_max_s=1.0)
    assert [policy.delay(n) for n in range(1, 5)] == [0.25, 0.5, 1.0, 1.0]
