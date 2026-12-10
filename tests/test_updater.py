"""The update plan, the update loop and the API-versus-database check."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore
from summarizer.webex.updater import dates_to_update, run_update, verify_day

NY = ZoneInfo("America/New_York")
BOB = User(id="bob", display_name="Bob")


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _log(store: ActivityStore, date: str, fetched_at: str) -> None:
    store._conn.execute(
        "INSERT OR REPLACE INTO fetch_log (date, platform, fetched_at) "
        "VALUES (?, 'webex', ?)",
        (date, fetched_at),
    )
    store._conn.commit()


def _msg(msg_id: str, when: datetime) -> Message:
    return Message(
        id=msg_id,
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=BOB,
        recipients=[],
        timestamp=when,
        content="hi",
    )


def _store_messages(store: ActivityStore, date: str, messages: list[Message]) -> None:
    convo = Conversation(
        id=f"c-{date}",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[BOB],
        messages=messages,
        start_time=messages[0].timestamp,
        end_time=messages[-1].timestamp,
        duration_seconds=0,
    )
    store.store_webex_conversations(date, [convo])


def test_dates_include_never_synced_gap(store: ActivityStore) -> None:
    """A date between two synced dates with no fetch_log row is planned."""
    _log(store, "2026-09-01", "2026-09-03T12:00:00+00:00")
    _log(store, "2026-09-03", "2026-09-05T12:00:00+00:00")

    dates = dates_to_update(store, NY, None, "2026-09-03", "2026-09-10")

    assert dates == ["2026-09-02"]


def test_dates_exclude_final_days(store: ActivityStore) -> None:
    """A day fetched well after it ended is not planned again."""
    _log(store, "2026-09-01", "2026-09-02T12:00:00+00:00")

    assert dates_to_update(store, NY, None, "2026-09-01", "2026-09-10") == []


def test_dates_include_mid_day_fetch(store: ActivityStore) -> None:
    """A day fetched before it ended is planned again."""
    _log(store, "2026-09-01", "2026-09-01T15:00:00+00:00")

    assert dates_to_update(store, NY, None, "2026-09-01", "2026-09-10") == [
        "2026-09-01"
    ]


def test_dates_include_today_even_if_fetched_today(store: ActivityStore) -> None:
    """Today is never final, so it is always planned."""
    _log(store, "2026-09-10", "2026-09-10T15:00:00+00:00")

    assert dates_to_update(store, NY, None, None, "2026-09-10") == ["2026-09-10"]


def test_since_and_until_bound_the_plan(store: ActivityStore) -> None:
    """Explicit bounds win over the first synced date and today."""
    _log(store, "2026-09-01", "2026-09-02T12:00:00+00:00")

    dates = dates_to_update(store, NY, "2026-09-04", "2026-09-05", "2026-09-10")

    assert dates == ["2026-09-04", "2026-09-05"]


def test_empty_database_plans_only_today(store: ActivityStore) -> None:
    """With nothing synced and no --since there is no gap to fill."""
    assert dates_to_update(store, NY, None, None, "2026-09-10") == ["2026-09-10"]


def test_failed_date_is_reported_and_others_continue() -> None:
    """One failing date does not stop the rest."""
    fetched: list[str] = []

    def fetch(date: str) -> None:
        if date == "2026-09-02":
            raise RuntimeError("502")
        fetched.append(date)

    report = run_update(["2026-09-01", "2026-09-02", "2026-09-03"], fetch)

    assert fetched == ["2026-09-01", "2026-09-03"]
    assert report.done == ["2026-09-01", "2026-09-03"]
    assert report.failed == {"2026-09-02": "502"}


def test_stop_on_error_stops_at_first_failure() -> None:
    """With stop_on_error the later dates are not fetched."""
    fetch = MagicMock(side_effect=[None, RuntimeError("boom"), None])

    report = run_update(["a", "b", "c"], fetch, stop_on_error=True)

    assert fetch.call_count == 2
    assert report.failed == {"b": "boom"}


def test_dry_run_lists_without_fetching() -> None:
    """A dry run reports the plan and never calls fetch."""
    fetch = MagicMock()

    report = run_update(["2026-09-01", "2026-09-02"], fetch, dry_run=True)

    fetch.assert_not_called()
    assert report.planned == ["2026-09-01", "2026-09-02"]
    assert report.done == []


def test_verify_reports_missing_ids(store: ActivityStore) -> None:
    """A message the API returns and the database lacks is reported."""
    noon = datetime(2026, 9, 8, 16, 0, tzinfo=UTC)
    _store_messages(store, "2026-09-08", [_msg("have", noon)])

    diff = verify_day(store, NY, "2026-09-08", [_msg("have", noon), _msg("lost", noon)])

    assert diff.api_count == 2
    assert diff.db_count == 1
    assert diff.missing_ids == ["lost"]
    assert diff.clean is False


def test_verify_clean_day_has_no_diff(store: ActivityStore) -> None:
    """When every API message is stored under its date the day is clean."""
    noon = datetime(2026, 9, 8, 16, 0, tzinfo=UTC)
    _store_messages(store, "2026-09-08", [_msg("have", noon)])

    diff = verify_day(store, NY, "2026-09-08", [_msg("have", noon)])

    assert diff.clean is True
    assert diff.missing_ids == []
    assert diff.misdated_ids == []


def test_verify_reports_message_stored_under_another_date(
    store: ActivityStore,
) -> None:
    """A message stored under a different date than its zone date is reported."""
    late = datetime(2026, 9, 9, 1, 30, tzinfo=UTC)  # Sep 8, 21:30 in New York
    _store_messages(store, "2026-09-09", [_msg("late", late)])

    diff = verify_day(store, NY, "2026-09-08", [_msg("late", late)])

    assert diff.missing_ids == []
    assert diff.misdated_ids == ["late"]
    assert diff.clean is False


def test_dates_refetch_marks_final_dates_unfinished(store: ActivityStore) -> None:
    """Dates a re-dating will touch are planned even though their fetch is final."""
    _log(store, "2026-09-01", "2026-09-02T12:00:00+00:00")
    _log(store, "2026-09-02", "2026-09-03T12:00:00+00:00")

    dates = dates_to_update(
        store, NY, None, "2026-09-02", "2026-09-10", refetch={"2026-09-02"}
    )

    assert dates == ["2026-09-02"]


class _ServerError(Exception):
    """Stands in for webexpythonsdk's ApiError, which carries a status code."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"[{status_code}] error")
        self.status_code = status_code


