"""Jira-like client: the epic, then one task per scope item under it (CC4).

Bodies follow the Jira REST v3 create-issue shape (`fields`, plus an entity property that
names the run, proposal version and item), mapped from the `DeliveryCall` payload, which is
rebuilt from the persisted approved version on every attempt.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import httpx

from proposal_agent.integrations.delivery import DeliveryCall, DeliveryError
from proposal_agent.integrations.http import RetryPolicy, Sleep, post_json

ISSUE_PATH = "/rest/api/3/issue"
MAX_SUMMARY_CHARS = 255
LABEL = "proposal-agent"

IssueType = Literal["Epic", "Task"]


class JiraClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        auth_header: str,
        project_key: str,
        policy: RetryPolicy,
        sleep: Sleep | None = None,
    ) -> None:
        self._http = http
        self._auth_header = auth_header
        self._project_key = project_key
        self._policy = policy
        self._sleep = sleep or asyncio.sleep

    async def create_issue(self, call: DeliveryCall, issue_type: IssueType) -> str:
        """Create (or replay) one issue and return its key, for example `DEMO-12`."""
        body = issue_body(call, issue_type, self._project_key)
        answer = await post_json(
            self._http,
            ISSUE_PATH,
            body,
            headers={"Authorization": self._auth_header, "Idempotency-Key": call.idempotency_key},
            policy=self._policy,
            sleep=self._sleep,
        )
        key = answer.get("key")
        if not isinstance(key, str) or not key:
            raise DeliveryError(f"POST {ISSUE_PATH} answered without an issue key")
        return key


def issue_body(call: DeliveryCall, issue_type: IssueType, project_key: str) -> dict[str, Any]:
    payload = call.payload
    fields: dict[str, Any] = {
        "project": {"key": project_key},
        "issuetype": {"name": issue_type},
        "labels": [LABEL],
    }
    if issue_type == "Epic":
        summary = str(payload["summary"])
        fields["summary"] = _clip(summary)
        fields["description"] = (
            f"{summary}\n\nClient brief (excerpt):\n{payload.get('brief_excerpt', '')}"
        )
    else:
        fields["summary"] = _clip(str(payload["title"]))
        fields["description"] = f"{payload['description']}\n\nEstimated hours: {payload['hours']}"
        fields["parent"] = {"key": str(payload["epic_key"])}
    return {
        "fields": fields,
        "properties": [
            {
                "key": "proposal_agent",
                "value": {
                    "run_id": call.run_id,
                    "proposal_id": call.proposal_id,
                    "version": call.version,
                    "item_id": call.item_id,
                },
            }
        ],
    }


def _clip(text: str) -> str:
    return text if len(text) <= MAX_SUMMARY_CHARS else text[: MAX_SUMMARY_CHARS - 3] + "..."
