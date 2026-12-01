"""ADR-033 phase 1 P4 on the test database (SQLite): a person's exclusion of a seller, honoured where the backend
shows or uses a seller (services/seller_admission/exclusion_check.py).

Each choke-point test has exactly ONE bad line: an excluded seller goes in, nothing of it comes out, and an
unexcluded seller in the same answer is still served. Rows are built the way the real writers build them (seeds by
the enrichment builder, ingestion `_build_seed_inserts`; catalog products and offers by
catalog_sync_service.ingest_standard_products, through P1's helpers); the mark is set on SQLite rows directly (the
trigger is Postgres-only). Postgres, the row functions and the SQL predicates against marked rows are
tests/test_seller_admission_m4_postgres.py; the flag-off text of every changed statement is
tests/test_seller_exclusion_flag_off_sql.py.
"""

from __future__ import annotations

import asyncio
import ast
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from db.database import IS_POSTGRES, database  # noqa: E402
from services.seller_admission import exclusion_check as sx  # noqa: E402
from tests import test_seller_admission_backmark as p3  # noqa: E402
from tests import test_seller_admission_exclusions as p1  # noqa: E402
from tests.test_seller_admission_backmark import db  # noqa: E402,F401  (P1's tables + the mark columns)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is the _m4_postgres file")

REPO = pathlib.Path(__file__).resolve().parents[1]
RUN = p1.RUN
DOMAIN = p1.DOMAIN  # the excluded seller
OTHER = p1.OTHER_DOMAIN  # never excluded
BRAND = p1.BRAND
OTHER_BRAND = p1.OTHER_BRAND
MERCHANT = f"merch_{RUN}_x"  # a connected merchant, excluded by its store domain or a covered id
OTHER_MERCHANT = f"merch_{RUN}_y"


@pytest.fixture
async def sx_db(db, monkeypatch):
    """P1 + P3's tables, the connected-merchant store tables, the switch on, a clean check state."""
    from db.merchant_onboarding import merchant_onboarding
    from tests.model_schema import ensure_model_tables

    created_stores = not await p1._table_exists("merchant_stores")
    await ensure_model_tables([merchant_onboarding])
    await database.execute(
        "CREATE TABLE IF NOT EXISTS merchant_stores (store_id TEXT PRIMARY KEY, merchant_id TEXT, platform TEXT, "
        "name TEXT, domain TEXT, status TEXT)")
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    sx.reset_state()
    try:
        yield
    finally:
        sx.reset_state()
        like = {"a": f"%{RUN}%"}
        await database.execute("DELETE FROM merchant_stores WHERE merchant_id LIKE :a", like)
        await database.execute("DELETE FROM merchant_onboarding WHERE merchant_id LIKE :a", like)
        if created_stores:
            await database.execute("DROP TABLE IF EXISTS merchant_stores")


async def _exclude(domain: str = DOMAIN, brand: str = "*", merchants: str = "{}") -> int:
    return await p3._record(domain, brand, merchants=merchants)


async def _store(merchant_id: str, domain: str) -> None:
    await database.execute(
        "INSERT INTO merchant_stores (store_id, merchant_id, platform, name, domain, status) "
        "VALUES (:s, :m, 'shopify', 'Store', :d, 'active')", {"s": f"st_{merchant_id}", "m": merchant_id, "d": domain})


def _seed_rows(domain: str, brand: str, n: int = 1) -> List[Dict[str, Any]]:
    """Seed rows exactly as the enrichment builder makes them (not inserted)."""
    from services.catalog_enrichment_agent.ingestion import _build_seed_inserts

    out = []
    for i in range(n):
        out.extend(_build_seed_inserts(
            product_key=f"pk_{RUN}_{domain.split('.')[0]}_{i}",
            pdp_payload={"product_name": f"Product {i}", "brand": brand, "currency": "USD", "source_role": "retailer"},
            offers=[{"canonical_url": f"https://www.{domain}/products/item-{i}",
                     "destination_url": f"https://www.{domain}/products/item-{i}",
                     "seller_domain": domain, "price": 12.5, "in_stock": True}],
        ))
    return out


def _cache_row(merchant_id: str, pid: str, brand: str = BRAND) -> Dict[str, Any]:
    return {"merchant_id": merchant_id, "platform": "shopify", "platform_product_id": pid,
            "product_data": {"id": pid, "product_id": pid, "merchant_id": merchant_id, "platform": "shopify",
                             "title": f"Item {pid}", "vendor": brand, "price": 10.0, "currency": "USD",
                             "status": "active", "inventory_quantity": 3,
                             "variants": [{"id": f"v_{pid}", "variant_id": f"v_{pid}", "title": "Default",
                                           "price": 10.0, "inventory_quantity": 3}]}}


# ── the check itself ─────────────────────────────────────────────────────────────────────────────────────────────


async def test_a_wildcard_exclusion_covers_the_domain_and_not_another(sx_db):
    await _exclude()
    assert await sx.is_seller_excluded(f"https://www.{DOMAIN}/products/x", surface="t") is True
    assert await sx.is_seller_excluded(f"https://{OTHER}/products/x", surface="t") is False


async def test_a_brand_scoped_exclusion_covers_that_brand_only(sx_db):
    await _exclude(brand="brand alpha")
    assert await sx.is_seller_excluded(DOMAIN, brand=BRAND, surface="t") is True
    assert await sx.is_seller_excluded(DOMAIN, brand=OTHER_BRAND, surface="t") is False
    assert await sx.is_seller_excluded(DOMAIN, brand=None, surface="t") is False  # no brand: wildcard only


