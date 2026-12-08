"""A date can be flagged for a re-fetch without losing its fetch record."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from summarizer.common.dayzone import stale_fetch_dates
from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore

NY = ZoneInfo("America/New_York")
BOB = User(id="bob", display_name="Bob")
DAY = "2026-09-08"
LONG_AFTER = "2026-09-20T12:00:00+00:00"


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _conv() -> Conversation:
    msg = Message(
        id="m1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=BOB,
        recipients=[],
        timestamp=datetime(2026, 9, 8, 16, tzinfo=UTC),
        content="hi",
    )
    return Conversation(
        id="c1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[BOB],
        messages=[msg],
        start_time=msg.timestamp,
        end_time=msg.timestamp,
        duration_seconds=0,
    )


def _log(store: ActivityStore, fetched_at: str = LONG_AFTER) -> None:
    store._conn.execute(
        "INSERT OR REPLACE INTO fetch_log (date, platform, fetched_at) "
        "VALUES (?, 'webex', ?)",
        (DAY, fetched_at),
    )
    store._conn.commit()


def _row(store: ActivityStore) -> sqlite3.Row | None:
    return store._conn.execute(
        "SELECT fetched_at, needs_refetch FROM fetch_log WHERE date = ?", (DAY,)
    ).fetchone()


def test_store_without_marking_leaves_the_fetch_record_alone(
    store: ActivityStore,
) -> None:
    """Regrouping stored messages is not a fetch."""
    _log(store)

    store.store_webex_conversations(DAY, [_conv()], mark_fetched=False)

    assert _row(store)["fetched_at"] == LONG_AFTER


def test_store_without_marking_creates_no_fetch_record(store: ActivityStore) -> None:
    """A never-fetched date does not become fetched by being regrouped."""
    store.store_webex_conversations(DAY, [_conv()], mark_fetched=False)

    assert _row(store) is None


def test_a_chat_fetch_clears_the_flag(store: ActivityStore) -> None:
    """Storing fetched chats resets needs_refetch."""
    _log(store)
    store.mark_needs_refetch([DAY])

    store.store_webex_conversations(DAY, [_conv()])

    assert _row(store)["needs_refetch"] == 0


def test_flagged_date_is_never_final(store: ActivityStore) -> None:
    """Even a fetch long after the day ended is unfinished once flagged."""
    _log(store)
    assert store.webex_fetch_is_final(DAY, NY) is True

    store.mark_needs_refetch([DAY])

    assert store.webex_fetch_is_final(DAY, NY) is False


def test_marking_a_date_without_a_record_does_nothing(store: ActivityStore) -> None:
    """Only dates that have a fetch record can be flagged."""
    store.mark_needs_refetch([DAY])

    assert _row(store) is None


def test_mark_dates_fetched_records_now_and_clears_the_flag(
    store: ActivityStore,
) -> None:
    """A sweep that covered every room marks its dates fetched."""
    _log(store, "2026-09-08T10:00:00+00:00")
    store.mark_needs_refetch([DAY])

    store.mark_dates_fetched([DAY, "2026-09-09"])

    row = _row(store)
    assert row["needs_refetch"] == 0
    assert row["fetched_at"] > "2026-12-01"
    count = store._conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0]
    assert count == 2


def test_old_database_gains_the_column(tmp_path: Path) -> None:
    """A database made before the flag existed is migrated on open."""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE fetch_log (date TEXT NOT NULL, platform TEXT NOT NULL, "
        "fetched_at TEXT NOT NULL, PRIMARY KEY (date, platform))"
    )
    conn.execute("INSERT INTO fetch_log VALUES (?, 'webex', ?)", (DAY, LONG_AFTER))
    conn.commit()
    conn.close()

    store = ActivityStore(db_path=db)

    assert _row(store)["needs_refetch"] == 0


def test_stale_fetch_dates_reports_flagged_and_unfinished(
    store: ActivityStore, tmp_path: Path
) -> None:
    """The read-only helper agrees with the store's own rule."""
    store._conn.executemany(
        "INSERT INTO fetch_log (date, platform, fetched_at) VALUES (?, 'webex', ?)",
        [
            ("2026-09-08", LONG_AFTER),
            ("2026-09-09", LONG_AFTER),
            ("2026-09-10", "2026-09-10T15:00:00+00:00"),
        ],
    )
    store._conn.commit()
    store.mark_needs_refetch(["2026-09-09"])
    store.close()

    stale = stale_fetch_dates(
        tmp_path / "t.db", ["2026-09-08", "2026-09-09", "2026-09-10", "2026-09-11"], NY
    )

    assert stale == ["2026-09-09", "2026-09-10"]


def test_stale_fetch_dates_reads_a_database_without_the_column(
    tmp_path: Path,
) -> None:
    """The scrum tool may read a database the Summarizer has not migrated yet."""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE fetch_log (date TEXT NOT NULL, platform TEXT NOT NULL, "
        "fetched_at TEXT NOT NULL, PRIMARY KEY (date, platform))"
    )
    conn.execute(
        "INSERT INTO fetch_log VALUES (?, 'webex', ?)",
        ("2026-09-10", "2026-09-10T15:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    assert stale_fetch_dates(db, ["2026-09-10"], NY) == ["2026-09-10"]
