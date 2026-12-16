"""The delivery seam used by `create_tasks` (CC4); P5 implements it with Jira and CRM clients.

One call per external record: the epic, one issue per scope item, one CRM deal update. Each
call carries its own idempotency key `proposal_id:version:target:item_id`, so a retry after a
partial failure never duplicates a record.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

EPIC_ITEM_ID = "epic"
DEAL_ITEM_ID = "deal"


class DeliveryTarget(StrEnum):
    EPIC = "epic"
    ISSUE = "issue"
    DEAL = "deal"


@dataclass(frozen=True)
class DeliveryCall:
    run_id: str
    target: DeliveryTarget
    item_id: str
    idempotency_key: str
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class TaskRef:
    target: DeliveryTarget
    item_id: str
    external_id: str


class DeliveryError(RuntimeError):
    """A delivery call failed after the client's own retries; the run ends `delivery_failed`."""


class DeliveryClient(Protocol):
    async def create(self, call: DeliveryCall) -> TaskRef: ...


def idempotency_key(proposal_id: str, version: int, target: DeliveryTarget, item_id: str) -> str:
    return f"{proposal_id}:{version}:{target.value}:{item_id}"
