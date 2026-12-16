"""One retrying JSON POST for the delivery clients (CC4).

Retried: HTTP 5xx and `httpx.TransportError` (connection refused or lost, timeouts), with a
capped exponential backoff. Every retry resends the same body and the same `Idempotency-Key`,
so a write that committed before its response was lost is answered from the stored entry.
Not retried: any other non-2xx answer (401, 422 key reuse, ...), which raises `DeliveryError`
at once. Giving up after the last attempt raises `DeliveryError` too; the run then ends
`delivery_failed`, retryable with the same keys.

Error messages carry the path, status code or exception class only, never response bodies.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from proposal_agent.integrations.delivery import DeliveryError

logger = logging.getLogger(__name__)

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    backoff_s: float = 0.25
    backoff_max_s: float = 2.0

    def delay(self, attempt: int) -> float:
        """Pause after failed attempt `attempt` (1-based): backoff * 2^(attempt-1), capped."""
        return float(min(self.backoff_max_s, self.backoff_s * 2 ** (attempt - 1)))


async def post_json(
    client: httpx.AsyncClient,
    path: str,
    body: Mapping[str, Any],
    *,
    headers: Mapping[str, str],
    policy: RetryPolicy,
    sleep: Sleep = asyncio.sleep,
) -> dict[str, Any]:
    """POST `body` to `path` on the client's fixed base URL; return the JSON object answer."""
    last_failure = "no attempt made"
    for attempt in range(1, policy.max_attempts + 1):
        try:
            response = await client.post(path, json=dict(body), headers=dict(headers))
        except httpx.TransportError as exc:
            last_failure = type(exc).__name__
        else:
            if response.is_success:
                return _json_object(path, response)
            if response.status_code < 500:
                raise DeliveryError(f"POST {path} refused with HTTP {response.status_code}")
            last_failure = f"HTTP {response.status_code}"
        logger.warning("POST %s attempt %d failed: %s", path, attempt, last_failure)
        if attempt < policy.max_attempts:
            await sleep(policy.delay(attempt))
    raise DeliveryError(f"POST {path} failed after {policy.max_attempts} attempts ({last_failure})")


def _json_object(path: str, response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise DeliveryError(f"POST {path} answered with a body that is not JSON") from exc
    if not isinstance(data, dict):
        raise DeliveryError(f"POST {path} answered with a JSON value that is not an object")
    return data
