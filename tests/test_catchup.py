"""catch_up brings a database up to date and reports what it did, with no CLI."""

from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from summarizer.common.persistence import ActivityStore
from summarizer.webex.catchup import catch_up
from summarizer.webex.client import SweepResult

NY = ZoneInfo("America/New_York")


def _store_with_one_final_day(tmp_path: Path) -> ActivityStore:
    """A database whose only fetched day is Sep 1, fetched well after it ended."""
    store = ActivityStore(db_path=tmp_path / "c.db")
    store._conn.execute(
        "INSERT INTO fetch_log (date, platform, fetched_at) "
        "VALUES ('2026-09-01', 'webex', '2026-09-02T12:00:00+00:00')"
    )
    store._conn.commit()
    return store


def _runner(failed: dict[str, str] | None = None) -> MagicMock:
    """A runner whose client reads no messages and, optionally, fails rooms."""
    runner = MagicMock()
    runner.config.context_window_minutes = 15
    runner.get_user_id.return_value = "me"
    runner._group_conversations.side_effect = lambda msgs, window, uid: []
    runner.client.rooms_active_since.return_value = [object()]
    runner.client.sweep_messages.return_value = SweepResult([], failed or {}, 1)
    runner.client.get_meetings_with_details.return_value = []
    return runner


def test_gaps_up_to_until_are_swept_and_marked(tmp_path: Path) -> None:
    """Days after the last synced one are fetched in one pass and recorded."""
    store = _store_with_one_final_day(tmp_path)
    runner = _runner()

    report = catch_up(store, NY, lambda first_date: runner, until="2026-09-04")

    assert report.marked == ["2026-09-02", "2026-09-03", "2026-09-04"]
    assert report.failed_windows == 0
    runner.client.sweep_messages.assert_called_once()
    rows = store._conn.execute(
        "SELECT date FROM fetch_log WHERE needs_refetch = 0 ORDER BY date"
    ).fetchall()
    assert [r["date"] for r in rows] == [
        "2026-09-01",
        "2026-09-02",
        "2026-09-03",
        "2026-09-04",
    ]


def test_a_complete_database_never_builds_a_runner(tmp_path: Path) -> None:
    """With nothing to fetch there is no login and no Webex call."""
    store = _store_with_one_final_day(tmp_path)
    make_runner = MagicMock()

    report = catch_up(store, NY, make_runner, until="2026-09-01")

    make_runner.assert_not_called()
    assert report.marked == []
    assert report.dates == []


def test_a_failed_room_leaves_the_dates_unfinished(tmp_path: Path) -> None:
    """A day is never recorded as complete with a room missing."""
    store = _store_with_one_final_day(tmp_path)
    runner = _runner(failed={"room9": "502 Bad Gateway"})

    report = catch_up(store, NY, lambda first_date: runner, until="2026-09-03")

    assert report.failed_windows == 1
    assert report.marked == []
    fetched = store._conn.execute(
        "SELECT date FROM fetch_log WHERE date > '2026-09-01'"
    ).fetchall()
    assert fetched == []


def test_failed_meetings_are_counted_and_chats_stay_saved(tmp_path: Path) -> None:
    """A meetings error is reported; the days are still marked fetched."""
    store = _store_with_one_final_day(tmp_path)
    runner = _runner()
    runner.client.get_meetings_with_details.side_effect = ValueError("meetings down")

    report = catch_up(store, NY, lambda first_date: runner, until="2026-09-02")

    assert report.marked == ["2026-09-02"]
    assert report.failed_meetings == 1


def test_progress_lines_go_to_say(tmp_path: Path) -> None:
    """The caller decides where progress is shown."""
    store = _store_with_one_final_day(tmp_path)
    lines: list[str] = []

    catch_up(
        store,
        NY,
        lambda first_date: _runner(),
        until="2026-09-02",
        say=lambda text, **_kw: lines.append(text),
    )

    assert any("2026-09-02 .. 2026-09-02" in line for line in lines)
