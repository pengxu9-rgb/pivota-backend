"""Employee-facing product, offer, and legacy-seed operations.

The original ``/search`` and triplet-detail endpoints are intentionally kept
for support of the cache-backed merchant-sync tools.  They are *not* the
canonical product read model: employee product discovery now uses the
content-key catalogue endpoints below, whose offers come from
``catalog_offers``.
"""

from typing import Any, Awaitable, Callable, Dict, Iterable, List, Literal, Optional, Tuple
import asyncio
import copy
import csv
import io
import json
import hashlib
import logging
import time
import math
import os
import re
import unicodedata
from urllib.parse import urlparse
from urllib.parse import parse_qsl, urlencode, urlunparse
from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
import uuid

from db._ddl_guard import apply_ddl_statements
from db.schema_guard import guarded_statements, is_lock_timeout
import db.database as _db_core
from db.database import database
from db.products import products_cache
from db.product_enrichment import get_enrichment, upsert_enrichment
from models.standard_product import StandardProduct
from utils import gateway_oidc_auth
from utils.auth import EMPLOYEE_STAFF_ROLES, get_current_employee, optional_security, require_employee_permissions

from services import crawl_global_pacer
from services import external_seed_destination_liveness as destination_liveness
from services import market_registry
from services import seed_served_url
from services.external_offers_service import (
    IMAGE_URLS_SCOPE_DECLARED,
    ExternalOfferUnavailable,
    _normalize_url as _normalize_offer_url,
    resolve_external_offer,
    seed_variants_from_evidence,
)
from services.outbound_warm_handoff import extract_product_handle
from services.outbound_links_service import (
    DEFAULT_DISCLOSURE_TEXT,
    DEFAULT_UTM_TEMPLATE,
    _is_domain_allowed,
    allowlist_market_refusal,
    apply_utm,
    make_redirect_token,
    request_market_observed,
    TOKEN_MARKET_OBSERVED_KEY,
)
from services.seed_content_audit import audit_seed_data
from services.external_seed_audit import (
    MARKET_LOCALE_SEGMENT,
    audit_external_seed_row,
    audit_item_sort_key,
    audit_result_matches_filters,
    build_external_seed_audit_item,
    detect_language,
    get_primary_description,
    parse_locale_segment,
    should_suppress_stale_description_fallback,
    summarize_audit_results,
)
from services.external_referral_readiness import (
    EXTERNAL_REFERRAL_STALE_DAYS,
    fetch_merchant_referral_inventory,
    filter_referral_inventory_rows,
    get_merchant_referral_domains,
)
from services.pci_kb_scope_review import (
    REVIEW_DECISION_RESOLVED,
    build_queue_items,
    delete_pci_kb_rows_sync,
    extract_seed_id_from_sku_key,
    fetch_pci_kb_rows_sync,
    filter_queue_items,
    summarize_filtered_queue,
)
from db.reviews_center import employee_audit_logs, product_reviews
from services.region_pricing import foreign_seed_currencies, seed_storable_currencies
from services.reviews_service import GLOBAL_IMPORT_MERCHANT_ID, build_product_key, build_sku_key
from services.seed_serving import seed_row_market
from utils.availability_vocabulary import IN_STOCK, OUT_OF_STOCK, normalize_availability

router = APIRouter(prefix="/employee/products", tags=["employee-products"])

logger = logging.getLogger(__name__)

_EXTERNAL_SEEDS_TABLE_READY = False
_EXTERNAL_SEEDS_TABLE_LOCK = asyncio.Lock()

_EXTERNAL_SEED_IMPORT_TASKS_TABLE_READY = False
_EXTERNAL_SEED_IMPORT_TASKS_TABLE_LOCK = asyncio.Lock()

# The whole DDL pass for employee_external_seed_import_tasks: create, then
# backfill the columns that deployments predating them are missing, then the
# indexes. Per-statement tolerant via db/_ddl_guard.py, so one failure must
# not abort the rest, and the guard's return value gates memoization — a
# swallowed ALTER used to leave the column permanently absent while the module
# reported ready. On the hermetic SQLite envs some tests run against, all
# eleven fail: `DEFAULT NOW()` is a syntax error there, so the CREATE dies
# first and the rest cascade to "no such table". These endpoints have never
# worked on SQLite; the change is that the failure is now logged and retried
# rather than raised.
#
# Every statement belongs in this list, including the CREATE ones. The guard
# retries without a cap, so anything left outside it would re-run on every
# accessor call for as long as one statement keeps failing, and on Postgres
# `CREATE TABLE`/`CREATE INDEX ... IF NOT EXISTS` take the table lock BEFORE
# evaluating IF NOT EXISTS. Inside the list they are paced by the guard's
# cooldown and dropped from the retry set as soon as they succeed.
# Guarded on Postgres (db/schema_guard.guarded_statements). Bare, each ALTER took
# its table's ACCESS EXCLUSIVE lock, and each index build its SHARE lock, BEFORE
# finding the column or index already there, with no lock_timeout: the first call
# of every process queued behind any open transaction on the table, and every
# later reader and writer queued behind it. A guarded statement runs only while
# its column or index is missing, and one that cannot get its lock within the
# lock_timeout fails instead, so apply_ddl_statements retries it on a later pass.
_EXTERNAL_SEED_IMPORT_TASKS_DDL_STATEMENTS = guarded_statements([
    """
    CREATE TABLE IF NOT EXISTS employee_external_seed_import_tasks (
      id TEXT PRIMARY KEY,
      status TEXT NOT NULL DEFAULT 'pending',
      market TEXT NOT NULL,
      tool TEXT NOT NULL,
      mode TEXT NOT NULL,
      created_by_employee_id TEXT NULL,
      created_count INTEGER NOT NULL DEFAULT 0,
      updated_count INTEGER NOT NULL DEFAULT 0,
      errors TEXT NOT NULL DEFAULT '[]',
      seed_ids TEXT NOT NULL DEFAULT '[]',
      stats TEXT NOT NULL DEFAULT '{}',
      error TEXT NULL,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      finished_at TIMESTAMPTZ NULL
    );
    """,
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS created_by_employee_id TEXT;",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS created_count INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS updated_count INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS errors TEXT NOT NULL DEFAULT '[]';",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS seed_ids TEXT NOT NULL DEFAULT '[]';",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS stats TEXT NOT NULL DEFAULT '{}';",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS error TEXT;",
    "ALTER TABLE employee_external_seed_import_tasks ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ;",
    "CREATE INDEX IF NOT EXISTS idx_employee_external_seed_import_tasks_status ON employee_external_seed_import_tasks(status);",
    "CREATE INDEX IF NOT EXISTS idx_employee_external_seed_import_tasks_updated_at ON employee_external_seed_import_tasks(updated_at DESC);",
])

_EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_READY = False
_EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_LOCK = asyncio.Lock()

EXTERNAL_SEED_MERCHANT_ID = "external_seed"
EXTERNAL_SEED_PLATFORM = "external"

def _to_iso(val: Any) -> Optional[str]:
    if val is None:
        return None
    try:
        iso = getattr(val, "isoformat", None)
        if callable(iso):
            return iso()
    except Exception:
        pass
    try:
        return str(val)
    except Exception:
        return None


def _ensure_dict(val: Any) -> Dict[str, Any]:
    """
    products_cache.product_data is expected to be JSON, but some environments may store it as a JSON string.
    Normalize to a dict so downstream parsing doesn't 500.
    """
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

async def _fetch_latest_products_cache_row(
    *,
    merchant_id: str,
    platform: str,
    platform_product_id: str,
    include_expired: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Fetch the newest products_cache row for a (merchant_id, platform, platform_product_id).

    Defense-in-depth:
    - Prefer non-expired rows (expires_at NULL or > now) unless include_expired=True.
    - Always order by cached_at/id desc so in the presence of legacy duplicates we
      pick the freshest row deterministically.
    """
    base = (
        products_cache.select()
        .where(
            (products_cache.c.merchant_id == merchant_id)
            & (products_cache.c.platform == platform)
            & (products_cache.c.platform_product_id == platform_product_id)
        )
        .order_by(products_cache.c.cached_at.desc(), products_cache.c.id.desc())
        .limit(1)
    )

    if not include_expired:
        now = datetime.now()
        active = base.where(
            products_cache.c.expires_at.is_(None) | (products_cache.c.expires_at > now)
        )
        row = await database.fetch_one(active)
        if row:
            return dict(row)

    row = await database.fetch_one(base)
    return dict(row) if row else None


def _is_group_by_product_group(group_by: Optional[str]) -> bool:
    v = (group_by or "").strip().lower()
    return v in {"product_group", "product_group_id", "pg", "group", "true", "1"}


def _as_product_card(row: Dict[str, Any]) -> Dict[str, Any]:
    merchant_id = row.get("merchant_id")
    platform = row.get("platform")
    platform_product_id = row.get("platform_product_id")
    product_data = _ensure_dict(row.get("product_data"))

    try:
        sp = StandardProduct.model_validate(product_data)
        title = sp.title
        image_url = sp.image_url or (sp.images[0] if sp.images else None)
        product_id = sp.product_id or sp.id or platform_product_id
        variants = sp.variants or []
        currency = getattr(sp, "currency", None) or product_data.get("currency")
        price = getattr(sp, "price", None) if hasattr(sp, "price") else product_data.get("price")
    except Exception:
        title = product_data.get("title") or product_data.get("name") or platform_product_id
        image_url = product_data.get("image_url") or None
        product_id = product_data.get("product_id") or product_data.get("id") or platform_product_id
        variants = product_data.get("variants") or []
        currency = product_data.get("currency")
        price = product_data.get("price")

    return {
        "product_key": f"{merchant_id}|{platform}|{platform_product_id}",
        "merchant_id": merchant_id,
        "platform": platform,
        "platform_product_id": platform_product_id,
        "product_id": product_id,
        "title": title,
        "image_url": image_url,
        "variants_count": len(variants) if isinstance(variants, list) else 0,
        "price": {"value": price, "currency": currency},
        "cached_at": _to_iso(row.get("cached_at")),
        "expires_at": _to_iso(row.get("expires_at")),
    }


def _extract_product_summary(product_data: Dict[str, Any], platform_product_id: str) -> Dict[str, Any]:
    try:
        sp = StandardProduct.model_validate(product_data)
        title = sp.title
        image_url = sp.image_url or (sp.images[0] if sp.images else None)
        product_id = sp.product_id or sp.id or platform_product_id
        variants = sp.variants or []
        currency = getattr(sp, "currency", None) or product_data.get("currency")
        price = getattr(sp, "price", None)
        availability = getattr(sp, "in_stock", None)
    except Exception:
        title = product_data.get("title") or product_data.get("name") or platform_product_id
        image_url = product_data.get("image_url") or None
        product_id = product_data.get("product_id") or product_data.get("id") or platform_product_id
        variants = product_data.get("variants") or []
        currency = product_data.get("currency")
        price = product_data.get("price")
        availability = product_data.get("in_stock") if "in_stock" in product_data else product_data.get("availability")

    return {
        "title": title,
        "image_url": image_url,
        "product_id": product_id,
        "variants": variants if isinstance(variants, list) else [],
        "currency": currency,
        "price": price,
        "availability": availability,
    }

async def _execute_heal(statement: str) -> bool:
    """Run one guarded self-heal statement (db/schema_guard.py). False when it gave up on
    its lock_timeout: the heal is deferred to a later call (the caller must not memoize),
    where the bare statement would have waited on the lock. Any other failure raises."""
    try:
        await database.execute(statement)
    except Exception as exc:
        if not is_lock_timeout(exc):
            raise
        logger.warning("self-heal deferred to a later call: %s", exc)
        return False
    return True


async def _ensure_external_seeds_table() -> None:
    """
    Minimal storage for employee-managed external seeds.
    We intentionally keep this as runtime DDL for MVP to avoid blocking on migration runners.
    """
    global _EXTERNAL_SEEDS_TABLE_READY
    if _EXTERNAL_SEEDS_TABLE_READY:
        return
    async with _EXTERNAL_SEEDS_TABLE_LOCK:
        if _EXTERNAL_SEEDS_TABLE_READY:
            return
    await database.execute(
        """
        CREATE TABLE IF NOT EXISTS external_product_seeds (
          id TEXT PRIMARY KEY,
          external_product_id TEXT NULL,
          market TEXT NOT NULL,
          tool TEXT NOT NULL DEFAULT '*',
          utm_template TEXT NULL,
          partner_type TEXT NULL,
          disclosure_text TEXT NULL,
          destination_url TEXT NOT NULL,
          canonical_url TEXT NULL,
          domain TEXT NULL,
          title TEXT NULL,
          image_url TEXT NULL,
          price_amount DOUBLE PRECISION NULL,
          price_currency TEXT NULL,
          availability TEXT NULL,
          seed_data JSONB NOT NULL DEFAULT '{}'::jsonb,
          status TEXT NOT NULL DEFAULT 'active',
          notes TEXT NULL,
          created_by_employee_id TEXT NULL,
          attached_product_key TEXT NULL,
          attached_variant_id TEXT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    # Guarded (db/schema_guard.py): bare, each ALTER below took the table's ACCESS EXCLUSIVE
    # lock and each index build its SHARE lock with no lock_timeout, even with nothing to add,
    # and every seed-serving read touches this table: the first call of every process (the
    # external-referral refresh job's included) queued behind any open transaction on it, and
    # every reader queued behind that. A guarded statement runs only while its column or index
    # is missing; one that cannot get its lock in time is deferred (the table stays not-ready
    # and a later call retries it) where the bare one waited. Any other failure raises as before.
    deferred = False

    # Backfill new columns for older deployments (best-effort).
    try:
        for statement in guarded_statements([
            "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS seed_data JSONB NOT NULL DEFAULT '{}'::jsonb;"
        ]):
            await database.execute(statement)
    except Exception as exc:
        if is_lock_timeout(exc):
            # Busy, not unsupported: a TEXT column here would be permanent.
            deferred = True
            logger.warning("self-heal deferred to a later call: %s", exc)
        else:
            # In case the DB doesn't support JSONB (unlikely in prod), keep the table usable.
            try:
                await database.execute(
                    "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS seed_data TEXT;"
                )
            except Exception:
                pass
    for statement in guarded_statements([
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS utm_template TEXT;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS partner_type TEXT;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS disclosure_text TEXT;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS external_product_id TEXT;",
        # Content freshness (migration 202 / schema_guard). THIS FUNCTION IS THE ONLY THING THAT
        # CREATES THIS TABLE -- it is absent from SQLAlchemy metadata -- so a column declared in the
        # migration and in schema_guard but NOT here does not exist on any database bootstrapped
        # through this path. `ALTER TABLE IF EXISTS ... ADD COLUMN` in the guard is a silent no-op
        # when the table is missing, and the selector references `last_crawl_attempt_at`
        # unconditionally, so omitting it here is a hard error on first boot, not a degraded sort.
        # Migration 200's columns were added here for exactly this reason; 202's belong here too.
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS last_crawled_at TIMESTAMPTZ;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS last_crawl_attempt_at TIMESTAMPTZ;",
        # Destination liveness (migration 200 / schema_guard). The refresh below writes
        # these on every completed fetch, so this table cannot be usable without them.
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_checked_at TIMESTAMPTZ;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_http_status INTEGER;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_verdict TEXT;",
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_failure_streak INTEGER NOT NULL DEFAULT 0;",
        # Migration 266 / schema_guard: the retirement gap's clock, read on every observation.
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_corroborated_dead_at TIMESTAMPTZ;",
        # Migration 279 / schema_guard: the hard-404 run clock, read and written on every observation.
        "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_dead_404_since TIMESTAMPTZ;",
    ]):
        deferred |= not await _execute_heal(statement)
    # The CHECK and the two partial indexes travel WITH the columns. Migration 199 and
    # db/schema_guard.py both create all four things; a table bootstrapped only through this
    # runtime path used to get the columns and neither, which is a third and quietly different
    # declaration of the same schema — and the one that decides whether an unknown verdict is
    # rejected or silently stored.
    try:
        await database.execute(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conname = 'ck_external_product_seeds_destination_verdict'
                ) THEN
                    ALTER TABLE external_product_seeds
                        ADD CONSTRAINT ck_external_product_seeds_destination_verdict
                        CHECK (
                            destination_verdict IS NULL
                            OR destination_verdict IN (
                                'live',
                                'live_delisted',
                                'redirected_to_product',
                                'redirected_off_product',
                                'dead_404',
                                'unverifiable'
                            )
                        );
                END IF;
            END $$;
            """
        )
    except Exception:
        # SQLite (the test harness) has no DO blocks and no pg_constraint. The vocabulary is
        # additionally enforced in Python by `classify_destination`, which is the only producer.
        pass
    for statement in guarded_statements([
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_destination_checked "
        "ON external_product_seeds(destination_checked_at);",
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_destination_verdict "
        "ON external_product_seeds(destination_verdict);",
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_status ON external_product_seeds(status);",
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_attached ON external_product_seeds(attached_product_key, attached_variant_id);",
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_domain ON external_product_seeds(domain);",
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_created_at ON external_product_seeds(created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_external_product_seeds_external_product_id ON external_product_seeds(external_product_id);",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_external_product_seeds_active_unique ON external_product_seeds(market, tool, external_product_id) WHERE status = 'active' AND external_product_id IS NOT NULL;",
    ]):
        deferred |= not await _execute_heal(statement)
    if not deferred:
        _EXTERNAL_SEEDS_TABLE_READY = True


async def _ensure_external_seed_import_tasks_table() -> None:
    """
    Track async CSV imports so the UI can poll status without holding an HTTP connection open.
    Runtime DDL keeps MVP deploys unblocked.
    """
    global _EXTERNAL_SEED_IMPORT_TASKS_TABLE_READY
    if _EXTERNAL_SEED_IMPORT_TASKS_TABLE_READY:
        return
    async with _EXTERNAL_SEED_IMPORT_TASKS_TABLE_LOCK:
        if _EXTERNAL_SEED_IMPORT_TASKS_TABLE_READY:
            return
        # The guard's return value gates memoization: the column backfill
        # used to sit in a bare `except Exception: pass`, so a swallowed
        # ALTER left the column permanently absent while this module
        # reported ready for the rest of the process lifetime.
        _EXTERNAL_SEED_IMPORT_TASKS_TABLE_READY = await apply_ddl_statements(
            _EXTERNAL_SEED_IMPORT_TASKS_DDL_STATEMENTS,
            label="_ensure_external_seed_import_tasks_table",
            logger=logger,
            execute=database.execute,
        )


async def _ensure_employee_pci_kb_scope_reviews_table() -> None:
    global _EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_READY
    if _EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_READY:
        return
    async with _EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_LOCK:
        if _EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_READY:
            return
        await database.execute(
            """
            CREATE TABLE IF NOT EXISTS employee_pci_kb_scope_reviews (
              sku_key TEXT PRIMARY KEY,
              decision TEXT NOT NULL,
              notes TEXT NULL,
              reviewed_by_employee_id TEXT NULL,
              reviewed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              external_seed_id TEXT NULL,
              brand TEXT NULL,
              product_name TEXT NULL,
              scope_decision TEXT NULL,
              scope_reason TEXT NULL,
              source_ref TEXT NULL,
              canonical_url TEXT NULL,
              market TEXT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        # Guarded on Postgres: bare, each build took the table's SHARE lock with no
        # lock_timeout even with the index there. One that times out on its lock
        # leaves the table not-ready, so the next call retries it.
        deferred = False
        for statement in guarded_statements([
            "CREATE INDEX IF NOT EXISTS idx_employee_pci_kb_scope_reviews_decision ON employee_pci_kb_scope_reviews(decision);",
            "CREATE INDEX IF NOT EXISTS idx_employee_pci_kb_scope_reviews_reviewed_at ON employee_pci_kb_scope_reviews(reviewed_at DESC);",
        ]):
            deferred |= not await _execute_heal(statement)
        _EMPLOYEE_PCI_KB_SCOPE_REVIEWS_TABLE_READY = not deferred


async def _ensure_primary_offers_table() -> None:
    """
    Primary offer selection per product_key (employee curation).
    Runtime DDL keeps MVP deploys unblocked.
    """
    await database.execute(
        """
        CREATE TABLE IF NOT EXISTS employee_product_primary_offers (
          product_key TEXT PRIMARY KEY,
          offer_id TEXT NOT NULL,
          offer_type TEXT NOT NULL,
          created_by_employee_id TEXT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    # Guarded on Postgres: this runs on every call, and bare each build took the
    # table's SHARE lock with no lock_timeout even with the index there.
    for statement in guarded_statements([
        "CREATE INDEX IF NOT EXISTS idx_employee_product_primary_offers_type ON employee_product_primary_offers(offer_type);",
        "CREATE INDEX IF NOT EXISTS idx_employee_product_primary_offers_updated ON employee_product_primary_offers(updated_at DESC);",
    ]):
        await _execute_heal(statement)


def _stable_external_product_id(url: str) -> str:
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


# Fields that codex's seed-content-audit + seed-correction skills
# write into external_product_seeds.seed_data after a manual review.
# When catalog-intelligence re-extracts a product (via storefront-seed
# backfill, manual edits, etc.) we MUST NOT clobber these — otherwise
# the cycle is "codex reviews → backend backfills → review wiped" and
# all curated data quality work is lost on the next refresh.
#
# Found from prod data audit 2026-05-09: 253 rows have `review_summary`,
# 21 have `reviewed_product_specs_v1`, 12 have `reviewed_ingredient_ids`,
# 10 have `audit`, 8 have `review_status`, 4 have `audit_quarantine`.
# All sourced from codex skills per docs/CODEX_SKILLS.md.
_SEED_DATA_REVIEW_PRESERVE_KEYS: Tuple[str, ...] = (
    "review_summary",
    "reviewed_ingredient_ids",
    "reviewed_product_specs_v1",
    "review_status",
    "audit",
    "audit_quarantine",
)


def _preserve_seed_data_review_fields(
    new_seed_data: Dict[str, Any],
    existing_seed_data: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Copy codex-written review/audit fields from `existing_seed_data`
    into `new_seed_data`. Existing values win — re-extraction never
    has these fields and shouldn't overwrite them with null.

    Returns the same `new_seed_data` dict (mutated in place + returned
    for ergonomic chaining)."""
    if not isinstance(existing_seed_data, dict):
        return new_seed_data
    for key in _SEED_DATA_REVIEW_PRESERVE_KEYS:
        existing_val = existing_seed_data.get(key)
        if existing_val is None:
            continue
        # Skip if the new payload already has a non-null value for this key
        # (rare, but allows an explicit re-review to win).
        if new_seed_data.get(key) is not None:
            continue
        new_seed_data[key] = existing_val
    return new_seed_data


def _ensure_json_list(val: Any) -> List[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, tuple):
        return list(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _external_seed_import_task_id() -> str:
    return f"esit_{uuid.uuid4().hex}"


_SEED_DATA_FORCE_TEXT = False


def _seed_data_payload(seed_data: Dict[str, Any]) -> Any:
    """Final funnel for every seed_data persistence path in this file.

    All 9 call sites that build a `values["seed_data"]` row for
    INSERT/UPDATE go through this function. Hooking the deterministic
    auditor (services.seed_content_audit.audit_seed_data) here means
    EVERY seed_data write is auto-cleaned — HTML entities decoded,
    Fenty-style shade-name prefix stripped from INCI lists, audit
    stamp written into seed_data.review_summary.

    Without this funnel, codex's external-seeds-backfill / seed-correction
    skills can call any of the 9 endpoints (CSV catalog import, v1
    CSV path, manual edit, bulk update, storefront-seed candidate,
    etc.) and reintroduce dirty content even though the storefront-seed
    path was already audited (PR #412). PR #412 fixed one of nine
    paths; this fix closes the remaining eight.

    The auditor is deterministic — no LLM calls, microseconds per row."""
    if not isinstance(seed_data, dict):
        # Defensive: legacy callers might pass already-stringified JSON.
        # Pass through unchanged rather than crash; the audit covers the
        # main code paths that build dict shapes.
        if _SEED_DATA_FORCE_TEXT and not isinstance(seed_data, str):
            return json.dumps(seed_data)
        return seed_data

    cleaned, audit_summary = audit_seed_data(seed_data)
    cleaned["review_summary"] = audit_summary

    if _SEED_DATA_FORCE_TEXT:
        return json.dumps(cleaned)
    return cleaned


async def _execute_seed_data_stmt(query: str, values: Dict[str, Any]) -> None:
    global _SEED_DATA_FORCE_TEXT
    try:
        await database.execute(query, values)
    except Exception as exc:
        msg = str(exc)
        seed_data = values.get("seed_data")
        # NOT gated on the flag: a concurrent call that built its dict payload before another call flipped the
        # flag fails the same way and must be retried too (two concurrent publishes hit exactly that).
        if isinstance(seed_data, dict) and ("expected str" in msg or "got dict" in msg or "query argument" in msg):
            _SEED_DATA_FORCE_TEXT = True
            retry_values = dict(values)
            retry_values["seed_data"] = json.dumps(seed_data or {})
            await database.execute(query, retry_values)
            return
        raise


def _seed_variants(seed_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    variants = seed_data.get("variants")
    if isinstance(variants, list):
        return [v for v in variants if isinstance(v, dict)]
    return []


def _set_manual_seed_description_override(seed_data: Dict[str, Any], description: Optional[str]) -> None:
    manual_overrides = _ensure_json_obj(seed_data.get("manual_overrides"))
    normalized = (description or "").strip()
    if normalized:
        manual_overrides["description"] = normalized
        manual_overrides["source"] = "employee_review"
        manual_overrides["updated_at"] = _to_iso(datetime.now(timezone.utc))
        seed_data["manual_overrides"] = manual_overrides
    else:
        manual_overrides.pop("description", None)
        manual_overrides.pop("source", None)
        manual_overrides.pop("updated_at", None)
        if manual_overrides:
            seed_data["manual_overrides"] = manual_overrides
        else:
            seed_data.pop("manual_overrides", None)


_SIZE_LIKE_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:ml|mL|l|L|oz|fl\s*oz|g|kg|lb|lbs|cm|mm|in|inch|inches)\b",
    re.IGNORECASE,
)


def _normalize_variant_title(title: Any) -> str:
    if title is None:
        return ""
    s = str(title).strip()
    return re.sub(r"\s+", " ", s)


def _variant_title_score(*, title: Any, product_title: Optional[str]) -> int:
    t = _normalize_variant_title(title)
    if not t:
        return 0
    if product_title and t.lower() == str(product_title).strip().lower():
        return 0
    if "http://" in t or "https://" in t:
        return 0
    if _SIZE_LIKE_RE.search(t):
        return 3
    if len(t) <= 12:
        return 2
    if len(t) <= 32:
        return 1
    return 0


def _best_variant_title_score(variants: List[Dict[str, Any]], product_title: Optional[str]) -> int:
    best = 0
    for v in variants:
        if not isinstance(v, dict):
            continue
        best = max(best, _variant_title_score(title=v.get("title"), product_title=product_title))
    return best


# Words, and numbers with their decimal point: "50 ml | 1.7 fl. oz." -> 1.7, 50, fl, ml, oz.
_LABEL_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+", re.UNICODE)
_LABEL_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_LABEL_UNIT_TOKENS = frozenset(
    {"ml", "l", "oz", "fl", "floz", "g", "kg", "mg", "lb", "lbs", "cm", "mm", "in", "inch", "inches",
     "ct", "count", "pc", "pcs", "pack", "x"}
)
# Shopify's name for the only variant of a product with no options.
_PLACEHOLDER_VARIANT_TITLES = frozenset({"default title"})


def _label_tokens(text: Any) -> Tuple[str, ...]:
    """A label's tokens as a sorted multiset, so "1.7 fl oz / 50 mL" == "50 ml | 1.7 fl. oz."."""
    return tuple(sorted(_LABEL_TOKEN_RE.findall(str(text or "").lower())))


def _name_words(tokens: Tuple[str, ...]) -> set:
    return {t for t in tokens if t not in _LABEL_UNIT_TOKENS and not _LABEL_NUMBER_RE.fullmatch(t)}


def _variant_option_labels(*variant_lists: Any) -> set:
    """Every option label the variants carry (title, options values, option1..3), as tokens.

    A LONE variant's title is often the product's own name, not a label: the extractor names an
    offer with no size/colour by the page's product (`_offer_variants_from_node`). So a list with
    one distinct title contributes it only when it names nothing ("50 ml", "1 pack").
    """
    labels: set = set()
    for variants in variant_lists:
        if not isinstance(variants, list):
            continue
        titles: set = set()
        for v in variants:
            if not isinstance(v, dict):
                continue
            title = _label_tokens(v.get("title")) if isinstance(v.get("title"), str) else ()
            if title:
                titles.add(title)
            values = [v.get(k) for k in ("option1", "option2", "option3")]
            options = v.get("options")
            if isinstance(options, dict):
                values.extend(options.values())
            elif isinstance(options, list):
                values.extend(o.get("value") if isinstance(o, dict) else o for o in options)
            for value in values:
                tokens = _label_tokens(value) if isinstance(value, str) else ()
                if tokens:
                    labels.add(tokens)
        labels |= titles if len(titles) > 1 else {t for t in titles if not _name_words(t)}
    return labels


def _is_variant_label_not_product_title(
    title: Any, *, variant_lists: Tuple[Any, ...], product_names: Tuple[Any, ...]
) -> bool:
    """Is `title` one of the product's OPTION LABELS rather than the product's name?

    True when it matches a variant's option label (exactly or as a token permutation) and shares
    no word with any of the product's own names -- "50 ml | 1.7 fl. oz.", "Default Title", "Black".
    A variant-qualified title that still names the product ("Cica Cream - 50ml") is not a label.
    """
    tokens = _label_tokens(title)
    if not tokens:
        return False
    if " ".join(str(title).lower().split()) in _PLACEHOLDER_VARIANT_TITLES:
        return True
    if tokens not in _variant_option_labels(*variant_lists):
        return False
    known_words: set = set()
    for name in product_names:
        known_words |= _name_words(_label_tokens(name))
    return not (_name_words(tokens) & known_words)


def _distinct_variant_titles(variants: List[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for v in variants:
        if not isinstance(v, dict):
            continue
        t = _normalize_variant_title(v.get("title"))
        if t and t not in out:
            out.append(t)
    return out


def _distinct_variant_ids(variants: List[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for v in variants:
        if not isinstance(v, dict):
            continue
        raw = v.get("variant_id") or v.get("variantId") or v.get("id") or v.get("sku") or v.get("sku_id")
        if raw is None:
            continue
        s = str(raw).strip()
        if s and s not in out:
            out.append(s)
    return out


# The EXTENDED shade fold's stamp on a seed variant whose "url" is the listing it was taken from
# (ingestion.SEED_VARIANT_URL_SOURCE; spelled here so this route imports no ingestion code, as
# routes/agent_shop_gateway does; a test pins the two). Other writers store a variant "url" too
# (a ?variant= link on the seed's own page), so a bare url protects nothing.
_FOLD_URL_SOURCE = "shade_fold_listing"


def _is_protected_seed_variant(variant: Dict[str, Any]) -> bool:
    """A stored variant a WRITER vouched for: the drain's `merchant_issued` provenance, or the shade
    fold's own listing url. Bare digits are not enough -- the extractor names a read variant by its
    `sku`, `productID` or `gtin13`, so a page read stores digits too, and freezing those would stop
    the refresh correcting its own earlier read."""
    return (
        variant.get("variant_id_provenance") == "merchant_issued"
        or variant.get("url_source") == _FOLD_URL_SOURCE
    )


def _writer_stamps(variant: Dict[str, Any]) -> Dict[str, Any]:
    """The protected variant's stamps a page read cannot reproduce, and nothing else."""
    out: Dict[str, Any] = {}
    if variant.get("variant_id_provenance") == "merchant_issued":
        out["variant_id_provenance"] = "merchant_issued"
    if variant.get("url_source") == _FOLD_URL_SOURCE and variant.get("url"):
        out.update(url=variant["url"], url_source=_FOLD_URL_SOURCE)
    return out


def _variant_identity_keys(variant: Dict[str, Any]) -> set:
    native = _native_refresh_variant_ids(variant)
    if native:
        return native
    raw = variant.get("variant_id") or variant.get("variantId") or variant.get("id")
    return {str(raw).strip()} if raw not in (None, "") and str(raw).strip() else set()


def _incoming_keeps_protected_variants(
    *, existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]
) -> bool:
    """True unless replacing `existing` with `incoming` would drop a protected variant.

    A page read names variants by whatever its JSON-LD carries: the merchant SKU code, or the
    offer `@id` (`/products/<handle>?variant=<id>#offer`). The retailer-ingest drain stores the
    merchant's own Shopify ids, and the SKUs, offers and gateway PDP are keyed by them. Measured
    2026-10-13: the nightly refresh replaced such seeds with the page's ids because the page also
    lists a product-level offer (one id more), and the PDP then matched none of its SKUs and
    served no price. Each protected variant must reappear in `incoming` under the same id.

    A protected variant with NO id cannot be named by any read, so it does not count: holding the
    list for it would refuse every replacement forever, and since no read can re-price it the
    refresh would also call the seed stale every night."""
    protected = [_variant_identity_keys(v) for v in existing if _is_protected_seed_variant(v)]
    if not protected:
        return True
    incoming_keys = set().union(*(_variant_identity_keys(v) for v in incoming)) if incoming else set()
    # A nameless variant's empty key set is a subset of any read's: it never holds the list.
    return all(keys <= incoming_keys for keys in protected)


def _adopt_seed_variants(
    *, existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """`incoming`, with each protected stored variant's stamps carried onto the incoming variant of
    the same id (a page read never carries them, and dropping them would demote the id). Price,
    stock and currency always come from the read."""
    stamps: Dict[str, Dict[str, Any]] = {}
    for v in existing:
        if _is_protected_seed_variant(v):
            for key in _variant_identity_keys(v):
                stamps[key] = _writer_stamps(v)
    out: List[Dict[str, Any]] = []
    for v in incoming:
        carried = next((stamps[k] for k in _variant_identity_keys(v) if k in stamps), None)
        out.append({**v, **carried} if carried else v)
    return out


def _stated_variant_currencies(variants: List[Dict[str, Any]]) -> set:
    return {
        str(v.get(k)).strip().upper()
        for v in variants or []
        if isinstance(v, dict)
        for k in ("price_currency", "currency")
        if v.get(k) and str(v.get(k)).strip()
    }


def _foreign_variant_currencies(
    *, existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]], row_currency: Optional[str]
) -> List[str]:
    """The currencies `incoming` (a page read's variants) states that this seed may not adopt.

    A page read's variants carry the currency the PAGE was served in, and a store can geo-serve
    another market's page to the crawler. Probed 2026-10-13: a US/USD seed that read a CAD-priced
    page stored CAD variant prices. The offer dual-write refused the offer, but the seed kept them,
    and the builders price offers from its variants. The rule is region_pricing's
    `foreign_seed_currencies`: the row's currency holds when it is storable, else the stored
    variants' currencies do."""
    return foreign_seed_currencies(
        _stated_variant_currencies(incoming), row=row_currency, stored=_stated_variant_currencies(existing)
    )


def _foreign_refresh_variant_currencies(
    *, existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]], row_currency: Optional[str]
) -> List[str]:
    """The refresh's stricter form: a scraped read never moves a seed off its ROW currency.

    The refresh refuses a row currency change (`skipped_currency_mismatch`, below), because a misread
    currency is likelier than a merchant changing one: a KRW row read as "USD" would otherwise be
    restated as $22,000. Variants follow the row, or the two disagree after the refresh (row CAD,
    variants USD). So a row with a currency takes only reads in it, and only when it is storable: a
    CAD row (a create from a geo-served page) takes nothing, or its first refresh would store the
    CAD variants the create refused. A row with none falls to the shared rule, held to its stored
    variants. Changing a seed's currency is left to an employee's re-create, which applies the
    full rule."""
    row = str(row_currency or "").strip().upper()
    if not row:
        return _foreign_variant_currencies(existing=existing, incoming=incoming, row_currency=None)
    return sorted(_stated_variant_currencies(incoming) - ({row} & seed_storable_currencies()))


def _read_heals_stored_currency(*, existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> bool:
    """True when a read the currency gate admitted should REPLACE stored variants priced in another
    currency, though it is no richer than them.

    The adoption rules replace a list only with a richer read, and the reconcile never re-prices
    across currencies, so variants an earlier read left in CAD stayed CAD under a USD read of the
    same sizes. The read must name every stored variant: replacing a list it does not cover would
    drop sizes (a stored variant with no id is never covered), and #2601's protected variants are
    among those it must name."""
    read_currencies = _stated_variant_currencies(incoming)
    if not read_currencies or not (_stated_variant_currencies(existing) - read_currencies):
        return False
    named = set().union(*(_variant_identity_keys(v) for v in incoming))
    # A stored variant with no id cannot be named by any read, so the read does not cover it.
    return all((keys := _variant_identity_keys(v)) and keys <= named for v in existing)


def _refuse_unstorable_employee_variants(
    variants: Optional[List[Dict[str, Any]]],
    *,
    stored_variants: List[Dict[str, Any]],
    row_currency: Optional[str],
) -> None:
    """An employee may set a seed's variants by hand, and may change its currency so (the sticky
    rule binds a scraped read, not a person), but may not BRING IN a currency no seed may store, nor
    a second one. The preview hands the UI the page read's variants, so a geo-served read could
    otherwise round-trip through the form.

    Only a currency the seed does not already hold counts. Both portal editors send the whole stored
    list back on every save, so refusing what is already stored would make a seed priced in GBP, or
    left in CAD by an earlier read, uneditable: even disabling it would fail.

    A seed's currency is its ROW's: the nightly refresh holds variants to it and heals variants priced
    otherwise. An employee moving the variants to another currency moves `price_currency` with them."""
    stated = _stated_variant_currencies(variants or [])
    held = _stated_variant_currencies(stored_variants) | {str(row_currency or "").strip().upper()}
    brought = stated - held
    if not brought:
        return
    refused = sorted(brought) if len(stated) > 1 else sorted(brought - seed_storable_currencies())
    if refused:
        raise HTTPException(status_code=422, detail=f"VARIANT_CURRENCY_NOT_STORABLE:{','.join(refused)}")


def _variant_adoption_refusal(foreign_currencies: List[str]) -> Optional[Dict[str, Any]]:
    return {"reason": "currency_not_the_seeds", "currencies": foreign_currencies} if foreign_currencies else None


def _would_replace_selected_shopify_variant(
    seed_data: Dict[str, Any], incoming: List[Dict[str, Any]]
) -> bool:
    """A page can list many SKUs for one selected, storefront-stamped listing.

    Keep its single stored option unless the read names only that same variant. This
    guards automatic list replacement, not explicit edits or price/stock reconciliation.
    """
    from services.shopify_variant_identity import sole_stamped_variant_id

    stored = _seed_variants(seed_data)
    if len(stored) != 1:
        return False
    selected = sole_stamped_variant_id(seed_data)
    if not selected or str(seed_data.get("selected_variant_id") or "") != selected:
        return False
    if _variant_identity_keys(stored[0]) != {selected}:
        return False
    return len(incoming) != 1 or _variant_identity_keys(incoming[0]) != {selected}


def _should_overwrite_seed_variants(
    *,
    existing: List[Dict[str, Any]],
    incoming: List[Dict[str, Any]],
    product_title: Optional[str],
) -> bool:
    if not incoming:
        return False
    if not existing:
        return True
    if not _incoming_keeps_protected_variants(existing=existing, incoming=incoming):
        return False

    existing_score = _best_variant_title_score(existing, product_title)
    incoming_score = _best_variant_title_score(incoming, product_title)
    if incoming_score < existing_score:
        return False

    # Overwrite only when existing titles are weak or degenerate.
    if existing_score <= 1 and incoming_score >= 2:
        return True

    existing_titles = _distinct_variant_titles(existing)
    incoming_titles = _distinct_variant_titles(incoming)
    if len(incoming_titles) > len(existing_titles):
        return True

    existing_ids = _distinct_variant_ids(existing)
    incoming_ids = _distinct_variant_ids(incoming)
    if len(incoming_ids) > len(existing_ids):
        return True

    return False


def _seed_variant_description_map(variants: List[Dict[str, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for idx, variant in enumerate(variants or []):
        if not isinstance(variant, dict):
            continue
        variant_id = str(
            variant.get("variant_id")
            or variant.get("variantId")
            or variant.get("id")
            or variant.get("sku")
            or variant.get("sku_id")
            or f"variant-{idx + 1}"
        ).strip()
        description = str(variant.get("description") or "").strip()
        if variant_id and description:
            out[variant_id] = description
    return out


# `description_source` values (see services.external_offers_service._extract_from_html) whose text
# the refresh never stores as a seed's description: og/meta description tags are SEO copy.
_REFUSED_DESCRIPTION_SOURCES = frozenset({"meta"})

# Who wrote `seed_data.image_urls`. The refresh stamps a gallery it writes as a page read; a
# gallery any other writer stamped (e.g. the drain's "storefront_products_json") is never replaced
# by a page read. Unstamped galleries (written before the stamp) follow the page-read rule.
SEED_IMAGE_URLS_SOURCE_KEY = "image_urls_source"
SEED_IMAGE_URLS_SOURCE_PAGE_READ = "page_read"
# A gallery an employee set (PATCH, or seed creation's own `image_urls`): no page read replaces it.
SEED_IMAGE_URLS_SOURCE_EMPLOYEE = "employee"
# Where a seed's stored description came from, when a page read wrote it ("jsonld" | "page_long" |
# "meta" | "unknown"). "meta"/"unknown" text is fill-only: real copy from a later read replaces it.
SEED_DESCRIPTION_SOURCE_KEY = "description_source"
_FILL_ONLY_DESCRIPTION_SOURCES = {"meta", "unknown"}
# Copy an employee supplied (creation body, CSV import): never upgraded by a page read.
SEED_DESCRIPTION_SOURCE_EMPLOYEE = "employee"
# Who wrote the seed's title. An untitled creation takes the page's name, which on a page with several priced
# products is the name of the node that priced it (a component on a bundle page, be#2746 review P2-A). Only a
# title a person typed may name a pricing node for the ambiguous-price guard.
SEED_TITLE_SOURCE_KEY = "title_source"
SEED_TITLE_SOURCE_EMPLOYEE = "employee"
SEED_TITLE_SOURCE_PAGE = "page"


def _title_key(value: Any) -> str:
    """A title's comparison key: NFKC, casefolded, letters, marks and digits only, in every script (a CJK, Hangul or
    Thai title keeps its characters; the ASCII-only key made every non-Latin title "", review P3-3). "" for none."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] in ("L", "M", "N"))


def _same_title(a: Any, b: Any) -> bool:
    """Both titles present and equal by `_title_key`. A missing title is unknown, never equal."""
    key = _title_key(a)
    return bool(key) and key == _title_key(b)


def _title_keys_without_brand(value: Any, brands: Iterable[Any]) -> set:
    """`_title_key(value)`, plus the same key with a brand cut from its start, its end, or both. Empty keys never."""
    key = _title_key(value)
    if not key:
        return set()
    out = {key}
    for brand in brands:
        if isinstance(brand, dict):
            brand = brand.get("name")
        cut = _title_key(brand) if isinstance(brand, str) else ""
        if not cut:
            continue
        head = key[len(cut):] if key.startswith(cut) else key        # the prefix cut, if there is one
        both = head[: -len(cut)] if head.endswith(cut) else head      # then the suffix
        out |= {k for k in (head, both) if k}
    return out


def _same_title_but_brand(a: Any, b: Any, brands: Iterable[Any] = ()) -> bool:
    """`_same_title`, where a brand prefix or suffix on either side does not count as a difference (review be#2764
    P3-B): the guard's matcher drops brand words, so cutting the brand from a prefilled page name is not typing a
    title. A missing title is unknown, never equal."""
    brands = tuple(brands)
    return bool(_title_keys_without_brand(a, brands) & _title_keys_without_brand(b, brands))


def _guard_title_and_origin(title: Any, seed_data: Any) -> Tuple[Optional[str], str]:
    """(the title the ambiguous-price guard may name a pricing node by, where it came from).

    Only a row stamped `employee` vouches for its title. Every other row is decided by url alone, which can only
    refuse more:
      * `page`: an untitled creation stored the page's name, which on a bundle page is the pricing component's own;
      * an UNSTAMPED row (written before the stamp, or by another writer) cannot tell a typed title from one copied
        from the page (review P2-D): its stored `snapshot.title` is rewritten by every page fetch, a bot-challenge
        page or a page without JSON-LD included, so comparing against it fails open after one such night.
    The origin is for the decision log only (no title text): employee | page | legacy_equal | legacy_differs |
    unknown_stamp | none. `legacy_differs` is the unstamped row whose title is not its stored page name: the one a
    person may have typed, which this rule now decides by url (what shadow sizes).
    """
    text = str(title or "").strip()
    if not text:
        return None, "none"
    data = seed_data if isinstance(seed_data, dict) else {}
    source = data.get(SEED_TITLE_SOURCE_KEY)
    if source == SEED_TITLE_SOURCE_EMPLOYEE:
        return text, "employee"
    if source == SEED_TITLE_SOURCE_PAGE:
        return None, "page"
    if source is not None:
        return None, "unknown_stamp"
    snapshot = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else {}
    return None, ("legacy_equal" if _same_title(text, snapshot.get("title")) else "legacy_differs")


def _seed_title_a_person_typed(title: Any, seed_data: Any) -> Optional[str]:
    """The seed's title when a person typed it (the row is stamped `employee`), else None: the guard then decides by
    url alone. See `_guard_title_and_origin`."""
    return _guard_title_and_origin(title, seed_data)[0]


def _title_source_at_creation(
    body_title: Any,
    *,
    page_names: Iterable[Any],
    existing_seed_data: Any = None,
    existing_title: Any = None,
    title_from_row: bool = False,
    brands: Iterable[Any] = (),
) -> str:
    """Who wrote the title a creation stores: `employee` or `page`. Titles compare by `_same_title_but_brand`.

    * A re-create re-sending the row's own title keeps who wrote it: `employee` only when the row is already stamped
      so, else the page's (be#2764 review P3-A: this read may have no name, or a challenge page's, to compare with,
      and an unstamped or `page` row's title was not typed).
    * A body title equal to the page's own name (this read's snapshot title, or its pricing node's name) is the
      page's: the portal pre-fills the create form from `/external-seeds/preview`, which returns that name (review
      P2-C). It is then decided by url alone, which can only refuse.
    * An untitled re-create that keeps the row's title (this read gave no name) keeps the row's `employee` stamp
      (review P3-4); else the title is the page's.
    """
    existing = existing_seed_data if isinstance(existing_seed_data, dict) else {}
    typed_before = existing.get(SEED_TITLE_SOURCE_KEY) == SEED_TITLE_SOURCE_EMPLOYEE
    brands = tuple(brands)
    text = str(body_title or "").strip()
    if not text:
        return SEED_TITLE_SOURCE_EMPLOYEE if (title_from_row and typed_before) else SEED_TITLE_SOURCE_PAGE
    if _same_title_but_brand(text, existing_title, brands):
        return SEED_TITLE_SOURCE_EMPLOYEE if typed_before else SEED_TITLE_SOURCE_PAGE
    if any(_same_title_but_brand(text, name, brands) for name in page_names):
        return SEED_TITLE_SOURCE_PAGE
    return SEED_TITLE_SOURCE_EMPLOYEE


def _page_variant_key(variant: Any) -> Optional[Tuple[str, Optional[float], str]]:
    """(variant id, price, currency) as the preview shows it and the portal copies it; None without an id."""
    if not isinstance(variant, dict):
        return None
    vid = str(variant.get("variant_id") or "").strip()
    if not vid:
        return None
    amount = _as_price(variant.get("price_amount"))
    return vid, (round(amount, 2) if amount is not None else None), str(variant.get("price_currency") or "").strip().upper()


def _body_values_from_the_page(
    *,
    body_price_amount: Any,
    body_price_currency: Any,
    body_variants: Any,
    page_price_amount: Any,
    page_price_currency: Any,
    evidence: Any,
) -> List[str]:
    """Which body values a refused creation got from the page (be#2764 review P2-E): `price` and / or `variants`.

    The portal pre-fills the price, its currency and the variants from `/external-seeds/preview`, which shows the
    page's pricing node and `evidence.variants` unguarded (on a bundle page: a component, and the components).
    * `price`: the body amount is the refused node's price, with no currency or the node's own.
    * `variants`: every body variant (id, price, currency) is one of the page's `evidence.variants` (the portal
      copies them, and may drop some). A variant a person added or repriced makes the whole list theirs.
    A value a person typed differently stands. Never raises (anything odd: not the page's)."""
    out: List[str] = []
    try:
        amount, page_amount = _as_price(body_price_amount), _as_price(page_price_amount)
        currency = str(body_price_currency or "").strip().upper()
        if (amount is not None and page_amount is not None and abs(amount - page_amount) < 0.005
                and currency in ("", str(page_price_currency or "").strip().upper())):
            out.append("price")
        raw = evidence.get("variants") if isinstance(evidence, dict) else None
        page_keys = {k for k in (_page_variant_key(v) for v in (raw if isinstance(raw, list) else [])) if k}
        if isinstance(body_variants, list) and body_variants and page_keys:
            keys = [_page_variant_key(v) for v in body_variants]
            if all(k is not None and k in page_keys for k in keys):
                out.append("variants")
    except Exception:  # noqa: BLE001 - never cost a creation
        return out
    return out


def _snapshot_evidence_content(evidence: Any) -> Dict[str, Any]:
    """The gallery and description a page read may give a seed, by where they came from.

    - `image_urls` is the read's gallery only when the snapshot marks it as the images the page
      DECLARES as the product's (`image_urls_scope`). A snapshot written before the extractor
      split them holds every image the page rendered -- nav tiles, banners, Instagram posts --
      and gives no gallery; `gallery_declared` says which.
    - `description` is the page's real copy (JSON-LD or its long-description block), with its
      `description_source`. og/meta description text (SEO copy), or text whose source a snapshot
      from before the split never recorded, is never `description`: it is `fill_only_description`,
      which may fill a seed that has NO description and nothing else (the owner 2026-10-15), and
      `description_refused_source` names why ("meta" | "unknown").
    - `meta_description` is the page's own meta text, so a seed already storing that exact SEO
      line can be upgraded to real copy.
    One function for the refresh, seed creation and the creation preview, so all three store
    (or show) the same thing."""
    out: Dict[str, Any] = {
        "image_urls": [],
        "gallery_declared": False,
        "description": None,
        "description_source": None,
        "fill_only_description": None,
        "description_refused_source": None,
        "meta_description": None,
    }
    if not isinstance(evidence, dict):
        return out
    out["gallery_declared"] = evidence.get("image_urls_scope") == IMAGE_URLS_SCOPE_DECLARED
    raw_images = evidence.get("image_urls") or evidence.get("imageUrls") or evidence.get("images")
    if out["gallery_declared"] and isinstance(raw_images, list):
        cleaned = [str(u).strip() for u in raw_images if isinstance(u, str) and str(u).strip()]
        out["image_urls"] = _dedupe_seed_image_urls(cleaned, limit=20)
    raw_meta = evidence.get("meta_description")
    if isinstance(raw_meta, str) and raw_meta.strip():
        out["meta_description"] = raw_meta.strip()
    raw_desc = evidence.get("description")
    if isinstance(raw_desc, str) and raw_desc.strip():
        source = str(evidence.get("description_source") or "").strip() or None
        if source is None or source in _REFUSED_DESCRIPTION_SOURCES:
            refused = source or "unknown"
            out["description_refused_source"] = refused
            out["fill_only_description"] = raw_desc.strip()
            if refused in _REFUSED_DESCRIPTION_SOURCES and not out["meta_description"]:
                out["meta_description"] = raw_desc.strip()
        else:
            out["description"] = raw_desc.strip()
            out["description_source"] = source
    return out


def _seed_description_is_upgradable(seed_data: Dict[str, Any], meta_description: Optional[str]) -> bool:
    """May a page read's real copy replace the seed's stored description? Only SEO copy a page read
    put there -- tagged fill-only, or exactly the page's own meta line -- and never an employee's
    own description (`manual_overrides.description`)."""
    existing = str(seed_data.get("description") or "").strip()
    if not existing:
        return False
    if _ensure_json_obj(seed_data.get("manual_overrides")).get("description"):
        return False
    source = seed_data.get(SEED_DESCRIPTION_SOURCE_KEY)
    if source == SEED_DESCRIPTION_SOURCE_EMPLOYEE:
        return False
    if source in _FILL_ONLY_DESCRIPTION_SOURCES:
        return True
    return bool(meta_description) and existing == meta_description


def _should_replace_localized_copy(
    *,
    existing_text: Optional[str],
    incoming_text: Optional[str],
    market: Optional[str],
    previous_canonical_url: Optional[str],
    refreshed_canonical_url: Optional[str],
) -> bool:
    existing = str(existing_text or "").strip()
    incoming = str(incoming_text or "").strip()
    if not existing or not incoming or existing == incoming:
        return False

    market_normalized = str(market or "").strip().upper()
    expected_locale = MARKET_LOCALE_SEGMENT.get(market_normalized, "")
    previous_locale = parse_locale_segment(str(previous_canonical_url or ""))
    refreshed_locale = parse_locale_segment(str(refreshed_canonical_url or ""))
    locale_corrected = bool(expected_locale and refreshed_locale == expected_locale and previous_locale and previous_locale != refreshed_locale)

    existing_language = detect_language(existing)
    incoming_language = detect_language(incoming)
    incoming_looks_english = incoming_language is None
    existing_is_non_english = existing_language in {"de", "fr", "es"}

    if locale_corrected and incoming_looks_english:
        return True
    if market_normalized == "US" and existing_is_non_english and incoming_looks_english:
        return True
    return False


def _should_replace_seed_variant_content(
    *,
    existing: List[Dict[str, Any]],
    incoming: List[Dict[str, Any]],
    market: Optional[str],
    previous_canonical_url: Optional[str],
    refreshed_canonical_url: Optional[str],
) -> bool:
    if not incoming:
        return False
    if not _incoming_keeps_protected_variants(existing=existing, incoming=incoming):
        return False
    existing_map = _seed_variant_description_map(existing)
    incoming_map = _seed_variant_description_map(incoming)
    if not existing_map or not incoming_map:
        return False

    shared_ids = [variant_id for variant_id in incoming_map.keys() if variant_id in existing_map]
    if not shared_ids:
        return False

    return any(
        _should_replace_localized_copy(
            existing_text=existing_map.get(variant_id),
            incoming_text=incoming_map.get(variant_id),
            market=market,
            previous_canonical_url=previous_canonical_url,
            refreshed_canonical_url=refreshed_canonical_url,
        )
        for variant_id in shared_ids
    )


def _seed_primary_price(seed_row: Dict[str, Any], seed_data: Dict[str, Any]) -> Dict[str, Any]:
    variants = _seed_variants(seed_data)
    for v in variants:
        amt = v.get("price_amount")
        cur = v.get("price_currency") or v.get("currency")
        if amt is not None:
            return {"amount": amt, "currency": cur}
    return {"amount": seed_row.get("price_amount"), "currency": seed_row.get("price_currency")}


def _is_external_seed_product_key(*, merchant_id: str, platform: str) -> bool:
    return merchant_id == EXTERNAL_SEED_MERCHANT_ID and platform == EXTERNAL_SEED_PLATFORM


async def _fetch_external_seed_rows_by_external_product_id(
    *,
    external_product_id: str,
    limit: int = 50,
    allow_attached_product_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    await _ensure_external_seeds_table()
    values: Dict[str, Any] = {"external_product_id": external_product_id, "limit": limit}
    attached_clause = ""
    if allow_attached_product_key:
        values["allow_attached_product_key"] = allow_attached_product_key
        attached_clause = " AND (attached_product_key IS NULL OR attached_product_key = :allow_attached_product_key)"
    try:
        rows = await database.fetch_all(
            """
            SELECT *
            FROM external_product_seeds
            WHERE status = 'active'
              AND (
                external_product_id = :external_product_id
                OR (seed_data->>'external_product_id') = :external_product_id
              )
            """
            + attached_clause
            + """
            ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
            LIMIT :limit
            """,
            values,
        )
    except Exception:
        rows = await database.fetch_all(
            """
            SELECT *
            FROM external_product_seeds
            WHERE status = 'active'
              AND external_product_id = :external_product_id
            """
            + attached_clause
            + """
            ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
            LIMIT :limit
            """,
            values,
        )
    return [dict(r) for r in (rows or [])]


_SHOPIFY_SIZE_SUFFIX_RE = re.compile(r"_(\d{2,4})x(\d{0,4})?(?=\.(?:jpe?g|png|webp|gif|avif))", re.IGNORECASE)


def _seed_image_dedupe_key(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    try:
        parsed = urlparse(s)
    except Exception:
        return s
    netloc = (parsed.hostname or parsed.netloc or "").lower()
    path = parsed.path or ""
    if "cdn.shopify.com" in netloc:
        path = _SHOPIFY_SIZE_SUFFIX_RE.sub("", path)
    qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in {"width", "w", "height", "h", "dpr", "quality", "q"}
    ]
    query = urlencode(sorted(qs, key=lambda kv: (kv[0].lower(), kv[1])), doseq=True)
    if query:
        return f"{netloc}{path}?{query}"
    return f"{netloc}{path}"


def _seed_image_resolution_score(url: str) -> float:
    s = str(url or "").strip()
    if not s:
        return 0.0
    try:
        parsed = urlparse(s)
    except Exception:
        return 0.0

    width: Optional[int] = None
    height: Optional[int] = None
    dpr: Optional[float] = None
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        kl = k.lower()
        if width is None and kl in {"width", "w"}:
            try:
                width = int(re.sub(r"[^0-9]", "", v) or "0") or None
            except Exception:
                width = None
        elif height is None and kl in {"height", "h"}:
            try:
                height = int(re.sub(r"[^0-9]", "", v) or "0") or None
            except Exception:
                height = None
        elif dpr is None and kl == "dpr":
            try:
                dpr = float(re.sub(r"[^0-9.]", "", v) or "0") or None
            except Exception:
                dpr = None

    score = 0.0
    if width is not None and height is not None:
        score = float(width * height)
    elif width is not None:
        score = float(width)
    elif height is not None:
        score = float(height)

    m = _SHOPIFY_SIZE_SUFFIX_RE.search(parsed.path or "")
    if m:
        try:
            w = int(m.group(1) or "0") or 0
        except Exception:
            w = 0
        try:
            h = int(m.group(2) or "0") if m.group(2) else 0
        except Exception:
            h = 0
        if w and h:
            score = max(score, float(w * h))
        elif w:
            score = max(score, float(w))

    if score and dpr and dpr > 0:
        score *= float(dpr * dpr)
    return score


def _dedupe_seed_image_urls(urls: List[str], *, limit: int = 20) -> List[str]:
    out: List[str] = []
    idx_by_key: Dict[str, int] = {}
    score_by_key: Dict[str, float] = {}
    for u in urls or []:
        if not isinstance(u, str):
            continue
        uu = u.strip()
        if not uu or not uu.startswith(("http://", "https://")):
            continue
        key = _seed_image_dedupe_key(uu) or uu
        score = _seed_image_resolution_score(uu)
        if key in idx_by_key:
            if score > score_by_key.get(key, -1.0):
                out[idx_by_key[key]] = uu
                score_by_key[key] = score
            continue
        if len(out) >= limit:
            continue
        idx_by_key[key] = len(out)
        score_by_key[key] = score
        out.append(uu)
    return out


def _normalize_seed_image_urls(*, seed_data: Dict[str, Any], row: Dict[str, Any]) -> List[str]:
    candidates: List[str] = []
    raw_list = seed_data.get("image_urls")
    if isinstance(raw_list, list):
        candidates.extend([str(u) for u in raw_list if isinstance(u, str)])
    for u in [seed_data.get("image_url"), row.get("image_url")]:
        if isinstance(u, str):
            candidates.append(u)

    return _dedupe_seed_image_urls(candidates, limit=20)


def _normalize_seed_brand(seed_data: Dict[str, Any]) -> Optional[str]:
    raw = seed_data.get("brand") or seed_data.get("product", {}).get("brand")
    if isinstance(raw, dict):
        raw = raw.get("name") or raw.get("brand")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _seed_variant_to_raw_row(
    *,
    v: Dict[str, Any],
    idx: int,
    external_product_id: str,
    default_currency: str,
    fallback_price_amount: Optional[float],
) -> Dict[str, Any]:
    variant_id = str(v.get("variant_id") or v.get("id") or v.get("sku") or f"{external_product_id}:{idx + 1}").strip()
    title = v.get("title") or v.get("name") or f"Variant {idx + 1}"
    raw_amount = v.get("price_amount")
    if raw_amount is None:
        raw_amount = v.get("price") or v.get("amount") or v.get("value")
    price_amount: Optional[float] = None
    if raw_amount is not None and raw_amount != "":
        try:
            price_amount = float(raw_amount)
        except Exception:
            price_amount = None
    if price_amount is None:
        price_amount = fallback_price_amount

    raw_currency = v.get("price_currency") or v.get("currency") or default_currency
    price_currency = str(raw_currency or default_currency).strip().upper() or default_currency

    availability = _normalize_seed_availability(v.get("availability"))
    available: Optional[bool] = None
    if availability in (None, "in_stock"):
        available = True
    elif availability == "out_of_stock":
        available = False

    image_url = v.get("image_url") or v.get("imageUrl") or v.get("imageURL") or v.get("image")
    if image_url is None:
        imgs = v.get("image_urls") or v.get("images")
        if isinstance(imgs, list) and imgs:
            image_url = imgs[0]
    if isinstance(image_url, dict):
        image_url = image_url.get("url") or image_url.get("image_url") or image_url.get("src")
    if not isinstance(image_url, str):
        image_url = None
    else:
        image_url = image_url.strip() or None

    label_image_url = v.get("label_image_url") or v.get("swatch_image_url") or v.get("thumbnail_url") or v.get("thumbnailUrl")
    if isinstance(label_image_url, dict):
        label_image_url = label_image_url.get("url") or label_image_url.get("image_url") or label_image_url.get("src")
    if not isinstance(label_image_url, str):
        label_image_url = None
    else:
        label_image_url = label_image_url.strip() or None

    out: Dict[str, Any] = {
        "variant_id": variant_id,
        "title": title,
        "price_amount": price_amount,
        "price_currency": price_currency,
        **({"availability": availability} if availability is not None else {}),
        **({"available": available} if available is not None else {}),
        **({"image_url": image_url} if image_url else {}),
        **({"label_image_url": label_image_url} if label_image_url else {}),
    }
    return out


def _seed_variant_to_standard_variant(
    *,
    raw_row: Dict[str, Any],
    fallback_price: float,
) -> Dict[str, Any]:
    vid = str(raw_row.get("variant_id") or "").strip() or "∅"
    title = str(raw_row.get("title") or "Variant").strip() or "Variant"
    price_amount = raw_row.get("price_amount")
    try:
        price = float(price_amount) if price_amount is not None else float(fallback_price)
    except Exception:
        price = float(fallback_price)
    image_url = raw_row.get("image_url")
    if not isinstance(image_url, str) or not image_url.strip():
        image_url = None
    return {
        "id": vid,
        "variant_id": vid,
        "title": title,
        "sku": vid,
        "price": price,
        "inventory_quantity": 0,
        **({"image_url": image_url} if image_url else {}),
    }


async def _build_external_seed_product_view(
    *,
    external_product_id: str,
    allow_attached_product_key: Optional[str] = None,
) -> Dict[str, Any]:
    rows = await _fetch_external_seed_rows_by_external_product_id(
        external_product_id=external_product_id,
        allow_attached_product_key=allow_attached_product_key,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="PRODUCT_NOT_FOUND")

    primary_row = rows[0]
    seed_data = _ensure_json_obj(primary_row.get("seed_data"))

    title = (
        seed_data.get("title")
        or primary_row.get("title")
        or primary_row.get("canonical_url")
        or primary_row.get("destination_url")
        or external_product_id
    )
    description = get_primary_description(primary_row)

    primary_price = _seed_primary_price(primary_row, seed_data)
    raw_amount = primary_price.get("amount")
    try:
        price = float(raw_amount) if raw_amount is not None else 0.0
    except Exception:
        price = 0.0
    currency = str(primary_price.get("currency") or "USD").strip().upper() or "USD"

    image_urls = _normalize_seed_image_urls(seed_data=seed_data, row=primary_row)
    image_url = image_urls[0] if image_urls else None

    seed_variants = _seed_variants(seed_data)
    raw_variants: List[Dict[str, Any]] = []
    std_variants: List[Dict[str, Any]] = []
    for idx, v in enumerate(seed_variants):
        if not isinstance(v, dict):
            continue
        raw_row = _seed_variant_to_raw_row(
            v=v,
            idx=idx,
            external_product_id=external_product_id,
            default_currency=currency,
            fallback_price_amount=(float(raw_amount) if raw_amount is not None else None),
        )
        raw_variants.append(raw_row)
        std_variants.append(_seed_variant_to_standard_variant(raw_row=raw_row, fallback_price=price))
        if len(raw_variants) >= 50:
            break

    if not std_variants:
        std_variants = [
            {
                "id": external_product_id,
                "variant_id": external_product_id,
                "title": "Default",
                "sku": external_product_id,
                "price": price,
                "inventory_quantity": 0,
                **({"image_url": image_url} if image_url else {}),
            }
        ]
        raw_variants = [
            {
                "variant_id": "∅",
                "title": "Default (no variants)",
                "price_amount": (price if raw_amount is not None else None),
                "price_currency": currency,
                **({"image_url": image_url} if image_url else {}),
            }
        ]

    vendor = _normalize_seed_brand(seed_data)

    product_data: Dict[str, Any] = {
        "id": external_product_id,
        "product_id": external_product_id,
        "platform": EXTERNAL_SEED_PLATFORM,
        "merchant_id": EXTERNAL_SEED_MERCHANT_ID,
        "title": title,
        "description": description,
        "vendor": vendor,
        "product_type": "external",
        "tags": [],
        "price": price,
        "currency": currency,
        "inventory_quantity": 0,
        "orderable": False,
        "image_url": image_url,
        "images": image_urls,
        "variants": std_variants,
        "updated_at": primary_row.get("updated_at") or primary_row.get("created_at"),
        "platform_metadata": {
            "source": "external_seed",
            "external_product_id": external_product_id,
            "domain": primary_row.get("domain"),
            "canonical_url": primary_row.get("canonical_url"),
            "destination_url": primary_row.get("destination_url"),
            "seed_ids": [str(r.get("id")) for r in rows if r.get("id")],
        },
    }

    raw: Dict[str, Any] = {
        "title": title,
        "description": description,
        "image_url": image_url,
        "images": image_urls,
        "variants": raw_variants,
        "source": "external_seed",
        "external_product_id": external_product_id,
        "seed_primary": {
            "id": primary_row.get("id"),
            "market": primary_row.get("market"),
            "tool": primary_row.get("tool"),
            "utm_template": primary_row.get("utm_template") or seed_data.get("utm_template"),
            "partner_type": primary_row.get("partner_type") or seed_data.get("partner_type"),
            "disclosure_text": primary_row.get("disclosure_text")
            or seed_data.get("disclosure_text")
            or DEFAULT_DISCLOSURE_TEXT,
            "destination_url": primary_row.get("destination_url"),
            "canonical_url": primary_row.get("canonical_url"),
            "domain": primary_row.get("domain"),
            "price_amount": primary_row.get("price_amount"),
            "price_currency": primary_row.get("price_currency"),
            "availability": primary_row.get("availability"),
            "updated_at": _to_iso(primary_row.get("updated_at") or primary_row.get("created_at")),
        },
        "seed_data": seed_data,
    }

    cached_at = primary_row.get("updated_at") or primary_row.get("created_at")
    return {"product_data": product_data, "raw": raw, "cached_at": cached_at}


def _seed_merchant_display_name(seed_data: Dict[str, Any], domain: Optional[str]) -> Optional[str]:
    val = seed_data.get("merchant_display_name") or seed_data.get("brand") or domain
    if isinstance(val, str):
        val = val.strip()
        return val or None
    return None


def _normalize_market(market: Optional[str]) -> str:
    # Absent (None / blank) reads as US, as before. Only an ASCII value is upper-cased: case mapping reads a
    # look-alike ('ſg') as a real market ('SG'); a non-ASCII value stays as sent and matches no market.
    m = str(market or "").strip()
    m = m.upper() if m.isascii() else m
    return m or "US"


def _seed_market_refusal(market: Optional[str]) -> Optional[str]:
    """Why a seed may not be filed under `market`, or None when it may.

    The seed writers (create, storefront backfill, CSV import, edit) file a seed under the market the
    request DECLARES, and only one the market registry lets us ingest (ADR-026 decision 2: an `off`
    market is unknown to ingestion; an unlisted one raises). A missing market is refused, never read as
    US, and a market is never inferred from a currency (ADR-026 decision 1): the storefront backfill
    used to file EUR-priced seeds under a market no registry lists."""
    code = market_registry.normalize_market(market)
    if not code:
        return "MARKET_REQUIRED"
    entry = market_registry.market_or_none(code)
    if entry is None:
        return f"UNKNOWN_MARKET:{market_registry.market_echo(code)}"
    if not entry["ingest"]:
        return f"MARKET_NOT_INGESTED:{code}"
    return None


def _declared_seed_market(market: Optional[str]) -> str:
    """The declared seed market, normalized; a 400 for any market `_seed_market_refusal` refuses."""
    refusal = _seed_market_refusal(market)
    if refusal is not None:
        raise HTTPException(status_code=400, detail=refusal)
    return market_registry.normalize_market(market)


def _normalize_tool(tool: Optional[str]) -> str:
    t = str(tool or "").strip()
    return t or "*"


# Market → expected purchase currency. CSV imports historically wrote
# whatever currency the source spreadsheet contained, even when it
# contradicted the market (e.g., 469 KraveBeauty seeds with currency=EUR
# under market=US). The mismatch surfaced as "$0 / EUR price for US
# users" in chat. This map is the source of truth for the consistency
# check; rows whose currency disagrees with the market's expected
# currency are dropped at import (or have currency normalized).
MARKET_EXPECTED_CURRENCY: Dict[str, str] = {
    "US": "USD",
    "CA": "CAD",
    "GB": "GBP",
    "UK": "GBP",
    "EU": "EUR",
    "DE": "EUR",
    "FR": "EUR",
    "ES": "EUR",
    "IT": "EUR",
    "JP": "JPY",
    "KR": "KRW",
    "CN": "CNY",
    "SG": "SGD",
    "AU": "AUD",
    "NZ": "NZD",
    "MX": "MXN",
    "BR": "BRL",
    "IN": "INR",
    "TH": "THB",
}


# Domain TLDs that strongly imply a non-US storefront. If a CSV row
# has market=US but the product_url's host ends in one of these,
# the row is almost certainly mislabelled — silently importing it
# yields wrong-language PDPs in US recall (12 .kr-domain seeds were
# the trigger for adding this check).
_NON_US_TLD_PATTERNS: Tuple[str, ...] = (
    ".kr", ".co.kr",
    ".jp", ".co.jp",
    ".de", ".fr", ".es", ".it", ".eu",
    ".cn", ".com.cn",
    ".tw", ".com.tw",
    ".hk", ".com.hk",
)


def validate_market_currency(market: Optional[str], currency: Optional[str]) -> Optional[str]:
    """Return None if the (market, currency) pair is consistent or the
    row should be allowed; return a short error tag if the currency
    contradicts the market.

    Permissive cases (return None):
      - currency is null/empty (will be filled from market default downstream)
      - market not in MARKET_EXPECTED_CURRENCY (unknown market — don't block)
      - currency matches the expected currency for the market
    """
    cur_norm = str(currency or "").strip().upper()
    if not cur_norm:
        return None
    market_norm = _normalize_market(market)
    expected = MARKET_EXPECTED_CURRENCY.get(market_norm)
    if not expected:
        return None
    if cur_norm == expected:
        return None
    return f"market_currency_mismatch_market_{market_norm}_currency_{cur_norm}"


def validate_market_domain(market: Optional[str], product_url: Optional[str]) -> Optional[str]:
    """Return None if the URL host is consistent with the market; return
    a short error tag if a strongly non-US TLD appears under market=US
    (or symmetric mismatches in the future). Conservative — only
    blocks the obvious .kr/.jp/.de/etc. cases that have been observed
    causing wrong-language PDPs in recall."""
    if not product_url:
        return None
    market_norm = _normalize_market(market)
    if market_norm != "US":
        # v1: only validate US-market mismatches. Non-US markets often
        # legitimately import from .com domains (Sephora.fr → market=FR
        # buying from sephora.com), so the check would over-reject.
        return None
    try:
        from urllib.parse import urlparse
        host = (urlparse(str(product_url).strip()).hostname or "").lower()
    except Exception:
        return None
    if not host:
        return None
    for tld in _NON_US_TLD_PATTERNS:
        if host.endswith(tld):
            return f"market_domain_mismatch_market_US_host_{host}"
    return None


def _require_http_url(url: str) -> str:
    u = str(url or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        raise HTTPException(status_code=400, detail="INVALID_URL")
    return u


def _normalize_external_seed_domain(raw_domain: Any) -> str:
    candidate = str(raw_domain or "").strip().lower()
    if not candidate:
        return ""
    if "://" in candidate:
        candidate = (urlparse(candidate).hostname or "").strip().lower()
    else:
        candidate = candidate.split("/", 1)[0].strip().lower()
    candidate = candidate.strip(".")
    if candidate.startswith("www."):
        candidate = candidate[4:]
    return candidate


def _build_external_seed_domain_where_clause(
    *,
    raw_domain: Any,
    include_subdomains: bool = True,
    param_prefix: str = "domain_filter",
) -> tuple[str, Dict[str, Any], str]:
    normalized = _normalize_external_seed_domain(raw_domain)
    if not normalized:
        raise HTTPException(status_code=400, detail="INVALID_DOMAIN")

    values: Dict[str, Any] = {
        f"{param_prefix}_exact": normalized,
        f"{param_prefix}_www": f"www.{normalized}",
        f"{param_prefix}_url_like": f"%{normalized}%",
    }
    clauses = [
        f"LOWER(COALESCE(domain, '')) = :{param_prefix}_exact",
        f"LOWER(COALESCE(domain, '')) = :{param_prefix}_www",
        f"LOWER(COALESCE(destination_url, '')) LIKE :{param_prefix}_url_like",
        f"LOWER(COALESCE(canonical_url, '')) LIKE :{param_prefix}_url_like",
    ]
    if include_subdomains:
        values[f"{param_prefix}_subdomain"] = f"%.{normalized}"
        clauses.append(f"LOWER(COALESCE(domain, '')) LIKE :{param_prefix}_subdomain")
    return "(" + " OR ".join(clauses) + ")", values, normalized


def _request_base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _seed_id() -> str:
    return f"eps_{uuid.uuid4().hex[:24]}"


async def _redirect_url_or_market_refusal(
    *,
    request: Request,
    market: str,
    tool: str,
    destination_url: str,
    utm_template: Optional[str],
    ctx: Dict[str, Any],
) -> Tuple[Optional[str], Optional[str]]:
    """The redirect URL for a STORED row, or (None, reason) when its market is one the allowlist cannot key.

    The read lanes (one seed, a product's external links and offers) and refresh mint for rows already stored, some
    under '*' or a legacy partition the registry does not list (services.outbound_links_service.
    allowlist_market_refusal). Such a row gets no link and a named reason; the rest of the answer is unaffected, and
    refresh never answers 400 after its write. A domain the market's allowlist does not list is refused as before."""
    refusal = allowlist_market_refusal(market)
    if refusal is not None:
        return None, refusal
    return await _make_redirect_url(
        request=request, market=market, tool=tool, destination_url=destination_url, utm_template=utm_template, ctx=ctx,
    ), None


def _redirect_refused_fields(reason: Optional[str]) -> Dict[str, Any]:
    return {"redirect_refused_reason": reason} if reason else {}


async def _make_redirect_url(
    *,
    request: Request,
    market: str,
    tool: str,
    destination_url: str,
    utm_template: Optional[str],
    ctx: Dict[str, Any],
) -> str:
    dest_with_utm = apply_utm(destination_url, utm_template or DEFAULT_UTM_TEMPLATE, {"market": market, "tool": tool})
    if not await _is_domain_allowed(market=market, destination_url=dest_with_utm):
        raise HTTPException(status_code=400, detail="DOMAIN_NOT_ALLOWED")
    token = make_redirect_token(
        {
            "market": market,
            "tool": tool,
            # `market` arrives here RAW (the seed row's / the request's own value), and is
            # exactly what gets stamped — so its own emptiness is the provenance question.
            # See the MARKET PROVENANCE note in `services/outbound_links_service`.
            **({TOKEN_MARKET_OBSERVED_KEY: True} if request_market_observed(market) else {}),
            "dest": dest_with_utm,
            "ctx": ctx,
        }
    )
    return f"{_request_base_url(request)}/r?token={token}"


#: The status a NEW seed made through `POST /external-seeds` starts in (FIX_PLAN D-11). Every serving read
#: keys on `status = 'active'`, so a draft is stored, listable (`GET /external-seeds?status=draft`) and
#: editable, and is served only once someone publishes it: `PATCH /external-seeds/{id}` with
#: `{"status": "active"}`. A create that lands on an existing seed for the same destination updates that
#: row and leaves its status alone, so a live seed stays live.
NEW_EMPLOYEE_SEED_STATUS = "draft"

#: The statuses `PATCH /external-seeds/{id}` may set. `active` is served; the rest are not. A save that sends
#: back the row's own stored status is always accepted, so a row in a status outside this set stays editable.
SEED_STATUSES_SETTABLE = frozenset({"active", NEW_EMPLOYEE_SEED_STATUS, "disabled", "inactive", "paused"})

#: The statuses the product page's External links panel lists: the served links and the drafts awaiting publish.
_LISTED_LINK_STATUSES_SQL = f"('active', '{NEW_EMPLOYEE_SEED_STATUS}')"


def _seed_status_of(row: Optional[Dict[str, Any]]) -> str:
    """A row's status as every serving read compares it: trimmed, lower-cased; a blank one reads `active`."""
    return str((row or {}).get("status") or "").strip().lower() or "active"


def _settable_seed_status(requested: Any, *, current: str) -> str:
    """The status a PATCH may write, or a 400. An empty string is refused, never read as `active`."""
    value = str(requested if requested is not None else "").strip().lower()
    if not value:
        raise HTTPException(status_code=400, detail="SEED_STATUS_REQUIRED")
    if value == current or value in SEED_STATUSES_SETTABLE:
        return value
    raise HTTPException(status_code=400, detail=f"INVALID_SEED_STATUS:{value}")


def _is_active_seed_unique_violation(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}"
    return "idx_external_product_seeds_active_unique" in text or (
        "UniqueViolation" in text and "external_product_seeds" in text
    )


#: Who may PUBLISH a seed or APPROVE a draft (owner rule, 2026-11-08): the staff roles. `outsourced` staff may create
#: and edit drafts, and reject one, but never put a seed in front of buyers.
SEED_PUBLISH_ROLES = frozenset(EMPLOYEE_STAFF_ROLES)

#: The identity keys of an authenticated employee, most stable first. A creator stamp and a self-approval check both
#: read these, never a display name.
_ACTOR_ID_KEYS = ("employee_id", "employeeId", "sub", "user_id", "id")


def _normalize_actor_part(value: Any) -> str:
    return str(value or "").strip().lower()


def _seed_creator_stamp(current_user: Optional[Dict[str, Any]]) -> Optional[str]:
    """What a staff create door writes to `created_by_employee_id`: `<id>|<email>`, normalized.

    Both parts, so a later token that carries only one of them (no employee_id, or a changed id claim) still
    matches. `|` never occurs in an id or an email. None only for an actor with no identity at all, which
    get_current_user never returns (it requires `sub` and `email`).
    """
    user = current_user or {}
    primary = next((_normalize_actor_part(user.get(k)) for k in _ACTOR_ID_KEYS if _normalize_actor_part(user.get(k))), "")
    email = _normalize_actor_part(user.get("email"))
    parts = [part for part in dict.fromkeys((primary, email)) if part]
    return "|".join(parts) or None


def _actor_identities(current_user: Optional[Dict[str, Any]]) -> set:
    user = current_user or {}
    return {_normalize_actor_part(user.get(k)) for k in (*_ACTOR_ID_KEYS, "email")} - {""}


def _creator_identities(created_by: Any) -> set:
    """The identities a stored creator names. Reads a stamp (`<id>|<email>`) and the single id or email older rows
    hold alike."""
    return {_normalize_actor_part(part) for part in str(created_by or "").split("|")} - {""}


def _seed_publish_refusal(*, created_by: Any, actor: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Why this actor may not publish this seed, or None. The role first, then the creator: NOBODY publishes or
    approves a seed they created, admins included. A seed with no recorded creator is not refused (see
    `_authorize_seed_publish`)."""
    role = _normalize_actor_part((actor or {}).get("role"))
    if role not in SEED_PUBLISH_ROLES:
        return {"error": "SEED_PUBLISH_ROLE_FORBIDDEN", "role": role or None}
    if _creator_identities(created_by) & _actor_identities(actor):
        return {"error": "SEED_SELF_APPROVAL_FORBIDDEN"}
    return None


def _authorize_seed_publish(*, seed_id: str, created_by: Any, actor: Optional[Dict[str, Any]]) -> None:
    """403 unless this actor may publish this seed. Called by `_publish_seed` itself, so no door can skip it."""
    refusal = _seed_publish_refusal(created_by=created_by, actor=actor)
    if refusal is not None:
        raise HTTPException(status_code=403, detail={**refusal, "seed_id": seed_id})
    if not _creator_identities(created_by):
        # A legacy seed, from before every create door stamped its creator: allowed, and said so.
        logger.warning({
            "event": "external_seed_publish_unstamped_creator",
            "seed_id": seed_id,
            "actor": next((_normalize_actor_part((actor or {}).get(k)) for k in _ACTOR_ID_KEYS
                           if _normalize_actor_part((actor or {}).get(k))), None),
            "actor_role": _normalize_actor_part((actor or {}).get("role")) or None,
        })


def _seed_publish_permission(row: Optional[Dict[str, Any]], current_user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What the portal shows on a seed: may this viewer publish or approve it, and if not, why."""
    created_by = (row or {}).get("created_by_employee_id")
    refusal = _seed_publish_refusal(created_by=created_by, actor=current_user)
    return {
        "may_publish": refusal is None,
        "reason": refusal["error"] if refusal else None,
        "created_by_viewer": bool(_creator_identities(created_by) & _actor_identities(current_user)),
    }


#: The seed_data key on a REVISION draft: the live seed it replaces (review P2-2). A content edit to a LIVE seed never
#: changes the live seed; it is saved as a new draft carrying this key, which goes through approval like any draft,
#: and publishing it supersedes the live seed it names (`_publish_seed`).
SEED_REVISION_OF_KEY = "revision_of"
#: Set on a revision whose edit changed the price: approving it vouches for that price as an employee edit, as an
#: in-place price edit of a live seed used to (the attached lane then reprices the canonical's listing rows).
SEED_REVISION_PRICE_EDITED_KEY = "revision_price_edited"

#: The one way an UPDATE writes `created_by_employee_id`: appending a content editor (`_merge_seed_authors`). The
#: column is the seed's AUTHORS: its creator first, then everyone who changed its content (review P2-1), and nobody
#: among them may publish or approve it.
_AUTHORS_SET_CLAUSE = "created_by_employee_id = :created_by_employee_id"


def _merge_seed_authors(stored: Any, stamp: Optional[str]) -> Optional[str]:
    """`stored` with `stamp`'s parts appended where they are new: the creator stays first, nothing is dropped."""
    parts = [part.strip() for part in str(stored or "").split("|") if part.strip()]
    seen = {_normalize_actor_part(part) for part in parts}
    for part in str(stamp or "").split("|"):
        if part.strip() and _normalize_actor_part(part) not in seen:
            parts.append(part.strip())
            seen.add(_normalize_actor_part(part))
    return "|".join(parts) or None


def _norm_text(value: Any) -> str:
    return str(value or "").strip()


def _seed_content_fingerprint(row: Dict[str, Any], seed_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What a seed shows a buyer, as the employee editor reads it (`GET /external-seeds/{id}`).

    A save is a CONTENT EDIT only when this changes, so an editor that sends every field back unchanged (the portal
    does) edits nothing, and a reviewer who only flips the status stays a reviewer. Notes and the status are not
    content. Effective values (row column or seed_data, as the reads pick them), so a value moving from one to the
    other is not an edit.
    """
    sd = seed_data or {}
    product = sd.get("product") if isinstance(sd.get("product"), dict) else {}
    price = _seed_primary_price(row, sd)
    return {
        "market": _norm_text(row.get("market")).upper(),
        "tool": _norm_text(row.get("tool")),
        "destination_url": _norm_text(row.get("destination_url")),
        "canonical_url": _norm_text(row.get("canonical_url")),
        "attached_product_key": _norm_text(row.get("attached_product_key")),
        "attached_variant_id": _norm_text(row.get("attached_variant_id")) or "∅",
        "title": _norm_text(sd.get("title") or row.get("title")),
        "description": _norm_text(sd.get("description")),
        "image_url": _norm_text(sd.get("image_url") or row.get("image_url")),
        "image_urls": [_norm_text(u) for u in (sd.get("image_urls") or []) if _norm_text(u)],
        "price_amount": _as_price(row.get("price_amount")),
        "price_currency": _norm_text(row.get("price_currency")).upper(),
        "primary_price": (_as_price(price.get("amount")), _norm_text(price.get("currency")).upper()),
        "availability": _norm_text(sd.get("availability") or row.get("availability")),
        "variants": json.dumps(_seed_variants(sd), sort_keys=True, default=str),
        "product_id": _norm_text(sd.get("product_id") or product.get("product_id")),
        "brand": _norm_text(sd.get("brand") or product.get("brand")),
        "category": _norm_text(sd.get("category") or product.get("category")),
        "utm_template": _norm_text(row.get("utm_template") or sd.get("utm_template")),
        "partner_type": _norm_text(row.get("partner_type") or sd.get("partner_type")),
        "disclosure_text": _norm_text(row.get("disclosure_text") or sd.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT),
        "merchant_display_name": _norm_text(_seed_merchant_display_name(sd, row.get("domain"))),
    }


_SEED_PRICE_FINGERPRINT_KEYS = ("price_amount", "price_currency", "primary_price")


def _seed_review_version(row: Dict[str, Any]) -> str:
    # Use the columns carried by a revision and the raw reviewed payload.
    columns = (*_SEED_REVISION_COLUMNS, "id", "status", "created_by_employee_id", "updated_at")
    snapshot = {key: row.get(key) for key in columns}
    snapshot["seed_data"] = _ensure_json_obj(row.get("seed_data"))
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()


def _require_seed_review_version(row: Dict[str, Any], expected_version: Optional[str]) -> None:
    if expected_version is not None and _seed_review_version(row) != expected_version:
        raise HTTPException(status_code=409, detail={"error": "SEED_VERSION_CHANGED", "seed_id": row.get("id")})


async def _lock_seed_snapshot(seed_id: str, expected_version: str) -> Dict[str, Any]:
    row = await database.fetch_one(
        "SELECT * FROM external_product_seeds WHERE id = :id"
        + (" FOR UPDATE" if _seed_publish_locks_enabled() else ""),
        {"id": seed_id},
    )
    if not row:
        raise HTTPException(status_code=409, detail={"error": "SEED_VERSION_CHANGED", "seed_id": seed_id})
    snapshot = dict(row)
    _require_seed_review_version(snapshot, expected_version)
    return snapshot


async def _write_seed_against_snapshot(
    row: Dict[str, Any], update_sql: str, update_values: Dict[str, Any],
    *, publish_urls: Optional[Iterable[Optional[str]]] = None,
    after_update: Optional[Callable[[], Awaitable[None]]] = None,
) -> None:
    # An editor that read a draft before it was published must reload before writing.
    async with database.transaction():
        if publish_urls is not None:
            await _lock_seed_publish_destination(market=row.get("market"), tool=row.get("tool"), urls=publish_urls)
        await _lock_seed_snapshot(str(row["id"]), _seed_review_version(row))
        await _execute_seed_data_stmt(update_sql, update_values)
        if after_update is not None:
            await after_update()


def _seed_price_changed(
    before_row: Dict[str, Any], before_seed_data: Optional[Dict[str, Any]],
    after_row: Dict[str, Any], after_seed_data: Optional[Dict[str, Any]],
) -> bool:
    before = _seed_content_fingerprint(before_row, before_seed_data)
    after = _seed_content_fingerprint(after_row, after_seed_data)
    return any(before[k] != after[k] for k in _SEED_PRICE_FINGERPRINT_KEYS)


def _published_price_source(seed_data: Optional[Dict[str, Any]]) -> Optional[str]:
    """The price vouching a PUBLISH projects with: an employee edit only for a revision whose edit moved the price."""
    return "employee_edit" if (seed_data or {}).get(SEED_REVISION_PRICE_EDITED_KEY) else None


def _seed_content_changed(
    before_row: Dict[str, Any], before_seed_data: Optional[Dict[str, Any]],
    after_row: Dict[str, Any], after_seed_data: Optional[Dict[str, Any]],
) -> bool:
    return _seed_content_fingerprint(before_row, before_seed_data) != _seed_content_fingerprint(after_row, after_seed_data)


#: What a revision copies from the live seed it revises, before the edit's own values.
_SEED_REVISION_COLUMNS = (
    "external_product_id", "market", "tool", "utm_template", "partner_type", "disclosure_text",
    "destination_url", "canonical_url", "domain", "title", "image_url", "price_amount", "price_currency",
    "availability", "notes", "attached_product_key", "attached_variant_id", "seller_ref", "seed_kind",
)


async def _insert_seed_revision(
    *, live_row: Dict[str, Any], values: Dict[str, Any], seed_data: Dict[str, Any], created_by: Optional[str],
    price_edited: bool,
) -> str:
    """Save a content edit of a LIVE seed as a new DRAFT that revises it (review P2-2); the live seed is untouched.

    The draft is the edit's: its author is the editor (so they cannot approve it), it carries `revision_of`, and its
    approval supersedes the live seed in the same publish transaction. Returns the draft's id.
    """
    revision_id = _seed_id()
    revision_data = dict(seed_data)
    revision_data[SEED_REVISION_OF_KEY] = str(live_row.get("id"))
    if price_edited:
        revision_data[SEED_REVISION_PRICE_EDITED_KEY] = True
    else:
        revision_data.pop(SEED_REVISION_PRICE_EDITED_KEY, None)
    columns = {c: (values[c] if c in values else live_row.get(c)) for c in _SEED_REVISION_COLUMNS}
    # The seller-of-record (ADR-009 D3) is the live seed's: a revision is the same listing, not a new seller.
    await _execute_seed_data_stmt(
        """
        INSERT INTO external_product_seeds (
          id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
          destination_url, canonical_url, domain, title, image_url, price_amount, price_currency,
          availability, notes, attached_product_key, attached_variant_id, seller_ref, seed_kind,
          seed_data, status, created_by_employee_id, created_at, updated_at
        ) VALUES (
          :id, :external_product_id, :market, :tool, :utm_template, :partner_type, :disclosure_text,
          :destination_url, :canonical_url, :domain, :title, :image_url, :price_amount, :price_currency,
          :availability, :notes, :attached_product_key, :attached_variant_id, :seller_ref, :seed_kind,
          :seed_data, :status, :created_by_employee_id, NOW(), NOW()
        )
        """,
        {
            **columns,
            "id": revision_id,
            "seed_data": _seed_data_payload(revision_data),
            "status": NEW_EMPLOYEE_SEED_STATUS,
            "created_by_employee_id": created_by,
        },
    )
    return revision_id


def _seed_publish_locks_enabled() -> bool:
    """The publish lock is a Postgres advisory lock; SQLite (tests, local dev) serializes its writers anyway."""
    return bool(_db_core.IS_POSTGRES)


def _seed_publish_lock_keys(*, market: Any, tool: Any, urls: Iterable[Optional[str]]) -> List[str]:
    """One key per URL the publish supersedes on, in a fixed order so two publishes never deadlock.

    The supersede matches `destination_url IN (:match_url, :dest)` within a (market, tool), so two publishes
    whose URL sets share one URL can each take the other's row down: they share that URL's key and run one
    after the other. A hash collision between unrelated keys only makes two publishes wait for each other.
    """
    return sorted({f"external_seed_publish|{market or ''}|{tool or ''}|{url}" for url in urls if url})


async def _lock_seed_publish_destination(*, market: Any, tool: Any, urls: Iterable[Optional[str]]) -> None:
    """Take the destination's publish lock for the rest of the CURRENT transaction (review BD-1)."""
    if not _seed_publish_locks_enabled():
        return
    for key in _seed_publish_lock_keys(market=market, tool=tool, urls=urls):
        await database.execute("SELECT pg_advisory_xact_lock(hashtext(:lock_key))", {"lock_key": key})


async def _require_live_revision_base(*, seed_id: str, revision_of: str) -> None:
    """409 `REVISION_BASE_NOT_LIVE` unless the seed this revision replaces is live NOW (review P2-B).

    A revision is an edit of what was live when it was made. If that seed has since been taken down, or replaced by
    a newer revision, publishing the old revision would undo the takedown (or silently drop the newer content), so
    it is refused; the reviewer republishes the base, or edits again from what is live. Runs inside the publish
    transaction, after the lock (two approvals of revisions of one seed run one after the other: the second finds
    its base superseded). On Postgres the base row is also locked until the commit, so a takedown racing this
    approval through ANY door either lands first (and this is the 409) or waits and lands after the publish; it never
    slips between this check and the supersede.
    """
    base = await database.fetch_one(
        "SELECT id, status FROM external_product_seeds WHERE id = :revision_of"
        + (" FOR UPDATE" if _seed_publish_locks_enabled() else ""),
        {"revision_of": revision_of},
    )
    base_status = str(dict(base).get("status") or "").strip().lower() if base else None
    if base_status != "active":
        raise HTTPException(
            status_code=409,
            detail={"error": "REVISION_BASE_NOT_LIVE", "seed_id": seed_id, "revision_of": revision_of,
                    "base_status": base_status},
        )


async def _publish_seed(
    *,
    seed_id: str,
    market: Any,
    tool: Any,
    external_product_id: Any,
    destination_url: Optional[str],
    canonical_url: Optional[str],
    update_sql: str,
    update_values: Dict[str, Any],
    actor: Optional[Dict[str, Any]],
    created_by: Any,
    expected_version: str,
    revision_of: Optional[str] = None,
    after_update: Optional[Callable[[], Awaitable[None]]] = None,
) -> None:
    """THE PUBLISH STEP: a seed that was not served becomes served. Every door that turns a seed `active` runs
    this one function: `PATCH /external-seeds/{id}` with `status=active`, an audit-queue APPROVE of a draft, and a
    CSV upsert whose `status` column says `active` for an existing seed that is not live.

    It does what a create of a live seed does, in ONE transaction, under the destination's lock:
      1. the per-destination advisory lock, so two publishes for one destination run one after the other (two
         drafts with DIFFERENT ids for one URL would otherwise both go live: under READ COMMITTED each supersede
         misses the other's uncommitted row, and the active-unique index keys on the id, not the destination);
      2. the conflict check: a live seed that holds this (market, tool, external_product_id) for ANOTHER
         destination is a clear 409 naming it;
      3. the supersede: the other live seeds of THIS destination are disabled;
      4. the row's own UPDATE (`update_sql`, which must write `status = 'active'`).
    A 409 or any failure rolls all of it back. An active-unique collision is a 409, never an unhandled 500.
    Before any of it, `_authorize_seed_publish`: only a staff role publishes, and never one of the seed's authors
    (its creator or a content editor; 403). A REVISION draft (`revision_of`) also supersedes the live seed it revises,
    by id, wherever that seed points, and that seed is not a conflict for it.
    The target is locked after the destination lock. The authorization and update both use that verified version.
    A revision publishes only while the seed it revises is still live (`_require_live_revision_base`; 409).
    The caller projects the published seed afterwards (`_project_published_seed`); a projection is a mirror,
    best-effort and post-commit.
    """
    _authorize_seed_publish(seed_id=seed_id, created_by=created_by, actor=actor)
    match_url = canonical_url or destination_url
    revised = str(revision_of or "").strip()
    try:
        async with database.transaction():
            await _lock_seed_publish_destination(
                market=market, tool=tool,
                urls=(match_url, destination_url, *((f"revision_of:{revised}",) if revised else ())),
            )
            await _lock_seed_snapshot(seed_id, expected_version)
            if revised:
                await _require_live_revision_base(seed_id=seed_id, revision_of=revised)
            holder = await database.fetch_one(
                """
                SELECT id
                FROM external_product_seeds
                WHERE status = 'active'
                  AND id <> :id
                  AND market = :market
                  AND tool = :tool
                  AND external_product_id = :external_product_id
                  AND destination_url NOT IN (:match_url, :dest)
                  -- The live seed a revision replaces is superseded below, not a conflict.
                  AND id <> :revision_of
                LIMIT 1
                """,
                {
                    "id": seed_id,
                    "market": market,
                    "tool": tool,
                    "external_product_id": external_product_id,
                    "match_url": match_url,
                    "dest": destination_url,
                    "revision_of": revised,
                },
            )
            if holder:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "SEED_ACTIVE_CONFLICT", "conflicting_seed_id": dict(holder).get("id")},
                )
            await database.execute(
                """
                UPDATE external_product_seeds
                SET status = 'disabled',
                    notes = COALESCE(notes, '') || :note,
                    updated_at = NOW()
                WHERE id <> :id
                  AND status = 'active'
                  AND (
                    (market = :market
                     AND tool = :tool
                     -- As create: only seeds for THIS destination, never one matched through a canonical.
                     AND destination_url IN (:match_url, :dest))
                    -- A revision replaces the live seed it revises (only one holding its product id).
                    OR (id = :revision_of AND external_product_id = :external_product_id)
                  )
                """,
                {
                    "id": seed_id,
                    "market": market,
                    "tool": tool,
                    "match_url": match_url,
                    "dest": destination_url,
                    "revision_of": revised,
                    "external_product_id": external_product_id,
                    "note": f" superseded_by:{seed_id}",
                },
            )
            await _execute_seed_data_stmt(update_sql, update_values)
            if after_update is not None:
                await after_update()
    except HTTPException:
        raise
    except Exception as exc:
        if _is_active_seed_unique_violation(exc):
            raise HTTPException(status_code=409, detail={"error": "SEED_ACTIVE_CONFLICT"}) from exc
        raise


async def _project_published_seed(seed_id: str, *, price_source: Optional[str]) -> Dict[str, Any]:
    """Project a seed that is (now) served onto the surfaces a buyer reads; best-effort and post-write.

    The projection is a mirror: failing to mirror must never fail the authorized write that came before it.
    """
    try:
        return await _project_refreshed_seed_to_serving_surfaces(seed_id, price_source=price_source)
    except Exception:  # noqa: BLE001
        logger.warning(
            "employee seed publish/edit: serving-surface projection failed for seed_id=%r",
            seed_id, exc_info=True,
        )
        return {}


class CreateExternalSeedRequest(BaseModel):
    destination_url: str = Field(..., min_length=1)
    market: Optional[str] = None
    tool: Optional[str] = None
    notes: Optional[str] = None
    attach_product_key: Optional[str] = None
    attach_variant_id: Optional[str] = None
    utm_template: Optional[str] = None
    partner_type: Optional[str] = None
    disclosure_text: Optional[str] = None
    # Optional manual overrides / richer product seed fields (for employee curation).
    merchant_display_name: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    image_urls: Optional[List[str]] = None
    product_id: Optional[str] = None
    brand: Optional[str] = None
    category: Optional[str] = None
    price_amount: Optional[float] = None
    price_currency: Optional[str] = None
    availability: Optional[str] = None
    variants: Optional[List[Dict[str, Any]]] = None


class UpdateExternalSeedRequest(BaseModel):
    status: Optional[str] = None
    review_version: Optional[str] = Field(default=None, min_length=64, max_length=64)
    notes: Optional[str] = None
    market: Optional[str] = None
    tool: Optional[str] = None
    destination_url: Optional[str] = None
    canonical_url: Optional[str] = None
    merchant_display_name: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    image_urls: Optional[List[str]] = None
    # Who `image_urls` comes from: an employee (the default) or a page read (the ops refresh
    # script). A page read never replaces a gallery another writer stamped.
    image_urls_source: Optional[Literal["employee", "page_read"]] = None
    product_id: Optional[str] = None
    brand: Optional[str] = None
    category: Optional[str] = None
    price_amount: Optional[float] = None
    price_currency: Optional[str] = None
    availability: Optional[str] = None
    variants: Optional[List[Dict[str, Any]]] = None
    utm_template: Optional[str] = None
    partner_type: Optional[str] = None
    disclosure_text: Optional[str] = None


class HardDeleteExternalSeedsByDomainRequest(BaseModel):
    domain: str = Field(..., min_length=3)
    include_subdomains: bool = True
    dry_run: bool = False
    sample_limit: int = Field(default=20, ge=1, le=200)


class PreviewExternalSeedRequest(BaseModel):
    destination_url: str = Field(..., min_length=1)
    market: Optional[str] = None
    force_refresh: bool = False


class BackfillStorefrontExternalSeedsRequest(BaseModel):
    merchant_id: str = Field(..., min_length=1)
    market: Optional[str] = None
    limit: int = Field(default=50, ge=1, le=200)
    dry_run: bool = False


class ExternalSeedsCsvImportResponse(BaseModel):
    created: int
    # Of `created`, how many are drafts (not served until published; FIX_PLAN D-11).
    createdAsDraft: int = 0
    updated: int = 0
    errors: List[str] = Field(default_factory=list)
    # Rows that imported but with a value changed on the way in (a canonical_url that was not the
    # row's destination; see `_canonical_for_destination`). Not errors: the row was written.
    warnings: List[str] = Field(default_factory=list)
    seedIds: List[str] = Field(default_factory=list)
    taskId: Optional[str] = None


class UpdatePciKbScopeReviewRequest(BaseModel):
    decision: str = Field(..., min_length=1)
    notes: Optional[str] = None


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return float(s)
    except Exception:
        return None


_CSV_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def _normalize_csv_key(raw: Any) -> str:
    """
    Normalize CSV header keys so we can accept multiple upload formats.
    Examples:
      - "Product URL" -> "product_url"
      - "priceAmount" -> "priceamount"
    """
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    s = _CSV_KEY_NORMALIZE_RE.sub("_", s)
    return s.strip("_")


def _normalize_seed_url_for_id(url: str) -> str:
    """
    Make external_product_id stable across common tracking params.
    Mirrors `services.external_offers_service._normalize_url` semantics (subset).
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="INVALID_URL")
    qs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    qs = [(k, v) for k, v in qs if k.lower() not in {"fbclid", "gclid", "yclid", "msclkid"}]
    query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(fragment="", query=query))


def _normalize_seed_availability(raw: Any) -> Optional[str]:
    """Canonicalise a seed availability string, keeping this call site's passthrough contract.

    The vocabulary itself now lives in utils.availability_vocabulary so every reader shares
    one mapping — see that module for why four divergent copies was a defect. The PASSTHROUGH
    for unrecognised values is preserved deliberately: the caller above treats a passthrough
    value as "unknown" (leaves `available` as None), and collapsing those to None here would
    instead make them read as AVAILABLE.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    canonical = normalize_availability(s)
    if canonical is not None:
        return canonical
    return s.lower().replace(" ", "_")


def _extract_storefront_handle(product_data: Dict[str, Any]) -> Optional[str]:
    raw = _ensure_dict(product_data.get("raw"))
    platform_metadata = _ensure_dict(product_data.get("platform_metadata"))
    for candidate in (
        product_data.get("handle"),
        raw.get("handle"),
        platform_metadata.get("handle"),
    ):
        value = str(candidate or "").strip().strip("/")
        if value:
            return value
    return None


def _extract_storefront_description(product_data: Dict[str, Any]) -> Optional[str]:
    raw = _ensure_dict(product_data.get("raw"))
    for candidate in (
        product_data.get("description"),
        product_data.get("description_raw"),
        product_data.get("body_html"),
        raw.get("body_html"),
        raw.get("bodyHtml"),
        raw.get("description"),
    ):
        value = str(candidate or "").strip()
        if value:
            return value
    return None


def _extract_storefront_image_urls(product_data: Dict[str, Any]) -> List[str]:
    raw = _ensure_dict(product_data.get("raw"))
    candidates: List[str] = []
    image_url = product_data.get("image_url")
    if isinstance(image_url, str) and image_url.strip():
        candidates.append(image_url.strip())
    images = product_data.get("images")
    if isinstance(images, list):
        candidates.extend(str(item).strip() for item in images if isinstance(item, str) and str(item).strip())
    raw_image = _ensure_dict(raw.get("image"))
    raw_image_src = str(raw_image.get("src") or "").strip()
    if raw_image_src:
        candidates.append(raw_image_src)
    raw_images = raw.get("images")
    if isinstance(raw_images, list):
        for item in raw_images:
            if not isinstance(item, dict):
                continue
            src = str(item.get("src") or item.get("url") or "").strip()
            if src:
                candidates.append(src)
    return _dedupe_seed_image_urls(candidates, limit=20)


def _availability_from_product_summary(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return "in_stock" if value else "out_of_stock"
    return _normalize_seed_availability(value)


def _build_storefront_seed_variants(
    *,
    product_data: Dict[str, Any],
    product_summary: Dict[str, Any],
    fallback_image_url: Optional[str],
) -> List[Dict[str, Any]]:
    variants: List[Dict[str, Any]] = []
    try:
        sp = StandardProduct.model_validate(product_data)
        for variant in sp.variants or []:
            inventory_quantity = int(variant.inventory_quantity or 0)
            availability = "in_stock" if inventory_quantity > 0 else "out_of_stock"
            variants.append(
                {
                    "variant_id": str(variant.variant_id or variant.id),
                    "id": str(variant.id),
                    "sku": str(variant.sku or "").strip() or None,
                    "title": str(variant.title or "").strip() or "Default",
                    "price_amount": float(variant.price) if variant.price is not None else None,
                    "currency": str(sp.currency or "").strip() or None,
                    "availability": availability,
                    "inventory_quantity": inventory_quantity,
                    "image_url": str(variant.image_url or fallback_image_url or "").strip() or None,
                }
            )
    except Exception:
        variants = []

    if variants:
        return variants

    fallback_price = product_summary.get("price")
    if fallback_price is None:
        return []

    availability = _availability_from_product_summary(product_summary.get("availability")) or "in_stock"
    variant_id = (
        str(product_data.get("variant_id") or "").strip()
        or str(product_data.get("product_id") or product_data.get("id") or "").strip()
        or "default"
    )
    return [
        {
            "variant_id": variant_id,
            "id": variant_id,
            "sku": str(product_data.get("sku") or "").strip() or None,
            "title": "Default",
            "price_amount": fallback_price,
            "currency": product_summary.get("currency"),
            "availability": availability,
            "inventory_quantity": int(product_data.get("inventory_quantity") or 0),
            "image_url": str(fallback_image_url or "").strip() or None,
        }
    ]


async def _fetch_storefront_referral_seed_candidates(
    *,
    merchant_id: str,
    limit: int,
    market: str,
) -> Dict[str, Any]:
    """`market` is the caller's DECLARED market (`_declared_seed_market`), stamped on every candidate.
    It is never read off the candidates' currency (ADR-026 decision 1)."""
    market = _declared_seed_market(market)
    matched_domains = await get_merchant_referral_domains(merchant_id)
    primary_domain = matched_domains[0] if matched_domains else None
    if not primary_domain:
        return {
            "merchant_id": merchant_id,
            "matched_domains": matched_domains,
            "primary_domain": None,
            "market": market,
            "candidates": [],
        }

    row_limit = max(int(limit or 50) * 8, 200)
    latest_rows = await database.fetch_all(
        """
        SELECT merchant_id, platform, platform_product_id, product_data, cached_at, expires_at
        FROM (
          SELECT DISTINCT ON (platform, platform_product_id)
            merchant_id,
            platform,
            platform_product_id,
            product_data,
            cached_at,
            expires_at,
            id
          FROM products_cache
          WHERE merchant_id = :merchant_id
            AND platform = 'shopify'
          ORDER BY platform, platform_product_id, cached_at DESC NULLS LAST, id DESC NULLS LAST
        ) latest
        ORDER BY cached_at DESC NULLS LAST
        LIMIT :limit
        """,
        {"merchant_id": merchant_id, "limit": row_limit},
    )

    candidates: List[Dict[str, Any]] = []
    for row in latest_rows or []:
        row_dict = dict(row or {})
        product_data = _ensure_dict(row_dict.get("product_data"))
        handle = _extract_storefront_handle(product_data)
        if not handle:
            continue
        attached_product_key = f"{merchant_id}|shopify|{row_dict.get('platform_product_id')}"
        storefront_url = _normalize_seed_url_for_id(f"https://{primary_domain}/products/{handle}")
        product_summary = _extract_product_summary(product_data, str(row_dict.get("platform_product_id") or ""))
        image_urls = _extract_storefront_image_urls(product_data)
        image_url = image_urls[0] if image_urls else product_summary.get("image_url")
        variants = _build_storefront_seed_variants(
            product_data=product_data,
            product_summary=product_summary,
            fallback_image_url=image_url,
        )
        if not variants:
            continue
        title = str(product_summary.get("title") or "").strip()
        if not title:
            continue
        availability = (
            _availability_from_product_summary(product_summary.get("availability"))
            or variants[0].get("availability")
            or "in_stock"
        )
        candidates.append(
            {
                "merchant_id": merchant_id,
                "platform": "shopify",
                "platform_product_id": str(row_dict.get("platform_product_id") or "").strip(),
                "attached_product_key": attached_product_key,
                "storefront_url": storefront_url,
                "domain": primary_domain,
                "title": title,
                "description": _extract_storefront_description(product_data),
                "image_url": image_url,
                "image_urls": image_urls,
                "price_amount": product_summary.get("price"),
                "price_currency": str(product_summary.get("currency") or "").strip().upper() or None,
                "availability": availability,
                "variants": variants,
                "merchant_display_name": str(product_data.get("vendor") or "").strip() or None,
                "brand": str(product_data.get("vendor") or "").strip() or None,
                "category": str(product_data.get("product_type") or "").strip() or None,
                "product_id": str(product_summary.get("product_id") or row_dict.get("platform_product_id") or "").strip() or None,
            }
        )
        if len(candidates) >= int(limit or 50):
            break

    for candidate in candidates:
        candidate["market"] = market
        candidate["external_product_id"] = _stable_external_product_id(candidate["storefront_url"])

    return {
        "merchant_id": merchant_id,
        "matched_domains": matched_domains,
        "primary_domain": primary_domain,
        "market": market,
        "candidates": candidates,
    }


async def _derive_seed_seller_columns(
    *,
    attached_product_key: Optional[str],
    brand: Optional[str],
    destination: Optional[str],
    source_system: str,
) -> Tuple[Optional[str], Optional[str]]:
    """ADR-009 D3 (docs/adr/ADR-009-seller-of-record-identity.md; IDENTITY_
    REFERENCE §4): derive `(seller_ref, seed_kind)` for a NEW employee/ops-created
    seed. A storefront seed pointing at the merchant's own store resolves SELF
    (destination belongs to the anchor); a referral to another seller resolves
    CROSS. Unresolvable → `(None, None)` (honest pre-A9-4 NULL; never 'self')."""
    from services.seller_identity import (
        anchor_merchant_from_product_key,
        derive_seed_seller,
    )

    return await derive_seed_seller(
        anchor_merchant_id=anchor_merchant_from_product_key(attached_product_key),
        brand=brand,
        destination_domain=destination,
        source_system=source_system,
    )


async def _existing_storefront_referral_seed(candidate: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The seed a storefront backfill candidate would update, matched by product key or URL in ANY market
    partition: a live one first, else a draft an earlier backfill created (so a re-run edits that draft
    instead of adding another); None when the backfill would create one."""
    row = await database.fetch_one(
        """
        SELECT *
        FROM external_product_seeds
        WHERE status IN ('active', :draft_status)
          AND (
            attached_product_key = :attached_product_key
            OR external_product_id = :external_product_id
            OR canonical_url = :canonical_url
            OR destination_url = :canonical_url
          )
        ORDER BY (status = 'active') DESC, updated_at DESC NULLS LAST, created_at DESC NULLS LAST
        LIMIT 1
        """,
        {
            "draft_status": NEW_EMPLOYEE_SEED_STATUS,
            "attached_product_key": str(candidate.get("attached_product_key") or "").strip(),
            "external_product_id": str(candidate.get("external_product_id") or "").strip(),
            "canonical_url": str(candidate.get("storefront_url") or "").strip(),
        },
    )
    return dict(row) if row else None


async def _upsert_storefront_referral_seed_candidate(
    candidate: Dict[str, Any],
    *,
    employee_id: Optional[str],
    created_by: Optional[str] = None,
) -> Dict[str, Any]:
    attached_product_key = str(candidate.get("attached_product_key") or "").strip()
    storefront_url = str(candidate.get("storefront_url") or "").strip()
    external_product_id = str(candidate.get("external_product_id") or "").strip()
    market = _declared_seed_market(candidate.get("market"))
    tool = "*"

    existing_row = await _existing_storefront_referral_seed(candidate)

    seed_data = {
        "external_product_id": external_product_id,
        "merchant_display_name": candidate.get("merchant_display_name"),
        "product_id": candidate.get("product_id"),
        "brand": candidate.get("brand"),
        "category": candidate.get("category"),
        "title": candidate.get("title"),
        "description": candidate.get("description"),
        "image_url": candidate.get("image_url"),
        "image_urls": _dedupe_seed_image_urls(list(candidate.get("image_urls") or []), limit=20),
        "availability": candidate.get("availability"),
        "variants": list(candidate.get("variants") or []),
        "utm_template": DEFAULT_UTM_TEMPLATE,
        "partner_type": "merchant_storefront",
        "disclosure_text": DEFAULT_DISCLOSURE_TEXT,
        "source": "employee_storefront_seed_backfill",
        "product": {
            "product_id": candidate.get("product_id"),
            "brand": candidate.get("brand"),
            "category": candidate.get("category"),
            "platform": candidate.get("platform"),
            "platform_product_id": candidate.get("platform_product_id"),
        },
        "snapshot": {
            "canonical_url": storefront_url,
            "destination_url": storefront_url,
            "domain": candidate.get("domain"),
            "title": candidate.get("title"),
            "description": candidate.get("description"),
            "image_url": candidate.get("image_url"),
            "image_urls": _dedupe_seed_image_urls(list(candidate.get("image_urls") or []), limit=20),
            "price_amount": candidate.get("price_amount"),
            "price_currency": candidate.get("price_currency"),
            "availability": candidate.get("availability"),
            "variants": list(candidate.get("variants") or []),
        },
    }

    # Preserve codex-curated review/audit fields when re-mirroring an
    # existing seed. Without this, the catalog-intelligence backfill
    # cycle wipes review_summary / reviewed_ingredient_ids / audit /
    # etc. on every run — the user-reported "codex reviewed and
    # re-backfilled again and again" symptom traces back to this code
    # path overwriting `seed_data` wholesale. See
    # _preserve_seed_data_review_fields docstring + audit 2026-05-09.
    if existing_row:
        existing_seed_data = _ensure_json_obj(dict(existing_row).get("seed_data"))
        seed_data = _preserve_seed_data_review_fields(seed_data, existing_seed_data)

    # Note: the actual auto-audit step lives inside `_seed_data_payload`
    # (the funnel through which every seed_data write in this file
    # passes). PR #412 originally added an explicit audit call here; it
    # was removed in favour of the funnel approach so all 9 write paths
    # in this file get audited centrally without per-call-site repetition.

    values = {
        "external_product_id": external_product_id,
        "market": market,
        "tool": tool,
        "utm_template": DEFAULT_UTM_TEMPLATE,
        "partner_type": "merchant_storefront",
        "disclosure_text": DEFAULT_DISCLOSURE_TEXT,
        "destination_url": storefront_url,
        "canonical_url": storefront_url,
        "domain": candidate.get("domain"),
        "title": candidate.get("title"),
        "image_url": candidate.get("image_url"),
        "price_amount": candidate.get("price_amount"),
        "price_currency": candidate.get("price_currency"),
        "availability": candidate.get("availability"),
        "seed_data": _seed_data_payload(seed_data),
        "notes": "storefront_seed_backfill",
        "attached_product_key": attached_product_key,
        "attached_variant_id": None,
    }

    if existing_row:
        row = dict(existing_row)
        if row.get("attached_product_key") and row.get("attached_product_key") == attached_product_key:
            existing_url = str(row.get("canonical_url") or row.get("destination_url") or "").strip()
            if existing_url and existing_url != storefront_url:
                return {
                    "action": "skipped",
                    "reason": "custom_attached_seed_destination",
                    "seed_id": row.get("id"),
                    "external_product_id": external_product_id,
                    "attached_product_key": attached_product_key,
                    "canonical_url": existing_url,
                    "title": row.get("title") or candidate.get("title"),
                }

        # The row keeps the market it is filed under: a backfill refreshes a seed, it never re-files
        # one (the existing row is matched by product key or URL in ANY market). Moving a seed to
        # another market partition is a reviewed repair, not a side effect of re-running a backfill.
        await _execute_seed_data_stmt(
            """
            UPDATE external_product_seeds
            SET external_product_id = :external_product_id,
                tool = :tool,
                utm_template = :utm_template,
                partner_type = :partner_type,
                disclosure_text = :disclosure_text,
                destination_url = :destination_url,
                canonical_url = :canonical_url,
                domain = :domain,
                title = :title,
                image_url = :image_url,
                price_amount = :price_amount,
                price_currency = :price_currency,
                availability = :availability,
                seed_data = :seed_data,
                notes = :notes,
                attached_product_key = :attached_product_key,
                attached_variant_id = :attached_variant_id,
                updated_at = NOW()
            WHERE id = :id
            """,
            {
                **{k: v for k, v in values.items() if k != "market"},
                "id": row.get("id"),
            },
        )
        seed_id = str(row.get("id") or "").strip()
        market = str(row.get("market") or "")
        action = "updated"
        seed_status = _seed_status_of(row)
    else:
        seed_id = _seed_id()
        # FIX_PLAN D-11: an employee-run backfill creates DRAFTS, served once published, like every other
        # employee create door.
        seed_status = NEW_EMPLOYEE_SEED_STATUS
        # ADR-009 D3: a storefront seed's destination IS the merchant's own store
        # → derive resolves SELF (seller_ref = the anchor merchant). NULL only if
        # unmintable (logged loudly). New-row derivation only; the UPDATE branch
        # above leaves an existing row's seller_ref untouched (A9-4 backfills).
        seller_ref, seed_kind = await _derive_seed_seller_columns(
            attached_product_key=attached_product_key or None,
            brand=candidate.get("brand"),
            destination=values.get("domain") or storefront_url,
            source_system="employee_storefront_seed",
        )
        await _execute_seed_data_stmt(
            """
            INSERT INTO external_product_seeds (
              id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
              destination_url, canonical_url, domain, title, image_url,
              price_amount, price_currency, availability,
              seed_data,
              status, notes, created_by_employee_id, attached_product_key, attached_variant_id,
              seller_ref, seed_kind
            ) VALUES (
              :id, :external_product_id, :market, :tool, :utm_template, :partner_type, :disclosure_text,
              :destination_url, :canonical_url, :domain, :title, :image_url,
              :price_amount, :price_currency, :availability,
              :seed_data,
              :status, :notes, :created_by_employee_id, :attached_product_key, :attached_variant_id,
              :seller_ref, :seed_kind
            )
            """,
            {
                **values,
                "id": seed_id,
                "status": seed_status,
                # Who created it: the run's actor when the route passed one, else the employee id it always had.
                "created_by_employee_id": created_by or (str(employee_id) if employee_id else None),
                "seller_ref": seller_ref,
                "seed_kind": seed_kind,
            },
        )
        action = "created"

    # Only a LIVE seed supersedes: a draft is not served, so it must not take a served seed down.
    if seed_status == "active":
        await database.execute(
            """
            UPDATE external_product_seeds
            SET status = 'disabled',
                notes = COALESCE(notes, '') || :note,
                updated_at = NOW()
            WHERE id <> :id
              AND status = 'active'
              AND (
                attached_product_key = :attached_product_key
                OR canonical_url = :canonical_url
                OR destination_url = :canonical_url
              )
            """,
            {
                "id": seed_id,
                "attached_product_key": attached_product_key,
                "canonical_url": storefront_url,
                "note": f" superseded_by:{seed_id}",
            },
        )

    return {
        "action": action,
        "status": seed_status,
        "seed_id": seed_id,
        "market": market,
        "external_product_id": external_product_id,
        "attached_product_key": attached_product_key,
        "canonical_url": storefront_url,
        "title": candidate.get("title"),
    }


async def _run_external_seed_import_task(
    *,
    task_id: str,
    csv_text: str,
    current_user: dict,
    market: Optional[str],
    tool: str,
    mode: str,
) -> None:
    started_at = datetime.now(timezone.utc)
    try:
        await _ensure_external_seed_import_tasks_table()
        await database.execute(
            """
            UPDATE employee_external_seed_import_tasks
            SET status = 'running',
                updated_at = NOW()
            WHERE id = :id
            """,
            {"id": task_id},
        )

        result = await _import_external_seeds_csv_text(
            text=csv_text,
            current_user=current_user,
            market=market,
            tool=tool,
            mode=mode,
        )

        duration_ms = int((datetime.now(timezone.utc) - started_at).total_seconds() * 1000)
        stats = {
            "duration_ms": duration_ms,
            "created": result.created,
            "created_as_draft": result.createdAsDraft,
            "updated": result.updated,
            "errors_count": len(result.errors or []),
            "seed_ids_count": len(result.seedIds or []),
            # The task table has no warnings column; `stats` is returned by the task view.
            "warnings_count": len(result.warnings or []),
            "warnings": list(result.warnings or [])[:200],
        }

        await database.execute(
            """
            UPDATE employee_external_seed_import_tasks
            SET status = 'success',
                created_count = :created_count,
                updated_count = :updated_count,
                errors = :errors,
                seed_ids = :seed_ids,
                stats = :stats,
                finished_at = NOW(),
                updated_at = NOW()
            WHERE id = :id
            """,
            {
                "id": task_id,
                "created_count": int(result.created or 0),
                "updated_count": int(result.updated or 0),
                "errors": json.dumps(list(result.errors or [])[:500]),
                "seed_ids": json.dumps(list(result.seedIds or [])[:5000]),
                "stats": json.dumps(stats),
            },
        )
    except Exception as exc:
        try:
            duration_ms = int((datetime.now(timezone.utc) - started_at).total_seconds() * 1000)
            await database.execute(
                """
                UPDATE employee_external_seed_import_tasks
                SET status = 'error',
                    error = :error,
                    stats = :stats,
                    finished_at = NOW(),
                    updated_at = NOW()
                WHERE id = :id
                """,
                {
                    "id": task_id,
                    "error": str(exc)[:800],
                    "stats": json.dumps({"duration_ms": duration_ms}),
                },
            )
        except Exception:
            pass


@router.get("/external-seeds/import-tasks/{task_id}")
async def get_external_seed_import_task(
    task_id: str,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seed_import_tasks_table()
    row = await database.fetch_one(
        "SELECT * FROM employee_external_seed_import_tasks WHERE id = :id",
        {"id": task_id},
    )
    if not row:
        raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
    data = dict(row)
    return {
        "status": "success",
        "task": {
            "id": data.get("id"),
            "status": data.get("status"),
            "market": data.get("market"),
            "tool": data.get("tool"),
            "mode": data.get("mode"),
            "created": int(data.get("created_count") or 0),
            # Of `created`, the drafts (the task table has no column for it; it rides in `stats`).
            "createdAsDraft": int(_ensure_json_obj(data.get("stats")).get("created_as_draft") or 0),
            "updated": int(data.get("updated_count") or 0),
            "errors": [str(x) for x in _ensure_json_list(data.get("errors")) if str(x)],
            "warnings": [str(x) for x in _ensure_json_list(_ensure_json_obj(data.get("stats")).get("warnings")) if str(x)],
            "seedIds": [str(x) for x in _ensure_json_list(data.get("seed_ids")) if str(x)],
            "error": data.get("error"),
            "stats": _ensure_json_obj(data.get("stats")),
            "created_at": _to_iso(data.get("created_at")),
            "updated_at": _to_iso(data.get("updated_at")),
            "finished_at": _to_iso(data.get("finished_at")),
        },
    }


@router.post("/external-seeds/import-csv", response_model=ExternalSeedsCsvImportResponse)
async def import_external_seeds_csv(
    req: Request,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_employee),
    # The market for rows that carry no `market` column. Optional (a sheet may declare every row's),
    # never defaulted: a row with neither is refused (`_seed_market_refusal`).
    market: Optional[str] = Query(None),
    tool: str = Query("*"),
    mode: str = Query("upsert"),
    async_import: bool = Query(False, alias="async"),
) -> ExternalSeedsCsvImportResponse:
    if str(market or "").strip():
        market = _declared_seed_market(market)
    else:
        market = None
    raw = await req.body()
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        raise HTTPException(status_code=400, detail="EMPTY_CSV")

    employee_id = current_user.get("employee_id") or current_user.get("employeeId")
    created_by = str(current_user.get("email") or employee_id or "")

    if async_import:
        await _ensure_external_seed_import_tasks_table()
        task_id = _external_seed_import_task_id()
        await database.execute(
            """
            INSERT INTO employee_external_seed_import_tasks (
              id, status, market, tool, mode, created_by_employee_id,
              created_count, updated_count, errors, seed_ids, stats,
              created_at, updated_at
            ) VALUES (
              :id, 'pending', :market, :tool, :mode, :created_by_employee_id,
              0, 0, :errors, :seed_ids, :stats,
              NOW(), NOW()
            )
            """,
            {
                "id": task_id,
                # NOT NULL column; '' = no sheet-wide market (every row declares its own).
                "market": market or "",
                "tool": _normalize_tool(tool),
                "mode": str(mode or "upsert").strip().lower(),
                "created_by_employee_id": created_by,
                "errors": "[]",
                "seed_ids": "[]",
                "stats": json.dumps({"input_bytes": len(raw)}),
            },
        )
        background_tasks.add_task(
            _run_external_seed_import_task,
            task_id=task_id,
            csv_text=text,
            current_user=current_user,
            market=market,
            tool=tool,
            mode=mode,
        )
        return ExternalSeedsCsvImportResponse(created=0, updated=0, errors=[], seedIds=[], taskId=task_id)

    return await _import_external_seeds_csv_text(
        text=text,
        current_user=current_user,
        market=market,
        tool=tool,
        mode=mode,
    )


async def _import_external_seeds_csv_text(
    *,
    text: str,
    current_user: dict,
    market: Optional[str],
    tool: str,
    mode: str,
) -> ExternalSeedsCsvImportResponse:
    """
    CSV import for external seeds / external products.

    Content-Type: text/csv (body is raw CSV text).

    Required columns:
      - destination_url (or url)
    Optional columns:
      - market, tool, title, image_url, price_amount, price_currency, availability
      - utm_template, partner_type, disclosure_text, notes
      - attached_product_key, attached_variant_id
      - status (active|disabled): applied to an EXISTING seed. A NEW seed is created as a draft (or
        disabled when the column says so) and is served only once published (FIX_PLAN D-11). `active` on an
        existing seed that is not live publishes it through `_publish_seed`, the same checked step as a PATCH.
    """
    await _ensure_external_seeds_table()

    if not text.strip():
        raise HTTPException(status_code=400, detail="EMPTY_CSV")

    # No US fallback: a row files under its own `market` column or this declared one, else it is refused.
    default_market = market_registry.normalize_market(market)
    default_tool = _normalize_tool(tool)
    mode_norm = str(mode or "upsert").strip().lower()
    if mode_norm not in ("create", "upsert"):
        raise HTTPException(status_code=400, detail="INVALID_MODE")

    reader = csv.DictReader(io.StringIO(text))
    fieldnames_norm = {_normalize_csv_key(x) for x in (reader.fieldnames or [])}
    is_catalog_export = (
        "product_url" in fieldnames_norm
        and "destination_url" not in fieldnames_norm
        and "url" not in fieldnames_norm
    )

    created = 0
    created_as_draft = 0
    updated = 0
    errors: List[str] = []
    warnings: List[str] = []
    seed_ids: List[str] = []

    employee_id = current_user.get("employee_id") or current_user.get("employeeId")
    # The creator of every seed this import CREATES (a stable identity, never a display name). An update keeps the
    # row's creator: `created_by_employee_id` is who created the seed, the self-approval check reads it.
    created_by = _seed_creator_stamp(current_user)

    if is_catalog_export:
        # Catalog-style import (one row per variant, grouped into a single seed per Product URL).
        # Example: Tom Ford export CSV.
        groups: Dict[str, Dict[str, Any]] = {}
        group_meta: Dict[str, Dict[str, Any]] = {}
        # Products with a variant row whose market was refused: the whole product is held, since
        # importing only the rows that did declare a market would file it with variants missing.
        market_refused_product_urls: set[str] = set()

        for idx, row in enumerate(reader, start=2):
            try:
                nrow = { _normalize_csv_key(k): v for k, v in (row or {}).items() if k is not None }

                product_url_raw = str(nrow.get("product_url") or "").strip()
                if not product_url_raw:
                    raise ValueError("MISSING_PRODUCT_URL")
                product_url = _normalize_seed_url_for_id(_require_http_url(product_url_raw))

                row_market_refusal = _seed_market_refusal(nrow.get("market") or default_market)
                if row_market_refusal is not None:
                    market_refused_product_urls.add(product_url)
                    raise ValueError(row_market_refusal)
                row_market = market_registry.normalize_market(nrow.get("market") or default_market)
                row_tool = _normalize_tool(nrow.get("tool") or default_tool)

                product_title = str(nrow.get("product_title") or nrow.get("title") or "").strip() or None
                brand = str(nrow.get("brand") or "").strip() or None
                description = str(nrow.get("ai_merged_description") or nrow.get("description") or "").strip() or None

                variant_sku = str(nrow.get("sku") or nrow.get("option_value") or "").strip() or None
                variant_id_raw = str(nrow.get("variant_id") or "").strip() or None
                variant_id = variant_sku or variant_id_raw or f"v_{idx}"

                option_name = str(nrow.get("option_name") or "").strip() or None
                option_value = str(nrow.get("option_value") or "").strip() or None

                deep_link = str(nrow.get("deep_link") or nrow.get("variant_url") or "").strip() or None
                if deep_link and not deep_link.startswith(("http://", "https://")):
                    deep_link = None

                price_amount = _parse_float(nrow.get("price") or nrow.get("price_amount") or nrow.get("priceamount"))
                price_currency = str(nrow.get("currency") or nrow.get("price_currency") or nrow.get("pricecurrency") or "").strip().upper() or None
                availability = _normalize_seed_availability(nrow.get("availability"))

                variant_image_url = str(nrow.get("variant_image_url") or "").strip() or None
                if variant_image_url and not variant_image_url.startswith(("http://", "https://")):
                    variant_image_url = None

                label_image_url = str(
                    nrow.get("variant_label_image_url")
                    or nrow.get("swatch_image_url")
                    or nrow.get("label_image_url")
                    or nrow.get("variant_swatch_image_url")
                    or ""
                ).strip() or None
                if label_image_url and not label_image_url.startswith(("http://", "https://")):
                    label_image_url = None

                external_product_id = (
                    str(nrow.get("external_product_id") or "").strip()
                    or _stable_external_product_id(product_url)
                )
                if not external_product_id:
                    raise ValueError("MISSING_EXTERNAL_PRODUCT_ID")

                # Market consistency checks. CSV imports historically wrote
                # whatever (market, currency, url) tuple appeared in the
                # spreadsheet, even when fields contradicted — surfacing as
                # "$0 / EUR price for US users" + "Korean PDP in US recall"
                # in the shopping-agent chat. Reject the row at import so
                # bad data never reaches catalog_products.
                cur_err = validate_market_currency(row_market, price_currency)
                if cur_err is not None:
                    raise ValueError(cur_err)
                domain_err = validate_market_domain(row_market, product_url)
                if domain_err is not None:
                    raise ValueError(domain_err)

                group_key = f"{row_market}|{row_tool}|{external_product_id}"
                groups.setdefault(group_key, {"variants": [], "image_urls": []})
                gm = group_meta.setdefault(
                    group_key,
                    {
                        "market": row_market,
                        "tool": row_tool,
                        "external_product_id": external_product_id,
                        "destination_url": product_url,
                        "canonical_url": product_url,
                        "title": product_title,
                        "brand": brand,
                        "description": description,
                    },
                )

                # Merge group-level fields (first non-empty wins).
                if not gm.get("title") and product_title:
                    gm["title"] = product_title
                if not gm.get("brand") and brand:
                    gm["brand"] = brand
                if not gm.get("description") and description:
                    gm["description"] = description

                options: Dict[str, str] = {}
                if option_name and option_value:
                    options[option_name] = option_value

                variant_title = option_value or variant_sku or variant_id
                variant_payload: Dict[str, Any] = {
                    "variant_id": variant_id,
                    "title": _normalize_variant_title(variant_title),
                    **({"sku": variant_sku} if variant_sku else {}),
                    **({"price_amount": price_amount} if price_amount is not None else {}),
                    **({"price_currency": price_currency} if price_currency else {}),
                    **({"currency": price_currency} if price_currency else {}),
                    **({"availability": availability} if availability else {}),
                    **({"image_url": variant_image_url} if variant_image_url else {}),
                    **({"label_image_url": label_image_url} if label_image_url else {}),
                    **({"options": options} if options else {}),
                    **({"destination_url": deep_link} if deep_link else {}),
                }

                groups[group_key]["variants"].append(variant_payload)
                if variant_image_url:
                    groups[group_key]["image_urls"].append(variant_image_url)
            except HTTPException as exc:
                errors.append(f"Row {idx}: {exc.detail}")
            except Exception as exc:
                errors.append(f"Row {idx}: {str(exc)}")

        # Upsert each grouped product seed
        for group_key, g in groups.items():
            try:
                gm = group_meta.get(group_key) or {}
                row_market = gm.get("market") or default_market
                row_tool = gm.get("tool") or default_tool
                external_product_id = gm.get("external_product_id") or ""
                dest = gm.get("destination_url") or ""
                canonical_url = gm.get("canonical_url") or None

                if not external_product_id or not dest:
                    raise ValueError("INVALID_GROUP")
                if dest in market_refused_product_urls:
                    raise ValueError(f"VARIANT_ROW_MARKET_REFUSED:{dest}")

                # Deduplicate + sort variants so primary price is stable (min price first).
                seen_variant_ids: set[str] = set()
                variants: List[Dict[str, Any]] = []
                for v in g.get("variants") or []:
                    if not isinstance(v, dict):
                        continue
                    vid = str(v.get("variant_id") or "").strip()
                    if not vid or vid in seen_variant_ids:
                        continue
                    seen_variant_ids.add(vid)
                    variants.append(v)

                def _variant_price_key(v: Dict[str, Any]) -> float:
                    raw = v.get("price_amount")
                    if raw is None:
                        raw = v.get("price") or v.get("amount") or v.get("value")
                    try:
                        return float(raw)
                    except Exception:
                        return float("inf")

                variants.sort(key=_variant_price_key)

                image_urls = _dedupe_seed_image_urls([str(u) for u in (g.get("image_urls") or []) if isinstance(u, str)], limit=20)

                title = gm.get("title") or None
                brand = gm.get("brand") or None
                description = gm.get("description") or None
                image_url = image_urls[0] if image_urls else None

                # Summary price: min variant price when present.
                price_amount = None
                price_currency = None
                for v in variants:
                    if v.get("price_amount") is None:
                        continue
                    price_amount = v.get("price_amount")
                    price_currency = v.get("price_currency") or v.get("currency")
                    break
                if price_currency is not None:
                    price_currency = str(price_currency).strip().upper() or None

                # Summary availability: in_stock if any variant is in_stock.
                availability = None
                if variants:
                    any_in_stock = False
                    for v in variants:
                        a = _normalize_seed_availability(v.get("availability"))
                        if a == "in_stock" or a is None:
                            any_in_stock = True
                            break
                    availability = "in_stock" if any_in_stock else "out_of_stock"

                domain = None
                try:
                    domain = (urlparse(canonical_url or dest).hostname or "").lower() or None
                except Exception:
                    domain = None

                existing_row = None
                if mode_norm == "upsert":
                    existing_row = await database.fetch_one(
                        """
                        SELECT *
                        FROM external_product_seeds
                        WHERE market = :market
                          AND tool = :tool
                          AND external_product_id = :external_product_id
                        ORDER BY updated_at DESC, created_at DESC
                        LIMIT 1
                        """,
                        {"market": row_market, "tool": row_tool, "external_product_id": external_product_id},
                    )
                    if not existing_row:
                        match_url = canonical_url or dest
                        existing_row = await database.fetch_one(
                            """
                            SELECT *
                            FROM external_product_seeds
                            WHERE market = :market
                              AND tool = :tool
                              AND (canonical_url = :match_url OR destination_url = :match_url)
                            ORDER BY updated_at DESC, created_at DESC
                            LIMIT 1
                            """,
                            {"market": row_market, "tool": row_tool, "match_url": match_url},
                        )

                if existing_row:
                    existing = dict(existing_row)
                    seed_id = str(existing.get("id"))
                    before_seed_data = _ensure_json_obj(existing.get("seed_data"))
                    seed_data = copy.deepcopy(before_seed_data)
                    seed_data["external_product_id"] = seed_data.get("external_product_id") or external_product_id
                    seed_data["source"] = seed_data.get("source") or "employee_seed_csv_catalog"
                    if title is not None:
                        seed_data["title"] = title
                    if brand is not None:
                        seed_data["brand"] = brand
                    if description is not None:
                        seed_data["description"] = description
                        seed_data[SEED_DESCRIPTION_SOURCE_KEY] = SEED_DESCRIPTION_SOURCE_EMPLOYEE
                    if image_url is not None:
                        seed_data["image_url"] = image_url
                    if image_urls:
                        seed_data["image_urls"] = image_urls
                        seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = SEED_IMAGE_URLS_SOURCE_EMPLOYEE
                    if availability is not None:
                        seed_data["availability"] = availability
                    if variants:
                        seed_data["variants"] = variants

                    canonical_url_update = canonical_url if canonical_url is not None else existing.get("canonical_url")
                    domain_update = domain if domain is not None else existing.get("domain")

                    update_values: Dict[str, Any] = {
                        "id": seed_id,
                        "external_product_id": external_product_id,
                        "destination_url": dest,
                        "canonical_url": canonical_url_update,
                        "domain": domain_update,
                        "seed_data": _seed_data_payload(seed_data),
                    }
                    set_clauses = [
                        "external_product_id = :external_product_id",
                        "destination_url = :destination_url",
                        "canonical_url = :canonical_url",
                        "domain = :domain",
                        "seed_data = :seed_data",
                        "updated_at = NOW()",
                    ]

                    if title is not None:
                        update_values["title"] = title
                        set_clauses.append("title = :title")
                    if image_url is not None:
                        update_values["image_url"] = image_url
                        set_clauses.append("image_url = :image_url")
                    if price_amount is not None:
                        update_values["price_amount"] = price_amount
                        set_clauses.append("price_amount = :price_amount")
                    if price_currency is not None:
                        update_values["price_currency"] = price_currency
                        set_clauses.append("price_currency = :price_currency")
                    if availability is not None:
                        update_values["availability"] = availability
                        set_clauses.append("availability = :availability")

                    # A CONTENT EDIT (review P2-1/P2-2), as a PATCH: the importer becomes an author, and a LIVE seed
                    # is not rewritten: the row is saved as a revision draft awaiting another reviewer.
                    after_row = {**existing, **{k: v for k, v in update_values.items() if k not in ("id", "seed_data")}}
                    content_changed = _seed_content_changed(existing, before_seed_data, after_row, seed_data)
                    authors = _merge_seed_authors(existing.get("created_by_employee_id"), created_by) if content_changed else (
                        existing.get("created_by_employee_id"))
                    if content_changed and _seed_status_of(existing) == "active" and True:
                        revision_id = await _insert_seed_revision(
                            live_row=existing, values=update_values, seed_data=seed_data, created_by=created_by,
                            price_edited=_seed_price_changed(existing, before_seed_data, after_row, seed_data),
                        )
                        warnings.append(
                            f"Group {group_key}: seed {seed_id} is live; the change was saved as revision draft {revision_id}, "
                            "not served until another reviewer approves it"
                        )
                        updated += 1
                        seed_ids.append(revision_id)
                        continue
                    if content_changed:
                        update_values["created_by_employee_id"] = authors
                        set_clauses.append(_AUTHORS_SET_CLAUSE)

                    await _write_seed_against_snapshot(
                        existing,
                        f"UPDATE external_product_seeds SET {', '.join(set_clauses)} WHERE id = :id",
                        update_values,
                    )
                    updated += 1
                    seed_ids.append(seed_id)
                    continue

                seed_id = _seed_id()
                seed_data: Dict[str, Any] = {
                    "external_product_id": external_product_id,
                    "title": title,
                    "brand": brand,
                    "description": description,
                    **({SEED_DESCRIPTION_SOURCE_KEY: SEED_DESCRIPTION_SOURCE_EMPLOYEE} if description else {}),
                    "image_url": image_url,
                    "image_urls": image_urls,
                    **({SEED_IMAGE_URLS_SOURCE_KEY: SEED_IMAGE_URLS_SOURCE_EMPLOYEE} if image_urls else {}),
                    "availability": availability,
                    "variants": variants,
                    "disclosure_text": DEFAULT_DISCLOSURE_TEXT,
                    "source": "employee_seed_csv_catalog",
                }

                # ADR-009 D3: CSV-catalog seed has no anchor (attached_product_key
                # NULL) → derive resolves CROSS to an observed seller (brand +
                # destination domain). NULL only if unmintable (logged loudly).
                seller_ref, seed_kind = await _derive_seed_seller_columns(
                    attached_product_key=None,
                    brand=brand,
                    destination=domain or dest,
                    source_system="employee_seed_csv_catalog",
                )
                await _execute_seed_data_stmt(
                    """
                    INSERT INTO external_product_seeds (
                      id, external_product_id, market, tool,
                      utm_template, partner_type, disclosure_text,
                      destination_url, canonical_url, domain,
                      title, image_url, price_amount, price_currency, availability,
                      seed_data, status, notes, created_by_employee_id, attached_product_key, attached_variant_id,
                      seller_ref, seed_kind,
                      created_at, updated_at
                    ) VALUES (
                      :id, :external_product_id, :market, :tool,
                      :utm_template, :partner_type, :disclosure_text,
                      :destination_url, :canonical_url, :domain,
                      :title, :image_url, :price_amount, :price_currency, :availability,
                      :seed_data, :status, :notes, :created_by_employee_id, :attached_product_key, :attached_variant_id,
                      :seller_ref, :seed_kind,
                      NOW(), NOW()
                    )
                    """,
                    {
                        "id": seed_id,
                        "external_product_id": external_product_id,
                        "market": row_market,
                        "tool": row_tool,
                        "utm_template": None,
                        "partner_type": None,
                        "disclosure_text": DEFAULT_DISCLOSURE_TEXT,
                        "destination_url": dest,
                        "canonical_url": canonical_url,
                        "domain": domain,
                        "title": title,
                        "image_url": image_url,
                        "price_amount": price_amount,
                        "price_currency": price_currency,
                        "availability": availability,
                        "seed_data": _seed_data_payload(seed_data),
                        # FIX_PLAN D-11: a NEW imported seed is a draft until someone publishes it.
                        "status": NEW_EMPLOYEE_SEED_STATUS,
                        "notes": None,
                        "created_by_employee_id": created_by,
                        "attached_product_key": None,
                        "attached_variant_id": None,
                        "seller_ref": seller_ref,
                        "seed_kind": seed_kind,
                    },
                )
                created += 1
                created_as_draft += 1
                seed_ids.append(seed_id)
            except HTTPException as exc:
                errors.append(f"Group {group_key}: {exc.detail}")
            except Exception as exc:
                errors.append(f"Group {group_key}: {str(exc)}")
    else:
        for idx, row in enumerate(reader, start=2):
            try:
                destination_url = str(row.get("destination_url") or row.get("url") or "").strip()
                if not destination_url:
                    raise ValueError("MISSING_DESTINATION_URL")
                dest = _normalize_seed_url_for_id(_require_http_url(destination_url))

                row_market = _declared_seed_market(row.get("market") or default_market)
                row_tool = _normalize_tool(row.get("tool") or default_tool)

                title = str(row.get("title") or "").strip() or None
                description = str(row.get("description") or row.get("product_details") or "").strip() or None
                image_url = str(row.get("image_url") or row.get("imageUrl") or "").strip() or None
                availability = _normalize_seed_availability(row.get("availability"))
                utm_template = str(row.get("utm_template") or row.get("utmTemplate") or "").strip() or None
                partner_type = str(row.get("partner_type") or row.get("partnerType") or "").strip() or None
                disclosure_text = str(row.get("disclosure_text") or row.get("disclosureText") or "").strip() or None
                notes = str(row.get("notes") or "").strip() or None
                status = str(row.get("status") or "").strip().lower() or None

                attached_product_key = str(row.get("attached_product_key") or row.get("product_key") or "").strip() or None
                attached_variant_id = str(row.get("attached_variant_id") or row.get("variant_id") or "").strip() or None
                if attached_variant_id == "":
                    attached_variant_id = None
                if attached_variant_id is not None and attached_variant_id != "∅":
                    attached_variant_id = attached_variant_id
                if attached_variant_id is None and attached_product_key:
                    attached_variant_id = "∅"

                price_amount = _parse_float(row.get("price_amount") or row.get("price") or row.get("priceAmount"))
                price_currency = str(row.get("price_currency") or row.get("currency") or row.get("priceCurrency") or "").strip() or None

                canonical_url = str(row.get("canonical_url") or row.get("canonicalUrl") or "").strip() or None
                if canonical_url:
                    canonical_url = _normalize_seed_url_for_id(_require_http_url(canonical_url))
                # IDENTITY IS NOT THE SERVED URL. `external_product_id` has always been derived
                # from the operator's canonical when one is given, and re-imports find their row
                # by it; deriving it from the replacement below changed the id of every existing
                # seed whose CSV canonical was not its destination (review of #2374).
                id_basis_url = canonical_url or dest
                if canonical_url:
                    # An operator-supplied canonical is kept only when it is this row's
                    # destination (`_canonical_for_destination`); otherwise the row would serve
                    # one page, send buyers to `destination_url`, and never refresh again.
                    if _canonical_for_destination(dest, canonical_url) != canonical_url:
                        warnings.append(
                            f"Row {idx}: canonical_url {canonical_url} is not the destination; stored {dest}"
                        )
                        canonical_url = dest
                domain = None
                try:
                    domain = (urlparse(canonical_url or dest).hostname or "").lower() or None
                except Exception:
                    domain = None

                explicit_external_product_id = str(row.get("external_product_id") or "").strip()
                external_product_id = explicit_external_product_id or _stable_external_product_id(id_basis_url)
                if not external_product_id:
                    raise ValueError("MISSING_EXTERNAL_PRODUCT_ID")

                # Same market consistency checks as the catalog-export
                # branch above. Reject mismatched (market, currency) and
                # (market, domain) at import so bad data doesn't reach
                # external_product_seeds → catalog_products → recall.
                cur_err = validate_market_currency(row_market, price_currency)
                if cur_err is not None:
                    raise ValueError(cur_err)
                domain_err = validate_market_domain(row_market, canonical_url or dest)
                if domain_err is not None:
                    raise ValueError(domain_err)

                existing_row = None
                if mode_norm == "upsert":
                    existing_row = await database.fetch_one(
                        """
                        SELECT *
                        FROM external_product_seeds
                        WHERE market = :market
                          AND tool = :tool
                          AND external_product_id = :external_product_id
                        ORDER BY updated_at DESC, created_at DESC
                        LIMIT 1
                        """,
                        {"market": row_market, "tool": row_tool, "external_product_id": external_product_id},
                    )
                    if not existing_row:
                        match_url = canonical_url or dest
                        existing_row = await database.fetch_one(
                            """
                            SELECT *
                            FROM external_product_seeds
                            WHERE market = :market
                              AND tool = :tool
                              AND (canonical_url = :match_url OR destination_url = :match_url)
                            ORDER BY updated_at DESC, created_at DESC
                            LIMIT 1
                            """,
                            {"market": row_market, "tool": row_tool, "match_url": match_url},
                        )

                if existing_row:
                    existing = dict(existing_row)
                    seed_id = str(existing.get("id"))
                    before_seed_data = _ensure_json_obj(existing.get("seed_data"))
                    seed_data = copy.deepcopy(before_seed_data)
                    seed_data["external_product_id"] = seed_data.get("external_product_id") or external_product_id
                    seed_data["source"] = seed_data.get("source") or "employee_seed_csv"

                    if title is not None:
                        seed_data["title"] = title
                    if description is not None:
                        seed_data["description"] = description
                        seed_data[SEED_DESCRIPTION_SOURCE_KEY] = SEED_DESCRIPTION_SOURCE_EMPLOYEE
                    if image_url is not None:
                        seed_data["image_url"] = image_url
                    if availability is not None:
                        seed_data["availability"] = availability
                    if utm_template is not None:
                        seed_data["utm_template"] = utm_template
                    if partner_type is not None:
                        seed_data["partner_type"] = partner_type
                    if disclosure_text is not None:
                        seed_data["disclosure_text"] = disclosure_text

                    # `destination_url` is rewritten to `dest` in this statement, so the row's
                    # old canonical survives only if it is still that destination.
                    canonical_url_update = _canonical_for_destination(dest, canonical_url, existing.get("canonical_url"))
                    domain_update = domain if domain is not None else existing.get("domain")

                    update_values: Dict[str, Any] = {
                        "id": seed_id,
                        # An existing seed keeps its identity unless the CSV names one outright.
                        "external_product_id": explicit_external_product_id
                        or existing.get("external_product_id")
                        or external_product_id,
                        "destination_url": dest,
                        "canonical_url": canonical_url_update,
                        "domain": domain_update,
                        "seed_data": _seed_data_payload(seed_data),
                    }
                    set_clauses = [
                        "external_product_id = :external_product_id",
                        "destination_url = :destination_url",
                        "canonical_url = :canonical_url",
                        "domain = :domain",
                        "seed_data = :seed_data",
                        "updated_at = NOW()",
                    ]

                    if title is not None:
                        update_values["title"] = title
                        set_clauses.append("title = :title")
                    if image_url is not None:
                        update_values["image_url"] = image_url
                        set_clauses.append("image_url = :image_url")
                    if price_amount is not None:
                        update_values["price_amount"] = price_amount
                        set_clauses.append("price_amount = :price_amount")
                    if price_currency is not None:
                        update_values["price_currency"] = price_currency
                        set_clauses.append("price_currency = :price_currency")
                    if availability is not None:
                        update_values["availability"] = availability
                        set_clauses.append("availability = :availability")
                    if utm_template is not None:
                        update_values["utm_template"] = utm_template
                        set_clauses.append("utm_template = :utm_template")
                    if partner_type is not None:
                        update_values["partner_type"] = partner_type
                        set_clauses.append("partner_type = :partner_type")
                    if disclosure_text is not None:
                        update_values["disclosure_text"] = disclosure_text
                        set_clauses.append("disclosure_text = :disclosure_text")
                    if notes is not None:
                        update_values["notes"] = notes
                        set_clauses.append("notes = :notes")
                    if status is not None:
                        if status not in ("active", "disabled"):
                            raise ValueError("INVALID_STATUS")
                        update_values["status"] = status
                        set_clauses.append("status = :status")
                    if attached_product_key is not None:
                        update_values["attached_product_key"] = attached_product_key
                        set_clauses.append("attached_product_key = :attached_product_key")
                        update_values["attached_variant_id"] = attached_variant_id or "∅"
                        set_clauses.append("attached_variant_id = :attached_variant_id")

                    # A CONTENT EDIT (review P2-1/P2-2), as a PATCH: the importer becomes an author, and a LIVE seed
                    # is not rewritten: the row is saved as a revision draft awaiting another reviewer.
                    after_row = {**existing, **{k: v for k, v in update_values.items() if k not in ("id", "seed_data")}}
                    content_changed = _seed_content_changed(existing, before_seed_data, after_row, seed_data)
                    authors = _merge_seed_authors(existing.get("created_by_employee_id"), created_by) if content_changed else (
                        existing.get("created_by_employee_id"))
                    if content_changed and _seed_status_of(existing) == "active" and status != "disabled":
                        revision_id = await _insert_seed_revision(
                            live_row=existing, values=update_values, seed_data=seed_data, created_by=created_by,
                            price_edited=_seed_price_changed(existing, before_seed_data, after_row, seed_data),
                        )
                        warnings.append(
                            f"Row {idx}: seed {seed_id} is live; the change was saved as revision draft {revision_id}, "
                            "not served until another reviewer approves it"
                        )
                        updated += 1
                        seed_ids.append(revision_id)
                        continue
                    if content_changed:
                        update_values["created_by_employee_id"] = authors
                        set_clauses.append(_AUTHORS_SET_CLAUSE)

                    update_sql = f"UPDATE external_product_seeds SET {', '.join(set_clauses)} WHERE id = :id"
                    if status == "active" and _seed_status_of(existing) != "active":
                        # A PUBLISH (review BD-3): an `active` column on a seed that is not served (a draft, or one
                        # taken down) runs the one publish step, as `PATCH status=active` does: the destination
                        # lock, the 409 conflict check and the supersede, in one transaction with this UPDATE.
                        # A 409 is this row's error and changes nothing; a published seed is then projected.
                        await _publish_seed(
                            seed_id=seed_id,
                            market=existing.get("market"),
                            tool=existing.get("tool"),
                            external_product_id=update_values["external_product_id"],
                            destination_url=dest,
                            canonical_url=canonical_url_update,
                            update_sql=update_sql,
                            update_values=update_values,
                            actor=current_user,
                            # The authors AFTER this row: an importer who rewrote the seed may not publish it.
                            created_by=authors,
                            expected_version=_seed_review_version(existing),
                            revision_of=seed_data.get(SEED_REVISION_OF_KEY),
                        )
                        await _project_published_seed(seed_id, price_source=_published_price_source(seed_data))
                    else:
                        await _write_seed_against_snapshot(existing, update_sql, update_values)
                    updated += 1
                    seed_ids.append(seed_id)
                    continue

                # Create
                seed_id = _seed_id()
                seed_data: Dict[str, Any] = {
                    "external_product_id": external_product_id,
                    "title": title,
                    "description": description,
                    **({SEED_DESCRIPTION_SOURCE_KEY: SEED_DESCRIPTION_SOURCE_EMPLOYEE} if description else {}),
                    "image_url": image_url,
                    "availability": availability,
                    "utm_template": utm_template,
                    "partner_type": partner_type,
                    "disclosure_text": disclosure_text or DEFAULT_DISCLOSURE_TEXT,
                    "source": "employee_seed_csv",
                }

                # ADR-009 D3: a partner-referral CSV seed. If it attaches to a
                # merchant's own store (attached_product_key owns the domain) it
                # resolves SELF; otherwise CROSS to an observed seller. With no
                # brand on this CSV shape a CROSS seed is UNRESOLVABLE → NULL +
                # loud log (honest gap; A9-4 backfills). Never assumed 'self'.
                seller_ref, seed_kind = await _derive_seed_seller_columns(
                    attached_product_key=attached_product_key,
                    brand=seed_data.get("brand"),
                    destination=domain or dest,
                    source_system="employee_seed_csv",
                )
                await _execute_seed_data_stmt(
                    """
                    INSERT INTO external_product_seeds (
                      id, external_product_id, market, tool,
                      utm_template, partner_type, disclosure_text,
                      destination_url, canonical_url, domain,
                      title, image_url, price_amount, price_currency, availability,
                      seed_data, status, notes, created_by_employee_id, attached_product_key, attached_variant_id,
                      seller_ref, seed_kind,
                      created_at, updated_at
                    ) VALUES (
                      :id, :external_product_id, :market, :tool,
                      :utm_template, :partner_type, :disclosure_text,
                      :destination_url, :canonical_url, :domain,
                      :title, :image_url, :price_amount, :price_currency, :availability,
                      :seed_data, :status, :notes, :created_by_employee_id, :attached_product_key, :attached_variant_id,
                      :seller_ref, :seed_kind,
                      NOW(), NOW()
                    )
                    """,
                    {
                        "id": seed_id,
                        "external_product_id": external_product_id,
                        "market": row_market,
                        "tool": row_tool,
                        "utm_template": utm_template,
                        "partner_type": partner_type,
                        "disclosure_text": disclosure_text or DEFAULT_DISCLOSURE_TEXT,
                        "destination_url": dest,
                        "canonical_url": canonical_url,
                        "domain": domain,
                        "title": title,
                        "image_url": image_url,
                        "price_amount": price_amount,
                        "price_currency": price_currency,
                        "availability": availability,
                        "seed_data": _seed_data_payload(seed_data),
                        # FIX_PLAN D-11: a NEW imported seed is a draft until someone publishes it. A
                        # `status` column may still file it `disabled`; `active` does not skip review.
                        "status": "disabled" if status == "disabled" else NEW_EMPLOYEE_SEED_STATUS,
                        "notes": notes,
                        "created_by_employee_id": created_by,
                        "attached_product_key": attached_product_key,
                        "attached_variant_id": attached_variant_id or ("∅" if attached_product_key else None),
                        "seller_ref": seller_ref,
                        "seed_kind": seed_kind,
                    },
                )
                created += 1
                if status != "disabled":
                    created_as_draft += 1
                seed_ids.append(seed_id)
            except HTTPException as exc:
                errors.append(f"Row {idx}: {exc.detail}")
            except Exception as exc:
                errors.append(f"Row {idx}: {str(exc)}")

    return ExternalSeedsCsvImportResponse(
        created=created,
        createdAsDraft=created_as_draft,
        updated=updated,
        errors=errors,
        warnings=warnings,
        seedIds=seed_ids,
    )


@router.post("/external-seeds/preview")
async def preview_external_seed(
    body: PreviewExternalSeedRequest,
    current_user: dict = Depends(get_current_employee),
):
    market = _normalize_market(body.market)
    dest = _require_http_url(body.destination_url)
    # A market the allowlist cannot key allows no domain, named, on every answer below (allowlist_market_refusal).
    domain_refusal = allowlist_market_refusal(market)
    domain_refusal_fields = {"domain_allowed_reason": domain_refusal} if domain_refusal else {}

    snapshot = None
    try:
        snapshot = await resolve_external_offer(market=market, url=dest, force_refresh=bool(body.force_refresh))
    except Exception as exc:
        parsed = urlparse(dest)
        domain = parsed.hostname or None
        path_tail = (parsed.path or "").rstrip("/").split("/")[-1]
        guess = path_tail.replace("-", " ").replace("_", " ").strip()
        guess_title = guess.title() if guess else None
        return {
            "status": "degraded",
            "error": f"snapshot_failed: {str(exc)[:200]}",
            "preview": {
                "url": dest,
                "canonical_url": dest,
                "domain": domain,
                "external_product_id": _stable_external_product_id(dest),
                "title": guess_title,
                "description": None,
                "image_url": None,
                "image_urls": [],
                "price_amount": None,
                "price_currency": None,
                "availability": None,
                "variants": [],
                "domain_allowed": domain_refusal is None,
                **domain_refusal_fields,
            },
        }

    # What creation would store (see `_canonical_for_destination`): the page's canonical tag only
    # when it is this destination. The tag itself is still shown, as `page_canonical_url`.
    page_canonical_url = getattr(snapshot, "canonical_url", None)
    canonical_url = _canonical_for_destination(dest, page_canonical_url)
    domain = getattr(snapshot, "domain", None) if canonical_url == page_canonical_url else urlparse(dest).hostname

    # Preview is best-effort and does not persist anything.
    domain_allowed = True
    try:
        domain_allowed = await _is_domain_allowed(market=market, destination_url=canonical_url)
    except Exception:
        domain_allowed = True
    if domain_refusal:
        domain_allowed = False

    variants = []
    image_urls: list[str] = []
    description = None
    evidence = getattr(snapshot, "evidence", None)
    if isinstance(evidence, dict):
        raw_variants = evidence.get("variants")
        if isinstance(raw_variants, list):
            variants = raw_variants
        content = _snapshot_evidence_content(evidence)
        image_urls = content["image_urls"]
        description = content["description"]

    # THE PREVIEW FEEDS WRITERS: the portal's create form pre-fills its price and variants from it, and the ops
    # `sync-variants` mode PATCHes its variants (be#2764 review P2-E). With EXTERNAL_SEED_AMBIGUOUS_PRICE_GUARD
    # `on`, a page whose pricing node does not name the served URL shows no price and no variants, as creation
    # would store none. The preview has no typed title, so it decides by url alone (a creation whose typed title
    # names the node still takes the page's price and variants itself). `shadow` only reports. Never raises.
    price_amount = getattr(snapshot, "price_amount", None)
    price_currency = getattr(snapshot, "price_currency", None)
    ambiguous_price: Optional[Dict[str, Any]] = None
    ambiguous_mode = destination_liveness.ambiguous_price_guard_mode()
    if ambiguous_mode != "off":
        try:
            decision = destination_liveness.ambiguous_price_decision(
                evidence=evidence, requested_url=_normalize_offer_url(str(dest)), seed_title=None
            )
        except Exception:  # noqa: BLE001 - the preview is best-effort
            decision = None
        if decision is not None:
            refused = bool(decision.get("refusal")) and ambiguous_mode == "on"
            ambiguous_price = {"mode": ambiguous_mode, "refused": refused,
                               **{k: decision.get(k) for k in ("refusal", "priced_identities", "url_relation")}}
            if refused:
                price_amount = price_currency = None
                variants = []

    return {
        "status": "success",
        **({"ambiguous_price": ambiguous_price} if ambiguous_price is not None else {}),
        "preview": {
            "url": dest,
            "canonical_url": canonical_url,
            "page_canonical_url": page_canonical_url,
            "domain": domain,
            "external_product_id": _stable_external_product_id(canonical_url),
            "title": getattr(snapshot, "title", None),
            "description": description,
            "image_url": getattr(snapshot, "image_url", None),
            "image_urls": image_urls,
            "price_amount": price_amount,
            "price_currency": price_currency,
            "availability": getattr(snapshot, "availability", None),
            "variants": variants,
            "domain_allowed": domain_allowed,
            **domain_refusal_fields,
        },
    }


#: What the audit queue lists by default: the served seeds AND the drafts awaiting review (owner decision ED-2: an
#: APPROVE verdict on a draft publishes it). `?status=` takes one status or a comma-separated list.
AUDIT_QUEUE_DEFAULT_STATUSES = ("active", NEW_EMPLOYEE_SEED_STATUS)


def _audit_queue_statuses(status: Optional[str]) -> List[str]:
    """`?status=` as a de-duplicated list, trimmed and lower-cased; blank means the default (live + drafts)."""
    out: List[str] = []
    for part in str(status or "").split(","):
        value = part.strip().lower()
        if value and value not in out:
            out.append(value)
    return out or list(AUDIT_QUEUE_DEFAULT_STATUSES)


def _build_external_seed_audit_where_clauses(
    *,
    q: Optional[str],
    status: str,
    attached: Optional[bool],
    domain: Optional[str],
    market: Optional[str],
    seed_id: Optional[str],
) -> tuple[list[str], Dict[str, Any]]:
    statuses = _audit_queue_statuses(status)
    values: Dict[str, Any] = {}
    if len(statuses) == 1:
        where = ["status = :status"]
        values["status"] = statuses[0]
    else:
        names = [f"status_{i}" for i in range(len(statuses))]
        where = [f"status IN ({', '.join(':' + n for n in names)})"]
        values.update(dict(zip(names, statuses)))

    if attached is True:
        where.append("attached_product_key IS NOT NULL")
    elif attached is False:
        where.append("attached_product_key IS NULL")

    normalized_domain = (domain or "").strip().lower()
    if normalized_domain:
        values["domain"] = normalized_domain
        values["domain_like"] = f"%.{normalized_domain}"
        where.append("(LOWER(domain) = :domain OR LOWER(domain) LIKE :domain_like)")

    normalized_market = (market or "").strip().upper()
    if normalized_market:
        values["market"] = normalized_market
        where.append("UPPER(market) = :market")

    normalized_seed_id = (seed_id or "").strip()
    if normalized_seed_id:
        values["seed_id"] = normalized_seed_id
        where.append("id = :seed_id")

    normalized_q = (q or "").strip()
    if normalized_q:
        values["q"] = normalized_q
        values["q_like"] = f"%{normalized_q}%"
        where.append(
            "("
            "destination_url ILIKE :q_like"
            " OR canonical_url ILIKE :q_like"
            " OR domain ILIKE :q_like"
            " OR title ILIKE :q_like"
            " OR id = :q"
            " OR external_product_id = :q"
            ")"
        )

    return where, values


async def _fetch_external_seed_rows_for_audit(
    *,
    q: Optional[str],
    status: str,
    attached: Optional[bool],
    domain: Optional[str],
    market: Optional[str],
    seed_id: Optional[str],
    limit: int,
) -> List[Dict[str, Any]]:
    where, values = _build_external_seed_audit_where_clauses(
        q=q,
        status=status,
        attached=attached,
        domain=domain,
        market=market,
        seed_id=seed_id,
    )
    values["limit"] = limit

    rows = await database.fetch_all(
        f"""
        SELECT
          id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
          destination_url, canonical_url, domain, title, image_url,
          price_amount, price_currency, availability,
          seed_data,
          status, notes, created_by_employee_id,
          attached_product_key, attached_variant_id,
          seller_ref, seed_kind,
          created_at, updated_at
        FROM external_product_seeds
        WHERE {" AND ".join(where)}
        ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
        LIMIT :limit
        """,
        values,
    )
    return [dict(row) for row in rows]


def _build_external_seed_audit_response_item(
    row: Dict[str, Any], current_user: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    audit_result = audit_external_seed_row(row)
    item = build_external_seed_audit_item(row, audit_result)
    seed = item.get("seed") or {}
    if row.get("created_at"):
        seed["created_at"] = _to_iso(row.get("created_at"))
    if row.get("updated_at"):
        seed["updated_at"] = _to_iso(row.get("updated_at"))
    # May THIS viewer approve it (their role, and not their own seed)? The portal hides the approve control if not.
    item["publish_permission"] = _seed_publish_permission(row, current_user)
    item["revision_of"] = _ensure_json_obj(row.get("seed_data")).get(SEED_REVISION_OF_KEY)
    if _seed_status_of(row) == NEW_EMPLOYEE_SEED_STATUS:
        item["review_version"] = _seed_review_version(row)
    return item


def _employee_id_from_user(current_user: Dict[str, Any]) -> str:
    return str(
        current_user.get("employee_id")
        or current_user.get("id")
        or current_user.get("user_id")
        or current_user.get("email")
        or ""
    ).strip()


async def _fetch_external_seed_rows_by_ids(seed_ids: List[str]) -> List[Dict[str, Any]]:
    normalized_ids = [str(seed_id).strip() for seed_id in seed_ids if str(seed_id).strip()]
    if not normalized_ids:
        return []
    rows = await database.fetch_all(
        """
        SELECT
          id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
          destination_url, canonical_url, domain, title, image_url,
          price_amount, price_currency, availability,
          seed_data,
          status, notes, created_by_employee_id,
          attached_product_key, attached_variant_id,
          created_at, updated_at
        FROM external_product_seeds
        WHERE id = ANY(:seed_ids)
        """,
        {"seed_ids": normalized_ids},
    )
    return [dict(row) for row in rows]


async def _fetch_employee_pci_kb_scope_review_rows() -> List[Dict[str, Any]]:
    await _ensure_employee_pci_kb_scope_reviews_table()
    rows = await database.fetch_all(
        """
        SELECT
          sku_key,
          decision,
          notes,
          reviewed_by_employee_id,
          reviewed_at,
          external_seed_id,
          brand,
          product_name,
          scope_decision,
          scope_reason,
          source_ref,
          canonical_url,
          market,
          created_at,
          updated_at
        FROM employee_pci_kb_scope_reviews
        ORDER BY reviewed_at DESC NULLS LAST, updated_at DESC NULLS LAST
        """
    )
    return [dict(row) for row in rows]


async def _upsert_employee_pci_kb_scope_review_row(
    *,
    sku_key: str,
    decision: str,
    notes: Optional[str],
    current_user: Dict[str, Any],
    item: Dict[str, Any],
) -> None:
    await _ensure_employee_pci_kb_scope_reviews_table()
    await database.execute("DELETE FROM employee_pci_kb_scope_reviews WHERE sku_key = :sku_key", {"sku_key": sku_key})
    await database.execute(
        """
        INSERT INTO employee_pci_kb_scope_reviews (
          sku_key,
          decision,
          notes,
          reviewed_by_employee_id,
          reviewed_at,
          external_seed_id,
          brand,
          product_name,
          scope_decision,
          scope_reason,
          source_ref,
          canonical_url,
          market,
          created_at,
          updated_at
        ) VALUES (
          :sku_key,
          :decision,
          :notes,
          :reviewed_by_employee_id,
          NOW(),
          :external_seed_id,
          :brand,
          :product_name,
          :scope_decision,
          :scope_reason,
          :source_ref,
          :canonical_url,
          :market,
          NOW(),
          NOW()
        )
        """,
        {
          "sku_key": sku_key,
          "decision": decision,
          "notes": notes,
          "reviewed_by_employee_id": _employee_id_from_user(current_user),
          "external_seed_id": item.get("external_seed_id"),
          "brand": item.get("brand"),
          "product_name": item.get("product_name"),
          "scope_decision": item.get("scope_decision"),
          "scope_reason": item.get("scope_reason"),
          "source_ref": item.get("source_ref"),
          "canonical_url": item.get("canonical_url"),
          "market": item.get("market"),
        },
    )


async def _delete_employee_pci_kb_scope_review_row(sku_key: str) -> None:
    await _ensure_employee_pci_kb_scope_reviews_table()
    await database.execute("DELETE FROM employee_pci_kb_scope_reviews WHERE sku_key = :sku_key", {"sku_key": sku_key})


@router.get("/external-seeds/audit-queue")
async def list_external_seed_audit_queue(
    q: Optional[str] = Query(default=None),
    attached: Optional[bool] = Query(default=None),
    status: str = Query(default=",".join(AUDIT_QUEUE_DEFAULT_STATUSES)),
    merchant_id: Optional[str] = Query(default=None),
    domain: Optional[str] = Query(default=None),
    market: Optional[str] = Query(default=None),
    severity: Optional[str] = Query(default=None),
    anomaly_type: Optional[str] = Query(default=None),
    flagged_only: bool = Query(default=True),
    seed_id: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    if merchant_id:
        # The merchant inventory reads one status at a time; the queue's statuses are read in turn, in order.
        inventory_rows: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for one_status in _audit_queue_statuses(status):
            inventory = await fetch_merchant_referral_inventory(merchant_id=merchant_id, status=one_status)
            for inv_row in inventory["rows"]:
                inv_id = str(inv_row.get("id") or "")
                if inv_id and inv_id not in seen_ids:
                    seen_ids.add(inv_id)
                    inventory_rows.append(inv_row)
        rows = filter_referral_inventory_rows(
            inventory_rows,
            q=q,
            attached=attached,
            domain=domain,
            market=market,
            seed_id=seed_id,
            limit=limit,
        )
    else:
        rows = await _fetch_external_seed_rows_for_audit(
            q=q,
            status=status,
            attached=attached,
            domain=domain,
            market=market,
            seed_id=seed_id,
            limit=limit,
        )

    results = [audit_external_seed_row(row) for row in rows]
    filtered_pairs = [
        (row, result)
        for row, result in zip(rows, results)
        if audit_result_matches_filters(
            result,
            severity=severity or "",
            anomaly_type=anomaly_type or "",
            # A draft awaits a verdict whether or not the machine audit flagged it, so `flagged_only` never
            # hides one (an explicit severity / anomaly filter still applies).
            flagged_only=bool(flagged_only) and _seed_status_of(row) != NEW_EMPLOYEE_SEED_STATUS,
        )
    ]

    items = [_build_external_seed_audit_response_item(row, current_user) for row, _ in filtered_pairs]
    items.sort(key=audit_item_sort_key)

    return {
        "status": "success",
        "summary": summarize_audit_results([result for _, result in filtered_pairs]),
        "meta": {
            "returned": len(items),
            "limit": limit,
            "filters": {
                "q": q,
                "attached": attached,
                "status": status,
                "merchant_id": merchant_id,
                "domain": domain,
                "market": market,
                "severity": severity,
                "anomaly_type": anomaly_type,
                "flagged_only": bool(flagged_only),
                "seed_id": seed_id,
            },
        },
        "items": items,
    }


@router.get("/external-seeds/{seed_id}/audit")
async def get_external_seed_audit(
    seed_id: str,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    rows = await _fetch_external_seed_rows_for_audit(
        q=None,
        status="active",
        attached=None,
        domain=None,
        market=None,
        seed_id=seed_id,
        limit=1,
    )
    if not rows:
        row = await database.fetch_one(
            "SELECT * FROM external_product_seeds WHERE id = :id",
            {"id": seed_id},
        )
        if not row:
            raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
        rows = [dict(row)]

    item = _build_external_seed_audit_response_item(rows[0], current_user)
    return {
        "status": "success",
        "item": item,
    }


class ExternalSeedAuditVerdictRequest(BaseModel):
    verdict: Literal["approve", "reject"]
    reason: Optional[str] = Field(default=None, max_length=500)
    review_version: Optional[str] = Field(default=None, min_length=64, max_length=64)


_SEED_REVIEW_TARGET_TYPE = "external_seed"
_SEED_REVIEW_ACTIONS = {"approve": "external_seed.review.approve", "reject": "external_seed.review.reject"}


@router.get("/external-seeds/{seed_id}/review-events")
async def list_external_seed_review_events(
    seed_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    current_user: dict = Depends(get_current_employee),
):
    """Read explicit audit-queue verdicts for this seed, newest first."""
    log = employee_audit_logs
    rows = await database.fetch_all(
        log.select().where(
            log.c.target_type == _SEED_REVIEW_TARGET_TYPE,
            log.c.target_id == seed_id,
            log.c.action.in_(tuple(_SEED_REVIEW_ACTIONS.values())),
        ).order_by(log.c.created_at.desc(), log.c.id.desc()).limit(limit)
    )
    return {
        "status": "success",
        "items": [
            {
                "id": row["id"],
                "actor_employee_id": row["actor_employee_id"],
                "action": row["action"],
                "reason": row["reason"],
                "before": _ensure_json_obj(row["before_json"]),
                "after": _ensure_json_obj(row["after_json"]),
                "created_at": _to_iso(row["created_at"]),
            }
            for row in rows
        ],
    }


async def _store_seed_review_event(
    *, before: Dict[str, Any], verdict: str, reason: Optional[str], actor: Dict[str, Any],
) -> None:
    """Persist the locked before/after pair in the verdict's transaction."""
    seed_id = str(before["id"])
    row = await database.fetch_one("SELECT * FROM external_product_seeds WHERE id = :id", {"id": seed_id})
    if row is None:
        raise RuntimeError("seed disappeared during audit verdict")
    after = dict(row)
    actor_ids = (_norm_text(actor.get(key)) for key in _ACTOR_ID_KEYS)
    actor_id = next((value for value in actor_ids if value and "@" not in value), None)
    await database.execute(
        employee_audit_logs.insert().values(
            actor_employee_id=actor_id,
            actor_email=actor.get("email"),
            action=_SEED_REVIEW_ACTIONS[verdict],
            target_type=_SEED_REVIEW_TARGET_TYPE,
            target_id=seed_id,
            reason=(reason or "").strip() or None,
            before_json={"status": _seed_status_of(before), "review_version": _seed_review_version(before)},
            after_json={"status": _seed_status_of(after), "review_version": _seed_review_version(after)},
        )
    )


def _audit_verdict_note(verdict: str, *, reviewer: str, reason: Optional[str]) -> str:
    """The trace a verdict leaves on the seed's notes: who decided what, and why when they said."""
    note = f" audit_{verdict}:{reviewer or 'unknown'}"
    cleaned = " ".join(str(reason or "").split())[:200]
    return f"{note} ({cleaned})" if cleaned else note


@router.post("/external-seeds/{seed_id}/audit-verdict")
async def record_external_seed_audit_verdict(
    seed_id: str,
    body: ExternalSeedAuditVerdictRequest,
    current_user: dict = Depends(get_current_employee),
):
    """The audit queue's verdict on a DRAFT (owner decision ED-2).

    * `approve` publishes the draft through `_publish_seed`, the same step as `PATCH status=active`: the
      destination lock, the 409 `SEED_ACTIVE_CONFLICT` check, the supersede of the destination's other live seeds
      in one transaction; then the seed is projected. A 409 changes nothing. Approving a seed that is already
      live is a no-op success.
      A REVISION draft whose live seed was taken down or replaced since is a 409 `REVISION_BASE_NOT_LIVE`.
    * `reject` keeps the draft a draft (not served, not projected) and records the verdict on its notes.

    Any other seed (disabled, paused, ...) is a 409 `SEED_NOT_A_DRAFT`: a verdict never brings a seed someone took
    down back to life, and a live seed is taken down with `PATCH status=disabled`.
    """
    await _ensure_external_seeds_table()
    row = await database.fetch_one("SELECT * FROM external_product_seeds WHERE id = :id", {"id": seed_id})
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    row = dict(row)
    current_status = _seed_status_of(row)
    verdict = body.verdict

    if verdict == "approve":
        # The role is the approver's whatever the seed's state; the creator check runs in `_publish_seed`.
        role = _normalize_actor_part(current_user.get("role"))
        if role not in SEED_PUBLISH_ROLES:
            raise HTTPException(
                status_code=403,
                detail={"error": "SEED_PUBLISH_ROLE_FORBIDDEN", "role": role or None, "seed_id": seed_id},
            )
    _require_seed_review_version(row, body.review_version)
    if verdict == "approve" and current_status == "active":
        return {"status": "success", "verdict": verdict, "seed_status": "active", "published": False, "projected": {}}
    if current_status != NEW_EMPLOYEE_SEED_STATUS:
        raise HTTPException(
            status_code=409,
            detail={"error": "SEED_NOT_A_DRAFT", "seed_status": current_status, "verdict": verdict},
        )

    note = _audit_verdict_note(verdict, reviewer=_employee_id_from_user(current_user), reason=body.reason)

    async def record_review() -> None:
        await _store_seed_review_event(before=row, verdict=verdict, reason=body.reason, actor=current_user)

    if verdict == "reject":
        await _write_seed_against_snapshot(
            row,
            "UPDATE external_product_seeds SET notes = COALESCE(notes, '') || :note, updated_at = NOW() "
            "WHERE id = :id",
            {"id": seed_id, "note": note},
            after_update=record_review,
        )
        return {
            "status": "success", "verdict": verdict, "seed_status": current_status, "published": False,
            "projected": {},
        }

    # The identity a PATCH publish would give it: the stored id, else the seed_data's, else the URL's.
    external_product_id = (
        row.get("external_product_id")
        or _ensure_json_obj(row.get("seed_data")).get("external_product_id")
        or _stable_external_product_id(row.get("canonical_url") or row.get("destination_url") or "")
    )
    await _publish_seed(
        seed_id=seed_id,
        market=row.get("market"),
        tool=row.get("tool"),
        external_product_id=external_product_id,
        destination_url=row.get("destination_url"),
        canonical_url=row.get("canonical_url"),
        update_sql=(
            "UPDATE external_product_seeds SET status = 'active', external_product_id = :external_product_id, "
            "notes = COALESCE(notes, '') || :note, updated_at = NOW() WHERE id = :id"
        ),
        update_values={"id": seed_id, "external_product_id": external_product_id, "note": note},
        actor=current_user,
        created_by=row.get("created_by_employee_id"),
        expected_version=_seed_review_version(row),
        revision_of=_ensure_json_obj(row.get("seed_data")).get(SEED_REVISION_OF_KEY),
        after_update=record_review,
    )
    # As a PATCH publish: projected; the price is vouched for only when the draft is a revision that moved it.
    projected = await _project_published_seed(
        seed_id, price_source=_published_price_source(_ensure_json_obj(row.get("seed_data")))
    )
    return {"status": "success", "verdict": verdict, "seed_status": "active", "published": True, "projected": projected}


@router.get("/external-seeds/{seed_id}/projection")
async def get_external_seed_projection(
    seed_id: str,
    review_version: str = Query(..., min_length=64, max_length=64),
    current_user: dict = Depends(get_current_employee),
):
    """Read back catalog coverage for the specific version the caller inspected."""
    from services.external_seed_projection_readback import read_external_seed_projection

    async with database.transaction():
        row = await _lock_seed_snapshot(seed_id, review_version)
        projection = await read_external_seed_projection(
            database, seed_id=seed_id, market=seed_row_market(row), seller_ref=row.get("seller_ref"),
            status=_seed_status_of(row), variants=_seed_variants(_ensure_json_obj(row.get("seed_data"))),
            destination_url=row.get("destination_url"),
        )
    return {"seed_id": seed_id, "review_version": review_version, "projection": projection}


class MachineSeedReviewRequest(BaseModel):
    request_id: uuid.UUID
    review_version: str = Field(..., pattern=r"^[0-9a-f]{64}$")

    class Config:
        extra = "forbid"


async def _machine_seed_reviewer(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_security),
) -> str:
    if os.getenv("EXTERNAL_SEED_MACHINE_REVIEW_ENABLED") != "true" or not _seed_publish_locks_enabled():
        raise HTTPException(status_code=404, detail="SEED_MACHINE_REVIEW_DISABLED")
    audience = (os.getenv("EXTERNAL_SEED_MACHINE_REVIEW_AUDIENCE") or "").strip()
    email = (os.getenv("EXTERNAL_SEED_MACHINE_REVIEW_SERVICE_ACCOUNT") or "").strip().lower()
    subject = (os.getenv("EXTERNAL_SEED_MACHINE_REVIEW_SERVICE_SUBJECT") or "").strip()
    if not audience or not email.endswith(".iam.gserviceaccount.com") or not subject.isascii() or not subject.isdigit():
        raise HTTPException(status_code=503, detail="SEED_MACHINE_REVIEW_UNCONFIGURED")
    if audience == gateway_oidc_auth.configured_audience() or email in gateway_oidc_auth.configured_service_accounts():
        raise HTTPException(status_code=503, detail="SEED_MACHINE_REVIEW_UNCONFIGURED")
    if not credentials:
        raise HTTPException(status_code=401, detail="SEED_MACHINE_REVIEW_IDENTITY_REQUIRED")
    try:
        principal = await asyncio.wait_for(
            run_in_threadpool(
                gateway_oidc_auth.verify_google_service_identity, credentials.credentials,
                audience=audience, allowed={email},
            ),
            timeout=gateway_oidc_auth.VERIFY_TIMEOUT_SECONDS,
        )
    except (gateway_oidc_auth._Refused, asyncio.TimeoutError):
        raise HTTPException(status_code=401, detail="SEED_MACHINE_REVIEW_IDENTITY_REQUIRED") from None
    if principal.get("sub") != subject:
        raise HTTPException(status_code=401, detail="SEED_MACHINE_REVIEW_IDENTITY_REQUIRED")
    return f"{email}:{subject}"


def _machine_review_replay(
    receipt: Optional[Dict[str, Any]], *, seed_id: str, review_version: str, reviewer_identity: str,
) -> Optional[Dict[str, Any]]:
    if receipt is None:
        return None
    if (receipt["seed_id"], receipt["review_version"], receipt["reviewer_identity"]) != (
        seed_id, review_version, reviewer_identity,
    ):
        raise HTTPException(status_code=409, detail="SEED_MACHINE_REVIEW_REQUEST_CONFLICT")
    return receipt


@router.post("/external-seeds/{seed_id}/machine-review")
async def run_external_seed_machine_review(
    seed_id: str,
    body: MachineSeedReviewRequest,
    reviewer_identity: str = Depends(_machine_seed_reviewer),
):
    from services import external_seed_review_pilot as pilot
    from services.external_seed_machine_review_ledger import load_machine_review, append_machine_review

    listing = pilot.machine_review_listing(seed_id)
    if not listing:
        raise HTTPException(status_code=404, detail="SEED_MACHINE_REVIEW_OUT_OF_SCOPE")
    request_id = str(body.request_id)
    replay_key = {"seed_id": seed_id, "review_version": body.review_version, "reviewer_identity": reviewer_identity}
    replay = _machine_review_replay(await load_machine_review(database, request_id), **replay_key)
    if replay:
        return replay
    raw = await database.fetch_one("SELECT * FROM external_product_seeds WHERE id = :id", {"id": seed_id})
    if not raw:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    row = dict(raw)
    _require_seed_review_version(row, body.review_version)
    if row.get("external_product_id") != _stable_external_product_id(listing.url) or not pilot.draft_matches_listing(
        row, _ensure_json_obj(row.get("seed_data")), listing,
    ):
        raise HTTPException(status_code=409, detail="SEED_MACHINE_REVIEW_SCOPE_CHANGED")

    # External calls happen before the write transaction. Receipts are produced on this server.
    try:
        evidence = await asyncio.wait_for(pilot.capture_shopify_evidence(listing), timeout=25)
    except asyncio.TimeoutError:
        evidence = {"reason": "storefront_read_timeout"}
    review = await pilot.adjudicate(seed_id, body.review_version, listing, evidence) if evidence.get("sources") else {}
    decision = {"evidence": evidence, "review": review.get("result"), "receipts": review.get("receipts", {})}
    evidence_digest = review.get("evidence_digest") or hashlib.sha256(
        json.dumps(evidence, sort_keys=True).encode(),
    ).hexdigest()
    destination_allowed = bool(review.get("eligible")) and await _is_domain_allowed(
        market="US", destination_url=listing.url,
    )

    async with database.transaction():
        await database.execute(
            "SELECT pg_advisory_xact_lock(hashtext(:lock_key))",
            {"lock_key": f"external_seed_machine_review|{request_id}"},
        )
        replay = _machine_review_replay(await load_machine_review(database, request_id), **replay_key)
        if replay:
            return replay
        await _lock_seed_publish_destination(market="US", tool="*", urls=listing.listing_urls)
        row = await _lock_seed_snapshot(seed_id, body.review_version)
        if not pilot.draft_matches_listing(row, _ensure_json_obj(row.get("seed_data")), listing):
            raise HTTPException(status_code=409, detail="SEED_MACHINE_REVIEW_SCOPE_CHANGED")

        reason = evidence.get("reason")
        if not reason and not review.get("eligible"):
            reason = "model_review_held"
        if not reason and not (
            timedelta(0) <= datetime.now(timezone.utc) - datetime.fromisoformat(evidence["captured_at"])
            <= pilot.EVIDENCE_MAX_AGE
        ):
            reason = "storefront_evidence_expired"
        if not reason and not destination_allowed:
            reason = "outbound_destination_not_allowed"
        if not reason:
            findings = audit_external_seed_row(row)["findings"]
            blockers = [finding["anomaly_type"] for finding in findings if finding.get("severity") in ("blocker", "review")]
            if blockers:
                decision["audit_finding_codes"] = blockers
                reason = "seed_rule_audit_held"
        if not reason:
            seller = await database.fetch_one(
                """
                SELECT merchant_id FROM catalog_merchants
                WHERE merchant_id = :id AND source_ref = :domain AND status = 'observed'
                FOR SHARE
                """,
                {"id": listing.seller_ref, "domain": listing.seller_host},
            )
            if seller is None:
                reason = "observed_seller_changed"
        if not reason:
            conflict = await database.fetch_one(
                """
                SELECT id FROM external_product_seeds
                WHERE status = 'active' AND id <> :id AND market = 'US' AND tool = '*'
                  AND (destination_url = ANY(CAST(:urls AS text[]))
                    OR canonical_url = ANY(CAST(:urls AS text[]))
                    OR external_product_id = ANY(CAST(:product_ids AS text[])))
                LIMIT 1
                """,
                {"id": seed_id, "urls": list(listing.listing_urls),
                 "product_ids": [_stable_external_product_id(url) for url in listing.listing_urls]},
            )
            if conflict is not None:
                reason = "active_seed_conflict"
        if not reason and listing is pilot.SCOPED_LISTING:
            native_id, gtin, *_ = listing.variants[0]
            duplicate = await database.fetch_val(
                """
                SELECT EXISTS (
                    SELECT 1 FROM catalog_skus s JOIN catalog_products p USING (product_key)
                    WHERE s.suppressed_at IS NULL AND p.suppressed_at IS NULL
                      AND (s.barcode = ANY(CAST(:barcodes AS text[]))
                        OR (s.merchant_id = :seller AND s.source_variant_id = :variant))
                )
                """,
                {"barcodes": [gtin.zfill(n) for n in (12, 13, 14)],
                 "seller": listing.seller_ref, "variant": native_id},
            )
            if duplicate:
                reason = "existing_catalog_variant_conflict"
        if not reason and (
            not listing.machine_activation_allowed
            or os.getenv("EXTERNAL_SEED_MACHINE_REVIEW_ACTIVATION_ENABLED") != "true"
        ):
            reason = "observe_only"
        if not reason and os.getenv("EXTERNAL_SEED_MACHINE_REVIEW_ACTIVATION_VERSION") != body.review_version:
            reason = "activation_version_not_pinned"
        if not reason:
            audit = employee_audit_logs
            prior_rejection = await database.fetch_one(
                audit.select().with_only_columns(audit.c.id).where(
                    audit.c.target_type == _SEED_REVIEW_TARGET_TYPE,
                    audit.c.target_id == seed_id,
                    audit.c.action == _SEED_REVIEW_ACTIONS["reject"],
                ).limit(1)
            )
            if prior_rejection is not None:
                reason = "employee_rejection_recorded"

        active_version = None
        if reason:
            decision["hold_reason"] = reason
        else:
            # The machine scope is one draft. A conflicting live seed is never superseded here.
            try:
                activated = await database.fetch_one(
                    """
                    UPDATE external_product_seeds
                    SET status = 'active', updated_at = NOW()
                    WHERE id = :id AND status = 'draft'
                    RETURNING *
                    """,
                    {"id": seed_id},
                )
            except Exception as exc:
                if _is_active_seed_unique_violation(exc):
                    raise HTTPException(status_code=409, detail="SEED_ACTIVE_CONFLICT") from exc
                raise
            if activated is None:
                raise HTTPException(status_code=409, detail="SEED_VERSION_CHANGED")
            active_version = _seed_review_version(dict(activated))
        receipt = await append_machine_review(
            database, request_id=request_id, **replay_key, policy_version=listing.policy_version,
            evidence_digest=evidence_digest, outcome="hold" if reason else "activated",
            decision=decision, active_review_version=active_version,
        )
    if active_version:
        await _project_published_seed(seed_id, price_source=None)
    return receipt


@router.post("/external-seeds/backfill-storefront")
async def backfill_storefront_external_seeds(
    body: BackfillStorefrontExternalSeedsRequest,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    merchant_id = str(body.merchant_id or "").strip()
    if not merchant_id:
        raise HTTPException(status_code=400, detail="MERCHANT_ID_REQUIRED")
    # Declared, never read off the storefront's prices (ADR-026 decision 1).
    market = _declared_seed_market(body.market)

    candidate_bundle = await _fetch_storefront_referral_seed_candidates(
        merchant_id=merchant_id,
        limit=body.limit,
        market=market,
    )
    candidates = list(candidate_bundle.get("candidates") or [])
    if body.dry_run:
        preview_items: List[Dict[str, Any]] = []
        for candidate in candidates[:20]:
            existing = await _existing_storefront_referral_seed(candidate)
            preview_items.append(
                {
                    "action": "preview",
                    # An existing seed keeps the market it is filed under (the real run never
                    # re-files it); only a new one takes the declared market.
                    "market": str(existing.get("market") or "") if existing else market,
                    "existing_seed_id": existing.get("id") if existing else None,
                    "attached_product_key": candidate.get("attached_product_key"),
                    "canonical_url": candidate.get("storefront_url"),
                    "title": candidate.get("title"),
                    "external_product_id": candidate.get("external_product_id"),
                }
            )
        return {
            "status": "success",
            "merchant_id": merchant_id,
            "market": candidate_bundle.get("market"),
            "primary_domain": candidate_bundle.get("primary_domain"),
            "matched_domains": candidate_bundle.get("matched_domains") or [],
            "dry_run": True,
            "candidate_count": len(candidates),
            "created": 0,
            "updated": 0,
            "skipped": 0,
            "items": preview_items,
        }

    employee_id = _employee_id_from_user(current_user)
    created = 0
    updated = 0
    skipped = 0
    # Of `created` / `updated`, the seeds that are drafts: stored, not served until approved (FIX_PLAN D-11), so the
    # portal can say "N drafts created" instead of letting a draft-only run look like a run that made nothing usable.
    created_as_draft = 0
    updated_as_draft = 0
    items: List[Dict[str, Any]] = []
    for candidate in candidates:
        result = await _upsert_storefront_referral_seed_candidate(
            candidate, employee_id=employee_id, created_by=_seed_creator_stamp(current_user)
        )
        items.append(result)
        action = str(result.get("action") or "")
        is_draft = _seed_status_of(result) == NEW_EMPLOYEE_SEED_STATUS
        if action == "created":
            created += 1
            created_as_draft += int(is_draft)
        elif action == "updated":
            updated += 1
            updated_as_draft += int(is_draft)
        else:
            skipped += 1

    return {
        "status": "success",
        "merchant_id": merchant_id,
        "market": candidate_bundle.get("market"),
        "primary_domain": candidate_bundle.get("primary_domain"),
        "matched_domains": candidate_bundle.get("matched_domains") or [],
        "dry_run": False,
        "candidate_count": len(candidates),
        "created": created,
        "created_as_draft": created_as_draft,
        "updated": updated,
        "updated_as_draft": updated_as_draft,
        "skipped": skipped,
        "items": items[:20],
    }


@router.get("/pci-kb-scope-reviews")
async def list_pci_kb_scope_reviews(
    q: Optional[str] = Query(default=None),
    brand: Optional[str] = Query(default=None),
    domain: Optional[str] = Query(default=None),
    review_priority: Optional[str] = Query(default=None),
    scope_reason: Optional[str] = Query(default=None),
    decision: Optional[str] = Query(default=None),
    unresolved_only: bool = Query(default=True),
    limit: int = Query(default=200, ge=1, le=500),
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    await _ensure_employee_pci_kb_scope_reviews_table()
    try:
        kb_rows = await asyncio.to_thread(fetch_pci_kb_rows_sync)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    seed_ids = list({extract_seed_id_from_sku_key(row.get("sku_key")) for row in kb_rows if extract_seed_id_from_sku_key(row.get("sku_key"))})
    seed_rows = await _fetch_external_seed_rows_by_ids(seed_ids)
    review_rows = await _fetch_employee_pci_kb_scope_review_rows()

    queue = build_queue_items(kb_rows, seed_rows, review_rows)
    filtered_items = filter_queue_items(
        queue["items"],
        q=q or "",
        brand=brand or "",
        domain=domain or "",
        review_priority=review_priority or "",
        scope_reason=scope_reason or "",
        decision=decision or "",
        unresolved_only=bool(unresolved_only),
    )[:limit]

    return {
        "status": "success",
        "summary": {
            **queue["summary"],
            **summarize_filtered_queue(filtered_items),
        },
        "meta": {
            "returned": len(filtered_items),
            "limit": limit,
            "filters": {
                "q": q,
                "brand": brand,
                "domain": domain,
                "review_priority": review_priority,
                "scope_reason": scope_reason,
                "decision": decision,
                "unresolved_only": bool(unresolved_only),
            },
        },
        "items": filtered_items,
    }


@router.patch("/pci-kb-scope-reviews/{sku_key:path}")
async def update_pci_kb_scope_review(
    sku_key: str,
    body: UpdatePciKbScopeReviewRequest,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    await _ensure_employee_pci_kb_scope_reviews_table()

    decision = str(body.decision or "").strip()
    allowed_decisions = {
        "keep_in_kb",
        "remove_from_kb",
        "needs_seed_rebuild",
        "needs_policy_review",
        "reopen",
    }
    if decision not in allowed_decisions:
        raise HTTPException(status_code=400, detail="INVALID_DECISION")

    try:
        kb_rows = await asyncio.to_thread(fetch_pci_kb_rows_sync)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    seed_ids = list({extract_seed_id_from_sku_key(row.get("sku_key")) for row in kb_rows if extract_seed_id_from_sku_key(row.get("sku_key"))})
    seed_rows = await _fetch_external_seed_rows_by_ids(seed_ids)
    review_rows = await _fetch_employee_pci_kb_scope_review_rows()
    queue = build_queue_items(kb_rows, seed_rows, review_rows)
    item = next((entry for entry in queue["items"] if str(entry.get("sku_key")) == sku_key), None)
    if not item and decision != "remove_from_kb":
        raise HTTPException(status_code=404, detail="PCI_KB_SCOPE_ITEM_NOT_FOUND")

    if decision == "reopen":
        await _delete_employee_pci_kb_scope_review_row(sku_key)
    else:
        if decision == "remove_from_kb":
            await asyncio.to_thread(delete_pci_kb_rows_sync, [sku_key])
        review_item = item or {
            "sku_key": sku_key,
            "external_seed_id": extract_seed_id_from_sku_key(sku_key),
            "brand": None,
            "product_name": None,
            "scope_decision": "review",
            "scope_reason": "manual_removed",
            "source_ref": None,
            "canonical_url": None,
            "market": None,
        }
        await _upsert_employee_pci_kb_scope_review_row(
            sku_key=sku_key,
            decision=decision,
            notes=body.notes,
            current_user=current_user,
            item=review_item,
        )

    return {
        "status": "success",
        "decision": decision,
        "resolved": REVIEW_DECISION_RESOLVED.get(decision, False),
        "sku_key": sku_key,
    }


@router.get("/external-seeds")
async def list_external_seeds(
    q: Optional[str] = Query(default=None),
    attached: Optional[bool] = Query(default=None),
    status: str = Query(default="active"),
    merchant_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    rows: List[Dict[str, Any]]
    if merchant_id:
        inventory = await fetch_merchant_referral_inventory(merchant_id=merchant_id, status=status)
        rows = filter_referral_inventory_rows(
            inventory["rows"],
            q=q,
            attached=attached,
            limit=limit,
        )
    else:
        where = ["status = :status"]
        values: Dict[str, Any] = {"status": status, "limit": limit}
        if attached is True:
            where.append("attached_product_key IS NOT NULL")
        elif attached is False:
            where.append("attached_product_key IS NULL")
        if q:
            q = q.strip()
            if q:
                values["q"] = q
                values["q_like"] = f"%{q}%"
                where.append(
                    "("
                    "destination_url ILIKE :q_like"
                    " OR canonical_url ILIKE :q_like"
                    " OR domain ILIKE :q_like"
                    " OR title ILIKE :q_like"
                    " OR id = :q"
                    " OR external_product_id = :q"
                    " OR seed_data->>'external_product_id' = :q"
                    " OR seed_data->>'product_id' = :q"
                    " OR seed_data->'product'->>'product_id' = :q"
                    " OR EXISTS ("
                    "   SELECT 1"
                    "   FROM jsonb_array_elements("
                    "     CASE"
                    "       WHEN jsonb_typeof(seed_data->'variants') = 'array' THEN seed_data->'variants'"
                    "       ELSE '[]'::jsonb"
                    "     END"
                    "   ) AS v"
                    "   WHERE (v->>'variant_id' = :q OR v->>'id' = :q OR v->>'sku' = :q)"
                    " )"
                    ")"
                )

        try:
            fetched_rows = await database.fetch_all(
                f"""
                SELECT
                  id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
                  destination_url, canonical_url, domain, title, image_url,
                  price_amount, price_currency, availability,
                  seed_data,
                  status, notes, created_by_employee_id,
                  attached_product_key, attached_variant_id,
                  created_at, updated_at
                FROM external_product_seeds
                WHERE {" AND ".join(where)}
                ORDER BY created_at DESC
                LIMIT :limit
                """,
                values,
            )
        except Exception:
            # Fallback for non-Postgres environments: drop JSONB variant/id filters.
            where_fallback = ["status = :status"]
            values_fallback: Dict[str, Any] = {"status": status, "limit": limit}
            if attached is True:
                where_fallback.append("attached_product_key IS NOT NULL")
            elif attached is False:
                where_fallback.append("attached_product_key IS NULL")
            if q:
                q2 = q.strip()
                if q2:
                    where_fallback.append(
                        "(destination_url ILIKE :q_like OR canonical_url ILIKE :q_like OR domain ILIKE :q_like OR title ILIKE :q_like)"
                    )
                    values_fallback["q_like"] = f"%{q2}%"

            fetched_rows = await database.fetch_all(
                f"""
                SELECT
                  id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
                  destination_url, canonical_url, domain, title, image_url,
                  price_amount, price_currency, availability,
                  seed_data,
                  status, notes, created_by_employee_id,
                  attached_product_key, attached_variant_id,
                  created_at, updated_at
                FROM external_product_seeds
                WHERE {" AND ".join(where_fallback)}
                ORDER BY created_at DESC
                LIMIT :limit
                """,
                values_fallback,
            )
        rows = [dict(row) for row in fetched_rows or []]
    items = []
    for r in rows:
        r = dict(r)
        seed_data = _ensure_json_obj(r.get("seed_data"))
        merchant_display_name = _seed_merchant_display_name(seed_data, r.get("domain"))
        external_product_id = (
            r.get("external_product_id")
            or seed_data.get("external_product_id")
            or _stable_external_product_id(r.get("canonical_url") or r.get("destination_url") or "")
        )
        items.append(
            {
                "id": r.get("id"),
                "external_product_id": external_product_id,
                "market": r.get("market"),
                "tool": r.get("tool"),
                "utm_template": r.get("utm_template") or seed_data.get("utm_template"),
                "partner_type": r.get("partner_type") or seed_data.get("partner_type"),
                "disclosure_text": r.get("disclosure_text") or seed_data.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT,
                "destination_url": r.get("destination_url"),
                "canonical_url": r.get("canonical_url"),
                "domain": r.get("domain"),
                "title": seed_data.get("title") or r.get("title"),
                "image_url": seed_data.get("image_url") or r.get("image_url"),
                "merchant_display_name": merchant_display_name,
                "price": _seed_primary_price(r, seed_data),
                "availability": seed_data.get("availability") or r.get("availability"),
                "product": {
                    "product_id": seed_data.get("product_id") or seed_data.get("product", {}).get("product_id"),
                    "brand": seed_data.get("brand") or seed_data.get("product", {}).get("brand"),
                    "category": seed_data.get("category") or seed_data.get("product", {}).get("category"),
                    "external_product_id": external_product_id,
                },
                "variants_count": len(_seed_variants(seed_data)),
                "status": r.get("status"),
                "notes": r.get("notes"),
                "created_by_employee_id": r.get("created_by_employee_id"),
                "attached_product_key": r.get("attached_product_key"),
                "attached_variant_id": r.get("attached_variant_id"),
                "created_at": r.get("created_at").isoformat() if r.get("created_at") else None,
                "updated_at": r.get("updated_at").isoformat() if r.get("updated_at") else None,
            }
        )
    return {"status": "success", "items": items}


@router.post("/external-seeds")
async def create_external_seed(
    body: CreateExternalSeedRequest,
    request: Request,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    market = _declared_seed_market(body.market)
    tool = _normalize_tool(body.tool)
    dest = _require_http_url(body.destination_url)

    employee_id = current_user.get("employee_id") or current_user.get("employeeId")
    attached_product_key = (body.attach_product_key or "").strip() or None
    attached_variant_id = (body.attach_variant_id or "").strip() or None
    if attached_variant_id == "∅":
        attached_variant_id = "∅"

    snapshot = None
    try:
        snapshot = await resolve_external_offer(market=market, url=dest, force_refresh=False)
    except Exception:
        snapshot = None

    # THE PAGE'S CANONICAL TAG IS A CLAIM, and creation used it three ways: as the stored served
    # URL, as the key that finds (and rewrites) an "existing" seed, and as the key that disables
    # other seeds. A fentybeauty shade page declares a SIBLING shade canonical, so creating the
    # `...-470` seed found the `...-340` seed, rewrote its destination and disabled the rest.
    # Only a canonical that is this destination is used (`_canonical_for_destination`); the
    # page's claim is still recorded in `snapshot.canonical_url`.
    page_canonical_url = getattr(snapshot, "canonical_url", None) if snapshot else None
    page_domain = getattr(snapshot, "domain", None) if snapshot else None
    canonical_url = _canonical_for_destination(dest, page_canonical_url)
    domain = page_domain if canonical_url == page_canonical_url else (urlparse(dest).hostname or None)
    snap_title = getattr(snapshot, "title", None) if snapshot else None
    snap_image_url = getattr(snapshot, "image_url", None) if snapshot else None
    snap_price_amount = getattr(snapshot, "price_amount", None) if snapshot else None
    snap_price_currency = getattr(snapshot, "price_currency", None) if snapshot else None
    snap_availability = getattr(snapshot, "availability", None) if snapshot else None
    snap_image_urls: list[str] = []
    snap_description: Optional[str] = None
    snap_variants: Optional[List[Dict[str, Any]]] = None
    content = _snapshot_evidence_content(None)
    evidence = getattr(snapshot, "evidence", None) if snapshot else None
    if isinstance(evidence, dict):
        content = _snapshot_evidence_content(evidence)
        snap_image_urls = content["image_urls"]
        snap_description = content["description"]
        snap_variants = seed_variants_from_evidence(evidence)

    match_url = canonical_url or dest
    # THE SEED THIS CREATION UPDATES IS ONE WHOSE OWN DESTINATION IS `dest`. A row can still
    # carry a poisoned canonical (another shade's URL, written by the old refresh) until
    # `reset_unreadable_canonical_urls.py` runs; matching on that canonical alone would rewrite
    # the other shade's seed. Candidates are found broadly, then kept only if their
    # `destination_url` is this destination (`_same_destination`).
    # A DRAFT for this destination is a candidate too, after every live one, so saving the same new seed
    # twice edits one draft instead of leaving two to publish.
    candidate_rows = await database.fetch_all(
        """
        SELECT *
        FROM external_product_seeds
        WHERE status IN ('active', :draft_status)
          AND market = :market
          AND tool = :tool
          AND (canonical_url IN (:match_url, :dest) OR destination_url IN (:match_url, :dest))
        ORDER BY (status = 'active') DESC, updated_at DESC, created_at DESC
        LIMIT 20
        """,
        {
            "market": market,
            "tool": tool,
            "match_url": match_url,
            "dest": dest,
            "draft_status": NEW_EMPLOYEE_SEED_STATUS,
        },
    )
    existing_row = next(
        (r for r in candidate_rows if _same_destination(dest, dict(r).get("destination_url"))),
        None,
    )

    # Merge: employee-provided fields override snapshot-derived values.
    title = (body.title or "").strip() or snap_title
    description = (body.description or "").strip() or snap_description
    # Where `description` came from, and SEO copy that may only fill an empty one (the owner 2026-10-15).
    description_origin = (
        SEED_DESCRIPTION_SOURCE_EMPLOYEE if (body.description or "").strip() else (content["description_source"] if snap_description else None)
    )
    fill_only_description = content["fill_only_description"]
    image_url = (body.image_url or "").strip() or snap_image_url
    if not image_url and body.image_urls:
        cleaned = [str(u).strip() for u in body.image_urls if isinstance(u, str) and str(u).strip()]
        cleaned = _dedupe_seed_image_urls(cleaned, limit=20)
        if cleaned:
            image_url = cleaned[0]
    if not image_url and snap_image_urls:
        image_url = snap_image_urls[0]
    price_amount = body.price_amount if body.price_amount is not None else snap_price_amount
    price_currency = (body.price_currency or "").strip() or snap_price_currency
    # A PAGE READ IN ANOTHER MARKET'S CURRENCY IS NOT THIS SEED'S PRICE. A store can geo-serve
    # another market's page to the crawler, so a seed created from a CAD read stored a CAD row
    # price. The rule is `foreign_seed_currencies` (region_pricing), shared with variant adoption
    # and the refresh: a served or acquisition market's currency only, and a re-created seed keeps
    # the storable currency it is already priced in. It never compares against `market`, which is
    # a read partition, not the seed's currency (ADR-026). On refusal neither the snapshot's amount
    # nor its currency is taken; a field the employee stated in the body stands (not validated, by
    # the owner's decision). A re-create then keeps the row's stored values (below); a new seed
    # leaves them NULL.
    existing_dict = dict(existing_row) if existing_row else {}
    snapshot_price_refused: Optional[Dict[str, Any]] = None
    refused_currencies = foreign_seed_currencies(
        [snap_price_currency],
        row=existing_dict.get("price_currency"),
        stored=_stated_variant_currencies(_seed_variants(_ensure_json_obj(existing_dict.get("seed_data")))),
    )
    if refused_currencies:
        if body.price_amount is None:
            price_amount = None
        if not (body.price_currency or "").strip():
            price_currency = None
        snapshot_price_refused = {
            "reason": "currency_not_storable_for_this_seed",
            "currencies": refused_currencies,
            "snapshot_price": {"amount": snap_price_amount, "currency": snap_price_currency},
        }
    # WHO WROTE THE TITLE (`_title_source_at_creation`), decided before the guard: only a title a person typed may
    # name the pricing node, and a body title that is the page's own name (the portal pre-fills it from the preview,
    # review P2-C) is the page's.
    existing_title_seed_data = _ensure_json_obj(existing_dict.get("seed_data"))
    existing_title = existing_title_seed_data.get("title") or existing_dict.get("title")
    body_title = (body.title or "").strip()
    title_from_row = bool(existing_row) and not body_title and not snap_title and bool(existing_title)
    page_identity = evidence.get("jsonld_identity") if isinstance(evidence, dict) else None
    title_source = _title_source_at_creation(
        body_title,
        # The page's own name: the snapshot's title (what the preview showed) and its pricing node's name.
        page_names=(snap_title, page_identity.get("name") if isinstance(page_identity, dict) else None),
        existing_seed_data=existing_title_seed_data,
        existing_title=existing_title,
        title_from_row=title_from_row,
        brands=(body.brand, existing_title_seed_data.get("brand"),
                page_identity.get("brand") if isinstance(page_identity, dict) else None),
    )
    typed_title: Optional[str] = None
    if title_source == SEED_TITLE_SOURCE_EMPLOYEE:
        typed_title = body_title or (str(existing_title).strip() if title_from_row else "") or None
    # A PAGE WITH SEVERAL PRICED PRODUCTS PRICES ITSELF AS WHICHEVER SCORED BEST, which on a bundle page was a
    # COMPONENT: served bundle cards were created at one component's price (2026-11-07). With
    # EXTERNAL_SEED_AMBIGUOUS_PRICE_GUARD `on`, a pricing node that does not name this seed's product
    # (`destination_liveness.ambiguous_price_decision`) gives the seed neither its price nor its variants (the snapshot
    # keeps no price either); a field the employee stated stands. `shadow` only logs the decision.
    # The body's variants, unless a refusal finds they are the page's (`_body_values_from_the_page`).
    body_variants = body.variants
    ambiguous_mode = destination_liveness.ambiguous_price_guard_mode()
    ambiguous_refused_at_create = False
    if ambiguous_mode != "off" and snapshot is not None and snapshot_price_refused is None:
        try:
            requested_for_guard: Optional[str] = _normalize_offer_url(str(dest))
        except ValueError:
            requested_for_guard = None
        try:
            decision = destination_liveness.ambiguous_price_decision(
                evidence=evidence,
                requested_url=requested_for_guard,
                # ONLY A TITLE A PERSON TYPED: `title` falls back to the page's, which is the pricing node's name, so
                # the node would name itself. With no typed title the page is decided by its urls alone.
                seed_title=typed_title,
                # As G4 does: the stated brand, else the one this seed already stores.
                seed_brand=(body.brand or "").strip()
                or _ensure_json_obj(existing_dict.get("seed_data")).get("brand")
                or None,
            ) if requested_for_guard else None
        except Exception:  # noqa: BLE001 - the guard must never cost a creation
            logger.warning("ambiguous-price guard raised at creation; priced as without it", exc_info=True)
            decision = None
        if decision is not None and decision.get("refusal"):
            # A PREFILLED PRICE OR VARIANT LIST IS THE PAGE'S, not the employee's (be#2764 review P2-E): the portal
            # copies the preview's, which on a bundle page are a component's price and the components.
            page_values = _body_values_from_the_page(
                body_price_amount=body.price_amount,
                body_price_currency=body.price_currency,
                body_variants=body.variants,
                page_price_amount=snap_price_amount,
                page_price_currency=snap_price_currency,
                evidence=evidence,
            )
            _log_ambiguous_price_at_create(ambiguous_mode, {
                **decision,
                "title_from": title_source if (body_title or snap_title or title_from_row) else "none",
                "page_values": page_values,
            })
            if ambiguous_mode == "on":
                ambiguous_refused_at_create = True
                # The AMOUNT is what is ambiguous, never the currency (the currency check above passed): an amount
                # the employee stated keeps the page's currency beside it, so no amount is stored without one.
                price_is_the_pages = "price" in page_values
                if body.price_amount is None or price_is_the_pages:
                    price_amount = None
                    if not (body.price_currency or "").strip() or price_is_the_pages:
                        price_currency = None
                if "variants" in page_values:
                    body_variants = None
                snapshot_price_refused = {
                    "reason": "ambiguous_product",
                    "refusal": decision.get("refusal"),
                    "priced_identities": decision.get("priced_identities"),
                    "snapshot_price": {"amount": snap_price_amount, "currency": snap_price_currency},
                    # Body values found to be the page's, and so not stored.
                    "body_values_from_the_page": page_values,
                }
                snap_price_amount = None
                snap_price_currency = None
                snap_variants = None
    availability = (body.availability or "").strip() or snap_availability
    utm_template = (body.utm_template or "").strip() or None
    partner_type = (body.partner_type or "").strip() or None
    disclosure_text = (body.disclosure_text or "").strip() or DEFAULT_DISCLOSURE_TEXT

    held_row = dict(existing_row) if existing_row else {}
    _refuse_unstorable_employee_variants(
        body_variants,
        stored_variants=_seed_variants(_ensure_json_obj(held_row.get("seed_data"))),
        row_currency=held_row.get("price_currency"),
    )
    variant_adoption_refused: Optional[Dict[str, Any]] = None

    if existing_row:
        row = dict(existing_row)
        seed_id = row.get("id")
        existing_seed_data = _ensure_json_obj(row.get("seed_data"))
        before_seed_data = copy.deepcopy(existing_seed_data)
        # `destination_url` is rewritten to `dest` below, so the canonical beside it has to be
        # `dest` too -- the row's old canonical is kept only when it still is.
        canonical_url = _canonical_for_destination(dest, page_canonical_url, row.get("canonical_url"))
        domain = domain or row.get("domain")

        title = title or existing_seed_data.get("title") or row.get("title")
        description = description or existing_seed_data.get("description")
        image_url = image_url or existing_seed_data.get("image_url") or row.get("image_url")
        if price_amount is None:
            price_amount = row.get("price_amount")
        if not price_currency:
            price_currency = row.get("price_currency")
        availability = availability or existing_seed_data.get("availability") or row.get("availability")
        utm_template = utm_template or row.get("utm_template") or existing_seed_data.get("utm_template")
        partner_type = partner_type or row.get("partner_type") or existing_seed_data.get("partner_type")
        disclosure_text = (
            disclosure_text
            or row.get("disclosure_text")
            or existing_seed_data.get("disclosure_text")
            or DEFAULT_DISCLOSURE_TEXT
        )

        attached_product_key = attached_product_key or row.get("attached_product_key")
        attached_variant_id = attached_variant_id or row.get("attached_variant_id")
        notes = body.notes if body.notes is not None else row.get("notes")
        market = market or row.get("market")
        tool = tool or row.get("tool")

        seed_data = copy.deepcopy(existing_seed_data)
        external_product_id = (
            row.get("external_product_id")
            or seed_data.get("external_product_id")
            or _stable_external_product_id(canonical_url or dest)
        )
        seed_data["external_product_id"] = external_product_id
        if body.merchant_display_name is not None:
            seed_data["merchant_display_name"] = (body.merchant_display_name or "").strip() or None
        if body.product_id is not None:
            seed_data["product_id"] = (body.product_id or "").strip() or None
        if body.brand is not None:
            seed_data["brand"] = (body.brand or "").strip() or None
        if body.category is not None:
            seed_data["category"] = (body.category or "").strip() or None
        seed_data["title"] = title
        seed_data[SEED_TITLE_SOURCE_KEY] = title_source
        if description and (
            description_origin == SEED_DESCRIPTION_SOURCE_EMPLOYEE
            or not str(seed_data.get("description") or "").strip()
            or _seed_description_is_upgradable(seed_data, content["meta_description"])
        ):
            seed_data["description"] = description
            seed_data[SEED_DESCRIPTION_SOURCE_KEY] = description_origin
        elif not str(seed_data.get("description") or "").strip() and fill_only_description:
            seed_data["description"] = fill_only_description
            seed_data[SEED_DESCRIPTION_SOURCE_KEY] = content["description_refused_source"]
        # (A read with no usable copy never wipes the seed's own description.)
        seed_data["image_url"] = image_url
        if body.image_urls is not None:
            cleaned = [str(u).strip() for u in body.image_urls if isinstance(u, str) and str(u).strip()]
            seed_data["image_urls"] = _dedupe_seed_image_urls(cleaned, limit=20)
            seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = SEED_IMAGE_URLS_SOURCE_EMPLOYEE
        elif snap_image_urls and seed_data.get(SEED_IMAGE_URLS_SOURCE_KEY) in (None, SEED_IMAGE_URLS_SOURCE_PAGE_READ):
            # As the refresh: never over a gallery another writer stamped.
            seed_data["image_urls"] = snap_image_urls
            seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = SEED_IMAGE_URLS_SOURCE_PAGE_READ
        seed_data["availability"] = availability
        seed_data["utm_template"] = utm_template
        seed_data["partner_type"] = partner_type
        seed_data["disclosure_text"] = disclosure_text
        seed_data["source"] = seed_data.get("source") or "employee_seed"
        seed_data.setdefault("snapshot", {})
        seed_data["snapshot"].update(
            {
                "canonical_url": page_canonical_url,
                "domain": page_domain,
                "title": snap_title,
                "image_url": snap_image_url,
                "image_urls": snap_image_urls,
                "price_amount": snap_price_amount,
                "price_currency": snap_price_currency,
                "availability": snap_availability,
            }
        )
        if ambiguous_refused_at_create:
            # A re-create keeps the row's stored price (it is the one this page cannot vouch for): the stamp an earlier
            # read left would vouch for it, so it goes, as the refresh's refusal does.
            seed_data["snapshot"].pop("extracted_at", None)
        if snap_description:
            seed_data["snapshot"]["description"] = snap_description
            seed_data["snapshot"].pop("description_refused_source", None)
        elif content["description_refused_source"]:
            # The page's only copy is SEO (or unknown) text: an older snapshot's SEO line must not
            # stay `snapshot.description`, which the gateway serves first (review of #2621).
            seed_data["snapshot"]["description"] = None
            seed_data["snapshot"]["description_refused_source"] = content["description_refused_source"]
        if body_variants is not None and body_variants:
            seed_data["variants"] = body_variants
        elif snap_variants and not _would_replace_selected_shopify_variant(seed_data, snap_variants):
            existing_variants = _seed_variants(seed_data)
            variant_adoption_refused = _variant_adoption_refusal(
                _foreign_variant_currencies(
                    existing=existing_variants, incoming=snap_variants, row_currency=row.get("price_currency")
                )
            )
            if variant_adoption_refused:
                pass
            elif _should_overwrite_seed_variants(existing=existing_variants, incoming=snap_variants, product_title=title):
                seed_data["variants"] = _adopt_seed_variants(existing=existing_variants, incoming=snap_variants)
            elif _read_heals_stored_currency(existing=existing_variants, incoming=snap_variants):
                seed_data["variants"] = _adopt_seed_variants(existing=existing_variants, incoming=snap_variants)
            elif not existing_variants:
                seed_data["variants"] = snap_variants

        match_url = canonical_url or dest
        update_values = {
            "id": seed_id,
            "external_product_id": external_product_id,
            "market": market,
            "tool": tool,
            "utm_template": utm_template,
            "partner_type": partner_type,
            "disclosure_text": disclosure_text,
            "destination_url": dest,
            "canonical_url": canonical_url,
            "domain": domain,
            "title": title,
            "image_url": image_url,
            "price_amount": price_amount,
            "price_currency": price_currency,
            "availability": availability,
            "seed_data": _seed_data_payload(seed_data),
            "notes": notes,
            "attached_product_key": attached_product_key,
            "attached_variant_id": attached_variant_id,
        }
        # A CONTENT EDIT (review P2-1/P2-2), as a PATCH: the re-creator becomes an author, and a LIVE seed is not
        # rewritten: the change is saved as a revision draft awaiting another reviewer's approval.
        recreate_stamp = _seed_creator_stamp(current_user)
        after_row = {**row, **{k: v for k, v in update_values.items() if k not in ("id", "seed_data")}}
        content_changed = _seed_content_changed(row, before_seed_data, after_row, seed_data)
        revision_of_live: Optional[str] = None
        if content_changed and _seed_status_of(row) == "active":
            revision_of_live = str(seed_id)
            seed_id = await _insert_seed_revision(
                live_row=row, values=update_values, seed_data=seed_data, created_by=recreate_stamp,
                price_edited=_seed_price_changed(row, before_seed_data, after_row, seed_data),
            )
            seed_status = NEW_EMPLOYEE_SEED_STATUS
        else:
            seed_status = _seed_status_of(row)
            authors_clause = ""
            if content_changed:
                update_values["created_by_employee_id"] = _merge_seed_authors(
                    row.get("created_by_employee_id"), recreate_stamp
                )
                authors_clause = f"\n                    {_AUTHORS_SET_CLAUSE},"

            async def supersede_live_duplicates() -> None:
                await database.execute(
                    """
                    UPDATE external_product_seeds
                    SET status = 'disabled',
                        notes = COALESCE(notes, '') || :note,
                        updated_at = NOW()
                    WHERE id <> :id
                      AND status = 'active'
                      AND market = :market
                      AND tool = :tool
                      -- Only match this destination, even if a different listing shares a canonical.
                      AND destination_url IN (:match_url, :dest)
                    """,
                    {"id": seed_id, "market": market, "tool": tool, "match_url": match_url,
                     "dest": dest, "note": f" superseded_by:{seed_id}"},
                )

            # Superseding peers requires the same destination lock as publication.
            # Hold it through the snapshot check, update and supersede.
            supersedes = seed_status == "active"
            await _write_seed_against_snapshot(
                row,
                f"""
                UPDATE external_product_seeds
                SET external_product_id = :external_product_id,
                    market = :market,
                    tool = :tool,
                    utm_template = :utm_template,
                    partner_type = :partner_type,
                    disclosure_text = :disclosure_text,
                    destination_url = :destination_url,
                    canonical_url = :canonical_url,
                    domain = :domain,
                    title = :title,
                    image_url = :image_url,
                    price_amount = :price_amount,
                    price_currency = :price_currency,
                    availability = :availability,
                    seed_data = :seed_data,
                    notes = :notes,{authors_clause}
                    attached_product_key = :attached_product_key,
                    attached_variant_id = :attached_variant_id,
                    updated_at = NOW()
                WHERE id = :id
                """,
                update_values,
                publish_urls=(match_url, dest) if supersedes else None,
                after_update=supersede_live_duplicates if supersedes else None,
            )
    else:
        revision_of_live = None
        seed_id = _seed_id()
        seed_status = NEW_EMPLOYEE_SEED_STATUS
        external_product_id = _stable_external_product_id(match_url)
        if snap_variants and not body_variants:
            variant_adoption_refused = _variant_adoption_refusal(
                _foreign_variant_currencies(existing=[], incoming=snap_variants, row_currency=None)
            )
        seed_data: Dict[str, Any] = {
            "external_product_id": external_product_id,
            "merchant_display_name": (body.merchant_display_name or "").strip() or None,
            "product_id": (body.product_id or "").strip() or None,
            "brand": (body.brand or "").strip() or None,
            "category": (body.category or "").strip() or None,
            "title": title,
            SEED_TITLE_SOURCE_KEY: title_source,
            "description": description or fill_only_description,
            **(
                {SEED_DESCRIPTION_SOURCE_KEY: description_origin if description else content["description_refused_source"]}
                if (description or fill_only_description)
                else {}
            ),
            "image_url": image_url,
            "image_urls": [str(u).strip() for u in (body.image_urls or []) if isinstance(u, str) and str(u).strip()]
            if body.image_urls is not None
            else snap_image_urls,
            **(
                {SEED_IMAGE_URLS_SOURCE_KEY: SEED_IMAGE_URLS_SOURCE_EMPLOYEE}
                if body.image_urls is not None
                else ({SEED_IMAGE_URLS_SOURCE_KEY: SEED_IMAGE_URLS_SOURCE_PAGE_READ} if snap_image_urls else {})
            ),
            "availability": availability,
            "variants": body_variants or ([] if variant_adoption_refused else (snap_variants or [])),
            "utm_template": utm_template,
            "partner_type": partner_type,
            "disclosure_text": disclosure_text,
            "source": "employee_seed",
            "snapshot": {
                "canonical_url": page_canonical_url,
                "domain": page_domain,
                "title": snap_title,
                "description": snap_description,
                "image_url": snap_image_url,
                "image_urls": snap_image_urls,
                "price_amount": snap_price_amount,
                "price_currency": snap_price_currency,
                "availability": snap_availability,
            },
        }

        # ADR-009 D3: derive the seller-of-record for this employee-created seed.
        # SELF when it attaches to the merchant's own store (attached_product_key
        # owns the destination); CROSS to an observed seller otherwise. NULL only
        # if unmintable (logged loudly) — never assumed 'self'.
        seller_ref, seed_kind = await _derive_seed_seller_columns(
            attached_product_key=attached_product_key,
            brand=(body.brand or "").strip() or None,
            destination=domain or dest,
            source_system="employee_seed",
        )
        await _execute_seed_data_stmt(
            """
            INSERT INTO external_product_seeds (
              id, external_product_id, market, tool, utm_template, partner_type, disclosure_text,
              destination_url, canonical_url, domain, title, image_url,
              price_amount, price_currency, availability,
              seed_data,
              status, notes, created_by_employee_id, attached_product_key, attached_variant_id,
              seller_ref, seed_kind
            ) VALUES (
              :id, :external_product_id, :market, :tool, :utm_template, :partner_type, :disclosure_text,
              :destination_url, :canonical_url, :domain, :title, :image_url,
              :price_amount, :price_currency, :availability,
              :seed_data,
              :status, :notes, :created_by_employee_id, :attached_product_key, :attached_variant_id,
              :seller_ref, :seed_kind
            )
            """,
            {
                "id": seed_id,
                "status": seed_status,
                "external_product_id": external_product_id,
                "market": market,
                "tool": tool,
                "utm_template": utm_template,
                "partner_type": partner_type,
                "disclosure_text": disclosure_text,
                "destination_url": dest,
                "canonical_url": canonical_url,
                "domain": domain,
                "title": title,
                "image_url": image_url,
                "price_amount": price_amount,
                "price_currency": price_currency,
                "availability": availability,
                "seed_data": _seed_data_payload(seed_data),
                "notes": body.notes,
                # Who created it (a stable identity): the self-approval check reads it, and no update rewrites it.
                "created_by_employee_id": _seed_creator_stamp(current_user),
                "attached_product_key": attached_product_key,
                "attached_variant_id": attached_variant_id,
                "seller_ref": seller_ref,
                "seed_kind": seed_kind,
            },
        )

    redirect_url = await _make_redirect_url(
        request=request,
        market=market,
        tool=tool,
        destination_url=canonical_url or dest,
        utm_template=utm_template,
        ctx={
            "seedId": seed_id,
            **({"productKey": attached_product_key} if attached_product_key else {}),
            **({"variantId": attached_variant_id} if attached_variant_id else {}),
        },
    )

    return {
        "status": "success",
        "seed": {
            "id": seed_id,
            # A new seed is a draft and is not served until it is published (NEW_EMPLOYEE_SEED_STATUS).
            "status": seed_status,
            # Set when this re-create changed a LIVE seed: the change is this draft, the live seed is untouched.
            "revision_of": revision_of_live,
            "external_product_id": seed_data.get("external_product_id"),
            "market": market,
            "tool": tool,
            "utm_template": utm_template,
            "partner_type": partner_type,
            "disclosure_text": disclosure_text,
            "destination_url": dest,
            "canonical_url": canonical_url or dest,
            "domain": domain,
            "title": title,
            "image_url": image_url,
            "merchant_display_name": _seed_merchant_display_name(seed_data, domain),
            "price": {"amount": price_amount, "currency": price_currency},
            "availability": availability,
            "notes": notes if existing_row else body.notes,
            "attached_product_key": attached_product_key,
            "attached_variant_id": attached_variant_id,
            "product": {
                "external_product_id": seed_data.get("external_product_id"),
                "product_id": seed_data.get("product_id"),
                "brand": seed_data.get("brand"),
                "category": seed_data.get("category"),
            },
            "variants": _seed_variants(seed_data),
        },
        "snapshot_price_refused": snapshot_price_refused,
        "action": {"type": "redirect", "redirect_url": redirect_url, "disclosure_text": disclosure_text},
        # The page's variants, when they were priced in a currency this seed may not store.
        "variant_adoption_refused": variant_adoption_refused,
    }


@router.post("/external-seeds/hard-delete-by-domain")
async def hard_delete_external_seeds_by_domain(
    body: HardDeleteExternalSeedsByDomainRequest,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    where_clause, where_values, normalized_domain = _build_external_seed_domain_where_clause(
        raw_domain=body.domain,
        include_subdomains=bool(body.include_subdomains),
    )

    count_row = await database.fetch_one(
        f"SELECT COUNT(*) AS n FROM external_product_seeds WHERE {where_clause}",
        where_values,
    )
    match_count = int((dict(count_row) if count_row else {}).get("n") or 0)

    sample_rows = await database.fetch_all(
        f"""
        SELECT id, external_product_id, status, domain, title, destination_url, canonical_url
        FROM external_product_seeds
        WHERE {where_clause}
        ORDER BY created_at DESC
        LIMIT :sample_limit
        """,
        {**where_values, "sample_limit": int(body.sample_limit)},
    )
    sample = [dict(row) for row in sample_rows]

    if body.dry_run or match_count <= 0:
        return {
            "status": "success",
            "domain": normalized_domain,
            "dry_run": bool(body.dry_run),
            "match_count": match_count,
            "deleted_count": 0,
            "sample": sample,
        }

    deleted_rows = await database.fetch_all(
        f"""
        DELETE FROM external_product_seeds
        WHERE {where_clause}
        RETURNING id, external_product_id, status, domain, title, destination_url, canonical_url
        """,
        where_values,
    )
    deleted = [dict(row) for row in deleted_rows]

    return {
        "status": "success",
        "domain": normalized_domain,
        "dry_run": False,
        "match_count": match_count,
        "deleted_count": len(deleted),
        "deleted_ids": [str(row.get("id")) for row in deleted if row.get("id")],
        "sample": deleted[: min(len(deleted), int(body.sample_limit))],
    }


@router.get("/external-seeds/{seed_id}")
async def get_external_seed(
    seed_id: str,
    request: Request,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    row = await database.fetch_one(
        "SELECT * FROM external_product_seeds WHERE id = :id",
        {"id": seed_id},
    )
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    row = dict(row)
    seed_data = _ensure_json_obj(row.get("seed_data"))
    external_product_id = (
        row.get("external_product_id")
        or seed_data.get("external_product_id")
        or _stable_external_product_id(row.get("canonical_url") or row.get("destination_url") or "")
    )
    redirect_url, redirect_refused = await _redirect_url_or_market_refusal(
        request=request,
        market=row.get("market"),
        tool=row.get("tool"),
        destination_url=row.get("canonical_url") or row.get("destination_url"),
        utm_template=row.get("utm_template") or seed_data.get("utm_template"),
        ctx={
            "seedId": row.get("id"),
            **({"productKey": row.get("attached_product_key")} if row.get("attached_product_key") else {}),
            **({"variantId": row.get("attached_variant_id")} if row.get("attached_variant_id") else {}),
        },
    )
    disclosure_text = row.get("disclosure_text") or seed_data.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT
    return {
        "status": "success",
        "seed": {
            "id": row.get("id"),
            "external_product_id": external_product_id,
            "market": row.get("market"),
            "tool": row.get("tool"),
            "utm_template": row.get("utm_template") or seed_data.get("utm_template"),
            "partner_type": row.get("partner_type") or seed_data.get("partner_type"),
            "disclosure_text": disclosure_text,
            "destination_url": row.get("destination_url"),
            "canonical_url": row.get("canonical_url"),
            "domain": row.get("domain"),
            "title": seed_data.get("title") or row.get("title"),
            "image_url": seed_data.get("image_url") or row.get("image_url"),
            "merchant_display_name": _seed_merchant_display_name(seed_data, row.get("domain")),
            "price": _seed_primary_price(row, seed_data),
            "availability": seed_data.get("availability") or row.get("availability"),
            "status": row.get("status"),
            "notes": row.get("notes"),
            "attached_product_key": row.get("attached_product_key"),
            "attached_variant_id": row.get("attached_variant_id"),
            "created_at": row.get("created_at").isoformat() if row.get("created_at") else None,
            "updated_at": row.get("updated_at").isoformat() if row.get("updated_at") else None,
            "seed_data": seed_data,
            "variants": _seed_variants(seed_data),
            "variants_count": len(_seed_variants(seed_data)),
            "product": {
                "external_product_id": external_product_id,
                "product_id": seed_data.get("product_id") or seed_data.get("product", {}).get("product_id"),
                "brand": seed_data.get("brand") or seed_data.get("product", {}).get("brand"),
                "category": seed_data.get("category") or seed_data.get("product", {}).get("category"),
            },
            # May this viewer publish it? The editor disables `active` when not (their role, or their own seed).
            "publish_permission": _seed_publish_permission(row, current_user),
            "review_version": _seed_review_version(row),
            # A revision draft names the live seed it replaces once approved.
            "revision_of": seed_data.get(SEED_REVISION_OF_KEY),
        },
        "action": {"type": "redirect", "redirect_url": redirect_url, "disclosure_text": disclosure_text, **_redirect_refused_fields(redirect_refused)},
    }


@router.delete("/external-seeds/{seed_id}")
async def delete_external_seed(
    seed_id: str,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    row = await database.fetch_one(
        """
        SELECT id, external_product_id, status, domain, title, destination_url, canonical_url
        FROM external_product_seeds
        WHERE id = :id
        """,
        {"id": seed_id},
    )
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")

    deleted_rows = await database.fetch_all(
        """
        DELETE FROM external_product_seeds
        WHERE id = :id
        RETURNING id, external_product_id, status, domain, title, destination_url, canonical_url
        """,
        {"id": seed_id},
    )
    deleted = [dict(item) for item in deleted_rows]
    if not deleted:
        deleted = [dict(row)]

    return {
        "status": "success",
        "deleted_count": len(deleted),
        "deleted_ids": [str(item.get("id")) for item in deleted if item.get("id")],
        "items": deleted,
    }


@router.patch("/external-seeds/{seed_id}")
async def update_external_seed(
    seed_id: str,
    body: UpdateExternalSeedRequest,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    row = await database.fetch_one("SELECT * FROM external_product_seeds WHERE id = :id", {"id": seed_id})
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    row = dict(row)
    _require_seed_review_version(row, body.review_version)
    seed_data = copy.deepcopy(_ensure_json_obj(row.get("seed_data")))
    external_product_id = (
        row.get("external_product_id")
        or seed_data.get("external_product_id")
        or _stable_external_product_id(row.get("canonical_url") or row.get("destination_url") or "")
    )
    seed_data["external_product_id"] = seed_data.get("external_product_id") or external_product_id
    seed_data.setdefault("snapshot", {})
    # What the seed showed before this save (the edits below mutate `seed_data` in place).
    before_seed_data = copy.deepcopy(seed_data)

    if body.title is not None:
        # A TITLE IS TYPED ONLY WHEN THE PATCH CHANGES IT (review P2-B): both portal editors re-send the stored title
        # on every save, whatever field was edited, so a re-sent title (`_same_title`) keeps the row's stamp, or its
        # lack of one. "Stored" is either copy the editor may have loaded: the column or `seed_data.title` (a refresh
        # fills only the latter). An empty title clears the stamp.
        if not str(body.title).strip():
            seed_data.pop(SEED_TITLE_SOURCE_KEY, None)
        elif not any(
            # A brand cut from, or added to, the stored title is not a change either (be#2764 review P3-B).
            _same_title_but_brand(body.title, stored, (body.brand, seed_data.get("brand")))
            for stored in (row.get("title"), seed_data.get("title"))
        ):
            seed_data[SEED_TITLE_SOURCE_KEY] = SEED_TITLE_SOURCE_EMPLOYEE
        seed_data["title"] = body.title
        seed_data["snapshot"]["title"] = body.title
    if body.description is not None:
        seed_data["description"] = body.description
        seed_data["snapshot"]["description"] = body.description
        _set_manual_seed_description_override(seed_data, body.description)
    if body.image_url is not None:
        seed_data["image_url"] = body.image_url
        seed_data["snapshot"]["image_url"] = body.image_url
    gallery_source = body.image_urls_source or SEED_IMAGE_URLS_SOURCE_EMPLOYEE
    if body.image_urls is not None and not (
        gallery_source == SEED_IMAGE_URLS_SOURCE_PAGE_READ
        and seed_data.get(SEED_IMAGE_URLS_SOURCE_KEY) not in (None, SEED_IMAGE_URLS_SOURCE_PAGE_READ)
    ):
        cleaned = [str(u).strip() for u in body.image_urls if isinstance(u, str) and str(u).strip()]
        deduped = _dedupe_seed_image_urls(cleaned, limit=20)
        seed_data["image_urls"] = deduped
        seed_data["snapshot"]["image_urls"] = deduped
        seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = gallery_source
        if body.image_url is None and deduped:
            seed_data["image_url"] = deduped[0]
    if body.availability is not None:
        seed_data["availability"] = body.availability
    if body.product_id is not None:
        seed_data["product_id"] = body.product_id
    if body.brand is not None:
        seed_data["brand"] = body.brand
    if body.category is not None:
        seed_data["category"] = body.category
    if body.variants is not None:
        _refuse_unstorable_employee_variants(
            body.variants, stored_variants=_seed_variants(seed_data), row_currency=row.get("price_currency")
        )
        seed_data["variants"] = body.variants
    if body.utm_template is not None:
        seed_data["utm_template"] = (body.utm_template or "").strip() or None
    if body.partner_type is not None:
        seed_data["partner_type"] = (body.partner_type or "").strip() or None
    if body.disclosure_text is not None:
        seed_data["disclosure_text"] = (body.disclosure_text or "").strip() or DEFAULT_DISCLOSURE_TEXT

    updates: Dict[str, Any] = {"id": seed_id}
    set_clauses: List[str] = []

    if external_product_id:
        updates["external_product_id"] = external_product_id
        set_clauses.append("external_product_id = :external_product_id")

    # Only a market CHANGE is guarded: the editors send the stored market back with every save, and
    # a seed already filed under a market the guard refuses (pre-registry rows) must stay editable.
    if body.market is not None and market_registry.normalize_market(body.market) != market_registry.normalize_market(row.get("market")):
        updates["market"] = _declared_seed_market(body.market)
        set_clauses.append("market = :market")
    if body.tool is not None:
        updates["tool"] = _normalize_tool(body.tool)
        set_clauses.append("tool = :tool")
    next_destination_url = row.get("destination_url")
    next_canonical_url = row.get("canonical_url")
    if body.destination_url is not None:
        next_destination_url = _require_http_url(body.destination_url)
        updates["destination_url"] = next_destination_url
        set_clauses.append("destination_url = :destination_url")
        seed_data["destination_url"] = next_destination_url
        seed_data["snapshot"]["destination_url"] = next_destination_url
    if body.canonical_url is not None:
        next_canonical_url = _require_http_url(body.canonical_url) if str(body.canonical_url).strip() else None
        updates["canonical_url"] = next_canonical_url
        set_clauses.append("canonical_url = :canonical_url")
        seed_data["canonical_url"] = next_canonical_url
        seed_data["snapshot"]["canonical_url"] = next_canonical_url
    if body.destination_url is not None or body.canonical_url is not None:
        next_url_for_domain = next_canonical_url or next_destination_url
        try:
            updates["domain"] = (urlparse(next_url_for_domain or "").hostname or "").lower() or None
        except Exception:
            updates["domain"] = None
        set_clauses.append("domain = :domain")
    if body.notes is not None:
        updates["notes"] = body.notes
        set_clauses.append("notes = :notes")
    current_status = _seed_status_of(row)
    if body.status is not None:
        updates["status"] = _settable_seed_status(body.status, current=current_status)
        set_clauses.append("status = :status")
    if body.merchant_display_name is not None:
        seed_data["merchant_display_name"] = (body.merchant_display_name or "").strip() or None
    if body.utm_template is not None:
        updates["utm_template"] = (body.utm_template or "").strip() or None
        set_clauses.append("utm_template = :utm_template")
    if body.partner_type is not None:
        updates["partner_type"] = (body.partner_type or "").strip() or None
        set_clauses.append("partner_type = :partner_type")
    if body.disclosure_text is not None:
        updates["disclosure_text"] = (body.disclosure_text or "").strip() or DEFAULT_DISCLOSURE_TEXT
        set_clauses.append("disclosure_text = :disclosure_text")

    # Compatibility: keep summary columns in sync for existing list views.
    if body.title is not None:
        updates["title"] = body.title
        set_clauses.append("title = :title")
    if body.image_url is not None:
        updates["image_url"] = body.image_url
        set_clauses.append("image_url = :image_url")
    elif body.image_urls is not None:
        deduped = seed_data.get("image_urls")
        if isinstance(deduped, list) and deduped:
            updates["image_url"] = str(deduped[0]).strip()
            set_clauses.append("image_url = :image_url")
    if body.price_amount is not None:
        updates["price_amount"] = body.price_amount
        set_clauses.append("price_amount = :price_amount")
    if body.price_currency is not None:
        updates["price_currency"] = body.price_currency
        set_clauses.append("price_currency = :price_currency")
    if body.availability is not None:
        updates["availability"] = body.availability
        set_clauses.append("availability = :availability")

    # A CONTENT EDIT (review P2-1/P2-2): this save changes what the seed shows a buyer. The editor becomes one of the
    # seed's authors, who may not publish or approve it; and a LIVE seed is never edited in place: the edit is saved
    # as a revision draft that needs another reviewer's approval.
    after_row = {**row, **{k: v for k, v in updates.items() if k not in ("id", "seed_data")}}
    content_changed = _seed_content_changed(row, before_seed_data, after_row, seed_data)
    editor_stamp = _seed_creator_stamp(current_user)
    authors = _merge_seed_authors(row.get("created_by_employee_id"), editor_stamp) if content_changed else (
        row.get("created_by_employee_id"))
    if content_changed and current_status == "active" and updates.get("status", current_status) == "active":
        revision_id = await _insert_seed_revision(
            live_row=row, values=updates, seed_data=seed_data, created_by=editor_stamp,
            price_edited=_seed_price_changed(row, before_seed_data, after_row, seed_data),
        )
        return {
            "status": "success",
            "projected": {},
            "revision": {"seed_id": revision_id, "seed_status": NEW_EMPLOYEE_SEED_STATUS, "revision_of": seed_id},
        }
    if content_changed:
        updates["created_by_employee_id"] = authors
        set_clauses.append(_AUTHORS_SET_CLAUSE)

    updates["seed_data"] = _seed_data_payload(seed_data)
    set_clauses.append("seed_data = :seed_data")
    set_clauses.append("updated_at = NOW()")

    final_status = updates.get("status", current_status)
    # PUBLISH: a seed that was not served becomes served, through `_publish_seed`, the one publish step (the
    # destination lock, the 409 conflict check and the supersede, in one transaction with this UPDATE).
    publishing = final_status == "active" and current_status != "active"
    update_sql = f"UPDATE external_product_seeds SET {', '.join(set_clauses)} WHERE id = :id"
    if publishing:
        await _publish_seed(
            seed_id=seed_id,
            market=updates.get("market", row.get("market")),
            tool=updates.get("tool", row.get("tool")),
            external_product_id=updates.get("external_product_id") or row.get("external_product_id"),
            destination_url=next_destination_url,
            canonical_url=next_canonical_url,
            update_sql=update_sql,
            update_values=updates,
            actor=current_user,
            # The authors AFTER this save: an editor who publishes in the same save is refused.
            created_by=authors,
            expected_version=_seed_review_version(row),
            revision_of=seed_data.get(SEED_REVISION_OF_KEY),
        )
    else:
        await _write_seed_against_snapshot(row, update_sql, updates)

    # An employee price edit has to reach the BUYER's surfaces, not just the seed.
    # `_refresh_external_seed_by_id` already projects after a re-read; this manual
    # edit path wrote external_product_seeds and stopped, so a corrected price sat
    # in the seed while catalog_offers -- which the PDP and the serving gate read --
    # kept the old one. Same split-brain, different door.
    #
    # Best-effort and post-write, exactly like the refresh path: the projection is
    # a mirror, and failing to mirror must never fail the authorized edit the
    # employee just made.
    projected: Dict[str, int] = {}
    # THE PRICE IS THE EMPLOYEE'S ONLY WHEN THIS EDIT CHANGED IT. An availability-only edit still
    # projects (the mirror offer carries availability), but must not let the attached lane stamp
    # the seed's unverified price onto the canonical's listing rows as fresh.
    row_dict = dict(row)
    price_edited = (
        "price_amount" in updates
        and _as_price(updates["price_amount"]) != _as_price(row_dict.get("price_amount"))
    ) or (
        "price_currency" in updates
        and str(updates["price_currency"] or "").strip().upper()
        != str(row_dict.get("price_currency") or "").strip().upper()
    )
    # ONLY A SERVED SEED PROJECTS. A draft (or any non-active seed) is not served, so its price must not
    # reach the canonical's live offers; publishing projects it, with no price vouching unless this same
    # save edited the price.
    if final_status == "active" and (
        publishing or any(k in updates for k in ("price_amount", "price_currency", "availability"))
    ):
        projected = await _project_published_seed(
            seed_id,
            price_source=_published_price_source(seed_data) if publishing else ("employee_edit" if price_edited else None),
        )

    return {"status": "success", "projected": projected}


# ONE RULE, in services/seed_served_url (the enrichment agent's seed upsert uses it too).
_destination_key = seed_served_url.destination_key
_same_destination = seed_served_url.same_destination


def _read_the_served_product(
    row: Dict[str, Any], dest: Optional[str], observed: Dict[str, Any]
) -> Tuple[Optional["destination_liveness.DestinationObservation"], bool]:
    """(observation, did this fetch actually read the product page we serve?)

    ONE RULE for the refresh and for anything that previews it
    (`scripts/ops/refresh_seeds_with_unverified_variants.py --simulate`). The preview used to
    fetch `canonical_url` and skip this check, so it reported writes the refresh then refused
    (eyurs, fenty) -- a preview that disagrees with the thing it previews is worse than none.

    `status_code is not None` ALONE IS NOT A READING, and three separate cases prove it:
      * `from_cache` -- `_fetch_html` stamps `observed` BEFORE returning, so a failure after
        the response (extractor, snapshot upsert, post-write re-read) hands back the CACHED
        row with `status_code` set. `resolve_external_offer` now says so explicitly.
      * `final_url` -- a 301 onto a collection, or onto a DIFFERENT product handle, answers
        200 for a page that is not the one we serve. Only the verdict looks at where the
        request ended; `_same_destination` compares two STORED urls and cannot see it.
      * `bot_challenged` -- a cf-mitigated 200 is `unverifiable`, and the liveness writer
        already refuses to stamp `destination_checked_at` for it. Anything claiming parity
        with that column has to refuse for the same reason.
    """
    observation = None
    if observed.get("status_code") is not None and _same_destination(
        dest, destination_liveness.destination_of(row)
    ):
        observation = destination_liveness.classify_destination(
            requested_url=str(dest),
            status_code=int(observed["status_code"]),
            final_url=observed.get("final_url"),
            bot_challenged=bool(observed.get("bot_challenged")),
        )
    read = (
        observation is not None
        and observation.verdict == destination_liveness.VERDICT_LIVE
        and not observed.get("from_cache")
    )
    return observation, read


def _snapshot_price_facts(
    amount: Any, currency: Any, availability: Any, *, read: bool
) -> Dict[str, Any]:
    """The price and stock a refresh writes into `seed_data.snapshot`: the fetched ones on a read of
    the served product, nothing otherwise, so the stored copies stand. They are the same claim as the
    `price_amount` / `price_currency` / `availability` columns and follow the same rule."""
    if not read:
        return {}
    return {"price_amount": amount, "price_currency": currency, "availability": availability}


_canonical_for_destination = seed_served_url.canonical_for_destination


def _next_served_canonical(
    row: Dict[str, Any],
    dest: Optional[str],
    observed_canonical: Optional[str],
    observed_domain: Optional[str],
    *,
    read_the_served_product: bool,
) -> Tuple[Optional[str], Optional[str]]:
    """The (canonical_url, domain) a refresh may store: the page's canonical, or what is stored.

    `canonical_url` IS THE SERVED URL (`destination_of` reads it first), so writing it decides
    which page every later refresh, liveness sweep and readiness gate looks at. The refresh used
    to write the page's self-declared canonical on EVERY attempt -- including cache fallbacks
    that read nothing -- and a canonical tag is the store's claim, not ours: fentybeauty's shade
    pages name a sibling shade (`...-470` -> `...-340`), pourri.com moved hosts, a US seed gets
    a `/fr-fr/` canonical. Once stored, `_same_destination(dest, served)` fails and the row can
    never be re-read. Measured 2026-09-26 over 21,664 active seeds: 581 canonicals name a
    different product handle (fentybeauty 501), 524 the same handle on another host / locale /
    query.

    So the page's canonical is taken ONLY when this fetch read the served product AND it is
    still the same destination as the seed's `destination_url` (`_same_destination`: host case
    and one leading `www.` forgiven, nothing else). That keeps the invariant every later
    refresh needs -- the served URL is readable from `destination_url` -- by construction.
    Otherwise the stored pair stands. `snapshot.canonical_url` still records what the page said.
    """
    stored = (row.get("canonical_url"), row.get("domain"))
    if not read_the_served_product or not observed_canonical:
        return stored
    if not _same_destination(dest, observed_canonical):
        return stored
    return observed_canonical, (observed_domain or row.get("domain"))


# A price reading that we actually STORED. `unavailable` means we read no price at all, and
# each `skipped_*` means we read something and REFUSED it (a 0-price broken-offer shape, an
# amount with no currency, a currency that disagrees with the stored one). In every refused
# case the row keeps its PREVIOUS amount, so the number we quote was not re-read and must not
# be described as freshly extracted. `unchanged` counts: we read the page and it still says
# what we store.
_PRICE_STATUSES_THAT_RE_READ_THE_STORED_PRICE = frozenset({"applied", "filled", "unchanged"})

# "unknown" is the producer's way of saying it saw nothing (see the availability note in
# `_refresh_external_seed_by_id`); it is not an observation and never overwrites a known state.
_NO_AVAILABILITY_OBSERVATION = frozenset({"", "unknown"})
# The refresh's availability statuses that mean the page STATED its stock this run (see the refresh's
# availability block): what the attached offer lane may carry onto the listing's offer row.
_AVAILABILITY_STATUSES_THAT_READ_A_STATEMENT = frozenset({"filled", "applied", "unchanged"})


def _as_price(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    # NaN survives float() and then defeats every comparison downstream: `nan != prev`
    # is True but `abs(nan - prev) >= 0.005` is False, so it would be written to a
    # DOUBLE PRECISION column and reported "unchanged". Treat it as no reading.
    return parsed if math.isfinite(parsed) else None


def _seed_variant_key(variant: Dict[str, Any]) -> str:
    """The id the serving builders key a stored variant by (agent_api/_build_external_seed_product)."""
    return str(variant.get("variant_id") or variant.get("id") or variant.get("sku") or "").strip()


# THE EXTRACTOR'S INVENTED ID FOR AN OFFER THAT HAS NONE (`_offer_variants_from_node`:
# `f"offer_{idx + 1}"`). It is a POSITION, and seeds adopted from sku-less pages store it, so
# matching on it pairs "the first offer on today's page" with "the first variant stored months
# ago": a page now listing one id-less offer at 32 would rewrite a stored `offer_1` 30ml at 20
# to 32 / in stock (review of #2340). A read offer keyed by one is never indexed for matching
# in `_reconcile_seed_variants_with_read`; a match needs the id on both sides, so that one
# exclusion also covers a stored `offer_N`.
_POSITIONAL_OFFER_ID = re.compile(r"^offer_\d+$")


def _seed_variant_identifiers(variant: Dict[str, Any]) -> List[str]:
    """Every id a stored variant is known by, for matching against what a page listed.

    WIDER than `_seed_variant_key` ON PURPOSE. The builders key a variant by `variant_id`
    (a Shopify numeric id on most enrichment rows); the page's JSON-LD offer is keyed by
    `_offer_variants_from_node`, which prefers `sku`, then productID/mpn/gtin13. Measured
    2026-09-25: 3,700 of 3,728 stored multi-variant entries carry a `sku`, and matching on it
    alone re-reads 383 of the 777 fresh multi-variant rows the variant-id match missed
    (perfumania, bluemercury, holiholic). Each is still an exact equality on an identifier the
    merchant issued, never a title or a position (see `_POSITIONAL_OFFER_ID`).
    """
    out: List[str] = []
    for key in ("variant_id", "id", "sku", "sku_id", "barcode", "gtin13", "mpn"):
        raw = variant.get(key)
        if raw is None or isinstance(raw, (dict, list, bool)):
            continue
        text = str(raw).strip()
        if text and text.lower() != "none" and text not in out:
            out.append(text)
    return out


def _read_variant_link(read_variant: Dict[str, Any]) -> Optional[str]:
    """The Shopify variant a READ variant's offer links to, if the extractor read one.

    A Shopify storefront's JSON-LD names a size offer only by `@id`
    "/products/<handle>?variant=<digits>#offer", so its key is that string, while the
    retailer-ingest drain stores the merchant's numeric variant id; the extractor reads the digits
    into `offer_shopify_variant_id` (`services/external_offers_service._offer_shopify_variant_id`,
    only off a link to the page's own product). Matching on them is still exact equality on a
    merchant-issued id. The link joins the MATCH only: the native-id guards in the reconcile still
    see the read variant's key alone, so a digit-shaped `sku` beside a link is not "two ids".
    """
    linked = str(read_variant.get("offer_shopify_variant_id") or "").strip()
    return linked or None


def _variant_id_spellings(raw: Any) -> List[str]:
    """The canonical spellings of ONE variant id: the `?variant=` digits a link-shaped id names
    (`url_named_variant_id`; "" for a selling-plan link) and the bare digits of a `gid://` id
    (`canonical_variant_id`). Empty for anything else -- a SKU or a barcode has no other spelling.

    A LINK'S `?variant=` IS ITS SPELLING ONLY WHEN IT CANNOT BE ANOTHER STORE'S (delta review of
    #2634). The link a seed stores is either relative -- the JSON-LD `@id` "/products/h?variant=N#offer"
    of the seed's own page, so its own store -- or absolute, possibly on another host (a related
    product, a marketplace copy); and the reconcile does not know the seed's host. So an absolute
    link's digits count only when they have Shopify-variant length (8+ digits, like
    `_native_refresh_variant_ids`): Shopify variant ids are global database ids, so a value that
    long names one variant whatever host carries it, while a short `?variant=1001` on
    other-store.com would match a SKU "1001" on this page by coincidence.
    """
    from services.handover_variant_identity import canonical_variant_id, url_named_variant_id

    text = str(raw or "").strip()
    named = url_named_variant_id(text)
    relative = text.startswith("/") and not text.startswith("//")
    if named and not relative and len(named) < 8:
        named = ""
    out: List[str] = []
    for spelled in (named, canonical_variant_id(text)):
        if spelled and spelled != text and spelled not in out:
            out.append(spelled)
    return out


def _seed_variant_match_ids(variant: Dict[str, Any]) -> List[str]:
    """`_seed_variant_identifiers` plus each one's canonical spellings (`_variant_id_spellings`).

    Review of #2634. A stored list keyed by the JSON-LD `@id` link
    ("/products/h?variant=111#offer") never met a read keyed by the bare digits "111" -- what the
    extractor keys a url-only offer by, and what a fold of the two keeps -- so it was never re-read
    again, nor was a list a repair re-keyed to the `@id` spelling. Each spelling is still an exact
    id the stored entry names, and the reconcile's ambiguity rules apply to the union: a stored
    entry whose spellings name two read offers names neither.
    """
    out = list(_seed_variant_identifiers(variant))
    for ident in list(out):
        for spelled in _variant_id_spellings(ident):
            if spelled not in out:
                out.append(spelled)
    return out


def _read_variant_bridges(read_variant: Dict[str, Any]) -> List[str]:
    """Every id OTHER than its key that a read variant can be matched on: its link
    (`_read_variant_link`), the `sku` the extractor keeps beside a folded entry's key, and the bare
    digits of a `gid://` key. NOT the `?variant=` a link-shaped key spells: the extractor marks a
    link's variant only when the link is on the page's OWN product (`offer_shopify_variant_id`),
    and a `?variant=` on another product's link must not match. The `barcode` is a separate
    bridge (`_read_variant_barcode`).

    Review of #2634. The extractor keeps ONE entry for a variant the page lists twice (by its
    link, and by a node carrying its SKU), keyed by the link. A seed adopted from an older read
    stores the SKU as the variant's id, and matching on the key alone stopped re-reading it. Like
    the link, these only FILL A GAP the keys leave, under the same uniqueness rules: still exact
    equality on an identifier the page states.
    """
    out: List[str] = []
    from services.outbound_links_service import extract_shopify_numeric_variant_id

    key = _seed_variant_key(read_variant)
    gid_digits = extract_shopify_numeric_variant_id(key)
    for raw in (_read_variant_link(read_variant), read_variant.get("sku"), gid_digits if gid_digits != key else None):
        if raw is None or isinstance(raw, (dict, list, bool)):
            continue
        text = str(raw).strip()
        if text and text not in out:
            out.append(text)
    return out


def _read_variant_barcode(read_variant: Dict[str, Any]) -> Optional[str]:
    """The barcode the extractor keeps on a read variant (it is no longer ever the key), which a
    seed adopted from an older read may store as the variant's id."""
    raw = read_variant.get("barcode")
    text = str(raw).strip() if raw is not None and not isinstance(raw, (dict, list, bool)) else ""
    return text or None


def _titles_agree(stored: Dict[str, Any], read: Dict[str, Any], product_title: Optional[str]) -> bool:
    """May a BARCODE bridge pair these two? A barcode is not unique across a store's shades (a
    shared barcode is a merchant's data error, but a common one): a stored shade missing from the
    read must not take its sibling's price and stock through it. They agree when either title is
    empty or just the product's name, or both name the same thing. Review of #2634."""
    def norm(value: Any) -> str:
        return " ".join(str(value or "").split()).casefold()

    a, b, product = norm(stored.get("title")), norm(read.get("title")), norm(product_title)
    return not a or not b or a == b or (bool(product) and product in (a, b))


def _canonical_native_variant_ids(variant: Dict[str, Any]) -> set:
    """`_native_refresh_variant_ids` plus the `?variant=` a link-shaped id names: the reconcile's
    "is this the same native variant" checks must not miss a stored `@id` spelling of one."""
    from services.handover_variant_identity import url_named_variant_id

    out = set(_native_refresh_variant_ids(variant))
    for key in ("variant_id", "id", "shopify_variant_id"):
        named = url_named_variant_id(variant.get(key))
        if named:
            out.add(named)
    return out


def _seed_variant_stored_price(variant: Dict[str, Any]) -> Any:
    """The price the serving builders read off a stored variant, same precedence."""
    for key in ("price_amount", "price", "amount", "value", "list_price"):
        raw = variant.get(key)
        if raw not in (None, ""):
            return raw
    return None


def _native_refresh_variant_ids(variant: Dict[str, Any]) -> set:
    """Numeric Shopify variant IDs, excluding numeric barcodes and other identifiers."""
    return {
        match.group(1)
        for key in ("variant_id", "id", "shopify_variant_id")
        if (match := re.fullmatch(r"(?:gid://shopify/ProductVariant/)?([0-9]{8,})",
                                 str(variant.get(key) or "").strip()))
    }


_MISSING = object()


def _census_prices(census: Dict[str, Any]) -> set:
    return {
        round(float(p), 2)
        for p in list(census.get("exact_prices") or []) + list(census.get("data_attr_exact_prices") or [])
        if _as_price(p) is not None
    }


def _census_states(census: Dict[str, Any]) -> set:
    return {
        normalize_availability(a)
        for a in list(census.get("availabilities") or []) + list(census.get("data_attr_availabilities") or [])
    }


def _page_names_one_value(census: Dict[str, Any]) -> bool:
    """Did the page list at most one distinct offer, in either variant source?

    Only meaningful behind `census_ok` in the reconcile, which has already refused a census
    that is aggregate, truncated, or hid data-attribute duplicates.
    """
    return max(int(census.get("offers") or 0), int(census.get("data_attr_skus") or 0)) <= 1


def _read_offer_money(rv: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """A read offer's own amount (rounded to cents) and stated currency; None where it states none."""
    amount = _as_price(rv.get("price_amount"))
    cur = str(rv.get("price_currency") or rv.get("currency") or "").strip().upper() or None
    return (round(amount, 2) if amount is not None else None, cur)


def _read_offer_money_disagrees(a: Tuple[Optional[float], Optional[str]], b: Tuple[Optional[float], Optional[str]]) -> bool:
    """Two listings of one variant contradict when both state an amount, or both a currency, that differ.
    A listing that states nothing does not contradict one that does."""
    return (a[0] is not None and b[0] is not None and a[0] != b[0]) or (a[1] is not None and b[1] is not None and a[1] != b[1])


def _pair_stored_variants_with_read(
    stored: List[Dict[str, Any]], read_variants: List[Dict[str, Any]], product_title: Optional[str]
) -> Tuple[List[Optional[int]], Dict[int, int], set]:
    """Which read offer each stored variant re-reads: the pairing of `_reconcile_seed_variants_with_read`,
    shared with the catalogue lane's big-move guard so both judge the same pairs.

    Returns (`claims`: per stored variant, the position of its read offer or None; `claimants`: per read
    position, how many stored variants name it; `read_barcodes`: the ids the page states as barcodes).
    """
    read_by_id: Dict[str, List[int]] = {}
    read_by_link: Dict[str, List[int]] = {}
    read_by_barcode: Dict[str, List[int]] = {}
    for pos, rv in enumerate(read_variants):
        key = _seed_variant_key(rv)
        if key and not _POSITIONAL_OFFER_ID.match(key):
            read_by_id.setdefault(key, []).append(pos)
        for bridge in _read_variant_bridges(rv):
            read_by_link.setdefault(bridge, []).append(pos)
        barcode = _read_variant_barcode(rv)
        if barcode:
            read_by_barcode.setdefault(barcode, []).append(pos)
    # An id the page itself states as a BARCODE is not a native variant id, wherever a stored
    # variant carries it (a seed adopted from an older read stores it as `variant_id`).
    read_barcodes = {str(rv["barcode"]).strip() for rv in read_variants if rv.get("barcode")}

    # Which read offer each stored variant names, through ANY of its own identifiers. A read
    # offer two stored variants both claim is ambiguous for both.
    claims: List[Optional[int]] = []
    claimants: Dict[int, int] = {}
    for v in stored:
        named = {
            read_by_id[i][0]
            for i in _seed_variant_match_ids(v)
            if len(read_by_id.get(i) or []) == 1
        }
        pos = next(iter(named)) if len(named) == 1 else None
        claims.append(pos)
        if pos is not None:
            claimants[pos] = claimants.get(pos, 0) + 1
    # THE OFFER'S LINK ONLY FILLS A GAP the keys leave: a stored variant none of whose ids is any
    # read key, matched to an offer no stored variant claimed by key. So a link can add a re-read
    # and never take one away. Prod census 2026-10-14: pages listing one variant twice -- once
    # by its link, once with the variant id as `sku` -- matched on the `sku` before; indexing the
    # link beside the keys made that id two offers and dropped the re-read.
    key_claimed = set(claimants)
    for idx, v in enumerate(stored):
        ids = _seed_variant_match_ids(v)
        if claims[idx] is not None or any(i in read_by_id for i in ids):
            continue
        named = {
            read_by_link[i][0]
            for i in ids
            if len(read_by_link.get(i) or []) == 1 and read_by_link[i][0] not in key_claimed
        } | {
            read_by_barcode[i][0]
            for i in ids
            if len(read_by_barcode.get(i) or []) == 1 and read_by_barcode[i][0] not in key_claimed
            and _titles_agree(v, read_variants[read_by_barcode[i][0]], product_title)
        }
        if len(named) == 1:
            claims[idx] = pos = next(iter(named))
            claimants[pos] = claimants.get(pos, 0) + 1
    # A PAGE THAT PRICES ONE VARIANT TWICE, AND DISAGREES WITH ITSELF, RE-READ NOTHING FOR IT (review
    # of #2631). The prod shape above -- V50 by its link and by `sku=V50` -- usually repeats one price;
    # when the two say 85 and 70, taking the key's 70 and stamping the seed fresh vouches for a price
    # the page itself disputes. Before the link filled the siblings' gaps that was masked (they stayed
    # not re-read, so the stamp popped). Agreeing listings keep the match.
    for idx, v in enumerate(stored):
        pos = claims[idx]
        if pos is None:
            continue
        mine = _read_offer_money(read_variants[pos])
        if any(
            other != pos and _read_offer_money_disagrees(mine, _read_offer_money(read_variants[other]))
            for i in _seed_variant_match_ids(v)
            for other in (read_by_link.get(i) or []) + (read_by_barcode.get(i) or [])
        ):
            claims[idx] = None
    return claims, claimants, read_barcodes


def _reconcile_seed_variants_with_read(
    stored: List[Dict[str, Any]],
    read: List[Dict[str, Any]],
    *,
    product_amount: Optional[float],
    product_currency: Optional[str],
    product_availability: Optional[str],
    census: Optional[Dict[str, Any]],
    refused_currencies: Iterable[str] = (),
    product_title: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Write what this refresh re-read into the STORED variants the builders serve.

    THE BUG THIS CLOSES. The refresh corrected the `price_amount`/`availability` columns and
    stamped `snapshot.extracted_at`, but the serving builders price and stock every offer from
    the stored variants -- which the refresh left alone. Prod 2026-09-25: eyurs Round Lab
    sunscreen re-crawled to 17.0/in_stock, served 16.0/out-of-stock with `price_trusted: true`.

    READ WHAT THE EXTRACTOR EMITS, NOT WHAT A PAGE CONTAINS. `_extract_jsonld_variants` keeps
    the first offer per id and drops the rest, and an AggregateOffer arrives as one `offer_1`
    at `lowPrice`; the product-level price is `offers[0]` or `lowPrice`. A first version of this
    function guarded against duplicate ids and sibling sizes on the list it was handed, where
    neither can appear, and rewrote a 50ml stored at 32 to the 30ml's 20 (review of #2340). The
    extractor now marks each read variant (`price_exact`, `offer_aggregate`, `id_collided`) and
    hands a `census` of the distinct offers; this function trusts nothing those do not vouch for.

    WHAT COUNTS AS A RE-READ of a stored variant, and nothing else does:
      * an UNAMBIGUOUS identifier match (see `_seed_variant_identifiers`; failing any key
        match, the offer's link, `_read_variant_link`: one read variant carries the id, no
        other stored variant claims it, and the extractor saw no other offer under that id) to
        an offer that is not an AggregateOffer. Its price is taken only when
        it is that offer's own `price` (not a range bound), positive, finite, and in a
        currency the offer itself states that matches the variant's; its stock whenever the
        page stated one;
      * or, when the seed stores exactly ONE variant, the product-level values the caller
        re-read this run (`product_amount` is None unless the column price was re-read), when
        the census shows they cannot belong to another variant: one distinct offer, or every
        distinct offer agrees, with no range and nothing truncated.
    No inference from a shared price: "every shade was 34 and the page says 35" does not say
    what the other shades cost.

    Returns (new variant list, report). The input list is not mutated. `not_re_read` lists
    only variants that carry something the builders serve as a fact (a price, or an explicit
    availability); a bare variant with neither inherits the product values and needs no read.
    `replaced` records every field this call changed, before and after, per variant, so an
    overwrite can be undone.
    """
    from utils.crawled_price import parse_crawled_price, decimal_hint_from_currency

    read_variants = [rv for rv in (read or []) if isinstance(rv, dict)] if isinstance(census, dict) else []
    read_native = set().union(*(_canonical_native_variant_ids(rv) for rv in read_variants)) if read_variants else set()
    read_currencies = {str(rv[k]).strip().upper() for rv in read_variants
                       for k in ("price_currency", "currency") if rv.get(k)}
    claims, claimants, read_barcodes = _pair_stored_variants_with_read(stored, read_variants, product_title)

    product_cur = (str(product_currency or "").strip().upper() or None)
    refused = {str(c).strip().upper() for c in refused_currencies or () if c}
    single = len(stored) == 1
    # `plans_only`: every offer the page listed was a subscription plan, so `offers` is 0 and the
    # product price is og:price -- some variant's -- not a value the page vouches is the only one.
    # `orphan_plan_variants`: a dropped plan named a variant no remaining offer names, so the page
    # sells more than its remaining offers; "one offer left" no longer means "one value".
    census_ok = isinstance(census, dict) and not (
        census.get("aggregate") or census.get("truncated") or census.get("data_attr_duplicate_ids")
        or census.get("plans_only") or census.get("orphan_plan_variants")
    )
    single_takes_price = (
        single
        and product_amount is not None
        and census_ok
        and bool(census.get("product_price_exact"))
        and not census.get("inexact")
        and (_page_names_one_value(census) or _census_prices(census) == {round(product_amount, 2)})
    )
    single_takes_availability = (
        single
        and bool(product_availability)
        and census_ok
        and (
            _page_names_one_value(census)
            or _census_states(census) <= {normalize_availability(product_availability)}
        )
    )

    out: List[Dict[str, Any]] = []
    not_re_read: List[str] = []
    replaced: List[Dict[str, Any]] = []
    re_read = 0
    for idx, original in enumerate(stored):
        v = dict(original)
        variant_currency = str(v.get("price_currency") or v.get("currency") or product_cur or "")
        stored_raw = _seed_variant_stored_price(v)
        stored_amount = parse_crawled_price(
            stored_raw, currency=variant_currency,
            decimal_hint=decimal_hint_from_currency(variant_currency),
        ).amount
        stored_avail = str(v.get("availability") or "").strip()
        carries_price = stored_raw not in (None, "")
        serves_a_fact = carries_price or stored_avail.lower() not in _NO_AVAILABILITY_OBSERVATION
        stored_cur = (
            str(v.get("price_currency") or v.get("currency") or "").strip().upper() or product_cur
        )
        # An agreeing product price cannot override an explicit different native variant ID.
        # Normalize Shopify numeric/GID aliases; merchant SKU codes may still bridge a stored
        # numeric ID through the existing identifier match or the single-product fallback.
        stored_native = _canonical_native_variant_ids(v) - read_barcodes
        fallback_identity_ok = len(stored_native) <= 1 and not (
            stored_native and read_native and read_native != stored_native
        )
        stored_codes = {str(v[k]).strip() for k in ("sku", "sku_id") if v.get(k)}
        read_codes = {_seed_variant_key(rv) for rv in read_variants
                      if _seed_variant_key(rv) and not _POSITIONAL_OFFER_ID.match(_seed_variant_key(rv))
                      and not _native_refresh_variant_ids(rv)}
        # A SKU the extractor kept beside a folded entry's link key is a code the page states too.
        read_codes |= {str(rv["sku"]).strip() for rv in read_variants if rv.get("sku")}
        if stored_codes and read_codes and not stored_codes.intersection(read_codes):
            fallback_identity_ok = False
        stored_currencies = {str(v[k]).strip().upper() for k in ("price_currency", "currency") if v.get(k)}
        fallback_currency_ok = (
            (not stored_currencies or stored_currencies == {product_cur})
            and (not read_currencies or read_currencies == {product_cur})
        )

        new_amount: Optional[float] = None
        new_cur: Optional[str] = None
        new_avail: Optional[str] = None
        pos = claims[idx]
        if pos is not None and claimants.get(pos) == 1:
            rv = read_variants[pos]
            rv_native = _canonical_native_variant_ids(rv)
            per_variant = (
                not rv.get("id_collided") and not rv.get("offer_aggregate")
                and len(stored_native) <= 1 and len(rv_native) <= 1
                and not (stored_native and rv_native and stored_native != rv_native)
            )
            amount = _as_price(rv.get("price_amount"))
            # The offer's OWN currency, never a fallback. The product-level currency reaching
            # this function is the column's (`resolve_external_offer` fabricated USD when the
            # page stated none; it no longer does), so inheriting it would read "3600" off a geo-served page as
            # $3,600 -- seen in the #2340 spot-check against a JPY-served sigmabeauty page.
            cur = str(rv.get("price_currency") or "").strip().upper() or None
            if (
                per_variant
                and rv.get("price_exact") is True
                and amount is not None
                and amount > 0
                and cur
                and len(stored_currencies) <= 1
                and {str(rv[k]).strip().upper() for k in ("price_currency", "currency") if rv.get(k)} == {cur}
                and (stored_cur is None or cur == stored_cur)
            ):
                new_amount, new_cur = amount, cur
            avail = str(rv.get("availability") or "").strip()
            if per_variant and avail.lower() not in _NO_AVAILABILITY_OBSERVATION:
                new_avail = avail
        if single_takes_price and fallback_identity_ok and fallback_currency_ok and new_amount is None:
            new_amount, new_cur = product_amount, product_cur
        if single_takes_availability and fallback_identity_ok and new_avail is None:
            new_avail = product_availability
        # A price in a currency the refresh's gate refused is not taken, whichever arm read it: a
        # stored variant that states no currency would otherwise take the read's CAD.
        if new_amount is not None and str(new_cur or "").strip().upper() in refused:
            new_amount, new_cur = None, None

        before = dict(v)
        if new_amount is not None:
            # Every stored copy of the price moves together. `price` sits beside `price_amount`
            # on most enrichment rows and `external_seed_audit` falls back to it; a corrected
            # `price_amount` next to a stale `price` hands a reader the contradiction back.
            v["price_amount"] = new_amount
            if "price" in v:
                v["price"] = new_amount
            if new_cur:
                v["price_currency"] = new_cur
                if "currency" in v:
                    v["currency"] = new_cur
        if new_avail is not None:
            v["availability"] = new_avail
            # Same for stock: the boolean and the audit's `stock` / `stock_status` fallbacks.
            state = normalize_availability(new_avail)
            if "in_stock" in v and state in (IN_STOCK, OUT_OF_STOCK):
                v["in_stock"] = state == IN_STOCK
            for twin in ("stock", "stock_status"):
                if twin in v:
                    v[twin] = new_avail
        diff_keys = [k for k in v if before.get(k, _MISSING) != v[k]]
        price_moved = new_amount is not None and (
            stored_amount is None or abs(new_amount - stored_amount) >= 0.005
        )
        stock_moved = new_avail is not None and normalize_availability(new_avail) != normalize_availability(stored_avail)
        if price_moved or stock_moved:
            replaced.append(
                {
                    "variant_id": _seed_variant_key(v) or f"#{idx + 1}",
                    "before": {k: before.get(k) for k in diff_keys},
                    "after": {k: v[k] for k in diff_keys},
                }
            )

        was_re_read = new_amount is not None if carries_price else new_avail is not None
        if serves_a_fact:
            if was_re_read:
                re_read += 1
            else:
                not_re_read.append(_seed_variant_key(v) or f"#{idx + 1}")
        out.append(v)

    return out, {
        "stored": len(stored),
        "read": len(read_variants),
        "census": "present" if isinstance(census, dict) else "absent",
        "re_read": re_read,
        "changed": len(replaced),
        "replaced": replaced,
        "not_re_read": not_re_read[:30],
        "not_re_read_count": len(not_re_read),
    }


async def _project_refreshed_seed_to_serving_surfaces(
    seed_id: str, *, price_source: Optional[str] = None, currency_read: bool = False,
    availability_stated: Optional[str] = None,
) -> Dict[str, int]:
    """Push a freshly re-read seed onto the surfaces a BUYER reads.

    THE BUG THIS CLOSES. `_refresh_external_seed_by_id` writes `external_product_seeds` and
    nothing else. The search/offers lane reads the seed, so it saw fresh prices — but the PDP
    (`agent_pdp_view`, via `agent_pdp_view_assembler.fetch_offers_for_keys`) and the index's
    `serving_eligible.has_price` gate both read `catalog_offers`, and NOTHING re-projected a
    seed that was already mirrored. Measured on prod 2026-09-06: 1,321 of 5,316 live products
    (25%) served a different price on the PDP than in search, 917 with a seed read inside 7 days.

    GATED AS A WHOLE, and that is a correction. The first version relied on
    `sync_offer_for_seed` self-gating on EXTERNAL_OFFER_DUAL_WRITE_ENABLED and left
    `refresh_agent_pdp_view_for_seed` UNGATED — which has no flag of its own. With the flag off
    that meant every refreshed seed (~2,000/night) still ran `build_agent_pdp_view_row`
    (~1s/key; the reconciler caps ITSELF at 300 keys/6h for that reason), the agent_pdp_view
    upsert and `recompute_serving_eligibility` — inside the sequential 3,300s crawl budget,
    while `catalog_offers` stayed untouched. All of the cost, none of the fix, and it would have
    made `stopped_early` near-certain, slowing rotation and making prices STALER. The claim
    "inert until armed" has to be true of the whole helper, so the flag is now checked here.

    Called for `unchanged` as well as `applied`/`filled` ON PURPOSE: re-projecting a price that
    did not move is what makes the nightly rotation self-healing for rows that already drifted,
    instead of needing a separate backfill pass.

    Returns counters so the batch can tell "healed 2,000" from "healed 0" — only `synced` means
    `sync_offer_for_seed` wrote a row; `wrote_mirror` / `wrote_attached` say which one. A skip in
    OFFER_SYNC_STRUCTURAL_SKIP_STATUSES (no offer row this seed may touch) is one the batch does
    not count as a projection that failed to write.
    Dropping that dict is how a run that projected nothing would still have reported success.

    Best-effort and non-raising, mirroring the `seed_data_writer` hooks it stands in for: the
    seed row is the committed source of truth, so a projection failure must never turn a good
    price read into a failed refresh.
    """
    counts: Dict[str, Any] = {
        "attempted": 0, "projected": 0, "skipped": 0, "errored": 0, "seconds": 0.0,
    }
    if not seed_id:
        return counts
    _started = time.monotonic()
    from services.external_offer_dual_write import dual_write_enabled

    if not dual_write_enabled():
        # Inert, and cheap: no offer write AND no view rebuild. See the gating note above.
        return counts

    counts["attempted"] = 1
    try:
        from services.external_offer_dual_write import sync_offer_for_seed

        from services.external_offer_dual_write import (
            OFFER_SYNC_ERROR_STATUSES,
            OFFER_SYNC_WRITTEN_STATUSES,
        )

        # `price_source` is the caller vouching for the seed's price: `refresh` (a re-read, with
        # `currency_read` saying the page named the currency) or `employee_edit` (the PATCH changed
        # the price). None -- an availability-only edit -- keeps the attached lane off, so a price
        # nobody re-read is never stamped fresh on the canonical's listing rows.
        # `availability_stated`: the stock the refresh read on the page THIS run, or None (the attached lane
        # writes it on the listing's product-level row only, behind EXTERNAL_OFFER_ATTACHED_AVAILABILITY_WRITE_ENABLED).
        outcome = await sync_offer_for_seed(
            seed_id, attached_price_source=price_source, currency_read=currency_read,
            availability_stated=availability_stated,
        )
        status = str((outcome or {}).get("status") or "").strip().lower()
        # Derived from the writer, never restated here. The first version guessed
        # {"synced","inserted","updated","ok"} — three statuses it cannot emit — and the tests
        # stubbed "ok", so the whole positive path was calibrated against a value production
        # never produces.
        if status in OFFER_SYNC_WRITTEN_STATUSES:
            counts["projected"] = 1
            # Which offer row: the seed's mirror product, or the attached canonical's offer for
            # the listing the seed reads. The summary reports the split.
            counts["wrote_" + str((outcome or {}).get("target") or "mirror")] = 1
        elif status in OFFER_SYNC_ERROR_STATUSES:
            # The writer swallowed an exception. That is an error, not a skip: a skip means
            # "nothing to do", and counting a failed write as one hides it from the summary.
            counts["errored"] = 1
            counts["skip_" + (status or "unknown")] = 1
        else:
            counts["skipped"] = 1
            # A status in OFFER_SYNC_STRUCTURAL_SKIP_STATUSES (nothing this writer may touch) is
            # left out of "should have written" by the batch, which reads it off this key.
            counts["skip_" + (status or "unknown")] = 1
        # Per-row refusals inside the attached lane (a variant the page did not re-read, a row in
        # another currency), reported whether or not a sibling row was written.
        offer_skips = (outcome or {}).get("offer_skips")
        if isinstance(offer_skips, dict):
            for reason, n in offer_skips.items():
                counts["offer_skip_" + str(reason)] = int(n or 0)
        # A mirror write also re-prices the mirror's variant rows (`sync_mirror_variant_offers`).
        # Its outcome rides beside the mirror's, never in place of it: a seed that wrote its mirror
        # row stays `projected` whatever its variants did. The variant half reports as a write target,
        # a row-level skip bucket (its reasons arrive already prefixed `mirror_variants_`), or -- when
        # it raised -- an ERROR: counted in `errored`, which the run verdict reads, never folded into
        # a skip histogram that keeps only its top 8.
        # Stock the attached lane wrote from this read (EXTERNAL_OFFER_ATTACHED_AVAILABILITY_WRITE_ENABLED):
        # rows by value, or 1 when the page stated a stock that no row took. Summed by the batch.
        for value, n in ((outcome or {}).get("availability_written") or {}).items():
            counts["stock_" + str(value)] = int(n or 0)
        if (outcome or {}).get("availability_skipped"):
            counts["stock_skipped"] = 1
        variant_status = (outcome or {}).get("variant_status")
        if variant_status == "synced":
            counts["wrote_mirror_variants"] = 1
        elif variant_status == "error":
            counts["errored"] = 1
            counts["mirror_variants_errored"] = 1
        elif variant_status:
            counts["offer_skip_mirror_variants_" + str(variant_status)] = 1
    except Exception as exc:  # noqa: BLE001 - a cache write must not break the source of truth
        counts["errored"] = 1
        logger.warning(
            "external seed refresh: catalog_offers projection failed seed_id=%s err=%s",
            seed_id, str(exc)[:200],
        )
    try:
        from services.seed_data_writer import refresh_agent_pdp_view_for_seed

        # THE PDP HALF REPORTS ITS OWN OUTCOME. `projected` means the OFFER was written; the
        # view rebuild used to fold into nothing -- a raising or silently no-op'ing refresh (no
        # attached_product_key, no content_key) left `projected: 1` and no skip, so the surface
        # this hook is named for could fail on every row while the summary read healed.
        pdp = await refresh_agent_pdp_view_for_seed(
            seed_id=seed_id, proposal_id=None, refresh_source="external_referral_refresh",
        )
        if pdp == "refreshed":
            counts["pdp_refreshed"] = 1
        else:
            counts["pdp_skipped"] = 1
            counts["pdp_skip_" + str(pdp or "unknown")] = 1
    except Exception as exc:  # noqa: BLE001 - same isolation the assembler documents
        counts["errored"] = 1
        counts["pdp_errored"] = 1
        logger.warning(
            "external seed refresh: agent_pdp_view projection failed seed_id=%s err=%s",
            seed_id, str(exc)[:200],
        )
    # Measured AFTER both surfaces: the PDP rebuild is the ~1s/key half.
    counts["seconds"] = round(time.monotonic() - _started, 4)
    return counts


async def _stamp_crawl_attempt(seed_id: str) -> None:
    """Record that we TRIED to re-read this seed, whatever the outcome.

    THIS IS NOT A FRESHNESS SIGNAL and must never be read as one -- that is `last_crawled_at`,
    which only a fetch that reached the origin may set. This column exists solely to order the
    refresh QUEUE, and the two questions genuinely differ for the rows that matter most.

    Without it the queue deadlocks on its own failures. `get_external_referral_refresh_candidate_seed_ids`
    orders `last_crawled_at ASC NULLS FIRST`, and a seed that 404s, is bot-challenged, or is
    disallowed by robots never gets stamped -- so it stays NULL, stays first, and is retried
    every single run, forever, in front of the rows that could actually be corrected. On the
    dead-PDP audit's own numbers (10.4% of measurable seeds already broken) that is most of a
    nightly batch spent re-fetching URLs we have already proven are gone.

    Advancing the attempt clock on a failure does NOT claim the price is fresh. It claims only
    that we have already spent this round's request on this row, which is true.
    """
    await _execute_seed_data_stmt(
        "UPDATE external_product_seeds SET last_crawl_attempt_at = NOW() WHERE id = :id",
        {"id": seed_id},
    )


def _catalogue_read_is_for(dest: Optional[str], catalogue_read: Any) -> bool:
    """Is the batch's catalogue read about THIS destination (same host as asked, same handle)?

    The batch plans the read from the destination it looked up before the row's turn came; a writer
    that moved the row since would otherwise have another product's catalogue entry priced onto it."""
    from services import crawl_politeness
    from services.external_seed_catalogue_refresh import catalogue_handle

    handle = catalogue_handle(dest)
    return bool(handle) and handle == catalogue_read.handle and crawl_politeness.host_of(str(dest or "")) == catalogue_read.host


def _served_variant_container(seed_data: Dict[str, Any]) -> Dict[str, Any]:
    """THE LIST THE BUILDER SERVES, wherever it lives: the top-level `variants`, else `snapshot.variants`
    (`routes/agent_api._seed_variants` and `services/external_seed_stock` fall back the same way)."""
    snapshot = seed_data.get("snapshot") if isinstance(seed_data.get("snapshot"), dict) else {}
    if not isinstance(seed_data.get("variants"), list) and isinstance(snapshot.get("variants"), list):
        return snapshot
    return seed_data


def _served_variant_list(top_level: Any, snapshot_level: Any) -> List[Dict[str, Any]]:
    """`_served_variant_container`'s list, for a caller that holds the two lists apart (the dry run's columns)."""
    chosen = top_level if isinstance(top_level, list) else snapshot_level if isinstance(snapshot_level, list) else []
    return [v for v in chosen if isinstance(v, dict)]


def catalogue_price_move_guarded(
    stored_amount: Any,
    stored_currency: Any,
    stored_variants: List[Dict[str, Any]],
    snapshot: Any,
    *,
    url: Any,
    product_title: Optional[str] = None,
    ratio_limit: Optional[float] = None,
) -> bool:
    """Whether the catalogue's reading of a seed moved a price past the lane's ratio, either way, from what is
    stored (`services.external_seed_catalogue_refresh.max_price_ratio`).

    Judged on the pairs the reconcile itself would write (`_pair_stored_variants_with_read`, over the list the
    builder serves, each stored price read with the serving precedence `_seed_variant_stored_price`):
      * the variant the catalogue priced the row with (the URL's `?variant=`, else the first in stock, as the
        lane chooses it), against the stored variant the reconcile pairs with it, or against the row's own
        price when none is paired or the paired one carries no comparable price;
      * every other paired variant, against its read.
    One past the ratio is enough. Only positive prices are compared, and only in the catalogue's currency (a
    row or variant in another is left to the refresh, which refuses it; one naming none is compared, since the
    refresh takes the catalogue's). A catalogue variant no stored variant pairs with is not judged: there is
    nothing stored to move from, and the reconcile writes nothing to it either.
    """
    from services import external_seed_catalogue_refresh as catalogue_lane

    limit = ratio_limit if ratio_limit is not None else catalogue_lane.max_price_ratio()
    incoming_cur = str(getattr(snapshot, "price_currency", None) or "").strip().upper()
    evidence = getattr(snapshot, "evidence", None)
    read = [rv for rv in (evidence.get("variants") or []) if isinstance(rv, dict)] if isinstance(evidence, dict) else []

    def same_currency(currency: Any) -> bool:
        cur = str(currency or "").strip().upper()
        return not cur or not incoming_cur or cur == incoming_cur

    def positive(value: Any) -> Optional[float]:
        amount = None if isinstance(value, bool) else _as_price(value)
        return amount if amount is not None and amount > 0 else None

    def moved(stored: Optional[float], incoming: Optional[float]) -> bool:
        if stored is None or incoming is None:
            return False
        ratio = incoming / stored
        return ratio > limit or ratio < 1.0 / limit

    def stored_price_of(v: Dict[str, Any]) -> Optional[float]:
        if not same_currency(v.get("currency") or v.get("price_currency")):
            return None
        return positive(_seed_variant_stored_price(v))

    def read_price_of(rv: Dict[str, Any]) -> Optional[float]:
        if not same_currency(rv.get("price_currency") or rv.get("currency")):
            return None
        return positive(rv.get("price_amount"))

    stored = [v for v in stored_variants or [] if isinstance(v, dict)]
    claims, claimants, _ = _pair_stored_variants_with_read(stored, read, product_title) if read else ([], {}, set())
    # A read offer two stored variants both name is ambiguous for both: the reconcile re-reads neither.
    paired = {pos: idx for idx, pos in enumerate(claims) if pos is not None and claimants.get(pos) == 1}

    selected_id = catalogue_lane.url_variant_id(url)
    chosen = catalogue_lane._selected(read, selected_id) if read and selected_id is not None else None
    chosen_pos = next((pos for pos, rv in enumerate(read) if rv is chosen), None)
    headline_in = positive(getattr(snapshot, "price_amount", None))
    # The paired twin's price, else (no twin, or a twin with no comparable price) the row's own.
    headline_stored = stored_price_of(stored[paired[chosen_pos]]) if chosen_pos in paired else None
    if headline_stored is None:
        headline_stored = positive(stored_amount) if same_currency(stored_currency) else None
    if moved(headline_stored, headline_in):
        return True
    return any(moved(stored_price_of(stored[idx]), read_price_of(read[pos])) for pos, idx in paired.items())


def _catalogue_price_move_guarded(row: Dict[str, Any], catalogue_read: Any) -> bool:
    """`catalogue_price_move_guarded` for a stored row, over the list its builder serves."""
    seed_data = _ensure_json_obj(row.get("seed_data"))
    return catalogue_price_move_guarded(
        row.get("price_amount"),
        row.get("price_currency"),
        [v for v in (_served_variant_container(seed_data).get("variants") or []) if isinstance(v, dict)],
        getattr(catalogue_read, "snapshot", None),
        url=row.get("destination_url"),
        # The title the reconcile is handed: the seed's, else the read's.
        product_title=seed_data.get("title") or getattr(getattr(catalogue_read, "snapshot", None), "title", None),
    )


def _catalogue_page_read_due(row: Dict[str, Any]) -> Optional[str]:
    """Why this row must have its PAGE read even though the batch handed it a catalogue read, or None
    (`services.external_seed_catalogue_refresh.page_read_due`, on the row as it is at its turn)."""
    from services import external_seed_catalogue_refresh as catalogue_lane

    return catalogue_lane.page_read_due(
        row, now=datetime.now(timezone.utc), max_age_days=catalogue_lane.page_max_age_days()
    )


def _refresh_read_outcome(
    row: Dict[str, Any], dest: Optional[str], observed: Dict[str, Any], catalogue_read: Any
) -> Tuple[Optional["destination_liveness.DestinationObservation"], bool]:
    """`_read_the_served_product`, or its catalogue twin: a catalogue entry for the served URL's handle
    is a reading of that product (the sweep's `listed in products.json`), with no HTTP status to judge."""
    if catalogue_read is None:
        return _read_the_served_product(row, dest, observed)
    if not _same_destination(dest, destination_liveness.destination_of(row)):
        return None, False
    return catalogue_read.observation, True


def _handleless_read_outcome(
    row: Dict[str, Any],
    dest: Optional[str],
    observed: Dict[str, Any],
    observation: Optional["destination_liveness.DestinationObservation"],
    read: bool,
    *,
    evidence: Any,
    price_amount: Any,
    price_currency: Any,
    mode: str,
) -> Tuple[Optional["destination_liveness.DestinationObservation"], bool, Optional[Dict[str, Any]]]:
    """(observation, read, what the handle-less read rule decided) for a page fetch of the served URL.

    A served URL with no product handle is never a read under `_read_the_served_product` (`classify_destination`
    cannot say which product a `/shop/<x>.html` is). `destination_liveness.classify_handleless_read` lets the page
    say it, behind `EXTERNAL_SEED_HANDLELESS_READ` (`mode`, passed in: the refresh reads the env, the preview
    takes a flag). ONE function for the refresh and its preview
    (`scripts/ops/refresh_seeds_with_unverified_variants.py --simulate`), as `_read_the_served_product` is.

    Nothing to decide -- `off`, a fetch that already read the product, no observation of the served URL, or a URL
    that names a handle -- returns the inputs and None. Otherwise the decision's observation and read (`today`'s,
    unchanged, on any refusal and in `shadow`) and {mode, would_read, refusal[, segment][, identity_by]}.
    The CONTENT gate (`page_read_is_the_product`) never comes here: a handle-less read refreshes price, stock and
    variants, never the copy or the gallery.
    """
    if mode not in ("shadow", "on") or read or observation is None:
        return observation, read, None
    if not dest or extract_product_handle(str(dest)):
        return observation, read, None
    try:
        requested = _normalize_offer_url(str(dest))
    except ValueError:
        return observation, read, None
    seed_data = _ensure_json_obj(row.get("seed_data"))
    try:
        decision = destination_liveness.classify_handleless_read(
            requested_url=requested,
            observed=observed,
            evidence=evidence,
            today=observation,
            mode=mode,
            seed_title=row.get("title"),
            seed_brand=seed_data.get("brand"),
            fresh_amount=price_amount,
            fresh_currency=price_currency,
            stored_amount=row.get("price_amount"),
            stored_currency=row.get("price_currency"),
        )
    except Exception:  # noqa: BLE001 - THE RULE MUST NEVER COST A ROW ITS REFRESH
        # A raise here would fail the row before its UPDATE, so it would head the queue every night. Today's
        # observation and no read, as for any refusal; counted as `refused:error`.
        logger.warning("handle-less read rule raised for seed_id=%r; kept today's observation",
                       row.get("id"), exc_info=True)
        decision = destination_liveness.HandlelessDecision(observation, False, False, "error")
    info: Dict[str, Any] = {"mode": mode, "would_read": decision.would_read, "refusal": decision.refusal}
    if decision.segment:
        info["segment"] = decision.segment
    if decision.identity_by:
        info["identity_by"] = decision.identity_by
    if mode == "shadow":
        # SHADOW ONLY: the evidence a reviewer needs before `on` (title dice, price ratio), which the batch logs
        # as one HANDLELESS_DECISION line per row. Never read by a guard; `on` and `off` carry nothing new.
        info["detail"] = destination_liveness.handleless_decision_detail(
            evidence=evidence,
            seed_title=row.get("title"),
            seed_brand=seed_data.get("brand"),
            fresh_amount=price_amount,
            fresh_currency=price_currency,
            stored_amount=row.get("price_amount"),
            stored_currency=row.get("price_currency"),
        )
    return decision.observation, decision.read, info


def _handleless_read_variants(variants: Optional[List[Dict[str, Any]]], evidence: Any) -> List[Dict[str, Any]]:
    """The page variants a handle-less read may use: only the pricing product's own (`jsonld_identity.variant_ids`,
    its offers and its group's `hasVariant` subtree). Anything else the page lists -- a data-attribute payload, an
    unpriced widget -- may be another product's. None listed: none used."""
    identity = evidence.get("jsonld_identity") if isinstance(evidence, dict) else None
    ids = {str(v) for v in (identity.get("variant_ids") or [])} if isinstance(identity, dict) else set()
    return [v for v in (variants or []) if isinstance(v, dict) and str(v.get("variant_id") or "").strip() in ids]


def _log_ambiguous_price_at_create(mode: str, decision: Dict[str, Any]) -> None:
    """One `AMBIGUOUS_PRICE_CREATE {json}` line through the `pivota` logger (the one prod keeps at INFO): the mode and
    the decision only, no URL or title. Never raises."""
    try:
        from utils.logger import logger as pivota_log

        line = {k: decision.get(k) for k in (
            "refusal", "priced_identities", "url_relation", "title_dice", "title_from", "page_values")}
        line["mode"] = mode
        pivota_log.info("AMBIGUOUS_PRICE_CREATE " + json.dumps(line, separators=(",", ":"), sort_keys=True, default=str))
    except Exception:  # noqa: BLE001 - reporting must never cost a creation
        return


def _content_stale_for_serving(seed_data: Dict[str, Any]) -> bool:
    """The row's stored `snapshot.extracted_at` is missing or older than the readiness gate's stale window."""
    snapshot = seed_data.get("snapshot") if isinstance(seed_data.get("snapshot"), dict) else {}
    raw = snapshot.get("extracted_at")
    try:
        stamped = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except ValueError:
        stamped = None
    if stamped is None:
        return True
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=timezone.utc)
    return stamped < datetime.now(timezone.utc) - timedelta(days=EXTERNAL_REFERRAL_STALE_DAYS)


async def _refresh_external_seed_by_id(
    seed_id: str,
    *,
    max_wait: Optional[float] = None,
    catalogue_read: Any = None,
    page_read_column: bool = False,
) -> Dict[str, Any]:
    """Re-read one seed's price/availability from the origin.

    `max_wait` is the CALLER'S PATIENCE and the two callers want opposite things. The employee
    route behind this is interactive: a human is waiting, so the default ceiling
    (CRAWL_MAX_WAIT_SECONDS) is right and a throttled host should fail fast. The nightly batch
    is not: it must pass 0 (unbounded) or `crawl_politeness` refuses any slot beyond ~10s,
    which is most of the backoff curve, and every remaining row on that host burns in
    milliseconds looking like the host was down. Passing it per-call rather than reading an
    env var keeps one function honest for both.

    `catalogue_read` (a `services.external_seed_catalogue_refresh.SeedCatalogueRead`, the batch's
    catalogue price lane) REPLACES THE PAGE FETCH, nothing after it: the snapshot it carries was
    built from the store's `/products.json` entry for this seed's handle, in a page read's shape, and
    goes through the same price, currency, variant, freshness, liveness and projection rules. It
    reads no copy and no images, so those are left exactly as stored; nor does it write the
    `external_offer_snapshots` cache, which holds the last page read. A read planned for another
    destination than the row now has is ignored, and the page is read as before.

    `page_read_column` says the batch found `last_page_read_at` (migration 274, by hand): only then is
    it written -- NOW() by a page read of the served product, the page read it replaces by a catalogue
    read -- and only then is a catalogue read taken, since one that could not carry the page read
    forward would make the seed look page-read tonight (`catalogue_lane.page_read_due`).
    """
    await _ensure_external_seeds_table()
    row = await database.fetch_one("SELECT * FROM external_product_seeds WHERE id = :id", {"id": seed_id})
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    row = dict(row)

    market = row.get("market")
    tool = row.get("tool")
    dest = row.get("destination_url")
    # The host, resolved BEFORE any degraded return can fire. `domain` further down is read off
    # the snapshot, which by definition does not exist on the paths that degrade — so the
    # summary's `top_degraded_hosts` was structurally always {"unknown": N}. Prefer the seed's
    # own column, fall back to the destination URL's netloc.
    report_host = str(row.get("domain") or "").strip().lower()
    if not report_host and dest:
        try:
            report_host = (urlparse(str(dest)).hostname or "").strip().lower()
        except Exception:  # noqa: BLE001 - a malformed URL must not break the refresh
            report_host = ""
    previous_canonical_url = row.get("canonical_url")
    if not dest:
        # Stamp FIRST. The candidate query orders by `last_crawl_attempt_at ASC NULLS FIRST`,
        # so a row that raises before the stamp keeps a null attempt time, heads the queue
        # again tomorrow, and every night after — a permanent backlog that crowds out rows
        # that could actually be read.
        await _stamp_crawl_attempt(seed_id)
        raise HTTPException(status_code=400, detail="INVALID_URL")

    # THE REFRESH USED TO BE BLIND TO A DEAD LINK, and worse than blind: `raise_for_status()`
    # threw, `resolve_external_offer` caught it and returned the CACHED snapshot, this function
    # wrote that snapshot and set `updated_at = NOW()` — so fetching a 404 made the row look
    # FRESHER to the `stale_snapshot` gate. `raise_on_unavailable=True` is what stops that.
    # `observed` carries the status and the FINAL url of the request that actually left, which
    # is the only way to tell a product page from a 301 onto a collection.
    # See docs/external-seed-dead-pdp-link-audit.md §4.2 and §5.2.
    snapshot = None
    observed: Dict[str, Any] = {}
    catalogue_fallback: Optional[str] = None
    if catalogue_read is not None and not page_read_column:
        catalogue_read, catalogue_fallback = None, "no_page_read_column"
    if catalogue_read is not None and not _catalogue_read_is_for(dest, catalogue_read):
        catalogue_read, catalogue_fallback = None, "not_this_destination"
    if catalogue_read is not None:
        due = _catalogue_page_read_due(row)
        if due:
            catalogue_read, catalogue_fallback = None, f"page_read_due:{due}"
    if catalogue_read is not None and _catalogue_price_move_guarded(row, catalogue_read):
        # A BIG MOVE IS CHECKED ON THE PAGE. Past the lane's ratio either way, the catalogue cannot tell an
        # end of sale from another size or variant: the seed is read as without the lane.
        catalogue_read, catalogue_fallback = None, "price_move_guarded"
    content_read = catalogue_read is None
    try:
        if catalogue_read is not None:
            # Read in bulk by the batch, from this host's catalogue: nothing is fetched for this URL.
            snapshot = catalogue_read.snapshot
        else:
            snapshot = await resolve_external_offer(
                market=market,
                url=dest,
                force_refresh=True,
                raise_on_unavailable=True,
                observed=observed,
                max_wait=max_wait,
            )
    except ExternalOfferUnavailable as exc:
        if not _same_destination(dest, destination_liveness.destination_of(row)):
            # See the note at the success path: a verdict about a URL we do not serve is worse
            # than no verdict at all.
            await _stamp_crawl_attempt(seed_id)
            return {
                "status": "degraded",
                "error": f"destination_unavailable: http {exc.status_code}",
                "domain": report_host or None,
                "destination_refresh": {"status": "not_observed", "reason": "not_the_served_url"},
                **({"catalogue_fallback": catalogue_fallback} if catalogue_fallback else {}),
            }
        observation = destination_liveness.classify_destination(
            requested_url=dest,
            status_code=exc.status_code,
            final_url=exc.final_url,
            bot_challenged=bool(observed.get("bot_challenged")),
        )
        destination_refresh = await destination_liveness.record_destination_observation(
            seed_id, observation
        )
        # THIS PATH RECORDS, IT NEVER RETIRES. A refresh sees one URL and one status code;
        # it has not read the brand's catalogue, so it cannot tell a deleted product from a
        # WAF that answers 404 to an unfamiliar client. `record_destination_observation`
        # enforces that (an uncorroborated verdict holds the streak), and the retirement call
        # is deliberately absent here rather than left in behind a condition that cannot fire
        # — an unreachable retirement reads like a live one to the next person.
        # Retirement belongs to jobs/external_seed_destination_sweep, which has stage 1.
        await _stamp_crawl_attempt(seed_id)
        return {
            "status": "degraded",
            "error": f"destination_unavailable: http {exc.status_code}",
            "domain": report_host or None,
            "destination_refresh": destination_refresh,
            **({"catalogue_fallback": catalogue_fallback} if catalogue_fallback else {}),
        }
    except crawl_global_pacer.GlobalPaceStopped:
        # NOT AN ATTEMPT (review M1, 2026-10-17): the run's global pacer refused to send the request
        # (the IP breaker's final trip, or the budget ending). Stamping it would push a row nobody
        # read behind every other row; it propagates unstamped, and the batch counts it with the
        # rows it deferred (`skipped_for_ip_throttle` / `skipped_for_budget`).
        raise
    except Exception as exc:
        # We never reached the origin (timeout, TLS, DNS, robots). That is NOT evidence about
        # the product, so no observation is recorded and the failure streak does not move.
        await _stamp_crawl_attempt(seed_id)
        return {
            "status": "degraded",
            "error": f"snapshot_failed: {str(exc)[:200]}",
            "domain": report_host or None,
            **({"catalogue_fallback": catalogue_fallback} if catalogue_fallback else {}),
        }

    # ONE DECISION, made before anything is written: did this fetch read the product we serve?
    # Everything below that states a price or stock derives from it: the price, currency and
    # availability columns, their copies in `seed_data.snapshot` and `seed_data.availability`, the
    # adoption of the page's variants, the variant reconcile, the freshness stamps, the projection,
    # the catalogue lane's `read_source` and the liveness observation. The price block used to run
    # BEFORE this was known and wrote the fetched page's price whatever it was -- a canonical naming
    # another product, a 200 redirect onto another handle, a 200 bot challenge, a cached fallback, a
    # URL with no product handle -- and the serving lanes read `price_amount` (and a stored variant's
    # price ahead of it) first. The page's COPY (the snapshot's title, copy, image, gallery and canonical, the
    # curated fills and the row's title / image_url fills) follows the content gate instead (`page_read_is_the_product`,
    # below): a fetch that is not a read of the served product writes none of it.
    # Deriving "did we read it" twice is the twin-implementation drift this file keeps paying for.
    #
    # REACHING THIS LINE IS NOT EVIDENCE OF A FETCH. `resolve_external_offer` honours
    # `raise_on_unavailable` only in its `except ExternalOfferUnavailable` arm; a timeout, a
    # TLS/DNS error, a `RobotsDisallowed` (a bare RuntimeError) or a failure inside the
    # extractor all land in its generic `except Exception`, which returns the CACHED snapshot.
    # The success path then runs normally. `observed["status_code"]` is the only proof that
    # anything actually left the process -- and `_same_destination` is the only proof it went
    # to the URL we serve rather than a legacy `destination_url` we do not.
    # (See `_read_the_served_product` for why a status code alone is not a reading.)
    # `classify_destination` is pure, so deciding this early costs nothing.
    served_url = destination_liveness.destination_of(row)
    observation, read_the_served_product = _refresh_read_outcome(row, dest, observed, catalogue_read)
    # A SERVED URL WITH NO PRODUCT HANDLE: the page may say which product it is (`_handleless_read_outcome`).
    # Part of the same one decision, so every gate below follows it. A catalogue read never gets here (it is
    # keyed by a handle).
    handleless_read: Optional[Dict[str, Any]] = None
    if catalogue_read is None:
        observation, read_the_served_product, handleless_read = _handleless_read_outcome(
            row,
            dest,
            observed,
            observation,
            read_the_served_product,
            evidence=getattr(snapshot, "evidence", None) if snapshot else None,
            price_amount=getattr(snapshot, "price_amount", None) if snapshot else None,
            price_currency=getattr(snapshot, "price_currency", None) if snapshot else None,
            mode=destination_liveness.handleless_read_mode(),
        )
    handleless_reads = bool(handleless_read) and read_the_served_product
    # A PAGE WITH SEVERAL PRICED PRODUCTS (a bundle beside its components, a listing) prices the seed as whichever
    # node scored best (`destination_liveness.ambiguous_price_decision`), which on a bundle page was a COMPONENT.
    # `EXTERNAL_SEED_AMBIGUOUS_PRICE_GUARD`: `shadow` decides and reports (`ambiguous_price` below, counted per host
    # by the batch) and changes nothing; `on` refuses a pricing node that does not name this seed's product: the page
    # is then NOT a read of the served product (price, stock, variants and copy stand, as for any not-read page), while
    # its liveness observation stands. `off` (the default) asks nothing. Only a page read is asked (a catalogue read
    # is keyed by handle).
    ambiguous_price: Optional[Dict[str, Any]] = None
    ambiguous_refused = False
    ambiguous_mode = destination_liveness.ambiguous_price_guard_mode()
    if ambiguous_mode != "off" and read_the_served_product and catalogue_read is None and snapshot is not None:
        try:
            requested_for_guard: Optional[str] = _normalize_offer_url(str(dest)) if dest else None
        except ValueError:
            requested_for_guard = None
        try:
            # ONLY A TITLE A PERSON TYPED (review P2-A, P2-D): an untitled creation stored the pricing node's own name,
            # so on a bundle page the component would name itself by title on the first refresh; an unstamped row
            # cannot say who wrote its title (`_guard_title_and_origin`).
            guard_title, title_from = _guard_title_and_origin(row.get("title"), _ensure_json_obj(row.get("seed_data")))
            decision = destination_liveness.ambiguous_price_decision(
                evidence=getattr(snapshot, "evidence", None),
                requested_url=requested_for_guard,
                final_url=observed.get("final_url") if isinstance(observed, dict) else None,
                seed_title=guard_title,
                seed_brand=_ensure_json_obj(row.get("seed_data")).get("brand"),
            ) if requested_for_guard else None
        except Exception:  # noqa: BLE001 - THE GUARD MUST NEVER COST A ROW ITS REFRESH
            logger.warning("ambiguous-price guard raised for seed_id=%r; read as without it", seed_id, exc_info=True)
            decision = None
        if decision is not None:
            ambiguous_price = {"mode": ambiguous_mode, **decision, "title_from": title_from}
            if decision.get("refusal") and ambiguous_mode == "on":
                ambiguous_refused = True
                read_the_served_product = False

    canonical_url = getattr(snapshot, "canonical_url", None) if snapshot else None
    domain = getattr(snapshot, "domain", None) if snapshot else None
    snap_title = getattr(snapshot, "title", None) if snapshot else None
    snap_image_url = getattr(snapshot, "image_url", None) if snapshot else None
    snap_price_amount = getattr(snapshot, "price_amount", None) if snapshot else None
    snap_price_currency = getattr(snapshot, "price_currency", None) if snapshot else None
    snap_availability = getattr(snapshot, "availability", None) if snapshot else None

    snap_variants: Optional[List[Dict[str, Any]]] = None
    snap_variant_census: Optional[Dict[str, Any]] = None
    # Gallery and copy by where they came from (`_snapshot_evidence_content`). An undeclared
    # gallery (a snapshot from before the extractor split them) leaves the stored one as is; an
    # og/meta description is refused, because the gateway serves `snapshot.description` AHEAD of
    # the seed's own description and that hid the real copy (us.laneige.com Lip Sleeping Mask,
    # 2026-10-14).
    evidence = getattr(snapshot, "evidence", None)
    content = _snapshot_evidence_content(evidence)
    # DID THIS FETCH READ THE PRODUCT PAGE WE SERVE? A bot challenge ("Just a moment..."), a 301
    # onto a collection or another handle, or a cached snapshot returned after a failure all
    # declare nothing about THIS product: none of them may clear a gallery, upgrade a description
    # or fill one with SEO copy (final review of #2621). The same pure check the freshness stamp
    # and liveness verdict below use. (A catalogue read fetched nothing for this URL: `observed` is
    # empty, so it is never a read of the page's content.)
    _, page_read_is_the_product = _read_the_served_product(row, dest, observed)
    if ambiguous_refused:
        # The page's copy and gallery are the pricing node's page too: not this seed's either.
        page_read_is_the_product = False
    gallery_declared = content["gallery_declared"]
    snap_image_urls = content["image_urls"]
    snap_description = content["description"]
    description_refused_source = content["description_refused_source"]
    if isinstance(evidence, dict):
        raw_variants = evidence.get("variants")
        if isinstance(raw_variants, list) and raw_variants:
            snap_variants = [v for v in raw_variants if isinstance(v, dict)]
        if isinstance(evidence.get("variant_census"), dict):
            snap_variant_census = evidence["variant_census"]
    # The page's variants as a SEED would store them; `snap_variants` keeps the per-read
    # provenance marks the reconcile below reads.
    adoptable_variants = seed_variants_from_evidence(evidence)
    if handleless_reads:
        # A handle-less read adopts and re-reads ONLY the pricing product's own variants.
        snap_variants = _handleless_read_variants(snap_variants, evidence)
        adoptable_variants = _handleless_read_variants(adoptable_variants, evidence) or None

    seed_data = _ensure_json_obj(row.get("seed_data"))
    seed_data.setdefault("snapshot", {})
    # THE PAGE'S "TITLE" CAN BE A VARIANT'S OPTION LABEL. tatcha.com's ProductGroup JSON-LD
    # named every variant "50 ml | 1.7 fl. oz.", the extractor took it, and the gateway serves
    # `snapshot.title` ahead of the row's own title -- so two different Tatcha products shared
    # one label and the identity backfill merged them (2026-09-29, sig_1b52c3ff0045a6d39c40dd7d).
    # The extractor now names a variant by its group; this refuses whatever shape comes next.
    snapshot_title_refused = None
    product_names = (row.get("title"), seed_data.get("product_name"), seed_data.get("title"))
    variant_lists = (snap_variants, _seed_variants(seed_data), seed_data["snapshot"].get("variants"))
    if snap_title and _is_variant_label_not_product_title(
        snap_title, variant_lists=variant_lists, product_names=product_names
    ):
        snapshot_title_refused = snap_title
        snap_title = next(
            (
                str(name).strip()
                for name in (*product_names, seed_data["snapshot"].get("title"))
                if isinstance(name, str)
                and name.strip()
                and not _is_variant_label_not_product_title(
                    name, variant_lists=variant_lists, product_names=product_names
                )
            ),
            None,
        )
    if not content_read:
        # THE CATALOGUE LANE WRITES THE FACTS IT READ AND NOTHING ELSE: the stored snapshot's title,
        # copy, image, gallery and canonical are the last page read's, and stay. `read_source` says
        # which reader priced the row last (a page read removes it).
        seed_data["snapshot"].update(
            {
                **_snapshot_price_facts(snap_price_amount, snap_price_currency, snap_availability,
                                        read=read_the_served_product),
                "refreshed_at": _to_iso(getattr(snapshot, "last_checked_at", None))
                or _to_iso(datetime.now(timezone.utc)),
                # Which reader priced the row last: only a reader that read it (a catalogue entry for another
                # destination than the one we serve priced nothing here).
                **({"read_source": evidence.get("read_source") if isinstance(evidence, dict) else None}
                   if read_the_served_product else {}),
            }
        )
    elif not page_read_is_the_product:
        # A PAGE THAT IS NOT A READ OF THE SERVED PRODUCT WRITES NO COPY. A redirect onto another handle, a 200
        # bot challenge, a cached fallback or a fetch that reached nothing answered this fetch: its title,
        # copy, image and canonical are another page's, and the gateway serves `snapshot.description` AHEAD of the
        # seed's own. Only what the catalogue lane writes is written: the price facts and the clock. A handle-less
        # read (EXTERNAL_SEED_HANDLELESS_READ `on`) also lands here: it reads price, stock and variants, never the
        # copy (its content gate is off by design), but it DID price the row, so `read_source` (which reader priced it
        # last) is cleared as by any page read; a fetch that priced nothing leaves it.
        if read_the_served_product:
            seed_data["snapshot"].pop("read_source", None)
        seed_data["snapshot"].update(
            {
                **_snapshot_price_facts(snap_price_amount, snap_price_currency, snap_availability,
                                        read=read_the_served_product),
                "refreshed_at": _to_iso(getattr(snapshot, "last_checked_at", None))
                or _to_iso(datetime.now(timezone.utc)),
            }
        )
    else:
        seed_data["snapshot"].pop("read_source", None)
        seed_data["snapshot"].update(
            {
                "canonical_url": canonical_url,
                "domain": domain,
                "title": snap_title,
                "description": snap_description,
                "image_url": snap_image_url,
                **_snapshot_price_facts(snap_price_amount, snap_price_currency, snap_availability,
                                        read=read_the_served_product),
                # `snapshot.fetched_at` DOES NOT EXIST. ExternalOfferSnapshot's fields are
                # (..., last_checked_at, evidence, override_*) -- so this getattr has always
                # returned None and this key has always been written as null. Nothing read it,
                # which is why it went unnoticed; `extracted_at` below is the field the
                # `stale_snapshot` gate actually reads. Use the real field, falling back to now.
                "refreshed_at": _to_iso(getattr(snapshot, "last_checked_at", None))
                or _to_iso(datetime.now(timezone.utc)),
            }
        )
        # A gallery is replaced only by a declared one; an undeclared read leaves the stored one as is.
        if gallery_declared:
            seed_data["snapshot"]["image_urls"] = snap_image_urls
        if description_refused_source:
            seed_data["snapshot"]["description_refused_source"] = description_refused_source
        else:
            seed_data["snapshot"].pop("description_refused_source", None)
    # Only overwrite curated fields if they are missing. A page that is not a read of the served product (above)
    # fills and replaces nothing either: an empty title, description or image would take another page's.
    if not (content_read and not page_read_is_the_product):
        if _should_replace_localized_copy(
            existing_text=seed_data.get("description"),
            incoming_text=snap_description,
            market=market,
            previous_canonical_url=previous_canonical_url,
            refreshed_canonical_url=canonical_url,
        ):
            seed_data["description"] = snap_description
        if not seed_data.get("title"):
            seed_data["title"] = snap_title
        if page_read_is_the_product and snap_description and _seed_description_is_upgradable(
            seed_data, content["meta_description"]
        ):
            # SEO copy an earlier read stored, now that the page gives real copy (review of #2621).
            seed_data["description"] = snap_description
            seed_data[SEED_DESCRIPTION_SOURCE_KEY] = content["description_source"]
        if not seed_data.get("description"):
            if snap_description:
                seed_data["description"] = snap_description
                seed_data[SEED_DESCRIPTION_SOURCE_KEY] = content["description_source"]
            elif page_read_is_the_product and content["fill_only_description"]:
                # Nothing better on the page: SEO copy may fill an EMPTY description, tagged so real
                # copy from a later read replaces it (the owner 2026-10-15). It never reaches
                # `snapshot.description`, which the gateway serves ahead of the seed's own.
                seed_data["description"] = content["fill_only_description"]
                seed_data[SEED_DESCRIPTION_SOURCE_KEY] = content["description_refused_source"]
        if not seed_data.get("image_url"):
            seed_data["image_url"] = snap_image_url
    # Declared only (`_snapshot_evidence_content` gives an undeclared read none), and never over a
    # gallery another writer stamped: a storefront's own structured gallery (the drain's
    # products.json `images[]`) is the product's, and a page read's one or two declared images
    # would replace it.
    if page_read_is_the_product and seed_data.get(SEED_IMAGE_URLS_SOURCE_KEY) in (
        None, SEED_IMAGE_URLS_SOURCE_PAGE_READ
    ):
        if snap_image_urls:
            seed_data["image_urls"] = snap_image_urls
            seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = SEED_IMAGE_URLS_SOURCE_PAGE_READ
        elif gallery_declared and seed_data.get("image_urls"):
            # The page declares NO gallery: what the seed stores came from an older read of every
            # image the page rendered (nav tiles, banners). Cleared, so it is corrected rather than
            # kept forever; the seed's `image_url` stays (review of #2621).
            seed_data["image_urls"] = []
            seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = SEED_IMAGE_URLS_SOURCE_PAGE_READ
    if read_the_served_product and not seed_data.get("availability"):
        seed_data["availability"] = snap_availability
    # The currencies the stored variants are priced in BEFORE this read is adopted (the adoption may
    # replace them with the read's): an empty row currency below is filled only in one of them.
    stored_variant_currencies = _stated_variant_currencies(_seed_variants(seed_data))
    foreign_currencies = _foreign_refresh_variant_currencies(
        existing=_seed_variants(seed_data), incoming=adoptable_variants or [], row_currency=row.get("price_currency")
    )
    # Keep the stored variants; the reconcile below is barred from these currencies too.
    # Only a read adopts variants, so only a read can have that adoption refused.
    variant_adoption_refused = (
        _variant_adoption_refusal(foreign_currencies) if adoptable_variants and read_the_served_product else None
    )
    if variant_adoption_refused:
        pass
    elif not read_the_served_product:
        # NOT A READ OF THE SERVED PRODUCT: its variants are another page's (a redirect onto another
        # handle lists THAT product's sizes and prices), and `_seed_primary_price` serves a stored
        # variant's price ahead of the column -- so adopting them would change the served price the
        # column rule above just refused to change. The stored list stands.
        pass
    elif not content_read:
        # A catalogue read RE-PRICES the stored variants (the reconcile below); it never replaces the
        # list. Titles, images and links of a catalogue variant are not what a page read adopts.
        pass
    elif adoptable_variants and not _would_replace_selected_shopify_variant(seed_data, adoptable_variants):
        existing_variants = _seed_variants(seed_data)
        product_title = seed_data.get("title") or snap_title
        if _should_overwrite_seed_variants(existing=existing_variants, incoming=adoptable_variants, product_title=product_title):
            seed_data["variants"] = _adopt_seed_variants(existing=existing_variants, incoming=adoptable_variants)
        elif _should_replace_seed_variant_content(
            existing=existing_variants,
            incoming=adoptable_variants,
            market=market,
            previous_canonical_url=previous_canonical_url,
            refreshed_canonical_url=canonical_url,
        ):
            seed_data["variants"] = _adopt_seed_variants(existing=existing_variants, incoming=adoptable_variants)
        elif _read_heals_stored_currency(existing=existing_variants, incoming=adoptable_variants):
            seed_data["variants"] = _adopt_seed_variants(existing=existing_variants, incoming=adoptable_variants)
        elif not existing_variants:
            seed_data["variants"] = adoptable_variants

    pending_row = dict(row)
    pending_row["seed_data"] = seed_data
    if should_suppress_stale_description_fallback(pending_row):
        seed_data.pop("description", None)
        for variant in _seed_variants(seed_data):
            if isinstance(variant, dict):
                variant.pop("description", None)

    # PRICE AND AVAILABILITY ARE FACTS WITH A SHELF LIFE, NOT CURATED COPY.
    #
    # This block used to be `price_amount = COALESCE(price_amount, :price_amount)`
    # in the SQL — "write the fresh value only if the stored one is NULL". Since a
    # seed almost always HAS a price, the refresh re-fetched the live page, wrote
    # the new price into seed_data["snapshot"], and then discarded it for the column
    # every consumer reads. Measured 2026-08-21 over 81 live K-beauty PDPs: 12.3%
    # price drift, 11.1% listed-in-stock-but-live-out-of-stock, none of it fixable
    # by any number of refresh runs.
    #
    # 🚨 WHAT THE FIRST VERSION OF THIS FIX GOT WRONG, because the shape of the
    # correction is dictated by it. It gated on `snap_price_currency is None` and on
    # `snap_availability is None`, having read `_extract_from_html`. Neither is ever
    # None by the time it arrives here — the CALLER post-processes both:
    #   * services/external_offers_service.resolve_external_offer FABRICATED a
    #     currency when extraction found none: `"JPY" if market=="JP" else "USD"`.
    #     (Fixed since: an unread currency now voids the amount and arrives here as
    #     `skipped_unreadable` / `currency_unread`. The guards below stay: the stored
    #     rows it wrote are still in the table.)
    #     `_detect_currency_from_text` has no `₩`/KRW case, so a Korean page priced
    #     ₩24,000 arrives as 24000.0 **USD**. The old COALESCE kept the stored KRW;
    #     a naive fix writes the fabricated USD and reports it as a correction.
    #   * availability is stored as `extracted.get("availability") or "unknown"`, so
    #     "no observation" arrives as the literal string "unknown" — and
    #     services/beauty_external_ranking maps anything outside
    #     {out_of_stock, outofstock, sold_out} to inventory 999, i.e. IN STOCK. So
    #     writing "unknown" over a known out_of_stock serves it as purchasable: the
    #     exact defect this change exists to remove.
    # Read the producer, not just the extractor.
    #
    # Resolved in Python rather than SQL so the decision is visible to callers (the
    # `price_refresh` / `availability_refresh` reports the sweep counts) and
    # reachable by a test. The statement below is asserted COALESCE-free for these
    # columns in tests/test_external_seed_refresh_price.py — the harness stubs the
    # executor, so without that assertion a re-COALESCE mutant stays green.
    # `_as_price` (module level) refuses NaN/inf as well as non-numbers; see its note.
    prev_amount = _as_price(row.get("price_amount"))
    prev_currency = (str(row.get("price_currency") or "").strip().upper() or None)
    fresh_amount = _as_price(snap_price_amount)
    fresh_currency = (str(snap_price_currency or "").strip().upper() or None)

    # A SCRAPED REFRESH MAY CORRECT AN AMOUNT. IT MAY NOT REDENOMINATE AN OFFER.
    #
    # Because the currency reaching us may be a market-derived default rather than an
    # observation (see above), a disagreement between stored and fresh currency is not
    # evidence the merchant changed currency — it is more likely evidence we failed to
    # read one. Refusing the whole pair is the only safe reading, and it is reported
    # rather than swallowed so the rate is measurable. A genuine merchant currency
    # change therefore needs a human, which is the right cost: the alternative is
    # silently restating a ₩24,000 product as $24,000.
    # WHY the page gave no amount, when it carried a price we would not read: an ambiguous
    # separator ("1,234" with no locale signal), two numbers in one field, or no readable
    # currency (`resolve_external_offer` no longer invents one). Counted apart from
    # `unavailable` (the page had no price at all) because the fix is in the extractor.
    price_read = evidence.get("price_read") if isinstance(evidence, dict) else None
    unreadable_reason = (
        str(price_read.get("status") or "")
        if isinstance(price_read, dict) and price_read.get("status") not in (None, "", "parsed", "empty")
        else None
    )
    if not read_the_served_product:
        # NOT A READ OF THE PRODUCT WE SERVE, so the page's price is not this seed's: it may be
        # another product's (a canonical or a redirect naming another handle), a challenge page's,
        # a cached copy's, or a page we cannot tell is the product (no handle in the URL). The
        # stored pair stands. Counted apart from every other status, which describe a READ.
        next_amount, next_currency = prev_amount, prev_currency
        # Refused by the ambiguous-price guard (`on`): its own status, counted apart from `not_read`.
        price_status = "skipped_ambiguous_product" if ambiguous_refused else "not_read"
    elif fresh_amount is None and unreadable_reason:
        next_amount, next_currency = prev_amount, prev_currency
        price_status = "skipped_unreadable"
    elif fresh_amount is None:
        next_amount, next_currency = prev_amount, prev_currency
        price_status = "unavailable"
    elif fresh_amount <= 0:
        # `price: 0` IS A DOCUMENTED BROKEN-OFFER SHAPE IN THIS CATALOG, not a free
        # product. An unrenderable or sold-out PDP that emits
        # `product:price:amount = 0` arrives here as a clean 0.0 — and "$0 / EUR price for US users"
        # is recorded a few hundred lines up as an OBSERVED production symptom, not a
        # hypothetical. The old COALESCE preserved the stored price in this cell, so
        # writing it would be a regression introduced by the very change meant to make
        # prices trustworthy — and it lands hardest on the out-of-stock cohort this
        # work targets. Negative is unreachable (utils/crawled_price refuses a minus
        # sign) but is covered by the same comparison rather than left to be discovered.
        next_amount, next_currency = prev_amount, prev_currency
        price_status = "skipped_non_positive"
    elif fresh_currency is None:
        next_amount, next_currency = prev_amount, prev_currency
        price_status = "skipped_incomplete_pair"
    elif prev_currency is not None and fresh_currency != prev_currency:
        # A scraped read never redenominates a stored price, not even to heal a currency off the
        # registry: a misread currency is far likelier than a merchant changing one (a KRW page
        # once arrived as a USD amount). A seed stuck in such a currency heals on re-create.
        next_amount, next_currency = prev_amount, prev_currency
        price_status = "skipped_currency_mismatch"
    elif prev_currency is None and foreign_seed_currencies([fresh_currency], stored=stored_variant_currencies):
        # An empty row currency is filled only under the shared seed-currency rule
        # (region_pricing.foreign_seed_currencies): a served or acquisition market's currency, and
        # the one the stored variants are priced in when they state one. It used to fill from any
        # read, so a geo-served CAD page priced a US-filed seed in CAD (reported `filled`).
        next_amount, next_currency = prev_amount, prev_currency
        price_status = "skipped_currency_mismatch"
    else:
        next_amount, next_currency = fresh_amount, fresh_currency
        if prev_amount is None:
            # First fill is not drift. Counting it as such would inflate the staleness
            # rate the sweep reports, which is the number this whole lane is judged on.
            price_status = "filled"
        elif abs(fresh_amount - prev_amount) >= 0.005:
            price_status = "applied"
        else:
            # Currency case-normalization ('usd' -> 'USD') lands here on purpose: the
            # WRITE is desirable, but it is not a price change and must not be counted.
            price_status = "unchanged"

    # KNOWN BEHAVIOUR CHANGE, stated rather than discovered later. The PATCH route
    # above lets an employee set price_amount/price_currency/availability directly.
    # Under the old COALESCE those edits were permanent, because the refresh could
    # never overwrite a non-NULL value — a side effect of the bug, not a designed
    # override. They are now superseded by the next successful refresh. That is the
    # intended direction for a perishable fact (a hand-typed price goes stale like any
    # other), but there is no real override mechanism to fall back on: unlike the
    # description, which has _set_manual_seed_description_override, price has none, and
    # external_offer_snapshots.override_price_amount is applied only in to_public().
    # Follow-up: give price a first-class override flag the refresh honours.
    # Availability: "unknown" is the producer's way of saying it saw nothing, so it is
    # NOT an observation and must never overwrite a known state (see the block above).
    prev_availability = (str(row.get("availability") or "").strip() or None)
    _fresh_availability_raw = str(snap_availability or "").strip()
    fresh_availability = (
        _fresh_availability_raw
        if _fresh_availability_raw.lower() not in _NO_AVAILABILITY_OBSERVATION
        else None
    )
    next_availability = fresh_availability or prev_availability
    if not read_the_served_product:
        # Same rule as the price: a page that is not the served product says nothing about its stock.
        next_availability = prev_availability
        availability_status = "not_read"
    elif fresh_availability is None:
        availability_status = "unavailable"
    elif prev_availability is None:
        availability_status = "filled"
    elif fresh_availability != prev_availability:
        availability_status = "applied"
    else:
        availability_status = "unchanged"

    availability_refresh = {
        "status": availability_status,
        "changed": availability_status == "applied",
        "previous": prev_availability,
        "availability": next_availability,
    }

    price_refresh = {
        "status": price_status,
        **({"reason": unreadable_reason} if price_status == "skipped_unreadable" else {}),
        "changed": price_status == "applied",
        "previous_amount": prev_amount,
        "previous_currency": prev_currency,
        "amount": next_amount,
        "currency": next_currency,
    }

    # CLEAR THE BLOCKER THIS REFRESH IS THE RECOMMENDED FIX FOR.
    #
    # `stale_snapshot` (services/external_referral_readiness) is raised when the CONTENT is
    # older than EXTERNAL_REFERRAL_STALE_DAYS, it is marked `auto_fixable: True`, and its
    # `recommended_action` is literally "Refresh the seed snapshot". It reads
    # `snapshot.extracted_at` via `get_content_extracted_at`, which has NO fallback by
    # design -- and until now this function wrote only `snapshot.refreshed_at`. So the gate
    # recommended an action that could not clear it, and `auto_fixable` was untrue: a seed
    # could be refreshed successfully every night and stay blocked forever.
    #
    # GATED TWICE, because the failure mode of getting this wrong is the one this whole lane
    # exists to prevent -- a stale price presented as freshly verified:
    #   * `reached_served_origin` -- a cached-snapshot fallback (timeout, TLS, robots) runs
    #     this same success path without contacting anyone, and must never clear a blocker;
    #   * the price status -- we only claim an extraction when the amount we now STORE came
    #     off the page. Refusing to write a reading and then calling the row fresh would
    #     vouch for the previous price.
    # A row we can never read a price from therefore stays blocked, which is the correct
    # direction to be wrong in: it withholds a row rather than quoting a number we did not
    # re-read.
    #
    # AND ON THE VARIANTS, because the builders serve those, not the columns. `_seed_primary_price`
    # reads `seed_data.variants[]` first and every served variant carries its own price and stock,
    # so a stamp over re-read COLUMNS vouched for variant values nobody re-read: the gate said
    # healthy and the offer carried the old price with `price_trusted: true`. The reconcile below
    # writes what was re-read into the variants in this same UPDATE. When a stored variant that
    # carries a price or stock was NOT re-read (a multi-variant row whose page listed other ids
    # or one offer), the row is not fresh -- and a stamp an earlier refresh left behind is
    # REMOVED, since it made the same unearned claim. The gate then serves the row for recall
    # with `live_quote_required` instead of quoting a sibling's stale price as trusted.
    price_re_read = price_status in _PRICE_STATUSES_THAT_RE_READ_THE_STORED_PRICE
    variant_refresh: Dict[str, Any] = {"status": "not_read"}
    if read_the_served_product:
        # THE LIST THE BUILDER SERVES, wherever it lives. `routes/agent_api._seed_variants` (and
        # `services/external_seed_stock`) fall back to `snapshot.variants` when the seed has no
        # top-level list; reconciling only the top level left that list stale AND stamped fresh.
        served_container = _served_variant_container(seed_data)
        reconciled, variant_refresh = _reconcile_seed_variants_with_read(
            [v for v in (served_container.get("variants") or []) if isinstance(v, dict)],
            snap_variants or [],
            product_amount=next_amount if price_re_read else None,
            product_currency=next_currency,
            product_availability=fresh_availability,
            census=snap_variant_census,
            refused_currencies=foreign_currencies,
            product_title=seed_data.get("title") or snap_title,
        )
        if reconciled:
            served_container["variants"] = reconciled
        variant_refresh["served_from"] = "snapshot" if served_container is not seed_data else "seed_data"
        if fresh_availability:
            # The top-level copies are the same fact; see `services/external_seed_stock`.
            seed_data["availability"] = fresh_availability
            state = normalize_availability(fresh_availability)
            if state in (IN_STOCK, OUT_OF_STOCK):
                seed_data["in_stock"] = state == IN_STOCK
        variant_refresh["status"] = (
            "all_re_read" if not variant_refresh["not_re_read_count"] else "not_all_re_read"
        )
        seed_data["snapshot"]["variant_refresh"] = variant_refresh
        # `variant_refresh` is rewritten every run, so the next no-change night would blank
        # the before/after record of an overwrite. Keep the LAST run that wrote anything,
        # bounded, until a later write replaces it.
        if variant_refresh.get("replaced"):
            seed_data["snapshot"]["variant_refresh_last_write"] = {
                "at": _to_iso(datetime.now(timezone.utc)),
                "replaced": variant_refresh["replaced"][:50],
            }
    if catalogue_read is not None and variant_refresh.get("not_re_read_count"):
        # A CATALOGUE READ THAT CANNOT RE-READ EVERY STORED VARIANT IS NOT USED. It would remove the
        # `extracted_at` stamp below, and the lane would be back tomorrow and remove it again, so a row
        # whose variants the catalogue cannot match (positional or SKU keys) would never be fresh.
        # Nothing has been written yet: the page is read instead, in this call, as without the lane.
        result = await _refresh_external_seed_by_id(seed_id, max_wait=max_wait, page_read_column=page_read_column)
        result["catalogue_fallback"] = "not_all_re_read"
        # What the discarded catalogue pass would have done, for the operator (never written).
        result["catalogue_discarded"] = {
            "price_refresh": price_refresh,
            "not_re_read_count": variant_refresh.get("not_re_read_count"),
        }
        return result
    if read_the_served_product:
        if price_re_read and not variant_refresh.get("not_re_read_count"):
            # A catalogue read is as fresh as its fetch, not as the row's turn in the queue.
            seed_data["snapshot"]["extracted_at"] = _to_iso(
                (getattr(snapshot, "last_checked_at", None) if not content_read else None)
                or datetime.now(timezone.utc)
            )
        elif price_re_read or price_status.startswith("skipped_") or variant_refresh.get("not_re_read_count"):
            # A price this run refused to take (a CAD read of a USD row is `skipped_currency_mismatch`),
            # or a stored variant it did not re-read: the stamp an earlier refresh left behind would
            # vouch for values nobody re-read tonight.
            seed_data["snapshot"].pop("extracted_at", None)

    if ambiguous_refused:
        # A price this run refused as ANOTHER product's (`on`): the stamp an earlier read left would vouch for a
        # stored price this page says may be a component's, as for any refused price above.
        seed_data["snapshot"].pop("extracted_at", None)

    if handleless_read is not None:
        # NOTHING ABOUT THE DECISION IS WRITTEN TO THE ROW: `seed_data` reaches partner agents whole (the gateway's
        # product builder keeps unknown keys), and refusal reasons are internal state. It is counted per host by the
        # batch, from this result.
        handleless_read["would_flip_healthy"] = bool(handleless_read.get("would_read")) and _content_stale_for_serving(
            _ensure_json_obj(row.get("seed_data"))
        )

    served_canonical, served_domain = _next_served_canonical(
        row,
        dest,
        canonical_url,
        domain,
        read_the_served_product=read_the_served_product,
    )
    # THE PAGE READ THE CATALOGUE LANE DEFERS TO every `page_max_age_days()`. A catalogue read moves
    # `last_crawled_at` without reading the page, so it hands the page read that column held (SET reads
    # the row as it was before this statement) to `last_page_read_at`, where no other writer goes.
    page_read_set = ""
    if page_read_column and read_the_served_product:
        page_read_set = (
            ",\n            last_page_read_at = NOW()" if content_read
            else ",\n            last_page_read_at = COALESCE(last_page_read_at, last_crawled_at)"
        )

    await _execute_seed_data_stmt(
        """
        UPDATE external_product_seeds
        -- THE SERVED URL MOVES ONLY FROM WHAT THIS REFRESH READ. Both CASEs test the row's
        -- canonical as it was before this statement (Postgres evaluates SET against the old
        -- row), so a concurrent writer -- `scripts/ops/reset_unreadable_canonical_urls.py` -- that
        -- changed it after our read is never undone by writing our stale copy back.
        SET canonical_url = CASE WHEN canonical_url IS NOT DISTINCT FROM :read_canonical_url
                                 THEN :canonical_url ELSE canonical_url END,
            domain = CASE WHEN canonical_url IS NOT DISTINCT FROM :read_canonical_url
                          THEN :domain ELSE domain END,
            title = COALESCE(title, :title),
            image_url = COALESCE(image_url, :image_url),
            price_amount = :price_amount,
            price_currency = :price_currency,
            availability = :availability,
            seed_data = :seed_data,
            updated_at = NOW(),
            -- WE SPENT THIS ROUND'S REQUEST ON THIS ROW. Advances on every terminal outcome
            -- (see _stamp_crawl_attempt), which is what keeps a permanently-dead seed from
            -- sitting at the head of the queue forever. Orders the queue; proves nothing.
            last_crawl_attempt_at = NOW(),
            -- WE ACTUALLY READ THE PRICE, FROM THE URL WE SERVE. Gated on exactly the
            -- predicate `destination_checked_at` is gated on, because it is the same claim
            -- about the same fetch. A cached-snapshot fallback keeps the OLD value rather
            -- than taking NOW() -- if it took NOW(), the hosts we can never read would be
            -- stamped fresh on every run and sorted to the BACK of the queue permanently,
            -- which is the starvation this column exists to remove, wearing a new hat.
            last_crawled_at = CASE
                WHEN CAST(:read_the_served_product AS BOOLEAN) THEN NOW()
                ELSE last_crawled_at
            END"""
        + page_read_set
        + """
        WHERE id = :id
        """,
        {
            "id": seed_id,
            "read_the_served_product": bool(read_the_served_product),
            "read_canonical_url": row.get("canonical_url"),
            "canonical_url": served_canonical,
            "domain": served_domain,
            # The row's columns fill an EMPTY title / image (COALESCE above) and serving falls back to them: only from
            # a page that is the served product, as the copy above.
            "title": None if (content_read and not page_read_is_the_product) else snap_title,
            "image_url": None if (content_read and not page_read_is_the_product) else snap_image_url,
            "price_amount": next_amount,
            "price_currency": next_currency,
            "availability": next_availability,
            "seed_data": _seed_data_payload(seed_data),
        },
    )

    # THE FETCH REACHED THE ORIGIN, so it is an observation and it may stamp the liveness
    # columns — the ONLY writer allowed to, which is what makes `destination_checked_at`
    # answerable ("when did we last see this URL") where `updated_at` never was.
    #
    # Classified from `observed`, the real HTTP status and FINAL url, NOT from
    # `snapshot.canonical_url`: the page's self-declared canonical can point at a sibling
    # handle for perfectly live products, and a `redirected_off_product` verdict is one of the
    # two that can eventually retire a seed. A guess must never be able to do that.
    destination_refresh: Dict[str, Any] = {"status": "not_observed"}
    if catalogue_read is not None:
        # The sweep's rule for a handle its catalogue lists: an observation (live, no HTTP status),
        # for the served URL only. Like every refresh observation it is never corroborated, so it
        # can reset a streak and never advance one.
        if observation is None:
            destination_refresh = {"status": "not_observed", "reason": "not_the_served_url"}
        else:
            destination_refresh = await destination_liveness.record_destination_observation(
                seed_id, observation
            )
    # ONLY JUDGE THE URL WE ACTUALLY SERVE. This function fetches `destination_url`, but the
    # readiness gate and the sweep both resolve a seed to `canonical_url or destination_url`
    # — and this very function writes `canonical_url` from the fetched page a few lines up, so
    # the two drift apart by design. Recording a verdict from the wrong one is how a seed whose
    # served link is healthy gets marked dead because a legacy `destination_url` 404s.
    # When they differ, the sweep observes the served URL; saying nothing here is correct.
    # `served_url` and `observation` are the HOISTED values from above; recomputing them here
    # is what would let the stamp and the verdict disagree.
    elif observed.get("status_code") is None:
        # The fetch never reached the origin (or came from the snapshot cache), so there is
        # nothing to record. Distinct from the case below, and the drift report says which.
        destination_refresh = {"status": "not_observed", "reason": "no_origin_response"}
    elif not _same_destination(dest, served_url):
        destination_refresh = {"status": "not_observed", "reason": "not_the_served_url"}
    else:
        assert observation is not None  # same branch conditions as the hoist above
        destination_refresh = await destination_liveness.record_destination_observation(
            seed_id, observation
        )
        # THIS PATH RECORDS, IT NEVER RETIRES. A refresh sees one URL and one status code;
        # it has not read the brand's catalogue, so it cannot tell a deleted product from a
        # WAF that answers 404 to an unfamiliar client. `record_destination_observation`
        # enforces that (an uncorroborated verdict holds the streak), and the retirement call
        # is deliberately absent here rather than left in behind a condition that cannot fire
        # — an unreachable retirement reads like a live one to the next person.
        # Retirement belongs to jobs/external_seed_destination_sweep, which has stage 1.

    # The seed is committed; now make the buyer-facing surfaces agree with it. See the helper
    # for why this is gated on a price we actually re-read, and why `unchanged` is included.
    projection: Dict[str, int] = {}
    # BOTH conjuncts, matching the `extracted_at` stamp above. A cache-served fallback (a quarter
    # of rows on 09-05) also yields `unchanged`, and projecting it would stamp
    # catalog_offers.updated_at = NOW() on a row nobody re-read — claiming a freshness we did not
    # earn, which is exactly what the projection exists to stop.
    # ONLY A SERVED SEED PROJECTS (FIX_PLAN D-11): a refreshed draft, or any non-active seed, is re-read but
    # its price is not put on the canonical's live offers; publishing projects it.
    if (
        read_the_served_product
        and price_status in _PRICE_STATUSES_THAT_RE_READ_THE_STORED_PRICE
        and _seed_status_of(row) == "active"
    ):
        projection = await _project_refreshed_seed_to_serving_surfaces(
            seed_id,
            price_source="refresh",
            # The reader substitutes the market's currency when the page names none; that is not
            # a reading, and the attached lane refuses it (external_offers_service).
            currency_read=isinstance(evidence, dict)
            and evidence.get("price_currency_source") == "page",
            # Only a stock statement this run read (filled / applied / unchanged); `unavailable` (the page
            # stated none) and `not_read` pass None, so the offer keeps its availability.
            availability_stated=(
                next_availability if availability_status in _AVAILABILITY_STATUSES_THAT_READ_A_STATEMENT else None
            ),
        )

    return {
        "status": "success",
        "projection": projection,
        "seed_id": seed_id,
        "market": market,
        "tool": tool,
        "dest": dest,
        # THE URL WE SERVE, not the page's claim: the refresh route mints its redirect from it.
        "canonical_url": served_canonical,
        "domain": domain,
        "seed_data": seed_data,
        # The page's title, when it was a variant's option label and was not written.
        "snapshot_title_refused": snapshot_title_refused,
        # The page's variants, when they were priced in a currency this seed may not store.
        "variant_adoption_refused": variant_adoption_refused,
        # DID THIS "SUCCESS" ACTUALLY CONTACT THE ORIGIN? Often not, and the status alone
        # cannot say. `resolve_external_offer` honours `raise_on_unavailable` ONLY in its
        # `except ExternalOfferUnavailable` arm; anything else — a timeout, TLS, robots, and
        # now a `CrawlDelayTooLong` skip — falls into its generic `except Exception`, which
        # hands back the CACHED snapshot. This whole success path then runs having contacted
        # nobody, and the batch counts the row as `refreshed`.
        #
        # The freshness guards already hold (`observed["status_code"] is None` withholds
        # `last_crawled_at`, `destination_checked_at` and the verdict), so nothing is
        # fabricated. What was missing is any signal an OPERATOR can see: a run in which a
        # hostile robots.txt voided every row reported exactly like a complete one. Same
        # reasoning as `stopped_early`/`skipped_for_budget` on the batch summary.
        "snapshot_from_cache": bool(observed.get("from_cache")),
        # Which reader priced this row: a page read, or the batch's catalogue lane.
        "read_source": "page" if catalogue_read is None else (getattr(snapshot, "evidence", None) or {}).get("read_source"),
        # Why a catalogue read the batch handed over was not used (the page was read instead), or None.
        "catalogue_fallback": catalogue_fallback,
        # Drift report. The batch runner sums these so "we re-crawled N seeds" can
        # be stated as "N re-crawled, M prices actually moved" — the difference is
        # the whole point of the refresh existing.
        "price_refresh": price_refresh,
        "availability_refresh": availability_refresh,
        "variant_refresh": variant_refresh,
        "destination_refresh": destination_refresh,
        # What the handle-less read rule decided (`_handleless_read_outcome`), or None: the flag is off, or the
        # served URL names a handle. The batch counts it once per row, from here.
        "handleless_read": handleless_read,
        # What the ambiguous-price guard decided (EXTERNAL_SEED_AMBIGUOUS_PRICE_GUARD shadow / on), only for a page
        # with several priced products or a listing; absent otherwise, so `off` returns exactly what it did.
        **({"ambiguous_price": ambiguous_price} if ambiguous_price is not None else {}),
        "attached_product_key": row.get("attached_product_key"),
        "attached_variant_id": row.get("attached_variant_id"),
        "disclosure_text": row.get("disclosure_text") or seed_data.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT,
        "utm_template": row.get("utm_template") or seed_data.get("utm_template"),
    }


@router.post("/external-seeds/{seed_id}/refresh")
async def refresh_external_seed(
    seed_id: str,
    request: Request,
    current_user: dict = Depends(get_current_employee),
):
    refreshed = await _refresh_external_seed_by_id(seed_id)
    if refreshed.get("status") == "degraded":
        return refreshed
    redirect_url, redirect_refused = await _redirect_url_or_market_refusal(
        request=request,
        market=refreshed["market"],
        tool=refreshed["tool"],
        destination_url=refreshed["canonical_url"] or refreshed["dest"],
        utm_template=refreshed["utm_template"],
        ctx={
            "seedId": seed_id,
            **({"productKey": refreshed["attached_product_key"]} if refreshed["attached_product_key"] else {}),
            **({"variantId": refreshed["attached_variant_id"]} if refreshed["attached_variant_id"] else {}),
        },
    )
    return {
        "status": "success",
        "action": {
            "type": "redirect",
            "redirect_url": redirect_url,
            "disclosure_text": refreshed["disclosure_text"],
            **_redirect_refused_fields(redirect_refused),
        },
    }


class AttachSeedRequest(BaseModel):
    product_key: str = Field(..., min_length=3)
    variant_id: Optional[str] = None


async def _set_seed_attachment(
    *, seed_id: str, product_key: Optional[str], variant_id: Optional[str], current_user: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Attach a seed to a canonical product, or detach it (`product_key` None), under the approval rule (review P2-A).

    Which product a seed's offer hangs on is CONTENT (`attached_product_key` is in `_seed_content_fingerprint`), so
    this door follows the PATCH's rule and no role can put an attachment in front of buyers alone:
      * a LIVE seed is never re-attached in place: the change is saved as a REVISION draft authored by the actor,
        the live seed is untouched, and another staff reviewer's approval puts it live;
      * any other seed (a draft, a disabled one) changes in place and the actor becomes one of its authors, who may
        not publish or approve it;
      * a call that changes nothing writes nothing, so it makes nobody an author.
    """
    row = await database.fetch_one("SELECT * FROM external_product_seeds WHERE id = :id", {"id": seed_id})
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    row = dict(row)
    unchanged = (
        _norm_text(row.get("attached_product_key")) == _norm_text(product_key)
        and _norm_text(row.get("attached_variant_id")) == _norm_text(variant_id)
    )
    if unchanged:
        return {"status": "success"}
    values = {"attached_product_key": product_key, "attached_variant_id": variant_id}
    editor_stamp = _seed_creator_stamp(current_user)
    if _seed_status_of(row) == "active":
        revision_id = await _insert_seed_revision(
            live_row=row, values=values, seed_data=_ensure_json_obj(row.get("seed_data")), created_by=editor_stamp,
            price_edited=False,
        )
        return {
            "status": "success",
            "revision": {"seed_id": revision_id, "seed_status": NEW_EMPLOYEE_SEED_STATUS, "revision_of": seed_id},
        }
    authors = _merge_seed_authors(row.get("created_by_employee_id"), editor_stamp)
    await _write_seed_against_snapshot(
        row,
        f"""
        UPDATE external_product_seeds
        SET attached_product_key = :attached_product_key,
            attached_variant_id = :attached_variant_id,
            {_AUTHORS_SET_CLAUSE},
            updated_at = NOW()
        WHERE id = :id
        """,
        {**values, "created_by_employee_id": authors, "id": seed_id},
    )
    return {"status": "success"}


@router.post("/external-seeds/{seed_id}/attach")
async def attach_external_seed(
    seed_id: str,
    body: AttachSeedRequest,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    pk = (body.product_key or "").strip()
    if pk.count("|") != 2:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")
    vid = (body.variant_id or "").strip() or "∅"
    return await _set_seed_attachment(seed_id=seed_id, product_key=pk, variant_id=vid, current_user=current_user)


@router.post("/external-seeds/{seed_id}/detach")
async def detach_external_seed(
    seed_id: str,
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    return await _set_seed_attachment(seed_id=seed_id, product_key=None, variant_id=None, current_user=current_user)


@router.get("/external-seeds/{seed_id}/resolve-subject")
async def resolve_external_seed_subject(
    seed_id: str,
    current_user: dict = Depends(get_current_employee),
):
    """
    Convenience helper for the Employee Portal to resolve the canonical PDP subject for an external seed.

    Returns:
    - product_key (when attached)
    - product_group_id (best-effort; may be null when grouping table is unavailable)
    """
    await _ensure_external_seeds_table()
    row = await database.fetch_one(
        "SELECT id, attached_product_key, attached_variant_id FROM external_product_seeds WHERE id = :id",
        {"id": seed_id},
    )
    if not row:
        raise HTTPException(status_code=404, detail="SEED_NOT_FOUND")
    r = dict(row)
    product_key = (r.get("attached_product_key") or "").strip() or None
    attached_variant_id = (r.get("attached_variant_id") or "").strip() or None
    if product_key:
        attached_variant_id = attached_variant_id or "∅"

    product_group_id: Optional[str] = None
    debug_errors: List[str] = []
    if product_key and product_key.count("|") == 2:
        try:
            parts = [p.strip() for p in product_key.split("|")]
            merchant_id, platform, platform_product_id = parts
            pg_row = await database.fetch_one(
                """
                SELECT product_group_id
                FROM product_group_members
                WHERE merchant_id = :merchant_id
                  AND platform = :platform
                  AND platform_product_id = :platform_product_id
                LIMIT 1
                """,
                {
                    "merchant_id": merchant_id,
                    "platform": platform,
                    "platform_product_id": platform_product_id,
                },
            )
            if pg_row and pg_row.get("product_group_id"):
                product_group_id = str(pg_row["product_group_id"])
        except Exception as exc:
            debug_errors.append(f"resolve_product_group_failed: {str(exc)[:200]}")

    return {
        "status": "degraded" if debug_errors else "success",
        "seed_id": seed_id,
        "product_key": product_key,
        "attached_variant_id": attached_variant_id,
        "product_group_id": product_group_id,
        **({"debug_errors": debug_errors} if debug_errors else {}),
    }


@router.get("/{product_key}/external-links")
async def list_attached_external_links(
    product_key: str,
    request: Request,
    variant_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_employee),
):
    await _ensure_external_seeds_table()
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts

    values: Dict[str, Any]
    where: str

    if _is_external_seed_product_key(merchant_id=merchant_id, platform=platform):
        values = {"external_product_id": platform_product_id, "pk": product_key, "limit": limit}
        where = (
            f"status IN {_LISTED_LINK_STATUSES_SQL} AND (external_product_id = :external_product_id OR (seed_data->>'external_product_id') = :external_product_id)"
        )
        where += " AND (attached_product_key IS NULL OR attached_product_key = :pk)"
        if variant_id:
            values["vid"] = str(variant_id).strip()
            where += " AND COALESCE(attached_variant_id, '∅') = :vid"
        try:
            rows = await database.fetch_all(
                f"""
                SELECT id, market, tool, destination_url, canonical_url, domain, title, image_url,
                       price_amount, price_currency, availability,
                       utm_template, partner_type, disclosure_text,
                       seed_data,
                       notes, attached_variant_id, created_at, status
                FROM external_product_seeds
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT :limit
                """,
                values,
            )
        except Exception:
            where = f"status IN {_LISTED_LINK_STATUSES_SQL} AND external_product_id = :external_product_id"
            where += " AND (attached_product_key IS NULL OR attached_product_key = :pk)"
            if variant_id:
                where += " AND COALESCE(attached_variant_id, '∅') = :vid"
            rows = await database.fetch_all(
                f"""
                SELECT id, market, tool, destination_url, canonical_url, domain, title, image_url,
                       price_amount, price_currency, availability,
                       utm_template, partner_type, disclosure_text,
                       seed_data,
                       notes, attached_variant_id, created_at, status
                FROM external_product_seeds
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT :limit
                """,
                values,
            )
    else:
        values = {"pk": product_key, "limit": limit}
        where = f"attached_product_key = :pk AND status IN {_LISTED_LINK_STATUSES_SQL}"
        if variant_id:
            values["vid"] = str(variant_id).strip()
            where += " AND attached_variant_id = :vid"

        rows = await database.fetch_all(
            f"""
            SELECT id, market, tool, destination_url, canonical_url, domain, title, image_url,
                   price_amount, price_currency, availability,
                   utm_template, partner_type, disclosure_text,
                   seed_data,
                   notes, attached_variant_id, created_at, status
            FROM external_product_seeds
            WHERE {where}
            ORDER BY created_at DESC
            LIMIT :limit
            """,
            values,
        )

    items = []
    for r in rows:
        r = dict(r)
        seed_data = _ensure_json_obj(r.get("seed_data"))
        merchant_display_name = _seed_merchant_display_name(seed_data, r.get("domain"))
        redirect_url, redirect_refused = await _redirect_url_or_market_refusal(
            request=request,
            market=r.get("market"),
            tool=r.get("tool"),
            destination_url=r.get("canonical_url") or r.get("destination_url"),
            utm_template=r.get("utm_template"),
            ctx={
                "seedId": r.get("id"),
                "productKey": product_key,
                "variantId": r.get("attached_variant_id") or "∅",
            },
        )
        disclosure_text = r.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT
        items.append(
            {
                "id": r.get("id"),
                "market": r.get("market"),
                "tool": r.get("tool"),
                "utm_template": r.get("utm_template"),
                "partner_type": r.get("partner_type"),
                "disclosure_text": disclosure_text,
                "destination_url": r.get("destination_url"),
                "canonical_url": r.get("canonical_url"),
                "domain": r.get("domain"),
                "title": r.get("title"),
                "image_url": r.get("image_url"),
                "merchant_display_name": merchant_display_name,
                "price": _seed_primary_price(r, seed_data),
                "availability": r.get("availability"),
                "notes": r.get("notes"),
                "attached_variant_id": r.get("attached_variant_id") or "∅",
                "created_at": r.get("created_at").isoformat() if r.get("created_at") else None,
                # A draft is listed so the link an employee just added does not vanish, and marked so the
                # panel can say it is not served until it is published (NEW_EMPLOYEE_SEED_STATUS).
                "status": _seed_status_of(r),
                "is_draft": _seed_status_of(r) == NEW_EMPLOYEE_SEED_STATUS,
                "action": {"type": "redirect", "redirect_url": redirect_url, "disclosure_text": disclosure_text, **_redirect_refused_fields(redirect_refused)},
            }
        )
    return {"status": "success", "items": items}


class CreateAttachedExternalLinkRequest(BaseModel):
    destination_url: str = Field(..., min_length=1)
    market: Optional[str] = None
    tool: Optional[str] = None
    variant_id: Optional[str] = None
    notes: Optional[str] = None
    utm_template: Optional[str] = None
    partner_type: Optional[str] = None
    disclosure_text: Optional[str] = None


@router.post("/{product_key}/external-links")
async def create_attached_external_link(
    product_key: str,
    body: CreateAttachedExternalLinkRequest,
    request: Request,
    current_user: dict = Depends(get_current_employee),
):
    pk = (product_key or "").strip()
    if pk.count("|") != 2:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")
    return await create_external_seed(
        CreateExternalSeedRequest(
            destination_url=body.destination_url,
            market=body.market,
            tool=body.tool,
            notes=body.notes,
            utm_template=body.utm_template,
            partner_type=body.partner_type,
            disclosure_text=body.disclosure_text,
            attach_product_key=pk,
            attach_variant_id=(body.variant_id or "∅"),
        ),
        request=request,
        current_user=current_user,
    )


class SetPrimaryOfferRequest(BaseModel):
    offer_id: str = Field(..., min_length=1)
    offer_type: str = Field(..., min_length=1)


def _build_merchant_offer(
    *,
    product_key: str,
    merchant_id: str,
    platform: str,
    platform_product_id: str,
    product_data: Dict[str, Any],
) -> Dict[str, Any]:
    summary = _extract_product_summary(product_data, platform_product_id)
    variants = summary.get("variants") or []
    return {
        "id": product_key,
        "source": "merchant_product",
        "product_key": product_key,
        "merchant_id": merchant_id,
        "platform": platform,
        "platform_product_id": platform_product_id,
        "product_id": summary.get("product_id") or platform_product_id,
        "title": summary.get("title"),
        "image_url": summary.get("image_url"),
        "price": {"amount": summary.get("price"), "currency": summary.get("currency")},
        "availability": summary.get("availability"),
        "variants_count": len(variants),
    }


async def _build_external_seed_offers(
    *,
    product_key: str,
    request: Request,
    variant_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    await _ensure_external_seeds_table()
    values: Dict[str, Any] = {"pk": product_key}
    where = "attached_product_key = :pk AND status = 'active'"
    if variant_id:
        values["vid"] = str(variant_id).strip()
        where += " AND attached_variant_id = :vid"

    rows = await database.fetch_all(
        f"""
        SELECT
          id, market, tool, destination_url, canonical_url, domain, title, image_url,
          price_amount, price_currency, availability,
          utm_template, partner_type, disclosure_text,
          seed_data,
          attached_variant_id, created_at, updated_at
        FROM external_product_seeds
        WHERE {where}
        ORDER BY created_at DESC
        """,
        values,
    )

    offers: List[Dict[str, Any]] = []
    for r in rows:
        r = dict(r)
        seed_data = _ensure_json_obj(r.get("seed_data"))
        redirect_url, redirect_refused = await _redirect_url_or_market_refusal(
            request=request,
            market=r.get("market"),
            tool=r.get("tool"),
            destination_url=r.get("canonical_url") or r.get("destination_url"),
            utm_template=r.get("utm_template") or seed_data.get("utm_template"),
            ctx={
                "seedId": r.get("id"),
                "productKey": product_key,
                "variantId": r.get("attached_variant_id") or "∅",
            },
        )
        disclosure_text = r.get("disclosure_text") or seed_data.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT
        offers.append(
            {
                "id": r.get("id"),
                "source": "external_seed",
                "seed_id": r.get("id"),
                "market": r.get("market"),
                "tool": r.get("tool"),
                "utm_template": r.get("utm_template") or seed_data.get("utm_template"),
                "partner_type": r.get("partner_type") or seed_data.get("partner_type"),
                "disclosure_text": disclosure_text,
                "destination_url": r.get("destination_url"),
                "canonical_url": r.get("canonical_url"),
                "domain": r.get("domain"),
                "title": seed_data.get("title") or r.get("title"),
                "image_url": seed_data.get("image_url") or r.get("image_url"),
                "merchant_display_name": _seed_merchant_display_name(seed_data, r.get("domain")),
                "price": _seed_primary_price(r, seed_data),
                "availability": seed_data.get("availability") or r.get("availability"),
                "variants_count": len(_seed_variants(seed_data)),
                "attached_variant_id": r.get("attached_variant_id") or "∅",
                "action": {"type": "redirect", "redirect_url": redirect_url, "disclosure_text": disclosure_text, **_redirect_refused_fields(redirect_refused)},
            }
        )
    return offers


async def _build_external_seed_offers_for_external_product_id(
    *,
    external_product_id: str,
    product_key_for_ctx: str,
    request: Request,
    variant_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    rows = await _fetch_external_seed_rows_by_external_product_id(
        external_product_id=external_product_id,
        limit=200,
        allow_attached_product_key=product_key_for_ctx,
    )
    offers: List[Dict[str, Any]] = []
    for r in rows:
        r = dict(r)
        vid = str(r.get("attached_variant_id") or "∅").strip() or "∅"
        if variant_id is not None and str(variant_id).strip() != vid:
            continue

        seed_data = _ensure_json_obj(r.get("seed_data"))
        redirect_url, redirect_refused = await _redirect_url_or_market_refusal(
            request=request,
            market=r.get("market"),
            tool=r.get("tool"),
            destination_url=r.get("canonical_url") or r.get("destination_url"),
            utm_template=r.get("utm_template") or seed_data.get("utm_template"),
            ctx={
                "seedId": r.get("id"),
                "productKey": product_key_for_ctx,
                "variantId": vid,
            },
        )
        disclosure_text = r.get("disclosure_text") or seed_data.get("disclosure_text") or DEFAULT_DISCLOSURE_TEXT
        offers.append(
            {
                "id": r.get("id"),
                "source": "external_seed",
                "seed_id": r.get("id"),
                "market": r.get("market"),
                "tool": r.get("tool"),
                "utm_template": r.get("utm_template") or seed_data.get("utm_template"),
                "partner_type": r.get("partner_type") or seed_data.get("partner_type"),
                "disclosure_text": disclosure_text,
                "destination_url": r.get("destination_url"),
                "canonical_url": r.get("canonical_url"),
                "domain": r.get("domain"),
                "title": seed_data.get("title") or r.get("title"),
                "image_url": seed_data.get("image_url") or r.get("image_url"),
                "merchant_display_name": _seed_merchant_display_name(seed_data, r.get("domain")),
                "price": _seed_primary_price(r, seed_data),
                "availability": seed_data.get("availability") or r.get("availability"),
                "variants_count": len(_seed_variants(seed_data)),
                "attached_variant_id": vid,
                "notes": r.get("notes"),
                "created_at": _to_iso(r.get("created_at")),
                "updated_at": _to_iso(r.get("updated_at")),
                "action": {"type": "redirect", "redirect_url": redirect_url, "disclosure_text": disclosure_text, **_redirect_refused_fields(redirect_refused)},
            }
        )
    return offers


async def _get_primary_offer(product_key: str) -> Optional[Dict[str, Any]]:
    await _ensure_primary_offers_table()
    row = await database.fetch_one(
        "SELECT product_key, offer_id, offer_type, created_by_employee_id, updated_at FROM employee_product_primary_offers WHERE product_key = :pk",
        {"pk": product_key},
    )
    return dict(row) if row else None


async def _set_primary_offer(
    *,
    product_key: str,
    offer_id: str,
    offer_type: str,
    employee_id: Optional[str],
) -> None:
    await _ensure_primary_offers_table()
    await database.execute(
        """
        INSERT INTO employee_product_primary_offers (product_key, offer_id, offer_type, created_by_employee_id)
        VALUES (:pk, :offer_id, :offer_type, :employee_id)
        ON CONFLICT (product_key)
        DO UPDATE SET
          offer_id = EXCLUDED.offer_id,
          offer_type = EXCLUDED.offer_type,
          created_by_employee_id = EXCLUDED.created_by_employee_id,
          updated_at = NOW()
        """,
        {
            "pk": product_key,
            "offer_id": offer_id,
            "offer_type": offer_type,
            "employee_id": employee_id,
        },
    )


async def _compute_product_metrics(
    *,
    merchant_id: str,
    platform: str,
    platform_product_id: str,
    product_data: Dict[str, Any],
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    last_7d = now - timedelta(days=7)
    last_30d = now - timedelta(days=30)
    currency = product_data.get("currency") or "USD"
    product_id = product_data.get("product_id") or product_data.get("id") or platform_product_id
    debug_errors: List[str] = []

    sales_7d = 0
    sales_30d = 0
    gmv_7d = 0.0
    gmv_30d = 0.0

    try:
        currency_clause = " AND o.currency = :currency" if currency else ""
        row = await database.fetch_one(
            f"""
            SELECT
              COUNT(DISTINCT o.order_id) FILTER (
                WHERE o.created_at >= :last_7d AND o.payment_status = 'paid'
              )::bigint AS sales_7d,
              COUNT(DISTINCT o.order_id) FILTER (
                WHERE o.created_at >= :last_30d AND o.payment_status = 'paid'
              )::bigint AS sales_30d,
              COALESCE(SUM(CASE WHEN o.created_at >= :last_7d AND o.payment_status = 'paid' THEN o.total ELSE 0 END), 0) AS gmv_7d,
              COALESCE(SUM(CASE WHEN o.created_at >= :last_30d AND o.payment_status = 'paid' THEN o.total ELSE 0 END), 0) AS gmv_30d
            FROM orders o
            WHERE (o.is_deleted IS NULL OR o.is_deleted = FALSE)
              AND o.merchant_id = :merchant_id
              {currency_clause}
              AND EXISTS (
                SELECT 1
                FROM jsonb_array_elements(COALESCE(o.items::jsonb, '[]'::jsonb)) item
                WHERE (item->>'product_id' = :product_id OR item->>'product_id' = :platform_product_id)
              )
            """,
            {
                "last_7d": last_7d,
                "last_30d": last_30d,
                "merchant_id": merchant_id,
                "product_id": product_id,
                "platform_product_id": platform_product_id,
                "currency": currency,
            },
        )
        if row:
            sales_7d = int(row.get("sales_7d") or 0)
            sales_30d = int(row.get("sales_30d") or 0)
            gmv_7d = float(row.get("gmv_7d") or 0)
            gmv_30d = float(row.get("gmv_30d") or 0)
    except Exception as exc:
        debug_errors.append(f"orders metrics failed: {str(exc)[:200]}")
        # Fallback: fetch recent orders and filter in Python (MVP-safe, slower).
        try:
            currency_clause = " AND currency = :currency" if currency else ""
            rows = await database.fetch_all(
                f"""
                SELECT order_id, created_at, payment_status, total, currency, items
                FROM orders
                WHERE (is_deleted IS NULL OR is_deleted = FALSE)
                  AND merchant_id = :merchant_id
                  AND created_at >= :last_30d
                  {currency_clause}
                """,
                {
                    "merchant_id": merchant_id,
                    "last_30d": last_30d,
                    "currency": currency,
                },
            )
            sales_7d = 0
            sales_30d = 0
            gmv_7d = 0.0
            gmv_30d = 0.0
            for row in rows or []:
                r = dict(row)
                if (r.get("payment_status") or "").lower() != "paid":
                    continue
                items = r.get("items")
                if isinstance(items, str):
                    try:
                        items = json.loads(items)
                    except Exception:
                        items = None
                if isinstance(items, dict):
                    items = [items]
                if not isinstance(items, list):
                    continue
                match = False
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    pid = item.get("product_id")
                    if pid == product_id or pid == platform_product_id:
                        match = True
                        break
                if not match:
                    continue
                created_at = r.get("created_at")
                total = r.get("total") or 0
                try:
                    total_f = float(total)
                except Exception:
                    total_f = 0.0
                if created_at and created_at >= last_7d:
                    sales_7d += 1
                    gmv_7d += total_f
                sales_30d += 1
                gmv_30d += total_f
            debug_errors = []
        except Exception as fallback_exc:
            debug_errors.append(f"orders metrics fallback failed: {str(fallback_exc)[:200]}")

    merchants_selling = 1
    try:
        pg_row = await database.fetch_one(
            """
            SELECT product_group_id
            FROM product_group_members
            WHERE merchant_id = :merchant_id
              AND platform = :platform
              AND platform_product_id = :platform_product_id
            LIMIT 1
            """,
            {
                "merchant_id": merchant_id,
                "platform": platform,
                "platform_product_id": platform_product_id,
            },
        )
        product_group_id = str(pg_row["product_group_id"]) if pg_row and pg_row["product_group_id"] else None
        if product_group_id:
            count_row = await database.fetch_one(
                """
                SELECT COUNT(DISTINCT merchant_id)::int AS sellers_count
                FROM product_group_members
                WHERE product_group_id = :product_group_id
                """,
                {"product_group_id": product_group_id},
            )
            if count_row:
                merchants_selling = max(1, int(count_row["sellers_count"] or 0))
    except Exception:
        merchants_selling = 1

    metrics = {
        "sales_7d": sales_7d,
        "sales_30d": sales_30d,
        "gmv_7d": {"currency": currency, "amount": gmv_7d},
        "gmv_30d": {"currency": currency, "amount": gmv_30d},
        "merchants_selling": merchants_selling,
    }
    if debug_errors:
        metrics["debug_errors"] = debug_errors
    return metrics


@router.get("/{product_key}/offers")
async def list_product_offers(
    product_key: str,
    request: Request,
    variant_id: Optional[str] = Query(default=None),
    current_user: dict = Depends(get_current_employee),
):
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts

    if _is_external_seed_product_key(merchant_id=merchant_id, platform=platform):
        offers = await _build_external_seed_offers_for_external_product_id(
            external_product_id=platform_product_id,
            product_key_for_ctx=product_key,
            request=request,
            variant_id=variant_id,
        )

        primary = await _get_primary_offer(product_key)
        if primary:
            primary_offer = {
                "offer_id": primary.get("offer_id"),
                "offer_type": primary.get("offer_type"),
                "updated_at": _to_iso(primary.get("updated_at")),
            }
        else:
            primary_offer = {
                "offer_id": offers[0].get("id") if offers else None,
                "offer_type": "external_seed" if offers else None,
            }

        return {
            "status": "success",
            "product_group_id": None,
            "items": offers,
            "primary": primary_offer,
        }
    row = await _fetch_latest_products_cache_row(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="PRODUCT_NOT_FOUND")

    product_data = _ensure_dict(row.get("product_data"))

    product_group_id: Optional[str] = None
    try:
        pg_row = await database.fetch_one(
            """
            SELECT product_group_id
            FROM product_group_members
            WHERE merchant_id = :merchant_id
              AND platform = :platform
              AND platform_product_id = :platform_product_id
            LIMIT 1
            """,
            {
                "merchant_id": merchant_id,
                "platform": platform,
                "platform_product_id": platform_product_id,
            },
        )
        product_group_id = str(pg_row["product_group_id"]) if pg_row and pg_row["product_group_id"] else None
    except Exception:
        product_group_id = None

    merchant_offers: List[Dict[str, Any]] = []
    if product_group_id:
        try:
            members = await database.fetch_all(
                """
                SELECT
                  pgm.merchant_id,
                  pgm.platform,
                  pgm.platform_product_id,
                  pgm.is_primary,
                  pc.product_data
                FROM product_group_members pgm
                JOIN products_cache pc
                  ON pc.merchant_id = pgm.merchant_id
                 AND pc.platform = pgm.platform
                 AND pc.platform_product_id = pgm.platform_product_id
                WHERE pgm.product_group_id = :product_group_id
                ORDER BY pgm.is_primary DESC, pgm.updated_at DESC
                """,
                {"product_group_id": product_group_id},
            )
            for m in members or []:
                m = dict(m)
                mk = f"{m.get('merchant_id')}|{m.get('platform')}|{m.get('platform_product_id')}"
                md = _ensure_dict(m.get("product_data"))
                merchant_offers.append(
                    _build_merchant_offer(
                        product_key=mk,
                        merchant_id=str(m.get("merchant_id")),
                        platform=str(m.get("platform")),
                        platform_product_id=str(m.get("platform_product_id")),
                        product_data=md,
                    )
                )
        except Exception:
            merchant_offers = []

    if not merchant_offers:
        merchant_offers = [
            _build_merchant_offer(
                product_key=product_key,
                merchant_id=merchant_id,
                platform=platform,
                platform_product_id=platform_product_id,
                product_data=product_data,
            )
        ]

    offers = merchant_offers
    external_offers = await _build_external_seed_offers(
        product_key=product_key, request=request, variant_id=variant_id
    )
    offers.extend(external_offers)

    primary = await _get_primary_offer(product_key)
    if primary:
        primary_offer = {
            "offer_id": primary.get("offer_id"),
            "offer_type": primary.get("offer_type"),
            "updated_at": _to_iso(primary.get("updated_at")),
        }
    else:
        primary_offer = {
            "offer_id": product_key if offers else None,
            "offer_type": "merchant_product" if offers else None,
        }

    return {
        "status": "success",
        "product_group_id": product_group_id,
        "items": offers,
        "primary": primary_offer,
    }


@router.post("/{product_key}/offers/primary")
async def set_primary_offer(
    product_key: str,
    body: SetPrimaryOfferRequest,
    current_user: dict = Depends(get_current_employee),
):
    offer_type_raw = (body.offer_type or "").strip()
    offer_id = (body.offer_id or "").strip()
    if offer_type_raw in {"merchant", "merchant_product"}:
        offer_type = "merchant_product"
    elif offer_type_raw in {"external", "external_seed"}:
        offer_type = "external_seed"
    else:
        raise HTTPException(status_code=400, detail="INVALID_OFFER_TYPE")

    if offer_type == "merchant_product":
        offer_id = product_key
    else:
        await _ensure_external_seeds_table()
        row = await database.fetch_one(
            "SELECT id FROM external_product_seeds WHERE id = :id AND status = 'active'",
            {"id": offer_id},
        )
        if not row:
            raise HTTPException(status_code=404, detail="OFFER_NOT_FOUND")

    employee_id = current_user.get("employee_id") or current_user.get("employeeId")
    await _set_primary_offer(
        product_key=product_key,
        offer_id=offer_id,
        offer_type=offer_type,
        employee_id=str(employee_id) if employee_id else None,
    )
    return {"status": "success"}


@router.get("/{product_key}/metrics")
async def get_product_metrics(
    product_key: str,
    current_user: dict = Depends(get_current_employee),
):
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts
    row = await _fetch_latest_products_cache_row(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="PRODUCT_NOT_FOUND")

    product_data = _ensure_dict(row.get("product_data"))
    metrics = await _compute_product_metrics(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
        product_data=product_data,
    )
    status = "degraded" if metrics.get("debug_errors") else "success"
    return {"status": status, "metrics": metrics}


@router.get("/search")
async def search_products(
    q: Optional[str] = Query(default=None, description="Search by product_id/platform_product_id/title (best-effort)"),
    merchant_id: Optional[str] = Query(default=None),
    platform: Optional[str] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    after_id: Optional[int] = Query(default=None, description="Cursor: return rows with id < after_id"),
    group_by: Optional[str] = Query(
        default=None,
        description="Optional grouping mode. Use `product_group` to group by product_group_members.product_group_id when available.",
    ),
    include_expired: bool = Query(default=False, description="Include expired cache rows"),
    current_user: dict = Depends(get_current_employee),
):
    """
    Employee-facing product search over products_cache.

    v0 behavior:
    - Sort: most recently inserted cache rows (id desc).
    - Pagination: keyset on products_cache.id (after_id).
    - Search: best-effort exact id match + title ILIKE when supported.
    """
    use_product_groups = _is_group_by_product_group(group_by)

    where = []
    where_group = []
    values: Dict[str, Any] = {"limit": limit}

    if merchant_id:
        where.append("merchant_id = :merchant_id")
        where_group.append("pc.merchant_id = :merchant_id")
        values["merchant_id"] = merchant_id
    if platform:
        where.append("platform = :platform")
        where_group.append("pc.platform = :platform")
        values["platform"] = platform
    if after_id is not None:
        where.append("id < :after_id")
        where_group.append("pc.id < :after_id")
        values["after_id"] = after_id
    if not include_expired:
        where.append("(expires_at IS NULL OR expires_at > NOW())")
        where_group.append("(pc.expires_at IS NULL OR pc.expires_at > NOW())")

    debug_errors: List[str] = []

    if use_product_groups:
        try:
            # Select one representative row per product_group_id (fallback to per-product key when missing).
            group_key = "COALESCE(pgm.product_group_id, pc.merchant_id || '|' || pc.platform || '|' || pc.platform_product_id)"
            base = f"""
            SELECT *
            FROM (
              SELECT DISTINCT ON ({group_key})
                pc.id,
                pc.merchant_id,
                pc.platform,
                pc.platform_product_id,
                pc.product_data,
                pc.cached_at,
                pc.expires_at,
                pgm.product_group_id AS product_group_id
              FROM products_cache pc
              LEFT JOIN product_group_members pgm
                ON pgm.merchant_id = pc.merchant_id
               AND pgm.platform = pc.platform
               AND pgm.platform_product_id = pc.platform_product_id
            """
            clause = f" WHERE {' AND '.join(where_group)}" if where_group else ""
            # Order within group: prefer primary member, then newest cache row.
            order_limit = f" ORDER BY {group_key}, pgm.is_primary DESC NULLS LAST, pc.id DESC"

            rows: List[Dict[str, Any]] = []
            if q:
                q = q.strip()
            if q:
                # Best-effort: attempt title ILIKE + JSON product_id match (Postgres).
                try:
                    q_clause = (
                        " (pc.platform_product_id = :q"
                        " OR pc.product_data->>'product_id' = :q"
                        " OR pc.product_data->>'id' = :q"
                        " OR pc.product_data->>'title' ILIKE :q_like"
                        " OR pc.product_data->>'name' ILIKE :q_like"
                        " OR EXISTS ("
                        "   SELECT 1"
                        "   FROM jsonb_array_elements("
                        "     CASE"
                        "       WHEN jsonb_typeof(pc.product_data::jsonb->'variants') = 'array' THEN pc.product_data::jsonb->'variants'"
                        "       ELSE '[]'::jsonb"
                        "     END"
                        "   ) AS v"
                        "   WHERE (v->>'variant_id' = :q OR v->>'id' = :q OR v->>'sku' = :q)"
                        " ))"
                    )
                    values["q"] = q
                    values["q_like"] = f"%{q}%"
                    rows = await database.fetch_all(
                        f"{base}{clause}{' AND ' if clause else ' WHERE '}{q_clause}{order_limit}"
                        f"\n            ) t\n            ORDER BY t.id DESC LIMIT :limit",
                        values,
                    )
                except Exception:
                    q_clause = (
                        " (pc.platform_product_id = :q"
                        " OR pc.product_data->>'product_id' = :q"
                        " OR pc.product_data->>'id' = :q)"
                    )
                    values["q"] = q
                    rows = await database.fetch_all(
                        f"{base}{clause}{' AND ' if clause else ' WHERE '}{q_clause}{order_limit}"
                        f"\n            ) t\n            ORDER BY t.id DESC LIMIT :limit",
                        values,
                    )
            else:
                rows = await database.fetch_all(
                    f"{base}{clause}{order_limit}\n            ) t\n            ORDER BY t.id DESC LIMIT :limit",
                    values,
                )

            seller_counts: Dict[str, int] = {}
            group_ids = sorted({str(dict(r).get("product_group_id")) for r in rows if dict(r).get("product_group_id")})
            if group_ids:
                try:
                    counts = await database.fetch_all(
                        """
                        SELECT product_group_id, COUNT(DISTINCT merchant_id)::int AS sellers_count
                        FROM product_group_members
                        WHERE product_group_id = ANY(:group_ids)
                        GROUP BY product_group_id
                        """,
                        {"group_ids": group_ids},
                    )
                    for cr in counts or []:
                        seller_counts[str(cr["product_group_id"])] = int(cr["sellers_count"] or 0)
                except Exception as exc:
                    debug_errors.append(f"group_sellers_count_failed: {str(exc)[:200]}")

            cards: List[Dict[str, Any]] = []
            for r in rows:
                try:
                    rr = dict(r)
                    card = _as_product_card(rr)
                    pgid = rr.get("product_group_id")
                    card["product_group_id"] = pgid
                    if pgid:
                        card["sellers_count"] = max(1, int(seller_counts.get(str(pgid)) or 0))
                    else:
                        card["sellers_count"] = 1
                    cards.append(card)
                except Exception as exc:
                    debug_errors.append(f"card_parse_failed: {str(exc)}")

            next_after_id = int(rows[-1]["id"]) if rows else None
            return {
                "status": "degraded" if debug_errors else "success",
                "items": cards,
                "next": {"after_id": next_after_id},
                **({"debug_errors": debug_errors[:10]} if debug_errors else {}),
            }
        except Exception as exc:
            # Degrade gracefully when the grouping table is unavailable or query fails.
            debug_errors.append(f"group_by_failed: {str(exc)[:200]}")
            use_product_groups = False

    base = "SELECT id, merchant_id, platform, platform_product_id, product_data, cached_at, expires_at FROM products_cache"
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    order_limit = " ORDER BY id DESC LIMIT :limit"

    rows: List[Dict[str, Any]] = []
    if q:
        q = q.strip()

    if q:
        # Best-effort: attempt title ILIKE + JSON product_id match (Postgres).
        try:
            q_clause = (
                " (platform_product_id = :q"
                " OR product_data->>'product_id' = :q"
                " OR product_data->>'id' = :q"
                " OR product_data->>'title' ILIKE :q_like"
                " OR product_data->>'name' ILIKE :q_like"
                " OR EXISTS ("
                "   SELECT 1"
                "   FROM jsonb_array_elements("
                "     CASE"
                "       WHEN jsonb_typeof(product_data::jsonb->'variants') = 'array' THEN product_data::jsonb->'variants'"
                "       ELSE '[]'::jsonb"
                "     END"
                "   ) AS v"
                "   WHERE (v->>'variant_id' = :q OR v->>'id' = :q OR v->>'sku' = :q)"
                " ))"
            )
            values["q"] = q
            values["q_like"] = f"%{q}%"
            rows = await database.fetch_all(
                f"{base}{clause}{' AND ' if clause else ' WHERE '}{q_clause}{order_limit}",
                values,
            )
        except Exception:
            # Fallback: exact matches only.
            q_clause = " (platform_product_id = :q OR product_data->>'product_id' = :q OR product_data->>'id' = :q)"
            values["q"] = q
            rows = await database.fetch_all(
                f"{base}{clause}{' AND ' if clause else ' WHERE '}{q_clause}{order_limit}",
                values,
            )
    else:
        rows = await database.fetch_all(f"{base}{clause}{order_limit}", values)

    cards: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    for r in rows:
        try:
            card = _as_product_card(dict(r))
            key = card.get("product_key")
            if key and key in seen_keys:
                continue
            if key:
                seen_keys.add(key)
            cards.append(card)
        except Exception as exc:
            debug_errors.append(f"card_parse_failed: {str(exc)}")
    next_after_id = int(rows[-1]["id"]) if rows else None

    return {
        "status": "degraded" if debug_errors else "success",
        "items": cards,
        "next": {"after_id": next_after_id},
        **({"debug_errors": debug_errors[:10]} if debug_errors else {}),
    }


def _catalog_number(value: Any) -> Optional[float]:
    """Serialize Decimal/Numeric values without leaking driver-specific types."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@router.get("/canonical")
async def list_canonical_products(
    q: Optional[str] = Query(default=None, description="Search content key, sig, brand, or title"),
    merchant_id: Optional[str] = Query(default=None, description="Find content clusters containing this merchant"),
    limit: int = Query(default=50, ge=1, le=100),
    after_content_key: Optional[str] = Query(default=None, description="Keyset cursor returned by this endpoint"),
    current_user: dict = Depends(get_current_employee),
):
    """List the canonical employee product catalogue at the content-key grain.

    A content key is the identity/aggregation grain.  The selected canonical
    ``sig_*`` remains a public-PDP URL identifier, while merchant buyability is
    read exclusively from unsuppressed ``catalog_offers``.  External seeds are
    deliberately absent: they are an audit/legacy compatibility data source,
    not offers of record.
    """
    normalized_q = (q or "").strip()
    normalized_merchant_id = (merchant_id or "").strip()
    cursor = (after_content_key or "").strip()
    values: Dict[str, Any] = {
        "q": normalized_q or None,
        "q_like": f"%{normalized_q}%" if normalized_q else None,
        "merchant_id": normalized_merchant_id or None,
        "after_content_key": cursor or None,
        "limit": limit + 1,
    }

    rows = await database.fetch_all(
        """
        WITH matching_keys AS (
          SELECT DISTINCT cp.content_key
          FROM catalog_products cp
          WHERE cp.content_key IS NOT NULL
            AND cp.suppressed_at IS NULL
            -- Bind every optional string explicitly.  asyncpg cannot infer a
            -- type for a NULL-only named bind in the first page request.
            AND (CAST(:merchant_id AS text) IS NULL OR cp.merchant_id = CAST(:merchant_id AS text))
            AND (
              CAST(:q AS text) IS NULL
              OR cp.content_key = CAST(:q AS text)
              OR cp.pivota_signature_id = CAST(:q AS text)
              OR cp.title ILIKE CAST(:q_like AS text)
              OR cp.brand ILIKE CAST(:q_like AS text)
            )
            AND (CAST(:after_content_key AS text) IS NULL
                 OR cp.content_key > CAST(:after_content_key AS text))
        ),
        cluster_products AS (
          SELECT cp.*,
                 ROW_NUMBER() OVER (
                   PARTITION BY cp.content_key
                   ORDER BY
                     (cp.pivota_signature_id IS NOT NULL) DESC,
                     cp.content_changed_at DESC NULLS LAST,
                     cp.product_key ASC
                 ) AS representative_rank
          FROM catalog_products cp
          JOIN matching_keys mk ON mk.content_key = cp.content_key
          WHERE cp.suppressed_at IS NULL
        ),
        offer_stats AS (
          SELECT
            cp.content_key,
            COUNT(DISTINCT cp.product_key)::int AS product_count,
            COUNT(DISTINCT cp.merchant_id)::int AS merchant_count,
            COUNT(DISTINCT o.offer_id)::int AS offer_count,
            COUNT(DISTINCT o.merchant_id)::int AS offer_merchant_count,
            MIN(COALESCE(o.merchant_effective_price, o.estimated_best_price, o.list_price)) AS lowest_price,
            MIN(o.currency) FILTER (WHERE o.currency IS NOT NULL) AS currency
          FROM cluster_products cp
          LEFT JOIN catalog_offers o
            ON o.product_key = cp.product_key
           AND o.suppressed_at IS NULL
          GROUP BY cp.content_key
        )
        SELECT
          cp.content_key,
          cp.product_key AS representative_product_key,
          cp.title,
          cp.brand,
          cp.image_url,
          cp.pivota_signature_id AS representative_sig_id,
          cp.pivota_canonical_url,
          COALESCE(cce.canonical_sig_id, cp.pivota_signature_id) AS canonical_sig_id,
          COALESCE(ips.serving_eligible, FALSE) AS serving_eligible,
          ips.index_eligible,
          ips.blocker_code,
          os.product_count,
          os.merchant_count,
          os.offer_count,
          os.offer_merchant_count,
          os.lowest_price,
          os.currency
        FROM cluster_products cp
        JOIN offer_stats os ON os.content_key = cp.content_key
        LEFT JOIN index_pipeline_state ips ON ips.content_key = cp.content_key
        LEFT JOIN content_canonical_election cce ON cce.content_key = cp.content_key
        WHERE cp.representative_rank = 1
        ORDER BY cp.content_key ASC
        LIMIT :limit
        """,
        values,
    )

    has_more = len(rows or []) > limit
    page_rows = [dict(row) for row in (rows or [])[:limit]]
    items = [
        {
            **row,
            "serving_eligible": bool(row.get("serving_eligible")),
            "index_eligible": bool(row.get("index_eligible")),
            "lowest_price": _catalog_number(row.get("lowest_price")),
        }
        for row in page_rows
    ]
    return {
        "status": "success",
        "items": items,
        "next": {"after_content_key": items[-1]["content_key"] if has_more and items else None},
    }


@router.get("/canonical/{content_key}")
async def get_canonical_product(
    content_key: str,
    current_user: dict = Depends(get_current_employee),
):
    """Return one content-key cluster and its merchant offers of record."""
    ck = (content_key or "").strip()
    if not ck.startswith("ck_"):
        raise HTTPException(status_code=400, detail="INVALID_CONTENT_KEY")

    products = await database.fetch_all(
        """
        SELECT
          cp.product_key, cp.merchant_id, cp.platform, cp.source_product_id,
          cp.title, cp.brand, cp.image_url, cp.pivota_signature_id,
          cp.pivota_canonical_url, cp.pdp_scope, cp.sync_status,
          cp.content_changed_at,
          COALESCE(cm.merchant_name, cp.merchant_id) AS merchant_name
        FROM catalog_products cp
        LEFT JOIN catalog_merchants cm ON cm.merchant_id = cp.merchant_id
        WHERE cp.content_key = :content_key
          AND cp.suppressed_at IS NULL
        ORDER BY (cp.pivota_signature_id IS NOT NULL) DESC,
                 cp.content_changed_at DESC NULLS LAST,
                 cp.product_key ASC
        """,
        {"content_key": ck},
    )
    if not products:
        raise HTTPException(status_code=404, detail="CANONICAL_PRODUCT_NOT_FOUND")

    offers = await database.fetch_all(
        """
        SELECT
          o.offer_id, o.product_key, o.merchant_id,
          COALESCE(cm.merchant_name, o.merchant_id) AS merchant_name,
          o.market, o.channel, o.offer_mode, o.offer_type, o.is_first_party,
          o.availability, o.currency, o.list_price,
          o.merchant_effective_price, o.estimated_best_price,
          o.price_confidence, o.source_domain, o.updated_at
        FROM catalog_offers o
        JOIN catalog_products cp ON cp.product_key = o.product_key
        LEFT JOIN catalog_merchants cm ON cm.merchant_id = o.merchant_id
        WHERE cp.content_key = :content_key
          AND cp.suppressed_at IS NULL
          AND o.suppressed_at IS NULL
        ORDER BY
          COALESCE(o.merchant_effective_price, o.estimated_best_price, o.list_price) ASC NULLS LAST,
          o.merchant_id ASC,
          o.offer_id ASC
        """,
        {"content_key": ck},
    )
    state = await database.fetch_one(
        """
        SELECT serving_eligible, index_eligible, blocker_code, blocker_detail
        FROM index_pipeline_state
        WHERE content_key = :content_key
        """,
        {"content_key": ck},
    )
    election = await database.fetch_one(
        "SELECT canonical_sig_id FROM content_canonical_election WHERE content_key = :content_key",
        {"content_key": ck},
    )

    product_items = [dict(row) for row in products]
    offer_items = []
    for row in offers or []:
        item = dict(row)
        for field in ("list_price", "merchant_effective_price", "estimated_best_price", "price_confidence"):
            item[field] = _catalog_number(item.get(field))
        item["is_first_party"] = bool(item.get("is_first_party"))
        offer_items.append(item)
    representative = product_items[0]
    canonical_sig_id = (dict(election).get("canonical_sig_id") if election else None) or representative.get("pivota_signature_id")

    return {
        "status": "success",
        "content_key": ck,
        "canonical_sig_id": canonical_sig_id,
        "canonical_url": representative.get("pivota_canonical_url"),
        "serving": dict(state) if state else {"serving_eligible": False, "index_eligible": False},
        "representative": representative,
        "products": product_items,
        "offers": offer_items,
    }


@router.get("/{product_key}")
async def get_product_by_key(
    product_key: str,
    current_user: dict = Depends(get_current_employee),
):
    """
    Product detail by product_key, where product_key = "{merchant_id}|{platform}|{platform_product_id}".
    """
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts

    # External-only canonical product, synthesized from external_product_seeds.
    if _is_external_seed_product_key(merchant_id=merchant_id, platform=platform):
        view = await _build_external_seed_product_view(
            external_product_id=platform_product_id,
            allow_attached_product_key=product_key,
        )
        product_data = _ensure_dict(view.get("product_data"))
        cached_at = view.get("cached_at")
        raw_payload = _ensure_dict(view.get("raw"))

        try:
            sp = StandardProduct.model_validate(product_data)
            normalized = sp.model_dump()
        except Exception:
            normalized = None

        metrics = {
            "sales_7d": None,
            "sales_30d": None,
            "gmv_7d": None,
            "gmv_30d": None,
            "merchants_selling": 0,
            "debug": {"product_type": "external_seed"},
        }

        enrichment_row: Optional[Dict[str, Any]] = None
        enrichment: Dict[str, Any] = {}
        enrichment_meta: Dict[str, Any] = {"status": "missing"}
        try:
            enrichment_row = await get_enrichment(
                merchant_id=merchant_id,
                platform=platform,
                platform_product_id=platform_product_id,
                geo_code="default",
            )
            if enrichment_row:
                enrichment = {
                    "title_override": enrichment_row.get("title_override"),
                    "summary_short": enrichment_row.get("summary_short"),
                    "description_markdown": enrichment_row.get("description_markdown"),
                    "bullet_points": enrichment_row.get("bullet_points"),
                    "usage_scenarios": enrichment_row.get("usage_scenarios"),
                    "audience_tags": enrichment_row.get("audience_tags"),
                    "topic_tags": enrichment_row.get("topic_tags"),
                    "regulatory_disclaimer_local": enrichment_row.get("regulatory_disclaimer_local"),
                    "extra_images": enrichment_row.get("extra_images"),
                    "llm_readability_score": enrichment_row.get("llm_readability_score"),
                    "llm_safety_flags": enrichment_row.get("llm_safety_flags"),
                }
                enrichment_meta = {
                    "status": "ready",
                    "geo_code": enrichment_row.get("geo_code") or "default",
                    "updated_at": enrichment_row.get("updated_at").isoformat() if enrichment_row.get("updated_at") else None,
                    "updated_by_employee_id": enrichment_row.get("updated_by_employee_id"),
                    "updated_by_email": enrichment_row.get("updated_by_email"),
                }
        except Exception as exc:
            enrichment = {}
            enrichment_meta = {"status": "degraded", "error": str(exc)[:200]}

        return {
            "status": "success",
            "product_key": product_key,
            "merchant_id": merchant_id,
            "platform": platform,
            "platform_product_id": platform_product_id,
            "cached_at": _to_iso(cached_at),
            "expires_at": None,
            "product": normalized,
            "raw": raw_payload,
            "metrics": metrics,
            "enrichment": enrichment,
            "enrichment_meta": enrichment_meta,
        }

    row = await _fetch_latest_products_cache_row(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
        include_expired=True,
    )
    if not row:
        raise HTTPException(status_code=404, detail="PRODUCT_NOT_FOUND")

    product_data = _ensure_dict(row.get("product_data"))

    # Parse best-effort StandardProduct for normalized fields, but return the raw JSON as well.
    try:
        sp = StandardProduct.model_validate(product_data)
        normalized = sp.model_dump()
    except Exception:
        normalized = None

    metrics = await _compute_product_metrics(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
        product_data=product_data,
    )

    enrichment_row: Optional[Dict[str, Any]] = None
    enrichment: Dict[str, Any] = {}
    enrichment_meta: Dict[str, Any] = {"status": "missing"}
    try:
        enrichment_row = await get_enrichment(
            merchant_id=merchant_id,
            platform=platform,
            platform_product_id=platform_product_id,
            geo_code="default",
        )
        if enrichment_row:
            enrichment = {
                "title_override": enrichment_row.get("title_override"),
                "summary_short": enrichment_row.get("summary_short"),
                "description_markdown": enrichment_row.get("description_markdown"),
                "bullet_points": enrichment_row.get("bullet_points"),
                "usage_scenarios": enrichment_row.get("usage_scenarios"),
                "audience_tags": enrichment_row.get("audience_tags"),
                "topic_tags": enrichment_row.get("topic_tags"),
                "regulatory_disclaimer_local": enrichment_row.get("regulatory_disclaimer_local"),
                "extra_images": enrichment_row.get("extra_images"),
                "llm_readability_score": enrichment_row.get("llm_readability_score"),
                "llm_safety_flags": enrichment_row.get("llm_safety_flags"),
            }
            enrichment_meta = {
                "status": "ready",
                "geo_code": enrichment_row.get("geo_code") or "default",
                "updated_at": enrichment_row.get("updated_at").isoformat() if enrichment_row.get("updated_at") else None,
                "updated_by_employee_id": enrichment_row.get("updated_by_employee_id"),
                "updated_by_email": enrichment_row.get("updated_by_email"),
            }
    except Exception as exc:
        enrichment = {}
        enrichment_meta = {"status": "degraded", "error": str(exc)[:200]}

    return {
        "status": "success",
        "product_key": product_key,
        "merchant_id": merchant_id,
        "platform": platform,
        "platform_product_id": platform_product_id,
        "cached_at": _to_iso(row.get("cached_at")),
        "expires_at": _to_iso(row.get("expires_at")),
        "product": normalized,
        "raw": product_data,
        "metrics": metrics,
        "enrichment": enrichment,
        "enrichment_meta": enrichment_meta,
    }

@router.get("/{merchant_id}/{platform}/{platform_product_id}")
async def get_product_by_triplet(
    merchant_id: str,
    platform: str,
    platform_product_id: str,
    current_user: dict = Depends(get_current_employee),
):
    """
    Product detail by explicit triplet path params.

    This is a convenience wrapper for the employee portal to avoid embedding the composite
    `product_key` (merchant|platform|platform_product_id) into a single URL segment.
    """
    product_key = f"{merchant_id}|{platform}|{platform_product_id}"
    return await get_product_by_key(product_key=product_key, current_user=current_user)


class UpdateProductEnrichmentRequest(BaseModel):
    summary_short: Optional[str] = None
    description_markdown: Optional[str] = None


@router.patch("/{product_key}/enrichment")
async def update_product_enrichment(
    product_key: str,
    body: UpdateProductEnrichmentRequest,
    current_user: dict = Depends(get_current_employee),
):
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts

    patch: Dict[str, Any] = {}
    if body.summary_short is not None:
        patch["summary_short"] = (body.summary_short or "").strip() or None
    if body.description_markdown is not None:
        patch["description_markdown"] = (body.description_markdown or "").strip() or None

    if not patch:
        raise HTTPException(status_code=400, detail="NO_FIELDS_TO_UPDATE")

    employee_id = (
        current_user.get("employee_id")
        or current_user.get("employeeId")
        or current_user.get("user_id")
        or current_user.get("sub")
    )
    email = current_user.get("email")
    patch["updated_by_employee_id"] = str(employee_id) if employee_id else None
    patch["updated_by_email"] = str(email) if email else None

    await upsert_enrichment(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
        geo_code="default",
        data=patch,
    )

    # B① publish bridge: propagate the employee-curated enrichment to the served
    # agent_pdp_view (flag-gated, best-effort — mirrors the pipeline path).
    from services.agent_pdp_view_assembler import (
        refresh_agent_pdp_view_for_enrichment_write,
    )

    await refresh_agent_pdp_view_for_enrichment_write(
        merchant_id, platform, platform_product_id
    )

    row = await get_enrichment(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
        geo_code="default",
    )
    if not row:
        return {"status": "degraded", "enrichment": None}

    return {
        "status": "success",
        "enrichment": {
            "title_override": row.get("title_override"),
            "summary_short": row.get("summary_short"),
            "description_markdown": row.get("description_markdown"),
            "bullet_points": row.get("bullet_points"),
            "usage_scenarios": row.get("usage_scenarios"),
            "audience_tags": row.get("audience_tags"),
            "topic_tags": row.get("topic_tags"),
            "regulatory_disclaimer_local": row.get("regulatory_disclaimer_local"),
            "extra_images": row.get("extra_images"),
            "llm_readability_score": row.get("llm_readability_score"),
            "llm_safety_flags": row.get("llm_safety_flags"),
        },
        "enrichment_meta": {
            "status": "ready",
            "geo_code": row.get("geo_code") or "default",
            "updated_at": row.get("updated_at").isoformat() if row.get("updated_at") else None,
            "updated_by_employee_id": row.get("updated_by_employee_id"),
            "updated_by_email": row.get("updated_by_email"),
        },
    }


class CreateManualReviewRequest(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    title: Optional[str] = Field(default=None, max_length=200)
    body: Optional[str] = Field(default=None, max_length=5000)
    variant_id: Optional[str] = None
    status: Optional[str] = None


@router.post("/{product_key}/reviews")
async def create_manual_review(
    product_key: str,
    body: CreateManualReviewRequest,
    actor: Dict[str, Any] = Depends(require_employee_permissions(["reviews.create.manual"])),
):
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts
    status = (body.status or "under_review").strip().lower()
    if status not in {"active", "folded", "removed", "under_review"}:
        raise HTTPException(status_code=400, detail="INVALID_STATUS")

    variant_id = (body.variant_id or "").strip() or None
    pk = build_product_key(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
    )
    sk = build_sku_key(
        merchant_id=merchant_id,
        platform=platform,
        platform_product_id=platform_product_id,
        variant_id=variant_id,
    )

    now = datetime.now(timezone.utc)
    ext_review_id = f"manual:{uuid.uuid4().hex}"

    review_id = await database.execute(
        product_reviews.insert().values(
            product_key=pk,
            sku_key=sk,
            merchant_id=merchant_id,
            platform=platform,
            platform_product_id=platform_product_id,
            variant_id=variant_id,
            group_id=None,
            author_user_id=None,
            source_type="manual",
            source_system="employee",
            external_review_id=ext_review_id,
            dedupe_key=ext_review_id,
            verification="unverified",
            rating=int(body.rating),
            title=(body.title or "").strip() or None,
            body=(body.body or "").strip() or None,
            media_count=0,
            risk_flags=None,
            status=status,
            created_at=now,
            updated_at=now,
        )
    )

    return {
        "status": "success",
        "review_id": int(review_id) if review_id is not None else None,
    }


@router.get("/{product_key}/reviews")
async def list_product_reviews(
    product_key: str,
    variant_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: dict = Depends(get_current_employee),
):
    """
    List reviews for a product_key (merchant/platform/platform_product_id).

    Notes:
    - Uses Reviews Center table `product_reviews` when present.
    - If the table is missing in an environment, returns an empty list (degraded) instead of 500.
    """
    parts = [p.strip() for p in (product_key or "").split("|")]
    if len(parts) != 3:
        raise HTTPException(status_code=400, detail="INVALID_PRODUCT_KEY")

    merchant_id, platform, platform_product_id = parts
    values: Dict[str, Any] = {
        "merchant_id": merchant_id,
        "global_merchant_id": GLOBAL_IMPORT_MERCHANT_ID,
        "platform": platform,
        "platform_product_id": platform_product_id,
        "limit": limit,
    }
    variant_clause = ""
    if variant_id:
        values["variant_id"] = str(variant_id).strip()
        variant_clause = " AND (variant_id = :variant_id)"

    try:
        rows = await database.fetch_all(
            f"""
            SELECT
              id,
              merchant_id,
              platform,
              platform_product_id,
              variant_id,
              rating,
              title,
              body,
              body_redacted,
              status,
              risk_flags,
              media_count,
              created_at,
              updated_at
            FROM product_reviews
            WHERE merchant_id IN (:merchant_id, :global_merchant_id)
              AND platform = :platform
              AND platform_product_id = :platform_product_id
              {variant_clause}
            ORDER BY created_at DESC
            LIMIT :limit
            """,
            values,
        )
    except Exception as exc:
        # Degrade gracefully in deployments where Reviews Center tables are not present.
        msg = str(exc)
        if "product_reviews" in msg and ("does not exist" in msg or "UndefinedTable" in msg):
            return {
                "status": "degraded",
                "items": [],
                "debug_errors": ["product_reviews table missing"],
            }
        return {
            "status": "degraded",
            "items": [],
            "debug_errors": [f"reviews query failed: {msg[:200]}"],
        }

    items = []
    status_counts: Dict[str, int] = {}
    for r in rows:
        r = dict(r)
        st = (r.get("status") or "unknown").strip().lower()
        status_counts[st] = status_counts.get(st, 0) + 1
        items.append(
            {
                "id": int(r["id"]),
                "merchant_id": r.get("merchant_id"),
                "platform": r.get("platform"),
                "platform_product_id": r.get("platform_product_id"),
                "variant_id": r.get("variant_id"),
                "rating": r.get("rating"),
                "title": r.get("title"),
                "body": r.get("body_redacted") or r.get("body"),
                "status": r.get("status"),
                "media_count": r.get("media_count") or 0,
                "risk_flags": r.get("risk_flags"),
                "created_at": r.get("created_at").isoformat() if r.get("created_at") else None,
                "updated_at": r.get("updated_at").isoformat() if r.get("updated_at") else None,
            }
        )

    return {
        "status": "success",
        "items": items,
        "counts": {
            "total": len(items),
            "by_status": status_counts,
        },
    }
