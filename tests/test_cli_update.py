"""The update command plans from the database and writes nothing on a dry run."""

from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from summarizer.cli import app
from summarizer.common.persistence import ActivityStore


def _seed(db: Path) -> None:
    store = ActivityStore(db_path=db)
    store._conn.executemany(
        "INSERT INTO fetch_log (date, platform, fetched_at) VALUES (?, 'webex', ?)",
        [("2026-09-01", "2026-09-02T12:00:00+00:00")],
    )
    store._conn.commit()
    store.close()


def test_dry_run_lists_the_gap_and_never_connects(tmp_path: Path) -> None:
    """Dates after the last final fetch are listed; no runner is built."""
    db = tmp_path / "a.db"
    _seed(db)

    with patch("summarizer.cli.WebexRunner") as runner:
        result = CliRunner().invoke(
            app,
            [
                "webex",
                "update",
                "--dry-run",
                "--db-path",
                str(db),
                "--day-timezone",
                "America/New_York",
                "--until",
                "2026-09-03",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Day zone: America/New_York" in result.output
    assert "2 dates to fetch" in result.output
    assert "2026-09-02" in result.output and "2026-09-03" in result.output
    runner.assert_not_called()


def test_dry_run_changes_no_messages_or_fetch_log(tmp_path: Path) -> None:
    """A dry run leaves messages and fetch_log alone."""
    db = tmp_path / "b.db"
    _seed(db)

    CliRunner().invoke(
        app,
        ["webex", "update", "--dry-run", "--db-path", str(db), "--day-timezone", "UTC"],
    )

    store = ActivityStore(db_path=db)
    assert store._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert store._conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 1
    store.close()


def test_dry_run_plans_dates_a_rebucket_would_touch(tmp_path: Path) -> None:
    """A final date is still planned when messages would move into or out of it."""
    from datetime import UTC, datetime

    from summarizer.common.models import Conversation, Message, SpaceType, User

    db = tmp_path / "c.db"
    store = ActivityStore(db_path=db)
    bob = User(id="bob", display_name="Bob")
    late = Message(
        id="late",
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=bob,
        recipients=[],
        timestamp=datetime(2026, 9, 9, 1, 30, tzinfo=UTC),  # Sep 8 evening in NY
        content="hi",
    )
    convo = Conversation(
        id="c1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[bob],
        messages=[late],
        start_time=late.timestamp,
        end_time=late.timestamp,
        duration_seconds=0,
    )
    store.store_webex_conversations("2026-09-09", [convo])
    store._conn.execute(
        "INSERT OR REPLACE INTO fetch_log (date, platform, fetched_at) "
        "VALUES ('2026-09-08', 'webex', '2026-09-12T12:00:00+00:00')"
    )
    store._conn.execute(
        "UPDATE fetch_log SET fetched_at = '2026-09-12T12:00:00+00:00' "
        "WHERE date = '2026-09-09'"
    )
    store._conn.commit()
    store.close()

    result = CliRunner().invoke(
        app,
        [
            "webex", "update", "--dry-run", "--db-path", str(db),
            "--day-timezone", "America/New_York", "--until", "2026-09-09",
        ],
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    assert "2 dates to fetch" in result.output


def test_verify_reports_a_failed_day_and_continues(tmp_path: Path) -> None:
    """A Webex error on one day is reported; the next day is still checked."""
    from unittest.mock import MagicMock

    db = tmp_path / "v.db"
    ActivityStore(db_path=db).close()
    broken, working = MagicMock(), MagicMock()
    broken.get_activity.side_effect = RuntimeError("502 Bad Gateway")
    working.config.target_date = None
    working.get_activity.return_value = []

    with patch("summarizer.cli.WebexRunner", side_effect=[broken, working]):
        result = CliRunner().invoke(
            app,
            [
                "webex", "verify", "--db-path", str(db),
                "--since", "2026-09-01", "--until", "2026-09-02",
            ],
        )  # fmt: skip

    assert result.exit_code == 1
    assert "2026-09-01  ERROR: 502 Bad Gateway" in result.output
    assert "2026-09-02  api=0 db=0" in result.output


def _late_message_db(path: Path) -> None:
    """A database whose only message is stored a day late (cut in Paris)."""
    from datetime import UTC, datetime

    from summarizer.common.models import Conversation, Message, SpaceType, User

    store = ActivityStore(db_path=path)
    bob = User(id="bob", display_name="Bob")
    late = Message(
        id="late",
        space_id="s1",
        space_type=SpaceType.GROUP,
        space_name="s1",
        sender=bob,
        recipients=[],
        timestamp=datetime(2026, 9, 9, 1, 30, tzinfo=UTC),
        content="hi",
    )
    convo = Conversation(
        id="c1",
        space_id="s1",
        space_type=SpaceType.GROUP,
        participants=[bob],
        messages=[late],
        start_time=late.timestamp,
        end_time=late.timestamp,
        duration_seconds=0,
    )
    store.store_webex_conversations("2026-09-09", [convo])
    store._conn.execute("UPDATE fetch_log SET fetched_at = '2026-09-12T12:00:00+00:00'")
    store._conn.commit()
    store.close()


def _group(messages: list) -> list:
    """Group messages into one conversation, like the real grouper would."""
    from summarizer.common.models import Conversation, SpaceType, User

    if not messages:
        return []
    return [
        Conversation(
            id=f"c-{messages[0].id}",
            space_id=messages[0].space_id,
            space_type=SpaceType.GROUP,
            participants=[User(id="bob", display_name="Bob")],
            messages=messages,
            start_time=messages[0].timestamp,
            end_time=messages[-1].timestamp,
            duration_seconds=0,
        )
    ]


def _fake_runner(failed: dict[str, str] | None = None) -> MagicMock:
    """A runner whose client returns no messages and, optionally, failed rooms."""
    from summarizer.webex.client import SweepResult

    runner = MagicMock()
    runner.config.context_window_minutes = 15
    runner.get_user_id.return_value = "me"
    runner._group_conversations.side_effect = lambda msgs, window, uid: _group(msgs)
    runner.client.rooms_active_since.return_value = [object()]
    runner.client.sweep_messages.return_value = SweepResult([], failed or {}, 1)
    runner.client.get_meetings_with_details.return_value = []
    return runner


UPDATE_ARGS = ["--day-timezone", "America/New_York", "--until", "2026-09-09"]


def test_real_run_regroups_then_sweeps_and_marks_the_touched_dates(
    tmp_path: Path,
) -> None:
    """Re-dating is consistent at once and the sweep then covers both days."""
    db = tmp_path / "r.db"
    _late_message_db(db)
    runner = _fake_runner()

    with patch("summarizer.cli.WebexRunner", return_value=runner):
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), *UPDATE_ARGS]
        )

    assert result.exit_code == 0, result.output
    store = ActivityStore(db_path=db)
    assert store._conn.execute("SELECT date FROM messages").fetchone()["date"] == (
        "2026-09-08"
    )
    assert store.dates_with_unlinked_messages() == []
    rows = store._conn.execute(
        "SELECT date, needs_refetch FROM fetch_log ORDER BY date"
    ).fetchall()
    assert [(r["date"], r["needs_refetch"]) for r in rows] == [
        ("2026-09-08", 0),
        ("2026-09-09", 0),
    ]
    runner.client.sweep_messages.assert_called_once()


