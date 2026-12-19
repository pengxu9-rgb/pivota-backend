"""The Shop Pay rail's store calls, and the ONE place `complete_checkout` is sent (ADR-036 D2).

Executor `ucp_complete`: Pivota completes the store's own UCP checkout with the buyer's saved Shop Pay instrument,
after the buyer signed in to Shop (services/payment_orchestration/shop_pay_login) and tapped "Pay $X" on our page
(db/shop_pay_rail_ledger.record_pay_confirm). The rail's worker (shop_pay_rail_worker) calls this module; nothing
else does.

── WHY THIS MODULE HAS ITS OWN TRANSPORT ─────────────────────────────────────────────────────────

services/merchant_ucp_checkout stays exactly as it is: its `_ALLOWED_TOOLS` gains nothing and it never carries a
buyer's token. This rail's calls differ in two ways that module must not learn: every call carries the buyer-linked
token (`Authorization: Bearer`, [A] the header is not on Shopify's page; the staging run confirms it), and one tool
is `complete_checkout`. So the rail's calls go through `_post` here, which reuses that module's guards (the merchant
domain check, the public-address check, the apex<->www hop, the bounded read, the envelope reader) and follows no
discovered endpoint: the pinned Shopify path, or nothing.

THE CONNECTION IS PINNED (L3). The store's name is resolved ONCE per host and every address checked
(services/pinned_fetch.resolve_public_addresses: global unicast only, no address that embeds an IPv4 one); the
connection then goes to one of those addresses by number, with TLS SNI and certificate checked against the name. A DNS
answer that changes after the check (rebinding) cannot move a request that carries the buyer's token. One call, its
one apex<->www hop included, ends within CALL_DEADLINE_SECONDS.

── THE ONE SEND PATH ────────────────────────────────────────────────────────────────────────────

`complete_checkout` reaches the wire only through `_send_complete`, which only `complete_once` calls. `_post` refuses
that tool unless it is handed `_COMPLETE_PASS`, an object no other function names (a test reads this file's AST and
holds it to that). `complete_once` refuses unless EVERY one of these holds, in this order, before anything is sent:

  1. the sender flag (SHOP_PAY_COMPLETE_ENABLED) is on, the kill switch (SHOP_PAY_COMPLETE_KILL_SWITCH) is off, and
     the rail flag (SHOP_PAY_RAIL_ENABLED) is on; and no stop row is active (db/shop_pay_rail_stops: the RUNTIME
     kill switch, no deploy needed; unreadable is stopped). The flags are read again right before the journal, and
     the journal's own statement refuses while a stop is active, so a stop written at any moment before it is kept;
  2. a total cap is set for the purchase's currency (SHOP_PAY_COMPLETE_MAX_TOTAL_MINOR, `USD:5000`); unset: refused;
  3. the purchase is an `sp_` row this worker holds, in `awaiting_pay`, with its checkout and the buyer's Pay tap
     and no journal stamp; its market, its agent and (when the fence is set) its store are on the pilot lists;
  4. its buyer-linked token opens, for this row and owner, and is not expired;
  5. a FRESH `get_checkout` reads the same checkout, `ready_for_complete`, whose fingerprint, total, currency and
     instrument label are exactly what the buyer tapped Pay on, within the cap;
  6. the instrument is ONE Shop Pay instrument from that read (handler from the read's own `dev.shopify.shop_pay`
     entry, type `shop_pay`, by `id`, with no `credential` member). Nothing else can be sent: `_send_complete`
     builds the instrument from those three strings and has no parameter for a card, a token or a credential;
  7. the journal is written (db/shop_pay_rail_ledger.begin_complete_as_holder: `completing` and
     `complete_started_at` in one statement, for that fingerprint, while no stop is active). None: nothing is sent.

A store's completed total or currency other than the buyer's tap writes a stop itself (trigger `amount_mismatch`):
no further purchase is begun until a person has looked and cleared it.

Then ONE `complete_checkout`, keyed `pvt-<sp id>-complete` (derived, never regenerated). Never resent.

── WHAT AN ANSWER MEANS (HELD > FAILED) ──────────────────────────────────────────────────────────

  `completed` with an order id                -> `completed`, the order id and its status page.
  `complete_in_progress` / `requires_escalation`
    with a page on the store or shop.app      -> stays `completing`, the buyer's `authenticate` step is that page.
  a refusal whose EVERY code says nothing was
    charged (NOTHING_CHARGED_CODES)            -> `failed`. The set is EMPTY until the staging runs name codes.
  anything else: a timeout, an unreadable
    answer, a refusal, an answer we do not know -> stays `completing`, HELD with a named code, read only afterwards
                                                  (`read_completing`). No automatic resend, ever.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

import db.shop_pay_rail_ledger as ledger
from db import shop_pay_rail_stops as stops
from services import merchant_ucp_checkout as ucp_transport
from services import pinned_fetch
from services.payment_orchestration.pinned_store_transport import _PinnedBackend as _PinnedBackend, _PinnedTransport
from services import ucp_request_signing
from services.agent_card_issuance import validate_merchant_domain
from services import offer_payments
from services.payment_orchestration import promotion_ucp, router, shop_pay_login

logger = logging.getLogger(__name__)

SENDER_ENABLED_ENV = "SHOP_PAY_COMPLETE_ENABLED"
KILL_SWITCH_ENV = "SHOP_PAY_COMPLETE_KILL_SWITCH"
MAX_TOTAL_ENV = "SHOP_PAY_COMPLETE_MAX_TOTAL_MINOR"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: Shopify's names (shopify.dev/docs/agents/carts-and-checkout/shop-pay-handler, read 2026-12-11).
SHOP_PAY_HANDLER_NAME = "dev.shopify.shop_pay"
INSTRUMENT_TYPE = "shop_pay"
STATUS_READY = "ready_for_complete"
STATUS_COMPLETED = "completed"
#: [A] UCP's statuses for "the buyer has a step to take"; Shopify's page names `complete_in_progress`.
STATUS_BUYER_STEP = frozenset({"complete_in_progress", "requires_escalation"})

#: Refusal codes that PROVE nothing was charged. EMPTY: no page read names one, so every refusal after the journal
#: is held. The staging runs (S3) fill this from the store's real answers, one reviewed code at a time.
NOTHING_CHARGED_CODES: FrozenSet[str] = frozenset()

#: Hosts a buyer step (an escalation page) may open, besides the store's own host and its www sibling.
BUYER_STEP_HOSTS = frozenset({"shop.app"})

_TIMEOUT_SECONDS = 12.0
#: One store call end to end (resolve, connect, the hop, the body): the worker's tick budget counts on it.
CALL_DEADLINE_SECONDS = 25.0
_TOOLS = frozenset({"create_checkout", "get_checkout", "complete_checkout"})
#: The one object that lets `_post` send `complete_checkout`. Named only by `_post` and `_send_complete`.
_COMPLETE_PASS = object()
_ID_RE = re.compile(r"^[A-Za-z0-9_.:/=?&-]{1,256}\Z")
_LABEL_TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f<>]{1,64}\Z")
_CAP_RE = re.compile(r"^([A-Z]{3}):([0-9]{1,12})\Z")
_LABEL_PREFIX = "Shop Pay"


def _on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in _TRUTHY


def sender_enabled() -> bool:
    return _on(SENDER_ENABLED_ENV) and not _on(KILL_SWITCH_ENV)


def max_total_minor(currency: str) -> Optional[int]:
    """The cap for `currency` from SHOP_PAY_COMPLETE_MAX_TOTAL_MINOR (`USD:5000,CAD:7000`), or None: no cap set for
    it, and then nothing is completed in it."""
    for entry in (os.getenv(MAX_TOTAL_ENV) or "").replace(" ", "").upper().split(","):
        match = _CAP_RE.match(entry)
        if match and match[1] == str(currency or "").upper():
            return int(match[2])
    return None


# ── errors ───────────────────────────────────────────────────────────────────────────────────

class StoreCallError(Exception):
    """A store call that did not give a checkout. `answered` is True only when the store itself refused (its own
    envelope or `isError`), with its codes; False for everything we could not read (a timeout, a refused hop, a
    status, an unreadable body): then we do not know what the store did."""

    def __init__(self, reason: str, *, answered: bool = False, codes: Tuple[str, ...] = ()):
        super().__init__(reason)
        self.reason = reason
        self.answered = answered
        self.codes = codes


# ── the transport ────────────────────────────────────────────────────────────────────────────

async def _resolve_public(host: str) -> List[str]:
    """The host's addresses, resolved once and every one public; [] when it fails or any address is refused."""
    try:
        return list(await pinned_fetch.resolve_public_addresses(host))
    except Exception:  # noqa: BLE001 - a refused or failed name is not public
        return []


