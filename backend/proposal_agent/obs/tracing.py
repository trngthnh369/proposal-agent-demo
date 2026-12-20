"""Opt-in LangSmith trace exporter with a strict metadata allowlist (ADR-002, CC5).

Tracing is active ONLY when `APP_MODE=live`, `LANGSMITH_TRACING=true`, and a non-empty
`LANGSMITH_API_KEY` are all set. By default (`LANGSMITH_CAPTURE_TEXT=false`), exported payloads
carry only allowlisted operational metadata (run id, mode, provider, model, node names,
timings, token counts, cost, status, error type). Brief, retrieved and proposal text leave the
process only when `LANGSMITH_CAPTURE_TEXT=true`.

`disable_implicit_tracing()` wraps every graph segment in `langsmith.tracing_context(enabled=False)`
so the LangSmith client bundled inside LangGraph never auto-exports spans in mock mode or when
tracing is off, even if `LANGSMITH_API_KEY` and `LANGSMITH_TRACING=true` are present in the env.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from langsmith import tracing_context

from proposal_agent.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TraceRecord:
    run_id: str
    mode: str
    provider: str
    model: str
    node_names: tuple[str, ...]
    timings_ms: dict[str, int]
    token_counts: dict[str, int]
    cost_usd: float | None
    status: str
    error_type: str | None = None
    brief_text: str | None = None
    output_text: str | None = None


@contextmanager
def disable_implicit_tracing() -> Iterator[None]:
    """Ensure LangGraph's bundled langsmith client never auto-exports outside our allowlist."""
    with tracing_context(enabled=False):
        yield


class LangSmithTracer:
    def __init__(
        self,
        *,
        api_key: str,
        endpoint: str = "https://api.smith.langchain.com",
        project: str = "proposal-agent-demo",
        capture_text: bool = False,
        http_client: httpx.AsyncClient | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self._api_key = api_key
        self._endpoint = endpoint.rstrip("/")
        self._project = project
        self._capture_text = capture_text
        self._http_client = http_client
        self._timeout_s = timeout_s

    def build_payload(self, record: TraceRecord, *, trace_id: str) -> dict[str, Any]:
        """Build a LangSmith run payload strictly limited to allowlisted metadata by default."""
        now = datetime.now(UTC).isoformat()
        metadata: dict[str, Any] = {
            "run_id": record.run_id,
            "mode": record.mode,
            "provider": record.provider,
            "model": record.model,
            "node_names": list(record.node_names),
            "timings_ms": dict(record.timings_ms),
            "token_counts": dict(record.token_counts),
            "cost_usd": record.cost_usd,
            "status": record.status,
            "error_type": record.error_type,
        }
        payload: dict[str, Any] = {
            "id": trace_id,
            "name": "proposal_agent.run",
            "run_type": "chain",
            "session_name": self._project,
            "start_time": now,
            "end_time": now,
            "extra": {"metadata": metadata},
        }
        if record.error_type is not None:
            payload["error"] = record.error_type
        if self._capture_text:
            payload["inputs"] = {"brief": record.brief_text or ""}
            payload["outputs"] = {"proposal": record.output_text or ""}
        else:
            payload["inputs"] = {}
            payload["outputs"] = {}
        return payload

    def trace_url_for(self, trace_id: str) -> str:
        project = quote(self._project, safe="")
        return f"https://smith.langchain.com/o/default/projects/p/{project}/r/{trace_id}"

    async def export_run(self, record: TraceRecord) -> str | None:
        trace_id = str(uuid.uuid4())
        payload = self.build_payload(record, trace_id=trace_id)
        headers = {"x-api-key": self._api_key, "content-type": "application/json"}
        url = f"{self._endpoint}/runs"
        try:
            if self._http_client is not None:
                res = await self._http_client.post(url, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=self._timeout_s) as client:
                    res = await client.post(url, json=payload, headers=headers)
            if res.status_code >= 400:
                logger.warning("langsmith export rejected with HTTP %s", res.status_code)
                return None
        except httpx.HTTPError as exc:
            logger.warning("langsmith export failed (%s)", type(exc).__name__)
            return None
        return self.trace_url_for(trace_id)


def build_tracer(settings: Settings) -> LangSmithTracer | None:
    """Return an active tracer only when CC5 allows tracing (live + flag + key)."""
    if not settings.langsmith_enabled or settings.langsmith_api_key is None:
        return None
    return LangSmithTracer(
        api_key=settings.langsmith_api_key.get_secret_value(),
        endpoint=settings.langsmith_endpoint,
        project=settings.langsmith_project,
        capture_text=settings.langsmith_capture_text,
    )
