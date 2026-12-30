"""Unit tests for CashCtrlExpenseMapper. All data is made up."""

import pytest

from api.cashctrl_errors import NotTransferable
from api.cashctrl_expense_mapper import CashCtrlExpenseMapper
from tests.cashctrl_data import QR_IBAN, QR_REFERENCE, company, item, purchase


def mapped(**changes):
    return CashCtrlExpenseMapper().map(purchase(**changes), company())


def reasons(purchase_, company_=None):
    with pytest.raises(NotTransferable) as info:
        CashCtrlExpenseMapper().map(purchase_, company_ or company())
    return info.value.reasons


def test_all_items_with_their_own_account_and_tax_code():
    order = mapped(gross_total=128.62, items=[
        item("Kabel.pdf", 108.1, "4000"),
        item("Papier", 20.52, "6500", 2.6)]).order
    assert [(i.account_no, i.name, i.amount, i.tax_code)
            for i in order.lines] == [("4000", "Kabel", "108.10", "VN1"),
                                      ("6500", "Papier", "20.52", "VR2")]


def test_header():
    order = mapped(iban=QR_IBAN, reference=QR_REFERENCE,
                   info="Kunde 7\nVielen  Dank").order
    assert order.kind == "purchase_invoice"
    assert (order.nr, order.date, order.due_days) == ("E270001", "2027-01-15",
                                                      30)
    assert order.person_nr == "MOCO-42"
    assert order.description == "Büromaterial (T-1)"
    assert (order.iban, order.reference) == (QR_IBAN, QR_REFERENCE)
    assert order.notes == ("Belegnummer Lieferant: T-1",
                           "Zusatzinfo: Kunde 7 Vielen Dank")


@pytest.mark.parametrize("due, days", [(None, 0), ("2027-01-01", 0),
                                       ("2027-02-01", 17)])
def test_due_days(due, days):
    assert mapped(due_date=due).order.due_days == days


def test_long_title_keeps_the_supplier_number():
    description = mapped(title="x" * 240).order.description
    assert len(description) == 200
    assert description.endswith("x (T-1)")
    assert mapped(title="Rechnung T-1.pdf").order.description == "Rechnung T-1"


def test_credit_note_has_positive_amounts():
    order = mapped(gross_total=-10.81,
                   items=[item("Retoure", -10.81, "6500")]).order
    assert order.kind == "purchase_credit_note"
    assert order.lines[0].amount == "10.81"


def test_zero_items_are_dropped():
    order = mapped(items=[item("Hinweis", 0, None), item()]).order
    assert len(order.lines) == 1


def test_every_reason_is_reported_at_once():
    found = reasons(purchase(currency="EUR", items=[
        item("a", 5.0, None), item("b", 5.81, "6500", 7.7)]))
    assert len(found) == 3
    assert "EUR" in found[0]
    assert found[1] == "Position 1 hat kein Konto"
    assert "Position 2" in found[2] and "7.7%" in found[2]


def test_no_supplier():
    with pytest.raises(NotTransferable, match="Lieferant fehlt"):
        CashCtrlExpenseMapper().map(purchase(company=None), None)


def test_mixed_signs_and_wrong_sum():
    assert "positiven und negativen" in reasons(purchase(items=[
        item("a", 20.81, "6500"), item("b", -10.0, "6500")]))[0]
    assert "ergeben 5.00" in reasons(purchase(items=[
        item("a", 5.0, "6500")]))[0]


def test_reverse_charge_asks_for_a_look():
    foreign = item("Software", 10.81, "6500", 0)
    foreign["vat"]["reverse_charge"] = True
    result = mapped(items=[foreign])
    assert result.order.lines[0].tax_code == "BN2"
    assert "Bezugsteuer" in result.review_notes[0]


def test_unpayable_transfer_is_a_problem():
    assert "QR-Referenz" in mapped(iban=QR_IBAN).problems[0]
    assert "IBAN fehlt" in mapped(iban=None).problems[0]


@pytest.mark.parametrize("changes", [
    {"payment_method": "credit_card"},
    {"payments": [{"id": 1, "date": "2027-01-20", "total": 10.81}]},
    {"gross_total": -10.81, "items": [item("a", -10.81, "6500")]}])
def test_nothing_to_transfer_no_payment_problem(changes):
    result = mapped(iban=None, info="Kunde 7", **changes)
    assert (result.problems, result.unsent_text) == ((), None)


def test_text_the_bank_will_not_get():
    assert mapped().unsent_text is None
    assert mapped(info="Kunde 7").unsent_text == "Kunde 7"
    assert mapped(info="Kunde 7", reference="R-9").unsent_text == (
        "R-9 / Kunde 7")
    assert mapped(info="Kunde 7", iban=QR_IBAN,
                  reference=QR_REFERENCE).unsent_text is None
    assert mapped(info="x", reference="RF18539007547034").unsent_text is None
