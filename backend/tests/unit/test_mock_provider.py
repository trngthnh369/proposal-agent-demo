"""Mock provider faults and simulated usage."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from proposal_agent.domain.catalog import BASELINE_LABEL, CatalogBaselineEstimates
from proposal_agent.domain.llm_dto import parse_llm_proposal
from proposal_agent.domain.schemas import (
    Capability,
    Category,
    Fault,
    HoursRange,
    IntakeResult,
    RetrievedLineItem,
)
from proposal_agent.llm.mock_provider import MockProvider
from proposal_agent.llm.provider import CallContext, DraftInputs, Message

IN_SCOPE = IntakeResult(requested_capabilities=(Capability.THEME_BUILD,))


def _ctx(
    fault: Fault | None,
    attempt: int,
    hours_ranges: dict[Category, HoursRange],
    retrieved: list[RetrievedLineItem],
) -> CallContext:
    return CallContext(
        node="draft",
        attempt=attempt,
        fault=fault,
        draft_inputs=DraftInputs(
            intake=IN_SCOPE, retrieved=tuple(retrieved), hours_ranges=hours_ranges
        ),
    )


async def _draft(ctx: CallContext) -> str:
    result = await MockProvider().generate_structured(
        dict, [Message(role="user", content="x" * 40)], 100, ctx
    )
    assert result.usage.response_model == "mock-composer" and result.usage.input_tokens == 10
    return result.raw_text


@pytest.mark.parametrize("attempt", [1, 2, 3])
async def test_invalid_json_always_fails_every_attempt(
    attempt: int, hours_ranges: dict[Category, HoursRange], retrieved: list[RetrievedLineItem]
) -> None:
    text = await _draft(_ctx(Fault.INVALID_JSON_ALWAYS, attempt, hours_ranges, retrieved))
    with pytest.raises(ValidationError):
        parse_llm_proposal(text)


async def test_invalid_json_first_recovers_on_attempt_two(
    hours_ranges: dict[Category, HoursRange], retrieved: list[RetrievedLineItem]
) -> None:
    with pytest.raises(ValidationError):
        parse_llm_proposal(await _draft(_ctx(Fault.INVALID_JSON_FIRST, 1, hours_ranges, retrieved)))
    assert parse_llm_proposal(
        await _draft(_ctx(Fault.INVALID_JSON_FIRST, 2, hours_ranges, retrieved))
    ).scope_items


async def test_empty_draft_is_valid_but_empty_for_an_in_scope_brief(
    hours_ranges: dict[Category, HoursRange], retrieved: list[RetrievedLineItem]
) -> None:
    proposal = parse_llm_proposal(await _draft(_ctx(Fault.EMPTY_DRAFT, 1, hours_ranges, retrieved)))
    assert proposal.scope_items == () and proposal.line_items == ()
    assert proposal.stated_totals is not None and proposal.stated_totals.total_usd == Decimal(0)


async def test_hours_fault_without_bands_raises_the_composer_error(
    retrieved: list[RetrievedLineItem],
) -> None:
    with pytest.raises(ValueError, match="needs a library hour band"):
        await _draft(_ctx(Fault.HOURS_OUT_OF_RANGE, 1, {}, retrieved))


async def test_drafting_needs_structured_inputs() -> None:
    with pytest.raises(ValueError, match="draft_inputs"):
        await MockProvider().generate_structured(dict, [], 1, CallContext(node="draft"))


def test_catalog_baseline_lines_are_labelled_and_deduplicated() -> None:
    lines = CatalogBaselineEstimates().lines_for([Capability.QA, Capability.QA])
    assert [line.description for line in lines] == [
        f"Functional and regression testing {BASELINE_LABEL}",
        f"User acceptance testing support {BASELINE_LABEL}",
    ]
    assert {line.source_proposal_id for line in lines} == {"catalog_baseline"}
    assert sum(line.hours for line in lines) == Decimal("60.00")