def _codes(message: str) -> Tuple[str, ...]:
    """The store's codes out of `merchant_ucp_checkout`'s refusal text ("merchant refused the checkout: a, b")."""
    _, _, tail = str(message).partition(": ")
    return tuple(c.strip() for c in tail.split(",") if c.strip() and c.strip() != "unspecified")[:16]


async def _post(
    merchant_domain: str, tool: str, arguments: Dict[str, Any], *, bearer: str,
    idempotency_key: Optional[str] = None, _complete: Any = None, answered: Optional[List[str]] = None,
    strict_review: bool = False,
) -> Dict[str, Any]:
    """One call to the store's pinned UCP door with the buyer's token. PRIVATE: every caller is in this module.

    A read or a create may take ONE apex<->www hop. `complete_checkout` NEVER follows a redirect (a second POST with the
    same key and token is a second complete as far as anyone can prove): it is sent to the host that answered the
    sender's fresh read (`answered`, appended with the host that gave each answer), and any 3xx is outcome-unknown."""
    if tool not in _TOOLS:
        raise StoreCallError("tool_not_allowed")
    if tool == "complete_checkout" and _complete is not _COMPLETE_PASS:
        # Before any I/O: only `_send_complete` holds the pass.
        raise StoreCallError("complete_not_allowed_here")
    if not bearer:
        raise StoreCallError("no_buyer_token")
    domain = validate_merchant_domain(merchant_domain)
    addresses = await _resolve_public(domain) if domain else []
    if not domain or not addresses:
        raise StoreCallError("merchant_domain_not_public")
    pins: Dict[str, List[str]] = {domain: addresses}
    meta = dict(ucp_transport.build_meta())
    if idempotency_key:
        meta["idempotency-key"] = idempotency_key
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": dict(arguments, meta=meta)}}
    body_bytes = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    signing = ucp_transport._signing_key_or_none(tool)

    def headers_for(url: str) -> Dict[str, str]:
        if signing is None:
            out = {"Content-Type": "application/json"}
            if idempotency_key:
                out["Idempotency-Key"] = idempotency_key
        else:
            key, keyid = signing
            out = ucp_request_signing.signed_request_headers(
                method="POST", url=url, body=body_bytes, profile_url=ucp_transport.agent_profile_url(),
                idempotency_key=idempotency_key, key=key, keyid=keyid)
        out["Authorization"] = f"Bearer {bearer}"
        return out

    async def exchange() -> Tuple[str, Any]:
        host = domain
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False, trust_env=False,
                                     transport=_PinnedTransport(pins)) as client:
            url = f"https://{host}{ucp_transport._MCP_PATH}"
            headers = headers_for(url)
            started = datetime.now(timezone.utc)
            try:
                resp = await ucp_transport._read_bounded(client, "POST", url, content=body_bytes,
                                                         headers=headers)
            finally:
                # Only this POST is the money action. Signing, journal preparation and
                # preflight can all fail before it. Uncertain transport stays unresolved.
                if tool == "complete_checkout":
                    await offer_payments.shop_dispatch(idempotency_key, started)
            if resp.status_code in ucp_transport._HOP_STATUSES and tool != "complete_checkout":
                sibling = ucp_transport._sibling_host(host, resp.headers.get("location", ""))
                sibling_addresses = (await _resolve_public(sibling)
                                     if sibling and validate_merchant_domain(sibling) == sibling else [])
                if not sibling_addresses:
                    raise StoreCallError(f"http_{resp.status_code}")
                pins[sibling] = sibling_addresses
                url = f"https://{sibling}{ucp_transport._MCP_PATH}"
                host = sibling
                resp = await ucp_transport._read_bounded(client, "POST", url, content=body_bytes,
                                                         headers=headers_for(url))
        return host, resp

    try:
        domain, resp = await asyncio.wait_for(exchange(), timeout=CALL_DEADLINE_SECONDS)
    except StoreCallError:
        raise
    except Exception as err:  # noqa: BLE001 - every transport failure is "we do not know"
        logger.warning("shop_pay_complete: %s unreachable domain=%s error_type=%s", tool, domain, type(err).__name__)
        raise StoreCallError("unreachable") from None
    if resp.refused_encoding or resp.over_limit:
        raise StoreCallError("unreadable")
    if resp.status_code >= 300:
        raise StoreCallError(f"http_{resp.status_code}")
    if answered is not None:
        answered.append(domain)
    try:
        rpc = promotion_ucp.decode_review(resp.content) if strict_review else resp.json()
    except Exception:  # noqa: BLE001
        raise StoreCallError("unreadable") from None
    try:
        return ucp_transport._unwrap(rpc)
    except ucp_transport.MerchantUcpError as err:
        # A refusal the store wrote (`caller_fault`) is an answer; anything else in the envelope is unreadable.
        if err.caller_fault:
            raise StoreCallError("store_refused", answered=True, codes=_codes(str(err))) from None
        raise StoreCallError("unreadable") from None


