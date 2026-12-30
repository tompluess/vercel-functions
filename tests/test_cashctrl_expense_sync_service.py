"""CashCtrlExpenseSyncService together with the real order writer, person
service and id resolver, on top of an in-memory CashCtrl and Moco. All data is
made up."""

import io
from datetime import date, datetime, timedelta, timezone
from urllib import error as urlerror

import pytest

from api.cashctrl_errors import CashCtrlRejected
from api.cashctrl_expense_sync_service import CashCtrlExpenseSyncService
from api.cashctrl_id_resolver import CashCtrlIdResolver
from api.cashctrl_order_writer import CashCtrlOrderWriter
from api.cashctrl_person_service import CashCtrlPersonService
from api.moco_feedback_service import MocoFeedbackService
from api.moco_test_tag_filter import MocoTestTagFilter
from tests.cashctrl_data import (
    IBAN,
    OTHER_IBAN,
    QR_IBAN,
    QR_REFERENCE,
    company,
    item,
    purchase,
)
from tests.cashctrl_fake import ACCOUNTS, CANCELLED, ORDERED, PAID, FakeCashCtrl


class FakeMoco:
    """Plays MocoClient and MocoPurchaseClient for one purchase."""

    def __init__(self, record):
        self.purchase, self.company = record, company()
        self.comments, self.tag_calls = [], []
        self.file = b"%PDF-1.4"
        self.tag_error = None
        self.now = datetime(2027, 1, 5, 9, 0, tzinfo=timezone.utc)
        self.history = []

    def get_purchase(self, purchase_id):
        assert purchase_id == 900
        if isinstance(self.purchase, Exception):
            raise self.purchase
        return self.purchase

    def get_company(self, company_id):
        assert company_id == 42
        return self.company

    def download_file(self, url):
        if isinstance(self.file, Exception):
            raise self.file
        return self.file

    def add_tags(self, record_type, record_id, tags):
        if self.tag_error:
            raise self.tag_error
        self.tag_calls.append(("add", *tags))
        self.purchase["tags"] = [*self.purchase["tags"], *tags]

    def remove_tags(self, record_type, record_id, tags):
        self.tag_calls.append(("remove", *tags))
        self.purchase["tags"] = [t for t in self.purchase["tags"]
                                 if t not in tags]

    def post_comment(self, *, commentable_id, commentable_type, text):
        assert (commentable_id, commentable_type) == (900, "Purchase")
        self.comments.append(text)
        if isinstance(self.history, Exception):
            return
        self.history.insert(0, {"text": text, "created_at":
                                self.now.strftime("%Y-%m-%dT%H:%M:%SZ")})

    def list_comments(self, *, commentable_id, commentable_type):
        assert (commentable_id, commentable_type) == (900, "Purchase")
        if isinstance(self.history, Exception):
            raise self.history
        return self.history


class World:
    def __init__(self):
        self.cc = FakeCashCtrl()
        self.moco = FakeMoco(purchase())
        self.telegram = []

    def notify(self, text):
        self.telegram.append(text)

    def service(self, *, mode=None, by_api=False):
        ids = CashCtrlIdResolver(self.cc)
        return CashCtrlExpenseSyncService(
            orders=CashCtrlOrderWriter(api=self.cc, ids=ids),
            persons=CashCtrlPersonService(api=self.cc, ids=ids,
                                          moco_subdomain="example"),
            moco=self.moco, purchases=self.moco,
            feedback=MocoFeedbackService(
                moco=self.moco, telegram=self, subdomain="example",
                record_type="Purchase", now=lambda: self.moco.now),
            cashctrl_url="https://example.cashctrl.com/",
            sync_from=date(2027, 1, 1), private_accounts={"7": "2110"},
            test_tag_filter=MocoTestTagFilter(mode), by_api=by_api)

    def sync(self, *, changes=None, **options):
        self.moco.purchase.update(changes or {})
        return self.service(**options).sync({"id": 900})

    def clear(self):
        for log in (self.cc.writes, self.moco.comments, self.telegram,
                    self.moco.tag_calls):
            log.clear()

    @property
    def order(self):
        assert len(self.cc.orders) == 1
        return next(iter(self.cc.orders.values()))

    @property
    def tags(self):
        return self.moco.purchase["tags"]

    def other_account(self):
        """A second account of the supplier, entered in CashCtrl."""
        person = self.cc.persons[self.order["associateId"]]
        person["bankAccounts"].append({"id": 8000, "iban": OTHER_IBAN,
                                       "type": "DEFAULT"})
        return 8000

    def second_order(self):
        """What a parallel run leaves behind."""
        copy_id = 9000
        self.cc.orders[copy_id] = {**self.order, "id": copy_id}
        self.cc.documents[copy_id] = {}
        return copy_id


