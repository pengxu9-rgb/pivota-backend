"""The Shop Pay rail's review and Pay tap, server to server for the AgenPas gateway (ADR-036, S1 PR 4b).

The buyer's page, step 5 and step 6 of the design: what the store will charge, where it ships, which Shop Pay
instrument pays; then one "Pay $X" tap. Both are on OUR page; neither hands an agent a URL.

`GET /agent/internal/commerce/purchases/{purchase_id}/shop-pay/review`

  SCOPE  `X-Agenpas-Agent-Id`, as on the purchase read and the sign-in start: the purchase (its `pp_` or `sp_` id) is
         looked up by (agent id, purchase id) in SQL; another agent's purchase and no purchase are the same 404.
  RULES  a Shop Pay purchase in `awaiting_pay` whose buyer-linked token still opens, else 409 {"error": "review_closed"}.
         ONE live `get_checkout` with that token (shop_pay_complete): unreadable 503 {"error": "review_unavailable"};
         the checkout no longer payable or not the recorded one 409 {"error": "checkout_changed"}.
  ANSWER 200, `Cache-Control: no-store`: the store's money as the store gave it (`total_minor`, `subtotal_minor`,
         `shipping_minor`, `tax_minor`, `currency`), the item from our row, `ship_to` (the wallet's address READ
         THROUGH: never stored, never logged), `pay_with` (the instrument's label), `checkout_fingerprint` and
         `terms_version` (both to be echoed by the tap), and `pay_by` (the tap's deadline).
  THE TOKEN: this read uses the buyer-linked token, in the backend, for the buyer's own page (ADR-036 D4: the token
         never leaves the backend; the worker, the sender and this read are its only users).

`POST /agent/internal/commerce/purchases/{purchase_id}/shop-pay/pay`

  BODY   exactly {"total_minor", "currency", "instrument_label", "checkout_fingerprint", "terms_version"}, at most 2 KB:
         what the page showed when the buyer tapped. `terms_version` must be the current AgenPas terms version.
  WRITE  db/shop_pay_rail_ledger.record_pay_confirm, owner-scoped, while `awaiting_pay` with no journal stamp. A
         second tap replaces the first (the buyer confirms again after "the store updated the total"). No store call:
         the sender re-reads the checkout and sends nothing unless it still matches this tap exactly.
  ANSWER 202 {"purchase_id": <pp_ id>, "accepted": true}; 409 {"error": "pay_closed"} when the purchase no longer
         waits for the tap; 400 {"error": "pay_invalid"} for any other body.

BOTH: `X-Internal-Key` must equal SHOP_PAY_CHECKOUT_INTERNAL_KEY, a key DEDICATED to these two routes; missing on the
server or shorter than 32 characters is 503, never open; missing or wrong in the request is 401. The dial
SHOP_PAY_CHECKOUT_ROUTES_ENABLED, default off, is read when the app is built (`mount`: off, the routes do not exist)
and again on every request (off: the unknown-route 404).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

import db.agent_purchase_ledger as purchases
import db.shop_pay_rail_ledger as ledger
from routes import agent_commerce_purchases as public
from routes import agent_internal_commerce_purchases as internal
from services.payment_orchestration import purchase_consent
from services.payment_orchestration import shop_pay_complete as store
from services.payment_orchestration import shop_pay_login

logger = logging.getLogger(__name__)

ROUTES_ENABLED_ENV = "SHOP_PAY_CHECKOUT_ROUTES_ENABLED"
INTERNAL_KEY_ENV = "SHOP_PAY_CHECKOUT_INTERNAL_KEY"
INTERNAL_KEY_MIN_LENGTH = 32
RAIL = "shop_pay"
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_PAY_BODY_MAX_BYTES = 2 * 1024
_PAY_KEYS = frozenset({"total_minor", "currency", "instrument_label", "checkout_fingerprint", "terms_version"})
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def routes_enabled() -> bool:
    return (os.getenv(ROUTES_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _enabled() -> None:
    if not routes_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _require_key(x_internal_key: Optional[str] = Header(None, alias="X-Internal-Key")) -> None:
    expected = str(os.getenv(INTERNAL_KEY_ENV) or "").strip()
    if len(expected) < INTERNAL_KEY_MIN_LENGTH:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"error": "internal_key_not_configured"})
    provided = str(x_internal_key or "").strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail={"error": "unauthorized"})


router = APIRouter(
    prefix="/agent/internal/commerce",
    tags=["agent-internal-shop-pay-checkout"],
    dependencies=[Depends(_enabled), Depends(_require_key)],
)


def mount(app: Any) -> bool:
    if not routes_enabled():
        return False
    app.include_router(router)
    return True


def _answer(status_code: int, content: Dict[str, Any]) -> JSONResponse:
    answer = JSONResponse(status_code=status_code, content=content)
    answer.headers["Cache-Control"] = "no-store"
    return answer


_STATUS = {"purchase_not_found": 404, "review_closed": 409, "checkout_changed": 409, "pay_closed": 409,
           "pay_invalid": 400, "review_unavailable": 503, "agent_id_required": 400}


def _refusal(code: str) -> JSONResponse:
    return _answer(_STATUS[code], {"error": code})


async def _purchase(purchase_id: str, agent_id: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, Any]],
                                                                         Optional[Dict[str, Any]]]:
    """(refusal, parent, rail row). The rail row is read unscoped (it carries the sealed token) and then held to the
    parent's agent and owner: a row that is not theirs is the same 404."""
    agent = str(agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent):
        return "agent_id_required", None, None
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return "purchase_not_found", None, None
    try:
        parent = await internal._parent_for_agent(purchase_id, agent)
        if parent is None or parent.get("rail") != RAIL:
            return "purchase_not_found", None, None
        row = await ledger.get_purchase_internal(str(parent["rail_purchase_id"]))
    except Exception as exc:  # noqa: BLE001 - a ledger fault is "say nothing, retry", never a 500
        logger.warning("shop_pay_checkout_route: purchase read failed error_type=%s", type(exc).__name__)
        return "review_unavailable", None, None
    owner = str(parent.get("agent_user_ref_hash") or "")
    if row is None or not owner or row.get("agent_id") != agent or row.get("agent_user_ref_hash") != owner:
        return "purchase_not_found", None, None
    return None, parent, row


