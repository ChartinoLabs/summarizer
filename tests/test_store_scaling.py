"""Store work must not grow with the size of the whole database.

A live database holds hundreds of thousands of messages and conversations. These
tests count SQLite work (virtual machine steps) so a query that scans a whole
table, or compares every message with every conversation of its day, fails here
long before it makes an update take hours.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore

BOB = User(id="bob", display_name="Bob")
DAY = "2026-12-07"
OTHER_DAY = "2026-12-01"
START = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
PROGRESS_EVERY = 100  # virtual machine steps between handler calls


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _steps(store: ActivityStore, work: Callable[[], object]) -> int:
    """Return the SQLite virtual machine steps ``work`` uses."""
    calls = 0

    def tick() -> int:
        nonlocal calls
        calls += 1
        return 0

    store._conn.set_progress_handler(tick, PROGRESS_EVERY)
    try:
        work()
    finally:
        store._conn.set_progress_handler(None, 0)
    return calls * PROGRESS_EVERY


def _bulk_messages(store: ActivityStore, date: str, count: int, prefix: str) -> None:
    """Insert ``count`` messages of ``date`` straight into the table."""
    store._conn.execute("INSERT OR IGNORE INTO users VALUES ('bob', 'Bob')")
    store._conn.executemany(
        "INSERT INTO messages (id, date, space_id, space_type, space_name,"
        " sender_id, timestamp, content) VALUES (?, ?, 's1', 'group', 's1',"
        " 'bob', ?, 'hi')",
        [(f"{prefix}{i}", date, f"{date}T10:00:00+00:00") for i in range(count)],
    )
    store._conn.commit()


def _bulk_conversations(store: ActivityStore, date: str, count: int) -> None:
    """Insert ``count`` conversations of ``date``, each linked to one message."""
    store._conn.executemany(
        "INSERT INTO conversations (id, date, space_id, space_type)"
        " VALUES (?, ?, 's1', 'group')",
        [(f"c-{date}-{i}", date) for i in range(count)],
    )
    store._conn.executemany(
        "INSERT INTO conversation_messages VALUES (?, ?, 0)",
        [(f"c-{date}-{i}", f"m-{date}-{i}") for i in range(count)],
    )
    store._conn.commit()


def test_unlinked_scan_is_linear_in_messages(store: ActivityStore) -> None:
    """Finding unlinked messages must not compare each with its day's conversations."""
    count = 1500
    _bulk_messages(store, DAY, count, "m-" + DAY + "-")
    _bulk_conversations(store, DAY, count)

    steps = _steps(store, store.dates_with_unlinked_messages)

    assert store.dates_with_unlinked_messages() == []
    assert steps < count * 120


def test_detaching_does_not_scan_every_conversation(store: ActivityStore) -> None:
    """Moving a day's messages must not read the conversations of other days."""
    _bulk_messages(store, OTHER_DAY, 6000, "m-" + OTHER_DAY + "-")
    _bulk_conversations(store, OTHER_DAY, 6000)
    message = Message(
        id="new-1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=BOB,
        recipients=[],
        timestamp=START + timedelta(minutes=1),
        content="hi",
    )
    convo = Conversation(
        id="c-new",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[BOB],
        messages=[message],
        start_time=message.timestamp,
        end_time=message.timestamp,
        duration_seconds=0,
    )

    steps = _steps(store, lambda: store.store_webex_conversations(DAY, [convo]))

    assert steps < 20000


def test_refreshing_a_user_does_not_scan_messages(store: ActivityStore) -> None:
    """Updating a user's name must not search every message for its sender."""
    _bulk_messages(store, DAY, 20000, "m-")

    steps = _steps(
        store, lambda: store._upsert_user(User(id="bob", display_name="Robert"))
    )

    row = store._conn.execute("SELECT display_name FROM users WHERE id='bob'")
    assert row.fetchone()[0] == "Robert"
    assert steps < 2000
