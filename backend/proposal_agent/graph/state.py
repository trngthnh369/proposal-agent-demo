"""Typed graph state. Values are JSON-safe (dicts, lists, strings, numbers) on purpose.

The checkpointer serialises state; domain objects are dumped with `model_dump(mode="json")`
and rebuilt with `model_validate` inside nodes, so a checkpoint never depends on pickling or
on the serializer's handling of Pydantic or Decimal types.

Two attempt counters exist and must not be mixed: `attempts` is the validate attempt (1-3,
drives retries and the mock faults); the ledger's attempt column is call identity only.
`retrieval_reason` is never stored: it can carry raw driver text (P3 security note).
"""

from __future__ import annotations

from typing import Any, TypedDict

NODE_INTAKE = "intake"
NODE_RETRIEVE = "retrieve"
NODE_DRAFT = "draft"
NODE_VALIDATE = "validate"
NODE_GATES = "gates"
NODE_REVIEW = "review"
NODE_APPLY_EDITS = "apply_edits"
NODE_CREATE_TASKS = "create_tasks"
NODES = (
    NODE_INTAKE,
    NODE_RETRIEVE,
    NODE_DRAFT,
    NODE_VALIDATE,
    NODE_GATES,
    NODE_REVIEW,
    NODE_APPLY_EDITS,
    NODE_CREATE_TASKS,
)
# The review node stays bare (nothing may run before interrupt()), so no barrier there.
BARRIER_NODES = tuple(node for node in NODES if node != NODE_REVIEW)

MAX_DRAFT_ATTEMPTS = 3

# Terminal outcomes recorded in state, so the final checkpoint itself says how the run ended.
OUTCOME_FAILED = "failed"
OUTCOME_REJECTED = "rejected"
OUTCOME_COMPLETED = "completed"


class AttemptResult(TypedDict):
    attempt: int
    valid: bool
    errors: list[str]


class RunState(TypedDict, total=False):
    run_id: str
    brief: str
    fault: str | None
    intake: dict[str, Any]
    retrieved: list[dict[str, Any]]
    # Retrieved parent proposals for the UI: id, title, industry, fused score (P6 GET run).
    similar: list[dict[str, Any]]
    retrieval_mode: str
    hours_ranges: dict[str, dict[str, Any]]
    attempts: int
    raw_output: str
    stop_reason: str
    validation_errors: list[str]
    attempt_results: list[AttemptResult]
    applied_llm_calls: list[str]
    proposal: dict[str, Any]
    version: int
    gate_results: list[dict[str, Any]]
    review_decision_id: str
    decision: str
    edited: bool
    advisory_override: bool
    task_refs: list[dict[str, Any]]
    outcome: str
    failure_reason: str
