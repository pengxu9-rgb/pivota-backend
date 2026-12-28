"""First-sight admission for approved US product links, independent of catalog scope.

Admit an attempt only. Product reads do not open carts or attest payment acceptance.
The rail performs guest card checkout after consent, independently of UCP and ACP.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Any, FrozenSet

from db import agenpaz_store_verdicts as verdicts
from db.database import database
from db.reap_agentic_ledger import merchant_disabled
from services import pinned_fetch, test_merchant_policy
from services.payment_orchestration import agent_run_condition, purchase_access, router, store_fetch_budget as budget
from services.reap_agentic_purchase import PurchaseRefused
from services.seller_admission import agent_admission as admission, exclusion_check as sx
from services.tierb_cart_link_merchants import canonical_merchant_domain

AGENTS = "AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS"
HEADER = "X-Pivota-AgenPaz-Policy"
VERSION = "guest-browser-v5"


def env_agents() -> FrozenSet[str]:
    """AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS alone: the emergency override."""
    return frozenset(x for x in (s.strip() for s in os.getenv(AGENTS, "").split(",")) if x)


def approved(agent_id: str) -> bool:
    """On AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS (the emergency override) or approved for production purchases in
    migration 333's table, AND on the A2A rail's pilot set (which holds the same table approvals)."""
    ids = env_agents() | purchase_access.approved_agents("production")
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent_id)
                and agent_id in ids and agent_id in router.pilot_agents())


def safe_host(host: str) -> bool:
    try:
        return (canonical_merchant_domain(host) == host and not admission.is_international_domain(host)
                and admission.seller_registrable_domain(host) is not None and
                pinned_fetch.check_url(f"https://{host}/", refuse_prod_targets=True)[0] == host)
    except (ValueError, pinned_fetch.PinnedFetchRefused):
        return False


def policy_host(host: str) -> str | None:
    """THE host every policy and fact check runs on: the canonical store host (one leading `www.` folded,
    tierb_cart_link_merchants.canonical_merchant_domain), so a block, exclusion, verdict or budget recorded under
    either spelling binds both. None for what is not a host. The URL's own host is kept only to bind and fetch the
    exact page (`page_host_ok`)."""
    try:
        return canonical_merchant_domain(host)
    except (ValueError, TypeError):
        return None


def page_host_ok(host: str) -> bool:
    """A product page's host may be bound and fetched: the canonical host itself, or its one `www.` twin, when the
    canonical host passes `safe_host` and the page host resolves to public addresses too. `www.www.` folds to a
    `www.` host, which is not canonical, so it is refused; so is any other host. For a canonical host this is
    exactly `safe_host`."""
    canonical = policy_host(host)
    if canonical is None or host not in (canonical, "www." + canonical) or not safe_host(canonical):
        return False
    if host == canonical:
        return True
    try:
        return pinned_fetch.check_url(f"https://{host}/", refuse_prod_targets=True)[0] == host
    except (ValueError, pinned_fetch.PinnedFetchRefused):
        return False


def same_site(host: Any, other: Any) -> bool:
    """Two different product page hosts of one site: `www.` added or left out, or the `checkout.` that a brand puts beside
    a site it builds itself. Apart from `www.`, one must be a subdomain of the other. Both have a registrable domain
    (`page_host_ok`), so neither is a shared domain that other people's shops hang under."""
    if not isinstance(host, str) or not isinstance(other, str) or host == other:
        return False
    if not page_host_ok(host) or not page_host_ok(other):
        return False
    one, two = policy_host(host), policy_host(other)
    return one == two or one.endswith("." + two) or two.endswith("." + one)


@dataclass(frozen=True)
class SellerScope:
    """Only for the seller independently resolved for this admitted host and item."""
    seller: str

    @property
    def allowed_merchants(self) -> list[str]:
        return [self.seller]

    def can_access_merchant(self, merchant_id: str) -> bool:
        return bool(self.seller and self.seller == merchant_id)


