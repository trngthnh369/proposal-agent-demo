"""CRM client: one deal update webhook per approved proposal version (CC4)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from proposal_agent.integrations.delivery import DeliveryCall, DeliveryError
from proposal_agent.integrations.http import RetryPolicy, Sleep, post_json

DEAL_PATH = "/webhooks/deal"
STAGE_APPROVED = "proposal_approved"


class CrmClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        auth_header: str,
        policy: RetryPolicy,
        sleep: Sleep | None = None,
    ) -> None:
        self._http = http
        self._auth_header = auth_header
        self._policy = policy
        self._sleep = sleep or asyncio.sleep

    async def update_deal(self, call: DeliveryCall) -> str:
        """Send (or replay) the deal update and return the deal's external id."""
        answer = await post_json(
            self._http,
            DEAL_PATH,
            deal_body(call),
            headers={"Authorization": self._auth_header, "Idempotency-Key": call.idempotency_key},
            policy=self._policy,
            sleep=self._sleep,
        )
        deal_id = answer.get("id")
        if not isinstance(deal_id, str) or not deal_id:
            raise DeliveryError(f"POST {DEAL_PATH} answered without a deal id")
        return deal_id


def deal_body(call: DeliveryCall) -> dict[str, Any]:
    payload = call.payload
    body: dict[str, Any] = {
        "run_id": call.run_id,
        "proposal_id": call.proposal_id,
        "version": call.version,
        "stage": STAGE_APPROVED,
        "total_hours": str(payload["total_hours"]),
        "total_usd": str(payload["total_usd"]),
    }
    if payload.get("epic_key"):
        body["epic_key"] = {"key": str(payload["epic_key"])}
    return body
