"""Product selections (Chance product-URL fix plan, step 3b): the partner create and the gateway page's read/state.

A partner agent hands Pivota a product URL for its signed-in buyer; the buyer chooses the variant on a Pivota page.
The selection's only state is a backend row (db/agent_product_selections.py, migration 325). These routes write and
read it, price the buyer's pick, and open the purchase when the buyer approves, through the partner create's own code
(routes/agent_commerce_purchases.py `_prepare_link_selection` and `_create_attempt`): never a second copy of a gate.

PARTNER CREATE   POST /agent/v2/commerce/product-selections (the gateway's `create_product_selection` tool).
  AUTH    agent key + the buyer's JWT, through the gateway only (utils/purchase_gateway_channel, route
          "product_selections.create"): the same credentials as `POST /agent/v2/commerce/purchases/prepare`.
  BODY    exactly {product_url, merchant_domain, market_country: "US", client_reference, gateway_user_ref,
          suggested_variant_id?, chosen_in_chat?}. product_url is the gateway's canonical form, https://<host>/products/<handle>
          (src/selection/productUrl.js); anything else is 400 invalid_request, never re-parsed here.
  REPLAY  looked up FIRST by (agent, buyer, client_reference): the same product answers the current row, whatever the
          gates say today (it opens nothing); another product under the same reference is 409
          idempotency_conflict. A replay never extends or reopens the row. With AGENT_SELECTION_CHAT_CHOICE_ENABLED on
          (services/product_selection_chat.py), `chosen_in_chat: true` beside another suggested_variant_id than the row's
          moves a row the buyer has not approved to that option (-> choosing, the picks and quote dropped); the same one
          again changes nothing. Without the field the id is only the shared link's own, and never moves a row.
  GATES   for a new row only, the product-link lane's own, in prepare's order: the lane is on for this agent
          (`_link_prepare_enabled`) and the agent has merchant scope; not a WooCommerce seller; THE MARKET (below);
          US/USD switched on; the rail router answers the lane's rail; the store is purchasable, not disabled and Tier
          B cart-link eligible (`_eligible_link_store`). A lane that is off is the dark 404; a store refusal is its
          named reason.
  MARKET  the US only, as before. A well-formed two-letter market the A2A rail does not serve (not in
          `A2A_RAIL_MARKETS`) is 400 `market_not_supported` (a2a_markets.market_not_supported_refusal, field
          `market_country`), in prepare's place: after the agent and lane dark gates above, before the store, seller
          and rail gates. It reads only the request and that setting. Anything else that is not exactly "US" (a served
          market other than the US, "us", a padded or malformed value) is 400 invalid_request, as before. Such a
          request never replays a reference's row: the row is always the US.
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
                               "draft": save the buyer's picks or the page's snapshot (choosing, verified or
                               review_required -> choosing: any change invalidates a quote); "cancel": choosing,
                               verified or review_required -> closed. 200 the row | 409 selection_stale (lost the compare-and-set,
                               or the phase does not take that action: re-read) | 400 invalid_selection_state | 404.
  POST /{selection_id}/quote        {version, variant_id, door_read?}: the partner preview's checks and price for that
                                    pick; the quote is recorded (-> verified, 15 min UI bound) and answered, or a named
                                    refusal.
  POST /{selection_id}/eligibility  {variant_ids: [<= 100], door_reads?: {<variant_id>: <door_read>}} (<= 64 KiB):
                                    which picks the page may offer: the ones the catalog would price now, or on the
                                    live path (LIVE PICKS) all but the ones the store's own door read rules out. A
                                    hint: the quote decides. Writes nothing.
  POST /{selection_id}/approve      {version, variant_id, unit_minor, display_hash, consent_version, door_read?}: verified ->
                                    starting (CAS) -> the partner create's attempt under the stored agent, owner hash
                                    and open key -> started (202 + purchase) | review_required (named refusal) |
                                    starting kept (outcome unknown: the retry replays the same key). The item approval
                                    is recorded on the row (variant, unit price, display hash, time); the AgenPas page's
                                    terms consents stay in agent_purchase_consents.

DOOR READ  (Peng 12-16: the picker proves a pick by the store's live answer.) A mirrored product's variant is sold only
       when something proves it (routes/agent_commerce_reap.py `_load_cart_link_item`): the seed's stored storefront
       proof, at most 7 days old, or the store's own UCP door read moments ago (services/a2a_door_live_proof.py, proof
       `door_live`). The page's server reads the door (PIVOTA-Agent src/services/startPurchaseDoorRead.js) just before
       eligibility, quote and approve and sends what the store said: `door_read`, or `door_reads` per variant. It is
       USED only while A2A_DOOR_LIVE_PROOF_ENABLED is on. Off, it is accepted and ignored (a field that is not an
       object is still 400 invalid_selection_state, on or off), and every route otherwise answers as before. It
       is ADMITTED by this router's own authentication, the internal selection key no agent holds, in place of the
       partner create's gateway identity. The rule is the create's, unchanged: the read must be this host, the US, this
       variant, under 5 minutes old, found, available, this product's handle and USD, or the pick is refused; a store
       price other than the offer's refuses (row_price_stale) unless A2A_DOOR_LIVE_QUOTE_ENABLED takes it as the
       price, which the quote then answers. Not in the approval or the open key: a retry with a newer read is the same
       purchase.

LIVE PICKS  With AGENPAZ_KNOWN_ITEM_LIVE_ENTRY (and its AGENPAZ_LIVE_ANY_ITEM_ANY_MARKET) on, the quote and approve of
       an AgenPaz agent, at a store that is not one of our installed ones, are priced and proven by the store's live
       read and not by our catalog. Eligibility then asks the same admission (`_live_picks`) and does not ask the
       catalog: a variant the catalog does not name, or holds no proof for, is not refused here, because the quote can
       sell it. It reads no store itself, so what only the live read or the rail can tell (a back-order, a stopped
       worker, a price above the limit where no door read came) is still the quote's to refuse.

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
import services.purchase_request_fingerprint as request_fingerprint
import services.reap_agentic_purchase as reap_svc
from routes import agent_commerce_purchases as purchases_door
from routes.agent_auth import AgentContext, get_agent_context, has_no_merchant_scope
from services import agent_rollout
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services import a2a_door_live_proof as door_live_proof
from services import product_selection_chat as selection_chat
from services.payment_orchestration import a2a_markets
from services.payment_orchestration import purchase_access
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
#: An eligibility body may carry a door read per variant (each well under 512 bytes; at most 100).
_ELIGIBILITY_BODY_MAX_BYTES = 64 * 1024
_STATE_BODY_MAX_BYTES = selections.MAX_DATA_BYTES + 1024
_TRUTHY = frozenset({"1", "true", "on", "yes"})

# ONE agent-id rule, the ledger's (ids are minted `agent_<hex>`): an id the ledger would refuse is refused at the door.
_AGENT_ID_RE = selections.AGENT_ID_RE
_SELECTION_ID_RE = re.compile(r"^sel_[0-9a-f]{24}\Z")
_CREATE_KEYS = frozenset({"product_url", "merchant_domain", "market_country", "client_reference",
                          "gateway_user_ref", "suggested_variant_id", "chosen_in_chat"})
_CREATE_REQUIRED = _CREATE_KEYS - {"suggested_variant_id", "chosen_in_chat"}
_STATE_KEYS = frozenset({"version", "action", "data"})

_PARTNER_STATUS = {
    "choosing": "awaiting_buyer", "verified": "awaiting_buyer", "review_required": "awaiting_buyer",
    "starting": "starting", "started": "started", "closed": "closed",
}
#: action -> (to_phase, from_phases). Quote and approve are their own routes (below).
_ACTIONS = {
    "draft": ("choosing", ("choosing", "verified", "review_required")),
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
    dependencies=[Depends(_enabled), Depends(purchase_access.ensure_fresh)],
)
internal_router = APIRouter(
    prefix="/agent/internal/commerce/product-selections",
    tags=["agent-internal-product-selections"],
    dependencies=[Depends(_enabled), Depends(_require_internal_key), Depends(purchase_access.ensure_fresh)],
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
    """The create's fields, or None (400 invalid_request). `market_country` is "US", or a well-formed market the A2A
    rail does not serve (exactly two letters, upper-cased here), refused by name after the dark gates (`_store_gates`).
    Any other value, a served market included, is None, as before: this route takes the US only."""
    if body is None or not (_CREATE_REQUIRED <= set(body) <= _CREATE_KEYS):
        return None
    if not all(type(body[k]) is str for k in _CREATE_REQUIRED):
        return None
    market = body["market_country"]
    if market != "US" and not (re.fullmatch(r"[A-Za-z]{2}", market) and not a2a_markets.market_enabled(market)):
        return None
    variant = body.get("suggested_variant_id")
    if variant is not None and type(variant) is not str:
        return None
    if type(body.get("chosen_in_chat", False)) is not bool:
        return None
    host = body["merchant_domain"].lower()
    return {
        "product_url": body["product_url"], "merchant_domain": host, "client_reference": body["client_reference"],
        "gateway_user_ref": body["gateway_user_ref"], "suggested_variant_id": variant,
        "market_country": market.upper(), "chosen_in_chat": body.get("chosen_in_chat", False),
    }


async def _store_gates(context: AgentContext, host: str, requested_market: str) -> Optional[JSONResponse]:
    """The product-link lane's gates after the agent's, in prepare's order. None: passed. `requested_market`: the
    request's (`_create_fields`: "US", or a market the rail does not serve, refused here by name)."""
    agent_id = str(context.agent_id)
    domain = reap_routes._merchant_domain_key(host)
    if woo_cart.is_woo_merchant(domain):
        # The Shopify-only lane: a lane gate, from configuration only. Dark, market or not.
        return _error(404, "not_available")
    if requested_market != "US":
        # Prepare's place (routes/agent_commerce_purchases.py `_prepare_link_selection`): after the agent and lane
        # dark gates, before the store, seller and rail gates below. Reads only the request and A2A_RAIL_MARKETS.
        raise a2a_markets.market_not_supported_refusal("market_country", requested_market)
    market, currency = "US", a2a_markets.currency_for("US")
    if not purchases_door._link_market_enabled(market, currency):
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
    # THE BUYER'S GATEWAY REF IS THE GATEWAY'S WORD. `gateway_user_ref` (usr_...) is the gateway's own session ref, which
    # the buyer JWT cannot bind (that token carries the partner's user ref): it is accepted only on a request whose
    # gateway identity VERIFIED (dial shadow or enforce, a valid Google-signed gateway token), never from a direct
    # caller, whatever the dial. The page routes below are server to server (the internal key) and carry no buyer
    # binding of their own BY DESIGN: the gateway's selection token binds the buyer there.
    if gateway_channel.verified_identity(request.state) is None:
        raise gateway_channel.gateway_required()
    try:
        owner = await purchases_door._owner_hash(agent_user, agent_id)
        fields = _create_fields(await _json_body(request, _CREATE_BODY_MAX_BYTES))
        if fields is None:
            if not agent_rollout.stored_owner(agent_id, owner, agent_user):
                return _error(404, "not_available")
            return _error(400, "invalid_request")
        scope = dict(agent_id=agent_id, agent_user_ref_hash=owner, client_reference=fields["client_reference"])
        # A row is always the US: a request naming another market never replays one (it is refused below).
        existing = await selections.read_for_owner(**scope) if fields["market_country"] == "US" else None
        if existing is not None:
            if existing["product_url"] != fields["product_url"]:
                return _error(409, "idempotency_conflict")
            if fields["chosen_in_chat"]:
                existing = await selection_chat.said(existing, fields["suggested_variant_id"], now=_now())
            return _ok(_partner_view(existing))

        if not agent_rollout.stored_owner(agent_id, owner, agent_user):
            if purchases_door._production_go_live_required(agent_id, agent_user):
                return purchases_door._go_live_required_response()
            return _error(404, "not_available")
        if not purchases_door._link_prepare_enabled(agent_id) or has_no_merchant_scope(context):
            if purchases_door._production_go_live_required(agent_id, agent_user):
                return purchases_door._go_live_required_response()
            return _error(404, "not_available")
        refused = await _store_gates(context, fields["merchant_domain"], fields["market_country"])
        if refused is not None:
            return refused
        now = _now()
        opened = await selections.open_or_get(
            **scope, gateway_user_ref=fields["gateway_user_ref"], merchant_domain=fields["merchant_domain"],
            product_url=fields["product_url"], suggested_variant_id=fields["suggested_variant_id"],
            now=now, expires_at=now + SELECTION_LIFETIME_SECONDS,
            data=selection_chat.first_data(fields["chosen_in_chat"], fields["suggested_variant_id"]),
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


# ── step 4: quote, eligibility and approve (the gateway page, server to server) ─────────────────────────────────

#: How long the page may show a quote before asking again. A UI bound only: approve re-prices through the create.
QUOTE_TTL_SECONDS = 15 * 60
MAX_ELIGIBILITY_VARIANTS = 100
_VARIANT_RE = re.compile(r"^[1-9][0-9]{0,19}\Z")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")


class _Answer(Exception):
    """A finished answer, raised out of a helper."""

    def __init__(self, response: JSONResponse):
        super().__init__()
        self.response = response


async def _page_selection(selection_id: str, agent_header: Optional[str]) -> Dict[str, Any]:
    if not str(agent_header or ""):
        raise _Answer(_error(400, "agent_id_required"))
    scoped = _scoped(selection_id, agent_header)
    if scoped is None:
        raise _Answer(_error(404, "selection_not_found"))
    row = await selections.read(selection_id=scoped[0], agent_id=scoped[1])
    if row is None:
        raise _Answer(_error(404, "selection_not_found"))
    return row


async def _agent_context(agent_id: str, request: Request) -> AgentContext:
    """The selection's agent, loaded from its own record (no partner key is stored or sent): inactive or gone, and the
    lane closed or the agent without merchant scope, all answer `not_available`."""
    from db.agents import agent_is_active, get_agent

    agent = await get_agent(agent_id)
    if not agent or not agent_is_active(agent):
        raise _Answer(_error(404, "not_available"))
    context = AgentContext(agent, request)
    if not purchases_door._link_prepare_enabled(agent_id) or has_no_merchant_scope(context):
        raise _Answer(_error(404, "not_available"))
    return context


def _prepare_body(row: Mapping[str, Any], variant_id: str) -> Any:
    return reap_routes.PreparePurchaseSelectionRequest(
        item_source="cart_link", merchant_domain=row["merchant_domain"], product_url=row["product_url"],
        variant_id=variant_id, quantity=1, market_country="US")


def _door_read_shape_ok(value: Any) -> bool:
    """A `door_read` field, if present, is an object (its fields are `door_live_proof.prove`'s to check)."""
    return isinstance(value, dict)


def _door_read_of(body: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The body's `door_read`, only while the door_live proof is on; otherwise None and it is never looked at."""
    if not door_live_proof.enabled():
        return None
    read = body.get("door_read")
    return read if isinstance(read, dict) else None


def _quote_of(row: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    quote = (row.get("data") or {}).get("quote") if isinstance(row.get("data"), dict) else None
    return quote if isinstance(quote, dict) else None


@internal_router.post("/{selection_id}/quote")
async def quote_product_selection(
    selection_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """Price the buyer's pick through the preview the partner route runs (`_prepare_link_selection`): the lane's
    gates, the store's, the seller's, the live or indexed price. Success records the quote on the row (choosing or
    verified -> verified, CAS) and answers it; a refusal is named and changes nothing."""
    try:
        row = await _page_selection(selection_id, x_agenpas_agent_id)
        body = await _json_body(request, _CREATE_BODY_MAX_BYTES)
        if (body is None or set(body) - {"door_read"} != {"version", "variant_id"} or type(body["version"]) is not int
                or type(body["variant_id"]) is not str or not _VARIANT_RE.fullmatch(body["variant_id"])
                or ("door_read" in body and not _door_read_shape_ok(body["door_read"]))):
            return _error(400, "invalid_selection_state")
        if row["phase"] not in ("choosing", "verified") or row["version"] != body["version"]:
            return _error(409, "selection_stale")
        if not agent_rollout.stored_owner(row["agent_id"], row["agent_user_ref_hash"]):
            return _error(404, "not_available")
        context = await _agent_context(row["agent_id"], request)
        door_read = _door_read_of(body)
        prepared = await purchases_door._prepare_link_selection(
            context, _prepare_body(row, body["variant_id"]),
            **({"door_read": door_read} if door_read is not None else {}),
            # AGENPAZ_KNOWN_ITEM_LIVE_ENTRY: the pick is read live on the dynamic path (one proof; see the door).
            **({"selection": True, "request": request} if purchases_door.live_link.known_item_live() else {}))
        if prepared.status_code != 200:
            logger.warning("product_selections: quote refused reason=lane_closed")
            return _error(404, "not_available")
        selected = json.loads(prepared.body)["selection"]
        if str(selected.get("variant_id")) != body["variant_id"]:
            logger.warning("product_selections: quote refused reason=another_variant")
            return _error(409, "row_variant_unverified")
        quote = {"variant_id": body["variant_id"], "unit_minor": selected["unit_price_minor"],
                 "currency": selected["currency"], "product_name": selected.get("product_name"),
                 "variant_title": selected.get("variant_title")}
        data = dict(row["data"] or {}) if isinstance(row["data"], dict) else {}
        data["quote"] = quote
        now = _now()
        updated = await selections.advance(
            selection_id=row["selection_id"], agent_id=row["agent_id"], expected_version=body["version"],
            to_phase="verified", from_phases=("choosing", "verified"), now=now,
            data=data, offer_expires_at=now + QUOTE_TTL_SECONDS)
        if updated is None:
            return _error(409, "selection_stale")
        return _ok({**_page_view(updated), "quote": quote})
    except _Answer as answer:
        return answer.response
    except reap_svc.PurchaseRefused as exc:
        # Our closed codes only (never the detail, an id or a price): the page tells the buyer less than this.
        logger.warning("product_selections: quote refused reason=%s check=%s", exc.reason,
                       reap_routes.verification_reason(exc))
        if exc.reason == "not_available_on_this_rail":
            return _error(404, "not_available")
        return reap_routes._refused(exc)
    except Exception as exc:
        logger.warning("product_selections: quote failed error_type=%s", type(exc).__name__)
        return _error(503, "selection_unavailable")


def _refuse_over_limit(unit_minor: int, pick: Any, currency: str) -> None:
    """The quote's amount rule, for the option check, on the best price known before the quote's own read: near the limit
    the two reads may differ, and the next view asks again. A store price counts here whatever its age: the quote's
    one-minute price window is no reason to grey an option out."""
    if not rail_router.amount_ok(unit_minor * pick.quantity, currency):
        raise reap_svc.PurchaseRefused("amount_over_limit")


async def _live_picks(
    context: AgentContext, request: Request, pick: Any, ids: list, reads: Mapping[str, Any], market: str,
) -> Optional[tuple[list, Dict[str, str]]]:
    """(eligible, refused) when a quote of this selection takes the live path (AGENPAZ_KNOWN_ITEM_LIVE_ENTRY), else
    None and the catalog decides. The admission is the quote's own (`_dynamic_link`, entry "selection"): a store it
    refuses raises here too. The quote does not ask our catalog there, so no pick is ruled out by it; a `door_read` is
    checked as the quote checks it, and refused when the price it names is above what this rail may take. No store is
    read. `pick` is the quote's own body for any one of the variants."""
    door = purchases_door
    if not (door.live_link.known_item_live() and door._link_rail() == "a2a"
            and await door._dynamic_link(request, context, pick.merchant_domain.lower(), market, entry="selection")):
        return None
    eligible, refused = [], {}
    for variant_id in ids:
        try:
            read = door._check_rider_read(reads.get(variant_id), admitted=True, page_url=pick.product_url,
                                          host=door._page_host(pick), variant=variant_id, market=market)
            if read is not None:
                _refuse_over_limit(read.price_minor, pick, read.currency)
            eligible.append(variant_id)
        except reap_svc.PurchaseRefused as exc:
            refused[variant_id] = str(exc.reason)
    return eligible, refused


@internal_router.post("/{selection_id}/eligibility")
async def product_selection_eligibility(
    selection_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """Which of the store's variants (as the page read them, at most 100) a quote would take now, so the page can grey
    out the rest before a tap. Where the quote takes the live path, `_live_picks`. Otherwise the indexed check of the
    preview (`_checked_cart_selection`), in one read-only snapshot; a product our catalog does not hold is then the named
    refusal for the whole product (the page quotes per pick). A hint only: quote and approve check everything again.
    Writes nothing."""
    from db.database import IS_POSTGRES, database

    try:
        row = await _page_selection(selection_id, x_agenpas_agent_id)
        body = await _json_body(request, _ELIGIBILITY_BODY_MAX_BYTES)
        ids = body.get("variant_ids") if body is not None and set(body) - {"door_reads"} == {"variant_ids"} else None
        if (not isinstance(ids, list) or not 0 < len(ids) <= MAX_ELIGIBILITY_VARIANTS
                or not all(type(v) is str and _VARIANT_RE.fullmatch(v) for v in ids) or len(set(ids)) != len(ids)):
            return _error(400, "invalid_selection_state")
        reads = body.get("door_reads", {})
        if (not isinstance(reads, dict) or not set(reads) <= set(ids)
                or not all(_door_read_shape_ok(r) for r in reads.values())):
            return _error(400, "invalid_selection_state")
        if not door_live_proof.enabled():
            reads = {}
        if row["phase"] in ("starting", "started", "closed"):
            return _error(409, "selection_stale")
        if not agent_rollout.stored_owner(row["agent_id"], row["agent_user_ref_hash"]):
            return _error(404, "not_available")
        context = await _agent_context(row["agent_id"], request)
        host, market = row["merchant_domain"], "US"
        domain = reap_routes._merchant_domain_key(host)
        currency = a2a_markets.currency_for(market)
        # Prepare's lane checks, in its order (`_store_gates`): the market's switch and the Shopify-only lane.
        if not purchases_door._link_market_enabled(market, currency) or woo_cart.is_woo_merchant(domain):
            return _error(404, "not_available")
        pick = _prepare_body(row, ids[0])
        _, _, normalized = reap_routes._product_selector(pick, host)
        # Before the snapshot, as the preview asks it: the store's admission reads outside any transaction.
        live = await _live_picks(context, request, pick, ids, reads, market)
        if live is not None:
            return _ok({"selection_id": row["selection_id"], "eligible": live[0], "refused": live[1]})
        eligible, refused = [], {}
        async with database.transaction():
            if IS_POSTGRES:
                await database.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            await purchases_door._eligible_link_store(host, domain, market)
            product_key = await reap_routes._resolve_link_for_agent(context, host, normalized, market)
            await reap_routes._refuse_if_seller_excluded(
                merchant_domain=domain, market_country=market, product_key=product_key)
            for variant_id in ids:
                try:
                    facts, _, _ = await reap_routes._checked_cart_selection(
                        context=context, merchant_host=host, market=market, product_key=product_key,
                        variant_id=variant_id, market_currency=currency,
                        **({"door_read": reads[variant_id]} if variant_id in reads else {}))
                    # The store's live quote is the price where the load took one (A2A_DOOR_LIVE_QUOTE_ENABLED).
                    quote = facts.get("door_quote")
                    _refuse_over_limit(facts["our_price_minor"] if quote is None else quote.price_minor, pick, currency)
                    eligible.append(variant_id)
                except reap_svc.PurchaseRefused as exc:
                    refused[variant_id] = str(exc.reason)
        return _ok({"selection_id": row["selection_id"], "eligible": eligible, "refused": refused})
    except _Answer as answer:
        return answer.response
    except reap_svc.PurchaseRefused as exc:
        if exc.reason == "not_available_on_this_rail":
            return _error(404, "not_available")
        return reap_routes._refused(exc)
    except Exception as exc:
        logger.warning("product_selections: eligibility failed error_type=%s", type(exc).__name__)
        return _error(503, "selection_unavailable")


def _approval_of(body: Mapping[str, Any]) -> Dict[str, Any]:
    return {"variant_id": body["variant_id"], "unit_minor": body["unit_minor"], "display_hash": body["display_hash"]}


def _same_approval(row: Mapping[str, Any], approval: Mapping[str, Any]) -> bool:
    return (row["approved_variant_id"], row["approved_unit_minor"], row["display_hash"]) == (
        approval["variant_id"], approval["unit_minor"], approval["display_hash"])


class _OutcomeUnknown(Exception):
    """What the row's open key opened cannot be read now: the row stays `starting` and the answer is 503."""


_KEY_ROW_SQL = """
    SELECT purchase_id FROM reap_agentic_purchase_keys
     WHERE agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash AND idempotency_key = :idempotency_key
"""


async def _key_purchase(row: Mapping[str, Any]) -> Optional[str]:
    """What the row's own open key opened, read from the key row itself (reap_agentic_purchase_keys, the one table
    every rail's open writes its key to): scoped to the row's agent and owner hash, with NO request hash, NO dial and NO
    lane or agent gate, so it answers the same whatever an operator switched since the first approve.

    A rail purchase id; None ONLY when the key opened nothing (no key row, or a refusal tombstone or retirement marker,
    which name no purchase). Anything else raises `_OutcomeUnknown`: never a guess either way."""
    from db.database import database

    try:
        found = await database.fetch_one(_KEY_ROW_SQL, {
            "agent_id": row["agent_id"], "agent_user_ref_hash": row["agent_user_ref_hash"],
            "idempotency_key": row["idempotency_key"]})
    except Exception as exc:
        logger.warning("product_selections: key row unreadable error_type=%s", type(exc).__name__)
        raise _OutcomeUnknown() from None
    if found is None:
        return None
    stored = str(dict(found).get("purchase_id") or "").strip()
    if reap_routes._RAIL_PURCHASE_ID_RE.fullmatch(stored):
        return stored
    if stored.startswith(reap_routes._REFUSED_KEY_PREFIX):
        return None
    logger.warning("product_selections: key row names no purchase and no refusal")
    raise _OutcomeUnknown()


async def _record_started(row: Mapping[str, Any], purchase: Dict[str, Any]) -> JSONResponse:
    """A purchase is open under the row's key: record it (-> started) and answer it. If the CAS from `starting` lost,
    the row is read again; a row a concurrent refusal moved on (review_required, or a draft or quote after it) while
    this purchase was opening is moved to `started` too, since the key row proves the purchase. A failed write leaves
    the row as it is: the next approve's key lookup records it."""
    purchase_id = purchase.get("purchase_id")
    try:
        started = await selections.advance(
            selection_id=row["selection_id"], agent_id=row["agent_id"], expected_version=row["version"],
            to_phase="started", from_phases=("starting",), now=_now(), purchase_id=purchase_id)
        if started is None:  # another approve recorded it first, or a refusal moved the row on
            started = await selections.read(selection_id=row["selection_id"], agent_id=row["agent_id"])
            if started is not None and started["phase"] in _BEHIND_AN_OPEN_PURCHASE and not started["purchase_id"]:
                started = await selections.advance(
                    selection_id=started["selection_id"], agent_id=started["agent_id"],
                    expected_version=started["version"], to_phase="started", from_phases=_BEHIND_AN_OPEN_PURCHASE,
                    now=_now(), purchase_id=purchase_id) or started
        if started is None:
            started = row
    except Exception as exc:
        # The purchase is open; the row stays as it is and the next approve's key lookup records it.
        logger.warning("product_selections: started write deferred error_type=%s", type(exc).__name__)
        started = row
    return _ok({**_page_view(started), "purchase": purchase})


#: Phases a row can be in while a purchase its key opened is not yet recorded on it.
_BEHIND_AN_OPEN_PURCHASE = ("starting", "review_required", "choosing", "verified")


async def _answer_key_purchase(row: Mapping[str, Any], purchase_id: str) -> JSONResponse:
    """The key opened `purchase_id`: answer it from the owner view (a read: no dial, no gate) and record it. A
    selection opens on the A2A rail only, so any other rail's id, or a purchase the owner view cannot read, is the
    outcome-unknown 503 and the row stays where it is: never review_required while a purchase exists."""
    if not purchase_id.startswith("ap_"):
        logger.warning("product_selections: the open key names a purchase on another rail")
        return _error(503, "checkout_outcome_unknown")
    try:
        response = await purchases_door._a2a_accepted(purchase_id, row["agent_id"], row["agent_user_ref_hash"])
    except Exception as exc:
        logger.warning("product_selections: owner view unreadable error_type=%s", type(exc).__name__)
        return _error(503, "checkout_outcome_unknown")
    if response.status_code != 202:
        return _error(503, "checkout_outcome_unknown")
    return await _record_started(row, json.loads(response.body))


async def _definite_refusal(row: Mapping[str, Any], response: JSONResponse) -> JSONResponse:
    """starting -> review_required ONLY WITH PROOF that the row's key opened nothing: the key row is read again right
    before the move. A purchase under the key is answered and recorded instead; an unreadable key row keeps `starting`
    (503). Re-approving from review_required reuses the key, so a second purchase can never come of it either."""
    try:
        existing = await _key_purchase(row)
    except _OutcomeUnknown:
        return _error(503, "checkout_outcome_unknown")
    if existing is not None:
        return await _answer_key_purchase(row, existing)
    await selections.advance(
        selection_id=row["selection_id"], agent_id=row["agent_id"], expected_version=row["version"],
        to_phase="review_required", from_phases=("starting",), now=_now())
    return response


def _error_code(response: JSONResponse) -> Optional[str]:
    try:
        body = json.loads(response.body)
    except (ValueError, TypeError):
        return None
    return body.get("error") if isinstance(body, dict) else None


@internal_router.post("/{selection_id}/approve")
async def approve_product_selection(
    selection_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """The buyer's "Continue to checkout": open the purchase from the selection row, under the partner's agent and the
    buyer owner hash the partner's create stored, with the row's own open key.

    verified -> starting (CAS, the approval written: variant, unit price, the hash of what the button said) BEFORE the
    open, so a lost answer or a crash leaves `starting`, and the retry (same approval) runs the same create with the
    same key: one purchase. The open is the partner create's own attempt (`_create_attempt`, link policy, collect
    shipping, quantity 1, the quoted price as the expected price): every gate, the key lookup and the money check.
    202 -> started with the purchase id. A named refusal opened nothing -> review_required. Anything else (the outcome
    unknown) stays `starting`. The Reap rail (the sandbox's link lane) is refused: selections open A2A only."""
    try:
        row = await _page_selection(selection_id, x_agenpas_agent_id)
        body = await _json_body(request, _CREATE_BODY_MAX_BYTES)
        if (body is None
                or set(body) - {"door_read"} != {"version", "variant_id", "unit_minor", "display_hash", "consent_version"}
                or ("door_read" in body and not _door_read_shape_ok(body["door_read"]))
                or type(body["version"]) is not int or type(body["variant_id"]) is not str
                or not _VARIANT_RE.fullmatch(body["variant_id"]) or type(body["unit_minor"]) is not int
                or not 0 < body["unit_minor"] < 2**53 or type(body["display_hash"]) is not str
                or not _HEX64_RE.fullmatch(body["display_hash"]) or type(body["consent_version"]) is not str):
            return _error(400, "invalid_selection_state")
        approval = _approval_of(body)
        if row["phase"] in ("started", "closed") and row["purchase_id"]:
            if not _same_approval(row, approval):
                return _error(409, "selection_stale")
            return _ok({**_page_view(row), "purchase": {"purchase_id": row["purchase_id"]}})
        if row["phase"] == "starting":
            if not _same_approval(row, approval):
                return _error(409, "selection_stale")
        elif row["phase"] == "verified":
            if not agent_rollout.stored_owner(row["agent_id"], row["agent_user_ref_hash"]):
                return _error(404, "not_available")
            quote = _quote_of(row)
            if row["version"] != body["version"] or quote is None or quote.get("variant_id") != body["variant_id"]:
                return _error(409, "selection_stale")
            if quote.get("unit_minor") != body["unit_minor"]:
                return _error(409, "price_changed")
            if row["offer_expires_at"] is None or row["offer_expires_at"] <= _now():
                return _error(409, "quote_expired")
            row = await selections.advance(
                selection_id=row["selection_id"], agent_id=row["agent_id"], expected_version=body["version"],
                to_phase="starting", from_phases=("verified",), now=_now(), approval=approval)
            if row is None:
                return _error(409, "selection_stale")
        else:
            return _error(409, "selection_stale")
    except _Answer as answer:
        return answer.response
    except Exception as exc:
        logger.warning("product_selections: approve failed before the open error_type=%s", type(exc).__name__)
        return _error(503, "selection_unavailable")
    return await _open_from_selection(row, body["consent_version"], request, door_read=_door_read_of(body))


async def _open_from_selection(
    row: Dict[str, Any], consent_version: str, request: Request, *, door_read: Optional[Dict[str, Any]] = None,
) -> JSONResponse:
    """`row` is in `starting` with its approval. The partner create's attempt, as the gateway's link-lane
    start_purchase builds it (mcp-server/src/orchestratedPurchaseTool.js, collect_shipping).

    THE KEY FIRST, before the agent, lane or any dial: a retry from `starting` (a lost answer, a failed `started`
    write) whose key already opened a purchase gets THAT purchase, even after an operator switched the lane or the
    agent off since. Only a key that opened nothing goes on to the gates and the open."""
    try:
        existing = await _key_purchase(row)
    except _OutcomeUnknown:
        return _error(503, "checkout_outcome_unknown")
    if existing is not None:
        return await _answer_key_purchase(row, existing)
    if not agent_rollout.stored_owner(row["agent_id"], row["agent_user_ref_hash"]):
        return await _definite_refusal(row, _error(404, "not_available"))
    try:
        context = await _agent_context(row["agent_id"], request)
    except _Answer as answer:
        return await _definite_refusal(row, answer.response)
    payload = {
        "item_source": "cart_link", "merchant_domain": row["merchant_domain"], "product_url": row["product_url"],
        "variant_id": row["approved_variant_id"], "quantity": 1, "buyer": {"consent_version": consent_version},
        "idempotency_key": row["idempotency_key"], "expected_unit_price_minor": row["approved_unit_minor"],
        "expected_currency": "USD", "payment_preference": {"rail": purchases_door._link_rail(), "source": "link_policy"},
        **({"door_read": door_read} if door_read is not None else {}),
    }
    door_dark = not rail_router.is_enabled() or not purchases_door.purchases.is_enabled()
    capture = purchases_door.shipping_capture.capture_enabled()
    if not capture:
        door_dark = True  # no contact on a selection: with capture off, only the key's own purchase is answered

    async def owner_of(agent_id: str) -> str:
        return row["agent_user_ref_hash"]

    async def reap_handoff() -> JSONResponse:
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")

    try:
        req = purchases_door.CreatePurchaseRequest.model_validate(payload)
        response = await purchases_door._create_attempt(
            request=request, context=context, req=req, link_policy=True, preferred=payload["payment_preference"]["rail"],
            capture=capture, capture_replay_only=not capture, door_dark=door_dark, owner_of=owner_of,
            reap_handoff=reap_handoff, door_read_admitted=door_read is not None,
            **({"selection": True} if purchases_door.live_link.known_item_live() else {}))
    except reap_routes._PurchasePersistenceUnavailable:
        return _error(503, "checkout_outcome_unknown")
    except reap_svc.PurchaseRefused as exc:
        if purchases_door._names_the_callers_purchase(exc):
            return reap_routes._refused(exc)  # a purchase exists under the key: never review_required
        if exc.reason == request_fingerprint.REFUSAL:
            return _error(503, "checkout_outcome_unknown")  # the key could not be judged: outcome unknown, stays starting
        if exc.reason == "not_available_on_this_rail":
            return await _definite_refusal(row, _error(404, "not_available"))
        return await _definite_refusal(row, reap_routes._refused(exc))
    except Exception as exc:
        logger.warning("product_selections: approve outcome unknown error_type=%s", type(exc).__name__)
        return _error(503, "checkout_outcome_unknown")

    if response.status_code == 202:
        return await _record_started(row, json.loads(response.body))
    if response.status_code == 404 and _error_code(response) == "not_available":
        # The door's dark 404 or a gate's: not proof by itself (the dark replay answers it for an `ap_` its owner view
        # cannot see), so `_definite_refusal` reads the key row before any move.
        return await _definite_refusal(row, _error(404, "not_available"))
    if response.status_code == 404:
        return _error(503, "checkout_outcome_unknown")  # e.g. purchase_not_found from a replay: never review_required
    return response