@pytest.fixture
def world():
    return World()


@pytest.fixture
def synced(world):
    world.sync()
    world.clear()
    return world


# --- new document --------------------------------------------------------------

def test_new_purchase(world):
    result = world.sync()
    assert result["action"] == "created"
    order = world.order
    assert (order["nr"], order["description"]) == ("E270001",
                                                   "Büromaterial (T-1)")
    assert (order["statusId"], order["accountId"]) == (78, ACCOUNTS["2000"])
    assert order["items"][0]["accountId"] == ACCOUNTS["6500"]
    assert order["items"][0]["taxCode"] == "VN2"
    assert "<customField1>900</customField1>" in order["custom"]
    assert world.cc.files == [("E270001 Muster AG  Lieferant.pdf",
                               "application/pdf", b"%PDF-1.4")]
    assert [a["fileId"] for a in order["attachments"]] == [1]
    assert world.tags == ["CashCtrl"]
    assert len(world.moco.comments) == 1
    assert world.moco.comments[0].endswith(
        f"https://example.cashctrl.com/#order/document?id={order['id']}")
    assert world.telegram == []


def test_qr_reference_is_set_on_the_document(world):
    world.sync(changes={"iban": QR_IBAN, "reference": QR_REFERENCE})
    document = world.cc.read_order_document(world.order["id"])
    assert document["customReference"] == QR_REFERENCE
    assert document["recipientIban"] == QR_IBAN
    assert document["layoutId"] == 7  # the rest is kept
    assert world.tags == ["CashCtrl"]


def test_document_iban_wins_over_the_suppliers_default(world):
    world.moco.company["iban"] = OTHER_IBAN
    world.sync()
    document = world.cc.read_order_document(world.order["id"])
    assert document["recipientIban"] == IBAN


def test_credit_note(world):
    world.sync(changes={"gross_total": -10.81,
                        "items": [item("Retoure", -10.81)]})
    assert (world.order["categoryId"], world.order["total"]) == (16, 10.81)


# --- nothing to do ---------------------------------------------------------------

def test_second_webhook_stops_early(synced):
    synced.cc.call_count = 0
    assert synced.sync()["action"] == "settled"
    assert synced.cc.call_count == 1  # one search
    assert synced.cc.writes == []
    assert synced.moco.comments == synced.telegram == []


def test_change_in_moco_that_does_not_matter(synced):
    synced.moco.purchase["service_period_from"] = "2027-01-01"
    assert synced.sync()["action"] == "settled"


# --- changes in Moco ---------------------------------------------------------------

def test_change_is_carried_over_and_keeps_what_moco_does_not_know(synced):
    synced.order["notes"] += "<br />von Hand"
    synced.order["responsiblePersonId"] = 5
    synced.order["custom"] = synced.order["custom"].replace(
        "</values>", "<customField9>x</customField9></values>")
    result = synced.sync(changes={"items": [item(account="4000")],
                                  "due_date": None})
    assert result["action"] == "updated"
    order = synced.order
    assert order["items"][0]["taxCode"] == "VN1"
    assert order["dueDays"] == 0
    assert order["notes"].endswith("von Hand")
    assert order["responsiblePersonId"] == 5
    assert "<customField9>x</customField9>" in order["custom"]
    assert [a["fileId"] for a in order["attachments"]] == [1]
    assert synced.moco.comments == synced.telegram == []
    synced.clear()
    assert synced.sync()["action"] == "settled"


