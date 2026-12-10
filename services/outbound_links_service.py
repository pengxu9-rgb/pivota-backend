import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote_plus, urlencode, urlparse, urlunparse, parse_qsl

from sqlalchemy import and_, desc, func, or_, select

from db.database import database
from db.outbound_links import outbound_link_rules, outbound_click_events, outbound_link_allowed_domains
from services.synthetic_call import is_synthetic_call
from services.commerce_attribution_service import (
    PVT_CLICK_ID,
    PVT_PRODUCT_ID,
    PVT_PROMPT_CLUSTER,
    PVT_SURFACE,
    PVT_VARIANT_ID,
    apply_pvt_params,
    materialize_attribution_context,
    record_surface_event,
)


DEFAULT_UTM_TEMPLATE = "utm_source=pivota&utm_medium={{tool}}&utm_campaign={{market}}"
DEFAULT_DISCLOSURE_TEXT = "Prices may change. We may earn a commission from qualifying purchases."


SCOPE_ORDER = ["sku", "brand", "category", "role", "default"]
ALLOWED_DOMAIN_CACHE_TTL_MS = max(
    1000,
    min(
        24 * 60 * 60 * 1000,
        int(os.getenv("FIND_PRODUCTS_MULTI_SEED_ALLOWLIST_CACHE_TTL_MS", "300000") or 300000),
    ),
)
_ALLOWED_DOMAIN_CACHE: Dict[str, Tuple[int, List[str]]] = {}
_ALLOWED_DOMAIN_INFLIGHT: Dict[str, asyncio.Task[List[str]]] = {}


def _now_ts() -> int:
    return int(time.time())


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


def _b64url_decode(raw: str) -> bytes:
    padded = raw + "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8"))


def _signing_secret() -> str:
    """HMAC key for /r redirect tokens.

    The JWT fallback goes through require_jwt_secret() rather than reading
    os.environ. Reading the env var directly meant this signer escaped the
    strength guard entirely: on a host with no JWT_SECRET_KEY, authentication
    refused loudly while these tokens kept being signed with a literal from this
    repo. Only the fallback is guarded — a deployment that sets its own
    OUTBOUND_LINKS_SIGNING_SECRET never reads the JWT key and should not be held
    to its strength.
    """
    explicit = os.getenv("OUTBOUND_LINKS_SIGNING_SECRET") or os.getenv("ADMIN_API_KEY")
    if explicit:
        return explicit

    from config.settings import require_jwt_secret

    return require_jwt_secret() or "dev-insecure-secret"

def _reports_signing_secret() -> str:
    # Prefer a dedicated secret so outbound report-share links can be rotated independently.
    return os.getenv("OUTBOUND_REPORTS_SIGNING_SECRET") or _signing_secret()


def make_rule_id() -> str:
    return f"lr_{uuid.uuid4().hex[:24]}"


def normalize_tool(tool: Optional[str]) -> str:
    t = str(tool or "").strip()
    return t or "*"


def normalize_market(market: Optional[str]) -> str:
    # ABSENT (None / blank) serves as US, by design (see MARKET PROVENANCE below). A SENT value is kept: only an
    # ASCII value is upper-cased, since case mapping reads a look-alike ('ſg') as a real market ('SG').
    m = str(market or "").strip()
    m = m.upper() if m.isascii() else m
    return m or "US"


# ---------------------------------------------------------------------------------------------
# MARKET PROVENANCE. `normalize_market` above, and the `... or "US"` in every other minter,
# DEFAULT an unknown market to "US". That default is load-bearing for serving — it picks the
# `outbound_link_rules` row, the domain allowlist, the `{{market}}` in the UTM campaign and the
# `market` column on the click event — and NOTHING here changes it.
#
# But a defaulted "US" is a PLACEHOLDER, not a fact about the buyer, and the two are
# indistinguishable once the token is signed. That was inert while nobody keyed anything on it.
# It stops being inert the moment the warm-handoff lane forwards the token's market to the
# gateway's merchant-purchasability gate: a non-US buyer whose click was minted without a market
# would be gated against the US fact, which relocates the flowerbeauty false-positive class from
# "no market" to "WRONG market" — strictly worse, because a wrong answer looks like an answer.
#
# So the minters additionally stamp `market_observed: true` on the token payload when, and only
# when, the market came from the CALLER / REQUEST — the buyer side. The warm-handoff sink forwards
# `market` only for an OBSERVED one. A token minted before this existed carries no flag, reads as
# unobserved, and leaves the gate unkeyed for its remaining TTL. UNKEYED IS NOT REFUSED: the
# gateway keeps its previous behaviour for an unkeyable click, which today is to build the warm
# cart (fail-open) — see the runbook's "Market is never defaulted" and arming-order step 9.
#
# A SEED / CATALOG ROW'S `market` IS NOT AN OBSERVATION OF THE BUYER. It is the market the row is
# LISTED in (and `external_product_seeds.market` is NOT NULL, so "the row names a market" was true
# of every row). Worse, several lanes FILTER seeds by a defaulted "US" when the request named
# none (`routes/agent_sdk_fixed` always does; `routes/agent_api` does for a market-less request),
# so a row's "US" was frequently the default itself, laundered through a WHERE clause. Every mint
# site therefore decides through `request_market_observed`, whose first argument is the REQUEST's
# market; a row's market may only be its `listing_market`, which can turn the flag off, never on.
# (Until 2026-09-26 the seed lanes passed the row's market; see
# docs/runbooks/merchant_purchasability.md "Market is never defaulted".)
# ---------------------------------------------------------------------------------------------

TOKEN_MARKET_OBSERVED_KEY = "market_observed"

#: Set (to 1) on every link minted inside our own eval traffic (services/synthetic_call.py), and only
#: there, so every other token is byte-identical to before. Signed with the rest of the token, so
#: nothing a caller sends can set it. A followed /r (and /impression) carrying it writes nothing and
#: builds no warm-handoff cart. It is a top-level key, never in `ctx`, which the click rows copy.
TOKEN_SYNTHETIC_KEY = "syn"


def token_is_synthetic(payload: Dict[str, Any]) -> bool:
    return isinstance(payload, dict) and payload.get(TOKEN_SYNTHETIC_KEY) == 1

# THE ONE NORMALISER now lives in the leaf `utils.market_code` so the fact store, the sweep, the
# ops route and the Reap rail can bind the SAME function without importing this module. It is
# re-exported here unchanged (the same object), so every existing `from
# services.outbound_links_service import iso2_market` keeps working.
from utils.market_code import iso2_market  # noqa: E402,F401  (re-export; identity-asserted)


