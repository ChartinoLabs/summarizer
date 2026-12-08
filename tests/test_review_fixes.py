"""Fixes from the whole-branch review: users, meetings, retries and verify."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
import requests

from summarizer.common.models import (
    Conversation,
    Meeting,
    MeetingSummary,
    Message,
    SpaceType,
    TranscriptSnippet,
    User,
)
from summarizer.common.persistence import ActivityStore
from summarizer.webex.updater import is_transient, run_update, verify_day

HOST = User(id="h", display_name="Host")
NY = ZoneInfo("America/New_York")
DAY = "2026-09-08"


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _meeting(
    start: datetime,
    meeting_id: str = "inst1",
    overview: str | None = None,
    transcript: bool = False,
) -> Meeting:
    return Meeting(
        id=meeting_id,
        title="Sync",
        start_time=start,
        end_time=start.replace(minute=30),
        duration_seconds=1800,
        host=HOST,
        summary=MeetingSummary(overview=overview, notes=["n"]) if overview else None,
        transcript_snippets=(
            [TranscriptSnippet(speaker=HOST, text="hello", start_time=start)]
            if transcript
            else []
        ),
        transcript_id="t1" if transcript else None,
        transcript_vtt="WEBVTT" if transcript else None,
    )


def _message(msg_id: str) -> Message:
    return Message(
        id=msg_id,
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=HOST,
        recipients=[],
        timestamp=datetime(2026, 9, 8, 16, tzinfo=UTC),
        content="hi",
    )


# --- 5: a placeholder never replaces a real name --------------------------


def test_deleted_user_placeholder_never_replaces_a_real_name(
    store: ActivityStore,
) -> None:
    """One re-fetch cannot rename a person across every stored day."""
    store._upsert_user(User(id="jane", display_name="Jane Doe"))
    store._upsert_user(User(id="jane", display_name="[Deleted User]"))

    assert store._load_user("jane").display_name == "Jane Doe"


def test_a_real_name_replaces_the_placeholder(store: ActivityStore) -> None:
    """The placeholder is only a stand-in, so a real name wins over it."""
    store._upsert_user(User(id="jane", display_name="[Deleted User]"))
    store._upsert_user(User(id="jane", display_name="Jane Doe"))

    assert store._load_user("jane").display_name == "Jane Doe"


# --- 6: re-dating does not duplicate meetings ------------------------------


def test_meeting_stored_under_another_date_is_not_added_again(
    store: ActivityStore,
) -> None:
    """The same meeting instant under the old date is not stored a second time."""
    start = datetime(2026, 9, 9, 1, 0, tzinfo=UTC)
    store.store_webex_meetings("2026-09-09", [_meeting(start)])

    added = store.add_missing_webex_meetings(DAY, [_meeting(start)])

    assert added == 0
    count = store._conn.execute("SELECT COUNT(*) FROM meetings").fetchone()[0]
    assert count == 1


def test_recurring_meeting_on_another_day_is_still_added(store: ActivityStore) -> None:
    """Same series id at a different time is a different occurrence."""
    store.store_webex_meetings(
        "2026-09-07", [_meeting(datetime(2026, 9, 7, 14, tzinfo=UTC))]
    )

    added = store.add_missing_webex_meetings(
        DAY, [_meeting(datetime(2026, 9, 8, 14, tzinfo=UTC))]
    )

    assert added == 1


# --- 11: a stored meeting gains what it was missing -------------------------


def test_stored_meeting_gains_a_summary_that_was_not_ready(
    store: ActivityStore,
) -> None:
    """A summary that appears later is filled in; nothing else changes."""
    start = datetime(2026, 9, 8, 14, tzinfo=UTC)
    store.store_webex_meetings(DAY, [_meeting(start)])

    store.add_missing_webex_meetings(DAY, [_meeting(start, overview="We agreed.")])

    stored = store.load_webex_meetings(DAY)[0]
    assert stored.summary is not None
    assert stored.summary.overview == "We agreed."


def test_stored_meeting_gains_a_transcript_that_was_not_ready(
    store: ActivityStore,
) -> None:
    """A transcript that appears later is filled in."""
    start = datetime(2026, 9, 8, 14, tzinfo=UTC)
    store.store_webex_meetings(DAY, [_meeting(start)])

    store.add_missing_webex_meetings(DAY, [_meeting(start, transcript=True)])

    stored = store.load_webex_meetings(DAY)[0]
    assert [s.text for s in stored.transcript_snippets] == ["hello"]
    assert stored.transcript_vtt == "WEBVTT"


def test_stored_summary_is_never_overwritten(store: ActivityStore) -> None:
    """Filling gaps never replaces what is stored."""
    start = datetime(2026, 9, 8, 14, tzinfo=UTC)
    store.store_webex_meetings(DAY, [_meeting(start, overview="Original")])

    store.add_missing_webex_meetings(DAY, [_meeting(start, overview="Changed")])

    stored = store.load_webex_meetings(DAY)[0]
    assert stored.summary is not None
    assert stored.summary.overview == "Original"


# --- 8: connection errors are retried --------------------------------------


def test_request_connection_errors_are_transient() -> None:
    """Dropped connections and timeouts from requests are retried."""
    assert is_transient(requests.exceptions.ConnectionError("reset"))
    assert is_transient(requests.exceptions.ReadTimeout("slow"))
    assert is_transient(requests.exceptions.ChunkedEncodingError("cut"))


class _CauseError(Exception):
    """An API error carrying the status code of its response."""

    def __init__(self, status_code: int) -> None:
        super().__init__(str(status_code))
        self.status_code = status_code


def test_wrapped_server_error_is_transient() -> None:
    """A ValueError raised from a 5xx response keeps its cause's status."""
    error = ValueError("Webex API error (503)")
    error.__cause__ = _CauseError(503)
    assert is_transient(error)


def test_wrapped_client_error_is_not_transient() -> None:
    """A ValueError raised from a 401 is not retried."""
    error = ValueError("Webex API authentication failed (401)")
    error.__cause__ = _CauseError(401)
    assert not is_transient(error)


def test_connection_error_is_retried_by_run_update() -> None:
    """A dropped connection on the first try does not fail the date."""
    fetch = MagicMock(side_effect=[requests.exceptions.ConnectionError("x"), None])

    report = run_update(["2026-09-01"], fetch, retry_delay=0)

    assert report.done == ["2026-09-01"]


# --- 10: verify reports stored messages no conversation shows ---------------


def test_verify_reports_messages_no_conversation_shows(store: ActivityStore) -> None:
    """A stored message with no conversation is a gap in the scrum tool's view."""
    convo = Conversation(
        id="c1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[HOST],
        messages=[_message("linked")],
        start_time=_message("x").timestamp,
        end_time=_message("x").timestamp,
        duration_seconds=0,
    )
    store.store_webex_conversations(DAY, [convo])
    store._conn.execute(
        "INSERT INTO messages (id, date, space_id, space_type, space_name, "
        "sender_id, timestamp, content) VALUES "
        "('orphan', ?, 's1', 'group', 's1', 'h', '2026-09-08T16:00:00+00:00', 'x')",
        (DAY,),
    )
    store._conn.commit()

    diff = verify_day(store, NY, DAY, [_message("linked"), _message("orphan")])

    assert diff.unlinked_ids == ["orphan"]
    assert diff.clean is False
