"""
SDK-Ready Agent API Endpoints - COMPREHENSIVE FIX
Properly handles all database schema issues and edge cases
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request, BackgroundTasks
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from typing import Any, Dict, List, Literal, Optional
from datetime import datetime
from db.database import database
from routes.agent_auth import AgentContext, get_agent_context
from routes.agent_docs import build_agent_openapi_schema
from services.catalog_variant_observation import project_variant_observation
from utils.logger import logger
import secrets
import json
import re
import os
import time
import asyncio
import uuid

from services.seed_variant_options import normalize_seed_variant_options
from services.agent_ranking_service import (
    AgentRankingFeatures,
    get_agent_ranking_config,
    hydrate_quality_and_enrichment,
    passes_agent_gating,
    compute_agent_ranking_score,
    serialize_features_for_log,
)
from services.outbound_links_service import (
    DEFAULT_DISCLOSURE_TEXT,
    DEFAULT_UTM_TEMPLATE,
    apply_utm,
    get_allowed_domains_for_market,
    is_destination_domain_allowed,
    make_redirect_token,
    request_market_observed,
    TOKEN_MARKET_OBSERVED_KEY,
)
from services.external_seed_stock import (
    seed_stock,
    seed_stock_fields,
    seed_variant_stock_fields,
)
from services.external_seed_search import (
    dedupe_external_seed_rows,
    fetch_external_seed_rows,
)
from services.external_referral_readiness import (
    external_referral_live_verification_reasons,
    should_block_external_referral_runtime,
)
from db.agent_ranking_log import log_ranking_batch
from db.agent_product_events import log_product_events
from routes.agent_auth import log_agent_request
from services import agent_search_gateway_proxy
from services.seed_data_egress_projection import serve_search_products
from services.test_merchant_policy import get_excluded_merchant_ids, static_test_merchant_ids
from services.connection_layer import LIVE_STORE_STATUSES
from config.settings import settings as _app_settings

router = APIRouter(prefix="/agent/v1", tags=["agent-sdk"])

EXTERNAL_SEED_MERCHANT_ID = "external_seed"
DEFAULT_EXTERNAL_SEED_MARKET = "US"


def _env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        value = float(raw) if raw else default
    except Exception:
        value = default
    return max(min_value, min(max_value, value))


AGENT_SDK_FIXED_DELEGATE_TIMEOUT_SECONDS = _env_float(
    "AGENT_SDK_FIXED_DELEGATE_TIMEOUT_SECONDS",
    7.0,
    min_value=0.5,
    max_value=30.0,
)
AGENT_SDK_FIXED_SCOPED_DELEGATE_TIMEOUT_SECONDS = _env_float(
    "AGENT_SDK_FIXED_SCOPED_DELEGATE_TIMEOUT_SECONDS",
    4.0,
    min_value=0.5,
    max_value=30.0,
)
FIND_PRODUCTS_MULTI_SEED_BUDGET_MS = max(
    0,
    min(
        5000,
        int(os.getenv("FIND_PRODUCTS_MULTI_SEED_BUDGET_MS", "400") or 400),
    ),
)
FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY = max(
    1,
    min(
        32,
        int(os.getenv("FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY", "8") or 8),
    ),
)
AGENT_SDK_FIXED_EXTERNAL_SEED_BUDGET_MS = int(
    _env_float(
        "AGENT_SDK_FIXED_EXTERNAL_SEED_BUDGET_MS",
        float(FIND_PRODUCTS_MULTI_SEED_BUDGET_MS or 400),
        min_value=100.0,
        max_value=5000.0,
    )
)
AGENT_SDK_FIXED_EXTERNAL_SEED_BUILD_CONCURRENCY = int(
    _env_float(
        "AGENT_SDK_FIXED_EXTERNAL_SEED_BUILD_CONCURRENCY",
        float(FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY or 8),
        min_value=1.0,
        max_value=64.0,
    )
)
AGENT_SDK_FIXED_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SDK_FIXED_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS",
    0.35,
    min_value=0.05,
    max_value=5.0,
)
AGENT_SDK_FIXED_SEARCH_LIMIT_MAX = int(
    _env_float(
        "AGENT_SEARCH_LIMIT_MAX",
        200.0,
        min_value=1.0,
        max_value=200.0,
    )
)

def _resolve_delegate_timeout_seconds(merchant_id: Optional[str]) -> float:
    return (
        float(AGENT_SDK_FIXED_SCOPED_DELEGATE_TIMEOUT_SECONDS)
        if merchant_id
        else float(AGENT_SDK_FIXED_DELEGATE_TIMEOUT_SECONDS)
    )


async def _await_with_hard_timeout(coro: Any, timeout_seconds: float) -> Any:
    timeout_s = max(0.1, float(timeout_seconds or 0.1))
    task = asyncio.create_task(coro)
    done, _pending = await asyncio.wait({task}, timeout=timeout_s)
    if task in done:
        return await task
    task.cancel()
    raise asyncio.TimeoutError()


def _stable_external_product_id(url: str) -> str:
    import hashlib

    u = str(url or "").strip()
    if not u:
        return ""
    return "ext_" + hashlib.sha256(u.encode("utf-8")).hexdigest()[:24]


def _ensure_json_obj(val: Any) -> Dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _seed_variants(seed_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    variants = seed_data.get("variants")
    if isinstance(variants, list):
        return [v for v in variants if isinstance(v, dict)]
    return []


def _seed_primary_price(seed_row: Dict[str, Any], seed_data: Dict[str, Any]) -> Dict[str, Any]:
    variants = _seed_variants(seed_data)
    for v in variants:
        amt = v.get("price_amount")
        cur = v.get("price_currency") or v.get("currency")
        if amt is not None:
            try:
                return {"amount": float(amt), "currency": str(cur or "") or None}
            except Exception:
                return {"amount": amt, "currency": str(cur or "") or None}
    return {"amount": seed_row.get("price_amount"), "currency": seed_row.get("price_currency")}


def _seed_image_urls(seed_data: Dict[str, Any]) -> List[str]:
    raw = seed_data.get("image_urls")
    if not isinstance(raw, list) or not raw:
        raw = seed_data.get("images")
    if not isinstance(raw, list) or not raw:
        snapshot = seed_data.get("snapshot")
        if isinstance(snapshot, dict):
            raw = snapshot.get("image_urls") or snapshot.get("images")

    if not isinstance(raw, list):
        return []

    urls: List[str] = []
    seen: set[str] = set()
    for item in raw:
        url = None
        if isinstance(item, str):
            url = item.strip()
        elif isinstance(item, dict):
            raw_url = item.get("url") or item.get("image_url")
            url = str(raw_url).strip() if isinstance(raw_url, str) else None
        if not url or not url.startswith(("http://", "https://")):
            continue
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
        if len(urls) >= 20:
            break
    return urls


def _request_base_url(req: Request) -> str:
    return str(req.base_url).rstrip("/")


async def _build_external_seed_product(
    *,
    req: Request,
    seed_row: Dict[str, Any],
    allowed_domains: Optional[List[str]] = None,
    request_market: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """`request_market` is the BUYER-side market the request named, raw — the only thing that
    may stamp the token's `market_observed`. The seed row's own `market` is serving state."""
    seed_id = str(seed_row.get("id") or "").strip()
    if not seed_id:
        return None

    market = str(seed_row.get("market") or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
    tool = str(seed_row.get("tool") or "*").strip() or "*"
    destination_url = str(seed_row.get("destination_url") or "").strip()
    if not destination_url.startswith("http://") and not destination_url.startswith("https://"):
        return None

    seed_data = _ensure_json_obj(seed_row.get("seed_data"))
    canonical_url = str(seed_row.get("canonical_url") or "").strip() or None
    title = seed_data.get("title") or seed_row.get("title") or None
    brand_raw = seed_data.get("brand") or None
    if isinstance(brand_raw, dict):
        brand_raw = brand_raw.get("name") or brand_raw.get("brand") or None
    brand = str(brand_raw).strip() if isinstance(brand_raw, str) and brand_raw.strip() else None
    image_urls = _seed_image_urls(seed_data)
    image_url = seed_data.get("image_url") or seed_row.get("image_url") or (image_urls[0] if image_urls else None)

    external_product_id = (
        str(seed_row.get("external_product_id") or "").strip()
        or str(seed_data.get("external_product_id") or "").strip()
        or _stable_external_product_id(canonical_url or destination_url)
    )
    if not external_product_id:
        return None

    blocked, gate_status = await should_block_external_referral_runtime(
        seed_row,
        matched_via="agent_sdk_fixed",
        allowed_domains=allowed_domains,
    )
    if blocked:
        return None
    live_verification_reasons = external_referral_live_verification_reasons(gate_status)
    requires_live_verification = bool(live_verification_reasons)

    disclosure_text = seed_row.get("disclosure_text") or seed_data.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT
    utm_template = seed_row.get("utm_template") or seed_data.get("utm_template") or DEFAULT_UTM_TEMPLATE

    dest_with_utm = apply_utm(destination_url, utm_template, {"market": market, "tool": tool})
    if allowed_domains is None:
        allowed_domains = await get_allowed_domains_for_market(market=market)
    if not is_destination_domain_allowed(
        destination_url=dest_with_utm,
        allowed_domains=allowed_domains,
    ):
        return None

    external_domain = str(seed_row.get("domain") or "").strip() or None
    if not external_domain:
        try:
            from urllib.parse import urlparse

            external_domain = urlparse(canonical_url or destination_url).hostname or None
        except Exception:
            external_domain = None

    # A-F1.1 (funnel plan): stable click identity + referral carriers — same
    # fix as the agent_api builder; see the comment there. Without this, /r
    # clicks from this surface mint throwaway ids with NULL merchant and the
    # dest lacks utm_content (the WC order-side join key).
    from services.commerce_attribution_service import (
        PVT_CLICK_ID,
        PVT_SURFACE,
        new_click_id,
        normalize_surface,
    )
    from services.outbound_links_service import append_referral_click_param
    from services.seller_identity import anchor_merchant_from_product_key

    stable_click_id = new_click_id()
    dest_with_utm = append_referral_click_param(dest_with_utm, stable_click_id)

    # Canonical double-colon extractor (see the agent_api builder for why an
    # inline pipe parse silently dropped the anchor for every real seed).
    _anchor_merchant_id = anchor_merchant_from_product_key(
        seed_row.get("attached_product_key")
    )
    _seller_ref = str(seed_row.get("seller_ref") or seed_data.get("seller_ref") or "").strip() or None
    _seed_kind = str(seed_row.get("seed_kind") or seed_data.get("seed_kind") or "").strip() or None

    _redirect_ctx: Dict[str, Any] = {
        "source": "external_seed",
        "external_seed_id": seed_id,
        "external_product_id": external_product_id,
        PVT_CLICK_ID: stable_click_id,
        PVT_SURFACE: normalize_surface(tool),
        "tool": tool,
        "join_mode": "referral_only",
    }
    if _anchor_merchant_id:
        _redirect_ctx["merchant_id"] = _anchor_merchant_id
    if _seller_ref:
        _redirect_ctx["seller_ref"] = _seller_ref
    if _seed_kind:
        _redirect_ctx["seed_kind"] = _seed_kind
    from services.seller_admission.exclusion_check import seed_token_ctx

    _redirect_ctx.update(seed_token_ctx({**seed_row, "seed_data": seed_data}))  # ADR-033 P4: the link's seller

    token = make_redirect_token(
        {
            "market": market,
            "tool": tool,
            # OBSERVED ONLY FROM THE REQUEST, NEVER FROM THE SEED ROW. The row's market is the
            # market it is LISTED in, and on this lane it is always DEFAULT_EXTERNAL_SEED_MARKET
            # ("US"): the seed fetch below filters on that constant, so every row this builder
            # sees says "US" whatever the buyer is. Stamping the row's market made every click
            # here an "observed US" click, which the warm-handoff lane forwards to the gateway's
            # purchasability gate — a defaulted US laundered through a WHERE clause. This lane
            # carries no request market, so `request_market` is None and nothing is stamped. The
            # row's raw market is passed only as `listing_market`, which can turn the flag OFF
            # (a row with no market serves the US fallback) and never ON. See the MARKET
            # PROVENANCE note in `services/outbound_links_service`.
            **(
                {TOKEN_MARKET_OBSERVED_KEY: True}
                if request_market_observed(request_market, listing_market=seed_row.get("market"))
                else {}
            ),
            "dest": dest_with_utm,
            "ctx": _redirect_ctx,
        }
    )
    external_redirect_url = f"{_request_base_url(req)}/r?token={token}"

    primary_price = _seed_primary_price(seed_row, seed_data)
    price_amount = primary_price.get("amount")
    price_currency = primary_price.get("currency") or "USD"
    try:
        price = float(price_amount) if price_amount is not None else 0.0
    except Exception:
        price = 0.0

    seed_variants = _seed_variants(seed_data)
    # One rule for both routed builders: services/external_seed_stock. Not computed
    # on the live-verification path, which withholds stock and serves no variants.
    stock = (
        None if requires_live_verification else seed_stock(seed_row, seed_data)
    )
    variants: List[Dict[str, Any]] = []
    seen_variant_ids: set[str] = set()
    for idx, v in enumerate(seed_variants):
        raw_variant_id = v.get("variant_id") or v.get("id") or v.get("sku")
        variant_id = str(raw_variant_id or "").strip() or f"{external_product_id}_{idx + 1}"
        if variant_id in seen_variant_ids:
            continue
        seen_variant_ids.add(variant_id)

        raw_amount = v.get("price_amount")
        if raw_amount is None:
            raw_amount = v.get("price") or v.get("amount") or v.get("value")
        raw_currency = v.get("price_currency") or v.get("currency") or price_currency

        try:
            variant_price = float(raw_amount) if raw_amount is not None else price
        except Exception:
            variant_price = price

        availability = v.get("availability")
        image_url = v.get("image_url") or v.get("image")
        if isinstance(image_url, str):
            image_url = image_url.strip() or None
        else:
            image_url = None

        # The axis, carried through. This builder whitelists variant fields, so
        # an axis written into the seed reached here and stopped. It is read
        # through the shared normalizer because the column holds TWO shapes —
        # a list of pairs from the enrichment lane, a {name: value} mapping from
        # the employee CSV lane — and a list-only reader silently discards the
        # axis the CSV lane already had.
        options = normalize_seed_variant_options(v.get("options"))

        variants.append(
            {
                "id": variant_id,
                "variant_id": variant_id,
                "title": v.get("title") or v.get("name") or f"Variant {idx + 1}",
                "price": variant_price,
                "currency": str(raw_currency or "USD").strip() or "USD",
                **seed_variant_stock_fields(availability, stock),
                **({"image_url": image_url} if image_url else {}),
                **({"options": options} if options else {}),
            }
        )
        if len(variants) >= 30:
            break

    stock_fields = seed_stock_fields(stock)
    if requires_live_verification:
        variants = []
    elif not variants:
        variants = [
            {
                "id": external_product_id,
                "variant_id": external_product_id,
                "title": "Default",
                "price": price,
                "currency": price_currency,
                **stock_fields,
            }
        ]

    product = {
        "id": external_product_id,
        "product_id": external_product_id,
        "merchant_id": EXTERNAL_SEED_MERCHANT_ID,
        "merchant_name": "External",
        "platform": "external",
        "platform_product_id": external_product_id,
        "title": title or destination_url,
        "name": title or destination_url,
        "description": str(seed_data.get("description") or "") or "",
        **({"price": price, "currency": price_currency} if not requires_live_verification else {}),
        "image_url": image_url,
        "image_urls": image_urls,
        **(
            stock_fields
            if not requires_live_verification
            else {
                "availability": "unknown",
                "buyable": False,
                "checkout_ready": False,
            }
        ),
        "product_type": "external",
        "source": "external_seed",
        "external_seed_id": seed_id,
        "external_redirect_url": external_redirect_url,
        "external_domain": external_domain,
        "external_url": canonical_url or destination_url,
        "disclosure_text": str(disclosure_text or DEFAULT_DISCLOSURE_TEXT),
        "brand": brand,
        "external_referral_status": {
            "status": str(getattr(gate_status, "status", "") or "unknown"),
            "gating_policy_version": str(
                getattr(gate_status, "gating_policy_version", "") or "unknown"
            ),
            "blocker_anomaly_types": list(
                getattr(gate_status, "blocker_anomaly_types", []) or []
            ),
            "review_anomaly_types": list(
                getattr(gate_status, "review_anomaly_types", []) or []
            ),
        },
        "commerce_verification": {
            "required": requires_live_verification,
            "status": "live_quote_required" if requires_live_verification else "catalog_facts_accepted",
            "reasons": live_verification_reasons,
            "price_trusted": not requires_live_verification,
            "availability_trusted": not requires_live_verification,
        },
        "variants": variants,
    }
    if not requires_live_verification and seed_variants:
        project_variant_observation(product, seed_data, seed_data.get("variants"))
    return product


async def _load_external_seed_products_for_search(
    *,
    req: Request,
    query: Optional[str],
    limit: int,
    offset: int,
    build_budget_ms: Optional[int] = None,
    build_concurrency: Optional[int] = None,
    include_seed_data_text_match: bool = False,
    metrics_out: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    metrics = metrics_out if isinstance(metrics_out, dict) else None
    if metrics is not None:
        metrics.setdefault("executed", True)
        metrics.setdefault("skip_reason", None)
        metrics.setdefault("query_ms", 0)
        metrics.setdefault("build_ms", 0)
        metrics.setdefault("query_timeout", False)
        metrics.setdefault("rows_fetched", 0)
        metrics.setdefault("rows_built", 0)
        metrics.setdefault("budget_exhausted", False)

    fetch_result = await fetch_external_seed_rows(
        database=database,
        market=DEFAULT_EXTERNAL_SEED_MARKET,
        query=query,
        limit=limit,
        offset=offset,
        include_seed_data_text_match=include_seed_data_text_match,
        query_timeout_seconds=float(AGENT_SDK_FIXED_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS or 0.35),
    )
    rows = fetch_result.get("rows") or []
    if metrics is not None:
        metrics["query_timeout"] = bool(fetch_result.get("query_timeout") or False)
        metrics["query_ms"] = max(0, int(fetch_result.get("query_ms") or 0))
        metrics["rows_fetched"] = len(rows)
        if metrics["query_timeout"]:
            metrics["skip_reason"] = "query_timeout"
        if fetch_result.get("table_missing"):
            metrics["rows_built"] = 0
            metrics["build_ms"] = 0
            metrics["budget_exhausted"] = False
            metrics["skip_reason"] = "seed_table_missing"
    if fetch_result.get("table_missing"):
        return []

    candidate_rows = dedupe_external_seed_rows(rows, limit=limit)
    if not candidate_rows:
        if metrics is not None:
            metrics["rows_built"] = 0
            metrics["build_ms"] = 0
            metrics["budget_exhausted"] = False
            if not str(metrics.get("skip_reason") or "").strip():
                metrics["skip_reason"] = "no_seed_candidates"
        return []

    allowlist_by_market: Dict[str, List[str]] = {}
    build_started = time.perf_counter()
    for seed_row in candidate_rows:
        seed_market = str(seed_row.get("market") or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
        if seed_market in allowlist_by_market:
            continue
        allowlist_by_market[seed_market] = await get_allowed_domains_for_market(market=seed_market)

    concurrency = max(
        1,
        int(build_concurrency or AGENT_SDK_FIXED_EXTERNAL_SEED_BUILD_CONCURRENCY),
    )
    deadline = None
    budget_ms = int(build_budget_ms) if build_budget_ms is not None else AGENT_SDK_FIXED_EXTERNAL_SEED_BUDGET_MS
    if budget_ms > 0:
        deadline = time.perf_counter() + (budget_ms / 1000.0)
    budget_exhausted = False

    semaphore = asyncio.Semaphore(concurrency)

    async def _build_guarded(seed_row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        async with semaphore:
            if deadline is not None and time.perf_counter() >= deadline:
                return None
            try:
                seed_market = str(seed_row.get("market") or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
                allowed_domains = allowlist_by_market.get(seed_market, [])
                return await _build_external_seed_product(
                    req=req,
                    seed_row=seed_row,
                    allowed_domains=allowed_domains,
                )
            except Exception:
                return None

    tasks = [asyncio.create_task(_build_guarded(seed_row)) for seed_row in candidate_rows]
    products: List[Dict[str, Any]] = []
    try:
        for task in asyncio.as_completed(tasks):
            if deadline is not None:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    budget_exhausted = True
                    break
                try:
                    prod = await asyncio.wait_for(task, timeout=remaining)
                except asyncio.TimeoutError:
                    budget_exhausted = True
                    break
            else:
                prod = await task
            if prod:
                products.append(prod)
                if len(products) >= limit:
                    break
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    if metrics is not None:
        metrics["rows_built"] = len(products[:limit])
        metrics["build_ms"] = int((time.perf_counter() - build_started) * 1000)
        metrics["budget_exhausted"] = budget_exhausted
        if budget_exhausted and not products:
            metrics["skip_reason"] = "build_budget_exhausted"
    return products[:limit]

# ============================================================================
# HEALTH CHECK
# ============================================================================

@router.get("/health")
async def health_check():
    """Health check endpoint"""
    try:
        await database.fetch_one("SELECT 1")
        db_status = "healthy"
    except:
        db_status = "unhealthy"
    
    return {
        "status": "ok",
        "timestamp": datetime.now().isoformat(),
        "version": "1.0.0",
        "services": {
            "database": db_status,
            "api": "operational"
        }
    }

# ============================================================================
# AUTHENTICATION
# ============================================================================

# RETIRED (501). Agent keys are issued by POST /agent/account/register (routes/agent_account.py)
# and rotated through the authenticated key routes. Takes no body: 501 for any payload, never 422.
@router.post("/auth", include_in_schema=False)
async def generate_api_key():
    """Retired: answers 501, reads and writes nothing."""
    raise HTTPException(
        status_code=501,
        detail="Agent key issuance here is retired; register through POST /agent/account/register",
    )

# ============================================================================
# MERCHANTS
# ============================================================================

# Managed onboarding (founder decision D-09, 2026-11-08): `scope=available` lists
# a merchant to partners only when ALL of these hold, on top of
# `status='approved'`, the PSP rule and the test/rig exclusion:
#
#  * staff approved it ON OR AFTER the D-09 cutover. Since D-09 the only
#    writer of status='approved' is db.merchant_onboarding.update_kyc_status
#    with approved_by_staff=True, called only by the two require_admin routes
#    (`/merchant/onboarding/kyb/{id}` from the employee portal,
#    `/merchant/onboarding/approve/{id}`); it stamps `verified_at` and clears
#    `auto_approved`. Before D-09 the same function also stamped `verified_at`
#    for AUTOMATIC approvals, and not all of those left `auto_approved=True`:
#    the transaction-abort retry approved five seconds later and wrote nothing
#    else, and the main signup lane set the flag in a second, separate UPDATE
#    that could fail. Old columns cannot tell those rows from a staff approval,
#    so only a `verified_at` at or after the cutover counts. Every merchant
#    approved before it needs a staff re-approval to list. There is no
#    approver column, and no existing JSON column can hold one safely: the
#    merchant itself writes kyc_documents, apm_scope_jsonb and platform_profile.
#    `auto_approved` NULL still counts as not-automatic (the `databases`
#    insert path never applied the column's False default).
#  * it has at least one live connected store: a `merchant_stores` row whose
#    status is in services.connection_layer.LIVE_STORE_STATUSES (the repo's
#    canonical "connected"), or the legacy single-store record on
#    merchant_onboarding (`mcp_connected` with a shop domain), which the
#    purchasability sweep and get_merchant_active_stores also treat as a
#    store. Store-less merchants have no transact path.
#
# A PSP connection alone therefore never lists a merchant: the PSP routes set
# `psp_connected` but write neither the staff approval nor a store.
# Every literal below comes from a module constant, never from the request.
#
# The D-09 cutover, naive UTC like `verified_at` (update_kyc_status stamps it
# with utcnow). Fixed in code on purpose: an env value could move it back and
# re-admit the old automatic approvals. Approvals between this instant and the
# deploy were made by the old code; the residual is the automatic approvals in
# that window that left auto_approved unset (retry lane, failed second UPDATE).
D09_STAFF_APPROVAL_CUTOVER_UTC = datetime(2026, 11, 8, 0, 0, 0)
_STAFF_LISTED_MERCHANT_WHERE = (
    "COALESCE(mo.auto_approved, FALSE) = FALSE",
    "mo.verified_at >= :staff_approval_cutover",  # NULL (never approved by update_kyc_status) fails too
    "(EXISTS (SELECT 1 FROM merchant_stores ms_listed "
    "WHERE ms_listed.merchant_id = mo.merchant_id "
    "AND lower(trim(COALESCE(ms_listed.status, ''))) IN ("
    + ", ".join(f"'{s}'" for s in LIVE_STORE_STATUSES)
    + ")) OR (COALESCE(mo.mcp_connected, FALSE) = TRUE "
    "AND trim(COALESCE(mo.mcp_shop_domain, '')) <> ''))",
)


@router.get("/merchants")
async def list_merchants(
    status: str = Query(
        default="active",
        description=(
            "Merchant status. scope=available and scope=protocol accept only 'active' "
            "(or its alias 'approved')."
        ),
    ),
    scope: Literal["available", "mine", "protocol"] = Query(
        default="available",
        description=(
            "'available' (default): approved merchants this agent can order from. "
            "'mine': only merchants this agent has already placed orders with. "
            "'protocol': merchants a purchase reaches through a checkout protocol, one row "
            "per merchant domain and market, with the checkout routes it can take."
        ),
    ),
    market: Optional[str] = Query(
        default=None,
        description="ISO 3166-1 alpha-2 market, e.g. US. Filters scope=protocol; ignored by the other scopes.",
    ),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    context: AgentContext = Depends(get_agent_context)
):
    """List merchants for this agent.

    `scope=available` is what a new agent needs to find a `merchant_id`:
    approved, PSP-connected merchants (the PSP rule product search uses) that
    staff approved and that have a connected store (managed onboarding, see
    `_STAFF_LISTED_MERCHANT_WHERE`).
    `scope=mine` keeps the order-history view this endpoint served before,
    and is the only scope that takes another `status`. Both scopes honour the
    agent's `allowed_merchants` the way `can_access_merchant` does: None means
    every merchant, a list (even an empty one) means only those. (The legacy
    search lane now also reads `[]` as no merchant, via
    `routes.agent_auth.has_no_merchant_scope`; it is still looser in one way:
    with `search_all_merchants=true` it bypasses an allowlist of exactly
    `["external_seed"]`.)

    Both scopes drop test/demo rigs (`services/test_merchant_policy`, the same
    exclusion the shop-gateway lanes apply), so a rig never lists as a real
    merchant. Source quarantines are not applied: they gate offer rows by
    storefront host and price provenance, and this list carries no offers.

    Contact email, PSP type and created_at are returned only for merchants the
    agent has ordered from, so an API key cannot pull every merchant's contact
    or processor details.

    `scope=protocol` is the protocol directory (services/agent_merchant_directory.py):
    merchants no portal integration knows, reached through a payment partner's
    checkout or a prefilled cart the buyer finishes. Rows are keyed by
    `merchant_domain` + `market` (the pair a purchase names) and carry
    `checkout_routes`; there is no `merchant_id`. The agent's `allowed_merchants`
    is matched against the domain, not the merchant id the purchase route checks.
    """
    if scope in ("available", "protocol") and status not in ("active", "approved"):
        raise HTTPException(
            status_code=422,
            detail=f"scope={scope} lists active merchants only; use scope=mine to filter by status",
        )
    # `market` filters scope=protocol only; the other scopes ignore it, as they did before it existed.
    if scope == "protocol":
        return await _list_protocol_merchants(context=context, market=market, limit=limit, offset=offset)
    try:
        # Map status values
        if status in ("active", "approved"):
            db_status = "approved"
        else:
            db_status = status

        params: Dict[str, Any] = {"status": db_status, "agent_id": context.agent_id}
        where = [
            "mo.status = :status",
            "mo.status NOT IN ('deleted', 'rejected')",
        ]
        if scope == "mine":
            where.append("o.merchant_id IS NOT NULL")
        else:
            # The PSP rule cross-merchant product search applies, and only a
            # staff-approved merchant with a connected store is listed (D-09).
            where.append("mo.psp_connected = TRUE")
            where.extend(_STAFF_LISTED_MERCHANT_WHERE)
            params["staff_approval_cutover"] = D09_STAFF_APPROVAL_CUTOVER_UTC
        allowed = context.allowed_merchants
        if allowed is not None:
            if not allowed:
                return {
                    "status": "success",
                    "scope": scope,
                    "merchants": [],
                    "pagination": {"total": 0, "limit": limit, "offset": offset, "has_more": False},
                }
            names = []
            for i, mid in enumerate(allowed):
                params[f"allowed_{i}"] = mid
                names.append(f":allowed_{i}")
            where.append(f"mo.merchant_id IN ({', '.join(names)})")

        # Test/demo rigs. Fail-soft like the gateway lanes, but never fail open:
        # if the demo-domain lookup breaks, the baked-in + env ids still apply.
        try:
            excluded = await get_excluded_merchant_ids(database)
        except Exception:
            logger.warning("list_merchants: test-merchant resolve failed; static ids only", exc_info=True)
            excluded = static_test_merchant_ids()
        if excluded:
            ex_names = []
            for i, mid in enumerate(sorted(excluded)):
                params[f"excluded_{i}"] = mid
                ex_names.append(f":excluded_{i}")
            where.append(f"mo.merchant_id NOT IN ({', '.join(ex_names)})")

        from_clause = """
            FROM merchant_onboarding mo
            LEFT JOIN (
                SELECT merchant_id,
                       COUNT(order_id) AS total_orders,
                       SUM(CASE WHEN payment_status = 'paid' THEN total ELSE 0 END) AS total_gmv
                FROM orders
                WHERE agent_id = :agent_id
                  AND (is_deleted IS NULL OR is_deleted = FALSE)
                GROUP BY merchant_id
            ) o ON o.merchant_id = mo.merchant_id
            WHERE """ + "\n              AND ".join(where)

        query = """
            SELECT
                mo.merchant_id,
                mo.business_name,
                mo.status,
                mo.store_url,
                mo.website,
                mo.region,
                mo.contact_email,
                COALESCE(mo.psp_connected, CASE WHEN EXISTS (
                    SELECT 1 FROM merchant_psps mp
                    WHERE mp.merchant_id = mo.merchant_id AND mp.status = 'active'
                ) THEN true ELSE false END) AS psp_connected,
                COALESCE(mo.psp_type, (
                    SELECT mp.provider FROM merchant_psps mp
                    WHERE mp.merchant_id = mo.merchant_id AND mp.status = 'active'
                    ORDER BY mp.connected_at DESC LIMIT 1
                )) AS psp_type,
                mo.created_at,
                COALESCE(o.total_orders, 0) AS total_orders,
                COALESCE(o.total_gmv, 0) AS total_gmv
        """ + from_clause + """
            ORDER BY COALESCE(o.total_orders, 0) DESC, mo.business_name, mo.merchant_id
            LIMIT :limit OFFSET :offset
        """

        merchants = await database.fetch_all(query, {**params, "limit": limit, "offset": offset})
        total_result = await database.fetch_one(
            "SELECT COUNT(*) AS total " + from_clause, params
        )
        total = int(total_result["total"]) if total_result and total_result["total"] else 0

        def _created_at(value: Any) -> Optional[str]:
            if not value:
                return None
            return value.isoformat() if hasattr(value, "isoformat") else str(value)

        def _row(m: Any) -> Dict[str, Any]:
            ordered = int(m["total_orders"] or 0) > 0
            return {
                "merchant_id": m["merchant_id"],
                "business_name": m["business_name"],
                "status": "active" if m["status"] == "approved" else m["status"],
                "store_url": m["store_url"],
                "website": m["website"],
                "region": m["region"],
                # Only where this agent has a trading relationship.
                "contact_email": m["contact_email"] if ordered else None,
                "psp_connected": bool(m["psp_connected"]),
                "psp_type": m["psp_type"] if ordered else None,
                "created_at": _created_at(m["created_at"]) if ordered else None,
                "total_orders": int(m["total_orders"] or 0),
                "total_gmv": float(m["total_gmv"]) if m["total_gmv"] else 0
            }

        return {
            "status": "success",
            "scope": scope,
            "merchants": [_row(m) for m in merchants],
            "pagination": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": total > offset + limit
            }
        }

    except Exception as e:
        logger.error(f"Failed to list merchants: {e}")
        raise HTTPException(status_code=500, detail="Failed to list merchants")

async def _list_protocol_merchants(*, context: AgentContext, market: Optional[str], limit: int, offset: int):
    from services import agent_merchant_directory as directory

    if market is not None:
        market_key = market.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", market_key):
            raise HTTPException(status_code=422, detail="market must be an ISO 3166-1 alpha-2 code")
    else:
        market_key = None
    try:
        rows = await directory.list_for_agent(
            agent_id=str(context.agent_id), allowed_merchants=context.allowed_merchants, market=market_key
        )
    except directory.DirectoryUnavailable:
        raise HTTPException(
            status_code=503,
            detail="Merchant directory is being rebuilt; retry shortly",
            headers={"Retry-After": "15"},
        )
    except Exception:
        logger.error("Failed to list protocol merchants", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list merchants")
    total = len(rows)
    return {
        "status": "success",
        "scope": "protocol",
        "merchants": rows[offset:offset + limit],
        "pagination": {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": total > offset + limit,
        },
    }

# ============================================================================
# PRODUCTS SEARCH
# ============================================================================

@router.get("/products/search")
async def search_products(
    req: Request,
    background_tasks: BackgroundTasks,
    merchant_id: Optional[str] = None,
    merchant_ids: Optional[List[str]] = Query(None, description="List of merchant IDs to search"),
    search_all_merchants: bool = Query(
        default=False,
        description="Opt-in cross-merchant search",
    ),
    query: Optional[str] = None,
    category: Optional[str] = None,
    catalog_surface: Optional[str] = Query(
        default=None,
        description="Optional search surface. Set to 'beauty' for beauty-only candidate filtering.",
    ),
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock: Optional[bool] = None,
    in_stock_only: Optional[bool] = Query(None),
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0),
    allow_external_seed: bool = Query(default=True),
    allow_stale_cache: bool = Query(default=True),
    external_seed_strategy: str = Query(default="legacy"),
    fast_mode: bool = Query(default=False),
    market: Optional[str] = Query(default=None),
    serving_market: Optional[str] = Query(
        default=None,
        description="The BUYER's market (ISO-2): decides the served currency; `market` stays the storage partition.",
    ),
    context: AgentContext = Depends(get_agent_context)
):
    """
    Delegate to optimized `/agent/v1/products/search` implementation in `agent_api`.

    Reason:
    this router is registered earlier than `agent_api` in `main.py`, so this path
    is the effective handler in production. Delegation keeps route compatibility
    while using the lower-latency implementation.
    """
    from routes.agent_api import (
        _classify_db_reason_code,
        _expand_product_ref_aliases,
        _matches_catalog_surface,
        _normalize_catalog_surface,
        SERVING_MARKET_REFUSAL_REASONS,
        agent_search_products,
        direct_call_external_seed_only,
        direct_call_payment_context_unread,
    )

    normalized_catalog_surface = _normalize_catalog_surface(catalog_surface)

    async def _legacy_scoped_search_fallback() -> Dict[str, Any]:
        # Merchant-scoped fallback to preserve historical SDK semantics and tests.
        fallback_started = time.perf_counter()
        try:
            params: Dict[str, Any] = {
                "merchant_id": merchant_id,
                "fetch_limit": int(limit) + 1,
                "offset": offset,
            }
            where_clauses: List[str] = [
                "p.merchant_id = :merchant_id",
                "(p.expires_at IS NULL OR p.expires_at > NOW())",
            ]

            merchant_check = await database.fetch_one(
                "SELECT merchant_id FROM merchant_onboarding WHERE merchant_id = :mid AND status != 'deleted'",
                {"mid": merchant_id},
            )
            if not merchant_check:
                latency_ms = int((time.perf_counter() - fallback_started) * 1000)
                return {
                    "status": "success",
                    "products": [],
                    "pagination": {"total": 0, "limit": limit, "offset": offset, "has_more": False},
                    "metadata": {
                        "reason_code": "no_candidates",
                        "source": "agent_sdk_fixed_legacy_fallback",
                        "latency_ms": latency_ms,
                    },
                }

            query_raw = str(query or "").strip()
            query_aliases = _expand_product_ref_aliases(query_raw)[:20] if query_raw else []
            is_id_like_query = bool(
                query_raw
                and (
                    query_raw.startswith(("http://", "https://", "gid://shopify/"))
                    or query_raw.isdigit()
                    or (
                        len(query_raw) >= 8
                        and bool(re.search(r"\d", query_raw))
                        and bool(re.fullmatch(r"[A-Za-z0-9:_/\-.]+", query_raw))
                    )
                )
            )
            if query_aliases and is_id_like_query:
                params["query_aliases"] = query_aliases
                where_clauses.append(
                    """
                    (
                        p.platform_product_id = ANY(:query_aliases)
                        OR p.product_data->>'id' = ANY(:query_aliases)
                        OR p.product_data->>'product_id' = ANY(:query_aliases)
                    )
                    """
                )
            elif query_raw:
                where_clauses.append(
                    """
                    (
                        LOWER(COALESCE(p.product_data->>'name', '')) LIKE :query
                        OR LOWER(COALESCE(p.product_data->>'title', '')) LIKE :query
                        OR LOWER(COALESCE(p.product_data->>'description', '')) LIKE :query
                        OR LOWER(COALESCE(p.product_data->>'vendor', '')) LIKE :query
                        OR LOWER(COALESCE(p.product_data->>'product_type', '')) LIKE :query
                        OR LOWER(COALESCE(p.product_data->>'sku', '')) LIKE :query
                    )
                    """
                )
                params["query"] = f"%{query_raw.lower()}%"

            if category:
                where_clauses.append(
                    """
                    (
                        LOWER(COALESCE(p.product_data->>'category', '')) = :category
                        OR LOWER(COALESCE(p.product_data->>'product_type', '')) = :category
                    )
                    """
                )
                params["category"] = category.lower()

            if min_price is not None:
                where_clauses.append(
                    "(NULLIF(p.product_data->>'price', '')::numeric >= :min_price)"
                )
                params["min_price"] = min_price

            if max_price is not None:
                where_clauses.append(
                    "(NULLIF(p.product_data->>'price', '')::numeric <= :max_price)"
                )
                params["max_price"] = max_price

            if effective_in_stock_only:
                where_clauses.append(
                    "(COALESCE(NULLIF(p.product_data->>'in_stock','')::boolean, true) = true)"
                )
            elif in_stock is not None:
                where_clauses.append(
                    "(COALESCE(NULLIF(p.product_data->>'in_stock','')::boolean, true) = :in_stock)"
                )
                params["in_stock"] = in_stock

            where_clause = " AND ".join(where_clauses)
            # ADR-033 P4: this lane also answers when the filtered search above came back EMPTY, which is what
            # the search returns for an excluded merchant; so it drops that merchant's rows itself, before the
            # LIMIT ("" with SELLER_EXCLUSION off or nothing excluded: the statement is then what it was).
            from services.seller_admission import exclusion_check as _sx

            _sx_sql, _sx_binds = await _sx.connected_sql(surface="agent_sdk_legacy_search", alias="p")
            params.update(_sx_binds)

            rows = await database.fetch_all(
                f"""
                SELECT
                    p.id,
                    p.merchant_id,
                    p.platform,
                    p.platform_product_id,
                    p.product_data,
                    p.cached_at,
                    m.business_name as merchant_name
                FROM products_cache p
                JOIN merchant_onboarding m ON p.merchant_id = m.merchant_id
                WHERE {where_clause}{_sx_sql}
                  AND m.status != 'deleted'
                  AND (p.cache_status IS NULL OR p.cache_status != 'expired')
                ORDER BY p.cached_at DESC
                LIMIT :fetch_limit OFFSET :offset
                """,
                params,
            )
            rows = await _sx.drop_excluded_cache_rows(rows or [], surface="agent_sdk_legacy_search")

            products: List[Dict[str, Any]] = []
            for row in rows or []:
                row_dict = dict(row) if isinstance(row, dict) else {}
                pdata = row_dict.get("product_data")
                if isinstance(pdata, str):
                    try:
                        pdata = json.loads(pdata)
                    except Exception:
                        pdata = {}
                if not isinstance(pdata, dict):
                    pdata = {}
                merged = {
                    **pdata,
                    "platform_product_id": row_dict.get("platform_product_id"),
                    "merchant_id": row_dict.get("merchant_id"),
                    "merchant_name": row_dict.get("merchant_name"),
                    "platform": row_dict.get("platform"),
                    "cached_at": row_dict.get("cached_at").isoformat()
                    if row_dict.get("cached_at")
                    else None,
                }
                if not merged.get("title") and merged.get("name"):
                    merged["title"] = merged.get("name")
                if not merged.get("name") and merged.get("title"):
                    merged["name"] = merged.get("title")
                if not _matches_catalog_surface(merged, normalized_catalog_surface):
                    continue
                products.append(merged)

            has_more = len(products) > int(limit)
            page_items = products[: int(limit)]
            total = int(offset) + len(page_items) + (1 if has_more else 0)
            reason_code = "ok" if page_items else "no_candidates"
            latency_ms = int((time.perf_counter() - fallback_started) * 1000)
            logger.info(
                "agent_sdk_fixed.legacy_search_fallback.summary",
                extra={
                    "event": "agent_sdk_fixed.legacy_search_fallback.summary",
                    "query": query,
                    "merchant_scope": merchant_id,
                    "latency_ms": latency_ms,
                    "reason_code": reason_code,
                    "result_count": len(page_items),
                },
            )
            return {
                "status": "success",
                "products": serve_search_products(page_items),
                "pagination": {
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                    "has_more": has_more,
                },
                "metadata": {
                    "reason_code": reason_code,
                    "source": "agent_sdk_fixed_legacy_fallback",
                    "catalog_surface": normalized_catalog_surface,
                    "latency_ms": latency_ms,
                },
            }
        except Exception as e:
            reason_code = _classify_db_reason_code(e)
            latency_ms = int((time.perf_counter() - fallback_started) * 1000)
            logger.warning(
                "agent_sdk_fixed legacy fallback failed",
                extra={
                    "event": "agent_sdk_fixed.legacy_search_fallback.failed",
                    "query": query,
                    "merchant_scope": merchant_id,
                    "latency_ms": latency_ms,
                    "reason_code": reason_code,
                    "error_type": type(e).__name__,
                },
            )
            return {
                "status": "success",
                "products": [],
                "pagination": {"total": 0, "limit": limit, "offset": offset, "has_more": False},
                "metadata": {
                    "reason_code": reason_code,
                    "source": "agent_sdk_fixed_legacy_fallback",
                    "catalog_surface": normalized_catalog_surface,
                    "latency_ms": latency_ms,
                    "error": type(e).__name__,
                },
            }

    started = time.perf_counter()
    # Contract: allow callers to request above 200, but clamp internally.
    limit = max(1, min(int(limit or 20), AGENT_SDK_FIXED_SEARCH_LIMIT_MAX))
    offset = max(0, int(offset or 0))
    stock_filter_explicit = in_stock_only is not None or in_stock is not None
    requested_in_stock_only = (
        in_stock_only
        if in_stock_only is not None
        else in_stock
        if in_stock is not None
        else False
    )
    effective_in_stock_only = bool(requested_in_stock_only and stock_filter_explicit)

    # Partners still using this legacy URL receive the gateway's single recall
    # implementation. The caller's obsolete allow_external_seed=false switch
    # cannot hide eligible offers. Keep scoped callers on the local path until
    # the gateway can enforce their trusted merchant ACL.
    proxy_on, proxy_reason = agent_search_gateway_proxy.enabled_for(
        getattr(context, "agent_id", None), req.headers,
    )
    if proxy_reason == "already_proxied":
        return JSONResponse(
            status_code=400,
            content={"status": "error", "error": {"code": "gateway_search_proxy_loop"}},
        )
    if proxy_on:
        if limit > 100 or offset % limit != 0:
            return JSONResponse(
                status_code=422,
                content={"status": "error", "error": {"code": "gateway_pagination_unsupported"}},
            )
        requested_merchants = ([merchant_id] if merchant_id else list(merchant_ids or []))
        if any(not context.can_access_merchant(mid) for mid in requested_merchants):
            return JSONResponse(
                status_code=403,
                content={"status": "error", "error": {"code": "merchant_forbidden"}},
            )
        if getattr(context, "allowed_merchants", None) is not None:
            return JSONResponse(
                status_code=403,
                content={"status": "error", "error": {"code": "gateway_merchant_scope_unavailable"}},
            )
        gateway_body, why, gateway_status, gateway_error = await agent_search_gateway_proxy.search(
            base_url=_app_settings.pivota_agent_internal_url,
            query_items=list(req.query_params.multi_items()),
            headers=req.headers,
            catalog_surface=(normalized_catalog_surface if normalized_catalog_surface == "beauty" else None),
        )
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=gateway_status,
            merchant_id=merchant_id or "cross_merchant_search",
        )
        if gateway_body is None:
            return JSONResponse(
                status_code=gateway_status,
                content=agent_search_gateway_proxy.error_content(why, gateway_error),
            )
        return agent_search_gateway_proxy.to_backend_envelope(
            gateway_body,
            limit=limit,
            offset=offset,
            query=query,
            category=category,
            min_price=min_price,
            max_price=max_price,
            in_stock_only=bool(effective_in_stock_only),
            merchant_id=merchant_id,
            merchant_ids=merchant_ids,
            catalog_surface=normalized_catalog_surface,
        )

    try:
        delegate_timeout_s = _resolve_delegate_timeout_seconds(merchant_id)
        result = await _await_with_hard_timeout(
            agent_search_products(
                req=req,
                background_tasks=background_tasks,
                merchant_id=merchant_id,
                merchant_ids=merchant_ids,
                search_all_merchants=search_all_merchants,
                query=query,
                category=category,
                catalog_surface=catalog_surface,
                min_price=min_price,
                max_price=max_price,
                in_stock_only=bool(effective_in_stock_only),
                in_stock_filter_explicit=stock_filter_explicit,
                limit=limit,
                offset=offset,
                allow_external_seed=allow_external_seed,
                external_seed_only=direct_call_external_seed_only(
                    caller="sdk_products_search", background_tasks=background_tasks, context=context,
                    merchant_id=merchant_id, merchant_ids=merchant_ids, search_all_merchants=search_all_merchants,
                ),
                allow_stale_cache=allow_stale_cache,
                external_seed_strategy=external_seed_strategy,
                fast_mode=fast_mode,
                market=market,
                serving_market=serving_market,
                # This route reads no payment context; until AGENT_SEARCH_DIRECT_CALL_PAYMENT_CONTEXT is on, the
                # search answers as it always did for it (every offer with a requirement rejected, `actual` None).
                payment_context_unread=direct_call_payment_context_unread(),
                context=context,
                seed_caller_deadline=time.perf_counter() + delegate_timeout_s,
            ),
            delegate_timeout_s,
        )
    except asyncio.TimeoutError:
        if merchant_id:
            result = await _legacy_scoped_search_fallback()
        else:
            raise HTTPException(status_code=504, detail="Search timeout")
    except HTTPException as e:
        # Preserve backward compatibility for merchant-scoped SDK calls.
        if merchant_id and int(e.status_code) in (404, 500):
            result = await _legacy_scoped_search_fallback()
        else:
            raise
    except Exception:
        if merchant_id:
            result = await _legacy_scoped_search_fallback()
        else:
            raise

    if merchant_id and isinstance(result, dict):
        current_products = result.get("products")
        # A page refused for its serving market is the answer, not a miss: the legacy lane has no market or
        # currency filter and would serve the refused market a page in another market's currency.
        delegate_metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        refused_for_market = delegate_metadata.get("reason_code") in SERVING_MARKET_REFUSAL_REASONS
        # An explicit external seed merchant can be widened to cross-merchant
        # search. Its partial page is terminal, including when no rows survived.
        incomplete = delegate_metadata.get("external_seed_incomplete") is True
        if isinstance(current_products, list) and not current_products and not refused_for_market and not incomplete:
            result = await _legacy_scoped_search_fallback()

    if isinstance(result, dict):
        metadata = result.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        metadata.setdefault("reason_code", "ok")
        metadata.setdefault("catalog_surface", normalized_catalog_surface)
        metadata["source"] = "agent_sdk_fixed_delegate"
        metadata["latency_ms"] = int((time.perf_counter() - started) * 1000)
        decision_id = str(uuid.uuid4())
        metadata["decision_id"] = decision_id
        metadata["decision_layer"] = {
            "decision_id": decision_id,
            "correlation_source": "agent_sdk_fixed.products.search",
        }
        result["metadata"] = metadata
        try:
            from services.agent_decision_event_store import (
                record_decision_candidates,
                record_decision_event,
                record_exposure_events,
                resolve_card_identities,
            )
            from services.protocols import DEFAULT_PROTOCOL

            raw_products = [p for p in (result.get("products") or []) if isinstance(p, dict)]
            rows = []
            for idx, product in enumerate(raw_products):
                rows.append(
                    {
                        # content_key only; resolve_card_identities maps a product_key in the background.
                        "content_key": product.get("content_key"),
                        "product_key": product.get("product_key"),
                        "catalog_offer_id": product.get("catalog_offer_id") or product.get("offer_id"),
                        "position": idx,
                        "eligibility_flags": {
                            "merchant_id": product.get("merchant_id"),
                            "in_stock": product.get("in_stock"),
                            "source": product.get("source"),
                            "ranking_score": product.get("ranking_score") or product.get("score"),
                        },
                        "slot": "search_result",
                    }
                )
            async def _record_search_decision() -> None:
                try:
                    await record_decision_event(
                        decision_id=decision_id,
                        merchant_id=merchant_id,
                        surface="agent_sdk_fixed.products.search",
                        channel=None,
                        protocol=DEFAULT_PROTOCOL,
                        agent_context={
                            "agent_id": getattr(context, "agent_id", None),
                            "session_id": getattr(context, "session_id", None),
                            "query": query,
                            "category": category,
                            "merchant_ids": merchant_ids,
                            "search_all_merchants": search_all_merchants,
                            "limit": limit,
                            "offset": offset,
                        },
                    )
                    await resolve_card_identities(rows)
                    await record_decision_candidates(decision_id, rows)
                    await record_exposure_events(decision_id, rows)
                except Exception:
                    logger.debug("agent_sdk_fixed decision event enqueue failed", exc_info=True)

            asyncio.create_task(_record_search_decision())
        except Exception:
            logger.debug("agent_sdk_fixed decision event scheduling failed", exc_info=True)
    return result


async def search_products_beauty(
    req: Request,
    background_tasks: BackgroundTasks,
    merchant_id: Optional[str] = None,
    merchant_ids: Optional[List[str]] = Query(None, description="List of merchant IDs to search"),
    search_all_merchants: bool = Query(
        default=False,
        description="Opt-in cross-merchant search",
    ),
    query: Optional[str] = None,
    category: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock: Optional[bool] = None,
    in_stock_only: Optional[bool] = Query(None),
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0),
    allow_external_seed: bool = Query(default=True),
    allow_stale_cache: bool = Query(default=True),
    external_seed_strategy: str = Query(default="legacy"),
    fast_mode: bool = Query(default=False),
    context: AgentContext = Depends(get_agent_context),
):
    return await search_products(
        req=req,
        background_tasks=background_tasks,
        merchant_id=merchant_id,
        merchant_ids=merchant_ids,
        search_all_merchants=search_all_merchants,
        query=query,
        category=category,
        catalog_surface="beauty",
        min_price=min_price,
        max_price=max_price,
        in_stock=in_stock,
        in_stock_only=in_stock_only,
        limit=limit,
        offset=offset,
        allow_external_seed=allow_external_seed,
        allow_stale_cache=allow_stale_cache,
        external_seed_strategy=external_seed_strategy,
        fast_mode=fast_mode,
        # Called as a plain function: passed explicitly, never left as FastAPI's Query default object.
        market=None,
        serving_market=None,
        context=context,
    )

# ============================================================================
# ORDERS
# ============================================================================

@router.get("/sdk/orders", deprecated=True)
async def list_orders(
    merchant_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = Query(default=50, le=100),
    offset: int = Query(default=0, ge=0),
    context: AgentContext = Depends(get_agent_context)
):
    """
    List orders (SDK legacy).

    Deprecated: use `/agent/v1/orders` from `routes/agent_api.py` instead.
    """
    try:
        # Build WHERE clauses
        # Always scope to current agent
        where_clauses = ["o.agent_id = :agent_id"]
        params = {"limit": limit, "offset": offset, "agent_id": context.agent_id}
        
        if merchant_id:
            where_clauses.append("o.merchant_id = :merchant_id")
            params["merchant_id"] = merchant_id
        
        if status:
            where_clauses.append("o.status = :status")
            params["status"] = status
        
        where_clause = " AND ".join(where_clauses) if where_clauses else "1=1"
        
        # Get orders
        query = f"""
            SELECT 
                o.*,
                m.business_name as merchant_name
            FROM orders o
            JOIN merchant_onboarding m ON o.merchant_id = m.merchant_id
            WHERE {where_clause}
            AND m.status != 'deleted'
            ORDER BY o.created_at DESC
            LIMIT :limit OFFSET :offset
        """
        
        orders = await database.fetch_all(query, params)
        
        return {
            "status": "success",
            # Avoid returning sensitive fields (e.g. client_secret, raw metadata, full addresses)
            # from this legacy listing endpoint. Use /agent/v1/orders/{order_id} for details.
            "orders": [
                {
                    "order_id": o.get("order_id"),
                    "merchant_id": o.get("merchant_id"),
                    "merchant_name": o.get("merchant_name"),
                    "status": o.get("status"),
                    "payment_status": o.get("payment_status"),
                    "fulfillment_status": o.get("fulfillment_status"),
                    "total": str(o.get("total")) if o.get("total") is not None else None,
                    "currency": o.get("currency"),
                    "created_at": o.get("created_at"),
                    "updated_at": o.get("updated_at"),
                }
                for o in orders
            ],
            "pagination": {
                "limit": limit,
                "offset": offset,
                "has_more": len(orders) == limit
            }
        }
    
    except Exception as e:
        logger.error(f"Failed to list orders: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to list orders: {str(e)}")

# ============================================================================
# OpenAPI SPEC
# ============================================================================

@router.get("/openapi.json")
async def get_openapi_spec(request: Request):
    """Return runtime-derived agent OpenAPI specification for SDK generation"""
    return build_agent_openapi_schema(request.app, base_url=str(request.base_url))
