"""Baskets (ADR-035 D7, phase B1): the partner create and the gateway page's read/state, dark.

A partner agent hands Pivota products from up to 5 stores for its signed-in buyer; the buyer finishes choosing and
approves once on a Pivota page. The basket's only state is backend rows (db/agent_product_baskets.py, migration 327).
These routes write and read them: the per-store check prices each store's lines, the approval writes every store's
limit, and the placing driver (jobs/agent_product_basket_place) opens the purchases. Nothing here calls a rail.

PARTNER CREATE   POST /agent/v2/commerce/baskets (the gateway's `create_basket` tool).
  AUTH    agent key + the buyer's JWT, through the gateway only (utils/purchase_gateway_channel, route
          "baskets.create"): the same credentials as the product-selection create.
  BODY    exactly {market_country: "US", client_reference, gateway_user_ref, items}. `items`: 1 to 20, each exactly
          {product_url, merchant_domain, suggested_variant_id?, quantity?}. product_url is the gateway's canonical
          form, https://<host>/products/<handle>, on merchant_domain's host; quantity 1 to 10 (default 1). At most 5
          stores, in the order they first appear; one line per (product, variant). Anything else: 400
          invalid_request.
  REPLAY  looked up FIRST by (agent, buyer, client_reference): the same lines answer the current basket, whatever the
          gates say today (it opens nothing); other lines under the same reference are 409 idempotency_conflict.
  GATES   for a new basket only. The lane's own, for the agent (`_link_prepare_enabled`, merchant scope): closed is
          the dark 404 and nothing is written. Then each store's, as the selection create runs them: a store that
          fails leaves the basket at once, its row `skipped` with the reason (ADR-035 D7: a failing store leaves
          before the approval, and the buyer approves only what is left). Every store failing: nothing is written
          and the first store's refusal answers.
  ANSWER  201 created | 200 replayed: {basket_id, status, phase, version, expires_at, stores, lines}. `status` is
          what the partner shows: awaiting_buyer (choosing, ready), placing (approved, placing), finished, closed.
          `stores`: [{store_no, merchant_domain, state, reason, purchase_id}]. No buyer data, no picks.

GATEWAY READ/STATE   /agent/internal/commerce/baskets (the buyer's page, server to server).
  AUTH    the product-selection page's own internal key (AGENPAS_INTERNAL_SELECTION_KEY, same rules): the basket page
          is served by the same gateway page server.
  SCOPE   `X-Agenpas-Agent-Id`, the agent id the gateway verified on the signed basket link. Every read and write is
          scoped by (agent id, basket id): another agent's basket and none are the same 404.
  GET  /{basket_id}         the basket for the page: the partner fields plus the page's snapshot, the approval, each
                            store's limit and gateway_user_ref. Never the owner hash or a store's open key.
  POST /{basket_id}/state   exactly {version, action, data?, store_no?}:
                            "draft" {data}: replace the page's own snapshot (`data.page`, <= 64 KiB); the lines the
                            agent sent are never rewritten. choosing or ready -> choosing: any change invalidates the
                            stores' checks.
                            "cancel": choosing or ready -> closed.
                            "remove_store" {store_no}: the buyer takes a store out before the approval: choosing or
                            ready -> choosing, then that store pending -> skipped (reason buyer_removed). The last
                            store left is not removed: cancel instead.
                            200 the basket | 409 basket_stale (lost the compare-and-set, or the phase does not take
                            that action: re-read) | 400 invalid_basket_state | 404.

GATEWAY CHECK   POST /agent/internal/commerce/baskets/{basket_id}/check (one store, the buyer's variants for its lines).
  BODY    exactly {version, store_no, variants: {"<line_no>": "<variant_id>"}} for every line of that store.
  CHECK   each line through the product-link preview the selection quote runs (`_prepare_link_selection`: the lane's,
          the store's and the seller's gates, the live or indexed price), at the line's quantity; one currency for
          the store. The store's limit is the single checkout's own ceiling (`checkout_ceiling`, allowance_v1: the
          items, a tax allowance and ONE shipping allowance per store).
  WRITE   data.checks[store_no] = {lines, currency, limit_minor, parts, checked_until (+QUOTE_TTL)}; the basket goes
          `ready` once every store left has a check, else stays `choosing`. A refusal names the line
          ({error, line_no}) and changes nothing; the buyer changes that line's pick or removes the store.

THE BUYER IS PRESENT AT THE MONEY STEP (ADR-035 D7.1). The page's link is a bearer link the agent also holds, so it
proves nothing about the buyer. Approve and reapprove each need a proof of the buyer's presence (a passkey or a wallet
sign-in) that services/agent_basket_presence's verifier confirms for EXACTLY that scope; the ledger keeps each proof
single-use (agent_product_basket_proofs, keyed by its reference). With no verifier (today), the start answers 503
buyer_presence_unavailable and approve/reapprove answer 403 buyer_presence_required, writing nothing.

GATEWAY PRESENCE START   POST /agent/internal/commerce/baskets/{basket_id}/presence
  BODY    exactly the approval terms below without presence_ref; the same checks as approve. 200 {presence_ref, kind,
          step}: the provider-side step for these terms (the page hands `step` to the buyer) | 409 the approve
          refusals, or buyer_presence_refused {reason} | 503 buyer_presence_unavailable.

GATEWAY APPROVE   POST /agent/internal/commerce/baskets/{basket_id}/approve (the buyer's one "Confirm with passkey").
  PRE     the basket is `ready`: every store left has a current check in `data.checks` (written by GATEWAY CHECK
          above): {lines: [{line_no, variant_id, unit_minor, quantity}], limit_minor, checked_until}.
          The page reads `checks`, `limits` and `line_set_digest` from GET while ready, shows them, and echoes them.
  BODY    exactly {version, limits: {"<store_no>": minor}, line_set_digest, display_hash, consent_version,
          presence_ref}: presence_ref is the reference the presence start answered, after the buyer's passkey.
          consent_version is CONSENT_VERSION; display_hash is the page's hash of what the approval screen said.
  CHECK   the digest and every store's limit are recomputed here from the basket's own lines and checks; the body
          must equal them (else 409 basket_changed), every check must be current (else 409 check_expired), and the
          body's version must be the basket's (else 409 basket_stale). Then the verifier must confirm presence_ref
          for exactly these terms (else 403 buyer_presence_required).
  WRITE   ready -> approved with every store's limit under that proof, in one transaction (db approve()). Nothing is charged, drawn or
          opened here: placing each store is phase B2, after the provider answers (ADR-035 D7).
  REPLAY  an approved (or later) basket answers 200 again for the same digest, display hash, consent and its own
          proof's reference; anything else 409 basket_stale.

GATEWAY PAUSED STORE   a store whose checkout asked more than its limit (M4) waits for the buyer, alone:
  POST /agent/internal/commerce/baskets/{basket_id}/stores/{store_no}/presence   {store_version, limit_minor}
          starts the store's own passkey (a new single-store instruction) for exactly what it asked; answers as the
          basket's presence start.
  POST /agent/internal/commerce/baskets/{basket_id}/stores/{store_no}/reapprove  {store_version, limit_minor,
          presence_ref}
          limit_minor must be exactly what the store asked (`asked_minor`, shown on the page), and the verifier must
          confirm presence_ref for that store and limit (else 403 buyer_presence_required): paused -> approved with
          that limit under its own proof, the store's window restarted; the placing driver opens it again.
  POST /agent/internal/commerce/baskets/{basket_id}/stores/{store_no}/skip       {store_version}
          paused -> skipped `buyer_skipped`; nothing is charged there.

DIAL   AGENT_PRODUCT_BASKET_ENABLED, default off, read when the app is built (`mount`) and per request, as the
       product-selection dial; services/agent_basket_dial reads it for the routes and the basket crons alike. The tables (migration 327) are hand-applied; the dial must not be turned on before.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Dict, List, Mapping, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

import db.agent_product_baskets as baskets
import routes.agent_commerce_reap as reap_routes
import services.agent_basket_dial as dial
import services.agent_basket_presence as presence
import services.reap_agentic_purchase as reap_svc
from routes import agent_commerce_purchases as purchases_door
from routes import agent_product_selections as selection_routes
from routes.agent_auth import AgentContext, get_agent_context, has_no_merchant_scope
from services import agent_rollout
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from services.payment_orchestration import purchase_access
from utils import purchase_gateway_channel as gateway_channel

logger = logging.getLogger(__name__)

ENABLED_ENV = dial.ENABLED_ENV
#: The buyer's basket session: the picker's (Peng, 2026-12-15: 24 hours).
BASKET_LIFETIME_SECONDS = selection_routes.SELECTION_LIFETIME_SECONDS
MAX_LINES = 20
MAX_QUANTITY = 10
MAX_PAGE_BYTES = 64 * 1024
_CREATE_BODY_MAX_BYTES = 16 * 1024
_STATE_BODY_MAX_BYTES = MAX_PAGE_BYTES + 1024

#: The ledger's own agent rule (alphanumeric first), so the route and the table never disagree.
_AGENT_ID_RE = baskets._AGENT
_BASKET_ID_RE = re.compile(r"^bsk_[0-9a-f]{24}\Z")
_PRODUCT_URL_RE = re.compile(
    r"^https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})/products/[a-z0-9_-]{1,255}\Z")
_VARIANT_RE = re.compile(r"^[1-9][0-9]{0,19}\Z")
_CREATE_KEYS = frozenset({"market_country", "client_reference", "gateway_user_ref", "items"})
_ITEM_KEYS = frozenset({"product_url", "merchant_domain", "suggested_variant_id", "quantity"})
_ITEM_REQUIRED = frozenset({"product_url", "merchant_domain"})
_STATE_KEYS = frozenset({"version", "action", "data", "store_no"})

_PARTNER_STATUS = {
    "choosing": "awaiting_buyer", "ready": "awaiting_buyer", "approved": "placing", "placing": "placing",
    "finished": "finished", "closed": "closed",
}
_BEFORE_APPROVAL = ("choosing", "ready")

_GATEWAY_ROUTE = "baskets.create"
#: What the buyer approves on the basket page (ADR-035 D7): one approval, a limit per store.
CONSENT_VERSION = "agenpaz-basket-v1"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TERMS_KEYS = frozenset({"version", "limits", "line_set_digest", "display_hash", "consent_version"})
_APPROVE_KEYS = _TERMS_KEYS | {"presence_ref"}


def _now() -> int:
    return int(time.time())


def _enabled() -> None:
    # Off: exactly what FastAPI answers for a path it does not have.
    if not dial.is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


# Guards on the ROUTERS, so a route added later inherits them. The dial runs first.
partner_router = APIRouter(
    prefix="/agent/v2/commerce/baskets",
    tags=["agent-baskets"],
    dependencies=[Depends(_enabled), Depends(purchase_access.ensure_fresh)],
)
internal_router = APIRouter(
    prefix="/agent/internal/commerce/baskets",
    tags=["agent-internal-baskets"],
    dependencies=[Depends(_enabled), Depends(selection_routes._require_internal_key),
                  Depends(purchase_access.ensure_fresh)],
)


def mount(app: Any) -> bool:
    """Register both routers on `app` only while the dial is on (read now, at build)."""
    if not dial.is_enabled():
        return False
    app.include_router(partner_router)
    app.include_router(internal_router)
    return True


def _error(status_code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": error, **extra},
                        headers={"Cache-Control": "no-store"})


def _ok(view: Dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=view, headers={"Cache-Control": "no-store"})


def _lines(basket: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return list(((basket.get("data") or {}).get("lines")) or [])


def _partner_view(basket: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "basket_id": basket["basket_id"],
        "status": _PARTNER_STATUS[basket["phase"]],
        "phase": basket["phase"],
        "version": basket["version"],
        "expires_at": basket["expires_at"],
        "stores": [{"store_no": s["store_no"], "merchant_domain": s["merchant_domain"], "state": s["state"],
                    "reason": s["reason"], "purchase_id": s["purchase_id"]} for s in basket["stores"]],
        "lines": _lines(basket),
    }


def _open_stores(basket: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    return [s for s in basket["stores"] if s["state"] != "skipped"]


def _checks(basket: Mapping[str, Any]) -> Dict[str, Any]:
    checks = (basket.get("data") or {}).get("checks")
    return checks if isinstance(checks, dict) else {}


def _approval_terms(basket: Mapping[str, Any], now: int) -> Optional[Dict[str, Any]]:
    """What the buyer approves, recomputed from the basket's own lines and checks: {limits, line_set_digest} for
    every store left, or None when a store has no usable check. `expired` is set when a check ran out."""
    lines = _lines(basket)
    checks = _checks(basket)
    limits: Dict[str, int] = {}
    entries: List[List[Any]] = []
    expired = False
    for store in _open_stores(basket):
        number = store["store_no"]
        check = checks.get(str(number))
        if not isinstance(check, dict):
            return None
        limit, until, checked = check.get("limit_minor"), check.get("checked_until"), check.get("lines")
        if type(limit) is not int or not 0 < limit < 2**53 or type(until) is not int or not isinstance(checked, list):
            return None
        own = [line for line in lines if line["store_no"] == number]
        by_no = {c.get("line_no"): c for c in checked if isinstance(c, dict)}
        if set(by_no) != {line["line_no"] for line in own} or len(by_no) != len(checked):
            return None
        for line in own:
            c = by_no[line["line_no"]]
            variant, unit, quantity = c.get("variant_id"), c.get("unit_minor"), c.get("quantity")
            if not (type(variant) is str and _VARIANT_RE.fullmatch(variant) and type(unit) is int
                    and 0 < unit < 2**53 and quantity == line["quantity"]):
                return None
            entries.append([number, line["line_no"], line["product_url"], variant, quantity, unit])
        if limit < sum(by_no[line["line_no"]]["unit_minor"] * line["quantity"] for line in own):
            return None
        limits[str(number)] = limit
        expired = expired or until <= now
    if not limits:
        return None
    canonical = json.dumps(sorted(entries), separators=(",", ":"), ensure_ascii=True)
    return {"limits": limits, "line_set_digest": hashlib.sha256(canonical.encode("ascii")).hexdigest(),
            "expired": expired}


def _page_view(basket: Mapping[str, Any]) -> Dict[str, Any]:
    approval = None
    if basket.get("approved_at") is not None:
        approval = {key: basket[key] for key in ("line_set_digest", "display_hash", "total_limit_minor",
                                                 "consent_version", "approved_at", "approval_expires_at")}
    view = _partner_view(basket)
    own = {s["store_no"]: s for s in basket["stores"]}
    for store in view["stores"]:
        row = own[store["store_no"]]
        store.update(limit_minor=row["limit_minor"], limit_approved_at=row["limit_approved_at"],
                     asked_minor=row["asked_minor"], version=row["version"])
    return {
        **view,
        "agent_id": basket["agent_id"],
        "gateway_user_ref": basket["gateway_user_ref"],
        "page": (basket.get("data") or {}).get("page") or {},
        "approval": approval,
        "checks": _checks(basket),
        "terms": _terms_view(basket),
    }


def _terms_view(basket: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    # What the approval screen shows and echoes, only while the basket is ready to approve.
    if basket["phase"] != "ready":
        return None
    terms = _approval_terms(basket, _now())
    if terms is None:
        return None
    return {"limits": terms["limits"], "total_limit_minor": sum(terms["limits"].values()),
            "line_set_digest": terms["line_set_digest"], "consent_version": CONSENT_VERSION,
            "expired": terms["expired"]}


def _items(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """The agent's items as canonical lines, or None if any is malformed. Stores are numbered in order of first
    appearance; a (product, variant) appears once."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_LINES:
        return None
    stores: Dict[str, int] = {}
    seen = set()
    lines: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not (_ITEM_REQUIRED <= set(item) <= _ITEM_KEYS):
            return None
        url, host = item["product_url"], item["merchant_domain"]
        variant, quantity = item.get("suggested_variant_id"), item.get("quantity", 1)
        if type(url) is not str or type(host) is not str:
            return None
        match = _PRODUCT_URL_RE.fullmatch(url)
        host = host.lower()
        if match is None or match.group(1).removeprefix("www.") != host.removeprefix("www."):
            return None
        if variant is not None and not (type(variant) is str and _VARIANT_RE.fullmatch(variant)):
            return None
        if type(quantity) is not int or not 1 <= quantity <= MAX_QUANTITY:
            return None
        if (url, variant) in seen:
            return None
        seen.add((url, variant))
        key = host.removeprefix("www.")
        if key not in stores:
            if len(stores) == baskets.MAX_STORES:
                return None
            stores[key] = len(stores) + 1
        lines.append({"line_no": len(lines) + 1, "store_no": stores[key], "merchant_domain": host,
                      "product_url": url, "suggested_variant_id": variant, "quantity": quantity})
    return lines


