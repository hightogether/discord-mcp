"""Tests for the reading methods of client.py, against a simulated Discord API."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord.http import HTTPClient, Route
from discord.utils import time_snowflake

from discord_mcp.client import AccessHaltedError, ClientError, DiscordClient
from discord_mcp.config import Allowances, Config, Exclusions, Limits
from discord_mcp.models import EmbedField

START = datetime(2026, 12, 1, tzinfo=UTC)
DM, GROUP = 100000000000000001, 100000000000000002
SERVER, STAFF = 300000000000000001, 300000000000000002
GENERAL, SECRET, STAFF_ONLY = 400000000000000001, 400000000000000002, 400000000000000003
FORUM, CATEGORY, VOICE = 400000000000000004, 400000000000000005, 400000000000000006
THREAD = 500000000000000001
ME, ALEX, JOSE = 200000000000000001, 200000000000000002, 200000000000000003


def user(id: int, name: str) -> dict[str, Any]:
    return {
        "id": str(id),
        "username": name,
        "global_name": name.title(),
        "discriminator": "0",
        "avatar": None,
    }


USERS = {ME: user(ME, "daniel"), ALEX: user(ALEX, "alex"), JOSE: user(JOSE, "josé")}


def message_id(index: int) -> int:
    """Message number `index` is sent that many hours after START."""
    return time_snowflake(START + timedelta(hours=index))


def message(index: int, author: int = ALEX, **changes: Any) -> dict[str, Any]:
    return {
        "id": str(message_id(index)),
        "channel_id": str(DM),
        "author": USERS[author],
        "content": f"message {index}",
        "timestamp": (START + timedelta(hours=index)).isoformat(),
        "edited_timestamp": None,
        "tts": False,
        "mention_everyone": False,
        "mentions": [],
        "mention_roles": [],
        "attachments": [],
        "embeds": [],
        "pinned": False,
        "type": 0,
    } | changes


def role(id: int, name: str, *allowed: str) -> dict[str, Any]:
    permissions = discord.Permissions(**dict.fromkeys(allowed, True))
    return {"id": str(id), "name": name, "permissions": str(permissions.value), "position": 0} | {
        "color": 0,
        "hoist": False,
        "managed": False,
        "mentionable": False,
    }


def server_channel(id: int, name: str, type: int = 0, **changes: Any) -> dict[str, Any]:
    return {
        "id": str(id),
        "type": type,
        "guild_id": str(SERVER),
        "name": name,
        "position": 0,
        "parent_id": None,
        "permission_overwrites": [],
        "bitrate": 64000,
        "user_limit": 0,
    } | changes


def thread(id: int, name: str, archived: bool = False) -> dict[str, Any]:
    return {
        "id": str(id),
        "type": 11,
        "guild_id": str(SERVER),
        "parent_id": str(GENERAL),
        "owner_id": str(ALEX),
        "name": name,
        "last_message_id": str(message_id(5)),
        "message_count": 1,
        "member_count": 1,
        "rate_limit_per_user": 0,
        "thread_metadata": {
            "archived": archived,
            "auto_archive_duration": 1440,
            "archive_timestamp": START.isoformat(),
            "locked": False,
        },
    }


VIEW = str(discord.Permissions(view_channel=True).value)
HIDDEN = {"id": str(SERVER), "type": 0, "allow": "0", "deny": VIEW}
FOR_STAFF = {"id": str(STAFF), "type": 0, "allow": VIEW, "deny": "0"}


class FakeDiscord:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.requests: list[str] = []
        self.fail_after: int | None = None
        self.search_error: int | None = None
        self.search_extra: dict[str, Any] = {}
        # What Discord says about the DMs of the results of a search over all of them.
        self.search_channels: list[dict[str, Any]] = []
        self.unreturned_matches = 0
        self.mentions: list[dict[str, Any]] = []
        self.refused: set[int] = set()
        self.params: dict[str, Any] = {}
        self.body: dict[str, Any] = {}
        self.member_error = False
        self.thread_error = False
        self.archived_thread_error: int | None = None
        self.ignore_archived = False
        self.threads = [thread(THREAD, "plans")]
        self.server_channels = [
            server_channel(GENERAL, "general", parent_id=str(CATEGORY), position=1),
            server_channel(SECRET, "secret", permission_overwrites=[HIDDEN]),
            server_channel(STAFF_ONLY, "staff", permission_overwrites=[HIDDEN, FOR_STAFF]),
            server_channel(FORUM, "help", type=15, parent_id=str(CATEGORY)),
            server_channel(CATEGORY, "Main", type=4),
            server_channel(VOICE, "Lounge", type=2),
        ]
        self.channels = [
            {"id": str(DM), "type": 1, "recipients": [USERS[ALEX]], "last_message_id": "5"},
            {
                "id": str(GROUP),
                "type": 3,
                "name": "Road trip",
                "owner_id": str(ALEX),
                "recipients": [USERS[ALEX], USERS[JOSE]],
                "last_message_id": str(message_id(1)),
            },
        ]

    async def request(self, route: Route, **kwargs: Any) -> Any:
        path = route.url.split("/api/v9")[-1]
        self.requests.append(f"{route.method} {path}")
        if self.fail_after is not None and len(self.requests) > self.fail_after:
            raise discord.HTTPException(SimpleNamespace(status=401, reason="x"), "x")
        if path == "/users/@me":
            return USERS[ME]
        if path == "/users/@me/guilds":
            return [{"id": str(SERVER), "name": "Club"}, {"id": "9", "name": "Attic"}]
        if path == f"/guilds/{SERVER}":
            return {
                "id": str(SERVER),
                "name": "Club",
                "owner_id": str(ALEX),
                "roles": [
                    role(SERVER, "@everyone", "view_channel", "read_message_history"),
                    role(STAFF, "staff"),
                ],
                "emojis": [],
                "features": [],
            }
        if path == f"/guilds/{SERVER}/members/{ME}":
            if self.member_error:
                response: Any = SimpleNamespace(status=403, reason="x")
                raise discord.Forbidden(response, "x")
            return {"user": USERS[ME], "roles": [str(STAFF)], "joined_at": START.isoformat()} | {
                "flags": 0
            }
        if path == f"/guilds/{SERVER}/channels":
            return self.server_channels
        if path.endswith("/threads/search"):
            if self.thread_error:
                response = SimpleNamespace(status=403, reason="x")
                raise discord.Forbidden(response, "x")
            self.params = kwargs["params"]
            archived = self.params["archived"] == "true"
            if archived and self.archived_thread_error:
                response = SimpleNamespace(status=self.archived_thread_error, reason="x")
                raise discord.HTTPException(response, "x")
            threads = [
                item
                for item in self.threads
                if self.ignore_archived or item["thread_metadata"]["archived"] == archived
            ]
            offset = self.params["offset"]
            page = threads[offset : offset + self.params["limit"]]
            return {"threads": page, "has_more": offset + len(page) < len(threads)}
        if path == "/users/@me/mentions":
            self.params = kwargs["params"]
            return self._history(self.params, self.mentions)
        if path == "/users/@me/channels":
            return self.channels
        if path == "/users/@me/messages/search/tabs":
            if self.search_error is not None:
                response = SimpleNamespace(status=self.search_error, reason="x")
                raise discord.HTTPException(response, "x")
            assert route.method == "POST" and "params" not in kwargs
            self.body = kwargs["json"]
            self.params = self.body["tabs"]["messages"]
            result = self._search(self.params)
            deep = result.pop("doing_deep_historical_index", False)
            tab = result | {"channels": self.search_channels, "cursor": {}, "time_spent_ms": 1}
            return {"doing_deep_historical_index": deep, "tabs": {"messages": tab}}
        if path.endswith("/messages/search"):
            if self.search_error is not None:
                response = SimpleNamespace(status=self.search_error, reason="x")
                raise discord.HTTPException(response, "x")
            self.params = dict(kwargs["params"])
            return self._search(self.params)
        if path.endswith("/messages"):
            return self._history(kwargs["params"], self.messages)
        for channel in [*self.channels, *self.server_channels, *self.threads]:
            if path == f"/channels/{channel['id']}":
                if int(channel["id"]) in self.refused:
                    response = SimpleNamespace(status=403, reason="x")
                    raise discord.Forbidden(response, "x")
                return channel
        raise AssertionError(f"Unexpected request: {path}")

    def _history(
        self, params: dict[str, Any], messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Like Discord: newest first, and `after` returns the ones closest to it."""
        ordered = sorted(messages, key=lambda item: int(item["id"]))
        if "around" in params:
            target, side = int(params["around"]), params["limit"] // 2
            older = [item for item in ordered if int(item["id"]) < target][-side:]
            newer = [item for item in ordered if int(item["id"]) >= target][: side + 1]
            return (older + newer)[::-1]
        if "after" in params:
            later = [item for item in ordered if int(item["id"]) > int(params["after"])]
            return later[: params["limit"]][::-1]
        if "before" in params:
            ordered = [item for item in ordered if int(item["id"]) < int(params["before"])]
        return ordered[-params["limit"] :][::-1]

    def _search(self, params: dict[str, Any]) -> dict[str, Any]:
        matches = [
            item
            for item in sorted(self.messages, key=lambda item: -int(item["id"]))
            if params.get("content", "").casefold() in item["content"].casefold()
            and item["author"]["id"] in params.get("author_id", [item["author"]["id"]])
            and int(params.get("min_id", 0)) < int(item["id"])
            and int(item["id"]) < int(params.get("max_id", 2**63))
        ]
        return {
            "total_results": len(matches) + self.unreturned_matches,
            "messages": [[item] for item in matches[: params["limit"]]],
        } | self.search_extra


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeDiscord:
    fake = FakeDiscord()
    # As a static method, so that the client instance is not passed to it.
    monkeypatch.setattr(HTTPClient, "request", staticmethod(fake.request))
    return fake


