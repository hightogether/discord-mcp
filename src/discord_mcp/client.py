"""Read-only Discord access. This is the only module that imports discord.

Only the HTTP API is used. The gateway is never opened, so the account does not
appear online because of this program.
"""

import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from types import TracebackType
from typing import Any, NoReturn, Self

import discord
from discord.utils import Headers, snowflake_time, time_snowflake

from .config import Config
from .limits import RequestBudget, RequestLimitReached, Throttle
from .models import (
    Account,
    Attachment,
    Conversation,
    DirectChannel,
    Embed,
    HistoryScan,
    Message,
    Person,
    Reply,
    SearchResult,
)

type PrivateChannel = discord.DMChannel | discord.GroupChannel

# At DEBUG level the library logs full responses, message text included.
logging.getLogger("discord").setLevel(logging.WARNING)

# Voice is never used, so skip the warning about its missing dependency.
discord.VoiceClient.warn_nacl = False

# Discord's error code for "You need to verify your account".
_VERIFICATION_REQUIRED = 40002

# The library waits out shorter rate limits by itself. It accepts no value below 30.
_MAX_RATE_LIMIT_WAIT = 30.0

_CHANNEL_CACHE_SECONDS = 60.0
_PAGE_SIZE = 100
MAX_MESSAGES = 500
_SEARCH_PAGE_SIZE = 25
MAX_SEARCH_RESULTS = 100
_MAX_SCANNED_MESSAGES = 1000
# With the message itself, both sides fit in one page.
MAX_AROUND = 49

_USER_MENTION = re.compile(r"<@!?([0-9]{15,20})>")
_CUSTOM_EMOJI = re.compile(r"<a?(:\w+:)[0-9]{15,20}>")


class ClientError(Exception):
    """A Discord request failed. The message is safe to show to the user."""


class RequestRejectedError(ClientError):
    """Discord answered with an error other than a rate limit."""


