"""Unit tests for CashCtrlIdResolver."""

import copy

import pytest

from api.cashctrl_errors import CashCtrlAccountMissing, CashCtrlLookupFailed
from api.cashctrl_id_resolver import (
    CACHE_SECONDS,
    PURCHASE_CREDIT_NOTE,
    PURCHASE_INVOICE,
    SALES_INVOICE,
    CashCtrlIdResolver,
    german_text,
)


def ml(text):
    return f"<values><de>{text}</de><en>something else</en></values>"


def status(id_, name, book, closed, action=""):
    return {"id": id_, "name": ml(name), "isBook": book, "isClosed": closed,
            "actionId": action}


PURCHASE = [
    {"id": 15, "nameSingular": ml("Rechnung"), "status": [
        status(78, "Offen", True, False),
        status(80, "Zahlung beauftragt", True, False, "CREATE_PAYMENT_ORDER"),
        status(76, "Bezahlt", True, True, "BOOK_TEMPLATE_8"),
        status(79, "Storniert", True, True)]},
    {"id": 16, "nameSingular": ml("Gutschrift"), "status": [
        status(82, "Offen", True, False),
        status(83, "Erhalten", True, True),
        status(81, "Storniert", True, True)]},
]
SALES = [
    {"id": 4, "nameSingular": ml("Rechnung"), "status": [
        status(16, "Offen", True, False),
        status(18, "Bezahlt", True, True),
        status(17, "Storniert", True, True)]},
]


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.accounts = [{"id": 1, "number": "4000"},
                         {"id": 2, "number": "6500", "isInactive": True},
                         {"id": 9, "number": "2000"},
                         {"id": 8, "number": "1100"}]
        self.order_categories = {"PURCHASE": copy.deepcopy(PURCHASE),
                                 "SALES": copy.deepcopy(SALES)}

    def list_accounts(self):
        self.calls.append("accounts")
        return list(self.accounts)

    def list_taxes(self):
        return [{"id": 13, "code": "VN1"}, {"id": 14, "code": "VN2"}]

    def list_articles(self):
        return [{"id": 5, "nr": "WART"}, {"id": 6, "nr": "WART"}]

    def list_person_categories(self):
        return [{"id": 2, "name": ml("Lieferanten")}]

    def list_custom_fields(self, record_type):
        assert record_type == "ORDER"
        return [{"id": 1, "name": "moco-id", "fieldId": "customField1"},
                {"id": 2, "name": "sync-hash"}]

    def list_order_categories(self, order_type):
        return self.order_categories[order_type]


@pytest.fixture
def api():
    return FakeAPI()


def test_simple_lookups(api):
    ids = CashCtrlIdResolver(api)
    assert ids.account_id("4000") == 1
    assert ids.account_id(4000) == 1
    assert ids.tax_id("VN2") == 14
    assert ids.person_category_id("Lieferanten") == 2
    assert ids.order_custom_field("moco-id") == "customField1"


@pytest.mark.parametrize("lookup, message", [
    (lambda i: i.account_id("9999"), "Konto «9999» fehlt"),
    (lambda i: i.account_id("6500"), "inaktiv"),
    (lambda i: i.article_id("WART"), "mehrfach"),
    (lambda i: i.order_custom_field("sync-hash"), "technischen Namen"),
])
def test_missing_inactive_or_ambiguous_fails(api, lookup, message):
    with pytest.raises(CashCtrlLookupFailed, match=message):
        lookup(CashCtrlIdResolver(api))


def test_missing_account_has_its_own_type(api):
    with pytest.raises(CashCtrlAccountMissing):
        CashCtrlIdResolver(api).account_id("9999")


def test_order_categories(api):
    ids = CashCtrlIdResolver(api)
    invoice = ids.order_category(PURCHASE_INVOICE)
    assert (invoice.id, invoice.open_status_id, invoice.paid_status_id,
            invoice.cancelled_status_id, invoice.payment_ordered_status_id
            ) == (15, 78, 76, 79, 80)
    credit = ids.order_category(PURCHASE_CREDIT_NOTE)
    assert (credit.id, credit.paid_status_id) == (16, 83)
    assert credit.payment_ordered_status_id is None
    # Same German name as the purchase category, but its own id.
    assert ids.order_category(SALES_INVOICE).id == 4
    assert (invoice.order_type, invoice.account_id) == ("PURCHASE", 9)
    assert ids.order_category(SALES_INVOICE).account_id == 8


def test_account_number_finds_inactive_accounts(api):
    ids = CashCtrlIdResolver(api)
    assert ids.account_number(2) == "6500"
    with pytest.raises(CashCtrlLookupFailed, match="Id 99"):
        ids.account_number(99)


def test_account_number_reads_again_if_the_cache_is_old(api):
    cache = {}
    CashCtrlIdResolver(api, cache=cache).account_id("4000")
    api.accounts.append({"id": 3, "number": "4400"})
    assert CashCtrlIdResolver(api, cache=cache).account_number(3) == "4400"


@pytest.mark.parametrize("change", [
    lambda s: s[0].update(isBook=False),
    lambda s: s[0].update(name=ml("Eröffnet")),
    lambda s: s[1].update(actionId=""),
    lambda s: s[2].update(isClosed=False),
    lambda s: s.append(dict(s[0])),
])
def test_reconfigured_status_fails(api, change):
    change(api.order_categories["PURCHASE"][0]["status"])
    with pytest.raises(CashCtrlLookupFailed):
        CashCtrlIdResolver(api).order_category(PURCHASE_INVOICE)


def test_shared_cache_saves_calls_until_it_expires(api):
    now, cache = [0.0], {}
    for _ in range(2):
        CashCtrlIdResolver(api, cache=cache,
                           clock=lambda: now[0]).account_id("4000")
    assert api.calls == ["accounts"]
    now[0] = CACHE_SECONDS
    CashCtrlIdResolver(api, cache=cache,
                       clock=lambda: now[0]).account_id("4000")
    assert len(api.calls) == 2


def test_new_account_is_found_despite_the_cache(api):
    cache = {}
    CashCtrlIdResolver(api, cache=cache).account_id("4000")
    api.accounts.append({"id": 9, "number": "6600"})
    assert CashCtrlIdResolver(api, cache=cache).account_id("6600") == 9


def test_unknown_account_reads_once_without_cache(api):
    with pytest.raises(CashCtrlLookupFailed):
        CashCtrlIdResolver(api).account_id("1")
    assert len(api.calls) == 1


@pytest.mark.parametrize("value, expected", [
    (ml("Büro &amp; IT"), "Büro & IT"), ("plain", "plain"), (None, ""),
    (4000, "4000")])
def test_german_text(value, expected):
    assert german_text(value) == expected
