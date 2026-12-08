"""Plan and run a Webex update, and compare the API with the database.

An update covers every date from the first synced one up to today that has no
fetch yet or whose fetch happened before the day was over, so after it finishes
the database holds every message the API returns for those days.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date as date_cls, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import requests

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


_TRANSIENT_STATUS = {500, 502, 503, 504}
ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5.0


def is_transient(exc: Exception) -> bool:
    """True for a Webex server error (5xx) or a dropped connection."""
    if isinstance(
        exc,
        ConnectionError
        | TimeoutError
        | requests.exceptions.ConnectionError
        | requests.exceptions.Timeout
        | requests.exceptions.ChunkedEncodingError,
    ):
        return True
    status = getattr(exc, "status_code", None)
    if status is not None:
        return status in _TRANSIENT_STATUS
    # Some callers wrap the API error (for example in a ValueError).
    cause = exc.__cause__
    return isinstance(cause, Exception) and is_transient(cause)


def with_retries[T](
    action: Callable[[], T], retry_delay: float = RETRY_DELAY_SECONDS
) -> T:
    """Run ``action``, trying again after a transient error (up to 3 attempts)."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except Exception as exc:
            if attempt == ATTEMPTS or not is_transient(exc):
                raise
            time.sleep(retry_delay * attempt)
    raise AssertionError("unreachable")  # pragma: no cover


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
    unlinked_ids: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """True when every API message is stored, dated right and in a conversation."""
        return not (self.missing_ids or self.misdated_ids or self.unlinked_ids)


def dates_to_update(
    store: ActivityStore,
    zone: ZoneInfo,
    since: str | None,
    until: str | None,
    today: str,
    refetch: Collection[str] = (),
    include_final: bool = False,
) -> list[str]:
    """Return the dates an update must fetch, oldest first.

    The range runs from ``since`` (default: the earliest date with a Webex fetch,
    or today when there is none) to ``until`` (default: ``today``). A date is kept
    unless its fetch is final under the settle rule. Dates in ``refetch`` are kept
    even when final (a re-dating is about to clear their fetch record), and with
    ``include_final`` every date in the range is kept.
    """
    first = since or _earliest_date(store, refetch) or today
    last = until or today
    start, end = date_cls.fromisoformat(first), date_cls.fromisoformat(last)
    dates: list[str] = []
    day = start
    while day <= end:
        iso = day.isoformat()
        if include_final or iso in refetch or not store.webex_fetch_is_final(iso, zone):
            dates.append(iso)
        day += timedelta(days=1)
    return dates


def _earliest_date(store: ActivityStore, extra: Collection[str]) -> str | None:
    """Earliest date with a webex fetch record or stored messages, or in ``extra``."""
    row = store._conn.execute(
        "SELECT MIN(first) AS first FROM ("
        "SELECT MIN(date) AS first FROM fetch_log WHERE platform = 'webex' "
        "UNION ALL SELECT MIN(date) FROM messages)"
    ).fetchone()
    candidates = [d for d in (row["first"] if row else None, *extra) if d]
    return min(candidates) if candidates else None


def run_update(
    dates: list[str],
    fetch_day: Callable[[str], None],
    *,
    stop_on_error: bool = False,
    dry_run: bool = False,
    retry_delay: float = RETRY_DELAY_SECONDS,
) -> UpdateReport:
    """Fetch each date with ``fetch_day``; a failed date is reported, not fatal.

    A transient Webex error (5xx, dropped connection) is retried up to 3 times.

    With ``dry_run`` nothing is fetched and the report only lists the plan.
    """
    report = UpdateReport(planned=list(dates))
    if dry_run:
        return report
    for date in dates:
        try:
            with_retries(lambda d=date: fetch_day(d), retry_delay)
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
    unlinked = store.unlinked_message_ids(date)
    db_count = store._conn.execute(
        "SELECT COUNT(*) FROM messages WHERE date = ?", (date,)
    ).fetchone()[0]
    return DayDiff(
        date=date,
        api_count=len(api_ids),
        db_count=db_count,
        missing_ids=[i for i in api_ids if i not in stored],
        misdated_ids=[i for i in api_ids if i in stored and stored[i] != date],
        unlinked_ids=sorted(unlinked & set(api_ids)),
    )