def _variant_line(row: Dict[str, Any]) -> Dict[str, Any]:
    """The purchase's one line, from its cart link (`https://<store>/cart/<variant>:<qty>`)."""
    path = urlsplit(str(row.get("checkout_url") or "")).path
    match = re.match(r"^/cart/([0-9]{1,20}):([0-9]{1,4})\Z", path)
    if not match or int(match[2]) != int(row.get("quantity") or 0):
        raise StoreCallError("cart_link_unreadable")
    return {"variant_id": match[1], "quantity": int(match[2])}


async def create_checkout(row: Dict[str, Any], *, bearer: str) -> Dict[str, Any]:
    """The purchase's ONE checkout, keyed `pvt-<sp id>-create`. No buyer contact is sent: the store reads the
    buyer's Shop address through the token. `payment` is never sent here."""
    checkout = {
        "line_items": ucp_transport.build_line_items([_variant_line(row)]),
        "attribution": ucp_transport.build_attribution(None),
    }
    return await _post(row["merchant_domain"], "create_checkout", {"checkout": checkout}, bearer=bearer,
                       idempotency_key=ledger.create_idempotency_key(row["id"]))


async def get_checkout(row: Dict[str, Any], *, bearer: str, answered: Optional[List[str]] = None) -> Dict[str, Any]:
    return await _post(row["merchant_domain"], "get_checkout", {"id": str(row["store_checkout_id"])}, bearer=bearer,
                       answered=answered, strict_review=(row.get("state") == "awaiting_pay" and
                                                         os.getenv(promotion_ucp.FLAG) == "1"))


