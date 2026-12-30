"""Made-up Moco records for the CashCtrl tests. The IBANs and references are
the public documentation examples."""

IBAN = "CH9300762011623852957"
OTHER_IBAN = "DE89370400440532013000"
QR_IBAN = "CH4431999123000889012"
QR_REFERENCE = "210000000003139471430009017"


def item(title="Papier", gross=10.81, account="6500", tax=8.1):
    return {"title": title, "gross_total": gross, "tax": tax,
            "vat": {"tax": tax, "reverse_charge": False, "intra_eu": False},
            "category": {"credit_account": account} if account else None}


def purchase(**changes):
    return {"id": 900, "identifier": "E270001", "receipt_identifier": "T-1",
            "title": "Büromaterial.pdf", "info": None, "iban": IBAN,
            "reference": None, "date": "2027-01-15", "due_date": "2027-02-14",
            "status": "pending", "payment_method": "bank_transfer",
            "gross_total": 10.81, "currency": "CHF",
            "file_url": "https://files.example/beleg.pdf?sig=secret",
            "tags": [], "company": {"id": 42, "name": "Muster AG"},
            "payments": [], "user": {"id": 7}, "items": [item()], **changes}


def company(**changes):
    return {"id": 42, "identifier": None, "name": "Muster AG (Lieferant)",
            "address": "Musterstrasse 1\n8000 Zürich", "country_code": "CH",
            "email": "info@example.com", "phone": "", "vat_identifier": None,
            "iban": None, **changes}
