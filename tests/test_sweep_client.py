"""Reading rooms once per run, and a room once for a whole window of days."""

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
import requests
from webexpythonsdk import WebexAPI

from summarizer.webex.client import WebexClient
from summarizer.webex.config import WebexConfig

NY = ZoneInfo("America/New_York")
START = datetime(2026, 9, 7, tzinfo=NY)  # Mon 00:00 New York
END = datetime(2026, 9, 10, tzinfo=NY)  # exclusive


def _sdk(msg_id: str, created: str, person: str = "p1") -> SimpleNamespace:
    return SimpleNamespace(
        id=msg_id,
        personId=person,
        personEmail="p1@x.com",
        roomId="r1",
        created=created,
        text=msg_id,
        markdown=None,
        html=None,
        files=None,
        attachments=None,
        parentId=None,
    )


def _room(room_id: str, last: datetime | None) -> SimpleNamespace:
    return SimpleNamespace(id=room_id, title=room_id, type="group", lastActivity=last)


def _client(rooms: list, by_room: dict) -> tuple[WebexClient, MagicMock]:
    api = MagicMock(spec=WebexAPI)
    api.rooms = MagicMock()
    api.rooms.list.side_effect = lambda **kw: iter(rooms)
    api.people = MagicMock()
    api.people.get.side_effect = lambda pid: SimpleNamespace(
        id=pid, displayName=f"Name {pid}"
    )
    api.messages = MagicMock()
    api.messages.list.side_effect = lambda **kw: iter(by_room[kw["roomId"]])
    config = WebexConfig(
        webex_token="t", user_email="p1@x.com", target_date=datetime(2026, 9, 8)
    )
    return WebexClient(config, api), api


def test_room_list_is_read_once_for_repeated_calls() -> None:
    """A long update lists the rooms once, not once per date."""
    rooms = [_room("a", datetime(2026, 9, 8, tzinfo=UTC))]
    client, api = _client(rooms, {})

    client.rooms_active_since(START)
    client.rooms_active_since(START)
    client.get_rooms_active_since_date(datetime(2026, 9, 8), START)

    assert api.rooms.list.call_count == 1


def test_rooms_active_since_filters_by_instant() -> None:
    """Rooms older than the start, or with no activity, are left out."""
    rooms = [
        _room("new", datetime(2026, 9, 8, tzinfo=UTC)),
        _room("old", datetime(2026, 9, 1, tzinfo=UTC)),
        _room("none", None),
    ]
    client, _ = _client(rooms, {})

    assert [r.id for r in client.rooms_active_since(START)] == ["new"]


def test_range_read_keeps_only_messages_inside_the_window() -> None:
    """Newer messages are skipped and reading stops at the first older one."""
    pulled: list[str] = []

    def messages() -> object:
        for msg_id, created in [
            ("after", "2026-09-10T05:00:00.000Z"),  # 01:00 Sep 10 NY: after END
            ("in2", "2026-09-09T20:00:00.000Z"),
            ("in1", "2026-09-07T05:00:00.000Z"),  # 01:00 Sep 7 NY: inside
            ("before", "2026-09-07T03:59:00.000Z"),  # 23:59 Sep 6 NY: before START
            ("never", "2026-09-01T00:00:00.000Z"),
        ]:
            pulled.append(msg_id)
            yield _sdk(msg_id, created)

    client, _ = _client([], {"r1": messages()})

    found = client.get_room_messages_between(_room("r1", None), START, END, NY)

    assert [m.id for m in found] == ["in2", "in1"]
    assert "never" not in pulled


def test_sweep_merges_rooms_and_drops_duplicate_ids() -> None:
    """The same message seen in two rooms is returned once."""
    rooms = [_room("r1", None), _room("r2", None)]
    shared = _sdk("dup", "2026-09-08T16:00:00.000Z")
    by_room = {
        "r1": [shared, _sdk("a", "2026-09-08T15:00:00.000Z")],
        "r2": [shared, _sdk("b", "2026-09-08T14:00:00.000Z")],
    }
    client, _ = _client(rooms, by_room)

    result = client.sweep_messages(rooms, START, END, NY, retry_delay=0)

    assert sorted(m.id for m in result.messages) == ["a", "b", "dup"]
    assert result.failed_rooms == {}


def test_sweep_reports_a_failing_room_and_keeps_the_others() -> None:
    """One room that keeps failing does not lose the other rooms' messages."""
    rooms = [_room("good", None), _room("bad", None)]
    client, api = _client(rooms, {"good": [_sdk("a", "2026-09-08T15:00:00.000Z")]})

    def lister(roomId: str, **kw: object) -> object:  # noqa: N803
        if roomId == "bad":
            raise ValueError("permanent")
        return iter([_sdk("a", "2026-09-08T15:00:00.000Z")])

    api.messages.list.side_effect = lister

    result = client.sweep_messages(rooms, START, END, NY, retry_delay=0)

    assert [m.id for m in result.messages] == ["a"]
    assert list(result.failed_rooms) == ["bad"]
    assert "permanent" in result.failed_rooms["bad"]


def test_sweep_retries_a_transient_error_on_a_room() -> None:
    """A dropped connection on a room is tried again, not reported."""
    rooms = [_room("r1", None)]
    client, api = _client(rooms, {})
    calls = {"n": 0}

    def lister(roomId: str, **kw: object) -> object:  # noqa: N803
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.exceptions.ConnectionError("reset")
        return iter([_sdk("a", "2026-09-08T15:00:00.000Z")])

    api.messages.list.side_effect = lister

    result = client.sweep_messages(rooms, START, END, NY, retry_delay=0)

    assert [m.id for m in result.messages] == ["a"]
    assert result.failed_rooms == {}
    assert calls["n"] == 2


def test_sweep_passes_the_window_end_as_the_before_bound() -> None:
    """Paging starts at the end of the window, not at the present."""
    rooms = [_room("r1", None)]
    client, api = _client(rooms, {"r1": []})

    client.sweep_messages(rooms, START, END, NY, retry_delay=0)

    assert api.messages.list.call_args.kwargs["before"] == "2026-09-10T04:00:00.000Z"


def test_room_listing_retries_a_server_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One 502 while paging the room list must not abort the whole update."""
    monkeypatch.setattr("summarizer.webex.retry.time.sleep", lambda _s: None)
    rooms = [_room("a", datetime(2026, 9, 8, tzinfo=UTC))]
    client, api = _client(rooms, {})
    error = RuntimeError("[502] Bad Gateway")
    error.status_code = 502  # type: ignore[attr-defined]
    attempts = iter([error, None])

    def listing(**_kw: object) -> Iterator:
        failure = next(attempts)
        if failure is not None:

            def broken() -> Iterator:
                raise failure
                yield  # pragma: no cover

            return broken()
        return iter(rooms)

    api.rooms.list.side_effect = listing

    assert [r.id for r in client.rooms_active_since(START)] == ["a"]
