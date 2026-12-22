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
    Message,
    Person,
    Reply,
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

_USER_MENTION = re.compile(r"<@!?([0-9]{15,20})>")
_CUSTOM_EMOJI = re.compile(r"<a?(:\w+:)[0-9]{15,20}>")


class ClientError(Exception):
    """A Discord request failed. The message is safe to show to the user."""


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
        # An ID just below the first possible one at that date makes the date inclusive.
        lower = _to_snowflake(after) - 1 if isinstance(after, datetime) else after
        upper = _to_snowflake(before) if isinstance(before, datetime) else before
        if lower is not None:
            lower = max(lower, 0)
            if upper is not None and lower + 1 >= upper:
                raise ClientError("`after` must be earlier than `before`.")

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
        next_cursor = str(found[-1].id) if has_more else None
        found.sort(key=lambda message: message.id)
        allowed = [m for m in found if str(m.author.id) not in self._exclude.user_ids]
        return Conversation(
            channel=_to_direct_channel(channel),
            messages=tuple(self._to_message(message, channel) for message in allowed),
            forward=forward,
            has_more=has_more,
            next_cursor=next_cursor,
            partial_reason=partial_reason,
            omitted=len(found) - len(allowed),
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
        if (
            isinstance(original, discord.Message)
            and str(original.author.id) not in self._exclude.user_ids
        ):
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
            if error.status == 403:
                return ClientError("Discord denied access (403).")
            if error.status == 404:
                return ClientError("Not found on Discord (404).")
            return ClientError(f"Discord returned an error ({error.status}).")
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
