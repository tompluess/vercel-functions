"""CashCtrlPersonService — keeps CashCtrl persons in line with Moco companies.

Moco leads. A person is found by number only, never by name: the company's
Moco number, otherwise `MOCO-<company id>`. A company that gets its number
later is renumbered instead of created a second time.

`person/update` clears every field that is left out. Updates therefore start
from the person as read, change what Moco knows, and send everything back.
Ids of addresses and bank accounts travel along, because documents refer to
them.

What the sync leaves alone:
  - Persons with the role employee or insurance (or with payroll data): their
    contracts would be lost. Differences are reported instead.
  - Bank accounts already there. A new IBAN is added next to them and
    reported, since forged invoices with a changed IBAN are a common fraud.
  - Values Moco doesn't have, e.g. a phone number typed into CashCtrl.

Results carry German `warnings` for Telegram; this class sends nothing.
"""

import html
import logging
import re
from dataclasses import dataclass, field

from api.anthropic_ocr_client import _iban_checksum_valid
from api.cashctrl_api import CashCtrlAPI
from api.cashctrl_errors import CashCtrlRejected
from api.cashctrl_id_resolver import CashCtrlIdResolver
from api.moco_address_parser import UnreadableAddress, parse_moco_address

logger = logging.getLogger("cashctrl_person_service")

CUSTOMER = "customer"
VENDOR = "vendor"
_ROLES = {CUSTOMER: ("isCustomer", "Kunden"),
          VENDOR: ("isVendor", "Lieferanten")}

COMPANY_MAX_CHARS = 100

# Additions that tell two Moco records of one company apart. The name goes to
# the bank as the payee, so they have to go.
_NAME_ADDITION = re.compile(r"\s*\((?:Lieferant|Kunde)\)\s*$", re.IGNORECASE)

# Everything `person/update` accepts for a person without payroll data.
_PERSON_FIELDS = (
    "altName", "bankData", "categoryId", "color", "company", "custom",
    "dateBirth", "department", "discountPercentage", "firstName", "industry",
    "isAutoFillResponsiblePerson", "isCustomer", "isFamily", "isInactive",
    "isVendor", "language", "lastName", "locationId", "notes", "nr",
    "position", "superiorId", "titleId", "userId", "vatUid",
)
_ADDRESS_FIELDS = ("id", "type", "address", "zip", "city", "canton", "country",
                   "company", "firstName", "lastName", "titleId",
                   "isHideCompany", "isHideName")
_BANK_FIELDS = ("id", "type", "iban", "bic", "notes")
_CONTACT_FIELDS = ("id", "type", "address", "notes")
_PAYROLL_LISTS = ("children", "servicePeriods", "insuranceContracts")


@dataclass
class PersonResult:
    """`bank_account_id` belongs to the IBAN the caller asked for."""
    id: int
    action: str  # created | updated | unchanged | protected
    bank_account_id: int | None = None
    warnings: list[str] = field(default_factory=list)


