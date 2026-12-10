"""Retry transient Webex errors (server errors and dropped connections)."""

from __future__ import annotations

import time
from collections.abc import Callable

import requests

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
