"""Parsing of the dates and cursors accepted by the tools."""

import re
from datetime import datetime, tzinfo

_MESSAGE_ID = re.compile(r"[0-9]{15,20}")


class BoundError(Exception):
    """The text is neither a date nor a message ID."""


def parse_bound(text: str, timezone: tzinfo) -> datetime | int:
    """Read an ISO 8601 date, or a message ID used as a cursor.

    Dates without an offset are read in the given time zone.
    """
    text = text.strip()
    if _MESSAGE_ID.fullmatch(text):
        return int(text)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise BoundError(
            "Dates must be ISO 8601, such as 2026-12-20 or 2026-12-20T18:00."
        ) from None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone)
