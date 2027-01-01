"""
Agent 专用 API 路由
为 AI Agent 提供优化的电商接口
"""

from services import buyer_identity_provenance as provenance
from services.synthetic_call import is_synthetic_call
from services.seed_live_lookup import LIVE_LOOKUP_KEY, live_lookup_enabled, live_lookup_for_search
from services.seed_option_evidence import LISTED_OPTIONS_KEY, listed_options_enabled, listed_options_for_search
from services.seed_variant_options import normalize_seed_variant_options
from services.catalog_variant_observation import project_variant_observation, public_seed_data
from services import agent_search_gateway_proxy, discovery_budget
from config.settings import settings as _app_settings
from services.merchant_store_service import get_merchant_active_stores, get_primary_store
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query, Header, Response, Request
from fastapi import params as fastapi_params
from fastapi.responses import JSONResponse
from services.test_merchant_policy import get_excluded_merchant_ids
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Awaitable, Callable
from decimal import Decimal
from datetime import datetime, timedelta
from collections import OrderedDict
import asyncio
import hashlib
import inspect
import json
import random
import os
import re
import time
from types import SimpleNamespace
from urllib.parse import urlparse

from models.order import CreateOrderRequest, OrderResponse, RecordPaymentOfferEvidenceRequest
from models.catalog import PivotPaymentContext
from models.standard_product import StandardProduct
from mvp.idempotency import PostgresIdempotencyStore
from db.database import database
from db.merchant_onboarding import get_merchant_onboarding
from db.orders import (
    OrderQuoteClaimUnavailable,
    find_replayable_order_for_create,
    get_order,
    get_orders_by_merchant,
    read_quote_claim_holder,
    update_order,
    update_payment_info,
)
from routes.refund_api import process_refund
from routes.order_routes import cancel_order as admin_cancel_order
from routes.fulfillment_api import track_order_fulfillment
import routes.order_routes as order_routes_module
from routes.agent_auth import (
    AgentContext,
    ensure_checkout_token_order_access,
    get_agent_context,
    has_no_merchant_scope,
    log_agent_request,
)
from routes.agent_order_owner_check import (
    MODE_OFF as ORDER_OWNER_CHECK_OFF,
    ROUTE_PAYMENT_CONFIRM,
    ROUTE_PAYMENT_OFFER_EVIDENCE,
    check_order_owner,
    order_owner_check_mode,
)
from routes.agent_user_auth import AgentUserContext, get_agent_user_context
from utils.logger import logger
from utils.agent_search_intent import infer_query_overrides
from services.product_query_service import get_products_hybrid
from services.quote_service import QuoteError, require_quote_for_caller
from services.commerce_execution_policy import (
    COMMERCE_PATH_PIVOTA_DIRECT_QUOTE_FIRST,
    SURFACE_PUBLIC_AGENT_PURCHASE,
    cache_estimate_execution_policy,
    resolve_commerce_execution_policy,
)
from services.agent_governance import validate_request_compat
from services.outbound_links_service import (
    DEFAULT_DISCLOSURE_TEXT,
    DEFAULT_UTM_TEMPLATE,
    apply_utm,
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
from services.seller_admission import exclusion_check as _seller_exclusion
from services.external_seed_card_rank import rerank_external_cards
from services.external_seed_search import (
    EXTERNAL_SEED_SERVING_SELECT_LIST as _EXTERNAL_SEED_SERVING_SELECT_LIST,
    build_seed_quarantine_anti_join as _seed_quarantine_clause,
    seed_exclusion_clause as _seed_exclusion_clause,
    TITLE_PAGE_CAP,
    SeedReadWindow,
    matches_displayed_seed_title,
    dedupe_external_seed_rows,
    fetch_external_seed_rows,
    seed_search_terms,
)
from services.external_referral_readiness import (
    external_referral_live_verification_reasons,
    should_block_external_referral_runtime,
)
from services.offer_buyability import expected_currency_for_market
from utils.market_code import iso2_market
from services.agent_ranking_service import (
    AgentRankingFeatures,
    get_agent_ranking_config,
    hydrate_quality_and_enrichment,
    passes_agent_gating,
    compute_agent_ranking_score,
    serialize_features_for_log,
)
from services.product_exposure_service import (
    AGENT_PUSH_STATUS_EXCLUDED,
    build_agent_push_projection_from_standard_product,
)
from services.merchant_payment_initiation_service import (
    _build_payment_surface_contract,
    _normalize_payment_status,
    build_payment_action,
)
from services.merchant_psp_config_service import (
    build_runtime_adapter_kwargs,
    fetch_active_runtime_merchant_psp,
)
from services.payment_offer_evidence_service import (
    emit_payment_offer_analytics_event,
    enrich_product_cards_with_payment_offers,
    UNREAD_PAYMENT_CONTEXT,
    payment_context_from_mapping,
    redact_payment_method_evidence,
    stable_payment_offer_hash,
)
from services.refund_observability import build_order_refund_tracking_payload
from services.seed_data_egress_projection import (
    replace_lone_surrogates,
    serve_detail_product,
    serve_search_products,
)
from services.order_confirmation_email_service import order_confirmation_email_enabled
from db.agent_product_events import log_product_events
from config.feature_flags import ENABLE_QUOTE_FIRST_ORDER_CREATE
from db.products import get_cached_products
from observability.reliability_metrics import (
    record_catalog_search,
    record_catalog_upstream_fallback,
)
from services.traffic_taxonomy_service import attach_traffic_taxonomy, build_traffic_taxonomy
import uuid
from db.merchant_order_sync_jobs import enqueue_merchant_order_create

from routes.reviews_invitation_issuer import mint_invitations_from_paid_order
from utils.transient_errors import (
    ORDER_QUOTE_GUARD_UNAVAILABLE,
    ORDER_REPLAY_LOOKUP_UNAVAILABLE,
    commerce_path_unknown_http_exception_fields,
    db_busy_http_exception,
    is_asyncpg_busy_error,
    order_existence_unknown_http_exception_fields,
)


router = APIRouter(prefix="/agent/v1", tags=["agent-api"])

_AGENT_ORDER_IDEMPOTENCY_STORE = PostgresIdempotencyStore()
_ORDER_CREATE_LOCKS: Dict[str, asyncio.Lock] = {}
_ORDER_EVENT_ORDER_TOTAL_TYPES = {
    "order_created",
    "payment_succeeded",
    "shopify_discount_reconciliation",
    "shopify_order_created",
    "tender_transaction_webhook",
    "order_updated_webhook",
    "shopify_order_webhook",
}


def _decision_layer_dict(metadata: Any) -> Dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    node = metadata.get("decision_layer")
    return node if isinstance(node, dict) else {}


def _first_nonempty_string(*values: Any) -> Optional[str]:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return None


def _extract_decision_id_from_metadata(metadata: Any) -> Optional[str]:
    if not isinstance(metadata, dict):
        return None
    node = _decision_layer_dict(metadata)
    request_context = metadata.get("request_context") if isinstance(metadata.get("request_context"), dict) else {}
    agent_v2 = metadata.get("agent_v2") if isinstance(metadata.get("agent_v2"), dict) else {}
    return _first_nonempty_string(
        node.get("decision_id"),
        node.get("agent_decision_id"),
        metadata.get("decision_id"),
        metadata.get("agent_decision_id"),
        request_context.get("decision_id"),
        agent_v2.get("decision_id"),
    )


def _extract_checkout_decision_id_from_metadata(metadata: Any) -> Optional[str]:
    if not isinstance(metadata, dict):
        return None
    node = _decision_layer_dict(metadata)
    return _first_nonempty_string(node.get("checkout_decision_id"), metadata.get("checkout_decision_id"))


def _extract_decision_product_refs(metadata: Any) -> Dict[str, Optional[str]]:
    if not isinstance(metadata, dict):
        return {"content_key": None, "catalog_offer_id": None}
    node = _decision_layer_dict(metadata)
    content_key = _first_nonempty_string(node.get("content_key"), metadata.get("content_key"))
    catalog_offer_id = _first_nonempty_string(
        node.get("catalog_offer_id"),
        metadata.get("catalog_offer_id"),
        metadata.get("offer_id"),
    )
    return {"content_key": content_key, "catalog_offer_id": catalog_offer_id}

EXTERNAL_SEED_MERCHANT_ID = "external_seed"
DEFAULT_EXTERNAL_SEED_MARKET = "US"

_TERMINAL_CONFIRM_PAYMENT_STATUSES = {
    "payment_failed",
    "cancelled",
    "refunded",
    "partially_refunded",
}


def _report_order_confirmation_email_exception(exc: Exception, *, order_id: str, operation: str) -> None:
    try:
        from config.sentry_config import capture_exception

        capture_exception(
            exc,
            {
                "component": "agent_confirm_payment",
                "operation": operation,
                "order_id": order_id,
            },
        )
    except Exception:
        logger.debug("order confirmation email reporting failed", exc_info=True)


async def _send_order_confirmation_email_background(order_id: str) -> None:
    try:
        from services.order_confirmation_email_service import send_order_confirmation_email_once

        await send_order_confirmation_email_once(order_id)
    except Exception as exc:
        logger.warning(
            "order_confirmation_email.background_failed order_id=%s error=%s",
            order_id,
            type(exc).__name__,
        )
        _report_order_confirmation_email_exception(exc, order_id=order_id, operation="background_send")


def _maybe_enqueue_order_confirmation_email(
    *,
    background_tasks: BackgroundTasks,
    order: Dict[str, Any],
) -> None:
    try:
        if not order_confirmation_email_enabled():
            return

        order_id = str(order.get("order_id") or "").strip()
        if not order_id or not str(order.get("customer_email") or "").strip():
            return

        metadata = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
        if str(metadata.get("order_confirmation_email_sent_at") or "").strip():
            return

        background_tasks.add_task(_send_order_confirmation_email_background, order_id)
    except Exception as exc:
        oid = str(order.get("order_id") or "").strip() if isinstance(order, dict) else ""
        logger.warning(
            "order_confirmation_email.enqueue_failed order_id=%s error=%s",
            oid,
            type(exc).__name__,
        )
        _report_order_confirmation_email_exception(exc, order_id=oid, operation="enqueue")


def _set_request_taxonomy_state(request: Optional[Request], taxonomy: Optional[Dict[str, Any]]) -> None:
    if request is None or taxonomy is None:
        return
    try:
        request.state.traffic_taxonomy = dict(taxonomy)
    except Exception:
        return


def _is_stamped_test_order_create(merchant_id: Optional[str]) -> bool:
    """O-07: whether a just-created order is test traffic that create_order stamped (the rig
    merchant / probe legs of services.test_traffic; the canary does not create through this
    route). False whenever TEST_TRAFFIC_STAMP_ENABLED is off, so counting is then unchanged."""
    from services import test_traffic

    if not test_traffic.stamp_enabled():
        return False
    return test_traffic.is_test_traffic(merchant_ids=[merchant_id])


def _enqueue_agent_create_order_background_task(
    step_name: str,
    order_id: Any,
    awaitable_factory: Callable[[], Awaitable[Any]],
) -> None:
    async def _runner() -> None:
        try:
            await awaitable_factory()
        except Exception as exc:  # noqa: BLE001
            logger.warning("background %s failed: %s", step_name, str(exc)[:200])

    asyncio.create_task(_runner())
    logger.info(
        "[AgentAPI][PERF] step=%s.enqueued duration_ms=0 order=%s",
        step_name,
        order_id,
    )


def _build_confirm_payment_action_from_order(order: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    redirect_url = str(order.get("redirect_url") or "").strip() or None
    client_secret = str(order.get("client_secret") or "").strip() or None
    psp_used = str(order.get("psp_used") or "").strip().lower() or None

    if redirect_url:
        return {"type": "redirect_url", "url": redirect_url}
    if client_secret and client_secret.startswith("http"):
        return {"type": "redirect_url", "url": client_secret}
    if psp_used == "adyen" and client_secret:
        return {"type": "adyen_session", "client_secret": client_secret}
    if psp_used == "stripe" and client_secret:
        return {"type": "stripe_client_secret", "client_secret": client_secret}
    if psp_used == "checkout" and client_secret:
        return {"type": "checkout_session", "client_secret": client_secret}
    return None


def _resolve_confirm_payment_contract(
    order: Dict[str, Any],
) -> tuple[str, Optional[str], Optional[Dict[str, Any]], Dict[str, Any]]:
    payment_action = _build_confirm_payment_action_from_order(order)
    surface_contract = _build_payment_surface_contract(payment_action)
    normalized_payment_status, payment_status_raw = _normalize_payment_status(order.get("payment_status"))

    if normalized_payment_status == "unknown":
        raw_token = str(order.get("payment_status") or "").strip().lower()
        if raw_token in {"awaiting_payment", "unpaid"}:
            normalized_payment_status = "pending"
            payment_status_raw = raw_token

    return normalized_payment_status, payment_status_raw, payment_action, surface_contract


def _coerce_json_object(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _format_agent_order_payment_instructions(
    psp_type: str,
    payment_action: Optional[Dict[str, Any]],
    client_secret: Optional[str] = None,
) -> str:
    if psp_type == "adyen":
        return (
            "Use payment_action.type='adyen_session' with payment_action.client_secret "
            "(sessionData) to initialize Adyen Drop-in."
        )
    if payment_action and payment_action.get("type") == "redirect_url":
        return (
            "Redirect the shopper to payment_action.url to complete the payment, then wait "
            "for webhook/order status to update."
        )
    if not payment_action and not str(client_secret or "").strip():
        return "Payment initiation is unavailable; retry PSP payment creation before asking the shopper to pay."
    return "Use client_secret for Stripe payment confirmation"


async def _build_agent_order_payment_surface(order: Dict[str, Any]) -> Dict[str, Any]:
    merchant_id = str(order.get("merchant_id") or "").strip()
    psp_type = str(order.get("psp_used") or "stripe").strip().lower() or "stripe"
    client_secret = str(order.get("client_secret") or "").strip() or None
    payment_intent_id = str(order.get("payment_intent_id") or "").strip() or None
    payment_action: Optional[Dict[str, Any]] = None

    if client_secret:
        raw_response: Dict[str, Any] = {}
        if merchant_id and psp_type:
            runtime_row = None
            try:
                runtime_row = await fetch_active_runtime_merchant_psp(
                    merchant_id=merchant_id,
                    provider=psp_type,
                )
            except Exception:
                runtime_row = None
            if runtime_row:
                try:
                    adapter_kwargs = build_runtime_adapter_kwargs(
                        psp_type,
                        api_key=runtime_row.get("api_key"),
                        account_id=runtime_row.get("account_id"),
                        provider_config=runtime_row.get("provider_config"),
                        environment=runtime_row.get("environment"),
                        secret_key=runtime_row.get("secret_key"),
                    )
                    if psp_type == "stripe":
                        if adapter_kwargs.get("public_key"):
                            raw_response["public_key"] = adapter_kwargs["public_key"]
                        if adapter_kwargs.get("account_id"):
                            raw_response["stripe_account"] = adapter_kwargs["account_id"]
                    elif psp_type == "adyen":
                        if adapter_kwargs.get("client_key"):
                            raw_response["clientKey"] = adapter_kwargs["client_key"]
                    elif psp_type == "checkout":
                        if adapter_kwargs.get("public_key"):
                            raw_response["public_key"] = adapter_kwargs["public_key"]
                        if adapter_kwargs.get("processing_channel_id"):
                            raw_response["processing_channel_id"] = adapter_kwargs["processing_channel_id"]
                except Exception:
                    raw_response = {}

        payment_action = build_payment_action(
            SimpleNamespace(
                id=payment_intent_id,
                client_secret=client_secret,
                raw_response=raw_response,
                psp_type=psp_type,
            ),
            psp_used=psp_type,
        )

    return {
        "psp": psp_type,
        "client_secret": client_secret,
        "payment_intent_id": payment_intent_id,
        "payment_action": payment_action,
        "instructions": _format_agent_order_payment_instructions(
            psp_type,
            payment_action,
            client_secret,
        ),
    }


async def _build_agent_order_create_response_from_order(order: Dict[str, Any]) -> Dict[str, Any]:
    metadata = _coerce_json_object(order.get("metadata"))
    pricing_quote = _coerce_json_object(metadata.get("pricing_quote"))
    payment = await _build_agent_order_payment_surface(order)
    created_at = order.get("created_at")
    created_at_iso = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or "")
    total_amount = float(order.get("total") or 0.0)
    currency = str(order.get("currency") or "USD")

    response: Dict[str, Any] = {
        "status": "success",
        "order_id": str(order.get("order_id") or ""),
        "merchant_id": str(order.get("merchant_id") or ""),
        "total": str(order.get("total") or 0),
        "total_amount": total_amount,
        "currency": currency,
        "presentment_currency": currency,
        "charge_currency": currency,
        "settlement_currency": None,
        "payment": payment,
        "tracking": {
            "agent_session_id": order.get("agent_session_id"),
            "created_at": created_at_iso,
        },
    }

    mvp_meta = _coerce_json_object(metadata.get("mvp"))
    offers = mvp_meta.get("offers")
    preflight = mvp_meta.get("preflight")
    if isinstance(offers, list):
        response["offers"] = offers
    if isinstance(preflight, list):
        response["preflight"] = preflight

    if pricing_quote:
        response["pricing"] = pricing_quote.get("pricing")
        response["promotion_lines"] = pricing_quote.get("promotion_lines") or []
        response["discount_evidence"] = pricing_quote.get("discount_evidence") or {}
        response["payment_offer_evidence"] = pricing_quote.get("payment_offer_evidence") or {}
        response["payment_pricing"] = pricing_quote.get("payment_pricing") or {}
        response["savings_presentation"] = pricing_quote.get("savings_presentation") or {}
        response["line_items"] = pricing_quote.get("line_items") or []
        response["quote"] = {
            "quote_id": pricing_quote.get("quote_id"),
            "expires_at": pricing_quote.get("expires_at"),
            "engine": pricing_quote.get("engine"),
            "engine_ref": pricing_quote.get("engine_ref"),
        }
        q_currency = (
            pricing_quote.get("charge_currency")
            or pricing_quote.get("presentment_currency")
            or pricing_quote.get("currency")
        )
        if q_currency:
            response["presentment_currency"] = q_currency
            response["charge_currency"] = q_currency
        q_settlement = pricing_quote.get("settlement_currency")
        if q_settlement:
            response["settlement_currency"] = q_settlement

    execution_policy = metadata.get("execution_policy") if isinstance(metadata.get("execution_policy"), dict) else None
    if metadata.get("commerce_path"):
        response["commerce_path"] = metadata.get("commerce_path")
    if execution_policy:
        response["execution_policy"] = execution_policy
    if "legacy_or_fallback" in metadata:
        response["legacy_or_fallback"] = bool(metadata.get("legacy_or_fallback"))
    if metadata.get("validation_authority"):
        response["validation_authority"] = metadata.get("validation_authority")

    return response


def _order_create_replay_owner(context: Any) -> Dict[str, Optional[str]]:
    """Who an order-create replay belongs to: the calling agent, and a checkout token's session.

    Every REST partner reaches the same merchants, and the idempotency key is the caller's own
    string, so replay (both the response cache and the order lookup) is scoped to the calling
    agent. A checkout token is narrowed further to its own intent: the hosted page must not replay
    an order its agent created elsewhere.
    """
    agent_id = str(getattr(context, "agent_id", None) or "").strip() or None
    intent_id = None
    token_payload = getattr(context, "checkout_token_payload", None)
    if isinstance(token_payload, dict):
        intent_id = str(token_payload.get("intent_id") or "").strip() or None
    return {"agent_id": agent_id, "intent_id": intent_id}


def _order_create_idempotency_cache_key(
    idempotency_key: Optional[str],
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
) -> Optional[str]:
    """The idempotency-store key for an order create, namespaced by its owner (None = no caching)."""
    key = str(idempotency_key or "").strip()
    agent = str(agent_id or "").strip()
    if not key or not agent:
        return None
    intent = str(intent_id or "").strip()
    if intent:
        return f"agent:{agent}:intent:{intent}:{key}"
    return f"agent:{agent}:{key}"


async def _get_cached_agent_order_create_response(
    idempotency_key: Optional[str],
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
) -> Any:
    """The cached order-create response for this owner's key, or None.

    Entries are stored under the owner-namespaced key. Entries written before that (under the bare
    key, kept for the idempotency TTL) are still replayed, byte for byte, but only when the order
    they name is this caller's: its `agent_id`, and for a checkout token its intent. Anything else is
    a miss, so another agent's entry never answers. The legacy read can go once the TTL has passed.
    """
    cache_key = _order_create_idempotency_cache_key(
        idempotency_key,
        agent_id=agent_id,
        intent_id=intent_id,
    )
    if not cache_key:
        return None
    record = await _AGENT_ORDER_IDEMPOTENCY_STORE.get(scope="order_create", key=cache_key)
    if record is not None:
        return record
    legacy_key = str(idempotency_key or "").strip()
    legacy = await _AGENT_ORDER_IDEMPOTENCY_STORE.get(scope="order_create", key=legacy_key)
    legacy_value = getattr(legacy, "value", None)
    if not isinstance(legacy_value, dict):
        return None
    legacy_order_id = str(legacy_value.get("order_id") or "").strip()
    if not legacy_order_id:
        return None
    order = await get_order(legacy_order_id)
    if not isinstance(order, dict) or str(order.get("agent_id") or "").strip() != str(agent_id or "").strip():
        return None
    if intent_id:
        order_metadata = _coerce_json_object(order.get("metadata"))
        if str(order_metadata.get("intent_id") or "").strip() != str(intent_id).strip():
            return None
    return legacy


async def _cache_agent_order_create_response_best_effort(
    idempotency_key: Optional[str],
    response: Dict[str, Any],
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
) -> None:
    cache_key = _order_create_idempotency_cache_key(
        idempotency_key,
        agent_id=agent_id,
        intent_id=intent_id,
    )
    if not cache_key:
        return
    try:
        await _AGENT_ORDER_IDEMPOTENCY_STORE.put(scope="order_create", key=cache_key, value=response)
    except Exception:
        pass


class OrderCreateReplayUnavailable(HTTPException):
    """The replay lookup could not be read, so it is not known whether this order already exists.

    Three outcomes of the lookup, never two: an order (replay it), no order (None: create), and
    this one. An unreadable lookup is not "no order": treated as one, a resend under the database
    pressure that failed the first attempt wrote a second order for the same quote. It is a
    retriable 503 and an HTTPException, so wherever it is raised in order create the answer is the
    refusal and nothing after it runs.
    """

    def __init__(self) -> None:
        super().__init__(**order_existence_unknown_http_exception_fields(ORDER_REPLAY_LOOKUP_UNAVAILABLE))


async def _load_replayable_agent_order_create_response(
    order_request: CreateOrderRequest,
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The caller's existing order for this create as a response, or None when a lookup that
    SUCCEEDED found none. Raises OrderCreateReplayUnavailable when the lookup failed."""
    replay_perf_order = getattr(order_request, "order_id", None)
    try:
        _t = time.perf_counter()
        existing_order = await find_replayable_order_for_create(
            merchant_id=order_request.merchant_id,
            agent_id=agent_id,
            idempotency_key=getattr(order_request, "idempotency_key", None),
            quote_id=getattr(order_request, "quote_id", None),
            agent_session_id=getattr(order_request, "agent_session_id", None),
            preferred_psp=getattr(order_request, "preferred_psp", None),
            intent_id=intent_id,
        )
        logger.info(
            "[AgentAPI][PERF] step=_load_replayable.find_replayable_order_for_create "
            "duration_ms=%d order=%s hit=%s",
            int((time.perf_counter() - _t) * 1000),
            replay_perf_order,
            bool(existing_order),
        )
    except Exception as exc:
        logger.info(
            "[AgentAPI][PERF] step=_load_replayable.find_replayable_order_for_create "
            "duration_ms=%d order=%s error=%s",
            int((time.perf_counter() - _t) * 1000),
            replay_perf_order,
            type(exc).__name__,
        )
        logger.warning(
            "[agent_orders_create] replay lookup failed (%s); refusing the create with a "
            "retriable 503 instead of treating it as no existing order",
            type(exc).__name__,
        )
        raise OrderCreateReplayUnavailable() from exc
    if not existing_order:
        return None
    _t = time.perf_counter()
    response = await _build_agent_order_create_response_from_order(existing_order)
    logger.info(
        "[AgentAPI][PERF] step=_load_replayable.build_response duration_ms=%d order=%s",
        int((time.perf_counter() - _t) * 1000),
        response.get("order_id") if isinstance(response, dict) else replay_perf_order,
    )
    return response


ORDER_CREATE_BUSY_REPLAY_ATTEMPTS = max(
    1,
    min(
        20,
        int(os.getenv("ORDER_CREATE_BUSY_REPLAY_ATTEMPTS", "10") or 10),
    ),
)
ORDER_CREATE_BUSY_REPLAY_INITIAL_DELAY_SECONDS = max(
    0.0,
    min(
        2.0,
        int(os.getenv("ORDER_CREATE_BUSY_REPLAY_INITIAL_DELAY_MS", "50") or 50) / 1000.0,
    ),
)
ORDER_CREATE_BUSY_REPLAY_MAX_DELAY_SECONDS = max(
    ORDER_CREATE_BUSY_REPLAY_INITIAL_DELAY_SECONDS,
    min(
        2.0,
        int(os.getenv("ORDER_CREATE_BUSY_REPLAY_MAX_DELAY_MS", "500") or 500) / 1000.0,
    ),
)


async def _load_replayable_agent_order_create_response_with_backoff(
    order_request: CreateOrderRequest,
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
    attempts: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Poll for an already-persisted order after transient asyncpg busy failures.

    Returns the order's response, or None only when the LAST poll read the table and found no
    order. A failed poll is retried like an empty one, but if the last poll failed the answer is
    not "no order": OrderCreateReplayUnavailable is raised, so a caller can never re-create on it.
    """
    total_attempts = max(1, attempts or ORDER_CREATE_BUSY_REPLAY_ATTEMPTS)
    delay = ORDER_CREATE_BUSY_REPLAY_INITIAL_DELAY_SECONDS
    last_poll_failure: Optional[OrderCreateReplayUnavailable] = None
    for attempt in range(total_attempts):
        try:
            replay_response = await _load_replayable_agent_order_create_response(
                order_request,
                agent_id=agent_id,
                intent_id=intent_id,
            )
            last_poll_failure = None
        except OrderCreateReplayUnavailable as unavailable:
            replay_response = None
            last_poll_failure = unavailable
        if replay_response:
            await _cache_agent_order_create_response_best_effort(
                getattr(order_request, "idempotency_key", None),
                replay_response,
                agent_id=agent_id,
                intent_id=intent_id,
            )
            return replay_response
        if attempt >= total_attempts - 1:
            break
        try:
            await asyncio.sleep(delay)
        except Exception:
            pass
        if delay > 0:
            delay = min(ORDER_CREATE_BUSY_REPLAY_MAX_DELAY_SECONDS, delay * 2)
    if last_poll_failure is not None:
        raise last_poll_failure
    return None


#: Set on the caller's context once an order create's governance ran, so it runs once per create
#: when a route validates before calling agent_create_order (its rate counts requests).
ORDER_CREATE_GOVERNANCE_VALIDATED = "order_create_governance_validated"


async def validate_order_create_governance(context: Any) -> None:
    """An agent order create's governance: the agent's status (`blocked` or `suspended`: 403) and
    its request rate (429). Neither answer is a listed refusal. It runs before anything of the
    create is answered, an order the quote already holds included."""
    from services.agent_governance import agent_governance

    await validate_request_compat(agent_governance, context.agent_id, fail_closed=True)
    try:
        setattr(context, ORDER_CREATE_GOVERNANCE_VALIDATED, True)
    except Exception:  # noqa: BLE001 - a context that takes no attribute is validated again below
        pass


async def answer_for_a_quote_that_holds_its_order(
    holder: Any,
    order_request: Any,
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """What a create answers when its quote already holds an order (`holder`, the result of
    `read_quote_claim_holder`, or the exception it raised). None when there is no holder.

    The order is answered only inside this caller's ordinary replay scope (its agent, a checkout
    token's intent, the provider choice): `_replay_order_that_holds_quote`. Outside it the answer is
    409 QUOTE_CONSUMED (OrderForQuoteExists), never a refusal that says nothing was ordered. A read
    that failed is the retriable 503 ORDER_QUOTE_GUARD_UNAVAILABLE.
    """
    if isinstance(holder, OrderQuoteClaimUnavailable):
        raise HTTPException(**order_existence_unknown_http_exception_fields(ORDER_QUOTE_GUARD_UNAVAILABLE)) from holder
    if isinstance(holder, BaseException):
        raise holder
    if not holder:
        return None
    replay_response = await _replay_order_that_holds_quote(
        order_request, str(holder), agent_id=agent_id, intent_id=intent_id
    )
    if replay_response:
        return replay_response
    raise order_routes_module.OrderForQuoteExists(str(holder))


async def answer_for_a_create_whose_quote_holds_its_order(
    context: Any,
    *,
    merchant_id: str,
    quote_id: Optional[str],
    idempotency_key: Optional[str],
    preferred_psp: Optional[str],
) -> Optional[Dict[str, Any]]:
    """For a route that validates a create before it reaches agent_create_order (POST
    /agent/v2/orders): read the quote's claim for this caller and answer it as
    `answer_for_a_quote_that_holds_its_order` does, with the replay key agent_create_order uses."""
    try:
        holder: Any = await read_quote_claim_holder(agent_id=getattr(context, "agent_id", None), quote_id=quote_id)
    except Exception as exc:  # noqa: BLE001 - answered by the function below
        holder = exc
    replay_request = SimpleNamespace(
        merchant_id=merchant_id,
        quote_id=quote_id,
        idempotency_key=idempotency_key
        or (
            _default_order_create_idempotency_key(merchant_id=merchant_id, quote_id=quote_id, preferred_psp=preferred_psp)
            if quote_id
            else None
        ),
        agent_session_id=None,
        preferred_psp=preferred_psp,
    )
    return await answer_for_a_quote_that_holds_its_order(holder, replay_request, **_order_create_replay_owner(context))


async def _replay_order_that_holds_quote(
    order_request: CreateOrderRequest,
    claimed_order_id: str,
    *,
    agent_id: Optional[str],
    intent_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The database guard refused a create because the quote already has its order
    (`claimed_order_id`). Answer with that order when the ordinary replay lookup, with its
    ordinary scope (this agent, this merchant, the token's intent, the provider choice), finds
    exactly that order; otherwise None and the caller's refusal stands.

    The session id is left out of the lookup: by this point it may be the per-second default,
    which another of the agent's orders can share, and only the quote's own order may answer.
    A failed lookup raises OrderCreateReplayUnavailable like every other.
    """
    try:
        lookup_request = order_request.model_copy(update={"agent_session_id": None})
    except Exception:
        lookup_request = SimpleNamespace(**vars(order_request))
        lookup_request.agent_session_id = None
    replay_response = await _load_replayable_agent_order_create_response(
        lookup_request,
        agent_id=agent_id,
        intent_id=intent_id,
    )
    if not isinstance(replay_response, dict):
        return None
    if str(replay_response.get("order_id") or "").strip() != str(claimed_order_id or "").strip():
        return None
    await _cache_agent_order_create_response_best_effort(
        getattr(order_request, "idempotency_key", None),
        replay_response,
        agent_id=agent_id,
        intent_id=intent_id,
    )
    return replay_response
FIND_PRODUCTS_MULTI_SEED_BUDGET_MS = max(
    0,
    min(
        5000,
        int(os.getenv("FIND_PRODUCTS_MULTI_SEED_BUDGET_MS", "800") or 800),
    ),
)
FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY = max(
    1,
    min(
        32,
        int(os.getenv("FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY", "8") or 8),
    ),
)
CATALOG_SURFACE_BEAUTY = "beauty"
_CATALOG_BEAUTY_KEYWORDS = (
    "beauty",
    "skincare",
    "skin care",
    "cosmetic",
    "cosmetics",
    "serum",
    "essence",
    "ampoule",
    "cleanser",
    "face wash",
    "facial",
    "moisturizer",
    "moisturiser",
    "cream",
    "lotion",
    "toner",
    "sunscreen",
    "sun screen",
    "spf",
    "retinol",
    "retinal",
    "niacinamide",
    "hyaluronic",
    "peptide",
    "ceramide",
    "allantoin",
    "centella",
    "cica",
    "mask",
    "eye cream",
    "makeup",
    "foundation",
    "concealer",
    "blush",
    "mascara",
    "eyeliner",
    "lipstick",
    "lip gloss",
    "parfum",
    "fragrance",
)
_BRAND_STATIC_ALIASES: Dict[str, List[str]] = {
    "tom ford": ["tom ford", "tomford"],
    "jo malone": ["jo malone london", "jo malone", "jomalone", "jomalonelondon"],
    "byredo": ["byredo"],
    "dior": ["dior", "christian dior"],
    "fenty beauty": ["fenty beauty", "fentybeauty", "fenty"],
    "kylie cosmetics": ["kylie cosmetics", "kyliecosmetics", "kylie"],
    "sigma beauty": ["sigma beauty", "sigmabeauty", "sigma"],
}
_BRAND_HINT_SUFFIXES = ("beauty", "cosmetics", "fragrance", "perfume", "parfum")
_CATEGORY_HINT_PATTERN = re.compile(
    r"\b(perfume|fragrance|parfum|cologne|body mist|lingerie|underwear|bra|panties|skincare|serum|toner|lipstick|foundation|mascara|brush|tool)\b",
    re.IGNORECASE,
)
_BRAND_SUFFIX_PATTERN = re.compile(
    r"\b([a-z0-9][a-z0-9&\-\s]{0,48})\s+(beauty|cosmetics?|fragrance|perfume|parfum)\b",
    re.IGNORECASE,
)
def _get_order_create_lock(key: str) -> asyncio.Lock:
    lock = _ORDER_CREATE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ORDER_CREATE_LOCKS[key] = lock
    return lock


def _default_order_create_idempotency_key(
    *,
    merchant_id: Optional[str],
    quote_id: Optional[str],
    preferred_psp: Optional[str],
) -> Optional[str]:
    merchant = str(merchant_id or "").strip()
    quote = str(quote_id or "").strip()
    if not merchant or not quote:
        return None

    parts = [merchant, quote]
    preferred = str(preferred_psp or "").strip().lower()
    if preferred:
        parts.append(preferred)
    return ":".join(parts)


# ============================================================================
# Helper Functions
# ============================================================================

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


def _row_as_dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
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


def _build_agent_push_projection(product: Dict[str, Any], *, checked_at: Any = None) -> Dict[str, Any]:
    projection = build_agent_push_projection_from_standard_product(
        product,
        checked_at=checked_at,
    )
    product["agent_push_status"] = projection.get("agent_push_status")
    product["agent_push_reason_codes"] = projection.get("agent_push_reason_codes") or []
    product["eligible_variant_count"] = projection.get("eligible_variant_count", 0)
    product["excluded_variant_count"] = projection.get("excluded_variant_count", 0)
    product["store_data_last_checked_at"] = projection.get("store_data_last_checked_at")
    return projection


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


def _normalize_brand_query_text(value: Optional[str]) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9&\-\s]", " ", str(value or "").strip().lower())).strip()


def _detect_brand_query(query: Optional[str]) -> Dict[str, Any]:
    normalized = _normalize_brand_query_text(query)
    if not normalized:
        return {
            "brand_like": False,
            "brand_terms": [],
            "mode": None,
            "has_category_hint": False,
            "scope": None,
        }

    has_category_hint = bool(_CATEGORY_HINT_PATTERN.search(normalized))
    normalized_compact = re.sub(r"[^a-z0-9]+", "", normalized)
    static_hits: List[str] = []
    for canonical, aliases in _BRAND_STATIC_ALIASES.items():
        sorted_aliases = sorted(aliases, key=lambda item: len(str(item or "")), reverse=True)
        for alias in sorted_aliases:
            alias_norm = _normalize_brand_query_text(alias)
            if not alias_norm:
                continue
            alias_compact = re.sub(r"[^a-z0-9]+", "", alias_norm)
            if (
                normalized == alias_norm
                or f" {alias_norm} " in f" {normalized} "
                or normalized.startswith(f"{alias_norm} ")
                or normalized.endswith(f" {alias_norm}")
                or (alias_compact and normalized_compact and alias_compact in normalized_compact)
            ):
                static_hits.append(canonical)
                break
    if static_hits:
        terms = sorted(set(static_hits))
        return {
            "brand_like": True,
            "brand_terms": terms,
            "mode": "static",
            "has_category_hint": has_category_hint,
            "scope": "category_scoped" if has_category_hint else "broad",
        }

    suffix_hits: List[str] = []
    for match in _BRAND_SUFFIX_PATTERN.finditer(normalized):
        if has_category_hint:
            # Avoid classifying generic category/fragrance expansions as brand queries.
            continue
        left = _normalize_brand_query_text(match.group(1))
        suffix = _normalize_brand_query_text(match.group(2))
        if not left:
            continue
        left_tokens = [tok for tok in left.split() if tok]
        if len(left_tokens) > 3:
            continue
        candidate = f"{left} {suffix}".strip()
        suffix_hits.append(candidate)
    if suffix_hits:
        terms = sorted(set(suffix_hits))
        return {
            "brand_like": True,
            "brand_terms": terms,
            "mode": "heuristic",
            "has_category_hint": has_category_hint,
            "scope": "category_scoped" if has_category_hint else "broad",
        }

    # Dynamic: recognize a brand that ACTUALLY EXISTS in the catalog (cached set,
    # warmed by _ensure_brand_dictionary_loaded). The static list covers 7 brands;
    # this lights up the long tail (The Ordinary, Skin1004, Anuko, ...) so branded
    # queries stop falling to ingredient/external-seed junk. Longest contiguous
    # whole-token span wins. Gated by GATEWAY_DYNAMIC_BRAND_DETECT — the cache is
    # only populated when the flag is on, and we re-check the flag so a stale set
    # can't fire after the flag is turned off.
    if _gateway_dynamic_brand_detect_enabled() and _DYNAMIC_BRAND_SET:
        tokens = [t for t in normalized.split() if t]
        for size in range(min(4, len(tokens)), 0, -1):
            for i in range(len(tokens) - size + 1):
                span = " ".join(tokens[i : i + size])
                if (
                    len(span) >= _MIN_DYNAMIC_BRAND_LEN
                    and span not in _DYNAMIC_BRAND_STOPWORDS
                    and span in _DYNAMIC_BRAND_SET
                ):
                    return {
                        "brand_like": True,
                        "brand_terms": [span],
                        "mode": "catalog",
                        "has_category_hint": has_category_hint,
                        "scope": "category_scoped" if has_category_hint else "broad",
                    }

    return {
        "brand_like": False,
        "brand_terms": [],
        "mode": None,
        "has_category_hint": has_category_hint,
        "scope": None,
    }


# --- Dynamic brand dictionary (GATEWAY_DYNAMIC_BRAND_DETECT) ------------------
# _detect_brand_query's static list only covers 7 brands, so real catalog brands
# (The Ordinary, Skin1004, Anuko, ...) were missed and their branded queries fell
# to ingredient/external-seed recall and returned off-brand junk. This caches the
# catalog's own brand set so detection can recognize them. Flag-gated, default OFF
# (the cache stays empty -> detection is byte-identical to today).
_DYNAMIC_BRAND_SET: "frozenset[str]" = frozenset()
_DYNAMIC_BRAND_LOADED_AT: float = 0.0
_DYNAMIC_BRAND_TTL_S = float(os.getenv("GATEWAY_DYNAMIC_BRAND_TTL_S", "3600") or 3600)
_DYNAMIC_BRAND_CAP = int(os.getenv("GATEWAY_DYNAMIC_BRAND_CAP", "5000") or 5000)
_MIN_DYNAMIC_BRAND_LEN = 4
_DYNAMIC_BRAND_LOCK = asyncio.Lock()
# Generic category/beauty words excluded so a single-word brand that collides with
# a common term can't turn an ordinary category query into a brand query.
_DYNAMIC_BRAND_STOPWORDS = {
    "beauty", "cosmetics", "fragrance", "perfume", "parfum", "skincare",
    "makeup", "serum", "toner", "cleanser", "cream", "lotion", "mask",
    "hair", "skin", "face", "body", "lip", "lips", "eye", "eyes", "sun",
    "spf", "gel", "oil", "foam", "balm", "mist", "kids", "the", "and",
    "for", "with", "shampoo", "conditioner", "moisturizer", "sunscreen",
}


def _gateway_dynamic_brand_detect_enabled() -> bool:
    return (
        (os.getenv("GATEWAY_DYNAMIC_BRAND_DETECT") or "").strip().lower()
        in {"1", "true", "yes", "on"}
    )


async def _ensure_brand_dictionary_loaded() -> None:
    """Warm the catalog brand cache (best-effort, TTL'd). No-op when the flag is
    off, so brand detection stays byte-identical to today."""
    if not _gateway_dynamic_brand_detect_enabled():
        return
    global _DYNAMIC_BRAND_SET, _DYNAMIC_BRAND_LOADED_AT
    if _DYNAMIC_BRAND_SET and (time.monotonic() - _DYNAMIC_BRAND_LOADED_AT) < _DYNAMIC_BRAND_TTL_S:
        return
    async with _DYNAMIC_BRAND_LOCK:
        if _DYNAMIC_BRAND_SET and (time.monotonic() - _DYNAMIC_BRAND_LOADED_AT) < _DYNAMIC_BRAND_TTL_S:
            return
        try:
            rows = await database.fetch_all(
                """
                SELECT LOWER(TRIM(brand)) AS b, COUNT(*) AS n
                FROM catalog_products
                WHERE brand IS NOT NULL AND TRIM(brand) <> ''
                GROUP BY LOWER(TRIM(brand))
                ORDER BY n DESC
                LIMIT :cap
                """,
                {"cap": _DYNAMIC_BRAND_CAP},
            )
        except Exception:
            return  # leave any prior cache intact; never break recall
        brands = set()
        for r in rows:
            b = _normalize_brand_query_text(dict(r).get("b") or "")
            if b and len(b) >= _MIN_DYNAMIC_BRAND_LEN and b not in _DYNAMIC_BRAND_STOPWORDS:
                brands.add(b)
        _DYNAMIC_BRAND_SET = frozenset(brands)
        _DYNAMIC_BRAND_LOADED_AT = time.monotonic()


_FRAGRANCE_EXPANSION_TERMS = [
    "perfume",
    "perfumes",
    "fragrance",
    "fragrances",
    "parfum",
    "parfums",
    "cologne",
    "body mist",
    "scent",
    "aroma",
    "eau de parfum",
    "eau de toilette",
    "extrait de parfum",
    "edp",
    "edt",
]


def _has_fragrance_signal(text: Optional[str]) -> bool:
    raw = str(text or "").strip().lower()
    if not raw:
        return False
    if re.search(
        r"\b(perfume|perfumes|fragrance|fragrances|parfum|parfums|cologne|eau de parfum|eau de toilette|body mist|scent|aroma|edp|edt|extrait)\b",
        raw,
    ):
        return True
    if re.search(r"\bsantal\s*33\b", raw):
        return True
    compact = re.sub(r"[^a-z0-9]+", "", raw)
    if not compact:
        return False
    return any(
        token in compact
        for token in (
            "perfume",
            "perfumes",
            "fragrance",
            "fragrances",
            "parfum",
            "parfums",
            "cologne",
            "bodymist",
            "eaudeparfum",
            "eaudetoilette",
            "extraitdeparfum",
            "santal33",
            "edp",
            "edt",
        )
    )


def _has_lingerie_signal(text: Optional[str]) -> bool:
    raw = str(text or "").strip().lower()
    if not raw:
        return False
    return bool(
        re.search(
            r"\b(lingerie|underwear|bra|bras|panty|panties|thong|briefs|lencer[ií]a|ropa interior|sujetador|bragas|tanga)\b",
            raw,
        )
    )


def _has_beauty_tool_signal(text: Optional[str]) -> bool:
    raw = str(text or "").strip().lower()
    if not raw:
        return False
    return bool(
        re.search(
            r"\b(brush|brushes|makeup tool|makeup tools|cosmetic tool|cosmetic tools|sponge|puff|applicator|tool kit)\b",
            raw,
        )
    )


_BEAUTY_SUNSCREEN_TERMS = (
    "sunscreen",
    "sun screen",
    "sunblock",
    "spf",
    "broad spectrum",
    "uv",
)
_BEAUTY_TREATMENT_TERMS = (
    "treatment",
    "serum",
    "ampoule",
    "essence",
    "booster",
    "spot treatment",
    "acne treatment",
    "retinol",
    "retinal",
    "niacinamide",
    "salicylic",
)
_BEAUTY_LIP_TERMS = (
    "lipstick",
    "lip gloss",
    "lipgloss",
    "lip balm",
    "lipbalm",
    "lip oil",
    "lip treatment",
    "lip mask",
    "lip tint",
    "lip care",
)
_BEAUTY_BODY_TERMS = (
    "body oil",
    "body lotion",
    "body cream",
    "body mist",
    "body butter",
    "body wash",
    "body serum",
    "hand cream",
    "hand lotion",
    "shower gel",
    "bath",
)
_BEAUTY_FACE_TERMS = (
    "face",
    "facial",
)


def _contains_any_term(text: str, terms: tuple[str, ...]) -> bool:
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(term in lowered for term in terms)


def _build_product_visible_category_blob(product: Dict[str, Any]) -> str:
    tags = product.get("tags")
    if isinstance(tags, list):
        tags_text = " ".join(str(v or "").strip() for v in tags if str(v or "").strip())
    else:
        tags_text = str(tags or "").strip()

    recommendation_meta = _ensure_json_obj(product.get("recommendation_meta"))
    recommendation_facets = _ensure_json_obj(recommendation_meta.get("facets"))
    recommendation_tags = recommendation_meta.get("tags")
    if isinstance(recommendation_tags, list):
        recommendation_tags_text = " ".join(
            str(v or "").strip() for v in recommendation_tags if str(v or "").strip()
        )
    else:
        recommendation_tags_text = str(recommendation_tags or "").strip()

    seed_data = _ensure_json_obj(product.get("seed_data"))
    seed_tags = seed_data.get("tags")
    if isinstance(seed_tags, list):
        seed_tags_text = " ".join(str(v or "").strip() for v in seed_tags if str(v or "").strip())
    else:
        seed_tags_text = str(seed_tags or "").strip()

    parts = [
        product.get("title"),
        product.get("name"),
        product.get("product_type"),
        product.get("category"),
        product.get("vendor"),
        product.get("brand"),
        tags_text,
        recommendation_facets.get("cat"),
        recommendation_tags_text,
        seed_data.get("title"),
        seed_data.get("brand"),
        seed_data.get("vendor"),
        seed_data.get("product_type"),
        seed_data.get("category"),
        seed_tags_text,
    ]
    return " ".join(str(v or "").strip().lower() for v in parts if str(v or "").strip())


def _beauty_query_prefers_sunscreen(normalized_query: str) -> bool:
    return _contains_any_term(normalized_query, _BEAUTY_SUNSCREEN_TERMS)


def _beauty_query_prefers_treatment(normalized_query: str) -> bool:
    if _beauty_query_prefers_sunscreen(normalized_query):
        return False
    return _contains_any_term(normalized_query, _BEAUTY_TREATMENT_TERMS)


def _build_fast_mode_cache_query_terms(
    *,
    normalized_query: str,
    query_semantic_class: str,
) -> List[str]:
    raw = str(normalized_query or "").strip().lower()
    if not raw:
        return []
    semantic_class = str(query_semantic_class or "").strip().lower()
    terms: List[str] = []

    def _add(value: Optional[str]) -> None:
        token = str(value or "").strip().lower()
        if not token:
            return
        if token in terms:
            return
        terms.append(token)

    if semantic_class == "beauty":
        if _beauty_query_prefers_sunscreen(raw):
            for token in ("sunscreen", "spf", "sunblock", "face sunscreen"):
                _add(token)
        elif _beauty_query_prefers_treatment(raw):
            for token in ("treatment", "serum", "niacinamide", "salicylic"):
                _add(token)
        else:
            for token in re.findall(r"[a-z0-9]+", raw):
                if len(token) <= 1:
                    continue
                _add(token)
                if len(terms) >= 4:
                    break
        return terms[:4]

    for token in re.findall(r"[a-z0-9]+", raw):
        if len(token) <= 1:
            continue
        _add(token)
        if len(terms) >= 4:
            break
    return terms[:4]


def _has_beauty_retrieval_signal(text: Optional[str]) -> bool:
    raw = str(text or "").strip().lower()
    if not raw:
        return False
    if _beauty_query_prefers_sunscreen(raw) or _beauty_query_prefers_treatment(raw):
        return True
    return bool(
        re.search(
            r"\b(skincare|skin care|moisturizer|moisturiser|cleanser|face wash|toner|essence|cream|acne|blemish|barrier repair|face serum)\b",
            raw,
        )
    )


def _resolve_retrieval_profile(
    *,
    query_text: Optional[str],
    category_text: Optional[str],
    profile_hint: Optional[str],
) -> Dict[str, Any]:
    hint = str(profile_hint or "").strip().lower()
    if hint:
        if "lingerie" in hint or "underwear" in hint:
            return {
                "id": "lingerie_strict",
                "reason": "explicit_profile_hint",
                "confidence": "high",
            }
        if "fragrance" in hint or "perfume" in hint or "parfum" in hint:
            return {
                "id": "fragrance_strict",
                "reason": "explicit_profile_hint",
                "confidence": "high",
            }
        if "beauty" in hint or "skincare" in hint or "cosmetic" in hint:
            return {
                "id": "beauty_strict",
                "reason": "explicit_profile_hint",
                "confidence": "high",
            }
        if "brand" in hint:
            return {
                "id": "brand_broad",
                "reason": "explicit_profile_hint",
                "confidence": "medium",
            }

    query = _normalize_brand_query_text(query_text)
    category = _normalize_brand_query_text(category_text)
    if _has_fragrance_signal(query) or _has_fragrance_signal(category):
        return {
            "id": "fragrance_strict",
            "reason": "fragrance_keyword_match",
            "confidence": "high",
        }
    if _has_lingerie_signal(query) or _has_lingerie_signal(category):
        return {
            "id": "lingerie_strict",
            "reason": "lingerie_keyword_match",
            "confidence": "high",
        }
    if _has_beauty_retrieval_signal(query) or _has_beauty_retrieval_signal(category):
        return {
            "id": "beauty_strict",
            "reason": "beauty_keyword_match",
            "confidence": "high",
        }

    brand_query = _detect_brand_query(query)
    if brand_query.get("brand_like") and not brand_query.get("has_category_hint"):
        return {
            "id": "brand_broad",
            "reason": "brand_keyword_match",
            "confidence": "medium",
        }

    return {
        "id": "default",
        "reason": "default_profile",
        "confidence": "low",
    }


def _normalize_semantic_class_from_profile(profile_id: Optional[str]) -> str:
    token = str(profile_id or "").strip().lower()
    if token.startswith("fragrance"):
        return "fragrance"
    if token.startswith("lingerie"):
        return "lingerie"
    if token.startswith("beauty"):
        return "beauty"
    return "default"


def _normalize_external_seed_strategy(value: Any, fallback: str = "legacy") -> str:
    token = str(value or "").strip().lower()
    if token == "supplement_internal_first":
        return "unified_relevance"
    if token in {"legacy", "unified_relevance"}:
        return token
    return str(fallback or "legacy").strip().lower() or "legacy"


def _derive_external_seed_cache_hit(
    *,
    skip_reason: Optional[Any],
    cache_hit: Any,
) -> bool:
    reason_token = str(skip_reason or "").strip().lower()
    return bool(cache_hit) or reason_token == "cache_hit"


def _increment_external_seed_metric_bucket_reason(
    metrics_out: Optional[Dict[str, Any]],
    bucket_name: str,
    reason: str,
) -> None:
    if not isinstance(metrics_out, dict):
        return
    normalized_bucket = str(bucket_name or "").strip()
    if not normalized_bucket:
        return
    normalized_reason = str(reason or "").strip().lower()
    if not normalized_reason:
        return
    counter = metrics_out.get(normalized_bucket)
    if not isinstance(counter, dict):
        counter = {}
    counter[normalized_reason] = max(0, int(counter.get(normalized_reason) or 0)) + 1
    metrics_out[normalized_bucket] = counter


def _increment_external_seed_metric_reason(
    metrics_out: Optional[Dict[str, Any]],
    reason: str,
) -> None:
    _increment_external_seed_metric_bucket_reason(
        metrics_out,
        "build_drop_reasons",
        reason,
    )


def _merge_external_seed_metric_bucket(
    metrics_out: Optional[Dict[str, Any]],
    bucket_name: str,
    bucket_values: Optional[Dict[str, Any]],
) -> None:
    if not isinstance(metrics_out, dict):
        return
    if not isinstance(bucket_values, dict):
        return
    normalized_bucket = str(bucket_name or "").strip()
    if not normalized_bucket:
        return
    existing = metrics_out.get(normalized_bucket)
    if not isinstance(existing, dict):
        existing = {}
    merged = dict(existing)
    for key, raw_value in bucket_values.items():
        normalized_key = str(key or "").strip().lower()
        if not normalized_key:
            continue
        merged[normalized_key] = max(0, int(merged.get(normalized_key) or 0)) + max(
            0,
            int(raw_value or 0),
        )
    metrics_out[normalized_bucket] = merged


def _passes_retrieval_profile_filter(product: Dict[str, Any], profile_id: str) -> bool:
    pid = str(profile_id or "").strip().lower()
    if not pid or pid == "default":
        return True
    blob = _build_product_search_blob(product)
    if pid in {"fragrance", "fragrance_strict"}:
        # Recall-first policy: fragrance profile no longer hard-filters candidates.
        return True
    if pid in {"lingerie", "lingerie_strict"}:
        return _has_lingerie_signal(blob)
    return True


def _apply_semantic_soft_penalty(
    *,
    product: Dict[str, Any],
    score: float,
    query_semantic_class: str,
    normalized_query: Optional[str] = None,
) -> float:
    if not SEARCH_EXTERNAL_HARD_RULE_PRUNE:
        return float(score or 0.0)
    semantic_class = str(query_semantic_class or "").strip().lower()
    adjusted = float(score or 0.0)
    if semantic_class == "fragrance":
        blob = _build_product_search_blob(product)
        if _has_beauty_tool_signal(blob):
            return max(0.05, adjusted * 0.65)
        return adjusted
    if semantic_class != "beauty":
        return adjusted

    category_blob = _build_product_visible_category_blob(product)
    if not category_blob:
        return adjusted

    if _has_beauty_tool_signal(category_blob):
        adjusted *= 0.35

    query_blob = str(normalized_query or "").strip().lower()
    if not query_blob:
        return max(0.0, adjusted)

    has_sunscreen_signal = _contains_any_term(category_blob, _BEAUTY_SUNSCREEN_TERMS)
    has_treatment_signal = _contains_any_term(category_blob, _BEAUTY_TREATMENT_TERMS)
    has_lip_signal = _contains_any_term(category_blob, _BEAUTY_LIP_TERMS)
    has_body_signal = _contains_any_term(category_blob, _BEAUTY_BODY_TERMS)
    has_face_signal = _contains_any_term(category_blob, _BEAUTY_FACE_TERMS)

    if _beauty_query_prefers_sunscreen(query_blob):
        if has_sunscreen_signal:
            adjusted = min(1.0, adjusted * 1.12)
        else:
            adjusted *= 0.18
        if has_lip_signal:
            adjusted *= 0.12
        if has_body_signal:
            adjusted *= 0.35
        if has_treatment_signal and not has_sunscreen_signal:
            adjusted *= 0.25
    elif _beauty_query_prefers_treatment(query_blob):
        if has_treatment_signal:
            adjusted = min(1.0, adjusted * 1.08)
        else:
            adjusted *= 0.55
        if has_lip_signal:
            adjusted *= 0.18
        if has_body_signal and not has_face_signal:
            adjusted *= 0.35
        if has_sunscreen_signal and not has_treatment_signal:
            adjusted *= 0.4

    return max(0.0, adjusted)


AGENT_PRODUCT_DETAIL_STALE_FALLBACK_ENABLED = _env_bool(
    "AGENT_PRODUCT_DETAIL_STALE_FALLBACK_ENABLED",
    True,
)
AGENT_PRODUCT_DETAIL_STALE_MAX_AGE_HOURS = int(
    _env_float(
        "AGENT_PRODUCT_DETAIL_STALE_MAX_AGE_HOURS",
        168.0,
        min_value=1.0,
        max_value=24.0 * 90.0,
    )
)
AGENT_PRODUCT_DETAIL_SCAN_LIMIT = int(
    _env_float(
        "AGENT_PRODUCT_DETAIL_SCAN_LIMIT",
        2500.0,
        min_value=200.0,
        max_value=10000.0,
    )
)
AGENT_SEARCH_LIMIT_MAX = int(
    _env_float(
        "AGENT_SEARCH_LIMIT_MAX",
        200.0,
        min_value=1.0,
        max_value=200.0,
    )
)
SEARCH_EXTERNAL_HARD_RULE_PRUNE = _env_bool(
    "SEARCH_EXTERNAL_HARD_RULE_PRUNE",
    True,
)
AGENT_SEARCH_FAST_MODE_CANDIDATE_LIMIT = int(
    _env_float(
        "AGENT_SEARCH_FAST_MODE_CANDIDATE_LIMIT",
        1200.0,
        min_value=200.0,
        max_value=5000.0,
    )
)
AGENT_SEARCH_FAST_MODE_QUERY_CANDIDATE_LIMIT = int(
    _env_float(
        "AGENT_SEARCH_FAST_MODE_QUERY_CANDIDATE_LIMIT",
        520.0,
        min_value=120.0,
        max_value=3000.0,
    )
)
AGENT_SEARCH_FAST_MODE_SKIP_MERCHANT_JOIN = _env_bool(
    "AGENT_SEARCH_FAST_MODE_SKIP_MERCHANT_JOIN",
    True,
)
AGENT_EXTERNAL_SEED_BUILD_CONCURRENCY = int(
    _env_float(
        "AGENT_EXTERNAL_SEED_BUILD_CONCURRENCY",
        float(FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY or 8),
        min_value=1.0,
        max_value=64.0,
    )
)
AGENT_EXTERNAL_SEED_BUILD_TIMEOUT_SECONDS = _env_float(
    "AGENT_EXTERNAL_SEED_BUILD_TIMEOUT_SECONDS",
    1.6,
    min_value=0.05,
    max_value=5.0,
)
# PR: bump SQL stage seed-query timeout defaults. Recall probe v7
# (pivota-agent-ui main reports/recall_v1/recall_v7_*) showed C:timeout
# stuck at 12 (~22pp pass-rate) even after PR-1306/1307/1309 raised the
# JS-side caps to 8s. The actual fire site is fetch_external_seed_rows
# inside agent_api's seed-direct path, with the timeouts capped here at
# stage_a=0.9s, stage_b=1.4s, parent=1.6s. Multi-term ILIKE on
# external_product_seeds is the dominant cost; raising defaults gives
# SQL room to finish on non-trivial queries (electronics/home/fragrance)
# while still bounded by max_value=10.0 for safety.
AGENT_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS",
    4.0,
    min_value=0.05,
    max_value=10.0,
)
AGENT_EXTERNAL_SEED_STAGE_A_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_EXTERNAL_SEED_STAGE_A_QUERY_TIMEOUT_SECONDS",
    2.0,
    min_value=0.05,
    max_value=10.0,
)
AGENT_EXTERNAL_SEED_STAGE_B_QUERY_TIMEOUT_SECONDS = _env_float(
    "AGENT_EXTERNAL_SEED_STAGE_B_QUERY_TIMEOUT_SECONDS",
    3.0,
    min_value=0.05,
    max_value=10.0,
)


def _external_seed_word_rank_enabled() -> bool:
    """AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED, default OFF: the seed reads sort by query words matched before recency."""
    return _env_bool("AGENT_EXTERNAL_SEED_WORD_RANK_ENABLED", False)


def _skip_ordinary_seed_expansion() -> bool:
    """Skip only the extra semantic read for non-brand searches."""
    return _env_bool("AGENT_EXTERNAL_SEED_SKIP_ORDINARY_EXPANSION", False)


def _external_seed_light_read_enabled() -> bool:
    """AGENT_EXTERNAL_SEED_LIGHT_READ_ENABLED, default OFF: the seed reads match on the small `search_text` column.

    Needs that column and its index (the gateway's migration 057). Without them every seed read fails.
    """
    return _env_bool("AGENT_EXTERNAL_SEED_LIGHT_READ_ENABLED", False)


def _external_seed_stage_a_lean_timeout_rescue_enabled() -> bool:
    """Kill-switch for the stage-A lean timeout rescue (default ON).

    The rescue only runs when stage A timed out with ZERO rows — a state that
    today serves nothing — so enabling it cannot regress a query that currently
    serves. Read per-call so ops can flip it without a restart-ordering hazard.
    """
    return (os.getenv("SEED_STAGE_A_LEAN_TIMEOUT_RESCUE") or "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
AGENT_EXTERNAL_SEED_FAST_SUPPLEMENT_BUDGET_MS = int(
    _env_float(
        "AGENT_EXTERNAL_SEED_FAST_SUPPLEMENT_BUDGET_MS",
        float(FIND_PRODUCTS_MULTI_SEED_BUDGET_MS or 1800),
        min_value=50.0,
        max_value=3000.0,
    )
)
AGENT_EXTERNAL_SEED_GENERAL_BUDGET_MS = int(
    _env_float(
        "AGENT_EXTERNAL_SEED_GENERAL_BUDGET_MS",
        float(FIND_PRODUCTS_MULTI_SEED_BUDGET_MS or 2400),
        min_value=100.0,
        max_value=5000.0,
    )
)
AGENT_EXTERNAL_SEED_CACHE_ENABLED = _env_bool(
    "AGENT_EXTERNAL_SEED_CACHE_ENABLED",
    True,
)
AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY = _env_bool(
    "AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY",
    True,
)
AGENT_EXTERNAL_SEED_CACHE_HIT_TTL_SECONDS = int(
    _env_float(
        "AGENT_EXTERNAL_SEED_CACHE_HIT_TTL_SECONDS",
        120.0,
        min_value=5.0,
        max_value=3600.0,
    )
)
AGENT_EXTERNAL_SEED_CACHE_EMPTY_TTL_SECONDS = int(
    _env_float(
        "AGENT_EXTERNAL_SEED_CACHE_EMPTY_TTL_SECONDS",
        30.0,
        min_value=5.0,
        max_value=600.0,
    )
)
AGENT_EXTERNAL_SEED_CACHE_MAX_ENTRIES = int(
    _env_float(
        "AGENT_EXTERNAL_SEED_CACHE_MAX_ENTRIES",
        500.0,
        min_value=50.0,
        max_value=5000.0,
    )
)
AGENT_PRODUCT_DETAIL_UPSTREAM_SCAN_LIMIT = int(
    _env_float(
        "AGENT_PRODUCT_DETAIL_UPSTREAM_SCAN_LIMIT",
        300.0,
        min_value=50.0,
        max_value=2000.0,
    )
)

_EXTERNAL_SEED_SEARCH_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT: Dict[str, asyncio.Task] = {}


def _safe_price_number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        if isinstance(value, (int, float, Decimal)):
            return float(value)
        text = str(value).strip()
        if not text:
            return default
        try:
            return float(text)
        except Exception:
            pass
        text = text.replace(",", ".")
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        if not match:
            return default
        return float(match.group(0))
    except Exception:
        return default


def _expand_product_ref_aliases(raw_ref: Optional[str]) -> List[str]:
    raw = str(raw_ref or "").strip()
    if not raw:
        return []

    aliases: List[str] = []

    def _add(v: Optional[str]) -> None:
        s = str(v or "").strip()
        if s and s not in aliases:
            aliases.append(s)

    _add(raw)
    if raw.startswith(("http://", "https://")):
        try:
            parsed = urlparse(raw)
            parts = [p for p in (parsed.path or "").split("/") if p]
            for idx, part in enumerate(parts):
                if part == "products" and idx + 1 < len(parts):
                    _add(parts[idx + 1])
        except Exception:
            pass

    if raw.isdigit():
        _add(f"gid://shopify/Product/{raw}")
        _add(f"gid://shopify/ProductVariant/{raw}")

    if "gid://shopify/" in raw:
        maybe_numeric = raw.rstrip("/").split("/")[-1]
        if maybe_numeric.isdigit():
            _add(maybe_numeric)

    if ":" in raw:
        _add(raw.split(":")[-1])
    if "/" in raw:
        _add(raw.rstrip("/").split("/")[-1])

    return aliases[:20]


def _seed_variants(seed_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    variants = seed_data.get("variants")
    if isinstance(variants, list):
        return [v for v in variants if isinstance(v, dict)]
    snapshot = seed_data.get("snapshot")
    if isinstance(snapshot, dict):
        snapshot_variants = snapshot.get("variants")
        if isinstance(snapshot_variants, list):
            return [v for v in snapshot_variants if isinstance(v, dict)]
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


def _add_unique_alias(aliases: List[str], value: Any) -> None:
    val = str(value or "").strip()
    if val and val not in aliases:
        aliases.append(val)


def _collect_product_aliases(
    product: Dict[str, Any],
    *,
    row_platform_product_id: Optional[str] = None,
) -> List[str]:
    aliases: List[str] = []

    _add_unique_alias(aliases, row_platform_product_id)
    _add_unique_alias(aliases, product.get("product_id"))
    _add_unique_alias(aliases, product.get("id"))

    platform_meta = product.get("platform_metadata")
    if isinstance(platform_meta, dict):
        _add_unique_alias(aliases, platform_meta.get("product_id"))
        _add_unique_alias(aliases, platform_meta.get("shopify_product_id"))
        _add_unique_alias(aliases, platform_meta.get("platform_product_id"))

    variants = product.get("variants")
    if isinstance(variants, list):
        for variant in variants:
            if not isinstance(variant, dict):
                continue
            _add_unique_alias(aliases, variant.get("variant_id"))
            _add_unique_alias(aliases, variant.get("id"))
            _add_unique_alias(aliases, variant.get("sku"))

    expanded: List[str] = []
    for alias in aliases:
        for normalized in _expand_product_ref_aliases(alias) or [alias]:
            _add_unique_alias(expanded, normalized)
    return expanded


def _coerce_price_nullable(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        normalized = float(value)
    except Exception:
        return None
    if normalized != normalized:  # NaN
        return None
    return normalized


def _variant_price_fallback(variant: Dict[str, Any]) -> Optional[float]:
    if not isinstance(variant, dict):
        return None
    for key in ("price", "price_amount", "amount", "value"):
        parsed = _coerce_price_nullable(variant.get(key))
        if parsed is not None:
            return parsed
    return None


def _normalize_product_detail_payload(
    product: Dict[str, Any],
    *,
    fallback_product_id: Optional[str] = None,
    merchant_id: Optional[str] = None,
) -> Dict[str, Any]:
    normalized = dict(product or {})

    resolved_product_id = (
        str(normalized.get("product_id") or "").strip()
        or str(normalized.get("id") or "").strip()
        or str(fallback_product_id or "").strip()
    )
    if resolved_product_id:
        normalized["product_id"] = resolved_product_id
        normalized.setdefault("id", resolved_product_id)

    primary_price = _coerce_price_nullable(normalized.get("price"))
    if primary_price is None:
        variants = normalized.get("variants")
        if isinstance(variants, list):
            for variant in variants:
                primary_price = _variant_price_fallback(variant)
                if primary_price is not None:
                    break
    normalized["price"] = primary_price

    if merchant_id and not normalized.get("merchant_id"):
        normalized["merchant_id"] = merchant_id

    return normalized


async def _load_cached_product_for_agent_detail(
    *,
    merchant_id: str,
    product_ref: str,
    include_expired: bool = False,
    stale_cutoff: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    alias_candidates = _expand_product_ref_aliases(product_ref)
    if not alias_candidates:
        alias_candidates = [str(product_ref or "").strip()]
    alias_set = {str(alias).strip() for alias in alias_candidates if str(alias or "").strip()}
    if not alias_set:
        return None

    where_clauses = ["merchant_id = :merchant_id"]
    params: Dict[str, Any] = {
        "merchant_id": merchant_id,
        "scan_limit": max(200, int(AGENT_PRODUCT_DETAIL_SCAN_LIMIT)),
    }
    if not include_expired:
        where_clauses.append("(expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)")
    if stale_cutoff is not None:
        where_clauses.append("(cached_at IS NULL OR cached_at >= :stale_cutoff)")
        params["stale_cutoff"] = stale_cutoff

    rows = await database.fetch_all(
        f"""
        SELECT id, platform_product_id, product_data
        FROM products_cache
        WHERE {' AND '.join(where_clauses)}
        ORDER BY cached_at DESC, id DESC
        LIMIT :scan_limit
        """,
        params,
    )

    for row in rows or []:
        row_data = _row_as_dict(row)
        if not row_data:
            continue
        product_data = row_data.get("product_data")
        if isinstance(product_data, str):
            try:
                product_data = json.loads(product_data)
            except Exception:
                product_data = None
        if not isinstance(product_data, dict):
            continue
        product_aliases = _collect_product_aliases(
            product_data,
            row_platform_product_id=str(row_data.get("platform_product_id") or "").strip() or None,
        )
        if alias_set.intersection(product_aliases):
            fallback_product_id = str(row_data.get("platform_product_id") or "").strip() or None
            return _normalize_product_detail_payload(
                product_data,
                fallback_product_id=fallback_product_id,
                merchant_id=merchant_id,
            )
    return None


async def _load_upstream_product_for_agent_detail(
    *,
    merchant_id: str,
    product_ref: str,
    context: AgentContext,
) -> Dict[str, Any]:
    alias_set = set(_expand_product_ref_aliases(product_ref))
    if not alias_set:
        return {"product": None, "query_source": None}

    try:
        products, query_source, _ = await get_products_hybrid(
            merchant_id=merchant_id,
            limit=AGENT_PRODUCT_DETAIL_UPSTREAM_SCAN_LIMIT,
            agent_id=getattr(context, "agent_id", "agent"),
            background_tasks=None,
            force_cache_only=False,
            allow_stale_cache=False,
        )
    except Exception as exc:
        logger.warning(
            "agent_get_product upstream detail probe failed",
            extra={
                "event": "agent_get_product.upstream_probe_failed",
                "merchant_id": merchant_id,
                "product_ref": product_ref,
                "error": str(exc),
            },
        )
        return {"product": None, "query_source": None}

    for item in products or []:
        if isinstance(item, StandardProduct):
            product_data = item.model_dump()
        elif hasattr(item, "dict"):
            product_data = item.dict()  # type: ignore[attr-defined]
        elif isinstance(item, dict):
            product_data = dict(item)
        else:
            continue
        aliases = _collect_product_aliases(
            product_data,
            row_platform_product_id=str(product_data.get("platform_product_id") or "").strip() or None,
        )
        if alias_set.intersection(aliases):
            normalized = _normalize_product_detail_payload(
                product_data,
                fallback_product_id=str(
                    product_data.get("platform_product_id")
                    or product_data.get("product_id")
                    or product_data.get("id")
                    or ""
                ).strip()
                or None,
                merchant_id=merchant_id,
            )
            return {"product": normalized, "query_source": query_source}

    return {"product": None, "query_source": query_source}


def _build_route_health(
    *,
    primary_path_used: str,
    primary_latency_ms: int,
    source_breakdown: Optional[Dict[str, Any]] = None,
    fallback_reason: Optional[str] = None,
    external_seed_health: Optional[Dict[str, Any]] = None,
    auth_lookup_ms: Optional[int] = None,
    auth_total_ms: Optional[int] = None,
    rate_limit_check_ms: Optional[int] = None,
    daily_quota_check_ms: Optional[int] = None,
    auth_dependency_total_ms: Optional[int] = None,
    db_pool_wait_ms: Optional[int] = None,
    stage_timings_ms: Optional[Dict[str, Any]] = None,
    orchestrator_path: Optional[str] = None,
    decision_node: Optional[str] = None,
    query_semantic_class: Optional[str] = None,
    external_fill_gate_reason: Optional[str] = None,
    funnel_metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    stale_cache_used = bool((source_breakdown or {}).get("stale_cache_used"))
    triggered = bool(fallback_reason) or stale_cache_used
    reason = fallback_reason or ("stale_cache_used" if stale_cache_used else None)
    seed_health = external_seed_health or {}
    stage_timings = stage_timings_ms or {}
    segment_fetch_ms = max(0, int(stage_timings.get("fetch_ms") or 0))
    segment_external_seed_ms = max(0, int(stage_timings.get("external_seed_ms") or 0))
    segment_filter_ms = max(0, int(stage_timings.get("filter_ms") or 0))
    segment_hydrate_ms = max(0, int(stage_timings.get("hydrate_ms") or 0))
    segment_rank_sort_ms = max(0, int(stage_timings.get("rank_sort_ms") or 0))
    segment_log_ms = max(0, int(stage_timings.get("log_ms") or 0))
    segment_known_total_ms = (
        segment_fetch_ms
        + segment_external_seed_ms
        + segment_filter_ms
        + segment_hydrate_ms
        + segment_rank_sort_ms
        + segment_log_ms
    )
    segment_unattributed_ms = max(
        0, max(0, int(primary_latency_ms or 0)) - segment_known_total_ms
    )
    semantic_retry_applied = bool(seed_health.get("semantic_retry_applied") or False)
    semantic_retry_query = str(seed_health.get("semantic_retry_query") or "").strip() or None
    semantic_retry_hits = max(0, int(seed_health.get("semantic_retry_hits") or 0))
    domain_filter_dropped_external = max(
        0,
        int(seed_health.get("domain_filter_dropped_external") or 0),
    )
    normalized_fill_gate_reason = (
        str(external_fill_gate_reason or "").strip()
        or str(seed_health.get("external_fill_gate_reason") or "").strip()
        or str(seed_health.get("external_seed_skip_reason") or "").strip()
        or None
    )
    normalized_semantic_class = (
        str(query_semantic_class or "").strip().lower()
        or str(seed_health.get("query_semantic_class") or "").strip().lower()
        or "default"
    )
    funnel = funnel_metrics or {}
    internal_raw_count = max(
        0,
        int(
            funnel.get("internal_raw_count")
            if funnel.get("internal_raw_count") is not None
            else (source_breakdown or {}).get("internal_count")
            or 0
        ),
    )
    external_raw_count = max(
        0,
        int(
            funnel.get("external_raw_count")
            if funnel.get("external_raw_count") is not None
            else (source_breakdown or {}).get("external_seed_count")
            or 0
        ),
    )
    merged_pre_limit_count = max(
        0,
        int(
            funnel.get("merged_pre_limit_count")
            or max(
                internal_raw_count + external_raw_count,
                int((source_breakdown or {}).get("internal_count") or 0)
                + int((source_breakdown or {}).get("external_seed_count") or 0),
            )
        ),
    )
    primary_quality_gate_passed = bool(
        funnel.get("primary_quality_gate_passed")
        if funnel.get("primary_quality_gate_passed") is not None
        else True
    )
    primary_quality_score_raw = funnel.get("primary_quality_score")
    try:
        primary_quality_score = (
            max(0.0, min(1.0, float(primary_quality_score_raw)))
            if primary_quality_score_raw is not None
            else None
        )
    except Exception:
        primary_quality_score = None
    low_quality_nonempty_detected = bool(
        funnel.get("low_quality_nonempty_detected") or False
    )
    supplement_attempted = bool(funnel.get("supplement_attempted") or False)
    supplement_skip_reason = str(funnel.get("supplement_skip_reason") or "").strip() or None
    if not supplement_attempted and not supplement_skip_reason and primary_quality_gate_passed:
        supplement_skip_reason = "not_needed"
    retry_attempt_count = max(0, int(funnel.get("retry_attempt_count") or 0))
    fallback_attempt_count = max(
        retry_attempt_count,
        int(funnel.get("fallback_attempt_count") or 0),
    )
    selected_fallback_attempt = max(0, int(funnel.get("selected_fallback_attempt") or 0))
    semantic_retry_actual_attempted = bool(
        funnel.get("semantic_retry_actual_attempted")
        if funnel.get("semantic_retry_actual_attempted") is not None
        else (
            semantic_retry_applied
            and (
                fallback_attempt_count > 1
                or bool(str(semantic_retry_query or "").strip())
            )
        )
    )
    final_returned_count = max(
        0,
        int(
            funnel.get("final_returned_count")
            if funnel.get("final_returned_count") is not None
            else internal_raw_count + external_raw_count
        ),
    )
    external_seed_skip_reason = str(seed_health.get("external_seed_skip_reason") or "").strip() or None
    external_seed_cache_hit = _derive_external_seed_cache_hit(
        skip_reason=external_seed_skip_reason,
        cache_hit=seed_health.get("external_seed_cache_hit") or False,
    )
    return {
        "orchestrator_path": str(orchestrator_path or "agent_api.products.search"),
        "decision_node": str(decision_node or primary_path_used or "unknown"),
        "primary_path_used": primary_path_used,
        "primary_latency_ms": max(0, int(primary_latency_ms or 0)),
        "fallback_triggered": triggered,
        "fallback_reason": reason,
        "query_semantic_class": normalized_semantic_class,
        "domain_filter_dropped_external": domain_filter_dropped_external,
        "external_fill_gate_reason": normalized_fill_gate_reason,
        "semantic_retry_applied": semantic_retry_applied,
        "semantic_retry_query": semantic_retry_query,
        "semantic_retry_hits": semantic_retry_hits,
        "external_seed_executed": bool(seed_health.get("external_seed_executed") or False),
        "external_seed_skip_reason": external_seed_skip_reason,
        **({"external_seed_timing_ms": {
            **seed_health["external_seed_timing_ms"],
            "filter": seed_health.get("fast_filter_ms", segment_filter_ms),
        }} if "external_seed_timing_ms" in seed_health else {}),
        **({"external_seed_timeout_phase": seed_health["external_seed_timeout_phase"]}
           if seed_health.get("external_seed_timeout_phase") else {}),
        **({"external_seed_expansion_skipped_equivalent": True}
           if seed_health.get("external_seed_expansion_skipped_equivalent") else {}),
        "external_seed_query_ms": max(0, int(seed_health.get("external_seed_query_ms") or 0)),
        "external_seed_build_ms": max(0, int(seed_health.get("external_seed_build_ms") or 0)),
        "external_seed_cache_hit": external_seed_cache_hit,
        "external_seed_query_timeout": bool(seed_health.get("external_seed_query_timeout") or False),
        **({"external_seed_pool_exhausted": True} if seed_health.get("external_seed_pool_exhausted") else {}),
        **({"external_seed_budget_reason": seed_health["external_seed_budget_reason"], "external_seed_incomplete": True}
           if seed_health.get("external_seed_budget_reason") else {}),
        **({"external_seed_pool_wait_ms": seed_health["external_seed_pool_wait_ms"]}
           if "external_seed_pool_wait_ms" in seed_health else {}),
        "external_seed_rows_fetched": max(0, int(seed_health.get("external_seed_rows_fetched") or 0)),
        "external_seed_rows_built": max(0, int(seed_health.get("external_seed_rows_built") or 0)),
        "external_seed_budget_exhausted": bool(seed_health.get("external_seed_budget_exhausted") or False),
        "external_seed_stage_a_rows": max(0, int(seed_health.get("external_seed_stage_a_rows") or 0)),
        "external_seed_stage_b_attempted": bool(seed_health.get("external_seed_stage_b_attempted") or False),
        "external_seed_stage_b_rows": max(0, int(seed_health.get("external_seed_stage_b_rows") or 0)),
        "external_seed_stage_b_timeout": bool(seed_health.get("external_seed_stage_b_timeout") or False),
        "external_seed_brand_strict_rows": max(0, int(seed_health.get("external_seed_brand_strict_rows") or 0)),
        "external_seed_brand_relevant_rows": max(0, int(seed_health.get("external_seed_brand_relevant_rows") or 0)),
        "external_seed_broad_fallback_used": bool(seed_health.get("external_seed_broad_fallback_used") or False),
        "external_seed_broad_scope_rows": max(0, int(seed_health.get("external_seed_broad_scope_rows") or 0)),
        "external_seed_build_exception_reasons": (
            dict(seed_health.get("external_seed_build_exception_reasons"))
            if isinstance(seed_health.get("external_seed_build_exception_reasons"), dict)
            else {}
        ),
        "external_seed_build_null_reasons": (
            dict(seed_health.get("external_seed_build_null_reasons"))
            if isinstance(seed_health.get("external_seed_build_null_reasons"), dict)
            else {}
        ),
        "external_seed_candidate_rows": max(0, int(seed_health.get("external_seed_candidate_rows") or 0)),
        "external_seed_build_tasks_started": max(0, int(seed_health.get("external_seed_build_tasks_started") or 0)),
        "external_seed_build_deadline_skips": max(0, int(seed_health.get("external_seed_build_deadline_skips") or 0)),
        "external_seed_returned_count": external_raw_count,
        "internal_raw_count": internal_raw_count,
        "external_raw_count": external_raw_count,
        "merged_pre_limit_count": merged_pre_limit_count,
        "primary_quality_gate_passed": primary_quality_gate_passed,
        "primary_quality_score": primary_quality_score,
        "low_quality_nonempty_detected": low_quality_nonempty_detected,
        "supplement_attempted": supplement_attempted,
        "supplement_skip_reason": supplement_skip_reason,
        "retry_attempt_count": retry_attempt_count,
        "fallback_attempt_count": fallback_attempt_count,
        "selected_fallback_attempt": selected_fallback_attempt,
        "semantic_retry_actual_attempted": semantic_retry_actual_attempted,
        "final_returned_count": final_returned_count,
        "auth_lookup_ms": max(0, int(auth_lookup_ms or 0)),
        "auth_total_ms": max(0, int(auth_total_ms or 0)),
        "rate_limit_check_ms": max(0, int(rate_limit_check_ms or 0)),
        "daily_quota_check_ms": max(0, int(daily_quota_check_ms or 0)),
        "auth_dependency_total_ms": max(0, int(auth_dependency_total_ms or 0)),
        "db_pool_wait_ms": max(0, int(db_pool_wait_ms or 0)),
        "segment_fetch_ms": segment_fetch_ms,
        "segment_external_seed_ms": segment_external_seed_ms,
        "segment_filter_ms": segment_filter_ms,
        "segment_hydrate_ms": segment_hydrate_ms,
        "segment_rank_sort_ms": segment_rank_sort_ms,
        "segment_log_ms": segment_log_ms,
        "segment_known_total_ms": segment_known_total_ms,
        "segment_unattributed_ms": segment_unattributed_ms,
    }


def _finalize_search_metadata(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    md = dict(metadata or {})
    route_health = md.get("route_health")
    if not isinstance(route_health, dict):
        route_health = {}
    search_decision = md.get("search_decision")
    if not isinstance(search_decision, dict):
        search_decision = None
    def _int_non_negative(value: Any) -> int:
        try:
            return max(0, int(value))
        except Exception:
            return 0

    route_health["orchestrator_path"] = str(
        route_health.get("orchestrator_path")
        or md.get("orchestrator_path")
        or "agent_api.products.search"
    )
    route_health["decision_node"] = str(
        route_health.get("decision_node")
        or md.get("decision_node")
        or route_health.get("primary_path_used")
        or md.get("query_source")
        or "unknown"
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
            or ""
        ).strip()
        or None
    )
    route_health["semantic_retry_applied"] = bool(
        route_health.get("semantic_retry_applied")
        if route_health.get("semantic_retry_applied") is not None
        else md.get("semantic_retry_applied")
    )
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
    route_health["external_seed_cache_hit"] = _derive_external_seed_cache_hit(
        skip_reason=route_health["external_seed_skip_reason"],
        cache_hit=(
            route_health.get("external_seed_cache_hit")
            if route_health.get("external_seed_cache_hit") is not None
            else md.get("external_seed_cache_hit")
        ),
    )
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
    build_drop_reasons = (
        route_health.get("external_seed_build_drop_reasons")
        if route_health.get("external_seed_build_drop_reasons") is not None
        else md.get("external_seed_build_drop_reasons")
    )
    route_health["external_seed_build_drop_reasons"] = (
        dict(build_drop_reasons) if isinstance(build_drop_reasons, dict) else {}
    )
    build_exception_reasons = (
        route_health.get("external_seed_build_exception_reasons")
        if route_health.get("external_seed_build_exception_reasons") is not None
        else md.get("external_seed_build_exception_reasons")
    )
    route_health["external_seed_build_exception_reasons"] = (
        dict(build_exception_reasons) if isinstance(build_exception_reasons, dict) else {}
    )
    build_null_reasons = (
        route_health.get("external_seed_build_null_reasons")
        if route_health.get("external_seed_build_null_reasons") is not None
        else md.get("external_seed_build_null_reasons")
    )
    route_health["external_seed_build_null_reasons"] = (
        dict(build_null_reasons) if isinstance(build_null_reasons, dict) else {}
    )
    route_health["external_seed_candidate_rows"] = _int_non_negative(
        route_health.get("external_seed_candidate_rows")
        if route_health.get("external_seed_candidate_rows") is not None
        else md.get("external_seed_candidate_rows")
    )
    route_health["external_seed_build_tasks_started"] = _int_non_negative(
        route_health.get("external_seed_build_tasks_started")
        if route_health.get("external_seed_build_tasks_started") is not None
        else md.get("external_seed_build_tasks_started")
    )
    route_health["external_seed_build_deadline_skips"] = _int_non_negative(
        route_health.get("external_seed_build_deadline_skips")
        if route_health.get("external_seed_build_deadline_skips") is not None
        else md.get("external_seed_build_deadline_skips")
    )
    route_health["internal_raw_count"] = _int_non_negative(
        route_health.get("internal_raw_count")
        if route_health.get("internal_raw_count") is not None
        else md.get("internal_raw_count")
    )
    route_health["external_raw_count"] = _int_non_negative(
        route_health.get("external_raw_count")
        if route_health.get("external_raw_count") is not None
        else md.get("external_raw_count")
    )
    source_breakdown = md.get("source_breakdown")
    source_breakdown = source_breakdown if isinstance(source_breakdown, dict) else {}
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
        str(
            route_health.get("supplement_skip_reason")
            or md.get("supplement_skip_reason")
            or ""
        ).strip()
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
        str(
            route_health.get("pivot_shadow_mode")
            or md.get("pivot_shadow_mode")
            or "disabled"
        ).strip()
        or "disabled"
    )
    route_health["pivot_rollout_mode"] = (
        str(
            route_health.get("pivot_rollout_mode")
            or md.get("pivot_rollout_mode")
            or "disabled"
        ).strip()
        or "disabled"
    )
    route_health["pivot_rollout_guard_passed"] = bool(
        route_health.get("pivot_rollout_guard_passed")
        if route_health.get("pivot_rollout_guard_passed") is not None
        else md.get("pivot_rollout_guard_passed")
    )
    fallback_reason = route_health.get("fallback_reason")
    if fallback_reason is None:
        fallback_reason = md.get("fallback_reason")
    route_health["fallback_reason"] = fallback_reason
    md["orchestrator_path"] = route_health["orchestrator_path"]
    md["decision_node"] = route_health["decision_node"]
    md["query_semantic_class"] = route_health["query_semantic_class"]
    md["domain_filter_dropped_external"] = route_health["domain_filter_dropped_external"]
    md["external_fill_gate_reason"] = route_health["external_fill_gate_reason"]
    md["semantic_retry_applied"] = route_health["semantic_retry_applied"]
    md["semantic_retry_query"] = route_health["semantic_retry_query"]
    md["semantic_retry_hits"] = route_health["semantic_retry_hits"]
    md["semantic_retry_actual_attempted"] = route_health["semantic_retry_actual_attempted"]
    md["external_seed_executed"] = route_health["external_seed_executed"]
    md["external_seed_skip_reason"] = route_health["external_seed_skip_reason"]
    md["external_seed_cache_hit"] = route_health["external_seed_cache_hit"]
    md["external_seed_query_timeout"] = route_health["external_seed_query_timeout"]
    if route_health.get("external_seed_budget_reason"):
        md["external_seed_incomplete"] = True
        md["external_seed_budget_reason"] = route_health["external_seed_budget_reason"]
    md["external_seed_rows_fetched"] = route_health["external_seed_rows_fetched"]
    md["external_seed_rows_built"] = route_health["external_seed_rows_built"]
    md["external_seed_brand_strict_rows"] = route_health["external_seed_brand_strict_rows"]
    md["external_seed_brand_relevant_rows"] = route_health["external_seed_brand_relevant_rows"]
    md["external_seed_broad_fallback_used"] = route_health["external_seed_broad_fallback_used"]
    md["external_seed_broad_scope_rows"] = route_health["external_seed_broad_scope_rows"]
    md["external_seed_build_drop_reasons"] = route_health["external_seed_build_drop_reasons"]
    md["external_seed_build_exception_reasons"] = route_health["external_seed_build_exception_reasons"]
    md["external_seed_build_null_reasons"] = route_health["external_seed_build_null_reasons"]
    md["external_seed_candidate_rows"] = route_health["external_seed_candidate_rows"]
    md["external_seed_build_tasks_started"] = route_health["external_seed_build_tasks_started"]
    md["external_seed_build_deadline_skips"] = route_health["external_seed_build_deadline_skips"]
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
    md["fallback_reason"] = fallback_reason
    if search_decision is not None:
        search_decision["query_semantic_class"] = route_health["query_semantic_class"]
        search_decision["domain_filter_dropped_external"] = route_health[
            "domain_filter_dropped_external"
        ]
        md["search_decision"] = search_decision
    if route_health:
        md["route_health"] = route_health
    return md


def _new_external_seed_health() -> Dict[str, Any]:
    return {
        "external_seed_executed": False,
        "external_seed_skip_reason": "not_attempted",
        "external_seed_query_ms": 0,
        "external_seed_build_ms": 0,
        "external_seed_cache_hit": False,
        "external_seed_query_timeout": False,
        "external_seed_rows_fetched": 0,
        "external_seed_rows_built": 0,
        "external_seed_budget_exhausted": False,
        "external_seed_stage_a_rows": 0,
        "external_seed_stage_b_attempted": False,
        "external_seed_stage_b_rows": 0,
        "external_seed_stage_b_timeout": False,
        "external_seed_brand_strict_rows": 0,
        "external_seed_brand_relevant_rows": 0,
        "external_seed_broad_fallback_used": False,
        "external_seed_broad_scope_rows": 0,
        "external_seed_build_drop_reasons": {},
        "external_seed_build_exception_reasons": {},
        "external_seed_build_null_reasons": {},
        "external_seed_candidate_rows": 0,
        "external_seed_build_tasks_started": 0,
        "external_seed_build_deadline_skips": 0,
        "domain_filter_dropped_external": 0,
        "external_fill_gate_reason": None,
        "query_semantic_class": "default",
        "semantic_retry_applied": False,
        "semantic_retry_query": None,
        "semantic_retry_hits": 0,
    }


def _apply_external_seed_metrics(
    *,
    external_seed_health: Dict[str, Any],
    metrics: Optional[Dict[str, Any]],
) -> None:
    if not isinstance(metrics, dict):
        return
    if "executed" in metrics:
        external_seed_health["external_seed_executed"] = bool(
            metrics.get("executed") or external_seed_health.get("external_seed_executed") or False
        )
    if "skip_reason" in metrics:
        normalized_skip_reason = str(metrics.get("skip_reason") or "").strip()
        external_seed_health["external_seed_skip_reason"] = normalized_skip_reason or None
    elif external_seed_health.get("external_seed_executed"):
        external_seed_health["external_seed_skip_reason"] = None
    external_seed_health["external_seed_query_ms"] = max(
        0, int(metrics.get("query_ms") or external_seed_health.get("external_seed_query_ms") or 0)
    )
    external_seed_health["external_seed_build_ms"] = max(
        0, int(metrics.get("build_ms") or external_seed_health.get("external_seed_build_ms") or 0)
    )
    external_seed_health["external_seed_cache_hit"] = _derive_external_seed_cache_hit(
        skip_reason=metrics.get("skip_reason", external_seed_health.get("external_seed_skip_reason")),
        cache_hit=metrics.get("cache_hit", external_seed_health.get("external_seed_cache_hit") or False),
    )
    external_seed_health["external_seed_query_timeout"] = bool(
        metrics.get("query_timeout", external_seed_health.get("external_seed_query_timeout") or False)
    )
    if "timing_ms" in metrics:
        external_seed_health["external_seed_timing_ms"] = {
            **metrics["timing_ms"],
            "build": external_seed_health["external_seed_build_ms"],
            "pool": max(0, int(metrics.get("pool_wait_ms") or 0)),
        }
    if metrics.get("timeout_phase"):
        external_seed_health["external_seed_timeout_phase"] = metrics["timeout_phase"]
    if metrics.get("expansion_skipped_equivalent"):
        external_seed_health["external_seed_expansion_skipped_equivalent"] = True
    if metrics.get("pool_exhausted"):
        external_seed_health["external_seed_pool_exhausted"] = True
    if metrics.get("budget_reason"):
        external_seed_health["external_seed_budget_reason"] = metrics["budget_reason"]
    if "pool_wait_ms" in metrics:
        external_seed_health["external_seed_pool_wait_ms"] = metrics["pool_wait_ms"]
    external_seed_health["external_seed_rows_fetched"] = max(
        0, int(metrics.get("rows_fetched") or external_seed_health.get("external_seed_rows_fetched") or 0)
    )
    external_seed_health["external_seed_rows_built"] = max(
        0, int(metrics.get("rows_built") or external_seed_health.get("external_seed_rows_built") or 0)
    )
    external_seed_health["external_seed_budget_exhausted"] = bool(
        metrics.get("budget_exhausted", external_seed_health.get("external_seed_budget_exhausted") or False)
    )
    external_seed_health["external_seed_stage_a_rows"] = max(
        0,
        int(metrics.get("stage_a_rows") or external_seed_health.get("external_seed_stage_a_rows") or 0),
    )
    external_seed_health["external_seed_stage_b_attempted"] = bool(
        metrics.get("stage_b_attempted")
        or external_seed_health.get("external_seed_stage_b_attempted")
        or False
    )
    external_seed_health["external_seed_stage_b_rows"] = max(
        0,
        int(metrics.get("stage_b_rows") or external_seed_health.get("external_seed_stage_b_rows") or 0),
    )
    external_seed_health["external_seed_stage_b_timeout"] = bool(
        metrics.get("stage_b_timeout")
        or external_seed_health.get("external_seed_stage_b_timeout")
        or False
    )
    external_seed_health["external_seed_brand_strict_rows"] = max(
        0,
        int(
            metrics.get("brand_strict_rows")
            or external_seed_health.get("external_seed_brand_strict_rows")
            or 0
        ),
    )
    external_seed_health["external_seed_brand_relevant_rows"] = max(
        0,
        int(
            metrics.get("brand_relevant_rows")
            or external_seed_health.get("external_seed_brand_relevant_rows")
            or 0
        ),
    )
    external_seed_health["external_seed_broad_fallback_used"] = bool(
        metrics.get("broad_fallback_used")
        or metrics.get("broad_scope_fallback_used")
        or external_seed_health.get("external_seed_broad_fallback_used")
        or False
    )
    external_seed_health["external_seed_broad_scope_rows"] = max(
        0,
        int(
            metrics.get("broad_scope_rows")
            or metrics.get("broad_scope_rows_fetched")
            or external_seed_health.get("external_seed_broad_scope_rows")
            or 0
        ),
    )
    build_drop_reasons = metrics.get("build_drop_reasons")
    if isinstance(build_drop_reasons, dict):
        existing_drop_reasons = external_seed_health.get("external_seed_build_drop_reasons")
        if not isinstance(existing_drop_reasons, dict):
            existing_drop_reasons = {}
        merged_drop_reasons: Dict[str, int] = dict(existing_drop_reasons)
        for key, raw_value in build_drop_reasons.items():
            normalized_key = str(key or "").strip().lower()
            if not normalized_key:
                continue
            merged_drop_reasons[normalized_key] = max(0, int(raw_value or 0))
        external_seed_health["external_seed_build_drop_reasons"] = merged_drop_reasons
    build_exception_reasons = metrics.get("build_exception_reasons")
    if isinstance(build_exception_reasons, dict):
        existing_exception_reasons = external_seed_health.get("external_seed_build_exception_reasons")
        if not isinstance(existing_exception_reasons, dict):
            existing_exception_reasons = {}
        merged_exception_reasons: Dict[str, int] = dict(existing_exception_reasons)
        for key, raw_value in build_exception_reasons.items():
            normalized_key = str(key or "").strip().lower()
            if not normalized_key:
                continue
            merged_exception_reasons[normalized_key] = max(0, int(raw_value or 0))
        external_seed_health["external_seed_build_exception_reasons"] = merged_exception_reasons
    build_null_reasons = metrics.get("build_null_reasons")
    if isinstance(build_null_reasons, dict):
        existing_null_reasons = external_seed_health.get("external_seed_build_null_reasons")
        if not isinstance(existing_null_reasons, dict):
            existing_null_reasons = {}
        merged_null_reasons: Dict[str, int] = dict(existing_null_reasons)
        for key, raw_value in build_null_reasons.items():
            normalized_key = str(key or "").strip().lower()
            if not normalized_key:
                continue
            merged_null_reasons[normalized_key] = max(0, int(raw_value or 0))
        external_seed_health["external_seed_build_null_reasons"] = merged_null_reasons
    external_seed_health["external_seed_candidate_rows"] = max(
        0,
        int(
            metrics.get("candidate_rows")
            or external_seed_health.get("external_seed_candidate_rows")
            or 0
        ),
    )
    external_seed_health["external_seed_build_tasks_started"] = max(
        0,
        int(
            metrics.get("build_tasks_started")
            or external_seed_health.get("external_seed_build_tasks_started")
            or 0
        ),
    )
    external_seed_health["external_seed_build_deadline_skips"] = max(
        0,
        int(
            metrics.get("build_deadline_skips")
            or external_seed_health.get("external_seed_build_deadline_skips")
            or 0
        ),
    )
    external_seed_health["domain_filter_dropped_external"] = max(
        0,
        int(
            metrics.get("domain_filter_dropped_external")
            or external_seed_health.get("domain_filter_dropped_external")
            or 0
        ),
    )
    semantic_class = str(
        metrics.get("query_semantic_class")
        or external_seed_health.get("query_semantic_class")
        or ""
    ).strip().lower()
    if semantic_class:
        external_seed_health["query_semantic_class"] = semantic_class
    external_seed_health["external_fill_gate_reason"] = _external_seed_fill_reason_from_metrics(
        metrics,
        default=(
            str(metrics.get("external_fill_gate_reason") or "").strip()
            or external_seed_health.get("external_fill_gate_reason")
            or None
        ),
    )
    external_seed_health["semantic_retry_applied"] = bool(
        metrics.get("semantic_retry_applied")
        or external_seed_health.get("semantic_retry_applied")
        or False
    )
    external_seed_health["semantic_retry_query"] = (
        str(metrics.get("semantic_retry_query") or "").strip()
        or external_seed_health.get("semantic_retry_query")
        or None
    )
    external_seed_health["semantic_retry_hits"] = max(
        0,
        int(
            metrics.get("semantic_retry_hits")
            or external_seed_health.get("semantic_retry_hits")
            or 0
        ),
    )


def _set_external_seed_skip_reason(
    *,
    external_seed_health: Dict[str, Any],
    reason: str,
) -> None:
    if not isinstance(external_seed_health, dict):
        return
    if bool(external_seed_health.get("external_seed_executed") or False):
        return
    normalized_reason = str(reason or "").strip()
    if not normalized_reason:
        return
    current_reason = str(external_seed_health.get("external_seed_skip_reason") or "").strip()
    if not current_reason or current_reason == "not_attempted":
        external_seed_health["external_seed_skip_reason"] = normalized_reason


def _normalize_external_seed_cache_query(query: Optional[str]) -> str:
    return " ".join(str(query or "").strip().lower().split())


def _normalize_external_seed_terms_for_cache(terms: Optional[List[str]]) -> List[str]:
    normalized: List[str] = []
    for term in terms or []:
        token = _normalize_brand_query_text(term)
        if not token:
            continue
        if token in normalized:
            continue
        normalized.append(token)
        if len(normalized) >= 8:
            break
    return normalized


def _external_seed_limit_bucket(limit: int) -> int:
    raw = max(1, int(limit or 1))
    bucket = ((raw + 9) // 10) * 10
    return max(10, min(AGENT_SEARCH_LIMIT_MAX, bucket))


def _normalize_external_seed_terms(terms: Optional[List[str]], *, max_terms: int = 8) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in terms or []:
        token = str(item or "").strip().lower()
        if not token:
            continue
        normalized = " ".join(re.findall(r"[a-z0-9]+", token))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
        if " " in normalized:
            compact = normalized.replace(" ", "")
            if len(compact) >= 4 and compact not in seen:
                seen.add(compact)
                out.append(compact)
        if len(out) >= max_terms:
            break
    return out


def _hash_external_seed_terms(terms: Optional[List[str]]) -> str:
    normalized = _normalize_external_seed_terms(terms)
    if not normalized:
        return "none"
    digest = hashlib.sha1("|".join(normalized).encode("utf-8")).hexdigest()
    return digest[:12]


def _build_external_seed_expansion_terms(
    *,
    query: Optional[str],
    query_semantic_class: Optional[str],
    brand_terms: Optional[List[str]],
) -> List[str]:
    semantic_class = str(query_semantic_class or "").strip().lower()
    query_terms = _normalize_external_seed_terms(
        [str(token or "") for token in re.findall(r"[a-z0-9]+", str(query or "").lower())],
        max_terms=12,
    )
    expansion_terms: List[str] = list(query_terms)
    if semantic_class == "fragrance":
        expansion_terms.extend(_FRAGRANCE_EXPANSION_TERMS)
    expansion_terms.extend(_normalize_external_seed_terms(brand_terms, max_terms=8))
    return _normalize_external_seed_terms(expansion_terms, max_terms=24)


def _resolve_external_seed_stage_b_min_rows(*, limit: int, query_semantic_class: Optional[str]) -> int:
    semantic_class = str(query_semantic_class or "").strip().lower()
    safe_limit = max(1, int(limit or 1))
    if semantic_class == "fragrance":
        return max(8, min(safe_limit, 20))
    return max(4, min(safe_limit, 12))


def _external_seed_fill_reason_from_metrics(metrics: Dict[str, Any], *, default: Optional[str]) -> Optional[str]:
    if not isinstance(metrics, dict):
        return default
    if metrics.get("budget_reason"):
        return metrics.get("external_fill_gate_reason") or default
    if bool(metrics.get("query_timeout") or False):
        return "external_seed_query_timeout"
    if bool(metrics.get("budget_exhausted") or False):
        return "external_seed_budget_exhausted"
    skip_reason = str(metrics.get("skip_reason") or "").strip()
    if skip_reason in {"seed_loader_error", "seed_table_missing"}:
        return skip_reason
    return default


def _build_external_seed_cache_key(
    *,
    query: Optional[str],
    market: str,
    strategy: str,
    surface: str,
    scope: str = "default",
    query_semantic_class: Optional[str] = None,
    expansion_terms: Optional[List[str]] = None,
    required_terms: Optional[List[str]] = None,
    hard_rule_prune: bool = False,
    limit: int,
    page_offset: int = 0,
    request_market_named: bool = True,
    serving_market: Optional[str] = None,
) -> str:
    """`request_market_named=False` (the request named no market) appends ONE extra component
    after the integer offset bucket. A key built for a named market always ENDS in that integer,
    so no market value — however spelled — can produce the unnamed key; and a named request's key
    is byte-identical to the key this function built before the flag existed.

    `serving_market` (the buyer's market, distinct from the `market` PARTITION -- see
    `agent_search_products`) appends its own LAST component only when named: a page served for
    an SG buyer out of the US partition must never share an entry with the US buyer's page, and a
    request naming no serving market builds exactly the key it always did."""
    normalized_query = _normalize_external_seed_cache_query(query)
    normalized_market = str(market or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
    normalized_strategy = str(strategy or "legacy").strip().lower() or "legacy"
    normalized_surface = str(surface or "all").strip().lower() or "all"
    normalized_scope = str(scope or "default").strip().lower() or "default"
    normalized_semantic_class = (
        str(query_semantic_class or "default").strip().lower() or "default"
    )
    normalized_required_terms = _normalize_external_seed_terms_for_cache(required_terms)
    required_terms_hash = (
        hashlib.sha1("||".join(normalized_required_terms).encode("utf-8")).hexdigest()[:12]
        if normalized_required_terms
        else "none"
    )
    expansion_hash = _hash_external_seed_terms(expansion_terms)
    limit_bucket = _external_seed_limit_bucket(limit)
    offset_bucket = max(0, int(page_offset or 0))
    prune_token = "prune1" if hard_rule_prune else "prune0"
    key = (
        f"{normalized_query}|{normalized_market}|{normalized_strategy}|{normalized_scope}|"
        f"{normalized_surface}|{normalized_semantic_class}|{expansion_hash}|{required_terms_hash}|"
        f"{prune_token}|{limit_bucket}|{offset_bucket}"
    )
    key = key if request_market_named else f"{key}|market_unnamed"
    normalized_serving = str(serving_market or "").strip().upper()
    return f"{key}|serving:{normalized_serving}" if normalized_serving else key


def _scope_seed_cache_key(
    cache_key: str, *, budget: Optional[discovery_budget.SeedBudget], req: Request, limit: int,
) -> str:
    # Separate protected reads and rollback. The minted redirect contains
    # a request origin. Never widen its reuse across agents or origins. A
    # complete protected page is only reusable for the same requested window.
    if budget is None:
        return cache_key
    scope = json.dumps([budget.agent, str(getattr(req, "base_url", "")), limit, budget.window_end])
    return cache_key + "|protected:" + hashlib.sha256(scope.encode()).hexdigest()


def _get_cached_external_seed_products(cache_key: str) -> Optional[List[Dict[str, Any]]]:
    now = time.perf_counter()
    entry = _EXTERNAL_SEED_SEARCH_CACHE.get(cache_key)
    if not isinstance(entry, dict):
        return None
    expires_at = float(entry.get("expires_at") or 0)
    if expires_at <= now:
        _EXTERNAL_SEED_SEARCH_CACHE.pop(cache_key, None)
        return None
    _EXTERNAL_SEED_SEARCH_CACHE.move_to_end(cache_key)
    items = entry.get("products")
    if not isinstance(items, list):
        return []
    # A product cached while the switch was on must not outlive it.
    hidden = {key for key, on in ((LISTED_OPTIONS_KEY, listed_options_enabled()), (LIVE_LOOKUP_KEY, live_lookup_enabled())) if not on}
    return [{k: v for k, v in item.items() if k not in hidden} if isinstance(item, dict) else item for item in items]


def _put_cached_external_seed_products(
    cache_key: str, products: List[Dict[str, Any]], *, build_errors: Optional[Dict[str, int]] = None,
) -> None:
    # Our own eval traffic reads this cache but never writes it (services/synthetic_call.py): its products
    # carry /r links stamped synthetic, whose clicks a real buyer served from here would lose.
    if is_synthetic_call():
        return
    ttl_seconds = AGENT_EXTERNAL_SEED_CACHE_HIT_TTL_SECONDS if products else AGENT_EXTERNAL_SEED_CACHE_EMPTY_TTL_SECONDS
    _EXTERNAL_SEED_SEARCH_CACHE[cache_key] = {
        "products": [dict(item) if isinstance(item, dict) else item for item in (products or [])],
        "expires_at": time.perf_counter() + max(1, int(ttl_seconds or 1)),
        "created_at": int(time.time()),
        **({"build_errors": dict(build_errors)} if build_errors else {}),
    }
    _EXTERNAL_SEED_SEARCH_CACHE.move_to_end(cache_key)
    max_entries = max(1, int(AGENT_EXTERNAL_SEED_CACHE_MAX_ENTRIES or 1))
    while len(_EXTERNAL_SEED_SEARCH_CACHE) > max_entries:
        _EXTERNAL_SEED_SEARCH_CACHE.popitem(last=False)


def _seed_page_incomplete(title_page_end: int, metrics: Dict[str, Any]) -> bool:
    return bool(metrics.get("budget_reason")) or bool(title_page_end and (
        metrics.get("query_timeout") or metrics.get("budget_exhausted")
        or metrics.get("title_query_exhausted") or metrics.get("title_build_exhausted")
    ))


def _should_cache_external_seed_result(
    *,
    products: List[Dict[str, Any]],
    metrics: Optional[Dict[str, Any]],
    title_page_end: int = 0,
) -> bool:
    if isinstance(metrics, dict) and _seed_page_incomplete(title_page_end, metrics):
        return False
    if products:
        return True
    if not isinstance(metrics, dict):
        return False
    query_semantic_class = str(metrics.get("query_semantic_class") or "").strip().lower()
    if query_semantic_class == "beauty":
        return False
    if bool(metrics.get("query_timeout") or False):
        return False
    if bool(metrics.get("budget_exhausted") or False):
        return False
    if int(metrics.get("rows_fetched") or 0) > 0 and int(metrics.get("rows_built") or 0) <= 0:
        return False
    skip_reason = str(metrics.get("skip_reason") or "").strip()
    if skip_reason in {"seed_loader_error", "seed_table_missing"}:
        return False
    return True


async def _run_seed_load(
    *, budget: Optional[discovery_budget.SeedBudget], metrics_out: Dict[str, Any],
    request_market: Optional[str], cache_key: Optional[str] = None, refresh: bool = False, **kwargs: Any,
) -> List[Dict[str, Any]]:
    if budget is None:
        return await _load_external_seed_products_for_search(
            request_market=request_market, metrics_out=metrics_out, **kwargs
        )

    # A refresh already acquired its permit before scheduling the task.
    permit = None
    if not refresh:
        if not cache_key:
            # Uncached and later pages still participate in duplicate admission.
            # This key controls concurrent work only, never response reuse.
            identity = json.dumps([
                budget.agent, _normalize_external_seed_cache_query(kwargs.get("query")),
                request_market, kwargs.get("serving_market"), kwargs.get("limit"),
                kwargs.get("page_offset"), kwargs.get("title_page_end"),
            ])
            cache_key = "uncached:" + hashlib.sha256(identity.encode()).hexdigest()
        if is_synthetic_call():
            cache_key = "synthetic:" + cache_key
        permit = discovery_budget.admission.acquire(budget, refresh=False, key=cache_key)
        if isinstance(permit, discovery_budget.Reason):
            discovery_budget.incomplete(metrics_out, permit)
            if permit is discovery_budget.Reason.DEADLINE:
                metrics_out["timeout_phase"] = "deadline"
            metrics_out["executed"] = False
            return []
    try:
        metrics_out.update(executed=True, skip_reason=None)
        products = await _load_external_seed_products_for_search(
            request_market=request_market, metrics_out=metrics_out, budget=budget, **kwargs
        )
        # Preserve usable checked rows on a partial response. Do not cache or
        # immediately retry partial work, even on the non-title path.
        reason = None
        if metrics_out.get("pool_exhausted"):
            reason = discovery_budget.Reason.POOL
        elif metrics_out.get("timeout_phase") in ("title_sql", "page_sql", "count_sql"):
            reason = discovery_budget.Reason.SQL
        elif metrics_out.get("deadline_exhausted"):
            reason = discovery_budget.Reason.DEADLINE
        elif metrics_out.get("source_unavailable"):
            reason = discovery_budget.Reason.UNAVAILABLE
        elif metrics_out.get("query_timeout") or metrics_out.get("title_query_exhausted"):
            reason = discovery_budget.Reason.SQL
        elif (metrics_out.get("budget_exhausted") or metrics_out.get("build_deadline_skips")
              or metrics_out.get("title_build_exhausted")):
            reason = discovery_budget.Reason.BUILD
        elif metrics_out.get("build_exception_reasons"):
            # A malformed surplus row need not invalidate a complete page.
            # Preserve diagnostics and keep runtime errors and short pages
            # out of cache. Never waive a timeout or unfinished work above.
            needed = budget.window_end or kwargs["limit"]
            if (len(products) < needed or metrics_out.get("build_unavailable")
                    or not metrics_out.get("malformed_build_rows")):
                reason = discovery_budget.Reason.BUILD
        if reason:
            discovery_budget.incomplete(metrics_out, reason, refresh=refresh)
        return products
    finally:
        if permit is not None:
            permit.release()


def _schedule_external_seed_cache_refresh(
    *,
    cache_key: str,
    budget: Optional[discovery_budget.SeedBudget] = None,
    req: Request,
    query: Optional[str],
    market: str,
    query_semantic_class: Optional[str],
    limit: int,
    page_offset: int,
    build_budget_ms: Optional[int],
    build_concurrency: Optional[int],
    include_seed_data_text_match: bool,
    enable_broad_fallback: bool,
    expansion_terms: Optional[List[str]],
    brand_terms: Optional[List[str]],
    brand_required_terms: Optional[List[str]],
    brand_prefer_terms: Optional[List[str]],
    brand_query_detected: bool,
    request_market: Optional[str] = None,
    title_page_end: int = 0,
    serving_market: Optional[str] = None,
) -> bool:
    if is_synthetic_call():
        # A refresh scheduled here would run synthetic (and hold the in-flight slot a real one needs).
        return False
    existing = _EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.get(cache_key)
    if existing is not None and not existing.done():
        return False

    permit = None
    if budget is not None:
        budget = budget.for_refresh()
        permit = discovery_budget.admission.acquire(budget, refresh=True, key=cache_key)
        if isinstance(permit, discovery_budget.Reason):
            discovery_budget.incomplete({}, permit, refresh=True)
            return False

    def _done(task: asyncio.Task) -> None:
        if _EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.get(cache_key) is task:
            _EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT.pop(cache_key, None)
        if permit is not None:
            permit.release()

    async def _runner() -> None:
        try:
            refresh_metrics: Dict[str, Any] = {}
            refreshed = await _run_seed_load(
                budget=budget, refresh=True,
                req=req,
                query=query,
                market=market,
                limit=limit,
                page_offset=page_offset,
                build_budget_ms=build_budget_ms,
                build_concurrency=build_concurrency,
                include_seed_data_text_match=include_seed_data_text_match,
                enable_broad_fallback=enable_broad_fallback,
                query_semantic_class=query_semantic_class,
                expansion_terms=expansion_terms,
                brand_terms=brand_terms,
                brand_required_terms=brand_required_terms,
                brand_prefer_terms=brand_prefer_terms,
                brand_query_detected=brand_query_detected,
                title_page_end=title_page_end,
                metrics_out=refresh_metrics,
                request_market=request_market,
                serving_market=serving_market,
            )
            if _should_cache_external_seed_result(
                products=refreshed or [], metrics=refresh_metrics, title_page_end=title_page_end
            ):
                _put_cached_external_seed_products(
                    cache_key, refreshed or [],
                    build_errors=refresh_metrics.get("build_exception_reasons") if budget else None,
                )
        except Exception:
            logger.debug("external seed async cache refresh failed", exc_info=True)

    # A task cancelled before its first instruction runs no finally block.
    coro = _runner()
    try:
        task = asyncio.create_task(coro)
    except BaseException:
        coro.close()
        if permit is not None:
            permit.release()
        raise
    _EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT[cache_key] = task
    task.add_done_callback(_done)
    return True


def _seed_pool_limit(*, limit: int, offset: int, unified: bool, brand: bool) -> int:
    """How many external listings a search reads before it ranks them and cuts the page asked for.

    The search cuts the page itself, from everything it ranked. So it reads from the first row, never
    from `offset`: skipping in the read as well would skip every page after the first twice. Later pages
    read the same rows as the first until the page asked for ends past them.
    """
    pool = min(300, max(24, int(limit or 20) * (4 if unified else 2), int(offset or 0) + int(limit or 20)))
    return min(360, max(pool, 180)) if brand else pool


async def _load_external_seed_products_with_cache(
    *,
    req: Request,
    budget: Optional[discovery_budget.SeedBudget] = None,
    query: Optional[str],
    market: Optional[str] = None,
    query_semantic_class: Optional[str],
    limit: int,
    build_budget_ms: Optional[int],
    build_concurrency: Optional[int],
    include_seed_data_text_match: bool,
    normalized_seed_strategy: str,
    normalized_catalog_surface: str,
    page_offset: int,
    enable_broad_fallback: bool = False,
    expansion_terms: Optional[List[str]] = None,
    brand_terms: Optional[List[str]] = None,
    brand_required_terms: Optional[List[str]] = None,
    brand_prefer_terms: Optional[List[str]] = None,
    brand_query_detected: bool = False,
    metrics_out: Optional[Dict[str, Any]] = None,
    title_page_end: int = 0,
    serving_market: Optional[str] = None,
) -> List[Dict[str, Any]]:
    normalized_market = str(market or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
    # `serving_market` NEVER becomes `request_market`. The minted `/r` token's market is the seed
    # ROW's (US for every SGD seed), and `request_market_observed` would stamp it observed from a
    # request that named only a serving market -- a token saying "US, observed" for an SG buyer,
    # which the warm lane then forwards to the purchasability gate. A wrong observed market is
    # strictly worse than none (services/outbound_links_service, MARKET PROVENANCE), so a
    # serving-market-only request keeps its tokens UNOBSERVED, exactly like a market-less one.
    metrics = metrics_out if isinstance(metrics_out, dict) else {}
    metrics.setdefault("executed", False)
    metrics.setdefault("skip_reason", "not_attempted")
    metrics.setdefault("cache_hit", False)
    metrics.setdefault("query_ms", 0)
    metrics.setdefault("build_ms", 0)
    metrics.setdefault("query_timeout", False)
    metrics.setdefault("rows_fetched", 0)
    metrics.setdefault("rows_built", 0)
    metrics.setdefault(
        "query_semantic_class",
        str(query_semantic_class or "default").strip().lower() or "default",
    )
    metrics.setdefault("budget_exhausted", False)
    metrics.setdefault("brand_strict_rows", 0)
    metrics.setdefault("brand_relevant_rows", 0)
    metrics.setdefault("broad_fallback_used", False)
    metrics.setdefault("broad_scope_rows", 0)

    normalized_brand_required_terms = _normalize_external_seed_terms_for_cache(
        brand_required_terms if brand_required_terms is not None else brand_terms
    )
    normalized_brand_prefer_terms = _normalize_external_seed_terms_for_cache(
        brand_prefer_terms if brand_prefer_terms is not None else brand_terms
    )

    if budget is None:
        budget = discovery_budget.for_search()
    is_first_screen = int(page_offset or 0) == 0
    if not AGENT_EXTERNAL_SEED_CACHE_ENABLED or (AGENT_EXTERNAL_SEED_CACHE_FIRST_SCREEN_ONLY and not is_first_screen):
        metrics["executed"] = True
        metrics["skip_reason"] = None
        return await _run_seed_load(
            budget=budget, req=req,
            query=query,
            market=normalized_market,
            limit=limit,
            page_offset=page_offset,
            build_budget_ms=build_budget_ms,
            build_concurrency=build_concurrency,
            include_seed_data_text_match=include_seed_data_text_match,
            enable_broad_fallback=enable_broad_fallback,
            query_semantic_class=query_semantic_class,
            expansion_terms=expansion_terms,
            brand_terms=brand_terms,
            brand_required_terms=normalized_brand_required_terms,
            brand_prefer_terms=normalized_brand_prefer_terms,
            brand_query_detected=brand_query_detected,
            title_page_end=title_page_end,
            metrics_out=metrics,
            request_market=market,
            serving_market=serving_market,
        )

    cache_scope = (
        "brand_broad"
        if enable_broad_fallback
        else ("brand_strict" if brand_query_detected else "default")
    )
    # THE CACHED PRODUCTS CARRY MINTED `/r` TOKENS, and a token's `market_observed` depends on
    # whether THIS request named a market. A market-less request and a `market=US` request both
    # serve the US partition, but only the second may stamp its tokens observed — so they must
    # not share one entry, or whichever filled it first would decide for the other. The key is
    # split ONLY for the market-less case: a request that names its market builds exactly the
    # key it always did. The split is its OWN key component (see `_build_external_seed_cache_key`),
    # not a suffix on the market, so no raw market — "us~unobserved" included — can collide
    # with it.
    cache_key = _build_external_seed_cache_key(
        query=query,
        market=normalized_market,
        request_market_named=request_market_observed(market),
        serving_market=serving_market,
        strategy=normalized_seed_strategy,
        surface=normalized_catalog_surface,
        scope=cache_scope,
        query_semantic_class=query_semantic_class,
        expansion_terms=expansion_terms,
        required_terms=normalized_brand_required_terms if brand_query_detected else None,
        hard_rule_prune=bool(SEARCH_EXTERNAL_HARD_RULE_PRUNE),
        limit=limit,
        page_offset=page_offset,
    )
    # Explicit category, price or stock filters may need candidates outside a
    # narrow title page. Never serve the narrower cache entry to those callers.
    if title_page_end:
        cache_key += f"|title:{title_page_end}"
        if brand_query_detected and _env_bool("AGENT_EXTERNAL_SEED_BRAND_TITLE_ENABLED", False):
            cache_key += "|brand-title"
    if _external_seed_word_rank_enabled():
        cache_key += "|words"
        if not brand_query_detected and _env_bool("AGENT_EXTERNAL_SEED_INDEXED_METADATA_ENABLED", False):
            cache_key += "|indexed-metadata"
    if _external_seed_light_read_enabled():
        cache_key += "|light"
    if not brand_query_detected and _skip_ordinary_seed_expansion():
        cache_key += "|no-expansion"
    cache_key = _scope_seed_cache_key(cache_key, budget=budget, req=req, limit=limit)
    cached_products = _get_cached_external_seed_products(cache_key)
    # Unified relevance is recall-first: an empty cache entry is not authoritative,
    # because it can freeze broad beauty queries at zero external recall after a
    # transient empty sync. Fall through to a live refresh instead of hard-zeroing.
    bypass_empty_cache_hit = (
        cached_products is not None
        and not cached_products
        and normalized_seed_strategy == "unified_relevance"
    )
    if cached_products is not None and not bypass_empty_cache_hit:
        metrics["executed"] = False
        metrics["skip_reason"] = "cache_hit"
        metrics["cache_hit"] = True
        if budget is not None:
            errors = _EXTERNAL_SEED_SEARCH_CACHE.get(cache_key, {}).get("build_errors")
            if errors:
                metrics["build_exception_reasons"] = dict(errors)
        metrics["rows_fetched"] = len(cached_products)
        metrics["rows_built"] = len(cached_products)
        metrics["query_ms"] = 0
        metrics["build_ms"] = 0
        metrics["query_timeout"] = False
        metrics["budget_exhausted"] = False
        metrics["external_fill_gate_reason"] = "cache_hit"
        metrics["brand_strict_rows"] = len(cached_products)
        if brand_query_detected and normalized_brand_prefer_terms:
            metrics["brand_relevant_rows"] = sum(
                1
                for product in cached_products
                if _is_brand_relevant_product(product, normalized_brand_prefer_terms)
            )
        else:
            metrics["brand_relevant_rows"] = len(cached_products)
        # PR-02: refresh-on-thin. Recall probe v2 (pivota-agent-ui#139)
        # showed shopping queries pinned at thin cache values (e.g. linen
        # summer dress=4) because cache_hit short-circuits without ever
        # re-fetching. When the cached row count is below the recall floor,
        # schedule an async refresh so the NEXT request gets fresh data.
        # Returns cache for this turn (no user-visible latency hit).
        # Threshold env-overridable, defaults to 6 (matching SUMMARY.md PASS
        # threshold). Disable by setting floor to 0.
        thin_cache_refresh_floor = int(
            _env_float(
                "EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR",
                6.0,
                min_value=0.0,
                max_value=200.0,
            )
        )
        if (
            thin_cache_refresh_floor > 0
            and len(cached_products) < thin_cache_refresh_floor
        ):
            metrics["thin_cache_refresh_scheduled"] = bool(
                _schedule_external_seed_cache_refresh(
                    cache_key=cache_key, budget=budget,
                    req=req,
                    query=query,
                    market=normalized_market,
                    query_semantic_class=query_semantic_class,
                    limit=limit,
                    page_offset=page_offset,
                    build_budget_ms=build_budget_ms,
                    build_concurrency=build_concurrency,
                    include_seed_data_text_match=include_seed_data_text_match,
                    enable_broad_fallback=enable_broad_fallback,
                    expansion_terms=expansion_terms,
                    brand_terms=brand_terms,
                    brand_required_terms=normalized_brand_required_terms,
                    brand_prefer_terms=normalized_brand_prefer_terms,
                    brand_query_detected=brand_query_detected,
                    title_page_end=title_page_end,
                    request_market=market,
                    serving_market=serving_market,
                )
            )
        return cached_products[:limit]

    metrics["cache_hit"] = False
    sync_rows = await _run_seed_load(
        budget=budget, cache_key=cache_key, req=req,
        query=query,
        market=normalized_market,
        limit=limit,
        page_offset=page_offset,
        build_budget_ms=build_budget_ms,
        build_concurrency=build_concurrency,
        include_seed_data_text_match=include_seed_data_text_match,
        enable_broad_fallback=enable_broad_fallback,
        query_semantic_class=query_semantic_class,
        expansion_terms=expansion_terms,
        brand_terms=brand_terms,
        brand_required_terms=normalized_brand_required_terms,
        brand_prefer_terms=normalized_brand_prefer_terms,
        brand_query_detected=brand_query_detected,
        title_page_end=title_page_end,
        metrics_out=metrics,
        request_market=market,
        serving_market=serving_market,
    )
    # Counts and times only, never what was searched for.
    logger.info(
        "external seed read light=%s reads=%s build_ms=%s rows_built=%s timeout=%s",
        _external_seed_light_read_enabled(),
        " ".join(f"{r['read']}:{r['ms']}ms/{r['rows']}{'/timeout' if r['timeout'] else ''}" for r in metrics.get("reads") or []),
        metrics.get("build_ms"), len(sync_rows or []), bool(metrics.get("query_timeout")),
    )
    if metrics.get("budget_reason"):
        return sync_rows
    metrics["executed"] = True
    if sync_rows:
        metrics["skip_reason"] = "cache_miss_sync_filled"
    elif not str(metrics.get("skip_reason") or "").strip():
        metrics["skip_reason"] = "cache_miss_sync_empty"
    metrics["external_fill_gate_reason"] = _external_seed_fill_reason_from_metrics(
        metrics,
        default=metrics.get("skip_reason"),
    )
    if _should_cache_external_seed_result(products=sync_rows or [], metrics=metrics, title_page_end=title_page_end):
        _put_cached_external_seed_products(
            cache_key, sync_rows or [], build_errors=metrics.get("build_exception_reasons") if budget else None,
        )
    # Protected misses already ran all stages within their allowance.
    # Do not schedule the same query again immediately on a genuine miss.
    if budget is None and not sync_rows and not _seed_page_incomplete(title_page_end, metrics):
        _schedule_external_seed_cache_refresh(
            cache_key=cache_key, budget=budget,
            req=req,
            query=query,
            market=normalized_market,
            query_semantic_class=query_semantic_class,
            limit=limit,
            page_offset=page_offset,
            build_budget_ms=build_budget_ms,
            build_concurrency=build_concurrency,
            include_seed_data_text_match=include_seed_data_text_match,
            enable_broad_fallback=enable_broad_fallback,
            expansion_terms=expansion_terms,
            brand_terms=brand_terms,
            brand_required_terms=normalized_brand_required_terms,
            brand_prefer_terms=normalized_brand_prefer_terms,
            brand_query_detected=brand_query_detected,
            title_page_end=title_page_end,
            request_market=market,
            serving_market=serving_market,
        )
    return sync_rows[:limit]


def _build_product_search_blob(product: Dict[str, Any]) -> str:
    tags = product.get("tags")
    if isinstance(tags, list):
        tags_text = " ".join(str(v or "").strip() for v in tags if str(v or "").strip())
    else:
        tags_text = str(tags or "").strip()
    seed_data = _ensure_json_obj(product.get("seed_data"))
    seed_tags = seed_data.get("tags")
    if isinstance(seed_tags, list):
        seed_tags_text = " ".join(str(v or "").strip() for v in seed_tags if str(v or "").strip())
    else:
        seed_tags_text = str(seed_tags or "").strip()
    parts = [
        product.get("title"),
        product.get("name"),
        product.get("description"),
        product.get("product_type"),
        product.get("category"),
        product.get("vendor"),
        product.get("brand"),
        tags_text,
        product.get("external_domain"),
        product.get("external_url"),
        product.get("canonical_url"),
        product.get("destination_url"),
        seed_data.get("title"),
        seed_data.get("description"),
        seed_data.get("brand"),
        seed_data.get("vendor"),
        seed_data.get("manufacturer"),
        seed_data.get("product_type"),
        seed_data.get("category"),
        seed_tags_text,
    ]
    return " ".join(str(v or "").strip().lower() for v in parts if str(v or "").strip())


def _is_brand_relevant_product(product: Dict[str, Any], brand_terms: List[str]) -> bool:
    terms = [str(term or "").strip().lower() for term in (brand_terms or []) if str(term or "").strip()]
    if not terms:
        return True
    blob = _build_product_search_blob(product)
    if not blob:
        return False
    compact_blob = blob.replace(" ", "")
    for term in terms:
        normalized_term = _normalize_brand_query_text(term)
        if not normalized_term:
            continue
        if normalized_term in blob:
            return True
        compact_term = normalized_term.replace(" ", "")
        if compact_term and compact_term in compact_blob:
            return True
        tokens = [token for token in re.findall(r"[a-z0-9]+", normalized_term) if token]
        core_tokens = [token for token in tokens if token not in _BRAND_HINT_SUFFIXES]
        candidate_tokens = core_tokens or tokens
        if not candidate_tokens:
            continue
        if len(candidate_tokens) == 1:
            if candidate_tokens[0] in blob:
                return True
            continue
        if all(token in blob for token in candidate_tokens):
            return True
    return False


def _normalize_catalog_surface(raw: Optional[str]) -> str:
    token = str(raw or "").strip().lower()
    if token in {"beauty", "skincare", "cosmetic", "cosmetics"}:
        return CATALOG_SURFACE_BEAUTY
    return "all"


def _is_likely_beauty_product(product: Dict[str, Any]) -> bool:
    if not isinstance(product, dict):
        return False
    blob = _build_product_search_blob(product)
    if not blob:
        return False
    return any(keyword in blob for keyword in _CATALOG_BEAUTY_KEYWORDS)


def _matches_catalog_surface(product: Dict[str, Any], catalog_surface: str) -> bool:
    if str(catalog_surface or "all").strip().lower() != CATALOG_SURFACE_BEAUTY:
        return True
    return _is_likely_beauty_product(product)


def _score_fast_mode_relevance(
    product: Dict[str, Any],
    *,
    normalized_query: str,
    query_terms: List[str],
) -> float:
    if not normalized_query:
        return 1.0
    title = str(product.get("title") or product.get("name") or "").strip().lower()
    blob = _build_product_search_blob(product)
    if normalized_query and normalized_query in title:
        return 1.0 if normalized_query == title else 0.92
    if normalized_query and normalized_query in blob:
        return 0.8

    terms = [str(t or "").strip().lower() for t in query_terms if str(t or "").strip()]
    if not terms:
        terms = [tok for tok in normalized_query.split() if tok]
    if not terms:
        return 0.0
    hits = sum(1 for term in terms if term in blob)
    if hits <= 0:
        return 0.0
    return 0.45 + (hits / max(1, len(terms))) * 0.45


def _passes_category_filter_fast(product: Dict[str, Any], normalized_category: str) -> bool:
    if not normalized_category:
        return True
    category_blob = " ".join(
        [
            str(product.get("category") or ""),
            str(product.get("product_type") or ""),
            str(product.get("title") or ""),
            str(product.get("name") or ""),
            " ".join(product.get("tags") or []) if isinstance(product.get("tags"), list) else str(product.get("tags") or ""),
        ]
    ).lower()
    return normalized_category in category_blob


async def _search_products_fast_mode(
    *,
    merchant_scope: Optional[List[str]],
    query: Optional[str],
    category: Optional[str],
    catalog_surface: str,
    min_price: Optional[float],
    max_price: Optional[float],
    in_stock_only: bool,
    limit: int,
    offset: int,
    normalized_seed_strategy: str,
    allow_external_seed: bool,
    allow_stale_cache: bool,
    query_semantic_class: str = "default",
    expected_currency: Optional[str] = None,
) -> Dict[str, Any]:
    normalized_seed_strategy = _normalize_external_seed_strategy(
        normalized_seed_strategy, fallback="legacy"
    )
    normalized_query = str(query or "").strip().lower()
    normalized_category = str(category or "").strip().lower()
    page_limit = max(1, min(int(limit or 20), AGENT_SEARCH_LIMIT_MAX))
    page_offset = max(0, int(offset or 0))
    if normalized_query:
        fetch_limit = min(
            AGENT_SEARCH_FAST_MODE_QUERY_CANDIDATE_LIMIT,
            max(page_limit * 12 + 60, 180),
        )
    else:
        fetch_limit = min(
            AGENT_SEARCH_FAST_MODE_CANDIDATE_LIMIT,
            max(page_limit * 20 + 100, 300),
        )

    where_clauses: List[str] = []
    if not AGENT_SEARCH_FAST_MODE_SKIP_MERCHANT_JOIN:
        where_clauses.extend(
            [
                # Approved, not merely "not rejected": a merchant pending staff
                # review that connected a PSP is not transactable (D-09).
                "mo.status = 'approved'",
                "mo.psp_connected = true",
            ]
        )
    params: Dict[str, Any] = {
        "limit": fetch_limit,
        "offset": 0,
    }
    if merchant_scope:
        where_clauses.append("pc.merchant_id = ANY(:merchant_ids)")
        params["merchant_ids"] = merchant_scope
    if not allow_stale_cache:
        where_clauses.append("(pc.expires_at IS NULL OR pc.expires_at > NOW())")
    cache_query_terms = _build_fast_mode_cache_query_terms(
        normalized_query=normalized_query,
        query_semantic_class=query_semantic_class,
    )
    if cache_query_terms:
        cache_where_parts: List[str] = []
        for idx, term in enumerate(cache_query_terms):
            key = f"cache_like_{idx}"
            params[key] = f"%{term.lower()}%"
            cache_where_parts.append(
                "("
                + "LOWER(COALESCE(pc.product_data->>'title','')) LIKE :" + key
                + " OR LOWER(COALESCE(pc.product_data->>'description','')) LIKE :" + key
                + " OR LOWER(COALESCE(pc.product_data->>'product_type','')) LIKE :" + key
                + " OR LOWER(COALESCE(pc.product_data->>'vendor','')) LIKE :" + key
                + " OR LOWER(CAST(pc.product_data AS TEXT)) LIKE :" + key
                + ")"
            )
        where_clauses.append("(" + " OR ".join(cache_where_parts) + ")")

    # ADR-033 P4: an excluded connected merchant's rows, dropped before the LIMIT ("" with nothing excluded).
    _sx_sql, _sx_binds = await _seller_exclusion.connected_sql(surface="agent_search_fast_mode", alias="pc")
    params.update(_sx_binds)
    if AGENT_SEARCH_FAST_MODE_SKIP_MERCHANT_JOIN:
        rows = await database.fetch_all(
            f"""
            SELECT pc.merchant_id,
                   NULL::TEXT AS merchant_name,
                   pc.product_data,
                   pc.cached_at,
                   pc.expires_at
            FROM products_cache pc
            WHERE {' AND '.join(where_clauses)}{_sx_sql}
            ORDER BY pc.cached_at DESC NULLS LAST, pc.id DESC
            LIMIT :limit
            OFFSET :offset
            """,
            params,
        )
    else:
        rows = await database.fetch_all(
            f"""
            SELECT pc.merchant_id,
                   mo.business_name AS merchant_name,
                   pc.product_data,
                   pc.cached_at,
                   pc.expires_at
            FROM products_cache pc
            JOIN merchant_onboarding mo
              ON mo.merchant_id = pc.merchant_id
            WHERE {' AND '.join(where_clauses)}{_sx_sql}
            ORDER BY pc.cached_at DESC NULLS LAST, pc.id DESC
            LIMIT :limit
            OFFSET :offset
            """,
            params,
        )

    internal_ranked: List[Dict[str, Any]] = []
    external_ranked: List[Dict[str, Any]] = []
    stale_cache_used = False
    seen_keys = set()

    # ADR-033 P4: an excluded connected merchant's rows (the same rows, untouched, with SELLER_EXCLUSION off).
    rows = await _seller_exclusion.drop_excluded_cache_rows(rows or [], surface="agent_search_fast_mode")
    for row in rows or []:
        row_data = _row_as_dict(row)
        if not row_data:
            continue
        pdata = row_data.get("product_data")
        if isinstance(pdata, str):
            try:
                pdata = json.loads(pdata)
            except Exception:
                continue
        if not isinstance(pdata, dict):
            continue
        product = dict(pdata)
        product["merchant_id"] = str(row_data.get("merchant_id") or product.get("merchant_id") or "").strip()
        product["merchant_name"] = row_data.get("merchant_name") or product.get("merchant_name") or "Unknown"
        if not product["merchant_id"]:
            continue
        projection = _build_agent_push_projection(
            product,
            checked_at=row_data.get("cached_at") or row_data.get("expires_at"),
        )
        if projection.get("agent_push_status") == AGENT_PUSH_STATUS_EXCLUDED:
            continue
        if not _matches_catalog_surface(product, catalog_surface):
            continue
        if not _passes_retrieval_profile_filter(product, query_semantic_class):
            continue

        key = f"{product['merchant_id']}::{str(product.get('product_id') or product.get('id') or '').strip()}"
        if key in seen_keys:
            continue
        seen_keys.add(key)

        if not _passes_explicit_commerce_filters(
            product,
            in_stock_only=in_stock_only,
            min_price=min_price,
            max_price=max_price,
            expected_currency=expected_currency,
        ):
            continue
        if not _passes_category_filter_fast(product, normalized_category):
            continue

        score = _score_fast_mode_relevance(
            product,
            normalized_query=normalized_query,
            query_terms=[tok for tok in normalized_query.split() if tok],
        )
        is_external_seed = (
            str(product.get("merchant_id") or "").strip() == EXTERNAL_SEED_MERCHANT_ID
            or str(product.get("source") or "").strip() == "external_seed"
        )
        score = _apply_semantic_soft_penalty(
            product=product,
            score=score,
            query_semantic_class=query_semantic_class,
            normalized_query=normalized_query,
        )
        if normalized_query and score <= 0 and not (
            SEARCH_EXTERNAL_HARD_RULE_PRUNE and is_external_seed
        ):
            continue
        product["relevance_score"] = score
        product["ranking_score"] = score
        product["ranking_features"] = {"mode": "fast_mode"}

        query_source = str(product.get("query_source") or "")
        if "stale" in query_source.lower():
            stale_cache_used = True

        if is_external_seed and allow_external_seed:
            external_ranked.append(product)
        elif not is_external_seed:
            internal_ranked.append(product)

    internal_ranked.sort(key=lambda p: p.get("ranking_score", 0.0), reverse=True)
    external_ranked.sort(key=lambda p: p.get("ranking_score", 0.0), reverse=True)

    ranked: List[Dict[str, Any]]
    if normalized_seed_strategy == "unified_relevance":
        ranked = internal_ranked + external_ranked
        ranked.sort(
            key=lambda p: float(p.get("ranking_score", p.get("relevance_score", 0.0)) or 0.0),
            reverse=True,
        )
    else:
        ranked = internal_ranked + external_ranked

    total = len(ranked)
    paginated = ranked[page_offset : page_offset + page_limit]
    external_count = sum(
        1
        for product in paginated
        if str(product.get("merchant_id") or "").strip() == EXTERNAL_SEED_MERCHANT_ID
        or str(product.get("source") or "").strip() == "external_seed"
    )
    source_breakdown = {
        "internal_count": len(paginated) - external_count,
        "external_seed_count": external_count,
        "stale_cache_used": stale_cache_used,
        "strategy_applied": normalized_seed_strategy if allow_external_seed else "external_seed_disabled",
    }
    return {
        "products": paginated,
        "total": total,
        "source_breakdown": source_breakdown,
        "ranked_candidates": ranked,
    }


def _known_product_stock_state(product: Dict[str, Any]) -> Optional[bool]:
    """Return a stock decision only when the row carries an explicit signal."""
    verification = product.get("commerce_verification")
    if isinstance(verification, dict) and verification.get("required") is True:
        return None
    # The normalized availability string comes from the live offer chain and
    # takes precedence over the scrape-time boolean when they disagree.
    for value in (product.get("availability"), product.get("in_stock")):
        if isinstance(value, bool):
            return value
        if value is None:
            continue
        raw = str(value).strip().lower()
        if raw in {"true", "1", "yes", "in_stock", "in stock", "instock", "available"}:
            return True
        if raw in {
            "false", "0", "no", "out_of_stock", "out of stock", "outofstock",
            "sold_out", "sold out", "soldout", "unavailable", "discontinued",
        }:
            return False
    return None


def _known_product_price(
    product: Dict[str, Any], *, expected_currency: Optional[str] = None
) -> Optional[float]:
    """Return a finite, currency-qualified price or preserve it as unknown."""
    verification = product.get("commerce_verification")
    if isinstance(verification, dict) and verification.get("required") is True:
        return None
    raw = product.get("price")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    sentinel = float("nan")
    price = _safe_price_number(raw, sentinel)
    if price != price or price in {float("inf"), float("-inf")}:
        return None
    currency = str(
        product.get("currency")
        or product.get("currency_code")
        or product.get("price_currency")
        or ""
    ).strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        return None
    if expected_currency and currency != str(expected_currency).strip().upper():
        return None
    return price


def _passes_explicit_commerce_filters(
    product: Dict[str, Any],
    *,
    in_stock_only: bool,
    min_price: Optional[float],
    max_price: Optional[float],
    expected_currency: Optional[str] = None,
) -> bool:
    """Keep unknown commerce facts discoverable, but never claim a strict match."""
    if in_stock_only and _known_product_stock_state(product) is not True:
        return False
    if min_price is None and max_price is None:
        return True
    price = _known_product_price(product, expected_currency=expected_currency)
    if price is None:
        return False
    if min_price is not None and price < float(min_price):
        return False
    if max_price is not None and price > float(max_price):
        return False
    return True


def _request_base_url(req: Request) -> str:
    return str(req.base_url).rstrip("/")


async def get_allowed_domains_for_market(*, market: str) -> List[str]:
    # Compatibility shim: external seed domain allowlist is intentionally disabled.
    _ = market
    return []


async def _build_external_seed_product(
    *,
    req: Request,
    seed_row: Dict[str, Any],
    allowed_domains: Optional[List[str]] = None,
    metrics_out: Optional[Dict[str, Any]] = None,
    request_market: Optional[str] = None,
    for_search: bool = False,
) -> Optional[Dict[str, Any]]:
    """`request_market` is the BUYER-side market the request named, raw (before any default) —
    the only thing that may stamp the token's `market_observed`. The seed row's own `market` is
    serving state and is never read as the buyer's. `for_search`: only a search product may carry
    LISTED_OPTIONS_KEY or LIVE_LOOKUP_KEY; the product detail route does not."""
    seed_id = str(seed_row.get("id") or "").strip()
    if not seed_id:
        _increment_external_seed_metric_reason(metrics_out, "missing_seed_id")
        return None

    market = str(seed_row.get("market") or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
    tool = str(seed_row.get("tool") or "*").strip() or "*"
    seed_data = _ensure_json_obj(seed_row.get("seed_data"))
    _raw_snapshot = seed_data.get("snapshot")
    snapshot = _ensure_json_obj(_raw_snapshot)
    if isinstance(_raw_snapshot, str):
        # A snapshot stored as JSON TEXT can hold an escaped lone surrogate (a split emoji), and parsing
        # yields a raw one. Every field copied from it below -- the URLs and the id included, which go
        # into the UTF-8 redirect token before any response boundary -- must be encodable, or the token
        # raises and the product is silently dropped.
        snapshot = replace_lone_surrogates(snapshot)
    canonical_url = (
        str(seed_row.get("canonical_url") or "").strip()
        or str(snapshot.get("canonical_url") or "").strip()
        or str(snapshot.get("destination_url") or "").strip()
        or str(seed_data.get("canonical_url") or "").strip()
        or str(seed_data.get("destination_url") or "").strip()
        or None
    )
    destination_url = str(seed_row.get("destination_url") or "").strip()
    if not destination_url:
        destination_url = (
            str(snapshot.get("destination_url") or "").strip()
            or str(snapshot.get("canonical_url") or "").strip()
            or str(seed_data.get("destination_url") or "").strip()
            or str(seed_data.get("canonical_url") or "").strip()
        )
    destination_url = (
        destination_url
        if destination_url.startswith("http://") or destination_url.startswith("https://")
        else ""
    )
    if not destination_url and canonical_url and (
        canonical_url.startswith("http://") or canonical_url.startswith("https://")
    ):
        destination_url = canonical_url
    if not destination_url:
        _increment_external_seed_metric_reason(metrics_out, "missing_destination_url")
        return None
    title = seed_data.get("title") or snapshot.get("title") or seed_row.get("title") or None
    brand = (
        str(
            seed_data.get("brand")
            or snapshot.get("brand")
            or seed_data.get("vendor")
            or snapshot.get("vendor")
            or seed_data.get("manufacturer")
            or snapshot.get("manufacturer")
            or ""
        ).strip()
        or None
    )
    vendor = (
        str(
            seed_data.get("vendor")
            or snapshot.get("vendor")
            or seed_data.get("brand")
            or snapshot.get("brand")
            or seed_data.get("manufacturer")
            or snapshot.get("manufacturer")
            or seed_row.get("domain")
            or ""
        ).strip()
        or None
    )
    product_type = (
        str(
            seed_data.get("product_type")
            or snapshot.get("product_type")
            or seed_data.get("category")
            or snapshot.get("category")
            or seed_data.get("type")
            or snapshot.get("type")
            or "external"
        ).strip()
        or "external"
    )
    category = (
        str(
            seed_data.get("category")
            or snapshot.get("category")
            or seed_data.get("product_type")
            or snapshot.get("product_type")
            or seed_data.get("type")
            or snapshot.get("type")
            or ""
        ).strip()
        or None
    )
    seed_tags = seed_data.get("tags")
    if isinstance(seed_tags, list):
        tags = [str(item or "").strip() for item in seed_tags if str(item or "").strip()]
    else:
        tags = []
    image_urls = _seed_image_urls(seed_data)
    image_url = (
        seed_data.get("image_url")
        or snapshot.get("image_url")
        or seed_row.get("image_url")
        or (image_urls[0] if image_urls else None)
    )

    external_product_id = (
        str(seed_row.get("external_product_id") or "").strip()
        or str(seed_data.get("external_product_id") or "").strip()
        or str(snapshot.get("external_product_id") or "").strip()
        or _stable_external_product_id(canonical_url or destination_url or seed_id)
    )
    if not external_product_id:
        _increment_external_seed_metric_reason(metrics_out, "missing_external_product_id")
        return None

    blocked, gate_status = await should_block_external_referral_runtime(
        seed_row,
        matched_via="agent_api",
        allowed_domains=allowed_domains,
    )
    if blocked:
        _increment_external_seed_metric_reason(metrics_out, "blocked_referral_runtime")
        return None
    live_verification_reasons = external_referral_live_verification_reasons(gate_status)
    requires_live_verification = bool(live_verification_reasons)

    disclosure_text = (
        seed_row.get("disclosure_text")
        or seed_data.get("disclosure_text")
        or DEFAULT_DISCLOSURE_TEXT
    )
    utm_template = seed_row.get("utm_template") or seed_data.get("utm_template") or DEFAULT_UTM_TEMPLATE

    dest_with_utm = apply_utm(destination_url, utm_template, {"market": market, "tool": tool})
    if allowed_domains is None:
        allowed_domains = await get_allowed_domains_for_market(market=market)
    if not is_destination_domain_allowed(
        destination_url=dest_with_utm,
        allowed_domains=allowed_domains,
    ):
        _increment_external_seed_metric_reason(metrics_out, "destination_domain_not_allowed")
        return None

    # A-F1.1 (funnel plan): stable click identity + referral carriers. This
    # ctx previously carried only source/seed ids — the /r click minted a
    # throwaway id with NULL merchant (record_surface_event) and the dest
    # lacked utm_content (the WC order-side join key), so clicks from this
    # surface could NEVER bind to a conversion. Mirrors the gateway's
    # canonical mint (_make_external_redirect_url + the seed identity
    # threading of _external_seed_redirect_identity). Referral param appended
    # AFTER the allowlist pass — same ordering as the gateway.
    from services.commerce_attribution_service import (
        PVT_CLICK_ID,
        PVT_SURFACE,
        new_click_id,
        normalize_surface,
    )
    from services.outbound_links_service import REFERRAL_CLICK_PARAM, append_referral_click_param
    from services.seller_identity import anchor_merchant_from_product_key

    stable_click_id = new_click_id()
    dest_with_utm = append_referral_click_param(dest_with_utm, stable_click_id)

    # ADR-009 no-fallback: thread the STORED seller-of-record + anchor
    # merchant only when present — never invent identity at mint time.
    # attached_product_key is stored double-colon (prod::merchant::platform::id,
    # IDENTITY_REFERENCE §2) — use the canonical extractor, not an inline pipe
    # parse (Trap T1): the pipe form is never persisted, so a raw split dropped
    # the anchor for every real seed, leaving surface_click_events.merchant_id
    # NULL — the very gap this fix closes.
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
    _redirect_ctx.update(_seller_exclusion.seed_token_ctx({**seed_row, "seed_data": seed_data}))  # ADR-033 P4

    token = make_redirect_token(
        {
            "market": market,
            "tool": tool,
            # OBSERVED ONLY FROM THE REQUEST, NEVER FROM THE SEED ROW. The row's market is the
            # market it is LISTED in, and for a request that named no market the seed search
            # filters on DEFAULT_EXTERNAL_SEED_MARKET ("US") — so the row's "US" was the default
            # itself, laundered through a WHERE clause, and stamping it forwarded a defaulted
            # US to the gateway's purchasability gate via the warm-handoff lane. The search
            # lane passes the request's raw market; the by-id lanes have none. The row's raw
            # market is passed only as `listing_market`, which can turn the flag OFF (a row with
            # no market serves the US fallback) and never ON. See the MARKET PROVENANCE note in
            # `services/outbound_links_service`.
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
    # The seed's own claim (services/external_seed_stock). Not computed on the
    # live-verification path, which withholds stock and serves no variants.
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
                "id": f"{external_product_id}:{variant_id}",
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
        # Preserve recall without promoting stale or contradictory commerce
        # facts. The merchant checkout/live quote path owns verification.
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
        "title": title or canonical_url or destination_url,
        "description": str(seed_data.get("description") or "") or "",
        **({"brand": brand} if brand else {}),
        **({"vendor": vendor} if vendor else {}),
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
        "product_type": product_type,
        **({"category": category} if category else {}),
        **({"tags": tags} if tags else {}),
        "source": "external_seed",
        **({"external_domain": str(seed_row.get("domain") or "").strip()} if str(seed_row.get("domain") or "").strip() else {}),
        **({"canonical_url": canonical_url} if canonical_url else {}),
        # ATTRIBUTED, not raw. `dest_with_utm` is exactly what the `/r` token above signs —
        # UTM plus the referral click param — so an agent that drives checkout from this URL
        # instead of following the redirect carries the SAME click id the redirect would have
        # stamped. Until now the click id lived only inside the token and the card published
        # the bare seed URL, so that lane generated revenue we could not see. `canonical_url`
        # above stays raw for anyone who needs the plain product page.
        "destination_url": dest_with_utm,
        "external_url": dest_with_utm,
        "tracking": {
            "click_id": stable_click_id,
            "param": REFERRAL_CLICK_PARAM,
            "join_mode": "referral_only",
        },
        "external_seed_id": seed_id,
        "external_redirect_url": external_redirect_url,
        "disclosure_text": str(disclosure_text or DEFAULT_DISCLOSURE_TEXT),
        **({"seed_data": public_seed_data(seed_data)} if not requires_live_verification else {}),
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
        source = seed_data if isinstance(seed_data.get("variants"), list) else seed_data.get("snapshot")
        if isinstance(source, dict):
            project_variant_observation(product, source, source.get("variants"))
        # Beside the variants, never on them: their `options` drive the product page picker.
        listed = listed_options_for_search(seed_data, [v["variant_id"] for v in variants]) if for_search else None
        if listed:
            product[LISTED_OPTIONS_KEY] = listed
    if for_search and live_lookup_enabled():
        lookup = live_lookup_for_search(seed_variants, currency=price_currency, reasons=live_verification_reasons)
        if lookup:
            product[LIVE_LOOKUP_KEY] = lookup
    return product


async def _load_external_seed_products_for_search(
    *,
    req: Request,
    budget: Optional[discovery_budget.SeedBudget] = None,
    query: Optional[str],
    market: Optional[str] = None,
    query_semantic_class: Optional[str] = None,
    limit: int,
    page_offset: int = 0,
    build_budget_ms: Optional[int] = None,
    build_concurrency: Optional[int] = None,
    include_seed_data_text_match: bool = False,
    enable_broad_fallback: bool = False,
    expansion_terms: Optional[List[str]] = None,
    brand_terms: Optional[List[str]] = None,
    brand_required_terms: Optional[List[str]] = None,
    brand_prefer_terms: Optional[List[str]] = None,
    brand_query_detected: bool = False,
    metrics_out: Optional[Dict[str, Any]] = None,
    request_market: Optional[str] = None,
    title_page_end: int = 0,
    serving_market: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Load employee-managed external products (unattached external seeds) and surface as first-class products.

    `market` selects the seed partition (and is defaulted to DEFAULT_EXTERNAL_SEED_MARKET for
    serving); `request_market` is the RAW market the buyer's request named, if any, and is the
    only thing the minted `/r` token may stamp as observed. `serving_market` is the market the
    BUYER is served in: it decides the currency every seed row must be priced in
    (fetch_external_seed_rows), while the partition read stays `market`. Absent, every fetch
    behaves exactly as before (the partition's own currency).
    """
    metrics = metrics_out if isinstance(metrics_out, dict) else ({} if budget is not None else None)
    if metrics is not None:
        metrics.setdefault("executed", True)
        metrics.setdefault("skip_reason", None)
        metrics.setdefault("query_ms", 0)
        # A title miss may need two builds within this load.
        metrics["build_ms"] = 0
        metrics.setdefault("query_timeout", False)
        metrics.setdefault("rows_fetched", 0)
        metrics.setdefault("rows_built", 0)
        metrics.setdefault("budget_exhausted", False)
        metrics.setdefault("external_fill_gate_reason", None)
        metrics.setdefault("broad_scope_fallback_used", False)
        metrics.setdefault("broad_scope_rows_fetched", 0)
        metrics.setdefault("brand_strict_rows", 0)
        metrics.setdefault("brand_relevant_rows", 0)
        metrics.setdefault("broad_fallback_used", False)
        metrics.setdefault("broad_scope_rows", 0)
        metrics.setdefault("stage_a_rows", 0)
        metrics.setdefault("stage_b_attempted", False)
        metrics.setdefault("stage_b_rows", 0)
        metrics.setdefault("stage_b_timeout", False)
        metrics.setdefault("build_drop_reasons", {})
        metrics.setdefault("build_exception_reasons", {})
        metrics.setdefault("build_null_reasons", {})
        metrics.setdefault("candidate_rows", 0)
        metrics.setdefault("build_tasks_started", 0)
        metrics.setdefault("build_deadline_skips", 0)

    normalized_brand_required_terms = _normalize_external_seed_terms_for_cache(
        brand_required_terms if brand_required_terms is not None else brand_terms
    )
    normalized_brand_prefer_terms = _normalize_external_seed_terms_for_cache(
        brand_prefer_terms if brand_prefer_terms is not None else brand_terms
    )
    normalized_semantic_class = (
        str(query_semantic_class or "default").strip().lower() or "default"
    )
    normalized_market = str(market or DEFAULT_EXTERNAL_SEED_MARKET).strip().upper() or DEFAULT_EXTERNAL_SEED_MARKET
    normalized_expansion_terms = _normalize_external_seed_terms_for_cache(
        expansion_terms
        if expansion_terms is not None
        else _build_external_seed_expansion_terms(
            query=query,
            query_semantic_class=normalized_semantic_class,
            brand_terms=normalized_brand_prefer_terms,
        )
    )
    strict_scope = "brand_strict" if brand_query_detected else "default"
    # Off by default. On, every read below sorts by how many of the shopper's own words a row names
    # before it sorts by recency, so the row limit cuts the weakest matches and not the oldest.
    word_rank = {"rank_query": query} if _external_seed_word_rank_enabled() and query else {}
    # Off by default. On, no read unpacks seed_data for each row a common word brings in, the titles are read first,
    # and all reads of one search share one time limit. So a search for something we do not hold ends in "nothing",
    # and not in a timeout.
    light = _external_seed_light_read_enabled() and bool(str(query or "").strip())
    # A recognised brand ranks on seed_data, which the lean read does not load, so it keeps the usual order of reads.
    # Not when light: there the lean page is what a brand search has been getting, once the main read had timed out.
    lean_first = light and not title_page_end or (
        bool(word_rank) and bool(str(query).strip()) and not brand_query_detected and not title_page_end
    )
    # Keep the indexed read local to sparse, non-brand ranked pages.
    # Requires migration 057, including the search_text backfill and trigger.
    indexed_metadata = bool(
        word_rank and not light and not brand_query_detected
        and _env_bool("AGENT_EXTERNAL_SEED_INDEXED_METADATA_ENABLED", False)
    )
    strict_only_unattached = False
    strict_use_required_terms_filter = False
    stage_a_timeout_seconds = max(
        0.05,
        min(
            float(AGENT_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS or 1.6),
            float(AGENT_EXTERNAL_SEED_STAGE_A_QUERY_TIMEOUT_SECONDS or 0.9),
        ),
    )
    stage_b_timeout_seconds = max(
        stage_a_timeout_seconds,
        float(AGENT_EXTERNAL_SEED_STAGE_B_QUERY_TIMEOUT_SECONDS or 1.4),
    )
    # This deadline starts at the common agent-search entry. A second
    # title pass, expansion or broadening must not reset it. Stop at the
    # first timeout, including a timeout with useful primary rows.
    incomplete = False
    total_query_ms = 0
    light_deadline = time.perf_counter() + stage_b_timeout_seconds
    reads: List[Dict[str, Any]] = []
    if metrics is not None:
        metrics["reads"] = reads
    read_window = SeedReadWindow() if budget is not None else None
    if budget is not None and metrics is not None:
        metrics["timing_ms"] = {k: 0 for k in (
            "setup", "title_sql", "page_sql", "count_sql", "title_match", "expansion", "broadening",
        )}

    async def _fetch(*, stage: Optional[str] = None, **args: Any) -> Dict[str, Any]:
        if light:
            args["light"] = True
        result = await _bounded_fetch(stage=stage, **args)
        reads.append({
            "read": stage or ("titles" if args.get("fast_multiterm") else "main"),
            "ms": int(result.get("query_ms") or 0), "rows": len(result.get("rows") or []),
            "timeout": bool(result.get("query_timeout")),
        })
        return result

    async def _bounded_fetch(*, stage: Optional[str] = None, **args: Any) -> Dict[str, Any]:
        nonlocal incomplete, total_query_ms
        if budget is None:
            if light:
                left = light_deadline - time.perf_counter()
                if left < 0.05:
                    return {"rows": [], "total_count": 0, "query_ms": 0, "query_timeout": True, "table_missing": False}
                args["query_timeout_seconds"] = min(float(args["query_timeout_seconds"]), left)
            return await fetch_external_seed_rows(**args)
        if not budget.remaining_ms():
            result = {"rows": [], "deadline_exhausted": True, "query_timeout": True, "timeout_phase": "deadline"}
        else:
            args.update(deadline=budget.deadline, include_total_count=False, read_window=read_window)
            try:
                result = await fetch_external_seed_rows(**args)
            except HTTPException:
                raise
            except TimeoutError:
                # A transport timeout is also terminal. The query helper
                # supplies a narrower phase for known statement timeouts.
                result = {"rows": [], "query_timeout": True, "timeout_phase": "deadline", "deadline_exhausted": True}
            except Exception as exc:
                # Only a known connection or infrastructure failure may degrade
                # a protected read. Never swallow a broken query or code bug.
                state = getattr(exc, "sqlstate", None)
                if not (isinstance(exc, OSError) or is_asyncpg_busy_error(exc)
                        or (isinstance(state, str) and (state.startswith("08") or state in {"53300", "57P03"}))):
                    raise
                # A setup failure on optional expansion must not discard
                # checked primary rows or trigger a fresh database fallback.
                result = {"rows": [], "source_unavailable": True}
        if (not isinstance(result, dict) or not isinstance(result.get("rows"), list)
                or any(not isinstance(row, dict) or not str(row.get("id") or "").strip() for row in result["rows"])):
            # A malformed provider page cannot prove a miss or authorize a retry.
            result = {"rows": [], "source_unavailable": True}
        elapsed = max(0, int(result.get("query_ms") or 0))
        total_query_ms += elapsed
        if metrics is not None:
            spans = metrics["timing_ms"]
            if stage:
                spans[stage] += elapsed
            for name in ("setup", "title_sql", "page_sql", "count_sql", "title_match"):
                spans[name] += max(0, int((result.get("timing_ms") or {}).get(name) or 0))
            phase = result.get("timeout_phase")
            if phase in ("pool", "setup", "title_sql", "page_sql", "count_sql", "title_match", "deadline"):
                metrics["timeout_phase"] = phase
        incomplete = bool(
            result.get("pool_exhausted") or result.get("query_timeout") or result.get("table_missing")
            or result.get("title_probe_timeout") or result.get("deadline_exhausted")
            or result.get("source_unavailable")
        )
        if metrics is not None:
            if result.get("source_unavailable") or result.get("table_missing"):
                metrics["source_unavailable"] = True
            for name in ("pool_exhausted", "deadline_exhausted"):
                if result.get(name):
                    metrics[name] = True
            metrics["pool_wait_ms"] = int(metrics.get("pool_wait_ms") or 0) + int(result.get("pool_wait_ms") or 0)
        return result

    stage_a_args = dict(
        database=database,
        market=normalized_market,
        serving_market=serving_market,
        query=query,
        limit=limit,
        offset=max(0, int(page_offset or 0)),
        # Stage-A is intentionally fast and avoids full seed_data text scan.
        include_seed_data_text_match=False,
        only_unattached=strict_only_unattached,
        query_timeout_seconds=stage_a_timeout_seconds,
        # Unprotected ordinary recall still issues the original count.
        include_total_count=not title_page_end and not light,
        required_terms=None,
        prefer_terms=normalized_brand_prefer_terms if brand_query_detected else None,
        scope=strict_scope,
        use_required_terms_filter=strict_use_required_terms_filter,
        **word_rank,
    )

    if title_page_end and brand_query_detected and _env_bool("AGENT_EXTERNAL_SEED_BRAND_TITLE_ENABLED", False):
        stage_a_args["title_brand_terms"] = normalized_brand_prefer_terms

    async def _ranked_page(args: Dict[str, Any]) -> Dict[str, Any]:
        """The main read's page, from the inline columns alone when they can fill it.

        Newest first, the main read can stop as soon as it has a page. Ranked, it must check every match, and that
        unpacks seed_data. But the rank counts the inline columns only, so a row found only through seed_data sorts
        after every row the lean read finds. When the lean page is full and its last row names a query word, it IS
        the main read's page, at any offset. Otherwise the main read runs in whatever is left of the same time limit.
        """
        lean = await _fetch(**{**args, "include_total_count": False}, fast_multiterm=True, lean_where_min_tokens=1)
        lean_rows = lean.get("rows") or []
        full = len(lean_rows) >= limit and (not word_rank or bool(dict(lean_rows[-1]).get("query_words_hit")))
        if full or incomplete or lean.get("query_timeout") or lean.get("table_missing"):
            return lean
        lean_ms = int(lean.get("query_ms") or 0)
        left = max(0.05, float(args["query_timeout_seconds"]) - lean_ms / 1000)
        remaining = {**args, "query_timeout_seconds": left}
        if indexed_metadata:
            # The loader consumes only the page. The light predicate uses
            # search_text as a prefilter and verifies the same recall fields.
            remaining.update(light=True, include_total_count=False)
        main = await _fetch(**remaining)
        if light:
            main_rows = main.get("rows") or []
            if main.get("query_timeout"):
                # What the titles gave, and said to be cut short.
                main = {**main, "rows": lean_rows}
            elif len(main_rows) >= limit and not word_rank:
                # Newest first, a full page of loose matches may have cut a product that has the word in its name.
                named = {row.get("id") for row in lean_rows}
                main = {**main, "rows": [*lean_rows, *(r for r in main_rows if r.get("id") not in named)][:limit]}
            return {**main, "query_ms": lean_ms + int(main.get("query_ms") or 0)}
        # A short page of direct matches beats the empty page of a timeout.
        kept = lean if main.get("query_timeout") and not main.get("rows") and lean_rows else main
        return {**kept, "query_ms": lean_ms + int(main.get("query_ms") or 0)}

    if lean_first:
        stage_a_result = await _ranked_page(stage_a_args)
    else:
        if indexed_metadata and title_page_end:
            # A probe miss must use the same indexed metadata predicate.
            stage_a_args["light"] = True
        stage_a_result = await _fetch(**stage_a_args, title_page_end=title_page_end)
    if (title_page_end or budget) and stage_a_result.get("pool_exhausted"):
        # Neither semantic expansion nor background work can repair an
        # exhausted pool. Return before any of those paths reacquires it.
        if metrics is not None:
            metrics.update(
                pool_exhausted=True, query_timeout=True, query_ms=int(stage_a_result.get("query_ms") or 0),
                skip_reason="query_timeout", external_fill_gate_reason="external_seed_query_timeout",
                stage_a_lean_rescue_attempted=False,
            )
        return []
    if budget is not None:
        build_concurrency = min(
            int(build_concurrency or AGENT_EXTERNAL_SEED_BUILD_CONCURRENCY), budget.builders_per_load,
        )
    build_args = dict(
        req=req, limit=limit, build_concurrency=build_concurrency, request_market=request_market,
        metrics=metrics, build_budget_ms=build_budget_ms,
        **({"load_deadline": budget.deadline} if budget else {}),
    )
    # Verify the displayed product after the normal runtime gates before
    # skipping expansion. A blocked or ineligible title is still a miss.
    title_products = []
    rejected_ids = set()

    def usable_rows(result: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = result.get("rows") or []
        return [r for r in rows if r.get("id") not in rejected_ids] if rejected_ids else rows

    if stage_a_result.get("title_matched"):
        started = time.perf_counter()
        title_candidates = dedupe_external_seed_rows(stage_a_result.get("rows") or [], limit=limit)
        built = await _build_external_seed_search_candidates(
            candidate_rows=title_candidates, preserve_order=True, **build_args
        )
        eligible = [
            product for product in built
            if _passes_retrieval_profile_filter(product, normalized_semantic_class)
            and (not brand_query_detected or _is_brand_relevant_product(product, normalized_brand_prefer_terms))
        ]
        title_products = [p for p in eligible if matches_displayed_seed_title(p, query or "")]
        # A full SQL probe may hide additional matches. Only finish on a
        # capped prefix when the displayed cards prove there is another page.
        if metrics is not None and metrics.get("budget_exhausted"):
            metrics["title_build_exhausted"] = True
        if (budget is not None and metrics is not None
                and (metrics.get("build_unavailable") or metrics.get("budget_exhausted")
                     or metrics.get("build_deadline_skips") or metrics.get("build_exception_reasons"))):
            # Only a genuine miss can broaden the query. A failed runtime
            # check must not launch another SQL page, even with time left.
            if stage_a_result.get("title_capped") and len(title_products) <= title_page_end:
                # A malformed row cannot be considered surplus here. We
                # cannot infer the end of a capped prefix from this page.
                metrics["title_build_exhausted"] = True
            metrics.update(query_ms=total_query_ms, rows_fetched=len(stage_a_result["rows"]),
                           rows_built=len(title_products), stage_a_rows=len(stage_a_result["rows"]),
                           candidate_rows=len(title_candidates))
            return title_products
        if (stage_a_result.get("title_capped") or (metrics and metrics.get("budget_exhausted"))) and len(title_products) <= title_page_end:
            title_products = []
        if not title_products:
            # Lost variant evidence still permits ordinary product discovery.
            # Rows blocked outright must not suppress legitimate fallback.
            if not eligible:
                rejected_ids = {r["id"] for r in title_candidates if r.get("id") is not None}
            build_allowance = int(build_budget_ms if build_budget_ms is not None else FIND_PRODUCTS_MULTI_SEED_BUDGET_MS)
            if build_allowance > 0:
                remaining = build_allowance - int((time.perf_counter() - started) * 1000)
                if remaining <= 0 or (metrics and metrics.get("budget_exhausted")):
                    if metrics is not None:
                        if budget is not None:
                            metrics.setdefault("timeout_phase", "build")
                        metrics.update(
                            budget_exhausted=True, skip_reason="build_budget_exhausted",
                            external_fill_gate_reason="external_seed_budget_exhausted",
                            query_ms=int(stage_a_result.get("query_ms") or 0),
                            rows_fetched=len(stage_a_result["rows"]), rows_built=0,
                            stage_a_rows=len(stage_a_result["rows"]), candidate_rows=len(title_candidates),
                        )
                    return []
                build_args["build_budget_ms"] = remaining
            if incomplete:
                if metrics is not None:
                    metrics.update(query_timeout=True, query_ms=total_query_ms)
                return []
            if metrics is not None:
                metrics["external_fill_gate_reason"] = None
            elapsed_ms = int(stage_a_result.get("query_ms") or 0)
            stage_a_args["query_timeout_seconds"] = max(0.05, stage_a_timeout_seconds - elapsed_ms / 1000)
            stage_a_result = await _fetch(**stage_a_args)
            stage_a_result["query_ms"] = elapsed_ms + int(stage_a_result.get("query_ms") or 0)
    stage_a_rows = usable_rows(stage_a_result)
    stage_a_timeout = bool(stage_a_result.get("query_timeout") or False)
    if title_page_end and metrics is not None and (stage_a_timeout or stage_a_result.get("title_probe_timeout")):
        # Preserve the timeout for cache admission even if a rescue succeeds.
        metrics["title_query_exhausted"] = True
    # Lean timeout rescue: stage-A's WHERE arms include the seed_data->derived
    # ->recall JSON paths, and GIN trgm is lossy — every flagged candidate is
    # heap-rechecked, detoasting the whole TOASTed seed_data blob. Dense
    # verticals (beauty) fill the LIMIT early and finish; SPARSE verticals
    # (electronics: "bone conduction headphones", prod-measured 4.7s vs the
    # 0.9s stage-A budget) can't terminate early, time out, and serve nothing —
    # the "external-seed recall lane dead for non-beauty verticals" bug. When
    # stage A times out with zero rows, retry once with the lean inline-column
    # WHERE (title/url/domain only, ~0.5s prod-measured, no COUNT twin). The
    # rescue only runs where today's answer is "nothing", so it cannot regress
    # a query that currently serves; recall-JSON-only matches still arrive via
    # stage B when it completes.
    stage_a_lean_rescue_attempted = False
    stage_a_lean_rescue_rows = 0
    if (
        stage_a_timeout
        and not incomplete
        and not stage_a_rows
        and not lean_first  # the lean read has already run
        and str(query or "").strip()
        and _external_seed_stage_a_lean_timeout_rescue_enabled()
    ):
        stage_a_lean_rescue_attempted = True
        lean_rescue_result = await _fetch(
            database=database,
            market=normalized_market,
            serving_market=serving_market,
            query=query,
            limit=limit,
            offset=max(0, int(page_offset or 0)),
            include_seed_data_text_match=False,
            only_unattached=strict_only_unattached,
            query_timeout_seconds=stage_a_timeout_seconds,
            required_terms=None,
            prefer_terms=normalized_brand_prefer_terms if brand_query_detected else None,
            scope=strict_scope,
            use_required_terms_filter=strict_use_required_terms_filter,
            include_total_count=False,
            fast_multiterm=True,
            lean_where_min_tokens=1,
            **word_rank,
        )
        lean_rescue_rows = usable_rows(lean_rescue_result)
        stage_a_lean_rescue_rows = len(lean_rescue_rows)
        if title_page_end:
            stage_a_result["query_ms"] = int(stage_a_result.get("query_ms") or 0) + int(lean_rescue_result.get("query_ms") or 0)
            lean_rescue_result = dict(lean_rescue_result, query_ms=stage_a_result["query_ms"])
        if lean_rescue_rows:
            stage_a_result = lean_rescue_result
            stage_a_rows = lean_rescue_rows
            stage_a_timeout = bool(lean_rescue_result.get("query_timeout") or False)
    rows = list(stage_a_rows)
    stage_b_attempted = False
    stage_b_timeout = False
    stage_b_rows: List[Dict[str, Any]] = []
    stage_b_result: Optional[Dict[str, Any]] = None
    stage_b_min_rows = _resolve_external_seed_stage_b_min_rows(
        limit=limit,
        query_semantic_class=normalized_semantic_class,
    )
    title_matched = bool(title_products)
    should_attempt_stage_b = (
        not incomplete
        and not title_matched
        and bool(str(query or "").strip())
        and not brand_query_detected
        and not _skip_ordinary_seed_expansion()
        and (
            stage_a_timeout
            or len(stage_a_rows) < stage_b_min_rows
            or (normalized_semantic_class == "fragrance" and len(stage_a_rows) < max(4, int(limit or 0)))
        )
    )
    if should_attempt_stage_b:
        stage_b_terms = _normalize_external_seed_terms(
            [str(query or "").strip(), *normalized_expansion_terms],
            max_terms=14,
        )
        stage_b_query = " ".join(stage_b_terms).strip() or str(query or "").strip()
        if light and not include_seed_data_text_match and not page_offset:
            # Most expansions only add the query's own words, or two of them written together: the same rows once more.
            words = seed_search_terms(query or "")
            should_attempt_stage_b = any(
                not any(word in term for word in words) for term in seed_search_terms(stage_b_query)
            )
    if should_attempt_stage_b:
        stage_b_attempted = True
        stage_b_limit = min(1000, max(int(limit or 20) * 4, 120))
        stage_b_prefer_terms = _normalize_external_seed_terms_for_cache(
            [*normalized_brand_prefer_terms, *normalized_expansion_terms]
        )
        stage_b_result = await _fetch(
            stage="expansion", database=database,
            market=normalized_market,
            serving_market=serving_market,
            query=stage_b_query,
            limit=stage_b_limit,
            offset=0,
            include_seed_data_text_match=include_seed_data_text_match,
            only_unattached=False,
            query_timeout_seconds=stage_b_timeout_seconds,
            required_terms=None,
            prefer_terms=stage_b_prefer_terms if stage_b_prefer_terms else None,
            scope="semantic_expansion" if normalized_semantic_class != "default" else "default",
            use_required_terms_filter=False,
            **word_rank,
        )
        if budget is not None and stage_b_result.get("skipped_equivalent"):
            stage_b_attempted = False
            if metrics is not None:
                metrics["expansion_skipped_equivalent"] = True
        stage_b_rows = usable_rows(stage_b_result)
        stage_b_timeout = bool(stage_b_result.get("query_timeout") or False)
        if stage_b_rows:
            merged_rows: List[Dict[str, Any]] = []
            seen_row_keys: set[str] = set()
            # Expansion adds related words. Ranked or light, the direct matches keep their place before the cut.
            for item in ([*rows, *stage_b_rows] if word_rank or light else [*stage_b_rows, *rows]):
                row = dict(item or {})
                seed_data = _ensure_json_obj(row.get("seed_data"))
                row_key = (
                    str(row.get("external_product_id") or "").strip()
                    or str(seed_data.get("external_product_id") or "").strip()
                    or str(row.get("canonical_url") or "").strip()
                    or str(row.get("destination_url") or "").strip()
                )
                if not row_key or row_key in seen_row_keys:
                    continue
                seen_row_keys.add(row_key)
                merged_rows.append(row)
            rows = merged_rows
    fetch_result: Dict[str, Any] = dict(stage_a_result)
    fetch_result["rows"] = rows
    fetch_result["query_timeout"] = bool(stage_a_timeout or stage_b_timeout)
    fetch_result["query_ms"] = max(
        0,
        int(stage_a_result.get("query_ms") or 0)
        + int((stage_b_result or {}).get("query_ms") or 0),
    )
    strict_rows_count = len(stage_a_rows)
    strict_brand_relevant_rows = (
        sum(
            1
            for row in stage_a_rows
            if _is_brand_relevant_product(row, normalized_brand_prefer_terms)
        )
        if brand_query_detected and normalized_brand_prefer_terms
        else len(stage_a_rows)
    )
    if metrics is not None:
        metrics["brand_strict_rows"] = strict_rows_count
        metrics["brand_relevant_rows"] = strict_brand_relevant_rows
        metrics["query_semantic_class"] = normalized_semantic_class
        metrics["stage_a_rows"] = len(stage_a_rows)
        metrics["stage_a_lean_rescue_attempted"] = bool(stage_a_lean_rescue_attempted)
        metrics["stage_a_lean_rescue_rows"] = int(stage_a_lean_rescue_rows)
        metrics["stage_b_attempted"] = bool(stage_b_attempted)
        metrics["stage_b_rows"] = len(stage_b_rows)
        metrics["stage_b_timeout"] = bool(stage_b_timeout)
    brand_underfilled_for_recall = (
        brand_query_detected
        and normalized_brand_prefer_terms
        and strict_brand_relevant_rows < max(1, min(int(limit or 20), 12))
    )
    should_use_broad_fallback = (
        not rows
        or (
            brand_query_detected
            and normalized_brand_prefer_terms
            and strict_brand_relevant_rows <= 0
        )
    )
    if SEARCH_EXTERNAL_HARD_RULE_PRUNE and brand_underfilled_for_recall:
        should_use_broad_fallback = True
    if (
        not incomplete
        and not title_matched
        and (enable_broad_fallback or brand_query_detected)
        and str(query or "").strip()
        and int(page_offset or 0) == 0
        and should_use_broad_fallback
    ):
        if metrics is not None:
            metrics["broad_fallback_used"] = True
            metrics["broad_scope_fallback_used"] = True
        broad_limit = min(1000, max(int(limit or 20) * 4, 120))
        broad_fetch_result = await _fetch(
            stage="broadening", database=database,
            market=normalized_market,
            serving_market=serving_market,
            query=query,
            limit=broad_limit,
            offset=0,
            include_seed_data_text_match=True,
            only_unattached=False,
            query_timeout_seconds=max(
                float(AGENT_EXTERNAL_SEED_QUERY_TIMEOUT_SECONDS or 1.6),
                stage_b_timeout_seconds,
            ),
            required_terms=None,
            prefer_terms=(
                _normalize_external_seed_terms_for_cache(
                    [*normalized_brand_prefer_terms, *normalized_expansion_terms]
                )
                if brand_query_detected
                else normalized_expansion_terms or None
            ),
            scope="brand_broad" if brand_query_detected else "default",
            use_required_terms_filter=strict_use_required_terms_filter,
            **word_rank,
        )
        broad_rows = usable_rows(broad_fetch_result)
        if metrics is not None:
            metrics["broad_scope_rows"] = len(broad_rows)
            metrics["broad_scope_rows_fetched"] = len(broad_rows)
        if title_page_end:
            fetch_result["query_ms"] += int(broad_fetch_result.get("query_ms") or 0)
            if metrics is not None and (fetch_result.get("query_timeout") or broad_fetch_result.get("query_timeout")):
                metrics["title_query_exhausted"] = True
            broad_fetch_result = dict(broad_fetch_result, query_ms=fetch_result["query_ms"])
        if broad_rows:
            rows = broad_rows
            fetch_result = broad_fetch_result
            if metrics is not None:
                metrics["broad_fallback_used"] = True
    if metrics is not None:
        metrics["brand_strict_rows"] = int(strict_rows_count)
        metrics["brand_relevant_rows"] = int(strict_brand_relevant_rows)
        # Light, a read that was cut off is said to be, also when a later one found something.
        cut_off = light and any(read["timeout"] for read in reads)
        metrics["query_timeout"] = bool(fetch_result.get("query_timeout") or incomplete or cut_off)
        metrics["query_ms"] = total_query_ms if budget else max(0, int(fetch_result.get("query_ms") or 0))
        metrics["rows_fetched"] = len(rows) + len(rejected_ids)
        if metrics["query_timeout"]:
            metrics["skip_reason"] = "query_timeout"
            metrics["external_fill_gate_reason"] = "external_seed_query_timeout"
        if fetch_result.get("table_missing"):
            metrics["rows_built"] = 0
            metrics["build_ms"] = 0
            metrics["budget_exhausted"] = False
            metrics["skip_reason"] = "seed_table_missing"
            metrics["external_fill_gate_reason"] = "seed_table_missing"
    if fetch_result.get("table_missing"):
        return []

    candidate_rows = dedupe_external_seed_rows(rows, limit=limit)
    if metrics is not None:
        metrics["candidate_rows"] = len(candidate_rows)
    if not candidate_rows:
        if metrics is not None:
            metrics["rows_built"] = 0
            metrics["budget_exhausted"] = False
            if not str(metrics.get("skip_reason") or "").strip():
                metrics["skip_reason"] = "no_seed_candidates"
            metrics["external_fill_gate_reason"] = _external_seed_fill_reason_from_metrics(
                metrics,
                default="no_external_seed_candidates",
            )
        return []

    if title_matched:
        if metrics is not None:
            metrics["rows_built"] = len(title_products)
        return title_products
    return await _build_external_seed_search_candidates(candidate_rows=candidate_rows, **build_args)


async def _build_external_seed_search_candidates(
    *, req: Request, candidate_rows: List[Dict[str, Any]], limit: int,
    build_budget_ms: Optional[int], build_concurrency: Optional[int],
    request_market: Optional[str], metrics: Optional[Dict[str, Any]],
    preserve_order: bool = False, load_deadline: Optional[float] = None,
) -> List[Dict[str, Any]]:
    build_started = time.perf_counter()

    concurrency = max(
        1,
        int(build_concurrency or AGENT_EXTERNAL_SEED_BUILD_CONCURRENCY),
    )
    deadline = None
    budget_ms = int(build_budget_ms) if build_budget_ms is not None else int(FIND_PRODUCTS_MULTI_SEED_BUDGET_MS)
    if budget_ms > 0:
        deadline = time.perf_counter() + (budget_ms / 1000.0)
    if load_deadline is not None:
        deadline = min(deadline, load_deadline) if deadline is not None else load_deadline
        if deadline <= time.perf_counter():
            if metrics is not None:
                metrics.update(budget_exhausted=True, deadline_exhausted=True)
                metrics.setdefault("timeout_phase", "build")
            return []
    budget_exhausted = False

    semaphore = asyncio.Semaphore(concurrency)

    # Row number -> its product, or None when the row was refused. In the order they got ready.
    finished: Dict[int, Optional[Dict[str, Any]]] = {}

    async def _build_guarded(index: int, seed_row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        async with semaphore:
            if metrics is not None:
                metrics["build_tasks_started"] = int(metrics.get("build_tasks_started") or 0) + 1
            if deadline is not None and time.perf_counter() >= deadline:
                if metrics is not None:
                    metrics["build_deadline_skips"] = int(metrics.get("build_deadline_skips") or 0) + 1
                return None
            task_metrics: Dict[str, Any] = {}
            try:
                product = await _build_external_seed_product(
                    req=req,
                    seed_row=seed_row,
                    allowed_domains=None,
                    metrics_out=task_metrics,
                    request_market=request_market,
                    for_search=True,
                )
                if metrics is not None:
                    _merge_external_seed_metric_bucket(
                        metrics,
                        "build_drop_reasons",
                        task_metrics.get("build_drop_reasons"),
                    )
                if product is None and not (task_metrics.get("build_drop_reasons") or {}):
                    _increment_external_seed_metric_bucket_reason(
                        metrics,
                        "build_null_reasons",
                        "null_without_drop_reason",
                    )
                finished[index] = product
                return product
            except Exception as exc:
                if load_deadline is not None and metrics is not None:
                    if isinstance(exc, ValueError):
                        metrics["malformed_build_rows"] = True
                    else:
                        metrics["build_unavailable"] = True
                _increment_external_seed_metric_bucket_reason(
                    metrics,
                    "build_exception_reasons",
                    type(exc).__name__ or "unknown_exception",
                )
                finished[index] = None
                return None

    tasks = [asyncio.create_task(_build_guarded(index, seed_row)) for index, seed_row in enumerate(candidate_rows)]
    products: List[Dict[str, Any]] = []
    try:
        # Title ranking breaks ties, not asynchronous runtime checks. Tasks
        # are already scheduled concurrently before waiting in input order.
        for task in (tasks if preserve_order else asyncio.as_completed(tasks)):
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
    if budget_exhausted:
        # The builds share one thread with the loop above, so nearly all of them can be ready before it collects the
        # first one. They cost no more time: keep them. A title page is cut by position, so in input order only the
        # unbroken start counts: a product after a gap would stand in the wrong place.
        ready = list(finished)
        if preserve_order:
            ready = []
            while len(ready) in finished:
                ready.append(len(ready))
        products = [product for product in map(finished.get, ready) if product]
    build_ms = int((time.perf_counter() - build_started) * 1000)
    if budget_exhausted:
        # Production keeps warnings only. Counts and times, never what was searched for.
        logger.warning(
            "external seed build ran out of time rows=%s finished=%s kept=%s build_ms=%s limit_ms=%s",
            len(tasks), len(finished), len(products[:limit]), build_ms, budget_ms,
        )
    if metrics is not None:
        metrics["rows_built"] = len(products[:limit])
        metrics["build_ms"] = int(metrics.get("build_ms") or 0) + build_ms
        metrics["budget_exhausted"] = budget_exhausted
        if load_deadline is not None and (budget_exhausted or metrics.get("build_deadline_skips")):
            metrics.setdefault("timeout_phase", "build")
            if deadline == load_deadline:
                metrics["deadline_exhausted"] = True
        if budget_exhausted and not products:
            metrics["skip_reason"] = "build_budget_exhausted"
            metrics["external_fill_gate_reason"] = "external_seed_budget_exhausted"
        elif not products and not str(metrics.get("skip_reason") or "").strip():
            metrics["external_fill_gate_reason"] = _external_seed_fill_reason_from_metrics(
                metrics,
                default="no_external_seed_candidates",
            )
    return products[:limit]


async def _load_external_seed_product_by_product_id(*, req: Request, product_id: str) -> Optional[Dict[str, Any]]:
    pid = str(product_id or "").strip()
    if not pid:
        return None

    row = None
    try:
        row = await database.fetch_one(
            f"""
            SELECT {_EXTERNAL_SEED_SERVING_SELECT_LIST}
            FROM external_product_seeds
            WHERE status = 'active'
              AND attached_product_key IS NULL
              AND (
                external_product_id = :pid
                OR id = :pid
                OR seed_data->>'external_product_id' = :pid
              )
              {_seed_quarantine_clause()}{_seed_exclusion_clause()}
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1
            """,
            {"pid": pid},
        )
    except Exception as exc:
        msg = str(exc)
        # BOTH tables: the quarantine anti-join added to this query makes
        # catalog_source_quarantine a hard dependency, so a database without
        # migration 134 raises `relation "catalog_source_quarantine" does not
        # exist` — which this classifier did not recognise, and the route 500'd
        # instead of degrading. Prod has 134, but prod runs with
        # SKIP_HEAVY_STARTUP_INIT=true and manual psql migrations, so a fresh
        # staging DB is exactly the case that hits it.
        if ("external_product_seeds" in msg or "catalog_source_quarantine" in msg) and (
            "does not exist" in msg or "UndefinedTable" in msg or "no such table" in msg.lower()
        ):
            return None
        # Backward compat: some deployments may have seed_data as TEXT.
        if "->>" in msg and ("operator does not exist" in msg or "UndefinedFunction" in msg):
            try:
                row = await database.fetch_one(
                    f"""
                    SELECT {_EXTERNAL_SEED_SERVING_SELECT_LIST}
                    FROM external_product_seeds
                    WHERE status = 'active'
                      AND attached_product_key IS NULL
                      AND (external_product_id = :pid OR id = :pid)
                      {_seed_quarantine_clause()}{_seed_exclusion_clause()}
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT 1
                    """,
                    {"pid": pid},
                )
            except Exception as exc2:
                msg2 = str(exc2)
                if "external_product_seeds" in msg2 and ("does not exist" in msg2 or "UndefinedTable" in msg2 or "relation" in msg2):
                    return None
                raise
        else:
            raise

    if not row:
        return None
    try:
        return await _build_external_seed_product(req=req, seed_row=dict(row))
    except Exception:
        return None

def _normalize_buyer_ref(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    v = str(value).strip()
    return v or None


def _order_agent_user_ref(order: Dict[str, Any]) -> Optional[str]:
    meta = (order or {}).get("metadata")
    if isinstance(meta, dict):
        raw = meta.get("agent_user_ref") or meta.get("agentUserRef")
        if raw is None:
            return None
        s = str(raw).strip()
        return s or None
    return None


def _agent_user_matches_order_ref(*, stored_ref: str, agent_user: AgentUserContext) -> bool:
    """
    Backward-compatible matching:
    - preferred: match stored `agent_user_ref` exactly
    - legacy: older systems may have stored the JWT `sub` directly (without issuer prefix)
    """
    if not stored_ref:
        return False
    if stored_ref == agent_user.agent_user_ref:
        return True
    # Only allow subject match when the stored ref does not appear issuer-prefixed.
    if ":" not in stored_ref and agent_user.subject and stored_ref == agent_user.subject:
        return True
    return False


def _enforce_agent_user_order_access(*, order: Dict[str, Any], context: AgentContext, agent_user: AgentUserContext) -> None:
    if str(order.get("agent_id") or "") != str(context.agent_id):
        raise HTTPException(status_code=403, detail="Not authorized for this order")
    stored = _order_agent_user_ref(order)
    if not stored or not _agent_user_matches_order_ref(stored_ref=stored, agent_user=agent_user):
        raise HTTPException(status_code=403, detail="Not authorized for this order")


async def resolve_buyer_ref_sources(agent_id: str, canonical_buyer_ref: str) -> List[str]:
    """
    Return buyer_refs that should be visible when requesting orders for `canonical_buyer_ref`.
    Direction is one-way: sources -> target.

    Example: guest:xxx merged into user:yyy
    - resolve_buyer_ref_sources(agent_id, "user:yyy") => ["user:yyy", "guest:xxx", ...]
    - resolve_buyer_ref_sources(agent_id, "guest:xxx") => ["guest:xxx"] (no inverse expansion)
    """
    canonical = _normalize_buyer_ref(canonical_buyer_ref)
    if not canonical:
        return []

    try:
        rows = await database.fetch_all(
            """
            SELECT source_ref
            FROM buyer_ref_aliases
            WHERE agent_id = :agent_id AND target_ref = :target_ref
            """,
            {"agent_id": agent_id, "target_ref": canonical},
        )
        sources = [str(r["source_ref"]) for r in (rows or []) if r and r.get("source_ref")]
        # stable de-dup
        out: List[str] = [canonical]
        for s in sources:
            if s and s not in out:
                out.append(s)
        return out
    except Exception:
        # Best-effort: if table isn't available yet, fall back to canonical only.
        return [canonical]


def build_in_params(prefix: str, values: List[str]) -> (str, Dict[str, Any]):
    placeholders: List[str] = []
    params: Dict[str, Any] = {}
    for idx, v in enumerate(values):
        key = f"{prefix}_{idx}"
        placeholders.append(f":{key}")
        params[key] = v
    return ", ".join(placeholders), params


def _context_can_access_merchant(context: Any, merchant_id: str) -> bool:
    """
    Defensive merchant-access check for AgentContext.

    In production we observed rare cases where an instance attribute shadows the
    `can_access_merchant` method (becoming None), causing `TypeError: 'NoneType' object is not callable`.
    This helper preserves the intended semantics while failing closed when the
    context shape is unexpected.
    """
    mid = str(merchant_id or "").strip()
    if not mid:
        return False

    # Prefer instance method when present/callable.
    fn = getattr(context, "can_access_merchant", None)
    if callable(fn):
        try:
            return bool(fn(mid))
        except Exception:
            return False

    # If an instance attribute shadowed the method, fall back to the class method.
    cls_fn = getattr(type(context), "can_access_merchant", None)
    if callable(cls_fn):
        try:
            return bool(cls_fn(context, mid))
        except Exception:
            return False

    # Final fallback: use allowed_merchants if available.
    if not hasattr(context, "allowed_merchants"):
        return False
    allowed = getattr(context, "allowed_merchants", None)
    if allowed is None:
        return True
    try:
        return mid in allowed
    except Exception:
        return False

async def verify_merchant_active(merchant_id: str) -> Dict[str, Any]:
    """Verify merchant exists and is not deleted"""
    merchant = await get_merchant_onboarding(merchant_id)
    if not merchant:
        raise HTTPException(status_code=404, detail="Merchant not found")
    
    if merchant.get("status") == "deleted":
        raise HTTPException(
            status_code=403, 
            detail="Merchant account has been deactivated"
        )
    
    return merchant

async def _refuse_excluded_merchant(merchant_id: Optional[str], *, surface: str, items: Any = None) -> None:
    """ADR-033 P4 (S6 "Exclusion, at use"): checkout creation refuses a connected merchant a person excluded,
    by its covered merchant id or its store domain (for every brand, or for an item's brand): HTTPException 409 {"error": "seller_excluded", "message": ...},
    or 503 {"error": "seller_check_unavailable", ...} when the check cannot be read and no snapshot can decide
    (fail closed). A no-op with SELLER_EXCLUSION off."""
    try:
        await _seller_exclusion.require_seller_not_excluded(
            merchant_id=merchant_id or None, surface=surface,
            brands=_seller_exclusion.connected_item_brands(merchant_id, items),
        )
    except _seller_exclusion.SellerRefused as exc:
        raise _seller_exclusion.http_exception(exc) from None


async def load_cached_product_data_for_merchant(merchant_id: str) -> List[Dict[str, Any]]:
    """
    Load cached StandardProduct dicts for a merchant across all active stores.

    Agent endpoints should be read-only and avoid realtime pulls; use cache rows from `products_cache`.
    """
    stores = await get_merchant_active_stores(merchant_id)
    if not stores:
        return []

    rows: List[Dict[str, Any]] = []
    for store in stores:
        platform = (store or {}).get("platform")
        if not platform:
            continue
        try:
            cached_rows = await get_cached_products(merchant_id, platform, include_expired=False)
            rows.extend(cached_rows or [])
        except Exception as e:
            logger.error(f"Failed to load cached products for merchant={merchant_id} platform={platform}: {e}")
            continue

    # ADR-033 P4: an excluded connected merchant's cached products are not loaded (the same list, untouched, with
    # SELLER_EXCLUSION off).
    rows = await _seller_exclusion.drop_excluded_cache_rows(
        rows, surface="load_cached_product_data_for_merchant", merchant_id=merchant_id,
    )
    products: List[Dict[str, Any]] = []
    for row in rows:
        data = (row or {}).get("product_data")
        if isinstance(data, dict):
            products.append(data)
    return products

def extract_variant_id(product: Dict[str, Any]) -> Optional[str]:
    variants = product.get("variants")
    if isinstance(variants, list) and variants:
        first = variants[0]
        if isinstance(first, dict):
            vid = first.get("variant_id") or first.get("id")
            if vid:
                return str(vid)
    meta = product.get("platform_metadata")
    if isinstance(meta, dict):
        vid = meta.get("variant_id") or meta.get("variantId")
        if vid:
            return str(vid)
    return None

def extract_sku(product: Dict[str, Any]) -> Optional[str]:
    variants = product.get("variants")
    if isinstance(variants, list) and variants and isinstance(variants[0], dict):
        sku = variants[0].get("sku")
        if sku:
            return str(sku)
    sku = product.get("sku")
    return str(sku) if sku else None

def index_variants(products: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    Build a lookup from variant_id -> { product, variant } using cached StandardProduct payloads.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for product in products:
        variants = product.get("variants")
        if not isinstance(variants, list):
            continue
        for v in variants:
            if not isinstance(v, dict):
                continue
            vid = v.get("variant_id") or v.get("id")
            if not vid:
                continue
            out[str(vid)] = {"product": product, "variant": v}
    return out

def extract_variant_price(variant: Dict[str, Any]) -> Optional[Decimal]:
    try:
        p = variant.get("price")
        if p is None:
            return None
        return Decimal(str(p))
    except Exception:
        return None


class BuyerRefMergeRequest(BaseModel):
    source_buyer_ref: str
    target_buyer_ref: str


@router.post("/buyers/merge")
async def agent_merge_buyer_refs(
    req: BuyerRefMergeRequest,
    context: AgentContext = Depends(get_agent_context),
):
    """
    Merge (alias) a source buyer_ref into a canonical target buyer_ref (agent-scoped).

    Intended usage:
    - user logs in: merge guest:{uuid} -> user:{public_id}
    - later order lookups with buyer_ref=user:{public_id} include both
    """
    source_ref = _normalize_buyer_ref(getattr(req, "source_buyer_ref", None))
    target_ref = _normalize_buyer_ref(getattr(req, "target_buyer_ref", None))
    if not source_ref or not target_ref:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "INVALID_REQUEST",
                "message": "source_buyer_ref and target_buyer_ref are required",
            },
        )
    if source_ref == target_ref:
        return {
            "status": "success",
            "source_buyer_ref": source_ref,
            "target_buyer_ref": target_ref,
        }

    # If the provided target is itself a source, collapse to its canonical target (best-effort).
    try:
        row = await database.fetch_one(
            """
            SELECT target_ref
            FROM buyer_ref_aliases
            WHERE agent_id = :agent_id AND source_ref = :source_ref
            """,
            {"agent_id": context.agent_id, "source_ref": target_ref},
        )
        row_data = _row_as_dict(row)
        if row_data.get("target_ref"):
            target_ref = str(row_data["target_ref"])
    except Exception:
        pass

    try:
        await database.execute(
            """
            INSERT INTO buyer_ref_aliases (agent_id, source_ref, target_ref, created_at, updated_at)
            VALUES (:agent_id, :source_ref, :target_ref, NOW(), NOW())
            ON CONFLICT (agent_id, source_ref)
            DO UPDATE SET target_ref = EXCLUDED.target_ref, updated_at = NOW()
            """,
            {
                "agent_id": context.agent_id,
                "source_ref": source_ref,
                "target_ref": target_ref,
            },
        )
    except Exception as e:
        logger.error(f"buyer_ref merge failed: {e}")
        raise HTTPException(
            status_code=503,
            detail={
                "error": "UPSTREAM_ERROR",
                "message": "Failed to store buyer_ref merge",
            },
        )

    return {"status": "success", "source_buyer_ref": source_ref, "target_buyer_ref": target_ref}

def variant_in_stock(variant: Dict[str, Any]) -> Optional[bool]:
    try:
        qty = variant.get("inventory_quantity")
        if qty is None:
            return None
        return int(qty) > 0
    except Exception:
        return None


def _require_valid_acp_service_token() -> str:
    """Load + validate the ACP service-to-service token (#1296). Missing → 500; a
    placeholder / weak token (e.g. an unexpanded ``$TOK``) → 500 loudly instead of
    silently authenticating. Returns the validated token."""
    from utils.service_token import validate_service_token
    token = str(os.getenv("ACP_SERVICE_TOKEN") or os.getenv("ACP_API_KEY") or "").strip()
    if not token:
        raise HTTPException(status_code=500, detail="Missing ACP_SERVICE_TOKEN")
    try:
        validate_service_token(token, label="ACP_SERVICE_TOKEN")
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"ACP_SERVICE_TOKEN misconfigured: {e}")
    return token


@router.post("/checkout/acp-session")
async def agent_create_acp_checkout_session(
    payload: Dict[str, Any],
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
    x_buyer_ref: Optional[str] = Header(None, alias="X-Buyer-Ref"),
):
    """
    Create an ACP-hosted checkout session for a merchant.

    This keeps users on a Pivota-controlled checkout surface (ACP) instead of redirecting to merchant storefront URLs.
    """
    merchant_id = str(payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise HTTPException(status_code=400, detail="merchant_id is required")
    if not context.can_access_merchant(merchant_id):
        raise HTTPException(status_code=403, detail="Not authorized for this merchant")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="items[] is required")
    # ADR-033 P4: as the order create.
    await _refuse_excluded_merchant(merchant_id, surface="agent_acp_session", items=items)

    # Determine platform for ACP routing.
    stores = await get_merchant_active_stores(merchant_id)
    platform = None
    if stores and isinstance(stores, list):
        platform = (stores[0] or {}).get("platform")
    platform = str(platform or "shopify").strip().lower()
    if platform not in {"shopify", "wix"}:
        # ACP currently supports shopify/wix; use shopify as proxy fallback.
        platform = "shopify"

    _require_valid_acp_service_token()  # #1296: missing/placeholder → loud 500

    # Normalize items into ACP schema: {id, quantity}. The in-process session
    # layer treats a bare `id` as a product_id (the old service quoted by bare
    # id too, just with fake prices).
    acp_items = []
    for it in items:
        if not isinstance(it, dict):
            continue
        pid = str(it.get("id") or "").strip()
        if not pid:
            continue
        try:
            qty = int(it.get("quantity", 1) or 1)
        except Exception:
            qty = 1
        acp_items.append({"id": pid, "quantity": qty})

    if not acp_items:
        raise HTTPException(status_code=400, detail="items[] must include id")

    request_id = str(uuid.uuid4())
    return_url = payload.get("return_url") or payload.get("returnUrl") or None
    buyer_ref = _normalize_buyer_ref(x_buyer_ref or payload.get("buyer_ref") or payload.get("buyerRef"))

    # In-process session creation (the external pivota-acp service is retired —
    # no HTTP hop remains on this path).
    from services.acp_checkout_session_service import (
        AcpCheckoutSessionError,
        create_session as create_acp_checkout_session_inprocess,
    )

    try:
        session = await create_acp_checkout_session_inprocess(
            merchant_id=merchant_id,
            platform=platform,
            items=acp_items,
            metadata={
                "request_id": request_id,
                "source": "look_replicator",
                "agent_id": getattr(context, "agent_id", None),
                **({"agent_user_ref": agent_user.agent_user_ref} if agent_user else {}),
                **({"buyer_ref": buyer_ref} if buyer_ref else {}),
                **({"return_url": return_url} if return_url else {}),
            },
            agent_id=getattr(context, "agent_id", None),
        )
    except AcpCheckoutSessionError as exc:
        if exc.code == "acp_items_required":
            raise HTTPException(status_code=400, detail="items[] must include id")
        raise HTTPException(status_code=503, detail={"error": "ACP_UNAVAILABLE", "message": exc.message})

    return {"checkout_url": session.checkout_url, "session_id": session.session_id}

# ============================================================================
# PCS / Shopify Webhook Debug (metadata-only)
# ============================================================================

@router.get("/debug/shopify/webhooks/events")
async def agent_get_shopify_webhook_events(
    merchant_id: str,
    limit: int = Query(default=20, ge=1, le=200),
    context: AgentContext = Depends(get_agent_context),
):
    """
    Metadata-only view of ingested Shopify webhook events for a merchant.

    Why this exists:
    - Production debugging often has no easy way to obtain a Bearer login token.
    - Agent API keys already have merchant scoping via AgentContext.

    Security:
    - Requires X-API-Key (AgentContext).
    - Enforces merchant access via context.can_access_merchant().
    - Never returns raw payload_json / PII.
    """
    if not context.can_access_merchant(merchant_id):
        raise HTTPException(status_code=403, detail="Not authorized for this merchant")

    try:
        query = """
            SELECT
                id,
                merchant_id,
                shop_domain,
                topic,
                signature_verified,
                occurred_at,
                received_at,
                payload_sha256,
                prev_chain_hash,
                chain_hash,
                idempotency_key
            FROM pcs_shopify_webhook_events
            WHERE merchant_id = :merchant_id
            ORDER BY received_at DESC, id DESC
            LIMIT :limit
        """
        rows = await database.fetch_all(query=query, values={"merchant_id": merchant_id, "limit": limit})

        events = []
        for row in rows:
            events.append(
                {
                    "id": row["id"],
                    "merchant_id": row["merchant_id"],
                    "shop_domain": row["shop_domain"],
                    "topic": row["topic"],
                    "signature_verified": row["signature_verified"],
                    "occurred_at": row["occurred_at"].isoformat() if row["occurred_at"] else None,
                    "received_at": row["received_at"].isoformat() if row["received_at"] else None,
                    "payload_sha256": row["payload_sha256"],
                    "prev_chain_hash": row["prev_chain_hash"],
                    "chain_hash": row["chain_hash"],
                    "idempotency_key": row["idempotency_key"],
                }
            )

        return {"status": "success", "merchant_id": merchant_id, "events": events}
    except Exception as e:
        message = str(e)
        if "pcs_shopify_webhook_events" in message and ("does not exist" in message or "relation" in message):
            return {
                "status": "success",
                "merchant_id": merchant_id,
                "events": [],
                "warning": "pcs_shopify_webhook_events table not found (migration not applied)",
            }
        raise


# ============================================================================
# 产品搜索和浏览
# ============================================================================

def _normalize_serving_market_param(raw: Any) -> Optional[str]:
    """ONE ISO-2 market the backend can price, upper-cased, else None (ignored). The repo's one
    ISO-2 normaliser (utils.market_code.iso2_market) plus the pricing map: a locale ('en-US'), a
    list ('US,SG'), a three-letter code ('USA') or a well-formed code nothing is priced for
    ('ZZ', 'DE') makes no claim about the buyer."""
    code = iso2_market(raw)
    return code if code and expected_currency_for_market(code) else None


def _plain_argument(value: Any, default: Any) -> Any:
    """`value`, unless it is a FastAPI parameter object (a route's `Query(...)` / `Depends(...)` default left in
    by a caller that called a route function as a plain one): then `default`, the value the route would
    have resolved for an absent parameter."""
    if isinstance(value, (fastapi_params.Param, fastapi_params.Depends)):
        return default
    return value


#: The scope of an UNSCOPED search that reaches `agent_search_products` through one of its direct callers
#: (the SDK search route, the beauty search route, the /products/resolve fallback). Those callers left
#: `external_seed_only` out, and the Query default object read as True, so since 2026-02-26 they have
#: searched external seeds only: connected merchants' products_cache rows were never read, and an agent
#: with an allowed_merchants list got seeds too. Restoring the cross-merchant scope puts those rows back,
#: and the products_cache arm of this search applies no test-merchant exclusion
#: (services/test_merchant_policy is not read on it) and no currency guard without a price bound. So:
#:   off (default, and any unknown value): today's scope -- external_seed_only=True, unchanged;
#:   shadow: today's scope, plus one count-only log line per SAMPLED unscoped call (merchants it would
#:           search, how many are test merchants); DIRECT_CALL_SHADOW_SAMPLE_RATE_ENV, default 0 = none;
#:   on: the caller's own external_seed_only (False unless asked), i.e. the cross-merchant scope.
DIRECT_CALL_CROSS_MERCHANT_ENV = "AGENT_SEARCH_DIRECT_CALL_CROSS_MERCHANT"


def direct_call_cross_merchant_mode() -> str:
    raw = str(os.getenv(DIRECT_CALL_CROSS_MERCHANT_ENV) or "").strip().lower()
    return raw if raw in {"off", "shadow", "on"} else "off"


#: Shadow's sample rate, 0..1 (default 0: shadow adds no query at all). Each sampled unscoped call costs one
#: merchant_onboarding read and the test-merchant set (cached in-process), off the request path.
DIRECT_CALL_SHADOW_SAMPLE_RATE_ENV = "AGENT_SEARCH_DIRECT_CALL_SHADOW_SAMPLE_RATE"


def _direct_call_shadow_sample_rate() -> float:
    try:
        rate = float(str(os.getenv(DIRECT_CALL_SHADOW_SAMPLE_RATE_ENV) or "0").strip())
    except ValueError:
        return 0.0
    return min(1.0, max(0.0, rate)) if rate == rate else 0.0


#: The payment context the SDK product search and the /products/resolve fallback hand the search. They never
#: passed one, so FastAPI's Query objects stood in for every field: every payment offer with a requirement
#: was rejected as a mismatch (and the object's text was echoed). A sibling of the scope flag, because it is
#: display-only (DISPLAY_ONLY_POLICY: no quote, PSP amount or discount reads it) and can go on alone:
#:   off (default, and any unknown value): today's decisions and counts (UNREAD_PAYMENT_CONTEXT, which also
#:        renders the rejected decisions' `actual` as None instead of that text -- the one unflagged change);
#:   on: no payment context, as the HTTP product-detail route reads it (offers with a requirement are
#:       `potential`, with their estimated savings).
DIRECT_CALL_PAYMENT_CONTEXT_ENV = "AGENT_SEARCH_DIRECT_CALL_PAYMENT_CONTEXT"


def direct_call_payment_context_unread() -> bool:
    return str(os.getenv(DIRECT_CALL_PAYMENT_CONTEXT_ENV) or "").strip().lower() != "on"


async def _log_direct_call_scope_shadow(*, caller: str, context: Any) -> None:
    """Counts only: how many merchants the cross-merchant scope would search, and how many are test merchants."""
    try:
        allowed = getattr(context, "allowed_merchants", None)
        if isinstance(allowed, list) and [m for m in allowed if str(m).strip()]:
            would = [str(m).strip() for m in allowed if str(m).strip() and str(m).strip() != EXTERNAL_SEED_MERCHANT_ID]
        else:
            rows = await database.fetch_all(
                """
                SELECT merchant_id, business_name FROM merchant_onboarding
                WHERE status = 'approved'
                AND psp_connected = true
                LIMIT 100
                """
            )
            would = [str((_row_as_dict(r) or {}).get("merchant_id") or "").strip() for r in rows]
            would = [m for m in would if m]
        excluded = await get_excluded_merchant_ids(database)
        logger.info(
            "agent_search.direct_call_scope_shadow %s",
            json.dumps({
                "event": "agent_search.direct_call_scope_shadow",
                "caller": caller,
                "would_search_merchants": len(would),
                "would_search_test_merchants": len([m for m in would if m in (excluded or set())]),
            }, sort_keys=True),
        )
    except Exception:
        logger.debug("agent_search direct-call scope shadow failed", exc_info=True)


def direct_call_external_seed_only(
    *,
    caller: str,
    background_tasks: BackgroundTasks,
    context: Any,
    merchant_id: Optional[str],
    merchant_ids: Optional[List[str]],
    search_all_merchants: Any,
    requested: bool = False,
) -> bool:
    """The `external_seed_only` a direct caller passes, by DIRECT_CALL_CROSS_MERCHANT_ENV (see above)."""
    mode = direct_call_cross_merchant_mode()
    if mode == "on":
        return bool(requested)
    unscoped = not merchant_id and not merchant_ids and search_all_merchants is not True
    if mode == "shadow" and unscoped and not requested:
        rate = _direct_call_shadow_sample_rate()
        if rate > 0 and random.random() < rate:
            background_tasks.add_task(_log_direct_call_scope_shadow, caller=caller, context=context)
    return True


#: The `metadata.reason_code`s of a search page refused for its serving market (`_serving_market_refusal`). A
#: caller that replaces an empty page with another lane's (the SDK door's merchant-scoped legacy fallback)
#: must pass these through: the other lane has no market filter and would serve the market that was refused.
SERVING_MARKET_REFUSAL_REASONS = frozenset({"market_invalid", "market_not_priced"})


def _serving_market_refusal(raw: Any) -> Optional[Dict[str, Any]]:
    """Why a SENT `serving_market` cannot be served, or None (absent, blank, or a market Pivota prices).

    Only a string is a sent value. Anything else is ABSENT: over HTTP FastAPI hands this a str or None, and a
    route that calls `agent_search_products` as a plain function and omits the argument leaves FastAPI's
    `Query(...)` default object in place (the `isinstance(..., str)` coercion routes/merchant_products.py
    uses for the same reason). Read with `str()`, that object was refused as market_invalid on every call.

    `market_invalid`: not two ASCII letters (a locale, a list, 'USA', a Unicode look-alike such as 'ſg', which
    case-folding would read as SG); the value is never repeated back. `market_not_priced`: a well-formed code
    nothing is priced in (DE, ZZ); the code is named. The cross-door tokens offers.resolve and get_offers use.
    Before, either was ignored and the page held to the partition's currency: a buyer who named a market was
    silently served another one's."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return None
    code = iso2_market(text)
    if code is None:
        return {"reason_code": "market_invalid"}
    if not expected_currency_for_market(code):
        return {"reason_code": "market_not_priced", "serving_market": code}
    return None


async def agent_search_products(
    *,
    req: Request,
    background_tasks: BackgroundTasks,
    merchant_id: Optional[str] = None,  # Now optional for cross-merchant search
    merchant_ids: Optional[List[str]] = None,
    search_all_merchants: bool = False,
    query: Optional[str] = None,
    category: Optional[str] = None,
    catalog_surface: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock_only: bool = True,
    in_stock_filter_explicit: Optional[bool] = None,
    limit: int = 20,
    offset: int = 0,
    allow_external_seed: bool = True,
    external_seed_only: bool = False,
    allow_stale_cache: bool = True,
    external_seed_strategy: str = "legacy",
    fast_mode: bool = False,
    # `market` is the storage partition. `serving_market` is the BUYER's market (ISO-2): it decides the currency
    # every served row must be priced in. A SENT value that is not two ASCII letters, or one nothing is priced
    # in, is answered with no products and a named `metadata.reason_code` (`market_invalid` /
    # `market_not_priced`, _serving_market_refusal); it is never read as the partition's market.
    market: Optional[str] = None,
    serving_market: Optional[str] = None,
    psp: Optional[str] = None,
    payment_method_type: Optional[str] = None,
    card_network: Optional[str] = None,
    issuer_name: Optional[str] = None,
    wallet_type: Optional[str] = None,
    installment_provider: Optional[str] = None,
    # A caller that never read a payment context (see DIRECT_CALL_PAYMENT_CONTEXT_ENV).
    payment_context_unread: bool = False,
    # Keep LIVE_LOOKUP_KEY on the products. Only routes/agent_v2 passes it, for a request that asked.
    include_live_lookup: bool = False,
    context: AgentContext,
    seed_caller_deadline: Optional[float] = None,
):
    """
    智能产品搜索 - Cross-Merchant Support
    
    特点：
    - ✨ NEW: Cross-merchant search (omit merchant_id to search all)
    - 支持自然语言查询
    - 自动过滤库存
    - 价格区间筛选
    - 分页支持
    - 相关度评分

    NOT A ROUTE. The search routes (routes/agent_sdk_fixed.search_products, agent_search_products_beauty
    below) and the /products/resolve fallback call this as a plain function, so its defaults are plain
    Python values. They used to be FastAPI `Query(...)` objects, and a caller that left one out passed the
    object itself: `external_seed_only` left out read as True (`bool(Query(default=False))`), so an
    unscoped search was answered from external seeds only. tests/test_route_functions_called_directly.py
    holds every direct call of a function with FastAPI parameter defaults to passing each one.
    """
    # Defence in depth: a FastAPI parameter object is a route's default, never a value a caller chose.
    (merchant_ids, search_all_merchants, catalog_surface, limit, offset, allow_external_seed, external_seed_only,
     allow_stale_cache, external_seed_strategy, fast_mode, market, serving_market, psp, payment_method_type,
     card_network, issuer_name, wallet_type, installment_provider) = (
        _plain_argument(merchant_ids, None), _plain_argument(search_all_merchants, False),
        _plain_argument(catalog_surface, None), _plain_argument(limit, 20), _plain_argument(offset, 0),
        _plain_argument(allow_external_seed, True), _plain_argument(external_seed_only, False),
        _plain_argument(allow_stale_cache, True), _plain_argument(external_seed_strategy, "legacy"),
        _plain_argument(fast_mode, False), _plain_argument(market, None), _plain_argument(serving_market, None),
        _plain_argument(psp, None), _plain_argument(payment_method_type, None), _plain_argument(card_network, None),
        _plain_argument(issuer_name, None), _plain_argument(wallet_type, None),
        _plain_argument(installment_provider, None),
    )
    # Preserve whether the caller actually requested a hard stock filter.
    # FastAPI's historical default is True, but omission is discovery intent
    # and must not erase rows whose inventory still needs a live quote.
    if in_stock_filter_explicit is None:
        in_stock_filter_explicit = (
            "in_stock_only" in req.query_params
            or "inStockOnly" in req.query_params
        )
    in_stock_only = bool(in_stock_only and in_stock_filter_explicit)
    # TWO MARKETS, TWO MEANINGS (2026-10-09, the PIVOTA-Agent discovery feed's buyer-market
    # fallback). `market` is the storage PARTITION to read, as it always was. `serving_market` is
    # the market the BUYER is served in: every SGD seed is filed under the 'US' partition and the
    # 'SG' partition holds zero rows, so a caller that named `market=SG` got nothing, while the
    # gateway's find_products_multi lane -- which binds the deployment's partitions and filters by
    # the buyer's currency -- serves SGD rows. This surfaces the same split on this door. The
    # expected currency follows the serving market when named, else the partition, as before.
    started = time.perf_counter()
    seed_budget = discovery_budget.for_search(
        getattr(context, "agent_id", None), started=started,
        caller_deadline=seed_caller_deadline, window_end=offset + limit,
    )
    # A serving market that was SENT and cannot be served is answered here, with no products and its reason
    # named, before anything is read. The empty-page shape this door already gives a request it cannot scope
    # (`no_merchant_scope`), so a caller reading `products` sees an empty page, not an error.
    serving_refusal = _serving_market_refusal(serving_market)
    if serving_refusal is not None:
        background_tasks.add_task(log_agent_request, context=context, status_code=200, merchant_id="serving_market_refused")
        return {
            "status": "success",
            "products": [],
            "pagination": {
                "total_count": 0, "limit": limit, "offset": offset, "page": (offset // limit) + 1,
                "total_pages": 0, "has_more": False,
            },
            "search_context": {
                "merchant_id": None, "merchant_ids": [], "merchants_searched": [], "cross_merchant_search": False,
                "catalog_surface": catalog_surface,
            },
            "filters_applied": {
                "query": query, "category": category, "catalog_surface": catalog_surface,
                "min_price": min_price, "max_price": max_price, "in_stock_only": in_stock_only,
            },
            "metadata": _finalize_search_metadata({
                "source": "agent_search_products",
                **serving_refusal,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "external_seed_returned_count": 0,
            }),
        }
    normalized_serving_market = _normalize_serving_market_param(serving_market)
    expected_price_currency = expected_currency_for_market(normalized_serving_market or market)
    auth_lookup_ms = max(0, int(getattr(getattr(req, "state", None), "agent_auth_lookup_ms", 0) or 0))
    auth_total_ms = max(0, int(getattr(getattr(req, "state", None), "agent_auth_total_ms", 0) or 0))
    rate_limit_check_ms = max(0, int(getattr(getattr(req, "state", None), "agent_rate_limit_check_ms", 0) or 0))
    daily_quota_check_ms = max(0, int(getattr(getattr(req, "state", None), "agent_daily_quota_check_ms", 0) or 0))
    auth_dependency_total_ms = max(
        0,
        int(getattr(getattr(req, "state", None), "agent_dependency_total_ms", 0) or 0),
    )
    db_pool_wait_ms = max(0, int(getattr(getattr(req, "state", None), "db_pool_wait_ms", 0) or 0))
    gate_trace: List[Dict[str, Any]] = []

    def _push_gate_trace(
        gate_id: str,
        applied: bool,
        decision: str,
        reason: Optional[str] = None,
        cost_ms_estimate: int = 0,
        query_class: Optional[str] = None,
    ) -> None:
        gate_trace.append(
            {
                "gate_id": str(gate_id or "unknown"),
                "applied": bool(applied),
                "decision": str(decision or "pass"),
                "reason": str(reason) if reason else None,
                "cost_ms_estimate": max(0, int(cost_ms_estimate or 0)),
                "query_class": str(query_class) if query_class else None,
            }
        )

    def _gate_summary() -> Dict[str, Any]:
        return {
            "applied_count": sum(1 for item in gate_trace if item.get("applied")),
            "blocked_count": sum(
                1
                for item in gate_trace
                if str(item.get("decision") or "")
                in {"strict_empty", "clarify_only_early", "skipped"}
            ),
            "total_cost_ms_estimate": sum(
                max(0, int(item.get("cost_ms_estimate") or 0)) for item in gate_trace
            ),
        }
    try:
        # Contract: allow callers to request above 200, but clamp internally.
        limit = max(1, min(int(limit or 20), AGENT_SEARCH_LIMIT_MAX))
        offset = max(0, int(offset or 0))

        # An agent whose allowlist is an EMPTY list may search NO merchant. Every lane below
        # falls back to cross-merchant search when it finds no scope, which read `[]` as
        # "unrestricted" (a new self-serve key starts at `[]` until staff grant merchants).
        if has_no_merchant_scope(context):
            if merchant_id or any(str(m or "").strip() for m in (merchant_ids or [])):
                # A named merchant this agent may not access: the 403 the scoped lanes below give.
                raise HTTPException(status_code=403, detail="Not authorized for this merchant")
            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id="no_merchant_scope",
            )
            return {
                "status": "success",
                "products": [],
                "pagination": {
                    "total_count": 0,
                    "limit": limit,
                    "offset": offset,
                    "page": (offset // limit) + 1,
                    "total_pages": 0,
                    "has_more": False,
                },
                "search_context": {
                    "merchant_id": None,
                    "merchant_ids": [],
                    "merchants_searched": [],
                    "cross_merchant_search": False,
                    "catalog_surface": catalog_surface,
                },
                "filters_applied": {
                    "query": query,
                    "category": category,
                    "catalog_surface": catalog_surface,
                    "min_price": min_price,
                    "max_price": max_price,
                    "in_stock_only": in_stock_only,
                },
                "metadata": _finalize_search_metadata({
                    "source": "agent_search_products",
                    "reason_code": "no_merchant_scope",
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                    "external_seed_returned_count": 0,
                }),
            }

        def _record_search_metric(*, mode: str, path: str, result: str) -> None:
            try:
                record_catalog_search(
                    mode=mode,
                    path=path,
                    result=result,
                    duration_seconds=max(0.0, time.perf_counter() - started),
                )
            except Exception:
                pass

        normalized_seed_strategy = _normalize_external_seed_strategy(
            external_seed_strategy,
            fallback="legacy",
        )
        # Public recall is source-neutral. Keep the legacy query fields for
        # compatibility, but they can no longer exclude external offers.
        allow_external_seed = True
        normalized_seed_strategy = "unified_relevance"
        normalized_catalog_surface = _normalize_catalog_surface(catalog_surface)
        retrieval_profile_hint = (
            normalized_catalog_surface if normalized_catalog_surface == CATALOG_SURFACE_BEAUTY else None
        )
        _push_gate_trace(
            gate_id="seed_strategy",
            applied=True,
            decision="configured",
            reason=normalized_seed_strategy,
            cost_ms_estimate=5,
        )
        # Defensive normalization: this handler is also called directly by
        # other routes (not only via FastAPI parameter parsing).
        if isinstance(fast_mode, bool):
            fast_mode_enabled = fast_mode
        elif isinstance(fast_mode, str):
            fast_mode_enabled = fast_mode.strip().lower() in {"1", "true", "yes", "on"}
        else:
            fast_mode_enabled = False

        def _is_external_seed_product(product: Dict[str, Any]) -> bool:
            return (
                str(product.get("merchant_id") or "").strip() == EXTERNAL_SEED_MERCHANT_ID
                or str(product.get("source") or "").strip() == "external_seed"
            )

        overrides = infer_query_overrides(query=query, category=category)
        query = overrides["query"]
        category = overrides["category"]
        query_terms: List[str] = overrides["terms"]

        normalized_query = query.strip() if isinstance(query, str) else ""
        normalized_category = category.strip() if isinstance(category, str) else ""
        # V1, V2 and internal searches share this switch. Zero selects the
        # original cache key, SQL (including its count) and expansion policy.
        title_window_allowed = (
            0 < offset + limit < TITLE_PAGE_CAP
            and not normalized_category and not in_stock_only
            and min_price is None and max_price is None
            and normalized_catalog_surface != CATALOG_SURFACE_BEAUTY
        )
        retrieval_profile = _resolve_retrieval_profile(
            query_text=normalized_query,
            category_text=normalized_category,
            profile_hint=retrieval_profile_hint,
        )
        query_semantic_class = _normalize_semantic_class_from_profile(
            str(retrieval_profile.get("id") or "default").strip().lower()
        )
        if (
            allow_external_seed
            and normalized_seed_strategy == "legacy"
            and (
                normalized_catalog_surface == CATALOG_SURFACE_BEAUTY
                or query_semantic_class == "beauty"
            )
        ):
            normalized_seed_strategy = "unified_relevance"
        # Warm the catalog brand cache so _detect_brand_query can recognize real
        # brands (no-op when GATEWAY_DYNAMIC_BRAND_DETECT is off).
        await _ensure_brand_dictionary_loaded()
        brand_query = _detect_brand_query(normalized_query)
        brand_query_detected = bool(brand_query.get("brand_like"))
        # Use the existing bounded title lookup on the brand path independently
        # of the all-query probe. A verified product can finish before the
        # expensive 180-row metadata sort. Misses keep normal brand recovery.
        # Short model identifiers cannot drive a trigram scan. When a
        # specific name supplies independent title anchors, verify the full
        # model on the displayed card before doing any metadata lookup.
        model_title = (
            not brand_query_detected and _external_seed_word_rank_enabled()
            and not _external_seed_light_read_enabled()
            and _env_bool("AGENT_EXTERNAL_SEED_INDEXED_METADATA_ENABLED", False)
            and any(re.fullmatch(r"[a-z][0-9]", word) for word in seed_search_terms(normalized_query))
            and sum(len(word) >= 3 for word in seed_search_terms(normalized_query)) >= 2
        )
        title_page_end = 0
        if title_window_allowed and (
            model_title or _env_bool("AGENT_EXTERNAL_SEED_TITLE_PROBE_ENABLED", False)
            or (brand_query_detected and _env_bool("AGENT_EXTERNAL_SEED_BRAND_TITLE_ENABLED", False))
        ):
            title_page_end = offset + limit
        brand_query_terms: List[str] = list(brand_query.get("brand_terms") or [])
        normalized_brand_query_terms = _normalize_external_seed_terms(brand_query_terms, max_terms=8)
        brand_required_terms: List[str] = []
        for term in normalized_brand_query_terms:
            tokens = [token for token in re.findall(r"[a-z0-9]+", term) if token]
            core_tokens = [token for token in tokens if token not in _BRAND_HINT_SUFFIXES]
            chosen_tokens = core_tokens or tokens
            for token in chosen_tokens:
                if token not in brand_required_terms:
                    brand_required_terms.append(token)
        brand_prefer_terms = normalized_brand_query_terms
        external_seed_scope = "brand_strict" if brand_query_detected else "default"
        brand_scope = str(brand_query.get("scope") or "") or None
        brand_detection_mode = str(brand_query.get("mode") or "") or None
        _push_gate_trace(
            gate_id="brand_detection",
            applied=brand_query_detected,
            decision="detected" if brand_query_detected else "pass",
            reason=brand_detection_mode if brand_query_detected else None,
            cost_ms_estimate=8,
            query_class="brand_query" if brand_query_detected else None,
        )
        seed_expansion_terms = _build_external_seed_expansion_terms(
            query=normalized_query,
            query_semantic_class=query_semantic_class,
            brand_terms=brand_prefer_terms,
        )
        include_seed_data_text_match = bool(
            brand_query_detected
            or normalized_seed_strategy == "legacy"
            or bool(re.search(r"\b(perfume|fragrance|parfum|cologne|body mist)\b", normalized_query, re.IGNORECASE))
        )
        external_seed_health = _new_external_seed_health()
        external_seed_health["query_semantic_class"] = query_semantic_class
        search_stage_timings: Dict[str, int] = {
            "fetch_ms": 0,
            "external_seed_ms": 0,
            "filter_ms": 0,
            "hydrate_ms": 0,
            "rank_sort_ms": 0,
            "log_ms": 0,
        }
        is_browse_mode = (
            not normalized_query
            and not normalized_category
            and min_price is None
            and max_price is None
        )
        if is_browse_mode and not merchant_id and not merchant_ids and search_all_merchants is True:
            fast_mode_enabled = True
        requested_search_all_merchants = search_all_merchants is True
        requested_external_seed_only = bool(external_seed_only)
        merchant_scope_override_reason: Optional[str] = None
        if (
            requested_search_all_merchants
            and not merchant_ids
            and (not merchant_id or merchant_id == EXTERNAL_SEED_MERCHANT_ID)
        ):
            if external_seed_only:
                external_seed_only = False
                merchant_scope_override_reason = (
                    merchant_scope_override_reason
                    or "search_all_merchants_overrode_external_seed_only"
                )
            if merchant_id == EXTERNAL_SEED_MERCHANT_ID:
                merchant_id = None
                merchant_scope_override_reason = (
                    merchant_scope_override_reason
                    or "search_all_merchants_overrode_external_seed_scope"
                )
        if external_seed_only and not merchant_id:
            merchant_id = EXTERNAL_SEED_MERCHANT_ID
        if external_seed_only and fast_mode_enabled:
            fast_mode_enabled = False

        # Fast path: cross-merchant browse (empty query/filters).
        #
        # The shopping gateway sometimes calls this endpoint with an empty query just to
        # fetch a first page. Iterating every merchant and loading per-merchant pools
        # is slow; instead, read a recent slice directly from products_cache.
        if (
            is_browse_mode
            and not merchant_id
            and not merchant_ids
            and (search_all_merchants is True)
            and not allow_external_seed
        ):
            try:
                allowed = (
                    [m for m in (getattr(context, "allowed_merchants", None) or []) if m]
                    if isinstance(getattr(context, "allowed_merchants", None), list)
                    else []
                )

                page_limit = max(1, min(int(limit or 20), AGENT_SEARCH_LIMIT_MAX))
                page_offset = max(0, int(offset or 0))

                # Fetch one extra row to compute has_more without an expensive COUNT(*).
                fetch_limit = page_limit + 1

                # Oversample candidates so we can apply merchant filters without
                # forcing the database to sort/join the entire products_cache table.
                candidate_limit = min(500, fetch_limit * 25)

                subquery_where_allowed = ""
                params: Dict[str, Any] = {"candidate_limit": candidate_limit, "offset": page_offset}
                if allowed:
                    subquery_where_allowed = "AND merchant_id = ANY(:allowed_merchants)"
                    params["allowed_merchants"] = allowed
                # ADR-033 P4: dropped inside the subquery, before its LIMIT ("" with nothing excluded).
                _sx_sql, _sx_binds = await _seller_exclusion.connected_sql(surface="agent_search_browse")
                subquery_where_allowed += _sx_sql
                params.update(_sx_binds)

                rows = await database.fetch_all(
                    """
	                    SELECT pc.merchant_id,
	                           mo.business_name AS merchant_name,
	                           pc.product_data
	                    FROM (
	                      SELECT id, expires_at, merchant_id, product_data
	                      FROM products_cache
	                      WHERE expires_at > NOW()
	                      {subquery_where_allowed}
	                      ORDER BY expires_at DESC, id DESC
	                      LIMIT :candidate_limit
	                      OFFSET :offset
	                    ) pc
	                    JOIN merchant_onboarding mo
	                      ON mo.merchant_id = pc.merchant_id
	                    WHERE mo.status = 'approved'
	                      AND mo.psp_connected = true
	                    ORDER BY pc.expires_at DESC, pc.id DESC
	                    """.format(subquery_where_allowed=subquery_where_allowed),
	                    params,
	                )

                products: List[Dict[str, Any]] = []
                # ADR-033 P4: an excluded connected merchant's rows, before the page is cut.
                rows = await _seller_exclusion.drop_excluded_cache_rows(rows, surface="agent_search_browse")
                for row in rows:
                    row_data = _row_as_dict(row)
                    if not row_data:
                        continue
                    pdata = row_data.get("product_data")
                    if isinstance(pdata, str):
                        try:
                            pdata = json.loads(pdata)
                        except Exception:
                            continue
                    if not isinstance(pdata, dict):
                        continue

                    if in_stock_only and not pdata.get("in_stock", True):
                        continue

                    pdata = dict(pdata)
                    if not _matches_catalog_surface(pdata, normalized_catalog_surface):
                        continue
                    pdata["merchant_id"] = str(row_data.get("merchant_id") or pdata.get("merchant_id") or "")
                    pdata["merchant_name"] = row_data.get("merchant_name") or pdata.get("merchant_name") or "Unknown"
                    projection = _build_agent_push_projection(
                        pdata,
                        checked_at=row_data.get("cached_at") or row_data.get("expires_at"),
                    )
                    if projection.get("agent_push_status") == AGENT_PUSH_STATUS_EXCLUDED:
                        continue
                    pdata.setdefault("relevance_score", 1.0)
                    pdata.setdefault("ranking_score", 1.0)
                    pdata.setdefault("ranking_features", {"mode": "browse_fastpath"})
                    products.append(pdata)

                    if len(products) >= fetch_limit:
                        break

                has_more = len(products) > page_limit
                page_items = products[:page_limit]

                background_tasks.add_task(
                    log_agent_request,
                    context=context,
                    status_code=200,
                    merchant_id="cross_merchant_search",
                )
                latency_ms = int((time.perf_counter() - started) * 1000)
                logger.info(
                    "agent_search_products.summary %s",
                    json.dumps({
                        "event": "agent_search_products.summary",
                        "query": query,
                        "merchant_scope": None,
                        "merchant_ids": allowed if allowed else None,
                        "reason_code": "ok" if page_items else "no_candidates",
                        "latency_ms": latency_ms,
                        "result_count": len(page_items),
                        "stage_timings_ms": dict(search_stage_timings),
                        "auth_total_ms": auth_total_ms,
                        "db_pool_wait_ms": db_pool_wait_ms,
                        "fast_path": "cross_merchant_browse_fastpath",
                    }),
                )
                _record_search_metric(
                    mode="browse_fastpath",
                    path="cross_merchant_browse_fastpath",
                    result="ok" if page_items else "no_candidates",
                )

                return {
                    "status": "success",
                    "products": serve_search_products(page_items, keep_live_lookup=include_live_lookup),
                    "pagination": {
                        # Avoid COUNT(*) in hot path; provide a lower bound.
                        "total_count": page_offset + len(page_items) + (1 if has_more else 0),
                        "limit": page_limit,
                        "offset": page_offset,
                        "page": (page_offset // page_limit) + 1 if page_limit > 0 else 1,
                        "total_pages": (page_offset // page_limit) + 1 + (1 if has_more else 0),
                        "has_more": has_more,
                    },
                    "search_context": {
                        "merchant_id": None,
                        "merchant_ids": allowed if allowed else None,
                        "merchants_searched": None,
                        "cross_merchant_search": True,
                        "catalog_surface": normalized_catalog_surface,
                    },
                    "filters_applied": {
                        "query": query,
                        "category": category,
                        "catalog_surface": normalized_catalog_surface,
                        "min_price": min_price,
                        "max_price": max_price,
                        "in_stock_only": in_stock_only,
                    },
                    "metadata": _finalize_search_metadata({
                        "source": "agent_search_products",
                        "catalog_surface": normalized_catalog_surface,
                        "query_semantic_class": query_semantic_class,
                        "semantic_retry_applied": False,
                        "semantic_retry_query": None,
                        "semantic_retry_hits": 0,
                        "reason_code": "ok" if page_items else "no_candidates",
                        "latency_ms": latency_ms,
                        "source_breakdown": {
                            "internal_count": len(page_items),
                            "external_seed_count": 0,
                            "stale_cache_used": False,
                            "strategy_applied": normalized_seed_strategy if allow_external_seed else "external_seed_disabled",
                        },
                        "route_health": _build_route_health(
                            primary_path_used="cross_merchant_browse_fastpath",
                            primary_latency_ms=latency_ms,
                            source_breakdown={
                                "stale_cache_used": False,
                            },
                            external_seed_health=external_seed_health,
                            auth_lookup_ms=auth_lookup_ms,
                            auth_total_ms=auth_total_ms,
                            rate_limit_check_ms=rate_limit_check_ms,
                            daily_quota_check_ms=daily_quota_check_ms,
                            auth_dependency_total_ms=auth_dependency_total_ms,
                            db_pool_wait_ms=db_pool_wait_ms,
                            stage_timings_ms=search_stage_timings,
                            query_semantic_class=query_semantic_class,
                        ),
                        "external_seed_returned_count": 0,
                        "merchant_scope_override_reason": merchant_scope_override_reason,
                        "search_all_merchants_requested": requested_search_all_merchants,
                        "external_seed_only_requested": requested_external_seed_only,
                    }),
                }
            except Exception:
                # If the fast path fails for any reason, fall back to the
                # standard per-merchant code path below.
                logger.debug("agent_search_products browse fast path failed", exc_info=True)
        # Determine which merchants to search
        merchants_to_search = []
        merchant_name_by_id: Dict[str, str] = {}
        
        if merchant_id:
            if merchant_id == EXTERNAL_SEED_MERCHANT_ID:
                merchants_to_search = []
            else:
                # Single merchant search (backward compatible)
                if not context.can_access_merchant(merchant_id):
                    raise HTTPException(status_code=403, detail="Not authorized for this merchant")
                merchants_to_search = [merchant_id]
        elif merchant_ids:
            # Multiple specific merchants
            for mid in merchant_ids:
                if not context.can_access_merchant(mid):
                    raise HTTPException(status_code=403, detail=f"Not authorized for merchant {mid}")
            merchants_to_search = merchant_ids
        else:
            # No explicit merchant scope.
            #
            # Prefer searching within the agent's allowed merchants when set,
            # otherwise fall back to cross-merchant search (legacy behavior).
            if isinstance(getattr(context, "allowed_merchants", None), list):
                allowed = [str(m).strip() for m in context.allowed_merchants if str(m).strip()]
                bypass_external_seed_only_scope = (
                    search_all_merchants is True
                    and not external_seed_only
                    and not merchant_id
                    and not merchant_ids
                    and len(allowed) == 1
                    and allowed[0] == EXTERNAL_SEED_MERCHANT_ID
                )
                if bypass_external_seed_only_scope:
                    merchant_scope_override_reason = "allowed_external_seed_only_bypassed"
                elif len(allowed) == 1:
                    merchants_to_search = allowed
                    merchant_id = allowed[0]
                elif allowed:
                    merchants_to_search = allowed

            if not merchants_to_search:
                # Cross-merchant search (legacy behavior). `search_all_merchants`
                # is kept for client-side explicitness but is not required.
                query_merchants = """
                    SELECT merchant_id, business_name FROM merchant_onboarding
                    WHERE status = 'approved'
                    AND psp_connected = true
                    LIMIT 100
                """
                merchant_rows = await database.fetch_all(query_merchants)
                merchant_rows_data = [_row_as_dict(row) for row in merchant_rows]
                merchants_to_search = [
                    str(row_data.get("merchant_id") or "").strip()
                    for row_data in merchant_rows_data
                    if str(row_data.get("merchant_id") or "").strip()
                ]
                merchant_name_by_id = {
                    mid: (str(row_data.get("business_name") or "").strip() or "Unknown")
                    for row_data in merchant_rows_data
                    for mid in [str(row_data.get("merchant_id") or "").strip()]
                    if mid
                }

        if fast_mode_enabled:
            _push_gate_trace(
                gate_id="fast_mode",
                applied=True,
                decision="applied",
                reason="cross_merchant_search_fast_mode",
                cost_ms_estimate=35,
            )
            merchant_scope_for_fast = list(dict.fromkeys([m for m in merchants_to_search if m])) if merchants_to_search else None
            fast_result = await _search_products_fast_mode(
                merchant_scope=merchant_scope_for_fast,
                query=normalized_query or None,
                category=normalized_category or None,
                catalog_surface=normalized_catalog_surface,
                min_price=min_price,
                max_price=max_price,
                in_stock_only=in_stock_only,
                limit=limit,
                offset=offset,
                normalized_seed_strategy=normalized_seed_strategy,
                allow_external_seed=allow_external_seed,
                allow_stale_cache=allow_stale_cache,
                query_semantic_class=query_semantic_class,
                expected_currency=expected_price_currency,
            )
            paginated_products = list(fast_result["products"])
            fast_ranked_candidates = list(fast_result.get("ranked_candidates") or [])
            total = int(fast_result["total"] or 0)
            source_breakdown = dict(fast_result["source_breakdown"] or {})
            unified_merge_pool_size = len(fast_ranked_candidates) if fast_ranked_candidates else total
            external_seed_inclusion_reason: Optional[str] = None
            external_seed_skip_reason: Optional[str] = None

            fast_seed_stage_started = time.perf_counter()
            is_cross_merchant_scope = merchant_id is None and not merchant_ids
            is_unified_relevance = normalized_seed_strategy == "unified_relevance"
            should_supplement_external_seed = (
                allow_external_seed
                and is_unified_relevance
                and merchant_id != EXTERNAL_SEED_MERCHANT_ID
                and is_cross_merchant_scope
                and (
                    (brand_query_detected and bool(normalized_query))
                    or
                    (is_unified_relevance and bool(normalized_query))
                    or len(paginated_products) < limit
                    or brand_query_detected
                )
            )
            if should_supplement_external_seed:
                try:
                    ext_limit = _seed_pool_limit(
                        limit=limit, offset=offset, unified=is_unified_relevance, brand=brand_query_detected,
                    )
                    seed_metrics: Dict[str, Any] = {}
                    external_seed_products = await _load_external_seed_products_with_cache(
                        **({"budget": seed_budget} if seed_budget else {}),
                        title_page_end=title_page_end,
                        req=req,
                        query=query,
                        market=market,
                        serving_market=normalized_serving_market,
                        query_semantic_class=query_semantic_class,
                        limit=ext_limit,
                        build_budget_ms=AGENT_EXTERNAL_SEED_FAST_SUPPLEMENT_BUDGET_MS,
                        build_concurrency=FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY,
                        include_seed_data_text_match=include_seed_data_text_match,
                        normalized_seed_strategy=normalized_seed_strategy,
                        normalized_catalog_surface=normalized_catalog_surface,
                        page_offset=0,  # the page is cut below, from the ranked pool
                        enable_broad_fallback=brand_query_detected,
                        expansion_terms=seed_expansion_terms,
                        brand_terms=brand_query_terms,
                        brand_required_terms=brand_required_terms,
                        brand_prefer_terms=brand_prefer_terms,
                        brand_query_detected=brand_query_detected,
                        metrics_out=seed_metrics,
                    )
                    _apply_external_seed_metrics(
                        external_seed_health=external_seed_health,
                        metrics=seed_metrics,
                    )
                    fast_filter_start = time.perf_counter() if seed_budget else None
                    seen_keys = {
                        f"{str(p.get('merchant_id') or '').strip()}::{str(p.get('product_id') or p.get('id') or '').strip()}"
                        for p in (fast_ranked_candidates or paginated_products)
                    }
                    to_append: List[Dict[str, Any]] = []
                    for product in external_seed_products or []:
                        key = f"{str(product.get('merchant_id') or '').strip()}::{str(product.get('product_id') or product.get('id') or '').strip()}"
                        if not key or key in seen_keys:
                            continue
                        if not _passes_explicit_commerce_filters(
                            product,
                            in_stock_only=in_stock_only,
                            min_price=min_price,
                            max_price=max_price,
                            expected_currency=expected_price_currency,
                        ):
                            continue
                        if not _passes_category_filter_fast(product, normalized_category):
                            continue
                        brand_relevant = (
                            _is_brand_relevant_product(product, brand_query_terms)
                            if brand_query_detected
                            else True
                        )
                        score = _score_fast_mode_relevance(
                            product,
                            normalized_query=normalized_query,
                            query_terms=query_terms,
                        )
                        score = _apply_semantic_soft_penalty(
                            product=product,
                            score=score,
                            query_semantic_class=query_semantic_class,
                            normalized_query=normalized_query,
                        )
                        if brand_query_detected and not brand_relevant:
                            score = max(0.05, float(score or 0.0) * 0.55)
                        if normalized_query and score <= 0:
                            score = 0.05
                        product = dict(product)
                        product["_brand_relevant"] = bool(brand_relevant)
                        product["relevance_score"] = score
                        product["ranking_score"] = score
                        product["ranking_features"] = {"mode": "fast_mode_external_seed"}
                        seen_keys.add(key)
                        to_append.append(product)
                        if (
                            not is_unified_relevance
                            and not brand_query_detected
                            and len(paginated_products) + len(to_append) >= limit
                        ):
                            break
                    if fast_filter_start is not None:
                        external_seed_health["fast_filter_ms"] = int((time.perf_counter() - fast_filter_start) * 1000)
                    if to_append:
                        if is_unified_relevance:
                            base_pool = list(fast_ranked_candidates or paginated_products)
                            if brand_query_detected:
                                merged = to_append + base_pool
                            else:
                                merged = base_pool + to_append
                            merged.sort(
                                key=lambda p: (
                                    bool(brand_query_detected and _is_external_seed_product(p) and p.get("_brand_relevant")),
                                    p.get("ranking_score") is not None,
                                    p.get("ranking_score", p.get("relevance_score", 0.0)),
                                ),
                                reverse=True,
                            )
                            if _external_seed_word_rank_enabled():
                                rerank_external_cards(merged, normalized_query, _is_external_seed_product)
                            unified_merge_pool_size = len(merged)
                            total = unified_merge_pool_size
                            paginated_products = merged[offset : offset + limit]
                            fast_ranked_candidates = merged
                            external_seed_inclusion_reason = (
                                "brand_external_priority_unified_merge"
                                if brand_query_detected
                                else "unified_pool_merge"
                            )
                        else:
                            if brand_query_detected:
                                merged = to_append + list(paginated_products)
                                fast_ranked_candidates = merged
                                total = len(merged)
                                paginated_products = merged[offset : offset + limit]
                                external_seed_inclusion_reason = "brand_external_priority_supplement"
                            else:
                                paginated_products.extend(to_append)
                                total = max(total, int(offset or 0) + len(paginated_products))
                                external_seed_inclusion_reason = "supplement_underfill"
                        external_count_now = sum(1 for p in paginated_products if _is_external_seed_product(p))
                        source_breakdown["external_seed_count"] = external_count_now
                        source_breakdown["internal_count"] = max(0, len(paginated_products) - external_count_now)
                    else:
                        external_seed_skip_reason = _external_seed_fill_reason_from_metrics(
                            seed_metrics,
                            default="no_relevant_external_seed_candidates",
                        )
                except Exception:
                    if seed_budget is not None:
                        raise
                    external_seed_skip_reason = "seed_loader_error"
                    _set_external_seed_skip_reason(
                        external_seed_health=external_seed_health,
                        reason="seed_loader_error",
                    )
                    logger.debug("agent_search_products fast mode external seed supplement failed", exc_info=True)
            else:
                if not allow_external_seed:
                    reason = "external_seed_disabled"
                elif normalized_seed_strategy != "unified_relevance":
                    reason = "strategy_not_supported"
                elif merchant_id == EXTERNAL_SEED_MERCHANT_ID:
                    reason = "merchant_scope_external_seed_only"
                elif not (merchant_id is None and not merchant_ids):
                    reason = "non_cross_merchant_scope"
                else:
                    reason = "not_applicable"
                external_seed_skip_reason = reason
                _set_external_seed_skip_reason(
                    external_seed_health=external_seed_health,
                    reason=reason,
                )
            search_stage_timings["external_seed_ms"] = max(
                0, int((time.perf_counter() - fast_seed_stage_started) * 1000)
            )
            if source_breakdown.get("external_seed_count", 0) and not external_seed_inclusion_reason:
                external_seed_inclusion_reason = "fast_pool_contains_external"
            if not external_seed_skip_reason:
                external_seed_skip_reason = str(
                    external_seed_health.get("external_fill_gate_reason")
                    or external_seed_health.get("external_seed_skip_reason")
                    or ""
                ).strip() or None
            low_confidence = False
            low_confidence_reasons: List[str] = []
            if brand_query_detected:
                merged_pool_for_brand = list(fast_ranked_candidates or paginated_products)
                brand_matched_pool = [
                    item
                    for item in merged_pool_for_brand
                    if bool(item.get("_brand_relevant"))
                    or _is_brand_relevant_product(item, brand_query_terms)
                ]
                if brand_matched_pool:
                    _push_gate_trace(
                        gate_id="brand_relevance_gate",
                        applied=True,
                        decision="applied",
                        reason="strict_brand_pool",
                        cost_ms_estimate=20,
                        query_class="brand_query",
                    )
                    total = len(brand_matched_pool)
                    unified_merge_pool_size = total
                    paginated_products = brand_matched_pool[offset : offset + limit]
                else:
                    _push_gate_trace(
                        gate_id="brand_relevance_gate",
                        applied=True,
                        decision="pass",
                        reason="brand_strict_no_match_fallback_broad",
                        cost_ms_estimate=20,
                        query_class="brand_query",
                    )
                    low_confidence = True
                    low_confidence_reasons.append("brand_strict_no_match_fallback_broad")
                    if not paginated_products and merged_pool_for_brand:
                        total = len(merged_pool_for_brand)
                        unified_merge_pool_size = total
                        paginated_products = merged_pool_for_brand[offset : offset + limit]
            external_count_after_brand = sum(
                1 for item in paginated_products if _is_external_seed_product(item)
            )
            source_breakdown["external_seed_count"] = external_count_after_brand
            source_breakdown["internal_count"] = max(0, len(paginated_products) - external_count_after_brand)
            _push_gate_trace(
                gate_id="external_seed_join",
                applied=allow_external_seed,
                decision="applied" if source_breakdown.get("external_seed_count", 0) > 0 else "pass",
                reason=external_seed_inclusion_reason or external_seed_skip_reason,
                cost_ms_estimate=90,
            )
            external_seed_health["external_fill_gate_reason"] = (
                external_seed_inclusion_reason or external_seed_skip_reason
            )

            latency_ms = int((time.perf_counter() - started) * 1000)

            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=merchant_id or "cross_merchant_search",
            )
            logger.info(
                "agent_search_products.summary %s",
                json.dumps({
                    "event": "agent_search_products.summary",
                    "query": query,
                    "merchant_scope": merchant_id,
                    "merchant_ids": merchant_ids,
                    "reason_code": "ok" if paginated_products else "no_candidates",
                    "latency_ms": latency_ms,
                    "result_count": len(paginated_products),
                    "merchants_searched": len(merchant_scope_for_fast or []),
                    "fast_mode": True,
                    "stage_timings_ms": dict(search_stage_timings),
                    "auth_total_ms": auth_total_ms,
                    "db_pool_wait_ms": db_pool_wait_ms,
                    "fast_path": "cross_merchant_fast",
                }),
            )
            _record_search_metric(
                mode="fast_mode",
                path="cross_merchant_search_fast_mode",
                result="ok" if paginated_products else "no_candidates",
            )

            return {
                "status": "success",
                "products": serve_search_products(paginated_products, keep_live_lookup=include_live_lookup),
                "pagination": {
                    "total_count": total,
                    "limit": limit,
                    "offset": offset,
                    "page": (offset // limit) + 1 if limit > 0 else 1,
                    "total_pages": (total + limit - 1) // limit if limit > 0 else 1,
                    "has_more": offset + limit < total,
                },
                "search_context": {
                    "merchant_id": merchant_id,
                    "merchant_ids": merchant_ids,
                    "merchants_searched": len(merchant_scope_for_fast or []),
                    "cross_merchant_search": merchant_id is None and not merchant_ids,
                    "catalog_surface": normalized_catalog_surface,
                },
                "filters_applied": {
                    "query": query,
                    "category": category,
                    "catalog_surface": normalized_catalog_surface,
                    "min_price": min_price,
                    "max_price": max_price,
                    "in_stock_only": in_stock_only,
                },
                "metadata": _finalize_search_metadata({
                    "source": "agent_search_products_fast_mode",
                    "catalog_surface": normalized_catalog_surface,
                    "query_semantic_class": query_semantic_class,
                    "semantic_retry_applied": False,
                    "semantic_retry_query": None,
                    "semantic_retry_hits": 0,
                    "reason_code": "ok" if paginated_products else "no_candidates",
                    "latency_ms": latency_ms,
                    "retrieval_mix_strategy": normalized_seed_strategy,
                    "unified_merge_pool_size": int(unified_merge_pool_size or len(paginated_products)),
                    "brand_query_detected": brand_query_detected,
                    "brand_entities": brand_query_terms,
                    "brand_scope": brand_scope,
                    "brand_detection_mode": brand_detection_mode,
                    "merchant_scope_override_reason": merchant_scope_override_reason,
                    "search_all_merchants_requested": requested_search_all_merchants,
                    "external_seed_only_requested": requested_external_seed_only,
                    "external_seed_inclusion_reason": external_seed_inclusion_reason,
                    "external_seed_skip_reason": external_seed_skip_reason,
                    "external_seed_brand_strict_rows": int(
                        external_seed_health.get("external_seed_brand_strict_rows") or 0
                    ),
                    "external_seed_brand_relevant_rows": int(
                        external_seed_health.get("external_seed_brand_relevant_rows") or 0
                    ),
                    "external_seed_broad_fallback_used": bool(
                        external_seed_health.get("external_seed_broad_fallback_used") or False
                    ),
                    "external_seed_broad_scope_rows": int(
                        external_seed_health.get("external_seed_broad_scope_rows") or 0
                    ),
                    "low_confidence": low_confidence,
                    "low_confidence_reasons": low_confidence_reasons,
                    "external_seed_cache_status": str(
                        external_seed_health.get("external_seed_skip_reason")
                        or ("cache_hit" if external_seed_health.get("external_seed_cache_hit") else "cache_miss")
                    ),
                    "external_seed_brand_strict_rows": int(
                        external_seed_health.get("external_seed_brand_strict_rows") or 0
                    ),
                    "external_seed_brand_relevant_rows": int(
                        external_seed_health.get("external_seed_brand_relevant_rows") or 0
                    ),
                    "external_seed_broad_fallback_used": bool(
                        external_seed_health.get("external_seed_broad_fallback_used") or False
                    ),
                    "external_seed_broad_scope_rows": int(
                        external_seed_health.get("external_seed_broad_scope_rows") or 0
                    ),
                    "gate_trace": gate_trace,
                    "gate_summary": _gate_summary(),
                    "source_breakdown": source_breakdown,
                    "external_seed_returned_count": int(
                        source_breakdown.get("external_seed_count", 0) or 0
                    ),
                    "route_health": _build_route_health(
                        primary_path_used="cross_merchant_search_fast_mode",
                        primary_latency_ms=latency_ms,
                        source_breakdown=source_breakdown,
                        external_seed_health=external_seed_health,
                        auth_lookup_ms=auth_lookup_ms,
                        auth_total_ms=auth_total_ms,
                        rate_limit_check_ms=rate_limit_check_ms,
                        daily_quota_check_ms=daily_quota_check_ms,
                        auth_dependency_total_ms=auth_dependency_total_ms,
                        db_pool_wait_ms=db_pool_wait_ms,
                        stage_timings_ms=search_stage_timings,
                        query_semantic_class=query_semantic_class,
                        external_fill_gate_reason=external_seed_inclusion_reason or external_seed_skip_reason,
                    ),
                    }),
                }

        # Collect products from all target merchants
        fetch_stage_started = time.perf_counter()
        all_products: List[Dict[str, Any]] = []

        # Multi-merchant fetch can be slow when done sequentially (N+1 DB queries,
        # plus optional realtime calls). For cross-merchant search we force cache-only
        # and fetch concurrently to keep tail latency bounded.
        is_multi_merchant_scope = len(merchants_to_search) > 1
        force_cache_only = is_multi_merchant_scope

        # When callers provide multiple merchant_ids (or the agent has a multi-merchant
        # allowed list), avoid per-merchant verification queries; instead, fetch a
        # compact merchant_id->name map in one query and filter out inactive merchants.
        if force_cache_only and merchants_to_search and not merchant_name_by_id:
            try:
                rows = await database.fetch_all(
                    """
	                    SELECT merchant_id, business_name
	                    FROM merchant_onboarding
	                    WHERE merchant_id = ANY(:merchant_ids)
	                      AND status = 'approved'
	                      AND psp_connected = true
	                    """,
                    {"merchant_ids": merchants_to_search},
                )
                rows_data = [_row_as_dict(row) for row in rows]
                merchant_name_by_id = {
                    mid: (str(row_data.get("business_name") or "").strip() or "Unknown")
                    for row_data in rows_data
                    for mid in [str(row_data.get("merchant_id") or "").strip()]
                    if mid
                }
                merchants_to_search = list(merchant_name_by_id.keys())
            except Exception:
                logger.debug("agent_search_products merchant name batch lookup failed", exc_info=True)

        try:
            fetch_concurrency = int(os.getenv("AGENT_SEARCH_FETCH_CONCURRENCY", "12"))
        except Exception:
            fetch_concurrency = 12
        fetch_concurrency = max(1, min(32, fetch_concurrency))
        fetch_sem = asyncio.Semaphore(fetch_concurrency)

        per_merchant_limit_base = max(
            int(os.getenv("AGENT_SEARCH_PER_MERCHANT_LIMIT_BASE", "96") or 96),
            int(limit or 20) * 4,
        )
        if re.search(r"\b(lingerie|underwear|bra|panties)\b", normalized_query, re.IGNORECASE):
            per_merchant_limit_base = max(
                per_merchant_limit_base,
                int(os.getenv("AGENT_SEARCH_PER_MERCHANT_LIMIT_LINGERIE", "240") or 240),
            )
        if brand_query_detected:
            per_merchant_limit_base = max(
                per_merchant_limit_base,
                int(os.getenv("AGENT_SEARCH_PER_MERCHANT_LIMIT_BRAND", "180") or 180),
            )
        if len(merchants_to_search) > 40:
            per_merchant_limit_base = min(per_merchant_limit_base, 160)
        per_merchant_limit = min(
            max(10, per_merchant_limit_base),
            int(os.getenv("AGENT_SEARCH_PER_MERCHANT_LIMIT_MAX", "500") or 500),
        )

        async def _fetch_products_for_merchant(mid: str) -> List[Dict[str, Any]]:
            async with fetch_sem:
                try:
                    merchant_name = merchant_name_by_id.get(mid)
                    if not merchant_name and not force_cache_only:
                        merchant = await verify_merchant_active(mid)
                        merchant_name = merchant.get("business_name", "Unknown")

                    products, query_source, _ = await get_products_hybrid(
                        merchant_id=mid,
                        limit=per_merchant_limit,
                        agent_id=context.agent_id,
                        background_tasks=background_tasks,
                        force_cache_only=force_cache_only,
                        allow_stale_cache=allow_stale_cache,
                    )

                    out: List[Dict[str, Any]] = []
                    # ADR-033 P4: the connected search path, per merchant, before any cap across merchants.
                    _sx_excluded = await _seller_exclusion.connected_filter(surface="agent_search_connected")
                    if _sx_excluded is not None:
                        products = [
                            sp for sp in products if not _sx_excluded(mid, _seller_exclusion.product_brand(sp))
                        ]
                    for sp in products:
                        prod_dict = sp.model_dump()
                        prod_dict["merchant_id"] = mid
                        prod_dict["merchant_name"] = merchant_name or prod_dict.get("merchant_name") or "Unknown"
                        prod_dict["query_source"] = query_source
                        projection = _build_agent_push_projection(prod_dict)
                        if projection.get("agent_push_status") == AGENT_PUSH_STATUS_EXCLUDED:
                            continue
                        out.append(prod_dict)
                    return out
                except Exception as e:
                    logger.warning(f"Failed to get products from {mid}: {e}")
                    return []

        if merchants_to_search:
            try:
                results = await asyncio.gather(*[_fetch_products_for_merchant(mid) for mid in merchants_to_search])
                for chunk in results:
                    if chunk:
                        all_products.extend(chunk)
            except Exception:
                # Non-fatal: fall back to sequential fetch.
                logger.debug("agent_search_products concurrent fetch failed; falling back to sequential", exc_info=True)
                for mid in merchants_to_search:
                    try:
                        all_products.extend(await _fetch_products_for_merchant(mid))
                    except Exception:
                        continue
        search_stage_timings["fetch_ms"] = max(
            0, int((time.perf_counter() - fetch_stage_started) * 1000)
        )

        # Add employee-managed external products only for explicit external/cross-merchant flows.
        external_seed_stage_started = time.perf_counter()
        external_seed_inclusion_reason: Optional[str] = None
        external_seed_skip_reason: Optional[str] = None
        include_external_seed = allow_external_seed and (
            (merchant_id is None and not merchant_ids)
            or merchant_id == EXTERNAL_SEED_MERCHANT_ID
        )
        if include_external_seed:
            try:
                external_seed_limit = _seed_pool_limit(
                    limit=limit, offset=offset,
                    unified=normalized_seed_strategy == "unified_relevance", brand=brand_query_detected,
                )
                seed_metrics: Dict[str, Any] = {}
                external_seed_products = await _load_external_seed_products_with_cache(
                    **({"budget": seed_budget} if seed_budget else {}),
                    title_page_end=title_page_end,
                    req=req,
                    query=query,
                    market=market,
                    serving_market=normalized_serving_market,
                    query_semantic_class=query_semantic_class,
                    limit=external_seed_limit,
                    build_budget_ms=AGENT_EXTERNAL_SEED_GENERAL_BUDGET_MS,
                    build_concurrency=FIND_PRODUCTS_MULTI_SEED_BUILD_CONCURRENCY,
                    include_seed_data_text_match=include_seed_data_text_match,
                    normalized_seed_strategy=normalized_seed_strategy,
                    normalized_catalog_surface=normalized_catalog_surface,
                    page_offset=0,  # the page is cut below, from the ranked pool
                    enable_broad_fallback=brand_query_detected,
                    expansion_terms=seed_expansion_terms,
                    brand_terms=brand_query_terms,
                    brand_required_terms=brand_required_terms,
                    brand_prefer_terms=brand_prefer_terms,
                    brand_query_detected=brand_query_detected,
                    metrics_out=seed_metrics,
                )
                _apply_external_seed_metrics(
                    external_seed_health=external_seed_health,
                    metrics=seed_metrics,
                )
                if external_seed_products:
                    all_products.extend(external_seed_products)
                    external_seed_inclusion_reason = "cross_merchant_joined"
                else:
                    external_seed_skip_reason = _external_seed_fill_reason_from_metrics(
                        seed_metrics,
                        default="no_external_seed_candidates",
                    )
            except Exception as e:
                if seed_budget is not None:
                    raise
                external_seed_skip_reason = "seed_loader_error"
                _set_external_seed_skip_reason(
                    external_seed_health=external_seed_health,
                    reason="seed_loader_error",
                )
                logger.warning(f"Failed to load external seed products: {e}")
                record_catalog_upstream_fallback(reason="external_seed_load_failed")
        else:
            if not allow_external_seed:
                reason = "external_seed_disabled"
            else:
                reason = "non_cross_merchant_scope"
            external_seed_skip_reason = reason
            _set_external_seed_skip_reason(
                external_seed_health=external_seed_health,
                reason=reason,
            )
        search_stage_timings["external_seed_ms"] = max(
            0, int((time.perf_counter() - external_seed_stage_started) * 1000)
        )

        ranking_config = get_agent_ranking_config()

        # Browse mode (no query/filters): keep this endpoint fast for Agents.
        # The Shopping Agent often calls `/products/search` with an empty query
        # just to fetch a first page of products; doing N+1 enrichment queries
        # can exceed upstream timeouts.
        if is_browse_mode:
            browse_internal: List[Dict[str, Any]] = []
            browse_external: List[Dict[str, Any]] = []
            for product in all_products:
                is_external_seed_product = _is_external_seed_product(product)
                if not is_external_seed_product:
                    projection = _build_agent_push_projection(
                        product,
                        checked_at=product.get("store_data_last_checked_at"),
                    )
                    if projection.get("agent_push_status") == AGENT_PUSH_STATUS_EXCLUDED:
                        continue
                if not _matches_catalog_surface(product, normalized_catalog_surface):
                    continue
                if not _passes_retrieval_profile_filter(product, query_semantic_class):
                    continue

                if not _passes_explicit_commerce_filters(
                    product,
                    in_stock_only=in_stock_only,
                    min_price=min_price,
                    max_price=max_price,
                    expected_currency=expected_price_currency,
                ):
                    continue

                product.setdefault("relevance_score", 1.0)
                product.setdefault(
                    "ranking_score", float(product.get("relevance_score", 1.0) or 1.0)
                )
                product.setdefault("ranking_features", {"mode": "browse"})
                if (
                    normalized_seed_strategy == "supplement_internal_first"
                    and merchant_id != EXTERNAL_SEED_MERCHANT_ID
                    and _is_external_seed_product(product)
                ):
                    browse_external.append(product)
                else:
                    browse_internal.append(product)

            if normalized_seed_strategy == "supplement_internal_first" and merchant_id != EXTERNAL_SEED_MERCHANT_ID:
                browse_candidates = browse_internal + browse_external
            else:
                browse_candidates = browse_internal + browse_external

            total = len(browse_candidates)
            paginated_products = browse_candidates[offset : offset + limit]
            external_count = sum(1 for p in paginated_products if _is_external_seed_product(p))
            source_breakdown = {
                "internal_count": len(paginated_products) - external_count,
                "external_seed_count": external_count,
                "stale_cache_used": any(
                    "stale" in str((p.get("query_source") or "")).lower()
                    for p in browse_candidates
                ),
                "strategy_applied": normalized_seed_strategy if allow_external_seed else "external_seed_disabled",
            }
            _push_gate_trace(
                gate_id="browse_mode",
                applied=True,
                decision="applied",
                reason="cross_merchant_browse_standard",
                cost_ms_estimate=40,
            )
            _push_gate_trace(
                gate_id="external_seed_join",
                applied=allow_external_seed,
                decision="applied" if external_count > 0 else "pass",
                reason=external_seed_inclusion_reason or external_seed_skip_reason,
                cost_ms_estimate=80,
            )
            external_seed_health["external_fill_gate_reason"] = (
                external_seed_inclusion_reason or external_seed_skip_reason
            )

            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=merchant_id or "cross_merchant_search",
            )
            latency_ms = int((time.perf_counter() - started) * 1000)
            logger.info(
                "agent_search_products.summary %s",
                json.dumps({
                    "event": "agent_search_products.summary",
                    "query": query,
                    "merchant_scope": merchant_id,
                    "merchant_ids": merchant_ids,
                    "reason_code": "ok" if paginated_products else "no_candidates",
                    "latency_ms": latency_ms,
                    "result_count": len(paginated_products),
                    "merchants_searched": len(merchants_to_search),
                    "stage_timings_ms": dict(search_stage_timings),
                    "auth_total_ms": auth_total_ms,
                    "db_pool_wait_ms": db_pool_wait_ms,
                    "fast_path": "cross_merchant_browse_standard",
                }),
            )
            _record_search_metric(
                mode="browse_standard",
                path="cross_merchant_browse_standard",
                result="ok" if paginated_products else "no_candidates",
            )

            return {
                "status": "success",
                "products": serve_search_products(paginated_products, keep_live_lookup=include_live_lookup),
                "pagination": {
                    "total_count": total,
                    "limit": limit,
                    "offset": offset,
                    "page": (offset // limit) + 1 if limit > 0 else 1,
                    "total_pages": (total + limit - 1) // limit if limit > 0 else 1,
                    "has_more": offset + limit < total,
                },
                "search_context": {
                    "merchant_id": merchant_id,
                    "merchant_ids": merchant_ids,
                    "merchants_searched": len(merchants_to_search),
                    "cross_merchant_search": merchant_id is None and not merchant_ids,
                    "catalog_surface": normalized_catalog_surface,
                },
                "filters_applied": {
                    "query": query,
                    "category": category,
                    "catalog_surface": normalized_catalog_surface,
                    "min_price": min_price,
                    "max_price": max_price,
                    "in_stock_only": in_stock_only,
                },
                "metadata": _finalize_search_metadata({
                    "source": "agent_search_products",
                    "catalog_surface": normalized_catalog_surface,
                    "query_semantic_class": query_semantic_class,
                    "semantic_retry_applied": False,
                    "semantic_retry_query": None,
                    "semantic_retry_hits": 0,
                    "reason_code": "ok" if paginated_products else "no_candidates",
                    "latency_ms": latency_ms,
                    "retrieval_mix_strategy": normalized_seed_strategy,
                    "unified_merge_pool_size": int(len(all_products)),
                    "brand_query_detected": brand_query_detected,
                    "brand_entities": brand_query_terms,
                    "brand_scope": brand_scope,
                    "brand_detection_mode": brand_detection_mode,
                    "external_seed_brand_strict_rows": int(
                        external_seed_health.get("external_seed_brand_strict_rows") or 0
                    ),
                    "external_seed_brand_relevant_rows": int(
                        external_seed_health.get("external_seed_brand_relevant_rows") or 0
                    ),
                    "external_seed_broad_fallback_used": bool(
                        external_seed_health.get("external_seed_broad_fallback_used") or False
                    ),
                    "external_seed_broad_scope_rows": int(
                        external_seed_health.get("external_seed_broad_scope_rows") or 0
                    ),
                    "search_window": {
                        "per_merchant_limit": per_merchant_limit,
                        "merchants_searched": len(merchants_to_search),
                        "candidate_pool_size": len(all_products),
                    },
                    "low_confidence": False,
                    "low_confidence_reasons": [],
                    "external_seed_cache_status": str(
                        external_seed_health.get("external_seed_skip_reason")
                        or ("cache_hit" if external_seed_health.get("external_seed_cache_hit") else "cache_miss")
                    ),
                    "external_seed_brand_strict_rows": int(
                        external_seed_health.get("external_seed_brand_strict_rows") or 0
                    ),
                    "external_seed_brand_relevant_rows": int(
                        external_seed_health.get("external_seed_brand_relevant_rows") or 0
                    ),
                    "external_seed_broad_fallback_used": bool(
                        external_seed_health.get("external_seed_broad_fallback_used") or False
                    ),
                    "external_seed_broad_scope_rows": int(
                        external_seed_health.get("external_seed_broad_scope_rows") or 0
                    ),
                    "gate_trace": gate_trace,
                    "gate_summary": _gate_summary(),
                    "source_breakdown": source_breakdown,
                    "route_health": _build_route_health(
                        primary_path_used="cross_merchant_browse_standard",
                        primary_latency_ms=latency_ms,
                        source_breakdown=source_breakdown,
                        external_seed_health=external_seed_health,
                        auth_lookup_ms=auth_lookup_ms,
                        auth_total_ms=auth_total_ms,
                        rate_limit_check_ms=rate_limit_check_ms,
                        daily_quota_check_ms=daily_quota_check_ms,
                        auth_dependency_total_ms=auth_dependency_total_ms,
                        db_pool_wait_ms=db_pool_wait_ms,
                        stage_timings_ms=search_stage_timings,
                        query_semantic_class=query_semantic_class,
                        external_fill_gate_reason=external_seed_inclusion_reason or external_seed_skip_reason,
                    ),
                    "external_seed_returned_count": external_count,
                }),
            }

        # Search mode: Apply filters, hydrate features, then compute ranking.
        ranked_candidates: List[Dict[str, Any]] = []
        external_ranked_candidates: List[Dict[str, Any]] = []
        candidates: List[Dict[str, Any]] = []
        candidate_features: List[AgentRankingFeatures] = []

        filter_stage_started = time.perf_counter()
        for product in all_products:
            is_external_seed = (
                product.get("source") == "external_seed"
                or product.get("merchant_id") == EXTERNAL_SEED_MERCHANT_ID
            )
            if not is_external_seed:
                projection = _build_agent_push_projection(
                    product,
                    checked_at=product.get("store_data_last_checked_at"),
                )
                if projection.get("agent_push_status") == AGENT_PUSH_STATUS_EXCLUDED:
                    continue
            if not _matches_catalog_surface(product, normalized_catalog_surface):
                continue
            if not _passes_retrieval_profile_filter(product, query_semantic_class):
                continue

            if not _passes_explicit_commerce_filters(
                product,
                in_stock_only=in_stock_only,
                min_price=min_price,
                max_price=max_price,
                expected_currency=expected_price_currency,
            ):
                continue

            if normalized_category:
                product_category = (
                    " ".join(
                        [
                            str(product.get("category") or ""),
                            str(product.get("product_type") or ""),
                            " ".join(product.get("tags") or []),
                        ]
                    )
                ).lower()
                if normalized_category.lower() not in product_category:
                    continue
            brand_relevant = (
                _is_brand_relevant_product(product, brand_query_terms)
                if brand_query_detected
                else True
            )
            product["_brand_relevant"] = bool(brand_relevant)

            relevance_score = 1.0
            if normalized_query:
                query_lower = normalized_query.lower()
                title = str(product.get("title") or "").lower()
                description = str(
                    product.get("description_text") or product.get("description") or ""
                ).lower()
                tags = " ".join(product.get("tags") or []).lower()
                product_type = str(product.get("product_type") or "").lower()
                if is_external_seed:
                    haystack = " ".join(
                        [
                            title,
                            description,
                            tags,
                            product_type,
                            str(product.get("external_domain") or "").lower(),
                            str(product.get("external_url") or "").lower(),
                            str(product.get("canonical_url") or "").lower(),
                            str(product.get("destination_url") or "").lower(),
                        ]
                    ).strip()
                else:
                    haystack = " ".join([title, description, tags, product_type]).strip()

                if query_lower in title:
                    relevance_score = 1.0 if query_lower == title else 0.9
                elif query_lower in description:
                    relevance_score = 0.7
                elif query_lower in tags or query_lower in product_type:
                    relevance_score = 0.75
                else:
                    query_words = query_terms or query_lower.split()
                    matches = sum(
                        1 for word in query_words if word and word in haystack
                    )
                    if matches > 0:
                        relevance_score = 0.5 + (matches / len(query_words)) * 0.3
                    else:
                        if is_external_seed:
                            relevance_score = 0.35
                        else:
                            continue
                if brand_query_detected and not brand_relevant:
                    relevance_score = max(0.0, float(relevance_score or 0.0) * 0.65)
                relevance_score = _apply_semantic_soft_penalty(
                    product=product,
                    score=relevance_score,
                    query_semantic_class=query_semantic_class,
                    normalized_query=normalized_query,
                )

                product["relevance_score"] = relevance_score
            else:
                product["relevance_score"] = 1.0

            if is_external_seed:
                platform_product_id = str(
                    product.get("product_id") or product.get("id") or ""
                )
                if not platform_product_id:
                    continue
                try:
                    product["ranking_score"] = (
                        float(product.get("relevance_score", 0.0)) * 0.8
                    )
                except Exception:
                    product["ranking_score"] = product.get("relevance_score", 0.0)
                product["ranking_features"] = {"source": "external_seed"}
                if (
                    normalized_seed_strategy == "supplement_internal_first"
                    and merchant_id != EXTERNAL_SEED_MERCHANT_ID
                ):
                    external_ranked_candidates.append(product)
                else:
                    ranked_candidates.append(product)
                continue

            platform = product.get("platform") or "unknown"
            platform_product_id = str(
                product.get("product_id") or product.get("id") or ""
            )
            if not platform_product_id:
                continue

            features = AgentRankingFeatures(
                merchant_id=product.get("merchant_id"),
                platform=platform,
                platform_product_id=platform_product_id,
                rel_semantic=relevance_score,
                rel_keyword=relevance_score,
                rel_category_match=1.0
                if normalized_category
                and normalized_category.lower()
                in (product.get("product_type") or "").lower()
                else 0.0,
            )

            candidates.append(product)
            candidate_features.append(features)
        search_stage_timings["filter_ms"] = max(
            0, int((time.perf_counter() - filter_stage_started) * 1000)
        )

        # Hydrate quality/enrichment features concurrently (bounded).
        hydrate_stage_started = time.perf_counter()
        try:
            hydrate_concurrency = int(os.getenv("AGENT_RANKING_HYDRATE_CONCURRENCY", "8"))
        except Exception:
            hydrate_concurrency = 8
        hydrate_concurrency = max(1, min(32, hydrate_concurrency))
        sem = asyncio.Semaphore(hydrate_concurrency)

        async def _hydrate_one(feats: AgentRankingFeatures) -> None:
            async with sem:
                await hydrate_quality_and_enrichment(feats)

        try:
            hydrate_timeout_s = _env_float(
                "AGENT_RANKING_HYDRATE_TIMEOUT_S",
                1.0,
                min_value=0.2,
                max_value=10.0,
            )
        except Exception:
            hydrate_timeout_s = 1.0
        if candidate_features:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*[_hydrate_one(f) for f in candidate_features]),
                    timeout=max(0.2, hydrate_timeout_s),
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "agent_search_products hydration timeout",
                    extra={
                        "event": "agent_search_products_hydration_timeout",
                        "count": len(candidate_features),
                        "timeout_s": hydrate_timeout_s,
                    },
                )
            except Exception:
                logger.debug(
                    "agent_search_products hydration failed (non-fatal)",
                    exc_info=True,
                )
        search_stage_timings["hydrate_ms"] = max(
            0, int((time.perf_counter() - hydrate_stage_started) * 1000)
        )

        rank_sort_stage_started = time.perf_counter()
        for product, features in zip(candidates, candidate_features):
            if not passes_agent_gating(features, ranking_config):
                continue
            score = compute_agent_ranking_score(features, ranking_config)
            product["ranking_score"] = score
            product["ranking_features"] = serialize_features_for_log(features, score)
            ranked_candidates.append(product)

        # Sort by ranking score (fallback to relevance when missing)
        ranked_candidates.sort(
            key=lambda p: (p.get("ranking_score") is not None, p.get("ranking_score", p.get("relevance_score", 0))),
            reverse=True,
        )
        if external_ranked_candidates:
            external_ranked_candidates.sort(
                key=lambda p: (
                    p.get("ranking_score") is not None,
                    p.get("ranking_score", p.get("relevance_score", 0)),
                ),
                reverse=True,
            )
            if normalized_seed_strategy == "supplement_internal_first":
                ranked_candidates = ranked_candidates + external_ranked_candidates
            else:
                ranked_candidates = ranked_candidates + external_ranked_candidates
                ranked_candidates.sort(
                    key=lambda p: (
                        p.get("ranking_score") is not None,
                        p.get("ranking_score", p.get("relevance_score", 0)),
                    ),
                    reverse=True,
                )
        search_stage_timings["rank_sort_ms"] = max(
            0, int((time.perf_counter() - rank_sort_stage_started) * 1000)
        )
        low_confidence = False
        low_confidence_reasons: List[str] = []
        if brand_query_detected:
            strict_brand_ranked = [
                item
                for item in ranked_candidates
                if bool(item.get("_brand_relevant"))
                or _is_brand_relevant_product(item, brand_query_terms)
            ]
            if strict_brand_ranked:
                ranked_candidates = strict_brand_ranked
                _push_gate_trace(
                    gate_id="brand_relevance_gate",
                    applied=True,
                    decision="applied",
                    reason="strict_brand_pool",
                    cost_ms_estimate=25,
                    query_class="brand_query",
                )
            else:
                low_confidence = True
                low_confidence_reasons.append("brand_strict_no_match_fallback_broad")
                _push_gate_trace(
                    gate_id="brand_relevance_gate",
                    applied=True,
                    decision="pass",
                    reason="brand_strict_no_match_fallback_broad",
                    cost_ms_estimate=25,
                    query_class="brand_query",
                )
        # Keep the brand gate and source positions intact. Apply the same
        # preference to the full eligible pool before cutting any page.
        if _external_seed_word_rank_enabled():
            rerank_external_cards(ranked_candidates, normalized_query, _is_external_seed_product)
        # Pagination
        total = len(ranked_candidates)
        paginated_products = ranked_candidates[offset : offset + limit]
        payment_context_payload = {
            "psp": psp,
            "payment_method_type": payment_method_type,
            "card_network": card_network,
            "issuer_name": issuer_name,
            "wallet_type": wallet_type,
            "installment_provider": installment_provider,
        }
        payment_context_payload = {
            key: str(value).strip()
            for key, value in payment_context_payload.items()
            if str(value or "").strip()
        }
        payment_context = PivotPaymentContext(**payment_context_payload) if payment_context_payload else None
        if payment_context_unread:
            payment_context = UNREAD_PAYMENT_CONTEXT
        paginated_products = await enrich_product_cards_with_payment_offers(
            paginated_products,
            merchant_id=merchant_id,
            payment_context=payment_context,
            market=market,
        )
        external_count = sum(1 for p in paginated_products if _is_external_seed_product(p))
        if external_count > 0 and not external_seed_inclusion_reason:
            external_seed_inclusion_reason = "ranked_pool_contains_external"
        if not external_seed_skip_reason:
            external_seed_skip_reason = str(
                external_seed_health.get("external_fill_gate_reason")
                or external_seed_health.get("external_seed_skip_reason")
                or ""
            ).strip() or None
        source_breakdown = {
            "internal_count": len(paginated_products) - external_count,
            "external_seed_count": external_count,
            "stale_cache_used": any(
                "stale" in str((p.get("query_source") or "")).lower()
                for p in ranked_candidates
            ),
            "strategy_applied": normalized_seed_strategy if allow_external_seed else "external_seed_disabled",
        }
        _push_gate_trace(
            gate_id="external_seed_join",
            applied=allow_external_seed,
            decision="applied" if external_count > 0 else "pass",
            reason=external_seed_inclusion_reason or external_seed_skip_reason,
            cost_ms_estimate=90,
        )
        external_seed_health["external_fill_gate_reason"] = (
            external_seed_inclusion_reason or external_seed_skip_reason
        )

        # Log a compact view of ranking features for top N
        log_stage_started = time.perf_counter()
        try:
            top_sample = [
                {
                    "merchant_id": p.get("merchant_id"),
                    "product_id": str(p.get("product_id") or p.get("id")),
                    "score": p.get("ranking_score"),
                    "rel": p.get("relevance_score"),
                    "cq": (p.get("ranking_features") or {}).get(
                        "quality_content_score"
                    ),
                    "mr": (p.get("ranking_features") or {}).get(
                        "quality_model_readiness"
                    ),
                }
                for p in paginated_products[:10]
            ]
            logger.info(
                "agent_search_ranking",
                extra={
                    "event": "agent_search_ranking",
                    "query": query,
                    "merchant_ids": merchants_to_search,
                    "sample": top_sample,
                },
            )
        except Exception:
            # Logging must never break the handler
            logger.debug("Failed to log agent_search_ranking sample", exc_info=True)

        # Log impression events for cross-merchant search (best-effort).
        # Previously awaited inline; that blocked the handler on a 50-row
        # execute_many INSERT against agent_product_events which dominated
        # request latency (stage_timings_ms.log_ms regularly 1.9-5.3s while
        # external_seed_ms was 0.6-1.0s - so logging was the actual hot
        # path, not search). Schedule via background_tasks so it runs after
        # the response is sent.
        try:
            events = []
            for idx, p in enumerate(paginated_products[:50]):
                feats = p.get("ranking_features") or {}
                if not isinstance(feats, dict):
                    feats = {}
                events.append(
                    {
                        "agent_id": getattr(context, "agent_id", None),
                        "session_id": getattr(context, "session_id", None),
                        "event_type": "impression",
                        "endpoint": "/agent/v1/products/search",
                        "query": query,
                        "merchant_id": p.get("merchant_id"),
                        "platform": p.get("platform"),
                        "platform_product_id": str(
                            p.get("product_id") or p.get("id") or ""
                        )
                            or None,
                        "ranking_score": p.get("ranking_score"),
                        "position": idx,
                        "quality_content_score": feats.get(
                            "quality_content_score"
                        ),
                        "quality_model_readiness": feats.get(
                            "quality_model_readiness"
                        ),
                    }
                )
            if events:
                background_tasks.add_task(log_product_events, events)
        except Exception:
            logger.debug(
                "Failed to schedule agent product events from agent_search_products",
                exc_info=True,
            )
        search_stage_timings["log_ms"] = max(
            0, int((time.perf_counter() - log_stage_started) * 1000)
        )
        
        # Record request
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=200,
            merchant_id=merchant_id or "cross_merchant_search"
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "agent_search_products.summary %s",
            json.dumps({
                "event": "agent_search_products.summary",
                "query": query,
                "merchant_scope": merchant_id,
                "merchant_ids": merchant_ids,
                "reason_code": "ok" if paginated_products else "no_candidates",
                "latency_ms": latency_ms,
                "result_count": len(paginated_products),
                "merchants_searched": len(merchants_to_search),
                "stage_timings_ms": dict(search_stage_timings),
                "auth_total_ms": auth_total_ms,
                "db_pool_wait_ms": db_pool_wait_ms,
                "fast_path": "cross_merchant_search_standard",
            }),
        )
        _record_search_metric(
            mode="search_standard",
            path="cross_merchant_search_standard",
            result="ok" if paginated_products else "no_candidates",
        )
        
        return {
            "status": "success",
            "products": serve_search_products(paginated_products, keep_live_lookup=include_live_lookup),
            "pagination": {
                "total_count": total,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1 if limit > 0 else 1,
                "total_pages": (total + limit - 1) // limit if limit > 0 else 1,
                "has_more": offset + limit < total
            },
            "search_context": {
                "merchant_id": merchant_id,
                "merchant_ids": merchant_ids,
                "merchants_searched": len(merchants_to_search),
                "cross_merchant_search": merchant_id is None and not merchant_ids,
                "catalog_surface": normalized_catalog_surface,
            },
            "filters_applied": {
                "query": query,
                "category": category,
                "catalog_surface": normalized_catalog_surface,
                "min_price": min_price,
                "max_price": max_price,
                "in_stock_only": in_stock_only
            },
            "metadata": _finalize_search_metadata({
                "source": "agent_search_products",
                "catalog_surface": normalized_catalog_surface,
                "query_semantic_class": query_semantic_class,
                "semantic_retry_applied": False,
                "semantic_retry_query": None,
                "semantic_retry_hits": 0,
                "reason_code": "ok" if paginated_products else "no_candidates",
                "latency_ms": latency_ms,
                "retrieval_mix_strategy": normalized_seed_strategy,
                "unified_merge_pool_size": int(len(ranked_candidates)),
                "brand_query_detected": brand_query_detected,
                "brand_entities": brand_query_terms,
                "brand_scope": brand_scope,
                "brand_detection_mode": brand_detection_mode,
                "merchant_scope_override_reason": merchant_scope_override_reason,
                "search_all_merchants_requested": requested_search_all_merchants,
                "external_seed_only_requested": requested_external_seed_only,
                "search_window": {
                    "per_merchant_limit": per_merchant_limit,
                    "merchants_searched": len(merchants_to_search),
                    "candidate_pool_size": len(all_products),
                },
                "external_seed_inclusion_reason": external_seed_inclusion_reason,
                "external_seed_skip_reason": external_seed_skip_reason,
                "external_seed_brand_strict_rows": int(
                    external_seed_health.get("external_seed_brand_strict_rows") or 0
                ),
                "external_seed_brand_relevant_rows": int(
                    external_seed_health.get("external_seed_brand_relevant_rows") or 0
                ),
                "external_seed_broad_fallback_used": bool(
                    external_seed_health.get("external_seed_broad_fallback_used") or False
                ),
                "external_seed_broad_scope_rows": int(
                    external_seed_health.get("external_seed_broad_scope_rows") or 0
                ),
                "low_confidence": low_confidence,
                "low_confidence_reasons": low_confidence_reasons,
                "external_seed_cache_status": str(
                    external_seed_health.get("external_seed_skip_reason")
                    or ("cache_hit" if external_seed_health.get("external_seed_cache_hit") else "cache_miss")
                ),
                "external_seed_brand_strict_rows": int(
                    external_seed_health.get("external_seed_brand_strict_rows") or 0
                ),
                "external_seed_brand_relevant_rows": int(
                    external_seed_health.get("external_seed_brand_relevant_rows") or 0
                ),
                "external_seed_broad_fallback_used": bool(
                    external_seed_health.get("external_seed_broad_fallback_used") or False
                ),
                "external_seed_broad_scope_rows": int(
                    external_seed_health.get("external_seed_broad_scope_rows") or 0
                ),
                "gate_trace": gate_trace,
                "gate_summary": _gate_summary(),
                "source_breakdown": source_breakdown,
                "route_health": _build_route_health(
                    primary_path_used="cross_merchant_search_standard",
                    primary_latency_ms=latency_ms,
                    source_breakdown=source_breakdown,
                    external_seed_health=external_seed_health,
                    auth_lookup_ms=auth_lookup_ms,
                    auth_total_ms=auth_total_ms,
                    rate_limit_check_ms=rate_limit_check_ms,
                    daily_quota_check_ms=daily_quota_check_ms,
                    auth_dependency_total_ms=auth_dependency_total_ms,
                    db_pool_wait_ms=db_pool_wait_ms,
                    stage_timings_ms=search_stage_timings,
                    query_semantic_class=query_semantic_class,
                    external_fill_gate_reason=external_seed_inclusion_reason or external_seed_skip_reason,
                ),
                "external_seed_returned_count": external_count,
            }),
        }
        
    except HTTPException:
        raise
    except Exception as e:
        reason_code = _classify_db_reason_code(e)
        latency_ms = int((time.perf_counter() - started) * 1000)
        error_text = str(e or "").strip()
        logger.exception(
            "Agent product search error: %s",
            (error_text[:300] if error_text else type(e).__name__),
            extra={
                "event": "agent_search_products.failed",
                "query": query,
                "merchant_scope": merchant_id,
                "merchant_ids": merchant_ids,
                "latency_ms": latency_ms,
                "reason_code": reason_code,
                "error_type": type(e).__name__,
            },
        )
        await log_agent_request(
            context=context,
            status_code=500,
            merchant_id=merchant_id,
            error_message=str(e)
        )
        _record_search_metric(
            mode="search_standard",
            path="cross_merchant_search_standard",
            result="error",
        )
        raise HTTPException(status_code=500, detail="Search failed")


@router.get("/beauty/products/search")
async def agent_search_products_beauty(
    req: Request,
    background_tasks: BackgroundTasks,
    merchant_id: Optional[str] = None,
    merchant_ids: Optional[List[str]] = Query(None, description="List of merchant IDs to search"),
    search_all_merchants: bool = Query(
        default=False,
        description="Opt-in cross-merchant search (requires explicit intent to avoid irrelevant results)",
    ),
    query: Optional[str] = None,
    category: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    in_stock_only: bool = True,
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0),
    allow_external_seed: bool = Query(default=True),
    allow_stale_cache: bool = Query(default=True),
    external_seed_strategy: str = Query(default="legacy"),
    fast_mode: bool = Query(default=False),
    market: Optional[str] = Query(default=None),
    serving_market: Optional[str] = Query(default=None, description="The BUYER's market (ISO-2); `market` stays the storage partition."),
    psp: Optional[str] = Query(default=None),
    payment_method_type: Optional[str] = Query(default=None),
    card_network: Optional[str] = Query(default=None),
    issuer_name: Optional[str] = Query(default=None),
    wallet_type: Optional[str] = Query(default=None),
    installment_provider: Optional[str] = Query(default=None),
    context: AgentContext = Depends(get_agent_context),
):
    """
    Beauty-only alias for agent product search.
    Forces catalog_surface=beauty while preserving existing search behavior.

    Behind AGENT_BEAUTY_SEARCH_VIA_GATEWAY this is served by the gateway's implementation of the
    same search (ADR-021: one external door) -- see services/agent_search_gateway_proxy.py.
    Off (the default), nothing below the local call changes.
    """
    in_stock_filter_explicit = (
        "in_stock_only" in req.query_params
        or "inStockOnly" in req.query_params
    )
    in_stock_only = bool(in_stock_only and in_stock_filter_explicit)
    proxy_on, _proxy_reason = agent_search_gateway_proxy.enabled_for(
        getattr(context, "agent_id", None), req.headers,
    )
    if _proxy_reason == "already_proxied":
        return JSONResponse(
            status_code=400,
            content={"status": "error", "error": {"code": "gateway_search_proxy_loop", "reason": "untrusted_proxy_hop"}},
        )
    if proxy_on:
        if limit > 100 or offset % limit != 0:
            return JSONResponse(
                status_code=422,
                content={"status": "error", "error": {"code": "gateway_pagination_unsupported"}},
            )
        # The public gateway search door does not enforce this backend's per-agent merchant ACL.
        # Until it can carry a trusted scope, fail closed for restricted agents.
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
        proxy_started = time.perf_counter()
        gateway_body, why, gateway_status, gateway_error = await agent_search_gateway_proxy.search(
            base_url=_app_settings.pivota_agent_internal_url,
            query_items=list(req.query_params.multi_items()),
            headers=req.headers,
        )
        if gateway_body is not None:
            envelope = agent_search_gateway_proxy.to_backend_envelope(
                gateway_body,
                limit=limit,
                offset=offset,
                query=query,
                category=category,
                min_price=min_price,
                max_price=max_price,
                in_stock_only=in_stock_only,
                merchant_id=merchant_id,
                merchant_ids=merchant_ids,
            )
            # The same per-caller request log and search metric the local path records, so usage
            # accounting is unchanged -- under its own metric path, so proxied traffic is countable.
            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=merchant_id or "cross_merchant_search",
            )
            try:
                record_catalog_search(
                    mode="search_standard",
                    path="gateway_proxy",
                    result="ok" if envelope["products"] else "no_candidates",
                    duration_seconds=max(0.0, time.perf_counter() - proxy_started),
                )
            except Exception:
                pass
            return envelope
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=gateway_status,
            merchant_id=merchant_id or "cross_merchant_search",
        )
        try:
            record_catalog_search(
                mode="search_standard",
                path="gateway_proxy",
                result="error",
                duration_seconds=max(0.0, time.perf_counter() - proxy_started),
            )
        except Exception:
            pass
        return JSONResponse(
            status_code=gateway_status,
            content=agent_search_gateway_proxy.error_content(why, gateway_error),
        )
    return await agent_search_products(
        req=req,
        background_tasks=background_tasks,
        merchant_id=merchant_id,
        merchant_ids=merchant_ids,
        search_all_merchants=search_all_merchants,
        query=query,
        category=category,
        catalog_surface=CATALOG_SURFACE_BEAUTY,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        in_stock_filter_explicit=in_stock_filter_explicit,
        limit=limit,
        offset=offset,
        allow_external_seed=allow_external_seed,
        external_seed_only=direct_call_external_seed_only(
            caller="beauty_products_search", background_tasks=background_tasks, context=context,
            merchant_id=merchant_id, merchant_ids=merchant_ids, search_all_merchants=search_all_merchants,
        ),
        allow_stale_cache=allow_stale_cache,
        external_seed_strategy=external_seed_strategy,
        fast_mode=fast_mode,
        market=market,
        serving_market=serving_market,
        psp=psp,
        payment_method_type=payment_method_type,
        card_network=card_network,
        issuer_name=issuer_name,
        wallet_type=wallet_type,
        installment_provider=installment_provider,
        context=context,
    )


@router.get("/products/resolve")
async def agent_resolve_products(
    req: Request,
    merchant_id: Optional[str] = Query(None, description="Optional merchant scope"),
    product_id: Optional[str] = Query(None, description="Product id / canonical ref / PDP URL"),
    sku_id: Optional[str] = Query(None, description="SKU / variant id"),
    query: Optional[str] = Query(None, description="Fallback free-text query"),
    limit: int = Query(default=10, le=50),
    context: AgentContext = Depends(get_agent_context),
):
    """
    Resolve a stable product reference for PDP flows.

    Resolution order:
    1) products_cache exact aliases (product_id / sku_id)
    2) scoped / global agent search fallback
    3) canonical product_group mapping (when available)
    """
    started = time.perf_counter()

    if merchant_id and not context.can_access_merchant(merchant_id):
        raise HTTPException(status_code=403, detail="Not authorized for this merchant")

    product_aliases = _expand_product_ref_aliases(product_id)
    sku_aliases = _expand_product_ref_aliases(sku_id)
    query_text = str(query or "").strip()
    if not product_aliases and not sku_aliases and not query_text:
        raise HTTPException(
            status_code=400,
            detail="At least one of product_id, sku_id, or query is required",
        )

    sources: List[Dict[str, Any]] = []
    has_identifier_input = bool(product_aliases or sku_aliases)
    resolve_exact_pid_timeout_s = _env_float(
        "AGENT_RESOLVE_EXACT_PID_TIMEOUT_S",
        0.9,
        min_value=0.1,
        max_value=6.0,
    )
    resolve_exact_sku_timeout_s = _env_float(
        "AGENT_RESOLVE_EXACT_SKU_TIMEOUT_S",
        1.1,
        min_value=0.1,
        max_value=6.0,
    )
    resolve_alias_pid_timeout_s = _env_float(
        "AGENT_RESOLVE_ALIAS_PID_TIMEOUT_S",
        1.0,
        min_value=0.1,
        max_value=6.0,
    )
    resolve_alias_sku_scan_timeout_s = _env_float(
        "AGENT_RESOLVE_ALIAS_SKU_SCAN_TIMEOUT_S",
        0.7,
        min_value=0.1,
        max_value=6.0,
    )
    resolve_group_timeout_s = _env_float(
        "AGENT_RESOLVE_GROUP_TIMEOUT_S",
        1.0,
        min_value=0.1,
        max_value=6.0,
    )
    resolve_enable_sku_text_scan = _env_bool(
        "AGENT_RESOLVE_ENABLE_SKU_TEXT_SCAN",
        False,
    )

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
    ) -> None:
        row: Dict[str, Any] = {
            "source": source,
            "status": status,
            "reason_code": reason_code,
            "reason": _public_reason_code(reason_code),
            "ok": status == "ok",
            "latency_ms": int((time.perf_counter() - source_started) * 1000),
        }
        if row_count is not None:
            row["row_count"] = int(row_count)
        if error:
            row["error"] = str(error)[:500]
        if query:
            row["query"] = query
        sources.append(row)

    candidates_by_key: Dict[str, Dict[str, Any]] = {}

    def _add_candidate(
        *,
        merchant: Optional[str],
        platform: Optional[str],
        platform_product_id: Optional[str],
        title: Optional[str],
        source: str,
        score: float,
    ) -> None:
        mid = str(merchant or "").strip()
        pid = str(platform_product_id or "").strip()
        plat = str(platform or "").strip().lower() or "unknown"
        if not mid or not pid:
            return
        key = f"{mid}:{plat}:{pid}"
        current = candidates_by_key.get(key)
        payload = {
            "merchant_id": mid,
            "platform": plat,
            "product_id": pid,
            "title": str(title or "").strip() or None,
            "source": source,
            "score": float(score),
        }
        if not current or float(payload["score"]) > float(current.get("score", 0)):
            candidates_by_key[key] = payload

    def _ingest_cache_rows(rows: List[Any], source_name: str, score: float) -> None:
        for row in rows:
            row_data = _row_as_dict(row)
            if not row_data:
                continue
            pdata = row_data.get("product_data")
            if isinstance(pdata, str):
                try:
                    pdata = json.loads(pdata)
                except Exception:
                    pdata = None
            if not isinstance(pdata, dict):
                continue
            if _sx_excluded is not None and _sx_excluded(
                row_data.get("merchant_id"), _seller_exclusion.product_brand(pdata)
            ):
                # ADR-033 P4: an excluded connected merchant's product is no candidate
                _seller_exclusion._count("hidden", surface="agent_products_resolve")
                continue
            _add_candidate(
                merchant=row_data.get("merchant_id"),
                platform=row_data.get("platform"),
                platform_product_id=(
                    pdata.get("id")
                    or pdata.get("product_id")
                    or row_data.get("platform_product_id")
                ),
                title=pdata.get("title") or pdata.get("name"),
                source=source_name,
                score=score,
            )

    # ADR-033 P4: the connected-merchant predicate, read once for this request (None with SELLER_EXCLUSION off or
    # nothing excluded); the catalog lookups below carry the product mark instead.
    _sx_excluded = await _seller_exclusion.connected_filter(surface="agent_products_resolve")

    # Source 1: exact lookup first (primary/unique-key oriented).
    cache_exact_started = time.perf_counter()
    exact_cache_rows: List[Dict[str, Any]] = []
    try:
        if product_aliases:
            rows = await asyncio.wait_for(
                database.fetch_all(
                    """
                    SELECT merchant_id, platform, platform_product_id, product_data
                    FROM products_cache
                    WHERE (expires_at IS NULL OR expires_at > NOW())
                      AND (CAST(:merchant_id AS TEXT) IS NULL OR merchant_id = CAST(:merchant_id AS TEXT))
                      AND platform_product_id = ANY(:pid_aliases)
                    ORDER BY cached_at DESC
                    LIMIT 80
                    """,
                    {
                        "merchant_id": merchant_id,
                        "pid_aliases": product_aliases,
                    },
                ),
                timeout=resolve_exact_pid_timeout_s,
            )
            exact_cache_rows.extend([dict(r) for r in (rows or [])])

        if sku_aliases and not exact_cache_rows:
            rows = await asyncio.wait_for(
                database.fetch_all(
                    """
                    SELECT merchant_id, platform, platform_product_id, product_data
                    FROM products_cache
                    WHERE (expires_at IS NULL OR expires_at > NOW())
                      AND (CAST(:merchant_id AS TEXT) IS NULL OR merchant_id = CAST(:merchant_id AS TEXT))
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
                      )
                    ORDER BY cached_at DESC
                    LIMIT 80
                    """,
                    {
                        "merchant_id": merchant_id,
                        "sku_aliases": sku_aliases,
                    },
                ),
                timeout=resolve_exact_sku_timeout_s,
            )
            exact_cache_rows.extend([dict(r) for r in (rows or [])])

        _ingest_cache_rows(exact_cache_rows, "products_cache_exact", 1.0)
        _record_source(
            source="products_cache_exact",
            status="ok" if exact_cache_rows else "empty",
            reason_code="ok" if exact_cache_rows else "no_candidates",
            source_started=cache_exact_started,
            row_count=len(exact_cache_rows),
            query="products_cache_exact",
        )
    except Exception as e:
        _record_source(
            source="products_cache_exact",
            status="error",
            reason_code=_classify_db_reason_code(e),
            source_started=cache_exact_started,
            error=type(e).__name__,
            query="products_cache_exact",
        )

    # Source 2: alias/JSON fallback when exact lookup misses.
    cache_alias_started = time.perf_counter()
    try:
        cache_rows: List[Dict[str, Any]] = []
        cache_alias_scan_skipped = False
        if has_identifier_input and not candidates_by_key and product_aliases:
            rows = await asyncio.wait_for(
                database.fetch_all(
                    """
                    SELECT merchant_id, platform, platform_product_id, product_data
                    FROM products_cache
                    WHERE (expires_at IS NULL OR expires_at > NOW())
                      AND (CAST(:merchant_id AS TEXT) IS NULL OR merchant_id = CAST(:merchant_id AS TEXT))
                      AND (
                        platform_product_id = ANY(:pid_aliases)
                        OR product_data->>'id' = ANY(:pid_aliases)
                        OR product_data->>'product_id' = ANY(:pid_aliases)
                      )
                    ORDER BY cached_at DESC
                    LIMIT 120
                    """,
                    {
                        "merchant_id": merchant_id,
                        "pid_aliases": product_aliases,
                    },
                ),
                timeout=resolve_alias_pid_timeout_s,
            )
            cache_rows.extend([dict(r) for r in (rows or [])])

        if has_identifier_input and not candidates_by_key and sku_aliases and not cache_rows:
            if resolve_enable_sku_text_scan:
                where_parts: List[str] = []
                params: Dict[str, Any] = {"merchant_id": merchant_id}
                for idx, sku_alias in enumerate(sku_aliases[:8]):
                    key = f"sku_like_{idx}"
                    params[key] = f"%{str(sku_alias).lower()}%"
                    where_parts.append(f"LOWER(CAST(product_data AS TEXT)) LIKE :{key}")
                rows = await asyncio.wait_for(
                    database.fetch_all(
                        f"""
                        SELECT merchant_id, platform, platform_product_id, product_data
                        FROM products_cache
                        WHERE (expires_at IS NULL OR expires_at > NOW())
                          AND (CAST(:merchant_id AS TEXT) IS NULL OR merchant_id = CAST(:merchant_id AS TEXT))
                          AND ({' OR '.join(where_parts)})
                        ORDER BY cached_at DESC
                        LIMIT 120
                        """,
                        params,
                    ),
                    timeout=resolve_alias_sku_scan_timeout_s,
                )
                cache_rows.extend([dict(r) for r in (rows or [])])
            else:
                cache_alias_scan_skipped = True

        _ingest_cache_rows(cache_rows, "products_cache_alias", 0.95)
        cache_status = "ok" if cache_rows else "skipped" if cache_alias_scan_skipped else "empty"
        cache_reason_code = "ok" if cache_rows else "skipped_sku_text_scan_disabled" if cache_alias_scan_skipped else "no_candidates"
        _record_source(
            source="products_cache",
            status=cache_status,
            reason_code=cache_reason_code,
            source_started=cache_alias_started,
            row_count=len(cache_rows),
            query="products_cache_by_alias",
        )
    except Exception as e:
        _record_source(
            source="products_cache",
            status="error",
            reason_code=_classify_db_reason_code(e),
            source_started=cache_alias_started,
            error=type(e).__name__,
            query="products_cache_by_alias",
        )

    # Source 1c: the CATALOG lanes.
    #
    # products_cache above is a merchant-sync cache. The external_referral cohort
    # is never written to it -- measured 2026-09-16: ZERO products_cache rows for
    # merch_obs_88382424262f3e0f, whose catalog_skus rows carry the real Shopify
    # variant ids. So resolve answered NO_CANDIDATES for every referral row, for
    # every caller, by construction: the identity exists, in a table this endpoint
    # never read. A partner hit it resolving a variant id they had just resolved
    # successfully against the merchant's own storefront.
    #
    # Coverage this reaches (prod, serving-eligible): 17,447 catalog_skus rows with
    # a non-empty source_variant_id across 9,108 distinct products.
    #
    # BOTH axes are restored, because a caller blocked on product_id is as stuck as
    # one blocked on sku_id, and they are one defect: resolve read only the cache.
    #
    # The emitted platform_product_id is `source_product_id` and that is load-bearing,
    # not a guess: the canonical-mapping lookup below joins
    # product_group_members.platform_product_id, and every one of the 15,588 rows in
    # that table stores source_product_id (zero carry a sig_/ext:/ck_ shape). Emitting
    # the signature or the product_key here would resolve the candidate and then
    # silently lose canonical_ref.
    # Gated on `not candidates_by_key`, matching the alias lane and the search
    # fallback below. Gating on `exact_cache_rows` alone ran this lane even when the
    # ALIAS lane had already resolved, and its score 1.0 then overwrote that
    # candidate's source -- two extra round-trips on a request that was already done.
    if not candidates_by_key and (sku_aliases or product_aliases):
        catalog_started = time.perf_counter()
        catalog_rows: List[Dict[str, Any]] = []
        try:
            if sku_aliases:
                rows = await asyncio.wait_for(
                    database.fetch_all(
                        f"""
                        SELECT cp.source_product_id AS platform_product_id,
                               cs.merchant_id,
                               cs.platform,
                               cp.title
                        FROM catalog_skus cs
                        JOIN catalog_products cp ON cp.product_key = cs.product_key
                        WHERE (CAST(:merchant_id AS TEXT) IS NULL OR cs.merchant_id = CAST(:merchant_id AS TEXT))
                          AND (cs.source_variant_id = ANY(:sku_aliases) OR cs.sku = ANY(:sku_aliases))
                          AND COALESCE(cp.source_product_id, '') <> ''
                          -- Suppressed/tombstoned rows are refused by every serving
                          -- path, so resolving one hands the caller an id that
                          -- get_product and get_offers will both decline.
                          AND cs.suppressed_at IS NULL
                          AND cp.suppressed_at IS NULL{_seller_exclusion.product_exclusion_clause("cp")}
                        ORDER BY cp.product_key
                        LIMIT 80
                        """,
                        {"merchant_id": merchant_id, "sku_aliases": sku_aliases},
                    ),
                    timeout=resolve_exact_sku_timeout_s,
                )
                catalog_rows.extend([dict(r) for r in (rows or [])])

            if product_aliases and not catalog_rows:
                rows = await asyncio.wait_for(
                    database.fetch_all(
                        f"""
                        SELECT cp.source_product_id AS platform_product_id,
                               cp.merchant_id,
                               cp.platform,
                               cp.title
                        FROM catalog_products cp
                        WHERE (CAST(:merchant_id AS TEXT) IS NULL OR cp.merchant_id = CAST(:merchant_id AS TEXT))
                          AND (cp.pivota_signature_id = ANY(:pid_aliases)
                               OR cp.source_product_id = ANY(:pid_aliases)
                               OR cp.content_key = ANY(:pid_aliases)
                               OR cp.product_key = ANY(:pid_aliases))
                          AND COALESCE(cp.source_product_id, '') <> ''
                          AND cp.suppressed_at IS NULL{_seller_exclusion.product_exclusion_clause("cp")}
                        ORDER BY cp.product_key
                        LIMIT 80
                        """,
                        {"merchant_id": merchant_id, "pid_aliases": product_aliases},
                    ),
                    timeout=resolve_exact_pid_timeout_s,
                )
                catalog_rows.extend([dict(r) for r in (rows or [])])

            for row_data in catalog_rows:
                _add_candidate(
                    merchant=row_data.get("merchant_id"),
                    platform=row_data.get("platform"),
                    platform_product_id=row_data.get("platform_product_id"),
                    title=row_data.get("title"),
                    source="catalog_identity_exact",
                    score=1.0,
                )
            _record_source(
                source="catalog_identity_exact",
                status="ok" if catalog_rows else "empty",
                reason_code="ok" if catalog_rows else "no_candidates",
                source_started=catalog_started,
                row_count=len(catalog_rows),
                query="catalog_skus_and_products_by_identity",
            )
        # NO asyncio.TimeoutError branch. The cache lanes route that same exception
        # through `_classify_db_reason_code`, which calls it what it is -- a database
        # query timeout. Reporting `upstream_timeout` here made the response's
        # top-level reason `UPSTREAM_TIMEOUT` / `search_timeout`, because the
        # `search_timed_out` check below matches on exactly that string. A caller
        # would have been told the SEARCH timed out when search never ran.
        except Exception as e:  # noqa: BLE001
            # Never costs the turn: the search fallback below still runs, exactly as
            # it does when the cache lanes fail.
            _record_source(
                source="catalog_identity_exact",
                status="error",
                reason_code=_classify_db_reason_code(e),
                source_started=catalog_started,
                error=type(e).__name__,
                query="catalog_skus_and_products_by_identity",
            )

    # Source 2/3: scoped/global search fallback.
    search_query = query_text or (product_aliases[0] if product_aliases else sku_aliases[0] if sku_aliases else "")
    search_timeout_s = 4.0
    try:
        search_timeout_s = _env_float(
            "AGENT_RESOLVE_SEARCH_TIMEOUT_S",
            1.2,
            min_value=0.4,
            max_value=8.0,
        )
    except Exception:
        search_timeout_s = 1.2

    should_try_global = (
        not merchant_id
        or (not product_aliases and not sku_aliases and bool(query_text))
    )

    seed_failure: Dict[str, Any] = {}
    if search_query and not candidates_by_key:
        async def _resolve_with_search(*, scoped_merchant: Optional[str], source_name: str) -> bool:
            search_started = time.perf_counter()
            search_background_tasks = BackgroundTasks()
            try:
                result = await asyncio.wait_for(
                    agent_search_products(
                        req=req,
                        background_tasks=search_background_tasks,
                        merchant_id=scoped_merchant,
                        merchant_ids=None,
                        search_all_merchants=(scoped_merchant is None),
                        query=search_query,
                        category=None,
                        catalog_surface=None,
                        min_price=None,
                        max_price=None,
                        in_stock_only=True,
                        in_stock_filter_explicit=True,
                        limit=max(20, min(80, limit * 3)),
                        offset=0,
                        allow_external_seed=True,
                        external_seed_only=direct_call_external_seed_only(
                            caller="products_resolve", background_tasks=search_background_tasks, context=context,
                            merchant_id=scoped_merchant, merchant_ids=None,
                            search_all_merchants=(scoped_merchant is None),
                        ),
                        allow_stale_cache=True,
                        external_seed_strategy="legacy",
                        fast_mode=False,
                        # This lookup names no market (#2848: passed as None, never a Query default object; the
                        # search's own defaults are None too) and reads no payment context: every payment field
                        # was a Query object's text, kept as UNREAD_PAYMENT_CONTEXT until its flag is on.
                        market=None,
                        serving_market=None,
                        payment_context_unread=direct_call_payment_context_unread(),
                        context=context,
                        seed_caller_deadline=search_started + search_timeout_s,
                    ),
                    timeout=search_timeout_s,
                )
                products = (result or {}).get("products") if isinstance(result, dict) else []
                for p in products or []:
                    if not isinstance(p, dict):
                        continue
                    _add_candidate(
                        merchant=p.get("merchant_id") or scoped_merchant,
                        platform=p.get("platform"),
                        platform_product_id=(p.get("product_id") or p.get("id")),
                        title=p.get("title") or p.get("name"),
                        source=source_name,
                        score=0.75,
                    )
                metadata = result.get("metadata") if isinstance(result, dict) else None
                status, reason_code = ("ok", "ok") if products else ("empty", "no_candidates")
                if isinstance(metadata, dict) and metadata.get("external_seed_incomplete") is True:
                    # A guarded failure is terminal. Keep verified candidates
                    # without turning a failed lookup into a global retry.
                    seed_failure.update({key: metadata[key] for key in (
                        "external_seed_incomplete", "external_seed_skip_reason", "external_seed_budget_reason",
                        "external_seed_query_timeout",
                    ) if key in metadata})
                    status = "error"
                    reason_code = "upstream_timeout" if seed_failure.get("external_seed_query_timeout") else "upstream_error"
                _record_source(
                    source=source_name,
                    status=status,
                    reason_code=reason_code,
                    source_started=search_started,
                    row_count=len(products or []),
                    query="agent_search_products",
                )
                return bool(products)
            except asyncio.TimeoutError:
                _record_source(
                    source=source_name,
                    status="error",
                    reason_code="upstream_timeout",
                    source_started=search_started,
                    error="TimeoutError",
                    query="agent_search_products",
                )
                return False
            except Exception as e:
                reason_code = "upstream_timeout" if "timeout" in str(e).lower() else "upstream_error"
                _record_source(
                    source=source_name,
                    status="error",
                    reason_code=reason_code,
                    source_started=search_started,
                    error=type(e).__name__,
                    query="agent_search_products",
                )
                return False

        if merchant_id:
            _ = await _resolve_with_search(scoped_merchant=merchant_id, source_name="agent_search_scoped")
        if should_try_global and not candidates_by_key and not seed_failure:
            _ = await _resolve_with_search(scoped_merchant=None, source_name="agent_search_global")

    candidates = sorted(
        candidates_by_key.values(),
        key=lambda it: float(it.get("score") or 0),
        reverse=True,
    )

    # Canonical mapping via product groups. ADR-009 ratified decision 1
    # (no-fallback): canonical_ref comes from product_group_members or is
    # ABSENT, so this lookup runs even when the exact-identifier fast path
    # already produced candidates — skipping it (the former
    # `skipped_fast_path` branch) was only tolerable while the merchant-scoped
    # `pc:` substitute papered over the gap; now it would misreport grouped
    # products as `no_canonical_identity`.
    canonical_group_id: Optional[str] = None
    canonical_ref: Optional[str] = None
    canonical_product: Optional[Dict[str, Any]] = None
    group_started = time.perf_counter()
    try:
        candidate_product_ids = [str(c.get("product_id") or "").strip() for c in candidates if c.get("product_id")]
        candidate_product_ids = list(dict.fromkeys([c for c in candidate_product_ids if c]))[:200]
        if candidate_product_ids:
            rows = await asyncio.wait_for(
                database.fetch_all(
                    """
                    SELECT product_group_id, merchant_id, platform, platform_product_id, is_primary
                    FROM product_group_members
                    WHERE platform_product_id = ANY(:pids)
                    ORDER BY is_primary DESC, merchant_id ASC
                    LIMIT 200
                    """,
                    {"pids": candidate_product_ids},
                ),
                timeout=resolve_group_timeout_s,
            )
            if rows:
                first = dict(rows[0])
                canonical_group_id = str(first.get("product_group_id") or "").strip() or None
                if canonical_group_id:
                    primary = None
                    for r in rows:
                        rd = dict(r)
                        if str(rd.get("product_group_id") or "") != canonical_group_id:
                            continue
                        # ADR-033 P4: a member of an excluded connected merchant is never the canonical pointer
                        # (the group's other members, else the top candidate, which is already filtered). A member
                        # row carries no brand: a record for every brand of the merchant covers it.
                        if _sx_excluded is not None and _sx_excluded(rd.get("merchant_id"), None):
                            _seller_exclusion._count("hidden", surface="agent_products_resolve_group")
                            continue
                        if bool(rd.get("is_primary")):
                            primary = rd
                            break
                        if primary is None:
                            primary = rd
                    if primary:
                        canonical_product = {
                            "merchant_id": primary.get("merchant_id"),
                            "platform": primary.get("platform"),
                            "product_id": primary.get("platform_product_id"),
                            "product_group_id": canonical_group_id,
                        }
                        canonical_ref = f"pg:{canonical_group_id}"
            _record_source(
                source="product_group_members",
                status="ok" if rows else "empty",
                reason_code="ok" if rows else "no_candidates",
                source_started=group_started,
                row_count=len(rows or []),
                query="product_group_members_by_pid",
            )
        else:
            _record_source(
                source="product_group_members",
                status="empty",
                reason_code="no_candidates",
                source_started=group_started,
                row_count=0,
                query="product_group_members_by_pid",
            )
    except Exception as e:
        _record_source(
            source="product_group_members",
            status="error",
            reason_code=_classify_db_reason_code(e),
            source_started=group_started,
            error=type(e).__name__,
            query="product_group_members_by_pid",
        )

    # ADR-009 ratified decision 1 (no-fallback): canonical_ref is `pg:…` or
    # ABSENT (honest `no_canonical_identity`), never a merchant-scoped
    # `pc:{merchant}:{platform}:{pid}` substitute. Singleton pg minting
    # (services.product_group_autogrouper.ensure_singleton_group_membership)
    # makes pg total for every content_key'd product; a candidate with no pg
    # has no canonical identity yet. canonical_product stays a best-effort
    # merchant-level pointer — it carries no canonical identity claim.
    if canonical_product is None and candidates:
        top = candidates[0]
        canonical_product = {
            "merchant_id": top.get("merchant_id"),
            "platform": top.get("platform"),
            "product_id": top.get("product_id"),
            "product_group_id": canonical_group_id,
        }

    candidates = candidates[:limit]
    failure_breakdown = {
        str(s.get("source")): str(s.get("reason_code"))
        for s in sources
        if str(s.get("status")) == "error"
    }
    resolved = bool(candidates)
    cache_failed = any(
        str(s.get("status")) == "error" and str(s.get("source")).startswith("products_cache")
        for s in sources
    )
    search_timed_out = any(str(s.get("reason_code")) == "upstream_timeout" for s in sources)
    first_error_detail = next(
        (str(s.get("reason_code")) for s in sources if str(s.get("status")) == "error"),
        None,
    )
    if resolved:
        reason_code = "OK"
        reason = "resolved"
    elif cache_failed:
        reason_code = "DB_ERROR"
        reason = "products_cache_failed"
    elif search_timed_out:
        reason_code = "UPSTREAM_TIMEOUT"
        reason = "search_timeout"
    elif first_error_detail:
        reason_code = _public_reason_code(first_error_detail)
        reason = "resolution_failed"
    else:
        reason_code = "NO_CANDIDATES"
        reason = "no_candidates"
    latency_ms = int((time.perf_counter() - started) * 1000)

    logger.info(
        "agent_products_resolve",
        extra={
            "event": "agent_products_resolve",
            "query": search_query,
            "merchant_scope": merchant_id,
            "latency_ms": latency_ms,
            "reason_code": reason_code,
            "candidate_count": len(candidates),
            "canonical_ref": canonical_ref,
            "resolved": resolved,
        },
    )

    return {
        "status": "success",
        "resolved": resolved,
        "reason": reason,
        "reason_code": reason_code,
        "input": {
            "merchant_id": merchant_id,
            "product_id": product_id,
            "sku_id": sku_id,
            "query": query_text or None,
        },
        "canonical_ref": canonical_ref,
        # ADR-009 decision 1: observable honest-absent state. `resolved` when
        # the ref keyed on a product_group_id; `no_canonical_identity` when no
        # candidate carries a pg yet (store-less / thin, pg-NULL) — an
        # explicit reason, NOT a silent merchant-scoped `pc:` substitution.
        "canonical_identity_status": (
            "resolved" if canonical_ref else "no_canonical_identity"
        ),
        "canonical_product_group_id": canonical_group_id,
        "canonical_product": canonical_product,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "metadata": {
            "source": "agent_products_resolve",
            **seed_failure,
            "reason_code": reason_code,
            "reason": reason,
            "latency_ms": latency_ms,
            "sources": sources,
            "failure_breakdown": failure_breakdown,
        },
    }


# ============================================================================
# 产品归一 / Product Groups (multi-seller offers)
# ============================================================================

@router.get("/product-groups/resolve")
async def agent_resolve_product_group(
    merchant_id: str = Query(..., description="Anchor merchant ID"),
    product_id: str = Query(..., description="Merchant-scoped platform product_id (platform_product_id)"),
    platform: Optional[str] = Query(None, description="Optional platform filter (shopify/wix/...)"),
    limit: int = Query(default=50, le=200),
    context: AgentContext = Depends(get_agent_context),
) -> Dict[str, Any]:
    """
    Resolve a merchant product into a curated product_group_id, and return its members.

    This powers the gateway's "one product + many seller offers" flow.
    """
    if not _context_can_access_merchant(context, merchant_id):
        raise HTTPException(status_code=403, detail="Not authorized for this merchant")

    normalized_platform = str(platform or "").strip().lower() or None
    normalized_product_id = str(product_id or "").strip()
    if not normalized_product_id:
        raise HTTPException(status_code=400, detail="product_id is required")

    try:
        where_platform = "AND platform = :platform" if normalized_platform else ""
        values = {"merchant_id": merchant_id, "platform_product_id": normalized_product_id}
        if normalized_platform:
            values["platform"] = normalized_platform
        row = await database.fetch_one(
            f"""
            SELECT product_group_id
            FROM product_group_members
            WHERE merchant_id = :merchant_id
              AND platform_product_id = :platform_product_id
              {where_platform}
            LIMIT 1
            """,
            values,
        )
        product_group_id = (row["product_group_id"] if row else None) or None

        if not product_group_id:
            return {"status": "success", "product_group_id": None, "members": []}

        member_rows = await database.fetch_all(
            """
            SELECT pgm.merchant_id,
                   mo.business_name AS merchant_name,
                   pgm.platform,
                   pgm.platform_product_id AS product_id,
                   pgm.is_primary
            FROM product_group_members pgm
            LEFT JOIN merchant_onboarding mo ON mo.merchant_id = pgm.merchant_id
            WHERE pgm.product_group_id = :product_group_id
            ORDER BY pgm.is_primary DESC, pgm.merchant_id ASC
            LIMIT :limit
            """,
            {"product_group_id": product_group_id, "limit": limit},
        )

        members = []
        for r in member_rows or []:
            rd = dict(r) if r is not None else {}
            mid = str(rd.get("merchant_id") or "").strip()
            if not mid or not _context_can_access_merchant(context, mid):
                continue
            members.append(
                {
                    "merchant_id": mid,
                    "merchant_name": rd.get("merchant_name"),
                    "product_id": str(rd.get("product_id") or "").strip(),
                    "platform": str(rd.get("platform") or "").strip().lower() or None,
                    "is_primary": bool(rd.get("is_primary") or False),
                }
            )

        return {"status": "success", "product_group_id": product_group_id, "members": members}
    except Exception as e:
        message = str(e)
        if "product_group_members" in message and ("does not exist" in message or "relation" in message):
            return {
                "status": "success",
                "product_group_id": None,
                "members": [],
                "warning": "product_group_members table not found (migration not applied)",
            }
        raise


@router.get("/product-groups/resolve-by-product-id")
async def agent_resolve_product_group_by_product_id(
    product_id: str = Query(..., description="Any member product_id (platform_product_id)"),
    platform: Optional[str] = Query(None, description="Optional platform filter (shopify/wix/...)"),
    limit: int = Query(default=50, le=200),
    context: AgentContext = Depends(get_agent_context),
) -> Dict[str, Any]:
    """
    Resolve a product group when the caller only has a product_id (platform_product_id).

    This enables PDP links without a merchant_id by mapping product_id -> product_group_id
    via product_group_members, then returning the group members.
    """
    normalized_platform = str(platform or "").strip().lower() or None
    normalized_product_id = str(product_id or "").strip()
    if not normalized_product_id:
        raise HTTPException(status_code=400, detail="product_id is required")

    try:
        where_platform = "AND platform = :platform" if normalized_platform else ""
        params = {"platform_product_id": normalized_product_id, "limit": limit}
        if normalized_platform:
            params["platform"] = normalized_platform
        rows = await database.fetch_all(
            f"""
            SELECT product_group_id, merchant_id
            FROM product_group_members
            WHERE platform_product_id = :platform_product_id
              {where_platform}
            ORDER BY is_primary DESC, merchant_id ASC
            LIMIT :limit
            """,
            params,
        )

        resolved_group_id: Optional[str] = None
        for r in rows or []:
            rd = dict(r) if r is not None else {}
            gid = str(rd.get("product_group_id") or "").strip()
            mid = str(rd.get("merchant_id") or "").strip()
            if not gid or not mid:
                continue
            if _context_can_access_merchant(context, mid):
                resolved_group_id = gid
                break

        if not resolved_group_id:
            return {"status": "success", "product_group_id": None, "members": []}

        member_rows = await database.fetch_all(
            """
            SELECT pgm.merchant_id,
                   mo.business_name AS merchant_name,
                   pgm.platform,
                   pgm.platform_product_id AS product_id,
                   pgm.is_primary
            FROM product_group_members pgm
            LEFT JOIN merchant_onboarding mo ON mo.merchant_id = pgm.merchant_id
            WHERE pgm.product_group_id = :product_group_id
            ORDER BY pgm.is_primary DESC, pgm.merchant_id ASC
            LIMIT :limit
            """,
            {"product_group_id": resolved_group_id, "limit": limit},
        )

        members = []
        for r in member_rows or []:
            rd = dict(r) if r is not None else {}
            mid = str(rd.get("merchant_id") or "").strip()
            if not mid or not _context_can_access_merchant(context, mid):
                continue
            members.append(
                {
                    "merchant_id": mid,
                    "merchant_name": rd.get("merchant_name"),
                    "product_id": str(rd.get("product_id") or "").strip(),
                    "platform": str(rd.get("platform") or "").strip().lower() or None,
                    "is_primary": bool(rd.get("is_primary") or False),
                }
            )

        return {"status": "success", "product_group_id": resolved_group_id, "members": members}
    except Exception as e:
        message = str(e)
        if "product_group_members" in message and ("does not exist" in message or "relation" in message):
            return {
                "status": "success",
                "product_group_id": None,
                "members": [],
                "warning": "product_group_members table not found (migration not applied)",
            }
        raise


@router.get("/product-groups/{product_group_id}")
async def agent_get_product_group(
    product_group_id: str,
    limit: int = Query(default=50, le=200),
    context: AgentContext = Depends(get_agent_context),
) -> Dict[str, Any]:
    """
    Fetch product-group members by product_group_id.
    """
    normalized_group_id = str(product_group_id or "").strip()
    if not normalized_group_id:
        raise HTTPException(status_code=400, detail="product_group_id is required")

    try:
        member_rows = await database.fetch_all(
            """
            SELECT pgm.merchant_id,
                   mo.business_name AS merchant_name,
                   pgm.platform,
                   pgm.platform_product_id AS product_id,
                   pgm.is_primary
            FROM product_group_members pgm
            LEFT JOIN merchant_onboarding mo ON mo.merchant_id = pgm.merchant_id
            WHERE pgm.product_group_id = :product_group_id
            ORDER BY pgm.is_primary DESC, pgm.merchant_id ASC
            LIMIT :limit
            """,
            {"product_group_id": normalized_group_id, "limit": limit},
        )

        members = []
        for r in member_rows or []:
            rd = dict(r) if r is not None else {}
            mid = str(rd.get("merchant_id") or "").strip()
            if not mid or not _context_can_access_merchant(context, mid):
                continue
            members.append(
                {
                    "merchant_id": mid,
                    "merchant_name": rd.get("merchant_name"),
                    "product_id": str(rd.get("product_id") or "").strip(),
                    "platform": str(rd.get("platform") or "").strip().lower() or None,
                    "is_primary": bool(rd.get("is_primary") or False),
                }
            )

        return {"status": "success", "product_group_id": normalized_group_id, "members": members}
    except Exception as e:
        message = str(e)
        if "product_group_members" in message and ("does not exist" in message or "relation" in message):
            return {
                "status": "success",
                "product_group_id": normalized_group_id,
                "members": [],
                "warning": "product_group_members table not found (migration not applied)",
            }
        raise


@router.get("/products/{merchant_id}/{product_id}")
async def agent_get_product(
    merchant_id: str,
    product_id: str,
    req: Request,
    background_tasks: BackgroundTasks,
    context: AgentContext = Depends(get_agent_context),
):
    """获取单个产品详情"""
    try:
        if merchant_id == EXTERNAL_SEED_MERCHANT_ID:
            prod = await _load_external_seed_product_by_product_id(req=req, product_id=product_id)
            if not prod:
                raise HTTPException(status_code=404, detail="Product not found")
            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=merchant_id,
            )
            # The stored seed_data blob is internal state; only its allowlisted projection leaves, and
            # every string is made encodable (copy-on-write: `prod` and its row keep the full blob).
            return {
                "status": "success",
                "product": serve_detail_product(prod),
                "metadata": {
                    "detail_source": "upstream",
                },
            }

        # 验证商户访问权限
        if not _context_can_access_merchant(context, merchant_id):
            raise HTTPException(status_code=403, detail="Not authorized for this merchant")
        
        # A `SKU-*` id gets no special case. This route used to answer any such id with a made-up product
        # (10.00 USD, stock 999) for "Platform Orders" lines; nothing calls it that way, and a partner was
        # served a fake price (FIX_PLAN D-10). It now takes the same lookup, and the same 404, as any id.
        #
        # Detail source order:
        # 1) fresh_cache
        # 2) upstream (realtime path)
        # 3) stale_cache (bounded age)
        product = await _load_cached_product_for_agent_detail(
            merchant_id=merchant_id,
            product_ref=product_id,
            include_expired=False,
        )
        detail_source = "fresh_cache"
        stale_fallback_used = False
        upstream_query_source: Optional[str] = None

        if product is None:
            upstream_probe = await _load_upstream_product_for_agent_detail(
                merchant_id=merchant_id,
                product_ref=product_id,
                context=context,
            )
            upstream_candidate = upstream_probe.get("product")
            upstream_query_source = upstream_probe.get("query_source")
            if upstream_candidate is not None:
                product = upstream_candidate
                detail_source = "upstream"

        if (
            product is None
            and AGENT_PRODUCT_DETAIL_STALE_FALLBACK_ENABLED
            and AGENT_PRODUCT_DETAIL_STALE_MAX_AGE_HOURS > 0
        ):
            stale_cutoff = datetime.utcnow() - timedelta(hours=AGENT_PRODUCT_DETAIL_STALE_MAX_AGE_HOURS)
            product = await _load_cached_product_for_agent_detail(
                merchant_id=merchant_id,
                product_ref=product_id,
                include_expired=True,
                stale_cutoff=stale_cutoff,
            )
            stale_fallback_used = product is not None
            if stale_fallback_used:
                detail_source = "stale_cache"

        if product is not None:
            # ADR-033 P4: a connected merchant a person excluded (for this product's brand, or every brand) has no
            # product detail here: 404, as for a product that is not found, whichever source found it (fresh
            # cache, upstream, stale cache). As routes/agent_products.py's detail route. Nothing is read with
            # SELLER_EXCLUSION off.
            _sx_excluded = await _seller_exclusion.connected_filter(surface="agent_product_detail")
            if _sx_excluded is not None and _sx_excluded(merchant_id, _seller_exclusion.product_brand(product)):
                _seller_exclusion._count("hidden", surface="agent_product_detail")
                raise HTTPException(status_code=404, detail="Product not found")
            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=merchant_id
            )
            resp: Dict[str, Any] = {
                "status": "success",
                "product": product,
                "metadata": {
                    "detail_source": detail_source,
                },
            }
            if detail_source == "upstream":
                resp["metadata"]["cache_source"] = "merchant_realtime_probe"
                if upstream_query_source:
                    resp["metadata"]["upstream_query_source"] = upstream_query_source
            if stale_fallback_used:
                resp["metadata"]["cache_source"] = "products_cache_stale_fallback"
                resp["metadata"]["stale_max_age_hours"] = AGENT_PRODUCT_DETAIL_STALE_MAX_AGE_HOURS
            return resp

        raise HTTPException(status_code=404, detail="Product not found")
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent get product error: {e}")
        await log_agent_request(
            context=context,
            status_code=500,
            merchant_id=merchant_id,
            error_message=str(e)
        )
        raise HTTPException(status_code=500, detail="Failed to get product")


# ============================================================================
# 购物车验证和价格计算
# ============================================================================

@router.post("/cart/validate")
async def agent_validate_cart(
    merchant_id: str,
    items: List[Dict[str, Any]],
    background_tasks: BackgroundTasks,
    shipping_country: str = "US",
    context: AgentContext = Depends(get_agent_context),
):
    """
    验证购物车并计算价格
    
    功能：
    - 库存验证
    - 价格更新
    - 运费计算
    - 税费估算
    """
    try:
        if merchant_id == EXTERNAL_SEED_MERCHANT_ID:
            raise HTTPException(status_code=400, detail="EXTERNAL_PRODUCT_CHECKOUT_DISABLED")

        # 验证商户访问权限
        if not context.can_access_merchant(merchant_id):
            raise HTTPException(status_code=403, detail="Not authorized for this merchant")
        
        # 获取商户信息并验证状态（检查是否被软删除）
        merchant = await verify_merchant_active(merchant_id)
        
        # 获取产品信息
        product_map = {}
        products = await load_cached_product_data_for_merchant(merchant_id)
        variant_map = index_variants(products)
        for product in products:
            pid = product.get("product_id") or product.get("id")
            if pid is None:
                continue
            product_map[str(pid)] = product
        
        # 验证每个商品
        validated_items = []
        validation_errors = []
        subtotal = Decimal("0")
        
        for item in items:
            input_id = str(item.get("product_id"))
            try:
                quantity = int(item.get("quantity", 1) or 1)
            except Exception:
                quantity = 1

            product = product_map.get(input_id)
            variant = None
            if product is None:
                hit = variant_map.get(input_id)
                if hit:
                    product = hit.get("product")
                    variant = hit.get("variant")

            if product is None:
                validation_errors.append({
                    "product_id": input_id,
                    "error": "Product not found"
                })
                continue

            canonical_product_id = str(product.get("product_id") or product.get("id") or input_id)
            
            # 检查库存
            v_stock = variant_in_stock(variant) if isinstance(variant, dict) else None
            in_stock = bool(product.get("in_stock", True)) if v_stock is None else bool(v_stock)
            if not in_stock:
                validation_errors.append({
                    "product_id": input_id,
                    "error": "Out of stock"
                })
                continue
            
            # 计算价格
            unit_price = None
            if isinstance(variant, dict):
                unit_price = extract_variant_price(variant)
            if unit_price is None:
                try:
                    unit_price = Decimal(str(product.get("price", 0) or 0))
                except Exception:
                    unit_price = Decimal("0")
            item_subtotal = unit_price * quantity
            subtotal += item_subtotal

            variant_id = None
            if isinstance(variant, dict):
                variant_id = variant.get("variant_id") or variant.get("id")
            if not variant_id:
                variant_id = extract_variant_id(product)
            if not variant_id:
                validation_errors.append({
                    "product_id": input_id,
                    "error": "Missing variant_id"
                })
                continue
            
            validated_items.append({
                # Always return canonical IDs suitable for quote/order endpoints.
                "product_id": canonical_product_id,
                "product_title": product.get("title"),
                "variant_id": str(variant_id),
                "sku": extract_sku(product) if not isinstance(variant, dict) else (variant.get("sku") or extract_sku(product)),
                "quantity": quantity,
                "unit_price": str(unit_price),
                "subtotal": str(item_subtotal),
                "in_stock": True,
                "availability_status": "unknown_requires_validation",
                "availability_source": "products_cache_estimate",
                "inventory_guarantee": "not_guaranteed",
                "price_source": "products_cache_estimate",
            })
        
        # 计算运费（简单示例）
        shipping_fee = Decimal("10.00") if shipping_country == "US" else Decimal("25.00")
        if subtotal > 100:
            shipping_fee = Decimal("0")  # 免运费
        
        # 计算税费（简单示例）
        tax_rate = Decimal("0.08") if shipping_country == "US" else Decimal("0.15")
        tax = subtotal * tax_rate
        
        # 总计
        total = subtotal + shipping_fee + tax
        
        cache_policy = cache_estimate_execution_policy(
            platform=(
                (validated_items[0].get("platform") if validated_items and isinstance(validated_items[0], dict) else None)
                or ((products[0] or {}).get("platform") if products else None)
            ),
            surface="agent_cart_validate",
        )

        # 记录请求
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=200,
            merchant_id=merchant_id
        )
        
        return {
            "status": "success",
            "valid": len(validation_errors) == 0,
            "validation_source": "products_cache_estimate",
            "requires_quote": True,
            "quote_required_before_purchase": True,
            "inventory_guarantee": "not_guaranteed",
            **cache_policy.response_fields(),
            "items": validated_items,
            "errors": validation_errors,
            "pricing": {
                "subtotal": str(subtotal),
                "shipping_fee": str(shipping_fee),
                "tax": str(tax),
                "total": str(total),
                "currency": "USD",
                "price_source": "products_cache_estimate",
                "is_final": False,
                "requires_quote": True,
                "validation_authority": cache_policy.validation_authority,
            },
            "shipping": {
                "country": shipping_country,
                "free_shipping_threshold": 100,
                "estimated_delivery": "3-5 business days" if shipping_country == "US" else "7-14 business days",
                "source": "local_estimate",
                "is_final": False,
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cart validation error: {e}")
        await log_agent_request(
            context=context,
            status_code=500,
            merchant_id=merchant_id,
            error_message=str(e)
        )
        raise HTTPException(status_code=500, detail="Cart validation failed")


# ============================================================================
# 订单管理
# ============================================================================

def _payment_offer_event_type_from_request(
    request: RecordPaymentOfferEvidenceRequest,
    redacted_evidence: Dict[str, Any],
) -> str:
    explicit = str(request.event_type or "").strip()
    if explicit:
        return explicit
    verification = str(
        redacted_evidence.get("verification_status")
        or redacted_evidence.get("status")
        or ""
    ).strip().lower()
    if verification == "psp_verified" or redacted_evidence.get("psp_verified") is True:
        return "payment_offer.psp_verified"
    if request.selected_payment_offer_id:
        return "payment_offer.selected"
    if redacted_evidence.get("available_payment_methods"):
        return "payment_offer.available"
    return "payment_offer.psp_evidence_received"


@router.post("/orders/payment-offer-evidence")
async def agent_record_payment_offer_evidence(
    evidence_request: RecordPaymentOfferEvidenceRequest,
    context: AgentContext = Depends(get_agent_context),
):
    """
    Record card/wallet/PSP evidence without changing order totals, PSP amounts,
    or Shopify discount fields.
    """
    if not evidence_request.order_id and not evidence_request.quote_id:
        raise HTTPException(status_code=400, detail="order_id or quote_id is required")

    order = None
    if evidence_request.order_id:
        order = await get_order(str(evidence_request.order_id))
        # A checkout token records evidence only on its own order (before not-found: no probe).
        ensure_checkout_token_order_access(context, order)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

    merchant_id = str(
        evidence_request.merchant_id
        or (order or {}).get("merchant_id")
        or ""
    ).strip()
    if not merchant_id:
        raise HTTPException(status_code=400, detail="merchant_id is required when order_id is omitted")
    if not context.can_access_merchant(merchant_id):
        raise HTTPException(status_code=403, detail="Not authorized for this merchant")

    # AGENT_PAYMENT_ORDER_OWNER_CHECK (default off): evidence is written on an order only by its
    # owner. After the merchant refusal, so a caller outside that scope gets the answer it had.
    owner_check_mode = order_owner_check_mode()
    if owner_check_mode != ORDER_OWNER_CHECK_OFF and order is not None:
        check_order_owner(order, context, route=ROUTE_PAYMENT_OFFER_EVIDENCE, mode=owner_check_mode)

    metadata = _coerce_json_object((order or {}).get("metadata"))
    pricing_quote = _coerce_json_object(metadata.get("pricing_quote"))
    quote_id = str(evidence_request.quote_id or pricing_quote.get("quote_id") or "").strip() or None
    stored_payment_offer_evidence = (
        evidence_request.payment_offer_evidence
        if isinstance(evidence_request.payment_offer_evidence, dict)
        else _coerce_json_object(pricing_quote.get("payment_offer_evidence"))
    )
    redacted_evidence = redact_payment_method_evidence(evidence_request.payment_method_evidence)
    event_type = _payment_offer_event_type_from_request(evidence_request, redacted_evidence)
    event_record = {
        "recorded_at": datetime.utcnow().isoformat(),
        "event_type": event_type,
        "surface": str(evidence_request.surface or "checkout"),
        "quote_id": quote_id,
        "order_id": evidence_request.order_id,
        "selected_payment_offer_id": evidence_request.selected_payment_offer_id,
        "payment_method_evidence": redacted_evidence,
        "payment_offer_evidence_hash": stable_payment_offer_hash(stored_payment_offer_evidence),
        "application_policy": {
            "display_only": True,
            "affects_psp_amount_v1": False,
            "affects_shopify_discount": False,
        },
    }

    if order is not None:
        events = metadata.get("payment_offer_events")
        if not isinstance(events, list):
            events = []
        events.append(event_record)
        metadata["payment_offer_events"] = events[-25:]
        metadata["last_payment_offer_evidence"] = event_record
        if evidence_request.selected_payment_offer_id:
            metadata["selected_payment_offer_id"] = evidence_request.selected_payment_offer_id
        if redacted_evidence:
            metadata["payment_method_evidence"] = redacted_evidence
        evidence_hash = event_record.get("payment_offer_evidence_hash")
        if evidence_hash:
            metadata["payment_offer_evidence_hash"] = evidence_hash
        updated = await update_order(str(evidence_request.order_id), {"metadata": metadata})
        if not updated:
            raise HTTPException(status_code=500, detail="Failed to record payment offer evidence")

    try:
        emit_payment_offer_analytics_event(
            event_type=event_type,
            merchant_id=merchant_id,
            surface=str(evidence_request.surface or "checkout"),
            evidence=stored_payment_offer_evidence,
            payment_context=payment_context_from_mapping(redacted_evidence),
            selected_payment_offer_id=evidence_request.selected_payment_offer_id,
            payment_method_evidence=redacted_evidence,
            quote_id=quote_id,
            order_id=evidence_request.order_id,
            adapter=redacted_evidence.get("psp"),
            idempotency_key=evidence_request.idempotency_key or evidence_request.order_id or quote_id,
        )
    except Exception:
        pass

    return {
        "status": "success",
        "recorded": True,
        "order_id": evidence_request.order_id,
        "quote_id": quote_id,
        "merchant_id": merchant_id,
        "event_type": event_type,
        "payment_method_evidence": redacted_evidence,
        "application_policy": event_record["application_policy"],
    }


@router.post("/orders/create")
async def agent_create_order(
    order_request: CreateOrderRequest,
    background_tasks: BackgroundTasks,
    request: Request = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
    x_buyer_ref: Optional[str] = Header(None, alias="X-Buyer-Ref"),
):
    """
    创建订单（代理标准订单创建流程）
    
    自动添加 Agent 追踪信息
    集成 Agent Governance 治理检查
    """
    _agent_order_started = time.perf_counter()
    _agent_order_id_for_perf = None
    if order_request.merchant_id == EXTERNAL_SEED_MERCHANT_ID:
        raise HTTPException(status_code=400, detail="EXTERNAL_PRODUCT_CHECKOUT_DISABLED")

    # STEP 1: Governance validation (before main logic), once per create: POST /agent/v2/orders
    # runs it itself before it answers anything (validate_order_create_governance).
    from services.agent_governance import agent_governance
    _t = time.perf_counter()
    try:
        if getattr(context, ORDER_CREATE_GOVERNANCE_VALIDATED, False) is not True:
            await validate_order_create_governance(context)
    finally:
        logger.info(
            "[AgentAPI][PERF] step=validate_request_compat duration_ms=%d order=%s",
            int((time.perf_counter() - _t) * 1000),
            _agent_order_id_for_perf,
        )

    # MVP measurement scaffolding: record checkout attempt (order creation stage).
    try:
        from mvp.constants import EVENT_CHECKOUT_ATTEMPTED, SURFACE_BACKEND
        from mvp.events import emit_best_effort

        addr = getattr(order_request, "shipping_address", None)
        geo = None
        if addr is not None:
            geo = {
                "country": getattr(addr, "country", None),
                "postal_code": getattr(addr, "postal_code", None),
                "city": getattr(addr, "city", None),
                "state": getattr(addr, "state", None),
            }

        brief_id = getattr(order_request, "brief_id", None) or None
        brief_schema_version = getattr(order_request, "brief_schema_version", None) or None
        try:
            meta = getattr(order_request, "metadata", None)
            if isinstance(meta, dict):
                if not brief_id:
                    brief_id = meta.get("brief_id") or meta.get("briefId") or None
                if not brief_schema_version:
                    brief_schema_version = meta.get("brief_schema_version") or meta.get("briefSchemaVersion") or None
        except Exception:
            pass

        emit_best_effort(
            event_type=EVENT_CHECKOUT_ATTEMPTED,
            payload={
                "stage": "order_create",
                "merchant_id": getattr(order_request, "merchant_id", None),
                "quote_id": getattr(order_request, "quote_id", None),
                "items_count": len(getattr(order_request, "items", None) or []),
                "agent_id": getattr(context, "agent_id", None),
                **({"brief_id": brief_id} if brief_id else {}),
                **({"brief_schema_version": brief_schema_version} if brief_schema_version else {}),
            },
            merchant_id=getattr(order_request, "merchant_id", None),
            geo=geo,
            surface=SURFACE_BACKEND,
            adapter="agent_orders_create",
            risk_tier="unknown",
            idempotency_key=getattr(order_request, "quote_id", None) or getattr(order_request, "agent_session_id", None),
        )
    except Exception:
        pass
    
    start_time = time.time()
    success = False
    decision_layer_decision_id: Optional[str] = None
    decision_layer_checkout_decision_id: Optional[str] = None
    # Replay (cache + order lookup) belongs to the calling agent, and to a checkout token's intent.
    replay_owner = _order_create_replay_owner(context)
    
    try:
        # 验证商户访问权限
        if not context.can_access_merchant(order_request.merchant_id):
            raise HTTPException(status_code=403, detail="Not authorized for this merchant")

        # Agent-facing purchase APIs must fail closed: cached product/cart data is
        # discovery-only and cannot create an order or PSP surface without a live quote.
        from services.quote_first_enforcement import should_require_quote_for_order_create

        _t = time.perf_counter()
        require_quote, require_ctx = await should_require_quote_for_order_create(merchant_id=order_request.merchant_id)
        logger.info(
            "[AgentAPI][PERF] step=should_require_quote_for_order_create duration_ms=%d order=%s",
            int((time.perf_counter() - _t) * 1000),
            _agent_order_id_for_perf,
        )
        agent_quote_required_ctx = {
            **(require_ctx or {}),
            "agent_purchase_path": True,
            "enforcement": "always_require_live_quote_for_agent_order_create",
        }
        if not order_request.quote_id:
            # Quote-first enforcement: explicit telemetry signal for rollout / debugging.
            try:
                from mvp.constants import EVENT_QUOTE_REQUIRED_BLOCKED, SURFACE_BACKEND
                from mvp.events import emit_best_effort

                addr = getattr(order_request, "shipping_address", None)
                geo = None
                if addr is not None:
                    geo = {
                        "country": getattr(addr, "country", None),
                        "postal_code": getattr(addr, "postal_code", None),
                        "city": getattr(addr, "city", None),
                        "state": getattr(addr, "state", None),
                    }

                emit_best_effort(
                    event_type=EVENT_QUOTE_REQUIRED_BLOCKED,
                    payload={
                        "stage": "order_create",
                        "merchant_id": getattr(order_request, "merchant_id", None),
                        "agent_id": getattr(context, "agent_id", None),
                        "context": agent_quote_required_ctx,
                    },
                    merchant_id=getattr(order_request, "merchant_id", None),
                    geo=geo,
                    surface=SURFACE_BACKEND,
                    adapter="agent_orders_create",
                    risk_tier="unknown",
                    idempotency_key=getattr(order_request, "idempotency_key", None)
                    or getattr(order_request, "agent_session_id", None),
                )
            except Exception:
                pass
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "QUOTE_REQUIRED_BEFORE_PURCHASE",
                    "message": "quote_id is required before creating an agent-facing order or PSP payment",
                    "context": agent_quote_required_ctx,
                },
            )

        # S-28: a quote the caller does not own is refused BEFORE anything reads it: it carries its
        # preview's buyer email and address, and the default replay key below is built from the
        # quote id alone, so another agent's quote id would otherwise replay that agent's order.
        await require_quote_for_caller(order_request.quote_id, context)

        order_create_idempotency_key = getattr(order_request, "idempotency_key", None)
        if order_request.quote_id and not order_create_idempotency_key:
            order_create_idempotency_key = _default_order_create_idempotency_key(
                merchant_id=order_request.merchant_id,
                quote_id=order_request.quote_id,
                preferred_psp=order_request.preferred_psp,
            )

        replay_order_request = order_request
        if order_create_idempotency_key != getattr(order_request, "idempotency_key", None):
            try:
                replay_order_request = order_request.model_copy(
                    update={"idempotency_key": order_create_idempotency_key}
                )
            except Exception:
                try:
                    replay_order_request = SimpleNamespace(**vars(order_request))
                    replay_order_request.idempotency_key = order_create_idempotency_key
                except Exception:
                    replay_order_request = order_request

        async def _timed_get_primary_store_for_policy() -> Optional[Dict[str, Any]]:
            _t = time.perf_counter()
            store_info = await get_primary_store(order_request.merchant_id)
            logger.info(
                "[AgentAPI][PERF] step=get_primary_store.policy duration_ms=%d order=%s",
                int((time.perf_counter() - _t) * 1000),
                _agent_order_id_for_perf,
            )
            return store_info

        async def _timed_idempotency_get() -> Any:
            if not order_create_idempotency_key:
                return None
            _t = time.perf_counter()
            existing = await _get_cached_agent_order_create_response(
                order_create_idempotency_key,
                **replay_owner,
            )
            logger.info(
                "[AgentAPI][PERF] step=idempotency.get duration_ms=%d order=%s",
                int((time.perf_counter() - _t) * 1000),
                _agent_order_id_for_perf,
            )
            return existing

        async def _timed_load_replayable_agent_order_create_response() -> Optional[Dict[str, Any]]:
            _t = time.perf_counter()
            replay = await _load_replayable_agent_order_create_response(replay_order_request, **replay_owner)
            logger.info(
                "[AgentAPI][PERF] step=_load_replayable_agent_order_create_response duration_ms=%d order=%s",
                int((time.perf_counter() - _t) * 1000),
                _agent_order_id_for_perf,
            )
            return replay

        _parallel_started = time.perf_counter()
        store_info_for_policy, idempotency_cache, replay_response, quote_holder = await asyncio.gather(
            _timed_get_primary_store_for_policy(),
            _timed_idempotency_get(),
            _timed_load_replayable_agent_order_create_response(),
            # Does this caller's quote already hold an order (read only, no provider, intent or key
            # in it)? Acted on right after this create's own replay, before any refusal below.
            read_quote_claim_holder(agent_id=getattr(context, "agent_id", None), quote_id=order_request.quote_id),
            return_exceptions=True,
        )
        logger.info(
            "[AgentAPI][PERF] step=parallel_pre_create_reads duration_ms=%d order=%s",
            int((time.perf_counter() - _parallel_started) * 1000),
            _agent_order_id_for_perf,
        )

        # Quote-first idempotency: scope the default replay key by preferred_psp as well.
        # This prevents a first PSP-specific checkout attempt from silently replaying into
        # later attempts that reuse the same quote with a different explicit provider choice.
        if order_request.quote_id and not order_request.idempotency_key:
            order_request.idempotency_key = order_create_idempotency_key

        # An order this create already made is answered FIRST, before anything below can refuse
        # the request: the commerce-path decision reads the store live, and a resend after a store
        # change (or while the policy read cannot tell) must get its order, not a refusal that says
        # nothing was ordered. The cached answer, then the replay lookup's. A lookup that failed is
        # the retriable 503 (raised here); a cache read that failed is raised where it always was,
        # below the commerce-path decision (the lookup, which reads the table, found no order).
        # Idempotency replay: if provided and already processed, replay the cached response.
        idempotency_cache_value = None if isinstance(idempotency_cache, BaseException) else getattr(idempotency_cache, "value", None)
        if idempotency_cache and isinstance(idempotency_cache_value, dict):
            if (
                idempotency_cache_value.get("status") == "success"
                and idempotency_cache_value.get("order_id")
                and (idempotency_cache_value.get("merchant_id") in (None, order_request.merchant_id))
            ):
                _agent_order_id_for_perf = idempotency_cache_value.get("order_id")
                return idempotency_cache_value

        if isinstance(replay_response, BaseException):
            raise replay_response
        if replay_response:
            _agent_order_id_for_perf = replay_response.get("order_id") if isinstance(replay_response, dict) else None
            await _cache_agent_order_create_response_best_effort(
                getattr(order_request, "idempotency_key", None),
                replay_response,
                **replay_owner,
            )
            return replay_response

        # Another create for a quote that already holds its order: that order (inside this caller's
        # replay scope) or 409 QUOTE_CONSUMED, never a listed refusal below.
        held_quote_response = await answer_for_a_quote_that_holds_its_order(
            quote_holder, order_request, **replay_owner
        )
        if held_quote_response is not None:
            _agent_order_id_for_perf = held_quote_response.get("order_id") if isinstance(held_quote_response, dict) else None
            return held_quote_response

        # ADR-033 P4: no NEW order for a seller a person excluded (409 seller_excluded), nor while that cannot be
        # checked and no snapshot can decide (503 seller_check_unavailable). Here and no earlier: governance and
        # the quote's owner come first, and an order this create already made is answered before any refusal that
        # says nothing was ordered. Neither code is a listed refusal. Nothing is read with SELLER_EXCLUSION off.
        await _refuse_excluded_merchant(
            order_request.merchant_id, surface="agent_orders_create", items=order_request.items,
        )

        if isinstance(store_info_for_policy, BaseException):
            raise store_info_for_policy

        platform_for_policy = str((store_info_for_policy or {}).get("platform") or "").strip().lower() or None

        if not platform_for_policy and order_request.quote_id:
            try:
                from services.quote_service import QuoteService

                _t = time.perf_counter()
                quote_for_policy = await QuoteService().load_active_quote_or_raise(quote_id=order_request.quote_id)
                logger.info(
                    "[AgentAPI][PERF] step=quote_service.load_active_quote_or_raise.policy duration_ms=%d order=%s",
                    int((time.perf_counter() - _t) * 1000),
                    _agent_order_id_for_perf,
                )
                snap_for_policy = quote_for_policy.snapshot_json if isinstance(quote_for_policy.snapshot_json, dict) else {}
                platform_for_policy = str(
                    snap_for_policy.get("platform")
                    or snap_for_policy.get("engine")
                    or getattr(quote_for_policy, "engine", None)
                    or ""
                ).strip().lower() or None
            except QuoteError as e:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": e.code,
                        "message": e.message,
                        **({"details": e.details} if getattr(e, "details", None) else {}),
                    },
                )
            except Exception as policy_read_failed:
                # Could not tell which commerce path serves this merchant: a retriable 503, never
                # the listed "unsupported" refusal (that says the path was decided). Logged at ERROR
                # with its type, so a failure that is not transient does not hide behind the retry.
                logger.error(
                    "[agent_orders_create] commerce path unknown: the policy quote read failed (%s) for merchant %s",
                    type(policy_read_failed).__name__,
                    order_request.merchant_id,
                )
                raise HTTPException(**commerce_path_unknown_http_exception_fields()) from policy_read_failed

        commerce_policy = resolve_commerce_execution_policy(
            platform=platform_for_policy,
            surface=SURFACE_PUBLIC_AGENT_PURCHASE,
        )
        if commerce_policy.commerce_path != COMMERCE_PATH_PIVOTA_DIRECT_QUOTE_FIRST:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "UNSUPPORTED_COMMERCE_PATH",
                    "message": "Agent-facing direct purchase requires a live quote-capable Pivota direct path.",
                    **commerce_policy.response_fields(),
                },
            )

        if isinstance(idempotency_cache, BaseException):
            raise idempotency_cache

        precomputed_loaded_quote = None

        # OfferObject + PreFlight (best-effort, additive): compute canonical offer(s) from quote snapshot and
        # attach to order metadata. Enforcement is gated by `MVP_PREFLIGHT_ENFORCE=true`.
        offers = None
        preflight = None
        try:
            if order_request.quote_id:
                from mvp.governance import PolicyInput, governance
                from mvp.offer import build_offers_from_quote, preflight_offers
                from services.quote_service import QuoteService
                from services.shopify_policy_service import get_latest_policy_hashes

                _t = time.perf_counter()
                qs = await QuoteService().load_active_quote_or_raise(quote_id=order_request.quote_id)
                logger.info(
                    "[AgentAPI][PERF] step=quote_service.load_active_quote_or_raise.preflight duration_ms=%d order=%s",
                    int((time.perf_counter() - _t) * 1000),
                    _agent_order_id_for_perf,
                )
                precomputed_loaded_quote = qs
                if qs.merchant_id != order_request.merchant_id:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": "QUOTE_MERCHANT_MISMATCH",
                            "message": "quote_id does not belong to merchant_id",
                        },
                    )

                snap = qs.snapshot_json or {}
                snap_pricing = snap.get("pricing") or {}

                # Decision/Brief join key (best-effort): carry forward from quote snapshot.
                try:
                    if not order_request.metadata:
                        order_request.metadata = {}
                    if isinstance(order_request.metadata, dict) and isinstance(snap, dict):
                        smeta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
                        brief_meta = smeta.get("brief") if isinstance(smeta.get("brief"), dict) else {}
                        if brief_meta and not order_request.metadata.get("brief_id") and brief_meta.get("brief_id"):
                            order_request.metadata["brief_id"] = brief_meta.get("brief_id")
                            if brief_meta.get("brief_schema_version"):
                                order_request.metadata["brief_schema_version"] = brief_meta.get("brief_schema_version")
                except Exception:
                    pass

                _t = time.perf_counter()
                policies = await get_latest_policy_hashes(order_request.merchant_id)
                logger.info(
                    "[AgentAPI][PERF] step=get_latest_policy_hashes duration_ms=%d order=%s",
                    int((time.perf_counter() - _t) * 1000),
                    _agent_order_id_for_perf,
                )
                policy_hashes_available = bool(policies)

                try:
                    amount_total = float(snap_pricing.get("total") or 0.0)
                except Exception:
                    amount_total = None

                addr = getattr(order_request, "shipping_address", None)
                geo = None
                if addr is not None:
                    geo = {
                        "country": getattr(addr, "country", None),
                        "postal_code": getattr(addr, "postal_code", None),
                        "city": getattr(addr, "city", None),
                        "state": getattr(addr, "state", None),
                    }

                decision = governance.evaluate(
                    PolicyInput(
                        merchant_id=str(order_request.merchant_id),
                        actor_type="agent",
                        actor_ref=str(getattr(context, "agent_id", "")) or None,
                        action="submit_payment",
                        amount=amount_total,
                        currency=str(snap.get("currency") or order_request.currency or "USD"),
                        geo=geo,
                        consent_scopes=[],
                        approval_id=None,
                    )
                )
                hil_required = decision.decision == "require_hil"

                offers = build_offers_from_quote(
                    merchant_id=str(order_request.merchant_id),
                    quote_id=qs.quote_id,
                    expires_at=qs.expires_at,
                    engine=str(snap.get("engine") or qs.engine or "unknown"),
                    engine_ref=str(snap.get("engine_ref") or qs.engine_ref or ""),
                    currency=str(snap.get("currency") or order_request.currency or "USD"),
                    pricing=snap_pricing,
                    line_items=snap.get("line_items") or [],
                    delivery_options=snap.get("delivery_options"),
                    shipping_address=(
                        order_request.shipping_address.model_dump()
                        if hasattr(order_request.shipping_address, "model_dump")
                        else order_request.shipping_address
                    ),
                )

                preflight = preflight_offers(
                    offers=offers,
                    policy_hashes_available=policy_hashes_available,
                    hil_required=hil_required,
                    hil_reason=",".join(decision.reason_codes) if hil_required else None,
                )

                # Attach to metadata for downstream audit/evidence.
                if not order_request.metadata:
                    order_request.metadata = {}
                mvp_meta = order_request.metadata.get("mvp") if isinstance(order_request.metadata, dict) else None
                if not isinstance(mvp_meta, dict):
                    mvp_meta = {}
                mvp_meta.update(
                    {
                        "schema_version": "0.1",
                        "quote_id": qs.quote_id,
                        "offers": [o.model_dump(mode="json") for o in offers],
                        "preflight": [p.model_dump(mode="json") for p in preflight],
                        "policy_hashes_available": policy_hashes_available,
                        "policy_hashes": [
                            {
                                "policy_type": p.get("policy_type"),
                                "hash_sha256": p.get("hash_sha256"),
                                "fetched_at": str(p.get("fetched_at") or ""),
                            }
                            for p in (policies or [])
                        ],
                        "risk_tier": decision.risk_tier,
                    }
                )
                order_request.metadata["mvp"] = mvp_meta

                enforce_preflight = os.getenv("MVP_PREFLIGHT_ENFORCE", "false").lower() == "true"
                if enforce_preflight and any(r.status == "fail" for r in preflight):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "PREFLIGHT_FAILED",
                            "message": "Offer preflight failed; checkout blocked.",
                            "preflight": [p.model_dump(mode="json") for p in preflight],
                        },
                    )
        except QuoteError as e:
            # Keep behavior backward-compatible unless quote-first is explicitly required.
            if require_quote or ENABLE_QUOTE_FIRST_ORDER_CREATE:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": e.code,
                        "message": e.message,
                        **({"details": e.details} if getattr(e, "details", None) else {}),
                    },
                )
        except HTTPException:
            raise
        except Exception:
            pass
        
        # 添加 Agent 元数据
        if not order_request.metadata:
            order_request.metadata = {}
        if isinstance(order_request.metadata, dict):
            order_request.metadata.setdefault("commerce_path", commerce_policy.commerce_path)
            order_request.metadata.setdefault("execution_policy", commerce_policy.as_dict())
            order_request.metadata.setdefault("execution_policy_version", commerce_policy.execution_policy_version)
            order_request.metadata.setdefault("validation_authority", commerce_policy.validation_authority)
            order_request.metadata.setdefault("legacy_or_fallback", commerce_policy.legacy_or_fallback)
            decision_layer_decision_id = _extract_decision_id_from_metadata(order_request.metadata)
            decision_layer_checkout_decision_id = (
                _extract_checkout_decision_id_from_metadata(order_request.metadata)
                or str(uuid.uuid4())
            )
            decision_layer_meta = _decision_layer_dict(order_request.metadata)
            decision_layer_meta["checkout_decision_id"] = decision_layer_checkout_decision_id
            if decision_layer_decision_id:
                decision_layer_meta["decision_id"] = decision_layer_decision_id
            order_request.metadata["decision_layer"] = decision_layer_meta

        # Checkout token: if present, hydrate identity/context fields into order metadata.
        # This prevents footguns where callers forget to pass buyer_ref/job_id while still
        # keeping server-side identity anchored to the minted token.
        if isinstance(order_request.metadata, dict):
            # Decision/Brief join key (preferred): allow explicit fields to flow into metadata.
            if getattr(order_request, "brief_id", None) and not order_request.metadata.get("brief_id"):
                order_request.metadata["brief_id"] = getattr(order_request, "brief_id")
            if getattr(order_request, "brief_schema_version", None) and not order_request.metadata.get("brief_schema_version"):
                order_request.metadata["brief_schema_version"] = getattr(order_request, "brief_schema_version")

            token_payload = getattr(context, "checkout_token_payload", None)
            if isinstance(token_payload, dict):
                # The token's intent id is what binds this order to the token (routes.agent_auth
                # checkout_token_may_use_order), so it is always the token's, never the caller's.
                order_request.metadata["intent_id"] = str(token_payload.get("intent_id") or "").strip() or None
                for key in ("buyer_ref", "job_id", "market", "locale", "brief_id", "brief_schema_version"):
                    v = token_payload.get(key)
                    if v and not order_request.metadata.get(key):
                        order_request.metadata[key] = v
            else:
                # Not a checkout-token caller: an intent id in its metadata is the caller's claim,
                # and an order carrying a token's intent is one that token may then read and pay
                # for (checkout_token_may_use_order). Only a token puts its intent on an order.
                order_request.metadata.pop("intent_id", None)

            # Agent tools end-user attribution (verified via JWKS).
            if agent_user and not order_request.metadata.get("agent_user_ref"):
                order_request.metadata["agent_user_ref"] = agent_user.agent_user_ref
            buyer_ref = _normalize_buyer_ref(x_buyer_ref)
            if buyer_ref and not order_request.metadata.get("buyer_ref"):
                order_request.metadata["buyer_ref"] = buyer_ref
            provenance.bind_order(order_request.metadata, token_payload, agent_user)

        request_context_meta = order_request.metadata.get("request_context") if isinstance(order_request.metadata, dict) else {}
        request_context_meta = request_context_meta if isinstance(request_context_meta, dict) else {}
        order_taxonomy = build_traffic_taxonomy(
            order_request.metadata,
            authenticated_agent_id=context.agent_id,
            caller_id=context.agent_id,
            default_source_channel=str(
                order_request.metadata.get("source")
                or order_request.metadata.get("source_channel")
                or request_context_meta.get("channel")
                or ""
            ).strip()
            or None,
            default_query_source=str(
                order_request.metadata.get("query_source")
                or order_request.metadata.get("upstream_query_source")
                or ""
            ).strip()
            or None,
            default_protocol_name=str(
                order_request.metadata.get("protocol_name")
                or order_request.metadata.get("protocol")
                or "rest"
            ).strip()
            or "rest",
            default_commerce_surface=str(
                order_request.metadata.get("commerce_surface")
                or order_request.metadata.get("surface")
                or "agent_api"
            ).strip()
            or "agent_api",
        )
        order_request.metadata = attach_traffic_taxonomy(order_request.metadata, order_taxonomy)
        _set_request_taxonomy_state(request, order_taxonomy)

        order_request.metadata.update({
            "agent_id": context.agent_id,
            "agent_name": context.agent_name,
            "created_via": "agent_api"
        })
        
        # 设置 agent session ID
        if not order_request.agent_session_id:
            order_request.agent_session_id = f"{context.agent_id}_{int(datetime.utcnow().timestamp())}"

        # Safety: prevent silent default-SKU checkout for Shopify.
        store_info = store_info_for_policy
        if store_info is None:
            try:
                _t = time.perf_counter()
                store_info = await get_primary_store(order_request.merchant_id)
                logger.info(
                    "[AgentAPI][PERF] step=get_primary_store.variant_safety duration_ms=%d order=%s",
                    int((time.perf_counter() - _t) * 1000),
                    _agent_order_id_for_perf,
                )
            except Exception:
                store_info = None
        if str((store_info or {}).get("platform") or "").lower() == "shopify":
            missing_variant = False
            for item in (order_request.items or []):
                if not getattr(item, "variant_id", None) or not str(getattr(item, "variant_id", "")).strip():
                    missing_variant = True
                    break
            if missing_variant:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "VARIANT_REQUIRED",
                        "message": "variant_id is required for Shopify checkout; select a SKU/variant before adding to cart.",
                    },
                )

        create_new_order_kwargs: Dict[str, Any] = {}
        try:
            create_new_order_params = inspect.signature(order_routes_module.create_new_order).parameters
            create_new_order_accepts_kwargs = any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in create_new_order_params.values()
            )
            if (
                "precomputed_quote_requirement" in create_new_order_params
                or create_new_order_accepts_kwargs
            ):
                create_new_order_kwargs["precomputed_quote_requirement"] = (require_quote, require_ctx)
            if (
                precomputed_loaded_quote is not None
                and (
                    "precomputed_loaded_quote" in create_new_order_params
                    or create_new_order_accepts_kwargs
                )
            ):
                create_new_order_kwargs["precomputed_loaded_quote"] = precomputed_loaded_quote
            if "precomputed_store_info" in create_new_order_params or create_new_order_accepts_kwargs:
                create_new_order_kwargs["precomputed_store_info"] = store_info_for_policy
        except (TypeError, ValueError):
            create_new_order_kwargs["precomputed_quote_requirement"] = (require_quote, require_ctx)
            if precomputed_loaded_quote is not None:
                create_new_order_kwargs["precomputed_loaded_quote"] = precomputed_loaded_quote
            create_new_order_kwargs["precomputed_store_info"] = store_info_for_policy

        # 调用标准订单创建 (serialize per-merchant to avoid concurrent order creation hazards)
        async with _get_order_create_lock(order_request.merchant_id):
            try:
                _t = time.perf_counter()
                order_response = await order_routes_module.create_new_order(
                    order_request,
                    background_tasks,
                    **create_new_order_kwargs,
                )
                _agent_order_id_for_perf = getattr(order_response, "order_id", None)
                logger.info(
                    "[AgentAPI][PERF] step=create_new_order duration_ms=%d order=%s",
                    int((time.perf_counter() - _t) * 1000),
                    _agent_order_id_for_perf,
                )
            except order_routes_module.OrderForQuoteExists as claimed:
                # The database guard: this quote already has its order. Answer with it if the
                # caller may replay it; otherwise the 409 stands. Never a second order.
                replay_response = await _replay_order_that_holds_quote(
                    order_request, claimed.order_id, **replay_owner
                )
                if replay_response:
                    _agent_order_id_for_perf = replay_response.get("order_id")
                    return replay_response
                raise
            except Exception as e:
                # `create_new_order` persists the order row before PSP creation.
                # On a transient DB-busy failure, first try to replay that persisted
                # order. Only if a lookup that SUCCEEDED found no order do we retry the
                # full create: a lookup that failed raises OrderCreateReplayUnavailable
                # (503) out of here, because the row may be there.
                if is_asyncpg_busy_error(e):
                    _t = time.perf_counter()
                    replay_response = await _load_replayable_agent_order_create_response_with_backoff(order_request, **replay_owner)
                    logger.info(
                        "[AgentAPI][PERF] step=_load_replayable_agent_order_create_response_with_backoff.initial duration_ms=%d order=%s",
                        int((time.perf_counter() - _t) * 1000),
                        _agent_order_id_for_perf,
                    )
                    if replay_response:
                        _agent_order_id_for_perf = replay_response.get("order_id") if isinstance(replay_response, dict) else None
                        return replay_response
                    try:
                        logger.warning(
                            "[agent_orders_create] transient asyncpg state; no replayable order found, retrying once"
                        )
                        _t = time.perf_counter()
                        await asyncio.sleep(0.05)
                        logger.info(
                            "[AgentAPI][PERF] step=asyncio.sleep.retry_backoff duration_ms=%d order=%s",
                            int((time.perf_counter() - _t) * 1000),
                            _agent_order_id_for_perf,
                        )
                    except Exception:
                        pass
                    try:
                        _t = time.perf_counter()
                        order_response = await order_routes_module.create_new_order(
                            order_request,
                            background_tasks,
                            **create_new_order_kwargs,
                        )
                        _agent_order_id_for_perf = getattr(order_response, "order_id", None)
                        logger.info(
                            "[AgentAPI][PERF] step=create_new_order.retry duration_ms=%d order=%s",
                            int((time.perf_counter() - _t) * 1000),
                            _agent_order_id_for_perf,
                        )
                    except order_routes_module.OrderForQuoteExists as claimed:
                        replay_response = await _replay_order_that_holds_quote(
                            order_request, claimed.order_id, **replay_owner
                        )
                        if replay_response:
                            _agent_order_id_for_perf = replay_response.get("order_id")
                            return replay_response
                        raise
                    except Exception as e2:
                        if is_asyncpg_busy_error(e2):
                            _t = time.perf_counter()
                            replay_response = await _load_replayable_agent_order_create_response_with_backoff(order_request, **replay_owner)
                            logger.info(
                                "[AgentAPI][PERF] step=_load_replayable_agent_order_create_response_with_backoff.retry duration_ms=%d order=%s",
                                int((time.perf_counter() - _t) * 1000),
                                _agent_order_id_for_perf,
                            )
                            if replay_response:
                                _agent_order_id_for_perf = replay_response.get("order_id") if isinstance(replay_response, dict) else None
                                return replay_response
                            raise db_busy_http_exception()
                        raise
                else:
                    raise

        _post_create_new_order_tail_started = time.perf_counter()

        # PCS v0.2-b (best-effort): emit internal fact for reducer replay (no PII).
        try:
            from services.pcs_fact_ingest import append_internal_fact_best_effort

            quote_meta = None
            try:
                if isinstance(order_request.metadata, dict):
                    pricing_quote = (order_request.metadata or {}).get("pricing_quote") or {}
                    if isinstance(pricing_quote, dict):
                        quote_meta = {
                            "quote_id": pricing_quote.get("quote_id"),
                            "quote_hash_sha256": pricing_quote.get("quote_hash_sha256"),
                        }
            except Exception:
                quote_meta = None

            _enqueue_agent_create_order_background_task(
                "append_internal_fact_best_effort",
                _agent_order_id_for_perf,
                lambda: append_internal_fact_best_effort(
                    merchant_id=str(order_request.merchant_id),
                    order_id=str(order_response.order_id),
                    fact_type="internal.order_created",
                    payload={
                        "order_id": str(order_response.order_id),
                        "merchant_id": str(order_request.merchant_id),
                        "quote_id": getattr(order_request, "quote_id", None)
                        or (quote_meta or {}).get("quote_id"),
                        "quote_hash_sha256": (quote_meta or {}).get("quote_hash_sha256"),
                        "currency": str(order_response.currency or order_request.currency or "USD"),
                        "total": float(order_response.total),
                        "psp": getattr(order_response, "psp", None),
                        "idempotency_key": getattr(order_request, "idempotency_key", None),
                    },
                    idempotency_key=getattr(order_request, "idempotency_key", None) or str(order_response.order_id),
                ),
            )
        except Exception:
            pass

        # Quote-first telemetry: quote successfully consumed by an order create.
        try:
            if getattr(order_request, "quote_id", None):
                from mvp.constants import EVENT_QUOTE_CONSUMED, SURFACE_BACKEND
                from mvp.events import emit_best_effort

                addr = getattr(order_request, "shipping_address", None)
                geo = None
                if addr is not None:
                    geo = {
                        "country": getattr(addr, "country", None),
                        "postal_code": getattr(addr, "postal_code", None),
                        "city": getattr(addr, "city", None),
                        "state": getattr(addr, "state", None),
                    }

                emit_best_effort(
                    event_type=EVENT_QUOTE_CONSUMED,
                    payload={
                        "stage": "order_create",
                        "merchant_id": getattr(order_request, "merchant_id", None),
                        "order_id": getattr(order_response, "order_id", None),
                        "quote_id": getattr(order_request, "quote_id", None),
                        "agent_id": getattr(context, "agent_id", None),
                    },
                    merchant_id=getattr(order_request, "merchant_id", None),
                    geo=geo,
                    surface=SURFACE_BACKEND,
                    adapter="agent_orders_create",
                    risk_tier="unknown",
                    idempotency_key=getattr(order_request, "idempotency_key", None)
                    or getattr(order_request, "quote_id", None),
                )
        except Exception:
            pass

        # MVP ledger event (best-effort): canonical order creation timeline entry.
        try:
            from mvp.ledger_events import emit_ledger_event_best_effort

            emit_ledger_event_best_effort(
                merchant_id=str(order_request.merchant_id),
                event_type="order_created",
                order_id=str(order_response.order_id),
                source={"type": "backend"},
                amount={"value": float(order_response.total), "currency": str(order_response.currency)},
                refs={
                    "payment_intent_id": getattr(order_response, "payment_intent_id", None),
                    "shopify_order_id": getattr(order_response, "shopify_order_id", None),
                },
                geo={
                    "country": getattr(order_request.shipping_address, "country", None),
                    "postal_code": getattr(order_request.shipping_address, "postal_code", None),
                    "city": getattr(order_request.shipping_address, "city", None),
                    "state": getattr(order_request.shipping_address, "state", None),
                }
                if getattr(order_request, "shipping_address", None) is not None
                else None,
                surface="backend",
                adapter="agent_orders_create",
                risk_tier=(order_request.metadata.get("mvp", {}).get("risk_tier") if isinstance(order_request.metadata, dict) else "unknown")
                or "unknown",
                idempotency_key=getattr(order_request, "idempotency_key", None) or str(order_response.order_id),
            )
        except Exception:
            pass
        
        # 计算订单总额
        order_amount = float(order_response.total)
        
        # 记录成功请求
        try:
            _enqueue_agent_create_order_background_task(
                "log_agent_request.success",
                _agent_order_id_for_perf,
                lambda: log_agent_request(
                    context=context,
                    status_code=200,
                    merchant_id=order_request.merchant_id,
                    order_id=order_response.order_id,
                    order_amount=order_amount,
                    # The one call that counts an order (agents.total_orders/total_gmv). A test
                    # order (services/test_traffic.py) is not counted while stamping is on.
                    order_created=not _is_stamped_test_order_create(order_request.merchant_id),
                ),
            )
        except Exception as log_error:
            logger.warning(f"[agent_orders_create] usage logging failed after order create: {log_error}")
        # 记录购买事件（best-effort，与业务逻辑解耦）
        try:
            # Try to infer basic product identifiers from order items metadata
            from db.agent_product_events import log_product_events

            events = []
            for item in order_request.items or []:
                meta = item.metadata or {}
                platform = meta.get("platform")
                platform_product_id = meta.get("platform_product_id") or meta.get(
                    "product_id"
                )
                if not platform_product_id:
                    continue
                events.append(
                    {
                        "agent_id": getattr(context, "agent_id", None),
                        "session_id": getattr(context, "session_id", None),
                        "event_type": "purchase",
                        "endpoint": "/agent/v1/orders/create",
                        "query": None,
                        "merchant_id": order_request.merchant_id,
                        "platform": platform,
                        "platform_product_id": str(platform_product_id),
                        "ranking_score": None,
                        "position": None,
                        "quality_content_score": None,
                        "quality_model_readiness": None,
                    }
                )
            if events:
                _enqueue_agent_create_order_background_task(
                    "log_product_events",
                    _agent_order_id_for_perf,
                    lambda events=events: log_product_events(events),
                )
        except Exception as e:
            logger.debug(f"Failed to log purchase events: {e}", exc_info=True)
        
        # STEP 3: Record governance metrics (success)
        success = True

        # MVP measurement scaffolding: record checkout success for order creation stage.
        try:
            from mvp.constants import EVENT_CHECKOUT_SUCCEEDED, SURFACE_BACKEND
            from mvp.events import emit_best_effort

            addr = getattr(order_request, "shipping_address", None)
            geo = None
            if addr is not None:
                geo = {
                    "country": getattr(addr, "country", None),
                    "postal_code": getattr(addr, "postal_code", None),
                    "city": getattr(addr, "city", None),
                    "state": getattr(addr, "state", None),
                }

            brief_id = None
            brief_schema_version = None
            try:
                meta = getattr(order_request, "metadata", None)
                if isinstance(meta, dict):
                    brief_id = meta.get("brief_id") or meta.get("briefId") or None
                    brief_schema_version = meta.get("brief_schema_version") or meta.get("briefSchemaVersion") or None
            except Exception:
                pass

            emit_best_effort(
                event_type=EVENT_CHECKOUT_SUCCEEDED,
                payload={
                    "stage": "order_create",
                    "merchant_id": getattr(order_request, "merchant_id", None),
                    "order_id": order_response.order_id,
                    "quote_id": getattr(order_request, "quote_id", None),
                    "currency": order_response.currency,
                    "total": float(order_response.total),
                    "psp": getattr(order_response, "psp", None),
                    **({"brief_id": brief_id} if brief_id else {}),
                    **({"brief_schema_version": brief_schema_version} if brief_schema_version else {}),
                },
                merchant_id=getattr(order_request, "merchant_id", None),
                geo=geo,
                surface=SURFACE_BACKEND,
                adapter="agent_orders_create",
                risk_tier="unknown",
                idempotency_key=order_response.order_id,
            )
        except Exception:
            pass
        
        # 返回简化的响应给 Agent（统一支付协议）
        # 从标准 OrderResponse 中提取 PSP 信息和统一的 payment_action
        psp_type = order_response.psp or "stripe"
        payment_action_obj = order_response.payment_action
        payment_action: Optional[dict] = None
        if payment_action_obj is not None:
            try:
                # Pydantic model -> dict for JSON response
                payment_action = payment_action_obj.model_dump()
            except Exception:
                # 防御性：即使序列化失败也不要影响下游
                payment_action = None
        
        # 根据 PSP 类型生成说明文案，兼容旧的 Stripe 提示
        payment_instructions = _format_agent_order_payment_instructions(
            psp_type,
            payment_action,
            getattr(order_response, "client_secret", None),
        )
        
        # 返回简化的响应给 Agent
        response = {
            "status": "success",
            "order_id": order_response.order_id,
            "merchant_id": order_request.merchant_id,
            "total": str(order_response.total),  # 保留兼容 (deprecated)
            "total_amount": float(order_response.total),  # 新增：标准字段
            "currency": order_response.currency,
            # Phase 0: explicit currency terminology (non-MoR path).
            # Presentment currency is the platform-authoritative quote currency (when quote-first),
            # charge currency is the currency used for PSP charge (currently same as order_response.currency),
            # settlement currency may be configured via employee settlement rules (not returned here yet).
            "presentment_currency": order_response.currency,
            "charge_currency": order_response.currency,
            "settlement_currency": None,
            "payment": {
                "psp": psp_type,
                "client_secret": order_response.client_secret,
                "payment_intent_id": order_response.payment_intent_id,
                "payment_action": payment_action,
                "instructions": payment_instructions,
            },
            "tracking": {
                "agent_session_id": order_request.agent_session_id,
                "created_at": order_response.created_at.isoformat()
            },
            **commerce_policy.response_fields(),
        }

        # Attach computed offers + preflight to response when available (additive; safe for existing clients).
        try:
            if offers is not None:
                response["offers"] = [o.model_dump(mode="json") for o in offers]
            if preflight is not None:
                response["preflight"] = [p.model_dump(mode="json") for p in preflight]
        except Exception:
            pass

        # If quote-first snapshot is present in order metadata, return it to client for UI rendering.
        try:
            from db.orders import get_order

            raw = await get_order(order_response.order_id)
            meta = (raw or {}).get("metadata") or {}
            execution_policy = meta.get("execution_policy") if isinstance(meta.get("execution_policy"), dict) else None
            if meta.get("commerce_path"):
                response["commerce_path"] = meta.get("commerce_path")
            if execution_policy:
                response["execution_policy"] = execution_policy
            if "legacy_or_fallback" in meta:
                response["legacy_or_fallback"] = bool(meta.get("legacy_or_fallback"))
            if meta.get("validation_authority"):
                response["validation_authority"] = meta.get("validation_authority")
            pricing_quote = meta.get("pricing_quote")
            if pricing_quote:
                response["pricing"] = pricing_quote.get("pricing")
                response["promotion_lines"] = pricing_quote.get("promotion_lines") or []
                response["discount_evidence"] = pricing_quote.get("discount_evidence") or {}
                response["payment_offer_evidence"] = pricing_quote.get("payment_offer_evidence") or {}
                response["payment_pricing"] = pricing_quote.get("payment_pricing") or {}
                response["savings_presentation"] = pricing_quote.get("savings_presentation") or {}
                response["line_items"] = pricing_quote.get("line_items") or []
                response["quote"] = {
                    "quote_id": pricing_quote.get("quote_id"),
                    "expires_at": pricing_quote.get("expires_at"),
                    "engine": pricing_quote.get("engine"),
                    "engine_ref": pricing_quote.get("engine_ref"),
                }
                # Override presentment/charge currency when quote snapshot is available.
                q_currency = (
                    pricing_quote.get("charge_currency")
                    or pricing_quote.get("presentment_currency")
                    or pricing_quote.get("currency")
                )
                if q_currency:
                    response["presentment_currency"] = q_currency
                    response["charge_currency"] = q_currency
                q_settlement = pricing_quote.get("settlement_currency")
                if q_settlement:
                    response["settlement_currency"] = q_settlement
        except Exception:
            # Best-effort: do not break order creation if quote metadata read fails.
            pass

        try:
            from services.agent_decision_event_store import record_checkout_decision
            from services.protocols import DEFAULT_PROTOCOL

            refs = _extract_decision_product_refs(order_request.metadata)
            pricing_quote = (
                order_request.metadata.get("pricing_quote")
                if isinstance(order_request.metadata, dict)
                and isinstance(order_request.metadata.get("pricing_quote"), dict)
                else {}
            )

            async def _record_checkout_decision() -> None:
                try:
                    await record_checkout_decision(
                        checkout_decision_id=decision_layer_checkout_decision_id,
                        decision_id=decision_layer_decision_id,
                        order_id=str(order_response.order_id),
                        merchant_id=str(order_request.merchant_id),
                        content_key=refs.get("content_key"),
                        catalog_offer_id=refs.get("catalog_offer_id"),
                        purchase_route=commerce_policy.commerce_path,
                        quote_context={
                            "quote_id": getattr(order_request, "quote_id", None),
                            "quote_hash_sha256": pricing_quote.get("quote_hash_sha256"),
                            "currency": pricing_quote.get("currency") or order_response.currency,
                            "total": float(order_response.total),
                        },
                        psp_context={
                            "psp": psp_type,
                            "payment_intent_id": order_response.payment_intent_id,
                            "selected_payment_offer_id": getattr(order_request, "selected_payment_offer_id", None),
                        },
                        protocol=DEFAULT_PROTOCOL,
                    )
                except Exception:
                    logger.debug("checkout decision event enqueue failed", exc_info=True)

            asyncio.create_task(_record_checkout_decision())
            logger.info(
                "[AgentAPI][PERF] step=record_checkout_decision.enqueued duration_ms=0 order=%s",
                _agent_order_id_for_perf,
            )
        except Exception:
            logger.debug("checkout decision event scheduling failed", exc_info=True)

        # Store idempotency record (best-effort).
        _enqueue_agent_create_order_background_task(
            "_cache_agent_order_create_response_best_effort",
            _agent_order_id_for_perf,
            lambda: _cache_agent_order_create_response_best_effort(
                getattr(order_request, "idempotency_key", None),
                response,
                **replay_owner,
            ),
        )

        try:
            from services.agent_webhook_service import emit_agent_webhook_event

            background_tasks.add_task(
                emit_agent_webhook_event,
                context.agent_id,
                event_type="order.created",
                payload={
                    "order_id": order_response.order_id,
                    "merchant_id": order_request.merchant_id,
                    "total_amount": float(order_response.total),
                    "currency": order_response.currency,
                    "payment_intent_id": order_response.payment_intent_id,
                },
            )
        except Exception:
            pass

        logger.info(
            "[AgentAPI][PERF] step=post_create_new_order_tail_total duration_ms=%d order=%s",
            int((time.perf_counter() - _post_create_new_order_tail_started) * 1000),
            _agent_order_id_for_perf,
        )
        
        return response
        
    except HTTPException as e:
        success = False
        # A 5xx that wraps a busy database error (a helper turned the busy error into its own
        # 500) is answered as the retriable 503 instead. This used to be written as a `raise`
        # inside `try/except Exception: pass`, which swallowed it, so the 500 left as a 500.
        # Only a 5xx is converted: a 4xx with a busy error somewhere behind it is a refusal that
        # was decided (e.g. the 409 for a quote that already has its order) and stays as it is,
        # and a 503 already says "retry" (and may name why). No lookup and no create happens here.
        busy_as_503: Optional[HTTPException] = None
        if e.status_code >= 500 and e.status_code != 503 and is_asyncpg_busy_error(e):
            busy_as_503 = db_busy_http_exception()
        # Quote-first telemetry: capture quote drift diagnostics distribution (no PII).
        try:
            detail = getattr(e, "detail", None)
            if isinstance(detail, dict) and detail.get("error") == "QUOTE_MISMATCH":
                from mvp.constants import EVENT_QUOTE_DRIFT_DETECTED, SURFACE_BACKEND
                from mvp.events import emit_best_effort

                addr = getattr(order_request, "shipping_address", None)
                geo = None
                if addr is not None:
                    geo = {
                        "country": getattr(addr, "country", None),
                        "postal_code": getattr(addr, "postal_code", None),
                        "city": getattr(addr, "city", None),
                        "state": getattr(addr, "state", None),
                    }

                emit_best_effort(
                    event_type=EVENT_QUOTE_DRIFT_DETECTED,
                    payload={
                        "stage": "order_create",
                        "merchant_id": getattr(order_request, "merchant_id", None),
                        "quote_id": getattr(order_request, "quote_id", None),
                        "agent_id": getattr(context, "agent_id", None),
                        "debug_id": detail.get("debug_id"),
                        "drift": detail.get("details") if isinstance(detail.get("details"), dict) else None,
                    },
                    merchant_id=getattr(order_request, "merchant_id", None),
                    geo=geo,
                    surface=SURFACE_BACKEND,
                    adapter="agent_orders_create",
                    risk_tier="unknown",
                    idempotency_key=getattr(order_request, "idempotency_key", None)
                    or getattr(order_request, "quote_id", None)
                    or getattr(order_request, "agent_session_id", None),
                )
        except Exception:
            pass
        try:
            from mvp.constants import EVENT_CHECKOUT_FAILED, SURFACE_BACKEND
            from mvp.events import emit_best_effort

            addr = getattr(order_request, "shipping_address", None)
            geo = None
            if addr is not None:
                geo = {
                    "country": getattr(addr, "country", None),
                    "postal_code": getattr(addr, "postal_code", None),
                    "city": getattr(addr, "city", None),
                    "state": getattr(addr, "state", None),
                }

            brief_id = None
            brief_schema_version = None
            try:
                meta = getattr(order_request, "metadata", None)
                if isinstance(meta, dict):
                    brief_id = meta.get("brief_id") or meta.get("briefId") or None
                    brief_schema_version = meta.get("brief_schema_version") or meta.get("briefSchemaVersion") or None
            except Exception:
                pass

            emit_best_effort(
                event_type=EVENT_CHECKOUT_FAILED,
                payload={
                    "stage": "order_create",
                    "merchant_id": getattr(order_request, "merchant_id", None),
                    "quote_id": getattr(order_request, "quote_id", None),
                    "error_status": getattr(e, "status_code", None),
                    "error": str(e.detail)[:500],
                    **({"brief_id": brief_id} if brief_id else {}),
                    **({"brief_schema_version": brief_schema_version} if brief_schema_version else {}),
                },
                merchant_id=getattr(order_request, "merchant_id", None),
                geo=geo,
                surface=SURFACE_BACKEND,
                adapter="agent_orders_create",
                risk_tier="unknown",
                idempotency_key=getattr(order_request, "quote_id", None) or getattr(order_request, "agent_session_id", None),
            )
        except Exception:
            pass
        try:
            error_status_code = e.status_code
            error_detail = e.detail
            _enqueue_agent_create_order_background_task(
                "log_agent_request.http_error",
                _agent_order_id_for_perf,
                lambda error_status_code=error_status_code, error_detail=error_detail: log_agent_request(
                    context=context,
                    status_code=error_status_code,
                    merchant_id=order_request.merchant_id,
                    error_message=error_detail,
                ),
            )
        except Exception as log_error:
            logger.warning(f"[agent_orders_create] usage logging failed for order create HTTP error: {log_error}")
        if busy_as_503 is not None:
            raise busy_as_503 from e
        raise
    except Exception as e:
        success = False
        if is_asyncpg_busy_error(e):
            replay_response = await _load_replayable_agent_order_create_response_with_backoff(order_request, **replay_owner)
            if replay_response:
                return replay_response
            raise db_busy_http_exception()
        logger.error(f"Agent order creation error: {e}")
        try:
            from mvp.constants import EVENT_CHECKOUT_FAILED, SURFACE_BACKEND
            from mvp.events import emit_best_effort

            addr = getattr(order_request, "shipping_address", None)
            geo = None
            if addr is not None:
                geo = {
                    "country": getattr(addr, "country", None),
                    "postal_code": getattr(addr, "postal_code", None),
                    "city": getattr(addr, "city", None),
                    "state": getattr(addr, "state", None),
                }

            brief_id = None
            brief_schema_version = None
            try:
                meta = getattr(order_request, "metadata", None)
                if isinstance(meta, dict):
                    brief_id = meta.get("brief_id") or meta.get("briefId") or None
                    brief_schema_version = meta.get("brief_schema_version") or meta.get("briefSchemaVersion") or None
            except Exception:
                pass

            emit_best_effort(
                event_type=EVENT_CHECKOUT_FAILED,
                payload={
                    "stage": "order_create",
                    "merchant_id": getattr(order_request, "merchant_id", None),
                    "quote_id": getattr(order_request, "quote_id", None),
                    "error_status": 500,
                    "error": str(e)[:500],
                    **({"brief_id": brief_id} if brief_id else {}),
                    **({"brief_schema_version": brief_schema_version} if brief_schema_version else {}),
                },
                merchant_id=getattr(order_request, "merchant_id", None),
                geo=geo,
                surface=SURFACE_BACKEND,
                adapter="agent_orders_create",
                risk_tier="unknown",
                idempotency_key=getattr(order_request, "quote_id", None) or getattr(order_request, "agent_session_id", None),
            )
        except Exception:
            pass
        try:
            error_message = str(e)
            _enqueue_agent_create_order_background_task(
                "log_agent_request.exception",
                _agent_order_id_for_perf,
                lambda error_message=error_message: log_agent_request(
                    context=context,
                    status_code=500,
                    merchant_id=order_request.merchant_id,
                    error_message=error_message,
                ),
            )
        except Exception as log_error:
            logger.warning(f"[agent_orders_create] usage logging failed for order create exception: {log_error}")
        raise HTTPException(status_code=500, detail=f"Order creation internal error: {str(e)}")
    finally:
        logger.info(
            "[AgentAPI][PERF] step=agent_create_order_total duration_ms=%d order=%s",
            int((time.perf_counter() - _agent_order_started) * 1000),
            _agent_order_id_for_perf,
        )
        # STEP 3: Record governance metrics (always executed)
        latency_ms = int((time.time() - start_time) * 1000)
        _enqueue_agent_create_order_background_task(
            "agent_governance.record_response",
            _agent_order_id_for_perf,
            lambda latency_ms=latency_ms, success=success: agent_governance.record_response(
                agent_id=context.agent_id,
                latency_ms=latency_ms,
                success=success,
            ),
        )


@router.post("/orders/{order_id}/confirm-payment")
async def agent_confirm_payment(
    order_id: str,
    background_tasks: BackgroundTasks,
    context: AgentContext = Depends(get_agent_context),
):
    """确认支付并触发 Shopify 订单创建（Agent 调用）"""
    try:
        from services.agent_governance import agent_governance
        from routes.order_routes import (
            _resolve_order_psp_adapter,
            finalize_authorized_payment_order,
            get_order,
            log_order_event,
            mark_order_paid,
            order_uses_authorization_first_payment,
            verify_order_payment_succeeded,
        )
        from services.merchant_store_service import get_primary_store
        from services.pcs_evidence_pack_service import create_order_snapshot_evidence_pack
        
        order = await get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        if not context.can_access_merchant(order["merchant_id"]):
            raise HTTPException(status_code=403, detail="Not authorized for this order")

        # AGENT_PAYMENT_ORDER_OWNER_CHECK (default off): a payment is confirmed, captured and the
        # order marked paid only for the order's owner. Before the PSP is asked anything, before
        # any write, and before any answer below that carries the order's payment state or its
        # payment intent id.
        owner_check_mode = order_owner_check_mode()
        if owner_check_mode != ORDER_OWNER_CHECK_OFF:
            check_order_owner(order, context, route=ROUTE_PAYMENT_CONFIRM, mode=owner_check_mode)

        await validate_request_compat(agent_governance, context.agent_id, fail_closed=True)

        store_info = await get_primary_store(order["merchant_id"])
        can_shopify_sync = bool(store_info) and str((store_info or {}).get("platform") or "").strip().lower() == "shopify" and bool(
            str((store_info or {}).get("api_key") or "").strip()
        )

        normalized_payment_status, payment_status_raw, payment_action, surface_contract = _resolve_confirm_payment_contract(order)
        auth_first_flow = order_uses_authorization_first_payment(order)

        if normalized_payment_status in _TERMINAL_CONFIRM_PAYMENT_STATUSES:
            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=order["merchant_id"],
                order_id=order_id,
            )

            return {
                "status": normalized_payment_status,
                "message": "Payment failed and cannot be confirmed again"
                if normalized_payment_status == "payment_failed"
                else "Payment is already in a terminal state",
                "order_id": order_id,
                "payment_intent_id": order.get("payment_intent_id"),
                "payment_status": normalized_payment_status,
                **({"payment_status_raw": payment_status_raw} if payment_status_raw else {}),
                "confirmation_owner": "backend",
                "requires_client_confirmation": False,
                "payment_action": None,
                "shopify_sync": "not_started",
            }

        if auth_first_flow and normalized_payment_status != "paid":
            order_metadata = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
            payment_flow = order_metadata.get("payment_flow") if isinstance(order_metadata.get("payment_flow"), dict) else {}
            auth_first_psp = str((payment_flow or {}).get("psp") or order.get("psp_used") or "").strip().lower()
            if auth_first_psp == "paypal":
                psp_type, psp_adapter = await _resolve_order_psp_adapter(order)
                confirm_ok, confirm_status, confirm_error = await psp_adapter.confirm_payment(
                    payment_intent_id=str(order.get("payment_intent_id") or ""),
                    payment_method_id=f"agent_confirm_payment:{order_id}",
                )
                if not confirm_ok:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "PAYPAL_AUTHORIZATION_CONFIRMATION_FAILED",
                            "message": "PayPal approval could not be converted into an authorization.",
                            "order_id": order_id,
                            "payment_intent_id": order.get("payment_intent_id"),
                            "psp_type": psp_type,
                            "psp_status": confirm_status,
                            **({"psp_error": confirm_error} if confirm_error else {}),
                        },
                    )
            auth_result = await finalize_authorized_payment_order(
                order_id,
                order=order,
                source_event="agent_confirm_payment",
            )
            auth_status = str(auth_result.get("status") or "").strip().lower()
            if auth_status in {"success", "already_captured", "already_paid"}:
                background_tasks.add_task(
                    log_agent_request,
                    context=context,
                    status_code=200,
                    merchant_id=order["merchant_id"],
                    order_id=order_id,
                )
                response = {
                    "status": "success",
                    "message": "Payment authorized, merchant order created, and payment captured",
                    "order_id": order_id,
                    "payment_intent_id": order.get("payment_intent_id"),
                    "payment_status": "paid",
                    "authorization_first": True,
                    "shopify_sync": "completed",
                    "linked_merchant_order": auth_result.get("linked_merchant_order"),
                }
                _maybe_enqueue_order_confirmation_email(background_tasks=background_tasks, order=order)
                return response
            if auth_status.startswith("merchant_order_failed") or auth_status == "payment_capture_failed":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "AUTHORIZATION_FIRST_FINALIZATION_FAILED",
                        "message": "Payment was authorized, but merchant-order writeback or capture did not complete.",
                        "order_id": order_id,
                        "result": auth_result,
                    },
                )

        if surface_contract.get("confirmation_owner") == "client" and normalized_payment_status != "paid":
            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=order["merchant_id"],
                order_id=order_id,
            )

            return {
                "status": "pending",
                "message": "Waiting for authoritative PSP confirmation before marking payment as paid",
                "order_id": order_id,
                "payment_intent_id": order.get("payment_intent_id"),
                "payment_status": "pending",
                **({"payment_status_raw": payment_status_raw} if payment_status_raw else {}),
                "confirmation_owner": surface_contract.get("confirmation_owner"),
                "requires_client_confirmation": bool(surface_contract.get("requires_client_confirmation")),
                "payment_action": {
                    **(payment_action or {}),
                    "submit_owner": surface_contract.get("submit_owner"),
                    "component_kind": surface_contract.get("component_kind"),
                    "supported_in_shopping_ui": bool(surface_contract.get("supported_in_shopping_ui")),
                }
                if payment_action
                else None,
                "shopify_sync": "waiting_for_psp_confirmation" if can_shopify_sync else "not_configured",
            }

        already_paid = normalized_payment_status == "paid"
        if already_paid:
            if not order.get("shopify_order_id") and can_shopify_sync:
                try:
                    await log_order_event(
                        event_type="shopify_sync_retry_requested",
                        order_id=order_id,
                        merchant_id=order["merchant_id"],
                        total_amount=float(order.get("total") or 0),
                        currency=str(order.get("currency") or "USD"),
                        metadata={"requested_by": "agent_confirm_payment"},
                    )
                except Exception:
                    pass

                await enqueue_merchant_order_create(
                    order_id=order_id,
                    merchant_id=order["merchant_id"],
                )

                background_tasks.add_task(
                    log_agent_request,
                    context=context,
                    status_code=200,
                    merchant_id=order["merchant_id"],
                    order_id=order_id,
                )

                response = {
                    "status": "success",
                    "message": "Order already paid; Shopify sync initiated",
                    "order_id": order_id,
                    "payment_intent_id": order.get("payment_intent_id"),
                    "shopify_sync": "initiated",
                }
                _maybe_enqueue_order_confirmation_email(background_tasks=background_tasks, order=order)
                return response

            background_tasks.add_task(
                log_agent_request,
                context=context,
                status_code=200,
                merchant_id=order["merchant_id"],
                order_id=order_id,
            )

            response = {
                "status": "success",
                "message": "Order already paid",
                "order_id": order_id,
                "payment_intent_id": order.get("payment_intent_id"),
                "shopify_sync": "already_linked" if order.get("shopify_order_id") else ("not_configured" if not can_shopify_sync else "missing_shopify_order_id"),
                "shopify_order_id": order.get("shopify_order_id"),
            }
            _maybe_enqueue_order_confirmation_email(background_tasks=background_tasks, order=order)
            return response

        payment_verified, psp_status, psp_error = await verify_order_payment_succeeded(order)
        if not payment_verified:
            try:
                await log_order_event(
                    event_type="payment_confirm_rejected",
                    order_id=order_id,
                    merchant_id=order["merchant_id"],
                    total_amount=float(order.get("total") or 0),
                    currency=str(order.get("currency") or "USD"),
                    metadata={
                        "payment_intent_id": order.get("payment_intent_id"),
                        "psp_status": psp_status,
                        "error": psp_error,
                        "confirmed_by": "agent",
                    },
                )
            except Exception:
                pass
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "PAYMENT_NOT_SUCCEEDED",
                    "message": "PSP payment is not succeeded; refusing to mark the order paid or sync it to Shopify.",
                    "order_id": order_id,
                    "payment_intent_id": order.get("payment_intent_id"),
                    "psp_status": psp_status,
                    **({"psp_error": psp_error} if psp_error else {}),
                },
                headers={"X-Error-Code": "PAYMENT_NOT_SUCCEEDED"},
            )

        await mark_order_paid(order_id)

        # PCS: freeze order snapshot evidence (best-effort; does not block confirm)
        try:
            await create_order_snapshot_evidence_pack(order_id, triggered_by="agent_confirm_payment")
        except Exception as e:
            logger.warning(f"PCS evidence snapshot failed for {order_id}: {e}")

        # Legacy Phase 5.5/6 merchant→agent commission dispatch was removed
        # 2026-05-23. See docs/monetization/LEGACY_COMMISSION_SYSTEM_AUDIT.md.
        # v1.3 attribution + T9 stamping fire from
        # services.psp_payment_finalizer.finalize_payment_success on every
        # paid order (including agent-confirmed ones); no second dispatch
        # needed here.

        # 记录支付成功事件（best-effort; do not fail confirm if event logging hits DB busy）
        funnel_event_ids = []
        try:
            funnel_event_ids = await log_order_event(
                event_type="payment_succeeded",
                order_id=order_id,
                merchant_id=order["merchant_id"],
                total_amount=float(order["total"]),
                currency=str(order["currency"]),
                metadata={
                    "payment_intent_id": order.get("payment_intent_id"),
                    "amount": float(order["total"]),
                    "currency": order["currency"],
                    "confirmed_by": "agent",
                },
            )
        except Exception:
            pass

        try:
            from services.agent_decision_event_store import record_funnel_link
            from services.commerce_attribution_service import (
                get_order_attribution_edge_id,
            )
            from services.protocols import DEFAULT_PROTOCOL

            order_metadata = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
            decision_id = _extract_decision_id_from_metadata(order_metadata)
            checkout_decision_id = _extract_checkout_decision_id_from_metadata(order_metadata)
            refs = _extract_decision_product_refs(order_metadata)
            for funnel_event_id in funnel_event_ids or []:
                async def _record_funnel_link(fid: str) -> None:
                    try:
                        # P0.3: FK-safe bridge to the GMV-bearing attribution
                        # edge (None when the order has no edge). Resolved inside
                        # the task so it never blocks the confirm-payment reply.
                        edge_id = await get_order_attribution_edge_id(order_id)
                        await record_funnel_link(
                            decision_id=decision_id,
                            funnel_event_id=fid,
                            checkout_decision_id=checkout_decision_id,
                            content_key=refs.get("content_key"),
                            catalog_offer_id=refs.get("catalog_offer_id"),
                            commerce_attribution_edge_id=edge_id,
                            merchant_id=str(order.get("merchant_id") or ""),
                            protocol=DEFAULT_PROTOCOL,
                        )
                    except Exception:
                        logger.debug("decision funnel link enqueue failed", exc_info=True)

                asyncio.create_task(_record_funnel_link(str(funnel_event_id)))
        except Exception:
            logger.debug("decision funnel link scheduling failed", exc_info=True)

        if can_shopify_sync:
            await enqueue_merchant_order_create(
                order_id=order_id,
                merchant_id=order["merchant_id"],
            )

        try:
            from services.agent_webhook_service import emit_agent_webhook_event

            background_tasks.add_task(
                emit_agent_webhook_event,
                context.agent_id,
                event_type="order.payment_succeeded",
                payload={
                    "order_id": order_id,
                    "merchant_id": order["merchant_id"],
                    "total_amount": float(order["total"]),
                    "currency": order["currency"],
                    "payment_intent_id": order.get("payment_intent_id"),
                },
            )
        except Exception:
            pass
        
        # 记录请求
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=200,
            merchant_id=order["merchant_id"],
            order_id=order_id
        )
        
        response = {
            "status": "success",
            "message": "Payment confirmed, Shopify order creation initiated" if can_shopify_sync else "Payment confirmed",
            "order_id": order_id,
            "payment_intent_id": order.get("payment_intent_id"),
            "shopify_sync": "initiated" if can_shopify_sync else "not_configured",
        }
        _maybe_enqueue_order_confirmation_email(background_tasks=background_tasks, order=order)
        return response
        
    except HTTPException:
        raise
    except Exception as e:
        if is_asyncpg_busy_error(e):
            raise db_busy_http_exception()
        logger.error(f"Agent payment confirmation error: {e}")
        raise HTTPException(status_code=500, detail=f"Payment confirmation failed: {str(e)}")


@router.get("/orders/events")
async def agent_list_order_events(
    background_tasks: BackgroundTasks,
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    wait_ms: int = Query(default=0, ge=0, le=25_000),
    merchant_id: Optional[str] = None,
    order_id: Optional[str] = None,
    buyer_ref: Optional[str] = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    return await _agent_list_order_events_impl(
        background_tasks=background_tasks,
        after_id=after_id,
        limit=limit,
        wait_ms=wait_ms,
        merchant_id=merchant_id,
        order_id=order_id,
        buyer_ref=buyer_ref,
        context=context,
        agent_user=agent_user,
    )


@router.get("/orders/{order_id}")
async def agent_get_order(
    order_id: str,
    background_tasks: BackgroundTasks,
    buyer_ref: Optional[str] = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    """获取订单状态"""
    try:
        # 获取订单
        order = await get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        # Always enforce agent ownership for Agent API calls.
        if str(order.get("agent_id") or "") != str(context.agent_id):
            raise HTTPException(status_code=403, detail="Not authorized for this order")

        # If the order is attributed to a verified agent-user, require that identity.
        stored_agent_user_ref = _order_agent_user_ref(order)
        if stored_agent_user_ref:
            if not agent_user or not _agent_user_matches_order_ref(stored_ref=stored_agent_user_ref, agent_user=agent_user):
                raise HTTPException(status_code=403, detail="Not authorized for this order")
        # Legacy compatibility: allow access by buyer_ref even when X-Agent-User-JWT is present,
        # as long as the order itself is not agent-user-attributed.
        elif buyer_ref:
            stored = (order.get("metadata") or {}).get("buyer_ref")
            allowed_refs = await resolve_buyer_ref_sources(context.agent_id, str(buyer_ref))
            if str(stored or "") not in allowed_refs:
                raise HTTPException(status_code=403, detail="Not authorized for this order")
        else:
            # Legacy access: validate merchant access.
            if not context.can_access_merchant(order["merchant_id"]):
                raise HTTPException(status_code=403, detail="Not authorized for this order")
        
        # 记录请求
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=200,
            merchant_id=order["merchant_id"],
            order_id=order_id
        )
        
        # 返回订单信息（包含必要字段用于 Shopify 同步）
        return {
            "status": "success",
            "order": {
                "order_id": order["order_id"],
                "merchant_id": order["merchant_id"],
                "customer_email": order["customer_email"],
                "items": order.get("items", []),
                "shipping_address": order.get("shipping_address"),
                "status": order["status"],
                "payment_status": order["payment_status"],
                "fulfillment_status": order.get("fulfillment_status"),
                "total": str(order["total"]),
                "total_refunded": str(order.get("total_refunded") or 0),
                "currency": order["currency"],
                "shopify_order_id": order.get("shopify_order_id"),
                "tracking_number": order.get("tracking_number"),
                "created_at": order["created_at"],
                "updated_at": order.get("updated_at"),
                "confirmed_at": order.get("confirmed_at"),
                "refund": build_order_refund_tracking_payload(
                    order,
                    psp_used=order.get("psp_used"),
                ),
            }
        }
        
    except HTTPException as e:
        await log_agent_request(
            context=context,
            status_code=e.status_code,
            error_message=e.detail
        )
        raise
    except Exception as e:
        logger.error(f"Agent get order error: {e}")
        await log_agent_request(
            context=context,
            status_code=500,
            error_message=str(e)
        )
        raise HTTPException(status_code=500, detail="Failed to get order")


class IssueOrderReviewInvitationsRequest(BaseModel):
    platform_product_id: Optional[str] = None
    variant_id: Optional[str] = None
    ttl_seconds: int = Field(24 * 3600, ge=300, le=7 * 24 * 3600)


@router.post("/orders/{order_id}/reviews/invitations")
async def agent_issue_review_invitations_from_order(
    order_id: str,
    body: IssueOrderReviewInvitationsRequest,
    response: Response,
    buyer_ref: Optional[str] = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    """
    Mint browser-safe invitation_token(s) for a paid order.

    This endpoint is intended for checkout/order detail UIs to offer "Write a review"
    without exposing internal issuer keys to browsers. Tokens are single-use via the
    exchange endpoint and can be minted per line-item (product/variant).
    """
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"

    order = await get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if str(order.get("agent_id") or "") != str(context.agent_id):
        raise HTTPException(status_code=403, detail="Not authorized for this order")

    stored_agent_user_ref = _order_agent_user_ref(order)
    if stored_agent_user_ref:
        if not agent_user or not _agent_user_matches_order_ref(stored_ref=stored_agent_user_ref, agent_user=agent_user):
            raise HTTPException(status_code=403, detail="Not authorized for this order")
    elif buyer_ref:
        stored = (order.get("metadata") or {}).get("buyer_ref")
        allowed_refs = await resolve_buyer_ref_sources(context.agent_id, str(buyer_ref))
        if str(stored or "") not in allowed_refs:
            raise HTTPException(status_code=403, detail="Not authorized for this order")

    return await mint_invitations_from_paid_order(
        merchant_id=str(order.get("merchant_id") or "").strip(),
        order=order,
        ttl_seconds=int(body.ttl_seconds),
        platform_product_id=body.platform_product_id,
        variant_id=body.variant_id,
        verification="verified_buyer",
    )


@router.get("/orders")
async def agent_list_orders(
    background_tasks: BackgroundTasks,
    merchant_id: Optional[str] = None,
    buyer_ref: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = Query(default=20, le=100),
    offset: int = Query(default=0, ge=0),
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    """
    列出 Agent 创建的订单
    
    可以按商户或状态过滤
    """
    try:
        # 如果指定了商户，验证访问权限
        if merchant_id and not context.can_access_merchant(merchant_id):
            raise HTTPException(status_code=403, detail="Not authorized for this merchant")
        
        # 构建查询 - use agent_id column directly
        query = f"""
            SELECT * FROM orders 
            WHERE agent_id = :agent_id
        """
        params = {"agent_id": context.agent_id}
        
        if merchant_id:
            query += " AND merchant_id = :merchant_id"
            params["merchant_id"] = merchant_id
        
        if status:
            query += " AND status = :status"
            params["status"] = status

        buyer_filter_sql = None
        buyer_filter_params: Dict[str, Any] = {}
        if buyer_ref:
            allowed_refs = await resolve_buyer_ref_sources(context.agent_id, str(buyer_ref))
            placeholders, extra = build_in_params("buyer_ref", allowed_refs)
            if placeholders:
                buyer_filter_sql = f"(metadata ->> 'buyer_ref') IN ({placeholders})"
                buyer_filter_params.update(extra)

        agent_user_ref_expr = "COALESCE(metadata ->> 'agent_user_ref', metadata ->> 'agentUserRef')"

        # Compatibility: when both are present, union agent_user_ref + buyer_ref legacy orders.
        agent_user_filter_sql = None
        if agent_user:
            agent_user_filter_sql = f"({agent_user_ref_expr}) = :agent_user_ref"
            params["agent_user_ref"] = agent_user.agent_user_ref
            if agent_user.subject and ":" not in (agent_user.subject or ""):
                agent_user_filter_sql = f"({agent_user_filter_sql} OR ({agent_user_ref_expr}) = :agent_user_subject)"
                params["agent_user_subject"] = agent_user.subject

        if agent_user_filter_sql and buyer_filter_sql:
            # Keep list/detail consistent: when an order has agent_user_ref, it must match the
            # verified agent-user identity; buyer_ref fallback should only include legacy orders
            # that have no agent_user_ref attributed.
            query += (
                " AND ("
                f"{agent_user_filter_sql}"
                " OR ("
                f"{buyer_filter_sql}"
                f" AND ({agent_user_ref_expr}) IS NULL"
                ")"
                ")"
            )
            params.update(buyer_filter_params)
        elif agent_user_filter_sql:
            query += f" AND {agent_user_filter_sql}"
        elif buyer_filter_sql:
            # buyer_ref is a legacy/compat identifier; do not expose agent-user-attributed orders
            # unless a verified X-Agent-User-JWT is present (handled above).
            query += f" AND ({buyer_filter_sql} AND ({agent_user_ref_expr}) IS NULL)"
            params.update(buyer_filter_params)
        else:
            pass
        
        query += " ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset
        
        # 执行查询
        from db.database import database
        orders = await database.fetch_all(query, params)
        
        # 记录请求
        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=200,
            merchant_id=merchant_id
        )
        
        return {
            "status": "success",
            "total": len(orders),
            "orders": [
                {
                    "order_id": order["order_id"],
                    "merchant_id": order["merchant_id"],
                    "status": order["status"],
                    "payment_status": order["payment_status"],
                    "total": str(order["total"]),
                    # As stored; null if the order has none. A total is never assumed to be USD.
                    "currency": order["currency"],
                    "created_at": order["created_at"]
                }
                for order in orders
            ]
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent list orders error: {e}")
        await log_agent_request(
            context=context,
            status_code=500,
            error_message=str(e)
        )
        raise HTTPException(status_code=500, detail="Failed to list orders")


def _order_event_metadata_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _currency_from_order_event_metadata(metadata: Dict[str, Any]) -> Optional[str]:
    for key in ("currency", "presentment_currency", "charge_currency"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().upper()

    for key in ("amount", "total", "total_amount"):
        value = metadata.get(key)
        if isinstance(value, dict):
            currency = value.get("currency") or value.get("currencyCode")
            if isinstance(currency, str) and currency.strip():
                return currency.strip().upper()

    return None


def _order_event_amount_value(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        value = value.get("value") if value.get("value") is not None else value.get("amount")
    if value is None:
        return None
    try:
        return float(Decimal(str(value)))
    except Exception:
        return None


def _amount_from_order_event_metadata(metadata: Dict[str, Any]) -> Optional[float]:
    for key in ("amount", "total", "total_amount"):
        amount = _order_event_amount_value(metadata.get(key))
        if amount is not None:
            return amount
    return None


def _normalize_order_event_feed_row(row: Dict[str, Any]) -> Dict[str, Any]:
    event = dict(row)
    metadata = _order_event_metadata_dict(event.pop("event_metadata", None))
    order_currency = str(event.pop("order_currency", "") or "").strip().upper()
    order_total = event.pop("order_total", None)
    metadata_currency = _currency_from_order_event_metadata(metadata)
    event_currency = str(event.get("currency") or "").strip().upper()

    if metadata_currency and (not event_currency or event_currency == "USD"):
        event["currency"] = metadata_currency
    elif order_currency and (not event_currency or (event_currency == "USD" and order_currency != "USD")):
        event["currency"] = order_currency
    else:
        event["currency"] = event_currency or "USD"

    if event.get("total_amount") is None and event.get("event_type") in _ORDER_EVENT_ORDER_TOTAL_TYPES:
        event["total_amount"] = _amount_from_order_event_metadata(metadata)
        if event["total_amount"] is None:
            event["total_amount"] = _order_event_amount_value(order_total)

    return event


async def _agent_list_order_events_impl(
    background_tasks: BackgroundTasks,
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    wait_ms: int = Query(default=0, ge=0, le=25_000),
    merchant_id: Optional[str] = None,
    order_id: Optional[str] = None,
    buyer_ref: Optional[str] = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    """
    Incremental order event feed for Agent tools UIs.

    Filters:
    - Prefer verified agent-user scoping when X-Agent-User-JWT is present.
    - Fall back to buyer_ref for legacy anonymous sessions.
    - Otherwise returns all events for the agent (agent-scoped).
    """
    import asyncio

    try:
        # If specified, enforce merchant access (agent-level control).
        if merchant_id and not context.can_access_merchant(merchant_id):
            raise HTTPException(status_code=403, detail="Not authorized for this merchant")

        params: Dict[str, Any] = {
            "agent_id": context.agent_id,
            "after_id": int(after_id or 0),
            "limit": int(limit),
        }

        query = """
            SELECT
                e.id,
                e.event_type,
                e.merchant_id,
                e.order_id,
                e.status,
                e.total_amount,
                e.currency,
                e.payment_method,
                e.error_message,
                e.created_at,
                e.metadata AS event_metadata,
                o.currency AS order_currency,
                o.total AS order_total
            FROM order_events e
            JOIN orders o ON o.order_id = e.order_id
            WHERE o.agent_id = :agent_id
              AND o.is_deleted = FALSE
              AND e.id > :after_id
        """

        if merchant_id:
            query += " AND e.merchant_id = :merchant_id"
            params["merchant_id"] = merchant_id
        if order_id:
            query += " AND e.order_id = :order_id"
            params["order_id"] = order_id

        buyer_filter_sql = None
        buyer_filter_params: Dict[str, Any] = {}
        if buyer_ref:
            allowed_refs = await resolve_buyer_ref_sources(context.agent_id, str(buyer_ref))
            placeholders, extra = build_in_params("buyer_ref", allowed_refs)
            if placeholders:
                buyer_filter_sql = f"(o.metadata ->> 'buyer_ref') IN ({placeholders})"
                buyer_filter_params.update(extra)

        agent_user_ref_expr = "COALESCE(o.metadata ->> 'agent_user_ref', o.metadata ->> 'agentUserRef')"

        # Compatibility: when both are present, union agent_user_ref + buyer_ref legacy events.
        agent_user_filter_sql = None
        if agent_user:
            agent_user_filter_sql = f"({agent_user_ref_expr}) = :agent_user_ref"
            params["agent_user_ref"] = agent_user.agent_user_ref
            if agent_user.subject and ":" not in (agent_user.subject or ""):
                agent_user_filter_sql = f"({agent_user_filter_sql} OR ({agent_user_ref_expr}) = :agent_user_subject)"
                params["agent_user_subject"] = agent_user.subject

        if agent_user_filter_sql and buyer_filter_sql:
            query += (
                " AND ("
                f"{agent_user_filter_sql}"
                " OR ("
                f"{buyer_filter_sql}"
                f" AND ({agent_user_ref_expr}) IS NULL"
                ")"
                ")"
            )
            params.update(buyer_filter_params)
        elif agent_user_filter_sql:
            query += f" AND {agent_user_filter_sql}"
        elif buyer_filter_sql:
            query += f" AND ({buyer_filter_sql} AND ({agent_user_ref_expr}) IS NULL)"
            params.update(buyer_filter_params)
        else:
            pass

        query += " ORDER BY e.id ASC LIMIT :limit"

        deadline = None
        if wait_ms and wait_ms > 0:
            deadline = asyncio.get_event_loop().time() + (wait_ms / 1000.0)

        rows = []
        while True:
            rows = await database.fetch_all(query, params)
            if rows:
                break
            if deadline is None:
                break
            if asyncio.get_event_loop().time() >= deadline:
                break
            await asyncio.sleep(0.25)

        events = [_normalize_order_event_feed_row(dict(r)) for r in (rows or [])]
        last_id = int(events[-1]["id"]) if events else int(after_id or 0)

        background_tasks.add_task(
            log_agent_request,
            context=context,
            status_code=200,
            merchant_id=merchant_id,
        )

        return {"status": "success", "events": events, "last_id": last_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent list order events error: {e}")
        await log_agent_request(context=context, status_code=500, error_message=str(e))
        raise HTTPException(status_code=500, detail="Failed to list order events")


# ----------------------------------------------------------------------------
# Order actions for Agents (refund, cancel, track)
# ----------------------------------------------------------------------------

@router.post("/orders/{order_id}/refund")
async def agent_refund_order(
    order_id: str,
    background_tasks: BackgroundTasks,
    buyer_ref: Optional[str] = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    """Proxy refund to admin refund API, but enforce agent ownership."""
    try:
        order = await get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        # Always enforce agent ownership for Agent API calls.
        if str(order.get("agent_id") or "") != str(context.agent_id):
            raise HTTPException(status_code=403, detail="Not authorized for this order")

        stored_agent_user_ref = _order_agent_user_ref(order)
        if stored_agent_user_ref:
            if not agent_user or not _agent_user_matches_order_ref(stored_ref=stored_agent_user_ref, agent_user=agent_user):
                raise HTTPException(status_code=403, detail="Not authorized for this order")
        elif buyer_ref:
            stored = (order.get("metadata") or {}).get("buyer_ref")
            allowed_refs = await resolve_buyer_ref_sources(context.agent_id, str(buyer_ref))
            if str(stored or "") not in allowed_refs:
                raise HTTPException(status_code=403, detail="Not authorized for this order")

        # D-03 (2026-11-08): the merchant makes refunds; an agent's call never executes one.
        from services.agent_refund_policy import refuse_agent_refund_execution

        refuse_agent_refund_execution()

        # Build refund request (full refund)
        class _Req(BaseModel):
            order_id: str
            amount: Optional[float] = None
            reason: Optional[str] = None
            restore_inventory: bool = True
            idempotency_key: Optional[str] = None

        req = _Req(
            order_id=order_id,
            amount=None,
            reason="Agent requested refund",
            restore_inventory=True,
            idempotency_key=f"agent_refund:{context.agent_id}:{order_id}",
        )
        result = await process_refund(order_id, req, background_tasks, current_user={"role": "admin"})
        try:
            if str((result or {}).get("status") or "").lower() == "success":
                from services.agent_webhook_service import emit_agent_webhook_event

                background_tasks.add_task(
                    emit_agent_webhook_event,
                    context.agent_id,
                    event_type="order.refunded",
                    payload={
                        "order_id": order_id,
                        "merchant_id": order["merchant_id"],
                        "total_amount": float(order.get("total") or 0),
                        "currency": order.get("currency") or "USD",
                        "reason": "Agent requested refund",
                    },
                )
        except Exception:
            pass
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent refund error: {e}")
        raise HTTPException(status_code=500, detail="Failed to refund order")


@router.post("/orders/{order_id}/cancel")
async def agent_cancel_order(
    order_id: str,
    background_tasks: BackgroundTasks,
    buyer_ref: Optional[str] = None,
    context: AgentContext = Depends(get_agent_context),
    agent_user: Optional[AgentUserContext] = Depends(get_agent_user_context),
):
    """Cancel an order owned by the agent (defensive - no optional columns)."""
    try:
        order = await get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        # Always enforce agent ownership for Agent API calls.
        if str(order.get("agent_id") or "") != str(context.agent_id):
            raise HTTPException(status_code=403, detail="Not authorized for this order")

        stored_agent_user_ref = _order_agent_user_ref(order)
        if stored_agent_user_ref:
            if not agent_user or not _agent_user_matches_order_ref(stored_ref=stored_agent_user_ref, agent_user=agent_user):
                raise HTTPException(status_code=403, detail="Not authorized for this order")
        elif buyer_ref:
            stored = (order.get("metadata") or {}).get("buyer_ref")
            allowed_refs = await resolve_buyer_ref_sources(context.agent_id, str(buyer_ref))
            if str(stored or "") not in allowed_refs:
                raise HTTPException(status_code=403, detail="Not authorized for this order")

        # FIX_PLAN C-11 (CHECKOUT_CANCEL_UPSTREAM_ENABLED): this door cancels the way POST /agent/v2/orders/{id}/cancel
        # does, closing the hosted payment page at the PSP first and cancelling only an unpaid row, with v2's codes.
        # Off (the default): the unchanged path below.
        from services.checkout_cancel_upstream import checkout_cancel_upstream_enabled

        if checkout_cancel_upstream_enabled():
            return await _agent_cancel_order_upstream(order_id, order, context, background_tasks)

        # Block cancel if clearly paid/succeeded
        paid_status = str(order.get("payment_status") or "").lower()
        if paid_status in ("paid", "succeeded", "completed"):
            raise HTTPException(status_code=400, detail="Cannot cancel a paid/completed order. Please refund instead.")

        # If already cancelled, treat as idempotent success
        current_status = str(order.get("status") or "")
        if current_status.lower() == "cancelled":
            return {"status": "success", "order_id": order_id, "message": "Order already cancelled"}

        # Defensive update: only set status to avoid missing columns like cancelled_at
        from db.database import database
        try:
            await database.execute(
                """
                UPDATE orders
                SET status = 'cancelled'
                WHERE order_id = :order_id
                """,
                {"order_id": order_id}
            )
        except Exception as e:
            logger.error(f"Cancel update error: {e}")
            raise HTTPException(status_code=500, detail="Cancel update failed")

        # Some DB drivers return rowcount via different means; fetch again to verify
        after = await get_order(order_id)
        if not after:
            raise HTTPException(status_code=500, detail="Cancel verification failed")
        if str(after.get("status") or "").lower() != "cancelled":
            raise HTTPException(status_code=500, detail="Failed to cancel order")

        try:
            # Never imported: `log_order_event` lives in db/products.py:489. The enclosing
            # try/except swallowed the NameError, so no order_cancelled event was ever logged.
            from db.products import log_order_event

            await log_order_event(
                event_type="order_cancelled",
                order_id=order_id,
                merchant_id=order["merchant_id"],
                status="cancelled",
                metadata={"cancelled_by": "agent"},
            )
        except Exception:
            pass

        try:
            from services.agent_webhook_service import emit_agent_webhook_event

            background_tasks.add_task(
                emit_agent_webhook_event,
                context.agent_id,
                event_type="order.cancelled",
                payload={
                    "order_id": order_id,
                    "merchant_id": order["merchant_id"],
                    "status": "cancelled",
                },
            )
        except Exception:
            pass

        return {"status": "success", "order_id": order_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent cancel error: {e}")
        raise HTTPException(status_code=500, detail="Failed to cancel order")


async def _agent_cancel_order_upstream(
    order_id: str,
    order: Dict[str, Any],
    context: AgentContext,
    background_tasks: BackgroundTasks,
) -> Dict[str, Any]:
    """The v1 cancel with CHECKOUT_CANCEL_UPSTREAM_ENABLED on: services/checkout_cancel_upstream.cancel_order_upstream
    and v2's answers (409 ORDER_ALREADY_PAID / PAYMENT_PROCESSING, 503 CANCEL_NOT_CONFIRMED). A 200 keeps v1's own
    keys (order_id, and the "already cancelled" message) beside v2's `cancel` block. The order_cancelled event and
    the order.cancelled webhook go out only when THIS call cancelled the row."""
    from routes.agent_v2 import cancel_upstream_answer
    from services.checkout_cancel_upstream import OUTCOME_ALREADY_CANCELED, OUTCOME_CANCELED, cancel_order_upstream

    result = await cancel_order_upstream(order, agent_id=str(context.agent_id))
    answer = cancel_upstream_answer(order_id, order, result)  # raises the 409 / 503 answers
    if result["outcome"] == OUTCOME_ALREADY_CANCELED:
        return {"status": "success", "order_id": order_id, "message": "Order already cancelled", "cancel": answer["cancel"]}
    if result["outcome"] == OUTCOME_CANCELED:
        try:
            from db.products import log_order_event

            await log_order_event(
                event_type="order_cancelled",
                order_id=order_id,
                merchant_id=order["merchant_id"],
                status="cancelled",
                metadata={"cancelled_by": "agent"},
            )
        except Exception:
            pass
        try:
            from services.agent_webhook_service import emit_agent_webhook_event

            background_tasks.add_task(
                emit_agent_webhook_event,
                context.agent_id,
                event_type="order.cancelled",
                payload={"order_id": order_id, "merchant_id": order["merchant_id"], "status": "cancelled"},
            )
        except Exception:
            pass
    return {"status": "success", "order_id": order_id, "cancel": answer["cancel"]}


@router.get("/orders/{order_id}/track")
async def agent_track_order(
    order_id: str,
    context: AgentContext = Depends(get_agent_context)
):
    """Return fulfillment tracking info for the order if owned by agent."""
    try:
        order = await get_order(order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order.get("agent_id") != context.agent_id:
            raise HTTPException(status_code=403, detail="Not authorized for this order")
        # `track_order_fulfillment` is also an HTTP handler that expects FastAPI-injected
        # `BackgroundTasks` + `context`. When called from here, pass arguments explicitly.
        tracking = await track_order_fulfillment(
            order_id=order_id,
            background_tasks=BackgroundTasks(),
            context=context,
        )
        return tracking
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent track error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get tracking info")


# ============================================================================
# Agent 分析
# ============================================================================

@router.get("/analytics/summary")
async def agent_get_analytics(
    days: int = Query(default=30, le=365),
    context: AgentContext = Depends(get_agent_context)
):
    """
    获取 Agent 自己的分析数据
    
    包括：
    - 请求统计
    - 订单转化率
    - GMV
    - 热门商户
    """
    try:
        from datetime import timedelta
        from db.agents import get_agent_analytics
        
        start_date = datetime.utcnow() - timedelta(days=days)
        analytics = await get_agent_analytics(
            context.agent_id,
            start_date=start_date
        )
        
        return {
            "status": "success",
            "agent_id": context.agent_id,
            "agent_name": context.agent_name,
            "analytics": analytics
        }
        
    except Exception as e:
        logger.error(f"Agent analytics error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get analytics")


# ============================================================================
# 佣金查询
# ============================================================================

@router.get("/commissions")
async def get_agent_commissions(
    limit: int = Query(50, ge=1, le=200, description="返回数量"),
    offset: int = Query(0, ge=0, description="偏移量"),
    status: Optional[str] = Query(None, description="状态过滤: pending, paid"),
    context: AgentContext = Depends(get_agent_context)
):
    """
    获取 Agent 的佣金列表
    
    返回所有与此 Agent 相关的订单佣金
    """
    try:
        # 构建查询条件
        conditions = ["agent_id = :agent_id"]
        params = {
            "agent_id": context.agent_id,
            "limit": limit,
            "offset": offset
        }
        
        if status:
            conditions.append("status = :status")
            params["status"] = status
        
        where_clause = " AND ".join(conditions)
        
        # 获取佣金总数
        count_query = f"""
            SELECT COUNT(*) as total
            FROM commissions
            WHERE {where_clause}
        """
        count_result = await database.fetch_one(count_query, params)
        total = count_result["total"] if count_result else 0
        
        # 获取佣金列表
        commissions_query = f"""
            SELECT 
                commission_id,
                order_id,
                merchant_id,
                amount,
                rate,
                status,
                matched,
                created_at,
                updated_at
            FROM commissions
            WHERE {where_clause}
            ORDER BY created_at DESC
            LIMIT :limit OFFSET :offset
        """
        
        rows = await database.fetch_all(commissions_query, params)
        commissions = [dict(row) for row in rows]
        
        # 格式化日期
        for comm in commissions:
            if comm.get('created_at'):
                comm['created_at'] = comm['created_at'].isoformat() if hasattr(comm['created_at'], 'isoformat') else str(comm['created_at'])
            if comm.get('updated_at'):
                comm['updated_at'] = comm['updated_at'].isoformat() if hasattr(comm['updated_at'], 'isoformat') else str(comm['updated_at'])
        
        # 计算摘要
        summary_query = """
            SELECT 
                COUNT(*) as total_count,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN amount ELSE 0 END), 0) as pending_amount,
                COALESCE(SUM(CASE WHEN status = 'paid' THEN amount ELSE 0 END), 0) as paid_amount,
                COALESCE(SUM(amount), 0) as total_amount
            FROM commissions
            WHERE agent_id = :agent_id
        """
        summary_result = await database.fetch_one(summary_query, {"agent_id": context.agent_id})
        
        return {
            "status": "success",
            "commissions": commissions,
            "summary": {
                "total_count": summary_result["total_count"] if summary_result else 0,
                "pending_amount": float(summary_result["pending_amount"]) if summary_result else 0.0,
                "paid_amount": float(summary_result["paid_amount"]) if summary_result else 0.0,
                "total_amount": float(summary_result["total_amount"]) if summary_result else 0.0
            },
            "pagination": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": (offset + limit) < total
            }
        }
        
    except Exception as e:
        logger.error(f"Get commissions error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get commissions: {str(e)}")
