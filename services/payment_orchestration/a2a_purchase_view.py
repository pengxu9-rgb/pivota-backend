"""The owner-facing view of an A2A-rail purchase: what `detail` holds in the unified purchase body.

Built from the owner-scoped row (db/a2a_rail_ledger.get_purchase_for_owner) by an ALLOWLIST of
columns. Never in it: the buyer's email and address, the rail member id, the rail's payment method,
token, quote and order ids, the claim and the pending write. A URL is only passed on after it is
re-vetted at read time, because both came from the rail and both are meant to be opened by a human:

  hosted_url                 the rail's buyer page (card binding / approval): https, a host on the
                             rail's allowlist (by SHA-256, as the transport does), the kind matching
                             the state, and not past its deadline, on a row that is not held for a person
                             (a2a_rail_worker.held_for_a_person: no step of any kind). Otherwise absent: nowhere to send
                             the buyer, which is exactly what an absent key says.
  totals.ceiling_source      present when `quoted_total_minor` is an approval ceiling Pivota built (the
                             checkout path has no quote): how it was built, e.g. `allowance_v1`.
  totals.ceiling_parts       beside `ceiling_source` "allowance_v1" only: {items_minor, tax_allowance_minor,
                             shipping_allowance_minor}, given only when they add up to `quoted_total_minor`
                             exactly (a2a_rail_worker.allowance_parts), so the page can show what the maximum holds.
  merchant_order_status_url  the merchant's own order page: https, on the merchant's domain or one of
                             its subdomains. A platform host (any store can mint one) is not
                             evidence it is THIS merchant's page, so it is not shown.
  shipping_address_required  an `opened` purchase whose buyer email or shipping address is incomplete
                             (the agent did not send it; AgenPas asks the buyer): `fields_missing` (the
                             door's field NAMES, email first), the `country` the address must be in
                             (the purchase's own market, a2a_markets.market_for_currency of its currency;
                             absent when no one market has it) and, once the worker has set it, its
                             `expires_at`. Never a stored value, and no URL.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional
from urllib.parse import unquote, urlsplit

import db.a2a_rail_ledger as ledger
from services.payment_orchestration import a2a_markets, a2a_rail, a2a_shipping_address, purchase_consent
from services.payment_orchestration.purchase_reconciliation import needs_reconciliation, poll_only

#: Extra SHA-256 digests (comma-separated, lower-case hex) of hosts the rail serves buyer pages from,
#: when they are not the API hosts themselves. Configured, not named, like the API host allowlist.
HOSTED_HOSTS_ENV = "A2A_RAIL_HOSTED_HOST_SHA256"

#: The state each buyer-page kind belongs to. A page from another state is stale: not shown.
#: `paying` carries the merchant's challenge (3DS) while the order is being placed.
_KIND_FOR_STATE = {
    "needs_payment_method": "card_binding",
    "awaiting_authorization": "approval",
    "paying": "authenticate",
}

#: How soon an agent polling should ask again, by state. None once terminal.
_POLL_AFTER = {"opened": 5, "quoting": 5, "paying": 5, "needs_payment_method": 15, "awaiting_authorization": 15}

_CEILING_SOURCE_RE = re.compile(r"^[a-z0-9_]{1,32}\Z")

_PUBLIC_COLUMNS = (
    "id", "state", "merchant_domain", "product_key", "product_name", "variant_title", "quantity",
    "currency", "refusal_reason", "last_error_code", "consent_version", "consented_at",
    "created_at", "updated_at", "terminal_at",
)


def _host_digests() -> frozenset:
    extra = {d.strip().lower() for d in (os.getenv(HOSTED_HOSTS_ENV) or "").split(",") if d.strip()}
    return frozenset(a2a_rail.ALLOWED_HOST_SHA256) | frozenset(extra)


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _default_port(parts: Any) -> bool:
    try:
        return parts.port in (None, 443)
    except ValueError:
        return False


def hosted_url_is_allowed(url: Any) -> bool:
    parts = urlsplit(str(url or ""))
    if parts.scheme != "https" or "@" in parts.netloc or not parts.hostname or not _default_port(parts):
        return False
    host = parts.hostname.rstrip(".").lower()
    return hashlib.sha256(host.encode("utf-8")).hexdigest() in _host_digests()


def _destination(parts: Any) -> tuple[str, str]:
    # Compare destinations independently of default port, query and fragment.
    path = unquote(unquote(parts.path)).replace("\\", "/")
    return (parts.hostname or "").lower().rstrip("."), posixpath.normpath("/" + path.lstrip("/")).lower()


def merchant_order_url_is_allowed(url: Any, merchant_domain: str, *,
                                  purchase: Optional[Mapping[str, Any]] = None, withheld: str = "") -> bool:
    if (not isinstance(url, str) or len(url) > 2048 or "\\" in url
            or any(ord(ch) < 33 or ord(ch) == 127 for ch in url)):
        return False
    if (not re.match(r"https://[a-z0-9.-]+(?::443)?(?:[/?#]|$)", url, re.I | re.ASCII)
            or re.search(r"%(?![0-9a-fA-F]{2})", url)):
        return False
    try:
        url.encode("utf-8")  # A lone surrogate must never abort a payment ledger write.
        parts = urlsplit(url)
        if parts.scheme != "https" or "@" in parts.netloc or not parts.hostname or not _default_port(parts):
            return False
        host = parts.hostname.removesuffix(".").lower()
        if not ledger._DOMAIN_RE.fullmatch(host) or re.search(r"\.(?:[0-9]+|localhost|local|internal)$", host):
            return False
        destination = _destination(parts)
        for field in ("checkout_url", "buyer_action_url"):
            start = (purchase or {}).get(field)
            if isinstance(start, str) and start and destination == _destination(urlsplit(start)):
                return False
    except ValueError:
        return False
    domain = str(merchant_domain or "").lower()
    if not domain or not (host == domain or host.endswith("." + domain)):
        return False
    # Localized cart and payment routes can start a new purchase. A checkout
    # path may also be a legitimate post-purchase page, e.g. Shopify thank-you.
    path = destination[1]
    if re.search(r"/(?:cart|basket|pay|payment|payments)(?:/|$)", path):
        return False
    if (re.search(r"/checkouts?(?:/|$)", path)
            and not re.search(r"/(?:thank[-_]you|order-received|order-status|status|confirmation)(?:/|$)", path)):
        return False
    # Inspect decoded copies only. The original signed URL is stored verbatim.
    decoded = unquote(unquote(url))
    if (a2a_rail.has_card_code(decoded) or a2a_rail._has_card_number(a2a_rail._fold(decoded).replace("+", " "))
            or (withheld and withheld.rstrip("=") in decoded)):
        return False
    return not any(a2a_rail._is_credential_key(key)
                   for key in re.findall(r"[?&#;]([^?&#;=]+)=", decoded))


def card_choice_waits(row: Mapping[str, Any], now: datetime) -> bool:
    """The purchase waits for the buyer's card choice right now: parked by the worker (`card_choice_required`) in
    `quoting`, nothing confirmed or asked for yet, no token, the wait's deadline ahead, and the choice running (its dial
    and the consent gate, ledger.card_picker_active). A new-card request clears the park code itself (the worker
    then leaves for the card page, which is its own step). A row read without migration 300's columns offers no step
    (the page could not show the choice either); 301's missing column reads as "not asked". Pure but for the dials."""
    expires = _aware(row.get("buyer_action_expires_at"))
    return (
        str(row.get("state") or "") == "quoting"
        and row.get("last_error_code") in (ledger.CARD_CHOICE_REQUIRED, ledger.CARD_RESELECTION_REQUIRED)
        and "card_confirmed_at" in row and row.get("card_confirmed_at") is None
        and row.get("card_new_requested_at") is None
        and not row.get("payment_token_id")
        and expires is not None and expires > now
        and ledger.card_picker_active()
    )


