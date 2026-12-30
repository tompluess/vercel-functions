"""Unit tests for payment_details. IBANs and references are the public
documentation examples."""

import pytest

from api.payment_details import payment_details

IBAN = "CH9300762011623852957"
QR_IBAN = "CH4431999123000889012"
QR_REFERENCE = "210000000003139471430009017"


def details(iban=None, reference=None, company_iban=None):
    return payment_details({"iban": iban, "reference": reference},
                           {"iban": company_iban})


def test_qr_bill():
    result = details("CH44 3199 9123 0008 8901 2",
                     "21 00000 00003 13947 14300 09017")
    assert (result.iban, result.reference) == (QR_IBAN, QR_REFERENCE)
    assert result.problem is None
    assert result.unusable_reference is None


def test_missing_leading_zeros_are_restored_for_a_qr_iban():
    assert details(QR_IBAN, "3139471430009018").reference == (
        "000000000003139471430009018")


@pytest.mark.parametrize("reference", [
    None, "", "210000000003139471430009018", "0", "RF18539007547034",
    "Rechnung 4711", "1" * 28, "²" * 27])
def test_qr_iban_without_valid_qr_reference_is_a_problem(reference):
    result = details(QR_IBAN, reference)
    assert result.reference == ""
    assert "QR-Referenz" in result.problem
    assert result.unusable_reference == (reference or None)


def test_creditor_reference_with_a_normal_iban():
    result = details(IBAN, "RF18 5390 0754 7034")
    assert (result.reference, result.problem) == ("RF18539007547034", None)


@pytest.mark.parametrize("reference", [
    QR_REFERENCE, "RF19539007547034", "R-4711"])
def test_other_references_never_reach_the_bank(reference):
    result = details(IBAN, reference)
    assert (result.reference, result.problem) == ("", None)
    assert result.unusable_reference == reference


def test_company_iban_fills_the_gap_but_never_replaces_an_invalid_one():
    assert details(None, None, IBAN).iban == IBAN
    invalid = details("CH0000762011623852957", None, IBAN)
    assert invalid.iban == ""
    assert "ungültig" in invalid.problem


def test_no_iban_at_all():
    assert "fehlt" in details().problem
