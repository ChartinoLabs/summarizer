"""Sweep a window of days room by room and merge it into the database.

Fetching one date costs a request per active space; fetching a window of days
with one pass over the spaces costs about the same, so ``update`` plans
windows (newest first) instead of single dates.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date as date_cls, datetime, timedelta
from typing import TYPE_CHECKING, Protocol
from zoneinfo import ZoneInfo

from summarizer.common.dayzone import zone_date
from summarizer.common.persistence import merge_messages
from summarizer.webex.retry import RETRY_DELAY_SECONDS

if TYPE_CHECKING:
    from summarizer.common.models import Conversation, Message
    from summarizer.common.persistence import ActivityStore
    from summarizer.webex.client import SweepResult

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 60


@dataclass
class Window:
    """A span of days swept together, and the dates in it that must be fetched."""

    start: str
    end: str
    planned: list[str] = field(default_factory=list)


@dataclass
class WindowReport:
    """What sweeping one window did."""

    start: str
    end: str
    messages: int = 0
    rooms_read: int = 0
    dates_merged: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)
    failed_rooms: dict[str, str] = field(default_factory=dict)


class SweepClient(Protocol):
    """The two client calls a sweep needs."""

    def rooms_active_since(self, day_start: datetime) -> list:
        """Return the rooms with activity at or after ``day_start``."""
        ...

    def sweep_messages(
        self,
        rooms: list,
        start: datetime,
        end: datetime,
        local_tz: ZoneInfo,
        retry_delay: float = ...,
    ) -> SweepResult:
        """Read every room over ``start`` to ``end``."""
        ...


def split_windows(
    dates: list[str], window_days: int = DEFAULT_WINDOW_DAYS
) -> list[Window]:
    """Group planned dates into windows of at most ``window_days`` days, newest first.

    The newest remaining date ends a window; the window reaches back
    ``window_days - 1`` days and takes every planned date inside it.
    """
    remaining = sorted(date_cls.fromisoformat(d) for d in dates)
    windows: list[Window] = []
    while remaining:
        end = remaining[-1]
        start_limit = end - timedelta(days=window_days - 1)
        inside = [d for d in remaining if d >= start_limit]
        remaining = [d for d in remaining if d < start_limit]
        windows.append(
            Window(
                start=inside[0].isoformat(),
                end=end.isoformat(),
                planned=[d.isoformat() for d in inside],
            )
        )
    return windows


def _local_midnight(day: str, zone: ZoneInfo) -> datetime:
    parsed = date_cls.fromisoformat(day)
    return datetime(parsed.year, parsed.month, parsed.day, tzinfo=zone)


def sweep_window(
    store: ActivityStore,
    client: SweepClient,
    zone: ZoneInfo,
    window: Window,
    group_fn: Callable[[list[Message]], list[Conversation]],
    retry_delay: float = RETRY_DELAY_SECONDS,
) -> WindowReport:
    """Read every active room once over the window and merge it into the store.

    Messages are merged into every day of the window (never shrinking a day) and
    each changed day is regrouped, which does not touch its fetch record. Only the
    planned dates are then marked fetched, and only if no room failed, so a day is
    never recorded as complete with a room missing.
    """
    start = _local_midnight(window.start, zone)
    # The next local midnight is built from the next calendar date, not by adding
    # 24 hours, so a 23 or 25 hour day still ends at 00:00 local.
    next_day = date_cls.fromisoformat(window.end) + timedelta(days=1)
    end = _local_midnight(next_day.isoformat(), zone)

    rooms = client.rooms_active_since(start)
    result = client.sweep_messages(rooms, start, end, zone, retry_delay=retry_delay)

    by_date: dict[str, list[Message]] = defaultdict(list)
    for message in result.messages:
        by_date[zone_date(message.timestamp.isoformat(), zone)].append(message)

    report = WindowReport(
        window.start,
        window.end,
        messages=len(result.messages),
        rooms_read=result.rooms_read,
        failed_rooms=dict(result.failed_rooms),
    )
    for day in sorted(by_date):
        merged = merge_messages(store.load_webex_messages(day), by_date[day])
        store.store_webex_conversations(day, group_fn(merged), mark_fetched=False)
        report.dates_merged.append(day)
    if not result.failed_rooms:
        store.mark_dates_fetched(window.planned)
        report.marked = list(window.planned)
    else:
        logger.warning(
            "%d rooms failed; %d dates left unfinished",
            len(result.failed_rooms),
            len(window.planned),
        )
    return report
