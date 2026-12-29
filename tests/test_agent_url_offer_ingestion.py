"""Unit and route tests for the Agent-Observed URL Offer Ledger (migration 346)."""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from fastapi.testclient import TestClient

from db import agenpaz_store_verdicts
from db import agent_observed_url_offers as repo
from main import app
from services import agent_url_offer_ingestion as svc
from services import offers_partner_input as opi
from services.payment_orchestration import product_read as reader
from services.payment_orchestration import read_choices
from services.payment_orchestration import shopify_link_evidence as sle
from services.seller_admission import exclusion_check as sx

REPO_ROOT = Path(__file__).resolve().parents[1]
UP_346 = REPO_ROOT / "db" / "migrations" / "346_agent_observed_url_offers.sql.disabled"
DOWN_346 = REPO_ROOT / "db" / "migrations" / "down" / "346_agent_observed_url_offers_down.sql"

EAN13 = "4006381333931"
EAN13_GTIN14 = EAN13.zfill(14)
RESTRICTED_EAN13 = "2000000000015"  # prefix 20, valid check digit
INVOKE = "/agent/shop/v1/invoke"


class _SqliteDbAdapter:
    """Minimal async wrapper around aiosqlite supporting named `:param` binds."""

    url = "sqlite+aiosqlite:///:memory:"

    def __init__(self, conn: aiosqlite.Connection):
        self._conn = conn
        self._conn.row_factory = aiosqlite.Row

    async def execute(self, sql: str, values: dict | None = None):
        cur = await self._conn.execute(sql, values or {})
        await self._conn.commit()
        return cur

    async def fetch_one(self, sql: str, values: dict | None = None):
        cur = await self._conn.execute(sql, values or {})
        row = await cur.fetchone()
        await self._conn.commit()
        return dict(row) if row is not None else None

    async def fetch_all(self, sql: str, values: dict | None = None):
        cur = await self._conn.execute(sql, values or {})
        rows = await cur.fetchall()
        await self._conn.commit()
        return [dict(r) for r in rows]


@pytest.fixture
async def sqlite_db():
    async with aiosqlite.connect(":memory:") as conn:
        db = _SqliteDbAdapter(conn)
        await db.execute(repo.SQLITE_CREATE_TABLE_SQL)
        await db.execute(
            """
            CREATE TABLE merchant_stores (
                store_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                name TEXT NOT NULL,
                domain TEXT,
                status TEXT DEFAULT 'connected'
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE external_product_seeds (
                id TEXT PRIMARY KEY,
                domain TEXT,
                canonical_url TEXT,
                destination_url TEXT,
                attached_variant_id TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE catalog_products (
                product_key TEXT PRIMARY KEY,
                merchant_id TEXT,
                source_domain TEXT,
                canonical_url TEXT,
                source_product_id TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE catalog_skus (
                sku_key TEXT PRIMARY KEY,
                product_key TEXT,
                source_variant_id TEXT
            )
            """
        )
        yield db


def _sample_obs(**overrides) -> dict:
    base = {
        "merchant_domain": "freshshop.example",
        "product_url": "https://freshshop.example/products/hydrating-serum",
        "market": "US",
        "currency": "USD",
        "source": "shopify",
        "product_name": "Hydrating Serum",
        "variant_id": "4400112233",
        "available": True,
        "observed_price_minor": 3250,
    }
    base.update(overrides)
    return base


def _allow_firewalls(monkeypatch, *, connected=False, negative=None, excluded_exc=None):
    monkeypatch.setattr(repo, "IS_POSTGRES", False)
    monkeypatch.setattr(
        agenpaz_store_verdicts,
        "standing",
        AsyncMock(return_value=agenpaz_store_verdicts.Standing(negative=negative, positive=False)),
    )
    if excluded_exc is not None:
        monkeypatch.setattr(sx, "require_seller_not_excluded", AsyncMock(side_effect=excluded_exc))
    else:
        monkeypatch.setattr(
            sx,
            "require_seller_not_excluded",
            AsyncMock(return_value=sx.SellerVerdict(False, None, "live")),
        )
    if connected:
        monkeypatch.setattr(repo, "is_connected_merchant_host", AsyncMock(return_value=True))


# ── Switch defaults & validation ──────────────────────────────────────────────────────────────


def test_switches_default_off_and_parse_case_insensitively(monkeypatch):
    monkeypatch.delenv(svc.INGESTION_ENV, raising=False)
    monkeypatch.delenv(svc.RESOLVE_ENV, raising=False)
    assert not svc.ingestion_enabled()
    assert not svc.resolve_enabled()

    for bad in ("", "false", "1", "yes", "shadow", "maybe"):
        monkeypatch.setenv(svc.INGESTION_ENV, bad)
        monkeypatch.setenv(svc.RESOLVE_ENV, bad)
        assert not svc.ingestion_enabled()
        assert not svc.resolve_enabled()

    monkeypatch.setenv(svc.INGESTION_ENV, " On ")
    monkeypatch.setenv(svc.RESOLVE_ENV, "ON")
    assert svc.ingestion_enabled()
    assert svc.resolve_enabled()


