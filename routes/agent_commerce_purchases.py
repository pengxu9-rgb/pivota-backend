"""`/agent/v2/commerce/purchases`: the rail-neutral purchase door (payment orchestration P0, P2c).

One id (`pp_…`) and one state vocabulary for a purchase on any payment rail, with the rail's own
owner-facing body nested under `detail`. Two rails: Reap and the A2A token rail. A rail's own id
(`rp_…`, `ap_…`) is accepted too, so a caller holding it can read the unified view without a lookup.

READS (GET), DARK BY DEFAULT. While `AGENT_PURCHASE_LEDGER_ENABLED` is off every read answers the
same 404, whatever its shape. Nothing a read does calls a rail.

CREATE (POST), DARK BY DEFAULT, behind its own dial (`PAYMENT_ORCHESTRATOR_ENABLED`; off: 404 to
everything but a retry of the caller's own purchase, which replays it read-only, and agents keep
calling the Reap route directly). It takes the Reap route's create body plus an optional
`payment_preference.rail`, and:
  1. normalises the request exactly as the Reap route's cart-link lane does and looks the
     idempotency key up FIRST, in the one key table both rails share: a retry replays the original
     purchase on its original rail, whatever the router would answer today;
  2. asks services/payment_orchestration/router.py which rail takes a new request (for a request the
     A2A rail would take, after reading ADR-030 D11's run condition for it while that is enforced:
     services/payment_orchestration/agent_run_condition.py);
  3. Reap: hands the request to the Reap route unchanged (its gates, its body). A2A: opens the
     purchase here, through the same checked pieces the Reap cart-link lane uses (consent, the
     merchant's disabled row, the Tier B verdict, a checked price, the attribution cart link), plus
     the A2A rail's own amount cap. It makes NO rail call: the A2A worker does that later.
An explicit `payment_preference.rail` the router cannot honour is the same 404 as a dark rail: it is
never sent to the other rail, and the reason is logged, not returned.

DELIVERY DETAILS (POST .../{id}/delivery-details), DARK BY DEFAULT behind its own dial: the email and address the buyer gave in
the chat, for their open A2A purchase that waits for them (services/payment_orchestration/a2a_delivery_details).

OWNERSHIP IS THE RAIL'S AND THE LEDGER'S, IN SQL. The parent read conjuncts on the agent and the
end user (db/agent_purchase_ledger.py), and the nested detail is read through the Reap route's own
owner-scoped `_owner_view`. "Not yours" and "does not exist" are the same 404.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, Literal, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictStr, ValidationError, model_validator

from services.payment_orchestration import magento_acceptance

import db.a2a_rail_ledger as a2a_ledger
import db.agenpaz_order_history as order_history
import db.agent_purchase_ledger as purchases
import db.merchant_purchasability as purchasability
import db.reap_agentic_ledger as reap_ledger
import db.shop_pay_rail_ledger as sp_ledger
import db.tierb_cart_link_eligibility as tierb_eligibility
import routes.agent_commerce_reap as reap_routes
import routes.agent_commerce_woo_cart as woo_cart
import services.reap_agentic_purchase as reap_svc
from db.buyer_vault import resolve_agent_user_ref_hash
from db.database import IS_POSTGRES, database
from routes.agent_auth import AgentContext, get_agent_context, has_no_merchant_scope, issuing_excluded_agent_ids
from services import agent_rollout, url_pilot_registry as isolated
from routes.mcp_purchase_identity import (
    OAuthBuyer, hosted_terms, permits, permits_gemini_read, permits_url, purchase_buyer, url_identity,
)
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services import a2a_door_live_proof as door_live_proof
from services import offer_trace
from services import product_selection_chat as selection_chat
from services.commerce_attribution_service import IssuedClick, issue_click, new_click_id
from services.outbound_links_service import build_shopify_cart_permalink, build_woo_checkout_link
from services.payment_orchestration import a2a_markets, agenpaz_eligibility as agenpaz, product_read
from services.payment_orchestration import shopify_link_evidence as live_link, shopify_us_preview, storefront_links
from services.payment_orchestration import shoplazza_identity
from services.payment_orchestration import cart_check, live_product_picture, promotion_preview, purchase_access, starter_caps, store_fetch_budget, store_system, ucp_catalog_first
from services.payment_orchestration.storefront_contract import ITEM_ID_PATTERN, native_id
from services.payment_orchestration import a2a_delivery_details as delivery_details
from services.payment_orchestration import a2a_purchase_view, agent_run_condition, purchase_consent, purchase_view
from services.payment_orchestration import payment_programs
from services.payment_orchestration import shop_pay_purchase_view
from services.payment_orchestration import a2a_shipping_address as shipping_capture
from services.payment_orchestration import router as rail_router
from services.payment_orchestration.rails import A2A_STATE_MAP, RAIL_ID_PREFIX, SHOP_PAY_STATE_MAP
from utils import purchase_gateway_channel as gateway_channel
from config.platform import is_sandbox
from config.sandbox_identity import SANDBOX_PROJECT

logger = logging.getLogger(__name__)

#: purchase_access.ensure_fresh: the purchase-access snapshot (migration 333) every gate in a request reads; no I/O
#: while AGENT_PURCHASE_ACCESS_READ_ENABLED is off, at most one read per 30 s per process while it is on.
router = APIRouter(prefix="/agent/v2/commerce/purchases", tags=["agent-commerce-purchases"],
                   dependencies=[Depends(purchase_access.ensure_fresh)])

#: The exact id shapes this route reads: our `pp_` id and each rail's own id (all `<prefix><24 hex>`, see
#: db/agent_purchase_ledger.new_purchase_id and db/reap_agentic_ledger.new_purchase_id). Anything else is
#: the same 404 as an unknown id, decided BEFORE a bind: on Postgres a NUL byte in a bound string raises
#: out of asyncpg as a 500.
_PURCHASE_ID_RE = re.compile(r"(?:pp_|" + "|".join(re.escape(p) for p in RAIL_ID_PREFIX) + r")[0-9a-f]{24}")


class _LedgerUnavailable(Exception):
    """The agent_purchases table could not be read (missing, or the database refused)."""


def _purchase_market_currency() -> Dict[str, str]:
    """Market -> currency for a purchase with no address: the Reap lane's markets and the A2A rail's
    (a2a_markets.MARKETS), each currency naming one market. A market only the A2A rail prices (KR, TW) that is not
    switched on goes to Reap, which refuses it without an address."""
    return {**reap_routes._MARKET_CURRENCY, **{m: a2a_markets.currency_for(m) for m in a2a_markets.MARKETS}}


def _ledger_unavailable() -> JSONResponse:
    return JSONResponse(status_code=503, content={"error": "ledger_unavailable"})


def _dark() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "not_available"})


async def _owner_hash(agent_user: Optional[AgentUserContext], agent_id: str) -> str:
    agent_user_ref = reap_routes._require_agent_user(agent_user)
    agent_user_ref_hash = await resolve_agent_user_ref_hash(agent_id, agent_user_ref)
    if not agent_user_ref_hash:
        raise reap_svc.PurchaseRefused("agent_user_required")
    return agent_user_ref_hash


async def _parent_for(purchase_id: str, agent_id: str, owner: str) -> Optional[Dict[str, Any]]:
    """The owner's parent row for a `pp_` or rail id, healing a rail purchase that has none yet.

    The heal runs only after the rail ledger's own owner-scoped read has said the purchase is this
    caller's, so it can never create a parent for somebody else's purchase.
    """
    try:
        if purchase_id.startswith("pp_"):
            return await purchases.get_for_owner(purchase_id, agent_id, owner)
        rail = next((r for prefix, r in RAIL_ID_PREFIX.items() if purchase_id.startswith(prefix)), None)
        if rail not in ("reap", "a2a", "shop_pay"):
            return None
        parent = await purchases.get_by_rail_id_for_owner(rail, purchase_id, agent_id, owner)
        if parent is not None:
            return parent
        if rail == "reap":
            if await reap_ledger.get_purchase_for_owner(purchase_id, agent_id, owner) is None:
                return None
            await purchases.ensure_reap_parent(purchase_id, basis="backfill")
        elif rail == "shop_pay":
            # The rail's own owner-scoped read first (None while its table is not built), as for the other two.
            if await shop_pay_purchase_view.owner_view(
                    purchase_id=purchase_id, agent_id=agent_id, agent_user_ref_hash=owner) is None:
                return None
            await purchases.ensure_shop_pay_parent(purchase_id, basis="backfill")
        else:
            if await a2a_ledger.get_purchase_for_owner(purchase_id, agent_id, owner) is None:
                return None
            await purchases.ensure_a2a_parent(purchase_id, basis="backfill")
        return await purchases.get_by_rail_id_for_owner(rail, purchase_id, agent_id, owner)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_purchases: ledger read failed error_type=%s", type(exc).__name__)
        raise _LedgerUnavailable() from None


async def _unified_for(parent: Mapping[str, Any], agent_id: str, owner: str, consents: Any = purchase_consent.LOOKUP):
    """(body, None) on success, (None, response) when the purchase cannot be answered. `consents`: a page's
    one-read AgenPas consent snapshot (purchase_consent.snapshot); by default the rail view reads its own."""
    extra: Dict[str, Any] = {} if consents is purchase_consent.LOOKUP else {"consents": consents}
    body, problem = await purchase_view.unified_purchase(
        parent, agent_id=agent_id, agent_user_ref_hash=owner, **extra
    )
    if problem == "not_found":
        return None, reap_routes._not_found()
    if problem == "state_unmapped":
        logger.warning(
            "agent_purchases: unmapped rail state rail=%s purchase=%s", parent["rail"], parent["id"]
        )
        return None, JSONResponse(status_code=503, content={"error": "state_unmapped"})
    return body, None


@router.get("/history/recent", include_in_schema=False)
async def list_recent_orders(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(purchase_buyer),
):
    """Only current signed-in pilot buyers can enumerate receipts. Known-ID recovery stays independent."""
    headers = {"Cache-Control": "no-store"}
    agent = str(context.agent_id)
    oauth = isinstance(agent_user, OAuthBuyer)
    credentials = request.headers
    if (os.getenv("AGENPAZ_ORDER_HISTORY_ENABLED") != "1" or not purchases.is_enabled() or is_sandbox()
            or not agent_user or has_no_merchant_scope(context)
            or getattr(request.state, "agent_internal_trusted_key", False) or agent in issuing_excluded_agent_ids()
            or any(key in credentials for key in ("authorization", "x-checkout-token", "x-pivota-buyer-token",
                                                  "x-buyer-ref", "x-agent-api-key"))
            or len(credentials.getlist("x-api-key")) != 1
            or not credentials.get("x-api-key", "").strip()
            or len(credentials.getlist("x-agent-user-jwt")) != int(not oauth)
            or len(credentials.getlist("x-pivota-purchase-oauth")) != int(oauth)
            or agent_rollout.profile(agent).mode not in ("pilot", "pilot_open")
            or not permits(agent, agent_user)):
        return JSONResponse({"error": "not_available"}, status_code=404, headers=headers)
    try:
        limit, before = order_history.page_params(request.query_params)
        owner = await _owner_hash(agent_user, agent)
        result = await order_history.recent_orders(agent=agent, owner=owner, limit=limit, before=before)
        return JSONResponse(result, headers=headers)
    except order_history.InvalidHistoryQuery:
        return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
    except Exception as exc:  # noqa: BLE001 - never log buyer values, SQL or cursor
        logger.warning("agent_purchases: history unavailable error_type=%s", type(exc).__name__)
        return JSONResponse({"error": "ledger_unavailable"}, status_code=503, headers=headers)


@router.get("/{purchase_id}")
async def get_purchase(
    purchase_id: str,
    response: Response,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(purchase_buyer),
):
    if agent_rollout.url_pilot(str(context.agent_id)) and (
            not url_identity(str(context.agent_id), agent_user) or not purchase_id.startswith(("pp_", "ap_"))):
        return _dark()
    if isinstance(agent_user, OAuthBuyer) and not agent_user.checkout_scope:
        return _dark()
    if not purchases.is_enabled():
        return _dark()
    try:
        owner = await _owner_hash(agent_user, str(context.agent_id))
    except reap_svc.PurchaseRefused as exc:
        return reap_routes._refused(exc)

    purchase_id = str(purchase_id or "").strip()
    if not _PURCHASE_ID_RE.fullmatch(purchase_id):
        return reap_routes._not_found()
    agent_id = str(context.agent_id)
    try:
        parent = await _parent_for(purchase_id, agent_id, owner)
    except _LedgerUnavailable:
        return _ledger_unavailable()
    if parent is None:
        return reap_routes._not_found()
    body, error = await _unified_for(parent, agent_id, owner)
    if error is not None:
        return error
    from services.payment_orchestration.order_tracking import with_tracking
    from services.payment_orchestration.store_support import with_store_support
    response.headers["Cache-Control"] = "no-store"
    return await with_store_support(await with_tracking(body))


@router.get("")
async def list_purchases(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    if not purchases.is_enabled():
        return _dark()
    try:
        owner = await _owner_hash(agent_user, str(context.agent_id))
        limit = reap_routes._limit_from(request)
    except reap_svc.PurchaseRefused as exc:
        return reap_routes._refused(exc)

    agent_id = str(context.agent_id)
    # This owner's Reap purchases that predate the ledger (or whose post-commit write failed)
    # get their parent now, so the first page is complete. A failure here only means the page
    # may miss rows the backfill will add; it never fails the read.
    for heal in (purchases.heal_reap_parents_for_owner, purchases.heal_a2a_parents_for_owner,
                 purchases.heal_shop_pay_parents_for_owner):
        try:
            await heal(agent_id, owner)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_purchases: owner heal failed error_type=%s", type(exc).__name__)

    try:
        parents = await purchases.list_for_owner(agent_id, owner, limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_purchases: ledger list failed error_type=%s", type(exc).__name__)
        return _ledger_unavailable()

    # ONE ANSWER FOR THE WHOLE PAGE. A row whose rail state has no unified word fails the page with the
    # same 503 the single read gives, rather than vanishing from the owner's history (a caller
    # reconciling history would read a missing row as a purchase that does not exist).
    # ONE AgenPas consent read for the page (the gate's; nothing is read while it is off).
    consents = await purchase_consent.snapshot(agent_id, [(p["rail"], str(p["rail_purchase_id"])) for p in parents])
    out = []
    for parent in parents:
        body, error = await _unified_for(parent, agent_id, owner, consents)
        if body is not None:
            out.append(purchase_consent.without_order_link(body))
        elif error is not None and error.status_code == 503:
            return error
        else:
            # The rail row is gone or no longer this owner's, which the copied identity makes impossible;
            # say so in the log and leave it out rather than fail the page.
            logger.warning("agent_purchases: parent without readable rail row purchase=%s", parent["id"])
    return {"purchases": out, "limit": limit}


# ── create ───────────────────────────────────────────────────────────────────────────────────


class PaymentPreference(BaseModel):
    # `shop_pay` (ADR-036) is accepted so the router can refuse it BY NAME while the rail is dark, rather than a 422.
    rail: Optional[Literal["reap", "a2a", "shop_pay"]] = None


class CreatePurchaseBuyer(reap_routes.ReapBuyer):
    """The Reap route's buyer with the email and the address OPTIONAL in the model. Required unless
    shipping-address capture is on (services/payment_orchestration/a2a_shipping_address.capture_enabled):
    with it off, a body without them cannot open a purchase. A tagged A2A product link may still
    recover an existing purchase under the original buyer's key. With capture on, a
    purchase on the A2A rail may open without them and AgenPas asks the buyer. A request handed to Reap is
    parsed by the Reap route's own model, which still requires both."""

    email: Optional[str] = Field(None, min_length=3)
    shipping_address: Optional[reap_routes.ReapShippingAddress] = None


