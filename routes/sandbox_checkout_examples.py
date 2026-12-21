"""Read-only starter products for a sandbox agent. No buyer, purchase, click or live read.

This router is mounted only on sandbox web. The gateway supplies only the calling
agent's test key. A selection is a hint, never authority to spend. Normal checkout
revalidates everything, including buyer identity, consent and money, as usual.
"""

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlsplit

from asyncpg import PostgresError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from config.platform import is_sandbox
from config.sandbox_identity import SANDBOX_PROJECT
from db import agent_purchase_ledger, merchant_purchasability, tierb_cart_link_eligibility
from db.database import IS_POSTGRES, database
from routes import agent_commerce_reap as cart
from routes.agent_auth import AgentContext, agent_api_key_format_ok, get_agent_context, has_no_merchant_scope
from services import merchant_item_resolver as merchant_item
from services import reap_agentic_purchase as rail
from services.payment_orchestration import router as routing
from services.shopify_variant_identity import effective_cart_proof_max_age

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/agent/v2/commerce/purchases", include_in_schema=False)

# Only the mirror's own current, priced, in-stock named SKU, with a public signature
# and its observed seller. Never select by seed partition, never return internal keys.
# The ordering biases the bounded read towards recent observations. The checkout
# verifier below, not a string comparison or the store verdict, decides freshness.
_CANDIDATES_SQL = """
    SELECT p.product_key, p.pivota_signature_id, p.merchant_id, p.source_domain,
           proof->>'variant_id' AS variant_id, proof->>'price_minor' AS price_minor,
           proof->>'checked_at' AS observed, e.canonical_url, e.destination_url
      FROM tierb_cart_link_eligibility t
      JOIN catalog_products p ON p.source_domain = t.shop_domain
      JOIN external_product_seeds e ON e.id = p.source_ref AND e.attached_product_key = p.product_key
      CROSS JOIN LATERAL (
          SELECT CAST(e.seed_data AS jsonb) #> '{snapshot,shopify_cart_proof}' AS proof
      ) AS observation
     WHERE t.market = 'US' AND t.verdict = 'ELIGIBLE'
       AND t.checked_at BETWEEN now() - make_interval(hours => :hours) + interval '30 minutes' AND now()
       AND lower(p.platform) = 'external_seed' AND p.source_system = 'external_product_seeds_mirror_v1'
       AND p.suppressed_at IS NULL AND p.suppression_reason IS NULL AND e.status = 'active'
       AND p.pivota_signature_id ~ '^sig_[0-9a-f]{32}$' AND p.merchant_id ~ '^merch_obs_[0-9a-f]{16}$'
       AND proof->>'scope' = 'named_variant' AND proof->>'currency' = 'USD'
       AND proof->'available' = 'true' AND proof->>'variant_id' ~ '^[1-9][0-9]{0,19}$'
       AND jsonb_typeof(proof->'price_minor') = 'number'
       AND proof->>'price_source' IN ('products_js_v1', 'products_json_v1')
       AND CAST(e.seed_data AS jsonb) #> '{snapshot,shopify_cart_variant_proofs}' -> (proof->>'variant_id')
           = (proof || '{"scope":"buyer_selected_variant"}'::jsonb)
       AND EXISTS (
           SELECT 1 FROM catalog_skus s JOIN catalog_offers o ON o.sku_key=s.sku_key
            WHERE s.product_key=p.product_key AND o.product_key=p.product_key
              AND o.merchant_id=p.merchant_id AND o.market=t.market
              AND o.currency='USD' AND o.availability='in_stock'
              AND s.suppressed_at IS NULL AND s.suppression_reason IS NULL
              AND o.suppressed_at IS NULL AND o.suppression_reason IS NULL
              AND s.source_variant_id IN (proof->>'variant_id',
                  'gid://shopify/ProductVariant/' || (proof->>'variant_id'),
                  substring(p.product_key from '::(ext_[a-zA-Z0-9]+)$') || ':' || (proof->>'variant_id'))
       )
     ORDER BY proof->>'checked_at' DESC NULLS LAST, p.product_key
     LIMIT 12
"""


def _sandbox_key(request: Request) -> None:
    if (not is_sandbox() or os.getenv("GOOGLE_CLOUD_PROJECT") != SANDBOX_PROJECT
            or os.getenv("REAP_AGENTIC_SIMULATE_CHECKOUT") != "COMPLETED"):
        raise HTTPException(404)
    if (len(request.headers.getlist("x-api-key")) != 1
            or not agent_api_key_format_ok(request.headers["x-api-key"])
            or any(name in request.headers for name in ("authorization", "x-checkout-token", "x-agent-user-jwt"))):
        raise HTTPException(401)


#: The one page shape handed out as `product_url`: a single `/products/<handle>` path whose handle is
#: letters, digits, `-` and `_`, the shape the gateway's `prepare_purchase` accepts (mcp-server/src/
#: purchaseLink.js). Locale-prefixed, collection-nested or encoded pages are left out, not rewritten.
_STORE_PAGE_PATH = re.compile(r"/products/[A-Za-z0-9_-]{1,255}")


def _store_page(row: Mapping[str, Any], merchant_domain: str) -> Optional[str]:
    """The store's own product page for this row, as `https://<host>/products/<handle>`, or None.

    It is the seed's page as the URL lane reads it (`canonical_url`, else `destination_url`), never a
    page made up from a handle. Its query, fragment and trailing slash are dropped: the lane ignores
    them (`merchant_item_resolver._normalized`), and a stored `?variant=` could name another variant.
    Only https on the default port, no credentials, the host `merchant_domain` or `www.` plus it.
    """
    stored = row.get("canonical_url") or row.get("destination_url")
    text = str(stored or "").strip(" ")
    if not text or len(text) > merchant_item.MAX_PRODUCT_URL_CHARS:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    path = parts.path.rstrip("/")
    if (parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None
            or port not in (None, 443) or host not in (merchant_domain, "www." + merchant_domain)
            or not _STORE_PAGE_PATH.fullmatch(path)):
        return None
    return f"https://{host}{path}"