class CashCtrlPersonService:
    def __init__(self, *, api: CashCtrlAPI, ids: CashCtrlIdResolver,
                 moco_subdomain: str):
        self._api = api
        self._ids = ids
        self._moco_subdomain = moco_subdomain

    def ensure(self, company: dict, role: str,
               iban: str | None = None) -> PersonResult:
        """Person for a document; created if it doesn't exist yet.

        `company` is the full Moco record (`GET /companies/{id}`). `iban` is
        the one on the document, if any; the company's own is the fallback.
        """
        warnings: list[str] = []
        wanted = self._wanted(company, iban, warnings)
        person_id = self._find(company, warnings)
        if person_id is None:
            return self._create(company, role, wanted, warnings)
        # Differences on a protected person and an unreadable address don't
        # stop the document. `refresh` reports them when the company changes,
        # so they don't come up again with every bill.
        return self._update(person_id, company, wanted, warnings, role=role,
                            report_all=False)

    def refresh(self, company: dict) -> PersonResult | None:
        """Bring an existing person up to date; None if there is none."""
        warnings: list[str] = []
        person_id = self._find(company, warnings)
        if person_id is None:
            return None
        return self._update(person_id, company,
                            self._wanted(company, None, warnings), warnings,
                            role=None, report_all=True)

    # --- find ------------------------------------------------------------------

    def _find(self, company: dict, warnings: list[str]) -> int | None:
        number, fallback = person_number(company), _fallback_number(company)
        person_id = self._find_by_nr(number)
        if number == fallback:
            return person_id
        old_id = self._find_by_nr(fallback)
        if person_id is None:
            return old_id
        if old_id is not None:
            warnings.append(f"{_name(company)} gibt es in CashCtrl doppelt: "
                            f"{number} und {fallback}. Verwendet wird "
                            f"{number}")
        return person_id

    def _find_by_nr(self, nr: str) -> int | None:
        found = self._api.find_persons_by_nr(nr)
        if len(found) > 1:
            raise CashCtrlRejected("person/list.json",
                                   f"Personennummer {nr} ist doppelt")
        return found[0]["id"] if found else None

    # --- create ----------------------------------------------------------------

    def _create(self, company: dict, role: str, wanted: "_Wanted",
                warnings: list[str]) -> PersonResult:
        role_flag, category = _ROLES[role]
        if wanted.address_problem:
            warnings.append(wanted.address_problem)
        fields = {
            "nr": wanted.nr,
            "company": wanted.name,
            "categoryId": self._ids.person_category_id(category),
            role_flag: True,
            "vatUid": wanted.vat_uid,
            "notes": self._moco_link(company),
            "addresses": ([{"type": "MAIN", **wanted.address}]
                          if wanted.address else None),
            "contacts": [{"type": t, "address": a}
                         for t, a in wanted.contacts.items()] or None,
            "bankAccounts": [_new_bank_account(iban, first=n == 0)
                             for n, iban in enumerate(wanted.ibans)] or None,
        }
        try:
            person_id = self._api.create_person(fields)
        except CashCtrlRejected as exc:
            if not exc.concerns("nr"):
                raise
            # A parallel webhook was faster. CashCtrl keeps numbers unique,
            # so its person is the right one.
            person_id = self._find_by_nr(wanted.nr)
            if person_id is None:
                raise
            logger.info("cashctrl: person %s was created in parallel",
                        wanted.nr)
            return self._update(person_id, company, wanted, warnings,
                                role=role, report_all=False)
        logger.info("cashctrl: created person id=%s nr=%s", person_id,
                    wanted.nr)
        return PersonResult(person_id, "created",
                            self._bank_account_id(person_id, wanted), warnings)

    # --- update ----------------------------------------------------------------

    def _update(self, person_id: int, company: dict, wanted: "_Wanted",
                warnings: list[str], *, role: str | None,
                report_all: bool) -> PersonResult:
        person = self._api.read_person(person_id)
        current = _writable(person)
        target, new_ibans = self._merged(current, company, wanted, role)
        bank_account_id = _find_iban(person, wanted.payment_iban)
        changed = target != current

        if _is_protected(person):
            if changed and report_all:
                warnings.append(f"{wanted.name}: Änderung aus Moco nicht "
                                f"übernommen, weil die Person Mitarbeiter "
                                f"oder Versicherung ist")
            elif wanted.payment_iban and bank_account_id is None:
                warnings.append(f"{wanted.name}: IBAN fehlt in CashCtrl, "
                                f"bitte von Hand ergänzen (Mitarbeiter oder "
                                f"Versicherung)")
            return PersonResult(person_id, "protected", bank_account_id,
                                warnings)

        if wanted.address_problem and report_all:
            warnings.append(wanted.address_problem)
        if not changed:
            return PersonResult(person_id, "unchanged", bank_account_id,
                                warnings)

        self._api.update_person(person_id, target)
        logger.info("cashctrl: updated person id=%s nr=%s", person_id,
                    wanted.nr)
        if new_ibans:
            had_one = bool(current.get("bankAccounts"))
            if had_one:
                warnings.append(f"{wanted.name}: neue IBAN "
                                f"{', '.join(map(_masked, new_ibans))} "
                                f"zusätzlich erfasst, bitte prüfen")
            bank_account_id = self._bank_account_id(person_id, wanted)
        return PersonResult(person_id, "updated", bank_account_id, warnings)

    def _merged(self, current: dict, company: dict, wanted: "_Wanted",
                role: str | None) -> tuple[dict, list[str]]:
        target = {**current, "nr": wanted.nr, "company": wanted.name}
        if role:
            target[_ROLES[role][0]] = True
        if wanted.vat_uid:
            target["vatUid"] = wanted.vat_uid
        target["notes"] = self._merged_notes(current.get("notes"), company)
        target["addresses"] = _merged_addresses(current["addresses"],
                                                wanted.address)
        target["contacts"] = _merged_contacts(current["contacts"],
                                              wanted.contacts)
        known = {_compact(b.get("iban")) for b in current["bankAccounts"]}
        new_ibans = [i for i in wanted.ibans if i not in known]
        target["bankAccounts"] = current["bankAccounts"] + [
            _new_bank_account(iban, first=not known and n == 0)
            for n, iban in enumerate(new_ibans)]
        return target, new_ibans

    def _merged_notes(self, notes: str | None, company: dict) -> str:
        link = self._moco_link(company)
        if not notes:
            return link
        if self._moco_url(company) in html.unescape(notes):
            return notes
        return f"{link}<br>{notes}"

    # --- helpers -----------------------------------------------------------------

    def _bank_account_id(self, person_id: int,
                         wanted: "_Wanted") -> int | None:
        """Id CashCtrl gave the payment IBAN; needs the person as stored."""
        if not wanted.payment_iban:
            return None
        found = _find_iban(self._api.read_person(person_id),
                           wanted.payment_iban)
        if found is None:
            raise CashCtrlRejected("person/read.json",
                                   f"IBAN von {wanted.name} wurde nicht "
                                   f"gespeichert")
        return found

    def _moco_url(self, company: dict) -> str:
        return (f"https://{self._moco_subdomain}.mocoapp.com/companies/"
                f"{company['id']}")

    def _moco_link(self, company: dict) -> str:
        return f'<a href="{self._moco_url(company)}">In Moco öffnen</a>'

    @staticmethod
    def _wanted(company: dict, document_iban: str | None,
                warnings: list[str]) -> "_Wanted":
        address, problem = None, None
        try:
            address = parse_moco_address(company, own_name=_name(company))
        except UnreadableAddress as exc:
            problem = f"{_name(company)}: Adresse nicht lesbar ({exc})"

        ibans = []
        for raw in (company.get("iban"), document_iban):
            iban = _compact(raw)
            if not iban:
                continue
            if not _iban_checksum_valid(iban):
                # The company's own IBAN only matters if the document has
                # none; otherwise the hint would come up with every bill.
                if raw is document_iban or not _compact(document_iban):
                    warnings.append(f"{_name(company)}: IBAN {_masked(raw)} "
                                    f"ist ungültig und wurde nicht "
                                    f"übernommen")
            elif iban not in ibans:
                ibans.append(iban)
        # An invalid IBAN on the document must not silently turn into a
        # payment to the company's usual account.
        payment_iban = _compact(document_iban) or _compact(company.get("iban"))
        contacts = {"EMAIL_WORK": (company.get("email") or "").strip(),
                    "PHONE_WORK": (company.get("phone") or "").strip()}
        return _Wanted(
            nr=person_number(company), name=_name(company), address=address,
            address_problem=problem,
            contacts={t: a for t, a in contacts.items() if a},
            vat_uid=(company.get("vat_identifier") or "").strip() or None,
            ibans=ibans,
            payment_iban=payment_iban if payment_iban in ibans else None)


