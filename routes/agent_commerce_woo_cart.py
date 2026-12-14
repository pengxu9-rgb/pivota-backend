"""The A2A rail's WooCommerce cart item: OUR catalog row plus a stored WooCommerce checkout-link proof.

WHY A SEPARATE LOADER. `routes.agent_commerce_reap._load_cart_link_item` returns a SHOPIFY variant, and
four Reap-lane callers read it as one (a `shopify:<variant>` key, a stored `/cart/<variant>:<qty>` line).
A WooCommerce product id must never reach them, so the WooCommerce item is loaded here, and only the A2A
create path (`routes.agent_commerce_purchases._open_a2a_purchase`) calls this, and only for a host
`is_woo_merchant` names. The Reap lane and the shared loader are unchanged.

DARK BY DEFAULT, TWO SWITCHES. `A2A_WOO_CHECKOUT_LINK_ENABLED` (off) and `A2A_WOO_MERCHANTS` (a list of
merchant domains, folded like every merchant key on this rail). Off, or a host not listed: `is_woo_merchant`
is False with nothing read, and the create path is exactly the Shopify path it was. The router's own
merchant list (`A2A_RAIL_MERCHANTS`) still decides whether the A2A rail takes the merchant at all.

WHAT THE LOAD PROVES, IN ORDER (every refusal is a `PurchaseRefused` with an existing reason code):
  1. The market currency is one where every minor-unit converter here agrees with ISO 4217
     (`utils.money.AGREED_MINOR_EXPONENTS`): the proof's price and our offer are compared in minor units.
  2. OUR catalog row for this product on this store: a MIRRORED external seed (the only rows a store we do
     not integrate has), not suppressed, its active seed on this storefront, and its seller re-derived by
     the mirror rule (`_mirror_seller_ref`), exactly as the Shopify mirror branch requires.
  3. Exactly ONE stored proof that is usable now: verdict ELIGIBLE, a WooCommerce product id, a simple
     product or a variation, a card gateway seen, the market's currency, a price above zero, the same
     storefront, checked within `PROOF_MAX_AGE` (and not in the future). A named `variant_key` picks the
     proof of that sku; with none, two usable proofs are a choice nobody made (`row_variant_ambiguous`).
     A VARIATION IS BOUGHT ONLY WHEN THE BUYER CHOSE IT (review of 60a144686, F1; the Shopify lane's
     sole-variant rule): its proof must be on a real sku that the buyer named (`variant_key`) or whose
     store id the buyer selected (`selected_product_id`, the request's `variant_id`), and never on the
     product's `::canonical` placeholder, whose offer is a product-level price nobody vouched for on one
     variation. A SIMPLE product is the only thing its page sells, so it needs no selection.
     ONE PRODUCT, ONE TYPE (review of 3d7a6014, L1): when the product's fresh ELIGIBLE proofs (any sku,
     before any selection) disagree on `product_type` -- a simple proof and a variation proof -- the store
     changed the product under us and nothing is bought (`row_variant_ambiguous`), whatever was selected.
  4. The proof's sku is a live catalog sku, and OUR offers on it (this seller, the market's currency, the
     seed-currency rule) all carry ONE price, equal to the price the store's Store API showed. A store
     price we have not seen is not a price we vouch for.

WHAT IT DOES NOT PROVE: shipping to the buyer's address, guest checkout, the checkout page's own next
redirect, or a price change since `checked_at`. What a later price change can cost is bounded by the A2A
rail's ceiling (`rail_router.amount_ok` and the card cap minted at payment time), not by this proof.

NOT YET ON `/purchases/prepare`: the prepare route reads the Shopify loader only, so a WooCommerce product
is refused there; an agent creates directly with the price it was shown.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

import db.reap_agentic_ledger as ledger
import db.woo_checkout_link_proofs as woo_proofs
import routes.agent_commerce_reap as reap_routes
import services.reap_agentic_purchase as svc
from db.database import database
from services.curated_brand_feed import _same_storefront_host
from services.text_normalization.display_text import clean_product_name
from utils.money import agreed_minor_exponent

ENABLED_ENV = "A2A_WOO_CHECKOUT_LINK_ENABLED"
MERCHANTS_ENV = "A2A_WOO_MERCHANTS"
#: The Tier B verdict's default window (db/tierb_cart_link_eligibility.DEFAULT_MAX_AGE_HOURS): a daily job
#: and one missed run.
PROOF_MAX_AGE = timedelta(hours=48)
#: A proof stamped later than this past our clock is not read as fresh: a clock we do not trust.
PROOF_CLOCK_SKEW = timedelta(minutes=5)
#: The product types the checkout link can buy as one line (services.woo_checkout_link_preflight).
PROOF_PRODUCT_TYPES = frozenset({"simple", "variation"})
#: The only catalog rows a store we do not integrate has.
MIRROR_SOURCE_SYSTEM = "external_product_seeds_mirror_v1"
#: How many quantity units a proof covers: the preflight checks the store's limits for quantity 1 only.
PROVEN_QUANTITY = 1

_WOO_ID = re.compile(r"[1-9][0-9]{0,19}")


def is_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV) or "").strip().lower() in ("1", "true", "on", "yes")


def woo_merchants() -> FrozenSet[str]:
    """The listed merchant domains, each folded by the one merchant-host canonicaliser; a malformed entry
    is ignored (it names nobody), never widened."""
    from services.tierb_cart_link_merchants import canonical_merchant_domain

    out = set()
    for entry in str(os.getenv(MERCHANTS_ENV) or "").split(","):
        if not entry.strip():
            continue
        try:
            out.add(canonical_merchant_domain(entry.strip()))
        except ValueError:
            continue
    return frozenset(out)


def is_woo_merchant(merchant_domain: str) -> bool:
    """True only while the flag is on AND `merchant_domain` (the route's folded key) is listed."""
    return is_enabled() and merchant_domain in woo_merchants()


def _checked_at(value: Any) -> Optional[datetime]:
    """A stored `checked_at` as an aware UTC datetime, or None. Postgres returns an aware datetime; the
    SQLite test build returns text."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def fresh_eligible(proof: Mapping[str, Any], *, merchant_host: str, now: datetime) -> bool:
    """An ELIGIBLE proof of this storefront inside the freshness window: what counts for rule 3's one-type check,
    before any selection or evidence check."""
    checked = _checked_at(proof.get("checked_at"))
    return (proof.get("verdict") == woo_proofs.VERDICT_ELIGIBLE
            and _same_storefront_host(merchant_host, proof.get("shop_host"))
            and checked is not None and now - PROOF_MAX_AGE <= checked <= now + PROOF_CLOCK_SKEW)


def proof_usable(proof: Mapping[str, Any], *, merchant_host: str, currency: str, now: datetime,
                 product_key: str, variant_key: Optional[str] = None,
                 selected_product_id: Optional[str] = None) -> bool:
    """Whether one stored proof lets a purchase through now (rule 3 of the module docstring)."""
    price = proof.get("price_minor")
    checked = _checked_at(proof.get("checked_at"))
    if proof.get("product_type") == "variation":
        sku_key = proof.get("sku_key")
        if sku_key == product_key + reap_routes._CANONICAL_SKU_SUFFIX:
            return False  # a placeholder's product-level price never buys one variation
        chosen = (variant_key is not None and sku_key == variant_key) or (
            selected_product_id is not None and proof.get("woo_product_id") == selected_product_id)
        if not chosen:
            return False  # a variation nobody chose
    return (
        proof.get("verdict") == woo_proofs.VERDICT_ELIGIBLE
        and isinstance(proof.get("woo_product_id"), str) and bool(_WOO_ID.fullmatch(proof["woo_product_id"]))
        and proof.get("product_type") in PROOF_PRODUCT_TYPES
        and proof.get("card_available") is True
        and proof.get("currency") == currency
        and type(price) is int and price > 0
        and _same_storefront_host(merchant_host, proof.get("shop_host"))
        and checked is not None and now - PROOF_MAX_AGE <= checked <= now + PROOF_CLOCK_SKEW
    )


def _seed_data(seed: Mapping[str, Any]) -> Any:
    data = seed.get("seed_data")
    if isinstance(data, str):
        try:
            return json.loads(data)
        except (TypeError, ValueError):
            return None
    return data


async def our_row(
    *, merchant_host: str, product_key: str, market_country: str,
) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """`(product, seed, seller_ref)`: our mirrored row on this storefront, its active seed in this market, and the
    seller re-derived by the Shopify mirror rule; or a `PurchaseRefused`. Shared by the loader and the proof job
    (jobs/woo_checkout_link_proof.py), so a proof is made for exactly the row a purchase will read."""
    raw = await database.fetch_one(
        reap_routes._CART_PRODUCT_SQL, {"product_key": product_key, "merchant_domain": merchant_host})
    if raw is None:
        raise svc.PurchaseRefused("row_not_found", "no catalog product for this domain and key")
    product = dict(raw)
    if (str(product.get("platform") or "").strip().lower() != "external_seed"
            or str(product.get("source_system") or "") != MIRROR_SOURCE_SYSTEM):
        raise svc.PurchaseRefused("row_variant_unverified", "not a mirrored storefront row")
    seed_row = await database.fetch_one(
        reap_routes._CART_SEED_VARIANT_SQL,
        {"seed_id": product.get("source_ref"), "product_key": product_key, "market_country": market_country})
    seed = dict(seed_row) if seed_row else {}
    if not seed or reap_routes._seed_storefront_host(seed, merchant_host) is None:
        raise svc.PurchaseRefused("row_variant_unverified", "no active seed on this storefront")
    merchant_id = str(product.get("merchant_id") or "").strip()
    seller_ref = reap_routes._mirror_seller_ref(product, seed, _seed_data(seed), merchant_host) or ""
    if not seller_ref or seller_ref != merchant_id:
        raise svc.PurchaseRefused("seller_identity_unverified", "catalog seller identity is ambiguous")
    return product, seed, seller_ref


async def our_price_minor(*, product_key: str, sku_key: str, seller_ref: str, currency: str) -> int:
    """OUR one unit price on this sku in the market's currency (minor units): the sku must be live and every offer
    of this seller on it must carry the same price; or a `PurchaseRefused`. Shared by the loader and the proof
    job (which asks the store to confirm exactly this price)."""
    sku = await database.fetch_one(
        reap_routes._CART_SKU_BY_KEY_SQL, {"product_key": product_key, "variant_key": sku_key})
    if sku is None:
        raise svc.PurchaseRefused("row_not_found", "the proven sku is not in the catalog")
    offers: List[Dict[str, Any]] = await reap_routes._offers_priced_in_seed_currency(
        product_key, await database.fetch_all(
            reap_routes._CART_OFFER_SQL,
            {"product_key": product_key, "sku_key": sku_key, "merchant_id": seller_ref,
             "market_currency": currency}))
    if not offers:
        raise svc.PurchaseRefused("row_unpriced", "no offer of ours on the proven sku")
    prices = {ledger.amount_minor_or_none(offer.get("price"), currency) for offer in offers}
    if None in prices or len(prices) != 1:
        raise svc.PurchaseRefused("row_price_ambiguous", "our offers on the proven sku disagree")
    (our_price,) = prices
    return int(our_price)


async def load_woo_cart_link_item(
    *, merchant_host: str, product_key: str, variant_key: Optional[str], market_country: str,
    market_currency: Optional[str], selected_product_id: Optional[str] = None, now: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], str, str, Optional[str]]:
    """`(facts, seller_ref, woo_product_id, seed_kind)` for the A2A create, or a `PurchaseRefused`.

    The same four-tuple shape as `_load_cart_link_item`; the third item is a WooCommerce product id
    (a simple product or a variation), for `build_woo_checkout_link`, never a Shopify variant.
    `selected_product_id` is the buyer's selection (the request's `variant_id`): only a proof of that
    store id can be bought, and it is what lets a variation be bought without a `variant_key`.
    `facts["sku_key"]` is the catalog sku the proof covers (the click records it)."""
    from services.exact_retailer_cohorts import PROTECTED_RETAILER_LISTING_KEYS

    now = now or datetime.now(timezone.utc)
    if product_key in PROTECTED_RETAILER_LISTING_KEYS:
        raise svc.PurchaseRefused("row_not_shopify", "reviewed retailer listing is referral-only")
    # 1. THE CURRENCY.
    currency = str(market_currency or "").strip().upper()
    if agreed_minor_exponent(currency) is None:
        raise svc.PurchaseRefused("row_currency_mismatch", "no agreed minor unit for this market's currency")

    # 2. OUR ROW, ITS SEED, ITS SELLER.
    product, _seed, seller_ref = await our_row(
        merchant_host=merchant_host, product_key=product_key, market_country=market_country)

    # 3. ONE USABLE PROOF.
    proofs = await woo_proofs.fetch_proofs(product_key)
    if len(proofs) > woo_proofs.MAX_PROOFS_PER_PRODUCT:
        raise svc.PurchaseRefused("row_variant_ambiguous", "too many proofs for one product")
    if len({p.get("product_type") for p in proofs if fresh_eligible(p, merchant_host=merchant_host, now=now)}) > 1:
        raise svc.PurchaseRefused("row_variant_ambiguous", "the store's fresh proofs disagree on the product's type")
    usable = [p for p in proofs if proof_usable(
        p, merchant_host=merchant_host, currency=currency, now=now, product_key=product_key,
        variant_key=variant_key, selected_product_id=selected_product_id)]
    if variant_key is not None:
        usable = [p for p in usable if p.get("sku_key") == variant_key]
    if selected_product_id is not None:
        usable = [p for p in usable if p.get("woo_product_id") == selected_product_id]
    if not usable:
        raise svc.PurchaseRefused("row_variant_unverified", "no fresh eligible WooCommerce proof")
    if len(usable) > 1:
        raise svc.PurchaseRefused("row_variant_ambiguous", "several products could be bought")
    proof = usable[0]

    # 4. THE SKU AND OUR PRICE, EQUAL TO THE STORE'S.
    our_price = await our_price_minor(
        product_key=product_key, sku_key=proof["sku_key"], seller_ref=seller_ref, currency=currency)
    if our_price != proof["price_minor"]:
        raise svc.PurchaseRefused("row_price_ambiguous", "the store's price is not our offer's")

    return (
        {"shop_domain": merchant_host, "our_price_minor": int(our_price), "currency": currency,
         "market_country": market_country, "product_name": clean_product_name(product.get("product_title")),
         "product_key": product_key, "variant_title": None, "sku_key": proof["sku_key"]},
        seller_ref,
        proof["woo_product_id"],
        str(product.get("seed_kind") or "").strip() or None,
    )


__all__ = [
    "ENABLED_ENV", "MERCHANTS_ENV", "PROOF_MAX_AGE", "PROVEN_QUANTITY", "is_enabled", "is_woo_merchant",
    "load_woo_cart_link_item", "our_price_minor", "our_row", "proof_usable", "woo_merchants",
]
