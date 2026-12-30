"""revenue_account — revenue account of an invoice from its project's labels.

Used by the Bexio and the CashCtrl invoice sync, so both book alike. Pure.
"""

from dataclasses import dataclass

DEFAULT_REVENUE_ACCOUNT_NO = "3210"

# Replicates the n8n "Evaluate Profit Account" JS node. Order matters: a later
# label wins, so it goes from least to most specific.
_ACCOUNT_BY_LABEL: list[tuple[str, str]] = [
    ("Zins", "6961"),
    ("Stromproduktion", "3010"),
    ("Solarstrom", "3010"),
    ("ZEV", "3030"),
    ("Eigenverbrauch", "3020"),
    ("SDL", "3050"),
    ("Systemdienstleistung", "3050"),
    ("Auftrag", "3210"),
    ("AC-Elektro", "3220"),
    ("AC", "3220"),
    ("Elektro", "3220"),
    ("Dienstleistung", "3400"),
    ("Beratung", "3400"),
    ("Personalverleih", "3480"),
    ("Wartung", "3450"),
    ("Service", "3450"),
    ("Service und Wartung", "3450"),
    ("Energie-Management", "3410"),
    ("Material-Handel", "3200"),
]


@dataclass(frozen=True)
class RevenueAccount:
    number: str
    is_default: bool  # no label matched


def revenue_account(project_labels: list[str]) -> RevenueAccount:
    matches = [number for label, number in _ACCOUNT_BY_LABEL
               if label in project_labels]
    if matches:
        return RevenueAccount(matches[-1], False)
    return RevenueAccount(DEFAULT_REVENUE_ACCOUNT_NO, True)
