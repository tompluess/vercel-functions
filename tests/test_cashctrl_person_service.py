"""Unit tests for CashCtrlPersonService. All data is made up; the IBANs are
the well-known documentation examples."""

import copy

import pytest

from api.cashctrl_errors import CashCtrlRejected
from api.cashctrl_person_service import (
    CUSTOMER,
    VENDOR,
    CashCtrlPersonService,
    person_number,
)

IBAN = "CH9300762011623852957"
OTHER_IBAN = "DE89370400440532013000"
LINK = '<a href="https://example.mocoapp.com/companies/42">In Moco öffnen</a>'


class FakeAPI:
    """In-memory CashCtrl: replaces records on update and hands out ids."""

    def __init__(self, *persons):
        self.persons = {p["id"]: p for p in persons}
        self.writes = []
        self.hide_first_search = False
        self._next_id = 1000

    def find_persons_by_nr(self, nr):
        if self.hide_first_search:
            self.hide_first_search = False
            return []
        return [p for p in self.persons.values() if p["nr"] == nr]

    def read_person(self, person_id):
        return copy.deepcopy(self.persons[person_id])

    def create_person(self, fields):
        if any(p["nr"] == fields["nr"] for p in self.persons.values()):
            raise CashCtrlRejected("person/create.json", "Nr. vergeben",
                                   [{"field": "nr", "message": "x"}])
        person_id = self._id()
        self.writes.append(("create", fields))
        self._store(person_id, fields)
        return person_id

    def update_person(self, person_id, fields):
        self.writes.append(("update", copy.deepcopy(fields)))
        self._store(person_id, fields)

    def _store(self, person_id, fields):
        person = {k: v for k, v in copy.deepcopy(fields).items()
                  if v is not None}
        for name in ("addresses", "bankAccounts", "contacts"):
            person[name] = [{"id": self._id(), **e}
                            for e in person.get(name) or []]
        self.persons[person_id] = {**person, "id": person_id}

    def _id(self):
        self._next_id += 1
        return self._next_id


class FakeIds:
    def person_category_id(self, name):
        return {"Kunden": 1, "Lieferanten": 2}[name]


def company(**changes):
    return {"id": 42, "type": "supplier", "identifier": None,
            "name": "Muster AG (Lieferant)",
            "address": "Muster AG\nTestweg 1\n8000 Zürich",
            "country_code": "CH", "email": "info@example.com", "phone": "",
            "vat_identifier": None, "iban": None, **changes}


def person(**changes):
    """What CashCtrl holds after an earlier sync of `company()`."""
    return {"id": 7, "nr": "MOCO-42", "company": "Muster AG", "categoryId": 2,
            "isVendor": True, "isCustomer": False, "isEmployee": False,
            "isInsurance": False, "notes": LINK, "name": "Muster AG",
            "lastUpdated": "2026-12-01",
            "addresses": [{"id": 70, "type": "MAIN", "address": "Testweg 1",
                           "zip": "8000", "city": "Zürich", "canton": None,
                           "country": "CHE", "streetName": "Testweg"}],
            "bankAccounts": [], "attachments": [],
            "contacts": [{"id": 71, "type": "EMAIL_WORK",
                          "address": "info@example.com"}], **changes}


def service(api):
    return CashCtrlPersonService(api=api, ids=FakeIds(),
                                 moco_subdomain="example")


def test_person_number():
    assert person_number(company()) == "MOCO-42"
    assert person_number(company(identifier=" K0042 ")) == "K0042"


# --- create ----------------------------------------------------------------------

def test_creates_a_vendor():
    api = FakeAPI()
    result = service(api).ensure(
        company(vat_identifier="CHE-123.456.789", phone="041 000 00 00"),
        VENDOR, IBAN)
    [(kind, fields)] = api.writes
    assert kind == "create"
    assert fields == {
        "nr": "MOCO-42", "company": "Muster AG", "categoryId": 2,
        "isVendor": True, "vatUid": "CHE-123.456.789", "notes": LINK,
        "addresses": [{"type": "MAIN", "address": "Testweg 1", "zip": "8000",
                       "city": "Zürich", "country": "CHE"}],
        "contacts": [{"type": "EMAIL_WORK", "address": "info@example.com"},
                     {"type": "PHONE_WORK", "address": "041 000 00 00"}],
        "bankAccounts": [{"type": "DEFAULT", "iban": IBAN}]}
    assert result.action == "created"
    stored = api.persons[result.id]["bankAccounts"][0]
    assert result.bank_account_id == stored["id"]
    assert result.warnings == []


