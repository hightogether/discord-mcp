"""Cutting of transcripts that are too long for one response."""

from dataclasses import dataclass, replace
from datetime import tzinfo

from .formatting import render_transcript
from .limits import MAX_TRANSCRIPT_LENGTH
from .models import Conversation


@dataclass(frozen=True, slots=True)
class Page:
    """What fits in one response."""

    conversation: Conversation
    transcript: str
    # Whether some messages were left for later.
    cut: bool = False


def fit_page(
    conversation: Conversation,
    timezone: tzinfo,
    *,
    links: bool = False,
    highlight: str | None = None,
    maximum: int = MAX_TRANSCRIPT_LENGTH,
) -> Page:
    """Render as many whole messages as fit, and at least one.

    The ones kept are those closest to where the reading started, or to the highlighted
    message, so there are never gaps between them.
    """

    def render(part: Conversation) -> str:
        return render_transcript(part, timezone, links=links, highlight=highlight)

    messages = conversation.messages
    transcript = render(conversation)
    if len(transcript) <= maximum or len(messages) <= 1:
        return Page(conversation, transcript)

    ids = [message.id for message in messages]
    if highlight in ids:
        anchor = ids.index(highlight)
    else:
        anchor = 0 if conversation.forward else len(messages) - 1
    nearest = sorted(range(len(messages)), key=lambda index: abs(index - anchor))

    def part(count: int) -> Conversation:
        kept = nearest[:count]
        return _slice(conversation, min(kept), max(kept) + 1, highlight is not None)

    # More messages never make a shorter transcript, so search for the most that fit.
    fits, too_many = 1, len(messages)
    while too_many - fits > 1:
        middle = (fits + too_many) // 2
        if len(render(part(middle))) <= maximum:
            fits = middle
        else:
            too_many = middle
    shown = part(fits)
    return Page(shown, render(shown), cut=True)


def _slice(conversation: Conversation, start: int, stop: int, around: bool) -> Conversation:
    """Keep a range of messages, as if nothing beyond it had been read."""
    messages = conversation.messages
    first = int(messages[start].id) if start > 0 else None
    last = int(messages[stop - 1].id) if stop < len(messages) else None

    def within(ids: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            id
            for id in ids
            if (first is None or int(id) > first) and (last is None or int(id) < last)
        )

    earlier, later = start, len(messages) - stop
    reason = "The response reached its maximum size. Messages left out: "
    if around:
        reason += (
            f"{earlier} earlier and {later} later. To see them, call read_messages with before "
            "or after set to the first or last message ID shown."
        )
    else:
        reason += f"{earlier + later}. The next page starts with them."
    shown = replace(
        conversation,
        messages=messages[start:stop],
        partial_reason=" ".join(filter(None, [conversation.partial_reason, reason])),
        omitted_ids=within(conversation.omitted_ids),
        unidentified_ids=within(conversation.unidentified_ids),
    )
    if around:
        return shown
    edge = messages[stop - 1] if conversation.forward else messages[start]
    return replace(shown, has_more=True, next_cursor=edge.id)