# ── reading a checkout ───────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Instrument:
    id: str
    handler_id: str
    label: str


@dataclass(frozen=True)
class CheckoutView:
    """What the rail reads off a store checkout. The destination is held only in memory, for the page and the
    fingerprint: it is never stored."""

    checkout_id: Optional[str]
    status: str
    currency: Optional[str]
    total_minor: Optional[int]
    subtotal_minor: Optional[int]
    shipping_minor: Optional[int]
    tax_minor: Optional[int]
    lines: Tuple[Tuple[str, int], ...]
    handler_ids: Tuple[str, ...]
    instrument: Optional[Instrument]
    instrument_count: int
    destination: Optional[Tuple[Tuple[str, str], ...]]
    continue_url: Optional[str]
    order_id: Optional[str]
    order_url: Optional[str]
    codes: Tuple[str, ...]
    promotion: Optional[promotion_ucp.Review] = None

    @property
    def country(self) -> Optional[str]:
        return dict(self.destination or ()).get("address_country")


def _minor(value: Any) -> Optional[int]:
    return value if type(value) is int and 0 <= value <= ledger._BIGINT_MAX else None


def _text(value: Any, pattern: "re.Pattern[str]" = _ID_RE) -> Optional[str]:
    return value if isinstance(value, str) and pattern.match(value) else None


def _totals(payload: Dict[str, Any]) -> Dict[str, Optional[int]]:
    """UCP `totals[]`: `{type, amount}` in minor units (as live stores answer). A type listed twice is unreadable."""
    seen: Dict[str, List[Optional[int]]] = {}
    rows = payload.get("totals")
    for entry in rows if isinstance(rows, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("type"), str):
            seen.setdefault(entry["type"], []).append(_minor(entry.get("amount")))

    def one(*names: str) -> Optional[int]:
        found = [v for n in names for v in seen.get(n, [])]
        return found[0] if len(found) == 1 else None

    return {"total": one("total"), "subtotal": one("subtotal"), "shipping": one("fulfillment", "shipping"),
            "tax": one("tax")}