def market_is_observed(*raws: Any) -> bool:
    """True when at least one of `raws` actually NAMED a market.

    `raws` are the raw BUYER-SIDE sources (the caller's input, the request's market) — e.g.
    ``market_is_observed(body.market)`` for a site whose served value is
    ``candidate.market or body.market or "US"``. A seed / catalog row's `market` is NOT a
    buyer-side source and must never be passed here (see MARKET PROVENANCE above). False means
    the request named no market, whatever market is about to be served.

    This is PROVENANCE, not validity: ``"USA"`` was named by the caller, so it is observed —
    and is then rejected by `iso2_market` at the sink and counted as `none_invalid`. The two
    are separate questions and collapsing them would hide one of them.
    """
    return any(isinstance(raw, str) and raw.strip() for raw in raws)


_NO_LISTING = object()


def request_market_observed(
    request_market: Any, *, listing_market: Any = _NO_LISTING, require_same: bool = False
) -> bool:
    """THE PROVENANCE DECISION every `/r` mint site makes: may this token say `market_observed`?

    `request_market` is the RAW market the buyer's request named (never a served/defaulted
    value, never a row's). It is the only thing that can turn the flag ON.

    `listing_market` is passed by a site whose SERVED market is `<row>.market or <fallback>`: the
    row's raw market. It can only turn the flag OFF — when the row names no market, the served
    market is the fallback default and says nothing about the buyer. `require_same` additionally
    demands the request and the row name the same market (after strip+upper), for a lane whose
    served market is the row's even when the request named another.
    """
    if not market_is_observed(request_market):
        return False
    if listing_market is _NO_LISTING:
        return True
    if not market_is_observed(listing_market):
        return False
    if require_same:
        return str(request_market).strip().upper() == str(listing_market).strip().upper()
    return True


def normalize_scope(scope: str) -> str:
    s = str(scope or "").strip().lower()
    if s not in {"sku", "brand", "category", "role", "default"}:
        raise ValueError("INVALID_SCOPE")
    return s


def normalize_scope_id(scope: str, scope_id: Optional[str]) -> str:
    raw = str(scope_id or "").strip()
    if scope == "default":
        return "*"
    if not raw:
        raise ValueError("MISSING_SCOPE_ID")
    if scope == "brand":
        return raw.lower()
    if scope == "category":
        return raw.lower()
    return raw


