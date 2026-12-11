"""services/cps_commission_accrual on real Postgres, with 311 and 314 applied as the gated one-off applies them (the
files themselves). Sales are written by the real writers (the A2A and Reap ledgers, the hand-off recorder) and deals
by services/cps_deals. What a run writes, once; what it reverses and approves; the ledger's rules when the service
is bypassed; two runs at once; readiness; the down file; an empty search_path; a real pg_dump and pg_restore.

    DATABASE_URL=postgresql://postgres@localhost:5432/cpsledger_test_dialect_check \\
        python -m pytest tests/test_cps_commission_accrual_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services import cps_commission_accrual as accrual
from services import cps_deals
from tests import test_agent_activity_report_postgres as activity
from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin
from tests.test_cps_deals_postgres import ALICE, BOB, CPS_CONSTRAINT_DEFS_SQL, _staff_tables

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_ROOT = Path(__file__).resolve().parent.parent
_UP_311 = _ROOT / "db/migrations/311_cps_deals.sql"
_UP_314 = _ROOT / "db/migrations/314_cps_commission_entries.sql"
_DOWN_314 = _ROOT / "db/migrations/down/314_cps_commission_entries_down.sql"
_DROP_CPS = ("DROP TABLE IF EXISTS public.cps_commission_entries, public.cps_deal_events, "
             "public.cps_deal_terms_decisions, public.cps_deal_terms, public.cps_deal_domains, public.cps_deals, "
             "public.merchant_onboarding, public.auth_memberships, public.employees CASCADE")
#: 314's functions outlive its table's DROP; tests/test_cps_deals_postgres counts every cps_ function left behind.
_DROP_GUARDS = ("DROP FUNCTION IF EXISTS public.cps_commission_entries_guard()",
                "DROP FUNCTION IF EXISTS public.cps_commission_entries_insert_guard()")
PARTNER = activity.PARTNER
OWNER = activity.OWNER
RAIL_DOMAIN, HANDOFF_DOMAIN = "brand.example", "shop.example.com"
TERMS = {"base_rate_bp": 800, "category_rates": {}, "return_window_days": 30, "invoice_currency": "USD",
         "payment_due_days": 30, "agent_share_bp": 2000}
#: Buyer values the writers store; none may reach the ledger or a read.
BUYER_VALUES = (OWNER, "buyer_cps_pg", "buyer@example.test", "Test Street", "brand.example/cart")


def _statements(path: Path):
    from db.sql_migrations import split_statements

    return split_statements(path.read_text("utf-8"))


async def _apply(db, *paths):
    for path in paths:
        for statement in _statements(path):
            await db.execute(statement)


@pytest.fixture(autouse=True)
async def db(monkeypatch):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    from db.commerce_attribution import commerce_attribution_edges, surface_click_events
    from db.database import database
    from db.merchant_onboarding import merchant_onboarding
    from db.schema_guard import ensure_required_schema_light
    from services import commerce_attribution_service as cas

    activity._assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    made = {"agents_table": False}
    try:
        await database.execute(_DROP_CPS)
        for statement in _DROP_GUARDS:
            await database.execute(statement)
        await activity._setup(database, monkeypatch, cas, postgresql, CreateIndex, CreateTable,
                              commerce_attribution_edges, surface_click_events, ensure_required_schema_light, made)
        await database.execute(str(CreateTable(merchant_onboarding).compile(dialect=postgresql.dialect())))
        await _staff_tables(database)
        await _apply(database, _UP_311, _UP_314)
        yield database
    finally:
        for statement in (_DROP_CPS, *_DROP_GUARDS, *(f"DROP TABLE IF EXISTS {t} CASCADE"
                                       for t in (*activity._RAIL_TABLES, *activity._CLICK_TABLES))):
            try:
                await database.execute(statement)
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


# ── writers ─────────────────────────────────────────────────────────────────────────────────────────────────────

async def _live_deal(domains=(RAIL_DOMAIN, HANDOFF_DOMAIN), terms=None):
    deal_id = (await cps_deals.create_deal(ALICE, {"display_name": "Example Store", "domains": list(domains)}))[
        "deal"]["deal_id"]
    terms_id = (await cps_deals.propose_terms(ALICE, deal_id, terms or TERMS))["terms"][-1]["terms_id"]
    await cps_deals.decide_terms(BOB, deal_id, terms_id, "approve")
    await cps_deals.change_status(ALICE, deal_id, "go_live")
    return deal_id, terms_id


async def _a2a_sale(domain=RAIL_DOMAIN, final=2198, shipping=300, tax=98, currency="USD"):
    import db.a2a_rail_ledger as ledger

    row = await ledger.create_purchase(agent_id=PARTNER, agent_user_ref_hash=OWNER, merchant_domain=domain,
                                       checkout_url=f"https://{domain}/cart/1:1", currency=currency,
                                       our_price_minor=1999)
    pid = row["id"]
    await activity._claim(pid)
    assert await ledger.transition_as_holder(pid, "w1", from_states=["opened"], to_state="quoting",
                                             payment_method_id="pm_first")
    for current, step in (("quoting", "awaiting_authorization"), ("awaiting_authorization", "paying")):
        assert await ledger.transition_as_holder(pid, "w1", from_states=[current], to_state=step)
    fields = {"final_total_minor": final, "shipping_minor": shipping, "tax_minor": tax}
    assert await ledger.transition_as_holder(pid, "w1", from_states=["paying"], to_state="completed",
                                             merchant_order_id="1001", **{k: v for k, v in fields.items()
                                                                          if v is not None})
    await ledger.release_claim(pid, "w1")
    return pid


async def _reap_sale(domain=RAIL_DOMAIN, final=5000, shipping=500, tax=450, currency="JPY"):
    import db.reap_agentic_ledger as reap

    row = await reap.create_purchase(buyer_ref="buyer_cps_pg", agent_id=PARTNER, agent_user_ref_hash=OWNER,
                                     currency=currency, our_price_minor=4000, merchant_domain=domain,
                                     product_name="Cushion compact")
    for current, step in (("resolving", "quoting"), ("quoting", "awaiting_approval"),
                          ("awaiting_approval", "completed")):
        fields = ({"final_total_minor": final, "shipping_minor": shipping, "tax_minor": tax,
                   "reap_order_id": "reap_ord_1"} if step == "completed" else {})
        assert await reap.transition(row["id"], from_states=[current], to_state=step, **fields)
    return row["id"]


async def _handoff_sale(record_id, referral, *, gross=2500, metadata=None, currency="USD", ahead=None):
    """A UCP hand-off to shop.example.com whose referral click has a converted edge the store reported."""
    from services import storefront_handoff_record as handoffs

    # Sold now (after the deal went live): a sale dated ahead of the database's clock is not read.
    later = datetime.now(timezone.utc) + (ahead or timedelta(0))
    await activity._referral_click(referral, PARTNER, clicked_at=later)
    assert await handoffs.record_handoff(activity._handoff(record_id, referral)) == "recorded"
    await activity._edge("edge_" + record_id[-6:], referral, at=later, gross=gross, agent_id=PARTNER,
                         metadata=metadata, currency=currency)
    return record_id


def _later(hours=1):
    return datetime.now(timezone.utc) + timedelta(hours=hours)


async def _entries(db):
    return [dict(r) for r in await db.fetch_all(
        "SELECT * FROM public.cps_commission_entries ORDER BY source_kind, sold_at")]


# ── a run ───────────────────────────────────────────────────────────────────────────────────────────────────────

async def test_a_run_writes_each_sale_once_priced_under_the_terms_in_force(db):
    deal_id, terms_id = await _live_deal()
    a2a = await _a2a_sale()
    reap = await _reap_sale()
    summary = await accrual.run_once(_later())
    assert summary["written"] == {"a2a": 1, "reap": 1, "ucp_handoff": 0}, summary
    got = {e["source_kind"]: e for e in await _entries(db)}
    assert set(got) == {"a2a", "reap"}
    one = got["a2a"]
    assert (one["source_ref"], one["confirmed_by"], one["deal_id"], one["terms_id"], one["store_domain"],
            one["agent_id"], one["currency"], one["basis_status"], one["basis_minor"], one["rate_bp"],
            one["commission_minor"], one["agent_share_bp"], one["agent_share_minor"], one["stage"]) == (
        a2a, "our_rail", deal_id, terms_id, RAIL_DOMAIN, PARTNER, "USD", "known", 1800, 800, 144, 2000, 28, "pending")
    assert one["window_ends_at"] - one["sold_at"] == timedelta(days=30)
    two = got["reap"]
    assert (two["source_ref"], two["currency"], two["basis_minor"], two["commission_minor"],
            two["agent_share_minor"]) == (reap, "JPY", 4050, 324, 64)
    # Run again: nothing new.
    again = await accrual.run_once(_later())
    assert again["written"] == {"a2a": 0, "reap": 0, "ucp_handoff": 0} and len(await _entries(db)) == 2


async def test_a_sale_off_the_deals_domains_or_before_it_went_live_writes_nothing(db):
    early = await _a2a_sale()                      # before any deal
    other = None
    await _live_deal()
    other = await _a2a_sale(domain="other.example")
    unknown = await _a2a_sale(shipping=None)       # its basis cannot be told
    summary = await accrual.run_once(_later())
    refs = {e["source_ref"]: e for e in await _entries(db)}
    assert early not in refs and other not in refs
    assert refs[unknown]["basis_status"] == "unknown" and refs[unknown]["commission_minor"] is None
    assert summary["unknown_basis"] == 1


async def test_a_paused_deal_counts_no_sale_made_while_paused(db):
    deal_id, _ = await _live_deal()
    await cps_deals.change_status(ALICE, deal_id, "pause")
    paused = await _a2a_sale()
    await cps_deals.change_status(ALICE, deal_id, "resume")
    live = await _a2a_sale()
    await accrual.run_once(_later())
    assert [e["source_ref"] for e in await _entries(db)] == [live]
    assert paused != live


async def test_new_terms_price_only_the_sales_made_after_their_approval(db):
    deal_id, first = await _live_deal()
    before = await _a2a_sale()
    second = (await cps_deals.propose_terms(ALICE, deal_id, {**TERMS, "base_rate_bp": 1000}))["terms"][-1]["terms_id"]
    await cps_deals.decide_terms(BOB, deal_id, second, "approve")
    after = await _a2a_sale()
    await accrual.run_once(_later())
    by = {e["source_ref"]: e for e in await _entries(db)}
    assert (by[before]["terms_id"], by[before]["rate_bp"], by[before]["commission_minor"]) == (first, 800, 144)
    assert (by[after]["terms_id"], by[after]["rate_bp"], by[after]["commission_minor"]) == (second, 1000, 180)


async def test_a_handoff_sale_is_written_unknown_and_reversed_when_the_store_reports_a_refund(db):
    await _live_deal()
    sold = await _handoff_sale("esh_" + "A" * 22, "clk_" + "p" * 24)
    rail = await _handoff_sale("esh_" + "B" * 22, "clk_" + "q" * 24,
                               metadata={"partner_provenance": {"partner_reported": True}})
    test = await _handoff_sale("esh_" + "C" * 22, "clk_" + "r" * 24, metadata={"test_traffic": True})
    summary = await accrual.run_once(_later())
    entries = await _entries(db)
    assert summary["written"]["ucp_handoff"] == 1, (summary, entries)
    (one,) = entries
    assert (one["confirmed_by"], one["basis_status"], one["store_domain"], one["agent_id"]) == (
        "store_report", "unknown", HANDOFF_DOMAIN, PARTNER)
    assert one["source_ref"] not in (rail, test) and sold
    await db.execute("UPDATE commerce_attribution_edges SET refund_amount_cents = 2500 WHERE click_id = :c",
                     {"c": "clk_" + "p" * 24})
    summary = await accrual.run_once(_later(2))
    (one,) = await _entries(db)
    assert (summary["reversed_refund"], one["stage"], one["reversed_reason"]) == (1, "reversed", "refund_reported")
    assert (await accrual.run_once(_later(3)))["reversed_refund"] == 0


async def test_a_store_report_dated_ahead_of_the_clock_is_not_read_and_stops_nothing(db):
    """314 refuses a sale from the future, and one refused row would stop the run: the accrual never reads one."""
    await _live_deal()
    await _handoff_sale("esh_" + "E" * 22, "clk_" + "t" * 24, ahead=timedelta(minutes=10))
    rail = await _a2a_sale()
    summary = await accrual.run_once(_later())
    assert summary["written"] == {"a2a": 1, "ucp_handoff": 0, "reap": 0}, summary
    assert [e["source_ref"] for e in await _entries(db)] == [rail]


async def test_a_run_waits_for_a_deal_write_in_flight_and_reads_the_deal_it_left(db):
    """Review 2: a deal date may be read before its transaction commits. The run holds every deal row FOR SHARE
    before it reads the deals, so it waits for a writer that holds one, then reads what that writer committed: a
    pause dated before a sale keeps the sale out, though the pause committed after the run began."""
    import asyncpg

    deal_id, _ = await _live_deal()
    writer = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute("UPDATE public.cps_deals SET status = 'paused' WHERE deal_id = $1", deal_id)
        await writer.execute("INSERT INTO public.cps_deal_events (deal_id, kind, actor) VALUES ($1, 'paused', "
                             "'emp_alice')", deal_id)
        await _a2a_sale()  # sold after the pause was dated, before it committed
        run = asyncio.create_task(accrual.run_once(_later()), context=contextvars.Context())
        await asyncio.sleep(0.5)
        assert not run.done(), "the run waits for the deal's writer"
        await tx.commit()
        summary = await run
    finally:
        await writer.close()
    assert summary["written"]["a2a"] == 0 and await _entries(db) == []


async def test_a_deal_held_past_the_runs_lock_timeout_skips_the_run_and_writes_nothing(db, monkeypatch):
    import asyncpg

    monkeypatch.setattr(accrual, "_RUN_LOCK_TIMEOUT_SQL", "SET LOCAL lock_timeout = '300ms'")
    deal_id, _ = await _live_deal()
    await _a2a_sale()
    writer = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute("SELECT 1 FROM public.cps_deals WHERE deal_id = $1 FOR NO KEY UPDATE", deal_id)
        summary = await accrual.run_once(_later())
        await tx.rollback()
    finally:
        await writer.close()
    assert summary["skipped"] == "deals_busy" and await _entries(db) == []
    assert (await accrual.run_once(_later()))["written"]["a2a"] == 1


async def test_skipped_sales_never_crowd_out_a_later_sale(db, monkeypatch):
    """Review 3 (MUST 2): the cap counted rows READ, and a skipped sale (here a listed test purchase) gets no entry,
    so it is read again every run: once the cap's worth piled up, no later sale in the interval was ever read. The
    controller's case was 5001 test purchases and one real sale; this is the same shape at a cap of 5 (BATCH 2)."""
    monkeypatch.setattr(accrual, "BATCH", 2)
    monkeypatch.setattr(accrual, "MAX_WRITTEN_PER_INTERVAL", 5)
    await _live_deal()
    skipped = [await _a2a_sale() for _ in range(6)]
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", ",".join(skipped))
    real = await _a2a_sale()
    for _ in range(2):
        summary = await accrual.run_once(_later())
    assert [e["source_ref"] for e in await _entries(db)] == [real], summary


