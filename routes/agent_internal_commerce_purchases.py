"""`GET /agent/internal/commerce/purchases/{purchase_id}`: the server-to-server purchase read (AgenPas),
and `POST /agent/internal/commerce/purchases/{purchase_id}/consents`: the AgenPas consent write.

The buyer opens a signed AgenPas link on the gateway. They hold no agent key and no JWT, and the gateway
never stores a partner's credentials, so the gateway reads the purchase here, server to server.

  AUTH   `X-Internal-Key` must equal AGENPAS_INTERNAL_READ_KEY, a key DEDICATED to this read: a key that
         reads any agent's purchase must not share scope with the introspect key
         (AGENT_AUTH_INTROSPECT_INTERNAL_KEY), which this route never accepts. Compared in constant time,
         as bytes. Missing on the server, or shorter than INTERNAL_READ_KEY_MIN_LENGTH (32) characters:
         503, never open. Missing or wrong in the request: 401.
  SCOPE  `X-Agenpas-Agent-Id`, the agent id the gateway verified on the signed link. The read is scoped
         by (agent id, purchase id) IN SQL (db/agent_purchase_ledger.get_for_agent): another agent's
         purchase and no purchase are the same 404. NOT by the end user: the gateway's `usr_…` ref is not
         the backend's agent-user hash, so there is nothing to scope by. `X-Agenpas-Agent-User-Ref`, if
         sent, is ignored on purpose.
  BODY   the SAME unified body `GET /agent/v2/commerce/purchases/{id}` returns, built by the same
         builders (services/payment_orchestration/purchase_view, through the public route's
         `_unified_for`), from the parent's own owner identity: no PII, no rail ids, only vetted URLs.
  DIAL   AGENPAS_INTERNAL_READ_ENABLED, default off, read WHEN THE APP IS BUILT (`mount`, called by
         main.py). Off: the route is not registered at all, so every method on the path, and the OpenAPI
         schema, answer exactly as for a path that does not exist. TURNING IT ON NEEDS A RESTART (a new
         revision). The dial is also checked on every request: turned off without a restart, a GET answers
         the unknown-route 404 before the key is looked at (other methods then answer 405 until the restart).

`POST /agent/internal/commerce/purchases/{purchase_id}/shipping-address`: the buyer's own shipping address and
email, from the gateway's form, for an A2A-rail purchase the agent opened without them (the owner's decision: the
agent sends it; if not, AgenPas asks). SAME router, so the same dial (registered only when it is on at build),
the same key and the same (agent id, purchase id) scoping; `X-Agenpas-Agent-User-Ref` is read and ignored.

  BODY   flat JSON: email, firstName, lastName, phone, addressLine1, addressLine2, city, region, postalCode,
         country (the door's names). A part the row already has may be left out; a part that is sent is
         read whole, by the door's rules (services/payment_orchestration/a2a_shipping_address). US only.
  WRITE  a compare-and-swap (db/a2a_rail_ledger.submit_shipping_address): only while the row waits
         (`opened`, a part empty, the deadline not passed) and only into the empty part; the row is then due
         at once, so the worker's next tick goes on.
  CAPTURE and CONSENT, checked after the key, the scoping and the not-found, BEFORE the body is parsed and
         before any write: capture off now (a2a_shipping_address.capture_enabled: a dial turned off while the
         purchase waited) is 409 {"error": "shipping_address_not_collected"}; with no consent row for (a2a, rail
         purchase, shipping_address, epoch 0) it is 409 {"error": "consent_required"}; a failed consent read is a
         503 (fail closed). Nothing is written on any of them. (ErrorHandlerMiddleware re-wraps a 409: the
         gateway reads `detail.error`.)
  ANSWER 200 the unified view (as the read) | 422 {"status": "error", "error": "invalid_shipping_address",
         "field_errors": {field: code}} with codes required / invalid / too_long / unsupported, never a value | 409
         {"error": "shipping_address_conflict"} when the row no longer waits and what it holds differs (the
         SAME contact again is a 200) or it is not an A2A-rail purchase | 404 | 400 agent_id_required | 401 |
         503. Nothing of the body is logged, echoed or put in an exception.

The GET writes nothing, heals no parent (a rail purchase whose parent row is still missing is a 404
here until the events job or a public read heals it) and calls no rail. Valid `X-Internal-Key`
headers for `AGENPAS_INTERNAL_READ_KEY` (and `AGENPAS_INTERNAL_CONSENT_KEY` on `POST .../consents`)
are exempt from `middleware/rate_limiter.py` so enabling `ANON_RATE_LIMIT_PER_IP_RPM` does not
bucket all gateway buyer-page requests under one egress IP.

CONSENT (services/payment_orchestration/purchase_consent.py has the design). With AGENPAS_CONSENT_GATE on
(default off, read per request), the GET body is gated like every other surface (no rail card / approval
URL before a consent) and, for a state that asks for one, carries a `consent` block:
`{required, step, satisfied, available, terms_version, privacy_version, terms_url, privacy_url,
offer: {id, issued_at}}` (the versions and urls only when configured; the offer only while available and
not yet satisfied). Gate off: no block, the body is byte for byte what it was.

THE REMEMBERED BROWSER (AGENPAS_BROWSER_MEMORY_ENABLED, default off, and only while the card choice runs;
db/a2a_rail_ledger has the design). The card step's consent may carry `browser_buyer`, the SHA-256 of a random cookie of the
AgenPaz page: a purchase that waits for that step is then made for that browser, so a card added through one assistant is there
for the next. The GET body says `browser_memory: true` while that is on offer (no acceptance yet). The POST's answer says
`browser`: "linked" or "not_offered" (the consent is recorded either way; off is always the latter), or it is 409 {"error": "browser_busy"} (a worker holds the row for a moment: nothing was recorded, send it again).
A purchase made for a browser says so beside its cards: `browser_buyer` on the GET body (and the card choice's answer) with a
`card_choice` or `payment_card`, whatever the switch says. THE GATEWAY MUST show those cards only to a page that holds that
cookie: the link is no proof, the agent holds it too. Never in the public route or the webhooks.

THE WRITE is a SECOND router with its OWN key and its OWN dial, so the read key stays read-only:
  AUTH   `X-Internal-Key` must equal AGENPAS_INTERNAL_CONSENT_KEY (>= 32 characters, and not equal to the
         read key: a write key that is also the read key is no separate key). Missing / short / equal to
         the read key on the server: 503. Missing or wrong in the request (the read key included): 401.
  SCOPE  `X-Agenpas-Agent-Id`, as for the read. A `pp_` id is normalised to its rail id; the consent is
         keyed on (rail, rail purchase id, step, approval epoch) and the rail row is read agent-scoped,
         so the write does not need the parent row (it heals it best effort, after every check passed).
  BODY   exactly `{step, offer_id, issued_at, terms_version, privacy_version}` (strings, <= 1 KiB; on the card step
         also `browser_buyer`, above): the offer
         the GET showed (not exactly that shape: 400 consent_refused). Accepted only when the versions are
         the configured ones (else 409 consent_stale), the purchase is not final and is in that step (else
         409 consent_stale), the offer's HMAC (which binds the agent id too) verifies (else 400
         consent_refused; 409 consent_stale when it verifies only under the previous secret) and it is at least AGENPAS_CONSENT_MIN_DWELL_SECONDS old (else
         409 consent_too_soon) and at most 1800 s (else 409 consent_stale). Configuration or offer secret
         missing: 503 consent_unavailable. Any refusal writes nothing. A repeat is the same one row
         (201 when this call wrote it, 200 when it already existed). Calls no rail.
  DIAL   AGENPAS_CONSENT_WRITE_ENABLED, default off, read at build (`mount`) like the read's dial: off, the
         route is not registered (the OpenAPI schema is unchanged); turned off without a restart, the
         write answers the unknown-route 404 before the key is looked at.

THE PRODUCT IMAGE (AGENPAS_PRODUCT_IMAGE_ENABLED, default off, read per request). On, a GET body, either rail,
carries a top-level `product_image_url` (a clean public https URL) only when the catalog has an image that is
surely of the variant bought (services/payment_orchestration/purchase_product_image: the bought sku's own image,
or the product's for a one-variant product whose purchase names no variant; never a copied hero image).
The gateway fetches it server-side for the page; the buyer's browser never loads a store's host. None, or a
failed read: no field, never a 503. Never in the public route or the webhooks. Off: the body is byte for byte
what it was.

THE CARD (AGENPAS_PAYMENT_CARD_ENABLED, default off, read per request). On, a GET body carries a top-level
`payment_card = {network, last4}` (network the partner's own word, e.g. "VISA", or null):
  * Reap, once the purchase's checkout is bound to a card (awaiting_approval, processing, completed, under the
    dispatch journal: db/reap_agentic_ledger.get_payment_card_for_owner says why that row's enrollment IS the paying
    card); never before the checkout exists;
  * A2A, once the token is minted on the card (awaiting_authorization, paying, completed): the network and last four
    from the rail's own card list, recorded for that card (migration 298; db/a2a_rail_ledger.get_payment_card_for_owner),
    and only while the row still names that card. Never the checkout answer's cardLast4 (the token's).
Never in the public route or the webhooks: only the buyer's page shows it. A failed card read drops the field (the page
shows no card), never the body. Off: the body is byte for byte what it was.

THE CARD CHOICE (AGENPAS_CARD_PICKER_ENABLED, default off, read per request, and only with AGENPAS_CONSENT_GATE on too;
db/a2a_rail_ledger has the design). On,
an A2A-rail purchase whose order is locked waits, before any token is asked for, for the buyer to confirm a card; while
it waits, a GET body carries a top-level
`card_choice = {confirmed, new_card, expires_at, cards: [{handle, network, last4, added_at, selected}]}` (`new_card`: the
buyer asked to add a new card and the worker is about to open the card page; `new_card_spent: true` once no new card may be
asked for any more, and `late: true` on a card added after the buyer went back, below): the buyer's ACTIVE cards
as the worker last read them from the rail (newest first; `selected` is the card the purchase will be paid with unless
the buyer picks another). `handle` names a card for THIS purchase only (an HMAC under this router's key, never the
rail's card id). No field
otherwise (another rail, no card list recorded, past the token or the deadline) or when the read fails (never a 503).
Never in the public route or the webhooks.

`POST /agent/internal/commerce/purchases/{purchase_id}/card-choice`: the buyer's confirmation, from the page's Approve, or
their "Add a new card" (migration 301).
SAME router as the read (its dial, key and scoping, like the shipping-address write).
  BODY   exactly `{"handle": "<24 hex>"}`, or exactly `{"new_card": true}`, or exactly `{"saved_card": true}` (back to the
         saved cards, below), at most 256 bytes (else 400 {"error": "invalid_card_choice"}). `new_card` records the request (db/a2a_rail_ledger.request_new_card, the same
         conditions as the confirmation): the worker leaves the wait for the rail's card page, binds the new card, takes
         it as the confirmed card and locks the order again. A repeat is the same answer; a saved card after it, or a
         new card after a saved one was confirmed, is 409 card_choice_closed.
  CONSENT checked before the body is read: no consent row for (a2a, rail purchase, approval, its epoch) is 409
         {"error": "consent_required"} (the page offers the terms first); a failed consent read is a 503.
  WRITE  a compare-and-swap (db/a2a_rail_ledger.confirm_card_choice) on exactly the cards it read just before (a
         handle is fixed for its purchase): sets the card, records the confirmation and makes the row due at once (the
         worker then asks for the token on it).
  ANSWER 200 the unified view with its `card_choice` (confirmed) | 409 {"error": "card_choice_unavailable"} (the dial
         off) | 409 {"error": "consent_required"} | 409 {"error": "card_choice_closed"} (not an A2A purchase, not waiting on a card, or already confirmed
         with another card; the same card again is a 200) | 409 {"error": "card_choice_stale"} (the handle is not one
         of the cards the purchase now offers, the list changed, or the worker holds the purchase this moment:
         re-read and send again) | 400 | 404 | 401 | 503. A 4xx is re-wrapped by ErrorHandlerMiddleware (the
         gateway reads `detail.error`). Calls no rail; nothing of the body is logged.
  BACK TO THE SAVED CARDS (db/a2a_rail_ledger has the design). While a new card is waited for and the buyer has a card of
         before, a GET body (and this POST's answer) carries a top-level `can_use_saved_card: true`; no field otherwise, or on
         a failed read. `{"saved_card": true}` takes the request back in one statement, under the row's lock: the worker locks
         the price and reads the cards again, then waits for the choice as before, by the deadline the purchase already had.
         The card on the partner's page is not this purchase's any more, whenever it is finished. 200 the unified view (a
         repeat too) | 409 {"error": "new_card_added"} (the new card is confirmed already: the purchase goes on with it) | 409
         {"error": "purchase_busy"} (a worker holds the purchase this moment: send it again) | 409 card_choice_closed.

ANOTHER CARD PAGE (A2A_RAIL_CARD_RETRY_ENABLED on this service, default off, read per request;
services/payment_orchestration/a2a_card_page_again has the rule). On, while a purchase waits on the partner's card page, a GET body
carries `card_page_again: {"number": 0..2, "again": "yes" | "asked" | "no"}`: how many pages were opened over an earlier one, and
whether the buyer may ask for the next. Never in the public route, the events or the webhooks; a failed read drops it.
`POST /agent/internal/commerce/purchases/{purchase_id}/card-page`: the buyer says that their card was not added. SAME router (its
dial, key and scoping).
  BODY   exactly `{"number": n}`, the number the page showed.
  WRITE  under the row's lock: a mark on the purchase, which is then due at once. The worker reads the cards first, and opens
         another page only when none can pay. Nothing is approved or charged.
  ANSWER 200 what a GET answers (a repeat too, or a press on a page that has a later one already) | 409 {"error":
         "card_page_closed"} (no card page to ask for another of, no more of them, the switch off, or another rail) | 409
         {"error": "purchase_busy"} (a worker holds the purchase this moment: send it again) | 400 {"error": "invalid_card_page"}
         | 404 | 401 | 503.

A BUYER WITH NO CARD YET (the worker's AGENPAS_APPROVE_WITH_FIRST_CARD_ENABLED, default off) waits for the same choice, with the
price locked: `card_choice` then has no `cards` and says `first_card: true`, and the only answer is `new_card`. Their approval's
terms, the address and its change, and the deadline are the choice's own.

THE KIND OF CARD (AGENPAS_CARD_KIND_ENABLED, default off, read per request; payment_programs.networks_offered, migration 342).
On, wherever the buyer's next press can open the card page (the card step's offer, or an open card choice), a GET body and
the card-choice POST's answer carry a top-level `card_networks` (["visa", "mastercard"]): the kinds that can pay here, or
only the one already stated. The page lists each and sends the one picked as `card_network`, beside
`new_card` in the card-choice body or in the card step's consent. It is stored as the purchase's stated method, in the same
transaction, so the partner's page that opens is the one for that card. One that is not offered (any more) is
409 card_choice_stale / consent_stale and nothing is recorded: read again. Going back to the saved cards takes it back.
While the partner's page for one kind of card is the one to open, the GET body says so: `card_page_network` ("mastercard").
Left out, all goes on as before. Never in the public route or the webhooks.

THE SHIP-TO (AGENPAS_SHIP_TO_ENABLED, default off, read per request; services/payment_orchestration/a2a_ship_to). On, a
GET body of an A2A-rail purchase carries a top-level `token_requested` (yes / no) and, while the purchase is at or on its
way to the approval and its checkout could be sent, `ship_to`: the name and address the checkout would be sent, no email,
no phone. Added after the shared view: never in `detail`, the public route, the events or the webhooks, never logged. A
failed read drops both. Such an answer is `Cache-Control: no-store`. Off: the body is byte for byte what it was. The card-choice POST's answer carries the same members (the
page goes on from it); the shipping-address and consent answers do not.

THE CHANGE OF THE DELIVERY DETAILS (AGENPAS_DELIVERY_CHANGE_ENABLED, default off, read per request, and only with the ship-to
and the card choice on; services/payment_orchestration/a2a_delivery_details has the rule). On, wherever `ship_to` is carried, so
are `ship_to_email` and `ship_to_ref` (names exactly these details), and `can_change_ship_to: true` while the buyer may change
them. The card-choice POST must then carry the `ship_to_ref` of the address the page showed beside `handle` or `new_card`, else
409 {"error": "ship_to_changed"}: the page reads again and shows the buyer what is there now. Off: the bodies are what they were
(a `ship_to_ref` sent all the same is ignored).

`POST /agent/internal/commerce/purchases/{purchase_id}/ship-to`: the change. SAME router (its dial, key and scoping).
  BODY   the shipping-address write's flat JSON, whole (the phone may be left out: the page never shows it, the stored one
         stays), and `ship_to_ref`. The country is the purchase's own.
  WRITE  under the row's lock, and only in place of exactly the details `ship_to_ref` names, while the purchase waits for the
         card choice and nothing is approved. Its price, its cards and its deadline stay.
  ANSWER 200 what the card-choice POST answers (a repeat of the same details too) | 422 {"error": "invalid_shipping_address",
         "field_errors": {field: code}}, never a value | 409 {"error": "ship_to_changed"} (the page showed other details: read
         again) | 409 {"error": "ship_to_closed"} (approved, or not waiting any more) | 409 {"error": "purchase_busy"} (send it
         again in a moment) | 409 {"error": "ship_to_change_unavailable"} (the switch off, or another rail) | 400 | 404 | 401 |
         503. Calls no rail; nothing of the body is logged.

THE AGENT'S NAME. A GET body, either rail, carries a top-level `agent_display_name` (a string), the page's
"Requested by" line: the name set by hand in agents.buyer_display_name (migration 297, a gated one-off) when that
column is not NULL (it wins, and never falls through: '' hides a portal name), else the name the purchase's agent
registered with in the developer portal (agents.agent_name) unless db/agents.portal_name_is_blocked (a payment
brand, a bank, "secure", Pivota or AgenPaz in a common lookalike spelling, a non-ASCII Latin letter or a letter of
a script outside the allowlist, Latin mixed with Cyrillic or Greek, or a placeholder). A rename hides it until checked again (PUT /agents/{agent_id}). Never a fallback (the user's full name, a legacy
`name`, "Agent", "Unknown"). No name, one without a name's shape (db/agents.clean_buyer_display_name, never
repaired) or a failed read: no field, never a 503. No dial. Not in the public route or the webhooks: the agent
knows its own name.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

import db.a2a_rail_ledger as a2a_ledger
import db.agent_purchase_consents as consents_db
import db.agents as agents_db
import db.agent_purchase_ledger as purchases
import db.purchase_action_guard as action_guard
import db.reap_agentic_ledger as reap_ledger
import services.payment_orchestration.purchase_product_image as product_image
import db.reap_continuation as continuation
from db.database import database
from db.schema_guard import is_lock_timeout
from routes import agent_commerce_purchases as public
from services.payment_orchestration import a2a_markets, a2a_ship_to
from services.payment_orchestration import a2a_delivery_details as delivery_details
from services.payment_orchestration import a2a_shipping_address as shipping_capture
from services.payment_orchestration import payment_programs, purchase_consent
from services.payment_orchestration.purchase_reconciliation import needs_reconciliation
from services.payment_orchestration.rails import RAIL_ID_PREFIX

logger = logging.getLogger(__name__)

AGENPAS_INTERNAL_READ_ENABLED_ENV = "AGENPAS_INTERNAL_READ_ENABLED"
#: This route's own key. Not the introspect key: that one is held for other /agent/internal routers.
INTERNAL_KEY_ENV = "AGENPAS_INTERNAL_READ_KEY"
#: A configured key shorter than this counts as missing (503): a short key is a guessable key.
INTERNAL_READ_KEY_MIN_LENGTH = 32
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: An agent id as the gateway passes it: an opaque id, checked before any bind (a NUL on Postgres raises).
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")


#: The card on the GET body (see THE CARD above). Read per request.
AGENPAS_PAYMENT_CARD_ENABLED_ENV = "AGENPAS_PAYMENT_CARD_ENABLED"
AGENPAS_PRODUCT_IMAGE_ENABLED_ENV = "AGENPAS_PRODUCT_IMAGE_ENABLED"


def is_enabled() -> bool:
    return (os.getenv(AGENPAS_INTERNAL_READ_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def payment_card_enabled() -> bool:
    return (os.getenv(AGENPAS_PAYMENT_CARD_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def product_image_enabled() -> bool:
    return (os.getenv(AGENPAS_PRODUCT_IMAGE_ENABLED_ENV) or "").strip().lower() in _TRUTHY


async def _payment_card(parent: Dict[str, Any], agent_id: str, owner: str) -> Optional[Dict[str, Any]]:
    """The card the purchase pays with, or None (no card yet, another rail, or a failed read: never a 503). Reap: the
    bound checkout's enrollment. A2A: the card the token was minted on, from the rail's own card list (migration 298)."""
    read = {"reap": reap_ledger.get_payment_card_for_owner, "a2a": a2a_ledger.get_payment_card_for_owner}.get(
        str(parent.get("rail") or ""))
    if read is None:
        return None
    try:
        return await read(str(parent["rail_purchase_id"]), agent_id, owner)
    except Exception as exc:  # noqa: BLE001 - the card is decoration: its fault drops it, never the body
        logger.warning("agent_internal_purchases: card read failed error_type=%s", type(exc).__name__)
        return None


async def _product_image(parent: Dict[str, Any], agent_id: str, owner: str) -> Optional[str]:
    """The image URL of what the purchase bought (services/payment_orchestration/purchase_product_image), or
    None: none that is surely the bought variant's, or a failed read (never a 503)."""
    try:
        return await product_image.product_image_for_owner(
            str(parent.get("rail") or ""), str(parent["rail_purchase_id"]), agent_id, owner)
    except Exception as exc:  # noqa: BLE001 - the image is decoration: its fault drops it, never the body
        logger.warning("agent_internal_purchases: product image read failed error_type=%s", type(exc).__name__)
        return None


