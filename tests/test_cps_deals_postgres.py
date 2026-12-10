"""services/cps_deals on real Postgres, with migration 311 applied as the gated one-off applies it (the file itself):
the deal rules as the service keeps them AND as the database keeps them when the service is bypassed, readiness,
the down file, an empty search_path, and a real pg_dump and pg_restore.

    DATABASE_URL=postgresql://postgres@localhost:5432/cpsdeals_test_dialect_check \\
        python -m pytest tests/test_cps_deals_postgres.py
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import subprocess
from pathlib import Path

import pytest

from services import cps_deals
from services.cps_deals import DealError
from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/311_cps_deals.sql"
_DOWN = _ROOT / "db/migrations/down/311_cps_deals_down.sql"
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DROP = ("DROP TABLE IF EXISTS public.cps_deal_events, public.cps_deal_terms_decisions, public.cps_deal_terms, "
         "public.cps_deal_domains, public.cps_deals, public.merchant_onboarding CASCADE")

ALICE, BOB = "staff_alice", "staff_bob"
TERMS = {"base_rate_bp": 800, "category_rates": {"skincare": 1000}, "return_window_days": 30,
         "invoice_currency": "USD", "payment_due_days": 30, "agent_share_bp": 2000}


def _statements(path: Path):
    from db.sql_migrations import split_statements

    return split_statements(path.read_text("utf-8"))


async def _apply_311(db):
    for statement in _statements(_UP):
        await db.execute(statement)


@pytest.fixture(autouse=True)
async def db():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from db.database import database
    from db.merchant_onboarding import merchant_onboarding

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute(_DROP)
        await database.execute(str(CreateTable(merchant_onboarding).compile(dialect=postgresql.dialect())))
        await _apply_311(database)
        yield database
    finally:
        try:
            await database.execute(_DROP)
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _refused(call, *args):
    with pytest.raises(DealError) as caught:
        await call(*args)
    return caught.value.status, caught.value.code


async def _deal(domains=("shop.example.com",), name="Example Store"):
    return (await cps_deals.create_deal(ALICE, {"display_name": name, "domains": list(domains)}))["deal"]["deal_id"]


async def _live_deal(domains=("shop.example.com",)):
    deal_id = await _deal(domains)
    terms_id = (await cps_deals.propose_terms(ALICE, deal_id, TERMS))["terms"][-1]["terms_id"]
    await cps_deals.decide_terms(BOB, deal_id, terms_id, "approve")
    await cps_deals.change_status(ALICE, deal_id, "go_live")
    return deal_id, terms_id


# ── the rules, through the service ──────────────────────────────────────────────────────────────────────────────

async def test_311_applied_whole_is_ready_and_each_missing_guard_makes_it_not_ready(db):
    assert await cps_deals.deals_ready()
    for table, names in cps_deals.TRIGGERS.items():
        for name in names:
            await db.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {name}")
            assert not await cps_deals.deals_ready(), name
            await db.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {name}")
            await db.execute(f"DROP TRIGGER {name} ON public.{table}")
            assert not await cps_deals.deals_ready(), name
            await _apply_311(db)
            assert await cps_deals.deals_ready()
    await db.execute("DROP TABLE public.cps_deal_events")
    assert not await cps_deals.deals_ready()


async def test_a_deal_goes_from_draft_to_live_only_with_second_person_terms_and_a_domain():
    deal_id = await _deal()
    assert await _refused(cps_deals.change_status, ALICE, deal_id, "go_live") == (409, "approved_terms_required")
    detail = await cps_deals.propose_terms(ALICE, deal_id, TERMS)
    terms_id = detail["terms"][0]["terms_id"]
    assert detail["terms"][0]["decision"] is None and detail["terms"][0]["in_force"] is False
    assert await _refused(cps_deals.propose_terms, BOB, deal_id, TERMS) == (409, "terms_pending")
    assert await _refused(cps_deals.decide_terms, ALICE, deal_id, terms_id, "approve") == (403, "second_person_required")
    assert await _refused(cps_deals.decide_terms, BOB, deal_id, terms_id, "withdraw") == (403, "only_the_proposer_withdraws")
    assert await _refused(cps_deals.decide_terms, ALICE, deal_id, terms_id, "reject") == (403, "proposer_withdraws_instead")
    detail = await cps_deals.decide_terms(BOB, deal_id, terms_id, "approve")
    [terms] = detail["terms"]
    assert terms["in_force"] and terms["decision"]["decided_by"] == BOB and terms["proposed_by"] == ALICE
    assert terms["category_rates"] == {"skincare": 1000} and terms["basis"] == cps_deals.BASIS
    assert await _refused(cps_deals.decide_terms, BOB, deal_id, terms_id, "reject") == (409, "terms_already_decided")
    detail = await cps_deals.change_status(BOB, deal_id, "go_live")
    assert detail["deal"]["status"] == "live"
    assert [(e["kind"], e["actor"]) for e in detail["history"]] == [
        ("created", ALICE), ("domain_added", ALICE), ("terms_proposed", ALICE), ("terms_approved", BOB),
        ("went_live", BOB)]


async def test_new_terms_take_over_only_once_approved_and_old_terms_stay_on_record():
    deal_id, first = await _live_deal()
    detail = await cps_deals.propose_terms(BOB, deal_id, {**TERMS, "base_rate_bp": 1200})
    second = detail["terms"][-1]["terms_id"]
    assert [t["in_force"] for t in detail["terms"]] == [True, False]
    detail = await cps_deals.decide_terms(ALICE, deal_id, second, "approve")
    assert [(t["terms_id"], t["in_force"], t["base_rate_bp"]) for t in detail["terms"]] == [
        (first, False, 800), (second, True, 1200)]
    listed = (await cps_deals.list_deals())["deals"][0]
    assert listed["terms_in_force"]["terms_id"] == second and listed["terms_pending"] is False
    third = (await cps_deals.propose_terms(ALICE, deal_id, {**TERMS, "base_rate_bp": 0}))["terms"][-1]["terms_id"]
    assert (await cps_deals.list_deals())["deals"][0]["terms_pending"] is True
    detail = await cps_deals.decide_terms(ALICE, deal_id, third, "withdraw")
    assert detail["terms"][-1]["decision"]["decision"] == "withdrawn" and detail["terms"][1]["in_force"]


async def test_a_domain_is_held_by_one_deal_at_a_time_until_its_deal_ends():
    first, _ = await _live_deal(("shop.example.com", "example.org"))
    assert await _refused(_deal, ("WWW.Shop.Example.com",)) == (409, "domain_held_by_another_deal")
    other = await _deal(("other.example.net",))
    assert await _refused(cps_deals.add_domain, BOB, other, "example.org") == (409, "domain_held_by_another_deal")
    assert await _refused(cps_deals.add_domain, BOB, first, "example.org") == (409, "domain_already_held")
    # The refused create left nothing behind: no deal, no domain, no event.
    assert len((await cps_deals.list_deals())["deals"]) == 2
    detail = await cps_deals.change_status(BOB, first, "end")
    assert detail["deal"]["status"] == "ended" and all(d["released_at"] for d in detail["domains"])
    assert sorted(e["domain"] for e in detail["history"] if e["kind"] == "domain_released") == [
        "example.org", "shop.example.com"]
    await cps_deals.add_domain(BOB, other, "example.org")
    for call, args in ((cps_deals.add_domain, (BOB, first, "new.example.com")),
                       (cps_deals.propose_terms, (BOB, first, TERMS)),
                       (cps_deals.change_status, (BOB, first, "resume"))):
        assert await _refused(call, *args) == (409, "deal_ended")


async def test_a_live_deal_keeps_a_domain_and_statuses_move_only_along_their_lines():
    deal_id, _ = await _live_deal(("shop.example.com", "example.org"))
    await cps_deals.release_domain(BOB, deal_id, "example.org")
    assert await _refused(cps_deals.release_domain, BOB, deal_id, "shop.example.com") == (409, "live_deal_needs_a_domain")
    assert await _refused(cps_deals.release_domain, BOB, deal_id, "example.org") == (409, "live_deal_needs_a_domain")
    assert await _refused(cps_deals.change_status, BOB, deal_id, "resume") == (409, "status_does_not_allow_this")
    assert (await cps_deals.change_status(BOB, deal_id, "pause"))["deal"]["status"] == "paused"
    assert await _refused(cps_deals.release_domain, BOB, deal_id, "example.org") == (404, "domain_not_held")
    await cps_deals.release_domain(BOB, deal_id, "shop.example.com")
    assert await _refused(cps_deals.change_status, BOB, deal_id, "resume") == (409, "domain_required")
    await cps_deals.add_domain(BOB, deal_id, "example.org")
    assert (await cps_deals.change_status(BOB, deal_id, "resume"))["deal"]["status"] == "live"
    assert await _refused(cps_deals.get_deal, "cpsd_" + "0" * 24) == (404, "deal_not_found")


async def test_a_merchant_link_must_name_a_real_merchant(db):
    assert await _refused(cps_deals.create_deal, ALICE, {"display_name": "X", "domains": ["x.example.com"],
                                                         "merchant_id": "merch_1"}) == (400, "merchant_not_found")
    await db.execute("INSERT INTO public.merchant_onboarding (merchant_id, business_name, contact_email) VALUES ('merch_1', 'X', 'owner@example.test')")
    detail = await cps_deals.create_deal(ALICE, {"display_name": "X", "domains": ["x.example.com"],
                                                 "merchant_id": "merch_1", "contract_signed_on": "2026-12-01"})
    assert detail["deal"]["merchant_id"] == "merch_1" and detail["deal"]["contract_signed_on"] == "2026-12-01"


async def test_two_writers_racing_for_one_domain_leave_it_with_one_deal(db):
    a, b = await _deal(("a.example.com",)), await _deal(("b.example.com",))
    # Each in a fresh context, as two requests arrive: `databases` keeps a task's connection in a context variable,
    # so tasks that inherit this test's context would share its connection, and with it one transaction.
    racers = [asyncio.create_task(cps_deals.add_domain(who, deal, "race.example.com"), context=contextvars.Context())
              for who, deal in ((ALICE, a), (BOB, b))]
    results = await asyncio.gather(*racers, return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    [won] = [r for r in results if isinstance(r, dict)]
    assert "race.example.com" in [d["domain"] for d in won["domains"]]
    [refusal] = [r for r in results if not isinstance(r, dict)]
    assert isinstance(refusal, DealError) and refusal.code == "domain_held_by_another_deal"
    rows = await db.fetch_all("SELECT deal_id FROM public.cps_deal_domains WHERE domain = 'race.example.com'")
    assert len(rows) == 1


# ── the same rules when the service is bypassed ─────────────────────────────────────────────────────────────────

async def test_the_database_keeps_the_rules_without_the_service(db):
    deal_id, terms_id = await _live_deal()
    pending = (await cps_deals.propose_terms(ALICE, deal_id, TERMS))["terms"][-1]["terms_id"]
    refusals = {
        "self-approval": f"INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, decided_by) "
                         f"VALUES ('{pending}', '{ALICE}', 'approved', '{ALICE}')",
        "a forged proposer": f"INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, decided_by) "
                             f"VALUES ('{pending}', '{BOB}', 'approved', '{ALICE}')",
        "a withdrawal by another": f"INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, "
                                   f"decided_by) VALUES ('{pending}', '{ALICE}', 'withdrawn', '{BOB}')",
        "a second decision": f"INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, decided_by) "
                             f"VALUES ('{terms_id}', '{ALICE}', 'rejected', '{BOB}')",
        "an edited rate": "UPDATE public.cps_deal_terms SET base_rate_bp = 1",
        "a deleted proposal": f"DELETE FROM public.cps_deal_terms WHERE terms_id = '{pending}'",
        "an edited decision": "UPDATE public.cps_deal_terms_decisions SET decided_by = 'x'",
        "an edited event": "UPDATE public.cps_deal_events SET actor = 'x'",
        "a deleted event": "DELETE FROM public.cps_deal_events",
        "a truncated history": "TRUNCATE public.cps_deal_events",
        "a deleted deal": "DELETE FROM public.cps_deals",
        "a truncated deal table": "TRUNCATE public.cps_deals CASCADE",
        "a renamed deal": "UPDATE public.cps_deals SET display_name = 'Other'",
        "a deleted domain": "DELETE FROM public.cps_deal_domains",
        "an unreleased domain moved": f"UPDATE public.cps_deal_domains SET deal_id = '{deal_id}', released_at = NULL",
        "a second holder": f"INSERT INTO public.cps_deal_domains (deal_id, domain) VALUES ('{deal_id}', "
                           "'shop.example.com')",
        "a www domain": f"INSERT INTO public.cps_deal_domains (deal_id, domain) VALUES ('{deal_id}', 'www.x.example')",
        "an email as actor": f"INSERT INTO public.cps_deal_events (deal_id, kind, actor) VALUES ('{deal_id}', 'paused', "
                             "'a@example.test')",
        "another basis": f"INSERT INTO public.cps_deal_terms (terms_id, deal_id, base_rate_bp, basis, return_window_days, "
                         f"invoice_currency, payment_due_days, agent_share_bp, proposed_by) VALUES ('cpst_{'c' * 24}', "
                         f"'{deal_id}', 1, 'order_total', 1, 'USD', 1, 1, '{ALICE}')",
    }
    for what, statement in refusals.items():
        with pytest.raises(Exception):
            await db.execute(statement)
        assert await cps_deals.deals_ready(), what
    await cps_deals.change_status(BOB, deal_id, "end")
    with pytest.raises(Exception, match="an ended deal never changes"):
        await db.execute("UPDATE public.cps_deals SET status = 'live'")
    with pytest.raises(Exception, match="changes once"):
        await db.execute("UPDATE public.cps_deal_domains SET released_at = CURRENT_TIMESTAMP")


_PAST = "TIMESTAMPTZ '2020-01-01 00:00:00+00'"
_AHEAD = "TIMESTAMPTZ '2100-01-01 00:00:00+00'"


async def _now(db):
    return (await db.fetch_one("SELECT CURRENT_TIMESTAMP AS t"))["t"]


async def test_a_row_written_past_the_service_starts_in_its_first_state_and_on_the_databases_clock(db):
    """Review: an INSERT is guarded too. The commission ledger (314) reads holds, approvals and the history's dates
    to decide which sales a deal earns on, so none of them can be inserted in a later state or with a chosen date."""
    deal_id, terms_id = await _live_deal()
    refused = {
        "a deal inserted live": ("INSERT INTO public.cps_deals (deal_id, display_name, status, created_by) "
                                 f"VALUES ('cpsd_{'e' * 24}', 'X', 'live', '{ALICE}')", "created draft"),
        "a domain inserted released": (f"INSERT INTO public.cps_deal_domains (deal_id, domain, released_at) VALUES "
                                       f"('{deal_id}', 'late.example.com', CURRENT_TIMESTAMP)", "added held"),
        "a second went_live": (f"INSERT INTO public.cps_deal_events (deal_id, kind, actor) VALUES ('{deal_id}', "
                               f"'went_live', '{BOB}')", "does not follow"),
        "a resume while live": (f"INSERT INTO public.cps_deal_events (deal_id, kind, actor) VALUES ('{deal_id}', "
                                f"'resumed', '{BOB}')", "does not follow"),
        "a pause entry on a live deal": (f"INSERT INTO public.cps_deal_events (deal_id, kind, actor) VALUES "
                                         f"('{deal_id}', 'paused', '{BOB}')", "does not follow"),
        "a pause with no history entry": ("UPDATE public.cps_deals SET status = 'paused'", "not what the deal's history"),
        "a live deal's last domain released": ("UPDATE public.cps_deal_domains SET released_at = CURRENT_TIMESTAMP",
                                               "a live deal keeps a domain"),
    }
    for what, (statement, words) in refused.items():
        with pytest.raises(Exception, match=words):
            await db.execute(statement)
        assert await cps_deals.deals_ready(), what
    # Dates are the database's, whatever the writer sends.
    draft = await _deal(domains=("dated.example.com",), name="Dated")
    await db.execute(f"INSERT INTO public.cps_deal_domains (deal_id, domain, held_from) VALUES ('{draft}', "
                     f"'backdated.example.com', {_PAST})")
    await db.execute(f"INSERT INTO public.cps_deal_terms (terms_id, deal_id, base_rate_bp, basis, return_window_days, "
                     f"invoice_currency, payment_due_days, agent_share_bp, proposed_by, proposed_at) VALUES "
                     f"('cpst_{'d' * 24}', '{draft}', 800, 'item_price_before_tax_and_shipping', 30, 'USD', 30, 0, "
                     f"'{ALICE}', {_PAST})")
    await db.execute(f"INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, decided_by, "
                     f"decided_at) VALUES ('cpst_{'d' * 24}', '{ALICE}', 'approved', '{BOB}', {_PAST})")
    await db.execute(f"INSERT INTO public.cps_deal_events (deal_id, kind, actor, at) VALUES ('{draft}', "
                     f"'domain_added', '{ALICE}', {_AHEAD})")
    floor = (await _now(db)).replace(year=2026, month=1, day=1)
    got = await db.fetch_one(
        "SELECT (SELECT MIN(held_from) FROM public.cps_deal_domains WHERE deal_id = :d) AS held, "
        "(SELECT proposed_at FROM public.cps_deal_terms WHERE terms_id = :t) AS proposed, "
        "(SELECT decided_at FROM public.cps_deal_terms_decisions WHERE terms_id = :t) AS decided, "
        "(SELECT MAX(at) FROM public.cps_deal_events WHERE deal_id = :d) AS at",
        {"d": draft, "t": "cpst_" + "d" * 24})
    for name in ("held", "proposed", "decided"):
        assert got[name] > floor, name
    assert got["at"].year < 2100
    # A release is dated now, whatever the writer sends: a hold cannot be stretched past its release.
    await db.execute(f"UPDATE public.cps_deal_domains SET released_at = {_AHEAD} "
                     f"WHERE deal_id = '{draft}' AND domain = 'backdated.example.com'")
    released = (await db.fetch_one("SELECT released_at FROM public.cps_deal_domains WHERE domain = "
                                   "'backdated.example.com'"))["released_at"]
    assert released.year < 2100
    # Status lines, held by the database: a draft cannot pause, and goes live only with terms and a domain.
    with pytest.raises(Exception, match="cannot become"):
        await db.execute(f"UPDATE public.cps_deals SET status = 'paused' WHERE deal_id = '{draft}'")
    untermed = (await cps_deals.create_deal(ALICE, {"display_name": "No terms", "domains": ["noterms.example.com"]}))[
        "deal"]["deal_id"]
    with pytest.raises(Exception, match="only with approved terms"):
        await db.execute(f"UPDATE public.cps_deals SET status = 'live' WHERE deal_id = '{untermed}'")
    # An ended deal takes no domain and no terms.
    await cps_deals.change_status(BOB, deal_id, "end")
    with pytest.raises(Exception, match="takes no domain"):
        await db.execute(f"INSERT INTO public.cps_deal_domains (deal_id, domain) VALUES ('{deal_id}', 'x2.example.com')")
    with pytest.raises(Exception, match="takes no terms"):
        await db.execute(f"INSERT INTO public.cps_deal_terms (terms_id, deal_id, base_rate_bp, basis, "
                         f"return_window_days, invoice_currency, payment_due_days, agent_share_bp, proposed_by) VALUES "
                         f"('cpst_{'f' * 24}', '{deal_id}', 1, 'item_price_before_tax_and_shipping', 1, 'USD', 1, 1, "
                         f"'{ALICE}')")
    assert terms_id


async def test_a_dated_row_must_commit_within_60_seconds_of_its_transactions_start(db):
    """CURRENT_TIMESTAMP is the transaction's start: a transaction held open would date an approval (or a hold, a
    release, a status entry) before anyone could see it. 311 refuses such a commit. Three transactions, one per
    dated table, each really held open 61 seconds, side by side (one minute in all)."""
    from db.database import database

    deal_id = await _deal(domains=("slow.example.com",), name="Slow")
    terms_id = (await cps_deals.propose_terms(ALICE, deal_id, TERMS))["terms"][-1]["terms_id"]
    statements = {
        "cps_deal_terms_decisions": f"INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, "
                                    f"decided_by) VALUES ('{terms_id}', '{ALICE}', 'approved', '{BOB}')",
        "cps_deal_domains": f"INSERT INTO public.cps_deal_domains (deal_id, domain) VALUES ('{deal_id}', "
                            "'late.example.com')",
        "cps_deal_events": f"INSERT INTO public.cps_deal_events (deal_id, kind, actor, domain) VALUES ('{deal_id}', "
                           f"'domain_added', '{ALICE}', 'x.example.com')",
    }

    async def held_open(statement):
        try:
            async with database.connection() as conn:
                async with conn.transaction():
                    await conn.execute(statement)
                    await conn.execute("SELECT pg_sleep(61)")
        except Exception as exc:  # noqa: BLE001 - the refusal is the answer
            return str(exc)
        return "committed"

    answers = await asyncio.gather(*(asyncio.create_task(held_open(sql), context=contextvars.Context())
                                     for sql in statements.values()))
    for table, answer in zip(statements, answers):
        assert f"{table}: a dated row must commit within 60 seconds" in answer, (table, answer)
    got = await db.fetch_one(
        "SELECT (SELECT COUNT(*) FROM public.cps_deal_terms_decisions WHERE terms_id = :t) AS decisions, "
        "(SELECT COUNT(*) FROM public.cps_deal_domains WHERE domain = 'late.example.com') AS domains, "
        "(SELECT COUNT(*) FROM public.cps_deal_events WHERE domain = 'x.example.com') AS events", {"t": terms_id})
    assert (got["decisions"], got["domains"], got["events"]) == (0, 0, 0)


async def test_ending_a_live_deal_releases_its_domains_after_the_status_and_its_entry(db):
    deal_id, _ = await _live_deal(domains=("one.example.com", "two.example.com"))
    await cps_deals.change_status(BOB, deal_id, "end")
    kinds = [r["kind"] for r in await db.fetch_all(
        "SELECT kind FROM public.cps_deal_events WHERE deal_id = :d ORDER BY event_id", {"d": deal_id})]
    assert kinds[-3:] == ["ended", "domain_released", "domain_released"]
    assert (await db.fetch_one("SELECT COUNT(*) AS n FROM public.cps_deal_domains WHERE deal_id = :d AND "
                               "released_at IS NULL", {"d": deal_id}))["n"] == 0


# ── 311 itself: down, an empty search_path and a temporary twin, a real dump and restore ────────────────────────

async def test_311_down_refuses_while_a_deal_exists_and_drops_everything_once_empty(db):
    await _deal()
    with pytest.raises(Exception, match="311 down refused"):
        await db.execute(_DOWN.read_text("utf-8"))
    assert await cps_deals.deals_ready()
    await db.execute(_DROP)
    await _apply_311(db)
    await db.execute(_DOWN.read_text("utf-8"))
    left = await db.fetch_one(
        "SELECT (SELECT COUNT(*) FROM pg_catalog.pg_class WHERE relname LIKE 'cps\\_deal%') AS tables, "
        "(SELECT COUNT(*) FROM pg_catalog.pg_proc WHERE proname LIKE 'cps\\_%') AS functions")
    assert (left["tables"], left["functions"]) == (0, 0)
    await _apply_311(db)
    await _apply_311(db)  # and again: every statement may be re-run
    assert await cps_deals.deals_ready()


async def test_311_holds_under_an_empty_search_path_and_a_temporary_twin_never_takes_a_deal(db):
    from db.database import database

    async with database.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL search_path = ''")
            for statement in _statements(_UP):
                await conn.execute(statement)
            await conn.execute("SET LOCAL search_path = pg_temp, public")
            await conn.execute("CREATE TEMPORARY TABLE cps_deals (LIKE public.cps_deals)")
            await conn.execute("CREATE TEMPORARY TABLE cps_deal_events (LIKE public.cps_deal_events)")
            deal_id = (await cps_deals.create_deal(ALICE, {"display_name": "T", "domains": ["t.example.com"]}))[
                "deal"]["deal_id"]
            assert (await conn.fetch_one("SELECT COUNT(*) AS n FROM pg_temp.cps_deals"))["n"] == 0
            assert (await conn.fetch_one("SELECT COUNT(*) AS n FROM pg_temp.cps_deal_events"))["n"] == 0
            assert (await conn.fetch_one(
                "SELECT COUNT(*) AS n FROM public.cps_deal_events WHERE deal_id = :d", {"d": deal_id}))["n"] == 2
            with pytest.raises(Exception, match="append-only"):
                async with conn.transaction():
                    await conn.execute("UPDATE public.cps_deal_events SET actor = 'x'")


async def test_311_survives_a_real_pg_dump_and_pg_restore_into_an_empty_database(db):
    import asyncpg

    deal_id, terms_id = await _live_deal()
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    dump, restore = os.path.join(bin_dir, "pg_dump"), os.path.join(bin_dir, "pg_restore")
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    base, _, name = dsn.rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_311dst"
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
            assert await conn.fetchval("SELECT status FROM public.cps_deals WHERE deal_id = $1", deal_id) == "live"
            assert await conn.fetchval("SELECT decided_by FROM public.cps_deal_terms_decisions WHERE terms_id = $1",
                                       terms_id) == BOB
            assert await conn.fetchval("SELECT COUNT(*) FROM public.cps_deal_events") == 5
            for statement in ("UPDATE public.cps_deal_terms SET base_rate_bp = 1", "DELETE FROM public.cps_deal_events",
                              "DELETE FROM public.cps_deals"):
                with pytest.raises(asyncpg.PostgresError):
                    await conn.execute(statement)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute("INSERT INTO public.cps_deal_domains (deal_id, domain) "
                                   "SELECT deal_id, domain FROM public.cps_deal_domains LIMIT 1")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, "
                                   "decided_by) SELECT terms_id, proposed_by, 'approved', proposed_by "
                                   "FROM public.cps_deal_terms LIMIT 1")
            nxt = await conn.fetchval("INSERT INTO public.cps_deal_events (deal_id, kind, actor, domain) "
                                      "VALUES ($1, 'domain_added', 'staff_x', 'z.example.com') RETURNING event_id",
                                      deal_id)
            assert nxt == 6  # the event sequence came back at its value
            # ... and the INSERT guards came back with the tables.
            with pytest.raises(asyncpg.RaiseError, match="does not follow"):
                await conn.execute("INSERT INTO public.cps_deal_events (deal_id, kind, actor) "
                                   "VALUES ($1, 'paused', 'staff_x')", deal_id)
            with pytest.raises(asyncpg.RaiseError, match="created draft"):
                await conn.execute("INSERT INTO public.cps_deals (deal_id, display_name, status, created_by) "
                                   "VALUES ('cpsd_' || repeat('9', 24), 'X', 'live', 'staff_x')")
            with pytest.raises(asyncpg.RaiseError, match="history"):
                await conn.execute("UPDATE public.cps_deals SET status = 'paused' WHERE deal_id = $1", deal_id)
        finally:
            await conn.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()
