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
import json
import os
import pathlib
import re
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
    """A products_cache row as the sync writes it: product_data is a StandardProduct's dump (upsert_product_cache)."""
    from models.standard_product import StandardProduct, StandardProductVariant

    product = StandardProduct(
        id=pid, product_id=pid, merchant_id=merchant_id, platform="shopify", title=f"Item {pid}", vendor=brand,
        price=10.0, currency="USD", inventory_quantity=3,
        variants=[StandardProductVariant(id=f"v_{pid}", title="Default", price=10.0, inventory_quantity=3)])
    return {"merchant_id": merchant_id, "platform": "shopify", "platform_product_id": pid,
            "product_data": product.model_dump(mode="json")}


def _stale(seconds: float) -> None:
    snap = sx._STATE.snapshot
    sx._STATE.snapshot = sx.ExclusionSnapshot(snap.records, snap.merchant_records, time.monotonic() - seconds)


async def _down(*_a, **_k):
    raise ConnectionError("database unreachable")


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


async def test_a_display_check_that_cannot_be_read_serves_even_with_a_snapshot(sx_db, monkeypatch):
    """Amendment 3 item 6: a display point serves and counts the miss; the old copy decides nothing there."""
    await _exclude(merchants="{" + MERCHANT + "}")
    await sx.current_snapshot()
    monkeypatch.setattr(sx, "_live_record_ids", _down)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    assert await sx.is_seller_excluded(DOMAIN, surface="t") is False
    assert sx.COUNTS["display_unreadable"] == 1
    _stale(sx.SNAPSHOT_MAX_AGE_SECONDS + 1)
    rows = [_cache_row(MERCHANT, "p1")]
    assert await sx.drop_excluded_cache_rows(rows, surface="t") == rows
    assert sx.COUNTS["display_unreadable"] == 2


async def test_a_slow_display_read_is_cut_at_the_timeout(sx_db, monkeypatch):
    await _exclude()
    await sx.current_snapshot()

    async def _slow(*_a, **_k):
        await asyncio.sleep(5)

    monkeypatch.setattr(sx, "_live_record_ids", _slow)
    started = time.perf_counter()
    assert await sx.is_seller_excluded(DOMAIN, surface="t") is False
    assert time.perf_counter() - started < 1.5 and sx.COUNTS["display_unreadable"] == 1


async def test_concurrent_cold_checks_share_one_refresh_and_all_wait_for_it(sx_db, monkeypatch):
    await _exclude(merchants="{" + MERCHANT + "}")
    real, loads = sx.load_snapshot, []

    async def _counted(db=None):
        loads.append(1)
        await asyncio.sleep(0.05)
        return await real(db)

    monkeypatch.setattr(sx, "load_snapshot", _counted)
    rows = [_cache_row(MERCHANT, "p1")]
    kept = await asyncio.gather(*(sx.drop_excluded_cache_rows(rows, surface="t") for _ in range(5)))
    assert kept == [[]] * 5 and len(loads) == 1


async def test_a_refresh_slower_than_the_wait_is_not_cancelled(sx_db, monkeypatch):
    await _exclude(merchants="{" + MERCHANT + "}")
    real = sx.load_snapshot

    async def _slow(db=None):
        await asyncio.sleep(0.6)
        return await real(db)

    monkeypatch.setattr(sx, "load_snapshot", _slow)
    rows = [_cache_row(MERCHANT, "p1")]
    assert await sx.drop_excluded_cache_rows(rows, surface="t") == rows  # served, counted
    assert sx.COUNTS["display_unreadable"] == 1
    await sx._STATE.refresh
    assert await sx.drop_excluded_cache_rows(rows, surface="t") == []


async def test_a_busy_process_refreshes_ahead_of_the_sixty_seconds(sx_db):
    await sx.current_snapshot()
    rid = await _exclude()
    _stale(sx.SNAPSHOT_REFRESH_AHEAD_SECONDS + 1)
    await sx.current_snapshot()  # still served from, with the refresh started behind it
    await sx._STATE.refresh
    assert [r["id"] for r in sx.cached_snapshot().records] == [rid]
    assert sx.SNAPSHOT_MAX_AGE_SECONDS == 60.0 and sx.SNAPSHOT_FALLBACK_SECONDS == 900.0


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
    with monkeypatch.context() as m:
        m.setattr(sx, "_checkout_live_record", _down)
        m.setattr(sx, "load_snapshot", _down)
        with pytest.raises(sx.SellerRefused) as refused:
            await sx.require_seller_not_excluded(domain=OTHER, surface="t")
    assert (refused.value.code, refused.value.status) == ("seller_check_unavailable", 503)
    assert refused.value.message == "We could not confirm that this seller is available. Try again in a moment."
    assert sx.COUNTS["checkout_unavailable"] == 1
    # Only that request: the next one reads, and goes on.
    assert (await sx.require_seller_not_excluded(domain=OTHER, surface="t")).source == "live"


async def test_a_brand_scoped_exclusion_at_checkout_reads_the_items_brand(sx_db):
    await _exclude(brand="brand alpha")
    await _store(MERCHANT, DOMAIN)
    brands = {"v": BRAND}

    async def _load():
        return [brands["v"]]

    for seller in ({"domain": DOMAIN}, {"merchant_id": MERCHANT}):
        brands["v"] = BRAND
        with pytest.raises(sx.SellerRefused):
            await sx.require_seller_not_excluded(**seller, brands=_load, surface="t")
        brands["v"] = OTHER_BRAND
        assert not (await sx.require_seller_not_excluded(**seller, brands=_load, surface="t")).excluded


async def test_a_brand_that_cannot_be_read_is_a_check_that_cannot_be_read(sx_db):
    """With the items' brand unread, a BRAND-SCOPED record covering the seller decides nothing from the snapshot (it
    may name another brand): 503, never 409. A wildcard-brand record still refuses, brand or no brand."""
    await _exclude(brand="brand alpha")
    assert not (await sx.require_seller_not_excluded(domain=OTHER, brands=_down, surface="t")).excluded  # never asked
    await sx.current_snapshot()
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=DOMAIN, brands=_down, surface="t")
    assert (refused.value.code, refused.value.status) == ("seller_check_unavailable", 503)
    assert sx.COUNTS["checkout_unavailable"] == 1 and sx.COUNTS["checkout_snapshot_fallback"] == 0
    await _exclude()  # and now a wildcard-brand record beside it
    sx.reset_state()
    await sx.current_snapshot()
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=DOMAIN, brands=_down, surface="t")
    assert refused.value.code == "seller_excluded" and sx.COUNTS["checkout_snapshot_fallback"] == 1
    sx.reset_state()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sx, "load_snapshot", _down)
        with pytest.raises(sx.SellerRefused) as refused:
            await sx.require_seller_not_excluded(domain=DOMAIN, brands=_down, surface="t")
    assert refused.value.code == "seller_check_unavailable"


async def test_a_covered_merchant_id_refuses_even_beside_a_domain(sx_db):
    await _exclude(merchants="{" + MERCHANT + "}")
    with pytest.raises(sx.SellerRefused):
        await sx.require_seller_not_excluded(domain=OTHER, merchant_id=MERCHANT, surface="t")
    assert not (await sx.require_seller_not_excluded(domain=OTHER, merchant_id=OTHER_MERCHANT, surface="t")).excluded


