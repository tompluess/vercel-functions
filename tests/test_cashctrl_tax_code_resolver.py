"""Unit tests for CashCtrlTaxCodeResolver."""

import pytest

from api.cashctrl_errors import UnsupportedTax
from api.cashctrl_tax_code_resolver import CashCtrlTaxCodeResolver

resolver = CashCtrlTaxCodeResolver()


def item(tax, *, gross=100, **vat):
    return {"tax": tax, "gross_total": gross, "vat": {"tax": tax, **vat}}


@pytest.mark.parametrize("tax, account, code", [
    (8.1, "4000", "VN1"), (8.1, "6500", "VN2"), (8.1, "1510", "VN2"),
    (2.6, "4000", "VR1"), (2.6, "6500", "VR2"),
    (3.8, "4000", "VS1"), (3.8, "6640", "VS2"),
    ("8.1", 4000, "VN1"), ("8.10", "4000", "VN1"),
    (0, "4000", None), (0.0, "6500", None),
])
def test_purchase_codes(tax, account, code):
    decision = resolver.for_purchase_item(item(tax), account)
    assert decision.code == code
    assert decision.review_note is None


def test_rate_without_vat_object():
    assert resolver.for_purchase_item({"tax": 8.1}, "4000").code == "VN1"


@pytest.mark.parametrize("tax", [0, 8.1])
@pytest.mark.parametrize("account, code", [("4000", "BN1"), ("6500", "BN2")])
def test_reverse_charge_is_booked_and_flagged(tax, account, code):
    decision = resolver.for_purchase_item(item(tax, reverse_charge=True),
                                          account)
    assert decision.code == code
    assert "Bezugsteuer" in decision.review_note


@pytest.mark.parametrize("bad, message", [
    ({}, "fehlt"), ({"tax": None, "vat": None}, "fehlt"),
    ({"tax": True}, "fehlt"), ({"tax": "acht"}, "nicht lesbar"),
    ({"tax": "NaN"}, "nicht lesbar"),
    (item(7.7), "7.7%"), (item(19), "19%"),
    (item(2.6, reverse_charge=True), "Bezugsteuer mit 2.6%"),
    (item(0, intra_eu=True), "innergemeinschaftlich"),
])
def test_unknown_rates_are_never_booked_without_a_code(bad, message):
    with pytest.raises(UnsupportedTax, match=message):
        resolver.for_purchase_item(bad, "6500")


def test_credit_note_on_an_asset_account_waits_for_vn2g():
    with pytest.raises(UnsupportedTax, match="VN2G"):
        resolver.for_purchase_item(item(8.1, gross=-100), "1510")
    with pytest.raises(UnsupportedTax, match="Betrag"):
        resolver.for_purchase_item({"tax": 8.1}, "1510")


def test_other_credit_notes_use_the_normal_codes():
    assert resolver.for_purchase_item(item(8.1, gross=-1), "4000").code == "VN1"
    assert resolver.for_purchase_item(item(0, gross=-1), "1510").code is None


@pytest.mark.parametrize("tax, code", [(8.1, "UN1"), (0, "UNO")])
def test_invoice_codes(tax, code):
    assert resolver.for_invoice({"tax": tax, "vat": None}).code == code


@pytest.mark.parametrize("invoice", [
    {}, {"tax": 2.6}, {"tax": 0, "vat": {"tax": 0, "reverse_charge": True}}])
def test_other_invoice_rates_are_reported(invoice):
    with pytest.raises(UnsupportedTax):
        resolver.for_invoice(invoice)
