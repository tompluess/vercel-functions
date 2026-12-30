"""CashCtrlOrderWriter — finds, compares and writes one CashCtrl document.

CashCtrl accepts a document number twice without a warning, and the sync uses
no lock (E5). The protection is the order of the steps: everything slow
happens first, then the number is searched again right before the document is
created, and once more right after. Two documents are reported, never deleted.

What an existing document allows depends on its state (chapter 6 of
`specs/SPEC_cashctrl_sync.md`): a correction made by hand, a commissioned
payment or a closed month is left alone. A correction alone is reported only
if it changes what gets paid to whom, or if the document was cancelled. A
different account, tax code or text is the accountant's business, until Moco
has a change that can't be written because of it (E6).

Returns what happened as `OrderResult`; labels, comments and Telegram are the
caller's business.
"""

import logging
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Callable

from api.cashctrl_api import CashCtrlAPI, custom_values, custom_xml
from api.cashctrl_errors import CashCtrlRejected
from api.cashctrl_id_resolver import (
    PURCHASE_CREDIT_NOTE,
    PURCHASE_INVOICE,
    SALES_INVOICE,
    CashCtrlIdResolver,
    OrderCategory,
)
from api.cashctrl_order import (
    CashCtrlOrder,
    OrderLine,
    build_notes,
    describe_differences,
    file_stem,
    money,
    one_line,
    payment_differs,
    split_notes,
)
from api.cashctrl_person_service import PersonResult

logger = logging.getLogger("cashctrl_order_writer")

MOCO_ID_FIELD = "moco-id"
HASH_FIELD = "sync-hash"

CREATED = "created"
UPDATED = "updated"
UNCHANGED = "unchanged"      # nothing to write; may be corrected by hand
SETTLED = "settled"          # unchanged, and nothing left to do
KEPT = "kept"                # differs from Moco, but must not be touched
DUPLICATE = "duplicate"
FOREIGN = "foreign"          # not written by the sync, e.g. the 2026 import

_KINDS = {"PURCHASE": (PURCHASE_INVOICE, PURCHASE_CREDIT_NOTE),
          "SALES": (SALES_INVOICE,)}

# Set in CashCtrl's UI, not known to Moco. `update` would clear them.
_KEPT_FIELDS = ("currencyId", "language", "previousId", "responsiblePersonId",
                "roundingId")
_DOCUMENT_FIELDS = ("layoutId", "orgLocationId", "orgBankAccountId",
                    "recipientAddressId", "recipientBankAccountId", "header",
                    "footer", "language", "fileId", "isDisplayItemGross",
                    "isFileReplacement")


@dataclass(frozen=True)
class OrderRequest:
    """`ensure_person` creates or updates the person; it's only called when
    the document is written. `is_settled` looks at the entry from CashCtrl's
    order list and says whether attachment and payments are complete.

    `person_numbers` are all numbers the person may have: a company that gets
    a Moco number keeps its CashCtrl person, which is renumbered. That must
    count neither as another person nor as a correction by hand.

    `may_create` is False if the document was there before and nobody changed
    the record in Moco: then it was deleted in CashCtrl, probably on purpose.

    With `replaces_file`, an update detaches the document's own file (see
    `file_stem`) in the same write that changes the document. If the run stops
    before the new one is attached, the next run sees that it's missing."""
    order: CashCtrlOrder
    moco_id: int
    moco_url: str
    ensure_person: Callable[[], PersonResult]
    is_settled: Callable[[dict], bool]
    person_numbers: tuple[str, ...] = ()
    may_create: bool = True
    replaces_file: bool = False


@dataclass
class OrderResult:
    """`reasons` say in German why a document was left alone, `problems` what
    is missing on a written one. `changed` names the fields of
    `CashCtrlOrder` an update changed."""
    action: str
    order_ids: list[int] = field(default_factory=list)
    record: dict | None = None
    reasons: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    changed: set[str] = field(default_factory=set)
    # Duplicates only. Of two parallel runs, only one should report.
    report: bool = True
    surplus_id: int | None = None

    @property
    def order_id(self) -> int | None:
        return self.order_ids[0] if self.order_ids else None


@dataclass(frozen=True)
class _Stored:
    """A document as CashCtrl holds it."""
    record: dict
    document: dict
    order: CashCtrlOrder
    fingerprint: str
    moco_id: str
    manual_notes: list[str]


