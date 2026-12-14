"""services/agent_activity_report.py on real Postgres: every source query runs against the schema the real
writers build, and the rows are written through those writers (the A2A and Reap ledgers, the parent
ledger, the hand-off recorder, the click issuer, the cart-referral mint).

    DATABASE_URL=postgresql://postgres@localhost:5432/agentactivity_test_dialect_check \\
        python -m pytest tests/test_agent_activity_report_postgres.py
"""

from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("_test", "dialect_check")
_RAIL_TABLES = ("agent_purchases", "a2a_rail_purchases", "a2a_rail_buyer_refs", "reap_agentic_purchases",
                "reap_checkout_manual_resolution_audit")
_CLICK_TABLES = ("commerce_attribution_edges", "surface_click_events")

PARTNER = "agent_activity_pg_partner"
OTHER_PARTNER = "agent_activity_pg_other"
OWNER = "a" * 64
OWNER_2 = "b" * 64


def _assert_throwaway_database():
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")


@pytest.fixture(autouse=True)
async def db(monkeypatch):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    from db.commerce_attribution import commerce_attribution_edges, surface_click_events
    from db.database import database
    from db.schema_guard import ensure_required_schema_light
    from services import commerce_attribution_service as cas

    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    made = {"agents_table": False}
    try:
        await _setup(database, monkeypatch, cas, postgresql, CreateIndex, CreateTable,
                     commerce_attribution_edges, surface_click_events, ensure_required_schema_light, made)
        yield database
    finally:
        # Runs after a failed setup too, so a broken setup cannot leave this file's tables or a live
        # connection behind for the next file in the shard.
        for table in (*_RAIL_TABLES, *_CLICK_TABLES):
            try:
                await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            except Exception:  # noqa: BLE001
                pass
        try:
            if made["agents_table"]:
                await database.execute("DROP TABLE IF EXISTS agents CASCADE")
            else:
                await database.execute("DELETE FROM agents WHERE agent_id LIKE 'agent_activity_pg_%'")
        except Exception:  # noqa: BLE001
            pass
        if not was_connected and database.is_connected:
            await database.disconnect()


async def _setup(database, monkeypatch, cas, postgresql, CreateIndex, CreateTable,
                 commerce_attribution_edges, surface_click_events, ensure_required_schema_light, made) -> None:
    """Builds this file's tables; marks in `made` whether it created the agents table (teardown drops only that)."""
    import hashlib
    import secrets

    from db.agents import agents

    monkeypatch.setattr(cas, "record_traffic_taxonomy", lambda **_: None)
    for table in (*_RAIL_TABLES, *_CLICK_TABLES):
        await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await ensure_required_schema_light()
    dialect = postgresql.dialect()
    for table in (surface_click_events, commerce_attribution_edges):
        await database.execute(str(CreateTable(table).compile(dialect=dialect)))
        for index in table.indexes:
            await database.execute(str(CreateIndex(index).compile(dialect=dialect)))
    # The table model has no refund_amount_cents; production has it from migration 109's first statement
    # (the rest of 109 needs channel_partners, which this file does not build).
    from db.sql_migrations import split_statements

    migration_109 = Path(__file__).resolve().parent.parent / "db/migrations/109_extend_commerce_attribution_edges_monetization.sql"
    first = split_statements(migration_109.read_text(encoding="utf-8"))[0]
    assert "refund_amount_cents" in first
    await database.execute(first)
    # The agents table as production has it (db/agents.py), shared with every other file in the shard:
    # build it from the model only when no earlier file has, and drop it again only then.
    exists = await database.fetch_val("SELECT to_regclass('public.agents') IS NOT NULL")
    if not exists:
        made["agents_table"] = True
        await database.execute(str(CreateTable(agents).compile(dialect=dialect)))
        for index in agents.indexes:
            await database.execute(str(CreateIndex(index).compile(dialect=dialect)))
    await database.execute("DELETE FROM agents WHERE agent_id LIKE 'agent_activity_pg_%'")
    # The row create_agent writes, with this file's fixed id (create_agent mints a random one).
    api_key = f"ak_{secrets.token_hex(32)}"
    await database.execute(agents.insert().values(
        agent_id=PARTNER, agent_name="Partner one", agent_type="custom", api_key=api_key,
        api_key_hash=hashlib.sha256(api_key.encode()).hexdigest(), is_active=True, rate_limit=100,
        daily_quota=10000, metadata={},
    ))
    monkeypatch.delenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", raising=False)


