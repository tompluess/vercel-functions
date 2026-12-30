"""CashCtrlAPI — typed wrapper around the CashCtrl REST endpoints.

Owns base-URL construction, Basic auth, form encoding and the response check.
No business logic, so the services on top are tested with a fake.

Things that differ from the other APIs in this repo:

  - Writes are form-encoded; nested lists travel as JSON strings in a field.
  - Validation errors come back as HTTP 200 with `"success": false`. Every
    response is checked, so a rejected write can't pass as a success.
  - `update` endpoints clear every field that is left out. Callers read the
    record first and send it back complete.
  - Lists return 100 entries unless told otherwise. Every list is requested
    with a high limit and checked against the reported `total`; a silently
    truncated list would create duplicates.
  - Redirects are refused, so the API key never travels to another host.
  - `order/list.json` without a fiscal period returns the current year plus
    whatever is still open from the year before. Order searches therefore
    always name the period.
  - A timeout while reading the answer is raised as `URLError` (→ 502, Moco
    retries). Whether a write went through is unknown then; the next run
    finds the record by its number.

There is deliberately no delete method: the sync never deletes in CashCtrl.
"""

import base64
import http.client
import json
import logging
import re
import time
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest
from xml.etree import ElementTree

from api.cashctrl_errors import CashCtrlRateLimited, CashCtrlRejected

logger = logging.getLogger("cashctrl_api")

UPLOAD_HOST_SUFFIX = ".oraclecloud.com"


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    """Turns a redirect into an HTTPError instead of following it."""

    def redirect_request(self, *args, **kwargs):
        return None


