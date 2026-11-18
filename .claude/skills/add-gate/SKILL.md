---
name: add-gate
description: Add a quality gate to the proposal agent - a pure check over a Proposal with a blocking or advisory tier, a UI label and unit tests. Use when a new rule must hold before a proposal is approved (for example "flag line items with zero hours", "block a quote above a budget").
---

# Add a gate

Gates live in `backend/proposal_agent/domain/gates.py`.
Each gate is a pure function: no I/O, no clock, no randomness, so it is safe to re-run on resume.

## 1. Pick the tier

- **blocking**: the proposal is wrong and the reviewer must fix it with an edit before approval (totals do not add up, a line item points nowhere).
- **advisory**: the proposal may be fine, but a human should look; approval needs `advisory_override` (CC2).

If a reviewer could reasonably approve over it, it is advisory.

## 2. Write the check

```python
def zero_hour_lines(proposal: Proposal, ctx: GateContext) -> Outcome:
    problems = tuple(
        f"Line item {item.id} has zero hours."
        for item in proposal.line_items
        if item.hours == 0
    )
    return not problems, problems
```

- Return `(passed, details)`; details are full sentences a salesperson can read, naming item IDs.
- Read inputs only from `proposal` and `ctx` (`intake`, `hours_ranges`, `is_draft`). A gate that needs a new input adds a field to `GateContext` and every caller passes it.
- Use `compute_totals()` from `domain/totals.py` for any money; never re-sum amounts.
- A rule about the draft only (like `totals_consistent`) returns a passing "Not applicable" detail when `ctx.is_draft` is False.

## 3. Register it

1. Add a member to `GateName` in `domain/schemas.py`.
2. Append a `Gate(name, tier, label, check)` to `GATES`, keeping blocking gates before advisory ones.
   The `label` is the text the UI shows; the API sends it with every `GateResult`, so no frontend change is needed.

## 4. Test it

In `backend/tests/unit/test_gates.py`, add one test per path: pass, each fail detail, and any not-applicable case.
Build failing inputs through normal validation (`Proposal.model_validate`), never `model_construct`: if the model rejects the input, the gate can never see it and the rule belongs in the model instead.

Then run:

```bash
cd backend && uv run pytest -q tests/unit && uv run ruff check . && uv run mypy
```

`test_sample_briefs_draft_with_no_flags` in `test_mock_composer.py` must stay green: a new gate that flags clean sample drafts means either the gate or the mock composer is wrong.
