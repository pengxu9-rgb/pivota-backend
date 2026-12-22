"""Against real Postgres: the Shopify product sync stamps merchant_stores.last_sync.

The automatic refresh reaches Shopify stores through sync_shopify_products_for_merchant, which saved the products but
never the store's date, so a store refreshed hours ago still read "last sync 68 d ago". Pinned here:
- a finished sync stamps the store it read, and no other store of the merchant;
- a sync that fails keeps the old date;
- a stamp that cannot be written does not fail the sync.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_x_test_dialect_check \\
        .venv/bin/python -m pytest tests/test_shopify_sync_records_last_sync_postgres.py
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
MERCHANT_ID = "merch_last_sync_pg"
READ_STORE = "store_last_sync_pg_read"
OTHER_STORE = "store_last_sync_pg_wix"
OLD = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)


def _assert_throwaway_database():
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to write test rows to {dbname!r}; throwaway only")


class _Product:
    product_id = "p1"

    def json(self) -> str:
        return json.dumps({"product_id": "p1", "title": "Product 1"})


@pytest.fixture
async def sync(monkeypatch):
    _assert_throwaway_database()
    import services.shopify_products_sync as module
    from db.database import database

    async def clean():
        await database.execute("DELETE FROM merchant_stores WHERE merchant_id = :m", {"m": MERCHANT_ID})

    async def token(**_kwargs):
        return "token", None

    async def fetch(**_kwargs):
        return [_Product()], None, None

    async def upsert(**_kwargs):
        return 1

    async def hydrate(**kwargs):
        return kwargs["product_payloads"]

    async def prune(**_kwargs):
        return 0

    # The store lookup and the stamp stay real; only Shopify and the product tables are faked.
    monkeypatch.setattr(module, "resolve_shopify_admin_access_token", token)
    monkeypatch.setattr(module, "fetch_merchant_products", fetch)
    monkeypatch.setattr(module, "upsert_product_cache", upsert)
    monkeypatch.setattr(module, "hydrate_product_payloads_from_attached_seed_runtime_evidence", hydrate)
    monkeypatch.setattr(module, "delete_missing_products_from_cache", prune)

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    created = False
    # The gate shares one database, and whichever file ran first shaped this table: add what is missing. Everything after
    # connect() is inside the try, since a connection left open here breaks every test file that runs later.
    try:
        created = (await database.fetch_one("SELECT to_regclass('merchant_stores') IS NULL AS missing"))["missing"]
        await database.execute("CREATE TABLE IF NOT EXISTS merchant_stores (store_id TEXT PRIMARY KEY)")
        for column in ("store_id TEXT", "merchant_id TEXT", "platform TEXT", "name TEXT", "domain TEXT", "api_key TEXT",
                       "status TEXT", "connected_at TIMESTAMPTZ", "last_sync TIMESTAMPTZ"):
            await database.execute(f"ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS {column}")
        await clean()
        for store_id, platform in ((READ_STORE, "shopify"), (OTHER_STORE, "wix")):
            await database.execute(
                """INSERT INTO merchant_stores (store_id, merchant_id, platform, name, domain, api_key, status, connected_at, last_sync)
                   VALUES (:s, :m, :p, :n, :d, 'key', 'active', :at, :at)""",
                {"s": store_id, "m": MERCHANT_ID, "p": platform, "n": store_id, "d": f"{store_id}.example.com", "at": OLD},
            )
        yield module, database
    finally:
        try:
            if created:
                await database.execute("DROP TABLE IF EXISTS merchant_stores")
            else:
                await clean()
        finally:
            if not was_connected:
                await database.disconnect()


async def _last_sync(database, store_id):
    value = (await database.fetch_one("SELECT last_sync FROM merchant_stores WHERE store_id = :s", {"s": store_id}))["last_sync"]
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_a_finished_sync_stamps_only_the_store_it_read(sync):
    module, database = sync
    summary = await module.sync_shopify_products_for_merchant(merchant_id=MERCHANT_ID, ingest_catalog=False)
    assert summary["productsUpserted"] == 1
    assert abs(datetime.now(timezone.utc) - await _last_sync(database, READ_STORE)) < timedelta(minutes=5)
    assert await _last_sync(database, OTHER_STORE) == OLD


@pytest.mark.asyncio
async def test_a_failed_sync_keeps_the_old_date(sync, monkeypatch):
    module, database = sync

    async def fails(**_kwargs):
        return [], None, "429 rate limit"

    monkeypatch.setattr(module, "fetch_merchant_products", fails)
    with pytest.raises(module.ShopifyProductsSyncRateLimitError):
        await module.sync_shopify_products_for_merchant(merchant_id=MERCHANT_ID, ingest_catalog=False)
    assert await _last_sync(database, READ_STORE) == OLD


@pytest.mark.asyncio
async def test_a_stamp_that_cannot_be_written_does_not_fail_the_sync(sync, monkeypatch):
    module, database = sync
    real = module.database

    class _NoWrites:
        fetch_one = staticmethod(real.fetch_one)

        @staticmethod
        async def execute(*_args, **_kwargs):
            raise RuntimeError("write refused")

    monkeypatch.setattr(module, "database", _NoWrites)
    summary = await module.sync_shopify_products_for_merchant(merchant_id=MERCHANT_ID, ingest_catalog=False)
    assert summary["productsUpserted"] == 1
    assert await _last_sync(database, READ_STORE) == OLD
