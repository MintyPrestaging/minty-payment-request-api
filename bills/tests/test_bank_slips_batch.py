"""The list's bank slips in one call (``POST /bills/bank-slips/``; TESTING 2026-12-29: the list
asked ``GET /bills/<id>/payments`` once per row on screen, then the files of each payment - the
likely source of 24 Dec's 153-184 payments reads a minute).

Each named bill of this company comes back with its own payments (newest first, as the payments
list orders them) and each payment's files; a bill with none comes back with an empty list, and an
id that is not one of this company's bills is left out. The queries do not grow with the bills."""

import json
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from minty_db.models import Entity

from bills.models import Attachment, Bill, Payment, PaymentAttachment
from core.exceptions import error_body

URL = "/api/v1/bills/bank-slips/"

pytestmark = pytest.mark.django_db


class _Bucket:
    def generate_presigned_url(self, *args, **kwargs):
        return "https://b2.example/presigned"


@pytest.fixture(autouse=True)
def _bucket():
    with patch("bills.services.attachment_service._get_s3_client", return_value=_Bucket()):
        yield


def _bill(entity, contact="Vendor Alpha"):
    return Bill.objects.create(entity_id=entity.id, contact=contact, status="submitted",
                               amount=Decimal("100.00"), description="x")


def _payment(bill, user, day, amount="10.00"):
    return Payment.objects.create(bill=bill, payment_date=day, amount=amount, payment_status="completed",
                                  created_by=user.id)


def _slip(payment, user, name="slip.pdf", order=0):
    att = Attachment.objects.create(original_name=name, stored_name="s", file_path=f"p/{name}",
                                    mime_type="application/pdf", file_size=10, file_extension="pdf",
                                    storage_provider="s3", uploaded_by=user.id)
    return PaymentAttachment.objects.create(payment=payment, attachment=att, sort_order=order,
                                            created_by=user.id,
                                            attachment_role=PaymentAttachment.AttachmentRole.BANK_SLIP)


def _post(client, headers, ids):
    return client.post(URL, data=json.dumps({"ids": ids}), content_type="application/json", **headers)


def test_each_bill_comes_back_with_its_own_payments_and_their_files(
    api_client, auth_headers, test_user, test_user_entity, test_entity
):
    paid = _bill(test_entity)
    same_supplier = _bill(test_entity)  # the payments list mixes a supplier's bills; this does not
    unpaid = _bill(test_entity, contact="Vendor Beta")
    older = _payment(paid, test_user, "2026-12-01")
    newer = _payment(paid, test_user, "2026-12-20", amount="25.50")
    _payment(same_supplier, test_user, "2026-12-21")
    _slip(newer, test_user, "b.pdf", order=1)
    _slip(newer, test_user, "a.pdf", order=0)

    resp = _post(api_client, auth_headers, [str(paid.id), str(unpaid.id)])

    assert resp.status_code == 200, resp.json()
    by_bill = {b["bill_id"]: b["payments"] for b in resp.json()["bills"]}
    assert set(by_bill) == {str(paid.id), str(unpaid.id)}
    assert by_bill[str(unpaid.id)] == []
    payments = by_bill[str(paid.id)]
    assert [p["id"] for p in payments] == [str(newer.id), str(older.id)]
    first = payments[0]
    assert first["bill_id"] == str(paid.id) and Decimal(first["amount"]) == Decimal("25.50")
    assert first["payment_date"] == "2026-12-20" and first["created_by_name"] == "Test User"
    assert [a["attachment"]["original_name"] for a in first["attachments"]] == ["a.pdf", "b.pdf"]
    assert first["attachments"][0]["attachment"]["download_url"] == "https://b2.example/presigned"
    assert first["attachments"][0]["attachment_role"] == "bank_slip"
    assert payments[1]["attachments"] == []


def test_another_companys_bill_is_left_out(api_client, auth_headers, test_user, test_user_entity, test_entity):
    other = Entity.objects.create(business_type="other", id=str(uuid.uuid4()), name="Other",
                                  country_code="HK", status="disconnected")
    theirs = _bill(other)
    _payment(theirs, test_user, "2026-12-01")
    mine = _bill(test_entity)

    resp = _post(api_client, auth_headers, [str(theirs.id), str(mine.id), str(uuid.uuid4())])

    assert resp.status_code == 200
    assert [b["bill_id"] for b in resp.json()["bills"]] == [str(mine.id)]


@pytest.mark.parametrize(
    "ids, message",
    [
        ([], "Choose at least one payment request."),
        (["not-a-uuid"], "A payment request id isn't valid."),
        ([str(uuid.uuid4()) for _ in range(101)], "Ask for 100 payment requests at most."),
    ],
)
def test_a_bad_list_is_refused(api_client, auth_headers, test_user_entity, ids, message):
    resp = _post(api_client, auth_headers, ids)

    assert resp.status_code == 422 and resp.json()["error"] == error_body(message)["error"]


def test_a_body_with_no_ids_is_refused_with_the_routes_sentence(api_client, auth_headers, test_user_entity):
    """TESTING 2026-12-29: ``{}`` got the schema's generic sentence, not the route's."""
    resp = api_client.post(URL, data="{}", content_type="application/json", **auth_headers)

    assert resp.status_code == 422 and resp.json()["error"] == "Choose at least one payment request."


def test_the_queries_do_not_grow_with_the_bills(api_client, auth_headers, test_user, test_user_entity, test_entity):
    def count(ids):
        with CaptureQueriesContext(connection) as seen:
            assert _post(api_client, auth_headers, ids).status_code == 200
        return len(seen)

    def paid_bill():
        bill = _bill(test_entity)
        _slip(_payment(bill, test_user, "2026-12-01"), test_user)
        return str(bill.id)

    ids = [paid_bill()]
    before = count(ids)
    ids += [paid_bill() for _ in range(5)]
    assert count(ids) == before


def test_a_stranger_is_refused_at_the_door(api_client, test_entity):
    resp = api_client.post(URL, data=json.dumps({"ids": [str(uuid.uuid4())]}), content_type="application/json")

    assert resp.status_code == 401
