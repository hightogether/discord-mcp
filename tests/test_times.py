from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from discord_mcp.times import BoundError, parse_bound

MADRID = ZoneInfo("Europe/Madrid")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-20", datetime(2026, 12, 19, 23, tzinfo=UTC)),
        ("2026-07-20", datetime(2026, 7, 19, 22, tzinfo=UTC)),
        ("2026-12-20T18:02", datetime(2026, 12, 20, 17, 2, tzinfo=UTC)),
        ("2026-12-20T18:02:00Z", datetime(2026, 12, 20, 18, 2, tzinfo=UTC)),
        ("2026-12-20T18:02-05:00", datetime(2026, 12, 20, 23, 2, tzinfo=UTC)),
    ],
)
def test_dates_use_the_local_zone_unless_they_have_an_offset(text: str, expected: datetime) -> None:
    assert parse_bound(text, MADRID) == expected


def test_message_ids_are_cursors() -> None:
    assert parse_bound("1319000000000000001", MADRID) == 1319000000000000001


@pytest.mark.parametrize("text", ["yesterday", "12345", ""])
def test_other_text_is_rejected(text: str) -> None:
    with pytest.raises(BoundError, match="ISO 8601"):
        parse_bound(text, MADRID)
