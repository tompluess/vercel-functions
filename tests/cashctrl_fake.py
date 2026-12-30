"""In-memory CashCtrl with the behaviour observed in a real organization:

  - a document number can be used twice, without a warning
  - an open document is also listed in the following fiscal year
  - `update` clears what is left out
  - `<br>` comes back as `<br />`
  - the recipient's default account is chosen by CashCtrl

All data is made up.
"""

import copy

from api.cashctrl_errors import CashCtrlRejected

CUSTOMER_CATEGORY, VENDOR_CATEGORY = 1, 2
ACCOUNTS = {"1100": 8, "2000": 9, "2110": 10, "4000": 16, "6500": 22,
            "1500": 30, "3010": 40, "3210": 41, "3410": 42, "3450": 43}
TAXES = {"VN1": 13, "VN2": 14, "VR2": 16, "UN1": 9, "UNO": 43}
ARTICLES = {"STROM": 60, "SDL": 61, "PV": 62, "WART": 63}
OPEN, PAID, CANCELLED, ORDERED = 78, 76, 79, 80
SALES_OPEN, SALES_PAID, SALES_CANCELLED = 16, 18, 17
CLOSED = (PAID, CANCELLED, 81, 83, SALES_PAID, SALES_CANCELLED)


def _ml(text):
    return f"<values><de>{text}</de><en>x</en></values>"


def _status(id_, name, closed, action=""):
    return {"id": id_, "name": _ml(name), "isBook": True, "isClosed": closed,
            "actionId": action}