@pytest.mark.asyncio
async def test_writer_disabled_sandbox_and_synthetic_skip(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.delenv(svc.INGESTION_ENV, raising=False)
    res_off = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_off == {"enabled": False, "outcome": "disabled", "upserted": 0}

    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: True)
    res_sb = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_sb["outcome"] == "skipped_sandbox"

    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: True)
    res_syn = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_syn["outcome"] == "skipped_synthetic"

    rows = await sqlite_db.fetch_all("SELECT * FROM agent_observed_url_offers")
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({"cached_at": 123}, "cached_observation"),
        ({"observation_age_seconds": 10}, "cached_observation"),
        ({"variants": []}, "not_single_variant"),
        ({"product_options": {}}, "not_single_variant"),
        ({"observed_price_minor": 0}, "invalid_price"),
        ({"observed_price_minor": -5}, "invalid_price"),
        ({"observed_price_minor": True}, "invalid_price"),
        ({"observed_price_minor": 19.99}, "invalid_price"),
        ({"available": "true"}, "invalid_available"),
        ({"market": "ZZ", "currency": "USD"}, "unsupported_market"),
        ({"market": "US", "currency": "SGD"}, "market_currency_mismatch"),
        ({"merchant_domain": "127.0.0.1", "product_url": "https://127.0.0.1/products/x"}, "invalid_store_host"),
        ({"merchant_domain": "localhost", "product_url": "https://localhost/products/x"}, "invalid_store_host"),
        ({"merchant_domain": "xn--bcher-kva.example", "product_url": "https://xn--bcher-kva.example/products/x"}, "invalid_store_host"),
        ({"product_url": "http://freshshop.example/products/hydrating-serum"}, "invalid_product_url"),
        ({"product_url": "https://freshshop.example:8443/products/hydrating-serum"}, "invalid_product_url"),
        ({"product_url": "https://user:pass@freshshop.example/products/hydrating-serum"}, "invalid_product_url"),
        ({"product_url": "https://other.example/products/hydrating-serum"}, "invalid_product_url"),
        ({"product_url": "https://freshshop.example/"}, "invalid_product_url"),
        ({"variant_id": ""}, "invalid_variant_id"),
        ({"variant_id": "bad id"}, "invalid_variant_id"),
    ],
)
async def test_writer_rejects_invalid_observations(monkeypatch, sqlite_db, overrides, expected):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    res = await svc.observe_live_product_read(_sample_obs(**overrides), db=sqlite_db)
    assert res["outcome"] == expected
    assert res["upserted"] == 0
    assert await sqlite_db.fetch_all("SELECT * FROM agent_observed_url_offers") == []


# ── Firewall & zero PII ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_writer_firewalls_connected_merchant_negative_verdict_and_exclusion(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    # 1. Connected merchant in merchant_stores (active / connected, with www/https/uppercase)
    await sqlite_db.execute(
        "INSERT INTO merchant_stores VALUES ('s1', 'm1', 'shopify', 'Shop', 'https://www.FreshShop.example/', 'active')"
    )
    res_conn = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_conn["outcome"] == "skipped_connected_merchant"

    await sqlite_db.execute("UPDATE merchant_stores SET status = 'connected' WHERE store_id = 's1'")
    assert await svc.observe_live_product_read(_sample_obs(), db=sqlite_db) == {
        "enabled": True,
        "outcome": "skipped_connected_merchant",
        "upserted": 0,
    }

    # Inactive merchant store is allowed
    await sqlite_db.execute("UPDATE merchant_stores SET status = 'deleted' WHERE store_id = 's1'")

    # 2. Negative store verdict
    monkeypatch.setattr(
        agenpaz_store_verdicts,
        "standing",
        AsyncMock(return_value=agenpaz_store_verdicts.Standing(negative="login_required", positive=False)),
    )
    res_neg = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_neg["outcome"] == "skipped_negative_verdict"

    # 3. Seller admission exclusion
    _allow_firewalls(monkeypatch, excluded_exc=sx.SellerRefused(sx.SELLER_EXCLUDED))
    res_excl = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_excl["outcome"] == "skipped_excluded_seller"

    # 4. Firewall error fails closed (no write, no exception)
    _allow_firewalls(monkeypatch, excluded_exc=sx.SellerRefused(sx.SELLER_CHECK_UNAVAILABLE))
    res_unavail = await svc.observe_live_product_read(_sample_obs(), db=sqlite_db)
    assert res_unavail["outcome"] == "firewall_unavailable"

    assert await sqlite_db.fetch_all("SELECT * FROM agent_observed_url_offers") == []


@pytest.mark.asyncio
async def test_writer_normalizes_url_gtin_and_never_stores_pii(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)
    t0 = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)

    raw_url = "https://www.freshshop.example/products/hydrating-serum/?utm_source=agent&fbclid=xyz&product_id=99#details"
    obs = _sample_obs(
        merchant_domain="www.freshshop.example",
        product_url=raw_url,
        agent_id="secret-agent-123",
        buyer_ref="buyer@example.com",
        jwt="eyJhbGciOi...",
        ip="203.0.113.10",
        headers={"Authorization": "Bearer secret"},
    )
    res = await svc.observe_live_product_read(
        obs, now=t0, brand="FreshBrand", sku="FS-001", gtin=EAN13, variant_title="30 mL", db=sqlite_db
    )
    assert res == {"enabled": True, "outcome": "upserted", "upserted": 1}

    rows = await sqlite_db.fetch_all("SELECT * FROM agent_observed_url_offers")
    assert len(rows) == 1
    row = rows[0]
    assert row["store_host"] == "freshshop.example"
    assert row["canonical_url"] == opi.product_url_listing(raw_url)
    assert row["canonical_url"] == "https://freshshop.example/products/hydrating-serum?product_id=99"
    assert row["gtin14"] == EAN13_GTIN14
    assert row["sku"] == "FS-001"
    assert row["brand"] == "FreshBrand"
    assert row["variant_title"] == "30 mL"
    assert row["platform"] == "shopify"
    assert row["unit_minor"] == 3250
    assert row["in_stock"] == 1
    assert row["observed_at"] == int(t0.timestamp())
    # Verify zero PII columns exist
    for forbidden in ("agent_id", "buyer_ref", "jwt", "ip", "headers"):
        assert forbidden not in row

    # Restricted GS1 prefix and bad check digits are stored as NULL
    res_restricted = await svc.observe_live_product_read(
        _sample_obs(variant_id="v_restricted"), now=t0, gtin=RESTRICTED_EAN13, db=sqlite_db
    )
    assert res_restricted["outcome"] == "upserted"
    r_row = await sqlite_db.fetch_one(
        "SELECT gtin14 FROM agent_observed_url_offers WHERE variant_id = 'v_restricted'"
    )
    assert r_row["gtin14"] is None