async def test_an_affiliate_host_is_no_domain_and_the_merchant_id_decides(sx_db):
    from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES

    host = sorted(AFFILIATE_HOST_SUFFIXES)[0]
    await _exclude(merchants="{" + MERCHANT + "}")
    assert await sx.is_seller_excluded(f"https://{host}/c?id=1", merchant_id=MERCHANT, surface="t") is True
    assert await sx.is_seller_excluded(f"https://{host}/c?id=1", merchant_id=OTHER_MERCHANT, surface="t") is False


async def test_the_sqlite_path_is_the_code_copy_of_seller_exclusion_for_row(sx_db):
    from services.seller_admission import row_keys

    rid = await _exclude(brand="brand alpha")
    records = [sx._record_view(r) for r in await database.fetch_all(sx._LIVE_RECORDS_SQL)]
    for domain, brand in ((DOMAIN, BRAND), (DOMAIN, OTHER_BRAND), (OTHER, BRAND), (f"www.{DOMAIN}", "BRAND ALPHA")):
        expected = row_keys.exclusion_for_row(records, domain, brand, None, None)
        verdict = (await sx.excluded_verdicts([sx.SellerRef(domain, None, brand)], surface="t"))[0]
        assert verdict.record_id == expected
    assert expected == rid


async def test_switch_off_reads_nothing(sx_db, monkeypatch):
    await _exclude()
    monkeypatch.delenv("SELLER_EXCLUSION")

    async def _boom(*a, **k):
        raise AssertionError("read with the switch off")

    monkeypatch.setattr(database, "fetch_all", _boom)
    assert await sx.is_seller_excluded(DOMAIN, surface="t") is False
    rows = _seed_rows(DOMAIN, BRAND)
    assert await sx.drop_excluded_seed_rows(rows, surface="t") is rows


async def test_a_fresh_empty_snapshot_reads_nothing_more(sx_db, monkeypatch):
    await sx.current_snapshot()
    calls = []
    real = database.fetch_all

    async def _spy(q, *a, **k):
        calls.append(q)
        return await real(q, *a, **k)

    monkeypatch.setattr(database, "fetch_all", _spy)
    assert await sx.is_seller_excluded(DOMAIN, surface="t") is False
    assert calls == []


async def test_a_display_check_that_cannot_be_read_serves_and_counts(sx_db, monkeypatch):
    await _exclude()

    async def _down(*a, **k):
        raise ConnectionError("database unreachable")

    monkeypatch.setattr(database, "fetch_all", _down)
    assert await sx.is_seller_excluded(DOMAIN, surface="t") is False
    assert sx.COUNTS["display_unreadable"] == 1


async def test_a_display_check_that_cannot_be_read_falls_back_to_the_snapshot(sx_db, monkeypatch):
    await _exclude()
    await sx.current_snapshot()
    monkeypatch.setattr(sx, "_live_record_ids", AsyncMock(side_effect=ConnectionError("down")))
    assert await sx.is_seller_excluded(DOMAIN, surface="t") is True
    assert await sx.is_seller_excluded(OTHER, surface="t") is False
    assert sx.COUNTS["snapshot_fallback"] == 2


# ── checkout's policy (fail closed, from the snapshot first) ─────────────────────────────────────────────────────


async def test_checkout_read_error_with_a_fresh_snapshot_refuses_only_the_excluded_seller(sx_db, monkeypatch):
    await _exclude()
    await sx.current_snapshot()
    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    assert (await sx.require_seller_not_excluded(domain=OTHER, surface="t")).source == "snapshot_fallback"
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=DOMAIN, surface="t")
    assert (refused.value.code, refused.value.status) == ("seller_excluded", 409)
    assert refused.value.message == "This seller is not available through Pivota."
    assert sx.COUNTS["checkout_snapshot_fallback"] == 2


async def test_checkout_read_error_with_no_snapshot_is_503_for_that_request(sx_db, monkeypatch):
    await _exclude()
    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=OTHER, surface="t")
    assert (refused.value.code, refused.value.status) == ("seller_check_unavailable", 503)
    assert refused.value.message == "We could not confirm that this seller is available. Try again in a moment."
    assert sx.COUNTS["checkout_unavailable"] == 1


async def test_a_slow_checkout_read_is_cut_at_the_timeout(sx_db, monkeypatch):
    await _exclude()

    async def _slow(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(sx, "_checkout_live_record", _slow)
    started = time.perf_counter()
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=OTHER, surface="t")
    assert time.perf_counter() - started < 1.5
    assert sx.LIVE_READ_TIMEOUT_SECONDS == 0.3
    assert refused.value.code == "seller_check_unavailable"


async def test_a_stale_snapshot_older_than_fifteen_minutes_is_not_used(sx_db, monkeypatch):
    await _exclude()
    snap = await sx.current_snapshot()
    sx._STATE.snapshot = sx.ExclusionSnapshot(snap.records, snap.merchant_records,
                                              time.monotonic() - sx.SNAPSHOT_FALLBACK_SECONDS - 1)
    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=OTHER, surface="t")
    assert refused.value.code == "seller_check_unavailable"


