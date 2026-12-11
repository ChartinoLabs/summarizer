"""Bring the activity database up to date, as a library call.

The ``summarizer webex update`` command and other programs (for example the
daily scrum tool) share this one code path: plan the dates whose fetch is
missing or premature, repair and re-date stored days offline, sweep each window
of days once per room, and add meetings not stored yet. Nothing here prints
unless the caller passes ``say``, and nothing here exits the process.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from summarizer.common.models import Message
from summarizer.common.persistence import ActivityStore
from summarizer.webex.retry import with_retries
from summarizer.webex.sweep import Window, split_windows, sweep_window
from summarizer.webex.updater import dates_to_update, quiet_console

if TYPE_CHECKING:
    from summarizer.webex.runner import WebexRunner

Say = Callable[..., None]
RunnerFactory = Callable[[str], "WebexRunner"]


def _silent(_text: str, **_kwargs: object) -> None:
    """Show nothing (the default for ``say``)."""


@dataclass
class CatchUpReport:
    """What a catch-up planned and did."""

    dates: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)
    failed_windows: int = 0
    failed_meetings: int = 0
    regrouped: list[str] = field(default_factory=list)
    moved: int = 0

    @property
    def ok(self) -> bool:
        """True when no window had a failed room and no meetings fetch failed."""
        return not (self.failed_windows or self.failed_meetings)


def catch_up(
    store: ActivityStore,
    zone: ZoneInfo,
    make_runner: RunnerFactory,
    *,
    since: str | None = None,
    until: str | None = None,
    today: str | None = None,
    meetings: bool = True,
    window_days: int = 60,
    include_final: bool = False,
    stop_on_error: bool = False,
    rebucket: bool = False,
    say: Say = _silent,
) -> CatchUpReport:
    """Plan and run a catch-up from ``since`` (default: first synced day) to ``until``.

    ``make_runner`` is called with the first date to fetch, and only when there
    is something to do, so a complete database never logs in to Webex.
    ``KeyboardInterrupt`` is not caught: windows already finished stay saved.
    """
    today = today or datetime.now(zone).date().isoformat()
    moves = store.plan_rebucket(zone, since, until) if rebucket else []
    touched = {d for _, old, new in moves for d in (old, new)}
    dates = dates_to_update(
        store,
        zone,
        since,
        until,
        today,
        refetch=touched,
        include_final=include_final,
    )
    if not (dates or moves or store.dates_with_unlinked_messages()):
        return CatchUpReport()
    report = execute_catch_up(
        store=store,
        zone=zone,
        windows=split_windows(dates, window_days),
        moves=bool(moves),
        since=since,
        until=until,
        meetings=meetings,
        stop_on_error=stop_on_error,
        runner=make_runner(dates[0] if dates else today),
        say=say,
    )
    report.dates = dates
    return report


def execute_catch_up(
    *,
    store: ActivityStore,
    zone: ZoneInfo,
    windows: list[Window],
    moves: bool,
    since: str | None,
    until: str | None,
    meetings: bool,
    stop_on_error: bool,
    runner: WebexRunner,
    say: Say = _silent,
) -> CatchUpReport:
    """Connect, repair and re-date offline, then sweep each window and add meetings."""
    runner.connect()
    user_id = runner.get_user_id()
    window = timedelta(minutes=runner.config.context_window_minutes)

    def group_fn(messages: list[Message]) -> list:
        return runner._group_conversations(messages, window, user_id)

    report = CatchUpReport()
    say("Checking stored days for unlinked messages (minutes on a big database)...")
    report.regrouped = store.regroup_unlinked(group_fn)
    if report.regrouped:
        say(f"Regrouped {len(report.regrouped)} dates that held unlinked messages")
    if moves:
        result = store.rebucket_messages(
            zone, since=since, until=until, group_fn=group_fn
        )
        report.moved = result["moved"]
        say(f"Moved {result['moved']} messages ({result['dates_touched']} dates)")

    with quiet_console():
        report.marked, report.failed_windows = _sweep_all(
            store, zone, windows, runner, group_fn, stop_on_error, say
        )
        if meetings and report.marked:
            report.failed_meetings = _add_meetings(
                store, runner, zone, report.marked, say
            )
    return report


def _sweep_all(
    store: ActivityStore,
    zone: ZoneInfo,
    windows: list[Window],
    runner: WebexRunner,
    group_fn: Callable[[list[Message]], list],
    stop_on_error: bool,
    say: Say,
) -> tuple[list[str], int]:
    """Sweep each window; return the dates marked fetched and the failed windows."""
    marked: list[str] = []
    failed_windows = 0
    for number, win in enumerate(windows, 1):
        say(
            f"[{number}/{len(windows)}] {win.start} .. {win.end} "
            f"({len(win.planned)} dates)...",
            nl=False,
        )
        try:
            report = sweep_window(store, runner.client, zone, win, group_fn)
        except Exception as exc:
            failed_windows += 1
            say(f" FAILED: {exc}; dates left unfinished", err=True)
            if stop_on_error:
                break
            continue
        marked.extend(report.marked)
        if not report.failed_rooms:
            say(f" {report.messages} messages in {report.rooms_read} rooms")
            continue
        failed_windows += 1
        say(
            f" {report.messages} messages, {len(report.failed_rooms)} rooms FAILED; "
            "dates left unfinished"
        )
        for room_id, error in list(report.failed_rooms.items())[:3]:
            say(f"    {room_id}: {error}", err=True)
        if stop_on_error:
            break
    return marked, failed_windows


def _add_meetings(
    store: ActivityStore,
    runner: WebexRunner,
    zone: ZoneInfo,
    dates: list[str],
    say: Say,
) -> int:
    """Add meetings not stored yet for each fetched date.

    A failure is reported and counted, and the chats already saved stay saved.
    """
    failed: list[str] = []
    for date in sorted(dates):
        try:
            found = with_retries(
                lambda d=date: runner.client.get_meetings_with_details(
                    datetime.strptime(d, "%Y-%m-%d"), zone
                )
            )
            store.add_missing_webex_meetings(date, found)
        except Exception as exc:
            failed.append(f"{date}: {exc}")
    if failed:
        say(f"Meetings could not be fetched for {len(failed)} dates", err=True)
        for line in failed[:3]:
            say(f"    {line}", err=True)
    return len(failed)
