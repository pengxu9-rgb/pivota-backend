"""Postgres integration tests for the Agent-Observed URL Offer Ledger (migration 346)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from db import agent_observed_url_offers as repo
from db.database import IS_POSTGRES, database
from services import agent_url_offer_ingestion as svc
from services.payment_orchestration import shopify_link_evidence as sle

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not IS_POSTGRES, reason="needs a Postgres DATABASE_URL"),
]

REPO_ROOT = Path(__file__).resolve().parents[1]
UP_346 = REPO_ROOT / "db" / "migrations" / "346_agent_observed_url_offers.sql.disabled"
DOWN_346 = REPO_ROOT / "db" / "migrations" / "down" / "346_agent_observed_url_offers_down.sql"
EAN13 = "4006381333931"
EAN13_GTIN14 = EAN13.zfill(14)


async def _exec_raw(sql: str) -> None:
    await database.execute(sql)


async def _apply_migration(path: Path) -> None:
    raw = path.read_text(encoding="utf-8")
    # Remove single-line comments and @part directive before executing on raw connection.
    # Execute directly on the DBAPI cursor with no parameter argument so psycopg2 never
    # interprets literal '%' characters inside RAISE EXCEPTION format strings as placeholders.
    lines = [line for line in raw.splitlines() if not line.strip().startswith("--")]
    body = "\n".join(lines).strip()
    from db.database import engine

    with engine.begin() as conn:
        with conn.connection.cursor() as cur:
            cur.execute(body)


@pytest.fixture(autouse=True)
async def _db():
    from db.catalog import catalog_products, catalog_skus
    from tests.model_schema import ensure_model_tables

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await ensure_model_tables([catalog_products, catalog_skus])
        # Follow repo #1651 create-minimal-then-widen rule: never impose PK/NOT NULL on shared gate tables.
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
        # Verify migration 346 applies cleanly and is idempotent (shape check passes on rerun).
        await _apply_migration(UP_346)
        await _apply_migration(UP_346)
        yield
    finally:
        if not was_connected and database.is_connected:
            await database.disconnect()


async def test_postgres_monotonic_upsert_constraints_and_lookup():
    nonce = uuid.uuid4().hex[:10]
    host = f"auoi-pg-{nonce}.example"
    canonical_url = f"https://{host}/products/test-serum"
    t0 = int(datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc).timestamp())
    try:
        base_row = {
            "store_host": host,
            "canonical_url": canonical_url,
            "product_url": canonical_url,
            "market_country": "US",
            "currency": "USD",
            "variant_id": "v1",
            "sku": "SKU-1",
            "gtin14": EAN13_GTIN14,
            "product_title": "PG Serum",
            "variant_title": "30 mL",
            "brand": "PGBrand",
            "platform": "shopify",
            "unit_minor": 2400,
            "in_stock": True,
            "observed_at": t0,
        }
        assert await repo.upsert_observed_offer(base_row) is True
        # Older rejected
        assert await repo.upsert_observed_offer({**base_row, "unit_minor": 1900, "observed_at": t0 - 10}) is False
        rows = await repo.find_fresh_offers_by_url(
            canonical_url=canonical_url,
            market_country="US",
            currency="USD",
            min_observed_at=t0 - svc.FRESHNESS_SECONDS,
        )
        assert len(rows) == 1
        assert int(rows[0]["unit_minor"]) == 2400

        # Equal timestamp updates
        assert await repo.upsert_observed_offer({**base_row, "unit_minor": 2500, "observed_at": t0}) is True
        # Newer updates
        assert await repo.upsert_observed_offer({**base_row, "unit_minor": 2600, "in_stock": False, "observed_at": t0 + 30}) is True

        by_gtin = await repo.find_fresh_offers_by_gtin(
            gtin14=EAN13_GTIN14,
            market_country="US",
            currency="USD",
            min_observed_at=t0,
        )
        matched = [r for r in by_gtin if r["store_host"] == host]
        assert len(matched) == 1
        assert int(matched[0]["unit_minor"]) == 2600
        assert matched[0]["in_stock"] is False

        # Freshness cutoff excludes old row
        assert [
            r
            for r in await repo.find_fresh_offers_by_url(
                canonical_url=canonical_url,
                market_country="US",
                currency="USD",
                min_observed_at=t0 + 60,
            )
            if r["store_host"] == host
        ] == []

        # CHECK constraints enforced by Postgres
        with pytest.raises(Exception):
            await repo.upsert_observed_offer({**base_row, "variant_id": "bad_price", "unit_minor": 0})
        with pytest.raises(Exception):
            await repo.upsert_observed_offer({**base_row, "variant_id": "bad_gtin", "gtin14": "12345"})

        # shopify_link_evidence._known remains False for dynamic Shopify URL
        assert await sle._known(
            sle.PublicHost(host, dynamic=True),
            "test-serum",
            "v1",
            dynamic=True,
        ) is False

        # Down migration refuses while rows exist
        with pytest.raises(Exception, match="holds rows"):
            await _apply_migration(DOWN_346)
    finally:
        await database.execute(
            "DELETE FROM public.agent_observed_url_offers WHERE store_host = :host",
            {"host": host},
        )


async def test_postgres_connected_merchant_host_matching():
    nonce = uuid.uuid4().hex[:10]
    store_id = f"auoi_ms_{nonce}"
    host = f"connected-{nonce}.example"
    try:
        await database.execute(
            """
            INSERT INTO merchant_stores (store_id, merchant_id, platform, name, domain, status)
            VALUES (:sid, :mid, 'shopify', 'Connected', :domain, 'active')
            """,
            {"sid": store_id, "mid": f"m_{nonce}", "domain": f"https://www.{host.upper()}:443/"},
        )
        assert await repo.is_connected_merchant_host(host) is True
        assert await repo.is_connected_merchant_host(f"other-{nonce}.example") is False
    finally:
        await database.execute("DELETE FROM merchant_stores WHERE store_id = :sid", {"sid": store_id})