def use[T](
    action: Callable[[DiscordClient], Awaitable[T]],
    exclude: Exclusions | None = None,
    max_requests: int = 10,
    allow: Allowances | None = None,
) -> T:
    async def run() -> T:
        config = Config(exclude or Exclusions(), Limits(0, max_requests), allow)
        async with DiscordClient(config, lambda: "token") as client:
            return await action(client)

    return asyncio.run(run())


def indexes(messages: Any) -> list[int]:
    return [int(item.content.split()[-1]) for item in messages]


def test_list_dms_is_sorted_by_activity_and_cached(api: FakeDiscord) -> None:
    async def twice(client: DiscordClient) -> Any:
        await client.list_dms()
        return await client.list_dms()

    channels = use(twice)
    assert [channel.id for channel in channels] == [str(GROUP), str(DM)]
    assert channels[0].name == "Road trip"
    assert channels[0].last_activity == START + timedelta(hours=1)
    assert api.requests == ["GET /users/@me", "GET /users/@me/channels"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [("ALEX", [GROUP, DM]), ("jose", [GROUP]), ("road", [GROUP]), ("nobody", [])],
)
def test_find_dms(api: FakeDiscord, query: str, expected: list[int]) -> None:
    channels = use(lambda client: client.find_dms(query))
    assert [int(channel.id) for channel in channels] == expected


