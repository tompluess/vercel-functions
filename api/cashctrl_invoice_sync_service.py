"""CashCtrlInvoiceSyncService — Moco sales invoice → CashCtrl sales document.

Transferred once it's sent, and kept up to date afterwards: overdue and paid
invoices can still change. Cancelled ones are only reported, the credit note
is entered in CashCtrl by hand.

See `specs/SPEC_cashctrl_sync.md`, chapter 7.2.
"""

import logging

from api.cashctrl_document_sync_service import (
    CashCtrlDocumentSyncService,
    file_name,
    is_first_report,
    short_error,
    was_reported,
)
from api.cashctrl_errors import CashCtrlRejected
from api.cashctrl_invoice_mapper import CashCtrlInvoiceMapper, MappedInvoice
from api.cashctrl_order_writer import OrderResult, has_own_file
from api.cashctrl_person_service import CUSTOMER
from api.moco_feedback_service import LABEL_CHECK, LABEL_OK, has_tag
from api.moco_invoice_client import MocoInvoiceClient

logger = logging.getLogger("cashctrl_invoice_sync_service")

TRANSFERRED_STATUSES = {"sent", "overdue", "partially_paid", "paid"}
IGNORED_STATUS = "ignored"  # what Moco makes of a cancelled invoice


class CashCtrlInvoiceSyncService(CashCtrlDocumentSyncService):
    RECORD_NAME = "Rechnung"
    PERSON_NAME = "Kunde"
    PERSON_ROLE = CUSTOMER
    ORDER_TYPE = "SALES"
    DUPLICATE_RISK = "Umsatz und MWST sind bis dahin doppelt verbucht"
    REPLACES_FILE = True

    def __init__(self, *, invoices: MocoInvoiceClient,
                 excluded_customer_ids: frozenset[int] = frozenset(),
                 mapper: CashCtrlInvoiceMapper | None = None, **shared):
        """Invoices to `excluded_customer_ids` are capitalized own work, not
        receivables. The rest is explained in `CashCtrlDocumentSyncService`."""
        super().__init__(**shared)
        self._invoices = invoices
        self._excluded_customer_ids = excluded_customer_ids
        self._mapper = mapper or CashCtrlInvoiceMapper()

    def _read(self, record_id: int) -> dict:
        return self._invoices.get_invoice(record_id)

    def _company_id(self, invoice: dict) -> int | None:
        return invoice.get("customer_id")

    def _map(self, invoice: dict, company: dict | None) -> MappedInvoice:
        project = (self._moco.get_project(invoice["project_id"])
                   if invoice.get("project_id") else None)
        return self._mapper.map(invoice, company, project)

    # --- filter ----------------------------------------------------------------

    def _gate(self, invoice: dict) -> tuple[str, str] | None:
        if invoice.get("customer_id") in self._excluded_customer_ids:
            return "excluded_customer", "ausgeschlossener Kunde (Aktivierung)"
        status = invoice.get("status")
        if status not in TRANSFERRED_STATUSES | {IGNORED_STATUS}:
            return "status_not_sent", f"Status «{status}»"
        return None

    def _skip_reason(self, invoice: dict) -> dict | None:
        skipped = super()._skip_reason(invoice)
        if skipped:
            return skipped
        if invoice.get("reversal"):
            return self._reversal(invoice)
        if invoice.get("status") == IGNORED_STATUS:
            return self._ignored(invoice)
        return None

    def _reversal(self, invoice: dict) -> dict:
        """The label «CashCtrl» on it says that a person took care of it."""
        if not has_tag(invoice, LABEL_OK):
            orders = self._orders.find_by_moco_id(
                self.ORDER_TYPE, invoice.get("reversed_invoice_id") or 0)
            original = (
                f"Ursprüngliche Rechnung in "
                f"{self._location([o['id'] for o in orders])}" if orders else
                "Die ursprüngliche Rechnung stammt nicht vom Sync. Falls sie "
                "in CashCtrl fehlt, braucht es keine Gutschrift")
            self._feedback.flag(
                invoice, f"Stornorechnung {invoice['identifier']} ist nicht "
                         f"in CashCtrl übernommen", [
                    "Bitte in CashCtrl von Hand als Gutschrift erfassen",
                    original,
                    f"Danach an der Stornorechnung in Moco das Label "
                    f"«{LABEL_OK}» setzen"])
        return self._skipped(invoice, "reversal")

    def _ignored(self, invoice: dict) -> dict:
        orders = (self._orders.find_by_moco_id(self.ORDER_TYPE, invoice["id"])
                  if was_reported(invoice) else [])
        if orders:
            self._feedback.flag(
                invoice, f"{self._title(invoice)} ist in Moco storniert oder "
                         f"ignoriert, in CashCtrl aber noch vorhanden", [
                    "Bitte in CashCtrl von Hand mit einer Gutschrift "
                    "ausgleichen",
                    f"Danach in Moco das Label «{LABEL_CHECK}» entfernen",
                    self._location([o["id"] for o in orders])])
        return self._skipped(invoice, IGNORED_STATUS)

    # --- completion ------------------------------------------------------------

    def _is_complete(self, invoice: dict, entry: dict) -> bool:
        return bool(entry.get("attachmentCount"))

    def _complete(self, invoice: dict, company: dict, mapped: MappedInvoice,
                  result: OrderResult) -> list[str]:
        if mapped.remarks and (is_first_report(invoice, result)
                               or result.changed & {"lines", "reference"}):
            self._feedback.hint(invoice, f"{self._title(invoice)}: bitte "
                                         f"kontrollieren", list(mapped.remarks))
        return self._attach_pdf(invoice, company, result)

    def _attach_pdf(self, invoice: dict, company: dict,
                    result: OrderResult) -> list[str]:
        """Best effort, the next run tries again. An update has detached the
        previous PDF."""
        if has_own_file(result.record, invoice["identifier"]):
            return []
        try:
            content = self._invoices.download_pdf(invoice["id"])
            if not content.startswith(b"%PDF"):
                return ["Moco hat für die Rechnung kein PDF geliefert"]
            self._orders.attach(result.record,
                                file_name(invoice, company, "pdf"),
                                "application/pdf", content)
        except (CashCtrlRejected, OSError) as exc:  # HTTPError, URLError
            logger.warning("cashctrl SALES: attachment failed id=%s: %s",
                           invoice["id"], exc)
            return [f"Das PDF fehlt ({short_error(exc)})"]
        return []