@dataclass(frozen=True)
class _Wanted:
    """What Moco says about the company, in CashCtrl's terms."""
    nr: str
    name: str
    address: dict | None
    address_problem: str | None
    contacts: dict[str, str]
    vat_uid: str | None
    ibans: list[str]
    payment_iban: str | None


def person_number(company: dict) -> str:
    """Moco numbers customers only; everyone else is `MOCO-<id>`."""
    return ((company.get("identifier") or "").strip()
            or _fallback_number(company))


def person_numbers(company: dict) -> tuple[str, ...]:
    """Every number the company's person may have in CashCtrl."""
    return tuple(dict.fromkeys((person_number(company),
                                _fallback_number(company))))


def _fallback_number(company: dict) -> str:
    return f"MOCO-{company['id']}"


def _name(company: dict) -> str:
    name = (company.get("name") or "").strip()
    return (_NAME_ADDITION.sub("", name) or name)[:COMPANY_MAX_CHARS]


def _writable(person: dict) -> dict:
    """The person as read, reduced to what `person/update` accepts."""
    fields = {k: person[k] for k in _PERSON_FIELDS
              if person.get(k) is not None}
    fields["addresses"] = _pick(person.get("addresses"), _ADDRESS_FIELDS)
    fields["bankAccounts"] = _pick(person.get("bankAccounts"), _BANK_FIELDS)
    fields["contacts"] = _pick(person.get("contacts"), _CONTACT_FIELDS)
    attachments = [{"fileId": a["fileId"]}
                   for a in person.get("attachments") or [] if a.get("fileId")]
    if attachments:
        fields["attachments"] = attachments
    return fields


