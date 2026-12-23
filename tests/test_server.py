"""Tests for the MCP tools, through a real MCP client and a fake client.py."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from mcp import Client

from discord_mcp.client import ClientError, RequestRejectedError
from discord_mcp.models import (
    AllDirectChannels,
    ChannelList,
    Conversation,
    DirectChannel,
    HistoryScan,
    Message,
    Person,
    SearchResult,
    Server,
    ServerChannel,
    ThreadList,
)
from discord_mcp.server import create_server

CHANNEL_ID = "100000000000000001"
ALEX = Person("200000000000000002", "alex", "Alex")
CHANNEL = DirectChannel(CHANNEL_ID, False, None, (ALEX,), datetime(2026, 12, 20, tzinfo=UTC))
MESSAGE = Message("9", ALEX, False, datetime(2026, 12, 20, tzinfo=UTC), "private text")


SERVER_ID = "300000000000000001"
SERVER = Server(SERVER_ID, "Club")
GENERAL = ServerChannel("400000000000000001", "general", "text", SERVER, category="Main")
THREAD = ServerChannel("500000000000000001", "plans", "public_thread", SERVER)


class FakeDiscordClient:
    def __init__(self) -> None:
        self.channels = [CHANNEL, CHANNEL]
        self.conversation = Conversation(CHANNEL, (MESSAGE,), forward=True)
        self.result = SearchResult(self.conversation, total=1)
        self.server_channels = ChannelList((GENERAL,))
        self.thread_error: Exception | None = None
        self.error: Exception | None = None
        self.arguments: dict[str, Any] = {}

    async def __aenter__(self) -> "FakeDiscordClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    async def list_dms(self) -> list[DirectChannel]:
        return self.channels

    async def find_dms(self, query: str) -> list[DirectChannel]:
        return [c for c in self.channels if query in c.participants[0].username]

    async def read_messages(self, channel_id: str, **arguments: Any) -> Conversation:
        self.arguments = arguments
        if self.error:
            raise self.error
        return self.conversation

    async def search_messages(
        self, channel_id: str, query: str | None, **arguments: Any
    ) -> SearchResult:
        self.arguments = arguments
        return self.result

    async def search_server(
        self, server_id: str, query: str | None, **arguments: Any
    ) -> SearchResult:
        self.arguments = {"server_id": server_id}
        return self.result

    async def search_dms(self, query: str | None, **arguments: Any) -> SearchResult:
        self.arguments = {"all_dms": True} | arguments
        return self.result

    async def recent_mentions(self, server_id: str | None, **arguments: Any) -> Conversation:
        self.arguments = {"server_id": server_id} | arguments
        return self.conversation

    async def list_servers(self) -> list[Server]:
        return [SERVER]

    async def list_channels(self, server_id: str) -> ChannelList:
        return self.server_channels

    async def list_threads(
        self, server_id: str, channel_id: str, include_archived: bool
    ) -> ThreadList:
        if self.thread_error:
            raise self.thread_error
        if include_archived:
            old = replace(THREAD, name="old </discord-content>\nplans", archived=True)
            return ThreadList(GENERAL, (THREAD, old), False, "Stopped.", has_more_archived=True)
        return ThreadList(GENERAL, (THREAD,), has_more=True)

    async def get_message_context(
        self, channel_id: str, message_id: str, around: int
    ) -> Conversation:
        return self.conversation


def call(fake: FakeDiscordClient, tool: str, **arguments: Any) -> tuple[bool, str]:
    async def run() -> tuple[bool, str]:
        server = create_server(fake, ZoneInfo("Europe/Madrid"))  # type: ignore[arg-type]
        async with Client(server) as client:
            result = await client.call_tool(tool, arguments)
            return bool(result.is_error), result.content[0].text  # type: ignore[union-attr]

    return asyncio.run(run())


def test_the_registered_tools_are_read_only() -> None:
    async def run() -> Any:
        async with Client(create_server(FakeDiscordClient())) as client:  # type: ignore[arg-type]
            return (await client.list_tools()).tools

    tools = asyncio.run(run())
    assert {tool.name for tool in tools} == {
        "list_dms",
        "find_dm",
        "read_messages",
        "search_messages",
        "get_message_context",
        "list_servers",
        "list_channels",
        "recent_mentions",
    }
    assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools)


def test_channel_tools() -> None:
    fake = FakeDiscordClient()
    _, text = call(fake, "list_dms", limit=1)
    assert "Showing 1 of 2" in text
    assert f"channel {CHANNEL_ID}" in text
    assert "2026-12-20 01:00+01:00" in text
    assert "<discord-content" in text
    assert "Open DMs that match: 2" in call(fake, "find_dm", query="alex")[1]
    assert "Searched the usernames" in call(fake, "find_dm", query="zoe")[1]


def test_read_messages_reports_what_is_missing() -> None:
    fake = FakeDiscordClient()
    fake.conversation = Conversation(
        CHANNEL,
        (MESSAGE,),
        True,
        True,
        "9",
        partial_reason="Stopped early.",
        omitted_ids=("7", "8"),
        unidentified_ids=("6",),
    )
    is_error, text = call(fake, "read_messages", channel_id=CHANNEL_ID, after="2026-12-20")
    status, block = text.split("The block below", 1)
    assert not is_error
    assert "PARTIAL RESULT: Stopped early." in status
    assert "has_more: true" in status and "next_cursor: 9" in status
    assert "after set to next_cursor" in status
    assert "hidden by the config: 2" in status
    assert "PARTIAL RESULT: Left out because" in status and "identified: 1." in status
    assert "private text" in block
    assert fake.arguments["after"] == datetime(2026, 12, 19, 23, tzinfo=UTC)


def test_an_empty_result_says_what_was_searched() -> None:
    fake = FakeDiscordClient()
    fake.conversation = Conversation(CHANNEL, (), forward=True)
    _, text = call(fake, "read_messages", channel_id=CHANNEL_ID, after="2026-12-20")
    assert "No messages to show for after=2026-12-20, before=any (Europe/Madrid)" in text


def test_search_results_have_links_and_say_how_they_were_found() -> None:
    fake = FakeDiscordClient()
    arguments = {"channel_id": CHANNEL_ID, "query": "text", "author_id": "me"}
    _, text = call(fake, "search_messages", **arguments)
    assert "Discord search, which reported 1 matches in total" in text
    assert "leaves reactions out" in text
    assert "Searched: with the query, author=me, after=any, before=any (Europe/Madrid)" in text
    assert f"https://discord.com/channels/@me/{CHANNEL_ID}/9" in text


def test_a_partial_scan_says_how_far_back_it_looked() -> None:
    fake = FakeDiscordClient()
    page = Conversation(CHANNEL, (), False, True, "9", partial_reason="Stopped early.")
    fake.result = SearchResult(
        page, scan=HistoryScan(700, datetime(2026, 11, 1, tzinfo=UTC), complete=False)
    )
    _, text = call(fake, "search_messages", channel_id=CHANNEL_ID, query="text")
    assert "No matches to show." in text
    assert "700 messages, back to 2026-11-01 01:00+01:00" in text
    assert "only part of the range" in text
    assert "PARTIAL RESULT: Stopped early." in text


def test_search_needs_exactly_one_place() -> None:
    fake = FakeDiscordClient()
    places: dict[str, Any]
    for places in (
        {},
        {"all_dms": False},
        {"channel_id": CHANNEL_ID, "server_id": SERVER_ID},
        {"channel_id": CHANNEL_ID, "all_dms": True},
        {"server_id": SERVER_ID, "all_dms": True},
    ):
        is_error, text = call(fake, "search_messages", query="x", **places)
        assert is_error and "exactly one" in text
    assert not call(fake, "search_messages", query="x", server_id=SERVER_ID)[0]
    assert fake.arguments == {"server_id": SERVER_ID}


def test_a_search_of_all_dms_names_each_one() -> None:
    fake = FakeDiscordClient()
    page = Conversation(AllDirectChannels(), (replace(MESSAGE, channel=CHANNEL),), False)
    fake.result = SearchResult(page, total=7)
    is_error, text = call(fake, "search_messages", all_dms=True, query="text", has="link")
    status, block = text.split("The block below", 1)
    assert not is_error
    assert fake.arguments["all_dms"] and fake.arguments["has"] == "link"
    assert "reported 7 matches" in status and "can include messages that are not shown" in status
    assert "# Several DMs" in block and f"Alex in DM with Alex (channel {CHANNEL_ID})" in block
    assert f"https://discord.com/channels/@me/{CHANNEL_ID}/9" in block


def test_search_reports_the_filters_it_used() -> None:
    fake = FakeDiscordClient()
    arguments = {"has": "image", "mentions": "me", "pinned": False, "attachment_extension": ".PNG"}
    is_error, text = call(fake, "search_messages", channel_id=CHANNEL_ID, **arguments)
    assert not is_error
    assert (
        "Searched: without a query, author=any, has=image, mentions=me, pinned=false, "
        "attachment_extension=.PNG, after=any"
    ) in text
    assert fake.arguments.items() >= arguments.items()
    assert "applied by this program" not in text

    fake.result = SearchResult(fake.conversation, scan=HistoryScan(1, None, complete=True))
    _, text = call(fake, "search_messages", channel_id=CHANNEL_ID, has="image")
    assert "has=image filter was applied by this program" in text

    for bad in ({"has": "poem"}, {"mentions": "alex"}, {"attachment_extension": "a b"}):
        assert call(fake, "search_messages", channel_id=CHANNEL_ID, **bad)[0]


def test_recent_mentions_say_what_they_cover() -> None:
    fake = FakeDiscordClient()
    mention = replace(MESSAGE, channel=GENERAL)
    fake.conversation = Conversation(None, (mention,), False, True, "9", "Stopped early.")
    is_error, text = call(fake, "recent_mentions", include_everyone=False)
    status, block = text.split("The block below", 1)
    assert not is_error
    assert "Mentions shown: 1" in status and "past week" in status
    assert "all servers, role mentions included, @everyone and @here left out" in status
    assert "PARTIAL RESULT: Stopped early." in status and "next_cursor: 9" in status
    assert f"in #general (channel {GENERAL.id}) of Club (server {SERVER_ID})" in block
    assert f"https://discord.com/channels/{SERVER_ID}/{GENERAL.id}/9" in block

    fake.conversation = Conversation(SERVER, (), False)
    _, text = call(fake, "recent_mentions", server_id=SERVER_ID, include_roles=False, limit=5)
    assert "No mentions to show." in text and f"server {SERVER_ID}, role mentions left" in text
    assert fake.arguments == {
        "server_id": SERVER_ID,
        "before": None,
        "limit": 5,
        "include_roles": False,
        "include_everyone": True,
    }


def test_server_and_channel_lists() -> None:
    fake = FakeDiscordClient()
    assert f"- Club | server {SERVER_ID}" in call(fake, "list_servers")[1]

    _, text = call(fake, "list_channels", server_id=SERVER_ID)
    assert f"- #general | channel {GENERAL.id} | text | category Main" in text
    assert "Threads are not shown" in text

    _, text = call(fake, "list_channels", server_id=SERVER_ID, channel_id=GENERAL.id)
    assert "Active threads shown: 1" in text and "There may be more active" in text
    assert "Archived ones are not shown" in text
    assert f'- thread "plans" | channel {THREAD.id}' in text

    fake.thread_error = RequestRejectedError("Discord denied access (403).")
    is_error, text = call(fake, "list_channels", server_id=SERVER_ID, channel_id=GENERAL.id)
    assert not is_error
    assert "threads could not be listed: Discord denied access" in text and "#general" in text


def test_channels_of_unsupported_types_are_reported() -> None:
    fake = FakeDiscordClient()
    assert "not supported" not in call(fake, "list_channels", server_id=SERVER_ID)[1]

    fake.server_channels = ChannelList((GENERAL,), (99, 98, 99))
    _, text = call(fake, "list_channels", server_id=SERVER_ID)
    assert "Readable channels: 1." in text and "#general" in text
    assert "type is not supported: 3 (Discord type 98, 99)." in text

    fake.server_channels = ChannelList((), (99,))
    _, text = call(fake, "list_channels", server_id=SERVER_ID)
    assert "no readable channels" in text and "not supported: 1 (Discord type 99)." in text


def test_archived_threads_are_marked() -> None:
    fake = FakeDiscordClient()
    arguments = {"server_id": SERVER_ID, "channel_id": GENERAL.id, "include_archived": True}
    _, text = call(fake, "list_channels", **arguments)
    status, block = text.split("The block below", 1)
    assert "Active threads shown: 1." in status and "Archived threads shown: 1" in status
    assert "PARTIAL RESULT: Stopped." in status and "There may be more archived" in status
    assert "more active" not in status and "old" not in status
    assert f'- thread "plans" | channel {THREAD.id} | public_thread | last' in block
    assert f'plans" | channel {THREAD.id} | public_thread | archived | last' in block

    is_error, text = call(fake, "list_channels", server_id=SERVER_ID, include_archived=True)
    assert is_error and "needs a channel_id" in text


def test_context_marks_the_message() -> None:
    fake = FakeDiscordClient()
    target = "300000000000000001"
    fake.conversation = Conversation(
        CHANNEL,
        tuple(
            Message(id, ALEX, False, datetime(2026, 12, 20, tzinfo=UTC), "hi")
            for id in ("200000000000000001", target)
        ),
        forward=True,
    )
    _, text = call(fake, "get_message_context", channel_id=CHANNEL_ID, message_id=target)
    assert "Messages before: 1. Messages after: 0." in text
    assert f">> [2026-12-20 01:00] Alex (id:{target})" in text


@pytest.mark.parametrize(
    "arguments",
    [
        {"channel_id": "alex"},
        {"channel_id": CHANNEL_ID, "limit": 501},
        {"channel_id": CHANNEL_ID, "after": "yesterday"},
    ],
)
def test_bad_arguments_are_rejected(arguments: dict[str, Any]) -> None:
    assert call(FakeDiscordClient(), "read_messages", **arguments)[0]


def test_errors_and_logs_never_contain_message_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeDiscordClient()
    call(fake, "read_messages", channel_id=CHANNEL_ID)
    assert "read_messages ok, 1 results" in caplog.text

    fake.error = ClientError("Not found on Discord (404).")
    is_error, text = call(fake, "read_messages", channel_id=CHANNEL_ID)
    assert is_error and "404" in text

    fake.error = RuntimeError("private text")
    is_error, text = call(fake, "read_messages", channel_id=CHANNEL_ID)
    assert is_error and "private text" not in text
    assert "RuntimeError" in caplog.text and "private text" not in caplog.text
