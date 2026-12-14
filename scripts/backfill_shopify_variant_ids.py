#!/usr/bin/env python3
"""Backfill Shopify storefront evidence onto crawled seeds, from each storefront's `.js`.

Dry-run is the default. Pass --apply to write.

WHAT THIS PRODUCES, AND WHO CONSUMES IT. #1813 shipped the consumer first, deliberately:
`routes/agent_shop_gateway._external_seed_redirect_identity` now flips a crawl seed's
intake-lane label to a real `platform="shopify"` and prefills a cart permalink — but only
on explicit stored evidence, which nothing writes yet. This is that writer. Per seed it
stamps into `seed_data.snapshot`:

    storefront_platform        = "shopify"          <- proves the is_shopify gate's predicate
    storefront_platform_source = "products_js_v1"   <- provenance, so the claim is auditable
    variants[].shopify_variant_id                   <- the numeric id the permalink needs
    shopify_cart_proof                               <- same-fetch cart attestation, one of:
        * sole-variant (no `scope`): the live product has exactly one variant, the seed's;
        * `scope: named_variant`: the seed names ONE variant of a multi-variant product
          (services.shopify_variant_identity.named_cart_variant_id) and the live products.js
          lists it, available. Written from the SAME fetch; see `build_cart_proof`.
      JSON null when the fetch supports neither: that REVOKES any earlier proof.
    shopify_cart_variant_proofs[<id>]                <- each explicitly selectable variant's proof
    every proof also records the variant's live `available`, and `price_minor` + `currency` +
    `price_source` TOGETHER (or none): the market currency this fetch was verifiably read in, by
    THE CURRENCY RULE shared with the enrichment proof job (services/shopify_presentment.py: the
    request asks `?country=<seed market>`, carries no cookie, and the final response's
    `cart_currency` Set-Cookie must be the market's own currency). A store that sends no such
    cookie is priced from ONE `/products/<handle>.json` request instead (`json_live_prices`),
    only when a proof that could corroborate is about to be written. That is what lets a mirror
    proof corroborate a changed Reap price (services/reap_price_corroboration.py).

A successful `/products/<handle>.js` parse IS the proof of Shopify-ness: only Shopify serves
that endpoint in that shape. So the same fetch that recovers variant ids also establishes
the platform, and both are written together or not at all.

Measured 2026-08-21 on a 3,000-row sample of the serving corpus: 28.0% of rows carry a
variant with any id, while 42% of live products are multi-variant. A live probe recovered
numeric ids for 81 of 81 reachable Shopify PDPs, and the resulting permalink was verified
end to end into a real Shopify checkout page (see #1813).

WHERE IT WRITES. `seed_data.snapshot.variants` — the array the crawl cohort actually
authors (scripts/onboard_external_brand_from_crawl.py) and the one both consumer helpers
read. NOT top-level `variants`, which would shadow it for the serving readers.

DECISION LOGIC LIVES IN services/shopify_variant_identity AND IS TESTED WITHOUT I/O.
This file is selection, pacing, writes and the report. The SQL is exercised against a real
Postgres by tests/test_backfill_shopify_variant_ids_postgres.py, because three of this
script's four historical P0s were SQL semantics no Python-level test could see.

THE UNSCOPED SWEEP IS A ONE-SHOT OPS RUN, NOT A SCHEDULED JOB, DELIBERATELY. Do not add it to
infra/gcp/setup_scheduler.sh. The one scheduled caller is DOMAIN-SCOPED: jobs/reap_cart_proof_refresh.py
(`mirror` lane) calls `run()` one `--domain` at a time over the Tier B cart-link list, paging on
`next_cursor` (stored between runs), to keep the 7-day cart proofs fresh. It hands `run()` a client
that gates every fetch through `services.crawl_politeness` (Retry-After, per-host backoff, the
shared Shopify-edge pacer) and the run's IP-throttle breaker, and carries the per-store block count
across calls; nothing in this file changes for it. A HAND run of this script gets none of that. It is provisioned by the operator-run
infra/gcp/setup_reap_cart_proof_jobs.sh (Cloud Run Job `reap-cart-proof-mirror`), dry-run and paused
unless --enable.

RUN IT ON THE CRAWL SUBNET. prod egress is SPLIT, and an earlier version of this paragraph
said otherwise — it claimed one NAT covering all subnet ranges and concluded "until crawl
egress has its own subnet, this runs from an operator machine". All three claims are now
false against live prod:

    pivota-nat        subnet `default`        8.231.167.230   web, worker, gateway, proof-issuer
    pivota-crawl-nat  subnet `pivota-crawl`   34.82.199.35    catalog-intelligence

8.231.167.230 is the address given to Antom/Adyen for payment allowlisting, and it cannot be
rotated without a partner re-allowlisting cycle. Crawl traffic there would share both its IP
reputation and its NAT port pool with the payment path, and port exhaustion is per-IP, so a
burst crawl can starve payment egress even with clean reputation. Both NATs are now
LIST_OF_SUBNETWORKS, so the separation is real — but `scripts/ops/run_oneoff_job.sh`
hardcoded the default subnet until it grew a SUBNET override, which is why the old advice was
"use a laptop". Pass the override instead; a laptop is WORSE, because an office IP earns the
same Cloudflare block with no reserved address behind it.

PACING IS MEASURED, NOT DECORATIVE. On 2026-08-21, ~50 requests over 37 Cloudflare-fronted
domains in about a minute tripped a CROSS-DOMAIN, IP-level 429 lasting ~15 minutes,
including on domains that had answered 200 moments earlier. The cohort is ~100%
Cloudflare-fronted.

KNOWN INTERACTION, NOT HANDLED HERE: re-running scripts/onboard_external_brand_from_crawl.py
upserts `seed_data = COALESCE(...) || EXCLUDED.seed_data`, a SHALLOW merge that replaces the
whole `snapshot` object and therefore wipes everything this script stamps. Re-run this after
any onboarding pass over the same brand. Fixing that merge is onboarding's change to make.

USAGE — note SUBNET on every form that leaves this machine. A DRY RUN FETCHES TOO: `--apply`
gates the write, not the crawl, so an unpinned dry run bursts just as hard as a real one.

    # dry run, ONE seed (repeat --seed-id for more; eligibility rules still apply)
    SUBNET=pivota-crawl scripts/ops/run_oneoff_job.sh scripts/backfill_shopify_variant_ids.py \
        --seed-id epsv_38ad88d436c32e24ba7c6446 --domain judydoll.com --limit 1

    # dry run, one storefront, through the job runner (the normal path)
    SUBNET=pivota-crawl scripts/ops/run_oneoff_job.sh scripts/backfill_shopify_variant_ids.py \
        --domain genabelle.com --limit 5

    # apply, paced below the rate that tripped the 2026-08-21 block, resuming on a cursor
    SUBNET=pivota-crawl TASK_TIMEOUT=2400s \
    ENV_VARS="PIVOTA_ENV=production,DB_STATEMENT_TIMEOUT_SECONDS=30,DB_COMMAND_TIMEOUT_SECONDS=600,VARIANT_BACKFILL_GLOBAL_INTERVAL_S=1.5" \
    scripts/ops/run_oneoff_job.sh scripts/backfill_shopify_variant_ids.py \
        --limit 900 --after "$NEXT_CURSOR" --apply

ENV_VARS REPLACES the runner's defaults rather than adding to them, so re-list PIVOTA_ENV and
the DB timeouts whenever you set a pacing variable.

RESUME FROM THE DATABASE WHEN THE LOG IS GONE — BUT KNOW WHAT YOU GET. `next_cursor` below is
the real frontier: the last candidate WALKED, stamped or not. Prefer it. The problem is that the
runner reads a job's output from Cloud Logging, which drops lines, and a sweep that parsed the
cursor out of the log read a truncated report as a finished cohort and stopped with thousands of
rows left. When that happens the table can still get you moving again:

    SELECT max(id) FROM external_product_seeds
     WHERE status='active'
       AND seed_data->'snapshot'->>'storefront_platform_source' = 'products_js_v1';

THAT IS NOT THE FRONTIER. It is the last row successfully STAMPED, because this column is
written only by the UPDATE below and only when a variant actually matched. The two diverge
whenever a batch's tail produced no stamps, which is routine at a 6.7% dead-handle rate plus
every `no_confident_match`. So it is a conservative LOWER BOUND, and resuming from it re-fetches
that run's unproductive tail from the merchants a second time.

Two consequences worth stating plainly, because the second one loses rows:

  * If the unstampable tail is ever as long as `--limit`, the value stops advancing and the
    sweep re-crawls one dead window forever — the exact pathology `--after` was added to end
    (see the ORDER BY comment: four consecutive runs, same three dead rows, zero stamped). A
    driver using this query MUST stop when the value fails to advance rather than loop.
  * It is only valid if nothing has stamped AHEAD of the sweep. A `--domain ... --apply` pass
    stamps rows anywhere in the id space, so `max(id)` can land past rows the sweep never
    walked and skip them silently. Do not interleave a domain-scoped apply with a cursor sweep.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db.database import database  # noqa: E402
from db.reap_agentic_ledger import amount_minor_or_none  # noqa: E402
from services.crawl_identity import DECLARED_USER_AGENT  # noqa: E402
from services.shopify_presentment import (  # noqa: E402
    market_currency,
    market_read_currency,
    no_cookie_client,
    products_js_price_minor,
)
from services.shopify_variant_identity import (  # noqa: E402
    CART_PROOF_SCOPE_NAMED,
    CART_PROOF_SCOPE_SOLE,
    MAX_VARIANT_TITLE,  # noqa: F401  (re-exported: the cap this script's proofs are written at)
    _numeric_id,
    clean_variant_title,
    named_cart_variant_id,
    parse_product_js,
    product_js_url,
    stamp_variant_ids,
)

# Matches services/external_offers_service.DEFAULT_UA: a probe that identifies itself the
# same way the crawler does keeps "does this domain block us" answerable from one signal.
USER_AGENT = os.getenv("EXTERNAL_OFFER_USER_AGENT") or DECLARED_USER_AGENT

GLOBAL_MIN_INTERVAL_S = float(os.getenv("VARIANT_BACKFILL_GLOBAL_INTERVAL_S", "1.0"))
PER_DOMAIN_MIN_GAP_S = float(os.getenv("VARIANT_BACKFILL_DOMAIN_GAP_S", "3.0"))
REQUEST_TIMEOUT_S = float(os.getenv("VARIANT_BACKFILL_TIMEOUT_S", "20"))
CONSECUTIVE_BLOCK_ABORT = int(os.getenv("VARIANT_BACKFILL_ABORT_AFTER_BLOCKS", "8"))
# Every shape a bot block actually takes, not only the 429 observed on 2026-08-21. A
# Cloudflare block is commonly 403, or 200 + a challenge page.
#
# `not_json` is NEITHER a block nor a clean outcome, and it is handled as a third thing.
# It conflates a Cloudflare challenge page with a THEMED SOFT-404 — a dead product handle
# rendering the shop's 404 page with status 200. Same bytes to us, opposite facts. Treating
# it as a BLOCK aborted the whole sweep on one brand's rot; treating it as CLEAN reset the
# consecutive-block counter and re-opened the exact hole the `error:*` rule closed (measured
# round 6: a 403/challenge alternating stream ran 22 requests into a live IP block without
# aborting). So it is NEUTRAL — it neither aborts nor resets — and it is counted into
# `most_blocked_domains`, which an earlier version of this comment claimed and the code did
# not do.
#
# `error:*` IS here, via the prefix check below: an IP-level block usually presents as 403s
# INTERLEAVED with connection resets, and treating a reset as "not a block" reset the counter
# on every other request — 40 requests into a live block without aborting, measured.
BLOCK_OUTCOMES = frozenset({"rate_limited", "http_403", "http_503", "http_502", "http_520", "http_521"})


def _is_block(outcome: str) -> bool:
    return outcome in BLOCK_OUTCOMES or outcome.startswith("error:")

STOREFRONT_PLATFORM = "shopify"
STOREFRONT_PLATFORM_SOURCE = "products_js_v1"

# --------------------------------------------------------------------------------------
# SQL. Hoisted so the statements are assertable AND executable by the Postgres gate.
#
# EVERY jsonb ACCESSOR THAT CAN RAISE IS CASE-WRAPPED. `jsonb_array_length` and
# `jsonb_array_elements` raise on a non-array, and a sibling `jsonb_typeof(...) = 'array'`
# qual does NOT protect them: Postgres reorders quals freely, and an EXPLAIN on this very
# query put the array function FIRST. A single malformed row then aborted the whole run with
# "cannot get array length of a non-array". A CASE wrap is evaluated as one expression, so
# the guard cannot be separated from the thing it guards. This is the pattern the repo
# already uses at routes/agent_shop_gateway.py:3998-4003.
_SNAPSHOT_VARIANTS_SAFE = (
    "CASE WHEN jsonb_typeof(seed_data->'snapshot'->'variants') = 'array' "
    "THEN seed_data->'snapshot'->'variants' ELSE '[]'::jsonb END"
)

SELECT_CANDIDATES_SQL = f"""
    SELECT id, domain, market, canonical_url, destination_url, seed_data, updated_at
    FROM external_product_seeds
    WHERE status = 'active'
      -- asyncpg hands JSONB back as a dict OR a JSON string depending on codec; a row that
      -- arrives as a string must never be merged into (it would be replaced wholesale).
      AND jsonb_typeof(seed_data) = 'object'
      -- NULLIF, not COALESCE alone: canonical_url = '' is not NULL, so COALESCE kept the
      -- empty string and dropped rows whose destination_url was perfectly good.
      AND COALESCE(NULLIF(canonical_url, ''), destination_url) ~ '/products/'
      AND jsonb_array_length({_SNAPSHOT_VARIANTS_SAFE}) > 0
      -- Unstamped variants need recovery; a sole stamped row without cart proof needs
      -- same-fetch proof; a row with proof is revisited to refresh or revoke it.
      -- NAMED-VARIANT SEEDS ARE ALREADY IN HERE, by construction, not by a new clause:
      -- `named_cart_variant_id` names a variant only from a snapshot of exactly ONE entry
      -- (a 2+ entry snapshot names nothing), so every seed that can carry a named proof is
      -- either unstamped (clause 1), single-entry without a proof key (clause 2), or holds a
      -- proof key -- including the JSON null a revocation writes (clause 3).
      -- tests/test_backfill_shopify_variant_ids_postgres.py pins all three shapes.
      AND (EXISTS (
            SELECT 1 FROM jsonb_array_elements({_SNAPSHOT_VARIANTS_SAFE}) AS v
            -- NUMERIC, not merely non-empty. A live writer lands unvalidated variant keys
            -- here (recover_seed_data_from_catalog_extract -> seed_data_writer), and junk like
            -- `true` would otherwise mark the row covered and retire it from the backfill
            -- permanently — unrepairable, and useless to the consumer, which requires numeric.
            WHERE COALESCE(v->>'shopify_variant_id', '') !~ '^[0-9]+$'
          )
          OR (jsonb_array_length({_SNAPSHOT_VARIANTS_SAFE}) = 1
              AND NOT (seed_data->'snapshot' ? 'shopify_cart_proof'))
          OR seed_data->'snapshot' ? 'shopify_cart_proof'
          OR jsonb_array_length({_SNAPSHOT_VARIANTS_SAFE}) > 1)
      {{domain_clause}}
      {{seed_clause}}
      {{cursor_clause}}
    -- ORDER BY id + a CURSOR, because eligibility alone is not progress. A row that can never
    -- be stamped — a dead handle (6.7% of a live sample), or any `no_confident_match` — stays
    -- eligible forever and sorts to the front, so a plain `ORDER BY id LIMIT n` re-fetched the
    -- identical unproductive prefix on every run and never reached row n+1. Measured: four
    -- consecutive runs, same three dead rows, zero stamped. `--after` pages past them; the run
    -- reports `next_cursor` so a sweep can be resumed rather than restarted.
    ORDER BY id
    LIMIT :limit
