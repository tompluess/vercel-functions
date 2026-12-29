"""MocoTestTagFilter — keeps test records out of the wrong environment.

Purchases and invoices tagged `Test` in Moco are meant for a test deployment
only. Every deployment attached to the same Moco account receives the same
webhooks, so each one decides by configuration (`MOCO_TEST_TAG_FILTER`) which
records it handles:

  - `exclude` (default): skip records tagged `Test`
  - `only`: handle nothing but records tagged `Test`
  - `all`: no filtering

An unknown mode raises instead of falling back to the default: a typo in a
test deployment would otherwise silently turn `only` into `exclude`.

Pure, no I/O.
"""

TEST_TAG = "Test"


class MocoTestTagFilter:
    EXCLUDE = "exclude"
    ONLY = "only"
    ALL = "all"
    MODES = (EXCLUDE, ONLY, ALL)

    def __init__(self, mode: str | None = None):
        normalized = (mode or "").strip().casefold() or self.EXCLUDE
        if normalized not in self.MODES:
            raise ValueError(f"unknown test tag filter mode: {mode!r} "
                             f"(expected one of {', '.join(self.MODES)})")
        self.mode = normalized

    def skips(self, body: dict) -> bool:
        """True if this deployment must not handle the given Moco record."""
        if self.mode == self.ALL:
            return False
        is_test = _has_test_tag(body)
        return is_test if self.mode == self.EXCLUDE else not is_test


def _has_test_tag(body: dict) -> bool:
    """Whole-tag match, case-insensitive and trimmed ("Testanlage" is no hit)."""
    tags = body.get("tags") or []
    if not isinstance(tags, list):
        return False
    return any(isinstance(t, str) and t.strip().casefold() == TEST_TAG.casefold()
               for t in tags)
