"""WooCommerce checkout-link proofs: for each of our mirrored products on a listed WooCommerce store, does the
store's own checkout link put it on checkout at our price, with a card to pay by? Writes the answers to
public.woo_checkout_link_proofs (migration 315), which the A2A create's WooCommerce branch reads
(routes/agent_commerce_woo_cart.py).

    python -m jobs.woo_checkout_link_proof --plan                  # read our catalog only; no store request
    python -m jobs.woo_checkout_link_proof --dry-run --only shop.example   # ask the stores; write nothing
    python -m jobs.woo_checkout_link_proof                         # ask the stores; write the proofs

── WHAT ONE PRODUCT COSTS ───────────────────────────────────────────────────────────────────

For each product, in order, each only if the one before passed:
  1. OUR side, from our own database, no store request: the mirrored row on this storefront, its active
     seed and its market, the seller (routes.agent_commerce_woo_cart.our_row, the loader's own read), the
     market's currency, and OUR one price on the product's `::canonical` sku (our_price_minor, the loader's
     own read). The page's slug from the seed's product URL.
  2. ONE Store API read: the product id by slug (services.woo_checkout_link_preflight.lookup_product_id;
     no side effect). Only a SIMPLE product goes on: a variation needs a catalog sku per variation, which a
     mirrored WooCommerce row does not have, and the loader never buys a variation on the placeholder sku.
     Another type is written as PRODUCT_TYPE_UNSUPPORTED without asking more.
  3. The preflight (services.woo_checkout_link_preflight.preflight) with OUR price as the expected price:
     product read, empty-cart payment methods, then the checkout link, whose one side effect is a GUEST
     CART on the store (no order, nothing paid). A product whose price drifted from ours stops at step 1 of
     the preflight and makes no cart.

── THIS IS NOT A SCHEDULER JOB ─────────────────────────────────────────────────────────────

Never register it in services/audit_scheduler.py: every scheduler job runs on the `worker` service, whose
egress is the payment partners' allowlisted NAT. It runs as its own Cloud Run JOB on the crawl subnet, like
jobs/tierb_cart_link_eligibility.py (whose pacer it shares, from jobs/crawl_job_common.py), from the backend,
never a laptop.

── CAPS (review carry item 1, and the review of 36b56525f) ───────────────────────────────────

  * At most MAX_PRODUCTS_PER_STORE products ASKED per store per run (a product skipped on our side does not
    count), so at most that many guest carts. Never-proven products first, then the oldest proofs.
  * A result whose checkout-link request was sent (`guest_cart_maybe_created`) is NEVER retried in the run.
  * A store ends for the run on: any throttle or challenge (`store_throttled`; a Retry-After is never waited
    on), a robots.txt refusal (`store_robots_disallowed`), a robots.txt not read within ROBOTS_WAIT_S
    (`store_robots_unread`), a request crawl_politeness held past POLITE_MAX_WAIT_S (`store_held`: a Crawl-delay
    longer than that wait, or over its cap, or a backoff), or MAX_INDEFINITE_IN_A_ROW asked products in a row
    that got no definite answer (`store_unreadable`: a WAF's plain 403, a 503 without Retry-After, an outage).
    Its remaining products get no request.
  * One retry PER STAGE, MAX_ATTEMPTS = 2 (so up to two lookups and two preflights: at most six requests before
    the cart, twelve with apex/www hops): a lookup or preflight that failed before the cart step, without a
    throttle, and is `retryable`, is asked once more RETRY_DELAY_S later. A lookup saying the page names no
    product (not found, ambiguous, no Store API) is ALSO asked once more, and is written only when BOTH answers
    are that same refusal: one `200 []` (after a 503, or before an ambiguous answer) never replaces a good proof.
  * One pacer across every store: request starts at least MIN_REQUEST_INTERVAL_S apart (a floor), at most
    MAX_CONCURRENCY stores in flight, each store's products one after another. The store order rotates by the
    day, so a budget that runs short does not starve the same stores every day.
  * EVERY request also passes services.crawl_politeness (the reap jobs' gate): robots.txt for the exact URL,
    the host's own interval and Crawl-delay, its Retry-After / backoff hold (waited at most POLITE_MAX_WAIT_S,
    else not sent), and every answer is fed back to its per-host backoff (no IP breaker is installed: the stores
    are separate hosts, and a throttle already ends its store). Before a product is asked, robots.txt must allow
    all three paths (the product list, the cart, the checkout link): a common `Disallow: /checkout` covers
    `/checkout-link/`. robots.txt groups are matched on our product token ROBOTS_TOKEN ("PivotaAgent"; a group
    naming our earlier name, PivotaBot, binds us too, and every group naming either must allow), never on the
    whole User-Agent (whose first word, "Mozilla", is all Python's parser would compare). robots.txt itself is
    read with the declared User-Agent, through the crawl transport (signed when signing is on), taking a slot of
    the run's pacer and counted in `requests`. The UPFRONT read (the listed host's) not done within ROBOTS_WAIT_S
    ends the store (`store_robots_unread`). A sibling host's read, at an apex/www hop, runs inside the lookup's or
    preflight's own per-request wait (REQUEST_TIMEOUT_S, shorter than the gate's bound): a hung one ends that
    request as TRANSPORT_ERROR (timeout), is read again on the retry (a cancelled read caches nothing), and two
    such products end the store as `store_unreadable`. crawl_politeness caches each host's robots.txt per process
    for an hour (CRAWL_ROBOTS_TTL_SECONDS), so a run reads it once.
  * A wall-clock budget, checked per product: a product starts only while at least PRODUCT_RESERVE_S of the
    budget is left (its worst case: PRODUCT_MAX_REQUESTS requests, each waiting for its pacing slot behind the
    other stores in flight, its polite slot and its timeout, plus the retry waits), so a run never overruns its
    budget and a product is never cut off mid-way (a cut-off preflight would read as the store failing). The
    rest are `budget_stopped`.

── WHAT IS WRITTEN ─────────────────────────────────────────────────────────────────────────

A DEFINITE answer replaces the product's proof (db.woo_checkout_link_proofs.upsert_proof): ELIGIBLE with its
evidence, or a named refusal (PRICE_DRIFT, NO_CARD_PAYMENT, CHECKOUT_LINK_ABSENT, ...). An INDEFINITE one
(BLOCKED_UNKNOWN, TRANSPORT_ERROR, INVALID_INPUT, a throttle, robots) writes nothing: the proof it had keeps its
`checked_at` and ages out of the loader's 48 h window on its own. When the slug no longer names a product
(SLUG_NOT_FOUND / SLUG_AMBIGUOUS / STORE_API_ABSENT, each said twice) and a proof exists, that proof is replaced
by the refusal under its old store id, so an old ELIGIBLE row cannot outlive the page. STORE_API_ABSENT is only
WordPress's own JSON `rest_no_route` 404; any other 404 or a 410 is the store not answering. Nothing is deleted.

THE TABLE MUST ALREADY EXIST (the 315 kit builds it, as the same DATABASE_URL role): every mode but a gate-off
run reads `table_present()`, a catalog read, and without the table exits 2 before contacting any store (a dry
run makes real carts too, and `--plan` orders by the proofs). It never runs DDL.

── THE GATE ────────────────────────────────────────────────────────────────────────────────

`WOO_CHECKOUT_LINK_PROOF_ENABLED` is read inside the job on every run, dry-run included (a dry run still makes
carts): only 1/true/yes/on. `--plan` contacts no store (no robots.txt either) and runs with the gate off. The stores are
`WOO_CHECKOUT_LINK_PROOF_MERCHANTS` (comma-separated hosts, folded by the one-`www.` rule), NOT the purchase
flag's list: proving a store and selling on it are separate decisions.

── EXIT CODE (highest applicable wins) ─────────────────────────────────────────────────────

  2  the store list is unreadable or empty, or the table is absent: nothing was asked
  4  a proof could not be written, a check raised unexpectedly, or a store's products could not be read
  3  the budget ran out before every product was asked
  1  more than a quarter of the asked products ended INDEFINITE (a systemic failure, not one store)
  0  otherwise (or the gate is off)

── LOGGING ─────────────────────────────────────────────────────────────────────────────────

One line per product: host, product key, the lookup's and the preflight's verdict codes, the request count,
whether it was recorded. Never a URL, a body, a header or a Location: the preflight keeps none.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence

import httpx

from services import crawl_identity, crawl_politeness
from services.agent_card_issuance import validate_merchant_domain
from services.tierb_cart_link_merchants import canonical_merchant_domain
from services.woo_checkout_link_preflight import (
    REQUEST_TIMEOUT_S,
    STORE_API_CART_PATH,
    STORE_API_PRODUCTS_PATH,
    WOO_CHECKOUT_LINK_PATH,
    LookupVerdict,
    Verdict,
    WooPreflightResult,
    WooSlugLookup,
    lookup_product_id,
    preflight,
    slug_from_product_url,
)
from jobs.crawl_job_common import (  # one pacer implementation for every crawl job
    MIN_REQUEST_INTERVAL_S,
    PacedTransport,
    RequestPacer,
    _cli_logging,
)

logger = logging.getLogger(__name__)

GATE_ENV = "WOO_CHECKOUT_LINK_PROOF_ENABLED"
MERCHANTS_ENV = "WOO_CHECKOUT_LINK_PROOF_MERCHANTS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

MAX_STORES = 20
MAX_PRODUCTS_PER_STORE = 20  # ASKED per store per run (so guest carts too)
CANDIDATE_ROWS_PER_STORE = 200  # rows read per store; our-side skips do not use up the asked cap
MAX_CONCURRENCY = 3
DEFAULT_BUDGET_S = 20 * 60
RETRY_DELAY_S = 5.0
MAX_ATTEMPTS = 2  # per stage: the lookup, then the preflight
MAX_INDEFINITE_IN_A_ROW = 2
#: The longest one request waits for crawl_politeness (the host's interval, Crawl-delay, a backoff hold).
POLITE_MAX_WAIT_S = 10.0
#: The product token robots.txt groups name this crawler by: crawl_identity's, the one the census uses too. Given it,
#: crawl_politeness obeys every group naming this crawler's names (crawl_identity.ROBOTS_PRODUCT_TOKENS: the
#: declared one and the earlier PivotaBot), never the whole User-Agent, which would match as "mozilla".
ROBOTS_TOKEN = crawl_identity.ROBOTS_PRODUCT_TOKEN
#: crawl_politeness reads robots.txt with a 5 s timeout per hop and at most 3 redirects: 4 hops. A read (both the
#: upfront check's and a sibling host's at a hop) is given ROBOTS_WAIT_S in all, its pacing slot included.
ROBOTS_READ_HOPS = 4
ROBOTS_WAIT_S = ROBOTS_READ_HOPS * (5.0 + MAX_CONCURRENCY * MIN_REQUEST_INTERVAL_S)
#: Requests one product can make at most. Every request may take one apex/www hop (HOPS). The lookup is one
#: request, asked at most MAX_ATTEMPTS times. The preflight's steps are product, cart, checkout link; a retried
#: preflight failed before the cart step, so its first attempt made at most the two pre-cart steps.
HOPS = 2
LOOKUP_MAX_REQUESTS = MAX_ATTEMPTS * HOPS
PREFLIGHT_MAX_REQUESTS = (MAX_ATTEMPTS - 1) * 2 * HOPS + 3 * HOPS
PRODUCT_MAX_REQUESTS = LOOKUP_MAX_REQUESTS + PREFLIGHT_MAX_REQUESTS
#: What one request can take at worst: a pacing slot behind every other store in flight, its polite wait, its
#: timeout. Plus the two retry waits and one robots.txt read per host and sibling (each bounded by ROBOTS_WAIT_S).
REQUEST_WORST_S = MAX_CONCURRENCY * MIN_REQUEST_INTERVAL_S + POLITE_MAX_WAIT_S + REQUEST_TIMEOUT_S
ROBOTS_READ_WORST_S = 2 * ROBOTS_WAIT_S
PRODUCT_RESERVE_S = (PRODUCT_MAX_REQUESTS * REQUEST_WORST_S + 2 * (MAX_ATTEMPTS - 1) * RETRY_DELAY_S
                     + ROBOTS_READ_WORST_S)
#: A request crawl_politeness did not let out (robots, a hold past POLITE_MAX_WAIT_S): answered locally, never
#: sent. Any status the preflight reads as "the store did not answer" does; 425 is the reap lane's.
LOCAL_NOT_SENT_STATUS = 425

MIRROR_SOURCE_SYSTEM = "external_product_seeds_mirror_v1"
CANONICAL_SKU_SUFFIX = "::canonical"

EXIT_OK = 0
EXIT_INDEFINITE = 1
EXIT_NOTHING_ASKED = 2
EXIT_BUDGET = 3
EXIT_RECORD_FAILED = 4
INDEFINITE_ALARM_FRACTION = 0.25

#: Preflight verdicts that say something about the store and replace a proof. The rest keep the old one.
DEFINITE_PREFLIGHT = frozenset(v for v in Verdict if v not in (
    Verdict.INVALID_INPUT, Verdict.BLOCKED_UNKNOWN, Verdict.TRANSPORT_ERROR))
#: Lookup verdicts that say the page no longer names one product, written as these proof verdicts.
LOOKUP_REFUSALS = {
    LookupVerdict.NOT_FOUND: "SLUG_NOT_FOUND",
    LookupVerdict.AMBIGUOUS: "SLUG_AMBIGUOUS",
    LookupVerdict.STORE_API_ABSENT: "STORE_API_ABSENT",
}

#: Our mirrored products on one storefront (the host and its www sibling), with the market their active seed's
#: CURRENCY prices (services.seed_serving.seed_row_market_sql, filled in per run): never the seed's `market` column,
#: a storage partition that reads 'US' for every seed (tests/test_seed_partition_is_not_a_market.py). A seed whose
#: currency names no single served market is NULL and is skipped. The loader's own reads (`our_row`) re-check
#: every one before anything is asked, so a seed the loader cannot sell in that market is skipped too. Never-proven
#: products first, then the oldest proofs, so the per-store cap walks the whole store over the days.
_CANDIDATES_SQL = """
    SELECT p.product_key, lower(p.source_domain) AS merchant_host, {seed_market} AS seed_market
      FROM catalog_products p
      JOIN external_product_seeds e
        ON e.id = p.source_ref AND e.attached_product_key = p.product_key AND e.status = 'active'
      LEFT JOIN public.woo_checkout_link_proofs w
        ON w.product_key = p.product_key AND w.sku_key = p.product_key || '::canonical'
     WHERE p.platform = 'external_seed' AND p.source_system = :mirror
       AND lower(p.source_domain) IN (:host, :www_host)
       AND p.suppression_reason IS NULL AND p.suppressed_at IS NULL
     ORDER BY w.checked_at ASC NULLS FIRST, p.product_key
     LIMIT :limit
