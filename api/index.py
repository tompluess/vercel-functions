"""
Vercel Functions entrypoint.

  GET  /                          — health check
  POST /api/moco-sync             — Moco Activity webhook receiver (Moco -> Moco)
  POST /api/bexio-expense-sync    — Moco Purchase webhook receiver (Moco -> Bexio bill)
  POST /api/bexio-invoice-sync    — Moco Invoice webhook receiver (Moco -> Bexio invoice)
  POST /api/cashctrl-expense-sync — Moco Purchase webhook receiver (Moco -> CashCtrl document)
  POST /api/cashctrl-invoice-sync — Moco Invoice webhook receiver (Moco -> CashCtrl document)
  POST /api/brevo-contact-sync    — Moco Contact webhook receiver (Moco -> Brevo)
  POST /api/supplier-invoice-ocr  — Moco Purchase webhook receiver (PDF OCR -> Moco draft patch)

This file is intentionally thin: it parses the request, delegates auth to
`MocoWebhookValidator`, and hands the parsed body to the appropriate service.
"""

import json
import logging
import os
from datetime import date
from typing import Any
from urllib import error as urlerror

from fastapi import FastAPI, HTTPException, Request

from api.anthropic_ocr_client import AnthropicOcrClient, AnthropicOcrError
from api.bexio_api import BexioAPI
from api.bexio_expense_sync_service import BexioExpenseSyncService
from api.bexio_invoice_sync_service import BexioInvoiceSyncService
from api.bexio_token_provider import BexioTokenProvider
from api.kv_client import KVClient
from api.brevo_api import BrevoAPI
from api.brevo_contact_sync_service import BrevoContactSyncService
from api.cashctrl_api import CashCtrlAPI
from api.cashctrl_errors import CashCtrlLookupFailed, CashCtrlRejected
from api.cashctrl_expense_sync_service import CashCtrlExpenseSyncService
from api.cashctrl_id_resolver import CashCtrlIdResolver
from api.cashctrl_invoice_sync_service import CashCtrlInvoiceSyncService
from api.cashctrl_order_writer import CashCtrlOrderWriter
from api.cashctrl_person_service import CashCtrlPersonService
from api.energy_credit_note_service import EnergyCreditNoteService
from api.moco_api import MocoAPI
from api.moco_category_resolver import MocoCategoryResolver
from api.moco_feedback_service import MocoFeedbackService
from api.moco_invoice_client import MocoInvoiceClient
from api.moco_project_resolver import MocoProjectResolver
from api.moco_purchase_client import MocoPurchaseClient
from api.moco_supplier_matcher import MocoSupplierMatcher
from api.moco_sync_service import MocoSyncService, TargetNotFoundError
from api.moco_test_tag_filter import MocoTestTagFilter
from api.moco_webhook_validator import MocoWebhookValidator
from api.moco_client import MocoClient
from api.smartme_energy_expense_service import SmartmeEnergyExpenseService
from api.smartme_project_matcher import SmartmeProjectMatcher
from api.stromproduktion_project_matcher import StromproduktionProjectMatcher
from api.supplier_invoice_ocr_service import SupplierInvoiceOcrService
from api.telegram_notifier import TelegramNotifier

logger = logging.getLogger("moco_sync")
logging.basicConfig(level=logging.INFO)

MAX_BODY_BYTES = 64 * 1024

# Telegram error notifications are wired into every endpoint, so these are
# required everywhere (see _notify_failure / the expense skip notifications).
REQUIRED_ENV_TELEGRAM = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]

REQUIRED_ENV_MOCO_SYNC = [
    "MOCO_WEBHOOK_SECRET", "MOCO_SUBDOMAIN", "MOCO_USER_ID_FILTER",
    "MOCO_TARGET_SUBDOMAIN", "MOCO_TARGET_API_KEY", "MOCO_TARGET_COMPANY_ID",
    "MOCO_TARGET_DEFAULT_PROJECT_ID", "MOCO_TARGET_DEFAULT_TASK_ID",
    *REQUIRED_ENV_TELEGRAM,
]

