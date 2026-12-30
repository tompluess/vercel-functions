"""CashCtrlInvoiceSyncService together with the real order writer, person
service and id resolver, on top of an in-memory CashCtrl and Moco. What it
shares with the expense sync is tested there. All data is made up."""

from datetime import date, datetime, timedelta, timezone
from urllib import error as urlerror

import pytest

from api.cashctrl_id_resolver import CashCtrlIdResolver
from api.cashctrl_invoice_sync_service import CashCtrlInvoiceSyncService
from api.cashctrl_order_writer import CashCtrlOrderWriter
from api.cashctrl_person_service import CashCtrlPersonService
from api.moco_feedback_service import MocoFeedbackService
from api.moco_test_tag_filter import MocoTestTagFilter
from tests.cashctrl_data import customer, invoice, invoice_item, project
from tests.cashctrl_fake import (
    ACCOUNTS,
    ARTICLES,
    CUSTOMER_CATEGORY,
    SALES_CANCELLED,
    SALES_OPEN,
    FakeCashCtrl,
)


class World:
    """Plays MocoClient, MocoInvoiceClient and Telegram as well."""

    def __init__(self):
        self.cc = FakeCashCtrl()
        self.invoice, self.project = invoice(), project("Wartung")
        self.pdf = b"%PDF-1.4 a"
        self.comments, self.telegram = [], []
        self.now = datetime(2027, 1, 20, 9, 0, tzinfo=timezone.utc)

    def get_invoice(self, invoice_id):
        assert invoice_id == self.invoice["id"]
        return self.invoice

    def download_pdf(self, invoice_id):
        if isinstance(self.pdf, Exception):
            raise self.pdf
        return self.pdf

    def get_company(self, company_id):
        assert company_id == 42
        return customer()

    def get_project(self, project_id):
        assert project_id == 5
        return self.project

    def add_tags(self, record_type, record_id, tags):
        assert record_type == "Invoice"
        self.invoice["tags"] = [*self.invoice["tags"], *tags]

    def remove_tags(self, record_type, record_id, tags):
        self.invoice["tags"] = [t for t in self.invoice["tags"]
                                if t not in tags]

    def post_comment(self, *, commentable_id, commentable_type, text):
        assert commentable_type == "Invoice"
        self.comments.insert(0, {"text": text, "created_at":
                                 self.now.strftime("%Y-%m-%dT%H:%M:%SZ")})

    def list_comments(self, *, commentable_id, commentable_type):
        return self.comments

    def notify(self, text):
        self.telegram.append(text)

    def service(self, *, mode=None, by_api=False, excluded=()):
        ids = CashCtrlIdResolver(self.cc)
        return CashCtrlInvoiceSyncService(
            orders=CashCtrlOrderWriter(api=self.cc, ids=ids),
            persons=CashCtrlPersonService(api=self.cc, ids=ids,
                                          moco_subdomain="example"),
            moco=self, invoices=self,
            feedback=MocoFeedbackService(
                moco=self, telegram=self, subdomain="example",
                record_type="Invoice", now=lambda: self.now),
            cashctrl_url="https://example.cashctrl.com/",
            sync_from=date(2027, 1, 1),
            excluded_customer_ids=frozenset(excluded),
            test_tag_filter=MocoTestTagFilter(mode), by_api=by_api)

    def sync(self, *, changes=None, **options):
        self.invoice.update(changes or {})
        return self.service(**options).sync({"id": self.invoice["id"]})

    def later(self):
        self.now += timedelta(hours=1)

    @property
    def order(self):
        assert len(self.cc.orders) == 1
        return next(iter(self.cc.orders.values()))

    @property
    def tags(self):
        return self.invoice["tags"]


@pytest.fixture
def world():
    return World()


HIGHER = {"net_total": 200.0, "gross_total": 216.2,
          "items": [invoice_item(net=200.0)]}


def test_new_invoice(world):
    assert world.sync()["action"] == "created"
    order = world.order
    assert (order["nr"], order["total"], order["accountId"],
            order["statusId"]) == ("R270001", 108.1, ACCOUNTS["1100"],
                                   SALES_OPEN)
    line, = order["items"]
    assert (line["accountId"], line["taxCode"], line["inventoryId"],
            line["articleNr"]) == (ACCOUNTS["3450"], "UN1",
                                   ARTICLES["WART"], "WART")
    person = world.cc.persons[order["associateId"]]
    assert (person["nr"], person["isCustomer"], person["categoryId"]) == (
        "K-10", True, CUSTOMER_CATEGORY)
    assert world.cc.documents[order["id"]]["customReference"] == (
        "RF18539007547034")
    assert world.cc.files == [("R270001 Muster AG.pdf", "application/pdf",
                               b"%PDF-1.4 a")]
    assert world.tags == ["CashCtrl"]
    assert "invoices/700" in order["notes"]
    assert world.comments[0]["text"].startswith("Rechnung R270001 ist in")
    assert world.telegram == []


