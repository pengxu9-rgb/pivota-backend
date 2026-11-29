"""P5 on the production dialect: the partner-input lookups' SQL (services/offers_partner_input).

tests/test_offers_resolve_partner_input.py answers these statements from a fake. This file EXECUTES
them: the GTIN UNION ALL of two IN-lists (a typed NULL arm, a repeated named bind list, the live /
test-merchant / scope predicates and their `= ANY(:list)` with its "" padding), the URL prefilters'
`LOWER(...) LIKE :p ESCAPE '\\'`, the seed mirror read, the keeper read, the bounded transaction's
`SET LOCAL statement_timeout` (Postgres itself cancels a slow statement), migration 306's index and
the planner's use of it and of prod's seed index (270), and a resolved group answered by its keeper
through the route's own `_read_resolved_members`.

    DATABASE_URL=postgresql://localhost:5432/<scratch>_dialect_check \\
        .venv/bin/python -m pytest tests/test_offers_resolve_partner_input_postgres.py

ISOLATION as in test_intake_identity_barcode_lookup_postgres.py: a per-process scratch schema reached
through connections whose search_path is that schema alone, dropped at teardown. Tables: the model's
own DDL (catalog_products, catalog_skus), migration 044 (external_product_seeds) and 179
(identity_resolution_proposals).
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_MIGRATIONS = Path(__file__).resolve().parent.parent / "db/migrations"
_UP_306 = _MIGRATIONS / "306_catalog_products_canonical_url_trgm_index.sql"
_DOWN_306 = _MIGRATIONS / "down/306_catalog_products_canonical_url_trgm_index_down.sql"
_SCHEMA = f"offers_partner_input_test_{os.getpid()}"

SIG_A = "sig_" + "a" * 32
SIG_B = "sig_" + "b" * 32
SIG_C = "sig_" + "c" * 32
EAN13 = "4006381333931"
UPCA = "036000291452"
URL = "https://shop.invalid/products/hydra_serum"
CK = "ck_" + "1" * 32


def _assert_throwaway_database() -> None:
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to create scratch schemas in database {dbname!r}; throwaway only")


def _async_url() -> str:
    url = DATABASE_URL
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql://", "postgresql+asyncpg://", 1)


async def _apply(db, path: Path) -> None:
    from db.sql_migrations import split_statements

    for stmt in split_statements(path.read_text(encoding="utf-8")):
        code = "\n".join(line for line in stmt.splitlines() if not line.strip().startswith("--"))
        if code.strip().rstrip(";").upper() in {"", "BEGIN", "COMMIT"}:
            continue
        await db.execute(stmt)


@pytest.fixture()
async def db():
    import databases
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from db.catalog import catalog_products, catalog_skus

    _assert_throwaway_database()
    admin = databases.Database(_async_url())
    await admin.connect()
    await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
    await admin.execute(f"CREATE SCHEMA {_SCHEMA}")
    scoped = databases.Database(_async_url(), server_settings={"search_path": f"{_SCHEMA},public"})
    await scoped.connect()
    try:
        for table in (catalog_products, catalog_skus):
            await scoped.execute(str(CreateTable(table).compile(dialect=postgresql.dialect())))
        for name in ("044_external_product_seeds.sql", "178_catalog_products_gtin.sql", "179_identity_resolution_d2.sql"):
            await _apply(scoped, _MIGRATIONS / name)
        yield scoped
    finally:
        await scoped.disconnect()
        await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
        await admin.disconnect()


async def _product(db, key, merchant, sig, *, gtin=None, url=None, source_ref=None, source_pid=None, suppressed=None,
                   suppressed_at=None, sync_status="live", content_key=None):
    await db.execute(
        "INSERT INTO catalog_products (product_key, merchant_id, platform, source_product_id, title,"
        " pivota_signature_id, gtin, canonical_url, source_ref, suppression_reason, suppressed_at, sync_status,"
        " content_key)"
        " VALUES (:k, :m, 'external_seed', :sp, 'Hydra Serum', :sig, :g, :u, :sr, :s, :sat, :st, :ck)",
        {"k": key, "m": merchant, "sp": source_pid or key, "sig": sig, "g": gtin, "u": url, "sr": source_ref,
         "s": suppressed, "sat": suppressed_at, "st": sync_status, "ck": content_key},
    )


async def _sku(db, product_key, merchant, variant, barcode, *, suppressed=None, sku_key=None):
    await db.execute(
        "INSERT INTO catalog_skus (sku_key, product_key, merchant_id, platform, source_product_id,"
        " source_variant_id, barcode, title, suppression_reason)"
        " VALUES (:sk, :p, :m, 'external_seed', :p, :v, :b, 'Default Title', :s)",
        {"sk": sku_key or f"{product_key}::v:{variant}", "p": product_key, "m": merchant, "v": variant, "b": barcode,
         "s": suppressed},
    )


async def _seed(db, seed_id, external_id, *, canonical=None, destination=URL, status="active", market="US"):
    await db.execute(
        "INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, canonical_url, status)"
        " VALUES (:i, :e, :mk, :d, :c, :s)",
        {"i": seed_id, "e": external_id, "mk": market, "d": destination, "c": canonical, "s": status},
    )


async def _gtin(db, *, scope=None, excluded=()):
    from services.offers_partner_input import decide, lookup_gtin

    identities, overflow = await lookup_gtin(db, "0" + EAN13, merchant_scope=scope, excluded_merchants=excluded)
    return await decide(identities, overflow=overflow)


async def _url(db, url=URL, *, scope=None, excluded=()):
    from services.offers_partner_input import decide, lookup_product_url, product_url_listing

    identities, overflow = await lookup_product_url(db, product_url_listing(url), merchant_scope=scope,
                                                    excluded_merchants=excluded)
    return await decide(identities, overflow=overflow)


# ── GTIN ───────────────────────────────────────────────────────────────────────────────────────


async def test_gtin_on_the_listing_and_on_a_raw_sku_barcode(db) -> None:
    await _product(db, "k1", "merch_one", SIG_A, gtin="0" + EAN13)
    out = await _gtin(db)
    assert (out.status, out.product_id, out.sku_id) == ("resolved", SIG_A, None)

    # A second listing carrying the same code as a RAW 13-digit SKU barcode: two products.
    await _product(db, "k2", "merch_two", SIG_B)
    await _sku(db, "k2", "merch_two", "v30", EAN13)
    out = await _gtin(db)
    assert out.status == "ambiguous" and out.candidates == 2

    # Scoped to a merchant: that merchant's listing, and its one variant.
    out = await _gtin(db, scope="merch_two")
    assert (out.status, out.product_id, out.sku_id) == ("resolved", SIG_B, "v30")
    # A test merchant's listing is neither matched nor counted.
    out = await _gtin(db, excluded=["merch_two"])
    assert (out.status, out.product_id) == ("resolved", SIG_A)


async def test_gtin_on_two_skus_of_one_listing_is_ambiguous_and_the_canonical_sku_names_no_variant(db) -> None:
    await _product(db, "k1", "merch_one", SIG_A, gtin="0" + EAN13)
    await _sku(db, "k1", "merch_one", "canonical", EAN13, sku_key="k1::canonical")
    await _sku(db, "k1", "merch_one", "v1", EAN13)
    out = await _gtin(db)
    assert (out.status, out.sku_id) == ("resolved", "v1")
    await _sku(db, "k1", "merch_one", "v2", "0" + EAN13)
    assert (await _gtin(db)).status == "ambiguous"


async def test_gtin_ignores_suppressed_not_live_rows_and_other_codes(db) -> None:
    await _product(db, "k1", "merch_one", SIG_A, gtin="0" + EAN13, suppressed="dup")
    await _product(db, "k2", "merch_one", SIG_B, gtin="0" + EAN13, suppressed_at=datetime(2026, 11, 1))
    await _product(db, "k3", "merch_one", SIG_C, gtin="0" + EAN13, sync_status="archived")
    await _product(db, "k4", "merch_one", "sig_" + "d" * 32)
    await _sku(db, "k4", "merch_one", "1", EAN13, suppressed="gone")
    await _product(db, "k5", "merch_one", "sig_" + "e" * 32, gtin="00" + UPCA)
    out = await _gtin(db)
    assert out.status == "unresolved" and out.candidates == 0


async def test_gtin_lookup_plans_on_the_barcode_indexes(db) -> None:
    from services.offers_partner_input import gtin_lookup_sql

    await db.execute("CREATE INDEX IF NOT EXISTS idx_catalog_skus_barcode ON catalog_skus (barcode) WHERE barcode IS NOT NULL")
    # One transaction pins one pooled connection, so the SET LOCAL applies to the EXPLAIN.
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        sql = gtin_lookup_sql(2, scoped=True)
        rows = await db.fetch_all("EXPLAIN " + sql, {"b0": "0" + EAN13, "b1": EAN13, "merchant_scope": "m",
                                                      "excluded_merchants": [""]})
    plan = "\n".join(str(r[0]) for r in rows)
    assert "idx_catalog_products_gtin" in plan and "idx_catalog_skus_barcode" in plan, plan


# ── product URL ────────────────────────────────────────────────────────────────────────────────


async def test_url_matches_catalog_listing_after_normalisation_only(db) -> None:
    await _product(db, "k1", "merch_one", SIG_A, url="https://WWW.shop.invalid/products/hydra_serum/?utm_source=feed")
    # Contain the asked host+path but are other products, or differ only where LIKE's `_` would have matched.
    await _product(db, "k2", "merch_one", SIG_B, url=URL + "-mini")
    await _product(db, "k3", "merch_one", SIG_C, url="https://shop.invalid/products/hydraXserum")
    await _product(db, "k5", "merch_one", "sig_" + "f" * 32, url=URL + "?size=mini")
    out = await _url(db)
    assert (out.status, out.product_id) == ("resolved", SIG_A)

    await _product(db, "k4", "merch_two", "sig_" + "d" * 32, url=URL + "#reviews")
    assert (await _url(db)).status == "ambiguous"
    out = await _url(db, scope="merch_two")
    assert (out.status, out.product_id) == ("resolved", "sig_" + "d" * 32)
    out = await _url(db, excluded=["merch_two"])
    assert (out.status, out.product_id) == ("resolved", SIG_A)


async def test_url_query_named_products_are_their_own_listings(db) -> None:
    base = "https://cafe.invalid/product/detail.html"
    await _product(db, "k1", "merch_one", SIG_A, url=f"{base}?product_no=12&cate_no=1")
    await _product(db, "k2", "merch_one", SIG_B, url=f"{base}?cate_no=1&product_no=13")
    out = await _url(db, f"{base}?product_no=13&cate_no=1&utm_source=partner")
    assert (out.status, out.product_id) == ("resolved", SIG_B)


async def test_url_seed_counts_as_its_mirror_listing_never_by_destination(db) -> None:
    await _seed(db, "seed_1", "ext_1", canonical=URL, destination="https://click.network.invalid/deeplink?id=1")
    await _product(db, "prod::external_seed::external_seed::ext_1", "external_seed", SIG_A, url=URL, source_ref="seed_1")
    out = await _url(db)
    assert (out.status, out.product_id) == ("resolved", SIG_A)

    # A legacy mirror row found by its source_product_id (no source_ref) is the same listing too.
    await _seed(db, "seed_2", "ext_2", canonical=URL + "/")
    await _product(db, "prod::external_seed::external_seed::ext_2", "external_seed", SIG_B, source_pid="ext_2")
    out = await _url(db)
    assert out.status == "ambiguous" and out.candidates == 2

    # Only the destination names this URL: never matched.
    await _seed(db, "seed_3", "ext_3", canonical=None, destination="https://shop.invalid/products/other")
    assert (await _url(db, "https://shop.invalid/products/other")).status == "unresolved"


async def test_url_unmirrored_seed_in_two_markets_is_one_product(db) -> None:
    await _seed(db, "seed_us", "ext_" + "1" * 24, canonical=URL + "/")
    await _seed(db, "seed_gb", "ext_" + "1" * 24, canonical=URL + "#x", market="GB")
    await _seed(db, "seed_p", "ext_" + "2" * 24, canonical=URL, status="paused")
    out = await _url(db)
    assert (out.status, out.product_id) == ("resolved", "ext_" + "1" * 24)
    assert (await _url(db, scope="merch_one")).status == "unresolved"


async def test_url_seed_mirrored_to_another_merchant_never_resolves_under_a_scope(db) -> None:
    """M2 on Postgres: under merchant X's scope, a seed mirrored to Y's listing names no X product."""
    await _seed(db, "seed_1", "ext_1", canonical=URL)
    await _product(db, "prod::y", "merch_y", SIG_B, source_ref="seed_1")
    assert (await _url(db, scope="merch_x")).status == "unresolved"
    out = await _url(db, scope="merch_y")
    assert (out.status, out.product_id) == ("resolved", SIG_B)


async def test_url_prefilter_escapes_like_wildcards(db) -> None:
    from services.offers_partner_input import catalog_url_prefilter_sql, url_prefilter_pattern

    await _product(db, "k1", "merch_one", SIG_A, url="https://shop.invalid/products/hydraXserum")
    rows = await db.fetch_all(
        catalog_url_prefilter_sql(scoped=False),
        {"url_like": url_prefilter_pattern("https://shop.invalid/products/hydra_serum"), "excluded_merchants": [""]},
    )
    assert rows == []


async def test_migration_306_builds_the_catalog_url_index_the_prefilter_plans_on(db) -> None:
    from services.offers_partner_input import SEED_URL_PREFILTER_SQL, catalog_url_prefilter_sql

    from db.sql_migrations import needs_autocommit

    assert needs_autocommit(_UP_306.read_text()) and needs_autocommit(_DOWN_306.read_text())
    await _apply(db, _UP_306)
    await _apply(db, _UP_306)  # idempotent
    rows = await db.fetch_all(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = :s AND indexname = 'idx_catalog_products_canonical_url_trgm'",
        {"s": _SCHEMA},
    )
    assert len(rows) == 1 and "gin" in rows[0][0].lower() and "lower(canonical_url)" in rows[0][0].lower()
    # prod's seed index, recorded in 270 (hand-applied), with its exact predicate.
    await db.execute("CREATE INDEX IF NOT EXISTS idx_eps_active_any_canonical_url_trgm ON external_product_seeds"
                     " USING gin (lower(canonical_url) gin_trgm_ops) WHERE (status = 'active'::text)")
    # On an empty table the status btree is as cheap as anything; prod's 26k active rows are not.
    await db.execute("DROP INDEX IF EXISTS idx_external_product_seeds_status")
    # Bitmap scans only (an ordered primary-key scan wins on an empty scratch table), on one pinned
    # connection (a transaction), so the SET LOCALs apply to the EXPLAINs.
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        await db.execute("SET LOCAL enable_indexscan = off")
        cat = await db.fetch_all("EXPLAIN " + catalog_url_prefilter_sql(scoped=True),
                                 {"url_like": "%shop.invalid/products/hydra\\_serum%", "excluded_merchants": [""],
                                  "merchant_scope": "m"})
        seed = await db.fetch_all("EXPLAIN " + SEED_URL_PREFILTER_SQL, {"url_like": "%shop.invalid/products/hydra\\_serum%"})
    assert "idx_catalog_products_canonical_url_trgm" in "\n".join(str(r[0]) for r in cat)
    assert "idx_eps_active_any_canonical_url_trgm" in "\n".join(str(r[0]) for r in seed)
    await _apply(db, _DOWN_306)
    rows = await db.fetch_all(
        "SELECT 1 FROM pg_indexes WHERE schemaname = :s AND indexname = 'idx_catalog_products_canonical_url_trgm'",
        {"s": _SCHEMA},
    )
    assert rows == []


# ── the bounded transaction ────────────────────────────────────────────────────────────────────


class _Recorder:
    """The scratch database, recording the server's statement_timeout as each lookup statement runs,
    and optionally making one statement slow ON THE SERVER."""

    def __init__(self, db, *, slow_sql: bool = False):
        self._db = db
        self.url = db.url
        self.timeouts = []
        self.slow_sql = slow_sql

    def transaction(self):
        return self._db.transaction()

    async def execute(self, query, values=None):
        return await self._db.execute(query, values)

    async def fetch_all(self, query, values=None):
        row = await self._db.fetch_one("SHOW statement_timeout")
        self.timeouts.append(row[0])
        if self.slow_sql:
            await self._db.fetch_all("SELECT pg_sleep(5)")
        return await self._db.fetch_all(query, values)


async def test_the_lookups_run_under_a_server_statement_timeout(db) -> None:
    from services.offers_partner_input import read_partner_input, resolve_subject

    await _product(db, "k1", "merch_one", SIG_A, url=URL)
    rec = _Recorder(db)
    out = await resolve_subject(rec, read_partner_input(product_url=URL), merchant_scope=None)
    assert out.status == "resolved"
    assert rec.timeouts and set(rec.timeouts) == {"1500ms"}
    # Outside the lookup's transaction the session's own setting is back.
    assert (await db.fetch_one("SHOW statement_timeout"))[0] != "1500ms"


async def test_postgres_itself_stops_a_slow_lookup_and_the_answer_is_unavailable(db, monkeypatch) -> None:
    import time

    from services import offers_partner_input as opi

    monkeypatch.setattr(opi, "LOOKUP_TIMEOUT_SECONDS", 30)  # so only the server can stop it
    rec = _Recorder(db, slow_sql=True)
    started = time.perf_counter()
    out = await opi.resolve_subject(rec, opi.read_partner_input(gtin=EAN13), merchant_scope=None)
    assert out.status == "unavailable"
    assert time.perf_counter() - started < 4


# ── a resolved group, answered by its keeper ───────────────────────────────────────────────────


async def _proposal(db, i, listing, keeper, *, ck=CK, status="applied"):
    await db.execute(
        "INSERT INTO identity_resolution_proposals (proposal_id, proposal_key, kind, strategy, resolver_version,"
        " content_key, subject_product_keys, keeper_product_key, member_fingerprint, status, evidence)"
        " VALUES (:id, :id, 'attach_membership', 'cross_merchant_same_size', 'test', :ck, :subjects, :keeper,"
        " 'fp', :status, cast(:ev AS jsonb))",
        {"id": f"irp_{i}", "ck": ck, "subjects": [listing, keeper], "keeper": keeper, "status": status,
         "ev": json.dumps({
             "listing_product_key": listing, "from_content_key": "ck_old", "proposer": "cross_merchant_same_size",
             "matcher_verdict": {
                 "strategy": "cross_merchant_same_size", "same_size": True, "rule_version": "m4-test", "tier": "T0b",
                 "size": {"value": 30, "unit": "ml", "pack": 1},
                 "matched_offers": [{"offer_id": f"of_{i}", "sku_key": f"{listing}::v::v1"}], "matched_seeds": [],
             },
         })},
    )


async def test_one_resolved_group_resolves_to_its_keeper_only_while_group_siblings_serving_is_on(db, monkeypatch) -> None:
    import routes.agent_shop_gateway as gateway
    from services.offers_partner_input import read_partner_input, resolve_subject

    await _product(db, "k_brand", "merch_brand", SIG_A, gtin="0" + EAN13, content_key=CK)
    await _product(db, "k_retail", "merch_retail", SIG_B, gtin="0" + EAN13, content_key=CK)
    partner = read_partner_input(gtin=EAN13)

    # No applied verdict: the shared content_key alone is no group.
    out = await resolve_subject(db, partner, merchant_scope=None, group_keeper=gateway._partner_input_group_keeper)
    assert out.status == "ambiguous"

    await _proposal(db, 1, "k_retail", "k_brand")
    out = await resolve_subject(db, partner, merchant_scope=None, group_keeper=gateway._partner_input_group_keeper)
    assert (out.status, out.product_id) == ("resolved", SIG_A)
    # Group-siblings serving off: the route supplies no group keeper, and two listings stay ambiguous.
    out = await resolve_subject(db, partner, merchant_scope=None, group_keeper=None)
    assert out.status == "ambiguous"

    # A third listing on the same key that no verdict joined: not every match is in the group.
    await _product(db, "k_other", "merch_other", SIG_C, gtin="0" + EAN13, content_key=CK)
    out = await resolve_subject(db, partner, merchant_scope=None, group_keeper=gateway._partner_input_group_keeper)
    assert out.status == "ambiguous"