def test_changed_number_finds_the_document_by_moco_id(synced):
    synced.sync(changes={"identifier": "E270099"})
    assert synced.order["nr"] == "E270099"


def test_date_moved_to_another_year(synced):
    synced.sync(changes={"date": "2028-01-05", "due_date": None})
    # 2028 doesn't exist yet: reported, not created a second time.
    assert "Geschäftsjahr 2028 fehlt" in synced.telegram[0]
    assert synced.order["date"][:10] == "2027-01-15"


def test_paid_document_takes_a_new_account_but_no_new_total(synced):
    synced.cc.pay(synced.order["id"], 10.81)
    synced.order["statusId"] = PAID
    synced.order["isClosed"] = True
    assert synced.sync(changes={"items": [item(account="4000")]})[
        "action"] == "updated"
    assert synced.order["statusId"] == PAID
    result = synced.sync(changes={"gross_total": 12.0,
                                  "items": [item(gross=12.0)]})
    assert result["action"] == "kept"
    assert "schon bezahlt" in result["reasons"][0]
    assert synced.order["total"] == 10.81


@pytest.mark.parametrize("prepare, message", [
    (lambda w: w.order.update(statusId=ORDERED), "beauftragt"),
    (lambda w: w.order.update(statusId=CANCELLED), "storniert"),
    (lambda w: w.cc.periods[2]["closedMonthIds"].append("2027-01"),
     "01.2027 ist in CashCtrl abgeschlossen"),
    (lambda w: w.order["items"][0].update(allocations=[{"share": 1}]),
     "Kostenstellen"),
])
def test_blocked_change_is_flagged_not_written(synced, prepare, message):
    prepare(synced)
    result = synced.sync(changes={"title": "Neu"})
    assert result["action"] == "kept"
    assert message in result["reasons"][0]
    assert synced.cc.writes == []
    assert synced.tags == ["CashCtrl prüfen"]
    assert message in synced.moco.comments[0]
    assert synced.telegram[0].startswith("⚠️ Ausgabe E270001")
    assert f"/#order/document?id={synced.order['id']}" in synced.telegram[0]
    assert "Moco «Neu (T-1)», CashCtrl «Büromaterial (T-1)»" in (
        synced.telegram[0])


def test_invoice_turned_into_credit_note(synced):
    result = synced.sync(changes={"gross_total": -10.81,
                                  "items": [item(gross=-10.81)]})
    assert "Gutschrift" in result["reasons"][0]


def test_supplier_changed(synced):
    """Address and account of the document still point to the old person."""
    old = synced.cc.persons[synced.order["associateId"]]
    synced.moco.get_company = lambda company_id: company(
        id=43, name="Beispiel GmbH")
    result = synced.sync(changes={"company": {"id": 43}, "iban": OTHER_IBAN})
    assert result["action"] == "updated"
    new = synced.cc.persons[synced.order["associateId"]]
    assert (old["nr"], new["nr"]) == ("MOCO-42", "MOCO-43")
    document = synced.cc.documents[synced.order["id"]]
    assert document["recipientAddressId"] == new["addresses"][0]["id"]
    assert document["recipientBankAccountId"] == new["bankAccounts"][0]["id"]
    assert synced.tags == ["CashCtrl"]


def test_supplier_of_a_paid_document_cannot_change(synced):
    synced.cc.pay(synced.order["id"], 10.81)
    synced.moco.get_company = lambda company_id: company(id=43)
    assert "schon bezahlt" in synced.sync(
        changes={"company": {"id": 43}})["reasons"][0]