def test_account_without_article(world):
    world.project = project("Energie-Management")
    world.sync()
    line, = world.order["items"]
    assert line["accountId"] == ACCOUNTS["3410"]
    assert "inventoryId" not in line


def test_second_webhook_writes_nothing(world):
    world.sync()
    world.cc.writes.clear()
    assert world.sync(changes={"status": "overdue"})["action"] == "settled"
    assert world.cc.writes == []
    assert len(world.cc.files) == 1


def test_change_brings_the_new_pdf_and_keeps_other_files(world):
    world.sync()
    world.cc.orders[world.order["id"]]["attachments"].append(
        {"fileId": 99, "name": "scan.pdf"})
    world.pdf = b"%PDF-1.4 b"
    assert world.sync(changes=HIGHER)["action"] == "updated"
    assert world.order["total"] == 216.2
    assert [a["fileId"] for a in world.order["attachments"]] == [2, 99]
    assert world.tags == ["CashCtrl"]


@pytest.mark.parametrize("error", [urlerror.URLError("weg"), None])
def test_missing_pdf_is_reported_and_made_up_for(world, error):
    world.sync()
    world.pdf = error or b"<html>"
    result = world.sync(changes=HIGHER)
    assert "PDF" in result["problems"][0]
    assert world.order["attachments"] == []
    assert world.tags == ["CashCtrl prüfen"]
    world.pdf = b"%PDF-1.4 b"
    assert world.sync()["action"] == "unchanged"
    assert [a["fileId"] for a in world.order["attachments"]] == [2]
    assert world.tags == ["CashCtrl"]


def test_run_interrupted_before_the_new_pdf(world):
    """The label still says that all is well; the missing file doesn't."""
    world.sync()
    original = world.cc.read_order_document
    calls = []

    def breaks_after_the_write(order_id):
        calls.append(order_id)
        if len(calls) == 2:
            raise urlerror.URLError("weg")
        return original(order_id)

    world.cc.read_order_document = breaks_after_the_write
    with pytest.raises(urlerror.URLError):
        world.sync(changes=HIGHER)
    world.cc.read_order_document = original
    assert world.tags == ["CashCtrl"]
    world.sync()
    assert [a["fileId"] for a in world.order["attachments"]] == [2]


def test_default_account_is_mentioned_once(world):
    world.project = project("Contracting")
    world.sync()
    assert len(world.telegram) == 1
    assert "verbucht auf 3210" in world.telegram[0]
    assert world.tags == ["CashCtrl"]
    world.sync()
    world.sync(changes={"due_date": "2027-03-01"})
    assert len(world.telegram) == 1


def test_paid_document_takes_another_account_but_no_other_total(world):
    world.sync()
    world.cc.pay(world.order["id"], 108.1)
    world.project = project("Auftrag")
    assert world.sync()["action"] == "updated"
    assert world.order["items"][0]["accountId"] == ACCOUNTS["3210"]
    result = world.sync(changes=HIGHER)
    assert result["action"] == "kept"
    assert "schon bezahlt" in result["reasons"][0]
    assert world.tags == ["CashCtrl prüfen"]


def test_corrections_by_hand(world):
    """Account, article and reference are the accountant's business, the
    total isn't."""
    world.sync()
    world.tags.clear()  # so that the run doesn't stop at the first look
    line = world.order["items"][0]
    line.update(accountId=ACCOUNTS["3210"], articleNr="PV")
    world.cc.documents[world.order["id"]]["customReference"] = "123"
    assert world.sync()["action"] == "unchanged"
    assert line["accountId"] == ACCOUNTS["3210"]
    assert world.telegram == []
    world.tags.clear()
    line["grossTotal"] = 100.0
    assert world.sync()["action"] == "kept"
    assert "von Hand geändert" in world.telegram[0]


def test_other_article_alone_is_no_difference(world):
    world.sync()
    world.tags.clear()
    world.order["items"][0]["articleNr"] = "PV"
    world.cc.writes.clear()
    assert world.sync()["action"] == "unchanged"
    assert world.cc.writes == []


