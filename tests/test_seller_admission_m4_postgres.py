"""ADR-033 phase 1 P4 on the PRODUCTION dialect: the exclusion predicates against rows the real trigger marked, and
`is_seller_excluded` against the real `seller_exclusion_for_row`.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob. It builds its
own PRIVATE database (created and dropped here) exactly as tests/test_seller_admission_m2_postgres.py does: the
models, every migration in version order (303 included), 304 (its file, else its columns), the gateway's mig 057,
then migration 307 through scripts/ops/apply_parted_migration.py. Rows are written by the real writers' statements
(the enrichment agent's upserts) AFTER a record exists, so the trigger marks them; SELLER_EXCLUSION is on. It holds:

  * `is_seller_excluded` / the batch read is the SQL function, and equals the code copy on a set of cases;
  * checkout's live read covers a connected merchant's store domain;
  * every serving seed statement (the gateway's six, agent_api's two, fetch_external_seed_rows) drops a marked
    seed and serves the other seller's;
  * the stored view's three reads, the catalog arm, drop the marked rows and keep the other seller's;
  * products_cache: the clause drops an excluded connected merchant's row before LIMIT 1, so the other merchant's
    row of the same product is served; every statement that carries it plans;
  * every other flag-on statement P4 changed PLANS against the real schema (pivot's six offer reads, the
    reconciler's truth CTE, the feed / election filters, the canonical route, the flip's dry-run count).

    DATABASE_URL=postgresql://postgres@localhost:5432/postgres \\
        .venv/bin/python -m pytest tests/test_seller_admission_m4_postgres.py

THIS MODULE MUST NOT IMPORT `main`.
"""

from __future__ import annotations

import importlib
import json
import os
import pkgutil
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from tests import test_seller_admission_m2_postgres as m2  # noqa: E402
from seller_exclusion_sql_render import render_seed_sites  # noqa: E402

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(
    not _IS_PG,
    reason="needs a Postgres DATABASE_URL: this is the production-dialect gate; see the module docstring",
)

_REPO = Path(__file__).resolve().parents[1]
_PRIVATE_DB = f"seller_adm_m4_{os.getpid()}_test"
DOMAIN = "examplestore.test"
OTHER = "otherstore.test"
BRAND = "Brand Alpha"
OTHER_BRAND = "Brand Beta"
MERCHANT = "merch_m4_connected"
OTHER_MERCHANT = "merch_m4_other"


def _private_url() -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    return urlunsplit(parts._replace(path=f"/{_PRIVATE_DB}"))


@pytest.fixture(scope="module")
def private():
    """m2's private database, under this module's own name: models, every migration but 307, 304, gateway 057;
    then 307 through the parted runner."""
    import psycopg2
    from sqlalchemy import create_engine

    import db  # noqa: F401
    for mod in pkgutil.iter_modules([str(_REPO / "db")]):
        if mod.name != "migrations":
            try:
                importlib.import_module(f"db.{mod.name}")
            except Exception:  # noqa: BLE001
                pass
    from db.database import metadata
    from db.sql_migrations import list_hand_applied_migration_files

    admin = psycopg2.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT datcollate, datctype FROM pg_database WHERE datname = current_database()")
            collate, ctype = cur.fetchone()
            cur.execute(f'DROP DATABASE IF EXISTS "{_PRIVATE_DB}"')
            cur.execute(f'CREATE DATABASE "{_PRIVATE_DB}" TEMPLATE template0 ENCODING \'UTF8\' '
                        f'LC_COLLATE %s LC_CTYPE %s', (collate, ctype))
    except psycopg2.Error as exc:
        admin.close()
        pytest.fail(f"could not create the private database {_PRIVATE_DB!r}: {exc} (this gate needs CREATEDB)")
    url = _private_url()
    try:
        engine = create_engine(url, future=True)
        metadata.create_all(engine, checkfirst=True)
        engine.dispose()
        raw = psycopg2.connect(url)
        raw.autocommit = True
        raw.set_client_encoding("UTF8")
        try:
            paths = list((_REPO / "db" / "migrations").glob("*.sql"))
            paths += [Path(p) for p in list_hand_applied_migration_files(str(_REPO)) if Path(p) != m2._M307]
            for path in sorted(paths, key=m2._version_key):
                try:
                    m2._run_raw(raw, path.read_text("utf-8"))
                except Exception:  # noqa: BLE001 - as the prepare gate: a file that cannot apply costs coverage
                    pass
            gateway = m2._gateway_057()
            if gateway is not None:
                m2._run_raw(raw, gateway.read_text("utf-8"))
            else:
                for statement in m2._GATEWAY_057_REPLICA:
                    m2._run_raw(raw, statement)
            m304 = m2._m304()
            if m304 is None or m304.parent != _REPO / "db" / "migrations":
                m2._apply_304(raw)
            with raw.cursor() as cur:
                # The connected-merchant store table (its production heal lives in db/schema_guard.py).
                cur.execute("CREATE TABLE IF NOT EXISTS merchant_stores (store_id TEXT PRIMARY KEY, merchant_id "
                            "TEXT, platform TEXT, name TEXT, domain TEXT, status TEXT, is_primary BOOLEAN, "
                            "last_sync TIMESTAMPTZ, created_at TIMESTAMPTZ)")
                # The gateway's identity listing (no model here), which CATALOG_PRODUCT_DOMAIN_SQL reads; the
                # shape tests/test_agent_pdp_view_reconciler_postgres_integration.py gives it.
                cur.execute("CREATE TABLE IF NOT EXISTS pdp_identity_listing (product_id TEXT, source_listing_ref "
                            "TEXT, merchant_id TEXT)")
        finally:
            raw.close()
        m2._apply_307(url)
        yield url
    finally:
        try:
            with admin.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()", (_PRIVATE_DB,))
                cur.execute(f'DROP DATABASE IF EXISTS "{_PRIVATE_DB}"')
        finally:
            admin.close()