def test_creates_a_customer_with_its_moco_number():
    api = FakeAPI()
    service(api).ensure(company(identifier="K0042", name="Muster AG"),
                        CUSTOMER)
    fields = api.writes[0][1]
    assert (fields["nr"], fields["categoryId"]) == ("K0042", 1)
    assert fields["isCustomer"] is True
    assert "isVendor" not in fields


def test_unreadable_address_does_not_stop_the_document():
    api = FakeAPI()
    result = service(api).ensure(company(address="irgendwo"), VENDOR)
    assert api.writes[0][1]["addresses"] is None
    assert "Adresse nicht lesbar" in result.warnings[0]


def test_iban_of_the_document_wins_over_the_company():
    api = FakeAPI()
    result = service(api).ensure(company(iban=IBAN), VENDOR, OTHER_IBAN)
    accounts = api.persons[result.id]["bankAccounts"]
    assert [(a["type"], a["iban"]) for a in accounts] == [
        ("DEFAULT", IBAN), ("ORDER", OTHER_IBAN)]
    assert result.bank_account_id == accounts[1]["id"]


def test_invalid_document_iban_never_falls_back_to_another_account():
    api = FakeAPI()
    result = service(api).ensure(company(iban=IBAN), VENDOR,
                                 "CH0000762011623852957")
    assert result.bank_account_id is None
    [warning] = result.warnings
    assert "ungültig" in warning
    assert "762011" not in warning


def test_invalid_company_iban_is_reported_only_if_it_is_needed():
    broken = company(iban="CH0000762011623852957")
    assert service(FakeAPI()).ensure(broken, VENDOR, IBAN).warnings == []
    result = service(FakeAPI()).ensure(broken, VENDOR)
    assert "ungültig" in result.warnings[0]
    assert result.bank_account_id is None


def test_parallel_create_uses_the_other_webhooks_person():
    api = FakeAPI(person())
    api.hide_first_search = True
    result = service(api).ensure(company(), VENDOR)
    assert (result.id, result.action) == (7, "unchanged")
    assert api.writes == []


def test_other_rejections_propagate():
    class Rejecting(FakeAPI):
        def create_person(self, fields):
            raise CashCtrlRejected("person/create.json", "x",
                                   [{"field": "company", "message": "x"}])
    with pytest.raises(CashCtrlRejected):
        service(Rejecting()).ensure(company(), VENDOR)


# --- update ----------------------------------------------------------------------

def test_unchanged_person_is_not_written():
    api = FakeAPI(person())
    result = service(api).ensure(company(), VENDOR)
    assert (result.id, result.action, result.warnings) == (7, "unchanged", [])
    assert api.writes == []


def test_update_sends_everything_back_and_keeps_ids():
    api = FakeAPI(person(
        language="DE", department="Einkauf", discountPercentage=2,
        attachments=[{"fileId": 9, "name": "x"}],
        addresses=person()["addresses"] + [
            {"id": 72, "type": "INVOICE", "city": "Bern"}],
        contacts=person()["contacts"] + [
            {"id": 73, "type": "MOBILE_WORK", "address": "079"}]))
    result = service(api).ensure(
        company(address="Neuweg 2\n3000 Bern", email="neu@example.com"),
        VENDOR)
    assert result.action == "updated"
    fields = api.writes[0][1]
    assert fields["addresses"] == [
        {"id": 70, "type": "MAIN", "address": "Neuweg 2", "zip": "3000",
         "city": "Bern", "country": "CHE"},
        {"id": 72, "type": "INVOICE", "city": "Bern"}]
    assert fields["contacts"] == [
        {"id": 71, "type": "EMAIL_WORK", "address": "neu@example.com"},
        {"id": 73, "type": "MOBILE_WORK", "address": "079"}]
    assert (fields["language"], fields["department"],
            fields["discountPercentage"], fields["categoryId"]) == (
        "DE", "Einkauf", 2, 2)
    assert fields["attachments"] == [{"fileId": 9}]
    # Read-only fields must not be sent.
    assert not {"name", "lastUpdated"} & set(fields)


def test_values_missing_in_moco_stay():
    api = FakeAPI(person(vatUid="CHE-1"))
    result = service(api).ensure(
        company(email=None, address=None, vat_identifier=""), VENDOR)
    assert result.action == "unchanged"


def test_canton_added_in_cashctrl_is_no_difference():
    existing = person()
    existing["addresses"][0]["canton"] = "ZH"
    api = FakeAPI(existing)
    assert service(api).ensure(company(), VENDOR).action == "unchanged"


