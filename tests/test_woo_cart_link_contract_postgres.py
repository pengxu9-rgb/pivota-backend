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


#: Where a seeds table another test left behind waits while this test runs on 044's real table.
_SEEDS_ASIDE = "external_product_seeds__woo_contract_aside"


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
    # Other Postgres tests in the shard leave their own cut-down external_product_seeds behind, in
    # many shapes (`(id text)`, seed_data TEXT, an INTEGER id ...). Patching one shape fixes none of the
    # others, so any table found is set aside under another name, this test runs on 044's real table,
    # and the one found is put back afterwards.
    await database.execute(f"DROP TABLE IF EXISTS {_SEEDS_ASIDE}")
    set_aside = await database.fetch_val("SELECT to_regclass('public.external_product_seeds') IS NOT NULL")
    if set_aside:
        await database.execute(f"ALTER TABLE external_product_seeds RENAME TO {_SEEDS_ASIDE}")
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
        await database.execute("DROP TABLE IF EXISTS external_product_seeds")
        if set_aside:
            await database.execute(f"ALTER TABLE {_SEEDS_ASIDE} RENAME TO external_product_seeds")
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
    ({"price": 2076}, "row_price_ambiguous"),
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


VARIATION = f"{PK}::v:4799"


async def _variation_sku(world):
    db = world["database"]
    await db.execute(
        "INSERT INTO catalog_skus (sku_key, product_key, merchant_id, platform, source_product_id, "
        "source_variant_id, title, currency) VALUES (:sk, :pk, :m, 'external_seed', :ext, '4799', 'Blue', 'USD')",
        {"sk": VARIATION, "pk": PK, "m": world["seller"], "ext": EXT})
    await db.execute(
        "INSERT INTO catalog_offers (offer_id, sku_key, product_key, merchant_id, currency, "
        "merchant_effective_price, availability) VALUES ('off_woo_contract_v', :sk, :pk, :m, 'USD', 20.75, 'in_stock')",
        {"sk": VARIATION, "pk": PK, "m": world["seller"]})
    await _write_proof(world, sk=VARIATION, id="4799", type="variation")


async def test_a_real_variation_proof_buys_the_variation_the_buyer_selected(client, stubs, woo_world):
    """L2 (review of 3d7a6014): a variation proof on a real sku, the buyer's variant_id its store id -> 202."""
    import db.a2a_rail_ledger as a2a_ledger

    await _variation_sku(woo_world)
    resp = await client.post(BASE, _contract_body(variant_id="4799"))
    assert resp.status_code == 202, resp.text
    row = await a2a_ledger.get_purchase_internal(resp.json()["purchase_id"])
    assert parse_qs(urlsplit(row["checkout_url"]).query)["products"] == ["4799:1"]
    [click] = stubs.clicks
    assert click.context["variant_key"] == VARIATION


async def test_a_real_variation_proof_nobody_selected_buys_nothing(client, stubs, woo_world):
    await _variation_sku(woo_world)
    resp = await client.post(BASE, _contract_body())
    assert "row_variant_unverified" in resp.text and stubs.clicks == []
    assert await woo_world["database"].fetch_val("SELECT count(*) FROM a2a_rail_purchases") == 0


async def test_a_real_simple_and_variation_proof_of_one_product_buy_nothing(client, stubs, woo_world):
    """L1 on the real chain: the simple proof on the placeholder and a variation proof disagree."""
    await _variation_sku(woo_world)
    await _write_proof(woo_world)
    for extra in ({}, {"variant_id": "4799"}, {"variant_id": WOO_ID}):
        resp = await client.post(BASE, _contract_body(**extra))
        assert "row_variant_ambiguous" in resp.text, (extra, resp.text)
    assert stubs.clicks == []