@pytest.mark.asyncio
async def test_monotonic_upsert_and_missing_table_fail_soft(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    t0 = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    t_older = datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc)
    t_newer = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)

    assert (await svc.observe_live_product_read(_sample_obs(observed_price_minor=1000), now=t0, db=sqlite_db))["outcome"] == "upserted"
    # Older observation ignored
    assert (await svc.observe_live_product_read(_sample_obs(observed_price_minor=999), now=t_older, db=sqlite_db))["outcome"] == "stale_ignored"
    row = await sqlite_db.fetch_one("SELECT unit_minor, observed_at FROM agent_observed_url_offers")
    assert row["unit_minor"] == 1000 and row["observed_at"] == int(t0.timestamp())

    # Equal timestamp updates
    assert (await svc.observe_live_product_read(_sample_obs(observed_price_minor=1050), now=t0, db=sqlite_db))["outcome"] == "upserted"
    row = await sqlite_db.fetch_one("SELECT unit_minor FROM agent_observed_url_offers")
    assert row["unit_minor"] == 1050

    # Newer timestamp updates
    assert (await svc.observe_live_product_read(_sample_obs(observed_price_minor=1200, available=False), now=t_newer, db=sqlite_db))["outcome"] == "upserted"
    row = await sqlite_db.fetch_one("SELECT unit_minor, in_stock, observed_at FROM agent_observed_url_offers")
    assert row["unit_minor"] == 1200 and row["in_stock"] == 0 and row["observed_at"] == int(t_newer.timestamp())

    # Missing table fails soft on both write and read
    await sqlite_db.execute("DROP TABLE agent_observed_url_offers")
    res_missing = await svc.observe_live_product_read(_sample_obs(), now=t_newer, db=sqlite_db)
    assert res_missing["outcome"] == "table_missing"
    assert await repo.find_fresh_offers_by_url(
        canonical_url="https://freshshop.example/products/hydrating-serum",
        market_country="US",
        currency="USD",
        min_observed_at=0,
        db=sqlite_db,
    ) == []


# ── Critical isolation invariant: shopify_link_evidence._known stays False ────────────────────


@pytest.mark.asyncio
async def test_shopify_link_evidence_known_remains_false_after_ingest(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)
    monkeypatch.setattr(sle, "database", sqlite_db)

    t0 = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    res = await svc.observe_live_product_read(
        _sample_obs(
            merchant_domain="indie-brand.example",
            product_url="https://indie-brand.example/products/silk-balm",
            variant_id="987654321",
        ),
        now=t0,
        brand="IndieBrand",
        gtin=EAN13,
        db=sqlite_db,
    )
    assert res["outcome"] == "upserted"
    assert len(await sqlite_db.fetch_all("SELECT * FROM agent_observed_url_offers")) == 1
    assert await sqlite_db.fetch_all("SELECT * FROM catalog_products") == []
    assert await sqlite_db.fetch_all("SELECT * FROM external_product_seeds") == []

    known = await sle._known(
        sle.PublicHost("indie-brand.example", dynamic=True),
        "silk-balm",
        "987654321",
        dynamic=True,
    )
    assert known is False


# ── product_read.read hook integration ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_product_read_hook_fires_fresh_single_variant_and_fails_open(monkeypatch):
    host = "freshshop.example"
    url = f"https://{host}/products/sample"
    called = []

    async def fake_ingest(payload, *, now, brand=None):
        called.append((payload, brand, now))
        return {"enabled": True, "outcome": "upserted", "upserted": 1}

    monkeypatch.setattr(svc, "observe_live_product_read", fake_ingest)
    monkeypatch.setattr(reader, "enabled", lambda agent: True)
    monkeypatch.setattr(reader.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(reader.live, "market_currency", lambda m: "USD")
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader, "_seller", AsyncMock())

    req = SimpleNamespace(
        merchant_domain=host,
        product_url=url,
        variant_id="123456",
        market_country="US",
        quantity=1,
        model_fields_set={"variant_id"},
    )
    monkeypatch.setattr(
        reader,
        "_observe",
        AsyncMock(return_value=(reader.Facts("Sample", "123456", 1450, True, brands=("BrandA",), cached_at=None), "shopify")),
    )
    out = await reader.read(req, "tester")
    assert out["product_read"]["observed_price_minor"] == 1450
    assert len(called) == 1
    assert called[0][1] == "BrandA"

    # Cached read skips hook
    called.clear()
    monkeypatch.setattr(
        reader,
        "_observe",
        AsyncMock(return_value=(reader.Facts("Sample", "123456", 1450, True, cached_at=int(time.time()) - 5), "shopify")),
    )
    await reader.read(req, "tester")
    assert called == []

    # Timeout/error never breaks product_read
    async def slow(_payload, *, now, brand=None):
        await asyncio.sleep(0.5)

    monkeypatch.setattr(
        reader,
        "_observe",
        AsyncMock(return_value=(reader.Facts("Sample", "123456", 1450, True, cached_at=None), "shopify")),
    )
    monkeypatch.setattr(svc, "observe_live_product_read", slow)
    out_to = await reader.read(req, "tester")
    assert out_to["product_read"]["observed_price_minor"] == 1450

    monkeypatch.setattr(svc, "observe_live_product_read", AsyncMock(side_effect=RuntimeError("boom")))
    out_err = await reader.read(req, "tester")
    assert out_err["product_read"]["observed_price_minor"] == 1450


# ── offers.resolve route reader integration ───────────────────────────────────────────────────