async def clear(host: str, *, worker: bool = False, product_read: bool = False, market: str = "US") -> bool:  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    """Our own controls first (host shape, merchant disabled, run-condition block), then what LIVE
    reads showed (db/agenpaz_store_verdicts): an unexpired checkout negative blocks purchases only. A positive inside its TTL
    passes; no verdict passes, and the request's first read of the store is then charged as a first-sight check
    on the shared budget (web only: the worker re-proves the item itself and never starts a first sight). Index
    rows (Tier B, merchant_purchasability) are not read. Any failure is False. `market`: the purchase's market (the
    US unless a live read under shopify_link_evidence.ANY_ITEM names another); verdicts are kept per market."""
    try:
        host = policy_host(host)
        if host is None:
            return False
        if not safe_host(host) or await merchant_disabled(host, market):
            return False
        if await agent_run_condition.block_cause("a2a", host) is not None:
            return False
        standing = await verdicts.standing(host, market)
        if standing.negative is not None and not product_read:
            return False
        if not standing.positive and not worker:
            budget.need_first_sight(host)
        return True
    except Exception:
        return False


async def first_sight_passed(host: str, market: str = "US") -> None:  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    """After a dynamic selection passed every check: record the first sight this request took, if it took one."""
    host = policy_host(host) or host
    if budget.took_first_sight(host):
        await verdicts.record_positive(host, market, source="first_sight")


async def eligible(host: str, *, worker: bool = False, product_read: bool = False, market: str = "US") -> bool:  # market-default-ok: the dial-off lane (#3164) is US/USD by contract; ANY_ITEM passes the purchase's own
    """Check the domain before any store read. Dynamic purchases always need a live exclusion decision."""
    if not await clear(host, worker=worker, market=market, **({"product_read": True} if product_read else {})):
        return False
    try:
        await sx.require_seller_not_excluded(domain=policy_host(host), market=market, worker=worker, require_live=True,
                                             surface="a2a_rail" if worker else "reap_checkout")
        return True
    except sx.SellerRefused as exc:
        # Preserve the opaque pre-routing refusal on web. Workers distinguish a stop from a retry.
        if not worker and exc.code == sx.SELLER_EXCLUDED:
            return False
        raise PurchaseRefused(exc.code) from None
    except Exception:
        raise PurchaseRefused(sx.SELLER_CHECK_UNAVAILABLE) from None


async def require_schema() -> None:
    # Also check on preview. A partial rollout must not advertise an unusable price.
    await database.fetch_one("SELECT agenpaz_seller_id FROM a2a_rail_purchases WHERE 1=0")


async def _unknown_brands():
    # A store pin identifies a seller only. Any applicable brand restriction must veto the item.
    raise PurchaseRefused("seller_identity_unverified")


async def require_seller(host: str, seller: str, *, product_key: str | None = None, brand: str | None = None,
                         worker: bool = False, market: str, unknown_brand: bool = False) -> None:
    """The live seller of `host` may sell here, in `market` (required: the purchase's own, never assumed)."""
    host = policy_host(host)
    if host is None or not isinstance(seller, str) or not seller.strip() or len(seller) > 50:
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
        key = admission.resolve_key(host, brand, market)
        if admission.is_marketplace_stand_in(host, key):
            raise PurchaseRefused("not_available_on_this_rail")
        store = admission.default_store()
        standing = await store.standing(host, key)
        # A missing seller listing is fine. A hold, withdrawal, exclusion or unknown answer is not.
        decision = await store.may_show(key)
        if decision.reason == "excluded":
            raise PurchaseRefused(sx.SELLER_EXCLUDED)
        if (standing.quarantined or standing.test_merchant or seller in test_merchant_policy.static_test_merchant_ids()
                or decision.reason not in ("served_tier", "no_served_tier")):
            raise PurchaseRefused("not_available_on_this_rail")
        await sx.require_seller_not_excluded(
            domain=host, merchant_id=seller, market=market,
            brand=brand, require_live=True,
            **({"brands": _unknown_brands} if unknown_brand else {}),
            surface="a2a_rail" if worker else "reap_checkout", worker=worker,
        )
    except sx.SellerRefused as exc:
        raise PurchaseRefused(exc.code) from None
    except PurchaseRefused:
        raise
    except Exception:
        raise PurchaseRefused("seller_check_unavailable") from None
