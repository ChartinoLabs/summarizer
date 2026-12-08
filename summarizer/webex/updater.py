"""Plan and run a Webex update, and compare the API with the database.

An update covers every date from the first synced one up to today that has no
fetch yet or whose fetch happened before the day was over, so after it finishes
the database holds every message the API returns for those days.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date as date_cls, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from summarizer.common.models import Message
    from summarizer.common.persistence import ActivityStore

_CHUNK = 500


@contextmanager
def quiet_console() -> Iterator[None]:
    """Silence the per-message tables the runner prints, for batch runs.

    Modules hold their own reference to the shared console, so every copy is
    swapped for a quiet one and put back afterwards.
    """
    from rich.console import Console

    import summarizer.common.console_ui as console_ui

    original = console_ui.console
    quiet = Console(quiet=True)
    patched = [
        m for m in list(sys.modules.values()) if getattr(m, "console", None) is original
    ]
    for module in patched:
        module.console = quiet
    try:
        yield
    finally:
        for module in patched:
            module.console = original


@dataclass
class UpdateReport:
    """What an update did: dates fetched, dates that failed, and the plan."""

    planned: list[str] = field(default_factory=list)
    done: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


@dataclass
class DayDiff:
    """Difference between what the API returned for a day and what is stored."""

    date: str
    api_count: int
    db_count: int
    missing_ids: list[str] = field(default_factory=list)
    misdated_ids: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """True when every API message is stored under this date."""
        return not self.missing_ids and not self.misdated_ids


def dates_to_update(
    store: ActivityStore,
    zone: ZoneInfo,
    since: str | None,
    until: str | None,
    today: str,
    refetch: Collection[str] = (),
) -> list[str]:
    """Return the dates an update must fetch, oldest first.

    The range runs from ``since`` (default: the earliest date with a Webex fetch,
    or today when there is none) to ``until`` (default: ``today``). A date is kept
    unless its fetch is final under the settle rule. Dates in ``refetch`` are kept
    even when final (a re-dating is about to clear their fetch record).
    """
    first = since or _earliest_fetch(store) or today
    last = until or today
    start, end = date_cls.fromisoformat(first), date_cls.fromisoformat(last)
    dates: list[str] = []
    day = start
    while day <= end:
        iso = day.isoformat()
        if iso in refetch or not store.webex_fetch_is_final(iso, zone):
            dates.append(iso)
        day += timedelta(days=1)
    return dates


def _earliest_fetch(store: ActivityStore) -> str | None:
    row = store._conn.execute(
        "SELECT MIN(date) AS first FROM fetch_log WHERE platform = 'webex'"
    ).fetchone()
    return row["first"] if row else None


def run_update(
    dates: list[str],
    fetch_day: Callable[[str], None],
    *,
    stop_on_error: bool = False,
    dry_run: bool = False,
) -> UpdateReport:
    """Fetch each date with ``fetch_day``; a failed date is reported, not fatal.

    With ``dry_run`` nothing is fetched and the report only lists the plan.
    """
    report = UpdateReport(planned=list(dates))
    if dry_run:
        return report
    for date in dates:
        try:
            fetch_day(date)
        except Exception as exc:
            report.failed[date] = str(exc)
            if stop_on_error:
                break
        else:
            report.done.append(date)
    return report


def verify_day(
    store: ActivityStore, zone: ZoneInfo, date: str, api_messages: list[Message]
) -> DayDiff:
    """Compare the messages the API returned for ``date`` with the database.

    A message is *missing* when its id is not stored at all and *misdated* when
    it is stored under another date. ``zone`` is the day zone the API list was
    cut in; it is kept in the signature so callers state which zone they used.
    """
    api_ids = [m.id for m in api_messages]
    stored: dict[str, str] = {}
    for start in range(0, len(api_ids), _CHUNK):
        chunk = api_ids[start : start + _CHUNK]
        marks = ",".join("?" * len(chunk))
        rows = store._conn.execute(
            f"SELECT id, date FROM messages WHERE id IN ({marks})",  # noqa: S608
            chunk,
        ).fetchall()
        stored.update({r["id"]: r["date"] for r in rows})
    db_count = store._conn.execute(
        "SELECT COUNT(*) FROM messages WHERE date = ?", (date,)
    ).fetchone()[0]
    return DayDiff(
        date=date,
        api_count=len(api_ids),
        db_count=db_count,
        missing_ids=[i for i in api_ids if i not in stored],
        misdated_ids=[i for i in api_ids if i in stored and stored[i] != date],
    )
