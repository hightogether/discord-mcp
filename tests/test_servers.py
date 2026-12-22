"""Tests for servers, channels and threads, against the simulated Discord API."""

import pytest
from test_reading import (
    CATEGORY,
    DM,
    FORUM,
    GENERAL,
    JOSE,
    ME,
    SECRET,
    SERVER,
    STAFF,
    STAFF_ONLY,
    THREAD,
    FakeDiscord,
    api,
    indexes,
    message,
    message_id,
    server_channel,
    thread,
    use,
)

from discord_mcp.client import ClientError, DiscordClient, RequestRejectedError
from discord_mcp.config import Exclusions
from discord_mcp.models import Server

__all__ = ["api"]

UNKNOWN = 400000000000000007
NO_SERVER = Exclusions(server_ids=frozenset({str(SERVER)}))


def test_list_servers(api: FakeDiscord) -> None:
    assert [s.name for s in use(lambda client: client.list_servers())] == ["Attic", "Club"]
    assert [s.name for s in use(lambda client: client.list_servers(), NO_SERVER)] == ["Attic"]


def test_only_readable_channels_are_listed_in_order(api: FakeDiscord) -> None:
    listed = use(lambda client: client.list_channels(str(SERVER)))
    # "secret" is hidden, "Lounge" needs the connect permission, and "Main" is a category.
    assert [(c.name, c.kind, c.category) for c in listed.channels] == [
        ("staff", "text", None),
        ("help", "forum", "Main"),
        ("general", "text", "Main"),
    ]
    assert listed.unsupported_types == ()
    assert len(api.requests) == 4


def test_a_channel_of_an_unknown_type_does_not_hide_the_others(api: FakeDiscord) -> None:
    expected = use(lambda client: client.list_channels(str(SERVER))).channels
    api.requests.clear()
    unknown = server_channel(UNKNOWN, "mystery", type=99, parent_id=str(CATEGORY))
    api.server_channels.insert(2, unknown)
    listed = use(lambda client: client.list_channels(str(SERVER)))
    assert listed.channels == expected and listed.unsupported_types == (99,)
    assert len(api.requests) == 4

    api.messages = [message(1, channel_id=str(GENERAL)), message(2, channel_id=str(UNKNOWN))]
    result = use(lambda client: client.search_server(str(SERVER), "message"))
    assert result.page.channel == Server(str(SERVER), "Club")
    assert [m.channel.name for m in result.page.messages if m.channel] == ["general", None]


def test_the_type_of_an_unsupported_channel_is_reported(api: FakeDiscord) -> None:
    api.server_channels.append(server_channel(UNKNOWN, "mystery", type=99))
    with pytest.raises(ClientError, match="Unknown channel type 99"):
        use(lambda client: client.read_messages(str(UNKNOWN)))


def test_active_threads_are_listed_for_one_channel(api: FakeDiscord) -> None:
    api.threads = [thread(THREAD + index, f"t{index}") for index in range(30)]
    api.threads[3] = thread(THREAD + 3, "old", archived=True)
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL)))
    assert found.channel.name == "general"
    assert len(found.threads) == 29 and not found.has_more
    assert found.threads[0].kind == "public_thread"
    assert api.params["archived"] == "false"


@pytest.mark.parametrize("ignored", [False, True])
def test_archived_threads_are_listed_when_asked_for(api: FakeDiscord, ignored: bool) -> None:
    # Discord ignoring the parameter must not mix up or repeat threads.
    api.ignore_archived = ignored
    api.threads = [thread(THREAD + index, f"t{index}", archived=index >= 2) for index in range(40)]
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL)))
    assert [t.name for t in found.threads] == ["t0", "t1"]
    assert found.has_more_archived is None

    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL), True))
    assert [t.name for t in found.threads] == [f"t{index}" for index in range(40)]
    assert [t.archived for t in found.threads] == [False] * 2 + [True] * 38
    assert not found.has_more and found.has_more_archived is False
    assert api.params["archived"] == "true"


def test_archived_threads_of_a_forum(api: FakeDiscord) -> None:
    api.threads = [thread(THREAD, "solved", archived=True)]
    found = use(lambda client: client.list_threads(str(SERVER), str(FORUM), True))
    assert found.channel.kind == "forum" and [t.name for t in found.threads] == ["solved"]
    assert api.requests[-1] == f"GET /channels/{FORUM}/threads/search"


def test_missing_archived_threads_are_reported(api: FakeDiscord) -> None:
    api.threads = [thread(THREAD + index, f"t{index}", archived=index > 0) for index in range(200)]
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL), True))
    assert len(found.threads) == 101 and found.has_more_archived and not found.has_more
    assert found.partial_reason is None

    # Login, three requests for the server, one page of active threads and one of archived ones.
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL), True), max_requests=6)
    assert len(found.threads) == 26 and found.has_more_archived
    assert "limit of 6 requests" in (found.partial_reason or "")

    api.archived_thread_error = 403
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL), True))
    assert [t.name for t in found.threads] == ["t0"] and found.has_more_archived
    assert "403" in (found.partial_reason or "")


