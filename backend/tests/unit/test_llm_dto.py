from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from proposal_agent.domain.llm_dto import (
    LLM_PROPOSAL_SCHEMA,
    LineItemDto,
    ProposalDto,
    ScopeItemDto,
    TotalsDto,
    parse_llm_proposal,
    to_dto,
)
from proposal_agent.domain.schemas import LineItem, Proposal, ScopeItem, Totals

# Keywords a provider may drop or reject (ADR-005); the DTO schema must use none of them.
CONSTRAINT_KEYWORDS = {
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "pattern",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "default",
    "format",
}


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _output(**overrides: Any) -> dict[str, Any]:
    return {
        "summary": "Draft",
        "scope_items": [{"id": "S1", "title": "QA", "description": "Testing"}],
        "line_items": [
            {
                "id": "L1",
                "scope_item_id": "S1",
                "category": "qa",
                "description": "Regression testing",
                "hours": 10.125,
                "rate": 99.995,
            }
        ],
        "assumptions": [],
        "risks": [],
        "exclusions": [],
        "stated_totals": {"total_hours": 10.13, "total_usd": 1013.0},
    } | overrides


@pytest.mark.parametrize(
    ("dto", "domain"),
    [
        (ProposalDto, Proposal),
        (ScopeItemDto, ScopeItem),
        (LineItemDto, LineItem),
        (TotalsDto, Totals),
    ],
)
def test_dto_field_names_mirror_the_domain(dto: type[BaseModel], domain: type[BaseModel]) -> None:
    assert list(dto.model_fields) == list(domain.model_fields)


def test_llm_schema_is_plain_every_field_required_and_closed() -> None:
    schema = LLM_PROPOSAL_SCHEMA.model_json_schema()
    for node in _walk(schema):
        assert not CONSTRAINT_KEYWORDS & set(node), node
        assert "anyOf" not in node and "oneOf" not in node, node
        if node.get("type") == "object":
            assert set(node["required"]) == set(node["properties"])
            assert node["additionalProperties"] is False
    line = schema["$defs"]["LineItemDto"]["properties"]
    assert line["hours"]["type"] == line["rate"]["type"] == "number"


def test_parse_converts_floats_to_rounded_decimals() -> None:
    proposal = parse_llm_proposal(ProposalDto.model_validate(_output()).model_dump_json())
    line = proposal.line_items[0]
    assert (line.hours, line.rate) == (Decimal("10.13"), Decimal("100.00"))
    assert proposal.stated_totals is not None
    assert proposal.stated_totals.total_usd == Decimal("1013.00")


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"summary": "Draft"}',
        ProposalDto.model_validate(_output()).model_dump_json().replace("10.125", "-1"),
        ProposalDto.model_validate(_output()).model_dump_json().replace('"L1"', '"L:1"'),
    ],
    ids=["not-json", "missing-fields", "negative-hours", "colon-id"],
)
def test_bad_model_output_raises_a_validation_error(raw: str) -> None:
    with pytest.raises(ValidationError):
        parse_llm_proposal(raw)


def test_dto_round_trip_preserves_the_domain_proposal() -> None:
    proposal = parse_llm_proposal(ProposalDto.model_validate(_output()).model_dump_json())
    assert parse_llm_proposal(to_dto(proposal).model_dump_json()) == proposal


def test_to_dto_needs_stated_totals() -> None:
    proposal = parse_llm_proposal(ProposalDto.model_validate(_output()).model_dump_json())
    with pytest.raises(ValueError, match="state its totals"):
        to_dto(proposal.model_copy(update={"stated_totals": None}))
