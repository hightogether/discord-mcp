"""Request throttling."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class RequestLimitReached(Exception):
    """A tool call used up its requests."""


class RequestBudget:
    """The requests that one tool call may still make."""

    def __init__(self, maximum: int) -> None:
        self._remaining = maximum

    def spend(self) -> None:
        if self._remaining <= 0:
            raise RequestLimitReached
        self._remaining -= 1


class Throttle:
    """Runs one request at a time, with a pause after each one."""

    def __init__(self, min_seconds: float) -> None:
        self._min_seconds = min_seconds
        self._lock = asyncio.Lock()
        self._last_finished: float | None = None

    @asynccontextmanager
    async def slot(self, budget: RequestBudget) -> AsyncIterator[None]:
        async with self._lock:
            budget.spend()
            if self._last_finished is not None:
                wait = self._last_finished + self._min_seconds - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                yield
            finally:
                self._last_finished = time.monotonic()