def _setup_gateway_mocks(monkeypatch, sqlite_db, *, legacy_outcome, legacy_core_response=None):
    import db.database as db_mod
    import routes.agent_shop_gateway as gateway

    monkeypatch.setattr(repo, "IS_POSTGRES", False)
    monkeypatch.setattr(db_mod, "database", sqlite_db)
    monkeypatch.setattr(opi, "_supports_statement_timeout", lambda database: False)
    monkeypatch.setattr(gateway, "get_excluded_merchant_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(opi, "resolve_subject", AsyncMock(return_value=legacy_outcome))
    if legacy_core_response is not None:
        monkeypatch.setattr(gateway, "_handle_offers_resolve", AsyncMock(return_value=legacy_core_response))


@pytest.mark.asyncio
async def test_offers_resolve_serves_fresh_observed_by_url_and_gtin(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    now_ts = int(time.time())
    fresh_dt = datetime.fromtimestamp(now_ts - 3600, tz=timezone.utc)
    stale_dt = datetime.fromtimestamp(now_ts - svc.FRESHNESS_SECONDS - 10, tz=timezone.utc)

    await svc.observe_live_product_read(
        _sample_obs(observed_price_minor=2900, variant_id="v_fresh"),
        now=fresh_dt,
        brand="GlowCo",
        gtin=EAN13,
        sku="GC-1",
        variant_title="50 mL",
        db=sqlite_db,
    )
    await svc.observe_live_product_read(
        _sample_obs(merchant_domain="oldshop.example", product_url="https://oldshop.example/products/hydrating-serum", observed_price_minor=1500, variant_id="v_stale"),
        now=stale_dt,
        brand="OldCo",
        gtin=EAN13,
        db=sqlite_db,
    )

    _setup_gateway_mocks(monkeypatch, sqlite_db, legacy_outcome=opi.SubjectOutcome("unresolved"))
    client = TestClient(app)

    # Default off: stays unresolved
    monkeypatch.delenv(svc.RESOLVE_ENV, raising=False)
    r_off = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": {"product_url": "https://www.freshshop.example/products/hydrating-serum?utm_source=x", "market": "US"}},
    )
    assert r_off.status_code == 200
    assert r_off.json()["subject_resolution"]["status"] == "unresolved"
    assert r_off.json()["offers"] == []

    # Turn reader switch ON
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")

    # By product_url (normalized with www + tracking param stripped)
    r_url = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": {"product_url": "https://www.freshshop.example/products/hydrating-serum/?utm_medium=cpc", "market": "US"}},
    )
    assert r_url.status_code == 200
    body = r_url.json()
    assert body["subject_resolution"] == {"by": "product_url", "status": "resolved"}
    assert body["offers_count"] == 1
    offer = body["offers"][0]
    assert offer["source_type"] == "agent_url_observed"
    assert offer["merchant_price_verified"] is False
    assert offer["stock_verified"] is False
    assert offer["price_stale"] is False
    assert offer["price_as_of"].endswith("Z")
    assert offer["product_url"] == "https://freshshop.example/products/hydrating-serum"
    assert offer["merchant_domain"] == "freshshop.example"
    assert offer["variant_id"] == "v_fresh"
    assert offer["in_stock"] is True
    assert offer["price"] == 29.0
    assert offer["currency"] == "USD"
    assert offer["sku"] == "GC-1"
    assert offer["gtin14"] == EAN13_GTIN14

    # By GTIN (excludes stale row)
    r_gtin = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": {"gtin": EAN13, "market": "US"}},
    )
    assert r_gtin.status_code == 200
    gbody = r_gtin.json()
    assert gbody["subject_resolution"] == {"by": "gtin", "status": "resolved"}
    assert [o["merchant_domain"] for o in gbody["offers"]] == ["freshshop.example"]

    # Wrong market (SG) serves nothing
    r_sg = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": {"gtin": EAN13, "market": "SG"}},
    )
    assert r_sg.status_code == 200
    assert r_sg.json()["subject_resolution"]["status"] == "unresolved"
    assert r_sg.json()["offers"] == []

    # Serve-time seller exclusion drops excluded seller row
    monkeypatch.setattr(
        sx,
        "require_seller_not_excluded",
        AsyncMock(side_effect=sx.SellerRefused(sx.SELLER_EXCLUDED)),
    )
    r_excl = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": {"gtin": EAN13, "market": "US"}},
    )
    assert r_excl.status_code == 200
    assert r_excl.json()["subject_resolution"]["status"] == "unresolved"
    assert r_excl.json()["offers"] == []


