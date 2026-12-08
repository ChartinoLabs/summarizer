"""The zone a day is cut in, and the rule for when a fetched day is final.

A "day" in ``activity.db`` is a local day. Cutting it with the laptop's current UTC
offset moves the boundary with daylight saving and with travel, so one named zone is
pinned in the database and used from then on.
"""

import logging
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from summarizer.common.persistence import ActivityStore

logger = logging.getLogger(__name__)

DAY_ZONE_ENV = "SUMMARIZER_DAY_TIMEZONE"
DAY_ZONE_META_KEY = "day_timezone"
SETTLE_HOURS = 6
_LOCALTIME_LINK = "/etc/localtime"
_ZONEINFO_MARKER = "zoneinfo/"


def _zone(name: str) -> ZoneInfo:
    """Return the named zone or raise a ValueError that names it."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"Unknown time zone '{name}'") from exc


def detect_system_zone() -> ZoneInfo | None:
    """Return the system's named zone from /etc/localtime, then TZ, else None."""
    candidates: list[str] = []
    try:
        target = os.path.realpath(_LOCALTIME_LINK)
        if _ZONEINFO_MARKER in target:
            candidates.append(target.split(_ZONEINFO_MARKER, 1)[1])
    except OSError:
        pass
    if os.environ.get("TZ"):
        candidates.append(os.environ["TZ"].lstrip(":"))
    for name in candidates:
        try:
            return _zone(name)
        except ValueError:
            continue
    return None


def resolve_day_zone(
    store: "ActivityStore",
    override: str | None = None,
    pin_override: bool = False,
    pin_detected: bool = True,
) -> ZoneInfo:
    """Pick the zone days are cut in.

    Precedence: ``override``, the ``SUMMARIZER_DAY_TIMEZONE`` variable, the zone pinned
    in the database, the detected system zone (which is then pinned). When nothing can
    be found UTC is used for this run and nothing is pinned.

    Args:
        store: The store holding the pin.
        override: An explicit zone name, for example from a CLI option.
        pin_override: Store ``override`` as the pinned zone.
        pin_detected: Store the detected system zone as the pinned zone. Commands
            that write nothing pass False so a guess is never remembered.

    Returns:
        The zone to use.

    Raises:
        ValueError: If a zone name given or pinned is not a known zone.
    """
    if override:
        zone = _zone(override)
        if pin_override:
            store.set_meta(DAY_ZONE_META_KEY, zone.key)
        return zone
    env_name = os.environ.get(DAY_ZONE_ENV)
    if env_name:
        return _zone(env_name)
    pinned = store.get_meta(DAY_ZONE_META_KEY)
    if pinned:
        return _zone(pinned)
    detected = detect_system_zone()
    if detected is None:
        logger.warning("No system time zone found; using UTC for this run (not pinned)")
        return ZoneInfo("UTC")
    if pin_detected:
        store.set_meta(DAY_ZONE_META_KEY, detected.key)
        logger.info("Pinned day zone %s", detected.key)
    return detected


def read_pinned_zone(db_path: Path) -> ZoneInfo | None:
    """Read the pinned zone without writing, creating or migrating anything."""
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (DAY_ZONE_META_KEY,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    try:
        return _zone(row[0])
    except ValueError:
        return None


def day_bounds(date: str, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """Return local midnight to the next local midnight for ``YYYY-MM-DD``."""
    day = datetime.strptime(date, "%Y-%m-%d").date()
    start = datetime(day.year, day.month, day.day, tzinfo=zone)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=zone)
    return start, end


def fetch_is_final(
    date: str, fetched_at: str, zone: ZoneInfo, settle_hours: int = SETTLE_HOURS
) -> bool:
    """Return True if ``fetched_at`` is at or after day end plus the settle time."""
    fetched = datetime.fromisoformat(fetched_at)
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    _, end = day_bounds(date, zone)
    return fetched >= end + timedelta(hours=settle_hours)


def zone_date(timestamp_iso: str, zone: ZoneInfo) -> str:
    """Return the ``YYYY-MM-DD`` date of an instant in ``zone``."""
    moment = datetime.fromisoformat(timestamp_iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(zone).strftime("%Y-%m-%d")


def stale_fetch_dates(db_path: Path, dates: list[str], zone: ZoneInfo) -> list[str]:
    """Return the given dates whose webex fetch is missing, unfinished or flagged.

    Read only, so other tools can call it without migrating the database. A
    date with no fetch record is not returned (nothing was cached to be stale).
    A database that predates the ``needs_refetch`` flag is read as unflagged.
    """
    if not dates or not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    marks = ",".join("?" * len(dates))
    try:
        try:
            rows = conn.execute(
                f"SELECT date, fetched_at, needs_refetch FROM fetch_log "  # noqa: S608
                f"WHERE platform = 'webex' AND date IN ({marks})",
                dates,
            ).fetchall()
        except sqlite3.OperationalError:
            rows = [
                (d, f, 0)
                for d, f in conn.execute(
                    f"SELECT date, fetched_at FROM fetch_log "  # noqa: S608
                    f"WHERE platform = 'webex' AND date IN ({marks})",
                    dates,
                ).fetchall()
            ]
    finally:
        conn.close()
    return sorted(
        date
        for date, fetched_at, flagged in rows
        if flagged or not fetch_is_final(date, fetched_at, zone)
    )