def _shop_pay_handler_ids(payload: Dict[str, Any]) -> Tuple[str, ...]:
    """The ids of the checkout's `dev.shopify.shop_pay` handler entries, from `ucp.payment_handlers` ([A] the
    response path is the profile's; the staging read confirms it)."""
    ucp = payload.get("ucp")
    handlers = ucp.get("payment_handlers") if isinstance(ucp, dict) else None
    entries = handlers.get(SHOP_PAY_HANDLER_NAME) if isinstance(handlers, dict) else None
    ids = [_text(e.get("id")) for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    return tuple(i for i in ids if i)


def _instruments(payload: Dict[str, Any], handler_ids: Tuple[str, ...]) -> Tuple[Optional[Instrument], int]:
    """THE INSTRUMENT RULE: of `payment.instruments[]`, those of a Shop Pay handler this checkout offers, of type
    `shop_pay`, with an id and NO `credential` member. One of them: it. Several: the one marked `selected`, if exactly
    one is. Returns (the instrument or None, how many qualified)."""
    payment = payload.get("payment")
    rows = payment.get("instruments") if isinstance(payment, dict) else None
    ok: List[Tuple[Instrument, bool]] = []
    for entry in rows if isinstance(rows, list) else []:
        if not isinstance(entry, dict) or "credential" in entry:
            continue
        iid, handler = _text(entry.get("id")), _text(entry.get("handler_id"))
        if not iid or handler not in handler_ids or entry.get("type") != INSTRUMENT_TYPE:
            continue
        display = entry.get("display")
        description = _text(display.get("description"), _LABEL_TEXT_RE) if isinstance(display, dict) else None
        label = f"{_LABEL_PREFIX} · {description}" if description else _LABEL_PREFIX
        ok.append((Instrument(iid, handler, label), entry.get("selected") is True))
    if len(ok) == 1:
        return ok[0][0], 1
    chosen = [i for i, selected in ok if selected]
    return (chosen[0] if len(chosen) == 1 else None), len(ok)


_DESTINATION_KEYS = ("first_name", "last_name", "street_address", "extended_address", "address_locality",
                     "address_region", "postal_code", "address_country")


def _destination(payload: Dict[str, Any]) -> Optional[Tuple[Tuple[str, str], ...]]:
    """The one shipping destination ([A] `fulfillment.methods[].destinations[]`, the shape this repo sends): exactly
    one method with exactly one destination, or the one its `selected_destination_id` names."""
    fulfillment = payload.get("fulfillment")
    methods = fulfillment.get("methods") if isinstance(fulfillment, dict) else None
    if not isinstance(methods, list) or len(methods) != 1 or not isinstance(methods[0], dict):
        return None
    dests = [d for d in methods[0].get("destinations") or [] if isinstance(d, dict)] \
        if isinstance(methods[0].get("destinations"), list) else []
    chosen = methods[0].get("selected_destination_id")
    if chosen is not None:
        dests = [d for d in dests if d.get("id") == chosen]
    if len(dests) != 1:
        return None
    out = tuple((k, dests[0][k].strip()) for k in _DESTINATION_KEYS
                if isinstance(dests[0].get(k), str) and dests[0][k].strip() and len(dests[0][k]) <= 200)
    country = dict(out).get("address_country", "")
    return out if re.match(r"^[A-Z]{2}\Z", country) else None


def read_checkout(payload: Any, *, row: Optional[Dict[str, Any]] = None) -> CheckoutView:
    """A checkout answer, read. Every field the payload does not give exactly is None (or empty)."""
    payload = payload if isinstance(payload, dict) else {}
    totals = _totals(payload)
    lines: List[Tuple[str, int]] = []
    raw_lines = payload.get("line_items")
    for entry in raw_lines if isinstance(raw_lines, list) else []:
        item = entry.get("item") if isinstance(entry, dict) else None
        qty = entry.get("quantity") if isinstance(entry, dict) else None
        if isinstance(item, dict) and _text(item.get("id")) and type(qty) is int and qty > 0:
            lines.append((item["id"], qty))
    handler_ids = _shop_pay_handler_ids(payload)
    instrument, count = _instruments(payload, handler_ids)
    order = payload.get("order")
    order = order if isinstance(order, dict) else {}
    currency = payload.get("currency")
    status = payload.get("status")
    return CheckoutView(
        checkout_id=_text(payload.get("id")),
        status=status if isinstance(status, str) and len(status) <= 64 else "",
        currency=currency if isinstance(currency, str) and re.match(r"^[A-Z]{3}\Z", currency) else None,
        total_minor=totals["total"], subtotal_minor=totals["subtotal"], shipping_minor=totals["shipping"],
        tax_minor=totals["tax"], lines=tuple(lines), handler_ids=handler_ids, instrument=instrument,
        instrument_count=count, destination=_destination(payload),
        continue_url=payload.get("continue_url") if isinstance(payload.get("continue_url"), str) else None,
        order_id=_text(order.get("id"), ledger._RAIL_REF_RE),
        order_url=order.get("permalink_url") if isinstance(order.get("permalink_url"), str) else None,
        codes=tuple(ucp_transport.message_codes(payload))[:16],
        promotion=promotion_ucp.review(payload, row, max_total_minor(currency) if isinstance(currency, str) else None),
    )


def fingerprint(view: CheckoutView) -> str:
    """The version of the checkout the buyer is shown and taps Pay on: its id, money, lines, instrument and
    destination, hashed. The page sends it back with the tap; the sender recomputes it from a fresh read."""
    doc = {
        "v": 1, "checkout": view.checkout_id, "currency": view.currency, "total": view.total_minor,
        "subtotal": view.subtotal_minor, "shipping": view.shipping_minor, "tax": view.tax_minor,
        "lines": sorted(view.lines), "instrument": view.instrument.id if view.instrument else None,
        "destination": sorted(view.destination or ()),
    }
    if view.promotion is not None:
        doc["promotion"] = view.promotion.evidence
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def review_deadline(view: CheckoutView, row: Dict[str, Any]) -> Optional[datetime]:
    """The existing buyer window, shortened by this read's session and benefit deadlines."""
    deadline = row.get("buyer_action_expires_at")
    if not isinstance(deadline, datetime):
        return None
    deadline = deadline.astimezone(timezone.utc) if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)
    if view.promotion is not None:
        if view.promotion.expires is None:
            return None
        deadline = min(deadline, datetime.fromtimestamp(view.promotion.expires, tz=timezone.utc))
    return deadline


