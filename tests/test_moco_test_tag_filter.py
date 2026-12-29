"""Unit tests for MocoTestTagFilter."""

import pytest

from api.moco_test_tag_filter import MocoTestTagFilter


@pytest.mark.parametrize("mode", [None, "", "  ", "exclude", " Exclude "])
def test_exclude_is_the_default(mode):
    f = MocoTestTagFilter(mode)
    assert f.mode == "exclude"
    assert f.skips({"tags": ["Test"]})
    assert not f.skips({"tags": ["OCR"]})


def test_only_handles_nothing_but_test_records():
    f = MocoTestTagFilter("only")
    assert not f.skips({"tags": ["OCR", "Test"]})
    assert f.skips({"tags": ["OCR"]})


def test_all_never_skips():
    f = MocoTestTagFilter("all")
    assert not f.skips({"tags": ["Test"]})
    assert not f.skips({"tags": []})


@pytest.mark.parametrize("tag", ["test", "TEST", " Test "])
def test_tag_match_ignores_case_and_whitespace(tag):
    assert MocoTestTagFilter().skips({"tags": [tag]})


@pytest.mark.parametrize("tag", ["Testanlage", "Kein Test", "Protest"])
def test_tag_must_match_as_a_whole(tag):
    assert not MocoTestTagFilter().skips({"tags": [tag]})


@pytest.mark.parametrize("body", [{}, {"tags": None}, {"tags": "Test"},
                                  {"tags": [None, 1]}])
def test_missing_or_malformed_tags_count_as_not_test(body):
    assert not MocoTestTagFilter("exclude").skips(body)
    assert MocoTestTagFilter("only").skips(body)


def test_unknown_mode_raises():
    with pytest.raises(ValueError, match="onyl"):
        MocoTestTagFilter("onyl")
