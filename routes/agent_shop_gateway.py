"""
Shopping AI Gateway

High-level, LLM/Agent-friendly operations on top of the existing product/order APIs.

Currently supports:
- find_products
- get_product_detail
- create_order       (proxied to Agent API)
- submit_payment     (proxied to Agent API)
- find_similar_products

Path: POST /agent/shop/v1/invoke
"""

import asyncio
import contextvars
import copy
from dataclasses import replace
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
import mimetypes
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, get_args
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, ConfigDict, field_validator

from config.settings import resolve_public_api_base_url, settings
from services.catalog_identity import validated_source_gtin
from services.seed_variant_options import seed_variant_options_as_mapping
from services.exact_retailer_cohorts import (
    EXACT_ONLY_LISTING_KEYS,
    PROOF_KEY as EXACT_RETAILER_SHADE_PROOF_KEY,
    RETAILER_COHORT_A, RETAILER_COHORT_C,
)
from services.identity_join_sql import MINTED_SOURCE_SYSTEM
from services.request_market import assumed_flag_honoured, strict_true
from services.outbound_warm_handoff import (
    PURCHASABILITY_BROWSE_ONLY,
    PURCHASABILITY_TIER_KEY,
    LIVE_VERIFICATION_KEY,
    LIVE_VERIFICATION_REQUIRED,
    STOCK_DECLINE_KEY,
    STOCK_OUT_OF_STOCK,
    VARIANT_DECLINE_KEY,
    VARIANT_NOT_NAMED,
    WARM_FACT_HUMAN_HANDOFF,
    WARM_FACT_KEY,
    could_upgrade_at_click_time,
    is_affiliate_destination,
)
import db.merchant_purchasability as merchant_purchasability
from services.offer_buyability import (
    OFFER_UNAVAILABLE_AVAILABILITIES,
    availability_is_known_unavailable,
    expected_currency_for_market,
)
from services.unknown_stock import (
    SQL_OUT_OF_STOCK_SPELLINGS,
    UNKNOWN_STOCK_STAYS_UNKNOWN_FLAG as _UNKNOWN_STOCK_STAYS_UNKNOWN_FLAG,
    stated_in_stock as _shared_stated_in_stock,
    unknown_stock_stays_unknown as _shared_unknown_stock_stays_unknown,
)
from services import market_telemetry
from db.database import database
from models.catalog import PivotPaymentContext, PivotQueryRequest, PivotResultItem
from models.reviews_refs import SkuRef as ReviewsSkuRef
from services.beauty_external_ranking import (
    BEAUTY_EXTERNAL_RANKING_AUDIT_VERSION,
    build_external_seed_filter_product as _shared_build_external_seed_filter_product,
    normalize_external_seed_product_type as _shared_normalize_external_seed_product_type,
    normalize_external_seed_structured_ingredient_ids as _shared_normalize_external_seed_structured_ingredient_ids,
    rank_external_seed_rows,
)
from services.product_query_service import get_products_hybrid
from services.synthetic_call import is_synthetic_call
from services.test_merchant_policy import (
    get_excluded_merchant_ids,
    filter_out_test_merchants,
)
from services import market_registry
from services import offers_partner_input
from services.external_seed_stock import seed_stock, seed_variant_stock_fields
from services.seller_admission import exclusion_check as _seller_exclusion
from services.seller_admission.exclusion_check import offer_exclusion_clause
from services.external_seed_search import (
    SEED_SERVING_CURRENCY_CLAUSE,
    build_seed_quarantine_anti_join as _seed_quarantine_clause,
    seed_exclusion_clause as _seed_exclusion_clause,
    fetch_external_seed_rows,
    seed_serving_currency,
)
from services.pivot_query_service import (
    _category_brand_anchor_terms,
    category_path_prefix_for_query,
    search_pivot_catalog,
)
from services.query_semantic_class import classify_query_semantic_class
from services.seed_offer_currency import seed_projected_offer_guard_and_sql
from services.canonical_search_query import prepare_canonical_search_query
from services.similarity_service import (
    SimilarityService,
    SimilarityStrategy,
    SimilarCandidate,
    similarity_service,
)
from services.similarity_config import get_similarity_scoring_weights
from routes.agent_auth import (
    _AGENT_API_KEY_RE,
    agent_api_key_format_ok,
    AgentContext,
    _is_internal_trusted_api_key,
    get_agent_context,
    request_api_key,
    resolve_issuing_context_for_request,
    verify_checkout_token_claims,
)
from db.agents import agent_auth_cache_has, resolve_agent_id_by_api_key
from middleware.cors import FIRST_PARTY_ORIGINS
from utils.transient_errors import db_busy_http_exception
from services.issuing_agent_assertion import ISSUING_AGENT_ASSERTION_HEADER
from db.merchant_tasks import match_recovery_key
from services.outbound_links_service import (
    DEFAULT_UTM_TEMPLATE,
    apply_utm,
    append_referral_click_param,
    append_shopify_cart_click_attribute,
    append_shopify_cart_country,
    extract_shopify_numeric_variant_id,
    get_allowed_domains_for_market,
    is_destination_domain_allowed,
    market_is_observed,
    REFERRAL_CLICK_PARAM,
    SHOPIFY_CART_CLICK_ATTRIBUTE,
    make_redirect_token,
    request_market_observed,
    TOKEN_MARKET_OBSERVED_KEY,
    normalize_shop_host,
    parse_redirect_token_verified,
    shopify_cart_base_url,
    url_domain,
)
from services import checkout_preflight
from services import live_offer_verification
from services import offer_live_verification
from services.handover_variant_identity import (
    HandoverVariant,
    HandoverVariantResolver,
    SOURCE_CATALOG_SKU,
    canonical_variant_id,
    entry_is_the_sole_variant_read_again,
    handover_coverage_fields,
    handover_coverage_message,
    names_a_merchant_issued_variant,
    namers_agree_on_price,
    stored_entry_answers_to,
    stored_entry_claimed_variant_ids,
    stored_entry_variant_ids,
    url_named_variant_id,
)
from services.shopify_variant_identity import (
    sole_stamped_variant_id,
    storefront_is_shopify,
)
from services.deal_lane_decision import (
    TOKEN_DEAL_REF_KEY,
    DealContext,
    DealDecision,
    DealOffer,
    cart_dest_matches,
    resolve_deal_decision,
)
from services.commerce_attribution_service import (
    PVT_CLICK_ID,
    PVT_PRODUCT_ID,
    PVT_SURFACE,
    PVT_VARIANT_ID,
    IssuedClick,
    issue_clicks,
    new_click_id,
    normalize_surface,
)
from models.standard_product import StandardProduct, StandardProductVariant, ProductStatus
from services.agent_task_manager import AgentTaskManager
from services.commerce_surface_service import (
    COMMERCE_SURFACE_AGENT_API,
    normalize_commerce_surface,
    payment_capabilities_support_surface,
)
from services.product_exposure_service import (
    build_agent_push_projection_from_standard_variant,
    pick_first_eligible_variant_from_standard_product,
    product_as_standard_variant,
    standard_variant_in_stock,
)
from observability.reliability_metrics import (
    record_catalog_pivot_shadow_compare,
    record_catalog_search,
    record_catalog_upstream_fallback,
    record_traffic_taxonomy,
    record_catalog_upstream_timeout,
    set_catalog_upstream_circuit,
)
from services.traffic_taxonomy_service import attach_traffic_taxonomy, build_traffic_taxonomy
from services.payment_offer_evidence_service import (
    enrich_product_cards_with_payment_offers,
    enrich_product_detail_with_payment_offers,
)

def _resolve_default_agent_api_base() -> str:
    configured = str(os.getenv("AGENT_API_BASE", "") or "").strip().rstrip("/")
    if configured:
        return configured
    # Service-local loopback avoids public TLS handshakes for internal proxy calls.
    port = str(os.getenv("PORT", "8080") or "8080").strip() or "8080"
    return f"http://127.0.0.1:{port}"


AGENT_API_BASE = _resolve_default_agent_api_base()
AGENT_API_KEY = os.getenv("SHOP_GATEWAY_AGENT_API_KEY") or os.getenv("PIVOTA_API_KEY") or os.getenv("AGENT_API_KEY")

logger = logging.getLogger(__name__)

try:
    from services.external_referral_readiness import (
        external_referral_live_verification_reasons,
        should_block_external_referral_runtime,
    )
except ModuleNotFoundError:
    class _FallbackExternalReferralStatus:
        def __init__(self, *, seed_id: Optional[str] = None, matched_via: str = "runtime") -> None:
            self.seed_id = seed_id
            self.status = "healthy"
            self.gating_policy_version = "external_referral_fallback"
            self.matched_via = matched_via
            self.blocker_anomaly_types: List[str] = []
            self.review_anomaly_types: List[str] = []

    async def should_block_external_referral_runtime(
        row: Dict[str, Any],
        *,
        matched_via: str = "runtime",
        allowed_domains: Optional[List[str]] = None,
    ) -> tuple[bool, _FallbackExternalReferralStatus]:
        return False, _FallbackExternalReferralStatus(
            seed_id=str((row or {}).get("id") or "").strip() or None,
            matched_via=matched_via,
        )

    def external_referral_live_verification_reasons(
        status: _FallbackExternalReferralStatus,
    ) -> List[str]:
        return list(status.blocker_anomaly_types)


def _bootstrap_env_int(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except Exception:
        value = default
    return max(min_value, min(max_value, value))


def _bootstrap_env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        value = float(raw) if raw else default
    except Exception:
        value = default
    return max(min_value, min(max_value, value))


def _bootstrap_env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _bootstrap_normalize_surface_source(source: Optional[str]) -> str:
    return str(source or "").strip().lower().replace("_", "-")


def _bootstrap_env_csv_set(name: str, default: set[str]) -> set[str]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return {item for item in default if str(item or "").strip()}
    values: set[str] = set()
    for part in raw.split(","):
        token = _bootstrap_normalize_surface_source(part)
        if token:
            values.add(token)
    return values


_UPSTREAM_HTTP_MAX_CONNECTIONS = _bootstrap_env_int(
    "AGENT_SHOP_UPSTREAM_CLIENT_MAX_CONNECTIONS",
    256,
    min_value=8,
    max_value=2048,
)
_UPSTREAM_HTTP_MAX_KEEPALIVE_CONNECTIONS = _bootstrap_env_int(
    "AGENT_SHOP_UPSTREAM_CLIENT_MAX_KEEPALIVE_CONNECTIONS",
    128,
    min_value=8,
    max_value=2048,
)
_UPSTREAM_HTTP_KEEPALIVE_EXPIRY_SECONDS = _bootstrap_env_float(
    "AGENT_SHOP_UPSTREAM_CLIENT_KEEPALIVE_EXPIRY_SECONDS",
    300.0,
    min_value=5.0,
    max_value=3600.0,
)
_UPSTREAM_HTTP_ENABLE_HTTP2 = _bootstrap_env_bool(
    "AGENT_SHOP_UPSTREAM_CLIENT_HTTP2",
    True,
)
_UPSTREAM_HTTP_WARMUP_ENABLED = _bootstrap_env_bool(
    "AGENT_SHOP_UPSTREAM_CLIENT_WARMUP_ENABLED",
    True,
)
_UPSTREAM_HTTP_WARMUP_TIMEOUT_SECONDS = _bootstrap_env_float(
    "AGENT_SHOP_UPSTREAM_CLIENT_WARMUP_TIMEOUT_SECONDS",
    1.2,
    min_value=0.2,
    max_value=10.0,
)
PIVOT_MULTI_SHADOW_ENABLED = _bootstrap_env_bool(
    "AGENT_SHOP_PIVOT_MULTI_SHADOW_ENABLED",
    False,
)
PIVOT_MULTI_SERVE_ENABLED = _bootstrap_env_bool(
    "AGENT_SHOP_PIVOT_MULTI_SERVE_ENABLED",
    False,
)
PIVOT_MULTI_LIMIT_MULTIPLIER = _bootstrap_env_int(
    "AGENT_SHOP_PIVOT_MULTI_LIMIT_MULTIPLIER",
    4,
    min_value=1,
    max_value=8,
)
PIVOT_MULTI_SERVE_MAX_PAGE = _bootstrap_env_int(
    "AGENT_SHOP_PIVOT_MULTI_SERVE_MAX_PAGE",
    1,
    min_value=1,
    max_value=10,
)
PIVOT_MULTI_SHADOW_SOURCE_ALLOWLIST = _bootstrap_env_csv_set(
    "AGENT_SHOP_PIVOT_MULTI_SHADOW_SOURCE_ALLOWLIST",
    {"shopping_agent", "shopping-agent-ui", "shopping-agent-web", "aurora", "aurora-chatbox"},
)
PIVOT_MULTI_SERVE_SOURCE_ALLOWLIST = _bootstrap_env_csv_set(
    "AGENT_SHOP_PIVOT_MULTI_SERVE_SOURCE_ALLOWLIST",
    {"shopping_agent"},
)
# External offers are part of the normal shopping recall universe. Keep the
# symbol for compatibility with tests and call sites, but retire the env kill
# switch so a stale deployment setting cannot hide future external merchants.
PIVOT_MULTI_SERVE_INCLUDE_EXTERNAL = True
PIVOT_MULTI_SERVE_INCLUDE_INCENTIVES = _bootstrap_env_bool(
    "AGENT_SHOP_PIVOT_MULTI_SERVE_INCLUDE_INCENTIVES",
    True,
)
PIVOT_MULTI_BAD_PRICE_DELTA_RATIO_THRESHOLD = 0.20

_SHARED_UPSTREAM_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_SHARED_UPSTREAM_HTTP_CLIENT_LOCK = asyncio.Lock()
_SHARED_UPSTREAM_HTTP_LIMITS = httpx.Limits(
    max_connections=_UPSTREAM_HTTP_MAX_CONNECTIONS,
    max_keepalive_connections=_UPSTREAM_HTTP_MAX_KEEPALIVE_CONNECTIONS,
    keepalive_expiry=_UPSTREAM_HTTP_KEEPALIVE_EXPIRY_SECONDS,
)


def _build_request_timeout(timeout_seconds: float) -> httpx.Timeout:
    total = max(0.1, float(timeout_seconds or 0.1))
    connect_timeout = min(5.0, total)
    pool_timeout = min(2.0, total)
    return httpx.Timeout(connect=connect_timeout, read=total, write=total, pool=pool_timeout)


async def _get_shared_upstream_http_client() -> httpx.AsyncClient:
    global _SHARED_UPSTREAM_HTTP_CLIENT
    client = _SHARED_UPSTREAM_HTTP_CLIENT
    if client is not None:
        return client
    async with _SHARED_UPSTREAM_HTTP_CLIENT_LOCK:
        client = _SHARED_UPSTREAM_HTTP_CLIENT
        if client is None:
            client = httpx.AsyncClient(
                http2=_UPSTREAM_HTTP_ENABLE_HTTP2,
                limits=_SHARED_UPSTREAM_HTTP_LIMITS,
                timeout=_build_request_timeout(15.0),
            )
            _SHARED_UPSTREAM_HTTP_CLIENT = client
    return client


def _collect_upstream_warmup_urls() -> List[str]:
    urls: List[str] = []
    for base in (
        AGENT_API_BASE,
        MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL,
    ):
        base_url = str(base or "").strip().rstrip("/")
        if not base_url:
            continue
        candidate = f"{base_url}/health"
        if candidate not in urls:
            urls.append(candidate)
    return urls


async def _warm_shared_upstream_http_client() -> None:
    if not _UPSTREAM_HTTP_WARMUP_ENABLED:
        return
    warmup_urls = _collect_upstream_warmup_urls()
    if not warmup_urls:
        return
    client = await _get_shared_upstream_http_client()
    timeout = _build_request_timeout(_UPSTREAM_HTTP_WARMUP_TIMEOUT_SECONDS)

    async def _probe(url: str) -> None:
        try:
            await client.get(
                url,
                timeout=timeout,
                headers={"Cache-Control": "no-cache"},
            )
        except Exception as exc:
            logger.debug(
                "upstream client warmup probe failed",
                extra={"url": url, "error": str(exc)},
            )

    await asyncio.gather(*[_probe(url) for url in warmup_urls], return_exceptions=True)

_MERCHANT_SHOPIFY_CURRENCY_CACHE: Dict[str, tuple[float, str]] = {}
_MERCHANT_SHOPIFY_CURRENCY_TTL_SECONDS = 6 * 60 * 60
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

_REVIEW_MEDIA_IP_LIMIT_STORE: Dict[str, tuple[int, int]] = {}


def _reviews_enabled() -> bool:
    return os.getenv("REVIEWS_ENABLED", "true").lower() == "true"


def _reviews_featured_enabled() -> bool:
    return os.getenv("REVIEWS_FEATURED_ENABLED", "true").lower() == "true"


def _reviews_default_view_override() -> Optional[str]:
    v = (os.getenv("REVIEWS_DEFAULT_VIEW") or "").strip().lower()
    if v in {"merchant", "group"}:
        return v
    return None


def _reviews_media_rpm() -> int:
    raw = (os.getenv("REVIEWS_MEDIA_RPM") or "").strip()
    try:
        v = int(raw) if raw else 120
    except Exception:
        v = 120
    return max(1, min(v, 10_000))


def _reviews_media_import_dir() -> str:
    base = os.getenv("REVIEWS_IMPORT_DIR", os.path.join(os.getcwd(), "tmp", "reviews-imports"))
    return os.path.realpath(base)


def _review_media_client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip() or "unknown"
    return (request.client.host if request.client else None) or "unknown"


# ── Anonymous /invoke throttle ────────────────────────────────────────────────
# POST /agent/shop/v1/invoke is deliberately public (it is the first-party BFF
# and the ai-plugin manifest declares auth:none), but it was also UNMETERED for
# anonymous callers: RateLimitMiddleware only counts requests that carry an API
# key, and the agent-ui proxy authenticates with a trusted key — so the one
# caller class with no identity had no throttle at all (2026-08-08 audit).
#
# UPDATE 2026-08-11: the second sentence is no longer true. RateLimitMiddleware
# now applies an identity-independent ceiling to ALL non-exempt /agent/*
# requests, keyless included, so this route has two independent counters. This
# per-IP one is the finer-grained of the two and stays authoritative for
# /invoke; the middleware's per-IP layer ships DISABLED partly because it would
# duplicate this one at the same default (60/min). If you consolidate them,
# consolidate onto ONE 429 shape — this raises {"detail": ...} while the
# middleware returns {"error": ..., "message": ..., "retry_after": ...}.
#
# NOTE also that _review_media_client_ip above falls back to
# `request.client.host`, which behind Railway is the platform's CGNAT proxy pool
# (measured: every peer in 100.64.0.0/10). For callers that send no
# X-Forwarded-For that collapses distinct clients into one bucket, so one abuser
# can throttle others. Pre-existing, deliberately not changed here to keep this
# a rate-limit-middleware change; it wants its own PR.
# Scope precisely: requests carrying ANY credential (X-API-Key / Bearer /
# X-Checkout-Token) are untouched — the first-party proxy and keyed agents keep
# today's behavior — and only credential-less direct hits are limited per IP.
# SHOP_INVOKE_ANON_RPM tunes it; 0 disables. In-memory per-instance store,
# same precedent as the review-media limiter above.
_INVOKE_ANON_IP_LIMIT_STORE: Dict[str, Tuple[int, int]] = {}
_INVOKE_ANON_IP_LIMIT_MAX_KEYS = 50_000


def _invoke_anon_rpm() -> int:
    try:
        return max(0, int(os.getenv("SHOP_INVOKE_ANON_RPM") or "60"))
    except ValueError:
        return 60


def _request_carries_credential(request: Request) -> bool:
    return bool(
        (request.headers.get("x-api-key") or "").strip()
        or (request.headers.get("authorization") or "").strip()
        or (request.headers.get("x-checkout-token") or "").strip()
    )


# ── money operations need a credential (2026-11-12, owner decision) ─────────────
# The operations below create or change an order or a payment. Their handlers reach
# _proxy_agent_api, which sends the caller's X-Checkout-Token when there is one and
# OTHERWISE this service's own AGENT_API_KEY, so an anonymous caller used to act as
# Pivota's own agent. Now one of these runs only when the request carries either
#   (a) an X-Checkout-Token (forwarded as is; the /agent/v1|v2 route validates it), or
#   (b) an agent API key (X-API-Key, or Authorization: Bearer, read by request_api_key)
#       that resolves to an ACTIVE agent through db.agents.resolve_agent_id_by_api_key,
#       the side-effect-free lookup the /agent/v1 dependency (get_agent_context) runs on
#       (same key format rule, same agent_is_active rule; an internal trusted key is
#       admitted exactly as get_agent_context admits it).
# Anything else is refused with 401 CREDENTIAL_REQUIRED_FOR_MONEY_OPERATION before the
# payload is parsed and before any upstream call. The key lookup only READS (it does
# not count requests, quota or stats; the upstream route does that for the key the call
# is made with, which is the caller's own only with SHOP_INVOKE_FORWARD_CALLER_KEY on,
# see _proxy_agent_api).
#
# EVERY operation the /invoke dispatcher answers must be in exactly one of these two
# sets; tests/test_invoke_money_ops_require_credential.py fails when a new one is not.
INVOKE_MONEY_OPERATIONS: frozenset = frozenset({
    "create_order",                    # -> POST /agent/v1/orders/create
    "create_payment_link",             # -> POST /agent/v2/payments/checkout-sessions
    "submit_payment",                  # -> POST /agent/v1/payments
    "record_payment_offer_evidence",   # -> POST /agent/v1/orders/payment-offer-evidence
})
INVOKE_NON_MONEY_OPERATIONS: frozenset = frozenset({
    "find_products",
    "get_product_detail",
    "get_review_summary",
    "list_sku_reviews",
    "list_group_reviews",
    "list_group_merchants",
    "list_seller_feedback",
    "list_review_entrypoints",
    "resolve_review_intent",
    "find_products_multi",
    "offers.resolve",
    "offers_resolve",
    "offersResolve",
    "find_similar_products",
})
CREDENTIAL_REQUIRED_FOR_MONEY_OPERATION = "CREDENTIAL_REQUIRED_FOR_MONEY_OPERATION"
# Rollback only. Read per call; unset (or anything else) = ON.
_MONEY_OPS_REQUIRE_CREDENTIAL_ENV = "SHOP_INVOKE_MONEY_OPS_REQUIRE_CREDENTIAL"
_MONEY_OPS_REQUIRE_CREDENTIAL_OFF_VALUES = frozenset({"0", "false", "off", "no"})


def _invoke_money_ops_require_credential() -> bool:
    raw = str(os.getenv(_MONEY_OPS_REQUIRE_CREDENTIAL_ENV) or "").strip().lower()
    return raw not in _MONEY_OPS_REQUIRE_CREDENTIAL_OFF_VALUES


# What the keyless step's class means to the money gate when there is no checkout token.
# Classes not named here (and "no class": the keyless mode is off) take the gate's own path.
_MONEY_GATE_REASON_BY_CREDENTIAL_CLASS: Dict[str, Optional[str]] = {
    "trusted_key": None,
    "agent_key": None,
    "none": "no_credential",
    "malformed_key": "malformed_key",
    "unknown_or_inactive_key": "unknown_or_inactive_key",
}


def _agent_key_has_money_gate_format(api_key: str) -> bool:
    """The money gate's key-format rule: an internal trusted key, or the agent key shape.

    The ONE rule, read by the gate below and by _proxy_agent_api before it forwards a caller's
    own key, so the proxy can never send upstream a value the gate would call malformed."""
    return _is_internal_trusted_api_key(api_key) or agent_api_key_format_ok(api_key)


async def _money_operation_refusal_reason(
    request: Request, *, checkout_token: Optional[str], credential_class: Optional[str] = None
) -> Optional[str]:
    """None when the request may run a money operation, else a log-safe reason label.

    `checkout_token` is the DISPATCHER's value, the one the handlers pass to _proxy_agent_api,
    never re-read from the header here: a token the dispatcher normalises away (whitespace only)
    would otherwise pass this check and the proxy would send this service's own key.

    A key lookup that fails, for any reason, answers 503 (fail closed), never "unknown key".
    Never returns or logs a header value.

    `credential_class` is the class the keyless step already gave THIS request (observe or
    enforce). It read the same key by the same rules, so its answer is used and the key is not
    looked up a second time. None (the keyless mode is off) is this function's own path."""
    if checkout_token:
        return None
    if credential_class == "lookup_error":
        # The keyless step could not look the key up and has logged that: fail closed, as below.
        raise db_busy_http_exception()
    if credential_class in _MONEY_GATE_REASON_BY_CREDENTIAL_CLASS:
        return _MONEY_GATE_REASON_BY_CREDENTIAL_CLASS[credential_class]
    api_key = request_api_key(request)
    if not api_key:
        return "no_credential"
    if not _agent_key_has_money_gate_format(api_key):
        return "malformed_key"
    if _is_internal_trusted_api_key(api_key):
        return None
    lookup: Dict[str, Any] = {}
    try:
        agent_id = await resolve_agent_id_by_api_key(api_key, metrics_out=lookup)
    except Exception as exc:  # noqa: BLE001 -- AgentAuthLookupTransientError and anything else
        logger.warning("[shop_invoke] money operation key lookup failed: %s", type(exc).__name__)
        raise db_busy_http_exception() from exc
    if lookup.get("auth_source") == "error":
        # get_agent_by_key answers None when its query failed; that is "could not look".
        logger.warning("[shop_invoke] money operation key lookup failed: lookup_error")
        raise db_busy_http_exception()
    if not agent_id:
        return "unknown_or_inactive_key"
    return None


async def _require_credential_for_money_operation(
    operation: str,
    request: Request,
    *,
    checkout_token: Optional[str],
    credential_class: Optional[str] = None,
) -> None:
    if operation not in INVOKE_MONEY_OPERATIONS or not _invoke_money_ops_require_credential():
        return
    reason = await _money_operation_refusal_reason(
        request, checkout_token=checkout_token, credential_class=credential_class
    )
    if reason is None:
        return
    logger.warning(
        "[shop_invoke] money operation refused: operation=%s reason=%s", operation, reason
    )
    raise HTTPException(
        status_code=401,
        detail={
            "error": CREDENTIAL_REQUIRED_FOR_MONEY_OPERATION,
            "message": (
                "This operation creates or changes an order or a payment. Send an active agent "
                "API key (X-API-Key or Authorization: Bearer) or a checkout token (X-Checkout-Token)."
            ),
            "operation": operation,
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


# ── a caller with its own key acts as itself (flag, default OFF) ───────────────
# _proxy_agent_api used to send this service's own AGENT_API_KEY for every money operation
# that carried no checkout token, also when the caller had presented its OWN agent key. The
# /agent/v1|v2 route then saw this service's agent: the caller's merchant allowlist, rate
# limit, quota, governance status and order ownership were never applied, and the order was
# owned by this service's agent.
# With SHOP_INVOKE_FORWARD_CALLER_KEY on, the key the caller presented (request_api_key: the
# same value the money gate above judged) is what goes upstream, as X-API-Key. Precedence:
# checkout token, then the caller's own key, then (no key presented) this service's key as
# before. A presented key is never swapped for this service's key: the upstream route judges it,
# or, when it does not have the money gate's key format, the proxy answers 401 itself and sends
# nothing upstream.
# Read per call. Only 1/true/on/yes switch it on; unset or anything else is OFF, and OFF is
# the request this route sent before the flag existed.
_FORWARD_CALLER_KEY_ENV = "SHOP_INVOKE_FORWARD_CALLER_KEY"
_FORWARD_CALLER_KEY_ON_VALUES = frozenset({"1", "true", "on", "yes"})
# With the flag on, a presented key that fails the money gate's format rule
# (_agent_key_has_money_gate_format) is answered 401 at the proxy with this fixed body.
_FORWARD_CALLER_KEY_BAD_FORMAT_DETAIL = {"detail": "Invalid API Key format"}


def _invoke_forwards_caller_key() -> bool:
    raw = str(os.getenv(_FORWARD_CALLER_KEY_ENV) or "").strip().lower()
    return raw in _FORWARD_CALLER_KEY_ON_VALUES


# ── keyless callers: off | observe | enforce ────────────────────────────────────
# Owner decision: this route should be closed to callers without a credential. The
# switch is SHOP_INVOKE_KEYLESS_MODE, read per request:
#   off      (unset, empty or ANY other value) the code path before this block existed:
#            nothing below runs, no lookup is made, no line is logged.
#   observe  NO ANSWER CHANGES. The per-address limiter is the one off runs (any credential
#            header skips it). After it, the request is classified and a caller without a
#            verified credential gets one warning line. The observe step never raises.
#   enforce  a caller without a verified credential is answered 401 CREDENTIAL_REQUIRED: the
#            same bytes whatever the operation, payload or headers. The per-address limiter
#            covers every such caller (a header that is merely present no longer skips it),
#            and is consulted before a key is looked up (see _enforce_invoke_keyless).
#
# A header being present is not a credential. A credential is VERIFIED:
#   trusted_key     the internal trusted key (constant-time match), as get_agent_context admits it;
#   checkout_token  the dispatcher's X-Checkout-Token with a valid signature, unexpired, naming
#                   an agent (verify_checkout_token_claims: in process, no database);
#   agent_key       a well-formed agent key (X-API-Key, or Authorization: Bearer) that resolves
#                   to an ACTIVE agent through resolve_agent_id_by_api_key (a read; no quota,
#                   rate limit or stats are counted against the key here).
# Everything else is keyless: none, malformed_key, unknown_or_inactive_key, bad_checkout_token.
# lookup_error means the key could not be looked up: served and logged in observe; in enforce
# 503 (fail closed, the money gate's rule) and never counted by the limiter, so an outage reads
# as 503 and not as 429.
#
# The lines are budgeted per process (SHOP_INVOKE_KEYLESS_LOG_LINES_PER_MINUTE, per credential
# class): the limiter keys on an address the caller can choose, so it does not bound them.
SHOP_INVOKE_KEYLESS_MODE_ENV = "SHOP_INVOKE_KEYLESS_MODE"
INVOKE_KEYLESS_MODE_OFF = "off"
INVOKE_KEYLESS_MODE_OBSERVE = "observe"
INVOKE_KEYLESS_MODE_ENFORCE = "enforce"
CREDENTIAL_REQUIRED = "CREDENTIAL_REQUIRED"
INVOKE_VERIFIED_CREDENTIAL_CLASSES: frozenset = frozenset({"trusted_key", "agent_key", "checkout_token"})
INVOKE_KEYLESS_CREDENTIAL_CLASSES: frozenset = frozenset({
    "none",
    "malformed_key",
    "unknown_or_inactive_key",
    "bad_checkout_token",
    "lookup_error",
})
# One constant body: no operation, no reason, nothing taken from the request.
_CREDENTIAL_REQUIRED_DETAIL: Dict[str, str] = {
    "error": CREDENTIAL_REQUIRED,
    "message": (
        "This endpoint needs a credential. Send an active agent API key in X-API-Key or "
        "Authorization: Bearer."
    ),
}
# The header a first-party server proxy adds to its upstream calls. A hint, never proof.
_INVOKE_PROXY_HOP_HEADER = "x-gateway-proxy-hop"
# (prefix of the lower-cased User-Agent, family). First match wins; the value is never logged.
_INVOKE_USER_AGENT_FAMILIES: Tuple[Tuple[str, str], ...] = (
    ("python-httpx", "python-httpx"),
    ("python", "python-other"),
    ("aiohttp", "python-other"),
    ("axios", "axios"),
    ("node", "node"),
    ("undici", "node"),
    ("curl", "curl"),
    ("go-http-client", "go"),
    ("mozilla/", "browser"),
)
_INVOKE_KNOWN_SOURCE_EXTRA: frozenset = frozenset({"creator-agent"})
_INVOKE_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# Keyless lines per minute, per process and PER LABEL (the credential class; the "key lookup
# failed" and "classification failed" warnings have a label each). A whole number from 1 to
# the maximum; anything else is the default.
SHOP_INVOKE_KEYLESS_LOG_LINES_PER_MINUTE_ENV = "SHOP_INVOKE_KEYLESS_LOG_LINES_PER_MINUTE"
_INVOKE_KEYLESS_LOG_LINES_PER_MINUTE_DEFAULT = 60
_INVOKE_KEYLESS_LOG_LINES_PER_MINUTE_MAX = 10_000
_INVOKE_KEYLESS_LOG_LABEL_LOOKUP_FAILED = "key_lookup_failed"
_INVOKE_KEYLESS_LOG_LABEL_CLASSIFY_FAILED = "classify_failed"
# label -> [minute window, lines logged, lines suppressed]. Labels are this module's own fixed
# words, never caller text, so the store cannot grow.
_INVOKE_KEYLESS_LOG_BUDGET_STORE: Dict[str, List[int]] = {}


def _invoke_keyless_mode() -> str:
    raw = str(os.getenv(SHOP_INVOKE_KEYLESS_MODE_ENV) or "").strip().lower()
    if raw in (INVOKE_KEYLESS_MODE_OBSERVE, INVOKE_KEYLESS_MODE_ENFORCE):
        return raw
    return INVOKE_KEYLESS_MODE_OFF


def _invoke_keyless_log_lines_per_minute() -> int:
    raw = str(os.getenv(SHOP_INVOKE_KEYLESS_LOG_LINES_PER_MINUTE_ENV) or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 5:
        value = int(raw)
        if 1 <= value <= _INVOKE_KEYLESS_LOG_LINES_PER_MINUTE_MAX:
            return value
    return _INVOKE_KEYLESS_LOG_LINES_PER_MINUTE_DEFAULT


def _invoke_keyless_log_clock() -> float:
    # Its own function so a test moves this clock and no other.
    return time.monotonic()


def _invoke_keyless_log_allowed(label: str) -> bool:
    """Spend one line of `label`'s budget for this minute; False when it has none left.

    A label that ran out gets ONE summary line, with how many lines were dropped, when its
    minute is over: written at the next keyless event of any label. So a flood costs at most
    budget + 1 lines per label per minute per process."""
    window = int(_invoke_keyless_log_clock() // 60)
    for other, state in _INVOKE_KEYLESS_LOG_BUDGET_STORE.items():
        if state[0] != window:
            if state[2] > 0:
                logger.warning(
                    "[shop_invoke] keyless lines suppressed: label=%s suppressed=%d", other, state[2]
                )
            state[:] = [window, 0, 0]
    state = _INVOKE_KEYLESS_LOG_BUDGET_STORE.setdefault(label, [window, 0, 0])
    if state[1] >= _invoke_keyless_log_lines_per_minute():
        state[2] += 1
        return False
    state[1] += 1
    return True


def _classify_invoke_credential_in_process(
    request: Request, *, checkout_token: Optional[str]
) -> Tuple[Optional[str], Optional[str], str]:
    """The part of the classification that needs no lookup: (class, None, "") when the request
    is decided here, else (None, the well-formed key to look up, the class it has when that key
    is not an active agent's).

    `checkout_token` is the dispatcher's stripped value (whitespace only = none), the one the
    money handlers forward."""
    api_key = request_api_key(request)
    if api_key and _is_internal_trusted_api_key(api_key):
        return "trusted_key", None, ""
    token_class: Optional[str] = None
    if checkout_token:
        try:
            verify_checkout_token_claims(checkout_token)
            return "checkout_token", None, ""
        except Exception:  # noqa: BLE001 -- bad format, signature, expiry, or no secret configured
            token_class = "bad_checkout_token"
    if not api_key:
        return token_class or "none", None, ""
    # The money gate's ONE format rule (the trusted key was answered above).
    if not _agent_key_has_money_gate_format(api_key):
        return token_class or "malformed_key", None, ""
    return None, api_key, token_class or "unknown_or_inactive_key"


async def _lookup_invoke_agent_key_class(api_key: str, class_when_not_active: str) -> str:
    """agent_key, lookup_error, or `class_when_not_active`. Never raises, never logs the key."""
    lookup: Dict[str, Any] = {}
    try:
        agent_id = await resolve_agent_id_by_api_key(api_key, metrics_out=lookup)
    except Exception as exc:  # noqa: BLE001 -- AgentAuthLookupTransientError and anything else
        if _invoke_keyless_log_allowed(_INVOKE_KEYLESS_LOG_LABEL_LOOKUP_FAILED):
            logger.warning("[shop_invoke] keyless-mode key lookup failed: %s", type(exc).__name__)
        return "lookup_error"
    if lookup.get("auth_source") == "error":
        # get_agent_by_key answers None when its query failed; that is "could not look".
        if _invoke_keyless_log_allowed(_INVOKE_KEYLESS_LOG_LABEL_LOOKUP_FAILED):
            logger.warning("[shop_invoke] keyless-mode key lookup failed: lookup_error")
        return "lookup_error"
    if agent_id:
        return "agent_key"
    return class_when_not_active


async def _classify_invoke_credential(request: Request, *, checkout_token: Optional[str]) -> str:
    """The credential class of an /invoke request; never a header value.

    The cheap in-process checks run first, so a request with a valid checkout token or the
    trusted key costs no database lookup."""
    credential_class, api_key, class_when_not_active = _classify_invoke_credential_in_process(
        request, checkout_token=checkout_token
    )
    if credential_class is not None:
        return credential_class
    return await _lookup_invoke_agent_key_class(str(api_key), class_when_not_active)


def _invoke_user_agent_family(request: Request) -> str:
    raw = (request.headers.get("user-agent") or "").strip().lower()
    if not raw:
        return "none"
    for prefix, family in _INVOKE_USER_AGENT_FAMILIES:
        if raw.startswith(prefix):
            return family
    return "other"


def _invoke_origin_label(request: Request) -> str:
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return "none"
    return "first_party" if origin.rstrip("/").lower() in FIRST_PARTY_ORIGINS else "other"


def _invoke_source_label(metadata: Any) -> str:
    raw = metadata.get("source") if isinstance(metadata, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return "none"
    label = _normalize_surface_source(raw)
    if label in SHOPPING_MULTI_SOURCES or label in _INVOKE_KNOWN_SOURCE_EXTRA:
        return label
    return "other"


def _invoke_request_id_label(request: Request) -> str:
    # The request-log middleware keeps a caller's own X-Request-Id, so it is caller text:
    # only a plain id is logged as is, anything else as a short hash of it.
    raw = getattr(getattr(request, "state", None), "request_id", None)
    if not isinstance(raw, str) or not raw:
        return "none"
    if _INVOKE_SAFE_REQUEST_ID_RE.match(raw):
        return raw
    return "h_" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _log_invoke_keyless_request(
    request: Request, *, mode: str, operation: str, credential_class: str, metadata: Any
) -> None:
    """The ONE line per keyless request, within the class's budget for the minute. Fixed
    vocabulary only: no header value, no address, no payload, no operation text outside the
    two known sets."""
    if not _invoke_keyless_log_allowed(credential_class):
        return
    known = operation in INVOKE_MONEY_OPERATIONS or operation in INVOKE_NON_MONEY_OPERATIONS
    logger.warning(
        "[shop_invoke] keyless request: mode=%s op=%s cred=%s ua=%s origin=%s hop=%s source=%s request_id=%s",
        mode,
        operation if known else "other",
        credential_class,
        _invoke_user_agent_family(request),
        _invoke_origin_label(request),
        "1" if (request.headers.get(_INVOKE_PROXY_HOP_HEADER) or "").strip() else "0",
        _invoke_source_label(metadata),
        _invoke_request_id_label(request),
    )


def _raise_invoke_anon_rate_limited() -> None:
    raise HTTPException(
        status_code=429,
        detail="Too many anonymous requests; slow down or authenticate with an API key.",
        headers={"Retry-After": "60"},
    )


async def _observe_invoke_keyless(
    operation: str, request: Request, *, checkout_token: Optional[str], metadata: Any
) -> Optional[str]:
    """observe: classify and log. It answers nothing and never raises, so no answer changes.

    Runs AFTER the limiter off runs, so a request that limiter answers is not classified.
    Returns the class for the money gate, or None when the request could not be classified
    (the money gate then looks for itself, as in off)."""
    try:
        credential_class = await _classify_invoke_credential(request, checkout_token=checkout_token)
        request.state.shop_invoke_credential_class = credential_class
        if credential_class not in INVOKE_VERIFIED_CREDENTIAL_CLASSES:
            _log_invoke_keyless_request(
                request,
                mode=INVOKE_KEYLESS_MODE_OBSERVE,
                operation=operation,
                credential_class=credential_class,
                metadata=metadata,
            )
        return credential_class
    except Exception as exc:  # noqa: BLE001 -- observing must never change the answer
        # None, never a class: the money gate then judges the request itself, as in off. A class
        # handed over from a classification that did not finish could admit a money operation.
        try:
            if _invoke_keyless_log_allowed(_INVOKE_KEYLESS_LOG_LABEL_CLASSIFY_FAILED):
                logger.warning("[shop_invoke] keyless-mode classification failed: %s", type(exc).__name__)
        except Exception:  # noqa: BLE001 -- nor may the line about the failure
            pass
        return None


async def _enforce_invoke_keyless(
    operation: str, request: Request, *, checkout_token: Optional[str], metadata: Any
) -> str:
    """enforce: returns the class of a VERIFIED caller, raises for everyone else.

    Order, chosen so that (a) a verified caller is never counted by the per-address limiter and
    (b) keys the caller makes up cannot buy one database lookup per request:
      1. the in-process checks: trusted key, a checkout token that verifies. Verified: return.
      2. no well-formed key: unverified without a lookup. Limiter, line, 401.
      3. a well-formed key. Unless the auth cache already holds its answer, the limiter is
         CONSULTED first (read only): an address that is over budget gets 429 and no lookup.
         Otherwise the key is looked up. An active agent's: return, nothing counted. A lookup
         that could not run: line, 503, nothing counted. Anything else: the limiter COUNTS it
         now (429 over budget), then line and 401.
    So an address pays for at most one lookup per unit of its limiter budget per minute, and an
    over-budget request with a key that is not in the cache is answered 429 unlooked, even when
    the key is a real one: it is served again once the minute is over."""
    address = _review_media_client_ip(request)
    credential_class, api_key, class_when_not_active = _classify_invoke_credential_in_process(
        request, checkout_token=checkout_token
    )
    if credential_class is None:
        if not agent_auth_cache_has(str(api_key)) and _invoke_anon_over_budget(address):
            _raise_invoke_anon_rate_limited()
        credential_class = await _lookup_invoke_agent_key_class(str(api_key), class_when_not_active)
    request.state.shop_invoke_credential_class = credential_class
    if credential_class in INVOKE_VERIFIED_CREDENTIAL_CLASSES:
        return credential_class
    if credential_class != "lookup_error" and not _check_invoke_anon_rate_limit(address):
        _raise_invoke_anon_rate_limited()
    _log_invoke_keyless_request(
        request,
        mode=INVOKE_KEYLESS_MODE_ENFORCE,
        operation=operation,
        credential_class=credential_class,
        metadata=metadata,
    )
    if credential_class == "lookup_error":
        raise db_busy_http_exception()
    raise HTTPException(
        status_code=401,
        detail=dict(_CREDENTIAL_REQUIRED_DETAIL),
        headers={"WWW-Authenticate": "Bearer"},
    )


def _invoke_anon_over_budget(ip: str) -> bool:
    """Whether _check_invoke_anon_rate_limit would refuse this address now. Read only."""
    rpm = _invoke_anon_rpm()
    if rpm == 0:
        return False
    prev = _INVOKE_ANON_IP_LIMIT_STORE.get(ip)
    return bool(prev and prev[0] == int(time.time() // 60) and prev[1] >= rpm)


def _check_invoke_anon_rate_limit(ip: str) -> bool:
    rpm = _invoke_anon_rpm()
    if rpm == 0:
        return True
    window = int(time.time() // 60)
    if len(_INVOKE_ANON_IP_LIMIT_STORE) > _INVOKE_ANON_IP_LIMIT_MAX_KEYS:
        # Bound memory against IP-cycling: drop entries from past windows.
        stale = [k for k, v in _INVOKE_ANON_IP_LIMIT_STORE.items() if v[0] != window]
        for k in stale:
            _INVOKE_ANON_IP_LIMIT_STORE.pop(k, None)
    prev = _INVOKE_ANON_IP_LIMIT_STORE.get(ip)
    if prev and prev[0] == window:
        if prev[1] >= rpm:
            return False
        _INVOKE_ANON_IP_LIMIT_STORE[ip] = (window, prev[1] + 1)
        return True
    _INVOKE_ANON_IP_LIMIT_STORE[ip] = (window, 1)
    return True


def _check_review_media_rate_limit(ip: str) -> bool:
    rpm = _reviews_media_rpm()
    window = int(time.time() // 60)
    prev = _REVIEW_MEDIA_IP_LIMIT_STORE.get(ip)
    if prev and prev[0] == window:
        if prev[1] >= rpm:
            return False
        _REVIEW_MEDIA_IP_LIMIT_STORE[ip] = (window, prev[1] + 1)
        return True
    _REVIEW_MEDIA_IP_LIMIT_STORE[ip] = (window, 1)
    return True


def _set_media_cache_headers(resp: Response, etag: Optional[str]) -> None:
    resp.headers["Cache-Control"] = "private, max-age=300"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if etag:
        resp.headers["ETag"] = f"\"{etag}\""


def _get_cached_merchant_shopify_currency(merchant_id: str) -> Optional[str]:
    mid = (merchant_id or "").strip()
    if not mid:
        return None
    hit = _MERCHANT_SHOPIFY_CURRENCY_CACHE.get(mid)
    if not hit:
        return None
    expires_at, currency = hit
    if expires_at < time.time():
        _MERCHANT_SHOPIFY_CURRENCY_CACHE.pop(mid, None)
        return None
    return currency


def _set_cached_merchant_shopify_currency(merchant_id: str, currency: str) -> None:
    mid = (merchant_id or "").strip()
    cur = (currency or "").strip().upper()
    if not mid or not cur:
        return
    _MERCHANT_SHOPIFY_CURRENCY_CACHE[mid] = (
        time.time() + _MERCHANT_SHOPIFY_CURRENCY_TTL_SECONDS,
        cur,
    )


async def _resolve_shopify_currency_for_merchant(merchant_id: str) -> Optional[str]:
    cached = _get_cached_merchant_shopify_currency(merchant_id)
    if cached or is_synthetic_call():  # our own eval traffic makes no Admin call: the cached value or none
        return cached

    try:
        from services.merchant_store_service import get_merchant_active_stores
        from adapters.product_adapters import ShopifyProductAdapter

        stores = await get_merchant_active_stores(merchant_id)
        shopify_store = next(
            (
                s
                for s in stores
                if (s.get("platform") or "").lower() == "shopify"
                and (s.get("domain") or "").strip()
                and (s.get("api_key") or "").strip()
            ),
            None,
        )
        if not shopify_store:
            return None

        shop_domain = str(shopify_store["domain"]).strip()
        access_token = str(shopify_store["api_key"]).strip()
        cur = await ShopifyProductAdapter.fetch_shop_currency(
            shop_domain=shop_domain,
            access_token=access_token,
        )
        if cur:
            _set_cached_merchant_shopify_currency(merchant_id, cur)
        return cur
    except Exception:
        return None

async def _close_shared_upstream_http_client() -> None:
    global _SHARED_UPSTREAM_HTTP_CLIENT
    client = _SHARED_UPSTREAM_HTTP_CLIENT
    if client is None:
        return
    _SHARED_UPSTREAM_HTTP_CLIENT = None
    try:
        await client.aclose()
    except Exception:
        logger.debug("failed to close shared upstream http client", exc_info=True)


@asynccontextmanager
async def _shopping_gateway_router_lifespan(_: Any):
    if _UPSTREAM_HTTP_WARMUP_ENABLED:
        # Fire-and-forget warmup so deploy healthchecks are not blocked.
        asyncio.create_task(_warm_shared_upstream_http_client())
    try:
        yield
    finally:
        await _close_shared_upstream_http_client()


router = APIRouter(
    prefix="/agent/shop/v1",
    tags=["Shopping Gateway"],
    lifespan=_shopping_gateway_router_lifespan,
)
DEV_MODE = os.getenv("APP_ENV", "dev") != "production"

# Bounded queue + worker pool for heavy agent work.
agent_task_manager = AgentTaskManager.from_env()


def _env_int(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except Exception:
        value = default
    return max(min_value, min(max_value, value))


def _env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        value = float(raw) if raw else default
    except Exception:
        value = default
    return max(min_value, min(max_value, value))


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


SEARCH_ORCHESTRATOR_UNIFIED = _env_bool(
    "SEARCH_ORCHESTRATOR_UNIFIED",
    True,
)
SEARCH_FRAGRANCE_SEMANTIC_RETRY = _env_bool(
    "SEARCH_FRAGRANCE_SEMANTIC_RETRY",
    True,
)
SEARCH_EXTERNAL_HARD_RULE_PRUNE = _env_bool(
    "SEARCH_EXTERNAL_HARD_RULE_PRUNE",
    True,
)
SEARCH_LIMIT_MAX = _env_int(
    "AGENT_SEARCH_LIMIT_MAX",
    200,
    min_value=1,
    max_value=200,
)


def _clamp_search_limit(raw_limit: Any, *, fallback: int = 20) -> int:
    try:
        limit = int(raw_limit) if raw_limit is not None else int(fallback)
    except Exception:
        limit = int(fallback)
    return max(1, min(limit, SEARCH_LIMIT_MAX))


async def _enrich_product_cards_with_savings_evidence(
    product_payloads: List[Dict[str, Any]],
    *,
    merchant_id: str,
    payment_context: Optional[PivotPaymentContext] = None,
    market: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if not product_payloads:
        return product_payloads
    try:
        product_payloads = await enrich_product_cards_with_payment_offers(
            product_payloads,
            merchant_id=merchant_id,
            payment_context=payment_context,
            market=market,
        )
        return product_payloads
    except Exception as exc:
        logger.warning(
            "savings.card_enrichment.batch_failed",
            extra={
                "merchant_id": merchant_id,
                "product_count": len(product_payloads),
                "error": type(exc).__name__,
            },
        )

    isolated: List[Dict[str, Any]] = []
    for product in product_payloads:
        if not isinstance(product, dict):
            continue
        try:
            single = await enrich_product_cards_with_payment_offers(
                [product],
                merchant_id=merchant_id,
                payment_context=payment_context,
                market=market,
            )
            isolated.append(single[0] if single else product)
        except Exception as exc:
            product["savings_evidence_status"] = "unavailable"
            logger.warning(
                "savings.card_enrichment.item_failed",
                extra={
                    "merchant_id": merchant_id,
                    "product_id": product.get("product_id") or product.get("id"),
                    "error": type(exc).__name__,
                },
            )
            isolated.append(product)
    return isolated


def _classify_query_semantic_class(query: Optional[str]) -> str:
    return classify_query_semantic_class(query)


def _build_fragrance_semantic_retry_query(query: Optional[str]) -> Optional[str]:
    q = str(query or "").strip().lower()
    if not q:
        return None
    tokens = re.findall(r"[a-z0-9]+", q)
    if not tokens:
        return None
    drop_tokens = {
        "a",
        "an",
        "and",
        "for",
        "with",
        "the",
        "to",
        "beauty",
        "cosmetics",
        "makeup",
        "tool",
        "tools",
        "brush",
        "brushes",
        "kit",
    }
    keep: List[str] = []
    for token in tokens:
        if token in drop_tokens:
            continue
        if token in keep:
            continue
        keep.append(token)
        if len(keep) >= 8:
            break
    if not keep:
        return None
    has_core_fragrance_term = any(
        token in {"perfume", "perfumes", "fragrance", "fragrances", "parfum", "parfums", "cologne", "mist"}
        for token in keep
    )
    if not has_core_fragrance_term:
        keep.append("fragrance")
    retry_query = " ".join(keep)
    if retry_query != q:
        return retry_query

    # Avoid no-op retries like query="perfume".
    # We intentionally append compact semantic expansions to broaden recall.
    expansions = [
        "fragrance",
        "parfum",
        "cologne",
        "body mist",
        "eau de parfum",
        "eau de toilette",
    ]
    expanded_parts: List[str] = [q]
    for term in expansions:
        if term in q:
            continue
        expanded_parts.append(term)
    expanded_query = " ".join(expanded_parts).strip()
    return expanded_query if expanded_query and expanded_query != q else None


def _normalize_budget_currency(raw: Optional[str]) -> Optional[str]:
    token = str(raw or "").strip().lower()
    if not token:
        return None
    if token in {"€", "eur", "euro", "euros"}:
        return "EUR"
    if token in {"$", "usd", "dollar", "dollars"}:
        return "USD"
    if token in {"£", "gbp", "pound", "pounds"}:
        return "GBP"
    return None


_BUDGET_FX_CACHE_TTL_SECONDS = 900.0
_BUDGET_FX_RATE_CACHE: Dict[Tuple[str, str], Tuple[Optional[float], Optional[str], float]] = {}
# USD per unit; the LAST fallback after the stored snapshot and the latest-rate API. Translates a shopper's
# budget into an offer currency, never prices an offer (ADR-024 commitment 5). Every served market's currency
# must be here (ADR-026 P0): without SGD an SG offer's budget bound was unresolvable whenever the API was down.
# SGD/AUD approximate 2026-10 (USD/SGD ~1.27; AUD/SGD 0.888); AGENT_SHOP_BUDGET_FX_USD_RATES overrides any entry.
_DEFAULT_BUDGET_FX_USD_RATES: Dict[str, float] = {
    "USD": 1.0,
    "EUR": 1.09,
    "GBP": 1.27,
    "CNY": 0.14,
    "JPY": 0.0067,
    "SGD": 0.79,
    "AUD": 0.70,
}
_BUDGET_FX_LATEST_FALLBACK_ENABLED = _env_bool(
    "AGENT_SHOP_BUDGET_FX_LATEST_FALLBACK_ENABLED",
    True,
)
_BUDGET_FX_STATIC_FALLBACK_ENABLED = _env_bool(
    "AGENT_SHOP_BUDGET_FX_STATIC_FALLBACK_ENABLED",
    True,
)
_BUDGET_FX_LATEST_BASE_URL = str(
    os.getenv("AGENT_SHOP_BUDGET_FX_LATEST_BASE_URL", "https://api.exchangerate.host") or ""
).strip().rstrip("/")
_BUDGET_FX_LATEST_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_BUDGET_FX_LATEST_TIMEOUT_SECONDS",
    1.5,
    min_value=0.2,
    max_value=10.0,
)


def _parse_budget_fx_rates_payload(raw_rates: Any) -> Dict[str, Any]:
    if isinstance(raw_rates, dict):
        return raw_rates
    if isinstance(raw_rates, str):
        try:
            parsed = json.loads(raw_rates)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _load_budget_fx_usd_rates() -> Dict[str, float]:
    raw = str(os.getenv("AGENT_SHOP_BUDGET_FX_USD_RATES", "") or "").strip()
    if not raw:
        return dict(_DEFAULT_BUDGET_FX_USD_RATES)
    try:
        parsed = json.loads(raw)
    except Exception:
        return dict(_DEFAULT_BUDGET_FX_USD_RATES)
    if not isinstance(parsed, dict):
        return dict(_DEFAULT_BUDGET_FX_USD_RATES)
    normalized = dict(_DEFAULT_BUDGET_FX_USD_RATES)
    for key, value in parsed.items():
        currency = str(key or "").strip().upper()
        try:
            rate = float(value)
        except Exception:
            continue
        if currency and rate > 0:
            normalized[currency] = rate
    return normalized


_BUDGET_FX_USD_RATES = _load_budget_fx_usd_rates()
_BUDGET_FX_STATIC_SOURCE = (
    "env_usd_base_rates"
    if str(os.getenv("AGENT_SHOP_BUDGET_FX_USD_RATES", "") or "").strip()
    else "static_default"
)


def _coerce_budget_fx_snapshot(snapshot: Any) -> Dict[str, Any]:
    if isinstance(snapshot, dict):
        return snapshot
    try:
        return dict(snapshot or {})
    except Exception:
        return {}


async def _lookup_budget_fx_latest_rate(
    from_currency: Optional[str],
    to_currency: Optional[str],
) -> Tuple[Optional[float], Optional[str]]:
    if not _BUDGET_FX_LATEST_FALLBACK_ENABLED:
        return None, None

    source_currency = str(from_currency or "").strip().upper()
    target_currency = str(to_currency or "").strip().upper()
    if not source_currency or not target_currency:
        return None, None

    base_url = _BUDGET_FX_LATEST_BASE_URL
    if not base_url:
        return None, None

    try:
        async with httpx.AsyncClient(
            timeout=_build_request_timeout(_BUDGET_FX_LATEST_TIMEOUT_SECONDS)
        ) as client:
            response = await client.get(
                f"{base_url}/latest",
                params={
                    "base": source_currency,
                    "symbols": target_currency,
                },
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        logger.info(
            "multi.budget_fx.latest_lookup.failed",
            extra={
                "event": "multi.budget_fx.latest_lookup.failed",
                "from_currency": source_currency,
                "to_currency": target_currency,
                "error": str(exc),
            },
        )
        return None, None

    rates = payload.get("rates") if isinstance(payload, dict) else None
    if not isinstance(rates, dict):
        return None, None

    raw_rate = rates.get(target_currency)
    try:
        if raw_rate is not None and float(raw_rate) > 0:
            return float(raw_rate), "latest_rate_api"
    except Exception:
        return None, None
    return None, None


def _lookup_budget_fx_static_rate(
    from_currency: Optional[str],
    to_currency: Optional[str],
) -> Tuple[Optional[float], Optional[str]]:
    if not _BUDGET_FX_STATIC_FALLBACK_ENABLED:
        return None, None
    source_currency = str(from_currency or "").strip().upper()
    target_currency = str(to_currency or "").strip().upper()
    if not source_currency or not target_currency:
        return None, None
    if source_currency == target_currency:
        return 1.0, "same_currency"
    source_rate = _BUDGET_FX_USD_RATES.get(source_currency)
    target_rate = _BUDGET_FX_USD_RATES.get(target_currency)
    try:
        if source_rate is not None and target_rate is not None:
            source_rate = float(source_rate)
            target_rate = float(target_rate)
            if source_rate > 0 and target_rate > 0:
                return source_rate / target_rate, _BUDGET_FX_STATIC_SOURCE
    except Exception:
        return None, None
    return None, None


async def _lookup_budget_fx_rate(
    from_currency: Optional[str],
    to_currency: Optional[str],
) -> Tuple[Optional[float], Optional[str]]:
    source_currency = str(from_currency or "").strip().upper()
    target_currency = str(to_currency or "").strip().upper()
    if not source_currency or not target_currency:
        return None, None
    if source_currency == target_currency:
        return 1.0, "same_currency"

    cache_key = (source_currency, target_currency)
    cached = _BUDGET_FX_RATE_CACHE.get(cache_key)
    now = time.time()
    if cached and (now - cached[2]) < _BUDGET_FX_CACHE_TTL_SECONDS:
        return cached[0], cached[1]

    async def _fetch_snapshot(base_currency: str) -> Optional[Dict[str, Any]]:
        return await database.fetch_one(
            """
            SELECT rates, base_currency
            FROM x402_exchange_rates
            WHERE base_currency = :base_currency
              AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC
            LIMIT 1
            """,
            {"base_currency": base_currency},
        )

    direct_snapshot = _coerce_budget_fx_snapshot(await _fetch_snapshot(source_currency))
    direct_rates = _parse_budget_fx_rates_payload(direct_snapshot.get("rates"))
    direct_value = direct_rates.get(target_currency)
    try:
        if direct_value is not None and float(direct_value) > 0:
            rate = float(direct_value)
            _BUDGET_FX_RATE_CACHE[cache_key] = (rate, "x402_snapshot_direct", now)
            return rate, "x402_snapshot_direct"
    except Exception:
        pass

    reverse_snapshot = _coerce_budget_fx_snapshot(await _fetch_snapshot(target_currency))
    reverse_rates = _parse_budget_fx_rates_payload(reverse_snapshot.get("rates"))
    reverse_value = reverse_rates.get(source_currency)
    try:
        if reverse_value is not None and float(reverse_value) > 0:
            rate = 1.0 / float(reverse_value)
            _BUDGET_FX_RATE_CACHE[cache_key] = (rate, "x402_snapshot_reverse", now)
            return rate, "x402_snapshot_reverse"
    except Exception:
        pass

    latest_rate, latest_source = await _lookup_budget_fx_latest_rate(
        source_currency,
        target_currency,
    )
    try:
        if latest_rate is not None and float(latest_rate) > 0:
            rate = float(latest_rate)
            _BUDGET_FX_RATE_CACHE[cache_key] = (rate, latest_source, now)
            return rate, latest_source
    except Exception:
        pass

    static_rate, static_source = _lookup_budget_fx_static_rate(
        source_currency,
        target_currency,
    )
    try:
        if static_rate is not None and float(static_rate) > 0:
            rate = float(static_rate)
            _BUDGET_FX_RATE_CACHE[cache_key] = (rate, static_source, now)
            return rate, static_source
    except Exception:
        pass

    _BUDGET_FX_RATE_CACHE[cache_key] = (None, None, now)
    return None, None


_ISO_CURRENCY_SHAPE = re.compile(r"[A-Za-z]{3}")


def _observed_currency(*candidates: Any) -> Optional[str]:
    """The first currency any source actually asserted, or None.

    NO `or "USD"` tail. A chain ending in a constant emits a value no source
    asserted AND destroys the question — with the field always populated,
    nothing downstream can ask "what currency is this actually?" (#1634).

    Whitespace-only is not an assertion either, so it collapses to None rather
    than surviving as a truthy string that a `typeof x === 'string'` consumer
    would accept.

    ONE resolver for every external-seed projection. Two sites open-coding this
    is how the tail came back the first time: the fix landed on the projection
    and missed the ranked-candidate path, and a mutation run showed the second
    site had no test at all.

    Measured on prod 2026-07-30 before the tail was removed: 159 of 11,381
    active seeds carry no currency, and ZERO of those carry a price — so this is
    latent, not a live wrong-price bug, and a zero delta after deploy is the
    expected result.
    """
    for candidate in candidates:
        # ⚠️ isinstance BEFORE str(). `seed_data` is untyped JSON, so a currency
        # can arrive as a dict, list or int. `str()` turned those into truthy
        # strings — `{"code": "INR"}` became `"{'CODE': 'INR'}"` — which then
        # PASSED `isQuotableFeedItem`'s `typeof === 'string'` check and got
        # published as the currency code. On the old code they were non-strings
        # and the gate dropped them safely, so stringifying was a REGRESSION
        # that created exactly the case this function's docstring warns about.
        if not isinstance(candidate, str):
            continue
        text = candidate.strip().upper()
        # ISO-4217 shape. Without it a sentinel like "unknown" projects as the
        # currency code "UNKNOWN" and clears the quotable gate — a plausible,
        # publishable, wrong value. Anything that is not three letters is not a
        # currency anyone asserted.
        if _ISO_CURRENCY_SHAPE.fullmatch(text):
            return text
    return None


async def _budget_allows_price(
    *,
    price_amount: Any,
    price_currency: Optional[str],
    budget_currency: Optional[str],
    price_min: Optional[float],
    price_max: Optional[float],
) -> Tuple[bool, Dict[str, Any]]:
    diagnostics: Dict[str, Any] = {}
    amount = _coerce_float(price_amount)
    currency = str(price_currency or "").strip().upper() or None

    comparable_amount = amount
    comparable_currency = currency
    if budget_currency and comparable_currency and comparable_currency != budget_currency:
        fx_rate, fx_source = await _lookup_budget_fx_rate(comparable_currency, budget_currency)
        if fx_rate is None or comparable_amount is None:
            diagnostics["budget_fx_unresolved"] = True
            diagnostics["budget_candidate_currency"] = comparable_currency
            diagnostics["budget_currency"] = budget_currency
            return False, diagnostics
        comparable_amount = comparable_amount * fx_rate
        comparable_currency = budget_currency
        diagnostics["budget_fx_applied"] = True
        diagnostics["budget_fx_rate"] = fx_rate
        diagnostics["budget_fx_source"] = fx_source
        diagnostics["budget_candidate_currency"] = currency
        diagnostics["budget_comparison_currency"] = budget_currency

    # An amount with NO currency cannot be compared to a budget. Falling through
    # would compare the bare number against price_min/price_max as though it were
    # already in the budget's currency — the same fabrication the `or "USD"`
    # removal above exists to end, one layer down. Refuse, and say why.
    #
    # Only when a budget constraint actually exists: with no min, no max and no
    # budget currency the currency is irrelevant and excluding would be a
    # regression.
    _budget_constrained = (
        price_min is not None or price_max is not None or budget_currency is not None
    )
    # `price_currency is None`, NOT `comparable_currency is None`. The two differ
    # and the difference is a whole lane: the internal/connected caller passes
    # `str(product.currency or "").strip().upper()`, which is `""` — not None —
    # for a cached row with a blank currency, and `""` collapses to None inside
    # this function. Keying on the collapsed value silently dropped those rows
    # too, a recall change on a lane this fix never measured and does not claim
    # to touch (the 159/11,381 measurement covers external_product_seeds only;
    # StandardProduct.currency is a required str that pydantic accepts as "").
    #
    # Keying on the ARGUMENT means only a caller that genuinely has no
    # observation — the seed lane, which now passes None from
    # `_observed_currency` — triggers the refusal. A blank string keeps its
    # pre-existing behaviour until someone measures that cohort.
    if _budget_constrained and comparable_amount is not None and price_currency is None:
        diagnostics["budget_currency_unknown"] = True
        return False, diagnostics

    if price_min is not None and comparable_amount is not None and comparable_amount < price_min:
        return False, diagnostics
    if price_max is not None and comparable_amount is not None and comparable_amount > price_max:
        return False, diagnostics
    return True, diagnostics


def _normalized_intent_term_match(text: Optional[str], term: Optional[str]) -> bool:
    source = re.sub(r"[^a-z0-9]+", " ", _strip_accents(str(text or "").lower())).strip()
    target = re.sub(r"[^a-z0-9]+", " ", _strip_accents(str(term or "").lower())).strip()
    if not source or not target:
        return False
    parts = [re.escape(part) for part in re.split(r"\s+", target) if part]
    if not parts:
        return False
    pattern = r"\s+".join(parts)
    return re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", source) is not None


def _normalized_intent_terms_match(text: Optional[str], terms: list[str]) -> bool:
    return any(_normalized_intent_term_match(text, term) for term in terms if term)


def _normalize_product_visible_attributes(product: StandardProduct) -> Dict[str, List[str]]:
    raw = getattr(product, "visible_attributes", None) or {}
    if not isinstance(raw, dict):
        return {}
    normalized: Dict[str, List[str]] = {}
    for bucket, values in raw.items():
        bucket_name = str(bucket or "").strip()
        if not bucket_name:
            continue
        if isinstance(values, str):
            items = [values]
        elif isinstance(values, list):
            items = values
        else:
            continue
        deduped: List[str] = []
        for value in items:
            label = str(value or "").strip()
            if label and label not in deduped:
                deduped.append(label)
        if deduped:
            normalized[bucket_name] = deduped
    return normalized


def _product_visible_attribute_label_matches(
    product_visible_attributes: Dict[str, List[str]],
    *,
    bucket: Optional[str],
    label: Optional[str],
) -> bool:
    bucket_name = str(bucket or "").strip()
    target_label = str(label or "").strip()
    if not bucket_name or not target_label:
        return False
    return target_label in (product_visible_attributes.get(bucket_name) or [])


def _record_matched_visible_attribute(
    matched_visible_attributes: Dict[str, List[str]],
    *,
    bucket: Optional[str],
    label: Optional[str],
) -> None:
    bucket_name = str(bucket or "").strip()
    target_label = str(label or "").strip()
    if not bucket_name or not target_label:
        return
    bucket_values = matched_visible_attributes.setdefault(bucket_name, [])
    if target_label not in bucket_values:
        bucket_values.append(target_label)


_SKINCARE_INGREDIENT_PROFILES: Dict[str, Dict[str, Any]] = {
    "ascorbic_acid": {
        "display_name": "Vitamin C",
        "aliases": ["ascorbic acid", "vitamin c", "l ascorbic acid"],
        "expected_step_families": ["serum", "treatment"],
    },
    "azelaic_acid": {
        "display_name": "Azelaic Acid",
        "aliases": ["azelaic acid", "azelaic"],
        "expected_step_families": ["serum", "treatment", "cream"],
    },
    "benzoyl_peroxide": {
        "display_name": "Benzoyl Peroxide",
        "aliases": ["benzoyl peroxide", "benzoyl", "bpo"],
        "expected_step_families": ["treatment", "cleanser", "gel"],
    },
    "ceramide_np": {
        "display_name": "Ceramide NP",
        "aliases": ["ceramide", "ceramides", "ceramide np"],
        "expected_step_families": ["serum", "moisturizer"],
    },
    "glycerin": {
        "display_name": "Glycerin",
        "aliases": ["glycerin", "glycerine"],
        "expected_step_families": ["serum", "moisturizer"],
    },
    "hyaluronic_acid": {
        "display_name": "Hyaluronic Acid",
        "aliases": ["hyaluronic acid", "hyaluronic", "hyaluron", "sodium hyaluronate"],
        "expected_step_families": ["serum", "moisturizer"],
    },
    "niacinamide": {
        "display_name": "Niacinamide",
        "aliases": ["niacinamide", "nicotinamide", "vitamin b3"],
        "expected_step_families": ["serum", "treatment"],
    },
    "panthenol": {
        "display_name": "Panthenol",
        "aliases": ["panthenol", "vitamin b5", "provitamin b5", "b5"],
        "expected_step_families": ["serum", "moisturizer"],
    },
    "peptides": {
        "display_name": "Peptides",
        "aliases": [
            "peptide",
            "peptides",
            "multi peptide",
            "multi-peptide",
            "copper peptide",
            "copper peptides",
            "tripeptide",
            "tetrapeptide",
            "hexapeptide",
        ],
        "expected_step_families": ["serum", "treatment"],
    },
    "retinol": {
        "display_name": "Retinol",
        "aliases": ["retinol", "retinoid", "vitamin a"],
        "expected_step_families": ["serum", "treatment", "cream"],
    },
    "salicylic_acid": {
        "display_name": "Salicylic Acid",
        "aliases": ["salicylic acid", "salicylic", "bha"],
        "expected_step_families": ["serum", "treatment", "cleanser"],
    },
    "zinc_pca": {
        "display_name": "Zinc PCA",
        "aliases": ["zinc pca", "zinc"],
        "expected_step_families": ["serum", "treatment"],
    },
}


def _normalize_skincare_ingredient_alias_term(value: Optional[str]) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or "").lower())
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()


def _build_skincare_ingredient_alias_map() -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    for canonical_id, profile in _SKINCARE_INGREDIENT_PROFILES.items():
        terms = [canonical_id.replace("_", " "), *(profile.get("aliases") or [])]
        for term in terms:
            normalized = _normalize_skincare_ingredient_alias_term(term)
            if normalized:
                aliases[normalized] = canonical_id
    return aliases


_SKINCARE_INGREDIENT_CANONICAL_ALIASES: Dict[str, str] = _build_skincare_ingredient_alias_map()
_SKINCARE_INGREDIENT_DISPLAY_NAMES: Dict[str, str] = {
    canonical_id: str(profile.get("display_name") or canonical_id.replace("_", " ").title())
    for canonical_id, profile in _SKINCARE_INGREDIENT_PROFILES.items()
}

_SKINCARE_INGREDIENT_CATEGORY_LABELS = {"serum", "moisturizer", "cleanser", "toner"}
_EXTERNAL_SEED_SKINCARE_CATEGORY_PATTERNS: List[Tuple[str, Any]] = [
    ("serum", re.compile(r"\b(serum|essence|ampoule|concentrate)\b", re.IGNORECASE)),
    (
        "moisturizer",
        re.compile(r"\b(moisturizer|moisturiser|cream|lotion|gel cream|gel-cream|barrier cream)\b", re.IGNORECASE),
    ),
    (
        "cleanser",
        re.compile(r"\b(cleanser|cleansing|face wash|facial wash|cleansing milk|cleansing foam|cleansing gel|wash)\b", re.IGNORECASE),
    ),
    ("toner", re.compile(r"\b(toner|mist|pad)\b", re.IGNORECASE)),
]
_COSMETIC_SHADE_CATEGORY_LABELS = {"foundation", "lipstick", "blush", "gloss"}


def _skincare_ingredient_alias_terms(ingredient_id: Optional[str]) -> List[str]:
    canonical_id = str(ingredient_id or "").strip()
    profile = _SKINCARE_INGREDIENT_PROFILES.get(canonical_id) or {}
    deduped: List[str] = []
    for term in [canonical_id.replace("_", " "), *(profile.get("aliases") or [])]:
        normalized = _normalize_skincare_ingredient_alias_term(term)
        if normalized and normalized not in deduped:
            deduped.append(normalized)
    return deduped


def _build_strict_ingredient_surface_text(product: StandardProduct) -> str:
    platform_metadata = getattr(product, "platform_metadata", None) or {}
    if not isinstance(platform_metadata, dict):
        platform_metadata = {}
    values = [
        getattr(product, "title", None),
        getattr(product, "product_type", None),
        platform_metadata.get("canonical_url"),
        platform_metadata.get("destination_url"),
        platform_metadata.get("source_ref"),
    ]
    return " ".join(str(value or "").strip() for value in values if str(value or "").strip())


def _count_strict_ingredient_term_hits(text: Optional[str], terms: List[str]) -> int:
    return sum(1 for term in terms if _normalized_intent_term_match(text, term))


def _infer_strict_ingredient_step_families(
    product: StandardProduct,
    product_visible_attributes: Dict[str, List[str]],
) -> List[str]:
    deduped: List[str] = []
    for label in product_visible_attributes.get("product_category", []) or []:
        normalized = str(label or "").strip().lower()
        if normalized in _SKINCARE_INGREDIENT_CATEGORY_LABELS and normalized not in deduped:
            deduped.append(normalized)
    fallback_blob = " ".join(
        [
            getattr(product, "product_type", None) or "",
            getattr(product, "title", None) or "",
        ]
    )
    for label in _SKINCARE_INGREDIENT_CATEGORY_LABELS:
        if label in deduped:
            continue
        if _normalized_intent_term_match(fallback_blob, label):
            deduped.append(label)
    return deduped


def _evaluate_strict_ingredient_candidate_precision(
    product: StandardProduct,
    *,
    product_visible_attributes: Dict[str, List[str]],
    active_ingredient_intents: List[Dict[str, Any]],
    candidate_source: str = "internal",
) -> Dict[str, Any]:
    step_families = _infer_strict_ingredient_step_families(product, product_visible_attributes)
    surface_text = _build_strict_ingredient_surface_text(product)
    summary = {
        "target_surface_anchor_hits": 0,
        "competing_surface_anchor_hits": 0,
        "step_family_mismatch": False,
        "rejected_reason": None,
        "resolved_step_families": list(step_families),
    }
    if not active_ingredient_intents:
        return {"passed": True, "summary": summary}

    for group in active_ingredient_intents:
        ingredient_id = str(group.get("ingredient_id") or "").strip()
        if not ingredient_id:
            continue
        profile = _SKINCARE_INGREDIENT_PROFILES.get(ingredient_id) or {}
        target_hits = _count_strict_ingredient_term_hits(
            surface_text,
            _skincare_ingredient_alias_terms(ingredient_id),
        )
        competing_hits = 0
        for other_ingredient_id in _SKINCARE_INGREDIENT_PROFILES.keys():
            if other_ingredient_id == ingredient_id:
                continue
            if _count_strict_ingredient_term_hits(
                surface_text,
                _skincare_ingredient_alias_terms(other_ingredient_id),
            ) > 0:
                competing_hits += 1
        expected_step_families = {
            str(label or "").strip().lower()
            for label in (profile.get("expected_step_families") or [])
            if str(label or "").strip()
        }
        step_family_mismatch = bool(expected_step_families) and not bool(
            expected_step_families.intersection(step_families)
        )

        summary["target_surface_anchor_hits"] += target_hits
        summary["competing_surface_anchor_hits"] += competing_hits
        summary["step_family_mismatch"] = summary["step_family_mismatch"] or step_family_mismatch

        if step_family_mismatch:
            summary["rejected_reason"] = "step_family_mismatch"
            return {"passed": False, "summary": summary}
        if target_hits <= 0:
            if candidate_source != "external_seed" and competing_hits <= 0:
                continue
            summary["rejected_reason"] = (
                "competing_surface_anchor"
                if competing_hits > 0
                else "missing_target_surface_anchor"
            )
            return {"passed": False, "summary": summary}

    return {"passed": True, "summary": summary}


def _normalize_serving_token(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "_", _strip_accents(str(value or "").lower())).strip("_")


def _normalize_product_ingredient_ids(product: StandardProduct) -> List[str]:
    ingredient_ids = getattr(product, "ingredient_ids", None) or []
    if isinstance(ingredient_ids, str):
        ingredient_ids = [ingredient_ids]
    deduped: List[str] = []
    for value in ingredient_ids if isinstance(ingredient_ids, list) else []:
        normalized = _normalize_serving_token(str(value or "").replace("_", " "))
        if not normalized:
            continue
        canonical = _SKINCARE_INGREDIENT_CANONICAL_ALIASES.get(normalized.replace("_", " "), normalized)
        if canonical not in deduped:
            deduped.append(canonical)
    return deduped


def _collect_product_visible_option_labels(product: StandardProduct) -> List[str]:
    deduped: List[str] = []
    for variant in getattr(product, "variants", None) or []:
        for label in getattr(variant, "visible_option_labels", None) or []:
            normalized = _normalize_serving_token(label)
            if normalized and normalized not in deduped:
                deduped.append(normalized)
    return deduped


def _extract_skin_care_ingredient_intents(
    query: Optional[str],
    *,
    query_semantic_class: str,
) -> List[Dict[str, Any]]:
    q = _strip_accents(str(query or "").lower())
    if not q:
        return []
    if query_semantic_class not in {"beauty", "unknown"}:
        return []

    active: List[Dict[str, Any]] = []
    for term, canonical_id in _SKINCARE_INGREDIENT_CANONICAL_ALIASES.items():
        if not _normalized_intent_term_match(q, term):
            continue
        if any(item.get("ingredient_id") == canonical_id for item in active):
            continue
        active.append(
            {
                "label": canonical_id,
                "ingredient_id": canonical_id,
                "display_name": _SKINCARE_INGREDIENT_DISPLAY_NAMES.get(canonical_id, canonical_id.replace("_", " ").title()),
                "query_terms": [term],
            }
        )
    return active


def _extract_visible_shade_option_intents(
    query: Optional[str],
    *,
    active_category_labels: list[str],
) -> List[Dict[str, Any]]:
    q = _strip_accents(str(query or "").lower())
    if not q:
        return []
    if not any(label in _COSMETIC_SHADE_CATEGORY_LABELS for label in active_category_labels):
        return []

    active: List[Dict[str, Any]] = []
    for match in re.finditer(r"\bshade\s+(?P<value>[a-z0-9][a-z0-9 -]{0,30})", q):
        raw_value = str(match.group("value") or "").strip(" -")
        normalized = _normalize_serving_token(raw_value)
        if not normalized:
            continue
        label = f"shade_{normalized}"
        if any(item.get("label") == label for item in active):
            continue
        active.append(
            {
                "label": label,
                "product_terms": [raw_value],
                "structured_only": True,
            }
        )
    return active


def _extract_visible_size_option_intents(query: Optional[str]) -> List[Dict[str, Any]]:
    q = _strip_accents(str(query or "").lower())
    if not q:
        return []

    groups = [
        {
            "label": "size_xs",
            "patterns": [r"\bsize\s*(?:xs|x-small|extra small)\b"],
            "product_terms": ["xs", "x-small", "extra small"],
        },
        {
            "label": "size_s",
            "patterns": [r"\bsize\s*(?:s|small)\b"],
            "product_terms": ["s", "small"],
        },
        {
            "label": "size_m",
            "patterns": [r"\bsize\s*(?:m|medium)\b"],
            "product_terms": ["m", "medium"],
        },
        {
            "label": "size_l",
            "patterns": [r"\bsize\s*(?:l|large)\b"],
            "product_terms": ["l", "large"],
        },
        {
            "label": "size_xl",
            "patterns": [r"\bsize\s*(?:xl|x-large|extra large)\b"],
            "product_terms": ["xl", "x-large", "extra large"],
        },
        {
            "label": "size_xxl",
            "patterns": [r"\bsize\s*(?:xxl|2xl|xx-large|extra extra large)\b"],
            "product_terms": ["xxl", "2xl", "xx-large", "extra extra large"],
        },
    ]
    active: List[Dict[str, Any]] = []
    for group in groups:
        if any(re.search(pattern, q) for pattern in group["patterns"]):
            active.append(group)
    for match in re.finditer(r"\bsize\s*(?P<num>\d{2,3})\b", q):
        raw_value = str(match.group("num") or "").strip()
        if not raw_value:
            continue
        label = f"size_{raw_value}"
        if any(existing.get("label") == label for existing in active):
            continue
        active.append(
            {
                "label": label,
                "patterns": [],
                "product_terms": [raw_value],
            }
        )
    return active


def _resolve_strict_constraint_reason(
    *,
    strict_serving_mode: bool,
    ingredient_labels: list[str],
    visible_option_labels: list[str],
    visible_attribute_labels: list[str],
    price_min: Optional[float],
    price_max: Optional[float],
) -> Optional[str]:
    if not strict_serving_mode:
        return None
    has_ingredient_constraint = bool(ingredient_labels)
    has_shade_constraint = any(str(label).startswith("shade_") for label in visible_option_labels)
    if not has_ingredient_constraint and not has_shade_constraint:
        return None
    has_additional_constraint = (
        bool(visible_attribute_labels)
        or price_min is not None
        or price_max is not None
        or (has_ingredient_constraint and has_shade_constraint)
    )
    if has_additional_constraint:
        return "multi_constraint"
    if has_ingredient_constraint:
        return "ingredient"
    return "shade"


def _extract_visible_color_option_intents(
    query: Optional[str],
    *,
    active_category_labels: list[str],
) -> List[Dict[str, Any]]:
    q = _strip_accents(str(query or "").lower())
    if not q:
        return []
    apparel_category_labels = {"hoodie", "sweater", "vest", "skirt", "dress"}
    if not any(label in apparel_category_labels for label in active_category_labels):
        return []

    groups = [
        {
            "label": "color_red",
            "query_terms": ["red"],
            "product_terms": ["red"],
        },
        {
            "label": "color_black",
            "query_terms": ["black"],
            "product_terms": ["black"],
        },
        {
            "label": "color_blue",
            "query_terms": ["blue"],
            "product_terms": ["blue"],
        },
        {
            "label": "color_pink",
            "query_terms": ["pink"],
            "product_terms": ["pink"],
        },
        {
            "label": "color_white",
            "query_terms": ["white"],
            "product_terms": ["white"],
        },
        {
            "label": "color_gray",
            "query_terms": ["gray", "grey"],
            "product_terms": ["gray", "grey"],
        },
    ]
    return [
        group
        for group in groups
        if _normalized_intent_terms_match(q, list(group["query_terms"]))
    ]


def _extract_query_budget_constraints(query: Optional[str]) -> Dict[str, Any]:
    text = str(query or "").strip()
    if not text:
        return {
            "clean_query": "",
            "price_min": None,
            "price_max": None,
            "currency": None,
        }

    patterns = [
        (
            "price_max",
            re.compile(
                r"(?P<full>\b(?:under|below|less than|up to|max(?:imum)?)\s*"
                r"(?:(?P<currency1>[$€£]|usd|eur|gbp|dollars?|euros?|pounds?)\s*)?"
                r"(?P<amount>\d+(?:\.\d{1,2})?)"
                r"(?:\s*(?P<currency2>[$€£]|usd|eur|gbp|dollars?|euros?|pounds?))?)",
                re.IGNORECASE,
            ),
        ),
        (
            "price_min",
            re.compile(
                r"(?P<full>\b(?:over|above|more than|at least|min(?:imum)?)\s*"
                r"(?:(?P<currency1>[$€£]|usd|eur|gbp|dollars?|euros?|pounds?)\s*)?"
                r"(?P<amount>\d+(?:\.\d{1,2})?)"
                r"(?:\s*(?P<currency2>[$€£]|usd|eur|gbp|dollars?|euros?|pounds?))?)",
                re.IGNORECASE,
            ),
        ),
    ]

    clean_text = text
    price_min: Optional[float] = None
    price_max: Optional[float] = None
    currency: Optional[str] = None

    for field_name, pattern in patterns:
        match = pattern.search(clean_text)
        if not match:
            continue
        try:
            amount = float(match.group("amount"))
        except Exception:
            continue
        normalized_currency = _normalize_budget_currency(
            match.group("currency1") or match.group("currency2")
        )
        if field_name == "price_max":
            price_max = amount if price_max is None else min(price_max, amount)
        else:
            price_min = amount if price_min is None else max(price_min, amount)
        if normalized_currency and not currency:
            currency = normalized_currency
        full_text = str(match.group("full") or "").strip()
        if full_text:
            clean_text = re.sub(re.escape(full_text), " ", clean_text, count=1, flags=re.IGNORECASE)

    clean_text = re.sub(r"\s+", " ", clean_text).strip()
    return {
        "clean_query": clean_text,
        "price_min": price_min,
        "price_max": price_max,
        "currency": currency,
    }


def _normalize_gateway_route_health(
    metadata: Optional[Dict[str, Any]],
    *,
    default_decision_node: str,
) -> Dict[str, Any]:
    md = metadata if isinstance(metadata, dict) else {}
    current = md.get("route_health")
    route_health: Dict[str, Any] = dict(current) if isinstance(current, dict) else {}
    search_decision = md.get("search_decision")
    if not isinstance(search_decision, dict):
        search_decision = None
    source_breakdown = md.get("source_breakdown")
    source_breakdown = source_breakdown if isinstance(source_breakdown, dict) else {}

    def _int_non_negative(value: Any) -> int:
        try:
            return max(0, int(value))
        except Exception:
            return 0

    route_health["orchestrator_path"] = str(
        route_health.get("orchestrator_path")
        or md.get("orchestrator_path")
        or "shop_gateway.find_products_multi"
    )
    route_health["decision_node"] = str(
        route_health.get("decision_node")
        or md.get("decision_node")
        or default_decision_node
    )
    route_health["query_semantic_class"] = (
        str(
            route_health.get("query_semantic_class")
            or md.get("query_semantic_class")
            or (search_decision or {}).get("query_semantic_class")
            or "default"
        )
        .strip()
        .lower()
        or "default"
    )
    route_health["domain_filter_dropped_external"] = _int_non_negative(
        route_health.get("domain_filter_dropped_external")
        if route_health.get("domain_filter_dropped_external") is not None
        else (
            md.get("domain_filter_dropped_external")
            if md.get("domain_filter_dropped_external") is not None
            else (search_decision or {}).get("domain_filter_dropped_external")
        )
    )
    route_health["external_fill_gate_reason"] = (
        str(
            route_health.get("external_fill_gate_reason")
            or md.get("external_fill_gate_reason")
            or md.get("query_source")
            or ""
        ).strip()
        or None
    )
    fallback_reason = route_health.get("fallback_reason")
    if fallback_reason is None:
        fallback_reason = md.get("fallback_reason")
    route_health["fallback_reason"] = fallback_reason
    semantic_retry_applied = bool(
        route_health.get("semantic_retry_applied")
        if route_health.get("semantic_retry_applied") is not None
        else md.get("semantic_retry_applied")
    )
    route_health["semantic_retry_applied"] = semantic_retry_applied
    route_health["semantic_retry_query"] = (
        str(
            route_health.get("semantic_retry_query")
            or md.get("semantic_retry_query")
            or ""
        ).strip()
        or None
    )
    route_health["semantic_retry_hits"] = _int_non_negative(
        route_health.get("semantic_retry_hits")
        if route_health.get("semantic_retry_hits") is not None
        else md.get("semantic_retry_hits")
    )
    route_health["semantic_retry_actual_attempted"] = bool(
        route_health.get("semantic_retry_actual_attempted")
        if route_health.get("semantic_retry_actual_attempted") is not None
        else md.get("semantic_retry_actual_attempted")
    )
    route_health["external_seed_executed"] = bool(
        route_health.get("external_seed_executed")
        if route_health.get("external_seed_executed") is not None
        else md.get("external_seed_executed")
    )
    route_health["external_seed_skip_reason"] = (
        str(
            route_health.get("external_seed_skip_reason")
            if route_health.get("external_seed_skip_reason") is not None
            else md.get("external_seed_skip_reason")
            or ""
        ).strip()
        or None
    )
    route_health["external_seed_cache_hit"] = bool(
        route_health.get("external_seed_cache_hit")
        if route_health.get("external_seed_cache_hit") is not None
        else md.get("external_seed_cache_hit")
    ) or route_health["external_seed_skip_reason"] == "cache_hit"
    route_health["external_seed_query_timeout"] = bool(
        route_health.get("external_seed_query_timeout")
        if route_health.get("external_seed_query_timeout") is not None
        else md.get("external_seed_query_timeout")
    )
    route_health["external_seed_rows_fetched"] = _int_non_negative(
        route_health.get("external_seed_rows_fetched")
        if route_health.get("external_seed_rows_fetched") is not None
        else md.get("external_seed_rows_fetched")
    )
    route_health["external_seed_rows_built"] = _int_non_negative(
        route_health.get("external_seed_rows_built")
        if route_health.get("external_seed_rows_built") is not None
        else md.get("external_seed_rows_built")
    )
    route_health["external_seed_brand_strict_rows"] = _int_non_negative(
        route_health.get("external_seed_brand_strict_rows")
        if route_health.get("external_seed_brand_strict_rows") is not None
        else md.get("external_seed_brand_strict_rows")
    )
    route_health["external_seed_brand_relevant_rows"] = _int_non_negative(
        route_health.get("external_seed_brand_relevant_rows")
        if route_health.get("external_seed_brand_relevant_rows") is not None
        else md.get("external_seed_brand_relevant_rows")
    )
    route_health["external_seed_broad_fallback_used"] = bool(
        route_health.get("external_seed_broad_fallback_used")
        if route_health.get("external_seed_broad_fallback_used") is not None
        else md.get("external_seed_broad_fallback_used")
    )
    route_health["external_seed_broad_scope_rows"] = _int_non_negative(
        route_health.get("external_seed_broad_scope_rows")
        if route_health.get("external_seed_broad_scope_rows") is not None
        else md.get("external_seed_broad_scope_rows")
    )
    route_health["internal_raw_count"] = _int_non_negative(
        route_health.get("internal_raw_count")
        if route_health.get("internal_raw_count") is not None
        else md.get("internal_raw_count")
    )
    route_health["external_raw_count"] = _int_non_negative(
        route_health.get("external_raw_count")
        if route_health.get("external_raw_count") is not None
        else (md.get("external_raw_count") if md.get("external_raw_count") is not None else source_breakdown.get("external_seed_count"))
    )
    route_health["external_seed_returned_count"] = route_health["external_raw_count"]
    route_health["merged_pre_limit_count"] = _int_non_negative(
        route_health.get("merged_pre_limit_count")
        if route_health.get("merged_pre_limit_count") is not None
        else md.get("merged_pre_limit_count")
    )
    route_health["primary_quality_gate_passed"] = bool(
        route_health.get("primary_quality_gate_passed")
        if route_health.get("primary_quality_gate_passed") is not None
        else md.get("primary_quality_gate_passed")
    )
    primary_quality_score_raw = (
        route_health.get("primary_quality_score")
        if route_health.get("primary_quality_score") is not None
        else md.get("primary_quality_score")
    )
    try:
        route_health["primary_quality_score"] = (
            max(0.0, min(1.0, float(primary_quality_score_raw)))
            if primary_quality_score_raw is not None
            else None
        )
    except Exception:
        route_health["primary_quality_score"] = None
    route_health["low_quality_nonempty_detected"] = bool(
        route_health.get("low_quality_nonempty_detected")
        if route_health.get("low_quality_nonempty_detected") is not None
        else md.get("low_quality_nonempty_detected")
    )
    route_health["supplement_attempted"] = bool(
        route_health.get("supplement_attempted")
        if route_health.get("supplement_attempted") is not None
        else md.get("supplement_attempted")
    )
    route_health["supplement_skip_reason"] = (
        str(route_health.get("supplement_skip_reason") or md.get("supplement_skip_reason") or "").strip()
        or None
    )
    route_health["retry_attempt_count"] = _int_non_negative(
        route_health.get("retry_attempt_count")
        if route_health.get("retry_attempt_count") is not None
        else md.get("retry_attempt_count")
    )
    route_health["fallback_attempt_count"] = _int_non_negative(
        route_health.get("fallback_attempt_count")
        if route_health.get("fallback_attempt_count") is not None
        else md.get("fallback_attempt_count")
    )
    route_health["selected_fallback_attempt"] = _int_non_negative(
        route_health.get("selected_fallback_attempt")
        if route_health.get("selected_fallback_attempt") is not None
        else md.get("selected_fallback_attempt")
    )
    route_health["final_returned_count"] = _int_non_negative(
        route_health.get("final_returned_count")
        if route_health.get("final_returned_count") is not None
        else md.get("final_returned_count")
    )
    route_health["pivot_shadow_scheduled"] = bool(
        route_health.get("pivot_shadow_scheduled")
        if route_health.get("pivot_shadow_scheduled") is not None
        else md.get("pivot_shadow_scheduled")
    )
    route_health["pivot_shadow_mode"] = (
        str(route_health.get("pivot_shadow_mode") or md.get("pivot_shadow_mode") or "").strip()
        or None
    )
    derived_rollout_mode = (
        str(route_health.get("pivot_rollout_mode") or md.get("pivot_rollout_mode") or "").strip().lower()
    )
    if not derived_rollout_mode:
        derived_rollout_mode = "shadow" if route_health["pivot_shadow_scheduled"] else "legacy"
    route_health["pivot_rollout_mode"] = derived_rollout_mode
    route_health["pivot_rollout_guard_passed"] = bool(
        route_health.get("pivot_rollout_guard_passed")
        if route_health.get("pivot_rollout_guard_passed") is not None
        else md.get("pivot_rollout_guard_passed")
        if md.get("pivot_rollout_guard_passed") is not None
        else route_health["pivot_rollout_mode"] in {"shadow", "serve"}
    )

    md["orchestrator_path"] = route_health["orchestrator_path"]
    md["decision_node"] = route_health["decision_node"]
    md["query_semantic_class"] = route_health["query_semantic_class"]
    md["domain_filter_dropped_external"] = route_health["domain_filter_dropped_external"]
    md["external_fill_gate_reason"] = route_health["external_fill_gate_reason"]
    md["fallback_reason"] = route_health["fallback_reason"]
    md["semantic_retry_applied"] = route_health["semantic_retry_applied"]
    md["semantic_retry_query"] = route_health["semantic_retry_query"]
    md["semantic_retry_hits"] = route_health["semantic_retry_hits"]
    md["semantic_retry_actual_attempted"] = route_health["semantic_retry_actual_attempted"]
    md["external_seed_executed"] = route_health["external_seed_executed"]
    md["external_seed_skip_reason"] = route_health["external_seed_skip_reason"]
    md["external_seed_cache_hit"] = route_health["external_seed_cache_hit"]
    md["external_seed_query_timeout"] = route_health["external_seed_query_timeout"]
    md["external_seed_rows_fetched"] = route_health["external_seed_rows_fetched"]
    md["external_seed_rows_built"] = route_health["external_seed_rows_built"]
    md["external_seed_brand_strict_rows"] = route_health["external_seed_brand_strict_rows"]
    md["external_seed_brand_relevant_rows"] = route_health["external_seed_brand_relevant_rows"]
    md["external_seed_broad_fallback_used"] = route_health["external_seed_broad_fallback_used"]
    md["external_seed_broad_scope_rows"] = route_health["external_seed_broad_scope_rows"]
    md["external_seed_returned_count"] = route_health["external_seed_returned_count"]
    md["internal_raw_count"] = route_health["internal_raw_count"]
    md["external_raw_count"] = route_health["external_raw_count"]
    if source_breakdown and source_breakdown.get("external_seed_count") is None:
        source_breakdown["external_seed_count"] = route_health["external_seed_returned_count"]
        md["source_breakdown"] = source_breakdown
    md["merged_pre_limit_count"] = route_health["merged_pre_limit_count"]
    md["primary_quality_gate_passed"] = route_health["primary_quality_gate_passed"]
    md["primary_quality_score"] = route_health["primary_quality_score"]
    md["low_quality_nonempty_detected"] = route_health["low_quality_nonempty_detected"]
    md["supplement_attempted"] = route_health["supplement_attempted"]
    md["supplement_skip_reason"] = route_health["supplement_skip_reason"]
    md["retry_attempt_count"] = route_health["retry_attempt_count"]
    md["fallback_attempt_count"] = route_health["fallback_attempt_count"]
    md["selected_fallback_attempt"] = route_health["selected_fallback_attempt"]
    md["final_returned_count"] = route_health["final_returned_count"]
    md["pivot_shadow_scheduled"] = route_health["pivot_shadow_scheduled"]
    md["pivot_shadow_mode"] = route_health["pivot_shadow_mode"]
    md["pivot_rollout_mode"] = route_health["pivot_rollout_mode"]
    md["pivot_rollout_guard_passed"] = route_health["pivot_rollout_guard_passed"]
    if search_decision is not None:
        search_decision["query_semantic_class"] = route_health["query_semantic_class"]
        search_decision["domain_filter_dropped_external"] = route_health[
            "domain_filter_dropped_external"
        ]
        md["search_decision"] = search_decision
    md["route_health"] = route_health
    return md


def _apply_pivot_rollout_metadata(
    metadata: Optional[Dict[str, Any]],
    *,
    pivot_shadow_scheduled: bool,
) -> Dict[str, Any]:
    md = dict(metadata) if isinstance(metadata, dict) else {}
    query_source = str(md.get("query_source") or "").strip()
    rollout_mode = str(md.get("pivot_rollout_mode") or "").strip().lower()

    if query_source == "pivot_semantic_core_multi" or rollout_mode == "serve":
        md["pivot_shadow_scheduled"] = False
        md.pop("pivot_shadow_mode", None)
        md["pivot_rollout_mode"] = "serve"
        md["pivot_rollout_guard_passed"] = True
        return md

    md["pivot_shadow_scheduled"] = pivot_shadow_scheduled
    if pivot_shadow_scheduled:
        md["pivot_shadow_mode"] = "background_compare"
    md["pivot_rollout_mode"] = "shadow" if pivot_shadow_scheduled else "legacy"
    md["pivot_rollout_guard_passed"] = bool(pivot_shadow_scheduled)
    return md


MULTI_SEARCH_MERCHANT_SCAN_LIMIT = _env_int(
    "AGENT_SHOP_MULTI_MERCHANT_SCAN_LIMIT",
    18,
    min_value=1,
    max_value=200,
)
MULTI_SEARCH_MERCHANT_SCAN_LIMIT_CREATOR = _env_int(
    "AGENT_SHOP_MULTI_MERCHANT_SCAN_LIMIT_CREATOR",
    32,
    min_value=1,
    max_value=300,
)
MULTI_SEARCH_MERCHANT_CONCURRENCY = _env_int(
    "AGENT_SHOP_MULTI_MERCHANT_CONCURRENCY",
    6,
    min_value=1,
    max_value=64,
)
MULTI_SEARCH_MERCHANT_FETCH_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_MERCHANT_FETCH_TIMEOUT_SECONDS",
    0.8,
    min_value=0.2,
    max_value=10.0,
)
MULTI_SEARCH_SEED_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_SEED_QUERY_TIMEOUT_SECONDS",
    1.6,
    min_value=0.1,
    max_value=5.0,
)


def _seed_query_fast_multiterm_enabled() -> bool:
    """Flag for the fast multi-term external-seed query. Default OFF ⇒
    byte-identical SQL. When ON, the seed text query drops the redundant
    whole-phrase/compact OR arms (a strict subset of the per-token OR) and ranks
    on cheap indexed columns instead of detoasting seed_data JSON — flipping a
    broad multi-term query off the parallel seq scan (~4s) onto the trgm indexes
    (~0.4s). Recall is unchanged; ranking is a soft signal the caller re-ranks."""
    return (os.getenv("SEED_QUERY_FAST_MULTITERM") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _seed_query_lean_where_min_tokens() -> int:
    """Token-count threshold at/above which the fast stage-A seed query drops the
    seed_data->recall JSON arms from the WHERE and matches only the cheap inline
    columns (title/url/domain). A many-token OR over the long trgm-indexed
    retrieval_summary detoasts thousands of rows on recheck and blows the stage-A
    timeout → 0 results for long natural-language queries. Restricting to inline
    columns keeps such queries at ~0.06s with higher-precision title matches.
    Only applies when SEED_QUERY_FAST_MULTITERM is on; 0 disables. Default 4 keeps
    short (≤3-token) ingredient queries on the recall-rich full path."""
    return _env_int(
        "SEED_QUERY_LEAN_WHERE_MIN_TOKENS",
        4,
        min_value=0,
        max_value=8,
    )


MULTI_SEARCH_SEED_BUILD_BUDGET_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_SEED_BUILD_BUDGET_SECONDS",
    1.0,
    min_value=0.05,
    max_value=3.0,
)
MULTI_SEARCH_RECALL_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_RECALL_QUERY_TIMEOUT_SECONDS",
    1.0,
    min_value=0.1,
    max_value=5.0,
)
MULTI_SEARCH_SHOPPING_FAST_MERCHANT_SEED_LIMIT = _env_int(
    "AGENT_SHOP_MULTI_SHOPPING_FAST_MERCHANT_SEED_LIMIT",
    60,
    min_value=1,
    max_value=200,
)
MULTI_SEARCH_SHOPPING_ENABLE_RECALL_BOOST = _env_bool(
    "AGENT_SHOP_MULTI_SHOPPING_ENABLE_RECALL_BOOST",
    False,
)
MULTI_SEARCH_SHOPPING_ENABLE_SKU_JSON_SCAN = _env_bool(
    "AGENT_SHOP_MULTI_SHOPPING_ENABLE_SKU_JSON_SCAN",
    False,
)
MULTI_SEARCH_SHOPPING_ENABLE_SEED_TEXT_SCAN = _env_bool(
    "AGENT_SHOP_MULTI_SHOPPING_ENABLE_SEED_TEXT_SCAN",
    False,
)
MULTI_SEARCH_SHOPPING_RECALL_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_SHOPPING_RECALL_QUERY_TIMEOUT_SECONDS",
    1.0,
    min_value=0.1,
    max_value=5.0,
)
MULTI_SEARCH_FORCE_CACHE_ONLY_LEGACY = _env_bool(
    "AGENT_SHOP_MULTI_FORCE_CACHE_ONLY",
    True,
)
MULTI_SEARCH_FORCE_CACHE_ONLY_CREATOR = _env_bool(
    "AGENT_SHOP_MULTI_FORCE_CACHE_ONLY_CREATOR",
    MULTI_SEARCH_FORCE_CACHE_ONLY_LEGACY,
)
MULTI_SEARCH_FORCE_CACHE_ONLY_SHOPPING = _env_bool(
    "AGENT_SHOP_MULTI_FORCE_CACHE_ONLY_SHOPPING",
    False,
)
MULTI_SEARCH_FORCE_CACHE_ONLY_DEFAULT = _env_bool(
    "AGENT_SHOP_MULTI_FORCE_CACHE_ONLY_DEFAULT",
    MULTI_SEARCH_FORCE_CACHE_ONLY_LEGACY,
)
MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT = _env_bool(
    "AGENT_SHOP_MULTI_ENABLE_BASE_MERCHANT_FANOUT",
    True,
)
MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT_CREATOR = _env_bool(
    "AGENT_SHOP_MULTI_ENABLE_BASE_MERCHANT_FANOUT_CREATOR",
    MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT,
)
MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT_SHOPPING = _env_bool(
    "AGENT_SHOP_MULTI_ENABLE_BASE_MERCHANT_FANOUT_SHOPPING",
    False,
)
MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT_DEFAULT = _env_bool(
    "AGENT_SHOP_MULTI_ENABLE_BASE_MERCHANT_FANOUT_DEFAULT",
    MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT,
)
MULTI_SEARCH_SKIP_HISTORY_SHOPPING = _env_bool(
    "AGENT_SHOP_MULTI_SKIP_HISTORY_SHOPPING",
    True,
)
MULTI_SEARCH_SEED_QUERY_LIMIT_SHOPPING = _env_int(
    "AGENT_SHOP_MULTI_SEED_QUERY_LIMIT_SHOPPING",
    200,
    min_value=0,
    max_value=300,
)
MULTI_SEARCH_DELEGATE_SHOPPING_TO_UPSTREAM = _env_bool(
    "AGENT_SHOP_MULTI_DELEGATE_SHOPPING_TO_UPSTREAM",
    False,
)
MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL = (
    os.getenv("AGENT_SHOP_MULTI_UPSTREAM_FALLBACK_BASE_URL", "").strip().rstrip("/")
)
MULTI_SEARCH_UPSTREAM_FALLBACK_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_FALLBACK_TIMEOUT_SECONDS",
    4.5,
    min_value=0.5,
    max_value=20.0,
)
MULTI_SEARCH_UPSTREAM_RESPONSE_CACHE_TTL_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_RESPONSE_CACHE_TTL_SECONDS",
    45.0,
    min_value=0.0,
    max_value=600.0,
)
MULTI_SEARCH_UPSTREAM_EMPTY_CACHE_TTL_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_EMPTY_CACHE_TTL_SECONDS",
    30.0,
    min_value=0.0,
    max_value=600.0,
)
MULTI_SEARCH_UPSTREAM_ERROR_CACHE_TTL_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_ERROR_CACHE_TTL_SECONDS",
    20.0,
    min_value=0.0,
    max_value=300.0,
)
MULTI_SEARCH_UPSTREAM_CACHE_MAX_ENTRIES = _env_int(
    "AGENT_SHOP_MULTI_UPSTREAM_CACHE_MAX_ENTRIES",
    512,
    min_value=1,
    max_value=10000,
)
MULTI_SEARCH_UPSTREAM_SHOPPING_TIMEOUT_CAP_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_SHOPPING_TIMEOUT_CAP_SECONDS",
    0.9,
    min_value=0.3,
    max_value=20.0,
)
MULTI_SEARCH_UPSTREAM_CIRCUIT_FAILURE_THRESHOLD = _env_int(
    "AGENT_SHOP_MULTI_UPSTREAM_CIRCUIT_FAILURE_THRESHOLD",
    1,
    min_value=1,
    max_value=100,
)
MULTI_SEARCH_UPSTREAM_CIRCUIT_WINDOW_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_CIRCUIT_WINDOW_SECONDS",
    45.0,
    min_value=1.0,
    max_value=600.0,
)
MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_UPSTREAM_CIRCUIT_OPEN_SECONDS",
    90.0,
    min_value=1.0,
    max_value=1200.0,
)
MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_ON_TIMEOUT = _env_bool(
    "AGENT_SHOP_MULTI_UPSTREAM_CIRCUIT_OPEN_ON_TIMEOUT",
    True,
)
CATALOG_RELIABILITY_V2_ENABLED = _env_bool(
    "CATALOG_RELIABILITY_V2_ENABLED",
    False,
)
CATALOG_RELIABILITY_V2_LOCAL_FALLBACK_ON_DELEGATE_FAIL = _env_bool(
    "CATALOG_RELIABILITY_V2_LOCAL_FALLBACK_ON_DELEGATE_FAIL",
    False,
)
CATALOG_UPSTREAM_V2_SHOPPING_TIMEOUT_CAP_SECONDS = _env_float(
    "CATALOG_UPSTREAM_V2_SHOPPING_TIMEOUT_CAP_SECONDS",
    1.2,
    min_value=0.3,
    max_value=20.0,
)
CATALOG_UPSTREAM_V2_CIRCUIT_FAILURE_THRESHOLD = _env_int(
    "CATALOG_UPSTREAM_V2_CIRCUIT_FAILURE_THRESHOLD",
    3,
    min_value=1,
    max_value=100,
)
CATALOG_UPSTREAM_V2_CIRCUIT_WINDOW_SECONDS = _env_float(
    "CATALOG_UPSTREAM_V2_CIRCUIT_WINDOW_SECONDS",
    45.0,
    min_value=1.0,
    max_value=600.0,
)
CATALOG_UPSTREAM_V2_CIRCUIT_OPEN_SECONDS = _env_float(
    "CATALOG_UPSTREAM_V2_CIRCUIT_OPEN_SECONDS",
    60.0,
    min_value=1.0,
    max_value=1200.0,
)
CATALOG_UPSTREAM_V2_CIRCUIT_OPEN_ON_TIMEOUT = _env_bool(
    "CATALOG_UPSTREAM_V2_CIRCUIT_OPEN_ON_TIMEOUT",
    True,
)
CATALOG_UPSTREAM_V2_LOCAL_FALLBACK_MIN_BUDGET_SECONDS = _env_float(
    "CATALOG_UPSTREAM_V2_LOCAL_FALLBACK_MIN_BUDGET_SECONDS",
    0.4,
    min_value=0.05,
    max_value=10.0,
)
MULTI_SEARCH_AURORA_FORCE_LOCAL_FALLBACK_ON_DELEGATE_FAIL = _env_bool(
    "AGENT_SHOP_MULTI_AURORA_FORCE_LOCAL_FALLBACK_ON_DELEGATE_FAIL",
    True,
)
MULTI_SEARCH_PAGE_REQUEST_DEDUP_ENABLED = _env_bool(
    "AGENT_SHOP_MULTI_PAGE_REQUEST_DEDUP_ENABLED",
    True,
)
MULTI_SEARCH_PAGE_REQUEST_DEDUP_TTL_SECONDS = _env_float(
    "AGENT_SHOP_MULTI_PAGE_REQUEST_DEDUP_TTL_SECONDS",
    4.0,
    min_value=0.0,
    max_value=60.0,
)
OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS",
    1.2,
    min_value=0.2,
    max_value=10.0,
)
OFFERS_RESOLVE_INTERNAL_TOTAL_BUDGET_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_INTERNAL_TOTAL_BUDGET_SECONDS",
    2.2,
    min_value=0.4,
    max_value=20.0,
)
OFFERS_RESOLVE_INTERNAL_PID_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_INTERNAL_PID_QUERY_TIMEOUT_SECONDS",
    0.8,
    min_value=0.1,
    max_value=10.0,
)
OFFERS_RESOLVE_INTERNAL_SKU_EXACT_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_INTERNAL_SKU_EXACT_QUERY_TIMEOUT_SECONDS",
    0.9,
    min_value=0.1,
    max_value=10.0,
)
OFFERS_RESOLVE_INTERNAL_SKU_TEXT_SCAN_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_INTERNAL_SKU_TEXT_SCAN_TIMEOUT_SECONDS",
    0.6,
    min_value=0.1,
    max_value=10.0,
)
OFFERS_RESOLVE_INTERNAL_GROUP_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_INTERNAL_GROUP_QUERY_TIMEOUT_SECONDS",
    0.8,
    min_value=0.1,
    max_value=10.0,
)
OFFERS_RESOLVE_INTERNAL_GROUP_CACHE_TIMEOUT_SECONDS = _env_float(
    "AGENT_SHOP_OFFERS_RESOLVE_INTERNAL_GROUP_CACHE_TIMEOUT_SECONDS",
    0.8,
    min_value=0.1,
    max_value=10.0,
)
OFFERS_RESOLVE_ENABLE_SKU_TEXT_SCAN = _env_bool(
    "AGENT_SHOP_OFFERS_RESOLVE_ENABLE_SKU_TEXT_SCAN",
    False,
)

SHOPPING_MULTI_SOURCES = {
    "shopping-agent",
    "shopping-agent-ui",
    "shopping-agent-web",
    "aurora",
    "aurora-chatbox",
}


def _normalize_surface_source(source: Optional[str]) -> str:
    normalized = _bootstrap_normalize_surface_source(source)
    if normalized in {"creator", "creator-agent-ui", "creator-category-service"}:
        return "creator-agent"
    return normalized


def _is_shopping_multi_source(source: Optional[str]) -> bool:
    normalized = _normalize_surface_source(source)
    if not normalized:
        return False
    if normalized in SHOPPING_MULTI_SOURCES:
        return True
    if normalized.startswith("shopping-") or normalized.startswith("aurora-"):
        return True
    if "shopping" in normalized:
        return True
    if "aurora" in normalized:
        return True
    return False


def _normalize_gateway_request_metadata(
    *,
    metadata: Optional[Dict[str, Any]],
    payload: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    normalized_metadata: Dict[str, Any] = dict(metadata or {})
    payload_dict = payload if isinstance(payload, dict) else {}
    payload_metadata = payload_dict.get("metadata") if isinstance(payload_dict.get("metadata"), dict) else {}

    if not normalized_metadata.get("creator_id"):
        for key in ("creatorId", "creator_id"):
            if key in payload_dict and payload_dict.get(key):
                normalized_metadata["creator_id"] = payload_dict.get(key)
                break
    if not normalized_metadata.get("creator_name"):
        for key in ("creatorName", "creator_name"):
            if key in payload_dict and payload_dict.get(key):
                normalized_metadata["creator_name"] = payload_dict.get(key)
                break
    if not normalized_metadata.get("source") and payload_metadata.get("source"):
        normalized_metadata["source"] = payload_metadata.get("source")
    if not normalized_metadata.get("trace_id") and not normalized_metadata.get("traceId"):
        for key in ("trace_id", "traceId"):
            if payload_metadata.get(key):
                normalized_metadata[key] = payload_metadata.get(key)
                break
    if not normalized_metadata.get("page_request_id") and not normalized_metadata.get("pageRequestId"):
        for key in ("page_request_id", "pageRequestId"):
            if payload_metadata.get(key):
                normalized_metadata[key] = payload_metadata.get(key)
                break
    if not normalized_metadata.get("page_request_id") and not normalized_metadata.get("pageRequestId"):
        for key in ("page_request_id", "pageRequestId"):
            if payload_dict.get(key):
                normalized_metadata[key] = payload_dict.get(key)
                break

    query_source = str(
        normalized_metadata.get("query_source")
        or payload_metadata.get("query_source")
        or payload_dict.get("query_source")
        or ""
    ).strip() or None
    commerce_surface = str(
        normalized_metadata.get("commerce_surface")
        or payload_metadata.get("commerce_surface")
        or payload_dict.get("commerce_surface")
        or payload_metadata.get("surface")
        or payload_dict.get("surface")
        or ""
    ).strip() or None
    taxonomy = build_traffic_taxonomy(
        normalized_metadata,
        metadata=payload_metadata,
        default_source_channel=str(
            normalized_metadata.get("source")
            or payload_metadata.get("source")
            or ""
        ).strip()
        or None,
        default_query_source=query_source,
        default_protocol_name=str(
            normalized_metadata.get("protocol_name")
            or payload_metadata.get("protocol_name")
            or "rest"
        ).strip()
        or "rest",
        default_commerce_surface=commerce_surface,
    )
    return attach_traffic_taxonomy(normalized_metadata, taxonomy)


def _catalog_rel_v2_enabled() -> bool:
    return bool(CATALOG_RELIABILITY_V2_ENABLED)


def _multi_upstream_circuit_failure_threshold() -> int:
    if _catalog_rel_v2_enabled():
        return max(1, int(CATALOG_UPSTREAM_V2_CIRCUIT_FAILURE_THRESHOLD))
    return max(1, int(MULTI_SEARCH_UPSTREAM_CIRCUIT_FAILURE_THRESHOLD))


def _multi_upstream_circuit_window_seconds() -> float:
    if _catalog_rel_v2_enabled():
        return max(1.0, float(CATALOG_UPSTREAM_V2_CIRCUIT_WINDOW_SECONDS))
    return max(1.0, float(MULTI_SEARCH_UPSTREAM_CIRCUIT_WINDOW_SECONDS))


def _multi_upstream_circuit_open_seconds() -> float:
    if _catalog_rel_v2_enabled():
        return max(1.0, float(CATALOG_UPSTREAM_V2_CIRCUIT_OPEN_SECONDS))
    return max(1.0, float(MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_SECONDS))


def _multi_upstream_circuit_open_on_timeout() -> bool:
    if _catalog_rel_v2_enabled():
        return bool(CATALOG_UPSTREAM_V2_CIRCUIT_OPEN_ON_TIMEOUT)
    return bool(MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_ON_TIMEOUT)


def _multi_upstream_shopping_timeout_cap_seconds() -> float:
    if _catalog_rel_v2_enabled():
        return float(CATALOG_UPSTREAM_V2_SHOPPING_TIMEOUT_CAP_SECONDS)
    return float(MULTI_SEARCH_UPSTREAM_SHOPPING_TIMEOUT_CAP_SECONDS)

_MULTI_SEARCH_UPSTREAM_CACHE: Dict[str, Dict[str, Any]] = {}
_MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS: List[float] = []
_MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL: float = 0.0
_MULTI_SEARCH_PAGE_REQUEST_CACHE: Dict[str, Dict[str, Any]] = {}
_MULTI_SEARCH_PAGE_REQUEST_INFLIGHT: Dict[str, asyncio.Future] = {}


def _normalize_upstream_cache_text(value: Optional[str]) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"\s+", " ", text)


def _multi_page_request_cache_prune(now_mono: float) -> None:
    if not _MULTI_SEARCH_PAGE_REQUEST_CACHE:
        return
    expired = []
    for key, entry in _MULTI_SEARCH_PAGE_REQUEST_CACHE.items():
        try:
            expires_at = float(entry.get("expires_at") or 0.0)
        except Exception:
            expires_at = 0.0
        if expires_at <= now_mono:
            expired.append(key)
    for key in expired:
        _MULTI_SEARCH_PAGE_REQUEST_CACHE.pop(key, None)


def _multi_page_request_cache_get(cache_key: str) -> Optional[Dict[str, Any]]:
    if not cache_key:
        return None
    now_mono = time.monotonic()
    _multi_page_request_cache_prune(now_mono)
    entry = _MULTI_SEARCH_PAGE_REQUEST_CACHE.get(cache_key)
    if not isinstance(entry, dict):
        return None
    value = entry.get("value")
    return copy.deepcopy(value) if isinstance(value, dict) else None


def _multi_page_request_cache_put(cache_key: str, result: Dict[str, Any]) -> None:
    # Our own eval traffic reads shared caches but never writes them (services/synthetic_call.py):
    # its answers carry synthetic /r links and were built with its writes skipped.
    if not cache_key or is_synthetic_call():
        return
    ttl_seconds = max(0.0, float(MULTI_SEARCH_PAGE_REQUEST_DEDUP_TTL_SECONDS))
    if ttl_seconds <= 0:
        return
    now_mono = time.monotonic()
    _MULTI_SEARCH_PAGE_REQUEST_CACHE[cache_key] = {
        "value": copy.deepcopy(result),
        "expires_at": now_mono + ttl_seconds,
    }
    _multi_page_request_cache_prune(now_mono)


def _build_multi_page_request_dedup_key(
    payload: "FindProductsMultiPayload",
    source_normalized: str,
    page_request_id: Optional[str],
) -> Optional[str]:
    rid = str(page_request_id or "").strip()
    if not rid:
        return None
    filters = payload.search
    normalized_query = _normalize_upstream_cache_text(getattr(filters, "query", "") or "")
    return "|".join(
        [
            source_normalized or "unknown",
            rid,
            normalized_query,
            str(int(getattr(filters, "limit", 10) or 10)),
            str(int(getattr(filters, "page", 1) or 1)),
            "1" if bool(getattr(filters, "in_stock_only", False)) else "0",
        ]
    )


def _build_multi_upstream_cache_key(
    payload: "FindProductsMultiPayload",
    request_metadata: Optional[Dict[str, Any]],
    source_normalized: str,
) -> str:
    md = request_metadata or {}
    scope = md.get("scope") if isinstance(md.get("scope"), dict) else {}
    filters = payload.search
    raw_query = _normalize_upstream_cache_text(getattr(filters, "query", "") or "")
    return "|".join(
        [
            source_normalized or "unknown",
            str(scope.get("catalog") or ""),
            str(scope.get("region") or ""),
            str(scope.get("language") or ""),
            raw_query,
            str(int(getattr(filters, "limit", 10) or 10)),
            str(int(getattr(filters, "page", 1) or 1)),
            "1" if bool(getattr(filters, "in_stock_only", False)) else "0",
        ]
    )


def _multi_upstream_cache_prune(now_mono: float) -> None:
    if not _MULTI_SEARCH_UPSTREAM_CACHE:
        return

    expired_keys: List[str] = []
    for key, entry in _MULTI_SEARCH_UPSTREAM_CACHE.items():
        try:
            expires_at = float(entry.get("expires_at") or 0.0)
        except Exception:
            expires_at = 0.0
        if expires_at <= now_mono:
            expired_keys.append(key)
    for key in expired_keys:
        _MULTI_SEARCH_UPSTREAM_CACHE.pop(key, None)

    max_entries = max(1, int(MULTI_SEARCH_UPSTREAM_CACHE_MAX_ENTRIES))
    overflow = len(_MULTI_SEARCH_UPSTREAM_CACHE) - max_entries
    if overflow <= 0:
        return
    oldest_keys = sorted(
        _MULTI_SEARCH_UPSTREAM_CACHE.keys(),
        key=lambda cache_key: float(_MULTI_SEARCH_UPSTREAM_CACHE[cache_key].get("stored_at") or 0.0),
    )[:overflow]
    for key in oldest_keys:
        _MULTI_SEARCH_UPSTREAM_CACHE.pop(key, None)


def _multi_upstream_cache_get(cache_key: str) -> Optional[Dict[str, Any]]:
    now_mono = time.monotonic()
    _multi_upstream_cache_prune(now_mono)
    entry = _MULTI_SEARCH_UPSTREAM_CACHE.get(cache_key)
    if not isinstance(entry, dict):
        return None

    try:
        expires_at = float(entry.get("expires_at") or 0.0)
    except Exception:
        expires_at = 0.0
    if expires_at <= now_mono:
        _MULTI_SEARCH_UPSTREAM_CACHE.pop(cache_key, None)
        return None

    result = entry.get("result")
    if not isinstance(result, dict):
        _MULTI_SEARCH_UPSTREAM_CACHE.pop(cache_key, None)
        return None

    remaining_ttl = max(0.0, expires_at - now_mono)
    return {
        "kind": str(entry.get("kind") or "result"),
        "remaining_ttl_seconds": remaining_ttl,
        "result": copy.deepcopy(result),
    }


def _multi_upstream_cache_put(cache_key: str, result: Dict[str, Any], kind: str) -> None:
    if not cache_key or not isinstance(result, dict) or is_synthetic_call():
        return

    if kind == "error":
        ttl_seconds = float(MULTI_SEARCH_UPSTREAM_ERROR_CACHE_TTL_SECONDS)
    elif kind == "empty":
        ttl_seconds = float(MULTI_SEARCH_UPSTREAM_EMPTY_CACHE_TTL_SECONDS)
    else:
        ttl_seconds = float(MULTI_SEARCH_UPSTREAM_RESPONSE_CACHE_TTL_SECONDS)

    if ttl_seconds <= 0:
        return

    now_mono = time.monotonic()
    _MULTI_SEARCH_UPSTREAM_CACHE[cache_key] = {
        "kind": kind,
        "stored_at": now_mono,
        "expires_at": now_mono + ttl_seconds,
        "result": copy.deepcopy(result),
    }
    _multi_upstream_cache_prune(now_mono)


def _multi_upstream_circuit_prune(now_mono: float) -> None:
    if not _MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS:
        return
    window_seconds = _multi_upstream_circuit_window_seconds()
    threshold_ts = now_mono - window_seconds
    _MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS[:] = [
        ts for ts in _MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS if ts >= threshold_ts
    ]


def _multi_upstream_circuit_is_open(now_mono: Optional[float] = None) -> bool:
    now = float(now_mono) if now_mono is not None else time.monotonic()
    return float(_MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL or 0.0) > now


def _multi_upstream_record_outcome(success: bool, *, timeout: bool = False) -> None:
    global _MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL
    if is_synthetic_call():  # eval failures never open the shared circuit
        return

    now_mono = time.monotonic()
    _multi_upstream_circuit_prune(now_mono)

    if success:
        _MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS.clear()
        _MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL = 0.0
        set_catalog_upstream_circuit(surface="shopping", state="closed")
        return

    if timeout and _multi_upstream_circuit_open_on_timeout():
        open_seconds = _multi_upstream_circuit_open_seconds()
        _MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL = max(
            float(_MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL or 0.0),
            now_mono + open_seconds,
        )
        _MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS[:] = [now_mono]
        set_catalog_upstream_circuit(surface="shopping", state="open")
        return

    _MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS.append(now_mono)
    _multi_upstream_circuit_prune(now_mono)
    failure_threshold = _multi_upstream_circuit_failure_threshold()
    if len(_MULTI_SEARCH_UPSTREAM_FAILURE_EVENTS) < failure_threshold:
        set_catalog_upstream_circuit(surface="shopping", state="closed")
        return

    open_seconds = _multi_upstream_circuit_open_seconds()
    _MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL = max(
        float(_MULTI_SEARCH_UPSTREAM_CIRCUIT_OPEN_UNTIL or 0.0),
        now_mono + open_seconds,
    )
    set_catalog_upstream_circuit(surface="shopping", state="open")


def _resolve_multi_upstream_timeout_seconds(is_shopping_surface: bool) -> float:
    timeout_seconds = float(MULTI_SEARCH_UPSTREAM_FALLBACK_TIMEOUT_SECONDS)
    if is_shopping_surface:
        timeout_seconds = min(
            timeout_seconds,
            _multi_upstream_shopping_timeout_cap_seconds(),
        )
    return max(0.3, timeout_seconds)


def _build_multi_delegate_empty_result(
    *,
    page: int,
    force_cache_only: bool,
    base_merchant_fanout_enabled: bool,
    creator_id: Optional[str],
    creator_name: Optional[str],
    upstream_timeout_seconds: float,
    upstream_attempted: bool,
    upstream_circuit_open: bool,
) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {
        "query_source": "agent_products_resolver_fallback_empty",
        "fetched_at": datetime.utcnow().isoformat(),
        "merchants_searched": 0,
        "merchants_scanned": 0,
        "merchant_scan_limited": False,
        "force_cache_only": force_cache_only,
        "base_merchant_fanout_enabled": base_merchant_fanout_enabled,
        "creator_id": creator_id,
        "creator_name": creator_name,
        "history_boost_applied": False,
        "upstream_fallback_configured": bool(MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL),
        "upstream_fallback_attempted": bool(upstream_attempted),
        "upstream_timeout_seconds": float(upstream_timeout_seconds),
    }
    if upstream_circuit_open:
        metadata["upstream_circuit_open"] = True
    return {
        "products": [],
        "total": 0,
        "page": page,
        "page_size": 0,
        "reply": None,
        "metadata": metadata,
    }


def _allow_local_fallback_after_delegate_fail(request_metadata: Optional[Dict[str, Any]]) -> bool:
    md = request_metadata or {}
    source_normalized = _normalize_surface_source(md.get("source"))

    remaining_seconds: Optional[float] = None
    try:
        if md.get("remaining_budget_seconds") is not None:
            remaining_seconds = float(md.get("remaining_budget_seconds"))
        elif md.get("remaining_budget_ms") is not None:
            remaining_seconds = float(md.get("remaining_budget_ms")) / 1000.0
    except Exception:
        remaining_seconds = None

    if (
        MULTI_SEARCH_AURORA_FORCE_LOCAL_FALLBACK_ON_DELEGATE_FAIL
        and "aurora" in source_normalized
    ):
        if remaining_seconds is None:
            return True
        return remaining_seconds >= 0.2

    if not _catalog_rel_v2_enabled():
        return False
    if not CATALOG_RELIABILITY_V2_LOCAL_FALLBACK_ON_DELEGATE_FAIL:
        return False

    if remaining_seconds is None:
        return True
    return remaining_seconds >= float(CATALOG_UPSTREAM_V2_LOCAL_FALLBACK_MIN_BUDGET_SECONDS)


def _resolve_multi_force_cache_only(source: Optional[str], is_creator_surface: bool) -> bool:
    if is_creator_surface:
        return MULTI_SEARCH_FORCE_CACHE_ONLY_CREATOR
    if _is_shopping_multi_source(source):
        return MULTI_SEARCH_FORCE_CACHE_ONLY_SHOPPING
    return MULTI_SEARCH_FORCE_CACHE_ONLY_DEFAULT


def _resolve_multi_base_merchant_fanout(source: Optional[str], is_creator_surface: bool) -> bool:
    if is_creator_surface:
        return MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT_CREATOR
    if _is_shopping_multi_source(source):
        return MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT_SHOPPING
    return MULTI_SEARCH_ENABLE_BASE_MERCHANT_FANOUT_DEFAULT


_GENERIC_DEFAULT_PRECISION_GATE_SOURCES = {
    "shopping-agent-ui",
    "shopping-agent-web",
}
_GENERIC_DEFAULT_PRECISION_IGNORED_QUERY_TOKENS = {
    "black",
    "white",
    "beige",
    "brown",
    "camel",
    "gray",
    "grey",
    "green",
    "navy",
    "neutral",
    "pink",
    "red",
    "silver",
    "tan",
    "vintage",
    "warm",
}
_GENERIC_DEFAULT_PRECISION_MIN_COVERAGE = 0.6
_GENERIC_DEFAULT_PRECISION_MIN_MATCHES = 2


def _normalize_generic_precision_token(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", _strip_accents(str(value or "").lower())).strip()


def _generic_precision_token_variants(token: str) -> set[str]:
    normalized = _normalize_generic_precision_token(token)
    if not normalized:
        return set()
    variants = {normalized}
    if len(normalized) > 4 and normalized.endswith("ies"):
        variants.add(normalized[:-3] + "y")
    if len(normalized) > 4 and normalized.endswith("es"):
        variants.add(normalized[:-2])
    if len(normalized) > 3 and normalized.endswith("s"):
        variants.add(normalized[:-1])
    return {item for item in variants if item}


def _default_query_precision_terms(query: Optional[str]) -> list[str]:
    deduped: list[str] = []
    for raw_token in re.split(r"[^a-z0-9]+", _strip_accents(str(query or "").lower())):
        token = _normalize_generic_precision_token(raw_token)
        if (
            not token
            or len(token) <= 2
            or token.isdigit()
            or token in _GENERIC_DEFAULT_PRECISION_IGNORED_QUERY_TOKENS
        ):
            continue
        if token not in deduped:
            deduped.append(token)
    return deduped


def _candidate_generic_precision_terms(product: StandardProduct) -> set[str]:
    candidate_terms: set[str] = set()
    raw_terms: list[str] = []
    raw_terms.extend(re.split(r"[^a-z0-9]+", _strip_accents(str(product.title or "").lower())))
    raw_terms.extend(re.split(r"[^a-z0-9]+", _strip_accents(str(product.product_type or "").lower())))
    raw_terms.extend(re.split(r"[^a-z0-9]+", _strip_accents(str(getattr(product, "vendor", "") or "").lower())))
    raw_terms.extend(re.split(r"[^a-z0-9]+", _strip_accents(str(getattr(product, "sku", "") or "").lower())))
    for tag in getattr(product, "tags", None) or []:
        raw_terms.extend(re.split(r"[^a-z0-9]+", _strip_accents(str(tag or "").lower())))
    for raw_term in raw_terms:
        for variant in _generic_precision_token_variants(raw_term):
            if len(variant) > 2:
                candidate_terms.add(variant)
    return candidate_terms


def _evaluate_generic_default_precision_gate(
    *,
    query: Optional[str],
    product: StandardProduct,
) -> Dict[str, Any]:
    query_terms = _default_query_precision_terms(query)
    if len(query_terms) < 2:
        return {
            "applied": False,
            "passed": True,
            "matched_terms": [],
            "coverage_ratio": 1.0,
            "required_matches": 0,
        }

    candidate_terms = _candidate_generic_precision_terms(product)
    matched_terms = [
        term
        for term in query_terms
        if _generic_precision_token_variants(term) & candidate_terms
    ]
    coverage_ratio = len(matched_terms) / float(len(query_terms)) if query_terms else 1.0
    query_compact = _normalize_generic_precision_token(query)
    candidate_compact = _normalize_generic_precision_token(
        " ".join(
            [
                str(product.title or ""),
                str(product.product_type or ""),
                " ".join(str(tag or "") for tag in (getattr(product, "tags", None) or [])),
            ]
        )
    )
    exact_phrase_match = bool(query_compact and len(query_compact) >= 8 and query_compact in candidate_compact)
    passed = exact_phrase_match or (
        len(matched_terms) >= min(_GENERIC_DEFAULT_PRECISION_MIN_MATCHES, len(query_terms))
        and coverage_ratio >= _GENERIC_DEFAULT_PRECISION_MIN_COVERAGE
    )
    return {
        "applied": True,
        "passed": passed,
        "matched_terms": matched_terms,
        "coverage_ratio": round(coverage_ratio, 4),
        "required_matches": min(_GENERIC_DEFAULT_PRECISION_MIN_MATCHES, len(query_terms)),
        "exact_phrase_match": exact_phrase_match,
    }


class SearchFilters(BaseModel):
    merchant_id: str = Field(..., description="Merchant ID")
    query: str = Field("", description="Search query, empty string means 'all products'")
    category: Optional[str] = Field(None, description="Optional category filter")
    price_min: Optional[float] = Field(None, description="Minimum price filter")
    price_max: Optional[float] = Field(None, description="Maximum price filter")
    page: int = Field(1, ge=1, description="Page number (1-based)")
    # Allow larger requested limits; internal logic clamps to the public contract max (200).
    limit: int = Field(20, ge=1, description="Page size (internally clamped to max 200)")


class FindProductsPayload(BaseModel):
    search: SearchFilters

class MultiSearchFilters(BaseModel):
    query: str = Field("", description="Search query, empty string means 'all products'")
    category: Optional[str] = Field(None, description="Optional category filter")
    price_min: Optional[float] = Field(None, description="Minimum price filter")
    price_max: Optional[float] = Field(None, description="Maximum price filter")
    currency: Optional[str] = Field(None, description="Currency for explicit canonical price bounds")
    request_context: Dict[str, Any] = Field(default_factory=dict)
    merchant_id: Optional[str] = Field(None, alias="merchantId")
    merchant_ids: List[str] = Field(default_factory=list, alias="merchantIds", max_length=50)
    search_all_merchants: Optional[bool] = Field(None, alias="searchAllMerchants")
    page: int = Field(1, ge=1, description="Page number (1-based)")
    # Front-ends may request above 200; we clamp internally to 200.
    limit: int = Field(20, ge=1, description="Page size (internally clamped to max 200)")
    in_stock_only: bool = Field(False, description="Return only in-stock products when true")
    catalog_entity_mode: Optional[str] = Field(
        None,
        alias="catalogEntityMode",
        description="canonical_sig returns sig products with internal/external supply in offers",
    )
    commerce_surface: Optional[str] = Field(
        None,
        alias="commerceSurface",
        description="Serving surface eligibility policy (agent_api | ucp | acp)",
    )
    # The market the BUYER's request named, raw — the gateway sends it here
    # (`firstNonEmptyString(search?.market, metadata?.market)`), and before this field existed the
    # model silently dropped it. PROVENANCE ONLY: read by `_request_market_for_multi` to decide
    # `market_observed` on minted `/r` tokens; it filters and serves nothing. `exclude=True` keeps
    # it out of every `model_dump`, so no cache key or forwarded body changes because of it.
    market: Optional[str] = Field(None, exclude=True, description="Buyer market, provenance only")
    # DECISION D-10: the gateway sends `market: "US"` for a search that named no market, and says so here. The
    # market is then ASSUMED, not observed (`_request_market_for_multi` answers None), so a minted `/r` token never
    # claims the buyer named it. Provenance only, and excluded from every dump like `market`.
    market_assumed: bool = Field(False, exclude=True, description="The market was assumed, provenance only")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("market_assumed", mode="before")
    @classmethod
    def _assumed_is_true_or_false(cls, value: Any) -> bool:
        """Only a literal True assumes; anything else (a string, a number) is the default: not assumed."""
        return strict_true(value)

    @field_validator("market", mode="before")
    @classmethod
    def _market_is_a_string_or_unnamed(cls, value: Any) -> Optional[str]:
        """TOLERANT, like the model was before the field existed (it silently ignored the key): a
        non-string `search.market` (5, [], ["US"], {...}, true) is UNNAMED, never a validation
        error inside the handler. Validity is the sink's question (`iso2_market`), not this one."""
        return value if isinstance(value, str) else None


class UserIntent(BaseModel):
    id: Optional[str] = Field(None, description="Accounts user id or email if available")
    email: Optional[str] = Field(None, description="Optional explicit email")
    recent_queries: List[str] = Field(default_factory=list, description="Recent free-text queries from the user")


class RequestMetadata(BaseModel):
    creator_id: Optional[str] = Field(None, alias="creatorId", description="Creator id for contextual recommendations")
    creator_name: Optional[str] = Field(None, alias="creatorName", description="Human friendly creator name")
    source: Optional[str] = Field(None, description="Calling surface (e.g. creator_agent)")
    trace_id: Optional[str] = Field(None, alias="traceId", description="Optional trace id for observability")
    commerce_surface: Optional[str] = Field(
        None,
        alias="commerceSurface",
        description="Serving surface eligibility policy (agent_api | ucp | acp)",
    )

    model_config = ConfigDict(populate_by_name=True)


class FindProductsMultiPayload(BaseModel):
    search: MultiSearchFilters
    user: Optional[UserIntent] = None
    metadata: Optional[RequestMetadata] = None
    payment_context: Optional[PivotPaymentContext] = None
    creator_id: Optional[str] = Field(None, alias="creatorId", description="Optional creator context to scope results")
    intent_safety: Optional[Dict[str, Any]] = Field(
        None,
        description="Optional structured intent safety hints from upstream (e.g. high_level_intent, forbid/filter adult).",
    )

    model_config = ConfigDict(populate_by_name=True)


class SimilarUserContext(BaseModel):
    id: Optional[str] = Field(None, description="Accounts user id or email if available")
    recent_queries: List[str] = Field(default_factory=list, description="Recent free-text queries from the user")
    segments: List[str] = Field(default_factory=list, description="User segments for personalization")


class FindSimilarProductsPayload(BaseModel):
    product_id: str = Field(..., description="Base product id to find similar products for")
    merchant_id: Optional[str] = Field(None, description="Optional merchant id for the base product")
    creator_id: Optional[str] = Field(None, description="Optional creator context to scope results")
    limit: int = Field(6, ge=1, le=30, description="Max similar products to return (default 6, max 30)")
    strategy: Optional[SimilarityStrategy] = Field(None, description="Similarity strategy to use; defaults to auto")
    user: Optional[SimilarUserContext] = None
    locale: Optional[str] = None
    currency: Optional[str] = None
    metadata: Optional[RequestMetadata] = None
    debug: Optional[bool] = Field(False, description="Enable debug scores in dev environments")


class OffersResolveProductRef(BaseModel):
    """
    Standardized product reference for offer resolution.

    - sku_id: preferred when available (variant-level resolution)
    - product_id: fallback when sku_id is missing
    """

    product_id: Optional[str] = Field(None, description="Product id or external_product_id")
    sku_id: Optional[str] = Field(None, description="SKU / variant id")
    merchant_id: Optional[str] = Field(None, description="Optional merchant scope for deterministic resolution")
    # P5 (OFFERS_RESOLVE_PARTNER_INPUT, default off): a partner's own description of the product, read
    # only when no product_id/sku_id is given, never resolved by text (services/offers_partner_input).
    # Any, not str: a non-string is refused by name (`product_invalid`) instead of failing validation.
    brand: Optional[Any] = Field(None, description="Partner's brand name (echoed back, never matched)")
    title: Optional[Any] = Field(None, description="Partner's product name (echoed back, never matched)")
    variant_title: Optional[Any] = Field(None, description="Partner's variant name (echoed back, never matched)")


class OffersResolvePayload(BaseModel):
    product: OffersResolveProductRef
    # P5 (OFFERS_RESOLVE_PARTNER_INPUT, default off): a partner names the product by barcode or product
    # URL, read only when no product_id/sku_id is given and resolved only to an EXACT match in our own
    # stored data (services/offers_partner_input). Any, not str: a malformed value is refused by name
    # (`gtin_invalid`, `product_url_invalid`) instead of failing validation.
    gtin: Optional[Any] = Field(None, description="GS1 GTIN-8/12/13/14 (exact match only)")
    product_url: Optional[Any] = Field(
        None, alias="productUrl", description="http(s) product page URL (exact match only; never fetched)"
    )
    # Set by `_normalize_offers_resolve_payload` when `product_url` and `productUrl` were BOTH sent with
    # different values: one URL, or the request is refused (`product_url_invalid`). Never read when off.
    product_url_conflict: bool = Field(False, description="product_url and productUrl differ (internal)")
    limit: int = Field(10, ge=1, le=30, description="Max offers to return")
    # Any, not str: a market that is not a string (123, a list) is refused by name in the handler
    # (`market_invalid`) instead of failing validation as a 500.
    market: Optional[Any] = Field(None, description="Market for outbound allowlist and UTM")
    tool: Optional[str] = Field(None, description="Tool identifier for outbound allowlist and UTM")
    commerce_surface: Optional[str] = Field(
        None,
        alias="commerceSurface",
        description="Serving surface eligibility policy (agent_api | ucp | acp)",
    )
    # OPT-IN, for a caller that verifies offers live with the merchant before serving them (the
    # gateway's get_offers under UCP_LIVE_OFFER_READ=enforce). A seed gated ONLY for freshness is then
    # returned flagged `requires_live_verification` instead of dropped. Absent: unchanged.
    include_live_verification_offers: bool = Field(
        False,
        alias="includeLiveVerificationOffers",
        description="Return freshness-gated seed offers flagged requires_live_verification",
    )
    # The gateway's SIGNED live reads of offers a first pass returned flagged (contract 2026-10-15,
    # services/offer_live_verification). A token that verifies and matches one flagged offer
    # unlocks that offer's normal cart path at the live price, for this answer only. Read only with
    # `include_live_verification_offers`; at most MAX_TOKENS are read, each at most MAX_TOKEN_CHARS.
    # Deliberately lenient in shape: a bad assertion is ignored and counted, never a failed request.
    live_verifications: Optional[List[Any]] = Field(
        None,
        alias="liveVerifications",
        description="Gateway-signed live verifications of flagged offers (internal)",
    )
    # ADR-025: a dry run (the gateway's GET_OFFERS_LIVE_CART=shadow second pass) answers identically
    # but records NO issued clicks -- its links are never handed to anyone.
    live_verifications_dry_run: bool = Field(
        False,
        alias="liveVerificationsDryRun",
        description="Answer identically, record no issued clicks (internal)",
    )
    # DECISION D-10: the gateway's get_offers sends `market: "US"` for a call that named no market (so the
    # cart gate and currency filter run as US) and says so here. The market is then ASSUMED, not observed:
    # a minted `/r` token must not claim the buyer named it. Absent/False: unchanged.
    market_assumed: bool = Field(
        False,
        alias="marketAssumed",
        description="The market was assumed (US) for a request that named none (internal)",
    )

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("market_assumed", mode="before")
    @classmethod
    def _assumed_is_literal_true(cls, value: Any) -> bool:
        """Only a literal True; anything else (None, "true", 1, {...}) is not assumed, and never an error."""
        return strict_true(value)


#: The live-verification reasons that are ONLY about freshness (7-day content / link clocks). A seed
#: gated for these alone may be returned to an opted-in caller that re-reads it live; any other
#: reason (locale/market or currency mismatch, zero variants) still drops it.
_FRESHNESS_ONLY_LIVE_VERIFICATION_REASONS = frozenset(
    {"stale_snapshot", "destination_stale", "destination_never_verified"}
)


def _live_lookup_variant_id(entry: Any) -> Optional[str]:
    """The ONE merchant variant id a stored seed entry CLAIMS (variant_id, variantId, id,
    shopify_variant_id, source_variant_id -- a JSON-LD @id's `?variant=N` included -- plus its own
    `url`'s `variant=`), or None when it claims none or several. Never `sku`: on this corpus an
    8+-digit sku is routinely a barcode, which would either name a wrong id or make a real one
    ambiguous (review of #2629)."""
    if not isinstance(entry, dict):
        return None
    ids = set(stored_entry_claimed_variant_ids(entry))
    named = url_named_variant_id(entry.get("url"))
    if named:
        ids.add(named)
    ids = sorted(i for i in ids if i.isdigit())
    return ids[0] if len(ids) == 1 else None


def _stale_variant_options(options: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A flagged offer's variant options with nothing the stale read says claimed: no `in_stock`, and
    each stated price marked `price_stale`."""
    out = []
    for opt in options or []:
        if not isinstance(opt, dict):
            continue
        clean = {k: v for k, v in opt.items() if k != "in_stock"}
        if "price" in clean:
            clean["price_stale"] = True
        out.append(clean)
    return out


def _live_verification_returned_of(offers: List[Dict[str, Any]]) -> Dict[str, int]:
    """What an opted-in caller actually receives: flagged offers in the FINAL list, and their seeds."""
    flagged = [o for o in offers or [] if isinstance(o, dict) and o.get("requires_live_verification")]
    seeds = {((o.get("source") or {}).get("seed_id")) for o in flagged}
    return {"seeds": len({s for s in seeds if s}), "offers": len(flagged)}


def _normalize_find_products_payload(raw_payload: Dict[str, Any]) -> Dict[str, Any]:
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    search_raw = payload.get("search")
    if isinstance(search_raw, dict):
        search = dict(search_raw)
    else:
        search = dict(payload)
    return {"search": search}


def _normalize_find_products_multi_payload(raw_payload: Dict[str, Any]) -> Dict[str, Any]:
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    search_raw = payload.get("search")
    if isinstance(search_raw, dict):
        search = dict(search_raw)
    else:
        search = {}
        for key in (
            "query",
            "category",
            "price_min",
            "price_max",
            "currency",
            "request_context",
            "merchant_id",
            "merchantId",
            "merchant_ids",
            "merchantIds",
            "search_all_merchants",
            "searchAllMerchants",
            "page",
            "limit",
            "in_stock_only",
            "commerce_surface",
            "commerceSurface",
            "catalog_entity_mode",
            "catalogEntityMode",
        ):
            if key in payload:
                search[key] = payload.get(key)
    normalized: Dict[str, Any] = {"search": search}
    for key in ("user", "metadata", "payment_context", "paymentContext", "creator_id", "creatorId", "intent_safety"):
        if key in payload:
            normalized["payment_context" if key == "paymentContext" else key] = payload.get(key)
    return normalized


def _normalize_offers_resolve_payload(raw_payload: Dict[str, Any]) -> Dict[str, Any]:
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    product_raw = payload.get("product")
    if isinstance(product_raw, dict):
        product = dict(product_raw)
    else:
        product = {}

    for key in ("product_id", "productId", "sku_id", "skuId", "merchant_id", "merchantId"):
        if key in payload and key not in product:
            product[key] = payload.get(key)

    normalized: Dict[str, Any] = {"product": product}
    for key in ("limit", "market", "tool", "commerce_surface", "commerceSurface",
                "include_live_verification_offers", "includeLiveVerificationOffers",
                "live_verifications", "liveVerifications",
                "live_verifications_dry_run", "liveVerificationsDryRun",
                "market_assumed", "marketAssumed",
                # P5 partner inputs (read only under OFFERS_RESOLVE_PARTNER_INPUT=on).
                "gtin", "product_url", "productUrl"):
        if key in payload:
            normalized[key] = payload.get(key)
    # P5: both spellings of one URL, with different values, name no one URL.
    if "product_url" in payload and "productUrl" in payload and payload.get("product_url") != payload.get("productUrl"):
        normalized["product_url_conflict"] = True
    return normalized


def _safe_lower(s: Any) -> str:
    return str(s or "").strip().lower()


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards so an interpolated literal matches itself.

    Needed for the storage-format attached-seed lookup (see IDENTITY_REFERENCE
    Trap T1): ``merchant_id`` values contain underscores (``merch_...``), and an
    unescaped ``_`` in a LIKE pattern matches any single char, which would
    over-match across merchants. Pair every LIKE using an escaped value with
    ``ESCAPE '\\'``.
    """
    return str(value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_catalog_product_key(key: Any) -> Optional[Tuple[str, str, str]]:
    """Split the STORAGE-format product key `prod::{merchant}::{platform}::{pid}`.

    Returns (merchant, platform, source_product_id) or None if `key` is not the
    `prod::` storage form (e.g. NULL, or a bare/pipe form — see IDENTITY_REFERENCE
    Trap T1). Source product ids never contain `::`, so the pid is the 4th segment.
    """
    if not isinstance(key, str) or not key.startswith("prod::"):
        return None
    parts = key.split("::")
    if len(parts) < 4 or not parts[1] or not parts[3]:
        return None
    return parts[1], parts[2], "::".join(parts[3:])


def _coerce_int(v: Any) -> Optional[int]:
    try:
        if v is None:
            return None
        return int(v)
    except Exception:
        return None


def _coerce_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        return float(v)
    except Exception:
        return None


def _positive_price_amount(value: Any) -> Optional[float]:
    """Read a positive Money-like amount without inventing a price."""
    if isinstance(value, dict):
        candidates = [
            value.get("amount"),
            value.get("value"),
            value.get("price_amount"),
            value.get("price"),
            value.get("current_price"),
            value.get("sale_price"),
            value.get("min_price"),
        ]
        for nested_key in ("current", "sale", "min"):
            nested = value.get(nested_key)
            if isinstance(nested, dict):
                candidates.extend([nested.get("amount"), nested.get("value")])
        for candidate in candidates:
            amount = _positive_price_amount(candidate)
            if amount is not None:
                return amount
        return None

    amount = _coerce_float(value)
    return amount if amount is not None and amount > 0 else None


def _observed_price_currency(value: Any, fallback: Any = None) -> Optional[str]:
    if isinstance(value, dict):
        for key in ("currency", "currency_code", "price_currency"):
            currency = str(value.get(key) or "").strip().upper()
            if currency:
                return currency
        for nested_key in ("current", "sale", "min"):
            currency = _observed_price_currency(value.get(nested_key))
            if currency:
                return currency
    currency = str(fallback or "").strip().upper()
    return currency or None


def _has_canonical_price_or_offer(product: Any) -> bool:
    """A searchable product must carry a positive, currency-qualified price.

    This is deliberately evaluated on the final card payload rather than a
    retrieval lane, so cached, pivot, delegated, internal, and external cards
    all obey the same public contract.
    """
    if not isinstance(product, dict):
        return False

    product_currency = _observed_price_currency(
        product,
        product.get("currency") or product.get("price_currency"),
    )

    def is_priced(value: Any, fallback_currency: Any) -> bool:
        return (
            _positive_price_amount(value) is not None
            and _observed_price_currency(value, fallback_currency) is not None
        )

    for key in (
        "price",
        "pricing",
        "price_amount",
        "current_price",
        "sale_price",
        "min_price",
        "offer_price",
    ):
        if is_priced(product.get(key), product_currency):
            return True

    for variant in product.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        variant_currency = _observed_price_currency(variant, product_currency)
        for key in ("price", "pricing", "price_amount", "current_price"):
            if is_priced(variant.get(key), variant_currency):
                return True

    for offer in product.get("offers") or []:
        if not isinstance(offer, dict):
            continue
        offer_currency = _observed_price_currency(offer, product_currency)
        for key in ("price", "pricing", "price_amount", "current_price"):
            if is_priced(offer.get(key), offer_currency):
                return True

    return False


def _enforce_search_price_contract(result: Dict[str, Any]) -> None:
    """Remove search cards that cannot state a canonical price or seller offer."""
    products = result.get("products")
    if not isinstance(products, list):
        return

    priced_products = [
        product for product in products if _has_canonical_price_or_offer(product)
    ]
    dropped = len(products) - len(priced_products)
    result["products"] = priced_products
    result["page_size"] = len(priced_products)
    if isinstance(result.get("total"), int):
        result["total"] = max(0, result["total"] - dropped)

    metadata = result.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    metadata["price_contract"] = {
        "canonical_price_or_offer_required": True,
        "dropped_unpriced": dropped,
    }
    result["metadata"] = metadata
    if dropped:
        logger.info(
            "find_products_multi.excluded_unpriced",
            extra={"dropped": dropped, "surface": "find_products_multi"},
        )


def _row_to_dict(row: Any) -> Dict[str, Any]:
    if isinstance(row, dict):
        return row
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        try:
            return dict(mapping)
        except Exception:
            pass
    try:
        return dict(row)
    except Exception:
        return {}


def _products_cache_row_candidate(row: Any) -> tuple[str, Optional[Dict[str, Any]]]:
    """Parse a products_cache row into (merchant_id, product_data dict).

    `databases` returns Record objects (not dicts) whose `.get` attribute
    resolves to a column lookup, so row.get(...) must never be called on the
    raw row. Returns ("", None) / (mid, None) when the row is unusable.
    """
    row_map = _row_to_dict(row)
    mid = str(row_map.get("merchant_id") or "").strip()
    product_data = row_map.get("product_data")
    if isinstance(product_data, str):
        try:
            product_data = json.loads(product_data)
        except Exception:
            return mid, None
    if not isinstance(product_data, dict):
        return mid, None
    return mid, product_data


def _order_row_merchant_items(row: Any) -> tuple[Any, Optional[List[Any]]]:
    """Parse an orders row into (merchant_id, items list).

    Same Record-vs-dict trap as _products_cache_row_candidate: rows from
    database.fetch_all are Record objects, so row.get(...) must never be
    called on the raw row. `items` may arrive as a JSON string or an
    already-decoded list. Returns (merchant_id, None) when items are unusable.
    """
    row_map = _row_to_dict(row)
    merchant_id = row_map.get("merchant_id")
    raw_items = row_map.get("items")
    if isinstance(raw_items, str):
        try:
            raw_items = json.loads(raw_items)
        except Exception:
            return merchant_id, None
    if not isinstance(raw_items, list):
        return merchant_id, None
    return merchant_id, raw_items


def _extract_price_currency_from_variant(
    v: Dict[str, Any], fallback_currency: Optional[str]
) -> tuple[Optional[float], Optional[str]]:
    """Variant price and currency, with UNKNOWN preserved as None.

    `fallback_currency` is a caller-supplied observation, not a default: when the
    caller has nothing, it passes None and this returns None rather than
    inventing one. The signature used to force `str`, which is why the
    offers.resolve caller had its own `or "USD"` tail — the type demanded a
    fabrication. #1634.
    """
    price = (
        v.get("price_amount")
        if v.get("price_amount") is not None
        else v.get("price")
        if v.get("price") is not None
        else v.get("amount")
        if v.get("amount") is not None
        else None
    )
    currency = _observed_currency(
        v.get("price_currency"), v.get("currency"), v.get("currency_code"), fallback_currency
    )
    return (_coerce_float(price), currency)


def _seed_variants(seed_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = seed_data.get("variants")
    if isinstance(raw, list):
        return [it for it in raw if isinstance(it, dict)]
    return []


def _seed_image_url(row: Dict[str, Any], seed_data: Dict[str, Any]) -> Optional[str]:
    for key in ("image_url",):
        v = row.get(key) or seed_data.get(key)
        if isinstance(v, str) and v.startswith(("http://", "https://")):
            return v
    snap = seed_data.get("snapshot")
    if isinstance(snap, dict):
        v = snap.get("image_url")
        if isinstance(v, str) and v.startswith(("http://", "https://")):
            return v
    return None


def _seed_display_name(row: Dict[str, Any], seed_data: Dict[str, Any]) -> str:
    for key in ("merchant_display_name", "merchant_name", "brand", "vendor", "store_name"):
        v = row.get(key) or seed_data.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    domain = row.get("domain") or seed_data.get("domain")
    if isinstance(domain, str) and domain.strip():
        return domain.strip()
    return "External"


def _seed_offer_variant_id(v: Dict[str, Any]) -> str:
    raw = (
        v.get("variant_id")
        or v.get("variantId")
        or v.get("sku")
        or v.get("sku_id")
        or v.get("id")
        or ""
    )
    return str(raw).strip()


def _representative_seed_variant(
    variants: List[Dict[str, Any]], row: Dict[str, Any], seed_data: Dict[str, Any], stock: Any
) -> Optional[Dict[str, Any]]:
    """The variant a seller listing's single offer stands for: the variant the seed is attached
    to while it is in stock, else the first one the seed's stock rule calls in stock, else the
    attached one, else the first. None for a listing with no stored variants (its offer is
    product-level, as before).

    The attached variant is found as `_attached_variant_is_this_offer` finds it: the ONE shared
    reader (`stored_entry_answers_to`, #2627 -- every identity key canonically, and the `variant=` a
    JSON-LD `@id` names), and only while the entries naming it agree on its price
    (`namers_agree_on_price`): entries naming one variant at $19 and $29 name neither. Whether
    that entry's offer may then carry the attached cart is still that rule's decision, made per
    offer in `_external_seed_redirect_identity`; this only chooses which variant the listing's
    one offer is. A sold-out attached variant does not make an in-stock listing look sold out."""
    if not variants:
        return None
    attached = canonical_variant_id(
        str(row.get("attached_variant_id") or seed_data.get("attached_variant_id") or "").strip()
    )
    attached_entry = None
    if attached:
        answering = [v for v in variants if isinstance(v, dict) and stored_entry_answers_to(v, attached)]
        if answering and namers_agree_on_price(variants, attached):
            attached_entry = answering[0]

    def _in_stock(v: Dict[str, Any]) -> bool:
        return seed_variant_stock_fields(v.get("availability"), stock).get("in_stock") is True

    if attached_entry is not None and _in_stock(attached_entry):
        return attached_entry
    for v in variants:
        if _in_stock(v):
            return v
    return attached_entry if attached_entry is not None else variants[0]


# The most variants one offer lists (a foundation range can run past 50 shades).
_MAX_VARIANT_OPTIONS = 60


def _seed_variant_option_entries(variants: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], str]]:
    """(stored entry, option id) for each option `_seed_variant_options_summary` lists, in its order."""
    out: List[Tuple[Dict[str, Any], str]] = []
    for v in variants:
        if len(out) >= _MAX_VARIANT_OPTIONS:
            break
        vid = _seed_offer_variant_id(v)
        if vid:
            out.append((v, vid))
    return out


def _live_verified_variant_options(
    variants: List[Dict[str, Any]], options: List[Dict[str, Any]], claims: Any
) -> List[Dict[str, Any]]:
    """An offer a gateway live read unlocked: the options whose stored entry is the verified variant
    (`_live_lookup_variant_id` == claims.vid) carry the live price and stock; every other option is
    the same stale read as on a flagged offer (`_stale_variant_options`)."""
    out: List[Dict[str, Any]] = []
    for (entry, _vid), opt in zip(_seed_variant_option_entries(variants), options or []):
        if _live_lookup_variant_id(entry) == claims.vid:
            live = {k: v for k, v in opt.items() if k not in ("in_stock", "price_stale")}
            live.update(price=claims.a, currency=claims.c, in_stock=claims.av)
            out.append(live)
        else:
            out.extend(_stale_variant_options([opt]))
    return out


def _seed_variant_options_summary(
    variants: List[Dict[str, Any]], stock: Any, *, fallback_currency: Optional[str]
) -> List[Dict[str, Any]]:
    """One listing's options as an agent chooses among them: id, label, price, stock. No links:
    a link is minted only for the variant a caller names (`product.sku_id`), so this list costs
    no clicks and records no issued links (ADR-025). At most `_MAX_VARIANT_OPTIONS` entries; the
    offer's `variant_count` says how many there are."""
    out: List[Dict[str, Any]] = []
    for v, vid in _seed_variant_option_entries(variants):
        amount, currency = _extract_price_currency_from_variant(v, fallback_currency=fallback_currency)
        entry: Dict[str, Any] = {"variant_id": vid, "title": v.get("title") or None}
        if amount is not None:
            entry["price"] = amount
            entry["currency"] = currency
        in_stock = seed_variant_stock_fields(v.get("availability"), stock).get("in_stock")
        if in_stock is not None:
            entry["in_stock"] = in_stock
        out.append(entry)
    return out


def _seed_variant_identity_claim(v: Dict[str, Any]) -> str:
    """The subset of `_seed_offer_variant_id`'s chain that CLAIMS to be a variant id.

    `sku` and `sku_id` are deliberately absent. A stock-keeping string is not a claim about
    which variant the merchant issued — and on this corpus it is routinely an EAN-13 or UPC-12
    barcode, which is 8+ digits and therefore reads as a Shopify variant id to
    `services/variant_identity` by shape alone.

    That distinction only matters in ONE direction, and round 3 of review found the direction
    that bites. Matching may use the broad chain: a SKU string that happens to equal a stored
    `source_variant_id` IS that variant, and treating the equality as a coincidence would throw
    away real hand-overs. CONTRADICTING may not: a barcode that names no variant is an ABSENCE
    of information, and letting it refuse a variant we did resolve would have made the
    seed-stamp rule veto precisely the hand-overs `backfill_shopify_variant_ids.py` is run to
    enable — `stamp_variant_ids` writes only `shopify_variant_id` and leaves `sku` untouched,
    so the two would sit side by side in one snapshot entry and disagree.
    """
    raw = v.get("variant_id") or v.get("variantId") or v.get("id") or ""
    return str(raw).strip()


def _classify_db_reason_code(exc: Exception) -> str:
    msg = str(exc or "").lower()
    exc_type = type(exc).__name__.lower()
    if (
        "ambiguousparametererror" in exc_type
        or "ambiguous parameter" in msg
        or "could not determine data type of parameter" in msg
    ):
        return "db_ambiguous_param"
    if isinstance(exc, asyncio.TimeoutError) or "timeout" in msg:
        return "db_query_timeout"
    if "does not exist" in msg or "undefined table" in msg or "undefined column" in msg or "relation" in msg:
        return "db_schema"
    if "password authentication failed" in msg or "authentication failed" in msg or "permission denied" in msg:
        return "db_auth"
    if "too many connections" in msg or "connection refused" in msg or "connection reset" in msg:
        return "db_connection"
    return "db_error"


def _expand_ref_aliases(raw_ref: Optional[str]) -> List[str]:
    """
    Expand a product/sku reference into stable aliases:
    - raw string
    - URL-derived id (e.g. /products/9886499864904?merchant_id=...)
    - Shopify GID <-> numeric id variants
    """
    raw = str(raw_ref or "").strip()
    if not raw:
        return []

    aliases: List[str] = []

    def _add(v: Optional[str]) -> None:
        s = str(v or "").strip()
        if s and s not in aliases:
            aliases.append(s)

    _add(raw)

    # URL form: https://.../products/<id>?...
    if raw.startswith(("http://", "https://")):
        try:
            parsed = urlparse(raw)
            path_parts = [p for p in (parsed.path or "").split("/") if p]
            for idx, part in enumerate(path_parts):
                if part == "products" and idx + 1 < len(path_parts):
                    _add(path_parts[idx + 1])
            q = parsed.query or ""
            if q:
                # Lightweight query parser to avoid importing parse_qs in hot path.
                for item in q.split("&"):
                    if "=" not in item:
                        continue
                    k, v = item.split("=", 1)
                    if k in {"product_id", "productId", "id", "variant_id", "variantId", "sku_id", "skuId"}:
                        _add(v)
        except Exception:
            pass

    # GID form: gid://shopify/Product/123456 or ProductVariant.
    gid_match = re.search(r"gid://shopify/(?:Product|ProductVariant)/(\d+)", raw)
    if gid_match:
        _add(gid_match.group(1))

    # Numeric id can map to common Shopify GID aliases.
    if raw.isdigit():
        _add(f"gid://shopify/Product/{raw}")
        _add(f"gid://shopify/ProductVariant/{raw}")

    # Generic suffix extraction, useful when IDs are wrapped (e.g. "shopify:988...").
    if ":" in raw:
        _add(raw.split(":")[-1])
    if "/" in raw:
        _add(raw.rstrip("/").split("/")[-1])

    return aliases[:20]


# A ref that is an id minted by a hash or a uuid: a Pivota signature (sig_ + 32 hex), content key
# (ck_ + 32 hex), identity proposal (irp_ + 32 hex), external seed id (ext_ + 24 hex), or a uuid.
# A product title never contains one, so offers.resolve's fuzzy seed lookup skips its title arm
# for these. Exact lengths, not bare prefixes: `_` is a LIKE wildcard, so a loose "ck_100" would
# turn into %ck_100% and match the title "Pack 100ml".
_ID_SHAPED_REF_RE = re.compile(
    r"(?:sig_[0-9a-f]{32}|ck_[0-9a-f]{32}|irp_[0-9a-f]{32}|ext_[0-9a-f]{24}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def _is_id_shaped_ref(ref: str) -> bool:
    return bool(_ID_SHAPED_REF_RE.fullmatch(str(ref or "").strip()))


def _fuzzy_seed_ref_clauses(
    product_id_aliases: List[str], sku_id_aliases: List[str]
) -> Tuple[List[str], Dict[str, Any]]:
    """The WHERE conjuncts and binds of offers.resolve's external_seed_by_fuzzy_ref statement.

    Every LIKE arm is spelled the way prod's hand-built trigram GINs are keyed
    (idx_eps_active_any_*_trgm, `gin (lower(<col>) gin_trgm_ops) WHERE status = 'active'`;
    db/migrations/270_external_seed_active_any_trgm_indexes.sql.disabled), so each arm is a bitmap
    probe and not a scan. The statement used to read LOWER(COALESCE(title,'')), which matches no
    index: every call scanned the whole table (6.7-7.3 s measured on prod 2026-10-19) and timed out
    under the 1.2 s seed budget. Dropping the COALESCE returns the same rows: a NULL column makes
    its arm NULL instead of matching '', and '' matches '%<alias>%' only when the alias is all '%',
    a pattern the seed_data arm (NOT NULL) of the same alias already matches on every row.

    An id-shaped ref (`_is_id_shaped_ref`) skips the title arm. Its url and seed_data arms stay:
    an ext_ id or a uuid does appear in OTHER seeds' seed_data and urls (copied attached keys,
    Wix product ids), and with the index those arms cost a probe.
    """
    clauses: List[str] = []
    params: Dict[str, Any] = {}
    if product_id_aliases:
        pid_clause: List[str] = []
        for idx, pid_alias in enumerate(product_id_aliases[:8]):
            pid_key = f"pid_{idx}"
            like_key = f"pid_like_{idx}"
            params[pid_key] = pid_alias
            params[like_key] = f"%{_safe_lower(pid_alias)}%"
            arms = [f"external_product_id = :{pid_key}"]
            if not _is_id_shaped_ref(pid_alias):
                arms.append(f"LOWER(title) LIKE :{like_key}")
            arms += [
                f"LOWER(canonical_url) LIKE :{like_key}",
                f"LOWER(destination_url) LIKE :{like_key}",
                f"LOWER(CAST(seed_data AS TEXT)) LIKE :{like_key}",
            ]
            pid_clause.append("(" + " OR ".join(arms) + ")")
        clauses.append("(" + " OR ".join(pid_clause) + ")")
    if sku_id_aliases:
        sku_clause: List[str] = []
        for idx, sku_alias in enumerate(sku_id_aliases[:8]):
            key = f"sku_like_{idx}"
            params[key] = f"%{_safe_lower(sku_alias)}%"
            sku_clause.append(f"LOWER(CAST(seed_data AS TEXT)) LIKE :{key}")
        clauses.append("(" + " OR ".join(sku_clause) + ")")
    return clauses, params


# A term the identity retry may send to the trigram indexes: two or more words of lower-case ASCII
# letters and digits, single-spaced -- a multi-word `_normalize_offer_title` output.
_IDENTITY_INDEXED_TERM_RE = re.compile(r"[a-z0-9]+(?: [a-z0-9]+)+")


def _identity_title_arm(key: str, term: str) -> str:
    """One title term's arm of offers.resolve's external_seed_by_internal_identity statement.

    main read `LOWER(COALESCE(title,'')) LIKE :t OR LOWER(COALESCE(seed_data->>'title','')) LIKE :t`,
    and neither side matched an index, so every identity retry scanned the whole seed table. For a
    multi-word term (`_IDENTITY_INDEXED_TERM_RE`) each side is spelled as an index is keyed, both
    WHERE status = 'active':
      - `LOWER(title)`: prod's `idx_eps_active_any_title_trgm` (migration 270). A NULL title makes
        the arm NULL instead of `'' LIKE '%<term>%'`, which is false for a term with a letter or
        digit, so the rows are the same.
      - `LOWER(COALESCE(seed_data->>'title',''))`: main's own expression, unchanged, which
        `idx_eps_active_any_seed_title_trgm` (migration 271, built out of band) is keyed on. Until it
        is built the statement plans as main's did.

    A ONE-word term (the brand-stripped "toner" of "COSRX Toner", "serum", "cream") keeps main's
    arm, and with it the whole statement keeps main's plan: one unindexed OR arm makes it a parallel
    Seq Scan, exactly as before. Such a word can sit in a large share of seed titles, and a bitmap
    scan over most of the table rechecks every OR arm and the brand filter row by row, detoasting
    seed_data, on one process; on a table where the word is in every title that was 2.5-7x main's
    time (controller review of be#2650). Migration 271's expression statistics let a CUSTOM plan see
    that a common multi-word term is common and choose main's scan itself; a GENERIC plan (asyncpg
    prepares, and Postgres may keep a plan built without the binds) cannot, and the word count is
    the guard that does not depend on the plan.

    An indexed prefilter on seed_data::text was tried and rejected: a common title word's trigrams
    sit in nearly every 25 KB seed_data text, and rechecking those rows cost 6.3 s for 8 terms where
    main's scan cost 0.8 s.
    """
    title = "LOWER(title)" if _IDENTITY_INDEXED_TERM_RE.fullmatch(term or "") else "LOWER(COALESCE(title,''))"
    return f"({title} LIKE :{key} OR LOWER(COALESCE(seed_data->>'title','')) LIKE :{key})"


def _offers_scope_or_none(raw: Any) -> Optional[str]:
    """A usable merchant scope, or None.

    'external_seed' is the SOURCING sentinel every mirrored seed row advertises as its
    merchant_id — and get_offers callers echo advertised fields back, so the sentinel arrives
    here as a "scope" pointing at a merchant that does not exist. Treat it as unscoped (same
    rule as the gateway's services/sourcingSentinel), so seed products resolve by identity
    instead of dying inside a fake merchant's empty catalog.

    A HOST IS NOT A MERCHANT SCOPE EITHER, and that is no longer hypothetical. Seed and
    retailer offers advertise `merchant_id` so an agent can NAME the seller, and the seed
    lane's identity is a destination host (`rovectin.com`) because a seed has no
    `catalog_merchants` row. Callers echo advertised fields back, so that host arrives here
    as a "scope" — and `catalog_products.merchant_id` is always `merch_obs_…`, never a host,
    so scoping to it matches zero rows, disables the canonical-context prefetch, and returns
    an empty list for the agent's most obvious follow-up call. Naming the merchant and then
    refusing to answer about it is worse than not naming it.

    So the rule is a SHAPE, not a list of known sentinels: a real Pivota merchant id has no
    dot in it. One more sentinel would have been the third patch to the same allowlist.
    """
    s = str(raw or "").strip()
    if not s or s.lower() in {"external_seed", "external seed"}:
        return None
    if "." in s:
        return None
    return s


def _resolve_offers_merchant_scope(
    *,
    payload: OffersResolvePayload,
    request_metadata: Optional[Dict[str, Any]],
) -> Optional[str]:
    # Explicit scope in payload wins.
    scoped = _offers_scope_or_none(payload.product.merchant_id)
    if scoped:
        return scoped
    meta = request_metadata if isinstance(request_metadata, dict) else {}
    for key in ("merchant_id", "merchantId"):
        val = _offers_scope_or_none(meta.get(key))
        if val:
            return val
    merchant_scope = meta.get("merchant_scope")
    if isinstance(merchant_scope, list):
        for val in merchant_scope:
            s = _offers_scope_or_none(val)
            if s:
                return s
    if isinstance(merchant_scope, str):
        s = _offers_scope_or_none(merchant_scope)
        if s:
            return s
    return None


def _extract_raw_commerce_surface(
    *,
    payload_surface: Optional[str],
    request_metadata: Optional[Dict[str, Any]],
) -> Optional[str]:
    raw = str(payload_surface or "").strip()
    if raw and raw.lower() != "unknown":
        return raw
    meta = request_metadata if isinstance(request_metadata, dict) else {}
    for key in ("commerce_surface", "commerceSurface"):
        value = str(meta.get(key) or "").strip()
        if value and value.lower() != "unknown":
            return value
    return None


def _resolve_commerce_surface(
    *,
    payload_surface: Optional[str],
    request_metadata: Optional[Dict[str, Any]],
) -> tuple[str, bool]:
    raw = _extract_raw_commerce_surface(
        payload_surface=payload_surface,
        request_metadata=request_metadata,
    )
    return normalize_commerce_surface(raw), bool(raw)


def _coerce_product_payload_dict(product: Any) -> Dict[str, Any]:
    if isinstance(product, StandardProduct):
        return product.model_dump()
    if hasattr(product, "model_dump"):
        try:
            dumped = product.model_dump()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    if isinstance(product, dict):
        return dict(product)
    try:
        return dict(product)
    except Exception:
        return {}


def _coerce_variant_payload_dict(variant: Any) -> Dict[str, Any]:
    if isinstance(variant, dict):
        return dict(variant)
    if hasattr(variant, "model_dump"):
        try:
            dumped = variant.model_dump()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    try:
        return dict(variant)
    except Exception:
        return {}


def _variant_ref_from_payload(variant: Dict[str, Any]) -> Optional[str]:
    return (
        str(
            variant.get("variant_id")
            or variant.get("id")
            or variant.get("sku")
            or variant.get("sku_id")
            or ""
        ).strip()
        or None
    )


def _variant_sku_from_payload(variant: Dict[str, Any]) -> Optional[str]:
    return str(variant.get("sku") or variant.get("sku_id") or "").strip() or None


def _product_payment_capabilities(product_payload: Dict[str, Any]) -> Dict[str, Any]:
    direct = product_payload.get("payment_capabilities")
    if isinstance(direct, dict):
        return dict(direct)
    platform_metadata = product_payload.get("platform_metadata")
    if isinstance(platform_metadata, dict):
        nested = platform_metadata.get("payment_capabilities")
        if isinstance(nested, dict):
            return dict(nested)
    return {}


def _product_supports_commerce_surface(
    product_payload: Dict[str, Any],
    commerce_surface: str,
) -> bool:
    if not _is_dict_sellable(product_payload):
        return False
    if commerce_surface == COMMERCE_SURFACE_AGENT_API:
        return True

    payment_capabilities = _product_payment_capabilities(product_payload)
    if payment_capabilities:
        return payment_capabilities_support_surface(payment_capabilities, commerce_surface)

    return product_payload.get("orderable") is not False


def _build_internal_offer_summary(
    *,
    merchant_id: str,
    platform: str,
    product_payload: Dict[str, Any],
    variant_payload: Dict[str, Any],
    confidence: float,
    canonical_ref: Optional[str],
    canonical_group_id: Optional[str],
) -> Dict[str, Any]:
    product_id = str(
        product_payload.get("id")
        or product_payload.get("product_id")
        or ""
    ).strip()
    variant_id = _variant_ref_from_payload(variant_payload)
    price_amount = _coerce_float(
        variant_payload.get("price")
        if variant_payload.get("price") is not None
        else product_payload.get("price")
    ) or 0.0
    currency = str(
        variant_payload.get("currency")
        or product_payload.get("currency")
        or product_payload.get("currency_code")
        or "USD"
    ).upper()
    original_price = _coerce_float(
        variant_payload.get("compare_at_price")
        or product_payload.get("compare_at_price")
    )
    # THE GATE'S VERDICT, not a second opinion. This flag used to read `inventory_quantity`
    # alone, while the eligibility gate that picks the variant reads `available` first — so an
    # untracked / keep-selling variant (`available: true`, quantity 0) shipped as a buy-here
    # offer printed `in_stock: false`, and ranking had to exempt every internal offer to avoid
    # demoting it. Reading the gate's own function makes the two agree by construction; with no
    # variant to ship, it reads the product the way the gate does for a product with none.
    #
    # StandardProductVariant retains `available`, including the sellability that the Shopify
    # adapter derives from inventory tracking and continue-selling policy. Legacy cache rows
    # lacking that field still fall back to quantity until refreshed.
    in_stock = standard_variant_in_stock(
        variant_payload if variant_payload else product_as_standard_variant(product_payload)
    )

    seller = (
        str(
            product_payload.get("merchant_name")
            or product_payload.get("store_name")
            or merchant_id
        ).strip()
        or merchant_id
    )
    offer_id = f"of:internal_checkout:{merchant_id}:{product_id}:{variant_id or '∅'}"
    return {
        "offer_id": offer_id,
        # BOTH SPELLINGS. `offerToSignal` in the gateway
        # (PIVOTA-Agent src/agentSignals/offerToSignal.js:90-97) reads TOP-LEVEL `merchant_id` /
        # `merchant_name` and projects neither `seller` nor `internal_checkout_items`. This lane
        # emitted the merchant only as `seller` and inside `internal_checkout_items[0]`, so its
        # offers reached an agent as `merchant_id: null` — a row in a cross-merchant list with no
        # seller to name and no way to attribute it. The catalog_offers arm already emits both
        # (see its SHAPE note); this is the "separate change" that note defers to.
        "merchant_id": merchant_id or None,
        "merchant_name": seller or None,
        "seller": seller,
        "price": price_amount,
        "currency": currency,
        **({"original_price": original_price} if original_price is not None else {}),
        "in_stock": bool(in_stock),
        "purchase_route": "internal_checkout",
        "affiliate_url": None,
        "internal_checkout_items": [
            {
                "merchant_id": merchant_id,
                "product_id": product_id,
                **({"variant_id": variant_id} if variant_id else {}),
                "quantity": 1,
            }
        ],
        "confidence": confidence,
        "source": {
            "type": "internal_product",
            "merchant_id": merchant_id,
            "platform": platform,
            "product_id": product_id,
            "variant_id": variant_id,
            "canonical_ref": canonical_ref,
            "product_group_id": canonical_group_id,
            "title": str(product_payload.get("title") or "").strip() or None,
            "brand": str(
                product_payload.get("brand")
                or product_payload.get("vendor")
                or product_payload.get("merchant_name")
                or product_payload.get("store_name")
                or ""
            ).strip()
            or None,
        },
    }


def _build_shop_top_offer_summary(
    *,
    merchant_id: str,
    product_payload: Dict[str, Any],
    variant_payload: Dict[str, Any],
    commerce_surface: str,
) -> Dict[str, Any]:
    product_id = str(product_payload.get("product_id") or product_payload.get("id") or "").strip()
    variant_id = _variant_ref_from_payload(variant_payload)
    sku = _variant_sku_from_payload(variant_payload)
    price_amount = _coerce_float(
        variant_payload.get("price")
        if variant_payload.get("price") is not None
        else product_payload.get("price")
    ) or 0.0
    currency = str(
        variant_payload.get("currency")
        or product_payload.get("currency")
        or "USD"
    ).upper()
    return {
        "purchase_route": "internal_checkout",
        "merchant_id": merchant_id,
        "product_id": product_id,
        **({"variant_id": variant_id} if variant_id else {}),
        **({"sku_id": sku} if sku else {}),
        "price": price_amount,
        "currency": currency,
        "commerce_surface": commerce_surface,
    }


def _attach_eligible_serving_fields(
    item: Dict[str, Any],
    product: Any,
    *,
    commerce_surface: str,
) -> Optional[Dict[str, Any]]:
    product_payload = _coerce_product_payload_dict(product)
    merchant_id = str(item.get("merchant_id") or product_payload.get("merchant_id") or "").strip()
    if not merchant_id:
        return None
    if not _product_supports_commerce_surface(product_payload, commerce_surface):
        return None
    first_eligible = pick_first_eligible_variant_from_standard_product(product_payload)
    if not first_eligible:
        return None
    variant_payload = _coerce_variant_payload_dict(first_eligible.get("variant") or {})
    variant_id = _variant_ref_from_payload(variant_payload)
    sku_id = _variant_sku_from_payload(variant_payload)
    attached = dict(item)
    attached["commerce_surface"] = commerce_surface
    attached["top_offer_summary"] = _build_shop_top_offer_summary(
        merchant_id=merchant_id,
        product_payload=product_payload,
        variant_payload=variant_payload,
        commerce_surface=commerce_surface,
    )
    attached["exact_resolution_identifiers"] = {
        "merchant_id": merchant_id,
        "product_id": str(item.get("product_id") or product_payload.get("product_id") or product_payload.get("id") or "").strip(),
        **({"variant_id": variant_id} if variant_id else {}),
        **({"sku_id": sku_id} if sku_id else {}),
    }
    return attached


def _attach_eligible_serving_fields_to_items(
    items: List[Dict[str, Any]],
    *,
    commerce_surface: str,
) -> List[Dict[str, Any]]:
    attached_items: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        attached = _attach_eligible_serving_fields(
            item,
            item,
            commerce_surface=commerce_surface,
        )
        if attached is not None:
            attached_items.append(attached)
    return attached_items


# "THIS SELLER CANNOT SELL IT" is spelled once: OFFER_UNAVAILABLE_AVAILABILITIES, in
# services/offer_buyability.py (moved from here so agent_pdp_view's offer order binds the same set
# without a service importing a router; why unknown ranks WITH in stock is documented there). The
# catalog arm's SQL ORDER BY binds it, the `in_stock` flag that arm emits is derived from it, and
# `_rank_offers_merit_first` reads that flag — so the order an offer ships in can never contradict
# the stock claim printed on it.


def _offer_is_known_unavailable(offer: Dict[str, Any]) -> bool:
    """True only on an explicit statement that this seller cannot sell it now.

    Reads the `in_stock` flag, which every lane emits when it knows (the catalog arm derives it
    from OFFER_UNAVAILABLE_AVAILABILITIES; the seed lane omits it and ships `availability:
    "unknown"` when the seed's own claim is unknown, which ranks WITH in stock). There is no
    separate `availability` check here on purpose: no lane ships an unavailable `availability`
    beside a True flag, so one would be dead code.

    INTERNAL (buy-here) OFFERS ARE READ THE SAME WAY. They used to be exempt because their flag
    read `inventory_quantity` alone and so called an untracked / keep-selling variant
    (`available: true`, quantity 0) sold out; demoting on that cut a buyable exact match at
    limit=1. The flag now IS the eligibility gate's stock verdict
    (`standard_variant_in_stock`, see `_build_internal_offer_summary`), so False means what it
    says. What the exemption cost, and why it had to go: in RELAXED mode (no commerce_surface)
    the handler falls back to `variants[0]` when no variant passes the gate, so a genuinely sold
    out buy-here offer shipped and, exempt, won an equal-fit tie over an in-stock referral.

    Legacy Shopify cache rows without per-variant `available` still use quantity until refreshed.
    The 2026-09-18 census found three possible keep-selling rows, all expired; none of the 24
    live rows had that shape.
    """
    return offer.get("in_stock") is False


def _rank_offers_merit_first(offers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Rank offers MERIT-FIRST, never by in-agent integration status (T2-4, decision #3).

    Index neutrality is a core differentiator: an external (referred, ``orderable:false``)
    offer must not be demoted purely for being un-integrated. Internal (buy-here) and
    external (referral) offers compete on the same relevance/quality signal — the per-offer
    match ``confidence``. Checkout transport is not a ranking signal: external merchants can
    complete through their own checkout and the constrained card rail.

    The two tiers score match ``confidence`` on non-comparable scales (internal exact = 0.95
    at ``_build_internal_offer_summary``; external exact = 1.0 in ``_append_external_...``), so
    a RAW-confidence sort would let a 0.05 scale artifact permanently outrank an exact
    buy-here offer with an exact referral — inverting the demotion instead of neutralising it.
    We therefore bucket confidence into shared FIT TIERS (exact / product / loose) so both
    scales' exact matches land in the same tier; only then does transactability break the tie.
    Raw confidence is a final deterministic tiebreak within a tier. We do NOT mutate the source
    confidence values (other code reads them) — the bucketing is local to the sort key.

    STOCK, inside the fit tier. An offer that says it cannot be sold (see
    ``_offer_is_known_unavailable``) ranks after every offer of the same fit that can — measured
    2026-09-18, ``get_offers`` on the Purito Oat-in Calming Gel Cream led with eyurs.com at $13,
    out of stock, over sokoglam.com at $19.50, in stock. It is INSIDE the fit tier, not above it,
    on purpose: a product-grain "in stock" says some variant is on the shelf, not the one that
    matched exactly, so it must not jump an exact match. It applies to buy-here offers too:
    their flag is the eligibility gate's own verdict (see ``_offer_is_known_unavailable``), so
    a sold-out buy-here offer no longer wins a tie on transactability alone.

    Sort key (all ascending): (fit_tier_rank, unavailable, transactability_rank, -confidence).
    The sort is stable, so equal-key offers keep prior order — a pure-internal set (same-product
    offers share a confidence) is ordered byte-identically to the old ``internal + external``
    list, and the catalog arm's in-stock-then-price SQL order survives into the response.
    """

    def _merit(offer: Dict[str, Any]) -> float:
        try:
            return float(offer.get("confidence") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _fit_tier_rank(confidence: float) -> int:
        # Shared tiers across both scales: internal 0.95/0.8/0.7 and external 1.0/0.8/0.6.
        # exact (internal 0.95 AND external 1.0) collapse to one tier so the tiebreaker fires.
        if confidence >= 0.95:
            return 0  # exact match
        if confidence >= 0.8:
            return 1  # product-level match
        return 2  # loose match

    def _key(offer: Dict[str, Any]) -> Tuple[int, int, float]:
        confidence = _merit(offer)
        return (
            _fit_tier_rank(confidence),
            1 if _offer_is_known_unavailable(offer) else 0,
            -confidence,
        )

    return sorted(offers, key=_key)


# THE `resolution_mode` VOCABULARY -- offers.resolve's public answer to "what did you
# actually give me?". Emitted in three places on the success envelope (top level, `mapping`,
# and `metadata`) and, until this type existed, constrained by nothing at all: no enum, no
# Literal, no response_model, no OpenAPI schema, no doc. Third-party agents may already parse
# it and we cannot grep them, so the four values below are a CONTRACT -- extend it additively,
# never repurpose an existing value.
#
#   exact_match              An internal offer ships and no shipped offer had to swap away
#                            from a requested variant it carried. NOTE the honest limit: when
#                            the requested sku_id is not present on the matched product at all,
#                            no variant was identified to compare against, so a product-level
#                            match reports this value too. That predates this vocabulary; it is
#                            written down rather than quietly implied.
#   same_product_substitution An internal offer ships for the right PRODUCT but a different
#                            variant than requested; `substitution_reason_codes` says why.
#   external_only            Offers ship, but all of them are referred (affiliate_outbound);
#                            nothing internal survived, so `resolved_target` stays None.
#   not_servable             Nothing ships. Also the pre-resolution initializer -- the handler
#                            must never claim a match before one is established.
#
# The response envelope returns a raw dict rather than a response_model, so this annotates
# the variable instead. Be honest about what that buys: this repo runs NO static type checker
# in CI (no mypy/pyright anywhere in .github/workflows, requirements*.txt, or any config), so
# the annotation documents the vocabulary and helps a local language server -- it does not
# gate anything. The gate is a test:
# tests/test_offers_resolve.py::test_every_resolution_mode_assignment_is_in_the_vocabulary
# AST-walks this handler and fails on any value not listed here.
ResolutionMode = Literal[
    "exact_match",
    "same_product_substitution",
    "external_only",
    "not_servable",
]

RESOLUTION_MODES: frozenset[str] = frozenset(get_args(ResolutionMode))


async def _issue_served_clicks(
    issued: List[IssuedClick],
    offers: List[Dict[str, Any]],
    caller_api_key: Optional[str],
    caller_assertion: Optional[str] = None,
) -> None:
    """Record the issued clicks whose link is in `offers`, with the caller's agent. Never raises."""
    if not issued or not offers:
        return
    served_links: set = set()
    served_ids: set = set()
    for o in offers:
        if not isinstance(o, dict):
            continue
        if o.get("affiliate_url"):
            served_links.add(str(o["affiliate_url"]))
        # The seed lane publishes its click id under execution_spec.tracking.
        for holder in (o, o.get("execution_spec")):
            tracking = holder.get("tracking") if isinstance(holder, dict) else None
            if isinstance(tracking, dict) and tracking.get("click_id"):
                served_ids.add(str(tracking["click_id"]))
    served = [c for c in issued if (c.link and c.link in served_links) or c.click_id in served_ids]
    if not served:
        return
    try:
        issuing = await resolve_issuing_context_for_request(
            caller_api_key, caller_assertion, op="offers.resolve"
        )
        # `context` holds analytics about the caller (the OAuth platform label), never credit: only
        # agent_id credits. Merged under the click's own context keys, which it never overrides.
        await issue_clicks([
            replace(click, agent_id=issuing.agent_id,
                    context={**issuing.context, **(click.context or {})} if issuing.context else click.context)
            for click in served
        ])
    except Exception as e:  # noqa: BLE001 -- FAIL OPEN, see the call site
        logger.warning(
            "offers.resolve.issue_clicks_failed count=%s error_type=%s", len(served), type(e).__name__,
        )


async def _handle_offers_resolve_entry(
    payload: OffersResolvePayload,
    request_metadata: Optional[Dict[str, Any]],
    background_tasks: BackgroundTasks,
    caller_api_key: Optional[str] = None,
    caller_assertion: Optional[str] = None,
) -> Dict[str, Any]:
    """offers.resolve as the invoke route answers it: `_handle_offers_resolve`, and, under
    OFFERS_RESOLVE_PARTNER_INPUT=on (read per call), a partner's other ways of naming the product (P5,
    services/offers_partner_input).

    OFF, and ON for a request that carries no partner field (gtin, product_url / productUrl,
    product.brand / title / variant_title): exactly `_handle_offers_resolve(payload, ...)`, the same
    arguments and the same answer, so turning the switch on changes no existing caller's answer.
    ON, for a request that carries one:
      - a product_id / sku_id always wins: the partner inputs are not read (not even validated), and the
        answer gains `subject_resolution: {by: product_id, status: resolved}`;
      - otherwise a bad market is refused first, as today; then a malformed gtin / product_url / product
        is refused by name before anything is looked up;
      - a gtin or product_url that names ONE stored product (or several that are one resolved group,
        answered by its keeper, while group-siblings serving is on) is answered exactly as if its
        product id -- and, for a GTIN on one SKU, that variant as sku_id -- had been sent, plus
        `subject_resolution`; otherwise `ambiguous`, `unresolved` or, when the lookup failed,
        `unavailable` (retriable): no offers, and the caller's own inputs echoed back as
        `partner_anchor`. A `product` description is never resolved by text (always `unresolved`).
    A named refusal never carries `subject_resolution`."""
    async def _core(p: OffersResolvePayload) -> Dict[str, Any]:
        return await _handle_offers_resolve(
            p, request_metadata, background_tasks,
            caller_api_key=caller_api_key, caller_assertion=caller_assertion,
        )

    if not offers_partner_input.partner_input_enabled():
        return await _core(payload)
    partner_fields = offers_partner_input.product_fields_of(payload.product)
    if not offers_partner_input.carries_partner_input(
        gtin=payload.gtin, product_url=payload.product_url, product=partner_fields,
        product_url_conflict=payload.product_url_conflict,
    ):
        return await _core(payload)
    if offers_partner_input.named_product(payload.product):
        # The id wins; it is "resolved" only when it actually serves an offer.
        answered = await _core(payload)
        served = isinstance(answered, dict) and bool(answered.get("offers"))
        return offers_partner_input.with_subject_resolution(
            answered, by="product_id", status="resolved" if served else "unresolved"
        )
    market_refusal = _offers_resolve_market_refusal(payload.market)
    if market_refusal is not None:
        return market_refusal
    try:
        partner = offers_partner_input.read_partner_input(
            gtin=payload.gtin,
            product_url=payload.product_url,
            product=partner_fields,
            product_url_conflict=payload.product_url_conflict,
        )
    except offers_partner_input.PartnerInputRefused as refused:
        return refused.response()
    merchant_scope = _resolve_offers_merchant_scope(payload=payload, request_metadata=request_metadata)
    from db.database import database as _database

    # Test/demo merchants are never matched (the serving-side predicate; fail-soft to the static set).
    # Read before the bounded transaction: a failed read there would abort it.
    excluded = await get_excluded_merchant_ids(_database) if partner.by in ("gtin", "product_url") else set()
    outcome = await offers_partner_input.resolve_subject(
        _database, partner, merchant_scope=merchant_scope, excluded_merchants=excluded,
        group_keeper=_partner_input_group_keeper if _group_seed_siblings_mode() == "on" else None,
        # An unmirrored seed counts only when the seed lane would serve it in this market's currency.
        market=_normalized_offers_resolve_market(payload.market),
    )
    if outcome.status == "resolved" and outcome.product_id:
        update: Dict[str, Any] = {"product_id": outcome.product_id}
        if outcome.sku_id:
            update["sku_id"] = outcome.sku_id
        resolved = payload.model_copy(update={"product": payload.product.model_copy(update=update)})
        return offers_partner_input.with_subject_resolution(await _core(resolved), by=partner.by, status="resolved")
    return offers_partner_input.not_resolved_response(
        partner, outcome.status, merchant_scope=merchant_scope, why=outcome.reason,
    )


async def _partner_input_group_keeper(db: Any, product_keys: List[str]) -> Optional[str]:
    """P5: the keeper listing of the ONE resolved group that EVERY one of `product_keys` (the listings a
    partner's gtin / product_url matched) is a member of, or None.

    The group is the cross-merchant matching M2 group, read by the same two statements the sibling lane
    and the catalog arm use (`_read_resolved_members`): applied identity_resolution_proposals with a
    valid matcher verdict, each matched listing itself joined (`is_anchor`). Never content_key equality:
    a listing that only shares the key is not resolved. One content_key, and one keeper named by its
    verdicts, among the resolved members; anything else is None (the answer stays ambiguous). Evidence
    that could not be read (`proposals_unread`) is no judgement: GroupReadUnavailable (the answer is
    `unavailable`, retriable). `db` is the partner lookup's budgeted database: its deadline is this
    read's too."""
    keys = sorted({str(k).strip() for k in product_keys if str(k or "").strip()})
    if len(keys) < 2 or len(keys) > 16:
        return None
    deadline = getattr(db, "deadline", None) or time.perf_counter() + OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS
    read = await _read_resolved_members(db, aliases=keys, deadline=deadline)
    if read.get("proposals_unread"):
        raise offers_partner_input.GroupReadUnavailable("identity_resolution_proposals unread")
    resolved = read.get("resolved") or []
    resolved_keys = {str(m.get("product_key") or "") for m in resolved}
    content_keys = {str(m.get("content_key") or "") for m in resolved}
    if not set(keys) <= resolved_keys or len(content_keys) != 1:
        return None
    keepers = (read.get("keepers") or {}).get(next(iter(content_keys)), set())
    if len(keepers) != 1:
        return None
    keeper = next(iter(keepers))
    return keeper if keeper in resolved_keys else None


async def _handle_offers_resolve(
    payload: OffersResolvePayload,
    request_metadata: Optional[Dict[str, Any]],
    background_tasks: BackgroundTasks,
    # ADR-025 D1: the API key the CALLER authenticated with (the gateway forwards the agent's own
    # key). Resolved to an agent only when a click is actually issued; never read from the body.
    caller_api_key: Optional[str] = None,
    # ...and, when that key is the gateway's own (the MCP door), the agent the gateway verified,
    # signed. Trusted only from a Pivota service caller; see resolve_issuing_context_for_request.
    caller_assertion: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve purchasable offers for a given sku_id/product_id.

    Contract goal: internal checkout offers and external outbound offers are BOTH first-class
    sources on every commerce surface, ranked merit-first together (T2-4 index neutrality).
    External offers are never a "fallback" a caller's surface choice can switch off — an
    explicit commerce_surface tightens internal-offer servability (strict mode), not sourcing.
    """
    from db.database import database
    from services import exact_retailer_shades, external_seed_review_pilot

    started = time.perf_counter()

    product_id = str(payload.product.product_id or "").strip() or None
    sku_id = str(payload.product.sku_id or "").strip() or None
    # THE BUYER MARKET, read as the gateway's get_offers reads one (trimmed, upper-cased: 'us' is US) and
    # refused by name, before any read, when it is not a market this registry prices: `market_invalid` for a
    # value that is not a two-letter code ('USA', 'EU-DE', 123), `market_not_priced` for a well-formed code that
    # is not a registry pricing region (DE, ZZ; NZ, listed but not priced). Never defaulted and never answered
    # as another market. Absent, null or blank names no market (the gateway's rule, D-10's marketIsUnnamed):
    # no market, exactly as before.
    market_refusal = _offers_resolve_market_refusal(payload.market)
    if market_refusal is not None:
        return market_refusal
    market_hint = _normalized_offers_resolve_market(payload.market)
    # DECISION D-10: a market the gateway ASSUMED (US, `marketAssumed`) is the market this answer is decided for --
    # the cart gate, the currency filter and the served market all use `market_hint` -- but it was never NAMED, so
    # every `market_observed` / cart-pin decision below reads this instead: None, exactly as for no market.
    # Honoured ONLY as a literal True beside a market that normalizes to US (services/request_market): beside a
    # declared SG it is ignored, so the flag can never downgrade a market a caller named.
    _market_assumed = assumed_flag_honoured(payload.market_assumed, market_hint)
    observed_market_hint = None if _market_assumed else market_hint
    tool_hint = str(payload.tool or "").strip() or None
    limit = int(payload.limit or 10)
    attached_seed_limit = min(max(limit * 6, 40), 240)
    merchant_scope = _resolve_offers_merchant_scope(
        payload=payload,
        request_metadata=request_metadata,
    )
    exact_retailer_cohort = exact_retailer_shades.matching_cohort(product_id, sku_id, observed_market_hint, merchant_scope)
    cohort_a_exact_referrals = exact_retailer_cohort is RETAILER_COHORT_A
    commerce_surface, commerce_surface_explicit = _resolve_commerce_surface(
        payload_surface=payload.commerce_surface,
        request_metadata=request_metadata,
    )
    strict_serving_mode = bool(commerce_surface_explicit)
    product_id_aliases = _expand_ref_aliases(product_id)
    sku_id_aliases = _expand_ref_aliases(sku_id)

    def _conf(kind: str, confidence: float, reason: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return {
            "kind": kind,
            "confidence": max(0.0, min(1.0, float(confidence))),
            "reason": reason,
            **(extra or {}),
        }

    mapping_candidates: List[Dict[str, Any]] = []
    offers: List[Dict[str, Any]] = []
    source_status: List[Dict[str, Any]] = []
    seen_external_offer_ids: set[str] = set()
    # HONEST INITIALIZER. This is the value a response carries until a resolution is
    # actually ESTABLISHED, so it must not claim one. The previous initializer
    # ("not_servable" strict / "exact_match" relaxed) claimed one on the relaxed
    # surface: a relaxed request that matched nothing at all still reported
    # "we matched your product exactly" next to offers_count=0. #1907 named this
    # initializer "equally untrue" and then fixed only the external-only half.
    #
    # "not_servable" is the honest pre-resolution state on BOTH surfaces: nothing has
    # been shown to serve yet.
    #
    # BE PRECISE ABOUT WHAT THIS LINE DOES. On this branch it is a DEFENSIVE DEFAULT that no
    # response can observe: the reconciliation below covers the empty-offers and no-internal
    # cases, and the remaining case requires a shipped internal offer, whose append is
    # followed straight-line by the bookkeeping that feeds the verdict. Reverting this line
    # alone changes no emitted value -- proven by replacing it with a poison sentinel and
    # guarding the return, which no test could trip. It is kept because it is the correct
    # value for any path added later that emits before the reconciliation, and it is pinned
    # structurally rather than behaviourally by
    # tests/test_offers_resolve.py::test_every_resolution_mode_assignment_is_in_the_vocabulary.
    # It was load-bearing on main; it is not load-bearing here, and saying otherwise would be
    # the same kind of overclaim this handler is being fixed for.
    resolution_mode: ResolutionMode = "not_servable"
    requested_target: Dict[str, Any] = {
        **({"product_id": product_id} if product_id else {}),
        **({"sku_id": sku_id} if sku_id else {}),
        **({"merchant_id": merchant_scope} if merchant_scope else {}),
    }
    resolved_target: Optional[Dict[str, Any]] = None
    substitution_reason_codes: List[str] = []
    exact_target_matched = False
    surface_not_servable_reason_codes: List[str] = []
    internal_identity_payloads: List[Dict[str, Any]] = []
    # offer_id -> what that internal offer did about the caller's requested variant. Read by
    # the shipped-offer reconciliation, which is the only place the verdict is decided.
    internal_offer_context: Dict[str, Dict[str, Any]] = {}

    def _public_reason_code(raw_code: Optional[str]) -> str:
        code = str(raw_code or "").strip().lower()
        if code == "ok":
            return "OK"
        if code == "no_candidates":
            return "NO_CANDIDATES"
        if code.startswith("db_"):
            return "DB_ERROR"
        if code == "upstream_timeout":
            return "UPSTREAM_TIMEOUT"
        if code.startswith("upstream_"):
            return "UPSTREAM_ERROR"
        if code.startswith("skipped"):
            return "SKIPPED"
        return code.upper() if code else "UNKNOWN"

    def _record_source(
        *,
        source: str,
        status: str,
        reason_code: str,
        source_started: float,
        row_count: Optional[int] = None,
        error: Optional[str] = None,
        query: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        entry: Dict[str, Any] = {
            "source": source,
            "status": status,
            "reason_code": reason_code,
            "reason": _public_reason_code(reason_code),
            "ok": status == "ok",
            "latency_ms": int((time.perf_counter() - source_started) * 1000),
        }
        if row_count is not None:
            entry["row_count"] = int(row_count)
        if error:
            entry["error"] = str(error)[:500]
        if query:
            entry["query"] = query
        if extra:
            entry.update(extra)
        source_status.append(entry)

    async def _fetch_attached_seed_rows(
        *,
        merchant_id: Optional[str],
        platform: Optional[str] = None,
        product_aliases: Optional[List[str]] = None,
        variant_aliases: Optional[List[str]] = None,
    ) -> List[Any]:
        attached_merchant_id = str(merchant_id or "").strip() or None
        if not attached_merchant_id:
            return []

        pid_aliases = [str(alias or "").strip() for alias in (product_aliases or []) if str(alias or "").strip()]
        sku_aliases = [str(alias or "").strip() for alias in (variant_aliases or []) if str(alias or "").strip()]
        if not pid_aliases and not sku_aliases:
            return []

        attached_platform = str(platform or "").strip() or None
        # T1 fix (docs/IDENTITY_REFERENCE.md §4 "Trap T1"; ADR-009 §Prerequisite fix):
        # external_product_seeds.attached_product_key stores the STORAGE format
        # `prod::{merchant}::{platform}::{pid}` (make_catalog_product_key), NOT the
        # pipe transport form. The prior pipe-format match keys matched zero prod rows
        # (8,004 prod:: / 0 pipe as of 2026-07-05) — a confirmed dead path. Build match
        # keys with make_catalog_product_key + a `prod::{merchant}::%` prefix so the
        # attached-ref mainline actually matches. LIKE values are wildcard-escaped
        # because merchant ids contain `_` (see _escape_like). The 720 bare-format rows
        # are a separate ADR-009 backfill decision and are deliberately NOT matched here
        # (adding a third format would be a new crutch).
        from services.catalog_sync_service import make_catalog_product_key

        params: Dict[str, Any] = {
            "limit": attached_seed_limit,
            "attached_prefix": f"prod::{_escape_like(attached_merchant_id)}::%",
        }
        match_clauses: List[str] = []

        for idx, pid_alias in enumerate(pid_aliases[:8]):
            pid_key = f"attached_pid_{idx}"
            if attached_platform:
                params[pid_key] = make_catalog_product_key(attached_merchant_id, attached_platform, pid_alias)
                match_clauses.append(f"attached_product_key = :{pid_key}")
            else:
                # platform-unknown: prod::{merchant}::<any platform>::{pid}
                params[pid_key] = f"prod::{_escape_like(attached_merchant_id)}::%::{_escape_like(pid_alias)}"
                match_clauses.append(f"attached_product_key LIKE :{pid_key} ESCAPE '\\'")

        for idx, sku_alias in enumerate(sku_aliases[:8]):
            # attached_variant_id stores the RAW variant id (not prod::-prefixed) — the
            # T2-1/T2-2 order-side join key — so exact equality is correct here.
            sku_key = f"attached_sku_{idx}"
            params[sku_key] = sku_alias
            match_clauses.append(f"attached_variant_id = :{sku_key}")

        if not match_clauses:
            return []

        rows = await asyncio.wait_for(
            database.fetch_all(
                f"""
                SELECT *
                FROM external_product_seeds
                WHERE status = 'active'
                  AND attached_product_key IS NOT NULL
                  AND attached_product_key LIKE :attached_prefix ESCAPE '\\'
                  AND ({' OR '.join(match_clauses)})
                  {_seed_quarantine_clause()}{_seed_exclusion_clause()}
                ORDER BY updated_at DESC, created_at DESC
                LIMIT :limit
                """,
                params,
            ),
            timeout=min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0),
        )
        return list(rows or [])

    def _external_identity_terms_from_product_payloads(
        product_payloads: List[Dict[str, Any]],
    ) -> tuple[List[str], List[str]]:
        title_terms: List[str] = []
        brand_terms: List[str] = []

        def _add_unique(target: List[str], raw: Any, *, min_len: int = 3) -> None:
            value = _normalize_offer_title(str(raw or ""))
            if len(value) >= min_len and value not in target:
                target.append(value)

        for product_payload in product_payloads[:6]:
            if not isinstance(product_payload, dict):
                continue
            title = str(product_payload.get("title") or "").strip()
            normalized_title = _normalize_offer_title(title)
            _add_unique(title_terms, title, min_len=5)

            raw_brand_values = [
                product_payload.get("brand"),
                product_payload.get("vendor"),
                product_payload.get("merchant_name"),
                product_payload.get("store_name"),
            ]
            brands_before = list(brand_terms)
            for raw_brand in raw_brand_values:
                _add_unique(brand_terms, raw_brand, min_len=3)

            # Shopify merchant products often duplicate the brand in title
            # (e.g. "KraveBeauty Great Barrier Relief") while external seeds
            # may keep the canonical product title ("Great Barrier Relief").
            for brand in brands_before + brand_terms:
                if normalized_title.startswith(f"{brand} "):
                    _add_unique(title_terms, normalized_title[len(brand) + 1 :], min_len=5)

        return title_terms[:8], brand_terms[:8]

    async def _fetch_external_seed_rows_by_internal_identity(
        product_payloads: List[Dict[str, Any]],
    ) -> List[Any]:
        title_terms, brand_terms = _external_identity_terms_from_product_payloads(product_payloads)
        if not title_terms:
            return []
        # A title match is a FALLBACK: it finds a seed the buyer never held, by name. The owner
        # 2026-09-26: a fallback in another currency is a wrong result, so it serves only a seed
        # priced in the buyer's market currency -- the same rule, table and conjunct as
        # fetch_external_seed_rows (#2389). No market = US; a market with no known currency gets
        # no seed; a NULL/blank price_currency never matches.
        serving_currency = seed_serving_currency(market_hint)
        if serving_currency is None:
            return []

        params: Dict[str, Any] = {
            "limit": attached_seed_limit,
            "market": market_hint,
            "tool": tool_hint,
            "serving_currency": serving_currency,
        }
        title_clauses: List[str] = []
        for idx, term in enumerate(title_terms):
            key = f"identity_title_{idx}"
            params[key] = f"%{term}%"
            title_clauses.append(_identity_title_arm(key, term))

        brand_clause = "TRUE"
        if brand_terms:
            brand_clauses: List[str] = []
            for idx, brand in enumerate(brand_terms):
                key = f"identity_brand_{idx}"
                params[key] = f"%{brand}%"
                brand_clauses.append(
                    "("
                    f"LOWER(COALESCE(seed_data->>'brand','')) LIKE :{key}"
                    f" OR LOWER(COALESCE(seed_data->>'vendor','')) LIKE :{key}"
                    f" OR LOWER(COALESCE(domain,'')) LIKE :{key}"
                    f" OR LOWER(COALESCE(canonical_url,'')) LIKE :{key}"
                    f" OR LOWER(COALESCE(destination_url,'')) LIKE :{key}"
                    f" OR LOWER(COALESCE(title,'')) LIKE :{key}"
                    ")"
                )
            brand_clause = "(" + " OR ".join(brand_clauses) + ")"

        rows = await asyncio.wait_for(
            database.fetch_all(
                f"""
                SELECT *
                FROM external_product_seeds
                WHERE status = 'active'
                  AND (CAST(:market AS TEXT) IS NULL OR market = CAST(:market AS TEXT) OR market = '*')
                  AND (CAST(:tool AS TEXT) IS NULL OR tool = CAST(:tool AS TEXT) OR tool = '*')
                  AND {SEED_SERVING_CURRENCY_CLAUSE}
                  AND ({' OR '.join(title_clauses)})
                  {_seed_quarantine_clause()}{_seed_exclusion_clause()}
                  AND {brand_clause}
                ORDER BY
                  CASE WHEN attached_product_key IS NULL THEN 1 ELSE 0 END ASC,
                  updated_at DESC,
                  created_at DESC
                LIMIT :limit
                """,
                params,
            ),
            timeout=min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0),
        )
        return list(rows or [])

    async def _prefetch_canonical_internal_context() -> Optional[Dict[str, Any]]:
        if merchant_scope or (not product_id_aliases and not sku_id_aliases):
            return None

        rows: List[Any] = []
        # ADR-033 P4: an excluded connected merchant's rows, dropped before the LIMIT ("" with nothing excluded).
        _sx_sql, _sx_binds = await _seller_exclusion.connected_sql(surface="offers_resolve_canonical_context")
        if product_id_aliases:
            rows = await asyncio.wait_for(
                database.fetch_all(
                    f"""
                    SELECT merchant_id, platform, platform_product_id, product_data
                    FROM products_cache
                    WHERE (expires_at IS NULL OR expires_at > NOW())
                      AND (
                        platform_product_id = ANY(:pid_aliases)
                        OR product_data->>'id' = ANY(:pid_aliases)
                        OR product_data->>'product_id' = ANY(:pid_aliases)
                      ){_sx_sql}
                    ORDER BY cached_at DESC
                    LIMIT 20
                    """,
                    {
                        "pid_aliases": product_id_aliases,
                        **_sx_binds,
                    },
                ),
                timeout=min(OFFERS_RESOLVE_INTERNAL_PID_QUERY_TIMEOUT_SECONDS, 0.5),
            )
            rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="offers_resolve_canonical_context")

        if not rows and sku_id_aliases:
            rows = await asyncio.wait_for(
                database.fetch_all(
                    f"""
                    SELECT merchant_id, platform, platform_product_id, product_data
                    FROM products_cache
                    WHERE (expires_at IS NULL OR expires_at > NOW())
                      AND EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(
                          CASE
                            WHEN jsonb_typeof(product_data::jsonb->'variants') = 'array'
                            THEN product_data::jsonb->'variants'
                            ELSE '[]'::jsonb
                          END
                        ) AS variant
                        WHERE COALESCE(
                          variant->>'variant_id',
                          variant->>'id',
                          variant->>'sku',
                          variant->>'sku_id'
                        ) = ANY(:sku_aliases)
                      ){_sx_sql}
                    ORDER BY cached_at DESC
                    LIMIT 20
                    """,
                    {
                        "sku_aliases": sku_id_aliases,
                        **_sx_binds,
                    },
                ),
                timeout=min(OFFERS_RESOLVE_INTERNAL_SKU_EXACT_QUERY_TIMEOUT_SECONDS, 0.5),
            )
            rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="offers_resolve_canonical_context")

        first_row = _row_to_dict(rows[0]) if rows else {}
        merchant_id = str(first_row.get("merchant_id") or "").strip() or None
        platform = str(first_row.get("platform") or "").strip() or None
        product_data = first_row.get("product_data")
        if isinstance(product_data, str):
            try:
                product_data = json.loads(product_data)
            except Exception:
                product_data = None
        if not isinstance(product_data, dict):
            product_data = {}
        canonical_product_id = (
            str(
                product_data.get("id")
                or product_data.get("product_id")
                or first_row.get("platform_product_id")
                or ""
            ).strip()
            or None
        )
        if not merchant_id or not canonical_product_id:
            return None

        variant_aliases: List[str] = []
        variants = product_data.get("variants") if isinstance(product_data.get("variants"), list) else []
        for variant in variants[:12]:
            if not isinstance(variant, dict):
                continue
            variant_id = str(
                variant.get("variant_id")
                or variant.get("id")
                or variant.get("sku")
                or variant.get("sku_id")
                or ""
            ).strip()
            if variant_id and variant_id not in variant_aliases:
                variant_aliases.append(variant_id)

        return {
            "merchant_id": merchant_id,
            "platform": platform,
            "product_id": canonical_product_id,
            "variant_aliases": variant_aliases,
        }

    # ONE budget and ONE memo for the WHOLE request. Both were first written inside the
    # per-seed-row loop, which defeated them: the budget reset on every row (6 rows under a
    # cap of 2 ran 6 preflights; 240 rows x 8 is 1,920 asks), and nothing deduplicated the
    # question. `_append_external_offers_from_seed_rows` is a closure over this scope, so all
    # three of its call sites share these without threading a parameter.
    #
    # The memo matters as much as the cap. It was introduced when the gate's id came from
    # `sole_stamped_variant_id(seed_data)`, a property of the ROW, while the gate sat inside
    # `for v in matched_variants` — so every candidate in a row asked the merchant the IDENTICAL
    # question. One row with 12 variants burned 8 asks on duplicates, published candidates 9-12
    # unverified under enforce, and multiplied that row's contribution to the shadow denominator
    # eightfold.
    #
    # #2151 CHANGED WHAT IT DEDUPS, and the difference is worth stating rather than leaving the
    # old sentence to rot. The gate now keys on the resolved hand-over id, which VARIES PER
    # VARIANT on the exact-match path (8.5% of seeds) — so a row with two named variants is two
    # genuinely different questions and correctly costs two asks where it used to cost one. What
    # the memo still collapses is the sole-candidate and seed-stamp cases, where the id remains a
    # property of the row, plus any repeat across rows resolving to the same product. Keyed on
    # the question actually asked, (pdp_url, variant).
    _preflight_budget = _PreflightBudget()
    _preflight_memo: Dict[Tuple[str, str], bool] = {}
    # READ at the end of the request by `_emit_preflight_coverage`. A first version only
    # INCREMENTED these — five writes, zero reads, discarded at function exit — while a comment
    # claimed they gave the rate a denominator. They did not, and a counter nobody reads is
    # indistinguishable from one that is always zero.
    _preflight_stats: Dict[str, int] = {"candidates": 0, "gated": 0, "cart_prefilled": 0,
                                        "asked": 0, "memo_hits": 0, "skipped_by_budget": 0,
                                        "degraded_to_referral": 0}
    # Carts withheld because the offer's OWN stock claim is out of stock. Its own counter, not a
    # `_preflight_stats` key: the preflight coverage fields are computed from that dict.
    _stock_stats: Dict[str, int] = {"declined": 0}
    # Named-variant carts withheld as another variant's (`_cart_is_the_named_offer`). Same reason
    # for its own dict.
    _variant_stats: Dict[str, int] = {"declined": 0}
    # ONE resolver for the WHOLE request, for the same reason the budget and the memo are one:
    # `_append_external_offers_from_seed_rows` is called from three sites, and a resolver built
    # per call would re-ask for product keys the previous call already loaded. It holds only a
    # memo and counters; every lookup failure inside it answers "no id", never a wrong one.
    _handover_resolver = HandoverVariantResolver()
    # ONE purchasability gate for the WHOLE request, for the same reason: its memo is per host,
    # and its dial is read once. Keyed on the REQUEST's market (`market_hint`), never a row's —
    # the same provenance `market_observed` below is decided by.
    _cart_purchasability = _CartPurchasabilityGate(market_hint)
    # THE BUYER'S CURRENCY, at the source as well as before the final cut (see
    # `_offers_in_buyer_currency`): the seed lane stops at `limit`, so a foreign-currency seed
    # offer that is only filtered afterwards has already taken a slot from one in the buyer's
    # currency -- and has had a link minted for it. None when no market is declared.
    _buyer_currency = _declared_buyer_currency(market_hint)
    _buyer_currency_dropped: Dict[str, int] = {}
    _live_verification_opt_in = bool(getattr(payload, "include_live_verification_offers", False))
    # The gateway's signed live reads (services/offer_live_verification), verified ONCE per request.
    # Inert without the opt-in, and without OFFER_LIVE_VERIFICATION_SECRET (every token `no_secret`).
    _live_assertions = offer_live_verification.LiveVerificationLedger.from_tokens(
        getattr(payload, "live_verifications", None) or [],
        opt_in=_live_verification_opt_in,
        now=time.time(),
        secrets=offer_live_verification.live_verification_secrets() if _live_verification_opt_in else (),
    )
    # A DRY RUN is only a live-verification second pass's: honoured only alongside tokens, so a
    # public caller cannot use the flag to suppress its own ADR-025 issuance.
    _live_dry_run = bool(getattr(payload, "live_verifications_dry_run", False)) and bool(_live_assertions.entries)
    # Our own eval traffic (services/synthetic_call.py): answers identically, like a dry run, but issues
    # no clicks, writes no preflight row and spends no preflight egress.
    _synthetic = is_synthetic_call()
    # Every seed row any lane has already put through the gates below, so the group-sibling lane
    # (OFFERS_RESOLVE_GROUP_SEED_SIBLINGS) never gates one twice. Written, never read, when off.
    _considered_seed_ids: set[str] = set()
    # One open-recovery-task read per MERCHANT per request, not per seed row: it decorates the link
    # only, and a group's seeds repeat merchants.
    _recovery_tasks_memo: Dict[str, List[Dict[str, Any]]] = {}
    _sibling_lane: Dict[str, Any] = {"deadline_hit": False, "no_named_variant": 0}

    async def _append_external_offers_from_seed_rows(
        seed_rows: List[Any], *, sibling: bool = False, deadline: Optional[float] = None,
    ) -> None:
        seed_rows = [r for r in seed_rows if not exact_retailer_shades.is_pilot_retailer_seed(
            _row_to_dict(r), exact_retailer_cohort,
        )]
        # ADR-033 P4: a person's exclusion, per row, before the referral gate below and before any lane cut.
        # Covers every lane that hands rows here (attached ref, identity retry, sig map, fuzzy ref, siblings),
        # including rows that came by a statement without the mark. The same list, untouched, with SELLER_EXCLUSION off.
        seed_rows = await _seller_exclusion.drop_excluded_seed_rows(
            seed_rows, surface="offers_resolve", as_dict=_row_to_dict,
        )
        # ONE statement for every product key this batch is about to hand over, BEFORE the
        # loop. Inside the loop it would be a query per card, which is the shape the
        # `list_open_recovery_tasks` note below already had to be corrected for.
        await _handover_resolver.prime(
            _handover_product_key(_row_to_dict(r), _ensure_seed_data_obj(_row_to_dict(r).get("seed_data")))
            for r in seed_rows
        )
        for row in seed_rows:
            if deadline is not None and time.perf_counter() >= deadline:
                _sibling_lane["deadline_hit"] = True
                return
            row_dict = _row_to_dict(row)
            _considered_seed_ids.add(str(row_dict.get("id") or "").strip())
            blocked, gate_status = await should_block_external_referral_runtime(
                row_dict,
                matched_via="agent_shop_gateway",
            )
            if blocked:
                _live_assertions.note(
                    str(row_dict.get("id") or "").strip(), offer_live_verification.OFFER_BLOCKED
                )
                mapping_candidates.append(
                    _conf(
                        "external_seed",
                        0.0,
                        "filtered_external_seed",
                        {
                            "seed_id": row_dict.get("id"),
                            "blockers": list(gate_status.blocker_anomaly_types),
                        },
                    )
                )
                continue
            live_verification_reasons = external_referral_live_verification_reasons(gate_status)
            # An OPTED-IN caller re-reads the offer live before serving it, so a seed gated only for
            # freshness is returned to it flagged -- no cart, no stock claim, its stored price
            # marked stale -- instead of dropped. ~45% of active US seeds fail a 7-day clock
            # (census 2026-10-15); a multi-variant seed can never pass `stale_snapshot` from a page
            # read, which lists one offer. Every other caller, and every other reason, unchanged.
            requires_live_verification: Optional[List[str]] = None
            if (
                live_verification_reasons
                and _live_verification_opt_in
                and set(live_verification_reasons) <= _FRESHNESS_ONLY_LIVE_VERIFICATION_REASONS
            ):
                requires_live_verification = list(live_verification_reasons)
            elif live_verification_reasons:
                # Never unlocked: a market, currency or variant gate is not a freshness question.
                _live_assertions.note(
                    str(row_dict.get("id") or "").strip(), offer_live_verification.NOT_FRESHNESS_ONLY
                )
                # Recall can return a referral-only card, but offer resolution
                # cannot synthesize commerce facts before a live merchant check.
                mapping_candidates.append(
                    _conf(
                        "external_seed",
                        0.0,
                        "external_seed_requires_live_verification",
                        {
                            "seed_id": row_dict.get("id"),
                            "blockers": live_verification_reasons,
                        },
                    )
                )
                continue
            else:
                # A fresh seed already gets its cart; an assertion has nothing to unlock.
                _live_assertions.note(
                    str(row_dict.get("id") or "").strip(), offer_live_verification.OFFER_NOT_FLAGGED
                )
            seed_data = _ensure_seed_data_obj(row_dict.get("seed_data"))
            variants = _seed_variants(seed_data)
            scoped_listing = external_seed_review_pilot.SCOPED_LISTING
            scoped_listing_seed = row_dict.get("destination_url") == scoped_listing.url
            if scoped_listing_seed and not (
                str(observed_market_hint or "").upper() == row_dict.get("market") == "US"
                and row_dict.get("seller_ref") == scoped_listing.seller_ref
                and row_dict.get("external_product_id") == external_seed_review_pilot.SCOPED_EXTERNAL_PRODUCT_ID
                and str(seed_data.get("product_id") or "") == str(scoped_listing.native_product_id)
                and canonical_variant_id(sku_id) == scoped_listing.variants[0][0]
            ):
                continue

            matched_variants: List[Dict[str, Any]] = []
            if sku_id:
                for v in variants:
                    vid = _seed_offer_variant_id(v)
                    if vid and vid == sku_id:
                        matched_variants.append(v)
                if not matched_variants:
                    # THE SAME VARIANT, SPELLED DIFFERENTLY. Most stored entries carry the JSON-LD
                    # offer @id (`/products/x?variant=N#offer`) as their id, and a caller names the
                    # variant by N (or as a gid) -- a string match missed it, so a correct offer came
                    # back `variant_match: fallback` and the gateway's exact-only filter dropped it.
                    # Canonically, through the one shared reader -- and, as #2627's rule for the
                    # attached id, only while the entries naming it agree on its price: two entries
                    # naming one variant at $19 and $29 cannot say which price the caller gets
                    # (PR controller, review of #2628). Agreeing duplicates are ONE variant.
                    answering = [v for v in variants if isinstance(v, dict) and stored_entry_answers_to(v, sku_id)]
                    if answering and namers_agree_on_price(variants, sku_id):
                        matched_variants = answering[:1]
                if sibling and not matched_variants:
                    # A SIBLING LISTING THAT DOES NOT STORE THE NAMED VARIANT ships nothing. Its
                    # fallback would be the listing at its row price under the caller's sku_id --
                    # another listing's id on a price for a variant nobody showed it sells.
                    _sibling_lane["no_named_variant"] += 1
                    continue

            destination_url = row_dict.get("destination_url") or seed_data.get("destination_url") or ""
            canonical_url = row_dict.get("canonical_url") or seed_data.get("canonical_url") or destination_url
            if not isinstance(destination_url, str) or not destination_url.startswith(("http://", "https://")):
                continue

            seed_id = str(row_dict.get("id") or "").strip() or None
            if not seed_id:
                continue

            used_market = str(row_dict.get("market") or market_hint or "US")
            used_tool = str(row_dict.get("tool") or tool_hint or "*")

            # The seed's own stock claim, ONCE per seed: the rule the search builders serve
            # (services/external_seed_stock), so a seed cannot be sold out on the card and in
            # stock on its offer. This path used to read the variant's `availability` FIRST —
            # the stale side: the nightly refresh rewrites the `availability` column from the
            # page but replaces stored variants only under its overwrite predicates, so a
            # sold-out seed with a variant still "in_stock" from ingest shipped an in-stock
            # offer. It also read anything outside three spellings ("unknown", "Out of stock",
            # schema.org URLs) as in stock.
            _seed_stock = seed_stock(row_dict, seed_data)

            # ONE OFFER PER SELLER LISTING when the caller names no variant. This op compares
            # SELLERS; a listing's shades and sizes are one seller's options, not competing
            # offers. It used to fan out `variants[:min(12, limit)]`, so a single-seller blush
            # came back as five "offers" -- five shades of rarebeauty.com -- and the gateway's
            # `best_offer` was whichever shade happened to be first (live 2026-10-14). The one
            # offer carries the seed's own variant (`_representative_seed_variant`) for its cart
            # link, and every variant as `variants` so the agent can see the options and name one
            # (`product.sku_id`) for its link. A named variant still gets exactly that variant.
            variant_options: Optional[List[Dict[str, Any]]] = None
            variant_count = 0
            if not sku_id:
                representative = _representative_seed_variant(variants, row_dict, seed_data, _seed_stock)
                matched_variants = [representative] if representative is not None else []
                if len(variants) > 1:
                    variant_count = sum(1 for v in variants if _seed_offer_variant_id(v))
                    variant_options = _seed_variant_options_summary(
                        variants,
                        _seed_stock,
                        fallback_currency=_observed_currency(
                            row_dict.get("price_currency"), seed_data.get("price_currency")
                        ),
                    )

            # WHAT A NAMED VARIANT GOT. `exact`: the caller's sku_id is one of this listing's stored variants,
            # so the offer IS that variant (with or without a cart). `fallback`: it is not, and the offer below
            # is the listing at its row price, selling no particular variant. The gateway keeps only `exact`
            # offers for a named variant (PIVOTA-Agent #2438); without this it could only trust a cart, and a
            # sold-out, non-Shopify or referral-only seller of the variant has none.
            variant_match = ("exact" if matched_variants else "fallback") if sku_id else None
            if not matched_variants:
                matched_variants = [{}]

            # ONCE per seed, not once per variant. This is an agent-facing
            # resolve path and matched_variants can be long; a lookup inside
            # the loop is a query per variant.
            #
            # The identity is derived HERE, from the row, rather than reusing
            # the loop's `redirect_identity`: that name is bound INSIDE the
            # loop below, so reading it here raised UnboundLocalError on the
            # first seed — swallowed by the except, so the feature silently
            # never ran — and on later seeds held the PREVIOUS seed's value,
            # stamping one merchant's key onto another's link. merchant_id and
            # shop_domain come from attached_product_key, which is per-row, so
            # deriving them without a variant is correct.
            # DELIBERATELY no `handover=` here. This derivation is read for `merchant_id` and
            # `shop_domain` only — the cart identity is derived per variant below — and asking
            # the resolver here would add one `handover_considered` per row for a decision
            # nothing publishes, which is the counter-inflation `preflight_coverage_fields`
            # had to be corrected for from the other direction.
            _seed_identity = _external_seed_redirect_identity(
                row=row_dict, seed_data=seed_data, offer_variant_id=None,
            )
            _seed_merchant_id = str(_seed_identity.get("merchant_id") or "")
            _seed_shop_domain = _seed_identity.get("shop_domain")

            # Only the DB call is guarded, and only for DB failures. A blanket
            # try around the derivation is what turned a programming error
            # into silence last time.
            _open_recovery_tasks: List[Dict[str, Any]] = []
            if _seed_merchant_id in _recovery_tasks_memo:
                _open_recovery_tasks = _recovery_tasks_memo[_seed_merchant_id]
            elif _seed_merchant_id:
                try:
                    from db.merchant_tasks import list_open_recovery_tasks

                    # Same 0.5s budget every neighbouring query on this path
                    # uses. Fail-soft catches errors, not latency — without a
                    # timeout a slow Postgres holds offer resolution for the
                    # full statement time, for a read that only decorates.
                    _open_recovery_tasks = await asyncio.wait_for(
                        list_open_recovery_tasks(merchant_id=_seed_merchant_id),
                        timeout=0.5,
                    )
                except Exception:  # noqa: BLE001
                    # Fail-soft: a link without a key is still attributable
                    # through click_id -> commerce_interactions row, so this
                    # costs a shortcut, never a sale.
                    _open_recovery_tasks = []
                _recovery_tasks_memo[_seed_merchant_id] = _open_recovery_tasks

            for v in matched_variants:
                vid = _seed_offer_variant_id(v) or (sku_id or "∅")
                offer_id = f"of:external_seed:{seed_id}:{vid}"
                # PER OFFER: a gateway live read may unlock this one offer (below), never its siblings.
                offer_requires_live_verification = requires_live_verification
                live_claims: Optional[offer_live_verification.LiveVerificationClaims] = None
                if offer_id in seen_external_offer_ids:
                    continue
                seen_external_offer_ids.add(offer_id)

                # The THIRD seed-currency chain, and the one the first cut of
                # #1634 missed: same two-source observation, on the
                # offers.resolve serving path. It fabricated "USD" and published
                # it as the external offer's currency.
                price_amount, currency = _extract_price_currency_from_variant(
                    v,
                    fallback_currency=_observed_currency(
                        row_dict.get("price_currency"), seed_data.get("price_currency")
                    ),
                )
                if price_amount is None:
                    price_amount = _coerce_float(row_dict.get("price_amount") or seed_data.get("price_amount") or 0) or 0.0
                if _buyer_currency and str(currency or "").strip().upper() != _buyer_currency:
                    _dropped_key = str(currency or "").strip().upper() or "none"
                    _buyer_currency_dropped[_dropped_key] = _buyer_currency_dropped.get(_dropped_key, 0) + 1
                    continue

                # The variant's own signal only while the fresh column does not contradict the
                # stored variants; otherwise the seed's claim. None = unknown, and an unknown
                # offer ships `availability: "unknown"` with NO `in_stock` key: a boolean would
                # be a claim nobody made (the gateway reads an absent flag as null).
                in_stock = seed_variant_stock_fields(v.get("availability"), _seed_stock).get("in_stock")

                # RESOLVED ONCE and read twice — by the identity below and by the preflight
                # gate under it. Two calls would count this hand-over twice in the coverage
                # line and, worse, could answer differently if either input drifted.
                #
                # `offer_variant_id` is the variant this candidate IS, so a product with
                # several live merchant-issued SKUs can still be named when the hand-over
                # points at exactly one of them. `choose` requires string equality against a
                # stored merchant-issued id — it will not rank candidates, and it refuses
                # outright when the name matches none of them or more than one.
                _handover = _handover_resolver.choose(
                    product_key=_handover_product_key(row_dict, seed_data),
                    product_id=row_dict.get("external_product_id"),
                    seed_data=seed_data,
                    offer_variant_id=_seed_offer_variant_id(v) or None,
                    # NARROWER on purpose — see `_seed_variant_identity_claim`. A SKU may match
                    # a candidate; it may not refuse one.
                    named_variant_id=_seed_variant_identity_claim(v),
                    # The stored entry this offer IS (by object): an id-less entry on a
                    # multi-variant seed is not "product grain" (final review of #2622). The `[{}]`
                    # fallback of an unmatched name is no stored entry: it keeps the named path,
                    # which #2628's `_cart_is_the_named_offer` already guards.
                    offer_variant=v if v else None,
                )
                redirect_identity = _external_seed_redirect_identity(
                    row=row_dict,
                    seed_data=seed_data,
                    offer_variant_id=_seed_offer_variant_id(v) or None,
                    handover=_handover,
                    # THE ENTRY ITSELF, so the attached-variant rule identifies this offer by
                    # object, not by an id string two stored variants may share or both lack.
                    offer_variant=v,
                )
                # A NAMED VARIANT'S CART IS ITS OWN, OR THERE IS NONE. Every cart source above
                # can answer for the PRODUCT -- the operator's seed-wide `attached_variant_id`,
                # a sole catalog row, a sole stamped snapshot entry -- and a name no stored entry
                # backs reaches them as the `[{}]` fallback, i.e. as a product-grain offer with
                # no id to refuse on. Adversarial review of #2622 (2026-10-14): `sku_id=...002`
                # answered `cart_url=/cart/...000:1` beside `variant_match: exact`; #2623 closed
                # the stored-sibling road, the fallback road stayed open. So, once, after all of
                # them: with a variant named, the cart id must be one of THIS offer's own ids
                # (`_named_offer_own_ids`), else the offer ships as a referral, signed so the
                # warm lane cannot rebuild a cart at click time (its rebuild names no variant).
                # The preflight below then asks about the cart we would hand over, not another
                # variant's id. No variant named: untouched.
                _variant_declined = bool(sku_id) and not _cart_is_the_named_offer(
                    redirect_identity.get("cart_variant_id"),
                    seed_data=seed_data, offer_variant=v, named_variant_id=sku_id,
                    product_key=_handover_product_key(row_dict, seed_data),
                    product_id=_seed_source_product_id(row_dict, seed_data),
                )
                if _variant_declined:
                    _variant_stats["declined"] += 1
                    redirect_identity = {**redirect_identity, "cart_variant_id": None}
                # PREFLIGHT — wherever we can NAME the variant, and ONCE per distinct question.
                #
                # #2151 MOVED THIS GATE OFF `cart_variant_id`, and the move is the point of the
                # change, so read why. `cart_variant_id` is the intersection of two independent
                # facts: we can name the merchant's variant, AND the storefront is one we can
                # build a Shopify cart permalink on. The second fact is stored on 0 of 11,834
                # active seeds (`snapshot.storefront_platform`, measured on prod 2026-09-08),
                # so keying the gate on the intersection kept the shadow report's denominator
                # empty even for the 3,871 seeds whose variant we CAN now name. The question
                # the preflight asks the merchant — "does this variant still exist, is it in
                # stock" — needs only the first fact. So it is asked on the resolved hand-over
                # id, and the cart, which needs both, is still decided by
                # `resolve_cart_permalink` and nothing else.
                #
                # A first cut asked about `cart_variant_id or vid`, which reintroduced exactly
                # the fallback the ROUND-5 CORRECTION below forbids: `vid` comes from
                # _seed_offer_variant_id (variant_id | variantId | sku | sku_id | id), and a
                # plain numeric SKU satisfies extract_shopify_numeric_variant_id by design. On
                # referral-only offers — the majority — it asked about a number Shopify never
                # issued, got `variant_absent`, and would have refused live referral links.
                # `_handover_id` is NOT that: it is only ever a `catalog_skus` id the classifier
                # placed as merchant-issued, or a storefront-stamped one. Passing
                # variant_id=None does not fix it either: `_check_one` answers
                # `ambiguous_variant` on any multi-variant product, the same false refusal
                # under another name.
                #
                # A REFUSAL DEGRADES THE RAIL, IT DOES NOT DELETE THE OFFER. The merchant
                # telling us this variant is gone is evidence about the CART PREFILL, not
                # about the product page — dropping the row would hide a still-reachable PDP
                # and silently shrink results, which is the "gate that deletes supply" shape
                # this repo has been bitten by. So the offer ships as an honest referral. Where
                # there was no cart to begin with, a refusal changes nothing at all, which is
                # why the added population brings no new way to refuse supply.
                #
                # THE GATE'S POPULATION IS A UNION, NOT A REPLACEMENT. Round 3 of review found
                # the first cut keying it on `_handover_id` ALONE, which is a SWAP: the two
                # values are not nested. An attach-lane seed with an operator-typed
                # `attached_variant_id` and no merchant-issued `catalog_skus` row — 67.1% of the
                # corpus has no such row — still builds a real Shopify cart from
                # `_catalog_vid or _operator_vid`, and that cart stopped being gated at all.
                # Under `enforce` the merchant saying "that variant is gone" no longer withdrew
                # it, which is a safety REGRESSION against the merge base, on the one cohort
                # that ships prefilled carts today. The union restores it and keeps the
                # widening.
                _handover_id = _handover.variant_id if _handover is not None else None
                if sku_id and not _cart_is_the_named_offer(
                    _handover_id, seed_data=seed_data, offer_variant=v, named_variant_id=sku_id,
                    product_key=_handover_product_key(row_dict, seed_data),
                    product_id=_seed_source_product_id(row_dict, seed_data),
                ):
                    _handover_id = None
                # A GATEWAY LIVE READ UNLOCKS A FLAGGED OFFER (services/offer_live_verification).
                # Only an offer this answer would return flagged for freshness alone, and only by a
                # verified token naming this seed, the id the flag would ask the caller to look up
                # (`lookup_variant_id`, the named variant's entry when a sku_id is named), the
                # declared market and its currency (the offer's own) -- and, when the normal path
                # would build a cart, a cart on that same id: the read vouches for `vid` alone.
                # Then, for THIS answer only, the offer is unflagged at the live price and stock and
                # the normal cart path below runs unchanged: preflight, stock decline,
                # purchasability gate, `cart_country` pin. Anything else leaves it flagged, as before.
                # (Here, after `_handover_id`, so the fallback below can defer to it.)
                if offer_requires_live_verification:
                    live_claims = _live_assertions.match(
                        seed_id,
                        lookup_variant_id=_live_lookup_variant_id(v),
                        market=market_hint,
                        buyer_currency=_buyer_currency,
                        offer_currency=currency,
                        cart_variant_id=redirect_identity.get("cart_variant_id"),
                        # The stores this offer is: the cart's host, and the merchant_domain it
                        # publishes (computed as `offer_spec` computes it below).
                        offer_hosts=(
                            redirect_identity.get("shop_domain") or str(canonical_url or destination_url),
                            redirect_identity.get("shop_domain")
                            or row_dict.get("domain")
                            or seed_data.get("domain")
                            or str(canonical_url or destination_url),
                        ),
                    )
                    if live_claims is not None:
                        offer_requires_live_verification = None
                        price_amount = live_claims.a
                        in_stock = live_claims.av
                        # NO CART IDENTITY ON THE NORMAL PATH: the read's own `vid` is the cart
                        # variant. It is merchant-authoritative -- the gateway looked up
                        # gid://shopify/ProductVariant/<vid> on the store's own UCP endpoint, checked
                        # the answer's handle is this offer's product and its currency the market's.
                        # Stronger than a catalog row or a seed stamp, but only for the STORE it read:
                        # a variant id is per Shopify store, so `h` must be the host the cart is built
                        # on. Never over another id the normal path names (the hand-over resolver's;
                        # a different cart id was already refused above), never a cart the storefront
                        # cannot take (`resolve_cart_permalink`, so `execution_spec.variant_id` stays
                        # null exactly when `cart_url` is), and for a named variant only its own id.
                        # The read is Shopify evidence for `h`, for this offer only
                        # (`_live_cart_identity`). The cart path below then runs unchanged on it.
                        _live_identity = _live_cart_identity(
                            live_claims,
                            redirect_identity=redirect_identity,
                            destination_url=str(canonical_url or destination_url),
                            handover_variant_id=_handover_id,
                        )
                        if _live_identity is not None and (
                            not sku_id
                            or _cart_is_the_named_offer(
                                live_claims.vid, seed_data=seed_data, offer_variant=v,
                                named_variant_id=sku_id,
                                product_key=_handover_product_key(row_dict, seed_data),
                                product_id=_seed_source_product_id(row_dict, seed_data),
                            )
                        ):
                            redirect_identity = _live_identity
                selected_pdp = None
                if scoped_listing_seed:
                    selected_pdp = _named_seed_variant_pdp_url(
                        str(canonical_url or destination_url), seed_id, redirect_identity.get("seller_ref"),
                        v, sku_id, _handover, listing=scoped_listing,
                    )
                    if (
                        selected_pdp == str(canonical_url or destination_url)
                        or v.get("barcode") != scoped_listing.variants[0][1]
                        or v.get("sku") != scoped_listing.variants[0][3]
                    ):
                        continue
                    redirect_identity = {**redirect_identity, "cart_variant_id": None}
                    _handover_id = None
                _cart_vid = redirect_identity.get("cart_variant_id")
                # The id the gate asks about: the resolved one when we have it, otherwise the
                # one the buyer would actually be handed. Never both, never None while a cart
                # exists.
                #
                # The `or` half can be a value this module would NOT call identity — the attach
                # branch ships `extract_shopify_numeric_variant_id(attached_variant_id)`, which
                # accepts any digit string, when catalog says nothing. That is deliberate and it
                # costs no merchant request: `checkout_preflight.preflight` classifies the id
                # FIRST and answers `BLOCK / no_merchant_issued_variant_id` before any egress.
                # So under `enforce` a cart built from a number Shopify never issued is
                # withdrawn without asking anyone, which is exactly the right outcome and is the
                # behaviour the merge base already had.
                _gate_vid = _handover_id or _cart_vid
                # `candidates` is every seed offer considered; `gated` is the subset the gate
                # applies to. Coverage MUST be measured against the second: dividing by the
                # first mixes in offers the gate is blind to by design — the majority — so a
                # request the gate covered 6-of-6 reported 0.333 and a referral-only one
                # reported 0.000. Week one of shadow would have read "the gate covers almost
                # nothing", which is a statement about the denominator. `cart_prefilled` is
                # kept as its own counter because it is a different question (how many
                # hand-overs actually got a cart) and folding the two lost it.
                _preflight_stats["candidates"] += 1
                # Set when an ENFORCED preflight withdrew this offer's cart; the warm-fact stamp
                # must not hand the click lane back the cart the preflight just refused.
                _preflight_refused = False
                # `is_enabled()` here, not only inside the helper. The helper short-circuits so
                # no request is spent when off — but the COUNTERS still moved, so an off
                # request attached coverage fields describing work nobody did.
                # A FLAGGED offer gets no cart (below), so it is never a hand-over to preflight: asking
                # would spend the shared budget a later fresh offer's cart needs (review of #2629).
                # A DRY RUN (the gateway's shadow second pass, never handed out) spends no merchant
                # egress and writes no observation row -- unless the preflight is ENFORCING, where it
                # changes the answer and the dry run must answer identically. Off or shadow, it never
                # changes what a buyer is handed, so skipping it changes nothing but its coverage.
                if (
                    _gate_vid
                    and not offer_requires_live_verification
                    and checkout_preflight.is_enabled()
                    and not (
                        (_live_dry_run or _synthetic) and checkout_preflight.mode() != checkout_preflight.MODE_ENFORCE
                    )
                ):
                    _preflight_stats["gated"] += 1
                    _q = (str(canonical_url or destination_url), str(_gate_vid))
                    if _q in _preflight_memo:
                        _preflight_stats["memo_hits"] += 1
                        _allowed = _preflight_memo[_q]
                    elif _preflight_budget.available():
                        _preflight_budget.spend()
                        _preflight_stats["asked"] += 1
                        _allowed = await _preflight_allows_external_offer({
                            "offer_id": offer_id,
                            "product_key": row_dict.get("attached_product_key") or None,
                            "source_product_id": row_dict.get("external_product_id") or None,
                            "sku_key": sku_id or None,
                            "merchant_id": redirect_identity["merchant_id"],
                            "currency": currency,
                            "merchant_effective_price": price_amount,
                            "suppressed_at": row_dict.get("suppressed_at"),
                            "suppression_reason": row_dict.get("suppression_reason"),
                            # The SAME url the redirect is about to be built from, so the
                            # preflight verifies the claim we are actually publishing.
                            # The SAME id the gate keyed on, which is the id we would hand a
                            # buyer. Passing only `_cart_vid` would ask about None on every
                            # storefront we cannot build a cart for — and `_check_one` answers
                            # `ambiguous_variant` to that, a refusal about nothing. Passing only
                            # `_handover_id` skipped the attach-lane cart entirely (round 3).
                            "execution_spec": {
                                "pdp_url": str(canonical_url or destination_url),
                                "variant_id": _gate_vid,
                            },
                            "source": {
                                "seed_data": seed_data,
                                "canonical_url": canonical_url,
                                "destination_url": destination_url,
                            },
                        })
                        _preflight_memo[_q] = _allowed
                    else:
                        # Budget exhausted. #2151 DECIDED THIS EXPLICITLY, and the decision is
                        # FAIL CLOSED: exhausting the budget is "we could not ask the
                        # merchant", which is precisely `unverifiable`, and
                        # `checkout_preflight`'s whole contract is that under `enforce` an
                        # unverifiable answer refuses. The previous unconditional `True` was a
                        # fail-open that the mode could not override, so an operator who had
                        # armed enforcement still shipped unverified carts on any request wide
                        # enough to run out of budget.
                        #
                        # It is MODE-RESPECTING rather than a hard False, because a hard False
                        # would make `shadow` change what the buyer is handed, and shadow's
                        # one guarantee is that it never does. This is the same rule
                        # `_preflight_allows_external_offer` already applies to an exception,
                        # which is the other way of not getting an answer.
                        _preflight_stats["skipped_by_budget"] += 1
                        _allowed = (
                            checkout_preflight.mode() != checkout_preflight.MODE_ENFORCE
                        )
                    if not _allowed:
                        _preflight_stats["degraded_to_referral"] += 1
                        _preflight_refused = True
                        redirect_identity = dict(redirect_identity)
                        redirect_identity["cart_variant_id"] = None

                # THE OFFER'S OWN STOCK — no cart for an item this same answer calls sold out.
                # `in_stock` above is what this offer PUBLISHES; with no check here a seed whose
                # fresh column said out_of_stock shipped `in_stock: false` beside a prefilled
                # `cart_permalink` (prod 2026-10-14, tangleangel_gb_6826386948176, market GB):
                # the preflight is shadow-only and the purchasability gate is about the merchant
                # x market, so nothing between the two ever read the item's stock. Only an
                # explicit False declines; unknown (None) keeps the cart, the asymmetry every
                # serving gate here applies (`services/external_seed_stock`). A decline takes the
                # purchasability road: null the cart id before the mint, so the mint, the
                # published spec and `cart_prefilled` all follow from the one value, and sign it
                # into the token so the warm lane cannot rebuild the cart at click time. It runs
                # BEFORE the purchasability gate so a cart that will not be built never asks the
                # fact table.
                _stock_declined = in_stock is False and bool(redirect_identity.get("cart_variant_id"))
                if _stock_declined:
                    _stock_stats["declined"] += 1
                    redirect_identity = {**redirect_identity, "cart_variant_id": None}
                if offer_requires_live_verification:
                    # NOTHING the stale read says is claimed: no cart (a cart is a claim that this
                    # variant is buyable at this price now), no stock flag. The caller verifies live.
                    in_stock = None
                    redirect_identity = {**redirect_identity, "cart_variant_id": None}

                # MERCHANT PURCHASABILITY — would this cart land a buyer on a store the fact
                # says cannot take their card in this market? Asked on the cart the mint WOULD
                # build (the same `resolve_cart_permalink` it calls, on the same inputs), so a
                # referral-only offer never asks. A decline takes the preflight's road — null
                # the cart id, so the mint, the published spec and `cart_prefilled` all follow
                # from the one value — and is signed into the token so the warm lane cannot
                # rebuild the cart at click time. See `_CartPurchasabilityGate`.
                redirect_identity, _purchasability_tier = await _cart_purchasability.gate_identity(
                    redirect_identity, destination_url=str(canonical_url or destination_url),
                )

                # COUNTED AFTER THE GATE, not before it. Its comment defines it as "how many
                # hand-overs actually got a cart"; counted at `_cart_vid` above it also counted
                # the ones this very request then withdrew, so the number contradicted its own
                # definition by exactly `degraded_to_referral`.
                if redirect_identity.get("cart_variant_id"):
                    _preflight_stats["cart_prefilled"] += 1

                # T2-12: mint the join key HERE, not inside the builder, and hand the same one
                # to both. The id has to be identical on the surface_click_events row, on the
                # merchant's order, and on the `cart_url` / `pdp_url` we publish below — if the
                # builder minted its own, the agent's lane and the /r hop would be two different
                # clicks and the order-side join would silently split.
                # A NAMED VARIANT'S LINK NEVER BECOMES A GUESSED CART AT CLICK TIME. Whatever left
                # it without a cart -- the guard above, no resolvable id for that variant (the common
                # case), a preflight refusal, the stock or purchasability gate -- the warm lane would
                # upgrade the PDP into a cart built from the product handle alone, i.e. for whichever
                # variant the storefront picks (`resolve_warm_handoff` sends no variant and can send
                # none). Review of this change found that road open for every cartless named offer,
                # not only the ones the guard declined. Product-grain links (no `sku_id`) keep the
                # lane: the buyer has not chosen, which is what it was built for.
                _named_without_cart = bool(sku_id) and not redirect_identity.get("cart_variant_id")

                # FACT-DRIVEN WARM ELIGIBILITY: a cold link (no cart) whose host holds a fresh
                # human-handoff fact is signed `warm_fact`, so the click lane may upgrade it even
                # when the brand is not on the hand allowlist. Signed here and passed to
                # `_cart_prefilled_claim` below, so the published claim reads the same stamp.
                # Not asked where a knockout already decides the click (a cart, a named variant
                # without one, a purchasability/stock decline, a live-verification flag): the
                # stamp could change nothing there, so it must not cost a read.
                # Also never for a cart the preflight refused, an item this answer calls out of
                # stock (cold offers carry no `stock_declined` stamp, so the knockout cannot see
                # it), or an affiliate destination (never warm-handed).
                _warm_fact = (
                    None
                    if _warm_fact_skip_reason(
                        has_cart=bool(redirect_identity.get("cart_variant_id")),
                        named_without_cart=_named_without_cart,
                        purchasability_tier=_purchasability_tier,
                        stock_declined=_stock_declined,
                        live_verification_required=bool(offer_requires_live_verification),
                        preflight_refused=_preflight_refused,
                        in_stock=in_stock,
                        dest=str(canonical_url or destination_url),
                    )
                    # An ASSUMED market is not asked a warm fact: the token is unobserved, so its click
                    # re-check could never redeem one (`fact_no_market`), and the answer would claim a
                    # cart the click lane cannot build. Exactly the no-market answer, as before D-10.
                    else None
                    if _market_assumed
                    else await _cart_purchasability.warm_fact(
                        str(canonical_url or destination_url), signed_market=used_market
                    )
                )

                pdp_destination = selected_pdp or str(canonical_url or destination_url)
                if not scoped_listing_seed and (
                    _named_without_cart
                    and variant_match == "exact"
                    and len(matched_variants) == 1
                    and str(observed_market_hint or "").upper() == "US"
                    and row_dict.get("market") == "US"
                ):
                    pdp_destination = _named_seed_variant_pdp_url(
                        pdp_destination, seed_id, redirect_identity.get("seller_ref"), v, sku_id, _handover,
                    )
                stable_click_id = new_click_id()
                redirect_url = await _make_external_redirect_url(
                    market=used_market,
                    # THE REQUEST'S market only. The seed row's `market` is the market it is
                    # LISTED in (the column is NOT NULL, so it always "names" one); with no
                    # `market_hint` the SQL above returns rows of EVERY market, and stamping the
                    # row's would forward a listing market to the purchasability gate as the
                    # buyer's. NOTE the signed `market` is still the row's (`used_market`), and
                    # not every query that feeds this loop filters on the hint: the identity
                    # query admits `market = hint` or `'*'`, but the attached-ref mainline, the
                    # fuzzy fallback and resolved-group siblings filter on currency only, so a
                    # CA-listed USD row can serve a US request. That is pre-existing; the
                    # `warm_fact` stamp above is therefore asked only when the signed market IS
                    # the request market, so the click re-check asks the market the mint asked.
                    market_observed=request_market_observed(observed_market_hint),
                    tool=used_tool,
                    destination_url=pdp_destination,
                    utm_template=row_dict.get("utm_template") or seed_data.get("utm_template"),
                    seller_ctx=_seller_exclusion.seed_token_ctx({**row_dict, "seed_data": seed_data}),
                    click_id=stable_click_id,
                    ctx={
                        "seedId": seed_id,
                        "variantId": vid,
                        "eventType": "outbound_opened",
                        "source": "offers.resolve",
                        **({"skuId": sku_id} if sku_id else {}),
                        **({"productId": product_id} if product_id else {}),
                        **({PURCHASABILITY_TIER_KEY: _purchasability_tier} if _purchasability_tier else {}),
                        **({STOCK_DECLINE_KEY: STOCK_OUT_OF_STOCK} if _stock_declined else {}),
                        # Flagged offers: the warm lane must not build the cart the mint withheld.
                        **(
                            {LIVE_VERIFICATION_KEY: LIVE_VERIFICATION_REQUIRED}
                            if offer_requires_live_verification
                            else {}
                        ),
                        **({VARIANT_DECLINE_KEY: VARIANT_NOT_NAMED} if _named_without_cart else {}),
                        **({WARM_FACT_KEY: _warm_fact} if _warm_fact else {}),
                    },
                    merchant_id=redirect_identity["merchant_id"],
                    product_id=redirect_identity["product_id"],
                    variant_id=redirect_identity["variant_id"],
                    cart_variant_id=redirect_identity.get("cart_variant_id"),
                    shop_domain=redirect_identity["shop_domain"],
                    platform=redirect_identity["platform"],
                    seller_ref=redirect_identity["seller_ref"],
                    seed_kind=redirect_identity["seed_kind"],
                    issued_clicks=_issued_clicks,
                    # The BUYER's market (the request's), never the row's listing market.
                    cart_country=market_hint,
                )
                if not redirect_url:
                    continue

                # EXECUTION SPEC v0. Composed by the SAME function the redirect itself used, with
                # the SAME click id, so `cart_url` cannot describe a different destination from
                # the one `affiliate_url` resolves to.
                # Which recovery action, if any, this destination belongs
                # to — so an order following this link is attributable to the
                # fix that produced it, not merely to a click. Pure match over
                # the list fetched once above.
                _recovery_key = match_recovery_key(
                    _open_recovery_tasks,
                    product_key=str(row_dict.get("attached_product_key") or "")
                    or None,
                    target_host=_seed_shop_domain,
                )

                composed_spec = compose_attributed_destinations(
                    destination_url=pdp_destination,
                    utm_template=row_dict.get("utm_template") or seed_data.get("utm_template"),
                    market=used_market,
                    tool=used_tool,
                    shop_domain=redirect_identity.get("shop_domain"),
                    platform=redirect_identity.get("platform"),
                    cart_variant_id=redirect_identity.get("cart_variant_id"),
                    click_id=stable_click_id,
                    recovery_key=_recovery_key,
                    # The SAME pin `_make_external_redirect_url` applied to the link it signed,
                    # from the same two inputs, so the published cart is the signed destination.
                    pin_country=_cart_country_pin(market_hint, request_market_observed(observed_market_hint)),
                )
                # ONE decision, read twice. `cart_prefilled` and `execution_spec.rail` answer the
                # same question — what does following our link land the buyer in — so computing
                # them separately would let them disagree about a single offer in a single
                # payload. Deriving both from this call makes that impossible by construction.
                prefilled_claim = _cart_prefilled_claim(
                    cart_url=composed_spec["cart_url"],
                    destination_url=pdp_destination,
                    # The link we JUST minted, so the resolve-time rollout bucket is computed
                    # from the very token the click will carry.
                    redirect_url=redirect_url,
                    purchasability_tier=_purchasability_tier,
                    stock_declined=_stock_declined,
                    live_verification_required=bool(offer_requires_live_verification),
                    variant_declined=_named_without_cart,
                    warm_fact=_warm_fact,
                )

                offer_spec = {
                    "merchant_domain": normalize_shop_host(
                        redirect_identity.get("shop_domain")
                        or row_dict.get("domain")
                        or seed_data.get("domain")
                        or str(canonical_url or destination_url)
                    )
                    or None,
                    # F1: the allowlist ran on `primary_unkeyed` — which is the CART when one
                    # exists, built on shop_domain. `pdp_url` comes from `canonical_url or
                    # destination_url`, which can be a DIFFERENT host that nothing vetted. Before
                    # this spec that URL was never emitted, so publishing it unchecked — with our
                    # click id on it — would be net-new egress to an unapproved destination, and
                    # would also contradict the `merchant_domain` printed beside it. Publish it
                    # only when it is the same host the allowlist already approved.
                    "pdp_url": (
                        composed_spec["pdp_url"]
                        if _seed_domain_from_url(composed_spec["pdp_url"])
                        == _seed_domain_from_url(composed_spec["primary_unkeyed"])
                        else None
                    ),
                    "cart_url": composed_spec["cart_url"],
                    # The NUMERIC storefront variant id a cart permalink can actually be built
                    # from — not the catalog SKU. None when we could not justify one, which is
                    # exactly when cart_url is None too.
                    "variant_id": redirect_identity.get("cart_variant_id"),
                    # What the buyer is handed off TO. `shopify_cart` and `referral` are the two
                    # this lane can produce today. UCP is NOT claimed here: this route does not
                    # call a merchant's UCP endpoint, and naming a rail we do not execute would
                    # be the fabrication the rest of this spec exists to avoid.
                    #
                    # NULL is the third state, for the same reason `cart_prefilled` has one and
                    # keyed off the SAME decision so the two can never disagree. `"referral"` is
                    # a positive claim about where the buyer ends up, and it is emitted on
                    # exactly the cold population the warm-handoff click lane targets: an agent
                    # that hands the buyer `affiliate_url` — the attributed link we want them to
                    # use — can be told "referral" and have the buyer land in a prefilled cart.
                    # Same defect as a falsifiable `cart_prefilled: false`, same fix.
                    #
                    # NOT nulled merely because a cart exists: a `shopify_cart` cannot be
                    # falsified (the lane only ever BUILDS carts, and since #1848 it refuses a
                    # dest that is already one), so the `true` side needs no guard here either.
                    #
                    # Safe to send: the gateway passes `rail` through as an opaque label rather
                    # than checking it against a known set (PIVOTA-Agent
                    # `src/agentSignals/offerToSignal.js::toExecutionSpec`), so a null reads as
                    # "no rail named" rather than breaking a consumer.
                    "rail": (
                        None
                        if prefilled_claim is None
                        else "shopify_cart" if composed_spec["cart_url"] else "referral"
                    ),
                    "expires_at": _redirect_token_expiry(redirect_url),
                    # T2-12: attribution on the lane the agent actually uses. Until now the join
                    # key existed only inside the signed /r token, so an agent that used
                    # `pdp_url` / `cart_url` directly generated revenue we could not see.
                    "tracking": {
                        "click_id": stable_click_id,
                        # F2: the carrier differs by join mode and the agent needs the one that is
                        # actually IN the URL it was handed. A cart carries the id as a cart
                        # ATTRIBUTE; a referral carries it as a plain query param. Naming
                        # REFERRAL_CLICK_PARAM unconditionally pointed an agent following
                        # `cart_url` at a string that appears nowhere in it.
                        "param": (
                            SHOPIFY_CART_CLICK_ATTRIBUTE
                            if composed_spec["cart_url"]
                            else REFERRAL_CLICK_PARAM
                        ),
                        "join_mode": composed_spec["join_mode"],
                    },
                }
                if (
                    live_claims is not None
                    and live_claims.av
                    and _cart_pinned_to(composed_spec["cart_url"], live_claims.m)
                ):
                    # The item total the gateway's live read just quoted (`apply_verdicts` shape), so
                    # an agent can abort on a mismatch. Item total for quantity 1, never a landed
                    # cost; valid for the verified-total window from the moment of the read. ONLY
                    # beside a cart that survived every gate (preflight, stock, purchasability) and is
                    # pinned to the read's market: the total is a claim about THAT checkout.
                    offer_spec["expected_item_total"] = live_claims.a
                    offer_spec["expected_currency"] = live_claims.c
                    offer_spec["expected_quantity"] = 1
                    offer_spec["expected_total_expires_at"] = live_claims.expected_total_expires_at

                title = (
                    v.get("title")
                    or seed_data.get("title")
                    or row_dict.get("title")
                    or canonical_url
                    or destination_url
                )
                seller = _seed_display_name(row_dict, seed_data)
                shipping_days = _coerce_int(v.get("shipping_days") or v.get("shippingDays"))
                original_price = _coerce_float(v.get("original_price") or v.get("compare_at_price") or v.get("originalPrice"))

                confidence = 1.0 if (sku_id and vid in sku_id_aliases) else 0.8 if product_id else 0.6
                mapping_candidates.append(
                    _conf(
                        "external_seed",
                        confidence,
                        "matched_external_seed",
                        {
                            "seed_id": seed_id,
                            "variant_id": vid,
                            "external_product_id": row_dict.get("external_product_id") or seed_data.get("external_product_id"),
                            "domain": row_dict.get("domain") or seed_data.get("domain"),
                        },
                    )
                )

                # The SELLER'S IDENTITY, not ours. A seed has no `catalog_merchants` row, so
                # its merchant is the destination host — rovectin.com, stylekorean.com.
                #
                # ⚠️ THE TWO LANES DO NOT AGREE ON THE IDENTIFIER, and an earlier version of this
                # comment claimed they did. The catalog_offers arm DEDUPES on host but sets
                # `merchant_id` from `catalog_offers.merchant_id` joined to `catalog_merchants` —
                # a real merchant id. So one list can carry ids from two namespaces. They agree
                # on the dedupe KEY, not on the identifier, and `_offers_scope_or_none` is what
                # stops the difference hurting a caller who echoes one back.
                #
                # `external_seed` would still be wrong here: every seed would collapse to one
                # merchant and destroy the comparison this list exists for. (An earlier comment
                # cited src/server.js:1998 as the gateway substituting a host label for that id —
                # that is the PDP `resolveOfferSellerName` path, not `offerToSignal`, which does
                # no substitution at all. The conclusion holds; the citation did not.)
                # `normalize_shop_host`, and the SAME url the link resolves to — both
                # deliberately, and both were wrong in the first cut. A bare `.strip().lower()`
                # ships `merchant_id: "https://x.com/"` beside `merchant_domain: "x.com"` for
                # any seed whose `domain` column holds a URL; and `_seed_domain_from_url` on the
                # RAW `destination_url` names a host the buyer never lands on whenever a
                # `canonical_url` overrides it — which the two comments above this block already
                # warn about in those exact words. This matches `merchant_domain` at :4729.
                seed_merchant_id = (
                    normalize_shop_host(row_dict.get("domain") or seed_data.get("domain"))
                    or _seed_domain_from_url(str(canonical_url or destination_url))
                    or None
                )
                external_offers.append(
                    {
                        "offer_id": offer_id,
                        # Both spellings — see the note in `_build_internal_offer_summary`.
                        "merchant_id": seed_merchant_id,
                        "merchant_name": seller or None,
                        "seller": seller,
                        "price": price_amount,
                        "currency": currency,
                        **({"original_price": original_price} if original_price is not None else {}),
                        **({"shipping_days": shipping_days} if shipping_days is not None else {}),
                        **({"in_stock": in_stock} if in_stock is not None else {"availability": "unknown"}),
                        "purchase_route": "affiliate_outbound",
                        "affiliate_url": redirect_url,
                        # EXECUTION SPEC v0, one field: what does following `affiliate_url`
                        # actually DO? It resolves either to a PRE-FILLED CART on the
                        # merchant's own storefront or to a bare product page, and until now
                        # an agent could not tell which — the decision was computed inside
                        # _make_external_redirect_url, stamped into the signed token as
                        # `join_mode`, and never returned. An agent planning a card-rail
                        # handoff needs it: a prefilled cart is a materially different
                        # completion path from "land on a PDP and find the variant yourself".
                        #
                        # Computed by the SAME resolve_cart_permalink the redirect itself
                        # uses, so the answer cannot drift from what the link does.
                        #
                        # SCOPE — this is RESOLVE-TIME truth, and one lane can change it at
                        # CLICK time. The public redirect (`GET /r`, routes/outbound_links.py)
                        # has a warm-handoff lane that, for an eligible destination, calls the
                        # gateway's internal resolve and 302s the shopper to a PRE-BUILT cart
                        # on the brand's own storefront instead of to `dest`
                        # (services/outbound_warm_handoff.py :: evaluate_warm_eligibility).
                        # Nothing in that lane looks at what we said here.
                        #
                        # The exposure is ONE-SIDED, and it is the `false` side:
                        #   - `true`  -> dest is already a cart permalink; a warm handoff only
                        #                ever BUILDS a cart, so the claim cannot be falsified.
                        #   - `false` -> we told the agent "this lands on a product page, the
                        #                buyer picks the variant themselves". If the lane
                        #                fires, the buyer lands in a prefilled cart and the
                        #                answer we already sent is wrong.
                        #
                        # NOT hypothetical: OUTBOUND_WARM_HANDOFF_ENABLED is `true` on the
                        # serving prod revision with a live internal key and
                        # OUTBOUND_WARM_HANDOFF_BRANDS set to six brand domains (verified
                        # 2026-08-22 against Cloud Run `web`, us-west1). The code DEFAULT in
                        # config/settings.py is false — read the deployed env, not the default.
                        #
                        # Fed the cart_url `compose_attributed_destinations` ALREADY decided,
                        # so the claim cannot drift from the `execution_spec.cart_url` printed
                        # beside it or from the link `affiliate_url` resolves to.
                        # See docs/runbooks/outbound_warm_handoff_rollout.md.
                        # Computed above as `prefilled_claim`, and shared with
                        # `execution_spec.rail` so the two cannot contradict each other.
                        "cart_prefilled": prefilled_claim,
                        "execution_spec": offer_spec,
                        "internal_checkout_items": None,
                        "confidence": confidence,
                        **(
                            {
                                "variant_count": variant_count,
                                # A flagged offer's options are the same stale read: no stock claim,
                                # prices marked stale (the caller's live read replaces what it reads).
                                "variants": (
                                    _stale_variant_options(variant_options)
                                    if offer_requires_live_verification
                                    else _live_verified_variant_options(variants, variant_options, live_claims)
                                    if live_claims is not None
                                    else variant_options
                                ),
                            }
                            if variant_options
                            else {}
                        ),
                        **(
                            {
                                "requires_live_verification": {
                                    "reasons": offer_requires_live_verification,
                                    # The stored price is the last page read's, older than 7 days
                                    # or never stamped: shown only after a live read confirms it.
                                    "price_stale": True,
                                    # The id the caller's live read looks up (the offer has no
                                    # cart, so `execution_spec.variant_id` is null): the offer's
                                    # own stored variant, when it names exactly one.
                                    "lookup_variant_id": _live_lookup_variant_id(v),
                                },
                            }
                            if offer_requires_live_verification
                            else {}
                        ),
                        **({"live_verification": live_claims.published()} if live_claims is not None else {}),
                        "source": {
                            "type": "external_seed",
                            "seed_id": seed_id,
                            "external_product_id": row_dict.get("external_product_id") or seed_data.get("external_product_id"),
                            "variant_id": vid,
                            **({"variant_match": variant_match} if variant_match else {}),
                            "title": title,
                            "image_url": _seed_image_url(row_dict, seed_data),
                            "canonical_url": canonical_url,
                            "destination_url": destination_url,
                            "domain": row_dict.get("domain") or seed_data.get("domain"),
                        },
                    }
                )
                # Only offers that need no live check fill the lane: a flagged one may yet be withheld.
                if sum(1 for o in external_offers if not o.get("requires_live_verification")) >= limit:
                    return

    # 1) External offers from external seeds (affiliate outbound)
    external_offers: List[Dict[str, Any]] = []
    # ADR-025 D1: every click id handed out below, recorded in ONE write after this section.
    _issued_clicks: List[IssuedClick] = []
    external_started = time.perf_counter()
    try:
        # Fuzzy (external_product_id/title/url LIKE) is the default label; the
        # attached-ref mainline overwrites it on success so telemetry can alarm on
        # the fuzzy:attached ratio (founder directive: fuzzy must not be a silent
        # fallback for attached seeds). See IDENTITY_REFERENCE Trap T1 / ADR-009.
        query_label = "external_seed_by_fuzzy_ref"
        where_clauses = ["status = 'active'"]
        params: Dict[str, Any] = {"limit": attached_seed_limit}
        seed_rows: List[Any] = []
        attached_seed_arm_error: Optional[str] = None
        # (merchant, pid) pairs the attached-ref mainline actually searched — used to
        # tell a genuine mainline miss (fuzzy surfaced a seed the mainline SHOULD have
        # matched) from a legitimate cross-merchant / rebound-store fuzzy match.
        searched_attached_merchants: set[str] = set()
        searched_attached_pids: set[str] = {a for a in product_id_aliases if a}

        if merchant_scope and (product_id_aliases or sku_id_aliases):
            searched_attached_merchants.add(merchant_scope)
            seed_rows = await _fetch_attached_seed_rows(
                merchant_id=merchant_scope,
                product_aliases=product_id_aliases,
                variant_aliases=sku_id_aliases,
            )
            if seed_rows:
                query_label = "external_seed_by_attached_ref"

        # A sig_* ref is EXACT identity, but a Pivota signature appears nowhere in a seed row —
        # not in external_product_id, not in the urls, not in seed_data — so the fuzzy arm below
        # can never match one, and a seed-only product has no internal row for the retry lanes to
        # pivot from. Measured live 2026-08-27: get_offers(product_id=sig_…) answered zero offers
        # for a product whose PDP served fine. The mirror (catalog_products) holds the sig ↔ seed
        # join with TWO keys, and both are needed:
        #   - source_ref carries the seed row id (the mirror binds row.id);
        #   - source_product_id carries the seed's external_product_id — the join that still works
        #     on legacy-cohort mirror rows whose source_ref was never backfilled.
        # No source_system conjunct: the first shipped version filtered on
        # 'external_product_seeds' while the mirror actually writes
        # 'external_product_seeds_mirror_v1' (scripts/mirror… SOURCE_SYSTEM), so the arm matched
        # NOTHING in prod — the exact string-contract miss the cross-repo contract map warns
        # about. The system name is not load-bearing here: pivota_signature_id is UNIQUE across
        # catalog_products, and the second query only serves rows that really exist in
        # external_product_seeds under status+quarantine gates, so a non-seed row's keys simply
        # match nothing. Two single-table queries rather than a JOIN, because the shared
        # quarantine anti-join references unqualified seed columns and a JOIN with
        # catalog_products would make them ambiguous.
        if not seed_rows:
            sig_aliases = [
                alias for alias in (product_id_aliases + sku_id_aliases) if alias.startswith("sig_")
            ][:8]
            if sig_aliases:
                sig_map_rows = await asyncio.wait_for(
                    database.fetch_all(
                        """
                        SELECT source_ref, source_product_id
                        FROM catalog_products
                        WHERE pivota_signature_id = ANY(:sig_aliases)
                          AND (source_ref IS NOT NULL OR source_product_id IS NOT NULL)
                        LIMIT 8
                        """,
                        {"sig_aliases": sig_aliases},
                    ),
                    timeout=OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS,
                )
                mapped_seed_ids: List[str] = []
                mapped_external_ids: List[str] = []
                for row in sig_map_rows or []:
                    row_dict = _row_to_dict(row)
                    seed_id = str(row_dict.get("source_ref") or "").strip()
                    external_id = str(row_dict.get("source_product_id") or "").strip()
                    if seed_id:
                        mapped_seed_ids.append(seed_id)
                    if external_id:
                        mapped_external_ids.append(external_id)
                if mapped_seed_ids or mapped_external_ids:
                    seed_rows = await asyncio.wait_for(
                        database.fetch_all(
                            f"""
                            SELECT *
                            FROM external_product_seeds
                            WHERE (id = ANY(:mapped_seed_ids) OR external_product_id = ANY(:mapped_external_ids))
                              AND status = 'active'
                            {_seed_quarantine_clause()}{_seed_exclusion_clause()}
                            """,
                            {
                                # An empty Python list binds as an untyped empty array, which
                                # asyncpg cannot infer a type for — pad with "" (never a valid
                                # id: both columns are non-empty by construction) so each arm
                                # always carries a typed, match-nothing value.
                                "mapped_seed_ids": mapped_seed_ids or [""],
                                "mapped_external_ids": mapped_external_ids or [""],
                            },
                        ),
                        timeout=OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS,
                    )
                    if seed_rows:
                        query_label = "external_seed_by_pivota_signature"

            # A MINTED catalog row (the enrichment drain's) never fills `source_ref`, and its
            # `source_product_id` is a title slug, so neither key above reaches its seed: the seed
            # is linked only by `attached_product_key` = the row's `product_key`. That is the third
            # join the group lane already reads (`_fetch_resolved_group`). OFF by default
            # (OFFERS_RESOLVE_ATTACHED_SEED_ARM); runs only when the two keys above found nothing,
            # so a row they already serve is answered as before. It only FINDS rows: every row it
            # returns goes through `_append_external_offers_from_seed_rows` like any other arm's.
            # MINTED ROWS ONLY: the arm filters on the drain's `source_system`, so a connected
            # merchant row or a mirror row is answered exactly as with the flag off, whatever seed
            # is attached to its key.
            # The arm has its OWN failure boundary: a timeout or a database error here leaves
            # `seed_rows` empty and the request goes on to the prefetch and fuzzy lanes below, as
            # it would with the flag off. The failure is logged and reported under the arm's own
            # name, never as the fuzzy lane's.
            if not seed_rows and sig_aliases and _attached_seed_arm_enabled():
                try:
                    seed_rows = await _fetch_signature_attached_seed_rows(
                        database,
                        sig_aliases=sig_aliases,
                        market_hint=market_hint,
                        limit=attached_seed_limit,
                    )
                except Exception as arm_error:  # noqa: BLE001 -- fall through to the later lanes
                    seed_rows = []
                    attached_seed_arm_error = type(arm_error).__name__
                    logger.warning(
                        "offers.resolve.attached_seed_arm.failed error_type=%s", attached_seed_arm_error,
                    )
                if seed_rows:
                    query_label = OFFERS_RESOLVE_ATTACHED_SEED_ARM_QUERY

        if not seed_rows:
            prefetched_internal = await _prefetch_canonical_internal_context()
            if prefetched_internal:
                retry_variant_aliases = [
                    str(alias or "").strip()
                    for alias in (
                        [sku_id]
                        + list(prefetched_internal.get("variant_aliases") or [])
                        + sku_id_aliases
                    )
                    if str(alias or "").strip()
                ]
                prefetched_merchant = str(prefetched_internal.get("merchant_id") or "").strip() or None
                prefetched_pid = str(prefetched_internal.get("product_id") or "").strip() or None
                if prefetched_merchant:
                    searched_attached_merchants.add(prefetched_merchant)
                if prefetched_pid:
                    searched_attached_pids.add(prefetched_pid)
                seed_rows = await _fetch_attached_seed_rows(
                    merchant_id=prefetched_merchant,
                    platform=str(prefetched_internal.get("platform") or "").strip() or None,
                    product_aliases=[prefetched_pid] + product_id_aliases,
                    variant_aliases=retry_variant_aliases,
                )
                if seed_rows:
                    query_label = "external_seed_by_canonical_attached_prefetch"

        if not seed_rows:
            fuzzy_clauses, fuzzy_params = _fuzzy_seed_ref_clauses(product_id_aliases, sku_id_aliases)
            where_clauses += fuzzy_clauses
            params.update(fuzzy_params)

        if not seed_rows and len(where_clauses) == 1:
            return {
                "status": "error",
                "error": {
                    "code": "MISSING_PRODUCT_REF",
                    "message": "offers.resolve requires product.sku_id or product.product_id",
                },
            }

        # The fuzzy ref is a FALLBACK (title / url / seed_data LIKE): it finds seeds the buyer may
        # never have held. The owner 2026-09-27: a caller that names no market is a US buyer here too
        # (the UCP get_offers tool sends none), so it gets only seeds priced in the buyer market's
        # currency -- #2389's rule, function and conjunct, as the identity retry above. A market
        # with no known currency gets no fuzzy seed; NULL/blank price_currency never matches.
        fuzzy_serving_currency = seed_serving_currency(market_hint)
        if not seed_rows and fuzzy_serving_currency is not None:
            where_clauses.append(SEED_SERVING_CURRENCY_CLAUSE)
            params["serving_currency"] = fuzzy_serving_currency
            seed_rows = await asyncio.wait_for(
                database.fetch_all(
                    f"""
                    SELECT *
                    FROM external_product_seeds
                    WHERE {" AND ".join(where_clauses)}
                    {_seed_quarantine_clause()}{_seed_exclusion_clause()}
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT :limit
                    """,
                    params,
                ),
                timeout=OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS,
            )

        # T1 mainline-miss telemetry (founder directive: no silent fuzzy fallback for
        # attached seeds). The fuzzy query legitimately surfaces STANDALONE seeds
        # (attached_product_key NULL) and rebound-store / cross-merchant matches. But
        # if it surfaces a seed whose STORAGE-format attached key names a (merchant, pid)
        # the attached-ref mainline actually searched, the mainline SHOULD have matched
        # it and didn't — that is OBSERVABLE breakage, not a pass. Deliver the offer
        # anyway (honest delivery); just make the miss alarmable. See IDENTITY_REFERENCE
        # Trap T1 / ADR-009 §Prerequisite fix.
        mainline_miss_seed_ids: List[str] = []
        if query_label == "external_seed_by_fuzzy_ref":
            for row in seed_rows or []:
                row_dict = _row_to_dict(row)
                parsed = _parse_catalog_product_key(row_dict.get("attached_product_key"))
                if not parsed:
                    continue
                seed_merchant, _seed_platform, seed_pid = parsed
                if seed_merchant in searched_attached_merchants and seed_pid in searched_attached_pids:
                    mainline_miss_seed_ids.append(str(row_dict.get("id") or ""))
        if mainline_miss_seed_ids:
            logger.warning(
                "attached_seed_mainline_miss",
                extra={
                    "event": "attached_seed_mainline_miss",
                    "seed_ids": mainline_miss_seed_ids,
                    "product_aliases": product_id_aliases,
                    "sku_aliases": sku_id_aliases,
                    "searched_merchants": sorted(searched_attached_merchants),
                },
            )

        await _append_external_offers_from_seed_rows(list(seed_rows or []))
        _record_source(
            source="external_product_seeds",
            status="ok",
            reason_code="ok",
            source_started=external_started,
            row_count=len(seed_rows or []),
            query=query_label,
            extra=(
                {
                    **({"mainline_miss_seed_ids": mainline_miss_seed_ids} if mainline_miss_seed_ids else {}),
                    **({"attached_seed_arm_error": attached_seed_arm_error} if attached_seed_arm_error else {}),
                }
                or None
            ),
        )
    except Exception as e:
        logger.info("offers.resolve.external.failed", extra={"error": str(e)})
        _record_source(
            source="external_product_seeds",
            status="error",
            reason_code=_classify_db_reason_code(e),
            source_started=external_started,
            error=type(e).__name__,
            query=query_label,
        )

    # 2) Internal checkout offers (primary)
    internal_offers: List[Dict[str, Any]] = []
    canonical_group_id: Optional[str] = None
    canonical_member: Optional[Dict[str, Any]] = None
    internal_first_checkout = True
    if internal_first_checkout:
        internal_started = time.perf_counter()
        try:
            internal_deadline = time.perf_counter() + OFFERS_RESOLVE_INTERNAL_TOTAL_BUDGET_SECONDS
            internal_budget_exhausted = False
            internal_sku_scan_skipped = False

            def _next_internal_timeout(default_timeout: float) -> Optional[float]:
                nonlocal internal_budget_exhausted
                remaining = internal_deadline - time.perf_counter()
                if remaining <= 0:
                    internal_budget_exhausted = True
                    return None
                return max(0.05, min(default_timeout, remaining))

            # First try direct product id match
            rows: List[Any] = []
            # ADR-033 P4: as in the canonical context above.
            _sx_sql, _sx_binds = await _seller_exclusion.connected_sql(surface="offers_resolve_internal")
            if product_id_aliases:
                pid_timeout_s = _next_internal_timeout(OFFERS_RESOLVE_INTERNAL_PID_QUERY_TIMEOUT_SECONDS)
                if pid_timeout_s is not None:
                    rows = await asyncio.wait_for(
                        database.fetch_all(
                            f"""
                            SELECT merchant_id, platform, platform_product_id, product_data
                            FROM products_cache
                            WHERE (expires_at IS NULL OR expires_at > NOW())
                              AND (CAST(:merchant_scope AS TEXT) IS NULL OR merchant_id = CAST(:merchant_scope AS TEXT))
                              AND (
                                platform_product_id = ANY(:pid_aliases)
                                OR product_data->>'id' = ANY(:pid_aliases)
                                OR product_data->>'product_id' = ANY(:pid_aliases)
                              ){_sx_sql}
                            ORDER BY cached_at DESC
                            LIMIT 80
                            """,
                            {
                                "merchant_scope": merchant_scope,
                                "pid_aliases": product_id_aliases,
                                **_sx_binds,
                            },
                        ),
                        timeout=pid_timeout_s,
                    )
                    rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="offers_resolve_internal")

            # Exact SKU/variant lookup before LIKE fallback.
            if not rows and sku_id_aliases:
                sku_exact_timeout_s = _next_internal_timeout(OFFERS_RESOLVE_INTERNAL_SKU_EXACT_QUERY_TIMEOUT_SECONDS)
                if sku_exact_timeout_s is not None:
                    rows = await asyncio.wait_for(
                        database.fetch_all(
                            f"""
                            SELECT merchant_id, platform, platform_product_id, product_data
                            FROM products_cache
                            WHERE (expires_at IS NULL OR expires_at > NOW())
                              AND (CAST(:merchant_scope AS TEXT) IS NULL OR merchant_id = CAST(:merchant_scope AS TEXT))
                              AND EXISTS (
                                SELECT 1
                                FROM jsonb_array_elements(
                                  CASE
                                    WHEN jsonb_typeof(product_data::jsonb->'variants') = 'array'
                                    THEN product_data::jsonb->'variants'
                                    ELSE '[]'::jsonb
                                  END
                                ) AS variant
                                WHERE COALESCE(
                                  variant->>'variant_id',
                                  variant->>'id',
                                  variant->>'sku',
                                  variant->>'sku_id'
                                ) = ANY(:sku_aliases)
                              ){_sx_sql}
                            ORDER BY cached_at DESC
                            LIMIT 120
                            """,
                            {
                                "merchant_scope": merchant_scope,
                                "sku_aliases": sku_id_aliases,
                                **_sx_binds,
                            },
                        ),
                        timeout=sku_exact_timeout_s,
                    )
                    rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="offers_resolve_internal")

            # Next try SKU-like match in cached JSON (bounded).
            if not rows and sku_id_aliases:
                if OFFERS_RESOLVE_ENABLE_SKU_TEXT_SCAN:
                    sku_scan_timeout_s = _next_internal_timeout(OFFERS_RESOLVE_INTERNAL_SKU_TEXT_SCAN_TIMEOUT_SECONDS)
                    if sku_scan_timeout_s is not None:
                        sku_clauses: List[str] = []
                        sku_params: Dict[str, Any] = {"merchant_scope": merchant_scope}
                        for idx, sku_alias in enumerate(sku_id_aliases[:8]):
                            key = f"sku_like_{idx}"
                            sku_params[key] = f"%{_safe_lower(sku_alias)}%"
                            sku_clauses.append(f"LOWER(CAST(product_data AS TEXT)) LIKE :{key}")
                        rows = await asyncio.wait_for(
                            database.fetch_all(
                                f"""
                                SELECT merchant_id, platform, platform_product_id, product_data
                                FROM products_cache
                                WHERE (expires_at IS NULL OR expires_at > NOW())
                                  AND (CAST(:merchant_scope AS TEXT) IS NULL OR merchant_id = CAST(:merchant_scope AS TEXT))
                                  AND ({' OR '.join(sku_clauses)}){_sx_sql}
                                ORDER BY cached_at DESC
                                LIMIT 120
                                """,
                                {**sku_params, **_sx_binds},
                            ),
                            timeout=sku_scan_timeout_s,
                        )
                        rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="offers_resolve_internal")
                else:
                    internal_sku_scan_skipped = True

            # Canonical product-group lookup when available.
            if rows:
                member_candidates = {
                    str(_row_to_dict(r).get("platform_product_id") or "").strip()
                    for r in rows
                }
                member_candidates.update(product_id_aliases)
                member_candidates = {v for v in member_candidates if v}

                if member_candidates:
                    group_rows: List[Any] = []
                    group_timeout_s = _next_internal_timeout(OFFERS_RESOLVE_INTERNAL_GROUP_QUERY_TIMEOUT_SECONDS)
                    if group_timeout_s is not None:
                        group_rows = await asyncio.wait_for(
                            database.fetch_all(
                                """
                                SELECT product_group_id, merchant_id, platform, platform_product_id, is_primary
                                FROM product_group_members
                                WHERE platform_product_id = ANY(:platform_product_ids)
                                ORDER BY is_primary DESC, merchant_id ASC
                                LIMIT 200
                                """,
                                {"platform_product_ids": list(member_candidates)},
                            ),
                            timeout=group_timeout_s,
                        )
                    if group_rows:
                        first = _row_to_dict(group_rows[0])
                        canonical_group_id = str(first.get("product_group_id") or "").strip() or None
                    if group_rows and canonical_group_id:
                        group_members = [
                            _row_to_dict(r)
                            for r in group_rows
                            if str(_row_to_dict(r).get("product_group_id") or "") == canonical_group_id
                        ]
                        for gm in group_members:
                            if bool(gm.get("is_primary")):
                                canonical_member = gm
                                break
                        if canonical_member is None and group_members:
                            canonical_member = group_members[0]
                        mapping_candidates.append(
                            _conf(
                                "canonical_group",
                                1.0,
                                "resolved_product_group",
                                {
                                    "product_group_id": canonical_group_id,
                                    "member_count": len(group_members),
                                },
                            )
                        )

                        member_mids = sorted(
                            {
                                str((gm.get("merchant_id") or "")).strip()
                                for gm in group_members
                                if str(gm.get("merchant_id") or "").strip()
                            }
                        )
                        member_pids = sorted(
                            {
                                str((gm.get("platform_product_id") or "")).strip()
                                for gm in group_members
                                if str(gm.get("platform_product_id") or "").strip()
                            }
                        )
                        if member_mids and member_pids:
                            group_cache_rows: List[Any] = []
                            group_cache_timeout_s = _next_internal_timeout(
                                OFFERS_RESOLVE_INTERNAL_GROUP_CACHE_TIMEOUT_SECONDS
                            )
                            if group_cache_timeout_s is not None:
                                group_cache_rows = await asyncio.wait_for(
                                    database.fetch_all(
                                        f"""
                                        SELECT merchant_id, platform, platform_product_id, product_data
                                        FROM products_cache
                                        WHERE merchant_id = ANY(:merchant_ids)
                                          AND platform_product_id = ANY(:platform_product_ids)
                                          AND (expires_at IS NULL OR expires_at > NOW()){_sx_sql}
                                        ORDER BY cached_at DESC
                                        LIMIT 200
                                        """,
                                        {
                                            "merchant_ids": member_mids,
                                            "platform_product_ids": member_pids,
                                            **_sx_binds,
                                        },
                                    ),
                                    timeout=group_cache_timeout_s,
                                )
                                group_cache_rows = await _seller_exclusion.drop_excluded_cache_rows(group_cache_rows, surface="offers_resolve_internal_group")
                            # Merge + dedupe by (merchant_id, platform_product_id).
                            merged_rows: List[Dict[str, Any]] = []
                            seen_keys: set[str] = set()
                            for it in list(rows) + list(group_cache_rows or []):
                                rd = _row_to_dict(it)
                                k = f"{rd.get('merchant_id')}::{rd.get('platform_product_id')}"
                                if not rd or k in seen_keys:
                                    continue
                                seen_keys.add(k)
                                merged_rows.append(rd)
                            rows = merged_rows

            seen_internal_offer_ids: set[str] = set()
            for row in rows or []:
                row_dict = _row_to_dict(row)
                merchant_id = row_dict.get("merchant_id") or None
                platform = row_dict.get("platform") or "unknown"
                product_data = row_dict.get("product_data")
                if isinstance(product_data, str):
                    try:
                        product_data = json.loads(product_data)
                    except Exception:
                        continue
                if not isinstance(product_data, dict):
                    continue

                pid = str(
                    product_data.get("id")
                    or product_data.get("product_id")
                    or row_dict.get("platform_product_id")
                    or product_id
                    or ""
                ).strip() or None
                if not pid or not merchant_id:
                    continue

                product_payload = dict(product_data)
                exact_pid_match = bool(product_id_aliases and pid in product_id_aliases)
                variants = product_payload.get("variants") if isinstance(product_payload.get("variants"), list) else []
                exact_variant: Optional[Dict[str, Any]] = None
                exact_variant_projection: Optional[Dict[str, Any]] = None
                if sku_id_aliases and isinstance(variants, list):
                    for raw_variant in variants:
                        variant_payload = _coerce_variant_payload_dict(raw_variant)
                        vid = _variant_ref_from_payload(variant_payload)
                        if vid and vid in sku_id_aliases:
                            exact_variant = variant_payload
                            exact_variant_projection = build_agent_push_projection_from_standard_variant(
                                variant_payload,
                                product_currency=product_payload.get("currency") or product_payload.get("currency_code"),
                                checked_at=product_payload.get("updated_at")
                                or product_payload.get("published_at")
                                or product_payload.get("created_at"),
                            )
                            break

                surface_product_eligible = _product_supports_commerce_surface(
                    product_payload,
                    commerce_surface,
                )
                if exact_variant is not None or exact_pid_match or not sku_id_aliases:
                    exact_target_matched = True
                    product_identity_key = f"{merchant_id}:{platform}:{pid}"
                    if not any(
                        str(item.get("_identity_key") or "") == product_identity_key
                        for item in internal_identity_payloads
                    ):
                        identity_payload = dict(product_payload)
                        identity_payload["_identity_key"] = product_identity_key
                        internal_identity_payloads.append(identity_payload)

                chosen_bundle = (
                    pick_first_eligible_variant_from_standard_product(product_payload)
                    if surface_product_eligible
                    else None
                )
                chosen_variant = _coerce_variant_payload_dict(chosen_bundle.get("variant") or {}) if chosen_bundle else {}
                chosen_projection = dict(chosen_bundle.get("projection") or {}) if chosen_bundle else {}
                chosen_variant_id = _variant_ref_from_payload(chosen_variant)

                variant_id = chosen_variant_id or (sku_id or None)
                offer_id = f"of:internal_checkout:{merchant_id}:{pid}:{variant_id or '∅'}"
                if offer_id in seen_internal_offer_ids:
                    continue

                if strict_serving_mode:
                    if not surface_product_eligible:
                        if not surface_not_servable_reason_codes:
                            surface_not_servable_reason_codes = ["surface_not_enabled"]
                        mapping_candidates.append(
                            _conf(
                                "internal_product",
                                0.0,
                                "surface_not_enabled",
                                {
                                    "merchant_id": merchant_id,
                                    "platform": platform,
                                    "product_id": pid,
                                    "commerce_surface": commerce_surface,
                                },
                            )
                        )
                        continue
                    if not chosen_variant:
                        if exact_variant_projection and not surface_not_servable_reason_codes:
                            surface_not_servable_reason_codes = list(
                                exact_variant_projection.get("agent_push_reason_codes") or []
                            )
                        elif not surface_not_servable_reason_codes:
                            surface_not_servable_reason_codes = ["not_servable"]
                        mapping_candidates.append(
                            _conf(
                                "internal_product",
                                0.0,
                                "matched_but_not_servable",
                                {
                                    "merchant_id": merchant_id,
                                    "platform": platform,
                                    "product_id": pid,
                                    "requested_variant_id": _variant_ref_from_payload(exact_variant or {}),
                                    "commerce_surface": commerce_surface,
                                    "reason_codes": list(surface_not_servable_reason_codes),
                                },
                            )
                        )
                        continue
                else:
                    if not chosen_variant and isinstance(variants, list) and variants:
                        first = variants[0]
                        chosen_variant = _coerce_variant_payload_dict(first if isinstance(first, dict) else {})
                        # REFRESH. This relaxed-only fallback swaps in a different variant AFTER
                        # chosen_variant_id was bound above, and everything downstream that asks
                        # "which variant did we ship?" -- resolved_target, and the requested-vs-
                        # shipped comparison -- reads chosen_variant_id. Leaving it stale made a
                        # relaxed response that shipped EXACTLY the requested variant report
                        # same_product_substitution, because a stale None can never equal the
                        # requested id. It also gave resolved_target a sku_id (read from the
                        # fresh variant) with no variant_id (read from the stale id).
                        # `offer_id` above is deliberately left alone: it is the dedupe key for
                        # rows already seen this pass, and re-keying it would change which rows
                        # collapse.
                        chosen_variant_id = _variant_ref_from_payload(chosen_variant)

                exact_sku_match = bool(sku_id_aliases and exact_variant and _variant_ref_from_payload(exact_variant) in sku_id_aliases)
                confidence = 0.95 if (exact_pid_match or exact_sku_match) else 0.8 if sku_id else 0.7
                # ADR-009 ratified decision 1 (no-fallback): the offer keys on
                # product_group_id UNCONDITIONALLY. A product with no pg has no
                # canonical identity yet (store-less / thin row) — it gets NO
                # canonical_ref (honest-absent), never a merchant-scoped `pc:`
                # substitute. Singleton pg minting (services.product_group_
                # autogrouper.ensure_singleton_group_membership + the backfill)
                # makes pg total for every content_key'd product, so the former
                # `else pc:…` branch is dead; removing it kills the crutch.
                canonical_ref = (
                    f"pg:{canonical_group_id}" if canonical_group_id else None
                )
                mapping_candidates.append(
                    _conf(
                        "internal_product",
                        confidence,
                        "matched_products_cache",
                        {
                            "merchant_id": merchant_id,
                            "platform": platform,
                            "product_id": pid,
                            "variant_id": variant_id,
                            "canonical_ref": canonical_ref,
                            "product_group_id": canonical_group_id,
                        },
                    )
                )

                seen_internal_offer_ids.add(offer_id)
                internal_summary = _build_internal_offer_summary(
                    merchant_id=str(merchant_id),
                    platform=str(platform),
                    product_payload=product_payload,
                    variant_payload=chosen_variant,
                    confidence=confidence,
                    canonical_ref=canonical_ref,
                    canonical_group_id=canonical_group_id,
                )
                internal_offers.append(internal_summary)
                resolved_target = {
                    "merchant_id": str(merchant_id),
                    "platform": str(platform),
                    "product_id": pid,
                    **({"variant_id": chosen_variant_id} if chosen_variant_id else {}),
                    **({"sku_id": _variant_sku_from_payload(chosen_variant)} if _variant_sku_from_payload(chosen_variant) else {}),
                }
                # BOOKKEEPING ONLY -- this row records what IT did; it does not decide the
                # response. `resolution_mode` documents what the RESPONSE delivered, and a
                # per-row assignment cannot answer that: rows are a loop, so the LAST row
                # silently overwrote every earlier one. A request that matched its variant
                # exactly in row 1 and substituted in row 2 reported "substitution" while
                # shipping both offers, and the reason codes from a substituting row leaked
                # onto a later row's "exact_match". The verdict is taken once, below, from
                # the offers that actually ship.
                #
                # Keyed on the BUILT summary's offer_id (not the dedupe `offer_id` above,
                # which may key on a stale variant); apply_verdicts copies every key, so it
                # survives live verification.
                requested_variant_id = _variant_ref_from_payload(exact_variant or {})
                row_substituted = bool(requested_variant_id and chosen_variant_id != requested_variant_id)
                row_codes: List[str] = []
                if row_substituted:
                    row_codes = list(
                        (exact_variant_projection or {}).get("agent_push_reason_codes") or []
                    )
                    if "requested_variant_not_servable" not in row_codes:
                        row_codes.append("requested_variant_not_servable")
                internal_offer_context[str(internal_summary.get("offer_id") or "")] = {
                    "substituted": row_substituted,
                    "substitution_reason_codes": row_codes,
                    "resolved_target": dict(resolved_target),
                }
                if len(internal_offers) >= min(3, limit):
                    break
            internal_status = "ok" if rows else "empty"
            internal_reason_code = "ok" if rows else "no_candidates"
            if not rows and internal_budget_exhausted:
                internal_status = "skipped"
                internal_reason_code = "skipped_budget_exhausted"
            elif not rows and internal_sku_scan_skipped:
                internal_status = "skipped"
                internal_reason_code = "skipped_sku_text_scan_disabled"
            _record_source(
                source="products_cache",
                status=internal_status,
                reason_code=internal_reason_code,
                source_started=internal_started,
                row_count=len(rows or []),
                query="products_cache_by_alias",
            )
        except Exception as e:
            logger.info("offers.resolve.internal.failed", extra={"error": str(e)})
            _record_source(
                source="products_cache",
                status="error",
                reason_code=_classify_db_reason_code(e),
                source_started=internal_started,
                error=type(e).__name__,
                query="products_cache_by_alias",
            )

    canonical_product: Optional[Dict[str, Any]] = None
    if canonical_member:
        canonical_product = {
            "merchant_id": str(canonical_member.get("merchant_id") or "").strip() or None,
            "platform": str(canonical_member.get("platform") or "").strip() or None,
            "product_id": str(canonical_member.get("platform_product_id") or "").strip() or None,
            "product_group_id": canonical_group_id,
        }
    elif internal_offers:
        src = (internal_offers[0].get("source") or {}) if isinstance(internal_offers[0], dict) else {}
        if isinstance(src, dict):
            canonical_product = {
                "merchant_id": src.get("merchant_id"),
                "platform": src.get("platform"),
                "product_id": src.get("product_id"),
                "product_group_id": canonical_group_id,
            }

    if not external_offers and canonical_product:
        attached_retry_started = time.perf_counter()
        try:
            retry_variant_aliases = [
                str(alias or "").strip()
                for alias in (
                    [sku_id]
                    + [
                        ((offer.get("source") or {}).get("variant_id"))
                        for offer in internal_offers
                        if isinstance(offer, dict)
                    ]
                )
                if str(alias or "").strip()
            ]
            retry_rows = await _fetch_attached_seed_rows(
                merchant_id=str(canonical_product.get("merchant_id") or "").strip() or None,
                platform=str(canonical_product.get("platform") or "").strip() or None,
                product_aliases=[str(canonical_product.get("product_id") or "").strip() or None] + product_id_aliases,
                variant_aliases=retry_variant_aliases + sku_id_aliases,
            )
            await _append_external_offers_from_seed_rows(retry_rows)
            _record_source(
                source="external_product_seeds_attached_retry",
                status="ok" if retry_rows else "empty",
                reason_code="ok" if retry_rows else "no_candidates",
                source_started=attached_retry_started,
                row_count=len(retry_rows or []),
                query="external_seed_by_canonical_attached_ref",
            )
        except Exception as e:
            logger.info("offers.resolve.external.attached_retry.failed", extra={"error": str(e)})
            _record_source(
                source="external_product_seeds_attached_retry",
                status="error",
                reason_code=_classify_db_reason_code(e),
                source_started=attached_retry_started,
                error=type(e).__name__,
                query="external_seed_by_canonical_attached_ref",
            )

    if not external_offers and internal_identity_payloads:
        identity_retry_started = time.perf_counter()
        try:
            identity_rows = await _fetch_external_seed_rows_by_internal_identity(internal_identity_payloads)
            await _append_external_offers_from_seed_rows(identity_rows)
            _record_source(
                source="external_product_seeds_identity_retry",
                status="ok" if identity_rows else "empty",
                reason_code="ok" if identity_rows else "no_candidates",
                source_started=identity_retry_started,
                row_count=len(identity_rows or []),
                query="external_seed_by_internal_identity",
            )
        except Exception as e:
            logger.info("offers.resolve.external.identity_retry.failed", extra={"error": str(e)})
            _record_source(
                source="external_product_seeds_identity_retry",
                status="error",
                reason_code=_classify_db_reason_code(e),
                source_started=identity_retry_started,
                error=type(e).__name__,
                query="external_seed_by_internal_identity",
            )

    # GROUP SIBLINGS (cross-merchant matching M2, OFFERS_RESOLVE_GROUP_SEED_SIBLINGS, default OFF).
    # The catalog arm below widens a listing id to every listing on its content_key, but sources
    # only `retailer` offers; a brand's offer reaches this answer through the SEED lane, which
    # resolves the ONE row the caller named. So a retailer listing's id returned the retailer
    # siblings and no brand. For a RESOLVED group only (`_fetch_resolved_group`: listings proven to
    # be the same item), this runs the seed lane's own lookups for the other resolved listings and
    # hands the rows to the SAME `_append_external_offers_from_seed_rows`, so each faces every gate a
    # direct seed does. An unresolved group -- a brand+title collision -- is answered as before.
    _group_mode = False
    _resolved_product_keys: set = set()
    _matched_catalog_offers: set = set()
    _matched_seeds: Dict[str, set] = {}
    _seed_variants_now: Dict[str, List[Dict[str, Any]]] = {}
    _catalog_sku_keys: Dict[str, Optional[str]] = {}
    _defaulted_currency_ids: set = set()
    # Read ONCE per request: "on" runs the lane below; "shadow" answers exactly as "off" and, for a
    # resolved group only, works out the group answer AFTER this response is built
    # (`_schedule_group_shadow`, at the return). `_shadow_cks` collects the content keys this
    # request's own reads already named, so the shadow's resolved-group gate costs no query.
    _group_flag = _group_seed_siblings_mode()
    _shadow_cks: set = set()
    # The group's resolution as read here, for the catalog arm's resolved-only mode to reuse (same
    # aliases: this lane runs only without a merchant scope, the one case the arm adds a listing key).
    # Read FIRST and kept even when the seed read after it fails; when the resolution read itself
    # failed, `_group_read_failed` tells the arm not to spend a second budget reading it again.
    _group_read: Optional[Dict[str, Any]] = None
    _group_read_failed = False
    if _group_flag == "on" and not merchant_scope:
        sibling_started = time.perf_counter()
        sibling_deadline = sibling_started + OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS
        _group_aliases = [a for a in (product_id_aliases + sku_id_aliases) if a]
        try:
            _group_read_failed = True
            _group_read = await _read_resolved_members(database, aliases=_group_aliases, deadline=sibling_deadline)
            _group_read_failed = False
            group = await _fetch_resolved_group(
                database,
                aliases=_group_aliases,
                market_hint=market_hint,
                deadline=sibling_deadline,
                resolution=_group_read,
            )
            _group_mode = len(group["resolved"]) >= 2
            if _group_mode:
                _resolved_product_keys = {str(m["product_key"]) for m in group["resolved"]}
                _matched_catalog_offers = set(group["matched_offers"])
                _matched_seeds = dict(group["matched_seeds"])
                # Each seed's stored variants NOW: a seed matched as a whole (variant_id null) stays
                # comparable only while it is still one sellable unit, and a named match is read
                # against the stored entry under every spelling the seed lane reads.
                _seed_variants_now = {
                    str(r.get("id") or ""): _seed_variants(_ensure_seed_data_obj(r.get("seed_data")))
                    for r in group["rows"]
                }
                held_hosts: set = set()
                for prior in external_offers:
                    held_hosts |= _offer_hosts(prior)
                to_gate, skipped = _sibling_rows_to_gate(
                    group["rows"], considered=_considered_seed_ids, held_hosts=held_hosts,
                )
                prior_count = len(external_offers)
                await _append_external_offers_from_seed_rows(to_gate, sibling=True, deadline=sibling_deadline)
                deduped = _dedupe_sibling_offers_by_host(external_offers, prior_count)
                _record_source(
                    source="external_product_seeds_group_siblings",
                    status="ok" if to_gate else "empty",
                    reason_code="ok" if to_gate else "no_candidates",
                    source_started=sibling_started,
                    row_count=len(group["rows"]),
                    query="external_seed_by_resolved_group",
                    extra={"members": len(group["members"]), "resolved": len(group["resolved"]),
                           "gated": len(to_gate), "skipped": skipped, "deduped": deduped,
                           "emitted": len(external_offers) - prior_count,
                           **({"no_named_variant": _sibling_lane["no_named_variant"]}
                              if _sibling_lane["no_named_variant"] else {}),
                           **({"deadline_hit": True} if _sibling_lane["deadline_hit"] else {})},
                )
        except Exception as e:
            logger.info("offers.resolve.external.group_siblings.failed", extra={"error": str(e)})
            _record_source(
                source="external_product_seeds_group_siblings",
                status="error",
                reason_code=_classify_db_reason_code(e),
                source_started=sibling_started,
                error=type(e).__name__,
                query="external_seed_by_resolved_group",
            )

    # CATALOG OFFERS — the third source, and the one that holds the retailer competition.
    #
    # WHAT WAS DARK. This handler sources internal offers from `products_cache` and external
    # offers from `external_product_seeds`, and reads `catalog_offers` nowhere. Measured in prod
    # 2026-09-06: `catalog_offers` held 13,151 priced offers over 137 merchants — 1,246 of them
    # `offer_type='retailer'` across 14 retailers, on 729 products with more than one seller — and
    # `get_offers` returned a retailer for exactly none of them. `products_cache` had 24 unexpired
    # rows against 15,419 catalog products, so the internal path can resolve ~0.2% of the index and
    # the seed path only reaches products that were mirrored from a seed. Everything the
    # `attach_retailer_offer.py` lane has ever written was invisible to an agent.
    #
    # WHY HERE AND WHY GATED. Only when nothing else resolved. That is deliberate and it is what
    # makes this safe to ship: it cannot reorder, dedupe against, or otherwise change ANY response
    # that is non-empty today. The seed lane already emits the brand-direct destination for
    # mirrored products, and merging the two sources needs a destination-host dedupe that is its
    # own change.
    #
    # IDENTITY. The catalog already carries the identity the agent actually holds —
    # `search_catalog` hands out `pivota_signature_id`, and `resolved_target` is built ONLY from a
    # `products_cache` row (it stays None on every external-only answer by contract), so a catalog
    # match must not try to populate it. It reports itself through `mapping.candidates` and
    # `metadata.sources` instead, and ships `purchase_route="affiliate_outbound"` so the
    # reconciliation below lands on `external_only` — no new `resolution_mode` literal, which
    # tests/test_offers_resolve.py::test_every_resolution_mode_assignment_is_in_the_vocabulary
    # AST-walks this function to forbid.
    #
    # DESTINATION, not the view. `agent_pdp_view.offers` looks like the obvious source and is the
    # wrong one: its `url` comes from a per-merchant map built only from `catalog_products` rows in
    # the content_key cluster, and a retailer owns no product row — so the view carries `url: None`
    # for precisely the offers worth showing. `catalog_offers` has the real destination, written by
    # the attach lane into `offer_payload->>'destination_url'` with `source_ref` as its twin.
    #
    # SHAPE. `offerToSignal` in the gateway reads TOP-LEVEL `merchant_id` / `merchant_name` /
    # `availability` / `url`; the other two lanes here emit `seller` / `in_stock` /
    # `source.merchant_id`, so their offers reach an agent unable to name the merchant. This arm
    # emits both spellings. Fixing the other two lanes is a separate change and is why an offer
    # here carries `seller` as well.
    # UNGATED, and deduped on destination host.
    #
    # The first cut of this arm ran only when nothing else resolved, which made it safe to ship
    # and nearly inert: measured 2026-09-06, 1,124 products carry an unsuppressed retailer offer
    # and 1,110 of them are ALSO seeded, so the gate left it serving about 14. The competition
    # worth showing — a StyleKorean price beside the brand's own — lives on exactly the products
    # the gate excluded.
    #
    # WHAT THE DEDUPE IS FOR, and what it must NOT eat. `external_offer_dual_write` writes some
    # destinations into both stores, so the same retailer can arrive twice: measured over 400
    # product/offer/seed triples, 19 shared a destination host. The other 381 are the case we are
    # here for — offer host `stylekorean.com` beside seed host `rovectin.com` is two real sellers,
    # not a duplicate. So the key is the DESTINATION HOST, not the product: same host means we
    # would send the buyer to the same place twice.
    catalog_started = time.perf_counter()
    _arm_shadow_snap: Optional[Dict[str, Any]] = None
    try:
        ident_aliases = [a for a in (product_id_aliases + sku_id_aliases) if a]
        # THE LISTING A MERCHANT-SCOPED CALL NAMES. Search hands out `canonical_product_ref` as
        # (merchant_id, product_id = the listing's source_product_id), and the statement below matches
        # only a signature, content_key or product_key, so that ref found no catalog offer. The one
        # listing it names joins by its product_key; none or several add nothing. Never raises.
        # PRODUCT refs only (a sku alias is a variant id, never a listing's source id), and not for a
        # signature or content key, which the statement already matches and no source id can equal.
        listing_refs = [a for a in product_id_aliases if not _is_signature_or_content_key_ref(a)]
        if merchant_scope and listing_refs and not cohort_a_exact_referrals:
            listing_key = await _merchant_scoped_listing_product_key(
                database, merchant_id=merchant_scope, aliases=listing_refs,
            )
            if listing_key and listing_key not in ident_aliases:
                ident_aliases.append(listing_key)
        catalog_rows = []
        supplemental_exact_offer_ids = set()
        # FRESH PRICE FIRST, in a merged group only (see `_catalog_price_freshness_sql`): empty
        # fragments and no extra bind otherwise, so every other statement is the one main sends.
        _price_select, _price_order, _price_params = (
            await _catalog_price_freshness_sql() if _group_mode else ("", "", {})
        )
        if _group_mode:
            # The offer's SKU, so a verdict's (offer_id, sku_key) pair can be checked whole.
            _price_select += "\n                           o.sku_key AS sku_key,"
        # RESOLVED SIBLINGS ONLY (OFFERS_CATALOG_ARM_RESOLVED_ONLY, ADR-032 M11 item 1): the listings
        # the call named plus the RESOLVED members of their content_key. `on` reads the resolution
        # here (inherent: the statement binds it); an unread one is an empty set = fail closed to the
        # named listings. `shadow` reads NOTHING on the request path: the statement is the off one,
        # and the count runs after the response (`_schedule_catalog_arm_shadow`, at the return).
        _arm_mode = _catalog_arm_resolved_only_mode()
        _arm_resolved: Optional[set] = None
        _arm_note: Dict[str, Any] = {}
        _arm_active = _arm_mode != "off" and bool(ident_aliases) and not cohort_a_exact_referrals
        if _arm_active:
            _arm_note["resolved_only"] = _arm_mode
        if _arm_active and _arm_mode == "on":
            try:
                read = _group_read
                if read is None:
                    if _group_read_failed:
                        # The group lane's read of this same resolution failed: no second budget.
                        raise RuntimeError("group lane resolution read failed")
                    read = await _read_resolved_members(
                        database, aliases=ident_aliases,
                        deadline=time.perf_counter() + OFFERS_CATALOG_ARM_RESOLUTION_BUDGET_SECONDS,
                    )
                _arm_resolved = {str(m.get("product_key")) for m in read["resolved"]}
                _arm_note["resolved"] = len(_arm_resolved)
                if read.get("proposals_unread"):
                    _arm_note["resolution"] = "proposals_unread"
                if _group_flag == "shadow":
                    _shadow_cks.update(str(m.get("content_key") or "") for m in read["members"])
            except Exception as e:  # noqa: BLE001 -- unread resolution: the named listings only
                logger.info("offers.resolve.catalog_offers.resolution_unread", extra={"error": type(e).__name__})
                _arm_resolved = set()
                _arm_note["resolution"] = "unread"
        _arm_resolved_only = _arm_resolved is not None  # only `on` reads a resolution here
        if cohort_a_exact_referrals:
            # The product-grain statement can rank another shade before the caller's limit.
            catalog_rows = await exact_retailer_shades.read_offers(
                database, sku_id, timeout=min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0),
                cohort=exact_retailer_cohort,
            )
        elif ident_aliases:
            # A failed generic lookup raises for every cohort: swallowing it would answer with the
            # exact rows alone and silently drop every other seller.
            catalog_rows = await asyncio.wait_for(
                database.fetch_all(
                    # The statement text is built by `_catalog_offers_statement`, which the group
                    # shadow (`_group_shadow_answer`) sends too: one statement, never two copies.
                    _catalog_offers_statement(_price_select, _price_order, resolved_only=_arm_resolved_only),
                    {"aliases": ident_aliases, "limit": max(limit, 1),
                     "market": market_hint,
                     "buyer_currency": _declared_buyer_currency(market_hint),
                     "unavailable": _catalog_unavailable_spellings(),
                     # An empty list matches nothing (Postgres takes `= ANY` of an empty text[] bind).
                     **({"resolved_keys": sorted(_arm_resolved)} if _arm_resolved_only else {}),
                     **_price_params},
                ),
                timeout=min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0),
            )
            if _group_flag == "shadow":
                _shadow_cks.update(str(_row_to_dict(row).get("content_key") or "") for row in catalog_rows or [])
            # SHADOW: what the off statement read, for the count after the response. The statement's
            # rows only: the exact-shade rows merged below serve whatever the flag says.
            if _arm_active and _arm_mode == "shadow" and catalog_rows:
                _arm_shadow_snap = {
                    "product_id": product_id, "sku_id": sku_id, "market": market_hint,
                    "aliases": list(ident_aliases),
                    "row_keys": [str(_row_to_dict(row).get("product_key") or "") for row in catalog_rows],
                }
        if exact_retailer_cohort is not None and not cohort_a_exact_referrals:
            try:
                exact_rows = await exact_retailer_shades.read_offers(
                    database, sku_id, timeout=min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0),
                    cohort=exact_retailer_cohort,
                )
            except Exception:
                logger.warning("Supplemental exact retailer offer lookup failed", exc_info=True)
            else:
                supplemental_exact_offer_ids = {row["offer_id"] for row in exact_rows}
                catalog_rows = [*exact_rows, *(catalog_rows or [])]

        # Hosts the seed lane already claimed. Read from `source`, which carries the raw
        # destination — `affiliate_url` is a signed /r link and every one of them shares OUR
        # host, so comparing those would collapse every offer into one.
        #
        # THREE KEYS ON PURPOSE, and they are redundant on a row that has all three: a seed
        # may carry `domain` without a usable url, or a url without `domain`. Removing either
        # source alone leaves the dedupe working (neither mutant dies); removing BOTH lets a
        # duplicate through. Noted because one of them otherwise reads as dead code.
        seen_hosts = set()
        for prior in external_offers:
            src = prior.get("source") or {}
            for key in ("canonical_url", "destination_url"):
                h = _offer_destination_host(src.get(key))
                if h:
                    seen_hosts.add(h)
            domain_host = _offer_destination_host(f"https://{src.get('domain')}"
                                                  if src.get("domain") else None)
            if domain_host:
                seen_hosts.add(domain_host)

        unattributed = 0
        deduped = 0
        for row in catalog_rows or []:
            r = dict(row)
            supplemental_exact_referral = r.get("offer_id") in supplemental_exact_offer_ids
            exact_referral = cohort_a_exact_referrals or supplemental_exact_referral
            destination = str(r.get("destination_url") or "").strip()
            if not destination.startswith(("http://", "https://")):
                continue
            dest_host = _offer_destination_host(destination)
            if dest_host and dest_host in seen_hosts:
                deduped += 1
                continue
            if dest_host:
                seen_hosts.add(dest_host)
            offer_merchant = str(r.get("merchant_id") or "").strip() or None

            # ATTRIBUTED when we can, VISIBLE either way. The outbound allowlist is empty in
            # every market today (measured 2026-09-06), and an empty allowlist means allow-all
            # — so this should mint a signed /r link. If it ever cannot, the offer still ships
            # with its plain destination and the shortfall is COUNTED into the source entry,
            # because the failure this system keeps producing is a silent zero that reads as
            # "nothing matched".
            redirect_url = await _make_external_redirect_url(
                market=market_hint or "US",
                market_observed=request_market_observed(observed_market_hint),
                tool=tool_hint or "offers.resolve",
                destination_url=destination,
                utm_template=None,
                ctx={
                    "eventType": "outbound_opened",
                    "source": "offers.resolve.catalog_offer",
                    "offerId": str(r.get("offer_id") or ""),
                    **({"productId": product_id} if product_id else {}),
                    **({VARIANT_DECLINE_KEY: VARIANT_NOT_NAMED} if exact_referral else {}),
                    **({
                        "canonicalNativeVariantId": r["variant_id"], "retailerNativeVariantId": r["retailer_variant_id"],
                    } if supplemental_exact_referral else {}),
                },
                merchant_id=offer_merchant,
                product_id=str(r.get("product_key") or "") or None,
                variant_id=None,
                # The retailer's own page, never a Shopify cart permalink: this lane has no
                # merchant-issued variant id it could justify, and the parameter has no default
                # precisely so a caller must say so explicitly.
                cart_variant_id=None,
                seller_ref=offer_merchant,
                seed_kind="retailer_offer",
                issued_clicks=_issued_clicks,
            )
            if not redirect_url:
                unattributed += 1
                if supplemental_exact_referral:
                    continue

            if _group_mode:
                _catalog_sku_keys[f"of:catalog_offer:{r.get('offer_id')}"] = r.get("sku_key")
            if _group_mode and not str(r.get("currency") or "").strip():
                # The row states no currency, so none ships below: no best price on it.
                _defaulted_currency_ids.add(f"of:catalog_offer:{r.get('offer_id')}")
            offer = _catalog_offer_entry(r, group_mode=_group_mode or exact_referral,
                                         redirect_url=redirect_url)
            if exact_referral:
                offer["confidence"] = 1.0
                offer["cart_prefilled"] = False
                offer["source"].update(
                    variant_match="exact", variant_id=r["variant_id"], retailer_variant_id=r["retailer_variant_id"],
                )
            external_offers.append(offer)
            if catalog_rows:
                mapping_candidates.append(
                    _conf(
                        "catalog_offer",
                        0.8,
                        "matched_canonical_identity",
                        {"product_key": str(r.get("product_key") or "")},
                    )
                )

        _record_source(
            source="catalog_offers",
            status="ok" if catalog_rows else "empty",
            reason_code="ok" if catalog_rows else "no_candidates",
            source_started=catalog_started,
            row_count=len(catalog_rows or []),
            query="catalog_offers_by_canonical_identity",
            # `row_count` is what the QUERY found; `emitted` is what this arm actually
            # appended. Reporting only the former let a fully-truncated arm read as
            # "ok, row_count=1" while the buyer saw nothing from it.
            extra={**{k: v for k, v in
                      (("unattributed", unattributed), ("deduped", deduped),
                       ("emitted", len(catalog_rows or []) - deduped)) if v},
                   **_arm_note} or None,
        )
    except Exception as e:
        logger.info("offers.resolve.catalog_offers.failed", extra={"error": str(e)})
        _record_source(
            source="catalog_offers",
            status="error",
            reason_code=_classify_db_reason_code(e),
            source_started=catalog_started,
            error=type(e).__name__,
            query="catalog_offers_by_canonical_identity",
        )

    if _group_mode:
        _mark_price_stale(external_offers)
    # T2-4 (decision #3 — index neutrality): rank internal (buy-here) and external (referred)
    # offers MERIT-FIRST in one list, never by integration status (was: internal-first block).
    offers = _rank_offers_merit_first(internal_offers + external_offers)
    # FLAGGED OFFERS LAST. One flagged `requires_live_verification` is served only if the caller's live
    # read verifies it, and not every store can be read: ahead of a fresh offer it could take the slot
    # that fresh offer would have filled and leave the buyer nothing (review of #2629). Stable, so
    # the merit order holds within each half.
    offers = [o for o in offers if not o.get("requires_live_verification")] + [
        o for o in offers if o.get("requires_live_verification")
    ]
    # THE BUYER'S CURRENCY, BEFORE THE CUT. With a declared market, an offer priced in another
    # currency (a GBP or KRW seed, an SGD sibling) is not an offer this buyer can take at that
    # price, and ranking compares raw amounts across currencies. Filtering after `limit` let
    # foreign rows take the slots and left the buyer fewer offers than exist; the gateway filters
    # its projection too (PIVOTA-Agent#2435) but can only see what survived this cut. An offer
    # with no currency is withheld under a declared market, as the gateway does. No market
    # declared: nothing changes. A market the registry does not list: nothing changes either --
    # that is not this filter's question (see market_registry).
    offers, buyer_currency_filtered = _offers_in_buyer_currency(offers, market_hint)
    for _code, _n in _buyer_currency_dropped.items():
        buyer_currency_filtered[_code] = buyer_currency_filtered.get(_code, 0) + _n
    # HOST-DIVERSE, not merely top-N — see _host_diverse_head. A plain [:limit] lets one seller's
    # variant fan-out truncate away every competing merchant, which is the one thing this op is for.
    # Fresh offers fill the head first; FLAGGED ones (served only if the caller's live read verifies
    # them) only fill what is left -- the head's one-per-host pass would otherwise let a flagged
    # offer on a new host take a second fresh offer's slot (review round 2 of #2629).
    _fresh = [o for o in offers if not o.get("requires_live_verification")]
    _flagged = [o for o in offers if o.get("requires_live_verification")]
    if _group_mode:
        # A MERGED GROUP RANKS FRESH PRICES FIRST: a `price_stale` offer (a catalog price never
        # read, or read over 7 days ago) keeps its place in the list, behind every fresh one.
        _fresh = [o for o in _fresh if not o.get("price_stale")] + [o for o in _fresh if o.get("price_stale")]
    offers = _host_diverse_head(_fresh, limit)
    if _flagged and len(offers) < limit:
        offers = offers + _host_diverse_head(_flagged, limit - len(offers))

    # LIVE VERIFICATION (audit item 6). Ranking decides WHICH offers we would hand over; this
    # decides whether the top few are still true. It runs AFTER the truncation on purpose — the
    # 1.5s budget is per turn, so verifying anything the caller will not see spends it for nothing.
    #
    # Default OFF, and DOUBLY so since review: this comment used to say the egress went out "on
    # the shared crawl NAT IP", which was the reverse of the truth and read as an all-clear. This
    # code runs in `web`, `web` is on the `default` subnet, and that subnet's NAT holds
    # 8.231.167.230 — the address payment partners allowlist. `_host_diverse_head` above
    # guarantees the offers are on DISTINCT hosts, and each one costs a robots.txt plus a
    # /meta.json, so arming this alone put the exact ~50-requests-over-37-Cloudflare-domains
    # pattern that trips a 15-minute IP-level block onto the payment address.
    #
    # So `verify_offers` is now fenced by default too: `LIVE_OFFER_VERIFICATION_ENABLED` turns the
    # lane on, and `LIVE_OFFER_VERIFICATION_ALLOW_REQUEST_PATH_EGRESS` is what lets it leave the
    # process. Both are needed, deliberately.
    #
    # Failure here must never cost the turn: a verifier that raised would turn the 31.1%
    # wrong-spec problem into a 100% no-answer problem, which is strictly worse.
    if live_offer_verification.is_enabled() and offers:
        try:
            verdicts = await live_offer_verification.verify_offers(offers)
            offers = live_offer_verification.apply_verdicts(offers, verdicts)
        except Exception as exc:  # noqa: BLE001
            logger.warning("live offer verification failed; serving unverified: %s", exc)
    if _group_mode:
        # FRESH AHEAD OF STALE in what ships (contract line 5): the host-diverse head can lift a stale
        # offer on a new host above a fresh second offer of a held one, and verification reorders.
        offers = [o for o in offers if not o.get("price_stale")] + [o for o in offers if o.get("price_stale")]

    # ADR-025 D1: record the click ids of the links this response ACTUALLY hands out, with the
    # agent they were issued to. Here, after every lane (including the retry lanes and the
    # catalog arm) and after ranking, the `limit` cut and live verification, so a link that was
    # minted and then dropped is never recorded as issued.
    # FAIL OPEN: a failed write is logged and the links are served anyway; losing a click record
    # must never take down search. `/r` still records a click on a link whose issue was lost (as
    # a legacy row, issued_at NULL), so the funnel under-counts issues, never clicks.
    #
    # A LIVE-VERIFICATION SECOND PASS issues only what the gateway can adopt from it. The gateway
    # re-asks with `live_verifications` and takes ONLY the offers this answer unlocked (they carry
    # `live_verification`); every other link in the answer is never handed to anyone, so recording it
    # as issued would be a phantom row. And a dry run (the gateway's shadow mode) adopts nothing.
    # Keyed on tokens SENT, not accepted: when none is accepted (no secret mid-rollout, a rotation
    # mismatch, expiry, a host/market/currency mismatch) the gateway serves its FIRST pass, so not one
    # link of this answer is handed out. (In `on` mode each adopted offer still leaves one first-pass
    # issued row whose link was replaced: inherent to the two-pass design.)
    if _live_dry_run or _synthetic:
        _issuable_offers: List[Dict[str, Any]] = []
    elif _live_assertions.entries:
        _issuable_offers = [o for o in offers if isinstance(o, dict) and o.get("live_verification")]
    else:
        _issuable_offers = offers
    await _issue_served_clicks(_issued_clicks, _issuable_offers, caller_api_key, caller_assertion)
    # BEST PRICE in a resolved group: the COMPARABLE set (`_price_comparable_offers`), each member
    # marked `price_comparable: true`, and the cheapest of it. Nothing marked outside a group.
    _best_price = None
    if _group_mode:
        _comparable = _price_comparable_offers(
            offers, market_hint=market_hint, named_variant=bool(sku_id),
            resolved_product_keys=_resolved_product_keys,
            matched_catalog_offers=_matched_catalog_offers, catalog_sku_keys=_catalog_sku_keys,
            matched_seeds=_matched_seeds, seed_variants=_seed_variants_now,
            defaulted_currency_ids=_defaulted_currency_ids,
        )
        for _offer in _comparable:
            _offer["price_comparable"] = True
        _best_price = _best_price_of(offers, _comparable)

    # RECONCILE resolution_mode AGAINST WHAT ACTUALLY SHIPS. Everything above describes
    # what we RESOLVED; `offers` is what the caller RECEIVES, and the two diverge twice:
    #
    #   1. ranking truncates to `limit`;
    #   2. live_offer_verification.apply_verdicts DROPS every offer it proved GONE, and
    #      it can drop all of them.
    #
    # #1907 stamped "external_only" ABOVE this block, so a response whose external offers
    # were all verified-away announced "external_only" over offers_count=0. That is latent
    # only because LIVE_OFFER_VERIFICATION_ENABLED defaults OFF; arming the flag would have
    # made it live. Deriving from `offers` here is what makes the flag safe to arm.
    #
    # Partitioned on purchase_route, the same discriminator _rank_offers_merit_first uses.
    shipped_internal = [
        offer
        for offer in offers
        if isinstance(offer, dict) and str(offer.get("purchase_route") or "") == "internal_checkout"
    ]
    shipped_internal_count = len(shipped_internal)
    shipped_external_count = len(offers) - shipped_internal_count

    # The three branches are exhaustive and mutually exclusive, and each one assigns the whole
    # trio (resolution_mode, resolved_target, substitution_reason_codes) so no branch can
    # inherit a field from another. Two of those assignments are provably redundant today --
    # `substitution_reason_codes` is written nowhere else, so clearing it on the exact_match
    # branch is a dead store and a mutant of it survives the suite. They are kept because
    # "every branch states the whole answer" is what stops the next edit from reintroducing
    # exactly the leak this block was written to fix; they are not load-bearing now.
    if not offers:
        # Nothing serves. True whatever we matched upstream -- a match whose only offer was
        # dropped is not a match the caller can act on.
        resolution_mode = "not_servable"
        resolved_target = None
        substitution_reason_codes = []
    elif not shipped_internal:
        # Only referred offers survived. Also catches "internal resolved but every internal
        # offer was truncated away or verified away", which the old pre-verification stamp
        # could not see. resolved_target is cleared to match: nothing internal reached the
        # caller, so a target left over from a candidate that did not ship would describe a
        # resolution this response does not contain -- which is what the vocabulary above
        # promises never happens ("external_only ... resolved_target stays None").
        resolution_mode = "external_only"
        resolved_target = None
        substitution_reason_codes = []
    else:
        # BEST WINS, NOT LAST WINS. If ANY shipped internal offer carries the variant the
        # caller asked for, this response did match exactly -- regardless of what some other
        # row did. Only when no shipped offer satisfied the request is it a substitution, and
        # then the reason codes come from the offer we actually name in resolved_target rather
        # than from whichever row happened to run last.
        exact_offer = next(
            (
                offer
                for offer in shipped_internal
                if not (
                    internal_offer_context.get(str(offer.get("offer_id") or "")) or {}
                ).get("substituted")
            ),
            None,
        )
        chosen_offer = exact_offer if exact_offer is not None else shipped_internal[0]
        chosen_context = internal_offer_context.get(str(chosen_offer.get("offer_id") or "")) or {}
        if chosen_context.get("resolved_target"):
            resolved_target = dict(chosen_context["resolved_target"])
        if exact_offer is not None:
            resolution_mode = "exact_match"
            substitution_reason_codes = []
        else:
            resolution_mode = "same_product_substitution"
            substitution_reason_codes = list(chosen_context.get("substitution_reason_codes") or [])

    # ADR-009 ratified decision 1 (no-fallback): canonical_ref is pg-keyed or
    # ABSENT — never a merchant-scoped `pc:{merchant}:{platform}:{pid}`
    # substitute. The internal build above only ever stamps a `pg:…`
    # source.canonical_ref (or None), so propagating it here cannot resurrect
    # the removed `pc:` crutch.
    canonical_ref: Optional[str] = None
    if canonical_group_id:
        canonical_ref = f"pg:{canonical_group_id}"
    elif internal_offers:
        src = (internal_offers[0].get("source") or {}) if isinstance(internal_offers[0], dict) else {}
        if isinstance(src, dict) and src.get("canonical_ref"):
            canonical_ref = str(src.get("canonical_ref"))

    if canonical_product is None and canonical_member:
        canonical_product = {
            "merchant_id": str(canonical_member.get("merchant_id") or "").strip() or None,
            "platform": str(canonical_member.get("platform") or "").strip() or None,
            "product_id": str(canonical_member.get("platform_product_id") or "").strip() or None,
            "product_group_id": canonical_group_id,
        }
    elif canonical_product is None and internal_offers:
        src = (internal_offers[0].get("source") or {}) if isinstance(internal_offers[0], dict) else {}
        if isinstance(src, dict):
            canonical_product = {
                "merchant_id": src.get("merchant_id"),
                "platform": src.get("platform"),
                "product_id": src.get("product_id"),
                "product_group_id": canonical_group_id,
            }

    failure_breakdown = {
        str(s.get("source")): str(s.get("reason_code"))
        for s in source_status
        if str(s.get("status")) == "error"
    }
    cache_failed = any(
        str(s.get("status")) == "error" and str(s.get("source")).startswith("products_cache")
        for s in source_status
    )
    if offers:
        reason_code = "OK"
        reason = "resolved"
    elif strict_serving_mode and exact_target_matched:
        reason_code = "NOT_SERVABLE"
        reason = "not_servable"
    elif cache_failed:
        reason_code = "DB_ERROR"
        reason = "products_cache_failed"
    elif any(str(s.get("reason_code")) == "upstream_timeout" for s in source_status):
        reason_code = "UPSTREAM_TIMEOUT"
        reason = "search_timeout"
    elif failure_breakdown:
        first_detail = next(iter(failure_breakdown.values()))
        reason_code = _public_reason_code(first_detail)
        reason = "offers_unavailable"
    else:
        reason_code = "NO_CANDIDATES"
        reason = "no_candidates"
    latency_ms = int((time.perf_counter() - started) * 1000)

    _coverage = preflight_coverage_fields(_preflight_stats)
    # The values ride in the MESSAGE as well as in `extra`: no formatter in this repo renders
    # `extra`, so a record carrying them only there prints as the bare string
    # "offers.resolve.summary". See preflight_coverage_fields' NOTE ON OBSERVABILITY.
    # #2151: the hand-over counters are emitted whether or not the preflight ran, and
    # whether or not anything resolved. They are the answer to "why is the preflight
    # denominator what it is", and on a corpus where most seeds have no merchant-issued
    # identity at all, the REFUSAL counts are the informative half.
    _handover_fields = handover_coverage_fields(_handover_resolver.stats)
    _summary_msg = "offers.resolve.summary" + (
        " preflight mode=%s gated=%d carts_built=%d asked=%d memo_hits=%d"
        " skipped_by_budget=%d degraded_to_referral=%d answered_fraction=%.3f" % (
            _coverage["preflight_mode"], _coverage["preflight_gated"],
            _coverage["preflight_carts_built"],
            _coverage["preflight_asked"], _coverage["preflight_memo_hits"],
            _coverage["preflight_skipped_by_budget"],
            _coverage["preflight_degraded_to_referral"],
            _coverage["preflight_answered_fraction"],
        ) if _coverage else ""
    ) + handover_coverage_message(_handover_fields) + (
        " purchasability asked=%d declined=%d" % (
            _cart_purchasability.stats["asked"], _cart_purchasability.stats["declined"],
        ) if _cart_purchasability.stats["declined"] or _cart_purchasability.stats["asked"] else ""
    ) + (
        " stock_declined=%d" % _stock_stats["declined"] if _stock_stats["declined"] else ""
    ) + (
        " variant_declined=%d" % _variant_stats["declined"] if _variant_stats["declined"] else ""
    )
    logger.info(
        _summary_msg,
        extra={
            "event": "offers.resolve.summary",
            "product_id": product_id,
            "sku_id": sku_id,
            "merchant_scope": merchant_scope,
            "offers_count": len(offers),
            "reason_code": reason_code,
            "reason": reason,
            "latency_ms": latency_ms,
            "sources": source_status,
            "canonical_ref": canonical_ref,
            # READ the counters. Without this they are increments with no reads — the round-3
            # finding. Folded into THIS record rather than a second line so coverage carries
            # the request's identity, mode and latency alongside it.
            **_coverage,
            **_handover_fields,
        },
    )
    if _live_assertions.entries:
        # `utils.logger` ("pivota"): a plain module logger's INFO never reaches prod logs.
        from utils.logger import logger as _pivota_logger

        _pivota_logger.info(
            "offers_resolve_live_verification_assertions %s",
            json.dumps(
                {"product_id": product_id, "sku_id": sku_id, "market": market_hint,
                 **_live_assertions.counts()},
                sort_keys=True,
            ),
        )

    _response = {
        "status": "success",
        "input": {"product_id": product_id, "sku_id": sku_id},
        "commerce_surface": commerce_surface,
        "resolution_mode": resolution_mode,
        "requested_target": requested_target,
        "resolved_target": resolved_target,
        "substitution_reason_codes": substitution_reason_codes,
        "offers": offers,
        "offers_count": len(offers),
        **({"best_price_offer_id": _best_price["offer_id"]} if _group_mode else {}),
        **({"canonical_product_ref": canonical_ref} if canonical_ref else {}),
        "mapping": {
            "canonical_ref": canonical_ref,
            "canonical_product_group_id": canonical_group_id,
            # ADR-009 decision 1: observable honest-absent state. `resolved`
            # when the offer keyed on a product_group_id; `no_canonical_identity`
            # when the product has no pg yet (store-less / thin, pg-NULL) — an
            # explicit reason, NOT a silent content_key/`pc:` substitution.
            "canonical_identity_status": (
                "resolved" if canonical_ref else "no_canonical_identity"
            ),
            "canonical_product": canonical_product,
            "requested_target": requested_target,
            "resolved_target": resolved_target,
            "resolution_mode": resolution_mode,
            "substitution_reason_codes": substitution_reason_codes,
            "candidates": mapping_candidates[:50],
        },
        "metadata": {
            "source": "offers.resolve",
            "commerce_surface": commerce_surface,
            # Counted from what SHIPPED, not from the pre-ranking/pre-verification
            # candidate lists. Sourced from `external_offers`/`internal_offers` these
            # could read true over an empty `offers` -- truncation or a GONE verdict
            # removes the offer but not the candidate it came from.
            "has_external": bool(shipped_external_count),
            "has_internal": bool(shipped_internal_count),
            "merchant_scope": merchant_scope,
            "reason_code": reason_code,
            "reason": reason,
            "latency_ms": latency_ms,
            "sources": source_status,
            "failure_breakdown": failure_breakdown,
            "requested_target": requested_target,
            "resolved_target": resolved_target,
            "resolution_mode": resolution_mode,
            "substitution_reason_codes": substitution_reason_codes,
            "servable_reason_codes": surface_not_servable_reason_codes,
            **(
                {"buyer_currency_filtered": buyer_currency_filtered}
                if buyer_currency_filtered
                else {}
            ),
            **({"best_price": _best_price} if _group_mode else {}),
            # Opted-in callers only: how many freshness-gated seeds (and their offers) came back
            # flagged `requires_live_verification` instead of being dropped.
            **(
                {"live_verification_returned": _live_verification_returned_of(offers)}
                if _live_verification_opt_in
                else {}
            ),
            # Callers that sent gateway live verifications: what became of each.
            **(
                {"live_verification_assertions": _live_assertions.public_counts()}
                if _live_assertions.entries
                else {}
            ),
        },
    }
    # GROUP SHADOW (OFFERS_RESOLVE_GROUP_SEED_SIBLINGS=shadow). `_response` is the off answer and is
    # returned untouched. This only SCHEDULES: the work runs after the response has been sent, on a
    # connection of its own (`_run_group_shadow`), and a request whose content keys name no resolved
    # group schedules nothing and sends no query. The GROUP lane never widens a merchant-scoped call
    # (the catalog-offers arm's merchant listing lookup is a separate thing), so it has no group
    # answer to compare.
    if _group_flag == "shadow" and not merchant_scope:
        _schedule_group_shadow(
            background_tasks,
            product_id=product_id,
            sku_id=sku_id,
            market_hint=market_hint,
            limit=limit,
            aliases=[a for a in (product_id_aliases + sku_id_aliases) if a],
            content_keys=_shadow_cks,
            served=offers,
            internal=internal_offers,
            external=external_offers,
            considered_seed_ids=_considered_seed_ids,
        )
    # CATALOG ARM SHADOW (OFFERS_CATALOG_ARM_RESOLVED_ONLY=shadow): the same deal -- the response is the
    # off answer, untouched; this only schedules the count, which runs after it has been sent.
    if _arm_shadow_snap is not None:
        _schedule_catalog_arm_shadow(background_tasks, _arm_shadow_snap)
    return _response


class ProductRef(BaseModel):
    merchant_id: str
    product_id: str


class GetProductDetailPayload(BaseModel):
    product: ProductRef


class GetReviewSummaryPayload(BaseModel):
    sku: ReviewsSkuRef


class ListSkuReviewsFilters(BaseModel):
    featured_only: bool = False
    has_media: bool = False
    rating: Optional[int] = None  # 1..5
    limit: int = 20
    cursor: Optional[str] = None


class ListSkuReviewsPayload(BaseModel):
    sku: ReviewsSkuRef
    filters: Optional[ListSkuReviewsFilters] = None


class ListGroupReviewsFilters(BaseModel):
    merchant_ids: Optional[List[str]] = None
    featured_only: bool = False
    has_media: bool = False
    limit: int = 20
    cursor: Optional[str] = None


class ListGroupReviewsPayload(BaseModel):
    group_id: int
    filters: Optional[ListGroupReviewsFilters] = None


class ListGroupMerchantsPayload(BaseModel):
    group_id: int


class ListSellerFeedbackPayload(BaseModel):
    merchant_id: str
    limit: int = 20
    cursor: Optional[str] = None


class ReviewSubjectRef(BaseModel):
    merchant_id: str
    platform: str
    platform_product_id: str
    variant_id: Optional[str] = None


class ListReviewEntrypointsPayload(BaseModel):
    agent_id: Optional[str] = None
    surface: Optional[str] = None
    locale: Optional[str] = None
    capabilities: Optional[Dict[str, Any]] = None
    subject: Optional[ReviewSubjectRef] = None


class ResolveReviewIntentPayload(BaseModel):
    agent_id: Optional[str] = None
    surface: Optional[str] = None
    locale: Optional[str] = None
    entrypoint_id: str
    intent: str = Field(..., description="read | write")
    subject: ReviewSubjectRef


class OrderItem(BaseModel):
    merchant_id: str
    product_id: str
    product_title: str
    variant_id: Optional[str] = None
    sku: Optional[str] = None
    selected_options: Optional[Dict[str, Any]] = None
    quantity: int
    unit_price: float
    subtotal: float


class ShippingAddress(BaseModel):
    name: str
    address_line1: str
    address_line2: Optional[str] = ""
    city: str
    state: Optional[str] = None
    country: str
    postal_code: str
    phone: Optional[str] = None


class OrderPayloadBody(BaseModel):
    merchant_id: str
    customer_email: str
    currency: Optional[str] = None
    offer_id: Optional[str] = None
    preferred_psp: Optional[str] = None
    quote_id: Optional[str] = None
    discount_codes: Optional[List[str]] = None
    selected_delivery_option: Optional[Dict[str, Any]] = None
    metadata: Optional[Dict[str, Any]] = None
    selected_payment_offer_id: Optional[str] = None
    payment_method_evidence: Optional[Dict[str, Any]] = None
    idempotency_key: Optional[str] = None
    items: List[OrderItem]
    shipping_address: ShippingAddress
    customer_notes: Optional[str] = None


class CreateOrderPayload(BaseModel):
    order: OrderPayloadBody


class PaymentPayloadBody(BaseModel):
    """
    Payload for submit_payment operation.

    约定（供 LLM/前端使用）：
    {
      "payment": {
        "order_id": "ORD_xxx",
        "expected_amount": 59.0,  # 可选，主要用于前端自检
        "currency": "USD",        # 可选
        "payment_method": "stripe_checkout" | "card" | ...
      }
    }

    其中 payment_method 只是一个 hint，Gateway 会将其映射为
    Agent Payment API 需要的 PaymentMethod.type 字段。
    """
    order_id: str
    expected_amount: float
    currency: str
    payment_method: Optional[str] = None  # e.g. "stripe_checkout", "card"


class SubmitPaymentPayload(BaseModel):
    payment: PaymentPayloadBody


class RecordPaymentOfferEvidencePayload(BaseModel):
    order_id: Optional[str] = None
    quote_id: Optional[str] = None
    merchant_id: Optional[str] = None
    selected_payment_offer_id: Optional[str] = None
    payment_method_evidence: Dict[str, Any] = Field(default_factory=dict)
    payment_offer_evidence: Optional[Dict[str, Any]] = None
    surface: str = "checkout"
    event_type: Optional[str] = None
    idempotency_key: Optional[str] = None


class CreatePaymentLinkPayload(BaseModel):
    """Payload for the create_payment_link operation (guest hosted checkout).

    Sent FLAT by the safety-kernel executor (canonicalExecutor.createPaymentLink):
      { "order_id": "...", "customer_email": "...", "shipping_address": {...},
        "return_url": "...", "user_ref": "..." }

    Proxied to POST /agent/v2/payments/checkout-sessions, which turns an EXISTING order
    into a HOSTED Stripe Checkout page the buyer pays on. This path NEVER charges — there
    is no submit_payment here; the buyer authorizes by paying on the returned page.
    """

    order_id: str
    customer_email: Optional[str] = None
    shipping_address: Optional[Dict[str, Any]] = None
    return_url: Optional[str] = None
    user_ref: Optional[str] = None


class ShopGatewayRequest(BaseModel):
    operation: str
    payload: Dict[str, Any]
    metadata: Dict[str, Any] = Field(default_factory=dict)


class CreatorTaskCreateRequest(ShopGatewayRequest):
    """
    Request body for async creator tasks.

    - operation / payload / metadata mirror ShopGatewayRequest
    - request_id: optional idempotency key supplied by caller
    - session_id: optional explicit session identifier; when omitted,
      the gateway derives a session id from metadata and payload.
    """

    request_id: Optional[str] = None
    session_id: Optional[str] = None


class CreatorTaskStatus(BaseModel):
    task_id: str
    status: str
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


def _derive_session_id_for_multi(
    payload: "FindProductsMultiPayload",
    metadata: Dict[str, Any],
) -> Optional[str]:
    """
    Build a stable per-conversation/session identifier for cross-merchant search.

    Priority:
    - Explicit trace_id when provided by upstream callers.
    - Creator + user tuple (creator_id + user.id) for Creator Agent UI.
    """
    trace_id = metadata.get("trace_id") or metadata.get("traceId")
    if trace_id:
        return f"multi:{trace_id}"

    creator_id: Optional[str] = None
    if payload.creator_id:
        creator_id = payload.creator_id
    elif payload.metadata and payload.metadata.creator_id:
        creator_id = payload.metadata.creator_id
    elif metadata.get("creator_id"):
        creator_id = str(metadata["creator_id"])

    user_id = payload.user.id if payload.user and payload.user.id else None

    parts: List[str] = ["multi"]
    if creator_id:
        parts.append(f"creator={creator_id}")
    if user_id:
        parts.append(f"user={user_id}")

    if len(parts) == 1:
        return None
    return "|".join(parts)


def _derive_session_id_for_similar(
    payload: "FindSimilarProductsPayload",
    metadata: Dict[str, Any],
) -> Optional[str]:
    """
    Build a stable session identifier for similar-products operations.
    """
    trace_id = metadata.get("trace_id") or metadata.get("traceId")
    if trace_id:
        return f"similar:{trace_id}"

    creator_id = (
        payload.creator_id
        or (payload.metadata.creator_id if payload.metadata else None)
        or metadata.get("creator_id")
    )

    parts: List[str] = ["similar", f"product={payload.product_id}"]
    if creator_id:
        parts.append(f"creator={creator_id}")
    return "|".join(parts)


def _build_options_from_variants(p: StandardProduct) -> List[Dict[str, Any]]:
    """
    Derive a simple options structure from StandardProduct.variants.

    We aggregate unique values per option name (e.g. Color / Size) so that
    frontends can render structured selectors without caring about the
    underlying platform (Shopify, Wix, etc.).
    """
    buckets: Dict[str, set] = {}

    for v in p.variants or []:
        if not v.options:
            continue
        for raw_name, raw_value in v.options.items():
            if raw_name is None or raw_value is None:
                continue
            name = str(raw_name).strip()
            value = str(raw_value).strip()
            if not name or not value:
                continue
            if name not in buckets:
                buckets[name] = set()
            buckets[name].add(value)

    options: List[Dict[str, Any]] = []
    for name, values in buckets.items():
        options.append(
            {
                "name": name,
                "values": sorted(values),
            }
        )
    return options


# Only strip an EXPLICIT storefront suffix ("… Official Site/Store/Shop",
# "… Flagship Store") — never a bare trailing "Store"/"Shop", which would mangle a
# legitimate brand name (e.g. "The Body Shop" → "The Body").
_BRAND_MERCHANT_NAME_SUFFIX_RE = re.compile(
    r"\s+(official\s+(site|store|shop)|flagship\s+store)\s*$",
    re.IGNORECASE,
)
# Degenerate display names that carry no real brand (the external-seed display-name
# builder falls back to a bare "Official Site" when no brand/domain is known) — map
# these to no brand rather than emit garbage.
_STOREFRONT_ONLY_BRAND_NAMES = frozenset(
    {
        "", "official", "official site", "official store", "official shop",
        "flagship store", "site", "store", "shop",
    }
)


def _clean_brand_from_merchant_name(merchant_name: Optional[str]) -> Optional[str]:
    """Derive a brand from a merchant display name: strip an explicit storefront
    suffix and drop degenerate storefront-only names (e.g. "Official Site")."""
    name = str(merchant_name or "").strip()
    if not name:
        return None
    cleaned = _BRAND_MERCHANT_NAME_SUFFIX_RE.sub("", name).strip()
    if cleaned.lower() in _STOREFRONT_ONLY_BRAND_NAMES:
        return None
    return cleaned or None


def _derive_product_brand(p: StandardProduct) -> Optional[str]:
    """Populate a structured brand for the product contract so agents can cite
    "<brand>'s <product>" without parsing the title. StandardProduct.vendor is the
    catalog brand (hydrated from products_cache product_data->>'vendor'); fall back
    to the merchant display name with a trailing " Official Site/Store" suffix
    stripped. Previously the projection emitted no brand at all (always null)."""
    vendor = str(getattr(p, "vendor", None) or "").strip()
    if vendor:
        return vendor
    brand = str(getattr(p, "brand", None) or "").strip()
    if brand:
        return brand
    return _clean_brand_from_merchant_name(getattr(p, "merchant_name", None))


def _standard_to_shop_product(p: StandardProduct) -> Dict[str, Any]:
    """
    Map internal StandardProduct to Shopping AI product contract.
    """
    # Prefer explicit image_url, then first image in list
    image_url = p.image_url or (p.images[0] if p.images else None)

    base: Dict[str, Any] = {
        "id": p.product_id or p.id,
        "product_id": p.product_id or p.id,
        "merchant_id": p.merchant_id,
        "title": p.title,
        "brand": _derive_product_brand(p),
        "description": p.description or "",
        "price": p.price,
        "currency": p.currency,
        "image_url": image_url,
        "product_type": p.product_type,
        "inventory_quantity": p.inventory_quantity,
        "sku": p.sku,
        "platform": p.platform,
    }

    # Storefront identity for the attributed-redirect lane (P2b): lets the
    # post-pass derive the merchant-store PDP destination. Additive; absent for
    # platforms whose sync captures neither.
    if getattr(p, "handle", None):
        base["handle"] = p.handle
    if getattr(p, "online_store_url", None):
        base["online_store_url"] = p.online_store_url

    # Expose full image gallery so frontends can render multi-image carousels.
    if p.images:
        base["images"] = p.images

    # Surface variant summary for size/color selection and inventory checks.
    if p.variants:
        base["variants"] = [
            {
                "variant_id": v.variant_id or v.id,
                "id": v.variant_id or v.id,
                "title": v.title,
                "price": v.price,
                "compare_at_price": v.compare_at_price,
                "sku": v.sku,
                "inventory_quantity": v.inventory_quantity,
                "options": v.options or {},
                "image_url": v.image_url,
            }
            for v in p.variants
        ]

    best_deal = getattr(p, "best_deal", None)
    all_deals = getattr(p, "all_deals", None)
    if p.platform_metadata:
        best_deal = best_deal or p.platform_metadata.get("best_deal")
        all_deals = all_deals or p.platform_metadata.get("all_deals")
        # Surface creator pick metadata when available so that UIs can
        # implement a "Creator picks" filter without separate calls.
        creator_pick = p.platform_metadata.get("creator_pick")
        creator_pick_rank = p.platform_metadata.get("creator_pick_rank")
        if creator_pick is not None:
            base["creator_pick"] = bool(creator_pick)
        if creator_pick_rank is not None:
            try:
                base["creator_pick_rank"] = int(creator_pick_rank)
            except Exception:
                # If rank is not an int, skip rather than raising.
                pass

    if best_deal is not None:
        base["best_deal"] = best_deal
    if all_deals:
        base["all_deals"] = all_deals

    return base


async def _attach_connected_product_redirects(
    products: Any,
    *,
    market: Optional[str] = None,
    tool: Optional[str] = None,
    # THE BUYER REQUEST'S market, raw, for the purchasability gate ONLY. Separate from `market`
    # on purpose: `market` is what the token SERVES (and its provenance), which no caller names,
    # and threading the request market through it would change every connected token. Absent =
    # no usable market, which under MERCHANT_PURCHASABILITY_ENFORCE declines every cart here.
    request_market: Optional[str] = None,
) -> None:
    """P2b (attributed-redirect lane): stamp signed /r attribution links onto
    CONNECTED-merchant product cards, in place. External-seed cards are already
    stamped at build time; connected cards previously carried no outbound link
    at all, so agent click-outs to connected stores were unattributed.

    Additive only — sets ``external_redirect_url`` when a merchant-store
    destination is derivable: ``online_store_url``, else (Shopify) the
    connected shop domain + ``handle``. A connected Shopify product with a
    numeric variant id yields join_mode=cart_permalink inside the mint — an
    ORDER-side join closable by T2-2 with zero merchant setup. Wix cards join
    via ``online_store_url`` captured by the Wix sync (referral_only join).
    Connected WooCommerce cards join via ``online_store_url`` (real permalink),
    else the WooCommerce default product base + ``handle`` (referral_only).
    Cards with no derivable destination are skipped (honest degradation).

    Trust basis: the destination is the merchant's OWN connected store, so the
    mint's domain allowlist is exactly that destination's host (the store
    connection IS the policy) — market allowlists govern external seeds, not
    connected merchants. Fail-soft: any error leaves cards unchanged; one
    domain lookup per merchant and one mint per (dest, variant) per request.

    MERCHANT PURCHASABILITY: a cart is minted only when `_CartPurchasabilityGate`
    (on `request_market`) allows its host, exactly as on the seed lanes. The sweep
    that writes the facts does not visit connected stores (its population is the
    Reap and Tier B allowlists), so under enforcement a connected Shopify card is a
    referral until one is added there. Measured 2026-09-27: 2 active connected
    Shopify stores, one host, 2 cached products, 0 facts.
    """
    try:
        if not isinstance(products, list):
            return
        candidates = [
            p
            for p in products
            if isinstance(p, dict)
            and str(p.get("merchant_id") or "").strip()
            and not p.get("external_redirect_url")
            and str(p.get("source") or "") != "external_seed"
        ]
        if not candidates:
            return
        used_market = str(market or "US").strip().upper() or "US"
        used_tool = str(tool or "*").strip() or "*"

        from services.merchant_store_service import get_merchant_active_stores

        # Per-merchant connected-store domain keyed by PLATFORM, so a card's
        # destination can be derived for its own platform (a merchant may have
        # e.g. both a Shopify and a Woo store). Was Shopify-only.
        store_domains: Dict[str, Dict[str, str]] = {}
        for merchant_id in {str(p["merchant_id"]).strip() for p in candidates}:
            try:
                stores = await get_merchant_active_stores(merchant_id)
            except Exception:
                stores = []
            by_platform: Dict[str, str] = {}
            for s in stores or []:
                plat = str(s.get("platform") or "").strip().lower()
                dom = str(s.get("domain") or "").strip()
                if plat and dom and plat not in by_platform:
                    by_platform[plat] = dom
            if by_platform:
                store_domains[merchant_id] = by_platform

        mint_cache: Dict[str, Optional[str]] = {}
        cart_purchasability = _CartPurchasabilityGate(request_market)
        for p in candidates:
            merchant_id = str(p.get("merchant_id") or "").strip()
            platform = str(p.get("platform") or "").strip().lower()
            merchant_store_domain = (store_domains.get(merchant_id) or {}).get(platform)
            # shop_domain feeds the Shopify cart-permalink mint; only meaningful
            # for Shopify (its absence → referral_only for other platforms).
            shop_domain = merchant_store_domain if platform == "shopify" else None
            dest = str(p.get("online_store_url") or "").strip()
            handle = str(p.get("handle") or "").strip()
            if not dest and platform == "shopify" and merchant_store_domain and handle:
                dest = f"https://{normalize_shop_host(merchant_store_domain)}/products/{handle}"
            elif not dest and platform == "woocommerce" and merchant_store_domain and handle:
                # A-F1.3: connected-Woo fallback. The real permalink
                # (online_store_url captured at sync) wins; this only fires when
                # it's absent, using WooCommerce's DEFAULT product base
                # (/product/<slug>). Not fabricated beyond that convention —
                # non-default-permalink stores carry online_store_url and take
                # the branch above. No handle → skip (never guess).
                #
                # DEPENDENCY (dead today: woo=0 connected, no Woo product sync
                # exists — adapters/woocommerce_adapter.py is a connection stub):
                # when a Woo product sync is built it MUST populate
                # online_store_url for CUSTOM-permalink stores, else this default
                # /product/<slug> fabricates a 404 for them (a dead link is worse
                # than no link). Keep in lockstep with that sync.
                dest = f"https://{normalize_shop_host(merchant_store_domain)}/product/{handle}"
            if not dest.startswith(("http://", "https://")):
                continue  # no derivable merchant destination — never fabricate one

            variant_id: Optional[str] = None
            variant_price: Any = None
            for v in p.get("variants") or []:
                if isinstance(v, dict) and str(v.get("variant_id") or v.get("id") or "").strip():
                    variant_id = str(v.get("variant_id") or v.get("id")).strip()
                    variant_price = v.get("price")
                    break

            # Decided BEFORE the mint. `cart_variant_id` is the cart's ONLY input (see the note
            # at the mint), so nulling it here gives the referral; `variant_id` stays the
            # attribution value it always was. The same nulled id feeds the recompose below.
            cart_variant_id: Optional[str] = variant_id
            purchasability_tier = await cart_purchasability.decline_tier(
                destination_url=dest,
                shop_domain=shop_domain,
                platform=platform or None,
                cart_variant_id=cart_variant_id,
            )
            if purchasability_tier:
                cart_variant_id = None

            cache_key = "||".join(
                [used_market, used_tool, dest, variant_id or "", str(purchasability_tier or "")]
            )
            if cache_key in mint_cache:
                redirect_url = mint_cache[cache_key]
            else:
                redirect_url = await _make_external_redirect_url(
                    market=used_market,
                    # `_attach_connected_product_redirects` is called by every caller today
                    # WITHOUT a market, so `used_market` is the "US" default. Threaded from
                    # the parameter anyway, so a caller that starts naming one is observed
                    # without a second change here.
                    market_observed=request_market_observed(market),
                    tool=used_tool,
                    destination_url=dest,
                    utm_template=None,
                    ctx={
                        "source": "connected_catalog",
                        **({PURCHASABILITY_TIER_KEY: purchasability_tier} if purchasability_tier else {}),
                    },
                    # The merchant's own connected store is the trust basis. Allow both the
                    # destination host and the connected shop domain — online_store_url may
                    # live on a custom domain while the connection stores the .myshopify one.
                    allowed_domains=[h for h in {normalize_shop_host(dest), normalize_shop_host(merchant_store_domain or ""), normalize_shop_host(shop_domain or "")} if h],
                    merchant_id=merchant_id,
                    product_id=str(p.get("product_id") or p.get("id") or "").strip() or None,
                    variant_id=variant_id,
                    # Provenance, not shape: this id comes from the merchant's OWN connected
                    # catalog sync (p["variants"][].variant_id), so for a shopify-platform
                    # store it is the Shopify-issued variant id. Passed explicitly because the
                    # builder has no fallback — a caller that cannot justify its id passes None.
                    # None too when the purchasability fact declined this cart (above).
                    cart_variant_id=cart_variant_id,
                    shop_domain=shop_domain,
                    platform=platform or None,
                    # ADR-027 Phase 1's population: a connected Shopify store (ADR-009 seller of
                    # record = its merchant id), resolved against the buyer's declared market.
                    # A deal pins that market; no deal leaves the link exactly as before.
                    deal_offer=(
                        DealOffer(
                            seller_id=merchant_id,
                            buyer_market=request_market,
                            observed_unit_price=variant_price,
                            observed_currency=p.get("currency"),
                        )
                        if platform == "shopify" and cart_variant_id
                        else None
                    ),
                )
                mint_cache[cache_key] = redirect_url
            if redirect_url:
                p["external_redirect_url"] = redirect_url
                # Same additive stamp as the external-seed lanes: the merchant URL an agent
                # would drive checkout from carries the click id the `/r` hop will log.
                # Never overwrites a `destination_url` the card already had.
                attribution = _seed_attribution_from_redirect(
                    redirect_url,
                    destination_url=dest,
                    utm_template=None,
                    market=used_market,
                    tool=used_tool,
                    shop_domain=shop_domain,
                    platform=platform or None,
                    cart_variant_id=cart_variant_id,
                )
                if attribution and p.get("destination_url"):
                    attribution = {**attribution, "destination_url": None}
                _apply_seed_attribution(p, attribution)
    except Exception as e:  # never let attribution stamping break search
        logger.warning("connected-product redirect stamping failed: %s", str(e)[:160])


def _record_gateway_decision_events(
    result: Any,
    *,
    surface: str,
    query: Optional[str] = None,
    merchant_id: Optional[str] = None,
    source: Optional[str] = None,
    extra_context: Optional[Dict[str, Any]] = None,
) -> None:
    """Phase 0 (convergence plan): deposit the serving slate into the
    decision-layer event store from the mainline gateway — previously the
    highest-traffic lane emitted NO decision events, so the ledger had no
    behavioral baseline for this surface.

    Mirrors the agent_v2/agent_sdk_fixed writer pattern: stamp a decision_id
    into result metadata (so order creation can link the funnel), then
    fire-and-forget the event-store enqueue. Fail-soft everywhere — recording
    can never break search. The ``protocol`` dimension is derived from the
    request source label (mcp/acp/ucp) instead of hardcoding pdp_direct."""
    try:
        import uuid as _uuid

        if not isinstance(result, dict):
            return
        # Idempotence: retry/fallback branches re-enter the wrapper with the
        # SAME result object — one returned slate must yield exactly one
        # decision event, so a result already stamped is never re-recorded.
        existing_meta = result.get("metadata")
        if isinstance(existing_meta, dict) and isinstance(existing_meta.get("decision_layer"), dict):
            return
        products = [p for p in (result.get("products") or []) if isinstance(p, dict)]

        decision_id = str(_uuid.uuid4())
        metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        metadata = dict(metadata or {})
        metadata["decision_id"] = decision_id
        metadata["decision_layer"] = {
            "decision_id": decision_id,
            "correlation_source": surface,
        }
        result["metadata"] = metadata

        from services.agent_decision_event_store import (
            record_decision_candidates,
            record_decision_event,
            record_exposure_events,
            resolve_card_identities,
        )
        from services.protocols import derive_protocol_for_surface

        # NOTE (honest scope): on the gateway SHOPPING lane the source label is
        # shopping-*/aurora-*/creator-* (not a protocol session), so this
        # resolves DEFAULT_PROTOCOL for ~all mainline traffic — which is
        # correct (direct-PDP serving). The dimension only becomes non-default
        # when a genuine mcp/acp/ucp surface drives the call (e.g. agent_v2's
        # request channel). It replaces the previous unconditional hardcode.
        protocol = derive_protocol_for_surface(source)
        rows = []
        for idx, product in enumerate(products):
            rows.append(
                {
                    # external-seed cards carry catalog identity under
                    # attached_product_key; connected/pivot mainline cards
                    # don't emit a top-level content_key yet (Phase-2 card
                    # mapping). The product_key is mapped to its content_key
                    # in the background (resolve_card_identities), never
                    # written as one: it overflows the VARCHAR(40) column.
                    "content_key": product.get("content_key"),
                    "product_key": product.get("product_key"),
                    "attached_product_key": product.get("attached_product_key"),
                    "catalog_offer_id": product.get("catalog_offer_id") or product.get("offer_id"),
                    "position": idx,
                    "eligibility_flags": {
                        "merchant_id": product.get("merchant_id"),
                        "platform": product.get("platform"),
                        "in_stock": product.get("in_stock"),
                        "source": product.get("source"),
                        "has_external_redirect": bool(product.get("external_redirect_url")),
                    },
                    "slot": "search_result",
                }
            )

        async def _record() -> None:
            try:
                await record_decision_event(
                    decision_id=decision_id,
                    merchant_id=merchant_id,
                    surface=surface,
                    channel=source,
                    protocol=protocol,
                    agent_context={
                        "query": query,
                        "source": source,
                        "result_count": len(products),
                        **(extra_context or {}),
                    },
                )
                await resolve_card_identities(rows)
                await record_decision_candidates(decision_id, rows)
                await record_exposure_events(decision_id, rows)
            except Exception:
                logger.debug("gateway decision event enqueue failed", exc_info=True)

        asyncio.create_task(_record())
    except Exception:  # never let ledger recording break search
        logger.debug("gateway decision event scheduling failed", exc_info=True)


def _pivot_primary_offer(item: PivotResultItem) -> Optional[Any]:
    if not item.offers:
        return None
    for offer in item.offers:
        if offer.catalog_track == "internal_merchant":
            return offer
    return item.offers[0]


def _pivot_price_value(offer: Any) -> Optional[Any]:
    if offer is None:
        return None
    pricing = getattr(offer, "pricing", None)
    if pricing is None:
        return None
    return (
        pricing.estimated_best_price
        or pricing.merchant_effective_price
        or pricing.list_price
    )


def _pivot_market_from_payload(
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
) -> str:
    raw_locale = ""
    if isinstance(request_metadata, dict):
        raw_locale = str(
            request_metadata.get("locale")
            or request_metadata.get("market")
            or ""
        ).strip()
    if not raw_locale:
        try:
            raw_locale = str(getattr(payload, "locale", "") or "").strip()
        except Exception:
            raw_locale = ""
    if not raw_locale:
        return "US"
    token = raw_locale.replace("_", "-").split("-")[-1].strip().upper()
    return token if len(token) == 2 else "US"


def _pivot_multi_source_allowed(source_normalized: str, allowed_sources: set[str]) -> bool:
    if not allowed_sources:
        return False
    source_normalized = _normalize_surface_source(source_normalized)
    if not source_normalized:
        return False
    normalized_allowed_sources = {
        _normalize_surface_source(item)
        for item in allowed_sources
        if _normalize_surface_source(item)
    }
    if source_normalized in normalized_allowed_sources:
        return True
    if _is_shopping_multi_source(source_normalized):
        for allowed in normalized_allowed_sources:
            if allowed.endswith("*") and source_normalized.startswith(allowed[:-1]):
                return True
    return False


def _pivot_multi_rollout_allowed(
    *,
    source_normalized: str,
    page: int,
    mode: str,
) -> bool:
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode == "shadow":
        return _pivot_multi_source_allowed(
            source_normalized,
            PIVOT_MULTI_SHADOW_SOURCE_ALLOWLIST,
        )
    if normalized_mode == "serve":
        if page > PIVOT_MULTI_SERVE_MAX_PAGE:
            return False
        return _pivot_multi_source_allowed(
            source_normalized,
            PIVOT_MULTI_SERVE_SOURCE_ALLOWLIST,
        )
    return False


def _pivot_items_to_multi_products(items: List[PivotResultItem]) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}

    for item in items:
        primary_offer = _pivot_primary_offer(item)
        signature_id = str(item.product.pivota_signature_id or "").strip()
        product_id = (
            signature_id
            or item.product.source_product_id
            or item.product.product_key
            or (primary_offer.offer_id if primary_offer else None)
            or item.sku.sku_key
        )
        if not product_id:
            continue

        group = grouped.get(product_id)
        if group is None:
            image_url = item.product.image_url
            if not image_url and primary_offer:
                image_url = None
            best_deal_payload: Optional[Dict[str, Any]] = None
            if primary_offer:
                merchant_price = getattr(primary_offer.pricing, "merchant_effective_price", None)
                estimated_price = getattr(primary_offer.pricing, "estimated_best_price", None)
                payment_offer_evidence = getattr(primary_offer, "payment_offer_evidence", {}) or {}
                payment_offers = (
                    payment_offer_evidence.get("offers")
                    if isinstance(payment_offer_evidence, dict)
                    else []
                ) or []
                if payment_offers:
                    best_deal_payload = {
                        "estimated_best_price": (
                            payment_offers[0].get("estimated_total_after_payment_offer")
                            if isinstance(payment_offers[0], dict)
                            else estimated_price
                        ),
                        "payment_offer_evidence": payment_offer_evidence,
                        "source": "payment_offer_evidence",
                    }
                elif primary_offer.incentives or (
                    estimated_price is not None
                    and merchant_price is not None
                    and estimated_price < merchant_price
                ):
                    best_deal_payload = {
                        "estimated_best_price": estimated_price,
                        "incentives": [incentive.model_dump() for incentive in primary_offer.incentives],
                        "source": "pivot_incentive_graph",
                    }
            group = {
                "id": product_id,
                "product_id": product_id,
                **({"pivota_signature_id": signature_id} if signature_id else {}),
                "merchant_id": (
                    (
                        getattr(primary_offer, "merchant_id", None)
                        if primary_offer
                        else None
                    )
                    if signature_id
                    else None
                ) or item.merchant.merchant_id,
                "merchant_name": (
                    (
                        getattr(primary_offer, "merchant_name", None)
                        if primary_offer
                        else None
                    )
                    if signature_id
                    else None
                ) or item.merchant.merchant_name,
                "title": item.product.title,
                "description": item.product.description or "",
                "brand": item.product.brand,
                "price": _pivot_price_value(primary_offer),
                "currency": getattr(primary_offer.pricing, "currency", None) if primary_offer else None,
                "image_url": image_url,
                "product_type": item.product.product_type,
                "inventory_quantity": 0,
                "in_stock": False,
                "sku": item.sku.sku,
                "platform": item.merchant.primary_platform,
                "catalog_track": item.catalog_track,
                "truth_tier": item.truth_tier,
                "readiness_tier": item.readiness_tier,
                "canonical_url": item.product.canonical_url,
                "visible_attributes": item.sku.visible_attributes or {},
                "visible_option_labels": list(item.sku.visible_option_labels or []),
                "ingredient_ids": list(item.sku.ingredient_ids or []),
                "variants": [],
                "offers": [],
            }
            if best_deal_payload:
                group["best_deal"] = best_deal_payload
            if primary_offer:
                group["payment_offer_evidence"] = getattr(primary_offer, "payment_offer_evidence", {}) or {}
                group["savings_presentation"] = getattr(primary_offer, "savings_presentation", {}) or {}
            if item.verticals.get("beauty"):
                group["beauty"] = item.verticals.get("beauty")
            grouped[product_id] = group

        availability = getattr(primary_offer, "availability", None) if primary_offer else None
        inventory_quantity = getattr(primary_offer, "inventory_quantity", None) if primary_offer else None
        if isinstance(inventory_quantity, int) and inventory_quantity > 0:
            group["inventory_quantity"] = int(group.get("inventory_quantity") or 0) + inventory_quantity
        availability_token = str(availability or "").strip().lower()
        if availability_token in {"in_stock", "instock", "available", "active"}:
            group["in_stock"] = True

        existing_offer_ids = {
            str(offer.get("offer_id") or "")
            for offer in group["offers"]
            if isinstance(offer, dict)
        }
        for offer in item.offers:
            offer_id = str(offer.offer_id or "")
            if offer_id and offer_id not in existing_offer_ids:
                group["offers"].append(offer.model_dump())
                existing_offer_ids.add(offer_id)

        variant_id = item.sku.source_variant_id or item.sku.sku_key or item.sku.sku or product_id
        variant = {
            "variant_id": variant_id,
            "id": variant_id,
            "title": item.sku.title or item.product.title,
            "price": _pivot_price_value(primary_offer),
            "compare_at_price": getattr(primary_offer.pricing, "list_price", None) if primary_offer else None,
            "sku": item.sku.sku,
            "inventory_quantity": inventory_quantity,
            "options": {
                "visible_attributes": item.sku.visible_attributes or {},
                "visible_option_labels": item.sku.visible_option_labels or [],
            },
            "image_url": item.product.image_url,
            "availability": availability,
            "payment_offer_evidence": getattr(primary_offer, "payment_offer_evidence", {}) if primary_offer else {},
            "savings_presentation": getattr(primary_offer, "savings_presentation", {}) if primary_offer else {},
        }

        existing_variant_ids = {
            str(v.get("variant_id") or v.get("id") or "")
            for v in group["variants"]
            if isinstance(v, dict)
        }
        if str(variant_id) not in existing_variant_ids:
            group["variants"].append(variant)

    return list(grouped.values())


def _normalize_pivot_multi_visible_attributes(product: Any) -> Dict[str, List[str]]:
    if not isinstance(product, dict):
        return {}
    raw = product.get("visible_attributes") or {}
    if not isinstance(raw, dict):
        return {}
    normalized: Dict[str, List[str]] = {}
    for bucket, values in raw.items():
        bucket_name = str(bucket or "").strip()
        if not bucket_name:
            continue
        items = values if isinstance(values, list) else [values] if isinstance(values, str) else []
        deduped: List[str] = []
        for value in items:
            label = str(value or "").strip()
            if label and label not in deduped:
                deduped.append(label)
        if deduped:
            normalized[bucket_name] = deduped
    return normalized


def _normalize_pivot_multi_ingredient_ids(product: Any) -> List[str]:
    if not isinstance(product, dict):
        return []
    ingredient_ids = product.get("ingredient_ids") or []
    if isinstance(ingredient_ids, str):
        ingredient_ids = [ingredient_ids]
    deduped: List[str] = []
    for value in ingredient_ids if isinstance(ingredient_ids, list) else []:
        normalized = _normalize_serving_token(str(value or "").replace("_", " "))
        if not normalized:
            continue
        canonical = _SKINCARE_INGREDIENT_CANONICAL_ALIASES.get(
            normalized.replace("_", " "),
            normalized,
        )
        if canonical not in deduped:
            deduped.append(canonical)
    return deduped


def _collect_pivot_multi_visible_option_labels(product: Any) -> List[str]:
    if not isinstance(product, dict):
        return []
    deduped: List[str] = []
    for label in product.get("visible_option_labels") or []:
        normalized = _normalize_serving_token(label)
        if normalized and normalized not in deduped:
            deduped.append(normalized)
    for variant in product.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        for label in (variant.get("options") or {}).get("visible_option_labels", []) or []:
            normalized = _normalize_serving_token(label)
            if normalized and normalized not in deduped:
                deduped.append(normalized)
    return deduped


def _pivot_multi_search_text_blob(product: Any) -> str:
    if not isinstance(product, dict):
        return ""
    parts: List[str] = [
        str(product.get("title") or ""),
        str(product.get("description") or ""),
        str(product.get("product_type") or ""),
        str(product.get("sku") or ""),
    ]
    visible_attributes = product.get("visible_attributes")
    if isinstance(visible_attributes, dict):
        for values in visible_attributes.values():
            if isinstance(values, list):
                parts.extend(str(value or "") for value in values)
            elif isinstance(values, str):
                parts.append(values)
    ingredient_ids = product.get("ingredient_ids")
    if isinstance(ingredient_ids, list):
        parts.extend(str(value or "") for value in ingredient_ids)
    elif isinstance(ingredient_ids, str):
        parts.append(ingredient_ids)
    for variant in product.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        parts.append(str(variant.get("title") or ""))
        parts.append(str(variant.get("sku") or ""))
        options = variant.get("options") or {}
        if isinstance(options, dict):
            for option_name, option_value in options.items():
                parts.append(str(option_name or ""))
                if isinstance(option_value, list):
                    parts.extend(str(value or "") for value in option_value)
                else:
                    parts.append(str(option_value or ""))
    return " ".join(part.lower() for part in parts if str(part or "").strip()).strip()


def _ingredient_alias_matches_text(text: Optional[str], ingredient_id: Optional[str]) -> bool:
    return any(
        _normalized_intent_term_match(text, alias)
        for alias in _skincare_ingredient_alias_terms(ingredient_id)
    )


def _pivot_multi_product_signatures(product: Any) -> set[str]:
    if not isinstance(product, dict):
        return set()
    merchant_id = str(product.get("merchant_id") or "").strip().lower()
    product_id = str(product.get("product_id") or product.get("id") or "").strip().lower()
    canonical_url = str(product.get("canonical_url") or "").strip().lower()
    title = _normalize_offer_title(str(product.get("title") or ""))
    signatures: set[str] = set()
    if merchant_id and product_id:
        signatures.add(f"{merchant_id}::{product_id}")
    if canonical_url:
        signatures.add(f"url::{canonical_url}")
    if title:
        signatures.add(f"title::{title}")
        if merchant_id:
            signatures.add(f"{merchant_id}::title::{title}")
    return signatures


def _pivot_multi_group_counts(result: Optional[Dict[str, Any]]) -> tuple[int, int]:
    products = result.get("products") if isinstance(result, dict) else None
    if not isinstance(products, list):
        return 0, 0
    internal_count = 0
    external_count = 0
    for product in products:
        if not isinstance(product, dict):
            continue
        track = str(product.get("catalog_track") or "").strip().lower()
        if track == "internal_merchant":
            internal_count += 1
        elif track == "external_referral":
            external_count += 1
    return internal_count, external_count


def _pivot_multi_share(count: int, total: int) -> float:
    if total <= 0:
        return 0.0
    try:
        return max(0.0, min(1.0, float(count) / float(total)))
    except Exception:
        return 0.0


def _pivot_multi_page_bucket(page: int) -> str:
    try:
        normalized_page = max(1, int(page))
    except Exception:
        normalized_page = 1
    if normalized_page <= 1:
        return "page_1"
    if normalized_page <= 3:
        return "page_2_3"
    return "page_4_plus"


def _pivot_multi_product_best_price(product: Any) -> Optional[float]:
    if not isinstance(product, dict):
        return None

    candidates: List[Any] = []
    best_deal = product.get("best_deal")
    if isinstance(best_deal, dict):
        candidates.append(best_deal.get("estimated_best_price"))
        candidates.append(best_deal.get("merchant_effective_price"))
    candidates.append(product.get("price"))

    for variant in product.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        candidates.append(variant.get("price"))
        candidates.append(variant.get("compare_at_price"))

    for candidate in candidates:
        try:
            if candidate is None or candidate == "":
                continue
            return float(candidate)
        except Exception:
            continue
    return None


def _build_pivot_multi_shadow_diff_summary(
    served_result: Optional[Dict[str, Any]],
    pivot_result: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    served_products = served_result.get("products") if isinstance(served_result, dict) else None
    pivot_products = pivot_result.get("products") if isinstance(pivot_result, dict) else None
    served_products = served_products if isinstance(served_products, list) else []
    pivot_products = pivot_products if isinstance(pivot_products, list) else []

    served_signatures = [
        signatures
        for signatures in (_pivot_multi_product_signatures(product) for product in served_products)
        if signatures
    ]
    pivot_signatures = [
        signatures
        for signatures in (_pivot_multi_product_signatures(product) for product in pivot_products)
        if signatures
    ]
    matched_pivot_indexes: set[int] = set()
    overlap_count = 0
    for served_signature_set in served_signatures:
        for pivot_idx, pivot_signature_set in enumerate(pivot_signatures):
            if pivot_idx in matched_pivot_indexes:
                continue
            if served_signature_set.intersection(pivot_signature_set):
                matched_pivot_indexes.add(pivot_idx)
                overlap_count += 1
                break
    if not served_signatures and not pivot_signatures:
        overlap_ratio = 1.0
        top1_same = True
    else:
        overlap_ratio = (
            round(overlap_count / max(1, len(served_signatures)), 4)
            if served_signatures
            else 0.0
        )
        top1_same = bool(
            served_signatures
            and pivot_signatures
            and served_signatures[0].intersection(pivot_signatures[0])
        )
    served_internal_count, served_external_count = _pivot_multi_group_counts(served_result)
    pivot_internal_count, pivot_external_count = _pivot_multi_group_counts(pivot_result)

    served_metadata = served_result.get("metadata") if isinstance(served_result, dict) else None
    served_metadata = served_metadata if isinstance(served_metadata, dict) else {}
    pivot_metadata = pivot_result.get("metadata") if isinstance(pivot_result, dict) else None
    pivot_metadata = pivot_metadata if isinstance(pivot_metadata, dict) else {}

    served_top_price = _pivot_multi_product_best_price(served_products[0]) if served_products else None
    pivot_top_price = _pivot_multi_product_best_price(pivot_products[0]) if pivot_products else None
    estimated_price_delta_ratio: Optional[float] = None
    if served_top_price and served_top_price > 0 and pivot_top_price is not None:
        estimated_price_delta_ratio = round((pivot_top_price - served_top_price) / served_top_price, 4)

    served_returned_count = len(served_products)
    pivot_returned_count = len(pivot_products)
    no_result_mismatch = bool((served_returned_count == 0) != (pivot_returned_count == 0))
    internal_share_delta = round(
        _pivot_multi_share(pivot_internal_count, pivot_returned_count)
        - _pivot_multi_share(served_internal_count, served_returned_count),
        4,
    )
    external_share_delta = round(
        _pivot_multi_share(pivot_external_count, pivot_returned_count)
        - _pivot_multi_share(served_external_count, served_returned_count),
        4,
    )
    returned_count_delta = pivot_returned_count - served_returned_count
    bad_price_anomaly = bool(
        estimated_price_delta_ratio is not None
        and abs(estimated_price_delta_ratio) >= PIVOT_MULTI_BAD_PRICE_DELTA_RATIO_THRESHOLD
    )

    return {
        "pivot_shadow_attempted": True,
        "served_query_source": str(served_metadata.get("query_source") or "unknown"),
        "served_returned_count": served_returned_count,
        "pivot_shadow_returned_count": pivot_returned_count,
        "pivot_shadow_overlap_count": overlap_count,
        "pivot_shadow_overlap_ratio": overlap_ratio,
        "pivot_shadow_top1_same": top1_same,
        "served_internal_count": served_internal_count,
        "served_external_count": served_external_count,
        "pivot_shadow_internal_count": pivot_internal_count,
        "pivot_shadow_external_count": pivot_external_count,
        "pivot_shadow_returned_count_delta": returned_count_delta,
        "pivot_shadow_internal_share_delta": internal_share_delta,
        "pivot_shadow_external_share_delta": external_share_delta,
        "pivot_shadow_no_result_mismatch": no_result_mismatch,
        "pivot_shadow_served_top_price": served_top_price,
        "pivot_shadow_top_price": pivot_top_price,
        "pivot_shadow_estimated_price_delta_ratio": estimated_price_delta_ratio,
        "pivot_shadow_bad_price_anomaly": bad_price_anomaly,
        "pivot_shadow_query_source": str(
            pivot_metadata.get("query_source") or "pivot_semantic_core_multi"
        ),
    }


def _product_matches_brand_anchor(product: Dict[str, Any], anchor_terms: List[str]) -> bool:
    """Does this row's IDENTITY carry every anchor term as a whole word?

    Mirrors `_brand_identity_expr` in the recall SQL, and must keep mirroring it: three paths decide
    the page — the recall admit branch, the +180 recall score, and this filter — and a guarantee
    enforced in only some of them is not a guarantee. A raw substring test here kept exactly the
    rows the SQL refuses: measured, `lush` kept "Blush Cosmetics" and "Plush Beauty" and `sigma`
    kept "Four Sigmatic", each reported back as brand_anchor_matched: true.

    Non-alphanumerics fold to spaces so a punctuated brand still matches its own token
    ("La Roche-Posay", "Kiehl's Since 1851", "Murad, Inc.").
    """
    blob = " {} ".format(
        re.sub(
            r"[^a-z0-9]+",
            " ",
            _strip_accents(
                " ".join(
                    str(product.get(key) or "").lower() for key in ("brand", "merchant_name")
                )
            ),
        ).strip()
    )
    return all(f" {term} " in blob for term in anchor_terms)


async def _resolve_brand_anchor_terms(query: str) -> tuple[list, str | None]:
    """Brand-anchor terms for the pivot lane, and where they came from.

    `_category_brand_anchor_terms` requires a category prefix AND at least two
    residual tokens.  The second rule stops a lone descriptor like "brightening"
    in "brightening blush" becoming an accidental brand gate, but a token COUNT
    cannot tell a descriptor from a brand, so no SINGLE-WORD brand can ever
    anchor.  Measured against the shipped helper:

        "knight unicorn blush"   -> ['knight', 'unicorn']   two-word brand, works
        "murad cleanser"         -> []   category found, ONE residual token
        "show me Murad products" -> []   no category at all
        "brightening blush"      -> []   correctly refused

    Murad, CeraVe, NARS, Tatcha — the whole single-word class — went unanchored,
    and the broad category lane filled the page with whatever else matched.

    This anchor is a HARD FILTER on the page, so every guard below exists to make
    a false positive impossible rather than merely unlikely.  Each was written
    against a reproduced failure, so do not relax one without re-running them:

    ONLY mode 'catalog'.  'static' is not gated by GATEWAY_DYNAMIC_BRAND_DETECT
    and matches by COMPACT SUBSTRING over the whole query, so it fires even where
    the dynamic dictionary is off and on strings that merely contain a brand:
    "four sigmatic mushroom coffee" resolved ['sigma','beauty'] and collapsed a
    ten-product page to Sigma Beauty, dropping the Four Sigmatic row the user
    asked for.  'heuristic' is a guess about an unknown string and would re-admit
    exactly the false positives the residual rule was written to exclude.
    'catalog' is the only mode that means "this whole token span IS a brand in our
    catalog" — an exact span lookup, no substring.

    EXACTLY ONE BRAND, or refuse.  "tom ford vs jo malone" resolved two brands and
    the old `next(...)` silently kept the alphabetically-first one, answering a
    comparison with a Jo Malone-only page.  A tie is not ours to break.

    TOKENS LONGER THAN TWO CHARACTERS.  `_normalize_brand_query_text` deletes
    apostrophes and accents into spaces rather than folding them, so "L'Oréal"
    becomes the span "l or al", which split into ['l','or','al'] and matched
    "Floral Street" while reporting a brand hit.  `_tokenize_relevance` already
    drops <=2-char tokens on the legacy path; this mirrors it.

    A SPAN THAT IS ITSELF A CATEGORY IS NOT AN ANCHOR.  `essence`, `ampoule`,
    `lipstick`, `mascara` and `blush` are all real catalog brands AND product
    types; anchoring "essence toner" on the `essence` brand narrows a page of
    K-beauty essences to one drugstore label.  `category_path_prefix_for_query`
    already knows the difference — it resolves those to a category path and
    resolves `murad`/`cerave`/`nars` to None — so it decides, rather than a
    hand-maintained stopword list that has to be remembered.

    Fail-safe: a cold, empty or erroring dictionary yields no anchor and the
    caller keeps today's behaviour.
    """
    terms = _category_brand_anchor_terms(query)
    if terms:
        return terms, "category_residual"

    try:
        from routes.agent_api import (
            _detect_brand_query as _agent_detect_brand_query,
            _ensure_brand_dictionary_loaded as _agent_ensure_brand_dictionary_loaded,
        )

        await _agent_ensure_brand_dictionary_loaded()
        detected = _agent_detect_brand_query(query) or {}
        if not detected.get("brand_like"):
            return [], None
        if str(detected.get("mode") or "") != "catalog":
            return [], None

        spans = [str(t).strip() for t in (detected.get("brand_terms") or []) if str(t or "").strip()]
        if len(spans) != 1:
            return [], None

        span = spans[0]
        if category_path_prefix_for_query(span):
            return [], None

        tokens = [t for t in _strip_accents(span.lower()).split() if len(t) > 2]
        if not tokens:
            return [], None
        return tokens, "catalog"
    except Exception:
        # Never let brand detection break recall — fall back to the prior gate.
        return [], None


async def _handle_find_products_multi_via_pivot(
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    filters = payload.search
    canonical_sig_mode = (
        str(filters.catalog_entity_mode or "").strip().lower() == "canonical_sig"
    )
    query = str(filters.query or "").strip()
    if not query:
        return None

    # Resolved once, and the SAME value is both recorded and handed to recall, so the record is
    # what recall received rather than a second derivation of it (services/market_telemetry.py).
    pivot_market = _pivot_market_from_payload(payload, request_metadata)

    # Canonical dispatch precedes the legacy budget parser. Keep retrieval
    # nouns separate from enforceable money constraints on this actual path.
    # The market's own currency prices an untyped "under 30", as the legacy
    # parser did; a currency the caller or shopper wrote always wins.
    canonical_query = prepare_canonical_search_query(
        query,
        price_min=filters.price_min,
        price_max=filters.price_max,
        currency=(filters.currency or filters.request_context.get("currency") or (request_metadata or {}).get("currency")),
        market_currency=expected_currency_for_market(pivot_market),
    ) if canonical_sig_mode else None
    requested_seller_id = str(filters.merchant_id or "").strip()
    requested_seller_ids = list(dict.fromkeys(str(value).strip() for value in filters.merchant_ids if str(value).strip()))
    scope_error = "seller_scope_required" if (
        canonical_sig_mode and filters.search_all_merchants is False
        and not requested_seller_id and not requested_seller_ids
    ) else None
    if canonical_query:
        query = canonical_query.retrieval_query
        if canonical_query.error or not query or scope_error:
            return {
                "products": [], "total": 0, "page": filters.page or 1,
                "page_size": 0, "reply": None,
                "metadata": {
                    "query_source": "pivot_catalog_sig_multi",
                    "catalog_entity_mode": "canonical_sig",
                    "canonical_identity_required": True,
                    "direct_external_seed_lane": False,
                    "fallback_triggered": False,
                    "strict_empty_reason": canonical_query.error or scope_error or "missing_product_query",
                    "canonical_query": canonical_query.metadata(),
                },
            }

    page = filters.page or 1
    limit = _clamp_search_limit(filters.limit, fallback=20)
    raw_limit = min(max(limit * page * PIVOT_MULTI_LIMIT_MULTIPLIER, limit), 100)
    canonical_recall_metadata = {
        "canonical_query": canonical_query.metadata(),
        "unverified_constraints": canonical_query.unverified_constraints(),
        "canonical_recall": {
            "exhaustive": False,
            "candidate_result_limit": raw_limit,
            "budget_applied_before_candidate_limit": canonical_query.price_min is not None or canonical_query.price_max is not None,
            "seller_scope_applied_before_candidate_limit": bool(requested_seller_id or requested_seller_ids),
        },
    } if canonical_query else {}

    # ADR-007 SLICE 3: resolve the commerce-intent signal here (same derivation as
    # _handle_find_products_multi / line ~6870) so the OFFER-FREE citable lane in
    # search_pivot_catalog can be SUPPRESSED for strict/commerce-explicit shopping.
    _commerce_surface, commerce_surface_explicit = _resolve_commerce_surface(
        payload_surface=filters.commerce_surface,
        request_metadata=request_metadata,
    )
    strict_serving_mode = bool(commerce_surface_explicit)

    q_ascii = _strip_accents(query.lower())
    query_semantic_class = _classify_query_semantic_class(q_ascii or query.lower())
    active_visible_category_intents = []
    for group in [
        {
            "label": "serum",
            "query_terms": ["serum", "serums"],
            "product_terms": ["serum", "serums"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "moisturizer",
            "query_terms": ["moisturizer", "moisturizers", "moisturiser", "moisturisers"],
            "product_terms": ["moisturizer", "moisturizers", "moisturiser", "moisturisers"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "cleanser",
            "query_terms": ["cleanser", "cleansers"],
            "product_terms": ["cleanser", "cleansers"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "toner",
            "query_terms": ["toner", "toners"],
            "product_terms": ["toner", "toners"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "foundation",
            "query_terms": ["foundation", "foundations"],
            "product_terms": ["foundation", "foundations"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "lipstick",
            "query_terms": ["lipstick", "lipsticks"],
            "product_terms": ["lipstick", "lipsticks"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "blush",
            "query_terms": ["blush", "blushes"],
            "product_terms": ["blush", "blushes"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "gloss",
            "query_terms": ["gloss", "glosses", "lip gloss", "lip glosses"],
            "product_terms": ["gloss", "glosses", "lip gloss", "lip glosses"],
            "semantic_classes": ["beauty"],
        },
    ]:
        if not _normalized_intent_terms_match(q_ascii, list(group["query_terms"])):
            continue
        allowed_semantic_classes = {
            str(item)
            for item in (group.get("semantic_classes") or [])
            if item
        }
        if allowed_semantic_classes and query_semantic_class not in allowed_semantic_classes:
            continue
        active_visible_category_intents.append(group)
    active_visible_category_labels = [
        str(group["label"]) for group in active_visible_category_intents
    ]
    active_visible_attribute_intents = []
    for group in [
        {
            "label": "fragrance_free",
            "query_terms": [
                "fragrance free",
                "fragrance-free",
                "free fragrance",
                "sin fragancia",
            ],
            "product_terms": [
                "fragrance free",
                "fragrance-free",
                "free fragrance",
                "without fragrance",
                "no fragrance",
                "sin fragancia",
            ],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "formula_constraint",
        },
        {
            "label": "sensitive_skin",
            "query_terms": ["sensitive skin", "sensitive-skin"],
            "product_terms": ["sensitive skin", "sensitive-skin"],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "skin_concern",
        },
        {
            "label": "hydrating",
            "query_terms": ["hydrating", "hydrate", "hydration"],
            "product_terms": ["hydrating", "hydrate", "hydration"],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "skin_concern",
        },
        {
            "label": "brightening",
            "query_terms": ["brightening", "brighten"],
            "product_terms": ["brightening", "brighten"],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "skin_concern",
        },
    ]:
        if not _normalized_intent_terms_match(q_ascii, list(group["query_terms"])):
            continue
        allowed_semantic_classes = {
            str(item)
            for item in (group.get("semantic_classes") or [])
            if item
        }
        if allowed_semantic_classes and query_semantic_class not in allowed_semantic_classes:
            continue
        allowed_category_labels = {
            str(item)
            for item in (group.get("category_labels") or [])
            if item
        }
        if allowed_category_labels and not any(
            label in allowed_category_labels for label in active_visible_category_labels
        ):
            continue
        active_visible_attribute_intents.append(group)
    active_visible_option_intents = [
        *_extract_visible_size_option_intents(q_ascii),
        *_extract_visible_color_option_intents(
            q_ascii,
            active_category_labels=active_visible_category_labels,
        ),
        *_extract_visible_shade_option_intents(
            q_ascii,
            active_category_labels=active_visible_category_labels,
        ),
    ]
    active_visible_option_labels = [
        str(group["label"]) for group in active_visible_option_intents
    ]
    cosmetic_shade_category_intents = [
        label
        for label in active_visible_category_labels
        if label in _COSMETIC_SHADE_CATEGORY_LABELS
    ]
    requires_explicit_shade_query = bool(cosmetic_shade_category_intents)
    has_active_shade_option_intent = any(
        label.startswith("shade_") for label in active_visible_option_labels
    )
    active_unsupported_beauty_category_labels = [
        str(group["label"])
        for group in [
            {"label": "skincare", "query_terms": ["skincare", "skin care", "skin-care"]},
            {"label": "cosmetics", "query_terms": ["cosmetics", "makeup", "make-up"]},
        ]
        if _normalized_intent_terms_match(q_ascii, list(group["query_terms"]))
    ]
    active_ingredient_intents = _extract_skin_care_ingredient_intents(
        q_ascii,
        query_semantic_class=query_semantic_class,
    )

    # Resolved BEFORE the search, not after, and threaded into it. Recall and the
    # post-filter below now share one anchor: previously each called
    # `_category_brand_anchor_terms` independently, so the gateway could resolve a
    # single-word brand the recall SQL had no boost for, and then post-filter a
    # candidate set that never contained a single row of that brand.
    brand_anchor_terms, brand_anchor_source = await _resolve_brand_anchor_terms(query)

    market_telemetry.observe_resolved(request_metadata, pivot_market)

    pivot_result = await search_pivot_catalog(
        PivotQueryRequest(
            query=query,
            # The list is passed through AS RESOLVED. `or None` here would convert [] — a
            # decision that this query has no brand — into "no opinion, derive it yourself",
            # the exact opposite, and contradict the contract the field documents.
            brand_anchor_terms=brand_anchor_terms,
            merchant_id=(requested_seller_id or None) if canonical_sig_mode else None,
            merchant_ids=(requested_seller_ids if canonical_sig_mode and not requested_seller_id else None),
            price_min=canonical_query.price_min if canonical_query else None,
            price_max=canonical_query.price_max if canonical_query else None,
            price_currency=canonical_query.currency if canonical_query else None,
            price_min_exclusive=canonical_query.min_exclusive if canonical_query else False,
            price_max_exclusive=canonical_query.max_exclusive if canonical_query else False,
            market=pivot_market,
            limit=raw_limit,
            include_external=(
                False if canonical_sig_mode else PIVOT_MULTI_SERVE_INCLUDE_EXTERNAL
            ),
            canonical_entities_only=canonical_sig_mode,
            include_incentives=PIVOT_MULTI_SERVE_INCLUDE_INCENTIVES,
            payment_context=payload.payment_context,
            # ADR-007 SLICE 3: suppress the citable lane for shopping intent.
            strict_serving_mode=strict_serving_mode,
        )
    )

    products = _pivot_items_to_multi_products(pivot_result.items)

    # Category recall is intentionally broad.  When its residual query tokens
    # match a real catalog brand/merchant, preserve the user's explicit brand
    # constraint instead of returning unrelated products from the same
    # category.  If no real identity matches, keep broad category behaviour.
    brand_anchor_matched = False
    if products and brand_anchor_terms:
        anchored_products = []
        for product in products:
            # Word-boundary, matching the recall SQL. A raw substring test here kept the rows
            # the SQL refuses: measured, `lush` KEPT "Blush Cosmetics" and "Plush Beauty" and
            # `sigma` KEPT "Four Sigmatic", each reported as brand_anchor_matched: true. Three
            # paths decide this page — the admit branch, the +180 score, and this filter — and a
            # guarantee enforced in one of them is not a guarantee. Punctuation is folded to
            # spaces so "La Roche-Posay" and "Kiehl's" still match their own token.
            if _product_matches_brand_anchor(product, brand_anchor_terms):
                anchored_products.append(product)
        if anchored_products:
            products = anchored_products
            brand_anchor_matched = True

    if products and (
        active_visible_category_intents
        or active_visible_attribute_intents
        or active_visible_option_intents
        or active_ingredient_intents
    ):
        filtered_products = []
        for product in products:
            visible_attributes = _normalize_pivot_multi_visible_attributes(product)
            visible_option_labels = _collect_pivot_multi_visible_option_labels(product)
            ingredient_ids = _normalize_pivot_multi_ingredient_ids(product)
            visible_text_blob = _pivot_multi_search_text_blob(product)
            visible_category_blob = visible_text_blob
            visible_attribute_blob = visible_text_blob

            matched_visible_category_labels = []
            for group in active_visible_category_intents:
                label = str(group["label"])
                visible_attribute_bucket = str(
                    group.get("visible_attribute_bucket") or ""
                ).strip()
                matched = False
                if visible_attribute_bucket:
                    matched = _product_visible_attribute_label_matches(
                        visible_attributes,
                        bucket=visible_attribute_bucket,
                        label=label,
                    )
                if not matched:
                    matched = _normalized_intent_terms_match(
                        visible_category_blob,
                        list(group["product_terms"]),
                    )
                if matched:
                    matched_visible_category_labels.append(label)
            if active_visible_category_intents and not matched_visible_category_labels:
                continue

            matched_visible_attribute_labels = []
            for group in active_visible_attribute_intents:
                label = str(group["label"])
                visible_attribute_bucket = str(
                    group.get("visible_attribute_bucket") or ""
                ).strip()
                matched = False
                if visible_attribute_bucket:
                    matched = _product_visible_attribute_label_matches(
                        visible_attributes,
                        bucket=visible_attribute_bucket,
                        label=label,
                    )
                if not matched:
                    matched = _normalized_intent_terms_match(
                        visible_attribute_blob,
                        list(group["product_terms"]),
                    )
                if matched:
                    matched_visible_attribute_labels.append(label)
            if active_visible_attribute_intents and (
                len(matched_visible_attribute_labels)
                < len(active_visible_attribute_intents)
            ):
                continue

            matched_visible_option_labels = []
            for group in active_visible_option_intents:
                label = str(group["label"])
                if label in visible_option_labels:
                    matched_visible_option_labels.append(label)
            if active_visible_option_intents and (
                len(matched_visible_option_labels) < len(active_visible_option_intents)
            ):
                continue

            if active_ingredient_intents:
                product_skin_care_categories = {
                    label
                    for label in visible_attributes.get("product_category", [])
                    if label in _SKINCARE_INGREDIENT_CATEGORY_LABELS
                }
                for label in _SKINCARE_INGREDIENT_CATEGORY_LABELS:
                    if _normalized_intent_term_match(visible_category_blob, label):
                        product_skin_care_categories.add(label)
                if not product_skin_care_categories:
                    continue
                matched_ingredient_ids = []
                for group in active_ingredient_intents:
                    ingredient_id = str(group.get("ingredient_id") or "").strip()
                    if ingredient_id and (
                        ingredient_id in ingredient_ids
                        or _ingredient_alias_matches_text(visible_text_blob, ingredient_id)
                    ):
                        matched_ingredient_ids.append(ingredient_id)
                if len(matched_ingredient_ids) < len(active_ingredient_intents):
                    continue

            filtered_products.append(product)
        products = filtered_products

    category = str(filters.category or "").strip().lower()
    if category:
        products = [
            product
            for product in products
            if category in str(product.get("product_type") or "").lower()
        ]

    if canonical_query:
        products = [product for product in products if canonical_query.allows_price(product.get("price"), product.get("currency"))]
    elif filters.price_min is not None:
        products = [
            product
            for product in products
            if product.get("price") is not None and float(product["price"]) >= float(filters.price_min)
        ]
    if not canonical_query and filters.price_max is not None:
        products = [
            product
            for product in products
            if product.get("price") is not None and float(product["price"]) <= float(filters.price_max)
        ]
    if bool(filters.in_stock_only):
        products = [
            product
            for product in products
            if bool(product.get("in_stock"))
            or int(product.get("inventory_quantity") or 0) > 0
        ]

    total = len(products)
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit
    page_items = products[start_idx:end_idx]
    if not page_items:
        if not canonical_sig_mode:
            return None
        return {
            "products": [],
            "total": total,
            "page": page,
            "page_size": 0,
            "reply": None,
            "metadata": {
                "query_source": "pivot_catalog_sig_multi",
                "catalog_entity_mode": "canonical_sig",
                "canonical_identity_required": True,
                "direct_external_seed_lane": False,
                "fallback_triggered": False,
                **canonical_recall_metadata,
            },
        }

    internal_count = sum(1 for item in pivot_result.items if item.catalog_track == "internal_merchant")
    external_count = sum(1 for item in pivot_result.items if item.catalog_track == "external_referral")
    return {
        "products": page_items,
        "total": total,
        "page": page,
        "page_size": len(page_items),
        "reply": None,
        "metadata": {
            "query_source": (
                "pivot_catalog_sig_multi"
                if canonical_sig_mode
                else "pivot_semantic_core_multi"
            ),
            "catalog_entity_mode": "canonical_sig" if canonical_sig_mode else None,
            "canonical_identity_required": canonical_sig_mode,
            "direct_external_seed_lane": not canonical_sig_mode,
            **canonical_recall_metadata,
            "query_semantic_class": query_semantic_class,
            "brand_category_anchor_terms": brand_anchor_terms,
            "brand_category_anchor_matched": brand_anchor_matched,
            "brand_category_anchor_source": brand_anchor_source,
            "fetched_at": datetime.utcnow().isoformat(),
            "pivot_rollout_mode": "serve",
            "pivot_rollout_guard_passed": True,
            "pivot_include_external": (
                False if canonical_sig_mode else PIVOT_MULTI_SERVE_INCLUDE_EXTERNAL
            ),
            "pivot_include_incentives": PIVOT_MULTI_SERVE_INCLUDE_INCENTIVES,
            "pivot_internal_item_count": internal_count,
            "pivot_external_item_count": external_count,
            "pivot_total_items": int(pivot_result.total or len(pivot_result.items)),
            "primary_path_used": "pivot_semantic_core_multi",
            "fallback_triggered": False,
            "fallback_reason": None,
            "external_seed_executed": external_count > 0,
            "external_seed_rows_built": external_count,
            "internal_raw_count": internal_count,
            "external_raw_count": external_count,
            "merged_pre_limit_count": total,
            "final_returned_count": len(page_items),
        },
    }


async def _shadow_find_products_multi_via_pivot(
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
    served_result: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        result = await _handle_find_products_multi_via_pivot(payload, request_metadata)
        diff_summary = (
            _build_pivot_multi_shadow_diff_summary(served_result, result)
            if isinstance(served_result, dict)
            else None
        )
        if diff_summary:
            source_normalized = _normalize_surface_source((request_metadata or {}).get("source"))
            query_semantic_class = str(
                ((served_result or {}).get("metadata") or {}).get("query_semantic_class")
                or _classify_query_semantic_class(payload.search.query)
                or "default"
            ).strip().lower() or "default"
            record_catalog_pivot_shadow_compare(
                source=source_normalized or "unknown",
                page_bucket=_pivot_multi_page_bucket(payload.search.page or 1),
                query_semantic_class=query_semantic_class,
                served_path=str(diff_summary.get("served_query_source") or "unknown"),
                shadow_path=str(diff_summary.get("pivot_shadow_query_source") or "pivot_semantic_core_multi"),
                top1_same=bool(diff_summary.get("pivot_shadow_top1_same")),
                overlap_ratio=float(diff_summary.get("pivot_shadow_overlap_ratio") or 0.0),
                returned_count_delta=int(diff_summary.get("pivot_shadow_returned_count_delta") or 0),
                internal_share_delta=float(diff_summary.get("pivot_shadow_internal_share_delta") or 0.0),
                external_share_delta=float(diff_summary.get("pivot_shadow_external_share_delta") or 0.0),
                no_result_mismatch=bool(diff_summary.get("pivot_shadow_no_result_mismatch")),
                estimated_price_delta_ratio=diff_summary.get("pivot_shadow_estimated_price_delta_ratio"),
                bad_price_anomaly=bool(diff_summary.get("pivot_shadow_bad_price_anomaly")),
            )
        logger.info(
            "pivot.multi.shadow.diff" if diff_summary else "pivot.multi.shadow.result",
            extra={
                "query": str(payload.search.query or "").strip(),
                "served": bool(result and result.get("products")),
                "returned_count": len((result or {}).get("products") or []),
                "metadata": (result or {}).get("metadata") or {},
                "diff_summary": diff_summary or {},
            },
        )
    except Exception as exc:  # pragma: no cover - observational path
        logger.info(
            "pivot.multi.shadow.failed",
            extra={
                "query": str(payload.search.query or "").strip(),
                "error": str(exc),
            },
        )


def _maybe_schedule_pivot_multi_shadow_compare(
    *,
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
    background_tasks: BackgroundTasks,
    served_result: Optional[Dict[str, Any]],
    source_normalized: str,
    page: int,
    dedup_cache_hit: bool = False,
    dedup_inflight_joined: bool = False,
) -> bool:
    if not PIVOT_MULTI_SHADOW_ENABLED:
        return False
    if dedup_cache_hit or dedup_inflight_joined:
        return False
    if not str(payload.search.query or "").strip():
        return False
    if not _pivot_multi_rollout_allowed(
        source_normalized=source_normalized,
        page=page,
        mode="shadow",
    ):
        return False
    if not isinstance(served_result, dict):
        return False
    served_products = served_result.get("products")
    if not isinstance(served_products, list):
        return False
    served_metadata = served_result.get("metadata")
    served_metadata = served_metadata if isinstance(served_metadata, dict) else {}
    if str(served_metadata.get("query_source") or "").strip() == "pivot_semantic_core_multi":
        return False

    background_tasks.add_task(
        _shadow_find_products_multi_via_pivot,
        payload.model_copy(deep=True),
        dict(request_metadata or {}),
        copy.deepcopy(served_result),
    )
    return True


def _stable_external_product_id(url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    return "ext_" + hashlib.sha256(u.encode("utf-8")).hexdigest()[:24]


def _ensure_seed_data_obj(val: Any) -> Dict[str, Any]:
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


#: ingestion.SEED_VARIANT_URL_SOURCE (spelled here so the route imports no ingestion code; a test pins the two).
_SEED_VARIANT_URL_SOURCE = "shade_fold_listing"


def _normalize_seed_variants(seed_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = seed_data.get("variants")
    if not isinstance(raw, list):
        return []

    variants: List[Dict[str, Any]] = []
    for idx, v in enumerate(raw):
        if not isinstance(v, dict):
            continue
        variant_id = v.get("variant_id") or v.get("id") or v.get("sku") or f"ext_variant_{idx + 1}"
        price_amount = v.get("price_amount") or v.get("price") or v.get("amount") or v.get("value")
        price_currency = v.get("price_currency") or v.get("currency")
        variants.append(
            {
                "variant_id": str(variant_id),
                "title": v.get("title") or v.get("name"),
                "price": {
                    "price_amount": price_amount,
                    "currency": price_currency,
                },
                "availability": v.get("availability"),
                "image_url": v.get("image_url") or v.get("image"),
                # Either stored shape -> the {name: value} mapping THIS lane has
                # always emitted. The field was a raw passthrough of a column
                # only ever written as a mapping, and the enrichment lane now
                # writes a list of pairs into it. Normalising here keeps this
                # lane's own output shape unchanged, which is the conservative
                # choice: flipping a public field's type as a side effect of a
                # writer-side change is not something to do on the strength of
                # having traced the consumers we happened to look at.
                "options": seed_variant_options_as_mapping(v.get("options")),
            }
        )
        # The listing THIS variant is sold on, when it is not the seed's own destination: the retailer lane's
        # shade fold writes it on a variant taken from another listing (ingestion._build_seed_inserts), stamped
        # with its source. Only that one is kept: other writers store a variant "url" as well (a raw ?variant=
        # link on the seed's own page), which this public projection never served and must not start to, as it
        # bypasses the attributed destination_url. Every other seed projects exactly as before. A buyer link
        # built for a SELECTED variant should open this page, attributed like destination_url.
        variant_url = str(v.get("url") or "").strip()
        if (v.get("url_source") == _SEED_VARIANT_URL_SOURCE
                and variant_url.lower().startswith(("https://", "http://"))):
            variants[-1]["url"] = variant_url
        if len(variants) >= 30:
            break
    return variants


def _seed_domain_from_url(url: Optional[str]) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    host = (parsed.netloc or "").strip()
    if not host:
        return ""
    if "@" in host:
        host = host.split("@")[-1]
    if ":" in host:
        host = host.split(":")[0]
    return host.lower()


def _offer_destination_host(url: Optional[str]) -> str:
    """The host two offers must share to be the SAME destination, for dedupe.

    Deliberately not `_format_domain_display_name`, which returns a human label
    ("Ulta Official Site"), and deliberately stripping only `www.`: collapsing
    `shop.` or `store.` too would merge storefronts that can genuinely differ,
    and over-merging here DROPS a real competing offer, which is the worse error.
    """
    host = _seed_domain_from_url(url)
    return host[4:] if host.startswith("www.") else host


_OFFERS_RESOLVE_MARKET_CODE = re.compile(r"[A-Z]{2}")


def _offers_resolve_market_unnamed(raw: Any) -> bool:
    """Absent, null or a blank string: the request names no market (the gateway's marketIsUnnamed)."""
    return raw is None or (isinstance(raw, str) and not raw.strip())


def _normalized_offers_resolve_market(raw: Any) -> Optional[str]:
    """The caller's market as a code (trimmed, upper-cased), or None when it names none."""
    if _offers_resolve_market_unnamed(raw) or not isinstance(raw, str):
        return None
    return market_registry.normalize_market(raw)


def _offers_resolve_market_refusal(raw: Any) -> Optional[Dict[str, Any]]:
    """offers.resolve's named refusal for a market it cannot answer for, or None (unnamed, or listed).

    The vocabulary is the gateway get_offers door's: `market_invalid` (not a two-letter code; the value is
    never echoed) and `market_not_priced` (a well-formed code that is not one of the market registry's
    pricing regions: not listed (DE, ZZ), or listed without pricing (NZ))."""
    if _offers_resolve_market_unnamed(raw):
        return None
    code = market_registry.normalize_market(raw) if isinstance(raw, str) else ""
    if not _OFFERS_RESOLVE_MARKET_CODE.fullmatch(code):
        return {
            "status": "error",
            "offers": [],
            "offers_count": 0,
            "error": {
                "code": "MARKET_INVALID",
                "reason": "market_invalid",
                "message": "`market` is not an ISO 3166-1 alpha-2 country code; nothing was looked up. "
                           "Send the buyer's country as two letters; a market is never guessed.",
            },
        }
    # PRICED = a measured pricing region of the registry (pricing_region_currency, the gateway's
    # BUYER_REGION_CURRENCY map), not merely listed: NZ is listed with pricing_region false, the gateway
    # prices nothing there, and this door answers it as the gateway does. Read here only; the registry and
    # its other readers are unchanged.
    if code not in market_registry.pricing_region_currency():
        return {
            "status": "error",
            "offers": [],
            "offers_count": 0,
            "market": code,
            "error": {
                "code": "MARKET_NOT_PRICED",
                "reason": "market_not_priced",
                "message": f"No offer is priced for a buyer in {code}; nothing was looked up, and a request for "
                           f"{code} is never answered as another market.",
            },
        }
    return None


def _declared_buyer_currency(market_hint: Optional[str]) -> Optional[str]:
    """The currency of the market the caller declared, or None when it declared none or the
    market registry does not list it (then no currency rule applies)."""
    if not market_hint:
        return None
    entry = market_registry.market_or_none(market_hint)
    return str((entry or {}).get("currency") or "").strip().upper() or None


def _offers_in_buyer_currency(
    offers: List[Dict[str, Any]], market_hint: Optional[str]
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """(offers priced in the declared market's currency, {dropped currency: count}).

    Unchanged when no market is declared or the registry does not list it."""
    expected = _declared_buyer_currency(market_hint)
    if not expected:
        return offers, {}
    kept: List[Dict[str, Any]] = []
    dropped: Dict[str, int] = {}
    for offer in offers:
        currency = str((offer or {}).get("currency") or "").strip().upper()
        if currency == expected:
            kept.append(offer)
        else:
            key = currency or "none"
            dropped[key] = dropped.get(key, 0) + 1
    return kept, dropped


# ── offers.resolve over a RESOLVED content_key group (cross-merchant matching M2) ──────────────
#
# OFF by default (OFFERS_RESOLVE_GROUP_SEED_SIBLINGS). Read per request, so it flips without a
# restart. With it off -- or on, for a product whose group is not RESOLVED -- the handler returns
# the bytes it did before.
#
# A content_key is sha(brand::title::gtin) and deliberately non-unique: two listings sharing one are
# a brand+title (or GTIN) collision, not a judgement that they sell the same item -- a 30 ml and a
# 100 ml of one title land on one key. So sharing a key proves nothing about size, and comparing
# their prices would call a mini the "best price". A group is RESOLVED, member by member, only on
# evidence that the listings are the same item, and in phase 1 there is ONE kind of evidence: the
# MATCHER's verdict. A listing is resolved only when an APPLIED (not reverted) identity-engine move
# of the cross_merchant_same_size strategy joined it AND that proposal carries a valid
# `evidence.matcher_verdict` (`_valid_matcher_verdict`: same_size true, a tier, a parsed size, the
# matched offers). Raw GTIN equality is NOT evidence here: a GTIN is reused across shades and sizes
# (an OPI lacquer key carries Big Apple Red and Malaga Wine), and the matcher's T0a tier already
# judges a GTIN with its pollution, validity and same-size checks -- get_offers trusts the verdict.
# Only resolved listings are siblings; a call naming an unresolved listing is answered as before.
OFFERS_RESOLVE_GROUP_SEED_SIBLINGS_ENV = "OFFERS_RESOLVE_GROUP_SEED_SIBLINGS"
# At most this many listings of one content_key are read. Phase 1 merges same-size listings under ONE
# brand anchor (star topology) and a real group has a handful of hosts; 25 is several times that,
# while a degenerate key (a placeholder title on hundreds of rows) cannot fan out. The named listing
# sorts first, so the cut never drops the caller's own row.
OFFERS_RESOLVE_GROUP_SIBLING_LIMIT = 25
# Sibling seed rows put through the gates per request, and per destination host. Every gated row can
# cost a recovery-task read, a preflight and a mint, so the lane is bounded in rows AND in time.
OFFERS_RESOLVE_GROUP_SIBLING_SEED_LIMIT = 25
OFFERS_RESOLVE_GROUP_SIBLING_SEEDS_PER_HOST = 2
# The whole lane's wall clock. Past it, the lane serves what it has and says so (`deadline_hit`).
OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS = 1.5
# The strategy name is the engine's (be#2637 adds CROSS_MERCHANT_SAME_SIZE and reserves it for M4);
# read from there when present so the two can never drift, the literal until then.
try:
    from services.identity_resolution import CROSS_MERCHANT_SAME_SIZE as _CROSS_MERCHANT_SAME_SIZE
except ImportError:  # be#2637 not on this base yet
    _CROSS_MERCHANT_SAME_SIZE = "cross_merchant_same_size"
RESOLVED_GROUP_STRATEGIES = (_CROSS_MERCHANT_SAME_SIZE,)
RESOLVED_GROUP_KINDS = ("attach_membership", "merge_content_key")


def _group_seed_siblings_mode() -> str:
    """"off" | "on" | "shadow", read per request.

    on     -- 1 / true / yes / on (the values `_env_bool` reads as true, unchanged).
    shadow -- the response is the OFF response, byte for byte; after it is built, a resolved group's
              group-mode best price is computed off the request path and logged
              (`_schedule_group_shadow`).
    off    -- unset, 0 / false / no / off, and ANY other value: an unrecognised spelling is never
              read as on (as `_env_bool`'s default was) and never as shadow."""
    raw = (os.getenv(OFFERS_RESOLVE_GROUP_SEED_SIBLINGS_ENV) or "").strip().lower()
    if raw == "shadow":
        return "shadow"
    if raw in {"1", "true", "yes", "on"}:
        return "on"
    return "off"


# ── offers.resolve: the seed ATTACHED to a signature's catalog row ────────────────────────────
#
# OFF by default. Read per request, so it flips without a restart; unset, falsy or any
# unrecognised spelling is off, and off sends neither statement below.
OFFERS_RESOLVE_ATTACHED_SEED_ARM_ENV = "OFFERS_RESOLVE_ATTACHED_SEED_ARM"
OFFERS_RESOLVE_ATTACHED_SEED_ARM_QUERY = "external_seed_by_signature_attached_key"


def _attached_seed_arm_enabled() -> bool:
    raw = (os.getenv(OFFERS_RESOLVE_ATTACHED_SEED_ARM_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


async def _fetch_signature_attached_seed_rows(
    db: Any,
    *,
    sig_aliases: List[str],
    market_hint: Optional[str],
    limit: int,
) -> List[Any]:
    """The active seeds attached to the MINTED catalog row a signature names, or [].

    Minted rows only: the catalog row must carry the enrichment drain's `source_system`
    (MINTED_SOURCE_SYSTEM). A connected merchant row, or a mirror row whose own seed is gone,
    gets nothing from this arm even when a seed is attached to its `product_key`; those rows keep
    the answer they have with the flag off.

    Merchant scope: a request's `product.merchant_id` does NOT narrow this arm, the same as the
    signature arm before it. A signature names one catalog row whoever the caller scoped to, and
    the seed's seller is the store on the seed, not the row's merchant. (The group lane differs:
    it skips a scoped request.)

    Otherwise the same rules the group lane's attached join applies (`_fetch_resolved_group`):
      * the catalog row is not withdrawn (its suppression pair) -- a withdrawn listing lends its
        seed to nobody;
      * the seed is `active` and past the shared quarantine anti-join;
      * the seed is priced in the buyer market's currency (`seed_serving_currency`: a caller that
        names no market is a US buyer; a market with no known currency gets no seed).
    Stock, freshness, the outbound allowlist and every other gate run downstream, on the rows.
    Rows come newest first with the seed id as the last sort key: the drain writes all of one
    product's seeds in one transaction, so their timestamps tie, and without the id the order
    (and which rows survive `limit`) would be the scan's.
    Two single-table statements, as the signature arm: the quarantine anti-join reads unqualified
    seed columns. The second is an equality probe on `attached_product_key`
    (idx_external_product_seeds_attached, migration 044).
    """
    serving_currency = seed_serving_currency(market_hint)
    if not sig_aliases or serving_currency is None:
        return []
    key_rows = await asyncio.wait_for(
        db.fetch_all(
            """
            SELECT product_key
            FROM catalog_products
            WHERE pivota_signature_id = ANY(:sig_aliases)
              AND source_system = :minted_source_system
              AND suppressed_at IS NULL
              AND suppression_reason IS NULL
            LIMIT 8
            """,
            {"sig_aliases": sig_aliases, "minted_source_system": MINTED_SOURCE_SYSTEM},
        ),
        timeout=OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS,
    )
    product_keys = sorted(
        {str(_row_to_dict(row).get("product_key") or "").strip() for row in key_rows or []} - {""}
    )
    if not product_keys:
        return []
    rows = await asyncio.wait_for(
        db.fetch_all(
            f"""
            SELECT *
            FROM external_product_seeds
            WHERE attached_product_key = ANY(:product_keys)
              AND status = 'active'
              AND {SEED_SERVING_CURRENCY_CLAUSE}
            {_seed_quarantine_clause()}{_seed_exclusion_clause()}
            ORDER BY updated_at DESC, created_at DESC, id ASC
            LIMIT :limit
            """,
            {"product_keys": product_keys, "serving_currency": serving_currency, "limit": limit},
        ),
        timeout=OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS,
    )
    return list(rows or [])


def _remaining_timeout(deadline: float, cap: float) -> float:
    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise asyncio.TimeoutError("group sibling budget spent")
    return max(0.05, min(cap, remaining))


_MATCHER_TIERS = frozenset({"T0a", "T0b", "T0c"})
_MATCHER_SIZE_UNITS = frozenset({"ml", "g", "count"})


def _per_variant_sku_key(value: Any) -> bool:
    """A catalog_skus key that names ONE variant: it contains ingestion.VARIANT_SKU_INFIX (`::v:`;
    the promoter's `::v::` contains it too) and is never the one-per-product `<pk>::canonical`
    placeholder (ingestion.SKU_SUFFIX) the mirror and the canonical lane hang a product-grain offer
    on. Exactly be#2637's `is_variant_sku_key`."""
    from services.catalog_enrichment_agent.ingestion import SKU_SUFFIX, VARIANT_SKU_INFIX

    return isinstance(value, str) and bool(value.strip()) and VARIANT_SKU_INFIX in value and not value.endswith(SKU_SUFFIX)


def _sku_key_on_moved_listing(sku_key: Any, moved_product_keys: Sequence[str]) -> bool:
    """`sku_key` is `<one of the moved product keys>::v:<non-empty variant>` (the promoter's `::v::`
    included): a matched offer is a variant of a row the proposal really moves, never another
    product's SKU and never an empty variant part. Exactly be#2637's `sku_key_on_moved_listing`."""
    from services.catalog_enrichment_agent.ingestion import VARIANT_SKU_INFIX

    if not _per_variant_sku_key(sku_key):
        return False
    for pk in moved_product_keys:
        prefix = f"{pk}{VARIANT_SKU_INFIX}"
        if sku_key.startswith(prefix) and sku_key[len(prefix):].lstrip(":").strip():
            return True
    return False


def _proposal_moved_keys(kind: Optional[str], evidence: Dict[str, Any]) -> List[str]:
    """The product keys a membership proposal MOVES, from its evidence as the engine writes it:
    attach_membership -> `listing_product_key`; merge_content_key -> `from_product_keys` (a list;
    the jsonb column may arrive as text). Exactly be#2637's `_moved_product_keys`."""
    if kind == "attach_membership":
        keys = [evidence.get("listing_product_key")]
    elif kind == "merge_content_key":
        moved = evidence.get("from_product_keys")
        if isinstance(moved, str):
            try:
                moved = json.loads(moved)
            except ValueError:
                moved = None
        keys = list(moved) if isinstance(moved, (list, tuple)) else []
    else:
        keys = []
    return [k for k in keys if isinstance(k, str) and k.strip()]


def _valid_matcher_verdict(kind: Optional[str], verdict: Any,
                           moved_product_keys: Sequence[str] = ()) -> bool:
    """Is `verdict` a valid same-size matcher verdict (contract v3) for a proposal of `kind`?

    THE SAME RULE as be#2637's shared validator (services/identity_resolution
    .validate_matcher_verdict(kind, evidence, strategy) -> problems), kept here so this PR does not
    depend on that one merging first; tests/test_offers_resolve_group_siblings.py pins both to one
    case list. M4 writes the verdict and #2637 reserves its strategy, so only the matcher can
    produce it:
      strategy 'cross_merchant_same_size'; same_size exactly true; rule_version non-empty;
      tier T0a | T0b | T0c; size {value: a number > 0, unit: ml | g | count, pack: an integer >= 1};
      matched_offers: a NON-EMPTY list of {offer_id, sku_key}, each a non-empty string and the
        sku_key a PER-VARIANT one of a row the proposal MOVES (`_sku_key_on_moved_listing` against
        `moved_product_keys`, `_proposal_moved_keys`) -- the matched size's offers. The pin is
        (offer_id, sku_key); price, currency, size and market on an offer are INFORMATIONAL and never
        read here;
      matched_seeds: a list (may be empty) of {seed_id: non-empty string, variant_id: string|null};
      merge_content_key also needs from_key_single_size exactly true.
    (The proposal's own `evidence.proposer` is checked beside it, in `_matcher_verdict`.)"""
    if isinstance(verdict, str):
        try:
            verdict = json.loads(verdict)
        except ValueError:
            return False
    if not isinstance(verdict, dict):
        return False
    size = verdict.get("size")
    offers = verdict.get("matched_offers")
    seeds = verdict.get("matched_seeds")
    number = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)  # noqa: E731
    text = lambda x: isinstance(x, str) and bool(x.strip())  # noqa: E731
    return bool(
        verdict.get("strategy") == _CROSS_MERCHANT_SAME_SIZE
        and verdict.get("same_size") is True
        and text(verdict.get("rule_version"))
        and verdict.get("tier") in _MATCHER_TIERS
        and isinstance(size, dict)
        and number(size.get("value")) and size["value"] > 0
        and size.get("unit") in _MATCHER_SIZE_UNITS
        and isinstance(size.get("pack"), int) and not isinstance(size.get("pack"), bool) and size["pack"] >= 1
        and isinstance(offers, list) and offers
        and all(isinstance(o, dict) and text(o.get("offer_id"))
                and _sku_key_on_moved_listing(o.get("sku_key"), moved_product_keys) for o in offers)
        and isinstance(seeds, list)
        and all(isinstance(e, dict) and text(e.get("seed_id"))
                and (e.get("variant_id") is None or text(e.get("variant_id"))) for e in seeds)
        and (kind != "merge_content_key" or verdict.get("from_key_single_size") is True)
    )


def _matcher_verdict(p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The proposal's `evidence.matcher_verdict` as a dict, when the proposal was written by the
    strategy's own module (`evidence.proposer`) and the verdict is valid (`_valid_matcher_verdict`)."""
    if p.get("proposer") != _CROSS_MERCHANT_SAME_SIZE:
        return None
    v = p.get("matcher_verdict")
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return v if _valid_matcher_verdict(p.get("kind"), v, _proposal_moved_keys(p.get("kind"), p)) else None


def _resolved_group_members(
    members: List[Dict[str, Any]], proposals: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], set, Dict[str, set]]:
    """(the members a valid matcher verdict joined, the (offer_id, sku_key) pairs those verdicts
    matched, {seed_id: the variant ids matched, None = the seed's one variant}).

    ONE SIZE PER KEY: when the valid verdicts on a content_key disagree on (value, unit, pack), that
    key resolves NOTHING -- two "same size" verdicts of different sizes cannot both be the group.
    When the call named a listing (`is_anchor`), that listing must itself be resolved, and only its
    content_key's resolved members count -- an unresolved listing that collides onto a resolved
    key does not inherit the group. A bare content_key names no listing: its resolved members."""
    engine: Dict[str, set] = {}
    sizes: Dict[str, set] = {}
    offers: Dict[str, set] = {}
    seeds: Dict[str, Dict[str, set]] = {}
    for p in proposals:
        verdict = _matcher_verdict(p)
        if verdict is None:
            continue
        ck = str(p.get("content_key") or "")
        size = verdict["size"]
        sizes.setdefault(ck, set()).add((float(size["value"]), size["unit"], int(size["pack"])))
        engine.setdefault(ck, set()).update(_proposal_joined_keys(p))
        offers.setdefault(ck, set()).update((o["offer_id"].strip(), o["sku_key"].strip()) for o in verdict["matched_offers"])
        for e in verdict["matched_seeds"]:
            seeds.setdefault(ck, {}).setdefault(e["seed_id"].strip(), set()).add(
                e["variant_id"].strip() if isinstance(e.get("variant_id"), str) else None
            )
    one_size = {ck for ck, found in sizes.items() if len(found) == 1}
    resolved = [m for m in members
                if str(m.get("content_key") or "") in one_size
                and str(m.get("product_key")) in engine.get(str(m.get("content_key") or ""), set())]
    anchors = [m for m in members if m.get("is_anchor")]
    if anchors:
        anchor_keys = {str(m.get("content_key")) for m in resolved if m.get("is_anchor")}
        resolved = [m for m in resolved if str(m.get("content_key")) in anchor_keys]
    keys = {str(m.get("content_key") or "") for m in resolved}
    matched_offers = set().union(*(offers.get(ck, set()) for ck in keys)) if keys else set()
    matched_seeds: Dict[str, set] = {}
    for ck in keys:
        for seed_id, vids in seeds.get(ck, {}).items():
            matched_seeds.setdefault(seed_id, set()).update(vids)
    return resolved, matched_offers, matched_seeds


def _proposal_joined_keys(p: Dict[str, Any]) -> set:
    """The listings an applied move joined, read from the proposal's EVIDENCE as the engine writes it
    (services/identity_resolution, be#2637): attach_membership -> `listing_product_key` + the keeper;
    merge_content_key -> `from_product_keys` + the keeper. Nothing else counts."""
    keys: set = set()
    keeper = str(p.get("keeper_product_key") or "").strip()
    if p.get("kind") == "attach_membership":
        keys.add(str(p.get("listing_product_key") or "").strip())
    elif p.get("kind") == "merge_content_key":
        moved = p.get("from_product_keys")
        if isinstance(moved, str):
            try:
                moved = json.loads(moved)
            except ValueError:
                moved = None
        keys.update(str(k).strip() for k in (moved if isinstance(moved, list) else []))
    keys.discard("")
    return keys | {keeper} if keys and keeper else set()


def _seed_row_host(row: Dict[str, Any]) -> str:
    return (
        _offer_destination_host(row.get("canonical_url"))
        or _offer_destination_host(row.get("destination_url"))
        or _offer_destination_host(f"https://{row.get('domain')}" if row.get("domain") else None)
    )


async def _read_resolved_members(db: Any, *, aliases: List[str], deadline: float) -> Dict[str, Any]:
    """{members, resolved, matched_offers, matched_seeds}: the listings on the caller's content_key(s)
    (each with `is_anchor`: the call named it by signature or product_key) and the RESOLVED ones among
    them (`_resolved_group_members`). The two reads the sibling lane and the catalog arm's
    resolved-only mode share. A failed listings read raises; a failed proposals read is "no engine
    evidence", so nothing beyond the named listings resolves."""
    out: Dict[str, Any] = {"members": [], "resolved": [], "matched_offers": set(), "matched_seeds": {}}
    if not aliases:
        return out
    cap = min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0)
    out["members"] = members = [
        _row_to_dict(r)
        for r in (
            await asyncio.wait_for(
                db.fetch_all(
                    """
                    SELECT s.product_key, s.source_ref, s.source_product_id, s.content_key,
                           (s.pivota_signature_id = ANY(:aliases)
                            OR s.product_key = ANY(:aliases)) AS is_anchor
                      FROM catalog_products s
                     WHERE s.content_key IN (
                           SELECT a.content_key FROM catalog_products a
                            WHERE (a.pivota_signature_id = ANY(:aliases)
                                   OR a.product_key = ANY(:aliases)
                                   OR a.content_key = ANY(:aliases))
                              AND a.content_key IS NOT NULL
                              AND a.suppressed_at IS NULL
                              AND a.suppression_reason IS NULL)
                       AND s.suppressed_at IS NULL
                       AND s.suppression_reason IS NULL
                     ORDER BY (s.pivota_signature_id = ANY(:aliases)
                               OR s.product_key = ANY(:aliases)) DESC,
                              s.product_key ASC
                     LIMIT :limit
                    """,
                    {"aliases": aliases[:16], "limit": OFFERS_RESOLVE_GROUP_SIBLING_LIMIT},
                ),
                timeout=_remaining_timeout(deadline, cap),
            )
            or []
        )
    ]
    if len(members) < 2:
        return out
    try:
        proposals = [
            _row_to_dict(r)
            for r in (
                await asyncio.wait_for(
                    db.fetch_all(
                        """
                        SELECT content_key, kind, keeper_product_key,
                               evidence->>'listing_product_key' AS listing_product_key,
                               evidence->'from_product_keys' AS from_product_keys,
                               evidence->'matcher_verdict' AS matcher_verdict,
                               evidence->>'proposer' AS proposer
                          FROM identity_resolution_proposals
                         WHERE content_key = ANY(:cks)
                           AND status = 'applied'
                           AND kind = ANY(:kinds)
                           AND strategy = ANY(:strategies)
                         ORDER BY applied_at DESC NULLS LAST, proposal_id ASC
                         LIMIT 200
                        """,
                        {"cks": sorted({str(m["content_key"]) for m in members if m.get("content_key")}),
                         "kinds": list(RESOLVED_GROUP_KINDS), "strategies": list(RESOLVED_GROUP_STRATEGIES)},
                    ),
                    timeout=_remaining_timeout(deadline, cap),
                )
                or []
            )
        ]
    except Exception as e:  # noqa: BLE001 -- no engine evidence read is "not engine-resolved"
        logger.info("offers.resolve.group_siblings.proposals_unread", extra={"error": type(e).__name__})
        proposals = []
        # Said, not just logged: "nothing resolved" here is no judgement, and a count built on it
        # (the catalog arm's shadow) would read as one.
        out["proposals_unread"] = True
    out["resolved"], out["matched_offers"], out["matched_seeds"] = _resolved_group_members(members, proposals)
    # The keeper listing(s) the valid verdicts of each resolved content_key name (P5's partner-input
    # resolution answers a resolved group by its keeper: `_partner_input_group_keeper`).
    resolved_cks = {str(m.get("content_key") or "") for m in out["resolved"]}
    keepers: Dict[str, set] = {}
    for p in proposals:
        ck = str(p.get("content_key") or "")
        keeper = str(p.get("keeper_product_key") or "").strip()
        if ck in resolved_cks and keeper and _matcher_verdict(p) is not None:
            keepers.setdefault(ck, set()).add(keeper)
    out["keepers"] = keepers
    return out


async def _fetch_resolved_group(
    db: Any,
    *,
    aliases: List[str],
    market_hint: Optional[str],
    deadline: float,
    resolution: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """{members, resolved, matched_offers, matched_seeds, rows}: the caller's content_key group, its
    RESOLVED members, the catalog offers and seeds their matcher verdicts matched, and the
    active seeds of those members (the seed lane's three joins -- `source_ref`, `source_product_id`
    = `external_product_id`, `attached_product_key` -- plus its status, quarantine and, as the
    identity and fuzzy fallbacks do, the buyer market's serving currency: a caller with no market is
    a US buyer, and a seed it never named must not set its currency)."""
    # `resolution`: `_read_resolved_members` already run for these aliases (the handler keeps it, so a
    # failed seed read below still leaves the catalog arm a resolution it need not read again).
    if resolution is None:
        resolution = await _read_resolved_members(db, aliases=aliases, deadline=deadline)
    out: Dict[str, Any] = {**resolution, "rows": []}
    resolved = out["resolved"]
    cap = min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0)
    serving_currency = seed_serving_currency(market_hint)
    if len(resolved) < 2 or serving_currency is None:
        return out

    def _vals(key: str) -> List[str]:
        return sorted({str(m.get(key) or "").strip() for m in resolved} - {""})

    rows = await asyncio.wait_for(
        db.fetch_all(
            f"""
            SELECT *
              FROM external_product_seeds
             WHERE status = 'active'
               AND (id = ANY(:seed_ids)
                    OR external_product_id = ANY(:external_ids)
                    OR attached_product_key = ANY(:product_keys))
               AND {SEED_SERVING_CURRENCY_CLAUSE}
             {_seed_quarantine_clause()}{_seed_exclusion_clause()}
             ORDER BY updated_at DESC, created_at DESC
             LIMIT :limit
            """,
            {
                # "" pads an empty arm with a typed, match-nothing value, as the sig lane does.
                "seed_ids": _vals("source_ref") or [""],
                "external_ids": _vals("source_product_id") or [""],
                "product_keys": _vals("product_key") or [""],
                "serving_currency": serving_currency,
                "limit": 2 * OFFERS_RESOLVE_GROUP_SIBLING_SEED_LIMIT,
            },
        ),
        timeout=_remaining_timeout(deadline, cap),
    )
    out["rows"] = [_row_to_dict(r) for r in rows or []]
    return out


def _sibling_rows_to_gate(rows: List[Dict[str, Any]], *, considered: set, held_hosts: set) -> Tuple[List[Dict[str, Any]], int]:
    """(rows worth gating, how many were skipped). BEFORE any offer or link is minted: a row another
    lane already gated, a row whose host an earlier offer already holds, a host's third row, and
    everything past the lane's row cap are skipped."""
    kept: List[Dict[str, Any]] = []
    per_host: Dict[str, int] = {}
    for row in rows:
        if str(row.get("id") or "").strip() in considered:
            continue
        host = _seed_row_host(row)
        if host and host in held_hosts:
            continue
        if host and per_host.get(host, 0) >= OFFERS_RESOLVE_GROUP_SIBLING_SEEDS_PER_HOST:
            continue
        per_host[host] = per_host.get(host, 0) + 1
        kept.append(row)
        if len(kept) >= OFFERS_RESOLVE_GROUP_SIBLING_SEED_LIMIT:
            break
    return kept, len(rows) - len(kept)


def _offer_hosts(offer: Dict[str, Any]) -> set:
    """Every destination host an offer names: the catalog arm's three dedupe keys, plus `url`."""
    src = offer.get("source") or {}
    hosts = {
        _offer_destination_host(offer.get("url")),
        _offer_destination_host(src.get("canonical_url")),
        _offer_destination_host(src.get("destination_url")),
        _offer_destination_host(f"https://{src.get('domain')}" if src.get("domain") else None),
    }
    return hosts - {""}


def _dedupe_sibling_offers_by_host(offers: List[Dict[str, Any]], first_new: int) -> int:
    """Drop, in place, every offer from `first_new` on whose host an earlier offer already holds.

    ONE OFFER PER MERCHANT. Rows on a held host are skipped before they are gated
    (`_sibling_rows_to_gate`); this settles the siblings among themselves, where the gate's verdict
    decides: a FRESH offer beats a `requires_live_verification` one on the same host. Every new
    offer is marked `source.reached_via`. Returns how many were dropped."""
    held: set = set()
    for prior in offers[:first_new]:
        held |= _offer_hosts(prior)
    new = offers[first_new:]
    kept_ids: set = set()
    for offer in [o for o in new if not o.get("requires_live_verification")] + [
        o for o in new if o.get("requires_live_verification")
    ]:
        hosts = _offer_hosts(offer)
        if hosts & held:
            continue
        held |= hosts
        kept_ids.add(id(offer))
    kept = [o for o in new if id(o) in kept_ids]
    for offer in kept:
        if isinstance(offer.get("source"), dict):
            offer["source"]["reached_via"] = "content_key_group"
    offers[first_new:] = kept
    return len(new) - len(kept)


def _catalog_offer_entry(r: Dict[str, Any], *, group_mode: bool, redirect_url: Optional[str]) -> Dict[str, Any]:
    """The catalog arm's offer for one statement row (see CATALOG OFFERS in `_handle_offers_resolve`),
    exactly as the handler built it inline before it moved here. `redirect_url` is the signed /r link
    the handler minted for it, or None. The group shadow (`_group_shadow_answer`) builds its offers
    here too, always with None: it mints nothing."""
    destination = str(r.get("destination_url") or "").strip()
    offer_merchant = str(r.get("merchant_id") or "").strip() or None
    availability = str(r.get("availability") or "").strip() or None
    price_amount = r.get("price_amount")
    return {
        "offer_id": f"of:catalog_offer:{r.get('offer_id')}",
        # Both spellings — see SHAPE above.
        "merchant_id": offer_merchant,
        "merchant_name": str(r.get("merchant_name") or "").strip() or offer_merchant,
        "seller": str(r.get("merchant_name") or "").strip() or offer_merchant,
        "price": float(price_amount) if price_amount is not None else None,
        # NEVER DEFAULTED. A row that states no currency ships none: a declared
        # market withholds it (`_offers_in_buyer_currency`, counted as "none"), and
        # the statement above ranks it behind every offer that states a currency,
        # with or without a market. It used to ship as
        # "USD", which a US buyer's filter then kept as a stated USD price.
        "currency": str(r.get("currency") or "").strip() or None,
        "availability": availability,
        # In a resolved group, the seed lane's wider vocabulary too ("sold out", the
        # schema.org OutOfStock URL...), so a sold-out retailer is never best price.
        "in_stock": _stated_in_stock(availability) if _unknown_stock_stays_unknown() else not (
            _availability_says_out_of_stock(availability) if group_mode
            else availability_is_known_unavailable(availability)
        ),
        "url": destination,
        "purchase_route": "affiliate_outbound",
        # NEVER the raw destination under this key. `affiliate_url` MEANS an
        # attributed `/r` link: the gateway's sanitizer only passes it verbatim
        # when it matches the signed-token shape, and everything else goes
        # through the normal scrub — so an unsigned value here is both a
        # mislabel and liable to be rewritten. `_make_external_redirect_url`
        # declines for exactly one reachable reason, an allowlist refusal, and
        # that is a serving decision: the offer stays visible under `url`, the
        # signed key stays honest at None, and the shortfall is counted.
        "affiliate_url": redirect_url,
        # UNKNOWN, stated as such. A retailer destination is a product page as far
        # as we know; `null` is the vocabulary's "we do not know", and claiming
        # `false` would license an agent to tell a buyer what they will land on.
        "cart_prefilled": None,
        "internal_checkout_items": None,
        # PRODUCT grain, like the seed lane's own 0.8. The identity match is
        # exact, but a retailer offer names a product page, not a variant — and
        # 1.0 is what this handler reserves for a SKU-level match. Claiming it
        # here would outrank a seed offer that really did match a variant.
        "confidence": 0.8,
        **({"price_confidence": r.get("price_confidence")}
           if r.get("price_confidence") is not None else {}),
        **({"updated_at": r.get("updated_at")}
           if r.get("updated_at") is not None else {}),
        **(_catalog_offer_price_freshness_fields(r.get("price_checked_at"))
           if group_mode else {}),
        "source": {
            "type": "catalog_offer",
            "offer_id": str(r.get("offer_id") or ""),
            "product_key": str(r.get("product_key") or ""),
            "content_key": str(r.get("content_key") or ""),
            "merchant_id": offer_merchant,
            # `live_offer_verification._target` reads
            # `source.canonical_url or source.destination_url`; without one of
            # them every offer from this arm is UNVERIFIED "no_verifiable_url".
            "destination_url": destination,
            "offer_type": str(r.get("offer_type") or ""),
            "is_first_party": bool(r.get("is_first_party")),
            "readiness_tier": str(r.get("readiness_tier") or ""),
        },
    }


# The platforms a merchant-scoped listing lookup reads: the observed-seller (seed) listings, which is
# where a (merchant_id, source_product_id) ref with no catalog offer comes from -- a connected
# merchant's own product is answered by the internal lane. With the platform named, the lookup is an
# equality on every column of the (merchant_id, platform, source_product_id) UNIQUE index
# (idx_catalog_products_source_identity, migration 058) and reads at most one row per platform. A
# platform not listed here gets no widening (today's answer); adding one is a one-line change.
# The literal is services.external_seed_servability.EXTERNAL_SEED_PLATFORM (and the seed mirror's PLATFORM),
# not imported: that module pulls the quality stack in at route import. A test pins the two equal.
_MERCHANT_SCOPED_LISTING_PLATFORMS: Tuple[str, ...] = ("external_seed",)

_MERCHANT_SCOPED_LISTING_STATEMENT = """
    SELECT product_key
    FROM catalog_products
    WHERE merchant_id = :merchant_id
      AND platform = ANY(:platforms)
      AND source_product_id = ANY(:aliases)
      AND suppressed_at IS NULL
      AND suppression_reason IS NULL
    LIMIT 2
"""

_SIGNATURE_OR_CONTENT_KEY_RE = re.compile(r"(?:sig_|ck_)[0-9a-f]{32}", re.IGNORECASE)


def _is_signature_or_content_key_ref(ref: str) -> bool:
    return bool(_SIGNATURE_OR_CONTENT_KEY_RE.fullmatch(str(ref or "").strip()))


async def _merchant_scoped_listing_product_key(db: Any, *, merchant_id: str, aliases: List[str]) -> Optional[str]:
    """The product_key of the ONE live listing `merchant_id` holds, on a platform in
    `_MERCHANT_SCOPED_LISTING_PLATFORMS`, under any of `aliases` as its source_product_id, else None
    (no listing, or more than one: an ambiguous ref names nothing).

    For the catalog-offers arm of offers.resolve only, which matches a listing by signature,
    content_key or product_key and so could not reach the listing a (merchant_id, source product
    id) ref names. NEVER RAISES: a failed or timed-out lookup is logged and answered None, so the
    arm runs exactly as it would without it."""
    scope = str(merchant_id or "").strip()
    refs = [str(a).strip() for a in (aliases or []) if str(a or "").strip()][:20]
    if not scope or not refs:
        return None
    try:
        rows = await asyncio.wait_for(
            db.fetch_all(
                _MERCHANT_SCOPED_LISTING_STATEMENT,
                {"merchant_id": scope, "platforms": list(_MERCHANT_SCOPED_LISTING_PLATFORMS), "aliases": refs},
            ),
            timeout=min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0),
        )
    except Exception as error:  # noqa: BLE001 -- a lookup failure must never cost the answer
        logger.warning(
            "offers.resolve.catalog_offers.merchant_listing_lookup.failed error_type=%s",
            type(error).__name__,
        )
        return None
    keys = [str(_row_to_dict(row).get("product_key") or "").strip() for row in (rows or [])]
    keys = [key for key in keys if key]
    return keys[0] if len(rows or []) == 1 and len(keys) == 1 else None


# ── offers.resolve: the catalog arm serves RESOLVED siblings only (ADR-032 M11 item 1) ──────────
#
# OFF by default. Read per request, so it flips without a restart. With it off the arm sends the
# statement it always has, byte for byte: a listing id widens to EVERY listing sharing its content_key,
# and a bare content_key reaches every listing on it. A content_key is sha(brand::title::gtin) and
# proves nothing about size or shade (see the RESOLVED group notes above), so that widening can serve
# another seller's 30 ml beside the 50 ml the caller named, with no identity check at all.
#
#   on     -- the arm serves the listing(s) the call NAMED (a signature or product_key, as the sibling
#             lane's `is_anchor` reads them) plus only the RESOLVED members of their content_key, by the
#             sibling lane's own rule (`_resolved_group_members`): an applied cross_merchant_same_size
#             move with a valid matcher verdict, one size per key, and a named listing that is itself
#             resolved. A bare content_key names no listing: its resolved members only. When the
#             resolution cannot be read, it FAILS CLOSED to the named listings.
#   shadow -- the answer is the OFF answer; the source entry counts the rows `on` would withhold.
#   off    -- unset, 0 / false / no / off, and ANY other value.
OFFERS_CATALOG_ARM_RESOLVED_ONLY_ENV = "OFFERS_CATALOG_ARM_RESOLVED_ONLY"
# The resolution's two reads (the key's listings, then the engine's applied moves) share this budget.
OFFERS_CATALOG_ARM_RESOLUTION_BUDGET_SECONDS = 1.0


def _catalog_arm_resolved_only_mode() -> str:
    """"off" | "on" | "shadow", read per request, spelled as `_group_seed_siblings_mode` reads them."""
    raw = (os.getenv(OFFERS_CATALOG_ARM_RESOLVED_ONLY_ENV) or "").strip().lower()
    if raw == "shadow":
        return "shadow"
    if raw in {"1", "true", "yes", "on"}:
        return "on"
    return "off"


# The listings the arm reads offers from. WIDENED is the text the arm has always sent (flag off).
# RESOLVED_ONLY names the call's own listings and the resolved members passed in `:resolved_keys`;
# it matches no content_key, so neither a listing id nor a bare content_key widens by key alone.
_CATALOG_ARM_LISTINGS_WIDENED = """
                           SELECT d.product_key FROM catalog_products d
                            WHERE d.pivota_signature_id = ANY(:aliases)
                               OR d.content_key = ANY(:aliases)
                               OR d.product_key = ANY(:aliases)
                           -- SIBLING LISTINGS. A listing id (its product_key or signature)
                           -- widens to every listing sharing its content_key, so asking by
                           -- ANY seller's listing returns every seller of the product — the
                           -- same set a `ck_` id already returns. Without this the second
                           -- retailer is reachable only by a content_key that search, the PDP
                           -- and this door never hand out: measured 2026-09-17 on the Pyunkang
                           -- Yul canary, get_offers(listing) = 1 seller, get_offers(ck_) = 2.
                           -- The anchor must itself be live: a withdrawn listing id answers
                           -- nothing, exactly as it did before this widening.
                           UNION
                           SELECT s.product_key
                             FROM catalog_products a
                             JOIN catalog_products s ON s.content_key = a.content_key
                            WHERE (a.pivota_signature_id = ANY(:aliases)
                                   OR a.product_key = ANY(:aliases))
                              AND a.content_key IS NOT NULL
                              AND a.suppressed_at IS NULL
                              AND a.suppression_reason IS NULL)"""
_CATALOG_ARM_LISTINGS_RESOLVED_ONLY = """
                           SELECT d.product_key FROM catalog_products d
                            WHERE d.pivota_signature_id = ANY(:aliases)
                               OR d.product_key = ANY(:aliases)
                               OR d.product_key = ANY(:resolved_keys))"""


def _catalog_offers_statement(_price_select: str, _price_order: str, *, resolved_only: bool = False) -> str:
    """The catalog arm's statement (see CATALOG OFFERS in `_handle_offers_resolve`), byte for byte as
    the handler sent it inline before it moved here.

    `resolved_only` (OFFERS_CATALOG_ARM_RESOLVED_ONLY=on) swaps ONLY the listing subquery for
    `_CATALOG_ARM_LISTINGS_RESOLVED_ONLY`, which binds `:resolved_keys` too; False sends the text above
    unchanged, so the flag-off statement and its Query Insights digest stay what they were. `_price_select` / `_price_order` are the
    `_catalog_price_freshness_sql` fragments in a merged group, empty otherwise (plus the
    `o.sku_key` column the handler appends in a group). Shared with the group shadow
    (`_group_shadow_answer`) so the shadow reads exactly the rows group mode would.

    Plus the seed-currency conjunct, read per call: "" with the reader kill switch
    (CANONICAL_SEED_PROJECTED_OFFER_CURRENCY_GUARD) off. The conjunct is then dropped and rows and
    plan match the pre-rule statement, but the text (and so its Query Insights digest) differs: the
    guard's SQL comments stay in it.

    The ORDER BY's in-SQL comment ("see OFFER_UNAVAILABLE_AVAILABILITIES, which this binds") holds with
    OFFERS_UNKNOWN_STOCK_STAYS_UNKNOWN_ENABLED off. With it on, `:unavailable` is the wider list from
    `_catalog_unavailable_spellings` so the order matches the flag-on `in_stock`; free prose the normalizer
    flags False cannot be listed and still sorts as sellable (ordering only). The comment is left as is
    on purpose: editing it would change the statement text (and its Query Insights digest) flag off."""
    _seed_currency_guard = seed_projected_offer_guard_and_sql(
        "o", "o.product_key", prefix="\n                       "
    )
    exact_only_listing_keys = ", ".join(f"'{key}'" for key in sorted(EXACT_ONLY_LISTING_KEYS))
    _listings = _CATALOG_ARM_LISTINGS_RESOLVED_ONLY if resolved_only else _CATALOG_ARM_LISTINGS_WIDENED
    # ADR-033 P4: the offer's exclusion mark, in the inner WHERE, before the window and the LIMIT ("" with
    # SELLER_EXCLUSION off: the statement and its Query Insights digest are unchanged).
    _offer_exclusion = offer_exclusion_clause("o", prefix="\n                       ")
    return f"""
                    SELECT ranked.* FROM (
                    SELECT twins.*,
                           row_number() OVER (
                               PARTITION BY twins.seller_host
                               ORDER BY twins.foreign_currency ASC, (twins.currency_key = '') ASC,
                                        twins.unavailable ASC,{_price_order}
                                        twins.price_amount ASC, twins.offer_id ASC
                           ) AS seller_rank
                      FROM (
                    SELECT base.*,
                           -- Does THIS SELLER's row state a per-variant offer here? Keyed by the
                           -- merchant too: scripts/attach_retailer_offer.py hangs ANOTHER retailer's
                           -- offer (Amazon, Olive Young) on an existing product as
                           -- `<product_key>::canonical` under that retailer's merchant_id, and that
                           -- is the retailer's only offer, not a twin of the row's own variant offer.
                           -- The merchant, not the destination host: a row's two offers can name
                           -- `sd.com` and `m.sd.com`, and the assembler (keyed by merchant on the
                           -- row's own host) collapses those, so this must too.
                           bool_or(NOT base.is_placeholder) OVER (
                               PARTITION BY base.product_key, base.merchant_id,
                                            base.market_key, base.currency_key
                           ) AS has_variant_offer
                      FROM (
                    SELECT o.offer_id, o.product_key, o.merchant_id, o.currency,
                           o.availability, o.offer_type, o.is_first_party, o.readiness_tier,
                           o.price_confidence, o.updated_at,{_price_select}
                           coalesce(o.merchant_effective_price, o.estimated_best_price,
                                    o.list_price) AS price_amount,
                           coalesce(o.offer_payload->>'destination_url', o.source_ref)
                               AS destination_url,
                           m.merchant_name AS merchant_name,
                           p.content_key AS content_key,
                           (lower(btrim(coalesce(o.availability, ''),
                                        E' \t\n\r\f\v'))
                            = ANY(:unavailable)) AS unavailable,
                           upper(btrim(coalesce(o.market, ''), E' \t\n\r\f\v')) AS market_key,
                           upper(btrim(coalesce(o.currency, ''), E' \t\n\r\f\v')) AS currency_key,
                           -- Priced in another currency than the declared market's, or in none:
                           -- withheld below (`_offers_in_buyer_currency`), so it never holds a slot
                           -- a servable offer could fill. No market declared: false for all, and
                           -- `currency_key = ''` (ranked right after it) still puts an offer that
                           -- states no currency behind one that states its own.
                           (CAST(:buyer_currency AS TEXT) IS NOT NULL
                            AND upper(btrim(coalesce(o.currency, ''), E' \t\n\r\f\v'))
                                IS DISTINCT FROM CAST(:buyer_currency AS TEXT)) AS foreign_currency,
                           -- A destination the loop below can serve: it keeps only a value that
                           -- starts `http://` or `https://`, exactly so spelled, once trimmed.
                           (btrim(coalesce(o.offer_payload->>'destination_url', o.source_ref),
                                  E' \t\n\r\f\v') ~ '^https?://') AS servable,
                           -- THE SELLER: the destination host, as `_offer_destination_host` reads
                           -- it (the URL's host without userinfo or port, lower-cased, one
                           -- leading `www.` dropped). An unservable destination or an empty host
                           -- is a seller of its own, never merged with another.
                           coalesce(nullif(regexp_replace(lower(split_part(regexp_replace(
                                        substring(btrim(coalesce(o.offer_payload->>'destination_url',
                                                                 o.source_ref), E' \t\n\r\f\v')
                                                  FROM '^https?://([^/?#]+)'),
                                        '^.*@', ''), ':', 1)), '^www[.]', ''), ''),
                                    'offer:' || o.offer_id) AS seller_host,
                           (o.sku_key LIKE '%::canonical') AS is_placeholder
                      FROM catalog_products p
                      JOIN catalog_offers o ON o.product_key = p.product_key
                      LEFT JOIN catalog_merchants m ON m.merchant_id = o.merchant_id
                     WHERE p.product_key IN ({_listings}
                       -- The PRODUCT's own suppression, not just the offer's. Every serving
                       -- read in services/pivot_query_service.py applies this pair, and
                       -- scripts/withdraw_catalog_rows.py takes a product down by setting
                       -- exactly these — so without it a withdrawn product still ships its
                       -- retailer offer here, and the takedown silently misses this lane.
                       AND p.suppressed_at IS NULL
                       AND p.suppression_reason IS NULL
                       -- Market, mirroring the seed lane at the attached-ref query above.
                       -- Latent today (the gateway sends no market and the retailer ingest
                       -- writes 'US'), and live the moment a caller passes market=KR.
                       AND (CAST(:market AS TEXT) IS NULL OR o.market = CAST(:market AS TEXT))
                       AND o.offer_type = 'retailer'
                       AND o.offer_mode = 'redirect'
                       AND o.suppressed_at IS NULL{_offer_exclusion}
                       AND p.product_key NOT IN ({exact_only_listing_keys})
                       -- A listing carrying any reviewed exact-shade proof serves only through the
                       -- exact reader, whatever cohort config or private manifest this runtime has.
                       AND NOT EXISTS (
                           SELECT 1 FROM catalog_offers pilot
                           WHERE pilot.product_key = p.product_key
                             AND pilot.offer_payload->'{EXACT_RETAILER_SHADE_PROOF_KEY}' IS NOT NULL
                       )
                       AND coalesce(o.merchant_effective_price, o.estimated_best_price,
                                    o.list_price) > 0
                       -- AN OFFER COPIED OFF A SEED IS A PRICE ONLY IN THAT SEED'S CURRENCY
                       -- (services/seed_offer_currency, the owner 2026-10-19), the conjunct after the
                       -- next one. Before the window above ranks, so a stale copy never holds a
                       -- seller's slot: SKINTIFIC's set carried 20 USD 23.56 offers the variant
                       -- backfill copied off a seed since re-read in AUD, and this arm would mint
                       -- a link at that price. Correlated on the listing the offer prices.
                       AND coalesce(o.offer_payload->>'destination_url', o.source_ref)
                           IS NOT NULL{_seed_currency_guard}
                      ) base
                      ) twins
                     -- THE PLACEHOLDER TWIN: every retailer row carries its product-level
                     -- `<product_key>::canonical` offer beside its per-variant one, to the same
                     -- destination. The variant offer is the exact variant: its price AND its
                     -- stock (a sold-out variant beside an in-stock placeholder is sold out). The
                     -- twin goes when the same seller's row has one in the same market and
                     -- currency, and stays as the row's only offer there when none is.
                     WHERE NOT (twins.is_placeholder AND twins.has_variant_offer)
                    ) ranked
                     -- ONE OFFER PER SELLER FIRST, then the rest, and BEFORE the LIMIT. The LIMIT
                     -- used to cut a list ordered by stock then price that held every offer of
                     -- every row: on ck_0dc56bdd (O HUI Age Recovery Eye Cream 25 ml, 2026-10-18,
                     -- after the first M4 apply) 6 rows carried 12 offers, limit 10 cut the dearest
                     -- seller's two, and koolseoul's in-stock US/USD $117 never reached the host
                     -- dedupe below. Each host's best (the window above) now comes first, in the
                     -- order that follows; its further offers only fill what is left (the dedupe
                     -- below drops them, as it always did).
                     --
                     -- Within each pass: IN STOCK FIRST, then price. Price alone put
                     -- eyurs.com $13 out_of_stock ahead of sokoglam.com $19.50 in_stock (prod,
                     -- 2026-09-18), and because the LIMIT cuts this list it could also drop
                     -- the only in-stock seller for cheaper ones that cannot sell — measured
                     -- the same day on 6 content_keys at limit 1 or 2. Unknown ranks with in
                     -- stock: see OFFER_UNAVAILABLE_AVAILABILITIES, which this binds, so the
                     -- order matches the `in_stock` flag computed below. `offer_id` makes a
                     -- price tie cut the same way every time.
                     -- The btrim set is the common ASCII whitespace (space, tab, newline,
                     -- CR, FF, VT), so a tab- or newline-padded value sorts the way its flag
                     -- reads. Python's .strip() also removes 0x1C-0x1F and Unicode spaces
                     -- (NBSP); a value padded with those would still sort as sellable while
                     -- flagged not — no live row is (only in_stock/out_of_stock, 2026-09-18).
                     -- An unservable destination (dropped by the loop below) goes last of all.
                     ORDER BY ranked.servable DESC,
                              (ranked.seller_rank > 1) ASC,
                              ranked.foreign_currency ASC,
                              (ranked.currency_key = '') ASC,
                              ranked.unavailable ASC,{_price_order}
                              ranked.price_amount ASC,
                              ranked.offer_id ASC
                     LIMIT :limit
                    """


async def _catalog_price_freshness_sql() -> Tuple[str, str, Dict[str, Any]]:
    """(SELECT fragment, ORDER BY fragment, binds) that rank a catalog offer's FRESH price first.

    FRESH = `catalog_offers.price_checked_at` within EXTERNAL_REFERRAL_STALE_DAYS (7), the clock the
    seed lane's readiness gate puts on a seed's price (`stale_snapshot`). That column (migration
    246) is stamped only by a writer that READ the price and is cleared by trigger when the price
    moves without a read; `updated_at` is NOT a price read (85% of served offers share their stamp
    minute with 100+ rows, mig 246). NULL is "no read on record" and is stale. The column is healed
    onto prod by db/schema_guard at boot; until it is present (or the probe does not answer within
    0.5 s) no price is known fresh, so every catalog offer reads stale -- listed, flagged, never best
    price -- and the statement still runs. The ORDER BY term sits after stock and before price, so
    the LIMIT never cuts a fresh seller for a cheaper stale one. It names the selected
    `price_checked_at` unqualified: the catalog arm orders its per-seller window and its outer
    query by it, where the offer's table alias is out of scope."""
    from services.external_offer_dual_write import price_check_column_present

    try:
        present = await asyncio.wait_for(price_check_column_present(), timeout=0.5)
    except asyncio.TimeoutError:
        present = False
    return _catalog_price_freshness_fragments(present)


def _catalog_price_freshness_fragments(present: bool) -> Tuple[str, str, Dict[str, Any]]:
    """`_catalog_price_freshness_sql`'s fragments once the column probe has answered `present`.
    Split out so the group shadow can probe on its own connection and build the same statement."""
    from config.platform import is_sandbox
    from services.external_referral_readiness import EXTERNAL_REFERRAL_STALE_DAYS

    if not present:
        return "\n                           CAST(NULL AS TIMESTAMPTZ) AS price_checked_at,", "", {}
    if is_sandbox():
        # Every copied price is fresh in the partner sandbox (decision 4), so there is no fresh-first
        # term: stock, then price, as for two fresh offers elsewhere. The stamp is still selected.
        return "\n                           o.price_checked_at AS price_checked_at,", "", {}
    since = datetime.now(timezone.utc) - timedelta(days=EXTERNAL_REFERRAL_STALE_DAYS)
    return (
        "\n                           o.price_checked_at AS price_checked_at,",
        "\n                              (price_checked_at IS NULL"
        " OR price_checked_at < CAST(:price_fresh_since AS TIMESTAMPTZ)) ASC,",
        {"price_fresh_since": since},
    )


def _catalog_offer_price_freshness_fields(price_checked_at: Any) -> Dict[str, Any]:
    """`price_checked_at` (ISO, or None for no read on record) and, when the price is not fresh,
    `price_stale: true` -- top-level, the one place both lanes say it (see `_mark_price_stale`).

    Under PIVOTA_ENV=sandbox every price is fresh: the copied catalog is treated as fresh (design
    N72GzumjqaW8h7SCE96jt7 decision 4), so a copied offer can be price_comparable and best price.
    `price_checked_at` is still reported as stored (None stays None): when the price was read is not
    restated, only how old a price may be."""
    from config.platform import is_sandbox
    from services.external_referral_readiness import EXTERNAL_REFERRAL_STALE_DAYS

    checked: Optional[datetime] = None
    if isinstance(price_checked_at, datetime):
        checked = price_checked_at
    elif isinstance(price_checked_at, str) and price_checked_at.strip():
        try:
            checked = datetime.fromisoformat(price_checked_at.strip().replace("Z", "+00:00"))
        except ValueError:
            checked = None
    if checked is not None:
        checked = checked.replace(tzinfo=timezone.utc) if checked.tzinfo is None else checked.astimezone(timezone.utc)
    fresh = is_sandbox() or (checked is not None and checked >= datetime.now(timezone.utc) - timedelta(
        days=EXTERNAL_REFERRAL_STALE_DAYS
    ))
    return {
        "price_checked_at": checked.isoformat() if checked is not None else None,
        **({} if fresh else {"price_stale": True}),
    }


def _mark_price_stale(offers: List[Dict[str, Any]]) -> None:
    """ONE place for the stale-price flag on both lanes: a seed offer flagged
    `requires_live_verification` (whose nested `price_stale` stays, for compatibility) also says
    `price_stale: true` at top level, where a catalog offer says it."""
    for offer in offers:
        if isinstance(offer, dict) and offer.get("requires_live_verification"):
            offer["price_stale"] = True


def _price_comparable_offers(
    offers: List[Dict[str, Any]],
    *,
    market_hint: Optional[str],
    named_variant: bool,
    resolved_product_keys: set,
    matched_catalog_offers: set,
    catalog_sku_keys: Dict[str, Optional[str]],
    matched_seeds: Dict[str, set],
    seed_variants: Dict[str, List[Dict[str, Any]]],
    defaulted_currency_ids: set,
) -> List[Dict[str, Any]]:
    """The served offers whose prices may be compared: exactly the best-price pool, which the
    gateway reads through each one's `price_comparable: true` (gw#2460). An offer is in it only if:
      * it is the SAME SELLABLE UNIT as the group: a catalog offer on a RESOLVED listing whose
        (offer_id, sku_key) a matcher verdict lists in `matched_offers`, or a seed the resolved-group
        read returned AND a verdict lists in `matched_seeds` (that variant, or a seed still holding
        one variant when listed with variant_id null) -- never an internal offer, never a seed a
        fallback lane found, never a listing, offer or seed of another size;
      * with a variant NAMED: an `exact` seed offer of it (`source.variant_match`) -- never a catalog
        offer (it names no variant), never a fallback at a listing's row price;
      * FRESH: neither `price_stale` nor `requires_live_verification`;
      * NOT KNOWN OUT OF STOCK: `in_stock` false (or, with no flag, an unavailable availability);
        unknown stock may compare;
      * priced in a currency the row STATED (a NULL catalog currency defaulted to "USD" is out), spelled
        as uppercase ISO 4217, and equal to the BUYER's: the declared market's currency, or USD for a
        caller that declares none (a US buyer, as the seed lanes read it). A declared market with no
        known currency compares nothing."""
    basis = _declared_buyer_currency(market_hint) if market_hint else seed_serving_currency(None)
    if not basis:
        return []
    out: List[Dict[str, Any]] = []
    for offer in offers:
        if not isinstance(offer, dict) or offer.get("price_stale") or offer.get("requires_live_verification"):
            continue
        src = offer.get("source") or {}
        if src.get("type") == "catalog_offer":
            if named_variant or src.get("product_key") not in resolved_product_keys:
                continue
            # ...and only an offer the matcher matched at the group's size, by its offer_id AND its
            # per-variant sku_key: a resolved retailer listing can carry its 30 ml and 100 ml offers
            # beside the matched 50 ml, and an id alone can be re-pointed at another SKU.
            if (src.get("offer_id"), catalog_sku_keys.get(offer.get("offer_id"))) not in matched_catalog_offers:
                continue
            if offer.get("offer_id") in defaulted_currency_ids:
                continue
        elif src.get("type") == "external_seed":
            # ...and only a seed the verdict matched: that variant, or -- matched as a whole
            # (variant_id null) -- a seed that is STILL one variant now (a refresh can add sizes).
            if not _seed_offer_matched(src, matched_seeds.get(src.get("seed_id")) or set(),
                                       seed_variants.get(src.get("seed_id"))):
                continue
            if named_variant and src.get("variant_match") != "exact":
                continue
        else:
            continue
        # KNOWN OUT OF STOCK is not a price anyone can pay (contract line 7). The flag decides when it
        # is a boolean (a live read corrects `in_stock` and leaves the feed's text beside it); the
        # availability text only when there is no flag. Unknown stock stays comparable.
        if offer.get("in_stock") is False or (
            not isinstance(offer.get("in_stock"), bool) and _availability_says_out_of_stock(offer.get("availability"))
        ):
            continue
        price = offer.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            continue
        # EXACTLY the basis, which is an uppercase ISO code from the market registry: a lowercase or
        # padded spelling is not a currency this check vouches for.
        if offer.get("currency") != basis:
            continue
        out.append(offer)
    return out


def _seed_offer_matched(src: Dict[str, Any], entries: set, variants: Optional[List[Dict[str, Any]]]) -> bool:
    """Does a `matched_seeds` entry vouch for this seed offer?

    `variants` is the seed's stored variants as read now -- None when the resolved-group read did
    not return the seed, which is then no member offer at all (the ONE membership check for seeds).
    A NAMED entry matches the stored entry this offer stands for (found by the offer's id,
    `_seed_offer_variant_id`: variant_id | variantId | sku | sku_id | id) under every identity key the
    seed lane reads (`stored_entry_answers_to`: those ids, gid, `?variant=`, the Shopify id).
    A NULL entry ("the seed, which had one variant") holds only while the seed still has at most one."""
    if variants is None:
        return False
    offer_vid = str(src.get("variant_id") or "")
    stored = next((v for v in variants if _seed_offer_variant_id(v) == offer_vid), None)
    for entry in entries:
        if entry is None:
            if len(variants) <= 1:
                return True
        elif stored is not None and stored_entry_answers_to(stored, entry):
            return True
    return False


UNKNOWN_STOCK_STAYS_UNKNOWN_FLAG = _UNKNOWN_STOCK_STAYS_UNKNOWN_FLAG


def _unknown_stock_stays_unknown() -> bool:
    """Default OFF; case-insensitive "true" after trimming, "1"/"yes"/"on" stay off. On: an offer or seed whose
    availability is missing or not understood says in_stock None (unknown), never True, and carries no invented
    inventory count. Off: today's behaviour. Shared with beauty_external_ranking: services.unknown_stock."""
    return _shared_unknown_stock_stays_unknown()


def _stated_in_stock(availability: Any) -> Optional[bool]:
    """True only on an affirmative in-stock statement, False on ANY out-of-stock statement (the catalog arm's
    vocabulary or the seed lane's: "sold out" is sold out in every lane), None when it is missing or says neither."""
    return _shared_stated_in_stock(availability)


def _catalog_unavailable_spellings() -> List[str]:
    """The `:unavailable` bind of the catalog arm's ORDER BY. Off: OFFER_UNAVAILABLE_AVAILABILITIES (the base
    list, unchanged). On: the wider list the normalizer calls out of stock (services.unknown_stock), so a
    "sold out" / schema.org SoldOut / "discontinued" row sorts the way its in_stock flag reads."""
    if _unknown_stock_stays_unknown():
        return list(SQL_OUT_OF_STOCK_SPELLINGS)
    return sorted(OFFER_UNAVAILABLE_AVAILABILITIES)


def _availability_says_out_of_stock(value: Any) -> bool:
    """The catalog arm's vocabulary (OFFER_UNAVAILABLE_AVAILABILITIES) OR the seed lane's normalizer
    (utils.availability_vocabulary: "sold out", "soldout", "out of stock", schema.org OutOfStock...)."""
    from utils.availability_vocabulary import OUT_OF_STOCK, normalize_availability

    return availability_is_known_unavailable(value) or normalize_availability(value) == OUT_OF_STOCK


def _best_price_of(offers: List[Dict[str, Any]], comparable: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The cheapest of the comparable set (`_price_comparable_offers`), as `metadata.best_price`; its
    `offer_id` is the response's `best_price_offer_id`: the lowest price, then rank (a known
    out-of-stock offer is never in the set). Empty set: no best price."""
    stale = sum(1 for o in offers if isinstance(o, dict) and o.get("price_stale"))
    if not comparable:
        return {"offer_id": None, "currency": None, "fresh_priced": 0, "stale_priced": stale}
    rank = {id(o): i for i, o in enumerate(offers)}
    best = min(comparable, key=lambda o: (float(o["price"]), rank[id(o)]))
    return {"offer_id": best.get("offer_id"), "price": float(best["price"]), "currency": best["currency"],
            "fresh_priced": len(comparable), "stale_priced": stale}


# ── GROUP SHADOW: OFFERS_RESOLVE_GROUP_SEED_SIBLINGS=shadow ──────────────────────────────────────
#
# WHAT IT ANSWERS. Before group mode serves, how often -- and by how much -- would it change the best
# price a buyer sees? Shadow serves the OFF answer, byte for byte, and for a request whose content_key
# group is RESOLVED logs ONE line (`offers_resolve_group_shadow`, WARNING, `utils.logger`) comparing
# the off answer's best offer with the best price group mode would mark.
#
# WHAT IT RUNS, and what it does not:
#   * after the response is built: a FastAPI BackgroundTask whose callable (`_run_group_shadow`) only
#     SPAWNS a detached task and returns at once. It must not await the work: Starlette 0.27 under
#     uvicorn holds the NEXT request on the same keep-alive connection until the background tasks
#     of this one have finished (measured: 1.0 s behind a 1 s task);
#   * in a FRESH contextvars.Context, so `databases` 0.7 (which keys the connection on a ContextVar a
#     child task inherits) hands it a pool connection of its own -- never the request's;
#   * only while it is cheap to: at most OFFERS_RESOLVE_GROUP_SHADOW_MAX_IN_FLIGHT shadows per process
#     (a cancelled one counts until it has unwound), and never when the pool has no more than
#     OFFERS_RESOLVE_GROUP_SHADOW_POOL_RESERVE free connection once the shadows spawned but not yet
#     connected are taken off it -- nor when the pool cannot be read at all (fail closed). Each holds one pool connection for up
#     to the budget, outside Cloud Run's request concurrency, so both SKIP (never wait) and are
#     counted by reason (`_group_shadow_skip`): on the next shadow line, and in a summary line every
#     OFFERS_RESOLVE_GROUP_SHADOW_SKIP_SUMMARY_EVERY skips;
#   * every statement inside ONE `READ ONLY` transaction that always rolls back, each under a
#     server-side `SET LOCAL statement_timeout` that ends before the shadow's deadline (so Postgres,
#     not an asyncio cancel, ends a slow statement and the connection stays reusable);
#   * the whole of it bounded by OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS: a timer logs
#     `budget_exceeded` and cancels the task; nothing ever awaits it;
#   * READS ONLY: the resolved-group read (`_fetch_resolved_group`), the price-column probe and the
#     catalog arm's own group-mode statement (`_catalog_offers_statement`). It never runs the sibling
#     SEED lane: that lane's gates read recovery tasks, preflight carts at the merchant and mint links,
#     i.e. merchant HTTP and click ids. The siblings it would have gated are COUNTED
#     (`sibling_seeds_not_evaluated`), not evaluated. No link is minted, no click issued, no
#     live-offer verification run;
#   * every error is swallowed into the line's `error` field; nothing reaches the response.
#
# THE GATE COSTS NO QUERY. A group is resolved only through an APPLIED cross_merchant_same_size move
# whose proposal names the group's content_key (`_fetch_resolved_group` reads proposals by exactly
# that key). So a per-process set of those content keys, refreshed at most every
# OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS (one query, off the request path), is a NECESSARY
# condition: a request whose aliases and catalog rows name no key in it is not resolved and schedules
# nothing. A key in it runs the full resolved-group check in the background. A set that reaches
# OFFERS_RESOLVE_GROUP_SHADOW_CK_LIMIT cannot gate, so the shadow then SKIPS every request (logged once
# per refresh) rather than shadowing all of them.
# Known blind spot: a resolved group the off answer's catalog read returned no row for (and that the
# caller did not name by its ck_ id) is not seen -- its group answer would rest on sibling seeds,
# which the shadow cannot evaluate anyway.
OFFERS_RESOLVE_GROUP_SHADOW_EVENT = "offers_resolve_group_shadow"
OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS = 300.0
# This many keys or more and the set cannot gate: the shadow is OFF until a refresh reads fewer.
OFFERS_RESOLVE_GROUP_SHADOW_CK_LIMIT = 20000
# After a FAILED refresh, no new refresh for this long: the last good set (if any) keeps gating, and
# with none every request is skipped -- a broken read costs one query a minute, not one a request.
OFFERS_RESOLVE_GROUP_SHADOW_CK_RETRY_SECONDS = 60.0
# A statement's server timeout ends this long before the shadow's deadline and the per-statement cap.
OFFERS_RESOLVE_GROUP_SHADOW_STATEMENT_MARGIN_SECONDS = 0.15
OFFERS_RESOLVE_GROUP_SHADOW_MIN_STATEMENT_MS = 50
# At most this many stale offers are listed on the line (the count is always whole).
OFFERS_RESOLVE_GROUP_SHADOW_STALE_LISTED = 10
# Shadows in flight per process, counting a cancelled one until it has unwound. Past it: skip.
OFFERS_RESOLVE_GROUP_SHADOW_MAX_IN_FLIGHT = 2
# Free pool connections (idle + not yet opened) the shadow leaves to requests: it starts only when the
# pool has MORE than this many.
OFFERS_RESOLVE_GROUP_SHADOW_POOL_RESERVE = 1
# One `offers_resolve_group_shadow_skips` summary line per this many skips with no shadow line between.
OFFERS_RESOLVE_GROUP_SHADOW_SKIP_SUMMARY_EVERY = 1000
_GROUP_SHADOW_CKS: Dict[str, Any] = {"cks": None, "loaded_at": 0.0, "overflow": False, "refreshing": False,
                                     "failed_at": None}
# Every shadow task until it is DONE (finished, failed, or cancelled AND unwound): the strong reference
# that keeps a detached task alive, and the in-flight count the cap reads. Emptied by done callbacks.
_GROUP_SHADOW_IN_FLIGHT: set = set()
# How many of those hold a pool connection RIGHT NOW (inside `_group_shadow_transaction`). The pool's
# own free count already excludes them; the rest of the in-flight set is spawned-but-not-connected
# and is subtracted from it (`_run_group_shadow`), so two spawns in one loop tick cannot both take
# the reserve.
_GROUP_SHADOW_CONNECTED: Dict[str, int] = {"n": 0}
# Skips by reason (cap, pool_busy, pool_unknown, overflow, refreshing) since the last line that reported them.
_GROUP_SHADOW_SKIPS: Dict[str, int] = {}
_GROUP_SHADOW_RESOLVED_CKS_SQL = """
    SELECT DISTINCT content_key
      FROM identity_resolution_proposals
     WHERE status = 'applied'
       AND kind = ANY(:kinds)
       AND strategy = ANY(:strategies)
       AND content_key IS NOT NULL
     LIMIT :limit
"""


def _group_shadow_cache_verdict(keys: set) -> str:
    """"skip" (no key names a resolved group: nothing to do), "run" (one may: check in the
    background), "refresh" (the key set is missing or older than its TTL: refresh, then decide) or
    "overflow" (the set hit its limit and cannot gate: the shadow is off until the next refresh)."""
    cks = _GROUP_SHADOW_CKS["cks"]
    now = time.monotonic()
    if cks is None or now - _GROUP_SHADOW_CKS["loaded_at"] >= OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS:
        failed_at = _GROUP_SHADOW_CKS.get("failed_at")
        if failed_at is None or now - failed_at >= OFFERS_RESOLVE_GROUP_SHADOW_CK_RETRY_SECONDS:
            return "refresh"
        if cks is None:
            return "skip"
    if _GROUP_SHADOW_CKS["overflow"]:
        return "overflow"
    if keys & cks:
        return "run"
    return "skip"


def _pivota_warning_line(event: str, payload: Dict[str, Any]) -> None:
    """`<event> <compact JSON>` at WARNING through `utils.logger` ("pivota"), the only logger prod
    keeps. Never raises."""
    try:
        from utils.logger import logger as _pivota_logger

        _pivota_logger.warning(
            "%s %s", event, json.dumps({"event": event, **payload}, sort_keys=True, separators=(",", ":"),
                                       default=str),
        )
    except Exception:  # noqa: BLE001
        pass


def _group_shadow_take_skips() -> Dict[str, int]:
    skips = dict(_GROUP_SHADOW_SKIPS)
    _GROUP_SHADOW_SKIPS.clear()
    return skips


def _group_shadow_skip(reason: str) -> None:
    """Count a skipped shadow. No line per skip: the counts ride on the next shadow line, and every
    OFFERS_RESOLVE_GROUP_SHADOW_SKIP_SUMMARY_EVERY skips without one they go out as a summary."""
    _GROUP_SHADOW_SKIPS[reason] = _GROUP_SHADOW_SKIPS.get(reason, 0) + 1
    if sum(_GROUP_SHADOW_SKIPS.values()) >= OFFERS_RESOLVE_GROUP_SHADOW_SKIP_SUMMARY_EVERY:
        _pivota_warning_line(OFFERS_RESOLVE_GROUP_SHADOW_EVENT + "_skips", {"skipped": _group_shadow_take_skips()})


def _group_shadow_pool_free(db: Any) -> Optional[int]:
    """Connections the pool can still hand out without waiting (idle + not yet opened), or None when
    there is no asyncpg pool to ask (SQLite, not connected)."""
    pool = getattr(getattr(db, "_backend", None), "_pool", None)
    if pool is None:
        return None
    try:
        return int(pool.get_idle_size()) + max(0, int(pool.get_max_size()) - int(pool.get_size()))
    except Exception:  # noqa: BLE001
        return None


class _GroupShadowReader:
    """The shadow's ONLY way to the database: `fetch_all` / `fetch_one` that put each statement under a
    server-side statement_timeout ending before the deadline (and before the per-statement asyncio cap
    `_fetch_resolved_group` applies), time it into `db_seconds`, and count it."""

    def __init__(self, db: Any, *, deadline: float, is_pg: bool):
        self._db = db
        self._deadline = deadline
        self._is_pg = is_pg
        self.db_seconds = 0.0
        self.statements = 0

    async def _bounded(self, method: str, query: Any, values: Optional[Dict[str, Any]]) -> Any:
        remaining = self._deadline - time.perf_counter()
        server_seconds = (
            min(OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS, 1.0, remaining)
            - OFFERS_RESOLVE_GROUP_SHADOW_STATEMENT_MARGIN_SECONDS
        )
        server_ms = int(server_seconds * 1000)
        if server_ms < OFFERS_RESOLVE_GROUP_SHADOW_MIN_STATEMENT_MS:
            raise asyncio.TimeoutError("group shadow budget spent")
        started = time.perf_counter()
        try:
            if self._is_pg:
                # LOCAL: it ends with the shadow's own transaction, never outlives it on the pool.
                await self._db.execute(f"SET LOCAL statement_timeout = {server_ms}")
            return await asyncio.wait_for(getattr(self._db, method)(query, values), timeout=remaining)
        finally:
            self.db_seconds += time.perf_counter() - started
            self.statements += 1

    async def fetch_all(self, query: Any, values: Optional[Dict[str, Any]] = None) -> Any:
        return await self._bounded("fetch_all", query, values)

    async def fetch_one(self, query: Any, values: Optional[Dict[str, Any]] = None) -> Any:
        return await self._bounded("fetch_one", query, values)


@asynccontextmanager
async def _group_shadow_transaction(db: Any, is_pg: bool):
    """One transaction for the shadow's reads, rolled back however it ends; READ ONLY on Postgres, so
    the server refuses any write. (SQLite, local dev only, has no READ ONLY transaction.)"""
    options: Dict[str, Any] = {"readonly": True} if is_pg else {}
    async with db.transaction(force_rollback=True, **options):
        # Counted from the moment the connection is checked out until just before it goes back (so
        # for an instant around each end it is counted as not holding: the reserve check then
        # subtracts it twice, which only ever makes it skip MORE).
        _GROUP_SHADOW_CONNECTED["n"] += 1
        try:
            yield
        finally:
            _GROUP_SHADOW_CONNECTED["n"] -= 1


async def _group_shadow_price_column_present(reader: _GroupShadowReader) -> bool:
    """`price_check_column_present`, asked through the shadow's own connection, and never written
    back to that probe's process cache (the shadow changes nothing the served path reads)."""
    from services import external_offer_dual_write as dual_write

    if dual_write._price_check_column.get("present"):
        return True
    row = await reader.fetch_one(dual_write.PRICE_CHECK_COLUMN_SQL)
    return bool(row and _row_to_dict(row).get("present"))


def _shadow_offer_brief(offer: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(offer, dict):
        return None
    price = offer.get("price")
    return {"offer_id": offer.get("offer_id"),
            "price": float(price) if isinstance(price, (int, float)) and not isinstance(price, bool) else None,
            "currency": offer.get("currency")}


def _shadow_legacy_cheapest(served: List[Dict[str, Any]], market_hint: Optional[str]) -> Optional[Dict[str, Any]]:
    """The cheapest SERVED offer a buyer could take at its price: a positive numeric price in the
    buyer's currency (the basis `_price_comparable_offers` uses), not known out of stock; first in
    served order on a tie. Freshness and the matcher's size verdict are NOT required -- the off
    answer has neither -- which is exactly the difference the shadow line measures."""
    basis = _declared_buyer_currency(market_hint) if market_hint else seed_serving_currency(None)
    best: Optional[Dict[str, Any]] = None
    for offer in served:
        if not isinstance(offer, dict):
            continue
        price = offer.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            continue
        if not basis or offer.get("currency") != basis:
            continue
        if offer.get("in_stock") is False or (
            not isinstance(offer.get("in_stock"), bool) and _availability_says_out_of_stock(offer.get("availability"))
        ):
            continue
        if best is None or float(price) < float(best["price"]):
            best = offer
    return _shadow_offer_brief(best)


def _group_shadow_compute(snap: Dict[str, Any], group: Dict[str, Any], rows: List[Any]) -> Dict[str, Any]:
    """What group mode would serve and mark, from the off answer's own offers plus the group-mode
    catalog read -- PURE (no I/O) and on deep copies, so nothing served is touched. Mirrors the
    handler's group steps in order: the catalog arm (host dedupe against the seed lane, no mint), the
    stale flag, merit rank, flagged last, buyer currency, fresh first, host-diverse head, fresh ahead
    of stale, the comparable set and its cheapest. Live-offer verification is NOT applied (network).
    The sibling SEED lane is NOT run; what it would have gated is counted."""
    market_hint = snap["market"]
    limit = snap["limit"]
    internal = copy.deepcopy(snap["internal"])
    # The seed lane's offers, as served by the off path; its catalog offers are re-read in group mode.
    external = [o for o in copy.deepcopy(snap["external"])
                if isinstance(o, dict) and (o.get("source") or {}).get("type") != "catalog_offer"]
    held_hosts: set = set()
    seen_hosts: set = set()
    for prior in external:
        held_hosts |= _offer_hosts(prior)
        src = prior.get("source") or {}
        for key in ("canonical_url", "destination_url"):
            h = _offer_destination_host(src.get(key))
            if h:
                seen_hosts.add(h)
        domain_host = _offer_destination_host(f"https://{src.get('domain')}" if src.get("domain") else None)
        if domain_host:
            seen_hosts.add(domain_host)
    to_gate, _skipped = _sibling_rows_to_gate(
        group["rows"], considered=snap["considered_seed_ids"], held_hosts=held_hosts,
    )

    catalog_sku_keys: Dict[str, Optional[str]] = {}
    defaulted_currency_ids: set = set()
    for row in rows or []:
        r = _row_to_dict(row)
        destination = str(r.get("destination_url") or "").strip()
        if not destination.startswith(("http://", "https://")):
            continue
        dest_host = _offer_destination_host(destination)
        if dest_host and dest_host in seen_hosts:
            continue
        if dest_host:
            seen_hosts.add(dest_host)
        offer_id = f"of:catalog_offer:{r.get('offer_id')}"
        catalog_sku_keys[offer_id] = r.get("sku_key")
        if not str(r.get("currency") or "").strip():
            defaulted_currency_ids.add(offer_id)
        external.append(_catalog_offer_entry(r, group_mode=True, redirect_url=None))

    _mark_price_stale(external)
    offers = _rank_offers_merit_first(internal + external)
    offers = [o for o in offers if not o.get("requires_live_verification")] + [
        o for o in offers if o.get("requires_live_verification")
    ]
    offers, _dropped = _offers_in_buyer_currency(offers, market_hint)
    fresh = [o for o in offers if not o.get("requires_live_verification")]
    flagged = [o for o in offers if o.get("requires_live_verification")]
    fresh = [o for o in fresh if not o.get("price_stale")] + [o for o in fresh if o.get("price_stale")]
    offers = _host_diverse_head(fresh, limit)
    if flagged and len(offers) < limit:
        offers = offers + _host_diverse_head(flagged, limit - len(offers))
    offers = [o for o in offers if not o.get("price_stale")] + [o for o in offers if o.get("price_stale")]

    comparable = _price_comparable_offers(
        offers, market_hint=market_hint, named_variant=bool(snap["sku_id"]),
        resolved_product_keys={str(m["product_key"]) for m in group["resolved"]},
        matched_catalog_offers=set(group["matched_offers"]), catalog_sku_keys=catalog_sku_keys,
        matched_seeds=dict(group["matched_seeds"]),
        seed_variants={str(r.get("id") or ""): _seed_variants(_ensure_seed_data_obj(r.get("seed_data")))
                       for r in group["rows"]},
        defaulted_currency_ids=defaulted_currency_ids,
    )
    best = _best_price_of(offers, comparable)
    stale = [o for o in offers if o.get("price_stale")]
    legacy_best = _shadow_offer_brief((snap["served"] or [None])[0])
    group_best: Any = (
        {"offer_id": best["offer_id"], "price": best["price"], "currency": best["currency"]}
        if best.get("offer_id") else "no_fresh_comparable_price"
    )
    return {
        "legacy_best": legacy_best,
        "legacy_cheapest": _shadow_legacy_cheapest(snap["served"], market_hint),
        "group_best": group_best,
        "best_differs": (legacy_best or {}).get("offer_id") != (group_best if isinstance(group_best, dict) else {}).get("offer_id"),
        "group_offers": len(offers),
        "comparable": len(comparable),
        "fresh": len(offers) - len(stale),
        "stale": len(stale),
        "price_stale": [
            {"offer_id": o.get("offer_id"),
             "host": _offer_destination_host(o.get("url") or (o.get("source") or {}).get("destination_url")
                                             or (o.get("source") or {}).get("canonical_url")) or None,
             "price_checked_at": o.get("price_checked_at")}
            for o in stale[:OFFERS_RESOLVE_GROUP_SHADOW_STALE_LISTED]
        ],
        "catalog_rows": len(rows or []),
        "sibling_seeds_not_evaluated": len(to_gate),
    }


def _group_shadow_cache_line(*, trigger: str, refreshed: bool, refresh_ms: Optional[int] = None,
                             reason: Optional[str] = None, error: Optional[str] = None,
                             pool_free: Any = None) -> None:
    """`offers_resolve_group_shadow_cache`: ONE line per key-set refresh (and per arming check that could
    not refresh, with its `reason`), so the shadow's state is visible with no offers traffic at all.
    Reads the skip counters WITHOUT resetting them (they still ride on the next shadow line)."""
    if pool_free is None:
        try:
            from db.database import database

            pool_free = _group_shadow_pool_free(database)
        except Exception:  # noqa: BLE001
            pool_free = None
    cks = _GROUP_SHADOW_CKS.get("cks")
    _pivota_warning_line(OFFERS_RESOLVE_GROUP_SHADOW_EVENT + "_cache", {
        "trigger": trigger,
        "mode": _group_seed_siblings_mode(),
        "refreshed": refreshed,
        "keys": len(cks) if cks is not None else None,
        "overflow": bool(_GROUP_SHADOW_CKS.get("overflow")),
        **({"refresh_ms": refresh_ms} if refresh_ms is not None else {}),
        "pool_free": pool_free if pool_free is not None else "unknown",
        "in_flight": len(_GROUP_SHADOW_IN_FLIGHT),
        "connected": _GROUP_SHADOW_CONNECTED["n"],
        "skipped": dict(_GROUP_SHADOW_SKIPS),
        "pid": os.getpid(),
        **({"reason": reason} if reason else {}),
        **({"error": error} if error else {}),
    })


async def _group_shadow_refresh_cks(db: Any, reader: "_GroupShadowReader", is_pg: bool, *, trigger: str) -> None:
    """Re-read the resolved key set (the caller holds `_GROUP_SHADOW_CKS["refreshing"]`), through the
    shadow's reader: its own READ ONLY transaction, every statement under a server-side timeout. A
    failure starts the retry backoff and is re-raised. Either way, one `_cache` line."""
    started = time.perf_counter()
    error: Optional[str] = None
    try:
        async with _group_shadow_transaction(db, is_pg):
            ck_rows = await reader.fetch_all(_GROUP_SHADOW_RESOLVED_CKS_SQL, {
                "kinds": list(RESOLVED_GROUP_KINDS), "strategies": list(RESOLVED_GROUP_STRATEGIES),
                "limit": OFFERS_RESOLVE_GROUP_SHADOW_CK_LIMIT,
            })
        cks = frozenset(str(_row_to_dict(r).get("content_key") or "") for r in ck_rows or []) - {""}
        overflow = len(ck_rows or []) >= OFFERS_RESOLVE_GROUP_SHADOW_CK_LIMIT
        _GROUP_SHADOW_CKS.update(cks=cks, loaded_at=time.monotonic(), failed_at=None, overflow=overflow)
        if overflow:
            # ONCE per refresh, not per request: until a refresh reads fewer keys, every request skips.
            _pivota_warning_line(OFFERS_RESOLVE_GROUP_SHADOW_EVENT + "_disabled", {
                "reason": "overflow", "keys": len(ck_rows or []),
                "limit": OFFERS_RESOLVE_GROUP_SHADOW_CK_LIMIT,
                "retry_after_seconds": OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS,
            })
    except BaseException as exc:
        _GROUP_SHADOW_CKS["failed_at"] = time.monotonic()
        error = f"{type(exc).__name__}: {str(exc)[:200]}"
        raise
    finally:
        _group_shadow_cache_line(trigger=trigger, refreshed=error is None,
                                 refresh_ms=int((time.perf_counter() - started) * 1000), error=error)


# ── ARMING: the shadow says it is alive with no offers traffic at all ──────────────────────────────
#
# The key set is refreshed LAZILY, from a shadow-mode request, so with no offers.resolve traffic it is
# never read and nothing is logged -- which looks exactly like a shadow that skips everything (a pool
# it cannot read, a cap that never frees). So in `shadow` mode ONLY, each worker process runs one
# detached loop (`start_group_shadow_arming`, from main.app_lifespan): shortly after startup, and then
# whenever the key set falls due (OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS), it refreshes it through
# the SAME gated path -- fail-closed pool check, cap, its own task in a fresh contextvars.Context, READ
# ONLY transaction, statement_timeout, the budget -- and the refresh logs its `_cache` line. A check
# that cannot refresh logs the line with its `reason` instead. It IS the per-TTL refresh, not a second
# one: it refreshes only a key set that is due (a lazy refresh that just ran pushes it back), and the
# `refreshing` flag keeps the two from ever running together. Mode `on` does not use the key set, and
# `off` starts nothing: no task, no query, no line.
OFFERS_RESOLVE_GROUP_SHADOW_ARM_DELAY_SECONDS = 5.0


def _group_shadow_next_refresh_in() -> float:
    """Seconds until the key set falls due (or its failure backoff ends), within [1, TTL]."""
    now = time.monotonic()
    cks = _GROUP_SHADOW_CKS.get("cks")
    due = 0.0 if cks is None else _GROUP_SHADOW_CKS["loaded_at"] + OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS - now
    failed_at = _GROUP_SHADOW_CKS.get("failed_at")
    if failed_at is not None:
        due = max(due, failed_at + OFFERS_RESOLVE_GROUP_SHADOW_CK_RETRY_SECONDS - now)
    return min(max(due + 0.05, 1.0), OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS)


async def _group_shadow_arm_refresh(trigger: str) -> None:
    from db.database import database

    is_pg = str(getattr(database, "url", "")).lower().startswith(("postgresql://", "postgres://"))
    reader = _GroupShadowReader(database, deadline=time.perf_counter() + OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS,
                                is_pg=is_pg)
    if _GROUP_SHADOW_CKS["refreshing"]:
        return  # a lazy refresh is running and logs its own line
    _GROUP_SHADOW_CKS["refreshing"] = True
    try:
        await _group_shadow_refresh_cks(database, reader, is_pg, trigger=trigger)
    except Exception:  # noqa: BLE001 -- on the line already
        pass
    finally:
        _GROUP_SHADOW_CKS["refreshing"] = False


async def _group_shadow_arm_once(trigger: str) -> bool:
    """One arming check. True when it ran a refresh, False when it could not (and logged why). Never
    raises; never waits past the budget."""
    try:
        if _GROUP_SHADOW_CKS["refreshing"]:
            return False
        from db.database import database

        try:
            free = _group_shadow_pool_free(database)
        except Exception:  # noqa: BLE001
            free = None
        if free is None:
            _group_shadow_cache_line(trigger=trigger, refreshed=False, reason="pool_unknown")
            return False
        if len(_GROUP_SHADOW_IN_FLIGHT) >= OFFERS_RESOLVE_GROUP_SHADOW_MAX_IN_FLIGHT:
            _group_shadow_cache_line(trigger=trigger, refreshed=False, reason="cap", pool_free=free)
            return False
        not_yet_connected = max(0, len(_GROUP_SHADOW_IN_FLIGHT) - _GROUP_SHADOW_CONNECTED["n"])
        if free - not_yet_connected <= OFFERS_RESOLVE_GROUP_SHADOW_POOL_RESERVE:
            _group_shadow_cache_line(trigger=trigger, refreshed=False, reason="pool_busy", pool_free=free)
            return False
        loop = asyncio.get_running_loop()
        task = loop.create_task(_group_shadow_arm_refresh(trigger), context=contextvars.Context())
        _GROUP_SHADOW_IN_FLIGHT.add(task)  # counts against the cap and the reserve like any shadow
        task.add_done_callback(lambda t: _group_shadow_task_done(t, {}))
        try:
            done, _pending = await asyncio.wait({task}, timeout=OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS + 0.1)
        except asyncio.CancelledError:
            task.cancel()  # shutdown: the refresh goes with the loop (its done callback still runs)
            raise
        if task not in done:
            task.cancel()  # stays in the in-flight set until it has unwound; its line says CancelledError
        return True
    except Exception as exc:  # noqa: BLE001
        _group_shadow_cache_line(trigger=trigger, refreshed=False, reason="arming_error",
                                 error=f"{type(exc).__name__}: {str(exc)[:200]}")
        return False


async def _group_shadow_arming_loop() -> None:
    await asyncio.sleep(OFFERS_RESOLVE_GROUP_SHADOW_ARM_DELAY_SECONDS)
    trigger = "startup"
    while True:
        wait = None
        try:
            if _group_seed_siblings_mode() == "shadow" and _group_shadow_cache_verdict(set()) == "refresh":
                if not await _group_shadow_arm_once(trigger):
                    wait = OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS  # could not refresh: next try in a TTL
            if wait is None:
                wait = _group_shadow_next_refresh_in()
        except Exception:  # noqa: BLE001
            wait = OFFERS_RESOLVE_GROUP_SHADOW_CK_TTL_SECONDS
        trigger = "periodic"
        await asyncio.sleep(wait)


def start_group_shadow_arming() -> "Optional[asyncio.Task[Any]]":
    """Called once per worker process from main.app_lifespan. In `shadow` mode: a detached arming loop,
    in a fresh contextvars.Context (the caller cancels it at shutdown). Any other mode: None -- no
    task, no query, no line. Never raises."""
    try:
        if _group_seed_siblings_mode() != "shadow":
            return None
        return asyncio.get_running_loop().create_task(_group_shadow_arming_loop(), context=contextvars.Context())
    except Exception:  # noqa: BLE001
        return None


async def _group_shadow_answer(snap: Dict[str, Any], *, deadline: float, record: Dict[str, Any]) -> bool:
    """The shadow's reads and its comparison, filling `record`. True when there is a line to log
    (the group is RESOLVED), False when there is nothing to say. Raises on any failure; the caller
    (`_run_group_shadow`) turns that into the line's `error`."""
    from db.database import database

    is_pg = str(getattr(database, "url", "")).lower().startswith(("postgresql://", "postgres://"))
    reader = _GroupShadowReader(database, deadline=deadline, is_pg=is_pg)
    record["_reader"] = reader
    keys = set(snap["keys"])
    if _group_shadow_cache_verdict(keys) == "refresh":
        if _GROUP_SHADOW_CKS["refreshing"]:
            _group_shadow_skip("refreshing")  # another shadow is refreshing the set right now
            return False
        _GROUP_SHADOW_CKS["refreshing"] = True
        try:
            await _group_shadow_refresh_cks(database, reader, is_pg, trigger="request")
        finally:
            _GROUP_SHADOW_CKS["refreshing"] = False
    verdict = _group_shadow_cache_verdict(keys)
    if verdict == "overflow":
        _group_shadow_skip("overflow")
    if verdict != "run":
        return False
    async with _group_shadow_transaction(database, is_pg):
        group = await _fetch_resolved_group(reader, aliases=snap["aliases"], market_hint=snap["market"],
                                            deadline=deadline)
        if len(group["resolved"]) < 2:
            return False
        record["content_key"] = str(group["resolved"][0].get("content_key") or "") or None
        record["members"] = len(group["members"])
        record["resolved"] = len(group["resolved"])
        present = await _group_shadow_price_column_present(reader)
        price_select, price_order, price_params = _catalog_price_freshness_fragments(present)
        record["price_column"] = present
        price_select += "\n                           o.sku_key AS sku_key,"
        # The WIDENED statement whatever OFFERS_CATALOG_ARM_RESOLVED_ONLY says: this line measures group
        # mode over the arm as it is off, so read its numbers as arm-off.
        rows = await reader.fetch_all(
            _catalog_offers_statement(price_select, price_order),
            {"aliases": snap["aliases"], "limit": max(snap["limit"], 1),
             "market": snap["market"],
             "buyer_currency": _declared_buyer_currency(snap["market"]),
             "unavailable": _catalog_unavailable_spellings(),
             **price_params},
        )
    record.update(_group_shadow_compute(snap, group, list(rows or [])))
    return True


def _group_shadow_emit(snap: Dict[str, Any], state: Dict[str, Any], error: Optional[str]) -> None:
    """The ONE line of a shadow. Never raises."""
    record = dict(state["record"])
    reader = record.pop("_reader", None)
    skipped = _group_shadow_take_skips()
    _pivota_warning_line(OFFERS_RESOLVE_GROUP_SHADOW_EVENT, {
        "product_id": snap.get("product_id"),
        "sku_id": snap.get("sku_id"),
        "market": snap.get("market"),
        **record,
        "shadow_ms": int((time.perf_counter() - state["started"]) * 1000),
        "shadow_db_ms": int((reader.db_seconds if reader else 0.0) * 1000),
        "shadow_statements": reader.statements if reader else 0,
        **({"skipped": skipped} if skipped else {}),
        **({"error": error} if error else {}),
    })


async def _group_shadow_task(snap: Dict[str, Any], state: Dict[str, Any]) -> None:
    """The detached shadow. Logs at most one line, and none once the budget timer has spoken."""
    error: Optional[str] = None
    try:
        log = await _group_shadow_answer(
            snap, deadline=state["started"] + OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS,
            record=state["record"],
        )
    except asyncio.CancelledError:
        state["done"] = True  # the budget timer (which has logged) or shutdown: unwind, say nothing
        raise
    except Exception as exc:  # noqa: BLE001 -- swallowed: the shadow never reaches the response
        log, error = True, f"{type(exc).__name__}: {str(exc)[:200]}"
    if state["done"]:
        return
    state["done"] = True
    if log:
        _group_shadow_emit(snap, state, error)


def _group_shadow_budget_spent(task: "asyncio.Task[Any]", snap: Dict[str, Any], state: Dict[str, Any]) -> None:
    """The budget timer: log `budget_exceeded` now and cancel the task. Never waits for it to unwind;
    it stays in _GROUP_SHADOW_IN_FLIGHT (and so counts against the cap) until it has."""
    if state["done"] or task.done():
        return
    state["done"] = True
    _group_shadow_emit(snap, state, "budget_exceeded")
    task.cancel()


def _group_shadow_task_done(task: "asyncio.Task[Any]", state: Dict[str, Any]) -> None:
    _GROUP_SHADOW_IN_FLIGHT.discard(task)
    timer = state.get("timer")
    if timer is not None:
        timer.cancel()
    if not task.cancelled():
        task.exception()  # retrieved, so asyncio never logs "Task exception was never retrieved"


async def _run_group_shadow(snap: Dict[str, Any]) -> None:
    """The BackgroundTasks callable. SPAWNS the shadow and returns at once -- it never awaits it, so
    the next request on this keep-alive connection is not held behind it. Never raises."""
    _spawn_shadow(snap, task_fn=_group_shadow_task, budget_fn=_group_shadow_budget_spent,
                  budget_seconds=OFFERS_RESOLVE_GROUP_SIBLING_BUDGET_SECONDS)


def _spawn_shadow(snap: Dict[str, Any], *, task_fn: Any, budget_fn: Any, budget_seconds: float) -> None:
    """Spawn one detached shadow (`task_fn(snap, state)`) under the shadows' shared limits: the
    in-flight cap and the pool reserve (both SKIP, never wait), a FRESH Context (its own pool
    connection), and a budget timer that calls `budget_fn(task, snap, state)`. Shared by the group
    shadow and the catalog arm's shadow, so the two together never hold more than the cap. Never raises."""
    try:
        if len(_GROUP_SHADOW_IN_FLIGHT) >= OFFERS_RESOLVE_GROUP_SHADOW_MAX_IN_FLIGHT:
            _group_shadow_skip("cap")
            return
        from db.database import database

        try:
            free = _group_shadow_pool_free(database)
        except Exception:  # noqa: BLE001
            free = None
        if free is None:
            # FAIL CLOSED: a pool we cannot read (missing, not connected, raising) may be exhausted.
            _group_shadow_skip("pool_unknown")
            return
        # The pool's free count already excludes every shadow that HOLDS a connection; a shadow
        # spawned but not yet connected (e.g. a second spawn in this same loop tick) does not show
        # in it yet, so it is subtracted here -- never the connected ones, which would count twice.
        not_yet_connected = max(0, len(_GROUP_SHADOW_IN_FLIGHT) - _GROUP_SHADOW_CONNECTED["n"])
        if free - not_yet_connected <= OFFERS_RESOLVE_GROUP_SHADOW_POOL_RESERVE:
            _group_shadow_skip("pool_busy")
            return
        loop = asyncio.get_running_loop()
        state: Dict[str, Any] = {"started": time.perf_counter(), "record": {}, "done": False, "timer": None}
        # A FRESH Context: `databases` 0.7 keeps the task's connection in a ContextVar, and a task
        # created the usual way copies the caller's context -- i.e. the request's connection.
        task = loop.create_task(task_fn(snap, state), context=contextvars.Context())
        _GROUP_SHADOW_IN_FLIGHT.add(task)
        # The done callback FIRST: whatever happens below, the task leaves the in-flight set when done.
        task.add_done_callback(lambda t: _group_shadow_task_done(t, state))
        state["timer"] = loop.call_later(budget_seconds, budget_fn, task, snap, state)
    except Exception:  # noqa: BLE001
        pass


def _schedule_group_shadow(
    background_tasks: Optional[BackgroundTasks],
    *,
    product_id: Optional[str],
    sku_id: Optional[str],
    market_hint: Optional[str],
    limit: int,
    aliases: List[str],
    content_keys: set,
    served: List[Dict[str, Any]],
    internal: List[Dict[str, Any]],
    external: List[Dict[str, Any]],
    considered_seed_ids: set,
) -> bool:
    """On the request path: decide, with no I/O, whether this request MAY name a resolved group, and
    if so hand `_run_group_shadow` a snapshot. Shallow copies only (the deep copy happens in the
    background). Never raises. True when a task was scheduled."""
    try:
        if background_tasks is None:
            return False
        if is_synthetic_call():
            # The shadow runs in a fresh Context, where the verdict is not visible, and its lines are a
            # measurement of real traffic: our own eval traffic schedules none (services/synthetic_call.py).
            return False
        keys = (set(content_keys) | set(aliases)) - {""}
        if not keys:
            return False
        verdict = _group_shadow_cache_verdict(keys)
        if verdict == "overflow":
            _group_shadow_skip("overflow")
            return False
        if verdict == "skip":
            return False
        background_tasks.add_task(_run_group_shadow, {
            "product_id": product_id, "sku_id": sku_id, "market": market_hint, "limit": limit,
            "aliases": list(aliases), "keys": frozenset(keys),
            "served": list(served), "internal": list(internal), "external": list(external),
            "considered_seed_ids": set(considered_seed_ids),
        })
        return True
    except Exception:  # noqa: BLE001
        return False


# ── CATALOG ARM SHADOW: OFFERS_CATALOG_ARM_RESOLVED_ONLY=shadow ───────────────────────────────────
#
# WHAT IT ANSWERS. Before the arm serves resolved siblings only, how many catalog offers -- and on how
# many listings -- would `on` withhold from what the off statement served? Shadow serves the OFF
# answer, sends no extra query on the request path, and logs ONE line (`offers_catalog_arm_shadow`,
# WARNING, `utils.logger`) per request whose off statement read any row.
#
# WHAT IT RUNS: the group shadow's machinery (`_spawn_shadow`): a detached task in a fresh Context
# under the shared in-flight cap and pool reserve, every statement through `_GroupShadowReader` in ONE
# READ ONLY transaction, bounded by OFFERS_CATALOG_ARM_SHADOW_BUDGET_SECONDS (`budget_exceeded`). Its
# reads are exactly `on`'s inputs: the listings the call NAMES, by every alias (as the resolved-only
# statement names them: signature or product_key, whatever their content_key), and the resolution
# (`_read_resolved_members`). A row is withheld when its listing is neither. When the engine's moves
# cannot be read, the line says `resolution: proposals_unread` and counts nothing.
OFFERS_CATALOG_ARM_SHADOW_EVENT = "offers_catalog_arm_shadow"
OFFERS_CATALOG_ARM_SHADOW_BUDGET_SECONDS = 1.0
# The resolved-only statement's own-listing match, as one read (a handful of aliases; bounded anyway).
_CATALOG_ARM_NAMED_LISTINGS_SQL = """
    SELECT d.product_key FROM catalog_products d
     WHERE d.pivota_signature_id = ANY(:aliases)
        OR d.product_key = ANY(:aliases)
     LIMIT 200
"""


def _schedule_catalog_arm_shadow(background_tasks: Optional[BackgroundTasks], snap: Dict[str, Any]) -> bool:
    """On the request path: hand `_run_catalog_arm_shadow` the snapshot. No I/O. Never raises. True when
    a task was scheduled. Our own eval traffic schedules none (as the group shadow)."""
    try:
        if background_tasks is None or is_synthetic_call():
            return False
        background_tasks.add_task(_run_catalog_arm_shadow, dict(snap))
        return True
    except Exception:  # noqa: BLE001
        return False


async def _run_catalog_arm_shadow(snap: Dict[str, Any]) -> None:
    """The BackgroundTasks callable: SPAWNS the shadow and returns at once. Never raises."""
    _spawn_shadow(snap, task_fn=_catalog_arm_shadow_task, budget_fn=_catalog_arm_shadow_budget_spent,
                  budget_seconds=OFFERS_CATALOG_ARM_SHADOW_BUDGET_SECONDS)


def _catalog_arm_shadow_count(row_keys: List[str], named: set, read: Dict[str, Any]) -> Dict[str, Any]:
    """PURE: what `on` would withhold of the rows the off statement served."""
    resolved = {str(m.get("product_key")) for m in read.get("resolved") or []}
    out: Dict[str, Any] = {"rows": len(row_keys), "named": len(named), "resolved": len(resolved)}
    if read.get("proposals_unread"):
        out["resolution"] = "proposals_unread"
        return out
    withheld = [pk for pk in row_keys if pk not in named and pk not in resolved]
    out["would_withhold"] = len(withheld)
    out["would_withhold_listings"] = len(set(withheld))
    return out


async def _catalog_arm_shadow_answer(snap: Dict[str, Any], *, deadline: float, record: Dict[str, Any]) -> None:
    """The shadow's two reads and its count, filling `record`. Raises on any failure; the task turns
    that into the line's `error`."""
    from db.database import database

    is_pg = str(getattr(database, "url", "")).lower().startswith(("postgresql://", "postgres://"))
    reader = _GroupShadowReader(database, deadline=deadline, is_pg=is_pg)
    record["_reader"] = reader
    async with _group_shadow_transaction(database, is_pg):
        named_rows = await reader.fetch_all(_CATALOG_ARM_NAMED_LISTINGS_SQL, {"aliases": snap["aliases"]})
        read = await _read_resolved_members(reader, aliases=snap["aliases"], deadline=deadline)
    named = {str(_row_to_dict(r).get("product_key") or "") for r in named_rows or []} - {""}
    record.update(_catalog_arm_shadow_count(list(snap["row_keys"]), named, read))


def _catalog_arm_shadow_emit(snap: Dict[str, Any], state: Dict[str, Any], error: Optional[str]) -> None:
    """The ONE line of a catalog arm shadow. Never raises."""
    record = dict(state["record"])
    reader = record.pop("_reader", None)
    _pivota_warning_line(OFFERS_CATALOG_ARM_SHADOW_EVENT, {
        "product_id": snap.get("product_id"),
        "sku_id": snap.get("sku_id"),
        "market": snap.get("market"),
        **record,
        "shadow_ms": int((time.perf_counter() - state["started"]) * 1000),
        "shadow_db_ms": int((reader.db_seconds if reader else 0.0) * 1000),
        "shadow_statements": reader.statements if reader else 0,
        **({"error": error} if error else {}),
    })


async def _catalog_arm_shadow_task(snap: Dict[str, Any], state: Dict[str, Any]) -> None:
    """The detached shadow. Logs one line, and none once the budget timer has spoken."""
    error: Optional[str] = None
    try:
        await _catalog_arm_shadow_answer(
            snap, deadline=state["started"] + OFFERS_CATALOG_ARM_SHADOW_BUDGET_SECONDS, record=state["record"],
        )
    except asyncio.CancelledError:
        state["done"] = True  # the budget timer (which has logged) or shutdown: unwind, say nothing
        raise
    except Exception as exc:  # noqa: BLE001 -- swallowed: the shadow never reaches the response
        error = f"{type(exc).__name__}: {str(exc)[:200]}"
    if state["done"]:
        return
    state["done"] = True
    _catalog_arm_shadow_emit(snap, state, error)


def _catalog_arm_shadow_budget_spent(task: "asyncio.Task[Any]", snap: Dict[str, Any], state: Dict[str, Any]) -> None:
    """The budget timer: log `budget_exceeded` now and cancel the task (it stays in flight until unwound)."""
    if state["done"] or task.done():
        return
    state["done"] = True
    _catalog_arm_shadow_emit(snap, state, "budget_exceeded")
    task.cancel()


def _host_diverse_head(offers: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Truncate to `limit` while keeping one offer per DESTINATION HOST at the front.

    WHY. This op exists to show cross-merchant competition, and a plain `[:limit]` destroys exactly
    that. With no `sku_id` the seed lane fans out one offer PER VARIANT — up to `min(12, limit)`
    of them, all to the same host and all at the same confidence as a catalog retailer offer.
    Stable sort plus seeds-appended-first means a ten-shade lipstick ships ten links to ONE seller
    and truncates the competing retailer away. Measured against the real route: 10 variants at
    limit=10 shipped 0 catalog offers; 3 variants at limit=3 the same. In prod that is 6 products
    at limit=10, 50 at limit=3 and 98 at limit=2 — and the CALLER picks the limit.

    The head takes the first offer of each distinct host in RANK order — never reordering within a
    host, never promoting a worse offer above a better one from the same seller — then fills the
    remaining slots in rank order. An offer whose host cannot be derived counts as its own host:
    collapsing those would merge every internal offer, which names no destination at all, into a
    single slot.
    """
    if limit <= 0 or len(offers) <= limit:
        return offers[:limit]

    seen: set = set()
    head: List[Dict[str, Any]] = []
    head_ids: set = set()
    for idx, offer in enumerate(offers):
        src = offer.get("source") or {}
        host = _offer_destination_host(
            offer.get("url") or src.get("canonical_url") or src.get("destination_url")
        )
        key = host or f"no-host-{idx}"
        if key in seen:
            continue
        seen.add(key)
        head.append(offer)
        head_ids.add(id(offer))
        if len(head) >= limit:
            return head

    for offer in offers:
        if id(offer) in head_ids:
            continue
        head.append(offer)
        if len(head) >= limit:
            break
    return head


def _format_domain_display_name(domain: str) -> str:
    host = (domain or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    for prefix in ("m.", "shop.", "store."):
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    if not host:
        return "Official Site"
    label = host.split(".")[0]
    label = re.sub(r"[^a-z0-9]+", " ", label).strip()
    if not label:
        return "Official Site"
    name = " ".join(part.capitalize() for part in label.split())
    return f"{name} Official Site"


def _external_seed_display_name(row: Dict[str, Any], seed_data: Dict[str, Any]) -> str:
    for key in ("merchant_name", "brand", "vendor", "store_name"):
        raw = row.get(key) or seed_data.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    domain = (
        row.get("domain")
        or seed_data.get("domain")
        or _seed_domain_from_url(seed_data.get("canonical_url") or seed_data.get("destination_url"))
        or _seed_domain_from_url(row.get("canonical_url") or row.get("destination_url"))
    )
    return _format_domain_display_name(str(domain))


def _strip_accents(text: str) -> str:
    if not text:
        return ""
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(c)
    )


def _normalize_offer_title(text: str) -> str:
    if not text:
        return ""
    ascii_text = _strip_accents(text.lower())
    ascii_text = re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()
    return ascii_text


def _offer_price_key(price: Any) -> Optional[int]:
    if price is None:
        return None
    try:
        value = float(price)
    except Exception:
        return None
    if value <= 0:
        return None
    return int(round(value * 100))


def _build_offer_keys(title: str, price: Any, currency: str, vendor: Optional[str]) -> set[str]:
    keys: set[str] = set()
    title_key = _normalize_offer_title(title)
    if not title_key:
        return keys
    currency_key = (currency or "USD").upper()
    price_key = _offer_price_key(price)
    base = f"{title_key}|{currency_key}|{price_key}" if price_key is not None else f"{title_key}|{currency_key}"
    keys.add(base)
    if vendor:
        vendor_key = _normalize_offer_title(vendor)
        if vendor_key:
            keys.add(
                f"{title_key}|{vendor_key}|{currency_key}|{price_key}"
                if price_key is not None
                else f"{title_key}|{vendor_key}|{currency_key}"
            )
    return keys


def _collect_internal_offer_keys(items: List[Any]) -> tuple[set[str], set[str]]:
    offer_keys: set[str] = set()
    ids: set[str] = set()
    for item in items:
        if isinstance(item, StandardProduct):
            title = item.title or ""
            price = item.price
            currency = item.currency or "USD"
            vendor = item.vendor
            if item.product_id:
                ids.add(str(item.product_id))
            if item.id:
                ids.add(str(item.id))
            for v in item.variants or []:
                vid = getattr(v, "variant_id", None) or getattr(v, "id", None)
                if vid:
                    ids.add(str(vid))
            offer_keys.update(_build_offer_keys(title, price, currency, vendor))
        elif isinstance(item, dict):
            title = item.get("title") or item.get("name") or ""
            price = item.get("price")
            if isinstance(price, dict):
                price = price.get("amount") or price.get("value")
            currency = item.get("currency") or item.get("price", {}).get("currency") or "USD"
            vendor = item.get("vendor") or item.get("brand")
            pid = item.get("product_id") or item.get("id")
            if pid:
                ids.add(str(pid))
            for v in item.get("variants") or []:
                if isinstance(v, dict):
                    vid = v.get("variant_id") or v.get("id") or v.get("sku")
                else:
                    vid = getattr(v, "variant_id", None) or getattr(v, "id", None)
                if vid:
                    ids.add(str(vid))
            offer_keys.update(_build_offer_keys(title, price, currency, vendor))
    return offer_keys, ids


def _filter_external_seed_wrappers(
    wrappers: list[dict[str, Any]],
    offer_keys: set[str],
    internal_ids: set[str],
) -> list[dict[str, Any]]:
    if not wrappers:
        return []
    filtered: list[dict[str, Any]] = []
    for wrapper in wrappers:
        product = wrapper.get("product") or {}
        if not isinstance(product, dict):
            filtered.append(wrapper)
            continue
        # An attached seed (resolved to a canonical pg/sig) IS the merchant offer for that product. Drop it
        # only when the same product is ALSO being served internally in THIS result — i.e. real dedup against
        # an internal id or a colliding internal offer (same title/price/vendor). Otherwise the seed is the
        # only representation of that offer and must surface. Previously attached seeds were dropped
        # unconditionally, which collapsed legitimate beauty offers to near-zero on the keyless/agent path
        # where no internal offer is served. (#1659 recall)
        external_id = product.get("product_id") or product.get("external_product_id")
        if external_id and str(external_id) in internal_ids:
            continue
        # Soft dedup: only drop when this is a FULL offer-key collision with a served internal offer (all of
        # the seed's offer keys present), i.e. a true internal twin. A partial overlap (e.g. same title/price
        # but no vendor match) keeps the seed, preserving the existing soft-prune contract.
        seed_offer_keys = _build_offer_keys(
            product.get("title") or "",
            product.get("price"),
            product.get("currency") or "USD",
            product.get("vendor") or product.get("brand"),
        )
        if seed_offer_keys and seed_offer_keys.issubset(offer_keys):
            continue
        filtered.append(wrapper)
    return filtered


def _normalize_external_seed_structured_ingredient_ids(
    row: Dict[str, Any],
    seed_data: Dict[str, Any],
) -> List[str]:
    return _shared_normalize_external_seed_structured_ingredient_ids(row, seed_data)


def _normalize_external_seed_product_type(
    row: Dict[str, Any],
    seed_data: Dict[str, Any],
) -> str:
    return _shared_normalize_external_seed_product_type(row, seed_data)


def _build_external_seed_filter_product(
    *,
    row: Dict[str, Any],
    seed_data: Dict[str, Any],
    external_product: Dict[str, Any],
) -> StandardProduct:
    return _shared_build_external_seed_filter_product(
        row=row,
        seed_data=seed_data,
        external_product=external_product,
    )


def _handover_product_key(row: Any, seed_data: Any) -> Optional[str]:
    """The key the resolver looks up, read from the SAME two places the identity parse reads it.

    `_external_seed_redirect_identity` takes `attached_product_key` from the row OR from
    `seed_data`; the first cut of #2151 primed from the row only, so a seed carrying the key
    solely inside its snapshot got a parsed merchant and platform but no catalog lookup at all —
    a silent half-wiring that reads exactly like "this product has no identity".
    """
    row = row if isinstance(row, dict) else {}
    seed_data = seed_data if isinstance(seed_data, dict) else {}
    return str(
        row.get("attached_product_key") or seed_data.get("attached_product_key") or ""
    ).strip() or None


def _external_seed_redirect_identity(
    *,
    row: Dict[str, Any],
    seed_data: Dict[str, Any],
    offer_variant_id: Optional[str] = None,
    handover: Optional[HandoverVariant] = None,
    # The per-variant lane's own stored entry (offers.resolve). None = a product-grain caller.
    offer_variant: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[str]]:
    """Derive the attribution identity for an external-seed redirect.

    ``attached_product_key`` is stored double-colon as
    ``prod::{merchant_id}::{platform}::{source_product_id}`` (make_catalog_product_key,
    IDENTITY_REFERENCE §2; the pipe form is a never-persisted transport, Trap T1), so
    an *attached* seed yields the pivota merchant id, the platform, and the canonical
    product id. A standalone seed
    (no attached key) yields Nones for those — an honest Tier-2a referral with no merchant
    join. The shop host + variant id gate whether a Shopify cart permalink can be built.
    """
    row = row or {}
    seed_data = seed_data or {}
    attached_key = str(
        row.get("attached_product_key") or seed_data.get("attached_product_key") or ""
    ).strip()
    merchant_id: Optional[str] = None
    platform: Optional[str] = None
    canonical_product_id: Optional[str] = None
    # attached_product_key STORAGE is the double-colon form
    # prod::{merchant}::{platform}::{source_product_id} (IDENTITY_REFERENCE §2);
    # the pipe form is a never-persisted transport (Trap T1). The old parse only
    # handled pipe, so on every real (double-colon) seed merchant/platform/
    # product stayed None → surface_click_events.merchant_id NULL. Handle both.
    # The BARE source product id, kept beside the full key. `variant_identity` compares a
    # variant id against its parent with `startswith`, so the full `prod::m::platform::<spid>`
    # key never matches a bare `<spid>` — passing the key twice, as the first cut of the attach
    # branch did, is a parent pair that catches half of what it looks like it catches, which is
    # exactly the defect round 2 added `Candidate.source_product_id` to fix in the resolver.
    source_product_id: Optional[str] = None
    if attached_key.startswith("prod::"):
        parts = attached_key.split("::")
        if len(parts) >= 4:
            merchant_id = parts[1].strip() or None
            platform = parts[2].strip() or None
            canonical_product_id = attached_key
            # Rejoined, because a source product id may itself contain the separator.
            source_product_id = "::".join(parts[3:]).strip() or None
    elif attached_key.count("|") >= 2:
        merchant_part, platform_part, rest = attached_key.split("|", 2)
        merchant_id = merchant_part.strip() or None
        platform = (platform_part.strip() or None)
        canonical_product_id = attached_key
        source_product_id = rest.strip() or None
    source_product_id = source_product_id or str(
        row.get("external_product_id") or seed_data.get("external_product_id") or ""
    ).strip() or None

    attached_variant_id = str(
        row.get("attached_variant_id") or seed_data.get("attached_variant_id") or ""
    ).strip() or None
    variant_id = attached_variant_id or (str(offer_variant_id).strip() if offer_variant_id else None) or None

    shop_domain = str(row.get("domain") or seed_data.get("domain") or "").strip() or None
    if not shop_domain:
        shop_domain = _seed_domain_from_url(
            row.get("destination_url") or seed_data.get("destination_url") or row.get("canonical_url")
        ) or None

    # ADR-009 D3 (docs/adr/ADR-009-seller-of-record-identity.md; IDENTITY_REFERENCE
    # §4): carry the seed's stored seller-of-record (seller_ref) + seed_kind so the
    # T2-1 redirect stamps them into the signed token ctx alongside the ANCHOR
    # merchant_id above. T2-2 closure keys the conversion SUBJECT by seller_ref;
    # the anchor stays a separate surface dimension. Read-only here — the value is
    # DERIVED AT WRITE TIME (services/seller_identity.derive_seed_seller) and stored
    # on the row, so the hot redirect path does no minting. NULL (legacy/pre-A9-4
    # rows) threads through as None and closure stamps seller_ref_missing.
    seller_ref = str(row.get("seller_ref") or seed_data.get("seller_ref") or "").strip() or None
    seed_kind = str(row.get("seed_kind") or seed_data.get("seed_kind") or "").strip() or None

    # STOREFRONT EVIDENCE (services/shopify_variant_identity). The `platform` parsed above
    # is the INTAKE LANE — "external_seed" for the whole crawl cohort — but the consumer of
    # this field, _make_external_redirect_url's is_shopify gate, needs the STOREFRONT's
    # platform, and for that cohort the two diverge on essentially every row (measured:
    # 81/81 reachable PDPs are Shopify on custom domains). A successful `/products/x.js`
    # parse is definitive proof of Shopify-ness, and the backfill stamps that proof into
    # seed_data.snapshot. Two hard rules keep this from becoming the round-3 regression:
    #
    #   * OVERRIDE ONLY THE LANE LABEL. A real attached platform ("wix", "woocommerce")
    #     is writer-verified identity; snapshot evidence never outranks it. Only None or
    #     the lane token itself is eligible.
    #   * NEVER GUESS A VARIANT. The stamped id is used only when the product has exactly
    #     one variant (sole_stamped_variant_id); otherwise the permalink is declined.
    #
    # (Two claims that stood here have been retracted by later rounds and are stated here so
    # nobody re-derives them from a stale comment: "a numeric attached_variant_id always
    # wins" — false, being all-digits is not evidence of being a SHOPIFY id, see :7007; and
    # "the cart and the attribution ctx then name the SAME variant" — false, they are
    # deliberately separate channels, see :6988.)
    #
    # Price, currency, availability and every other serving read are untouched on purpose:
    # this function feeds the REDIRECT, and widening it past identity is exactly what made
    # the previous attempt serve a frozen snapshot price as live.
    # ROUND-4 CORRECTION: `variant_id` is deliberately NOT overridden any more. The first
    # version replaced a SKU-shaped id with the stamped numeric one so cart and attribution
    # would "name the same variant" — but the attribution layer cross-fills BOTH ways
    # (commerce_attribution_service: `product_id = fallback or variant_id` and vice versa),
    # so the numeric id leaked UP A GRAIN into surface_click_events.canonical_product_id,
    # and an attached SKU that joins catalog aliases (canonical_variant_id ~ sku_key) was
    # silently replaced by a value that joins nothing. Attribution therefore keeps its
    # pre-change values byte for byte, and the recovered id travels on `cart_variant_id`,
    # a channel only the cart-permalink construction reads — never the token ctx.
    # THE CART VARIANT ID IS CHOSEN BY PROVENANCE, NEVER BY SHAPE, AND NEVER BY FALLBACK.
    #
    # `variant_id` above is an ATTRIBUTION value: `_seed_offer_variant_id` resolves it from
    # variant_id | variantId | sku | sku_id | id, so it is routinely a SKU string or a
    # synthetic "{epid}-default". Being all-digits does not make such a value a Shopify
    # variant id — that was the round-5 P0, where a numeric SKU built a cart for a product
    # Shopify never had under that id, on multi-variant products where the stamped-id guard
    # had deliberately declined.
    #
    # Round 5 fixed only the evidence-derived branch and left the `or` fallback standing for
    # the rest, which left the identical bug reachable through an ATTACHED shopify product
    # (platform writer-verified, so no evidence flip, and variant_id still from the SKU
    # chain). A conditional fallback is still a fallback. So there is none: this value is set
    # from a source whose provenance justifies it, or it stays None and the redirect degrades
    # to referral_only — which is the correct, honest outcome when we cannot name the variant.
    cart_variant_id: Optional[str] = None
    if platform in (None, "external_seed") and storefront_is_shopify(seed_data):
        platform = "shopify"
        # ROUND-5 CORRECTION. This used to run only `if not extract_shopify_numeric_variant_id(
        # variant_id)`, on the reasoning that a numeric id already in hand needs no second
        # channel. That reasoning was wrong: `variant_id` here comes from
        # `_seed_offer_variant_id` (variant_id | variantId | sku | sku_id | id), and a plain
        # NUMERIC SKU satisfies extract_shopify_numeric_variant_id by design. So a seed whose
        # sku was e.g. "80072940" skipped this branch, and the builder's `cart_variant_id or
        # variant_id` fallback then prefilled a cart from a number Shopify never issued as a
        # variant id — INCLUDING on multi-variant products where sole_stamped_variant_id had
        # deliberately declined. Demonstrated end to end before this fix.
        #
        # When the platform label is EVIDENCE-DERIVED, the stamped id is the only value we
        # have any evidence for, so it is used unconditionally or the permalink is declined.
        #
        # #2151: the STAMP IS NOT THE ONLY EVIDENCE ANY MORE, and measured on prod
        # 2026-09-08 it was never any evidence at all — `snapshot.variants[].shopify_variant_id`
        # is present on 0 of 11,834 active seeds, because its producer
        # (scripts/backfill_shopify_variant_ids.py) has never run at scale. The identity the
        # 2026-09-08 backfill recovered lives in `catalog_skus.source_variant_id`, and
        # `services/handover_variant_identity` resolves it there under the same refusals this
        # branch has always applied (merchant-issued only, never a guess between candidates).
        #
        # `handover` is THE decision when a caller supplied one — it already contains the
        # seed-stamp path as its own zero-candidate case, so there is no `or` here and no
        # second decision-maker. A caller that did not wire a resolver keeps the previous
        # behaviour byte for byte, which is what every pre-#2151 test asserts.
        cart_variant_id = (
            handover.variant_id if handover is not None else sole_stamped_variant_id(seed_data)
        )
    elif platform == "shopify":
        # Writer-verified Shopify attachment. `attached_variant_id` is INTENDED to be catalog
        # identity (catalog_skus.source_variant_id), which for platform='shopify' is the
        # Shopify variant id — but that is a convention, not an enforced one: the attach
        # endpoints (routes/employee_products attach_external_seed, the CSV column) store
        # whatever string an operator posts, with no catalog lookup, and
        # attached_seed_runtime_evidence matches the same column against the SEED's own
        # variant_id/sku. So this is the one branch here whose input is operator-typed.
        # extract_shopify_numeric_variant_id bounds the damage to all-digit values, and the
        # branch is strictly narrower than the pre-round-5 behaviour it replaced — but if a
        # wrong-cart report ever traces back here, this is why.
        #
        # #2151: the SKU chain is consulted now, and it is consulted FIRST. That is the
        # opposite of what the sentence above used to say, and the reason is the sentence above
        # it: this is the one branch whose input is operator-typed, with no catalog lookup
        # behind it. A `catalog_skus` row that `services/variant_identity` calls MERCHANT_ISSUED
        # is better provenance than a string somebody pasted into an attach form.
        #
        # THREE ANSWERS, and the middle one is the round-1 P1. The first cut let a lone catalog
        # row win unconditionally: an operator had attached the $140 Standard, catalog held one
        # merchant-issued row for the $95 Mini, and the buyer's prefilled cart named the Mini —
        # the wrong-size hazard this lane refuses on the other branch, reached through the one
        # door left open. So: they agree, or catalog speaks alone, and we use the id; they are
        # two DIFFERENT merchant-issued ids, and we do not know which physical thing the buyer
        # would receive, so the honest answer is a referral; catalog says nothing, and the
        # operator value is used exactly as before.
        #
        # ONE PREDICATE DECIDES THE VETO — and, precisely, only the veto. Round 2 found this
        # branch asking `extract_shopify_numeric_variant_id`, which accepts ANY digit string,
        # while the resolver required 8+ digits or a gid, so a 5-digit operator SKU could veto a
        # real catalog id under a comment claiming both applied the same rule.
        # `names_a_merchant_issued_variant` is that rule, parent-aware, shared with the
        # resolver's admission and contradiction checks.
        #
        # `extract_shopify_numeric_variant_id` IS STILL HERE, deliberately, and round 3 was
        # right that the earlier wording hid it: it decides what value SHIPS when catalog is
        # silent, and that is the pre-#2151 behaviour this branch preserves byte for byte. So a
        # 5-digit operator SKU can still become `cart_variant_id` on a product with no catalog
        # row — as it always could — but it can no longer withdraw one we resolved. Two
        # questions, two predicates, on purpose.
        _operator_vid = extract_shopify_numeric_variant_id(attached_variant_id)
        _catalog_vid = handover.variant_id if handover is not None else None
        _operator_is_identity = names_a_merchant_issued_variant(
            attached_variant_id, product_key=attached_key, product_id=source_product_id
        )
        if (
            _catalog_vid
            and _operator_is_identity
            and canonical_variant_id(attached_variant_id) != _catalog_vid
        ):
            cart_variant_id = None
        elif _catalog_vid:
            cart_variant_id = _catalog_vid
        elif _operator_vid and _attached_variant_is_this_offer(
            seed_data,
            offer_variant_id=offer_variant_id,
            attached_variant_id=attached_variant_id,
            offer_variant=offer_variant,
            product_key=attached_key,
            product_id=source_product_id,
        ):
            cart_variant_id = _operator_vid
        else:
            # THE OPERATOR ID NAMES ONE VARIANT, AND THIS OFFER MAY BE ANOTHER. It is seed-wide,
            # so on a multi-variant seed every per-variant offer used to carry a cart for that
            # one variant: review of #2620 (2026-10-14) shipped an in-stock $19 offer with
            # `cart_prefilled: true` and a cart for the sold-out $29 sibling. A price belongs to
            # the exact variant it was quoted for, so an offer that is not the attached variant
            # gets the referral, not someone else's cart.
            cart_variant_id = None

    return {
        "merchant_id": merchant_id,
        "platform": platform,
        "product_id": canonical_product_id,
        "variant_id": variant_id,
        "cart_variant_id": cart_variant_id,
        "shop_domain": shop_domain,
        "seller_ref": seller_ref,
        "seed_kind": seed_kind,
    }


def _seed_source_product_id(row: Dict[str, Any], seed_data: Dict[str, Any]) -> Optional[str]:
    """The BARE source product id `_external_seed_redirect_identity` compares variant ids against:
    the tail of `attached_product_key` (double-colon storage form, or the pipe transport form),
    else `external_product_id`. Same parse, so `_cart_is_the_named_offer`'s contradiction check asks
    the question #2623's attach rule asks: with `external_product_id` instead, an entry whose `id`
    restates the attached product read as a merchant-issued variant and refused a lone listing's
    own cart (review r2 of the named-variant guard)."""
    row = row or {}
    seed_data = seed_data or {}
    attached_key = str(row.get("attached_product_key") or seed_data.get("attached_product_key") or "").strip()
    tail: Optional[str] = None
    if attached_key.startswith("prod::"):
        parts = attached_key.split("::")
        if len(parts) >= 4:
            tail = "::".join(parts[3:]).strip() or None
    elif attached_key.count("|") >= 2:
        tail = attached_key.split("|", 2)[2].strip() or None
    return tail or str(row.get("external_product_id") or seed_data.get("external_product_id") or "").strip() or None


def _cart_is_the_named_offer(
    cart_variant_id: Any, *, seed_data: Dict[str, Any], offer_variant: Dict[str, Any], named_variant_id: Any,
    product_key: Optional[str] = None, product_id: Optional[str] = None,
) -> bool:
    """May an offer for a NAMED variant carry a cart for `cart_variant_id`? (No cart: trivially.)

    When the id is one of the offer's OWN: the named id itself, and every id the stored entry the
    offer IS names, and the ONE snapshot entry answering to the name -- read by the lane's shared
    reader (`stored_entry_variant_ids`: canonical identity keys, plus the `?variant=N` of a JSON-LD
    offer `@id`-shaped id, the shape most stored entries carry, census 2026-10-15). The snapshot
    counts because it is the same variant under another read: the route's `_seed_variants` reads
    top-level `variants` only, so a seed storing its variants solely in `snapshot.variants` serves a
    named one as the `[{}]` fallback while the stamp the cart comes from sits on that very snapshot
    entry. Two snapshot entries answering to one name say nothing.

    Or when the offer IS the seed's one stored variant (by object, as `_attached_variant_is_this_offer`
    identifies it) and nothing on that entry contradicts the cart: a lone entry is "nothing to choose
    between", the rule #2623 and #2624 apply to the operator's id and the sole catalog row, and naming
    that variant (by its SKU, say) must not cost it the cart its listing gets unnamed. The
    contradiction check is HERE, not left to those rules: review found only the operator rule
    applying it to every key -- the sole catalog row is contradicted on `variant_id|variantId|id`
    only, and the seed stamp never looks at the top-level entry -- so a lone entry stamped
    `shopify_variant_id: ...002` was handed a sole catalog row's or a snapshot stamp's ...000.
    Claimed ids only (`stored_entry_claimed_variant_ids`: never a `sku`, which may match a variant but
    not refuse one; a URL-shaped id contributes its `?variant=`), judged parent-aware against the
    attached key's product.
    """
    cart = canonical_variant_id(cart_variant_id)
    if not cart:
        return True

    named = canonical_variant_id(named_variant_id)
    own = stored_entry_variant_ids(offer_variant) | {
        x for x in (named, url_named_variant_id(named_variant_id)) if x
    }
    snapshot = seed_data.get("snapshot") if isinstance(seed_data, dict) else None
    snapshot_variants = snapshot.get("variants") if isinstance(snapshot, dict) else None
    if named and isinstance(snapshot_variants, list):
        twins = [x for x in snapshot_variants if stored_entry_answers_to(x, named)]
        if len(twins) == 1:
            own |= stored_entry_variant_ids(twins[0])
    if cart in own:
        return True
    served = _seed_variants(seed_data)
    # The SAME variant read twice (#2627): an entry the corroborated fold -- the snapshot holds
    # exactly one variant and it is the cart's, the entry claims no other, the price agrees -- makes
    # the cart's variant. That is the cart #2627 restores for a SKU-named entry; it is its own.
    if isinstance(offer_variant, dict) and offer_variant and any(v is offer_variant for v in served) and (
        entry_is_the_sole_variant_read_again(
            offer_variant, variant_id=cart, stored=served, seed_data=seed_data,
            product_key=product_key, product_id=product_id,
        )
    ):
        return True
    if not (len(served) == 1 and served[0] is offer_variant):
        return False
    # THE CALLER'S NAME IS A CLAIM HERE (the owner, 2026-10-15). A stored `sku` may match a variant but
    # never refuse one, because on this corpus it is routinely a barcode -- but that doctrine is for
    # data that came WITH the entry. A name the caller sent is an assertion about which variant the
    # buyer wants, and when it is itself shaped like a merchant-issued id (parent-aware, so a
    # restated product id is not one) and differs from the cart, a cart for the other id is a silent
    # substitution. Refusing costs at worst a click (a barcode-named single-variant listing lands on
    # its PDP); not refusing can charge for the wrong shade. Only on this branch: everywhere else
    # the cart is already one of the offer's own ids, or the corroborated fold above has proven the
    # product has exactly one variant. (The name differs from the cart by construction here: it is
    # one of `own`, and a cart in `own` has already returned.)
    if names_a_merchant_issued_variant(named, product_key=product_key, product_id=product_id):
        return False
    return not any(
        claimed != cart
        and names_a_merchant_issued_variant(claimed, product_key=product_key, product_id=product_id)
        for claimed in stored_entry_claimed_variant_ids(offer_variant)
    )


def _attached_variant_is_this_offer(
    seed_data: Dict[str, Any],
    *,
    offer_variant_id: Optional[str],
    attached_variant_id: Optional[str],
    offer_variant: Optional[Dict[str, Any]] = None,
    product_key: Optional[str] = None,
    product_id: Optional[str] = None,
) -> bool:
    """May a seed-wide `attached_variant_id` name the cart of this offer?

    PER-VARIANT LANE (`offer_variant` given — offers.resolve). The offer is identified by OBJECT
    among the stored variants, never by an id string: two entries can share one (both `sku: X`)
    or both have none, and string matching then handed the first, $19 entry the $29 sibling's
    cart (review of #2623). The entry gets the cart when one of its identity keys answers to the
    attached id. Failing that, only a seed storing exactly that one variant may still take it,
    and only when nothing on the entry names a DIFFERENT merchant-issued variant. An offer that
    is no stored entry (the `[{}]` fallback) gets it only on a seed storing at most one variant,
    under the same contradiction check on its id and the lone entry.

    PRODUCT-GRAIN CALLERS (`offer_variant` None — the card lanes). Unchanged from before except
    for the contradiction check: no offer id, or a seed storing at most one variant, is "nothing
    to choose"; otherwise the offer id must answer. The card lanes pass no per-variant identity
    today and are a known follow-up, not this rule's job.

    Ids compare canonically (a gid and its bare number agree). Contradiction uses
    `names_a_merchant_issued_variant`, parent-aware, on CLAIM keys only — never a `sku`, which
    on this corpus is routinely a barcode and may match but not refuse (the L3469 doctrine) —
    and on the offer STRING only when it is a Shopify gid, since that string comes from a chain
    that includes `sku`.
    """
    target = canonical_variant_id(attached_variant_id)
    if not target:
        return False
    served = _seed_variants(seed_data)
    offer = str(offer_variant_id or "").strip()

    def _contradicts(value: Any) -> bool:
        return bool(
            names_a_merchant_issued_variant(value, product_key=product_key, product_id=product_id)
            and canonical_variant_id(value) != target
        )

    def _offer_contradicts() -> bool:
        # The OFFER STRING comes from `_seed_offer_variant_id`, whose chain includes `sku`: a bare
        # number there may be a barcode, and a barcode may match but never refuse
        # (`test_an_attached_shopify_seed_uses_catalog_identity_not_the_sku_chain`). Only a
        # Shopify gid is unambiguously a variant claim, so only a gid may contradict here.
        return offer.lower().startswith("gid://shopify/productvariant/") and _contradicts(offer)

    def _entry_contradicts(v: Dict[str, Any]) -> bool:
        # The shared reader's CLAIM ids (no `sku`), URL-shaped ids read for their `variant=`.
        return any(_contradicts(x) for x in stored_entry_claimed_variant_ids(v))

    def _answers(v: Dict[str, Any]) -> bool:
        # The ONE reader every matcher in this lane uses (services/handover_variant_identity):
        # it also reads `?variant=N` off a JSON-LD `@id`-shaped id, the shape most stored
        # entries carry (census 2026-10-15).
        return stored_entry_answers_to(v, target)

    if offer_variant is not None:
        mine = next((v for v in served if v is offer_variant), None)
        if mine is not None:
            if _answers(mine):
                # Several entries naming it at different prices: whose price is the cart's?
                return namers_agree_on_price(served, target)
            return len(served) == 1 and not _entry_contradicts(mine)
        if len(served) > 1:
            return False
        return not _offer_contradicts() and not any(_entry_contradicts(v) for v in served)

    if len(served) <= 1:
        return not _offer_contradicts() and not any(_entry_contradicts(v) for v in served)
    if not offer:
        return True
    mine = [v for v in served if _seed_offer_variant_id(v) == offer]
    if not mine:
        return canonical_variant_id(offer) == target
    # EXACTLY ONE entry may be this offer. Two entries sharing its id (both `sku: X`) cannot
    # say which one the offer is, so neither may lend it the attached cart.
    return len(mine) == 1 and _answers(mine[0]) and namers_agree_on_price(served, target)


def _named_seed_variant_pdp_url(
    family_url: str,
    seed_id: str,
    seller_ref: Optional[str],
    variant: Dict[str, Any],
    requested_variant_id: Any,
    handover: Optional[HandoverVariant],
    *,
    listing=None,
) -> str:
    """Keep the selected shade on a reviewed brand-direct referral."""
    native_id = canonical_variant_id(requested_variant_id)
    if (
        not native_id
        or handover is None
        or handover.source != SOURCE_CATALOG_SKU
        or handover.variant_id != native_id
        or stored_entry_claimed_variant_ids(variant) != {native_id}
    ):
        return family_url

    from services.external_seed_review_pilot import LISTINGS, NAMED_REFERRAL_LISTINGS, NAMED_REFERRAL_VARIANTS

    additions = NAMED_REFERRAL_VARIANTS.get(seed_id, {}) if listing is None else {}
    # A private (manifest v2) listing never went through code or draft review, so its "existing" variants
    # are held to the same live GTIN + SKU match as additions.
    private = False
    if listing is None:
        listing = LISTINGS.get(seed_id)
        if listing is None:
            listing = NAMED_REFERRAL_LISTINGS.get(seed_id)
            private = listing is not None
    if (
        listing is None
        or seller_ref != listing.seller_ref
        or family_url != listing.url
    ):
        return family_url
    existing = next((row for row in listing.variants if row[0] == native_id), None)
    if existing is None:
        reviewed_identity = additions.get(native_id)
        if reviewed_identity is None:
            return family_url
        gtin, sku = reviewed_identity
        if validated_source_gtin(variant.get("barcode")) != gtin or variant.get("sku") != sku:
            return family_url
    elif private:
        # Never None == None: an unreadable reviewed GTIN or a missing SKU is a mismatch (the loader also refuses it).
        reviewed_gtin = validated_source_gtin(existing[1])
        if (
            reviewed_gtin is None
            or not existing[3]
            or validated_source_gtin(variant.get("barcode")) != reviewed_gtin
            or variant.get("sku") != existing[3]
        ):
            return family_url
    selected_url = f"{listing.url}?variant={native_id}"
    return selected_url if variant.get("url") == selected_url else family_url


def _cart_pinned_to(cart_url: Any, market: Any) -> bool:
    """Is there a cart, and is it pinned (`country=`) to exactly this market?"""
    if not cart_url or not market:
        return False
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(str(cart_url)).query).get("country") == [str(market).strip().upper()]


def _live_cart_identity(
    claims: Any,
    *,
    redirect_identity: Dict[str, Any],
    destination_url: str,
    handover_variant_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The redirect identity with an ACCEPTED gateway live read's `vid` as the cart variant, for an
    offer whose normal path names none -- or None when it may not have one.

    Only when the normal path names nothing at all (no cart id, and no hand-over id other than
    `vid`), and the read's host `h` is the store the cart would be built on (www-insensitive: a
    variant id belongs to one Shopify store).

    THE READ IS ALSO SHOPIFY EVIDENCE FOR `h`, and for this offer only. The gateway reads nothing
    but a store's Shopify UCP endpoint (/.well-known/ucp -> /api/ucp/mcp, `lookup_catalog` on
    gid://shopify/ProductVariant/<vid>), so a store that answered `vid` IS a Shopify store at `h`.
    Like the snapshot's storefront evidence in `_external_seed_redirect_identity`, it may only
    replace the INTAKE LANE label (None / "external_seed"), never a writer-verified platform; it is
    never persisted, and no other offer sees it. `platform` feeds only the cart-permalink decisions
    (`resolve_cart_permalink`: the purchasability gate, the mint and the published spec). Then
    `resolve_cart_permalink` must actually build a cart on `vid`, so `execution_spec.variant_id`
    stays null exactly when `cart_url` does."""
    if redirect_identity.get("cart_variant_id"):
        return None
    if handover_variant_id and str(handover_variant_id).strip() != claims.vid:
        return None

    _store = offer_live_verification.store_host
    cart_host = _store(redirect_identity.get("shop_domain")) or _store(destination_url)
    if not cart_host or _store(claims.h) != cart_host:
        return None
    platform = redirect_identity.get("platform")
    if platform in (None, "external_seed"):
        platform = "shopify"
    if not resolve_cart_permalink(
        destination_url=destination_url,
        shop_domain=redirect_identity.get("shop_domain"),
        platform=platform,
        cart_variant_id=claims.vid,
    ):
        return None
    return {**redirect_identity, "platform": platform, "cart_variant_id": claims.vid}


def resolve_cart_permalink(
    *,
    destination_url: str,
    shop_domain: Optional[str],
    platform: Optional[str],
    cart_variant_id: Optional[str],
    quantity: int = 1,
) -> Optional[str]:
    """The single decision: can this handoff land in a PRE-FILLED cart, or only on the PDP?

    Extracted so there is exactly ONE implementation. `_make_external_redirect_url` uses it to
    choose the redirect's destination, and `offers.resolve` uses it to tell the agent which of
    the two its `affiliate_url` will do — a fact that was previously computed here, stamped
    into the signed token as `join_mode`, and never returned, so an agent holding the link had
    no way to know whether following it would produce a cart. Two call sites re-deriving that
    from parts is exactly the twin-implementation drift this codebase keeps paying for.

    Returns the cart base URL, or None for an honest referral. Never fabricates: the variant id
    must already be one a caller could justify (see the provenance note in
    _external_seed_redirect_identity), and shopify_cart_base_url refuses anything non-numeric.
    """
    candidate_host = normalize_shop_host(shop_domain) or _seed_domain_from_url(destination_url)
    is_shopify = (
        str(platform or "").strip().lower() == "shopify"
        or candidate_host.endswith(".myshopify.com")
    )
    if not is_shopify:
        return None
    return shopify_cart_base_url(
        shop_domain=shop_domain or destination_url,
        variant_id=cart_variant_id,
        quantity=quantity,
    )


def preflight_coverage_fields(stats: Dict[str, int]) -> Dict[str, Any]:
    """Coverage of the population the gate ACTUALLY applies to, or {} when it applied to none.

    `answered_fraction` divides by `gated`, not by `candidates`. A first version used
    candidates, which counts every seed offer considered — including offers the gate is
    deliberately blind to, and they are the majority. It also put memo hits in the denominator
    and not the numerator, so a request whose six gated handoffs were all answered from one ask
    plus five memo hits reported 0.333. Both errors push the same way: they make a working gate
    look absent.

    Returned as fields rather than logged directly so they ride on the existing
    `offers.resolve.summary` record, which already carries the request's identity and latency. A
    second bare line would have had neither, and nothing to join it to.

    #2151 MOVED THE DENOMINATOR. It was `cart_prefilled`, and that was right while the gate
    keyed on `cart_variant_id`. The gate now keys on the UNION `_handover_id or _cart_vid` —
    wherever we can name the merchant's variant OR would hand the buyer a cart. A UNION and not
    a replacement, because the two are not nested: a cart needs storefront evidence the catalog
    does not carry and the merchant question does not need it, but the attach lane ships carts
    for which no `catalog_skus` row exists. `gated` is that population, and every cart gated
    before this PR is still gated. `cart_prefilled` survives as its own counter — how many
    hand-overs actually got a cart — which is a different question that folding the two together
    would have silently lost.

    (An earlier revision of this paragraph said the gate keys on the resolved hand-over id
    alone. That was true for one commit and round 3 of review called it a safety regression;
    the sentence outlived the fix, which is the stale-doc failure this file has been bitten by
    before. Its test twin in `tests/test_checkout_preflight.py` said the opposite for a while,
    which is how it was found.)

    NOTE ON OBSERVABILITY -- read before trusting these numbers. (1) They are NOT in
    `checkout_preflight_observations`; that table holds one row per ask and none of these
    counters. An earlier docstring claimed otherwise. (2) The record they ride on is a
    `logger.info` on this module's logger. In production (`uvicorn main:app`, no --log-config;
    `setup_structured_logging()` is defined and NEVER called from main -- see
    routes/scheduler_health.py, which exists because of exactly this) the root logger sits at
    WARNING, so this INFO record is NOT EMITTED AT ALL until that changes. That is not
    "best-effort sampling"; the record does not leave the process. (3) Even where it is emitted,
    no formatter in this repo renders `extra`, so the values are also written into the message
    text by the caller. Persisting the counters (a request-coverage row that `shadow_report`
    can join) is the named follow-up; until it lands, the shadow report's would_block_rate has
    no coverage denominator anyone can read in prod.
    """
    covered = stats.get("gated", 0)
    if not covered:
        # Not "nothing happened" — the gate applied to nothing on this request, which is the
        # normal case for a referral-only resolve. Keying this on `candidates` put a coverage
        # line on every such request with a fraction of 0.000.
        return {}
    answered = stats.get("asked", 0) + stats.get("memo_hits", 0)
    return {
        "preflight_mode": checkout_preflight.mode(),
        "preflight_candidates": stats.get("candidates", 0),
        "preflight_gated": covered,
        # RENAMED from `preflight_cart_prefilled`, because its meaning changed. It used to BE
        # the denominator; it is now "how many hand-overs actually got a cart", a number that
        # drops to roughly zero on today's corpus. Keeping the old name would have shown a
        # log-based dashboard a real-looking regression instead of a rename.
        "preflight_carts_built": stats.get("cart_prefilled", 0),
        "preflight_asked": stats.get("asked", 0),
        "preflight_memo_hits": stats.get("memo_hits", 0),
        "preflight_skipped_by_budget": stats.get("skipped_by_budget", 0),
        "preflight_degraded_to_referral": stats.get("degraded_to_referral", 0),
        "preflight_answered_fraction": round(answered / covered, 3),
    }


class _PreflightBudget:
    """Bounds how much of a single resolve the preflight may consume.

    Two limits because they fail differently: a COUNT cap bounds a wide result set even when
    every merchant answers instantly, and a WALL-CLOCK cap bounds a few slow ones. Exhausting
    either stops the gate for the rest of that request.
    """

    def __init__(self) -> None:
        # Started LAZILY, on the first question rather than at construction. The budget is
        # built at the top of the resolve, and 0.7-1.1s of the request's own fetch_all lanes
        # run between there and the first preflight — so a clock started here spent part of
        # itself on work the gate did not do. Worse, it biased the measurement against exactly
        # the population worth measuring: a slow-DB request reached the retry lanes with the
        # budget already gone and the gate silently absent, so the slowest merchants were the
        # least likely to be checked.
        self._started: Optional[float] = None
        self._spent = 0
        try:
            self._max_calls = max(0, int(os.getenv("CHECKOUT_PREFLIGHT_MAX_PER_REQUEST") or 8))
        except (TypeError, ValueError):
            self._max_calls = 8
        try:
            self._budget_s = max(0.0, float(os.getenv("CHECKOUT_PREFLIGHT_REQUEST_BUDGET_SECONDS") or 6.0))
        except (TypeError, ValueError):
            self._budget_s = 6.0

    def available(self) -> bool:
        if self._spent >= self._max_calls:
            return False
        if self._started is None:
            # No question asked yet, so no time has been spent on this gate.
            return True
        return (time.monotonic() - self._started) < self._budget_s

    def spend(self) -> None:
        if self._started is None:
            self._started = time.monotonic()
        self._spent += 1


async def _preflight_allows_external_offer(offer: Dict[str, Any]) -> bool:
    """May this external offer be published as a buyable link?

    Named and extracted so the decision can be TESTED rather than asserted about: the inline
    version could only be pinned by grepping the route's source, which is the text-ratchet
    problem this repo keeps re-learning. It is also the single place the mode is interpreted, so
    the call sites cannot drift apart on what shadow means.

    Fail-open when disabled, fail-open in shadow, and on an unexpected exception the answer
    follows the operator's own instruction: under `enforce` they asked us to refuse what cannot
    be verified, and an exception IS "could not verify". `checkout_preflight.preflight` is total
    — it catches its own failures and returns `unverifiable` — so reaching the handler at all
    means something structural.
    """
    if not checkout_preflight.is_enabled():
        return True
    try:
        verdict = await checkout_preflight.preflight_and_record(offer)
        return verdict.allows_checkout
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[offers.resolve] preflight raised for %s (mode=%s): %s",
            offer.get("offer_id"), checkout_preflight.mode(), repr(exc)[:200],
        )
        return checkout_preflight.mode() != checkout_preflight.MODE_ENFORCE


def _redirect_token_from_url(redirect_url: str) -> str:
    """Read the signed token back out of a link _make_external_redirect_url just built.

    The click lane's rollout bucket is a stable hash of this exact string, so recovering it
    (rather than re-minting or guessing) is what makes the resolve-time eligibility check
    agree with the click. The token is base64url with the padding stripped and a `.`
    separator, so it survives the query string byte-identically — no percent-decoding gap
    between what is written here and what `GET /r` receives.
    """
    try:
        query = urlparse(str(redirect_url or "")).query or ""
    except Exception:
        return ""
    for item in query.split("&"):
        if item.startswith("token="):
            return unquote(item[len("token="):])
    return ""


class _CartPurchasabilityGate:
    """MAY THIS RESOLVE HAND THE BUYER A PREFILLED CART ON THIS MERCHANT? One per request.

    WHY. The Reap rail refuses a merchant with no fresh positive purchasability fact
    (`db.merchant_purchasability`, under MERCHANT_PURCHASABILITY_ENFORCE), but offers.resolve
    kept minting `cart_permalink` `/r` links for the same merchant — and the warm-handoff lane
    skips the gateway's gate for a cart join (`is_already_cart_join`), so the buyer landed
    straight in the prefilled cart of a store we had measured as unable to take their card.
    Measured 2026-09-27 on prod: 432 active-seed offers mint a cart, 358 of them (47 of 53
    hosts) with no positive fact in any market. The gateway's own gate (PIVOTA-Agent #2308)
    strips these only when armed and only on get_offers/annotate; this is the door that mints.

    EVERY CART MINT IN THIS MODULE ASKS IT — offers.resolve and the four product-card lanes:
    `mint_external_seed_links` (on `body.market`), the find_products_multi seed lane and
    `_build_prefetched_external_seed_wrappers` (one shared gate on `_request_market_for_multi`),
    and `_attach_connected_product_redirects` (its `request_market`). Each builds it on the
    REQUEST's market, the carrier its `request_market_observed` reads; never a row's market
    and never an `or "US"` default. `tests/test_purchase_gate_market_not_defaulted.py`
    resolves every construction site's argument and pins it.

    THE HUMAN CART'S QUESTION, NOT THE REAP RAIL'S (the owner, 2026-10-09). This gate hands a
    prefilled cart to a HUMAN, who pays however the checkout lets them; the Reap rail pays by
    card with nobody present. The two read the same fact through two readers that part on
    NO_CARD_PAYMENT — see "TWO QUESTIONS, TWO READERS" in `db/merchant_purchasability.py`:
      * dial OFF -> every cart is allowed. The ops route says `enforced: false` and its
        consumers keep their previous behaviour; so does this. Nothing is asked, nothing changes.
      * dial ON, no usable request market -> declined, WITHOUT a database read. The route's
        `reason: market_unknown`. The market is never defaulted: the `used_market` a seed row
        is served under is its LISTING market, and an `or "US"` placeholder would gate a non-US
        buyer against the US fact.
      * dial ON, market known -> `human_handoff_allowed`: a fresh fact from the buyer vantage
        whose verdict a human can check out under (ELIGIBLE, NO_CARD_PAYMENT, PRICE_DRIFT).
        Declined when nobody can buy — LOGIN_REQUIRED, PASSWORD_PAGE, NOT_ACCEPTING_ORDERS,
        VARIANT_GONE — or when there is no fact, a stale one, or an unverifiable one. It fails
        CLOSED on a database error, and so does this. The ops route publishes the same answer as
        `human_handoff_tier`, beside the rail's `tier`, so the gateway's gate can read it too.
    A NO_CARD_PAYMENT merchant therefore KEEPS its cart here while the Reap rail refuses it:
    measured 2026-10-09, 643 of 839 negative cart seeds were NO_CARD_PAYMENT, most of them
    checkouts that take cards through an offsite provider — a decline here would have turned
    all of them into referrals for a human who could have paid.
    A decline FAILS OPEN FOR LINKS-OUT: it removes the cart, never the offer. The buyer still
    gets the attributed PDP through the same `/r` hop — the route's "leaves browse and
    links-out untouched".

    KEYED ON THE CART'S HOST — the host `resolve_cart_permalink` would build the cart on, which
    is the host the buyer would land on and the one the gateway reads first
    (`execution_spec.cart_url`). Asked only where a cart would exist, and once per host per
    request, so a referral-only resolve (the majority) never touches the fact table.
    """

    def __init__(self, request_market: Any) -> None:
        # Read ONCE, so one request cannot straddle a dial flip and serve two answers.
        self.enforced = merchant_purchasability.is_enforcement_enabled()
        self.market = merchant_purchasability.normalize_market(request_market)
        self._memo: Dict[str, bool] = {}
        self.stats: Dict[str, int] = {"asked": 0, "declined": 0}

    async def allows_cart(self, cart_base_url: str) -> bool:
        if not self.enforced:
            return True
        allowed = False
        if self.market is not None:
            host = merchant_purchasability.normalize_domain(cart_base_url)
            if host not in self._memo:
                self.stats["asked"] += 1
                self._memo[host] = await merchant_purchasability.human_handoff_allowed(
                    host, self.market
                )
            allowed = self._memo[host]
        if not allowed:
            self.stats["declined"] += 1
        return allowed

    async def warm_fact(self, destination_url: str, *, signed_market: Any) -> Optional[str]:
        """`human_handoff` when a COLD link's DESTINATION host holds a fresh human-handoff fact.

        Asked only with the warm lane and OUTBOUND_WARM_HANDOFF_FACT_ELIGIBLE on and the dial on,
        and only for a token that will carry no cart (the caller's job).

        KEYED ON THE DESTINATION HOST, the host the click lane builds its cart on
        (`resolve_warm_handoff` sends `brand_domain = host(dest)`), and nothing else. The seed's
        `domain` column can name a different store (writers diverge), and a fact about that one
        must never authorize a cart on this one. Where the sweep recorded its fact under a
        different host, this asks a host with no fact and stamps nothing: fail closed.
        NO PLATFORM CHECK: a positive fact is itself the proof (the sweep only records one after
        rendering that host's Shopify checkout).

        ONLY WHEN THE TOKEN WILL CARRY THE MARKET THIS ASKS. The gate asks the REQUEST's market;
        the token is signed with `signed_market` (the seed row's listing market), and the click
        re-check asks the token's. Some seed queries serve a row listed in another market (a
        CA-listed USD row on a US request) or in `'*'`; stamping those would let the click
        re-check a different market's fact than the one the mint read. So a `signed_market`
        that does not normalize to this request market stamps nothing and reads nothing.

        Shares the per-request memo with `allows_cart` (same reader, same normalization) and
        does not touch `stats`. Fails closed exactly as `human_handoff_allowed` does. The click
        lane re-asks the same question at click time, so a fact that lapses inside the token's
        life only narrows.
        """
        if not getattr(settings, "outbound_warm_handoff_enabled", False):
            return None
        if not getattr(settings, "outbound_warm_handoff_fact_eligible", False):
            return None
        if not self.enforced or self.market is None:
            return None
        if merchant_purchasability.normalize_market(signed_market) != self.market:
            return None
        host = merchant_purchasability.normalize_domain(destination_url)
        if not host:
            return None
        if host not in self._memo:
            self._memo[host] = await merchant_purchasability.human_handoff_allowed(host, self.market)
        return WARM_FACT_HUMAN_HANDOFF if self._memo[host] else None

    async def decline_tier(
        self,
        *,
        destination_url: str,
        shop_domain: Optional[str],
        platform: Optional[str],
        cart_variant_id: Optional[str],
    ) -> Optional[str]:
        """`browse_only` when the cart these mint inputs WOULD build is declined, else None.

        Asked on the cart the mint would build — the same `resolve_cart_permalink` that
        `compose_attributed_destinations` calls, on the same inputs — so an input that would mint
        a referral anyway never asks, and a declined one is keyed on the host the buyer would
        have landed on. Dial off answers None without building anything.
        """
        if not self.enforced:
            return None
        would_be_cart = resolve_cart_permalink(
            destination_url=destination_url,
            shop_domain=shop_domain,
            platform=platform,
            cart_variant_id=cart_variant_id,
        )
        if not would_be_cart or await self.allows_cart(would_be_cart):
            return None
        return PURCHASABILITY_BROWSE_ONLY

    async def gate_identity(
        self, redirect_identity: Dict[str, Any], *, destination_url: str
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """The identity a seed mint must use, and the tier it must sign.

        ON A DECLINE the returned identity has `cart_variant_id` None — a COPY, the caller's dict
        is untouched — and every consumer downstream reads that one value: the mint builds the
        PDP referral, and a recompose (`_seed_attribution_from_redirect`, which refuses unless
        its primary equals the signed dest) builds the same PDP. Handing the mint the nulled id
        and the recompose the original would make the recompose disagree and publish nothing.
        The tier goes into the token ctx so the warm lane cannot rebuild the cart at click time.
        """
        tier = await self.decline_tier(
            destination_url=destination_url,
            shop_domain=redirect_identity.get("shop_domain"),
            platform=redirect_identity.get("platform"),
            cart_variant_id=redirect_identity.get("cart_variant_id"),
        )
        if tier is None:
            return redirect_identity, None
        return {**redirect_identity, "cart_variant_id": None}, tier


def _warm_fact_skip_reason(
    *,
    has_cart: bool,
    named_without_cart: bool,
    purchasability_tier: Optional[str],
    stock_declined: bool,
    live_verification_required: bool,
    preflight_refused: bool,
    in_stock: Optional[bool],
    dest: str,
) -> Optional[str]:
    """Why a seed link must NOT be asked for a `warm_fact` stamp, or None when it may be.

    Each arm is a case where the stamp could only hand the click lane a cart something else
    refused, or where the lane would never act on it, so asking would waste a read:
      * `cart` — the link already IS the cart;
      * `named_variant` — a named variant without its cart (the rebuild carries no variant);
      * `purchasability_declined`, `stock_declined`, `live_verification` — the mint withheld
        the cart and signed why; the knockout fires anyway;
      * `preflight_refused` — an enforced preflight withdrew the cart and signs nothing, so the
        knockout could not see it;
      * `out_of_stock` — this answer publishes `in_stock: false`; a cold offer carries no
        `stock_declined` stamp (that needs a cart id), so the knockout could not see it either;
      * `affiliate` — affiliate destinations are never warm-handed.
    """
    if has_cart:
        return "cart"
    if named_without_cart:
        return "named_variant"
    if purchasability_tier:
        return "purchasability_declined"
    if stock_declined:
        return "stock_declined"
    if live_verification_required:
        return "live_verification"
    if preflight_refused:
        return "preflight_refused"
    if in_stock is False:
        return "out_of_stock"
    if is_affiliate_destination(dest):
        return "affiliate"
    return None


def _cart_prefilled_claim(
    *,
    cart_url: Optional[str],
    destination_url: str,
    redirect_url: str,
    # Set when the purchasability fact declined this offer's cart. The mint signed the same
    # value into the token, and the warm lane knocks such a token out, so `False` becomes
    # provable where it would otherwise be `None`. Defaulted because omitting it errs SAFE:
    # the claim stays `None` ("unknown"), never a wrong `False`.
    purchasability_tier: Optional[str] = None,
    # Set when the offer's own stock claim withheld the cart. Signed into the token the same
    # way, and knocked out by the warm lane the same way; defaulted for the same reason.
    stock_declined: bool = False,
    # Set when the offer is returned flagged `requires_live_verification`. Signed and knocked out
    # the same way; defaulted for the same reason.
    live_verification_required: bool = False,
    # Set when a named variant's cart was withheld as another variant's. Same road again.
    variant_declined: bool = False,
    # The `warm_fact` the mint signed into this token, if any. It can only ADD warm eligibility,
    # so omitting it errs toward a `False` the lane could contradict: callers that sign it MUST
    # pass it. (The only signer, offers.resolve's seed mint, does.)
    warm_fact: Optional[str] = None,
) -> Optional[bool]:
    """TRI-STATE: True = prefilled cart, False = bare PDP, None = we cannot promise either.

    `cart_url` is the decision already made by `compose_attributed_destinations` — NOT
    recomputed here. A third derivation of "is there a cart" could disagree with both the
    published `execution_spec.cart_url` and the link `affiliate_url` resolves to.

    `None` exists because a `False` is not merely the absence of a cart — it is a POSITIVE
    claim to a buyer, relayed as "this link lands on a product page, you pick the variant
    yourself", and the warm-handoff click lane (routes/outbound_links.py,
    services/outbound_warm_handoff.py) can land that same buyer in a prefilled cart
    afterwards. The answer has already been sent by then, so it cannot be corrected.
    PIVOTA-Agent #2082 made the gateway field a tri-state for exactly this reason: only an
    explicit backend `False` licenses saying it.

    The exposure is ONE-SIDED, which is why only the `False` leg is guarded: the warm lane can
    only ever BUILD a cart, so it can turn a `False` into a lie but never a `True`. That
    guarantee IS now enforced in this repo (it previously was not, and this paragraph used to
    say so): `evaluate_warm_eligibility` knocks out a dest that is already a cart — on the
    signed `join_mode` OR the dest path shape — and `_validate_continue_url` requires the 302
    target to be a cart/checkout, not merely the right host. See Constraint 5 in the runbook.
    The gateway also derives continue_url from a UCP create_cart and returns nothing else, but
    a change on that side can no longer falsify a `True` here silently.

    Why not predict `True` instead? Because the upgrade depends on a live gateway call at
    click time that can miss (timeout, non-200, off-brand continue_url) and on a user-agent we
    do not have. "Prefilled cart" would be just as unprovable a claim as "bare PDP". The only
    honest answer for a warm-eligible cold offer is "unknown".

    `False` still survives wherever it is provable — flag off, internal key unset, unparseable
    destination host, affiliate destination (never warm-handed), host not allowlisted, or
    token outside the rollout bucket — so this does not blanket the field with nulls; it
    removes it exactly where it would be wrong.

    READ ONCE, USED TWICE. The caller stores this as `prefilled_claim` and derives BOTH
    `cart_prefilled` and `execution_spec.rail` from it — `rail` is `"referral"` on exactly this
    cold population and carries the same falsifiability, so it is null whenever this is. Do not
    recompute either of them separately: one offer must not carry two different answers to the
    same question in one payload.

    (An earlier version of this note said `rail` was deliberately left alone because its
    two-value vocabulary was one the gateway CONSUMED, making a third state a contract change.
    That was wrong on the facts — `PIVOTA-Agent src/agentSignals/offerToSignal.js` passes `rail`
    through as an opaque label, never checks it against a known set, and has a standing test
    that an unknown rail is relayed rather than nulled. Verify a consumer before deciding a
    field cannot change.)
    """
    if cart_url:
        return True

    # The token's `dest` for this (cold) branch is the same destination_url with UTM and the
    # referral click param appended — query-only edits — so its HOST, the only part warm
    # eligibility reads, is the host of the value passed here.
    redirect_token = _redirect_token_from_url(redirect_url)
    if settings.outbound_warm_handoff_enabled and not redirect_token:
        # Unreachable while _make_external_redirect_url returns `{base}/r?token={token}`, and
        # deliberately not an exception: the pct-rollout branch of eligibility is keyed on the
        # token, so without it `False` is no longer PROVABLE. Say unknown rather than guess —
        # a wrong `False` is the defect this whole function exists to prevent.
        return None
    if could_upgrade_at_click_time(
        dest=destination_url,
        token=redirect_token,
        # EXACT, not conservative: this line is unreachable unless `if cart_url` above fell
        # through, and the mint stamps `join_mode` from that same `cart_url` decision — so the
        # token for this branch provably carries `referral_only`, and the already-a-cart
        # knockout provably cannot fire on it. The purchasability tier is the value the caller
        # also handed the mint, so it is in that token's ctx too.
        ctx={
            "join_mode": "referral_only",
            **({PURCHASABILITY_TIER_KEY: purchasability_tier} if purchasability_tier else {}),
            **({STOCK_DECLINE_KEY: STOCK_OUT_OF_STOCK} if stock_declined else {}),
            **({LIVE_VERIFICATION_KEY: LIVE_VERIFICATION_REQUIRED} if live_verification_required else {}),
            **({VARIANT_DECLINE_KEY: VARIANT_NOT_NAMED} if variant_declined else {}),
            **({WARM_FACT_KEY: warm_fact} if warm_fact else {}),
        },
        settings=settings,
    ):
        return None
    return False


def _redirect_token_expiry(redirect_url: Optional[str]) -> Optional[str]:
    """The `/r` token's own expiry, as UTC ISO-8601, or None.

    Read back OFF THE TOKEN rather than recomputed from the TTL constant: an agent caching a
    spec needs to know when `affiliate_url` stops resolving, and a second copy of the TTL would
    be free to drift from the one that actually signed it.

    Returns None for anything unparseable — including a stubbed redirect URL in a test, which
    must degrade to "no expiry claimed" rather than inventing one.
    """
    try:
        token = _redirect_token_from_url(str(redirect_url or ""))
        if not token:
            return None
        payload, _is_expired = parse_redirect_token_verified(token)
        exp = int(payload.get("exp") or 0)
        if exp <= 0:
            return None
        return datetime.fromtimestamp(exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return None


# Token payload key for the country a minted cart was pinned to (see `_make_external_redirect_url`).
TOKEN_CART_COUNTRY_KEY = "cart_country"


def _cart_country_pin(market: Any, observed: Any) -> Optional[str]:
    """The ISO-2 country a cart link is pinned to: the BUYER's market as the request declared it,
    only when it was declared (`observed`; a defaulted "US" is not a buyer's market) and the
    market registry lists it. Otherwise None, and the link is exactly what it was.

    Never the row's listing market: an SG buyer on a US-listed card pinned to `country=US` would
    be forced into a US checkout (review of #2622). Callers pass the request's market."""
    if observed is not True:
        return None
    entry = market_registry.market_or_none(market)
    code = market_registry.normalize_market(market)
    if not entry or not re.fullmatch(r"[A-Z]{2}", code):
        return None
    return code


def compose_attributed_destinations(
    *,
    destination_url: str,
    utm_template: Optional[str],
    market: str,
    tool: str,
    shop_domain: Optional[str],
    platform: Optional[str],
    cart_variant_id: Optional[str],
    click_id: str,
    recovery_key: Optional[str] = None,
    quantity: int = 1,
    pin_country: Optional[str] = None,
) -> Dict[str, Any]:
    """Compose every attributed URL for one external offer, ONCE.

    EXECUTION SPEC v0 / T2-12. Two consumers need the same answer and must never disagree:
    `_make_external_redirect_url` picks the destination it signs into the `/r` token, and
    `offers.resolve` publishes `cart_url` / `pdp_url` so the agent's OWN lane carries
    attribution instead of only the `/r` hop. Deriving those separately is the twin-
    implementation drift this codebase keeps paying for — see the note on resolve_cart_permalink.

    `click_id` is REQUIRED and caller-minted on purpose. The join key has to be identical on
    the surface_click_events row, the merchant's order, and the URLs we hand the agent; a
    default here would mint a second id and silently split the join.

    `recovery_key` is OPTIONAL and caller-resolved, for the same reason. It says which
    recovery action this destination belongs to, so an order can be attributed to the fix
    that produced it rather than only to a click. Resolving it needs a DB read
    (db.merchant_tasks.active_recovery_key_for_destination), and this function is a pure
    composer two consumers must agree on — putting a query inside it would make it async
    and give the two callers a way to disagree, which is the drift this function exists to
    prevent. Absent is fine: an order stays attributable through
    click_id -> commerce_interactions row -> recovery_key.

    Returns `primary` (what the redirect signs), `cart_url` (None for an honest referral),
    `pdp_url` (always the product page, attributed), and `join_mode`.
    """
    cart_base = resolve_cart_permalink(
        destination_url=destination_url,
        shop_domain=shop_domain,
        platform=platform,
        cart_variant_id=cart_variant_id,
        quantity=quantity,
    )
    join_mode = "cart_permalink" if cart_base else "referral_only"
    utm_ctx = {"market": market, "tool": tool}
    template = utm_template or DEFAULT_UTM_TEMPLATE

    # The PDP is always composed, including when a cart exists: an agent may legitimately show
    # the product page while still handing off to the cart, and it must not have to strip cart
    # syntax to get there. It carries the plain query param, never the cart-attribute form —
    # `attributes[...]` is only meaningful on /cart/.
    pdp_utm = apply_utm(destination_url, template, utm_ctx)
    cart_utm = apply_utm(cart_base, template, utm_ctx) if cart_base else None

    pdp_url = append_referral_click_param(pdp_utm, click_id, recovery_key)
    cart_url = (
        append_shopify_cart_click_attribute(cart_utm, click_id, recovery_key)
        if cart_utm
        else None
    )
    # THE BUYER'S MARKET ON THE CART (`_cart_country_pin`). Without it a cart permalink opens in
    # whatever market the store picks for the visitor, so a US buyer could land in a GBP or JPY
    # checkout. `country=<CC>` pins the checkout's market (verified live 2026-09-18, judydoll:
    # build_shopify_cart_permalink). The PDP is not pinned: it is a page, not a checkout.
    if cart_url and pin_country:
        cart_url = append_shopify_cart_country(cart_url, pin_country)
    return {
        "primary": cart_url or pdp_url,
        "cart_url": cart_url,
        "pdp_url": pdp_url,
        # The same destination BEFORE the join key is appended. The allowlist reader is checked
        # against this: the cart-attribute form carries literal `[` / `]`, and the click param
        # is ours, so neither belongs in a domain decision. Keeping both forms here is what lets
        # the allowlist keep seeing exactly what it saw before this function existed.
        "primary_unkeyed": cart_utm or pdp_utm,
        "join_mode": join_mode,
    }


async def _make_external_redirect_url(
    *,
    market: str,
    # DID THE CALLER OBSERVE THIS MARKET, or is `market` the "US" DEFAULT? Every call site
    # below serves `<something> or "US"`, and once the token's market is forwarded to the
    # gateway's merchant-purchasability gate the two stop being interchangeable: a defaulted
    # "US" would gate a non-US buyer against the US fact. See the MARKET PROVENANCE note in
    # `services/outbound_links_service`.
    #
    # NO DEFAULT, deliberately, for the same reason `cart_variant_id` has none: a defaulted
    # one makes OMISSION silent, so a new call site (or a deleted line) would quietly start
    # stamping tokens as unobserved — or, worse under the opposite default, as observed —
    # with nothing failing. Required turns that into a TypeError the suite catches.
    market_observed: bool,
    tool: str,
    destination_url: str,
    utm_template: Optional[str],
    ctx: Dict[str, Any],
    allowed_domains: Optional[List[str]] = None,
    merchant_id: Optional[str] = None,
    product_id: Optional[str] = None,
    variant_id: Optional[str] = None,
    # CART-ONLY channel for a backfill-recovered numeric Shopify variant id. Read by the
    # permalink construction below and by NOTHING else — in particular it is never stamped
    # into the token ctx, because commerce_attribution_service cross-fills product<->variant
    # ids both ways and a numeric variant id must not leak up a grain into
    # canonical_product_id (round-4 review of #1813).
    # THE ONLY INPUT TO THE CART PERMALINK, and REQUIRED — no default, deliberately.
    #
    # Must be a value the CALLER can justify as a Shopify-issued variant id. There is no
    # fallback to `variant_id`, which is an attribution value and routinely a SKU or a
    # synthetic "{epid}-default"; treating one as a variant id built carts for products
    # Shopify never had under that id.
    #
    # No default, because a defaulted one makes OMISSION silent: a new caller (or a deleted
    # line) would simply stop producing permalinks with nothing failing. Requiring it turns
    # that into a TypeError the suite catches, and forces every call site to say either "here
    # is an id I can justify" or an explicit None — which correctly degrades to referral_only.
    cart_variant_id: Optional[str],
    shop_domain: Optional[str] = None,
    platform: Optional[str] = None,
    quantity: int = 1,
    click_id: Optional[str] = None,
    seller_ref: Optional[str] = None,
    seed_kind: Optional[str] = None,
    # ADR-025 D1: when given, the click this link carries is appended here, built from the SAME
    # ctx, destination and ids signed into the token, so the row recorded at issue time and the
    # one `/r` fills can never describe different clicks. The caller writes the batch.
    issued_clicks: Optional[List[IssuedClick]] = None,
    # The BUYER's declared market, to pin a cart permalink's checkout to (`_cart_country_pin`).
    # Explicit and opt-in: `market` here is the market the link is SERVED under, which on some
    # lanes is the row's listing market, not the buyer's. None (every caller but offers.resolve
    # today) leaves the link exactly as before. A pin is signed into the token as `cart_country`
    # so a re-derive from the token applies the same one.
    cart_country: Optional[str] = None,
    # ADR-027: the offer a checkout-verified deal may ride on. None (every caller but the connected
    # catalog cards today) changes nothing. With it, the deal is resolved against the link THIS mint
    # composes; a decision pins the cart to its market, signs its reference (never the code) into
    # the token and records the code on the issued click. No decision = the link exactly as before.
    deal_offer: Optional[DealOffer] = None,
    # ADR-033 P4: the seller's own fields for the token ctx (exclusion_check.seed_token_ctx: registrable domain and
    # brand), where the caller has the seed. None: the domain is read from `destination_url`, with no brand.
    seller_ctx: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    if not destination_url.startswith(("http://", "https://")):
        return None

    # T2-1: mint a stable click id at redirect-build time so the *same* id lands on both the
    # surface_click_events row (via the signed token ctx) and the merchant order (via the
    # destination). Reusing a caller-supplied id keeps redirect caches idempotent.
    stable_click_id = str(click_id or "").strip() or new_click_id()

    requested_pin = _cart_country_pin(cart_country, market_observed)
    deal_decision = await _resolve_mint_deal(
        deal_offer,
        requested_pin=requested_pin,
        platform=platform,
        cart_variant_id=cart_variant_id,
        quantity=quantity,
    )
    # A decision exists only for the buyer's declared market, which equals any pin already asked for.
    pin_country = requested_pin or (deal_decision.market if deal_decision else None)

    # Join strategy:
    #   cart_permalink -> Shopify store + numeric variant id known: the id rides in
    #     attributes[pivota_click_id], which Shopify persists into the order's note_attributes
    #     (order-side join, closable by T2-2) with zero merchant setup.
    #   referral_only  -> otherwise: keep the product URL and append the id as a plain query
    #     param for click-side attribution only. Honest degradation (no order-side join).
    # ONE composition, shared with offers.resolve (see compose_attributed_destinations), so the
    # URL we sign and the URLs we publish to the agent cannot describe different destinations.
    composed = compose_attributed_destinations(
        destination_url=destination_url,
        utm_template=utm_template,
        market=market,
        tool=tool,
        shop_domain=shop_domain,
        platform=platform,
        cart_variant_id=cart_variant_id,
        click_id=stable_click_id,
        quantity=quantity,
        pin_country=pin_country,
    )
    join_mode = composed["join_mode"]
    applied_cart_country = pin_country if composed["cart_url"] else None
    dest = composed["primary"]
    # The deal rides only the link it was decided for: the verified variant's one-unit cart, pinned
    # to the verification market. Anything else (no cart could be built) drops it.
    if deal_decision is not None and not cart_dest_matches(
        dest, variant_id=deal_decision.variant_id, market=deal_decision.market
    ):
        deal_decision = None

    runtime_allowed_domains = allowed_domains
    if runtime_allowed_domains is None:
        runtime_allowed_domains = await get_allowed_domains_for_market(market=market)
    # Checked on the destination WITHOUT the join key appended — byte-identical to the
    # pre-refactor `dest_with_utm`. The cart-attribute form carries literal brackets, and the
    # click param is ours; neither belongs in a domain decision.
    if not is_destination_domain_allowed(
        destination_url=composed["primary_unkeyed"],
        allowed_domains=runtime_allowed_domains,
    ):
        return None

    # Enrich the token ctx with the exact keys materialize_attribution_context reads so
    # record_surface_event stamps the stable click id + merchant + product onto
    # surface_click_events instead of minting a fresh throwaway id with NULL merchant/product.
    enriched_ctx: Dict[str, Any] = dict(ctx or {})
    enriched_ctx[PVT_CLICK_ID] = stable_click_id
    enriched_ctx.setdefault(PVT_SURFACE, normalize_surface(tool))
    enriched_ctx.setdefault("tool", tool)
    enriched_ctx["join_mode"] = join_mode
    if merchant_id:
        enriched_ctx["merchant_id"] = merchant_id
    if product_id:
        enriched_ctx[PVT_PRODUCT_ID] = product_id
    if variant_id:
        enriched_ctx[PVT_VARIANT_ID] = variant_id
    # ADR-009 D3: thread the seed's seller-of-record into the signed token ctx.
    # record_surface_event persists the whole ctx into surface_click_events.context
    # (JSONB), so T2-2 closure reads seller_ref/seed_kind from there — see the
    # "column vs context" note in services/commerce_attribution_service.
    # close_external_order_conversion. Only stamp when present: a NULL (legacy)
    # seed threads through as absent, and closure stamps seller_ref_missing.
    if seller_ref:
        enriched_ctx["seller_ref"] = seller_ref
    if seed_kind:
        enriched_ctx["seed_kind"] = seed_kind
    # ADR-033 P4: the seller's registrable domain and brand, so `/r` can re-check a person's exclusion even when the
    # destination is an affiliate tracking host.
    for _sx_key, _sx_value in {
        **_seller_exclusion.token_seller_ctx(destination_url=destination_url), **(seller_ctx or {}),
    }.items():
        enriched_ctx.setdefault(_sx_key, _sx_value)

    token = make_redirect_token(
        {
            "market": market,
            "tool": tool,
            # Absent rather than `false` for an unobserved market, so the token is
            # byte-identical to a pre-provenance mint on that (majority) path.
            **({TOKEN_MARKET_OBSERVED_KEY: True} if market_observed is True else {}),
            # Only when a cart was pinned, so every other token is byte-identical to before.
            **({TOKEN_CART_COUNTRY_KEY: applied_cart_country} if applied_cart_country else {}),
            # The deal's REFERENCE, re-checked by `/r`; never the code (tokens are not encrypted).
            **({TOKEN_DEAL_REF_KEY: deal_decision.reference()} if deal_decision else {}),
            "dest": dest,
            "ctx": enriched_ctx,
        }
    )
    base = resolve_public_api_base_url()
    link = f"{base}/r?token={token}"
    if issued_clicks is not None:
        issued_clicks.append(IssuedClick(
            click_id=stable_click_id,
            surface=str(enriched_ctx.get(PVT_SURFACE) or ""),
            merchant_id=merchant_id,
            canonical_product_id=product_id,
            canonical_variant_id=variant_id,
            destination_url=dest,
            dest_domain=url_domain(dest) or None,
            context=dict(enriched_ctx),
            link=link,
            discount_code=deal_decision.code if deal_decision else None,
        ))
    return link


async def _resolve_mint_deal(
    deal_offer: Optional[DealOffer],
    *,
    requested_pin: Optional[str],
    platform: Optional[str],
    cart_variant_id: Optional[str],
    quantity: int,
) -> Optional[DealDecision]:
    """The deal a mint may attach (ADR-027 D7), or None. Resolved against the buyer's DECLARED
    market (`_cart_country_pin`); a mint that already pins another market gets none. Never raises:
    a failure here is a link without a deal, never a missing link."""
    if deal_offer is None:
        return None
    try:
        deal_pin = _cart_country_pin(deal_offer.buyer_market, market_is_observed(deal_offer.buyer_market))
        if deal_pin is None or (requested_pin is not None and requested_pin != deal_pin):
            return None
        decision, _reason = await resolve_deal_decision(
            DealContext(
                seller_id=deal_offer.seller_id,
                variant_id=cart_variant_id,
                platform=platform,
                quantity=quantity,
                pin_country=deal_pin,
                observed_unit_price=deal_offer.observed_unit_price,
                observed_currency=deal_offer.observed_currency,
            )
        )
        return decision
    except Exception as exc:  # noqa: BLE001
        logger.warning("deal lane: mint-time decision failed, no deal attached: %s", type(exc).__name__)
        return None


def _seed_attribution_from_redirect(
    redirect_url: Optional[str],
    *,
    destination_url: str,
    utm_template: Optional[str],
    market: str,
    tool: str,
    shop_domain: Optional[str],
    platform: Optional[str],
    cart_variant_id: Optional[str],
    quantity: int = 1,
) -> Optional[Dict[str, Any]]:
    """The attributed merchant URLs for a product card, derived FROM the `/r` link it carries.

    WHY THIS EXISTS. Every external-seed card already carried `external_redirect_url` (the signed
    `/r` hop, which stamps our click id onto the destination at click time) — but the card's own
    merchant URL was the RAW seed URL. An agent that drives a checkout from that URL (the MCP lane
    hands it out; an agent platform that will not follow an opaque redirect uses it) generated
    revenue we could not see. offers.resolve fixed this for offers (T2-12, `execution_spec`); this
    is the same fix for product cards.

    THE CLICK ID IS READ BACK OUT OF THE TOKEN, NOT MINTED HERE. The one property the join needs
    is that the id on the URL we publish is the SAME id the `/r` hop will log and stamp. Reading it
    from the signed token makes that true by construction: there is no second id to drift, no
    cache to thread it through, and a token we did not sign (a fake in tests, a foreign link) has
    no id to give — so the card simply carries no attribution instead of a wrong one.

    THE PUBLISHED URL MUST DESCRIBE THE SIGNED DESTINATION. The token's `dest` is what the redirect
    resolves to; we recompose from the same inputs and REFUSE (None) if the two disagree. A caller
    that composes with different inputs than the mint used would otherwise publish a URL the
    redirect never goes to, with our click id on it.

    F1 (same guard as offers.resolve): the allowlist ran on the primary destination — the CART
    when one exists, built on `shop_domain`. `pdp_url` comes from `destination_url`, which can be
    a different host nothing vetted. Publish the PDP only when it is on the host the allowlist saw.
    """
    ref = str(redirect_url or "").strip()
    if not ref:
        return None
    try:
        token = parse_qs(urlparse(ref).query).get("token", [""])[0]
        payload, _expired = parse_redirect_token_verified(token)
    except Exception:
        return None
    ctx = payload.get("ctx") if isinstance(payload.get("ctx"), dict) else {}
    click_id = str(ctx.get(PVT_CLICK_ID) or "").strip()
    signed_dest = str(payload.get("dest") or "").strip()
    if not click_id or not signed_dest:
        return None
    composed = compose_attributed_destinations(
        destination_url=destination_url,
        utm_template=utm_template,
        market=market,
        tool=tool,
        shop_domain=shop_domain,
        platform=platform,
        cart_variant_id=cart_variant_id,
        click_id=click_id,
        quantity=quantity,
        # The pin the mint applied, as the token itself records it.
        pin_country=_cart_country_pin(payload.get(TOKEN_CART_COUNTRY_KEY), True),
    )
    if composed["primary"] != signed_dest:
        return None
    pdp_url = (
        composed["pdp_url"]
        if _seed_domain_from_url(composed["pdp_url"]) == _seed_domain_from_url(composed["primary_unkeyed"])
        else None
    )
    return {
        "destination_url": pdp_url,
        "cart_url": composed["cart_url"],
        "tracking": {
            "click_id": click_id,
            "param": SHOPIFY_CART_CLICK_ATTRIBUTE if composed["cart_url"] else REFERRAL_CLICK_PARAM,
            "join_mode": composed["join_mode"],
        },
    }


def _apply_seed_attribution(product: Dict[str, Any], attribution: Optional[Dict[str, Any]]) -> None:
    """Stamp the attributed URLs onto a card, in place. Additive: a card with no attribution keeps
    exactly the shape it had, so no consumer sees a key it did not see before this existed."""
    if not attribution:
        return
    if attribution.get("destination_url"):
        product["destination_url"] = attribution["destination_url"]
    if attribution.get("cart_url"):
        product["cart_url"] = attribution["cart_url"]
    product["tracking"] = dict(attribution["tracking"])


def _external_seed_to_shop_product(
    *,
    row: Dict[str, Any],
    seed_data: Dict[str, Any],
    redirect_url: Optional[str],
    attribution: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    title = row.get("title") or seed_data.get("title") or row.get("canonical_url") or row.get("destination_url")
    image_url = row.get("image_url") or seed_data.get("image_url")
    price_amount = row.get("price_amount") if row.get("price_amount") is not None else seed_data.get("price_amount")
    # NO `or "USD"`. A seed with no recorded currency now carries None, not a
    # fabricated one. The chain ending in a constant emitted a value no source
    # asserted AND made it impossible for anything downstream to ask "what
    # currency is this actually?" — the field was always populated. #1634.
    #
    # Measured on prod 2026-07-30 before removing it: 159 of 11,381 active seeds
    # have no currency, and ZERO of those carry a price. So this is latent, not
    # a live wrong-price bug — which is also why it was safe to remove. A
    # currency-less row must not become quotable; see _budget_allows_price and
    # the quotable gate in the ACP feed.
    price_currency = _observed_currency(
        row.get("price_currency"), seed_data.get("price_currency")
    )
    availability = row.get("availability") or seed_data.get("availability") or "unknown"
    variants = _normalize_seed_variants(seed_data)
    merchant_name = _external_seed_display_name(row, seed_data)
    external_product_id = seed_data.get("external_product_id") or _stable_external_product_id(
        row.get("canonical_url") or row.get("destination_url")
    )
    ingredient_ids = _normalize_external_seed_structured_ingredient_ids(row, seed_data)
    product_type = _normalize_external_seed_product_type(row, seed_data)

    in_stock: Optional[bool] = True
    if isinstance(availability, str):
        in_stock = availability.lower() not in {"out_of_stock", "outofstock", "sold_out"}
    if _unknown_stock_stays_unknown():
        in_stock = _stated_in_stock(availability)

    # Structured brand so agents can cite "<brand>'s <product>" without parsing the
    # title. External seeds carry brand/vendor in seed_data; fall back to the
    # merchant display name with a trailing " Official Site/Store" suffix stripped.
    # (The connected-merchant projection _standard_to_shop_product does the same;
    # this covers the external-seed lane, which is the bulk of catalog results.)
    seed_brand = str(seed_data.get("brand") or seed_data.get("vendor") or "").strip()
    if not seed_brand:
        seed_brand = _clean_brand_from_merchant_name(merchant_name) or ""

    filter_product = _build_external_seed_filter_product(
        row=row,
        seed_data=seed_data,
        external_product={
            "id": external_product_id,
            "product_id": external_product_id,
            "title": title,
            "description": seed_data.get("description") or "",
            "price": price_amount or 0,
            "currency": price_currency,
            "image_url": image_url,
            "in_stock": in_stock,
            "external_seed_id": row.get("id"),
        },
    )

    product: Dict[str, Any] = {
        "id": external_product_id,
        "product_id": external_product_id,
        "merchant_id": None,
        "merchant_name": merchant_name,
        "title": title or "External product",
        "brand": seed_brand or None,
        "description": seed_data.get("description") or "",
        "price": price_amount or 0,
        "currency": price_currency,
        "image_url": image_url,
        "product_type": product_type or None,
        # No invented count for an unknown: an in-stock-only filter that trusts a quantity must not count it.
        "inventory_quantity": (999 if in_stock else 0) if in_stock is not None else None,
        "platform": "external",
        "availability": availability,
        "in_stock": in_stock,
        "variants": variants,
        "external_seed_id": row.get("id"),
        "external_redirect_url": redirect_url,
        "external_destination_url": row.get("destination_url"),
        "disclosure_text": row.get("disclosure_text") or seed_data.get("disclosure_text"),
        "partner_type": row.get("partner_type") or seed_data.get("partner_type"),
        "attached_product_key": row.get("attached_product_key") or seed_data.get("attached_product_key"),
        "attached_variant_id": row.get("attached_variant_id") or seed_data.get("attached_variant_id"),
        "source": "external_seed",
        "orderable": False,
        "visible_attributes": dict(filter_product.visible_attributes or {}),
    }
    # `external_destination_url` above stays the RAW seed URL (offer_currency_policy reads the
    # host off it); `destination_url` — the field agents actually drive checkout from — is the
    # ATTRIBUTED product page, carrying the same click id the `/r` link will log.
    _apply_seed_attribution(product, attribution)
    if ingredient_ids:
        product["ingredient_ids"] = list(ingredient_ids)
    return product


class ExternalSeedLinkCandidate(BaseModel):
    """One card the gateway built itself and wants attributed. Field names are the seed row's."""

    model_config = ConfigDict(extra="ignore")

    external_seed_id: str = Field(min_length=1, max_length=128)
    destination_url: str = Field(min_length=1, max_length=2048)
    external_product_id: Optional[str] = Field(default=None, max_length=256)
    canonical_url: Optional[str] = Field(default=None, max_length=2048)
    market: Optional[str] = Field(default=None, max_length=16)
    tool: Optional[str] = Field(default=None, max_length=64)
    utm_template: Optional[str] = Field(default=None, max_length=512)
    domain: Optional[str] = Field(default=None, max_length=256)
    attached_product_key: Optional[str] = Field(default=None, max_length=512)
    attached_variant_id: Optional[str] = Field(default=None, max_length=128)
    seller_ref: Optional[str] = Field(default=None, max_length=256)
    seed_kind: Optional[str] = Field(default=None, max_length=64)
    variant_id: Optional[str] = Field(default=None, max_length=128)
    # The seed's own snapshot, when the caller has it. `storefront_is_shopify` and
    # `sole_stamped_variant_id` read it to decide whether a Shopify cart permalink can be
    # built for a standalone seed on a custom domain — without it that join, the order-side
    # one this endpoint exists to recover, silently degrades to a referral.
    seed_data: Optional[Dict[str, Any]] = None


EXTERNAL_SEED_LINKS_MAX_CANDIDATES = 50


class ExternalSeedLinksRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    market: Optional[str] = Field(default=None, max_length=16)
    tool: Optional[str] = Field(default=None, max_length=64)
    candidates: List[ExternalSeedLinkCandidate] = Field(
        min_length=1, max_length=EXTERNAL_SEED_LINKS_MAX_CANDIDATES
    )


async def mint_external_seed_links(
    body: ExternalSeedLinksRequest,
    issued_clicks: Optional[List[IssuedClick]] = None,
) -> Dict[str, Any]:
    """Mint the attributed links for seed cards the GATEWAY built itself.

    WHY THIS EXISTS. The gateway's search stack builds external-seed cards in JS straight from
    Postgres, and those cards reach agents (find_products_multi, MCP search_catalog) with a raw
    merchant URL and no `/r` link at all — the one lane the readiness audit flagged that the card
    builders here could not reach, because those cards never pass through this backend. The
    gateway holds no redirect signing secret, on purpose (the safety kernel's result sanitizer
    documents that this backend stamps those links), so it asks here.

    SAME MINT, SAME STAMP. This is `_build_prefetched_external_seed_wrappers`' mint block behind a
    route: `_external_seed_redirect_identity` → `_make_external_redirect_url` (market allowlist,
    Shopify cart join when the identity justifies one) → `_seed_attribution_from_redirect`, so a
    gateway-built card ends up byte-for-byte as attributed as one we built. Nothing in it is
    caller-specific — the gateway caches search results across callers, and a per-buyer link
    would leak one buyer's id into another buyer's result.

    A candidate we cannot mint (domain not allowlisted, unusable URL) is simply absent from
    `links`: the gateway keeps that card's raw URL, which is exactly what it had before.

    `issued_clicks` (FIX_PLAN O-04): when given, each minted link's click is appended to it, as
    offers.resolve does, so the route can record it as issued to the partner the gateway vouched
    for. None (the default, and every call while PARTNER_IDENTITY_FORWARDING_ENABLED is off)
    mints exactly as before.
    """
    default_market = str(body.market or "US").strip().upper() or "US"
    default_tool = str(body.tool or "*").strip() or "*"
    links: List[Dict[str, Any]] = []
    # #2151: same hand-over identity as every other lane. Primed ONCE for the whole body —
    # the request is capped at EXTERNAL_SEED_LINKS_MAX_CANDIDATES, so this is one bounded
    # statement, not fifty. A caller that sends no attached_product_key gets exactly today's
    # behaviour: `choose` answers `no_attached_product_key`, which carries no id.
    _handover_resolver = HandoverVariantResolver()
    await _handover_resolver.prime(
        _handover_product_key(c.model_dump(), _ensure_seed_data_obj(c.seed_data))
        for c in body.candidates
    )
    # ONE purchasability gate for the body, keyed on the REQUEST's market (`body.market`) — the
    # same carrier `market_observed` below reads. `candidate.market` is where the seed is LISTED
    # and `default_market` is an `or "US"` placeholder; gating on either would answer a non-US
    # buyer with the US fact. No body market = every cart declined, with no database read.
    _cart_purchasability = _CartPurchasabilityGate(body.market)
    # ADR-033 P4: an excluded seller's candidate gets no link. It is named in `excluded` (present only when
    # non-empty, so the answer with SELLER_EXCLUSION off is what it was) so the gateway can drop the card rather
    # than keep its raw URL, which is what an absent link means to it today.
    # Decided per candidate, by position: two sellers' candidates may carry one seed id.
    _excluded_flags = await _seller_exclusion.excluded_flags(
        [_seller_exclusion.seed_row_ref(c.model_dump()) for c in body.candidates], surface="external_seed_links",
    )
    _excluded_seed_ids = [c.external_seed_id for c, f in zip(body.candidates, _excluded_flags) if f]
    # ONE MINT PER CANDIDATE, DELIBERATELY NO CACHE. The signed token carries per-seed context
    # (seedId, merchant/product/variant identity, shop domain), so two candidates that share
    # a destination are still two different tokens. Review of the first cut reproduced a
    # destination-keyed cache handing card B a link whose ctx named card A — and, with two
    # shop domains, a link into another merchant's cart. Fifty HMACs are cheap; that is not.
    for candidate, _candidate_excluded in zip(body.candidates, _excluded_flags):
        if _candidate_excluded:
            continue
        # No scheme check here on purpose: `_make_external_redirect_url` refuses anything that is
        # not http(s) and answers None, which is the one path an unusable URL takes below. A
        # second check here could not be told apart from it by any test — mutated out, it
        # survived — so it would be a guard that reads as protection while proving nothing.
        destination_url = str(candidate.destination_url or "").strip()
        market = str(candidate.market or default_market).strip().upper() or default_market
        tool = str(candidate.tool or default_tool).strip() or default_tool
        row = candidate.model_dump()
        seed_data = _ensure_seed_data_obj(candidate.seed_data) or {}
        redirect_identity = _external_seed_redirect_identity(
            row=row, seed_data=seed_data, offer_variant_id=candidate.variant_id,
            handover=_handover_resolver.choose(
                product_key=_handover_product_key(row, seed_data),
                # The BARE product id. `product_key` alone cannot catch a variant id that
                # restates it (`startswith` never matches a full key against a bare id), and a
                # lane that is parent-blind admits a stamp that restates the product as
                # identity. Zero cost today — 0 seeds are stamped — and live the moment
                # `backfill_shopify_variant_ids.py` runs, which is the same argument that put
                # the contradiction rule in now.
                product_id=candidate.external_product_id,
                seed_data=seed_data,
                offer_variant_id=candidate.variant_id,
            ),
        )
        # Decided BEFORE the mint, and the SAME identity feeds the mint and the recompose below.
        redirect_identity, purchasability_tier = await _cart_purchasability.gate_identity(
            redirect_identity, destination_url=destination_url,
        )
        redirect_url = await _make_external_redirect_url(
            market=market,
            # THE REQUEST'S market (`body.market`) only. `candidate.market` is the SEED ROW's
            # (the gateway's own contract: "the per-candidate market / tool describe the SEED
            # ROW"), i.e. the market the card is LISTED in — never an observation of the buyer.
            # With `body.market` present this is True exactly when it was before.
            market_observed=request_market_observed(body.market),
            tool=tool,
            destination_url=destination_url,
            utm_template=candidate.utm_template,
            seller_ctx=_seller_exclusion.seed_token_ctx({**row, "seed_data": seed_data}),
            ctx={
                "seedId": candidate.external_seed_id,
                "source": "external_seed_links",
                **({PURCHASABILITY_TIER_KEY: purchasability_tier} if purchasability_tier else {}),
            },
            allowed_domains=None,
            merchant_id=redirect_identity["merchant_id"],
            product_id=redirect_identity["product_id"],
            variant_id=redirect_identity["variant_id"],
            cart_variant_id=redirect_identity.get("cart_variant_id"),
            shop_domain=redirect_identity["shop_domain"],
            platform=redirect_identity["platform"],
            seller_ref=redirect_identity["seller_ref"],
            seed_kind=redirect_identity["seed_kind"],
            issued_clicks=issued_clicks,
        )
        if not redirect_url:
            continue
        attribution = _seed_attribution_from_redirect(
            redirect_url,
            destination_url=destination_url,
            utm_template=candidate.utm_template,
            market=market,
            tool=tool,
            shop_domain=redirect_identity.get("shop_domain"),
            platform=redirect_identity.get("platform"),
            cart_variant_id=redirect_identity.get("cart_variant_id"),
        )
        if not attribution:
            # Unreachable by construction: the recompose uses exactly the inputs the mint
            # just used. If it ever fires, the token we hold does not describe the URL we
            # would publish, and the honest answer is NO entry — the caller keeps its raw
            # URL — not a link with null tracking that a per-key stamp would write over the
            # card as nulls. Loud, so a regression cannot pass as "honest degradation".
            logger.error(
                "external_seed_links: attribution recompose disagreed with the token just "
                "minted external_seed_id=%s — entry dropped",
                candidate.external_seed_id,
            )
            continue
        links.append(
            {
                "external_seed_id": candidate.external_seed_id,
                "external_product_id": candidate.external_product_id,
                "external_redirect_url": redirect_url,
                "destination_url": attribution.get("destination_url"),
                "cart_url": attribution.get("cart_url"),
                "tracking": attribution["tracking"],
            }
        )
    if _excluded_seed_ids:
        return {"links": links, "excluded": _excluded_seed_ids}
    return {"links": links}


#: The gateway operation name its per-response seed-link mint signs (PIVOTA-Agent
#: src/attribution/issuingAgentAssertion.js PARTNER_IDENTITY_OPS).
EXTERNAL_SEED_LINKS_MINT_OP = "external_seed_links.mint"


@router.post("/attribution/external-seed-links")
async def external_seed_links_endpoint(
    body: ExternalSeedLinksRequest,
    http_request: Request,
    _context: AgentContext = Depends(get_agent_context),
) -> Dict[str, Any]:
    """Credentialed only: the gateway calls this with its internal key. Anonymous callers get
    the same 401 every other agent route gives them — a mint is not a public read.

    With PARTNER_IDENTITY_FORWARDING_ENABLED and a REQUEST-BOUND (v2) X-Pivota-Issuing-Agent from the
    vouching gateway (the per-response mint it makes AFTER its search cache, for one caller), every
    minted click is recorded as issued to that partner (surface_click_events.agent_id), the same
    record offers.resolve writes. Without both, the mint is exactly as before and records nothing."""
    from routes import agent_forwarded_owner as forwarded

    assertion = (http_request.headers.get(ISSUING_AGENT_ASSERTION_HEADER) or "").strip() or None
    if not (forwarded.partner_identity_forwarding_enabled() and assertion):
        return await mint_external_seed_links(body)
    # Recorded only for the vouching service's REQUEST-BOUND assertion (v2, single use). An agent's own
    # key, or a v1 token, records nothing here: this route mints from candidates the caller supplies.
    if not await _is_vouching_service(request_api_key(http_request)):
        return await mint_external_seed_links(body)
    agent_id, _op, reason = await forwarded.verify_bound_forwarded_subject(
        http_request, ops=(EXTERNAL_SEED_LINKS_MINT_OP,)
    )
    if not agent_id:
        # `utils.logger` ("pivota"): a plain module logger's INFO never reaches prod logs, so a refused or
        # replayed mint assertion (a full nonce store included) would be invisible.
        from utils.logger import logger as _pivota_logger

        _pivota_logger.info("external_seed_links.partner_assertion_not_credited reason=%s", reason)
        return await mint_external_seed_links(body)
    issued: List[IssuedClick] = []
    result = await mint_external_seed_links(body, issued_clicks=issued)
    if issued:
        try:
            await issue_clicks([replace(click, agent_id=agent_id) for click in issued])
        except Exception as e:  # noqa: BLE001 -- FAIL OPEN: the links are served; the record is lost, loudly
            logger.warning(
                "external_seed_links.issue_clicks_failed count=%s error_type=%s", len(issued), type(e).__name__,
            )
    return result


async def _is_vouching_service(api_key: Optional[str]) -> bool:
    import routes.agent_auth as _agent_auth

    return await _agent_auth._is_service_caller(api_key)


def _request_market_for_multi(
    payload: Optional["FindProductsMultiPayload"], request_metadata: Optional[Dict[str, Any]]
) -> Optional[str]:
    """The market the BUYER'S REQUEST named on the find_products_multi lanes, raw, or None.

    `payload.search.market` FIRST, then `metadata.market` — the same order the gateway builds its
    own body in (`firstNonEmptyString(search?.market, metadata?.market)`). It is the input to
    `request_market_observed` for a minted `/r` token, and is never defaulted HERE: a request that
    named no market mints tokens the warm-handoff lane will not key the purchasability gate on.
    It is also the seed lane's `serving_market` -- the currency a served seed must be priced in --
    and there `fetch_external_seed_rows` answers a None as a US request. A seed row's own `market`
    is the market the row is LISTED in; it is never read here. With `payload=None` it is the
    metadata-only read the find_products / get_product_detail doors use for their
    purchasability gate, since neither payload carries a market.
    """
    search = getattr(payload, "search", None)
    raw = getattr(search, "market", None)
    if assumed_flag_honoured(getattr(search, "market_assumed", False), raw):
        # The gateway ASSUMED this US (decision D-10): nobody named it. As unobserved as no market at all (and
        # the seed lane's serving currency for None is US's, the market that was assumed). Beside any other
        # market the flag is ignored: a declared SG stays SG, served and observed.
        return None
    if isinstance(raw, str) and raw.strip():
        return raw
    if not isinstance(request_metadata, dict):
        return None
    raw = request_metadata.get("market")
    return raw if isinstance(raw, str) else None


def _normalize_prefetched_external_seed_candidates(
    request_metadata: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not isinstance(request_metadata, dict):
        return []
    raw_candidates = request_metadata.get("external_seed_candidates")
    if not isinstance(raw_candidates, list):
        return []
    normalized: List[Dict[str, Any]] = []
    seen_product_ids: set[str] = set()
    for candidate in raw_candidates:
        candidate_dict = _coerce_product_payload_dict(candidate)
        if not candidate_dict:
            continue
        product_id = str(
            candidate_dict.get("product_id")
            or candidate_dict.get("id")
            or candidate_dict.get("external_product_id")
            or ""
        ).strip()
        if not product_id or product_id in seen_product_ids:
            continue
        seen_product_ids.add(product_id)
        normalized.append(candidate_dict)
    return normalized


def _prefetched_candidate_availability(candidate: Dict[str, Any]) -> Optional[str]:
    """The availability a prefetched candidate's seed row is rebuilt with. Off: a missing one is read off
    `in_stock` and anything not False becomes "in_stock". On: only a stated True/False is translated; a missing
    or unknown one stays None (unknown)."""
    if candidate.get("availability"):
        return candidate.get("availability")
    if _unknown_stock_stays_unknown():
        # Identity, not equality: 0/1 are not a stated True/False (a dict lookup would map them).
        stated = candidate.get("in_stock")
        return "in_stock" if stated is True else "out_of_stock" if stated is False else None
    return "in_stock" if candidate.get("in_stock") is not False else "out_of_stock"


async def _build_prefetched_external_seed_wrappers(
    request_metadata: Optional[Dict[str, Any]],
    *,
    request_market: Optional[str] = None,
    cart_purchasability: Optional["_CartPurchasabilityGate"] = None,
) -> List[Dict[str, Any]]:
    """`request_market` is the raw market the buyer's request named (the find_products_multi
    handler passes `_request_market_for_multi`); absent, it is read from `metadata.market`.

    `cart_purchasability` is the request's gate when the caller already holds one (the
    find_products_multi handler shares its seed lane's, so one host is asked once per request);
    absent, one is built on `request_market` — never on a candidate's market."""
    if request_market is None:
        request_market = _request_market_for_multi(None, request_metadata)
    candidates = _normalize_prefetched_external_seed_candidates(request_metadata)
    # ADR-033 P4: before anything is wrapped, and before a caller-supplied link passes through below.
    candidates = await _seller_exclusion.drop_excluded_seed_rows(candidates, surface="prefetched_external_seeds")
    if not candidates:
        return []
    if cart_purchasability is None:
        cart_purchasability = _CartPurchasabilityGate(request_market)

    wrappers: List[Dict[str, Any]] = []
    redirect_cache: Dict[str, Optional[str]] = {}
    # #2151: one bounded lookup for the whole prefetched batch, before the loop.
    _handover_resolver = HandoverVariantResolver()
    await _handover_resolver.prime(
        _handover_product_key(c, _ensure_seed_data_obj(c.get("seed_data")))
        for c in candidates if isinstance(c, dict)
    )
    for candidate in candidates:
        destination_url = str(
            candidate.get("destination_url")
            or candidate.get("url")
            or candidate.get("canonical_url")
            or ""
        ).strip()
        if not destination_url.startswith(("http://", "https://")):
            continue

        canonical_url = str(candidate.get("canonical_url") or destination_url).strip() or destination_url
        market = str(candidate.get("market") or "US").strip() or "US"
        tool = str(candidate.get("tool") or "*").strip() or "*"
        utm_template = candidate.get("utm_template")
        redirect_url = str(candidate.get("external_redirect_url") or "").strip() or None
        # Hoisted out of the mint branch: the attributed `destination_url` below needs the same
        # identity (shop_domain / platform / cart variant) whether we mint here or were handed a
        # link the caller already minted from these same inputs.
        _candidate_seed_data = _ensure_seed_data_obj(candidate.get("seed_data")) or {}
        redirect_identity = _external_seed_redirect_identity(
            row=candidate,
            seed_data=_candidate_seed_data,
            offer_variant_id=candidate.get("variant_id"),
            handover=_handover_resolver.choose(
                product_key=_handover_product_key(candidate, _candidate_seed_data),
                # THIS LANE'S OWN CHAIN, not the bare key. `_build_prefetched_external_seed_wrappers`
                # takes caller-supplied dicts, and its canonical payload carries `id` and
                # `product_id` rather than `external_product_id` — the row it builds below
                # spells the same fallback. Reading only the one key handed the resolver None
                # here while lanes 1, 3 and 4 passed a real id, so one seed got two answers
                # depending on which lane resolved it.
                product_id=(
                    candidate.get("external_product_id")
                    or candidate.get("product_id")
                    or candidate.get("id")
                ),
                seed_data=_candidate_seed_data,
                offer_variant_id=candidate.get("variant_id"),
            ),
        )
        if not redirect_url:
            # MERCHANT PURCHASABILITY, decided before the mint. The gated identity replaces the
            # hoisted one, so the recompose below is handed the same (possibly nulled) cart id
            # the mint signs. A link the CALLER already minted is left as it was minted: this
            # lane did not build it, and a recompose with a different cart id would only refuse.
            redirect_identity, purchasability_tier = await cart_purchasability.gate_identity(
                redirect_identity, destination_url=destination_url,
            )
            # PROVENANCE. The served `market` above is the CANDIDATE's (a seed row the caller
            # handed us — where it is LISTED), else the US fallback. So the flag may be stamped
            # only when the REQUEST named a market AND the candidate names the SAME one: a
            # candidate with no market serves the US fallback (never observed), and a candidate
            # listed elsewhere serves a market the buyer did not name (never observed).
            observed = request_market_observed(
                request_market, listing_market=candidate.get("market"), require_same=True
            )
            # ADR-009 D3: seller_ref/seed_kind ride in the token ctx, so a cache
            # hit must not reuse a redirect built for a different seller. Include
            # them in the key (cheap — read from the already-loaded row). The provenance flag
            # is in the key too: two candidates that serve the same market can differ in it.
            # So is the purchasability tier, which rides in the ctx as well.
            _candidate_seller_ctx = _seller_exclusion.seed_token_ctx(
                {**candidate, "seed_data": _candidate_seed_data})
            redirect_cache_key = "||".join([
                market, tool, destination_url, str(utm_template or ""),
                str(redirect_identity.get("seller_ref") or ""),
                str(redirect_identity.get("seed_kind") or ""),
                "observed" if observed else "unobserved",
                str(purchasability_tier or ""),
                # ADR-033 P4: the seller's fields ride in the ctx, so they key the cache.
                *(f"{k}={v}" for k, v in sorted(_candidate_seller_ctx.items())),
            ])
            if redirect_cache_key in redirect_cache:
                redirect_url = redirect_cache[redirect_cache_key]
            else:
                redirect_url = await _make_external_redirect_url(
                    market=market,
                    market_observed=observed,
                    tool=tool,
                    destination_url=destination_url,
                    utm_template=utm_template,
                    seller_ctx=_candidate_seller_ctx,
                    ctx={
                        "seedId": candidate.get("external_seed_id"),
                        **({PURCHASABILITY_TIER_KEY: purchasability_tier} if purchasability_tier else {}),
                    },
                    allowed_domains=None,
                    merchant_id=redirect_identity["merchant_id"],
                    product_id=redirect_identity["product_id"],
                    variant_id=redirect_identity["variant_id"],
                    cart_variant_id=redirect_identity.get("cart_variant_id"),
                    shop_domain=redirect_identity["shop_domain"],
                    platform=redirect_identity["platform"],
                    seller_ref=redirect_identity["seller_ref"],
                    seed_kind=redirect_identity["seed_kind"],
                )
                redirect_cache[redirect_cache_key] = redirect_url
        if not redirect_url:
            continue

        seed_data = _ensure_seed_data_obj(candidate.get("seed_data"))
        seed_data = dict(seed_data) if isinstance(seed_data, dict) else {}
        category = None
        for category_candidate in (
            candidate.get("category"),
            candidate.get("product_type"),
            seed_data.get("category"),
            seed_data.get("product_type"),
        ):
            text = str(category_candidate or "").strip()
            if not text or text.lower() == "external":
                continue
            category = text
            break
        ingredient_ids = candidate.get("ingredient_ids") or seed_data.get("reviewed_ingredient_ids")
        if candidate.get("title") and not seed_data.get("title"):
            seed_data["title"] = candidate.get("title")
        if candidate.get("description") and not seed_data.get("description"):
            seed_data["description"] = candidate.get("description")
        if category and not seed_data.get("category"):
            seed_data["category"] = category
        if candidate.get("brand") and not seed_data.get("brand"):
            seed_data["brand"] = candidate.get("brand")
        if candidate.get("merchant_name") and not seed_data.get("merchant_display_name"):
            seed_data["merchant_display_name"] = candidate.get("merchant_name")
        if candidate.get("variants") and not seed_data.get("variants"):
            seed_data["variants"] = candidate.get("variants")
        if ingredient_ids and not seed_data.get("reviewed_ingredient_ids"):
            seed_data["reviewed_ingredient_ids"] = ingredient_ids
        if canonical_url and not seed_data.get("canonical_url"):
            seed_data["canonical_url"] = canonical_url
        if destination_url and not seed_data.get("destination_url"):
            seed_data["destination_url"] = destination_url

        parsed_dest = urlparse(destination_url)
        row = {
            "id": candidate.get("external_seed_id"),
            "external_product_id": candidate.get("external_product_id") or candidate.get("product_id") or candidate.get("id"),
            "market": market,
            "tool": tool,
            "destination_url": destination_url,
            "canonical_url": canonical_url,
            "domain": candidate.get("domain") or parsed_dest.netloc,
            "title": candidate.get("title"),
            "image_url": candidate.get("image_url"),
            "price_amount": candidate.get("price"),
            "price_currency": candidate.get("currency"),
            "availability": _prefetched_candidate_availability(candidate),
            "attached_product_key": candidate.get("attached_product_key"),
            "attached_variant_id": candidate.get("attached_variant_id"),
        }
        if category:
            row["category"] = category

        product = _external_seed_to_shop_product(
            row=row,
            seed_data=seed_data,
            redirect_url=redirect_url,
            attribution=_seed_attribution_from_redirect(
                redirect_url,
                # The SAME inputs the mint above was given, so the URL we publish is the one the
                # redirect signs — the helper refuses if they disagree.
                destination_url=destination_url,
                utm_template=utm_template,
                market=market,
                tool=tool,
                shop_domain=redirect_identity.get("shop_domain"),
                platform=redirect_identity.get("platform"),
                cart_variant_id=redirect_identity.get("cart_variant_id"),
            ),
        )
        filter_product = _build_external_seed_filter_product(
            row=row,
            seed_data=seed_data,
            external_product=product,
        )
        try:
            relevance_score = float(candidate.get("relevance_score") or 0.8)
        except Exception:
            relevance_score = 0.8
        wrappers.append(
            {
                "product": product,
                "filter_product": filter_product,
                "merchant_name": product.get("merchant_name"),
                "relevance_score": relevance_score,
            }
        )
    return wrappers


def _is_status_active(status: Any) -> bool:
    """
    Normalize and check product status.

    We accept both the ProductStatus enum and raw string values.
    """
    if isinstance(status, ProductStatus):
        return status == ProductStatus.ACTIVE
    if isinstance(status, str):
        return status.lower() == ProductStatus.ACTIVE.value
    return False


def _is_product_sellable(product: Any) -> bool:
    """
    Shared visibility rule used across all search paths:
    - status must be ACTIVE
    - orderable must not be explicitly False

    Important nuance: for StandardProduct objects we only treat
    orderable=False as a hard block when the field was explicitly
    set by the ingestion pipeline. If the field is missing and the
    Pydantic default False is used, we consider it "unspecified" and
    allow the product to surface (status gating still applies).
    """
    status = getattr(product, "status", ProductStatus.ACTIVE)
    if not _is_status_active(status):
        return False
    orderable = getattr(product, "orderable", None)

    # Detect whether orderable was explicitly provided on the model.
    explicit_fields = getattr(product, "model_fields_set", None)
    if explicit_fields is None:
        explicit_fields = getattr(product, "__fields_set__", None)
    if isinstance(explicit_fields, set) and "orderable" in explicit_fields:
        if orderable is False:
            return False

    # When orderable is unspecified (field not set), we follow the
    # "orderable != false" contract and allow the product through.
    return True


def _is_dict_sellable(data: Dict[str, Any]) -> bool:
    """
    Sellable check for raw dict rows (e.g. cache fallbacks).
    """
    status = data.get("status") or ProductStatus.ACTIVE.value
    orderable = data.get("orderable")
    return _is_status_active(status) and orderable is not False


def _is_product_visible_for_creator_featured(product: Any) -> bool:
    """
    Relaxed visibility for the Creator Featured surface.

    For the home "Featured for you" grid we still require ACTIVE
    status but do not treat orderable=False as a hard block so that
    the pool can include a broader set of inspirational products.
    """
    status = getattr(product, "status", ProductStatus.ACTIVE)
    return _is_status_active(status)


def _is_dict_visible_for_creator_featured(data: Dict[str, Any]) -> bool:
    """
    Relaxed visibility for raw dict rows in Creator Featured surfaces.
    """
    status = data.get("status") or ProductStatus.ACTIVE.value
    return _is_status_active(status)


async def _load_product_by_id(
    product_id: str,
    *,
    merchant_id: Optional[str] = None,
) -> Optional[StandardProduct]:
    """
    Load a single product from cache by product_id/platform_product_id.

    Important: product_id can collide across merchants/platforms, so we always
    prefer filtering by merchant_id when available and ordering by cached_at.
    """
    from db.database import database

    pid = (product_id or "").strip()
    mid = (merchant_id or "").strip() or None
    if not pid:
        return None

    # ADR-033 P4: an excluded connected merchant's row never takes the one row ("" with nothing excluded).
    _sx_sql, _sx_binds = await _seller_exclusion.connected_sql(surface="load_product_by_id")
    query = f"""
    SELECT product_data
    FROM products_cache
    WHERE (CAST(:mid AS TEXT) IS NULL OR merchant_id = CAST(:mid AS TEXT))
      AND (expires_at IS NULL OR expires_at > NOW())
      AND (
        product_data->>'product_id' = :pid
        OR platform_product_id = :pid
        OR product_data->>'id' = :pid
      ){_sx_sql}
    ORDER BY cached_at DESC
    LIMIT 1
    """
    try:
        row = await database.fetch_one(query, {"pid": pid, "mid": mid, **_sx_binds})
        if row and "product_data" in row:
            # ADR-033 P4: an excluded connected merchant's product is not found (merchant id and brand from
            # product_data; nothing read with SELLER_EXCLUSION off).
            if not await _seller_exclusion.drop_excluded_cache_rows([row], surface="load_product_by_id"):
                return None
            try:
                return StandardProduct.model_validate(row["product_data"])
            except Exception:
                return None
    except Exception:
        return None
    return None


async def _load_products_by_ids(product_ids: List[str]) -> Dict[str, StandardProduct]:
    """
    Bulk load products by ids to minimize queries.
    """
    if not product_ids:
        return {}
    from db.database import database

    unique_ids = list({pid for pid in product_ids if pid})
    placeholders = ",".join([f":pid{i}" for i in range(len(unique_ids))])
    params = {f"pid{i}": pid for i, pid in enumerate(unique_ids)}

    query = f"""
    SELECT product_data
    FROM products_cache
    WHERE product_data->>'product_id' IN ({placeholders})
       OR platform_product_id IN ({placeholders})
    """
    result: Dict[str, StandardProduct] = {}
    try:
        rows = await database.fetch_all(query, params)
        # ADR-033 P4: the same connected-merchant filter as `_load_product_by_id`.
        rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="load_products_by_ids")
        for row in rows:
            try:
                sp = StandardProduct.model_validate(row["product_data"])
                pid = sp.product_id or sp.id
                if pid:
                    result[pid] = sp
            except Exception:
                continue
    except Exception:
        pass
    return result


async def _handle_find_products(
    filters: SearchFilters,
    background_tasks: BackgroundTasks,
    *,
    # The buyer request's raw market (`metadata.market`), for the connected-card purchasability
    # gate only. Absent = no usable market.
    request_market: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Implementation of the find_products operation.

    Contract (simplified):
    - Input: { search: { merchant_id, query, category?, price_min?, price_max?, page?, limit? } }
    - Output: { products: [...], total, page, page_size }
    """
    merchant_id = filters.merchant_id
    page = filters.page or 1
    limit = _clamp_search_limit(filters.limit, fallback=20)

    # To support pagination, fetch up to page * limit items (capped)
    # and slice in-memory. For now we cap to 500 for safety.
    raw_limit = min(page * limit, 500)

    # Use a fixed agent_id for logging/metrics
    agent_id = "shopping_ai_frontend"

    products, query_source, error = await get_products_hybrid(
        merchant_id=merchant_id,
        limit=raw_limit,
        agent_id=agent_id,
        background_tasks=background_tasks,
    )

    if error and not products:
        # Hybrid layer completely failed
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch products for merchant {merchant_id}: {error}",
        )

    # Shopify currency correction (避免缓存里币种默认 USD 导致前端单位错误).
    shop_currency = await _resolve_shopify_currency_for_merchant(merchant_id)
    if shop_currency:
        for p in products:
            if (p.platform or "").lower() == "shopify":
                p.currency = shop_currency

    # Visibility: only surface sellable products to the agent front-end.
    visible: List[StandardProduct] = []
    for p in products:
        if not _is_product_sellable(p):
            continue
        visible.append(p)

    # Test/demo rigs never surface publicly, even on an explicit merchant-scoped
    # query. Mirrors the multi lane's exclusion; see services/test_merchant_policy.
    try:
        from db.database import database as _db
        _excluded_ids = await get_excluded_merchant_ids(_db)
        if _excluded_ids:
            _before = len(visible)
            visible = filter_out_test_merchants(visible, _excluded_ids)
            if len(visible) != _before:
                logger.info(
                    "find_products.excluded_test_merchants",
                    extra={"dropped": _before - len(visible), "merchant_id": merchant_id},
                )
    except Exception:
        pass  # never let the rig filter break search

    # Quarantined-source exclusion — the merchant-scoped twin of the gate in
    # _handle_find_products_multi. Both are needed: `POST /agent/shop/v1/invoke`
    # has NO auth dependency, and _normalize_find_products_payload routes a
    # payload carrying a top-level merchant_id to THIS handler, so an unsigned
    # `GET /acp/feed` body of {"query":{"merchant_id":"...","query":"serum"}}
    # reaches here rather than the multi lane.
    #
    # ⚠️ SCOPE, stated honestly because the obvious reading is wrong. This lane
    # sources rows from products_cache ONLY, as StandardProduct — which is
    # extra='ignore', so seven of the eight URL fields the policy checks are
    # structurally unreachable here. `online_store_url` is the only real one, and
    # only the Wix adapter populates it (Shopify explicitly does not; WooCommerce
    # keeps its permalink in platform_metadata). So on THIS lane a `domain`
    # quarantine can fire for Wix merchants, and everything else is covered only
    # by `merchant_platform` quarantines.
    #
    # It is still worth having — merchant_platform is a real, used match type, and
    # the alternative is an unauthenticated door with no gate at all — but do not
    # read this as closing the external-seed hole. No external-seed row can reach
    # this handler; that is the multi lane's job. Giving Shopify rows a resolvable
    # host (handle + connected shop domain) is the follow-up that would make this
    # gate general.
    try:
        # Imported here rather than reusing the sibling block's `_db`: that name
        # is only bound if the rig block's own import succeeded, so borrowing it
        # would make this gate's availability depend on an unrelated try.
        from db.database import database as _quarantine_db
        from services.offer_currency_policy import (
            filter_out_quarantined_rows,
            get_quarantined_sources,
        )

        _quarantines = await get_quarantined_sources(_quarantine_db)
        _before_q = len(visible)
        visible = filter_out_quarantined_rows(visible, _quarantines)
        if len(visible) != _before_q:
            logger.info(
                "find_products.excluded_quarantined",
                extra={"dropped": _before_q - len(visible), "surface": "find_products"},
            )
    except Exception:
        # Fail open so a gate hiccup cannot empty a merchant's own catalog —
        # but never silently: failing open republishes mislabelled prices.
        logger.warning(
            "find_products.quarantine_filter_failed — slate served WITHOUT the gate",
            exc_info=True,
        )

    # In-memory filtering based on query/category/price
    filtered: List[StandardProduct] = visible

    q = (filters.query or "").strip().lower()
    if q:
        def matches_query(prod: StandardProduct) -> bool:
            title = (prod.title or "").lower()
            desc = (prod.description or "").lower()
            ptype = (prod.product_type or "").lower()
            sku = (getattr(prod, "sku", None) or "").lower()
            variant_skus = []
            try:
                for v in getattr(prod, "variants", None) or []:
                    vs = getattr(v, "sku", None)
                    if vs:
                        variant_skus.append(str(vs).lower())
            except Exception:
                variant_skus = []
            return q in title or q in desc or q in ptype or (sku and q in sku) or any(q in s for s in variant_skus)

        filtered = [p for p in filtered if matches_query(p)]

    if filters.category:
        cat = filters.category.lower()

        def matches_category(prod: StandardProduct) -> bool:
            ptype = (prod.product_type or "").lower()
            return cat in ptype

        filtered = [p for p in filtered if matches_category(p)]

    if filters.price_min is not None:
        filtered = [p for p in filtered if p.price >= filters.price_min]

    if filters.price_max is not None:
        filtered = [p for p in filtered if p.price <= filters.price_max]

    total = len(filtered)

    # Pagination slice
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit
    page_items = filtered[start_idx:end_idx]
    product_payloads = [_standard_to_shop_product(p) for p in page_items]
    product_payloads = await _enrich_product_cards_with_savings_evidence(
        product_payloads,
        merchant_id=merchant_id,
        payment_context=None,
        market=None,
    )
    # P2b: attributed /r links on connected cards (fail-soft, additive).
    await _attach_connected_product_redirects(
        product_payloads, tool="find_products", request_market=request_market
    )

    result = {
        "products": product_payloads,
        "total": total,
        "page": page,
        "page_size": len(page_items),
        "metadata": {
            "query_source": query_source,
            "fetched_at": datetime.utcnow().isoformat(),
        },
    }
    # Phase 0 (convergence): merchant-scoped search also deposits its slate.
    _record_gateway_decision_events(
        result,
        surface="agent_shop_gateway.find_products",
        query=filters.query,
        merchant_id=merchant_id,
    )
    return result


async def _invoke_multi_upstream_fallback(
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
    *,
    timeout_seconds: float,
    hop: int,
) -> Optional[Dict[str, Any]]:
    # The fallback upstream would see our own eval traffic as a real call: it carries no assertion.
    if not MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL or is_synthetic_call():
        return None

    metadata_payload: Dict[str, Any] = market_telemetry.strip_for_forwarding(dict(request_metadata or {}))
    metadata_payload["upstream_fallback_hop"] = hop + 1
    body: Dict[str, Any] = {
        "operation": "find_products_multi",
        "payload": payload.model_dump(by_alias=True, exclude_none=True),
        "metadata": metadata_payload,
    }

    url = f"{MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL}/agent/shop/v1/invoke"
    try:
        client = await _get_shared_upstream_http_client()
        # Enforce wall-clock budget, not per-phase socket timeout only.
        resp = await asyncio.wait_for(
            client.post(
                url,
                json=body,
                headers={"Content-Type": "application/json"},
                timeout=_build_request_timeout(timeout_seconds),
            ),
            timeout=timeout_seconds,
        )
        if resp.status_code >= 400:
            _multi_upstream_record_outcome(False)
            record_catalog_upstream_fallback(reason=f"http_{resp.status_code}")
            logger.info(
                "multi.upstream_fallback.http_error",
                extra={"status_code": resp.status_code, "url": url},
            )
            return None

        data = resp.json()
        if not isinstance(data, dict):
            _multi_upstream_record_outcome(False)
            record_catalog_upstream_fallback(reason="invalid_payload")
            return None

        products_raw = data.get("products")
        if not isinstance(products_raw, list):
            _multi_upstream_record_outcome(False)
            record_catalog_upstream_fallback(reason="missing_products")
            return None

        total_val = data.get("total")
        if not isinstance(total_val, int):
            total_val = len(products_raw)

        page_val = data.get("page")
        if not isinstance(page_val, int):
            page_val = int(getattr(payload.search, "page", 1) or 1)

        page_size_val = data.get("page_size")
        if not isinstance(page_size_val, int):
            page_size_val = len(products_raw)

        reply_val = data.get("reply")
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}

        merged_metadata = dict(metadata)
        merged_metadata["query_source"] = (
            str(metadata.get("query_source") or "agent_products_resolver_fallback")
        )
        merged_metadata["upstream_fallback"] = {
            "applied": True,
            "base_url": MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL,
            "timeout_seconds": timeout_seconds,
        }
        _multi_upstream_record_outcome(True)
        record_catalog_upstream_fallback(reason="delegate_success")

        return {
            "products": products_raw,
            "total": total_val,
            "page": page_val,
            "page_size": page_size_val,
            "reply": reply_val,
            "metadata": merged_metadata,
        }
    except Exception as exc:
        timeout_failure = isinstance(exc, asyncio.TimeoutError)
        if not timeout_failure:
            timeout_failure = isinstance(exc, httpx.TimeoutException)
        if not timeout_failure:
            timeout_failure = "timeout" in str(exc or "").lower()
        logger.info(
            "multi.upstream_fallback.failed",
            extra={"error": str(exc), "url": url},
        )
        _multi_upstream_record_outcome(False, timeout=timeout_failure)
        if timeout_failure:
            record_catalog_upstream_timeout(surface="shopping")
            record_catalog_upstream_fallback(reason="timeout")
        else:
            record_catalog_upstream_fallback(reason="exception")
        return None


async def _handle_find_products_multi(
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
    background_tasks: BackgroundTasks,
    *,
    emit_decision_event: bool = True,
) -> Dict[str, Any]:
    """Thin wrapper over the real multi-search implementation that stamps
    attributed /r links onto connected-merchant cards on EVERY return branch
    (the implementation has many exits — cached, pivot, fallback, retry). P2b;
    fail-soft and idempotent (already-stamped cards, incl. external_seed, are
    skipped), so re-entrant retry paths that call this wrapper again are safe.

    ``emit_decision_event`` (Phase 0): this wrapper is ALSO used as an internal
    building block — find_similar_products calls it (primary + broad fallback)
    and the fragrance semantic-retry re-invokes it — where the produced slate is
    an intermediate, not what gets served. Those callers pass False so the
    decision-layer ledger records exactly one event per SERVED slate, not the
    intermediate queries (which would pollute the behavioral baseline)."""
    # Every seed bind this request makes, in any lane, is recorded by fetch_external_seed_rows into
    # this request's observation -- opened here, INSIDE the request's own task, so it never crosses
    # the task queue (services/market_telemetry.py explains why that distinction matters).
    seed_bind_sink = market_telemetry.open_seed_bind_sink(request_metadata)
    try:
        result = await _handle_find_products_multi_inner(payload, request_metadata, background_tasks)
    finally:
        market_telemetry.close_seed_bind_sink(seed_bind_sink)
    # Exclude test/demo rigs BEFORE redirect stamping + decision recording, so a
    # rig is neither /r-attributed nor deposited in the behavioral ledger. This
    # is the wrapper over EVERY inner return branch (cached, pivot, fallback,
    # retry), so it is the single choke point for the connected_catalog /
    # products_cache lane — which is gated only by _is_product_sellable and was
    # serving Shopify's stock dev-store sample catalog on the UNAUTH public
    # find_products_multi endpoint (2026-07-23). See services/test_merchant_policy.
    try:
        if isinstance(result, dict) and isinstance(result.get("products"), list):
            from db.database import database as _db
            excluded_ids = await get_excluded_merchant_ids(_db)
            before = len(result["products"])
            result["products"] = filter_out_test_merchants(result["products"], excluded_ids)
            dropped = before - len(result["products"])
            if dropped:
                # Keep the counters honest so a shrunken slate is not read as a
                # ranking regression.
                if isinstance(result.get("total"), int):
                    result["total"] = max(0, result["total"] - dropped)
                result["page_size"] = len(result["products"])
                logger.info(
                    "find_products_multi.excluded_test_merchants",
                    extra={"dropped": dropped, "surface": "find_products_multi"},
                )
    except Exception:
        pass  # never let the rig filter break search
    # Quarantined-source exclusion, at the SAME choke point and for the same
    # reason. On 2026-07-28 this lane published seven Mintree rows priced
    # 847-3927.70 and labelled "USD" on the public UNAUTHENTICATED ACP feed —
    # rupee prices served as US dollars. Every other door blocks those stores;
    # this lane read none of the gates. It cannot be folded into the rig filter
    # above: merchant_id is explicitly None on external-seed rows, so that filter
    # structurally cannot see them.
    #
    # See services/offer_currency_policy — the gate READS catalog_source_quarantine
    # (the mechanism that has a writer, a revoke path and expiry, and that
    # catalog_row_trust_upserter already reads) rather than restating the rule,
    # because a fourth copy of a predicate is how the first three drifted.
    #
    # POSITION IS LOAD-BEARING: this must stay ABOVE _attach_connected_product_
    # redirects and _record_gateway_decision_events, so a quarantined row is
    # neither /r-attributed nor deposited in the behavioural ledger. Moving this
    # block below them leaves the served slate correct and silently poisons both
    # — a test asserts the ordering.
    try:
        if isinstance(result, dict) and isinstance(result.get("products"), list):
            from db.database import database as _db
            from services.offer_currency_policy import (
                filter_out_quarantined_rows,
                get_quarantined_sources,
            )

            quarantines = await get_quarantined_sources(_db)
            before = len(result["products"])
            result["products"] = filter_out_quarantined_rows(
                result["products"], quarantines
            )
            dropped = before - len(result["products"])
            if dropped:
                # Keep the counters honest so a shrunken slate is not read as a
                # ranking regression — same contract as the rig filter.
                if isinstance(result.get("total"), int):
                    result["total"] = max(0, result["total"] - dropped)
                result["page_size"] = len(result["products"])
                logger.info(
                    "find_products_multi.excluded_quarantined",
                    extra={"dropped": dropped, "surface": "find_products_multi"},
                )
    except Exception:
        # Never break search — but never fail SILENTLY either. Failing open here
        # means mislabelled prices are publishable again, which is precisely the
        # state this gate exists to end; a bare `pass` would recreate the bug and
        # leave nothing to notice it by.
        logger.warning(
            "find_products_multi.quarantine_filter_failed — "
            "slate served WITHOUT the quarantine gate",
            exc_info=True,
        )
    if isinstance(result, dict):
        _enforce_search_price_contract(result)
    try:
        if isinstance(result, dict):
            await _attach_connected_product_redirects(
                result.get("products"),
                tool="find_products_multi",
                request_market=_request_market_for_multi(payload, request_metadata),
            )
    except Exception:
        pass  # never let attribution stamping break search
    # Phase 0 (convergence): deposit the served slate into the decision-layer
    # ledger AFTER redirect stamping so eligibility_flags see the final cards.
    if emit_decision_event:
        _record_gateway_decision_events(
            result,
            surface="agent_shop_gateway.find_products_multi",
            query=payload.search.query if payload and payload.search else None,
            source=(request_metadata or {}).get("source") if isinstance(request_metadata, dict) else None,
            extra_context={
                "page": payload.search.page if payload and payload.search else None,
                "limit": payload.search.limit if payload and payload.search else None,
            },
        )
    return result


async def _handle_find_products_multi_inner(
    payload: FindProductsMultiPayload,
    request_metadata: Optional[Dict[str, Any]],
    background_tasks: BackgroundTasks,
) -> Dict[str, Any]:
    """
    Cross-merchant implementation of the find_products operation.

    Input:  { search: { query, category?, price_min?, price_max?, page?, limit? } }
    Output: { products: [...], total, page, page_size }
    """
    from db.database import database

    filters = payload.search
    # The BUYER's market, raw (search.market, then metadata.market), or None. Provenance only —
    # it decides `market_observed` on the seed-lane `/r` tokens below and serves nothing.
    buyer_request_market = _request_market_for_multi(payload, request_metadata)
    # ONE purchasability gate for this request's seed cards — the ranked seed lane AND the
    # prefetched wrappers — on the same request carrier. A seed row's `market` (where it is
    # LISTED, and the `market` this lane SERVES, defaulted "US") is never its input.
    cart_purchasability = _CartPurchasabilityGate(buyer_request_market)
    user_ctx = payload.user
    creator_meta = payload.metadata or None
    # Prefer top-level metadata for creator context when provided by caller.
    if request_metadata:
        creator_meta = RequestMetadata(**request_metadata)

    creator_id = None
    creator_name = None
    source: Optional[str] = None
    source_normalized = ""
    upstream_fallback_hop = 0
    semantic_retry_attempted = False
    if creator_meta:
        creator_id = creator_meta.creator_id
        creator_name = creator_meta.creator_name
        source = creator_meta.source
        source_normalized = _normalize_surface_source(source)
    if isinstance(request_metadata, dict):
        try:
            upstream_fallback_hop = max(
                0,
                int(request_metadata.get("upstream_fallback_hop") or 0),
            )
        except Exception:
            upstream_fallback_hop = 0
        semantic_retry_attempted = bool(request_metadata.get("semantic_retry_attempted") or False)
    pivot_shadow_schedule_suppressed = bool(
        isinstance(request_metadata, dict)
        and request_metadata.get("_pivot_shadow_schedule_suppressed")
    )

    # Creator surfaces are
    # allowed to use a broader cross-merchant pool and slightly more
    # permissive visibility rules (do not drop products solely because
    # orderable is false).
    is_creator_surface = source_normalized == "creator-agent"
    is_shopping_surface = _is_shopping_multi_source(source_normalized)
    force_cache_only = _resolve_multi_force_cache_only(source_normalized, is_creator_surface)
    base_merchant_fanout_enabled = _resolve_multi_base_merchant_fanout(
        source_normalized,
        is_creator_surface,
    )
    commerce_surface, commerce_surface_explicit = _resolve_commerce_surface(
        payload_surface=filters.commerce_surface,
        request_metadata=request_metadata,
    )
    strict_serving_mode = bool(commerce_surface_explicit)
    page = filters.page or 1
    limit = _clamp_search_limit(filters.limit, fallback=20)
    canonical_sig_mode = (
        str(filters.catalog_entity_mode or "").strip().lower() == "canonical_sig"
    )

    if (
        not pivot_shadow_schedule_suppressed
        and
        PIVOT_MULTI_SHADOW_ENABLED
        and str(filters.query or "").strip()
        and _pivot_multi_rollout_allowed(
            source_normalized=source_normalized,
            page=page,
            mode="shadow",
        )
    ):
        background_tasks.add_task(
            _shadow_find_products_multi_via_pivot,
            payload.model_copy(deep=True),
            dict(request_metadata or {}),
        )

    if (
        (canonical_sig_mode or PIVOT_MULTI_SERVE_ENABLED)
        and str(filters.query or "").strip()
        and (
            canonical_sig_mode
            or _pivot_multi_rollout_allowed(
                source_normalized=source_normalized,
                page=page,
                mode="serve",
            )
        )
    ):
        pivot_result = await _handle_find_products_multi_via_pivot(
            payload,
            request_metadata,
        )
        if pivot_result:
            return pivot_result

    should_try_upstream = (
        is_shopping_surface
        and bool(MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL)
        and upstream_fallback_hop < 1
    )
    upstream_fallback_attempted = False
    force_local_fallback_on_delegate_fail = bool(is_shopping_surface)
    upstream_timeout_seconds = _resolve_multi_upstream_timeout_seconds(is_shopping_surface)
    upstream_cache_key: Optional[str] = None
    skip_delegate_due_circuit_local_fallback = False
    if should_try_upstream and MULTI_SEARCH_DELEGATE_SHOPPING_TO_UPSTREAM:
        upstream_cache_key = _build_multi_upstream_cache_key(
            payload,
            request_metadata,
            source_normalized,
        )
        cached = _multi_upstream_cache_get(upstream_cache_key)
        if isinstance(cached, dict):
            cached_result = cached.get("result")
            if isinstance(cached_result, dict):
                cached_meta = (
                    cached_result.get("metadata")
                    if isinstance(cached_result.get("metadata"), dict)
                    else {}
                )
                cached_meta["upstream_response_cache"] = {
                    "hit": True,
                    "kind": str(cached.get("kind") or "result"),
                    "remaining_ttl_seconds": round(
                        float(cached.get("remaining_ttl_seconds") or 0.0),
                        3,
                    ),
                }
                cached_result["metadata"] = cached_meta
                return cached_result

        upstream_circuit_open = _multi_upstream_circuit_is_open()
        if upstream_circuit_open:
            if _allow_local_fallback_after_delegate_fail(request_metadata) or force_local_fallback_on_delegate_fail:
                skip_delegate_due_circuit_local_fallback = True
                logger.info(
                    "multi.upstream_fallback.local_fallback_on_circuit_open",
                    extra={
                        "event": "multi.upstream_fallback.local_fallback_on_circuit_open",
                        "source": source_normalized,
                    },
                )
            else:
                empty_result = _build_multi_delegate_empty_result(
                    page=page,
                    force_cache_only=force_cache_only,
                    base_merchant_fanout_enabled=base_merchant_fanout_enabled,
                    creator_id=creator_id,
                    creator_name=creator_name,
                    upstream_timeout_seconds=upstream_timeout_seconds,
                    upstream_attempted=False,
                    upstream_circuit_open=True,
                )
                if upstream_cache_key:
                    _multi_upstream_cache_put(upstream_cache_key, empty_result, "error")
                return empty_result

    if (
        should_try_upstream
        and MULTI_SEARCH_DELEGATE_SHOPPING_TO_UPSTREAM
        and not skip_delegate_due_circuit_local_fallback
    ):
        upstream_fallback_attempted = True
        delegated = await _invoke_multi_upstream_fallback(
            payload,
            request_metadata,
            timeout_seconds=upstream_timeout_seconds,
            hop=upstream_fallback_hop,
        )
        if isinstance(delegated, dict):
            result_kind = "result"
            try:
                total_val = int(delegated.get("total") or 0)
            except Exception:
                total_val = 0
            products_val = delegated.get("products")
            if total_val <= 0 and isinstance(products_val, list) and len(products_val) == 0:
                result_kind = "empty"
            if upstream_cache_key:
                _multi_upstream_cache_put(upstream_cache_key, delegated, result_kind)
            if result_kind == "empty" and force_local_fallback_on_delegate_fail:
                logger.info(
                    "multi.upstream_fallback.empty_result_local_fallback",
                    extra={
                        "event": "multi.upstream_fallback.empty_result_local_fallback",
                        "source": source_normalized,
                    },
                )
                record_catalog_upstream_fallback(reason="delegate_empty_local_fallback")
            else:
                return delegated
        if _allow_local_fallback_after_delegate_fail(request_metadata) or force_local_fallback_on_delegate_fail:
            logger.info(
                "multi.upstream_fallback.local_fallback_enabled",
                extra={
                    "event": "multi.upstream_fallback.local_fallback_enabled",
                    "reason": "delegate_failed",
                    "source": source_normalized,
                },
            )
            record_catalog_upstream_fallback(reason="delegate_failed_local_fallback")
        else:
            # In delegate mode we intentionally avoid running the local
            # multi-merchant path after an upstream timeout/error, because
            # combining both paths can exceed the invoke queue wait budget
            # and surface 504 UPSTREAM_TIMEOUT to the frontend.
            empty_result = _build_multi_delegate_empty_result(
                page=page,
                force_cache_only=force_cache_only,
                base_merchant_fanout_enabled=base_merchant_fanout_enabled,
                creator_id=creator_id,
                creator_name=creator_name,
                upstream_timeout_seconds=upstream_timeout_seconds,
                upstream_attempted=True,
                upstream_circuit_open=False,
            )
            if upstream_cache_key:
                _multi_upstream_cache_put(upstream_cache_key, empty_result, "error")
            return empty_result

    eval_enabled = bool(
        isinstance(request_metadata, dict) and request_metadata.get("eval") is not None
    )
    try:
        _recent_queries = (
            list(user_ctx.recent_queries or []) if user_ctx else []
        )  # type: ignore[union-attr]
    except Exception:
        _recent_queries = []
    used_recent_queries_count = len([q for q in _recent_queries if str(q or "").strip()])

    def _tokenize(text: str) -> List[str]:
        if not text:
            return []
        return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 2]

    query_stopwords = {
        "a",
        "an",
        "and",
        "at",
        "for",
        "from",
        "in",
        "my",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
    }

    def _filter_relevance_terms(terms: List[str]) -> List[str]:
        if not terms:
            return []
        return [t for t in terms if t and t not in query_stopwords]

    def _strip_accents(text: str) -> str:
        if not text:
            return ""
        return "".join(
            c
            for c in unicodedata.normalize("NFKD", text)
            if not unicodedata.combining(c)
        )

    def _maybe_attach_eval_debug(
        result: Dict[str, Any],
        *,
        rewritten_query: Optional[str] = None,
        fallback_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not eval_enabled:
            return result

        if rewritten_query is None:
            raw_q = (filters.query or "").strip()
            rewritten_query = _strip_accents(raw_q.lower())

        if fallback_reason is None:
            meta = result.get("metadata")
            if isinstance(meta, dict):
                query_source = meta.get("query_source")
                if isinstance(query_source, str) and "fallback" in query_source.lower():
                    fallback_reason = query_source

        debug_payload = {
            "fallback_reason": fallback_reason,
            "history_used": used_recent_queries_count > 0,
            "used_recent_queries_count": used_recent_queries_count,
            "rewritten_query": rewritten_query,
        }

        existing_debug = result.get("debug")
        if isinstance(existing_debug, dict):
            merged_debug = dict(existing_debug)
            merged_debug.update(debug_payload)
            result["debug"] = merged_debug
        else:
            result["debug"] = debug_payload

        return result

    def _edit_distance_leq(a: str, b: str, max_dist: int) -> bool:
        """Return True if Levenshtein(a,b) <= max_dist (with early exit)."""
        if a == b:
            return True
        if max_dist <= 0:
            return False
        if not a or not b:
            return max(len(a), len(b)) <= max_dist
        if abs(len(a) - len(b)) > max_dist:
            return False

        if len(a) > len(b):
            a, b = b, a

        prev = list(range(len(a) + 1))
        for i, ch_b in enumerate(b, start=1):
            cur = [i]
            min_in_row = cur[0]
            for j, ch_a in enumerate(a, start=1):
                cost = 0 if ch_a == ch_b else 1
                cur_val = min(
                    prev[j] + 1,
                    cur[j - 1] + 1,
                    prev[j - 1] + cost,
                )
                cur.append(cur_val)
                if cur_val < min_in_row:
                    min_in_row = cur_val
            if min_in_row > max_dist:
                return False
            prev = cur
        return prev[-1] <= max_dist

    def _fuzzy_token_match(tokens: List[str], targets: List[str], max_dist: int) -> bool:
        if not tokens or not targets:
            return False
        target_set = {t for t in targets if t}
        for tok in tokens:
            if tok in target_set:
                return True
            if len(tok) < 4:
                continue
            for t in target_set:
                if abs(len(tok) - len(t)) > max_dist:
                    continue
                if _edit_distance_leq(tok, t, max_dist):
                    return True
        return False

    async def _load_user_history_signals() -> tuple[set[str], List[str]]:
        """Best-effort fetch of the user's historical purchases to bias ranking."""
        if not user_ctx:
            return set(), []

        uid = (user_ctx.id or "").strip()
        explicit_email = (user_ctx.email or "").strip()
        email_from_id = uid if "@" in uid and not explicit_email else ""

        if not uid and not explicit_email and not email_from_id:
            return set(), []

        query = """
            SELECT merchant_id, items
            FROM orders
            WHERE is_deleted IS NOT TRUE
              AND (
                (:uid <> '' AND (metadata->>'accounts_user_id' = :uid OR metadata->>'user_id' = :uid))
                OR (:email <> '' AND customer_email = :email)
                OR (:email_from_id <> '' AND customer_email = :email_from_id)
              )
            ORDER BY created_at DESC
            LIMIT 100
        """
        rows = await database.fetch_all(
            query,
            {
                "uid": uid,
                "email": explicit_email,
                "email_from_id": email_from_id,
            },
        )

        product_ids: set[str] = set()
        titles: List[str] = []
        for row in rows:
            _, raw_items = _order_row_merchant_items(row)
            if raw_items is None:
                continue
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                pid = str(
                    item.get("product_id")
                    or item.get("id")
                    or item.get("platform_product_id")
                    or item.get("variant_id")
                    or ""
                ).strip()
                if pid:
                    product_ids.add(pid)
                if item.get("product_title"):
                    titles.append(str(item["product_title"]))
        return product_ids, titles

    async def _load_creator_top_sellers(max_candidates: int = 50) -> List[StandardProduct]:
        """Fetch creator-curated picks plus top-selling products for a creator."""
        if not creator_id:
            return []

        # Helper: build a stable dedupe key for a product.
        def _product_key(prod: StandardProduct) -> tuple[str, str]:
            return (
                str(getattr(prod, "merchant_id", "") or ""),
                str(getattr(prod, "product_id", None) or getattr(prod, "id", "") or ""),
            )

        # First, try to load explicit creator_picks (manual curation).
        pick_products: List[StandardProduct] = []
        seen_keys: set[tuple[str, str]] = set()

        # ADR-033 P4: ONE connected-merchant filter for the whole list (a snapshot wait per row would not be bounded).
        _sx_picks = await _seller_exclusion.connected_filter(surface="creator_picks")

        async def _fetch_product_any_merchant(product_id: str) -> Optional[StandardProduct]:
            row = await database.fetch_one(
                """
                SELECT merchant_id, product_data
                FROM products_cache
                WHERE (
                  platform_product_id = :pid
                  OR product_data->>'id' = :pid
                  OR product_data->>'product_id' = :pid
                )
                ORDER BY cached_at DESC
                LIMIT 1
                """,
                {"pid": product_id},
            )
            if not row:
                return None
            merchant_id, product_data = _products_cache_row_candidate(row)
            if product_data is None:
                return None
            if _sx_picks is not None and _sx_picks(merchant_id, _seller_exclusion.product_brand(product_data)):
                _seller_exclusion._count("hidden", surface="creator_picks")  # ADR-033 P4
                return None
            try:
                product = StandardProduct(**product_data)
                if merchant_id:
                    product.merchant_id = merchant_id
                return product
            except Exception:
                return None

        pick_rows = await database.fetch_all(
            """
            SELECT product_id, rank
            FROM creator_picks
            WHERE creator_id = :creator_id
            ORDER BY rank ASC
            LIMIT :limit
            """,
            {"creator_id": creator_id, "limit": max_candidates},
        )

        for row in pick_rows:
            if isinstance(row, dict):
                pid = str(row.get("product_id") or "").strip()  # type: ignore[union-attr]
                rank = row.get("rank")
            else:
                pid = str(getattr(row, "product_id", "") or "").strip()
                rank = getattr(row, "rank", None)
            if not pid:
                continue
            prod = await _fetch_product_any_merchant(pid)
            if not prod or not _is_product_sellable(prod):
                continue
            key = _product_key(prod)
            if key in seen_keys:
                continue
            # Mark as explicit creator pick so downstream UIs can filter.
            meta = getattr(prod, "platform_metadata", None) or {}
            try:
                meta = dict(meta)
            except Exception:
                meta = {}
            meta["creator_pick"] = True
            if rank is not None:
                meta["creator_pick_rank"] = int(rank)
            prod.platform_metadata = meta  # type: ignore[attr-defined]
            seen_keys.add(key)
            pick_products.append(prod)
            if len(pick_products) >= max_candidates:
                break

        # Then, mine historical orders for additional popular products.
        rows = await database.fetch_all(
            """
            SELECT merchant_id, items
            FROM orders
            WHERE is_deleted IS NOT TRUE
              AND (
                metadata->>'creator_id' = :creator_id
                OR metadata->>'creatorId' = :creator_id
              )
            ORDER BY created_at DESC
            LIMIT 400
            """,
            {"creator_id": creator_id},
        )

        popularity = Counter()
        for row in rows:
            merchant_id, raw_items = _order_row_merchant_items(row)
            if not merchant_id or raw_items is None:
                continue
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                pid = str(
                    item.get("product_id")
                    or item.get("id")
                    or item.get("platform_product_id")
                    or ""
                ).strip()
                if not pid:
                    continue
                qty = int(item.get("quantity") or 1)
                popularity[(merchant_id, pid)] += max(qty, 1)

        # ADR-033 P4: ONE connected-merchant filter for the whole list (a snapshot wait per row would not be bounded).
        _sx_candidates = await _seller_exclusion.connected_filter(surface="creator_candidates")

        async def _fetch_product(merchant_id: str, product_id: str) -> Optional[StandardProduct]:
            row = await database.fetch_one(
                """
                SELECT product_data
                FROM products_cache
                WHERE merchant_id = :merchant_id
                  AND (
                    platform_product_id = :pid
                    OR product_data->>'id' = :pid
                    OR product_data->>'product_id' = :pid
                  )
                ORDER BY cached_at DESC
                LIMIT 1
                """,
                {"merchant_id": merchant_id, "pid": product_id},
            )
            if not row:
                return None
            _, product_data = _products_cache_row_candidate(row)
            if product_data is None:
                return None
            if _sx_candidates is not None and _sx_candidates(
                    merchant_id, _seller_exclusion.product_brand(product_data)):
                _seller_exclusion._count("hidden", surface="creator_candidates")  # ADR-033 P4
                return None
            try:
                product = StandardProduct(**product_data)
                product.merchant_id = merchant_id
                return product
            except Exception:
                return None

        order_products: List[StandardProduct] = []
        if popularity:
            for (m_id, pid), _count in popularity.most_common(max_candidates * 2):
                prod = await _fetch_product(m_id, pid)
                if not prod or not _is_product_sellable(prod):
                    continue
                key = _product_key(prod)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                order_products.append(prod)
                if len(pick_products) + len(order_products) >= max_candidates:
                    break

        # Creator picks first, then historical top sellers.
        return pick_products + order_products

    async def _load_global_top_sellers(max_candidates: int = 50) -> List[StandardProduct]:
        """Global popular products as a fallback when creator context is missing."""
        rows = await database.fetch_all(
            """
            SELECT merchant_id, items
            FROM orders
            WHERE is_deleted IS NOT TRUE
            ORDER BY created_at DESC
            LIMIT 800
            """
        )

        popularity = Counter()
        for row in rows:
            merchant_id, raw_items = _order_row_merchant_items(row)
            if not merchant_id or raw_items is None:
                continue
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                pid = str(
                    item.get("product_id")
                    or item.get("id")
                    or item.get("platform_product_id")
                    or ""
                ).strip()
                if not pid:
                    continue
                qty = int(item.get("quantity") or 1)
                popularity[(merchant_id, pid)] += max(qty, 1)

        products: List[StandardProduct] = []

        # ADR-033 P4: ONE connected-merchant filter for the whole list (a snapshot wait per row would not be bounded).
        _sx_candidates = await _seller_exclusion.connected_filter(surface="creator_candidates")

        async def _fetch_product(merchant_id: str, product_id: str) -> Optional[StandardProduct]:
            row = await database.fetch_one(
                """
                SELECT product_data
                FROM products_cache
                WHERE merchant_id = :merchant_id
                  AND (
                    platform_product_id = :pid
                    OR product_data->>'id' = :pid
                    OR product_data->>'product_id' = :pid
                  )
                ORDER BY cached_at DESC
                LIMIT 1
                """,
                {"merchant_id": merchant_id, "pid": product_id},
            )
            if not row:
                return None
            _, product_data = _products_cache_row_candidate(row)
            if product_data is None:
                return None
            if _sx_candidates is not None and _sx_candidates(
                    merchant_id, _seller_exclusion.product_brand(product_data)):
                _seller_exclusion._count("hidden", surface="creator_candidates")  # ADR-033 P4
                return None
            try:
                product = StandardProduct(**product_data)
                product.merchant_id = merchant_id
                return product
            except Exception:
                return None

        if popularity:
            for (m_id, pid), _count in popularity.most_common(max_candidates * 2):
                prod = await _fetch_product(m_id, pid)
                if not prod:
                    continue
                if not _is_product_sellable(prod):
                    continue
                products.append(prod)
                if len(products) >= max_candidates:
                    break
            if products:
                return products

        # Final fallback: recent cached products
        rows = await database.fetch_all(
            """
            SELECT product_data
            FROM products_cache
            ORDER BY cached_at DESC
            LIMIT :limit
            """,
            {"limit": max_candidates},
        )
        rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="creator_candidates")  # ADR-033 P4
        for row in rows:
            _, product_data = _products_cache_row_candidate(row)
            if product_data is None:
                continue
            try:
                prod = StandardProduct(**product_data)
                if not _is_product_sellable(prod):
                    continue
                products.append(prod)
            except Exception:
                continue

        return products

    history_product_ids: set[str] = set()
    history_titles: List[str] = []
    if not (is_shopping_surface and MULTI_SEARCH_SKIP_HISTORY_SHOPPING):
        history_product_ids, history_titles = await _load_user_history_signals()
    history_terms = set()
    if user_ctx and user_ctx.recent_queries:
        for q_term in user_ctx.recent_queries:
            history_terms.update(_filter_relevance_terms(_tokenize(q_term)))
    for title in history_titles:
        history_terms.update(_filter_relevance_terms(_tokenize(title)))

    # Optional: normalized intent safety hints from upstream (LLM or gateway).
    # Shape is intentionally flexible, but we expect fields like:
    # - high_level_intent: "toys_kids_collectibles" | "adult_toys_lingerie" | ...
    # - forbid_adult_and_lingerie: bool
    # - filter_out_adult_and_lingerie: bool
    intent_safety: Dict[str, Any] = {}
    if payload.intent_safety:
        try:
            intent_safety = dict(payload.intent_safety)
        except Exception:
            intent_safety = {}
    elif request_metadata:
        raw = request_metadata.get("intent_safety")
        if isinstance(raw, dict):
            intent_safety = raw

    # Fetch candidate merchants. For generic agent surfaces we restrict to
    # PSP-connected merchants; for creator surfaces we allow all active
    # merchants so that creator experiences can span multiple brands.
    if is_creator_surface:
        merchant_rows = await database.fetch_all(
            """
            SELECT merchant_id, business_name
            FROM merchant_onboarding
            WHERE status NOT IN ('deleted', 'rejected')
            LIMIT 100
            """
        )
    else:
        merchant_rows = await database.fetch_all(
            """
            SELECT merchant_id, business_name
            FROM merchant_onboarding
            WHERE status NOT IN ('deleted', 'rejected')
            ORDER BY
              CASE WHEN psp_connected = true THEN 0 ELSE 1 END,
              updated_at DESC NULLS LAST,
              created_at DESC NULLS LAST
            LIMIT 100
            """
        )
    merchant_map = {row["merchant_id"]: row["business_name"] for row in merchant_rows}
    has_merchants = bool(merchant_map)

    # Cold start & intent detection.
    q_raw = filters.query or ""
    parsed_budget = _extract_query_budget_constraints(q_raw)
    q = str(parsed_budget.get("clean_query") or q_raw or "").strip()
    explicit_price_min = filters.price_min
    explicit_price_max = filters.price_max
    parsed_price_min = parsed_budget.get("price_min")
    parsed_price_max = parsed_budget.get("price_max")
    effective_price_min = explicit_price_min
    effective_price_max = explicit_price_max
    if parsed_price_min is not None:
        effective_price_min = (
            parsed_price_min
            if effective_price_min is None
            else max(float(effective_price_min), float(parsed_price_min))
        )
    if parsed_price_max is not None:
        effective_price_max = (
            parsed_price_max
            if effective_price_max is None
            else min(float(effective_price_max), float(parsed_price_max))
        )
    budget_currency = str(parsed_budget.get("currency") or "").strip().upper() or None
    q_lower = q.lower()
    q_ascii = _strip_accents(q_lower)
    query_semantic_class = _classify_query_semantic_class(q_ascii or q_lower)
    q_tokens = _tokenize(q_ascii)
    q_compact = re.sub(r"[^a-z0-9]+", "", q_lower)

    # SKU-like queries: often numeric or short alphanumerics; we treat them as strong anchors for recall.
    sku_like_query = bool(re.fullmatch(r"[a-z0-9\\-]{6,}", q_ascii) and any(ch.isdigit() for ch in q_ascii))

    # Query-level tee intent (including Spanish synonyms).
    tee_intent_query = bool(
        q_compact == "tee"
        or "tshirt" in q_compact
        or re.search(r"\btees?\b", q_lower)
        or re.search(r"\bt\s*-?\s*shirts?\b", q_lower)
        or "t恤" in q_lower
        or "t 恤" in q_lower
        or "camiseta" in q_lower
        or "camisetas" in q_lower
        or "playera" in q_lower
        or "playeras" in q_lower
    )

    # Query-level lingerie intent (user explicitly looking for lingerie).
    lingerie_intent_query = bool(
        "lingerie" in q_lower
        or "lenceria" in q_lower
        or "lencer\u00eda" in q_lower
        or "ropa interior" in q_lower
    )

    # Query-level toys intent (kids + designer toys), including common misspellings (e.g. "tolls" ≈ "dolls").
    toys_intent_query = bool(
        "toy" in q_ascii
        or "toys" in q_ascii
        or "juguete" in q_ascii
        or "juguetes" in q_ascii
        or "art toy" in q_ascii
        or "art toys" in q_ascii
        or "designer toy" in q_ascii
        or "designer toys" in q_ascii
        or "labubu" in q_ascii
        or _fuzzy_token_match(q_tokens, ["doll", "dolls", "toys"], max_dist=1)
    )

    # Query-level toy outfit/accessory intent (e.g. "clothes for my Labubu", "doll outfit").
    toy_outfit_intent_query = bool(
        toys_intent_query
        and (
            re.search(r"\bclothes\b", q_ascii)
            or re.search(r"\bclothing\b", q_ascii)
            or re.search(r"\boutfit\b", q_ascii)
            or re.search(r"\bdoll\s+outfit\b", q_ascii)
            or re.search(r"\bdoll\s+clothes\b", q_ascii)
            or re.search(r"\baccessor(?:y|ies)\b", q_ascii)
            or re.search(r"\bhat\b", q_ascii)
            or "衣服" in q_lower
            or "穿" in q_lower
        )
    )

    pet_accessory_query_terms = (
        "harness",
        "harnesses",
        "leash",
        "leashes",
        "collar",
        "collars",
        "lead",
        "leads",
    )
    pet_subject_query_terms = (
        "dog",
        "dogs",
        "cat",
        "cats",
        "pet",
        "pets",
        "puppy",
        "puppies",
        "kitten",
        "kittens",
    )
    pet_accessory_intent_query = any(term in q_ascii for term in pet_accessory_query_terms)
    pet_subject_intent_query = any(term in q_ascii for term in pet_subject_query_terms)
    visible_category_intent_groups = [
        {
            "label": "serum",
            "query_terms": ["serum", "serums"],
            "product_terms": ["serum", "serums"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "moisturizer",
            "query_terms": ["moisturizer", "moisturizers", "moisturiser", "moisturisers"],
            "product_terms": ["moisturizer", "moisturizers", "moisturiser", "moisturisers"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "cleanser",
            "query_terms": ["cleanser", "cleansers"],
            "product_terms": ["cleanser", "cleansers"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "toner",
            "query_terms": ["toner", "toners"],
            "product_terms": ["toner", "toners"],
            "semantic_classes": ["beauty"],
            "visible_attribute_bucket": "product_category",
        },
        {
            "label": "foundation",
            "query_terms": ["foundation", "foundations"],
            "product_terms": ["foundation", "foundations"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "lipstick",
            "query_terms": ["lipstick", "lipsticks"],
            "product_terms": ["lipstick", "lipsticks"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "blush",
            "query_terms": ["blush", "blushes"],
            "product_terms": ["blush", "blushes"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "gloss",
            "query_terms": ["gloss", "glosses", "lip gloss", "lip glosses"],
            "product_terms": ["gloss", "glosses", "lip gloss", "lip glosses"],
            "semantic_classes": ["beauty"],
        },
        {
            "label": "hoodie",
            "query_terms": ["hoodie", "hoodies", "sudadera", "sudaderas"],
            "product_terms": ["hoodie", "hoodies", "sudadera", "sudaderas"],
        },
        {
            "label": "sweater",
            "query_terms": ["sweater", "sweaters", "jumper", "jumpers"],
            "product_terms": ["sweater", "sweaters", "jumper", "jumpers", "knit sweater", "knitted sweater"],
        },
        {
            "label": "vest",
            "query_terms": ["vest", "vests"],
            "product_terms": ["vest", "vests"],
        },
        {
            "label": "skirt",
            "query_terms": ["skirt", "skirts", "falda", "faldas"],
            "product_terms": ["skirt", "skirts", "falda", "faldas"],
        },
        {
            "label": "dress",
            "query_terms": ["dress", "dresses", "vestido", "vestidos"],
            "product_terms": ["dress", "dresses", "vestido", "vestidos"],
        },
    ]
    active_visible_category_intents = []
    for group in visible_category_intent_groups:
        if not _normalized_intent_terms_match(q_ascii, list(group["query_terms"])):
            continue
        allowed_semantic_classes = {str(item) for item in (group.get("semantic_classes") or []) if item}
        if allowed_semantic_classes and query_semantic_class not in allowed_semantic_classes:
            continue
        active_visible_category_intents.append(group)
    active_visible_category_labels = [str(group["label"]) for group in active_visible_category_intents]
    unsupported_beauty_category_intent_groups = [
        {
            "label": "skincare",
            "query_terms": ["skincare", "skin care", "skin-care"],
        },
        {
            "label": "cosmetics",
            "query_terms": ["cosmetics", "makeup", "make-up"],
        },
    ]
    active_unsupported_beauty_category_labels = [
        str(group["label"])
        for group in unsupported_beauty_category_intent_groups
        if _normalized_intent_terms_match(q_ascii, list(group["query_terms"]))
    ]
    apparel_visible_category_labels = {"hoodie", "sweater", "vest", "skirt", "dress"}
    visible_attribute_intent_groups = [
        {
            "label": "fragrance_free",
            "query_terms": [
                "fragrance free",
                "fragrance-free",
                "free fragrance",
                "sin fragancia",
            ],
            "product_terms": [
                "fragrance free",
                "fragrance-free",
                "free fragrance",
                "without fragrance",
                "no fragrance",
                "sin fragancia",
            ],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "formula_constraint",
        },
        {
            "label": "sensitive_skin",
            "query_terms": ["sensitive skin", "sensitive-skin"],
            "product_terms": ["sensitive skin", "sensitive-skin"],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "skin_concern",
        },
        {
            "label": "hydrating",
            "query_terms": ["hydrating", "hydrate", "hydration"],
            "product_terms": ["hydrating", "hydrate", "hydration"],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "skin_concern",
        },
        {
            "label": "brightening",
            "query_terms": ["brightening", "brighten"],
            "product_terms": ["brightening", "brighten"],
            "semantic_classes": ["beauty"],
            "category_labels": ["serum"],
            "visible_attribute_bucket": "skin_concern",
        },
        {
            "label": "waterproof",
            "query_terms": ["waterproof", "water-resistant", "water resistant"],
            "product_terms": ["waterproof", "water-resistant", "water resistant"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "cotton",
            "query_terms": ["cotton"],
            "product_terms": ["cotton"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "wool",
            "query_terms": ["wool", "woolen", "woollen"],
            "product_terms": ["wool", "woolen", "woollen"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "fleece",
            "query_terms": ["fleece", "polar fleece"],
            "product_terms": ["fleece", "polar fleece"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "sleeveless",
            "query_terms": ["sleeveless"],
            "product_terms": ["sleeveless"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "striped",
            "query_terms": ["striped", "stripe"],
            "product_terms": ["striped", "stripe"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "color_block",
            "query_terms": ["color block", "color-block", "colour block", "colour-block"],
            "product_terms": ["color block", "color-block", "colour block", "colour-block"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
        {
            "label": "knitted",
            "query_terms": ["knitted", "knit"],
            "product_terms": ["knitted", "knit"],
            "category_labels": sorted(apparel_visible_category_labels),
        },
    ]
    active_visible_attribute_intents = []
    for group in visible_attribute_intent_groups:
        if not _normalized_intent_terms_match(q_ascii, list(group["query_terms"])):
            continue
        allowed_semantic_classes = {str(item) for item in (group.get("semantic_classes") or []) if item}
        if allowed_semantic_classes and query_semantic_class not in allowed_semantic_classes:
            continue
        allowed_category_labels = {str(item) for item in (group.get("category_labels") or []) if item}
        if allowed_category_labels and not any(label in allowed_category_labels for label in active_visible_category_labels):
            continue
        active_visible_attribute_intents.append(group)
    active_visible_attribute_labels = [str(group["label"]) for group in active_visible_attribute_intents]
    active_visible_option_intents = [
        *_extract_visible_size_option_intents(q_ascii),
        *_extract_visible_color_option_intents(
            q_ascii,
            active_category_labels=active_visible_category_labels,
        ),
        *_extract_visible_shade_option_intents(
            q_ascii,
            active_category_labels=active_visible_category_labels,
        ),
    ]
    active_visible_option_labels = [str(group["label"]) for group in active_visible_option_intents]
    cosmetic_shade_category_intents = [
        label for label in active_visible_category_labels if label in _COSMETIC_SHADE_CATEGORY_LABELS
    ]
    requires_explicit_shade_query = bool(cosmetic_shade_category_intents)
    has_active_shade_option_intent = any(label.startswith("shade_") for label in active_visible_option_labels)
    active_ingredient_intents = _extract_skin_care_ingredient_intents(
        q_ascii,
        query_semantic_class=query_semantic_class,
    )
    active_ingredient_labels = [str(group["ingredient_id"]) for group in active_ingredient_intents]
    non_strict_beauty_text_recall_enabled = query_semantic_class == "beauty" and not strict_serving_mode
    # Ingredient text-recall is allowed for ALL beauty queries, including the strict agent/MCP surface. A
    # generic discovery query like "vitamin c serum" should match serums that name the ingredient in their
    # text and rank structured-evidence products higher — not hard-zero when structured ingredient_ids are
    # absent. Scoped to the ingredient gate only (does not widen the broader non_strict recall). (#1659)
    beauty_ingredient_text_recall_enabled = query_semantic_class == "beauty"
    # Category/attribute text-recall on the STRICT agent surface. Mirrors the
    # ingredient text-recall #1659 made always-on for beauty: a category query like
    # "green tea toner" should match toners that NAME the category in their text
    # instead of hard-zeroing when structured visible_attributes are absent. On the
    # strict agent surface (agent_api) essentially no products carry structured
    # visible_attributes, so the structured-only category/attribute gate blocks
    # EVERY beauty category query. Flag-gated (STRICT_BEAUTY_CATEGORY_TEXT_RECALL,
    # default OFF ⇒ byte-identical). Precision preserved: the category/attribute
    # word must appear in the product TITLE/TYPE/TAGS (never description), and the
    # merchant-status gate + downstream precision still apply.
    beauty_category_text_recall_enabled = query_semantic_class == "beauty" and (
        not strict_serving_mode
        or (os.getenv("STRICT_BEAUTY_CATEGORY_TEXT_RECALL") or "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    expanded_shopping_beauty_prefetch = False
    # Apply the generic-default precision gate to ANY default-class generic query with no structured
    # intents, regardless of source or serving mode. The OR-over-terms lexical recall otherwise leaks
    # off-domain products (e.g. "paula choice" → dog harnesses whose description merely contains "choice"),
    # which is wrong on every surface — including the strict agent/MCP commerce surface (find_products →
    # find_products_multi fallback), which previously skipped the gate via `not strict_serving_mode` and the
    # UI-only source allowlist. The gate requires ≥0.6 term coverage over title/type/vendor/sku/tags (not
    # description), so single-term and genuinely-matching queries are unaffected. #1659.
    generic_default_precision_gate_enabled = bool(
        query_semantic_class == "default"
        and not active_visible_category_intents
        and not active_visible_attribute_intents
        and not active_visible_option_intents
        and not active_ingredient_intents
    )
    # Bare brand-name queries (e.g. "acropass") frequently classify as the
    # "default" semantic class, which blocks the external-seed leg — where
    # observed / crawl-seed brands live — so the query returns zero instead of
    # that brand's own products. When the query names a brand that ACTUALLY
    # EXISTS in the catalog (dynamic dictionary, GATEWAY_DYNAMIC_BRAND_DETECT) or
    # a curated static brand, allow the external-seed fallback: the seed fetch is
    # scoped by the query terms so it returns brand-matching rows (not the
    # off-domain lexical junk this gate guards against), and the
    # generic_default_precision_gate still filters multi-term default queries.
    # Mirrors the Node gateway brand-detection guard (#1769).
    brand_query_detected = False
    brand_query_terms: List[str] = []
    try:
        from routes.agent_api import (
            _detect_brand_query as _agent_detect_brand_query,
            _ensure_brand_dictionary_loaded as _agent_ensure_brand_dictionary_loaded,
        )

        await _agent_ensure_brand_dictionary_loaded()
        _brand_detect = _agent_detect_brand_query(q_ascii or q_lower) or {}
        if _brand_detect.get("brand_like") and str(_brand_detect.get("mode") or "") in {
            "catalog",
            "static",
        }:
            brand_query_detected = True
            brand_query_terms = [str(t) for t in (_brand_detect.get("brand_terms") or []) if t]
    except Exception:
        # Never let brand detection break recall — fall back to the prior gate.
        brand_query_detected = False
        brand_query_terms = []
    # External offers are part of the same recall universe. Semantic class and
    # brand detection still influence ranking and precision checks, but cannot
    # remove an otherwise eligible catalog source.
    semantic_external_seed_fallback_allowed = True

    # Detect special intents for downstream filtering/UX.
    look_intent = False
    if "nina studio" in q_lower and any(
        token in q_lower for token in ["exact outfit", "shop", "look", "wear", "ropa", "outfit"]
    ):
        look_intent = True

    # Detect negative lingerie constraint (e.g. "no lingerie", "sin lenceria").
    exclude_lingerie = False
    if (
        "no lingerie" in q_lower
        or "without lingerie" in q_lower
        or "sin lenceria" in q_lower
        or "sin lencer\u00eda" in q_lower
        or "sin ropa interior" in q_lower
    ):
        exclude_lingerie = True

    # Detect negative hoodie constraint (e.g. "no hoodies").
    exclude_hoodies = False
    if (
        "no hoodie" in q_lower
        or "no hoodies" in q_lower
        or "without hoodie" in q_lower
        or "without hoodies" in q_lower
        or "sin sudadera" in q_lower
        or "sin sudaderas" in q_lower
        or "no sudadera" in q_lower
        or "no sudaderas" in q_lower
    ):
        exclude_hoodies = True

    # Detect negative joggers constraint.
    exclude_joggers = False
    if (
        "no joggers" in q_lower
        or "no jogger" in q_lower
        or "sin jogger" in q_lower
        or "sin joggers" in q_lower
        or "sin pantalones jogger" in q_lower
        or "no pantalones jogger" in q_lower
    ):
        exclude_joggers = True

    # Detect negative underwear constraint, while still allowing lingerie when requested.
    exclude_underwear = False
    if (
        "no underwear" in q_lower
        or "without underwear" in q_lower
        or "no panties" in q_lower
        or "no panty" in q_lower
        or "no briefs" in q_lower
        or "no thong" in q_lower
        or "sin ropa interior" in q_lower
        or "sin bragas" in q_lower
        or "sin calzoncillos" in q_lower
    ):
        exclude_underwear = True

    # Intent safety overrides from upstream (when provided).
    # This allows LLM/frontends to explicitly declare that adult/lingerie
    # products must be excluded even if the raw query is ambiguous.
    try:
        high_level_intent = str(intent_safety.get("high_level_intent") or "").lower()
        forbid_adult = bool(intent_safety.get("forbid_adult_and_lingerie"))
        filter_adult = bool(intent_safety.get("filter_out_adult_and_lingerie"))
        outerwear_prefs = intent_safety.get("outerwear_preferences") or {}
        beauty_prefs = intent_safety.get("beauty_preferences") or {}
    except Exception:
        high_level_intent = ""
        forbid_adult = False
        filter_adult = False
        outerwear_prefs = {}
        beauty_prefs = {}

    # If upstream explicitly says "kids/collectibles toys" and does not allow
    # adult/lingerie, we respect that by:
    # - Disabling lingerie intent
    # - Enabling exclusion flags
    if high_level_intent == "toys_kids_collectibles" and (forbid_adult or filter_adult):
        lingerie_intent_query = False
        # Strong negative constraint: do not surface lingerie/underwear at all.
        exclude_lingerie = True
        exclude_underwear = True

    # Outerwear preferences (minimal wiring for hoodies):
    # - if exclude_types includes "hoodie", force exclude_hoodies.
    # - if only_types is exactly ["hoodie"], we will later filter to hoodie-like items.
    only_hoodies = False
    try:
        exclude_types = [str(t).lower() for t in (outerwear_prefs.get("exclude_types") or [])]
        only_types = [str(t).lower() for t in (outerwear_prefs.get("only_types") or [])]
    except Exception:
        exclude_types = []
        only_types = []
    if "hoodie" in exclude_types:
        exclude_hoodies = True
    if only_types and all(t == "hoodie" for t in only_types):
        only_hoodies = True

    # Beauty preferences are consumed later in per-product filtering; we just
    # normalize them here for reuse.
    beauty_primary_category = ""
    beauty_exclude_tags: list[str] = []
    try:
        beauty_primary_category = str(beauty_prefs.get("primary_category") or "").lower()
        beauty_exclude_tags = [str(t).lower() for t in (beauty_prefs.get("exclude_tags") or [])]
    except Exception:
        beauty_primary_category = ""
        beauty_exclude_tags = []

    # Detect positive-only skirts intent (e.g. "only skirts", "solo faldas").
    only_skirts = False
    if any(
        trigger in q_lower
        for trigger in [
            "only skirt",
            "only skirts",
            "skirts only",
            "solo faldas",
            "solo falda",
        ]
    ):
        only_skirts = True

    # Generic cold-weather clothing intent: for creator surfaces, when the user
    # asks for "clothes" in a cold context (e.g. temperature dropping), we
    # default to excluding lingerie/underwear unless explicitly requested.
    generic_clothes = False
    cold_hint = False
    if q_lower:
        if any(
            token in q_lower
            for token in [
                "衣服",
                "穿点",
                "穿些",
                "外套",
                "大衣",
                "羽绒服",
                "clothes",
                "coat",
                "jacket",
                "sweater",
            ]
        ):
            generic_clothes = True
        if any(
            token in q_lower
            for token in [
                "冷",
                "降温",
                "变冷",
                "很冷",
                "temperature",
                "degrees",
                "度",
            ]
        ):
            cold_hint = True

    if is_creator_surface and generic_clothes and cold_hint and not lingerie_intent_query:
        exclude_lingerie = True
        exclude_underwear = True

    # Whether we are serving the Creator Featured grid: creator surface + empty query.
    creator_featured_mode = is_creator_surface and not q

    # Construct reply for look-intent queries: similar items + disclaimer/prompt.
    reply_text: Optional[str] = None
    if look_intent:
        reply_text = (
            "I can’t guarantee an exact match for that outfit, "
            "but here are similar items inspired by Nina Studio’s looks. "
            "If you share a link or photo of the outfit, I can refine these suggestions."
        )

    # Special-case: Creator Featured cold-start grid.
    # For this surface we want a broad, cache-first view of ACTIVE + in-stock
    # products across merchants so that the initial grid is rich enough, even
    # when there is little or no creator-specific history.
    if creator_featured_mode:
        cache_limit = max(limit * max(page, 1) * 2, 20)
        rows = await database.fetch_all(
            """
            SELECT merchant_id, product_data
            FROM products_cache
            WHERE (product_data->>'status') = 'active'
              AND COALESCE((product_data->>'inventory_quantity')::int, 0) > 0
            ORDER BY cached_at DESC
            LIMIT :limit
            """,
            {"limit": cache_limit},
        )
        rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="creator_featured")  # ADR-033 P4
        mapped: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()

        for row in rows:
            mid, product_data = _products_cache_row_candidate(row)
            merchant_id = mid or None
            if product_data is None:
                continue
            try:
                prod = StandardProduct(**product_data)
                prod.merchant_id = prod.merchant_id or merchant_id
                if not _is_product_visible_for_creator_featured(prod):
                    continue
                item = _standard_to_shop_product(prod)
                item["merchant_name"] = merchant_map.get(prod.merchant_id)
                key = (str(prod.merchant_id), str(item["id"]))
                if key in seen_keys:
                    continue
                mapped.append(item)
                seen_keys.add(key)
            except Exception:
                pid = (
                    product_data.get("id")
                    or product_data.get("product_id")
                    or product_data.get("platform_product_id")
                    or None
                )
                title = product_data.get("title") or product_data.get("name") or ""
                price = product_data.get("price") or product_data.get("compare_at_price") or 0
                currency = product_data.get("currency") or "USD"
                image_url = (
                    product_data.get("image_url")
                    or (product_data.get("images") or [{}])[0].get("src")
                    if isinstance(product_data.get("images"), list)
                    else None
                )
                if not _is_dict_visible_for_creator_featured(product_data):
                    continue
                if pid and title and price is not None:
                    key = (str(merchant_id), str(pid))
                    if key in seen_keys:
                        continue
                    mapped.append(
                        {
                            "id": pid,
                            "platform": product_data.get("platform") or product_data.get("source") or "",
                            "merchant_id": merchant_id,
                            "product_id": pid,
                            "title": title,
                            "description": product_data.get("description") or "",
                            "vendor": product_data.get("vendor"),
                            "product_type": product_data.get("product_type"),
                            "tags": product_data.get("tags") or [],
                            "price": price,
                            "compare_at_price": product_data.get("compare_at_price"),
                            "currency": currency,
                            "inventory_quantity": product_data.get("inventory_quantity") or 0,
                            "in_stock": bool(product_data.get("inventory_quantity", 0) > 0)
                            if product_data.get("inventory_quantity") is not None
                            else True,
                            "sku": product_data.get("sku") or "",
                            "barcode": product_data.get("barcode"),
                            "image_url": image_url,
                            "images": product_data.get("images") or [],
                            "variants": product_data.get("variants") or [],
                            "status": product_data.get("status") or "active",
                            "published_at": product_data.get("published_at"),
                            "created_at": product_data.get("created_at"),
                            "updated_at": product_data.get("updated_at"),
                            "data_completeness_score": product_data.get("data_completeness_score"),
                            "platform_metadata": product_data.get("platform_metadata"),
                            "orderable": product_data.get("orderable", True),
                            "merchant_name": merchant_map.get(merchant_id),
                        }
                    )

        if mapped:
            start_idx = (page - 1) * limit
            page_items = mapped[start_idx : start_idx + limit]
            return _maybe_attach_eval_debug(
                {
                    "products": page_items,
                    "total": len(mapped),
                    "page": page,
                    "page_size": len(page_items),
                    "reply": reply_text,
                    "metadata": {
                        "query_source": "creator_featured_cache",
                        "fetched_at": datetime.utcnow().isoformat(),
                        "merchants_searched": len(merchant_map),
                        "creator_id": creator_id,
                        "creator_name": creator_name,
                    },
                },
                rewritten_query=q_ascii,
            )

    external_seed_wrappers: list[dict[str, Any]] = []
    strict_external_output_by_product_id: Dict[str, Dict[str, Any]] = {}
    external_seed_query_timeout = False
    external_seed_rows_fetched = 0
    external_seed_brand_strict_rows = 0
    external_seed_brand_relevant_rows = 0
    external_seed_broad_fallback_used = False
    external_seed_broad_scope_rows = 0
    external_seed_ranked_count = 0
    external_seed_skip_reason: Optional[str] = None
    budget_fx_applied = False
    budget_fx_rate: Optional[float] = None
    budget_fx_source: Optional[str] = None
    budget_fx_unresolved = False
    budget_fx_candidate_currency: Optional[str] = None
    try:
        external_seed_stopwords = {
            "a",
            "an",
            "and",
            "buy",
            "cart",
            "checkout",
            "find",
            "for",
            "item",
            "items",
            "me",
            "of",
            "or",
            "please",
            "product",
            "products",
            "recommend",
            "recommendation",
            "show",
            "the",
            "to",
        }

        def _external_seed_query_terms(raw_query: str) -> List[str]:
            q_norm = str(raw_query or "").strip().lower()
            if not q_norm:
                return []
            terms = re.findall(r"[a-z0-9]+", q_norm)
            if not terms:
                terms = [t for t in q_norm.split() if t]

            filtered_terms: List[str] = []
            for term in terms:
                if term in external_seed_stopwords:
                    continue
                if len(term) <= 1:
                    continue
                if term not in filtered_terms:
                    filtered_terms.append(term)
                if len(filtered_terms) >= 8:
                    break
            return filtered_terms or terms[:4]

        seed_query_terms = _external_seed_query_terms(q_ascii or q_lower)
        seed_query_compacts = [
            re.sub(r"[^a-z0-9]+", "", t.lower()) for t in seed_query_terms if t
        ]
        seed_query_compacts = [t for t in seed_query_compacts if t]

        seed_limit = min(max(limit * max(page, 1) * 2, 30), 200)
        if is_shopping_surface:
            shopping_seed_cap = int(MULTI_SEARCH_SEED_QUERY_LIMIT_SHOPPING or 0)
            if shopping_seed_cap <= 0:
                shopping_seed_cap = 200
            seed_limit = min(seed_limit, shopping_seed_cap)
        seed_rows: List[Any] = []
        ranked_seed_candidates = []
        if not semantic_external_seed_fallback_allowed:
            external_seed_skip_reason = "semantic_class_blocked"
        elif seed_limit > 0:
            stage_a_timeout_seconds = max(
                0.05,
                min(
                    float(MULTI_SEARCH_SEED_QUERY_TIMEOUT_SECONDS or 1.6),
                    0.9,
                ),
            )
            _seed_fast_multiterm = _seed_query_fast_multiterm_enabled()
            stage_a_result = await fetch_external_seed_rows(
                database=database,
                market=None,
                # No partition, but the BUYER's market still decides the currency a served seed
                # must be priced in: an SGD / JPY seed is a wrong answer to a US request.
                serving_market=buyer_request_market,
                query=q_ascii or q_lower,
                limit=seed_limit,
                offset=0,
                include_seed_data_text_match=False,
                only_unattached=False,
                query_timeout_seconds=stage_a_timeout_seconds,
                required_terms=None,
                prefer_terms=seed_query_terms or None,
                scope="default",
                use_required_terms_filter=False,
                include_total_count=False,
                fast_multiterm=_seed_fast_multiterm,
                # Lean WHERE (inline columns only) for long many-token queries, so a
                # broad OR over the trgm-indexed retrieval_summary can't detoast
                # thousands of rows and time stage-A out to 0. Gated behind the fast
                # flag ⇒ byte-identical when the flag is off. Stage-B (the empty-
                # result fallback below) deliberately keeps the full recall path.
                lean_where_min_tokens=(
                    _seed_query_lean_where_min_tokens() if _seed_fast_multiterm else None
                ),
            )
            seed_rows = stage_a_result.get("rows") or []
            external_seed_query_timeout = bool(stage_a_result.get("query_timeout") or False)
            external_seed_rows_fetched = len(seed_rows)
            external_seed_brand_relevant_rows = len(seed_rows)

            if (
                not seed_rows
                and bool(q_lower)
                and bool(MULTI_SEARCH_SHOPPING_ENABLE_SEED_TEXT_SCAN)
            ):
                external_seed_broad_fallback_used = True
                stage_b_result = await fetch_external_seed_rows(
                    database=database,
                    market=None,
                    serving_market=buyer_request_market,
                    query=q_ascii or q_lower,
                    limit=seed_limit,
                    offset=0,
                    include_seed_data_text_match=True,
                    only_unattached=False,
                    query_timeout_seconds=float(MULTI_SEARCH_SEED_QUERY_TIMEOUT_SECONDS or 1.6),
                    required_terms=None,
                    prefer_terms=seed_query_terms or None,
                    scope="default",
                    use_required_terms_filter=False,
                    include_total_count=False,
                    fast_multiterm=_seed_query_fast_multiterm_enabled(),
                )
                stage_b_rows = stage_b_result.get("rows") or []
                external_seed_query_timeout = bool(
                    external_seed_query_timeout or stage_b_result.get("query_timeout") or False
                )
                external_seed_broad_scope_rows = len(stage_b_rows)
                if stage_b_rows:
                    seed_rows = stage_b_rows
                    external_seed_rows_fetched = len(seed_rows)
                    external_seed_brand_relevant_rows = len(seed_rows)

            ranked_seed_candidates = rank_external_seed_rows(
                seed_rows,
                query=q_ascii or q_lower,
                limit=seed_limit,
            )
            external_seed_ranked_count = len(ranked_seed_candidates)

        seen_external_ids: set[str] = set()
        external_redirect_cache: Dict[str, Optional[str]] = {}
        # #2151: one bounded lookup for the ranked set, before the build loop — the loop is
        # under a wall-clock budget (`seed_build_deadline`), so a per-card query here would
        # spend that budget on round trips instead of on cards.
        _handover_resolver = HandoverVariantResolver()
        await _handover_resolver.prime(
            _handover_product_key(dict(c.row or {}), dict(c.seed_data or {}))
            for c in ranked_seed_candidates
        )
        seed_budget_ms = int(FIND_PRODUCTS_MULTI_SEED_BUDGET_MS or 0)
        seed_build_deadline = (
            time.perf_counter() + (seed_budget_ms / 1000.0)
            if seed_budget_ms > 0
            else None
        )
        shopping_seed_target = max(1, limit * max(page, 1))
        for candidate in ranked_seed_candidates:
            if seed_build_deadline is not None and time.perf_counter() >= seed_build_deadline:
                break
            row_dict = dict(candidate.row or {})
            seed_data = dict(candidate.seed_data or {})
            dest = candidate.destination_url or row_dict.get("destination_url") or seed_data.get("destination_url")
            if not isinstance(dest, str) or not dest.startswith(("http://", "https://")):
                continue

            canonical_url = candidate.canonical_url or row_dict.get("canonical_url") or seed_data.get("canonical_url") or dest
            external_id = candidate.external_product_id or seed_data.get("external_product_id") or _stable_external_product_id(canonical_url or dest)
            if not external_id or external_id in seen_external_ids:
                continue

            price_amount = candidate.price_amount if candidate.price_amount is not None else row_dict.get("price_amount") or seed_data.get("price_amount")
            price_currency = _observed_currency(
                candidate.price_currency,
                row_dict.get("price_currency"),
                seed_data.get("price_currency"),
            )
            budget_allowed, budget_diagnostics = await _budget_allows_price(
                price_amount=price_amount,
                price_currency=price_currency,
                budget_currency=budget_currency,
                price_min=effective_price_min,
                price_max=effective_price_max,
            )
            if not budget_allowed:
                if budget_diagnostics.get("budget_fx_unresolved"):
                    budget_fx_unresolved = True
                    budget_fx_candidate_currency = str(
                        budget_diagnostics.get("budget_candidate_currency") or budget_fx_candidate_currency or ""
                    ).upper() or budget_fx_candidate_currency
                continue
            if budget_diagnostics.get("budget_fx_applied"):
                budget_fx_applied = True
                budget_fx_rate = _coerce_float(budget_diagnostics.get("budget_fx_rate"))
                budget_fx_source = str(budget_diagnostics.get("budget_fx_source") or "").strip() or budget_fx_source
                budget_fx_candidate_currency = str(
                    budget_diagnostics.get("budget_candidate_currency") or budget_fx_candidate_currency or ""
                ).upper() or budget_fx_candidate_currency

            availability = candidate.availability or row_dict.get("availability") or seed_data.get("availability") or "unknown"
            if filters.in_stock_only and isinstance(availability, str):
                if availability.lower() in {"out_of_stock", "outofstock", "sold_out"}:
                    continue

            market = str(row_dict.get("market") or "US")
            tool = str(row_dict.get("tool") or "*")
            utm_template = row_dict.get("utm_template") or seed_data.get("utm_template")
            redirect_identity = _external_seed_redirect_identity(
                row=row_dict,
                seed_data=seed_data,
                offer_variant_id=getattr(candidate, "variant_id", None),
                handover=_handover_resolver.choose(
                    product_key=_handover_product_key(row_dict, seed_data),
                    product_id=(
                        row_dict.get("external_product_id")
                        or seed_data.get("external_product_id")
                    ),
                    seed_data=seed_data,
                    offer_variant_id=getattr(candidate, "variant_id", None),
                ),
            )
            # MERCHANT PURCHASABILITY, decided before the mint; the gated identity feeds BOTH
            # the mint and `_seed_attribution_from_redirect` below, which refuses unless its
            # recomposed primary equals the signed dest.
            redirect_identity, purchasability_tier = await cart_purchasability.gate_identity(
                redirect_identity, destination_url=dest,
            )
            # PROVENANCE: the REQUEST's market turns the flag on, never the row's (this lane
            # fetches seeds with `market=None`, so the row's market is only where it is LISTED).
            # The row's raw market can only turn it OFF: a row with no market serves the US
            # fallback above. See `_request_market_for_multi`.
            observed = request_market_observed(
                buyer_request_market, listing_market=row_dict.get("market")
            )
            # ADR-009 D3: include seller_ref/seed_kind in the cache key so a cache
            # hit never reuses a redirect built for a different seller. The provenance flag is
            # in the key too: two rows that serve the same market can differ in it.
            redirect_cache_key = "||".join(
                [
                    market,
                    tool,
                    str(dest),
                    str(utm_template or ""),
                    str(redirect_identity.get("seller_ref") or ""),
                    str(redirect_identity.get("seed_kind") or ""),
                    "observed" if observed else "unobserved",
                    str(purchasability_tier or ""),
                ]
            )
            if redirect_cache_key in external_redirect_cache:
                redirect_url = external_redirect_cache[redirect_cache_key]
            else:
                redirect_url = await _make_external_redirect_url(
                    market=market,
                    market_observed=observed,
                    tool=tool,
                    destination_url=dest,
                    utm_template=utm_template,
                    ctx={
                        "seedId": row_dict.get("id"),
                        **({PURCHASABILITY_TIER_KEY: purchasability_tier} if purchasability_tier else {}),
                    },
                    allowed_domains=None,
                    merchant_id=redirect_identity["merchant_id"],
                    product_id=redirect_identity["product_id"],
                    variant_id=redirect_identity["variant_id"],
                    cart_variant_id=redirect_identity.get("cart_variant_id"),
                    shop_domain=redirect_identity["shop_domain"],
                    platform=redirect_identity["platform"],
                    seller_ref=redirect_identity["seller_ref"],
                    seed_kind=redirect_identity["seed_kind"],
                )
                external_redirect_cache[redirect_cache_key] = redirect_url
            if not redirect_url:
                continue

            product = _external_seed_to_shop_product(
                row=row_dict,
                seed_data=seed_data,
                redirect_url=redirect_url,
                attribution=_seed_attribution_from_redirect(
                    redirect_url,
                    destination_url=dest,
                    utm_template=utm_template,
                    market=market,
                    tool=tool,
                    shop_domain=redirect_identity.get("shop_domain"),
                    platform=redirect_identity.get("platform"),
                    cart_variant_id=redirect_identity.get("cart_variant_id"),
                ),
            )
            product["visible_attributes"] = dict(candidate.filter_product.visible_attributes or {})
            product["ingredient_ids"] = list(candidate.filter_product.ingredient_ids or [])
            product["candidate_source"] = "external_seed"
            product["ranking_audit_version"] = BEAUTY_EXTERNAL_RANKING_AUDIT_VERSION
            product["ranking_features"] = dict(candidate.ranking_features or {})
            product["ranking_score_breakdown"] = dict(candidate.ranking_score_breakdown or {})
            filter_product = candidate.filter_product
            external_seed_wrappers.append(
                {
                    "product": product,
                    "filter_product": filter_product,
                    "merchant_name": product.get("merchant_name"),
                    "relevance_score": candidate.candidate_score,
                    "candidate_score": candidate.candidate_score,
                    "source_boost": candidate.source_boost,
                    "quality_penalties": dict(
                        (candidate.ranking_score_breakdown or {}).get("quality_penalties") or {}
                    ),
                    "quality_penalties_total": candidate.quality_penalties_total,
                    "price_tie_break": candidate.price_amount,
                    "source_order": candidate.source_order,
                    "candidate_source": "external_seed",
                    "ranking_audit_version": BEAUTY_EXTERNAL_RANKING_AUDIT_VERSION,
                    "ranking_features": dict(candidate.ranking_features or {}),
                    "ranking_score_breakdown": dict(candidate.ranking_score_breakdown or {}),
                }
            )
            seen_external_ids.add(external_id)
            if is_shopping_surface and len(external_seed_wrappers) >= shopping_seed_target:
                break
    except Exception as e:
        logger.info("multi.external_seeds.failed", extra={"error": str(e)})

    try:
        prefetched_external_seed_wrappers = []
        if semantic_external_seed_fallback_allowed:
            prefetched_external_seed_wrappers = await _build_prefetched_external_seed_wrappers(
                request_metadata,
                request_market=buyer_request_market,
                cart_purchasability=cart_purchasability,
            )
        elif external_seed_skip_reason is None:
            external_seed_skip_reason = "semantic_class_blocked"
        if prefetched_external_seed_wrappers:
            existing_external_product_ids = {
                str(
                    (
                        wrapper.get("product") or {}
                    ).get("product_id")
                    or (
                        wrapper.get("product") or {}
                    ).get("id")
                    or ""
                ).strip()
                for wrapper in external_seed_wrappers
                if isinstance(wrapper, dict)
            }
            for wrapper in prefetched_external_seed_wrappers:
                wrapper_payload = dict(wrapper) if isinstance(wrapper, dict) else {}
                wrapper_payload.setdefault("candidate_source", "external_seed")
                product_payload = wrapper_payload.get("product") if isinstance(wrapper_payload, dict) else {}
                product_id = str(
                    (product_payload or {}).get("product_id")
                    or (product_payload or {}).get("id")
                    or ""
                ).strip()
                if product_id and product_id in existing_external_product_ids:
                    continue
                if product_id:
                    existing_external_product_ids.add(product_id)
                external_seed_wrappers.append(wrapper_payload)
    except Exception as e:
        logger.info("multi.external_seeds.prefetch.failed", extra={"error": str(e)})

    if not has_merchants and not external_seed_wrappers:
        early_strict_constraint_reason = _resolve_strict_constraint_reason(
            strict_serving_mode=strict_serving_mode,
            ingredient_labels=active_ingredient_labels,
            visible_option_labels=active_visible_option_labels,
            visible_attribute_labels=active_visible_attribute_labels,
            price_min=effective_price_min,
            price_max=effective_price_max,
        )
        return _maybe_attach_eval_debug(
            {
                "products": [],
                "total": 0,
                "page": page,
                "page_size": 0,
                "metadata": {
                    "query_source": "cache_multi",
                    "query_semantic_class": query_semantic_class,
                    "visible_category_intents": active_visible_category_labels,
                    "visible_attribute_intents": active_visible_attribute_labels,
                    "visible_option_intents": active_visible_option_labels,
                    "ingredient_intents": active_ingredient_labels,
                    "matched_visible_categories": [],
                    "matched_visible_attribute_labels": [],
                    "matched_visible_option_labels": [],
                    "matched_ingredient_ids": [],
                    "matched_ingredient_labels": [],
                    "matched_visible_attributes": {},
                    "budget_price_min": effective_price_min,
                    "budget_price_max": effective_price_max,
                    "budget_currency": budget_currency,
                    "budget_fx_applied": budget_fx_applied,
                    "budget_fx_rate": budget_fx_rate,
                    "budget_fx_source": budget_fx_source,
                    "budget_fx_candidate_currency": budget_fx_candidate_currency,
                    "budget_fx_unresolved": budget_fx_unresolved,
                    "external_seed_executed": False,
                    "external_seed_skip_reason": external_seed_skip_reason,
                    "brand_query_detected": brand_query_detected,
                    "brand_query_terms": brand_query_terms,
                    "fetched_at": datetime.utcnow().isoformat(),
                    "merchants_searched": 0,
                    **(
                        {
                            "ingredient_precision_mode": "precision_first_v1",
                            "ingredient_precision_stage": "surface_anchor_gate",
                            "ingredient_candidate_breakdown": {
                                "eligible_total": 0,
                                "eligible_internal": 0,
                                "eligible_external_seed": 0,
                                "precision_passed_total": 0,
                                "precision_passed_internal": 0,
                                "precision_passed_external_seed": 0,
                            },
                            "ingredient_rejected_reason_summary": {},
                        }
                        if active_ingredient_intents
                        else {}
                    ),
                    **(
                        {
                            "source_breakdown": {
                                "internal_count": 0,
                                "external_seed_count": 0,
                                "strategy_applied": (
                                    "strict_ingredient_mixed_parity"
                                    if active_ingredient_intents and commerce_surface == "agent_api"
                                    else "strict_serving_mode"
                                ),
                            }
                        }
                        if strict_serving_mode
                        else {}
                    ),
                    **(
                        {
                            "commerce_surface": commerce_surface,
                            "serving_mode": "eligible_only",
                            "strict_constraint_query": bool(early_strict_constraint_reason),
                            "strict_constraint_reason": early_strict_constraint_reason,
                        }
                        if strict_serving_mode
                        else {}
                    ),
                },
            },
            rewritten_query=q_ascii,
            fallback_reason="no_eligible_merchants",
        )

    # Cold start: empty query falls back to creator/global top sellers and cache/live fallbacks.
    if not q:
        source = "creator_top_sellers"
        top_sellers = await _load_creator_top_sellers(max_candidates=limit * 2)
        mapped: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()

        def _creator_featured_visible_product(prod: StandardProduct) -> bool:
            if creator_featured_mode:
                return _is_product_visible_for_creator_featured(prod)
            return _is_product_sellable(prod)

        def _creator_featured_visible_dict(data: Dict[str, Any]) -> bool:
            if creator_featured_mode:
                return _is_dict_visible_for_creator_featured(data)
            return _is_dict_sellable(data)

        for prod in top_sellers[: limit * page]:
            if not _creator_featured_visible_product(prod):
                continue
            item = _standard_to_shop_product(prod)
            item["merchant_name"] = merchant_map.get(prod.merchant_id)
            mapped.append(item)
            key = (str(prod.merchant_id), str(item["id"]))
            seen_keys.add(key)

        # If creator-specific history is thin, blend in global top sellers
        # so that the "Featured for you" surface can still show a richer
        # cross-merchant pool rather than stopping at a small handful of
        # previously ordered items.
        if len(mapped) < limit:
            global_top = await _load_global_top_sellers(max_candidates=limit * 2)
            if global_top:
                source = "creator_plus_global_top_sellers"
                for prod in global_top:
                    if not _creator_featured_visible_product(prod):
                        continue
                    key = (str(prod.merchant_id), str(prod.product_id or prod.id))
                    if key in seen_keys:
                        continue
                    item = _standard_to_shop_product(prod)
                    item["merchant_name"] = merchant_map.get(prod.merchant_id)
                    mapped.append(item)
                    seen_keys.add(key)
                    if len(mapped) >= limit * page:
                        break

        # If still below the desired pool size, fall back to recent cached products.
        # For Creator Featured surfaces we explicitly bias toward ACTIVE + in-stock
        # products across all merchants so that the initial grid has a richer pool.
        if len(mapped) < limit:
            cache_limit = max(limit * max(page, 1) * 2, 20)
            if creator_featured_mode:
                rows = await database.fetch_all(
                    """
                    SELECT merchant_id, product_data
                    FROM products_cache
                    WHERE (product_data->>'status') = 'active'
                      AND COALESCE((product_data->>'inventory_quantity')::int, 0) > 0
                    ORDER BY cached_at DESC
                    LIMIT :limit
                    """,
                    {"limit": cache_limit},
                )
            else:
                rows = await database.fetch_all(
                    """
                    SELECT merchant_id, product_data
                    FROM products_cache
                    ORDER BY cached_at DESC
                    LIMIT :limit
                    """,
                    {"limit": cache_limit},
                )
            source = "cache_global_fallback"
            rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="cache_global_fallback")  # ADR-033 P4
            for row in rows:
                mid, product_data = _products_cache_row_candidate(row)
                merchant_id = mid or None
                if product_data is None:
                    continue
                try:
                    prod = StandardProduct(**product_data)
                    prod.merchant_id = prod.merchant_id or merchant_id
                    if (prod.platform or "").lower() == "shopify":
                        shop_currency = await _resolve_shopify_currency_for_merchant(
                            prod.merchant_id
                        )
                        if shop_currency:
                            prod.currency = shop_currency
                    if not _creator_featured_visible_product(prod):
                        continue
                    item = _standard_to_shop_product(prod)
                    item["merchant_name"] = merchant_map.get(prod.merchant_id)
                    key = (str(prod.merchant_id), str(item["id"]))
                    if key in seen_keys:
                        continue
                    mapped.append(item)
                except Exception:
                    # Fallback: tolerate partially invalid cache rows
                    pid = (
                        product_data.get("id")
                        or product_data.get("product_id")
                        or product_data.get("platform_product_id")
                        or None
                    )
                    title = product_data.get("title") or product_data.get("name") or ""
                    price = product_data.get("price") or product_data.get("compare_at_price") or 0
                    currency = product_data.get("currency") or "USD"
                    if isinstance(merchant_id, str) and merchant_id:
                        try:
                            shop_currency = await _resolve_shopify_currency_for_merchant(merchant_id)
                            if shop_currency:
                                currency = shop_currency
                        except Exception:
                            pass
                    image_url = (
                        product_data.get("image_url")
                        or (product_data.get("images") or [{}])[0].get("src")
                        if isinstance(product_data.get("images"), list)
                        else None
                    )
                    if not _creator_featured_visible_dict(product_data):
                        continue
                    if pid and title and price is not None:
                        key = (str(merchant_id), str(pid))
                        if key in seen_keys:
                            continue
                        mapped.append(
                            {
                                "id": pid,
                                "platform": product_data.get("platform") or product_data.get("source") or "",
                                "merchant_id": merchant_id,
                                "product_id": pid,
                                "title": title,
                                "description": product_data.get("description") or "",
                                "vendor": product_data.get("vendor"),
                                "product_type": product_data.get("product_type"),
                                "tags": product_data.get("tags") or [],
                                "price": price,
                                "compare_at_price": product_data.get("compare_at_price"),
                                "currency": currency,
                                "inventory_quantity": product_data.get("inventory_quantity") or 0,
                                "in_stock": bool(product_data.get("inventory_quantity", 0) > 0)
                                if product_data.get("inventory_quantity") is not None
                                else True,
                                "sku": product_data.get("sku") or "",
                                "barcode": product_data.get("barcode"),
                                "image_url": image_url,
                                "images": product_data.get("images") or [],
                                "variants": product_data.get("variants") or [],
                                "status": product_data.get("status") or "active",
                                "published_at": product_data.get("published_at"),
                                "created_at": product_data.get("created_at"),
                                "updated_at": product_data.get("updated_at"),
                                "data_completeness_score": product_data.get("data_completeness_score"),
                                "platform_metadata": product_data.get("platform_metadata"),
                                "orderable": product_data.get("orderable", True),
                                "merchant_name": merchant_map.get(merchant_id),
                            }
                        )

        # Last resort: fetch from merchants if cache is still empty. For
        # creator-agent surfaces we prefer a cache-only view so that the
        # Featured grid can reflect the broader catalog instead of being
        # constrained by realtime API limits.
        if not mapped and merchant_map:
            source = "live_merchant_fallback"
            per_merchant = min(max(limit * 2, 10), 200)
            for mid, name in merchant_map.items():
                try:
                    products, _src, _err = await get_products_hybrid(
                        merchant_id=mid,
                        limit=per_merchant,
                        agent_id="shopping_ai_multi_live",
                        background_tasks=background_tasks,
                        force_cache_only=True,
                    )
                    shop_currency = await _resolve_shopify_currency_for_merchant(mid)
                    for p in products:
                        if not _creator_featured_visible_product(p):
                            continue
                        if shop_currency and (p.platform or "").lower() == "shopify":
                            p.currency = shop_currency
                        item = _standard_to_shop_product(p)
                        item["merchant_name"] = name
                        mapped.append(item)
                except Exception:
                    continue

        if external_seed_wrappers:
            offer_keys, internal_ids = _collect_internal_offer_keys(mapped)
            external_seed_wrappers = _filter_external_seed_wrappers(
                external_seed_wrappers,
                offer_keys,
                internal_ids,
            )
            if external_seed_wrappers:
                external_products = [w["product"] for w in external_seed_wrappers]
                mapped = external_products + mapped

        if strict_serving_mode:
            mapped = _attach_eligible_serving_fields_to_items(
                mapped,
                commerce_surface=commerce_surface,
            )

        start_idx = (page - 1) * limit
        page_items = mapped[start_idx : start_idx + limit]
        return _maybe_attach_eval_debug(
            {
                "products": page_items,
                "total": len(mapped),
                "page": page,
                "page_size": len(page_items),
                "reply": reply_text,
                "metadata": {
                    "query_source": source,
                    "fetched_at": datetime.utcnow().isoformat(),
                    "merchants_searched": len(merchant_map),
                    "creator_id": creator_id,
                    "creator_name": creator_name,
                    **(
                        {
                            "commerce_surface": commerce_surface,
                            "serving_mode": "eligible_only",
                        }
                        if strict_serving_mode
                        else {}
                    ),
                },
            },
            rewritten_query=q_ascii,
        )

    # How many products to fetch per merchant (before global filtering/pagination)
    # Keep per-merchant payload small to bound latency; the cross-merchant cache
    # recall query below provides additional coverage for query-specific matches.
    per_merchant_limit = min(max(limit + 2, 12), 60)
    target_candidate_count = min(max(limit * max(page, 1) * 2, 80), 500)

    # Merchant fan-out guardrail:
    # - `find_products_multi` is primarily cache-driven, so scanning every merchant
    #   on each request creates long-tail latency spikes with little recall benefit.
    # - Keep a bounded merchant slice and fetch in parallel.
    merchant_items = list(merchant_map.items()) if base_merchant_fanout_enabled else []
    max_merchants_to_scan = (
        MULTI_SEARCH_MERCHANT_SCAN_LIMIT_CREATOR
        if is_creator_surface
        else MULTI_SEARCH_MERCHANT_SCAN_LIMIT
    )
    if max_merchants_to_scan > 0 and len(merchant_items) > max_merchants_to_scan:
        merchant_items = merchant_items[:max_merchants_to_scan]
    merchants_scanned = len(merchant_items)

    # Collect products as (StandardProduct, merchant_name) tuples.
    merchant_products: list[tuple[StandardProduct, str]] = []
    seen_merchant_product_keys: set[tuple[str, str]] = set()

    def _append_merchant_candidate(
        product: StandardProduct,
        merchant_name: str,
        merchant_id_hint: Optional[str] = None,
    ) -> None:
        pid = str(product.product_id or product.id or "").strip()
        mid = str(product.merchant_id or merchant_id_hint or "").strip()
        if pid and mid:
            key = (mid, pid)
            if key in seen_merchant_product_keys:
                return
            seen_merchant_product_keys.add(key)
        merchant_products.append((product, merchant_name))

    merchant_ids_for_search = [mid for mid, _ in merchant_items]
    if (
        not merchant_ids_for_search
        and is_shopping_surface
        and q
        and merchant_map
    ):
        if (
            strict_serving_mode
            or active_visible_category_intents
            or active_visible_attribute_intents
            or active_visible_option_intents
            or active_ingredient_intents
            or active_unsupported_beauty_category_labels
            or query_semantic_class == "beauty"
        ):
            merchant_ids_for_search = list(merchant_map.keys())
            expanded_shopping_beauty_prefetch = not strict_serving_mode
        else:
            merchant_ids_for_search = list(merchant_map.keys())[
                : max(1, int(MULTI_SEARCH_SHOPPING_FAST_MERCHANT_SEED_LIMIT))
            ]

    # Fast path: perform one cache-wide SQL search across eligible merchants first.
    # This avoids N-per-merchant round trips in the common non-empty query path.
    if merchant_ids_for_search and q:
        try:
            cache_terms: List[str] = []
            if q_tokens:
                cache_terms.extend(q_tokens[:8])
            if not cache_terms and q_ascii and len(q_ascii) >= 2:
                cache_terms.append(q_ascii)
            cache_terms = [t for t in cache_terms if t]

            if cache_terms:
                cache_limit = min(max(target_candidate_count * 3, 120), 1200)
                where_clauses: List[str] = []
                params: Dict[str, Any] = {
                    "merchant_ids": merchant_ids_for_search,
                    "cache_limit": cache_limit,
                }
                for idx, term in enumerate(cache_terms):
                    key = f"like_{idx}"
                    params[key] = f"%{term.lower()}%"
                    where_clauses.append(
                        "("
                        "LOWER(COALESCE(product_data->>'title','')) LIKE :" + key
                        + " OR LOWER(COALESCE(product_data->>'description','')) LIKE :" + key
                        + " OR LOWER(COALESCE(product_data->>'product_type','')) LIKE :" + key
                        + " OR LOWER(COALESCE(product_data->>'vendor','')) LIKE :" + key
                        + " OR LOWER(COALESCE(product_data->>'sku','')) LIKE :" + key
                        + ")"
                    )
                    if sku_like_query and (
                        (not is_shopping_surface) or MULTI_SEARCH_SHOPPING_ENABLE_SKU_JSON_SCAN
                    ):
                        where_clauses.append("LOWER(CAST(product_data AS TEXT)) LIKE :" + key)

                rows = await database.fetch_all(
                    """
                    SELECT merchant_id, product_data
                    FROM products_cache
                    WHERE (expires_at IS NULL OR expires_at > NOW())
                      AND merchant_id = ANY(:merchant_ids)
                      AND ("""
                    + " OR ".join(where_clauses)
                    + """)
                    ORDER BY cached_at DESC
                    LIMIT :cache_limit
                    """,
                    params,
                )
                rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="multi_recall")  # ADR-033 P4

                for row in rows:
                    mid, product_data = _products_cache_row_candidate(row)
                    if not mid or product_data is None:
                        continue
                    try:
                        prod = StandardProduct(**product_data)
                        prod.merchant_id = prod.merchant_id or mid
                        _append_merchant_candidate(prod, merchant_map.get(mid, ""), mid)
                    except Exception:
                        continue
        except Exception as e:
            logger.warning(
                "multi.cross_merchant_cache_prefetch.failed",
                extra={"query": q, "error": str(e)},
            )

    # Slow path fallback: if cache prefetch is not enough, pull per-merchant pools.
    if merchant_items and len(merchant_products) < target_candidate_count:
        semaphore = asyncio.Semaphore(max(1, MULTI_SEARCH_MERCHANT_CONCURRENCY))

        async def _fetch_multi_candidates_for_merchant(
            mid: str,
            name: str,
        ) -> list[tuple[StandardProduct, str, str]]:
            async with semaphore:
                try:
                    products, _source, _error = await asyncio.wait_for(
                        get_products_hybrid(
                            merchant_id=mid,
                            limit=per_merchant_limit,
                            agent_id="shopping_ai_multi",
                            background_tasks=background_tasks,
                            force_cache_only=force_cache_only,
                        ),
                        timeout=MULTI_SEARCH_MERCHANT_FETCH_TIMEOUT_SECONDS,
                    )
                except Exception:
                    return []

                shop_currency = _get_cached_merchant_shopify_currency(mid)
                out: list[tuple[StandardProduct, str, str]] = []
                for p in products:
                    if shop_currency and (p.platform or "").lower() == "shopify":
                        p.currency = shop_currency
                    out.append((p, name, mid))
                return out

        gathered = await asyncio.gather(
            *[_fetch_multi_candidates_for_merchant(mid, name) for mid, name in merchant_items],
            return_exceptions=True,
        )
        for chunk in gathered:
            if not isinstance(chunk, list):
                continue
            for prod, name, mid in chunk:
                _append_merchant_candidate(prod, name, mid)

    # Recall boost: when the user asks a specific query (e.g. a character name),
    # searching only a small "top-N" slice per merchant can miss relevant items.
    # Pull additional candidates directly from products_cache using cheap text matching.
    if merchant_map and (
        not is_shopping_surface
        or MULTI_SEARCH_SHOPPING_ENABLE_RECALL_BOOST
        or (non_strict_beauty_text_recall_enabled and q and not merchant_products)
    ):
        try:
            anchor_terms: List[str] = []
            if "labubu" in q_ascii:
                anchor_terms = ["labubu"]
            elif q_tokens:
                informative_tokens = [
                    t
                    for t in q_tokens
                    if len(t) >= 3 and t not in query_stopwords
                ]
                anchor_terms = informative_tokens[:3] if informative_tokens else q_tokens[:1]
            elif len(q_compact) >= 4:
                anchor_terms = [q_compact]

            if anchor_terms:
                # Pull a bounded recent slice using indexed columns and do
                # token matching in-memory. This avoids expensive JSON LIKE
                # scans that can trigger long-tail DB latency.
                if is_shopping_surface:
                    cache_scan_limit = min(max(limit * max(page, 1) * 30, 240), 1500)
                    recall_timeout_seconds = float(MULTI_SEARCH_SHOPPING_RECALL_QUERY_TIMEOUT_SECONDS)
                else:
                    cache_scan_limit = min(max(limit * max(page, 1) * 80, 600), 5000)
                    recall_timeout_seconds = float(MULTI_SEARCH_RECALL_QUERY_TIMEOUT_SECONDS)
                rows = await asyncio.wait_for(
                    database.fetch_all(
                        """
                        SELECT merchant_id, product_data
                        FROM products_cache
                        WHERE (expires_at IS NULL OR expires_at > NOW())
                          AND merchant_id = ANY(:merchant_ids)
                        ORDER BY cached_at DESC
                        LIMIT :cache_limit
                        """,
                        {
                            "merchant_ids": list(merchant_map.keys()),
                            "cache_limit": cache_scan_limit,
                        },
                    ),
                    timeout=recall_timeout_seconds,
                )
                rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="multi_recall")  # ADR-033 P4

                anchor_compacts = [
                    re.sub(r"[^a-z0-9]+", "", str(t or "").lower())
                    for t in anchor_terms
                    if str(t or "").strip()
                ]
                anchor_compacts = [t for t in anchor_compacts if t]

                def _recall_row_matches(data: Dict[str, Any]) -> bool:
                    title = str(data.get("title") or "").lower()
                    desc = str(data.get("description") or "").lower()
                    ptype = str(data.get("product_type") or "").lower()
                    sku = str(data.get("sku") or "").lower()
                    blob = " ".join([title, desc, ptype, sku])
                    blob_compact = re.sub(r"[^a-z0-9]+", "", blob)

                    for term in anchor_terms:
                        tt = str(term or "").lower().strip()
                        if tt and tt in blob:
                            return True
                    for compact in anchor_compacts:
                        if compact and compact in blob_compact:
                            return True

                    if sku_like_query:
                        json_blob = str(data).lower()
                        for term in anchor_terms:
                            tt = str(term or "").lower().strip()
                            if tt and tt in json_blob:
                                return True

                    return False

                for row in rows:
                    mid, product_data = _products_cache_row_candidate(row)
                    if not mid or product_data is None:
                        continue
                    if not _recall_row_matches(product_data):
                        continue
                    try:
                        prod = StandardProduct(**product_data)
                        prod.merchant_id = prod.merchant_id or mid
                        _append_merchant_candidate(prod, merchant_map.get(mid, ""), mid)
                    except Exception:
                        continue
        except Exception as e:
            logger.warning(
                "multi.cache_query_boost.failed",
                extra={"query": q, "error": str(e)},
            )

    strict_live_query_fallback_used = False
    beauty_live_query_fallback_used = False
    if (
        strict_serving_mode
        and is_shopping_surface
        and q
        and merchant_map
        and not merchant_products
    ):
        strict_live_query_fallback_used = True
        fallback_merchant_items = list(merchant_map.items())
        merchants_scanned = max(merchants_scanned, len(fallback_merchant_items))
        semaphore = asyncio.Semaphore(max(1, MULTI_SEARCH_MERCHANT_CONCURRENCY))

        async def _fetch_strict_query_fallback_candidates(
            mid: str,
            name: str,
        ) -> list[tuple[StandardProduct, str, str]]:
            async with semaphore:
                try:
                    products, _source, _error = await asyncio.wait_for(
                        get_products_hybrid(
                            merchant_id=mid,
                            limit=per_merchant_limit,
                            agent_id="shopping_ai_multi_strict_query_fallback",
                            background_tasks=background_tasks,
                            force_cache_only=True,
                        ),
                        timeout=MULTI_SEARCH_MERCHANT_FETCH_TIMEOUT_SECONDS,
                    )
                except Exception:
                    return []

                shop_currency = _get_cached_merchant_shopify_currency(mid)
                out: list[tuple[StandardProduct, str, str]] = []
                for p in products:
                    if shop_currency and (p.platform or "").lower() == "shopify":
                        p.currency = shop_currency
                    out.append((p, name, mid))
                return out

        gathered = await asyncio.gather(
            *[
                _fetch_strict_query_fallback_candidates(mid, name)
                for mid, name in fallback_merchant_items
            ],
            return_exceptions=True,
        )
        for chunk in gathered:
            if not isinstance(chunk, list):
                continue
            for prod, name, mid in chunk:
                _append_merchant_candidate(prod, name, mid)

    if (
        not strict_serving_mode
        and non_strict_beauty_text_recall_enabled
        and is_shopping_surface
        and q
        and merchant_map
        and not merchant_products
    ):
        beauty_live_query_fallback_used = True
        fallback_merchant_items = list(merchant_map.items())
        if max_merchants_to_scan > 0 and len(fallback_merchant_items) > max_merchants_to_scan:
            fallback_merchant_items = fallback_merchant_items[:max_merchants_to_scan]
        merchants_scanned = max(merchants_scanned, len(fallback_merchant_items))
        semaphore = asyncio.Semaphore(max(1, MULTI_SEARCH_MERCHANT_CONCURRENCY))

        async def _fetch_beauty_query_fallback_candidates(
            mid: str,
            name: str,
        ) -> list[tuple[StandardProduct, str, str]]:
            async with semaphore:
                try:
                    products, _source, _error = await asyncio.wait_for(
                        get_products_hybrid(
                            merchant_id=mid,
                            limit=per_merchant_limit,
                            agent_id="shopping_ai_multi_beauty_query_fallback",
                            background_tasks=background_tasks,
                            force_cache_only=force_cache_only,
                        ),
                        timeout=MULTI_SEARCH_MERCHANT_FETCH_TIMEOUT_SECONDS,
                    )
                except Exception:
                    return []

                shop_currency = _get_cached_merchant_shopify_currency(mid)
                out: list[tuple[StandardProduct, str, str]] = []
                for p in products:
                    if shop_currency and (p.platform or "").lower() == "shopify":
                        p.currency = shop_currency
                    out.append((p, name, mid))
                return out

        gathered = await asyncio.gather(
            *[
                _fetch_beauty_query_fallback_candidates(mid, name)
                for mid, name in fallback_merchant_items
            ],
            return_exceptions=True,
        )
        for chunk in gathered:
            if not isinstance(chunk, list):
                continue
            for prod, name, mid in chunk:
                _append_merchant_candidate(prod, name, mid)

    if (
        strict_serving_mode
        and commerce_surface == "agent_api"
        and active_ingredient_intents
        and external_seed_wrappers
    ):
        for wrapper in external_seed_wrappers:
            filter_product = wrapper.get("filter_product")
            if not isinstance(filter_product, StandardProduct):
                continue
            filter_product_id = str(filter_product.product_id or filter_product.id or "").strip()
            if not filter_product_id:
                continue
            strict_external_output_by_product_id[filter_product_id] = dict(wrapper.get("product") or {})
            merchant_products.append(
                (
                    filter_product,
                    str(wrapper.get("merchant_name") or ""),
                )
            )

    # In-memory filtering and simple relevance scoring (reuse Agent API logic)
    filtered_products: list[dict[str, Any]] = []
    ingredient_candidate_breakdown = {
        "eligible_total": 0,
        "eligible_internal": 0,
        "eligible_external_seed": 0,
        "precision_passed_total": 0,
        "precision_passed_internal": 0,
        "precision_passed_external_seed": 0,
    }
    ingredient_rejected_reason_summary: Dict[str, int] = {}
    non_strict_beauty_text_recall_used = False
    generic_default_precision_filtered_count = 0
    beauty_pet_noise_filtered_count = 0
    beauty_apparel_noise_filtered_count = 0

    for product, merchant_name in merchant_products:
        if (
            strict_serving_mode
            and active_unsupported_beauty_category_labels
            and not (
                active_visible_category_intents or active_ingredient_intents
            )
        ):
            continue
        if (
            strict_serving_mode
            and requires_explicit_shade_query
            and not has_active_shade_option_intent
        ):
            continue
        # Visibility: only surface sellable products to the agent front-end.
        if not _is_product_sellable(product):
            continue

        # Price filter
        product_currency = str(product.currency or "").strip().upper()
        budget_allowed, budget_diagnostics = await _budget_allows_price(
            price_amount=product.price,
            price_currency=product_currency,
            budget_currency=budget_currency,
            price_min=effective_price_min,
            price_max=effective_price_max,
        )
        if not budget_allowed:
            if budget_diagnostics.get("budget_fx_unresolved"):
                budget_fx_unresolved = True
                budget_fx_candidate_currency = str(
                    budget_diagnostics.get("budget_candidate_currency") or budget_fx_candidate_currency or ""
                ).upper() or budget_fx_candidate_currency
            continue
        if budget_diagnostics.get("budget_fx_applied"):
            budget_fx_applied = True
            budget_fx_rate = _coerce_float(budget_diagnostics.get("budget_fx_rate"))
            budget_fx_source = str(budget_diagnostics.get("budget_fx_source") or "").strip() or budget_fx_source
            budget_fx_candidate_currency = str(
                budget_diagnostics.get("budget_candidate_currency") or budget_fx_candidate_currency or ""
            ).upper() or budget_fx_candidate_currency

        # Category filter
        if filters.category:
            cat = filters.category.lower()
            product_category = (product.product_type or "").lower()
            if cat not in product_category:
                continue

        # In-stock filter (best-effort)
        if filters.in_stock_only:
            in_stock_flag = getattr(product, "in_stock", None)
            inventory_qty = product.inventory_quantity or 0
            if in_stock_flag is False or (in_stock_flag is None and inventory_qty <= 0):
                continue

        # Explicit exclusion / inclusion based on user constraints.
        blob_for_filters = " ".join(
            [
                (product.title or "").lower(),
                (product.description or "").lower(),
                (product.product_type or "").lower(),
                " ".join(getattr(product, "tags", None) or []),
                (getattr(product, "sku", None) or "").lower(),
                " ".join(
                    [
                        str(getattr(v, "sku", "")).lower()
                        for v in (getattr(product, "variants", None) or [])
                        if getattr(v, "sku", None)
                    ]
                ),
            ]
        )
        blob_for_filters_ascii = _strip_accents(blob_for_filters)
        pet_accessory_markers = [
            "harness",
            "harnesses",
            "leash",
            "leashes",
            "collar",
            "collars",
            "lead",
            "leads",
        ]
        pet_subject_markers = [
            "dog",
            "dogs",
            "cat",
            "cats",
            "pet",
            "pets",
            "puppy",
            "puppies",
            "kitten",
            "kittens",
        ]
        beauty_apparel_noise_markers = [
            "sleepwear",
            "nightdress",
            "nightgown",
            "lingerie",
            "underwear",
            "bralette",
            "bra",
            "panties",
            "panty",
            "briefs",
            "thong",
            "deep v",
            "deep-v",
            "robe",
            "slip dress",
            "slipdress",
        ]
        pet_accessory_blob = " ".join(
            [
                (product.title or "").lower(),
                (product.product_type or "").lower(),
            ]
        ).strip()
        # title/type/tags ONLY (no description) — the precise blob for strict-surface
        # category/attribute text recall.
        title_type_tag_blob = " ".join(
            [
                (product.title or "").lower(),
                (product.product_type or "").lower(),
                " ".join(str(tag).lower() for tag in (getattr(product, "tags", None) or []) if tag),
            ]
        ).strip()
        if non_strict_beauty_text_recall_enabled:
            beauty_text_blob = blob_for_filters
        elif beauty_category_text_recall_enabled:
            beauty_text_blob = title_type_tag_blob
        else:
            beauty_text_blob = pet_accessory_blob
        visible_attribute_blob = title_type_tag_blob
        if non_strict_beauty_text_recall_enabled:
            visible_attribute_blob = beauty_text_blob
        product_visible_attributes = _normalize_product_visible_attributes(product)
        product_ingredient_ids = _normalize_product_ingredient_ids(product)
        structured_visible_option_labels = _collect_product_visible_option_labels(product)
        matched_visible_attributes: Dict[str, List[str]] = {}
        visible_option_blob = " ".join(
            [
                str(getattr(variant, "title", "") or "").lower()
                + " "
                + " ".join(
                    [
                        str(name).lower(),
                        str(value).lower(),
                    ]
                )
                for variant in (getattr(product, "variants", None) or [])
                for name, value in ((getattr(variant, "options", None) or {}) or {}).items()
            ]
        ).strip()
        visible_category_blob = pet_accessory_blob
        has_pet_accessory_marker = any(tok in pet_accessory_blob for tok in pet_accessory_markers)
        has_pet_subject_marker = any(tok in pet_accessory_blob for tok in pet_subject_markers)

        if pet_accessory_intent_query and not has_pet_accessory_marker:
            continue
        if query_semantic_class == "beauty" and not pet_accessory_intent_query and has_pet_subject_marker:
            beauty_pet_noise_filtered_count += 1
            continue
        if (
            query_semantic_class == "beauty"
            and any(tok in blob_for_filters_ascii for tok in beauty_apparel_noise_markers)
        ):
            beauty_apparel_noise_filtered_count += 1
            continue

        matched_visible_category_labels = []
        for group in active_visible_category_intents:
            label = str(group["label"])
            visible_attribute_bucket = str(group.get("visible_attribute_bucket") or "").strip()
            structured_match = False
            matched = False
            if visible_attribute_bucket:
                structured_match = _product_visible_attribute_label_matches(
                    product_visible_attributes,
                    bucket=visible_attribute_bucket,
                    label=label,
                )
                matched = structured_match
                if structured_match:
                    _record_matched_visible_attribute(
                        matched_visible_attributes,
                        bucket=visible_attribute_bucket,
                        label=label,
                    )
                if (
                    not matched
                    and (non_strict_beauty_text_recall_enabled or beauty_category_text_recall_enabled)
                ):
                    matched = _normalized_intent_terms_match(beauty_text_blob, list(group["product_terms"]))
            elif not matched:
                matched = _normalized_intent_terms_match(pet_accessory_blob, list(group["product_terms"]))
            if matched:
                if matched and not structured_match and (non_strict_beauty_text_recall_enabled or beauty_category_text_recall_enabled):
                    non_strict_beauty_text_recall_used = True
                matched_visible_category_labels.append(label)
        if active_visible_category_intents and not matched_visible_category_labels:
            continue
        matched_visible_attribute_labels = []
        for group in active_visible_attribute_intents:
            label = str(group["label"])
            visible_attribute_bucket = str(group.get("visible_attribute_bucket") or "").strip()
            structured_match = False
            matched = False
            if visible_attribute_bucket:
                structured_match = _product_visible_attribute_label_matches(
                    product_visible_attributes,
                    bucket=visible_attribute_bucket,
                    label=label,
                )
                matched = structured_match
                if structured_match:
                    _record_matched_visible_attribute(
                        matched_visible_attributes,
                        bucket=visible_attribute_bucket,
                        label=label,
                    )
                if (
                    not matched
                    and (non_strict_beauty_text_recall_enabled or beauty_category_text_recall_enabled)
                ):
                    matched = _normalized_intent_terms_match(visible_attribute_blob, list(group["product_terms"]))
            elif not matched:
                matched = _normalized_intent_terms_match(visible_attribute_blob, list(group["product_terms"]))
            if matched:
                if matched and not structured_match and (non_strict_beauty_text_recall_enabled or beauty_category_text_recall_enabled):
                    non_strict_beauty_text_recall_used = True
                matched_visible_attribute_labels.append(label)
        if active_visible_attribute_intents and (
            len(matched_visible_attribute_labels) < len(active_visible_attribute_intents)
        ):
            continue
        matched_visible_option_labels = []
        for group in active_visible_option_intents:
            label = str(group["label"])
            structured_match = label in structured_visible_option_labels
            fallback_match = False
            if not structured_match and not bool(group.get("structured_only")):
                fallback_match = _normalized_intent_terms_match(visible_option_blob, list(group["product_terms"]))
            if structured_match or fallback_match:
                matched_visible_option_labels.append(label)
        if active_visible_option_intents and len(matched_visible_option_labels) < len(active_visible_option_intents):
            continue
        matched_ingredient_ids = []
        matched_ingredient_labels = []
        candidate_source = (
            "external_seed"
            if str(getattr(product, "product_id", None) or getattr(product, "id", None) or "").strip()
            in strict_external_output_by_product_id
            else "internal"
        )
        if active_ingredient_intents:
            product_skin_care_categories = {
                label
                for label in product_visible_attributes.get("product_category", [])
                if label in _SKINCARE_INGREDIENT_CATEGORY_LABELS
            }
            category_anchor_blob = (
                blob_for_filters
                if (non_strict_beauty_text_recall_enabled or beauty_ingredient_text_recall_enabled)
                else pet_accessory_blob
            )
            if not product_skin_care_categories:
                for label in _SKINCARE_INGREDIENT_CATEGORY_LABELS:
                    if _normalized_intent_term_match(category_anchor_blob, label):
                        product_skin_care_categories.add(label)
            if not product_skin_care_categories:
                continue
            for group in active_ingredient_intents:
                ingredient_id = str(group.get("ingredient_id") or "").strip()
                if not ingredient_id:
                    continue
                matched = ingredient_id in product_ingredient_ids
                if (
                    not matched
                    and beauty_ingredient_text_recall_enabled
                    and _ingredient_alias_matches_text(blob_for_filters, ingredient_id)
                ):
                    matched = True
                    non_strict_beauty_text_recall_used = True
                if matched:
                    matched_ingredient_ids.append(ingredient_id)
                    matched_ingredient_labels.append(str(group.get("display_name") or ingredient_id))
            if len(matched_ingredient_ids) < len(active_ingredient_intents):
                continue
            ingredient_candidate_breakdown["eligible_total"] += 1
            ingredient_candidate_breakdown[
                "eligible_external_seed" if candidate_source == "external_seed" else "eligible_internal"
            ] += 1
            if strict_serving_mode:
                precision_eval = _evaluate_strict_ingredient_candidate_precision(
                    product,
                    product_visible_attributes=product_visible_attributes,
                    active_ingredient_intents=active_ingredient_intents,
                    candidate_source=candidate_source,
                )
                if not precision_eval.get("passed"):
                    rejected_reason = str(
                        (precision_eval.get("summary") or {}).get("rejected_reason") or "precision_rejected"
                    ).strip() or "precision_rejected"
                    ingredient_rejected_reason_summary[rejected_reason] = (
                        ingredient_rejected_reason_summary.get(rejected_reason, 0) + 1
                    )
                    continue
            ingredient_candidate_breakdown["precision_passed_total"] += 1
            ingredient_candidate_breakdown[
                "precision_passed_external_seed"
                if candidate_source == "external_seed"
                else "precision_passed_internal"
            ] += 1

        if exclude_lingerie or exclude_hoodies or exclude_joggers or exclude_underwear:
            if exclude_lingerie:
                lingerie_tokens = [
                    "lingerie",
                    "lenceria",
                    "lencer\u00eda",
                    "underwear",
                    "bra",
                    "panties",
                    "ropa interior",
                    "sujetador",
                    "bragas",
                ]
                if any(tok in blob_for_filters for tok in lingerie_tokens):
                    continue
            if exclude_hoodies:
                hoodie_tokens = [
                    "hoodie",
                    "hoodies",
                    "sweatshirt",
                    "sudadera",
                ]
                if any(tok in blob_for_filters for tok in hoodie_tokens):
                    continue
            if exclude_joggers:
                jogger_tokens = [
                    "joggers",
                    "jogger",
                    "pantalones jogger",
                ]
                if any(tok in blob_for_filters for tok in jogger_tokens):
                    continue
            if exclude_underwear:
                underwear_tokens = [
                    "underwear",
                    "panties",
                    "panty",
                    "briefs",
                    "thong",
                    "ropa interior",
                    "calzoncillos",
                    "bragas",
                ]
                if any(tok in blob_for_filters for tok in underwear_tokens):
                    continue

        # "Only hoodie" constraint from outerwear preferences: if set,
        # keep only hoodie-like products in the pool.
        if only_hoodies:
            hoodie_markers = [
                "hoodie",
                "hoodies",
                "sweatshirt",
                "sudadera",
            ]
            if not any(tok in blob_for_filters for tok in hoodie_markers):
                continue

        # Beauty preference exclusions: when exclude_tags are present, drop
        # products whose text contains those markers (best-effort).
        if beauty_exclude_tags and query_semantic_class != "fragrance":
            if any(tag in blob_for_filters_ascii for tag in beauty_exclude_tags):
                continue

        if generic_default_precision_gate_enabled:
            precision_eval = _evaluate_generic_default_precision_gate(
                query=q_ascii,
                product=product,
            )
            if precision_eval.get("applied") and not precision_eval.get("passed"):
                generic_default_precision_filtered_count += 1
                continue

        if only_skirts:
            skirt_tokens = [
                "skirt",
                "skirts",
                "falda",
                "faldas",
            ]
            if not any(tok in blob_for_filters for tok in skirt_tokens):
                continue

        # Text relevance
        relevance_score = 1.0
        if q_lower:
            title = (product.title or "").lower()
            description = (product.description or "").lower()
            product_type = (product.product_type or "").lower()
            sku = (getattr(product, "sku", None) or "").lower()
            variant_skus = []
            try:
                for v in getattr(product, "variants", None) or []:
                    vs = getattr(v, "sku", None)
                    if vs:
                        variant_skus.append(str(vs).lower())
            except Exception:
                variant_skus = []
            blob = " ".join([title, description, product_type, sku, " ".join(variant_skus)]).strip()
            blob_compact = re.sub(r"[^a-z0-9]+", "", blob)
            q_compact = re.sub(r"[^a-z0-9]+", "", q_lower)

            # Detect tee intent, including Spanish tee synonyms (camiseta/playera).
            tee_intent = bool(
                q_compact == "tee"
                or "tshirt" in q_compact
                or re.search(r"\btees?\b", q_lower)
                or re.search(r"\bt\s*-?\s*shirts?\b", q_lower)
                or "t恤" in q_lower
                or "t 恤" in q_lower
                or "camiseta" in q_lower
                or "camisetas" in q_lower
                or "playera" in q_lower
                or "playeras" in q_lower
            )

            if tee_intent:
                has_tee_marker = bool(
                    "tshirt" in blob_compact
                    or re.search(r"\btees?\b", blob)
                    or re.search(r"\bt\s*-?\s*shirts?\b", blob)
                    or "t恤" in blob
                    or "t 恤" in blob
                    or "camiseta" in blob
                    or "camisetas" in blob
                    or "playera" in blob
                    or "playeras" in blob
                )
                if not has_tee_marker:
                    continue

            if q_lower in title:
                relevance_score = 1.0 if q_lower == title else 0.9
            elif q_lower in description:
                relevance_score = 0.7
            elif q_compact and len(q_compact) >= 4 and q_compact in blob_compact:
                # Handle queries like "t-shirt" vs "tshirt" or "te e" vs "tee"
                relevance_score = 0.8
            else:
                # Token-based matching with short-token guard (prevents "te e" -> ["te","e"] over-matching).
                query_terms = _filter_relevance_terms(_tokenize(q_ascii))

                if not query_terms and q_compact and len(q_compact) > 2:
                    query_terms = [q_compact]

                if tee_intent:
                    for t in ("tee", "tshirt", "t-shirt", "camiseta", "camisetas", "playera", "playeras"):
                        if t not in query_terms:
                            query_terms.append(t)

                if toys_intent_query:
                    for t in (
                        "toy",
                        "toys",
                        "juguete",
                        "juguetes",
                        "doll",
                        "dolls",
                        "plush",
                        "plushie",
                        "peluche",
                        "figure",
                        "figures",
                        "vinyl",
                        "blind",
                        "box",
                        "collectible",
                        "collector",
                        "art",
                        "designer",
                        "labubu",
                    ):
                        if t not in query_terms:
                            query_terms.append(t)

                if not query_terms:
                    continue

                matches = sum(
                    1
                    for term in query_terms
                    if term and (term in blob or term in blob_compact)
                )
                if matches == 0:
                    continue
                relevance_score = 0.5 + (matches / len(query_terms)) * 0.3

        # User intent boost based on history and recency
        pid = str(product.product_id or product.id or "")
        history_boost = 0.0
        if pid and pid in history_product_ids:
            history_boost += 0.6
        if history_terms:
            blob = " ".join(
                [
                    (product.title or "").lower(),
                    (product.description or "").lower(),
                    (product.product_type or "").lower(),
                ]
            )
            matched_terms = sum(1 for term in history_terms if term and term in blob)
            if matched_terms:
                history_boost += min(0.5, matched_terms * 0.1)

        relevance_score += history_boost

        # Lingerie / toys intent boosts: if the user explicitly asks for these,
        # gently boost matching products so they are more likely to surface.
        if lingerie_intent_query:
            lingerie_tokens = [
                "lingerie",
                "lenceria",
                "lencer\u00eda",
                "underwear",
                "ropa interior",
            ]
            if any(tok in blob_for_filters_ascii for tok in lingerie_tokens):
                relevance_score += 0.4

        if toys_intent_query:
            # Keep underwear/lingerie out of toy queries unless the user explicitly asked for lingerie.
            underwear_tokens_for_flags = [
                "lingerie",
                "underwear",
                "bra",
                "panties",
                "panty",
                "briefs",
                "thong",
                "sleepwear",
                "night dress",
                "nightdress",
                "nightgown",
                "sexy",
                "lace",
                "push-up",
                "push up",
                "backless",
                "ropa interior",
                "sujetador",
                "bragas",
                "calzoncillos",
            ]
            is_underwear_like = any(tok in blob_for_filters_ascii for tok in underwear_tokens_for_flags)

            # Character anchors: for queries like "clothes for my Labubu",
            # allow character-matched items as toy-like (but still apply underwear exclusion above).
            character_anchors: List[str] = []
            if "labubu" in q_ascii:
                character_anchors.append("labubu")
            is_character_match = any(a in blob_for_filters_ascii for a in character_anchors) if character_anchors else False

            toys_tokens = [
                "toy",
                "toys",
                "juguete",
                "juguetes",
                "doll",
                "dolls",
                "plush",
                "plushie",
                "peluche",
                "figure",
                "figures",
                "vinyl",
                "blind box",
                "collectible",
                "designer toy",
                "art toy",
            ]
            is_toy_like = any(tok in blob_for_filters_ascii for tok in toys_tokens)
            if not is_toy_like and is_character_match and toy_outfit_intent_query and not lingerie_intent_query:
                is_toy_like = True
            if is_toy_like and is_underwear_like and not lingerie_intent_query:
                is_toy_like = False
            if is_toy_like:
                relevance_score += 0.45

        if pet_accessory_intent_query and has_pet_accessory_marker:
            relevance_score += 0.45
            if pet_subject_intent_query and has_pet_subject_marker:
                relevance_score += 0.15

        if matched_visible_category_labels:
            relevance_score += 0.35
        if matched_visible_attribute_labels:
            relevance_score += min(0.3, 0.12 * len(matched_visible_attribute_labels))
        if matched_visible_option_labels:
            relevance_score += min(0.2, 0.1 * len(matched_visible_option_labels))
        if matched_ingredient_ids:
            relevance_score += min(0.25, 0.12 * len(matched_ingredient_ids))

        filtered_products.append(
            {
                "product": product,
                "merchant_name": merchant_name,
                "relevance_score": relevance_score,
                "candidate_score": relevance_score,
                "candidate_source": candidate_source,
                "source_boost": 0.08 if candidate_source != "external_seed" else 0.0,
                "quality_penalties": {},
                "quality_penalties_total": 0.0,
                "price_tie_break": getattr(product, "price", None),
                "is_toy_like": is_toy_like if toys_intent_query else False,
                "matched_visible_category_labels": list(matched_visible_category_labels),
                "matched_visible_attribute_labels": list(matched_visible_attribute_labels),
                "matched_visible_option_labels": list(matched_visible_option_labels),
                "matched_ingredient_ids": list(matched_ingredient_ids),
                "matched_ingredient_labels": list(matched_ingredient_labels),
                "matched_visible_attributes": matched_visible_attributes,
            }
        )

    if external_seed_wrappers and not strict_serving_mode:
        internal_products = []
        for wrapper in filtered_products:
            product_item = wrapper.get("product") if isinstance(wrapper, dict) else None
            if isinstance(product_item, (StandardProduct, dict)):
                internal_products.append(product_item)
        offer_keys, internal_ids = _collect_internal_offer_keys(internal_products)
        external_seed_wrappers = _filter_external_seed_wrappers(
            external_seed_wrappers,
            offer_keys,
            internal_ids,
        )
        if external_seed_wrappers:
            filtered_products.extend(external_seed_wrappers)

    if toys_intent_query:
        toy_candidates = [p for p in filtered_products if p.get("is_toy_like")]
        filtered_products = toy_candidates if toy_candidates else []

    def _candidate_sort_key(item: Dict[str, Any]) -> tuple[float, int, float]:
        try:
            candidate_score = float(
                item.get("candidate_score")
                if item.get("candidate_score") is not None
                else item.get("relevance_score") or 0.0
            )
        except Exception:
            candidate_score = 0.0
        try:
            source_boost = float(item.get("source_boost") or 0.0)
        except Exception:
            source_boost = 0.0
        raw_source_order = item.get("source_order")
        try:
            source_order = int(raw_source_order) if raw_source_order is not None else 999999
        except Exception:
            source_order = 999999
        price_tie_break = item.get("price_tie_break")
        try:
            normalized_price = float(price_tie_break) if price_tie_break is not None else 999999.0
        except Exception:
            normalized_price = 999999.0
        return (-(candidate_score + source_boost), source_order, normalized_price)

    # Sort by canonical ranking contract.
    filtered_products.sort(
        key=_candidate_sort_key
    )

    external_filtered_count = sum(
        1 for item in filtered_products if item.get("candidate_source") == "external_seed"
    )
    internal_filtered_count = max(0, len(filtered_products) - external_filtered_count)
    total = len(filtered_products)
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit
    page_items = filtered_products[start_idx:end_idx]

    # Map to Shopping contract; inject merchant_id into result
    out_products = []
    matched_visible_category_summary: List[str] = []
    matched_visible_attribute_summary: List[str] = []
    matched_visible_option_summary: List[str] = []
    matched_ingredient_id_summary: List[str] = []
    matched_ingredient_label_summary: List[str] = []
    matched_visible_attributes_summary: Dict[str, List[str]] = {}
    strict_source_breakdown = {
        "internal_count": sum(1 for item in filtered_products if item.get("candidate_source") != "external_seed"),
        "external_seed_count": sum(1 for item in filtered_products if item.get("candidate_source") == "external_seed"),
    }
    for item_wrapper in page_items:
        product_item = item_wrapper.get("product")
        merchant_name = item_wrapper.get("merchant_name")
        strict_external_output = None

        if isinstance(product_item, StandardProduct):
            strict_external_output = strict_external_output_by_product_id.get(
                str(product_item.product_id or product_item.id or "").strip()
            )
            if strict_external_output is not None:
                item = dict(strict_external_output)
            else:
                item = _standard_to_shop_product(product_item)
        elif isinstance(product_item, dict):
            item = dict(product_item)
        else:
            continue

        if strict_serving_mode:
            if item.get("source") == "external_seed":
                item = dict(item)
                item["commerce_surface"] = commerce_surface
            else:
                attached = _attach_eligible_serving_fields(
                    item,
                    product_item,
                    commerce_surface=commerce_surface,
                )
                if attached is None:
                    continue
                item = attached

        if merchant_name and not item.get("merchant_name"):
            item["merchant_name"] = merchant_name
        for label in item_wrapper.get("matched_visible_category_labels") or []:
            label_text = str(label or "").strip()
            if label_text and label_text not in matched_visible_category_summary:
                matched_visible_category_summary.append(label_text)
        for label in item_wrapper.get("matched_visible_attribute_labels") or []:
            label_text = str(label or "").strip()
            if label_text and label_text not in matched_visible_attribute_summary:
                matched_visible_attribute_summary.append(label_text)
        for label in item_wrapper.get("matched_visible_option_labels") or []:
            label_text = str(label or "").strip()
            if label_text and label_text not in matched_visible_option_summary:
                matched_visible_option_summary.append(label_text)
        for label in item_wrapper.get("matched_ingredient_ids") or []:
            label_text = str(label or "").strip()
            if label_text and label_text not in matched_ingredient_id_summary:
                matched_ingredient_id_summary.append(label_text)
        for label in item_wrapper.get("matched_ingredient_labels") or []:
            label_text = str(label or "").strip()
            if label_text and label_text not in matched_ingredient_label_summary:
                matched_ingredient_label_summary.append(label_text)
        wrapper_matched_visible_attributes = item_wrapper.get("matched_visible_attributes")
        if isinstance(wrapper_matched_visible_attributes, dict):
            for bucket, labels in wrapper_matched_visible_attributes.items():
                bucket_name = str(bucket or "").strip()
                if not bucket_name:
                    continue
                summary_labels = matched_visible_attributes_summary.setdefault(bucket_name, [])
                for label in labels if isinstance(labels, list) else [labels]:
                    label_text = str(label or "").strip()
                    if label_text and label_text not in summary_labels:
                        summary_labels.append(label_text)
        out_products.append(item)

    if strict_serving_mode:
        total = len(out_products)

    semantic_retry_applied = False
    semantic_retry_query: Optional[str] = None
    semantic_retry_hits = 0

    # Fallback: if primary query returned nothing, surface top-sellers instead
    # - For general queries: only when creator_id is present (as before)
    # - For tee intent queries: also allow a global tee-only fallback so we don't
    #   respond with an empty list for strong tee intent (e.g. Spanish camisetas).
    if not out_products:
        if should_try_upstream and not upstream_fallback_attempted:
            upstream_result = await _invoke_multi_upstream_fallback(
                payload,
                request_metadata,
                timeout_seconds=upstream_timeout_seconds,
                hop=upstream_fallback_hop,
            )
            if isinstance(upstream_result, dict):
                return _maybe_attach_eval_debug(
                    upstream_result,
                    rewritten_query=q_ascii,
                    fallback_reason="upstream_resolver_fallback",
                )

        # Creator-scoped fallback (original behavior), now also respecting tee intent.
        if creator_id and not toys_intent_query:
            top_sellers = await _load_creator_top_sellers(max_candidates=limit * 2)
            source = "creator_top_sellers_fallback"

            # For special look-intent queries (e.g. "exact outfit on a date"),
            # fall back to global top sellers when creator history is empty,
            # so we can still propose similar/inspired items.
            if not top_sellers and look_intent:
                top_sellers = await _load_global_top_sellers(max_candidates=limit * 2)
                source = "global_top_sellers_fallback"

            mapped: list[dict[str, Any]] = []
            for prod in top_sellers[: limit * page]:
                # If this is a tee intent query, enforce tee-like products here as well.
                if tee_intent_query:
                    blob = " ".join(
                        [
                            (prod.title or "").lower(),
                            (prod.description or "").lower(),
                            (prod.product_type or "").lower(),
                        ]
                    ).strip()
                    blob_compact = re.sub(r"[^a-z0-9]+", "", blob)
                    has_tee_marker = bool(
                        "tshirt" in blob_compact
                        or re.search(r"\btees?\b", blob)
                        or re.search(r"\bt\s*-?\s*shirts?\b", blob)
                        or "t恤" in blob
                        or "t 恤" in blob
                        or "camiseta" in blob
                        or "camisetas" in blob
                        or "playera" in blob
                        or "playeras" in blob
                    )
                    if not has_tee_marker:
                        continue

                item = _standard_to_shop_product(prod)
                item["merchant_name"] = merchant_map.get(prod.merchant_id)
                mapped.append(item)

            fallback_items = mapped[start_idx:end_idx]
            if mapped:
                if strict_serving_mode:
                    mapped = _attach_eligible_serving_fields_to_items(
                        mapped,
                        commerce_surface=commerce_surface,
                    )
                    fallback_items = mapped[start_idx:end_idx]
                return _maybe_attach_eval_debug(
                    {
                        "products": fallback_items,
                        "total": len(mapped),
                        "page": page,
                        "page_size": len(fallback_items),
                        "reply": reply_text,
                        "metadata": {
                            "query_source": source,
                            "fetched_at": datetime.utcnow().isoformat(),
                            "merchants_searched": len(merchant_map),
                            "merchants_scanned": merchants_scanned,
                            "merchant_scan_limited": merchants_scanned < len(merchant_map),
                            "base_merchant_fanout_enabled": base_merchant_fanout_enabled,
                            "creator_id": creator_id,
                            "creator_name": creator_name,
                            **(
                                {
                                    "commerce_surface": commerce_surface,
                                    "serving_mode": "eligible_only",
                                }
                                if strict_serving_mode
                                else {}
                            ),
                        },
                    },
                    rewritten_query=q_ascii,
                )

        # Tee-intent global fallback when there is no creator context.
        if tee_intent_query:
            top_sellers = await _load_global_top_sellers(max_candidates=limit * 2)
            source = "global_top_sellers_tee_fallback"
            mapped: list[dict[str, Any]] = []
            for prod in top_sellers[: limit * page]:
                blob = " ".join(
                    [
                        (prod.title or "").lower(),
                        (prod.description or "").lower(),
                        (prod.product_type or "").lower(),
                    ]
                ).strip()
                blob_compact = re.sub(r"[^a-z0-9]+", "", blob)
                has_tee_marker = bool(
                    "tshirt" in blob_compact
                    or re.search(r"\btees?\b", blob)
                    or re.search(r"\bt\s*-?\s*shirts?\b", blob)
                    or "t恤" in blob
                    or "t 恤" in blob
                    or "camiseta" in blob
                    or "camisetas" in blob
                    or "playera" in blob
                    or "playeras" in blob
                )
                if not has_tee_marker:
                    continue

                item = _standard_to_shop_product(prod)
                item["merchant_name"] = merchant_map.get(prod.merchant_id)
                mapped.append(item)

            fallback_items = mapped[start_idx:end_idx]
            if mapped:
                if strict_serving_mode:
                    mapped = _attach_eligible_serving_fields_to_items(
                        mapped,
                        commerce_surface=commerce_surface,
                    )
                    fallback_items = mapped[start_idx:end_idx]
                return _maybe_attach_eval_debug(
                    {
                        "products": fallback_items,
                        "total": len(mapped),
                        "page": page,
                        "page_size": len(fallback_items),
                        "reply": reply_text,
                        "metadata": {
                            "query_source": source,
                            "fetched_at": datetime.utcnow().isoformat(),
                            "merchants_searched": len(merchant_map),
                            "merchants_scanned": merchants_scanned,
                            "merchant_scan_limited": merchants_scanned < len(merchant_map),
                            "base_merchant_fanout_enabled": base_merchant_fanout_enabled,
                            "creator_id": creator_id,
                            "creator_name": creator_name,
                            **(
                                {
                                    "commerce_surface": commerce_surface,
                                    "serving_mode": "eligible_only",
                                }
                                if strict_serving_mode
                                else {}
                            ),
                        },
                    },
                    rewritten_query=q_ascii,
                )

    if (
        not out_products
        and SEARCH_FRAGRANCE_SEMANTIC_RETRY
        and query_semantic_class == "fragrance"
        and bool(q)
        and not semantic_retry_attempted
    ):
        retry_query = _build_fragrance_semantic_retry_query(q_ascii or q_lower)
        if retry_query:
            retry_payload = FindProductsMultiPayload(
                search=MultiSearchFilters(
                    query=retry_query,
                    category=filters.category,
                    price_min=effective_price_min,
                    price_max=effective_price_max,
                    page=filters.page,
                    limit=limit,
                    in_stock_only=filters.in_stock_only,
                    # Carried so the retry's minted tokens keep the request's provenance.
                    market=filters.market,
                ),
                user=payload.user,
                metadata=payload.metadata,
                creator_id=payload.creator_id,
                intent_safety=payload.intent_safety,
            )
            retry_metadata = dict(request_metadata or {})
            retry_metadata["semantic_retry_attempted"] = True
            retry_result = await _handle_find_products_multi(
                retry_payload,
                retry_metadata,
                background_tasks,
                # internal semantic-retry slate — not the served result; the
                # outer wrapper records the one event for what's actually served.
                emit_decision_event=False,
            )
            if isinstance(retry_result, dict):
                retry_products = retry_result.get("products")
                retry_count = len(retry_products) if isinstance(retry_products, list) else 0
                semantic_retry_applied = True
                semantic_retry_query = retry_query
                semantic_retry_hits = retry_count
                retry_meta = retry_result.get("metadata")
                if not isinstance(retry_meta, dict):
                    retry_meta = {}
                retry_meta["query_semantic_class"] = query_semantic_class
                retry_meta["semantic_retry_applied"] = True
                retry_meta["semantic_retry_query"] = retry_query
                retry_meta["semantic_retry_hits"] = retry_count
                retry_meta.setdefault("external_fill_gate_reason", "semantic_retry")
                retry_result["metadata"] = retry_meta
                if retry_count > 0:
                    return _maybe_attach_eval_debug(
                        retry_result,
                        rewritten_query=_strip_accents(retry_query.lower()),
                    )
        semantic_retry_applied = True
        semantic_retry_query = semantic_retry_query or retry_query
        semantic_retry_hits = 0
        reply_text = reply_text or (
            "I couldn’t find a strong fragrance match yet. "
            "Try adding a brand, scent note, or budget."
        )

    if not out_products and toys_intent_query:
        reply_text = reply_text or (
            "I couldn’t find toy items in the current shop catalog for that query. "
            "If you share a brand or character name (for example: Labubu), I can narrow it down."
        )
    if not out_products and pet_accessory_intent_query:
        reply_text = reply_text or (
            "I couldn’t find an eligible pet accessory match for that query right now. "
            "I’m only showing products that are currently purchasable."
        )
    if (
        not out_products
        and strict_serving_mode
        and active_unsupported_beauty_category_labels
        and not (active_visible_category_intents or active_ingredient_intents)
    ):
        reply_text = reply_text or (
            f"I couldn’t find an eligible {active_unsupported_beauty_category_labels[0]} match for that query right now. "
            "I’m only showing products whose visible catalog labels support the requested beauty category."
        )
    if (
        not out_products
        and strict_serving_mode
        and requires_explicit_shade_query
        and not has_active_shade_option_intent
    ):
        descriptor = cosmetic_shade_category_intents[0] if cosmetic_shade_category_intents else "cosmetic product"
        reply_text = reply_text or (
            f"I couldn’t find an eligible {descriptor} shade match for that query right now. "
            "I’m only showing cosmetic products when an explicit purchasable shade is available."
        )
    if not out_products and active_ingredient_intents:
        descriptor = active_visible_category_labels[0] if active_visible_category_labels else "skin-care product"
        reply_text = reply_text or (
            f"I couldn’t find an eligible {descriptor} match with those reviewed ingredients right now. "
            "I’m only showing products whose structured ingredient evidence supports the requested constraints."
        )
    if not out_products and active_visible_attribute_labels and active_visible_option_labels:
        descriptor = active_visible_category_labels[0] if active_visible_category_labels else "product"
        reply_text = reply_text or (
            f"I couldn’t find an eligible {descriptor} match with those visible attributes and options right now. "
            "I’m only showing products whose visible catalog labels and variant options support the requested constraints."
        )
    if not out_products and active_visible_attribute_labels:
        attribute_descriptor = active_visible_category_labels[0] if active_visible_category_labels else "product"
        reply_text = reply_text or (
            f"I couldn’t find an eligible {attribute_descriptor} match with those visible attributes right now. "
            "I’m only showing products whose visible catalog labels support the requested attributes."
        )
    if not out_products and active_visible_option_labels:
        option_descriptor = active_visible_category_labels[0] if active_visible_category_labels else "product"
        reply_text = reply_text or (
            f"I couldn’t find an eligible {option_descriptor} match with those visible options right now. "
            "I’m only showing products whose variant options support the requested constraints."
        )
    if not out_products and active_visible_category_labels:
        reply_text = reply_text or (
            f"I couldn’t find an eligible {active_visible_category_labels[0]} match for that query right now. "
            "I’m only showing products that are currently purchasable."
        )

    history_used = bool(history_product_ids or history_terms)
    strict_constraint_reason = _resolve_strict_constraint_reason(
        strict_serving_mode=strict_serving_mode,
        ingredient_labels=active_ingredient_labels,
        visible_option_labels=active_visible_option_labels,
        visible_attribute_labels=active_visible_attribute_labels,
        price_min=effective_price_min,
        price_max=effective_price_max,
    )
    strict_constraint_query = bool(strict_constraint_reason)

    return _maybe_attach_eval_debug(
        {
            "products": out_products,
            "total": total,
            "page": page,
            "page_size": len(out_products),
            "reply": reply_text,
            "metadata": {
                "query_source": "cache_multi_intent",
                "query_semantic_class": query_semantic_class,
                "pet_accessory_intent_query": pet_accessory_intent_query,
                "visible_category_intents": active_visible_category_labels,
                "visible_attribute_intents": active_visible_attribute_labels,
                "visible_option_intents": active_visible_option_labels,
                "ingredient_intents": active_ingredient_labels,
                "unsupported_beauty_category_intents": active_unsupported_beauty_category_labels,
                "matched_visible_categories": matched_visible_category_summary,
                "matched_visible_attribute_labels": matched_visible_attribute_summary,
                "matched_visible_option_labels": matched_visible_option_summary,
                "matched_ingredient_ids": matched_ingredient_id_summary,
                "matched_ingredient_labels": matched_ingredient_label_summary,
                "matched_visible_attributes": matched_visible_attributes_summary,
                "budget_price_min": effective_price_min,
                "budget_price_max": effective_price_max,
                "budget_currency": budget_currency,
                "budget_fx_applied": budget_fx_applied,
                "budget_fx_rate": budget_fx_rate,
                "budget_fx_source": budget_fx_source,
                "budget_fx_candidate_currency": budget_fx_candidate_currency,
                "budget_fx_unresolved": budget_fx_unresolved,
                "semantic_retry_applied": semantic_retry_applied,
                "semantic_retry_query": semantic_retry_query,
                "semantic_retry_hits": semantic_retry_hits,
                "fetched_at": datetime.utcnow().isoformat(),
                "merchants_searched": len(merchant_map),
                "merchants_scanned": merchants_scanned,
                "merchant_scan_limited": merchants_scanned < len(merchant_map),
                "force_cache_only": force_cache_only,
                "base_merchant_fanout_enabled": base_merchant_fanout_enabled,
                "creator_id": creator_id,
                "creator_name": creator_name,
                "history_boost_applied": history_used,
                "upstream_fallback_configured": bool(MULTI_SEARCH_UPSTREAM_FALLBACK_BASE_URL),
                "upstream_fallback_attempted": bool(upstream_fallback_attempted),
                "shopping_fast_prefetch_used": bool(is_shopping_surface and q and merchant_ids_for_search),
                "shopping_recall_boost_enabled": bool(
                    is_shopping_surface and MULTI_SEARCH_SHOPPING_ENABLE_RECALL_BOOST
                ),
                "non_strict_beauty_text_recall_enabled": non_strict_beauty_text_recall_enabled,
                "non_strict_beauty_text_recall_used": non_strict_beauty_text_recall_used,
                "expanded_shopping_beauty_prefetch": expanded_shopping_beauty_prefetch,
                "beauty_live_query_fallback_used": beauty_live_query_fallback_used,
                "strict_live_query_fallback_used": strict_live_query_fallback_used,
                "generic_default_precision_gate_enabled": generic_default_precision_gate_enabled,
                "generic_default_precision_filtered_count": generic_default_precision_filtered_count,
                "beauty_pet_noise_filtered_count": beauty_pet_noise_filtered_count,
                "beauty_apparel_noise_filtered_count": beauty_apparel_noise_filtered_count,
                "external_seed_query_timeout": external_seed_query_timeout,
                "external_seed_rows_fetched": external_seed_rows_fetched,
                "external_seed_ranked_count": external_seed_ranked_count,
                "external_seed_brand_strict_rows": external_seed_brand_strict_rows,
                "external_seed_brand_relevant_rows": external_seed_brand_relevant_rows,
                "external_seed_broad_fallback_used": external_seed_broad_fallback_used,
                "external_seed_broad_scope_rows": external_seed_broad_scope_rows,
                "external_seed_executed": bool(external_seed_rows_fetched or external_filtered_count),
                "external_seed_skip_reason": external_seed_skip_reason,
                "brand_query_detected": brand_query_detected,
                "brand_query_terms": brand_query_terms,
                "external_seed_cache_hit": False,
                "external_seed_rows_built": len(external_seed_wrappers),
                "external_seed_returned_count": external_filtered_count,
                "ranking_audit_version": (
                    BEAUTY_EXTERNAL_RANKING_AUDIT_VERSION
                    if external_seed_wrappers or external_seed_rows_fetched
                    else None
                ),
                "internal_raw_count": internal_filtered_count,
                "external_raw_count": external_filtered_count,
                "merged_pre_limit_count": total,
                "primary_quality_gate_passed": bool(total > 0),
                "primary_quality_score": None,
                "low_quality_nonempty_detected": False,
                "supplement_attempted": False,
                "supplement_skip_reason": None,
                "retry_attempt_count": 0,
                "fallback_attempt_count": 0,
                "selected_fallback_attempt": 0,
                "final_returned_count": len(out_products),
                "route_health": {
                    "external_seed_executed": bool(external_seed_rows_fetched or external_filtered_count),
                    "external_seed_skip_reason": external_seed_skip_reason,
                    "brand_query_detected": brand_query_detected,
                    "brand_query_terms": brand_query_terms,
                    "external_seed_cache_hit": False,
                    "external_seed_query_timeout": external_seed_query_timeout,
                    "external_seed_rows_fetched": external_seed_rows_fetched,
                    "external_seed_ranked_count": external_seed_ranked_count,
                    "external_seed_rows_built": len(external_seed_wrappers),
                    "external_seed_brand_strict_rows": external_seed_brand_strict_rows,
                    "external_seed_brand_relevant_rows": external_seed_brand_relevant_rows,
                    "external_seed_broad_fallback_used": external_seed_broad_fallback_used,
                    "external_seed_broad_scope_rows": external_seed_broad_scope_rows,
                    "ranking_audit_version": (
                        BEAUTY_EXTERNAL_RANKING_AUDIT_VERSION
                        if external_seed_wrappers or external_seed_rows_fetched
                        else None
                    ),
                    "internal_raw_count": internal_filtered_count,
                    "external_raw_count": external_filtered_count,
                    "merged_pre_limit_count": total,
                    "primary_quality_gate_passed": bool(total > 0),
                    "primary_quality_score": None,
                    "low_quality_nonempty_detected": False,
                    "supplement_attempted": False,
                    "supplement_skip_reason": None,
                    "retry_attempt_count": 0,
                    "fallback_attempt_count": 0,
                    "selected_fallback_attempt": 0,
                    "final_returned_count": len(out_products),
                },
                "source_breakdown": {
                    "internal_count": internal_filtered_count,
                    "external_seed_count": external_filtered_count,
                    "strategy_applied": (
                        "strict_ingredient_mixed_parity"
                        if active_ingredient_intents and commerce_surface == "agent_api"
                        else "strict_serving_mode"
                        if strict_serving_mode
                        else "cache_multi_intent"
                    ),
                },
                **(
                    {
                        "ingredient_precision_mode": "precision_first_v1",
                        "ingredient_precision_stage": "surface_anchor_gate",
                        "ingredient_candidate_breakdown": ingredient_candidate_breakdown,
                        "ingredient_rejected_reason_summary": ingredient_rejected_reason_summary,
                    }
                    if active_ingredient_intents
                    else {}
                ),
                "shopping_sku_json_scan_enabled": bool(
                    is_shopping_surface and MULTI_SEARCH_SHOPPING_ENABLE_SKU_JSON_SCAN
                ),
                **(
                    {
                        "commerce_surface": commerce_surface,
                        "serving_mode": "eligible_only",
                        "strict_constraint_query": strict_constraint_query,
                        "strict_constraint_reason": strict_constraint_reason,
                    }
                    if strict_serving_mode
                    else {}
                ),
            },
        },
        rewritten_query=q_ascii,
    )


async def _handle_find_similar_products(
    payload: FindSimilarProductsPayload,
    request_metadata: Optional[Dict[str, Any]],
    background_tasks: Optional[BackgroundTasks] = None,
) -> Dict[str, Any]:
    """
    Find similar products for a given base product.

    Example curl:
    curl -X POST https://<host>/agent/shop/v1/invoke \\
      -H 'Content-Type: application/json' \\
      -H 'Authorization: Bearer <PIVOTA_AGENT_API_KEY>' \\
      -d '{
        "operation": "find_similar_products",
        "payload": {
          "product_id": "prod_123",
          "limit": 6,
          "strategy": "auto",
          "user": { "id": "user_789" }
        },
        "metadata": { "creator_id": "creator_456", "source": "creator_agent" }
      }'
    """
    bt = background_tasks or BackgroundTasks()
    limit = min(payload.limit or 6, 30)
    background_tasks = background_tasks or BackgroundTasks()

    # Try loading base product from cache first
    if payload.merchant_id:
        base_product = await _load_product_by_id(payload.product_id, merchant_id=payload.merchant_id)
    else:
        base_product = await _load_product_by_id(payload.product_id)

    # If not found in cache but we know the merchant, fall back to the
    # hybrid path so products that only exist in the realtime slice can
    # still be used as a similarity anchor.
    if not base_product and payload.merchant_id:
        try:
            products, _, _ = await get_products_hybrid(
                merchant_id=payload.merchant_id,
                limit=500,
                agent_id="shopping_ai_similar",
                background_tasks=bt,
            )
            for p in products:
                if p.product_id == payload.product_id or p.id == payload.product_id:
                    base_product = p
                    break
        except Exception as e:
            logger.error(
                "similar.base.hybrid_failed",
                extra={
                    "product_id": payload.product_id,
                    "merchant_id": payload.merchant_id,
                    "error": str(e),
                },
            )

    # Merge creator context (payload overrides metadata)
    creator_id = payload.creator_id
    creator_name = None
    source = None
    trace_id = None
    meta_from_payload = payload.metadata
    meta_from_request = None
    if request_metadata:
        try:
            meta_from_request = RequestMetadata(**request_metadata)
        except Exception:
            meta_from_request = None

    for meta in [meta_from_request, meta_from_payload]:
        if not meta:
            continue
        creator_id = creator_id or meta.creator_id
        creator_name = creator_name or meta.creator_name
        source = source or meta.source
        trace_id = trace_id or meta.trace_id

    def _strip_accents_text(text: str) -> str:
        if not text:
            return ""
        return "".join(
            c
            for c in unicodedata.normalize("NFKD", text)
            if not unicodedata.combining(c)
        )

    def _product_blob_ascii(prod: Optional[StandardProduct]) -> str:
        if not prod:
            return ""
        tags = getattr(prod, "tags", None) or []
        if not isinstance(tags, list):
            tags = []
        raw = " ".join(
            [
                (prod.title or ""),
                (prod.description or ""),
                (prod.product_type or ""),
                " ".join([str(t) for t in tags if t]),
            ]
        ).lower()
        return _strip_accents_text(raw)

    def _is_underwear_like_blob(blob_ascii: str) -> bool:
        if not blob_ascii:
            return False
        tokens = [
            "lingerie",
            "underwear",
            "bra",
            "panties",
            "panty",
            "briefs",
            "thong",
            "sleepwear",
            "night dress",
            "nightdress",
            "nightgown",
            "sexy",
            "lace",
            "push-up",
            "push up",
            "backless",
            "ropa interior",
            "sujetador",
            "bragas",
            "calzoncillos",
        ]
        return any(tok in blob_ascii for tok in tokens)

    def _is_toy_context_blob(blob_ascii: str) -> bool:
        if not blob_ascii:
            return False
        tokens = [
            "toy",
            "toys",
            "doll",
            "dolls",
            "plush",
            "plushie",
            "peluche",
            "figure",
            "figures",
            "vinyl",
            "blind box",
            "collectible",
            "designer toy",
            "art toy",
            "labubu",
        ]
        return any(tok in blob_ascii for tok in tokens)

    base_blob_ascii = _product_blob_ascii(base_product)
    base_is_toy_context = _is_toy_context_blob(base_blob_ascii)
    base_is_underwear_like = _is_underwear_like_blob(base_blob_ascii)
    exclude_underwear_candidates = bool(
        _normalize_surface_source(source) == "creator-agent"
        and base_is_toy_context
        and not base_is_underwear_like
    )

    # Decide strategy
    desired_strategy = payload.strategy or "auto"
    strategy_used: SimilarityStrategy = desired_strategy
    if desired_strategy == "auto" and base_product:
        try:
            has_coview = await similarity_service.hasCoViewData(payload.product_id)
        except Exception:
            has_coview = False
        strategy_used = "co_view" if has_coview else "content_embedding"
    elif desired_strategy == "auto":
        # Without a concrete base product we still default to content-based
        # similarity semantics, but will rely entirely on fallback below.
        strategy_used = "content_embedding"

    overfetch = min(limit * 3, 90)
    candidates: List[SimilarCandidate] = []
    if base_product:
        try:
            candidates = await similarity_service.findSimilar(
                {
                    "baseProductId": payload.product_id,
                    "limit": overfetch,
                    "strategy": strategy_used,
                    "userId": payload.user.id if payload.user else None,
                }
            )
        except Exception as e:
            logger.error(f"[similar] similarity_service failed: {e}")
            candidates = []

    def _personalization_score(prod: StandardProduct) -> float:
        """Lightweight personalization using recent query tokens."""
        if not payload.user or not payload.user.recent_queries:
            return 0.0
        title_tokens = set(re.split(r"[^a-z0-9]+", (prod.title or "").lower()))
        q_tokens: set[str] = set()
        for q in payload.user.recent_queries:
            q_tokens |= set(re.split(r"[^a-z0-9]+", (q or "").lower()))
        q_tokens = {t for t in q_tokens if len(t) > 2}
        if not q_tokens:
            return 0.0
        overlap = len(title_tokens & q_tokens)
        return min(1.0, overlap / max(len(q_tokens), 1))

    filtered: List[Dict[str, Any]] = []
    raw_products: List[Any] = []
    seen_ids: set[str] = set()
    strict_candidates: List[Dict[str, Any]] = []
    relaxed_candidates: List[Dict[str, Any]] = []

    if base_product and candidates:
        candidate_ids = [c.productId for c in candidates if c.productId]
        product_map = await _load_products_by_ids(candidate_ids)

        for cand in candidates:
            pid = cand.productId
            if not pid or pid in seen_ids:
                continue

            sp = product_map.get(pid)
            if not sp:
                continue

            if not _is_product_sellable(sp):
                continue
            if exclude_underwear_candidates:
                cand_blob = _product_blob_ascii(sp)
                if _is_underwear_like_blob(cand_blob):
                    continue
            raw_products.append((pid, sp, cand))

        def _score(sp: StandardProduct, cand_obj):
            similarity_score = max(0.0, float(getattr(cand_obj, "score", 0.0) or 0.0))
            price_score = 0.0
            base_price = base_product.price or 0.0
            if base_price > 0:
                price_score = max(0.0, 1.0 - abs(sp.price - base_price) / base_price)
            merchant_score = 1.0 if strategy_used == "same_merchant_first" and sp.merchant_id == base_product.merchant_id else 0.0
            personalization_score = _personalization_score(sp)
            weights = get_similarity_scoring_weights()
            final_score = (
                weights["similarity"] * similarity_score
                + weights["price"] * price_score
                + weights["merchant"] * merchant_score
                + weights["personalization"] * personalization_score
            )
            return similarity_score, price_score, merchant_score, personalization_score, final_score

        # First pass: strict
        for pid, sp, cand_obj in raw_products:
            if pid in seen_ids:
                continue
            if sp.in_stock is False or (sp.inventory_quantity is not None and sp.inventory_quantity <= 0):
                continue
            if creator_id:
                cand_creator = None
                if sp.platform_metadata:
                    cand_creator = sp.platform_metadata.get("creator_id") or sp.platform_metadata.get("creatorId")
                if cand_creator and cand_creator != creator_id:
                    continue
            similarity_score, price_score, merchant_score, personalization_score, final_score = _score(sp, cand_obj)
            seen_ids.add(pid)
            strict_candidates.append(
                {
                    "product": sp,
                    "scores": {
                        "similarity": round(similarity_score, 3),
                        "personalization": round(personalization_score, 3) if personalization_score else None,
                    },
                    "debug_scores": {
                        "price": round(price_score, 3),
                        "merchant": round(merchant_score, 3),
                        "personalization": round(personalization_score, 3),
                    },
                    "final_score": final_score,
                }
            )

        # Relaxed pass if needed
        if not strict_candidates:
            seen_ids.clear()
            for pid, sp, cand_obj in raw_products:
                if pid in seen_ids:
                    continue
                similarity_score, price_score, merchant_score, personalization_score, final_score = _score(sp, cand_obj)
                seen_ids.add(pid)
                relaxed_candidates.append(
                    {
                        "product": sp,
                        "scores": {
                            "similarity": round(similarity_score, 3),
                            "personalization": round(personalization_score, 3) if personalization_score else None,
                        },
                        "debug_scores": {
                            "price": round(price_score, 3),
                            "merchant": round(merchant_score, 3),
                            "personalization": round(personalization_score, 3),
                        },
                        "final_score": final_score,
                    }
                )
            if relaxed_candidates:
                logger.info(
                    "similar.filter.relax",
                    extra={
                        "base_product_id": base_product.product_id or payload.product_id,
                        "raw_count": len(raw_products),
                    },
                )

    chosen_candidates = strict_candidates or relaxed_candidates

    # Rank and trim
    chosen_candidates.sort(key=lambda x: x["final_score"], reverse=True)
    top = chosen_candidates[:limit]

    items = []
    include_debug_scores = DEV_MODE and bool(payload.debug)
    for entry in top:
        sp: StandardProduct = entry["product"]
        product_payload = _standard_to_shop_product(sp)
        items.append(
            {
                "product": product_payload,
                "best_deal": product_payload.get("best_deal"),
                "all_deals": product_payload.get("all_deals", []),
                "scores": entry.get("scores"),
                "debug_scores": {
                    "price": entry.get("debug_scores", {}).get("price"),
                    "merchant": entry.get("debug_scores", {}).get("merchant"),
                    "personalization": entry.get("debug_scores", {}).get("personalization"),
                    "final": entry.get("final_score"),
                }
                if include_debug_scores
                else None,
                "reason": "ranked_by_similarity",
            }
        )

    # Summary log
    logger.info(
        "similar.rank.summary",
        extra={
            "base_product_id": payload.product_id,
            "strategy_used": strategy_used,
            "raw_count": len(raw_products),
            "strict_count": len(strict_candidates),
            "relaxed_count": len(relaxed_candidates),
            "final_count": len(items),
            "creator_id": creator_id,
            "trace_id": trace_id,
        },
    )

    # Top candidates log (up to 5)
    debug_top = []
    for entry in chosen_candidates[:5]:
        pid = entry.get("product").product_id or entry.get("product").id
        debug_top.append(
            {
                "product_id": pid,
                "similarity_score": entry.get("scores", {}).get("similarity"),
                "price_score": entry.get("debug_scores", {}).get("price"),
                "merchant_score": entry.get("debug_scores", {}).get("merchant"),
                "personalization_score": entry.get("debug_scores", {}).get("personalization"),
                "final_score": entry.get("final_score"),
                "reason": entry.get("reason"),
            }
        )
    logger.info(
        "similar.rank.top_candidates",
        extra={
            "base_product_id": payload.product_id,
            "strategy_used": strategy_used,
            "top": debug_top,
            "trace_id": trace_id,
        },
    )

    # Fallback: if similarity pipeline produced no items, reuse multi search
    if not items:
        try:
            # First attempt: use the base product title as query (when available).
            primary_query = ""
            primary_category = None
            if base_product:
                primary_query = (base_product.title or "") or ""
                primary_category = base_product.product_type

            primary_search = MultiSearchFilters(
                query=primary_query,
                category=primary_category,
                price_min=None,
                price_max=None,
                page=1,
                limit=limit,
                in_stock_only=False,
            )
            primary_payload = FindProductsMultiPayload(
                search=primary_search,
                user=None,
                metadata=None,
                creator_id=creator_id,
            )
            primary_result = await _handle_find_products_multi(
                primary_payload,
                request_metadata or {},
                background_tasks,
                # find_similar building block — the served slate is the similar
                # result, not this internal multi-search; don't record it.
                emit_decision_event=False,
            )
            fallback_products = primary_result.get("products", []) or []

            # If a title-based query still yields nothing, fall back to a broad
            # creator/global top-sellers style search by using an empty query.
            if not fallback_products:
                broad_search = MultiSearchFilters(
                    query="",
                    category=None,
                    price_min=None,
                    price_max=None,
                    page=1,
                    limit=limit,
                    in_stock_only=False,
                )
                broad_payload = FindProductsMultiPayload(
                    search=broad_search,
                    user=None,
                    metadata=None,
                    creator_id=creator_id,
                )
                broad_result = await _handle_find_products_multi(
                    broad_payload,
                    request_metadata or {},
                    background_tasks,
                    emit_decision_event=False,  # internal fallback slate
                )
                fallback_products = broad_result.get("products", []) or []

            items = [
                {
                    "product": prod,
                    "best_deal": prod.get("best_deal"),
                    "all_deals": prod.get("all_deals", []),
                    "scores": None,
                    "reason": "fallback_from_multi_search",
                }
                for prod in fallback_products[:limit]
            ]
            logger.info(
                "similar.fallback.multi_search",
                extra={
                    "base_product_id": payload.product_id,
                    "strategy_used": strategy_used,
                    "fallback_count": len(items),
                    "creator_id": creator_id,
                },
            )
        except Exception as e:
            logger.error(
                "similar.fallback.failed",
                extra={"base_product_id": payload.product_id, "error": str(e)},
            )

    return {
        "base_product_id": (base_product.product_id if base_product else None) or payload.product_id,
        "strategy_used": strategy_used,
        "items": items,
    }


if DEV_MODE:
    @router.get("/dev/similar")
    async def debug_similar_products(
        product_id: str,
        limit: int = 6,
        strategy: str = "auto",
    ):
        """
        Dev-only endpoint to inspect similar products.
        """
        payload = FindSimilarProductsPayload(
            product_id=product_id,
            limit=limit,
            strategy=strategy,
            debug=True,
        )
        result = await _handle_find_similar_products(
            payload,
            request_metadata={},
            background_tasks=BackgroundTasks(),
        )
        return result


if DEV_MODE:
    @router.get("/dev/queue-status")
    async def debug_queue_status() -> Dict[str, Any]:
        """
        Dev-only endpoint to inspect the agent task queue state.
        """
        return await agent_task_manager.snapshot()


@router.post("/creator/tasks", response_model=CreatorTaskStatus)
async def create_creator_task(
    request: CreatorTaskCreateRequest,
    background_tasks: BackgroundTasks,
) -> CreatorTaskStatus:
    """
    Async task creation endpoint for Creator Agent workloads.

    This provides an explicit queue-based API:
      - POST /agent/shop/v1/creator/tasks -> {task_id, status="queued"}
      - GET  /agent/shop/v1/creator/tasks/{task_id} -> status + result/error
    """
    operation = (request.operation or "").strip()
    normalized_metadata = _normalize_gateway_request_metadata(
        metadata=request.metadata,
        payload=request.payload,
    )
    try:
        http_request.state.traffic_taxonomy = dict(normalized_metadata.get("traffic") or {})
    except Exception:
        pass
    if isinstance(normalized_metadata.get("traffic"), dict):
        record_traffic_taxonomy(stage="gateway_request", taxonomy=normalized_metadata["traffic"])

    # For now we support async tasks for the heavy operations only.
    if operation == "find_products_multi":
        payload = FindProductsMultiPayload(
            **_normalize_find_products_multi_payload(request.payload)
        )
        session_id = request.session_id or _derive_session_id_for_multi(payload, normalized_metadata)
        creator_id_for_hash = (
            payload.creator_id
            or (payload.metadata.creator_id if payload.metadata else None)
            or normalized_metadata.get("creator_id")
        )
        payload_key = {
            "query": payload.search.query,
            "category": payload.search.category,
            "price_min": payload.search.price_min,
            "price_max": payload.search.price_max,
            "in_stock_only": payload.search.in_stock_only,
            "creator_id": creator_id_for_hash,
        }
        payload_hash = AgentTaskManager.compute_payload_hash("find_products_multi", payload_key)
        task_id, _ = await agent_task_manager.enqueue(
            operation="find_products_multi",
            session_id=session_id,
            payload_hash=payload_hash,
            coro_factory=lambda: _handle_find_products_multi(
                payload, normalized_metadata, background_tasks
            ),
            request_id=request.request_id,
        )
        return CreatorTaskStatus(task_id=task_id, status="queued")

    if operation == "find_similar_products":
        payload = FindSimilarProductsPayload(**request.payload)
        session_id = request.session_id or _derive_session_id_for_similar(payload, normalized_metadata)
        creator_id_for_hash = (
            payload.creator_id
            or (payload.metadata.creator_id if payload.metadata else None)
            or normalized_metadata.get("creator_id")
        )
        payload_key = {
            "product_id": payload.product_id,
            "creator_id": creator_id_for_hash,
            "strategy": payload.strategy,
            "limit": payload.limit,
        }
        payload_hash = AgentTaskManager.compute_payload_hash("find_similar_products", payload_key)
        task_id, _ = await agent_task_manager.enqueue(
            operation="find_similar_products",
            session_id=session_id,
            payload_hash=payload_hash,
            coro_factory=lambda: _handle_find_similar_products(
                payload, normalized_metadata, background_tasks
            ),
            request_id=request.request_id,
        )
        return CreatorTaskStatus(task_id=task_id, status="queued")

    raise HTTPException(
        status_code=400,
        detail=f"Unsupported async operation for creator task: {operation}",
    )


@router.get("/creator/tasks/{task_id}", response_model=CreatorTaskStatus)
async def get_creator_task_status(task_id: str) -> CreatorTaskStatus:
    """
    Poll task status and (when ready) result for creator tasks.
    """
    # We intentionally keep this light-weight: it only introspects the in-memory
    # TaskRecord and does not perform any heavy operations.
    async with agent_task_manager._lock:  # type: ignore[attr-defined]
        # Internal use only; safe within this process.
        record = agent_task_manager._tasks.get(task_id)  # type: ignore[attr-defined]
        if not record:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

        status = record.state.value
        result = record.result if record.state == record.state.SUCCEEDED else None
        error = record.error

    return CreatorTaskStatus(
        task_id=task_id,
        status=status,
        result=result,
        error=error,
    )


async def _handle_get_product_detail(
    ref: ProductRef,
    background_tasks: BackgroundTasks,
    *,
    # As on `_handle_find_products`: the request's raw market, for the purchasability gate only.
    request_market: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Implementation of the get_product_detail operation.

    Contract (simplified):
    - Input: { product: { merchant_id, product_id } }
    - Output: { product: {...same shape as find_products item, with optional attributes} }
    """
    merchant_id = ref.merchant_id
    product_id = ref.product_id

    # Fast path: try loading directly from products cache by product_id.
    # 对于已经通过产品列表曝光过的商品，这条路径通常是命中缓存的，
    # 能避免为单个商品再去拉整页 catalog，显著降低详情页延迟。
    match: Optional[StandardProduct] = await _load_product_by_id(product_id, merchant_id=merchant_id)
    query_source: str = "product_cache_direct" if match else "unknown"

    products: List[StandardProduct] = []
    error: Optional[str] = None

    if not match:
        # Fallback: fetch a reasonably large slice of the catalog and locate the product.
        # For typical merchants this is sufficient and keeps latency acceptable.
        agent_id = "shopping_ai_frontend"
        products, query_source, error = await get_products_hybrid(
            merchant_id=merchant_id,
            limit=500,
            agent_id=agent_id,
            background_tasks=background_tasks,
        )

        if error and not products:
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch products for merchant {merchant_id}: {error}",
            )

        for p in products:
            if p.product_id == product_id or p.id == product_id:
                match = p
                break

        if not match:
            # Second chance: if hybrid layer couldn't find it, try cache again in case
            # the product was recently synced but not yet surfaced in the hybrid slice.
            match = await _load_product_by_id(product_id, merchant_id=merchant_id)
            if match:
                query_source = "product_cache_fallback"

    if not match:
        # Strong contract: this should not happen if product comes from find_products,
        # so treat it as PRODUCT_NOT_FOUND.
        # Final fallback for Shopify: the product may exist in the merchant's
        # Shopify store but not be present in our cache/hybrid slice yet.
        # Shopify Admin REST addresses products by NUMERIC id
        # (/admin/api/<v>/products/<id>.json). Handing it anything else — a
        # Pivota signature (sig_...), an ext_ seed id, a GID — is not a lookup
        # that can succeed: Shopify answers a non-404, so `fetch_error` is not
        # "NOT_FOUND", and the branch below raises 502
        # SHOPIFY_PRODUCT_FETCH_FAILED. The gateway's error mapping has no arm
        # for that code, so it lands on MERCHANT_UNAVAILABLE / retriable:true —
        # a healthy merchant reported as temporarily unreachable, and a chaining
        # agent told to retry an id that will never resolve. Measured live on
        # prod 2026-08-31.
        #
        # A non-numeric id therefore skips the storefront round trip entirely and
        # falls through to PRODUCT_NOT_FOUND below, which is both the honest
        # answer and a TERMINAL one. The gateway now translates sig_ ids to this
        # merchant's own platform id before ever calling here; this guard is the
        # backstop for every other id shape, and it must not be removed on the
        # grounds that the caller "already" translates.
        # isascii() is load-bearing: str.isdigit() alone is True for non-ASCII
        # Unicode digits and superscripts ('12³'.isdigit() is True), which would
        # sail through this guard, reach Shopify as a malformed URL and raise the
        # very 502 -> MERCHANT_UNAVAILABLE it exists to prevent. isdecimal() is
        # not sufficient either -- Arabic-Indic digits are decimal.
        shopify_lookup_id = str(product_id or "").strip()
        if not (shopify_lookup_id.isascii() and shopify_lookup_id.isdigit()):
            shopify_lookup_id = ""

        try:
            from services.merchant_store_service import get_merchant_active_stores
            from adapters.product_adapters import ShopifyProductAdapter
            from db.products import upsert_product_cache

            # No usable id -> no stores to consider -> no round trip. The
            # `if shopify_store:` block below is skipped and the request falls
            # through to PRODUCT_NOT_FOUND. Our own eval traffic makes no Admin
            # round trip and writes no cache row either (services/synthetic_call.py).
            stores = (
                await get_merchant_active_stores(merchant_id)
                if shopify_lookup_id and not is_synthetic_call()
                else []
            )
            shopify_store = next(
                (
                    s
                    for s in stores
                    if (s.get("platform") or "").lower() == "shopify"
                    and (s.get("domain") or "").strip()
                    and (s.get("api_key") or "").strip()
                ),
                None,
            )

            if shopify_store:
                shop_domain = str(shopify_store["domain"]).strip()
                access_token = str(shopify_store["api_key"]).strip()
                fetched, fetch_error = await ShopifyProductAdapter.fetch_product_by_id(
                    shop_domain=shop_domain,
                    access_token=access_token,
                    merchant_id=merchant_id,
                    product_id=shopify_lookup_id,
                )
                if fetched:
                    match = fetched
                    query_source = "shopify_admin_by_id"
                    # Best-effort: cache the fetched product so future calls are fast.
                    try:
                        background_tasks.add_task(
                            upsert_product_cache,
                            merchant_id,
                            "shopify",
                            str(product_id),
                            fetched.model_dump(),
                            6 * 60 * 60,
                        )
                    except Exception:
                        pass
                elif fetch_error and fetch_error != "NOT_FOUND":
                    raise HTTPException(
                        status_code=502,
                        detail={
                            "error": "SHOPIFY_PRODUCT_FETCH_FAILED",
                            "message": fetch_error,
                        },
                    )
        except HTTPException:
            raise
        except Exception:
            # If anything goes wrong in the fallback, keep the contract
            # and return PRODUCT_NOT_FOUND rather than leaking internals.
            pass

        if not match:
            raise HTTPException(status_code=404, detail="PRODUCT_NOT_FOUND")

    # ADR-033 P4: whichever lane found it (the cache, the hybrid slice, the live Shopify read), an excluded
    # connected merchant's product is not found. Nothing is read with SELLER_EXCLUSION off.
    if not await _seller_exclusion.drop_excluded_products([match], surface="get_product_detail"):
        raise HTTPException(status_code=404, detail="PRODUCT_NOT_FOUND")

    # Shopify currency correction (avoid stale USD labels from cache rows).
    if (match.platform or "").lower() == "shopify":
        shop_currency = await _resolve_shopify_currency_for_merchant(merchant_id)
        if shop_currency:
            match.currency = shop_currency

    base = _standard_to_shop_product(match)
    try:
        await enrich_product_detail_with_payment_offers(
            base,
            merchant_id=merchant_id,
            payment_context=None,
            market=None,
        )
    except Exception:
        pass

    # Optional attributes bag for LLM/Agent use; keep it simple for now.
    attributes: Dict[str, Any] = {}
    if match.platform_metadata:
        attributes.update(match.platform_metadata)

    # Include variants summary if available
    if match.variants:
        attributes["variants"] = [
            {
                "variant_id": v.variant_id or v.id,
                "title": v.title,
                "price": v.price,
                "sku": v.sku,
                "inventory_quantity": v.inventory_quantity,
                "options": v.options or {},
            }
            for v in match.variants
        ]

    # Structured options for frontend (Color / Size / etc.).
    # Creator Agent UI expects:
    # - product.options: [{ name, values[] }]
    # - and optionally product.product_options for legacy naming.
    options = _build_options_from_variants(match)
    legacy_product_options = (
        [{"label": opt["name"], "values": opt["values"]} for opt in options]
        if options
        else None
    )

    # A-F1.2 (funnel plan): attribute PDP click-outs. The detail card previously
    # emitted no /r link, so a buyer landing on a product-detail card had no
    # attributed path to checkout. Reuse the exact post-pass find_products uses
    # (in place on the single-card list; fail-soft; external/pre-stamped cards
    # skipped, connected cards with a derivable destination get cart_permalink
    # or referral_only).
    await _attach_connected_product_redirects(
        [base], tool="get_product_detail", request_market=request_market
    )

    review_summary = None
    seller_feedback_summary = None
    try:
        if not _reviews_enabled():
            raise RuntimeError("reviews_disabled")
        from services.reviews_service import get_review_summary_for_sku, get_seller_feedback_summary
        from observability.reviews_metrics import record_pdp_default_view

        review_summary = await get_review_summary_for_sku(
            merchant_id=merchant_id,
            platform=str(match.platform),
            platform_product_id=str(match.product_id or match.id),
            variant_id=None,
        )
        seller_feedback_summary = await get_seller_feedback_summary(merchant_id)

        dv = _reviews_default_view_override()
        if dv and review_summary:
            review_summary["default_view"] = dv
        record_pdp_default_view(str(review_summary.get("default_view") or "merchant"))
    except Exception:
        # PDP should stay available even when reviews are degraded.
        review_summary = None
        seller_feedback_summary = None

    return {
        "product": {
            **base,
            "attributes": attributes or None,
            "options": options or None,
            "product_options": legacy_product_options,
            "review_summary": review_summary,
            "seller_feedback_summary": seller_feedback_summary,
        },
        "metadata": {
            "query_source": query_source,
            "fetched_at": datetime.utcnow().isoformat(),
        },
    }


async def _proxy_agent_api(
    method: str,
    path: str,
    json_body: Dict[str, Any],
    *,
    checkout_token: Optional[str] = None,
    caller_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Forward a request to the Agent API.

    Auth precedence:
    - If `checkout_token` is present (Checkout UI flow), forward it so agent_id is derived from the token.
    - Else, with SHOP_INVOKE_FORWARD_CALLER_KEY on, the key the caller presented (`caller_api_key`),
      so the upstream route applies the caller's own scope, limits, status and ownership.
    - Otherwise fall back to a server-side API key (legacy / demo mode).
    """
    url = f"{AGENT_API_BASE}{path}"
    headers: Dict[str, str] = {"Content-Type": "application/json"}

    token = (checkout_token or "").strip()
    own_key = (caller_api_key or "").strip() if _invoke_forwards_caller_key() else ""
    if token:
        headers["X-Checkout-Token"] = token
    elif own_key:
        if not _agent_key_has_money_gate_format(own_key):
            # Reachable only with the money gate switched off (the gate refuses this value
            # first). Not a key the upstream route accepts, and possibly not sendable as a
            # header at all (over-long, control characters, non-ASCII): answer what that route
            # answers for a malformed key, with a fixed body that carries none of the caller's
            # bytes, instead of sending it or failing while building the request.
            raise HTTPException(status_code=401, detail=dict(_FORWARD_CALLER_KEY_BAD_FORMAT_DETAIL))
        headers["X-API-Key"] = own_key
    else:
        if not AGENT_API_KEY:
            raise HTTPException(
                status_code=500,
                detail="SHOP_GATEWAY_AGENT_API_KEY / PIVOTA_API_KEY is not configured for agent payments",
            )
        headers["X-API-Key"] = AGENT_API_KEY

    try:
        client = await _get_shared_upstream_http_client()
        resp = await client.request(
            method,
            url,
            json=json_body,
            headers=headers,
            timeout=_build_request_timeout(15.0),
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream agent API error: {exc}") from exc

    if resp.status_code >= 400:
        # Propagate upstream error detail when available
        try:
            err_json = resp.json()
        except Exception:
            err_json = {"detail": resp.text}
        raise HTTPException(status_code=resp.status_code, detail=err_json)

    try:
        return resp.json()
    except Exception:
        raise HTTPException(status_code=502, detail="Invalid JSON from agent API")


async def _handle_create_order(
    order: OrderPayloadBody,
    *,
    checkout_token: Optional[str],
    request_metadata: Optional[Dict[str, Any]] = None,
    caller_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Proxy create_order to Agent API (/agent/v1/orders/create)."""
    order_metadata = dict(order.metadata or {})
    request_taxonomy = build_traffic_taxonomy(
        request_metadata or {},
        metadata=order_metadata,
        default_source_channel=str(
            order_metadata.get("source")
            or (request_metadata or {}).get("source")
            or ""
        ).strip()
        or None,
        default_query_source=str(
            order_metadata.get("query_source")
            or (request_metadata or {}).get("query_source")
            or ""
        ).strip()
        or None,
        default_protocol_name=str(
            order_metadata.get("protocol_name")
            or (request_metadata or {}).get("protocol_name")
            or "rest"
        ).strip()
        or "rest",
        default_commerce_surface=str(
            order_metadata.get("commerce_surface")
            or (request_metadata or {}).get("commerce_surface")
            or "agent_api"
        ).strip()
        or "agent_api",
    )
    order_metadata = attach_traffic_taxonomy(order_metadata, request_taxonomy)
    body = {
        "merchant_id": order.merchant_id,
        "customer_email": order.customer_email,
        **({"currency": order.currency} if order.currency else {}),
        **({"offer_id": order.offer_id} if order.offer_id else {}),
        **({"preferred_psp": order.preferred_psp} if order.preferred_psp else {}),
        **({"quote_id": order.quote_id} if order.quote_id else {}),
        **({"discount_codes": order.discount_codes} if isinstance(order.discount_codes, list) else {}),
        **({"selected_delivery_option": order.selected_delivery_option} if isinstance(order.selected_delivery_option, dict) else {}),
        **({"metadata": order_metadata} if order_metadata else {}),
        **({"selected_payment_offer_id": order.selected_payment_offer_id} if order.selected_payment_offer_id else {}),
        **({"payment_method_evidence": order.payment_method_evidence} if isinstance(order.payment_method_evidence, dict) else {}),
        **({"idempotency_key": order.idempotency_key} if order.idempotency_key else {}),
        "items": [
            {
                "merchant_id": item.merchant_id,
                "product_id": item.product_id,
                "product_title": item.product_title,
                **({"variant_id": item.variant_id} if item.variant_id else {}),
                **({"sku": item.sku} if item.sku else {}),
                **({"selected_options": item.selected_options} if isinstance(item.selected_options, dict) else {}),
                "quantity": item.quantity,
                "unit_price": item.unit_price,
                "subtotal": item.subtotal,
            }
            for item in order.items
        ],
        "shipping_address": {
            "name": order.shipping_address.name,
            "address_line1": order.shipping_address.address_line1,
            "address_line2": order.shipping_address.address_line2 or "",
            "city": order.shipping_address.city,
            **({"state": order.shipping_address.state} if order.shipping_address.state else {}),
            "country": order.shipping_address.country,
            "postal_code": order.shipping_address.postal_code,
            "phone": order.shipping_address.phone or "",
        },
        "customer_notes": order.customer_notes or "",
    }

    return await _proxy_agent_api(
        "POST", "/agent/v1/orders/create", body, checkout_token=checkout_token, caller_api_key=caller_api_key
    )


async def _handle_create_payment_link(
    payload: "CreatePaymentLinkPayload",
    *,
    checkout_token: Optional[str],
    caller_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Proxy create_payment_link to the Agent v2 hosted-checkout endpoint.

    POST /agent/v2/payments/checkout-sessions turns an EXISTING order (created moments
    earlier by the kernel's create_order) into a HOSTED Stripe Checkout page. The buyer
    pays on that page and the PSP webhook finalizes the order — so this NEVER charges and
    needs no payment authorization. The response is the backend's
    `{ "checkout_session": { "hosted_url", ... } }` shape, which the kernel executor reads
    verbatim (hosted_url -> checkout_url). order ownership + state are enforced upstream.
    """
    body: Dict[str, Any] = {"order_id": payload.order_id}
    if payload.customer_email:
        body["customer_email"] = payload.customer_email
    if isinstance(payload.shipping_address, dict) and payload.shipping_address:
        body["shipping_address"] = payload.shipping_address
    if payload.return_url:
        body["return_url"] = payload.return_url
    if payload.user_ref:
        # The hosted-checkout endpoint records the guest buyer reference for the session.
        body["buyer_ref"] = payload.user_ref

    return await _proxy_agent_api(
        "POST",
        "/agent/v2/payments/checkout-sessions",
        body,
        checkout_token=checkout_token,
        caller_api_key=caller_api_key,
    )


async def _handle_submit_payment(
    payment: PaymentPayloadBody,
    *,
    checkout_token: Optional[str],
    caller_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Proxy submit_payment to Agent API (/agent/v1/payments)."""
    # 将简单的 payment_method 字符串映射为 Agent Payment API 的结构化字段
    method_type = (payment.payment_method or "").strip() or "card"

    body = {
        "order_id": payment.order_id,
        "payment_method": {
            "type": method_type
        },
        # expected_amount / currency 目前仅用于前端自检，Agent Payments 会根据订单记录金额
        # 接收端的 Pydantic 模型不会使用这些字段，但保留在 body 中也无妨。
        "expected_amount": payment.expected_amount,
        "currency": payment.currency,
    }

    return await _proxy_agent_api(
        "POST", "/agent/v1/payments", body, checkout_token=checkout_token, caller_api_key=caller_api_key
    )


async def _handle_record_payment_offer_evidence(
    payload: RecordPaymentOfferEvidencePayload,
    *,
    checkout_token: Optional[str],
    caller_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    body = {
        **({"order_id": payload.order_id} if payload.order_id else {}),
        **({"quote_id": payload.quote_id} if payload.quote_id else {}),
        **({"merchant_id": payload.merchant_id} if payload.merchant_id else {}),
        **({"selected_payment_offer_id": payload.selected_payment_offer_id} if payload.selected_payment_offer_id else {}),
        "payment_method_evidence": payload.payment_method_evidence or {},
        **({"payment_offer_evidence": payload.payment_offer_evidence} if isinstance(payload.payment_offer_evidence, dict) else {}),
        "surface": payload.surface or "checkout",
        **({"event_type": payload.event_type} if payload.event_type else {}),
        **({"idempotency_key": payload.idempotency_key} if payload.idempotency_key else {}),
    }
    return await _proxy_agent_api(
        "POST",
        "/agent/v1/orders/payment-offer-evidence",
        body,
        checkout_token=checkout_token,
        caller_api_key=caller_api_key,
    )


INVOKE_SHORT_WAIT_SECONDS_RAW = os.getenv("AGENT_SHOP_INVOKE_MAX_WAIT_SECONDS")
try:
    INVOKE_SHORT_WAIT_SECONDS = float(INVOKE_SHORT_WAIT_SECONDS_RAW) if INVOKE_SHORT_WAIT_SECONDS_RAW else 0.0
    if INVOKE_SHORT_WAIT_SECONDS < 0:
        INVOKE_SHORT_WAIT_SECONDS = 0.0
except ValueError:
    INVOKE_SHORT_WAIT_SECONDS = 0.0

INVOKE_MULTI_BYPASS_QUEUE_SHOPPING = _env_bool(
    "AGENT_SHOP_MULTI_BYPASS_QUEUE_SHOPPING",
    True,
)


@router.post("/invoke")
async def invoke_shop_operation(
    request: ShopGatewayRequest,
    background_tasks: BackgroundTasks,
    http_request: Request,
) -> Dict[str, Any]:
    """
    Unified entrypoint for Shopping AI frontend & LLM agents.

    Supported operations:
    - find_products
    - get_product_detail
    - get_review_summary
    - list_sku_reviews
    - list_group_reviews
    - list_group_merchants
    - list_seller_feedback
    - list_review_entrypoints
    - resolve_review_intent
    - create_order       (demo-only)
    - create_payment_link (guest hosted checkout → /agent/v2/payments/checkout-sessions; no charge)
    - submit_payment     (demo-only)
    - record_payment_offer_evidence
    - find_similar_products

    The money operations (INVOKE_MONEY_OPERATIONS) answer 401
    CREDENTIAL_REQUIRED_FOR_MONEY_OPERATION without a checkout token or an active agent key
    (rollback: SHOP_INVOKE_MONEY_OPS_REQUIRE_CREDENTIAL=0).
    With SHOP_INVOKE_FORWARD_CALLER_KEY on, a money operation from a caller that presented its own
    agent key goes upstream with THAT key (default off: this service's key, as before).

    SHOP_INVOKE_KEYLESS_MODE=observe|enforce (default off): callers without a VERIFIED
    credential are logged and served as today (observe) or answered 401 CREDENTIAL_REQUIRED
    (enforce), whatever the operation.
    """
    operation = (request.operation or "").strip()
    checkout_token = (http_request.headers.get("x-checkout-token") or "").strip() or None

    keyless_mode = _invoke_keyless_mode()
    # The class the keyless step gave the request; None in off, where nothing classifies.
    credential_class: Optional[str] = None
    if keyless_mode != INVOKE_KEYLESS_MODE_ENFORCE:
        # off AND observe. Credential-less direct callers only — see the limiter's comment block.
        if not _request_carries_credential(http_request):
            if not _check_invoke_anon_rate_limit(_review_media_client_ip(http_request)):
                raise HTTPException(
                    status_code=429,
                    detail="Too many anonymous requests; slow down or authenticate with an API key.",
                    headers={"Retry-After": "60"},
                )
        if keyless_mode == INVOKE_KEYLESS_MODE_OBSERVE:
            # Classify and log only: it answers nothing.
            credential_class = await _observe_invoke_keyless(
                operation, http_request, checkout_token=checkout_token, metadata=request.metadata
            )
    else:
        # enforce: a caller without a VERIFIED credential is answered here (401, or 429 / 503),
        # before the money gate below and before any operation branch.
        credential_class = await _enforce_invoke_keyless(
            operation, http_request, checkout_token=checkout_token, metadata=request.metadata
        )

    # Money operations need a checkout token or an ACTIVE agent key; checked before the
    # payload is parsed and before anything is sent upstream (see INVOKE_MONEY_OPERATIONS).
    # It is given THIS checkout_token, the value every money handler forwards, and the class
    # above, so a key the keyless step looked up is not looked up again.
    await _require_credential_for_money_operation(
        operation, http_request, checkout_token=checkout_token, credential_class=credential_class
    )

    # Normalize metadata: allow creatorId/creatorName to be passed at payload top-level
    normalized_metadata = _normalize_gateway_request_metadata(
        metadata=request.metadata,
        payload=request.payload,
    )

    if operation == "find_products":
        normalized_find_products = _normalize_find_products_payload(request.payload)
        search_payload = (
            normalized_find_products.get("search")
            if isinstance(normalized_find_products, dict)
            else {}
        )
        if not isinstance(search_payload, dict):
            search_payload = {}

        merchant_id = str(
            search_payload.get("merchant_id") or search_payload.get("merchantId") or ""
        ).strip()
        if merchant_id:
            search_payload["merchant_id"] = merchant_id
            payload = FindProductsPayload(search=SearchFilters(**search_payload))
            return await _handle_find_products(
                payload.search,
                background_tasks,
                request_market=_request_market_for_multi(None, normalized_metadata),
            )

        # Backward-compatible fallback: treat non-merchant-scoped find_products as multi-search.
        multi_payload = FindProductsMultiPayload(
            **_normalize_find_products_multi_payload(request.payload)
        )
        multi_request_metadata = dict(normalized_metadata)
        multi_request_metadata["_pivot_shadow_schedule_suppressed"] = True
        result = await _handle_find_products_multi(
            multi_payload,
            multi_request_metadata,
            background_tasks,
        )
        if isinstance(result, dict):
            response_metadata = result.get("metadata")
            if not isinstance(response_metadata, dict):
                response_metadata = {}
            pivot_shadow_scheduled = _maybe_schedule_pivot_multi_shadow_compare(
                payload=multi_payload,
                request_metadata=normalized_metadata,
                background_tasks=background_tasks,
                served_result=result,
                source_normalized=_normalize_surface_source(normalized_metadata.get("source")),
                page=multi_payload.search.page or 1,
            )
            response_metadata = _apply_pivot_rollout_metadata(
                response_metadata,
                pivot_shadow_scheduled=pivot_shadow_scheduled,
            )
            response_metadata = _normalize_gateway_route_health(
                response_metadata,
                default_decision_node=str(response_metadata.get("query_source") or "cache_multi_intent"),
            )
            result["metadata"] = response_metadata
        return result

    if operation == "get_product_detail":
        payload = GetProductDetailPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.merchant_id = payload.product.merchant_id
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            return await _handle_get_product_detail(
                payload.product,
                background_tasks,
                request_market=_request_market_for_multi(None, normalized_metadata),
            )
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "get_review_summary":
        if not _reviews_enabled():
            raise HTTPException(status_code=404, detail="REVIEWS_DISABLED")
        payload = GetReviewSummaryPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.merchant_id = payload.sku.merchant_id
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            from services.reviews_service import get_review_summary_for_sku

            variant_id = payload.sku.variant_id
            if variant_id is not None and str(variant_id).strip() == "":
                variant_id = None

            review_summary = await get_review_summary_for_sku(
                merchant_id=payload.sku.merchant_id,
                platform=payload.sku.platform,
                platform_product_id=payload.sku.platform_product_id,
                variant_id=variant_id,
            )

            dv = _reviews_default_view_override()
            if dv and review_summary:
                review_summary["default_view"] = dv
            try:
                from observability.reviews_metrics import record_pdp_default_view

                if review_summary and isinstance(review_summary, dict):
                    record_pdp_default_view(str(review_summary.get("default_view") or "merchant"))
            except Exception:
                pass

            return {"review_summary": review_summary}
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "list_sku_reviews":
        if not _reviews_enabled():
            raise HTTPException(status_code=404, detail="REVIEWS_DISABLED")
        payload = ListSkuReviewsPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.merchant_id = payload.sku.merchant_id
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            from services.reviews_service import build_product_key, build_sku_key, list_product_reviews, list_sku_reviews

            f = payload.filters or ListSkuReviewsFilters()
            if bool(f.featured_only) and not _reviews_featured_enabled():
                return {"items": [], "next_cursor": None, "limit": int(f.limit or 20)}
            # If variant_id is omitted, treat as product-level listing across all variants.
            if payload.sku.variant_id is None or str(payload.sku.variant_id).strip() == "":
                product_key = build_product_key(
                    merchant_id=payload.sku.merchant_id,
                    platform=payload.sku.platform,
                    platform_product_id=payload.sku.platform_product_id,
                )
                return await list_product_reviews(
                    product_key=product_key,
                    has_media=bool(f.has_media),
                    rating=f.rating,
                    limit=int(f.limit or 20),
                    cursor=f.cursor,
                )
            sku_key = build_sku_key(
                merchant_id=payload.sku.merchant_id,
                platform=payload.sku.platform,
                platform_product_id=payload.sku.platform_product_id,
                variant_id=payload.sku.variant_id,
            )
            return await list_sku_reviews(
                sku_key=sku_key,
                featured_only=bool(f.featured_only),
                has_media=bool(f.has_media),
                rating=f.rating,
                limit=int(f.limit or 20),
                cursor=f.cursor,
            )
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "list_group_reviews":
        if not _reviews_enabled():
            raise HTTPException(status_code=404, detail="REVIEWS_DISABLED")
        payload = ListGroupReviewsPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.group_id = int(payload.group_id)
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            from services.reviews_service import list_group_reviews

            f = payload.filters or ListGroupReviewsFilters()
            if bool(f.featured_only) and not _reviews_featured_enabled():
                return {"items": [], "next_cursor": None, "limit": int(f.limit or 20)}
            return await list_group_reviews(
                group_id=int(payload.group_id),
                merchant_ids=f.merchant_ids,
                featured_only=bool(f.featured_only),
                has_media=bool(f.has_media),
                limit=int(f.limit or 20),
                cursor=f.cursor,
            )
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "list_group_merchants":
        if not _reviews_enabled():
            raise HTTPException(status_code=404, detail="REVIEWS_DISABLED")
        payload = ListGroupMerchantsPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.group_id = int(payload.group_id)
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            from services.reviews_service import get_group_counts_by_merchant

            counts = await get_group_counts_by_merchant(int(payload.group_id))
            return {"group_id": int(payload.group_id), "counts_by_merchant": counts}
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "list_seller_feedback":
        if not _reviews_enabled():
            raise HTTPException(status_code=404, detail="REVIEWS_DISABLED")
        payload = ListSellerFeedbackPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.merchant_id = payload.merchant_id
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            from services.reviews_service import list_seller_feedback

            return await list_seller_feedback(
                merchant_id=payload.merchant_id,
                limit=int(payload.limit or 20),
                cursor=payload.cursor,
            )
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "list_review_entrypoints":
        payload = ListReviewEntrypointsPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.merchant_id = payload.subject.merchant_id if payload.subject else None
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            read_allowed = bool(_reviews_enabled())
            write_allowed = False
            write_reason = "BUYER_SUBMIT_DISABLED"
            try:
                from services.buyer_reviews_service import buyer_submit_enabled, buyer_submit_merchant_allowed

                mid = ""
                try:
                    mid = (payload.subject.merchant_id if payload.subject else "") or ""
                except Exception:
                    mid = ""
                buyer_enabled = bool(buyer_submit_enabled())
                if not buyer_enabled:
                    write_allowed = False
                    write_reason = "BUYER_SUBMIT_DISABLED"
                elif not mid:
                    write_allowed = False
                    write_reason = "MISSING_SUBJECT"
                elif not bool(buyer_submit_merchant_allowed(mid)):
                    write_allowed = False
                    write_reason = "BUYER_SUBMIT_NOT_ALLOWED"
                else:
                    write_allowed = True
                    write_reason = "OK"
            except Exception:
                write_allowed = False
                write_reason = "BUYER_SUBMIT_DISABLED"

            items: List[Dict[str, Any]] = []

            # Read entrypoints (existing read path via invoke + review-media).
            for eid, prio in (
                ("PDP_SUMMARY", 100),
                ("PDP_TAB", 90),
                ("AGENT_CHAT_CARD", 80),
                ("SEARCH_SNIPPET", 30),
            ):
                items.append(
                    {
                        "entrypoint_id": eid,
                        "allowed": read_allowed,
                        "reason": "OK" if read_allowed else "REVIEWS_DISABLED",
                        "priority": prio,
                        "launch_modes": ["EMBED_CONFIG"],
                        "ui_spec": {"label": "Reviews"},
                        "policy_tags": ["reviews.read"],
                        "analytics_schema_version": 1,
                        "tracking_required_fields": ["entrypoint_id", "surface", "agent_id", "intent"],
                    }
                )

            # Write entrypoints (buyer submission flow, default gated by env flag).
            items.append(
                {
                    "entrypoint_id": "PDP_WRITE_REVIEW",
                    "allowed": write_allowed,
                    "reason": write_reason,
                    "priority": 70,
                    "launch_modes": ["EMBED_CONFIG"],
                    "ui_spec": {"label": "Write a review"},
                    "policy_tags": ["reviews.write"],
                    "analytics_schema_version": 1,
                    "tracking_required_fields": ["entrypoint_id", "surface", "agent_id", "intent"],
                }
            )

            return {"status": "success", "items": items}
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "resolve_review_intent":
        payload = ResolveReviewIntentPayload(**request.payload)
        http_request.state.operation = operation
        http_request.state.merchant_id = payload.subject.merchant_id
        started = time.time()
        status_code = 200
        error_detail = None
        try:
            intent = (payload.intent or "").strip().lower()
            if intent not in {"read", "write"}:
                raise HTTPException(status_code=400, detail="INVALID_INTENT")

            subject = payload.subject
            merchant_id = (subject.merchant_id or "").strip()
            platform = (subject.platform or "").strip().lower()
            platform_product_id = (subject.platform_product_id or "").strip()
            variant_id = (subject.variant_id or "").strip()

            tracking = {
                "entrypoint_id": payload.entrypoint_id,
                "intent": intent,
                "surface": payload.surface,
                "agent_id": payload.agent_id,
            }

            if intent == "read":
                allowed = bool(_reviews_enabled())
                if not allowed:
                    return {
                        "status": "success",
                        "allowed": False,
                        "reason": "REVIEWS_DISABLED",
                        "launch_mode": None,
                        "target": None,
                        "tracking": tracking,
                    }
                embed_config = {
                    "type": "reviews_read",
                    "invoke": {
                        "operation": "list_sku_reviews",
                        "payload": {
                            "sku": {
                                "merchant_id": merchant_id,
                                "platform": platform,
                                "platform_product_id": platform_product_id,
                                "variant_id": variant_id or None,
                            },
                            "filters": {"limit": 20},
                        },
                    },
                }
                return {
                    "status": "success",
                    "allowed": True,
                    "reason": "OK",
                    "launch_mode": "EMBED_CONFIG",
                    "target": {"embed_config": embed_config},
                    "tracking": tracking,
                }

            # intent == "write"
            write_allowed = False
            try:
                from services.buyer_reviews_service import buyer_submit_enabled, buyer_submit_merchant_allowed

                buyer_enabled = bool(buyer_submit_enabled())
                merchant_allowed = bool(buyer_submit_merchant_allowed(merchant_id))
                write_allowed = buyer_enabled and merchant_allowed
            except Exception:
                write_allowed = False

            if not write_allowed:
                reason = "BUYER_SUBMIT_DISABLED"
                try:
                    from services.buyer_reviews_service import buyer_submit_enabled

                    if bool(buyer_submit_enabled()):
                        reason = "BUYER_SUBMIT_NOT_ALLOWED"
                except Exception:
                    reason = "BUYER_SUBMIT_DISABLED"
                return {
                    "status": "success",
                    "allowed": False,
                    "reason": reason,
                    "launch_mode": None,
                    "target": None,
                    "tracking": tracking,
                }

            embed_config = {
                "type": "buyer_review_submission",
                "requirements": {
                    "auth": "Bearer submission_token",
                    "idempotency_header": "Idempotency-Key",
                    "submission_token_issue": "server_side_only",
                },
                "endpoints": {
                    "proof_exchange_path": "/buyer/reviews/v1/verification/exchange",
                    "create_review_path": "/buyer/reviews/v1/reviews",
                    "get_review_path_template": "/buyer/reviews/v1/reviews/{review_id}",
                    "attach_media_path_template": "/buyer/reviews/v1/reviews/{review_id}/media",
                },
                "subject": {
                    "merchant_id": merchant_id,
                    "platform": platform,
                    "platform_product_id": platform_product_id,
                    "variant_id": variant_id or None,
                },
            }
            return {
                "status": "success",
                "allowed": True,
                "reason": "OK",
                "launch_mode": "EMBED_CONFIG",
                "target": {"embed_config": embed_config},
                "tracking": tracking,
            }
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=max(0.0, time.time() - started),
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation == "create_order":
        payload = CreateOrderPayload(**request.payload)
        return await _handle_create_order(
            payload.order,
            checkout_token=checkout_token,
            request_metadata=normalized_metadata,
            caller_api_key=request_api_key(http_request),
        )

    if operation == "create_payment_link":
        payment_link_payload = CreatePaymentLinkPayload(**request.payload)
        return await _handle_create_payment_link(
            payment_link_payload,
            checkout_token=checkout_token,
            caller_api_key=request_api_key(http_request),
        )

    if operation == "find_products_multi":
        started = time.time()
        status_code = 200
        error_detail = None
        request_id = getattr(http_request.state, "request_id", None)
        payload = FindProductsMultiPayload(
            **_normalize_find_products_multi_payload(request.payload)
        )
        payload.search.limit = _clamp_search_limit(payload.search.limit, fallback=20)
        query_semantic_class = _classify_query_semantic_class(payload.search.query)
        source_normalized = _normalize_surface_source(normalized_metadata.get("source"))
        is_shopping_surface = _is_shopping_multi_source(source_normalized)
        page_request_id = (
            normalized_metadata.get("page_request_id")
            or normalized_metadata.get("pageRequestId")
        )
        dedup_cache_hit = False
        dedup_inflight_joined = False
        dedup_key: Optional[str] = None
        # This request's own observation of which market it resolved and bound. It rides in the
        # request's metadata dict -- captured by the queued closure below -- rather than a
        # ContextVar: the task queue starts waiting tasks from inside whichever request just
        # finished, so an ambient context would hand the observation to the wrong request.
        market_observation: Dict[str, Any] = {}
        try:
            multi_request_metadata = dict(normalized_metadata)
            multi_request_metadata["_pivot_shadow_schedule_suppressed"] = True
            multi_request_metadata[market_telemetry.OBSERVATION_KEY] = market_observation
            if INVOKE_MULTI_BYPASS_QUEUE_SHOPPING and is_shopping_surface:
                if MULTI_SEARCH_PAGE_REQUEST_DEDUP_ENABLED:
                    dedup_key = _build_multi_page_request_dedup_key(
                        payload=payload,
                        source_normalized=source_normalized,
                        page_request_id=page_request_id,
                    )
                if dedup_key:
                    cached_result = _multi_page_request_cache_get(dedup_key)
                    if isinstance(cached_result, dict):
                        dedup_cache_hit = True
                        result = cached_result
                    else:
                        inflight = _MULTI_SEARCH_PAGE_REQUEST_INFLIGHT.get(dedup_key)
                        if inflight is not None:
                            dedup_inflight_joined = True
                            result = copy.deepcopy(await inflight)
                        elif is_synthetic_call():
                            # Never the leader: a real request joining an eval leader would get its
                            # answer with every write skipped (services/synthetic_call.py).
                            result = await _handle_find_products_multi(
                                payload,
                                multi_request_metadata,
                                background_tasks,
                            )
                        else:
                            task = asyncio.create_task(
                                _handle_find_products_multi(
                                    payload,
                                    multi_request_metadata,
                                    background_tasks,
                                )
                            )
                            _MULTI_SEARCH_PAGE_REQUEST_INFLIGHT[dedup_key] = task
                            try:
                                result = await task
                                if isinstance(result, dict):
                                    _multi_page_request_cache_put(dedup_key, result)
                            finally:
                                _MULTI_SEARCH_PAGE_REQUEST_INFLIGHT.pop(dedup_key, None)
                else:
                    result = await _handle_find_products_multi(
                        payload,
                        multi_request_metadata,
                        background_tasks,
                    )
            else:
                session_id = _derive_session_id_for_multi(payload, normalized_metadata)
                creator_id_for_hash = (
                    payload.creator_id
                    or (payload.metadata.creator_id if payload.metadata else None)
                    or normalized_metadata.get("creator_id")
                )
                payload_key = {
                    "query": payload.search.query,
                    "category": payload.search.category,
                    "price_min": payload.search.price_min,
                    "price_max": payload.search.price_max,
                    "in_stock_only": payload.search.in_stock_only,
                    "creator_id": creator_id_for_hash,
                }
                payload_hash = AgentTaskManager.compute_payload_hash(
                    "find_products_multi", payload_key
                )
                task_id, future = await agent_task_manager.enqueue(
                    operation="find_products_multi",
                    session_id=session_id,
                    payload_hash=payload_hash,
                    coro_factory=lambda: _handle_find_products_multi(
                        payload, multi_request_metadata, background_tasks
                    ),
                )
                if INVOKE_SHORT_WAIT_SECONDS > 0:
                    try:
                        result = await asyncio.wait_for(
                            future, timeout=INVOKE_SHORT_WAIT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        # Short-wait budget exceeded; keep task running in the background.
                        result = {
                            "status": "pending",
                            "task_id": task_id,
                        }
                else:
                    result = await future

            elapsed_ms = round(max(0.0, (time.time() - started) * 1000.0), 1)
            if isinstance(result, dict):
                response_metadata = result.get("metadata")
                if not isinstance(response_metadata, dict):
                    response_metadata = {}
                response_metadata["gateway_latency_ms"] = elapsed_ms
                response_metadata["source_normalized"] = source_normalized
                response_metadata["shopping_surface_detected"] = is_shopping_surface
                if request_id:
                    response_metadata["request_id"] = request_id
                if page_request_id:
                    response_metadata["page_request_id"] = page_request_id
                if dedup_key:
                    response_metadata["page_request_dedup_enabled"] = True
                    response_metadata["page_request_dedup_cache_hit"] = dedup_cache_hit
                    response_metadata["page_request_dedup_inflight_joined"] = dedup_inflight_joined
                pivot_shadow_scheduled = _maybe_schedule_pivot_multi_shadow_compare(
                    payload=payload,
                    request_metadata=normalized_metadata,
                    background_tasks=background_tasks,
                    served_result=result,
                    source_normalized=source_normalized,
                    page=payload.search.page or 1,
                    dedup_cache_hit=dedup_cache_hit,
                    dedup_inflight_joined=dedup_inflight_joined,
                )
                response_metadata = _apply_pivot_rollout_metadata(
                    response_metadata,
                    pivot_shadow_scheduled=pivot_shadow_scheduled,
                )
                response_metadata.setdefault("query_semantic_class", query_semantic_class)
                response_metadata = _normalize_gateway_route_health(
                    response_metadata,
                    default_decision_node=str(response_metadata.get("query_source") or "cache_multi_intent"),
                )
                route_health = response_metadata.get("route_health")
                if isinstance(route_health, dict):
                    fallback_reason = route_health.get("fallback_reason")
                    route_health["fallback_reason"] = fallback_reason
                    response_metadata["fallback_reason"] = fallback_reason
                    response_metadata["route_health"] = route_health
                result["metadata"] = response_metadata
                try:
                    products = result.get("products")
                    has_products = isinstance(products, list) and len(products) > 0
                    query_source = str(response_metadata.get("query_source") or "unknown")
                    mode = "shopping_surface" if is_shopping_surface else "multi_search"
                    record_catalog_search(
                        mode=mode,
                        path=query_source,
                        result="ok" if has_products else "no_candidates",
                        duration_seconds=max(0.0, time.time() - started),
                    )
                except Exception:
                    pass
            return result
        except asyncio.CancelledError:
            # Client disconnected; best-effort cancellation.
            status_code = 499
            error_detail = "client_disconnect"
            try:
                if "task_id" in locals():
                    await agent_task_manager.cancel(task_id, reason="client_disconnect")
            except Exception:
                pass
            raise
        except HTTPException as e:
            status_code = int(e.status_code)
            error_detail = str(e.detail)
            raise
        except Exception as e:
            status_code = 500
            error_detail = type(e).__name__
            raise
        finally:
            duration_seconds = max(0.0, time.time() - started)
            # One market record per find_products_multi request, on every outcome -- success,
            # HTTPException, disconnect. It cannot fail the request: any error is recorded as
            # such instead of the fields.
            # Through market_telemetry.emit, NOT logger.info(..., extra=...): on this module's logger
            # INFO is never emitted in prod and `extra` is never rendered (review of this PR,
            # confirmed on prod logs). emit writes one JSON line Cloud Run stores as jsonPayload.
            try:
                market_telemetry.emit({
                    "status_code": status_code,
                    "source": source_normalized,
                    "duration_ms": round(duration_seconds * 1000.0, 1),
                    **market_telemetry.build_record(
                        raw_payload=request.payload,
                        envelope_metadata=request.metadata,
                        observation=market_observation,
                        result=locals().get("result"),
                        dedup_cache_hit=dedup_cache_hit,
                        dedup_inflight_joined=dedup_inflight_joined,
                    ),
                })
            except Exception as telemetry_error:  # pragma: no cover - defensive
                market_telemetry.emit({"market_telemetry_error": str(telemetry_error)[:120]})
            if duration_seconds >= 2.0:
                logger.info(
                    "multi.invoke.slow",
                    extra={
                        "source": source_normalized,
                        "is_shopping_surface": is_shopping_surface,
                        "query": payload.search.query,
                        "page_request_id": (
                            normalized_metadata.get("page_request_id")
                            or normalized_metadata.get("pageRequestId")
                        ),
                        "duration_ms": round(duration_seconds * 1000.0, 1),
                    },
                )
            try:
                from observability.reviews_metrics import record_invoke

                record_invoke(
                    operation=operation,
                    status_code=status_code,
                    duration_seconds=duration_seconds,
                    error_detail=error_detail,
                )
            except Exception:
                pass

    if operation in ("offers.resolve", "offers_resolve", "offersResolve"):
        payload = OffersResolvePayload(
            **_normalize_offers_resolve_payload(request.payload)
        )
        return await _handle_offers_resolve_entry(
            payload, normalized_metadata, background_tasks,
            caller_api_key=request_api_key(http_request),
            caller_assertion=(
                http_request.headers.get(ISSUING_AGENT_ASSERTION_HEADER) if http_request is not None else None
            ),
        )

    if operation == "find_similar_products":
        payload = FindSimilarProductsPayload(**request.payload)
        session_id = _derive_session_id_for_similar(payload, normalized_metadata)
        creator_id_for_hash = (
            payload.creator_id
            or (payload.metadata.creator_id if payload.metadata else None)
            or normalized_metadata.get("creator_id")
        )
        payload_key = {
            "product_id": payload.product_id,
            "creator_id": creator_id_for_hash,
            "strategy": payload.strategy,
            "limit": payload.limit,
        }
        payload_hash = AgentTaskManager.compute_payload_hash(
            "find_similar_products", payload_key
        )
        task_id, future = await agent_task_manager.enqueue(
            operation="find_similar_products",
            session_id=session_id,
            payload_hash=payload_hash,
            coro_factory=lambda: _handle_find_similar_products(
                payload, normalized_metadata, background_tasks
            ),
        )
        try:
            if INVOKE_SHORT_WAIT_SECONDS > 0:
                try:
                    return await asyncio.wait_for(future, timeout=INVOKE_SHORT_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    return {
                        "status": "pending",
                        "task_id": task_id,
                    }
            return await future
        except asyncio.CancelledError:
            await agent_task_manager.cancel(task_id, reason="client_disconnect")
            raise

    if operation == "submit_payment":
        payload = SubmitPaymentPayload(**request.payload)
        return await _handle_submit_payment(
            payload.payment,
            checkout_token=checkout_token,
            caller_api_key=request_api_key(http_request),
        )

    if operation == "record_payment_offer_evidence":
        payload = RecordPaymentOfferEvidencePayload(**request.payload)
        return await _handle_record_payment_offer_evidence(
            payload,
            checkout_token=checkout_token,
            caller_api_key=request_api_key(http_request),
        )

    # For now we only support product operations here.
    raise HTTPException(
        status_code=400,
        detail=f"Unsupported operation: {operation}",
    )


@router.get("/review-media/{public_id}")
async def get_review_media(public_id: str, request: Request) -> Response:
    """
    Serves imported review media by unguessable public_id.
    Requires exp+sig query params (HMAC) and applies IP rate limiting.
    """
    started = time.time()
    status_code = 200
    bytes_served = 0
    sig_fail_reason: Optional[str] = None
    rate_limited = False
    try:
        if not _reviews_enabled():
            status_code = 404
            raise HTTPException(status_code=404, detail="REVIEWS_DISABLED")
        request.state.operation = "review_media"

        ip = _review_media_client_ip(request)
        if not _check_review_media_rate_limit(ip):
            rate_limited = True
            status_code = 429
            raise HTTPException(status_code=429, detail="RATE_LIMITED")

        exp_raw = (request.query_params.get("exp") or "").strip()
        sig = (request.query_params.get("sig") or "").strip()
        if not exp_raw or not sig:
            status_code = 403
            sig_fail_reason = "missing"
            raise HTTPException(status_code=403, detail="SIGNATURE_REQUIRED")

        try:
            exp = int(exp_raw)
        except Exception:
            status_code = 403
            sig_fail_reason = "bad_exp"
            raise HTTPException(status_code=403, detail="BAD_SIGNATURE")

        from services.reviews_service import (
            verify_review_media_signature_with_reason,
            _allow_legacy_review_media_id,
            _reviews_media_s3_client,
        )

        ok, reason = verify_review_media_signature_with_reason(public_id=public_id, exp=exp, sig=sig)
        if not ok:
            status_code = 403
            sig_fail_reason = reason
            raise HTTPException(status_code=403, detail="BAD_SIGNATURE")

        media_row = await database.fetch_one(
            """
            SELECT m.id, m.public_id, m.type, m.file_path, m.file_hash
            FROM media_assets m
            JOIN product_reviews r ON r.id = m.review_id
            WHERE m.status = 'active'
              AND r.status IN ('active', 'under_review', 'folded')
              AND (
                m.public_id = :pid
                OR (:allow_legacy = true AND m.public_id IS NULL AND m.id = :legacy_id)
              )
            LIMIT 1
            """,
            {
                "pid": str(public_id),
                "allow_legacy": bool(_allow_legacy_review_media_id()),
                "legacy_id": int(public_id) if public_id.isdigit() else -1,
            },
        )
        if not media_row:
            status_code = 404
            raise HTTPException(status_code=404, detail="MEDIA_NOT_FOUND")

        etag = str(media_row["file_hash"] or "").strip() or None
        if etag and (request.headers.get("if-none-match") or "").strip() == f"\"{etag}\"":
            resp = Response(status_code=304)
            _set_media_cache_headers(resp, etag)
            return resp

        file_path_raw = str(media_row["file_path"] or "").strip()

        # S3-backed media: file_path is stored as `s3://bucket/key`.
        if file_path_raw.startswith("s3://"):
            try:
                import asyncio
                from starlette.concurrency import iterate_in_threadpool
                from starlette.responses import StreamingResponse
            except Exception:
                status_code = 500
                raise HTTPException(status_code=500, detail="MEDIA_STORAGE_UNAVAILABLE")

            # Parse `s3://bucket/key`
            try:
                rest = file_path_raw[len("s3://") :]
                bucket, key = rest.split("/", 1)
            except Exception:
                status_code = 404
                raise HTTPException(status_code=404, detail="MEDIA_NOT_FOUND")

            client = _reviews_media_s3_client()
            if client is None:
                status_code = 500
                raise HTTPException(status_code=500, detail="MEDIA_STORAGE_UNAVAILABLE")

            try:
                obj = await asyncio.to_thread(client.get_object, Bucket=bucket, Key=key)
                body = obj["Body"]
                content_type = (obj.get("ContentType") or "").strip() or "application/octet-stream"
                content_length = obj.get("ContentLength")
            except Exception:
                status_code = 404
                raise HTTPException(status_code=404, detail="MEDIA_FILE_MISSING")

            # Streaming body is blocking; run iteration in a threadpool.
            resp = StreamingResponse(
                iterate_in_threadpool(body.iter_chunks(chunk_size=1024 * 1024)),
                media_type=content_type,
            )
            if content_length is not None:
                try:
                    resp.headers["Content-Length"] = str(int(content_length))
                except Exception:
                    pass
            _set_media_cache_headers(resp, etag)
            return resp

        # Default: local disk media under REVIEWS_IMPORT_DIR.
        file_path = os.path.realpath(file_path_raw)
        if not file_path or not os.path.exists(file_path):
            status_code = 404
            raise HTTPException(status_code=404, detail="MEDIA_FILE_MISSING")

        # Safety: only serve from REVIEWS_IMPORT_DIR.
        base = _reviews_media_import_dir()
        if not file_path.startswith(base + os.sep) and file_path != base:
            status_code = 404
            raise HTTPException(status_code=404, detail="MEDIA_NOT_FOUND")

        media_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        bytes_served = int(os.path.getsize(file_path)) if os.path.exists(file_path) else 0
        resp = FileResponse(file_path, media_type=media_type)
        _set_media_cache_headers(resp, etag)
        return resp
    except HTTPException as e:
        status_code = int(e.status_code)
        raise
    finally:
        try:
            from observability.reviews_metrics import record_media_request

            record_media_request(
                status_code=status_code,
                duration_seconds=max(0.0, time.time() - started),
                bytes_served=bytes_served,
                sig_fail_reason=sig_fail_reason,
                rate_limited=rate_limited,
            )
        except Exception:
            pass
