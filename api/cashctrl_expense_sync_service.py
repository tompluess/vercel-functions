"""CashCtrlExpenseSyncService — Moco purchase → CashCtrl purchase document.

The webhook is only a trigger. Moco doesn't guarantee the order of webhooks,
so the purchase is always read fresh, and the current state is what counts.

Steps: filter → map → write (`CashCtrlOrderWriter`) → PDF → private payment →
label and comment in Moco. Every step first checks whether it's done already,
so a repeated webhook picks up where an interrupted run stopped.

See `specs/SPEC_cashctrl_sync.md`.
"""

import logging
import re
import time
from datetime import date
from decimal import Decimal
from urllib import error as urlerror

from api.cashctrl_errors import (
    CashCtrlAccountMissing,
    CashCtrlRejected,
    NotTransferable,
)
from api.cashctrl_expense_mapper import (
    PRIVATE_METHODS,
    CashCtrlExpenseMapper,
    MappedExpense,
)
from api.cashctrl_id_resolver import PURCHASE_CREDIT_NOTE
from api.cashctrl_order import order_url
from api.cashctrl_order_writer import (
    CREATED,
    DUPLICATE,
    FOREIGN,
    KEPT,
    SETTLED,
    CashCtrlOrderWriter,
    OrderRequest,
    OrderResult,
)
from api.cashctrl_person_service import (
    VENDOR,
    CashCtrlPersonService,
    PersonResult,
    person_numbers,
)
from api.moco_client import MocoClient
from api.moco_feedback_service import (
    LABEL_CHECK,
    LABEL_OK,
    MocoFeedbackService,
    has_tag,
)
from api.moco_purchase_client import MocoPurchaseClient
from api.moco_test_tag_filter import MocoTestTagFilter

logger = logging.getLogger("cashctrl_expense_sync_service")

REVIEW_PENDING_TAG = "Review pending"
FILE_NAME_MAX_CHARS = 80

# Moco accepts photos of receipts too.
_FILE_TYPES = ((b"%PDF", "application/pdf", "pdf"),
               (b"\xff\xd8\xff", "image/jpeg", "jpg"),
               (b"\x89PNG", "image/png", "png"))


