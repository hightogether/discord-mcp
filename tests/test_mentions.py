"""Tests for recent mentions, against the simulated Discord API."""

from typing import Any

import pytest
from test_reading import (
    ALEX,
    DM,
    GENERAL,
    GROUP,
    JOSE,
    SECRET,
    SERVER,
    STAFF_ONLY,
    THREAD,
    FakeDiscord,
    api,
    indexes,
    message,
    message_id,
    server_channel,
    use,
)

from discord_mcp.client import AccessHaltedError, ClientError, DiscordClient
from discord_mcp.config import Exclusions
from discord_mcp.formatting import render_transcript
from discord_mcp.models import DirectChannel, Server, ServerChannel

__all__ = ["api"]

UNKNOWN = 400000000000000007


def mention(index: int, channel: int, known: bool = True, **changes: Any) -> dict[str, Any]:
    """Build a mention. When it is not known, Discord does not say which server it is from."""
    if known:
        changes["guild_id"] = str(SERVER)
    return message(index, channel_id=str(channel), **changes)


def origins(messages: Any) -> list[tuple[str | None, str | None]]:
    return [(m.channel.name, m.channel.server.name) for m in messages]


@pytest.mark.parametrize("known", [True, False])
def test_mentions_name_their_server_and_channel(api: FakeDiscord, known: bool) -> None:
    member: dict[str, Any] = {"roles": [], "nick": "Lex", "joined_at": None, "flags": 0}
    api.mentions = [
        mention(1, GENERAL, known, member=member),
        mention(2, THREAD, known),
        mention(3, STAFF_ONLY, known),
        mention(4, GENERAL, known),
    ]
    page = use(lambda client: client.recent_mentions())
    assert page.channel is None and not page.has_more and page.partial_reason is None
    assert indexes(page.messages) == [1, 2, 3, 4]
    assert origins(page.messages) == [
        ("general", "Club"),
        ("plans", "Club"),
        ("staff", "Club"),
        ("general", "Club"),
    ]
    assert api.requests[:3] == [
        "GET /users/@me",
        "GET /users/@me/mentions",
        "GET /users/@me/guilds",
    ]
    # When the server is known, one request names all its channels except the thread.
    assert len(api.requests) == (5 if known else 6)
    assert all(request.startswith("GET ") for request in api.requests)


def test_mention_options_are_sent_to_discord(api: FakeDiscord) -> None:
    use(lambda client: client.recent_mentions())
    assert api.params == {"limit": 26, "roles": "true", "everyone": "true"}

    api.mentions = [mention(1, GENERAL, known=False)]
    page = use(
        lambda client: client.recent_mentions(
            str(SERVER), include_roles=False, include_everyone=False, limit=5
        )
    )
    assert api.params == {
        "limit": 6,
        "roles": "false",
        "everyone": "false",
        "guild_id": SERVER,
    }
    assert page.channel == Server(str(SERVER), "Club")
    assert origins(page.messages) == [("general", "Club")]


def test_mentions_continue_from_the_cursor_and_reuse_names(api: FakeDiscord) -> None:
    api.mentions = [mention(index, GENERAL) for index in range(130)]

    async def read(client: DiscordClient) -> Any:
        first = await client.recent_mentions(limit=100)
        before = len(api.requests)
        rest = await client.recent_mentions(before=int(first.next_cursor or 0), limit=100)
        return first, rest, api.requests[before:]

    first, rest, requests = use(read)
    assert indexes(first.messages) == list(range(30, 130)) and first.has_more
    assert first.next_cursor == str(message_id(30))
    assert indexes(rest.messages) == list(range(30)) and not rest.has_more
    assert requests == ["GET /users/@me/mentions"]


@pytest.mark.parametrize("known", [True, False])
def test_exclusions_apply_to_mentions(api: FakeDiscord, known: bool) -> None:
    api.mentions = [
        mention(1, GENERAL, known, content="club 1"),
        mention(2, DM, False),
        mention(3, GROUP, False, content="trip 3"),
        mention(4, DM, False, author=JOSE, content="jose 4"),
    ]
    no_server = Exclusions(server_ids=frozenset({str(SERVER)}))
    no_jose = Exclusions(user_ids=frozenset({str(JOSE)}))
    no_dm = Exclusions(dm_ids=frozenset({str(DM)}))
    for exclude, expected in ((no_server, [2, 3, 4]), (no_jose, [1, 2]), (no_dm, [1, 3])):
        page = use(lambda client: client.recent_mentions(), exclude)
        assert indexes(page.messages) == expected
        assert page.omitted == 4 - len(expected)
    api.requests.clear()
    with pytest.raises(ClientError, match="server is excluded"):
        use(lambda client: client.recent_mentions(str(SERVER)), no_server)
    assert api.requests == []


