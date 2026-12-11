"""THE WOOCOMMERCE CHAIN WITH NOTHING STUBBED BETWEEN THE PROOF AND THE PURCHASE (review of 60a144686, F4).

A real proof row in the real table (db/woo_checkout_link_proofs.py) -> the real `fetch_proofs` -> the real
loader (routes/agent_commerce_woo_cart.py) over real catalog rows (built from the repo's own `metadata`)
and a real seed row (migration 044) -> the real A2A create route -> a 202 and a stored WooCommerce checkout
link. Every other Woo test stubs one of those; this one proves they fit together on the production dialect.

Only what the A2A create harness always stubs stays stubbed (tests/test_agent_commerce_purchase_create.py:
auth, the click write, the Reap hand-off, the Shopify loader and Tier B, which a Woo create never calls).

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_woo_cart_link_contract_postgres.py

THIS MODULE MUST NOT IMPORT `main`. It leaves every shared table as it found it.
"""

from __future__ import annotations

import json
import re
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_agent_commerce_purchase_create import (  # noqa: F401 - fixtures are found by name
    BASE, _db, _env, _no_network, body, client, stubs,
)

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"
HOST = "woo-contract.example"
EXT = "ext_woo_contract_0001"
PK = f"prod::external_seed::external_seed::{EXT}"
PLACEHOLDER = f"{PK}::canonical"
SEED = "epsv_woo_contract_0001"
BRAND = "Contract Linen"
WOO_ID = "4711"
_CATALOG = ("catalog_offers", "catalog_skus", "catalog_products")


def _seed_columns_from_044():
    """(name, nullable DDL) for each column of 044's CREATE TABLE external_product_seeds, with its DEFAULT
    kept and NOT NULL / PRIMARY KEY dropped (they cannot be added to a table that already has rows)."""
    sql = (_MIGRATIONS_DIR / "044_external_product_seeds.sql").read_text("utf-8")
    body = sql.split("CREATE TABLE IF NOT EXISTS external_product_seeds (", 1)[1].split(");", 1)[0]
    out = []
    for line in body.splitlines():
        m = re.match(r"\s*([a-z_]+)\s+(DOUBLE PRECISION|TIMESTAMPTZ|TEXT|JSONB)\b(.*?),?\s*$", line)
        if not m:
            continue
        default = re.search(r"DEFAULT\s+(.+?)$", m.group(3).replace("NOT NULL", "").replace("PRIMARY KEY", "").strip())
        out.append((m.group(1), m.group(2) + (f" DEFAULT {default.group(1)}" if default else "")))
    assert {"attached_variant_id", "status", "seed_data", "domain"} <= {n for n, _ in out}, out
    return out


