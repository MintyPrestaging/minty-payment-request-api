"""Every call Payment Request makes to Xero goes through ``send`` (2026-12-23): a refusal for Xero's
rate limit (429) is sent again when Xero's wait is one ``minty_shared.ratelimit`` allows - a few
seconds while a person waits for the publish, up to a minute on the background file re-send
(``ratelimit.patient``). Since 2026-12-24 each call first takes its turn in the organisation's
budget shared by every Minty service and worker (``minty_shared.django.xero_gate``); a turn too far
off answers as Xero's 429 does, without calling Xero. What Xero still refuses is "busy" (``XERO_BUSY``, a 503), never a
validation error: 2026-12-21's "Xero rejected the invoice:" had nothing after the colon because a
429's body is empty.
"""

from __future__ import annotations

import requests
from minty_shared.django import xero_gate

XERO_BUSY = "Xero is busy just now. Wait a minute, then publish again."
#: What a 503 for Xero (busy or unreachable) tells the front end to wait before it tries again.
RETRY_AFTER_SECONDS = 20


class XeroBusy(Exception):
    """A file Xero still refused for its rate limit after the waits. ``file_id``: the file Xero
    took when only its association to the invoice was refused (sent again without a new upload)."""

    def __init__(self, file_id: str | None = None):
        super().__init__(file_id)
        self.file_id = file_id


def one_line(text: str | None, limit: int) -> str:
    """Xero's answer for a log line: its whitespace (Xero pretty-prints its JSON) made single spaces,
    cut at ``limit`` - one line a record (2026-12-29, as Petty Cash: one refusal took about 20)."""
    return " ".join((text or "").split())[:limit]


def send(verb: str, url: str, **kwargs) -> requests.Response:
    """``requests.<verb>(url, **kwargs)`` in the organisation's shared Xero budget, with Xero's rate
    limit waited out where allowed. Raises ``requests.RequestException`` when Xero can't be
    reached."""
    return xero_gate.send(verb, url, **kwargs)