# Bexio auth is OAuth2 (Keycloak). The rotating refresh token can't live in an
# env var, so we keep the client credentials here and the token state in Redis
# (`REDIS_URL`, the single connection string from the Marketplace integration).
# See BexioTokenProvider / scripts/bexio_oauth_bootstrap.py.
REQUIRED_ENV_BEXIO_SYNC = [
    "MOCO_WEBHOOK_SECRET", "MOCO_SUBDOMAIN", "MOCO_API_KEY",
    "BEXIO_CLIENT_ID", "BEXIO_CLIENT_SECRET", "REDIS_URL",
    *REQUIRED_ENV_TELEGRAM,
]

REQUIRED_ENV_CASHCTRL_SYNC = [
    "MOCO_WEBHOOK_SECRET", "MOCO_SUBDOMAIN", "MOCO_API_KEY",
    "CASHCTRL_SUBDOMAIN", "CASHCTRL_API_KEY", "CASHCTRL_SYNC_FROM_DATE",
    *REQUIRED_ENV_TELEGRAM,
]

# Ids of accounts, tax codes and categories, kept while the instance is warm.
# One dict per organization; CashCtrlIdResolver expires the entries.
_cashctrl_id_cache: dict[str, dict] = {}

REQUIRED_ENV_BREVO_SYNC = [
    "MOCO_WEBHOOK_SECRET", "MOCO_SUBDOMAIN",
    "MOCO_API_KEY", "BREVO_API_KEY", "BREVO_LIST_ID",
    *REQUIRED_ENV_TELEGRAM,
]

# Supplier-invoice OCR needs:
#   - the usual Moco auth (webhook secret + account creds),
#   - the Anthropic key for the OCR call.
# The Bexio credentials are deliberately NOT required here: they are only
# used to hand an auto-released purchase straight to the expense sync
# (see OPTIONAL_ENV_BEXIO_HANDOFF below), and an instance without them
# must keep OCRing rather than fail the whole endpoint with a 500.
# The VAT code is resolved dynamically per invoice (OCR vat_rate matched
# against GET /vat_code_purchases, falling back to the supplier's default),
# so there's no env-var default. MOCO_SUBDOMAIN is the same value used by
# all the Moco-side clients.
REQUIRED_ENV_SUPPLIER_INVOICE_OCR = [
    "MOCO_WEBHOOK_SECRET", "MOCO_SUBDOMAIN",
    "MOCO_API_KEY", "ANTHROPIC_API_KEY",
    *REQUIRED_ENV_TELEGRAM,
]

# Enables the auto-release → Bexio hand-off when all three are present.
# Same keys `REQUIRED_ENV_BEXIO_SYNC` needs; listed separately because
# here they are opt-in, not a precondition.
OPTIONAL_ENV_BEXIO_HANDOFF = ["BEXIO_CLIENT_ID", "BEXIO_CLIENT_SECRET",
                              "REDIS_URL"]

app = FastAPI()


@app.get("/")
def hello() -> dict[str, str]:
    return {"message": "Hello, World!"}


