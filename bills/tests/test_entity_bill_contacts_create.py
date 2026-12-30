"""POST /api/v1/entity-bill-contacts/ — create Xero contact + DB sync."""

from unittest.mock import MagicMock, patch

import pytest
from minty_db.models import XeroContactSync

from bills.tests.conftest import give_xero_token


def _search_answer(contacts):
    """Xero's answer to ``GET /Contacts?searchTerm=``."""
    answer = MagicMock()
    answer.status_code = 200
    answer.json.return_value = {"Contacts": contacts}
    return answer


@pytest.mark.django_db
class TestEntityBillContactsCreate:
    def test_requires_bill_role(
        self, api_client, auth_token, test_entity, test_user_entity
    ):
        test_user_entity.role = "entity_base"  # the lowest entity_role: no bill permissions
        test_user_entity.save(update_fields=["role"])
        try:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "New Vendor"},
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {auth_token}",
                HTTP_X_ENTITY_ID=test_entity.id,
            )
            assert resp.status_code == 403
        finally:
            test_user_entity.role = "admin"
            test_user_entity.save(update_fields=["role"])

    def test_rejects_empty_name(self, api_client, auth_headers, test_user_entity):
        resp = api_client.post(
            "/api/v1/entity-bill-contacts/",
            data={"name": "   "},
            content_type="application/json",
            **auth_headers,
        )
        assert resp.status_code == 422
        assert "contact name" in resp.json()["detail"].lower()

    @pytest.mark.parametrize("length", [101, 150])
    def test_rejects_name_over_100(self, api_client, auth_headers, test_user_entity, length):
        """Bill.contact_name holds 100, so a longer new supplier is refused before Xero."""
        resp = api_client.post(
            "/api/v1/entity-bill-contacts/",
            data={"name": "A" * length},
            content_type="application/json",
            **auth_headers,
        )
        assert resp.status_code == 422
        assert resp.json()["detail"] == "Keep the supplier's name to 100 characters or fewer."

    def test_without_xero_the_supplier_is_the_companys_own(
        self,
        api_client,
        auth_headers,
        test_entity,
        test_user_entity,
    ):
        """Contacts are never blocked behind Xero (owner, 2026-11-12): a Minty row, no Xero call;
        publish puts it in Xero (owner's decisions doc C1)."""
        test_entity.status = "disconnected"
        test_entity.xero_org_id = None
        test_entity.save()
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "Acme Ltd"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201, resp.json()
        row = XeroContactSync.objects.get(entity_id=test_entity.id)
        assert (row.name, row.xero_contact_id, row.source) == ("Acme Ltd", None, "user")
        assert resp.json()["xero_contact_id"] == str(row.id)
        mock_post.assert_not_called()

    def test_a_name_the_company_has_is_that_supplier(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        XeroContactSync.objects.create(
            entity_id=test_entity.id, xero_contact_id="cid-acme", xero_org_id="org-abc", name="Acme  Ltd"
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "ACME LTD"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-acme"
        assert XeroContactSync.objects.filter(entity_id=test_entity.id).count() == 1
        mock_post.assert_not_called()

    def test_live_a_supplier_kept_only_in_minty_is_put_in_xero_too(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        """C5 (2026-11-20, as onboarding-api's chart): the company's own supplier, added again while
        connected, is linked to Xero's contact of its name - the same row, now in Xero."""
        from minty_db.models import XeroContact

        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        own = XeroContactSync.objects.create(entity_id=test_entity.id, xero_contact_id=None, name="Acme Ltd",
                                             source="user")
        from bills.models import Bill

        bill = Bill.objects.create(entity_id=test_entity.id, reference="B-ACME", contact_id=own.id,
                                   contact_name="Acme Ltd")
        XeroContact.objects.create(
            entity_id=test_entity.id, xero_org_id="org-abc", xero_guid="cid-kept", name="ACME LTD", status="ACTIVE"
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "acme  ltd"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-kept"
        own.refresh_from_db()
        assert (own.xero_contact_id, own.xero_org_id) == ("cid-kept", "org-abc")
        # Xero's name at the link, its bills relabelled at once (the user, 2026-11-27)
        assert own.name == "ACME LTD"
        assert Bill.objects.get(id=bill.id).contact_name == "ACME LTD"
        assert XeroContactSync.objects.filter(entity_id=test_entity.id).count() == 1
        mock_post.assert_not_called()  # linked to Xero's own: nothing made there

    def test_a_live_company_links_xeros_contact_of_that_name(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        from minty_db.models import XeroContact

        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        XeroContact.objects.create(
            entity_id=test_entity.id, xero_org_id="org-abc", xero_guid="cid-kept", name="Acme Ltd", status="ACTIVE"
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "acme ltd"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-kept"
        assert XeroContactSync.objects.get(xero_contact_id="cid-kept").name == "Acme Ltd"  # Xero's name
        mock_post.assert_not_called()

    def test_a_live_company_links_the_contact_xero_has_of_that_name_never_a_twin(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        """C5: Xero searched live by name; only the exact name (case and extra spaces ignored) counts."""
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        found = [
            {"ContactID": "cid-acme-hk", "Name": "Acme Ltd Hong Kong", "ContactStatus": "ACTIVE"},
            {"ContactID": "cid-acme", "Name": "ACME  LTD", "ContactStatus": "ACTIVE"},
        ]
        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer(found)
        ), patch("bills.services.contact_service.requests.post") as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "Acme Ltd"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-acme"
        assert XeroContactSync.objects.get(xero_contact_id="cid-acme").name == "ACME  LTD"  # Xero's name
        mock_post.assert_not_called()

    def test_a_name_typed_another_way_is_that_supplier(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        """The user, 2026-11-23: case, spaces and punctuation ignored ("7 Eleven" is "7-Eleven")."""
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        XeroContactSync.objects.create(
            entity_id=test_entity.id, xero_contact_id="cid-7", xero_org_id="org-abc", name="7-Eleven"
        )
        with patch("bills.services.contact_service.requests.get") as mock_get, patch(
            "bills.services.contact_service.requests.post"
        ) as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "7 eleven"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-7"
        assert XeroContactSync.objects.filter(entity_id=test_entity.id).count() == 1
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_xeros_contact_typed_another_way_is_found_never_a_twin(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        """Xero's search is a substring search: asked for the longest word, the same name counts."""
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        found = [
            {"ContactID": "cid-7c", "Name": "7-Eleven Central", "ContactStatus": "ACTIVE"},
            {"ContactID": "cid-7", "Name": "7-ELEVEN", "ContactStatus": "ACTIVE"},
        ]
        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer(found)
        ) as mock_get, patch("bills.services.contact_service.requests.post") as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "7 Eleven"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-7"
        assert XeroContactSync.objects.get(xero_contact_id="cid-7").name == "7-ELEVEN"  # Xero's name
        assert mock_get.call_args[1]["params"]["searchTerm"] == "Eleven"
        mock_post.assert_not_called()

    @pytest.mark.parametrize("status", ["active", "archived"])
    def test_a_name_only_another_organisation_holds_is_a_new_supplier_here(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
        status,
    ):
        """The user, 2026-11-23: never a contact of an organisation the company was connected to
        before - it is on no list here (``xero_org_scope``), nor brought back if deleted."""
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")
        old = XeroContactSync.objects.create(
            entity_id=test_entity.id, xero_contact_id="cid-old", xero_org_id="org-old", name="7-Eleven",
            record_status=status,
        )
        made = MagicMock()
        made.status_code = 200
        made.json.return_value = {"Contacts": [{"ContactID": "cid-new", "Name": "7 Eleven"}]}
        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer([])
        ), patch("bills.services.contact_service.requests.post", return_value=made):
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "7 Eleven"},
                content_type="application/json",
                **auth_headers,
            )
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-new"
        old.refresh_from_db()
        assert (old.xero_org_id, old.record_status) == ("org-old", status)

    def test_creates_contact_and_db_row(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "Contacts": [
                {"ContactID": "new-cid-001", "Name": "Fresh Supplier Co"},
            ]
        }

        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer([])
        ) as mock_get, patch(
            "bills.services.contact_service.requests.post",
            return_value=fake_resp,
        ) as mock_post:
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "Fresh Supplier Co"},
                content_type="application/json",
                **auth_headers,
            )

        assert resp.status_code == 201
        body = resp.json()
        assert body["xero_contact_id"] == "new-cid-001"
        assert body["name"] == "Fresh Supplier Co"
        assert body["entity_id"] == str(test_entity.id)
        # owner's decisions doc C5 (2026-11-19): Xero searched for the name, then made as a supplier
        assert mock_get.call_args[1]["params"]["searchTerm"] == "Supplier"  # its longest word
        mock_post.assert_called_once()
        assert mock_post.call_args[1]["json"] == {
            "Contacts": [{"Name": "Fresh Supplier Co", "IsCustomer": False, "IsSupplier": True}]
        }

        row = XeroContactSync.objects.get(
            entity_id=test_entity.id,
            xero_contact_id="new-cid-001",
        )
        assert row.name == "Fresh Supplier Co"
        assert row.xero_org_id == "org-abc"
        assert row.category is None

    def test_xero_error_status_maps_to_422(
        self,
        db,
        api_client,
        auth_headers,
        test_user,
        test_entity,
        test_user_entity,
    ):
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")

        fake_resp = MagicMock()
        fake_resp.status_code = 400
        fake_resp.json.return_value = {"Detail": "Name already in use"}
        fake_resp.text = "bad"

        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer([])
        ), patch(
            "bills.services.contact_service.requests.post",
            return_value=fake_resp,
        ):
            resp = api_client.post(
                "/api/v1/entity-bill-contacts/",
                data={"name": "Dup"},
                content_type="application/json",
                **auth_headers,
            )

        assert resp.status_code == 422
        assert "already in use" in resp.json()["detail"]