# --- corrections by hand -------------------------------------------------------------

def test_correction_alone_is_silent(synced):
    synced.order["items"][0]["accountId"] = ACCOUNTS["4000"]
    assert synced.sync()["action"] == "settled"
    # Someone saves the purchase in Moco without changing what is synced.
    synced.moco.purchase["service_period_from"] = "2027-01-01"
    synced.sync()
    assert synced.cc.writes == synced.telegram == synced.moco.comments == []
    assert synced.tags == ["CashCtrl"]


def test_correction_is_silent_even_if_the_document_is_read(synced):
    """«CashCtrl prüfen» for another reason must not turn it into a conflict."""
    synced.order["items"][0]["accountId"] = ACCOUNTS["4000"]
    synced.moco.purchase["tags"] = ["CashCtrl prüfen"]
    assert synced.sync()["action"] == "unchanged"
    assert synced.cc.writes == synced.telegram == []
    assert synced.order["items"][0]["accountId"] == ACCOUNTS["4000"]
    assert synced.tags == ["CashCtrl"]


@pytest.mark.parametrize("correct, difference", [
    (lambda w: w.cc.documents[w.order["id"]].update(
        recipientBankAccountId=w.other_account()), "IBAN: Moco «CH93…2957»"),
    (lambda w: w.order["items"][0].update(grossTotal=99.0), "Betrag"),
    (lambda w: w.cc.documents[w.order["id"]].update(
        customReference="RF18539007547034"), "Zahlungsreferenz"),
    (lambda w: w.cc.persons[w.order["associateId"]].update(nr="MOCO-43"),
     "Person"),
    (lambda w: w.order.update(statusId=CANCELLED), "storniert"),
])
def test_correction_that_changes_the_payment_stays_flagged(synced, correct,
                                                           difference):
    """The daily reconciliation sets the label; a webhook without a change
    in Moco must not take it away."""
    correct(synced)
    synced.clear()
    synced.moco.purchase["tags"] = ["CashCtrl prüfen"]
    result = synced.sync()
    assert result["action"] == "kept"
    assert difference in " ".join(result["reasons"])
    assert synced.cc.writes == []
    assert synced.tags == ["CashCtrl prüfen"]
    synced.clear()
    synced.sync()
    assert synced.telegram == synced.moco.comments == []


def test_payment_correction_is_solved_once_moco_agrees(synced):
    synced.cc.documents[synced.order["id"]].update(
        recipientBankAccountId=synced.other_account())
    synced.clear()
    synced.moco.purchase["tags"] = ["CashCtrl prüfen"]
    synced.sync(changes={"iban": OTHER_IBAN})
    assert synced.tags == ["CashCtrl"]
    assert synced.moco.comments[0].startswith("Erledigt")


def test_document_deleted_in_cashctrl(synced):
    synced.cc.orders.clear()
    # Our own payment or label triggers a webhook: not recreated.
    result = synced.sync(by_api=True)
    assert "gelöscht" in result["reasons"][0]
    assert synced.cc.writes == []
    assert synced.tags == ["CashCtrl prüfen"]
    assert synced.telegram[0].startswith(
        "⚠️ Ausgabe E270001 ist nicht in CashCtrl")
    synced.sync(by_api=True)
    assert synced.cc.orders == {} and len(synced.telegram) == 1
    # A person saves the purchase in Moco.
    assert synced.sync()["action"] == "created"
    assert synced.tags == ["CashCtrl"]


def test_corrected_document_whose_supplier_gets_a_moco_number(synced):
    synced.order["items"][0]["accountId"] = ACCOUNTS["4000"]
    synced.moco.company["identifier"] = "K0042"
    assert synced.sync()["action"] == "unchanged"
    assert synced.cc.writes == synced.telegram == []


