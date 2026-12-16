"""First-sight admission for approved US product links, independent of catalog scope.

Check the merchant's published protocol live, without creating a cart or writing census facts.
Preview, new attempts and pre-send checks each require a bounded, authenticated answer.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re
import time

import httpx

from db import partner_agent_merchant_blocks as blocks
from db import merchant_purchasability as cards, tierb_cart_link_eligibility as tierb
from db.database import database
from db.reap_agentic_ledger import merchant_disabled
from services import pinned_fetch, test_merchant_policy
from services.payment_orchestration import router
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_admission import agent_admission as admission, exclusion_check as sx
from services.tierb_cart_link_merchants import canonical_merchant_domain

AGENTS = "AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS"
HEADER = "X-Pivota-AgenPaz-Policy"
VERSION = "storefront-link-v2"


def approved(agent_id: str) -> bool:
    ids = {s.strip() for s in os.getenv(AGENTS, "").split(",")}
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent_id)
                and agent_id in ids and agent_id in router.pilot_agents())


def safe_host(host: str) -> bool:
    try:
        return (canonical_merchant_domain(host) == host and not admission.is_international_domain(host)
                and admission.seller_registrable_domain(host) is not None and
                pinned_fetch.check_url(f"https://{host}/", refuse_prod_targets=True)[0] == host)
    except (ValueError, pinned_fetch.PinnedFetchRefused):
        return False


@dataclass(frozen=True)
class SellerScope:
    """Only for the seller independently resolved for this admitted host and item."""
    seller: str

    @property
    def allowed_merchants(self) -> list[str]:
        return [self.seller]

    def can_access_merchant(self, merchant_id: str) -> bool:
        return bool(self.seller and self.seller == merchant_id)


# These negative observations concern the whole store. A missing observation, a
# different item's stock or price, or an expired positive says nothing about this item.
_VETOES = {"LOGIN_REQUIRED", "PASSWORD_PAGE", "NOT_ACCEPTING_ORDERS", "BLOCKED_UNKNOWN",
           "CHECKOUT_MARKET_MISMATCH", "NO_CARD_PAYMENT", "CHECKOUT_PREFILL_MISSING"}


def _recent_veto(row) -> bool:
    if not row or row["verdict"] not in _VETOES:
        return False
    when = row["checked_at"]
    if isinstance(when, str):
        when = datetime.fromisoformat(when)
    if when is None:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return time.time() - when.timestamp() <= 3600 * tierb.effective_max_age_hours()


async def clear(host: str) -> bool:
    try:
        if not safe_host(host) or not sx.seller_exclusion_enabled() or await merchant_disabled(host, "US"):
            return False
        if await blocks.clear_answer("a2a", host) is not True:
            return False
        if _recent_veto(await tierb.get_eligibility(host, "US")):
            return False
        row = await database.fetch_one(
            """SELECT verdict, checked_at FROM merchant_purchasability
                WHERE merchant_domain=:host AND market_country='US' AND vantage=:vantage""",
            {"host": host, "vantage": cards.buyer_vantage()},
        )
        return not _recent_veto(row)
    except Exception:
        return False


async def discover(host: str, *, preview: bool) -> bool:
    origin = os.getenv("AGENPAZ_DISCOVERY_ORIGIN", "")
    key = os.getenv("AGENPAZ_DISCOVERY_KEY", "")
    if len(key) < 32 or not re.fullmatch(r"https://[a-z0-9.-]+", origin):
        return False
    async with httpx.AsyncClient(timeout=2.1, trust_env=False, follow_redirects=False) as client:
        response = await client.post(origin + "/internal/agenpaz/v1/discover",
                                     headers={"X-Internal-Key": key},
                                     json={"host": host, "preview": preview})
        if response.status_code != 200:
            return False
        doc = response.json()
        stamp = doc.get("observed_at")
        return (doc.get("host") == host and doc.get("protocol") in ("ucp", "acp")
                and type(stamp) is int and -2 <= time.time() - stamp <= (15 if preview else 3))


async def eligible(host: str, *, preview: bool = False) -> bool:
    if not await clear(host):
        return False
    try:
        await sx.require_seller_not_excluded(domain=host, market="US", surface="reap_checkout")
        return await asyncio.wait_for(discover(host, preview=preview), timeout=2.35)
    except Exception:
        return False


async def require_schema() -> None:
    # Also check on preview. A partial rollout must not advertise an unusable price.
    await database.fetch_one("SELECT agenpaz_seller_id FROM a2a_rail_purchases WHERE 1=0")


async def require_seller(host: str, seller: str, *, product_key: str | None = None, brand: str | None = None,
                         worker: bool = False) -> None:
    if not isinstance(seller, str) or not seller.strip() or len(seller) > 50 or not sx.seller_exclusion_enabled():
        raise PurchaseRefused("not_available_on_this_rail")
    try:
        if product_key:
            # An indexed order must still refer to the same live, unsuppressed seller.
            brand = await database.fetch_val(
                """SELECT brand FROM catalog_products WHERE product_key=:key AND merchant_id=:seller
                     AND lower(source_domain) IN (:host, :www)
                     AND suppressed_at IS NULL AND suppression_reason IS NULL""",
                {"key": product_key, "seller": seller, "host": host, "www": "www." + host},
            )
        key = admission.resolve_key(host, brand, "US")
        if admission.is_marketplace_stand_in(host, key):
            raise PurchaseRefused("not_available_on_this_rail")
        store = admission.default_store()
        standing = await store.standing(host, key)
        # A missing seller listing is fine. A hold, withdrawal, exclusion or unknown answer is not.
        decision = await store.may_show(key)
        if (standing.quarantined or standing.test_merchant or seller in test_merchant_policy.static_test_merchant_ids()
                or decision.reason not in ("served_tier", "no_served_tier")):
            raise PurchaseRefused("not_available_on_this_rail")
        await sx.require_seller_not_excluded(
            domain=host, merchant_id=seller, market="US",
            brand=brand,
            surface="a2a_rail" if worker else "reap_checkout", worker=worker,
        )
    except sx.SellerRefused as exc:
        raise PurchaseRefused(exc.code) from None
    except PurchaseRefused:
        raise
    except Exception:
        raise PurchaseRefused("seller_check_unavailable") from None
