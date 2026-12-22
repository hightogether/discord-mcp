"""Tests for the search across every DM, against the simulated Discord API."""

from datetime import timedelta
from typing import Any

import pytest
from test_reading import (
    ALEX,
    DM,
    GENERAL,
    GROUP,
    JOSE,
    ME,
    SERVER,
    START,
    USERS,
    FakeDiscord,
    api,
    indexes,
    message,
    message_id,
    use,
)

from discord_mcp.client import AccessHaltedError, ClientError
from discord_mcp.config import Allowances, Exclusions
from discord_mcp.formatting import render_transcript
from discord_mcp.models import AllDirectChannels

__all__ = ["api"]

SEARCH = "POST /users/@me/messages/search/tabs"
CLOSED = 100000000000000009


def closed_dm(**changes: Any) -> dict[str, Any]:
    return {"id": str(CLOSED), "type": 1, "recipients": [USERS[JOSE]]} | changes


def test_each_match_names_its_dm_and_has_a_link(api: FakeDiscord) -> None:
    api.messages = [message(1), message(2, channel_id=str(GROUP), author=JOSE)]
    result = use(lambda client: client.search_dms("message"))
    assert result.page.channel == AllDirectChannels() and result.total == 2
    assert indexes(result.page.messages) == [1, 2] and not result.page.has_more
    text = render_transcript(result.page, None, links=True)  # type: ignore[arg-type]
    assert f"Alex in DM with Alex (channel {DM})" in text
    assert f'José in Group DM "Road trip" with Alex, José (channel {GROUP})' in text
    assert f"https://discord.com/channels/@me/{GROUP}/{message_id(2)}" in text
    assert api.requests == ["GET /users/@me", "GET /users/@me/channels", SEARCH]


def test_filters_go_in_the_body(api: FakeDiscord) -> None:
    use(
        lambda client: client.search_dms(
            "hi",
            author_id="me",
            has="image",
            mentions=str(ALEX),
            pinned=False,
            attachment_extension=".PNG",
            after=message_id(1),
            before=message_id(9),
        )
    )
    assert api.body == {
        "tabs": {
            "messages": {
                "content": "hi",
                "author_id": [str(ME)],
                "has": ["image"],
                "mentions": [str(ALEX)],
                "pinned": False,
                "attachment_extension": ["png"],
                "limit": 25,
                "min_id": str(message_id(1)),
                "max_id": str(message_id(9)),
            }
        },
        "track_exact_total_hits": True,
    }
    with pytest.raises(ClientError, match="at least one filter"):
        use(lambda client: client.search_dms())


def test_pages_continue_from_the_cursor(api: FakeDiscord) -> None:
    api.messages = [
        message(index, channel_id=str(GROUP if index % 2 else DM)) for index in range(60)
    ]
    first = use(lambda client: client.search_dms("message", limit=40)).page
    assert indexes(first.messages) == list(range(20, 60))
    assert first.has_more and first.next_cursor == str(message_id(20))
    rest = use(lambda client: client.search_dms("message", before=message_id(20), limit=40)).page
    assert indexes(rest.messages) == list(range(20)) and not rest.has_more


def test_incomplete_results_are_labeled(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(60)]
    # Login, the DMs and one page.
    page = use(lambda client: client.search_dms("message", limit=60), max_requests=3).page
    assert len(page.messages) == 25 and page.next_cursor == str(message_id(35))
    assert "limit of 3 requests" in (page.partial_reason or "")

    api.search_extra = {"doing_deep_historical_index": True}
    page = use(lambda client: client.search_dms("message", after=START + timedelta(hours=50))).page
    assert "still indexing" in (page.partial_reason or "")


def test_dms_hidden_by_the_config_are_left_out(api: FakeDiscord) -> None:
    api.messages = [
        message(1),
        message(2, channel_id=str(GROUP)),
        message(3, author=JOSE),
        message(4, channel_id=str(CLOSED)),
    ]
    api.search_channels = [closed_dm()]
    for exclude, allow, expected in (
        (None, None, [1, 2, 3, 4]),
        (Exclusions(dm_ids=frozenset({str(DM)})), None, [2, 4]),
        (Exclusions(user_ids=frozenset({str(JOSE)})), None, [1]),
        (None, Allowances(), []),
        (None, Allowances(dm_ids=frozenset({str(CLOSED)})), [4]),
        (
            Exclusions(dm_ids=frozenset({str(DM)})),
            Allowances(dm_ids=frozenset({str(DM), str(GROUP)})),
            [2],
        ),
    ):
        result = use(lambda client: client.search_dms("message"), exclude, allow=allow)
        assert indexes(result.page.messages) == expected
        assert result.page.omitted == 4 - len(expected)
        assert result.total == 4 and result.page.partial_reason is None

    with pytest.raises(ClientError, match="user is excluded"):
        use(
            lambda client: client.search_dms("x", author_id=str(JOSE)),
            Exclusions(user_ids=frozenset({str(JOSE)})),
        )


@pytest.mark.parametrize(
    "channels",
    [
        [],
        [{"id": str(CLOSED), "type": 1}],
        [closed_dm(recipients=[])],
        [{"id": str(CLOSED), "type": 3}],
        [{"id": str(CLOSED), "type": 0, "guild_id": str(SERVER), "recipients": []}],
    ],
)
def test_messages_from_an_unidentified_dm_are_never_shown(
    api: FakeDiscord, channels: list[dict[str, Any]]
) -> None:
    api.messages = [message(1), message(2, channel_id=str(CLOSED), content="hidden message 2")]
    api.search_channels = channels
    page = use(lambda client: client.search_dms("message")).page
    assert indexes(page.messages) == [1] and page.omitted == 0
    assert "could not be identified: 1" in (page.partial_reason or "")
    assert "hidden" not in repr(page)


def test_a_server_message_is_never_shown_as_a_dm(api: FakeDiscord) -> None:
    api.messages = [message(1, channel_id=str(GENERAL))]
    assert use(lambda client: client.search_dms("message")).page.messages == ()


@pytest.mark.parametrize("status", [202, 400, 403, 404, 500])
def test_a_refused_search_does_not_read_history(api: FakeDiscord, status: int) -> None:
    api.search_error = status
    with pytest.raises(ClientError, match="Search one of them instead"):
        use(lambda client: client.search_dms("x"))
    assert api.requests[-1] == SEARCH and len(api.requests) == 3


def test_a_rejected_session_stops_the_search(api: FakeDiscord) -> None:
    api.search_error = 401
    with pytest.raises(AccessHaltedError):
        use(lambda client: client.search_dms("x"))


def test_an_unexpected_answer_is_reported(
    api: FakeDiscord, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "_search", lambda params: {"messages": []})
    with pytest.raises(ClientError, match="unexpected format"):
        use(lambda client: client.search_dms("x"))
