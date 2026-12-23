"""The buyer's delivery details of an open A2A purchase, outside the AgenPaz page's first form: given in the chat, and changed
on the page before the approval. Two switches, both default off, read per request.

  THE CHAT   AGENPAS_CHAT_DELIVERY_ENABLED. The buyer tells their assistant an email and an address, and the agent adds them
             to the purchase that waits for them (routes/agent_commerce_purchases, `POST .../{id}/delivery-details`). It fills
             ONLY what is missing, once, by the page form's own rules and its own compare-and-swap
             (db/a2a_rail_ledger.submit_shipping_address): whoever is first, the page or the chat, is the one that counts. It
             never replaces what is there. No terms are asked for first, as for an address given when the purchase is opened.
  THE CHANGE AGENPAS_DELIVERY_CHANGE_ENABLED. While the purchase waits for the buyer's approval on the page, the page shows
             the address and the email it would send, and the buyer may change them there
             (routes/agent_internal_commerce_purchases, `POST .../{id}/ship-to`).

THE CHAT NEEDS THE CHANGE, and the change needs the address on the page: an address heard wrong in a chat must be seen by the
buyer, and be correctable, before anything is paid. So `chat_enabled` is false while the change is off, and `change_enabled`
is false while the page does not show the address (AGENPAS_SHIP_TO_ENABLED) or the approval does not wait for the buyer there
(the card choice, AGENPAS_CARD_PICKER_ENABLED with the consent gate).

WHAT THE BUYER SAW IS WHAT THEY APPROVE. With the change on, the page's read carries `ship_to_ref` beside the address, which
names the exact email and address of the row, and the approval (a saved card, or a new one) must bring it back. Both the change
and the approval hold the row's lock (db/purchase_action_guard), so one of them is first: an approval after a change made in
another tab names the old details and is refused (`ship_to_changed`), and a change after an approval finds the card confirmed
and is refused. So THE GATEWAY MUST SEND THE REFERENCE BACK BEFORE THE CHANGE IS SWITCHED ON HERE: a page that does not could
approve nothing. The buyer's own limit (vic_checkout.choose_limit) has no route yet: the one that calls it must ask for the
reference too (`approval_may_go_on`).

AN ADDRESS THE PAGE COULD NOT SHOW IS NOT TAKEN by either write (`_unshowable`): a name in letters nobody can see, a card number
in a field. The page's own first form takes one, as before, and the checkout then refuses it.

A NEW PRICE IS NEVER NEEDED: the amount the buyer approves is the price plus fixed allowances in the purchase's currency
(a2a_rail_worker.checkout_ceiling), and the country stays the one of that currency.

Nothing here logs a value, and no answer to the agent carries one.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

import db.a2a_rail_ledger as ledger
import db.purchase_action_guard as action_guard
from db.database import database
from services.payment_orchestration import a2a_ship_to
from services.payment_orchestration import a2a_shipping_address as capture

CHAT_ENABLED_ENV = "AGENPAS_CHAT_DELIVERY_ENABLED"
CHANGE_ENABLED_ENV = "AGENPAS_DELIVERY_CHANGE_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})
#: How long either write waits for the row's lock, on Postgres.
LOCK_WAIT_MS = 2000

#: The approval (or a change) names other details than the row holds now: the page reads again.
CHANGED = "ship_to_changed"
#: The details can no longer be changed: approved, on its way to a new card, or over.
CHANGE_CLOSED = "ship_to_closed"
#: A worker is on the row for a moment: the same request again is right.
BUSY = "purchase_busy"

#: The chat's refusals.
ALREADY_SET = "delivery_details_already_set"
CHAT_CLOSED = "delivery_details_closed"
ENDED = "purchase_ended"


def _on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in _TRUTHY


def change_enabled() -> bool:
    return _on(CHANGE_ENABLED_ENV) and a2a_ship_to.enabled() and ledger.card_picker_active()


def chat_enabled() -> bool:
    return _on(CHAT_ENABLED_ENV) and change_enabled() and capture.capture_enabled()


# ── what the page is told, and what the approval brings back ─────────────────────────────────────────────────


def reference(row: Mapping[str, Any], key: str) -> str:
    """Names the row's exact email and address, for this purchase only. Says nothing of either."""
    if not key:
        raise ValueError("a key is required")
    said = json.dumps(["ship_to", str(row["id"]), row.get("buyer_email"), capture._address(row.get("shipping_address"))],
                      sort_keys=True, separators=(",", ":"))
    return hmac.new(key.encode("utf-8"), said.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:32]


