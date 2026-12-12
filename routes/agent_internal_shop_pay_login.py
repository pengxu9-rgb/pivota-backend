"""The Shop Pay rail's sign-in, server to server for the AgenPas gateway (ADR-036 D4, PR 3 of S1).

`POST /agent/internal/commerce/purchases/{purchase_id}/shop-pay/login`: start the buyer's Shop sign-in.

  SCOPE  `X-Agenpas-Agent-Id`, as on the purchase read: the purchase (its `pp_` id or its `sp_` id) is looked up by
         (agent id, purchase id) in SQL; another agent's purchase and no purchase are the same 404.
  RULES  a Shop Pay purchase waiting for its sign-in (`awaiting_shop_login`) with no token on it, else 409
         {"error": "login_closed"}; the buyer's consent for the step `wallet_sign_in` (purchase_consent.snapshot +
         satisfied, the same read as the card choice), a failed read 503, none 409 {"error": "consent_required"}.
  ANSWER 200 {"authorize_url", "binding", "expires_at"}, `Cache-Control: no-store`. The page opens `authorize_url`
         (always https://accounts.shop.app). `binding` is a nonce the gateway keeps FOR THE BROWSER THAT ASKED (its
         own choice how: a `__Host-` cookie in the design, decision D7) and sends back with the callback. Nothing is
         written.

`POST /agent/internal/commerce/shop-pay/login/callback`: what Shop sent back to the redirect URI.

  BODY   {"state", "binding", "code"} or {"state", "binding", "error"}: exactly those keys, at most 8 KB.
  SCOPE  the purchase and the agent come from the SIGNED state, not from a header: the callback page may be a popup
         that holds no link. The binding must be the one minted with that state.
  ANSWER 200 {"purchase_id": <the purchase's pp_ id>, "signed_in": true} once the buyer-linked token is sealed on the
         row; else {"error": <code>} with the status in shop_pay_login.REFUSAL_STATUS. The gateway shows words for
         the code; it never sees a token.

BOTH: `X-Internal-Key` must equal SHOP_PAY_LOGIN_INTERNAL_KEY, a key DEDICATED to these two routes (never the read,
consent or introspect key); missing on the server or shorter than 32 characters is 503, never open; missing or wrong
in the request is 401. The dial SHOP_PAY_LOGIN_ENABLED, default off, is read WHEN THE APP IS BUILT (`mount`): off, the
routes are not registered at all. It is read again on every request (off: the unknown-route 404). On, with the
configuration incomplete (shop_pay_login.config / its key ring): 503 {"error": "login_unavailable"}.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

import db.agent_purchase_ledger as purchases
from routes import agent_commerce_purchases as public
from routes import agent_internal_commerce_purchases as internal
from services.payment_orchestration import purchase_consent
from services.payment_orchestration import shop_pay_login as login

logger = logging.getLogger(__name__)

INTERNAL_KEY_ENV = "SHOP_PAY_LOGIN_INTERNAL_KEY"
INTERNAL_KEY_MIN_LENGTH = 32
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_CALLBACK_BODY_MAX_BYTES = 8 * 1024
_CALLBACK_KEYS = (frozenset({"state", "binding", "code"}), frozenset({"state", "binding", "error"}))
RAIL = "shop_pay"


def _enabled() -> None:
    # Off: exactly what FastAPI answers for a path it does not have.
    if not login.login_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _require_key(x_internal_key: Optional[str] = Header(None, alias="X-Internal-Key")) -> None:
    expected = str(os.getenv(INTERNAL_KEY_ENV) or "").strip()
    if len(expected) < INTERNAL_KEY_MIN_LENGTH:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"error": "internal_key_not_configured"})
    provided = str(x_internal_key or "").strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail={"error": "unauthorized"})


# The guards are on the ROUTER, so a route added here later inherits them. The dial runs first.
router = APIRouter(
    prefix="/agent/internal/commerce",
    tags=["agent-internal-shop-pay-login"],
    dependencies=[Depends(_enabled), Depends(_require_key)],
)


def mount(app: Any) -> bool:
    """Register both routes only while the dial is on (read now, at build)."""
    if not login.login_enabled():
        return False
    app.include_router(router)
    return True


def _refusal(code: str) -> JSONResponse:
    answer = JSONResponse(status_code=login.REFUSAL_STATUS.get(code, 409), content={"error": code})
    answer.headers["Cache-Control"] = "no-store"
    return answer


def _unavailable() -> JSONResponse:
    return _refusal("login_unavailable")


@router.post("/purchases/{purchase_id}/shop-pay/login")
async def start_shop_login(
    purchase_id: str,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref  # ignored for scoping, as on the read; never logged
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _refusal("purchase_not_found")
    if not login.ready():
        return _unavailable()
    try:
        parent = await internal._parent_for_agent(purchase_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("shop_pay_login_route: parent read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    owner = str((parent or {}).get("agent_user_ref_hash") or "")
    if parent is None or not owner:
        return _refusal("purchase_not_found")
    if parent.get("rail") != RAIL:
        return _refusal("login_closed")
    rail_id = str(parent["rail_purchase_id"])
    consents = await purchase_consent.snapshot(agent_id, [(RAIL, rail_id)])
    if consents is purchase_consent.FAILED:
        return _unavailable()
    if not purchase_consent.satisfied(consents, RAIL, rail_id, login.CONSENT_STEP):
        return _refusal("consent_required")
    try:
        started = await login.begin(rail_id, agent_id, owner)
    except login.LoginRefused as refused:
        return _refusal(refused.code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("shop_pay_login_route: start failed error_type=%s", type(exc).__name__)
        return _unavailable()
    answer = JSONResponse(status_code=200, content={
        "authorize_url": started.authorize_url,
        "binding": started.binding,
        "expires_at": started.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    answer.headers["Cache-Control"] = "no-store"
    return answer


def _callback_body(raw: bytes) -> Optional[Dict[str, Any]]:
    """The exact body shape, or None. Never echoes what was sent."""
    if len(raw) > _CALLBACK_BODY_MAX_BYTES:
        return None
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or frozenset(body) not in _CALLBACK_KEYS:
        return None
    if not all(isinstance(value, str) for value in body.values()):
        return None
    return body


async def _owner_for(rail_id: str, agent_id: str) -> Optional[str]:
    parent = await purchases.get_by_rail_id_for_agent(RAIL, rail_id, agent_id)
    return str((parent or {}).get("agent_user_ref_hash") or "") or None


@router.post("/shop-pay/login/callback")
async def finish_shop_login(request: Request):
    if not purchases.is_enabled() or not login.ready():
        return _unavailable()
    body = _callback_body(await request.body())
    if body is None:
        return _refusal("login_invalid")
    try:
        done = await login.finish(state=body["state"], binding=body["binding"], code=body.get("code"),
                                  error=body.get("error"), owner_for=_owner_for)
        parent = await purchases.get_by_rail_id_for_agent(RAIL, done.purchase_id, done.agent_id)
    except login.LoginRefused as refused:
        return _refusal(refused.code)
    except Exception as exc:  # noqa: BLE001 - a ledger or cipher fault: nothing to show but "try again"
        logger.warning("shop_pay_login_route: callback failed error_type=%s", type(exc).__name__)
        return _unavailable()
    answer = JSONResponse(status_code=200, content={
        "purchase_id": str((parent or {}).get("id") or done.purchase_id), "signed_in": True})
    answer.headers["Cache-Control"] = "no-store"
    return answer