class CreatePurchaseRequest(reap_routes.StartPurchaseRequest):
    """The Reap route's create body, plus the caller's rail choice (optional). The Reap route parses
    the same body when a request is handed to it; it ignores `payment_preference`."""

    item_source: Literal["reap_variant", "cart_link", "magento_guest_cart"] = "reap_variant"
    # Only this unified route can price an exact page SKU. Reap and catalog requests keep numeric IDs.
    variant_id: Optional[StrictStr] = Field(None, pattern=ITEM_ID_PATTERN)
    magento_checkout: Optional[magento_acceptance.MagentoCheckoutScope] = None
    buyer: CreatePurchaseBuyer
    payment_preference: Optional[PaymentPreference] = None
    #: The gateway's live read of the chosen variant at the store's own UCP door (services/a2a_door_live_proof.py).
    #: Read ONLY while A2A_DOOR_LIVE_PROOF_ENABLED is on, on an A2A cart-link create that names `variant_id` and
    #: carries the GATEWAY's verified identity (`door_live_proof.from_gateway`), and checked there field by field. `Any` on purpose: while the flag is off ANY body parses exactly as before (an
    #: unparsed extra of any JSON type was already ignored). NOT in the idempotency fingerprint (`_request_hash`
    #: names its fields): a retry carrying a newer read is the same purchase and replays it.
    door_read: Any = None

    @model_validator(mode="after")
    def match_magento_source(self):
        if self.variant_id is not None and not native_id(self.variant_id):
            if (not self.product_url or not self.payment_preference or self.payment_preference.rail != "a2a"
                    or not storefront_links.page_id(self.product_url, self.variant_id)):
                raise ValueError("a storefront SKU requires a supported A2A product page")
        if (self.item_source == magento_acceptance.ITEM_SOURCE) != (self.magento_checkout is not None):
            raise ValueError("Magento checkout scope must accompany a Magento guest cart")
        return self


class _LostKeyRace(Exception):
    """Another request with this key won while ours was being written: roll ours back."""

    def __init__(self, winner: str):
        super().__init__(winner)
        self.winner = winner


_A2A_CLICK_SURFACE = "a2a_cart_link"
_RECORD_PARENT_TIMEOUT_S = 1.0


async def _a2a_accepted(purchase_id: str, agent_id: str, owner: str) -> JSONResponse:
    view = await a2a_purchase_view.owner_view(purchase_id=purchase_id, agent_id=agent_id, agent_user_ref_hash=owner)
    if view is None:
        return reap_routes._not_found()
    return _a2a_accepted_from_view(purchase_id, view)


def _a2a_accepted_from_view(purchase_id: str, view: Mapping[str, Any]) -> JSONResponse:
    # The unified read's words (`state` is the shared vocabulary, `rail_state` the rail's own), so a
    # caller sees one shape on create and on GET. A request handed to Reap answers in Reap's shape.
    return JSONResponse(status_code=202, content={
        "purchase_id": purchase_id,
        "rail": "a2a",
        "state": A2A_STATE_MAP.get(str(view.get("state") or "")),
        "rail_state": view.get("state"),
        "poll_after_seconds": view.get("poll_after_seconds"),
        "variant_title": view.get("variant_title"),
    })


async def _shop_pay_accepted(purchase_id: str, agent_id: str, owner: str) -> JSONResponse:
    view = await shop_pay_purchase_view.owner_view(purchase_id=purchase_id, agent_id=agent_id, agent_user_ref_hash=owner)
    if view is None:
        return reap_routes._not_found()
    return _shop_pay_accepted_from_view(purchase_id, view)


def _shop_pay_accepted_from_view(purchase_id: str, view: Mapping[str, Any]) -> JSONResponse:
    # The A2A create's shape (`_a2a_accepted_from_view`), with this rail's name and state words.
    return JSONResponse(status_code=202, content={
        "purchase_id": purchase_id,
        "rail": "shop_pay",
        "state": SHOP_PAY_STATE_MAP.get(str(view.get("state") or "")),
        "rail_state": view.get("state"),
        "poll_after_seconds": view.get("poll_after_seconds"),
        "variant_title": view.get("variant_title"),
    })


def _reap_replay_body(purchase_id: str, view: Mapping[str, Any], item_source: str) -> Dict[str, Any]:
    """The Reap route's create-replay 202 body, field for field (`start_reap_purchase`'s replay):
    the same id and the purchase's real state, from the owner view."""
    body: Dict[str, Any] = {
        "purchase_id": purchase_id,
        "status": view.get("state"),
        "poll_after_seconds": view.get("poll_after_seconds"),
        "checkout_dispatch_state": view["checkout_dispatch_state"],
        "contact_reentry_required": view["contact_reentry_required"],
    }
    if item_source == "cart_link":
        # The key's request hash covers `item_source`, so a replay is always the same lane.
        body["variant_title"] = view.get("variant_title")
    return body


async def _replay_while_dark(replayed: Optional[str], *, item_source: str, agent_id: str, owner: str) -> JSONResponse:
    """The door's answer while it is dark, once the key lookup has run: the caller's own purchase under
    this key and fingerprint is REPLAYED with the answer a retry gets while the door is on, as a READ (no
    consent, key or buyer write, and no hand-off to the Reap route, whose replay records a consent).
    Anything else (no purchase under the key, or one the owner view cannot see) is the dark 404."""
    if replayed and replayed.startswith("rp_"):
        view = await reap_routes._owner_view(purchase_id=replayed, agent_id=agent_id, agent_user_ref_hash=owner)
        if view:
            return JSONResponse(status_code=202, content=_reap_replay_body(replayed, view, item_source))
    elif replayed and replayed.startswith("ap_"):
        # Only an A2A id is read as one: a key naming any other rail's purchase is the dark 404.
        view = await a2a_purchase_view.owner_view(purchase_id=replayed, agent_id=agent_id, agent_user_ref_hash=owner)
        if view is not None:
            return _a2a_accepted_from_view(replayed, view)
    elif replayed and replayed.startswith("sp_"):
        view = await shop_pay_purchase_view.owner_view(
            purchase_id=replayed, agent_id=agent_id, agent_user_ref_hash=owner)
        if view is not None:
            return _shop_pay_accepted_from_view(replayed, view)
    return _dark()


def _names_the_callers_purchase(exc: reap_svc.PurchaseRefused) -> bool:
    """A conflict (or a spent key, `idempotency_key_spent`) naming the purchase the caller's own key opened
    (`_replayed_purchase_id` sets the id only from the owner-scoped key row, and only for a well-formed rail
    purchase id)."""
    return (getattr(exc, "reason", None) in reap_routes._NAMES_ITS_PURCHASE
            and isinstance(getattr(exc, "existing_purchase_id", None), str))


#: The heartbeat read is one indexed row; past this it counts as unreadable.
_HEARTBEAT_READ_TIMEOUT_S = 1.0


async def _a2a_heartbeats_fresh() -> bool:
    """The worker's heartbeat AND the contact purge's (migration 299): a purchase opened while either is
    stale would never advance, or would keep its buyer's contact past the 72 h the terms promise. The
    stale one is logged by name; the agent sees the router's usual reason."""
    if not await a2a_ledger.worker_is_alive():
        return False
    try:
        fresh = await a2a_ledger.contact_purge_is_alive()
    except Exception as exc:  # noqa: BLE001 - named here; the caller's timeout covers both reads
        logger.warning("agent_purchases: a2a contact purge heartbeat unreadable error_type=%s", type(exc).__name__)
        return False
    if not fresh:
        logger.warning("agent_purchases: a2a contact purge heartbeat stale; A2A creates closed")
        return False
    return True


