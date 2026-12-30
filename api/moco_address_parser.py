"""Splits Moco's free-text company address into CashCtrl's address fields.

Moco keeps the address as one multi-line string. CashCtrl wants street, zip,
city and country apart, and the bank gets them that way in the payment file.
Anything that can't be split with confidence raises `UnreadableAddress`; the
caller then leaves the address out instead of guessing.

Pure, no I/O.
"""

import re

# ISO 3166 alpha-2 (Moco) to alpha-3 (CashCtrl), plus the names that appear
# as a last line of their own.
_COUNTRIES = {
    "CH": ("CHE", ("schweiz", "switzerland", "suisse", "svizzera")),
    "LI": ("LIE", ("liechtenstein", "fürstentum liechtenstein")),
    "DE": ("DEU", ("deutschland", "germany")),
    "AT": ("AUT", ("österreich", "austria")),
    "FR": ("FRA", ("frankreich", "france")),
    "IT": ("ITA", ("italien", "italy", "italia")),
    "NL": ("NLD", ("niederlande", "netherlands")),
    "BE": ("BEL", ("belgien", "belgium")),
    "LU": ("LUX", ("luxemburg", "luxembourg")),
    "IE": ("IRL", ("irland", "ireland")),
    "GB": ("GBR", ("grossbritannien", "united kingdom")),
    "US": ("USA", ("usa", "united states")),
}
_CANTONS = frozenset(
    "AG AI AR BE BL BS FR GE GL GR JU LU NE NW OW SG SH SO SZ TG TI UR VD VS "
    "ZG ZH".split())

# 9999 is no Swiss zip code. It stands for "address unknown" on companies
# that were only created to attach a receipt.
_PLACEHOLDER_ZIP = "9999"


class UnreadableAddress(Exception):
    """The address text doesn't follow a known pattern."""


def parse_moco_address(company: dict, *,
                       own_name: str | None = None) -> dict | None:
    """CashCtrl address fields without `type`; None if there is no address.

    A first line that repeats the company's name is dropped. `own_name` is a
    second spelling to look for, e.g. the name without "(Lieferant)".
    """
    lines = [line.strip() for line in
             (company.get("address") or "").splitlines() if line.strip()]
    if lines and lines[0] in ((company.get("name") or "").strip(), own_name):
        lines.pop(0)
    if not lines:
        return None

    country_code = (company.get("country_code") or "CH").upper()
    if country_code not in _COUNTRIES:
        raise UnreadableAddress(f"Land {country_code} ist nicht zugeordnet")
    country, names = _COUNTRIES[country_code]
    if lines[-1].casefold() in names:
        lines.pop()
    if not lines:
        return None

    place = _place(lines, country_code)
    if place is None:
        raise UnreadableAddress("Postleitzahl und Ort nicht erkannt")
    fields, used = place
    if country_code == "CH" and fields["zip"] == _PLACEHOLDER_ZIP:
        return None
    return {**fields, "country": country,
            "address": "\n".join(lines[:len(lines) - used])}


def _place(lines: list[str], country_code: str) -> tuple[dict, int] | None:
    """Zip and city from the end of the address, and how many lines it took."""
    last = lines[-1]
    if country_code == "US":
        if m := re.fullmatch(r"(.+), [A-Za-z ]+ (\d{5})(?:-\d{4})?", last):
            return {"zip": m[2], "city": m[1]}, 1
        if len(lines) > 1 and re.fullmatch(r"[A-Z]{2} \d{5}", last):
            return {"zip": last, "city": lines[-2]}, 2
        m = re.fullmatch(r"(\d{5}) (.+)", last)
        return ({"zip": m[1], "city": m[2]}, 1) if m else None
    if country_code == "NL":
        m = re.fullmatch(r"(\d{4} ?[A-Z]{2}) (.+)", last)
        return ({"zip": m[1], "city": m[2]}, 1) if m else None

    m = re.fullmatch(r"(?:[A-Z]{1,2}-)?(\d{4,5}) (.+)", last)
    if not m:
        return None
    fields = {"zip": m[1], "city": m[2]}
    if country_code == "CH":
        city, _, canton = m[2].rpartition(" ")
        if city and canton in _CANTONS:
            fields |= {"city": city, "canton": canton}
    return fields, 1