def test_transient_server_error_is_retried_then_succeeds() -> None:
    """A 502 on the first try does not fail the date."""
    attempts = {"n": 0}

    def fetch(date: str) -> None:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _ServerError(502)

    report = run_update(["2026-09-01"], fetch, retry_delay=0)

    assert attempts["n"] == 3
    assert report.done == ["2026-09-01"]
    assert report.failed == {}


def test_server_error_that_persists_is_reported_after_three_attempts() -> None:
    """After the last attempt the date is reported as failed."""
    fetch = MagicMock(side_effect=_ServerError(503))

    report = run_update(["2026-09-01"], fetch, retry_delay=0)

    assert fetch.call_count == 3
    assert "503" in report.failed["2026-09-01"]


def test_client_error_is_not_retried() -> None:
    """A 401 or 404 will not get better, so it fails at once."""
    fetch = MagicMock(side_effect=_ServerError(401))

    report = run_update(["2026-09-01"], fetch, retry_delay=0)

    assert fetch.call_count == 1
    assert "2026-09-01" in report.failed


def test_default_start_includes_dates_a_redating_will_touch(
    store: ActivityStore,
) -> None:
    """Touched dates before the first fetch record are still planned."""
    _log(store, "2026-09-05", "2026-09-07T12:00:00+00:00")

    dates = dates_to_update(
        store, NY, None, "2026-09-05", "2026-09-10", refetch={"2026-09-02"}
    )

    assert dates[:2] == ["2026-09-02", "2026-09-03"]


def test_default_start_includes_stored_messages_with_no_fetch_record(
    store: ActivityStore,
) -> None:
    """A day holding messages but no fetch record (after a failed re-dating)."""
    _store_messages(
        store, "2026-09-01", [_msg("m", datetime(2026, 9, 1, 16, tzinfo=UTC))]
    )
    store._conn.execute("DELETE FROM fetch_log")
    store._conn.commit()
    _log(store, "2026-09-03", "2026-09-05T12:00:00+00:00")

    dates = dates_to_update(store, NY, None, "2026-09-03", "2026-09-10")

    assert dates == ["2026-09-01", "2026-09-02"]


def test_include_final_plans_every_date_in_range(store: ActivityStore) -> None:
    """With include_final a final day is planned again."""
    _log(store, "2026-09-01", "2026-09-02T12:00:00+00:00")

    dates = dates_to_update(
        store, NY, None, "2026-09-02", "2026-09-10", include_final=True
    )

    assert dates == ["2026-09-01", "2026-09-02"]
