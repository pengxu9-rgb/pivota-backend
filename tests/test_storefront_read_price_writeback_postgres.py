"""Postgres integration tests for storefront live-read price write-back."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from db.database import IS_POSTGRES, database
from services import storefront_read_price_writeback as wb

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not IS_POSTGRES, reason="needs a Postgres DATABASE_URL"),
]


@pytest.fixture(autouse=True)
async def _db():
    from db.catalog import catalog_offers, catalog_products, catalog_skus
    from db.schema_guard import _heal_price_check_trigger
    from tests.model_schema import ensure_model_tables

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await ensure_model_tables([catalog_products, catalog_skus, catalog_offers])
        await database.execute(
            "ALTER TABLE catalog_offers ADD COLUMN IF NOT EXISTS price_checked_at TIMESTAMPTZ NULL"
        )
        await _heal_price_check_trigger()
        yield
    finally:
        if not was_connected and database.is_connected:
            await database.disconnect()


def _obs(
    *,
    host: str,
    path: str,
    variant_id: str,
    price_minor: int = 1995,
    available: bool = True,
    market: str = "US",
    currency: str = "USD",
) -> dict:
    return {
        "merchant_domain": host,
        "product_url": f"https://{host}{path}",
        "market": market,
        "source": "shopify",
        "product_name": "PG Sample",
        "variant_id": variant_id,
        "available": available,
        "observed_price_minor": price_minor,
        "currency": currency,
    }


async def _cleanup(prefix: str) -> None:
    like = f"{prefix}%"
    await database.execute("DELETE FROM catalog_offers WHERE offer_id LIKE :p", {"p": like})
    await database.execute("DELETE FROM catalog_skus WHERE sku_key LIKE :p", {"p": like})
    await database.execute("DELETE FROM catalog_products WHERE product_key LIKE :p", {"p": like})


async def _seed_row(
    prefix: str,
    *,
    host: str,
    path: str,
    variant_id: str,
    is_first_party: bool,
    catalog_track: str,
    price: Decimal = Decimal("15.00"),
    availability: str = "in_stock",
    price_checked_at: datetime | None = None,
    currency: str = "USD",
    suffix: str = "1",
) -> str:
    pk = f"{prefix}_p_{suffix}"
    sk = f"{prefix}_s_{suffix}"
    oid = f"{prefix}_o_{suffix}"
    await database.execute(
        """
        INSERT INTO catalog_products
            (product_key, merchant_id, platform, source_product_id, catalog_track,
             source_system, title, canonical_url)
        VALUES
            (:pk, :mid, 'shopify', :spid, :track, 'external_product_seeds_mirror_v1', 'Title', :url)
        """,
        {
            "pk": pk,
            "mid": f"{prefix}_m",
            "spid": f"{prefix}_{suffix}",
            "track": catalog_track,
            "url": f"https://www.{host}{path}/?variant={variant_id}",
        },
    )
    await database.execute(
        """
        INSERT INTO catalog_skus
            (sku_key, product_key, merchant_id, platform, source_product_id,
             source_variant_id, title, currency)
        VALUES
            (:sk, :pk, :mid, 'shopify', :spid, :vid, 'Variant', :cur)
        """,
        {
            "sk": sk,
            "pk": pk,
            "mid": f"{prefix}_m",
            "spid": f"{prefix}_{suffix}",
            "vid": variant_id,
            "cur": currency,
        },
    )
    await database.execute(
        """
        INSERT INTO catalog_offers
            (offer_id, sku_key, product_key, merchant_id, catalog_track,
             is_first_party, currency, list_price, merchant_effective_price,
             estimated_best_price, availability, price_checked_at)
        VALUES
            (:oid, :sk, :pk, :mid, :track, :fp, :cur, :price, :price, :price, :avail, :checked)
        """,
        {
            "oid": oid,
            "sk": sk,
            "pk": pk,
            "mid": f"{prefix}_m",
            "track": catalog_track,
            "fp": is_first_party,
            "cur": currency,
            "price": price,
            "avail": availability,
            "checked": price_checked_at,
        },
    )
    return oid


async def test_postgres_writeback_respects_firewall_and_freshness(monkeypatch):
    nonce = uuid.uuid4().hex[:10]
    tag = f"srwb_pg_{nonce}"
    host = f"srwb-pg-{nonce}.example"
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(days=2)
    t_older = t0 - timedelta(hours=1)
    try:
        ext_oid = await _seed_row(
            tag,
            host=host,
            path="/products/ext",
            variant_id="111",
            is_first_party=True,
            catalog_track="external_referral",
            price=Decimal("15.00"),
            availability="in_stock",
            price_checked_at=t0,
            suffix="ext",
        )
        fp_oid = await _seed_row(
            tag,
            host=host,
            path="/products/fp",
            variant_id="222",
            is_first_party=True,
            catalog_track="internal_merchant",
            price=Decimal("25.00"),
            availability="in_stock",
            price_checked_at=t0,
            suffix="fp",
        )

        # Shadow writes nothing
        monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "shadow")
        res_shadow = await wb.observe_live_product_read(
            _obs(host=host, path="/products/ext", variant_id="111", price_minor=1995, available=False),
            now=t1,
        )
        assert res_shadow["outcome"] == "would_update"
        assert res_shadow["price_changed"] is True
        row = await database.fetch_one(
            "SELECT list_price, merchant_effective_price, estimated_best_price, availability, price_checked_at "
            "FROM catalog_offers WHERE offer_id = :oid",
            {"oid": ext_oid},
        )
        assert Decimal(str(row["list_price"])) == Decimal("15.00")

        # On updates eligible external_referral row (even with is_first_party=True)
        # and preserves price_checked_at under trg_catalog_offers_forget_unread_price_check.
        monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
        res_on = await wb.observe_live_product_read(
            _obs(host=host, path="/products/ext", variant_id="111", price_minor=1995, available=False),
            now=t1,
        )
        assert res_on["outcome"] == "updated"
        assert res_on["updated_offers"] == 1
        row = await database.fetch_one(
            "SELECT list_price, merchant_effective_price, estimated_best_price, availability, price_checked_at "
            "FROM catalog_offers WHERE offer_id = :oid",
            {"oid": ext_oid},
        )
        assert Decimal(str(row["list_price"])) == Decimal("19.95")
        assert Decimal(str(row["merchant_effective_price"])) == Decimal("19.95")
        assert Decimal(str(row["estimated_best_price"])) == Decimal("19.95")
        assert row["availability"] == "out_of_stock"
        assert row["price_checked_at"] == t1

        # Same-instant conflicting observation never clears or overwrites price_checked_at
        res_tie = await wb.observe_live_product_read(
            _obs(host=host, path="/products/ext", variant_id="111", price_minor=2199, available=True),
            now=t1,
        )
        assert res_tie["outcome"] == "stale_existing_check"
        row = await database.fetch_one(
            "SELECT list_price, price_checked_at FROM catalog_offers WHERE offer_id = :oid",
            {"oid": ext_oid},
        )
        assert Decimal(str(row["list_price"])) == Decimal("19.95")
        assert row["price_checked_at"] == t1

        # Older observation never overwrites newer price_checked_at
        res_stale = await wb.observe_live_product_read(
            _obs(host=host, path="/products/ext", variant_id="111", price_minor=1111, available=True),
            now=t_older,
        )
        assert res_stale["outcome"] == "stale_existing_check"
        row = await database.fetch_one(
            "SELECT list_price, price_checked_at FROM catalog_offers WHERE offer_id = :oid",
            {"oid": ext_oid},
        )
        assert Decimal(str(row["list_price"])) == Decimal("19.95")
        assert row["price_checked_at"] == t1

        # Connected first-party internal_merchant row is strictly untouched
        res_fp = await wb.observe_live_product_read(
            _obs(host=host, path="/products/fp", variant_id="222", price_minor=9999, available=False),
            now=t1,
        )
        assert res_fp["outcome"] == "ineligible_first_party"
        fp_row = await database.fetch_one(
            "SELECT list_price, estimated_best_price, availability, price_checked_at "
            "FROM catalog_offers WHERE offer_id = :oid",
            {"oid": fp_oid},
        )
        assert Decimal(str(fp_row["list_price"])) == Decimal("25.00")
        assert Decimal(str(fp_row["estimated_best_price"])) == Decimal("25.00")
        assert fp_row["availability"] == "in_stock"
        assert fp_row["price_checked_at"] == t0
    finally:
        await _cleanup(tag)


async def test_postgres_cas_refuses_a_moved_suppressed_or_deleted_link():
    nonce = uuid.uuid4().hex[:10]
    tag = f"srwb_pg_{nonce}"
    host = f"srwb-pg-{nonce}.example"
    try:
        obs, _ = wb._validate_observation(
            _obs(host=host, path="/products/ext", variant_id="111", available=False),
            cached_at=None, now=datetime(2026, 12, 29, tzinfo=timezone.utc),
        )
        oid = await _seed_row(tag, host=host, path="/products/ext", variant_id="111",
                              is_first_party=False, catalog_track="external_referral")
        row, = await wb._fetch_matching_rows(obs)
        for query, key in (
            ("UPDATE catalog_offers SET merchant_id='other' WHERE offer_id=:key", oid),
            ("UPDATE catalog_products SET merchant_id='other' WHERE product_key=:key", row["product_key"]),
            ("UPDATE catalog_skus SET merchant_id='other' WHERE sku_key=:key", row["sku_key"]),
            ("UPDATE catalog_skus SET suppressed_at=now() WHERE sku_key=:key", row["sku_key"]),
            ("UPDATE catalog_skus SET source_variant_id='222' WHERE sku_key=:key", row["sku_key"]),
            ("UPDATE catalog_products SET suppression_reason='denied' WHERE product_key=:key", row["product_key"]),
            ("DELETE FROM catalog_skus WHERE sku_key=:key", row["sku_key"]),
        ):
            async with database.transaction(force_rollback=True):
                await database.execute(query, {"key": key})
                assert not await wb._update_offer_cas(row, obs)
        assert await wb._update_offer_cas(row, obs)
    finally:
        await _cleanup(tag)
