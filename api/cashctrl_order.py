"""CashCtrlOrder — the part of a document the sync is responsible for.

The same shape is built twice: from Moco (what CashCtrl should hold) and from
CashCtrl (what it does hold). `fingerprint` turns it into the short checksum
kept in the custom field `sync-hash`. Comparing both sides with the stored
checksum tells apart a change in Moco from a correction made by hand in
CashCtrl (see chapter 6 of `specs/SPEC_cashctrl_sync.md`).

Anything that isn't part of the shape, e.g. the status, can change in CashCtrl
without counting as a correction.

Pure, no I/O.
"""

import hashlib
import html
import json
import re
from dataclasses import astuple, dataclass, field, replace
from datetime import date
from decimal import Decimal

from api.cashctrl_id_resolver import SALES_INVOICE

# Part of every checksum. If the shape or its formatting ever changes, all
# stored checksums stop matching and every document looks corrected by hand;
# a new version number has to come with code that still reads the old one.
FINGERPRINT_VERSION = "1"

SUPPLIER_NUMBER_NOTE = "Belegnummer Lieferant: "
INFO_NOTE = "Zusatzinfo: "
_LINK_TEXT_END = " in Moco öffnen"
_NOTE_BREAK = re.compile(r"<br\s*/?>|</?(?:p|div)\b[^>]*>", re.IGNORECASE)

_LABELS = {"kind": "Belegart", "nr": "Belegnummer", "date": "Datum",
           "due_days": "Zahlungsfrist", "person_nr": "Person",
           "description": "Beschreibung", "lines": "Positionen",
           "reference": "Zahlungsreferenz", "iban": "IBAN",
           "notes": "Notizen"}


_PAYMENT_FIELDS = {"kind", "person_nr", "reference", "iban"}
# Customers pay on their own; the reference in CashCtrl moves no money.
_SALES_PAYMENT_FIELDS = {"kind", "person_nr"}

DESCRIPTION_MAX_CHARS = 200
LINE_NAME_MAX_CHARS = 200
CURRENCY = "CHF"


@dataclass(frozen=True)
class OrderLine:
    account_no: str
    name: str
    amount: str  # gross, always "12.30"
    tax_code: str = ""
    # Follows from the account and only serves CashCtrl's statistics, so it
    # counts neither as a change in Moco nor as a correction by hand.
    article_nr: str = field(default="", compare=False)


@dataclass(frozen=True)
class CashCtrlOrder:
    kind: str
    nr: str
    date: str
    due_days: int
    person_nr: str
    description: str
    lines: tuple[OrderLine, ...]
    reference: str = ""
    iban: str = ""
    # The sync's own note lines as plain text, without the link to Moco.
    notes: tuple[str, ...] = ()

    @property
    def total(self) -> Decimal:
        return sum((Decimal(line.amount) for line in self.lines),
                   Decimal("0.00"))

    @property
    def fingerprint(self) -> str:
        # `article_nr` is the last field of a line.
        shape = [[line[:-1] for line in value] if name == "lines" else value
                 for name, value in zip(self.__dataclass_fields__,
                                        astuple(self))]
        text = json.dumps(shape, ensure_ascii=False)
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        return f"{FINGERPRINT_VERSION}-{digest}"

    def matches_fingerprint(self, fingerprint: str) -> bool:
        """For an order read from CashCtrl.

        CashCtrl selects the person's default account by itself. If Moco had
        no IBAN, that isn't a correction by hand.
        """
        return fingerprint in (self.fingerprint,
                               replace(self, iban="").fingerprint)

    def differing_fields(self, wanted: "CashCtrlOrder") -> set[str]:
        fields = {name for name in _LABELS
                  if getattr(self, name) != getattr(wanted, name)}
        return fields if wanted.iban else fields - {"iban"}


