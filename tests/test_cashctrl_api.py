"""Unit tests for CashCtrlAPI — encoding, response checks, rate limit."""

import base64
import http.client
import io
import json
from urllib import error as urlerror
from urllib import parse as urlparse

import pytest

from api.cashctrl_api import (
    CashCtrlAPI,
    _NoRedirect,
    custom_values,
    custom_xml,
)
from api.cashctrl_errors import CashCtrlRateLimited, CashCtrlRejected


class FakeOpener:
    """Answers with the queued bodies / exceptions, last one repeating."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        answer = (self.answers.pop(0) if len(self.answers) > 1
                  else self.answers[0])
        if isinstance(answer, Exception):
            raise answer
        raw = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return io.BytesIO(raw)

    def query(self, n=0):
        return dict(urlparse.parse_qsl(
            urlparse.urlsplit(self.requests[n].full_url).query))

    def form(self, n=0):
        return dict(urlparse.parse_qsl(self.requests[n].data.decode()))


def http_error(code):
    return urlerror.HTTPError("https://x", code, "msg", {}, io.BytesIO(b""))


def make(*answers):
    opener, sleeps = FakeOpener(*answers), []
    api = CashCtrlAPI(subdomain="example", api_key="key", opener=opener,
                      sleep=sleeps.append)
    return api, opener, sleeps


def test_get_uses_basic_auth_with_key_as_user():
    api, opener, _ = make({"data": [], "total": 0})
    api.list_accounts()
    req = opener.requests[0]
    assert req.get_method() == "GET"
    assert req.full_url.startswith(
        "https://example.cashctrl.com/api/v1/account/list.json?")
    assert req.headers["Authorization"] == (
        "Basic " + base64.b64encode(b"key:").decode())
    assert opener.query()["lang"] == "de"


@pytest.mark.parametrize("subdomain", ["", "example.cashctrl.com", "a/b", None])
def test_rejects_anything_but_a_bare_subdomain(subdomain):
    with pytest.raises(ValueError):
        CashCtrlAPI(subdomain=subdomain, api_key="key")


def test_redirects_are_not_followed():
    assert _NoRedirect().redirect_request(None, None, 302, "", {}, "x") is None


def test_write_is_form_encoded():
    api, opener, _ = make({"success": True, "insertId": 7})
    new_id = api.create_person({"company": "Müller & Co", "isVendor": True,
                                "isCustomer": False, "vatUid": None,
                                "addresses": [{"city": "Zürich"}]})
    assert new_id == 7
    assert opener.requests[0].get_method() == "POST"
    assert opener.form() == {"company": "Müller & Co", "isVendor": "true",
                             "isCustomer": "false",
                             "addresses": '[{"city": "Zürich"}]'}


def test_update_sends_the_id():
    api, opener, _ = make({"success": True})
    api.update_person(5, {"company": "A"})
    assert opener.form() == {"company": "A", "id": "5"}


def test_success_false_is_an_error_despite_http_200():
    api, _, _ = make({"success": False, "errors": [
        {"field": "nr", "message": "schon verwendet"},
        {"field": None, "message": "Monat abgeschlossen"}]})
    with pytest.raises(CashCtrlRejected) as exc:
        api.create_person({"nr": "K0001"})
    assert str(exc.value) == ("CashCtrl person/create.json: nr: schon "
                              "verwendet; Monat abgeschlossen")
    assert exc.value.concerns("nr")
    assert not exc.value.concerns("date")


def test_error_message_without_list():
    api, _, _ = make({"success": False, "errorMessage": "gibt es nicht",
                      "data": None})
    with pytest.raises(CashCtrlRejected, match="gibt es nicht"):
        api.read_person(1)


@pytest.mark.parametrize("answer", [b"<html>", [1], {"success": True}])
def test_unexpected_answer_is_rejected(answer):
    api, _, _ = make(answer)
    with pytest.raises(CashCtrlRejected):
        api.list_accounts()


def test_create_without_id_is_rejected():
    api, _, _ = make({"success": True})
    with pytest.raises(CashCtrlRejected, match="ohne Id"):
        api.create_person({})


def test_truncated_list_is_rejected():
    api, opener, _ = make({"data": [{"id": 1}], "total": 2})
    with pytest.raises(CashCtrlRejected, match="1 von 2"):
        api.list_articles()
    assert int(opener.query()["limit"]) >= 100_000


def test_find_persons_filters_by_exact_number():
    api, opener, _ = make({"total": 2, "data": [
        {"id": 1, "nr": "k0001"}, {"id": 2, "nr": "K00010"}]})
    assert [p["id"] for p in api.find_persons_by_nr("K0001")] == [1]
    assert json.loads(opener.query()["filter"]) == [
        {"field": "nr", "comparison": "eq", "value": "K0001"}]


def test_order_categories_name_their_type():
    api, opener, _ = make({"data": []})
    api.list_order_categories("PURCHASE")
    assert opener.query()["type"] == "PURCHASE"


def test_rate_limit_is_retried():
    api, _, sleeps = make(http_error(429), {"data": []})
    assert api.list_taxes() == []
    assert sleeps == [1]
    assert api.call_count == 2


def test_lasting_rate_limit_asks_for_a_webhook_retry():
    api, _, sleeps = make(http_error(429))
    with pytest.raises(CashCtrlRateLimited) as exc:
        api.list_taxes()
    # The endpoints map URLError (but not HTTPError 4xx) to 502.
    assert isinstance(exc.value, urlerror.URLError)
    assert not isinstance(exc.value, urlerror.HTTPError)
    assert sleeps == [1, 2]
    assert api.call_count == 3


@pytest.mark.parametrize("code", [401, 500])
def test_other_http_errors_propagate_at_once(code):
    api, opener, _ = make(http_error(code))
    with pytest.raises(urlerror.HTTPError):
        api.list_taxes()
    assert len(opener.requests) == 1


def test_there_is_no_way_to_delete():
    assert not [n for n in dir(CashCtrlAPI) if "delete" in n]


# --- orders and files --------------------------------------------------------

def test_order_search_names_the_period_and_checks_the_result():
    api, opener, _ = make({"total": 2, "data": [
        {"id": 1, "nr": "E270001"}, {"id": 2, "nr": "E270002"}]})
    assert [o["id"] for o in api.find_orders("PURCHASE", "nr", "E270001", 5)
            ] == [1]
    query = opener.query()
    assert (query["type"], query["fiscalPeriodId"]) == ("PURCHASE", "5")
    assert json.loads(query["filter"]) == [
        {"field": "nr", "comparison": "eq", "value": "E270001"}]


def test_order_search_by_custom_field():
    api, _, _ = make({"total": 2, "data": [
        {"id": 1, "custom": custom_xml({"customField1": "900"})},
        {"id": 2, "custom": None}]})
    assert [o["id"] for o in api.find_orders("PURCHASE", "customField1", "900",
                                             5)] == [1]


def test_custom_values_round_trip():
    values = {"customField1": "a & <b>", "customField2": ""}
    assert custom_values(custom_xml(values)) == values
    assert custom_values(None) == {}
    with pytest.raises(CashCtrlRejected):
        custom_values("<values><x>")


def test_order_writes_name_the_order():
    api, opener, _ = make({"success": True, "insertId": 3})
    api.update_order(3, {"nr": "x", "items": [{"name": "ä"}]})
    assert opener.form(0)["id"] == "3"
    assert json.loads(opener.form(0)["items"]) == [{"name": "ä"}]
    api.update_order_status(3, 76)
    assert opener.form(1) == {"ids": "3", "statusId": "76"}
    assert api.create_book_entry(3, {"amount": "1.00"}) == 3
    assert opener.form(2)["orderIds"] == "3"
    api.set_order_attachments(3, [4, 5])
    assert opener.form(3) == {"id": "3", "fileIds": "4,5"}


def prepared(url):
    return {"success": True, "data": [{"fileId": 24, "writeUrl": url}]}


def test_upload_sends_the_file_without_the_api_key():
    api, opener, _ = make(
        prepared("https://storage.eu.oraclecloud.com/p/x"), b"")
    assert api.upload_file("a.pdf", "application/pdf", b"%PDF") == 24
    assert json.loads(opener.form(0)["files"]) == [
        {"name": "a.pdf", "mimeType": "application/pdf", "size": 4}]
    upload = opener.requests[1]
    assert (upload.get_method(), upload.data) == ("PUT", b"%PDF")
    assert not upload.has_header("Authorization")


@pytest.mark.parametrize("url", [
    "http://storage.oraclecloud.com/x", "https://oraclecloud.com.example/x",
    "https://evil-oraclecloud.com/x", "", None])
def test_upload_refuses_unexpected_hosts(url):
    api, opener, _ = make(prepared(url))
    with pytest.raises(CashCtrlRejected, match="Upload-Ziel"):
        api.upload_file("a.pdf", "application/pdf", b"%PDF")
    assert len(opener.requests) == 1


@pytest.mark.parametrize("error", [
    TimeoutError(), ConnectionResetError(),
    http.client.RemoteDisconnected("closed")])
def test_lost_answer_is_an_infrastructure_failure(error):
    api, _, _ = make(error)
    with pytest.raises(urlerror.URLError):
        api.create_order({"nr": "x"})