@pytest.mark.asyncio
async def test_offers_resolve_appends_and_deduplicates_when_legacy_resolved(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    now_dt = datetime.fromtimestamp(int(time.time()) - 60, tz=timezone.utc)
    # Duplicate of legacy offer (same store + variant)
    await svc.observe_live_product_read(
        _sample_obs(merchant_domain="legacy.example", product_url="https://legacy.example/products/item", variant_id="v1", observed_price_minor=2000),
        now=now_dt,
        gtin=EAN13,
        db=sqlite_db,
    )
    # Additional distinct store offer
    await svc.observe_live_product_read(
        _sample_obs(merchant_domain="extra.example", product_url="https://extra.example/products/item", variant_id="v2", observed_price_minor=1850),
        now=now_dt,
        gtin=EAN13,
        db=sqlite_db,
    )

    legacy_resp = {
        "status": "success",
        "offers": [
            {
                "offer_id": "of:legacy:1",
                "merchant_domain": "www.legacy.example",
                "variant_id": "v1",
                "price": 19.99,
                "currency": "USD",
            }
        ],
        "offers_count": 1,
        "metadata": {"source": "offers.resolve", "sources": []},
    }
    _setup_gateway_mocks(
        monkeypatch,
        sqlite_db,
        legacy_outcome=opi.SubjectOutcome("resolved", product_id="sig_123"),
        legacy_core_response=legacy_resp,
    )
    client = TestClient(app)
    res = client.post(INVOKE, json={"operation": "offers.resolve", "payload": {"gtin": EAN13, "market": "US"}})
    assert res.status_code == 200
    body = res.json()
    assert body["subject_resolution"] == {"by": "gtin", "status": "resolved"}
    assert body["offers_count"] == 2
    assert [o["offer_id"] for o in body["offers"]][0] == "of:legacy:1"
    assert body["offers"][1]["source_type"] == "agent_url_observed"
    assert body["offers"][1]["merchant_domain"] == "extra.example"
    assert body["metadata"]["has_agent_url_observed"] is True


@pytest.mark.asyncio
async def test_offers_resolve_respects_ambiguity_and_restricted_gtin_and_scope(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    _setup_gateway_mocks(
        monkeypatch,
        sqlite_db,
        legacy_outcome=opi.SubjectOutcome("ambiguous"),
    )
    client = TestClient(app)
    r_amb = client.post(INVOKE, json={"operation": "offers.resolve", "payload": {"gtin": EAN13, "market": "US"}})
    assert r_amb.status_code == 200
    assert r_amb.json()["subject_resolution"]["status"] == "ambiguous"

    # Restricted GTIN stays unresolved with reason restricted_gtin
    partner = opi.read_partner_input(gtin=RESTRICTED_EAN13)
    base = opi.not_resolved_response(partner, "unresolved", merchant_scope=None, why=opi.RESTRICTED_GTIN_REASON)
    out = await svc.merge_observed_offers(base, partner=partner, market="US", merchant_scope=None, db=sqlite_db)
    assert out == base


@pytest.mark.asyncio
async def test_url_variant_filtering_and_conflicting_seller_variant_guards(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    now_dt = datetime.fromtimestamp(int(time.time()) - 30, tz=timezone.utc)

    # Rejects URL ?variant= conflicting with observation variant_id, selling_plan, or synthetic variant_id.
    assert (
        await svc.observe_live_product_read(
            _sample_obs(
                product_url="https://freshshop.example/products/hydrating-serum?variant=222",
                variant_id="111",
            ),
            now=now_dt,
            db=sqlite_db,
        )
    )["outcome"] == "conflicting_url_variant"
    assert (
        await svc.observe_live_product_read(
            _sample_obs(
                product_url="https://freshshop.example/products/hydrating-serum?variant=111&selling_plan=9",
                variant_id="111",
            ),
            now=now_dt,
            db=sqlite_db,
        )
    )["outcome"] == "invalid_product_url"
    assert (
        await svc.observe_live_product_read(
            _sample_obs(variant_id="default"),
            now=now_dt,
            db=sqlite_db,
        )
    )["outcome"] == "invalid_variant_id"

    # Ingest two distinct variants on the same product URL (one observed with ?variant=111, one without).
    assert (
        await svc.observe_live_product_read(
            _sample_obs(
                product_url="https://freshshop.example/products/hydrating-serum?variant=111",
                variant_id="111",
                observed_price_minor=19900,
            ),
            now=now_dt,
            db=sqlite_db,
        )
    )["outcome"] == "upserted"
    assert (
        await svc.observe_live_product_read(
            _sample_obs(
                product_url="https://freshshop.example/products/hydrating-serum",
                variant_id="222",
                observed_price_minor=500,
            ),
            now=now_dt,
            db=sqlite_db,
        )
    )["outcome"] == "upserted"

    _setup_gateway_mocks(monkeypatch, sqlite_db, legacy_outcome=opi.SubjectOutcome("unresolved"))
    client = TestClient(app)

    # Variant-pinned product_url (?variant=111) returns ONLY variant 111 ($199), never sibling 222 ($5).
    r_v111 = client.post(
        INVOKE,
        json={
            "operation": "offers.resolve",
            "payload": {
                "product_url": "https://freshshop.example/products/hydrating-serum?variant=111",
                "market": "US",
            },
        },
    )
    assert r_v111.status_code == 200
    b_v111 = r_v111.json()
    assert [o["variant_id"] for o in b_v111["offers"]] == ["111"]
    assert b_v111["offers"][0]["price"] == 199.0

    # Unobserved variant (?variant=999) stays unresolved instead of returning sibling variants.
    r_v999 = client.post(
        INVOKE,
        json={
            "operation": "offers.resolve",
            "payload": {
                "product_url": "https://freshshop.example/products/hydrating-serum?variant=999",
                "market": "US",
            },
        },
    )
    assert r_v999.status_code == 200
    assert r_v999.json()["subject_resolution"]["status"] == "unresolved"
    assert r_v999.json()["offers"] == []

    # Domain-scoped product.merchant_id for another domain never returns freshshop.example offers.
    r_other_domain = client.post(
        INVOKE,
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"merchant_id": "othershop.example"},
                "product_url": "https://freshshop.example/products/hydrating-serum",
                "market": "US",
            },
        },
    )
    assert r_other_domain.status_code == 200
    assert r_other_domain.json()["offers"] == []

    # Serve-time connected merchant check withholds offers if the store later onboarded into merchant_stores.
    await sqlite_db.execute(
        "INSERT INTO merchant_stores VALUES ('s_now_conn', 'm_conn', 'shopify', 'Fresh', 'freshshop.example', 'active')"
    )
    r_conn = client.post(
        INVOKE,
        json={
            "operation": "offers.resolve",
            "payload": {
                "product_url": "https://freshshop.example/products/hydrating-serum",
                "market": "US",
            },
        },
    )
    assert r_conn.status_code == 200
    assert r_conn.json()["subject_resolution"]["status"] == "unresolved"
    assert r_conn.json()["offers"] == []


# ── Static SQL PREPARE collector & migration invariants ───────────────────────────────────────


def test_postgres_sql_prepare_collector_sees_only_pg_constants():
    from tests import test_repo_sql_prepare_postgres as scanner

    found = [
        sql
        for label, sql in scanner.collect_statements()
        if label.startswith("db/agent_observed_url_offers.py:")
    ]
    expected = [
        repo._CHECK_CONNECTED_MERCHANT_PG_SQL,
        repo._SELECT_CATALOG_URL_GUARD_PG_SQL,
        repo._SELECT_EXTERNAL_URL_GUARD_PG_SQL,
        repo._SELECT_CATALOG_GTIN_GUARD_PG_SQL,
        repo._UPSERT_OFFER_PG_SQL,
        repo._UPSERT_OFFER_PG_SQL,
        repo._SET_STATEMENT_TIMEOUT_PG_SQL,
        repo._SELECT_BY_URL_PG_SQL,
        repo._SELECT_BY_URL_PG_SQL,
        repo._SET_STATEMENT_TIMEOUT_PG_SQL,
        repo._SELECT_BY_GTIN_PG_SQL,
        repo._SELECT_BY_GTIN_PG_SQL,
        repo._SET_STATEMENT_TIMEOUT_PG_SQL,
        repo._SELECT_BY_URL_VARIANT_PG_SQL,
        repo._SELECT_BY_URL_VARIANT_PG_SQL,
        repo._SET_STATEMENT_TIMEOUT_PG_SQL,
        repo._SELECT_BY_GTIN_VARIANT_PG_SQL,
        repo._SELECT_BY_GTIN_VARIANT_PG_SQL,
        repo._SET_STATEMENT_TIMEOUT_PG_SQL,
    ]
    assert found == expected

    # Verify parameter conversion produces contiguous positional placeholders
    assert "$1" in scanner._to_positional(repo._CHECK_CONNECTED_MERCHANT_PG_SQL)
    cat_guard_pos = scanner._to_positional(repo._SELECT_CATALOG_URL_GUARD_PG_SQL)
    ext_guard_pos = scanner._to_positional(repo._SELECT_EXTERNAL_URL_GUARD_PG_SQL)
    for guard_pos in (cat_guard_pos, ext_guard_pos):
        for i in range(1, 6):
            assert f"${i}" in guard_pos
        assert "$6" not in guard_pos
    gtin_guard_pos = scanner._to_positional(repo._SELECT_CATALOG_GTIN_GUARD_PG_SQL)
    for i in range(1, 5):
        assert f"${i}" in gtin_guard_pos
    assert "$5" not in gtin_guard_pos
    upsert_pos = scanner._to_positional(repo._UPSERT_OFFER_PG_SQL)
    for i in range(1, 17):
        assert f"${i}" in upsert_pos
    assert "$17" not in upsert_pos
    url_pos = scanner._to_positional(repo._SELECT_BY_URL_PG_SQL)
    for i in range(1, 6):
        assert f"${i}" in url_pos
    assert "$6" not in url_pos
    gtin_pos = scanner._to_positional(repo._SELECT_BY_GTIN_PG_SQL)
    for i in range(1, 6):
        assert f"${i}" in gtin_pos
    assert "$6" not in gtin_pos
    for variant_sql in (repo._SELECT_BY_URL_VARIANT_PG_SQL, repo._SELECT_BY_GTIN_VARIANT_PG_SQL):
        v_pos = scanner._to_positional(variant_sql)
        for i in range(1, 7):
            assert f"${i}" in v_pos
        assert "$7" not in v_pos