@app.post("/api/moco-sync")
async def moco_sync_webhook(request: Request) -> dict[str, Any]:
    cfg = _require_env(REQUIRED_ENV_MOCO_SYNC)
    raw = await _read_body(request)
    _verify_moco_auth(cfg, request, raw)

    target = request.headers.get("x-moco-target")
    event = request.headers.get("x-moco-event")
    if target != "Activity":
        logger.warning("rejecting: not_activity_target (target=%s event=%s)",
                       target, event)
        raise HTTPException(422, f"not_activity_target: {target}")
    if event not in ("create", "update", "delete"):
        logger.warning("rejecting: event_not_handled (event=%s target=%s)",
                       event, target)
        raise HTTPException(422, f"event_not_handled: {event}")

    body = _parse_json(raw)

    # Skip user filtering on delete — Moco's delete webhook body is just
    # {id}, so there's no user.id to read. Safety is preserved by the
    # namespaced-id lookup in sync_delete: we'll only ever delete a target
    # activity that we ourselves created, which already passed the filter on
    # create/update.
    if event != "delete":
        user_id = (body.get("user") or {}).get("id")
        if str(user_id) != cfg["MOCO_USER_ID_FILTER"]:
            # Routine gate: fires on every activity from a non-filtered user.
            # A retry can't change the user, so ACK with 200 (a 4xx would make
            # Moco retry — only 2xx stops it) and skip silently (no Telegram).
            logger.info("skipping: user_filter (user_id=%s body_keys=%s)",
                        user_id, sorted(body.keys()))
            return {"ok": True, "event": event, "skipped": "user_filter"}

    api = MocoAPI(
        subdomain=cfg["MOCO_TARGET_SUBDOMAIN"],
        api_key=cfg["MOCO_TARGET_API_KEY"],
        company_id=cfg["MOCO_TARGET_COMPANY_ID"],
    )
    service = MocoSyncService(
        api=api,
        default_project_id=int(cfg["MOCO_TARGET_DEFAULT_PROJECT_ID"]),
        default_task_id=int(cfg["MOCO_TARGET_DEFAULT_TASK_ID"]),
        source_account_url=cfg["MOCO_SUBDOMAIN"],
    )
    notifier = _build_notifier(cfg)
    dispatch = {"create": service.sync_create,
                "update": service.sync_update,
                "delete": service.sync_delete}
    try:
        result = dispatch[event](body)
    except TargetNotFoundError as e:
        # Application-level mismatch: the source activity has no counterpart in
        # the target. A retry can't fix it, so notify and ACK with 200 to stop
        # Moco retrying (the alert now carries the visibility the 404 used to).
        logger.warning("delete: target_not_found remote_id=%s", e)
        return _app_error(notifier, request, event, body, f"target_not_found: {e}")
    except urlerror.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        logger.error("target API error: %s %s", e.code, err_body)
        detail = f"target_error: {e.code} {err_body}"
        if e.code >= 500:
            # Upstream server error — transient infrastructure; let Moco retry.
            raise HTTPException(502, detail)
        return _app_error(notifier, request, event, body, detail)
    except urlerror.URLError as e:
        # Upstream unreachable — infrastructure; let Moco retry (no Telegram
        # ping, or a flapping upstream would spam the chat on every retry).
        logger.error("target unreachable: %s", e)
        raise HTTPException(502, "target_unreachable")
    except Exception as e:
        logger.exception("Exception: %s, Error on request with payload=%s", e, body)
        return _app_error(notifier, request, event, body, f"internal_error: {e}")

    logger.info("synced source=%s event=%s result=%s",
                body.get("id"), event, result)
    return {"ok": True, "event": event, **result}


@app.post("/api/bexio-expense-sync")
async def bexio_expense_sync_webhook(request: Request) -> dict[str, Any]:
    return await _handle_moco_dispatch_webhook(
        request,
        required_env=REQUIRED_ENV_BEXIO_SYNC,
        expected_target="Purchase",
        upstream_label="bexio",
        skip_api_updates=True,
        build_service=lambda cfg, notifier: BexioExpenseSyncService(
            bexio=_build_bexio_api(cfg),
            moco=MocoClient(
                subdomain=cfg["MOCO_SUBDOMAIN"],
                api_key=cfg["MOCO_API_KEY"],
            ),
            subdomain=cfg["MOCO_SUBDOMAIN"],
            telegram=notifier,
            test_tag_filter=_build_test_tag_filter(),
        ),
    )


@app.post("/api/bexio-invoice-sync")
async def bexio_invoice_sync_webhook(request: Request) -> dict[str, Any]:
    return await _handle_moco_dispatch_webhook(
        request,
        required_env=REQUIRED_ENV_BEXIO_SYNC,
        expected_target="Invoice",
        upstream_label="bexio",
        skip_api_updates=True,
        build_service=lambda cfg, notifier: BexioInvoiceSyncService(
            bexio=_build_bexio_api(cfg),
            moco=MocoClient(
                subdomain=cfg["MOCO_SUBDOMAIN"],
                api_key=cfg["MOCO_API_KEY"],
            ),
            subdomain=cfg["MOCO_SUBDOMAIN"],
            telegram=notifier,
            test_tag_filter=_build_test_tag_filter(),
        ),
    )


@app.post("/api/cashctrl-expense-sync")
async def cashctrl_expense_sync_webhook(request: Request) -> dict[str, Any]:
    return await _handle_moco_dispatch_webhook(
        request,
        required_env=[*REQUIRED_ENV_CASHCTRL_SYNC,
                      "CASHCTRL_PRIVATE_ACCOUNT_MAP"],
        expected_target="Purchase",
        upstream_label="cashctrl",
        handles_delete=True,
        build_service=lambda cfg, notifier: _build_cashctrl_expense_sync(
            cfg, notifier, by_api=_is_api_origin(request)),
    )


