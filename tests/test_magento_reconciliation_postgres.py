"""Exercise PostgreSQL temp-table reconciliation on isolated temporary relations only."""
import os
from unittest.mock import AsyncMock

import pytest
from databases import Database

from services import catalog_sync_service as svc


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("MAGENTO_TEST_PG_SOCKET"), reason="requires isolated test PostgreSQL Unix socket")
async def test_market_and_keyset_boundaries_retire_only_missing_product_and_child(monkeypatch):
    from pathlib import Path
    socket_dir = str(Path(os.environ["MAGENTO_TEST_PG_SOCKET"]).resolve())
    db = Database("postgresql:///magento_catalog_test", host=socket_dir, port=int(os.environ["MAGENTO_TEST_PG_PORT"]))
    monkeypatch.setattr(svc, "database", db)
    monkeypatch.setattr(svc, "write_writer_audit_log", AsyncMock())
    monkeypatch.setattr(svc, "upsert_catalog_row_trust_many", AsyncMock())
    monkeypatch.setenv("CATALOG_SYNC_PRUNE_TOMBSTONE_ENABLED", "true")
    async with db, db.transaction(force_rollback=True):
        common = "merchant_id text default 'm', platform text default 'magento', source_domain text default 'host', suppressed_at timestamptz, suppression_reason text, suppression_metadata jsonb, updated_at timestamptz"
        for table, fields in (
            ("catalog_products", "source_system text default 'universal_product_sync', product_key text, source_product_id text"),
            ("catalog_skus", "sku_key text, product_key text, source_variant_id text"),
            ("catalog_offers", "offer_id text, product_key text, sku_key text"),
            ("products_cache", "platform_product_id text"),
        ):
            await db.execute(f"CREATE TEMP TABLE {table} ({fields}, {common}) ON COMMIT DROP")
        for i in ["ca-1", "ca-2", "ca-3", "ca-4", "us-2"]:
            await db.execute("INSERT INTO catalog_products(product_key,source_product_id) VALUES (:i,:i)", {"i": i})
            await db.execute("INSERT INTO products_cache(platform_product_id) VALUES (:i)", {"i": i})
            for variant in ["red", "blue"]:
                sku = f"{i}/{variant}"
                await db.execute("INSERT INTO catalog_skus(sku_key,product_key,source_variant_id) VALUES (:sku,:i,:v)",
                                 {"sku": sku, "i": i, "v": variant})
                await db.execute("INSERT INTO catalog_offers(offer_id,product_key,sku_key) VALUES (:sku,:i,:sku)",
                                 {"sku": sku, "i": i})
        stats = await svc.prune_missing_catalog_products_for_source(
            merchant_id="m", platform="magento", valid_source_product_ids=["ca-3"],
            source_system="universal_product_sync", source_domain="host", magento_page={
                "prefix": "ca", "after_id": 1, "upper_id": 3, "is_full": True, "withdrawn": [],
                "seen_parents": ["ca-3"], "seen_children": ["ca-3/red"],
            },
        )
        assert [stats[k] for k in ("catalog_products", "catalog_skus", "catalog_offers")] == [1, 3, 3]
        removed = await db.fetch_all("SELECT offer_id FROM catalog_offers WHERE suppressed_at IS NOT NULL")
        assert {r["offer_id"] for r in removed} == {"ca-2/red", "ca-2/blue", "ca-3/blue"}
        assert await db.fetch_val("SELECT count(*) FROM products_cache WHERE platform_product_id = 'ca-2'") == 0
