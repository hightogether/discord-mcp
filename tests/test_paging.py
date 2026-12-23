"""Tests for the maximum size of the results, from the tools down to the simulated Discord API."""

import asyncio
import re
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from mcp import Client
from test_mentions import mention
from test_reading import (
    ALEX,
    DM,
    GENERAL,
    GROUP,
    JOSE,
    FakeDiscord,
    api,
    message,
    message_id,
)

from discord_mcp.client import DiscordClient
from discord_mcp.config import Config, Exclusions, Limits
from discord_mcp.limits import MAX_RESPONSE_LENGTH
from discord_mcp.server import create_server

__all__ = ["api"]

CONFIG = Config(Exclusions(user_ids=frozenset({str(JOSE)})), Limits(0, 20))


def call(tool: str, **arguments: Any) -> str:
    async def run() -> str:
        client = DiscordClient(CONFIG, lambda: "token")
        async with Client(create_server(client, ZoneInfo("Europe/Madrid"))) as session:
            result = await session.call_tool(tool, arguments)
            text: str = result.content[0].text  # type: ignore[union-attr]
            assert not result.is_error, text
            return text

    return asyncio.run(run())


def shown(text: str) -> list[int]:
    """Return the message IDs of a transcript, checking that each message is whole."""
    lines = re.findall(r"^(?:>> )?\[\d{4}-.*\(id:(\d+)\): (.*)$", text, re.MULTILINE)
    assert all(content.endswith(".") for _, content in lines)
    return [int(id) for id, _ in lines]


def number(pattern: str, text: str) -> int:
    match = re.search(pattern, text)
    return int(match[1]) if match else 0


def long_messages(count: int, length: int = 2000, **changes: Any) -> list[dict[str, Any]]:
    """Every seventh one is from an excluded user."""
    return [
        message(
            index,
            author=ALEX if index % 7 else JOSE,
            content="message " + "x" * length + ".",
            **changes,
        )
        for index in range(count)
    ]


def visible(count: int) -> list[int]:
    return [message_id(index) for index in range(count) if index % 7]


def read_all(tool: str, name: str, count_pattern: str, **arguments: Any) -> tuple[list[int], int]:
    """Follow every cursor. Return the messages shown, in order, and how many were hidden."""
    ids: list[int] = []
    hidden = 0
    for _ in range(100):
        text = call(tool, **arguments)
        page = shown(text)
        assert len(text) <= MAX_RESPONSE_LENGTH and page == sorted(page)
        assert number(count_pattern, text) == len(page)
        assert number(r", (\d+) messages?$", text.split("\n\n")[0]) == len(page)
        ids = ids + page if name == "after" else page + ids
        hidden += number(r"hidden by the config: (\d+)", text)
        if "has_more: false" in text:
            return ids, hidden
        assert "PARTIAL RESULT: The response reached its maximum size" in text
        arguments[name] = str(number(r"next_cursor: (\d+)", text))
    raise AssertionError("The cursors never end")


@pytest.mark.parametrize("name", ["after", "before"])
@pytest.mark.parametrize("length", [150, 2000])
def test_reading_in_pages_has_no_gaps_or_repeats(api: FakeDiscord, name: str, length: int) -> None:
    api.messages = long_messages(330, length)
    bound = {"after": "2026-11-01"} if name == "after" else {}
    ids, hidden = read_all(
        "read_messages", name, r"Messages: (\d+)", channel_id=str(DM), limit=500, **bound
    )
    assert ids == visible(330) and hidden == 330 - len(ids)


@pytest.mark.parametrize("search_error", [None, 403])
def test_searching_in_pages_has_no_gaps_or_repeats(
    api: FakeDiscord, search_error: int | None
) -> None:
    api.messages = long_messages(130)
    api.search_error = search_error
    ids, hidden = read_all(
        "search_messages",
        "before",
        r"Matches shown: (\d+)",
        channel_id=str(DM),
        query="message",
        limit=100,
    )
    assert ids == visible(130) and hidden == 130 - len(ids)