def test_dry_run_and_real_run_plan_the_same_windows(tmp_path: Path) -> None:
    """The dry run lists exactly the window the real run sweeps."""
    db = tmp_path / "p.db"
    _late_message_db(db)
    args = ["webex", "update", "--db-path", str(db), *UPDATE_ARGS]
    dry = CliRunner().invoke(app, [*args, "--dry-run"])
    runner = _fake_runner()

    with patch("summarizer.cli.WebexRunner", return_value=runner):
        CliRunner().invoke(app, args)

    assert "window 2026-09-08 .. 2026-09-09: 2 dates" in dry.output
    start, end = runner.client.sweep_messages.call_args.args[1:3]
    assert (start.date().isoformat(), end.date().isoformat()) == (
        "2026-09-08",
        "2026-09-10",
    )


def test_unlinked_messages_are_regrouped_even_with_nothing_to_fetch(
    tmp_path: Path,
) -> None:
    """A re-dating that was interrupted earlier is repaired by the next update."""
    db = tmp_path / "u.db"
    _late_message_db(db)
    store = ActivityStore(db_path=db)
    store.set_meta("day_timezone", "America/New_York")
    # The old, interrupted behaviour: moved, but never regrouped.
    store.rebucket_messages(ZoneInfo("America/New_York"))
    store._conn.execute("UPDATE fetch_log SET needs_refetch = 0")
    store._conn.execute(
        "INSERT INTO fetch_log (date, platform, fetched_at) "
        "VALUES ('2026-09-08', 'webex', '2026-09-20T12:00:00+00:00')"
    )
    store._conn.commit()
    assert store.dates_with_unlinked_messages() == ["2026-09-08"]
    store.close()
    runner = _fake_runner()

    with patch("summarizer.cli.WebexRunner", return_value=runner):
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), "--until", "2026-09-09"]
        )

    assert result.exit_code == 0, result.output
    assert "Regrouped 1 dates" in result.output
    assert ActivityStore(db_path=db).dates_with_unlinked_messages() == []


