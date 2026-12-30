"""CashCtrlDocumentSyncService — the run shared by purchases and invoices.

The webhook is only a trigger. Moco doesn't guarantee the order of webhooks,
so the record is always read fresh, and the current state is what counts.

Steps: filter → map → write (`CashCtrlOrderWriter`) → PDF and payments →
label and comment in Moco. Every step first checks whether it's done already,
so a repeated webhook picks up where an interrupted run stopped.

Subclasses say how to read, filter, map and complete their kind of record.
Messages are German; "Ausgabe" and "Rechnung" share the same grammar.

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
from api.cashctrl_order import CashCtrlOrder, order_url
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
from api.moco_test_tag_filter import MocoTestTagFilter

logger = logging.getLogger("cashctrl_document_sync_service")

FILE_NAME_MAX_CHARS = 80


class CashCtrlDocumentSyncService:
    RECORD_NAME: str     # "Ausgabe"
    PERSON_NAME: str     # "Lieferant"
    PERSON_ROLE: str
    ORDER_TYPE: str      # CashCtrl's name
    DUPLICATE_RISK: str  # what goes wrong while there are two documents

    def __init__(self, *, orders: CashCtrlOrderWriter,
                 persons: CashCtrlPersonService, moco: MocoClient,
                 feedback: MocoFeedbackService, cashctrl_url: str,
                 sync_from: date,
                 test_tag_filter: MocoTestTagFilter | None = None,
                 by_api: bool = False):
        """`by_api`: the webhook was caused by a change over the Moco API,
        e.g. by our own label, and not by a person."""
        self._orders = orders
        self._persons = persons
        self._moco = moco
        self._feedback = feedback
        self._cashctrl_url = cashctrl_url
        self._sync_from = sync_from
        self._test_tag_filter = test_tag_filter or MocoTestTagFilter()
        self._by_api = by_api

    # --- what differs per kind of record ---------------------------------------

    def _read(self, record_id: int) -> dict:
        raise NotImplementedError

    def _company_id(self, record: dict) -> int | None:
        raise NotImplementedError

    def _map(self, record: dict, company: dict | None):
        """Something with an `order`, or `NotTransferable`."""
        raise NotImplementedError

    def _gate(self, record: dict) -> tuple[str, str] | None:
        """Reason for not transferring it: a key and a German text."""
        raise NotImplementedError

    def _document_iban(self, record: dict) -> str | None:
        return None

    def _is_complete(self, record: dict, entry: dict) -> bool:
        """`entry` comes from CashCtrl's order list."""
        raise NotImplementedError

    def _complete(self, record: dict, company: dict, mapped,
                  result: OrderResult) -> list[str]:
        """Attachment and payments. Returns German problems."""
        raise NotImplementedError

    def _outdated_file_prefix(self, record: dict) -> str | None:
        """See `OrderRequest.outdated_file_prefix`."""
        return None

    # --- sync ------------------------------------------------------------------

    def sync(self, body: dict) -> dict:
        started = time.monotonic()
        try:
            record = self._read(body["id"])
        except urlerror.HTTPError as exc:
            if exc.code != 404:
                raise
            logger.info("cashctrl %s: %s is gone", self.ORDER_TYPE,
                        body["id"])
            return {"skipped": f"{self._key}_not_found"}

        skipped = self._skip_reason(record)
        if skipped:
            return skipped

        company_id = self._company_id(record)
        company = self._moco.get_company(company_id) if company_id else None
        try:
            mapped = self._map(record, company)
            result = self._orders.sync(self._request(record, company,
                                                     mapped.order))
        except NotTransferable as exc:
            return self._not_transferable(record, exc.reasons)
        except CashCtrlAccountMissing as exc:
            return self._not_transferable(record, [str(exc)])
        outcome = self._follow_up(record, company, mapped, result)
        logger.info("cashctrl %s: id=%s %s in %.1f s, %s CashCtrl calls",
                    self.ORDER_TYPE, record["id"], result.action,
                    time.monotonic() - started, self._orders.call_count)
        return outcome

    def sync_deleted(self, body: dict) -> dict:
        """Moco sends nothing but the id. The sync never deletes, so the
        document in CashCtrl has to be handled by a person."""
        orders = self._orders.find_by_moco_id(self.ORDER_TYPE, body["id"])
        if not orders:
            return {"skipped": "not_in_cashctrl"}
        numbers = ", ".join(sorted({o["nr"] for o in orders}))
        self._feedback.hint(
            body, f"{self.RECORD_NAME} {numbers} ist in Moco gelöscht, in "
                  f"CashCtrl aber noch vorhanden", [
                "Falls sie wirklich weg soll: in CashCtrl von Hand löschen "
                "oder stornieren", self._location([o["id"] for o in orders])])
        return {"action": "deleted_in_moco",
                "order_ids": [o["id"] for o in orders]}

    @property
    def _key(self) -> str:
        return {"PURCHASE": "purchase", "SALES": "invoice"}[self.ORDER_TYPE]

    def _title(self, record: dict) -> str:
        return f"{self.RECORD_NAME} {record['identifier']}"

    # --- filter ----------------------------------------------------------------

    def _skip_reason(self, record: dict) -> dict | None:
        """Routine gates. Silent, unless the record is in CashCtrl already:
        then it stops being kept up to date, and nobody would notice."""
        if self._test_tag_filter.skips(record):
            # A test deployment labels its records as well, so the label says
            # nothing about this deployment's CashCtrl. Ask it directly.
            if (self._test_tag_filter.mode == MocoTestTagFilter.EXCLUDE
                    and self._orders.find_by_moco_id(self.ORDER_TYPE,
                                                     record["id"])):
                self._report_abandoned(record, "Label «Test»")
            return self._skipped(record, "test_tag_filter")
        reason = self._gate(record)
        if reason:
            pass
        elif date.fromisoformat(record["date"]) < self._sync_from:
            reason = ("before_start_date",
                      f"Datum vor dem {self._sync_from:%d.%m.%Y}")
        elif not Decimal(str(record.get("gross_total") or 0)):
            reason = ("zero_total", "Betrag 0")
        if not reason:
            return None
        if has_tag(record, LABEL_OK):
            self._report_abandoned(record, reason[1])
        return self._skipped(record, reason[0])

    def _skipped(self, record: dict, reason: str) -> dict:
        logger.info("cashctrl %s: skipped (%s) id=%s", self.ORDER_TYPE,
                    reason, record["id"])
        return {"skipped": reason}

    def _report_abandoned(self, record: dict, reason: str) -> None:
        self._feedback.hint(
            record, f"{self._title(record)} ist in CashCtrl, wird aber nicht "
                    f"mehr abgeglichen", [f"Grund: {reason}"])

    def _not_transferable(self, record: dict, reasons: list[str]) -> dict:
        self._feedback.flag(record, f"{self._title(record)} ist nicht in "
                                    f"CashCtrl übernommen", reasons)
        return {"skipped": "not_transferable", "reasons": reasons}

    # --- document --------------------------------------------------------------

    def _request(self, record: dict, company: dict,
                 order: CashCtrlOrder) -> OrderRequest:
        def ensure_person() -> PersonResult:
            person = self._persons.ensure(company, self.PERSON_ROLE,
                                          iban=self._document_iban(record))
            # Reported right away: if a later step fails and Moco retries,
            # the person is up to date and the warning wouldn't come again.
            if person.warnings:
                self._feedback.hint(
                    record, f"{self.PERSON_NAME} der {self._title(record)}",
                    person.warnings)
            return person

        return OrderRequest(
            order=order, moco_id=record["id"],
            moco_url=self._feedback.url(record["id"]),
            ensure_person=ensure_person,
            is_settled=lambda entry: (has_tag(record, LABEL_OK)
                                      and not has_tag(record, LABEL_CHECK)
                                      and self._is_complete(record, entry)),
            person_numbers=person_numbers(company),
            may_create=not (self._by_api and _was_reported(record)),
            outdated_file_prefix=self._outdated_file_prefix(record))

    def _follow_up(self, record: dict, company: dict, mapped,
                   result: OrderResult) -> dict:
        title = self._title(record)
        outcome = {"action": result.action, "order_ids": result.order_ids}
        if result.action == SETTLED:
            return outcome
        if result.action == FOREIGN:
            logger.info("cashctrl %s: %s wasn't created by the sync, left "
                        "alone", self.ORDER_TYPE, record["identifier"])
            return {"skipped": "not_from_sync", **outcome}
        if result.action == DUPLICATE:
            if result.report:
                self._report_duplicate(record, result)
            return outcome
        if result.action == KEPT:
            text = (f"{title} weicht in CashCtrl von Moco ab"
                    if result.order_ids else f"{title} ist nicht in CashCtrl")
            where = ([self._location(result.order_ids)] if result.order_ids
                     else [])
            self._feedback.flag(record, text, [*result.reasons, *where])
            return {**outcome, "reasons": result.reasons}

        # Known problems of the document come with every run until they are
        # solved; that's what keeps the label «CashCtrl prüfen» in place.
        problems = [*result.problems,
                    *self._complete(record, company, mapped, result)]
        location = self._location(result.order_ids)
        if problems:
            self._feedback.flag(record, f"{title} ist in CashCtrl, aber "
                                        f"unvollständig", [*problems, location])
            outcome["problems"] = problems
        else:
            self._feedback.confirm(record, f"{title} ist in CashCtrl. "
                                           f"{location}")
        return outcome

    def _report_duplicate(self, record: dict, result: OrderResult) -> None:
        advice = (f"Bitte den Beleg mit der Id {result.surplus_id} in "
                  f"CashCtrl löschen" if result.surplus_id else
                  "An beiden ist schon eine Zahlung gebucht oder beauftragt, "
                  "bitte von Hand klären")
        self._feedback.flag(
            record, f"{self._title(record)} ist in CashCtrl doppelt", [
                advice, self.DUPLICATE_RISK, self._location(result.order_ids)],
            icon="❌")

    def _location(self, order_ids: list[int]) -> str:
        # No comma between the links, it could end up as part of one.
        return "CashCtrl: " + " und ".join(
            order_url(self._cashctrl_url, order_id) for order_id in order_ids)


def _was_reported(record: dict) -> bool:
    return has_tag(record, LABEL_OK) or has_tag(record, LABEL_CHECK)


def is_first_report(record: dict, result: OrderResult) -> bool:
    """Is this the first time the sync has something to say about it?"""
    return result.action == CREATED or not _was_reported(record)


def file_name(record: dict, company: dict, extension: str) -> str:
    name = re.sub(r"[^\w .&-]", " ",
                  f"{record['identifier']} {company.get('name') or ''}")
    return f"{name[:FILE_NAME_MAX_CHARS].strip()}.{extension}"


def short_error(exc: Exception) -> str:
    """No URL: Moco's file links are signed and valid for a while."""
    if isinstance(exc, urlerror.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, CashCtrlRejected):
        return str(exc)
    return "nicht erreichbar"
