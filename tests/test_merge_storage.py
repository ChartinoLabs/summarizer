"""A re-fetch merges into the stored day; chat rows are never lost."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from summarizer.common.grouping import group_all_conversations
from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore, merge_messages

ME = User(id="me", display_name="Me")
BOB = User(id="bob", display_name="Bob")
DAY = "2026-09-08"
NEXT_DAY = "2026-09-09"


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _msg(msg_id: str, minute: int, content: str = "hi", space: str = "s1") -> Message:
    return Message(
        id=msg_id,
        space_id=space,
        space_type=SpaceType.GROUP,
        space_name=space,
        sender=BOB,
        recipients=[],
        timestamp=datetime(2026, 9, 8, 14, minute, tzinfo=UTC),
        content=content,
    )


def _conv(conv_id: str, messages: list[Message]) -> Conversation:
    return Conversation(
        id=conv_id,
        space_id=messages[0].space_id,
        space_type=SpaceType.GROUP,
        participants=[BOB],
        messages=messages,
        start_time=messages[0].timestamp,
        end_time=messages[-1].timestamp,
        duration_seconds=0,
    )


def _ids(store: ActivityStore, date: str) -> set[str]:
    rows = store._conn.execute("SELECT id FROM messages WHERE date = ?", (date,))
    return {r["id"] for r in rows}


def _linked(store: ActivityStore, date: str) -> set[str]:
    rows = store._conn.execute(
        """SELECT cm.message_id FROM conversation_messages cm
           JOIN conversations c ON c.id = cm.conversation_id WHERE c.date = ?""",
        (date,),
    )
    return {r["message_id"] for r in rows}


def test_store_never_deletes_message_rows(store: ActivityStore) -> None:
    """Storing a smaller result must leave every stored message row in place."""
    store.store_webex_conversations(
        DAY, [_conv("c1", [_msg("m1", 1), _msg("m2", 2), _msg("m3", 3)])]
    )
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1)])])
    assert _ids(store, DAY) == {"m1", "m2", "m3"}


def test_load_webex_messages_returns_the_whole_day_in_order(
    store: ActivityStore,
) -> None:
    """The loader returns every message of the date, oldest first."""
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m2", 2), _msg("m1", 1)])])
    assert [m.id for m in store.load_webex_messages(DAY)] == ["m1", "m2"]


def test_merge_messages_union_with_fetched_winning() -> None:
    """The union keeps stored-only messages and lets the fetched copy win."""
    stored = [_msg("m1", 1, "old"), _msg("m2", 2)]
    fetched = [_msg("m1", 1, "edited"), _msg("m3", 3)]
    merged = merge_messages(stored, fetched)
    assert [m.id for m in merged] == ["m1", "m2", "m3"]
    assert merged[0].content == "edited"


def test_refetch_with_fewer_messages_keeps_every_stored_message(
    store: ActivityStore,
) -> None:
    """The merge flow: a smaller fetch still leaves all messages linked and visible."""
    store.store_webex_conversations(
        DAY, [_conv("c1", [_msg("m1", 1), _msg("m2", 2), _msg("m3", 3)])]
    )
    union = merge_messages(store.load_webex_messages(DAY), [_msg("m1", 1)])
    store.store_webex_conversations(DAY, [_conv("c1", union)])
    assert _ids(store, DAY) == {"m1", "m2", "m3"}
    assert _linked(store, DAY) == {"m1", "m2", "m3"}


def test_refetch_with_new_messages_adds_them_and_regroups_whole_day(
    store: ActivityStore,
) -> None:
    """New messages join the same single conversation as the earlier ones."""
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1)])])
    union = merge_messages(
        store.load_webex_messages(DAY), [_msg("m1", 1), _msg("m2", 5)]
    )
    store.store_webex_conversations(DAY, [_conv("c1", union)])
    loaded = store.load_webex_conversations(DAY)
    assert len(loaded) == 1
    assert [m.id for m in loaded[0].messages] == ["m1", "m2"]


def test_edited_message_content_is_updated(store: ActivityStore) -> None:
    """A message stored again with new text takes the new text."""
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1, "before")])])
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1, "after")])])
    assert store.load_webex_messages(DAY)[0].content == "after"


def test_message_moved_to_new_date_leaves_old_conversation(
    store: ActivityStore,
) -> None:
    """A message re-dated by a later fetch disappears from its old conversation."""
    store.store_webex_conversations(
        NEXT_DAY, [_conv("c1", [_msg("m1", 1), _msg("m2", 2)])]
    )
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1)])])
    assert _ids(store, DAY) == {"m1"}
    assert _linked(store, NEXT_DAY) == {"m2"}


def test_emptied_conversation_is_deleted(store: ActivityStore) -> None:
    """A conversation left with no messages after a move is removed."""
    store.store_webex_conversations(NEXT_DAY, [_conv("c1", [_msg("m1", 1)])])
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1)])])
    assert store.load_webex_conversations(NEXT_DAY) == []


def test_meetings_untouched_by_chat_merge(store: ActivityStore) -> None:
    """Chat merges never touch meetings."""
    store._conn.execute("INSERT INTO users (id, display_name) VALUES ('h', 'Host')")
    store._conn.execute(
        """INSERT INTO meetings
              (id, date, title, start_time, end_time, duration_seconds, host_id)
           VALUES ('mt', ?, 'Standup', 'a', 'b', 60, 'h')""",
        (DAY,),
    )
    store._conn.commit()
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1)])])
    assert store._conn.execute("SELECT COUNT(*) FROM meetings").fetchone()[0] == 1


def test_unlinked_message_ids_reports_orphans(store: ActivityStore) -> None:
    """A stored message that no conversation shows is reported."""
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1), _msg("m2", 2)])])
    store.store_webex_conversations(DAY, [_conv("c1", [_msg("m1", 1)])])
    assert store.unlinked_message_ids(DAY) == {"m2"}


def test_every_fetched_message_is_in_exactly_one_conversation() -> None:
    """Grouping conserves messages when all_messages is on."""
    base = datetime(2026, 9, 8, 14, 0, tzinfo=UTC)
    messages = [
        Message(
            id=f"m{i}",
            space_id=space,
            space_type=stype,
            space_name=space,
            sender=sender,
            recipients=[],
            timestamp=base + timedelta(minutes=gap),
            content="x",
        )
        for i, (space, stype, sender, gap) in enumerate(
            [
                ("dm1", SpaceType.DM, BOB, 0),
                ("dm1", SpaceType.DM, ME, 2),
                ("dm1", SpaceType.DM, BOB, 120),
                ("g1", SpaceType.GROUP, BOB, 1),
                ("g1", SpaceType.GROUP, BOB, 300),
                ("g2", SpaceType.GROUP, ME, 3),
            ]
        )
    ]
    groups = group_all_conversations(
        messages,
        timedelta(minutes=15),
        ME.id,
        include_passive=False,
        client=None,
        all_messages=True,
    )
    flat = [m.id for c in groups for m in c.messages]
    assert sorted(flat) == sorted(m.id for m in messages)