def test_a_failed_room_exits_1_and_leaves_the_dates_unfinished(
    tmp_path: Path,
) -> None:
    """Dates are only marked fetched when every room was read."""
    db = tmp_path / "f.db"
    _late_message_db(db)
    runner = _fake_runner(failed={"room9": "502 Bad Gateway"})

    with patch("summarizer.cli.WebexRunner", return_value=runner):
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), *UPDATE_ARGS]
        )

    assert result.exit_code == 1
    assert "room9" in result.output
    store = ActivityStore(db_path=db)
    flagged = store._conn.execute(
        "SELECT needs_refetch FROM fetch_log WHERE date = '2026-09-09'"
    ).fetchone()
    assert flagged["needs_refetch"] == 1


def test_a_failed_room_listing_exits_1_and_leaves_the_dates_unfinished(
    tmp_path: Path,
) -> None:
    """A listing that keeps failing is a failed window, not a crash."""
    db = tmp_path / "l.db"
    _late_message_db(db)
    runner = _fake_runner()
    runner.client.rooms_active_since.side_effect = RuntimeError("502 listing")

    with patch("summarizer.cli.WebexRunner", return_value=runner):
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), *UPDATE_ARGS]
        )

    assert result.exit_code == 1
    assert "502 listing" in result.output
    assert "Traceback" not in result.output
    flagged = (
        ActivityStore(db_path=db)
        ._conn.execute("SELECT needs_refetch FROM fetch_log WHERE date = '2026-09-09'")
        .fetchone()
    )
    assert flagged["needs_refetch"] == 1


def test_failed_meetings_make_the_update_exit_1(tmp_path: Path) -> None:
    """Chats are saved, but a day whose meetings failed must not look clean."""
    db = tmp_path / "m.db"
    _late_message_db(db)
    runner = _fake_runner()
    runner.client.get_meetings_with_details.side_effect = RuntimeError("meetings down")

    with (
        patch("summarizer.cli.WebexRunner", return_value=runner),
        patch("summarizer.webex.retry.time.sleep", lambda _s: None),
    ):
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), *UPDATE_ARGS]
        )

    assert result.exit_code == 1
    assert "Meetings could not be fetched" in result.output


def test_nothing_to_do_never_connects(tmp_path: Path) -> None:
    """A database that is already complete is not even connected to Webex."""
    db = tmp_path / "n.db"
    store = ActivityStore(db_path=db)
    store.set_meta("day_timezone", "America/New_York")
    store._conn.execute(
        "INSERT INTO fetch_log (date, platform, fetched_at) "
        "VALUES ('2026-09-01', 'webex', '2026-09-03T12:00:00+00:00')"
    )
    store._conn.commit()
    store.close()

    with patch("summarizer.cli.WebexRunner") as runner:
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), "--until", "2026-09-01"]
        )

    assert result.exit_code == 0, result.output
    assert "Nothing to do" in result.output
    runner.assert_not_called()


def test_first_redating_needs_an_explicit_zone(tmp_path: Path) -> None:
    """With no pinned zone, update will not move messages on a guessed zone."""
    db = tmp_path / "g.db"
    _late_message_db(db)

    with patch("summarizer.cli.WebexRunner") as runner:
        result = CliRunner().invoke(
            app, ["webex", "update", "--db-path", str(db), "--until", "2026-09-09"]
        )

    assert result.exit_code == 2
    assert "--day-timezone" in result.output
    runner.assert_not_called()
    store = ActivityStore(db_path=db)
    row = store._conn.execute("SELECT date FROM messages").fetchone()
    assert row["date"] == "2026-09-09"
    assert store.get_meta("day_timezone") is None


def test_dry_run_and_verify_do_not_pin_a_detected_zone(tmp_path: Path) -> None:
    """Commands that write nothing must not remember a guessed zone."""
    db = tmp_path / "n.db"
    ActivityStore(db_path=db).close()

    CliRunner().invoke(app, ["webex", "update", "--dry-run", "--db-path", str(db)])
    with patch("summarizer.cli.WebexRunner"):
        CliRunner().invoke(
            app,
            ["webex", "verify", "--db-path", str(db), "--since", "2026-09-01",
             "--until", "2026-09-01"],
        )  # fmt: skip

    assert ActivityStore(db_path=db).get_meta("day_timezone") is None