"""

# jsonb_set on the variant, platform and cart-proof paths in one statement.
# `updated_at` is deliberately NOT bumped — get_last_extracted_at falls back to it, feeding
# the 7-day stale_snapshot BLOCKER, and a variants-only .js fetch is not an extraction
# event. The optimistic guard makes this safe against the refresh job, which rewrites the
# same document. RETURNING because databases.execute() is fetchval and yields None for a
# non-RETURNING UPDATE either way — without it every successful write read as a conflict.
STAMP_UPDATE_SQL = """
    UPDATE external_product_seeds
    SET seed_data = jsonb_set(jsonb_set(
            jsonb_set(
                jsonb_set(
                    jsonb_set(seed_data, '{snapshot,variants}', CAST(:variants AS jsonb), true),
                    '{snapshot,storefront_platform}', to_jsonb(CAST(:platform AS text)), true
                ),
                '{snapshot,storefront_platform_source}', to_jsonb(CAST(:platform_source AS text)), true
            ),
            '{snapshot,shopify_cart_proof}', CAST(:cart_proof AS jsonb), true
        ), '{snapshot,shopify_cart_variant_proofs}', CAST(:variant_proofs AS jsonb), true)
    WHERE id = :id
      -- THE LOAD-BEARING GUARD IS THE SNAPSHOT ONE (mutation-verified: dropping it is the
      -- only one of these that turns a refusal into a raise). `jsonb_set` on a scalar raises
      -- "cannot set path in scalar", which would abort a sweep mid-run instead of skipping
      -- one row. The seed_data typeof check below is redundant given it — `->` on a scalar
      -- yields NULL — and is kept only as a cheap statement of intent; do not mistake it for
      -- the protection.
      AND jsonb_typeof(seed_data->'snapshot') = 'object'
      AND jsonb_typeof(seed_data) = 'object'
      AND updated_at IS NOT DISTINCT FROM :updated_at
    RETURNING id
