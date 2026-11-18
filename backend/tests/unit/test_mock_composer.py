from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError
from support.data_files import EVAL_BRIEFS, SAMPLE_BRIEFS

from proposal_agent.domain.catalog import BASELINE_LABEL
from proposal_agent.domain.gates import GateContext, advisory_flags, blocking_failures, run_gates
from proposal_agent.domain.intake_rules import extract_intake
from proposal_agent.domain.llm_dto import parse_llm_proposal
from proposal_agent.domain.schemas import (
    Capability,
    Category,
    Fault,
    GateName,
    HoursRange,
    IntakeResult,
    Proposal,
    RetrievedLineItem,
    SampleBrief,
)
from proposal_agent.llm.mock_composer import compose

Ranges = dict[Category, HoursRange]


def _draft(
    brief: SampleBrief,
    retrieved: list[RetrievedLineItem],
    ranges: Ranges,
    fault: Fault | None = None,
    attempt: int = 1,
) -> tuple[Proposal, IntakeResult]:
    intake = extract_intake(brief.text)
    return parse_llm_proposal(
        compose(intake, retrieved, ranges, fault=fault, attempt=attempt)
    ), intake


def _gates(proposal: Proposal, intake: IntakeResult, ranges: Ranges) -> GateContext:
    return GateContext(intake=intake, hours_ranges=ranges, is_draft=True)


@pytest.mark.parametrize("brief", SAMPLE_BRIEFS, ids=lambda b: b.id)
@pytest.mark.parametrize("retrieval", ["library", "zero-hit", "far-out-of-band"])
def test_sample_briefs_draft_with_no_flags(
    brief: SampleBrief,
    retrieval: str,
    retrieved: list[RetrievedLineItem],
    hours_ranges: Ranges,
) -> None:
    items = {
        "library": retrieved,
        "zero-hit": [],
        # Whatever P3 retrieves, the clamp keeps hours inside the band.
        "far-out-of-band": [
            i.model_copy(update={"hours": Decimal(4000) if n % 2 else Decimal(0)})
            for n, i in enumerate(retrieved)
        ],
    }[retrieval]
    proposal, intake = _draft(brief, items, hours_ranges)
    results = run_gates(proposal, _gates(proposal, intake, hours_ranges))
    assert blocking_failures(results) == ()
    assert advisory_flags(results) == ()


def test_composer_is_deterministic(
    retrieved: list[RetrievedLineItem], hours_ranges: Ranges
) -> None:
    intake = extract_intake(SAMPLE_BRIEFS[0].text)
    first = compose(intake, retrieved, hours_ranges)
    assert compose(intake, list(reversed(retrieved)), dict(hours_ranges)) == first


def test_zero_hit_composition_uses_labelled_catalog_baselines(hours_ranges: Ranges) -> None:
    proposal, intake = _draft(SAMPLE_BRIEFS[0], [], hours_ranges)
    assert proposal.line_items
    assert all(line.description.endswith(BASELINE_LABEL) for line in proposal.line_items)
    titles = [s.title for s in proposal.scope_items]
    assert titles[-2:] == ["Quality assurance", "Project management"]
    assert len(titles) == len(intake.requested_capabilities) + 2


def test_retrieved_items_are_used_best_score_first(hours_ranges: Ranges) -> None:
    def item(score: float, description: str) -> RetrievedLineItem:
        return RetrievedLineItem(
            source_proposal_id="L001",
            capability=Capability.CRM_INTEGRATION,
            category=Category.INTEGRATION,
            description=description,
            hours=Decimal(50),
            rate=Decimal(150),
            score=score,
        )

    intake = IntakeResult(requested_capabilities=(Capability.CRM_INTEGRATION,))
    retrieved = [item(0.2, "Low score sync"), item(0.9, "High score sync")]
    proposal = parse_llm_proposal(compose(intake, retrieved, hours_ranges))
    crm_lines = [li for li in proposal.line_items if li.scope_item_id == "S1"]
    assert [li.description for li in crm_lines] == ["High score sync"]  # one template line


def test_invalid_json_first_fails_validation_only_on_attempt_one(
    retrieved: list[RetrievedLineItem], hours_ranges: Ranges
) -> None:
    intake = extract_intake(SAMPLE_BRIEFS[0].text)
    with pytest.raises(ValidationError):
        parse_llm_proposal(compose(intake, retrieved, hours_ranges, fault=Fault.INVALID_JSON_FIRST))
    second = compose(intake, retrieved, hours_ranges, fault=Fault.INVALID_JSON_FIRST, attempt=2)
    assert second == compose(intake, retrieved, hours_ranges)


@pytest.mark.parametrize("brief", SAMPLE_BRIEFS, ids=lambda b: b.id)
def test_hours_out_of_range_guarantees_one_advisory_flag(
    brief: SampleBrief, retrieved: list[RetrievedLineItem], hours_ranges: Ranges
) -> None:
    proposal, intake = _draft(brief, retrieved, hours_ranges, fault=Fault.HOURS_OUT_OF_RANGE)
    results = run_gates(proposal, _gates(proposal, intake, hours_ranges))
    (flag,) = advisory_flags(results)
    assert flag.gate is GateName.HOURS_IN_LIBRARY_RANGE
    assert len([d for d in flag.details if "outside" in d]) == 1
    assert blocking_failures(results) == ()  # stated totals still match the pushed hours


def test_hours_out_of_range_without_any_band_fails_loudly() -> None:
    intake = IntakeResult(requested_capabilities=(Capability.PLATFORM_SETUP,))
    with pytest.raises(ValueError, match="needs a library hour band"):
        compose(intake, [], {}, fault=Fault.HOURS_OUT_OF_RANGE)


def test_hours_out_of_range_on_an_empty_draft_changes_nothing() -> None:
    assert compose(IntakeResult(), [], {}, fault=Fault.HOURS_OUT_OF_RANGE) == compose(
        IntakeResult(), [], {}
    )


def test_out_of_scope_only_brief_gives_an_empty_proposal_blocked_at_review(
    retrieved: list[RetrievedLineItem], hours_ranges: Ranges
) -> None:
    (brief,) = [b for b in EVAL_BRIEFS if b.id == "eval-04"]
    proposal, intake = _draft(brief, retrieved, hours_ranges)
    assert proposal.scope_items == proposal.line_items == ()
    assert "native mobile apps, product photography" in proposal.summary
    results = run_gates(proposal, _gates(proposal, intake, hours_ranges))
    assert [r.gate for r in blocking_failures(results)] == [GateName.HAS_SCOPE_ITEMS]
    assert [r.gate for r in advisory_flags(results)] == [GateName.OUT_OF_SCOPE_REQUESTS]


def test_out_of_scope_asks_become_exclusions(
    retrieved: list[RetrievedLineItem], hours_ranges: Ranges
) -> None:
    (brief,) = [b for b in EVAL_BRIEFS if b.id == "eval-02"]
    proposal, _ = _draft(brief, retrieved, hours_ranges)
    assert proposal.exclusions[0] == "Not offered: paid ads management."