async def test_the_cap_bounds_what_one_run_writes_and_the_next_run_goes_on(db, monkeypatch):
    monkeypatch.setattr(accrual, "BATCH", 2)
    monkeypatch.setattr(accrual, "MAX_WRITTEN_PER_INTERVAL", 2)
    await _live_deal()
    sales = [await _a2a_sale() for _ in range(3)]
    assert (await accrual.run_once(_later()))["written"]["a2a"] == 2
    assert (await accrual.run_once(_later()))["written"]["a2a"] == 1
    assert sorted(e["source_ref"] for e in await _entries(db)) == sorted(sales)


async def test_a_row_the_ledger_refuses_skips_that_sale_and_the_run_goes_on(db, monkeypatch, caplog):
    """Review 3: one refused entry no longer fails the whole run (each entry has its own savepoint). Review 4: the
    log names 314's check (a P0001 has no constraint name) by the first line of its message."""
    await _live_deal()
    bad, good = await _a2a_sale(), await _a2a_sale()
    real = accrual.entry_for

    def entry_for(source_kind, row, deal, domain):
        entry = real(source_kind, row, deal, domain)
        if entry is not None and entry["source_ref"] == bad:
            entry = {**entry, "rate_bp": entry["rate_bp"] + 1}
        return entry

    monkeypatch.setattr(accrual, "entry_for", entry_for)
    with caplog.at_level("WARNING", logger=accrual.logger.name):
        summary = await accrual.run_once(_later())
    assert (summary["written"]["a2a"], summary["refused"]) == (1, 1)
    assert [e["source_ref"] for e in await _entries(db)] == [good]
    refused = [r.getMessage() for r in caplog.records if "entry refused" in r.getMessage()]
    assert len(refused) == 1 and f"ref={bad}" in refused[0] and "sqlstate=P0001" in refused[0]
    assert "rate, share or window do not match its terms" in refused[0]


