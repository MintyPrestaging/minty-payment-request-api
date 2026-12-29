"""Xero's answers quoted in a log line stay on one line (2026-12-29, as Petty Cash ``3b57fe0``): Xero
pretty-prints its JSON, and one refusal quoted as it came took about 20 lines (one line a record,
``minty_shared.logctx``)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from bills.services import contact_service
from bills.services.xero_http import one_line

PRETTY = '{\r\n  "Type": null,\r\n  "Title": "BadRequest",\r\n  "Status": 400,\r\n  "Detail": "A validation error"\r\n}'


def test_one_line_makes_xeros_answer_a_single_line_and_cuts_it():
    assert one_line(PRETTY, 500) == '{ "Type": null, "Title": "BadRequest", "Status": 400, "Detail": "A validation error" }'
    assert one_line(PRETTY, 10) == '{ "Type": '
    assert one_line(None, 10) == ""


def test_a_refused_contact_search_logs_xeros_answer_on_one_line(monkeypatch, caplog):
    answer = SimpleNamespace(status_code=400, text=PRETTY, json=lambda: {"Detail": "A validation error"})
    monkeypatch.setattr(contact_service, "send", lambda *a, **k: answer)

    with caplog.at_level(logging.WARNING), pytest.raises(contact_service.BillValidationError):
        contact_service._search_xero("org", "token", "Acme Ltd", set())

    logged = [r.getMessage() for r in caplog.records if "Xero contact search returned" in r.getMessage()]
    assert logged and "\n" not in logged[0] and "\r" not in logged[0]
    assert '"Title": "BadRequest"' in logged[0]


def test_a_refusal_with_two_lines_is_logged_on_one():
    """TESTING 2026-12-29: "Validation error: ..." split at the refusal's own line break (the archived
    account's sentence, then "Please update account code to publish.") - the log line is one line, the
    answer keeps both lines."""
    from core.exceptions import log_line

    assert log_line("Rent (469) is archived in Xero.\nPlease update account code to publish.") == (
        "Rent (469) is archived in Xero. / Please update account code to publish.")
    assert log_line("one\r\n\r\ntwo") == "one / two"
    assert log_line("plain") == "plain"
