"""Read-only Discord access. This is the only module that imports discord.

Only the HTTP API is used. The gateway is never opened, so the account does not
appear online because of this program.
"""

import asyncio
import logging
import mimetypes
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from types import TracebackType
from typing import Any, NoReturn, Self

import discord
from discord.channel import _guild_channel_factory
from discord.enums import try_enum
from discord.http import Route
from discord.utils import Headers, snowflake_time, time_snowflake

from .config import Config
from .keychain import KeychainError
from .limits import (
    MAX_TRANSCRIPT_LENGTH,
    RequestBudget,
    RequestLimitReached,
    RequestsHalted,
    Throttle,
)
from .models import (
    Account,
    AllDirectChannels,
    Attachment,
    ChannelList,
    ContentKind,
    Conversation,
    DirectChannel,
    Embed,
    EmbedField,
    HistoryScan,
    Message,
    Person,
    Poll,
    PollAnswer,
    Reaction,
    Reply,
    SearchResult,
    Server,
    ServerChannel,
    ThreadList,
)
from .state import HaltReason, StateError, StateStore

type PrivateChannel = discord.DMChannel | discord.GroupChannel
type GuildChannel = (
    discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread
)
type ReadableChannel = PrivateChannel | GuildChannel
# Where a mention was written. Server channels are kept as plain data.
type Place = PrivateChannel | ServerChannel

# At DEBUG level the library logs full responses, message text included.
logging.getLogger("discord").setLevel(logging.WARNING)

# Voice is never used, so skip the warning about its missing dependency.
discord.VoiceClient.warn_nacl = False

# Discord's error code for "You need to verify your account".
_VERIFICATION_REQUIRED = 40002

# The library waits out shorter rate limits by itself. It accepts no value below 30.
_MAX_RATE_LIMIT_WAIT = 30.0

_TOKEN_CHANGED = "The stored token has changed or was removed. Start a new session to continue."

_EXCLUDED_CHANNEL = "This channel is excluded in the config."

_CACHE_SECONDS = 60.0
_PAGE_SIZE = 100
MAX_MESSAGES = 500
_SEARCH_PAGE_SIZE = 25
MAX_SEARCH_RESULTS = 100
MAX_MENTIONS = 100
_MAX_SCANNED_MESSAGES = 1000
# With the message itself, both sides fit in one page.
MAX_AROUND = 49
_THREAD_PAGE_SIZE = 25
_MAX_THREADS = 100

_USER_MENTION = re.compile(r"<@!?([0-9]{15,20})>")
_PLACE_MENTION = re.compile(r"<(#|@&)([0-9]{15,20})>")
_CUSTOM_EMOJI = re.compile(r"<a?(:\w+:)[0-9]{15,20}>")
_LINK = re.compile(r"https?://\S", re.IGNORECASE)


class ClientError(Exception):
    """A Discord request failed. The message is safe to show to the user."""


class RequestRejectedError(ClientError):
    """Discord answered with an error other than a rate limit."""


class UnsupportedDataError(ClientError):
    """Discord answered with something that the library cannot represent."""


class AccessHaltedError(ClientError):
    """Requests are stopped, in every session, until the owner allows them again."""


@dataclass(frozen=True, slots=True)
class _Filters:
    """What a search looks for. Every part that is given must match."""

    query: str | None
    author_id: str | None
    has: ContentKind | None
    mentions: str | None
    pinned: bool | None
    extension: str | None

    def to_params(self) -> dict[str, Any]:
        """Return the parameters of Discord's own search."""
        params: dict[str, Any] = {}
        if self.query is not None:
            params["content"] = self.query
        if self.author_id is not None:
            params["author_id"] = [self.author_id]
        if self.has is not None:
            params["has"] = [self.has]
        if self.mentions is not None:
            params["mentions"] = [self.mentions]
        if self.pinned is not None:
            params["pinned"] = self.pinned
        if self.extension is not None:
            params["attachment_extension"] = [self.extension]
        return params

    def match(self, message: discord.Message) -> bool:
        """Apply the same filters to a message read from the history."""
        sources = _sources(message)
        if self.author_id is not None and str(message.author.id) != self.author_id:
            return False
        if self.mentions is not None and self.mentions not in {
            str(user.id) for user in message.mentions
        }:
            return False
        if self.pinned is not None and message.pinned != self.pinned:
            return False
        if self.has is not None and not any(_has(source, self.has) for source in sources):
            return False
        if self.extension is not None and not any(
            item.filename.lower().endswith(f".{self.extension}")
            for source in sources
            for item in source.attachments
        ):
            return False
        text = _fold("\n".join(source.content for source in sources))
        return all(word in text for word in _fold(self.query or "").split())


@dataclass(frozen=True, slots=True)
class _PlacedMentions:
    """The mentions that may be shown, and what happened with the others."""

    messages: list[Message]
    omitted_ids: list[str]
    unidentified_ids: list[str]
    # How many were dealt with before running out of requests.
    checked: int
    # What went wrong, if anything.
    problem: str | None


@dataclass(frozen=True, slots=True)
class _ServerDetails:
    """A server with its readable channels, as seen by the owner."""

    server: Server
    channels: dict[str, ServerChannel]
    unsupported_types: tuple[int, ...]
    roles: dict[str, str]
    expires: float


async def _skip_third_party_properties(*args: Any, **kwargs: Any) -> NoReturn:
    raise RuntimeError("Third-party property lookup is disabled")


# By default the library asks a server run by its author for client properties. When
# that lookup fails it gets them from Discord and Google instead, so make it fail
# before any request is sent.
Headers.get_api_properties = _skip_third_party_properties  # type: ignore[method-assign]