def build_view(row: Mapping[str, Any], *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The `detail` body for one owner-scoped row. Pure."""
    now = now or datetime.now(timezone.utc)
    view: Dict[str, Any] = {key: row.get(key) for key in _PUBLIC_COLUMNS}
    state = str(row.get("state") or "")
    view["totals"] = {
        "currency": row.get("currency"),
        "our_price_minor": row.get("our_price_minor"),
        "quoted_total_minor": row.get("quoted_total_minor"),
        "final_total_minor": row.get("final_total_minor"),
        "shipping_minor": row.get("shipping_minor"),
        "tax_minor": row.get("tax_minor"),
    }
    # The checkout path has no quote: `quoted_total_minor` is then an approval CEILING Pivota built (items
    # plus tax and shipping allowances), and this says how. Present only for such a ceiling, so a reader
    # can say "you approve up to this; the final total includes shipping and tax".
    source = row.get("ceiling_source")
    if row.get("quoted_total_minor") is not None and isinstance(source, str) and _CEILING_SOURCE_RE.match(source):
        view["totals"]["ceiling_source"] = source
        # Its parts (items, tax allowance, shipping allowance), only when they add up to it exactly.
        from services.payment_orchestration.a2a_rail_worker import allowance_parts

        parts = allowance_parts(row)
        if parts is not None:
            view["totals"]["ceiling_parts"] = parts
    expires = _aware(row.get("buyer_action_expires_at"))
    # A row only a person can move has no step for the buyer: whatever they did there, nobody would read it.
    held = needs_reconciliation("a2a", row)
    if held:
        from services.payment_orchestration.a2a_rail_worker import CHECKOUT_PLACING, placing_now

        if placing_now(row, now):
            # Every order passes through this for a second or two, and a buyer who waits for it reads that often. It is
            # being placed: not "we're checking what happened, don't try again".
            held, view["last_error_code"] = False, CHECKOUT_PLACING
    if state == "paying" and row.get("final_total_minor") is not None:
        # The facts of a paid order held for a person (a2a_rail_worker._held_order) are for that person: it may be for another
        # item, so it is not told as this purchase's final total.
        view["totals"].update(final_total_minor=None, shipping_minor=None, tax_minor=None)
    from services.payment_orchestration.a2a_rail_worker import mc_link_cutoff

    # A Mastercard link is offered only while the buyer can still click Continue in time; the row lives on.
    cutoff = mc_link_cutoff(row)
    link_expires = cutoff or expires
    if (
        not held and _KIND_FOR_STATE.get(state) is not None
        and row.get("buyer_action_kind") == _KIND_FOR_STATE[state]
        and hosted_url_is_allowed(row.get("buyer_action_url"))
        and (link_expires is None or link_expires > now)
    ):
        view["hosted_url"] = row["buyer_action_url"]
        view["hosted_url_expires_at"] = cutoff or row.get("buyer_action_expires_at")
    if (
        state == "awaiting_authorization" and row.get("buyer_action_kind") == "approval"
        and link_expires is not None and link_expires <= now
    ):
        # Too late to start this approval, and the purchase has not ended: a Mastercard's waits for one that was started in
        # time, and any purchase waits for the sweep. Said, or a reader cannot tell "no page any more" from "no page yet".
        # (Not of a held one: `poll_only`.)
        view["approval_link_closed"] = {"ends_at": row.get("buyer_action_expires_at")}
    if not held and purchase_consent.gate_on() and ledger.card_consent_waits(row) and (expires is None or expires > now):
        # No card page yet: it is asked for only after the buyer accepts the card step's terms. The gate turns this
        # into the step's marker (purchase_consent.gate), or drops it once accepted; no page, no value of the buyer's.
        view["card_consent_required"] = {"expires_at": row.get("buyer_action_expires_at")}
    if state == "needs_payment_method" and view.get("hosted_url"):
        from services.payment_orchestration import payment_programs
        from services.payment_orchestration.a2a_rail_worker import _agentpay_binding, _card_page_is_retry

        if _card_page_is_retry(row):
            # The card page before this one ended without a card (a2a_rail_worker CARD_PAGE_RETRIES): here is another. Not
            # while that other one is only asked for: the page on the row is the one that ended.
            view["card_step_reason"] = "card_not_added"
        elif _agentpay_binding(row) and row.get("stated_payment_method") != payment_programs.MASTERCARD:
            # The buyer has a Mastercard already, but not one that can pay here: the page and the agent say why it is asked
            # for again (a2a_rail_worker AGENTPAY_BINDING). Only beside that page, and not for a buyer who said they pay by
            # Mastercard: they get that page first, whether or not they have one saved.
            view["card_step_reason"] = "add_mastercard_again"
    if not held and a2a_shipping_address.awaits_contact(row, now):
        # Asked for only while the purchase waits for it: THE shared rule (a2a_shipping_address.awaits_contact),
        # which the consent POST applies too, so the read never offers a step the POST then refuses.
        required: Dict[str, Any] = {
            "fields_missing": a2a_shipping_address.fields_missing(row.get("buyer_email"), row.get("shipping_address"))}
        # The one country the write takes for this purchase (its currency's market): the form offers exactly it.
        country = a2a_markets.market_for_currency(row.get("currency"))
        if country is not None:
            required["country"] = country
        if expires is not None and row.get("buyer_action_kind") is None:
            required["expires_at"] = row.get("buyer_action_expires_at")
        view["shipping_address_required"] = required
    if not held and card_choice_waits(row, now):
        # The worker waits for the buyer to confirm (or add) the paying card on the AgenPas page before any token (the card
        # choice, migration 300): the buyer has a step, on our own page, with the wait's deadline. No URL here: the
        # gateway puts the buyer's AgenPas link in `next_action` (purchase_view.unified_body builds kind `card_choice`).
        view["card_choice_required"] = {"expires_at": row.get("buyer_action_expires_at")}
    if state == "completed" and not held:
        if row.get("merchant_order_id"):
            view["order_reference"] = row["merchant_order_id"]
        if merchant_order_url_is_allowed(row.get("merchant_order_status_url"), row.get("merchant_domain"), purchase=row):
            view["merchant_order_status_url"] = row["merchant_order_status_url"]
    view["poll_after_seconds"] = None if state in ledger.TERMINAL_STATES else _POLL_AFTER.get(state, 10)
    return poll_only(view) if held else view


async def owner_view(
    *, purchase_id: str, agent_id: str, agent_user_ref_hash: str, consents: Any = purchase_consent.LOOKUP
) -> Optional[Dict[str, Any]]:
    """None when the purchase is not this owner's or does not exist (the same answer).

    Every surface takes this rail's hosted URL from here, so the AgenPas consent gate is applied here:
    with AGENPAS_CONSENT_GATE on and no consent for the page's step, no `hosted_url` and a `buyer_step`
    marker instead (services/payment_orchestration/purchase_consent.py; `authenticate` is never gated).
    `consents` is a list page's one-read snapshot."""
    row = await ledger.get_purchase_for_owner(purchase_id, agent_id, agent_user_ref_hash)
    if row is None:
        return None
    return await purchase_consent.gate(
        build_view(row), rail="a2a", rail_purchase_id=str(row.get("id") or purchase_id),
        rail_state=row.get("state"), agent_id=agent_id, consents=consents,
    )
