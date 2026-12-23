import asyncio
import time

import pytest

from discord_mcp.limits import RequestBudget, RequestLimitReached, Throttle
from discord_mcp.state import StateStore


def test_requests_run_one_at_a_time_and_spaced() -> None:
    spans: list[tuple[float, float]] = []

    async def request(throttle: Throttle) -> None:
        async with throttle.slot(RequestBudget(1)):
            start = time.monotonic()
            await asyncio.sleep(0.01)
            spans.append((start, time.monotonic()))

    async def run() -> None:
        throttle = Throttle(0.05, StateStore())
        await asyncio.gather(*(request(throttle) for _ in range(3)))

    asyncio.run(run())
    assert len(spans) == 3
    for (_, end), (start, _) in zip(spans, spans[1:], strict=False):
        assert start - end >= 0.045


def test_budget_runs_out() -> None:
    budget = RequestBudget(2)
    budget.spend()
    budget.spend()
    with pytest.raises(RequestLimitReached):
        budget.spend()
