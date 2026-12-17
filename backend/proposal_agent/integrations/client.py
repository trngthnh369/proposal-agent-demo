"""`IntegrationDelivery`: the `DeliveryClient` that `create_tasks` uses (CC4).

Routes each call to Jira (epic, issue) or the CRM (deal). One `httpx.AsyncClient` with a
fixed base URL from `Settings.integrations_base_url` serves both, with redirects off, so a
payload can never choose where a request goes. Write calls carry the service credential.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus

import httpx

from proposal_agent.config import Settings
from proposal_agent.integrations.crm import CrmClient
from proposal_agent.integrations.delivery import DeliveryCall, DeliveryTarget, TaskRef
from proposal_agent.integrations.http import RetryPolicy, Sleep
from proposal_agent.integrations.jira import JiraClient

HEALTHZ_PATH = "/healthz"


class IntegrationDelivery:
    def __init__(self, jira: JiraClient, crm: CrmClient) -> None:
        self._jira = jira
        self._crm = crm

    async def create(self, call: DeliveryCall) -> TaskRef:
        if call.target is DeliveryTarget.EPIC:
            external_id = await self._jira.create_issue(call, "Epic")
        elif call.target is DeliveryTarget.ISSUE:
            external_id = await self._jira.create_issue(call, "Task")
        else:
            external_id = await self._crm.update_deal(call)
        return TaskRef(call.target, call.item_id, external_id)


def build_delivery(
    settings: Settings, http: httpx.AsyncClient, *, sleep: Sleep | None = None
) -> IntegrationDelivery:
    """Clients over an existing HTTP client; refuses to build without the credential."""
    token = settings.mock_service_token
    if token is None or not token.get_secret_value():
        raise ValueError("MOCK_SERVICE_TOKEN must be set to deliver to the integrations")
    auth_header = f"Bearer {token.get_secret_value()}"
    policy = RetryPolicy(
        max_attempts=settings.delivery_max_attempts,
        backoff_s=settings.delivery_backoff_s,
        backoff_max_s=settings.delivery_backoff_max_s,
    )
    return IntegrationDelivery(
        JiraClient(
            http,
            auth_header=auth_header,
            project_key=settings.jira_project_key,
            policy=policy,
            sleep=sleep,
        ),
        CrmClient(http, auth_header=auth_header, policy=policy, sleep=sleep),
    )


@asynccontextmanager
async def integration_http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """The one HTTP client to the configured integrations base URL, redirects off."""
    async with httpx.AsyncClient(
        base_url=settings.integrations_base_url,
        timeout=settings.delivery_timeout_s,
        follow_redirects=False,
    ) as http:
        yield http


@asynccontextmanager
async def open_delivery(settings: Settings) -> AsyncIterator[IntegrationDelivery]:
    """Delivery clients over `integration_http` (the lifespan builds the pair itself)."""
    async with integration_http(settings) as http:
        yield build_delivery(settings, http)


async def delivery_target_ready(http: httpx.AsyncClient) -> bool:
    """True when the integrations service answers its `/healthz` with 200 (CC1 recovery)."""
    try:
        response = await http.get(HEALTHZ_PATH)
    except httpx.HTTPError:
        return False
    return response.status_code == HTTPStatus.OK
