"""Stored messages keep files, cards, markdown-only text and thread ids."""

from datetime import UTC
from types import SimpleNamespace
from unittest.mock import MagicMock

from summarizer.common.models import SpaceType
from summarizer.webex.client import create_message, message_content


def _sdk(**fields: object) -> SimpleNamespace:
    base = {
        "id": "m1",
        "personId": "p1",
        "roomId": "r1",
        "created": "2026-09-08T14:00:00.000Z",
        "text": None,
        "markdown": None,
        "html": None,
        "files": None,
        "attachments": None,
        "parentId": None,
    }
    base.update(fields)
    return SimpleNamespace(**base)


def _card(*texts: str) -> dict:
    return {
        "contentType": "application/vnd.microsoft.card.adaptive",
        "content": {"body": [{"type": "TextBlock", "text": t} for t in texts]},
    }


def test_text_message_unchanged() -> None:
    """Plain text is returned as written."""
    assert message_content(_sdk(text="hello", markdown="**hello**")) == "hello"


def test_markdown_only_message_keeps_text() -> None:
    """A message with markdown and no text keeps its markdown."""
    assert message_content(_sdk(markdown="**bold**")) == "**bold**"


def test_html_only_message_keeps_text_without_tags() -> None:
    """A message with only html keeps the text inside the tags."""
    assert message_content(_sdk(html="<p>hi <b>there</b></p>")) == "hi there"


def test_file_only_message_is_not_empty() -> None:
    """Each attached file leaves a marker, so the message is not blank."""
    sdk = _sdk(files=["https://x/1", "https://x/2"])
    assert message_content(sdk) == "[file attached]\n[file attached]"


def test_text_and_file_are_both_kept() -> None:
    """Text comes first, then one marker per file."""
    sdk = _sdk(text="see this", files=["https://x/1"])
    assert message_content(sdk) == "see this\n[file attached]"


def test_card_message_keeps_text_blocks() -> None:
    """The text blocks of an adaptive card are kept."""
    sdk = _sdk(attachments=[_card("Host: Alice", "Standup")])
    assert message_content(sdk) == "[card: Host: Alice | Standup]"


def test_malformed_attachments_never_raise() -> None:
    """Unexpected shapes yield an empty string rather than an error."""
    sdk = _sdk(attachments=["junk", {"content": "junk"}, None])
    assert message_content(sdk) == ""


def _room() -> SimpleNamespace:
    return SimpleNamespace(id="r1", title="Room", type="group")


def _client(parent_person: str | Exception = "boss") -> MagicMock:
    client = MagicMock()
    client.people.get.side_effect = lambda pid: SimpleNamespace(
        id=pid, displayName=f"Name {pid}", emails=[f"{pid}@x.com"]
    )
    if isinstance(parent_person, Exception):
        client.messages.get.side_effect = parent_person
    else:
        client.messages.get.return_value = SimpleNamespace(personId=parent_person)
    return client


def test_message_without_parent_has_no_thread() -> None:
    """A top-level message has no thread."""
    message = create_message(_sdk(text="hi"), _client(), _room(), UTC)
    assert message.thread is None
    assert message.space_type == SpaceType.GROUP


def test_reply_has_thread_with_parent_id() -> None:
    """A reply carries its parent's id and the original poster."""
    sdk = _sdk(text="reply", parentId="parent-1")
    message = create_message(sdk, _client("boss"), _room(), UTC)
    assert message.thread is not None
    assert message.thread.id == "parent-1"
    assert message.thread.original_post_id == "parent-1"
    assert message.thread.original_poster.id == "boss"


def test_parent_lookup_failure_uses_unknown_poster() -> None:
    """A parent that cannot be fetched still yields a thread."""
    sdk = _sdk(text="reply", parentId="gone-1")
    message = create_message(sdk, _client(RuntimeError("404")), _room(), UTC)
    assert message.thread is not None
    assert message.thread.id == "gone-1"
    assert message.thread.original_poster.display_name == "Unknown"


def test_parent_is_looked_up_once_per_thread() -> None:
    """Replies to the same parent share one lookup."""
    client = _client("boss")
    for mid in ("a", "b", "c"):
        create_message(_sdk(id=mid, parentId="parent-2"), client, _room(), UTC)
    assert client.messages.get.call_count == 1
