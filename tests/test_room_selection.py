"""Room selection must not stop early or compare dates across zones."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from webexpythonsdk import WebexAPI

from summarizer.webex.client import WebexClient
from summarizer.webex.config import WebexConfig

NY = ZoneInfo("America/New_York")


def _client(rooms: list[MagicMock]) -> WebexClient:
    api = MagicMock(spec=WebexAPI)
    api.rooms = MagicMock()
    api.rooms.list.return_value = rooms
    cfg = WebexConfig(
        webex_token="t",
        user_email="me@example.com",
        target_date=datetime(2026, 9, 8),
    )
    return WebexClient(cfg, api)


def _room(room_id: str, last: datetime | None) -> MagicMock:
    room = MagicMock()
    room.id = room_id
    room.title = room_id
    room.lastActivity = last
    return room


def _ids(rooms: list) -> list[str]:
    return [r.id for r in rooms]


DAY_START = datetime(2026, 9, 8, tzinfo=NY)


def test_rooms_after_a_stale_room_are_still_included() -> None:
    """One out-of-order stale room in the list must not hide the rest."""
    rooms = [
        _room("new1", datetime(2026, 9, 9, 15, tzinfo=UTC)),
        _room("stale", datetime(2026, 9, 1, 15, tzinfo=UTC)),
        _room("new2", datetime(2026, 9, 8, 20, tzinfo=UTC)),
    ]
    got = _client(rooms).get_rooms_active_since_date(datetime(2026, 9, 8), DAY_START)
    assert _ids(got) == ["new1", "new2"]


def test_room_active_at_0030_cest_is_included() -> None:
    """A room active just after New York midnight is kept, whatever its UTC date."""
    just_after_start = datetime(2026, 9, 8, 4, 30, tzinfo=UTC)  # 00:30 EDT on the 8th
    rooms = [_room("edge", just_after_start)]
    got = _client(rooms).get_rooms_active_since_date(datetime(2026, 9, 8), DAY_START)
    assert _ids(got) == ["edge"]


def test_room_active_before_the_day_start_is_excluded() -> None:
    """23:30 EDT on the 7th is before the New York day start of the 8th."""
    before = datetime(2026, 9, 8, 3, 30, tzinfo=UTC)
    got = _client([_room("early", before)]).get_rooms_active_since_date(
        datetime(2026, 9, 8), DAY_START
    )
    assert got == []


def test_room_without_last_activity_is_skipped() -> None:
    """A room that never had activity has nothing to fetch."""
    got = _client([_room("none", None)]).get_rooms_active_since_date(
        datetime(2026, 9, 8), DAY_START
    )
    assert got == []


def test_duplicate_room_ids_counted_once() -> None:
    """Pagination can repeat a room; it is fetched once."""
    room = datetime(2026, 9, 9, tzinfo=UTC)
    got = _client([_room("a", room), _room("a", room)]).get_rooms_active_since_date(
        datetime(2026, 9, 8), DAY_START
    )
    assert _ids(got) == ["a"]


def test_naive_last_activity_is_read_as_utc() -> None:
    """A naive timestamp (as in older fixtures) is treated as UTC, not an error."""
    got = _client([_room("naive", datetime(2026, 9, 9))]).get_rooms_active_since_date(
        datetime(2026, 9, 8), DAY_START
    )
    assert _ids(got) == ["naive"]


def test_get_activity_passes_the_zone_day_start() -> None:
    """get_activity derives the day start from the zone it is given."""
    client = _client([_room("a", datetime(2026, 9, 9, tzinfo=UTC))])
    client.get_messages_for_rooms = MagicMock(return_value=[])  # type: ignore[method-assign]
    client.get_activity(datetime(2026, 9, 8), NY)
    rooms_arg = client.get_messages_for_rooms.call_args.args[0]
    assert _ids(rooms_arg) == ["a"]
