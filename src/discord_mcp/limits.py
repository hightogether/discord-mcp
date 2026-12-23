"""Limits on the requests, shared by every dmcp process, and on the size of the results."""

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

from .state import Halt, HaltReason, StateError, StateLock, StateStore, new_halt

# How long another process may hold the turn. A request with all its retries takes less.
_MAX_BUSY_SECONDS = 300.0

# Claude Code moves a result to a file on disk above 25,000 tokens or 50,000 characters, and
# messages should not end up there. This leaves a margin, as IDs and dates take many tokens.
MAX_RESPONSE_LENGTH = 40_000
# The rest is for the status lines and the label around the transcript.
MAX_TRANSCRIPT_LENGTH = MAX_RESPONSE_LENGTH - 2_000

logger = logging.getLogger(__name__)


class RequestLimitReached(Exception):
    """A tool call used up its requests."""


class RequestsHalted(Exception):
    """Requests are stopped until the owner allows them again."""

    def __init__(self, halt: Halt) -> None:
        super().__init__(str(halt))


class RequestBudget:
    """The requests that one tool call may still make."""

    def __init__(self, maximum: int) -> None:
        self._remaining = maximum

    def spend(self) -> None:
        if self._remaining <= 0:
            raise RequestLimitReached
        self._remaining -= 1


class Throttle:
    """Runs one request at a time among all processes, with a pause after each one."""

    def __init__(self, min_seconds: float, store: StateStore) -> None:
        self._min_seconds = min_seconds
        self._store = store
        self._queue = asyncio.Lock()
        self._turn: StateLock | None = None
        self._unsaved_halt: Halt | None = None

    @asynccontextmanager
    async def slot(self, budget: RequestBudget) -> AsyncIterator[None]:
        async with self._queue:
            budget.spend()
            with await self._take_turn() as turn:
                self._turn = turn
                try:
                    yield
                finally:
                    self._turn = None
                    try:
                        turn.write(replace(turn.read(), last_request=time.time()))
                    except StateError as error:
                        # The answer is still good. The next request will fail and say why.
                        logger.error("%s", error)

    def halt(self, reason: HaltReason) -> Halt:
        """Stop the requests of every process. Call it inside a slot, so that none gets ahead."""
        assert self._turn is not None
        self._unsaved_halt = halt = new_halt(reason)
        try:
            self._save_halt(self._turn)
        except StateError as error:
            # It stays in memory, and is saved before this process makes another request.
            logger.error("%s", error)
        return halt

    def _save_halt(self, turn: StateLock) -> None:
        if self._unsaved_halt is not None:
            turn.write(turn.read().halted(self._unsaved_halt))
            self._unsaved_halt = None

    async def _take_turn(self) -> StateLock:
        """Wait for the turn and the pause, without blocking the event loop."""
        busy_since = time.monotonic()
        while True:
            turn = self._store.try_lock()
            if turn is None:
                if time.monotonic() - busy_since > _MAX_BUSY_SECONDS:
                    raise StateError(
                        "Another dmcp process has been busy with a request for too long. "
                        "Close the other sessions and try again."
                    )
                await asyncio.sleep(random.uniform(0.02, 0.08))
                continue
            try:
                self._save_halt(turn)
                state = turn.read()
                if state.halt is not None:
                    raise RequestsHalted(state.halt)
                now = time.time()
                last = state.last_request
                # The clock may have been set back since then.
                last = None if last is None else min(last, now)
                wait = 0.0 if last is None else last + self._min_seconds - now
                # Saved before the request too, in case this process dies during it.
                turn.write(replace(state, last_request=now if wait <= 0 else last))
            except BaseException:
                turn.release()
                raise
            if wait <= 0:
                return turn
            # Others can take the turn meanwhile, so that no process keeps it to itself.
            turn.release()
            await asyncio.sleep(wait)
            busy_since = time.monotonic()
