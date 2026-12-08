"""A window of days is swept once and merged into every day it covers."""

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore
from summarizer.webex.client import SweepResult
from summarizer.webex.sweep import split_windows, sweep_window

NY = ZoneInfo("America/New_York")
BOB = User(id="bob", display_name="Bob")


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _msg(msg_id: str, when: datetime) -> Message:
    return Message(
        id=msg_id,
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=BOB,
        recipients=[],
        timestamp=when,
        content=msg_id,
    )


def _group(messages: list[Message]) -> list[Conversation]:
    """Group messages into one conversation."""
    if not messages:
        return []
    return [
        Conversation(
            id=f"c-{messages[0].id}",
            space_id="s1",
            space_type=SpaceType.GROUP,
            participants=[BOB],
            messages=messages,
            start_time=messages[0].timestamp,
            end_time=messages[-1].timestamp,
            duration_seconds=0,
        )
    ]


class FakeClient:
    """Stands in for WebexClient: a fixed room list and a fixed sweep result."""

    def __init__(self, result: SweepResult) -> None:
        """Remember the result to return and the bounds asked for."""
        self.result = result
        self.starts: list[datetime] = []
        self.windows: list[tuple[datetime, datetime]] = []

    def rooms_active_since(self, day_start: datetime) -> list[object]:
        """Record the start and return one room."""
        self.starts.append(day_start)
        return [SimpleNamespace(id="r1")]

    def sweep_messages(
        self, rooms: list, start: datetime, end: datetime, tz: object, **kw: object
    ) -> SweepResult:
        """Record the window and return the fixed result."""
        self.windows.append((start, end))
        return self.result


def _result(
    messages: list[Message], failed: dict[str, str] | None = None
) -> SweepResult:
    return SweepResult(messages=messages, failed_rooms=failed or {}, rooms_read=1)


def _days(*items: str) -> list[date]:
    return [date.fromisoformat(i) for i in items]


# --- split_windows ----------------------------------------------------------


def test_windows_are_newest_first_and_bounded() -> None:
    """Planned dates are grouped into windows of at most N days, newest first."""
    dates = ["2026-07-01", "2026-07-02", "2026-09-01", "2026-09-05", "2026-09-10"]

    windows = split_windows(dates, window_days=10)

    assert [(w.start, w.end) for w in windows] == [
        ("2026-09-01", "2026-09-10"),
        ("2026-07-01", "2026-07-02"),
    ]
    assert windows[0].planned == ["2026-09-01", "2026-09-05", "2026-09-10"]


def test_one_date_is_one_window() -> None:
    """A single planned date is a window of one day."""
    windows = split_windows(["2026-09-08"], window_days=60)
    assert [(w.start, w.end, w.planned) for w in windows] == [
        ("2026-09-08", "2026-09-08", ["2026-09-08"])
    ]


def test_no_dates_no_windows() -> None:
    """Nothing planned means nothing to sweep."""
    assert split_windows([], window_days=60) == []


# --- sweep_window -------------------------------------------------------------


def _window(start: str, end: str, planned: list[str]) -> object:
    return SimpleNamespace(start=start, end=end, planned=planned)


def test_sweep_cuts_the_window_in_the_zone_and_lists_rooms_since_its_start(
    store: ActivityStore,
) -> None:
    """Window bounds are local midnights in the day zone."""
    client = FakeClient(_result([]))

    sweep_window(store, client, NY, _window("2026-09-07", "2026-09-09", []), _group)

    assert client.starts == [datetime(2026, 9, 7, tzinfo=NY)]
    assert client.windows == [
        (datetime(2026, 9, 7, tzinfo=NY), datetime(2026, 9, 10, tzinfo=NY))
    ]


