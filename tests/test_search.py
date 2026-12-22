"""Tests for search and message context, against the simulated Discord API."""

from datetime import timedelta

import pytest
from test_reading import (
    ALEX,
    DM,
    GROUP,
    JOSE,
    ME,
    START,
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
    with pytest.raises(ClientError, match="not in this conversation"):
        use(lambda client: client.get_message_context(str(DM), str(message_id(5))))