class CashCtrlExpenseSyncService:
    def __init__(self, *, orders: CashCtrlOrderWriter,
                 persons: CashCtrlPersonService, moco: MocoClient,
                 purchases: MocoPurchaseClient, feedback: MocoFeedbackService,
                 cashctrl_url: str, sync_from: date,
                 private_accounts: dict[str, str],
                 test_tag_filter: MocoTestTagFilter | None = None,
                 mapper: CashCtrlExpenseMapper | None = None,
                 by_api: bool = False):
        """`private_accounts` maps Moco user ids to current accounts.
        `by_api`: the webhook was caused by a change over the Moco API, e.g.
        by our own label, and not by a person."""
        self._orders = orders
        self._persons = persons
        self._moco = moco
        self._purchases = purchases
        self._feedback = feedback
        self._cashctrl_url = cashctrl_url
        self._sync_from = sync_from
        self._private_accounts = private_accounts
        self._test_tag_filter = test_tag_filter or MocoTestTagFilter()
        self._mapper = mapper or CashCtrlExpenseMapper()
        self._by_api = by_api

    def sync(self, body: dict) -> dict:
        started = time.monotonic()
        try:
            purchase = self._purchases.get_purchase(body["id"])
        except urlerror.HTTPError as exc:
            if exc.code != 404:
                raise
            logger.info("cashctrl expense: purchase %s is gone", body["id"])
            return {"skipped": "purchase_not_found"}

        skipped = self._skip_reason(purchase)
        if skipped:
            return skipped

        company = None
        if (purchase.get("company") or {}).get("id"):
            company = self._moco.get_company(purchase["company"]["id"])
        try:
            expense = self._mapper.map(purchase, company)
            result = self._orders.sync(self._request(purchase, company,
                                                     expense))
        except NotTransferable as exc:
            return self._not_transferable(purchase, exc.reasons)
        except CashCtrlAccountMissing as exc:
            return self._not_transferable(purchase, [str(exc)])
        outcome = self._follow_up(purchase, company, expense, result)
        logger.info("cashctrl expense: id=%s %s in %.1f s, %s CashCtrl calls",
                    purchase["id"], result.action, time.monotonic() - started,
                    self._orders.call_count)
        return outcome

    def sync_deleted(self, body: dict) -> dict:
        """Moco sends nothing but the id. The sync never deletes, so the
        document in CashCtrl has to be handled by a person."""
        orders = self._orders.find_by_moco_id("PURCHASE", body["id"])
        if not orders:
            return {"skipped": "not_in_cashctrl"}
        numbers = ", ".join(sorted({o["nr"] for o in orders}))
        self._feedback.hint(
            body, f"Ausgabe {numbers} ist in Moco gelöscht, in CashCtrl aber "
                  f"noch vorhanden", [
                "Falls sie wirklich weg soll: in CashCtrl von Hand löschen "
                "oder stornieren", self._location([o["id"] for o in orders])])
        return {"action": "deleted_in_moco",
                "order_ids": [o["id"] for o in orders]}

    # --- filter ----------------------------------------------------------------

    def _skip_reason(self, purchase: dict) -> dict | None:
        """Routine gates. Silent, unless the purchase is in CashCtrl already:
        then it stops being kept up to date, and nobody would notice."""
        if self._test_tag_filter.skips(purchase):
            # A test deployment labels its records as well, so the label says
            # nothing about this deployment's CashCtrl. Ask it directly.
            if (self._test_tag_filter.mode == MocoTestTagFilter.EXCLUDE
                    and self._orders.find_by_moco_id("PURCHASE",
                                                     purchase["id"])):
                self._report_abandoned(purchase, "Label «Test»")
            return self._skipped(purchase, "test_tag_filter")
        reason = None
        if has_tag(purchase, REVIEW_PENDING_TAG):
            reason = ("review_pending", f"Label «{REVIEW_PENDING_TAG}»")
        elif date.fromisoformat(purchase["date"]) < self._sync_from:
            reason = ("before_start_date",
                      f"Datum vor dem {self._sync_from:%d.%m.%Y}")
        elif not Decimal(str(purchase.get("gross_total") or 0)):
            reason = ("zero_total", "Betrag 0")
        if not reason:
            return None
        if has_tag(purchase, LABEL_OK):
            self._report_abandoned(purchase, reason[1])
        return self._skipped(purchase, reason[0])

    @staticmethod
    def _skipped(purchase: dict, reason: str) -> dict:
        logger.info("cashctrl expense: skipped (%s) id=%s", reason,
                    purchase["id"])
        return {"skipped": reason}

    def _report_abandoned(self, purchase: dict, reason: str) -> None:
        self._feedback.hint(
            purchase, f"Ausgabe {purchase['identifier']} ist in CashCtrl, "
                      f"wird aber nicht mehr abgeglichen", [f"Grund: {reason}"])

    def _not_transferable(self, purchase: dict, reasons: list[str]) -> dict:
        self._feedback.flag(purchase, f"Ausgabe {purchase['identifier']} ist "
                                      f"nicht in CashCtrl übernommen", reasons)
        return {"skipped": "not_transferable", "reasons": reasons}

    # --- document --------------------------------------------------------------

    def _request(self, purchase: dict, company: dict,
                 expense: MappedExpense) -> OrderRequest:
        def ensure_person() -> PersonResult:
            person = self._persons.ensure(company, VENDOR,
                                          iban=purchase.get("iban"))
            # Reported right away: if a later step fails and Moco retries,
            # the person is up to date and the warning wouldn't come again.
            if person.warnings:
                self._feedback.hint(
                    purchase, f"Lieferant der Ausgabe "
                              f"{purchase['identifier']}", person.warnings)
            return person

        def is_settled(entry: dict) -> bool:
            return (has_tag(purchase, LABEL_OK)
                    and not has_tag(purchase, LABEL_CHECK)
                    and bool(entry.get("attachmentCount")
                             or not purchase.get("file_url"))
                    and (entry.get("isClosed") is True
                         or not _is_privately_paid(purchase)))

        return OrderRequest(
            order=expense.order, moco_id=purchase["id"],
            moco_url=self._feedback.url(purchase["id"]),
            ensure_person=ensure_person, is_settled=is_settled,
            person_numbers=person_numbers(company),
            may_create=not (self._by_api and (has_tag(purchase, LABEL_OK)
                                              or has_tag(purchase,
                                                         LABEL_CHECK))))

    def _follow_up(self, purchase: dict, company: dict,
                   expense: MappedExpense, result: OrderResult) -> dict:
        nr = purchase["identifier"]
        outcome = {"action": result.action, "order_ids": result.order_ids}
        if result.action == SETTLED:
            return outcome
        if result.action == FOREIGN:
            logger.info("cashctrl expense: %s wasn't created by the sync, "
                        "left alone", nr)
            return {"skipped": "not_from_sync", **outcome}
        if result.action == DUPLICATE:
            if result.report:
                self._report_duplicate(purchase, result)
            return outcome
        if result.action == KEPT:
            title = (f"Ausgabe {nr} weicht in CashCtrl von Moco ab"
                     if result.order_ids else
                     f"Ausgabe {nr} ist nicht in CashCtrl")
            where = ([self._location(result.order_ids)] if result.order_ids
                     else [])
            self._feedback.flag(purchase, title, [*result.reasons, *where])
            return {**outcome, "reasons": result.reasons}

        # Known problems of the document come with every run until they are
        # solved; that's what keeps the label «CashCtrl prüfen» in place.
        problems = [*result.problems, *expense.problems]
        problems += self._attach_file(purchase, company, result)
        problems += self._book_private_payments(purchase, expense, result)

        first_time = not (has_tag(purchase, LABEL_OK)
                          or has_tag(purchase, LABEL_CHECK))
        if expense.unsent_text and (
                first_time or result.action == CREATED
                or result.changed & {"notes", "reference", "iban"}):
            self._feedback.hint(
                purchase, f"Ausgabe {nr}: Mitteilung geht nicht an die Bank", [
                    f"Text: {expense.unsent_text}",
                    f"Die Bank erhält nur unsere Belegnummer {nr}. Bitte beim "
                    f"Bezahlen von Hand ergänzen"], comment=True)

        location = self._location(result.order_ids)
        if problems:
            self._feedback.flag(purchase, f"Ausgabe {nr} ist in CashCtrl, aber "
                                          f"unvollständig",
                                [*problems, location])
            outcome["problems"] = problems
        else:
            self._feedback.confirm(purchase,
                                   f"Ausgabe {nr} ist in CashCtrl. {location}")
        return outcome

    def _report_duplicate(self, purchase: dict, result: OrderResult) -> None:
        nr = purchase["identifier"]
        advice = (f"Bitte den Beleg mit der Id {result.surplus_id} in "
                  f"CashCtrl löschen" if result.surplus_id else
                  "An beiden ist schon eine Zahlung gebucht oder beauftragt, "
                  "bitte von Hand klären")
        self._feedback.flag(
            purchase, f"Ausgabe {nr} ist in CashCtrl doppelt", [
                advice, "Vorher keine Zahlungsdatei erstellen, sonst wird "
                        "doppelt bezahlt",
                self._location(result.order_ids)], icon="❌")

    def _location(self, order_ids: list[int]) -> str:
        # No comma between the links, it could end up as part of one.
        return "CashCtrl: " + " und ".join(
            order_url(self._cashctrl_url, order_id) for order_id in order_ids)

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
                result.order_id, _file_name(purchase, company, file_type[1]),
                file_type[0], content)
        except (CashCtrlRejected, OSError) as exc:  # HTTPError, URLError
            logger.warning("cashctrl expense: attachment failed id=%s: %s",
                           purchase["id"], exc)
            return [f"Der Anhang fehlt ({_short(exc)})"]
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


def _file_name(purchase: dict, company: dict, extension: str) -> str:
    name = re.sub(r"[^\w .&-]", " ",
                  f"{purchase['identifier']} {company.get('name') or ''}")
    return f"{name[:FILE_NAME_MAX_CHARS].strip()}.{extension}"


def _short(exc: Exception) -> str:
    """No URL: Moco's file links are signed and valid for a while."""
    if isinstance(exc, urlerror.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, CashCtrlRejected):
        return str(exc)
    return "nicht erreichbar"