def test_direct_mentions_name_the_conversation(api: FakeDiscord) -> None:
    api.mentions = [mention(1, DM, known=False)]
    page = use(lambda client: client.recent_mentions())
    assert isinstance(page.messages[0].channel, DirectChannel)
    text = render_transcript(page, None, links=True)  # type: ignore[arg-type]
    assert f"Alex in DM with Alex (channel {DM})" in text
    assert f"https://discord.com/channels/@me/{DM}/{message_id(1)}" in text


def test_missing_names_are_reported(api: FakeDiscord) -> None:
    api.mentions = [mention(1, GENERAL)]
    # Login and the mentions themselves.
    page = use(lambda client: client.recent_mentions(), max_requests=2)
    origin = page.messages[0].channel
    assert isinstance(origin, ServerChannel) and origin.name is None
    assert origin.server == Server(str(SERVER), None)
    assert "names are missing" in (page.partial_reason or "") and not page.has_more


def test_mentions_without_a_checked_server_are_never_shown(api: FakeDiscord) -> None:
    api.mentions = [mention(1, STAFF_ONLY, False), mention(2, GENERAL, False)]
    # Login, mentions, server names and one channel.
    page = use(lambda client: client.recent_mentions(), max_requests=4)
    assert indexes(page.messages) == [2]
    assert page.has_more and page.next_cursor == str(message_id(2))
    assert "Older mentions were not looked at" in (page.partial_reason or "")

    with pytest.raises(ClientError, match="limit of 3 requests"):
        use(lambda client: client.recent_mentions(), max_requests=3)

    api.refused = {GENERAL}
    page = use(lambda client: client.recent_mentions())
    assert indexes(page.messages) == [1] and not page.has_more
    assert "could not be identified: 1" in (page.partial_reason or "")


def test_a_refused_channel_keeps_its_id(api: FakeDiscord) -> None:
    api.mentions = [mention(1, SECRET)]
    api.refused = {SECRET}
    page = use(lambda client: client.recent_mentions())
    assert origins(page.messages) == [(None, "Club")]


def test_unknown_channel_types_do_not_break_the_server_lookup(api: FakeDiscord) -> None:
    api.server_channels.append(server_channel(UNKNOWN, "mystery", type=99))
    api.mentions = [mention(1, GENERAL), mention(2, UNKNOWN)]
    page = use(lambda client: client.recent_mentions())
    assert origins(page.messages) == [("general", "Club"), ("mystery", "Club")]
    assert page.partial_reason is None and len(api.requests) == 4


def test_unknown_channel_types_do_not_stop_the_channel_lookup(api: FakeDiscord) -> None:
    api.server_channels.append(server_channel(UNKNOWN, "mystery", type=99))
    # The newest mention is looked up first.
    api.mentions = [mention(1, GENERAL, False), mention(2, UNKNOWN, False)]
    page = use(lambda client: client.recent_mentions())
    # Without its server, the config cannot be applied to the other one.
    assert origins(page.messages) == [("general", "Club")] and not page.has_more
    assert "could not be identified: 1" in (page.partial_reason or "")

    api.mentions = [mention(1, UNKNOWN)]
    page = use(lambda client: client.recent_mentions())
    assert origins(page.messages) == [(None, "Club")] and page.partial_reason is None


def test_a_rejected_session_stops_the_lookup(api: FakeDiscord) -> None:
    api.mentions = [mention(1, GENERAL, author=ALEX)]
    api.fail_after = 2

    async def read(client: DiscordClient) -> Any:
        page = await client.recent_mentions()
        with pytest.raises(AccessHaltedError):
            await client.recent_mentions()
        return page

    page = use(read)
    assert "official Discord app" in (page.partial_reason or "")
    assert len(api.requests) == 3