def test_migration_346_shape_and_markers():
    up_sql = UP_346.read_text(encoding="utf-8")
    down_sql = DOWN_346.read_text(encoding="utf-8")
    assert up_sql.startswith("-- HAND-APPLIED ONLY")
    assert "schema-guard-exempt:" in up_sql
    assert "public.agent_observed_url_offers" in up_sql
    assert "idx_agent_observed_url_offers_canonical_market" in up_sql
    assert "idx_agent_observed_url_offers_gtin14_market" in up_sql
    assert "WHERE gtin14 IS NOT NULL" in up_sql
    assert "PRIMARY KEY (store_host, canonical_url, market_country, variant_id)" in up_sql
    for pii in ("agent_id", "buyer_ref", "jwt", "ip_address", "request_headers"):
        assert pii not in up_sql.split("-- @part 1-table transaction", 1)[1]
    assert "DROP TABLE IF EXISTS public.agent_observed_url_offers;" in down_sql
    assert "read committed" in down_sql

    # Verify DO $shape$ expected column string matches the CREATE TABLE DDL alphabetically
    create_body = re.search(r"CREATE TABLE IF NOT EXISTS public\.agent_observed_url_offers \((.*?)\);", up_sql, re.S)
    assert create_body is not None
    type_map = {
        "BIGINT": "bigint",
        "BOOLEAN": "boolean",
        "TIMESTAMPTZ": "timestamp with time zone",
    }
    cols = []
    for raw_line in create_body.group(1).splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.startswith(("CONSTRAINT", "CHECK", "PRIMARY KEY")):
            continue
        m = re.match(r"^([a-z0-9_]+)\s+(VARCHAR\(\d+\)|BIGINT|BOOLEAN|TIMESTAMPTZ)(.*)$", line)
        assert m is not None, line
        col, col_type, rest = m.groups()
        pg_type = (
            f"character varying({col_type[8:-1]})"
            if col_type.startswith("VARCHAR(")
            else type_map[col_type]
        )
        not_null = " not null" if "NOT NULL" in rest else ""
        cols.append((col, f"{col} {pg_type}{not_null}"))
    expected_shape = ", ".join(desc for _, desc in sorted(cols, key=lambda item: item[0]))
    shape_block = re.search(r"IF found_columns IS DISTINCT FROM\s+(.*?)\s+OR found_constraints IS DISTINCT FROM 'cccp'", up_sql, re.S)
    assert shape_block is not None
    declared_shape = "".join(re.findall(r"'([^']*)'", shape_block.group(1)))
    assert declared_shape == expected_shape
    assert "found_constraint_defs IS DISTINCT FROM" in up_sql
    assert "found_indexes IS DISTINCT FROM" in up_sql
    assert "found_rls IS DISTINCT FROM 'f:f'" in up_sql


# ── Wave 5-6 recheck regressions (#3350) ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_subsecond_time_inversion_limit_and_serve_time_holds(monkeypatch, sqlite_db):
    from datetime import timedelta

    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    # 1. Sub-second older observation in the same integer second never overwrites newer out-of-stock read.
    base_sec = datetime.fromtimestamp(int(time.time()) - 30, tz=timezone.utc)
    newer = base_sec + timedelta(microseconds=950000)
    older = base_sec + timedelta(microseconds=50000)
    assert (
        await svc.observe_live_product_read(
            _sample_obs(available=False, observed_price_minor=9000),
            now=newer,
            db=sqlite_db,
        )
    )["outcome"] == "upserted"
    assert (
        await svc.observe_live_product_read(
            _sample_obs(available=True, observed_price_minor=1000),
            now=older,
            db=sqlite_db,
        )
    )["outcome"] == "stale_ignored"

    partner = opi.read_partner_input(product_url="https://freshshop.example/products/hydrating-serum")
    unresolved_base = opi.not_resolved_response(partner, "unresolved", merchant_scope=None)
    merged = await svc.merge_observed_offers(
        unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
    )
    assert merged["offers_count"] == 1
    assert (merged["offers"][0]["in_stock"], merged["offers"][0]["unit_minor"]) == (False, 9000)

    # 2. Limit is enforced when multiple fresh variants exist.
    for extra_vid in ("4400112234", "4400112235"):
        assert (
            await svc.observe_live_product_read(
                _sample_obs(variant_id=extra_vid, observed_price_minor=3100),
                now=newer,
                db=sqlite_db,
            )
        )["outcome"] == "upserted"
    capped = await svc.merge_observed_offers(
        unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db, limit=1
    )
    assert capped["offers_count"] == 1

    # 3. Sandbox, negative verdict, core not_servable/db_error refusal, and ownership timeout fail closed on read.
    monkeypatch.setattr(svc, "is_sandbox", lambda: True)
    assert (
        await svc.merge_observed_offers(
            unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
        )
    )["offers"] == []
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)

    _allow_firewalls(monkeypatch, negative="login_required")
    assert (
        await svc.merge_observed_offers(
            unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
        )
    )["offers"] == []
    _allow_firewalls(monkeypatch)

    for reason_code in ("NOT_SERVABLE", "DB_ERROR"):
        core_refusal = opi.with_subject_resolution(
            {
                "status": "success",
                "offers": [],
                "offers_count": 0,
                "resolution_mode": "not_servable",
                "metadata": {"source": "offers.resolve", "reason_code": reason_code},
            },
            by="product_url",
            status="resolved",
        )
        out_core = await svc.merge_observed_offers(
            core_refusal, partner=partner, market="US", merchant_scope=None, db=sqlite_db
        )
        assert out_core["offers_count"] == 0

    monkeypatch.setattr(repo, "is_connected_merchant_host", AsyncMock(side_effect=TimeoutError("deadline")))
    assert (
        await svc.merge_observed_offers(
            unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
        )
    )["offers"] == []


