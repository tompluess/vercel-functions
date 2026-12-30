"""CashCtrlInvoiceMapper — turns a Moco sales invoice into a CashCtrl document.

Moco calculates net and rounds the total to 5 centimes. The gross total is
therefore split over the items, and the last centime goes to the largest one:
the document always matches what the customer has to pay, without a rounding
account. Discounts are included in the total.

Pure, no I/O.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from api.cashctrl_errors import NotTransferable, UnsupportedTax
from api.cashctrl_id_resolver import SALES_INVOICE
from api.cashctrl_order import (
    CURRENCY,
    DESCRIPTION_MAX_CHARS,
    LINE_NAME_MAX_CHARS,
    CashCtrlOrder,
    OrderLine,
    due_days,
    money,
    one_line,
)
from api.cashctrl_person_service import person_number
from api.cashctrl_tax_code_resolver import CashCtrlTaxCodeResolver
from api.moco_feedback_service import has_tag
from api.payment_details import creditor_reference
from api.revenue_account_resolver import RevenueAccount, revenue_account

CENT = Decimal("0.01")
# Moco rounds the total, never by more than this.
ROUNDING_TOLERANCE = Decimal("0.05")

# There is none for 3410 and 3480; those lines go without an article.
_ARTICLE_BY_ACCOUNT = {
    "3010": "STROM", "3020": "EV", "3030": "ZEV", "3050": "SDL",
    "3200": "MAT", "3210": "PV", "3220": "AC", "3400": "DL", "3450": "WART",
    "6961": "ZINS"}
# A label on the invoice itself. Such invoices belong to projects labelled
# «Stromproduktion», whose other invoices go to 3010.
ANCILLARY_SERVICE_TAG = "Systemdienstleistung"
ANCILLARY_SERVICE_ACCOUNT_NO = "3050"


@dataclass(frozen=True)
class MappedInvoice:
    """`remarks` are German, worth a message but no reason to stop."""
    order: CashCtrlOrder
    remarks: tuple[str, ...] = ()


class CashCtrlInvoiceMapper:
    def __init__(self, tax_codes: CashCtrlTaxCodeResolver | None = None):
        self._tax_codes = tax_codes or CashCtrlTaxCodeResolver()

    def map(self, invoice: dict, customer: dict | None,
            project: dict | None) -> MappedInvoice:
        """`customer` and `project` are the full Moco records."""
        reasons: list[str] = []
        if not customer:
            reasons.append("Der Kunde fehlt")
        if invoice.get("currency") != CURRENCY:
            reasons.append(f"Die Währung ist {invoice.get('currency')}, "
                           f"bitte von Hand in CashCtrl erfassen")
        total = Decimal(str(invoice["gross_total"]))
        if total < 0:
            reasons.append("Das Total ist negativ, bitte in CashCtrl von Hand "
                           "als Gutschrift erfassen")
        tax_code = ""
        try:
            tax_code = self._tax_codes.for_invoice(invoice).code or ""
        except UnsupportedTax as exc:
            reasons.append(str(exc))
        amounts = _gross_amounts(invoice, total, reasons)
        if reasons:
            raise NotTransferable(reasons)

        account = _account(invoice, project)
        reference = creditor_reference(invoice.get("creditor_reference"))
        order = CashCtrlOrder(
            kind=SALES_INVOICE,
            nr=invoice["identifier"],
            date=invoice["date"],
            due_days=due_days(invoice),
            person_nr=person_number(customer),
            description=_title(invoice)[:DESCRIPTION_MAX_CHARS].strip(),
            lines=tuple(OrderLine(
                account_no=account.number,
                name=name[:LINE_NAME_MAX_CHARS].strip(),
                amount=money(amount), tax_code=tax_code,
                article_nr=_ARTICLE_BY_ACCOUNT.get(account.number, ""))
                for name, amount in amounts),
            reference=reference)

        remarks = []
        if account.is_default:
            remarks.append(
                f"Kein Projekt-Label bestimmt das Erlöskonto, verbucht auf "
                f"{account.number}. Falls das nicht stimmt: Label am Projekt "
                f"ergänzen und die Rechnung in Moco neu speichern"
                if project else
                f"Die Rechnung hat kein Projekt, verbucht auf "
                f"{account.number}. Falls das nicht stimmt: Konto in CashCtrl "
                f"anpassen")
        if not reference:
            remarks.append("Die Rechnung hat keine gültige RF-Referenz, der "
                           "Bankimport erkennt die Zahlung vielleicht nicht")
        return MappedInvoice(order, tuple(remarks))


def _gross_amounts(invoice: dict, total: Decimal,
                   reasons: list[str]) -> list[tuple[str, Decimal]]:
    """Name and gross amount per line; together exactly `total`."""
    items = [(one_line(i.get("title")) or _title(invoice),
              Decimal(str(i.get("net_total") or 0)))
             for i in invoice.get("items") or []
             if i.get("type") == "item" and not i.get("optional")]
    items = [(name, net) for name, net in items if net]
    net_total = sum((net for _, net in items), Decimal(0))
    discount = Decimal(str(invoice.get("discount") or 0))
    expected = net_total * (1 - discount / 100)
    stated = Decimal(str(invoice["net_total"]))
    if abs(expected - stated) > ROUNDING_TOLERANCE or not net_total:
        reasons.append(f"Die Positionen ergeben netto {money(expected)}, das "
                       f"Total ist {money(stated)}")
        return []
    if min(net for _, net in items) < 0 < max(net for _, net in items):
        # Deductions, e.g. for payments on account. Whether CashCtrl takes
        # negative lines is untested. All lines share account and tax code,
        # so a single one books the same.
        return [(_title(invoice), total)]

    amounts = [(total * net / net_total).quantize(CENT, ROUND_HALF_UP)
               for _, net in items]
    largest = max(range(len(items)), key=lambda n: abs(amounts[n]))
    amounts[largest] += total - sum(amounts)
    return [(name, amount) for (name, _), amount in zip(items, amounts)
            if amount]


def _title(invoice: dict) -> str:
    return one_line(invoice.get("title")) or invoice["identifier"]


def _account(invoice: dict, project: dict | None) -> RevenueAccount:
    if has_tag(invoice, ANCILLARY_SERVICE_TAG):
        return RevenueAccount(ANCILLARY_SERVICE_ACCOUNT_NO, False)
    return revenue_account((project or {}).get("labels") or [])