def test_newest_messages_come_first_and_the_cursor_goes_back(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(250)]
    page = use(lambda client: client.read_messages(str(DM), limit=120))
    assert indexes(page.messages) == list(range(130, 250))
    assert page.has_more and not page.forward
    assert page.next_cursor == str(message_id(130))

    cursor = int(page.next_cursor)
    rest = use(lambda client: client.read_messages(str(DM), before=cursor, limit=130))
    assert indexes(rest.messages) == list(range(130))
    assert not rest.has_more and rest.next_cursor is None


def test_a_date_range_is_read_forward_without_gaps(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(400)]
    after, before = START + timedelta(hours=10), START + timedelta(hours=300)
    seen: list[int] = []
    bound: datetime | int = after
    for _ in range(10):
        page = use(
            lambda client, bound=bound: client.read_messages(  # type: ignore[misc]
                str(DM), after=bound, before=before, limit=100
            )
        )
        seen += indexes(page.messages)
        if not page.has_more:
            break
        assert page.next_cursor is not None
        bound = int(page.next_cursor)
    assert seen == list(range(10, 300))


def test_exactly_the_limit_has_no_more(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(100)]
    assert not use(lambda client: client.read_messages(str(DM), limit=100)).has_more


def test_the_request_limit_gives_a_labeled_partial_result(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(500)]
    # Login, channel and one page.
    page = use(lambda client: client.read_messages(str(DM), limit=300), max_requests=3)
    assert len(api.requests) == 3
    assert indexes(page.messages) == list(range(400, 500))
    assert page.has_more and page.next_cursor == str(message_id(400))
    assert "limit of 3 requests" in (page.partial_reason or "")