def _window():
    from services import agent_activity_report as report

    today = datetime.now(timezone.utc).date()
    return report.Window(today - timedelta(days=1), today + timedelta(days=1))


# ── the A2A rail, through its own ledger ─────────────────────────────────────────────────────


async def _a2a_open(owner=OWNER, agent=PARTNER):
    import db.a2a_rail_ledger as ledger

    return await ledger.create_purchase(
        agent_id=agent, agent_user_ref_hash=owner, merchant_domain="brand.example",
        checkout_url="https://brand.example/cart/1:1", currency="USD", our_price_minor=1999)


async def _claim(purchase_id):
    import db.a2a_rail_ledger as ledger

    for got in await ledger.claim_due_purchases("w1", limit=50):
        if got["id"] != purchase_id:
            await ledger.release_claim(got["id"], "w1")


async def _a2a_completed(*, network, final=2198, owner=OWNER, agent=PARTNER, switch_card=False,
                         last_error_code=None):
    """opened → quoting on a card → its network recorded (as the worker does, before the mint) →
    awaiting_authorization → paying → completed. `switch_card` takes the 'add a new card' path after the
    record, so the row ends on a second card whose network was never recorded."""
    import db.a2a_rail_ledger as ledger

    row = await _a2a_open(owner=owner, agent=agent)
    pid = row["id"]
    await _claim(pid)
    assert await ledger.transition_as_holder(pid, "w1", from_states=["opened"], to_state="quoting",
                                             payment_method_id="pm_first")
    assert await ledger.record_payment_card_as_holder(pid, "w1", method_id="pm_first", network=network, last4="4242")
    if switch_card:
        assert await ledger.transition_as_holder(pid, "w1", from_states=["quoting"], to_state="needs_payment_method")
        assert await ledger.transition_as_holder(pid, "w1", from_states=["needs_payment_method"], to_state="quoting",
                                                 payment_method_id="pm_second")
    for current, step in (("quoting", "awaiting_authorization"), ("awaiting_authorization", "paying")):
        assert await ledger.transition_as_holder(pid, "w1", from_states=[current], to_state=step)
    fields = {"final_total_minor": final} if final is not None else {}
    if last_error_code:
        fields["last_error_code"] = last_error_code
    assert await ledger.transition_as_holder(pid, "w1", from_states=["paying"], to_state="completed",
                                             merchant_order_id="1001", **fields)
    await ledger.release_claim(pid, "w1")
    return pid


async def test_a2a_purchases_are_split_by_the_paying_cards_network_and_counted_once(db, monkeypatch):
    import db.a2a_rail_ledger as ledger
    import db.agent_purchase_ledger as parents
    from services import agent_activity_report as report
    from services.payment_orchestration import a2a_rail_worker as worker

    await _a2a_completed(network="Visa", last_error_code="operator_confirmed_paid")
    await _a2a_completed(network="mastercard", final=1500, owner=OWNER_2)
    await _a2a_completed(network="AMEX", final=700)
    await _a2a_completed(network="mastercard", final=900, switch_card=True)   # ends on an unrecorded card
    await _a2a_completed(network="visa", final=None)                          # completed, total unknown
    tested = await _a2a_completed(network="visa", final=5000)
    parent = await parents.ensure_a2a_parent(tested)
    assert parent
    monkeypatch.setenv(report.TEST_PURCHASE_IDS_ENV, f"unrelated, {parent}")

    failed = (await _a2a_open())["id"]                                       # ended before any card
    await _claim(failed)
    assert await ledger.transition_as_holder(failed, "w1", from_states=["opened"], to_state="failed",
                                             last_error_code="rail_unreachable")
    await ledger.release_claim(failed, "w1")
    await _a2a_open()                                                        # in progress
    held = (await _a2a_open())["id"]
    await _claim(held)
    hold = sorted(worker.held_checkout_codes())[0]
    for current, step in (("opened", "quoting"), ("quoting", "awaiting_authorization")):
        assert await ledger.transition_as_holder(held, "w1", from_states=[current], to_state=step)
    assert await ledger.transition_as_holder(held, "w1", from_states=["awaiting_authorization"], to_state="paying",
                                             last_error_code=f"checkout:{hold}")
    await ledger.release_claim(held, "w1")

    out = await report.build_report(_window())
    assert out["sources"]["card_token_a2a"]["status"] == "ok"
    a2a = out["totals"]["card_token_a2a"]
    assert (a2a["started"], a2a["completed"], a2a["failed"], a2a["held"], a2a["in_progress"]) == (8, 5, 1, 1, 1)
    assert a2a["operator_closed"] == 1 and a2a["completed_total_unknown"] == 1
    assert a2a["money"] == {"USD": 2198 + 1500 + 700 + 900}
    by_network = a2a["completed_by_network"]
    assert by_network["vic"] == {"completed": 2, "money": {"USD": 2198}}
    assert by_network["agent_pay"] == {"completed": 1, "money": {"USD": 1500}}
    assert by_network["other"] == {"amex": {"completed": 1, "money": {"USD": 700}}}
    assert by_network["not_recorded"] == {"completed": 1, "money": {"USD": 900}}
    assert out["test_rows_excluded"]["card_token_a2a"]["money"] == {"USD": 5000}
    assert out["rail_buyers"] == 2
    [agent] = out["agents"]
    assert (agent["agent"], agent["name"], agent["test_rows"]) == (PARTNER, "Partner one", 1)
    serialized = repr(out)
    assert OWNER not in serialized and OWNER_2 not in serialized, "no buyer hash leaves the report"