class DiscordClient:
    """An authenticated, read-only session."""

    def __init__(self, config: Config, token_source: Callable[[], str | None]) -> None:
        # No CAPTCHA handler is given, so a challenge raises CaptchaRequired.
        self._discord = discord.Client(max_ratelimit_timeout=_MAX_RATE_LIMIT_WAIT)
        self._token_source = token_source
        self._exclude = config.exclude
        self._allow = config.allow
        self._max_requests = config.limits.max_requests_per_tool_call
        self._throttle = Throttle(config.limits.min_seconds_between_requests, StateStore())
        self._login_lock = asyncio.Lock()
        self._account: Account | None = None
        # The token of this session, to notice when another one is stored.
        self._token: str | None = None
        self._channels: list[PrivateChannel] = []
        self._channels_expire = 0.0
        self._servers: dict[str, _ServerDetails] = {}
        self._server_names: dict[str, str] = {}
        self._places: dict[str, Place] = {}
        self._places_expire = 0.0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._discord.close()

    async def login(self) -> Account:
        """Check the token over HTTP and return the account it belongs to."""
        return await self._ensure_login(self._budget())

    async def list_dms(self) -> list[DirectChannel]:
        """Return the open DMs and group DMs, most recent first."""
        channels = await self._private_channels(self._budget())
        visible = [channel for channel in channels if self._dm_block(channel) is None]
        visible.sort(key=lambda channel: channel.last_message_id or 0, reverse=True)
        return [_to_direct_channel(channel) for channel in visible]

    async def find_dms(self, query: str) -> list[DirectChannel]:
        """Return the open DMs whose people or group name contain the query."""
        wanted = _fold(query)
        return [
            channel
            for channel in await self.list_dms()
            if any(wanted in _fold(name) for name in _searchable_names(channel))
        ]

    async def list_servers(self) -> list[Server]:
        """Return the servers the owner has joined, by name."""
        budget = self._budget()
        await self._ensure_login(budget)
        guilds = await self._request(budget, lambda: self._discord.fetch_guilds(with_counts=False))
        servers = [
            Server(str(guild.id), guild.name)
            for guild in guilds
            if self._server_block(str(guild.id)) is None
        ]
        return sorted(servers, key=lambda server: _fold(server.name or ""))

    async def list_channels(self, server_id: str) -> ChannelList:
        """Return the channels of a server that the owner can read, in Discord's order."""
        details = await self._server_details(server_id, self._budget())
        return ChannelList(tuple(details.channels.values()), details.unsupported_types)

    async def list_threads(
        self, server_id: str, channel_id: str, include_archived: bool = False
    ) -> ThreadList:
        """Return the active threads of one channel, and optionally the archived ones."""
        budget = self._budget()
        details = await self._server_details(server_id, budget)
        channel = details.channels.get(channel_id)
        if channel is None:
            raise ClientError("That is not a readable channel of this server.")

        threads, has_more, error = await self._find_threads(channel, False, budget)
        if error is not None and not threads:
            raise error
        has_more_archived = None
        if include_archived:
            has_more_archived = True
            # Any failure would most likely repeat, so do not insist after one.
            if error is None:
                archived, has_more_archived, error = await self._find_threads(channel, True, budget)
                threads += archived
        return ThreadList(
            channel, tuple(threads), has_more, str(error) if error else None, has_more_archived
        )

    async def _find_threads(
        self, channel: ServerChannel, archived: bool, budget: RequestBudget
    ) -> tuple[list[ServerChannel], bool, ClientError | None]:
        """Return threads, whether there may be more, and what stopped the listing, if anything."""
        threads: list[ServerChannel] = []
        offset = 0
        has_more = True
        while has_more and offset < _MAX_THREADS:
            # The library has no method for this. Listing every active thread of a server
            # at once is not possible with a user account.
            params = {
                "archived": str(archived).lower(),
                "sort_by": "last_message_time",
                "sort_order": "desc",
                "limit": _THREAD_PAGE_SIZE,
                "offset": offset,
            }
            route = Route("GET", "/channels/{channel_id}/threads/search", channel_id=channel.id)
            send = partial(self._discord.http.request, route, params=params)
            try:
                data = await self._request(budget, send)
            except ClientError as error:
                return threads, True, error
            page = data["threads"]
            found = [_channel_from_data(thread, channel.server) for thread in page]
            # Checked here too, in case Discord ignores the parameter.
            threads += [thread for thread in found if thread.archived == archived]
            offset += len(page)
            has_more = bool(data.get("has_more")) and bool(page)
        return threads, has_more, None

    async def read_messages(
        self,
        channel_id: str,
        after: datetime | int | None = None,
        before: datetime | int | None = None,
        limit: int = 100,
    ) -> Conversation:
        """Read one page of a DM, server channel or thread.

        Bounds are dates or message IDs. `after` includes messages sent at that date;
        `before`, and message IDs in general, are exclusive. With `after`, the page starts
        at the oldest matching message; otherwise it ends at the newest one.
        """
        if not 1 <= limit <= MAX_MESSAGES:
            raise ClientError(f"The limit must be between 1 and {MAX_MESSAGES}.")
        lower, upper = _resolve_bounds(after, before)
        budget = self._budget()
        channel = await self._channel(channel_id, budget)
        forward = lower is not None
        cursor = lower if forward else upper
        found: list[discord.Message] = []
        partial_reason = None
        stopped = False

        # Ask for one message more than needed, to know whether any remain.
        while len(found) <= limit:
            size = min(_PAGE_SIZE, limit + 1 - len(found))
            try:
                page = await self._history_page(channel, size, cursor, forward, budget)
            except ClientError as error:
                if not found:
                    raise
                partial_reason = str(error)
                break
            wanted = [m for m in page if not forward or upper is None or m.id < upper]
            found.extend(wanted)
            if len(page) < size or len(wanted) < len(page):
                break
            cursor = page[-1].id
            if self._fills_a_response(found):
                stopped = True
                break

        has_more = len(found) > limit or partial_reason is not None or stopped
        found = found[:limit]
        next_cursor = found[-1].id if has_more else None
        return self._to_conversation(channel, found, forward, next_cursor, partial_reason)

    async def search_messages(
        self,
        channel_id: str,
        /,
        query: str | None = None,
        author_id: str | None = None,
        after: datetime | int | None = None,
        before: datetime | int | None = None,
        limit: int = 25,
        has: ContentKind | None = None,
        mentions: str | None = None,
        pinned: bool | None = None,
        attachment_extension: str | None = None,
    ) -> SearchResult:
        """Find the newest messages in one channel that match the query and every filter.

        The query matches messages that contain all of its words. It can be left out when
        there is a filter. Bounds work as in read_messages. The author and the mentioned
        user can be "me".
        """
        filters = _Filters(query, author_id, has, mentions, pinned, attachment_extension)
        self._check_search(filters, after, before, limit)
        lower, upper = _resolve_bounds(after, before)
        budget = self._budget()
        channel = await self._channel(channel_id, budget)
        filters = _normalized(filters, await self._ensure_login(budget))
        try:
            return await self._search(channel, filters, lower, upper, limit, budget)
        except RequestRejectedError:
            # Discord's own search is not available here, so look through the history.
            return await self._scan(channel, filters, lower, upper, limit, budget)

    async def search_server(
        self,
        server_id: str,
        /,
        query: str | None = None,
        author_id: str | None = None,
        after: datetime | int | None = None,
        before: datetime | int | None = None,
        limit: int = 25,
        has: ContentKind | None = None,
        mentions: str | None = None,
        pinned: bool | None = None,
        attachment_extension: str | None = None,
    ) -> SearchResult:
        """Like search_messages, but across every readable channel of a server."""
        filters = _Filters(query, author_id, has, mentions, pinned, attachment_extension)
        self._check_search(filters, after, before, limit)
        self._check_server(server_id)
        lower, upper = _resolve_bounds(after, before)
        budget = self._budget()
        filters = _normalized(filters, await self._ensure_login(budget))
        server = Server(server_id, None)
        try:
            return await self._search(server, filters, lower, upper, limit, budget)
        except RequestRejectedError as error:
            raise ClientError(
                f"{error} The server could not be searched. Search one of its channels instead."
            ) from None

    async def search_dms(
        self,
        query: str | None = None,
        author_id: str | None = None,
        after: datetime | int | None = None,
        before: datetime | int | None = None,
        limit: int = 25,
        has: ContentKind | None = None,
        mentions: str | None = None,
        pinned: bool | None = None,
        attachment_extension: str | None = None,
    ) -> SearchResult:
        """Like search_messages, but across every DM and group DM."""
        filters = _Filters(query, author_id, has, mentions, pinned, attachment_extension)
        self._check_search(filters, after, before, limit)
        lower, upper = _resolve_bounds(after, before)
        budget = self._budget()
        filters = _normalized(filters, await self._ensure_login(budget))
        # Fetched before searching, because no result can be shown without knowing its DM.
        await self._private_channels(budget)
        try:
            return await self._search(AllDirectChannels(), filters, lower, upper, limit, budget)
        except RequestRejectedError as error:
            raise ClientError(
                f"{error} The DMs could not be searched all at once. Search one of them instead."
            ) from None

    async def recent_mentions(
        self,
        server_id: str | None = None,
        before: datetime | int | None = None,
        limit: int = 25,
        include_roles: bool = True,
        include_everyone: bool = True,
    ) -> Conversation:
        """Return the newest messages of the past week that mention the owner.

        They come from every server, or from one. Discord does not go further back.
        """
        if not 1 <= limit <= MAX_MENTIONS:
            raise ClientError(f"The limit must be between 1 and {MAX_MENTIONS}.")
        if server_id is not None:
            self._check_server(server_id)
        _, cursor = _resolve_bounds(None, before)
        budget = self._budget()
        await self._ensure_login(budget)
        found: list[dict[str, Any]] = []
        problems = []

        # Ask for one mention more than needed, to know whether any remain.
        while len(found) <= limit:
            size = min(_PAGE_SIZE, limit + 1 - len(found))
            # Not client.recent_mentions(), because it hides the requests it makes and
            # whether Discord said which server each message is from.
            send = partial(
                self._discord.http.get_recent_mentions,
                size,
                before=cursor,
                guild_id=int(server_id) if server_id else None,
                roles=include_roles,
                everyone=include_everyone,
            )
            try:
                data: list[Any] = list(await self._request(budget, send))
            except ClientError as error:
                if not found:
                    raise
                problems.append(str(error))
                break
            page = [item for item in data if cursor is None or int(item["id"]) < cursor]
            page.sort(key=lambda item: int(item["id"]), reverse=True)
            found += page
            if len(data) < size or not page:
                break
            cursor = int(page[-1]["id"])

        has_more = len(found) > limit or bool(problems)
        found = found[:limit]
        placed = await self._place_mentions(found, server_id, budget)
        if placed.problem:
            problems.append(placed.problem)
        if placed.checked < len(found):
            found, has_more = found[: placed.checked], True
        messages = sorted(placed.messages, key=lambda message: int(message.id))
        server = Server(server_id, self._server_names.get(server_id)) if server_id else None
        return Conversation(
            channel=server,
            messages=tuple(messages),
            forward=False,
            has_more=has_more,
            next_cursor=found[-1]["id"] if has_more else None,
            partial_reason=" ".join(problems) or None,
            omitted_ids=tuple(placed.omitted_ids),
            unidentified_ids=tuple(placed.unidentified_ids),
        )

    async def get_message_context(
        self, channel_id: str, message_id: str, around: int = 10
    ) -> Conversation:
        """Read a message with up to `around` messages on each side."""
        if not 1 <= around <= MAX_AROUND:
            raise ClientError(f"`around` must be between 1 and {MAX_AROUND}.")
        budget = self._budget()
        channel = await self._channel(channel_id, budget)
        target = int(message_id)

        async def send() -> list[discord.Message]:
            history = channel.history(limit=2 * around + 1, around=discord.Object(target))
            return [message async for message in history]

        found = await self._request(budget, send)
        message = discord.utils.get(found, id=target)
        if message is None:
            raise ClientError("That message is not in this channel. It may be deleted.")
        if self._is_hidden(message):
            raise ClientError("That message is from a user excluded in the config.")
        return self._to_conversation(channel, found, forward=True)

    # Search

    def _check_search(
        self,
        filters: _Filters,
        after: datetime | int | None,
        before: datetime | int | None,
        limit: int,
    ) -> None:
        if not 1 <= limit <= MAX_SEARCH_RESULTS:
            raise ClientError(f"The limit must be between 1 and {MAX_SEARCH_RESULTS}.")
        if not filters.to_params() and after is None and before is None:
            raise ClientError("Give a query or at least one filter.")
        if self._exclude.user_ids & {filters.author_id, filters.mentions}:
            raise ClientError("This user is excluded in the config.")

    async def _search(
        self,
        target: ReadableChannel | Server | AllDirectChannels,
        filters: _Filters,
        lower: int | None,
        upper: int | None,
        limit: int,
        budget: RequestBudget,
    ) -> SearchResult:
        """Use Discord's own search, newest matches first."""
        found: list[discord.Message] = []
        total: int | None = None
        next_cursor = partial_reason = None
        cursor = upper
        threads: dict[str, Any] = {}
        dms: dict[int, PrivateChannel] = {}
        endpoint: Callable[[dict[str, Any]], Awaitable[Any]]
        # Server channels can only be searched through their server.
        if isinstance(target, AllDirectChannels):
            dms = {channel.id: channel for channel in self._channels}
            endpoint = self._search_all_dms
        elif isinstance(target, Server):
            endpoint = partial(self._discord.http.search_guild, int(target.id))
        elif isinstance(target, discord.DMChannel | discord.GroupChannel):
            endpoint = partial(self._discord.http.search_channel, target.id)
        else:
            endpoint = partial(self._discord.http.search_guild, target.guild.id)
        while True:
            params = filters.to_params()
            params["limit"] = min(_SEARCH_PAGE_SIZE, limit - len(found))
            if lower is not None:
                params["min_id"] = lower
            if cursor is not None:
                params["max_id"] = cursor
            if isinstance(target, Server):
                # Without this, Discord silently leaves age-restricted channels out.
                user = self._discord.user
                if user is not None and user.nsfw_allowed is not None:
                    params["include_nsfw"] = user.nsfw_allowed
            elif not isinstance(
                target, AllDirectChannels | discord.DMChannel | discord.GroupChannel
            ):
                params["channel_id"] = [target.id]
            # Not channel.search(), because it drops the total and the indexing notice.
            if not isinstance(target, AllDirectChannels):
                # In a query string, only text and numbers are possible.
                params = {
                    name: str(value).lower() if isinstance(value, bool) else value
                    for name, value in params.items()
                }
            send = partial(endpoint, params)
            try:
                data = await self._request(budget, send)
            except ClientError as error:
                if not found:
                    raise
                next_cursor, partial_reason = cursor, str(error)
                break

            for item in data.get("channels", []) if isinstance(target, AllDirectChannels) else []:
                # DMs that are closed appear here, but not in the list of open ones.
                if int(item["id"]) not in dms and (channel := self._to_private_channel(item)):
                    dms[channel.id] = channel

            def origin(channel_id: int) -> Any:
                if isinstance(target, Server):
                    return self._discord.get_partial_messageable(
                        channel_id, guild_id=int(target.id)
                    )
                if isinstance(target, AllDirectChannels):
                    return dms.get(channel_id) or self._discord.get_partial_messageable(channel_id)
                return target

            page = [
                self._discord._connection.create_message(
                    channel=origin(int(group[0]["channel_id"])), data=group[0]
                )
                for group in data["messages"]
                if group
            ]
            returned = len(page)
            # Guard against bounds being inclusive, which would repeat a message on each page.
            page = [
                message
                for message in page
                if (cursor is None or message.id < cursor) and (lower is None or message.id > lower)
            ]
            page.sort(key=lambda message: message.id, reverse=True)
            for thread in data.get("threads", []):
                threads[str(thread["id"])] = thread
            matching = data["total_results"]
            if total is None:
                total = matching
            if data.get("doing_deep_historical_index"):
                partial_reason = (
                    "Discord is still indexing these messages. Some matches may be missing."
                )
            if not page:
                if matching > returned:
                    next_cursor = cursor
                    partial_reason = "Discord reported more matches but did not return them."
                break
            found.extend(page)
            cursor = page[-1].id
            if returned >= matching:
                break
            if len(found) >= limit or self._fills_a_response(found):
                next_cursor = cursor
                break
        if isinstance(target, AllDirectChannels):
            page_result = self._to_dms_page(target, found, next_cursor, partial_reason)
        elif isinstance(target, Server):
            page_result = await self._to_server_page(
                target, found, threads, next_cursor, partial_reason, budget
            )
        else:
            page_result = self._to_conversation(target, found, False, next_cursor, partial_reason)
        return SearchResult(page_result, total=total)

    async def _search_all_dms(self, params: dict[str, Any]) -> dict[str, Any]:
        """Send one search over every private channel.

        This is the only POST in this program, and it changes nothing. The library's own
        http.search_user uses another address, which is not publicly documented.
        """
        search = {
            name: str(value) if name in ("min_id", "max_id") else value
            for name, value in params.items()
        }
        # The names of the tabs are fixed, but any of them accepts any filter.
        body = {"tabs": {"messages": search}, "track_exact_total_hits": True}
        route = Route("POST", "/users/@me/messages/search/tabs")
        data: Any = await self._discord.http.request(route, json=body)
        try:
            tab = data["tabs"]["messages"]
            return {
                "messages": tab["messages"],
                "channels": tab.get("channels") or [],
                "total_results": tab["total_results"],
                "doing_deep_historical_index": data.get("doing_deep_historical_index"),
            }
        except (KeyError, TypeError):
            raise ClientError("Discord answered the search in an unexpected format.") from None

    def _to_private_channel(self, data: dict[str, Any]) -> PrivateChannel | None:
        """Read a DM that came with search results, if it says who is in it."""
        user = self._discord.user
        recipients = data.get("recipients")
        if user is None or recipients is None:
            return None
        kind, state = data.get("type"), self._discord._connection
        if kind == discord.ChannelType.private.value and recipients:
            return discord.DMChannel(me=user, state=state, data=data)  # type: ignore[arg-type]
        if kind == discord.ChannelType.group.value:
            return discord.GroupChannel(me=user, state=state, data=data)  # type: ignore[arg-type]
        return None

    def _to_dms_page(
        self,
        target: AllDirectChannels,
        found: list[discord.Message],
        next_cursor: int | None,
        partial_reason: str | None,
    ) -> Conversation:
        """Keep the results whose DM is known and not hidden by the config."""
        messages = []
        omitted, unidentified = [], []
        for message in sorted(found, key=lambda message: message.id):
            channel = message.channel
            if not isinstance(channel, discord.DMChannel | discord.GroupChannel):
                unidentified.append(str(message.id))
            elif self._dm_block(channel) is not None or self._is_hidden(message):
                omitted.append(str(message.id))
            else:
                messages.append(
                    self._to_message(message, _recipients(channel), _to_direct_channel(channel))
                )
        return Conversation(
            channel=target,
            messages=tuple(messages),
            forward=False,
            has_more=next_cursor is not None,
            next_cursor=str(next_cursor) if next_cursor is not None else None,
            partial_reason=partial_reason,
            omitted_ids=tuple(omitted),
            unidentified_ids=tuple(unidentified),
        )

    async def _to_server_page(
        self,
        server: Server,
        found: list[discord.Message],
        threads: dict[str, Any],
        next_cursor: int | None,
        partial_reason: str | None,
        budget: RequestBudget,
    ) -> Conversation:
        """Add the server and channel names to the results of a server search."""
        channels: dict[str, ServerChannel] = {}
        try:
            details = await self._server_details(server.id, budget)
        except ClientError:
            # The matches are still useful with channel IDs alone.
            pass
        else:
            server, channels = details.server, dict(details.channels)
        for id, thread in threads.items():
            channels[id] = _channel_from_data(thread, server)

        allowed = self._visible(found)
        return Conversation(
            channel=server,
            messages=tuple(
                self._to_message(
                    message,
                    [],
                    channels.get(
                        str(message.channel.id),
                        ServerChannel(str(message.channel.id), None, None, server),
                    ),
                )
                for message in allowed
            ),
            forward=False,
            has_more=next_cursor is not None,
            next_cursor=str(next_cursor) if next_cursor is not None else None,
            partial_reason=partial_reason,
            omitted_ids=self._hidden_ids(found),
        )

    async def _scan(
        self,
        channel: ReadableChannel,
        filters: _Filters,
        lower: int | None,
        upper: int | None,
        limit: int,
        budget: RequestBudget,
    ) -> SearchResult:
        """Search by reading the history backwards, up to a fixed number of messages."""
        found: list[discord.Message] = []
        scanned = 0
        cursor = upper
        complete = False
        partial_reason = None
        while (
            not complete
            and partial_reason is None
            and len(found) < limit
            and not self._fills_a_response(found)
        ):
            if scanned >= _MAX_SCANNED_MESSAGES:
                partial_reason = f"Stopped after reading {scanned} messages."
                break
            try:
                page = await self._history_page(channel, _PAGE_SIZE, cursor, False, budget)
            except ClientError as error:
                if not scanned:
                    raise
                partial_reason = str(error)
                break
            complete = len(page) < _PAGE_SIZE
            for message in page:
                if lower is not None and message.id <= lower:
                    complete = True
                    break
                if len(found) == limit:
                    complete = False
                    break
                scanned += 1
                cursor = message.id
                if filters.match(message):
                    found.append(message)
        return SearchResult(
            self._to_conversation(
                channel, found, False, None if complete else cursor, partial_reason
            ),
            scan=HistoryScan(
                messages=scanned,
                back_to=snowflake_time(cursor) if scanned and cursor else None,
                complete=complete,
            ),
        )

    # Mentions

    async def _place_mentions(
        self, found: list[dict[str, Any]], server_id: str | None, budget: RequestBudget
    ) -> _PlacedMentions:
        """Find where each mention was written, and convert those that may be shown."""
        if time.monotonic() >= self._places_expire:
            self._server_names, self._places = {}, {}
            self._places_expire = time.monotonic() + _CACHE_SECONDS

        # Discord may leave the server out of a message. Its channel tells which one it is.
        servers = {item["channel_id"]: item.get("guild_id") or server_id for item in found}
        wanted = [
            channel_id
            for channel_id in dict.fromkeys(
                item["channel_id"]
                for item in found
                if item["author"]["id"] not in self._exclude.user_ids
            )
            if channel_id not in self._exclude.dm_ids
            and ((known := servers[channel_id]) is None or self._server_block(known) is None)
        ]
        problem = await self._find_places(wanted, servers, budget) if wanted else None

        messages: list[Message] = []
        omitted, unidentified = [], []
        checked = len(found)
        for index, item in enumerate(found):
            channel_id = item["channel_id"]
            if channel_id not in wanted or item["author"]["id"] in self._exclude.user_ids:
                omitted.append(item["id"])
                continue
            place = self._places.get(channel_id)
            if place is None and (hint := servers[channel_id]):
                place = ServerChannel(channel_id, None, None, Server(hint, None))
            if place is None:
                # Without its server or DM, the config cannot be applied.
                if problem is None:
                    unidentified.append(item["id"])
                    continue
                if not index:
                    raise ClientError(problem)
                checked = index
                problem = f"{problem} Older mentions were not looked at."
                break
            message = self._to_mention(item, place)
            if message is None:
                omitted.append(item["id"])
            else:
                messages.append(message)
        else:
            if problem:
                problem = f"Some server or channel names are missing: {problem}"
        return _PlacedMentions(messages, omitted, unidentified, checked, problem)

    async def _find_places(
        self, wanted: list[str], servers: dict[str, str | None], budget: RequestBudget
    ) -> str | None:
        """Look up channels and server names with few requests, and return what stopped it.

        A channel that Discord refuses to show, or of an unknown type, is skipped.
        """
        for details in self._servers.values():
            self._places |= {id: details.channels[id] for id in wanted if id in details.channels}
        try:
            if not self._server_names:
                guilds = await self._request(budget, lambda: self._discord.http.get_guilds(False))
                self._server_names = {str(guild["id"]): guild["name"] for guild in guilds}

            # One request names every channel of a server, but not its threads.
            missing = [id for id in wanted if id not in self._places]
            counts = Counter(servers[id] for id in missing)
            for server_id, count in counts.items():
                if server_id is None or count < 2:
                    continue
                send = partial(self._discord.http.get_all_guild_channels, int(server_id))
                try:
                    channels: list[Any] = list(await self._request(budget, send))
                except RequestRejectedError:
                    continue
                server = Server(server_id, None)
                self._places |= {
                    item["id"]: _channel_from_data(item, server)
                    for item in channels
                    if item["id"] in missing
                }

            for id in missing:
                if id in self._places:
                    continue
                fetch = partial(self._discord.fetch_channel, int(id))
                try:
                    channel = await self._request(budget, fetch)
                except (RequestRejectedError, UnsupportedDataError):
                    continue
                if isinstance(channel, discord.DMChannel | discord.GroupChannel):
                    self._places[id] = channel
                else:
                    self._places[id] = _to_server_channel(
                        channel, Server(str(channel.guild.id), None)
                    )
        except ClientError as error:
            return str(error)
        return None

    def _to_mention(self, data: dict[str, Any], place: Place) -> Message | None:
        """Convert one mention, or return None if the config hides its server or DM."""
        create = self._discord._connection.create_message
        if isinstance(place, discord.DMChannel | discord.GroupChannel):
            if self._dm_block(place) is not None:
                return None
            message = create(channel=place, data=data)  # type: ignore[arg-type]
            return self._to_message(message, _recipients(place), _to_direct_channel(place))
        server_id = place.server.id
        if self._server_block(server_id) is not None:
            return None
        channel = self._discord.get_partial_messageable(int(place.id), guild_id=int(server_id))
        message = create(channel=channel, data=data)  # type: ignore[arg-type]
        name = place.server.name or self._server_names.get(server_id)
        return self._to_message(message, [], replace(place, server=Server(server_id, name)))

    # Requests

    def _budget(self) -> RequestBudget:
        return RequestBudget(self._max_requests)

    async def _request[T](self, budget: RequestBudget, send: Callable[[], Awaitable[T]]) -> T:
        """Send one request. Every request to Discord goes through here."""
        try:
            async with self._throttle.slot(budget):
                if self._token is not None and self._token_source() != self._token:
                    raise ClientError(_TOKEN_CHANGED)
                try:
                    return await send()
                except (discord.DiscordException, OSError) as error:
                    # Inside the slot, so that a stop is saved before anyone else's request.
                    # "from None" keeps the request, which carries the token, out of tracebacks.
                    raise self._translate(error) from None
        except RequestLimitReached:
            raise ClientError(
                f"Stopped at the limit of {self._max_requests} requests per tool call."
            ) from None
        except RequestsHalted as error:
            raise AccessHaltedError(str(error)) from None
        except StateError as error:
            raise ClientError(str(error)) from None

    async def _ensure_login(self, budget: RequestBudget) -> Account:
        async with self._login_lock:
            if self._account is None:
                self._token = None
                await self._request(budget, self._login)
                user = self._discord.user
                if user is None:
                    raise ClientError("Discord did not return an account.")
                self._account = Account(id=str(user.id), username=user.name)
            return self._account

    async def _login(self) -> None:
        # Read during the turn, because a new token may be stored while waiting for it.
        self._token = self._token_source()
        if not self._token:
            raise ClientError("No token is stored. Run `dmcp auth set` in a terminal.")
        await self._discord.login(self._token)

    async def _private_channels(self, budget: RequestBudget) -> list[PrivateChannel]:
        await self._ensure_login(budget)
        if time.monotonic() >= self._channels_expire:
            channels = await self._request(budget, self._discord.fetch_private_channels)
            self._channels = [
                channel
                for channel in channels
                if isinstance(channel, discord.DMChannel | discord.GroupChannel)
            ]
            self._channels_expire = time.monotonic() + _CACHE_SECONDS
        return self._channels

    def _check_server(self, server_id: str) -> None:
        if reason := self._server_block(server_id):
            raise ClientError(reason)

    async def _server_details(self, server_id: str, budget: RequestBudget) -> _ServerDetails:
        self._check_server(server_id)
        account = await self._ensure_login(budget)
        cached = self._servers.get(server_id)
        if cached is not None and time.monotonic() < cached.expires:
            return cached

        guild = await self._request(
            budget, lambda: self._discord.fetch_guild(int(server_id), with_counts=False)
        )
        # Discord also lists channels that the owner cannot open, so check the permissions.
        me = await self._request(budget, lambda: guild.fetch_member(int(account.id)))
        # guild.fetch_channels fails if the library does not know the type of a single channel.
        data: list[Any] = list(
            await self._request(
                budget, lambda: self._discord.http.get_all_guild_channels(int(server_id))
            )
        )
        channels: list[discord.abc.GuildChannel] = []
        unsupported_types = []
        for item in data:
            factory, _ = _guild_channel_factory(item["type"])
            if factory is None:
                unsupported_types.append(item["type"])
            else:
                channels.append(factory(guild=guild, state=self._discord._connection, data=item))
        server = Server(server_id, guild.name)
        categories = {
            channel.id: channel
            for channel in channels
            if isinstance(channel, discord.CategoryChannel)
        }

        def order(channel: discord.abc.GuildChannel) -> tuple[int, int, int]:
            category = categories.get(channel.category_id or 0)
            return (category.position if category else -1, channel.position, channel.id)

        details = _ServerDetails(
            server=server,
            channels={
                str(channel.id): _to_server_channel(
                    channel, server, categories.get(channel.category_id or 0)
                )
                for channel in sorted(channels, key=order)
                if _can_read(channel, me)
            },
            unsupported_types=tuple(unsupported_types),
            roles={str(role.id): role.name for role in guild.roles},
            expires=time.monotonic() + _CACHE_SECONDS,
        )
        self._servers[server_id] = details
        return details

    async def _channel(self, channel_id: str, budget: RequestBudget) -> ReadableChannel:
        """Find a DM, server channel or thread by ID, refusing those hidden by the config."""
        if channel_id in self._exclude.dm_ids:
            raise ClientError(_EXCLUDED_CHANNEL)
        await self._ensure_login(budget)
        channel: Any = None
        if time.monotonic() < self._channels_expire:
            channel = discord.utils.get(self._channels, id=int(channel_id))
        if channel is None:
            channel = await self._request(
                budget, lambda: self._discord.fetch_channel(int(channel_id))
            )
        if isinstance(channel, discord.abc.GuildChannel | discord.Thread):
            self._check_server(str(channel.guild.id))
        if isinstance(channel, discord.ForumChannel):
            raise ClientError(
                "This is a forum, which only has threads. Read one of them by its own ID."
            )
        if isinstance(
            channel,
            discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread,
        ):
            return channel
        if not isinstance(channel, discord.DMChannel | discord.GroupChannel):
            raise ClientError("This channel has no messages to read.")
        if reason := self._dm_block(channel):
            raise ClientError(reason)
        return channel

    async def _history_page(
        self,
        channel: ReadableChannel,
        size: int,
        cursor: int | None,
        forward: bool,
        budget: RequestBudget,
    ) -> list[discord.Message]:
        """Fetch up to 100 messages with one request, moving away from the cursor."""
        position = None if cursor is None else discord.Object(cursor)

        async def send() -> list[discord.Message]:
            history = (
                channel.history(limit=size, after=position, oldest_first=True)
                if forward
                else channel.history(limit=size, before=position)
            )
            return [message async for message in history]

        return await self._request(budget, send)

    # Visibility and conversion

    def _dm_block(self, channel: PrivateChannel) -> str | None:
        """Return why the config hides a DM, or None if it can be shown."""
        if str(channel.id) in self._exclude.dm_ids or any(
            str(user.id) in self._exclude.user_ids for user in _recipients(channel)
        ):
            return _EXCLUDED_CHANNEL
        if self._allow is not None and str(channel.id) not in self._allow.dm_ids:
            return "This DM is not in the [allow] section of the config."
        return None

    def _server_block(self, server_id: str) -> str | None:
        """Return why the config hides a server, or None if it can be shown."""
        if server_id in self._exclude.server_ids:
            return "This server is excluded in the config."
        if self._allow is not None and server_id not in self._allow.server_ids:
            return "This server is not in the [allow] section of the config."
        return None

    def _is_hidden(self, message: discord.Message) -> bool:
        return str(message.author.id) in self._exclude.user_ids

    def _hidden_ids(self, messages: list[discord.Message]) -> tuple[str, ...]:
        return tuple(str(message.id) for message in messages if self._is_hidden(message))

    def _fills_a_response(self, messages: list[discord.Message]) -> bool:
        """Whether more messages would not fit, so that asking for them would be a waste."""
        length = sum(len(message.content) for message in self._visible(messages))
        return length >= MAX_TRANSCRIPT_LENGTH

    def _visible(self, messages: list[discord.Message]) -> list[discord.Message]:
        """Leave out messages from excluded users, and sort the rest by date."""
        allowed = [message for message in messages if not self._is_hidden(message)]
        return sorted(allowed, key=lambda message: message.id)

    def _to_conversation(
        self,
        channel: ReadableChannel,
        messages: list[discord.Message],
        forward: bool,
        next_cursor: int | None = None,
        partial_reason: str | None = None,
    ) -> Conversation:
        """Convert messages in any order, leaving out those from excluded users."""
        allowed = self._visible(messages)
        people = (
            _recipients(channel)
            if isinstance(channel, discord.DMChannel | discord.GroupChannel)
            else []
        )
        return Conversation(
            channel=self._describe(channel),
            messages=tuple(self._to_message(message, people) for message in allowed),
            forward=forward,
            has_more=next_cursor is not None,
            next_cursor=str(next_cursor) if next_cursor is not None else None,
            partial_reason=partial_reason,
            omitted_ids=self._hidden_ids(messages),
        )

    def _describe(self, channel: ReadableChannel) -> DirectChannel | ServerChannel:
        if isinstance(channel, discord.DMChannel | discord.GroupChannel):
            return _to_direct_channel(channel)
        # Use the server name if it is known, but do not spend requests on it.
        server_id = str(channel.guild.id)
        details = self._servers.get(server_id)
        server = details.server if details else Server(server_id, None)
        return _to_server_channel(channel, server)

    def _to_message(
        self,
        message: discord.Message,
        people: list[discord.User],
        origin: DirectChannel | ServerChannel | None = None,
    ) -> Message:
        names = {user.id: user.display_name for user in people}
        names |= {user.id: user.display_name for user in message.mentions}
        if self._discord.user is not None:
            names[self._discord.user.id] = self._discord.user.display_name

        snapshots = message.message_snapshots
        sources = _sources(message)
        return Message(
            id=str(message.id),
            author=_to_person(message.author),
            is_me=self._account is not None and str(message.author.id) == self._account.id,
            created_at=message.created_at,
            content=self._readable(message.content, names),
            reply=self._to_reply(message, names),
            forwarded=(
                "\n".join(self._readable(snapshot.content, names) for snapshot in snapshots)
                if snapshots
                else None
            ),
            attachments=tuple(
                Attachment(item.filename, item.content_type, item.size)
                for source in sources
                for item in source.attachments
            ),
            embeds=tuple(
                self._to_embed(item, names) for source in sources for item in source.embeds
            ),
            stickers=tuple(item.name for source in sources for item in source.stickers),
            poll=_to_poll(message.poll) if message.poll else None,
            reactions=tuple(
                Reaction(_emoji_name(item.emoji), item.count) for item in message.reactions
            ),
            edited=message.edited_at is not None,
            system_event=message.type.name if message.is_system() else None,
            channel=origin,
        )

    def _to_embed(self, embed: discord.Embed, names: dict[int, str]) -> Embed:
        if embed.type == "poll_result":
            return _to_poll_result(embed)

        def text(value: str | None) -> str:
            return self._readable(value or "", names)

        return Embed(
            kind=embed.type or "unknown",
            title=embed.title,
            description=text(embed.description) or None,
            url=embed.url,
            author=text(embed.author.name) or None,
            fields=tuple(EmbedField(text(item.name), text(item.value)) for item in embed.fields),
            footer=text(embed.footer.text) or None,
        )

    def _to_reply(self, message: discord.Message, names: dict[int, str]) -> Reply | None:
        reference = message.reference
        if message.type is not discord.MessageType.reply or reference is None:
            return None
        original = reference.resolved
        text = None
        if isinstance(original, discord.Message) and not self._is_hidden(original):
            names = names | {user.id: user.display_name for user in original.mentions}
            text = self._readable(original.content, names)
        return Reply(str(reference.message_id), text)

    def _readable(self, content: str, names: dict[int, str]) -> str:
        """Replace mentions and custom emoji codes with names."""

        def mention(match: re.Match[str]) -> str:
            if match[1] in self._exclude.user_ids:
                return "@[excluded user]"
            return f"@{names.get(int(match[1]), f'[unknown user {match[1]}]')}"

        def place(match: re.Match[str]) -> str:
            """Name a channel or role, if its server has been fetched already."""
            for details in self._servers.values():
                if match[1] == "#" and match[2] in details.channels:
                    return f"#{details.channels[match[2]].name}"
                if match[1] == "@&" and match[2] in details.roles:
                    return f"@{details.roles[match[2]]}"
            return f"[{'channel' if match[1] == '#' else 'role'} {match[2]}]"

        content = _PLACE_MENTION.sub(place, _USER_MENTION.sub(mention, content))
        return _CUSTOM_EMOJI.sub(r"\1", content)

    # Errors

    def _token_is_current(self) -> bool:
        try:
            return self._token_source() == self._token
        except KeychainError:
            return True

    def _translate(self, error: Exception) -> ClientError:
        """Turn a library error into a readable one, halting when the account needs attention."""
        if isinstance(error, discord.LoginFailure) or getattr(error, "status", None) == 401:
            # A new token may have been stored during the request. It must not be blamed.
            if not self._token_is_current():
                return ClientError(_TOKEN_CHANGED)
            return self._halt(HaltReason.TOKEN)
        if isinstance(error, discord.CaptchaRequired):
            return self._halt(HaltReason.CAPTCHA)
        if isinstance(error, discord.HTTPException):
            if error.code == _VERIFICATION_REQUIRED:
                return self._halt(HaltReason.VERIFICATION)
            if error.status == 429:
                return ClientError("Discord is limiting requests (429). Try again later.")
            if error.status == 403:
                return RequestRejectedError("Discord denied access (403).")
            if error.status == 404:
                return RequestRejectedError("Not found on Discord (404).")
            return RequestRejectedError(f"Discord returned an error ({error.status}).")
        if isinstance(error, discord.RateLimited):
            return ClientError(
                f"Discord is limiting requests. Try again in {error.retry_after:.0f} seconds."
            )
        if isinstance(error, OSError):
            return ClientError("Could not connect to Discord. Check your network connection.")
        if isinstance(error, discord.InvalidData):
            return UnsupportedDataError(
                f"Discord sent something the library does not support: {error}"
            )
        return ClientError(f"Unexpected Discord error ({type(error).__name__}).")

    def _halt(self, reason: HaltReason) -> AccessHaltedError:
        return AccessHaltedError(str(self._throttle.halt(reason)))