def _handle_key() -> str:
    """The key card handles are keyed with: this router's own key (the route answered, so it is configured)."""
    return str(os.getenv(INTERNAL_KEY_ENV) or "").strip()


def _card_choice_view(purchase_id: str, choice: Dict[str, Any]) -> Dict[str, Any]:
    expires_at = choice.get("expires_at")
    late = choice.get("late") or ()
    return {
        **({"choose_another": True} if choice.get("choose_another") else {}),
        **({"new_card_spent": True} if choice.get("new_card_spent") else {}),
        **({"first_card": True} if choice.get("first_card") else {}),
        "confirmed": bool(choice.get("confirmed")),
        "new_card": bool(choice.get("new_card")),
        "expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else None,
        "cards": [
            {"handle": a2a_ledger.card_handle(purchase_id, o["id"], _handle_key()), "network": o.get("network"),
             "last4": o.get("last4"), "added_at": o.get("added_at"), "selected": o["id"] == choice.get("selected"),
             **({"late": True} if o["id"] in late else {})}
            for o in choice["options"]
        ],
    }


async def _card_choice(parent: Dict[str, Any], agent_id: str, owner: str) -> Optional[Dict[str, Any]]:
    """The card choice the purchase offers (see THE CARD CHOICE above), or None: another rail, nothing to choose, or a
    failed read (never a 503)."""
    if str(parent.get("rail") or "") != "a2a":
        return None
    rail_id = str(parent["rail_purchase_id"])
    try:
        choice = await a2a_ledger.get_card_choice_for_owner(rail_id, agent_id, owner)
    except Exception as exc:  # noqa: BLE001 - the choice is the page's: its fault drops it, never the body
        logger.warning("agent_internal_purchases: card choice read failed error_type=%s", type(exc).__name__)
        return None
    return _card_choice_view(rail_id, choice) if choice is not None else None