@pytest.fixture
async def woo_world(_db, monkeypatch):
    """Real catalog tables, a real seed table, the real proof table; every row this writes is removed after."""
    import sqlalchemy

    import db.woo_checkout_link_proofs as woo_proofs
    import routes.agent_commerce_woo_cart as woo_cart
    from db.catalog import catalog_offers, catalog_products, catalog_skus
    from db.database import database, metadata
    from db.sql_migrations import split_statements
    from services.payment_orchestration import router as rail_router
    from services.seller_identity import resolve_seed_seller_identity

    engine = sqlalchemy.create_engine(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    metadata.create_all(engine, tables=[catalog_products, catalog_skus, catalog_offers], checkfirst=True)
    engine.dispose()
    had_seeds = await database.fetch_val("SELECT to_regclass('public.external_product_seeds') IS NOT NULL")
    added_columns = []
    if had_seeds:
        # Another Postgres test may leave a cut-down external_product_seeds behind (some create it as
        # `(id text)`). Give it 044's columns for this test only (nullable, with 044's defaults), and drop
        # exactly those afterwards, so the residue is returned as found.
        present = {r["column_name"] for r in await database.fetch_all(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'external_product_seeds'")}
        for name, ddl in _seed_columns_from_044():
            if name not in present:
                await database.execute(f"ALTER TABLE external_product_seeds ADD COLUMN {name} {ddl}")
                added_columns.append(name)
    else:
        for statement in split_statements((_MIGRATIONS_DIR / "044_external_product_seeds.sql").read_text("utf-8")):
            await database.execute(statement)
    await database.execute(f"DROP TABLE IF EXISTS {woo_proofs.TABLE}")
    woo_proofs._reset_for_tests()

    seller = resolve_seed_seller_identity(brand=BRAND, domain=HOST)["merchant_id"]
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{HOST}:US")
    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, HOST)
    try:
        await database.execute(
            "INSERT INTO catalog_products (product_key, merchant_id, platform, source_product_id, title, brand, "
            "category, product_type, source_domain, source_system, source_ref, seller_ref, seed_kind) VALUES "
            "(:pk, :m, 'external_seed', :ext, 'Linen Tote', :brand, 'bags', 'Tote', :d, "
            "'external_product_seeds_mirror_v1', :seed, NULL, NULL)",
            {"pk": PK, "m": seller, "ext": EXT, "brand": BRAND, "d": HOST, "seed": SEED})
        await database.execute(
            "INSERT INTO catalog_skus (sku_key, product_key, merchant_id, platform, source_product_id, "
            "source_variant_id, title, currency) VALUES (:sk, :pk, :m, 'external_seed', :ext, :pk, 'Linen Tote', 'USD')",
            {"sk": PLACEHOLDER, "pk": PK, "m": seller, "ext": EXT})
        await database.execute(
            "INSERT INTO catalog_offers (offer_id, sku_key, product_key, merchant_id, currency, "
            "merchant_effective_price, availability) VALUES ('off_woo_contract', :sk, :pk, :m, 'USD', 20.75, 'in_stock')",
            {"sk": PLACEHOLDER, "pk": PK, "m": seller})
        await database.execute(
            "INSERT INTO external_product_seeds (id, market, destination_url, domain, attached_product_key, "
            "attached_variant_id, seed_data) VALUES (:id, 'US', :url, :d, :pk, NULL, CAST(:sd AS JSONB))",
            {"id": SEED, "url": f"https://{HOST}/product/linen-tote/", "d": HOST, "pk": PK,
             "sd": json.dumps({"snapshot": {"brand": BRAND, "title": "Linen Tote"}})})
        yield {"seller": seller, "proofs": woo_proofs, "database": database}
    finally:
        await database.execute("DELETE FROM external_product_seeds WHERE id = :id", {"id": SEED})
        if not had_seeds:
            await database.execute("DROP TABLE IF EXISTS external_product_seeds")
        for name in added_columns:
            await database.execute(f"ALTER TABLE external_product_seeds DROP COLUMN IF EXISTS {name}")
        for table in _CATALOG:
            await database.execute(f"DELETE FROM {table} WHERE product_key = :pk", {"pk": PK})
        await database.execute(f"DROP TABLE IF EXISTS {woo_proofs.TABLE}")
        woo_proofs._reset_for_tests()


async def _write_proof(world, **over):
    assert await world["proofs"].ensure_table()
    row = {"pk": PK, "sk": PLACEHOLDER, "host": HOST, "id": WOO_ID, "type": "simple", "verdict": "ELIGIBLE",
           "price": 2075, "ccy": "USD", "card": True,
           "checked": datetime.now(timezone.utc) - timedelta(hours=2), **over}
    await world["database"].execute(
        "INSERT INTO woo_checkout_link_proofs (product_key, sku_key, shop_host, woo_product_id, product_type, "
        "verdict, price_minor, currency, card_available, checked_at) VALUES "
        "(:pk, :sk, :host, :id, :type, :verdict, :price, :ccy, :card, :checked)", row)


def _contract_body(**over):
    return body(**{"merchant_domain": HOST, "product_key": PK, "expected_unit_price_minor": 2075, **over})


async def test_a_real_proof_opens_a_real_woocommerce_purchase(client, stubs, woo_world):
    import db.a2a_rail_ledger as a2a_ledger

    await _write_proof(woo_world)
    resp = await client.post(BASE, _contract_body())
    assert resp.status_code == 202, resp.text
    row = await a2a_ledger.get_purchase_internal(resp.json()["purchase_id"])
    assert (row["merchant_domain"], row["our_price_minor"], row["currency"], row["product_name"]) == (
        HOST, 2075, "USD", "Linen Tote")
    url = urlsplit(row["checkout_url"])
    [click] = stubs.clicks
    assert (url.hostname, url.path, parse_qs(url.query)["products"]) == (HOST, "/checkout-link/", [f"{WOO_ID}:1"])
    assert parse_qs(url.query)["utm_content"] == [click.click_id]
    assert (click.merchant_id, click.context["variant_key"], click.context["platform"]) == (
        woo_world["seller"], PLACEHOLDER, "woocommerce")
    assert stubs.catalog == []  # the Shopify loader was never read


@pytest.mark.parametrize("over,reason", [
    ({"checked": datetime.now(timezone.utc) - timedelta(hours=49)}, "row_variant_unverified"),
    ({"verdict": "PRICE_DRIFT"}, "row_variant_unverified"),
    ({"type": "variation"}, "row_variant_unverified"),
    ({"price": 2199}, "row_price_ambiguous"),
], ids=["stale", "not-eligible", "variation-on-placeholder", "store-price-differs"])
async def test_a_real_proof_that_does_not_hold_refuses_and_writes_nothing(client, stubs, woo_world, over, reason):
    await _write_proof(woo_world, **over)
    resp = await client.post(BASE, _contract_body())
    doc = resp.json()
    got = doc["detail"]["error"] if isinstance(doc.get("detail"), dict) else doc.get("error")
    assert got == reason and stubs.clicks == []
    assert await woo_world["database"].fetch_val("SELECT count(*) FROM a2a_rail_purchases") == 0


async def test_no_proof_table_row_refuses(client, stubs, woo_world):
    resp = await client.post(BASE, _contract_body())
    assert "row_variant_unverified" in resp.text and stubs.clicks == []