def test_searching_every_dm_in_pages_has_no_gaps_or_repeats(api: FakeDiscord) -> None:
    api.messages = long_messages(60)
    # Hidden, because an excluded user is in that group.
    for index in range(1, 60, 10):
        api.messages[index]["channel_id"] = str(GROUP)
    expected = [id for id in visible(60) if (id not in {message_id(i) for i in range(1, 60, 10)})]
    ids, hidden = read_all(
        "search_messages",
        "before",
        r"Matches shown: (\d+)",
        all_dms=True,
        query="message",
        limit=100,
    )
    assert ids == expected and hidden == 60 - len(ids)


def test_mentions_in_pages_have_no_gaps_or_repeats(api: FakeDiscord) -> None:
    api.mentions = [
        mention(index, GENERAL, author=ALEX if index % 7 else JOSE, content="x" * 1500 + ".")
        for index in range(90)
    ]
    ids, hidden = read_all("recent_mentions", "before", r"Mentions shown: (\d+)", limit=100)
    assert ids == visible(90) and hidden == 90 - len(ids)


def test_nothing_is_requested_beyond_what_fits(api: FakeDiscord) -> None:
    api.messages = long_messages(500)
    call("read_messages", channel_id=str(DM), limit=500)
    assert len(api.requests) == 3


def test_a_cut_scan_does_not_claim_the_whole_range(api: FakeDiscord) -> None:
    api.messages = long_messages(40)
    api.search_error = 403
    text = call("search_messages", channel_id=str(DM), query="message", limit=100)
    assert "only part of the range" in text and "the whole range" not in text


def test_context_keeps_the_message_and_its_closest_ones(api: FakeDiscord) -> None:
    api.messages = long_messages(100)
    target = message_id(50)
    text = call("get_message_context", channel_id=str(DM), message_id=str(target), around=49)
    ids = shown(text)
    assert len(text) <= MAX_RESPONSE_LENGTH and len(ids) > 10
    earlier, later = [id for id in ids if id < target], [id for id in ids if id > target]
    assert f"Messages before: {len(earlier)}. Messages after: {len(later)}." in text
    assert abs(len(earlier) - len(later)) <= 1
    # Without gaps, other than the hidden messages between those shown.
    between = [id for id in visible(100) if ids[0] <= id <= ids[-1]]
    assert ids == between and ">> [" in text and f"(id:{target})" in text
    span = [index for index in range(100) if ids[0] <= message_id(index) <= ids[-1]]
    assert number(r"hidden by the config: (\d+)", text) == len(span) - len(ids)
    left_out = re.search(r"left out: (\d+) earlier and (\d+) later", text)
    assert left_out and [int(count) for count in left_out.groups()] == [
        sum(1 for id in visible(100) if message_id(1) <= id < ids[0]),
        sum(1 for id in visible(100) if id > ids[-1]),
    ]


def test_a_single_huge_message_is_shown_and_can_be_passed(api: FakeDiscord) -> None:
    api.messages = [message(index, content="x" * 50000 + ".") for index in range(3)]
    for name, order in (("after", [0, 1, 2]), ("before", [2, 1, 0])):
        arguments = {"after": str(message_id(-1))} if name == "after" else {}
        for index in order:
            text = call("read_messages", channel_id=str(DM), **arguments)
            assert shown(text) == [message_id(index)]
            arguments = {name: str(message_id(index))}
        assert "has_more: false" in text
    text = call("get_message_context", channel_id=str(DM), message_id=str(message_id(1)))
    assert shown(text) == [message_id(1)] and "1 earlier and 1 later" in text


def test_small_results_are_not_cut(api: FakeDiscord) -> None:
    api.messages = [message(index, content="hi.") for index in range(5)]
    text = call("read_messages", channel_id=str(DM))
    assert "PARTIAL" not in text and "has_more: false" in text and len(shown(text)) == 5


def test_transcript_tools_declare_their_size_to_claude_code() -> None:
    async def run() -> Any:
        async with Client(create_server(DiscordClient(CONFIG, lambda: "token"))) as session:
            return (await session.list_tools()).tools

    sizes = {
        tool.name: (tool.meta or {}).get("anthropic/maxResultSizeChars")
        for tool in asyncio.run(run())
    }
    assert {name for name, size in sizes.items() if size} == {
        "read_messages",
        "search_messages",
        "recent_mentions",
        "get_message_context",
    }
