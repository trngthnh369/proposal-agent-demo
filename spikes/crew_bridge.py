"""Spike 2: drive a CrewAI crew from an async application without blocking its event loop.

The crew runs in a worker thread (`asyncio.to_thread`). Its LLM is a `BaseLLM` subclass whose
synchronous `call()` hands each request to an async provider on the main loop with
`asyncio.run_coroutine_threadsafe`, so crew calls use the same async provider protocol as the
native drafter. A cancel flag or a per-call timeout abandons an in-flight call: the provider
coroutine is cancelled, and `call()` raises only after it has finished.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

from crewai import Agent, Crew, Process, Task
from crewai.llms.base_llm import BaseLLM
from pydantic import PrivateAttr

TextProvider = Callable[[list[dict[str, str]], list[str]], Awaitable[str]]


class CrewCancelledError(RuntimeError):
    """Raised inside the crew thread when the run was cancelled."""


POLL_S = 0.05
DEFAULT_TIMEOUT_S = 120.0
SETTLE_TIMEOUT_S = 5.0


class BridgeLLM(BaseLLM):
    """A CrewAI LLM that forwards every call to an async provider on the main loop."""

    llm_type: str = "bridge"
    _loop: asyncio.AbstractEventLoop = PrivateAttr()
    _provider: TextProvider = PrivateAttr()
    _cancel: threading.Event = PrivateAttr()
    _timeout_s: float = PrivateAttr()

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        provider: TextProvider,
        cancel: threading.Event,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        **data: Any,
    ) -> None:
        data.setdefault("model", "bridge/spike")
        super().__init__(**data)
        self._loop = loop
        self._provider = provider
        self._cancel = cancel
        self._timeout_s = timeout_s

    def call(  # type: ignore[override]
        self,
        messages: str | list[dict[str, Any]],
        tools: Any = None,
        callbacks: Any = None,
        available_functions: Any = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> str:
        if self._cancel.is_set():
            raise CrewCancelledError("run cancelled")
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        normalized = [{"role": m["role"], "content": str(m.get("content", ""))} for m in messages]

        settled = threading.Event()
        provider = self._provider
        stop = list(self.stop_sequences)

        async def run() -> str:
            try:
                return await provider(normalized, stop)
            finally:
                settled.set()

        future = asyncio.run_coroutine_threadsafe(run(), self._loop)
        deadline = time.monotonic() + self._timeout_s
        # Poll instead of one blocking wait, so a cancel set mid-call is seen within POLL_S.
        while True:
            try:
                text = future.result(timeout=POLL_S)
                break
            except concurrent.futures.TimeoutError:
                if self._cancel.is_set():
                    self._abandon(future, settled)
                    raise CrewCancelledError("run cancelled during an LLM call") from None
                if time.monotonic() >= deadline:
                    self._abandon(future, settled)
                    raise TimeoutError(f"LLM call exceeded {self._timeout_s}s") from None
        return self._apply_stop_words(text)

    @staticmethod
    def _abandon(future: concurrent.futures.Future[str], settled: threading.Event) -> None:
        """Cancel the provider coroutine and wait until it has really finished.

        After this returns nothing from this call is still running on the loop, so no ledger
        write can land after the crew thread exits.
        """
        future.cancel()
        if not settled.wait(SETTLE_TIMEOUT_S):
            raise RuntimeError("provider coroutine did not settle after cancellation")

    def supports_function_calling(self) -> bool:
        return False

    def supports_stop_words(self) -> bool:
        return True

    def get_context_window_size(self) -> int:
        return 100_000


def build_crew(llm: BaseLLM, *, max_iter: int = 3) -> Crew:
    """Two agents in sequence: an estimator drafts hours, a reviewer checks them.

    `max_retry_limit=0`: CrewAI otherwise re-runs a whole task after any exception (default 2
    retries, cancel and timeout included). Retries belong to the graph's validate step.
    """
    estimator = Agent(
        role="Estimator",
        goal="Estimate hours for each scope item of an e-commerce project brief",
        backstory="A delivery lead at a synthetic e-commerce agency.",
        llm=llm,
        max_iter=max_iter,
        max_retry_limit=0,
        allow_delegation=False,
        verbose=False,
    )
    reviewer = Agent(
        role="Reviewer",
        goal="Check the estimate for missing scope and unrealistic hours",
        backstory="A solution architect at the same synthetic agency.",
        llm=llm,
        max_iter=max_iter,
        max_retry_limit=0,
        allow_delegation=False,
        verbose=False,
    )
    estimate = Task(
        description="Brief: {brief}\nList scope items with hours.",
        expected_output="A list of scope items with hours.",
        agent=estimator,
    )
    review = Task(
        description="Review the estimate and return the final list.",
        expected_output="The reviewed list of scope items with hours.",
        agent=reviewer,
        context=[estimate],
    )
    return Crew(
        agents=[estimator, reviewer],
        tasks=[estimate, review],
        process=Process.sequential,
        verbose=False,
        memory=False,
    )
