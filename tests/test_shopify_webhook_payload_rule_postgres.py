"""Storing a Shopify webhook on Postgres: the real ingest, the real readers, the real GDPR scrub.

The ingest SQL needs Postgres (jsonb cast, RETURNING, advisory lock), so the SQLite suite
checks the write through a capturing database and this file checks the stored row.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME for m in ("dialect_check", "_test", "test_")),
    reason="needs a throwaway Postgres DATABASE_URL",
)

from tests.shopify_webhook_documented_payloads import DOCUMENTED, build  # noqa: E402

MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
TABLES = (("032_pcs_v0_1.sql", "pcs_shopify_webhook_events"), ("034_pcs_reducer_v0_2.sql", "pcs_order_facts"))
SHOP = "teststore.myshopify.com"


@pytest.fixture
async def db():
    from db.database import database

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    merchant = f"merch_{uuid.uuid4().hex[:16]}"
    created = []  # the gate's database is shared: leave it with the tables it had
    for name, table in TABLES:
        if not await database.fetch_val("SELECT to_regclass(:t) IS NOT NULL", {"t": f"public.{table}"}):
            created.append(table)
        ddl = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", (MIGRATIONS / name).read_text(), re.S)
        await database.execute(ddl.group(0).rstrip(";"))
    try:
        yield database, merchant
    finally:
        for _, table in TABLES:
            await database.execute(f"DELETE FROM {table} WHERE merchant_id = :m", {"m": merchant})
        for table in created:
            await database.execute(f"DROP TABLE {table}")
        if not was_connected:
            await database.disconnect()


async def _ingest(merchant: str, topic: str, body: bytes):
    from services.shopify_webhook_ingest import ingest_shopify_webhook

    return await ingest_shopify_webhook(
        merchant_id=merchant, topic=topic, payload=body, shop_domain=SHOP,
        webhook_id=uuid.uuid4().hex, occurred_at=None, signature_verified=True,
    )


def _payload(topic: str) -> dict:
    payload = build(DOCUMENTED[topic])
    for key in ("email", "note", "phone"):
        payload[key] = "jane@example.com"
    return payload


def _load(value):
    return json.loads(value) if isinstance(value, str) else value


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
async def test_stored_row_is_the_reduced_copy(db, topic):
    from services.pcs_hash import sha256_hex
    from services.shopify_webhook_payload_rule import minimize_webhook_payload

    database, merchant = db
    body = json.dumps(_payload(topic)).encode()
    is_dup, _ = await _ingest(merchant, topic, body)
    assert is_dup is False
    row = await database.fetch_one(
        "SELECT payload_json, payload_sha256 FROM pcs_shopify_webhook_events WHERE merchant_id = :m", {"m": merchant}
    )
    assert _load(row["payload_json"]) == minimize_webhook_payload(topic, _payload(topic))
    assert row["payload_sha256"] == sha256_hex(body)
    assert "jane" not in str(row["payload_json"])


async def test_the_fact_copy_carries_no_personal_data(db):
    """pcs_fact_ingest copies the stored payload into a second table."""
    from services.pcs_fact_ingest import backfill_shopify_webhook_events_to_facts

    database, merchant = db
    topics = list(DOCUMENTED)
    for topic in topics:
        await _ingest(merchant, topic, json.dumps(_payload(topic)).encode())
    result = await backfill_shopify_webhook_events_to_facts(merchant_id=merchant)
    assert result.facts_inserted == len(topics)
    rows = await database.fetch_all("SELECT payload_json FROM pcs_order_facts WHERE merchant_id = :m", {"m": merchant})
    assert len(rows) == len(topics)
    for row in rows:
        assert "jane" not in str(row["payload_json"])


@pytest.mark.parametrize("topic", ["orders/paid", "fulfillments/update", "refunds/create", "disputes/create"])
async def test_sync_audit_still_finds_the_order(db, topic):
    from readiness import sync_audit

    database, merchant = db
    payload = _payload(topic)
    payload["id" if topic.startswith("orders/") else "order_id"] = 820982911946154508
    await _ingest(merchant, topic, json.dumps(payload).encode())
    sql = re.search(
        r'"""(\s+SELECT topic, webhook_id.*?)"""', Path(sync_audit.__file__).read_text(), re.S
    ).group(1)
    rows = await database.fetch_all(
        sql, {"merchant_id": merchant, "shopify_order_id": "820982911946154508", "limit": 5}
    )
    assert [r["topic"] for r in rows] == [topic]


OLD_ROWS = {
    "whole": _payload("orders/paid"),
    "already marked": {**_payload("orders/paid"), "pii_stripped": True},
    "unparsed": {"_raw": "contact jane@example.com"},
    "upper case": {"id": 5, "email": "JANE@Example.COM"},
}


@pytest.mark.parametrize("name", sorted(OLD_ROWS))
@pytest.mark.parametrize("by", ["email", "shop"])
async def test_gdpr_scrub_reduces_an_old_row_to_the_same_rule(db, name, by):
    import routes.webhook_routes as wr
    from services.shopify_webhook_payload_rule import minimize_webhook_payload

    database, merchant = db
    shop = f"{merchant.replace('_', '-')}.myshopify.com"
    await database.execute(
        """
        INSERT INTO pcs_shopify_webhook_events
          (merchant_id, shop_domain, topic, idempotency_key, payload_json, payload_sha256, chain_hash)
        VALUES (:m, :s, 'orders/paid', 'k', CAST(:p AS jsonb), repeat('a', 64), repeat('b', 64))
        """,
        {"m": merchant, "s": shop, "p": json.dumps(OLD_ROWS[name])},
    )
    if by == "email":
        count = await wr._scrub_webhook_events_for_email(shop_domain=shop, customer_email="Jane@example.com")
    else:
        count = await wr._scrub_webhook_events_for_shop(shop_domain=shop)
    assert count == 1
    row = await database.fetch_one(
        "SELECT payload_json, payload_sha256, chain_hash FROM pcs_shopify_webhook_events WHERE merchant_id = :m",
        {"m": merchant},
    )
    assert _load(row["payload_json"]) == minimize_webhook_payload("orders/paid", OLD_ROWS[name])
    assert "jane" not in str(row["payload_json"]).lower()
    assert (row["payload_sha256"], row["chain_hash"]) == ("a" * 64, "b" * 64)


async def test_two_bodies_without_a_webhook_id_are_two_rows(db):
    from services.shopify_webhook_ingest import ingest_shopify_webhook

    database, merchant = db
    duplicates = []
    for note in ("first", "second", "second"):
        is_dup, _ = await ingest_shopify_webhook(
            merchant_id=merchant, topic="orders/paid", payload=json.dumps({"id": 1, "note": note}).encode(),
            shop_domain=SHOP, webhook_id=None, occurred_at=None, signature_verified=True,
        )
        duplicates.append(is_dup)
    assert duplicates == [False, False, True]
    rows = await database.fetch_all(
        "SELECT payload_json FROM pcs_shopify_webhook_events WHERE merchant_id = :m", {"m": merchant}
    )
    assert [_load(r["payload_json"]) for r in rows] == [{"id": 1, "pii_stripped": True, "pii_rule": 2}] * 2


async def test_a_mixed_case_topic_is_reduced_by_its_own_rule(db):
    from services.shopify_webhook_payload_rule import minimize_webhook_payload

    database, merchant = db
    await _ingest(merchant, "Orders/Paid", json.dumps(_payload("orders/paid")).encode())
    row = await database.fetch_one(
        "SELECT topic, payload_json FROM pcs_shopify_webhook_events WHERE merchant_id = :m", {"m": merchant}
    )
    assert row["topic"] == "Orders/Paid"
    assert _load(row["payload_json"]) == minimize_webhook_payload("orders/paid", _payload("orders/paid"))


async def test_each_stored_row_links_to_the_one_before(db):
    database, merchant = db
    for topic in ("orders/paid", "products/update", "orders/cancelled"):
        await _ingest(merchant, topic, json.dumps(_payload(topic)).encode())
    rows = await database.fetch_all(
        "SELECT prev_chain_hash, chain_hash FROM pcs_shopify_webhook_events WHERE merchant_id = :m ORDER BY id",
        {"m": merchant},
    )
    assert [r["prev_chain_hash"] for r in rows] == [None, rows[0]["chain_hash"], rows[1]["chain_hash"]]
    assert len({r["chain_hash"] for r in rows}) == 3


async def test_the_catalog_sync_copy_is_reduced(db):
    """The second copy of a catalog body, written through the real recorder."""
    from db.catalog import catalog_sync_events
    from services.catalog_sync_service import record_catalog_sync_event
    from services.shopify_webhook_payload_rule import minimize_webhook_payload
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    database, merchant = db
    ddl = str(CreateTable(catalog_sync_events, if_not_exists=True).compile(dialect=postgresql.dialect()))
    existed = await database.fetch_val("SELECT to_regclass('public.catalog_sync_events') IS NOT NULL")
    await database.execute(ddl)
    body = {**_payload("products/update"), "id": 788032119674292922}
    try:
        await record_catalog_sync_event(
            merchant_id=merchant, connector="shopify", event_type="product_webhook", topic="products/update",
            payload_json=minimize_webhook_payload("products/update", body), source_ref=uuid.uuid4().hex,
        )
        row = await database.fetch_one(
            "SELECT payload_json FROM catalog_sync_events WHERE merchant_id = :m", {"m": merchant}
        )
        assert _load(row["payload_json"]) == {
            "id": 788032119674292922, "admin_graphql_api_id": body["admin_graphql_api_id"],
            "pii_stripped": True, "pii_rule": 2,
        }
    finally:
        await database.execute("DELETE FROM catalog_sync_events WHERE merchant_id = :m", {"m": merchant})
        if not existed:
            await database.execute("DROP TABLE catalog_sync_events")