@pytest.mark.asyncio
async def test_newer_unavailable_observation_updates_historical_tx_offer(monkeypatch, sqlite_db):
    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    now_dt = datetime.now(timezone.utc)
    await svc.observe_live_product_read(
        _sample_obs(available=False, observed_price_minor=9999),
        now=now_dt,
        db=sqlite_db,
    )
    partner = opi.read_partner_input(product_url="https://freshshop.example/products/hydrating-serum")
    tx_base = {
        "status": "success",
        "offers": [
            {
                "offer_id": "of:tx_verified:1",
                "store_host": "freshshop.example",
                "product_url": "https://freshshop.example/products/hydrating-serum",
                "variant_id": "4400112233",
                "currency": "USD",
                "price": None,
                "price_stale": True,
                "live_quote_required": True,
                "last_paid_day": "2026-12-17",
                "completed_orders_30d": 1,
                "last_paid_price": {"amount": 32.5, "unit_minor": 3250, "currency": "USD", "day": "2026-12-17", "completed_orders_30d": 1},
                "transaction_verified": True,
                "source": {
                    "type": "transaction_verified",
                    "store_host": "freshshop.example",
                    "canonical_url": "https://freshshop.example/products/hydrating-serum",
                    "variant_id": "4400112233",
                },
            }
        ],
        "offers_count": 1,
        "resolution_mode": "external_only",
        "metadata": {"source": "offers.resolve", "reason_code": "OK", "sources": []},
        "subject_resolution": {"by": "product_url", "status": "resolved"},
    }
    merged = await svc.merge_observed_offers(
        tx_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
    )
    assert merged["offers_count"] == 1
    assert merged["offers"][0]["in_stock"] is False
    assert merged["offers"][0]["unit_minor"] == 9999
    assert merged["offers"][0]["transaction_verified"] is True


@pytest.mark.asyncio
async def test_prefilter_overflow_verdict_timeout_limit_reconcile_same_day_order_and_tx_veto(
    monkeypatch, sqlite_db
):
    from datetime import timedelta
    from services import transaction_verified_offers as tvo
    from tests import test_transaction_verified_offers as tx_fix

    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    # PostgreSQL missing core table helper never fails soft on Postgres.
    assert repo.is_sqlite_fixture_missing_table(
        RuntimeError('relation "public.merchant_stores" does not exist'),
        "merchant_stores",
        is_postgres=True,
    ) is False

    now_dt = datetime.now(timezone.utc)
    url = "https://freshshop.example/products/hydrating-serum"
    partner = opi.read_partner_input(product_url=url)
    unresolved_base = opi.not_resolved_response(partner, "unresolved", merchant_scope=None)

    # 1. Same-day newer purchase (20m ago) is NOT overwritten by older same-day observation (2h ago),
    #    and limit=1 still reconciles an existing tx offer when a newer observation exists alongside another variant.
    obs_older = now_dt - timedelta(hours=2)
    tx_newer = now_dt - timedelta(minutes=20)
    assert (
        await svc.observe_live_product_read(
            _sample_obs(variant_id="4400112233", available=False, observed_price_minor=9100),
            now=obs_older,
            db=sqlite_db,
        )
    )["outcome"] == "upserted"

    tx_conn = tx_fix._make_sqlite_conn()
    tx_fix._insert_outcome(
        tx_conn,
        purchase_id="ap_sameday",
        store_host="freshshop.example",
        product_path="/products/hydrating-serum",
        variant_id="4400112233",
        unit_minor=3250,
        days_ago=0,
        now_utc=tx_newer,
    )
    tx_adapter = tx_fix.SQLiteAdapter(tx_conn)
    tx_offers_sameday = await tvo.resolve_for_product_url(tx_adapter, url, market="US", now=now_dt)
    assert len(tx_offers_sameday) == 1
    tx_resp_sameday = tvo.product_url_resolved_response(partner, tx_offers_sameday, market="US")
    merged_sameday = await svc.merge_observed_offers(
        tx_resp_sameday, partner=partner, market="US", merchant_scope=None, db=sqlite_db, limit=1
    )
    assert merged_sameday["offers"][0]["unit_minor"] == 3250
    assert merged_sameday["offers"][0].get("in_stock") is None

    # Now observe variant 4400112233 AFTER the purchase (5m ago), plus another variant 4400112299 at now_dt;
    # limit=1 must still reconcile the existing 4400112233 tx_offer instead of breaking early on 4400112299.
    assert (
        await svc.observe_live_product_read(
            _sample_obs(variant_id="4400112233", available=False, observed_price_minor=9200),
            now=now_dt - timedelta(minutes=5),
            db=sqlite_db,
        )
    )["outcome"] == "upserted"
    assert (
        await svc.observe_live_product_read(
            _sample_obs(variant_id="4400112299", available=True, observed_price_minor=2450),
            now=now_dt,
            db=sqlite_db,
        )
    )["outcome"] == "upserted"
    tx_offers_again = await tvo.resolve_for_product_url(tx_adapter, url, market="US", now=now_dt)
    tx_resp_again = tvo.product_url_resolved_response(partner, tx_offers_again, market="US")
    merged_limit1 = await svc.merge_observed_offers(
        tx_resp_again, partner=partner, market="US", merchant_scope=None, db=sqlite_db, limit=1
    )
    assert len(merged_limit1["offers"]) == 1
    assert merged_limit1["offers"][0]["variant_id"] == "4400112233"
    assert (merged_limit1["offers"][0]["unit_minor"], merged_limit1["offers"][0]["in_stock"]) == (9200, False)
    tx_conn.close()

    # 2. Verdict lookup timeout fails closed rather than treating timeout as positive standing.
    monkeypatch.setattr(
        agenpaz_store_verdicts,
        "standing",
        AsyncMock(side_effect=TimeoutError("verdict timeout")),
    )
    assert (
        await svc.merge_observed_offers(
            unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
        )
    )["offers"] == []
    _allow_firewalls(monkeypatch)

    # 3. Prefilter >200 similar host URLs never hides a suppressed exact URL row; overflow also fails closed.
    await sqlite_db.execute("ALTER TABLE catalog_products ADD COLUMN suppression_reason TEXT")
    for i in range(205):
        await sqlite_db.execute(
            "INSERT INTO catalog_products (product_key, merchant_id, canonical_url) VALUES (:pk, 'm_live', :u)",
            {"pk": f"cp_other_{i}", "u": f"{url}-{i}"},
        )
    await sqlite_db.execute(
        "INSERT INTO catalog_products (product_key, merchant_id, canonical_url, suppression_reason) VALUES ('cp_sup', 'm_live', :u, 'hidden')",
        {"u": url},
    )
    assert (
        await svc.merge_observed_offers(
            unresolved_base, partner=partner, market="US", merchant_scope=None, db=sqlite_db
        )
    )["offers"] == []


