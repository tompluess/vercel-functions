"""End-to-end tests for the CashCtrl endpoints: signature, wiring, events
and error mapping. CashCtrl is the in-memory fake, Moco and Telegram are
stubbed at urlopen. All data is made up."""

import json
from datetime import datetime, timezone
from urllib import error as urlerror

import pytest
from fastapi.testclient import TestClient

import api.index as index
from api.cashctrl_errors import CashCtrlRejected
from tests.cashctrl_data import company, customer, invoice, project, purchase
from tests.cashctrl_fake import FakeCashCtrl
from tests.conftest import FakeUrlopenResponse, signed_headers

ENV = {"CASHCTRL_SUBDOMAIN": "example", "CASHCTRL_API_KEY": "key",
       "CASHCTRL_SYNC_FROM_DATE": "2027-01-01",
       "CASHCTRL_PRIVATE_ACCOUNT_MAP": '{"7": "2110"}'}


@pytest.fixture
def state(set_env, monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    fake = FakeCashCtrl()
    state = {"cashctrl": fake, "purchase": purchase(), "calls": [],
             "invoice": invoice(), "company": company(),
             "comments": []}

    def build(*, subdomain, api_key):
        assert (subdomain, api_key) == ("example", "key")
        return fake

    def urlopen(req, timeout=None):
        payload = json.loads(req.data) if req.data else None
        state["calls"].append((req.get_method(), req.full_url, payload))
        if "/purchases/900" in req.full_url:
            return FakeUrlopenResponse(json.dumps(state["purchase"]).encode())
        if "/invoices/700" in req.full_url:
            return FakeUrlopenResponse(
                b"%PDF-1.4" if req.full_url.endswith(".pdf")
                else json.dumps(state["invoice"]).encode())
        if "/projects/5" in req.full_url:
            return FakeUrlopenResponse(json.dumps(project("Wartung")).encode())
        if "/companies/42" in req.full_url:
            return FakeUrlopenResponse(json.dumps(state["company"]).encode())
        if "/comments" in req.full_url:
            if payload:
                state["comments"].append({
                    **payload, "created_at":
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
            return FakeUrlopenResponse(json.dumps(state["comments"]).encode())
        if "files.example" in req.full_url:
            return FakeUrlopenResponse(b"%PDF-1.4")
        return FakeUrlopenResponse(b"{}")

    import api.moco_client as moco_mod
    monkeypatch.setattr(moco_mod.urlrequest, "urlopen", urlopen)
    monkeypatch.setattr(index, "CashCtrlAPI", build)
    monkeypatch.setattr(index, "_cashctrl_id_cache", {})
    return state


def post(event="create", target="Purchase", body=None, **headers):
    raw = json.dumps(body or {"id": 900}).encode()
    return TestClient(index.app).post(
        "/api/cashctrl-expense-sync", content=raw,
        headers={**signed_headers(raw, event=event, target=target),
                 **headers})


def post_invoice(state, event="update", target="Invoice", **headers):
    state["company"] = customer()
    raw = json.dumps({"id": 700}).encode()
    return TestClient(index.app).post(
        "/api/cashctrl-invoice-sync", content=raw,
        headers={**signed_headers(raw, event=event, target=target),
                 **headers})


def telegram(state):
    return [p["text"] for _, url, p in state["calls"] if "telegram" in url]


def test_creates_the_document_and_labels_the_purchase(state):
    response = post()
    assert response.status_code == 200
    assert response.json()["action"] == "created"
    assert len(state["cashctrl"].orders) == 1
    assert ("PATCH", "https://solar.mocoapp.com/api/v1/taggings/Purchase/900",
            {"tags": ["CashCtrl"]}) in state["calls"]
    assert telegram(state) == []


def test_replaces_the_warning_label(state):
    state["purchase"]["tags"] = ["CashCtrl prüfen"]
    post()
    assert ("DELETE", "https://solar.mocoapp.com/api/v1/taggings/Purchase/900",
            {"tags": ["CashCtrl prüfen"]}) in state["calls"]


def test_delete_event(state):
    post()
    response = post(event="delete")
    assert response.json()["action"] == "deleted_in_moco"
    assert "gelöscht" in telegram(state)[0]


def test_message_is_not_repeated_by_the_next_webhook(state):
    state["purchase"]["company"] = None
    post()
    state["purchase"]["tags"] = ["CashCtrl prüfen"]
    post(event="update")
    assert len(telegram(state)) == 1


def test_origin_header_reaches_the_service(state):
    """Nobody touched the purchase: a deleted document isn't recreated."""
    state["purchase"]["tags"] = ["CashCtrl"]
    response = post(event="update", **{"x-moco-origin": "api"})
    assert response.json()["action"] == "kept"
    assert post(event="update").json()["action"] == "created"


def test_test_deployment_marks_its_messages(state, monkeypatch):
    monkeypatch.setenv("MOCO_TEST_TAG_FILTER", "only")
    state["purchase"].update(company=None, tags=["Test"])
    post()
    assert telegram(state)[0].startswith("[TEST] ⚠️")


def test_rejected_write_is_acknowledged_and_reported(state):
    state["cashctrl"].fail["create_order"] = [
        CashCtrlRejected("order/create.json", "nein")]
    response = post()
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "cashctrl_error" in telegram(state)[0]


def test_unreachable_cashctrl_makes_moco_retry(state):
    state["cashctrl"].fail["create_order"] = [urlerror.URLError("timeout")]
    assert post().status_code == 502
    assert telegram(state) == []
    assert post().json()["action"] == "created"


@pytest.mark.parametrize("event, target", [("archive", "Purchase"),
                                           ("create", "Purchase::Draft")])
def test_other_events_are_refused(state, event, target):
    assert post(event=event, target=target).status_code == 422


@pytest.mark.parametrize("name, value", [
    ("CASHCTRL_API_KEY", ""), ("CASHCTRL_SYNC_FROM_DATE", "1.1.2027"),
    ("CASHCTRL_PRIVATE_ACCOUNT_MAP", "[1]"),
    ("CASHCTRL_PRIVATE_ACCOUNT_MAP", "{7: 2110}"),
    ("MOCO_TEST_TAG_FILTER", "onyl")])
def test_misconfiguration_fails_before_any_call(state, monkeypatch, name,
                                                value):
    monkeypatch.setenv(name, value)
    assert post().status_code == 500
    assert state["calls"] == []


def test_invalid_signature(state):
    assert post(**{"x-moco-signature": "0"}).status_code == 401


# --- invoices ------------------------------------------------------------------

def test_invoice(state, monkeypatch):
    monkeypatch.delenv("CASHCTRL_PRIVATE_ACCOUNT_MAP")  # expenses only
    assert post_invoice(state).json()["action"] == "created"
    order, = state["cashctrl"].orders.values()
    assert (order["nr"], len(order["attachments"])) == ("R270001", 1)
    assert [p for method, url, p in state["calls"]
            if method == "PATCH" and url.endswith("/taggings/Invoice/700")
            ] == [{"tags": ["CashCtrl"]}]
    assert telegram(state) == []
    assert post_invoice(state, event="delete").json()["action"] == (
        "deleted_in_moco")


def test_excluded_customers(state, monkeypatch):
    monkeypatch.setenv("CASHCTRL_EXCLUDED_CUSTOMER_IDS", "7, 42")
    assert post_invoice(state).json()["skipped"] == "excluded_customer"


def test_invalid_excluded_customers(state, monkeypatch):
    monkeypatch.setenv("CASHCTRL_EXCLUDED_CUSTOMER_IDS", "Muster AG")
    assert post_invoice(state).status_code == 500
    assert state["calls"] == []


def test_invoice_endpoint_takes_no_purchases(state):
    assert post_invoice(state, target="Purchase").status_code == 422