def apply_utm(destination_url: str, utm_template: str, tokens: Dict[str, str]) -> str:
    tmpl = utm_template or DEFAULT_UTM_TEMPLATE
    rendered = tmpl
    for k, v in tokens.items():
        rendered = rendered.replace(f"{{{{{k}}}}}", v)
    utm_pairs = dict(parse_qsl(rendered, keep_blank_values=True))

    parsed = urlparse(destination_url)
    existing = dict(parse_qsl(parsed.query, keep_blank_values=True))

    # Do not override explicit existing utm_* if already present.
    for k, v in utm_pairs.items():
        if k in existing:
            continue
        existing[k] = v

    new_query = urlencode(existing, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


# --- T2-1: stable click-id join keys on external redirects -------------------
# The click id minted at redirect-build time must survive to two places:
#   1. the surface_click_events row (carried in the signed token ctx), and
#   2. the merchant's order (carried onto the destination URL).
# For Shopify destinations a cart permalink carries the id as a cart attribute,
# which Shopify persists into the order's note_attributes with zero merchant
# setup (order-side join, closable by T2-2). Non-Shopify destinations get the id
# as a plain query param for click-side attribution only (honest degradation).

# Public: the execution spec has to tell an agent WHICH carrier holds the join key on the URL
# it was handed. `attributes[...]` for a cart, REFERRAL_CLICK_PARAM for a referral — naming
# the wrong one sends the agent looking for a key that is not in the string.
SHOPIFY_CART_CLICK_ATTRIBUTE = "attributes[pivota_click_id]"
_SHOPIFY_CART_CLICK_ATTRIBUTE = SHOPIFY_CART_CLICK_ATTRIBUTE  # back-compat alias
REFERRAL_CLICK_PARAM = "pvt_click_id"

# The recovery key rides ALONGSIDE the click id, never instead of it.
#
# Why both: the click id is the row identity, the recovery key is what that row
# is ABOUT. commerce_interactions already stores both, so an order-side join
# can go order -> click_id -> row -> recovery_key even on destinations where
# only the click id survives. Stamping the key too means the landing collector
# can report it directly, which is one hop shorter and works when the click id
# is lost but the key is not.
SHOPIFY_CART_RECOVERY_ATTRIBUTE = "attributes[pivota_recovery_key]"
REFERRAL_RECOVERY_PARAM = "pvt_rk"


def normalize_shop_host(value: Optional[str]) -> str:
    """Reduce a shop domain / full URL to a bare lowercase host (no scheme/path/port)."""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    raw = raw.split("/", 1)[0]
    raw = raw.split("@")[-1]
    raw = raw.split(":")[0]
    return raw.strip().strip(".")


def extract_shopify_numeric_variant_id(raw: Optional[str]) -> Optional[str]:
    """Return the numeric Shopify variant id for a Shopify variant reference, else None.

    Accepts a bare numeric id or a ``gid://shopify/ProductVariant/<n>`` form. A
    non-numeric SKU string yields None — we never fabricate a variant id for the
    cart permalink.
    """
    s = str(raw or "").strip()
    if not s:
        return None
    match = re.search(r"gid://shopify/ProductVariant/(\d+)", s)
    if match:
        return match.group(1)
    if s.isdigit():
        return s
    return None


def _append_query_fragment(url: str, fragment: str) -> str:
    if not fragment:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{fragment}"


def append_shopify_cart_country(url: str, country: str) -> str:
    """Pin a cart permalink's checkout market: ``country=<CC>`` (see build_shopify_cart_permalink).
    The one spelling every cart lane uses."""
    return _append_query_fragment(url, f"{SHOPIFY_CART_COUNTRY_PARAM}={country.upper()}")


def append_shopify_cart_click_attribute(
    url: str, click_id: str, recovery_key: Optional[str] = None,
) -> str:
    """Append the order-surviving cart attribute(s). Brackets are kept literal
    per Shopify's documented cart-permalink form (``attributes[key]=value``).

    `recovery_key` rides the same mechanism and therefore survives onto the
    order exactly as the click id does — which is what lets an order be
    attributed to the fix that produced it rather than merely to a click.
    """
    cid = str(click_id or "").strip()
    out = url
    if cid:
        out = _append_query_fragment(
            out, f"{_SHOPIFY_CART_CLICK_ATTRIBUTE}={quote(cid, safe='')}")
    rk = str(recovery_key or "").strip()
    if rk:
        out = _append_query_fragment(
            out, f"{SHOPIFY_CART_RECOVERY_ATTRIBUTE}={quote(rk, safe='')}")
    return out


def append_referral_click_param(
    url: str, click_id: str, recovery_key: Optional[str] = None,
) -> str:
    """Append the click id to a non-Shopify destination.

    Two carriers, both appended:
      - ``pvt_click_id`` — Pivota's own click-side attribution param (legacy carrier).
      - ``utm_content``  — WooCommerce 8.5+ core Order Attribution persists standard
        ``utm_*`` landing params onto the order as ``_wc_order_attribution_utm_*``
        meta, which gives referral_only destinations an ORDER-SIDE join after all
        (T2-2c Woo closure polls orders and recovers the click id from that meta).
        Only added when the URL does not already carry a ``utm_content`` (a
        merchant-configured utm_template wins).
    """
    cid = str(click_id or "").strip()
    out = url
    if cid:
        out = _append_query_fragment(
            out, f"{REFERRAL_CLICK_PARAM}={quote(cid, safe='')}")
        if "utm_content=" not in out:
            out = _append_query_fragment(
                out, f"utm_content={quote(cid, safe='')}")
    rk = str(recovery_key or "").strip()
    if rk:
        # NOT in utm_content. That carrier is the click id's order-side join on
        # WooCommerce (core Order Attribution persists utm_* onto the order),
        # and overwriting it would trade a working join for a new one. The key
        # is recoverable order-side anyway via click_id -> interaction row.
        out = _append_query_fragment(
            out, f"{REFERRAL_RECOVERY_PARAM}={quote(rk, safe='')}")
    return out


def shopify_cart_base_url(
    *, shop_domain: Optional[str], variant_id: Optional[str], quantity: int = 1
) -> Optional[str]:
    """Build the Shopify cart-permalink base (no query) when a shop host AND a numeric
    variant id are both known; otherwise None. Never fabricates a variant id."""
    host = normalize_shop_host(shop_domain)
    numeric_variant = extract_shopify_numeric_variant_id(variant_id)
    if not host or not numeric_variant:
        return None
    try:
        qty = max(1, int(quantity or 1))
    except (TypeError, ValueError):
        qty = 1
    return f"https://{host}/cart/{numeric_variant}:{qty}"


@dataclass(frozen=True)
class CartPrefill:
    """Buyer details Shopify's cart permalink can carry into checkout.

    Emitted as ``checkout[email]`` and ``checkout[shipping_address][<field>]`` — Shopify's
    own key names, verified live 2026-09-18 on 36/40 Tier B merchants (the page rendered
    the email, address and zip in its inputs). Optional fields left empty are omitted from
    the URL entirely. See `cart_prefill_refusal` for what is refused and why.

    THE URL THIS PRODUCES CARRIES BUYER PII. Never log it raw; use
    `redact_cart_permalink`. The PII fields are also kept out of ``repr()`` (only `country`
    shows), so an exception message or a debug print of the object cannot leak them.
    """

    email: str = field(repr=False)
    first_name: str = field(repr=False)
    last_name: str = field(repr=False)
    address1: str = field(repr=False)
    city: str = field(repr=False)
    country: str  # ISO 3166-1 alpha-2
    address2: Optional[str] = field(default=None, repr=False)
    province: Optional[str] = field(default=None, repr=False)
    zip: Optional[str] = field(default=None, repr=False)
    phone: Optional[str] = field(default=None, repr=False)  # E.164, e.g. +12025550142


# Emission order follows the link Reap was sent (judydoll), with address2 after address1.
_CART_PREFILL_ADDRESS_FIELDS: Tuple[str, ...] = (
    "first_name", "last_name", "address1", "address2", "city", "province", "zip", "country", "phone",
)
_CART_PREFILL_REQUIRED: Tuple[str, ...] = ("email", "first_name", "last_name", "address1", "city", "country")
CART_PREFILL_MAX_VALUE_LEN = 256
# Deliberately loose: one @, a dot in the domain, no whitespace. Shopify validates the
# address properly on its own page; this only refuses values that are obviously not one.
_PLAUSIBLE_EMAIL = re.compile(r"^[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+$")
_E164_PHONE = re.compile(r"^\+[1-9][0-9]{6,14}$")
# Every C0 control, DEL and every C1 control, not only CR/LF/NUL: a value is a form field, and
# no form field a buyer can type contains a control character. CR/LF are the header-injection
# shape. Bidi overrides/isolates and LRM/RLM are refused too: they make a rendered name or
# address read differently from its bytes (the "Trojan Source" class).
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def cart_prefill_refusal(buyer: Any) -> Optional[str]:
    """Why `buyer` cannot be put on a cart permalink, or None when it can.

    Refused: a missing required field, an implausible email (``a@b``), a country that is not
    exactly two ASCII letters (``USA``), a phone that is not E.164, any C0/C1 control character
    (``"1 Main\\r\\nX-Evil: 1"``) or bidi override/isolate/mark, and any value over 256
    characters. Non-ASCII text is
    accepted (``"Chiyoda-ku 千代田区"``) — it is percent-encoded as UTF-8, not refused.
    """
    if not isinstance(buyer, CartPrefill):
        return "not_a_cart_prefill"
    for name in ("email",) + _CART_PREFILL_ADDRESS_FIELDS:
        value = getattr(buyer, name)
        if value is None:
            continue
        if not isinstance(value, str):
            return f"{name}_not_a_string"
        if _CONTROL_CHARS.search(value):
            return f"{name}_control_character"
        if len(value) > CART_PREFILL_MAX_VALUE_LEN:
            return f"{name}_too_long"
    for name in _CART_PREFILL_REQUIRED:
        if not str(getattr(buyer, name) or "").strip():
            return f"{name}_missing"
    if not _PLAUSIBLE_EMAIL.match(buyer.email.strip()):
        return "email_implausible"
    if not re.fullmatch(r"[A-Za-z]{2}", buyer.country.strip()):
        return "country_not_iso2"
    phone = str(buyer.phone or "").strip()
    if phone and not _E164_PHONE.match(phone):
        return "phone_not_e164"
    return None


def _cart_prefill_query(buyer: CartPrefill) -> str:
    """The ``checkout[...]`` query fragment. Keys keep literal brackets (the documented
    permalink form, as `append_shopify_cart_click_attribute` does); values are percent-encoded
    UTF-8 with nothing left safe, so no value can introduce ``&``, ``=`` or ``#``."""
    pairs = [("checkout[email]", buyer.email.strip())]
    for name in _CART_PREFILL_ADDRESS_FIELDS:
        value = str(getattr(buyer, name) or "").strip()
        if name == "country":
            value = value.upper()
        if value:
            pairs.append((f"checkout[shipping_address][{name}]", value))
    return "&".join(f"{key}={quote(value, safe='')}" for key, value in pairs)


def build_shopify_cart_permalink(
    *,
    shop_domain: Optional[str],
    variant_id: Optional[str],
    click_id: str,
    quantity: int = 1,
    buyer: Optional[CartPrefill] = None,
    country: Optional[str] = None,
) -> Optional[str]:
    """Full Shopify cart permalink carrying the pivota click id as an order-surviving
    attribute, or None when a cart permalink cannot be built (missing host /
    non-numeric variant id).

    With `country` (ISO-2), the link carries ``country=<CC>``, which PINS the checkout's market:
    verified live 2026-09-18 from a JP egress, judydoll's link landed on an ``en-jp`` checkout
    with buyer countryCode JP, and the same link plus ``&country=US`` on ``en-us`` / US. A
    country that is not two ASCII letters makes the call return None.

    With `buyer`, the link also prefills the checkout's email and shipping address (human
    handoff only; the Reap path passes none). A buyer that `cart_prefill_refusal` refuses makes
    the whole call return None — never a link without the prefill the caller asked for.

    Without `buyer` and `country` the output is byte-identical to what it was before either
    existed (pinned by tests).
    """
    base = shopify_cart_base_url(shop_domain=shop_domain, variant_id=variant_id, quantity=quantity)
    if not base:
        return None
    if buyer is not None and cart_prefill_refusal(buyer) is not None:
        return None
    if country is not None and not (isinstance(country, str) and re.fullmatch(r"[A-Za-z]{2}", country)):
        return None
    url = append_shopify_cart_click_attribute(base, click_id)
    if country is not None:
        url = append_shopify_cart_country(url, country)
    if buyer is not None:
        url = _append_query_fragment(url, _cart_prefill_query(buyer))
    return url


# WooCommerce checkout link (WooCommerce >= 10.0, woocommerce/woocommerce#58140):
#   https://<store>/checkout-link/?products=<id>:<qty>&...
# The store empties the visitor's cart, adds the product, and redirects to its checkout page,
# passing every other query parameter through (CheckoutLink.php: "Preserve the query string--pass
# it to the checkout page", minus products/coupon/checkout-link/session). So the utm_* below land
# on /checkout, where WooCommerce core Order Attribution (8.5+) records them on the order as
# `_wc_order_attribution_utm_*` meta: `utm_content` carries OUR click id, the order-side join that
# services/woocommerce_conversion_poller.extract_click_id_from_wc_order already reads.
WOO_CHECKOUT_LINK_PATH = "/checkout-link/"
WOO_CHECKOUT_LINK_UTM_SOURCE = "pivota"
WOO_CHECKOUT_LINK_UTM_MEDIUM = "agent"
WOO_CHECKOUT_LINK_MAX_QUANTITY = 99
# A WooCommerce post id: a positive integer, ASCII digits only (str.isdigit would accept "١٢").
_WOO_PRODUCT_ID = re.compile(r"[1-9][0-9]{0,19}")
# The shape new_click_id() mints. It must match the poller's _CLICK_ID_RE, or an order this link
# produced could never be joined back to its click (pinned by a test against the real poller).
_WOO_CLICK_ID = re.compile(r"clk_[A-Za-z0-9_-]{6,64}")
# A DNS name with a letter TLD: no IP literal, no `localhost`, nothing `normalize_shop_host` could
# have cut down from a URL with userinfo or a path into a different host.
_WOO_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def build_woo_checkout_link(
    *,
    shop_domain: Optional[str],
    product_id: Optional[str],
    click_id: Optional[str],
    quantity: int = 1,
) -> Optional[str]:
    """A WooCommerce checkout link for one product, carrying our click id; None when one cannot
    be built.

    `product_id` is the id WooCommerce adds to the cart: a simple product's id, or the concrete
    VARIATION id of a variable product. A variable parent, or a variation with an "Any" attribute,
    does not reach checkout (since 11.3 the store redirects to the product page to choose options),
    so the caller must pass a variation it has proven; this function cannot tell the two apart.

    Refused (None), never repaired: a shop domain that is not a bare DNS name (a scheme, path,
    port, userinfo, IP literal or `localhost` is refused, not stripped); a product id that is not a positive ASCII integer; a
    quantity that is not an int in 1..99 (bool refused; the same range the A2A ledger stores); a
    click id that is not our minted ``clk_...`` shape, because without it the order cannot be
    attributed. Unlike the Shopify permalink, a bad quantity is not clamped to 1: a purchase link
    must buy what was asked or nothing.

    Limits the caller owns: the link assumes WordPress pretty permalinks and WooCommerce at the
    host root (a subdirectory install serves `/checkout-link/` under its own path); a store below
    WooCommerce 10.0 has no checkout-link route. Prove both before handing the link to a buyer.
    The link carries no buyer data.
    """
    raw_host = shop_domain.strip().lower() if isinstance(shop_domain, str) else ""
    host = normalize_shop_host(raw_host)
    # The bare host only: a scheme, path, port or userinfo is refused, not stripped, because a
    # path may be a subdirectory install whose checkout-link lives under it.
    if not host or host != raw_host.rstrip(".") or not _WOO_HOST.fullmatch(host):
        return None
    pid = product_id.strip() if isinstance(product_id, str) else ""
    if not _WOO_PRODUCT_ID.fullmatch(pid):
        return None
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        return None
    if not 1 <= quantity <= WOO_CHECKOUT_LINK_MAX_QUANTITY:
        return None
    cid = click_id.strip() if isinstance(click_id, str) else ""
    if not _WOO_CLICK_ID.fullmatch(cid):
        return None
    query = (
        f"products={pid}:{quantity}"
        f"&utm_source={WOO_CHECKOUT_LINK_UTM_SOURCE}"
        f"&utm_medium={WOO_CHECKOUT_LINK_UTM_MEDIUM}"
        f"&utm_content={cid}"
    )
    return f"https://{host}{WOO_CHECKOUT_LINK_PATH}?{query}"


# Query values a redacted cart/checkout URL may keep. Everything else is replaced: a hop in
# Shopify's redirect chain carries more than `checkout[...]` — the shop.app hop's
# `shop_pay_token` is a JWT whose payload embeds the whole landing URL, email and address
# included (seen live 2026-09-18 on pourri.com), and `return_to` names the checkout token.
# The market pin on a cart permalink. Not PII (a country code), and the one thing an operator
# needs to see to debug a checkout that landed in the wrong market — so it stays visible.
SHOPIFY_CART_COUNTRY_PARAM = "country"
# Each kept key also has a shape its VALUE must have, or the value is redacted anyway: a
# second `attributes[pivota_click_id]=a@b.com` must not ride through on the key's name.
_REDACTION_KEEP_VALUES = {
    SHOPIFY_CART_CLICK_ATTRIBUTE: re.compile(r"[A-Za-z0-9_.\-]{1,128}"),
    SHOPIFY_CART_RECOVERY_ATTRIBUTE: re.compile(r"[A-Za-z0-9_.\-]{1,128}"),
    SHOPIFY_CART_COUNTRY_PARAM: re.compile(r"[A-Za-z]{2}"),
}
_REDACTION_KEEP_KEYS = frozenset(_REDACTION_KEEP_VALUES)
_REDACTION_SAFE_KEY = re.compile(r"[A-Za-z0-9_.\-\[\]%]{1,128}")
REDACTED = "REDACTED"


def redact_query_string(query: Any) -> str:
    """A query string safe to log: the click id, recovery key and `country` survive (when
    their values have the expected shape); every other value becomes ``REDACTED``.

    Splits on ``;`` as well as ``&`` — a server that treats ``;`` as a separator would read
    ``clk;checkout[email]=a@b.com`` as two parameters, so the redactor must too. A key that
    does not look like a parameter name is itself redacted (keys can carry data).
    """
    parts = []
    for piece in re.split(r"[&;]", str(query or "")):
        if not piece:
            continue
        raw_key, sep, raw_value = piece.partition("=")
        if not _REDACTION_SAFE_KEY.fullmatch(raw_key):
            parts.append(REDACTED)
            continue
        key = unquote_plus(raw_key)
        shape = _REDACTION_KEEP_VALUES.get(key)
        if shape is not None and sep and shape.fullmatch(raw_value):
            parts.append(piece)
        else:
            parts.append(f"{raw_key}={REDACTED}" if sep else REDACTED)
    return "&".join(parts)


def redact_cart_permalink(url: Any) -> str:
    """A cart permalink (or any hop of its redirect chain) safe to log.

    Keeps scheme, host, path and the click-id / recovery-key / `country` parameters. Every
    other query value — every ``checkout[...]`` value first among them, whether its brackets
    are literal or percent-encoded (``checkout%5Bemail%5D``, as Shopify re-emits them on the
    next hop) — becomes ``REDACTED`` (see `redact_query_string`). Keys are kept so the shape
    stays readable. Userinfo, path ``;params`` and the fragment are dropped. Something that does
    not parse as a URL is redacted whole.
    """
    raw = str(url or "")
    try:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return REDACTED
    if not parsed.scheme or not host:
        return REDACTED if raw else ""
    netloc = f"{host}:{port}" if port else host
    return urlunparse((parsed.scheme, netloc, parsed.path, "", redact_query_string(parsed.query), ""))


def url_domain(url: str) -> str:
    try:
        return urlparse(url).hostname or ""
    except Exception:
        return ""


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def make_redirect_token(payload: Dict[str, Any], ttl_seconds: int = 7 * 24 * 3600) -> str:
    now = _now_ts()
    payload = _with_seller_ctx(payload)
    body = {
        "v": 0,
        "t": "redirect",
        **payload,
        **({TOKEN_SYNTHETIC_KEY: 1} if is_synthetic_call() else {}),
        "iat": now,
        "exp": now + int(ttl_seconds),
    }
    payload_b64 = _b64url_encode(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = hmac.new(_signing_secret().encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = _b64url_encode(sig)
    return f"{payload_b64}.{sig_b64}"


def _with_seller_ctx(payload: Dict[str, Any]) -> Dict[str, Any]:
    """ADR-033 P4: a NEW link carries its seller, so `/r` can find it even when the destination is an affiliate
    tracking host. A ctx that names no seller domain gets the destination's registrable domain (never an
    affiliate host's); the merchant id and the brand ride in the ctx where the minter knows them (`merchant_id`,
    `seller_brand`). The payload is returned untouched with SELLER_EXCLUSION and SELLER_LINK_FIELDS both off.
    Old tokens keep working: `/r` falls back to the merchant id, seller_ref and the destination host."""
    from services.seller_admission.exclusion_check import TOKEN_SELLER_DOMAIN_KEY, token_seller_ctx

    ctx = payload.get("ctx")
    if not isinstance(ctx, dict) or ctx.get(TOKEN_SELLER_DOMAIN_KEY):
        return payload
    extra = token_seller_ctx(destination_url=str(payload.get("dest") or "") or None)
    if not extra.get(TOKEN_SELLER_DOMAIN_KEY):
        return payload
    return {**payload, "ctx": {**ctx, TOKEN_SELLER_DOMAIN_KEY: extra[TOKEN_SELLER_DOMAIN_KEY]}}


def parse_redirect_token_verified(token: str) -> tuple[Dict[str, Any], bool]:
    """
    Verify signature/shape and return ``(payload, is_expired)`` WITHOUT raising on expiry.

    Attributed-redirect lane D3: /r links are embedded in agent-platform product feeds that
    outlive the token TTL in caches. An EXPIRED-but-VALIDLY-SIGNED token must still resolve to
    its destination (the /r route degrades to a plain 302 without click logging) rather than
    dead-ending a cached feed link on an error page. Signature/shape failures still raise.
    """
    if not token or "." not in token:
        raise ValueError("INVALID_TOKEN")
    payload_b64, sig_b64 = token.split(".", 1)
    expected = hmac.new(_signing_secret().encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    if not hmac.compare_digest(_b64url_encode(expected), sig_b64):
        raise ValueError("INVALID_SIGNATURE")
    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("INVALID_TOKEN")
    if payload.get("t") not in (None, "redirect"):
        raise ValueError("INVALID_TOKEN")
    exp = int(payload.get("exp") or 0)
    is_expired = bool(exp and _now_ts() > exp)
    return payload, is_expired


def parse_and_verify_redirect_token(token: str) -> Dict[str, Any]:
    payload, is_expired = parse_redirect_token_verified(token)
    if is_expired:
        raise ValueError("TOKEN_EXPIRED")
    return payload


def make_report_token(payload: Dict[str, Any], ttl_seconds: int = 30 * 24 * 3600) -> str:
    now = _now_ts()
    body = {
        "v": 0,
        "t": "report",
        **payload,
        "iat": now,
        "exp": now + int(ttl_seconds),
    }
    payload_b64 = _b64url_encode(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    sig = hmac.new(_reports_signing_secret().encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = _b64url_encode(sig)
    return f"{payload_b64}.{sig_b64}"


def parse_and_verify_report_token(token: str) -> Dict[str, Any]:
    if not token or "." not in token:
        raise ValueError("INVALID_TOKEN")
    payload_b64, sig_b64 = token.split(".", 1)
    expected = hmac.new(_reports_signing_secret().encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    if not hmac.compare_digest(_b64url_encode(expected), sig_b64):
        raise ValueError("INVALID_SIGNATURE")
    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("t") != "report":
        raise ValueError("INVALID_TOKEN")
    exp = int(payload.get("exp") or 0)
    if exp and _now_ts() > exp:
        raise ValueError("TOKEN_EXPIRED")
    return payload


@dataclass(frozen=True)
class ResolvedLink:
    destination_url: str
    redirect_url: str
    purchase_enabled: bool
    purchase_enabled_override: Optional[bool]
    rule_id: Optional[str]
    disclosure_text: str
    partner_type: str


async def _select_best_rule(
    *,
    market: str,
    tool: str,
    scope: str,
    scope_id: str,
) -> Optional[Dict[str, Any]]:
    # Use a DB-side "now" to avoid tz-aware/naive mismatches across deployments where
    # outbound_link_rules.start_at/end_at may have been created as TIMESTAMP or TIMESTAMPTZ.
    now = func.now()
    # Allow tool="*" fallback.
    stmt = (
        select(outbound_link_rules)
        .where(
            and_(
                outbound_link_rules.c.market == market,
                outbound_link_rules.c.status == "published",
                outbound_link_rules.c.scope == scope,
                outbound_link_rules.c.scope_id == scope_id,
                or_(outbound_link_rules.c.tool == tool, outbound_link_rules.c.tool == "*"),
                or_(outbound_link_rules.c.start_at.is_(None), outbound_link_rules.c.start_at <= now),
                or_(outbound_link_rules.c.end_at.is_(None), outbound_link_rules.c.end_at >= now),
            )
        )
        .order_by(
            # Prefer exact tool match over "*"
            desc(outbound_link_rules.c.tool == tool),
            desc(outbound_link_rules.c.priority),
            desc(outbound_link_rules.c.published_at.isnot(None)),
        )
        .limit(1)
    )
    row = await database.fetch_one(stmt)
    return dict(row) if row else None


def _domain_matches(dest_domain: str, allowed_domain: str) -> bool:
    d = str(dest_domain or "").strip().lower().lstrip(".")
    a = str(allowed_domain or "").strip().lower().lstrip(".")
    if not d or not a:
        return False
    return d == a or d.endswith(f".{a}")


def _normalize_allowed_domains(rows: Any) -> list[str]:
    allowed = [str(dict(r).get("domain") or "").strip().lower() for r in (rows or [])]
    return [d for d in allowed if d]


def is_destination_domain_allowed(*, destination_url: str, allowed_domains: Optional[List[str]]) -> bool:
    """
    Evaluate destination domain against a preloaded allowlist.

    Backward-compatible behavior:
    - Empty/None allowlist => allow all valid domains.
    """
    dest_domain = url_domain(destination_url).strip().lower()
    if not dest_domain:
        return False
    normalized = [str(d or "").strip().lower() for d in (allowed_domains or []) if str(d or "").strip()]
    if not normalized:
        return True
    return any(_domain_matches(dest_domain, a) for a in normalized)


def is_domain_allowed_for_market_domains(*, destination_url: str, allowed_domains: Optional[list[str]]) -> bool:
    # Backward-compatible wrapper.
    return is_destination_domain_allowed(
        destination_url=destination_url,
        allowed_domains=[str(d) for d in (allowed_domains or [])],
    )


def _normalize_market_key(market: str) -> str:
    # The serving market's own rule (normalize_market): ASCII-first, so a look-alike ('ſg') no longer keys SG's
    # allowlist the way upcasing first did; absent still keys US. One rule, one default, not a second copy.
    return normalize_market(market)


async def _fetch_allowed_domains_for_market(cache_market: str) -> List[str]:
    """
    Return active allowlist domains for a market.

    Backward-compatible behavior:
    - Missing allowlist table => return [] (interpreted as allow-all by callers).
    """
    try:
        rows = await database.fetch_all(
            select(outbound_link_allowed_domains.c.domain)
            .where(
                and_(
                    outbound_link_allowed_domains.c.market == cache_market,
                    outbound_link_allowed_domains.c.status == "active",
                )
            )
            .order_by(outbound_link_allowed_domains.c.domain.asc())
        )
    except Exception as exc:
        msg = str(exc)
        if "outbound_link_allowed_domains" in msg and ("does not exist" in msg or "UndefinedTable" in msg):
            return []
        raise
    return _normalize_allowed_domains(rows)


async def get_allowed_domains_for_market(*, market: str) -> List[str]:
    now_ms = int(time.time() * 1000)
    cache_market = _normalize_market_key(market)
    cached = _ALLOWED_DOMAIN_CACHE.get(cache_market)
    if cached and cached[0] > now_ms:
        return list(cached[1])

    inflight = _ALLOWED_DOMAIN_INFLIGHT.get(cache_market)
    if inflight is not None:
        return list(await inflight)

    async def _load() -> List[str]:
        domains = await _fetch_allowed_domains_for_market(cache_market)
        _ALLOWED_DOMAIN_CACHE[cache_market] = (
            int(time.time() * 1000) + ALLOWED_DOMAIN_CACHE_TTL_MS,
            list(domains),
        )
        return list(domains)

    task = asyncio.create_task(_load())
    _ALLOWED_DOMAIN_INFLIGHT[cache_market] = task
    try:
        return list(await task)
    finally:
        if _ALLOWED_DOMAIN_INFLIGHT.get(cache_market) is task:
            _ALLOWED_DOMAIN_INFLIGHT.pop(cache_market, None)


async def get_active_allowed_domains_for_market(*, market: str) -> list[str]:
    # Backward-compatible wrapper.
    return list(await get_allowed_domains_for_market(market=market))


#: Why a destination is not allowed for a market the allowlist cannot key: one the market registry does not list.
ALLOWLIST_MARKET_UNKNOWN_REASON = "allowlist_market_unknown"


def allowlist_market_refusal(market: Any) -> Optional[str]:
    """Why no destination may be allowed for `market`, or None when the allowlist can key it.

    An empty allowlist allows every domain (backward compatible, for a market with no rows yet). That reading is
    only safe for a market the registry lists: a look-alike ('ſg', kept as sent by _normalize_market_key), a
    three-letter code or a code no registry entry names keys its OWN empty allowlist, so it allowed every domain
    (the employee seed preview answered `domain_allowed: true` under 'ſg'). Absent and blank still key US."""
    from services import market_registry

    key = _normalize_market_key(market)
    return None if market_registry.market_or_none(key) is not None else ALLOWLIST_MARKET_UNKNOWN_REASON


async def _is_domain_allowed(*, market: str, destination_url: str) -> bool:
    """
    Backward compatible:
    - If allowlist is empty for this market, allow everything.
    - If allowlist has at least 1 active entry, enforce it.
    - A market the registry does not list allows nothing (allowlist_market_refusal); absent reads as US.
    """
    dest_domain = url_domain(destination_url).strip().lower()
    if not dest_domain:
        return False
    if allowlist_market_refusal(market) is not None:
        return False

    allowed = await get_allowed_domains_for_market(market=market)
    return is_destination_domain_allowed(
        destination_url=destination_url,
        allowed_domains=allowed,
    )


async def resolve_outbound_link(input: Dict[str, Any], request_base_url: str) -> ResolvedLink:
    market = normalize_market(input.get("market"))
    tool = normalize_tool(input.get("tool"))
    candidates = input.get("candidates") or {}
    context = input.get("context") or {}

    # Normalize candidate identifiers for matching.
    sku_id = str(candidates.get("skuId") or candidates.get("sku_id") or "").strip() or None
    brand = str(candidates.get("brand") or "").strip() or None
    category = str(candidates.get("category") or "").strip() or None
    role_id = str(candidates.get("roleId") or candidates.get("role_id") or "").strip() or None

    # Search scopes in priority order.
    scopes: Tuple[Tuple[str, Optional[str]], ...] = (
        ("sku", sku_id),
        ("brand", brand.lower() if brand else None),
        ("category", category.lower() if category else None),
        ("role", role_id),
        ("default", "*"),
    )

    matched: Optional[Dict[str, Any]] = None
    matched_scope: Optional[str] = None
    matched_scope_id: Optional[str] = None
    for scope, sid in scopes:
        if scope != "default" and not sid:
            continue
        try:
            sid_norm = normalize_scope_id(scope, sid)
        except Exception:
            continue
        rule = await _select_best_rule(market=market, tool=tool, scope=scope, scope_id=sid_norm)
        if rule:
            matched = rule
            matched_scope = scope
            matched_scope_id = sid_norm
            break

    if not matched:
        raise ValueError("NO_MATCH")

    dest = str(matched.get("destination_url") or "").strip()
    if not dest.startswith("http://") and not dest.startswith("https://"):
        raise ValueError("INVALID_DESTINATION_URL")

    purchase_override = matched.get("purchase_enabled_override", None)
    purchase_enabled = bool(purchase_override) if purchase_override is not None else True

    disclosure_text = str(matched.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT)
    partner_type = str(matched.get("partner_type") or "unknown")
    utm_template = str(matched.get("utm_template") or DEFAULT_UTM_TEMPLATE)

    tokens = {
        "tool": tool,
        "market": market,
        **({ "scope": matched_scope } if matched_scope else {}),
        **({ "scope_id": matched_scope_id } if matched_scope_id else {}),
        **({ "rule_id": str(matched.get("id")) } if matched.get("id") else {}),
    }
    attribution = materialize_attribution_context(
        {
            **context,
            **candidates,
        },
        default_surface=str(context.get("surface") or tool or ""),
        merchant_id=str(context.get("merchantId") or context.get("merchant_id") or "").strip() or None,
    )
    dest_with_utm = apply_utm(dest, utm_template, tokens)
    dest_with_tracking = apply_pvt_params(dest_with_utm, attribution)

    # A rule filed under a market key the registry does not list allows no destination (POST /api/links/resolve
    # answers matched:false with this reason); a listed market's allowlist is enforced as before.
    if allowlist_market_refusal(market) is not None:
        raise ValueError(ALLOWLIST_MARKET_UNKNOWN_REASON)
    if not await _is_domain_allowed(market=market, destination_url=dest_with_tracking):
        raise ValueError("DOMAIN_NOT_ALLOWED")

    # ADR-033 P4 (S6 "the rule-based outbound link resolver"): no link for an excluded seller (POST /api/links/resolve
    # answers matched:false with this reason). Nothing is read with SELLER_EXCLUSION off; unreadable serves (counted).
    from services.seller_admission import exclusion_check as _sx

    _seller_merchant = str(context.get("merchantId") or context.get("merchant_id") or "").strip() or None
    if any(await _sx.excluded_flags(
        [_sx.SellerRef(domain=dest, brand=brand), _sx.SellerRef(merchant_id=_seller_merchant, brand=brand)],
        surface="outbound_link_rule",
    )):
        raise ValueError("SELLER_EXCLUDED")

    token_payload = {
        "market": market,
        "tool": tool,
        # Stamped ONLY when the CALLER named the market — a `normalize_market` default is a
        # placeholder and must not be forwarded to the purchasability gate. See the MARKET
        # PROVENANCE note above `iso2_market`. Absent, never `false`, so the mint is
        # byte-identical for a defaulted market.
        **(
            {TOKEN_MARKET_OBSERVED_KEY: True}
            if request_market_observed(input.get("market"))
            else {}
        ),
        "ruleId": matched.get("id"),
        "dest": dest_with_tracking,
        "ctx": {
            **({ "jobId": str(context.get("jobId")) } if context.get("jobId") else {}),
            **({ "sessionId": str(context.get("sessionId")) } if context.get("sessionId") else {}),
            **({ "merchantId": str(context.get("merchantId") or context.get("merchant_id")) } if (context.get("merchantId") or context.get("merchant_id")) else {}),
            **({ "skuId": sku_id } if sku_id else {}),
            **({ "brand": brand } if brand else {}),
            **({ "category": category } if category else {}),
            **({ "area": str(context.get("area")) } if context.get("area") else {}),
            **({ "kind": str(context.get("kind")) } if context.get("kind") else {}),
            **({ "scope": matched_scope } if matched_scope else {}),
            **({ PVT_SURFACE: attribution.get(PVT_SURFACE) } if attribution.get(PVT_SURFACE) else {}),
            **({ PVT_CLICK_ID: attribution.get(PVT_CLICK_ID) } if attribution.get(PVT_CLICK_ID) else {}),
            **({ PVT_PRODUCT_ID: attribution.get(PVT_PRODUCT_ID) } if attribution.get(PVT_PRODUCT_ID) else {}),
            **({ PVT_VARIANT_ID: attribution.get(PVT_VARIANT_ID) } if attribution.get(PVT_VARIANT_ID) else {}),
            **({ PVT_PROMPT_CLUSTER: attribution.get(PVT_PROMPT_CLUSTER) } if attribution.get(PVT_PROMPT_CLUSTER) else {}),
            **({ "source_channel": attribution.get("source_channel") } if attribution.get("source_channel") else {}),
            **({ "source_family": attribution.get("source_family") } if attribution.get("source_family") else {}),
            **({ "query_source": attribution.get("query_source") } if attribution.get("query_source") else {}),
            **({ "agent_id": attribution.get("agent_id") } if attribution.get("agent_id") else {}),
            **({ "protocol_name": attribution.get("protocol_name") } if attribution.get("protocol_name") else {}),
            **({ "commerce_surface": attribution.get("commerce_surface") } if attribution.get("commerce_surface") else {}),
            **({ "llm_provider": attribution.get("llm_provider") } if attribution.get("llm_provider") else {}),
            **({ "llm_model": attribution.get("llm_model") } if attribution.get("llm_model") else {}),
            **({ "caller_id": attribution.get("caller_id") } if attribution.get("caller_id") else {}),
        },
    }

    token = make_redirect_token(token_payload)
    base = str(request_base_url or "").rstrip("/")
    redirect_url = f"{base}/r?token={token}"

    return ResolvedLink(
        destination_url=dest_with_tracking,
        redirect_url=redirect_url,
        purchase_enabled=purchase_enabled,
        purchase_enabled_override=purchase_override,
        rule_id=matched.get("id"),
        disclosure_text=disclosure_text,
        partner_type=partner_type,
    )


# O-08: a click or impression row that fails to write used to vanish (`except: pass`), so "0 clicks"
# could not be told from "every write failed". Each failure is now logged through the "pivota"
# logger (the one prod keeps) as `outbound_click_write_failed`, counted per process here, and on
# the Prometheus counter outbound_click_write_failed_total. The redirect still answers. The log
# carries the exception TYPE only: a database error message can echo the row, and the row holds
# the buyer's IP and user agent.
_CLICK_WRITE_FAILURES: Dict[str, int] = {}


def click_write_failure_counts() -> Dict[str, int]:
    """Failures since process start, keyed '<table>:<event_type>'."""
    return dict(_CLICK_WRITE_FAILURES)


def note_click_write_failure(table: str, event_type: str, exc: BaseException) -> None:
    key = f"{table}:{event_type or 'unknown'}"
    _CLICK_WRITE_FAILURES[key] = _CLICK_WRITE_FAILURES.get(key, 0) + 1
    try:
        from observability.reliability_metrics import record_outbound_click_write_failed

        record_outbound_click_write_failed(table=table, event_type=event_type or "unknown")
    except Exception:  # noqa: BLE001 — accounting must never break the redirect
        pass
    try:
        from utils.logger import logger as operator_logger

        operator_logger.warning(
            "outbound_click_write_failed table=%s event_type=%s error_type=%s process_total=%d",
            table, event_type or "unknown", type(exc).__name__, _CLICK_WRITE_FAILURES[key],
        )
    except Exception:  # noqa: BLE001
        pass


def _stamped_click_context(ctx: Dict[str, Any], token_payload: Dict[str, Any]) -> Dict[str, Any]:
    """O-07: the click row's context, stamped when the click is test traffic (services.test_traffic).
    A real click, or TEST_TRAFFIC_STAMP_ENABLED off: unchanged except that stamp keys a token's ctx
    carried are dropped."""
    from services import test_traffic

    test_traffic.strip_caller_markers(ctx)
    merchant_id = (
        token_payload.get("merchantId")
        or token_payload.get("merchant_id")
        or ctx.get("merchantId")
        or ctx.get("merchant_id")
    )
    reasons = test_traffic.classify_test_traffic(
        merchant_ids=[merchant_id],
        synthetic_link=token_is_synthetic(token_payload),
    )
    return test_traffic.stamp(ctx, reasons)


async def log_outbound_event(*, token_payload: Dict[str, Any], request_meta: Dict[str, Any], event_type: str) -> None:
    """
    Best-effort outbound telemetry.

    We store `eventType` under the JSONB `context` field to avoid schema changes and keep
    existing `area`/`kind` semantics (UI surface classification).
    """
    ctx = token_payload.get("ctx") if isinstance(token_payload.get("ctx"), dict) else {}
    ctx2 = dict(ctx or {})
    if event_type and not ctx2.get("eventType"):
        ctx2["eventType"] = str(event_type)

    dest = str(token_payload.get("dest") or "")
    row = {
        "market": str(token_payload.get("market") or ""),
        "tool": str(token_payload.get("tool") or ""),
        "rule_id": str(token_payload.get("ruleId") or "") or None,
        "job_id": str(ctx2.get("jobId") or "") or None,
        "session_id": str(ctx2.get("sessionId") or "") or None,
        "sku_id": str(ctx2.get("skuId") or "") or None,
        "brand": str(ctx2.get("brand") or "") or None,
        "category": str(ctx2.get("category") or "") or None,
        "area": str(ctx2.get("area") or "") or None,
        "kind": str(ctx2.get("kind") or "") or None,
        "dest_domain": url_domain(dest) or None,
        "destination_url": dest or None,
        "context": _stamped_click_context(ctx2, token_payload) or None,
        "user_agent": request_meta.get("user_agent"),
        "ip": request_meta.get("ip"),
    }
    try:
        await database.execute(outbound_click_events.insert(), row)
    except Exception as exc:
        # Best-effort: never break redirect or callers — but never silently (O-08).
        note_click_write_failure("outbound_click_events", event_type, exc)
    try:
        await record_surface_event(
            token_payload={
                **token_payload,
                "dest_domain": url_domain(dest) or None,
            },
            request_meta=request_meta,
            event_type=event_type,
        )
    except Exception as exc:
        note_click_write_failure("surface_click_events", event_type, exc)
        return


async def log_outbound_click(*, token_payload: Dict[str, Any], request_meta: Dict[str, Any]) -> None:
    await log_outbound_event(token_payload=token_payload, request_meta=request_meta, event_type="click")
