"""Tests for the [allow] section, against the simulated Discord API."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from test_mentions import mention
from test_reading import (
    ALEX,
    DM,
    GENERAL,
    GROUP,
    JOSE,
    SERVER,
    THREAD,
    FakeDiscord,
    api,
    indexes,
    message,
    message_id,
    use,
)

from discord_mcp.client import ClientError, DiscordClient
from discord_mcp.config import Allowances, Exclusions

__all__ = ["api"]

type Action = Callable[[DiscordClient], Awaitable[Any]]

NOTHING = Allowances()
ONLY_DM = Allowances(dm_ids=frozenset({str(DM)}))
ONLY_GROUP = Allowances(dm_ids=frozenset({str(GROUP)}))
ONLY_SERVER = Allowances(server_ids=frozenset({str(SERVER)}))


def channel_actions(channel: int) -> list[Action]:
    return [
        lambda client: client.read_messages(str(channel)),
        lambda client: client.search_messages(str(channel), "message"),
        lambda client: client.get_message_context(str(channel), str(message_id(1))),
    ]


SERVER_ACTIONS: list[Action] = [
    lambda client: client.list_channels(str(SERVER)),
    lambda client: client.list_threads(str(SERVER), str(GENERAL)),
    lambda client: client.search_server(str(SERVER), "message"),
    lambda client: client.recent_mentions(str(SERVER)),
]


def test_only_allowed_places_are_listed(api: FakeDiscord) -> None:
    for allow, dms, servers in (
        (None, [GROUP, DM], ["Attic", "Club"]),
        (NOTHING, [], []),
        (ONLY_DM, [DM], []),
        (ONLY_SERVER, [], ["Club"]),
    ):
        found = use(lambda client: client.list_dms(), allow=allow)
        assert [int(channel.id) for channel in found] == dms
        found = use(lambda client: client.find_dms("alex"), allow=allow)
        assert [int(channel.id) for channel in found] == dms
        assert [s.name for s in use(lambda c: c.list_servers(), allow=allow)] == servers


def test_dms_outside_the_list_are_refused_everywhere(api: FakeDiscord) -> None:
    api.messages = [message(1)]
    for allow in (NOTHING, ONLY_GROUP, ONLY_SERVER):
        for action in channel_actions(DM):
            with pytest.raises(ClientError, match=r"DM is not in the \[allow\]"):
                use(action, allow=allow)
    assert not any("messages" in request for request in api.requests)
    for action in channel_actions(DM):
        use(action, allow=ONLY_DM)


@pytest.mark.parametrize("channel", [GENERAL, THREAD])
def test_servers_outside_the_list_are_refused_everywhere(api: FakeDiscord, channel: int) -> None:
    api.messages = [message(1, channel_id=str(channel))]
    for allow in (NOTHING, ONLY_DM):
        for action in [*SERVER_ACTIONS, *channel_actions(channel)]:
            with pytest.raises(ClientError, match=r"server is not in the \[allow\]"):
                use(action, allow=allow)
    assert not any("messages" in request for request in api.requests)
    for action in [*SERVER_ACTIONS, *channel_actions(channel)]:
        use(action, allow=ONLY_SERVER)


def test_a_server_id_does_not_allow_a_dm_or_the_reverse(api: FakeDiscord) -> None:
    swapped = Allowances(dm_ids=frozenset({str(SERVER)}), server_ids=frozenset({str(DM)}))
    assert use(lambda client: client.list_dms(), allow=swapped) == []
    assert use(lambda client: client.list_servers(), allow=swapped) == []


def test_exclusions_win_over_the_allowed_list(api: FakeDiscord) -> None:
    allow = Allowances(frozenset({str(DM), str(GROUP)}), frozenset({str(SERVER)}))
    no_jose = Exclusions(user_ids=frozenset({str(JOSE)}))
    found = use(lambda client: client.list_dms(), no_jose, allow=allow)
    assert [int(channel.id) for channel in found] == [DM]

    both = Exclusions(dm_ids=frozenset({str(DM)}), server_ids=frozenset({str(SERVER)}))
    for action in [*channel_actions(DM), *SERVER_ACTIONS]:
        with pytest.raises(ClientError, match="excluded"):
            use(action, both, allow=allow)

    api.mentions = [mention(1, GENERAL), mention(2, DM, False)]
    page = use(lambda client: client.recent_mentions(), both, allow=allow)
    assert page.messages == () and page.omitted == 2


@pytest.mark.parametrize("known", [True, False])
def test_mentions_come_only_from_allowed_places(api: FakeDiscord, known: bool) -> None:
    api.mentions = [
        mention(1, GENERAL, known),
        mention(2, DM, False),
        mention(3, GROUP, False),
    ]
    for allow, expected in (
        (NOTHING, []),
        (ONLY_SERVER, [1]),
        (ONLY_DM, [2]),
        (ONLY_GROUP, [3]),
    ):
        page = use(lambda client: client.recent_mentions(), allow=allow)
        assert indexes(page.messages) == expected
        assert page.omitted == 3 - len(expected)


def test_mentions_from_an_unidentified_place_are_not_shown(api: FakeDiscord) -> None:
    api.mentions = [mention(1, DM, False, author=ALEX), mention(2, GENERAL, False)]
    api.refused = {DM, GENERAL}
    allow = Allowances(frozenset({str(DM)}), frozenset({str(SERVER)}))
    page = use(lambda client: client.recent_mentions(), allow=allow)
    assert page.messages == ()
    assert "could not be identified: 2" in (page.partial_reason or "")
