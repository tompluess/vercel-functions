"""PaymentDetails — IBAN and structured reference of a Moco purchase.

A payment file only carries two kinds of references: a QR reference together
with a QR-IBAN, or an ISO 11649 reference ("RF…") with a normal IBAN.
Anything else in Moco's `reference` field never reaches the bank.

Pure, no I/O.
"""

from dataclasses import dataclass

from api.anthropic_ocr_client import (
    SCOR_MAX_LENGTH,
    SCOR_MIN_LENGTH,
    SCOR_PREFIX,
    _iban_checksum_valid,
    _qr_check_digit,
    is_qr_iban,
)

QR_REFERENCE_LENGTH = 27


@dataclass(frozen=True)
class PaymentDetails:
    """`iban` and `reference` are normalized, and empty unless valid.

    `problem` says in German why a transfer isn't possible as it stands.
    `unusable_reference` is what Moco has, if the bank can't get it.
    """
    iban: str = ""
    reference: str = ""
    problem: str | None = None
    unusable_reference: str | None = None


def payment_details(purchase: dict, company: dict) -> PaymentDetails:
    """The purchase's IBAN, otherwise the supplier's. An invalid one on the
    purchase does not fall back: the money could go to the wrong account."""
    iban = _compact(purchase.get("iban")) or _compact(company.get("iban"))
    raw = str(purchase.get("reference") or "").strip()
    if not iban:
        return PaymentDetails(problem="Die IBAN fehlt",
                              unusable_reference=raw or None)
    if not _iban_checksum_valid(iban):
        return PaymentDetails(problem="Die IBAN ist ungültig",
                              unusable_reference=raw or None)

    if is_qr_iban(iban):
        reference = _qr_reference(raw)
        if reference:
            return PaymentDetails(iban, reference)
        return PaymentDetails(iban, problem="Zur QR-IBAN fehlt eine gültige "
                                            "QR-Referenz",
                              unusable_reference=raw or None)
    reference = creditor_reference(raw)
    return PaymentDetails(iban, reference,
                          unusable_reference=(raw or None)
                          if not reference else None)


def _qr_reference(raw: str) -> str:
    """27 digits with a matching check digit; Moco drops leading zeros."""
    digits = _compact(raw)
    if (not digits.isdecimal() or not digits.isascii()
            or len(digits) > QR_REFERENCE_LENGTH):
        return ""
    digits = digits.zfill(QR_REFERENCE_LENGTH)
    if not int(digits) or _qr_check_digit(digits[:-1]) != int(digits[-1]):
        return ""
    return digits


def creditor_reference(raw: str) -> str:
    """Normalized ISO 11649 reference, empty unless valid."""
    reference = _compact(raw)
    if (reference.startswith(SCOR_PREFIX) and reference.isascii()
            and SCOR_MIN_LENGTH <= len(reference) <= SCOR_MAX_LENGTH
            and reference[2:4].isdigit()
            and _iban_checksum_valid(reference)):
        return reference
    return ""


def _compact(value) -> str:
    return "".join(c for c in str(value or "") if c.isalnum()).upper()
