"""Opt-in scheduling for caller-directed autonomous reading.

The callback decides whether and what to read. Each attempt starts only after
an interval has elapsed since the previous attempt finished; failures are
logged and the next attempt follows the same interval. Nothing starts until
``start`` is awaited.
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)


class AutonomousReadingScheduler:
    """Run an async callback sequentially until stopped.

    ``start`` and ``stop`` are idempotent. Stopping waits for an active
    callback to finish naturally, which may block indefinitely if the callback
    does not return. Cancelling the stop caller does not cancel the callback;
    a later stop can wait for it. Restart is possible after the task finishes.
    """

    def __init__(
        self,
        run_once: Callable[[], Awaitable[object]],
        *,
        interval_seconds: float,
    ) -> None:
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be finite and positive")
        self._run_once = run_once
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="autonomous-reading")

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        if task is asyncio.current_task():
            raise RuntimeError("the reading callback cannot stop its own scheduler")
        self._stop_event.set()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        finally:
            if task.done() and self._task is task:
                self._task = None

    async def cancel(self) -> None:
        """Cancel and join the current attempt when graceful shutdown times out."""
        task = self._task
        if task is None:
            return
        if task is asyncio.current_task():
            raise RuntimeError("the reading callback cannot cancel its own scheduler")
        self._stop_event.set()
        task.cancel()
        try:
            await asyncio.gather(task, return_exceptions=True)
        finally:
            if task.done() and self._task is task:
                self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), self._interval_seconds)
                return
            except TimeoutError:
                if self._stop_event.is_set():
                    return
            try:
                await self._run_once()
            except Exception:
                log.exception("Autonomous reading attempt failed")