@pytest.mark.asyncio
async def test_many_siblings_exact_variant_reconcile_and_eviction_safe_timestamp(
    monkeypatch, sqlite_db
):
    from datetime import timedelta
    from services import transaction_verified_offers as tvo
    from tests import test_transaction_verified_offers as tx_fix

    _allow_firewalls(monkeypatch)
    monkeypatch.setenv(svc.INGESTION_ENV, "on")
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(svc.RESOLVE_ENV, "on")
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    monkeypatch.setattr(svc, "is_sandbox", lambda: False)
    monkeypatch.setattr(svc, "is_synthetic_call", lambda: False)

    now_dt = datetime.now(timezone.utc)
    if now_dt.hour < 2:
        pytest.skip("Requires at least 2 hours elapsed in current UTC day")
    now_ts = int(now_dt.timestamp())
    url = "https://freshshop.example/products/hydrating-serum"
    vid = "4400112233"

    # Observe target variant as sold out at $92 (5m ago), followed by 25 newer $5 in-stock sibling variants.
    assert (
        await svc.observe_live_product_read(
            _sample_obs(variant_id=vid, available=False, observed_price_minor=9200),
            now=now_dt - timedelta(minutes=5),
            db=sqlite_db,
        )
    )["outcome"] == "upserted"
    for i in range(25):
        assert (
            await svc.observe_live_product_read(
                _sample_obs(variant_id=str(int(vid) + i + 1), available=True, observed_price_minor=500),
                now=now_dt - timedelta(seconds=i),
                db=sqlite_db,
            )
        )["outcome"] == "upserted"

    tx_conn = tx_fix._make_sqlite_conn()
    tx_fix._insert_outcome(
        tx_conn,
        purchase_id="ap_sib",
        store_host="freshshop.example",
        product_path="/products/hydrating-serum",
        variant_id=vid,
        unit_minor=4650,
        days_ago=1,
        now_utc=now_dt,
    )
    tx_adapter = tx_fix.SQLiteAdapter(tx_conn)
    for query_url in (url, f"{url}?variant={vid}"):
        partner = opi.read_partner_input(product_url=query_url)
        tx_outcome = await tvo.resolve_for_product_url_outcome(
            tx_adapter, query_url, market="US", limit=1, now=now_dt
        )
        base = tvo.product_url_resolved_response(partner, tx_outcome.offers, market="US")
        merged = await svc.merge_observed_offers(
            base,
            partner=partner,
            market="US",
            merchant_scope=None,
            tx_ended_epochs=dict(tx_outcome.ended_epochs),
            db=sqlite_db,
            now_ts=now_ts,
            limit=1,
        )
        assert [(o["variant_id"], o["unit_minor"], o["in_stock"]) for o in merged["offers"]] == [
            (vid, 9200, False)
        ]
    tx_conn.close()

    # Process-wide cache eviction (2,049 concurrent entries) never lets a 2h-older same-day observation overwrite a newer purchase.
    tx_conn2 = tx_fix._make_sqlite_conn()
    tx_fix._insert_outcome(
        tx_conn2,
        purchase_id="ap_today",
        store_host="freshshop.example",
        product_path="/products/same-day-item",
        variant_id="99001",
        unit_minor=4650,
        days_ago=0,
        now_utc=now_dt,
    )
    assert (
        await svc.observe_live_product_read(
            _sample_obs(
                product_url="https://freshshop.example/products/same-day-item",
                variant_id="99001",
                available=True,
                observed_price_minor=9000,
            ),
            now=now_dt - timedelta(hours=2),
            db=sqlite_db,
        )
    )["outcome"] == "upserted"
    partner2 = opi.read_partner_input(product_url="https://freshshop.example/products/same-day-item")
    tx_out2 = await tvo.resolve_for_product_url_outcome(
        tx_fix.SQLiteAdapter(tx_conn2),
        "https://freshshop.example/products/same-day-item",
        market="US",
        now=now_dt,
    )
    for i in range(2049):
        tvo._remember_offer_ended_epoch({"offer_id": f"evict_{i}"}, now_dt)
    base2 = tvo.product_url_resolved_response(partner2, tx_out2.offers, market="US")
    # Both with per-request tx_ended_epochs AND when precision is lost (tx_ended_epochs=None), 4650 stands.
    for epochs_arg in (dict(tx_out2.ended_epochs), None):
        merged2 = await svc.merge_observed_offers(
            base2,
            partner=partner2,
            market="US",
            merchant_scope=None,
            tx_ended_epochs=epochs_arg,
            db=sqlite_db,
            now_ts=now_ts,
        )
        assert merged2["offers"][0]["unit_minor"] == 4650
    tx_conn2.close()


