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
    for name, table in TABLES:
        ddl = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", (MIGRATIONS / name).read_text(), re.S)
        await database.execute(ddl.group(0).rstrip(";"))
    try:
        yield database, merchant
    finally:
        for _, table in TABLES:
            await database.execute(f"DELETE FROM {table} WHERE merchant_id = :m", {"m": merchant})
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
    from services.shopify_webhook_payload_rule import CATALOG_TOPICS, minimize_webhook_payload

    database, merchant = db
    body = json.dumps(_payload(topic)).encode()
    is_dup, _ = await _ingest(merchant, topic, body)
    assert is_dup is False
    row = await database.fetch_one(
        "SELECT payload_json, payload_sha256 FROM pcs_shopify_webhook_events WHERE merchant_id = :m", {"m": merchant}
    )
    assert _load(row["payload_json"]) == minimize_webhook_payload(topic, _payload(topic))
    assert row["payload_sha256"] == sha256_hex(body)
    if topic not in CATALOG_TOPICS:
        assert "jane" not in str(row["payload_json"])


async def test_the_fact_copy_carries_no_personal_data(db):
    """pcs_fact_ingest copies the stored payload into a second table."""
    from services.pcs_fact_ingest import backfill_shopify_webhook_events_to_facts

    database, merchant = db
    topics = [t for t in DOCUMENTED if not t.startswith(("products/", "inventory_levels/"))]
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


async def test_gdpr_scrub_reduces_an_old_row_to_the_same_rule(db):
    """A row written before the rule, holding the fields the old strip left behind."""
    import routes.webhook_routes as wr
    from services.shopify_webhook_payload_rule import minimize_webhook_payload

    database, merchant = db
    shop = f"{merchant.replace('_', '-')}.myshopify.com"
    old = _payload("orders/paid")
    for scrub in (
        lambda: wr._scrub_webhook_events_for_email(shop_domain=shop, customer_email="jane@example.com"),
        lambda: wr._scrub_webhook_events_for_shop(shop_domain=shop),
    ):
        await database.execute("DELETE FROM pcs_shopify_webhook_events WHERE merchant_id = :m", {"m": merchant})
        await database.execute(
            """
            INSERT INTO pcs_shopify_webhook_events
              (merchant_id, shop_domain, topic, idempotency_key, payload_json, payload_sha256, chain_hash)
            VALUES (:m, :s, 'orders/paid', 'k', CAST(:p AS jsonb), repeat('a', 64), repeat('b', 64))
            """,
            {"m": merchant, "s": shop, "p": json.dumps(old)},
        )
        assert await scrub() == 1
        row = await database.fetch_one(
            "SELECT payload_json FROM pcs_shopify_webhook_events WHERE merchant_id = :m", {"m": merchant}
        )
        assert _load(row["payload_json"]) == minimize_webhook_payload("orders/paid", old)