async def _store_page_fields(row: Mapping[str, Any], *, merchant_domain: str, product_key: str,
                             variant_id: str) -> Dict[str, str]:
    """`merchant_domain` and `product_url` for the product-URL lane, or nothing.

    Handed out only when the lane itself maps them back to this example's product: the same
    normalisation, variant rule and seed read `prepare_purchase` runs, inside this read-only
    snapshot. No page, another page shape, or a refusal (no seed, or one URL naming two records)
    leaves both fields off; the example itself stays.

    A failed read (a database error, or the snapshot's statement timeout) also only leaves the pair
    off: the read runs in a savepoint, so the snapshot stays usable for the next example, and the
    endpoint never answers 503 for a page it could not check. One log line names the error class
    only: never the page or anything about a buyer.
    """
    page = _store_page(row, merchant_domain)
    if page is None:
        return {}
    try:
        normalized = merchant_item.normalize_product_url(page, merchant_domain)
        merchant_item.check_url_variant(page, variant_id)
        async with database.transaction():
            resolved = await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US")
    except rail.PurchaseRefused:
        return {}
    except (PostgresError, asyncio.TimeoutError) as exc:
        logger.warning("sandbox checkout example store page omitted (%s)", type(exc).__name__)
        return {}
    if resolved != product_key:
        return {}
    return {"merchant_domain": merchant_domain, "product_url": page}


async def _example(row, context):
    seller = row["merchant_id"]
    if not context.can_access_merchant(seller):
        return None
    try:
        observed = datetime.fromisoformat(row["observed"])
        age = datetime.now(timezone.utc) - observed
    except (ValueError, TypeError):
        return None
    # Reserve time to finish the tutorial before the original observation expires.
    if not timedelta() <= age < effective_cart_proof_max_age() - timedelta(minutes=30):
        return None
    host = row["source_domain"]
    domain = cart._merchant_domain_key(host)
    product = row["product_key"]
    agent = str(context.agent_id)
    scope = dict(agent_id=agent, merchant_domain=domain, market_country="US", product_key=product, quantity=1)
    rail.enforce_pilot_scope(**scope, resolved=False)
    if (merchant_purchasability.is_enforcement_enabled()
            and not await merchant_purchasability.is_purchasable(domain, "US")):
        return None
    await cart._refuse_if_merchant_disabled(merchant_domain=domain, market_country="US")
    if not await tierb_cart_link_eligibility.is_cart_link_eligible(host, "US"):
        return None
    await cart._refuse_if_seller_excluded(merchant_domain=domain, market_country="US", product_key=product)
    facts, variant, _ = await cart._checked_cart_selection(
        context=context, merchant_host=host, market="US", product_key=product, variant_id=row["variant_id"],
    )
    price = facts["our_price_minor"]
    if (facts["currency"] != "USD" or str(price) != row["price_minor"]
            or not re.fullmatch(r"[1-9][0-9]{0,19}", variant)):
        return None
    rail.enforce_pilot_scope(**scope, variant_key="shopify:" + variant, currency="USD", total_minor=price)
    example = {
        "merchant_id": seller, "product_id": row["pivota_signature_id"], "variant_id": variant,
        "expected_unit_price_minor": price, "expected_currency": "USD", "quantity": 1,
    }
    for key, field in (("title", "product_name"), ("variant_title", "variant_title")):
        if facts.get(field):
            example[key] = facts[field]
    # The lane lowercases and folds the merchant_domain it is sent. Only a host that is already its own
    # key is handed out, so prepare_purchase runs the very checks this example just passed.
    if host == domain:
        page = {"canonical_url": row["canonical_url"], "destination_url": row["destination_url"]}
        example.update(await _store_page_fields(page, merchant_domain=host, product_key=product, variant_id=variant))
    return example


async def _examples(context):
    # Only the sandbox's stored-catalog simulation. Never run enrichment or the run
    # condition's out-of-transaction readers inside the read-only snapshot.
    if (not IS_POSTGRES or not routing.is_enabled() or not agent_purchase_ledger.is_enabled()
            or cart._create_off_reason() or not rail.is_cart_link_enabled()
            or rail.is_cart_link_enrichment_enabled() or "reap" in routing.run_condition_rails()
            or has_no_merchant_scope(context)):
        return []
    async with database.transaction():
        await database.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        await database.execute("SET LOCAL statement_timeout = '3s'")
        rows = await database.fetch_all(
            _CANDIDATES_SQL, {"hours": tierb_cart_link_eligibility.effective_max_age_hours()},
        )
        examples = []
        for row in rows:
            try:
                example = await _example(row, context)
            except rail.PurchaseRefused:
                continue
            if example:
                examples.append(example)
            if len(examples) == 2:
                break
        return examples


@router.get("/sandbox/examples", dependencies=[Depends(_sandbox_key)])
async def checkout_examples(context: AgentContext = Depends(get_agent_context)):
    """The normal API key dependency authenticates and rate limits the requesting test agent."""
    try:
        examples = await asyncio.wait_for(_examples(context), timeout=6)
    except Exception as exc:
        logger.warning("sandbox checkout examples unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "checkout_examples_unavailable") from None
    result = {"sandbox": True, "examples": examples}
    if not examples:
        result["reason"] = "no_verified_examples"
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