@app.post("/api/cashctrl-invoice-sync")
async def cashctrl_invoice_sync_webhook(request: Request) -> dict[str, Any]:
    return await _handle_moco_dispatch_webhook(
        request,
        required_env=REQUIRED_ENV_CASHCTRL_SYNC,
        expected_target="Invoice",
        upstream_label="cashctrl",
        handles_delete=True,
        build_service=lambda cfg, notifier: _build_cashctrl_invoice_sync(
            cfg, notifier, by_api=_is_api_origin(request)),
    )


@app.post("/api/brevo-contact-sync")
async def brevo_contact_sync_webhook(request: Request) -> dict[str, Any]:
    return await _handle_moco_dispatch_webhook(
        request,
        required_env=REQUIRED_ENV_BREVO_SYNC,
        expected_target="Contact",
        upstream_label="brevo",
        build_service=lambda cfg, notifier: BrevoContactSyncService(
            brevo=BrevoAPI(api_key=cfg["BREVO_API_KEY"]),
            moco=MocoClient(
                subdomain=cfg["MOCO_SUBDOMAIN"],
                api_key=cfg["MOCO_API_KEY"],
            ),
            subdomain=cfg["MOCO_SUBDOMAIN"],
            list_id=int(cfg["BREVO_LIST_ID"]),
        ),
    )