def test_conflict_is_solved_by_taking_the_change_in_moco_back(synced):
    synced.order["items"][0]["accountId"] = ACCOUNTS["4000"]
    synced.sync(changes={"title": "Neu"})
    assert synced.tags == ["CashCtrl prüfen"]
    synced.clear()
    synced.sync(changes={"title": "Büromaterial.pdf"})
    assert synced.tags == ["CashCtrl"]
    assert synced.moco.comments[0].startswith("Erledigt")
    assert synced.cc.writes == synced.telegram == []


def test_change_in_moco_after_a_correction_is_a_conflict(synced):
    synced.order["items"][0]["accountId"] = ACCOUNTS["4000"]
    result = synced.sync(changes={"title": "Neu"})
    assert result["action"] == "kept"
    assert "von Hand geändert" in result["reasons"][0]
    assert "Position 1, Konto: Moco «6500», CashCtrl «4000»" in (
        result["reasons"])
    assert synced.cc.writes == []


def test_solved_once_moco_agrees(synced):
    synced.order["items"][0].update(accountId=ACCOUNTS["4000"], taxCode="VN1")
    synced.sync(changes={"title": "Neu"})
    assert synced.tags == ["CashCtrl prüfen"]
    synced.clear()
    result = synced.sync(changes={"title": "Büromaterial",
                                  "items": [item(account="4000")]})
    assert result["action"] == "unchanged"
    assert synced.tags == ["CashCtrl"]
    assert synced.moco.comments[0].startswith("Erledigt")
    # The checksum was renewed, so the next change goes through.
    assert synced.sync(changes={"title": "Neu"})["action"] == "updated"


def test_same_message_is_not_repeated_within_ten_minutes(world):
    supplier = world.moco.purchase["company"]
    world.sync(changes={"company": None})
    assert len(world.telegram) == len(world.moco.comments) == 1
    for by_api in (True, False):
        world.moco.now += timedelta(minutes=4)
        world.sync(by_api=by_api)
    assert len(world.telegram) == len(world.moco.comments) == 1
    # Silence in Telegram must not look like success.
    world.moco.now += timedelta(minutes=2)
    world.sync()
    assert len(world.telegram) == len(world.moco.comments) == 2
    world.sync(changes={"company": supplier})
    assert world.moco.comments[-1].startswith("Erledigt")
    # Solved in between: a new case, however soon.
    world.sync(changes={"company": None})
    assert len(world.telegram) == 3


def test_another_reason_is_reported_at_once(world):
    world.sync(changes={"company": None})
    world.sync(changes={"currency": "EUR"})
    assert "EUR" in world.telegram[1]
    world.sync(changes={"currency": "CHF"})
    assert len(world.telegram) == 3


def test_message_is_repeated_if_the_comments_cannot_be_read(world):
    world.sync(changes={"company": None})
    world.moco.history = urlerror.URLError("unreachable")
    world.sync()
    assert len(world.telegram) == 2


def test_documents_without_checksum_are_never_touched(synced):
    synced.order["custom"] = None
    result = synced.sync(changes={"title": "Neu"})
    assert result["skipped"] == "not_from_sync"
    assert synced.cc.writes == synced.telegram == synced.moco.comments == []


def test_number_belongs_to_another_moco_record(synced):
    synced.order["custom"] = synced.order["custom"].replace(">900<", ">901<")
    result = synced.sync(changes={"title": "Neu"})
    assert "anderen Beleg" in result["reasons"][0]


def test_supplier_gets_a_moco_number(synced):
    person_id = synced.order["associateId"]
    synced.moco.company["identifier"] = "K0042"
    assert synced.sync(changes={"title": "Neu"})["action"] == "updated"
    assert synced.cc.persons[person_id]["nr"] == "K0042"
    assert synced.order["associateId"] == person_id


def test_renumbered_person_is_no_correction_by_hand(synced):
    synced.cc.persons[synced.order["associateId"]]["nr"] = "K0042"
    synced.moco.company["identifier"] = "K0042"
    synced.order["statusId"] = PAID
    synced.order["isClosed"] = True
    assert synced.sync(changes={"title": "Neu"})["action"] == "updated"


