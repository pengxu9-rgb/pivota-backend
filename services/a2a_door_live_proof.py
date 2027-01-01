"""The `door_live` variant proof: the merchant's own UCP door, read by the gateway at create time.

WHAT IT IS. On the A2A cart-link create, a MIRRORED product's chosen variant is bought only when something proves
it (routes/agent_commerce_reap.py `_load_cart_link_item`, mirror branch). Until now that was only the storefront
proof stored on the product's seed (services/shopify_variant_identity.py, at most 7 days old). The gateway's
`start_purchase` can now ask the store's own UCP door about that ONE variant, moments before the create
(PIVOTA-Agent src/services/startPurchaseDoorRead.js), and post what the store said as `door_read`. This module
decides what that read proves. It is the backend's rule; the gateway decides nothing.

DARK. `A2A_DOOR_LIVE_PROOF_ENABLED` (read per call; default OFF). Off, a `door_read` in the body is ignored entirely
(never parsed): the create decides exactly as it did before this module existed.

THE RULE, when on and a `door_read` is present (the gateway sends one only when the store ANSWERED):
  * it must be a well-formed read of THIS purchase -- the lookup source; the host the order goes to (one `www.`
    fold, no subdomain or lookalike); the buyer's market; the chosen variant, exactly; read within the last
    `DOOR_READ_MAX_AGE_S` seconds and not in the future beyond `DOOR_READ_FUTURE_SKEW_S` -- or it is REFUSED
    (`row_variant_unverified`). A read we cannot trust is never quietly replaced by the stored proof: it is a
    gateway or clock fault, and the purchase fails closed.
  * `not_found` (the store says it has no such variant): REFUSED, `row_variant_unverified`. A live negative wins over
    any stored proof.
  * `found` and not available: REFUSED, `row_variant_unverified`.
  * `found` for a product whose store handle is not the seed's own product page handle (the product we sell), or a
    seed with no readable product page: REFUSED, `row_variant_unverified`. A store answers any variant number it
    has, whichever product it belongs to; availability alone is not this product.
  * `found` in a currency other than the market's: REFUSED, `row_currency_mismatch`.
  * otherwise PROVEN. A differing price normally refuses with `row_price_stale`. With the separate
    A2A_DOOR_LIVE_QUOTE_ENABLED switch, the verified store price may replace a stale variant offer for this
    create only. The buyer's expected money must still match exactly and the total must pass the rail cap.
  * NO `door_read` (the store said nothing: no door, a 429, a timeout...): this module is not asked, and the stored
    7-day proof decides, as before.

WHO MAY SEND ONE. Only the gateway. The create route authenticates the AGENT (its API key) and the buyer (their
token), and the gateway forwards the partner agent's own key, so any agent holding a key could otherwise post its own
`door_read` and a forged fresh `found` would stand in for a stale proof. A `door_read` is therefore read only when the
request also carries the gateway's Google-signed Cloud Run identity token in `GATEWAY_IDENTITY_HEADER`, verified by
utils/gateway_oidc_auth.py `verify_purchase_gateway_identity`: the PURCHASE channel's own audience and allow-list
(`AGENT_PURCHASE_GATEWAY_OIDC_AUDIENCE`, `AGENT_PURCHASE_GATEWAY_SERVICE_ACCOUNTS`), never the ops gate's; either
unset, or the audience equal to the ops one, = nothing verifies. A `door_read` without a verified identity is IGNORED -- never parsed,
never an error, the stored proof decides exactly as if none had been sent -- so a forged read buys nothing and a
gateway whose token failed loses only the live read.

THE ONE OTHER SENDER: the AgenPas picker's server, on the backend's internal product-selection routes
(routes/agent_product_selections.py: eligibility, quote, approve). Those routes authenticate their caller with
AGENPAS_INTERNAL_SELECTION_KEY, which no agent holds, and that authentication admits the read in place of the gateway
identity. The flag, the named variant and every field rule above are the same.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, NamedTuple, Optional
from urllib.parse import unquote

from starlette.concurrency import run_in_threadpool

from services import reap_agentic_purchase as svc
from services.curated_brand_feed import _same_storefront_host
from services.shopify_variant_identity import product_js_url
from utils import gateway_oidc_auth

logger = logging.getLogger(__name__)

A2A_DOOR_LIVE_PROOF_ENABLED_ENV = "A2A_DOOR_LIVE_PROOF_ENABLED"
A2A_DOOR_LIVE_QUOTE_ENABLED_ENV = "A2A_DOOR_LIVE_QUOTE_ENABLED"
# Default off. On (with proof and quote): a differing live quote may replace a product-level `::canonical`
# placeholder offer when the stored proof is a fresh sole-variant proof (`CART_PROOF_SCOPE_SOLE`).
A2A_DOOR_LIVE_QUOTE_SOLE_PLACEHOLDER_ENABLED_ENV = "A2A_DOOR_LIVE_QUOTE_SOLE_PLACEHOLDER_ENABLED"
# Default off. On (with proof and quote): Shop Pay and Reap cart-link create (and Reap resume verification)
# may pass a verified gateway `door_read` into `_load_cart_link_item` and compare against its live quote.
PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED_ENV = "PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED"
# Default off. On: an A2A purchase of a catalog item opens only at a price the store gave during this request.
A2A_LIVE_PRICE_REQUIRED_ENV = "A2A_LIVE_PRICE_REQUIRED"
# Shorter than identity proof. Recheck immediately before the money and amount gates.
QUOTE_MAX_AGE_S = 60
QUOTE_FUTURE_SKEW_S = 5
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: The proof scope a door read proves (beside shopify_variant_identity's sole / named).
CART_PROOF_SCOPE_DOOR_LIVE = "door_live"
#: The one source this module reads (the gateway's lookup_catalog read).
DOOR_READ_SOURCE = "ucp_lookup_catalog"
#: How old a door read may be. The gateway reads it immediately before the create; minutes are generous.
DOOR_READ_MAX_AGE_S = 300
#: How far in the future a read may claim to be (the two services' clocks).
DOOR_READ_FUTURE_SKEW_S = 60

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")
_VARIANT = re.compile(r"^[0-9]{6,20}$")
_MARKET = re.compile(r"^[A-Z]{2}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")
_JS_HANDLE = re.compile(r"/products/([^/]+)\.js$")


def enabled() -> bool:
    """Is the door_live proof on? Read now; default OFF."""
    return (os.getenv(A2A_DOOR_LIVE_PROOF_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def quote_enabled() -> bool:
    """A quote requires both the authenticated proof channel and explicit price authority."""
    return enabled() and (os.getenv(A2A_DOOR_LIVE_QUOTE_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def sole_placeholder_quote_enabled() -> bool:
    """A differing live quote on a sole-variant `::canonical` placeholder requires proof, quote, and this switch."""
    return (quote_enabled()
            and (os.getenv(A2A_DOOR_LIVE_QUOTE_SOLE_PLACEHOLDER_ENABLED_ENV) or "").strip().lower() in _TRUTHY)


def rails_quote_enabled() -> bool:
    """Shop Pay and Reap gateway `door_read` pass-through requires proof, quote, and this switch."""
    return (quote_enabled()
            and (os.getenv(PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED_ENV) or "").strip().lower() in _TRUTHY)


def price_required() -> bool:
    """THE STORE PRICES IT, OR NOBODY DOES. Our stored price finds a product; it never sells one. Without the quote
    channel nothing could ever be sold, so the rule needs that switch too: alone it does nothing."""
    return quote_enabled() and (os.getenv(A2A_LIVE_PRICE_REQUIRED_ENV) or "").strip().lower() in _TRUTHY


#: The header carrying the gateway's own identity token (NOT `Authorization`: there the agent's API key may ride).
GATEWAY_IDENTITY_HEADER = "X-Pivota-Gateway-Identity"


async def from_gateway(headers: Any, *, state: Any = None) -> bool:
    """True only when `headers` carry a gateway identity token that verifies. Never raises; any failure is False.

    `state` is the request's `request.state`: when the purchase route's gateway-only dependency already VERIFIED this
    request's identity (utils/purchase_gateway_channel.py, dial shadow or enforce), that identity is reused and the
    token is not verified a second time. Anything else (no state, the dial off, a refused identity) takes the path
    below, unchanged.

    The verification is synchronous and may fetch Google's certificates, so it runs in a threadpool under the ops
    route's own ceiling. The token is never logged; a refusal logs a short code only."""
    from utils import purchase_gateway_channel

    if purchase_gateway_channel.verified_identity(state) is not None:
        return True
    token = ""
    try:
        token = str(headers.get(GATEWAY_IDENTITY_HEADER) or "").strip()
    except Exception:  # noqa: BLE001 - a header bag we cannot read is no identity
        token = ""
    if not token:
        logger.warning("a2a door_read ignored: no_gateway_identity")
        return False
    if not gateway_oidc_auth.purchase_gateway_identity_enabled():
        logger.warning("a2a door_read ignored: gateway_identity_unconfigured")
        return False
    try:
        await asyncio.wait_for(run_in_threadpool(gateway_oidc_auth.verify_purchase_gateway_identity, token),
                               timeout=gateway_oidc_auth.VERIFY_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("a2a door_read ignored: gateway_identity_timeout")
        return False
    except Exception as exc:  # noqa: BLE001 - FAIL CLOSED: a bug here must ignore the read, never admit it
        logger.warning("a2a door_read ignored: gateway_identity_%s", getattr(exc, "code", "refused"))
        return False
    return True


class DoorLiveProof(NamedTuple):
    variant_id: str
    #: The store's own price for the variant, in minor units of `currency` (the market's).
    price_minor: int
    currency: str
    read_at: datetime

    def quoted_unit_minor(self, *, now: Optional[datetime] = None) -> int:
        current = now or datetime.now(timezone.utc)
        age = current - self.read_at
        if not -timedelta(seconds=QUOTE_FUTURE_SKEW_S) <= age <= timedelta(seconds=QUOTE_MAX_AGE_S):
            raise svc.PurchaseRefused("row_price_stale", "store quote outside its price window")
        return self.price_minor


def resolve_unit_minor(
    facts: Mapping[str, Any], *, variant_id: str, now: Optional[datetime] = None,
) -> tuple[int, str, Optional[DoorLiveProof]]:
    """Return `(unit_minor, currency, quote)` for a cart-link load, validating any `door_quote` against the
    selected variant, currency, and quote freshness window."""
    unit_minor, currency = facts["our_price_minor"], facts["currency"]
    quote = facts.get("door_quote")
    if quote is not None:
        if quote.variant_id != variant_id or quote.currency != currency:
            raise svc.PurchaseRefused("row_variant_unverified")
        unit_minor = quote.quoted_unit_minor(now=now)
    return unit_minor, currency, quote


def normalize_handle(raw: Any) -> Optional[str]:
    """A Shopify product handle in the gateway's one comparison form (PIVOTA-Agent ucpLiveOfferRead.js
    `normalizeProductHandle`): percent-decoded, NFC, lower case; letters, marks and digits of any script, `-`, `_`,
    starting with a letter or digit. Anything else is None."""
    if not isinstance(raw, str):
        return None
    try:
        h = unquote(raw.strip(), errors="strict")
    except UnicodeDecodeError:
        return None
    h = unicodedata.normalize("NFC", h).lower()
    if not h:
        return None
    for i, ch in enumerate(h):
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N"):
            continue
        if i > 0 and (cat[0] == "M" or ch in "-_"):
            continue
        return None
    return h


def seed_product_handle(seed: Mapping[str, Any]) -> Optional[str]:
    """The handle of the seed's own product page (`canonical_url`, else `destination_url`: the page its stored
    proofs were read from), or None."""
    url = seed.get("canonical_url") or seed.get("destination_url")
    js = product_js_url(str(url)) if url else None
    m = _JS_HANDLE.search(js or "")
    return normalize_handle(m.group(1)) if m else None


def stored_variant_title(seed_data: Any, variant_id: Any) -> Optional[str]:
    """DISPLAY ONLY: the stored proof's title for the variant a door read proved, when that proof names the SAME
    variant (fresh or not: a title is not a proof). Otherwise None, as for any untitled variant."""
    from services.shopify_variant_identity import _cart_proof, clean_variant_title

    proof = _cart_proof(seed_data) or {}
    if variant_id is None or str(proof.get("variant_id") or "") != str(variant_id):
        return None
    return clean_variant_title(proof.get("variant_title"))


def _refuse(reason: str) -> svc.PurchaseRefused:
    return svc.PurchaseRefused("row_variant_unverified", f"door read: {reason}")


def _read_at(raw: Any, now: datetime) -> Optional[datetime]:
    if not isinstance(raw, str) or not _ISO_UTC.match(raw):
        return None
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    if now - timedelta(seconds=DOOR_READ_MAX_AGE_S) <= at <= now + timedelta(seconds=DOOR_READ_FUTURE_SKEW_S):
        return at
    return None


def prove(
    door_read: Any, *, merchant_host: str, seed: Mapping[str, Any], seed_host: Optional[str], variant_id: Optional[str],
    market_country: str, market_currency: str, now: Optional[datetime] = None,
) -> DoorLiveProof:
    """What `door_read` proves about the chosen variant: a DoorLiveProof, or PurchaseRefused (see the module rule).

    `merchant_host` is the host the order goes to (as posted); `seed` the product's seed row and `seed_host` its
    storefront host (None when the seed is not this store's: `_seed_storefront_host`); `variant_id` the chosen
    sku's numeric Shopify variant; `market_currency` the market's currency.
    """
    current = now or datetime.now(timezone.utc)
    if not isinstance(door_read, Mapping):
        raise _refuse("not an object")
    if door_read.get("source") != DOOR_READ_SOURCE:
        raise _refuse("unknown source")
    host = door_read.get("host")
    if not isinstance(host, str) or not _HOST.match(host) or not _same_storefront_host(merchant_host, host):
        raise _refuse("another host")
    market = door_read.get("market")
    if not isinstance(market, str) or not _MARKET.match(market) or market != str(market_country or "").upper():
        raise _refuse("another market")
    read_variant = door_read.get("variant_id")
    if (not isinstance(read_variant, str) or not _VARIANT.match(read_variant)
            or not variant_id or read_variant != str(variant_id)):
        raise _refuse("another variant")
    read_at = _read_at(door_read.get("read_at"), current)
    if read_at is None:
        raise _refuse("not fresh")
    outcome = door_read.get("outcome")
    if outcome == "not_found":
        raise _refuse("the store has no such variant")
    if outcome != "found":
        raise _refuse("unknown outcome")
    available = door_read.get("available")
    if type(available) is not bool:
        raise _refuse("no availability")
    if available is not True:
        raise _refuse("the store has it unavailable")
    # THE PRODUCT BINDING: the store's product for this variant is the product we sell (the seed's own page).
    read_handle = door_read.get("product_handle")
    own = seed_product_handle(seed) if seed_host else None
    if not own or normalize_handle(read_handle) != own or read_handle != own:
        raise _refuse("another product")
    price = door_read.get("price_minor")
    currency = door_read.get("currency")
    if type(price) is not int or price <= 0 or not isinstance(currency, str) or not _CURRENCY.match(currency):
        raise _refuse("no price")
    if currency != str(market_currency or "").upper():
        raise svc.PurchaseRefused("row_currency_mismatch", "door read: the store prices in another currency")
    return DoorLiveProof(read_variant, price, currency, read_at)