def _normalized(filters: _Filters, account: Account) -> _Filters:
    """Replace "me" with the owner's ID, and write the extension as Discord does."""
    return replace(
        filters,
        author_id=account.id if filters.author_id == "me" else filters.author_id,
        mentions=account.id if filters.mentions == "me" else filters.mentions,
        extension=filters.extension.lstrip(".").lower() if filters.extension else None,
    )


def _sources(message: discord.Message) -> list[discord.Message | discord.MessageSnapshot]:
    """Return the message and any others forwarded in it."""
    return [message, *message.message_snapshots]


def _has(source: discord.Message | discord.MessageSnapshot, kind: ContentKind) -> bool:
    """Approximate the `has` filter of Discord's search."""
    if kind == "link":
        return _LINK.search(source.content) is not None
    if kind == "embed":
        return bool(source.embeds)
    if kind == "sticker":
        return bool(source.stickers)
    if kind == "file":
        return bool(source.attachments)
    prefix = "audio/" if kind == "sound" else f"{kind}/"
    if any(
        (item.content_type or mimetypes.guess_type(item.filename)[0] or "").startswith(prefix)
        for item in source.attachments
    ):
        return True
    embed_kinds = {"image": ("image",), "video": ("video", "gifv"), "sound": ()}[kind]
    return any(embed.type in embed_kinds for embed in source.embeds)