def names_these(row: Mapping[str, Any], ref: Any, key: str) -> bool:
    return isinstance(ref, str) and ref.isascii() and hmac.compare_digest(reference(row, key), ref)


def approval_may_go_on(row: Mapping[str, Any], ref: Any, key: str) -> bool:
    """The approval brought the reference of the details the row holds now. Asked for only while the change is on, and only
    where something is decided: a repeat of an approval already given is answered as before, and so is a new card asked for
    (it pays without another approval of ours). A row the page shows no address of has no reference to bring; one brought all
    the same (it was shown a moment ago) must still be right. The caller holds the row's lock."""
    if (not change_enabled() or row.get("state") != "quoting" or row.get("card_confirmed_at") is not None
            or row.get("card_new_requested_at") is not None):
        return True
    return names_these(row, ref, key) if ref is not None or "ship_to" in a2a_ship_to.for_row(row) else True


def changeable(row: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """The buyer may change the details now: the purchase waits for their approval on the page, which shows them. A worker on
    the row does not say no (it is over in a moment: the change is then asked for again)."""
    from services.payment_orchestration.a2a_purchase_view import card_choice_waits

    return (change_enabled() and card_choice_waits(row, now or datetime.now(timezone.utc)) and not ledger.limit_mode(row)
            and not row.get("pending_write") and row.get("contact_purged_at") is None and bool(row.get("card_options"))
            and "ship_to" in a2a_ship_to.for_row(row))


def page_members(row: Mapping[str, Any], key: str) -> Dict[str, Any]:
    """What the page's read says beside `ship_to`, while the change is on."""
    if not change_enabled():
        return {}
    return {"ship_to_email": row["buyer_email"], "ship_to_ref": reference(row, key),
            **({"can_change_ship_to": True} if changeable(row) else {})}


# ── the two writes ───────────────────────────────────────────────────────────────────────────────────────────


async def _locked(purchase_id: str, agent_id: str, owner: str) -> Optional[Dict[str, Any]]:
    """The owner's row, held until the caller's transaction ends. None: not theirs."""
    await ledger.bound_lock_waits(LOCK_WAIT_MS)
    if await action_guard.action_guard("a2a", purchase_id, agent_id, lock=True) is None:
        return None
    return await ledger.get_purchase_for_owner(purchase_id, agent_id, owner)


def _part_differs(row: Mapping[str, Any], email: Optional[str], address: Optional[Mapping[str, Any]]) -> bool:
    """A part that is there already, and is not what was sent."""
    stored = capture._address(row.get("shipping_address"))
    return ((email is not None and bool(row.get("buyer_email")) and str(row["buyer_email"]).lower() != email.lower())
            or (address is not None and not capture.address_missing(stored) and dict(stored) != dict(address)))


def _unshowable(row: Mapping[str, Any], email: str, address: Mapping[str, Any]) -> Dict[str, str]:
    """The fields the page could not show, or the checkout could not be sent: {field: "invalid"}, else {}."""
    def shown(e: str, a: Mapping[str, Any]) -> bool:
        return "ship_to" in a2a_ship_to.for_row({"id": row["id"], "state": "quoting", "currency": row.get("currency"),
                                                 "checkout_url": "-", "buyer_email": e, "shipping_address": dict(a)})

    if shown(email, address):
        return {}
    plain = {"firstName": "A", "lastName": "A", "phone": "+10000000000", "addressLine1": "A", "city": "A",
             "country": address["country"]}
    bad = {name: "invalid" for name, value in address.items() if not shown("a@example.test", {**plain, name: value})}
    if not shown(email, plain):
        bad["email"] = "invalid"
    return bad or {"address": "invalid"}


async def add_from_chat(purchase_id: str, agent_id: str, owner: str, body: Mapping[str, Any]) -> Dict[str, Any]:
    """Fill the waiting purchase's missing email and address. One of: {"added": True}, {"added": False} (it holds exactly
    these already), {"error": code}, {"field_errors": {...}}, {"error": "not_found"}."""
    from services.payment_orchestration import a2a_markets
    from services.payment_orchestration.purchase_reconciliation import needs_reconciliation

    async with database.transaction():
        row = await _locked(purchase_id, agent_id, owner)
        if row is None:
            return {"error": "not_found"}
        if row.get("state") in ledger.TERMINAL_STATES:
            return {"error": ENDED}
        if needs_reconciliation("a2a", row) or row.get("contact_purged_at"):
            return {"error": CHAT_CLOSED}
        if capture.market_off(row):
            return {"error": capture.SHIPPING_COUNTRY_UNSUPPORTED}
        email, address, errors = capture.read_submission(
            body, email_required=not row.get("buyer_email"),
            address_required=capture.address_missing(row.get("shipping_address")),
            market=a2a_markets.market_for_currency(row.get("currency")))
        if errors:
            return {"field_errors": errors}
        if _part_differs(row, email, address):
            return {"error": ALREADY_SET}
        if not capture.contact_missing(row):
            return {"added": False}
        if not capture.awaits_contact(row):
            return {"error": CHAT_CLOSED}
        errors = _unshowable(row, email or row["buyer_email"], address or capture._address(row["shipping_address"]))
        if errors:
            return {"field_errors": errors}
        written = await ledger.submit_shipping_address(
            purchase_id, agent_id, owner, buyer_email=email, shipping_address=address,
            replaces_address=capture.incomplete_address(row.get("shipping_address")))
        return {"added": True} if written is not None else {"error": CHAT_CLOSED}


async def change_on_page(purchase_id: str, agent_id: str, owner: str, body: Any, key: str) -> Dict[str, Any]:
    """Put the buyer's corrected email and address in place of the ones the page showed (`ship_to_ref`). The phone may be
    left out: the page never shows it, and the stored one stays. One of: {"changed": bool}, {"error": code},
    {"field_errors": {...}}, {"error": "not_found"}."""
    from services.payment_orchestration import a2a_markets
    from services.payment_orchestration.purchase_reconciliation import needs_reconciliation

    async with database.transaction():
        row = await _locked(purchase_id, agent_id, owner)
        if row is None:
            return {"error": "not_found"}
        if needs_reconciliation("a2a", row) or not changeable(row):
            return {"error": CHANGE_CLOSED}
        stored = capture._address(row["shipping_address"])
        sent = dict(body) if isinstance(body, Mapping) else body
        if isinstance(sent, dict) and not str(sent.get("phone") or "").strip():
            sent["phone"] = stored.get("phone")
        email, address, errors = capture.read_submission(
            sent, email_required=True, address_required=True, market=a2a_markets.market_for_currency(row.get("currency")))
        if errors:
            return {"field_errors": errors}
        if row["buyer_email"] == email and dict(stored) == address:
            return {"changed": False}  # these exact details, from an earlier press or another tab
        if not names_these(row, sent.get("ship_to_ref"), key):
            return {"error": CHANGED}
        errors = _unshowable(row, email, address)
        if errors:
            return {"field_errors": errors}
        if row.get("claimed_by"):
            return {"error": BUSY}
        written = await ledger.change_delivery_details(
            purchase_id, agent_id, owner, buyer_email=email, shipping_address=address,
            seen_email=row["buyer_email"], seen_address=stored)
        return {"changed": True} if written is not None else {"error": CHANGE_CLOSED}
