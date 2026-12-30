"""MocoFeedbackService — shows in Moco what became of a document in CashCtrl.

Two labels that exclude each other (E9): «CashCtrl» means the document is in
CashCtrl and no change from Moco is pending, «CashCtrl prüfen» means someone
has to look at it. A comment names the reason, Telegram carries the same text.

Labels are only written when they change, because writing one may trigger the
next webhook. Such a webhook must not repeat a message either, hence `quiet`.

Everything here is a side effect of a sync that already happened: failures
are logged, never raised.
"""

import logging
from typing import Callable
from urllib import error as urlerror

from api.moco_client import MocoClient
from api.telegram_notifier import TelegramNotifier

logger = logging.getLogger("moco_feedback_service")

LABEL_OK = "CashCtrl"
LABEL_CHECK = "CashCtrl prüfen"

_URL_PATHS = {"Purchase": "purchases", "Invoice": "invoices"}


class MocoFeedbackService:
    def __init__(self, *, moco: MocoClient, telegram: TelegramNotifier | None,
                 subdomain: str, record_type: str, quiet: bool = False):
        """`quiet`: the webhook was caused by a change over the Moco API, so
        a record that is already flagged isn't reported again."""
        self._moco = moco
        self._telegram = telegram
        self._subdomain = subdomain
        self._record_type = record_type
        self._quiet = quiet

    def url(self, record_id: int) -> str:
        return (f"https://{self._subdomain}.mocoapp.com/"
                f"{_URL_PATHS[self._record_type]}/{record_id}")

    def confirm(self, record: dict, location: str) -> None:
        """The document is in CashCtrl, nothing from Moco is pending.
        `location` says where."""
        known, flagged = has_tag(record, LABEL_OK), has_tag(record, LABEL_CHECK)
        if known and not flagged:
            return
        if not self._set_label(record, LABEL_OK, LABEL_CHECK):
            # The label is what remembers that the comment was written.
            # Without it, every webhook would add another one.
            return
        self._comment(record, f"Erledigt. {location}" if flagged
                      else location)

    def flag(self, record: dict, title: str, lines: list[str], *,
             icon: str = "⚠️") -> None:
        """Something needs a person. `title` and `lines` are German."""
        if self._quiet and has_tag(record, LABEL_CHECK):
            logger.info("moco feedback: already flagged %s id=%s",
                        self._record_type, record.get("id"))
            return
        # Telegram first: it has to get out even if Moco refuses the label.
        self.hint(record, title, lines, icon=icon)
        self._set_label(record, LABEL_CHECK, LABEL_OK)
        self._comment(record, "\n".join([f"{icon} {title}",
                                         *(f"- {line}" for line in lines)]))

    def hint(self, record: dict, title: str, lines: list[str], *,
             icon: str = "⚠️", comment: bool = False) -> None:
        """Telegram only, or with a comment. Leaves the labels alone."""
        text = "\n".join([f"{icon} {title}", *(f"- {line}" for line in lines)])
        if self._telegram:
            self._telegram.notify(
                f"{text}\nMoco: {self.url(record['id'])}")
        if comment:
            self._comment(record, text)

    def _set_label(self, record: dict, wanted: str, unwanted: str) -> bool:
        done = True
        if not has_tag(record, wanted):
            done = self._attempt("label", record, lambda: self._moco.add_tags(
                self._record_type, record["id"], [wanted]))
        if has_tag(record, unwanted):
            done = self._attempt(
                "label", record, lambda: self._moco.remove_tags(
                    self._record_type, record["id"], [unwanted])) and done
        return done

    def _comment(self, record: dict, text: str) -> None:
        self._attempt("comment", record, lambda: self._moco.post_comment(
            commentable_id=record["id"], commentable_type=self._record_type,
            text=text))

    def _attempt(self, what: str, record: dict,
                 call: Callable[[], object]) -> bool:
        try:
            call()
            return True
        except urlerror.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            logger.warning("moco feedback: %s failed %s id=%s: %s %s", what,
                           self._record_type, record.get("id"), exc.code, body)
        except OSError as exc:  # URLError, timeout
            logger.warning("moco feedback: %s failed %s id=%s: %s", what,
                           self._record_type, record.get("id"), exc)
        return False


def has_tag(record: dict, tag: str) -> bool:
    return any(isinstance(t, str) and t.strip().casefold() == tag.casefold()
               for t in record.get("tags") or [])
