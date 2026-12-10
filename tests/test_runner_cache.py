"""A date is served from cache only once its fetch is final."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from summarizer.common.models import Meeting, User
from summarizer.common.persistence import ActivityStore
from tests.test_runner_merge import _as_conversation, _msg, _run

DAY = "2026-09-08"
NY = ZoneInfo("America/New_York")


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ActivityStore:
    """A store with a pinned zone, so no system lookup happens."""
    monkeypatch.delenv("SUMMARIZER_DAY_TIMEZONE", raising=False)
    s = ActivityStore(db_path=tmp_path / "t.db")
    s.set_meta("day_timezone", "America/New_York")
    return s


def _seed(store: ActivityStore, fetched_at: str) -> None:
    store.store_webex_conversations(DAY, [_as_conversation([_msg("m1", 1)])])
    store._conn.execute(
        "UPDATE fetch_log SET fetched_at = ? WHERE date = ? AND platform = 'webex'",
        (fetched_at, DAY),
    )
    store._conn.commit()


def test_missing_fetch_log_row_is_not_final(store: ActivityStore) -> None:  # noqa: F811
    """A date never fetched is not final."""
    assert store.webex_fetch_is_final(DAY, NY) is False


def test_mid_day_fetch_is_refetched_on_next_run(store: ActivityStore) -> None:  # noqa: F811
    """A fetch taken at 14:00 New York time on the day itself is stale."""
    _seed(store, "2026-09-08T18:00:00+00:00")
    activity = MagicMock(return_value=[_msg("m1", 1), _msg("m2", 2)])
    _run(store, [], activity=activity)
    assert activity.call_count == 1
    assert {m.id for m in store.load_webex_messages(DAY)} == {"m1", "m2"}


def test_final_fetch_is_served_from_cache(store: ActivityStore) -> None:  # noqa: F811
    """A fetch taken after day end plus 6 hours is served from the database."""
    _seed(store, "2026-09-09T12:00:00+00:00")
    activity = MagicMock(return_value=[])
    _run(store, [], activity=activity)
    assert activity.call_count == 0


def test_force_refresh_ignores_a_final_fetch(store: ActivityStore) -> None:  # noqa: F811
    """force_refresh still re-fetches a final date."""
    _seed(store, "2026-09-09T12:00:00+00:00")
    activity = MagicMock(return_value=[])
    _run(store, [], activity=activity, force_refresh=True)
    assert activity.call_count == 1


def test_refetch_keeps_stored_meetings_and_adds_new_ones(
    store: ActivityStore,
) -> None:
    """Stored meetings (which Webex ages out) stay; later ones are added."""
    _seed(store, "2026-09-08T18:00:00+00:00")
    store._conn.execute("INSERT INTO users (id, display_name) VALUES ('h', 'Host')")
    store._conn.execute(
        """INSERT INTO meetings (id, date, title, start_time, end_time,
                                 duration_seconds, host_id)
           VALUES ('mt', ?, 'Standup', '2026-09-08T14:00:00+00:00',
                   '2026-09-08T14:30:00+00:00', 1800, 'h')""",
        (DAY,),
    )
    store._conn.commit()
    later = Meeting(
        id="late",
        title="Afternoon sync",
        start_time=datetime(2026, 9, 8, 20, 0, tzinfo=UTC),
        end_time=datetime(2026, 9, 8, 20, 30, tzinfo=UTC),
        duration_seconds=1800,
        host=User(id="h", display_name="Host"),
    )
    meetings = MagicMock(return_value=[later])
    _run(store, [], include_meetings=True, meetings=meetings)
    assert meetings.call_count == 1
    assert {m.id for m in store.load_webex_meetings(DAY)} == {"mt", "late"}
