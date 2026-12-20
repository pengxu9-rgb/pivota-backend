"""Persist the retailer feed plan using the normal guarded PostgreSQL writer."""
import asyncio
import os
from urllib.parse import urlsplit

import pytest


def test_affiliate_binding_round_trips_and_disappears_on_unbound_refresh():
    url = os.getenv("DATABASE_URL", "")
    target = urlsplit(url)
    if (target.scheme not in ("postgresql", "postgres")
            or target.hostname not in ("localhost", "127.0.0.1", "::1", None)
            or not any(marker in target.path for marker in ("dialect_check", "_test", "test_"))):
        pytest.skip("requires a local throwaway PostgreSQL test database")
    asyncio.run(_round_trip(url))


async def _round_trip(url):
    from databases import Database

    from services.catalog_enrichment_agent import apply
    from services.catalog_enrichment_agent.ingestion import ingest_validated_jsonl
    from services.retailer_ingest import affiliate_feed as af

    binding = {"program_id": "afp_" + "a" * 24, "advertiser_id": "007"}
    feed = {
        "network": "impact", "url_env": "AFFILIATE_FEED_FIXTURE", "format": "json",
        "retailer_host": "shop.example", "link_hosts": ["track.example"],
        "fields": {key: key for key in af.REQUIRED_FIELDS},
    }
    row = {
        "id": "987654321", "title": "Berry Balm", "brand": "Fruit",
        "product_url": "https://shop.example/products/berry",
        "link": "https://track.example/ref/source", "price": "10.00", "currency": "USD",
    }
    async with Database(url, min_size=1, max_size=1) as db, db.transaction(force_rollback=True):
        await db.execute("SET LOCAL search_path=pg_temp")
        await db.execute("""CREATE TEMP TABLE catalog_products(
            product_key text, suppressed_at timestamptz, suppression_reason text)""")
        await db.execute("""CREATE TEMP TABLE catalog_skus(
            sku_key text, product_key text, suppressed_at timestamptz, suppression_reason text)""")
        await db.execute("""CREATE TEMP TABLE catalog_offers(
            offer_id text PRIMARY KEY, sku_key text, product_key text, merchant_id text,
            catalog_track text, truth_tier text, readiness_tier text, offer_mode text,
            offer_type text, is_first_party boolean, market varchar(8) DEFAULT 'US',
            channel text, availability text, inventory_quantity integer, currency varchar(8),
            list_price numeric, merchant_effective_price numeric, estimated_best_price numeric,
            price_confidence numeric, source_system text, source_ref text, source_domain text,
            offer_payload jsonb, suppressed_at timestamptz, suppression_reason text,
            updated_at timestamptz, price_checked_at timestamptz)""")

        for i, identity in enumerate((binding, {**binding, "advertiser_id": "008"}, {})):
            records = af.feed_rows_to_records(
                [row], af.validate_feed_options({**feed, **identity}),
                vendors=["Fruit"], category_path="beauty", currency="USD",
            )
            plan = ingest_validated_jsonl(records, market="US")
            [offer] = plan["offers"]
            if i == 0:
                await db.execute("INSERT INTO catalog_products VALUES (:p)", {"p": offer["product_key"]})
                await db.execute("INSERT INTO catalog_skus VALUES (:s,:p)",
                                 {"s": offer["sku_key"], "p": offer["product_key"]})
            accepted, reasons, rejected = await apply.guard_catalog_offer_rows(
                plan["offers"], db=db, require_live_links=True)
            assert not reasons and not rejected
            rows = apply._with_offer_write_defaults(accepted)
            sql = apply._offer_sql_for(offer, price_read=False)
            assert await apply.bulk_upsert(db, sql, rows, label="offers") == (1, 0, [])

            [saved] = await db.fetch_all("""
                SELECT market, currency, source_domain, offer_type, offer_mode, price_checked_at,
                       offer_payload->>'canonical_url' AS url, offer_payload->>'validated_at' AS stamp,
                       offer_payload #>> '{affiliate_binding,program_id}' AS program,
                       offer_payload #>> '{affiliate_binding,advertiser_id}' AS advertiser,
                       offer_payload #>> '{affiliate_binding,network}' AS network,
                       offer_payload #>> '{affiliate_binding,market}' AS bound_market
                  FROM catalog_offers""")
            assert dict(saved) == {
                "market": "US", "currency": "USD", "source_domain": "shop.example",
                "offer_type": "retailer", "offer_mode": "redirect", "price_checked_at": None,
                "url": row["product_url"], "stamp": "affiliate_feed:impact",
                "program": identity.get("program_id"), "advertiser": identity.get("advertiser_id"),
                "network": "impact" if identity else None, "bound_market": "US" if identity else None,
            }