def payable_refusal(view: CheckoutView, row: Dict[str, Any]) -> Optional[str]:
    """Why this checkout cannot go to the buyer's Pay tap (a `refused` code, the design's words), or None."""
    variant = _variant_line(row)
    if view.lines != ((ucp_transport._variant_gid(variant["variant_id"]), variant["quantity"]),):
        return "checkout_lines_mismatch"
    if not view.handler_ids:
        return "shop_pay_not_offered"
    if view.instrument is None or view.destination is None:
        return "wallet_incomplete"
    if view.country != row.get("market"):
        return "shipping_market_mismatch"
    if view.currency != row.get("currency"):
        return "currency_market_mismatch"
    if view.total_minor is None or view.total_minor <= 0:
        return "checkout_total_unreadable"
    cap = max_total_minor(str(row.get("currency") or ""))
    if cap is not None and view.total_minor > cap:
        return "checkout_total_over_cap"
    if view.promotion is not None:
        deadline = review_deadline(view, row)
        if view.promotion.refused or deadline is None or deadline <= datetime.now(timezone.utc):
            return "checkout_changed"
    if view.status != STATUS_READY:
        return "checkout_not_ready"
    return None


def _buyer_step_url(url: Optional[str], merchant_domain: str) -> Optional[str]:
    """An escalation page the buyer may be sent to: https, no credentials or port, on the store's host, its www
    sibling, or shop.app. FIRST the ledger's own rule (a literal lower-case `https://`, no whitespace or NUL, at most
    2048 characters): a URL this passes is one the ledger stores, so a vetted URL never fails the write it goes to."""
    try:
        ledger._require_https_url(url, "url", required=True)
    except ValueError:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443):
        return None
    store = merchant_domain.lower()
    allowed = {store, f"www.{store}", store[4:] if store.startswith("www.") else store} | set(BUYER_STEP_HOSTS)
    return url if host in allowed else None


# ── the one complete ─────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Outcome:
    """What `complete_once` / `read_completing` did. `sent` is True once the journal was written (a complete may
    have reached the store); `code` names the outcome for the worker's counts and the row."""

    code: str
    sent: bool = False
    retry_seconds: int = 60


async def _send_complete(merchant_domain: str, checkout_id: str, instrument: Instrument, *, bearer: str,
                         idempotency_key: str) -> Dict[str, Any]:
    """THE ONLY `complete_checkout`. The instrument is rebuilt from its id and handler: no `credential`, no card,
    no token in the body ([A] the MCP arguments mirror Shopify's REST body `{payment: {instruments: [...]}}`)."""
    arguments = {"id": checkout_id, "checkout": {"payment": {"instruments": [
        {"id": instrument.id, "handler_id": instrument.handler_id, "type": INSTRUMENT_TYPE, "selected": True}]}}}
    return await _post(merchant_domain, "complete_checkout", arguments, bearer=bearer,
                       idempotency_key=idempotency_key, _complete=_COMPLETE_PASS)


#: How old a buyer's Pay tap may be when the complete is sent: the ledger's own limit, which its begin enforces.
PAY_TAP_MAX_AGE_SECONDS = ledger.PAY_TAP_MAX_AGE_SECONDS


