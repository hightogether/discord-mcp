"""Plain data returned by client.py, free of any Discord library type."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

# What a message can be searched for, besides its text.
ContentKind = Literal["link", "image", "video", "sound", "file", "embed", "sticker"]


@dataclass(frozen=True, slots=True)
class Account:
    """The logged-in user."""

    id: str
    username: str


@dataclass(frozen=True, slots=True)
class Person:
    id: str
    username: str
    display_name: str


@dataclass(frozen=True, slots=True)
class DirectChannel:
    """A DM or a group DM."""

    id: str
    is_group: bool
    name: str | None
    participants: tuple[Person, ...]
    last_activity: datetime | None


@dataclass(frozen=True, slots=True)
class AllDirectChannels:
    """Every DM and group DM, as the place that was searched."""


@dataclass(frozen=True, slots=True)
class Server:
    id: str
    # None when the name was not needed and has not been fetched.
    name: str | None


@dataclass(frozen=True, slots=True)
class ServerChannel:
    """A channel or thread in a server."""

    id: str
    name: str | None
    # Discord's name for the channel type, such as "text", "forum" or "public_thread".
    kind: str | None
    server: Server
    category: str | None = None
    last_activity: datetime | None = None
    # Only threads can be archived.
    archived: bool = False


@dataclass(frozen=True, slots=True)
class ChannelList:
    """The channels of a server that the owner can read, in Discord's order."""

    channels: tuple[ServerChannel, ...]
    # Discord's number for the type of each channel left out because the library does not know it.
    unsupported_types: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ThreadList:
    """Threads of one channel: the active ones, then the archived ones if they were asked for.

    Each group has its most recent activity first.
    """

    channel: ServerChannel
    threads: tuple[ServerChannel, ...]
    # Whether there are more active threads.
    has_more: bool
    partial_reason: str | None = None
    # Whether there are more archived threads. None when they were not asked for.
    has_more_archived: bool | None = None


@dataclass(frozen=True, slots=True)
class Attachment:
    name: str
    content_type: str | None
    size: int


@dataclass(frozen=True, slots=True)
class EmbedField:
    name: str
    value: str


@dataclass(frozen=True, slots=True)
class Embed:
    kind: str
    title: str | None
    description: str | None = None
    url: str | None = None
    author: str | None = None
    fields: tuple[EmbedField, ...] = ()
    footer: str | None = None


@dataclass(frozen=True, slots=True)
class Reaction:
    emoji: str
    count: int


@dataclass(frozen=True, slots=True)
class PollAnswer:
    text: str
    # None when Discord did not report any votes, which is not the same as having none.
    votes: int | None


@dataclass(frozen=True, slots=True)
class Poll:
    question: str
    answers: tuple[PollAnswer, ...]
    # Whether the poll ended and its votes were counted precisely.
    final: bool


@dataclass(frozen=True, slots=True)
class Reply:
    """The message being replied to. The text is None when it cannot be shown."""

    message_id: str
    text: str | None


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    author: Person
    is_me: bool
    created_at: datetime
    content: str
    reply: Reply | None = None
    forwarded: str | None = None
    attachments: tuple[Attachment, ...] = ()
    embeds: tuple[Embed, ...] = ()
    stickers: tuple[str, ...] = ()
    poll: Poll | None = None
    reactions: tuple[Reaction, ...] = ()
    edited: bool = False
    system_event: str | None = None
    # Set only when the messages of one page come from different channels.
    channel: DirectChannel | ServerChannel | None = None


@dataclass(frozen=True, slots=True)
class Conversation:
    """One page of messages, in chronological order."""

    # A server when the messages come from several of its channels, AllDirectChannels when they
    # come from several DMs, and None when they come from anywhere.
    channel: DirectChannel | ServerChannel | Server | AllDirectChannels | None
    messages: tuple[Message, ...]
    # True when the page moves forward in time, so the next one follows its last message.
    forward: bool
    has_more: bool = False
    next_cursor: str | None = None
    # Why reading stopped early, or None when nothing went wrong.
    partial_reason: str | None = None
    # Messages left out because the config hides their author, server or DM.
    omitted_ids: tuple[str, ...] = ()
    # Messages left out because their server or DM is unknown, so the config cannot be applied.
    unidentified_ids: tuple[str, ...] = ()

    @property
    def omitted(self) -> int:
        return len(self.omitted_ids)


@dataclass(frozen=True, slots=True)
class HistoryScan:
    """How far a search went when it had to read the history itself."""

    messages: int
    back_to: datetime | None
    # Whether every message in the requested range was read.
    complete: bool


@dataclass(frozen=True, slots=True)
class SearchResult:
    """The newest matches, in chronological order."""

    page: Conversation
    # Matches reported by Discord. None when the history was scanned instead.
    total: int | None = None
    scan: HistoryScan | None = None
