"""A DM partner is looked up once per room, not once per conversation."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from summarizer.common import grouping
from summarizer.common.grouping import build_dm_conversation
from summarizer.common.models import Message, SpaceType, User

ME = User(id="me", display_name="Me")
PARTNER = User(id="pat", display_name="Pat Partner")


def _my_message(msg_id: str, space_id: str) -> Message:
    return Message(
        id=msg_id,
        space_id=space_id,
        space_type=SpaceType.DM,
        space_name="dm",
        sender=ME,
        recipients=[],
        timestamp=datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
        content="hi",
    )


def _client() -> MagicMock:
    client = MagicMock()
    client.memberships.list.return_value = [SimpleNamespace(personId="pat")]
    return client


def test_partner_is_looked_up_once_per_room() -> None:
    """Regrouping many days of one DM room asks Webex for its partner once."""
    grouping._dm_partner_cache.clear()
    client = _client()
    with patch("summarizer.webex.client.safe_get_person", return_value=PARTNER):
        first = build_dm_conversation([_my_message("a", "room-1")], "me", 1, client)
        second = build_dm_conversation([_my_message("b", "room-1")], "me", 2, client)

    assert client.memberships.list.call_count == 1
    assert first.id == "dm-pat-partner-1"
    assert second.id == "dm-pat-partner-2"


def test_failed_lookup_is_retried_next_time() -> None:
    """A transient failure is not remembered as 'no partner'."""
    grouping._dm_partner_cache.clear()
    client = MagicMock()
    client.memberships.list.side_effect = RuntimeError("502")
    build_dm_conversation([_my_message("a", "room-2")], "me", 1, client)
    client.memberships.list.side_effect = None
    client.memberships.list.return_value = [SimpleNamespace(personId="pat")]
    with patch("summarizer.webex.client.safe_get_person", return_value=PARTNER):
        convo = build_dm_conversation([_my_message("b", "room-2")], "me", 2, client)

    assert convo.id == "dm-pat-partner-2"