async def test_reap_purchases_count_their_final_total_and_operator_closes(db):
    import db.reap_agentic_ledger as reap
    from services import agent_activity_report as report

    async def completed(final, currency):
        row = await reap.create_purchase(buyer_ref="buyer_activity_pg", agent_id=PARTNER,
                                         agent_user_ref_hash=OWNER, currency=currency,
                                         our_price_minor=1000, merchant_domain="brand.example")
        for current, step in (("resolving", "quoting"), ("quoting", "awaiting_approval"),
                              ("awaiting_approval", "completed")):
            fields = {"final_total_minor": final} if step == "completed" and final is not None else {}
            assert await reap.transition(row["id"], from_states=[current], to_state=step, **fields)
        return row["id"]

    await completed(3000, "JPY")
    closed = await completed(None, "USD")
    # The audit's one writer (services/reap_checkout_recovery.resolve_checkout_manually) needs a live provider
    # read; the row is written with that writer's own column list instead.
    await db.execute(
        "INSERT INTO reap_checkout_manual_resolution_audit (purchase_id,reap_checkout_id,from_state,resolved_state,"
        "attribution_outcome,expected_updated_at,operator_ref,evidence_source,evidence_reference,evidence_sha256,"
        "evidence_observed_at,provider_base_url,provider_status) VALUES (:p,'chk_1','processing','completed',"
        "'edge_closed',now(),'ops','authenticated_reap_checkout_read','ref','" + "0" * 64 + "',now(),"
        "'https://provider.test','COMPLETED')", {"p": closed})
    out = await report.build_report(_window())
    got = out["totals"]["reap"]
    assert (got["completed"], got["completed_total_unknown"], got["operator_closed"]) == (2, 1, 1)
    assert got["money"] == {"JPY": 3000}
    assert out["sources"]["other_rails"]["status"] == "ok" and "other_rails" not in out["totals"]


# ── hand-offs and cart referrals, through their own writers ──────────────────────────────────


def _handoff(record_id, referral, partner=PARTNER):
    from services.storefront_handoff_record import HandoffRecord

    esc = "esc_" + record_id
    return HandoffRecord(
        record_id=record_id, binding=hashlib.sha256(esc.encode()).hexdigest(), partner_agent_id=partner,
        via_agent_id="agent_gateway", seller_host="shop.example.com", currency="USD", quoted_total_minor=2500,
        quote_source="catalogue_fallback", buyer_market="US", referral_click_id=referral,
        price_as_of="2026-11-01T10:00:00Z", merchant_id="merch_activity_pg")


async def _referral_click(click_id, agent_id, *, clicked_at, surface="find_products_multi"):
    from db.commerce_attribution import surface_click_events

    from db.database import database

    await database.execute(surface_click_events.insert().values(
        click_id=click_id, surface=surface, agent_id=agent_id, click_count=1, impression_count=0,
        last_click_at=clicked_at, created_at=clicked_at - timedelta(hours=1), updated_at=clicked_at))


