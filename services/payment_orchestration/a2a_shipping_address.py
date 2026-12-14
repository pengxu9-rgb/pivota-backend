"""The buyer's shipping address and email on the A2A rail: what is missing, and how a submitted one is read.

The owner's decision: the partner agent sends the buyer's shipping address; when it does not, AgenPas
asks the buyer for it. Three readers share these rules, so they cannot come to disagree:

  the door      routes/agent_commerce_purchases (POST on the A2A rail): email and address are OPTIONAL while
                capture is on; one that is given is validated here (the Reap rules and the length caps).
  the write     routes/agent_internal_commerce_purchases (`POST .../{id}/shipping-address`): the gateway's
                buyer form, validated field by field (`field_errors`).
  the worker    services/payment_orchestration/a2a_rail_worker._opened: a checkout-path row with a field
                missing parks, sending nothing (`shipping_address_required`), until the write lands or the
                deadline passes (`shipping_address_expired`).
  the view      services/payment_orchestration/a2a_purchase_view: `fields_missing`, never a stored value.

THE FIELDS are the door's own (the Reap client's vocabulary): email, firstName, lastName, phone,
addressLine1, addressLine2 (optional), city, region (optional), postalCode (optional), country. The country must be
a market switched on for the rail (a2a_markets.enabled_markets, `A2A_RAIL_MARKETS`, the US only by default).
PIVOTA HAS NO ADDRESS RULES OF ITS OWN: the fields required are the ones the checkout relay sends (the Reap
client's required set, `REQUIRED_ADDRESS_FIELDS`); a region or postcode given is sent as written, in no format of
ours. Which fields a store needs, and in what format, is the store platform's to say (its quote and checkout
answer), and Visa validates what it is sent.

CAPTURE (`capture_enabled`) is ONE predicate, read by the door, the view and the worker alike: the internal read's
dial AGENPAS_INTERNAL_READ_ENABLED (whose router carries the write) AND the checkout step AND the token step AND
the AgenPas consent gate (AGENPAS_CONSENT_GATE: no address is ever asked for without it; the form itself is a
consent-gated step, services/payment_orchestration/purchase_consent.py).
Only then does the worker wait for a missing contact, so only then may the door accept a purchase without one
or the view ask the buyer for it. With any of the three off nothing here changes what the door accepts (with
the read dial off the write is not registered either).

THE MARKET of an A2A purchase is the address's country; with no address it comes from the purchase's own
currency (`market_for_currency`: one market per currency), never a default. A market that is not switched on is
refused on the A2A path by name, `shipping_country_unsupported`; no market at all (no address and no currency
that names one) is `shipping_market_unknown`.

No function here logs, and no error carries a submitted value: a field error is a short code (`required`,
`invalid`, `too_long`, `unsupported`).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

import services.reap_agentic_client as rc
import services.reap_agentic_purchase as reap_svc
from services.payment_orchestration import a2a_markets

logger = logging.getLogger(__name__)

#: The internal read's dial (routes/agent_internal_commerce_purchases.AGENPAS_INTERNAL_READ_ENABLED_ENV).
CAPTURE_DIAL_ENV = "AGENPAS_INTERNAL_READ_ENABLED"
#: Shipping-address capture's OWN dial (default off, read per request): the consent gate also serves the Reap
#: rail's partner rule, so turning it on must not by itself make the A2A door take purchases without an address.
CAPTURE_ENABLED_ENV = "A2A_SHIPPING_CAPTURE_ENABLED"
#: Why a purchase still missing its contact ends while capture is off (the worker, `expired`), and why the
#: gateway's shipping-address write is refused then (409): one name for both.
SHIPPING_ADDRESS_NOT_COLLECTED = "shipping_address_not_collected"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: The worker's park code while a field is missing, and the code a row ends with when the deadline passes.
SHIPPING_ADDRESS_REQUIRED = "shipping_address_required"
SHIPPING_ADDRESS_EXPIRED = "shipping_address_expired"

#: FAILS CLOSED, BY DESIGN: a value the buyer gives that is exactly the DAVV's three digits (a bare addressLine2
#: "715") is, once the confirm card echoes the address, indistinguishable from the DAVV echoed back. The relay's
#: whole-value rule scrubs it and the setup answer is not confirmed (a2a_rail._scrub_needles): the purchase is
#: cancelled before anything is submitted. About 1 in 1000 bare 3-digit line 2s. Pinned in
#: tests/test_agenpas_shipping_address.py; not to be relaxed here.
ADDRESS_FIELDS = ("firstName", "lastName", "phone", "addressLine1", "addressLine2", "city", "region",
                  "postalCode", "country")
#: The fields every address must have, in every market: exactly the Reap client's required set
#: (services/reap_agentic_client._ADDRESS_REQUIRED) and what the checkout relay sends (a2a_rail.CHECKOUT_SHIPPING_REQUIRED).
#: `region` and `postalCode` are never required here: the store's platform asks for them if it needs them.
REQUIRED_ADDRESS_FIELDS = ("firstName", "lastName", "phone", "addressLine1", "city", "country")
#: Every field the write reads, in the order `fields_missing` lists them (email first: the card binding
#: needs it before anything else).
FIELDS = ("email",) + ADDRESS_FIELDS
MAX_LENGTH = {"email": 254, "firstName": 100, "lastName": 100, "phone": 32, "addressLine1": 200,
              "addressLine2": 200, "city": 100, "region": 100, "postalCode": 32, "country": 2}
_PHONE_RE = re.compile(r"^\+?[0-9][0-9 ().-]{5,30}\Z")


def read_dial_enabled() -> bool:
    """The internal read's dial alone (the write's router is registered on it)."""
    return (os.getenv(CAPTURE_DIAL_ENV) or "").strip().lower() in _TRUTHY


def capture_enabled() -> bool:
    """Whether a purchase may wait for the buyer's contact. THE one predicate for the door (web), the view (web,
    and the worker when it records events) and the worker; it gives the same answer in every process:
      - A2A_SHIPPING_CAPTURE_ENABLED, its own dial;
      - the internal read's dial (its router carries the write);
      - the checkout step AND the token step (the worker's checkout path);
      - the consent gate on, AND a consent that can actually be given (purchase_consent.consent_can_be_given:
        the terms / privacy configuration and offer secret, the consent write's dial, its key). Not
        `write_ready`: that also asks whether THIS process mounted the write's router, which only web knows;
        the worker would then answer differently from web for the same row."""
    if not read_dial_enabled() or (os.getenv(CAPTURE_ENABLED_ENV) or "").strip().lower() not in _TRUTHY:
        return False
    # Imported here: the worker imports this module.
    from services.payment_orchestration import a2a_rail, a2a_rail_worker, purchase_consent

    return (purchase_consent.gate_on() and purchase_consent.consent_can_be_given()
            and a2a_rail.checkout_step_enabled() and a2a_rail_worker.token_step_enabled())


def _aware(value: Any) -> Optional[datetime]:
    if isinstance(value, str) and value.strip():
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _address(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def incomplete_address(value: Any) -> Optional[Dict[str, Any]]:
    """The stored address when it is there but lacks a required field, else None. Such an address counts as
    ABSENT (THE waiting rule, `fields_missing`): the gateway's write may replace it, and the worker's park
    does not take it for a complete contact (db/a2a_rail_ledger: both compare on exactly this value)."""
    address = _address(value)
    if not isinstance(address, Mapping) or not address:
        return None
    if any(not str(address.get(f) or "").strip() for f in REQUIRED_ADDRESS_FIELDS):
        return dict(address)
    return None


def address_missing(value: Any) -> bool:
    """No stored address, or one that lacks a required field: the write asks for the whole address."""
    address = _address(value)
    return not (isinstance(address, Mapping) and address) or incomplete_address(address) is not None


def contact_missing(row: Mapping[str, Any]) -> bool:
    """The row still lacks a part of its contact (`fields_missing`, per field) and it was never purged."""
    return not row.get("contact_purged_at") and bool(
        fields_missing(row.get("buyer_email"), _address(row.get("shipping_address"))))


#: Set once the unreadable-setting line has been logged (one line per process).
_MARKETS_UNREADABLE_WARNED: list = []


def market_off(row: Mapping[str, Any]) -> bool:
    """The purchase's market (the one market of its currency) exists and is not switched on for the rail any more: an
    address for it can never be taken (the write refuses `country: unsupported`). A currency with no market at all is
    NOT this case: the door never opens one, and the quote and token steps refuse it by their own codes. The worker ends such a
    purchase before any new call while it is `opened` or `needs_payment_method` (a2a_rail_worker), and no form is
    offered for it. A2A_RAIL_MARKETS stops NEW purchases only: a purchase that holds a token is stopped by the token
    and checkout dials and the run condition, never by this."""
    if not a2a_markets.markets_setting_readable():
        # A typo in the setting must not end every live purchase for good: "can't tell" ends nothing. One constant
        # line, never the value (a2a_markets warns about the value itself, once per value).
        if not _MARKETS_UNREADABLE_WARNED:
            _MARKETS_UNREADABLE_WARNED.append(True)
            logger.warning("a2a_shipping_address: A2A_RAIL_MARKETS is unreadable; no purchase is ended for its market")
        return False
    market = a2a_markets.market_for_currency(row.get("currency"))
    return market is not None and not a2a_markets.market_enabled(market)


def awaits_contact(row: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """THE waiting-for-contact rule, for the read (the view's form and the consent block's offer) and the consent
    POST alike: the purchase is `opened`, `contact_missing`, its market still on (`market_off`), its deadline
    (`buyer_action_expires_at`, set by the worker's park) not passed, and capture on."""
    if str(row.get("state") or "") != "opened" or not contact_missing(row) or market_off(row):
        return False
    deadline = _aware(row.get("buyer_action_expires_at")) if row.get("buyer_action_kind") is None else None
    if deadline is not None and deadline <= (now or datetime.now(timezone.utc)):
        return False
    return capture_enabled()


#: The refusals of the A2A door on the market (routes/agent_commerce_purchases).
SHIPPING_COUNTRY_UNSUPPORTED = "shipping_country_unsupported"
SHIPPING_MARKET_UNKNOWN = "shipping_market_unknown"


def market_for_currency(currency: Any, markets: Mapping[str, str]) -> Optional[str]:
    """The one market whose currency is `currency` (`markets`: market -> currency), or None when none or several
    do. Never a default."""
    code = str(currency or "").strip().upper()
    found = [market for market, cur in markets.items() if cur == code]
    return found[0] if len(found) == 1 else None


def fields_missing(buyer_email: Any, shipping_address: Any) -> List[str]:
    """The fields a stored contact lacks, by name, email first. Never a value."""
    missing = [] if str(buyer_email or "").strip() else ["email"]
    address = shipping_address if isinstance(shipping_address, Mapping) else {}
    missing.extend(f for f in REQUIRED_ADDRESS_FIELDS if not str(address.get(f) or "").strip())
    return missing


def door_address(raw: Mapping[str, Any]) -> Dict[str, str]:
    """The door's address on the A2A rail, capture on or off: the Reap rules (reap_svc._validated_buyer's address
    half: printable text, the required fields), the write's length caps (`MAX_LENGTH`), the country upper-cased.
    Nothing else: a region or postcode is the buyer's as written. Raises `PurchaseRefused("invalid_address",
    <field names only>)`."""
    cleaned = {key: reap_svc._clean_buyer_text(value) for key, value in dict(raw).items()}
    if not all(reap_svc._is_clean(value) for value in cleaned.values()):
        raise reap_svc.PurchaseRefused("invalid_address", "shipping address contains characters that are not printable")
    try:
        shipping = rc.build_shipping_address(cleaned)
    except rc.ReapRequestError as exc:
        raise reap_svc.PurchaseRefused("invalid_address", str(exc)) from None  # names missing keys only
    if not shipping:
        raise reap_svc.PurchaseRefused("invalid_address", "a shipping address is required")
    shipping = dict(shipping)
    too_long = sorted(key for key, value in shipping.items() if len(value) > MAX_LENGTH.get(key, 0))
    if too_long:
        # The write's caps (`read_submission`), so the door stores nothing the write would refuse.
        raise reap_svc.PurchaseRefused("invalid_address", "shipping address fields too long: " + ",".join(too_long))
    shipping["country"] = shipping["country"].upper()
    return shipping


def door_email(raw: Any) -> str:
    """The door's email rule (reap_svc._validated_buyer's email half). Raises `PurchaseRefused`."""
    email = reap_svc._clean_buyer_text(raw)
    if not reap_svc._EMAIL_RE.match(email) or not reap_svc._is_clean(email):
        raise reap_svc.PurchaseRefused("invalid_request", "buyer.email is not an email address")
    return email


#: `read_submission`'s default: no market given (the pure reader used without a purchase). Not None, which means
#: "the purchase's currency names no market" and refuses every country.
_NO_MARKET: Any = object()


def read_submission(
    body: Any, *, email_required: bool, address_required: bool, market: Any = _NO_MARKET,
) -> Tuple[Optional[str], Optional[Dict[str, str]], Dict[str, str]]:
    """(email or None, address or None, field_errors) for the gateway's flat body. A part may be left out
    when the row already has it (`email_required` / `address_required` False); a part that is sent is read
    whole. The address that comes back is exactly what the door would store for the same input.

    `market` is the purchase's own market (a2a_markets.market_for_currency of its currency): a country other
    than it is `country: unsupported`, so a purchase priced in CAD is never given a US address. The write passes
    it always; None (no one market for the currency) refuses every country. A region or postcode given is read
    as text (printable, within its length), in no format of ours."""
    if not isinstance(body, Mapping):
        return None, None, {"body": "invalid"}
    market_given = market is not _NO_MARKET
    errors: Dict[str, str] = {}
    values: Dict[str, str] = {}
    for name in FIELDS:
        raw = body.get(name)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        if not isinstance(raw, str):
            errors[name] = "invalid"
            continue
        text = reap_svc._clean_buyer_text(raw)
        if not text:
            continue
        if not reap_svc._is_clean(text):
            errors[name] = "invalid"
        elif len(text) > MAX_LENGTH[name]:
            errors[name] = "too_long"
        else:
            values[name] = text
    email = values.pop("email", None)
    if email is None and "email" not in errors and email_required:
        errors["email"] = "required"
    elif email is not None and not reap_svc._EMAIL_RE.match(email):
        errors["email"] = "invalid"
    sent_address = any(name in values or name in errors for name in ADDRESS_FIELDS)
    address: Optional[Dict[str, str]] = None
    if sent_address or address_required:
        if "country" in values:
            values["country"] = values["country"].upper()
        for name in REQUIRED_ADDRESS_FIELDS:
            if name not in values and name not in errors:
                errors[name] = "required"
        if "country" in values and (not a2a_markets.market_enabled(values["country"])
                                    or (market_given and values["country"] != market)):
            errors["country"] = "unsupported"
        if "phone" in values and (not _PHONE_RE.match(values["phone"])
                                  or not 7 <= sum(ch.isdigit() for ch in values["phone"]) <= 15):
            errors["phone"] = "invalid"
        if not any(name in errors for name in ADDRESS_FIELDS):
            try:
                address = door_address(values)
            except reap_svc.PurchaseRefused:
                errors["address"] = "invalid"
    if errors:
        return None, None, errors
    return email, address, {}