def test_a_rejected_session_keeps_what_was_read_and_stops(api: FakeDiscord) -> None:
    api.messages = [message(index) for index in range(500)]
    api.fail_after = 3

    async def read_then_list(client: DiscordClient) -> Any:
        page = await client.read_messages(str(DM), limit=300)
        with pytest.raises(AccessHaltedError):
            await client.list_dms()
        return page

    page = use(read_then_list)
    assert len(page.messages) == 100
    assert "official Discord app" in (page.partial_reason or "")
    assert len(api.requests) == 4


@pytest.mark.parametrize(
    "exclude",
    [Exclusions(dm_ids=frozenset({str(GROUP)})), Exclusions(user_ids=frozenset({str(JOSE)}))],
)
def test_excluded_conversations_are_hidden(api: FakeDiscord, exclude: Exclusions) -> None:
    assert [c.id for c in use(lambda client: client.list_dms(), exclude)] == [str(DM)]
    assert use(lambda client: client.find_dms("road"), exclude) == []
    with pytest.raises(ClientError, match="excluded"):
        use(lambda client: client.read_messages(str(GROUP)), exclude)
    assert not any("messages" in request for request in api.requests)


def test_excluded_people_are_removed_from_other_conversations(api: FakeDiscord) -> None:
    hidden = message(1, author=JOSE, content="hidden text")
    api.messages = [
        hidden,
        message(
            2,
            content=f"hi <@{JOSE}>",
            mentions=[USERS[JOSE]],
            type=19,
            message_reference={"message_id": hidden["id"], "channel_id": str(DM)},
            referenced_message=hidden,
        ),
    ]
    page = use(
        lambda client: client.read_messages(str(DM)), Exclusions(user_ids=frozenset({str(JOSE)}))
    )
    assert page.omitted == 1
    assert "hidden text" not in repr(page) and "jos" not in repr(page).casefold()
    assert page.messages[0].content == "hi @[excluded user]"
    assert page.messages[0].reply is not None and page.messages[0].reply.text is None


def test_message_details(api: FakeDiscord) -> None:
    original = message(1, content="are we on?")
    attachment = {
        "id": "1",
        "filename": "map.png",
        "content_type": "image/png",
        "size": 245760,
        "url": "u",
        "proxy_url": "p",
    }
    snapshot = {
        "message": {
            "type": 0,
            "content": "old news",
            "embeds": [],
            "attachments": [attachment],
            "timestamp": START.isoformat(),
            "edited_timestamp": None,
        }
    }
    api.messages = [
        original,
        message(
            2,
            author=ME,
            content=f"yes <@{ALEX}> <:wave:{DM}>",
            mentions=[USERS[ALEX]],
            type=19,
            message_reference={"message_id": original["id"], "channel_id": str(DM)},
            referenced_message=original,
            embeds=[{"type": "link", "title": "A page"}],
            sticker_items=[{"id": "9", "name": "Cat", "format_type": 1}],
        ),
        message(
            3,
            content="",
            message_reference={"type": 1, "message_id": "77", "channel_id": "78"},
            message_snapshots=[snapshot],
        ),
    ]
    _, reply, forward = use(lambda client: client.read_messages(str(DM))).messages
    assert reply.is_me
    assert reply.content == "yes @Alex :wave:"
    assert reply.reply is not None and reply.reply.text == "are we on?"
    assert (reply.embeds[0].kind, reply.embeds[0].title) == ("link", "A page")
    assert reply.stickers == ("Cat",)
    assert forward.forwarded == "old news" and forward.reply is None
    assert forward.attachments[0].name == "map.png"