def test_company_that_got_a_number_is_renumbered():
    api = FakeAPI(person())
    result = service(api).ensure(company(identifier="K0042"), VENDOR)
    assert (result.id, result.action) == (7, "updated")
    assert api.persons[7]["nr"] == "K0042"


def test_both_numbers_present_is_reported():
    api = FakeAPI(person(), person(id=8, nr="K0042"))
    result = service(api).ensure(company(identifier="K0042"), VENDOR)
    assert result.id == 8
    assert "doppelt" in result.warnings[0]
    assert api.persons[7]["nr"] == "MOCO-42"


def test_second_role_is_added():
    api = FakeAPI(person())
    service(api).ensure(company(), CUSTOMER)
    assert api.persons[7]["isCustomer"] and api.persons[7]["isVendor"]


def test_own_notes_are_kept():
    api = FakeAPI(person(notes="Skonto vereinbart"))
    service(api).ensure(company(), VENDOR)
    assert api.persons[7]["notes"] == f"{LINK}<br>Skonto vereinbart"


# --- IBAN ------------------------------------------------------------------------

def test_known_iban_is_recognised_despite_spaces():
    api = FakeAPI(person(bankAccounts=[
        {"id": 88, "type": "DEFAULT", "iban": "CH93 0076 2011 6238 5295 7"}]))
    result = service(api).ensure(company(), VENDOR, IBAN)
    assert (result.action, result.bank_account_id) == ("unchanged", 88)


def test_new_iban_is_added_and_reported_never_replaced():
    api = FakeAPI(person(bankAccounts=[
        {"id": 88, "type": "DEFAULT", "iban": IBAN}]))
    result = service(api).ensure(company(), VENDOR, OTHER_IBAN)
    accounts = api.persons[7]["bankAccounts"]
    assert accounts[0] == {"id": 88, "type": "DEFAULT", "iban": IBAN}
    assert (accounts[1]["type"], accounts[1]["iban"]) == ("ORDER", OTHER_IBAN)
    assert result.bank_account_id == accounts[1]["id"]
    [warning] = result.warnings
    assert "neue IBAN DE89…3000" in warning
    assert OTHER_IBAN not in warning


def test_first_iban_of_a_known_person_is_not_suspicious():
    api = FakeAPI(person())
    result = service(api).ensure(company(), VENDOR, IBAN)
    assert result.warnings == []
    assert api.persons[7]["bankAccounts"][0]["type"] == "DEFAULT"


def test_iban_that_was_not_stored_fails():
    class Forgetful(FakeAPI):
        def update_person(self, person_id, fields):
            super().update_person(person_id, {**fields, "bankAccounts": []})
    with pytest.raises(CashCtrlRejected, match="nicht gespeichert"):
        service(Forgetful(person())).ensure(company(), VENDOR, IBAN)


# --- protected persons -------------------------------------------------------------

@pytest.mark.parametrize("marker", [
    {"isEmployee": True}, {"isInsurance": True},
    {"insuranceContracts": [{"id": 1}]}])
def test_employees_and_insurances_are_never_written(marker):
    api = FakeAPI(person(**marker))
    changed = company(name="Neu AG")
    quiet = service(api).ensure(changed, VENDOR)
    assert (quiet.action, quiet.warnings) == ("protected", [])
    loud = service(api).refresh(changed)
    assert "nicht übernommen" in loud.warnings[0]
    assert api.writes == []


def test_missing_iban_on_a_protected_person_is_reported():
    api = FakeAPI(person(isInsurance=True))
    result = service(api).ensure(company(), VENDOR, IBAN)
    assert result.bank_account_id is None
    assert "von Hand ergänzen" in result.warnings[0]


# --- refresh -----------------------------------------------------------------------

def test_refresh_never_creates():
    api = FakeAPI()
    assert service(api).refresh(company()) is None
    assert api.writes == []


def test_refresh_updates_without_touching_roles():
    api = FakeAPI(person())
    result = service(api).refresh(company(name="Muster Neu AG"))
    assert result.action == "updated"
    assert api.persons[7]["company"] == "Muster Neu AG"
    assert api.persons[7]["isCustomer"] is False


def test_refresh_reports_an_unreadable_address_and_keeps_the_old_one():
    api = FakeAPI(person())
    result = service(api).refresh(company(address="irgendwo"))
    assert "Adresse nicht lesbar" in result.warnings[0]
    assert api.persons[7]["addresses"][0]["city"] == "Zürich"
