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


def invoice_item(title="Montage", net=100.0, **changes):
    return {"id": 1, "type": "item", "title": title, "net_total": net,
            "optional": False, **changes}


def invoice(**changes):
    return {"id": 700, "identifier": "R270001", "title": "Wartung 2027",
            "date": "2027-01-15", "due_date": "2027-02-14", "status": "sent",
            "customer_id": 42, "project_id": 5, "currency": "CHF",
            "tax": 8.1, "vat": {"tax": 8.1, "reverse_charge": False,
                                "intra_eu": False},
            "net_total": 100.0, "gross_total": 108.1, "discount": 0.0,
            "creditor_reference": "RF18539007547034", "tags": [],
            "reversal": False, "reversed": False, "reversed_invoice_id": None,
            "reversal_invoice_id": None, "items": [invoice_item()], **changes}


def customer(**changes):
    return company(identifier="K-10", name="Muster AG", **changes)


def project(*labels):
    return {"id": 5, "name": "Musterprojekt", "labels": list(labels)}