async def _a2a_worker_alive(*, agent_id: str, preferred: Optional[str]) -> bool:
    """The A2A worker's and contact purge's heartbeats, read only for a request the A2A rail could take:
    its create dials on, the agent on its pilot list, and Reap not chosen explicitly (otherwise the router
    answers before it would look, and every create would pay for a read). A failed or slow read is "not
    alive": the rail is not offered. Both reads share the one timeout."""
    if not rail_router.a2a_create_dials_on() or preferred in ("reap", "shop_pay") or agent_id not in rail_router.pilot_agents():
        return False
    try:
        return await asyncio.wait_for(_a2a_heartbeats_fresh(), _HEARTBEAT_READ_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - timeouts included
        # the worker read failed, or the two reads together passed the timeout
        logger.warning("agent_purchases: a2a worker heartbeat unreadable or heartbeat reads timed out error_type=%s",
                       type(exc).__name__)
        return False


async def _shop_pay_worker_alive(*, agent_id: str, preferred: Optional[str]) -> bool:
    """The Shop Pay worker's heartbeat (ADR-036), read only for a request that chose the rail EXPLICITLY, with its create
    dials on, from an agent on its pilot list (otherwise the router refuses before it would look, and no create pays
    for the read). A failed or slow read, or the rail's table not built, is "not alive": the rail is refused by name."""
    if (preferred != "shop_pay" or not rail_router.shop_pay_create_dials_on()
            or agent_id not in rail_router.shop_pay_pilot_agents() or not sp_ledger.shop_pay_rail_schema_enabled()):
        return False
    try:
        return await asyncio.wait_for(sp_ledger.worker_is_alive(), _HEARTBEAT_READ_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - timeouts included
        logger.warning("agent_purchases: shop pay worker heartbeat unreadable error_type=%s", type(exc).__name__)
        return False


async def _a2a_agent_may_run(route_facts: Mapping[str, Any], *, merchant_host: str, preferred: Optional[str]) -> bool:
    """ADR-030 D11's run condition for the token rail's agent (services/payment_orchestration/agent_run_condition.py),
    read only while it is enforced for that rail AND the rail would otherwise take this request: Reap not chosen
    explicitly and every other filter passing. Otherwise True, with nothing read, so a create the filter cannot
    change pays for no read and its answer cannot be told apart by timing. Keyed by the host the request names."""
    if route_facts.get("guest_card_allowed") is True:  # agent grant and merchant checks in _dynamic_link
        return True
    if not rail_router.run_condition_enforced("a2a") or preferred in ("reap", "shop_pay"):
        return True
    if rail_router.a2a_unavailable_reason(**route_facts) is not None:
        return True
    return await agent_run_condition.agent_may_run("a2a", merchant_host, agent_id=str(route_facts["agent_id"]))


_PREPARE_ENABLED = "AGENT_PURCHASE_LINK_PREPARE_ENABLED"
#: The link lane's pilot agents IN THE SANDBOX ONLY, where the lane runs on the simulated Reap rail
#: (`_link_rail`). Not `A2A_`-prefixed: the sandbox refuses every A2A setting. Never read in production.
_SANDBOX_PILOT_AGENTS = "AGENT_PURCHASE_LINK_PILOT_AGENT_IDS"


def _link_rail() -> str:
    """The rail the product-link lane runs on. "reap" ONLY in the sandbox project with the Reap rail simulated to
    COMPLETED (the sandbox's own checks, as routes/sandbox_checkout_examples.py), where the A2A rail is forbidden and
    nothing is charged or ordered. Everywhere else "a2a", exactly as before."""
    if (is_sandbox() and os.getenv("GOOGLE_CLOUD_PROJECT") == SANDBOX_PROJECT
            and os.getenv("REAP_AGENTIC_SIMULATE_CHECKOUT") == "COMPLETED"):
        return "reap"
    return "a2a"


def _sandbox_link_agents() -> frozenset:
    """AGENT_PURCHASE_LINK_PILOT_AGENT_IDS (the emergency override) and the sandbox agents migration 333's table
    approved (the job approves a ready sandbox agent itself: nothing is charged there)."""
    listed = frozenset(p.strip() for p in (os.getenv(_SANDBOX_PILOT_AGENTS) or "").split(",") if p.strip())
    return listed | purchase_access.approved_agents("sandbox")


GO_LIVE_REQUIRED = "agent_go_live_required"


def _link_prepare_dials_on() -> bool:
    """Global product-link prepare dials, independent of whether the calling agent is approved."""
    if not ((os.getenv(_PREPARE_ENABLED) or "").strip().lower() in {"1", "true", "yes", "on"}
            and rail_router.is_enabled() and purchases.is_enabled()):
        return False
    if _link_rail() == "reap":
        return reap_svc.is_enabled()
    return rail_router.a2a_create_dials_on()


def _link_prepare_enabled(agent_id: str) -> bool:
    if not _link_prepare_dials_on():
        return False
    if _link_rail() == "reap":
        return agent_id in _sandbox_link_agents()
    return agent_id in rail_router.pilot_agents()


def _production_go_live_required(agent_id: str, agent_user: Optional[AgentUserContext]) -> bool:
    """True when an authenticated direct partner agent is blocked only because it is not yet approved
    for production purchases (must finish onboarding or check live status on the developer Go-Live page).

    Never fires in the sandbox, while AGENT_GO_LIVE_ROUTES_ENABLED is off, while global production
    purchase dials are off, for reserved/url-pilot/mode='off' agents, or for OAuth/guest buyers.
    """
    from routes import agent_go_live
    from services.mcp_oauth_as import is_guest_subject

    if (is_sandbox() or _link_rail() != "a2a" or not agent_go_live.routes_enabled()
            or not _link_prepare_dials_on() or isolated.reserved(agent_id)
            or agent_rollout.url_pilot(agent_id) or agent_rollout.profile(agent_id).mode == "off"
            or isinstance(agent_user, OAuthBuyer)):
        return False
    if agent_user is not None and isinstance(agent_user.subject, str) and is_guest_subject(agent_user.subject.strip()):
        return False
    return agent_id not in rail_router.pilot_agents()


def _go_live_required_refusal() -> reap_svc.PurchaseRefused:
    return reap_svc.PurchaseRefused(GO_LIVE_REQUIRED, "complete production onboarding at developer go-live page")


def _go_live_required_response() -> JSONResponse:
    return reap_routes._refused(_go_live_required_refusal())


def _link_market_enabled(market: str, currency: Optional[str]) -> bool:
    """The product-link lane takes the markets the A2A rail takes (`A2A_RAIL_MARKETS`), each in its own registry
    currency only: CA in CAD once CA is switched on, never CA in USD. With the setting unset, the US in USD only,
    as before. The router still applies every per-market check of a plain create (fence, currency, caps)."""
    expected = a2a_markets.currency_for(market)
    return expected is not None and currency == expected and a2a_markets.market_enabled(market)


def _require_link_selector(req: Any, *, discovery: bool = False) -> None:
    """Pilot restrictions in addition to the common URL, host and embedded variant checks."""
    if ("product_key" in req.model_fields_set or not req.product_url
            or (not discovery and not (native_id(req.variant_id) or storefront_links.page_id(req.product_url, req.variant_id)))
            or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", req.merchant_domain)):
        raise reap_svc.PurchaseRefused("invalid_request")
    parts = urlsplit(req.product_url)
    if parts.scheme != "https" or parts.port not in (None, 443) or "\\" in req.product_url:
        raise reap_svc.PurchaseRefused("invalid_request")


def _require_shared_sku_scope(req: Any, agent_id: str) -> None:
    """Only the approved dynamic reader may disambiguate an opaque /products/ SKU.
    Preserve the pilot's malformed-selector precedence. Never gate owner replay.
    """
    if (req.variant_id is not None and not native_id(req.variant_id)
            and storefront_links.shared_product_path(urlsplit(req.product_url).path)
            and not (live_link.any_item() and agenpaz.approved(agent_id))):
        raise reap_svc.PurchaseRefused("invalid_request")


def _page_host(req: Any) -> str:
    """A dynamic link's page host: the product URL's own host (`www.` or bare), which binds and fetches the exact page.
    `_product_selector` already refused a URL whose host does not fold to the request's merchant (the canonical key
    every policy check runs on)."""
    return (urlsplit(req.product_url).hostname or "").lower()


async def _dynamic_link(request: Optional[Request], context: AgentContext, host: str, market: str,
                        *, entry: str = "link") -> bool:
    """Called only on authenticated product-link preview and fresh tagged A2A create.

    No implicit fallback to the static pilot when a dynamic agent fails admission. Do
    not extend the grant to selection drafts, private installed shops or checkout tokens.

    `entry` (only under live_link.KNOWN_ITEM): "known_item", the gateway's create naming our catalog's product_key,
    takes every check below but the AgenPaz policy header (the gateway sends it on storefront links only); "selection",
    a product selection's quote or approve, whose caller authenticated it over the internal selection key and checked
    the agent's merchant scope and link lane (routes/agent_product_selections.py `_agent_context`), takes the grant,
    the store's own checks and the schema."""
    agent_id = str(context.agent_id)
    # Under live_link.ANY_ITEM: any market the live path serves (live_link.market_currency), not the US alone.
    other_market = market != "US" and live_link.any_item() and live_link.market_currency(market) is not None
    # Policy runs on the canonical host (agenpaz.policy_host): an installed store's `www.` twin is that store.
    if (request is None or (market != "US" and not other_market) or not agenpaz.approved(agent_id)
            or live_link.configured_store(agenpaz.policy_host(host) or host, existing=True) is not None):
        return False
    if entry == "selection" and live_link.known_item_live():
        if not await agenpaz.eligible(host, **({"market": market} if other_market else {})):
            raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        await agenpaz.require_schema()
        return True
    if (getattr(context, "purchase_api_key_verified", False) is not True
            or has_no_merchant_scope(context)
            or (request.headers.getlist(agenpaz.HEADER) != [agenpaz.VERSION]
                and not (entry == "known_item" and live_link.known_item_live()))
            or not await door_live_proof.from_gateway(request.headers, state=request.state)
            or not await agenpaz.eligible(host, **({"market": market} if other_market else {}))):
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")
    await agenpaz.require_schema()
    return True


def _check_rider_read(door_read: Any, *, admitted: bool, page_url: str, host: str, variant: Optional[str],
                      market: str) -> Optional[door_live_proof.DoorLiveProof]:
    """ONE PROOF ON THE DYNAMIC PATH (live_link.KNOWN_ITEM): the store's live read prices and proves the variant. A
    `door_read` riding along (the picker's, or the gateway's) is never a second proof and never a price: it is refused
    unless THIS path admitted it (`admitted`: the gateway's identity, or a product selection's internal key) and
    door_live_proof.prove accepts it here (fresh, this host, market, variant and product page). Returns what it proved,
    for the item page's hint only (which options to offer): no purchase reads it."""
    if door_read is None:
        return None
    if not admitted:
        raise reap_svc.PurchaseRefused("row_variant_unverified", "door read: not admitted")
    return door_live_proof.prove(
        door_read, merchant_host=host, seed={"destination_url": page_url}, seed_host=host, variant_id=variant,
        market_country=market, market_currency=a2a_markets.currency_for(market))


async def _rider_admitted(request: Request, req: Any, door_read_admitted: bool) -> bool:
    """THIS path's own admission of a `door_read` riding along (never another layer's verdict, nor the door_live flag,
    which governs only the indexed loader's proof): its caller authenticated where it came from (a product selection's
    internal key), or the gateway's identity token verifies."""
    if req.door_read is None:
        return False
    return door_read_admitted or await door_live_proof.from_gateway(request.headers, state=request.state)


#: The known item's pages: the catalog row's own, then its seeds' (active first). A POINTER only: never a price.
_KNOWN_ITEM_PAGES_SQL = """
    SELECT p.canonical_url AS url, 0 AS rank, '' AS seed_id FROM catalog_products p
     WHERE p.product_key = :product_key AND p.canonical_url IS NOT NULL
    UNION ALL
    SELECT s.destination_url AS url, CASE WHEN s.status = 'active' THEN 1 ELSE 2 END AS rank, s.id AS seed_id
      FROM external_product_seeds s
     WHERE s.attached_product_key = :product_key AND s.destination_url IS NOT NULL
    ORDER BY rank, seed_id
    LIMIT 20
"""
#: The product's stored variant ids (where the live read starts when the buyer named none): a bounded, ordered read
#: (the same rows on every engine) of at most cap + 1 rows; every row is folded (`_storefront_variant`) before any is
#: judged. Up to the cap rows are judged; more than the cap refuses, so no spelling of one variant can hide another.
_KNOWN_ITEM_VARIANTS_CAP = 50
_KNOWN_ITEM_VARIANTS_SQL = """
    SELECT s.source_variant_id FROM catalog_skus s
     WHERE s.product_key = :product_key AND s.suppression_reason IS NULL AND s.suppressed_at IS NULL
     ORDER BY s.source_variant_id, s.sku_key
     LIMIT :cap
"""


def _storefront_variant(raw: Any) -> Optional[str]:
    """A sku's stored variant id as the storefront numbers it (a mirror row spells it `<ext>:<id>`), or None."""
    value = str(raw or "").rsplit(":", 1)[-1]
    return value if re.fullmatch(r"[1-9][0-9]{0,19}", value) else None


async def _known_item_pointer(req: Any, merchant_domain: str, product_key: str,
                              variant_key: Optional[str]) -> tuple[str, str]:
    """Our catalog row as a POINTER (live_link.KNOWN_ITEM): the product page on this store (its canonical host) and the variant to read (the buyer's; else the named sku's; else the product's only one). Never a
    price, currency, stock or variant decision: the live read makes those. No page, or no single variant: refused."""
    row = await database.fetch_one(reap_routes._CART_PRODUCT_SQL,
                                   reap_routes._cart_product_params(product_key, merchant_domain))
    if row is None:
        raise reap_svc.PurchaseRefused("row_not_found", "no catalog row for this merchant and product")
    page = None
    for candidate in await database.fetch_all(_KNOWN_ITEM_PAGES_SQL, {"product_key": product_key}):
        parts = urlsplit(str(candidate["url"] or ""))
        host = (parts.hostname or "").lower()
        handle = parts.path.rstrip("/").removeprefix("/products/")
        # The canonical store host only: the live read proves that host's own page (`onlineStoreUrl`), so a `www.`
        # twin would be read and refused; it is skipped here instead, before any read.
        if (parts.scheme == "https" and host == merchant_domain and agenpaz.policy_host(host) == merchant_domain
                and agenpaz.page_host_ok(host)
                and parts.path.startswith("/products/") and live_link._HANDLE.fullmatch(handle)):
            page = f"https://{host}/products/{handle}"
            break
    if page is None:
        raise reap_svc.PurchaseRefused("row_not_found", "the catalog row names no product page on this store")
    if req.variant_id is not None:
        return page, str(req.variant_id)
    if variant_key is not None:
        sku = await database.fetch_one(reap_routes._CART_SKU_BY_KEY_SQL,
                                       {"product_key": product_key, "variant_key": variant_key})
        variant = _storefront_variant(sku["source_variant_id"]) if sku else None
        if variant is None:
            raise reap_svc.PurchaseRefused("row_variant_unverified", "the named sku names no storefront variant")
        return page, variant
    rows = await database.fetch_all(_KNOWN_ITEM_VARIANTS_SQL,
                                    {"product_key": product_key, "cap": _KNOWN_ITEM_VARIANTS_CAP + 1})
    variants = {_storefront_variant(r["source_variant_id"]) for r in rows}
    if len(rows) > _KNOWN_ITEM_VARIANTS_CAP or len(variants) != 1 or None in variants:
        raise reap_svc.PurchaseRefused("row_variant_ambiguous", "name the variant: the catalog cannot point at one")
    # Only where the read starts: the buyer picks the variant, so the store must sell exactly this one (the caller's
    # `one_variant` check on the live answer), never the catalog's choice among several.
    return page, variants.pop()


async def _known_item_entry(request: Request, context: AgentContext, req: Any, host: str, market: str) -> bool:
    """Whether a create naming our catalog's product_key takes the live path (live_link.KNOWN_ITEM): an AgenPaz agent
    on the link lane, admitted as `_dynamic_link` admits a product link (but the policy header). A market the live
    path does not serve is refused by name (a2a_markets.market_not_supported_refusal, main's one builder, #3168); False
    leaves the create exactly as it was."""
    agent_id = str(context.agent_id)
    if not agenpaz.approved(agent_id) or _link_rail() != "a2a" or not _link_prepare_enabled(agent_id):
        return False
    if live_link.market_currency(market) is None:
        raise (a2a_markets.market_not_supported_refusal("buyer.shipping_address.country", market)
               if req.buyer.shipping_address is not None
               else a2a_markets.market_not_supported_refusal("expected_currency", str(req.expected_currency)))
    return await _dynamic_link(request, context, host, market, entry="known_item")


async def _indexed_link(context: AgentContext, host: str, url: str, market: str, dynamic: bool):
    if not dynamic:
        return await reap_routes._resolve_link_for_agent(context, host, url, market), context
    # Resolve the URL and bind the grant to this exact non-suppressed row. The final
    # priced SKU must agree with it. Never give the agent a global merchant scope.
    key = await reap_routes._resolved_product_key(None, url, market)
    row = await database.fetch_one(reap_routes._CART_PRODUCT_SQL, reap_routes._cart_product_params(key, host))
    seller = row["merchant_id"] if row else None
    await agenpaz.require_seller(host, seller, product_key=key, market=market)
    return key, agenpaz.SellerScope(seller)


async def _eligible_link_store(host: str, domain: str, market: str) -> None:
    if purchasability.is_enforcement_enabled() and not await purchasability.is_purchasable(domain, market):
        raise reap_svc.PurchaseRefused("merchant_not_purchasable")
    await reap_routes._refuse_if_merchant_disabled(merchant_domain=domain, market_country=market)
    if not await tierb_eligibility.is_cart_link_eligible(host, market):
        raise reap_svc.PurchaseRefused("merchant_not_eligible")


def _link_platform_allowed(domain: str, url: str, dynamic: bool) -> bool:
    # New product routes cannot fall through to the legacy indexed Shopify loader.
    path = urlsplit(url).path
    if woo_cart.is_woo_merchant(domain):
        return dynamic and storefront_links.woo_path(url) and storefront_links.enabled("woocommerce")
    if storefront_links.product_page(path) and not path.startswith("/products/"):
        return dynamic and (storefront_links.page_enabled()
                            or (storefront_links.woo_path(url) and storefront_links.enabled("woocommerce"))
                            or storefront_links.enabled("bigcommerce"))
    return True


async def _page_proof(req, host, domain, *, discover=False, absent_since=None):
    """A native API miss and its page proof share one deadline and one caller's store budget."""
    kwargs = {"woo_only": woo_cart.is_woo_merchant(domain)}
    if discover:
        kwargs["discover"] = True
    args = (host, req.product_url, req.variant_id, req.quantity)
    if absent_since is None:
        return await storefront_links.select(*args, **kwargs)
    # The time the miss took counts for all that the page's own check may still do, its picture included.
    token = storefront_links.began.set(storefront_links.began.get() or absent_since)
    try:
        return await storefront_links._within_budget(
            absent_since, storefront_links.select, *args, api_absent=True, **kwargs)
    except asyncio.TimeoutError:
        raise live_link.unverified("store_timeout") from None
    finally:
        storefront_links.began.reset(token)


async def _unseen_link(req: Any, context: AgentContext, host: str, domain: str, market: str,
                       *, dynamic: bool = False, one_variant: bool = False,
                       direct_link: bool = False,
                       us_preview: Optional[shopify_us_preview.Grant] = None,
                       compatibility: Optional[ucp_catalog_first.Compatibility] = None) -> Optional[live_link.Selection]:
    async def native():
        return await _native_link(req, context, host, domain, market, dynamic=dynamic, one_variant=one_variant,
                                  direct_link=direct_link, us_preview=us_preview)

    if dynamic and live_link.any_item() and req.quantity == 1:
        token = storefront_links.began.set(time.monotonic())
        try:
            return await ucp_catalog_first.checked(host, req.product_url, req.variant_id, market, native,
                                                   compatibility=compatibility)
        finally:
            storefront_links.began.reset(token)
    return await native()


async def _native_link(req: Any, context: AgentContext, host: str, domain: str, market: str,
                       *, dynamic: bool, one_variant: bool, direct_link: bool = False,
                       us_preview: Optional[shopify_us_preview.Grant] = None) -> Optional[live_link.Selection]:
    """Pilot only, after routing and (on start) owner replay. No SQL snapshot over a network read.

    `one_variant` (a known item whose buyer named no variant, live_link.KNOWN_ITEM): the buyer picks the variant, so
    the store's live answer must list exactly one variant for sale, the one read, in a whole list (`buyable_ids`:
    every node, whatever its price or currency); otherwise row_variant_ambiguous, right after that one read, before
    anything else is read or written. A page read cannot show that, so it is never taken: refused before it."""
    path = urlsplit(req.product_url).path
    store = live_link.link_source(host, dynamic=dynamic)
    # Under live_link.ANY_ITEM a dynamic link takes the live read whether or not the item is indexed, in any market
    # the live path serves. Store pages other than Shopify's stay US: their carts are built for the US only.
    any_item = dynamic and live_link.any_item()

    async def page_selection(absent_since=None) -> live_link.Selection:
        if one_variant:
            # A store page lists what it chooses to: it cannot show the store sells only this variant.
            raise reap_svc.PurchaseRefused("row_variant_ambiguous",
                                           "name the variant: a page cannot show it is the only one")
        if any_item and market != "US":
            raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        selection = await _page_proof(req, host, domain, absent_since=absent_since)
        agent_id = str(context.agent_id)
        if (not _link_prepare_enabled(agent_id) or not agenpaz.approved(agent_id)
                or not await agenpaz.clear(host) or not storefront_links.enabled(selection.platform)):
            raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        selection.require_fresh()
        await agenpaz.first_sight_passed(host)
        return selection

    if dynamic and "/products/" not in path:
        return await page_selection()
    structured = dynamic and storefront_links.page_enabled() and storefront_links.product_page(path)
    started = time.monotonic()
    if req.variant_id is None:
        # A legacy variant_key belongs to the indexed reader. Dynamic
        # any-item requests must never use the index as a price source.
        if any_item:
            raise reap_svc.PurchaseRefused("row_variant_unverified")
        return None
    if not native_id(req.variant_id):
        # An opaque SKU is never a Shopify variant. A handle probe must positively
        # establish API absence before this URL can enter the non-native reader.
        if (not any_item or not structured or market != "US" or req.quantity != 1 or one_variant
                or not storefront_links.shared_product_path(path)):
            raise reap_svc.PurchaseRefused("row_variant_unverified")
        try:
            await live_link.discover_options(host, req.product_url, market)
        except live_link.StorefrontApiAbsent:
            return await page_selection(started)
        raise reap_svc.PurchaseRefused("row_variant_unverified")
    if structured and (store is None or not live_link._HANDLE.fullmatch(path.removeprefix("/products/"))):
        if any_item or not await live_link._known(live_link.PublicHost(host, True), path.split("/")[2],
                                                  req.variant_id):
            return await page_selection()
    if not store or (market != "US" and not (any_item and live_link.market_currency(market))):
        if any_item:
            # No live read here, and the index never prices this path.
            raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        return None
    if not dynamic:
        await _eligible_link_store(host, domain, market)
    elif not isinstance(store, live_link.PublicHost):
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")

    def require_seller(seller: str) -> None:
        # Dynamic seller identity comes only from the verified Shopify response.
        if not dynamic:
            reap_routes._require_link_seller(context, seller)

    try:
        # A known-item pointer may carry an inferred numeric ID. Only a direct
        # link with its own selected variant can opt in to the US URL proof.
        selected_link = (direct_link and any_item and market == "US" and req.quantity == 1 and not one_variant
                         and {"product_url", "variant_id"} <= req.model_fields_set)
        selection = await live_link.select_unseen(
            store=store, url=req.product_url, variant=req.variant_id, quantity=req.quantity,
            require_seller=require_seller, **({"market": market} if any_item else {}),
            **({"allow_us_url": True, "us_preview": us_preview} if selected_link else {}),
        )
        if one_variant and selection is not None and (
                selection.buyable_ids != frozenset({"gid://shopify/ProductVariant/" + selection.variant_id})):
            raise reap_svc.PurchaseRefused("row_variant_ambiguous", "name the variant: the store sells more than one")
    except live_link.StorefrontApiAbsent:
        if not structured:
            raise
        return await page_selection(started)
    if selection is not None:
        if dynamic:
            if (not agenpaz.approved(str(context.agent_id))
                    or not await agenpaz.clear(host, **({"market": market} if any_item else {}))):
                raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        else:
            await _eligible_link_store(host, domain, market)
        require_seller(selection.store.merchant_id)
        if not _link_prepare_enabled(str(context.agent_id)) or live_link.link_source(host, dynamic=dynamic) != store:
            raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        selection.require_fresh()
        # The first-sight charge still applies. A trial-only proof must never
        # give another account a shared positive verdict for this store.
        if dynamic and not (us_preview is not None and selection.localized_us):
            await agenpaz.first_sight_passed(host, *((market,) if any_item else ()))
    elif any_item:
        # The live read is the only price source on this path: never the index's.
        raise reap_svc.PurchaseRefused("row_variant_unverified")
    return selection


#: Purchases are opened through the gateway: the link preview too (AGENT_PURCHASE_GATEWAY_ONLY). Refused at the door,
#: never deferred: it takes no idempotency key and writes nothing (its snapshot is READ ONLY; the live branch only
#: reads the store), so there is no purchase of the caller's to replay and nothing a refusal could strand.
_GATEWAY_PREPARE_ROUTE = "purchases.prepare"


class LinkPreview(reap_routes.PreparePurchaseSelectionRequest):
    """Only preview can discover options without an exact variant."""
    variant_id: Optional[reap_routes.StrictStr] = None


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


async def _gemini_product_read(request, context, buyer):
    """Never convert the read into a selection, even when purchases are enabled."""
    agent = str(context.agent_id)
    if has_no_merchant_scope(context) or not permits_gemini_read(agent, buyer):
        return _dark()
    try:
        body = json.loads(await request.body(), object_pairs_hook=_unique_fields)
        required = {"purpose", "item_source", "merchant_domain", "product_url", "market_country", "quantity"}
        if (not isinstance(body, dict) or set(body) - {"variant_id"} != required
                or body.pop("purpose") != "product_read" or body["item_source"] != "gemini_review"
                or body["market_country"] != "US" or type(body["quantity"]) is not int or body["quantity"] != 1
                or ("variant_id" in body and not body["variant_id"])):
            return _dark()
        req = LinkPreview.model_validate({**body, "item_source": "cart_link"})
    except (ValueError, TypeError, RecursionError):
        return _dark()
    return await _read_product_only(request, context, req)


async def _read_product_only(request, context, req):
    agent_id = str(context.agent_id)
    if (not product_read.enabled(agent_id) or getattr(context, "purchase_api_key_verified", False) is not True
            or request.headers.getlist(agenpaz.HEADER) != [agenpaz.VERSION]
            or not await door_live_proof.from_gateway(request.headers, state=request.state)):
        return _dark()
    if not a2a_markets.market_enabled(req.market_country) or not live_link.market_currency(req.market_country):
        raise a2a_markets.market_not_supported_refusal("market_country", req.market_country)
    started = time.monotonic()
    scope = store_fetch_budget.enter(agent_id, product_read=True)
    try:
        with promotion_preview.preview(req.product_url):
            result = await product_read.read(req, agent_id)
            product = result.get("product_read")
            if product is None:
                # Several options and no ID. No item was chosen, so no promotion applies to it either.
                logger.info("agent_purchases: product_read outcome=options count=%d elapsed_ms=%d",
                            len(result["product_options"]["variants"]), (time.monotonic() - started) * 1000)
                return JSONResponse(content=result, headers={"Cache-Control": "no-store"})
            result.update(await promotion_preview.enrich(
                product["merchant_domain"], product["market"], product["currency"], product["variant_id"]))
        logger.info("agent_purchases: product_read outcome=readable cached=%s promotion=%s elapsed_ms=%d",
                    "observation_age_seconds" in product, "promotion" in result, (time.monotonic() - started) * 1000)
        return JSONResponse(content=result, headers={"Cache-Control": "no-store"})
    except reap_svc.PurchaseRefused as exc:
        # Only local, closed vocabulary. Never log request fields or the exception detail.
        reason = reap_routes.verification_reason(exc) or (
            exc.reason if exc.reason in {"row_variant_unverified", "seller_identity_unverified", "seller_excluded",
                                         "not_available_on_this_rail", "invalid_request", store_fetch_budget.REASON}
            else "other")
        logger.warning("agent_purchases: product_read outcome=refused reason=%s elapsed_ms=%d",
                       reason, (time.monotonic() - started) * 1000)
        raise
    finally:
        store_fetch_budget.leave(scope)


@contextlib.contextmanager
def _price_check_logged(agent_id: str):
    """One line for each price check of a link, a refused one too: how it ended and which shop system the store runs on.
    So links can be counted by system. Never the link, the store, the item or the buyer.
    WARNING, not INFO: prod drops module-logger INFO."""
    check = {"outcome": "not_available", "reason": "none"}
    with store_system.watched() as seen:
        try:
            yield check
        except reap_svc.PurchaseRefused as exc:
            check.update(outcome="refused", reason=reap_routes.verification_reason(exc) or (
                exc.reason if exc.reason in reap_routes._REFUSAL_STATUS else "other"))
            raise
        except BaseException:
            check["outcome"] = "failed"
            raise
        finally:
            logger.warning("agent_purchases: price_check outcome=%s reason=%s system=%s agent=%s",
                           check["outcome"], check["reason"], store_system.name(seen), agent_id)


@router.post("/prepare", dependencies=[Depends(gateway_channel.require_gateway_channel(
    _GATEWAY_PREPARE_ROUTE, agent_context=Depends(get_agent_context)))])
async def prepare_purchase_link(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(purchase_buyer),
):
    """Preview a selection for the caller's product link.

    No new buyer, attempt, consent, click or payment. The URL is a lookup key. An explicitly
    enabled connected store may supply live product evidence. Create checks everything afresh.
    """
    agent_id = str(context.agent_id)
    limited = agent_rollout.url_pilot(agent_id)
    if limited and (not permits_url(agent_id, agent_user) or is_sandbox()
                    or getattr(context, "purchase_api_key_verified", False) is not True
                    or request.headers.getlist(agenpaz.HEADER) != [agenpaz.VERSION]
                    or not await door_live_proof.from_gateway(request.headers, state=request.state)):
        return _dark()
    try:
        if isolated.gemini_agent(agent_id):
            return await _gemini_product_read(request, context, agent_user)
        purchase_on = _link_prepare_enabled(agent_id)
        go_live_needed = _production_go_live_required(agent_id, agent_user)
        if not go_live_needed and (has_no_merchant_scope(context) or not (purchase_on or product_read.enabled(agent_id))):
            return _dark()
        reap_routes._require_agent_user(agent_user)
        reading = False
        try:
            body = await request.json()
            if limited:
                body = _pilot_link(body, agent_id)
                if not body:
                    return _dark()
            # While reads are disabled preserve the existing extra-field validation.
            requested_read = isinstance(body, dict) and body.get("purpose") == "product_read"
            reading = requested_read and os.getenv(product_read.FLAG) == "1"
            if go_live_needed and requested_read and not reading:
                return _dark()
            if reading:
                if has_no_merchant_scope(context) or not product_read.enabled(agent_id):
                    return _dark()
                del body["purpose"]
            elif not purchase_on:
                if go_live_needed:
                    logger.warning("agent_purchases: prepare refused reason=%s agent=%s", GO_LIVE_REQUIRED, agent_id)
                    raise _go_live_required_refusal()
                return _dark()
            if not limited and not permits(agent_id, agent_user, reading=reading):
                return _dark()
            req = LinkPreview.model_validate(body)
        except (ValueError, TypeError):
            if go_live_needed and not reading:
                logger.warning("agent_purchases: prepare refused reason=%s agent=%s", GO_LIVE_REQUIRED, agent_id)
                raise _go_live_required_refusal() from None
            if not limited and not permits(agent_id, agent_user, reading=reading):
                return _dark()
            raise reap_svc.PurchaseRefused("invalid_request") from None
        if not req.product_url or not re.fullmatch(r"[A-Za-z]{2}", req.market_country):
            raise reap_svc.PurchaseRefused("invalid_request")
        if limited and (req.quantity != 1 or req.market_country != "US"):
            return _dark()
        if reading:
            return await _read_product_only(request, context, req)
        # The request body, ordinary agent credentials and partner registrations cannot
        # opt into the trial. Keep the permission local to this direct preview call.
        us_preview = None
        if (os.getenv(live_link.SELECTED_US_URL) == "preview" and not limited
                and type(agent_user) is OAuthBuyer and agent_user.checkout_scope and agent_user.pilot
                and getattr(context, "purchase_api_key_verified", False) is True):
            us_preview = shopify_us_preview.bind(
                agent_id, agent_user.issuer, agent_user.client_id, agent_user.subject)
        # Only an agent preview opts into advisory discovery. The picker and basket
        # also call _prepare_link_selection but must never wait for a promotion probe.
        with promotion_preview.preview(req.product_url), _price_check_logged(agent_id) as check:
            answer = await _prepare_link_selection(
                context, req, hosted=limited or isinstance(agent_user, OAuthBuyer), request=request,
                us_preview=us_preview)
            if answer.status_code == 200:
                check["outcome"] = "options" if req.variant_id is None else "confirmed"
            return answer
    except reap_svc.PurchaseRefused as exc:
        # Distinguish catalog resolution from live proof failures in production without
        # emitting the URL, seller, product, buyer or upstream response.
        source = getattr(request.state, "dynamic_preview_source", None)
        if source and exc.reason in {"row_not_found", "row_variant_unverified", "seller_identity_unverified"}:
            logger.warning("agent_purchases: dynamic preview refused source=%s reason=%s check=%s",
                           source, exc.reason, reap_routes.verification_reason(exc) or "unspecified")
        if exc.reason == "not_available_on_this_rail":
            return _dark()
        return reap_routes._refused(exc)
    except Exception as exc:  # Driver errors may contain bind values. Never log the raw error.
        logger.warning("agent_purchases: link preparation failed error_type=%s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"error": "selection_unavailable"})



async def _prepare_link_selection(
    context: AgentContext, req: Any, *, hosted: bool = False, door_read: Optional[Mapping[str, Any]] = None,
    request: Optional[Request] = None, selection: bool = False,
    us_preview: Optional[shopify_us_preview.Grant] = None,
) -> JSONResponse:
    """Every store request this preview makes is charged to the caller's agent (store_fetch_budget; no I/O here).
    The purchase-access snapshot is made fresh first, so every gate below reads one at most 30 s old."""
    await purchase_access.ensure_fresh()
    scope = store_fetch_budget.enter(str(context.agent_id))
    try:
        return await _prepare_link_selection_scoped(
            context, req, hosted=hosted, door_read=door_read, request=request, us_preview=us_preview,
            **({"selection": True} if selection else {}))
    finally:
        store_fetch_budget.leave(scope)


async def _prepare_link_selection_scoped(
    context: AgentContext, req: Any, *, hosted: bool = False, door_read: Optional[Mapping[str, Any]] = None,
    request: Optional[Request] = None, selection: bool = False,
    us_preview: Optional[shopify_us_preview.Grant] = None,
) -> JSONResponse:
    """The preview, from the parsed body on: the store gates, the rail choice, the live or indexed selection. Moved out
    of `prepare_purchase_link` unchanged so a product selection's quote (routes/agent_product_selections.py) prices
    the buyer's pick through exactly these checks. 200 with `selection`, or the dark 404; refusals raise.

    `door_read` is ONLY a product selection's (its caller admits it: the internal selection key, the door_live flag);
    the partner preview passes none. Given, the indexed check proves the pick by it (`_checked_cart_selection`), and a
    store price the load accepted as a live quote (`door_quote`, A2A_DOOR_LIVE_QUOTE_ENABLED) is the price answered:
    the one the create will charge (`_a2a_selection_money`)."""
    agent_id = str(context.agent_id)
    merchant_host = req.merchant_domain.lower()
    merchant_domain = reap_routes._merchant_domain_key(merchant_host)
    discovery = isinstance(req, LinkPreview) and "variant_id" not in req.model_fields_set
    if discovery:
        normalized = reap_routes.merchant_item.normalize_product_url(req.product_url, merchant_host)
        if "?" in req.product_url or "#" in req.product_url:
            raise reap_svc.PurchaseRefused("invalid_request")
    else:
        _, _, normalized = reap_routes._product_selector(req, merchant_host)
    _require_link_selector(req, discovery=discovery)
    _require_shared_sku_scope(req, agent_id)
    market = req.market_country.upper()
    currency = a2a_markets.currency_for(market)
    if not a2a_markets.market_enabled(market):
        # THE MARKET REFUSAL'S PLACE (the create's is the same): after the agent and lane dark gates (the lane on for
        # this agent, merchant scope above) and every malformed-request check, and before the store, seller and rail
        # gates (the rail router, the store's eligibility, the seller exclusions below). It reads only the request
        # and `A2A_RAIL_MARKETS`, so it reveals nothing about a store or a seller.
        raise a2a_markets.market_not_supported_refusal("market_country", market)
    if live_link.any_item() and agenpaz.approved(agent_id) and live_link.market_currency(market) is None:
        # live_link.ANY_ITEM, at this path's own call site: a market switched on but not served (its currency is not
        # one the token step reads, a2a_markets.served_markets) is refused by name too, never dark.
        raise a2a_markets.market_not_supported_refusal("market_country", market)
    if not _link_market_enabled(market, currency):
        return _dark()

    link_rail = _link_rail()
    consent = {}
    if hosted:
        # A hosted buyer: the preview names the hosted terms the buyer accepts later on AgenPas.
        version = hosted_terms()
        if not version or link_rail != "a2a":
            return _dark()
        consent = {"consent_version": version, "consent_required": True, "consent_mode": "hosted"}
    # Ask the same policy as an explicit create on the lane's rail. Do this outside the snapshot
    # (the run-condition reader requires it), before resolving any catalog identity.
    # `selection` (live_link.KNOWN_ITEM): a product selection's quote takes the dynamic path as its own entry.
    dynamic = link_rail == "a2a" and await _dynamic_link(
        request, context, merchant_host, market, **({"entry": "selection"} if selection else {}))
    if dynamic:
        merchant_host = _page_host(req)
        if live_link.known_item_live():
            # The picker's door_read (its caller admitted it) is checked, never a second proof: the live read prices.
            _check_rider_read(door_read, admitted=selection, page_url=req.product_url, host=merchant_host,
                              variant=req.variant_id, market=market)
    if not dynamic and not native_id(req.variant_id):
        return _dark()
    if not _link_platform_allowed(merchant_domain, req.product_url, dynamic):
        return _dark()
    route_facts = dict(
        guest_card_allowed=dynamic,
        agent_id=agent_id, merchant_domain=merchant_domain, market_country=market,
        item_source=req.item_source, currency=currency, has_offer_code=False,
        worker_alive=await _a2a_worker_alive(agent_id=agent_id, preferred=link_rail),
    )
    choice = rail_router.choose_rail(
        **route_facts, preferred=link_rail,
        agent_may_run=await _a2a_agent_may_run(route_facts, merchant_host=merchant_host, preferred=link_rail),
    )
    if choice.rail != link_rail:
        return _dark()

    # The live store read (unseen products) is A2A only: the sandbox holds no store credentials.
    if dynamic and request is not None:
        request.state.dynamic_preview_source = "live"

    page_proof = None
    original_pin = shoplazza_identity.store_pin(merchant_host) if discovery else None

    async def native_options():
        nonlocal page_proof
        if not agenpaz.approved(agent_id) or not _link_prepare_enabled(agent_id):
            return _dark()
        path = urlsplit(req.product_url).path
        shared = "/products/" in path.lower()
        use_page = not shared
        started = time.monotonic()
        if shared:
            try:
                options = await live_link.discover_options(merchant_host, req.product_url, market)
            except live_link.StorefrontApiAbsent:
                if not storefront_links.shared_product_path(path) or not storefront_links.page_enabled():
                    raise
                use_page = True
        if use_page:
            if market != "US":
                return _dark()
            item = await _page_proof(req, merchant_host, merchant_domain, discover=True,
                                     absent_since=started if shared else None)
            if not storefront_links.enabled(item.platform) or item.currency != currency:
                return _dark()
            item.require_fresh()
            page_proof = item
            options = {"merchant_domain": merchant_host, "market": market, "currency": item.currency,
                       "product_name": item.product_name, "quantity": 1,
                       "variants": [dict(v) for v in item.variants] if isinstance(item, storefront_links.Options) else [{
                           "variant_id": item.variant_id, "variant_title": item.variant_title, "options": [],
                           "unit_price_minor": item.unit_minor, "currency": item.currency, "available": True}]}
            if shared:
                options["storefront_page"] = True
                if isinstance(item, storefront_links.Options) and item.platform == "formpost":
                    options["option_source"] = "shoplazza_store_ajax"
        # Never publish an unselectable list or advertise a price outside this market's limits.
        variants = options["variants"]
        if (options["currency"] != currency
                or any(v["currency"] != currency or not rail_router.amount_ok(v["unit_price_minor"], currency)
                       for v in variants)):
            return _dark()
        if not any(v["available"] for v in variants):
            # Sold out, or only sold for later. The answer that naming one of these options gets.
            raise live_link.unverified("out_of_stock")
        return options

    if discovery:
        if not dynamic or not live_link.any_item() or req.quantity != 1 or selection:
            return _dark()
        options = await ucp_catalog_first.checked(merchant_host, req.product_url, None, market, native_options)
        if isinstance(options, JSONResponse):
            return options
        if not agenpaz.approved(agent_id) or not await agenpaz.clear(merchant_host, market=market):
            return _dark()

        def preview_allowed():
            if page_proof is not None:
                storefront_links.require_current_preview(merchant_host, page_proof, original_pin)
            return (agenpaz.approved(agent_id) and _link_prepare_enabled(agent_id)
                    and live_link.any_item() and _link_market_enabled(market, currency))

        if not preview_allowed():
            return _dark()
        await agenpaz.first_sight_passed(merchant_host, market)
        if not preview_allowed():
            return _dark()
        return JSONResponse(content={"execution_rail": choice.rail, "options": options},
                            headers={"Cache-Control": "no-store"})
    # Only an opted-in gateway preview of an exact item. Internal quotes and purchase
    # creation never consume or persist this advisory. The header enables no store I/O.
    compatibility = None
    if (dynamic and not selection and live_link.any_item() and req.quantity == 1 and req.variant_id
            and request is not None):
        versions = request.headers.getlist(ucp_catalog_first.COMPATIBILITY_HEADER)
        if versions in (["v1"], ["v2"]):
            compatibility = ucp_catalog_first.Compatibility(version=versions[0])
    live = (await _unseen_link(req, context, merchant_host, merchant_domain, market, dynamic=dynamic,
                               direct_link=isinstance(req, LinkPreview) and not selection,
                               compatibility=compatibility, us_preview=us_preview)
            if link_rail == "a2a" else None)
    # Under live_link.ANY_ITEM a dynamic read is priced in the market's own currency: it must be this purchase's.
    any_item = dynamic and live_link.any_item()
    if live is not None:
        if any_item and live.currency != currency:
            raise reap_svc.PurchaseRefused("row_currency_mismatch")
        if not rail_router.amount_ok(live.unit_minor * live.quantity, currency):
            raise reap_svc.PurchaseRefused("amount_over_limit")
        advisory = {}
        if getattr(live, "localized_us", False) and us_preview is not None:
            # Trial proofs never authorize a cart or promotion probe. Recheck after
            # every asynchronous seller check and immediately before the reply.
            if not hosted or hosted_terms() != consent["consent_version"] or not live_link._us_url_enabled(us_preview):
                raise reap_svc.PurchaseRefused("row_variant_unverified")
            live.require_fresh()
        elif promotion_preview.active():
            advisory = await promotion_preview.enrich(merchant_host, market, currency, live.variant_id)
            # A trial seller can also return the literal URL. Suppress its optional
            # cart check for this buyer even when no localized exception was needed.
            trial_preview = us_preview is not None and market == "US" and req.quantity == 1
            if not trial_preview and cart_check.wanted(request):
                # After the page, never beside it: stores refused the page (429) when both requests arrived together.
                advisory = {**advisory, **await cart_check.check(live, market)}
            live.require_fresh()
        if compatibility is not None and live.variant_id == req.variant_id:
            advisory = {**advisory, **compatibility.advisory(live.platform, live.checkout_path)}
        return JSONResponse(content={**consent, **advisory, "execution_rail": choice.rail, "selection": {
            "item_source": req.item_source, "merchant_domain": merchant_host, "market": market,
            "product_key": live.product_key, "variant_id": live.variant_id, "variant_key": live.variant_key,
            "quantity": live.quantity, "unit_price_minor": live.unit_minor, "currency": currency,
            "product_name": live.product_name, "variant_title": live.variant_title,
            # Under live_link.ANY_ITEM: every live variant, for the buyer's pick (the order re-proves the pick).
            **({"variants": [dict(v) for v in live.variants]} if any_item and live.variants else {}),
        }}, headers={"Cache-Control": "no-store"})

    if dynamic and request is not None:
        request.state.dynamic_preview_source = "catalog"
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if not dynamic:
            await _eligible_link_store(merchant_host, merchant_domain, market)
        product_key, seller_scope = await _indexed_link(context, merchant_host, normalized, market, dynamic)
        await reap_routes._refuse_if_seller_excluded(
            merchant_domain=merchant_domain, market_country=market, product_key=product_key,
        )
        facts, resolved_id, variant_key = await reap_routes._checked_cart_selection(
            context=seller_scope, merchant_host=merchant_host, market=market, product_key=product_key,
            variant_id=req.variant_id, market_currency=currency,
            **({"door_read": door_read} if door_read is not None else {}),
        )
        unit_minor = facts["our_price_minor"]
        door_quote = facts.get("door_quote")
        if door_quote is not None:
            # The create's own money rule (`_a2a_selection_money`): the store's quote, for this variant, in this currency.
            if door_quote.variant_id != resolved_id or door_quote.currency != facts["currency"]:
                raise reap_svc.PurchaseRefused("row_variant_unverified")
            unit_minor = door_quote.quoted_unit_minor()
        if not rail_router.amount_ok(unit_minor * req.quantity, currency):
            raise reap_svc.PurchaseRefused("amount_over_limit")
        if not _link_prepare_enabled(agent_id):
            return _dark()
        selection = {
            "item_source": req.item_source, "merchant_domain": merchant_host, "market": market,
            "product_key": product_key, "variant_id": resolved_id, "variant_key": variant_key,
            "quantity": req.quantity, "unit_price_minor": unit_minor, "currency": currency,
            "product_name": facts.get("product_name"), "variant_title": facts.get("variant_title"),
        }
    # Server-side routing hint for the adapter. Carry that explicit preference on
    # create so a disabled pilot cannot silently fall back to a different provider.
    advisory = (await promotion_preview.enrich(merchant_host, market, currency, resolved_id)
                if choice.rail == "a2a" and promotion_preview.active() else {})
    if choice.rail == "a2a" and cart_check.wanted(request):
        advisory = {**advisory, **cart_check.NOT_CHECKED}  # an indexed item: no live cart is made for it
    return JSONResponse(
        content={**consent, **advisory, "selection": selection, "execution_rail": choice.rail},
        headers={"Cache-Control": "no-store"},
    )


def _delivery_refusal(code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": code, "message": message})


@router.post("/{purchase_id}/delivery-details", dependencies=[Depends(gateway_channel.require_gateway_channel(
    "purchases.delivery_details", agent_context=Depends(get_agent_context)))])
async def add_delivery_details(
    purchase_id: str,
    request: Request,
    response: Response,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(purchase_buyer),
):
    """The email and address the buyer gave in the chat, for their open A2A purchase that waits for them. DARK BY DEFAULT
    (services/payment_orchestration/a2a_delivery_details: AGENPAS_CHAT_DELIVERY_ENABLED, and only while the buyer can see and
    change them on the page). Body: exactly `{"buyer": {"email"?, "shipping_address"?}}`, the create's own block. Fills what
    is missing, never replaces what is there; the same details again are a 200. Calls no rail. No value is answered or logged."""
    if (isinstance(agent_user, OAuthBuyer) and not agent_user.checkout_scope) or not permits(str(context.agent_id), agent_user):
        return _dark()
    if not purchases.is_enabled() or not delivery_details.chat_enabled():
        return _dark()
    agent_id = str(context.agent_id)
    try:
        owner = await _owner_hash(agent_user, agent_id)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - the parser's message can quote the body
            body = None
        buyer = body.get("buyer") if isinstance(body, dict) and set(body) == {"buyer"} else None
        address = buyer.get("shipping_address", {}) if isinstance(buyer, dict) else None
        if (not buyer or set(buyer) - {"email", "shipping_address"} or not isinstance(address, dict)
                or set(address) - set(shipping_capture.ADDRESS_FIELDS)):
            raise reap_svc.PurchaseRefused("invalid_request", "the request body did not validate")
    except reap_svc.PurchaseRefused as exc:
        return reap_routes._refused(exc)
    purchase_id = str(purchase_id or "").strip()
    if not _PURCHASE_ID_RE.fullmatch(purchase_id):
        return reap_routes._not_found()
    try:
        parent = await _parent_for(purchase_id, agent_id, owner)
        if parent is None:
            return reap_routes._not_found()
        if parent["rail"] != "a2a":
            return _delivery_refusal(delivery_details.CHAT_CLOSED, "this purchase does not ask for delivery details")
        rail_id = str(parent["rail_purchase_id"])
        done = await delivery_details.add_from_chat(
            rail_id, agent_id, owner, {**address, **({"email": buyer["email"]} if "email" in buyer else {})})
    except _LedgerUnavailable:
        return _ledger_unavailable()
    except Exception as exc:  # noqa: BLE001 - never the exception's words: they can quote the row or the body
        logger.warning("agent_purchases: delivery details failed error_type=%s", type(exc).__name__)
        return _ledger_unavailable()
    if "field_errors" in done:
        # The app's "already normalised" shape, which ErrorHandlerMiddleware passes through with its status.
        return JSONResponse(status_code=422, content={
            "status": "error", "error": "invalid_delivery_details", "field_errors": done["field_errors"]})
    error = done.get("error")
    if error == "not_found":
        return reap_routes._not_found()
    if error is not None:
        return _delivery_refusal(error, {
            delivery_details.ENDED: "this purchase has ended",
            delivery_details.ALREADY_SET: "this purchase already has other delivery details; the buyer can change them on "
                                          "the checkout page before approving",
            shipping_capture.SHIPPING_COUNTRY_UNSUPPORTED: "delivery to this country is not available now",
        }.get(error, "this purchase does not wait for delivery details any more"))
    if done["added"]:
        # WARNING, not INFO: prod drops module-logger INFO, and this is the audit line. Never a value.
        logger.warning("agent_purchases: delivery details added from the chat purchase=%s", rail_id)
    try:
        view, problem = await _unified_for(parent, agent_id, owner)
    except Exception as exc:  # noqa: BLE001 - it is saved all the same: the agent's next read shows it
        logger.warning("agent_purchases: view failed error_type=%s", type(exc).__name__)
        return _ledger_unavailable()
    if problem is not None:
        return problem
    response.headers["Cache-Control"] = "no-store"
    return {**view, "delivery_details": "added" if done["added"] else "already_saved"}


def _pilot_link(body, agent_id):
    # Both older servers and unconfigured agents reject these wire-only
    # item_source values. Normalize before validation and fingerprinting.
    mode = agent_rollout.profile(agent_id).mode
    if (mode not in agent_rollout.URL_MODES or not isinstance(body, dict)
            or body.get("item_source") != mode):
        return None
    return {**body, "item_source": "cart_link"}


def _url_pilot_body(body):
    """Only the gateway's single US product link. Contact and acceptance stay on the buyer page."""
    return (set(body) == {"merchant_domain", "product_url", "variant_id", "quantity", "item_source",
                          "expected_unit_price_minor", "expected_currency", "idempotency_key",
                          "buyer", "payment_preference"}
            and body["item_source"] == "cart_link" and body["quantity"] == 1
            and body["expected_currency"] == "USD" and bool(body["expected_unit_price_minor"])
            and bool(body["variant_id"]) and bool(body["product_url"])
            and isinstance(body["buyer"], dict) and set(body["buyer"]) == {"consent_version"}
            and body["payment_preference"] == {"rail": "a2a", "source": "link_policy"})


#: Purchases are opened through the gateway (utils/purchase_gateway_channel.py, dial AGENT_PURCHASE_GATEWAY_ONLY).
#: Deferred on this create: its refusal waits for the replay lookup, so a direct caller's retry still replays.
_GATEWAY_ROUTE = "purchases.create"


@router.post("", dependencies=[Depends(gateway_channel.require_gateway_channel(
    _GATEWAY_ROUTE, agent_context=Depends(get_agent_context), defer_for_replay=True))])
async def create_purchase(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(purchase_buyer),
):
    """Open a purchase on the rail the router picks. MAKES NO RAIL CALL.

    ── A RETRY IS ANSWERED BEFORE THE DOOR'S DIALS ───────────────────────────────────────────

    While the door is dark, a same-key same-body retry of a purchase the caller already opened (on
    either rail) still REPLAYS it, read-only, with the answer it gets while the door is on; a changed
    body under the caller's own key is still the 409 that names its purchase. Answering those "not
    available" told a retrying client nothing exists while the purchase went on: a client that then
    mints a new key, or sends the buyer elsewhere, can buy twice. Every other request (a new attempt,
    a malformed body, a missing end user, another buyer's key, a refusal tombstone) is the dark 404,
    unchanged, so a dark door is still no probe.
    """
    # Both dials: a purchase this door opens is read through the unified ledger (an A2A purchase has no
    # other read), so the door is dark while the ledger is. Decided first, answered after the key lookup:
    # nothing past the lookup runs while it is set.
    door_dark = not rail_router.is_enabled() or not purchases.is_enabled()
    try:
        agent_user_ref = reap_routes._require_agent_user(agent_user)
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 - the parser's message can quote the body
            raise reap_svc.PurchaseRefused("invalid_request", "the request body is not JSON")
        if not isinstance(payload, dict):
            raise reap_svc.PurchaseRefused("invalid_request", "the request body must be an object")
        agent_id = str(context.agent_id)
        limited = agent_rollout.url_pilot(agent_id)
        if limited:
            payload = _pilot_link(payload, agent_id)
            if not payload or not url_identity(agent_id, agent_user) or not _url_pilot_body(payload):
                return _dark()
        try:
            req = CreatePurchaseRequest.model_validate(payload)
        except ValidationError:
            # The pydantic error can quote the buyer's address: never forwarded, never logged.
            raise reap_svc.PurchaseRefused("invalid_request", "the request body did not validate")
        # The preference model intentionally ignores extra fields on historical requests.
        preference = payload.get("payment_preference")
        link_policy = isinstance(preference, dict) and preference.get("source") == "link_policy"
        preferred = req.payment_preference.rail if req.payment_preference else None
        hosted = limited or isinstance(agent_user, OAuthBuyer)
        if hosted and not (link_policy and preferred == "a2a" and req.product_url
                           and req.item_source == "cart_link" and not req.magento_checkout
                           and (req.buyer.email is None) == (req.buyer.shipping_address is None)):
            # A signed-in buyer's start carries the whole contact, or none of it (AgenPas then asks the buyer).
            # With capture off, a start with none is the replay-only case just below: never a fresh start.
            return _dark()
        capture = shipping_capture.capture_enabled()
        capture_replay_only = not capture and (req.buyer.email is None or req.buyer.shipping_address is None)
        if capture_replay_only:
            # A hosted shipping request can lose its create response just before capture
            # closes. Allow the normal owner + fingerprint lookup, never a fresh start.
            if not (link_policy and preferred == "a2a" and req.item_source == "cart_link" and req.product_url):
                raise reap_svc.PurchaseRefused("invalid_request", "the request body did not validate")
            door_dark = True

        async def owner_of(agent_id: str) -> str:
            owner = await resolve_agent_user_ref_hash(agent_id, agent_user_ref)
            if not owner:
                raise reap_svc.PurchaseRefused("agent_user_required")
            return owner

        return await _create_attempt(
            request=request, context=context, req=req, link_policy=link_policy, preferred=preferred, capture=capture,
            capture_replay_only=capture_replay_only, door_dark=door_dark, owner_of=owner_of, hosted=hosted,
            purchase_endpoint=True, buyer_identity=agent_user,
            reap_handoff=lambda: reap_routes.start_reap_purchase(request, context, agent_user),
        )
    except reap_routes._PurchasePersistenceUnavailable:
        return JSONResponse(status_code=503, content={"error": "checkout_outcome_unknown"})
    except reap_svc.PurchaseRefused as exc:
        # A refusal before (or at) the key lookup, for a request the gateway-only gate deferred: the 403, unless it is
        # the conflict naming the caller's own purchase.
        gateway_channel.settle_deferred(
            request, route=_GATEWAY_ROUTE, callers_purchase=_names_the_callers_purchase(exc))
        if exc.reason == GO_LIVE_REQUIRED and not door_dark:
            return reap_routes._refused(exc)
        if (door_dark or not permits_url(str(context.agent_id), agent_user)) and not _names_the_callers_purchase(exc):
            # Dark: every refusal but the caller's own conflict is the dark door's one answer.
            return _dark()
        return reap_routes._refused(exc)


async def _create_attempt(**kwargs: Any) -> JSONResponse:
    """Every store request this create makes is charged to the caller's agent (store_fetch_budget; no I/O here).
    The purchase-access snapshot is made fresh first, so every gate below reads one at most 30 s old."""
    await purchase_access.ensure_fresh()
    scope = store_fetch_budget.enter(str(kwargs["context"].agent_id))
    try:
        return await _create_attempt_scoped(**kwargs)
    finally:
        store_fetch_budget.leave(scope)


async def _create_attempt_scoped(
    *, request: Request, context: AgentContext, req: CreatePurchaseRequest, link_policy: bool, preferred: Optional[str],
    capture: bool, capture_replay_only: bool, door_dark: bool,
    owner_of: Callable[[str], Awaitable[str]], reap_handoff: Callable[[], Awaitable[JSONResponse]],
    buyer_identity: Optional[AgentUserContext] = None,
    hosted: bool = False, door_read_admitted: bool = False, purchase_endpoint: bool = False, selection: bool = False,
) -> JSONResponse:
    """The create's attempt, from the parsed body on: the normalisation, the key lookup, every dial and gate, the rail
    choice and the open. Moved out of `create_purchase` unchanged so a product selection's approve
    (routes/agent_product_selections.py) opens its purchase through exactly these checks. The two things a caller
    supplies: `owner_of(agent_id)`, the buyer's owner hash (create: from the buyer's JWT; a selection: the hash stored
    when the partner created it), and `reap_handoff()`, the answer when the Reap route owns the attempt (create: the
    Reap route on this request; a selection: refused). Refusals raise `PurchaseRefused`; the caller answers them.

    `door_read_admitted`: the caller itself authenticated where `req.door_read` came from (a product selection's
    approve: the AgenPas server, over the internal selection key), so it stands in for `door_live_proof.from_gateway`.
    The door_live flag and a named `variant_id` are still required, and the read is still checked field by field."""
    # THE REAP ROUTE'S NORMALISATION, IN ITS ORDER, so the fingerprint below is byte-for-byte the
    # one the Reap route computes for the same body: one key is one attempt on either rail.
    consent_version = reap_routes._consent_version(req.buyer.consent_version)
    offer_code = reap_routes._offer_code(req.offer_code)
    merchant_host = reap_routes._identifier(req.merchant_domain, "merchant_domain", max_chars=255).lower()
    merchant_domain = reap_routes._merchant_domain_key(merchant_host)
    product_key, hashed_product, product_url = reap_routes._product_selector(req, merchant_host)
    # New opaque IDs have no legacy key. Bind the exact page including case, www and final slash.
    # Preserve every pre-existing numeric fingerprint, including a retry after the lane closes.
    if req.product_url and req.variant_id is not None and not native_id(req.variant_id):
        hashed_product = "product_url:v2:" + req.product_url
    if capture_replay_only:
        _require_link_selector(req)
    variant_key, hashed_variant = reap_routes._variant_selector(req)
    # The market is the address's country. NEVER A DEFAULT: with no address (capture on) it is the one
    # market of the purchase's own currency, and with no such market the purchase is refused by name. A
    # request the router hands to Reap is refused there by Reap's own model, which needs the address.
    if req.buyer.shipping_address is not None:
        market_country = purchasability.normalize_market(req.buyer.shipping_address.country)
        if market_country is None:
            raise reap_svc.PurchaseRefused("invalid_address", "country must be two letters")
    else:
        market_country = shipping_capture.market_for_currency(req.expected_currency, _purchase_market_currency())
        if market_country is None:
            raise reap_svc.PurchaseRefused(
                shipping_capture.SHIPPING_MARKET_UNKNOWN, "no shipping address and no currency naming one market")
    agent_id = str(context.agent_id)
    owner = await owner_of(agent_id)
    idempotency_key = reap_routes._identifier(req.idempotency_key, "idempotency_key", max_chars=128)
    shipping_address = (
        reap_routes._buyer_address_for_client(req.buyer) if req.buyer.shipping_address is not None else {})
    buyer_email = str(req.buyer.email or "").strip()
    return_url = str(req.return_url or "").strip() or reap_routes._default_return_url()
    stated_method = reap_routes._stated_method(req)
    request_hash = reap_routes._request_hash(
        merchant_domain=merchant_domain, product_key=hashed_product, variant_key=hashed_variant,
        quantity=int(req.quantity), email=buyer_email, shipping_address=shipping_address,
        return_url=return_url, item_source=req.item_source, offer_code=offer_code,
        expected_unit_price_minor=req.expected_unit_price_minor, expected_currency=req.expected_currency,
        magento_checkout=req.magento_checkout.model_dump(mode="json") if req.magento_checkout else None,
        payment_method=stated_method,
    )

    # THE KEY FIRST. Raises `idempotency_conflict` when this key was used for a different body.
    replayed = await reap_routes._replayed_purchase_id(
        agent_id=agent_id, agent_user_ref_hash=owner, idempotency_key=idempotency_key, request_hash=request_hash)
    # GATEWAY-ONLY, settled HERE, after the key lookup and before every dial: a request without the gateway's
    # identity (enforce) gets the purchase its own key opened, answered as any replay is (a Reap replay records
    # the consent again), and opens nothing (utils/purchase_gateway_channel.py).
    gateway_channel.settle_deferred(request, route=_GATEWAY_ROUTE, callers_purchase=bool(replayed))
    # A revoked pilot may recover its original key. Never record fresh
    # consent, issue a click or open another purchase on this path.
    if purchase_endpoint:
        if isinstance(buyer_identity, OAuthBuyer) and not buyer_identity.checkout_scope:
            return _dark()
        permitted = permits_url(agent_id, buyer_identity)
    else:
        permitted = agent_rollout.stored_owner(agent_id, owner)
    if not permitted:
        if (not replayed and purchase_endpoint and not door_dark and preferred != "reap"
                and _production_go_live_required(agent_id, buyer_identity)):
            logger.warning("agent_purchases: create refused reason=%s agent=%s", GO_LIVE_REQUIRED, agent_id)
            raise _go_live_required_refusal()
        return await _replay_while_dark(replayed, item_source=req.item_source, agent_id=agent_id, owner=owner)
    if door_dark:
        if capture_replay_only and not (replayed and replayed.startswith("ap_")):
            return _dark()
        return await _replay_while_dark(replayed, item_source=req.item_source, agent_id=agent_id, owner=owner)
    if replayed and replayed.startswith("rp_"):
        # The original is a Reap purchase: the Reap route replays it (and records the consent).
        return await reap_handoff()
    if replayed and replayed.startswith("ap_"):
        return await _a2a_accepted(replayed, agent_id, owner)
    if replayed and replayed.startswith("sp_"):
        return await _shop_pay_accepted(replayed, agent_id, owner)
    if replayed:
        # A key naming a purchase on no rail this door opens is never answered as another rail's purchase.
        logger.warning("agent_purchases: replay names a rail this door does not open agent=%s", agent_id)
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")

    if agent_rollout.url_pilot(agent_id) and (
            not hosted or not purchase_endpoint or market_country != "US" or is_sandbox()
            or getattr(context, "purchase_api_key_verified", False) is not True
            or request.headers.getlist(agenpaz.HEADER) != [agenpaz.VERSION]
            or not await door_live_proof.from_gateway(request.headers, state=request.state)):
        return _dark()
    if hosted:
        # Check only new attempts. Rotating the offered terms must never strand a replay.
        if consent_version != hosted_terms() or req.buyer.consent_version != consent_version:
            raise reap_svc.PurchaseRefused("consent_required")
        request.state.hosted_terms = consent_version
    if req.expected_unit_price_minor is None:
        # A new attempt binds the money the buyer was shown (the Reap route's rule). Refused BEFORE
        # the router, so its answer cannot be told apart by whether the merchant is on a rail's list.
        raise reap_svc.PurchaseRefused(
            "invalid_request", "expected_unit_price_minor and expected_currency are required")
    # A NEW attempt writes a key row, which holds only a keyed fingerprint: with no key configured,
    # 503 `request_fingerprint_unavailable` here, before the router and any write on either rail.
    reap_routes._require_keyed_fingerprint(request_hash)
    # Migration 333's starter caps (services/payment_orchestration/starter_caps.py): a newly approved agent's daily
    # order count and spend. New attempts only (a replay returned above), before the router and any write. No read
    # at all for an agent the caps do not apply to (sandbox, not approved in the table, caps lifted, or on
    # A2A_RAIL_PILOT_AGENT_IDS). Checked again at the write (starter_caps.recheck_at_write).
    await starter_caps.enforce(agent_id, unit_minor=req.expected_unit_price_minor, quantity=req.quantity,
                               currency=str(req.expected_currency or ""))
    # Only new attempts reach here. Never require a fresh preview or a live pilot to
    # recover an existing purchase. This policy adds restrictions to normal admission.
    if (link_policy and live_link.any_item() and agenpaz.approved(agent_id) and preferred == _link_rail()
            and req.item_source == "cart_link" and product_url and _link_prepare_enabled(agent_id)
            and live_link.market_currency(market_country) is None):
        # Under live_link.ANY_ITEM: a market the live path does not serve, from the address (two letters) or the
        # currency, is refused by name, after the key lookup (a retry replays), before any read or write.
        _require_link_selector(req)
        raise (a2a_markets.market_not_supported_refusal("buyer.shipping_address.country", market_country)
               if req.buyer.shipping_address is not None
               else a2a_markets.market_not_supported_refusal("expected_currency", str(req.expected_currency)))
    if link_policy and (
        preferred != _link_rail() or req.item_source != "cart_link" or not product_url
        or not _link_prepare_enabled(agent_id)
        or (a2a_markets.market_enabled(market_country)
            and not _link_market_enabled(market_country, req.expected_currency))
    ):
        if (preferred == _link_rail() and req.item_source == "cart_link" and product_url
                and _production_go_live_required(agent_id, buyer_identity)):
            logger.warning("agent_purchases: create refused reason=%s agent=%s", GO_LIVE_REQUIRED, agent_id)
            raise _go_live_required_refusal()
        return _dark()
    if link_policy:
        _require_link_selector(req)
        _require_shared_sku_scope(req, agent_id)
        if not a2a_markets.market_enabled(market_country):
            # A market not on, from the address (two letters, checked above) or from the currency: refused by name.
            # THE MARKET REFUSAL'S PLACE (prepare's is the same): after the key lookup (a retry replays), the agent
            # and lane dark gates (the lane's rail, item source and URL, the lane on for this agent, just above) and
            # every malformed-request check; before the store, seller and rail gates (the Magento evidence, the rail
            # router, the store's eligibility, the seller exclusions below) and any read or write. It reads only the
            # request and `A2A_RAIL_MARKETS`, so it reveals nothing about a store or a seller.
            raise (a2a_markets.market_not_supported_refusal("buyer.shipping_address.country", market_country)
                   if req.buyer.shipping_address is not None
                   else a2a_markets.market_not_supported_refusal("expected_currency", str(req.expected_currency)))
    # A STATED PAYMENT METHOD (dark: payment_programs.ENABLED_ENV; off, every one is refused: a purchase that dropped it
    # without a word opened the wrong card page for a buyer who had said Mastercard, 2026-12-24). Refused here when
    # nothing that is on takes it, or the rail the request names (a product link's too) does not: after the key lookup
    # (a retry replays) and the lane's dark gates, before any read of a store or a rail. It reads only the request and
    # our own table, so it says nothing about a store.
    if stated_method and not payment_programs.enabled():
        raise reap_routes._payment_method_refusal(stated_method, [])
    method_rails = payment_programs.rails_for(stated_method, req.expected_currency) if stated_method else None
    held_to = preferred  # the rail this request is held to, whatever it states (the caller's or the link lane's)
    if method_rails is not None:
        if preferred is None and stated_method == payment_programs.SHOP_PAY:
            preferred = "shop_pay"  # a wallet that is a rail of its own: stating it IS the explicit choice (router rule 6)
        if not method_rails or (preferred is not None and preferred not in method_rails):
            instead = payment_programs.available(rail=held_to, but=stated_method, currency=req.expected_currency)
            if rail_router.shop_pay_unavailable_reason(
                    agent_id=agent_id, merchant_domain=merchant_domain, market_country=market_country,
                    item_source=req.item_source, currency=str(req.expected_currency or ""), worker_alive=True,
                    has_offer_code=offer_code is not None) is not None:
                instead = [m for m in instead if m != payment_programs.as_stated(payment_programs.SHOP_PAY)]
            raise reap_routes._payment_method_refusal(stated_method, instead)
    magento_refusals = None
    if req.magento_checkout:
        if not magento_acceptance.preflight_enabled() or not req.buyer.shipping_address:
            raise reap_svc.PurchaseRefused("not_available_on_this_rail")
        try:
            magento_refusals = await magento_acceptance.checkout_refusals(
                req.magento_checkout, host=merchant_host, market=market_country,
                currency=req.expected_currency, can_access=context.can_access_merchant,
            )
        except Exception as exc:
            logger.warning("Magento partner evidence unavailable error_type=%s", type(exc).__name__)
            raise reap_svc.PurchaseRefused("not_available_on_this_rail") from None
    # live_link.KNOWN_ITEM: a product selection's approve is a dynamic entry of its own (`selection`), and a create
    # naming our catalog's product_key enters the live path with the row as a pointer (`known_item`).
    selection_entry = selection and live_link.known_item_live()
    dynamic = ((purchase_endpoint or selection_entry) and link_policy and preferred == "a2a" and
               await _dynamic_link(request, context, merchant_host, market_country,
                                   **({"entry": "selection"} if selection_entry else {})))
    if dynamic:
        merchant_host = _page_host(req)
    # After owner replay, before routing, never hand a page SKU to any legacy or static loader.
    if req.variant_id is not None and not native_id(req.variant_id) and not dynamic:
        return _dark()
    known_item = (not dynamic and purchase_endpoint and not link_policy and product_url is None
                  and product_key is not None and req.item_source == "cart_link" and not req.magento_checkout
                  and live_link.known_item_live()
                  and await _known_item_entry(request, context, req, merchant_host, market_country))
    if link_policy and not _link_platform_allowed(merchant_domain, req.product_url, dynamic):
        return _dark()

    async def decide(preferred: Optional[str], method_rails: Optional[Tuple[str, ...]]) -> rail_router.RailChoice:
        if known_item and method_rails is not None:
            method_rails = tuple(rail for rail in method_rails if rail == "a2a")  # the live path is that rail's alone
        # Reap asked first is Reap taken (the router has no filter for it): no other rail's reads are paid for.
        reads_for = preferred or ("reap" if method_rails and method_rails[0] == "reap" else None)
        route_facts = dict(
            guest_card_allowed=dynamic or known_item,
            agent_id=agent_id, merchant_domain=merchant_domain, market_country=market_country,
            item_source=req.item_source, currency=str(req.expected_currency or ""),
            worker_alive=(False if req.magento_checkout
                          else await _a2a_worker_alive(agent_id=agent_id, preferred=reads_for)),
            has_offer_code=offer_code is not None,
        )
        return rail_router.choose_rail(
            **route_facts, preferred=preferred, magento_refusals=magento_refusals, method_rails=method_rails,
            agent_may_run=await _a2a_agent_may_run(route_facts, merchant_host=merchant_host, preferred=reads_for),
            shop_pay_worker_alive=await _shop_pay_worker_alive(agent_id=agent_id, preferred=preferred),
        )

    choice = await decide(preferred, method_rails)
    if link_policy:
        if choice.rail != _link_rail():
            return _dark()
        # Policy pinned this rail, not the buyer. Preserve that distinction in the ledger.
        choice = rail_router.RailChoice(
            rail=choice.rail, basis="orchestrator_selected_rail",
            dropped={("a2a" if choice.rail == "reap" else "reap"): "link_policy"},
        )
    if stated_method:
        choice = replace(choice, stated_method=stated_method)
    if choice.refusal == payment_programs.NOT_AVAILABLE or (
            choice.rail is None and stated_method == payment_programs.SHOP_PAY and held_to is None):
        # Offered instead: only what THIS request could be paid with, asked the way a create stating it would be (the
        # rails' own reads, on this refusal only; nothing is written).
        logger.warning("agent_purchases: stated payment method not available agent=%s reason=%s dropped=%s",
                       agent_id, choice.refusal, choice.dropped)
        instead = []
        for method in payment_programs.available(
                rail=held_to, but=stated_method, currency=req.expected_currency):
            other = payment_programs.stated_method(method)
            asked = held_to or ("shop_pay" if other == payment_programs.SHOP_PAY else None)
            if (await decide(asked, payment_programs.rails_for(other, req.expected_currency))).rail is not None:
                instead.append(method)
        raise reap_routes._payment_method_refusal(stated_method, instead)
    if known_item and choice.rail != "a2a":
        # The live path is the A2A rail's; no other rail may price a known item from the catalog instead.
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")
    if choice.rail == "reap":
        # The Reap route writes this purchase's parent row. The decision travels to it on the
        # request's server-side state (nothing a caller sends reaches `request.state`), so the
        # parent says the router chose Reap and why the other rail was dropped. Set ONLY here, for
        # a request the router decided just now (the two other hand-overs in this function, a
        # replay and a lost key race, carry none). The Reap route stores it only on a purchase
        # THIS request opens: if the request then loses its key to an earlier one inside that
        # route, it answers with that purchase and gives it at most a neutral `backfill` parent,
        # never this decision. Best-effort, like the parent row itself
        # (`reap_routes._record_purchase_parent`).
        request.state.purchase_routing = rail_router.decision_record(choice, market_country=market_country)
        return await reap_handoff()
    if choice.rail is None:
        # WARNING, not INFO: prod drops module-logger INFO, and an operator needs to see why.
        logger.warning("agent_purchases: explicit rail refused agent=%s reason=%s", agent_id, choice.refusal)
        if choice.refusal == "agent_not_in_pilot" and _production_go_live_required(agent_id, buyer_identity):
            raise _go_live_required_refusal()
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")
    if choice.rail == "shop_pay":
        # ADR-036: taken only on an explicit choice, every router filter passing (its worker's heartbeat included).
        # Verified gateway door read pass-through is gated behind PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED (default off).
        shop_pay_door_read_from_gateway = (
            not dynamic and req.item_source == "cart_link"
            and req.door_read is not None and req.variant_id is not None
            and door_live_proof.rails_quote_enabled()
            and (door_read_admitted or await door_live_proof.from_gateway(request.headers, state=request.state)))
        try:
            return await _open_shop_pay_purchase(
                req=req, agent_id=agent_id, owner=owner, merchant_host=merchant_host,
                merchant_domain=merchant_domain, product_key=product_key, product_url=product_url,
                variant_key=variant_key, market_country=market_country, consent_version=consent_version,
                idempotency_key=idempotency_key, request_hash=request_hash, choice=choice, request=request,
                **({"door_read_from_gateway": True} if shop_pay_door_read_from_gateway else {}),
            )
        except _LostKeyRace:
            # A concurrent request with this key opened a Reap purchase first: Reap replays it.
            return await reap_handoff()
    if choice.rail != "a2a":
        # EXPLICIT, NOT A FALL-THROUGH: only the A2A rail is opened below; any other rail is refused by name.
        logger.warning("agent_purchases: rail %s is not opened by this door agent=%s", choice.rail, agent_id)
        raise reap_svc.PurchaseRefused("not_available_on_this_rail")
    if not a2a_markets.market_enabled(market_country):
        # THE A2A RAIL'S MARKETS ARE SWITCHED ON ONE BY ONE, in code (not only by the router's merchant list):
        # a market not on (`A2A_RAIL_MARKETS`, the US only by default), from the address or the currency, is
        # refused by name on this rail.
        # The refusal names the markets that ARE on (our own codes, never a request value), so the agent can tell
        # the buyer where this route ships instead of guessing.
        refused = reap_svc.PurchaseRefused(
            shipping_capture.SHIPPING_COUNTRY_UNSUPPORTED, "the A2A rail does not ship to this market")
        refused.markets = tuple(sorted(a2a_markets.enabled_markets()))
        raise refused
    # A store's live read counts only from the gateway itself (services/a2a_door_live_proof.py `from_gateway`):
    # asked only while its flag is on and a read naming a variant was sent; anything else, no read at all.
    # Never on a dynamic AgenPaz attempt: it is admitted and priced by its own live checks, not a door read.
    door_read_from_gateway = (
        not dynamic and req.door_read is not None and req.variant_id is not None and door_live_proof.enabled()
        and (door_read_admitted or await door_live_proof.from_gateway(request.headers, state=request.state)))
    try:
        opened = await _open_a2a_purchase(
            link_policy=link_policy,
            req=req, context=context, owner=owner, merchant_host=merchant_host, merchant_domain=merchant_domain,
            product_key=product_key, product_url=product_url, variant_key=variant_key, market_country=market_country,
            consent_version=consent_version, buyer_email=buyer_email, shipping_address=shipping_address,
            idempotency_key=idempotency_key, request_hash=request_hash, choice=choice, capture=capture,
            door_read_from_gateway=door_read_from_gateway, request=request, dynamic=dynamic,
            direct_link=purchase_endpoint and not selection and link_policy,
            **({"known_item": True} if known_item else {}),
            **({"rider_admitted": await _rider_admitted(request, req, door_read_admitted)}
               if (dynamic or known_item) and live_link.known_item_live() else {}),
        )
    except _LostKeyRace:
        # A concurrent request with this key opened a Reap purchase first: Reap replays it.
        return await reap_handoff()
    if purchase_endpoint and opened.status_code == 202:
        # Settled in the chat: the buyer's open item page for this product is closed (off by default; never raises).
        await selection_chat.close_open_pages(agent_id=agent_id, agent_user_ref_hash=owner, product=product_url)
    return opened


_SHOP_PAY_CLICK_SURFACE = "shop_pay_cart_link"


async def _open_shop_pay_purchase(
    *, req: CreatePurchaseRequest, agent_id: str, owner: str, merchant_host: str, merchant_domain: str,
    product_key: Optional[str], variant_key: Optional[str], market_country: str, consent_version: str,
    idempotency_key: str, request_hash: str, choice: "rail_router.RailChoice", product_url: Optional[str] = None,
    door_read_from_gateway: bool = False, request: Request,
) -> JSONResponse:
    """The Shop Pay rail's create (ADR-036): the A2A create's merchant and item checks, in its order, then one durable
    unit (the purchase and its key). STORES NO BUYER CONTACT: the rail keeps no email, phone or address (the store
    reads the address from the buyer's Shop wallet; the owner's 2026-12-10 rule). The body's contact, when given, is
    only what the key's fingerprint and the market were read from. Refusals raise `PurchaseRefused`; nothing is
    written before them. MAKES NO STORE CALL: the worker asks the buyer to sign in to Shop first."""
    if purchasability.is_enforcement_enabled():
        if not await purchasability.is_purchasable(merchant_domain, market_country):
            raise reap_svc.PurchaseRefused(
                "merchant_not_purchasable", "no fresh positive purchasability fact for this domain and market")
    await reap_routes._refuse_if_merchant_disabled(merchant_domain=merchant_domain, market_country=market_country)
    if not await tierb_eligibility.is_cart_link_eligible(merchant_host, market_country):
        raise reap_svc.PurchaseRefused("merchant_not_eligible")
    if product_key is None:
        product_key = await reap_routes._resolved_product_key(None, product_url, market_country)
    await reap_routes._refuse_if_seller_excluded(
        merchant_domain=merchant_domain, market_country=market_country, product_key=product_key)
    if req.variant_id is not None:
        variant_key = await reap_routes._resolve_selected_variant_key(
            merchant_domain=merchant_host, product_key=product_key,
            variant_id=req.variant_id, market_country=market_country)
    reap_routes._refuse_named_placeholder(variant_key, product_key)
    door = ({"door_read": req.door_read}
            if door_read_from_gateway and req.door_read is not None and req.variant_id is not None
            and req.item_source == "cart_link" and door_live_proof.rails_quote_enabled() else {})
    facts, seller_ref, variant_id, seed_kind = await reap_routes._load_cart_link_item(
        merchant_domain=merchant_host, product_key=product_key, variant_key=variant_key, market_country=market_country,
        market_currency=a2a_markets.currency_for(market_country), **door)
    reap_routes._require_selected_variant(variant_id, req.variant_id)
    unit_minor, currency, quote = door_live_proof.resolve_unit_minor(facts, variant_id=variant_id)
    if type(unit_minor) is not int or unit_minor != req.expected_unit_price_minor or currency != req.expected_currency:
        raise reap_svc.PurchaseRefused("price_changed", "the selected offer money changed")
    if not rail_router.amount_ok(unit_minor * int(req.quantity), currency):
        raise reap_svc.PurchaseRefused("amount_over_limit", "the total is not an amount this rail can take")

    # MINTED HERE, NEVER THE CALLER'S: the click that attributes the order, and the cart link the worker reads the
    # variant and quantity from (shop_pay_rail_worker._variant_line).
    click_id = new_click_id()
    cart_url = build_shopify_cart_permalink(
        shop_domain=merchant_host, variant_id=variant_id, click_id=click_id,
        quantity=int(req.quantity), country=market_country,
    )
    if cart_url is None:
        raise reap_svc.PurchaseRefused("row_variant_unverified")
    # THE SHOP PAY OPEN POINT, gateway-only: an unverified request (enforce) opens nothing here either, before the
    # click, the purchase and the key (the A2A open point's rule, `_commit_a2a_selection`).
    gateway_channel.refuse_at_open_point(request, route=_GATEWAY_ROUTE)
    await issue_click(IssuedClick(
        click_id=click_id, surface=_SHOP_PAY_CLICK_SURFACE, commerce_surface=_SHOP_PAY_CLICK_SURFACE,
        source_channel="agent", agent_id=agent_id, merchant_id=seller_ref,
        destination_url=cart_url, dest_domain=merchant_host,
        context={"seller_ref": seller_ref, "seed_kind": seed_kind, "item_source": "cart_link",
                 "product_key": product_key, "variant_key": variant_key, "rail": "shop_pay",
                 **({"price_source": "door_live", "catalog_unit_minor": facts["our_price_minor"],
                     "quoted_unit_minor": unit_minor, "quoted_at": quote.read_at.isoformat()} if quote else {})},
    ))

    try:
        async with database.transaction():
            if not IS_POSTGRES:
                await database.execute("UPDATE reap_agentic_purchase_keys SET purchase_id=purchase_id WHERE 0=1")
            # The starter caps again, at the write, under the agent's lock (starter_caps.py: parallel creates).
            await starter_caps.recheck_at_write(agent_id, unit_minor=unit_minor, quantity=int(req.quantity),
                                                currency=currency)
            await _refuse_if_in_progress(agent_id, owner, merchant_domain=merchant_host, checkout_url=cart_url,
                                         product_key=product_key, variant_title=facts.get("variant_title"))
            row = await sp_ledger.create_purchase(
                agent_id=agent_id, agent_user_ref_hash=owner, merchant_domain=merchant_host, checkout_url=cart_url,
                market=market_country, currency=currency, our_price_minor=unit_minor, quantity=int(req.quantity),
                product_key=product_key, product_name=facts.get("product_name"),
                variant_title=facts.get("variant_title"), consent_version=consent_version,
            )
            winner = await reap_routes._claim_idempotency_key(
                agent_id=agent_id, agent_user_ref_hash=owner, idempotency_key=idempotency_key,
                purchase_id=row["id"], request_hash=request_hash)
            if winner != row["id"]:
                raise _LostKeyRace(winner)
        purchase_id = row["id"]
    except _LostKeyRace as lost:
        if lost.winner.startswith("rp_"):
            raise
        if lost.winner.startswith("ap_"):
            return await _a2a_accepted(lost.winner, agent_id, owner)
        if lost.winner.startswith("sp_"):
            return await _shop_pay_accepted(lost.winner, agent_id, owner)
        logger.warning("agent_purchases: a lost key race names a rail this door does not open agent=%s", agent_id)
        raise reap_svc.PurchaseRefused("not_available_on_this_rail") from None
    except reap_svc.PurchaseRefused:
        raise
    except ValueError:
        logger.warning("agent_purchases: shop pay create refused by the ledger agent=%s", agent_id)
        raise reap_svc.PurchaseRefused("row_not_found", "the catalog row cannot be stored for this rail")
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_purchases: shop pay atomic create unavailable error_type=%s", type(exc).__name__)
        raise reap_routes._PurchasePersistenceUnavailable() from None

    logger.warning("agent_purchases: opened shop_pay purchase=%s merchant=%s agent=%s basis=%s",
                   purchase_id, merchant_domain, agent_id, choice.basis)
    try:
        await asyncio.wait_for(
            purchases.ensure_shop_pay_parent(
                purchase_id, **rail_router.decision_record(choice, market_country=market_country)),
            _RECORD_PARENT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_purchases: shop pay parent write deferred error_type=%s", type(exc).__name__)
    return await _shop_pay_accepted(purchase_id, agent_id, owner)


async def _open_a2a_purchase(
    *, req: CreatePurchaseRequest, context: AgentContext, owner: str, merchant_host: str, merchant_domain: str,
    link_policy: bool,
    product_key: Optional[str], variant_key: Optional[str], market_country: str, consent_version: str, buyer_email: str,
    shipping_address: Mapping[str, Any], idempotency_key: str, request_hash: str, choice: "rail_router.RailChoice",
    product_url: Optional[str] = None, capture: bool = False, door_read_from_gateway: bool = False,
    request: Request, dynamic: bool = False, known_item: bool = False, rider_admitted: bool = False,
    direct_link: bool = False,
) -> JSONResponse:
    """The A2A rail's create: every check the Reap cart-link lane makes, in its order, then one durable
    unit (the purchase and its key). Refusals raise `PurchaseRefused`; nothing is written before them."""
    agent_id = str(context.agent_id)
    # The Reap rail's own buyer admission (pure): a real email, printable text, the client's required
    # address fields. Its cleaned values are what is stored and later sent to the rail.
    stored_email: Optional[str]
    stored_address: Optional[Dict[str, Any]]
    if not capture:
        stored_email, stored_address = reap_svc._validated_buyer(
            reap_svc.BuyerContact(email=buyer_email, shipping_address=dict(shipping_address)))
        # The same door rules as with capture on (the length caps, the country upper-cased). No address rules of
        # ours beyond the Reap client's required fields: a region or postcode is the buyer's as written, and the
        # store's platform (its checkout answer) and Visa judge the address.
        stored_address = shipping_capture.door_address(stored_address)
    else:
        # Capture on: each part is optional; one that is given is read by the same rules (printable text, the
        # required fields). What is missing, AgenPas asks the buyer for.
        stored_email = shipping_capture.door_email(buyer_email) if buyer_email else None
        stored_address = shipping_capture.door_address(shipping_address) if shipping_address else None
        if stored_email is not None and stored_address is not None:
            # Both given: exactly the stored values the capture-off path stores.
            stored_email, stored_address = reap_svc._validated_buyer(
                reap_svc.BuyerContact(email=stored_email, shipping_address=dict(stored_address)))
    if known_item:
        # live_link.KNOWN_ITEM: our row is a pointer; the store's live read prices it; no answer refuses.
        page, variant = await _known_item_pointer(req, merchant_domain, product_key, variant_key)
        host = urlsplit(page).hostname or ""
        _check_rider_read(req.door_read, admitted=rider_admitted, page_url=page, host=host,
                          variant=variant, market=market_country)
        pointer = SimpleNamespace(product_url=page, variant_id=variant, quantity=req.quantity)
        live = await _unseen_link(pointer, context, host, merchant_domain, market_country, dynamic=True,
                                  one_variant=req.variant_id is None and variant_key is None)
        if live is None:
            raise reap_svc.PurchaseRefused("row_variant_unverified")
        reap_routes._require_selected_variant(live.variant_id, req.variant_id)
        return await _commit_a2a_selection(
            req=req, agent_id=agent_id, owner=owner, merchant_host=host,
            merchant_domain=merchant_domain, market_country=market_country, choice=choice,
            consent_version=consent_version, stored_email=stored_email, stored_address=stored_address,
            idempotency_key=idempotency_key, request_hash=request_hash,
            product_key=live.product_key, variant_key=live.variant_key, seller_ref=live.store.merchant_id,
            variant_id=live.variant_id, seed_kind=live.platform + "_live", facts=live.facts,
            live=live, dynamic=True, woo=False, request=request, catalog_pointer=product_key,
        )
    if dynamic and live_link.known_item_live():
        # One proof: the live read below. A door_read riding along is checked here, never a second proof.
        _check_rider_read(req.door_read, admitted=rider_admitted, page_url=req.product_url,
                          host=merchant_host, variant=req.variant_id, market=market_country)
    # A cold read is strictly opt-in on a fresh tagged start. It has its own store admission
    # and never runs on key replay. The ordinary loader below still owns every indexed item.
    if link_policy:
        live = await _unseen_link(req, context, merchant_host, merchant_domain, market_country, dynamic=dynamic,
                                  direct_link=direct_link)
        if live is not None:
            return await _commit_a2a_selection(
                req=req, agent_id=agent_id, owner=owner, merchant_host=merchant_host,
                merchant_domain=merchant_domain, market_country=market_country, choice=choice,
                consent_version=consent_version, stored_email=stored_email, stored_address=stored_address,
                idempotency_key=idempotency_key, request_hash=request_hash,
                product_key=live.product_key, variant_key=live.variant_key, seller_ref=live.store.merchant_id,
                variant_id=live.variant_id, seed_kind=live.platform + "_live", facts=live.facts,
                live=live, dynamic=dynamic,
                woo=live.platform == "woocommerce",
                request=request,
            )
    # Dynamic admission already checked live publication and store-level vetoes.
    if not dynamic and purchasability.is_enforcement_enabled():
        if not await purchasability.is_purchasable(merchant_domain, market_country):
            raise reap_svc.PurchaseRefused(
                "merchant_not_purchasable", "no fresh positive purchasability fact for this domain and market")
    # An operator's "off" for this merchant holds on every rail.
    await reap_routes._refuse_if_merchant_disabled(merchant_domain=merchant_domain, market_country=market_country)
    # A WOOCOMMERCE STORE (routes/agent_commerce_woo_cart.py): only while A2A_WOO_CHECKOUT_LINK_ENABLED is on and the
    # host is listed in A2A_WOO_MERCHANTS; otherwise False with nothing read, and everything below is the Shopify path.
    woo = woo_cart.is_woo_merchant(merchant_domain)
    if woo:
        # Its checkout link is proven per product (the stored WooCommerce proof, read by the loader below), for
        # quantity 1, and it is a store product id the buyer cannot name in a storefront variant here.
        if int(req.quantity) != woo_cart.PROVEN_QUANTITY:
            raise reap_svc.PurchaseRefused("invalid_request", "a WooCommerce checkout link is proven for quantity 1")
    elif not dynamic and not await tierb_eligibility.is_cart_link_eligible(merchant_host, market_country):
        # The cart link must be one the storefront honours for this market (the daily Tier B verdict).
        raise reap_svc.PurchaseRefused("merchant_not_eligible")
    seller_scope = context
    if product_key is None:
        # A `product_url` (A2A opens here; Reap resolves its own from the raw body): OUR record's key, after
        # the replay lookup and the merchant gates, as on the Reap route.
        product_key, seller_scope = await _indexed_link(context, merchant_host, product_url, market_country, dynamic)
    # ADR-033 P4: the seller, again, now that the product (and so its brand) is known.
    await reap_routes._refuse_if_seller_excluded(
        merchant_domain=merchant_domain, market_country=market_country, product_key=product_key)
    if req.variant_id is not None and not woo:
        # The buyer's storefront variant, resolved to the catalog's own sku (never a door's spelling).
        variant_key = await reap_routes._resolve_selected_variant_key(
            merchant_domain=merchant_host, product_key=product_key,
            variant_id=req.variant_id, market_country=market_country)
    priced: Dict[str, Any] = {}
    reap_routes._refuse_named_placeholder(variant_key, product_key)
    # A2A_LIVE_PRICE_REQUIRED (default off): below here only the gateway's door read brings the store's own price. What
    # it can never cover is refused by name; a store that said nothing just now can be asked again.
    live_only = door_live_proof.price_required()
    if live_only and (woo or product_url is not None):
        raise live_link.unverified("checkout_unverified")
    if live_only and req.variant_id is None:
        raise reap_svc.PurchaseRefused("row_variant_ambiguous", "name the variant: the store is asked about one")
    if live_only and not (door_read_from_gateway and req.door_read is not None):
        raise live_link.unverified("store_timeout")
    if woo:
        # A `variant_id` on a WooCommerce store is the store's product or variation id: the loader buys only a proof
        # of it (and only a chosen variation at all), and it is held to the proven one again below.
        # A door_read is never used here: the door_live proof is a storefront variant's, read at a UCP door.
        facts, seller_ref, variant_id, seed_kind = await woo_cart.load_woo_cart_link_item(
            merchant_host=merchant_host, product_key=product_key, variant_key=variant_key,
            market_country=market_country, market_currency=a2a_markets.currency_for(market_country),
            selected_product_id=req.variant_id)
        variant_key = facts["sku_key"]  # the catalog sku the proof covers, for the click record
    else:
        # The store's live read, only while its flag is on, the buyer named the variant AND the gateway itself sent
        # it (`door_read_from_gateway`, verified by the caller). Otherwise the call is exactly the call it was before
        # the read existed (no new argument at all).
        door = ({"door_read": req.door_read}
                if door_read_from_gateway and req.door_read is not None and req.variant_id is not None
                and door_live_proof.enabled() else {})
        facts, seller_ref, variant_id, seed_kind = await reap_routes._load_cart_link_item(
            **({"priced_sku": priced} if link_policy else {}),
            merchant_domain=merchant_host, product_key=product_key, variant_key=variant_key,
            market_country=market_country, market_currency=a2a_markets.currency_for(market_country), **door)
        if live_only and facts.get("live_priced") is not True:
            raise live_link.unverified("checkout_unverified")  # an imported listing: its loader takes no door read
    # A selected variant is bought as itself or not at all (`variant_id` above is the PROVEN one).
    reap_routes._require_selected_variant(variant_id, req.variant_id)
    if product_url is not None:
        reap_routes._require_link_seller(seller_scope, seller_ref)
    if link_policy:
        await reap_routes._check_priced_sku(
            product_key=product_key, market=market_country, market_currency=a2a_markets.currency_for(market_country),
            facts=facts, seller=seller_ref, priced=priced,
        )
    return await _commit_a2a_selection(
        req=req, agent_id=agent_id, owner=owner, merchant_host=merchant_host,
        merchant_domain=merchant_domain, market_country=market_country, choice=choice,
        consent_version=consent_version, stored_email=stored_email, stored_address=stored_address,
        idempotency_key=idempotency_key, request_hash=request_hash,
        product_key=product_key, variant_key=variant_key, seller_ref=seller_ref, variant_id=variant_id,
        seed_kind=seed_kind, facts=facts, woo=woo, request=request, dynamic=dynamic,
    )


def _a2a_selection_money(
    *, req: CreatePurchaseRequest, facts: Mapping[str, Any], variant_id: str,
) -> tuple[int, str]:
    """Resolve the unit amount after catalog checks and before any click or purchase write."""
    unit_minor, currency = facts["our_price_minor"], facts["currency"]
    # Only the authenticated mirror loader can supply this proof. Seller and SKU checks
    # used the original catalog price. The buyer's money below is always a constraint.
    quote = facts.get("door_quote")
    if quote is not None:
        if quote.variant_id != variant_id or quote.currency != currency:
            raise reap_svc.PurchaseRefused("row_variant_unverified")
        unit_minor = quote.quoted_unit_minor()
    if type(unit_minor) is not int or unit_minor != req.expected_unit_price_minor or currency != req.expected_currency:
        raise reap_svc.PurchaseRefused("price_changed", "the selected offer money changed")
    if not rail_router.amount_ok(unit_minor * int(req.quantity), currency):
        raise reap_svc.PurchaseRefused("amount_over_limit", "the total is not an amount this rail can take")
    return unit_minor, currency


async def _refuse_if_in_progress(
    agent_id: str, owner: str, *, merchant_domain: str, checkout_url: str, product_key: str,
    variant_title: Optional[str],
) -> None:
    """In the create's transaction, before its insert: the same buyer's purchase of the same item that was paid or may
    have been refuses a second one, named so the caller reads it. A retry with the first one's own key never gets here."""
    from services.payment_orchestration import a2a_rail_worker

    existing = await a2a_rail_worker.purchase_in_progress(
        agent_id=agent_id, owner=owner, merchant_domain=merchant_domain, checkout_url=checkout_url,
        product_key=product_key, variant_title=variant_title)
    if existing is not None:
        refusal = reap_svc.PurchaseRefused("purchase_in_progress", "this item may already be paid for")
        refusal.existing_purchase_id = existing
        raise refusal


async def _commit_a2a_selection(
    *, req: CreatePurchaseRequest, agent_id: str, owner: str, merchant_host: str, merchant_domain: str,
    market_country: str, choice: rail_router.RailChoice, consent_version: str, stored_email: Optional[str],
    stored_address: Optional[Dict[str, Any]], idempotency_key: str, request_hash: str, product_key: str,
    variant_key: Optional[str], seller_ref: str, variant_id: str, seed_kind: Optional[str], facts: Dict[str, Any],
    woo: bool, request: Request, live: Optional[live_link.Selection] = None, dynamic: bool = False,
    catalog_pointer: Optional[str] = None,
) -> JSONResponse:
    """One money check, attributed cart, purchase and owner-key transaction for both sources.

    Live reads bind their own platform. Indexed reads use the verified Woo flag.
    `request` is REQUIRED too: this is THE A2A open point (gateway-only), the one place both the indexed and the live
    selection reach `issue_click`, so neither can open a purchase for a request whose gateway identity did not
    verify."""
    if live is not None:
        live.require_fresh()
    unit_minor, currency = _a2a_selection_money(req=req, facts=facts, variant_id=variant_id)
    quote = facts.get("door_quote")
    routing = rail_router.decision_record(choice, market_country=market_country)
    if dynamic:
        routing["policy"] = "agenpaz_guest_browser_v5"

    # MINTED HERE, NEVER THE CALLER'S: the click that attributes the order, and the link that carries it.
    click_id = new_click_id()
    platform = live.platform if live else ("woocommerce" if woo else "shopify")
    if live and live.platform != "shopify":
        cart_url = storefront_links.checkout_url(live, click_id)
    elif woo:
        cart_url = build_woo_checkout_link(
            shop_domain=merchant_host, product_id=variant_id, click_id=click_id, quantity=int(req.quantity))
    else:
        cart_url = build_shopify_cart_permalink(
            shop_domain=merchant_host, variant_id=variant_id, click_id=click_id,
            quantity=int(req.quantity), country=market_country,
        )
    if cart_url is None:
        raise reap_svc.PurchaseRefused("row_variant_unverified")
    # THE OPEN POINT, gateway-only: an unverified request (enforce) opens nothing, whatever path reached here (the
    # indexed loader's selection or the live connected-Shopify one): before the click, the purchase and the key.
    gateway_channel.refuse_at_open_point(request, route=_GATEWAY_ROUTE)
    # Decoration, never a refusal: the store's picture of the variant sold (at most one short optional read).
    picture = await live_product_picture.for_purchase(live) if live is not None else None
    # Fail closed: no click row, no purchase (`issue_click` raises on a database error).
    await issue_click(IssuedClick(
        click_id=click_id, surface=_A2A_CLICK_SURFACE, commerce_surface=_A2A_CLICK_SURFACE,
        source_channel="agent", agent_id=agent_id, merchant_id=seller_ref,
        destination_url=cart_url, dest_domain=merchant_host,
        context={"seller_ref": seller_ref, "seed_kind": seed_kind, "item_source": "cart_link",
                 "product_key": product_key, "variant_key": variant_key, "rail": "a2a",
                 **({"price_source": "door_live", "catalog_unit_minor": facts["our_price_minor"],
                     "quoted_unit_minor": unit_minor, "quoted_at": quote.read_at.isoformat()} if quote else {}),
                 # live_link.KNOWN_ITEM: the catalog row the agent named (a pointer); the price is the live read's.
                 **({"catalog_product_key": catalog_pointer, "price_source": "live_read"} if catalog_pointer else {}),
                 # The live read's picture of the variant sold, for the AgenPaz page (purchase_product_image).
                 **({"product_image_url": picture} if picture else {}),
                 **({"platform": platform} if platform != "shopify" else {})},
    ))

    try:
        async with database.transaction():
            if not IS_POSTGRES:
                # Reserve SQLite's writer before the inserts (the Reap route's reason).
                await database.execute("UPDATE reap_agentic_purchase_keys SET purchase_id=purchase_id WHERE 0=1")
            # The starter caps again, at the write, under the agent's lock (starter_caps.py: parallel creates).
            await starter_caps.recheck_at_write(agent_id, unit_minor=unit_minor, quantity=int(req.quantity),
                                                currency=currency)
            await _refuse_if_in_progress(agent_id, owner, merchant_domain=merchant_host, checkout_url=cart_url,
                                         product_key=product_key, variant_title=facts.get("variant_title"))
            row = await a2a_ledger.create_purchase(
                agent_id=agent_id, agent_user_ref_hash=owner, merchant_domain=merchant_host, checkout_url=cart_url,
                currency=currency, our_price_minor=unit_minor, quantity=int(req.quantity), product_key=product_key,
                product_name=facts.get("product_name"), variant_title=facts.get("variant_title"),
                consent_version=None if getattr(request.state, "hosted_terms", None) else consent_version,
                buyer_email=stored_email, shipping_address=stored_address,
            )
            if choice.stated_method:
                await a2a_ledger.record_stated_method(row["id"], choice.stated_method)
            if getattr(request.state, "hosted_terms", None):
                # Same transaction as creation. Missing migration rolls back the entire attempt.
                await database.execute(
                    "UPDATE a2a_rail_purchases SET hosted_terms_version = :v WHERE id = :id",
                    {"v": request.state.hosted_terms, "id": row["id"]})
            if dynamic:
                await database.execute(
                    "UPDATE a2a_rail_purchases SET agenpaz_seller_id = :seller WHERE id = :id",
                    {"seller": seller_ref, "id": row["id"]})
            if live is not None:
                await live_link.save(row["id"], live, click_id)
            winner = await reap_routes._claim_idempotency_key(
                agent_id=agent_id, agent_user_ref_hash=owner, idempotency_key=idempotency_key,
                purchase_id=row["id"], request_hash=request_hash)
            if winner != row["id"]:
                raise _LostKeyRace(winner)
            if offer_trace.enabled():
                await offer_trace.bind_winner(
                    trace=req.offer_trace, agent_id=agent_id, owner=owner, rail="a2a", purchase_id=row["id"],
                    merchant_domain=merchant_host, product_key=product_key, variant_id=variant_id,
                    platform=platform, market=market_country,
                    unit_minor=unit_minor, currency=currency, quantity=int(req.quantity),
                    routing=routing)
        purchase_id = row["id"]
    except _LostKeyRace as lost:
        # Ours is rolled back with its key write; the winner (on whichever rail) is the answer.
        if lost.winner.startswith("rp_"):
            raise
        if lost.winner.startswith("ap_"):
            return await _a2a_accepted(lost.winner, agent_id, owner)
        if lost.winner.startswith("sp_"):
            return await _shop_pay_accepted(lost.winner, agent_id, owner)
        # A key row that names no purchase on a rail this door opens: never answered as an A2A purchase, as the
        # replay branches refuse it.
        logger.warning("agent_purchases: a lost key race names a rail this door does not open agent=%s", agent_id)
        raise reap_svc.PurchaseRefused("not_available_on_this_rail") from None
    except reap_svc.PurchaseRefused:
        raise
    except ValueError:
        # The ledger refused a value it would store (it validates everything): not the caller's to fix.
        logger.warning("agent_purchases: a2a create refused by the ledger agent=%s", agent_id)
        raise reap_svc.PurchaseRefused("row_not_found", "the catalog row cannot be stored for this rail")
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_purchases: a2a atomic create unavailable error_type=%s", type(exc).__name__)
        raise reap_routes._PurchasePersistenceUnavailable() from None

    logger.warning("agent_purchases: opened a2a purchase=%s merchant=%s agent=%s basis=%s",
                purchase_id, merchant_domain, agent_id, choice.basis)
    try:
        # Best effort, bounded: the unified read heals a missing parent from the committed child.
        await asyncio.wait_for(
            purchases.ensure_a2a_parent(
                purchase_id, **routing),
            _RECORD_PARENT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_purchases: a2a parent write deferred error_type=%s", type(exc).__name__)
    return await _a2a_accepted(purchase_id, agent_id, owner)