def test_cancelled_in_cashctrl(world):
    world.sync()
    world.cc.update_order_status(world.order["id"], SALES_CANCELLED)
    world.tags.clear()
    assert world.sync()["action"] == "kept"
    assert "storniert" in world.telegram[0]


def test_duplicate_names_the_risk_for_revenue(world):
    world.sync()
    world.cc.orders[9000] = {**world.order, "id": 9000}
    assert world.sync()["action"] == "duplicate"
    assert "Umsatz und MWST" in world.telegram[0]


def test_negative_total_is_reported(world):
    result = world.sync(changes={"net_total": -100.0, "gross_total": -108.1,
                                 "items": [invoice_item(net=-100.0)]})
    assert result["skipped"] == "not_transferable"
    assert world.cc.orders == {} and world.cc.persons == {}
    assert world.tags == ["CashCtrl prüfen"]


# --- filter --------------------------------------------------------------------

@pytest.mark.parametrize("changes, reason", [
    ({"status": "draft", "identifier": None}, "status_not_sent"),
    ({"status": "created"}, "status_not_sent"),
    ({"date": "2026-12-31"}, "before_start_date"),
    ({"gross_total": 0.0}, "zero_total"),
    ({"customer_id": 77}, "excluded_customer"),
    ({"tags": ["Test"]}, "test_tag_filter"),
    ({"status": "ignored", "reversed": True}, "ignored")])
def test_silent_skips(world, changes, reason):
    assert world.sync(changes=changes, excluded=[77]) == {"skipped": reason}
    assert world.cc.orders == {}
    assert world.telegram == [] and world.comments == []


@pytest.mark.parametrize("status", ["sent", "overdue", "partially_paid",
                                    "paid"])
def test_transferred_statuses(world, status):
    assert world.sync(changes={"status": status})["action"] == "created"


def test_back_to_draft_is_reported(world):
    world.sync()
    assert world.sync(changes={"status": "created"})["skipped"]
    assert "wird aber nicht mehr abgeglichen" in world.telegram[0]


# --- cancelled in Moco ---------------------------------------------------------

def test_cancelled_invoice_is_reported_until_the_label_is_gone(world):
    world.sync()
    result = world.sync(changes={"status": "ignored", "reversed": True})
    assert result == {"skipped": "ignored"}
    assert "in CashCtrl aber noch vorhanden" in world.telegram[0]
    assert world.tags == ["CashCtrl prüfen"]
    world.sync()
    assert len(world.telegram) == 1  # within ten minutes
    world.later()
    world.sync()
    assert len(world.telegram) == 2
    world.tags.clear()
    world.later()
    world.sync()
    assert len(world.telegram) == 2
    assert world.order["statusId"] == SALES_OPEN


REVERSAL = {"id": 701, "identifier": "R270002", "status": "ignored",
            "reversal": True, "reversed_invoice_id": 700, "tags": [],
            "net_total": -100.0, "gross_total": -108.1,
            "items": [invoice_item(net=-100.0)]}


def test_reversal_is_reported_until_someone_took_care_of_it(world):
    world.sync()
    original_id = world.order["id"]
    world.invoice = invoice(**REVERSAL)
    assert world.sync() == {"skipped": "reversal"}
    assert len(world.cc.orders) == 1
    assert "Stornorechnung R270002" in world.telegram[0]
    assert f"id={original_id}" in world.telegram[0]
    assert world.tags == ["CashCtrl prüfen"]
    world.tags.append("CashCtrl")
    world.later()
    world.sync()
    assert len(world.telegram) == 1


def test_reversal_of_an_invoice_the_sync_does_not_know(world):
    world.invoice = invoice(**REVERSAL)
    world.sync()
    assert "stammt nicht vom Sync" in world.telegram[0]


# --- deleted -------------------------------------------------------------------

def test_deleted_in_moco(world):
    world.sync()
    result = world.service().sync_deleted({"id": 700})
    assert result["action"] == "deleted_in_moco"
    assert "Rechnung R270001 ist in Moco gelöscht" in world.telegram[0]
    assert len(world.cc.orders) == 1


def test_deleted_in_cashctrl_is_not_recreated_by_our_own_label(world):
    world.sync()
    world.cc.orders.clear()
    assert world.sync(by_api=True)["action"] == "kept"
    assert world.sync()["action"] == "created"