def test_thread_list_problems_are_reported(api: FakeDiscord) -> None:
    api.threads = [thread(THREAD + index, f"t{index}") for index in range(300)]
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL)))
    assert len(found.threads) == 100 and found.has_more

    # Login, three requests for the server and one page.
    found = use(lambda client: client.list_threads(str(SERVER), str(GENERAL)), max_requests=5)
    assert len(found.threads) == 25 and found.has_more and found.partial_reason

    api.thread_error = True
    with pytest.raises(RequestRejectedError):
        use(lambda client: client.list_threads(str(SERVER), str(GENERAL)))
    with pytest.raises(ClientError, match="not a readable channel"):
        use(lambda client: client.list_threads(str(SERVER), str(SECRET)))


@pytest.mark.parametrize("channel", [GENERAL, THREAD])
def test_server_channels_and_threads_can_be_read(api: FakeDiscord, channel: int) -> None:
    api.messages = [message(index, channel_id=str(channel)) for index in range(30)]
    page = use(lambda client: client.read_messages(str(channel), limit=10))
    assert indexes(page.messages) == list(range(20, 30)) and page.has_more
    context = use(lambda client: client.get_message_context(str(channel), str(message_id(5)), 1))
    assert indexes(context.messages) == [4, 5, 6]


@pytest.mark.parametrize(("channel", "reason"), [(FORUM, "forum"), (CATEGORY, "no messages")])
def test_channels_without_messages_are_refused(api: FakeDiscord, channel: int, reason: str) -> None:
    with pytest.raises(ClientError, match=reason):
        use(lambda client: client.read_messages(str(channel)))


def test_one_channel_is_searched_through_its_server(api: FakeDiscord) -> None:
    api.messages = [message(1, channel_id=str(GENERAL))]
    result = use(lambda client: client.search_messages(str(GENERAL), "message"))
    assert indexes(result.page.messages) == [1]
    assert api.requests[-1] == f"GET /guilds/{SERVER}/messages/search"
    assert api.params["channel_id"] == [GENERAL]


def test_server_search_names_the_channels(api: FakeDiscord) -> None:
    api.messages = [
        message(1, channel_id=str(GENERAL)),
        message(2, channel_id=str(THREAD), author=ME),
    ]
    api.search_extra = {"threads": api.threads}
    result = use(lambda client: client.search_server(str(SERVER), "message"))
    assert result.page.channel == Server(str(SERVER), "Club")
    assert [m.channel.name for m in result.page.messages if m.channel] == ["general", "plans"]
    mine = use(lambda client: client.search_server(str(SERVER), "message", author_id="me"))
    assert indexes(mine.page.messages) == [2]


def test_server_search_survives_without_channel_names(api: FakeDiscord) -> None:
    api.messages = [message(1, channel_id=str(GENERAL))]
    api.member_error = True
    result = use(lambda client: client.search_server(str(SERVER), "message"))
    origin = result.page.messages[0].channel
    assert origin is not None and origin.id == str(GENERAL) and origin.name is None


def test_a_refused_server_search_does_not_read_history(api: FakeDiscord) -> None:
    api.search_error = 403
    with pytest.raises(ClientError, match="one of its channels"):
        use(lambda client: client.search_server(str(SERVER), "x"))
    assert not any(request.endswith("/messages") for request in api.requests)


def test_channel_and_role_mentions_use_known_names(api: FakeDiscord) -> None:
    content = f"<#{GENERAL}> <@&{STAFF}> <#{SECRET}>"
    api.messages = [message(1, channel_id=str(STAFF_ONLY), content=content)]

    async def read(client: DiscordClient) -> str:
        await client.list_channels(str(SERVER))
        return (await client.read_messages(str(STAFF_ONLY))).messages[0].content

    assert use(read) == f"#general @staff [channel {SECRET}]"


def test_an_excluded_server_is_refused_everywhere(api: FakeDiscord) -> None:
    api.messages = [message(1, channel_id=str(GENERAL))]
    for action in (
        lambda client: client.list_channels(str(SERVER)),
        lambda client: client.list_threads(str(SERVER), str(GENERAL)),
        lambda client: client.search_server(str(SERVER), "x"),
        lambda client: client.search_messages(str(GENERAL), "x"),
        lambda client: client.read_messages(str(GENERAL)),
        lambda client: client.read_messages(str(THREAD)),
        lambda client: client.get_message_context(str(GENERAL), str(message_id(1))),
    ):
        with pytest.raises(ClientError, match="server is excluded"):
            use(action, NO_SERVER)
    assert not any("messages" in request for request in api.requests)


def test_excluded_people_are_removed_from_server_results(api: FakeDiscord) -> None:
    api.messages = [
        message(1, channel_id=str(GENERAL)),
        message(2, channel_id=str(GENERAL), author=JOSE, content="message hidden 2"),
    ]
    exclude = Exclusions(user_ids=frozenset({str(JOSE)}))
    result = use(lambda client: client.search_server(str(SERVER), "message"), exclude)
    page = use(lambda client: client.read_messages(str(GENERAL)), exclude)
    for shown in (result.page, page):
        assert indexes(shown.messages) == [1] and shown.omitted == 1
        assert "hidden" not in repr(shown)
    with pytest.raises(ClientError, match="user is excluded"):
        use(lambda client: client.search_server(str(SERVER), "x", author_id=str(JOSE)), exclude)


def test_dms_are_unaffected_by_server_exclusions(api: FakeDiscord) -> None:
    api.messages = [message(1)]
    assert indexes(use(lambda c: c.read_messages(str(DM)), NO_SERVER).messages) == [1]
