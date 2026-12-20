"""Offline contract tests for Anthropic, OpenAI, live intake fallback, and LangSmith CC5.

All HTTP fixtures below are clearly synthetic mock-transport payloads built against the pinned
SDK wire formats (`httpx2.MockTransport` for both Anthropic 2.x and OpenAI 3.x; `httpx` for
the LangSmith exporter). No network call leaves the test process. Live smoke tests are marked
`@pytest.mark.live` and skipped unless `RUN_LIVE_TESTS=1` and the matching key is set.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from typing import Any, cast

import httpx
import httpx2
import pytest

from proposal_agent.api.lifespan import build_provider
from proposal_agent.config import AppMode, LlmProvider, Settings
from proposal_agent.domain.llm_dto import IntakeDto, ProposalDto
from proposal_agent.graph.build import GraphDeps, _Nodes
from proposal_agent.llm.anthropic_provider import AnthropicProvider
from proposal_agent.llm.mock_provider import MockProvider
from proposal_agent.llm.openai_provider import OpenAIProvider
from proposal_agent.llm.prices import cost_usd
from proposal_agent.llm.prompts import CATALOG_PREFIX, build_draft_messages
from proposal_agent.llm.provider import (
    CallContext,
    Message,
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderUnavailableError,
    StopReason,
    StructuredResult,
    Usage,
)
from proposal_agent.obs.tracing import LangSmithTracer, TraceRecord, build_tracer

OFFLINE_KEY = "-".join(["offline", "placeholder"])
CANARY = "CANARY_BRIEF_SENSITIVE_8821"

SYNTHETIC_PROPOSAL = {
    "summary": "Synthetic replatform quote.",
    "scope_items": [
        {"id": "S1", "title": "Platform setup", "description": "Configure Shopify Plus."}
    ],
    "line_items": [
        {
            "id": "L1",
            "scope_item_id": "S1",
            "category": "setup",
            "description": "Store setup",
            "hours": 40.0,
            "rate": 140.0,
        }
    ],
    "assumptions": ["Synthetic assumption"],
    "risks": [],
    "exclusions": [],
    "stated_totals": {"total_hours": 40.0, "total_usd": 5600.0},
}

SYNTHETIC_INTAKE = {
    "source_platform": "magento",
    "target_platform": "shopify_plus",
    "sku_count": 1200,
    "integrations": ["erp"],
    "seo": False,
    "deadline": None,
    "requested_capabilities": ["platform_setup", "data_migration", "erp_integration"],
    "out_of_scope_requests": [],
}


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "postgres_password": "pw",
        "mock_db_password": "mpw",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


async def test_anthropic_contract_structured_cache_and_errors() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": json.dumps(SYNTHETIC_PROPOSAL)}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 80,
                    "cache_read_input_tokens": 400,
                    "cache_creation_input_tokens": 50,
                },
            },
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    provider = AnthropicProvider(
        api_key=OFFLINE_KEY, model="claude-sonnet-5-5", effort="low", http_client=client
    )
    messages = [
        Message(role="system", content=f"Rules\n{CATALOG_PREFIX}"),
        Message(role="user", content="Draft a proposal."),
    ]
    result = await provider.generate_structured(
        ProposalDto, messages, 2048, CallContext(node="draft")
    )

    wire = captured[0]
    assert wire["max_tokens"] == 2048
    assert wire["fallbacks"] == "default"
    assert wire["output_config"]["effort"] == "low"
    assert wire["output_config"]["format"]["type"] == "json_schema"
    assert wire["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert result.stop_reason is StopReason.END_TURN
    assert result.parsed is not None
    assert result.usage.cache_read_tokens == 400
    assert result.usage.cache_write_tokens == 50
    assert result.usage.input_tokens == 120
    assert result.usage.output_tokens == 80

    # Refusal and max_tokens map cleanly to StopReason.
    for stop_value, expected in (
        ("refusal", StopReason.REFUSAL),
        ("max_tokens", StopReason.MAX_TOKENS),
    ):

        def stop_handler(request: httpx2.Request, sv: str = stop_value) -> httpx2.Response:
            return httpx2.Response(
                200,
                json={
                    "id": "msg_stop",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": ""}],
                    "stop_reason": sv,
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            )

        p2 = AnthropicProvider(
            api_key=OFFLINE_KEY,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(stop_handler)),
            max_retries=0,
        )
        r2 = await p2.generate_structured(ProposalDto, messages, 256, CallContext(node="draft"))
        assert r2.stop_reason is expected
        assert r2.parsed is None

    # Error mapping (401, 429, 500) never leaks keys.
    for status, exc_cls in (
        (401, ProviderAuthError),
        (429, ProviderRateLimitError),
        (500, ProviderUnavailableError),
    ):

        def err_handler(request: httpx2.Request, st: int = status) -> httpx2.Response:
            return httpx2.Response(
                st, json={"type": "error", "error": {"type": "api_error", "message": "synthetic"}}
            )

        pe = AnthropicProvider(
            api_key=OFFLINE_KEY,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(err_handler)),
            max_retries=0,
        )
        with pytest.raises(exc_cls) as info:
            await pe.generate_text(
                [Message(role="user", content="hi")], [], 64, CallContext("draft")
            )
        assert OFFLINE_KEY not in str(info.value)


async def test_openai_contract_structured_cached_usage_and_errors() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl_synthetic",
                "object": "chat.completion",
                "created": 1766200000,
                "model": "gpt-6-luna",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(SYNTHETIC_PROPOSAL),
                            "refusal": None,
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 200,
                    "total_tokens": 1200,
                    "prompt_tokens_details": {"cached_tokens": 400},
                },
            },
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    provider = OpenAIProvider(api_key=OFFLINE_KEY, model="gpt-6-luna", http_client=client)
    result = await provider.generate_structured(
        ProposalDto,
        [Message(role="user", content="Draft a proposal.")],
        2048,
        CallContext(node="draft"),
    )

    wire = captured[0]
    assert wire["max_completion_tokens"] == 2048
    assert wire["response_format"]["type"] == "json_schema"
    assert wire["response_format"]["json_schema"]["strict"] is True
    assert result.stop_reason is StopReason.END_TURN
    # OpenAI includes cached_tokens inside prompt_tokens; adapter subtracts to avoid double count.
    assert result.usage.input_tokens == 600
    assert result.usage.cache_read_tokens == 400
    assert result.usage.output_tokens == 200
    # gpt-6-luna: $0.10/M input, $0.50/M output, $0.10/M cache_read => total 1000*0.10 + 200*0.50.
    assert cost_usd(result.usage) == Decimal("0.000200")

    def refusal_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl_ref",
                "object": "chat.completion",
                "created": 1766200000,
                "model": "gpt-6-luna",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": None, "refusal": "declined"},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    p_ref = OpenAIProvider(
        api_key=OFFLINE_KEY,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(refusal_handler)),
        max_retries=0,
    )
    r_ref = await p_ref.generate_structured(
        ProposalDto, [Message(role="user", content="x")], 64, CallContext(node="draft")
    )
    assert r_ref.stop_reason is StopReason.REFUSAL
    assert r_ref.parsed is None


async def test_live_intake_uses_structured_provider_and_falls_back_to_rules() -> None:
    class _OkProvider:
        provider_name = "anthropic"
        requested_model = "claude-sonnet-5-5"
        simulated = False

        async def generate_structured(
            self, schema: Any, messages: Any, max_tokens: int, ctx: CallContext
        ) -> StructuredResult:
            assert schema is IntakeDto
            return StructuredResult(
                raw_text=json.dumps(SYNTHETIC_INTAKE),
                stop_reason=StopReason.END_TURN,
                usage=Usage("claude-sonnet-5-5", 10, 10),
            )

        async def generate_text(self, messages: Any, stop: Any, max_tokens: int, ctx: Any) -> Any:
            raise NotImplementedError

    class _FailProvider(_OkProvider):
        async def generate_structured(
            self, schema: Any, messages: Any, max_tokens: int, ctx: CallContext
        ) -> StructuredResult:
            raise ProviderUnavailableError("synthetic outage")

    unused = cast(Any, None)
    ok_nodes = _Nodes(
        GraphDeps(
            pool=unused,
            drafter=unused,
            retriever=unused,
            delivery=unused,
            intake_provider=_OkProvider(),
        )
    )
    out = await ok_nodes.intake({"run_id": "r1", "brief": "generic text"})
    assert out["intake"]["target_platform"] == "shopify_plus"
    assert out["intake"]["sku_count"] == 1200

    fail_nodes = _Nodes(
        GraphDeps(
            pool=unused,
            drafter=unused,
            retriever=unused,
            delivery=unused,
            intake_provider=_FailProvider(),
        )
    )
    fallback = await fail_nodes.intake(
        {"run_id": "r2", "brief": "Move our Magento store with 500 SKUs to BigCommerce."}
    )
    assert fallback["intake"]["source_platform"] == "magento"
    assert fallback["intake"]["target_platform"] == "bigcommerce"
    assert fallback["intake"]["sku_count"] == 500


async def test_langsmith_outbound_canary_allowlist_and_mock_no_egress() -> None:
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.content.decode("utf-8"))
        return httpx.Response(202, json={"status": "accepted"})

    # 1. Key alone (tracing flag off) produces zero outbound requests.
    cfg_key_only = _settings(
        app_mode=AppMode.LIVE,
        llm_provider=LlmProvider.ANTHROPIC,
        anthropic_api_key="k",
        langsmith_api_key="ls-k",
        langsmith_tracing=False,
    )
    assert build_tracer(cfg_key_only) is None

    # 2. Live + tracing on + capture_text false: canary ABSENT on success AND error paths.
    tracer_safe = LangSmithTracer(
        api_key="ls-k",
        capture_text=False,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    rec_ok = TraceRecord(
        run_id="run-1",
        mode="live",
        provider="anthropic",
        model="claude-sonnet-5-5",
        node_names=("intake", "retrieve", "draft"),
        timings_ms={"draft": 320},
        token_counts={"input": 100, "output": 50, "cache": 20},
        cost_usd=0.0007,
        status="awaiting_review",
        brief_text=CANARY,
        output_text=f"output with {CANARY}",
    )
    rec_err = TraceRecord(
        run_id="run-2",
        mode="live",
        provider="anthropic",
        model="claude-sonnet-5-5",
        node_names=("intake",),
        timings_ms={"intake": 15},
        token_counts={"input": 0, "output": 0, "cache": 0},
        cost_usd=None,
        status="error",
        error_type="ProviderUnavailableError",
        brief_text=CANARY,
        output_text=CANARY,
    )
    url_ok = await tracer_safe.export_run(rec_ok)
    url_err = await tracer_safe.export_run(rec_err)
    assert url_ok is not None and url_ok.startswith("https://")
    assert url_err is not None and url_err.startswith("https://")
    assert len(captured) == 2
    for body in captured:
        assert CANARY not in body
        parsed = json.loads(body)
        assert set(parsed["extra"]["metadata"]) >= {
            "run_id",
            "node_names",
            "timings_ms",
            "token_counts",
        }

    # 3. With capture_text=True, canary IS intentionally included.
    captured.clear()
    tracer_text = LangSmithTracer(
        api_key="ls-k",
        capture_text=True,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await tracer_text.export_run(rec_ok)
    assert len(captured) == 1 and CANARY in captured[0]

    # 4. Mock mode makes no external call even when every key and flag is present.
    cfg_mock = _settings(
        app_mode=AppMode.MOCK,
        anthropic_api_key="a-key",
        openai_api_key="o-key",
        langsmith_api_key="ls-key",
        langsmith_tracing=True,
        langsmith_capture_text=True,
    )
    assert isinstance(build_provider(cfg_mock), MockProvider)
    assert cfg_mock.langsmith_enabled is False
    assert build_tracer(cfg_mock) is None


def test_draft_prompt_includes_stable_catalog_prefix_for_caching() -> None:
    assert "Offered target platforms:" in CATALOG_PREFIX
    msgs = build_draft_messages(
        brief="Move to Magento",
        intake=cast(Any, type("I", (), {"model_dump": lambda self, mode="json": {}})()),
        retrieved=(),
        hours_ranges={},
    )
    assert CATALOG_PREFIX in msgs[0].content


@pytest.mark.live
async def test_live_anthropic_smoke() -> None:
    if os.environ.get("RUN_LIVE_TESTS") != "1" or not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("set RUN_LIVE_TESTS=1 and ANTHROPIC_API_KEY for live smoke")
    provider = AnthropicProvider(api_key=os.environ["ANTHROPIC_API_KEY"])
    res = await provider.generate_text(
        [Message(role="user", content="Reply with the single word OK.")], [], 16, CallContext("s")
    )
    assert res.text.strip()


@pytest.mark.live
async def test_live_openai_smoke() -> None:
    if os.environ.get("RUN_LIVE_TESTS") != "1" or not os.environ.get("OPENAI_API_KEY"):
        pytest.skip("set RUN_LIVE_TESTS=1 and OPENAI_API_KEY for live smoke")
    provider = OpenAIProvider(api_key=os.environ["OPENAI_API_KEY"])
    res = await provider.generate_text(
        [Message(role="user", content="Reply with the single word OK.")], [], 16, CallContext("s")
    )
    assert res.text.strip()