_APP_ROLE = "cps_accrual_test_app"


async def test_a_lost_insert_grant_fails_the_run_and_writes_nothing(db, monkeypatch):
    """Review 4 (MUST 1): every error but a refusal of the row counted as "refused" and the run committed green, so
    a lost INSERT grant (42501) would hide as refusals every day. The run here works as a role with every right but
    INSERT on the ledger (the test's own connection is a superuser, which no REVOKE stops)."""
    await db.execute(f"DROP ROLE IF EXISTS {_APP_ROLE}")
    await db.execute(f"CREATE ROLE {_APP_ROLE} NOLOGIN")
    try:
        await db.execute(f"GRANT USAGE ON SCHEMA public TO {_APP_ROLE}")
        await db.execute(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {_APP_ROLE}")
        await db.execute(f"REVOKE INSERT ON public.cps_commission_entries FROM {_APP_ROLE}")
        monkeypatch.setattr(accrual, "_RUN_LOCK_TIMEOUT_SQL", f"SELECT set_config('role', '{_APP_ROLE}', true), "
                                                              "set_config('lock_timeout', '60s', true)")
        await _live_deal()
        await _a2a_sale()
        with pytest.raises(Exception) as raised:
            await accrual.run_once(_later())
        assert getattr(raised.value, "sqlstate", None) == "42501", raised.value
        assert await _entries(db) == []
    finally:
        await db.execute(f"DROP OWNED BY {_APP_ROLE}")
        await db.execute(f"DROP ROLE {_APP_ROLE}")


async def _ledger_share_locked(db, run):
    """Runs `run` while another session holds SHARE on the ledger, which every INSERT into it waits for."""
    import asyncpg

    other = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = other.transaction()
        await tx.start()
        await other.execute("LOCK TABLE public.cps_commission_entries IN SHARE MODE")
        try:
            return await run()
        finally:
            await tx.rollback()
    finally:
        await other.close()


async def test_a_cancel_inside_the_insert_fails_the_run(db, monkeypatch):
    """Review 4 (MUST 1): a statement cancelled while the INSERT waits (57014) is not a refusal of that row."""
    monkeypatch.setattr(accrual, "_RUN_LOCK_TIMEOUT_SQL", "SELECT set_config('lock_timeout', '60s', true), "
                                                          "set_config('statement_timeout', '300ms', true)")
    await _live_deal()
    await _a2a_sale()
    with pytest.raises(Exception) as raised:
        await _ledger_share_locked(db, lambda: accrual.run_once(_later()))
    assert getattr(raised.value, "sqlstate", None) == "57014", raised.value
    assert await _entries(db) == []


async def test_a_lock_wait_after_the_hold_is_lock_busy_and_the_runs_lock_timeout_is_the_holds_only(db):
    """Review 4 (SHOULD 3): the run's 60 s lock_timeout stayed on after the hold, so an INSERT waiting on a lock
    reported deals_busy a minute later. Now the session's own lock_timeout is back after the hold, and a wait past
    it is lock_busy."""
    import time

    import asyncpg

    from db.database import database

    await _live_deal()
    await _a2a_sale()
    name = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    admin = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await admin.execute(f"ALTER DATABASE \"{name}\" SET lock_timeout = '300ms'")
        await database.disconnect()
        await database.connect()
        started = time.monotonic()
        summary = await _ledger_share_locked(db, lambda: accrual.run_once(_later()))
        took = time.monotonic() - started
    finally:
        await admin.execute(f'ALTER DATABASE "{name}" RESET lock_timeout')
        await admin.close()
        await database.disconnect()
        await database.connect()
    assert summary["skipped"] == "lock_busy" and took < 10, (summary, took)
    assert await _entries(db) == []
    assert (await accrual.run_once(_later()))["written"]["a2a"] == 1


async def test_with_no_session_lock_timeout_a_wait_after_the_hold_is_still_bounded(db, monkeypatch):
    """Review 5: the app sets no lock_timeout (0), so putting the session's back after the hold let an INSERT wait
    for ever while every deal stayed held. Now it is capped at RUN_LOCK_TIMEOUT (patched to 1 s here)."""
    import asyncio
    import time

    monkeypatch.setattr(accrual, "RUN_LOCK_TIMEOUT", "1s")
    await _live_deal()
    await _a2a_sale()
    assert (await db.fetch_one("SHOW lock_timeout"))["lock_timeout"] == "0"
    started = time.monotonic()
    # Bounded here so the bug this pins (a wait for ever) fails the test instead of hanging it.
    summary = await _ledger_share_locked(db, lambda: asyncio.wait_for(accrual.run_once(_later()), 20))
    took = time.monotonic() - started
    assert summary["skipped"] == "lock_busy" and took < 10, (summary, took)


async def test_the_capped_lock_timeout_keeps_a_shorter_session_value_and_caps_zero_and_longer(db):
    from db.database import database

    async def after(session_value, cap="60s"):
        async with database.transaction():
            await database.execute(f"SET LOCAL lock_timeout = '{session_value}'")
            previous = (await database.fetch_one(accrual._LOCK_TIMEOUT_SQL))["timeout"]
            await database.fetch_one(accrual._SET_LOCK_TIMEOUT_SQL, {"timeout": previous, "cap": cap})
            return (await database.fetch_one("SHOW lock_timeout"))["lock_timeout"]

    assert await after("0") == "1min"
    assert await after("300ms") == "300ms"
    assert await after("5min") == "1min"
    assert await after("1min") == "1min"


async def test_one_run_writes_at_most_its_cap_across_every_deal_and_source(db, monkeypatch):
    """Review 4 (SHOULD 2): each entry's savepoint lives in the run's one transaction; the run's total is capped."""
    monkeypatch.setattr(accrual, "MAX_WRITTEN_PER_RUN", 2)
    await _live_deal()
    sales = [await _a2a_sale() for _ in range(3)] + [await _reap_sale()]
    first = await accrual.run_once(_later())
    assert sum(first["written"].values()) == 2 and first["capped"] is True, first  # stops inside one source
    second = await accrual.run_once(_later())
    assert sum(second["written"].values()) == 2 and second["capped"] is True, second  # and across sources
    assert sum((await accrual.run_once(_later()))["written"].values()) == 0
    assert sorted(e["source_ref"] for e in await _entries(db)) == sorted(sales)


async def test_the_window_is_whole_days_of_24_hours_whatever_the_sessions_time_zone(db):
    """Review 3 (MUST 3): 314 added make_interval(days => n) in the session's TimeZone, Python timedelta(days=n);
    across a daylight-saving change those differ by an hour and every entry was refused. Now n x 24 hours."""
    import asyncpg

    from db.database import database

    await _live_deal(terms={**TERMS, "return_window_days": 120})  # from December, across March's change
    await _a2a_sale()
    name = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    admin = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await admin.execute(f'ALTER DATABASE "{name}" SET TimeZone = \'America/New_York\'')
        await database.disconnect()
        await database.connect()
        assert (await database.fetch_one("SHOW TimeZone"))["TimeZone"] == "America/New_York"
        summary = await accrual.run_once(_later())
    finally:
        await admin.execute(f'ALTER DATABASE "{name}" RESET TimeZone')
        await admin.close()
        await database.disconnect()
        await database.connect()
    assert (summary["written"]["a2a"], summary["refused"]) == (1, 0), summary
    entry = (await _entries(db))[0]
    assert entry["window_ends_at"] - entry["sold_at"] == timedelta(days=120)


async def test_a_short_statement_timeout_skips_the_run_while_a_deal_is_held_instead_of_failing_it(db, monkeypatch):
    """Review 3: a session statement_timeout shorter than the run's lock_timeout cancelled the wait (57014)."""
    import asyncpg

    monkeypatch.setattr(accrual, "_RUN_LOCK_TIMEOUT_SQL", "SELECT set_config('lock_timeout', '1s', true), "
                                                          "set_config('statement_timeout', '300ms', true)")
    deal_id, _ = await _live_deal()
    await _a2a_sale()
    writer = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute("SELECT 1 FROM public.cps_deals WHERE deal_id = $1 FOR NO KEY UPDATE", deal_id)
        summary = await accrual.run_once(_later())
        await tx.rollback()
    finally:
        await writer.close()
    assert summary["skipped"] == "deals_busy" and await _entries(db) == []


async def test_a_test_order_is_skipped_and_one_named_later_is_reversed(db, monkeypatch):
    await _live_deal()
    skipped = await _a2a_sale()
    kept = await _a2a_sale()
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", skipped)
    summary = await accrual.run_once(_later())
    assert summary["test_orders_skipped"] == 1
    assert [e["source_ref"] for e in await _entries(db)] == [kept]
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", f"{skipped},{kept}")
    summary = await accrual.run_once(_later())
    (one,) = await _entries(db)
    assert (summary["reversed_test_order"], one["stage"], one["reversed_reason"]) == (1, "reversed", "test_order")


async def test_an_entry_is_approved_once_its_return_window_has_passed(db):
    await _live_deal()
    await _a2a_sale()
    assert (await accrual.run_once(_later(24 * 29)))["approved"] == 0
    assert (await accrual.run_once(_later(24 * 31)))["approved"] == 1
    (one,) = await _entries(db)
    assert one["stage"] == "approved" and one["approved_at"] is not None
    assert (await accrual.run_once(_later(24 * 32)))["approved"] == 0


async def test_two_runs_at_once_write_each_sale_once(db):
    await _live_deal()
    for _ in range(3):
        await _a2a_sale()
    now = _later()
    runs = [asyncio.create_task(accrual.run_once(now), context=contextvars.Context()) for _ in range(3)]
    results = await asyncio.gather(*runs)
    assert sum(r["written"]["a2a"] for r in results) == 3, results
    assert len(await _entries(db)) == 3


async def test_no_buyer_value_reaches_the_ledger_or_a_read(db):
    deal_id, _ = await _live_deal()
    await _a2a_sale()
    await _reap_sale()
    await _handoff_sale("esh_" + "D" * 22, "clk_" + "s" * 24)
    await accrual.run_once(_later())
    text = json.dumps([await _entries(db), await accrual.summary(), await accrual.summary(deal_id),
                       await accrual.entries(deal_id)], default=str)
    for value in BUYER_VALUES:
        assert value not in text, value


# ── the staff reads ─────────────────────────────────────────────────────────────────────────────────────────────

async def test_the_summary_keeps_currencies_apart_and_unknown_sales_without_money(db):
    deal_id, _ = await _live_deal()
    await _a2a_sale()
    await _a2a_sale(shipping=None)
    await _reap_sale()
    await accrual.run_once(_later())
    got = await accrual.summary(deal_id)
    assert set(got["currencies"]) == {"USD", "JPY"}
    usd = got["currencies"]["USD"]["pending"]
    assert usd == {"sales": 1, "basis_minor": 1800, "commission_minor": 144, "agent_share_minor": 28,
                   "unknown_basis_sales": 1}
    assert got["currencies"]["JPY"]["pending"]["commission_minor"] == 324
    assert (await accrual.summary())["currencies"] == got["currencies"]
    other, _ = await _live_deal(domains=("other.example",))
    assert (await accrual.summary(other))["currencies"] == {}


async def test_a_deals_entries_page_newest_first_and_filter_by_stage(db):
    deal_id, _ = await _live_deal()
    for _ in range(5):
        await _a2a_sale()
    await accrual.run_once(_later())
    seen, cursor = [], None
    for _ in range(5):
        page = await accrual.entries(deal_id, cursor=cursor, limit=2)
        seen.extend(page["entries"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == 5 and len({e["entry_id"] for e in seen}) == 5
    assert [e["sold_at"] for e in seen] == sorted((e["sold_at"] for e in seen), reverse=True)
    assert (await accrual.entries(deal_id, stage="approved"))["entries"] == []
    assert len((await accrual.entries(deal_id, stage="pending"))["entries"]) == 5


# ── the ledger's rules when the service is bypassed ─────────────────────────────────────────────────────────────

async def _one_entry(db):
    await _live_deal()
    await _a2a_sale()
    await accrual.run_once(_later())
    return (await _entries(db))[0]


@pytest.mark.parametrize("statement, words", [
    ("UPDATE public.cps_commission_entries SET commission_minor = commission_minor + 1", "never changes"),
    ("UPDATE public.cps_commission_entries SET basis_minor = 1", "never changes"),
    ("UPDATE public.cps_commission_entries SET store_domain = 'other.example'", "never changes"),
    ("UPDATE public.cps_commission_entries SET sold_at = sold_at - interval '1 day'", "never changes"),
    ("UPDATE public.cps_commission_entries SET stage = 'paid', approved_at = now()", "cannot become"),
    ("UPDATE public.cps_commission_entries SET stage = 'invoiced', approved_at = now()", "cannot become"),
    ("DELETE FROM public.cps_commission_entries", "never deleted"),
    ("TRUNCATE public.cps_commission_entries", "never truncated"),
])
async def test_a_priced_sale_never_changes_and_stages_move_only_along_their_lines(db, statement, words):
    await _one_entry(db)
    with pytest.raises(Exception, match=words):
        await db.execute(statement)


async def test_a_reversed_entry_stays_reversed_and_an_approved_one_keeps_its_time(db):
    entry = await _one_entry(db)
    await accrual.run_once(_later(24 * 31))
    with pytest.raises(Exception, match="never changes"):
        await db.execute("UPDATE public.cps_commission_entries SET approved_at = now()")
    await db.execute("UPDATE public.cps_commission_entries SET stage = 'reversed', reversed_at = now(), "
                     "reversed_reason = 'test_order'")
    for stage in ("pending", "approved", "invoiced", "paid"):
        with pytest.raises(Exception, match="cannot become"):
            await db.execute(f"UPDATE public.cps_commission_entries SET stage = '{stage}'")
    with pytest.raises(Exception, match="never changes"):
        await db.execute("UPDATE public.cps_commission_entries SET reversed_reason = 'refund_reported'")
    assert entry["entry_id"]


def _row(entry, **over):
    row = {k: entry[k] for k in ("source_kind", "confirmed_by", "deal_id", "terms_id", "store_domain", "agent_id",
                                 "sold_at", "currency", "basis_status", "basis_minor", "rate_bp", "commission_minor",
                                 "agent_share_bp", "agent_share_minor", "window_ends_at")}
    row.update({"entry_id": "cpse_" + "f" * 24, "source_ref": "ap_direct_write"})
    row.update(over)
    return row


@pytest.mark.parametrize("over, constraint", [
    ({"commission_minor": 145}, "ck_cps_commission_entries_arithmetic"),
    ({"agent_share_minor": 29}, "ck_cps_commission_entries_arithmetic"),
    ({"basis_status": "unknown"}, "ck_cps_commission_entries_basis"),
    # Over the cap, with its money computed right: only the cap refuses it.
    ({"basis_minor": 10 ** 12 + 1, "commission_minor": (10 ** 12 + 1) * 800 // 10000,
      "agent_share_minor": ((10 ** 12 + 1) * 800 // 10000) * 2000 // 10000}, "ck_cps_commission_entries_basis_bounds"),
    ({"currency": "usd"}, "currency"),
    ({"agent_id": "a@b.test"}, "agent_id"),
    ({"source_ref": "x@y.test"}, "source_ref"),
    ({"entry_id": "cpse_short"}, "ck_cps_commission_entries_id"),
    ({"source_kind": "a2a"}, "uq_cps_commission_entries_sale"),
])
async def test_the_database_refuses_an_entry_the_rules_do_not_allow(db, over, constraint):
    entry = await _one_entry(db)
    row = _row(entry, **over)
    if over.get("source_kind") == "a2a":
        row["source_ref"] = entry["source_ref"]
    columns = ", ".join(row)
    values = ", ".join(f":{k}" for k in row)
    with pytest.raises(Exception, match=constraint):
        await db.execute(f"INSERT INTO public.cps_commission_entries ({columns}) VALUES ({values})", row)


@pytest.mark.parametrize("over, words", [
    ({"stage": "approved", "approved_at": "now"}, "written pending"),
    ({"stage": "paid", "approved_at": "now"}, "written pending"),
    ({"stage": "reversed", "reversed_at": "now", "reversed_reason": "test_order"}, "written pending"),
    ({"rate_bp": 801, "commission_minor": 144}, "rate, share or window"),
    ({"agent_share_bp": 10000, "agent_share_minor": 144}, "rate, share or window"),
    ({"window_ends_at": "+1d"}, "rate, share or window"),
    ({"store_domain": "other.example"}, "did not hold that store"),
    ({"sold_at": "-400d"}, "approved terms when it sold"),
    ({"sold_at": "+1d"}, "a sale from the future"),
])
async def test_an_entry_written_past_the_accrual_must_be_what_the_accrual_writes(db, over, words):
    """Review: the ledger guards INSERT too. Only the basis and the sale it names come from the writer."""
    entry = await _one_entry(db)
    fix = dict(over)
    for key, value in list(fix.items()):
        if value == "now":
            fix[key] = datetime.now(timezone.utc)
        elif isinstance(value, str) and value[-1:] == "d" and value[:1] in "+-":
            base = entry["window_ends_at"] if key == "window_ends_at" else entry["sold_at"]
            fix[key] = base + timedelta(days=int(value[:-1]))
    if "sold_at" in fix:
        fix["window_ends_at"] = fix["sold_at"] + timedelta(days=30)
    row = _row(entry, **fix)
    columns = ", ".join(row)
    values = ", ".join(f":{k}" for k in row)
    with pytest.raises(Exception, match=words):
        await db.execute(f"INSERT INTO public.cps_commission_entries ({columns}) VALUES ({values})", row)


async def test_an_entry_for_a_moment_the_deal_was_paused_or_under_newer_terms_is_refused(db):
    deal_id, first = await _live_deal()
    await _a2a_sale()
    await accrual.run_once(_later())
    entry = (await _entries(db))[0]
    await cps_deals.change_status(ALICE, deal_id, "pause")
    paused_at = datetime.now(timezone.utc)
    with pytest.raises(Exception, match="not live when it sold"):
        await db.execute(*_insert(_row(entry, entry_id="cpse_" + "1" * 24, source_ref="ap_paused", sold_at=paused_at,
                                       window_ends_at=paused_at + timedelta(days=30))))
    await cps_deals.change_status(ALICE, deal_id, "resume")
    second = (await cps_deals.propose_terms(ALICE, deal_id, {**TERMS, "base_rate_bp": 1000}))["terms"][-1]["terms_id"]
    await cps_deals.decide_terms(BOB, deal_id, second, "approve")
    now = datetime.now(timezone.utc)
    with pytest.raises(Exception, match="newer terms were in force"):
        await db.execute(*_insert(_row(entry, entry_id="cpse_" + "2" * 24, source_ref="ap_old_terms", sold_at=now,
                                       window_ends_at=now + timedelta(days=30), terms_id=first)))


def _insert(row):
    columns = ", ".join(row)
    values = ", ".join(f":{k}" for k in row)
    return f"INSERT INTO public.cps_commission_entries ({columns}) VALUES ({values})", row


async def test_an_entrys_terms_must_be_its_own_deals(db):
    entry = await _one_entry(db)
    _, other_terms = await _live_deal(domains=("other.example",))
    with pytest.raises(Exception, match="not this deal's approved terms|fk_cps_commission_entries_terms"):
        await db.execute(
            "INSERT INTO public.cps_commission_entries (entry_id, source_kind, source_ref, confirmed_by, deal_id, "
            "terms_id, store_domain, sold_at, currency, basis_status, rate_bp, agent_share_bp, window_ends_at) "
            "VALUES ('cpse_" + "e" * 24 + "', 'a2a', 'ap_other', 'our_rail', :deal, :terms, 'brand.example', now(), "
            "'USD', 'unknown', 800, 2000, now())", {"deal": entry["deal_id"], "terms": other_terms})


async def test_an_unknown_basis_is_never_invoiced(db):
    await _live_deal()
    await _a2a_sale(shipping=None)
    await accrual.run_once(_later(24 * 31))
    with pytest.raises(Exception, match="ck_cps_commission_entries_unknown_never_billed"):
        await db.execute("UPDATE public.cps_commission_entries SET stage = 'invoiced'")


# ── readiness, the down file, the search_path, a dump and restore ───────────────────────────────────────────────

class _Undo(Exception):
    pass


async def _ledger_ready_when(*statements):
    from db.database import database

    answer = None
    try:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
            answer = await accrual.ledger_ready()
            raise _Undo
    except _Undo:
        pass
    return answer


async def test_314_applied_whole_is_ready_and_each_missing_guard_makes_it_not_ready(db):
    assert await accrual.ledger_ready()
    for name in accrual.TRIGGERS:
        assert not await _ledger_ready_when(f"ALTER TABLE public.cps_commission_entries DISABLE TRIGGER {name}"), name
        assert not await _ledger_ready_when(
            f"ALTER TABLE public.cps_commission_entries ENABLE REPLICA TRIGGER {name}"), name
        assert await _ledger_ready_when(f"ALTER TABLE public.cps_commission_entries ENABLE ALWAYS TRIGGER {name}")
        assert not await _ledger_ready_when(f"DROP TRIGGER {name} ON public.cps_commission_entries"), name
    for weakening in ("ALTER TABLE public.cps_commission_entries DROP CONSTRAINT ck_cps_commission_entries_arithmetic",
                      "ALTER TABLE public.cps_commission_entries DROP CONSTRAINT fk_cps_commission_entries_terms",
                      "ALTER FUNCTION public.cps_commission_entries_insert_guard() RESET search_path",
                      "CREATE OR REPLACE FUNCTION public.cps_commission_entries_guard() RETURNS trigger LANGUAGE "
                      "plpgsql SET search_path = pg_catalog, pg_temp AS $fn$ BEGIN RETURN NEW; END; $fn$",
                      "ALTER TABLE public.cps_deal_events DISABLE TRIGGER cps_deal_events_immutable",
                      # Review 3: an extra trigger after the guards could rewrite what they checked.
                      "CREATE TRIGGER zz_extra BEFORE INSERT ON public.cps_commission_entries FOR EACH ROW EXECUTE "
                      "FUNCTION public.cps_refuse_mutation()",
                      # Review 4: a rule could drop an INSERT, and row security hide rows, without an error.
                      "CREATE RULE zz_drop AS ON INSERT TO public.cps_commission_entries DO INSTEAD NOTHING",
                      "ALTER TABLE public.cps_commission_entries ENABLE ROW LEVEL SECURITY",
                      "ALTER TABLE public.cps_commission_entries FORCE ROW LEVEL SECURITY"):
        assert not await _ledger_ready_when(weakening), weakening
    await db.execute("ALTER TABLE public.cps_commission_entries DISABLE TRIGGER cps_commission_entries_guarded")
    assert (await accrual.run_once(_later()))["skipped"] == "ledger_not_set_up"
    await db.execute("ALTER TABLE public.cps_commission_entries ENABLE TRIGGER cps_commission_entries_guarded")
    assert await accrual.ledger_ready()


async def test_314_down_refuses_while_an_entry_exists_and_drops_everything_once_empty(db):
    await _one_entry(db)
    with pytest.raises(Exception, match="314 down refused"):
        await db.execute(_DOWN_314.read_text("utf-8"))
    assert await accrual.ledger_ready()
    await db.execute(_DROP_CPS)
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from db.merchant_onboarding import merchant_onboarding

    await db.execute(str(CreateTable(merchant_onboarding).compile(dialect=postgresql.dialect())))
    await _staff_tables(db)
    await _apply(db, _UP_311, _UP_314)
    await db.execute(_DOWN_314.read_text("utf-8"))
    left = await db.fetch_one(
        "SELECT (SELECT COUNT(*) FROM pg_catalog.pg_class WHERE relname = 'cps_commission_entries') AS tables, "
        "(SELECT COUNT(*) FROM pg_catalog.pg_class WHERE relname = 'uq_cps_deal_terms_terms_deal') AS indexes, "
        "(SELECT COUNT(*) FROM pg_catalog.pg_proc WHERE proname LIKE 'cps\\_commission\\_entries%') AS functions")
    # 311's (terms_id, deal_id) key is 311's: it stays.
    assert (left["tables"], left["indexes"], left["functions"]) == (0, 1, 0)
    assert await cps_deals.deals_ready() and not await accrual.ledger_ready()
    await _apply(db, _UP_314)
    await _apply(db, _UP_314)  # and again: every statement may be re-run
    assert await accrual.ledger_ready()


async def test_314_down_waits_for_an_entry_being_written_and_then_refuses(db):
    """As 311's: the down file locks the table before its check. Without the lock its check reads an empty table,
    then its DROP waits for the writer and drops the entry the writer committed."""
    import asyncpg

    from db.database import database

    await _live_deal()
    await _a2a_sale()
    entry = {}
    try:
        async with database.transaction():  # the entry a run would write, rolled back
            await accrual.run_once(_later())
            entry.update((await _entries(db))[0])
            raise _Undo
    except _Undo:
        pass
    row = _row(entry, entry_id=entry["entry_id"], source_ref=entry["source_ref"])
    columns = ", ".join(row)
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    writer, down = await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
        tx = writer.transaction()
        await tx.start()
        await writer.execute(f"INSERT INTO public.cps_commission_entries ({columns}) VALUES ({marks})", *row.values())
        racing = asyncio.create_task(down.execute(_DOWN_314.read_text("utf-8")))
        await asyncio.sleep(0.5)
        assert not racing.done(), "the down file waits for the writer"
        await tx.commit()
        with pytest.raises(asyncpg.RaiseError, match="314 down refused"):
            await racing
    finally:
        await writer.close()
        await down.close()
    assert [e["entry_id"] for e in await _entries(db)] == [entry["entry_id"]]


async def test_314_holds_under_an_empty_search_path_and_a_temporary_twin_never_takes_an_entry(db):
    from db.database import database

    await _live_deal()
    await _a2a_sale()
    async with database.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL search_path = ''")
            for statement in _statements(_UP_314):
                await conn.execute(statement)
            await conn.execute("SET LOCAL search_path = pg_temp, public")
            await conn.execute("CREATE TEMPORARY TABLE cps_commission_entries "
                               "(LIKE public.cps_commission_entries INCLUDING ALL)")
            summary = await accrual.run_once(_later())
            assert summary["written"]["a2a"] == 1, summary
            assert (await conn.fetch_one("SELECT COUNT(*) AS n FROM pg_temp.cps_commission_entries"))["n"] == 0
            assert (await conn.fetch_one("SELECT COUNT(*) AS n FROM public.cps_commission_entries"))["n"] == 1
            with pytest.raises(Exception, match="never deleted"):
                async with conn.transaction():
                    await conn.execute("DELETE FROM public.cps_commission_entries")


async def test_314_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database(db):
    import asyncpg

    entry = await _one_entry(db)
    before = {r["name"]: r["def"] for r in await db.fetch_all(CPS_CONSTRAINT_DEFS_SQL)}
    assert any(n.startswith("cps_commission_entries.") for n in before) and any(n.startswith("cps_deals.") for n in before)
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    base, _, name = dsn.rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_314dst"
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([dump, "-Fc", "--no-owner", "--no-privileges", f"{base}/{name}"],
                              capture_output=True, check=True).stdout
        done = subprocess.run([restore, "--exit-on-error", "--no-owner", "--no-privileges", "-d", f"{base}/{dst}"],
                              input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        conn = await asyncpg.connect(f"{base}/{dst}")
        try:
            # 311's and 314's constraints print back exactly as migrated: a restored copy reads the reviewed shape.
            after = {r["name"]: r["def"] for r in await conn.fetch(CPS_CONSTRAINT_DEFS_SQL)}
            assert after == before
            got = await conn.fetchrow("SELECT commission_minor, stage FROM public.cps_commission_entries "
                                      "WHERE entry_id = $1", entry["entry_id"])
            assert (got["commission_minor"], got["stage"]) == (144, "pending")
            for statement in ("UPDATE public.cps_commission_entries SET commission_minor = 1",
                              "UPDATE public.cps_commission_entries SET stage = 'paid', approved_at = now()",
                              "DELETE FROM public.cps_commission_entries",
                              "TRUNCATE public.cps_commission_entries"):
                with pytest.raises(asyncpg.PostgresError):
                    await conn.execute(statement)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    "INSERT INTO public.cps_commission_entries SELECT 'cpse_' || repeat('c', 24), source_kind, "
                    "source_ref, confirmed_by, deal_id, terms_id, store_domain, agent_id, sold_at, currency, "
                    "basis_status, basis_minor, rate_bp, commission_minor, agent_share_bp, agent_share_minor, "
                    "window_ends_at FROM public.cps_commission_entries LIMIT 1")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO public.cps_commission_entries (entry_id, source_kind, source_ref, confirmed_by, "
                    "deal_id, terms_id, store_domain, sold_at, currency, basis_status, basis_minor, rate_bp, "
                    "commission_minor, agent_share_bp, agent_share_minor, window_ends_at) SELECT "
                    "'cpse_' || repeat('d', 24), 'reap', 'r_x', 'our_rail', deal_id, terms_id, store_domain, sold_at, "
                    "currency, 'known', 1000, 800, 81, 2000, 16, window_ends_at "
                    "FROM public.cps_commission_entries LIMIT 1")
        finally:
            await conn.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()
