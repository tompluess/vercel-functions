"""CashCtrlExpenseMapper — turns a Moco purchase into a CashCtrl document.

Collects every reason why a purchase can't be booked before giving up, so
the person fixing it sees all of them at once. Nothing is guessed: an item
without an account is reported, not booked on 4000.

Pure, no I/O.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from api.cashctrl_errors import NotTransferable, UnsupportedTax
from api.cashctrl_id_resolver import PURCHASE_CREDIT_NOTE, PURCHASE_INVOICE
from api.cashctrl_order import (
    INFO_NOTE,
    SUPPLIER_NUMBER_NOTE,
    CashCtrlOrder,
    OrderLine,
    money,
    one_line,
)
from api.cashctrl_person_service import person_number
from api.cashctrl_tax_code_resolver import CashCtrlTaxCodeResolver
from api.payment_details import payment_details

DESCRIPTION_MAX_CHARS = 200
LINE_NAME_MAX_CHARS = 200
CURRENCY = "CHF"

TRANSFER_METHODS = {"bank_transfer", "bank_transfer_swiss_qr_esr"}
# Only private outlays are paid this way, there are no company cards (E12).
PRIVATE_METHODS = {"credit_card", "cash"}

_FILE_EXTENSION = re.compile(r"\.(pdf|jpe?g|png|heic)\b", re.IGNORECASE)


@dataclass(frozen=True)
class MappedExpense:
    """`problems` leave the document booked but unfinished, `review_notes`
    only ask for a look. `unsent_text` is what the supplier wanted to see on
    the payment but the bank won't get. All texts are German."""
    order: CashCtrlOrder
    problems: tuple[str, ...] = ()
    review_notes: tuple[str, ...] = ()
    unsent_text: str | None = None


class CashCtrlExpenseMapper:
    def __init__(self, tax_codes: CashCtrlTaxCodeResolver | None = None):
        self._tax_codes = tax_codes or CashCtrlTaxCodeResolver()

    def map(self, purchase: dict, company: dict | None) -> MappedExpense:
        """`company` is the full Moco record of the purchase's supplier."""
        reasons: list[str] = []
        if not company:
            reasons.append("Der Lieferant fehlt")
        if purchase.get("currency") != CURRENCY:
            reasons.append(f"Die Währung ist {purchase.get('currency')}, "
                           f"bitte von Hand in CashCtrl erfassen")
        total = Decimal(str(purchase["gross_total"]))
        lines, review_notes = self._lines(purchase, total, reasons)
        if reasons:
            raise NotTransferable(reasons)

        payment = payment_details(purchase, company)
        info = one_line(purchase.get("info"))
        supplier_number = one_line(purchase.get("receipt_identifier"))
        order = CashCtrlOrder(
            kind=PURCHASE_CREDIT_NOTE if total < 0 else PURCHASE_INVOICE,
            nr=purchase["identifier"],
            date=purchase["date"],
            due_days=_due_days(purchase),
            person_nr=person_number(company),
            description=_description(purchase, supplier_number),
            lines=tuple(lines),
            reference=payment.reference,
            iban=payment.iban,
            notes=tuple(prefix + text for prefix, text in (
                (SUPPLIER_NUMBER_NOTE, supplier_number), (INFO_NOTE, info))
                if text),
        )
        problems, unsent = (), None
        if is_to_be_transferred(purchase):
            if payment.problem:
                problems = (f"{payment.problem}: Der Beleg ist gebucht, aber "
                            f"nicht zahlbar",)
            if not payment.reference:
                unsent = " / ".join(filter(None, (
                    one_line(payment.unusable_reference), info))) or None
        return MappedExpense(order, problems, tuple(review_notes), unsent)

    def _lines(self, purchase: dict, total: Decimal,
               reasons: list[str]) -> tuple[list[OrderLine], list[str]]:
        lines, review_notes, amounts = [], [], []
        for n, item in enumerate(purchase.get("items") or [], start=1):
            amount = Decimal(str(item["gross_total"]))
            amounts.append(amount)
            if not amount:
                continue
            account = str((item.get("category") or {}).get("credit_account")
                          or "").strip()
            if not account:
                reasons.append(f"Position {n} hat kein Konto")
                continue
            try:
                tax = self._tax_codes.for_purchase_item(item, account)
            except UnsupportedTax as exc:
                reasons.append(f"Position {n}: {exc}")
                continue
            if tax.review_note and tax.review_note not in review_notes:
                review_notes.append(tax.review_note)
            lines.append(OrderLine(
                account_no=account,
                name=_line_name(item, purchase),
                amount=money(abs(amount)),
                tax_code=tax.code or ""))
        if min(amounts, default=0) < 0 < max(amounts, default=0):
            reasons.append("Positionen mit positiven und negativen Beträgen, "
                           "bitte von Hand in CashCtrl erfassen")
        elif sum(amounts) != total:
            reasons.append(f"Die Positionen ergeben {money(sum(amounts))}, "
                           f"das Total ist {money(total)}")
        return lines, review_notes


def is_to_be_transferred(purchase: dict) -> bool:
    """A bill someone still has to pay from the bank account."""
    return (purchase.get("payment_method") in TRANSFER_METHODS
            and Decimal(str(purchase["gross_total"])) > 0
            and not purchase.get("payments"))


def _due_days(purchase: dict) -> int:
    if not purchase.get("due_date"):
        return 0
    days = (date.fromisoformat(purchase["due_date"])
            - date.fromisoformat(purchase["date"])).days
    return max(days, 0)


def _description(purchase: dict, supplier_number: str) -> str:
    title = _without_extension(purchase.get("title"))
    suffix = (f" ({supplier_number})"
              if supplier_number and supplier_number not in title else "")
    suffix = suffix[:DESCRIPTION_MAX_CHARS]
    title = title[:DESCRIPTION_MAX_CHARS - len(suffix)]
    return (title + suffix).strip()


def _line_name(item: dict, purchase: dict) -> str:
    name = (_without_extension(item.get("title"))
            or _without_extension(purchase.get("title"))
            or purchase["identifier"])
    return name[:LINE_NAME_MAX_CHARS].strip()


def _without_extension(title) -> str:
    return one_line(_FILE_EXTENSION.sub("", str(title or "")))