@pytest.mark.django_db
class TestADeletedSupplierComesBack:
    """Owner, 2026-11-12: a supplier the company deleted, added again, is that one brought back - never
    a second one. Minty never restores anything in the customer's Xero (owner's decisions doc C4,
    2026-11-19): if Xero still has it archived, publish refuses (the user, 2026-12-11)."""

    def _connected(self, test_entity, test_user):
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")

    def _add(self, api_client, auth_headers, name):
        return api_client.post(
            "/api/v1/entity-bill-contacts/", data={"name": name}, content_type="application/json", **auth_headers
        )

    def test_a_deleted_one_comes_back_in_minty_and_nothing_is_restored_in_xero(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        self._connected(test_entity, test_user)
        gone = XeroContactSync.objects.create(
            entity_id=test_entity.id, name="Acme Ltd", xero_contact_id="cid-acme", xero_org_id="org-abc",
            record_status="archived",
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = self._add(api_client, auth_headers, "acme ltd")
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-acme"
        mock_post.assert_not_called()
        gone.refresh_from_db()
        assert gone.record_status == "active"

    def test_xeros_archived_contact_of_that_name_is_linked_as_it_stands(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        from minty_db.models import XeroContact

        self._connected(test_entity, test_user)
        XeroContact.objects.create(
            entity_id=test_entity.id, xero_org_id="org-abc", xero_guid="cid-old", name="Acme Ltd", status="ARCHIVED"
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = self._add(api_client, auth_headers, "Acme Ltd")
        assert resp.status_code == 201 and resp.json()["xero_contact_id"] == "cid-old"
        mock_post.assert_not_called()
        assert XeroContact.objects.get(xero_guid="cid-old").status == "ARCHIVED"

    def test_offline_both_come_back_with_no_xero_call(
        self, api_client, auth_headers, test_entity, test_user_entity
    ):
        test_entity.status = "disconnected"
        test_entity.save()
        own = XeroContactSync.objects.create(entity_id=test_entity.id, name="Acme Ltd", record_status="archived")
        XeroContactSync.objects.create(
            entity_id=test_entity.id, name="Sam's Fish", xero_contact_id="cid-sam", record_status="archived"
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            back = self._add(api_client, auth_headers, "Acme Ltd")
            waits = self._add(api_client, auth_headers, "Sam's Fish")
        assert back.status_code == 201 and back.json()["xero_contact_id"] == str(own.id)
        assert waits.status_code == 201 and waits.json()["xero_contact_id"] == "cid-sam"
        mock_post.assert_not_called()


@pytest.mark.django_db
class TestTheAnswerSaysWhatTheAddDid:
    """Jayden, 2026-12-23: the name matching stays, the popup changes - the answer's ``how`` says
    whether the supplier was ``made``, ``found`` (the company has it), linked from ``xero`` or
    brought ``back``, so the page never says "added" when nothing was made."""

    def _connected(self, test_entity, test_user):
        test_entity.status = "connected"
        test_entity.xero_org_id = "org-abc"
        test_entity.save()
        give_xero_token(test_user, "fake-xero-token")

    def _offline(self, test_entity):
        test_entity.status = "disconnected"
        test_entity.xero_org_id = None
        test_entity.save()

    def _add(self, api_client, auth_headers, name):
        return api_client.post(
            "/api/v1/entity-bill-contacts/", data={"name": name}, content_type="application/json", **auth_headers
        )

    def test_a_name_with_a_symbol_the_company_has_is_found(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        self._connected(test_entity, test_user)
        XeroContactSync.objects.create(
            entity_id=test_entity.id, xero_contact_id="cid-fl", xero_org_id="org-abc", name="Forten Limited"
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            resp = self._add(api_client, auth_headers, "_Forten Limited")
        body = resp.json()
        assert resp.status_code == 201
        assert (body["xero_contact_id"], body["name"], body["how"]) == ("cid-fl", "Forten Limited", "found")
        assert XeroContactSync.objects.filter(entity_id=test_entity.id).count() == 1
        mock_post.assert_not_called()

    def test_7_eleven_typed_another_way_is_found(self, api_client, auth_headers, test_entity, test_user_entity):
        self._offline(test_entity)
        own = XeroContactSync.objects.create(entity_id=test_entity.id, name="7 Eleven", source="user")
        body = self._add(api_client, auth_headers, "7-Eleven").json()
        assert (body["xero_contact_id"], body["name"], body["how"]) == (str(own.id), "7 Eleven", "found")
        assert XeroContactSync.objects.filter(entity_id=test_entity.id).count() == 1

    def test_a_minty_supplier_put_in_xero_is_found(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        from minty_db.models import XeroContact

        self._connected(test_entity, test_user)
        XeroContactSync.objects.create(entity_id=test_entity.id, name="Acme Ltd", source="user")
        XeroContact.objects.create(
            entity_id=test_entity.id, xero_org_id="org-abc", xero_guid="cid-kept", name="Acme Ltd", status="ACTIVE"
        )
        assert self._add(api_client, auth_headers, "acme ltd").json()["how"] == "found"

    def test_a_new_name_is_made_in_xero(self, api_client, auth_headers, test_user, test_entity, test_user_entity):
        self._connected(test_entity, test_user)
        made = MagicMock()
        made.status_code = 200
        made.json.return_value = {"Contacts": [{"ContactID": "cid-new", "Name": "Corner Bakery"}]}
        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer([])
        ), patch("bills.services.contact_service.requests.post", return_value=made):
            body = self._add(api_client, auth_headers, "Corner Bakery").json()
        assert (body["xero_contact_id"], body["how"]) == ("cid-new", "made")

    def test_a_new_name_is_made_in_minty_without_xero(self, api_client, auth_headers, test_entity, test_user_entity):
        self._offline(test_entity)
        assert self._add(api_client, auth_headers, "Corner Bakery").json()["how"] == "made"

    def test_a_name_in_xero_s_stored_copy_is_linked_under_xero_s_name(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        from minty_db.models import XeroContact

        self._connected(test_entity, test_user)
        XeroContact.objects.create(
            entity_id=test_entity.id, xero_org_id="org-abc", xero_guid="cid-kept", name="Forten Limited",
            status="ACTIVE",
        )
        with patch("bills.services.contact_service.requests.post") as mock_post:
            body = self._add(api_client, auth_headers, "_forten limited").json()
        assert (body["xero_contact_id"], body["name"], body["how"]) == ("cid-kept", "Forten Limited", "xero")
        mock_post.assert_not_called()

    def test_a_name_xero_has_found_by_the_search_is_linked_under_xero_s_name(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        self._connected(test_entity, test_user)
        found = [{"ContactID": "cid-7", "Name": "7-ELEVEN", "ContactStatus": "ACTIVE"}]
        with patch(
            "bills.services.contact_service.requests.get", return_value=_search_answer(found)
        ), patch("bills.services.contact_service.requests.post") as mock_post:
            body = self._add(api_client, auth_headers, "7 Eleven").json()
        assert (body["xero_contact_id"], body["name"], body["how"]) == ("cid-7", "7-ELEVEN", "xero")
        mock_post.assert_not_called()

    def test_a_deleted_supplier_added_again_is_back(
        self, api_client, auth_headers, test_user, test_entity, test_user_entity
    ):
        self._connected(test_entity, test_user)
        XeroContactSync.objects.create(
            entity_id=test_entity.id, name="Acme Ltd", xero_contact_id="cid-acme", xero_org_id="org-abc",
            record_status="archived",
        )
        body = self._add(api_client, auth_headers, "acme ltd").json()
        assert (body["xero_contact_id"], body["name"], body["how"]) == ("cid-acme", "Acme Ltd", "back")
