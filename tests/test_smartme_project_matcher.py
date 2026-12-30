"""Unit tests for SmartmeProjectMatcher — label filtering, best-overlap
scoring (incl. the Musterdorf shared-village regression), tie → ambiguous,
and the project_energy_label helper."""

from api.smartme_project_matcher import (
    SmartmeProjectMatcher,
    project_energy_label,
)


# Mirrors the ZEV/Eigenverbrauch project landscape (invented names, tags as
# returned by GET /projects). The four Musterdorf projects share a village
# token — the exact failure mode MocoProjectResolver's any-shared-token
# tier can't handle.
PROJECTS = [
    {"id": 1, "name": "Sonnenhof Solarstrom Eigenverbrauch",
     "tags": ["Eigenverbrauch", "Stromproduktion"]},
    {"id": 2, "name": "Hauptstrasse 33, Beispielwil, Solarstrom Eigenverbrauch",
     "tags": ["Contracting", "Eigenverbrauch", "Stromproduktion"]},
    {"id": 3, "name": "Mattenhof1_Musterdorf - Contracting/Einspeisung",
     "tags": ["Contracting", "Stromproduktion", "ZEV"]},
    {"id": 4, "name": "ZEV Strombezug, Bauhaus / Landwirtschaft, Mattenhof 1, "
                      "Musterdorf",
     "tags": ["ZEV"]},
    {"id": 5, "name": "ZEV Strombezug, Rosenweg 1, Musterdorf",
     "tags": ["ZEV"]},
    {"id": 6, "name": "ZEV Strombezug, Lindenhof 2, Musterdorf",
     "tags": ["ZEV"]},
    # Unlabeled decoy — must be invisible to the matcher even though its
    # name would score on address tokens.
    {"id": 99, "name": "Sanierung Hauptstrasse 33, Beispielwil",
     "tags": ["Sanierung"]},
]


def test_indexes_only_energy_labeled_projects():
    m = SmartmeProjectMatcher(PROJECTS)
    assert m.indexed_count() == 6


def test_labels_match_case_insensitively():
    m = SmartmeProjectMatcher([
        {"id": 1, "name": "Testprojekt Eins", "tags": ["zev"]},
        {"id": 2, "name": "Testprojekt Zwei", "tags": ["EIGENVERBRAUCH"]},
    ])
    assert m.indexed_count() == 2


def test_real_sample_objekt_matches_unique_best_score():
    """The production sample: PDF Objekt with parenthesized address →
    the Beispielwil project wins on {hauptstrasse, 33, beispielwil}, and the
    unlabeled Sanierung decoy can't steal the match."""
    m = SmartmeProjectMatcher(PROJECTS)
    match = m.match("Gesamtverbrauch (Hauptstrasse 33 Beispielwil)")
    assert match.status == "matched"
    assert match.project["id"] == 2
    assert match.score == 3


def test_shared_village_token_does_not_cause_ambiguity():
    """Regression: four projects share "Musterdorf"; the street token must
    break the tie instead of reporting all of them as candidates."""
    m = SmartmeProjectMatcher(PROJECTS)
    match = m.match("Rosenweg 1 (Musterdorf)")
    assert match.status == "matched"
    assert match.project["id"] == 5


def test_house_number_token_disambiguates():
    """Single-digit house numbers survive tokenization (MIN_TOKEN_LEN=1)
    and tip the score between neighbouring installations."""
    m = SmartmeProjectMatcher(PROJECTS)
    match = m.match("Bauhaus / Landwirtschaft, Mattenhof 1, Musterdorf")
    assert match.status == "matched"
    assert match.project["id"] == 4


def test_top_score_tie_is_ambiguous():
    m = SmartmeProjectMatcher([
        {"id": 1, "name": "ZEV Strombezug, Rosenweg 1, Musterdorf",
         "tags": ["ZEV"]},
        {"id": 2, "name": "ZEV Strombezug, Rosenweg 3, Musterdorf",
         "tags": ["ZEV"]},
    ])
    # "Rosenweg (Musterdorf)" overlaps both equally — no house number to
    # break the tie.
    match = m.match("Rosenweg (Musterdorf)")
    assert match.status == "ambiguous"
    assert match.project is None
    assert match.candidate_count == 2


def test_no_token_overlap_is_no_match():
    m = SmartmeProjectMatcher(PROJECTS)
    match = m.match("Solarpark Zermatt")
    assert match.status == "no_match"
    assert match.project is None
    assert match.score == 0


def test_blank_objekt_is_empty():
    m = SmartmeProjectMatcher(PROJECTS)
    assert m.match(None).status == "empty"
    assert m.match("").status == "empty"
    assert m.match("  / _ ").status == "empty"


def test_project_energy_label_variants():
    assert project_energy_label({"tags": ["ZEV"]}) == "ZEV"
    assert project_energy_label({"tags": ["eigenverbrauch"]}) == "Eigenverbrauch"
    # ZEV wins when both labels are present (broader billing scope).
    assert project_energy_label(
        {"tags": ["Eigenverbrauch", "ZEV"]}) == "ZEV"
    assert project_energy_label({"tags": ["Sanierung"]}) is None
    assert project_energy_label({"tags": None}) is None
    assert project_energy_label({}) is None


