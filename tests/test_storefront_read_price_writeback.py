"""Unit and SQLite integration tests for storefront live-read price write-back."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from databases import Database

from services import storefront_read_price_writeback as wb
from services.payment_orchestration import product_read as reader
from services.payment_orchestration import read_choices


def _obs(**overrides):
    base = {
        "merchant_domain": "store.example",
        "product_url": "https://store.example/products/sample",
        "market": "US",
        "source": "shopify",
        "product_name": "Sample Serum",
        "variant_id": "123456",
        "available": True,
        "observed_price_minor": 1450,
        "currency": "USD",
    }
    base.update(overrides)
    return base


async def _init_sqlite_schema(db: Database) -> None:
    await db.execute(
        """
        CREATE TABLE catalog_products (
            product_key TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            source_product_id TEXT NOT NULL,
            catalog_track TEXT NOT NULL DEFAULT 'external_referral',
            source_system TEXT,
            title TEXT NOT NULL,
            canonical_url TEXT,
            suppressed_at TEXT,
            suppression_reason TEXT
        )
        """
    )
    await db.execute(
        """
        CREATE TABLE catalog_skus (
            sku_key TEXT PRIMARY KEY,
            product_key TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            source_product_id TEXT NOT NULL,
            source_variant_id TEXT NOT NULL,
            title TEXT NOT NULL,
            currency TEXT,
            suppressed_at TEXT,
            suppression_reason TEXT
        )
        """
    )
    await db.execute(
        """
        CREATE TABLE catalog_offers (
            offer_id TEXT PRIMARY KEY,
            sku_key TEXT NOT NULL,
            product_key TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            catalog_track TEXT NOT NULL DEFAULT 'external_referral',
            is_first_party INTEGER NOT NULL DEFAULT 0,
            currency TEXT,
            list_price REAL,
            merchant_effective_price REAL,
            estimated_best_price REAL,
            availability TEXT NOT NULL DEFAULT 'unknown',
            price_checked_at TEXT,
            suppressed_at TEXT,
            suppression_reason TEXT,
            updated_at TEXT
        )
        """
    )


async def _seed(
    db: Database,
    *,
    product_key: str = "p1",
    sku_key: str = "s1",
    offer_id: str = "o1",
    merchant_id: str = "m1",
    canonical_url: str = "https://store.example/products/sample",
    source_variant_id: str = "123456",
    currency: str = "USD",
    list_price: float | None = 12.00,
    merchant_effective_price: float | None = 12.00,
    estimated_best_price: float | None = 12.00,
    availability: str = "in_stock",
    is_first_party: int = 0,
    catalog_track: str = "external_referral",
    price_checked_at: str | None = None,
    product_suppressed_at: str | None = None,
    sku_suppressed_at: str | None = None,
    offer_suppressed_at: str | None = None,
    suppression_reason: str | None = None,
    insert_product: bool = True,
    insert_sku: bool = True,
) -> None:
    if insert_product:
        await db.execute(
            """
            INSERT INTO catalog_products
                (product_key, merchant_id, platform, source_product_id, catalog_track,
                 source_system, title, canonical_url, suppressed_at)
            VALUES
                (:pk, :mid, 'shopify', :spid, :track, 'external_product_seeds_mirror_v1',
                 'Sample Serum', :url, :sup)
            """,
            {
                "pk": product_key,
                "mid": merchant_id,
                "spid": f"sp_{product_key}",
                "track": catalog_track,
                "url": canonical_url,
                "sup": product_suppressed_at,
            },
        )
    if insert_sku:
        await db.execute(
            """
            INSERT INTO catalog_skus
                (sku_key, product_key, merchant_id, platform, source_product_id,
                 source_variant_id, title, currency, suppressed_at)
            VALUES
                (:sk, :pk, :mid, 'shopify', :spid, :vid, 'Default', :cur, :sup)
            """,
            {
                "sk": sku_key,
                "pk": product_key,
                "mid": merchant_id,
                "spid": f"sp_{product_key}",
                "vid": source_variant_id,
                "cur": currency,
                "sup": sku_suppressed_at,
            },
        )
    await db.execute(
        """
        INSERT INTO catalog_offers
            (offer_id, sku_key, product_key, merchant_id, catalog_track,
             is_first_party, currency, list_price, merchant_effective_price,
             estimated_best_price, availability, price_checked_at, suppressed_at, suppression_reason)
        VALUES
            (:oid, :sk, :pk, :mid, :track, :fp, :cur, :lp, :mep, :ebp, :avail, :checked, :sup, :reason)
        """,
        {
            "oid": offer_id,
            "sk": sku_key,
            "pk": product_key,
            "mid": merchant_id,
            "track": catalog_track,
            "fp": is_first_party,
            "cur": currency,
            "lp": list_price,
            "mep": merchant_effective_price,
            "ebp": estimated_best_price,
            "avail": availability,
            "checked": price_checked_at,
            "sup": offer_suppressed_at,
            "reason": suppression_reason,
        },
    )


@pytest.fixture
async def sqlite_db(tmp_path, monkeypatch):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'wb.db'}")
    await db.connect()
    try:
        await _init_sqlite_schema(db)
        monkeypatch.setattr(wb, "IS_POSTGRES", False)
        monkeypatch.setattr(wb, "database", db)
        yield db
    finally:
        await db.disconnect()


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, "off"),
        ("", "off"),
        ("   ", "off"),
        ("off", "off"),
        ("OFF", "off"),
        ("shadow", "shadow"),
        (" ShAdOw ", "shadow"),
        ("on", "on"),
        ("ON", "on"),
        ("true", "off"),
        ("1", "off"),
        ("enabled", "off"),
    ],
)
def test_writeback_mode_reads_per_call_and_fails_closed(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, raising=False)
    else:
        monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, raw)
    assert wb.writeback_mode() == expected


async def test_off_mode_touches_no_db_and_emits_no_logs(monkeypatch, caplog):
    monkeypatch.delenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, raising=False)
    boom = AsyncMock(side_effect=AssertionError("DB must not be touched when off"))
    monkeypatch.setattr(wb.database, "fetch_all", boom)
    monkeypatch.setattr(wb.database, "fetch_one", boom)
    with caplog.at_level(logging.DEBUG, logger=wb.logger.name):
        res = await wb.observe_live_product_read(_obs())
    assert res["mode"] == "off"
    assert res["outcome"] == "disabled"
    assert not caplog.messages
    boom.assert_not_awaited()


@pytest.mark.parametrize(
    "bad_obs,kwargs,expected_outcome",
    [
        ("not-a-dict", {}, "invalid_observation"),
        (_obs(product_options={"variants": []}), {}, "not_single_variant"),
        (_obs(variants=[{"variant_id": "123456"}]), {}, "not_single_variant"),
        (_obs(), {"cached_at": 1700000000}, "cached_observation"),
        (_obs(cached_at=1700000000), {}, "cached_observation"),
        (_obs(observation_age_seconds=5), {}, "cached_observation"),
        (_obs(observation_age_seconds=0), {}, "cached_observation"),
        (_obs(observed_price_minor=True), {}, "invalid_price"),
        (_obs(observed_price_minor=False), {}, "invalid_price"),
        (_obs(observed_price_minor=0), {}, "invalid_price"),
        (_obs(observed_price_minor=-50), {}, "invalid_price"),
        (_obs(observed_price_minor=14.50), {}, "invalid_price"),
        (_obs(observed_price_minor=Decimal("14.50")), {}, "invalid_price"),
        (_obs(observed_price_minor="1450"), {}, "invalid_price"),
        (_obs(observed_price_minor=None), {}, "invalid_price"),
        (_obs(observed_price_minor=10**16), {}, "invalid_price"),
        (_obs(available=1), {}, "invalid_available"),
        (_obs(available=0), {}, "invalid_available"),
        (_obs(available="true"), {}, "invalid_available"),
        (_obs(available=None), {}, "invalid_available"),
        (_obs(market="CA", currency="CAD"), {}, "unsupported_market"),
        (_obs(market="JP", currency="JPY"), {}, "unsupported_market"),
        (_obs(market="AU", currency="AUD"), {}, "unsupported_market"),
        (_obs(market="US", currency="SGD"), {}, "market_currency_mismatch"),
        (_obs(market="SG", currency="USD"), {}, "market_currency_mismatch"),
        (_obs(market="US", currency="EUR"), {}, "market_currency_mismatch"),
        (_obs(market=None, currency="USD"), {}, "market_currency_mismatch"),
        (_obs(merchant_domain=""), {}, "invalid_merchant_domain"),
        (_obs(merchant_domain="localhost"), {}, "invalid_merchant_domain"),
        (_obs(merchant_domain="store.example:443"), {}, "invalid_merchant_domain"),
        (_obs(merchant_domain="https://store.example"), {}, "invalid_merchant_domain"),
        (_obs(merchant_domain="user@store.example"), {}, "invalid_merchant_domain"),
        (_obs(merchant_domain=" store.example"), {}, "invalid_merchant_domain"),
        (_obs(product_url="http://store.example/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://user:pass@store.example/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example:8443/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example:80/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example:0443/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example:/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products/sample?variant=123456"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products/sample?"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products/sample#top"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products/sample#"), {}, "invalid_product_url"),
        (_obs(product_url="https://other.example/products/sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products//sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products/../sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products\\sample"), {}, "invalid_product_url"),
        (_obs(product_url="https://store.example/products/sam\nple"), {}, "invalid_product_url"),
        (_obs(variant_id=""), {}, "invalid_variant_id"),
        (_obs(variant_id="   "), {}, "invalid_variant_id"),
        (_obs(variant_id=" 123456 "), {}, "invalid_variant_id"),
        (_obs(variant_id="123 456"), {}, "invalid_variant_id"),
        (_obs(variant_id="a" * 129), {}, "invalid_variant_id"),
        (_obs(variant_id="123\x00"), {}, "invalid_variant_id"),
        (_obs(variant_id=123456), {}, "invalid_variant_id"),
    ],
)
async def test_validation_fails_closed_without_db_access(
    monkeypatch, caplog, bad_obs, kwargs, expected_outcome
):
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    boom = AsyncMock(side_effect=AssertionError("DB must not be queried on invalid input"))
    monkeypatch.setattr(wb.database, "fetch_all", boom)
    with caplog.at_level(logging.INFO, logger=wb.logger.name):
        res = await wb.observe_live_product_read(bad_obs, **kwargs)
    assert res["outcome"] == expected_outcome
    assert res["updated_offers"] == 0
    boom.assert_not_awaited()
    assert len(caplog.messages) == 1
    payload = json.loads(caplog.messages[0])
    assert payload["event"] == "storefront_read_price_writeback"
    assert payload["outcome"] == expected_outcome
    assert "store.example" not in caplog.messages[0]
    assert "123456" not in caplog.messages[0]


async def test_never_inserts_unindexed_urls(sqlite_db, monkeypatch, caplog):
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    with caplog.at_level(logging.INFO, logger=wb.logger.name):
        res = await wb.observe_live_product_read(_obs())
    assert res["outcome"] == "no_match"
    for table in ("catalog_products", "catalog_skus", "catalog_offers"):
        row = await sqlite_db.fetch_one(f"SELECT COUNT(*) AS c FROM {table}")
        assert row["c"] == 0


async def test_shadow_mode_logs_counts_only_and_writes_nothing(sqlite_db, monkeypatch, caplog):
    old_ts = (datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)).isoformat()
    now_ts = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    await _seed(
        sqlite_db,
        list_price=12.00,
        merchant_effective_price=12.00,
        availability="in_stock",
        price_checked_at=old_ts,
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "shadow")
    with caplog.at_level(logging.INFO, logger=wb.logger.name):
        res = await wb.observe_live_product_read(
            _obs(observed_price_minor=1450, available=False),
            now=now_ts,
        )
    assert res["mode"] == "shadow"
    assert res["outcome"] == "would_update"
    assert res["matched_offers"] == 1
    assert res["updated_offers"] == 0
    assert res["price_changed"] is True

    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o1'")
    assert row["list_price"] == 12.00
    assert row["merchant_effective_price"] == 12.00
    assert row["availability"] == "in_stock"
    assert row["price_checked_at"] == old_ts

    assert len(caplog.messages) == 1
    raw_log = caplog.messages[0]
    parsed = json.loads(raw_log)
    assert parsed["event"] == "storefront_read_price_writeback"
    assert parsed["mode"] == "shadow"
    assert parsed["outcome"] == "would_update"
    assert parsed["matched_offers"] == 1
    assert parsed["price_changed"] is True
    for forbidden in ("store.example", "Sample Serum", "123456", "1450", "14.50", "o1", "p1", "s1"):
        assert forbidden not in raw_log


@pytest.mark.parametrize(
    "stored_url,live_domain,live_url",
    [
        ("https://www.store.example/products/sample/", "store.example", "https://store.example/products/sample"),
        ("https://store.example/products/sample?variant=123456", "www.store.example", "https://www.store.example/products/sample/"),
        ("https://STORE.EXAMPLE/Products/Sample#details", "store.example", "https://store.example:443/products/sample"),
        ("http://www.store.example/products/sample/?ref=x", "store.example", "https://store.example/products/sample"),
    ],
)
async def test_on_mode_normalizes_host_and_path_and_refreshes_sg_and_us(
    sqlite_db, monkeypatch, stored_url, live_domain, live_url
):
    now_ts = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    await _seed(
        sqlite_db,
        canonical_url=stored_url,
        list_price=19.00,
        merchant_effective_price=19.00,
        availability="in_stock",
        price_checked_at=None,
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    res = await wb.observe_live_product_read(
        _obs(
            merchant_domain=live_domain,
            product_url=live_url,
            observed_price_minor=2375,
            available=False,
        ),
        now=now_ts,
    )
    assert res["outcome"] == "updated"
    assert res["updated_offers"] == 1
    assert res["price_changed"] is True
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o1'")
    assert row["list_price"] == pytest.approx(23.75)
    assert row["merchant_effective_price"] == pytest.approx(23.75)
    assert row["estimated_best_price"] == pytest.approx(23.75)
    assert row["availability"] == "out_of_stock"
    assert row["price_checked_at"] == now_ts.isoformat()


async def test_sg_sgd_supported(sqlite_db, monkeypatch):
    now_ts = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    await _seed(
        sqlite_db,
        currency="SGD",
        list_price=20.00,
        merchant_effective_price=20.00,
        availability="out_of_stock",
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    res = await wb.observe_live_product_read(
        _obs(market="SG", currency="SGD", observed_price_minor=2480, available=True),
        now=now_ts,
    )
    assert res["outcome"] == "updated"
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o1'")
    assert row["list_price"] == pytest.approx(24.80)
    assert row["merchant_effective_price"] == pytest.approx(24.80)
    assert row["availability"] == "in_stock"


async def test_like_wildcards_in_path_do_not_cross_match(sqlite_db, monkeypatch):
    await _seed(
        sqlite_db,
        canonical_url="https://store.example/products/blueXserum",
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    res = await wb.observe_live_product_read(
        _obs(product_url="https://store.example/products/blue_serum"),
    )
    assert res["outcome"] == "no_match"


async def test_connected_merchant_firewall(sqlite_db, monkeypatch):
    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(days=1)
    # 1. Connected first-party internal_merchant -> strictly untouched
    await _seed(
        sqlite_db,
        product_key="p_fp",
        sku_key="s_fp",
        offer_id="o_fp",
        canonical_url="https://store.example/products/connected",
        source_variant_id="101",
        is_first_party=1,
        catalog_track="internal_merchant",
        list_price=30.00,
        merchant_effective_price=30.00,
        price_checked_at=t0.isoformat(),
    )
    # 2. Mixed SKU: connected internal_merchant + external_referral (with is_first_party=1)
    await _seed(
        sqlite_db,
        product_key="p_mix",
        sku_key="s_mix",
        offer_id="o_mix_fp",
        canonical_url="https://store.example/products/mixed",
        source_variant_id="202",
        is_first_party=1,
        catalog_track="internal_merchant",
        list_price=40.00,
        merchant_effective_price=40.00,
        price_checked_at=t0.isoformat(),
    )
    await _seed(
        sqlite_db,
        product_key="p_mix",
        sku_key="s_mix",
        offer_id="o_mix_ext_self",
        canonical_url="https://store.example/products/mixed",
        source_variant_id="202",
        is_first_party=1,
        catalog_track="external_referral",
        list_price=40.00,
        merchant_effective_price=40.00,
        price_checked_at=t0.isoformat(),
        insert_product=False,
        insert_sku=False,
    )

    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    res_fp = await wb.observe_live_product_read(
        _obs(
            product_url="https://store.example/products/connected",
            variant_id="101",
            observed_price_minor=9900,
            available=False,
        ),
        now=t1,
    )
    assert res_fp["outcome"] == "ineligible_first_party"
    assert res_fp["updated_offers"] == 0
    row_fp = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o_fp'")
    assert row_fp["list_price"] == 30.00
    assert row_fp["availability"] == "in_stock"
    assert row_fp["price_checked_at"] == t0.isoformat()

    res_mix = await wb.observe_live_product_read(
        _obs(
            product_url="https://store.example/products/mixed",
            variant_id="202",
            observed_price_minor=3500,
            available=False,
        ),
        now=t1,
    )
    assert res_mix["outcome"] == "updated"
    assert res_mix["matched_offers"] == 2
    assert res_mix["eligible_offers"] == 1
    assert res_mix["updated_offers"] == 1
    assert res_mix["skipped_offers"] == 1

    mix_fp = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o_mix_fp'")
    mix_ext = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o_mix_ext_self'")
    assert mix_fp["list_price"] == 40.00
    assert mix_fp["availability"] == "in_stock"
    assert mix_fp["price_checked_at"] == t0.isoformat()
    assert mix_ext["list_price"] == 35.00
    assert mix_ext["merchant_effective_price"] == 35.00
    assert mix_ext["availability"] == "out_of_stock"
    assert mix_ext["price_checked_at"] == t1.isoformat()


async def test_ambiguous_products_and_conflicting_skus_skip(sqlite_db, monkeypatch, caplog):
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    await _seed(sqlite_db, product_key="p1", sku_key="s1", offer_id="o1")
    await _seed(sqlite_db, product_key="p2", sku_key="s2", offer_id="o2")
    with caplog.at_level(logging.INFO, logger=wb.logger.name):
        res = await wb.observe_live_product_read(_obs())
    assert res["outcome"] == "ambiguous_target"
    assert res["updated_offers"] == 0
    assert json.loads(caplog.messages[-1])["outcome"] == "ambiguous_target"

    await sqlite_db.execute("DELETE FROM catalog_offers WHERE offer_id = 'o2'")
    await sqlite_db.execute("DELETE FROM catalog_skus WHERE sku_key = 's2'")
    await sqlite_db.execute("DELETE FROM catalog_products WHERE product_key = 'p2'")
    # Conflicting SKU under same product_key
    await _seed(
        sqlite_db,
        product_key="p1",
        sku_key="s1_dup",
        offer_id="o1_dup",
        insert_product=False,
    )
    res_sku = await wb.observe_live_product_read(_obs())
    assert res_sku["outcome"] == "ambiguous_target"
    assert res_sku["updated_offers"] == 0


async def test_freshness_clock_refresh_and_stale_guard(sqlite_db, monkeypatch):
    t_old = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    t_mid = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    await _seed(
        sqlite_db,
        list_price=14.50,
        merchant_effective_price=14.50,
        estimated_best_price=14.50,
        availability="in_stock",
        price_checked_at=t_old.isoformat(),
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")

    # Same price & availability, older price_checked_at -> refreshes clock with price_changed=False
    res_refresh = await wb.observe_live_product_read(
        _obs(observed_price_minor=1450, available=True),
        now=t_new,
    )
    assert res_refresh["outcome"] == "updated"
    assert res_refresh["price_changed"] is False
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o1'")
    assert row["price_checked_at"] == t_new.isoformat()

    # Identical timestamp & values -> unchanged no-op
    res_same = await wb.observe_live_product_read(
        _obs(observed_price_minor=1450, available=True),
        now=t_new,
    )
    assert res_same["outcome"] == "unchanged"
    assert res_same["updated_offers"] == 0

    # Identical timestamp with different price -> refuses to overwrite same-instant stamp
    res_tie = await wb.observe_live_product_read(
        _obs(observed_price_minor=1899, available=True),
        now=t_new,
    )
    assert res_tie["outcome"] == "stale_existing_check"
    assert res_tie["updated_offers"] == 0

    # Older observation -> never overwrites newer price_checked_at or price
    res_stale = await wb.observe_live_product_read(
        _obs(observed_price_minor=999, available=False),
        now=t_mid,
    )
    assert res_stale["outcome"] == "stale_existing_check"
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = 'o1'")
    assert row["list_price"] == 14.50
    assert row["availability"] == "in_stock"
    assert row["price_checked_at"] == t_new.isoformat()


async def test_cas_race_rolls_back_atomically(sqlite_db, monkeypatch):
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(days=1)
    await _seed(
        sqlite_db,
        product_key="p1",
        sku_key="s1",
        offer_id="o1",
        list_price=12.00,
        merchant_effective_price=12.00,
        price_checked_at=t0.isoformat(),
    )
    await _seed(
        sqlite_db,
        product_key="p1",
        sku_key="s1",
        offer_id="o2",
        list_price=12.00,
        merchant_effective_price=12.00,
        price_checked_at=t0.isoformat(),
        insert_product=False,
        insert_sku=False,
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")

    orig_fetch_one = sqlite_db.fetch_one
    calls = 0

    async def racing_fetch_one(query, values=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            return None  # simulate concurrent edit on o2
        return await orig_fetch_one(query, values)

    monkeypatch.setattr(sqlite_db, "fetch_one", racing_fetch_one)
    res = await wb.observe_live_product_read(
        _obs(observed_price_minor=1550, available=False),
        now=t1,
    )
    assert res["outcome"] == "raced"
    assert res["updated_offers"] == 0
    monkeypatch.setattr(sqlite_db, "fetch_one", orig_fetch_one)

    for oid in ("o1", "o2"):
        row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id = :oid", {"oid": oid})
        assert row["list_price"] == 12.00
        assert row["availability"] == "in_stock"
        assert row["price_checked_at"] == t0.isoformat()


async def test_db_error_is_fail_open_and_logs_only_error_type(monkeypatch, caplog):
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    monkeypatch.setattr(
        wb.database,
        "fetch_all",
        AsyncMock(side_effect=RuntimeError("secret-db-password-leak")),
    )
    with caplog.at_level(logging.INFO, logger=wb.logger.name):
        res = await wb.observe_live_product_read(_obs())
    assert res["outcome"] == "error"
    assert "secret-db-password-leak" not in caplog.messages[0]
    assert json.loads(caplog.messages[0])["error_type"] == "RuntimeError"


async def test_product_read_suppressed_and_wrong_currency_ignored(sqlite_db, monkeypatch):
    await _seed(sqlite_db, offer_id="o_sup", offer_suppressed_at="2026-12-01T00:00:00+00:00")
    await _seed(
        sqlite_db,
        offer_id="o_cur",
        currency="EUR",
        insert_product=False,
        insert_sku=False,
    )
    await _seed(
        sqlite_db,
        offer_id="o_reason",
        suppression_reason="stale",
        insert_product=False,
        insert_sku=False,
    )
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    res = await wb.observe_live_product_read(_obs())
    assert res["outcome"] == "no_match"


# ── product_read.read hook integration tests ──────────────────────────────────────────────────


def _mock_product_read_env(monkeypatch, *, facts, source="shopify"):
    host = "store.example"
    url = f"https://{host}/products/sample"
    req = SimpleNamespace(
        merchant_domain=host,
        product_url=url,
        variant_id="123456" if not isinstance(facts, read_choices.Choices) else None,
        market_country="US",
        quantity=1,
        model_fields_set=set() if isinstance(facts, read_choices.Choices) else {"variant_id"},
    )
    monkeypatch.setattr(reader, "enabled", lambda agent: True)
    monkeypatch.setattr(reader.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(reader.live, "market_currency", lambda m: "USD")
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader, "_observe", AsyncMock(return_value=(facts, source)))
    monkeypatch.setattr(reader, "_seller", AsyncMock())
    return req


async def test_product_read_hook_fires_only_for_fresh_single_variant(monkeypatch):
    called = []

    async def fake_observe(payload, *, now):
        assert now.tzinfo is timezone.utc
        called.append(payload)
        return {"outcome": "updated"}

    monkeypatch.setattr(wb, "observe_live_product_read", fake_observe)

    fresh_facts = reader.Facts("Sample", "123456", 1450, True, cached_at=None)
    req = _mock_product_read_env(monkeypatch, facts=fresh_facts)
    out = await reader.read(req, "tester")
    assert out["product_read"]["observed_price_minor"] == 1450
    assert len(called) == 1
    assert called[0]["variant_id"] == "123456"

    # Cached read skips hook
    called.clear()
    import time

    cached_facts = reader.Facts("Sample", "123456", 1450, True, cached_at=int(time.time()) - 5)
    req_cached = _mock_product_read_env(monkeypatch, facts=cached_facts)
    out_cached = await reader.read(req_cached, "tester")
    assert "observation_age_seconds" in out_cached["product_read"]
    assert called == []

    # Multi-option Choices read skips hook
    called.clear()
    choices = read_choices.Choices(
        "Sample",
        [{"variant_id": "1", "available": True, "unit_price_minor": 1000}],
    )
    req_opts = _mock_product_read_env(monkeypatch, facts=choices)
    out_opts = await reader.read(req_opts, "tester")
    assert "product_options" in out_opts
    assert called == []


async def test_product_read_hook_fails_open_on_error_and_timeout(monkeypatch):
    fresh_facts = reader.Facts("Sample", "123456", 1450, True, cached_at=None)
    req = _mock_product_read_env(monkeypatch, facts=fresh_facts)

    monkeypatch.setattr(
        wb, "observe_live_product_read", AsyncMock(side_effect=RuntimeError("db down"))
    )
    out_err = await reader.read(req, "tester")
    assert out_err["product_read"]["observed_price_minor"] == 1450

    async def slow(_payload, *, now):
        await asyncio.sleep(0.5)

    monkeypatch.setattr(wb, "observe_live_product_read", slow)
    out_timeout = await reader.read(req, "tester")
    assert out_timeout["product_read"]["observed_price_minor"] == 1450


def test_postgres_sql_prepare_collector_sees_only_pg_constants():
    from tests import test_repo_sql_prepare_postgres as scanner

    found = [
        (label, sql)
        for label, sql in scanner.collect_statements()
        if label.startswith("services/storefront_read_price_writeback.py:")
    ]
    sqls = [sql for _, sql in found]
    assert sqls == [wb._SELECT_CANDIDATES_PG_SQL, wb._UPDATE_OFFER_PG_SQL]
    select_pos = scanner._to_positional(wb._SELECT_CANDIDATES_PG_SQL)
    assert "s.source_variant_id = $1" in select_pos
    assert "UPPER(TRIM(COALESCE(o.currency, ''))) = $2" in select_pos
    assert "= $3" in select_pos
    assert "LIMIT $4" in select_pos
    assert "$5" not in select_pos
    assert "chr(58) || '443(/|$)'" in select_pos
    update_pos = scanner._to_positional(wb._UPDATE_OFFER_PG_SQL)
    assert "list_price = $1" in update_pos
    assert "merchant_effective_price = $1" in update_pos
    assert "estimated_best_price = $1" in update_pos
    assert "price_checked_at = $3" in update_pos
    assert "price_checked_at < $3" in update_pos
    assert "price_checked_at IS NOT DISTINCT FROM $10" in update_pos
    assert "product_key = $11" in update_pos
    assert "sku_key = $12" in update_pos
    assert "s.source_variant_id = $13" in update_pos
    assert "p.canonical_url = $14" in update_pos
    assert "merchant_id = $15" in update_pos
    assert "s.platform = $16" in update_pos
    assert "s.source_product_id = $17" in update_pos
    assert "p.catalog_track = $18" in update_pos
    assert "catalog_track = $19" in update_pos
    assert "is_first_party = $20" in update_pos
    assert "$21" not in update_pos


@pytest.mark.parametrize("edit", [
    "UPDATE catalog_offers SET product_key = 'p2', sku_key = 's2' WHERE offer_id='o1'",
    "UPDATE catalog_skus SET source_variant_id = '999999' WHERE sku_key='s1'",
    "UPDATE catalog_products SET canonical_url = 'https://store.example/products/other' WHERE product_key='p1'",
    "UPDATE catalog_products SET suppressed_at = '2026-12-27' WHERE product_key='p1'",
    "UPDATE catalog_skus SET suppressed_at = '2026-12-27' WHERE sku_key='s1'",
])
async def test_live_read_does_not_refresh_reassigned_or_suppressed_target(sqlite_db, monkeypatch, edit):
    """Commit a catalog edit after the SELECT, before the conditional write."""
    await _seed(sqlite_db)
    await _seed(sqlite_db, product_key="p2", sku_key="s2", offer_id="o2",
                source_variant_id="999999", canonical_url="https://store.example/products/other")
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    original = wb._fetch_matching_rows

    async def select_then_move(obs):
        rows = await original(obs)
        assert len(rows) == 1
        await sqlite_db.execute(edit)
        return rows

    monkeypatch.setattr(wb, "_fetch_matching_rows", select_then_move)
    result = await wb.observe_live_product_read(_obs(observed_price_minor=1550, available=False))
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id='o1'")
    assert (row["list_price"], row["availability"], row["price_checked_at"]) == (12.0, "in_stock", None)
    assert result["updated_offers"] == 0
    assert result["outcome"] == "raced"


@pytest.mark.parametrize("selector", [
    "?variant=999999", "?variant_id=999999", "?skuId=other", "?variation_id=999999",
    "?variant=123456&variant=999999", "?variant=123456&sku=123456",
    "?variant=", "?Variant=123456%3Bsku%3D999999", "?%76ariant=999999",
    "?variant=123456;variant=999999", "#variant=999999", "?attribute_pa_size=large",
])
async def test_conflicting_or_ambiguous_stored_selector_is_not_a_match(sqlite_db, monkeypatch, selector):
    await _seed(sqlite_db, canonical_url="https://store.example/products/sample" + selector)
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    result = await wb.observe_live_product_read(_obs(observed_price_minor=1550, available=False))
    assert result["outcome"] == "no_match"
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id='o1'")
    assert (row["list_price"], row["availability"], row["price_checked_at"]) == (12, "in_stock", None)


@pytest.mark.parametrize("edit", [
    "DELETE FROM catalog_products", "DELETE FROM catalog_skus",
    "UPDATE catalog_skus SET source_variant_id='other'",
    "UPDATE catalog_products SET canonical_url='https://store.example/products/other'",
    "UPDATE catalog_products SET suppressed_at='2026-12-27'",
    "UPDATE catalog_skus SET suppressed_at='2026-12-27'",
    "UPDATE catalog_skus SET suppression_reason='denied'",
    "UPDATE catalog_products SET suppression_reason='denied'",
    "UPDATE catalog_offers SET sku_key='other'",
    "UPDATE catalog_offers SET product_key='other'",
    "UPDATE catalog_offers SET merchant_id='other'",
    "UPDATE catalog_skus SET merchant_id='other'",
    "UPDATE catalog_products SET merchant_id='other'",
    "UPDATE catalog_products SET platform='other'",
    "UPDATE catalog_skus SET source_product_id='other'",
    "UPDATE catalog_offers SET availability='out_of_stock'",
    "UPDATE catalog_offers SET is_first_party=1, catalog_track='internal_merchant'",
    "UPDATE catalog_offers SET price_checked_at='2026-12-30T01:00:00Z'",
])
async def test_conditional_update_itself_rechecks_target_and_stock(sqlite_db, edit):
    # Interleave directly at the final statement, after any candidate-set checks.
    await _seed(sqlite_db)
    obs, _ = wb._validate_observation(_obs(available=False), cached_at=None,
                                      now=datetime(2026, 12, 29, tzinfo=timezone.utc))
    row, = await wb._fetch_matching_rows(obs)
    await sqlite_db.execute(edit)
    assert not await wb._update_offer_cas(row, obs)
    assert await sqlite_db.fetch_val("SELECT list_price FROM catalog_offers WHERE offer_id='o1'") == 12


async def test_new_matching_target_between_lookup_and_transaction_refuses_all(sqlite_db, monkeypatch):
    await _seed(sqlite_db)
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    original = wb._fetch_matching_rows

    async def select_then_duplicate(obs):
        rows = await original(obs)
        await _seed(sqlite_db, product_key="p2", sku_key="s2", offer_id="o2")
        return rows

    monkeypatch.setattr(wb, "_fetch_matching_rows", select_then_duplicate)
    result = await wb.observe_live_product_read(_obs(available=False))
    assert result["outcome"] == "raced" and result["updated_offers"] == 0
    assert await sqlite_db.fetch_val("SELECT COUNT(*) FROM catalog_offers WHERE price_checked_at IS NULL") == 2


@pytest.mark.parametrize("old_stock", [True, False])
async def test_slow_seller_check_cannot_restamp_old_stock_as_new(sqlite_db, monkeypatch, old_stock):
    await _seed(sqlite_db)
    monkeypatch.setenv(wb.STOREFRONT_READ_PRICE_WRITEBACK_ENV, "on")
    old = reader.Facts("Sample", "123456", 1350, old_stock)
    recent = reader.Facts("Sample", "123456", 875, not old_stock)
    req = _mock_product_read_env(monkeypatch, facts=old)
    monkeypatch.setattr(reader, "_observe", AsyncMock(side_effect=[(old, "shopify"), (recent, "shopify")]))
    start = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(reader, "datetime", SimpleNamespace(now=lambda tz: clock[0]))
    # Replay the two actual hook arguments outside the best-effort request timeout.
    original = wb.observe_live_product_read
    calls = []

    async def capture(payload, *, now):
        calls.append((payload, now))

    async def seller(host, path, facts, market):
        if facts is old:
            clock[0] += timedelta(seconds=1)
            await reader.read(req, "tester")
            clock[0] += timedelta(seconds=1)

    monkeypatch.setattr(reader, "_seller", seller)
    monkeypatch.setattr(wb, "observe_live_product_read", capture)
    await reader.read(req, "tester")
    assert [stamp for _, stamp in calls] == [start + timedelta(seconds=1), start]
    results = [await original(payload, now=stamp) for payload, stamp in calls]
    assert [r["outcome"] for r in results] == ["updated", "stale_existing_check"]
    row = await sqlite_db.fetch_one("SELECT * FROM catalog_offers WHERE offer_id='o1'")
    assert (row["list_price"], row["availability"]) == (8.75, "out_of_stock" if old_stock else "in_stock")
