"""WebexRunner must group the union of stored and fetched messages."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from summarizer.common.models import Conversation, Message, SpaceType, User
from summarizer.common.persistence import ActivityStore
from summarizer.webex.config import WebexConfig
from summarizer.webex.runner import WebexRunner

BOB = User(id="bob", display_name="Bob")


def _msg(msg_id: str, minute: int) -> Message:
    return Message(
        id=msg_id,
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=BOB,
        recipients=[],
        timestamp=datetime(2026, 9, 8, 14, minute, tzinfo=UTC),
        content=msg_id,
    )


def _as_conversation(messages: list[Message]) -> Conversation:
    return Conversation(
        id="g-1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[BOB],
        messages=messages,
        start_time=messages[0].timestamp,
        end_time=messages[-1].timestamp,
        duration_seconds=0,
    )


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ActivityStore:
    """A store with a pinned zone, so no system lookup happens."""
    monkeypatch.delenv("SUMMARIZER_DAY_TIMEZONE", raising=False)
    s = ActivityStore(db_path=tmp_path / "t.db")
    s.set_meta("day_timezone", "America/New_York")
    return s


def _run(
    store: ActivityStore,
    fetched: list[Message],
    activity: MagicMock | None = None,
    meetings: MagicMock | None = None,
    include_meetings: bool = False,
    db_path: Path | None = None,
    store_factory: MagicMock | None = None,
    **run_kwargs: object,
) -> list[Message]:
    """Run one date and return the messages handed to grouping."""
    runner = WebexRunner(
        WebexConfig(
            user_email="me@example.com",
            target_date=datetime(2026, 9, 8),
            webex_token="t",
        ),
        db_path=db_path,
    )
    grouped: list[Message] = []

    def fake_group(messages: list[Message], *_args: object) -> list[Conversation]:
        grouped.extend(messages)
        return [_as_conversation(messages)] if messages else []

    with (
        patch(
            "summarizer.webex.runner.ActivityStore",
            new=store_factory or MagicMock(return_value=store),
        ),
        patch.object(WebexRunner, "connect"),
        patch.object(
            WebexRunner, "get_activity", new=activity or MagicMock(return_value=fetched)
        ),
        patch.object(WebexRunner, "get_user_id", return_value="me"),
        patch.object(WebexRunner, "_group_conversations", side_effect=fake_group),
        patch.object(
            WebexRunner, "_fetch_meetings", new=meetings or MagicMock(return_value=[])
        ),
        patch("summarizer.webex.runner.display_conversations"),
        patch("summarizer.webex.runner.display_conversations_summary"),
        patch("summarizer.webex.runner.display_meetings"),
        patch("summarizer.webex.runner.display_meetings_summary"),
        patch.object(ActivityStore, "export_json"),
    ):
        runner.client = MagicMock()
        runner.run(include_meetings=include_meetings, **run_kwargs)  # type: ignore[arg-type]
    return grouped


def test_runner_groups_the_union_of_stored_and_fetched(store: ActivityStore) -> None:
    """A fetch that returns fewer messages still groups, and stores, the stored ones."""
    store.store_webex_conversations(
        "2026-09-08", [_as_conversation([_msg("m1", 1), _msg("m2", 2)])]
    )
    grouped = _run(store, [_msg("m1", 1)], force_refresh=True)
    assert sorted(m.id for m in grouped) == ["m1", "m2"]
    assert {m.id for m in store.load_webex_messages("2026-09-08")} == {"m1", "m2"}
    assert store.unlinked_message_ids("2026-09-08") == set()


def test_runner_adds_new_messages_to_the_stored_day(store: ActivityStore) -> None:
    """New messages from the API join the stored ones."""
    store.store_webex_conversations("2026-09-08", [_as_conversation([_msg("m1", 1)])])
    _run(store, [_msg("m1", 1), _msg("m9", 9)], force_refresh=True)
    assert {m.id for m in store.load_webex_messages("2026-09-08")} == {"m1", "m9"}


def test_runner_uses_the_given_database_path(
    store: ActivityStore, tmp_path: Path
) -> None:
    """The update command with --db-path must write to that database, not the default one."""
    factory = MagicMock(return_value=store)
    target = tmp_path / "other.db"

    _run(store, [], db_path=target, store_factory=factory, force_refresh=True)

    factory.assert_called_once_with(db_path=target)


def test_chat_save_failure_leaves_no_fetch_record_and_no_meetings(
    store: ActivityStore,
) -> None:
    """Meetings must not mark a day fetched before its chats are saved."""
    from summarizer.common.models import Meeting, User

    meeting = Meeting(
        id="m",
        title="Sync",
        start_time=datetime(2026, 9, 8, 14, tzinfo=UTC),
        end_time=datetime(2026, 9, 8, 15, tzinfo=UTC),
        duration_seconds=3600,
        host=User(id="h", display_name="Host"),
    )
    with (
        patch.object(
            ActivityStore,
            "store_webex_conversations",
            side_effect=RuntimeError("database is locked"),
        ),
        pytest.raises(RuntimeError),
    ):
        _run(
            store,
            [_msg("m1", 1)],
            include_meetings=True,
            meetings=MagicMock(return_value=[meeting]),
            force_refresh=True,
        )

    assert store.load_webex_meetings("2026-09-08") == []
    assert store._conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 0


def test_adding_meetings_never_writes_a_fetch_record(store: ActivityStore) -> None:
    """Only a chat save may mark a date as fetched."""
    from summarizer.common.models import Meeting, User

    meeting = Meeting(
        id="m",
        title="Sync",
        start_time=datetime(2026, 9, 8, 14, tzinfo=UTC),
        end_time=datetime(2026, 9, 8, 15, tzinfo=UTC),
        duration_seconds=3600,
        host=User(id="h", display_name="Host"),
    )

    store.add_missing_webex_meetings("2026-09-08", [meeting])

    assert store._conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 0
