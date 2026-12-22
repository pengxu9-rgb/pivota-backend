"""Real SQLite or Postgres queries against temporary tables with synthetic rows only."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from db.database import database
from jobs import offer_receipts as job
from services import offer_payments as facts

PID = "ap_" + "a" * 24
OTHER = "ap_" + "b" * 24
AGENT = "offer_agent"
NOW = datetime.now(timezone.utc) - timedelta(hours=3)
WINDOW = AGENT, NOW - timedelta(days=1), NOW + timedelta(days=1)
SHOP = "seller.myshopify.com"
DOMAIN = "seller.example"
CART = "https://seller.example/cart/422:2?attributes[pivota_click_id]=clk_offer&country=US"
ITEM = dict(source="webhook", order_number="1001", product_id="321", variant_id="422",
            quantity=2, unit_minor=2000, total_minor=4567)
META = dict(converting_shop_domain=SHOP, shopify_paid_item_v1=ITEM,
            click_matched=True, click_id="clk_offer")


@pytest.fixture
async def store(monkeypatch):
    monkeypatch.setenv("OFFER_TRACE_ENABLED", "1")
    # When the companion paid-item projection is absent from this branch, isolate its store gate.
    try:
        from services.purchase_item_evidence import enabled_for
    except ModuleNotFoundError as exc:
        if exc.name != "services.purchase_item_evidence":
            raise
        monkeypatch.setitem(sys.modules, "services.purchase_item_evidence", SimpleNamespace(
            enabled_for=lambda seller, domain: seller == "merchant" and domain == SHOP))
    else:
        monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_ENABLED", "1")
        monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_STORES", "merchant=" + SHOP)
        assert enabled_for("merchant", SHOP)
    connected = database.is_connected
    if not connected:
        await database.connect()
    try:
        async with database.transaction(force_rollback=True):
            migration = (Path(__file__).parents[1] / "db/migrations/320_offer_trace.sql").read_text()
            for stmt in migration.split(";"):
                if "CREATE TABLE IF NOT EXISTS" in stmt:
                    await database.execute(stmt.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
            for name, columns in {
                "a2a_rail_purchases": """id text,agent_id text,agent_user_ref_hash text,state text,
                    merchant_domain text,product_key text,quantity int,currency text,our_price_minor bigint,
                    quoted_total_minor bigint,final_total_minor bigint,merchant_order_id text,
                    checkout_url text,pending_write text,last_error_code text""",
                "agent_purchases": "id text,agent_id text,agent_user_ref_hash text,rail text,rail_purchase_id text",
                "surface_click_events": """destination_url text,agent_id text,surface text,issued_at timestamptz,
                    dest_domain text,click_id text,merchant_id text,context text""",
                "merchant_onboarding": "merchant_id text,is_test boolean",
                "commerce_attribution_edges": """click_id text,agent_id text,merchant_id text,source text,
                    surface text,currency text,state text,metadata text,external_order_id text,converted_at timestamptz,
                    gross_attributed_gmv_cents bigint,refund_count int,refunded_amount numeric,
                    refund_amount_cents bigint,dispute_amount_cents bigint""",
            }.items():
                await database.execute(f"CREATE TEMP TABLE {name} ({columns})")
            await database.execute("""INSERT INTO offer_intents
                (channel,agent_id,owner_hash,request_id,entry_mode,identity_basis,is_test)
                VALUES ('agent',:agent,'owner','request','external_link','agent_asserted',FALSE)""", {"agent": AGENT})
            await database.execute("""INSERT INTO offer_checkout_bindings
                (channel,agent_id,owner_hash,request_id,action_id,snapshot_id,rail,rail_purchase_id,merchant_domain,
                 product_key,variant_id,platform,market,quantity,unit_minor,currency,route_decision,created_at)
                VALUES ('agent',:agent,'owner','request','buy','snapshot','a2a',:id,:domain,
                        'shopify_live:v1:321','422','shopify','US',2,2000,'USD','{}',:created)""",
                dict(agent=AGENT, id=PID, domain=DOMAIN, created=NOW))
            await database.execute("""INSERT INTO a2a_rail_purchases VALUES
                (:pid,:agent,'owner','completed',:domain,'shopify_live:v1:321',2,'USD',2000,
                 4700,4567,'#1001',:cart,NULL,NULL)""", dict(pid=PID, agent=AGENT, domain=DOMAIN, cart=CART))
            await database.execute("""INSERT INTO agent_purchases VALUES ('pp_example',:agent,'owner','a2a',:pid)""",
                                   dict(agent=AGENT, pid=PID))
            context = dict(rail="a2a", seller_ref="merchant", product_key="shopify_live:v1:321", item_source="cart_link")
            await database.execute("""INSERT INTO surface_click_events VALUES
                (:cart,:agent,'a2a_cart_link',CURRENT_TIMESTAMP,:domain,'clk_offer','merchant',:context)""",
                dict(cart=CART, agent=AGENT, domain=DOMAIN, context=json.dumps(context)))
            await database.execute("INSERT INTO merchant_onboarding VALUES ('merchant',FALSE)")
            await database.execute("""INSERT INTO commerce_attribution_edges VALUES
                ('clk_offer',:agent,'merchant','external_redirect','a2a_cart_link','USD','converted',
                :meta,'701',:converted,4567,0,0,0,0)""",
                dict(agent=AGENT, meta=json.dumps(META), converted=NOW + timedelta(minutes=1)))
            yield database
    finally:
        if not connected:
            await database.disconnect()


async def _dispatch():
    await facts.observe("a2a", PID, "dispatched", occurred_at=NOW)


async def _rows():
    return [dict(r) for r in await database.fetch_all("SELECT * FROM offer_payment_facts ORDER BY fact")]


async def test_worker_cannot_assert_paid_or_attach_to_unbound_or_disabled(store, monkeypatch):
    await facts.observe("a2a", OTHER, "dispatched")
    await facts.observe("a2a", PID, "paid")
    await facts.observe("a2a", PID, "receipt_matched")
    monkeypatch.delenv("OFFER_TRACE_ENABLED")
    await _dispatch()
    assert await job.reconcile_receipts(*WINDOW) == {"skipped": "disabled"}
    assert await _rows() == []


async def test_receipt_replay_late_arrival_and_net_adjustments(store):
    await _dispatch()
    await _dispatch()
    assert await job.reconcile_receipts(*WINDOW) == {"receipt_matched": 1}
    for _ in range(2):
        await store.execute("""UPDATE commerce_attribution_edges SET refund_count=1, refunded_amount=8.00,
                                   refund_amount_cents=800,dispute_amount_cents=0""")
        assert await job.reconcile_receipts(*WINDOW) == {"receipt_matched": 1}
    rows = await _rows()
    assert [r["fact"] for r in rows] == ["dispatched", "paid", "receipt_matched"]
    assert rows[1]["receipt_key"] == rows[2]["receipt_key"] and len(rows[1]["receipt_key"]) == 64
    assert job._moment(rows[1]["occurred_at"]) == NOW + timedelta(minutes=1)
    assert rows[1]["amount_minor"] == 4567
    assert all(value not in str(rows) for value in (DOMAIN, "owner", "clk_offer", SHOP))
    refunds = await store.fetch_all("SELECT refunded_minor FROM offer_payment_adjustments")
    assert [r["refunded_minor"] for r in refunds] == [800]


async def test_a_held_order_a_person_completed_is_matched_like_any_other(store):
    await _dispatch()
    await store.execute("UPDATE a2a_rail_purchases SET last_error_code='operator_confirmed_paid'")
    assert await job.reconcile_receipts(*WINDOW) == {"receipt_matched": 1}
    assert [r["fact"] for r in await _rows()] == ["dispatched", "paid", "receipt_matched"]


@pytest.mark.parametrize("change", [
    {"variant_id": "423"}, {"quantity": 1}, {"unit_minor": 1999}, {"product_id": "123"},
])
async def test_wrong_offer_never_converts_even_if_paid(store, change):
    await _dispatch()
    await store.execute("UPDATE commerce_attribution_edges SET metadata=:meta",
                        dict(meta=json.dumps(dict(META, shopify_paid_item_v1=dict(ITEM, **change)))))
    assert await job.reconcile_receipts(*WINDOW) == {"paid_line_mismatch": 1}
    assert [r["fact"] for r in await _rows()] == ["dispatched", "paid"]


@pytest.mark.parametrize("change", [
    "UPDATE agent_purchases SET agent_user_ref_hash='other'",
    "UPDATE a2a_rail_purchases SET agent_id='other'",
    "UPDATE offer_checkout_bindings SET variant_id='999'",
    "UPDATE merchant_onboarding SET is_test=TRUE",
    "UPDATE offer_intents SET is_test=TRUE",
    "UPDATE commerce_attribution_edges SET currency='CAD'",
    "UPDATE commerce_attribution_edges SET gross_attributed_gmv_cents=4500",
    "UPDATE commerce_attribution_edges SET metadata='{}'",
    "UPDATE commerce_attribution_edges SET agent_id='other'",
    "INSERT INTO commerce_attribution_edges SELECT * FROM commerce_attribution_edges",
    "UPDATE a2a_rail_purchases SET merchant_order_id='1002'",
    "UPDATE a2a_rail_purchases SET last_error_code='checkout_item_price_mismatch'",
])
async def test_evidence_scope_and_ambiguity(store, change):
    await _dispatch()
    await store.execute(change)
    await job.reconcile_receipts(*WINDOW)
    assert [r["fact"] for r in await _rows()] == ["dispatched"]


async def test_duplicate_order_cannot_credit_another_purchase(store):
    await _dispatch()
    await job.reconcile_receipts(*WINDOW)
    await store.execute("""INSERT INTO offer_checkout_bindings
        SELECT channel,agent_id,owner_hash,request_id,action_id,'other',rail,:other,merchant_domain,
               product_key,variant_id,platform,market,quantity,unit_minor,currency,route_decision,created_at
        FROM offer_checkout_bindings""", dict(other=OTHER))
    await store.execute("UPDATE a2a_rail_purchases SET id=:other", dict(other=OTHER))
    await store.execute("UPDATE agent_purchases SET rail_purchase_id=:other", dict(other=OTHER))
    await facts.observe("a2a", OTHER, "dispatched", occurred_at=NOW)
    assert await job.reconcile_receipts(*WINDOW) == {"conflict": 1}
    assert sorted(r["fact"] for r in await _rows() if r["rail_purchase_id"] == OTHER) == ["conflict", "dispatched"]


@pytest.mark.parametrize("cents,dispute,reason", [(911, 111, "dispute_held"), (910, 111, "invalid_adjustment")])
async def test_dispute_or_inconsistent_refund_does_not_change_payment_success(store, cents, dispute, reason):
    await _dispatch()
    await store.execute("""UPDATE commerce_attribution_edges SET refund_count=2, refunded_amount=9.11,
                           refund_amount_cents=:cents,dispute_amount_cents=:disputed""",
                        dict(cents=cents, disputed=dispute))
    assert await job.reconcile_receipts(*WINDOW) == {reason: 1}
    rows = await _rows()
    assert [r["fact"] for r in rows] == ["adjustment_conflict", "dispatched", "paid", "receipt_matched"]
    refunds = await store.fetch_all("SELECT refunded_minor FROM offer_payment_adjustments")
    assert [r["refunded_minor"] for r in refunds] == ([800] if reason == "dispute_held" else [])
