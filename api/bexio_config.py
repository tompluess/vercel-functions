"""Bexio-side configuration for the sync services.

These are non-secret bookkeeping identifiers for the destination Bexio account.
They are intentionally hardcoded — they change rarely, are not credentials,
and are easier to review in a diff than to track across env vars. Actual
secrets (API token, webhook signing key) live in env vars; see README.

The only value kept in an env var is the per-Moco-user manual-bill bank
routing (`BEXIO_MANUAL_BANK_MAP`) — it references staff first names, which
shouldn't be committed to a public repo.
"""

import json
import os

# Owner of every record created via the sync (Bexio user id).
USER_ID = 2
OWNER_ID = 2
CONTACT_PARTNER_ID = 2

# Default bank account used for QR/IBAN payments and outgoing payments on the
# expense flow. Manual bills override this based on the source Moco user
# (see manual_bank_account_id below).
BANK_ACCOUNT_ID = 2

# Bexio contact types: 1 = Company, 2 = Person.
CONTACT_TYPE_ID_COMPANY = 1
# Bexio country ids: 1 = Switzerland.
COUNTRY_ID_CH = 1

# Defaults for the invoice flow.
LANGUAGE_ID_DE = 1
CURRENCY_ID_CHF = 1
PAYMENT_TYPE_ID = 4    # Bank transfer
MWST_TYPE = 0          # Net amounts, MWST shown per position
MWST_IS_NET = True
INVOICE_UNIT_ID = 1    # "pcs"

# Fallbacks when account lookup misses.
DEFAULT_BOOKING_ACCOUNT_NO = "4000"
DEFAULT_TAX_ID = 10

# Bexio tax *codes* booked on 0% bills. Codes rather than numeric tax ids:
# they're what the operator sees in Bexio's UI, and the id is looked up via
# `GET /3.0/taxes`.
VAT_EXEMPT_TAX_CODE = "VSF"
# Bezugsteuer (reverse charge). The VAT return separates material/services
# (Ziffer 400) from investments and other operating expense (Ziffer 405), so
# the code follows the booking account: 4xxx is material/services.
REVERSE_CHARGE_TAX_CODE_MATERIAL = "BZM81"
REVERSE_CHARGE_TAX_CODE_OPERATING = "BZB81"


def manual_bank_account_id(moco_user_firstname: str | None) -> int:
    """Resolve the Bexio bank_account_id used for MANUAL (non-IBAN) bills
    based on the originating Moco user's first name.

    Read from `BEXIO_MANUAL_BANK_MAP` env var (JSON object). Use a `default`
    key for the catch-all bank id:

        BEXIO_MANUAL_BANK_MAP='{"default": 10, "Anna": 11, "Max": 12}'

    If the env var is missing or malformed, falls back to BANK_ACCOUNT_ID so
    bill creation still works (with the wrong account, which is recoverable
    in Bexio).
    """
    raw = os.environ.get("BEXIO_MANUAL_BANK_MAP", "")
    try:
        mapping = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return BANK_ACCOUNT_ID
    if moco_user_firstname and moco_user_firstname in mapping:
        return int(mapping[moco_user_firstname])
    return int(mapping.get("default", BANK_ACCOUNT_ID))


def outgoing_payment_sender() -> dict | None:
    """Sender (own-company) fields embedded in every Bexio outgoing payment.

    Bexio's POST /4.0/payment/outgoing-payments expects the paying party
    duplicated in every request (name, IBAN, bank, address). These values
    are static for our company but shouldn't be committed to a public repo,
    so they're env-driven via `BEXIO_OUTGOING_PAYMENT_SENDER` (JSON object).

    Expected keys (all strings unless noted): `name`, `iban`, `bank_name`,
    `bc_no`, `street`, `house_no`, `postcode`, `city`, `country_code`,
    and `bank_account_id` (int — defaults to BANK_ACCOUNT_ID when absent).

    Returns None when the env var is missing or malformed. The caller is
    expected to surface that as a Telegram alert and skip payment creation
    rather than crash the whole sync (the bill is the authoritative side
    effect; payment creation is an enrichment step).
    """
    raw = os.environ.get("BEXIO_OUTGOING_PAYMENT_SENDER", "")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None