def _recipients(channel: PrivateChannel) -> list[discord.User]:
    if isinstance(channel, discord.DMChannel):
        return [channel.recipient]
    return channel.recipients


def _to_person(user: discord.User | discord.Member) -> Person:
    return Person(id=str(user.id), username=user.name, display_name=user.display_name)


def _emoji_name(emoji: discord.Emoji | discord.PartialEmoji | str) -> str:
    if isinstance(emoji, str):
        return emoji
    if not emoji.name:
        return "[deleted emoji]"
    return f":{emoji.name}:" if emoji.id else emoji.name


def _to_poll(poll: discord.Poll) -> Poll:
    # The library also gives zero votes when Discord leaves the results out.
    known = poll.is_finalized() or poll.total_votes > 0
    return Poll(
        question=poll.question,
        answers=tuple(
            PollAnswer(
                f"{_emoji_name(answer.emoji)} {answer.text}" if answer.emoji else answer.text,
                answer.vote_count if known else None,
            )
            for answer in poll.answers
        ),
        final=poll.is_finalized(),
    )


def _to_poll_result(embed: discord.Embed) -> Embed:
    """Describe the notice that Discord posts when a poll ends, which has its data in fields."""
    fields = {field.name: field.value for field in embed.fields}
    total = fields.get("total_votes") or "unknown"
    winner = fields.get("victor_answer_text") or fields.get("victor_answer_emoji_name")
    if winner:
        votes = fields.get("victor_answer_votes") or "unknown"
        result = f"winner: {winner}, votes: {votes} of {total}"
    else:
        result = f"no single winner, total votes: {total}"
    return Embed("poll_result", fields.get("poll_question_text"), result)