async def _edge(edge_id, click_id, *, at, gross, metadata=None, agent_id=None, currency="USD"):
    from db.commerce_attribution import commerce_attribution_edges
    from db.database import database

    await database.execute(commerce_attribution_edges.insert().values(
        edge_id=edge_id, merchant_id="merch_activity_pg", click_id=click_id, order_id="ord_" + edge_id,
        agent_id=agent_id, state="converted", converted_at=at, currency=currency, gross_attributed_gmv_cents=gross,
        refund_count=0, refunded_amount=0, metadata=metadata, created_at=at, updated_at=at))


async def test_handoffs_count_store_confirmed_sales_once_by_the_handoff_modules_own_rule(db):
    from services import agent_activity_report as report
    from services import storefront_cart_referral as referrals
    from services import storefront_handoff_record as handoffs

    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    shared, rail, unbound, unfollowed, early, yen = ("clk_" + c * 24 for c in "pqrstu")
    await _referral_click(shared, PARTNER, clicked_at=later)
    await _referral_click(yen, PARTNER, clicked_at=later)
    await _referral_click(early, PARTNER, clicked_at=later)
    await _referral_click(rail, PARTNER, clicked_at=later)
    await _referral_click(unbound, OTHER_PARTNER, clicked_at=later)   # issued to another partner
    for record_id, referral in (("esh_" + "A" * 22, shared), ("esh_" + "B" * 22, shared),
                                ("esh_" + "C" * 22, rail), ("esh_" + "D" * 22, unbound),
                                ("esh_" + "E" * 22, unfollowed), ("esh_" + "F" * 22, early),
                                ("esh_" + "G" * 22, yen)):
        assert await handoffs.record_handoff(_handoff(record_id, referral)) == "recorded"
    await _edge("edge_shared", shared, at=later, gross=2500, agent_id=PARTNER)
    await _edge("edge_rail", rail, at=later, gross=4000,
                metadata={"partner_provenance": {"partner_reported": True}})
    await _edge("edge_unbound", unbound, at=later, gross=9900)
    # A yen order, its amount made by the Shopify writer's own helper: the column holds the total x 100.
    from services.commerce_attribution_service import shopify_order_total_to_cents

    yen_cents, yen_currency = shopify_order_total_to_cents({"total_price": "3000", "currency": "JPY"})
    assert (yen_cents, yen_currency) == (300000, "JPY")
    await _edge("edge_yen", yen, at=later, gross=yen_cents, agent_id=PARTNER, currency=yen_currency)
    # An order the store saw BEFORE the hand-off is not this hand-off's sale (the buyer still followed).
    await _edge("edge_early", early, at=datetime.now(timezone.utc) - timedelta(hours=6), gross=7700, agent_id=PARTNER)
    for _ in range(2):
        await referrals.mint_referral(seller_host="shop.example.com", market="US", partner_agent_id=PARTNER)

    # The same rows, read the way the hand-off module reads them, give the same answer per hand-off.
    rows = (await report._read(report._HANDOFF_ROWS_SQL, {"since": _window().since, "until": _window().until}))[1]
    assert len(rows) == 7
    for row in rows:
        stored = await db.fetch_one("SELECT * FROM surface_click_events WHERE click_id = :c", {"c": row["handoff_id"]})
        stored = dict(stored._mapping)
        context = handoffs._as_dict(stored["context"])
        assert report.handoff_status(row)[0] == (await handoffs._later_state(stored, context))["status"], row

    out = await report.build_report(_window())
    got = out["totals"]["store_handoffs"]
    assert (got["handed_off"], got["buyer_followed_link"], got["store_confirmed"], got["rail_sale_excluded"]) == (
        7, 5, 2, 1)
    assert got["money"] == {"USD": 2500, "JPY": 3000}, "one USD edge counted once (two hand-offs share it); yen in yen"
    assert out["totals"]["cart_referrals"] == {"referred": 2, "buyer_followed_link": 0}
    assert out["sources"]["store_handoffs"]["money_kind"] == "store_reported_gross"


async def test_every_source_says_unavailable_rather_than_zero_when_its_read_fails(db):
    from services import agent_activity_report as report

    await db.execute("DROP TABLE a2a_rail_purchases CASCADE")
    out = await report.build_report(_window())
    assert out["sources"]["card_token_a2a"]["status"] == "unavailable"
    assert "card_token_a2a" in out["sources_unavailable"] and "card_token_a2a" not in out["totals"]
    assert out["sources"]["reap"]["status"] == "ok"