# --- duplicates ------------------------------------------------------------------------

def test_parallel_run_right_before_create(world):
    """The last search finds what the other run created meanwhile."""
    original, calls = world.cc.find_orders, []
    world.sync()
    other = dict(world.cc.orders)
    world.cc.orders = {}
    world.clear()

    def find(order_type, field, value, period):
        calls.append(field)
        if len(calls) == 5:  # 2× number, 2× moco-id, then the last search
            world.cc.orders = other
        return original(order_type, field, value, period)

    world.cc.find_orders = find
    world.moco.purchase["tags"] = []
    assert world.sync()["action"] == "unchanged"
    assert world.cc.written("create_order") == []


def test_later_of_two_parallel_runs_reports(world):
    world.sync()
    first = dict(world.order)
    world.cc.orders = {}
    world.moco.purchase["tags"] = []
    world.clear()
    world.cc.before_create = lambda: world.cc.orders.update(
        {first["id"]: first})
    result = world.sync()
    assert result["action"] == "duplicate"
    assert world.tags == ["CashCtrl prüfen"]
    assert world.telegram[0].startswith("❌ Ausgabe E270001 ist in CashCtrl "
                                        "doppelt")
    assert f"Id {max(result['order_ids'])} in CashCtrl löschen" in (
        world.telegram[0])
    for order_id in result["order_ids"]:
        assert f"/#order/document?id={order_id}" in world.telegram[0]


def test_earlier_of_two_parallel_runs_stays_silent(world):
    def other_run_is_faster_to_answer():
        world.cc.before_create = lambda: None
        world.cc.orders[9999] = {"id": 9999, "nr": "E270001", "open": 10.81,
                                 "total": 10.81, "date": "2027-01-15",
                                 "custom": None, "attachments": []}

    world.cc.before_create = other_run_is_faster_to_answer
    assert world.sync()["action"] == "duplicate"
    assert world.telegram == world.moco.comments == world.tags == []


def test_existing_duplicate_is_not_changed_and_the_paid_one_stays(synced):
    later = synced.second_order()
    synced.cc.pay(later, 10.81)
    result = synced.sync(changes={"title": "Neu"})
    assert result["action"] == "duplicate"
    assert synced.cc.writes == []
    assert f"Id {min(result['order_ids'])} in CashCtrl löschen" in (
        synced.telegram[0])


def test_solved_after_one_was_deleted(synced):
    later = synced.second_order()
    synced.sync(changes={"title": "Neu"})
    del synced.cc.orders[later]
    synced.clear()
    synced.sync()
    assert synced.tags == ["CashCtrl"]
    assert synced.moco.comments[0].startswith("Erledigt")


def test_paid_document_of_the_previous_year_is_found(synced):
    synced.order["date"] = "2026-12-30 00:00:00.0"
    synced.cc.pay(synced.order["id"], 10.81)
    synced.sync(changes={"title": "Neu"})
    assert len(synced.cc.orders) == 1


# --- interrupted runs ---------------------------------------------------------------------

def test_retry_after_an_interrupted_run_completes_the_document(world):
    world.moco.purchase.update(iban=QR_IBAN, reference=QR_REFERENCE)
    world.cc.fail["update_order_document"] = [urlerror.URLError("down")]
    with pytest.raises(urlerror.URLError):
        world.sync()
    assert world.tags == []
    result = world.sync()
    assert result["action"] == "unchanged"
    document = world.cc.read_order_document(world.order["id"])
    assert document["customReference"] == QR_REFERENCE
    assert world.order["attachments"]
    assert world.tags == ["CashCtrl"]
    assert len(world.moco.comments) == 1


def test_rejected_create_is_an_error(world):
    world.cc.fail["create_order"] = [CashCtrlRejected("x", "nein")]
    with pytest.raises(CashCtrlRejected):
        world.sync()


