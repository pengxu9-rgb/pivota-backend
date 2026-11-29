"""P5 on the production dialect: the partner-input lookups' SQL (services/offers_partner_input).

tests/test_offers_resolve_partner_input.py answers these statements from a fake. This file EXECUTES
them: the GTIN UNION of two IN-lists with a repeated named bind list and an optional merchant scope,
the URL prefilters' `LOWER(...) LIKE :p ESCAPE '\\'`, and the seed mirror join's `= ANY(:list)` with
its "" padding -- then the Python side decides on equality after normalisation.

    DATABASE_URL=postgresql://localhost:5432/<scratch>_dialect_check \\
        .venv/bin/python -m pytest tests/test_offers_resolve_partner_input_postgres.py

ISOLATION as in test_intake_identity_barcode_lookup_postgres.py: a per-process scratch schema reached
through connections whose search_path is that schema alone, dropped at teardown. Tables: the model's
own DDL (catalog_products, catalog_skus) and migration 044 (external_product_seeds).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_MIGRATIONS = Path(__file__).resolve().parent.parent / "db/migrations"
_SCHEMA = f"offers_partner_input_test_{os.getpid()}"

SIG_A = "sig_" + "a" * 32
SIG_B = "sig_" + "b" * 32
SIG_C = "sig_" + "c" * 32
EAN13 = "4006381333931"
UPCA = "036000291452"
URL = "https://shop.invalid/products/hydra_serum"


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
    scoped = databases.Database(_async_url(), server_settings={"search_path": _SCHEMA})
    await scoped.connect()
    try:
        for table in (catalog_products, catalog_skus):
            await scoped.execute(str(CreateTable(table).compile(dialect=postgresql.dialect())))
        await _apply(scoped, _MIGRATIONS / "044_external_product_seeds.sql")
        await _apply(scoped, _MIGRATIONS / "178_catalog_products_gtin.sql")
        yield scoped
    finally:
        await scoped.disconnect()
        await admin.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
        await admin.disconnect()


async def _product(db, key, merchant, sig, *, gtin=None, url=None, source_ref=None, source_pid=None, suppressed=None):
    await db.execute(
        "INSERT INTO catalog_products (product_key, merchant_id, platform, source_product_id, title,"
        " pivota_signature_id, gtin, canonical_url, source_ref, suppression_reason)"
        " VALUES (:k, :m, 'external_seed', :sp, 'Hydra Serum', :sig, :g, :u, :sr, :s)",
        {"k": key, "m": merchant, "sp": source_pid or key, "sig": sig, "g": gtin, "u": url, "sr": source_ref,
         "s": suppressed},
    )


async def _sku(db, product_key, merchant, variant, barcode, *, suppressed=None):
    await db.execute(
        "INSERT INTO catalog_skus (sku_key, product_key, merchant_id, platform, source_product_id,"
        " source_variant_id, barcode, title, suppression_reason)"
        " VALUES (:sk, :p, :m, 'external_seed', :p, :v, :b, 'Default Title', :s)",
        {"sk": f"{product_key}::v:{variant}", "p": product_key, "m": merchant, "v": variant, "b": barcode,
         "s": suppressed},
    )


async def _seed(db, seed_id, external_id, *, canonical=None, destination=URL, status="active"):
    await db.execute(
        "INSERT INTO external_product_seeds (id, external_product_id, market, destination_url, canonical_url, status)"
        " VALUES (:i, :e, 'US', :d, :c, :s)",
        {"i": seed_id, "e": external_id, "d": destination, "c": canonical, "s": status},
    )


# ── GTIN ───────────────────────────────────────────────────────────────────────────────────────


async def test_gtin_matches_product_gtin14_and_raw_sku_barcode(db) -> None:
    from services.offers_partner_input import lookup_gtin

    await _product(db, "k1", "merch_one", SIG_A, gtin="0" + EAN13)
    out = await lookup_gtin(db, "0" + EAN13, merchant_scope=None)
    assert (out.status, out.product_id) == ("resolved", SIG_A)

    # A second listing carrying the same code as a RAW 13-digit SKU barcode: two products.
    await _product(db, "k2", "merch_two", SIG_B)
    await _sku(db, "k2", "merch_two", "1", EAN13)
    await _sku(db, "k2", "merch_two", "2", EAN13)  # one listing, however many SKUs carry it
    out = await lookup_gtin(db, "0" + EAN13, merchant_scope=None)
    assert out.status == "ambiguous" and out.candidates == 2

    # Scoped to a merchant: that merchant's listing only.
    out = await lookup_gtin(db, "0" + EAN13, merchant_scope="merch_two")
    assert (out.status, out.product_id) == ("resolved", SIG_B)


async def test_gtin_ignores_suppressed_rows_and_other_codes(db) -> None:
    from services.offers_partner_input import lookup_gtin

    await _product(db, "k1", "merch_one", SIG_A, gtin="0" + EAN13, suppressed="dup")
    await _product(db, "k2", "merch_one", SIG_B)
    await _sku(db, "k2", "merch_one", "1", EAN13, suppressed="gone")
    await _product(db, "k3", "merch_one", SIG_C, gtin="00" + UPCA)
    await _sku(db, "k3", "merch_one", "1", "4006381333938")  # a different code (bad check digit, stored as given)
    out = await lookup_gtin(db, "0" + EAN13, merchant_scope=None)
    assert out.status == "unresolved" and out.candidates == 0

    out = await lookup_gtin(db, "00" + UPCA, merchant_scope=None)
    assert (out.status, out.product_id) == ("resolved", SIG_C)


async def test_gtin_lookup_plans_on_the_barcode_indexes(db) -> None:
    from services.offers_partner_input import gtin_lookup_sql

    await db.execute("CREATE INDEX IF NOT EXISTS idx_catalog_skus_barcode ON catalog_skus (barcode) WHERE barcode IS NOT NULL")
    await db.execute("SET enable_seqscan = off")
    try:
        sql = gtin_lookup_sql(2, scoped=True)
        rows = await db.fetch_all("EXPLAIN " + sql, {"b0": "0" + EAN13, "b1": EAN13, "merchant_scope": "m"})
    finally:
        await db.execute("SET enable_seqscan = on")
    plan = "\n".join(str(r[0]) for r in rows)
    assert "idx_catalog_products_gtin" in plan and "idx_catalog_skus_barcode" in plan, plan


# ── product URL ────────────────────────────────────────────────────────────────────────────────


async def test_url_matches_catalog_listing_after_normalisation_only(db) -> None:
    from services.offers_partner_input import lookup_product_url, normalize_product_url

    asked = normalize_product_url(URL)
    await _product(db, "k1", "merch_one", SIG_A, url="https://WWW.shop.invalid/products/hydra_serum/?utm_source=feed")
    # Contain the asked host+path but are other products, or differ only where LIKE's `_` would have matched.
    await _product(db, "k2", "merch_one", SIG_B, url=URL + "-mini")
    await _product(db, "k3", "merch_one", SIG_C, url="https://shop.invalid/products/hydraXserum")
    out = await lookup_product_url(db, asked, merchant_scope=None)
    assert (out.status, out.product_id) == ("resolved", SIG_A)

    await _product(db, "k4", "merch_two", "sig_" + "d" * 32, url=URL + "#reviews")
    out = await lookup_product_url(db, asked, merchant_scope=None)
    assert out.status == "ambiguous"
    out = await lookup_product_url(db, asked, merchant_scope="merch_two")
    assert (out.status, out.product_id) == ("resolved", "sig_" + "d" * 32)


async def test_url_seed_counts_as_its_mirror_listing(db) -> None:
    from services.offers_partner_input import lookup_product_url, normalize_product_url

    asked = normalize_product_url(URL)
    await _seed(db, "seed_1", "ext_1", canonical=URL, destination=URL + "?aff=partner")
    await _product(db, "prod::external_seed::external_seed::ext_1", "external_seed", SIG_A, url=URL, source_ref="seed_1")
    out = await lookup_product_url(db, asked, merchant_scope=None)
    assert (out.status, out.product_id) == ("resolved", SIG_A)

    # A legacy mirror row found by its source_product_id (no source_ref) is the same listing too.
    await _seed(db, "seed_2", "ext_2", canonical=None, destination=URL)
    await _product(db, "prod::external_seed::external_seed::ext_2", "external_seed", SIG_B, source_pid="ext_2")
    out = await lookup_product_url(db, asked, merchant_scope=None)
    assert out.status == "ambiguous" and out.candidates == 2


async def test_url_unmirrored_seed_and_inactive_seed(db) -> None:
    from services.offers_partner_input import lookup_product_url, normalize_product_url

    asked = normalize_product_url(URL)
    await _seed(db, "seed_1", "ext_" + "1" * 24, canonical=None, destination=URL + "/")
    await _seed(db, "seed_2", "ext_" + "2" * 24, canonical=URL, destination=URL, status="paused")
    out = await lookup_product_url(db, asked, merchant_scope=None)
    assert (out.status, out.product_id) == ("resolved", "ext_" + "1" * 24)
    out = await lookup_product_url(db, asked, merchant_scope="merch_one")
    assert out.status == "unresolved"


async def test_url_prefilter_escapes_like_wildcards(db) -> None:
    from services.offers_partner_input import catalog_url_prefilter_sql, url_prefilter_pattern

    await _product(db, "k1", "merch_one", SIG_A, url="https://shop.invalid/products/hydraXserum")
    rows = await db.fetch_all(
        catalog_url_prefilter_sql(scoped=False), {"url_like": url_prefilter_pattern("https://shop.invalid/products/hydra_serum")}
    )
    assert rows == []