def _to_direct_channel(channel: PrivateChannel) -> DirectChannel:
    last = channel.last_message_id
    return DirectChannel(
        id=str(channel.id),
        is_group=isinstance(channel, discord.GroupChannel),
        name=channel.name if isinstance(channel, discord.GroupChannel) else None,
        participants=tuple(_to_person(user) for user in _recipients(channel)),
        last_activity=snowflake_time(last) if last else None,
    )


def _can_read(channel: discord.abc.GuildChannel, me: discord.Member) -> bool:
    if isinstance(channel, discord.CategoryChannel | discord.DirectoryChannel):
        return False
    allowed = channel.permissions_for(me)
    if isinstance(channel, discord.VoiceChannel | discord.StageChannel) and not allowed.connect:
        return False
    return allowed.view_channel and allowed.read_message_history


def _to_server_channel(
    channel: discord.abc.GuildChannel | discord.Thread,
    server: Server,
    category: discord.CategoryChannel | None = None,
) -> ServerChannel:
    last = getattr(channel, "last_message_id", None)
    return ServerChannel(
        id=str(channel.id),
        name=channel.name,
        kind=channel.type.name,
        server=server,
        category=category.name if category else None,
        last_activity=snowflake_time(last) if last else None,
        archived=isinstance(channel, discord.Thread) and channel.archived,
    )