@app.post("/api/supplier-invoice-ocr")
async def supplier_invoice_ocr_webhook(request: Request) -> dict[str, Any]:
    """Enrich a Moco draft purchase with Claude-Vision OCR'd PDF fields.

    Separate handler instead of reusing `_handle_moco_dispatch_webhook`
    because this flow has its own error-mapping shape: an
    `AnthropicOcrError` carries a `status_code` that splits the same way
    as a `urlerror.HTTPError` (4xx → app error, 5xx → infra). Inlining
    the auth/parse plumbing here keeps the OCR control flow self-contained
    and avoids growing the shared helper a fourth axis of customization.
    """
    cfg = _require_env(REQUIRED_ENV_SUPPLIER_INVOICE_OCR)
    raw = await _read_body(request)
    _verify_moco_auth(cfg, request, raw)

    target = request.headers.get("x-moco-target")
    event = request.headers.get("x-moco-event")
    # Moco sets `x-moco-target` to the entity class — `Purchase::Draft`
    # for draft-purchase events (distinct from `Purchase` which the
    # bexio-expense-sync webhook listens to). So the two endpoints
    # disambiguate naturally on the target header without needing a
    # custom override on the webhook config.
    if target != "Purchase::Draft":
        logger.warning("rejecting: unexpected target=%s expected=Purchase::Draft",
                       target)
        raise HTTPException(422, f"unexpected_target: {target}")
    if event not in ("create", "update"):
        logger.warning("rejecting: event_not_handled event=%s", event)
        raise HTTPException(422, f"event_not_handled: {event}")

    parsed = _parse_json(raw)
    body = parsed.get("body") if isinstance(parsed.get("body"), dict) else parsed

    notifier = _build_notifier(cfg)
    moco = MocoClient(
        subdomain=cfg["MOCO_SUBDOMAIN"],
        api_key=cfg["MOCO_API_KEY"],
    )
    purchase_client = MocoPurchaseClient(
        subdomain=cfg["MOCO_SUBDOMAIN"],
        api_key=cfg["MOCO_API_KEY"],
    )
    # Build the Kommission→project resolver per request. One extra
    # `GET /projects` call (~100ms) is acceptable to keep the resolver
    # fresh: a project added in Moco between webhook fires would
    # otherwise be invisible until the next deploy. A failed projects
    # listing degrades gracefully — the resolver gets an empty index,
    # every assignment becomes a no-op (no_match), but the OCR pipeline
    # still produces the purchase.
    try:
        projects = moco.list_projects()
    except Exception:
        logger.exception("ocr: list_projects failed; project assignment "
                         "disabled for this webhook")
        projects = []
    project_resolver = MocoProjectResolver(projects)
    # Same per-request rationale for the category resolver. On failure
    # the resolver has an empty catalog and the category-id chain
    # uniformly falls through to "omit" — the purchase still gets
    # created.
    try:
        categories = purchase_client.list_categories()
    except Exception:
        logger.exception("ocr: list_categories failed; category resolution "
                         "disabled for this webhook")
        categories = []
    category_resolver = MocoCategoryResolver(categories)
    ocr = AnthropicOcrClient(api_key=cfg["ANTHROPIC_API_KEY"])
    # smart-me Energiekostenabrechnungen arrive on the same inbox but
    # become a project expense instead of a purchase. The matcher indexes
    # the ZEV/Eigenverbrauch-labeled subset of the same per-request
    # projects list the Kommission resolver uses — no extra API call.
    smartme_service = SmartmeEnergyExpenseService(
        moco=moco,
        purchase_client=purchase_client,
        ocr=ocr,
        matcher=SmartmeProjectMatcher(projects),
        subdomain=cfg["MOCO_SUBDOMAIN"],
        telegram=notifier,
    )
    # EVU production credit notes (see energy_credit_note_service.py)
    # become a project expense + Moco invoice instead of a purchase. The
    # matcher indexes the Stromproduktion-tagged subset of the same
    # per-request `projects` list the Kommission resolver uses — no extra
    # API call.
    moco_invoices = MocoInvoiceClient(
        subdomain=cfg["MOCO_SUBDOMAIN"],
        api_key=cfg["MOCO_API_KEY"],
    )
    # Third detection signal (`is_evu_tagged_customer`): some EVUs only
    # carry the EVU tag on their type=customer company record (confirmed
    # live: CKW, BKW) — same graceful-degrade-on-failure posture as
    # projects/categories above; an empty list just means this signal
    # never fires, the other two still can.
    try:
        customers = moco.list_customers()
    except Exception:
        logger.exception("ocr: list_customers failed; EVU customer-tag "
                         "detection signal disabled for this webhook")
        customers = []
    energy_credit_note_service = EnergyCreditNoteService(
        moco=moco,
        moco_invoices=moco_invoices,
        purchase_client=purchase_client,
        ocr=ocr,
        matcher=StromproduktionProjectMatcher(projects),
        customer_matcher=MocoSupplierMatcher(customers),
        subdomain=cfg["MOCO_SUBDOMAIN"],
        telegram=notifier,
    )
    # Moco does not deliver a `Purchase:create` webhook for purchases
    # created through the API, so an auto-released purchase would never
    # reach `bexio-expense-sync` on its own. Hand it over directly when
    # the Bexio credentials are configured; without them the OCR flow is
    # unchanged and the purchase waits for a human to touch it in Moco.
    bexio_expense = None
    if all(os.environ.get(k) for k in OPTIONAL_ENV_BEXIO_HANDOFF):
        bexio_expense = BexioExpenseSyncService(
            bexio=_build_bexio_api({k: os.environ[k]
                                    for k in OPTIONAL_ENV_BEXIO_HANDOFF}),
            moco=moco,
            subdomain=cfg["MOCO_SUBDOMAIN"],
            telegram=notifier,
            test_tag_filter=_build_test_tag_filter(),
        )
    else:
        logger.info("ocr: Bexio credentials absent — auto-released "
                    "purchases will not be handed to the expense sync")

    service = SupplierInvoiceOcrService(
        moco=moco,
        purchase_client=purchase_client,
        ocr=ocr,
        subdomain=cfg["MOCO_SUBDOMAIN"],
        telegram=notifier,
        project_resolver=project_resolver,
        category_resolver=category_resolver,
        smartme=smartme_service,
        energy_credit_note=energy_credit_note_service,
        bexio_expense=bexio_expense,
    )

    try:
        result = service.process(event, body)
    except AnthropicOcrError as e:
        # 4xx from Anthropic (invalid request, bad PDF, auth) → application
        # error, alert + 200 ok=false so Moco doesn't retry. 5xx (overloaded,
        # transient outage) → 502 so Moco retries; no Telegram to avoid
        # spamming on flapping upstream. status_code=None means the model
        # produced unparseable output — also app error (retry won't help).
        detail = f"ocr_error: {e}"
        if e.status_code is not None and e.status_code >= 500:
            logger.error("anthropic 5xx: %s", e)
            raise HTTPException(502, detail)
        logger.error("anthropic error: %s", e)
        return _app_error(notifier, request, event, body, detail)
    except urlerror.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        logger.error("moco API error: %s %s", e.code, err_body)
        detail = f"moco_error: {e.code} {err_body}"
        if e.code >= 500:
            raise HTTPException(502, detail)
        return _app_error(notifier, request, event, body, detail)
    except urlerror.URLError as e:
        # Moco or signed-URL host unreachable — infrastructure, let Moco retry.
        logger.error("upstream unreachable: %s", e)
        raise HTTPException(502, "upstream_unreachable")
    except Exception as e:
        logger.exception("Exception: %s, body=%s", e, body)
        return _app_error(notifier, request, event, body, f"internal_error: {e}")

    logger.info("ocr sync event=%s source=%s result=%s",
                event, body.get("id"), result)
    return {"ok": True, "event": event, **result}


