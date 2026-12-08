"""Meetings are added, never replaced: stored ones keep their transcripts."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from summarizer.common.models import Meeting, TranscriptSnippet, User
from summarizer.common.persistence import ActivityStore

HOST = User(id="h", display_name="Host")
DAY = "2026-09-08"


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _meeting(meeting_id: str, hour: int, transcript: bool = False) -> Meeting:
    """Build a short meeting, optionally with one transcript snippet."""
    start = datetime(2026, 9, 8, hour, 0, tzinfo=UTC)
    snippets = (
        [TranscriptSnippet(speaker=HOST, text="hello", start_time=start)]
        if transcript
        else []
    )
    return Meeting(
        id=meeting_id,
        title=f"Meeting {meeting_id}",
        start_time=start,
        end_time=start.replace(minute=30),
        duration_seconds=1800,
        host=HOST,
        transcript_snippets=snippets,
    )


def test_adds_only_meetings_not_yet_stored(store: ActivityStore) -> None:
    """Only the meeting missing from the day is inserted."""
    store.store_webex_meetings(DAY, [_meeting("a", 10)])

    added = store.add_missing_webex_meetings(
        DAY, [_meeting("a", 10), _meeting("b", 15)]
    )

    assert added == 1
    assert {m.id for m in store.load_webex_meetings(DAY)} == {"a", "b"}


def test_stored_transcript_survives_an_add(store: ActivityStore) -> None:
    """The API stops returning transcripts, so the stored one must stay."""
    store.store_webex_meetings(DAY, [_meeting("a", 10, transcript=True)])

    # The API no longer returns the transcript; the stored one must stay.
    store.add_missing_webex_meetings(DAY, [_meeting("a", 10), _meeting("b", 15)])

    kept = {m.id: m for m in store.load_webex_meetings(DAY)}["a"]
    assert [s.text for s in kept.transcript_snippets] == ["hello"]


def test_add_with_nothing_new_changes_nothing(store: ActivityStore) -> None:
    """Adding meetings that are all stored leaves the day alone."""
    store.store_webex_meetings(DAY, [_meeting("a", 10, transcript=True)])

    assert store.add_missing_webex_meetings(DAY, [_meeting("a", 10)]) == 0
    assert len(store.load_webex_meetings(DAY)) == 1
