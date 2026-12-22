"""Tests for search and message context, against the simulated Discord API."""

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
from discord_mcp.config import Exclusions

__all__ = ["api"]

NO_JOSE = Exclusions(user_ids=frozenset({str(JOSE)}))


def test_search_returns_the_newest_matches_and_a_cursor(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(100)]
    result = use(lambda client: client.search_messages(str(DM), "message", limit=40))
    assert indexes(result.page.messages) == list(range(60, 100))
    assert result.total == 100 and result.scan is None
    assert result.page.next_cursor == str(message_id(60))

    rest = use(
        lambda client: client.search_messages(str(DM), "message", before=message_id(60), limit=100)
    )
    assert indexes(rest.page.messages) == list(range(60))
    assert not rest.page.has_more


def test_search_filters(api: FakeDiscord) -> None:
    api.messages = [message(index, author=ME if index % 2 else ALEX) for index in range(10)]
    after, before = START + timedelta(hours=3), START + timedelta(hours=8)
    result = use(
        lambda client: client.search_messages(
            str(DM), "message", author_id="me", after=after, before=before
        )
    )
    assert indexes(result.page.messages) == [3, 5, 7]


def attachment(name: str, content_type: str | None = None) -> dict[str, Any]:
    return {"id": "1", "filename": name, "size": 1, "url": "u", "proxy_url": "p"} | (
        {"content_type": content_type} if content_type else {}
    )


def test_filters_are_sent_to_discord(api: FakeDiscord) -> None:
    filters: dict[str, Any] = {"has": "image", "mentions": "me", "pinned": True}
    filters["attachment_extension"] = ".PNG"
    expected = {"has": ["image"], "mentions": [str(ME)], "pinned": "true"} | {
        "attachment_extension": ["png"]
    }
    for search in (
        lambda client: client.search_messages(str(DM), **filters),
        lambda client: client.search_messages(str(GENERAL), **filters),
        lambda client: client.search_server(str(SERVER), **filters),
    ):
        use(search)
        assert api.params.items() >= expected.items()
        assert "content" not in api.params and "author_id" not in api.params

    use(lambda client: client.search_messages(str(DM), pinned=False))
    assert api.params["pinned"] == "false"


def test_a_search_needs_a_query_or_a_filter(api: FakeDiscord) -> None:
    for search in (
        lambda client: client.search_messages(str(DM)),
        lambda client: client.search_server(str(SERVER)),
    ):
        with pytest.raises(ClientError, match="at least one filter"):
            use(search)
    assert api.requests == []
    use(lambda client: client.search_messages(str(DM), after=START))


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"has": "link"}, [1]),
        ({"has": "image"}, [2, 3, 8]),
        ({"has": "video"}, [4]),
        ({"has": "sound"}, [5]),
        ({"has": "file"}, [2, 3, 5, 8]),
        ({"has": "embed"}, [4]),
        ({"has": "sticker"}, [6]),
        ({"mentions": "me"}, [7]),
        ({"mentions": str(ALEX)}, []),
        ({"pinned": True}, [7]),
        ({"pinned": False, "has": "image"}, [2, 3, 8]),
        ({"attachment_extension": ".png"}, [2, 8]),
        ({"attachment_extension": "png", "query": "message 2"}, [2]),
    ],
)
def test_a_scan_applies_the_same_filters(
    api: FakeDiscord, filters: dict[str, Any], expected: list[int]
) -> None:
    api.search_error = 403
    forwarded = {
        "type": 0,
        "content": "",
        "embeds": [],
        "attachments": [attachment("c.png")],
        "timestamp": START.isoformat(),
        "edited_timestamp": None,
    }
    api.messages = [
        message(0),
        message(1, content="see HTTPS://example.com 1"),
        message(2, attachments=[attachment("a.PNG", "image/png")]),
        message(3, attachments=[attachment("b.jpg")]),
        message(4, embeds=[{"type": "video"}]),
        message(5, attachments=[attachment("voice.ogg", "audio/ogg")]),
        message(6, sticker_items=[{"id": "9", "name": "Cat", "format_type": 1}]),
        message(7, mentions=[USERS[ME]], pinned=True),
        message(
            8,
            message_reference={"type": 1, "message_id": "77", "channel_id": "78"},
            message_snapshots=[{"message": forwarded}],
        ),
    ]
    result = use(lambda client: client.search_messages(str(DM), **filters))
    assert result.scan is not None and result.scan.complete
    assert indexes(result.page.messages) == expected


def test_search_stops_when_bounds_are_inclusive(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(3)]
    # Discord sending back the cursor message must not cause a repeat or a loop.
    api.search_extra = {"messages": [[message(2)]], "total_results": 1}
    result = use(lambda client: client.search_messages(str(DM), "x", before=message_id(2)))
    assert result.page.messages == () and not result.page.has_more


