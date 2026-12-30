"""CashCtrlIdResolver — translates stable names into CashCtrl's numeric ids.

Ids differ between the test organization and the live account, so none of
them live in code or env vars. Accounts are found by number, tax codes by
code, articles by number, categories and statuses by their German name.

A missing, inactive or ambiguous entry raises `CashCtrlLookupFailed`. Callers
resolve everything they need before the first write, so a renamed status
can't leave a half-finished record behind.

`cache` may be shared between invocations of a warm function instance (one
dict per organization). Entries expire after an hour. A name that isn't in a
cached list triggers one fresh read, so an account added in CashCtrl works
right away.
"""

import html
import re
import time
from dataclasses import dataclass

from api.cashctrl_api import CashCtrlAPI
from api.cashctrl_errors import CashCtrlAccountMissing, CashCtrlLookupFailed

CACHE_SECONDS = 3600

PURCHASE_INVOICE = "purchase_invoice"
PURCHASE_CREDIT_NOTE = "purchase_credit_note"
SALES_INVOICE = "sales_invoice"

PAYMENT_ORDER_ACTION = "CREATE_PAYMENT_ORDER"


@dataclass(frozen=True)
class _OrderKind:
    order_type: str
    category: str
    paid_status: str
    has_payment_order: bool
    account: str


_ORDER_KINDS = {
    PURCHASE_INVOICE: _OrderKind("PURCHASE", "Rechnung", "Bezahlt", True,
                                 "2000"),
    PURCHASE_CREDIT_NOTE: _OrderKind("PURCHASE", "Gutschrift", "Erhalten",
                                     False, "2000"),
    SALES_INVOICE: _OrderKind("SALES", "Rechnung", "Bezahlt", False, "1100"),
}


@dataclass(frozen=True)
class OrderCategory:
    """Ids of one order category and the statuses the sync works with."""
    id: int
    open_status_id: int
    paid_status_id: int
    cancelled_status_id: int
    payment_ordered_status_id: int | None
    order_type: str
    account_id: int  # payables or receivables


class CashCtrlIdResolver:
    def __init__(self, api: CashCtrlAPI, *, cache: dict | None = None,
                 clock=time.monotonic):
        self._api = api
        self._cache = {} if cache is None else cache
        self._clock = clock

    def account_id(self, number: str) -> int:
        try:
            return self._active("accounts", self._api.list_accounts,
                                "number", number, "Konto")["id"]
        except CashCtrlLookupFailed as exc:
            raise CashCtrlAccountMissing(str(exc)) from exc

    def account_number(self, account_id: int) -> str:
        """Reverse lookup. Inactive accounts count: old orders use them."""
        for attempt in range(2):
            entries, from_cache = self._entries("accounts",
                                                self._api.list_accounts)
            for entry in entries:
                if entry.get("id") == account_id:
                    return str(entry["number"])
            if not from_cache:
                break
            self._cache.pop("accounts", None)
        raise CashCtrlLookupFailed(
            f"Konto mit der Id {account_id} fehlt in CashCtrl")

    def tax_id(self, code: str) -> int:
        return self._active("taxes", self._api.list_taxes, "code", code,
                            "Steuercode")["id"]

    def article_id(self, nr: str) -> int:
        return self._active("articles", self._api.list_articles, "nr", nr,
                            "Artikel")["id"]

    def person_category_id(self, name: str) -> int:
        return self._active("person_categories",
                            self._api.list_person_categories, "name", name,
                            "Personenkategorie")["id"]

    def order_custom_field(self, name: str) -> str:
        """Technical name (`customField1`) of a custom field on orders."""
        entry = self._active("order_custom_fields",
                             lambda: self._api.list_custom_fields("ORDER"),
                             "name", name, "Eigenes Feld für Belege")
        if not entry.get("fieldId"):
            raise CashCtrlLookupFailed(
                f"Eigenes Feld «{name}» hat keinen technischen Namen")
        return entry["fieldId"]

    def order_category(self, kind: str) -> OrderCategory:
        """Category and statuses for one of the `*_INVOICE`/`*_NOTE` kinds.

        The names alone could belong to a category someone built for another
        purpose, so the flags are checked too: "Offen" has to post to the
        ledger, "Bezahlt" has to post and close the record.
        """
        spec = _ORDER_KINDS[kind]
        label = f"Belegkategorie ({spec.order_type})"
        category = self._active(
            f"order_categories:{spec.order_type}",
            lambda: self._api.list_order_categories(spec.order_type),
            "nameSingular", spec.category, label)
        ordered = None
        if spec.has_payment_order:
            ordered = _status(category, "Zahlung beauftragt", is_book=True,
                              is_closed=False)
            if ordered.get("actionId") != PAYMENT_ORDER_ACTION:
                raise CashCtrlLookupFailed(
                    "Status «Zahlung beauftragt» löst keinen "
                    "Zahlungsauftrag aus")
        return OrderCategory(
            id=category["id"],
            open_status_id=_status(category, "Offen", is_book=True,
                                   is_closed=False)["id"],
            paid_status_id=_status(category, spec.paid_status, is_book=True,
                                   is_closed=True)["id"],
            cancelled_status_id=_status(category, "Storniert", is_book=True,
                                        is_closed=True)["id"],
            payment_ordered_status_id=ordered["id"] if ordered else None,
            order_type=spec.order_type,
            account_id=self.account_id(spec.account),
        )

    # --- lookup ----------------------------------------------------------------

    def _active(self, list_name: str, load, field: str, wanted: str,
                label: str) -> dict:
        wanted = str(wanted)
        entries, from_cache = self._entries(list_name, load)
        matches = _matching(entries, field, wanted)
        if from_cache and len(matches) != 1:
            self._cache.pop(list_name, None)
            entries, _ = self._entries(list_name, load)
            matches = _matching(entries, field, wanted)
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise CashCtrlLookupFailed(
                f"{label} «{wanted}» gibt es in CashCtrl mehrfach")
        raise CashCtrlLookupFailed(
            f"{label} «{wanted}» fehlt in CashCtrl oder ist inaktiv")

    def _entries(self, list_name: str, load) -> tuple[list[dict], bool]:
        cached = self._cache.get(list_name)
        if cached and self._clock() < cached[0]:
            return cached[1], True
        entries = load()
        self._cache[list_name] = (self._clock() + CACHE_SECONDS, entries)
        return entries, False


def german_text(value) -> str:
    """German part of `<values><de>…</de>…</values>`; plain text as is."""
    text = str(value or "")
    match = re.search(r"<de>(.*?)</de>", text, re.DOTALL)
    return html.unescape(match[1] if match else text).strip()


def _matching(entries: list[dict], field: str, wanted: str) -> list[dict]:
    return [e for e in entries
            if german_text(e.get(field)) == wanted
            and e.get("isInactive") is not True]


def _status(category: dict, name: str, *, is_book: bool,
            is_closed: bool) -> dict:
    where = german_text(category.get("nameSingular"))
    matches = [s for s in category.get("status") or []
               if german_text(s.get("name")) == name]
    if len(matches) != 1:
        raise CashCtrlLookupFailed(
            f"Status «{name}» gibt es in der Kategorie «{where}» "
            f"{len(matches)}-mal statt einmal")
    status = matches[0]
    if (status.get("isBook") is not is_book
            or status.get("isClosed") is not is_closed):
        raise CashCtrlLookupFailed(
            f"Status «{name}» in der Kategorie «{where}» ist anders "
            f"eingestellt als erwartet (gebucht/abgeschlossen)")
    return status