def test_missing_attachment_is_flagged_and_caught_up(world):
    world.moco.file = urlerror.HTTPError("https://x?sig=secret", 500, "m", {},
                                         io.BytesIO(b""))
    result = world.sync()
    assert "Der Anhang fehlt (HTTP 500)" in result["problems"]
    assert "secret" not in world.telegram[0] + world.moco.comments[0]
    assert world.tags == ["CashCtrl prüfen"]
    world.moco.file = b"\xff\xd8\xff photo"
    world.sync()
    assert world.cc.files[0][1] == "image/jpeg"
    assert world.tags == ["CashCtrl"]


def test_unknown_file_type(world):
    world.moco.file = b"<html>"
    assert "weder PDF" in world.sync()["problems"][0]


def test_rejected_payment_details_are_flagged(world):
    world.cc.fail["update_order_document"] = [CashCtrlRejected("x", "nein")]
    result = world.sync(changes={"iban": QR_IBAN, "reference": QR_REFERENCE})
    assert "IBAN oder Zahlungsreferenz" in result["problems"][0]


def test_wrong_total_in_cashctrl_is_flagged(world):
    original = world.cc.read_order
    world.cc.read_order = lambda i: {**original(i), "total": 10.80}
    assert "Total in CashCtrl ist 10.80 statt 10.81" in (
        world.sync()["problems"][0])


def test_new_document_that_owes_less_than_its_total_is_flagged(world):
    original = world.cc.read_order
    world.cc.read_order = lambda i: {**original(i), "open": 10.0}
    assert "Offen sind in CashCtrl 10.00 statt 10.81" in (
        world.sync()["problems"][0])


# --- skipped and refused ---------------------------------------------------------------------

@pytest.mark.parametrize("changes, reason", [
    ({"tags": ["Test"]}, "test_tag_filter"),
    ({"tags": ["OCR", "review pending"]}, "review_pending"),
    ({"date": "2026-12-31"}, "before_start_date"),
    ({"gross_total": 0.0}, "zero_total"),
])
def test_routine_skips_are_silent(world, changes, reason):
    assert world.sync(changes=changes) == {"skipped": reason}
    assert world.telegram == world.moco.comments == world.cc.writes == []


def test_deleted_meanwhile(world):
    world.moco.purchase = urlerror.HTTPError("https://x", 404, "m", {},
                                             io.BytesIO(b""))
    assert world.service().sync({"id": 900}) == {
        "skipped": "purchase_not_found"}


def test_skipping_a_document_that_is_already_there_is_reported(synced):
    synced.sync(changes={"tags": ["CashCtrl", "Test"]})
    synced.sync(changes={"tags": ["CashCtrl", "Review pending"]})
    assert ["Label «Test»" in synced.telegram[0],
            "Review pending" in synced.telegram[1]] == [True, True]


def test_test_deployment_ignores_real_documents(synced):
    assert synced.sync(mode="only") == {"skipped": "test_tag_filter"}
    assert synced.telegram == []


@pytest.mark.parametrize("changes, reason", [
    ({"items": [item(account=None)]}, "Position 1 hat kein Konto"),
    ({"items": [item(account="6999")]}, "Konto «6999» fehlt"),
    ({"company": None}, "Der Lieferant fehlt"),
])
def test_untransferable_purchase(world, changes, reason):
    result = world.sync(changes=changes)
    assert reason in result["reasons"][0]
    assert world.cc.writes == [] and world.cc.persons == {}
    assert world.tags == ["CashCtrl prüfen"]
    assert reason in world.telegram[0]
    world.sync(changes={"items": [item()],
                        "company": {"id": 42, "name": "Muster AG"}})
    assert world.tags == ["CashCtrl"]