class CashCtrlOrderWriter:
    def __init__(self, *, api: CashCtrlAPI, ids: CashCtrlIdResolver):
        self._api = api
        self._ids = ids
        self._periods: list[dict] | None = None

    @property
    def call_count(self) -> int:
        """CashCtrl calls of this run; the plan limits them per month."""
        return self._api.call_count

    # --- sync ------------------------------------------------------------------

    def sync(self, request: OrderRequest) -> OrderResult:
        wanted = request.order
        category = self._ids.order_category(wanted.kind)
        own, others = self._search_periods(wanted.date)

        found = self._find(category, "nr", wanted.nr, own)
        if (len(found) == 1 and request.is_settled(found[0])
                and self._custom(found[0], HASH_FIELD) == wanted.fingerprint):
            return OrderResult(SETTLED, [found[0]["id"]], found[0])
        found = _by_id(found + self._find(category, "nr", wanted.nr, others))
        if not found:
            # The number may have been changed in Moco.
            found = self._find(category,
                               self._ids.order_custom_field(MOCO_ID_FIELD),
                               str(request.moco_id), own + others)
        if len(found) > 1:
            return self._duplicate(found, category)
        if found:
            return self._sync_existing(request, found[0]["id"], category)
        if not request.may_create:
            return OrderResult(KEPT, reasons=[
                "Der Beleg fehlt in CashCtrl, vermutlich wurde er dort "
                "gelöscht. Eine Änderung in Moco legt ihn wieder an"])
        return self._create(request, category, own)

    def find_by_moco_id(self, order_type: str, moco_id: int) -> list[dict]:
        """In every fiscal period, for records Moco no longer has."""
        return self._find_in(order_type,
                             self._ids.order_custom_field(MOCO_ID_FIELD),
                             str(moco_id),
                             [p["id"] for p in self._fiscal_periods()])

    # --- create ----------------------------------------------------------------

    def _create(self, request: OrderRequest, category: OrderCategory,
                own: list[int]) -> OrderResult:
        wanted = request.order
        closed = self._closed_reason(wanted.date)
        if closed:
            return OrderResult(KEPT, reasons=[closed])
        # Resolves accounts and tax codes, so it comes before the person: a
        # missing account must not leave a person without documents behind.
        fields = {**self._fields(request, category, []),
                  "statusId": category.open_status_id,
                  "accountId": category.account_id}
        person = request.ensure_person()
        fields["associateId"] = person.id

        found = self._find(category, "nr", wanted.nr, own)
        if found:
            # A parallel webhook was faster.
            if len(found) > 1:
                return self._duplicate(found, category)
            return self._sync_existing(request, found[0]["id"], category)
        order_id = self._api.create_order(fields)
        logger.info("cashctrl: created order id=%s nr=%s", order_id, wanted.nr)

        found = self._find(category, "nr", wanted.nr, own)
        if len(found) > 1:
            result = self._duplicate(found, category)
            # Both runs may see both documents. The later one always does.
            result.report = order_id == max(result.order_ids)
            return result
        result = OrderResult(CREATED, [order_id])
        self._finish(request, result, person)
        return result

    # --- existing document -----------------------------------------------------

    def _sync_existing(self, request: OrderRequest, order_id: int,
                       category: OrderCategory) -> OrderResult:
        wanted = request.order
        stored = self._read(order_id, category)
        if not stored.fingerprint:
            return OrderResult(FOREIGN, [order_id], stored.record)
        if stored.moco_id != str(request.moco_id):
            return self._kept(stored, [
                "Die Belegnummer gehört in CashCtrl zu einem anderen Beleg "
                "aus Moco"])

        moco_unchanged = stored.fingerprint == wanted.fingerprint
        numbers = {stored.order.person_nr}
        if stored.order.person_nr in request.person_numbers:
            numbers.update(request.person_numbers)
            stored = replace(stored, order=replace(
                stored.order, person_nr=wanted.person_nr))
        cashctrl_unchanged = any(
            replace(stored.order, person_nr=number).matches_fingerprint(
                stored.fingerprint) for number in numbers)
        differing = stored.order.differing_fields(wanted)
        if stored.record["statusId"] == category.cancelled_status_id:
            return self._kept(stored, [
                "Der Beleg ist in CashCtrl storniert",
                *describe_differences(wanted, stored.order)])
        blocked = self._blocked_reason(stored, wanted, differing, category)

        if not differing:
            if not moco_unchanged and not blocked:
                # Corrected on both sides, or the person was renumbered.
                # Remember the new state, otherwise the next change in Moco
                # would look like a conflict.
                self._write(request, stored, category,
                            stored.record["associateId"])
            return OrderResult(UNCHANGED, [order_id], stored.record)
        if (moco_unchanged and differing <= {"reference", "iban"}
                and not stored.order.reference
                and (wanted.reference or not stored.order.iban)):
            # Payment details were never set: an earlier run was interrupted,
            # or the person had no such account.
            result = OrderResult(UNCHANGED, [order_id])
            self._finish(request, result, request.ensure_person())
            return result
        if not cashctrl_unchanged:
            # A new person number alone is no change in Moco either.
            if any(replace(wanted, person_nr=number).fingerprint
                   == stored.fingerprint
                   for number in {wanted.person_nr, *request.person_numbers}):
                if payment_differs(wanted, stored.order):
                    return self._kept(stored, [
                        "Der Beleg wurde in CashCtrl von Hand geändert. Falls "
                        "das stimmt, bitte in Moco nachtragen",
                        *describe_differences(wanted, stored.order)])
                logger.info("cashctrl: order id=%s nr=%s was corrected by "
                            "hand, nothing new in Moco; fields=%s", order_id,
                            wanted.nr, sorted(differing))
                return OrderResult(UNCHANGED, [order_id], stored.record)
            return self._kept(stored, [
                "Der Beleg wurde in CashCtrl von Hand geändert",
                *describe_differences(wanted, stored.order)])

        if blocked:
            return self._kept(stored, [
                blocked, *describe_differences(wanted, stored.order)])

        person = request.ensure_person()
        self._write(request, stored, category, person.id,
                    detach_file=request.replaces_file)
        logger.info("cashctrl: updated order id=%s nr=%s fields=%s", order_id,
                    wanted.nr, sorted(differing))
        result = OrderResult(UPDATED, [order_id], changed=differing)
        self._finish(request, result, person,
                     person_changed=person.id != stored.record["associateId"])
        return result

    def _blocked_reason(self, stored: _Stored, wanted: CashCtrlOrder,
                        differing: set[str],
                        category: OrderCategory) -> str | None:
        record = stored.record
        if "kind" in differing:
            return ("Aus der Rechnung wurde eine Gutschrift oder umgekehrt, "
                    "bitte in CashCtrl von Hand anpassen")
        if record["statusId"] == category.payment_ordered_status_id:
            return "Die Zahlung ist in CashCtrl schon beauftragt"
        if (_has_payment(record) or record.get("isClosed") is True) and (
                differing & {"person_nr", "date"}
                or wanted.total != stored.order.total):
            return ("Der Beleg ist in CashCtrl schon bezahlt; Person, Datum "
                    "und Total lassen sich nicht mehr ändern")
        extras = _manual_extras(record)
        if extras:
            return f"Der Beleg enthält in CashCtrl {extras}"
        return (self._closed_reason(stored.order.date)
                or self._closed_reason(wanted.date))

    @staticmethod
    def _kept(stored: _Stored, reasons: list[str]) -> OrderResult:
        return OrderResult(KEPT, [stored.record["id"]], stored.record,
                           reasons)

    @staticmethod
    def _duplicate(found: list[dict], category: OrderCategory) -> OrderResult:
        """Suggests deleting the later one, unless money already moved."""
        def is_free(entry):
            return (not _has_payment(entry) and entry.get("statusId")
                    != category.payment_ordered_status_id)

        ids = sorted(e["id"] for e in found)
        free = [e["id"] for e in found if is_free(e)]
        return OrderResult(DUPLICATE, ids,
                           surplus_id=max(free) if free else None)

    # --- write -----------------------------------------------------------------

    def _fields(self, request: OrderRequest, category: OrderCategory,
                manual_notes: list[str], custom: str | None = None) -> dict:
        order = request.order
        values = {**custom_values(custom),
                  self._ids.order_custom_field(MOCO_ID_FIELD):
                      str(request.moco_id),
                  self._ids.order_custom_field(HASH_FIELD): order.fingerprint}
        items = []
        for line in order.lines:
            item = {"accountId": self._ids.account_id(line.account_no),
                    "name": line.name, "quantity": 1,
                    "unitPrice": line.amount}
            if line.tax_code:
                item["taxId"] = self._ids.tax_id(line.tax_code)
            if line.article_nr:
                item["inventoryId"] = self._ids.article_id(line.article_nr)
                item["articleNr"] = line.article_nr
            items.append(item)
        return {"categoryId": category.id, "nr": order.nr, "date": order.date,
                "dueDays": order.due_days, "description": order.description,
                "isDisplayItemGross": True, "items": items,
                "custom": custom_xml(values),
                "notes": build_notes(request.moco_url, order, manual_notes)}

    def _write(self, request: OrderRequest, stored: _Stored,
               category: OrderCategory, person_id: int, *,
               detach_file: bool = False) -> None:
        record = stored.record
        files = [a for a in record.get("attachments") or []
                 if not (detach_file and has_own_file({"attachments": [a]},
                                                      stored.order.nr))]
        fields = {
            **{k: record.get(k) for k in _KEPT_FIELDS},
            **self._fields(request, category, stored.manual_notes,
                           record.get("custom")),
            "associateId": person_id,
            "accountId": record["accountId"],
            "statusId": record["statusId"],
            "attachments": [{"fileId": a["fileId"]} for a in files] or None,
        }
        if record.get("groupId") != record["id"]:
            fields["groupId"] = record.get("groupId")
        self._api.update_order(record["id"], fields)

    def _finish(self, request: OrderRequest, result: OrderResult,
                person: PersonResult, *, person_changed: bool = False) -> None:
        """Payment details, then check what CashCtrl made of it all."""
        wanted, order_id = request.order, result.order_id
        try:
            self._set_payment_details(order_id, wanted, person,
                                      person_changed, result.problems)
        except CashCtrlRejected as exc:
            result.problems.append(f"IBAN oder Zahlungsreferenz ist nicht "
                                   f"gesetzt ({exc})")
        stored = self._read(order_id, self._ids.order_category(wanted.kind))
        result.record = stored.record
        total = Decimal(money(stored.record.get("total")))
        if total != wanted.total:
            result.problems.append(f"Das Total in CashCtrl ist {total} statt "
                                   f"{wanted.total}")
        payable = Decimal(money(stored.record.get("open")))
        if result.action == CREATED and payable != total:
            # Seen with reverse-charge codes: the tax was taken off what the
            # supplier gets.
            result.problems.append(f"Offen sind in CashCtrl {payable} statt "
                                   f"{total}, bitte vor dem Bezahlen prüfen")
        # A value CashCtrl stores differently would look like a correction
        # by hand from now on. Payment details have their own message.
        differing = stored.order.differing_fields(wanted) - {"reference",
                                                             "iban"}
        if differing:
            compared = replace(stored.order, iban=wanted.iban,
                               reference=wanted.reference)
            result.problems += describe_differences(wanted, compared)

    def _set_payment_details(self, order_id: int, wanted: CashCtrlOrder,
                             person: PersonResult, person_changed: bool,
                             problems: list[str]) -> None:
        document = self._api.read_order_document(order_id)
        if wanted.iban and person.bank_account_id is None:
            problems.append("Die IBAN fehlt in CashCtrl bei der Person")
            return
        iban_differs = wanted.iban and _compact(
            document.get("recipientIban")) != wanted.iban
        if not (iban_differs or person_changed or wanted.reference
                != (document.get("customReference") or "")):
            return
        fields = {k: document.get(k) for k in _DOCUMENT_FIELDS}
        fields["customReference"] = wanted.reference or None
        if wanted.iban or person_changed:
            fields["recipientBankAccountId"] = person.bank_account_id
        if person_changed:
            # The ids still point to the previous person.
            fields["recipientAddressId"] = self._main_address_id(person.id)
        self._api.update_order_document(order_id, fields)

    def _main_address_id(self, person_id: int) -> int | None:
        addresses = self._api.read_person(person_id).get("addresses") or []
        return next((a["id"] for a in addresses if a.get("type") == "MAIN"),
                    None)

    # --- attachment and payment ------------------------------------------------

    def attach(self, record: dict, name: str, mime_type: str,
               content: bytes) -> None:
        """`record` is the document as last read; its files stay attached."""
        self._api.set_order_attachments(record["id"], [
            self._api.upload_file(name, mime_type, content),
            *(a["fileId"] for a in record.get("attachments") or [])])

    def book_payment(self, kind: str, order_id: int, *, account_no: str,
                     amount: Decimal, date: str, reference: str,
                     description: str) -> str | None:
        """Book a payment once and mark the document as paid when settled.

        `reference` identifies the payment: an entry that carries it already
        is not booked again. Returns a German problem, or None.
        """
        def booked() -> list[dict]:
            return [e for e in self._api.list_book_entries(order_id)
                    if e.get("reference") == reference]

        category = self._ids.order_category(kind)
        account_id = self._ids.account_id(account_no)
        if not booked():
            record = self._api.read_order(order_id)
            if amount > Decimal(money(record["open"])):
                return (f"Die Zahlung von {money(amount)} ist höher als der "
                        f"offene Betrag von {money(record['open'])}")
            closed = self._closed_reason(date)
            if closed:
                return f"Die Zahlung ist nicht gebucht. {closed}"
            self._api.create_book_entry(order_id, {
                "accountId": account_id, "amount": money(amount),
                "date": date, "reference": reference,
                "description": description})
            if len(booked()) > 1:
                return ("Die Zahlung ist in CashCtrl doppelt gebucht, bitte "
                        "eine der beiden löschen")
        record = self._api.read_order(order_id)
        if (not Decimal(money(record["open"]))
                and record["statusId"] == category.open_status_id):
            self._api.update_order_status(order_id, category.paid_status_id)
        return None

    # --- read ------------------------------------------------------------------

    def _read(self, order_id: int, category: OrderCategory) -> _Stored:
        record = self._api.read_order(order_id)
        document = self._api.read_order_document(order_id)
        person = self._api.read_person(record["associateId"])
        own_notes, manual_notes = split_notes(record.get("notes"))
        kind = next((k for k in _KINDS[category.order_type]
                     if self._ids.order_category(k).id
                     == record["categoryId"]), "other")
        order = CashCtrlOrder(
            kind=kind,
            nr=record.get("nr") or "",
            date=record["date"][:10],
            due_days=record.get("dueDays") or 0,
            person_nr=person.get("nr") or "",
            description=one_line(record.get("description")),
            lines=tuple(OrderLine(
                account_no=self._ids.account_number(i["accountId"]),
                name=one_line(i.get("name")),
                amount=money(i.get("grossTotal") or 0),
                tax_code=i.get("taxCode") or "")
                for i in _items(record)),
            reference=document.get("customReference") or "",
            iban=_compact(document.get("recipientIban")),
            notes=own_notes)
        return _Stored(record, document, order,
                       self._custom(record, HASH_FIELD),
                       self._custom(record, MOCO_ID_FIELD), manual_notes)

    def _custom(self, record: dict, name: str) -> str:
        return custom_values(record.get("custom")).get(
            self._ids.order_custom_field(name), "")

    # --- search and fiscal periods ---------------------------------------------

    def _find(self, category: OrderCategory, field_name: str, value: str,
              period_ids: list[int]) -> list[dict]:
        return self._find_in(category.order_type, field_name, value,
                             period_ids)

    def _find_in(self, order_type: str, field_name: str, value: str,
                 period_ids: list[int]) -> list[dict]:
        return _by_id([o for period_id in period_ids
                       for o in self._api.find_orders(order_type, field_name,
                                                      value, period_id)])

    def _fiscal_periods(self) -> list[dict]:
        if self._periods is None:
            self._periods = sorted(self._api.list_fiscal_periods(),
                                   key=lambda p: p["start"])
        return self._periods

    def _search_periods(self, date: str) -> tuple[list[int], list[int]]:
        """The date's own period, and the ones before and after it."""
        periods = self._fiscal_periods()
        before = [p["id"] for p in periods if p["end"][:10] < date]
        own = [p["id"] for p in periods
               if p["start"][:10] <= date <= p["end"][:10]]
        after = [p["id"] for p in periods if p["start"][:10] > date]
        return own, before[-1:] + after[:1]

    def _closed_reason(self, date: str) -> str | None:
        """CashCtrl's refusal has no error code, so this is checked first."""
        month = date[:7]
        for period in self._fiscal_periods():
            if period["start"][:10] <= date <= period["end"][:10]:
                if (period.get("isClosed") is True
                        or month in (period.get("closedMonthIds") or [])):
                    return (f"Der Monat {month[5:]}.{month[:4]} ist in "
                            f"CashCtrl abgeschlossen")
                return None
        return f"Das Geschäftsjahr {date[:4]} fehlt in CashCtrl"


def _by_id(orders: list[dict]) -> list[dict]:
    """An open order is listed in two periods."""
    return list({o["id"]: o for o in orders}.values())


def _items(record: dict) -> list[dict]:
    return [i for i in record.get("items") or []
            if i.get("type", "ARTICLE") == "ARTICLE"]


def has_own_file(record: dict, nr: str) -> bool:
    return any(str(a.get("name") or "").startswith(file_stem(nr))
               for a in record.get("attachments") or [])


def _has_payment(record: dict) -> bool:
    return (record.get("open") is not None
            and money(record["open"]) != money(record["total"]))


def _manual_extras(record: dict) -> str | None:
    """Things an update would lose, because Moco doesn't know them."""
    items = record.get("items") or []
    if record.get("currencyId"):
        return "eine Fremdwährung"
    if record.get("discountPercentage") or any(
            i.get("discountPercentage") for i in items):
        return "einen Rabatt"
    if any(i.get("allocations") for i in items):
        return "Kostenstellen"
    if len(_items(record)) != len(items):
        return "zusätzliche Textzeilen"
    return None


def _compact(value) -> str:
    return "".join(c for c in str(value or "") if c.isalnum()).upper()
