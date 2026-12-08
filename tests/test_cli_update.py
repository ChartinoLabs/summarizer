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