async def test_the_item_brand_loaders_read_the_real_tables(sx_db, monkeypatch):
    await p1.plant_catalog(monkeypatch, DOMAIN, BRAND, 1)
    key = await database.fetch_val("SELECT product_key FROM catalog_products WHERE merchant_id LIKE :a",
                                   {"a": f"%{RUN}%"})
    assert await sx.catalog_product_brand(key)() == [BRAND]
    row = _cache_row(MERCHANT, "p1", OTHER_BRAND)

    class _Cache:
        async def fetch_all(self, q, values):
            assert q == sx._CACHE_PRODUCT_SQL and values == {"mid": MERCHANT, "pid": "p1"}
            return [row]

    load = sx.connected_item_brands(MERCHANT, [SimpleNamespace(product_id="p1"), {"id": "p1"}], db=_Cache())
    assert await load() == [OTHER_BRAND]
    assert sx.connected_item_brands(MERCHANT, [{"variant_id": "v"}]) is None


async def test_a_slow_checkout_read_is_cut_at_the_timeout(sx_db, monkeypatch):
    await _exclude()

    async def _slow(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(sx, "_checkout_live_record", _slow)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    started = time.perf_counter()
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=OTHER, surface="t")
    assert time.perf_counter() - started < 1.5
    assert sx.LIVE_READ_TIMEOUT_SECONDS == 0.3
    assert refused.value.code == "seller_check_unavailable"


async def test_a_stale_snapshot_older_than_fifteen_minutes_is_not_used(sx_db, monkeypatch):
    await _exclude()
    await sx.current_snapshot()
    _stale(sx.SNAPSHOT_FALLBACK_SECONDS + 1)
    monkeypatch.setattr(sx, "load_snapshot", _down)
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


