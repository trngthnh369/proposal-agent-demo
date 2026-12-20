"""The run executor (CC1): admission, the shared semaphore, execution budgets, recovery hand-off.

The API process is the only executor. Every graph segment runs as an asyncio task:

- **Admission**: `submit` (new runs from `POST /api/runs`) is bounded by `run_queue_max`;
  the bound counts new runs admitted and not yet past their first segment. Resumed runs
  (`RunScheduler.resume`), delivery retries and recovered runs are not bounded by it, and a
  run in `awaiting_review` holds nothing.
- **Semaphore**: at most `run_concurrency` segments execute at once, new and recovered work
  alike. Recovered work is handed over before the API turns ready, so it queues first.
- **Budgets**: each segment gets `run_deadline_s` of ACTIVE time. The clock starts after the
  slot is acquired (queued time is free) and continues from the accrued time persisted on
  the run row (`active_elapsed_s`), so time spent down never counts; claims reset that value
  in the same statement as the claim (`transitions`). While a segment runs, the accrued time
  is persisted every `active_time_persist_s`. The driver enforces the remaining budget
  around `ainvoke` and maps an overrun to `failed` / `delivery_failed` with reason `deadline`.
- **Recovered delivery** waits (bounded, outside the slot and the budget) for the delivery
  target's `/healthz`, because compose starts the mock service after the api is healthy.
- **Errors outside the graph** (a database error while projecting the outcome, for example)
  are settled after the slot is released, checkpoint-first (`RunDriver.settle`): a durable
  draft or terminal outcome is projected, never overwritten with `failed`. Transient database
  errors are retried with capped backoff for as long as the process runs (shutdown cancels the
  retry and writes nothing), so a database outage of any length ends with the run settled
  once the database is back, never with a status guessed during the outage. A new run gives
  its queue place back when its segment ends, before any settle retry.
- **Shutdown** cancels and awaits every task and writes nothing; the reconciler resumes the
  runs on the next start (a hard kill behaves the same).

Status writes go through `runs.transitions` only (via the driver).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from typing import Any, Final, TypeVar

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from proposal_agent.api.test_hooks import PausePoint, TestPauseController
from proposal_agent.config import Settings
from proposal_agent.runs import transitions
from proposal_agent.runs.driver import (
    TRANSIENT_DB_ERRORS,
    RunDriver,
    SegmentResult,
    internal_error_reason,
    segment_statuses,
)
from proposal_agent.runs.reconciler import Recovery, RecoveryKind
from proposal_agent.runs.transitions import IllegalTransition

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Backoff between retries of a transient database error.
_DB_RETRY_FIRST_S: Final = 0.5
_DB_RETRY_MAX_S: Final = 10.0

ReadyProbe = Callable[[], Awaitable[bool]]
Segment = Callable[[float], Awaitable[SegmentResult]]


class QueueFull(RuntimeError):
    """`run_queue_max` new runs are already admitted; the API answers 429."""


class ServiceClosed(RuntimeError):
    """The executor is shutting down and accepts no work."""


class RunService:
    """Implements the P5 `RunScheduler` protocol (`resume`) and the P6 run lifecycle."""

    def __init__(
        self,
        pool: AsyncConnectionPool[AsyncConnection],
        driver: RunDriver,
        settings: Settings,
        *,
        delivery_ready: ReadyProbe | None = None,
        pause: TestPauseController | None = None,
    ) -> None:
        self._pool = pool
        self._driver = driver
        self._budget_s = settings.run_deadline_s
        self._queue_max = settings.run_queue_max
        self._persist_s = settings.active_time_persist_s
        self._ready_timeout_s = settings.delivery_ready_timeout_s
        self._ready_poll_s = settings.delivery_ready_poll_s
        self._delivery_ready = delivery_ready
        self._pause = pause
        self._slots = asyncio.Semaphore(settings.run_concurrency)
        self._tasks: set[asyncio.Task[None]] = set()
        self._pending_new = 0
        self._closed = False

    @property
    def pending_new(self) -> int:
        return self._pending_new

    async def submit(self, brief: str, fault: str | None) -> str:
        """Create a `queued` run and start it in the background; `QueueFull` when bounded."""
        if self._closed:
            raise ServiceClosed
        # Check and reserve with no await in between: the event loop cannot interleave
        # another submit, so the bound holds without a lock.
        if self._pending_new >= self._queue_max:
            raise QueueFull
        self._pending_new += 1
        try:
            async with self._pool.connection() as conn:
                run_id = await transitions.create_run(conn, brief=brief, fault=fault)
        except BaseException:
            self._pending_new -= 1
            raise
        if not self._spawn(self._run_new(run_id), run_id):
            # Shutdown began while the row was written: it stays `queued` for the reconciler.
            self._pending_new -= 1
        return run_id

    async def resume(self, run_id: str, decision_id: str) -> None:
        """P5 `RunScheduler`: schedule the claimed decision; never awaits the segment."""
        if self._pause is not None:
            await self._pause.wait_if(PausePoint.AFTER_REVIEW_CLAIM, run_id)
        if not self._spawn(self._resume_claimed(run_id, decision_id), run_id):
            logger.warning("run %s claimed during shutdown; recovery resumes it", run_id)

    async def retry_delivery(self, run_id: str) -> int | None:
        """Claim `delivery_failed` -> `delivering` and re-run delivery; None if not claimable."""
        if self._closed:
            raise ServiceClosed
        async with self._pool.connection() as conn:
            attempt = await transitions.claim_retry_delivery(conn, run_id)
        if attempt is None:
            return None
        if self._pause is not None:
            await self._pause.wait_if(PausePoint.AFTER_RETRY_DELIVERY_CLAIM, run_id)

        async def segment(budget: float) -> SegmentResult:
            return await self._driver.continue_from_checkpoint(
                run_id, budget_s=budget, delivery_attempt=attempt
            )

        if not self._spawn(
            self._execute_and_settle(run_id, segment, accrued_s=0.0, delivery_attempt=attempt),
            run_id,
        ):
            logger.warning("run %s retry claimed during shutdown; recovery delivers it", run_id)
        return attempt

    def recover(self, recoveries: list[Recovery]) -> None:
        """Start the work the reconciler classified (called before the API turns ready)."""
        for recovery in recoveries:
            self._spawn(self._recovered(recovery), recovery.run_id)

    async def aclose(self) -> None:
        """Cancel and await every run task; writes nothing (the reconciler takes over)."""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_new(self, run_id: str) -> None:
        async def segment(budget: float) -> SegmentResult:
            return await self._driver.start(run_id, budget_s=budget)

        try:
            if self._pause is not None:
                await self._pause.wait_if(PausePoint.BEFORE_START_SEGMENT, run_id)
            crash = await self._execute(run_id, segment, accrued_s=0.0, delivery_attempt=None)
        finally:
            # The run is past its first segment: its queue place is free again, also while a
            # settle below waits out a database outage.
            self._pending_new -= 1
        if crash is not None:
            await self._settle(run_id, crash, None)

    async def _resume_claimed(self, run_id: str, decision_id: str) -> None:
        # The attempt the delivery will run at; an outcome for an older attempt is dropped
        # by the transition guard (CC1), on this path as on retries.
        try:
            attempt = await self._with_db_retry(lambda: self._delivery_attempt(run_id))
        except Exception as exc:
            # The run is claimed (`resuming`) and nothing else will execute it: record the
            # error as a decision segment, whose statuses do not depend on the attempt.
            logger.exception("run %s: could not read its delivery attempt", run_id)
            await self._settle(run_id, exc, None, drafting=False)
            return

        async def segment(budget: float) -> SegmentResult:
            return await self._driver.resume(
                run_id, decision_id, budget_s=budget, delivery_attempt=attempt
            )

        await self._execute_and_settle(run_id, segment, accrued_s=0.0, delivery_attempt=attempt)

    async def _delivery_attempt(self, run_id: str) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT delivery_attempt FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - the run was just claimed
            raise LookupError(f"run {run_id} not found")
        return int(row[0])

    async def _recovered(self, recovery: Recovery) -> None:
        run_id = recovery.run_id
        if recovery.wait_for_delivery:
            try:
                await self._wait_for_delivery_target(run_id)
            except Exception:
                logger.exception("run %s: delivery readiness check failed; continuing", run_id)
        attempt = recovery.delivery_attempt

        async def segment(budget: float) -> SegmentResult:
            if recovery.kind is RecoveryKind.START:
                return await self._driver.start(run_id, budget_s=budget)
            if recovery.kind is RecoveryKind.RESUME:
                if recovery.decision_id is None:  # pragma: no cover - always set
                    raise ValueError(f"resume recovery for run {run_id} has no decision id")
                return await self._driver.resume(
                    run_id, recovery.decision_id, budget_s=budget, delivery_attempt=attempt
                )
            return await self._driver.continue_from_checkpoint(
                run_id, budget_s=budget, delivery_attempt=attempt
            )

        await self._execute_and_settle(
            run_id, segment, accrued_s=recovery.accrued_s, delivery_attempt=attempt
        )

    async def _execute_and_settle(
        self,
        run_id: str,
        segment: Segment,
        *,
        accrued_s: float,
        delivery_attempt: int | None,
    ) -> None:
        crash = await self._execute(
            run_id, segment, accrued_s=accrued_s, delivery_attempt=delivery_attempt
        )
        if crash is not None:
            await self._settle(run_id, crash, delivery_attempt)

    async def _execute(
        self,
        run_id: str,
        segment: Segment,
        *,
        accrued_s: float,
        delivery_attempt: int | None,
    ) -> Exception | None:
        """Run one segment under a slot with the active-time clock; return its crash, if any.

        `delivery_attempt` is None for a drafting segment and the attempt the segment
        started at otherwise; it binds the clock writes and the settle to this segment. The
        caller settles a crash after the slot is released, so retrying through a database
        outage never holds up other runs.
        """
        crash: Exception | None = None
        async with self._slots:
            started = time.monotonic()
            stop = asyncio.Event()
            ticker = asyncio.create_task(
                self._persist_active_time(run_id, accrued_s, started, stop, delivery_attempt)
            )
            try:
                remaining = max(self._budget_s - accrued_s, 0.0)
                outcome = await segment(remaining)
                logger.info("run %s segment ended: %s", run_id, outcome)
            except Exception as exc:
                logger.exception("run %s: segment crashed outside the graph", run_id)
                crash = exc
            finally:
                # Stop between writes rather than cancelling one mid-query (which would
                # discard its pooled connection); the ticker returns on its own, so a
                # cancellation aimed at this task is never swallowed here.
                stop.set()
                await ticker
        return crash

    async def _persist_active_time(
        self,
        run_id: str,
        accrued_s: float,
        started: float,
        stop: asyncio.Event,
        delivery_attempt: int | None,
    ) -> None:
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._persist_s)
                return
            elapsed = accrued_s + time.monotonic() - started
            try:
                # A short wait for a connection: during an outage a tick is skipped rather
                # than holding the segment's slot for the pool's full timeout.
                async with self._pool.connection(timeout=self._persist_s) as conn:
                    await transitions.record_active_time(
                        conn, run_id, elapsed, delivery_attempt=delivery_attempt
                    )
            except Exception:
                logger.warning("run %s: could not persist active time", run_id, exc_info=True)

    async def _settle(
        self,
        run_id: str,
        crash: Exception,
        delivery_attempt: int | None,
        *,
        drafting: bool | None = None,
    ) -> None:
        """Record a crashed segment checkpoint-first (`RunDriver.settle`).

        Transient database errors are retried until the database answers (shutdown cancels
        the wait). The reason is the segment's own (`deadline`, for example) when only its
        write was interrupted. A projection that fails for another reason (an unreadable
        checkpoint) ends the run `failed` / `delivery_failed` with that error's type.
        """
        reason = internal_error_reason(crash)
        try:
            outcome = await self._with_db_retry(
                lambda: self._driver.settle(run_id, reason, delivery_attempt, drafting=drafting)
            )
            logger.info("run %s settled after a crash: %s", run_id, outcome)
            return
        except IllegalTransition:
            logger.info("run %s already moved on; nothing to settle", run_id)
            return
        except Exception as exc:
            logger.exception("run %s: its checkpoint could not be projected", run_id)
            reason = internal_error_reason(exc)
        try:
            await self._with_db_retry(
                lambda: self._driver.finish_error(
                    run_id,
                    reason,
                    delivery_attempt,
                    owned=segment_statuses(delivery_attempt, drafting=drafting),
                )
            )
        except IllegalTransition:
            logger.info("run %s already moved on; nothing to settle", run_id)
        except Exception:
            logger.exception("run %s: could not record the error; left for the reconciler", run_id)

    async def _with_db_retry(self, op: Callable[[], Awaitable[_T]]) -> _T:
        """Await `op`, retrying transient database errors with capped exponential backoff.

        Retries for as long as the process runs: a run must not be left active with no
        executor, and the database coming back is the only way out of an outage. Shutdown
        cancels the sleep. Every other exception propagates at once.
        """
        delay = _DB_RETRY_FIRST_S
        retries = 0
        while True:
            try:
                return await op()
            except TRANSIENT_DB_ERRORS as exc:
                retries += 1
                # The traceback once; after that one line per retry with the SQLSTATE, so a
                # long outage (or a persistent cause such as refused credentials) stays
                # visible without flooding the log.
                logger.warning(
                    "database unavailable (%s, sqlstate %s); retry %d in %.1f s",
                    type(exc).__name__,
                    exc.sqlstate,
                    retries,
                    delay,
                    exc_info=retries == 1,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, _DB_RETRY_MAX_S)

    async def _wait_for_delivery_target(self, run_id: str) -> None:
        if self._delivery_ready is None:
            return
        deadline = time.monotonic() + self._ready_timeout_s
        while not await self._delivery_ready():
            if time.monotonic() >= deadline:
                logger.warning(
                    "run %s: delivery target not ready after %.0f s; delivering anyway",
                    run_id,
                    self._ready_timeout_s,
                )
                return
            await asyncio.sleep(self._ready_poll_s)

    def _spawn(self, coro: Coroutine[Any, Any, None], run_id: str) -> bool:
        """Start a run task; refused once shutdown began (`aclose` would never await it)."""
        if self._closed:
            coro.close()
            return False
        task = asyncio.create_task(coro, name=f"run-{run_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True