def _pick(entries: list[dict] | None, keys: tuple[str, ...]) -> list[dict]:
    return [{k: e[k] for k in keys if e.get(k) is not None}
            for e in entries or []]


def _is_protected(person: dict) -> bool:
    return (person.get("isEmployee") is True
            or person.get("isInsurance") is True
            or any(person.get(name) for name in _PAYROLL_LISTS))


def _merged_addresses(current: list[dict], wanted: dict | None) -> list[dict]:
    """Moco's address replaces the main one and keeps its id."""
    if not wanted:
        return current
    index = next((n for n, a in enumerate(current)
                  if a.get("type") == "MAIN"), None)
    if index is None:
        return current + [{"type": "MAIN", **wanted}]
    old = current[index]
    if all(_words(old.get(k)) == _words(v) for k, v in wanted.items()):
        return current
    # The old canton belongs to the old address.
    kept = {k: v for k, v in old.items() if k != "canton"}
    return [{**kept, **wanted} if n == index else a
            for n, a in enumerate(current)]


def _merged_contacts(current: list[dict],
                     wanted: dict[str, str]) -> list[dict]:
    """Replaces the first entry of each type; other entries stay."""
    merged = [dict(c) for c in current]
    for contact_type, address in wanted.items():
        same = [c for c in merged if c.get("type") == contact_type]
        if any(c.get("address") == address for c in same):
            continue
        if same:
            same[0]["address"] = address
        else:
            merged.append({"type": contact_type, "address": address})
    return merged


def _new_bank_account(iban: str, *, first: bool) -> dict:
    return {"type": "DEFAULT" if first else "ORDER", "iban": iban}


def _find_iban(person: dict, iban: str | None) -> int | None:
    if not iban:
        return None
    return next((b["id"] for b in person.get("bankAccounts") or []
                 if _compact(b.get("iban")) == iban), None)


def _compact(value) -> str:
    return "".join(c for c in str(value or "") if c.isalnum()).upper()


def _masked(iban) -> str:
    """Enough to recognise the account without putting it into a chat."""
    compact = _compact(iban)
    return f"{compact[:4]}…{compact[-4:]}" if len(compact) > 8 else "…"


def _words(value) -> list[str]:
    return str(value or "").split()