def _iso(value: Any) -> Optional[str]:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(value, "strftime") else None


@router.get("/purchases/{purchase_id}/shop-pay/review")
async def shop_pay_review(
    purchase_id: str,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref  # ignored for scoping, as on the read; never logged
    refusal, parent, row = await _purchase(purchase_id, x_agenpas_agent_id)
    if refusal:
        return _refusal(refusal)
    assert parent is not None and row is not None
    cfg = purchase_consent.config()
    if cfg is None:
        return _refusal("review_unavailable")
    if row.get("state") != "awaiting_pay" or row.get("complete_started_at") is not None:
        return _refusal("review_closed")
    token = shop_pay_login.open_buyer_token(row)
    if token is None:
        return _refusal("review_closed")
    try:
        view = store.read_checkout(await store.get_checkout(row, bearer=token), row=row)
    except store.StoreCallError as err:
        logger.warning("shop_pay_checkout_route: review read failed purchase=%s reason=%s", row["id"], err.reason)
        return _refusal("review_unavailable")
    except Exception as exc:  # noqa: BLE001
        logger.warning("shop_pay_checkout_route: review read raised purchase=%s error_type=%s", row["id"],
                       type(exc).__name__)
        return _refusal("review_unavailable")
    if view.checkout_id != row.get("store_checkout_id") or store.payable_refusal(view, row) is not None:
        return _refusal("checkout_changed")
    assert view.instrument is not None and view.destination is not None
    pay_by = row.get("buyer_action_expires_at")
    if view.promotion and view.promotion.expires and pay_by:
        pay_by = min(pay_by, datetime.fromtimestamp(view.promotion.expires, tz=timezone.utc))
    return _answer(200, {
        "purchase_id": str(parent.get("id") or row["id"]),
        "store_domain": row["merchant_domain"],
        "item": {"name": row.get("product_name"), "variant": row.get("variant_title"),
                 "quantity": row.get("quantity")},
        "currency": view.currency,
        "total_minor": view.total_minor,
        "subtotal_minor": view.subtotal_minor,
        "shipping_minor": view.shipping_minor,
        "tax_minor": view.tax_minor,
        **({"promotion_breakdown": view.promotion.breakdown}
           if view.promotion and view.promotion.breakdown else {}),
        "ship_to": dict(view.destination),
        "pay_with": view.instrument.label,
        "checkout_fingerprint": store.fingerprint(view),
        "terms_version": cfg.terms_version,
        "pay_by": _iso(pay_by),
    })


def _pay_body(raw: bytes) -> Optional[Dict[str, Any]]:
    """The exact tap, or None. Never echoes what was sent."""
    if len(raw) > _PAY_BODY_MAX_BYTES:
        return None
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or frozenset(body) != _PAY_KEYS:
        return None
    if type(body["total_minor"]) is not int or not all(
            isinstance(body[k], str) for k in _PAY_KEYS - {"total_minor"}):
        return None
    return body


@router.post("/purchases/{purchase_id}/shop-pay/pay")
async def shop_pay_tap(
    purchase_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref
    body = _pay_body(await request.body())
    refusal, parent, row = await _purchase(purchase_id, x_agenpas_agent_id)
    if refusal:
        return _refusal(refusal)
    assert parent is not None and row is not None
    if body is None:
        return _refusal("pay_invalid")
    cfg = purchase_consent.config()
    if cfg is None:
        return _refusal("review_unavailable")
    if body["terms_version"] != cfg.terms_version:
        return _refusal("pay_invalid")
    try:
        written = await ledger.record_pay_confirm(
            row["id"], row["agent_id"], row["agent_user_ref_hash"], total_minor=body["total_minor"],
            currency=body["currency"], instrument_label=body["instrument_label"],
            checkout_fingerprint=body["checkout_fingerprint"], terms_version=body["terms_version"])
    except ValueError:
        return _refusal("pay_invalid")
    except Exception as exc:  # noqa: BLE001
        logger.warning("shop_pay_checkout_route: tap write failed purchase=%s error_type=%s", row["id"],
                       type(exc).__name__)
        return _refusal("review_unavailable")
    if written is None:
        return _refusal("pay_closed")
    return _answer(202, {"purchase_id": str(parent.get("id") or row["id"]), "accepted": True})