async def _can_use_saved_card(parent: Dict[str, Any], agent_id: str, owner: str, view: Dict[str, Any]) -> Dict[str, Any]:
    """See BACK TO THE SAVED CARDS above. {} for another rail or step, when it is not possible, or on a failed read."""
    if (str(parent.get("rail") or "") != "a2a" or view.get("state") not in ("needs_payment_method", "locking")
            or view.get("reconciliation_required") or not a2a_ledger.card_picker_active()):
        return {}
    try:
        row = await a2a_ledger.get_purchase_for_owner(str(parent["rail_purchase_id"]), agent_id, owner)
        return {"can_use_saved_card": True} if row is not None and a2a_ledger.can_use_saved_card(row) else {}
    except Exception as exc:  # noqa: BLE001 - its fault drops it, never the body
        logger.warning("agent_internal_purchases: saved card read failed error_type=%s", type(exc).__name__)
        return {}


async def _card_page_again(parent: Dict[str, Any], agent_id: str, owner: str, view: Dict[str, Any]) -> Dict[str, Any]:
    """See ANOTHER CARD PAGE above. {} for another rail or step, with the switch off, or on a failed read."""
    from services.payment_orchestration import a2a_card_page_again

    if (str(parent.get("rail") or "") != "a2a" or view.get("state") != "needs_payment_method"
            or view.get("reconciliation_required") or not a2a_card_page_again.enabled()):
        return {}
    try:
        row = await a2a_ledger.get_purchase_for_owner(str(parent["rail_purchase_id"]), agent_id, owner)
        offer = a2a_card_page_again.offer(row) if row is not None else None
        return {"card_page_again": offer} if offer is not None else {}
    except Exception as exc:  # noqa: BLE001 - its fault drops it, never the body
        logger.warning("agent_internal_purchases: card page read failed error_type=%s", type(exc).__name__)
        return {}