@pytest.fixture
async def pg(private, monkeypatch):
    from databases import Database

    from services.seller_admission import exclusion_check as sx

    db = Database(private)
    await db.connect()
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    sx.reset_state()
    try:
        await m2._reset(db)
        for table in ("merchant_stores", "merchant_onboarding"):
            await db.execute(f"DELETE FROM {table}")
        yield db
    finally:
        sx.reset_state()
        await db.disconnect()


async def _written(db, domain: str, brand: str = BRAND, name: str = "Same Item") -> Dict[str, str]:
    return await m2._write_plan_rows(db, m2._plan(domain, brand, name=name))


async def _two_sellers(db) -> Dict[str, Any]:
    """The excluded seller's rows and the other seller's, of the same product (one product key, two offers)."""
    rid = await m2._record(db, DOMAIN, "*")
    bad = await _written(db, DOMAIN)
    good = await _written(db, OTHER)
    return {"rid": rid, "bad": bad, "good": good}


# ── the check against the real function ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("flag", [None, "0", "on"])
async def test_agenpaz_requires_live_exclusions_independent_of_rollout(pg, monkeypatch, flag):
    from services.seller_admission import exclusion_check as sx

    if flag is None:
        monkeypatch.delenv(sx.FLAG_ENV)
    else:
        monkeypatch.setenv(sx.FLAG_ENV, flag)
    # This test is about the DECISION, not the clock: a request's live read is bounded at 300 ms, and a shared CI
    # runner once took longer, turning "excluded" into "unavailable" (2026-12-17). Both bounds are generous here, so
    # only a read that really fails (the stub at the end) is unavailable; the bounds have their own tests.
    monkeypatch.setattr(sx, "LIVE_READ_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(sx, "WORKER_LIVE_READ_TIMEOUT_SECONDS", 60.0)
    params = dict(domain=DOMAIN, merchant_id=MERCHANT, brand=BRAND, market="US", surface="reap_checkout", db=pg)
    assert (await sx.require_seller_not_excluded(**params, require_live=True)).source == "live"
    assert sx.cached_snapshot() is None

    # A fresh snapshot predating the exclusion must never authorize a dynamic request or worker.
    await sx.current_snapshot(db=pg, timeout=60.0)
    assert sx.cached_snapshot() is not None, "the snapshot this case is about loaded"
    for domain, brand, ids in [(DOMAIN, "*", []), (DOMAIN, "brand alpha", []), (OTHER, "*", [MERCHANT])]:
        rid = await m2._record(pg, domain, brand, merchants=ids)
        for worker in (False, True):
            with pytest.raises(sx.SellerRefused) as refused:
                await sx.require_seller_not_excluded(**params, worker=worker, require_live=True)
            assert (refused.value.code, refused.value.record_id) == (sx.SELLER_EXCLUDED, rid)
        if flag != "on":
            assert (await sx.require_seller_not_excluded(**params)).source == "flag_off"
        await m2._lift(pg, rid)
        assert (await sx.require_seller_not_excluded(**params, require_live=True)).source == "live"

    async def unavailable(*args):
        raise TimeoutError()

    monkeypatch.setattr(sx, "_checkout_live_record", unavailable)
    for worker in (False, True):
        with pytest.raises(sx.SellerRefused) as refused:
            await sx.require_seller_not_excluded(**params, worker=worker, require_live=True)
        assert refused.value.code == sx.SELLER_CHECK_UNAVAILABLE


async def test_the_batch_read_is_seller_exclusion_for_row_and_equals_the_code_copy(pg):
    from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES
    from services.seller_admission import exclusion_check as sx, row_keys

    await m2._record(pg, DOMAIN, "*")
    await m2._record(pg, OTHER, "brand alpha")
    await m2._record(pg, "thirdstore.test", "*", merchants=[MERCHANT])
    affiliate = sorted(AFFILIATE_HOST_SUFFIXES)[0]
    refs = [
        sx.SellerRef(f"https://www.{DOMAIN}/p/1"), sx.SellerRef(f"shop.{DOMAIN}", brand=OTHER_BRAND),
        sx.SellerRef(OTHER, brand=BRAND), sx.SellerRef(OTHER, brand="BRAND ALPHA Inc"),
        sx.SellerRef(OTHER, brand=OTHER_BRAND), sx.SellerRef(OTHER),
        sx.SellerRef(f"https://{affiliate}/c?x=1", merchant_id=MERCHANT),
        sx.SellerRef(merchant_id=MERCHANT), sx.SellerRef(merchant_id=OTHER_MERCHANT),
        sx.SellerRef("unknownstore.test"), sx.SellerRef(None),
    ]
    keys = [r.key() for r in refs]
    via_sql = await sx._live_record_ids(keys, pg)
    records = [sx._record_view(r) for r in await pg.fetch_all(sx._LIVE_RECORDS_SQL)]
    via_code = [row_keys.exclusion_for_row(records, k[0], k[2], k[3], k[1]) for k in keys]
    assert via_sql == via_code
    assert [rid is not None for rid in via_sql] == [True, True, True, True, False, False, True, True, False, False,
                                                    False]
    direct = await pg.fetch_val("SELECT seller_exclusion_for_row(:d, :b, NULL, NULL)", {"d": DOMAIN, "b": None})
    assert direct == via_sql[0]
    assert await sx.is_seller_excluded(DOMAIN, surface="t", db=pg) is True
    assert await sx.is_seller_excluded("unknownstore.test", surface="t", db=pg) is False


async def test_checkout_live_read_covers_a_connected_merchants_store_domain(pg):
    from services.seller_admission import exclusion_check as sx

    await m2._record(pg, DOMAIN, "*")
    for mid, domain in ((MERCHANT, f"shop.{DOMAIN}"), (OTHER_MERCHANT, OTHER)):
        await pg.execute("INSERT INTO merchant_stores (store_id, merchant_id, platform, name, domain, status) "
                         "VALUES (:s, :m, 'shopify', 'Store', :d, 'active')", {"s": "st_" + mid, "m": mid, "d": domain})
    with pytest.raises(sx.SellerRefused):
        await sx.require_seller_not_excluded(merchant_id=MERCHANT, surface="t", db=pg)
    assert (await sx.require_seller_not_excluded(merchant_id=OTHER_MERCHANT, surface="t", db=pg)).excluded is False
    snap = await sx.load_snapshot(pg)
    assert MERCHANT in snap.merchant_records and OTHER_MERCHANT not in snap.merchant_records


async def test_a_check_cut_short_inside_a_transaction_leaves_the_transaction_usable(pg, private, monkeypatch):
    """Prepare checks inside a REPEATABLE READ READ ONLY transaction. A read cancelled on that connection would abort
    it, so the check's read has its own; so does the refresh behind it.

    Held by state, not by the clock: both reads block on advisory locks this test holds on a side connection, so the
    check is always cut short by its own bound and the refresh is still running when the request goes on. Then the
    refresh's blocked backend is not the request's, the request's backend is idle in a transaction that is not
    aborted, and the same transaction answers. The locks are released only after that."""
    import asyncio

    import asyncpg

    from services.seller_admission import exclusion_check as sx

    check_lock, refresh_lock = 330_401, 330_402
    seen: Dict[str, List[int]] = {"check": [], "refresh": []}

    async def _blocked_read(db, key: str, lock: int) -> None:
        # One connection for both statements: the one the code under test would read on (the request's, when the
        # read inherits its context; else its own). Two bare db calls could land on two pooled connections.
        async with db.connection() as conn:
            seen[key].append(await conn.fetch_val("SELECT pg_backend_pid()"))
            await conn.fetch_val("SELECT pg_advisory_lock(:k)", {"k": lock})

    async def _blocked_check(ref, brands, db):
        await _blocked_read(db, "check", check_lock)

    async def _blocked_load(db=None):
        await _blocked_read(db, "refresh", refresh_lock)
        raise ConnectionError("down")

    monkeypatch.setattr(sx, "_checkout_live_record", _blocked_check)
    monkeypatch.setattr(sx, "load_snapshot", _blocked_load)
    monkeypatch.setattr(sx, "SNAPSHOT_LOAD_TIMEOUT_SECONDS", 120.0)  # the refresh stays blocked until released

    async def _refresh_waiter() -> int:
        """The backend blocked on the refresh's lock; polled, since the refresh is a task of its own."""
        for _ in range(6000):
            pid = await side.fetchval("SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND "
                                      "classid = 0 AND objid = $1 AND database = (SELECT oid FROM pg_database WHERE "
                                      "datname = current_database())", refresh_lock)
            if pid is not None:
                return pid
            await asyncio.sleep(0.01)
        raise AssertionError("the refresh never reached its read")

    side = await asyncpg.connect(private)
    try:
        await side.execute("SELECT pg_advisory_lock($1), pg_advisory_lock($2)", check_lock, refresh_lock)
        async with pg.transaction():
            try:
                await pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                request_pid = await pg.fetch_val("SELECT pg_backend_pid()")
                with pytest.raises(sx.SellerRefused) as refused:
                    # 120 s is a liveness bound only: the check returns at its own 300 ms bound or never.
                    await asyncio.wait_for(sx.require_seller_not_excluded(domain=OTHER, surface="t", db=pg), 120.0)
                assert refused.value.code == "seller_check_unavailable"
                assert request_pid not in seen["check"], "the check read on the request's connection"
                waiter = await _refresh_waiter()
                assert seen["refresh"] == [waiter] and waiter != request_pid, \
                    "nothing of the check's holds the request's connection"
                state = await side.fetchval("SELECT state FROM pg_stat_activity WHERE pid = $1", request_pid)
                assert state == "idle in transaction", f"the request's transaction is {state!r}"
                assert await pg.fetch_val("SELECT 1") == 1
                assert await pg.fetch_val("SELECT current_setting('transaction_isolation') || ' ' || "
                                          "current_setting('transaction_read_only')") == "repeatable read on"
                assert sx._STATE.refresh is not None and not sx._STATE.refresh.done(), "the refresh is still blocked"
            finally:
                await side.execute("SELECT pg_advisory_unlock_all()")
    finally:
        await side.close()
    await sx._STATE.refresh


# ── seeds ────────────────────────────────────────────────────────────────────────────────────────────────────────


_SEED_INSERT = (
    "INSERT INTO external_product_seeds (id, external_product_id, market, tool, title, price_amount, price_currency, "
    "destination_url, canonical_url, domain, attached_product_key, status, availability, seed_data, created_at, "
    "updated_at) VALUES (:id, :id, '*', '*', 'serum', 12.5, 'USD', :u, :u, :d, :k, 'active', 'in_stock', "
    "CAST(:sd AS JSONB), now(), now())"
)


async def _seed_pair(db) -> None:
    """For the AST-rendered statements: the builder's row shape, ids without ':' (see the SQLite twin), each seed
    attached to itself and an unattached copy (`<id>u`), market and tool '*'."""
    await m2._record(db, DOMAIN, "*")
    for sid, domain in (("sbad", DOMAIN), ("sgood", OTHER)):
        sd = json.dumps({"brand": BRAND})
        for ident, attached in ((sid, sid), (sid + "u", None)):
            await db.execute(_SEED_INSERT, {"id": ident, "u": f"https://www.{domain}/products/{ident}", "d": domain,
                                            "k": attached, "sd": sd})


@pytest.mark.parametrize("relpath,lineno", [
    (m, ln) for m in ("routes/agent_shop_gateway.py", "routes/agent_api.py") for ln, _ in render_seed_sites(m)
])
async def test_every_serving_seed_statement_drops_a_marked_seed(pg, relpath, lineno):
    from tests.test_seed_raw_query_quarantine import _executable

    await _seed_pair(pg)
    assert await pg.fetch_val("SELECT count(*) FROM external_product_seeds WHERE excluded_by_admission_id IS NOT NULL "
                              "AND domain = :d", {"d": DOMAIN}) == 2, "the trigger marked the excluded seeds"
    sql = dict(render_seed_sites(relpath))[lineno]

    async def ids(seed_id):
        found = set()
        for ident in (seed_id, seed_id + "u"):
            found |= {dict(r)["id"] for r in await pg.fetch_all(_executable(sql, ident))}
        return found

    assert not (await ids("sbad")) & {"sbad", "sbadu"}, f"{relpath}:{lineno} served an excluded seller's seed"
    assert (await ids("sgood")) & {"sgood", "sgoodu"}, f"{relpath}:{lineno} served nothing for the other seller"


async def test_fetch_external_seed_rows_drops_a_marked_seed(pg):
    from services.external_seed_search import fetch_external_seed_rows

    await _two_sellers(pg)
    out = await fetch_external_seed_rows(database=pg, market=None, query=None, limit=50, only_unattached=False)
    domains = {dict(r)["domain"] for r in out["rows"]}
    assert DOMAIN not in domains and OTHER in domains, {k: v for k, v in out.items() if k != "rows"}
    assert out["total_count"] == 1


# ── offers and catalog products ──────────────────────────────────────────────────────────────────────────────────


async def test_the_stored_view_reads_drop_the_marked_rows(pg):
    from services import agent_pdp_view_assembler as asm

    rows = await _two_sellers(pg)
    pk = rows["bad"]["catalog_products"]
    assert pk == rows["good"]["catalog_products"], "one product, two sellers' offers"
    offers = await asm.fetch_offers_for_keys([pk], db=pg)
    assert [o["offer_id"] for o in offers] == [rows["good"]["catalog_offers"]]
    seed = await asm.fetch_external_seed_for_keys([pk], db=pg)
    assert seed is not None and seed["id"] == rows["good"]["external_product_seeds"]


async def test_the_canonical_pick_never_sees_an_excluded_sellers_product(pg):
    from services import agent_pdp_view_assembler as asm

    await m2._record(pg, DOMAIN, "*")
    bad = m2._plan(DOMAIN, BRAND, name="Item One")
    good = m2._plan(OTHER, BRAND, name="Item Two")
    for plan in (bad, good):
        await m2._write_plan_rows(pg, plan)
    assert await asm.fetch_products_for_key(bad["pdp"]["content_key"], db=pg) == []
    assert [p["product_key"] for p in await asm.fetch_products_for_key(good["pdp"]["content_key"], db=pg)] == [
        good["pdp"]["product_key"]]


async def test_the_catalog_arm_drops_the_marked_offer_before_its_window(pg):
    from routes.agent_shop_gateway import _catalog_offers_statement

    rows = await _two_sellers(pg)
    await pg.execute("UPDATE catalog_offers SET offer_type = 'retailer', offer_mode = 'redirect', market = 'US'")
    sql = _catalog_offers_statement("", "")
    assert "o.excluded_by_admission_id IS NULL" in sql
    got = await pg.fetch_all(sql, {"aliases": [rows["bad"]["catalog_products"]], "limit": 10, "market": None,
                                   "buyer_currency": "USD", "unavailable": ["out_of_stock"]})
    assert [dict(r)["offer_id"] for r in got] == [rows["good"]["catalog_offers"]]


# ── every other flag-on statement plans ──────────────────────────────────────────────────────────────────────────


async def _prepare(db, sql: str, name: str) -> None:
    from tests.test_repo_sql_prepare_postgres import _to_positional

    stmt = f"p4_{re.sub(r'[^a-z0-9]', '_', name.lower())[:40]}_{uuid.uuid4().hex[:6]}"
    await db.execute(f"PREPARE {stmt} AS {_to_positional(sql)}")
    await db.execute(f"DEALLOCATE {stmt}")


async def test_pivots_offer_reads_plan_with_the_mark(pg, monkeypatch):
    from services import pivot_query_service as pivot
    from tests.seller_exclusion_sql_render import _CaptureDb

    cap = _CaptureDb()
    monkeypatch.setattr(pivot, "database", cap)
    for call in (pivot._fetch_offer_row("o"), pivot._fetch_default_offer_for_sku("s"),
                 pivot._fetch_default_offer_for_product("p"), pivot._fetch_canonical_rows_for_sku("s")):
        try:
            await call
        except Exception:  # noqa: BLE001 - the shaping after the read; the statement is captured
            pass
    try:
        await pivot._fetch_canonical_rows_for_product("p")
    except Exception:  # noqa: BLE001
        pass
    assert len(cap.sql) == 5
    for i, sql in enumerate(cap.sql):
        assert "o.excluded_by_admission_id IS NULL" in sql
        await _prepare(pg, sql, f"pivot{i}")


async def test_pivots_search_lane_plans_with_both_marks(pg, monkeypatch):
    from services import pivot_query_service as pivot
    from tests.seller_exclusion_sql_render import _CaptureDb

    cap = _CaptureDb()
    monkeypatch.setattr(pivot, "database", cap)
    for kw in ({}, {"price_min": 1.0, "price_currency": "USD"}):
        await pivot._fetch_canonical_search_rows(query="serum", merchant_id=None, limit=5, **kw)
    searches = [sql for sql in cap.sql if "candidate_skus" in sql]
    assert len(searches) == 2
    for i, sql in enumerate(searches):
        assert "qo.excluded_by_admission_id IS NULL" in sql and "o.excluded_by_admission_id IS NULL" in sql
        assert sql.index("qo.excluded_by_admission_id") < sql.index("LIMIT"), "before the candidate cut"
        await _prepare(pg, sql, f"pivot_search{i}")


async def test_the_exact_shade_read_and_the_indexnow_add_filter_plan_with_the_mark(pg):
    from services import exact_retailer_shades as ers, indexnow

    sql = ers._serving_select()
    assert "o.excluded_by_admission_id IS NULL" in sql and "excluded_by_admission_id" not in ers._SELECT
    await _prepare(pg, sql, "shades")
    await m2._record(pg, DOMAIN, "*")
    for domain, name, sig in ((DOMAIN, "Item One", "sig_x"), (OTHER, "Item Two", "sig_y")):
        keys = await _written(pg, domain, name=name)
        await pg.execute("UPDATE catalog_products SET pivota_signature_id = :s WHERE product_key = :k",
                         {"s": sig, "k": keys["catalog_products"]})
    urls = ["https://h/products/sig_x", "https://h/products/sig_y", "https://h/products/sig_unknown"]
    assert await indexnow.drop_excluded_adds(urls, db=pg) == urls[1:]


# ── connected merchants (products_cache), before the LIMIT ───────────────────────────────────────────────────────


async def _cache(db, merchant: str, pid: str, brand: str) -> None:
    """A row as db.products.upsert_product_cache writes it: product_data is a StandardProduct's dump."""
    from models.standard_product import StandardProduct, StandardProductVariant

    product = StandardProduct(
        id=pid, product_id=pid, merchant_id=merchant, platform="shopify", title=pid, vendor=brand, price=1.0,
        currency="USD", inventory_quantity=1, variants=[StandardProductVariant(id="v" + pid, title="D", price=1.0)])
    await db.execute(
        "INSERT INTO products_cache (merchant_id, platform, platform_product_id, product_data, cached_at, expires_at) "
        "VALUES (:m, 'shopify', :p, CAST(:d AS JSON), now() + (:o * interval '1 second'), now() + interval '1 hour')",
        {"m": merchant, "p": pid, "d": json.dumps(product.model_dump(mode="json")),
         "o": 1 if merchant == MERCHANT else 0})


@pytest.mark.parametrize("brand_key", ["*", "brand alpha"])
async def test_the_products_cache_clause_drops_an_excluded_merchant_before_the_limit(pg, monkeypatch, brand_key):
    import routes.agent_shop_gateway as gw
    from services.seller_admission import exclusion_check as sx

    await pg.execute("DELETE FROM products_cache")
    await m2._record(pg, DOMAIN, brand_key)
    await pg.execute("INSERT INTO merchant_stores (store_id, merchant_id, platform, domain, status) "
                     "VALUES ('st_x', :m, 'shopify', :d, 'active')", {"m": MERCHANT, "d": DOMAIN})
    # The excluded merchant's row is the NEWER one, so a filter after `LIMIT 1` would answer nothing.
    await _cache(pg, MERCHANT, "p1", "Brand  ALPHA Inc")
    await _cache(pg, OTHER_MERCHANT, "p1", BRAND)
    sx._STATE.snapshot = await sx.load_snapshot(pg)
    clause, binds = await sx.connected_sql(surface="t")
    assert clause and (("sx_merchants" in binds) == (brand_key == "*"))
    import db.database as dbmod

    class _Decoded:
        """The loader validates a dict; this driver answers a JSON column as text."""

        async def fetch_one(self, q, values):
            assert q.index("sx_") < q.index("LIMIT")
            row = await pg.fetch_one(q, values)
            return {"product_data": json.loads(dict(row)["product_data"])} if row else None

    monkeypatch.setattr(dbmod, "database", _Decoded())
    assert (await gw._load_product_by_id("p1")).merchant_id == OTHER_MERCHANT
    if brand_key != "*":  # another brand of the same merchant is served
        await _cache(pg, MERCHANT, "p2", OTHER_BRAND)
        assert (await gw._load_product_by_id("p2")).merchant_id == MERCHANT


async def test_every_products_cache_statement_plans_with_the_clause(pg):
    """The gateway's and agent_api's literals that carry it, with both halves of the clause (every brand, one
    brand); a route's own embedded predicate is stood in for by `TRUE`."""
    import ast
    import time

    from seller_exclusion_sql_render import _literals
    from services.seller_admission import exclusion_check as sx

    sx._STATE.snapshot = sx.ExclusionSnapshot(
        (), {MERCHANT: ((1, "*", "*"),), OTHER_MERCHANT: ((2, "brand alpha", "*"),)}, time.monotonic())
    planned = 0
    for relpath, alias, want in (("routes/agent_shop_gateway.py", "", 7), ("routes/agent_api.py", "pc", 2)):
        clause, _ = await sx.connected_sql(surface="t", alias=alias)
        for node in _literals(relpath):
            if not isinstance(node, ast.JoinedStr) or "_sx_sql" not in ast.unparse(node):
                continue
            sql = "".join(v.value if isinstance(v, ast.Constant)
                          else clause if ast.unparse(v.value) == "_sx_sql" else "TRUE" for v in node.values)
            await _prepare(pg, sql, "cache")
            planned += 1
            want -= 1
        assert want == 0, relpath
    assert planned == 9


async def test_the_reconciler_feed_election_route_and_dry_run_plan_with_the_mark(pg):
    from jobs import agent_pdp_view_reconciler_cron as rc
    from services.seller_admission import public_surfaces
    from tests.seller_exclusion_sql_render import _driven

    await _prepare(pg, rc._truth_cte() + rc._CANDIDATES_TAIL, "reconciler")
    out = await _driven()
    for key in ("sitemap_candidate_filter(widen=False)", "sitemap_candidate_filter(widen=True)",
                "sitemap_electable_filter(widen=False)", "get_canonical_pdp_by_signature#0"):
        assert "catalog_products.excluded_by_admission_id IS NULL" in out[key]
    from services import canonical_sitemap_candidates as csc
    from sqlalchemy import func, select

    for widen in (False, True):
        q = select(func.count()).select_from(csc.sitemap_candidate_join(widen=widen)).where(
            csc.sitemap_candidate_filter(widen=widen))
        await pg.fetch_val(q)
    assert await public_surfaces.removed_signatures(db=pg, widen=False) == []


# ── offers.resolve's partner input (migration 306's lane): an excluded seller's listing names no product ─────────
# Rows from the enrichment apply's own upserts (m2._write_plan_rows). The barcode is set on the plan's pdp before
# the write (apply binds :gtin); the seed mirror link is set by UPDATE, the one field the plan does not write.

PI_GTIN = "00012345678905"


async def _pi_listing(db, domain: str, name: str, *, gtin: str = None) -> Dict[str, Any]:
    plan = m2._plan(domain, BRAND, name=name)
    if gtin:
        plan["pdp"]["gtin"] = gtin
    keys = await m2._write_plan_rows(db, plan)
    row = await db.fetch_one(
        "SELECT product_key, merchant_id, pivota_signature_id, canonical_url, sync_status, excluded_by_admission_id "
        "FROM catalog_products WHERE product_key = :k", {"k": keys["catalog_products"]})
    return {"keys": keys, "row": dict(row._mapping), "url": plan["pdp"]["canonical_url"]}


async def _pi_live(db, *listings) -> None:
    """The lane matches only `sync_status = 'live'` listings; say so for these, if the writer did not."""
    for lst in listings:
        await db.execute("UPDATE catalog_products SET sync_status = 'live' WHERE product_key = :k",
                         {"k": lst["keys"]["catalog_products"]})


async def _pi_gtin_keys(db) -> List[str]:
    from services.offers_partner_input import gtin_spellings_for, lookup_gtin

    assert gtin_spellings_for(PI_GTIN)
    identities, _ = await lookup_gtin(db, PI_GTIN, merchant_scope=None, excluded_merchants=())
    return sorted(identities)


async def _pi_url_keys(db, url: str, market: str = "US") -> List[str]:
    from services.offers_partner_input import lookup_product_url, product_url_listing

    identities, _ = await lookup_product_url(db, product_url_listing(url), merchant_scope=None,
                                             excluded_merchants=(), market=market)
    return sorted(identities)


async def test_partner_input_a_barcode_shared_with_an_excluded_seller_names_the_other_sellers_listing(pg, monkeypatch):
    await m2._record(pg, DOMAIN, "*")
    bad = await _pi_listing(pg, DOMAIN, "Shared Barcode Item", gtin=PI_GTIN)
    good = await _pi_listing(pg, OTHER, "Shared Barcode Item Other", gtin=PI_GTIN)
    await _pi_live(pg, bad, good)
    assert bad["row"]["excluded_by_admission_id"] is not None and good["row"]["excluded_by_admission_id"] is None
    assert await _pi_gtin_keys(pg) == [f"cp:{good['keys']['catalog_products']}"]

    monkeypatch.delenv("SELLER_EXCLUSION")
    assert await _pi_gtin_keys(pg) == sorted(
        [f"cp:{bad['keys']['catalog_products']}", f"cp:{good['keys']['catalog_products']}"])


async def test_partner_input_a_barcode_on_an_excluded_sellers_sku_names_nothing(pg, monkeypatch):
    await m2._record(pg, DOMAIN, "*")
    bad = await _pi_listing(pg, DOMAIN, "Sku Barcode Item")
    await _pi_live(pg, bad)
    pk = bad["keys"]["catalog_products"]
    await pg.execute(
        "INSERT INTO catalog_skus (sku_key, product_key, merchant_id, platform, source_product_id, source_variant_id,"
        " barcode, title) VALUES (:sk, :p, :m, 'external_seed', :p, 'v1', :b, 'Default Title')",
        {"sk": f"{pk}::v:v1", "p": pk, "m": bad["row"]["merchant_id"], "b": PI_GTIN})
    assert await _pi_gtin_keys(pg) == []
    monkeypatch.delenv("SELLER_EXCLUSION")
    assert await _pi_gtin_keys(pg) == [f"cp:{pk}"]


async def test_partner_input_an_excluded_sellers_url_names_nothing_and_a_lift_restores_it(pg, monkeypatch):
    rid = await m2._record(pg, DOMAIN, "*")
    bad = await _pi_listing(pg, DOMAIN, "Url Item")
    await _pi_live(pg, bad)
    assert await _pi_url_keys(pg, bad["url"]) == []
    monkeypatch.delenv("SELLER_EXCLUSION")
    off = await _pi_url_keys(pg, bad["url"])
    assert f"cp:{bad['keys']['catalog_products']}" in off
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    await m2._lift(pg, rid)
    await m2._backmark(pg, rid)
    assert await _pi_url_keys(pg, bad["url"]) == off


async def test_partner_input_an_excluded_sellers_seed_is_not_servable_and_its_marked_mirror_is_no_fallback(
        pg, monkeypatch):
    from services.offers_partner_input import mirror_source_system

    await m2._record(pg, DOMAIN, "*")
    bad = await _pi_listing(pg, DOMAIN, "Seed Item")
    await _pi_live(pg, bad)
    seed_id = bad["keys"]["external_product_seeds"]
    seed = await pg.fetch_one("SELECT canonical_url, excluded_by_admission_id FROM external_product_seeds "
                              "WHERE id = :i", {"i": seed_id})
    assert seed is not None and seed["excluded_by_admission_id"] is not None and seed["canonical_url"]
    # Unmirrored: the seed lane's own gates now include the mark.
    await pg.execute("DELETE FROM catalog_products WHERE product_key = :k", {"k": bad["keys"]["catalog_products"]})
    assert await _pi_url_keys(pg, seed["canonical_url"]) == []
    monkeypatch.delenv("SELLER_EXCLUSION")
    assert len(await _pi_url_keys(pg, seed["canonical_url"])) == 1
    # Mirrored, the mirror marked: no listing, and the seed is not taken for an unmirrored one instead.
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    mirror = await _pi_listing(pg, DOMAIN, "Seed Item")
    await _pi_live(pg, mirror)
    await pg.execute("UPDATE catalog_products SET source_ref = :s, source_system = :ss WHERE product_key = :k",
                     {"s": seed_id, "ss": mirror_source_system(), "k": mirror["keys"]["catalog_products"]})
    assert await _pi_url_keys(pg, seed["canonical_url"]) == []