def test_choke1_only_the_serving_sites_carry_the_fragment(monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    found = {m: sum("excluded_by_admission_id" in s for _ln, s in _render_seed_sites(m)) for m in SEED_SITES}
    assert found == SEED_SITES
    for relpath in ("scripts/ops/relgraph_freshness_refresh.py", "services/external_referral_readiness.py",
                    "routes/accounts_orders_api.py", "scripts/ops/external_seed_freshness_census.py",
                    "scripts/ops/prod_test_targets_census.py"):
        assert "exclusion_clause" not in (REPO / relpath).read_text("utf-8"), relpath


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
        assert q.index("sx_merchants") < q.index("LIMIT") and values["sx_merchants"] == [MERCHANT]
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


async def test_choke3_the_hybrid_seam_drops_an_excluded_connected_merchant(sx_db, monkeypatch):
    from models.standard_product import StandardProduct
    from services import product_query_service as pqs

    await _exclude()
    await _store(MERCHANT, DOMAIN)

    async def _slice(merchant_id, *a):
        return [StandardProduct(**_cache_row(merchant_id, "p1")["product_data"])], "cache", None

    monkeypatch.setattr(pqs, "_get_products_hybrid", _slice)
    assert await pqs.get_products_hybrid(MERCHANT, 5, "agent_t") == ([], "cache", None)
    assert len((await pqs.get_products_hybrid(OTHER_MERCHANT, 5, "agent_t"))[0]) == 1


async def test_choke3_find_similar_serves_neither_an_excluded_anchor_nor_candidate(sx_db, monkeypatch):
    import routes.agent_shop_gateway as gw

    await _exclude(merchants="{" + MERCHANT + "}")
    cached = {"anchor": _cache_row(OTHER_MERCHANT, "anchor"), "bad": _cache_row(MERCHANT, "bad"),
              "good": _cache_row(OTHER_MERCHANT, "good"), "badanchor": _cache_row(MERCHANT, "badanchor")}
    real_all = database.fetch_all

    async def _one(q, values=None, *a, **k):
        row = cached.get((values or {}).get("pid"))
        return {"product_data": row["product_data"]} if row else None

    async def _all(q, values=None, *a, **k):
        if "FROM products_cache" in str(q):
            return [{"product_data": cached[p]["product_data"]} for p in (values or {}).values() if p in cached]
        return await real_all(q, values, *a, **k) if "seller_admissions" in str(q) or "merchant_" in str(q) else []

    monkeypatch.setattr(database, "fetch_one", _one)
    monkeypatch.setattr(database, "fetch_all", _all)

    async def _similar(_req):
        from services.similarity_service import SimilarCandidate

        return [SimilarCandidate(productId=p, score=0.9) for p in ("bad", "good")]

    monkeypatch.setattr(gw.similarity_service, "findSimilar", _similar)
    monkeypatch.setattr(gw, "get_products_hybrid", AsyncMock(return_value=([], "cache", None)))

    async def _ask(pid):
        payload = gw.FindSimilarProductsPayload(product_id=pid, merchant_id=OTHER_MERCHANT, limit=5)
        return await gw._handle_find_similar_products(payload, None)

    blob = json.dumps(await _ask("anchor"), default=str)
    assert "Item good" in blob and "Item bad" not in blob
    assert "Item" not in json.dumps((await _ask("badanchor")).get("items", []), default=str)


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


async def test_choke4_mint_external_seed_links_mints_none_for_an_excluded_seller(sx_db, monkeypatch):
    import routes.agent_shop_gateway as gw

    await _exclude()
    monkeypatch.setattr(gw, "get_allowed_domains_for_market", AsyncMock(return_value=[DOMAIN, OTHER]))
    bad, good = _seed_rows(DOMAIN, BRAND)[0], _seed_rows(OTHER, BRAND)[0]
    body = gw.ExternalSeedLinksRequest(market="US", candidates=[
        gw.ExternalSeedLinkCandidate(external_seed_id=r["id"], destination_url=r["destination_url"],
                                     canonical_url=r["canonical_url"], domain=r["domain"],
                                     seed_data=json.loads(r["seed_data"]))
        for r in (bad, good)])
    out = await gw.mint_external_seed_links(body)
    assert out["excluded"] == [bad["id"]]
    assert bad["id"] not in {link["external_seed_id"] for link in out["links"]}
    assert good["id"] in {link["external_seed_id"] for link in out["links"]}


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


async def test_choke4_the_rule_based_resolver_resolves_no_link_to_an_excluded_seller(sx_db, monkeypatch):
    from services import outbound_links_service as ols

    await _exclude()
    dest = {"url": ""}

    async def _rule(**_k):
        return {"id": 1, "destination_url": dest["url"]}

    monkeypatch.setattr(ols, "_select_best_rule", _rule)
    monkeypatch.setattr(ols, "_is_domain_allowed", AsyncMock(return_value=True))
    ask = {"market": "US", "tool": "t", "candidates": {"brand": BRAND}, "context": {}}
    dest["url"] = f"https://{DOMAIN}/p"
    with pytest.raises(ValueError, match="SELLER_EXCLUDED"):
        await ols.resolve_outbound_link(request_base_url="https://api.example.test", input=ask)
    dest["url"] = f"https://{OTHER}/p"
    assert (await ols.resolve_outbound_link(request_base_url="https://api.example.test", input=ask)).redirect_url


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


async def test_choke5_the_nightly_diff_is_capped_on_and_one_submission_off(sx_db, monkeypatch):
    from services import indexnow

    sent = []

    async def _submit(batch):
        sent.append(list(batch))
        return True

    monkeypatch.setattr(indexnow, "submit_urls", _submit)
    monkeypatch.setattr(indexnow, "EXCLUSION_REMOVAL_PAUSE_SECONDS", 0)
    monkeypatch.setattr(indexnow.submit_urls_batched, "__kwdefaults__",
                        {**indexnow.submit_urls_batched.__kwdefaults__, "pause_seconds": 0})
    removed = [f"https://h/products/sig_{i:05d}" for i in range(2_100)]
    out = await indexnow.submit_transitions(removed, ["https://h/products/sig_new"])
    assert sum(map(len, sent)) == 2_000 and out["deferred"] == 101
    sent.clear()
    monkeypatch.delenv("SELLER_EXCLUSION")
    await indexnow.submit_transitions(removed, ["https://h/products/sig_new"])
    assert [len(b) for b in sent] == [2_101]


async def test_choke5_per_key_pings_queue_and_drain_at_a_rate(sx_db, monkeypatch):
    from services import indexnow

    sent, pauses, real_sleep = [], [], asyncio.sleep

    async def _submit(batch):
        sent.append(list(batch))
        return True

    async def _sleep(s):
        pauses.append(s)
        await real_sleep(0)

    monkeypatch.setattr(indexnow, "submit_urls", _submit)
    monkeypatch.setattr(indexnow.settings, "indexnow_enabled", True)
    monkeypatch.setattr(indexnow, "asyncio", SimpleNamespace(
        sleep=_sleep, get_running_loop=asyncio.get_running_loop))
    monkeypatch.setattr(indexnow, "_pending_urls", {})
    monkeypatch.setattr(indexnow, "PENDING_MAX", 230)
    for i in range(250):
        indexnow.schedule_submit_url(f"https://h/products/sig_{i:04d}")
    await indexnow._drain_task
    assert [len(b) for b in sent] == [100, 100, 30]  # 20 over PENDING_MAX were dropped, and counted
    assert pauses == [indexnow.PENDING_PAUSE_SECONDS] * 2 and indexnow._pending_dropped == 20


class _Advertised:
    async def fetch_all(self, q, *a, **k):
        assert "excluded_by_admission_id IS NOT NULL" in str(q.compile())
        return [{"pivota_signature_id": "sig_a", "marked": True},
                {"pivota_signature_id": "sig_b", "marked": True}, {"pivota_signature_id": "sig_b", "marked": False},
                {"pivota_signature_id": "sig_c", "marked": False}]


async def test_choke5_the_flip_dry_run_counts_urls_whose_every_row_is_marked():
    from services.seller_admission import public_surfaces

    out = await public_surfaces.count_flip_removals(db=_Advertised(), widen=False)
    assert out["canonical_urls_removed"] == 1 and out["runs_needed"] == 1
    assert out["sample"][0].endswith("/products/sig_a")
    sent = []

    async def _submit(batch):
        sent.extend(batch)
        return True

    res = await public_surfaces.submit_flip_removals(sigs=["sig_c", "sig_a", "sig_b"], after_sig="sig_a", max_urls=1,
                                                     submit=_submit, sleep=AsyncMock())
    assert [u.rsplit("/", 1)[1] for u in sent] == ["sig_b"]
    assert res["next_after"] == "sig_b" and res["deferred"] == 1


async def test_choke5_the_command_is_a_dry_run_and_submit_needs_its_list(monkeypatch, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location("sx_cli", REPO / "scripts/ops/seller_exclusion_public_surfaces.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    from services.seller_admission import public_surfaces

    monkeypatch.setattr(public_surfaces, "removed_signatures", AsyncMock(return_value=["sig_a"]))
    submit = AsyncMock()
    monkeypatch.setattr(public_surfaces, "submit_flip_removals", submit)
    connected = database.is_connected
    if connected:
        await database.disconnect()
    try:
        assert await cli.main(["--list"]) == 0
    finally:
        if connected:
            await database.connect()
    out = capsys.readouterr().out
    assert '"canonical_urls_removed": 1' in out and "SIG sig_a" in out
    assert await cli.main(["--submit"]) == 2 and not submit.called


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
    from services import outbound_links_service as ols

    with monkeypatch.context() as m:
        m.setattr(ols, "_with_seller_ctx", lambda payload: payload)  # minted before P4
        old_bad = _token(f"https://www.{DOMAIN}/products/a", {"seedId": "s1"})
        old_good = _token(f"https://{OTHER}/products/a", {"seedId": "s2"})
    assert "seller_domain" not in ols.parse_and_verify_redirect_token(old_bad)["ctx"]
    assert (await _get_r(old_bad)).status_code == 410
    assert (await _get_r(old_good)).status_code == 302


async def test_choke6_a_brand_scoped_exclusion_stops_only_links_that_name_the_brand(sx_db, quiet_clicks):
    await _exclude(brand="brand alpha")
    url = f"https://{DOMAIN}/products/a"
    assert (await _get_r(_token(url, {"seller_brand": BRAND}))).status_code == 410
    assert (await _get_r(_token(url, {"brand": "brand alpha"}))).status_code == 410  # the rule resolver's key
    assert (await _get_r(_token(url, {"seller_brand": OTHER_BRAND}))).status_code == 302
    assert (await _get_r(_token(url, {}))).status_code == 302


async def test_choke6_a_synthetic_link_is_checked_too(sx_db, quiet_clicks, monkeypatch):
    import routes.outbound_links as ol

    await _exclude()
    monkeypatch.setattr(ol, "token_is_synthetic", lambda _p: True)
    assert (await _get_r(_token(f"https://{DOMAIN}/p", {}))).status_code == 410
    assert (await _get_r(_token(f"https://{OTHER}/p", {}))).status_code == 302


async def test_choke6_a_connected_merchants_link_is_found_by_its_store_domain(sx_db, quiet_clicks):
    await _exclude()
    await _store(MERCHANT, f"shop.{DOMAIN}")
    for key in ("merchant_id", "merchantId"):
        assert (await _get_r(_token(f"https://{OTHER}/p", {key: MERCHANT}))).status_code == 410
        assert (await _get_r(_token(f"https://{OTHER}/p", {key: OTHER_MERCHANT}))).status_code == 302


async def test_choke6_a_seed_ref_covered_by_a_record_is_refused(sx_db, quiet_clicks):
    await _exclude(merchants="{" + MERCHANT + "}")
    assert (await _get_r(_token(f"https://{OTHER}/p", {"seller_ref": MERCHANT}))).status_code == 410
    assert (await _get_r(_token(f"https://{OTHER}/p", {"seller_ref": OTHER_MERCHANT}))).status_code == 302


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


@pytest.mark.parametrize("switch", ["SELLER_EXCLUSION", "SELLER_LINK_FIELDS", None])
async def test_choke6_new_links_carry_the_seller(sx_db, monkeypatch, switch):
    import routes.agent_shop_gateway as gw
    from services.outbound_links_service import parse_and_verify_redirect_token
    from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES

    for name in ("SELLER_EXCLUSION", "SELLER_LINK_FIELDS"):
        monkeypatch.delenv(name, raising=False)
    if switch is None:
        ctx = {"merchant_id": MERCHANT}
        assert parse_and_verify_redirect_token(_token(f"https://www.{DOMAIN}/p", ctx))["ctx"] == ctx
        return
    monkeypatch.setenv(switch, "on")
    payload = parse_and_verify_redirect_token(_token(f"https://www.{DOMAIN}/products/a", {"merchant_id": MERCHANT}))
    assert payload["ctx"] == {"merchant_id": MERCHANT, "seller_domain": DOMAIN}
    host = sorted(AFFILIATE_HOST_SUFFIXES)[0]
    assert "seller_domain" not in parse_and_verify_redirect_token(_token(f"https://{host}/c", {"x": 1}))["ctx"]
    # The gateway-path signer, for a seed whose destination is an affiliate link.
    row = dict(_seed_rows(DOMAIN, BRAND)[0], destination_url=f"https://{host}/c?u=1")
    link = await gw._make_external_redirect_url(
        market="US", market_observed=False, tool="t", destination_url=row["destination_url"], utm_template=None,
        ctx={}, allowed_domains=[host], merchant_id=MERCHANT, cart_variant_id=None,
        seller_ctx=sx.seed_token_ctx(row))
    ctx = parse_and_verify_redirect_token(link.split("token=", 1)[1])["ctx"]
    assert (ctx["seller_domain"], ctx["seller_brand"], ctx["merchant_id"]) == (DOMAIN, BRAND, MERCHANT)


# ── choke 7: every backend checkout path ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("gate", ["_refuse_if_merchant_disabled", "_eligibility"])
async def test_choke7_the_merchant_gates_never_read_the_seller(sx_db, monkeypatch, gate):
    """The merchant directory calls `_refuse_if_merchant_disabled` once per (domain, market): no live read, no
    checkout counter and no seller refusal happen there. The lanes check the seller themselves, after their
    no-oracle gates (the next test)."""
    import routes.agent_commerce_reap as reap
    import services.reap_agentic_purchase as svc

    await _exclude()
    asked = AsyncMock(side_effect=AssertionError("a merchant gate read the seller"))
    monkeypatch.setattr(sx, "checkout_verdict", asked)
    if gate == "_eligibility":
        with pytest.raises(svc.PurchaseRefused) as refused:
            await reap._eligibility(merchant_domain=DOMAIN, market_country="US", product_key="pk", variant_key=None)
        assert refused.value.reason == "merchant_not_eligible"
    else:
        await reap._refuse_if_merchant_disabled(merchant_domain=DOMAIN, market_country="US")  # no operator row
    asked.assert_not_called()
    assert not [k for k in sx.COUNTS if k.startswith("checkout_")]


async def test_choke7_the_reap_seller_check_answers_409_and_503(sx_db, monkeypatch):
    import routes.agent_commerce_reap as reap
    import services.reap_agentic_purchase as svc

    await _exclude()
    with pytest.raises(svc.PurchaseRefused) as refused:
        await reap._refuse_if_seller_excluded(merchant_domain=DOMAIN, market_country="US")
    body = reap._refused(refused.value)
    assert body.status_code == 409 and json.loads(body.body) == {"error": "seller_excluded"}
    await reap._refuse_if_seller_excluded(merchant_domain=OTHER, market_country="US")
    monkeypatch.setattr(sx, "_checkout_live_record", _down)
    sx.reset_state()
    monkeypatch.setattr(sx, "load_snapshot", _down)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await reap._refuse_if_seller_excluded(merchant_domain=OTHER, market_country="US")
    body = reap._refused(refused.value)
    assert body.status_code == 503 and json.loads(body.body) == {"error": "seller_check_unavailable"}


def _called_names(node) -> set:
    import ast

    out = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            f = sub.func
            out.add(f.id if isinstance(f, ast.Name) else getattr(f, "attr", None))
    return out


_LANES = {
    "routes/agent_commerce_reap.py": ("start_reap_purchase", "prepare_reap_purchase_selection",
                                      "_validate_resume_selection"),
    "routes/agent_commerce_purchases.py": ("_open_a2a_purchase",),
}
_NO_ORACLE_GATES = {"is_cart_link_eligible", "_eligibility"}
_PARTNER_GATE = "_refuse_unless_partner_agent_may_run"
_CATALOG_READS = {"_load_cart_link_item", "_load_catalog_row"}


def test_choke7_every_purchase_lane_checks_the_seller_after_its_no_oracle_gates():
    """create (both lanes), prepare, resume (both lanes) and the A2A purchase: in each block that checks the seller
    (with `product_key=`), an earlier statement passed the lane's no-oracle merchant gate (the Tier B verdict, or the
    variant allowlist), no partner-agent gate comes later in that block, and the catalog read that prices the item
    comes later. So an agent that may not run at a merchant never learns the seller's exclusion status."""
    import ast

    found = {}
    for relpath, names in _LANES.items():
        tree = ast.parse((REPO / relpath).read_text("utf-8"))
        funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name in names:
            count = 0
            for block in ast.walk(funcs[name]):
                for field in ("body", "orelse", "finalbody"):
                    stmts = getattr(block, field, None)
                    if not isinstance(stmts, list):
                        continue
                    for i, stmt in enumerate(stmts):
                        if not isinstance(stmt, (ast.Expr, ast.Assign)) or "_refuse_if_seller_excluded" not in \
                                _called_names(stmt):
                            continue
                        count += 1
                        before = set().union(*(_called_names(s) for s in stmts[:i])) if i else set()
                        after = set().union(*(_called_names(s) for s in stmts[i + 1:])) if stmts[i + 1:] else set()
                        assert before & _NO_ORACLE_GATES, (relpath, name, stmt.lineno)
                        assert _PARTNER_GATE not in after, (relpath, name, stmt.lineno)
                        assert not before & _CATALOG_READS, (relpath, name, stmt.lineno)
            found[name] = count
    assert found == {"start_reap_purchase": 2, "prepare_reap_purchase_selection": 1,
                     "_validate_resume_selection": 2, "_open_a2a_purchase": 1}
    for name in ("_refuse_if_merchant_disabled", "_eligibility"):
        tree = ast.parse((REPO / "routes/agent_commerce_reap.py").read_text("utf-8"))
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
        assert "_refuse_if_seller_excluded" not in _called_names(fn), name


async def test_choke7_a_brand_scoped_exclusion_refuses_only_that_brands_product(sx_db, monkeypatch):
    import routes.agent_commerce_reap as reap
    import services.reap_agentic_purchase as svc

    await _exclude(brand="brand alpha")
    await p1.plant_catalog(monkeypatch, DOMAIN, BRAND, 1)
    key = await database.fetch_val("SELECT product_key FROM catalog_products WHERE merchant_id LIKE :a",
                                   {"a": f"%{RUN}%"})
    await reap._refuse_if_seller_excluded(merchant_domain=DOMAIN, market_country="US")  # no product yet
    with pytest.raises(svc.PurchaseRefused):
        await reap._refuse_if_seller_excluded(merchant_domain=DOMAIN, market_country="US", product_key=key)
    await database.execute("UPDATE catalog_products SET brand = :b WHERE product_key = :k",
                           {"b": OTHER_BRAND, "k": key})
    await reap._refuse_if_seller_excluded(merchant_domain=DOMAIN, market_country="US", product_key=key)


def _ctx(**kw):
    return SimpleNamespace(agent_id="agent_t", can_access_merchant=lambda _m: True, forwarded_by_agent_id=None, **kw)


class _PastTheCheck(Exception):
    """What a route's own next step raises, so that getting there is seen."""


async def _assert_checkout_route(call, monkeypatch):
    """The excluded merchant: 409 seller_excluded. The other: on to the route's next step. Unreadable and no
    snapshot: 503 seller_check_unavailable."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await call(MERCHANT)
    assert refused.value.status_code == 409
    assert refused.value.detail == {"error": "seller_excluded", "message": sx.REFUSAL_MESSAGES["seller_excluded"]}
    with pytest.raises(_PastTheCheck):
        await call(OTHER_MERCHANT)
    monkeypatch.setattr(sx, "_checkout_live_record", _down)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    sx.reset_state()
    with pytest.raises(HTTPException) as down:
        await call(OTHER_MERCHANT)
    assert down.value.status_code == 503
    assert down.value.detail == {"error": "seller_check_unavailable",
                                 "message": sx.REFUSAL_MESSAGES["seller_check_unavailable"]}


async def test_choke7_agent_acp_session(sx_db, monkeypatch):
    import routes.agent_api as api

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(api, "get_merchant_active_stores", AsyncMock(side_effect=_PastTheCheck))

    async def _call(merchant):
        await api.agent_create_acp_checkout_session(
            payload={"merchant_id": merchant, "items": [{"id": "p1"}]}, context=_ctx(), agent_user=None,
            x_buyer_ref=None)

    await _assert_checkout_route(_call, monkeypatch)


@pytest.mark.parametrize("route", ["create_external_platform_checkout", "create_acp_checkout", "create_checkout_intent"])
async def test_choke7_the_checkout_intent_routes(sx_db, monkeypatch, route):
    import routes.agent_checkout_intents as ci
    import services.merchant_store_service as mss

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(mss, "get_primary_store", AsyncMock(side_effect=_PastTheCheck))
    monkeypatch.setattr(ci, "resolve_acp_lane_decision", AsyncMock(side_effect=_PastTheCheck))

    class _Req(SimpleNamespace):
        @property
        def buyer_ref(self):
            raise _PastTheCheck()

    async def _call(merchant):
        req = _Req(items=[ci.CheckoutIntentItem(merchant_id=merchant, product_id="p1", quantity=1)], store_id=None,
                   platform=None)
        kw = {"agent_user": None} if route == "create_checkout_intent" else {}
        await getattr(ci, route)(req=req, context=_ctx(), **kw)

    await _assert_checkout_route(_call, monkeypatch)


async def test_choke7_agent_v2_checkout_sessions(sx_db, monkeypatch):
    import routes.agent_v2 as v2

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(v2, "get_order", AsyncMock(side_effect=lambda oid: {"merchant_id": oid[2:], "items": []}))
    monkeypatch.setattr(v2, "ensure_checkout_token_order_access", lambda *a: None)
    monkeypatch.setattr(v2, "order_access_allowed", lambda *a: True)
    monkeypatch.setattr(v2, "validate_request_compat", AsyncMock())
    monkeypatch.setattr(v2, "_order_state_from_row", lambda _o: "awaiting_checkout")
    monkeypatch.setattr(v2, "create_checkout_intent_route", AsyncMock(side_effect=_PastTheCheck))

    async def _call(merchant):
        await v2.create_checkout_session_v2(body=_Body(order_id="o_" + merchant), context=_ctx(),
                                            agent_user=None)

    await _assert_checkout_route(_call, monkeypatch)


async def test_choke7_agent_commerce_checkouts(sx_db, monkeypatch):
    import routes.agent_commerce as ac

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(ac, "_ensure_execute_ready", AsyncMock(side_effect=_PastTheCheck))

    async def _call(merchant):
        await ac.create_commerce_checkout(body=SimpleNamespace(merchant_id=merchant, items=[]), background_tasks=None,
                                          context=_ctx(), agent_user=None)

    await _assert_checkout_route(_call, monkeypatch)


class _Body(SimpleNamespace):
    def __getattr__(self, _name):
        raise _PastTheCheck()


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
                               merchant_id=None, catalog_attributed=False, payment_handlers=None,
                               payment_handlers_source=None)

    refused = await sh.record_storefront_handoff(request=None, caller=None, body=_body(DOMAIN))
    assert refused.status_code == 409 and json.loads(refused.body)["error"] == "seller_excluded"
    assert (await sh.record_storefront_handoff(request=None, caller=None, body=_body(OTHER)))["status"]
    monkeypatch.setattr(sx, "_checkout_live_record", _down)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    sx.reset_state()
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
    monkeypatch.setattr(sx, "_checkout_live_record", _down)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    sx.reset_state()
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


async def test_recommendations_serve_no_excluded_connected_product(sx_db, monkeypatch):
    from fastapi import HTTPException

    import routes.agent_products as ap

    await _exclude(brand="brand alpha")
    await _store(MERCHANT, DOMAIN)
    target = {"brand": OTHER_BRAND}

    async def _row(merchant_id, platform, platform_product_id, include_expired):
        return _cache_row(merchant_id, platform_product_id, target["brand"])

    monkeypatch.setattr(ap, "get_product_cache_row", _row)
    monkeypatch.setattr(ap, "_fetch_group_candidates", AsyncMock(
        return_value=[_cache_row(MERCHANT, "bad", BRAND), _cache_row(MERCHANT, "good", OTHER_BRAND)]))
    monkeypatch.setattr(ap, "_fetch_secondary_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(ap, "get_merchant_onboarding", AsyncMock(return_value={"merchant_id": MERCHANT}))
    kept = []
    real = ap._extract_product_card

    def _card(**kw):
        kept.append(kw["platform_product_id"])
        return real(**kw)

    monkeypatch.setattr(ap, "_extract_product_card", _card)

    async def _ask():
        import inspect

        params = inspect.signature(ap.get_product_recommendations).parameters
        kw = {n: (p.default.default if hasattr(p.default, "default") else p.default) for n, p in params.items()
              if p.default is not inspect.Parameter.empty}
        kw.update({"merchant_id": MERCHANT, "platform": "shopify", "platform_product_id": "t", "limit": 4,
                   "context": _ctx()})
        kw.update({n: SimpleNamespace(add_task=lambda *a, **k: None) for n in params if n == "background_tasks"})
        return await ap.get_product_recommendations(**{k: v for k, v in kw.items() if k in params})

    try:
        await _ask()
    except HTTPException as exc:
        assert exc.status_code == 500, exc.detail  # the scoring after the candidates is not this test's
    assert "good" in kept and "bad" not in kept
    target["brand"] = BRAND
    with pytest.raises(HTTPException) as nf:
        await _ask()
    assert nf.value.status_code == 404


# ── the 2026-12-09 review: lanes the first pass missed ───────────────────────────────────────────────────


def _route_defaults(fn, **given):
    """A FastAPI route called directly: every Query(...)/Header(...) default as its plain value, then `given`."""
    import inspect

    params = inspect.signature(fn).parameters
    kw = {n: (p.default.default if hasattr(p.default, "default") else p.default) for n, p in params.items()
          if p.default is not inspect.Parameter.empty}
    kw.update(given)
    return {k: v for k, v in kw.items() if k in params}


def _request():
    from starlette.requests import Request

    return Request({"type": "http", "method": "GET", "path": "/agent/v1/products/search", "headers": [],
                    "query_string": b""})


class _Tasks:
    def __init__(self):
        self.added = []

    def add_task(self, *a, **k):
        self.added.append(a)


async def test_the_sdk_search_legacy_fallback_serves_no_excluded_connected_merchant(sx_db, monkeypatch):
    """routes/agent_sdk_fixed.search_products (the route production serves) answers a merchant-scoped search with
    its own products_cache read when the filtered search fails or comes back empty, which is what it returns for
    an excluded merchant: that read drops the merchant too, inside the statement (before its LIMIT) and after."""
    import routes.agent_api as api
    import routes.agent_sdk_fixed as sdk

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(api, "agent_search_products", AsyncMock(side_effect=RuntimeError("delegate down")))
    real_one, real_all = database.fetch_one, database.fetch_all
    seen = []

    async def _one(q, values=None, *a, **k):
        if "FROM merchant_onboarding WHERE merchant_id = :mid" in str(q):
            return {"merchant_id": values["mid"]}
        return await real_one(q, values, *a, **k)

    async def _all(q, values=None, *a, **k):
        if "FROM products_cache p" in str(q):
            seen.append((str(q), dict(values)))
            return [{**_cache_row(values["merchant_id"], "p1"), "id": 1, "cached_at": None, "merchant_name": "S"}]
        return await real_all(q, values, *a, **k)

    monkeypatch.setattr(database, "fetch_one", _one)
    monkeypatch.setattr(database, "fetch_all", _all)

    async def _search(merchant):
        return await sdk.search_products(**_route_defaults(
            sdk.search_products, req=_request(), background_tasks=_Tasks(), merchant_id=merchant, query="item",
            context=_ctx()))

    out = await _search(MERCHANT)
    assert out["products"] == [] and out["metadata"]["reason_code"] == "no_candidates"
    sql, values = seen[-1]
    assert sql.index("sx_merchants") < sql.index("LIMIT") and values["sx_merchants"] == [MERCHANT]
    out = await _search(OTHER_MERCHANT)
    assert [p["merchant_id"] for p in out["products"]] == [OTHER_MERCHANT]


@pytest.mark.parametrize("source", ["fresh_cache", "upstream", "stale_cache"])
async def test_the_connected_product_detail_route_is_not_found_for_an_excluded_merchant(sx_db, monkeypatch, source):
    """routes/agent_api.agent_get_product: whichever source found the product (fresh cache, the upstream read, the
    stale cache), an excluded merchant's product answers 404; another merchant's goes on (its log task added)."""
    from fastapi import HTTPException

    import routes.agent_api as api

    await _exclude(merchants="{" + MERCHANT + "}")

    def _product(merchant):
        return {"id": "p1", "product_id": "p1", "merchant_id": merchant, "vendor": BRAND, "title": "Item"}

    async def _cached(*, merchant_id, product_ref, include_expired, stale_cutoff=None):
        want = {"fresh_cache": False, "stale_cache": True}.get(source)
        return _product(merchant_id) if include_expired is want else None

    async def _upstream(*, merchant_id, product_ref, context):
        return {"product": _product(merchant_id) if source == "upstream" else None, "query_source": "t"}

    monkeypatch.setattr(api, "_load_cached_product_for_agent_detail", _cached)
    monkeypatch.setattr(api, "_load_upstream_product_for_agent_detail", _upstream)
    monkeypatch.setattr(api, "AGENT_PRODUCT_DETAIL_STALE_FALLBACK_ENABLED", True)
    monkeypatch.setattr(api, "AGENT_PRODUCT_DETAIL_STALE_MAX_AGE_HOURS", 24)

    async def _get(merchant):
        tasks = _Tasks()
        try:
            await api.agent_get_product(merchant, "p1", None, tasks, context=_ctx())
        except HTTPException as exc:
            return exc.status_code, tasks.added
        return 200, tasks.added

    status, added = await _get(MERCHANT)
    assert (status, added) == (404, [])
    status, added = await _get(OTHER_MERCHANT)
    assert status != 404 and added, "the other merchant's product went on past the check"


async def test_products_resolve_offers_no_candidate_of_an_excluded_connected_merchant(sx_db, monkeypatch):
    """routes/agent_api.agent_resolve_products: the products_cache candidates of an excluded merchant are skipped
    (the same aliases resolve to the other merchant's product only), and its product-group member is not the
    canonical pointer even where it is the group's primary."""
    import routes.agent_api as api

    await _exclude(merchants="{" + MERCHANT + "}")
    real_all = database.fetch_all

    catalog = []

    async def _all(q, values=None, *a, **k):
        text = str(q)
        if "FROM products_cache" in text:
            pid = ((values or {}).get("pid_aliases") or (values or {}).get("sku_aliases") or ["p1"])[0]
            return [_cache_row(MERCHANT, pid)] + ([_cache_row(OTHER_MERCHANT, pid)] if pid == "p1" else [])
        if "FROM product_group_members" in text:
            # The group's primary member is the excluded merchant's: never the canonical pointer.
            return [{"product_group_id": "g1", "merchant_id": m, "platform": "shopify", "platform_product_id": "p1",
                     "is_primary": m == MERCHANT} for m in (MERCHANT, OTHER_MERCHANT)]
        if "catalog_" in text:
            catalog.append(text)
            return []
        return await real_all(q, values, *a, **k)

    monkeypatch.setattr(database, "fetch_all", _all)
    out = await api.agent_resolve_products(**_route_defaults(
        api.agent_resolve_products, req=None, product_id="p1", context=_ctx()))
    merchants = {c.get("merchant_id") for c in out["candidates"]}
    assert merchants == {OTHER_MERCHANT}, out["candidates"]
    assert out["canonical_product"]["merchant_id"] == OTHER_MERCHANT, out["canonical_product"]
    assert out["canonical_product"]["product_group_id"] == "g1"
    # An alias only the excluded merchant's cache rows hold leaves no candidate, so the catalog identity read runs
    # (then the search, which is filtered on its own): it drops a marked catalog product before its LIMIT.
    monkeypatch.setattr(api, "agent_search_products", AsyncMock(return_value={"products": []}))
    catalog.clear()
    out = await api.agent_resolve_products(**_route_defaults(
        api.agent_resolve_products, req=None, product_id="p2", sku_id="p2", context=_ctx()))
    assert out["candidates"] == []
    identity = [t for t in catalog if "ORDER BY cp.product_key" in t]
    assert len(identity) == 2 and "FROM catalog_skus cs" in identity[0], catalog
    for sql in identity:
        assert sql.index("cp.excluded_by_admission_id IS NULL") < sql.index("LIMIT"), sql


async def test_the_citable_lane_statement_carries_the_mark(monkeypatch):
    from services import pivot_query_service as pq

    seen = []

    async def _all(q, values=None, *a, **k):
        seen.append(str(q))
        return []

    monkeypatch.setattr(pq.database, "fetch_all", _all)
    for switch in ("off", "on"):
        monkeypatch.setenv("SELLER_EXCLUSION", switch)
        await pq._fetch_citable_canonical_rows(query="serum", merchant_id=None, limit=5)
    off, on = seen
    assert "excluded_by_admission_id" not in off
    assert on.replace(sx.product_exclusion_clause("p"), "", 1) == off
    assert on.index("p.excluded_by_admission_id IS NULL") < on.index("ORDER BY rank_score")


async def test_the_seed_by_id_description_read_drops_a_marked_seed(monkeypatch):
    """services/agent_pdp_view_assembler.fetch_external_seed_by_id (the writer hook's description fallback): a
    marked seed is not read, so its text cannot become a product page's description."""
    from services import agent_pdp_view_assembler as asm
    from tests.seller_exclusion_sql_render import _CaptureDb

    cap = _CaptureDb()
    for switch in ("off", "on"):
        monkeypatch.setenv("SELLER_EXCLUSION", switch)
        assert await asm.fetch_external_seed_by_id(7, db=cap) is None
    off, on = cap.sql
    assert on == off.replace("WHERE id = :seed_id", "WHERE id = :seed_id AND seed.excluded_by_admission_id IS NULL")
    assert on != off


async def test_the_reap_worker_asks_again_before_it_quotes(sx_db, monkeypatch):
    """services/reap_agentic_purchase._step_quoting: an exclusion made after the purchase opened stops it before
    the quote and the checkout create (REFUSED seller_excluded); a check that cannot be read releases the row
    (fail closed, asked again next poll); another seller, or the switch off, goes on to the enrollment read."""
    import services.reap_agentic_purchase as svc

    await _exclude()
    moved, released = [], []

    async def _move(row, worker_id, from_states, to_state, **fields):
        moved.append((to_state, fields))
        return "moved"

    async def _release(row, worker_id, **kw):
        released.append(kw)
        return "released"

    async def _ours(row, worker_id):
        return row

    monkeypatch.setattr(svc, "_still_ours", _ours)
    monkeypatch.setattr(svc, "_has_price_picture", lambda _r: False)
    monkeypatch.setattr(svc, "_move", _move)
    monkeypatch.setattr(svc, "_release", _release)
    monkeypatch.setattr(svc.ledger, "get_active_enrollment", AsyncMock(side_effect=_PastTheCheck))

    def _row(domain):
        return {"id": "r1", "state": "quoting", "merchant_domain": domain, "market_country": "US",
                "product_key": None, "buyer_ref": "b1", "attempts": 0}

    assert await svc._step_quoting(_row(DOMAIN), "w1") == "moved"
    assert moved == [("refused", {"refusal_reason": "seller_excluded", "last_error_code": "seller_excluded"})]
    with pytest.raises(_PastTheCheck):
        await svc._step_quoting(_row(OTHER), "w1")
    monkeypatch.setenv("SELLER_EXCLUSION", "off")
    with pytest.raises(_PastTheCheck):
        await svc._step_quoting(_row(DOMAIN), "w1")
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    monkeypatch.setattr(sx, "_checkout_live_record", _down)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    sx.reset_state()
    assert await svc._step_quoting(_row(OTHER), "w1") == "released"
    assert released == [{"error_code": "seller_check_unavailable"}] and len(moved) == 1


async def test_choke7_agent_v1_payments(sx_db, monkeypatch):
    """routes/agent_payment_sdk.create_payment: an order placed before its seller was excluded is not paid after
    it (409), the check that cannot be read is 503, another seller's order goes on (to the store lookup). A caller
    outside the merchant's scope is refused 403 first, before any seller read."""
    from fastapi import HTTPException

    import routes.agent_payment_sdk as pay

    await _exclude(merchants="{" + MERCHANT + "}")
    monkeypatch.setattr(pay, "get_order", AsyncMock(
        side_effect=lambda oid: {"merchant_id": oid[2:], "items": [], "total_amount": 10.0, "currency": "USD"}))
    monkeypatch.setattr(pay, "ensure_checkout_token_order_access", lambda *a: None)
    monkeypatch.setattr(pay, "order_owner_check_mode", lambda: pay.ORDER_OWNER_CHECK_OFF)
    monkeypatch.setattr(pay, "get_primary_store", AsyncMock(side_effect=HTTPException(status_code=418, detail="past")))

    async def _call(merchant, context=None):
        request = pay.PaymentRequest(order_id="o_" + merchant, payment_method={"type": "card"})
        try:
            await pay.create_payment(request, _Tasks(), context=context or _ctx(), x_hil_approval=None)
        except HTTPException as exc:
            if exc.status_code == 418:
                raise _PastTheCheck() from None
            raise

    outside = SimpleNamespace(agent_id="agent_t", can_access_merchant=lambda _m: False, forwarded_by_agent_id=None)
    with pytest.raises(HTTPException) as scope:
        await _call(MERCHANT, context=outside)
    assert scope.value.status_code == 403
    await _assert_checkout_route(_call, monkeypatch)


# ── the workers read live only (controller review of 061c5fa4f, blockers 1 and 2) ─────────────────────────────────


class _A2AStep:
    """What the A2A rail's seller stops read of a claimed purchase, and its lease release."""

    def __init__(self, domain, product_key):
        self.row = {"id": "pp1", "merchant_domain": domain, "currency": "USD", "product_key": product_key}
        self.id, self.worker, self.released = "pp1", "w1", []

    async def release(self, after, code):
        self.released.append(code)


def _reap_worker(monkeypatch):
    import services.reap_agentic_purchase as svc

    moved, released = [], []

    async def _move(row, worker_id, from_states, to_state, **fields):
        moved.append((to_state, fields))
        return "moved"

    async def _release(row, worker_id, **kw):
        released.append(kw)
        return "released"

    async def _ours(row, worker_id):
        return row

    monkeypatch.setattr(svc, "_still_ours", _ours)
    monkeypatch.setattr(svc, "_has_price_picture", lambda _r: False)
    monkeypatch.setattr(svc, "_move", _move)
    monkeypatch.setattr(svc, "_release", _release)
    monkeypatch.setattr(svc.ledger, "get_active_enrollment", AsyncMock(side_effect=_PastTheCheck))
    return svc, moved, released


def _a2a_worker(monkeypatch):
    import services.payment_orchestration.a2a_rail_worker as rail

    ended = []

    async def _transition(*a, **k):
        ended.append(("transition", k.get("to_state")))

    async def _token_failed(s, from_state, code, **k):
        ended.append(("failed", code))
        return "failed"

    monkeypatch.setattr(rail.ledger, "transition_as_holder", _transition)
    monkeypatch.setattr(rail, "_token_failed", _token_failed)
    monkeypatch.setattr(rail, "_run_condition_unmet", AsyncMock(side_effect=_PastTheCheck))
    return rail, ended


async def _hung(*_a, **_k):
    await asyncio.sleep(30)


async def _catalog_key(monkeypatch, brand):
    await p1.plant_catalog(monkeypatch, DOMAIN, brand, 1)
    return await database.fetch_val("SELECT product_key FROM catalog_products WHERE merchant_id LIKE :a",
                                    {"a": f"%{RUN}%"})


async def test_a_worker_timeout_with_a_snapshot_and_another_brands_record_holds_the_purchase(sx_db, monkeypatch):
    """(i) The live read times out, a usable snapshot holds a record for ANOTHER brand of this seller: both workers
    are held SELLER_CHECK_UNAVAILABLE (the row stays in quoting / awaiting_authorization), never refused or failed."""
    await _exclude(brand="brand alpha")
    key = await _catalog_key(monkeypatch, OTHER_BRAND)
    await sx.current_snapshot()
    monkeypatch.setattr(sx, "_checkout_live_record", _hung)
    monkeypatch.setattr(sx, "WORKER_LIVE_READ_TIMEOUT_SECONDS", 0.05)

    svc, moved, released = _reap_worker(monkeypatch)
    row = {"id": "r1", "state": "quoting", "merchant_domain": DOMAIN, "market_country": "US",
           "product_key": key, "buyer_ref": "b1", "attempts": 0}
    assert await svc._step_quoting(row, "w1") == "released"
    assert released == [{"error_code": "seller_check_unavailable"}] and moved == []

    rail, ended = _a2a_worker(monkeypatch)
    for stop in (rail._run_condition_refusal, rail._run_condition_at_relay):
        step = _A2AStep(DOMAIN, key)
        assert await stop(step) == "seller_check_unavailable"
        assert step.released == ["seller_check_unavailable"]
    assert ended == []
    assert sx.COUNTS["checkout_snapshot_fallback"] == 0 and sx.COUNTS["checkout_unavailable"] == 3


async def test_a_worker_never_pays_from_a_snapshot_older_than_the_exclusion(sx_db, monkeypatch):
    """(ii) The snapshot loaded before the exclusion was made, and the live read fails: a request would go on from
    that copy (its fallback), a worker is held SELLER_CHECK_UNAVAILABLE and never reaches the send."""
    await sx.current_snapshot()  # no record yet
    await _exclude()
    monkeypatch.setattr(sx, "_checkout_live_record", _down)
    request = await sx.require_seller_not_excluded(domain=DOMAIN, surface="t")
    assert (request.excluded, request.source) == (False, "snapshot_fallback")

    svc, moved, released = _reap_worker(monkeypatch)
    row = {"id": "r1", "state": "quoting", "merchant_domain": DOMAIN, "market_country": "US",
           "product_key": None, "buyer_ref": "b1", "attempts": 0}
    assert await svc._step_quoting(row, "w1") == "released"  # never the enrollment read that leads to the quote
    assert released == [{"error_code": "seller_check_unavailable"}] and moved == []

    rail, ended = _a2a_worker(monkeypatch)
    for stop in (rail._run_condition_refusal, rail._run_condition_at_relay):
        step = _A2AStep(DOMAIN, None)
        assert await stop(step) == "seller_check_unavailable"  # never _run_condition_unmet, so never the send
        assert step.released == ["seller_check_unavailable"]
    assert ended == []


async def test_a_worker_waits_past_the_request_bound_for_a_live_answer(sx_db, monkeypatch):
    """A worker's read gets WORKER_LIVE_READ_TIMEOUT_SECONDS (5 s), not the request's 300 ms: a read slower than
    the request bound still answers live, and an excluded seller is refused, not held."""
    assert (sx.WORKER_LIVE_READ_TIMEOUT_SECONDS, sx.LIVE_READ_TIMEOUT_SECONDS) == (5.0, 0.3)
    await _exclude()
    real = sx._checkout_live_record

    async def _slow(*a, **k):
        await asyncio.sleep(sx.LIVE_READ_TIMEOUT_SECONDS + 0.3)
        return await real(*a, **k)

    monkeypatch.setattr(sx, "_checkout_live_record", _slow)
    monkeypatch.setattr(sx, "load_snapshot", _down)
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=DOMAIN, surface="t", worker=True)
    assert refused.value.code == "seller_excluded"
    with pytest.raises(sx.SellerRefused) as refused:
        await sx.require_seller_not_excluded(domain=DOMAIN, surface="t")
    assert refused.value.code == "seller_check_unavailable"


def test_both_workers_ask_as_workers():
    for relpath, surface in (("services/payment_orchestration/a2a_rail_worker.py", "a2a_rail"),
                             ("services/reap_agentic_purchase.py", "reap_worker")):
        source = (REPO / relpath).read_text("utf-8")
        call = source[source.index("require_seller_not_excluded("):]
        call = call[:call.index(")\n") + 1]
        assert f'surface="{surface}"' in call and "worker=True" in call, relpath


# ── display: one filter per list, the unreadable warning rate-limited ────────────────────────────────────────────


def test_the_creator_lists_take_one_connected_filter_per_list():
    """agent_shop_gateway's creator picks and the two top-seller lists: the filter is fetched once, before the
    per-product helper, and applied there without another wait (never a per-row drop_excluded_cache_rows)."""
    source = (REPO / "routes/agent_shop_gateway.py").read_text("utf-8")
    assert not re.search(r"drop_excluded_cache_rows\(\s*\[row\],?\s*surface=\"creator_", source)
    for var, surface, n in (("_sx_picks", "creator_picks", 1), ("_sx_candidates", "creator_candidates", 2)):
        fetches = [m.start() for m in re.finditer(rf'{var} = await _seller_exclusion\.connected_filter\('
                                                    rf'surface="{surface}"\)', source)]
        assert len(fetches) == n, var
        for at in fetches:
            helper = source.index("        async def _fetch_product", at)
            assert helper - at < 400 and f"if {var} is not None and {var}(" in source[helper:helper + 1800], var


def test_an_unreadable_display_check_is_counted_every_time_and_warns_once_a_minute(sx_db, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger=sx.logger.name)

    def _warnings():
        return [r for r in caplog.records if r.levelno == logging.WARNING and "display_unreadable" in r.getMessage()]

    for _ in range(3):
        sx._count("display_unreadable", surface="a")
    sx._count("display_unreadable", surface="b")
    assert sx.COUNTS["display_unreadable"] == 4 and len(_warnings()) == 2
    sx._LAST_WARNED[("display_unreadable", "a")] -= sx.UNREADABLE_WARN_EVERY_SECONDS + 1
    sx._count("display_unreadable", surface="a")
    assert sx.COUNTS["display_unreadable"] == 5 and len(_warnings()) == 3
    sx._count("checkout_unavailable", surface="a")
    sx._count("checkout_unavailable", surface="a")
    assert len([r for r in caplog.records if r.levelno == logging.WARNING and "checkout_unavailable" in
                r.getMessage()]) == 2  # the money path is never rate-limited