def _tap_is_fresh(row: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    tapped = row.get("pay_confirmed_at")
    if not isinstance(tapped, datetime):
        return False
    tapped = tapped if tapped.tzinfo else tapped.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - tapped < timedelta(seconds=PAY_TAP_MAX_AGE_SECONDS)


def _gate_refusal(row: Dict[str, Any], worker_id: str) -> Optional[str]:
    if not sender_enabled():
        return "complete_sender_off"
    if not router._on(router.SHOP_PAY_RAIL_ENABLED_ENV):
        return "shop_pay_rail_disabled"
    if max_total_minor(str(row.get("currency") or "")) is None:
        return "complete_cap_unset"
    if not (ledger._ID_RE.match(str(row.get("id") or "")) and row.get("state") == "awaiting_pay"
            and row.get("claimed_by") == worker_id and row.get("store_checkout_id")
            and row.get("pay_confirmed_at") and row.get("pay_checkout_fingerprint")
            and row.get("complete_started_at") is None):
        return "not_ready_to_complete"
    if not _tap_is_fresh(row):
        return "pay_tap_stale"
    if row.get("market") not in router.shop_pay_markets():
        return "market_unsupported"
    if str(row.get("agent_id") or "") not in router.shop_pay_pilot_agents():
        return "agent_not_in_pilot"
    fence = router.shop_pay_merchants()
    if fence and router.canonical_shop_pay_merchant(row.get("merchant_domain")) not in fence:
        return "merchant_not_in_pilot"
    return None


async def complete_once(row: Dict[str, Any], worker_id: str) -> Outcome:
    """Send the purchase's one `complete_checkout`, if and only if every rule in this module's docstring holds.
    Never raises once the journal is written: whatever happens after is an Outcome, held unless proven."""
    refusal = _gate_refusal(row, worker_id)
    if refusal:
        return Outcome(refusal, retry_seconds=300)
    if await stops.complete_stopped():
        return Outcome("complete_stopped", retry_seconds=300)
    token = shop_pay_login.open_buyer_token(row)
    if token is None:
        return Outcome("buyer_token_gone")
    door: List[str] = []
    try:
        fresh = read_checkout(await get_checkout(row, bearer=token, answered=door), row=row)
    except StoreCallError as err:
        return Outcome(f"pre_complete_read_{err.reason}"[:64], retry_seconds=30)
    if len(door) != 1:
        return Outcome("pre_complete_read_unreadable", retry_seconds=30)
    fp = fingerprint(fresh)
    # payable_refusal holds the cap (set: the gate above), the status, the lines, the market and the instrument rule.
    if (fresh.checkout_id != row["store_checkout_id"]
            or fp != row["pay_checkout_fingerprint"] or fresh.total_minor != row.get("pay_total_minor")
            or fresh.currency != row.get("pay_currency") or fresh.instrument is None
            or fresh.instrument.label != row.get("pay_instrument_label")):
        return Outcome("checkout_changed", retry_seconds=30)
    refusal = payable_refusal(fresh, row)
    if refusal:
        # An otherwise identical checkout can be temporarily incomplete. Retry the existing
        # read only. A different instrument, amount, benefit or delivery never reaches here.
        if (refusal == "checkout_not_ready" and fresh.status == "incomplete"
                and not fresh.order_id and not fresh.continue_url and not fresh.codes):
            return Outcome("checkout_not_ready", retry_seconds=30)
        return Outcome("checkout_changed", retry_seconds=30)
    # The fresh read took up to a call's deadline: the flags are read again (the stop is read by the begin itself).
    if not sender_enabled() or not router._on(router.SHOP_PAY_RAIL_ENABLED_ENV):
        return Outcome("complete_sender_off", retry_seconds=300)
    try:
        begun = await ledger.begin_complete_as_holder(
            row["id"], worker_id, checkout_fingerprint=fp, tap_max_age_seconds=PAY_TAP_MAX_AGE_SECONDS,
            **({"offer_expires_at": review_deadline(fresh, row)} if fresh.promotion else {}))
    except Exception as err:  # noqa: BLE001 - no journal we know of: nothing is sent (a lost commit is read, not resent)
        logger.error("shop_pay_complete: begin failed purchase=%s error_type=%s", row["id"], type(err).__name__)
        return Outcome("journal_not_written", retry_seconds=60)
    if begun is None:
        return Outcome("journal_not_written", retry_seconds=30)
    # ── the journal is written: from here a complete may reach the store, and nothing below raises ──
    try:
        # The host that answered the fresh read: the store's door, or its www sibling after one hop there.
        answer = read_checkout(await _send_complete(
            door[0], row["store_checkout_id"], fresh.instrument, bearer=token,
            idempotency_key=ledger.complete_idempotency_key(row["id"])))
    except StoreCallError as err:
        if err.answered and err.codes and set(err.codes) <= NOTHING_CHARGED_CODES:
            return await _settle(begun, worker_id, Outcome("complete_declined", sent=True), failed=True)
        code = "complete_refused_unproven" if err.answered else "complete_outcome_unknown"
        return await _hold(begun, worker_id, code, 30)
    except Exception as err:  # noqa: BLE001 - after the journal, every surprise is a hold
        logger.error("shop_pay_complete: complete raised purchase=%s error_type=%s", row["id"], type(err).__name__)
        return await _hold(begun, worker_id, "complete_outcome_unknown", 30)
    return await _apply_answer(begun, worker_id, answer, first_answer=True)


async def read_completing(row: Dict[str, Any], worker_id: str) -> Outcome:
    """A `completing` row: READ ONLY. `get_checkout` with the buyer's token while it lasts; the token gone, the row
    waits for the store's order webhook or an operator (the token is erased at its expiry)."""
    token = shop_pay_login.open_buyer_token(row)
    if token is None:
        if row.get("buyer_token_ciphertext"):
            await ledger.erase_token_as_holder(row["id"], worker_id)
        return await _hold(row, worker_id, "held_token_gone", 3600)
    try:
        answer = read_checkout(await get_checkout(row, bearer=token))
    except StoreCallError as err:
        return await _hold(row, worker_id, f"held_read_{err.reason}"[:64], _backoff(row))
    return await _apply_answer(row, worker_id, answer, first_answer=False)


def _backoff(row: Dict[str, Any]) -> int:
    started = row.get("complete_started_at")
    if not isinstance(started, datetime):
        return 60
    age = (datetime.now(timezone.utc) - (started if started.tzinfo else started.replace(tzinfo=timezone.utc)))
    return 15 if age < timedelta(minutes=2) else 60 if age < timedelta(minutes=15) else 300


async def _apply_answer(row: Dict[str, Any], worker_id: str, answer: CheckoutView, *, first_answer: bool) -> Outcome:
    if answer.checkout_id is not None and answer.checkout_id != row.get("store_checkout_id"):
        return await _hold(row, worker_id, "held_answer_other_checkout", 300)
    if answer.status == STATUS_COMPLETED and answer.order_id and answer.checkout_id is not None:
        order_url = _buyer_step_url(answer.order_url, str(row["merchant_domain"]))
        # The order exists: completed, whatever it cost. A total or currency other than the buyer's tap is FLAGGED on
        # the row (completed_amount_mismatch) for a person, never hidden and never a reason to hold an order.
        mismatch = answer.total_minor != row.get("pay_total_minor") or answer.currency != row.get("pay_currency")
        if mismatch:
            logger.error("shop_pay_complete: completed amount differs from the tap purchase=%s", row["id"])
        return await _settle(row, worker_id, Outcome("completed_amount_mismatch" if mismatch else "completed", sent=True),
                             merchant_order_id=answer.order_id, merchant_order_status_url=order_url,
                             flag=COMPLETED_AMOUNT_MISMATCH if mismatch else None)
    if answer.status in STATUS_BUYER_STEP and answer.continue_url:
        url = _buyer_step_url(answer.continue_url, str(row["merchant_domain"]))
        if url is None:
            return await _hold(row, worker_id, "held_buyer_step_unvetted", _backoff(row))
        if row.get("buyer_action_url") != url:
            await ledger.set_buyer_step_as_holder(row["id"], worker_id, url=url)
        return await _hold(row, worker_id, "waiting_on_buyer_step", _backoff(row))
    known = answer.status in STATUS_BUYER_STEP or not first_answer
    code = "held_waiting_on_store" if known else "held_complete_answer_unknown"
    return await _hold(row, worker_id, code, _backoff(row))


#: The code a completed row carries when the store's total or currency is not the buyer's tap.
COMPLETED_AMOUNT_MISMATCH = "completed_amount_mismatch"


async def _settle(row: Dict[str, Any], worker_id: str, outcome: Outcome, *, failed: bool = False,
                  flag: Optional[str] = None, **fields: Any) -> Outcome:
    try:
        # Two literal targets, not one computed: tests/test_terminal_write_dispatch_invariant reads every ending write.
        if failed:
            written = await ledger.transition_as_holder(
                row["id"], worker_id, from_states=["completing"], to_state="failed", last_error_code=outcome.code,
                **fields)
        else:
            written = await ledger.transition_as_holder(
                row["id"], worker_id, from_states=["completing"], to_state="completed", last_error_code=flag, **fields)
    except Exception as err:  # noqa: BLE001
        logger.error("shop_pay_complete: settle write failed purchase=%s error_type=%s", row["id"],
                     type(err).__name__)
        written = None
    if written is None:
        return await _hold(row, worker_id, "held_settle_not_written", 60)
    if flag == COMPLETED_AMOUNT_MISMATCH:
        await _stop_after_mismatch(row)
    if failed or flag:
        await offer_payments.observe("shop_pay", row["id"], "declined" if failed else "conflict")
    else:
        await offer_payments.observe("shop_pay", row["id"], "rail_completed",
                                     amount_minor=row.get("pay_total_minor"), currency=row.get("pay_currency"))
    return outcome


async def _stop_after_mismatch(row: Dict[str, Any]) -> None:
    """A store charged other than the buyer's tap: alert, and stop every further begin until a person clears it.
    Never raises (the order exists and is already recorded)."""
    from utils import money_alerts

    money_alerts.emit("shop_pay_completed_amount_mismatch", purchase_id=row["id"],
                      tapped_minor=row.get("pay_total_minor"), tapped_currency=row.get("pay_currency"))
    try:
        await stops.stop_completes(stop_trigger="amount_mismatch", reason=COMPLETED_AMOUNT_MISMATCH,
                                   stopped_by="shop_pay_complete", purchase_id=row["id"])
    except Exception as err:  # noqa: BLE001 - the alert above still pages
        logger.error("shop_pay_complete: stop after mismatch not written purchase=%s error_type=%s", row["id"],
                     type(err).__name__)


async def _hold(row: Dict[str, Any], worker_id: str, code: str, retry_seconds: int) -> Outcome:
    try:
        await ledger.release_claim(row["id"], worker_id, last_error_code=code,
                                   next_poll_at=datetime.now(timezone.utc) + timedelta(seconds=retry_seconds))
    except Exception as err:  # noqa: BLE001 - the stale lease is taken back; the row stays held
        logger.error("shop_pay_complete: hold write failed purchase=%s error_type=%s", row["id"], type(err).__name__)
    await offer_payments.observe("shop_pay", row["id"], "held")
    return Outcome(code, sent=True, retry_seconds=retry_seconds)