def payment_differs(wanted: CashCtrlOrder, current: CashCtrlOrder) -> bool:
    """Money would go to someone else, or a wrong amount. Unlike an account
    or a tax code, that is never the accountant's business alone."""
    fields = (_SALES_PAYMENT_FIELDS if wanted.kind == SALES_INVOICE
              else _PAYMENT_FIELDS)
    return (bool(current.differing_fields(wanted) & fields)
            or current.total != wanted.total)


def order_url(organization_url: str, order_id: int) -> str:
    """The document in CashCtrl's web app, the same for purchases and sales.
    Not documented by CashCtrl, taken from the browser's address bar."""
    return f"{organization_url.rstrip('/')}/#order/document?id={order_id}"


def money(value) -> str:
    return f"{Decimal(str(value)).quantize(Decimal('0.01'))}"


def file_stem(nr: str) -> str:
    """How the name of a document's own file starts."""
    return re.sub(r"[^\w .&-]", " ", nr).strip()


def one_line(value) -> str:
    """Collapsed whitespace, so both systems hold exactly the same text."""
    return " ".join(str(value or "").split())


def due_days(record: dict) -> int:
    """Payment term of a Moco purchase or invoice."""
    if not record.get("due_date"):
        return 0
    days = (date.fromisoformat(record["due_date"])
            - date.fromisoformat(record["date"])).days
    return max(days, 0)


def describe_differences(wanted: CashCtrlOrder,
                         current: CashCtrlOrder) -> list[str]:
    """One German line per difference, for the comment in Moco."""
    differing = current.differing_fields(wanted)
    result = []
    for name, label in _LABELS.items():
        if name not in differing:
            continue
        if name == "lines":
            result += _line_differences(wanted.lines, current.lines)
        elif name == "notes":
            result.append("Notizen des Syncs sind geändert")
        else:
            show = _masked if name == "iban" else str
            result.append(_difference(label, show(getattr(wanted, name)),
                                      show(getattr(current, name))))
    return result


def build_notes(moco_url: str, order: CashCtrlOrder,
                manual_notes: list[str] = ()) -> str:
    """HTML notes: link to Moco, own lines, then what people wrote below."""
    link = (f'<a href="{html.escape(moco_url)}">'
            f'{html.escape(order.nr + _LINK_TEXT_END)}</a>')
    return "<br>".join([link, *(html.escape(n) for n in order.notes),
                        *manual_notes])


def split_notes(notes: str | None) -> tuple[tuple[str, ...], list[str]]:
    """The sync's own lines as text, and everyone else's as HTML."""
    own, manual = [], []
    for piece in _NOTE_BREAK.split(notes or ""):
        text = one_line(html.unescape(re.sub(r"<[^>]*>", "", piece)))
        if not text or text.endswith(_LINK_TEXT_END):
            continue
        if text.startswith((SUPPLIER_NUMBER_NOTE, INFO_NOTE)):
            own.append(text)
        else:
            manual.append(piece.strip())
    return tuple(own), manual


def _line_differences(wanted: tuple[OrderLine, ...],
                      current: tuple[OrderLine, ...]) -> list[str]:
    if len(wanted) != len(current):
        return [_difference("Anzahl Positionen", str(len(wanted)),
                            str(len(current)))]
    result = []
    for n, (ours, theirs) in enumerate(zip(wanted, current), start=1):
        for name, label in (("account_no", "Konto"), ("name", "Text"),
                            ("amount", "Betrag"),
                            ("tax_code", "Steuercode")):
            if getattr(ours, name) != getattr(theirs, name):
                result.append(_difference(f"Position {n}, {label}",
                                          getattr(ours, name),
                                          getattr(theirs, name)))
    return result


def _difference(label: str, moco: str, cashctrl: str) -> str:
    return f"{label}: Moco «{moco or '–'}», CashCtrl «{cashctrl or '–'}»"


def _masked(iban: str) -> str:
    return f"{iban[:4]}…{iban[-4:]}" if len(iban) > 8 else iban