async def _handle_moco_dispatch_webhook(
    request: Request, *, required_env: list[str], expected_target: str,
    upstream_label: str, build_service, skip_api_updates: bool = False,
    handles_delete: bool = False,
) -> dict[str, Any]:
    """Shared Moco-webhook → external-system dispatch pipeline.

    The webhooks-to-external endpoints (Bexio, CashCtrl, Brevo) differ only
    in (a) the required env vars, (b) the expected `x-moco-target` header,
    (c) which service is constructed (via `build_service(cfg, notifier)`),
    and (d) the error label surfaced on upstream failure. Everything else —
    auth, parse, envelope handling, error mapping, and the Telegram failure
    notification — is shared.

    `skip_api_updates` ignores updates that were made through the Moco API
    rather than by a person. An integration writing labels or payments back
    to Moco would otherwise re-trigger the sync: Bexio refuses the second
    invoice (422 → Telegram), and a purchase update arriving while the first
    sync is still running can create the bill twice.

    `handles_delete` passes `delete` events to the service's
    `sync_deleted(body)`; Moco sends nothing but the id with them.
    """
    cfg = _require_env(required_env)
    raw = await _read_body(request)
    _verify_moco_auth(cfg, request, raw)

    target = request.headers.get("x-moco-target")
    event = request.headers.get("x-moco-event")
    if target != expected_target:
        logger.warning("rejecting: unexpected target=%s expected=%s event=%s",
                       target, expected_target, event)
        raise HTTPException(422, f"unexpected_target: {target}")
    events = ("create", "update") + (("delete",) if handles_delete else ())
    if event not in events:
        logger.warning("rejecting: event_not_handled event=%s target=%s",
                       event, target)
        raise HTTPException(422, f"event_not_handled: {event}")

    parsed = _parse_json(raw)
    # Moco wraps the actual entity in a `body` key for these workflows
    # (matches the n8n "Extract Purchase" code node), but the moco-sync
    # webhook ships the entity at the top level. Support both shapes.
    body = parsed.get("body") if isinstance(parsed.get("body"), dict) else parsed

    if skip_api_updates and event == "update" and _is_api_origin(request):
        logger.info("%s sync: skipped (update via Moco API) target=%s "
                    "source_id=%s", upstream_label, target, body.get("id"))
        return {"ok": True, "event": event, "skipped": "api_origin"}

    notifier = _build_notifier(cfg)
    service = build_service(cfg, notifier)
    try:
        result = (service.sync_deleted(body) if event == "delete"
                  else service.sync(body))
    except urlerror.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        logger.error("%s API error: %s %s", upstream_label, e.code, err_body)
        detail = f"{upstream_label}_error: {e.code} {err_body}"
        if e.code >= 500:
            # Upstream server error — transient infrastructure; let Moco retry.
            raise HTTPException(502, detail)
        return _app_error(notifier, request, event, body, detail)
    except urlerror.URLError as e:
        # Upstream unreachable — infrastructure; let Moco retry (no Telegram
        # ping, or a flapping upstream would spam the chat on every retry).
        logger.error("upstream unreachable: %s", e)
        raise HTTPException(502, "upstream_unreachable")
    except (CashCtrlRejected, CashCtrlLookupFailed) as e:
        # CashCtrl's HTTP 200 with `success: false`, or an organization that
        # isn't set up as expected. Same class as a 4xx.
        logger.error("cashctrl rejected: %s", e)
        return _app_error(notifier, request, event, body,
                          f"cashctrl_error: {e}")
    except Exception as e:
        logger.exception("Exception: %s, Error on request with payload=%s", e, body)
        return _app_error(notifier, request, event, body, f"internal_error: {e}")

    logger.info("%s sync target=%s event=%s source=%s result=%s",
                upstream_label, target, event, body.get("id"), result)
    return {"ok": True, "event": event, **result}


