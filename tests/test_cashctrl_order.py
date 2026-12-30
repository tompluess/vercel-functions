"""Unit tests for the document shape, its checksum and the notes."""

from dataclasses import replace

from api.cashctrl_order import (
    CashCtrlOrder,
    OrderLine,
    build_notes,
    describe_differences,
    split_notes,
)

URL = "https://example.mocoapp.com/purchases/1"
ORDER = CashCtrlOrder(
    kind="purchase_invoice", nr="E270001", date="2027-01-15", due_days=30,
    person_nr="MOCO-42", description="Büromaterial (T-1)",
    lines=(OrderLine("6500", "Papier", "10.81", "VN2"),
           OrderLine("4000", "Kabel", "5.00")),
    iban="CH9300762011623852957",
    notes=("Belegnummer Lieferant: T-1", "Zusatzinfo: Kunde <7> & Co"))


def test_fingerprint_is_stable():
    # Stored in CashCtrl. If this value changes, every document already
    # synced looks as if someone had corrected it by hand.
    assert ORDER.fingerprint == "1-4a70330faa9d2cb3"


def test_article_does_not_count():
    line = replace(ORDER.lines[0], article_nr="PV")
    other = replace(ORDER, lines=(line, ORDER.lines[1]))
    assert other.fingerprint == ORDER.fingerprint
    assert other.differing_fields(ORDER) == set()


def test_fingerprint_covers_every_field():
    changes = dict(kind="x", nr="x", date="x", due_days=1, person_nr="x",
                   description="x", lines=ORDER.lines[:1], reference="x",
                   iban="x", notes=())
    prints = {replace(ORDER, **{k: v}).fingerprint for k, v in changes.items()}
    assert len(prints | {ORDER.fingerprint}) == len(changes) + 1


def test_default_account_is_no_correction_if_moco_had_no_iban():
    without = replace(ORDER, iban="")
    assert ORDER.matches_fingerprint(without.fingerprint)
    assert ORDER.differing_fields(without) == set()
    assert not without.matches_fingerprint(ORDER.fingerprint)
    assert without.differing_fields(ORDER) == {"iban"}


def test_total():
    assert str(ORDER.total) == "15.81"


def test_differences_name_both_sides_and_mask_the_iban():
    current = replace(ORDER, iban="DE89370400440532013000", notes=(), lines=(
        replace(ORDER.lines[0], account_no="6600", tax_code=""),
        ORDER.lines[1]))
    assert describe_differences(ORDER, current) == [
        "Position 1, Konto: Moco «6500», CashCtrl «6600»",
        "Position 1, Steuercode: Moco «VN2», CashCtrl «–»",
        "IBAN: Moco «CH93…2957», CashCtrl «DE89…3000»",
        "Notizen des Syncs sind geändert"]
    assert describe_differences(ORDER, replace(ORDER, lines=())) == [
        "Anzahl Positionen: Moco «2», CashCtrl «0»"]


def test_notes_survive_the_round_trip():
    notes = build_notes(URL, ORDER)
    assert notes == (
        f'<a href="{URL}">E270001 in Moco öffnen</a>'
        "<br>Belegnummer Lieferant: T-1"
        "<br>Zusatzinfo: Kunde &lt;7&gt; &amp; Co")
    assert split_notes(notes.replace("<br>", "<br />")) == (ORDER.notes, [])


def test_manual_notes_are_kept_apart():
    edited = ("<p>" + build_notes(URL, ORDER)
              + "</p><p>Rückfrage bei <b>Treuhand</b></p>erledigt")
    own, manual = split_notes(edited)
    assert own == ORDER.notes
    assert manual == ["Rückfrage bei <b>Treuhand</b>", "erledigt"]
    assert split_notes(build_notes(URL, ORDER, manual)) == (own, manual)


def test_empty_notes():
    assert split_notes(None) == ((), [])