def test_reactions_edits_embeds_and_polls_need_no_extra_requests(api: FakeDiscord) -> None:
    def poll(**changes: Any) -> dict[str, Any]:
        yes = {"text": "Yes", "emoji": {"id": None, "name": "🍕"}}
        return {
            "question": {"text": "Pizza?"},
            "answers": [
                {"answer_id": 1, "poll_media": yes},
                {"answer_id": 2, "poll_media": {"text": "No"}},
            ],
            "expiry": (START + timedelta(days=9)).isoformat(),
            "allow_multiselect": False,
            "layout_type": 1,
        } | changes

    counts = [{"id": 1, "count": 3, "me_voted": True}]
    result = {
        "poll_question_text": "Pizza?",
        "victor_answer_id": "1",
        "victor_answer_text": "Yes",
        "victor_answer_votes": "3",
        "total_votes": "4",
    }
    finished = message(3, poll=poll(results={"is_finalized": True, "answer_counts": counts}))
    api.messages = [
        message(
            1,
            edited_timestamp=START.isoformat(),
            reactions=[
                {"emoji": {"id": None, "name": "👍"}, "count": 3, "me": False},
                {"emoji": {"id": str(DM), "name": "wave"}, "count": 2, "me": True},
                {"emoji": {"id": str(DM), "name": None}, "count": 1, "me": False},
            ],
            embeds=[
                {
                    "type": "rich",
                    "title": "News",
                    "description": f"by <@{ALEX}> and <@{JOSE}>",
                    "url": "https://example.com",
                    "author": {"name": "Monitor"},
                    "footer": {"text": "v1"},
                    "fields": [{"name": "Owner", "value": f"<@{ALEX}>, <@{JOSE}>"}, {}],
                }
            ],
            mentions=[USERS[ALEX]],
        ),
        message(2, poll=poll()),
        finished,
        message(
            4,
            type=46,
            embeds=[
                {
                    "type": "poll_result",
                    "fields": [{"name": k, "value": v, "inline": False} for k, v in result.items()],
                }
            ],
            message_reference={"message_id": finished["id"], "channel_id": str(DM)},
            referenced_message=finished,
        ),
    ]
    first, unknown, final, notice = use(
        lambda client: client.read_messages(str(DM)), Exclusions(user_ids=frozenset({str(JOSE)}))
    ).messages
    assert first.edited and not unknown.edited
    assert [(r.emoji, r.count) for r in first.reactions] == [
        ("👍", 3),
        (":wave:", 2),
        ("[deleted emoji]", 1),
    ]
    assert first.embeds[0].description == "by @Alex and @[excluded user]"
    assert first.embeds[0].url == "https://example.com"
    assert (first.embeds[0].author, first.embeds[0].footer) == ("Monitor", "v1")
    assert first.embeds[0].fields == (
        EmbedField("Owner", "@Alex, @[excluded user]"),
        EmbedField("", ""),
    )
    assert unknown.poll is not None and final.poll is not None
    assert [(a.text, a.votes) for a in unknown.poll.answers] == [("🍕 Yes", None), ("No", None)]
    assert [a.votes for a in final.poll.answers] == [3, 0] and final.poll.final
    assert notice.embeds[0].title == "Pizza?" and notice.embeds[0].fields == ()
    assert notice.embeds[0].description == "winner: Yes, votes: 3 of 4"
    assert api.requests[-1].endswith("/messages") and len(api.requests) == 3


def test_reversed_ranges_are_refused(api: FakeDiscord) -> None:
    with pytest.raises(ClientError, match="earlier"):
        use(
            lambda client: client.read_messages(
                str(DM), after=START + timedelta(days=1), before=START
            )
        )


def test_only_get_requests_are_sent(api: FakeDiscord) -> None:
    api.messages = [message(1)]
    use(lambda client: client.read_messages(str(DM)))
    assert all(request.startswith("GET ") for request in api.requests)
