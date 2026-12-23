"""Every call Payment Request makes to Xero goes through ``send`` (2026-12-23): a refusal for Xero's
rate limit (429) is sent again when Xero's wait is one ``minty_shared.ratelimit`` allows - a few
seconds while a person waits for the publish, up to a minute on the background file re-send
(``ratelimit.patient``). What Xero still refuses is "busy" (``XERO_BUSY``, a 503), never a
validation error: 2026-12-21's "Xero rejected the invoice:" had nothing after the colon because a
429's body is empty.
"""

from __future__ import annotations

import requests
from minty_shared import ratelimit

XERO_BUSY = "Xero is busy just now. Wait a minute, then publish again."


class XeroBusy(Exception):
    """A file Xero still refused for its rate limit after the waits. ``file_id``: the file Xero
    took when only its association to the invoice was refused (sent again without a new upload)."""

    def __init__(self, file_id: str | None = None):
        super().__init__(file_id)
        self.file_id = file_id


def send(verb: str, url: str, **kwargs) -> requests.Response:
    """``requests.<verb>(url, **kwargs)`` with Xero's rate limit waited out where allowed. Raises
    ``requests.RequestException`` when Xero can't be reached."""
    return ratelimit.call(lambda: getattr(requests, verb)(url, **kwargs),
                          what=f"Xero {verb.upper()} {url.split('?', 1)[0]}")
