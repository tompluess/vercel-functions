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


class CashCtrlAccountMissing(CashCtrlLookupFailed):
    """An account Moco names doesn't exist in CashCtrl's chart of accounts.

    Separate from its parent, because the fix is in the document (or the
    chart of accounts), not in the setup of the organization.
    """


class NotTransferable(Exception):
    """A document can't be booked as Moco describes it.

    `reasons` are complete German sentences or phrases, one per problem.
    """

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


class UnsupportedTax(Exception):
    """No CashCtrl tax code can be chosen with confidence for a line item."""