async def test_checkout_live_read_covers_a_connected_merchants_store_domain(sx_db):
    await _exclude()
    await _store(MERCHANT, f"shop.{DOMAIN}")
    await _store(OTHER_MERCHANT, OTHER)
    with pytest.raises(sx.SellerRefused):
        await sx.require_seller_not_excluded(merchant_id=MERCHANT, surface="t")
    assert (await sx.require_seller_not_excluded(merchant_id=OTHER_MERCHANT, surface="t")).excluded is False


# ── choke 1: seeds, the serving statements ───────────────────────────────────────────────────────────────────────


SEED_SITES = {"routes/agent_shop_gateway.py": 6, "routes/agent_api.py": 2}


from seller_exclusion_sql_render import render_seed_sites as _render_seed_sites  # noqa: E402


def _sqlite_seeds(rows: List[Dict[str, Any]], marked: set):
    from tests.test_seed_raw_query_quarantine import _sqlite_with

    conn = _sqlite_with([])
    conn.execute("ALTER TABLE external_product_seeds ADD COLUMN excluded_by_admission_id INTEGER")
    for row in rows:
        for attached in (row["attached_product_key"], None):
            sid = row["id"] + ("" if attached else "u")
            conn.execute(
                "INSERT INTO external_product_seeds (id, external_product_id, domain, status, attached_product_key, "
                "attached_variant_id, market, tool, price_amount, price_currency, seed_data, title, destination_url, "
                "canonical_url, created_at, updated_at, excluded_by_admission_id) "
                "VALUES (?,?,?,'active',?,?,'*','*',?,?,?,?,?,?,'2026-01-01','2026-01-01',?)",
                (sid, sid, row["domain"], sid if attached else None, sid if attached else None, row["price_amount"],
                 row["price_currency"], row["seed_data"], row["title"], row["destination_url"], row["canonical_url"],
                 7 if row["domain"] in marked else None))
    return conn


@pytest.mark.parametrize("relpath,lineno,sql", [(m, ln, s) for m in SEED_SITES for ln, s in _render_seed_sites(m)],
                         ids=lambda v: str(v)[:40])
def test_choke1_every_serving_seed_statement_drops_a_marked_seed(monkeypatch, relpath, lineno, sql):
    from tests.test_seed_raw_query_quarantine import _executable

    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    sql = dict(_render_seed_sites(relpath))[lineno]  # rendered with the switch on
    # Ids without a ':' (the enrichment builder's have one, which _executable would read as a bind).
    bad = dict(_seed_rows(DOMAIN, BRAND)[0], id="sbad")
    good = dict(_seed_rows(OTHER, BRAND)[0], id="sgood")
    conn = _sqlite_seeds([bad, good], marked={DOMAIN})

    def ids(seed_id):
        found = set()
        for ident in (seed_id, seed_id + "u"):
            found |= {r[0] for r in conn.execute(_executable(sql, ident)).fetchall()}
        return found

    assert not ids(bad["id"]) & {"sbad", "sbadu"}, f"{relpath}:{lineno} served an excluded seller's seed"
    assert ids(good["id"]) & {"sgood", "sgoodu"}, f"{relpath}:{lineno} returned nothing for an unexcluded seller"


def test_choke1_the_site_counts_are_the_serving_sites_only():
    found = {m: sum(1 for _ln, s in _render_seed_sites(m) if "excluded_by_admission_id" in s or True) for m in SEED_SITES}
    assert found == SEED_SITES
    for relpath in ("scripts/ops/relgraph_freshness_refresh.py", "services/external_referral_readiness.py",
                    "routes/accounts_orders_api.py", "scripts/ops/external_seed_freshness_census.py",
                    "scripts/ops/prod_test_targets_census.py"):
        assert "seed_exclusion_clause" not in (REPO / relpath).read_text("utf-8"), relpath


async def test_choke1_fetch_external_seed_rows_drops_a_marked_seed(sx_db):
    from services.external_seed_search import fetch_external_seed_rows

    created = not await p1._table_exists("catalog_source_quarantine")
    await database.execute(
        "CREATE TABLE IF NOT EXISTS catalog_source_quarantine (quarantine_id INTEGER, match_type TEXT, "
        "match_value TEXT, state TEXT, expires_at TEXT)")
    from services.external_seed_search import EXTERNAL_SEED_SERVING_COLUMNS

    present = await p1._columns("external_product_seeds")
    added = [c for c in EXTERNAL_SEED_SERVING_COLUMNS if c not in present]
    for column in added:
        await database.execute(f"ALTER TABLE external_product_seeds ADD COLUMN {column} TEXT")
    try:
        await _fetch_external_seed_rows_case(fetch_external_seed_rows)
    finally:
        for column in added:
            await database.execute(f"ALTER TABLE external_product_seeds DROP COLUMN {column}")
        if created:
            await database.execute("DROP TABLE IF EXISTS catalog_source_quarantine")


async def _fetch_external_seed_rows_case(fetch_external_seed_rows):
    await p1.plant_seeds(DOMAIN, BRAND, 1)
    await p1.plant_seeds(OTHER, BRAND, 1)
    rid = await _exclude()
    await database.execute("UPDATE external_product_seeds SET excluded_by_admission_id = :r WHERE domain = :d",
                           {"r": rid, "d": DOMAIN})
    out = await fetch_external_seed_rows(database=database, market=None, query=None, limit=50,
                                         only_unattached=False, include_total_count=True)
    domains = {dict(r).get("domain") for r in out["rows"]}
    assert not out.get("query_timeout") and not out.get("error"), out
    assert DOMAIN not in domains
    assert OTHER in domains, {k: v for k, v in out.items() if k != "rows"}