def _require_env(keys: list[str]) -> dict[str, str]:
    cfg = {k: os.environ.get(k, "") for k in keys}
    if not all(cfg.values()):
        missing = [k for k, v in cfg.items() if not v]
        logger.error("missing required env vars: %s", missing)
        raise HTTPException(500, "server_misconfigured")
    return cfg


def _is_api_origin(request: Request) -> bool:
    """The change was made through the Moco API, not by a person."""
    origin = request.headers.get("x-moco-origin") or ""
    return origin.strip().casefold() == "api"


def _build_notifier(cfg: dict[str, str]) -> TelegramNotifier:
    # A deployment that only handles test records says so in every message.
    mode = (os.environ.get("MOCO_TEST_TAG_FILTER") or "").strip().casefold()
    return TelegramNotifier(
        bot_token=cfg["TELEGRAM_BOT_TOKEN"],
        chat_id=cfg["TELEGRAM_CHAT_ID"],
        prefix="[TEST] " if mode == MocoTestTagFilter.ONLY else "",
    )


def _build_test_tag_filter() -> MocoTestTagFilter:
    """Filter from the optional MOCO_TEST_TAG_FILTER; unset means `exclude`."""
    try:
        return MocoTestTagFilter(os.environ.get("MOCO_TEST_TAG_FILTER"))
    except ValueError as e:
        logger.error("invalid MOCO_TEST_TAG_FILTER: %s", e)
        raise HTTPException(500, "server_misconfigured")


def _build_bexio_api(cfg: dict[str, str]) -> BexioAPI:
    """BexioAPI backed by an OAuth token provider (see BexioTokenProvider).

    The token is resolved lazily on the first Bexio call, so a refresh failure
    surfaces inside `service.sync()` and rides the endpoint's 2xx/5xx + Telegram
    error mapping rather than escaping as a bare 500.
    """
    return BexioAPI(token_provider=BexioTokenProvider(
        client_id=cfg["BEXIO_CLIENT_ID"],
        client_secret=cfg["BEXIO_CLIENT_SECRET"],
        kv=KVClient(url=cfg["REDIS_URL"]),
    ))


def _build_cashctrl_expense_sync(
    cfg: dict[str, str], notifier: TelegramNotifier, *, by_api: bool,
) -> CashCtrlExpenseSyncService:
    try:
        private_accounts = json.loads(cfg["CASHCTRL_PRIVATE_ACCOUNT_MAP"])
        if not isinstance(private_accounts, dict):
            raise ValueError("not an object")
    except ValueError as e:
        logger.error("invalid CASHCTRL_PRIVATE_ACCOUNT_MAP: %s", e)
        raise HTTPException(500, "server_misconfigured")
    return CashCtrlExpenseSyncService(
        purchases=MocoPurchaseClient(subdomain=cfg["MOCO_SUBDOMAIN"],
                                     api_key=cfg["MOCO_API_KEY"]),
        private_accounts={str(k): str(v)
                          for k, v in private_accounts.items()},
        **_cashctrl_collaborators(cfg, notifier, "Purchase"), by_api=by_api,
    )


def _build_cashctrl_invoice_sync(
    cfg: dict[str, str], notifier: TelegramNotifier, *, by_api: bool,
) -> CashCtrlInvoiceSyncService:
    raw = os.environ.get("CASHCTRL_EXCLUDED_CUSTOMER_IDS", "")
    try:
        excluded = frozenset(int(i) for i in raw.split(",") if i.strip())
    except ValueError as e:
        logger.error("invalid CASHCTRL_EXCLUDED_CUSTOMER_IDS: %s", e)
        raise HTTPException(500, "server_misconfigured")
    return CashCtrlInvoiceSyncService(
        invoices=MocoInvoiceClient(subdomain=cfg["MOCO_SUBDOMAIN"],
                                   api_key=cfg["MOCO_API_KEY"]),
        excluded_customer_ids=excluded,
        **_cashctrl_collaborators(cfg, notifier, "Invoice"), by_api=by_api,
    )