def test_messages_land_on_their_date_in_the_zone(store: ActivityStore) -> None:
    """A 21:30 evening message belongs to its New York day, not the next UTC day."""
    late = _msg("late", datetime(2026, 9, 9, 1, 30, tzinfo=UTC))  # Sep 8, 21:30 NY
    client = FakeClient(_result([late]))

    sweep_window(store, client, NY, _window("2026-09-08", "2026-09-09", []), _group)

    assert [m.id for m in store.load_webex_messages("2026-09-08")] == ["late"]
    assert store.load_webex_messages("2026-09-09") == []


def test_a_sweep_never_shrinks_a_stored_day(store: ActivityStore) -> None:
    """A message the API no longer returns stays; a new one is added."""
    noon = datetime(2026, 9, 8, 16, tzinfo=UTC)
    store.store_webex_conversations("2026-09-08", _group([_msg("old", noon)]))
    client = FakeClient(_result([_msg("new", noon.replace(hour=17))]))

    sweep_window(store, client, NY, _window("2026-09-08", "2026-09-08", []), _group)

    assert {m.id for m in store.load_webex_messages("2026-09-08")} == {"old", "new"}
    assert store.unlinked_message_ids("2026-09-08") == set()


def test_planned_dates_are_marked_fetched_when_every_room_succeeded(
    store: ActivityStore,
) -> None:
    """A day with no messages is still a fetched day."""
    client = FakeClient(_result([]))

    report = sweep_window(
        store,
        client,
        NY,
        _window("2026-09-07", "2026-09-09", ["2026-09-07", "2026-09-09"]),
        _group,
    )

    rows = store._conn.execute("SELECT date FROM fetch_log ORDER BY date").fetchall()
    assert [r["date"] for r in rows] == ["2026-09-07", "2026-09-09"]
    assert report.marked == ["2026-09-07", "2026-09-09"]


def test_unplanned_dates_in_the_window_keep_their_fetch_record(
    store: ActivityStore,
) -> None:
    """Merging into a final day does not change when it was fetched."""
    store._conn.execute(
        "INSERT INTO fetch_log (date, platform, fetched_at) "
        "VALUES ('2026-09-08', 'webex', '2026-09-20T12:00:00+00:00')"
    )
    store._conn.commit()
    noon = datetime(2026, 9, 8, 16, tzinfo=UTC)
    client = FakeClient(_result([_msg("a", noon)]))

    sweep_window(
        store, client, NY, _window("2026-09-07", "2026-09-09", ["2026-09-07"]), _group
    )

    row = store._conn.execute(
        "SELECT fetched_at FROM fetch_log WHERE date = '2026-09-08'"
    ).fetchone()
    assert row["fetched_at"] == "2026-09-20T12:00:00+00:00"


def test_a_failed_room_keeps_the_merge_but_marks_nothing(store: ActivityStore) -> None:
    """Messages found are kept; the dates stay unfinished so the next run retries."""
    noon = datetime(2026, 9, 8, 16, tzinfo=UTC)
    client = FakeClient(_result([_msg("a", noon)], failed={"r9": "502"}))

    report = sweep_window(
        store, client, NY, _window("2026-09-08", "2026-09-08", ["2026-09-08"]), _group
    )

    assert [m.id for m in store.load_webex_messages("2026-09-08")] == ["a"]
    assert store._conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 0
    assert report.marked == []
    assert report.failed_rooms == {"r9": "502"}


def test_a_flagged_date_is_cleared_by_a_complete_sweep(store: ActivityStore) -> None:
    """A re-dated day is unflagged once every room was read again."""
    store._conn.execute(
        "INSERT INTO fetch_log (date, platform, fetched_at) "
        "VALUES ('2026-09-08', 'webex', '2026-09-20T12:00:00+00:00')"
    )
    store._conn.commit()
    store.mark_needs_refetch(["2026-09-08"])
    client = FakeClient(_result([]))

    sweep_window(
        store, client, NY, _window("2026-09-08", "2026-09-08", ["2026-09-08"]), _group
    )

    assert store.webex_fetch_is_final("2026-09-08", NY) is True