class AccessHaltedError(ClientError):
    """Discord rejected the session. No more requests are made until restart."""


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
        self._max_requests = config.limits.max_requests_per_tool_call
        self._throttle = Throttle(config.limits.min_seconds_between_requests)
        self._login_lock = asyncio.Lock()
        self._account: Account | None = None
        self._halted: str | None = None
        self._channels: list[PrivateChannel] = []
        self._channels_expire = 0.0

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
        visible = [channel for channel in channels if not self._is_excluded(channel)]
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

    async def read_messages(
        self,
        channel_id: str,
        after: datetime | int | None = None,
        before: datetime | int | None = None,
        limit: int = 100,
    ) -> Conversation:
        """Read one page of a DM.

        Bounds are dates or message IDs. `after` includes messages sent at that date;
        `before`, and message IDs in general, are exclusive. With `after`, the page starts
        at the oldest matching message; otherwise it ends at the newest one.
        """
        if not 1 <= limit <= MAX_MESSAGES:
            raise ClientError(f"The limit must be between 1 and {MAX_MESSAGES}.")
        lower, upper = _resolve_bounds(after, before)
        budget = self._budget()
        channel = await self._private_channel(channel_id, budget)
        forward = lower is not None
        cursor = lower if forward else upper
        found: list[discord.Message] = []
        partial_reason = None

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

        has_more = len(found) > limit or partial_reason is not None
        found = found[:limit]
        next_cursor = found[-1].id if has_more else None
        return self._to_conversation(channel, found, forward, next_cursor, partial_reason)

    async def search_messages(
        self,
        channel_id: str,
        query: str,
        author_id: str | None = None,
        after: datetime | int | None = None,
        before: datetime | int | None = None,
        limit: int = 25,
    ) -> SearchResult:
        """Find the newest messages in a DM that contain every word of the query.

        Bounds work as in read_messages. The author can be "me".
        """
        if not 1 <= limit <= MAX_SEARCH_RESULTS:
            raise ClientError(f"The limit must be between 1 and {MAX_SEARCH_RESULTS}.")
        if author_id in self._exclude.user_ids:
            raise ClientError("This user is excluded in the config.")
        lower, upper = _resolve_bounds(after, before)
        budget = self._budget()
        channel = await self._private_channel(channel_id, budget)
        if author_id == "me":
            author_id = (await self._ensure_login(budget)).id
        try:
            return await self._search(channel, query, author_id, lower, upper, limit, budget)
        except RequestRejectedError:
            # Discord's own search is not available here, so look through the history.
            return await self._scan(channel, query, author_id, lower, upper, limit, budget)

    async def get_message_context(
        self, channel_id: str, message_id: str, around: int = 10
    ) -> Conversation:
        """Read a message with up to `around` messages on each side."""
        if not 1 <= around <= MAX_AROUND:
            raise ClientError(f"`around` must be between 1 and {MAX_AROUND}.")
        budget = self._budget()
        channel = await self._private_channel(channel_id, budget)
        target = int(message_id)

        async def send() -> list[discord.Message]:
            history = channel.history(limit=2 * around + 1, around=discord.Object(target))
            return [message async for message in history]

        found = await self._request(budget, send)
        message = discord.utils.get(found, id=target)
        if message is None:
            raise ClientError("That message is not in this conversation. It may be deleted.")
        if self._is_hidden(message):
            raise ClientError("That message is from a user excluded in the config.")
        return self._to_conversation(channel, found, forward=True)

    # Search

    async def _search(
        self,
        channel: PrivateChannel,
        query: str,
        author_id: str | None,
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
        while True:
            params: dict[str, Any] = {
                "content": query,
                "limit": min(_SEARCH_PAGE_SIZE, limit - len(found)),
            }
            if author_id is not None:
                params["author_id"] = [author_id]
            if lower is not None:
                params["min_id"] = lower
            if cursor is not None:
                params["max_id"] = cursor
            # Not channel.search(), because it drops the total and the indexing notice.
            send = partial(self._discord.http.search_channel, channel.id, params)
            try:
                data = await self._request(budget, send)
            except ClientError as error:
                if not found:
                    raise
                next_cursor, partial_reason = cursor, str(error)
                break

            page = [
                self._discord._connection.create_message(channel=channel, data=group[0])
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
            matching = data["total_results"]
            if total is None:
                total = matching
            if data.get("doing_deep_historical_index"):
                partial_reason = (
                    "Discord is still indexing this conversation. Some matches may be missing."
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
            if len(found) >= limit:
                next_cursor = cursor
                break
        return SearchResult(
            self._to_conversation(channel, found, False, next_cursor, partial_reason), total=total
        )

    async def _scan(
        self,
        channel: PrivateChannel,
        query: str,
        author_id: str | None,
        lower: int | None,
        upper: int | None,
        limit: int,
        budget: RequestBudget,
    ) -> SearchResult:
        """Search by reading the history backwards, up to a fixed number of messages."""
        words = _fold(query).split()
        found: list[discord.Message] = []
        scanned = 0
        cursor = upper
        complete = False
        partial_reason = None
        while not complete and partial_reason is None and len(found) < limit:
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
                if author_id is not None and str(message.author.id) != author_id:
                    continue
                parts = [message.content, *(item.content for item in message.message_snapshots)]
                text = _fold("\n".join(parts))
                if all(word in text for word in words):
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

    # Requests

    def _budget(self) -> RequestBudget:
        return RequestBudget(self._max_requests)

    async def _request[T](self, budget: RequestBudget, send: Callable[[], Awaitable[T]]) -> T:
        """Send one request. Every request to Discord goes through here."""
        self._ensure_not_halted()
        try:
            async with self._throttle.slot(budget):
                # Another call may have been halted while this one was waiting.
                self._ensure_not_halted()
                return await send()
        except RequestLimitReached:
            raise ClientError(
                f"Stopped at the limit of {self._max_requests} requests per tool call."
            ) from None
        except (discord.DiscordException, OSError) as error:
            # "from None" keeps the request, which carries the token, out of tracebacks.
            raise self._translate(error) from None

    async def _ensure_login(self, budget: RequestBudget) -> Account:
        async with self._login_lock:
            if self._account is None:
                self._ensure_not_halted()
                token = self._token_source()
                if not token:
                    raise ClientError("No token is stored. Run `dmcp auth set` in a terminal.")
                await self._request(budget, lambda: self._discord.login(token))
                user = self._discord.user
                if user is None:
                    raise ClientError("Discord did not return an account.")
                self._account = Account(id=str(user.id), username=user.name)
            return self._account

    async def _private_channels(self, budget: RequestBudget) -> list[PrivateChannel]:
        await self._ensure_login(budget)
        if time.monotonic() >= self._channels_expire:
            channels = await self._request(budget, self._discord.fetch_private_channels)
            self._channels = [
                channel
                for channel in channels
                if isinstance(channel, discord.DMChannel | discord.GroupChannel)
            ]
            self._channels_expire = time.monotonic() + _CHANNEL_CACHE_SECONDS
        return self._channels

    async def _private_channel(self, channel_id: str, budget: RequestBudget) -> PrivateChannel:
        """Find a DM by ID, refusing excluded ones."""
        excluded = ClientError("This conversation is excluded in the config.")
        if channel_id in self._exclude.dm_ids:
            raise excluded
        await self._ensure_login(budget)
        channel: Any = None
        if time.monotonic() < self._channels_expire:
            channel = discord.utils.get(self._channels, id=int(channel_id))
        if channel is None:
            channel = await self._request(
                budget, lambda: self._discord.fetch_channel(int(channel_id))
            )
        if not isinstance(channel, discord.DMChannel | discord.GroupChannel):
            raise ClientError("Only DMs and group DMs can be read for now.")
        if self._is_excluded(channel):
            raise excluded
        return channel

    async def _history_page(
        self,
        channel: PrivateChannel,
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

    # Exclusions and conversion

    def _is_excluded(self, channel: PrivateChannel) -> bool:
        return str(channel.id) in self._exclude.dm_ids or any(
            str(user.id) in self._exclude.user_ids for user in _recipients(channel)
        )

    def _is_hidden(self, message: discord.Message) -> bool:
        return str(message.author.id) in self._exclude.user_ids

    def _to_conversation(
        self,
        channel: PrivateChannel,
        messages: list[discord.Message],
        forward: bool,
        next_cursor: int | None = None,
        partial_reason: str | None = None,
    ) -> Conversation:
        """Convert messages in any order, leaving out those from excluded users."""
        allowed = sorted(
            (message for message in messages if not self._is_hidden(message)),
            key=lambda message: message.id,
        )
        return Conversation(
            channel=_to_direct_channel(channel),
            messages=tuple(self._to_message(message, channel) for message in allowed),
            forward=forward,
            has_more=next_cursor is not None,
            next_cursor=str(next_cursor) if next_cursor is not None else None,
            partial_reason=partial_reason,
            omitted=len(messages) - len(allowed),
        )

    def _to_message(self, message: discord.Message, channel: PrivateChannel) -> Message:
        names = {user.id: user.display_name for user in _recipients(channel)}
        names |= {user.id: user.display_name for user in message.mentions}
        if self._discord.user is not None:
            names[self._discord.user.id] = self._discord.user.display_name

        snapshots = message.message_snapshots
        sources: list[discord.Message | discord.MessageSnapshot] = [message, *snapshots]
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
                Embed(item.type or "unknown", item.title)
                for source in sources
                for item in source.embeds
            ),
            stickers=tuple(item.name for source in sources for item in source.stickers),
            poll=message.poll.question if message.poll else None,
            system_event=message.type.name if message.is_system() else None,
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
        """Replace user mentions and custom emoji codes with names."""

        def mention(match: re.Match[str]) -> str:
            if match[1] in self._exclude.user_ids:
                return "@[excluded user]"
            return f"@{names.get(int(match[1]), f'[unknown user {match[1]}]')}"

        return _CUSTOM_EMOJI.sub(r"\1", _USER_MENTION.sub(mention, content))

    # Errors

    def _ensure_not_halted(self) -> None:
        if self._halted is not None:
            raise AccessHaltedError(self._halted)

    def _translate(self, error: Exception) -> ClientError:
        """Turn a library error into a readable one, halting when the account needs attention."""
        if isinstance(error, discord.LoginFailure) or getattr(error, "status", None) == 401:
            return self._halt("Discord rejected the token.")
        if isinstance(error, discord.CaptchaRequired):
            return self._halt("Discord asked for a CAPTCHA.")
        if isinstance(error, discord.HTTPException):
            if error.code == _VERIFICATION_REQUIRED:
                return self._halt("Discord asked to verify the account.")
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
        return ClientError(f"Unexpected Discord error ({type(error).__name__}).")

    def _halt(self, reason: str) -> AccessHaltedError:
        self._halted = (
            f"{reason} All requests are stopped until restart. "
            "Check your account in the official Discord app."
        )
        return AccessHaltedError(self._halted)


def _recipients(channel: PrivateChannel) -> list[discord.User]:
    if isinstance(channel, discord.DMChannel):
        return [channel.recipient]
    return channel.recipients


def _to_person(user: discord.User | discord.Member) -> Person:
    return Person(id=str(user.id), username=user.name, display_name=user.display_name)


def _to_direct_channel(channel: PrivateChannel) -> DirectChannel:
    last = channel.last_message_id
    return DirectChannel(
        id=str(channel.id),
        is_group=isinstance(channel, discord.GroupChannel),
        name=channel.name if isinstance(channel, discord.GroupChannel) else None,
        participants=tuple(_to_person(user) for user in _recipients(channel)),
        last_activity=snowflake_time(last) if last else None,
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