async def _card_networks(parent: Dict[str, Any], agent_id: str, owner: str, view: Dict[str, Any]) -> Dict[str, Any]:
    """See THE KIND OF CARD above. {} when the buyer's next press opens no card page, or on a failed read."""
    if (not payment_programs.card_kind_enabled() or str(parent.get("rail") or "") != "a2a"
            or view.get("reconciliation_required")):
        return {}
    if view.get("state") == "needs_payment_method" and (view.get("next_action") or {}).get("url"):
        return await _card_page_network(parent, agent_id, owner)
    choice, consent = view.get("card_choice"), view.get("consent")
    choosing = purchase_consent.card_choice_open(choice) and not choice.get("new_card_spent")
    first = isinstance(consent, dict) and consent.get("step") == purchase_consent.CARD_STEP and "offer" in consent
    if not choosing and not first:
        return {}
    try:
        row = await a2a_ledger.get_purchase_for_owner(str(parent["rail_purchase_id"]), agent_id, owner)
        if row is None or not (choosing or a2a_ledger.card_consent_waits(row)):
            return {}
        networks = payment_programs.networks_offered("a2a", row)
        return {"card_networks": networks} if networks else {}
    except Exception as exc:  # noqa: BLE001 - its fault drops it, never the body
        logger.warning("agent_internal_purchases: card networks read failed error_type=%s", type(exc).__name__)
        return {}


async def _card_page_network(parent: Dict[str, Any], agent_id: str, owner: str) -> Dict[str, Any]:
    """The one kind of card the page now open takes, as the worker marked it when it was stored; {} for the ordinary page."""
    from services.payment_orchestration.a2a_rail_worker import page_network

    try:
        row = await a2a_ledger.get_purchase_for_owner(str(parent["rail_purchase_id"]), agent_id, owner)
        network = page_network(row) if row is not None else None
        return {"card_page_network": network} if network else {}
    except Exception as exc:  # noqa: BLE001 - its fault drops it, never the body
        logger.warning("agent_internal_purchases: card page network read failed error_type=%s", type(exc).__name__)
        return {}


def _card_method(network: Any) -> Optional[str]:
    """`card_network` as the stated method it is stored as, or None for one we do not know."""
    try:
        return payment_programs.stated_method({"type": "card", "network": network})
    except (ValueError, TypeError):
        return None


async def _card_kind_offered(rail_id: str, method: str) -> bool:
    """The purchase offers this kind of card now. Asked under its row lock and before anything is written: a caller that
    refuses leaves its transaction by returning, which keeps whatever it wrote."""
    row = await a2a_ledger.get_purchase_internal(rail_id)
    return row is not None and method.partition(":")[2] in payment_programs.networks_offered("a2a", row)


async def _state_card_kind(rail_id: str, agent_id: str, method: str) -> None:
    """Record it, in the caller's transaction, once nothing can refuse the request any more. It raises when the row does not
    take it (it was just asked, under the lock): then none of the request stays, never a card page of the wrong kind."""
    if not await a2a_ledger.state_card_kind(rail_id, agent_id, method):
        raise RuntimeError("the purchase does not take the kind of card it offered")


async def _browser_memory(rail_id: str, agent_id: str) -> bool:
    try:
        return await a2a_ledger.browser_memory_offered(rail_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - not offered, never a 503
        logger.warning("agent_internal_purchases: browser memory read failed error_type=%s", type(exc).__name__)
        return False


async def _name_browser(body: Dict[str, Any], parent: Dict[str, Any], agent_id: str) -> None:
    """See THE REMEMBERED BROWSER above. Only beside a card, or the way back to the cards. A failed read takes them off the body
    (never a 503): the gateway could not tell whose they are."""
    of_cards = ("card_choice", "payment_card", "can_use_saved_card")
    if str(parent.get("rail") or "") != "a2a" or not any(name in body for name in of_cards):
        return
    try:
        browser = await a2a_ledger.browser_buyer_of(str(parent["rail_purchase_id"]), agent_id)
    except Exception as exc:  # noqa: BLE001 - fail closed on the cards alone
        logger.warning("agent_internal_purchases: browser read failed error_type=%s", type(exc).__name__)
        for name in of_cards:
            body.pop(name, None)
        return
    if browser is not None:
        body["browser_buyer"] = browser


async def _ship_to(parent: Dict[str, Any], agent_id: str, owner: str) -> Dict[str, Any]:
    """See THE SHIP-TO above. {} for another rail, no row, or a failed read (never a 503, and never a value in the log):
    the page then shows no approve button."""
    if str(parent.get("rail") or "") != "a2a":
        return {}
    try:
        row = await a2a_ledger.get_purchase_for_owner(str(parent["rail_purchase_id"]), agent_id, owner)
        if row is None:
            return {}
        shown = a2a_ship_to.for_row(row)
        return {**shown, **delivery_details.page_members(row, _handle_key())} if "ship_to" in shown else shown
    except Exception as exc:  # noqa: BLE001 - its fault drops it, never the body
        logger.warning("agent_internal_purchases: ship-to read failed error_type=%s", type(exc).__name__)
        return {}


async def _agent_display_name(agent_id: str) -> Optional[str]:
    """The agent's buyer-facing name (db/agents.get_buyer_display_name), or None: none, a bad shape, a blocked
    portal name, or a failed read (never a 503)."""
    try:
        return await agents_db.get_buyer_display_name(agent_id)
    except Exception as exc:  # noqa: BLE001 - the name is decoration: its fault drops it, never the body
        logger.warning("agent_internal_purchases: agent name read failed error_type=%s", type(exc).__name__)
        return None


def _read_enabled() -> None:
    # Off: exactly what FastAPI answers for a path it does not have.
    if not is_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def _require_internal_key(x_internal_key: Optional[str] = Header(None, alias="X-Internal-Key")) -> None:
    expected = str(os.getenv(INTERNAL_KEY_ENV) or "").strip()
    if len(expected) < INTERNAL_READ_KEY_MIN_LENGTH:
        # Never open: a server without the key (or with one too short to count) refuses everyone.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"error": "internal_key_not_configured"})
    provided = str(x_internal_key or "").strip()
    # Compare as BYTES: Starlette decodes headers latin-1, and hmac.compare_digest on str RAISES on
    # non-ASCII (routes/agent_internal_decision_slates.py has the history).
    if not provided or not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail={"error": "unauthorized"})


# The guards are on the ROUTER, not the handler, so a route added here later inherits them
# (tests/test_unauthenticated_admin_ops_routes.py has the history). The dial runs first.
router = APIRouter(
    prefix="/agent/internal/commerce/purchases",
    tags=["agent-internal-commerce-purchases"],
    dependencies=[Depends(_read_enabled), Depends(_require_internal_key)],
)


def mount(app: Any) -> bool:
    """Register the read on `app` only while its dial is on, and the consent write only while ITS dial is
    on (both read now, at build). Returns whether anything was registered. Both dials off: nothing is, so
    the app is exactly what it was without this module."""
    mounted = False
    if is_enabled():
        app.include_router(router)
        mounted = True
    write = purchase_consent.write_enabled()
    if write:
        app.include_router(consent_router)
        mounted = True
    # Recorded either way: `available` is false in this process while the write is not registered here.
    purchase_consent.record_write_mount(write)
    return mounted


def _not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "purchase_not_found"})


def _unavailable() -> JSONResponse:
    """A ledger or view fault: "try again", never a 500 (and never which part failed)."""
    return JSONResponse(status_code=503, content={"error": "temporarily_unavailable"})


#: How long the consent write waits for a lock, each time, on Postgres.
CONSENT_LOCK_WAIT_MS = 2000
_GUARDED_RAILS = frozenset({"a2a", "reap"})


async def _blocked_action(rail: str, rail_id: str, agent_id: str, *, lock: bool = True,
                          expected_state: Optional[str] = None, card_wait: bool = False) -> bool:
    """A signed offer can predate a hold. Check again under the write's row lock."""
    if rail not in _GUARDED_RAILS:
        return False  # Other rails have their own action and consent policy.
    if lock:
        await a2a_ledger.bound_lock_waits(CONSENT_LOCK_WAIT_MS)
    if card_wait:
        # Keep the existing savepoint and timeout semantics. A true result
        # already holds the row. A recoverable statement fault (None) still
        # permits a fresh, read-only check. Only a non-waiting row needs a lock.
        lock = await _hold_waiting_row(rail_id, agent_id) is False
    guard = await action_guard.action_guard(rail, rail_id, agent_id, lock=lock)
    return (not guard or (expected_state is not None and guard["state"] != expected_state)
            or needs_reconciliation(rail, guard))


def _busy() -> JSONResponse:
    """Another writer is on the row: nothing was recorded, the same request again is safe."""
    answer = _unavailable()
    answer.headers["Retry-After"] = "2"
    return answer


