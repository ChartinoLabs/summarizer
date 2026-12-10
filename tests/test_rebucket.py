"""Messages bucketed in another zone are moved to their date in the pinned zone."""

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore

NY = ZoneInfo("America/New_York")
BOB = User(id="bob", display_name="Bob")
SEP8 = "2026-09-08"
SEP9 = "2026-09-09"
# 21:30 on Sep 8 in New York is 03:30 on Sep 9 in Paris (a +02:00 laptop).
LATE_EVENING = datetime(2026, 9, 9, 1, 30, tzinfo=UTC)
NOON = datetime(2026, 9, 8, 16, 0, tzinfo=UTC)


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
        content="hi",
    )


def _store_day(store: ActivityStore, date: str, messages: list[Message]) -> None:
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


def _group(messages: list[Message]) -> list[Conversation]:
    """Group messages into one conversation per call (they share one space)."""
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


def _dates(store: ActivityStore) -> dict[str, str]:
    rows = store._conn.execute("SELECT id, date FROM messages").fetchall()
    return {r["id"]: r["date"] for r in rows}


def test_message_at_2130_edt_stored_as_next_day_cest_is_moved_back(
    store: ActivityStore,
) -> None:
    """The message goes back to Sep 8 and leaves Sep 9's conversation."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])

    result = store.rebucket_messages(NY, group_fn=_group)

    assert result == {"moved": 1, "dates_touched": 2}
    assert _dates(store) == {"late": SEP8}
    assert store.load_webex_conversations(SEP9) == []
    assert [m.id for m in store.load_webex_messages(SEP8)] == ["late"]
    assert [c.messages[0].id for c in store.load_webex_conversations(SEP8)] == ["late"]
    assert store.unlinked_message_ids(SEP8) == set()


def test_dry_run_changes_nothing(store: ActivityStore) -> None:
    """A dry run reports the move and writes nothing."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])

    result = store.rebucket_messages(NY, dry_run=True)

    assert result == {"moved": 1, "dates_touched": 2}
    assert _dates(store) == {"late": SEP9}
    assert len(store.load_webex_conversations(SEP9)) == 1


def test_touched_dates_keep_their_fetch_record_and_are_flagged(
    store: ActivityStore,
) -> None:
    """The scrum tool still sees the day; the next update fetches it again."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])
    _store_day(
        store, "2026-09-10", [_msg("other", datetime(2026, 9, 10, 16, tzinfo=UTC))]
    )

    store.rebucket_messages(NY, group_fn=_group)

    rows = store._conn.execute(
        "SELECT date, needs_refetch FROM fetch_log WHERE platform = 'webex'"
    ).fetchall()
    assert {r["date"]: r["needs_refetch"] for r in rows} == {
        SEP9: 1,
        "2026-09-10": 0,
    }


def test_instants_are_not_changed(store: ActivityStore) -> None:
    """Only the date column moves; the stored instant stays byte for byte."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])
    before = store._conn.execute("SELECT timestamp FROM messages").fetchone()[0]

    store.rebucket_messages(NY, group_fn=_group)

    after = store._conn.execute("SELECT timestamp FROM messages").fetchone()[0]
    assert after == before


def test_correctly_dated_messages_are_left_alone(store: ActivityStore) -> None:
    """Nothing moves, and no fetch_log row is deleted."""
    _store_day(store, SEP8, [_msg("noon", NOON)])

    result = store.rebucket_messages(NY)

    assert result == {"moved": 0, "dates_touched": 0}
    assert _dates(store) == {"noon": SEP8}
    assert store._conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 1


def test_plan_lists_each_move_without_writing(store: ActivityStore) -> None:
    """plan_rebucket returns (id, old date, new date) and writes nothing."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])

    assert store.plan_rebucket(NY) == [("late", SEP9, SEP8)]
    assert _dates(store) == {"late": SEP9}


def test_bounds_limit_which_moves_are_planned(store: ActivityStore) -> None:
    """Only messages whose stored date is inside since..until are moved."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])

    assert store.plan_rebucket(NY, since="2026-09-10") == []
    assert store.plan_rebucket(NY, until="2026-09-08") == []
    assert store.plan_rebucket(NY, since=SEP9, until=SEP9) == [("late", SEP9, SEP8)]
    assert store.rebucket_messages(NY, since="2026-09-10") == {
        "moved": 0,
        "dates_touched": 0,
    }


def test_regroup_unlinked_repairs_a_half_finished_redating(
    store: ActivityStore,
) -> None:
    """Messages left without a conversation are grouped again, offline."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])
    store.rebucket_messages(NY)  # no group_fn: the interrupted case
    assert store.dates_with_unlinked_messages() == [SEP8]

    regrouped = store.regroup_unlinked(_group)

    assert regrouped == [SEP8]
    assert store.dates_with_unlinked_messages() == []
    assert len(store.load_webex_conversations(SEP8)) == 1


def test_regrouping_does_not_create_or_change_fetch_records(
    store: ActivityStore,
) -> None:
    """Regrouping is not a fetch."""
    _store_day(store, SEP9, [_msg("late", LATE_EVENING)])
    store.rebucket_messages(NY)
    before = store._conn.execute("SELECT date, fetched_at FROM fetch_log").fetchall()

    store.regroup_unlinked(_group)

    after = store._conn.execute("SELECT date, fetched_at FROM fetch_log").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