"""

LookupFn = Callable[..., Awaitable[WooSlugLookup]]
PreflightFn = Callable[..., Awaitable[WooPreflightResult]]
RecordFn = Callable[..., Awaitable[Any]]
Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[Any]]
Now = Callable[[], datetime]


def gate_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Strict: exactly 1/true/yes/on after trimming, any case. Everything else is off."""
    raw = (os.environ if environ is None else environ).get(GATE_ENV)
    return raw is not None and raw.strip().lower() in _TRUTHY


def store_hosts(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """The listed stores, each folded by the one-`www.` rule, in list order, without duplicates. A ValueError
    for an entry that is not a plain public hostname, for an empty list, or for more than MAX_STORES."""
    raw = (os.environ if environ is None else environ).get(MERCHANTS_ENV) or ""
    hosts: List[str] = []
    for entry in raw.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if validate_merchant_domain(entry) != entry:
            raise ValueError(f"{MERCHANTS_ENV}: not a hostname: {entry[:80]!r}")
        host = canonical_merchant_domain(entry)
        if host not in hosts:
            hosts.append(host)
    if not hosts:
        raise ValueError(f"{MERCHANTS_ENV} lists no store")
    if len(hosts) > MAX_STORES:
        raise ValueError(f"{MERCHANTS_ENV} lists {len(hosts)} stores (at most {MAX_STORES})")
    return hosts


def click_id_for(stamp: str, n: int) -> str:
    return f"clk_wooproof_{stamp}_{n}"


# ── one product ──────────────────────────────────────────────────────────────────────────────


@dataclass
class Candidate:
    product_key: str
    merchant_host: str
    market: str
    # filled by `our_side` when every read of ours passed
    storefront_host: Optional[str] = None
    slug: Optional[str] = None
    currency: Optional[str] = None
    our_price_minor: Optional[int] = None
    skipped: Optional[str] = None  # why it was never asked (our side), or why the run did not ask it

    @property
    def sku_key(self) -> str:
        return self.product_key + CANONICAL_SKU_SUFFIX


@dataclass
class Outcome:
    candidate: Candidate
    lookup: Optional[WooSlugLookup] = None
    result: Optional[WooPreflightResult] = None
    attempts: int = 0
    status: str = "pending"  # asked | skipped | planned | store_* | store_cap | budget_stopped | crashed
    written: Optional[str] = None  # the verdict written, when one was
    recorded: Optional[bool] = None  # None on a dry run or when nothing was to be written
    error: Optional[str] = None
    polite: Optional[str] = None  # "robots" | "held" | "robots_unread": crawl_politeness did not let a request out
    lookup_verdicts: List[LookupVerdict] = field(default_factory=list)  # every lookup answer, in order

    @property
    def refusal_confirmed(self) -> bool:
        """The page names no product, said by EVERY lookup (MAX_ATTEMPTS of them) with the same refusal."""
        return (self.lookup is not None and self.lookup.verdict in LOOKUP_REFUSALS
                and self.lookup_verdicts == [self.lookup.verdict] * MAX_ATTEMPTS)

    @property
    def throttled(self) -> bool:
        return bool((self.lookup and self.lookup.throttled) or (self.result and self.result.throttled))


async def our_side(candidate: Candidate) -> Candidate:
    """Step 1: our own reads, the loader's. Sets `skipped` to the refusal's reason when one fails; no store is
    asked about a product we would not sell at one known price."""
    from routes import agent_commerce_woo_cart as woo_cart  # noqa: PLC0415 - the route module imports the app's
    from routes import agent_commerce_reap as reap_routes  # noqa: PLC0415
    import services.reap_agentic_purchase as svc  # noqa: PLC0415
    from services.payment_orchestration import a2a_markets  # noqa: PLC0415

    if not candidate.market:
        candidate.skipped = "seed_market_unknown"
        return candidate
    currency = a2a_markets.currency_for(candidate.market)
    if currency is None:
        candidate.skipped = "market_not_a2a"
        return candidate
    try:
        _product, seed, seller_ref = await woo_cart.our_row(
            merchant_host=candidate.merchant_host, product_key=candidate.product_key,
            market_country=candidate.market)
        price = await woo_cart.our_price_minor(
            product_key=candidate.product_key, sku_key=candidate.sku_key, seller_ref=seller_ref, currency=currency)
    except svc.PurchaseRefused as refused:
        candidate.skipped = f"ours_{refused.reason}"
        return candidate
    if price <= 0:
        candidate.skipped = "ours_price_zero"
        return candidate
    host = reap_routes._seed_storefront_host(seed, candidate.merchant_host)
    slug = slug_from_product_url(seed.get("canonical_url") or seed.get("destination_url"))
    if not host or validate_merchant_domain(host.lower()) != host.lower():
        candidate.skipped = "storefront_host"
        return candidate
    if slug is None:
        candidate.skipped = "slug_unsupported"
        return candidate
    candidate.storefront_host, candidate.slug = host.lower(), slug
    candidate.currency, candidate.our_price_minor = currency, price
    return candidate


RobotsFn = Callable[[str], Awaitable[bool]]


async def store_robots_allow(host: str) -> bool:
    """Whether robots.txt lets the declared crawler ask all three of this store's paths (the product list, the
    cart, the checkout link), for the User-Agent the requests carry. crawl_politeness caches robots.txt per host."""
    for path in (f"{STORE_API_PRODUCTS_PATH}?slug=x", STORE_API_CART_PATH, f"{WOO_CHECKOUT_LINK_PATH}?products=1:1"):
        if not await crawl_politeness.robots_allows(f"https://{host}{path}", user_agent=ROBOTS_TOKEN):
            return False
    return True


async def _ask(
    candidate: Candidate, outcome: Outcome, *, client: httpx.AsyncClient, lookup_fn: LookupFn,
    preflight_fn: PreflightFn, sleep: Sleep, retry_delay_s: float, click_id: str,
    robots_fn: RobotsFn, polite_stop: Callable[[str], Optional[str]],
) -> None:
    """Steps 2 and 3, with the retry rules of the module docstring. `polite_stop(host)`: did crawl_politeness
    keep back a request to this store or its www sibling ("robots" / "held"). Such an answer was never the
    store's: nothing more is asked and nothing is written."""
    host = candidate.storefront_host or ""
    try:
        allowed = await asyncio.wait_for(robots_fn(host), ROBOTS_WAIT_S)
    except asyncio.TimeoutError:
        outcome.polite = "robots_unread"
        return
    if not allowed:
        outcome.polite = "robots"
        return
    for attempt in range(1, MAX_ATTEMPTS + 1):
        outcome.attempts = attempt
        outcome.lookup = await lookup_fn(shop_domain=host, slug=candidate.slug, client=client)
        outcome.lookup_verdicts.append(outcome.lookup.verdict)
        outcome.polite = polite_stop(host)
        if outcome.polite:
            return
        again = (outcome.lookup.retryable and not outcome.lookup.throttled) or (
            outcome.lookup.verdict in LOOKUP_REFUSALS)  # a page that names no product: said twice, or not at all
        if again and attempt < MAX_ATTEMPTS:
            await sleep(retry_delay_s)
            continue
        break
    if outcome.lookup.verdict is not LookupVerdict.FOUND or outcome.lookup.product_type != "simple":
        return
    for attempt in range(1, MAX_ATTEMPTS + 1):
        outcome.attempts += 1
        outcome.result = await preflight_fn(
            shop_domain=host, product_id=outcome.lookup.product_id, click_id=click_id,
            expected_currency=candidate.currency, expected_price_minor=candidate.our_price_minor, quantity=1,
            client=client)
        outcome.polite = polite_stop(host)
        if outcome.polite:
            return
        r = outcome.result
        if r.retryable and not r.throttled and not r.guest_cart_maybe_created and attempt < MAX_ATTEMPTS:
            await sleep(retry_delay_s)
            continue
        break


def proof_fields(outcome: Outcome, prior: Optional[Mapping[str, Any]], now: datetime) -> Optional[Dict[str, Any]]:
    """The proof this outcome writes, or None (indefinite, or nothing to replace)."""
    c, lookup, r = outcome.candidate, outcome.lookup, outcome.result
    base = {"product_key": c.product_key, "sku_key": c.sku_key, "shop_host": c.storefront_host, "checked_at": now}
    if lookup is None or outcome.polite:
        return None
    if lookup.verdict in LOOKUP_REFUSALS:
        if not outcome.refusal_confirmed:
            return None  # one empty answer is not the page gone: keep the proof it had
        if prior is None:
            return None  # nothing to replace: the loader has no proof of this product either
        return {**base, "woo_product_id": str(prior["woo_product_id"]), "product_type": None,
                "verdict": LOOKUP_REFUSALS[lookup.verdict], "price_minor": None, "currency": None,
                "card_available": None}
    if lookup.verdict is not LookupVerdict.FOUND:
        return None
    if lookup.product_type != "simple":
        return {**base, "woo_product_id": lookup.product_id, "product_type": lookup.product_type,
                "verdict": Verdict.PRODUCT_TYPE_UNSUPPORTED.value, "price_minor": None, "currency": None,
                "card_available": None}
    if r is None or r.verdict not in DEFINITE_PREFLIGHT:
        return None
    return {**base, "woo_product_id": lookup.product_id, "product_type": r.product_type,
            "verdict": r.verdict.value, "price_minor": r.price_minor, "currency": r.currency,
            "card_available": r.card_available}


# ── the run ──────────────────────────────────────────────────────────────────────────────────


@dataclass
class RunSummary:
    gate_enabled: bool
    dry_run: bool
    plan: bool = False
    exit_code: int = EXIT_OK
    stores: int = 0
    products: int = 0
    skipped: int = 0
    asked: int = 0
    definite: int = 0
    indefinite: int = 0
    written: int = 0
    store_stopped: int = 0  # products not asked because their store was ended for the run (see counts)
    store_cap: int = 0
    store_errors: int = 0
    robots_refused: int = 0
    not_sent: int = 0
    budget_stopped: int = 0
    crashed: int = 0
    record_failures: int = 0
    guest_carts: int = 0
    requests: int = 0
    elapsed_s: float = 0.0
    counts: Dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None
    outcomes: List[Outcome] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        keys = ("gate_enabled", "dry_run", "plan", "exit_code", "stores", "products", "skipped", "asked", "definite",
                "indefinite", "written", "store_stopped", "store_cap", "store_errors", "robots_refused", "not_sent",
                "budget_stopped", "crashed", "record_failures", "guest_carts", "requests", "error")
        return {**{k: getattr(self, k) for k in keys}, "elapsed_s": round(self.elapsed_s, 1),
                "counts": dict(sorted(self.counts.items()))}


def _exit_code(s: RunSummary) -> int:
    if s.error:
        return EXIT_NOTHING_ASKED
    if s.record_failures or s.crashed or s.store_errors:
        return EXIT_RECORD_FAILED
    if s.budget_stopped:
        return EXIT_BUDGET
    if s.asked and s.indefinite / s.asked > INDEFINITE_ALARM_FRACTION:
        return EXIT_INDEFINITE
    return EXIT_OK


def outcome_line(o: Outcome) -> str:
    c = o.candidate
    return (f"{c.merchant_host:24} {c.product_key} status={o.status} skipped={c.skipped or '-'} "
            f"polite={o.polite or '-'} "
            f"lookup={o.lookup.verdict.value if o.lookup else '-'}({o.lookup.reason if o.lookup and o.lookup.reason else '-'}) "
            f"preflight={o.result.verdict.value if o.result else '-'}({o.result.reason if o.result and o.result.reason else '-'}) "
            f"attempts={o.attempts} cart={'Y' if o.result and o.result.guest_cart_maybe_created else 'n'} "
            f"written={o.written or '-'} recorded={'-' if o.recorded is None else ('Y' if o.recorded else 'FAILED')}")


def _emit_line(line: str) -> None:
    print(line, flush=True)


async def candidates_for(host: str, *, limit: int = CANDIDATE_ROWS_PER_STORE) -> List[Candidate]:
    from db.database import database  # noqa: PLC0415

    apex = host[4:] if host.startswith("www.") else host
    from services.seed_serving import seed_row_market_sql  # noqa: PLC0415

    rows = await database.fetch_all(_CANDIDATES_SQL.format(seed_market=seed_row_market_sql("e")), {
        "mirror": MIRROR_SOURCE_SYSTEM, "host": apex, "www_host": "www." + apex, "limit": int(limit)})
    return [Candidate(product_key=str(r["product_key"]), merchant_host=str(r["merchant_host"]),
                      market=str(r["seed_market"] or "").strip().upper()) for r in rows]


class PoliteTransport(httpx.AsyncBaseTransport):
    """Every request through services.crawl_politeness first (robots.txt for the exact URL, the host's interval
    and Crawl-delay, its Retry-After / backoff hold), then `inner`; every answer is fed back to its per-host
    backoff. robots.txt is matched on ROBOTS_TOKEN. A request it does not let out is answered LOCALLY with LOCAL_NOT_SENT_STATUS and never
    reaches `inner`, so the pacer below does not count it as a request. OUTERMOST: the polite wait comes before
    the run's own pacing slot, which is taken only by a request that will go out."""

    def __init__(self, inner: httpx.AsyncBaseTransport, *, max_wait: Optional[float] = None) -> None:
        self._inner = inner
        self._max_wait = POLITE_MAX_WAIT_S if max_wait is None else max_wait
        self.stops: Dict[str, str] = {}  # host -> "robots" | "held" | "robots_unread"
        self.not_sent = 0

    def stop(self, host: str) -> Optional[str]:
        sibling = host[4:] if host.startswith("www.") else f"www.{host}"
        return self.stops.get(host) or self.stops.get(sibling)

    def _local(self, request: httpx.Request, why: str) -> httpx.Response:
        return httpx.Response(LOCAL_NOT_SENT_STATUS, headers={"content-type": "text/plain"},
                              content=f"not sent: {why}".encode(), request=request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        try:
            # Bounded as a whole: the host's slot by max_wait, a first robots.txt read (a sibling host's, at a hop)
            # by ROBOTS_WAIT_S. A backstop: the lookup and the preflight already wait at most REQUEST_TIMEOUT_S for a
            # request (gate included), so through them a hung sibling robots.txt ends as their TRANSPORT_ERROR first.
            await asyncio.wait_for(
                crawl_politeness.before_request(url, user_agent=ROBOTS_TOKEN, max_wait=self._max_wait),
                self._max_wait + ROBOTS_WAIT_S)
        except asyncio.TimeoutError:
            self.not_sent += 1
            self.stops.setdefault(request.url.host, "robots_unread")
            return self._local(request, "robots_unread")
        except crawl_politeness.RobotsDisallowed:
            self.not_sent += 1
            self.stops.setdefault(request.url.host, "robots")
            return self._local(request, "robots")
        except crawl_politeness.CrawlPaced as exc:  # CrawlDelayTooLong and EdgePaced included
            self.not_sent += 1
            self.stops.setdefault(request.url.host, "held")
            return self._local(request, type(exc).__name__)
        response = await self._inner.handle_async_request(request)
        crawl_politeness.note_response(url, response.status_code, retry_after=response.headers.get("retry-after"),
                                       headers=response.headers)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class DeclaredAgentTransport(httpx.AsyncBaseTransport):
    """The robots.txt read's transport: the declared User-Agent on the request (crawl_politeness's own client would
    send the agent it MATCHES on, ROBOTS_TOKEN), then `inner`."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.headers["User-Agent"] = crawl_identity.DECLARED_USER_AGENT
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _default_inner_transport() -> httpx.AsyncBaseTransport:
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
    return crawl_identity.crawl_transport(httpx.AsyncHTTPTransport(proxy=proxy))


async def run(
    *,
    dry_run: bool = False,
    plan: bool = False,
    only: Optional[Sequence[str]] = None,
    budget_s: float = DEFAULT_BUDGET_S,
    concurrency: int = MAX_CONCURRENCY,
    min_interval_s: float = MIN_REQUEST_INTERVAL_S,
    retry_delay_s: float = RETRY_DELAY_S,
    products_per_store: int = MAX_PRODUCTS_PER_STORE,
    robots_fn: RobotsFn = store_robots_allow,
    lookup_fn: LookupFn = lookup_product_id,
    preflight_fn: PreflightFn = preflight,
    record_fn: Optional[RecordFn] = None,
    prior_fn: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
    present_fn: Optional[Callable[[], Awaitable[bool]]] = None,
    candidates_fn: Callable[..., Awaitable[List[Candidate]]] = candidates_for,
    our_side_fn: Callable[[Candidate], Awaitable[Candidate]] = our_side,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    robots_transport: Optional[Callable[[], httpx.AsyncBaseTransport]] = None,
    clock: Clock = time.monotonic,
    sleep: Sleep = asyncio.sleep,
    now_fn: Now = lambda: datetime.now(timezone.utc),
    environ: Optional[Mapping[str, str]] = None,
    emit: Optional[Callable[[str], None]] = None,
    stamp: Optional[str] = None,
) -> RunSummary:
    """One pass. Everything that touches the outside world is injectable (see the module docstring)."""
    import db.woo_checkout_link_proofs as woo_proofs  # noqa: PLC0415

    emit = emit or _emit_line
    summary = RunSummary(gate_enabled=gate_enabled(environ), dry_run=dry_run, plan=plan)
    if not plan and not summary.gate_enabled:
        logger.warning("woo checkout-link proofs are disabled (%s is not truthy): no store asked, nothing written",
                       GATE_ENV)
        return summary
    if not budget_s > 0:
        raise ValueError("budget_s must be positive")
    products_per_store = max(1, min(int(products_per_store), MAX_PRODUCTS_PER_STORE))
    try:
        hosts = store_hosts(environ)
        if only:
            wanted = {canonical_merchant_domain(h.strip().lower()) for h in only}
            hosts = [h for h in hosts if h in wanted]
            if not hosts:
                raise ValueError("--only names no listed store")
        if not await (present_fn or woo_proofs.table_present)():
            raise ValueError(f"{woo_proofs.TABLE} is absent: apply 315 with its kit first (this job never builds it)")
    except ValueError as exc:
        summary.error = str(exc)
        summary.exit_code = _exit_code(summary)
        logger.error("woo checkout-link proofs: %s", summary.error)
        return summary
    if len(hosts) > 1:  # the store order rotates by the day: a short budget does not starve the same stores
        start = now_fn().date().toordinal() % len(hosts)
        hosts = hosts[start:] + hosts[:start]
    summary.stores = len(hosts)
    recorder: Optional[RecordFn] = None if (dry_run or plan) else (record_fn or woo_proofs.upsert_proof)
    prior_reader = prior_fn or woo_proofs.fetch_proofs

    started = clock()
    deadline = started + float(budget_s)
    pacer = RequestPacer(min_interval_s, clock=clock, sleep=sleep)
    gate = asyncio.Semaphore(max(1, min(int(concurrency), MAX_CONCURRENCY)))
    stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    counter = {"n": 0}
    outcomes: List[Outcome] = []

    polite = PoliteTransport(PacedTransport(transport if transport is not None else _default_inner_transport(), pacer))
    store_errors = {"n": 0}
    # robots.txt reads: crawl_politeness's own client, given (per read, closed after it) the declared User-Agent, the
    # crawl transport and a slot of THIS run's pacer, so a robots read is paced and counted like any request.
    robots_inner = robots_transport or _default_inner_transport
    robots_factory = crawl_politeness.ROBOTS_TRANSPORT_FACTORY.set(
        lambda: DeclaredAgentTransport(PacedTransport(robots_inner(), pacer)))
    try:
        async with httpx.AsyncClient(transport=polite, timeout=REQUEST_TIMEOUT_S, follow_redirects=False) as client:

            async def one_store(host: str) -> None:
                async with gate:
                    try:
                        candidates = await candidates_fn(host, limit=CANDIDATE_ROWS_PER_STORE)
                    except Exception as exc:  # noqa: BLE001 - one store's read must not end the other stores
                        store_errors["n"] += 1
                        logger.error("woo proofs: could not read the products of %s: %s", host, type(exc).__name__)
                        emit(f"{host:24} STORE_ERROR {type(exc).__name__}")
                        return
                    stopped: Optional[str] = None
                    asked = 0
                    indefinite_in_a_row = 0
                    for candidate in candidates:
                        outcome = Outcome(candidate=candidate)
                        outcomes.append(outcome)
                        try:
                            await our_side_fn(candidate)
                            if candidate.skipped:
                                outcome.status = "skipped"
                            elif plan:
                                outcome.status = "planned"
                            elif stopped:
                                outcome.status = stopped
                            elif asked >= products_per_store:
                                outcome.status = "store_cap"
                            elif deadline - clock() < PRODUCT_RESERVE_S:
                                outcome.status = "budget_stopped"
                            else:
                                asked += 1
                                counter["n"] += 1
                                await _ask(candidate, outcome, client=client, lookup_fn=lookup_fn,
                                           preflight_fn=preflight_fn, sleep=sleep, retry_delay_s=retry_delay_s,
                                           click_id=click_id_for(stamp, counter["n"]), robots_fn=robots_fn,
                                           polite_stop=polite.stop)
                                outcome.status = "asked"
                                indefinite_in_a_row = indefinite_in_a_row + 1 if _indefinite(outcome) else 0
                                # The store is done for this run (its remaining products get no request):
                                if outcome.polite == "robots":
                                    stopped = "store_robots_disallowed"
                                elif outcome.polite == "robots_unread":
                                    stopped = "store_robots_unread"  # robots.txt not read within ROBOTS_WAIT_S
                                elif outcome.polite:
                                    stopped = "store_held"  # a Crawl-delay or backoff hold past POLITE_MAX_WAIT_S
                                elif outcome.throttled:
                                    stopped = "store_throttled"
                                elif indefinite_in_a_row >= MAX_INDEFINITE_IN_A_ROW:
                                    stopped = "store_unreadable"
                                await _write(outcome)
                        except Exception as exc:  # noqa: BLE001 - one product's bug must not stop the run
                            outcome.status, outcome.error = "crashed", type(exc).__name__
                            logger.error("woo proofs: %s %s raised %s", host, candidate.product_key, type(exc).__name__)
                        emit(outcome_line(outcome))

            async def _write(outcome: Outcome) -> None:
                c = outcome.candidate
                prior = None
                if outcome.refusal_confirmed and recorder is not None:
                    prior = next((p for p in await prior_reader(c.product_key) if p.get("sku_key") == c.sku_key), None)
                fields = proof_fields(outcome, prior, now_fn())
                if fields is None:
                    return
                outcome.written = fields["verdict"]
                if recorder is None:
                    return
                try:
                    await recorder(**fields)
                    outcome.recorded = True
                except Exception as exc:  # noqa: BLE001 - counted; the run goes on and exits non-zero
                    outcome.recorded, outcome.error = False, type(exc).__name__
                    logger.error("woo proofs: could not record %s: %s", c.product_key, type(exc).__name__)

            await asyncio.gather(*(one_store(h) for h in hosts))
    finally:
        crawl_politeness.ROBOTS_TRANSPORT_FACTORY.reset(robots_factory)

    summary.outcomes = outcomes
    summary.requests = len(pacer.starts)  # requests that went out (a polite refusal never reaches the pacer)
    summary.not_sent = polite.not_sent
    summary.store_errors = store_errors["n"]
    summary.elapsed_s = clock() - started
    for o in outcomes:
        summary.products += 1
        key = o.status.upper() if o.status != "asked" else (
            o.result.verdict.value if o.result else (o.lookup.verdict.value if o.lookup else "ASKED"))
        summary.counts[key] = summary.counts.get(key, 0) + 1
        if o.status == "skipped":
            summary.skipped += 1
        elif o.status.startswith("store_") and o.status != "store_cap":
            summary.store_stopped += 1
        elif o.status == "store_cap":
            summary.store_cap += 1
        elif o.status == "budget_stopped":
            summary.budget_stopped += 1
        elif o.status == "crashed":
            summary.crashed += 1
        elif o.status == "asked":
            summary.asked += 1
            summary.robots_refused += 1 if o.polite == "robots" else 0
            if o.written is not None:
                summary.definite += 1
            elif _indefinite(o):
                summary.indefinite += 1
            else:
                summary.definite += 1  # a definite answer with nothing to replace (a missing page, no proof)
        if o.result is not None and o.result.guest_cart_maybe_created:
            summary.guest_carts += 1
        if o.recorded:
            summary.written += 1
        if o.recorded is False:
            summary.record_failures += 1
    summary.exit_code = _exit_code(summary)
    return summary


def _indefinite(o: Outcome) -> bool:
    if o.polite:
        return True
    if o.result is not None:
        return o.result.verdict not in DEFINITE_PREFLIGHT
    if o.lookup is not None and o.lookup.verdict in LOOKUP_REFUSALS:
        return not o.refusal_confirmed
    return o.lookup is None or o.lookup.verdict is not LookupVerdict.FOUND


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────


async def _main_async(args: argparse.Namespace) -> RunSummary:
    from db.database import database  # noqa: PLC0415

    connected_here = not database.is_connected
    if connected_here:
        await database.connect()
    try:
        return await run(dry_run=args.dry_run, plan=args.plan, only=args.only, budget_s=args.budget_seconds)
    finally:
        if connected_here:
            await database.disconnect()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="ask the stores; write nothing (still makes carts)")
    mode.add_argument("--plan", action="store_true", help="read our catalog only; no store request")
    parser.add_argument("--only", action="append", default=None, metavar="HOST",
                        help="restrict to these listed stores (repeatable)")
    parser.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_S,
                        help=f"wall-clock budget (default {DEFAULT_BUDGET_S}s)")
    args = parser.parse_args(argv)
    if not args.budget_seconds > 0:
        parser.error("--budget-seconds must be positive")
    restore_logging = _cli_logging()
    try:
        summary = asyncio.run(_main_async(args))
        print("summary", json.dumps(summary.to_dict(), sort_keys=True), flush=True)
    finally:
        restore_logging()
    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