class CashCtrlAPI:
    HTTP_TIMEOUT_SECONDS = 30
    LIST_LIMIT = 100_000
    # Moco gives up on a webhook after 10 seconds, so waiting longer is
    # pointless: Moco's own retry takes over.
    RATE_LIMIT_WAITS_SECONDS = (1, 2)

    def __init__(self, *, subdomain: str, api_key: str, opener=None,
                 sleep=time.sleep):
        if not re.fullmatch(r"[A-Za-z0-9-]+", subdomain or ""):
            raise ValueError("CashCtrl subdomain must be the bare subdomain")
        if not api_key:
            raise ValueError("CashCtrl API key is empty")
        self._base_url = f"https://{subdomain}.cashctrl.com/api/v1"
        token = base64.b64encode(f"{api_key}:".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}",
                         "Accept": "application/json"}
        self._opener = opener or urlrequest.build_opener(_NoRedirect)
        self._sleep = sleep
        # CashCtrl limits calls per month; the endpoints log this per run.
        self.call_count = 0

    # --- master data ---------------------------------------------------------

    def list_accounts(self) -> list[dict]:
        """Chart of accounts. Balances are those of the current fiscal year."""
        return self._list("account/list.json")

    def list_taxes(self) -> list[dict]:
        return self._list("tax/list.json")

    def list_articles(self) -> list[dict]:
        return self._list("inventory/article/list.json")

    def list_order_categories(self, order_type: str) -> list[dict]:
        """`order_type` is SALES or PURCHASE; CashCtrl defaults to SALES."""
        return self._list("order/category/list.json", {"type": order_type})

    def list_person_categories(self) -> list[dict]:
        return self._list("person/category/list.json")

    def list_custom_fields(self, record_type: str) -> list[dict]:
        return self._list("customfield/list.json", {"type": record_type})

    # --- persons -------------------------------------------------------------

    def find_persons_by_nr(self, nr: str) -> list[dict]:
        """Persons with exactly this number, inactive ones included.

        CashCtrl compares case-insensitively, and so does its uniqueness
        check on create.
        """
        condition = [{"field": "nr", "comparison": "eq", "value": nr}]
        found = self._list("person/list.json",
                           {"filter": json.dumps(condition)})
        # Checked again here: if the filter were ever ignored, CashCtrl would
        # return everyone, and the bill would go to the wrong person.
        return [p for p in found
                if str(p.get("nr") or "").casefold() == nr.casefold()]

    def read_person(self, person_id: int) -> dict:
        return self._read("person/read.json", person_id, "Person")

    def create_person(self, fields: dict) -> int:
        return self._create("person/create.json", fields)

    def update_person(self, person_id: int, fields: dict) -> None:
        """Replaces the whole person: fields left out are cleared."""
        self._request("person/update.json", form={**fields, "id": person_id})

    # --- orders ----------------------------------------------------------------

    def list_fiscal_periods(self) -> list[dict]:
        """Fiscal years with their `closedMonthIds` (`["2027-01"]`)."""
        return self._list("fiscalperiod/list.json")

    def find_orders(self, order_type: str, field: str, value: str,
                    fiscal_period_id: int) -> list[dict]:
        """Orders of one fiscal period whose `field` equals `value`.

        `field` is `nr` or the technical name of a custom field. An order
        that is still open also shows up in the following period, so callers
        count by id.
        """
        condition = [{"field": field, "comparison": "eq", "value": value}]
        found = self._list("order/list.json",
                           {"type": order_type,
                            "fiscalPeriodId": fiscal_period_id,
                            "filter": json.dumps(condition)})
        # Same reason as in find_persons_by_nr.
        if field == "nr":
            return [o for o in found
                    if str(o.get("nr") or "").casefold() == value.casefold()]
        return [o for o in found
                if custom_values(o.get("custom")).get(field) == value]

    def read_order(self, order_id: int) -> dict:
        return self._read("order/read.json", order_id, "Beleg")

    def create_order(self, fields: dict) -> int:
        """CashCtrl accepts a number that is already taken, without warning."""
        return self._create("order/create.json", fields)

    def update_order(self, order_id: int, fields: dict) -> None:
        """Replaces the whole order: fields left out are cleared."""
        self._request("order/update.json", form={**fields, "id": order_id})

    def update_order_status(self, order_id: int, status_id: int) -> None:
        self._request("order/update_status.json",
                      form={"ids": order_id, "statusId": status_id})

    def read_order_document(self, order_id: int) -> dict:
        """Recipient's address and bank account, payment reference."""
        return self._read("order/document/read.json", order_id, "Dokument")

    def update_order_document(self, order_id: int, fields: dict) -> None:
        """Replaces the whole document: fields left out are cleared."""
        self._request("order/document/update.json",
                      form={**fields, "id": order_id})

    def list_book_entries(self, order_id: int) -> list[dict]:
        """Generated entries (one per item) and payments of one order."""
        return self._list("order/bookentry/list.json", {"id": order_id})

    def create_book_entry(self, order_id: int, fields: dict) -> int:
        return self._create("order/bookentry/create.json",
                            {**fields, "orderIds": order_id})

    # --- files -----------------------------------------------------------------

    def upload_file(self, name: str, mime_type: str, content: bytes) -> int:
        """Upload a file and return its id.

        It stays temporary, and CashCtrl drops it after four hours, unless
        `set_order_attachments` puts it on an order.
        """
        path = "file/prepare.json"
        answer = self._request(path, form={"files": [
            {"name": name, "mimeType": mime_type, "size": len(content)}]})
        prepared = answer.get("data")
        if not isinstance(prepared, list) or len(prepared) != 1:
            raise CashCtrlRejected(path, "unerwartete Antwort")
        target = urlparse.urlsplit(prepared[0].get("writeUrl") or "")
        if (target.scheme != "https" or not (target.hostname or "")
                .endswith(UPLOAD_HOST_SUFFIX)):
            raise CashCtrlRejected(path, "unerwartetes Upload-Ziel")
        # The URL is pre-signed. No Authorization header: the API key must
        # not reach the storage provider.
        req = urlrequest.Request(prepared[0]["writeUrl"], data=content,
                                 method="PUT",
                                 headers={"Content-Type": mime_type})
        self._send(path, req)
        return prepared[0]["fileId"]

    def set_order_attachments(self, order_id: int,
                              file_ids: list[int]) -> None:
        """Replaces the attachments: files left out are detached."""
        self._request("order/update_attachments.json", form={
            "id": order_id, "fileIds": ",".join(map(str, file_ids))})

    # --- transport -----------------------------------------------------------

    def _list(self, path: str, query: dict | None = None) -> list[dict]:
        answer = self._request(path, query={"limit": self.LIST_LIMIT,
                                            **(query or {})})
        data = answer.get("data")
        if not isinstance(data, list):
            raise CashCtrlRejected(path, "unerwartete Antwort, keine Liste")
        total = answer.get("total")
        if total is not None and total != len(data):
            raise CashCtrlRejected(
                path, f"nur {len(data)} von {total} Einträgen erhalten")
        return data

    def _read(self, path: str, record_id: int, label: str) -> dict:
        data = self._request(path, query={"id": record_id}).get("data")
        if not isinstance(data, dict):
            raise CashCtrlRejected(path, f"{label} {record_id} nicht lesbar")
        return data

    def _create(self, path: str, fields: dict) -> int:
        new_id = self._request(path, form=fields).get("insertId")
        if not new_id:
            raise CashCtrlRejected(path, "Antwort ohne Id")
        return new_id

    def _request(self, path: str, *, query: dict | None = None,
                 form: dict | None = None) -> dict:
        """GET, or POST when `form` is given."""
        params = urlparse.urlencode({"lang": "de", **(query or {})})
        body = (None if form is None
                else urlparse.urlencode(_form_values(form)).encode())
        req = urlrequest.Request(f"{self._base_url}/{path}?{params}",
                                 data=body, headers=self._headers)
        return self._checked(path, self._send(path, req))

    def _send(self, path: str, req) -> bytes:
        for wait in (*self.RATE_LIMIT_WAITS_SECONDS, None):
            self.call_count += 1
            try:
                with self._opener.open(
                        req, timeout=self.HTTP_TIMEOUT_SECONDS) as resp:
                    return resp.read()
            except urlerror.HTTPError as exc:
                if exc.code != 429:
                    raise
                if wait is None:
                    raise CashCtrlRateLimited(
                        f"CashCtrl {path}: HTTP 429") from exc
                logger.warning("cashctrl: rate limited on %s, retrying in "
                               "%ss", path, wait)
                self._sleep(wait)
            except urlerror.URLError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                # Only failures while sending arrive as URLError. One while
                # waiting for the answer would pass as an internal error,
                # and Moco wouldn't retry.
                raise urlerror.URLError(
                    f"CashCtrl {path}: {type(exc).__name__}") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _checked(path: str, raw: bytes) -> dict:
        try:
            answer = json.loads(raw)
        except ValueError as exc:
            raise CashCtrlRejected(path, "Antwort ist kein JSON") from exc
        if not isinstance(answer, dict):
            raise CashCtrlRejected(path, "unerwartete Antwort")
        # Lists carry no `success` at all, so only an explicit false counts.
        if answer.get("success") is False:
            errors = [e for e in answer.get("errors") or []
                      if isinstance(e, dict)]
            message = ("; ".join(_error_text(e) for e in errors)
                       or answer.get("errorMessage")
                       or answer.get("message") or "abgelehnt")
            raise CashCtrlRejected(path, message, errors)
        return answer


def custom_values(xml: str | None) -> dict[str, str]:
    """`<values><customField1>x</customField1></values>` as a dict."""
    if not xml:
        return {}
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise CashCtrlRejected("order", "eigene Felder nicht lesbar") from exc
    return {e.tag: e.text or "" for e in root}


def custom_xml(values: dict[str, str]) -> str:
    root = ElementTree.Element("values")
    for name, value in values.items():
        ElementTree.SubElement(root, name).text = value
    return ElementTree.tostring(root, encoding="unicode")


def _error_text(error: dict) -> str:
    message = error.get("message") or "ohne Meldung"
    return f"{error['field']}: {message}" if error.get("field") else message


def _form_values(fields: dict) -> dict:
    """None is left out, booleans become true/false, lists and dicts JSON."""
    values = {}
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (list, dict)):
            value = json.dumps(value, ensure_ascii=False)
        values[key] = value
    return values