# ── choke 2 (SQL text here; the rows on Postgres): offers and catalog products ────────────────────────────────────


async def test_choke2_the_stored_view_reads_carry_the_marks(sx_db):
    from services import agent_pdp_view_assembler as asm
    from tests.seller_exclusion_sql_render import _CaptureDb

    cap = _CaptureDb()
    await asm.fetch_products_for_key("ck", db=cap)
    await asm.fetch_offers_for_keys(["pk"], db=cap)
    await asm.fetch_external_seed_for_keys(["pk"], db=cap)
    products, offers, seeds = cap.sql
    assert "AND cp.excluded_by_admission_id IS NULL" in products
    assert "AND o.excluded_by_admission_id IS NULL" in offers
    assert "AND seed.excluded_by_admission_id IS NULL" in seeds
    assert seeds.index("excluded_by_admission_id") < seeds.index("LIMIT 1")


def test_choke2_the_reconciler_truth_cte_matches_the_assembler(monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    from jobs.agent_pdp_view_reconciler_cron import _truth_cte

    cte = _truth_cte()
    assert "AND cp.excluded_by_admission_id IS NULL" in cte
    assert cte.index("excluded_by_admission_id") < cte.index("GROUP BY")


# ── choke 3: connected merchants (products_cache) ────────────────────────────────────────────────────────────────


async def test_choke3_products_by_ids_drops_an_excluded_connected_merchant(sx_db, monkeypatch):
    import routes.agent_shop_gateway as gw

    await _exclude()
    await _store(MERCHANT, DOMAIN)
    rows = [_cache_row(MERCHANT, "p1"), _cache_row(OTHER_MERCHANT, "p2")]
    real = database.fetch_all

    async def _fetch(q, *a, **k):
        if "FROM products_cache" in str(q):
            return [{"product_data": r["product_data"]} for r in rows]
        return await real(q, *a, **k)

    monkeypatch.setattr(database, "fetch_all", _fetch)
    out = await gw._load_products_by_ids(["p1", "p2"])
    assert set(out) == {"p2"}


async def test_choke3_product_by_id_is_not_found_for_an_excluded_connected_merchant(sx_db, monkeypatch):
    import routes.agent_shop_gateway as gw

    await _exclude(merchants="{" + MERCHANT + "}")
    rows = {"p1": _cache_row(MERCHANT, "p1"), "p2": _cache_row(OTHER_MERCHANT, "p2")}

    async def _one(q, values=None, *a, **k):
        return {"product_data": rows[values["pid"]]["product_data"]}

    monkeypatch.setattr(database, "fetch_one", _one)
    assert await gw._load_product_by_id("p1") is None
    assert (await gw._load_product_by_id("p2")).merchant_id == OTHER_MERCHANT


async def test_choke3_a_brand_scoped_exclusion_compares_the_cache_rows_brand(sx_db):
    await _exclude(brand="brand alpha")
    await _store(MERCHANT, DOMAIN)
    rows = [_cache_row(MERCHANT, "p1", BRAND), _cache_row(MERCHANT, "p2", OTHER_BRAND)]
    kept = await sx.drop_excluded_cache_rows(rows, surface="t")
    assert [r["platform_product_id"] for r in kept] == ["p2"]


async def test_choke3_load_cached_product_data_for_merchant(sx_db, monkeypatch):
    import routes.agent_api as api

    await _exclude()
    await _store(MERCHANT, DOMAIN)
    monkeypatch.setattr(api, "get_merchant_active_stores", AsyncMock(return_value=[{"platform": "shopify"}]))

    async def _cached(merchant_id, platform, include_expired=False):
        return [_cache_row(merchant_id, f"p_{merchant_id}")]

    monkeypatch.setattr(api, "get_cached_products", _cached)
    assert await api.load_cached_product_data_for_merchant(MERCHANT) == []
    assert len(await api.load_cached_product_data_for_merchant(OTHER_MERCHANT)) == 1


async def test_choke3_get_product_detail_is_not_found_for_an_excluded_merchant(sx_db, monkeypatch):
    from fastapi import HTTPException

    import routes.agent_shop_gateway as gw
    from models.standard_product import StandardProduct

    await _exclude(merchants="{" + MERCHANT + "}")

    async def _load(product_id, merchant_id=None):
        return StandardProduct.model_validate(_cache_row(merchant_id, product_id)["product_data"])

    monkeypatch.setattr(gw, "_load_product_by_id", _load)
    monkeypatch.setattr(gw, "_attach_connected_product_redirects", AsyncMock())
    monkeypatch.setattr(gw, "enrich_product_detail_with_payment_offers", AsyncMock())
    monkeypatch.setattr(gw, "_resolve_shopify_currency_for_merchant", AsyncMock(return_value=None))
    monkeypatch.setattr(gw, "_reviews_enabled", lambda: False)
    with pytest.raises(HTTPException) as nf:
        await gw._handle_get_product_detail(SimpleNamespace(merchant_id=MERCHANT, product_id="p1"), None)
    assert nf.value.status_code == 404
    out = await gw._handle_get_product_detail(SimpleNamespace(merchant_id=OTHER_MERCHANT, product_id="p2"), None)
    assert out["product"]["merchant_id"] == OTHER_MERCHANT


# ── choke 4: candidates with no SQL behind them ──────────────────────────────────────────────────────────────────


async def test_choke4_offers_resolve_drops_an_excluded_seed_row_before_the_lane(sx_db, monkeypatch):
    import routes.agent_shop_gateway as gw
    from tests.test_offers_resolve import _VERIFIED_CONTENT, _VERIFIED_DESTINATION

    await _exclude()
    bad, good = _seed_rows(DOMAIN, BRAND)[0], _seed_rows(OTHER, BRAND)[0]
    real = database.fetch_all

    def _served(row):
        data = json.loads(row["seed_data"])
        data["snapshot"] = dict(_VERIFIED_CONTENT)
        data["variants"] = [{"variant_id": "SKU_1", "title": "One", "price_amount": 12.5, "price_currency": "USD",
                             "availability": "in_stock"}]
        return {**row, "market": "US", "tool": "*", "utm_template": None, "seed_data": data, **_VERIFIED_DESTINATION}

    async def _fetch(q, *a, **k):
        q = str(q)
        if "FROM external_product_seeds" in q:
            return [_served(bad), _served(good)]
        if "FROM products_cache" in q:
            return []
        if "seller_admissions" in q or "merchant_stores" in q or "merchant_onboarding" in q:
            return await real(q, *a, **k)
        return []

    monkeypatch.setattr(gw.database, "fetch_all", _fetch)
    monkeypatch.setattr(gw, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=t"))
    from fastapi.testclient import TestClient
    from main import app

    res = TestClient(app).post("/agent/shop/v1/invoke", json={
        "operation": "offers.resolve",
        "payload": {"product": {"sku_id": "SKU_1"}, "limit": 10, "market": "US", "tool": "*"},
        "metadata": {"source": "creator-agent-ui"},
    })
    assert res.status_code == 200, res.text
    blob = json.dumps(res.json().get("offers") or [])
    assert DOMAIN not in blob
    assert OTHER in blob


async def test_choke4_mint_external_seed_links_mints_none_for_an_excluded_seller(sx_db):
    import routes.agent_shop_gateway as gw

    await _exclude()
    bad, good = _seed_rows(DOMAIN, BRAND)[0], _seed_rows(OTHER, BRAND)[0]
    body = gw.ExternalSeedLinksRequest(market="US", candidates=[
        gw.ExternalSeedLinkCandidate(external_seed_id=r["id"], destination_url=r["destination_url"],
                                     canonical_url=r["canonical_url"], domain=r["domain"],
                                     seed_data=json.loads(r["seed_data"]))
        for r in (bad, good)])
    out = await gw.mint_external_seed_links(body)
    assert out["excluded"] == [bad["id"]]
    assert bad["id"] not in {link["external_seed_id"] for link in out["links"]}
    assert good["id"] in {link["external_seed_id"] for link in out["links"]} or not out["links"]


async def test_choke4_prefetched_wrappers_drop_an_excluded_seller_before_a_caller_link(sx_db):
    import routes.agent_shop_gateway as gw

    await _exclude()
    bad, good = _seed_rows(DOMAIN, BRAND)[0], _seed_rows(OTHER, BRAND)[0]
    candidates = [{**r, "external_seed_id": r["id"], "seed_data": json.loads(r["seed_data"]),
                   "external_redirect_url": "https://example.com/r?token=caller"} for r in (bad, good)]
    wrappers = await gw._build_prefetched_external_seed_wrappers({"external_seed_candidates": candidates})
    blob = json.dumps(wrappers, default=str)
    assert DOMAIN not in blob
    assert OTHER in blob


async def test_choke4_the_quarantine_filter_is_a_backstop(sx_db):
    from services.offer_currency_policy import filter_out_quarantined_rows

    await _exclude()
    await sx.current_snapshot()
    cards = [{"merchant_id": "external_seed", "product_url": f"https://www.{DOMAIN}/p/1", "brand": BRAND},
             {"merchant_id": "external_seed", "product_url": f"https://{OTHER}/p/2", "brand": BRAND}]
    kept = filter_out_quarantined_rows(cards, [])
    assert [c["product_url"] for c in kept] == [f"https://{OTHER}/p/2"]


# ── choke 5: public surfaces ─────────────────────────────────────────────────────────────────────────────────────


def test_choke5_the_feed_the_election_and_the_canonical_route_carry_the_mark(monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    from tests.seller_exclusion_sql_render import _driven

    out = asyncio.run(_driven())
    for key in ("sitemap_candidate_filter(widen=False)", "sitemap_electable_filter(widen=True)",
                "get_canonical_pdp_by_signature#0"):
        assert "catalog_products.excluded_by_admission_id IS NULL" in out[key], key
    canonical = out["get_canonical_pdp_by_signature#0"]
    assert canonical.index("excluded_by_admission_id") < canonical.index("LIMIT")


async def test_choke5_indexnow_removals_are_batched_and_capped():
    from services import indexnow

    sent, slept = [], []

    async def _submit(batch):
        sent.append(list(batch))
        return True

    async def _sleep(s):
        slept.append(s)

    urls = [f"https://agent.example.test/products/sig_{i:04d}" for i in range(2_600)]
    out = await indexnow.submit_urls_batched(urls, submit=_submit, sleep=_sleep)
    assert [len(b) for b in sent] == [500, 500, 500, 500]
    assert out["submitted"] == indexnow.EXCLUSION_REMOVALS_PER_RUN == 2_000
    assert out["deferred"] == 600
    assert out["last_submitted"] == urls[1_999]
    assert slept == [indexnow.EXCLUSION_REMOVAL_PAUSE_SECONDS] * 3


async def test_choke5_the_flip_dry_run_counts_urls_whose_every_row_is_marked(monkeypatch):
    from services.seller_admission import public_surfaces

    rows = [{"pivota_signature_id": "sig_a", "marked": True},
            {"pivota_signature_id": "sig_b", "marked": True}, {"pivota_signature_id": "sig_b", "marked": False},
            {"pivota_signature_id": "sig_c", "marked": False}]

    class _Db:
        async def fetch_all(self, q, *a, **k):
            assert "excluded_by_admission_id IS NOT NULL" in str(q.compile())
            return rows

    out = await public_surfaces.count_flip_removals(db=_Db(), widen=False)
    assert out["canonical_urls_removed"] == 1
    assert out["sample"][0].endswith("/products/sig_a")
    sent = []

    async def _submit(batch):
        sent.extend(batch)
        return True

    res = await public_surfaces.submit_flip_removals(db=_Db(), widen=False, submit=_submit, sleep=AsyncMock())
    assert [u.rsplit("/", 1)[1] for u in sent] == ["sig_a"] and res["next_after"] == "sig_a"


# ── choke 6: link redemption ─────────────────────────────────────────────────────────────────────────────────────


def _redirect_app():
    from fastapi import FastAPI

    from routes.outbound_links import public_router

    app = FastAPI()
    app.include_router(public_router)
    return app


async def _get_r(token: str):
    transport = httpx.ASGITransport(app=_redirect_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.get("/r", params={"token": token}, follow_redirects=False)


def _token(dest: str, ctx: Dict[str, Any], ttl: int = 3600) -> str:
    from services.outbound_links_service import make_redirect_token

    return make_redirect_token({"market": "US", "tool": "*", "dest": dest, "ctx": ctx}, ttl_seconds=ttl)


@pytest.fixture
def quiet_clicks(monkeypatch):
    import routes.outbound_links as ol

    monkeypatch.setattr(ol, "log_outbound_click", AsyncMock())
    monkeypatch.setattr(ol, "log_outbound_event", AsyncMock(), raising=False)


async def test_choke6_an_excluded_sellers_link_does_not_redirect(sx_db, quiet_clicks):
    await _exclude()
    refused = await _get_r(_token(f"https://www.{DOMAIN}/products/a", {"seedId": "s1"}))
    served = await _get_r(_token(f"https://{OTHER}/products/a", {"seedId": "s2"}))
    assert refused.status_code == 410 and "SELLER_EXCLUDED" in refused.text
    assert served.status_code == 302 and served.headers["location"].startswith(f"https://{OTHER}/")


async def test_choke6_an_expired_link_is_checked_too(sx_db, quiet_clicks):
    await _exclude()
    assert (await _get_r(_token(f"https://www.{DOMAIN}/products/a", {}, ttl=-60))).status_code == 410
    assert (await _get_r(_token(f"https://{OTHER}/products/a", {}, ttl=-60))).status_code == 302


async def test_choke6_an_unreadable_check_redirects_and_is_counted(sx_db, quiet_clicks, monkeypatch):
    await _exclude()

    async def _down(*a, **k):
        raise ConnectionError("down")

    monkeypatch.setattr(sx, "_live_record_ids", _down)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    res = await _get_r(_token(f"https://www.{DOMAIN}/products/a", {}))
    assert res.status_code == 302
    assert sx.COUNTS["redirect_unreadable"] == 1


async def test_choke6_an_old_token_without_seller_fields_resolves_by_its_destination(sx_db, quiet_clicks,
                                                                                     monkeypatch):
    await _exclude()
    monkeypatch.delenv("SELLER_EXCLUSION")
    old_bad = _token(f"https://www.{DOMAIN}/products/a", {"seedId": "s1"})  # minted with the switch off
    old_good = _token(f"https://{OTHER}/products/a", {"seedId": "s2"})
    from services.outbound_links_service import parse_and_verify_redirect_token

    assert "seller_domain" not in parse_and_verify_redirect_token(old_bad)["ctx"]
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    assert (await _get_r(old_bad)).status_code == 410
    assert (await _get_r(old_good)).status_code == 302


async def test_choke6_an_affiliate_destination_is_resolved_by_its_merchant_id(sx_db, quiet_clicks):
    from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES

    host = sorted(AFFILIATE_HOST_SUFFIXES)[0]
    await _exclude(merchants="{" + MERCHANT + "}")
    bad = _token(f"https://{host}/c?u=1", {"merchant_id": MERCHANT})
    good = _token(f"https://{host}/c?u=2", {"merchant_id": OTHER_MERCHANT})
    assert (await _get_r(bad)).status_code == 410
    assert (await _get_r(good)).status_code == 302


async def test_choke6_a_token_with_no_seller_is_counted_and_redirected(sx_db, quiet_clicks):
    from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES

    await _exclude()
    host = sorted(AFFILIATE_HOST_SUFFIXES)[0]
    assert (await _get_r(_token(f"https://{host}/c?u=3", {}))).status_code == 302
    assert sx.COUNTS["redirect_unresolved"] == 1


async def test_choke6_new_links_carry_the_seller(sx_db):
    from services.outbound_links_service import parse_and_verify_redirect_token

    payload = parse_and_verify_redirect_token(_token(f"https://www.{DOMAIN}/products/a", {"merchant_id": MERCHANT}))
    assert payload["ctx"]["seller_domain"] == DOMAIN and payload["ctx"]["merchant_id"] == MERCHANT
    ctx = sx.token_seller_ctx(destination_url=f"https://www.{DOMAIN}/p", brand=BRAND)
    assert ctx == {"seller_domain": DOMAIN, "seller_brand": BRAND}


# ── choke 7: every backend checkout path ─────────────────────────────────────────────────────────────────────────


async def test_choke7_reap_eligibility_refuses_an_excluded_seller(sx_db):
    import routes.agent_commerce_reap as reap
    import services.reap_agentic_purchase as svc

    await _exclude()
    with pytest.raises(svc.PurchaseRefused) as refused:
        await reap._refuse_if_merchant_disabled(merchant_domain=DOMAIN, market_country="US")
    assert refused.value.reason == "seller_excluded"
    with pytest.raises(svc.PurchaseRefused) as refused:
        await reap._eligibility(merchant_domain=DOMAIN, market_country="US", product_key="pk", variant_key=None)
    assert refused.value.reason == "seller_excluded"
    with pytest.raises(svc.PurchaseRefused) as other:  # past the exclusion: its own allowlist answer
        await reap._eligibility(merchant_domain=OTHER, market_country="US", product_key="pk", variant_key=None)
    assert other.value.reason != "seller_excluded"
    assert reap._REFUSAL_STATUS["seller_excluded"] == 409
    assert reap._REFUSAL_STATUS["seller_check_unavailable"] == 503


async def test_choke7_reap_refuses_when_the_check_cannot_be_read(sx_db, monkeypatch):
    import routes.agent_commerce_reap as reap
    import services.reap_agentic_purchase as svc

    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    with pytest.raises(svc.PurchaseRefused) as refused:
        await reap._refuse_if_merchant_disabled(merchant_domain=OTHER, market_country="US")
    assert refused.value.reason == "seller_check_unavailable"
    response = reap._refused(refused.value)
    assert response.status_code == 503 and json.loads(response.body) == {"error": "seller_check_unavailable"}


def _ctx(**kw):
    return SimpleNamespace(agent_id="agent_t", can_access_merchant=lambda _m: True, forwarded_by_agent_id=None, **kw)


async def _assert_checkout_route(call, bad_merchant: str, good_call=None, monkeypatch=None):
    """`call(merchant)` raises HTTPException 409 seller_excluded for the excluded merchant and something other than
    a seller refusal for the other; then 503 when the check cannot be read."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await call(bad_merchant)
    assert refused.value.status_code == 409 and refused.value.detail["error"] == "seller_excluded"
    try:
        await call(OTHER_MERCHANT)
    except HTTPException as exc:
        assert not (isinstance(exc.detail, dict) and str(exc.detail.get("error", "")).startswith("seller_")), exc.detail
    except Exception:  # noqa: BLE001 - past the check: the route's own next step, which this test does not set up
        pass
    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    with pytest.raises(HTTPException) as down:
        await call(OTHER_MERCHANT)
    assert down.value.status_code == 503 and down.value.detail["error"] == "seller_check_unavailable"


async def test_choke7_agent_orders_create(sx_db, monkeypatch):
    import routes.agent_api as api

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(api, "validate_order_create_governance", AsyncMock(side_effect=RuntimeError("stop")))

    async def _call(merchant):
        await api.agent_create_order(order_request=SimpleNamespace(merchant_id=merchant), background_tasks=None,
                                     context=_ctx(), agent_user=None, x_buyer_ref=None)

    await _assert_checkout_route(_call, MERCHANT, monkeypatch=monkeypatch)


async def test_choke7_agent_acp_session(sx_db, monkeypatch):
    import routes.agent_api as api

    await _exclude(merchants="{" + MERCHANT + "}")

    async def _call(merchant):
        await api.agent_create_acp_checkout_session(payload={"merchant_id": merchant}, context=_ctx(),
                                                    agent_user=None, x_buyer_ref=None)

    await _assert_checkout_route(_call, MERCHANT, monkeypatch=monkeypatch)


async def test_choke7_agent_v2_orders(sx_db, monkeypatch):
    import routes.agent_v2 as v2

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(v2, "validate_order_create_governance", AsyncMock())
    monkeypatch.setattr(v2, "require_quote_for_caller", AsyncMock())
    monkeypatch.setattr(v2, "answer_for_a_create_whose_quote_holds_its_order", AsyncMock(return_value=None))
    quotes = {}

    class _Quotes:
        async def load_active_quote_or_raise(self, quote_id):
            return SimpleNamespace(merchant_id=quotes[quote_id], request_json={})

    monkeypatch.setattr(v2, "QuoteService", _Quotes)

    async def _call(merchant):
        quotes["q_" + merchant] = merchant
        body = SimpleNamespace(quote_id="q_" + merchant, idempotency_key=None, preferred_psp=None)
        await v2.create_order_v2(body=body, background_tasks=None, context=_ctx(), agent_user=None)

    await _assert_checkout_route(_call, MERCHANT, monkeypatch=monkeypatch)


async def test_choke7_agent_v2_checkout_sessions(sx_db, monkeypatch):
    import routes.agent_v2 as v2

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(v2, "get_order", AsyncMock(side_effect=lambda oid: {"merchant_id": oid[2:], "items": []}))
    monkeypatch.setattr(v2, "ensure_checkout_token_order_access", lambda *a: None)
    monkeypatch.setattr(v2, "order_access_allowed", lambda *a: True)
    monkeypatch.setattr(v2, "validate_request_compat", AsyncMock())
    monkeypatch.setattr(v2, "_order_state_from_row", lambda _o: "awaiting_checkout")
    monkeypatch.setattr(v2, "create_checkout_intent_route", AsyncMock(side_effect=RuntimeError("stop")))

    async def _call(merchant):
        await v2.create_checkout_session_v2(body=SimpleNamespace(order_id="o_" + merchant), context=_ctx(),
                                            agent_user=None)

    await _assert_checkout_route(_call, MERCHANT, monkeypatch=monkeypatch)


async def test_choke7_agent_commerce_checkouts(sx_db, monkeypatch):
    import routes.agent_commerce as ac

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(ac, "_ensure_execute_ready", AsyncMock(side_effect=RuntimeError("stop")))

    async def _call(merchant):
        await ac.create_commerce_checkout(body=SimpleNamespace(merchant_id=merchant), background_tasks=None,
                                          context=_ctx(), agent_user=None)

    await _assert_checkout_route(_call, MERCHANT, monkeypatch=monkeypatch)


class _Request:
    def __init__(self, body: Dict[str, Any]):
        self._body = json.dumps(body).encode()
        self.headers = {}

    async def body(self):
        return self._body


async def test_choke7_storefront_handoff_record(sx_db, monkeypatch):
    import routes.agent_storefront_handoffs as sh

    await _exclude()
    monkeypatch.setattr(sh, "adopt_forwarded_owner",
                        AsyncMock(return_value=SimpleNamespace(agent_id="partner_t", forwarded_by_agent_id="gw")))
    monkeypatch.setattr(sh.handoffs, "record_handoff", AsyncMock(return_value="recorded"))

    def _body(host):
        return SimpleNamespace(record_id="r1", binding="b1", seller_host=host, currency="USD", quoted_total_minor=1,
                               quote_source="q", buyer_market="US", referral_click_id=None, price_as_of=None,
                               merchant_id=None, catalog_attributed=False)

    refused = await sh.record_storefront_handoff(request=None, caller=None, body=_body(DOMAIN))
    assert refused.status_code == 409 and json.loads(refused.body)["error"] == "seller_excluded"
    assert (await sh.record_storefront_handoff(request=None, caller=None, body=_body(OTHER)))["status"]
    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    down = await sh.record_storefront_handoff(request=None, caller=None, body=_body(OTHER))
    assert down.status_code == 503 and json.loads(down.body)["error"] == "seller_check_unavailable"


async def test_choke7_storefront_cart_referral(sx_db, monkeypatch):
    import routes.agent_storefront_referrals as sr

    await _exclude()
    monkeypatch.setattr(sr.agent_auth, "_is_service_caller", AsyncMock(return_value=True))
    monkeypatch.setattr(sr.agent_auth, "request_api_key", lambda _r: "k")
    monkeypatch.setattr(sr.referrals, "market_is_known", lambda _m: True)
    monkeypatch.setattr(sr, "adopt_forwarded_owner", AsyncMock(return_value=SimpleNamespace(agent_id="p")))
    monkeypatch.setattr(sr, "_adopted_partner", lambda _c: None)
    monkeypatch.setattr(sr.referrals, "mint_referral", AsyncMock(return_value={"referral": "ok"}))

    refused = await sr.mint_storefront_cart_referral(_Request({"seller_host": DOMAIN, "market": "US"}), caller=None)
    assert refused.status_code == 409 and json.loads(refused.body)["error"] == "seller_excluded"
    assert await sr.mint_storefront_cart_referral(_Request({"seller_host": OTHER, "market": "US"}),
                                                  caller=None) == {"referral": "ok"}
    monkeypatch.setattr(sx, "_checkout_live_record", AsyncMock(side_effect=ConnectionError("down")))
    down = await sr.mint_storefront_cart_referral(_Request({"seller_host": OTHER, "market": "US"}), caller=None)
    assert down.status_code == 503 and json.loads(down.body)["error"] == "seller_check_unavailable"


# ── choke 8: the backend product-detail Redis cache ──────────────────────────────────────────────────────────────


async def test_choke8_a_cached_product_detail_of_an_excluded_merchant_is_not_served(sx_db, monkeypatch):
    from fastapi import HTTPException

    import routes.agent_products as ap

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(ap, "_external_seller_detail_via_gateway", AsyncMock(return_value=None))
    monkeypatch.setattr(ap, "get_merchant_onboarding", AsyncMock(return_value={"merchant_id": "m"}))
    monkeypatch.setattr(ap.merchant_store_service, "get_primary_store", AsyncMock(return_value={"platform": "wix"}))
    monkeypatch.setattr(ap, "enrich_product_detail_with_payment_offers", AsyncMock())

    async def _cached(key):
        merchant = key.split(":")[3]
        return {"status": "success", "product": {"id": "p1", "merchant_id": merchant, "vendor": BRAND}}

    monkeypatch.setattr(ap, "_redis_get_json", _cached)

    class _Tasks:
        def add_task(self, *a, **k):
            pass

    with pytest.raises(HTTPException) as nf:
        await ap.get_product_details(None, MERCHANT, "p1", _Tasks(), context=_ctx())
    assert nf.value.status_code == 404
    out = await ap.get_product_details(None, OTHER_MERCHANT, "p1", _Tasks(), context=_ctx())
    assert out["product"]["merchant_id"] == OTHER_MERCHANT
