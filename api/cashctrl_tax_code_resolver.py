"""CashCtrlTaxCodeResolver — CashCtrl tax code for one Moco line item.

CashCtrl books no VAT at all when a line carries no tax code, without any
warning. "No code" is therefore returned only for an explicit 0%; a missing
or unknown rate raises `UnsupportedTax`, and the document is reported instead
of booked wrongly.

Purchases use two families: codes ending in 1 for material and services
(accounts 4xxx, Ziffer 400), codes ending in 2 for investments and operating
expense (everything else, Ziffer 405).

Pure, no I/O. The ids behind the codes come from `CashCtrlIdResolver`.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from api.cashctrl_errors import UnsupportedTax

_ZERO = Decimal("0")
_STANDARD = Decimal("8.1")

_PURCHASE_PREFIX = {_STANDARD: "VN", Decimal("2.6"): "VR",
                    Decimal("3.8"): "VS"}
_SALES_CODE = {_STANDARD: "UN1", _ZERO: "UNO"}


@dataclass(frozen=True)
class TaxDecision:
    """`code` is None for an explicit 0% purchase, which needs no code.

    `review_note` is a German hint for Telegram. The document is booked, but
    someone should have a look at it.
    """
    code: str | None
    review_note: str | None = None


class CashCtrlTaxCodeResolver:
    def for_purchase_item(self, item: dict, account_no: str) -> TaxDecision:
        """`item` is one entry of a Moco purchase's `items`."""
        vat = _vat_of(item)
        rate = _rate_of(item, vat)
        account_no = str(account_no)
        family = "1" if account_no.startswith("4") else "2"

        if vat.get("intra_eu") is True:
            raise UnsupportedTax("innergemeinschaftlicher Erwerb ist nicht "
                                 "zugeordnet")
        reverse_charge = vat.get("reverse_charge") is True
        if (account_no.startswith("15") and _is_negative(item)
                and (reverse_charge or rate != _ZERO)):
            # Needs VN2G, which the fiduciary hasn't approved yet (E11).
            # VN2 would post the input tax to the wrong side.
            raise UnsupportedTax("Gutschrift auf einem Anlagekonto: der "
                                 "Steuercode VN2G ist noch nicht freigegeben")
        if reverse_charge:
            # Moco's reverse-charge code carries 0%, since nothing is
            # printed on the invoice. The tax owed is the standard rate.
            if rate not in (_ZERO, _STANDARD):
                raise UnsupportedTax(f"Bezugsteuer mit {_percent(rate)} ist "
                                     f"nicht zugeordnet")
            return TaxDecision(f"BN{family}",
                               "Bezugsteuer: bitte prüfen, ob es wirklich "
                               "eine Dienstleistung aus dem Ausland ist")
        if rate == _ZERO:
            return TaxDecision(None)
        prefix = _PURCHASE_PREFIX.get(rate)
        if prefix is None:
            raise UnsupportedTax(f"MWST-Satz {_percent(rate)} ist nicht "
                                 f"zugeordnet")
        return TaxDecision(f"{prefix}{family}")

    def for_invoice(self, invoice: dict) -> TaxDecision:
        """`invoice` is a Moco sales invoice; it has one rate for all items."""
        vat = _vat_of(invoice)
        rate = _rate_of(invoice, vat)
        if vat.get("reverse_charge") is True or vat.get("intra_eu") is True:
            raise UnsupportedTax("Rechnung ins Ausland mit besonderem "
                                 "MWST-Schlüssel ist nicht zugeordnet")
        code = _SALES_CODE.get(rate)
        if code is None:
            raise UnsupportedTax(f"MWST-Satz {_percent(rate)} ist für "
                                 f"Rechnungen nicht zugeordnet")
        return TaxDecision(code)


def _vat_of(record: dict) -> dict:
    vat = record.get("vat")
    return vat if isinstance(vat, dict) else {}


def _rate_of(record: dict, vat: dict) -> Decimal:
    value = vat.get("tax")
    if value is None:
        value = record.get("tax")
    if value is None or isinstance(value, bool):
        raise UnsupportedTax("MWST-Satz fehlt")
    try:
        rate = Decimal(str(value))
    except InvalidOperation:
        rate = None
    if rate is None or not rate.is_finite():
        raise UnsupportedTax(f"MWST-Satz «{value}» ist nicht lesbar")
    return rate


def _is_negative(item: dict) -> bool:
    for key in ("gross_total", "net_total", "total"):
        if item.get(key) is not None:
            try:
                return Decimal(str(item[key])) < 0
            except InvalidOperation:
                break
    raise UnsupportedTax("Betrag der Position fehlt")


def _percent(rate: Decimal) -> str:
    return f"{rate.normalize():f}%"
