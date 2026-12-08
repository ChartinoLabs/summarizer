"""Tests for the pinned day zone and the final-fetch rule."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from summarizer.common import dayzone
from summarizer.common.dayzone import (
    day_bounds,
    fetch_is_final,
    read_pinned_zone,
    resolve_day_zone,
    zone_date,
)
from summarizer.common.persistence import ActivityStore

NY = ZoneInfo("America/New_York")


@pytest.fixture()
def store(tmp_path: Path) -> ActivityStore:
    """Create an ActivityStore backed by a temp database."""
    return ActivityStore(db_path=tmp_path / "test.db")


class TestFinalRule:
    """A fetch is final only after the day ended plus the settle window."""

    def test_fetch_at_2359_is_not_final(self) -> None:
        """23:59 local on the day itself is too early."""
        assert not fetch_is_final("2026-12-07", "2026-12-08T04:59:00+00:00", NY)

    def test_fetch_next_day_0600_is_final(self) -> None:
        """Exactly day end plus 6 hours counts as final."""
        assert fetch_is_final("2026-12-07", "2026-12-08T11:00:00+00:00", NY)

    def test_fetch_just_before_settle_is_not_final(self) -> None:
        """One minute before the settle window ends is still stale."""
        assert not fetch_is_final("2026-12-07", "2026-12-08T10:59:00+00:00", NY)

    def test_naive_fetched_at_is_read_as_utc(self) -> None:
        """A timestamp without an offset is treated as UTC."""
        assert fetch_is_final("2026-12-07", "2026-12-08T11:00:00", NY)


class TestDayBounds:
    """Days run from local midnight to local midnight."""

    def test_dst_spring_forward_day_is_23_hours(self) -> None:
        """2026-03-08 loses an hour in New York."""
        start, end = day_bounds("2026-03-08", NY)
        assert (
            end.astimezone(UTC) - start.astimezone(UTC)
        ).total_seconds() == 23 * 3600

    def test_dst_fall_back_day_is_25_hours(self) -> None:
        """2026-11-01 gains an hour in New York."""
        start, end = day_bounds("2026-11-01", NY)
        assert (
            end.astimezone(UTC) - start.astimezone(UTC)
        ).total_seconds() == 25 * 3600

    def test_bounds_are_local_midnight_summer_and_winter(self) -> None:
        """Summer midnight is 04:00 UTC and winter midnight is 05:00 UTC."""
        assert day_bounds("2026-07-01", NY)[0].astimezone(ZoneInfo("UTC")).hour == 4
        assert day_bounds("2026-12-01", NY)[0].astimezone(ZoneInfo("UTC")).hour == 5


class TestZoneDate:
    """The date of an instant depends on the zone, not on the string's offset."""

    def test_zone_date_uses_zone_not_offset_in_string(self) -> None:
        """00:30 CEST on the 8th is still the 7th in New York."""
        assert zone_date("2026-09-08T00:30:00+02:00", NY) == "2026-09-07"

    def test_evening_edt_message_stays_on_its_day(self) -> None:
        """21:30 EDT on the 7th is the 7th in New York."""
        assert zone_date("2026-09-07T21:30:00-04:00", NY) == "2026-09-07"


class TestResolve:
    """Precedence: override, pinned, detected (then pinned), else UTC."""

    def test_env_override_wins_and_is_not_pinned(
        self, store: ActivityStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The environment variable beats everything and leaves the pin alone."""
        monkeypatch.setenv(dayzone.DAY_ZONE_ENV, "Europe/Berlin")
        assert resolve_day_zone(store).key == "Europe/Berlin"
        assert store.get_meta(dayzone.DAY_ZONE_META_KEY) is None

    def test_explicit_override_can_pin(
        self, store: ActivityStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A CLI override with pin_override=True is stored."""
        monkeypatch.delenv(dayzone.DAY_ZONE_ENV, raising=False)
        resolve_day_zone(store, override="Asia/Tokyo", pin_override=True)
        assert store.get_meta(dayzone.DAY_ZONE_META_KEY) == "Asia/Tokyo"

    def test_pinned_zone_wins_over_detected(
        self, store: ActivityStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pinned zone is used even when the laptop is somewhere else."""
        monkeypatch.delenv(dayzone.DAY_ZONE_ENV, raising=False)
        store.set_meta(dayzone.DAY_ZONE_META_KEY, "America/New_York")
        monkeypatch.setattr(
            dayzone, "detect_system_zone", lambda: ZoneInfo("Europe/Paris")
        )
        assert resolve_day_zone(store).key == "America/New_York"

    def test_first_use_pins_detected_zone(
        self, store: ActivityStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With nothing pinned, the detected zone is used and then pinned."""
        monkeypatch.delenv(dayzone.DAY_ZONE_ENV, raising=False)
        monkeypatch.setattr(
            dayzone, "detect_system_zone", lambda: ZoneInfo("Europe/Paris")
        )
        assert resolve_day_zone(store).key == "Europe/Paris"
        assert store.get_meta(dayzone.DAY_ZONE_META_KEY) == "Europe/Paris"

    def test_nothing_detectable_uses_utc_unpinned(
        self, store: ActivityStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If no zone can be found, UTC is used for this run only."""
        monkeypatch.delenv(dayzone.DAY_ZONE_ENV, raising=False)
        monkeypatch.setattr(dayzone, "detect_system_zone", lambda: None)
        assert resolve_day_zone(store).key == "UTC"
        assert store.get_meta(dayzone.DAY_ZONE_META_KEY) is None

    def test_invalid_zone_name_raises_value_error(
        self, store: ActivityStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bad zone name is a clear error, not a silent fallback."""
        monkeypatch.setenv(dayzone.DAY_ZONE_ENV, "Mars/Olympus")
        with pytest.raises(ValueError, match="Mars/Olympus"):
            resolve_day_zone(store)


class TestReadPinned:
    """read_pinned_zone never writes and tolerates old databases."""

    def test_none_when_database_missing(self, tmp_path: Path) -> None:
        """No file means no pin, and no file is created."""
        missing = tmp_path / "nope.db"
        assert read_pinned_zone(missing) is None
        assert not missing.exists()

    def test_none_when_meta_table_missing(self, tmp_path: Path) -> None:
        """A database from before the meta table has no pin."""
        old = tmp_path / "old.db"
        sqlite3.connect(old).execute(
            "CREATE TABLE fetch_log (date TEXT)"
        ).connection.commit()
        assert read_pinned_zone(old) is None

    def test_reads_pinned_value(self, store: ActivityStore) -> None:
        """A pinned zone is returned as a ZoneInfo."""
        store.set_meta(dayzone.DAY_ZONE_META_KEY, "America/New_York")
        assert read_pinned_zone(store.db_path).key == "America/New_York"


def test_day_bounds_returns_aware_datetimes() -> None:
    """Both bounds carry the zone."""
    start, end = day_bounds("2026-12-07", NY)
    assert (
        isinstance(start, datetime)
        and start.tzinfo is not None
        and end.tzinfo is not None
    )