# --- Kommission tier (tier 1) --------------------------------------------------

# The live ambiguity from draft 3071330: the Objekt's generic tokens
# (efh, 2, musterdorf) tie "Lindenhof 2" with "EFH Mattenhof 2".
LINDENHOF_OBJEKT = "EFH Lindenhof 2 (vZEV Mattenhof1_Musterdorf)"

MUSTERDORF_PROJECTS = [
    {"id": 3, "name": "Mattenhof1_Musterdorf - Contracting/Einspeisung",
     "tags": ["Contracting", "Stromproduktion", "ZEV"],
     "custom_properties": {"Kommission": "#Mattenhof1_Musterdorf"}},
    {"id": 6, "name": "ZEV Strombezug, Lindenhof 2, Musterdorf",
     "tags": ["ZEV"], "custom_properties": {"Kommission": None}},
    {"id": 7, "name": "ZEV Strombezug, EFH Mattenhof 2, Musterdorf",
     "tags": ["ZEV"], "custom_properties": {"Kommission": None}},
]


def test_unpinned_lindenhof_objekt_stays_ambiguous_on_tokens():
    """Without a Kommission pin the generic-token tie persists — the
    baseline this tier exists to fix."""
    m = SmartmeProjectMatcher(MUSTERDORF_PROJECTS)
    match = m.match(LINDENHOF_OBJEKT)
    assert match.status == "ambiguous"
    assert match.tier == "tokens"


def test_kommission_pin_resolves_the_token_tie():
    projects = [dict(p) for p in MUSTERDORF_PROJECTS]
    projects[1] = dict(projects[1],
                       custom_properties={"Kommission": "EFH Lindenhof 2"})
    m = SmartmeProjectMatcher(projects)
    match = m.match(LINDENHOF_OBJEKT)
    assert match.status == "matched"
    assert match.project["id"] == 6
    assert match.tier == "kommission"


def test_community_kommission_substring_does_not_hijack():
    """`#Mattenhof1_Musterdorf` normalizes to a *substring* of the Objekt's
    parenthesized community name ("vZEV Mattenhof1_Musterdorf"). Equality
    matching must NOT route the consumer bill to the community project —
    it falls through to the token tier instead."""
    m = SmartmeProjectMatcher(MUSTERDORF_PROJECTS)
    match = m.match(LINDENHOF_OBJEKT)
    assert match.project is None or match.project["id"] != 3


def test_kommission_matches_parenthesized_site_address():
    """A pin can also equal the paren content (the site address) — the
    Gesamtverbrauch naming style, where the pre-paren part is generic."""
    projects = [
        {"id": 2, "name": "Irgendein Projektname ohne Adresse",
         "tags": ["Eigenverbrauch"],
         "custom_properties": {"Kommission": "Hauptstrasse 33 Beispielwil"}},
        {"id": 9, "name": "Sanierung Hauptstrasse 33, Beispielwil, Umbau",
         "tags": ["Eigenverbrauch"], "custom_properties": {}},
    ]
    m = SmartmeProjectMatcher(projects)
    match = m.match("Gesamtverbrauch (Hauptstrasse 33 Beispielwil)")
    assert match.status == "matched"
    assert match.project["id"] == 2
    assert match.tier == "kommission"


def test_duplicate_kommission_pins_are_ambiguous():
    projects = [
        {"id": 1, "name": "Projekt Eins", "tags": ["ZEV"],
         "custom_properties": {"Kommission": "EFH Lindenhof 2"}},
        {"id": 2, "name": "Projekt Zwei", "tags": ["ZEV"],
         "custom_properties": {"Kommission": "EFH Lindenhof 2"}},
    ]
    m = SmartmeProjectMatcher(projects)
    match = m.match(LINDENHOF_OBJEKT)
    assert match.status == "ambiguous"
    assert match.tier == "kommission"
    assert match.candidate_count == 2


def test_unlabeled_project_kommission_is_invisible():
    projects = [
        {"id": 1, "name": "Sanierung irgendwo", "tags": ["Sanierung"],
         "custom_properties": {"Kommission": "EFH Lindenhof 2"}},
        {"id": 6, "name": "ZEV Strombezug, Lindenhof 2, Musterdorf",
         "tags": ["ZEV"], "custom_properties": {}},
    ]
    m = SmartmeProjectMatcher(projects)
    match = m.match(LINDENHOF_OBJEKT)
    # Falls to the token tier (unique — only one labeled candidate).
    assert match.status == "matched"
    assert match.project["id"] == 6
    assert match.tier == "tokens"


def test_token_matches_report_tokens_tier():
    m = SmartmeProjectMatcher(PROJECTS)
    match = m.match("Gesamtverbrauch (Hauptstrasse 33 Beispielwil)")
    assert match.tier == "tokens"
