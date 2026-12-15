"""Product selections (Chance product-URL fix plan, step 3b): the partner create and the gateway page's read/state.

A partner agent hands Pivota a product URL for its signed-in buyer; the buyer chooses the variant on a Pivota page.
The selection's only state is a backend row (db/agent_product_selections.py, migration 325). These routes write and
read it. Nothing here opens a purchase, quotes a price, reads a store or calls a rail: the quote and approve steps
are step 4.

PARTNER CREATE   POST /agent/v2/commerce/product-selections (the gateway's `create_product_selection` tool).
  AUTH    agent key + the buyer's JWT, through the gateway only (utils/purchase_gateway_channel, route
          "product_selections.create"): the same credentials as `POST /agent/v2/commerce/purchases/prepare`.
  BODY    exactly {product_url, merchant_domain, market_country: "US", client_reference, gateway_user_ref,
          suggested_variant_id?}. product_url is the gateway's canonical form, https://<host>/products/<handle>
          (src/selection/productUrl.js); anything else is 400 invalid_request, never re-parsed here.
  REPLAY  looked up FIRST by (agent, buyer, client_reference): the same product answers the current row, whatever the
          gates say today (it opens nothing); another product under the same reference is 409
          idempotency_conflict. A replay never extends or reopens the row.
  GATES   for a new row only, the product-link lane's own, in prepare's order: the lane is on for this agent
          (`_link_prepare_enabled`) and the agent has merchant scope; US/USD; not a WooCommerce seller; the rail router
          answers the lane's rail; the store is purchasable, not disabled and Tier B cart-link eligible
          (`_eligible_link_store`). A lane that is off is the dark 404; a store refusal is its named reason.
  ANSWER  201 created | 200 replayed: {selection_id, status, phase, version, expires_at, merchant_domain,
          product_url, suggested_variant_id, purchase_id}. `status` is what the partner shows: awaiting_buyer
          (choosing, verified, review_required), starting, started, closed. No buyer data, no picks.

GATEWAY READ/STATE   /agent/internal/commerce/product-selections (the buyer's page, server to server).
  AUTH    `X-Internal-Key` = AGENPAS_INTERNAL_SELECTION_KEY: >= 32 characters, and not the AgenPas read or consent
          key (a key that is also another router's is no separate key). Missing, short or shared on the server: 503.
          Missing or wrong in the request: 401. Compared in constant time, as bytes.
  SCOPE   `X-Agenpas-Agent-Id`, the agent id the gateway verified on the signed selection link. Every read and write
          is scoped by (agent id, selection id) in SQL: another agent's selection and none are the same 404.
  GET  /{selection_id}         the row for the page: the partner fields plus data, offer_expires_at, the approval and
                               gateway_user_ref (the page needs it to mint the AgenPas link). Never the owner hash or
                               the open key.
  POST /{selection_id}/state   exactly {version, action, data?} (<= 64 KiB):
                               "draft": save the buyer's picks or the page's snapshot (choosing or verified ->
                               choosing: any change invalidates a quote); "cancel": choosing, verified or
                               review_required -> closed. 200 the row | 409 selection_stale (lost the compare-and-set,
                               or the phase does not take that action: re-read) | 400 invalid_selection_state | 404.

DIAL   AGENT_PRODUCT_SELECTION_ENABLED, default off, read when the app is built (`mount`): off, neither router is
       registered, so every path answers as one that does not exist. Also read per request: turned off without a
       restart, every route answers the unknown-route 404 before anything else. The table (migration 325) is
       hand-applied; the dial must not be turned on before it.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
from typing import Any, Dict, Mapping, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

import db.agent_product_selections as selections
import routes.agent_commerce_reap as reap_routes
import routes.agent_commerce_woo_cart as woo_cart
import services.reap_agentic_purchase as reap_svc
from routes import agent_commerce_purchases as purchases_door
from routes.agent_auth import AgentContext, get_agent_context, has_no_merchant_scope
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services.payment_orchestration import a2a_markets
from services.payment_orchestration import router as rail_router
from utils import purchase_gateway_channel as gateway_channel

logger = logging.getLogger(__name__)

ENABLED_ENV = "AGENT_PRODUCT_SELECTION_ENABLED"
INTERNAL_KEY_ENV = "AGENPAS_INTERNAL_SELECTION_KEY"
#: The other internal routers' keys. The selection key must differ from each.
_OTHER_INTERNAL_KEY_ENVS = ("AGENPAS_INTERNAL_READ_KEY", "AGENPAS_INTERNAL_CONSENT_KEY")
INTERNAL_KEY_MIN_LENGTH = 32
#: The buyer's picker session (Peng, 2026-12-15: 24 hours). The row expires with it.
SELECTION_LIFETIME_SECONDS = 24 * 3600
_CREATE_BODY_MAX_BYTES = 4 * 1024
_STATE_BODY_MAX_BYTES = selections.MAX_DATA_BYTES + 1024
_TRUTHY = frozenset({"1", "true", "on", "yes"})

_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_SELECTION_ID_RE = re.compile(r"^sel_[0-9a-f]{24}\Z")
_CREATE_KEYS = frozenset({"product_url", "merchant_domain", "market_country", "client_reference",
                          "gateway_user_ref", "suggested_variant_id"})
_CREATE_REQUIRED = _CREATE_KEYS - {"suggested_variant_id"}
_STATE_KEYS = frozenset({"version", "action", "data"})

_PARTNER_STATUS = {
    "choosing": "awaiting_buyer", "verified": "awaiting_buyer", "review_required": "awaiting_buyer",
    "starting": "starting", "started": "started", "closed": "closed",
}
#: action -> (to_phase, from_phases). Quote and approve are step 4 and are not actions here.
_ACTIONS = {
    "draft": ("choosing", ("choosing", "verified")),
    "cancel": ("closed", ("choosing", "verified", "review_required")),
}

_GATEWAY_ROUTE = "product_selections.create"


def is_enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


def _now() -> int:
    return int(time.time())


def _enabled() -> None:
    # Off: exactly what FastAPI answers for a path it does not have.
    if not is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _configured_internal_key() -> Optional[str]:
    expected = str(os.getenv(INTERNAL_KEY_ENV) or "").strip()
    if len(expected) < INTERNAL_KEY_MIN_LENGTH:
        return None
    for other in _OTHER_INTERNAL_KEY_ENVS:
        if hmac.compare_digest(expected.encode("utf-8"), str(os.getenv(other) or "").strip().encode("utf-8")):
            return None
    return expected


def _require_internal_key(x_internal_key: Optional[str] = Header(None, alias="X-Internal-Key")) -> None:
    expected = _configured_internal_key()
    if expected is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"error": "internal_key_not_configured"})
    provided = str(x_internal_key or "").strip()
    # Bytes: Starlette decodes headers latin-1, and compare_digest on str raises on non-ASCII.
    if not provided or not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail={"error": "unauthorized"})


# Guards on the ROUTERS, so a route added later inherits them. The dial runs first.
partner_router = APIRouter(
    prefix="/agent/v2/commerce/product-selections",
    tags=["agent-product-selections"],
    dependencies=[Depends(_enabled)],
)
internal_router = APIRouter(
    prefix="/agent/internal/commerce/product-selections",
    tags=["agent-internal-product-selections"],
    dependencies=[Depends(_enabled), Depends(_require_internal_key)],
)


def mount(app: Any) -> bool:
    """Register both routers on `app` only while the dial is on (read now, at build)."""
    if not is_enabled():
        return False
    app.include_router(partner_router)
    app.include_router(internal_router)
    return True


def _error(status_code: int, error: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": error}, headers={"Cache-Control": "no-store"})


def _partner_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "selection_id": row["selection_id"],
        "status": _PARTNER_STATUS[row["phase"]],
        "phase": row["phase"],
        "version": row["version"],
        "expires_at": row["expires_at"],
        "merchant_domain": row["merchant_domain"],
        "product_url": row["product_url"],
        "suggested_variant_id": row["suggested_variant_id"],
        "purchase_id": row["purchase_id"],
    }


def _page_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    approval = None
    if row.get("approved_at") is not None:
        approval = {"variant_id": row["approved_variant_id"], "unit_minor": row["approved_unit_minor"],
                    "display_hash": row["display_hash"], "approved_at": row["approved_at"]}
    return {
        **_partner_view(row),
        "agent_id": row["agent_id"],
        "gateway_user_ref": row["gateway_user_ref"],
        "data": row["data"],
        "offer_expires_at": row["offer_expires_at"],
        "approval": approval,
    }


def _ok(view: Dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=view, headers={"Cache-Control": "no-store"})


async def _json_body(request: Request, max_bytes: int) -> Optional[Dict[str, Any]]:
    raw = await request.body()
    if len(raw) > max_bytes:
        return None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _create_fields(body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if body is None or not (_CREATE_REQUIRED <= set(body) <= _CREATE_KEYS):
        return None
    if body["market_country"] != "US" or not all(type(body[k]) is str for k in _CREATE_REQUIRED):
        return None
    variant = body.get("suggested_variant_id")
    if variant is not None and type(variant) is not str:
        return None
    host = body["merchant_domain"].lower()
    return {
        "product_url": body["product_url"], "merchant_domain": host, "client_reference": body["client_reference"],
        "gateway_user_ref": body["gateway_user_ref"], "suggested_variant_id": variant,
    }


async def _store_gates(context: AgentContext, host: str) -> Optional[JSONResponse]:
    """The product-link lane's store-level gates, in prepare's order. None: passed."""
    agent_id = str(context.agent_id)
    market, currency = "US", a2a_markets.currency_for("US")
    if not purchases_door._link_market_enabled(market, currency):
        return _error(404, "not_available")
    domain = reap_routes._merchant_domain_key(host)
    if woo_cart.is_woo_merchant(domain):
        return _error(404, "not_available")
    link_rail = purchases_door._link_rail()
    route_facts = dict(
        agent_id=agent_id, merchant_domain=domain, market_country=market, item_source="cart_link",
        currency=currency, has_offer_code=False,
        worker_alive=await purchases_door._a2a_worker_alive(agent_id=agent_id, preferred=link_rail),
    )
    choice = rail_router.choose_rail(
        **route_facts, preferred=link_rail,
        agent_may_run=await purchases_door._a2a_agent_may_run(route_facts, merchant_host=host, preferred=link_rail),
    )
    if choice.rail != link_rail:
        return _error(404, "not_available")
    await purchases_door._eligible_link_store(host, domain, market)
    return None


@partner_router.post("", dependencies=[Depends(gateway_channel.require_gateway_channel(
    _GATEWAY_ROUTE, agent_context=Depends(get_agent_context)))])
async def create_product_selection(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    agent_id = str(context.agent_id)
    try:
        owner = await purchases_door._owner_hash(agent_user, agent_id)
        fields = _create_fields(await _json_body(request, _CREATE_BODY_MAX_BYTES))
        if fields is None:
            return _error(400, "invalid_request")
        scope = dict(agent_id=agent_id, agent_user_ref_hash=owner, client_reference=fields["client_reference"])
        existing = await selections.read_for_owner(**scope)
        if existing is not None:
            if existing["product_url"] != fields["product_url"]:
                return _error(409, "idempotency_conflict")
            return _ok(_partner_view(existing))

        if not purchases_door._link_prepare_enabled(agent_id) or has_no_merchant_scope(context):
            return _error(404, "not_available")
        refused = await _store_gates(context, fields["merchant_domain"])
        if refused is not None:
            return refused
        now = _now()
        opened = await selections.open_or_get(
            **scope, gateway_user_ref=fields["gateway_user_ref"], merchant_domain=fields["merchant_domain"],
            product_url=fields["product_url"], suggested_variant_id=fields["suggested_variant_id"],
            now=now, expires_at=now + SELECTION_LIFETIME_SECONDS,
        )
        if opened is None:
            return _error(400, "invalid_request")
        kind, row = opened
        if kind == "conflict":
            return _error(409, "idempotency_conflict")
        return _ok(_partner_view(row), 201 if kind == "created" else 200)
    except reap_svc.PurchaseRefused as exc:
        if exc.reason == "not_available_on_this_rail":
            return _error(404, "not_available")
        return reap_routes._refused(exc)
    except Exception as exc:  # Driver errors may carry bind values: never log the raw error.
        logger.warning("product_selections: create failed error_type=%s", type(exc).__name__)
        return _error(503, "selection_unavailable")


def _scoped(selection_id: str, agent_id: Optional[str]) -> Optional[tuple]:
    agent = str(agent_id or "")
    if not _SELECTION_ID_RE.fullmatch(selection_id) or not _AGENT_ID_RE.fullmatch(agent):
        return None
    return selection_id, agent


@internal_router.get("/{selection_id}")
async def read_product_selection(
    selection_id: str,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(selection_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "selection_not_found")
    try:
        row = await selections.read(selection_id=scoped[0], agent_id=scoped[1])
    except Exception as exc:
        logger.warning("product_selections: read failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    if row is None:
        return _error(404, "selection_not_found")
    return _ok(_page_view(row))


@internal_router.post("/{selection_id}/state")
async def update_product_selection(
    selection_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(selection_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "selection_not_found")
    body = await _json_body(request, _STATE_BODY_MAX_BYTES)
    if (body is None or not ({"version", "action"} <= set(body) <= _STATE_KEYS)
            or type(body["version"]) is not int or body["action"] not in _ACTIONS
            or (body["action"] == "cancel" and "data" in body)
            or (body["action"] == "draft" and not isinstance(body.get("data"), dict))):
        return _error(400, "invalid_selection_state")
    to_phase, from_phases = _ACTIONS[body["action"]]
    changes: Dict[str, Any] = {}
    if body["action"] == "draft":
        try:
            selections.encode_data(body["data"])
        except ValueError:
            return _error(400, "invalid_selection_state")
        # A changed pick invalidates any quote the page held.
        changes = {"data": body["data"], "offer_expires_at": None}
    try:
        current = await selections.read(selection_id=scoped[0], agent_id=scoped[1])
        if current is None:
            return _error(404, "selection_not_found")
        row = await selections.advance(
            selection_id=scoped[0], agent_id=scoped[1], expected_version=body["version"],
            to_phase=to_phase, from_phases=from_phases, now=_now(), **changes,
        )
    except Exception as exc:
        logger.warning("product_selections: state write failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    if row is None:
        return _error(409, "selection_stale")
    return _ok(_page_view(row))