"""


class Pacer:
    """One global spigot plus a per-domain floor."""

    def __init__(self) -> None:
        self._last_global = 0.0
        self._last_by_domain: Dict[str, float] = defaultdict(float)

    async def wait(self, domain: str) -> None:
        now = time.monotonic()
        delay = max(
            GLOBAL_MIN_INTERVAL_S - (now - self._last_global),
            PER_DOMAIN_MIN_GAP_S - (now - self._last_by_domain[domain]),
            0.0,
        )
        if delay > 0:
            await asyncio.sleep(delay)
        stamp = time.monotonic()
        self._last_global = stamp
        self._last_by_domain[domain] = stamp


async def select_candidates(
    limit: int, domain: Optional[str], after: Optional[str] = None,
    seed_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    values: Dict[str, Any] = {"limit": max(1, int(limit))}
    seed_clause = ""
    if seed_ids:
        # TARGETING, not widening: `--seed-id` ANDs onto every eligibility rule above, so a named
        # seed that is not a candidate (inactive, no product URL, nothing to prove) is still not
        # selected. One bound parameter per id -- never an interpolated value.
        ids = list(dict.fromkeys(str(seed_id) for seed_id in seed_ids))
        seed_clause = "AND id IN (" + ", ".join(f":seed_id_{i}" for i in range(len(ids))) + ")"
        values.update({f"seed_id_{i}": seed_id for i, seed_id in enumerate(ids)})
    cursor_clause = ""
    if after:
        cursor_clause = "AND id > :after"
        values["after"] = after
    domain_clause = ""
    if domain:
        # Suffix match with a leading dot OR exact, so `--domain brand.com` covers
        # www.brand.com and shop.brand.com but never notbrand.com. LIKE metacharacters in
        # the operand are escaped; a domain containing % or _ is not a real host, but an
        # unescaped one would silently widen the cohort.
        domain_clause = "AND (domain = :domain_exact OR domain LIKE :domain_suffix ESCAPE '\\')"
        safe = str(domain).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        values["domain_exact"] = domain
        values["domain_suffix"] = f"%.{safe}"
    rows = await database.fetch_all(
        SELECT_CANDIDATES_SQL.format(
            domain_clause=domain_clause, seed_clause=seed_clause, cursor_clause=cursor_clause,
        ),
        values,
    )
    return [dict(r) for r in rows or []]


def snapshot_variants(seed_data: Any) -> Tuple[List[Dict[str, Any]], bool]:
    """(dict entries, well_formed). `well_formed` is False when the array holds a non-dict.

    The filtered list becomes the ENTIRE new array, so a scalar sitting in it would be
    silently DELETED by a write that claims only to stamp an id — the same class as the
    document-destruction blocker, one level down. The caller skips such rows.
    """
    if not isinstance(seed_data, dict):
        return [], False
    snapshot = seed_data.get("snapshot")
    if not isinstance(snapshot, dict):
        return [], False
    raw = snapshot.get("variants")
    if not isinstance(raw, list):
        return [], False
    entries = [v for v in raw if isinstance(v, dict)]
    return entries, len(entries) == len(raw)


def seed_data_of(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """None means "unreadable — skip", never "empty, safe to replace"."""
    raw = row.get("seed_data")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


async def fetch_product_js(client: Any, url: str) -> Tuple[Optional[Any], str]:
    """Return (payload, outcome); `fetch_product_js_read` without the currency evidence. Kept
    as-is because jobs/reap_cart_proof_refresh.py classifies its gated answers with it."""
    payload, outcome, _cookies = await fetch_product_js_read(client, url)
    return payload, outcome


async def fetch_product_js_read(
    client: Any, url: str,
) -> Tuple[Optional[Any], str, Tuple[str, ...]]:
    """Return (payload, outcome, set_cookies). Never raises — an unreachable page is data, not an error.

    `set_cookies` are the FINAL response's Set-Cookie headers (an httpx response after redirects
    is the final one), the evidence `market_read_currency` reads the presentment currency from;
    () for anything but an `ok` outcome.

    Outcomes are CLASSIFIED, not lumped: `rate_limited`/`http_403` mean our IP, `dead_handle`
    means the seed's URL is gone (6.7% of a live sample), `not_json` is the themed soft-404
    served as 200. They need different responses.
    """
    try:
        resp = await client.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=REQUEST_TIMEOUT_S,
            follow_redirects=True,
        )
    except Exception as exc:  # noqa: BLE001 - classified, not swallowed
        return None, f"error:{type(exc).__name__}", ()
    if resp.status_code == 429:
        return None, "rate_limited", ()
    if resp.status_code in (404, 410):
        return None, "dead_handle", ()
    if resp.status_code >= 400:
        return None, f"http_{resp.status_code}", ()
    ctype = (resp.headers.get("content-type") or "").lower()
    if "json" not in ctype and "javascript" not in ctype:
        return None, "not_json", ()
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        return None, "unparseable", ()
    return payload, "ok", _set_cookie_headers(resp.headers)


def _set_cookie_headers(headers: Any) -> Tuple[str, ...]:
    """Every Set-Cookie header of one response (httpx `get_list`; a plain mapping folds repeated
    headers into one, so it cannot be read honestly and yields none -- no currency evidence)."""
    get_list = getattr(headers, "get_list", None)
    if get_list is None:
        return ()
    return tuple(value for value in get_list("set-cookie") if isinstance(value, str))


def fetch_url_for_market(js_url: str, market: Any) -> str:
    """The URL actually requested: `js_url` plus `?country=<market>` when the purchase lane knows
    the market's currency, so a multi-currency store presents it where it can (THE CURRENCY RULE,
    services/shopify_presentment.py). The proof still RECORDS `js_url`: the shared fetch rule
    binds a proof to the seed's own product URL + `.js`, and the query steers presentment only
    (the payload lists the same product and variants). `js_url` never carries a query
    (`product_js_url` drops it)."""
    code = str(market or "").strip().upper()
    return f"{js_url}?country={code}" if market_currency(code) else js_url


#: Where a proof's price was read. The `.js` itself when its response carried a verified
#: `cart_currency` cookie; else `/products/<handle>.json`, whose variants name their own
#: `price_currency` in the same response (`json_live_prices`).
PRICE_SOURCE_JS = "products_js_v1"
PRICE_SOURCE_JSON = "products_json_v1"

#: {variant id: (price_minor, currency, price_source)} -- the live prices one fetch read, each in
#: ISO minor units of the market currency it was VERIFIABLY read in.
LivePrices = Dict[str, Tuple[int, str, str]]


def js_live_prices(payload: Any, currency: Optional[str]) -> LivePrices:
    """The `.js` response's own prices, in `currency` -- the market currency its `cart_currency`
    cookie verified (`market_read_currency`), or None for no prices. `.js` is x100 for every
    currency (`products_js_price_minor`), so JPY 2,200 is 2200, not 220000."""
    prices: LivePrices = {}
    raw = payload.get("variants") if isinstance(payload, dict) and currency else None
    if _has_repeated_variant_id(raw):
        # Shopify never repeats a variant id. A payload that does cannot say WHICH entry's price
        # belongs to the variant the proof's identity and availability were read from.
        return {}
    for entry in raw if isinstance(raw, list) else []:
        vid = _numeric_id(entry.get("id")) if isinstance(entry, dict) else None
        minor = products_js_price_minor(entry.get("price"), currency) if vid else None
        if vid and minor is not None:
            prices[vid] = (minor, currency, PRICE_SOURCE_JS)
    return prices


def product_json_url(js_url: str) -> str:
    """`.../products/<handle>.js` -> `.../products/<handle>.json` (the classic product JSON)."""
    return js_url[: -len(".js")] + ".json"


def json_live_prices(json_payload: Any, js_payload: Any, market: Any) -> Tuple[LivePrices, Optional[str]]:
    """`(prices, None)` from a `/products/<handle>.json` response, or `({}, problem)`.

    THE FALLBACK FOR A STORE THAT SENDS NO `cart_currency` COOKIE (measured 2026-10-08:
    judydoll.com sets only `_shopify_essential`/analytics/marketing). The classic product JSON
    names each variant's `price_currency` IN THE SAME RESPONSE as its `price`, and it follows the
    presentment currency (tartecosmetics.com `?country=US` 32.00 USD, `?country=GB` 29.00 GBP,
    each equal to that response's own cookie). It carries no `available`, so the `.js` stays the
    proof of identity and availability; this only prices it.

    It must be THE SAME PRODUCT as the `.js` answer (product id and handle equal), or nothing
    is read. A variant counts only when its `price_currency` is exactly the market's currency and
    its `price` is a major-unit string the ledger converter accepts (refused, never rounded)."""
    expected = market_currency(market)
    if expected is None:
        return {}, "market_unknown"
    product = json_payload.get("product") if isinstance(json_payload, dict) else None
    if not isinstance(product, dict) or not isinstance(js_payload, dict):
        return {}, "json_malformed"
    if (product.get("handle") != js_payload.get("handle")
            or not _shopify_int_id(product.get("id"))
            or product.get("id") != js_payload.get("id")):
        return {}, "json_other_product"
    variants = product.get("variants")
    if not isinstance(variants, list) or _has_repeated_variant_id(variants):
        return {}, "json_malformed"
    prices: LivePrices = {}
    currencies = set()
    for entry in variants:
        if not isinstance(entry, dict):
            continue
        vid = str(entry["id"]) if _shopify_int_id(entry.get("id")) else None
        currency = entry.get("price_currency")
        currencies.add(currency)
        price = entry.get("price")
        if not vid or currency != expected or not isinstance(price, str):
            continue
        try:
            minor = amount_minor_or_none(Decimal(price.strip()), currency)
        except (InvalidOperation, ValueError):
            minor = None
        if minor is not None:
            prices[vid] = (minor, currency, PRICE_SOURCE_JSON)
    if prices:
        return prices, None
    return {}, ("json_currency_not_market" if currencies and expected not in currencies else "json_price_unreadable")


def _has_repeated_variant_id(raw: Any) -> bool:
    """Whether any variant id appears twice (compared as its numeric string, so 7 and "7" clash)."""
    ids = [_numeric_id(entry.get("id")) for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []
    ids = [vid for vid in ids if vid]
    return len(ids) != len(set(ids))


def _shopify_int_id(value: Any) -> bool:
    """A Shopify id as the storefront sends it: a positive JSON integer (never a bool or a string)."""
    return type(value) is int and value > 0


def _priced(variant_id: Optional[str], live_prices: Optional[LivePrices]) -> Dict[str, Any]:
    """`price_minor`, `currency` and `price_source`, WRITTEN TOGETHER OR ALL None.

    With no verified market currency there is no price: a number without the currency it was
    read in is exactly what services/reap_price_corroboration.py refuses to trust, so it is not
    written at all."""
    found = (live_prices or {}).get(str(variant_id or ""))
    if found is None:
        return {"price_minor": None, "currency": None, "price_source": None}
    minor, currency, source = found
    return {"price_minor": minor, "currency": currency, "price_source": source}


def _has_available_proof(cart_proof: Optional[Dict[str, Any]], variant_proofs: Dict[str, Dict[str, Any]]) -> bool:
    """Whether any proof this fetch would write says `available: true` -- the only kind a price
    could make corroborate (services/reap_price_corroboration.mirror_unit_price)."""
    return any(isinstance(p, dict) and p.get("available") is True
               for p in [cart_proof, *variant_proofs.values()])


def _live_available(raw_variant: Optional[Dict[str, Any]]) -> Optional[bool]:
    """The live entry's own `available`, only when it is a JSON boolean."""
    value = raw_variant.get("available") if isinstance(raw_variant, dict) else None
    return value if type(value) is bool else None


def _raw_live_variant(raw_live: Any, variant_id: str) -> Optional[Dict[str, Any]]:
    """The products.js entry, AS SERVED, whose numeric id is `variant_id` (the first; the callers
    have already required it to be unique), or None."""
    for raw in raw_live if isinstance(raw_live, list) else []:
        if isinstance(raw, dict) and _numeric_id(raw.get("id")) == variant_id:
            return raw
    return None


def _live_title(raw_variant: Optional[Dict[str, Any]]) -> Optional[str]:
    """The live storefront's own title for the proven variant ("07 BURGUNDY INK"), for DISPLAY:
    the buyer never picks the shade on this lane, so the purchase must say which one it buys.
    Read by nothing that decides what is bought. Merchant-typed, so it goes through the same
    `clean_variant_title` the reader applies (controls, bidi and zero-width out; capped at
    `MAX_VARIANT_TITLE` code points).

    Read from the RAW entry, not from `parse_product_js`'s output: the parser `str()`s the title
    for label matching, which would turn a non-string title (7, a dict) into text. A title that
    is not a string is no title."""
    return clean_variant_title(raw_variant.get("title")) if isinstance(raw_variant, dict) else None


def build_cart_proof(
    seed_data: Dict[str, Any], new_variants: List[Dict[str, Any]], payload: Any,
    live: List[Dict[str, Any]], *, js_url: str, page_url: Optional[str], shop_host: str,
    checked_at: datetime, live_prices: Optional[LivePrices] = None,
) -> Optional[Dict[str, Any]]:
    """The `snapshot.shopify_cart_proof` ONE products.js fetch supports, or None (= revoke).

    PURE, and the only place a proof is authored, so the tests drive exactly what is written.

    1. THE SOLE-VARIANT PROOF: the live product has exactly one variant and it is the seed's one
       (now stamped) entry. No `scope` key; its keys are what they always were, plus the
       display-only `variant_title` (no verifier reads it).
       It is tried FIRST, so a fetch that supports it can never write the weaker named proof.
    2. ELSE THE NAMED-VARIANT PROOF: the seed names ONE variant
       (`services.shopify_variant_identity.named_cart_variant_id`, over the variants as they will
       be written and the same product URL the fetch was derived from), that variant appears
       EXACTLY once in the live payload, and it is `available`. Records the live count and price
       for audit, and the live `variant_title` for display; none of the three is a gate.
    3. ELSE None, which the caller writes as JSON null: a prior proof whose variant has vanished,
       gone unavailable, or is no longer the one the seed names is REVOKED by the same fetch.

    PRICE AND CURRENCY (both scopes). `live_prices` are the prices this fetch read in a verified
    market currency (`js_live_prices` / `json_live_prices`), or None. Each proof carries
    `price_minor`, `currency` and `price_source` from `_priced` (all set, or all None), and its
    variant's live `available`. Those are what let a mirror proof CORROBORATE a changed Reap price
    (services/reap_price_corroboration.mirror_unit_price); none of them gates the cart identity.
    """
    raw_live = payload.get("variants") if isinstance(payload, dict) else None
    live_count = len(raw_live) if isinstance(raw_live, list) else 0
    stamp = checked_at.isoformat()
    if (
        live_count == 1 and len(live) == 1 and len(new_variants) == 1
        and new_variants[0].get("shopify_variant_id") == live[0]["shopify_variant_id"]
    ):
        raw_sole = _raw_live_variant(raw_live, live[0]["shopify_variant_id"])
        return {
            "source": STOREFRONT_PLATFORM_SOURCE,
            "product_js_url": js_url,
            "live_variant_count": 1,
            "variant_id": live[0]["shopify_variant_id"],
            "variant_title": _live_title(raw_sole),
            "available": _live_available(raw_sole),
            **_priced(live[0]["shopify_variant_id"], live_prices),
            "checked_at": stamp,
        }
    stamped_seed = {**seed_data, "snapshot": {**(seed_data.get("snapshot") or {}),
                                              "variants": new_variants}}
    named = named_cart_variant_id(stamped_seed, product_urls=[page_url], shop_domain=shop_host)
    if not named:
        return None
    hits = [item for item in live if item.get("shopify_variant_id") == named]
    if len(hits) != 1 or hits[0].get("available") is not True:
        return None
    raw_hit = _raw_live_variant(raw_live, named)
    return {
        "source": STOREFRONT_PLATFORM_SOURCE,
        "scope": CART_PROOF_SCOPE_NAMED,
        "product_js_url": js_url,
        "variant_id": named,
        "variant_title": _live_title(raw_hit),
        "available": True,
        "live_variant_count": live_count,
        **_priced(named, live_prices),
        "checked_at": stamp,
    }


def build_selected_variant_proofs(
    new_variants: List[Dict[str, Any]], payload: Any, *, js_url: str, checked_at: datetime,
    live_prices: Optional[LivePrices] = None,
) -> Dict[str, Dict[str, Any]]:
    """Prove each explicitly selectable variant from ONE complete product.js response.

    No fetches or prices are invented. A bad/full-list ambiguity revokes every
    prior selector proof; a removed, unavailable or contradictory entry gets none.
    Each proof carries `price_minor` + `currency` + `price_source` exactly as `build_cart_proof`
    does (`_priced`).
    """
    path = urlparse(js_url).path
    expected_handle = path[len("/products/"):-3] if path.startswith("/products/") and path.endswith(".js") else None
    if not expected_handle or not isinstance(payload, dict) or payload.get("handle") != expected_handle:
        return {}
    raw = payload.get("variants")
    if not isinstance(raw, list) or len(raw) < 2 or len(raw) >= 100:
        return {}
    ids = [str(v.get("id") or "") if isinstance(v, dict) else "" for v in raw]
    if any(not vid.isascii() or not vid.isdigit() or int(vid) < 1 for vid in ids) or len(set(ids)) != len(ids):
        return {}
    if any(type(v.get("available")) is not bool for v in raw):
        return {}
    result = {}
    for entry in new_variants:
        vid = str(entry.get("shopify_variant_id") or "")
        if vid not in ids or sum(str(v.get("shopify_variant_id") or "") == vid for v in new_variants) != 1:
            continue
        if any(str(entry.get(k)) != vid for k in ("variant_id", "id") if entry.get(k) is not None and str(entry.get(k)).isdigit()):
            continue
        hit = raw[ids.index(vid)]
        if hit["available"] is not True:
            continue
        result[vid] = {"source": STOREFRONT_PLATFORM_SOURCE, "scope": "buyer_selected_variant",
            "product_js_url": js_url, "variant_id": vid, "available": True,
            "live_variant_count": len(raw), "variant_title": _live_title(hit),
            **_priced(vid, live_prices),
            "checked_at": checked_at.isoformat()}
    return result


async def run(
    limit: int, domain: Optional[str], apply: bool, client: Any, after: Optional[str] = None,
    seed_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    rows = await select_candidates(limit=limit, domain=domain, after=after, seed_ids=seed_ids)
    pacer = Pacer()
    outcomes: Counter = Counter()
    reasons: Counter = Counter()
    per_domain_blocks: Counter = Counter()
    proof_scopes: Counter = Counter()
    proof_currency: Counter = Counter()
    json_fetches: Counter = Counter()
    stamped_total = 0
    changed_rows = 0
    conflicts = 0
    consecutive_blocks = 0
    aborted = False
    abort_after_row = False
    json_blocked_hosts: set = set()

    for row in rows:
        if abort_after_row:
            aborted = True
            break
        seed_data = seed_data_of(row)
        if seed_data is None:
            outcomes["unreadable_seed_data"] += 1
            continue
        variants, well_formed = snapshot_variants(seed_data)
        if not variants:
            outcomes["no_snapshot_variants"] += 1
            continue
        if not well_formed:
            outcomes["malformed_variant_element"] += 1
            continue

        page_url = row.get("canonical_url") or row.get("destination_url")
        js_url = product_js_url(page_url)
        if not js_url:
            outcomes["not_a_shopify_product_url"] += 1
            continue

        host = urlparse(js_url).hostname or (row.get("domain") or "unknown")
        if domain and not (host == domain or host.endswith(f".{domain}")):
            # `--domain` filters the domain COLUMN, but the fetch host comes from
            # canonical_url and the two can disagree. The rollout plan ("one --domain at
            # --limit 5") and the shared-NAT blast-radius argument both assume --domain
            # bounds which hosts are contacted, so it has to bound them here too.
            outcomes["host_outside_domain_filter"] += 1
            continue
        await pacer.wait(host)
        payload, outcome, set_cookies = await fetch_product_js_read(
            client, fetch_url_for_market(js_url, row.get("market")))
        outcomes[outcome] += 1

        if _is_block(outcome):
            consecutive_blocks += 1
            per_domain_blocks[host] += 1
            if consecutive_blocks >= CONSECUTIVE_BLOCK_ABORT:
                aborted = True
                break
            continue
        if outcome == "not_json":
            # Ambiguous: a challenge page and a themed soft-404 are indistinguishable here.
            # Recorded per-domain so a brand that only ever answers this is visible, but it
            # must not RESET the streak — a block that alternates 403 with a challenge page
            # would otherwise never reach the threshold.
            per_domain_blocks[host] += 1
            continue
        consecutive_blocks = 0
        if outcome != "ok":
            continue

        live = parse_product_js(payload)
        new_variants, report = stamp_variant_ids(variants, live)
        reasons[report["reason"]] += 1
        checked_at = datetime.now(timezone.utc)
        read_currency, currency_problem = market_read_currency(set_cookies, row.get("market"))
        live_prices = js_live_prices(payload, read_currency)
        evidence = f"cookie:{read_currency}" if read_currency else currency_problem

        def _proofs(prices: LivePrices) -> Tuple[Optional[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
            return (
                build_cart_proof(seed_data, new_variants, payload, live, js_url=js_url, page_url=page_url,
                                 shop_host=host, checked_at=checked_at, live_prices=prices),
                build_selected_variant_proofs(new_variants, payload, js_url=js_url, checked_at=checked_at,
                                              live_prices=prices),
            )

        cart_proof, variant_proofs = _proofs(live_prices)
        if (currency_problem == "cookie_absent" and _has_available_proof(cart_proof, variant_proofs)
                and host in json_blocked_hosts):
            # This store already blocked a .json request this run: do not ask it again.
            evidence = "json_skipped_after_block"
        elif currency_problem == "cookie_absent" and _has_available_proof(cart_proof, variant_proofs):
            # THE .json FALLBACK (`json_live_prices`): only for a store that sent no currency
            # cookie, and only when a proof that could corroborate is about to be written. Paced
            # and sent like the `.js` (the refresh job's client gates it the same way).
            await pacer.wait(host)
            json_payload, json_outcome, _json_cookies = await fetch_product_js_read(
                client, fetch_url_for_market(product_json_url(js_url), row.get("market")))
            json_fetches[json_outcome] += 1
            if _is_block(json_outcome) or json_outcome == "not_json":
                # A .json block is a block of THIS store, counted exactly like a .js one (the streak,
                # the per-domain table, the abort). The row is still written -- its proof is valid,
                # only unpriced -- and the run stops before the next row if the streak is reached.
                per_domain_blocks[host] += 1
                json_blocked_hosts.add(host)
                if json_outcome != "not_json":
                    consecutive_blocks += 1
                    abort_after_row = consecutive_blocks >= CONSECUTIVE_BLOCK_ABORT
            if json_outcome == "ok":
                json_prices, json_problem = json_live_prices(json_payload, payload, row.get("market"))
                if json_prices:
                    cart_proof, variant_proofs = _proofs(json_prices)
                    evidence = "json"
                else:
                    evidence = json_problem
            else:
                evidence = f"json_{json_outcome}"
        if evidence in ("json", f"cookie:{read_currency}"):
            # Named by what the WRITTEN proofs carry, not by what the response priced: a proof
            # whose own variant was refused a price says so.
            written = {p.get("currency") for p in [cart_proof, *variant_proofs.values()]
                       if isinstance(p, dict) and p.get("currency")}
            source = "json" if evidence == "json" else "cookie"
            evidence = f"{source}:{written.pop()}" if len(written) == 1 else f"{source}_variant_unpriced"
        if cart_proof is not None:
            proof_scopes[cart_proof.get("scope") or CART_PROOF_SCOPE_SOLE] += 1
        if cart_proof is not None or variant_proofs:
            proof_currency[evidence] += 1
        prior_variant_proofs = (seed_data.get("snapshot") or {}).get("shopify_cart_variant_proofs")
        prior_proof = (seed_data.get("snapshot") or {}).get("shopify_cart_proof")
        if report["stamped"] <= 0 and not cart_proof and not prior_proof and not variant_proofs and not prior_variant_proofs:
            continue

        stamped_total += report["stamped"]
        changed_rows += 1
        if apply:
            written_id = await database.fetch_val(
                STAMP_UPDATE_SQL,
                {
                    "id": row["id"],
                    "variants": json.dumps(new_variants, ensure_ascii=False),
                    "platform": STOREFRONT_PLATFORM,
                    "platform_source": STOREFRONT_PLATFORM_SOURCE,
                    "cart_proof": json.dumps(cart_proof),
                    "variant_proofs": json.dumps(variant_proofs),
                    "updated_at": row.get("updated_at"),
                },
            )
            if written_id is None:
                # The row moved under us (the refresh job rewrites this same document) or
                # its shape changed. Counted, never forced.
                conflicts += 1
                changed_rows -= 1
                stamped_total -= report["stamped"]
    if abort_after_row:
        aborted = True

    return {
        "mode": "apply" if apply else "dry_run",
        "aborted_on_block": aborted,
        # Resume point. Feed back as --after so the next run starts past everything this one
        # already walked, stampable or not. Without it the sweep re-fetches its own permanent
        # failures forever and never reaches the rest of the cohort.
        "next_cursor": (rows[-1]["id"] if rows and not aborted else None),
        "candidates": len(rows),
        "rows_with_new_ids": changed_rows,
        "variant_ids_stamped": stamped_total,
        "write_conflicts": conflicts,
        "fetch_outcomes": dict(outcomes),
        "match_reasons": dict(reasons),
        # Proofs this run computed, by scope (a dry run too). `sole_variant` is the unscoped
        # proof; `named_variant` attests the one variant a seed names on a multi-variant product.
        "cart_proofs": dict(proof_scopes),
        # Per fetch that produced a proof: where its verified market currency came from
        # (`cookie:USD` -- the .js response's cart_currency; `json:USD` -- the .json fallback), read
        # off the WRITTEN proofs; or why not (cookie_conflict, cookie_malformed,
        # currency_not_market, market_unknown, json_<fetch outcome>, json_malformed,
        # json_other_product, json_currency_not_market, json_price_unreadable,
        # json_skipped_after_block, cookie_/json_variant_unpriced when the response priced other
        # variants but not the proven one, and cookie_absent when no proof could corroborate so
        # no fallback was sent).
        "proof_currency": dict(proof_currency),
        # The .json fallback requests this run SENT, by fetch outcome (they count toward the
        # crawl budget: one per product on a cookieless store).
        "json_price_fetches": dict(json_fetches),
        "most_blocked_domains": dict(per_domain_blocks.most_common(10)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--domain", type=str, default=None, help="one storefront (suffix match)")
    parser.add_argument("--apply", action="store_true", help="write; omit for a dry run")
    parser.add_argument("--after", type=str, default=None,
                        help="resume past this seed id (use next_cursor from a prior run)")
    parser.add_argument("--seed-id", dest="seed_ids", action="append", default=None,
                        metavar="ID",
                        help="only this seed (repeatable); still subject to every eligibility "
                             "rule, and to --domain / --after / --limit when given")
    args = parser.parse_args()

    async def _main() -> Dict[str, Any]:
        await database.connect()
        try:
            # No cookie rides any request: THE CURRENCY RULE (services/shopify_presentment.py).
            async with no_cookie_client() as client:
                return await run(
                    limit=args.limit, domain=args.domain, apply=args.apply,
                    client=client, after=args.after, seed_ids=args.seed_ids,
                )
        finally:
            await database.disconnect()

    summary = asyncio.run(_main())
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
    # Non-zero on abort so a wrapper cannot read partial data as a completed sweep.
    return 1 if summary.get("aborted_on_block") else 0


if __name__ == "__main__":
    raise SystemExit(main())
