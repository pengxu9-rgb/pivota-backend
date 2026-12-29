"""Native Postgres tests for services/transaction_verified_offers.py (migrations 331 & 332).

Run against a throwaway Postgres database:
    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_transaction_verified_offers_postgres.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from db import agenpaz_store_verdicts as store_verdicts  # noqa: E402
from db import database as db_core  # noqa: E402
from db.database import IS_POSTGRES, database  # noqa: E402
from services import transaction_verified_offers as tvo  # noqa: E402
from tests.store_check_fixtures import OUTCOMES, apply_331  # noqa: E402

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def _apply_332_table_only() -> None:
    """Apply part 1 of migration 332 (table + shape check + ended_at index) without requiring 330."""
    from db.sql_migrations import split_parts

    _name, mode, statements = split_parts(OUTCOMES.read_text())[0]
    assert mode == "transaction"
    async with database.transaction():
        for statement in statements:
            await database.execute(statement)


@pytest.fixture
async def _pg_tables(monkeypatch: pytest.MonkeyPatch):
    from db.catalog import catalog_products, catalog_skus
    from tests.model_schema import ensure_model_tables

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        monkeypatch.setattr(db_core, "IS_POSTGRES", IS_POSTGRES)
        monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
        monkeypatch.delenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", raising=False)
        monkeypatch.delenv("PIVOTA_ENV", raising=False)
        # Follow repo #1651 create-minimal-then-widen rule for shared tables queried by serve-time guards.
        await ensure_model_tables([catalog_products, catalog_skus])
        await database.execute("CREATE TABLE IF NOT EXISTS merchant_stores (store_id TEXT)")
        await database.execute("ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS merchant_id TEXT")
        await database.execute("ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS platform TEXT")
        await database.execute("ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS name TEXT")
        await database.execute("ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS domain TEXT")
        await database.execute("ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS status TEXT")
        await database.execute("CREATE TABLE IF NOT EXISTS external_product_seeds (id TEXT)")
        await database.execute("ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS domain TEXT")
        await database.execute("ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS canonical_url TEXT")
        await database.execute("ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS destination_url TEXT")
        await database.execute("ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS status TEXT")
        await database.execute("ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS attached_variant_id TEXT")
        await database.execute("DROP TABLE IF EXISTS public.agenpaz_order_outcomes")
        await database.execute("DROP TABLE IF EXISTS public.agenpaz_store_verdicts")
        await _apply_332_table_only()
        await apply_331()
        yield
    finally:
        try:
            if database.is_connected:
                await database.execute("DROP TABLE IF EXISTS public.agenpaz_order_outcomes")
                await database.execute("DROP TABLE IF EXISTS public.agenpaz_store_verdicts")
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _seed_outcome(
    *,
    purchase_id: str,
    store_host: str = "merchant.example",
    seller_id: str = "merch_pg",
    platform: str = "shopify",
    product_id: str = "7001",
    product_path: str = "lip-ink",
    variant_id: str = "40000000001",
    market_country: str = "US",
    currency: str = "USD",
    unit_minor: int = 4650,
    days_ago: float = 2.0,
    outcome: str = "completed",
    skip_reason: Optional[str] = None,
) -> None:
    now = datetime.now(timezone.utc)
    ended_at = now - timedelta(days=days_ago)
    ordered_at = ended_at - timedelta(minutes=15)
    item = store_verdicts.item_ref(store_host, product_path, variant_id)
    item_ref = store_verdicts.product_ref(item) if item else None
    await database.execute(
        """
        INSERT INTO public.agenpaz_order_outcomes (
            purchase_id, agent_id, outcome, outcome_code, ordered_at, ended_at,
            store_host, shop_domain, seller_id, platform, product_key, product_id,
            product_path, variant_id, item_ref, product_title, variant_title, brand,
            market_country, currency, unit_minor, quantity, paid_total_minor, read_at,
            skip_reason
        ) VALUES (
            :purchase_id, 'agent_pg_secret', :outcome, NULL, :ordered_at, :ended_at,
            :store_host, :shop_domain, :seller_id, :platform, :product_key, :product_id,
            :product_path, :variant_id, :item_ref, :product_title, :variant_title, :brand,
            :market_country, :currency, :unit_minor, :quantity, :paid_total_minor, :read_at,
            :skip_reason
        )
        """,
        {
            "purchase_id": purchase_id,
            "outcome": outcome,
            "ordered_at": ordered_at,
            "ended_at": ended_at,
            "store_host": None if skip_reason else store_verdicts.fold(store_host),
            "shop_domain": None if skip_reason else store_verdicts.fold(store_host),
            "seller_id": seller_id,
            "platform": None if skip_reason else platform,
            "product_key": None if skip_reason else f"{platform}_live:v1:{store_host}:{product_id}",
            "product_id": None if skip_reason else product_id,
            "product_path": None if skip_reason else product_path,
            "variant_id": None if skip_reason else variant_id,
            "item_ref": None if skip_reason else item_ref,
            "product_title": None if skip_reason else "Lip Ink",
            "variant_title": None if skip_reason else "Ruby",
            "brand": None if skip_reason else "Brand",
            "market_country": None if skip_reason else market_country,
            "currency": None if skip_reason else currency,
            "unit_minor": None if skip_reason else unit_minor,
            "quantity": None if skip_reason else 1,
            "paid_total_minor": None if skip_reason or outcome != "completed" else unit_minor + 500,
            "read_at": None if skip_reason else 1700000000,
            "skip_reason": skip_reason,
        },
    )


async def test_pg_filters_aggregates_verdicts_and_privacy(_pg_tables) -> None:
    await _seed_outcome(purchase_id="ap_pg_1", days_ago=4.0, unit_minor=4400)
    await _seed_outcome(purchase_id="ap_pg_2", days_ago=1.0, unit_minor=4650)
    await _seed_outcome(purchase_id="ap_pg_fail", outcome="failed", days_ago=1.0, unit_minor=1000)
    await _seed_outcome(purchase_id="ap_pg_skip", skip_reason="no_pointer", days_ago=1.0)
    await _seed_outcome(purchase_id="ap_pg_old", days_ago=35.0, unit_minor=1100)
    await _seed_outcome(purchase_id="ap_pg_gb", market_country="GB", currency="GBP", days_ago=1.0)
    await store_verdicts.record_positive("merchant.example", "US", source="checkout")

    offers = await tvo.resolve_for_product_url(
        database, "https://merchant.example/products/lip-ink", market="US"
    )
    assert len(offers) == 1
    offer = offers[0]
    assert offer["price"] == 46.5
    assert offer["unit_minor"] == 4650
    assert offer["completed_orders_30d"] == 2
    assert offer["transaction_verified"] is True
    assert offer["merchant_price_verified"] is False
    assert offer["store_standing_verdict"] == "positive"
    dumped = json.dumps(offer)
    assert "ap_pg_1" not in dumped and "agent_pg_secret" not in dumped and "purchase_id" not in dumped

    # Negative verdict withholds the store's offers.
    await store_verdicts.record_negative("merchant.example", "US", "login_required", source="checkout")
    assert await tvo.resolve_for_product_url(
        database, "https://merchant.example/products/lip-ink", market="US"
    ) == []


async def test_pg_missing_332_and_331_fail_soft(_pg_tables) -> None:
    await _seed_outcome(purchase_id="ap_pg_only", days_ago=2.0, unit_minor=2900)
    await database.execute("DROP TABLE public.agenpaz_store_verdicts")
    [offer] = await tvo.resolve_for_product_url(
        database, "https://merchant.example/products/lip-ink", market="US"
    )
    assert offer["store_standing_verdict"] == "unverified"
    assert offer["price"] == 29.0

    await database.execute("DROP TABLE public.agenpaz_order_outcomes")
    assert await tvo.resolve_for_product_url(
        database, "https://merchant.example/products/lip-ink", market="US"
    ) == []


async def test_pg_statement_timeout_is_bounded_and_scoped_to_read_tx(
    _pg_tables, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    before = await database.fetch_val("SHOW statement_timeout")
    slow_sql = tvo._SELECT_OUTCOMES_PG_SQL.replace(
        "SELECT ended_at,", "SELECT pg_sleep(0.5) AS slept, ended_at,", 1
    )
    monkeypatch.setattr(tvo, "_SELECT_OUTCOMES_PG_SQL", slow_sql)
    await _seed_outcome(purchase_id="ap_pg_slow", days_ago=1.0)
    with caplog.at_level(logging.WARNING, logger=tvo.__name__):
        assert await tvo.resolve_for_product_url(
            database, "https://merchant.example/products/lip-ink", market="US"
        ) == []
    assert "error_type=QueryCanceledError" in "\n".join(r.getMessage() for r in caplog.records)
    # Session statement_timeout remains untouched after the bounded read transaction exits.
    assert await database.fetch_val("SHOW statement_timeout") == before
