"""Unit tests for parse_moco_address. All addresses are made up."""

import pytest

from api.moco_address_parser import UnreadableAddress, parse_moco_address


def parse(address, country="CH", name="Muster AG", **kwargs):
    return parse_moco_address({"name": name, "address": address,
                               "country_code": country}, **kwargs)


@pytest.mark.parametrize("address, expected", [
    ("Muster AG\nTestweg 1\n8000 Zürich",
     {"address": "Testweg 1", "zip": "8000", "city": "Zürich"}),
    ("Testweg 1\r\n\r\n 8000 Zürich \r\nSchweiz",
     {"address": "Testweg 1", "zip": "8000", "city": "Zürich"}),
    ("Abteilung X\nTestweg 1\nCH-6000 Luzern 7",
     {"address": "Abteilung X\nTestweg 1", "zip": "6000", "city": "Luzern 7"}),
    ("Testweg 1\n5000 Musterdorf AG",
     {"address": "Testweg 1", "zip": "5000", "city": "Musterdorf",
      "canton": "AG"}),
    ("8000 Zürich", {"address": "", "zip": "8000", "city": "Zürich"}),
])
def test_swiss_addresses(address, expected):
    assert parse(address) == {**expected, "country": "CHE"}


@pytest.mark.parametrize("country, address, expected", [
    ("DE", "Testweg 1\nD-10115 Berlin\nDeutschland",
     {"zip": "10115", "city": "Berlin", "country": "DEU"}),
    # "AG" is a Swiss canton only in Switzerland.
    ("DE", "Testweg 1\n10115 Ort AG",
     {"zip": "10115", "city": "Ort AG", "country": "DEU"}),
    ("NL", "Testweg 1\n1234 AB Amsterdam",
     {"zip": "1234 AB", "city": "Amsterdam", "country": "NLD"}),
    ("US", "Testweg 1\nSpringfield, Illinois 62701\nUSA",
     {"zip": "62701", "city": "Springfield", "country": "USA"}),
    ("US", "Testweg 1\n62701 Springfield\nUnited States",
     {"zip": "62701", "city": "Springfield", "country": "USA"}),
    ("US", "Testweg 1\nSpringfield\nIL 62701",
     {"zip": "IL 62701", "city": "Springfield", "country": "USA"}),
])
def test_foreign_addresses(country, address, expected):
    assert parse(address, country) == {**expected, "address": "Testweg 1"}


def test_second_spelling_of_the_name_is_dropped():
    parsed = parse("Muster AG\nTestweg 1\n8000 Zürich",
                   name="Muster AG (Lieferant)", own_name="Muster AG")
    assert parsed["address"] == "Testweg 1"


@pytest.mark.parametrize("address", [None, "", " \n ", "Muster AG",
                                     "Muster AG\nSchweiz", "9999 Beleg"])
def test_no_address(address):
    assert parse(address) is None


@pytest.mark.parametrize("country, address", [
    ("CH", "Testweg 1"), ("CH", "Testweg 1\nZürich 8000"),
    ("US", "Testweg 1\nSpringfield"), ("XX", "Testweg 1\n1000 Ort")])
def test_unreadable(country, address):
    with pytest.raises(UnreadableAddress):
        parse(address, country)