async def _parent_for_agent(purchase_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    if purchase_id.startswith("pp_"):
        return await purchases.get_for_agent(purchase_id, agent_id)
    rail = next((r for prefix, r in RAIL_ID_PREFIX.items() if purchase_id.startswith(prefix)), None)
    if rail is None:
        return None
    return await purchases.get_by_rail_id_for_agent(rail, purchase_id, agent_id)


@router.get("/{purchase_id}")
async def get_purchase_for_gateway(
    purchase_id: str,
    response: Response,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    # Read so the contract is visible, and IGNORED for scoping: the gateway's user ref is not the
    # backend's agent-user hash (see the module docstring). Never logged.
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _not_found()
    try:
        parent = await _parent_for_agent(purchase_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_internal_purchases: ledger read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    owner = str((parent or {}).get("agent_user_ref_hash") or "")
    if parent is None or not owner:
        return _not_found()
    # The owner hash goes only to the owner-scoped view builders, never into the body.
    parent = {k: v for k, v in parent.items() if k != "agent_user_ref_hash"}
    gated = purchase_consent.gate_on()
    try:
        if not gated:
            body, error = await public._unified_for(parent, agent_id, owner)
        else:
            # ONE consent read, used by the view's gate and by the consent block alike (FAILED on a fault:
            # the page stays withheld and the block says unavailable).
            consents = await purchase_consent.snapshot(agent_id, [(parent["rail"], str(parent["rail_purchase_id"]))])
            body, error = await public._unified_for(parent, agent_id, owner, consents)
            if error is None:
                # Reap asks the agent for the buyer's contact again first: no consent until it is back. Shop Pay's
                # consents need migration 317's lists (production before its kit): no offer until they are there.
                blocked = (body.get("detail") or {}).get("contact_reentry_required") is True
                if parent["rail"] == "shop_pay" and not blocked:
                    blocked = not await consents_db.shop_pay_consents_schema_ready()
                block = purchase_consent.consent_block(
                    rail=str(parent["rail"]), rail_purchase_id=str(parent["rail_purchase_id"]),
                    unified=str(body.get("state") or ""), consents=consents, agent_id=agent_id,
                    detail=body.get("detail"), blocked=blocked)
                if block is not None:
                    body["consent"] = block
                if parent["rail"] == "a2a" and body.get("state") == "needs_payment_method" and await _browser_memory(
                        str(parent["rail_purchase_id"]), agent_id):
                    body["browser_memory"] = True
    except Exception as exc:  # noqa: BLE001 - a rail read or view fault is "try again", never a 500
        logger.warning("agent_internal_purchases: view failed error_type=%s", type(exc).__name__)
        return _unavailable()
    if error is not None:
        return error
    # A completed A2A receipt may carry a private merchant link even without a reference.
    # Leave earlier checkout steps on their existing cache policy.
    if body.get("rail") == "a2a" and body.get("state") == "completed":
        response.headers["Cache-Control"] = "no-store"
    if payment_card_enabled():
        card = await _payment_card(parent, agent_id, owner)
        if card is not None:
            body["payment_card"] = card
    name = await _agent_display_name(agent_id)
    if name is not None:
        body["agent_display_name"] = name
    if product_image_enabled():
        image_url = await _product_image(parent, agent_id, owner)
        if image_url is not None:
            body["product_image_url"] = image_url
    if not body.get("reconciliation_required") and a2a_ledger.card_picker_active():
        choice = await _card_choice(parent, agent_id, owner)
        if choice is not None:
            body["card_choice"] = choice
            block = body.get("consent")
            if gated and isinstance(block, dict) and "offer" in block and purchase_consent.new_card_step(
                    str(parent["rail"]), block["step"], choice, consents, str(parent["rail_purchase_id"])):
                block["also"] = purchase_consent.CARD_STEP
    body.update(await _can_use_saved_card(parent, agent_id, owner, body))
    body.update(await _card_page_again(parent, agent_id, owner, body))
    body.update(await _card_networks(parent, agent_id, owner, body))
    await _name_browser(body, parent, agent_id)
    if a2a_ship_to.enabled():
        response.headers["Cache-Control"] = "no-store"  # it names a person and a street
        body.update(await _ship_to(parent, agent_id, owner))
    return body


def _conflict() -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": "shipping_address_conflict"})


def _same_contact(row: Dict[str, Any], email: Optional[str], address: Optional[Dict[str, str]]) -> bool:
    """The row holds exactly what was sent (an identical resubmission), every part it needs filled."""
    stored_email = str(row.get("buyer_email") or "")
    stored_address = row.get("shipping_address") if isinstance(row.get("shipping_address"), dict) else None
    if not stored_email or not stored_address:
        return False
    if email is not None and stored_email.lower() != email.lower():
        return False
    return address is None or dict(stored_address) == dict(address)


@router.post("/{purchase_id}/shipping-address")
async def submit_shipping_address_for_gateway(
    purchase_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref  # ignored for scoping, as on the read; never logged
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _not_found()
    try:
        parent = await _parent_for_agent(purchase_id, agent_id)
        owner = str((parent or {}).get("agent_user_ref_hash") or "")
        if parent is None or not owner:
            return _not_found()
        if parent.get("rail") != "a2a":
            return _conflict()  # only the A2A rail asks the buyer for an address
        rail_id = str(parent["rail_purchase_id"])
        row = await a2a_ledger.get_purchase_for_owner(rail_id, agent_id, owner)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_internal_purchases: shipping address read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    if row is None:
        return _not_found()
    # BOTH CHECKS BEFORE THE BODY IS READ AT ALL (not even parsed), and before any write:
    # 1. Capture must be on now (THE predicate the door, the view and the worker read): a dial turned off
    #    while a purchase waited (the consent gate, the capture dial, a checkout step) ends the collection.
    if not shipping_capture.capture_enabled():
        return JSONResponse(status_code=409, content={"error": shipping_capture.SHIPPING_ADDRESS_NOT_COLLECTED})
    # 1b. Its market must still be on (THE rule the view's form and the worker's ending read, market_off): a switched-off
    #     market's purchase takes no address, before the consent read and before the body.
    if shipping_capture.market_off(row):
        return JSONResponse(status_code=409, content={"error": shipping_capture.SHIPPING_COUNTRY_UNSUPPORTED})
    # 2. The form is a consent-gated step (services/payment_orchestration/purchase_consent.py): no address is
    #    written before the buyer accepted on the AgenPas page. THE SAME read and rule as the views' gate
    #    (purchase_consent.snapshot + satisfied), always run: a failed read is FAILED (503, fail closed), and with
    #    the gate off the snapshot is LOOKUP, which `satisfied` never counts (unreachable here: capture needs the
    #    gate, but it fails closed if it ever were).
    consents = await purchase_consent.snapshot(agent_id, [("a2a", rail_id)])
    if consents is purchase_consent.FAILED:
        return _unavailable()  # the read failed: fail closed, 503, nothing written
    if not purchase_consent.satisfied(consents, "a2a", rail_id, purchase_consent.SHIPPING_STEP):
        return JSONResponse(status_code=409, content={"error": "consent_required"})
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - the parser's message can quote the body
        body = None
    # THE waiting rule's "missing" (a2a_shipping_address.awaits_contact): an address that lacks a required field
    # is asked for whole, and the ledger replaces exactly that stored value (a compare-and-swap on it).
    replaces = shipping_capture.incomplete_address(row.get("shipping_address"))
    email, address, field_errors = shipping_capture.read_submission(
        body, email_required=not row.get("buyer_email"),
        address_required=shipping_capture.address_missing(row.get("shipping_address")),
        market=a2a_markets.market_for_currency(row.get("currency")))
    if field_errors:
        # The app's "already normalised" error shape (`status` + `error`), which ErrorHandlerMiddleware passes
        # through with its status: a 422 stays a 422 (a FastAPI-default 422 would be re-nested as a 400).
        return JSONResponse(status_code=422, content={
            "status": "error", "error": "invalid_shipping_address", "field_errors": field_errors})
    try:
        async with database.transaction():
            if await _blocked_action("a2a", rail_id, agent_id):
                return _conflict()
            written = await a2a_ledger.submit_shipping_address(
                rail_id, agent_id, owner, buyer_email=email, shipping_address=address, replaces_address=replaces)
        if written is None:
            current = await a2a_ledger.get_purchase_for_owner(rail_id, agent_id, owner)
            if current is None:
                return _not_found()
            if not _same_contact(current, email, address):
                return _conflict()
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: shipping address write failed error_type=%s", type(exc).__name__)
        return _unavailable()
    parent = {k: v for k, v in parent.items() if k != "agent_user_ref_hash"}
    try:
        view, error = await public._unified_for(parent, agent_id, owner)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: view failed error_type=%s", type(exc).__name__)
        return _unavailable()
    return error if error is not None else view  # 200: the unified view, encoded as the read encodes it


# ── the buyer's change of the delivery details ───────────────────────────────────────────────


@router.post("/{purchase_id}/ship-to")
async def change_ship_to_for_gateway(
    purchase_id: str,
    request: Request,
    response: Response,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref  # ignored for scoping, as on the read; never logged
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _not_found()
    try:
        parent = await _parent_for_agent(purchase_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_internal_purchases: ship-to change parent read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    owner = str((parent or {}).get("agent_user_ref_hash") or "")
    if parent is None or not owner:
        return _not_found()
    if not delivery_details.change_enabled() or parent.get("rail") != "a2a":
        return JSONResponse(status_code=409, content={"error": "ship_to_change_unavailable"})
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - the parser's message can quote the body
        body = None
    try:
        done = await delivery_details.change_on_page(
            str(parent["rail_purchase_id"]), agent_id, owner, body, _handle_key())
    except Exception as exc:  # noqa: BLE001 - never the exception's words: they can quote the row or the body
        logger.warning("agent_internal_purchases: ship-to change failed error_type=%s", type(exc).__name__)
        return (JSONResponse(status_code=409, content={"error": delivery_details.BUSY}) if is_lock_timeout(exc)
                else _unavailable())
    if "field_errors" in done:
        return JSONResponse(status_code=422, content={
            "status": "error", "error": "invalid_shipping_address", "field_errors": done["field_errors"]})
    if done.get("error") == "not_found":
        return _not_found()
    if "error" in done:
        return JSONResponse(status_code=409, content={"error": done["error"]})
    if done["changed"]:
        # WARNING, not INFO: prod drops module-logger INFO, and this is the audit line. Never a value.
        logger.warning("agent_internal_purchases: buyer changed the delivery details purchase=%s", parent["rail_purchase_id"])
    # The page is still at the approval, whose terms may not be accepted yet: it goes on from the read's own answer, whole.
    return await get_purchase_for_gateway(purchase_id, response, x_agenpas_agent_id=agent_id, x_agenpas_agent_user_ref=None)


# ── the buyer asks for another card page ─────────────────────────────────────────────────────


@router.post("/{purchase_id}/card-page")
async def ask_for_card_page_for_gateway(
    purchase_id: str,
    request: Request,
    response: Response,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    from services.payment_orchestration import a2a_card_page_again

    del x_agenpas_agent_user_ref  # ignored for scoping, as on the read; never logged
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _not_found()
    try:
        parent = await _parent_for_agent(purchase_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_internal_purchases: card page parent read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    owner = str((parent or {}).get("agent_user_ref_hash") or "")
    if parent is None or not owner:
        return _not_found()
    if parent.get("rail") != "a2a":
        return JSONResponse(status_code=409, content={"error": a2a_card_page_again.CLOSED})
    raw = await request.body()
    try:
        body = json.loads(raw) if len(raw) <= _CARD_CHOICE_BODY_MAX_BYTES else None
    except Exception:  # noqa: BLE001 - the parser's message can quote the body
        body = None
    number = body.get("number") if isinstance(body, dict) and set(body) == {"number"} else None
    if type(number) is not int or not 0 <= number <= a2a_card_page_again.MOST:
        return JSONResponse(status_code=400, content={"error": "invalid_card_page"})
    rail_id = str(parent["rail_purchase_id"])
    try:
        async with database.transaction():
            refused = (a2a_card_page_again.CLOSED if await _blocked_action("a2a", rail_id, agent_id)
                       else await a2a_card_page_again.ask(rail_id, agent_id, owner, number))
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: card page write failed error_type=%s", type(exc).__name__)
        if not is_lock_timeout(exc):
            return _unavailable()
        refused = a2a_card_page_again.BUSY
    if refused is not None:
        return JSONResponse(status_code=409, content={"error": refused})
    return await get_purchase_for_gateway(purchase_id, response, x_agenpas_agent_id=agent_id, x_agenpas_agent_user_ref=None)


# ── the card choice write ────────────────────────────────────────────────────────────────────

_CARD_CHOICE_BODY_MAX_BYTES = 256


def _card_choice_refusal(error: str) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": error})


async def _confirmed_with(rail_id: str, agent_id: str, owner: str, handle: str) -> bool:
    """The purchase already confirmed THIS card (a repeat that lands after the worker moved on): the same card again
    is the same answer, never a conflict."""
    row = await a2a_ledger.get_purchase_for_owner(rail_id, agent_id, owner)
    method_id = str((row or {}).get("payment_method_id") or "")
    return bool(row and row.get("card_confirmed_at") is not None and method_id
                and a2a_ledger.card_handle(rail_id, method_id, _handle_key()) == handle)


async def _record_new_card(rail_id: str, agent_id: str, owner: str, method: Optional[str] = None) -> Optional[str]:
    """Record that the buyer asked for a new card, and its kind (`method`) when the page asked. None when it is recorded
    (now, or by an earlier call: the first one's kind stays, and the page reads which page opens); else the refusal."""
    choice = await a2a_ledger.get_card_choice_for_owner(rail_id, agent_id, owner)
    if choice is None:
        # Nothing to choose any more: an earlier identical request (the worker already left for the card page) is fine.
        row = await a2a_ledger.get_purchase_for_owner(rail_id, agent_id, owner)
        asked = (row is not None and row.get("card_new_requested_at") is not None and row.get("card_confirmed_at") is None
                 and row.get("state") in ("quoting", "needs_payment_method"))
        return None if asked else "card_choice_closed"
    if choice["confirmed"]:
        return "card_choice_closed"
    if choice["new_card"]:
        return None
    if method is not None and not await _card_kind_offered(rail_id, method):
        return "card_choice_stale"
    if await a2a_ledger.request_new_card(rail_id, agent_id, owner) is not None:
        if method is not None:
            await _state_card_kind(rail_id, agent_id, method)
        return None
    current = await a2a_ledger.get_card_choice_for_owner(rail_id, agent_id, owner)
    if current is not None and current["new_card"]:
        return None
    return "card_choice_stale" if current is not None and not current["confirmed"] else "card_choice_closed"


async def _record_saved_card(rail_id: str, agent_id: str, owner: str) -> Optional[str]:
    """Take back the request for a new card, under the purchase's row lock. None when it is taken back (now, or by an earlier
    call, a second tab's say); else the refusal."""
    row = await a2a_ledger.get_purchase_for_owner(rail_id, agent_id, owner)
    if row is None:
        return "card_choice_closed"
    confirmed = row.get("card_confirmed_at") is not None
    if row.get("card_new_requested_at") is None:
        return None if row.get("state") == "quoting" and not confirmed else "card_choice_closed"
    if confirmed:
        # The worker found it added first. The purchase goes on with it, to the approval.
        return ("new_card_added" if row.get("state") in ("quoting", "needs_payment_method", "awaiting_authorization")
                else "card_choice_closed")
    if not a2a_ledger.can_use_saved_card(row):
        return "card_choice_closed"
    if await a2a_ledger.back_to_saved_cards(row) is None:
        return "purchase_busy" if row.get("claimed_by") or row.get("pending_write") else "card_choice_closed"
    if payment_programs.card_kind_enabled() and row.get("stated_payment_method"):
        await a2a_ledger.forget_card_kind(rail_id, agent_id)
    # WARNING, not INFO: prod drops module-logger INFO, and this is the audit line.
    logger.warning("agent_internal_purchases: buyer went back to the saved cards purchase=%s from_state=%s",
                   rail_id, row["state"])
    return None


async def _record_card_choice(rail_id: str, agent_id: str, owner: str, handle: str) -> Optional[str]:
    """Record the buyer's card. None when it is recorded (now, or by an identical earlier call); else the refusal."""
    choice = await a2a_ledger.get_card_choice_for_owner(rail_id, agent_id, owner)
    if choice is None:
        # Nothing to choose any more: a repeat of the confirmed card (after the worker moved on) is the same answer.
        return None if await _confirmed_with(rail_id, agent_id, owner, handle) else "card_choice_closed"
    key = _handle_key()
    method_id = next((o["id"] for o in choice["options"] if a2a_ledger.card_handle(rail_id, o["id"], key) == handle), None)
    if method_id is None:
        return "card_choice_stale"
    if choice["confirmed"] or choice["new_card"]:
        return None if choice["confirmed"] and method_id == choice["selected"] else "card_choice_closed"
    written = await a2a_ledger.confirm_card_choice(
        rail_id, agent_id, owner, method_id=method_id, options_text=choice["options_text"])
    if written is not None or await _confirmed_with(rail_id, agent_id, owner, handle):
        return None
    current = await a2a_ledger.get_card_choice_for_owner(rail_id, agent_id, owner)
    # Still waiting: the list changed under the page (re-read). Otherwise it moved on or another card was confirmed.
    return "card_choice_stale" if current is not None and not current["confirmed"] else "card_choice_closed"


@router.post("/{purchase_id}/card-choice")
async def confirm_card_choice_for_gateway(
    purchase_id: str,
    request: Request,
    response: Response,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
    x_agenpas_agent_user_ref: Optional[str] = Header(None, alias="X-Agenpas-Agent-User-Ref"),
):
    del x_agenpas_agent_user_ref  # ignored for scoping, as on the read; never logged
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _not_found()
    try:
        parent = await _parent_for_agent(purchase_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_internal_purchases: card choice parent read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    owner = str((parent or {}).get("agent_user_ref_hash") or "")
    if parent is None or not owner:
        return _not_found()
    if not a2a_ledger.card_picker_active():
        return _card_choice_refusal("card_choice_unavailable")
    if parent.get("rail") != "a2a":
        return _card_choice_refusal("card_choice_closed")
    rail_id = str(parent["rail_purchase_id"])
    # The card is part of what the buyer approves: no card is recorded before the buyer accepted the approval step's
    # terms on the AgenPas page. THE SAME read and rule as the views' gate (purchase_consent.snapshot + satisfied), before
    # the body is read: a failed read is a 503 (fail closed), no consent a 409. (The choice runs only with the gate on.)
    consents = await purchase_consent.snapshot(agent_id, [("a2a", rail_id)])
    if consents is purchase_consent.FAILED:
        return _unavailable()
    if not purchase_consent.satisfied(consents, "a2a", rail_id, purchase_consent.STEP_FOR_STATE["locking"]):
        return _card_choice_refusal("consent_required")
    raw = await request.body()
    handle = None
    asked = None
    method = None  # the kind of card they are about to add (THE KIND OF CARD)
    seen = None  # which delivery details the page showed (services/payment_orchestration/a2a_delivery_details)
    if len(raw) <= _CARD_CHOICE_BODY_MAX_BYTES:
        try:
            body = json.loads(raw)
        except Exception:  # noqa: BLE001 - the parser's message can quote the body
            body = None
        if isinstance(body, dict):
            seen = body.pop("ship_to_ref", None)
        if isinstance(body, dict) and body.get("new_card") is True and "card_network" in body:
            method = _card_method(body.pop("card_network"))
            if method is None:
                return JSONResponse(status_code=400, content={"error": "invalid_card_choice"})
        if isinstance(body, dict) and set(body) == {"handle"} and a2a_ledger.is_card_handle(body["handle"]):
            handle = body["handle"]
        elif isinstance(body, dict) and len(body) == 1 and any(body.get(name) is True for name in ("new_card", "saved_card")):
            [asked] = body
    if handle is None and asked is None:
        return JSONResponse(status_code=400, content={"error": "invalid_card_choice"})
    try:
        async with database.transaction():
            if await _blocked_action("a2a", rail_id, agent_id):
                return _card_choice_refusal("card_choice_closed")
            if asked != "saved_card" and delivery_details.change_enabled():
                # The buyer approves what they saw: under the row's lock, which a change takes too.
                current = await a2a_ledger.get_purchase_for_owner(rail_id, agent_id, owner)
                if current is not None and not delivery_details.approval_may_go_on(current, seen, _handle_key()):
                    return _card_choice_refusal(delivery_details.CHANGED)
            if asked == "new_card":
                refused = await _record_new_card(rail_id, agent_id, owner, method)
            elif asked == "saved_card":
                refused = await _record_saved_card(rail_id, agent_id, owner)
            else:
                refused = await _record_card_choice(rail_id, agent_id, owner, handle)
        if refused is not None:
            return _card_choice_refusal(refused)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: card choice write failed error_type=%s", type(exc).__name__)
        return _card_choice_refusal("purchase_busy") if asked == "saved_card" and is_lock_timeout(exc) else _unavailable()
    parent = {k: v for k, v in parent.items() if k != "agent_user_ref_hash"}
    try:
        view, error = await public._unified_for(parent, agent_id, owner)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: view failed error_type=%s", type(exc).__name__)
        return _unavailable()
    if error is not None:
        return error
    confirmed = None if view.get("reconciliation_required") else await _card_choice(parent, agent_id, owner)
    if confirmed is not None:
        view["card_choice"] = confirmed
    view.update(await _can_use_saved_card(parent, agent_id, owner, view))
    view.update(await _card_networks(parent, agent_id, owner, view))
    await _name_browser(view, parent, agent_id)
    if a2a_ship_to.enabled():
        # The page goes on from this answer, and it may already be at the approval: the same members as the read's.
        response.headers["Cache-Control"] = "no-store"
        view.update(await _ship_to(parent, agent_id, owner))
    return view  # 200: the unified view, encoded as the read encodes it


# ── the consent write ────────────────────────────────────────────────────────────────────────

#: The write's own key. Never the read key, never the introspect key.
CONSENT_KEY_ENV = purchase_consent.CONSENT_KEY_ENV
INTERNAL_CONSENT_KEY_MIN_LENGTH = purchase_consent.CONSENT_KEY_MIN_LENGTH
_CONSENT_BODY_KEYS = frozenset({"step", "offer_id", "issued_at", "terms_version", "privacy_version"})
_CONSENT_BODY_MAX_BYTES = 1024
_OFFER_ID_RE = re.compile(r"^[0-9a-f]{64}\Z")
#: The Reap states in which a purged contact means "re-enter it first" (routes/agent_commerce_reap).
_REAP_CONTACT_REENTRY_STATES = frozenset({"resolving", "needs_enrollment", "quoting"})


def _write_enabled() -> None:
    # Off: exactly what FastAPI answers for a path it does not have.
    if not purchase_consent.write_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def consent_write_ready() -> bool:
    """Whether a consent POST could succeed now (services/payment_orchestration/purchase_consent.write_ready):
    registered here (`mount` records it), its dial on, its key valid. Offers are made only then."""
    return purchase_consent.write_ready()


def _require_consent_key(x_internal_key: Optional[str] = Header(None, alias="X-Internal-Key")) -> None:
    expected = purchase_consent.configured_consent_key()
    if expected is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"error": "internal_key_not_configured"})
    provided = str(x_internal_key or "").strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail={"error": "unauthorized"})


consent_router = APIRouter(
    prefix="/agent/internal/commerce/purchases",
    tags=["agent-internal-commerce-purchases"],
    dependencies=[Depends(_write_enabled), Depends(_require_consent_key)],
)


def _refusal(status_code: int, error: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": error})


def _consent_body(raw: bytes) -> Optional[Dict[str, str]]:
    """The exact body shape, or None. Never echoes what was sent."""
    if len(raw) > _CONSENT_BODY_MAX_BYTES:
        return None
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or set(body) - {"browser_buyer", "also", "card_network"} != _CONSENT_BODY_KEYS:
        return None
    if not all(isinstance(v, str) for v in body.values()):
        return None
    if (body["step"] not in consents_db.STEPS or not _OFFER_ID_RE.match(body["offer_id"])
            or purchase_consent.parse_issued_at(body["issued_at"]) is None
            or not purchase_consent.valid_version(body["terms_version"])
            or not purchase_consent.valid_version(body["privacy_version"])):
        return None
    if "browser_buyer" in body and not (body["step"] == "card_binding" and a2a_ledger.is_browser_buyer(body["browser_buyer"])):
        return None
    if "also" in body and not (body["step"] == "approval" and body["also"] == purchase_consent.CARD_STEP):
        return None
    if "card_network" in body and not (body["step"] == "card_binding" and _card_method(body["card_network"])):
        return None
    return body


async def _consent_target(purchase_id: str, agent_id: str) -> Optional[Tuple[str, str, Dict[str, Any], Optional[str]]]:
    """(rail, rail purchase id, the agent's rail row, the parent id if known), or None."""
    parent_id: Optional[str] = None
    if purchase_id.startswith("pp_"):
        parent = await purchases.get_for_agent(purchase_id, agent_id)
        if parent is None:
            return None
        rail, rail_id, parent_id = str(parent["rail"]), str(parent["rail_purchase_id"]), str(parent["id"])
    else:
        rail = next((r for prefix, r in RAIL_ID_PREFIX.items() if purchase_id.startswith(prefix)), None)
        if rail is None:
            return None
        rail_id = purchase_id
    row = await consents_db.rail_purchase_for_agent(rail, rail_id, agent_id)
    return (rail, rail_id, row, parent_id) if row is not None else None


async def _healed_parent_id(rail: str, rail_id: str, agent_id: str) -> Optional[str]:
    """The parent's id, writing the parent if it is missing. Best effort: None on any fault."""
    try:
        parent = await purchases.get_by_rail_id_for_agent(rail, rail_id, agent_id)
        if parent is None:
            heal = {"reap": purchases.ensure_reap_parent, "a2a": purchases.ensure_a2a_parent,
                    "shop_pay": purchases.ensure_shop_pay_parent}[rail]
            await heal(rail_id, basis="backfill")
            parent = await purchases.get_by_rail_id_for_agent(rail, rail_id, agent_id)
        return str(parent["id"]) if parent else None
    except Exception as exc:  # noqa: BLE001 - the consent does not need its parent
        logger.warning("agent_internal_purchases: consent parent heal failed error_type=%s", type(exc).__name__)
        return None


async def _hold_waiting_row(rail_id: str, agent_id: str) -> Optional[bool]:
    """In a savepoint: a fault here never loses the consent. But a lock not had in time is the caller's: nothing is recorded
    and the buyer's retry is (the sweep or a worker may be on the row, and what it does must not cross the acceptance)."""
    try:
        async with database.transaction():
            return await a2a_ledger.hold_card_consent_wait(rail_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - the consent is still recorded
        if is_lock_timeout(exc):
            raise
        logger.warning("agent_internal_purchases: card consent hold failed error_type=%s", type(exc).__name__)
        return None


async def _bind_browser(rail_id: str, agent_id: str, browser_buyer: str) -> str:
    """db/a2a_rail_ledger.bind_browser_buyer, in a savepoint: its fault never loses the consent (the purchase then stays the
    assistant's buyer's, as with the switch off)."""
    try:
        async with database.transaction():
            return await a2a_ledger.bind_browser_buyer(rail_id, agent_id, browser_buyer)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: browser bind failed error_type=%s", type(exc).__name__)
        return "not_offered"


async def _new_card_step_open(rail: str, rail_id: str, agent_id: str) -> bool:
    """The write's own check of `also` (services/payment_orchestration/purchase_consent.new_card_step): the buyer is choosing
    a card on this purchase now. Read under the write's row lock; a fault is the caller's, and nothing is recorded."""
    if rail != "a2a" or not a2a_ledger.card_picker_active():
        return False
    parent = await purchases.get_by_rail_id_for_agent(rail, rail_id, agent_id)
    owner = str((parent or {}).get("agent_user_ref_hash") or "")
    choice = await a2a_ledger.get_card_choice_for_owner(rail_id, agent_id, owner) if owner else None
    return purchase_consent.card_choice_open(choice)


async def _accept_card_consent(rail_id: str, agent_id: str, record: Dict[str, Any]) -> None:
    """Tell the waiting row (db/a2a_rail_ledger.accept_card_consent). In a savepoint: its fault never loses the consent."""
    try:
        async with database.transaction():
            await a2a_ledger.accept_card_consent(rail_id, agent_id, record["accepted_at"])
    except Exception as exc:  # noqa: BLE001 - the worker's poll finds the consent
        logger.warning("agent_internal_purchases: card consent accept failed error_type=%s", type(exc).__name__)


@consent_router.post("/{purchase_id}/consents")
async def record_purchase_consent(
    purchase_id: str,
    request: Request,
    x_agenpas_agent_id: Optional[str] = Header(None, alias="X-Agenpas-Agent-Id"),
):
    agent_id = str(x_agenpas_agent_id or "").strip()
    if not _AGENT_ID_RE.match(agent_id):
        return JSONResponse(status_code=400, content={"error": "agent_id_required"})
    purchase_id = str(purchase_id or "").strip()
    if not purchases.is_enabled() or not public._PURCHASE_ID_RE.fullmatch(purchase_id):
        return _not_found()
    body = _consent_body(await request.body())
    if body is None:
        return _refusal(400, "consent_refused")
    cfg = purchase_consent.config()
    if cfg is None:
        return _refusal(503, "consent_unavailable")
    # The backend, not the browser, says which version is current.
    if (body["terms_version"], body["privacy_version"]) != (cfg.terms_version, cfg.privacy_version):
        return _refusal(409, "consent_stale")
    try:
        target = await _consent_target(purchase_id, agent_id)
    except Exception as exc:  # noqa: BLE001 - any ledger fault is "say nothing, retry", never a 500
        logger.warning("agent_internal_purchases: consent target read failed error_type=%s", type(exc).__name__)
        return _unavailable()
    if target is None:
        return _not_found()
    rail, rail_id, row, parent_id = target
    step = body["step"]
    # Not final and in this step, in one check: a final (or unmapped) state asks for no step at all. The A2A
    # shipping-address step: while the row is `opened` and still waits for the buyer's contact (capture on).
    awaits_contact = rail == "a2a" and shipping_capture.awaits_contact(row)  # THE rule the read applies too
    if purchase_consent.step_for(rail, row.get("state"), awaits_contact=bool(awaits_contact)) != step:
        return _refusal(409, "consent_stale")
    # Reap asks the agent for the buyer's contact again first (the read shows no offer then): the same rule
    # as routes/agent_commerce_reap._owner_public_body's `contact_reentry_required`.
    if rail == "reap" and row.get("state") in _REAP_CONTACT_REENTRY_STATES and continuation.contact_required(row):
        return _refusal(409, "consent_stale")
    epoch = purchase_consent.approval_epoch(rail, step)
    fields = dict(agent_id=agent_id, rail=rail, rail_purchase_id=rail_id, step=step, epoch=epoch,
                  issued_at=body["issued_at"])
    if not purchase_consent.offer_matches(cfg, body["offer_id"], **fields):
        # Minted under the secret before the last rotation: well-formed and ours, just old. The page re-reads.
        previous = purchase_consent.previous_config(cfg)
        if previous is not None and purchase_consent.offer_matches(previous, body["offer_id"], **fields):
            return _refusal(409, "consent_stale")
        return _refusal(400, "consent_refused")
    issued = purchase_consent.parse_issued_at(body["issued_at"])
    age = (datetime.now(timezone.utc) - issued).total_seconds()
    if age < purchase_consent.min_dwell_seconds():
        return _refusal(409, "consent_too_soon")
    if age > purchase_consent.MAX_OFFER_AGE_SECONDS:
        return _refusal(409, "consent_stale")
    if parent_id is None:
        parent_id = await _healed_parent_id(rail, rail_id, agent_id)
    async def _record(buyer_ref=row.get("rail_buyer_ref"), step=step, epoch=epoch):
        return await consents_db.record(
            rail=rail, rail_purchase_id=rail_id, agent_id=agent_id, step=step, approval_epoch=epoch,
            terms_version=cfg.terms_version, privacy_version=cfg.privacy_version, terms_url=cfg.terms_url,
            privacy_url=cfg.privacy_url, offer_issued_at=issued, purchase_id=parent_id,
            rail_buyer_ref=(str(buyer_ref) if step == "card_binding" and buyer_ref else None),
        )

    gated = purchase_consent.gate_on()
    browser = "not_offered"
    try:
        if gated and rail in _GUARDED_RAILS:
            # The purchase may wait for exactly this consent before its card page is asked for: the row is held first, so
            # the expiry sweep waits, and the consent and the wait's deadline land together. No lock is waited for longer
            # than CONSENT_LOCK_WAIT_MS: the buyer is told to try again, and nothing is recorded.
            async with database.transaction():
                card_wait = rail == "a2a" and step == "card_binding"
                if await _blocked_action(rail, rail_id, agent_id, expected_state=row["state"], card_wait=card_wait):
                    return _refusal(409, "consent_stale")
                if "also" in body and not await _new_card_step_open(rail, rail_id, agent_id):
                    return _refusal(409, "consent_stale")
                kind = _card_method(body["card_network"]) if "card_network" in body else None
                if kind is not None and not (card_wait and await _card_kind_offered(rail_id, kind)):
                    return _refusal(409, "consent_stale")
                if card_wait and "browser_buyer" in body and a2a_ledger.browser_memory_enabled() \
                        and a2a_ledger.card_picker_active():
                    browser = await _bind_browser(rail_id, agent_id, body["browser_buyer"])
                    if browser == "busy":
                        return _refusal(409, "browser_busy")
                if browser == "linked":
                    record, created = await _record(await a2a_ledger.member_id_for(
                        a2a_ledger.BROWSER_BUYER_AGENT, body["browser_buyer"]))
                else:
                    record, created = await _record()
                if "also" in body:
                    # One agreement, worded for both, is two records: together, or neither.
                    also = purchase_consent.CARD_STEP
                    await _record(step=also, epoch=purchase_consent.approval_epoch(rail, also))
                if kind is not None:
                    await _state_card_kind(rail_id, agent_id, kind)
                if card_wait:
                    await _accept_card_consent(rail_id, agent_id, record)
        else:
            # `also` and `card_network`: only a purchase whose card is being chosen, and that needs the gate.
            if "also" in body or "card_network" in body or await _blocked_action(rail, rail_id, agent_id, lock=False, expected_state=row["state"]):
                return _refusal(409, "consent_stale")
            record, created = await _record()
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_internal_purchases: consent write failed error_type=%s", type(exc).__name__)
        return _busy() if gated and is_lock_timeout(exc) else _unavailable()
    # WARNING, not INFO: prod drops module-logger INFO, and this is the audit line.
    logger.warning("agent_internal_purchases: consent recorded rail=%s purchase=%s step=%s epoch=%s created=%s%s",
                   rail, rail_id, step, epoch, created, f" also={body['also']}" if "also" in body else "")
    return JSONResponse(status_code=201 if created else 200, content={
        "created": created,
        **({"browser": browser} if "browser_buyer" in body else {}),
        **({"also": body["also"]} if "also" in body else {}),
        "consent": {
            "step": record["step"], "approval_epoch": record["approval_epoch"],
            "terms_version": record["terms_version"], "privacy_version": record["privacy_version"],
            "evidence": record["evidence"], "accepted_at": record["accepted_at"].isoformat(),
        },
    })
