"""The native drafter: one structured LLM call per attempt through the provider protocol."""

from __future__ import annotations

from proposal_agent.domain.llm_dto import LLM_PROPOSAL_SCHEMA
from proposal_agent.graph.drafters import DraftOutput, DraftRequest
from proposal_agent.graph.state import NODE_DRAFT
from proposal_agent.llm.prompts import build_draft_messages
from proposal_agent.llm.provider import CallContext, DraftInputs, LLMProvider


class NativeDrafter:
    def __init__(self, provider: LLMProvider, *, max_tokens: int) -> None:
        self._provider = provider
        self._max_tokens = max_tokens

    async def draft(self, request: DraftRequest) -> DraftOutput:
        messages = build_draft_messages(
            brief=request.brief,
            intake=request.intake,
            retrieved=request.retrieved,
            hours_ranges=request.hours_ranges,
            previous_errors=request.previous_errors,
        )
        ctx = CallContext(
            node=NODE_DRAFT,
            run_id=request.run_id,
            attempt=request.attempt,
            fault=request.fault,
            draft_inputs=DraftInputs(
                intake=request.intake,
                retrieved=request.retrieved,
                hours_ranges=request.hours_ranges,
            ),
        )
        result = await self._provider.generate_structured(
            LLM_PROPOSAL_SCHEMA, messages, self._max_tokens, ctx
        )
        return DraftOutput(
            raw_text=result.raw_text, stop_reason=result.stop_reason, llm_call_id=result.call_id
        )
