"""Purchase-only admission for US Shopify product links.

The agent grant is independent of catalog access. Never modify the caller's AgentContext.
Only persisted, first-party checkout observations authorize the live Storefront read. A
storefront claiming to be Shopify cannot authorize itself. No probes or writes at prepare.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re

from db import merchant_purchasability as cards, tierb_cart_link_eligibility as tierb
from db.database import database
from db.reap_agentic_ledger import merchant_disabled
from services import pinned_fetch
from services.payment_orchestration import agent_run_condition, router
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_admission import agent_admission as admission, exclusion_check as sx
from services import test_merchant_policy
from services.tierb_cart_link_merchants import canonical_merchant_domain

AGENTS = "AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS"
HEADER = "X-Pivota-AgenPaz-Policy"
VERSION = "shopify-link-v1"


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


async def eligible(host: str) -> bool:
    """Both reads are required even if the legacy rail's enforcement dials are off.

    The card sweep measures the same cart permalink as Tier B, plus a card method. It
    covers more stores. Require its latest result to be positive (no grace for failures).
    If a separate Tier B observation exists, it too must still be positive and fresh.
    """
    if not safe_host(host) or not sx.seller_exclusion_enabled():
        return False
    if await agent_run_condition.unmet_cause("a2a", host) is not None:
        return False
    if await merchant_disabled(host, "US"):
        return False
    if not await cards.is_purchasable(host, "US"):
        return False
    positive = await database.fetch_one(
        """SELECT 1 FROM merchant_purchasability
            WHERE merchant_domain=:host AND market_country='US' AND vantage=:vantage
              AND verdict='ELIGIBLE' AND card_available IS TRUE AND landed_currency='USD'""",
        {"host": host, "vantage": cards.buyer_vantage()},
    )
    if not positive:
        return False
    return await tierb.get_eligibility(host, "US") is None or await tierb.is_cart_link_eligible(host, "US")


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
