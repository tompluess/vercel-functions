"""Unit tests for CashCtrlInvoiceMapper. All data is made up."""

from decimal import Decimal

import pytest

from api.cashctrl_errors import NotTransferable
from api.cashctrl_invoice_mapper import CashCtrlInvoiceMapper
from tests.cashctrl_data import customer, invoice, invoice_item, project


def mapped(labels=("Wartung",), **changes):
    return CashCtrlInvoiceMapper().map(invoice(**changes), customer(),
                                       project(*labels))


def lines(**changes):
    return [(x.name, x.amount) for x in mapped(**changes).order.lines]


def reasons(**changes):
    with pytest.raises(NotTransferable) as caught:
        mapped(**changes)
    return caught.value.reasons


def test_document():
    result = mapped()
    order = result.order
    assert (order.kind, order.nr, order.date, order.due_days, order.person_nr,
            order.description, order.reference, order.iban) == (
        "sales_invoice", "R270001", "2027-01-15", 30, "K-10", "Wartung 2027",
        "RF18539007547034", "")
    line, = order.lines
    assert (line.account_no, line.name, line.amount, line.tax_code,
            line.article_nr) == ("3450", "Montage", "108.10", "UN1", "WART")
    assert result.remarks == ()


def test_only_regular_items_count():
    assert lines(items=[
        {"type": "title", "title": "Arbeiten"}, invoice_item(),
        invoice_item("Option", 50.0, optional=True),
        invoice_item("Inklusive", 0.0),
        {"type": "subtotal", "title": "Zwischentotal", "net_total": 100.0},
    ]) == [("Montage", "108.10")]


def test_total_is_split_and_the_largest_item_takes_the_rest():
    # 33.33 × 1.081 = 36.03 each; Moco rounds the total to 5 centimes.
    result = lines(net_total=100.0, gross_total=108.1, items=[
        invoice_item("A", 33.33), invoice_item("B", 33.34),
        invoice_item("C", 33.33)])
    assert result == [("A", "36.03"), ("B", "36.04"), ("C", "36.03")]


@pytest.mark.parametrize("nets, gross", [
    ([10.01, 20.02, 30.03], 64.9), ([0.01, 999.99], 1081.0),
    ([12.35] * 25, 333.75)])
def test_total_always_matches_moco(nets, gross):
    result = lines(net_total=round(sum(nets), 2), gross_total=gross,
                   items=[invoice_item(str(n), net)
                          for n, net in enumerate(nets)])
    assert sum(Decimal(a) for _, a in result) == Decimal(str(gross))


def test_discount_is_included():
    assert lines(discount=10.0, net_total=90.0, gross_total=97.3, items=[
        invoice_item("A", 60.0), invoice_item("B", 40.0)]) == [
        ("A", "58.38"), ("B", "38.92")]


def test_deductions_are_booked_as_one_line():
    assert lines(net_total=70.0, gross_total=75.65, items=[
        invoice_item("Anlage", 100.0), invoice_item("Akonto", -30.0)]) == [
        ("Wartung 2027", "75.65")]


def test_items_that_do_not_add_up_are_reported():
    assert "Positionen ergeben netto 100.00" in reasons(net_total=120.0)[0]
    assert reasons(items=[])


@pytest.mark.parametrize("labels, tags, account, article", [
    (("Stromproduktion",), [], "3010", "STROM"),
    (("Stromproduktion",), ["Systemdienstleistung"], "3050", "SDL"),
    ((), ["Systemdienstleistung"], "3050", "SDL"),
    (("Systemdienstleistung",), [], "3050", "SDL"),
    (("Energie-Management",), [], "3410", ""),
    (("Stromproduktion", "Auftrag"), [], "3210", "PV")])
def test_account_and_article(labels, tags, account, article):
    line, = mapped(labels, tags=tags).order.lines
    assert (line.account_no, line.article_nr) == (account, article)


def test_default_account_is_mentioned():
    result = mapped(("Contracting",))
    assert result.order.lines[0].account_no == "3210"
    assert "Kein Projekt-Label" in result.remarks[0]
    without = CashCtrlInvoiceMapper().map(invoice(), customer(), None)
    assert without.order.lines[0].account_no == "3210"
    assert "kein Projekt" in without.remarks[0]


def test_missing_reference_is_mentioned():
    result = mapped(creditor_reference="RF00539007547034")
    assert result.order.reference == ""
    assert "RF-Referenz" in result.remarks[0]


def test_zero_rate():
    line, = mapped(tax=0.0, vat={"tax": 0.0}, gross_total=100.0).order.lines
    assert (line.amount, line.tax_code) == ("100.00", "UNO")


def test_all_reasons_at_once():
    with pytest.raises(NotTransferable) as caught:
        CashCtrlInvoiceMapper().map(
            invoice(currency="EUR", tax=2.6, vat={"tax": 2.6},
                    net_total=-100.0, gross_total=-102.6,
                    items=[invoice_item(net=-100.0)]), None, None)
    text = " ".join(caught.value.reasons)
    assert len(caught.value.reasons) == 4
    for part in ("Kunde fehlt", "EUR", "negativ", "2.6%"):
        assert part in text
