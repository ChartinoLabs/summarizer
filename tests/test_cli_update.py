"""The update command plans from the database and writes nothing on a dry run."""

from pathlib import Path
from unittest.mock import patch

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