@pytest.mark.parametrize("matches", [0, 5])
def test_incomplete_discord_results_are_labeled(api: FakeDiscord, matches: int) -> None:
    api.messages = [message(index) for index in range(matches)]
    api.unreturned_matches = 3
    result = use(lambda client: client.search_messages(str(DM), "message"))
    assert len(result.page.messages) == matches
    assert "did not return them" in (result.page.partial_reason or "")


def test_indexing_is_labeled(api: FakeDiscord) -> None:
    api.search_extra = {"doing_deep_historical_index": True}
    result = use(lambda client: client.search_messages(str(DM), "message"))
    assert "still indexing" in (result.page.partial_reason or "")


@pytest.mark.parametrize("status", [202, 400, 403, 404, 500])
def test_history_is_scanned_when_search_is_unavailable(api: FakeDiscord, status: int) -> None:
    api.search_error = status
    api.messages = [message(index) for index in range(250)]
    api.messages[20]["content"] = "Mañana hay REUNIÓN 20"
    result = use(lambda client: client.search_messages(str(DM), "reunion manana"))
    assert indexes(result.page.messages) == [20]
    assert result.scan is not None and result.scan.complete
    assert result.scan.messages == 250 and result.scan.back_to == START
    assert not result.page.has_more


def test_scan_respects_dates_and_continues_from_its_cursor(api: FakeDiscord) -> None:
    api.search_error = 403
    api.messages = [message(index) for index in range(250)]
    after = START + timedelta(hours=100)
    seen: list[int] = []
    before = message_id(200)
    while True:
        page = use(
            lambda client, before=before: client.search_messages(  # type: ignore[misc]
                str(DM), "message", after=after, before=before, limit=30
            )
        ).page
        seen = indexes(page.messages) + seen
        if not page.has_more:
            break
        before = int(page.next_cursor or 0)
    assert seen == list(range(100, 200))


def test_scan_cap_is_reported(api: FakeDiscord) -> None:
    api.search_error = 403
    api.messages = [message(index) for index in range(1200)]
    result = use(lambda client: client.search_messages(str(DM), "absent"), max_requests=50)
    assert result.scan is not None
    assert result.scan.messages == 1000 and not result.scan.complete
    assert result.page.has_more and result.page.next_cursor == str(message_id(200))
    assert "1000 messages" in (result.page.partial_reason or "")


def test_scan_stops_at_the_request_limit(api: FakeDiscord) -> None:
    api.search_error = 403
    api.messages = [message(index) for index in range(1200)]
    result = use(lambda client: client.search_messages(str(DM), "absent"))
    assert len(api.requests) == 10
    assert "limit of 10 requests" in (result.page.partial_reason or "")


@pytest.mark.parametrize("status", [401, 429])
def test_no_scan_after_a_rejected_session_or_a_rate_limit(api: FakeDiscord, status: int) -> None:
    api.search_error = status
    with pytest.raises(AccessHaltedError if status == 401 else ClientError):
        use(lambda client: client.search_messages(str(DM), "x"))
    assert api.requests[-1].endswith("/messages/search")


def test_exclusions_apply_to_search_and_context(api: FakeDiscord) -> None:
    api.messages = [message(1), message(2, author=JOSE)]
    for search_error in (None, 403):
        api.search_error = search_error
        result = use(lambda client: client.search_messages(str(DM), "message"), NO_JOSE)
        assert indexes(result.page.messages) == [1] and result.page.omitted == 1

    context = use(lambda client: client.get_message_context(str(DM), str(message_id(1))), NO_JOSE)
    assert indexes(context.messages) == [1] and context.omitted == 1

    for action in (
        lambda client: client.search_messages(str(GROUP), "x"),
        lambda client: client.search_messages(str(DM), "x", author_id=str(JOSE)),
        lambda client: client.search_messages(str(DM), mentions=str(JOSE)),
        lambda client: client.search_server(str(SERVER), mentions=str(JOSE)),
        lambda client: client.get_message_context(str(GROUP), str(message_id(1))),
        lambda client: client.get_message_context(str(DM), str(message_id(2))),
    ):
        with pytest.raises(ClientError, match="excluded"):
            use(action, NO_JOSE)


def test_context_surrounds_the_message(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(50)]
    context = use(lambda client: client.get_message_context(str(DM), str(message_id(20)), around=3))
    assert indexes(context.messages) == [17, 18, 19, 20, 21, 22, 23]
    first = use(lambda client: client.get_message_context(str(DM), str(message_id(0)), around=3))
    assert indexes(first.messages) == [0, 1, 2, 3]


def test_context_of_a_missing_message(api: FakeDiscord) -> None:
    api.messages = [message(1)]
    with pytest.raises(ClientError, match="not in this channel"):
        use(lambda client: client.get_message_context(str(DM), str(message_id(5))))