def _create_fields(body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if body is None or set(body) != _CREATE_KEYS or body["market_country"] != "US":
        return None
    if not (type(body["client_reference"]) is str and type(body["gateway_user_ref"]) is str):
        return None
    lines = _items(body["items"])
    if lines is None:
        return None
    domains: Dict[int, str] = {}
    for line in lines:
        domains.setdefault(line["store_no"], line["merchant_domain"])
    return {"client_reference": body["client_reference"], "gateway_user_ref": body["gateway_user_ref"],
            "lines": lines, "merchant_domains": [domains[n] for n in sorted(domains)]}


async def _store_refusal(context: AgentContext, host: str) -> Optional[str]:
    """One store's gates, as the selection create runs them. None: passed; else the reason it leaves the basket."""
    try:
        refused = await selection_routes._store_gates(context, host)
    except reap_svc.PurchaseRefused as exc:
        return "not_available" if exc.reason == "not_available_on_this_rail" else str(exc.reason)
    if refused is not None:
        return json.loads(refused.body).get("error") or "not_available"
    return None


@partner_router.post("", dependencies=[Depends(gateway_channel.require_gateway_channel(
    _GATEWAY_ROUTE, agent_context=Depends(get_agent_context)))])
async def create_basket(
    request: Request,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    # THE BUYER'S GATEWAY REF IS THE GATEWAY'S WORD (the product-selection create's rule, be#3145 follow-up).
    # `gateway_user_ref` (usr_...) is the gateway's own session ref, which the buyer JWT cannot bind (that token carries
    # the partner's user ref). It is accepted only on a request whose gateway identity VERIFIED (dial shadow or enforce,
    # a valid Google-signed gateway token), never from a direct caller, whatever the dial. The basket's owner is still
    # the JWT's (agent_user_ref_hash); the page routes are server to server and the gateway's basket token binds the
    # buyer there.
    if gateway_channel.verified_identity(request.state) is None:
        raise gateway_channel.gateway_required()
    agent_id = str(context.agent_id)
    try:
        owner = await purchases_door._owner_hash(agent_user, agent_id)
        fields = _create_fields(await selection_routes._json_body(request, _CREATE_BODY_MAX_BYTES))
        if fields is None:
            if not agent_rollout.stored_owner(agent_id, owner, agent_user):
                return _error(404, "not_available")
            return _error(400, "invalid_request")
        scope = dict(agent_id=agent_id, agent_user_ref_hash=owner, client_reference=fields["client_reference"])
        existing = await baskets.read_for_owner(**scope)
        if existing is not None:
            if _lines(existing) != fields["lines"]:
                return _error(409, "idempotency_conflict")
            return _ok(_partner_view(existing))

        if not agent_rollout.stored_owner(agent_id, owner, agent_user):
            if purchases_door._production_go_live_required(agent_id, agent_user):
                return purchases_door._go_live_required_response()
            return _error(404, "not_available")
        if not purchases_door._link_prepare_enabled(agent_id) or has_no_merchant_scope(context):
            if purchases_door._production_go_live_required(agent_id, agent_user):
                return purchases_door._go_live_required_response()
            return _error(404, "not_available")
        refusals = [await _store_refusal(context, host) for host in fields["merchant_domains"]]
        if all(refusals):
            first = refusals[0]
            return _error(404, "not_available") if first == "not_available" else reap_routes._refused(
                reap_svc.PurchaseRefused(first))
        now = _now()
        opened = await baskets.open_or_get(
            **scope, gateway_user_ref=fields["gateway_user_ref"], merchant_domains=fields["merchant_domains"],
            now=now, expires_at=now + BASKET_LIFETIME_SECONDS, data={"lines": fields["lines"], "page": {}},
        )
        if opened is None:
            return _error(400, "invalid_request")
        kind, basket = opened
        if kind == "conflict" or (kind == "existing" and _lines(basket) != fields["lines"]):
            return _error(409, "idempotency_conflict")
        if kind == "created":
            for store, reason in zip(basket["stores"], refusals):
                if reason:
                    await baskets.advance_store(
                        basket_id=basket["basket_id"], agent_id=agent_id, store_no=store["store_no"],
                        expected_version=store["version"], to_state="skipped", now=now, reason=reason)
            basket = await baskets.read(basket_id=basket["basket_id"], agent_id=agent_id)
        return _ok(_partner_view(basket), 201 if kind == "created" else 200)
    except reap_svc.PurchaseRefused as exc:
        return reap_routes._refused(exc)
    except Exception as exc:  # Driver errors may carry bind values: never log the raw error.
        logger.warning("baskets: create failed error_type=%s", type(exc).__name__)
        return _error(503, "basket_unavailable")


def _scoped(basket_id: str, agent_id: Optional[str]) -> Optional[tuple]:
    agent = str(agent_id or "")
    if not _BASKET_ID_RE.fullmatch(basket_id) or not _AGENT_ID_RE.fullmatch(agent):
        return None
    return basket_id, agent


@internal_router.get("/{basket_id}")
async def read_basket(
    basket_id: str,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(basket_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "basket_not_found")
    try:
        basket = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
    except Exception as exc:
        logger.warning("baskets: read failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    if basket is None:
        return _error(404, "basket_not_found")
    return _ok(_page_view(basket))


def _state_body(body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if body is None or not ({"version", "action"} <= set(body) <= _STATE_KEYS) or type(body["version"]) is not int:
        return None
    action = body["action"]
    extra = set(body) - {"version", "action"}
    if action == "draft":
        page = body.get("data")
        if extra != {"data"} or not isinstance(page, dict):
            return None
        if len(json.dumps(page, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > MAX_PAGE_BYTES:
            return None
    elif action == "cancel":
        if extra:
            return None
    elif action == "remove_store":
        number = body.get("store_no")
        if extra != {"store_no"} or type(number) is not int or not 1 <= number <= baskets.MAX_STORES:
            return None
    else:
        return None
    return body


@internal_router.post("/{basket_id}/state")
async def update_basket(
    basket_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(basket_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "basket_not_found")
    body = _state_body(await selection_routes._json_body(request, _STATE_BODY_MAX_BYTES))
    if body is None:
        return _error(400, "invalid_basket_state")
    action, now = body["action"], _now()
    move = dict(basket_id=scoped[0], agent_id=scoped[1], expected_version=body["version"], now=now)
    try:
        current = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
        if current is None:
            return _error(404, "basket_not_found")
        if action == "draft":
            try:
                data = {"lines": _lines(current), "page": body["data"]}
                baskets.encode_data(data)
            except ValueError:
                return _error(400, "invalid_basket_state")
            moved = await baskets.advance(**move, to_phase="choosing", from_phases=_BEFORE_APPROVAL, data=data)
        elif action == "cancel":
            moved = await baskets.advance(**move, to_phase="closed", from_phases=_BEFORE_APPROVAL)
        else:
            number = body["store_no"]
            store = next((s for s in current["stores"] if s["store_no"] == number), None)
            others = [s for s in current["stores"] if s["store_no"] != number and s["state"] != "skipped"]
            if store is None or store["state"] != "pending" or not others:
                return _error(409, "basket_stale")
            moved = await baskets.advance(**move, to_phase="choosing", from_phases=_BEFORE_APPROVAL)
            if moved is not None:
                skipped = await baskets.advance_store(
                    basket_id=scoped[0], agent_id=scoped[1], store_no=number, expected_version=store["version"],
                    to_state="skipped", now=now, reason="buyer_removed")
                if skipped is None:
                    return _error(409, "basket_stale")
                moved = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
    except Exception as exc:
        logger.warning("baskets: state write failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    if moved is None:
        return _error(409, "basket_stale")
    return _ok(_page_view(moved))


QUOTE_TTL_SECONDS = 15 * 60


def _check_body(body: Optional[Dict[str, Any]], basket: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    if body is None or set(body) != {"version", "store_no", "variants"} or type(body["version"]) is not int:
        return None
    number, variants = body["store_no"], body["variants"]
    if type(number) is not int or not isinstance(variants, dict):
        return None
    own = [line for line in _lines(basket) if line["store_no"] == number]
    if not own or set(variants) != {str(line["line_no"]) for line in own}:
        return None
    if not all(type(v) is str and _VARIANT_RE.fullmatch(v) for v in variants.values()):
        return None
    return {"version": body["version"], "store_no": number, "own": own, "variants": variants}


class _LineRefused(Exception):
    def __init__(self, response: JSONResponse):
        super().__init__()
        self.response = response


async def _priced_line(context: AgentContext, line: Mapping[str, Any], variant: str) -> Dict[str, Any]:
    """One line through the selection quote's own preview. A refusal names the line."""
    request = reap_routes.PreparePurchaseSelectionRequest(
        item_source="cart_link", merchant_domain=line["merchant_domain"], product_url=line["product_url"],
        variant_id=variant, quantity=line["quantity"], market_country="US")
    try:
        prepared = await purchases_door._prepare_link_selection(context, request)
    except reap_svc.PurchaseRefused as exc:
        reason = "not_available" if exc.reason == "not_available_on_this_rail" else exc.reason
        raise _LineRefused(_error(409, reason, line_no=line["line_no"]))
    if prepared.status_code != 200:
        raise _LineRefused(_error(409, "not_available", line_no=line["line_no"]))
    selected = json.loads(prepared.body)["selection"]
    unit, currency = selected.get("unit_price_minor"), selected.get("currency")
    if str(selected.get("variant_id")) != variant:
        raise _LineRefused(_error(409, "row_variant_unverified", line_no=line["line_no"]))
    if type(unit) is not int or not 0 < unit < 2**53 or not isinstance(currency, str):
        raise _LineRefused(_error(409, "price_unavailable", line_no=line["line_no"]))
    return {"line_no": line["line_no"], "variant_id": variant, "unit_minor": unit, "quantity": line["quantity"],
            "currency": currency, "product_name": selected.get("product_name"),
            "variant_title": selected.get("variant_title")}


def _store_limit(items_minor: int, currency: str) -> Dict[str, Any]:
    """The single checkout's own ceiling over the store's items: one tax allowance, one shipping allowance."""
    from services.payment_orchestration import a2a_rail_worker as worker

    try:
        ceiling, source = worker.checkout_ceiling({"currency": currency, "our_price_minor": items_minor, "quantity": 1})
    except worker.CeilingRefused as exc:
        raise _LineRefused(_error(409, str(exc.code).lower()))
    parts = worker.allowance_parts({"ceiling_source": source, "quoted_total_minor": ceiling, "currency": currency,
                                    "our_price_minor": items_minor, "quantity": 1})
    return {"limit_minor": ceiling, "parts": parts}


@internal_router.post("/{basket_id}/check")
async def check_basket_store(
    basket_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """One store's lines priced and its limit set (see the module docstring)."""
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(basket_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "basket_not_found")
    raw = await selection_routes._json_body(request, _CREATE_BODY_MAX_BYTES)
    try:
        basket = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
        if basket is None:
            return _error(404, "basket_not_found")
        body = _check_body(raw, basket)
        if body is None:
            return _error(400, "invalid_basket_state")
        store = next((s for s in basket["stores"] if s["store_no"] == body["store_no"]), None)
        if (basket["phase"] not in _BEFORE_APPROVAL or basket["version"] != body["version"]
                or store is None or store["state"] != "pending"):
            return _error(409, "basket_stale")
        if not agent_rollout.stored_owner(basket["agent_id"], basket["agent_user_ref_hash"]):
            return _error(404, "not_available")
        context = await selection_routes._agent_context(basket["agent_id"], request)
        priced = [await _priced_line(context, line, body["variants"][str(line["line_no"])]) for line in body["own"]]
        currencies = {p["currency"] for p in priced}
        if len(currencies) != 1:
            return _error(409, "currency_mismatch")
        currency = currencies.pop()
        limit = _store_limit(sum(p["unit_minor"] * p["quantity"] for p in priced), currency)
        now = _now()
        data = dict(basket["data"] or {})
        checks = dict(_checks(basket))
        checks[str(body["store_no"])] = {
            "lines": [{k: p[k] for k in ("line_no", "variant_id", "unit_minor", "quantity", "product_name",
                                          "variant_title")} for p in priced],
            "currency": currency, "limit_minor": limit["limit_minor"], "parts": limit["parts"],
            "checked_until": now + QUOTE_TTL_SECONDS,
        }
        data["checks"] = checks
        open_stores = {str(s["store_no"]) for s in _open_stores(basket)}
        to_phase = "ready" if open_stores <= set(checks) else "choosing"
        updated = await baskets.advance(basket_id=scoped[0], agent_id=scoped[1], expected_version=body["version"],
                                        to_phase=to_phase, now=now, data=data)
        if updated is None:
            return _error(409, "basket_stale")
    except selection_routes._Answer as answer:
        return answer.response
    except _LineRefused as refused:
        return refused.response
    except Exception as exc:
        logger.warning("baskets: check failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    return _ok(_page_view(updated))


def _approve_body(body: Optional[Dict[str, Any]], keys: frozenset = _APPROVE_KEYS) -> Optional[Dict[str, Any]]:
    if body is None or set(body) != keys or type(body["version"]) is not int:
        return None
    if "presence_ref" in keys and not (type(body["presence_ref"]) is str
                                       and baskets._PRESENCE_REF.fullmatch(body["presence_ref"])):
        return None
    limits = body["limits"]
    if not isinstance(limits, dict) or not 1 <= len(limits) <= baskets.MAX_STORES:
        return None
    for number, limit in limits.items():
        if number not in {str(n) for n in range(1, baskets.MAX_STORES + 1)}:
            return None
        if type(limit) is not int or not 0 < limit < 2**53:
            return None
    if not all(type(body[k]) is str and _HEX64_RE.fullmatch(body[k]) for k in ("line_set_digest", "display_hash")):
        return None
    if body["consent_version"] != CONSENT_VERSION:
        return None
    return body


async def _same_approval(basket: Mapping[str, Any], body: Mapping[str, Any]) -> bool:
    """The body is the basket's recorded approval: its terms and the reference of its own proof (store_no 0). The
    limits compared are those written by the approval, never a store's later re-approval."""
    proof = await baskets.proof(basket_id=basket["basket_id"], presence_ref=body["presence_ref"])
    if proof is None or proof["store_no"] != 0:
        return False
    limits = {str(s["store_no"]): s["limit_minor"] for s in basket["stores"]
              if s["limit_minor"] is not None and s["limit_presence_ref"] == proof["presence_ref"]}
    return ((basket["line_set_digest"], basket["display_hash"], basket["consent_version"])
            == (body["line_set_digest"], body["display_hash"], body["consent_version"])
            and limits == {n: v for n, v in body["limits"].items() if n in limits})


def _basket_scope(basket: Mapping[str, Any], terms: Mapping[str, Any], display_hash: str) -> presence.Scope:
    limits = {int(n): v for n, v in terms["limits"].items()}
    return presence.Scope(
        basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=0, limits=limits,
        merchants={s["store_no"]: s["merchant_domain"] for s in basket["stores"] if s["store_no"] in limits},
        total_minor=sum(limits.values()), window_seconds=baskets.APPROVAL_SECONDS,
        line_set_digest=terms["line_set_digest"], display_hash=display_hash)


def _store_scope(basket: Mapping[str, Any], store: Mapping[str, Any], limit_minor: int) -> presence.Scope:
    number = store["store_no"]
    return presence.Scope(
        basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=number, limits={number: limit_minor},
        merchants={number: store["merchant_domain"]}, total_minor=limit_minor,
        window_seconds=baskets.APPROVAL_SECONDS)


def _presence_required() -> JSONResponse:
    # The one refusal for a missing, unverified, mismatched or used proof: it says nothing about which.
    return _error(403, "buyer_presence_required")


async def _confirmed(scope: presence.Scope, presence_ref: str) -> Optional[presence.Verified]:
    """The verifier's confirmation of exactly this scope and reference, or None (no verifier, refused, unknown)."""
    checker = presence.verifier()
    if checker is None:
        return None
    answer = await checker.confirm(scope, presence_ref)
    if (not isinstance(answer, presence.Verified) or answer.presence_ref != presence_ref
            or answer.kind not in presence.KINDS):
        return None
    return answer


async def _started(scope: presence.Scope) -> JSONResponse:
    checker = presence.verifier()
    if checker is None:
        return _error(503, "buyer_presence_unavailable")
    answer = await checker.start(scope)
    if isinstance(answer, presence.Refused):
        return _error(409, "buyer_presence_refused", reason=answer.reason)
    if (not isinstance(answer, presence.Challenge) or answer.kind not in presence.KINDS
            or not baskets._PRESENCE_REF.fullmatch(str(answer.presence_ref)) or not isinstance(answer.step, Mapping)):
        return _error(503, "buyer_presence_unavailable")
    return _ok({"presence_ref": answer.presence_ref, "kind": answer.kind, "step": dict(answer.step)})


async def _ready_terms(scoped: tuple, body: Mapping[str, Any], now: int):
    """(basket, terms) for a ready basket whose current terms equal the body, or an error response."""
    basket = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
    if basket is None:
        return _error(404, "basket_not_found")
    if not agent_rollout.stored_owner(basket["agent_id"], basket["agent_user_ref_hash"]):
        return _error(404, "not_available")
    if basket["phase"] != "ready" or basket["version"] != body["version"]:
        return _error(409, "basket_stale")
    terms = _approval_terms(basket, now)
    if terms is None or terms["limits"] != body["limits"] or terms["line_set_digest"] != body["line_set_digest"]:
        return _error(409, "basket_changed")
    if terms["expired"]:
        return _error(409, "check_expired")
    return basket, terms


@internal_router.post("/{basket_id}/presence")
async def start_basket_presence(
    basket_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """Start the buyer's passkey (or wallet sign-in) for exactly the approval screen's terms (ADR-035 D7.1)."""
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(basket_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "basket_not_found")
    body = _approve_body(await selection_routes._json_body(request, _CREATE_BODY_MAX_BYTES), _TERMS_KEYS)
    if body is None:
        return _error(400, "invalid_basket_state")
    try:
        found = await _ready_terms(scoped, body, _now())
        if isinstance(found, JSONResponse):
            return found
        basket, terms = found
        return await _started(_basket_scope(basket, terms, body["display_hash"]))
    except Exception as exc:
        logger.warning("baskets: presence start failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")


@internal_router.post("/{basket_id}/approve")
async def approve_basket(
    basket_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """The buyer's one approval of every store's limit, under a confirmed proof of the buyer's presence. Records it
    and nothing else (see the module docstring)."""
    if not str(x_agenpas_agent_id or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(basket_id, x_agenpas_agent_id)
    if scoped is None:
        return _error(404, "basket_not_found")
    body = _approve_body(await selection_routes._json_body(request, _CREATE_BODY_MAX_BYTES))
    if body is None:
        return _error(400, "invalid_basket_state")
    now = _now()
    try:
        basket = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
        if basket is None:
            return _error(404, "basket_not_found")
        if basket["approved_at"] is not None:
            # A replay answers only the approval's own proof.
            if not await _same_approval(basket, body):
                return _error(409, "basket_stale")
            return _ok(_page_view(basket))
        found = await _ready_terms(scoped, body, now)
        if isinstance(found, JSONResponse):
            return found
        basket, terms = found
        confirmed = await _confirmed(_basket_scope(basket, terms, body["display_hash"]), body["presence_ref"])
        if confirmed is None:
            return _presence_required()
        approved = await baskets.approve(
            basket_id=scoped[0], agent_id=scoped[1], expected_version=body["version"], now=now,
            line_set_digest=terms["line_set_digest"], display_hash=body["display_hash"],
            consent_version=CONSENT_VERSION, limits={int(n): v for n, v in terms["limits"].items()},
            presence_kind=confirmed.kind, presence_ref=confirmed.presence_ref)
        if approved is None:
            # Lost the compare-and-set: a concurrent approval under the same proof is still this buyer's answer.
            again = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
            if again is not None and again["approved_at"] is not None and await _same_approval(again, body):
                return _ok(_page_view(again))
            return _error(409, "basket_stale")
    except Exception as exc:
        logger.warning("baskets: approve failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    return _ok(_page_view(approved))


async def _paused_store(basket_id: str, store_no: int, agent_header: Optional[str], request: Request, keys: set):
    """The basket, the store and the body for a paused-store action, or an error response."""
    if not str(agent_header or ""):
        return _error(400, "agent_id_required")
    scoped = _scoped(basket_id, agent_header)
    if scoped is None or not 1 <= store_no <= baskets.MAX_STORES:
        return _error(404, "basket_not_found")
    body = await selection_routes._json_body(request, _CREATE_BODY_MAX_BYTES)
    if body is None or set(body) != keys or type(body["store_version"]) is not int:
        return _error(400, "invalid_basket_state")
    basket = await baskets.read(basket_id=scoped[0], agent_id=scoped[1])
    if basket is None:
        return _error(404, "basket_not_found")
    store = next((s for s in basket["stores"] if s["store_no"] == store_no), None)
    if store is None or store["state"] != "paused" or store["version"] != body["store_version"]:
        return _error(409, "basket_stale")
    if keys != {"store_version"} and not agent_rollout.stored_owner(basket["agent_id"], basket["agent_user_ref_hash"]):
        return _error(404, "not_available")
    return basket, store, body


@internal_router.post("/{basket_id}/stores/{store_no}/reapprove")
async def reapprove_basket_store(
    basket_id: str, store_no: int, request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """The buyer's own approval of what a paused store asked (M4), under its own confirmed proof of the buyer's
    presence (a new single-store instruction, ADR-035 D7.1). Records it; the placing driver does the rest."""
    try:
        found = await _paused_store(basket_id, store_no, x_agenpas_agent_id, request,
                                    {"store_version", "limit_minor", "presence_ref"})
        if isinstance(found, JSONResponse):
            return found
        basket, store, body = found
        if type(body["limit_minor"]) is not int or body["limit_minor"] != store["asked_minor"]:
            return _error(409, "basket_changed")
        if not (type(body["presence_ref"]) is str and baskets._PRESENCE_REF.fullmatch(body["presence_ref"])):
            return _error(400, "invalid_basket_state")
        confirmed = await _confirmed(_store_scope(basket, store, body["limit_minor"]), body["presence_ref"])
        if confirmed is None:
            return _presence_required()
        moved = await baskets.reapprove_store(
            basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=store_no,
            expected_version=store["version"], now=_now(), limit_minor=body["limit_minor"],
            presence_kind=confirmed.kind, presence_ref=confirmed.presence_ref)
        if moved is None:
            return _error(409, "basket_stale")
        again = await baskets.read(basket_id=basket["basket_id"], agent_id=basket["agent_id"])
    except Exception as exc:
        logger.warning("baskets: reapprove failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    return _ok(_page_view(again))


@internal_router.post("/{basket_id}/stores/{store_no}/presence")
async def start_store_presence(
    basket_id: str, store_no: int, request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """Start the buyer's passkey for a paused store's own new limit (exactly what it asked)."""
    try:
        found = await _paused_store(basket_id, store_no, x_agenpas_agent_id, request, {"store_version", "limit_minor"})
        if isinstance(found, JSONResponse):
            return found
        basket, store, body = found
        if type(body["limit_minor"]) is not int or body["limit_minor"] != store["asked_minor"]:
            return _error(409, "basket_changed")
        return await _started(_store_scope(basket, store, body["limit_minor"]))
    except Exception as exc:
        logger.warning("baskets: store presence start failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")


@internal_router.post("/{basket_id}/stores/{store_no}/skip")
async def skip_basket_store(
    basket_id: str, store_no: int, request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    """The buyer skips a paused store: it leaves the basket uncharged."""
    try:
        found = await _paused_store(basket_id, store_no, x_agenpas_agent_id, request, {"store_version"})
        if isinstance(found, JSONResponse):
            return found
        basket, store, _ = found
        moved = await baskets.advance_store(
            basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=store_no,
            expected_version=store["version"], to_state="skipped", now=_now(), reason="buyer_skipped")
        if moved is None:
            return _error(409, "basket_stale")
        again = await baskets.read(basket_id=basket["basket_id"], agent_id=basket["agent_id"])
    except Exception as exc:
        logger.warning("baskets: skip failed error_type=%s", type(exc).__name__)
        return _error(503, "temporarily_unavailable")
    return _ok(_page_view(again))
