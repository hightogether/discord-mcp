"""Plain data returned by client.py, free of any Discord library type."""

from dataclasses import dataclass
from datetime import datetime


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
class Attachment:
    name: str
    content_type: str | None
    size: int


@dataclass(frozen=True, slots=True)
class Embed:
    kind: str
    title: str | None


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
    poll: str | None = None
    system_event: str | None = None


@dataclass(frozen=True, slots=True)
class Conversation:
    """One page of a conversation, in chronological order."""

    channel: DirectChannel
    messages: tuple[Message, ...]
    # True when the page moves forward in time, so the next one follows its last message.
    forward: bool
    has_more: bool = False
    next_cursor: str | None = None
    # Why reading stopped early, or None when nothing went wrong.
    partial_reason: str | None = None
    # Messages left out because their author is excluded in the config.
    omitted: int = 0