class FakeCashCtrl:
    def __init__(self):
        self.persons, self.orders = {}, {}
        self.documents, self.entries = {}, {}
        self.files, self.writes = [], []
        self.call_count = 0
        self.before_create = lambda: None
        self.fail = {}  # method name → exceptions to raise, in order
        self.periods = [
            {"id": y - 2020, "name": str(y), "start": f"{y}-01-01 00:00:00.0",
             "end": f"{y}-12-31 23:59:59.0", "isClosed": False,
             "closedMonthIds": []} for y in (2025, 2026, 2027)]
        self._next_id = 300

    # --- setup ---

    def list_accounts(self):
        return [{"id": i, "number": n} for n, i in ACCOUNTS.items()]

    def list_taxes(self):
        return [{"id": i, "code": c} for c, i in TAXES.items()]

    def list_person_categories(self):
        return [{"id": CUSTOMER_CATEGORY, "name": _ml("Kunden")},
                {"id": VENDOR_CATEGORY, "name": _ml("Lieferanten")}]

    def list_articles(self):
        return [{"id": i, "nr": nr} for nr, i in ARTICLES.items()]

    def list_custom_fields(self, record_type):
        return [{"id": 1, "name": "moco-id", "fieldId": "customField1"},
                {"id": 2, "name": "sync-hash", "fieldId": "customField2"}]

    def list_order_categories(self, order_type):
        if order_type == "SALES":
            return [{"id": 4, "nameSingular": _ml("Rechnung"), "status": [
                _status(SALES_OPEN, "Offen", False),
                _status(SALES_PAID, "Bezahlt", True),
                _status(SALES_CANCELLED, "Storniert", True)]}]
        return [
            {"id": 15, "nameSingular": _ml("Rechnung"), "status": [
                _status(OPEN, "Offen", False),
                _status(ORDERED, "Zahlung beauftragt", False,
                        "CREATE_PAYMENT_ORDER"),
                _status(PAID, "Bezahlt", True),
                _status(CANCELLED, "Storniert", True)]},
            {"id": 16, "nameSingular": _ml("Gutschrift"), "status": [
                _status(82, "Offen", False), _status(83, "Erhalten", True),
                _status(81, "Storniert", True)]}]

    def list_fiscal_periods(self):
        return copy.deepcopy(self.periods)

    # --- persons ---

    def find_persons_by_nr(self, nr):
        return [p for p in self.persons.values() if p["nr"] == nr]

    def read_person(self, person_id):
        return copy.deepcopy(self.persons[person_id])

    def create_person(self, fields):
        self._maybe_fail("create_person")
        person_id = self._id()
        self.update_person(person_id, fields)
        return person_id

    def update_person(self, person_id, fields):
        person = {k: v for k, v in copy.deepcopy(fields).items()
                  if v is not None}
        for name in ("addresses", "bankAccounts", "contacts"):
            person[name] = [{**e, "id": e.get("id") or self._id()}
                            for e in person.get(name) or []]
        self.persons[person_id] = {**person, "id": person_id}

    # --- orders ---

    def find_orders(self, order_type, field, value, fiscal_period_id):
        from api.cashctrl_api import custom_values
        self.call_count += 1
        year = str(2020 + fiscal_period_id)
        previous = str(int(year) - 1)
        result = []
        for order in self.orders.values():
            order_year = order["date"][:4]
            listed = order_year == year or (order_year == previous
                                            and order["open"])
            actual = (order["nr"] if field == "nr"
                      else custom_values(order["custom"]).get(field))
            if (order.get("categoryId") == 4) != (order_type == "SALES"):
                continue
            if listed and actual == value:
                result.append({**copy.deepcopy(order), "attachmentCount":
                               len(order["attachments"])})
        return result

    def read_order(self, order_id):
        return copy.deepcopy(self.orders[order_id])

    def create_order(self, fields):
        self.before_create()
        self._maybe_fail("create_order")
        self.writes.append(("create_order", copy.deepcopy(fields)))
        order_id = self._id()
        self._store(order_id, fields, paid=0)
        person = self.persons[fields["associateId"]]
        self.documents[order_id] = {
            "layoutId": 7, "orgBankAccountId": 1, "isFileReplacement": False,
            "isDisplayItemGross": True, "header": None,
            "customReference": None,
            "recipientAddressId": self._first(person, "addresses"),
            "recipientBankAccountId": self._first(person, "bankAccounts")}
        self.entries[order_id] = []
        return order_id

    def update_order(self, order_id, fields):
        self._maybe_fail("update_order")
        self.writes.append(("update_order", copy.deepcopy(fields)))
        self._store(order_id, fields, paid=self.orders[order_id]["paid"])

    def _store(self, order_id, fields, paid):
        code = {i: c for c, i in TAXES.items()}
        items = [{"type": "ARTICLE", "discountPercentage": None,
                  "allocations": [], **i,
                  "unitPrice": float(i["unitPrice"]),
                  "grossTotal": float(i["unitPrice"]),
                  "taxCode": code.get(i.get("taxId"))}
                 for i in fields["items"]]
        total = round(sum(i["grossTotal"] for i in items), 2)
        self.orders[order_id] = {
            "groupId": order_id, "currencyId": None,
            "discountPercentage": None,
            **{k: v for k, v in fields.items() if v is not None},
            "attachments": [self._attachment(a["fileId"])
                            for a in fields.get("attachments") or []],
            "id": order_id, "items": items, "total": total, "paid": paid,
            "open": round(total - paid, 2),
            "date": f"{fields['date']} 00:00:00.0",
            "isClosed": fields["statusId"] in CLOSED,
            "notes": fields["notes"].replace("<br>", "<br />")}

    def update_order_status(self, order_id, status_id):
        self.writes.append(("status", status_id))
        self.orders[order_id]["statusId"] = status_id
        self.orders[order_id]["isClosed"] = status_id in CLOSED

    def read_order_document(self, order_id):
        document = copy.deepcopy(self.documents[order_id])
        iban = next((b["iban"] for p in self.persons.values()
                     for b in p["bankAccounts"]
                     if b["id"] == document["recipientBankAccountId"]), None)
        return {**document, "recipientIban": iban}

    def update_order_document(self, order_id, fields):
        self._maybe_fail("update_order_document")
        self.writes.append(("document", copy.deepcopy(fields)))
        self.documents[order_id] = {"recipientBankAccountId": None, **fields}

    def list_book_entries(self, order_id):
        return copy.deepcopy(self.entries[order_id])

    def create_book_entry(self, order_id, fields):
        self._maybe_fail("create_book_entry")
        self.writes.append(("payment", copy.deepcopy(fields)))
        self.entries[order_id].append(dict(fields))
        self.pay(order_id, float(fields["amount"]))
        return self._id()

    def upload_file(self, name, mime_type, content):
        self._maybe_fail("upload_file")
        self.files.append((name, mime_type, content))
        return len(self.files)

    def set_order_attachments(self, order_id, file_ids):
        self._maybe_fail("set_order_attachments")
        self.orders[order_id]["attachments"] = [self._attachment(i)
                                                for i in file_ids]

    def _attachment(self, file_id):
        return {"fileId": file_id, "name": self.files[file_id - 1][0]
                if file_id <= len(self.files) else "scan.pdf"}

    # --- what people do in the UI ---

    def pay(self, order_id, amount):
        order = self.orders[order_id]
        order["paid"] += amount
        order["open"] = round(order["total"] - order["paid"], 2)

    def written(self, kind):
        return [fields for name, fields in self.writes if name == kind]

    def _maybe_fail(self, name):
        if self.fail.get(name):
            raise self.fail[name].pop(0)

    def _id(self):
        self._next_id += 1
        return self._next_id

    @staticmethod
    def _first(person, name):
        return next((e["id"] for e in person[name]), None)


def rejected(message="abgelehnt"):
    return CashCtrlRejected("order/x.json", message)