def _channel_from_data(data: dict[str, Any], server: Server) -> ServerChannel:
    last = data.get("last_message_id")
    return ServerChannel(
        id=data["id"],
        name=data["name"],
        # Unlike ChannelType(...), this accepts types that the library does not know.
        kind=try_enum(discord.ChannelType, data["type"]).name,
        server=server,
        last_activity=snowflake_time(int(last)) if last else None,
        archived=bool(data.get("thread_metadata", {}).get("archived")),
    )


def _searchable_names(channel: DirectChannel) -> list[str]:
    names = [channel.name] if channel.name else []
    for person in channel.participants:
        names += [person.username, person.display_name]
    return names


def _fold(text: str) -> str:
    """Drop case and accents, so that "jose" finds "José"."""
    decomposed = unicodedata.normalize("NFKD", text.strip().casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _to_snowflake(moment: datetime) -> int:
    return max(time_snowflake(moment), 0)


def _resolve_bounds(
    after: datetime | int | None, before: datetime | int | None
) -> tuple[int | None, int | None]:
    """Turn the bounds into message IDs, both exclusive."""
    # An ID just below the first possible one at that date makes the date inclusive.
    lower = _to_snowflake(after) - 1 if isinstance(after, datetime) else after
    upper = _to_snowflake(before) if isinstance(before, datetime) else before
    if lower is not None:
        lower = max(lower, 0)
        if upper is not None and lower + 1 >= upper:
            raise ClientError("`after` must be earlier than `before`.")
    return lower, upper
