"""WebexRunner must cut days in the pinned zone, not the laptop's current offset."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from summarizer.common import dayzone
from summarizer.common.persistence import ActivityStore
from summarizer.webex.config import WebexConfig
from summarizer.webex.runner import WebexRunner


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "t.db")


def _run_and_capture_zone(store: ActivityStore) -> object:
    """Run a cache-miss date and return the tzinfo handed to get_activity."""
    config = WebexConfig(
        user_email="me@example.com",
        target_date=datetime(2026, 7, 1),
        webex_token="x",
    )
    runner = WebexRunner(config)
    captured: dict[str, object] = {}

    def fake_get_activity(
        date: datetime, tz: object, all_messages: bool = False
    ) -> list:
        captured["tz"] = tz
        return []

    with (
        patch("summarizer.webex.runner.ActivityStore", return_value=store),
        patch.object(WebexRunner, "connect"),
        patch.object(WebexRunner, "get_activity", side_effect=fake_get_activity),
        patch.object(WebexRunner, "get_user_id", return_value="me"),
        patch.object(WebexRunner, "_group_conversations", return_value=[]),
        patch.object(WebexRunner, "_fetch_meetings", return_value=[]),
        patch("summarizer.webex.runner.display_conversations"),
        patch("summarizer.webex.runner.display_conversations_summary"),
        patch("summarizer.webex.runner.display_meetings"),
        patch("summarizer.webex.runner.display_meetings_summary"),
        patch.object(ActivityStore, "export_json"),
    ):
        runner.client = MagicMock()
        runner.run(include_meetings=True)
    return captured["tz"]


def test_runner_uses_pinned_zone_not_system_offset(
    store: ActivityStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A laptop on UTC+2 must still cut the day in the pinned New York zone."""
    monkeypatch.delenv(dayzone.DAY_ZONE_ENV, raising=False)
    store.set_meta(dayzone.DAY_ZONE_META_KEY, "America/New_York")
    fixed_cest = timezone(timedelta(hours=2))
    with patch("summarizer.webex.runner.datetime") as fake_dt:
        fake_dt.now.return_value.astimezone.return_value.tzinfo = fixed_cest
        fake_dt.side_effect = datetime
        tz = _run_and_capture_zone(store)
    assert isinstance(tz, ZoneInfo)
    assert tz.key == "America/New_York"


def test_zone_is_a_named_zone_so_summer_and_winter_differ(
    store: ActivityStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The zone handed on gives -04:00 in July and -05:00 in December."""
    monkeypatch.delenv(dayzone.DAY_ZONE_ENV, raising=False)
    store.set_meta(dayzone.DAY_ZONE_META_KEY, "America/New_York")
    tz = _run_and_capture_zone(store)
    assert datetime(2026, 7, 1, 12, tzinfo=UTC).astimezone(tz).utcoffset() == timedelta(
        hours=-4
    )
    assert datetime(2026, 12, 1, 12, tzinfo=UTC).astimezone(
        tz
    ).utcoffset() == timedelta(hours=-5)
