"""HTTP request and response models (P6 API contract); the exported OpenAPI is typed from them."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from proposal_agent.domain.schemas import Fault, GateResult, Proposal, RetrievalMode


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorBody(BaseModel):
    """Every error answer: a stable `error` code plus code-specific fields."""

    model_config = ConfigDict(extra="allow")

    error: str


class SampleView(ApiModel):
    id: str
    title: str
    text: str


class MetaView(ApiModel):
    mode: Literal["mock", "live"]
    embedding_model: str
    embedding_revision: str
    corpus_version: str
    app_version: str
    langsmith_enabled: bool
    # The brief length limits POST /api/runs enforces, so the UI shows the same numbers.
    brief_min_chars: int
    brief_max_chars: int


class RunCreate(ApiModel):
    brief: str
    fault: Fault | None = None


class RunCreated(ApiModel):
    run_id: str


class ProposalView(ApiModel):
    version: int
    proposal: Proposal
    total_hours: Decimal
    total_usd: Decimal
    advisory_override: bool


class SimilarProposal(ApiModel):
    id: str
    title: str
    industry: str
    score: float


class AttemptView(ApiModel):
    attempt: int
    valid: bool
    errors: list[str]


class TaskRefView(ApiModel):
    target: str
    item_id: str
    external_id: str


class RunView(ApiModel):
    run_id: str
    status: str
    current_version: int
    proposal: ProposalView | None
    gate_results: list[GateResult]
    retrieval_mode: RetrievalMode | None
    similar_proposals: list[SimilarProposal]
    attempts: list[AttemptView]
    task_refs: list[TaskRefView]
    delivery_attempt: int
    trace_url: str | None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime


class ReviewAccepted(ApiModel):
    run_id: str
    decision_id: str
    submission_id: str
    decision: Literal["approve", "reject"]
    advisory_override: bool
    version: int
    status: str


class RetryAccepted(ApiModel):
    run_id: str
    status: str
    delivery_attempt: int


class LedgerCall(ApiModel):
    id: str
    node: str
    kind: str
    provider: str
    requested_model: str
    response_model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cache_tokens: int | None
    cost_usd: Decimal | None
    simulated: bool
    latency_ms: int | None
    attempt: int
    status: str
    created_at: datetime


class NodeTotal(ApiModel):
    node: str
    group: Literal["llm", "embedding"]
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None
    latency_ms: int


class LedgerView(ApiModel):
    run_id: str
    llm_calls: list[LedgerCall]
    embedding_calls: list[LedgerCall]
    node_totals: list[NodeTotal]
