"""Exceptions shared by the CashCtrl collaborators.

They are split by the question the endpoints ask — can a webhook retry fix
this? `CashCtrlRateLimited` is a `URLError`, so it takes the existing 502
path. The others are application errors: Telegram alert plus HTTP 200 with
`ok: false`. Plain transport failures stay `HTTPError` / `URLError`.

The messages end up in Telegram and are therefore German.
"""

from urllib import error as urlerror


class CashCtrlRateLimited(urlerror.URLError):
    """HTTP 429 even after the short in-process retries."""


class CashCtrlRejected(Exception):
    """HTTP 200 with `"success": false`, or a response we can't make sense of.

    `errors` keeps CashCtrl's own list (`[{"field", "message"}]`) so callers
    can react to the field; the wording depends on the request language.
    """

    def __init__(self, path: str, message: str,
                 errors: list[dict] | None = None):
        super().__init__(f"CashCtrl {path}: {message}")
        self.path = path
        self.errors = errors or []

    def concerns(self, field: str) -> bool:
        return any(e.get("field") == field for e in self.errors)


class CashCtrlLookupFailed(Exception):
    """An account, code, article, category or field is missing or ambiguous."""


class UnsupportedTax(Exception):
    """No CashCtrl tax code can be chosen with confidence for a line item."""