def test_closed_month_refuses_new_documents(world):
    world.cc.periods[2]["closedMonthIds"] = ["2027-01"]
    result = world.sync()
    assert "01.2027" in result["reasons"][0]
    assert world.cc.persons == {}
    assert "ist nicht in CashCtrl" in world.telegram[0]


# --- hints ---------------------------------------------------------------------------------------

def test_text_for_the_supplier_is_reported_once(world):
    world.sync(changes={"info": "Kunde 7"})
    assert world.tags == ["CashCtrl"]
    assert "Kunde 7" in world.telegram[0]
    assert "Kunde 7" in world.moco.comments[0]
    world.clear()
    world.sync(changes={"title": "Neu"})
    assert world.telegram == []
    world.sync(changes={"info": "Kunde 8"})
    assert "Kunde 8" in world.telegram[0]


def test_additional_iban_is_reported_at_once(synced):
    synced.sync(changes={"iban": OTHER_IBAN})
    assert "DE89…3000" in synced.telegram[0]
    document = synced.cc.read_order_document(synced.order["id"])
    assert document["recipientIban"] == OTHER_IBAN


# --- private payments -------------------------------------------------------------------------------

CARD = {"payment_method": "credit_card", "iban": None,
        "payments": [{"id": 55, "date": "2027-01-16", "total": 10.81}]}


def test_private_payment_is_booked_once_and_closes_the_document(world):
    world.sync(changes=CARD)
    assert world.cc.written("payment") == [{
        "accountId": ACCOUNTS["2110"], "amount": "10.81",
        "date": "2027-01-16", "reference": "Moco-Zahlung 55",
        "description": "E270001 privat bezahlt"}]
    assert world.order["statusId"] == PAID
    assert world.tags == ["CashCtrl"]
    world.clear()
    assert world.sync()["action"] == "settled"
    world.sync(changes={"title": "Neu"})
    assert world.cc.written("payment") == []


def test_payment_added_later_in_moco(world):
    result = world.sync(changes={**CARD, "payments": []})
    assert "keine Zahlung erfasst" in result["problems"][0]
    world.sync(changes=CARD)
    assert world.order["statusId"] == PAID
    assert world.tags == ["CashCtrl"]


def test_interrupted_payment_is_not_booked_twice(world):
    original = world.cc.create_book_entry

    def booked_but_no_answer(order_id, fields):
        original(order_id, fields)
        raise urlerror.URLError("timeout")

    world.cc.create_book_entry = booked_but_no_answer
    with pytest.raises(urlerror.URLError):
        world.sync(changes=CARD)
    world.cc.create_book_entry = original
    world.sync()
    assert len(world.cc.written("payment")) == 1
    assert world.order["statusId"] == PAID


@pytest.mark.parametrize("changes, message", [
    ({"user": {"id": 8}}, "kein Kontokorrent"),
    ({"payments": [{"id": 1, "date": "2027-01-16", "total": 99.0}]},
     "höher als der offene Betrag"),
    ({"gross_total": -10.81, "items": [item(gross=-10.81)]},
     "Rückerstattung"),
])
def test_payment_that_cannot_be_booked(world, changes, message):
    result = world.sync(changes={**CARD, **changes})
    assert message in result["problems"][0]
    assert world.cc.written("payment") == []
    assert world.tags == ["CashCtrl prüfen"]


# --- feedback and delete ------------------------------------------------------------------------------

def test_refused_label_does_not_cause_comments(world):
    world.moco.tag_error = urlerror.HTTPError("https://x", 422, "m", {},
                                              io.BytesIO(b"no"))
    assert world.sync()["action"] == "created"
    assert world.moco.comments == []


def test_deleted_in_moco(synced):
    result = synced.service().sync_deleted({"id": 900})
    assert result["action"] == "deleted_in_moco"
    assert "E270001 ist in Moco gelöscht" in synced.telegram[0]
    assert synced.cc.writes == synced.moco.comments == []
    assert synced.service().sync_deleted({"id": 1}) == {
        "skipped": "not_in_cashctrl"}
