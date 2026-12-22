"""Tests for the MCP tools, through a real MCP client and a fake client.py."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from mcp import Client

from discord_mcp.client import ClientError
from discord_mcp.models import Conversation, DirectChannel, Message, Person
from discord_mcp.server import create_server

CHANNEL_ID = "100000000000000001"
ALEX = Person("200000000000000002", "alex", "Alex")
CHANNEL = DirectChannel(CHANNEL_ID, False, None, (ALEX,), datetime(2026, 12, 20, tzinfo=UTC))
MESSAGE = Message("9", ALEX, False, datetime(2026, 12, 20, tzinfo=UTC), "private text")


class FakeDiscordClient:
    def __init__(self) -> None:
        self.channels = [CHANNEL, CHANNEL]
        self.conversation = Conversation(CHANNEL, (MESSAGE,), forward=True)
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
    assert {tool.name for tool in tools} == {"list_dms", "find_dm", "read_messages"}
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
        CHANNEL, (MESSAGE,), True, True, "9", partial_reason="Stopped early.", omitted=2
    )
    is_error, text = call(fake, "read_messages", channel_id=CHANNEL_ID, after="2026-12-20")
    status, block = text.split("The block below", 1)
    assert not is_error
    assert "PARTIAL RESULT: Stopped early." in status
    assert "has_more: true" in status and "next_cursor: 9" in status
    assert "after set to next_cursor" in status
    assert "excluded in the config: 2" in status
    assert "private text" in block
    assert fake.arguments["after"] == datetime(2026, 12, 19, 23, tzinfo=UTC)


def test_an_empty_result_says_what_was_searched() -> None:
    fake = FakeDiscordClient()
    fake.conversation = Conversation(CHANNEL, (), forward=True)
    _, text = call(fake, "read_messages", channel_id=CHANNEL_ID, after="2026-12-20")
    assert "No messages to show for after=2026-12-20, before=any (Europe/Madrid)" in text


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