def _cashctrl_collaborators(cfg: dict[str, str], notifier: TelegramNotifier,
                            record_type: str) -> dict[str, Any]:
    """What both CashCtrl syncs need, see `CashCtrlDocumentSyncService`."""
    try:
        sync_from = date.fromisoformat(cfg["CASHCTRL_SYNC_FROM_DATE"])
        api = CashCtrlAPI(subdomain=cfg["CASHCTRL_SUBDOMAIN"],
                          api_key=cfg["CASHCTRL_API_KEY"])
    except ValueError as e:
        logger.error("invalid CashCtrl configuration: %s", e)
        raise HTTPException(500, "server_misconfigured")
    ids = CashCtrlIdResolver(api, cache=_cashctrl_id_cache.setdefault(
        cfg["CASHCTRL_SUBDOMAIN"], {}))
    moco = MocoClient(subdomain=cfg["MOCO_SUBDOMAIN"],
                      api_key=cfg["MOCO_API_KEY"])
    return {
        "orders": CashCtrlOrderWriter(api=api, ids=ids),
        "persons": CashCtrlPersonService(
            api=api, ids=ids, moco_subdomain=cfg["MOCO_SUBDOMAIN"]),
        "moco": moco,
        "feedback": MocoFeedbackService(
            moco=moco, telegram=notifier, subdomain=cfg["MOCO_SUBDOMAIN"],
            record_type=record_type),
        "cashctrl_url": f"https://{cfg['CASHCTRL_SUBDOMAIN']}.cashctrl.com/",
        "sync_from": sync_from,
        "test_tag_filter": _build_test_tag_filter(),
    }


def _app_error(notifier: TelegramNotifier, request: Request, event: str,
               body: Any, detail: str) -> dict[str, Any]:
    """Handle an application error: a failure a webhook retry cannot fix.

    Such failures (the upstream rejected our request with a 4xx, an unexpected
    internal exception, a source↔target mismatch) used to surface as a non-2xx
    so they'd show in Moco's delivery log — but that also made Moco retry the
    request forever. Now that Telegram carries the visibility, we instead fire
    a best-effort alert and ACK with **HTTP 200** (`ok=false`) so Moco stops
    retrying. Infrastructure failures (upstream unreachable / 5xx) take the
    5xx path instead, since for those a retry can actually succeed.

    Ports the n8n "Error Trigger → Send Error to Telegram" handler.
    """
    source_id = body.get("id") if isinstance(body, dict) else None
    notifier.notify(
        "❌ vercel-functions sync failed\n"
        f"- Endpoint: {request.url.path}\n"
        f"- Event: {event}\n"
        f"- Source ID: {source_id}\n"
        f"- Error: {detail}"
    )
    return {"ok": False, "event": event, "error": detail}


async def _read_body(request: Request) -> bytes:
    raw = await request.body()
    if not raw or len(raw) > MAX_BODY_BYTES:
        raise HTTPException(413, "invalid_content_length")
    return raw


def _verify_moco_auth(cfg: dict[str, str], request: Request, raw: bytes) -> None:
    validator = MocoWebhookValidator(
        secret=cfg["MOCO_WEBHOOK_SECRET"],
        expected_account_url=cfg["MOCO_SUBDOMAIN"],
    )
    if not validator.verify_signature(raw, request.headers.get("x-moco-signature", "")):
        logger.warning("signature mismatch")
        raise HTTPException(401, "invalid_signature")
    if not validator.timestamp_fresh(request.headers.get("x-moco-timestamp", "")):
        logger.warning("timestamp out of window")
        raise HTTPException(401, "timestamp_out_of_window")
    if not validator.account_matches(request.headers.get("x-moco-account-url", "")):
        logger.warning("wrong account")
        raise HTTPException(401, "wrong_account")


def _parse_json(raw: bytes) -> dict:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(400, "invalid_json")
