"""Offline, synthetic checkout and shipment snapshots. No production adapter or outbound requests."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
import pytest

from db import a2a_rail_ledger as rail, agent_purchase_ledger as purchases
from db.agenpaz_shipments import Journal, read_summary
from db.database import DATABASE_URL, IS_POSTGRES, database
from db.sql_migrations import split_parts
from services.payment_orchestration import order_tracking, purchase_view
from services.payment_orchestration.shipment_evidence import EvidenceError, Grant, Parcel

pytestmark = pytest.mark.skipif(
    not IS_POSTGRES or not any(m in urlsplit(DATABASE_URL).path for m in ("dialect_check", "_test", "test_")),
    reason="isolated test database only")
MIGRATIONS = Path(__file__).resolve().parents[1] / "db/migrations"
GRANT = Grant("test_adapter", "store.example", "merchant")
TIME = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
KEY = "synthetic-immutable-merchant-id"
MANIFEST = [("parcel-x", 1), ("parcel-y", 2)]


def migrate(conn, down=False):
    name = "down/337_agenpaz_shipments_down.sql" if down else "337_agenpaz_shipments.sql.disabled"
    [(_, mode, statements)] = split_parts((MIGRATIONS / name).read_text())
    assert mode == "transaction"
    with conn, conn.cursor() as cursor:
        for sql in statements:
            cursor.execute(sql)


@pytest.fixture
async def example():
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await rail.ensure_a2a_rail_schema()
    await purchases.ensure_agent_purchase_schema()
    purchase = await rail.create_purchase(
        agent_id="tracking_test", agent_user_ref_hash="a" * 64, merchant_domain="store.example",
        checkout_url="https://store.example/cart/1:3", currency="USD", our_price_minor=1000, quantity=3)
    ap = purchase["id"]
    await database.execute("""UPDATE a2a_rail_purchases SET state='completed', terminal_at=:at,
        checkout_task_id=:task, final_total_minor=3000, buyer_email=NULL, shipping_address=NULL
        WHERE id=:ap""", {"at": TIME - timedelta(days=5), "task": "task-" + ap, "ap": ap})
    pp = await purchases.ensure_a2a_parent(ap)
    conn = psycopg2.connect(DATABASE_URL)
    with conn, conn.cursor() as c:
        c.execute("SELECT to_regclass('public.agenpaz_shipment_bindings')")
        installed = c.fetchone()[0] is not None
    if not installed:
        migrate(conn)
    parent = await purchases.get_for_owner(pp, "tracking_test", "a" * 64)
    body, problem = await purchase_view.unified_purchase(parent, agent_id="tracking_test", agent_user_ref_hash="a"*64)
    assert not problem
    try:
        yield Journal(conn, GRANT), body, dict(purchase_id=pp, checkout_task="task-" + ap,
                                               external_key=KEY, parcels=MANIFEST)
    finally:
        with conn, conn.cursor() as c:
            c.execute("DELETE FROM public.agenpaz_tracking_outbox WHERE purchase_id=%s", (pp,))
            c.execute("DELETE FROM public.agenpaz_shipment_events WHERE purchase_id=%s", (pp,))
            c.execute("DELETE FROM public.agenpaz_shipment_bindings WHERE purchase_id=%s", (pp,))
        if not installed:
            migrate(conn, down=True)
        conn.close()
        await database.execute("DELETE FROM agent_purchases WHERE id=:pp", {"pp": pp})
        await database.execute("DELETE FROM a2a_rail_purchases WHERE id=:ap", {"ap": ap})
        if not was_connected:
            await database.disconnect()


def event(seq, first="shipped", second="shipped", **options):
    at = TIME + timedelta(minutes=seq)
    return dict(external_key=KEY, event_key=f"event-{seq}", seq=seq,
                parcels=[Parcel("parcel-y", second, at, "Northline", at.date() + timedelta(days=1)),
                         Parcel("parcel-x", first, at, "Northline")], **options)


async def test_bound_replay_restart_and_read(example, monkeypatch):
    worker, body, args = example
    worker.bind(**args)
    worker.bind(**args)
    worker.ingest(**event(2, "delivered", "in_transit", subscribed=True))
    assert worker.reconcile(KEY) == 1
    assert await read_summary(body, {GRANT}) is None
    worker.ingest(**event(1, backfill=True))
    current = await read_summary(body, {GRANT})
    assert current["delivery_summary"] == "partially_delivered"
    assert current["revision"] == 2 and current["confirmed_package_count"] == 2
    assert [p["status"] for p in current["packages"]] == ["delivered", "in_transit"]
    assert KEY not in str(current) and "parcel-" not in str(current)
    assert not await read_summary(body, set())
    assert not await read_summary({**body, "rail_purchase_id": "ap_" + "0"*24}, {GRANT})
    monkeypatch.setenv("AGENPAZ_ORDER_TRACKING_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_SHIPMENT_READ_ENABLED", "1")
    assert (await order_tracking.with_tracking(body))["tracking"]["coverage"] == "receipt_only"
    monkeypatch.setattr(order_tracking, "APPROVED_SOURCES", frozenset({GRANT}))
    assert (await order_tracking.with_tracking(body))["tracking"] == current
    conn = psycopg2.connect(DATABASE_URL)
    try:
        restarted = Journal(conn, GRANT)
        assert restarted.ingest(**event(2, "delivered", "in_transit", subscribed=True)) == "duplicate"
        assert restarted.reconcile(KEY) is None
        restarted.ingest(**event(3, "delivered", "delivered", subscribed=True))
        assert (await read_summary(body, {GRANT}))["delivery_summary"] == "delivered"
        assert restarted.ingest(**event(4, "in_transit", "shipped")) == "needs_correction"
        restarted.ingest(**event(5, "in_transit", "shipped", correction=True))
        assert (await read_summary(body, {GRANT}))["delivery_summary"] == "unknown"
        restarted.revoke(KEY)
        assert await read_summary(body, {GRANT}) is None
        with pytest.raises(EvidenceError):
            restarted.ingest(**event(5))
    finally:
        conn.close()
    revisions = await database.fetch_all(
        "SELECT revision FROM agenpaz_tracking_outbox WHERE purchase_id=:p", {"p": args["purchase_id"]})
    assert [r["revision"] for r in revisions] == [3]
    assert "tracking" not in body and body["state"] == "completed"
    with pytest.raises(psycopg2.Error, match="337 down refused"):
        migrate(worker.connection, down=True)


async def test_cross_order_and_conflicts(example):
    worker, body, args = example
    for changes in ({"checkout_task": "wrong-task"}, {"parcels": [("one", 1)]},
                    {"parcels": [("duplicate", 1), ("duplicate", 2)]}):
        with pytest.raises(EvidenceError):
            worker.bind(**{**args, **changes})
    with pytest.raises(EvidenceError):
        worker.ingest(**event(1))
    worker.bind(**args)
    for g in (Grant("another", GRANT.store_host, "merchant"), Grant(GRANT.authority, "other.example", "merchant"),
              Grant(GRANT.authority, GRANT.store_host, "carrier")):
        with pytest.raises(EvidenceError):
            Journal(worker.connection, g).ingest(**event(1))
    with pytest.raises(EvidenceError):
        worker.bind(**{**args, "external_key": "different"})
    with pytest.raises(EvidenceError):
        worker.ingest(**{**event(1), "external_key": "different"})
    worker.ingest(**event(1))
    with pytest.raises(EvidenceError):
        worker.ingest(**event(1, "delivered"))
    with pytest.raises(EvidenceError):
        worker.ingest(**{**event(2), "event_key": "event-1"})
    worker.ingest(**event(3, "delivered", "delivered"))
    stale = await read_summary(body, {GRANT})
    assert stale["freshness"] == "stale" and stale["delivery_summary"] == "shipped"
    assert "estimated_delivery_date" not in str(stale)
    worker.ingest(**event(2, "in_transit", "in_transit", backfill=True))
    assert (await read_summary(body, {GRANT}))["delivery_summary"] == "delivered"


async def test_buffered_conflict_keeps_valid_prefix_until_explicit_correction(example):
    worker, body, args = example
    worker.bind(**args)
    worker.ingest(**event(2, subscribed=True))
    assert worker.ingest(**event(1, "delivered", "delivered")) == "needs_correction"
    assert worker.reconcile(KEY) == 3
    stale = await read_summary(body, {GRANT})
    assert stale["delivery_summary"] == "delivered" and stale["freshness"] == "stale"
    assert worker.ingest(**event(3, "returned", "returned")) == "needs_correction"
    assert await read_summary(body, {GRANT}) == stale
    assert worker.ingest(**event(4, "in_transit", "in_transit", correction=True)) == "recorded"
    assert worker.reconcile(KEY) is None
    current = await read_summary(body, {GRANT})
    assert current["delivery_summary"] == "in_transit" and current["revision"] == 2
    assert current["freshness"] == "current"


async def test_gap_fill_does_not_subscribe_or_notify_a_buffered_snapshot(example):
    worker, body, args = example
    worker.bind(**args)
    worker.ingest(**event(2, "in_transit", "shipped", subscribed=False))
    worker.ingest(**event(1, subscribed=True))
    update = event(3, "delivered", "delivered", subscribed=True)
    worker.ingest(**update)
    worker.ingest(**{**update, "event_key": "refresh", "seq": 4})
    worker.ingest(**event(5, "returned", "returned", subscribed=True, backfill=True))
    revisions = await database.fetch_all(
        "SELECT revision FROM agenpaz_tracking_outbox WHERE purchase_id=:p", {"p": args["purchase_id"]})
    assert [r["revision"] for r in revisions] == [3]
    assert (await read_summary(body, {GRANT}))["revision"] == 4
