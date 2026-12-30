"""CashCtrlExpenseSyncService — Moco purchase → CashCtrl purchase document.

Besides the shared run it attaches the receipt, books private outlays and
warns about texts the bank won't get.

See `specs/SPEC_cashctrl_sync.md`.
"""

import logging
from decimal import Decimal

from api.cashctrl_document_sync_service import (
    CashCtrlDocumentSyncService,
    file_name,
    is_first_report,
    short_error,
)
from api.cashctrl_errors import CashCtrlAccountMissing, CashCtrlRejected
from api.cashctrl_expense_mapper import (
    PRIVATE_METHODS,
    CashCtrlExpenseMapper,
    MappedExpense,
)
from api.cashctrl_id_resolver import PURCHASE_CREDIT_NOTE
from api.cashctrl_order_writer import OrderResult
from api.cashctrl_person_service import VENDOR
from api.moco_feedback_service import has_tag
from api.moco_purchase_client import MocoPurchaseClient

logger = logging.getLogger("cashctrl_expense_sync_service")

REVIEW_PENDING_TAG = "Review pending"

# Moco accepts photos of receipts too.
_FILE_TYPES = ((b"%PDF", "application/pdf", "pdf"),
               (b"\xff\xd8\xff", "image/jpeg", "jpg"),
               (b"\x89PNG", "image/png", "png"))


class CashCtrlExpenseSyncService(CashCtrlDocumentSyncService):
    RECORD_NAME = "Ausgabe"
    PERSON_NAME = "Lieferant"
    PERSON_ROLE = VENDOR
    ORDER_TYPE = "PURCHASE"
    DUPLICATE_RISK = ("Vorher keine Zahlungsdatei erstellen, sonst wird "
                      "doppelt bezahlt")

    def __init__(self, *, purchases: MocoPurchaseClient,
                 private_accounts: dict[str, str],
                 mapper: CashCtrlExpenseMapper | None = None, **shared):
        """`private_accounts` maps Moco user ids to current accounts. The
        rest is explained in `CashCtrlDocumentSyncService`."""
        super().__init__(**shared)
        self._purchases = purchases
        self._private_accounts = private_accounts
        self._mapper = mapper or CashCtrlExpenseMapper()

    def _read(self, record_id: int) -> dict:
        return self._purchases.get_purchase(record_id)

    def _company_id(self, purchase: dict) -> int | None:
        return (purchase.get("company") or {}).get("id")

    def _map(self, purchase: dict, company: dict | None) -> MappedExpense:
        return self._mapper.map(purchase, company)

    def _gate(self, purchase: dict) -> tuple[str, str] | None:
        if has_tag(purchase, REVIEW_PENDING_TAG):
            return "review_pending", f"Label «{REVIEW_PENDING_TAG}»"
        return None

    def _document_iban(self, purchase: dict) -> str | None:
        return purchase.get("iban")

    def _is_complete(self, purchase: dict, entry: dict) -> bool:
        return (bool(entry.get("attachmentCount")
                     or not purchase.get("file_url"))
                and (entry.get("isClosed") is True
                     or not _is_privately_paid(purchase)))

    def _complete(self, purchase: dict, company: dict, expense: MappedExpense,
                  result: OrderResult) -> list[str]:
        problems = [*expense.problems,
                    *self._attach_file(purchase, company, result),
                    *self._book_private_payments(purchase, expense, result)]
        if expense.unsent_text and (
                is_first_report(purchase, result)
                or result.changed & {"notes", "reference", "iban"}):
            nr = purchase["identifier"]
            self._feedback.hint(
                purchase, f"Ausgabe {nr}: Mitteilung geht nicht an die Bank", [
                    f"Text: {expense.unsent_text}",
                    f"Die Bank erhält nur unsere Belegnummer {nr}. Bitte beim "
                    f"Bezahlen von Hand ergänzen"], comment=True)
        return problems

    # --- attachment ------------------------------------------------------------

    def _attach_file(self, purchase: dict, company: dict,
                     result: OrderResult) -> list[str]:
        """Best effort: the document stands without its PDF, and the next
        run tries again."""
        if not purchase.get("file_url") or result.record.get("attachments"):
            return []
        try:
            content = self._moco.download_file(purchase["file_url"])
            file_type = next(((mime, extension) for magic, mime, extension
                              in _FILE_TYPES if content.startswith(magic)),
                             None)
            if file_type is None:
                return ["Der Anhang ist weder PDF noch JPEG oder PNG"]
            self._orders.attach(
                result.record, file_name(purchase, company, file_type[1]),
                file_type[0], content)
        except (CashCtrlRejected, OSError) as exc:  # HTTPError, URLError
            logger.warning("cashctrl PURCHASE: attachment failed id=%s: %s",
                           purchase["id"], exc)
            return [f"Der Anhang fehlt ({short_error(exc)})"]
        return []

    # --- private payment -------------------------------------------------------

    def _book_private_payments(self, purchase: dict, expense: MappedExpense,
                               result: OrderResult) -> list[str]:
        """Card and cash mean someone paid out of their own pocket (E12)."""
        if (purchase.get("payment_method") not in PRIVATE_METHODS
                or result.record.get("isClosed") is True):
            return []
        if expense.order.kind == PURCHASE_CREDIT_NOTE:
            return ["Rückerstattung auf Karte oder bar: Zahlung bitte von Hand "
                    "buchen"]
        payments = purchase.get("payments") or []
        if not payments:
            return ["Mit Karte oder bar bezahlt, aber in Moco ist keine "
                    "Zahlung erfasst. Der Beleg bleibt in CashCtrl offen"]
        user_id = (purchase.get("user") or {}).get("id")
        account_no = self._private_accounts.get(str(user_id))
        if not account_no:
            return [f"Für den Moco-Benutzer {user_id} ist kein Kontokorrent "
                    f"zugeordnet. Der Beleg bleibt in CashCtrl offen"]
        problems = []
        for payment in payments:
            try:
                problem = self._orders.book_payment(
                    expense.order.kind, result.order_id,
                    account_no=account_no,
                    amount=Decimal(str(payment["total"])),
                    date=payment["date"],
                    reference=f"Moco-Zahlung {payment['id']}",
                    description=f"{purchase['identifier']} privat bezahlt")
            except (CashCtrlRejected, CashCtrlAccountMissing) as exc:
                problem = f"Die Zahlung ist nicht gebucht ({exc})"
            if problem:
                problems.append(problem)
        return problems


def _is_privately_paid(purchase: dict) -> bool:
    return (purchase.get("payment_method") in PRIVATE_METHODS
            and bool(purchase.get("payments")))
