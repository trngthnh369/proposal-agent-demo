"""Spike 5: how each SDK sends a strict JSON schema, and whether the domain model can be it.

Offline tests inspect the schema each SDK would send. Live tests make one real call per
provider and skip with a message when the key is not configured.
"""

from __future__ import annotations

import json
import os
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest
import httpx
import httpx2
from pydantic import BaseModel, ValidationError

from conftest import require_env
from stub_schema import Proposal, ProposalDraft

ANTHROPIC_MODEL = os.environ.get("SPIKE_ANTHROPIC_MODEL", "claude-sonnet-5-5")
OPENAI_MODEL = os.environ.get("SPIKE_OPENAI_MODEL", "gpt-6-luna")  # ADR-005, OpenAI model choice
BRIEF = (
    "Synthetic client brief: a mid-size apparel store wants to move its catalog of 4,000 "
    "products to a new e-commerce platform, add a loyalty program and keep its ERP sync."
)
CENT = Decimal("0.01")
# Offline tests never reach a provider; the SDK constructors just need a non-empty key.
OFFLINE_KEY = "-".join(["offline", "placeholder"])


def _walk(schema: Any):
    if isinstance(schema, dict):
        yield schema
        for value in schema.values():
            yield from _walk(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _walk(value)


_CAPTURED_ERROR = {"type": "error", "error": {"type": "invalid_request_error", "message": "captured"}}


def _capturing_client(http: Any, sink: list[dict[str, Any]]) -> Any:
    """An HTTP client that records each request body and answers 400, so no call leaves.

    `http` is the transport package the SDK expects: anthropic 2.x uses `httpx2`, openai `httpx`.
    """

    def handler(request: Any) -> Any:
        sink.append(json.loads(request.content))
        return http.Response(400, json=_CAPTURED_ERROR)

    return http.AsyncClient(transport=http.MockTransport(handler))


async def _anthropic_wire_schema(model: type[BaseModel]) -> dict[str, Any]:
    from anthropic import AsyncAnthropic, BadRequestError

    sink: list[dict[str, Any]] = []
    client = AsyncAnthropic(
        api_key=OFFLINE_KEY, http_client=_capturing_client(httpx2, sink), max_retries=0
    )
    with pytest.raises(BadRequestError):
        await client.messages.parse(
            model=ANTHROPIC_MODEL, max_tokens=256, output_format=model, messages=_messages()
        )
    fmt = sink[0]["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    return fmt["schema"]


async def _openai_wire_schema(model: type[BaseModel]) -> dict[str, Any]:
    from openai import AsyncOpenAI, BadRequestError

    sink: list[dict[str, Any]] = []
    client = AsyncOpenAI(
        api_key=OFFLINE_KEY, http_client=_capturing_client(httpx, sink), max_retries=0
    )
    with pytest.raises(BadRequestError):
        await client.chat.completions.parse(
            model=OPENAI_MODEL, messages=_messages(), response_format=model
        )
    fmt = sink[0]["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    return fmt["json_schema"]["schema"]


def _line_item_props(schema: dict[str, Any]) -> dict[str, Any]:
    return schema["$defs"]["LineItem"]["properties"]


async def test_decimal_money_becomes_a_number_or_string_union_on_the_wire() -> None:
    for schema in (await _anthropic_wire_schema(Proposal), await _openai_wire_schema(Proposal)):
        rate = _line_item_props(schema)["rate_usd"]
        assert sorted(v["type"] for v in rate["anyOf"]) == ["number", "string"]


async def test_anthropic_sends_bounds_and_patterns_as_descriptions_only() -> None:
    schema = await _anthropic_wire_schema(Proposal)
    hours = _line_item_props(schema)["hours"]
    scope_id = schema["$defs"]["ScopeItem"]["properties"]["id"]

    assert "minimum" not in hours and "maximum" not in hours
    assert "minimum: 0" in hours["description"]
    assert "pattern" not in scope_id and "pattern:" in scope_id["description"]
    assert schema["properties"]["scope_items"]["minItems"] == 1  # 0 and 1 are kept
    assert "minItems" not in schema["properties"]["line_items"]  # 2 is not
    assert all(s.get("additionalProperties") is False for s in _walk(schema) if s.get("type") == "object")


async def test_openai_strict_schema_requires_every_field_and_keeps_bounds() -> None:
    schema = await _openai_wire_schema(Proposal)

    assert set(schema["required"]) == set(schema["properties"])
    assert schema["properties"]["notes"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert _line_item_props(schema)["hours"]["maximum"] == 1000
    assert schema["$defs"]["ScopeItem"]["properties"]["id"]["pattern"] == "^S[0-9]+$"
    assert all(s.get("additionalProperties") is False for s in _walk(schema) if s.get("type") == "object")


async def test_dto_schema_has_single_types_only_on_the_wire() -> None:
    for schema in (await _anthropic_wire_schema(ProposalDraft), await _openai_wire_schema(ProposalDraft)):
        props = schema["$defs"]["LineItemDraft"]["properties"]
        assert props["rate_usd"]["type"] == "number"
        assert props["hours"]["type"] == "number"


def _to_domain(draft: ProposalDraft) -> Proposal:
    """DTO -> domain: money to Decimal half-up, then the domain model enforces the bounds."""
    data = draft.model_dump()
    for item in data["line_items"]:
        item["rate_usd"] = Decimal(str(item["rate_usd"])).quantize(CENT, rounding=ROUND_HALF_UP)
    data["total_usd"] = Decimal(str(data["total_usd"])).quantize(CENT, rounding=ROUND_HALF_UP)
    return Proposal.model_validate(data)


def _draft(hours: float, rate: float) -> ProposalDraft:
    return ProposalDraft.model_validate({
        "title": "Replatform",
        "scope_items": [{"id": "S1", "title": "Catalog migration", "category": "data_migration"}],
        "line_items": [
            {"scope_item_id": "S1", "description": "Import", "hours": hours, "rate_usd": rate},
            {"scope_item_id": "S1", "description": "QA", "hours": 4, "rate_usd": rate},
        ],
        "assumptions": ["Synthetic data"],
        "notes": None,
        "total_usd": 0,
    })


def test_dto_to_domain_rounds_money_half_up() -> None:
    proposal = _to_domain(_draft(hours=10, rate=95.125))
    assert proposal.line_items[0].rate_usd == Decimal("95.13")


def test_domain_validation_catches_what_the_provider_does_not_enforce() -> None:
    with pytest.raises(ValidationError) as excinfo:
        _to_domain(_draft(hours=5000, rate=95))

    (error,) = excinfo.value.errors()
    assert error["loc"] == ("line_items", 0, "hours")
    assert error["type"] == "less_than_equal"


def _messages() -> list[dict[str, str]]:
    return [{"role": "user", "content": f"Draft a short proposal for this brief.\n\n<brief>{BRIEF}</brief>"}]


@pytest.mark.live
async def test_live_anthropic_structured_output() -> None:
    require_env("ANTHROPIC_API_KEY")
    from anthropic import AsyncAnthropic

    client = AsyncAnthropic()
    response = await client.messages.parse(
        model=ANTHROPIC_MODEL,
        max_tokens=4096,
        output_config={"effort": "low"},
        output_format=ProposalDraft,
        messages=_messages(),
    )

    assert response.stop_reason == "end_turn"
    assert response.parsed_output is not None
    assert response.parsed_output.line_items
    print(json.dumps({"model": response.model, "usage": response.usage.model_dump()}))


@pytest.mark.live
async def test_live_openai_structured_output() -> None:
    require_env("OPENAI_API_KEY")
    from openai import AsyncOpenAI

    client = AsyncOpenAI()
    completion = await client.chat.completions.parse(
        model=OPENAI_MODEL,
        messages=_messages(),
        response_format=ProposalDraft,
    )

    message = completion.choices[0].message
    assert message.refusal is None
    assert message.parsed is not None and message.parsed.line_items
    print(json.dumps({"model": completion.model, "usage": completion.usage.model_dump() if completion.usage else None}))


@pytest.mark.live
async def test_live_openai_accepts_the_domain_schema_bounds() -> None:
    """Records whether OpenAI's server accepts numeric bounds, patterns and minItems > 1."""
    require_env("OPENAI_API_KEY")
    from openai import AsyncOpenAI

    client = AsyncOpenAI()
    completion = await client.chat.completions.parse(
        model=OPENAI_MODEL, messages=_messages(), response_format=Proposal
    )
    assert completion.choices[0].message.parsed is not None
