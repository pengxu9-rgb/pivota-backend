"""Migration 304 (an agent's admission row, and seller_may_show) and its writer on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob. What only Postgres
can show:

  * MIGRATION 304 alters 303's table and drops nothing: it applies twice, fills `origin` with 'person' on the rows 303
    already holds and then drops the default (an insert that names no origin is refused); its down file refuses while
    any agent or held row exists, and otherwise reverts it.
  * EVERY CHECK, one bad field at a time, on an otherwise valid agent row; the evidence shape held to the same cases as
    the Python check (tests/seller_live_admission_cases.py), byte cap included; the expiry bounds.
  * EVERY TRIGGER: origin never changes; a hold is never cleared; a withdrawal is final; an agent row's decision time,
    creation time, key, tier and token never change, and its stage moves only live -> full in the full checks; an
    agent row is refused while a covering withdrawn or held row stands (a person may still insert), under an advisory
    lock that orders it against a concurrent withdrawal; an agent's transaction never inserts or updates a person's row.
  * seller_may_show over every case of tests/fixtures/seller_may_show_cases_v1.json, and that it calls 303's
    seller_exclusion_for_row (with the trimmed merchant id) rather than restating it.
  * THE WRITER (services/seller_admission/agent_admission.py, the real PostgresStore): admit, served, fail and
    unreadable (both held), marketplace, quarantined, test merchant, excluded, withdrawn after the full checks and
    never shown again, the decision token, a person's row never written, the expiries and the lapse, report, P1's
    admission_mode (narrowing writes always made); and the route on a bare app with the real switch and caller check.

This suite drops and rebuilds migrations 303 and 304's objects, so it runs only against a throwaway database:

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_seller_live_admission_test \\
        .venv/bin/python -m pytest tests/test_seller_live_admission_postgres.py

Planting an EXPIRED agent row needs time to pass: 304's insert trigger sets decided_at to the database's clock. The
test helper plants one with `SET LOCAL session_replication_role = replica` (the gate's user is a superuser), which skips
the triggers for that one insert only. THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one
process).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.seller_live_admission_cases import EVIDENCE_CASES, item, sized_evidence  # noqa: E402

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(
    not _IS_PG,
    reason="needs a Postgres DATABASE_URL: this is the production-dialect gate; see the module docstring",
)

_REPO = Path(__file__).resolve().parents[1]
_M303 = _REPO / "db/migrations/303_seller_admissions.sql"
_M303_DOWN = _REPO / "db/migrations/down/303_seller_admissions_down.sql"
_M304 = _REPO / "db/migrations/304_seller_admissions_agent_rows.sql"
_M304_DOWN = _REPO / "db/migrations/down/304_seller_admissions_agent_rows_down.sql"
_M134 = _REPO / "db/migrations/134_catalog_source_quarantine.sql"
_CASES = json.loads((_REPO / "tests/fixtures/seller_may_show_cases_v1.json").read_text(encoding="utf-8"))
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_")

DOMAIN = "examplestore.test"
HOST = "www.shop.examplestore.test"
BRAND = "Brand Alpha"
KEY = "brand alpha"
RETAILER = "bigretailer-example.test"
READ_AT = datetime(2026, 11, 29, 8, 30, 15, tzinfo=timezone.utc)

# merchant_stores is read by raw SQL everywhere in this repo and has no migration of its own, and the gate's files share
# one throwaway database. A sibling gate (tests/test_squarespace_ledger_postgres.py) builds it with
# CREATE TABLE IF NOT EXISTS (store_id PRIMARY KEY, merchant_id, platform, domain, status) and adds only its OTHER columns,
# so whichever file runs first must create at least that shape: a narrower table here left it without `platform` (CI on
# be#2984). Same CREATE as that file, then additive columns only; never dropped or rebuilt.
_MERCHANT_STORES_DDL = (
    "CREATE TABLE IF NOT EXISTS merchant_stores (store_id text PRIMARY KEY, merchant_id text, platform text, "
    "domain text, status text)",
    "ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS merchant_id text",
    "ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS platform text",
    "ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS domain text",
    "ALTER TABLE merchant_stores ADD COLUMN IF NOT EXISTS status text",
)
_OUR_DOMAINS = (DOMAIN, RETAILER, "pivota-review-demo-x.test", "otherstore.test")


def _assert_throwaway_database() -> None:
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(marker in dbname for marker in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop migration 303/304's tables in database {dbname!r}: throwaway databases only")


async def _apply(path: Path) -> None:
    from db.database import database
    from db.sql_migrations import split_statements

    for statement in split_statements(path.read_text("utf-8")):
        await database.execute(statement)


async def _clean_side_tables(database) -> None:
    for d in _OUR_DOMAINS:
        await database.execute("DELETE FROM catalog_source_quarantine WHERE lower(match_value) LIKE :d", {"d": f"%{d}"})
        await database.execute("DELETE FROM merchant_stores WHERE lower(coalesce(domain, '')) LIKE :d", {"d": f"%{d}"})


async def _drop_all(database) -> None:
    """Both migrations' objects, whatever rows they hold: the down files refuse to lose records, and this is a throwaway
    database."""
    await database.execute("DROP TABLE IF EXISTS public.seller_admission_seller_clears, public.seller_admissions, "
                           "public.seller_admission_settings CASCADE")
    await _apply(_M304_DOWN)
    async with database.transaction():  # one connection: 303's down file refuses to lose settings unless it is told to
        await database.execute("SET LOCAL pivota.destroy_seller_admissions = 'yes'")
        await _apply(_M303_DOWN)


@pytest.fixture
async def db():
    """Migrations 303 then 304, freshly applied on a database that holds neither, and dropped again afterwards. The
    quarantine table (migration 134) and merchant_stores are built when missing, our rows removed, and left there."""
    from db.database import database

    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await _drop_all(database)
    await _apply(_M303)
    await _apply(_M304)
    await _apply(_M134)
    for statement in _MERCHANT_STORES_DDL:
        await database.execute(statement)
    await _clean_side_tables(database)
    yield database
    await _clean_side_tables(database)
    await _drop_all(database)  # a sibling gate file that runs 303's down file must not meet 304's objects
    if not was_connected and database.is_connected:
        await database.disconnect()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _agent_row(**over: Any) -> Dict[str, Any]:
    now = _now()
    base = {
        "selling_domain": DOMAIN, "brand_key": KEY, "market": "US", "tier": "verified_retailer",
        "origin": "lane_request", "checks_stage": "live", "evidence": json.dumps([item()]),
        "decided_at": now, "expires_at": now + timedelta(hours=23),
    }
    base.update(over)
    return base


def _person_row(**over: Any) -> Dict[str, Any]:
    base = {"selling_domain": DOMAIN, "brand_key": KEY, "market": "US", "tier": "verified_retailer",
            "origin": "person", "evidence": "[]"}
    base.update(over)
    return base


_OMIT = object()


async def _insert(db, columns: Dict[str, Any]) -> int:
    columns = {k: v for k, v in columns.items() if v is not _OMIT}
    names = ", ".join(columns)
    params = ", ".join(
        "CAST(:evidence AS JSONB)" if k == "evidence" else
        "CAST(:covered_merchant_ids AS TEXT[])" if k == "covered_merchant_ids" else
        f":{k}"
        for k in columns
    )
    return int(await db.fetch_val(f"INSERT INTO seller_admissions ({names}) VALUES ({params}) RETURNING id", columns))


async def _plant_expired_agent(db, **over: Any) -> int:
    """An agent row decided two days ago, expired a day ago: the triggers are skipped for this one insert (time cannot
    pass in a test, and 304's insert trigger would set decided_at to now)."""
    decided = _now() - timedelta(days=2)
    cols = _agent_row(decided_at=decided, created_at=decided, expires_at=decided + timedelta(hours=24), **over)
    async with db.transaction():
        await db.execute("SET LOCAL session_replication_role = replica")
        rid = await _insert(db, cols)
    return rid


async def _refused_by(db, name: str, columns: Dict[str, Any]) -> None:
    with pytest.raises(Exception) as caught:
        await _insert(db, columns)
    assert name in str(caught.value), str(caught.value)


async def _update_refused(db, sql: str, values: Dict[str, Any], text: str) -> None:
    with pytest.raises(Exception) as caught:
        await db.execute(sql, values)
    assert text in str(caught.value), str(caught.value)


async def _count(db) -> int:
    return int(await db.fetch_val("SELECT COUNT(*) FROM seller_admissions"))


async def _row(db, row_id: int) -> Dict[str, Any]:
    return dict(await db.fetch_one("SELECT * FROM seller_admissions WHERE id = :id", {"id": row_id}))


# ── the migration ────────────────────────────────────────────────────────────────────────────────────────


async def test_the_columns_and_the_dropped_default(db):
    await _apply(_M304)  # a second apply is a no-op, not an error
    rows = await db.fetch_all(
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'seller_admissions' "
        "AND column_name IN ('origin', 'checks_stage', 'held_at', 'held_by', 'held_reason', 'decision_token_sha256') "
        "ORDER BY ordinal_position")
    assert [tuple(dict(r).values()) for r in rows] == [
        ("origin", "text", "NO", None),
        ("checks_stage", "text", "YES", None),
        ("held_at", "timestamp with time zone", "YES", None),
        ("held_by", "text", "YES", None),
        ("held_reason", "text", "YES", None),
        ("decision_token_sha256", "text", "YES", None),
    ]


async def test_an_insert_that_names_no_origin_is_refused(db):
    with pytest.raises(Exception) as caught:
        await _insert(db, _person_row(origin=_OMIT))
    assert "origin" in str(caught.value) and "null" in str(caught.value).lower()


async def test_rows_303_already_holds_are_a_persons(db):
    await _apply(_M304_DOWN)
    await db.execute(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier) "
        "VALUES ('examplestore.test', 'brand alpha', '*', 'excluded'), ('otherstore.test', '*', 'US', 'established')")
    await _apply(_M304)
    rows = await db.fetch_all("SELECT origin, checks_stage, held_at FROM seller_admissions ORDER BY id")
    assert [tuple(dict(r).values()) for r in rows] == [("person", None, None), ("person", None, None)]


async def test_the_down_file_reverts_304_and_keeps_303s_rows_then_it_applies_again(db):
    rid = await _insert(db, _person_row())
    await _apply(_M304_DOWN)
    cols = await db.fetch_all(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'seller_admissions' AND column_name IN "
        "('origin','checks_stage','held_at','held_by','held_reason','decision_token_sha256')")
    assert cols == []
    functions = await db.fetch_all(
        "SELECT proname FROM pg_proc WHERE proname IN ('seller_may_show', 'seller_may_show_detail', "
        "'seller_admission_agent_evidence_ok', 'seller_admission_withdrawal_stays_down', "
        "'seller_admissions_guard_update', 'seller_admissions_guard_insert')")
    assert functions == []
    assert await db.fetch_val("SELECT id FROM seller_admissions") == rid
    assert await db.fetch_val("SELECT seller_exclusion_for_row('examplestore.test', 'Brand Alpha', 'US', NULL)") is None
    await _apply(_M304_DOWN)  # a second run is a no-op
    await _apply(_M304)  # and up again: the person's row is a person's
    assert (await _row(db, rid))["origin"] == "person"
    await _insert(db, _agent_row(market="SG"))


@pytest.mark.parametrize("plant", ["agent", "held_person"])
async def test_the_down_file_refuses_while_agent_or_held_rows_exist(db, plant):
    if plant == "agent":
        await _insert(db, _agent_row())
    else:
        await _insert(db, _person_row(held_at=_now(), held_by="reviewer-a", held_reason="review"))
    with pytest.raises(Exception) as caught:
        await _apply(_M304_DOWN)
    assert "304 down refused" in str(caught.value)
    still = await db.fetch_val(
        "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'seller_admissions' AND column_name = 'origin'")
    assert still == 1


async def test_seller_may_show_is_stable_and_the_evidence_check_immutable(db):
    rows = await db.fetch_all(
        "SELECT proname, CAST(provolatile AS TEXT) AS v FROM pg_proc WHERE proname IN "
        "('seller_may_show', 'seller_may_show_detail', 'seller_admission_agent_evidence_ok', "
        "'seller_admission_withdrawal_stays_down')")
    assert {r["proname"]: r["v"] for r in rows} == {
        "seller_may_show": "s", "seller_may_show_detail": "s", "seller_admission_agent_evidence_ok": "i",
        "seller_admission_withdrawal_stays_down": "i"}


async def test_seller_may_show_calls_p1s_exclusion_lookup_with_the_trimmed_merchant_and_restates_none_of_it(db):
    detail = await db.fetch_val("SELECT prosrc FROM pg_proc WHERE proname = 'seller_may_show_detail'")
    assert "seller_exclusion_for_row(p_selling_domain, p_brand_key, p_market, v_merchant)" in detail
    assert "v_merchant text := nullif(btrim(p_merchant_id), '')" in detail
    # No other mention of the excluded tier: which withdrawals stay down is seller_admission_withdrawal_stays_down's.
    assert "tier <> 'excluded'" not in detail and "tier = 'excluded'" not in detail
    assert "seller_admission_withdrawal_stays_down(a.tier, a.withdrawn_by)" in detail
    wrapper = await db.fetch_val("SELECT prosrc FROM pg_proc WHERE proname = 'seller_may_show'")
    assert "FROM public.seller_may_show_detail(p_selling_domain, p_brand_key, p_market, p_merchant_id)" in wrapper


# ── the CHECKs, one bad field each ───────────────────────────────────────────────────────────────────────


async def test_a_valid_agent_row_and_a_valid_person_row_are_stored(db):
    await _insert(db, _agent_row())
    await _insert(db, _person_row(market="SG", tier="established", brand_key="*",
                                  evidence=json.dumps([{"source": "anything at all", "read_at": "2026-11-28"}])))


async def test_an_unknown_origin_is_refused(db):
    await _refused_by(db, "ck_seller_admissions_origin", _agent_row(origin="model"))


@pytest.mark.parametrize("tier", ["brand_own", "authorised", "established", "unverified"])
async def test_an_agent_writes_verified_retailer_only(db, tier):
    await _refused_by(db, "ck_seller_admissions_origin_agent_tier", _agent_row(tier=tier))


async def test_an_agent_row_names_one_brand(db):
    await _refused_by(db, "ck_seller_admissions_origin_agent_one_brand", _agent_row(brand_key="*"))


async def test_an_agent_row_names_one_market(db):
    await _refused_by(db, "ck_seller_admissions_origin_agent_one_market", _agent_row(market="*"))


@pytest.mark.parametrize("field", ["owner_go_ref", "reviewer"])
async def test_an_agent_row_has_no_reviewer_and_no_owners_go(db, field):
    await _refused_by(db, "ck_seller_admissions_origin_agent_no_person", _agent_row(**{field: "someone"}))


async def test_the_database_sets_an_agent_rows_decision_and_creation_time(db):
    """Bypass 1: a decided_at (or created_at) the writer sends, past, future or missing, is the database's clock."""
    before = await db.fetch_val("SELECT CURRENT_TIMESTAMP")
    for market, decided in (("US", None), ("SG", _now() + timedelta(days=5)), ("AU", _now() - timedelta(days=20))):
        rid = await _insert(db, _agent_row(market=market, decided_at=decided, created_at=_now() + timedelta(days=9)))
        row = await _row(db, rid)
        assert before - timedelta(seconds=1) <= row["decided_at"] <= _now() + timedelta(seconds=1), market
        assert row["created_at"] == row["decided_at"]
    # A person's row keeps what a person sets.
    pid = await _insert(db, _person_row(market="GB", decided_at=datetime(2026, 1, 2, tzinfo=timezone.utc)))
    assert (await _row(db, pid))["decided_at"] == datetime(2026, 1, 2, tzinfo=timezone.utc)


async def test_an_agent_rows_decision_time_never_moves(db):
    """Bypass 2: an update moving decided_at forward (or back), or created_at, is refused."""
    rid = await _insert(db, _agent_row())
    for column, delta in (("decided_at", "1 day"), ("decided_at", "-1 hour"), ("created_at", "1 day")):
        await _update_refused(db, f"UPDATE seller_admissions SET {column} = {column} + INTERVAL '{delta}' WHERE id = :id",
                              {"id": rid}, "never change")


@pytest.mark.parametrize("column,value", [("selling_domain", "otherstore.test"), ("brand_key", "brand beta"),
                                          ("market", "SG"), ("tier", "established"),
                                          ("decision_token_sha256", "a" * 64)])
async def test_an_agent_rows_key_tier_and_token_never_change(db, column, value):
    rid = await _insert(db, _agent_row())
    await _update_refused(db, f"UPDATE seller_admissions SET {column} = :v WHERE id = :id", {"v": value, "id": rid},
                          "never change")


async def test_the_expiry_bounds(db):
    """Bypass 3: a live row with a 30-day expiry is refused; a full row may carry 30 days and not a second more."""
    from services.seller_admission import agent_admission as aa

    now = _now()
    await _refused_by(db, "ck_seller_admissions_origin_agent_expiry", _agent_row(expires_at=None))
    await _refused_by(db, "ck_seller_admissions_origin_agent_live_expiry",
                      _agent_row(expires_at=now + aa.AGENT_ADMISSION_MAX_TTL))
    await _refused_by(db, "ck_seller_admissions_origin_agent_live_expiry",
                      _agent_row(expires_at=now + aa.LIVE_STAGE_TTL + timedelta(seconds=2)))
    await _refused_by(db, "ck_seller_admissions_origin_agent_expiry",
                      _agent_row(expires_at=now - timedelta(seconds=5)))
    await _insert(db, _person_row(market="SG", expires_at=now + timedelta(days=400)))  # a person's is not bounded
    # A full row (reached only through the full checks' flagged update): 30 days and not a second more.
    rid = await _insert(db, _agent_row(market="JP"))
    async with db.transaction():
        await db.fetch_val("SELECT set_config('pivota.seller_admission_stage_write', 'full', true)")
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await db.execute("UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + "
                                 "INTERVAL '30 days' + INTERVAL '1 second' WHERE id = :id", {"id": rid})
        assert "ck_seller_admissions_origin_agent_expiry" in str(caught.value)
        await db.execute("UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + "
                         "INTERVAL '30 days' WHERE id = :id", {"id": rid})


async def test_an_agent_row_is_inserted_live_only(db):
    for stage in ("full", None, "partial"):
        await _refused_by(db, "inserted at checks_stage live only", _agent_row(checks_stage=stage))


async def test_the_insert_keeps_the_writers_ttl_on_the_wall_clock(db):
    rid = await _insert(db, _agent_row(expires_at=_now() + timedelta(hours=10)))
    row = await _row(db, rid)
    assert timedelta(hours=10) - timedelta(seconds=2) < row["expires_at"] - row["decided_at"] <= timedelta(hours=10)


async def test_an_agent_row_covers_no_merchant_ids(db):
    await _refused_by(db, "ck_seller_admissions_origin_agent_no_merchant_ids", _agent_row(covered_merchant_ids=["m1"]))
    await _insert(db, _person_row(covered_merchant_ids=["m1"]))


async def test_decided_at_is_bounded_by_the_creation_time(db):
    """The CHECK itself, with the triggers skipped (it backs the insert trigger up)."""
    decided = _now()
    async with db.transaction():
        await db.execute("SET LOCAL session_replication_role = replica")
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await _insert(db, _agent_row(decided_at=decided, created_at=decided - timedelta(minutes=2),
                                             expires_at=decided + timedelta(hours=1)))
    assert "ck_seller_admissions_origin_agent_decided_at_creation" in str(caught.value)


async def test_an_agent_rows_decision_time_is_never_null(db):
    """The CHECK itself, with the triggers skipped (the insert trigger always sets it)."""
    async with db.transaction():
        await db.execute("SET LOCAL session_replication_role = replica")
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await _insert(db, _agent_row(decided_at=None, created_at=_now()))
    assert "ck_seller_admissions_origin_agent_decided" in str(caught.value)


async def test_the_stage_and_expiry_move_only_live_to_full_in_the_full_checks(db):
    rid = await _insert(db, _agent_row())
    await _update_refused(db, "UPDATE seller_admissions SET expires_at = expires_at + INTERVAL '1 hour' WHERE id = :id",
                          {"id": rid}, "only from live to full")
    await _update_refused(db, "UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + "
                              "INTERVAL '29 days' WHERE id = :id", {"id": rid}, "only from live to full")
    async with db.transaction():
        await db.fetch_val("SELECT set_config('pivota.seller_admission_stage_write', 'full', true)")
        await db.execute("UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + "
                         "INTERVAL '29 days' WHERE id = :id", {"id": rid})
    async with db.transaction():
        await db.fetch_val("SELECT set_config('pivota.seller_admission_stage_write', 'full', true)")
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await db.execute("UPDATE seller_admissions SET checks_stage = 'live', expires_at = decided_at + "
                                 "INTERVAL '1 hour' WHERE id = :id", {"id": rid})
        assert "only from live to full" in str(caught.value)


@pytest.mark.parametrize("over", [{"checks_stage": None}, {"checks_stage": "partial"}])
async def test_an_agent_row_has_a_checks_stage(db, over):
    """The CHECK itself, with the triggers skipped (the insert trigger refuses these first)."""
    decided = _now()
    async with db.transaction():
        await db.execute("SET LOCAL session_replication_role = replica")
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await _insert(db, _agent_row(decided_at=decided, created_at=decided, **over))
    assert "ck_seller_admissions_origin_checks_stage" in str(caught.value)


@pytest.mark.parametrize("stage", ["live", "full"])
async def test_a_person_row_has_no_checks_stage(db, stage):
    await _refused_by(db, "ck_seller_admissions_origin_checks_stage", _person_row(checks_stage=stage))


async def test_a_decision_token_is_an_agent_rows_and_a_sha256(db):
    await _refused_by(db, "ck_seller_admissions_origin_decision_token", _person_row(decision_token_sha256="a" * 64))
    await _refused_by(db, "ck_seller_admissions_origin_decision_token", _agent_row(decision_token_sha256="raw-token"))
    await _insert(db, _agent_row(decision_token_sha256="0" * 64))


@pytest.mark.parametrize("name,items,ok", EVIDENCE_CASES, ids=[c[0] for c in EVIDENCE_CASES])
async def test_the_evidence_check_agrees_with_the_writers(db, name, items, ok):
    from services.seller_admission import agent_admission as aa

    assert await db.fetch_val("SELECT seller_admission_agent_evidence_ok(CAST(:e AS JSONB))",
                              {"e": json.dumps(items)}) is ok
    assert aa.evidence_ok(items) is ok
    if ok:
        await _insert(db, _agent_row(evidence=json.dumps(items)))
    else:
        await _refused_by(db, "ck_seller_admissions_origin_agent_evidence", _agent_row(evidence=json.dumps(items)))


async def test_the_byte_cap_is_the_same_byte_in_both_copies(db):
    from services.seller_admission import agent_admission as aa

    at_cap, over = sized_evidence(aa.EVIDENCE_MAX_BYTES), sized_evidence(aa.EVIDENCE_MAX_BYTES + 1)
    assert await db.fetch_val("SELECT octet_length(CAST(:e AS JSONB)::text)", {"e": json.dumps(at_cap)}) == 4096
    assert aa.evidence_ok(at_cap) and not aa.evidence_ok(over)
    await _insert(db, _agent_row(evidence=json.dumps(at_cap)))
    await _refused_by(db, "ck_seller_admissions_origin_agent_evidence",
                      _agent_row(market="SG", evidence=json.dumps(over)))


@pytest.mark.parametrize("present", [("held_at",), ("held_by",), ("held_reason",), ("held_at", "held_by"),
                                     ("held_by", "held_reason")])
async def test_a_hold_has_all_three_or_none(db, present):
    values = {"held_at": _now(), "held_by": "agent:live_checks", "held_reason": "marketplace_host"}
    await _refused_by(db, "ck_seller_admissions_held_complete", _agent_row(**{k: values[k] for k in present}))


# ── the triggers ─────────────────────────────────────────────────────────────────────────────────────────


async def test_origin_never_changes(db):
    agent = await _insert(db, _agent_row())
    person = await _insert(db, _person_row(market="SG"))
    for rid, to in ((agent, "person"), (agent, "coverage_gap_check"), (person, "lane_request")):
        await _update_refused(db, "UPDATE seller_admissions SET origin = :o WHERE id = :id", {"o": to, "id": rid},
                              "never changes")
    assert (await _row(db, agent))["origin"] == "lane_request" and (await _row(db, person))["origin"] == "person"


async def test_a_hold_is_never_released_or_rewritten(db):
    rid = await _insert(db, _agent_row(held_at=_now(), held_by="agent:live_checks", held_reason="marketplace_host"))
    for sql in ("UPDATE seller_admissions SET held_at = NULL, held_by = NULL, held_reason = NULL WHERE id = :id",
                "UPDATE seller_admissions SET held_reason = 'other' WHERE id = :id",
                "UPDATE seller_admissions SET held_at = CURRENT_TIMESTAMP - INTERVAL '1 day' WHERE id = :id"):
        await _update_refused(db, sql, {"id": rid}, "never released")
    # A person resolves it by withdrawing the row and writing a new person row.
    await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'reviewer-a', "
                     "withdraw_reason = 'resolved' WHERE id = :id", {"id": rid})
    await _insert(db, _person_row())
    assert (await _row(db, rid))["held_reason"] == "marketplace_host"


@pytest.mark.parametrize("origin", ["lane_request", "person"])
async def test_a_withdrawal_is_final(db, origin):
    rid = await _insert(db, _agent_row() if origin != "person" else _person_row())
    await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'agent:full_checks', "
                     "withdraw_reason = 'full_check_not_found:contact' WHERE id = :id", {"id": rid})
    for sql in ("UPDATE seller_admissions SET withdrawn_at = NULL, withdrawn_by = NULL, withdraw_reason = NULL "
                "WHERE id = :id",
                "UPDATE seller_admissions SET withdrawn_at = NULL WHERE id = :id",
                "UPDATE seller_admissions SET withdraw_reason = 'changed' WHERE id = :id",
                "UPDATE seller_admissions SET withdrawn_by = 'someone' WHERE id = :id",
                "UPDATE seller_admissions SET withdraw_owner_go_ref = 'go' WHERE id = :id"):
        await _update_refused(db, sql, {"id": rid}, "withdrawal is final")
    assert (await _row(db, rid))["withdraw_reason"] == "full_check_not_found:contact"


async def test_only_an_expired_unheld_agent_row_lapses(db):
    live = await _insert(db, _agent_row())
    person = await _insert(db, _person_row(market="SG"))
    held = await _plant_expired_agent(db, market="JP", held_at=_now(), held_by="agent:live_checks", held_reason="x")
    for rid in (live, person, held):
        await _update_refused(db, "UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, "
                                  "withdrawn_by = 'agent:expired', withdraw_reason = 'expired' WHERE id = :id",
                              {"id": rid}, "only an expired, unheld agent row lapses")
    expired = await _plant_expired_agent(db, market="AU")
    await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'agent:expired', "
                     "withdraw_reason = 'expired' WHERE id = :id", {"id": expired})


@pytest.mark.parametrize("state", ["withdrawn", "held"])
async def test_an_agent_row_is_refused_while_a_withdrawn_or_held_row_of_its_key_stands(db, state):
    if state == "withdrawn":
        await _insert(db, _agent_row(withdrawn_at=_now(), withdrawn_by="agent:full_checks",
                                     withdraw_reason="full_check_not_found:contact"))
    else:
        await _insert(db, _agent_row(held_at=_now(), held_by="agent:live_checks", held_reason="marketplace_host"))
    with pytest.raises(Exception) as caught:
        await _insert(db, _agent_row(origin="coverage_gap_check") if state == "withdrawn" else _agent_row())
    assert "withdrawn or is held" in str(caught.value)
    for other in ({"market": "SG"}, {"brand_key": "brand beta"}):  # the whole seller (owner, 2026-12-01)
        with pytest.raises(Exception) as caught:
            await _insert(db, _agent_row(**other))
        assert "withdrawn or is held" in str(caught.value)
    await _insert(db, _agent_row(selling_domain="otherstore.test"))  # another seller is free
    if state == "withdrawn":
        await _insert(db, _person_row())  # a person can still insert


@pytest.mark.parametrize("covering,blocks", [
    ({"brand_key": "*", "market": "*", "tier": "established"}, True),
    ({"brand_key": KEY, "market": "*", "tier": "established"}, True),
    ({"brand_key": "*", "market": "US", "tier": "established"}, True),
    ({"brand_key": "brand beta", "market": "US"}, True),
    ({"brand_key": KEY, "market": "SG"}, True),
    ({"brand_key": "brand beta", "market": "SG"}, True),
    ({"selling_domain": "otherstore.test"}, False),
    ({"brand_key": "*", "market": "*", "tier": "excluded"}, False),  # a lifted exclusion lets the seller back
])
async def test_a_covering_withdrawn_row_stops_an_agent_and_a_lifted_exclusion_does_not(db, covering, blocks):
    await _insert(db, _person_row(withdrawn_at=_now(), withdrawn_by="reviewer-a", withdraw_reason="retired",
                                  **covering))
    if blocks:
        with pytest.raises(Exception) as caught:
            await _insert(db, _agent_row())
        assert "withdrawn or is held" in str(caught.value)
    else:
        await _insert(db, _agent_row())


async def test_a_covering_held_row_stops_an_agent(db):
    await _insert(db, _person_row(brand_key="*", market="*", tier="established", held_at=_now(),
                                  held_by="reviewer-a", held_reason="review"))
    with pytest.raises(Exception) as caught:
        await _insert(db, _agent_row())
    assert "withdrawn or is held" in str(caught.value)


@pytest.mark.parametrize("how", ["held", "withdrawn"])
async def test_a_hold_or_withdrawal_of_one_brand_stops_the_whole_seller_for_agents_and_not_a_person(db, how):
    """The owner, 2026-12-01: "Hold whole seller". An agent row of another brand stays in the table and is not shown; a
    person lifts brand by brand."""
    other = await _insert(db, _agent_row(brand_key="brand beta", market="SG"))
    ask = "SELECT show, reason FROM public.seller_may_show(:d, :b, :m, NULL)"

    async def show(b, m):
        row = dict(await db.fetch_one(ask, {"d": DOMAIN, "b": b, "m": m}))
        return row["show"], row["reason"]

    assert await show("brand beta", "SG") == (True, "served_tier")
    down = await _insert(db, _agent_row())
    if how == "held":
        await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'agent', held_reason = 'r' WHERE id = :i", {"i": down})
    else:
        await db.execute("UPDATE seller_admissions SET withdrawn_at = now(), withdrawn_by = 'agent:full_checks', "
                         "withdraw_reason = 'r' WHERE id = :i", {"i": down})
    assert await show("brand beta", "SG") == (False, how)  # the agent's row of another brand and market
    assert await show("brand gamma", "US") == (False, how)  # a brand nobody has a row for: a stop, not a first seen
    await _insert(db, _person_row(brand_key="brand gamma"))
    assert await show("brand gamma", "US") == (True, "served_tier")  # a person, for that brand
    assert await show("brand beta", "SG") == (False, how)  # and for no other
    assert (await _row(db, other))["withdrawn_at"] is None
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row(brand_key="brand gamma", market="SG"))


async def test_a_hold_of_one_brand_and_an_agent_insert_of_another_are_ordered_by_the_sellers_lock(db):
    """A holds brand alpha and has not committed; B's agent insert of brand beta waits for it and is then refused."""
    import asyncpg

    row = await _insert(db, _agent_row())
    url = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    a, b = await asyncpg.connect(url), await asyncpg.connect(url)
    try:
        tx = a.transaction()
        await tx.start()
        await a.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = $1", row)
        insert = asyncio.ensure_future(b.execute(
            "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, expires_at) "
            "VALUES ($1, 'brand beta', 'SG', 'verified_retailer', 'lane_request', 'live', now() + interval '1 hour')", DOMAIN))
        await asyncio.sleep(0.2)
        assert not insert.done()
        await tx.commit()
        with pytest.raises(asyncpg.PostgresError, match="withdrawn or is held"):
            await insert
    finally:
        await a.close()
        await b.close()


_WHY = "The returns page was read again and the store now names its company"
_GO = "2026-12-01T02:40Z owner message in the seller admission thread"


async def _standing(db, domain=DOMAIN):
    return list(await db.fetch_val("SELECT public.seller_admission_standing_ids(:d)", {"d": domain}))


async def _hold(db, row):
    await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = :i", {"i": row})


async def _withdraw(db, row, by="p"):
    await db.execute("UPDATE seller_admissions SET withdrawn_at = now(), withdrawn_by = :by, withdraw_reason = 'r' "
                     "WHERE id = :i", {"i": row, "by": by})


async def _why_not(db, brand, market="US", host=DOMAIN):
    return await db.fetch_val("SELECT reason FROM public.seller_may_show(:d, :b, :m, NULL)",
                              {"d": host, "b": brand, "m": market})


_CLEAR_INSERT = ("INSERT INTO seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, "
                 "owner_go_ref, record_ids) VALUES (:selling_domain, :cleared_by, :cleared_by_email, :reason, "
                 ":owner_go_ref, CAST(:record_ids AS BIGINT[])) RETURNING cleared_at")


async def _insert_clear(db, **over):
    """A clear's row written by hand, as the route's statement would write it."""
    row = {"selling_domain": DOMAIN, "cleared_by": "person-1", "cleared_by_email": "p@example.test", "reason": _WHY,
           "owner_go_ref": _GO, **over}
    if "record_ids" not in row:
        row["record_ids"] = await _standing(db, row["selling_domain"])
    return await db.fetch_val(_CLEAR_INSERT, row)


async def _clear(db, domain=DOMAIN, record_ids=None):
    from services.seller_admission import hold_clear

    host = domain if domain == "co.uk" else f"www.{domain}"
    if record_ids is None:
        record_ids = await _standing(db, domain)
    return await hold_clear.clear_seller(host=host, reason=_WHY, owner_go_ref=_GO, record_ids=record_ids, actor="person-1",
                                         actor_email="p@example.test")


@pytest.mark.parametrize("how", ["held", "withdrawn"])
async def test_a_persons_clear_lets_agents_admit_the_other_brands_and_a_new_hold_stops_them_again(db, how):
    async def stop(row):
        sets = ("held_at = now(), held_by = 'p', held_reason = 'r'" if how == "held" else
                "withdrawn_at = now(), withdrawn_by = 'p', withdraw_reason = 'r'")
        await db.execute(f"UPDATE seller_admissions SET {sets} WHERE id = :i", {"i": row})

    async def reason(brand, market="US"):
        return await db.fetch_val("SELECT reason FROM public.seller_may_show(:d, :b, :m, NULL)",
                                  {"d": DOMAIN, "b": brand, "m": market})

    await stop(await _insert(db, _agent_row()))
    assert await reason("brand beta") == how
    out = await _clear(db)
    assert datetime.fromisoformat(out["cleared_at"].replace("Z", "+00:00")) <= _now() + timedelta(seconds=5)
    assert (out["selling_domain"], out["held_records"], out["withdrawn_records"], out["cleared_by"]) == (
        DOMAIN, int(how == "held"), int(how == "withdrawn"), "person-1")
    assert await reason("brand beta") == "no_served_tier" and await reason("brand beta", "SG") == "no_served_tier"
    assert await reason(KEY) == how and await reason(KEY, "SG") == how  # the brand itself stays down, in every market
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row())
    beta = await _insert(db, _agent_row(brand_key="brand beta"))
    assert await reason("brand beta") == "served_tier"
    await stop(beta)
    assert await reason("brand gamma") == how
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row(brand_key="brand gamma"))


async def test_a_clear_of_one_store_frees_no_other_store(db):
    for domain in (DOMAIN, "otherstore.test"):
        await _insert(db, _agent_row(selling_domain=domain))
        await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' "
                         "WHERE selling_domain = :d", {"d": domain})
    await _clear(db, "otherstore.test")
    for domain, reason in ((DOMAIN, "held"), ("otherstore.test", "no_served_tier")):
        assert await db.fetch_val("SELECT reason FROM public.seller_may_show(:d, 'brand beta', 'US', NULL)",
                                  {"d": domain}) == reason
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row(brand_key="brand beta"))
    await _insert(db, _agent_row(selling_domain="otherstore.test", brand_key="brand beta"))


async def test_a_clear_needs_something_to_clear_and_a_real_seller(db):
    from services.seller_admission.hold_clear import ClearRefused

    for domain, code in ((DOMAIN, "nothing_to_clear"), ("co.uk", "unregistrable_domain")):
        with pytest.raises(ClearRefused) as caught:
            await _clear(db, domain)
        assert caught.value.code == code
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    with pytest.raises(ClearRefused):
        await _clear(db)  # once cleared, there is nothing left to clear
    assert await db.fetch_val("SELECT count(*) FROM seller_admission_seller_clears") == 1


@pytest.mark.parametrize("column,value", [
    ("cleared_by", " "), ("cleared_by", "person 1"), ("cleared_by", "p\u200b"), ("cleared_by", "x" * 201),
    ("cleared_by_email", "x"), ("cleared_by_email", "p@"), ("cleared_by_email", "p\n@e.test"), ("record_ids", []), ("reason", "too short"), ("reason", "x" * 2001), ("owner_go_ref", ""),
    ("owner_go_ref", "go-1"), ("owner_go_ref", "http://example.test/message/1"), ("owner_go_ref", "https://example.test/a b"),
    ("selling_domain", "www.examplestore.test")])
async def test_a_clear_names_a_person_a_reason_a_go_and_the_sellers_key(db, column, value):
    row = {"selling_domain": DOMAIN, "cleared_by": "person-1", "cleared_by_email": "p@example.test", "reason": _WHY,
           "owner_go_ref": _GO, "record_ids": [1], column: value}
    async with db.connection():  # past the trigger, so that the CHECK alone is what refuses
        await db.execute("SET session_replication_role = replica")
        try:
            with pytest.raises(Exception, match="ck_seller_admission_clears_"):
                await db.fetch_val(_CLEAR_INSERT, row)
        finally:
            await db.execute("RESET session_replication_role")


async def test_the_go_rule_of_the_code_and_of_the_table_are_the_same(db):
    from services.seller_admission import hold_clear
    from tests.test_admin_seller_hold_clear import GOES

    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    for ref, ok in GOES:
        assert bool(hold_clear.OWNER_GO_REF.fullmatch(ref)) is ok
        async with db.transaction(force_rollback=True):
            try:
                async with db.transaction():
                    await _insert_clear(db, owner_go_ref=ref)
                stored = True
            except Exception as exc:  # noqa: BLE001
                assert "ck_seller_admission_clears_go" in str(exc), str(exc)
                stored = False
        assert stored is ok, ref


async def test_a_hold_that_began_before_a_clear_and_commits_after_it_still_stops_the_seller(db):
    """held_at is the wall clock under the seller's lock, not the holder's transaction start."""
    import asyncpg

    first = await _insert(db, _agent_row())
    second = await _insert(db, _agent_row(brand_key="brand beta"))
    await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = :i", {"i": first})
    holder = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.fetchval("SELECT now()")
        await asyncio.sleep(0.05)
        await _clear(db)
        await holder.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = $1", second)
        await tx.commit()
    finally:
        await holder.close()
    assert await db.fetch_val("SELECT reason FROM public.seller_may_show(:d, 'brand gamma', 'US', NULL)", {"d": DOMAIN}) == "held"


@pytest.mark.parametrize("row", ["person", "agent"])
@pytest.mark.parametrize("sent", [datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2036, 1, 1, tzinfo=timezone.utc)])
async def test_a_row_inserted_held_is_held_at_the_wall_clock_whatever_time_is_sent(db, row, sent):
    """A hold written with an old time would be older than a clear and stop nothing; one written in the future would
    outlive every clear."""
    before = _now()
    make = _person_row if row == "person" else _agent_row
    rid = await _insert(db, make(held_at=sent, held_by="p", held_reason="r"))
    held_at = (await _row(db, rid))["held_at"]
    assert before - timedelta(seconds=5) <= held_at <= _now() + timedelta(seconds=5)


@pytest.mark.parametrize("sent", [datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2036, 1, 1, tzinfo=timezone.utc), None])
async def test_a_clear_is_timed_by_the_wall_clock_whatever_time_is_sent(db, sent):
    """A clear written with a future time would clear holds that do not exist yet; one timed by its transaction's start
    would miss a hold committed while it waited for the seller's lock."""
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    async with db.transaction():
        started = await db.fetch_val("SELECT now()")
        await asyncio.sleep(0.05)
        cols, vals = ("", "") if sent is None else (", cleared_at", ", :at")
        cleared = await db.fetch_val(
            f"INSERT INTO seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, owner_go_ref, record_ids{cols}) "
            f"VALUES (:d, 'person-1', 'p@example.test', :r, :g, public.seller_admission_standing_ids(:d){vals}) RETURNING cleared_at",
            {"d": DOMAIN, "r": _WHY, "g": _GO, **({} if sent is None else {"at": sent})})
        assert started < cleared <= await db.fetch_val("SELECT clock_timestamp()")


async def test_a_clear_waits_for_a_hold_of_the_same_seller_and_never_clears_one_nobody_read(db):
    import asyncpg

    from services.seller_admission.hold_clear import ClearRefused

    first = await _insert(db, _agent_row())
    second = await _insert(db, _agent_row(brand_key="brand beta"))
    await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = :i", {"i": first})
    holder = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = $1", second)
        clear = asyncio.ensure_future(_clear(db, record_ids=[first]))
        await asyncio.sleep(0.2)
        assert not clear.done()
        await tx.commit()
        with pytest.raises(ClearRefused) as caught:  # the person saw one hold; the second committed first
            await clear
    finally:
        await holder.close()
    assert caught.value.code == "records_changed"
    assert await db.fetch_val("SELECT count(*) FROM seller_admission_seller_clears") == 0
    assert await _why_not(db, "brand gamma") == "held"
    out = await _clear(db, record_ids=[second, first])
    assert (out["record_ids"], out["held_records"], out["withdrawn_records"]) == ([first, second], 2, 0)
    assert list(await db.fetch_val("SELECT record_ids FROM seller_admission_seller_clears")) == [first, second]


# ── after an independent review: each of these let a wrong edit of 304 or of the clear through ────────────────


def _pg():
    import asyncpg

    return asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))


_AGENT_SQL = ("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, expires_at) "
              "VALUES ('%s', '%s', '%s', 'verified_retailer', 'lane_request', 'live', now() + interval '1 hour')")


@pytest.mark.parametrize("origin", ["person", "agent"])
@pytest.mark.parametrize("cleared", [False, True])
async def test_a_withdrawn_record_is_never_held(db, origin, cleared):
    """A hold on a withdrawn record would be accepted and stop nothing, also after a clear."""
    row = await _insert(db, _person_row() if origin == "person" else _agent_row())
    await _withdraw(db, row)
    if cleared:
        await _clear(db)
    with pytest.raises(Exception, match="a withdrawn seller admission cannot be held"):
        await _hold(db, row)


@pytest.mark.parametrize("by", ["p", "agent:expired"])
async def test_a_record_is_never_held_and_withdrawn_at_once(db, by):
    """In one UPDATE, or inserted so: `agent:expired` would then read as a lapse, and the hold would stop nothing."""
    row = await _insert(db, _person_row())
    with pytest.raises(Exception, match="cannot be held"):
        await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r', withdrawn_at = now(), "
                         "withdrawn_by = :by, withdraw_reason = 'r' WHERE id = :i", {"i": row, "by": by})
    with pytest.raises(Exception, match="held or withdrawn, not both|only an expired, unheld"):
        await _insert(db, _person_row(brand_key="brand beta", held_at=_now(), held_by="p", held_reason="r",
                                      withdrawn_at=_now(), withdrawn_by=by, withdraw_reason="r"))


async def test_after_a_clear_a_new_held_person_record_stops_the_seller_again(db):
    """What the runbook says to do for a seller whose records are all withdrawn."""
    await _withdraw(db, await _insert(db, _person_row()))
    await _clear(db)
    assert await _why_not(db, "brand beta") == "no_served_tier"
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    assert await _why_not(db, "brand beta") == "held"


async def test_deciding_the_held_brand_before_the_clear_and_after_it(db):
    """Before: the seller is clear. After: the withdrawal stops the whole seller again (the runbook says so)."""
    async def decide(row):
        await _withdraw(db, row)
        return await _insert(db, _person_row())

    held = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    now = await decide(held)
    await _clear(db)
    assert await _why_not(db, KEY) == "served_tier" and await _why_not(db, "brand beta") == "no_served_tier"
    await decide(now)
    assert await _why_not(db, KEY) == "served_tier" and await _why_not(db, "brand beta") == "withdrawn"


@pytest.mark.parametrize("how", ["held", "withdrawn"])
@pytest.mark.parametrize("who", ["agent", "person"])
async def test_after_a_clear_the_brand_stays_down_for_agents_in_every_market_and_another_key_comes_back(db, who, how):
    """The owner, 2026-12-01: "brand-wide"."""
    row = await _insert(db, _agent_row() if who == "agent" else _person_row())
    sg = await _insert(db, _agent_row(market="SG"))  # admitted before the stop, in another market
    ca = await _insert(db, _agent_row(brand_key="brand beta", market="CA"))
    await (_hold(db, row) if how == "held" else _withdraw(db, row))
    await _clear(db)
    for market in ("US", "SG", "CA", "*"):
        assert await _why_not(db, KEY, market) == how, market
    for market in ("US", "SG", "CA"):
        with pytest.raises(Exception, match="withdrawn or is held"):
            await _insert(db, _agent_row(market=market))
    assert await _why_not(db, "brand beta", "CA") == "served_tier"
    await _insert(db, _agent_row(brand_key=KEY + "."))
    assert await _why_not(db, KEY + ".") == "served_tier"
    assert (await _row(db, sg))["withdrawn_at"] is None and (await _row(db, ca))["withdrawn_at"] is None


@pytest.mark.parametrize("spelling", ["Brand Alpha", "BRAND ALPHA", "Brand Alpha Inc.", "  brand   alpha "])
async def test_after_a_clear_the_brand_is_down_in_every_market_however_the_gate_is_asked_for_it(db, spelling):
    """The gate reads the brand's key, not the caller's text."""
    await _insert(db, _agent_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    assert await _why_not(db, spelling, "SG") == "held"
    assert await _why_not(db, "Brand Beta", "SG") == "no_served_tier"


async def test_after_a_clear_a_persons_record_serves_the_brand_market_by_market(db):
    await _insert(db, _agent_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    await _insert(db, _person_row(market="SG"))
    assert await _why_not(db, KEY, "SG") == "served_tier"
    assert await _why_not(db, KEY, "US") == "held" and await _why_not(db, KEY, "CA") == "held"
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row(market="CA"))  # a person deciding SG decided SG only


@pytest.mark.parametrize("how", ["held", "withdrawn"])
async def test_after_a_clear_a_record_of_every_brand_stays_down_in_its_own_market_only(db, how):
    """Otherwise one withdrawn ('*', US) record would stop every brand everywhere, and no clear could free anything."""
    row = await _insert(db, _person_row(brand_key="*", tier="established"))
    await (_hold(db, row) if how == "held" else _withdraw(db, row))
    assert await _why_not(db, KEY, "SG") == how
    await _clear(db)
    assert await _why_not(db, KEY) == how and await _why_not(db, KEY, "SG") == "no_served_tier"
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row())
    await _insert(db, _agent_row(market="SG"))
    assert await _why_not(db, KEY, "SG") == "served_tier"


@pytest.mark.parametrize("what", ["lifted_exclusion", "lapsed"])
async def test_a_withdrawal_that_does_not_stay_down_stops_the_brand_in_no_market(db, what):
    if what == "lapsed":
        await _withdraw(db, await _plant_expired_agent(db), by="agent:expired")
    else:
        await _withdraw(db, await _insert(db, _person_row(tier="excluded", market="*")))
    await _insert(db, _agent_row(market="SG"))
    assert await _why_not(db, KEY, "SG") == "served_tier"


async def test_a_brand_held_at_one_store_stops_it_at_no_other_store(db):
    await _insert(db, _agent_row(held_at=_now(), held_by="p", held_reason="r"))
    await _insert(db, _agent_row(selling_domain="otherstore.test", market="SG"))
    assert await _why_not(db, KEY, "SG", host="otherstore.test") == "served_tier"


async def test_of_two_people_clearing_the_same_records_one_does_and_the_other_is_told(db):
    """The second waits for the first, then finds nothing that stands: one clear is recorded."""
    import asyncpg

    from services.seller_admission.hold_clear import ClearRefused

    a = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    first = await _pg()
    try:
        tx = first.transaction()
        await tx.start()
        await first.execute("INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, "
                            "reason, owner_go_ref, record_ids) VALUES ($1, 'p1', 'p1@e.test', $2, $3, $4)", DOMAIN, _WHY, _GO, [a])
        second = asyncio.ensure_future(_clear(db, record_ids=[a]))
        await asyncio.sleep(0.2)
        assert not second.done()
        await tx.commit()
        with pytest.raises(ClearRefused) as caught:
            await second
        assert caught.value.code == "nothing_to_clear"
        third = await _pg()  # the same race against the table itself
        try:
            with pytest.raises(asyncpg.PostgresError, match="exactly the records that stand now"):
                await third.execute("INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, "
                                    "cleared_by_email, reason, owner_go_ref, record_ids) VALUES ($1, 'p2', 'p2@e.test', $2, $3, $4)",
                                    DOMAIN, _WHY, _GO, [a])
        finally:
            await third.close()
    finally:
        await first.close()
    assert await db.fetch_val("SELECT count(*) FROM seller_admission_seller_clears") == 1


@pytest.mark.parametrize("brand,market", [("*", "US"), (KEY, "*"), ("*", "*")])
@pytest.mark.parametrize("how", ["held", "withdrawn"])
async def test_after_a_clear_a_wildcard_record_still_covers_what_it_covers(db, brand, market, how):
    """The wildcard record itself is not freed by a clear: a person decides it. (A person's: an agent's has no wildcard.)"""
    tier = "established" if brand == "*" else "verified_retailer"
    over = ({"held_at": _now(), "held_by": "p", "held_reason": "r"} if how == "held" else {})
    row = await _insert(db, _person_row(brand_key=brand, market=market, tier=tier, **over))
    if how == "withdrawn":
        await _withdraw(db, row)
    await _clear(db)
    assert await _why_not(db, KEY) == how
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row())


async def test_after_a_clear_an_exclusion_still_stops_an_agent(db):
    await _insert(db, _agent_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    await _insert(db, _person_row(brand_key="brand beta", market="*", tier="excluded"))
    with pytest.raises(Exception, match="a live exclusion covers"):
        await _insert(db, _agent_row(brand_key="brand beta"))


async def test_a_clear_never_revives_a_persons_record_over_its_own_withdrawal(db):
    """An older wide record keeps the key in view; the withdrawn one was decided after it. No clear lets it serve again."""
    await _insert(db, _person_row(brand_key="*", market="*", tier="established"))
    await _withdraw(db, await _insert(db, _person_row()))
    assert await _why_not(db, KEY) == "withdrawn"
    await _clear(db)
    assert await _why_not(db, KEY) == "withdrawn"


async def test_a_clear_never_revives_a_persons_record_over_a_later_withdrawal_of_every_brand(db):
    """The withdrawn record is of every brand, so the brand's own rule does not hide this one: only the order does."""
    await _insert(db, _person_row())
    await _withdraw(db, await _insert(db, _person_row(brand_key="*", tier="established")))
    assert await _why_not(db, KEY) == "withdrawn"
    await _clear(db)
    assert await _why_not(db, KEY) == "withdrawn"
    await _insert(db, _person_row(market="*", tier="established"))  # decided after it, by a person
    assert await _why_not(db, KEY) == "served_tier"


async def test_the_latest_of_two_clears_is_the_one_that_counts(db):
    for brand in (KEY, "brand beta"):
        await _insert(db, _agent_row(brand_key=brand))
        await db.execute("UPDATE seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE brand_key = :b",
                         {"b": brand})
        assert await _why_not(db, "brand gamma") == "held"
        await _clear(db)
        assert await _why_not(db, "brand gamma") == "no_served_tier"
    await _insert(db, _agent_row(brand_key="brand gamma"))


async def test_a_record_held_then_cleared_then_withdrawn_stops_the_seller_from_the_withdrawal(db):
    row = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    await _withdraw(db, row)
    assert await _why_not(db, "brand beta") == "withdrawn"
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row(brand_key="brand beta"))


@pytest.mark.parametrize("host", ["shop.examplestore.test", "WWW.EXAMPLESTORE.TEST", "https://examplestore.test/a"])
async def test_the_gate_itself_is_asked_by_any_host_of_the_store(db, host):
    """The stop, and the clear of it, are both found under the store's one key, whatever host is asked."""
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    assert await _why_not(db, "brand beta", host=host) == "held"
    await _clear(db)
    assert await _why_not(db, "brand beta", host=host) == "no_served_tier"


@pytest.mark.parametrize("row", ["person", "agent"])
async def test_a_stop_names_the_record_that_stops_and_its_origin(db, row):
    rid = await _insert(db, {**(_person_row() if row == "person" else _agent_row()),
                             "held_at": _now(), "held_by": "p", "held_reason": "r"})
    got = dict(await db.fetch_one("SELECT * FROM public.seller_may_show_detail(:d, 'brand beta', 'US', NULL)", {"d": DOMAIN}))
    assert (got["record_id"], got["origin"]) == (rid, "person" if row == "person" else "lane_request")


@pytest.mark.parametrize("brand", [KEY, "*"])
async def test_an_agents_record_never_serves_over_a_covering_withdrawal_however_it_got_there(db, brand):
    """304 refuses to write one; a restored or planted one is not shown either. ('*': once cleared, the whole-seller stop no
    longer hides it, and only the covering withdrawal does.)"""
    await _withdraw(db, await _insert(db, _person_row(brand_key="*", tier="established") if brand == "*" else _agent_row()))
    await _clear(db)
    async with db.connection():
        await db.execute("SET session_replication_role = replica")
        await db.execute((_AGENT_SQL % (DOMAIN, KEY, "US")).replace("expires_at)", "expires_at, decided_at)").replace(
            "interval '1 hour')", "interval '1 hour', clock_timestamp())"))
        await db.execute("RESET session_replication_role")
    assert await _why_not(db, KEY) == "withdrawn"


@pytest.mark.parametrize("held,cleared", [("2026-11-30T00:00Z", "2026-11-30T00:00Z"), ("-infinity", None)])
async def test_a_tie_stops_the_seller(db, held, cleared):
    """A hold at the very moment of the clear is not cleared, and one with no time at all is still a hold."""
    async with db.connection():
        await db.execute("SET session_replication_role = replica")
        await db.execute("INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, held_at, held_by, held_reason) "
                         f"VALUES ('{DOMAIN}', '{KEY}', 'US', 'established', 'person', '{held}', 'p', 'r')")
        if cleared:
            await db.execute("INSERT INTO seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, reason, "
                             f"owner_go_ref, record_ids, cleared_at) VALUES ('{DOMAIN}', 'p', 'p@e.test', '{_WHY}', '{_GO}', "
                             f"'{{1}}', '{cleared}')")
        await db.execute("RESET session_replication_role")
    assert await _why_not(db, "brand beta") == "held"
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row(brand_key="brand beta"))


@pytest.mark.parametrize("what", ["hold", "insert_held", "withdraw", "clear", "person_row"])
async def test_a_server_clock_that_steps_back_puts_nothing_in_the_wrong_order(db, what):
    """The seller's last clear and stop are planted an hour ahead, which is what they look like after the clock steps back."""
    live = await _insert(db, _person_row(brand_key="brand beta"))
    first = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    if what in ("clear", "person_row"):
        await _withdraw(db, first)
    async with db.connection():
        await db.execute("SET session_replication_role = replica")
        await db.execute("UPDATE seller_admission_seller_clears SET cleared_at = cleared_at + interval '1 hour'")
        await db.execute("UPDATE seller_admissions SET withdrawn_at = withdrawn_at + interval '2 hours' WHERE withdrawn_at IS NOT NULL")
        await db.execute("RESET session_replication_role")
    if what == "hold":
        await _hold(db, live)
    elif what == "insert_held":
        await _insert(db, _person_row(brand_key="brand delta", held_at=_now(), held_by="p", held_reason="r"))
    elif what == "withdraw":
        await _withdraw(db, live)
    elif what == "clear":
        await _clear(db)
        assert await _why_not(db, "brand gamma") == "no_served_tier"
        return
    else:
        await _insert(db, _person_row())  # decided after the withdrawal, so it serves
        assert await _why_not(db, KEY) == "served_tier"
        return
    assert await _why_not(db, "brand gamma") == ("withdrawn" if what == "withdraw" else "held")
    # Strictly later, not merely not earlier: no two of one seller's times are ever the same moment.
    assert await db.fetch_val("SELECT (SELECT max(greatest(held_at, withdrawn_at)) FROM seller_admissions) > "
                              "(SELECT max(cleared_at) FROM seller_admission_seller_clears)")


@pytest.mark.parametrize("level", ["repeatable_read", "serializable"])
@pytest.mark.parametrize("stop", ["hold", "withdraw", "withdraw_then_clear", "exclude"])
async def test_an_agent_row_is_written_at_read_committed_only(db, level, stop):
    """Above it the guard reads a snapshot taken before the lock, so a stop that committed since is not seen."""
    import asyncpg

    row = await _insert(db, _agent_row())
    stale = await _pg()
    try:
        tx = stale.transaction(isolation=level)
        await tx.start()
        await stale.fetchval("SELECT count(*) FROM public.seller_admissions")
        if stop == "exclude":
            await _insert(db, _person_row(brand_key="*", market="*", tier="excluded"))
        elif stop == "hold":
            await _hold(db, row)
        else:
            await _withdraw(db, row)
            if stop == "withdraw_then_clear":
                await _clear(db)
        with pytest.raises(asyncpg.PostgresError) as caught:
            await stale.execute(_AGENT_SQL % (DOMAIN, "brand beta", "US"))
        assert caught.value.constraint_name == "seller_admissions_agent_read_committed"
    finally:
        await stale.close()


@pytest.mark.parametrize("level", ["repeatable_read", "serializable"])
async def test_a_seller_is_cleared_at_read_committed_only(db, level):
    import asyncpg

    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    conn = await _pg()
    try:
        tx = conn.transaction(isolation=level)
        await tx.start()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await conn.execute("INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, "
                               "reason, owner_go_ref, record_ids) VALUES ($1, 'p', 'p@e.test', $2, $3, "
                               "public.seller_admission_standing_ids($1))", DOMAIN, _WHY, _GO)
        assert caught.value.constraint_name == "seller_admission_clears_read_committed"
    finally:
        await conn.close()


@pytest.mark.parametrize("ids", [[], [1, 2], [2, 1], [999999], [1, 1], "other_stores"])
async def test_the_table_takes_exactly_the_records_that_stand(db, ids):
    """Whoever writes it, and whatever the service checked."""
    a = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    live = await _insert(db, _person_row(brand_key="brand beta"))
    other = await _insert(db, _person_row(selling_domain="otherstore.test", held_at=_now(), held_by="p", held_reason="r"))
    sent = [other] if ids == "other_stores" else [{1: a, 2: live}.get(i, i) for i in ids]
    with pytest.raises(Exception, match="exactly the records that stand now"):
        await _insert_clear(db, record_ids=sent)
    assert await db.fetch_val("SELECT count(*) FROM seller_admission_seller_clears") == 0
    await _insert_clear(db, record_ids=[a])


@pytest.mark.parametrize("ids,code", [([], "records_changed"), ([999999], "records_changed"), ("extra", "records_changed")])
async def test_the_service_refuses_a_list_that_is_not_what_stands(db, ids, code):
    from services.seller_admission.hold_clear import ClearRefused

    a = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    with pytest.raises(ClearRefused) as caught:
        await _clear(db, record_ids=[a, 999999] if ids == "extra" else ids)
    assert caught.value.code == code
    assert await db.fetch_val("SELECT count(*) FROM seller_admission_seller_clears") == 0


async def test_records_of_a_stop_already_cleared_do_not_stand(db):
    a = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    assert await _standing(db) == []
    b = await _insert(db, _person_row(brand_key="brand beta", held_at=_now(), held_by="p", held_reason="r"))
    assert await _standing(db) == [b] and a != b


async def test_a_clear_does_not_wait_long_for_a_writer_of_the_same_seller(db, monkeypatch):
    from services.seller_admission import hold_clear

    monkeypatch.setattr(hold_clear, "LOCK_TIMEOUT_MS", 200)
    a = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    holder = await _pg()
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.execute("SELECT pg_advisory_xact_lock(hashtextextended('seller_admission:' || $1, 0))", DOMAIN)
        with pytest.raises(Exception, match="lock timeout"):
            await asyncio.wait_for(_clear(db, record_ids=[a]), 10)
        await tx.rollback()
    finally:
        await holder.close()
    await _clear(db, record_ids=[a])


async def test_a_clear_the_table_refuses_leaves_nothing_behind(db, monkeypatch):
    """The lock, the look and the write are one transaction."""
    from services.seller_admission import hold_clear

    a = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    async def probe():
        conn = await _pg()
        try:
            return await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended('seller_admission:' || $1, 0))", DOMAIN)
        finally:
            await conn.close()

    real, free = hold_clear.database.fetch_one, []

    async def watched(query, values=None):
        free.append(await probe())
        return await real(query, values)

    monkeypatch.setattr(hold_clear.database, "fetch_one", watched)
    await _clear(db, record_ids=[a])
    assert free == [False, False, False]  # the look, the kinds and the write are all made under the seller's lock
    assert await probe() is True


async def test_a_clear_is_refused_when_the_database_reads_the_host_as_another_seller(db, monkeypatch):
    from services.seller_admission import hold_clear

    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    ids = await _standing(db)
    monkeypatch.setattr(hold_clear, "seller_registrable_domain", lambda _h: DOMAIN)
    with pytest.raises(hold_clear.ClearRefused) as caught:
        await hold_clear.clear_seller(host="www.otherstore.test", reason=_WHY, owner_go_ref=_GO, record_ids=ids,
                                      actor="person-1", actor_email="p@example.test")
    assert caught.value.code == "key_mismatch_database"


@pytest.mark.parametrize("change", ["reason = 'another reason that is long enough'", "cleared_at = cleared_at", "record_ids = '{1}'",
                                    "owner_go_ref = owner_go_ref"])
async def test_no_update_of_a_clear_is_taken_not_even_one_that_changes_nothing(db, change):
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db)
    with pytest.raises(Exception, match="never edited or deleted"):
        await db.execute(f"UPDATE seller_admission_seller_clears SET {change}")


@pytest.mark.parametrize("stop", ["hold_other_brand", "exclude"])
async def test_full_checks_do_not_lengthen_a_record_of_a_seller_stopped_since(writes, stop):
    """Through the writer (it asks first) and by the bare statement (304 refuses it): the 30 days are not given."""
    from services.seller_admission import agent_admission as aa

    out = await live()
    if stop == "exclude":
        await _insert(writes, _person_row(brand_key="*", market="*", tier="excluded"))
    else:
        await _insert(writes, _person_row(brand_key="brand beta", held_at=_now(), held_by="p", held_reason="r"))
    res = await full_run(token=out["decision_token"])
    assert (res["show"], res["written"], res["reason"]) == (False, False, "excluded" if stop == "exclude" else "held")
    row = (await _agent_rows(writes))[0]
    assert row["checks_stage"] == "live"
    with pytest.raises(Exception, match="an agent may not admit"):
        async with writes.transaction():
            await writes.fetch_val(aa._MARK_STAGE_SQL)
            await writes.execute("UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + interval '700 hours' "
                                 "WHERE id = :i", {"i": row["id"]})


async def test_a_move_to_full_waits_for_a_hold_of_the_same_seller_and_is_then_refused(db):
    """Its only lock is the one the rule itself takes: without it, it would read the seller before the hold committed."""
    import asyncpg

    row = await _insert(db, _agent_row())
    beta = await _insert(db, _person_row(brand_key="brand beta"))
    holder, mover = await _pg(), await _pg()
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.execute("UPDATE public.seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = $1", beta)
        moving = mover.transaction()
        await moving.start()
        await mover.execute("SELECT set_config('pivota.seller_admission_stage_write', 'full', true)")
        move = asyncio.ensure_future(mover.execute(
            "UPDATE public.seller_admissions SET checks_stage = 'full', expires_at = decided_at + interval '700 hours' "
            "WHERE id = $1", row))
        await asyncio.sleep(0.3)
        waited = not move.done()
        await tx.commit()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await move
        assert waited and caught.value.constraint_name == "seller_admissions_agent_after_withdrawn_or_held"
    finally:
        await holder.close()
        await mover.close()
    assert (await _row(db, row))["checks_stage"] == "live"


async def test_a_seller_stopped_between_the_decision_and_the_row_lock_is_not_shown(writes, monkeypatch):
    """Another request admitted this key meanwhile, and then another brand was held: the row is unexpired, the seller is
    stopped."""
    from services.seller_admission import agent_admission as aa

    real = aa.PostgresStore.live_row_for_update

    async def late(self, key):
        await _insert(writes, {k: v for k, v in _agent_row().items()})
        await _insert(writes, _person_row(brand_key="brand beta", held_at=_now(), held_by="p", held_reason="r"))
        return await real(self, key)

    monkeypatch.setattr(aa.PostgresStore, "live_row_for_update", late)
    monkeypatch.setattr(aa, "_MARK_AGENT_SQL", "SELECT 1")  # the planted rows are a person's and another agent's
    out = await live()
    assert (out["show"], out["reason"], out["written"]) == (False, "held", False)


async def test_a_hold_that_waited_behind_a_clear_is_later_than_it(db):
    """Its clock is read after the lock: read before, the hold would be older than the clear it waited for, and stop
    nothing."""
    first = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    second = await _insert(db, _person_row(brand_key="brand beta"))
    ids = await _standing(db)
    clearer, holder = await _pg(), await _pg()
    try:
        tx = clearer.transaction()
        await tx.start()
        await clearer.execute("SELECT pg_advisory_xact_lock(hashtextextended('seller_admission:' || $1, 0))", DOMAIN)
        hold = asyncio.ensure_future(holder.execute(
            "UPDATE public.seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = $1", second))
        await asyncio.sleep(0.3)
        assert not hold.done()
        await clearer.execute("INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, "
                              "reason, owner_go_ref, record_ids) VALUES ($1, 'p', 'p@e.test', $2, $3, $4)", DOMAIN, _WHY, _GO, ids)
        await tx.commit()
        await hold
    finally:
        await clearer.close()
        await holder.close()
    assert ids == [first] and await _why_not(db, "brand gamma") == "held"


async def _past_the_triggers(db, sql, values=None):  # past the triggers: a restore, or a server clock that was wrong
    async with db.connection():
        await db.execute("SET session_replication_role = replica")
        try:
            await db.execute(sql, values or {})
        finally:
            await db.execute("RESET session_replication_role")


@pytest.mark.parametrize("what", ["held", "withdrawn", "cleared", "created"])
@pytest.mark.parametrize("ahead", ["1 year", "8000 years"])
async def test_a_time_in_the_future_never_lengthens_an_agents_record(db, what, ahead):
    """The ordering clock may be ahead of the wall clock; an agent row's life is counted from the wall clock."""
    row = await _insert(db, _person_row(brand_key="brand beta"))
    await (_hold(db, row) if what == "held" else _withdraw(db, row) if what != "created" else asyncio.sleep(0))
    if what == "created":
        await _past_the_triggers(db, f"UPDATE seller_admissions SET created_at = created_at + interval '{ahead}'")
    elif what == "cleared":
        await _clear(db)
        await _past_the_triggers(db, f"UPDATE seller_admission_seller_clears SET cleared_at = cleared_at + interval '{ahead}'")
    else:
        await _past_the_triggers(db, f"UPDATE seller_admissions SET {what}_at = {what}_at + interval '{ahead}'")
        await _clear(db)
    rid = await _insert(db, _agent_row(expires_at=_now() + timedelta(hours=23)))
    got = await _row(db, rid)
    for column in ("decided_at", "created_at"):
        assert abs(got[column] - _now()) < timedelta(minutes=1), column
    assert timedelta(hours=22) < got["expires_at"] - _now() < timedelta(hours=24)


@pytest.mark.parametrize("how", ["clock_steps_back", "decided_ahead", "decided_infinity"])
async def test_a_withdrawal_is_never_put_before_the_record_it_follows(db, how):
    row = await _insert(db, _person_row())
    wide = await _insert(db, _person_row(brand_key="*", tier="established"))
    if how == "clock_steps_back":  # what was written ten minutes "ago" is ten minutes ahead of the clock now
        await _past_the_triggers(db, "UPDATE seller_admissions SET created_at = created_at + interval '10 minutes', "
                         "decided_at = decided_at + interval '10 minutes'")
    else:
        await db.execute("UPDATE seller_admissions SET decided_at = " + (
            "now() + interval '10 seconds'" if how == "decided_ahead" else "'infinity'") + " WHERE id = :i", {"i": row})
    assert await _why_not(db, KEY) == "served_tier"
    await _withdraw(db, wide)
    assert await _why_not(db, KEY) == "withdrawn"


@pytest.mark.parametrize("decided", ["CURRENT_TIMESTAMP", "NULL"])
@pytest.mark.parametrize("stop", ["held", "withdrawn"])
async def test_a_record_written_late_in_a_long_transaction_is_not_stamped_with_its_start(db, decided, stop):
    """Both of the app's INSERTs send CURRENT_TIMESTAMP, the transaction's start. The trigger stamps the seller's clock under
    the lock, so what was committed meanwhile is before the record, and the record's later withdrawal is after it."""
    first = await _insert(db, _person_row(brand_key="*", tier="established"))
    late = await _pg()
    try:
        tx = late.transaction()
        await tx.start()
        started = await late.fetchval("SELECT now()")
        await asyncio.sleep(0.05)
        await (_hold(db, first) if stop == "held" else _withdraw(db, first))
        row = await late.fetchval(
            "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, created_at, decided_at) "
            f"VALUES ('{DOMAIN}', '{KEY}', 'US', 'established', 'person', CURRENT_TIMESTAMP, {decided}) RETURNING id")
        await tx.commit()
    finally:
        await late.close()
    got, before = await _row(db, row), await _row(db, first)
    for column in ("created_at", "decided_at"):
        assert started < before[f"{stop}_at"] < got[column], column
    assert await _why_not(db, KEY) == ("held" if stop == "held" else "served_tier")  # a live hold still covers the key
    await _withdraw(db, row)
    assert (await _row(db, row))["withdrawn_at"] > got["created_at"]


async def test_a_records_creation_time_never_changes(db):
    row = await _insert(db, _person_row())
    for value in ("now() + interval '1 hour'", "now() - interval '1 hour'", "'infinity'"):
        with pytest.raises(Exception, match="creation time never changes"):
            await db.execute(f"UPDATE seller_admissions SET created_at = {value} WHERE id = :i", {"i": row})


_MOVES = {"selling_domain": "'otherstore.test'", "brand_key": "'brand beta'", "market": "'SG'", "tier": "'excluded', market = '*'",
          "covered_merchant_ids": "'{m1}'"}


@pytest.mark.parametrize("column", sorted(_MOVES))
@pytest.mark.parametrize("how", ["held_before", "held_in_it", "withdrawn_in_it"])
async def test_a_record_that_stops_a_seller_keeps_its_key_and_tier(db, column, how):
    """Moved away, or made an exclusion and lifted, it would stop nothing, and no clear would be recorded."""
    row = await _insert(db, _person_row(**({"held_at": _now(), "held_by": "p", "held_reason": "r"} if how == "held_before" else {})))
    sets = {"held_before": "", "held_in_it": ", held_at = now(), held_by = 'p', held_reason = 'r'",
            "withdrawn_in_it": ", withdrawn_at = now(), withdrawn_by = 'p', withdraw_reason = 'r'"}[how]
    with pytest.raises(Exception, match="keeps its key and tier"):
        await db.execute(f"UPDATE seller_admissions SET {column} = {_MOVES[column]}{sets} WHERE id = :i", {"i": row})
    assert await _standing(db) == ([row] if how == "held_before" else [])


@pytest.mark.parametrize("market,tier", [("US", "established"), ("*", "excluded")])
@pytest.mark.parametrize("how", ["held_before", "held_in_it", "withdrawn_in_it"])
async def test_a_record_that_stops_a_seller_keeps_its_tier_when_nothing_else_changes(db, market, tier, how):
    """The tier alone: a record of every market needs no other column to become an exclusion, whose withdrawal is a lift."""
    held = {"held_at": _now(), "held_by": "p", "held_reason": "r"} if how == "held_before" else {}
    row = await _insert(db, _person_row(market=market, **held))
    sets = {"held_before": "", "held_in_it": ", held_at = now(), held_by = 'p', held_reason = 'r'",
            "withdrawn_in_it": ", withdrawn_at = now(), withdrawn_by = 'p', withdraw_reason = 'r'"}[how]
    with pytest.raises(Exception, match="keeps its key and tier"):
        await db.execute(f"UPDATE seller_admissions SET tier = '{tier}'{sets} WHERE id = :i", {"i": row})
    assert await _standing(db) == ([row] if how == "held_before" else [])


async def test_a_record_never_moves_to_another_seller(db):
    row = await _insert(db, _person_row())
    with pytest.raises(Exception, match="never moves to another seller"):
        await db.execute("UPDATE seller_admissions SET selling_domain = 'otherstore.test' WHERE id = :i", {"i": row})


@pytest.mark.parametrize("decided,created,serves", [
    ("before", "before", False), ("before", "after", False), ("after", "before", False), ("after", "after", True)])
async def test_only_a_record_both_decided_and_written_after_a_withdrawal_serves(db, decided, created, serves):
    row = await _insert(db, _person_row())
    await _withdraw(db, await _insert(db, _person_row(brand_key="*", tier="established")))
    at = {"before": "- interval '1 day'", "after": "+ interval '1 second'"}
    await _past_the_triggers(db, "UPDATE seller_admissions SET decided_at = w.t " + at[decided] + ", created_at = w.t " + at[created]
                             + " FROM (SELECT max(withdrawn_at) AS t FROM seller_admissions) w WHERE id = :i", {"i": row})
    assert await _why_not(db, KEY) == ("served_tier" if serves else "withdrawn")


_AHEAD = ("UPDATE seller_admissions SET decided_at = decided_at + interval '{0}', created_at = created_at + interval '{0}', "
          "expires_at = expires_at + interval '{0}'")


@pytest.mark.parametrize("ahead,shown", [("4 minutes", True), ("6 minutes", False), ("1 year", False)])
async def test_an_agent_row_written_while_the_servers_clock_was_ahead_is_not_shown(db, ahead, shown):
    await _insert(db, _agent_row())
    await _past_the_triggers(db, _AHEAD.format(ahead))
    assert (await _why_not(db, KEY) == "served_tier") is shown


async def test_such_a_row_gets_no_longer_life_and_lapses_at_once_and_the_next_call_admits_afresh(writes):
    from services.seller_admission import agent_admission as aa

    out = await live()
    await _past_the_triggers(writes, _AHEAD.format("1 year"))
    with pytest.raises(Exception, match="gets no longer life"):
        async with writes.transaction():
            await writes.fetch_val(aa._MARK_STAGE_SQL)
            await writes.execute("UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + interval '700 hours'")
    res = await full_run(token=out["decision_token"])
    assert (res["show"], res["written"]) == (False, False)
    again = await live()
    assert (again["show"], again["written"], again["reason"]) == (True, True, "live_checks_passed")
    rows = await _agent_rows(writes)
    assert len(rows) == 2
    old, new = sorted((dict(r) for r in rows), key=lambda r: r["id"])
    assert old["withdrawn_by"] == "agent:expired" and new["withdrawn_at"] is None
    assert timedelta(hours=23) < new["expires_at"] - _now() <= timedelta(hours=24)


@pytest.mark.parametrize("how", ["raw", "writers_statement"])
async def test_an_expired_row_is_never_given_a_longer_life(db, how):
    from services.seller_admission import agent_admission as aa

    row = await _plant_expired_agent(db)
    async with db.transaction():
        await db.fetch_val(aa._MARK_STAGE_SQL)
        if how == "raw":
            with pytest.raises(Exception, match="an expired agent row gets no longer life"):
                async with db.transaction():
                    await db.execute("UPDATE seller_admissions SET checks_stage = 'full', "
                                     "expires_at = decided_at + interval '720 hours' WHERE id = :i", {"i": row})
        else:  # its own condition: no row, so no error in the writer's transaction
            assert await db.fetch_val(aa._FULL_SQL, {"id": row, "evidence": "[]", "ttl": 2592000}) is None
    assert (await _row(db, row))["checks_stage"] == "live" and await _why_not(db, KEY) == "no_served_tier"


async def test_the_five_minutes_are_counted_from_the_clock_and_never_from_an_old_transactions_start(db):
    """A healthy row committed after a long transaction began is more than 5 minutes ahead of that transaction's start: it
    is shown, not lapsed, and may be moved to full. (Here: planted 5 minutes ahead, then a moment passes.)"""
    from services.seller_admission import agent_admission as aa

    row = await _insert(db, _agent_row())
    async with db.transaction():
        await db.execute("SELECT 1")
        await db.execute("SET LOCAL session_replication_role = replica")
        await db.execute("UPDATE seller_admissions SET decided_at = now() + interval '5 minutes 1 second', created_at = now() + "
                         "interval '5 minutes 1 second', expires_at = now() + interval '10 hours' WHERE id = :i", {"i": row})
        await db.execute("SET LOCAL session_replication_role = origin")
        assert await _why_not(db, KEY) == "no_served_tier"
        await asyncio.sleep(1.5)
        assert await _why_not(db, KEY) == "served_tier"
        seen = dict(await db.fetch_one(aa._LIVE_ROW_FOR_UPDATE_SQL, {"d": DOMAIN, "b": KEY, "m": "US"}))
        assert seen["unexpired"] is True
        assert await db.fetch_val(aa._EXPIRE_SQL, {"id": row}) is None
        with pytest.raises(Exception, match="only an expired, unheld"):
            async with db.transaction():
                await _withdraw(db, row, by="agent:expired")
        await db.fetch_val(aa._MARK_STAGE_SQL)
        assert await db.fetch_val(aa._FULL_SQL, {"id": row, "evidence": "[]", "ttl": 2592000}) == row


async def test_inside_one_long_statement_the_gate_may_hide_a_healthy_row_and_the_triggers_never_lapse_it(db):
    """The gate is STABLE and reads the statement's time, the triggers read the clock: where they disagree, less is shown and
    nothing is written."""
    import asyncpg

    row = await _insert(db, _agent_row())
    await _past_the_triggers(db, "UPDATE seller_admissions SET decided_at = now() + interval '5 minutes 1 second', created_at = "
                                 "now() + interval '5 minutes 1 second', expires_at = now() + interval '10 hours'")
    conn = await _pg()
    try:
        with pytest.raises(asyncpg.RaiseError) as caught:
            await conn.execute(f"""DO $do$ DECLARE said text; lapsed text := 'lapsed'; BEGIN
                PERFORM pg_sleep(1.5);
                said := (SELECT reason FROM public.seller_may_show('{DOMAIN}', '{KEY}', 'US', NULL));
                BEGIN
                    UPDATE public.seller_admissions SET withdrawn_at = now(), withdrawn_by = 'agent:expired', withdraw_reason = 'r'
                    WHERE id = {row};
                EXCEPTION WHEN check_violation THEN lapsed := 'refused'; END;
                RAISE EXCEPTION '% %', said, lapsed; END $do$""")
    finally:
        await conn.close()
    assert str(caught.value) == "no_served_tier refused"
    assert await _why_not(db, KEY) == "served_tier"


async def test_a_row_decided_ahead_that_nobody_lapsed_is_shown_again_when_the_clock_comes_near_it(db):
    """What stays true of the 5 minutes: until a live call lapses it, the row is only not shown."""
    await _insert(db, _agent_row())
    await _past_the_triggers(db, "UPDATE seller_admissions SET decided_at = now() + interval '5 minutes 1 second', created_at = "
                                 "now() + interval '5 minutes 1 second', expires_at = now() + interval '10 hours'")
    assert await _why_not(db, KEY) == "no_served_tier"
    await asyncio.sleep(1.5)
    assert await _why_not(db, KEY) == "served_tier"


@pytest.mark.parametrize("later,reason", [("0", "no_served_tier"), ("1 microsecond", "served_tier")])
async def test_a_record_whose_expiry_is_exactly_now_is_not_shown(db, later, reason):
    import asyncpg

    await _insert(db, _person_row())
    conn = await _pg()  # one DO block: its UPDATE and its question share one statement time
    try:
        tx = conn.transaction()
        await tx.start()
        with pytest.raises(asyncpg.RaiseError) as caught:
            await conn.execute(f"DO $do$ BEGIN UPDATE public.seller_admissions SET expires_at = statement_timestamp() + interval '{later}'; "
                               f"RAISE EXCEPTION '%', (SELECT reason FROM public.seller_may_show('{DOMAIN}', '{KEY}', 'US', NULL)); END $do$")
        await tx.rollback()
    finally:
        await conn.close()
    assert str(caught.value) == reason


@pytest.mark.parametrize("which", ["both", "created", "decided"])
async def test_a_persons_record_at_the_very_moment_of_a_withdrawal_does_not_serve(db, which):
    """Reachable at REPEATABLE READ, where the new row's clock is read from a snapshot older than the withdrawal."""
    old = await _insert(db, _person_row(brand_key="*", tier="established"))
    await _withdraw(db, old)
    await _insert(db, _person_row())
    t = "(SELECT withdrawn_at FROM seller_admissions WHERE id = :i)"
    created, decided = (t if which in ("both", w) else t + " + interval '1 second'" for w in ("created", "decided"))
    await _past_the_triggers(db, f"UPDATE seller_admissions SET created_at = {created}, decided_at = {decided} "
                                 "WHERE withdrawn_at IS NULL", {"i": old})
    assert await _why_not(db, KEY) == "withdrawn"


async def test_a_person_row_written_above_read_committed_never_serves_over_a_withdrawal_it_could_not_see(db):
    old = await _insert(db, _person_row(brand_key="*", tier="established"))
    await _past_the_triggers(db, "UPDATE seller_admissions SET created_at = now() + interval '1 hour', decided_at = now()")
    late = await _pg()
    try:
        tx = late.transaction(isolation="repeatable_read")
        await tx.start()
        await late.fetchval("SELECT count(*) FROM public.seller_admissions")
        await _withdraw(db, old)
        await late.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin) "
                           f"VALUES ('{DOMAIN}', '{KEY}', 'US', 'verified_retailer', 'person')")
        await tx.commit()
    finally:
        await late.close()
    assert await _why_not(db, KEY) == "withdrawn"


async def _by_merchant(db, merchant="m1", brand=KEY):
    return await db.fetch_val("SELECT reason FROM public.seller_may_show(NULL, :b, 'US', :m)", {"b": brand, "m": merchant})


async def test_a_hold_is_found_by_merchant_id(db):
    await _insert(db, _person_row(covered_merchant_ids=["m1"], held_at=_now(), held_by="p", held_reason="r"))
    await _insert(db, _person_row(selling_domain="otherstore.test", covered_merchant_ids=["m1"]))
    assert await _by_merchant(db) == "held"


@pytest.mark.parametrize("order", ["withdrawn_first", "withdrawn_last", "clock_stepped_back"])
async def test_by_merchant_id_another_sellers_withdrawal_is_undone_by_no_record(db, order):
    """The two sellers' times are not ordered: whatever they say, the withdrawal counts. By its own domain the record serves."""
    async def withdrawn():
        await _withdraw(db, await _insert(db, _person_row(selling_domain="otherstore.test", covered_merchant_ids=["m1"])))

    if order == "withdrawn_first":
        await withdrawn()
    await _insert(db, _person_row(covered_merchant_ids=["m1"]))
    if order == "clock_stepped_back":
        await _past_the_triggers(db, "UPDATE seller_admissions SET created_at = created_at + interval '1 hour', "
                                     "decided_at = decided_at + interval '1 hour'")
    if order != "withdrawn_first":
        await withdrawn()
    assert await _by_merchant(db) == "withdrawn"
    assert await _why_not(db, KEY) == "served_tier"
    # Asked with both, the domain is the seller's key: the other one's withdrawal is not its own.
    assert await db.fetch_val("SELECT reason FROM public.seller_may_show(:d, :b, 'US', 'm1')", {"d": DOMAIN, "b": KEY}) == "served_tier"


@pytest.mark.parametrize("other,reason", [
    ({"brand_key": "brand beta"}, "served_tier"), ({"market": "SG"}, "served_tier"), ({"covered_merchant_ids": ["m2"]}, "served_tier"),
    ({"tier": "excluded", "market": "*"}, "served_tier"), ({"brand_key": "*", "tier": "established"}, "withdrawn"),
    ({"market": "*"}, "withdrawn")])
async def test_by_merchant_id_only_a_covering_withdrawal_that_stays_down_counts(db, other, reason):
    await _withdraw(db, await _insert(db, _person_row(**{"selling_domain": "otherstore.test", "covered_merchant_ids": ["m1"], **other})))
    await _insert(db, _person_row(covered_merchant_ids=["m1"]))
    assert await _by_merchant(db) == reason


async def test_by_merchant_id_a_sellers_own_later_record_still_undoes_its_own_withdrawal(db):
    await _withdraw(db, await _insert(db, _person_row(covered_merchant_ids=["m1"])))
    assert await _by_merchant(db) == "withdrawn"
    await _insert(db, _person_row(covered_merchant_ids=["m1"]))
    assert await _by_merchant(db) == "served_tier"


@pytest.mark.parametrize("where", ["person", "agent"])
@pytest.mark.parametrize("start", ["spring", "autumn"])
async def test_the_writers_24_hours_are_24_hours_in_a_session_whose_clocks_change_today(db, start, where):
    """A POSIX zone whose clocks change within the next 24 hours, forward or back."""
    import asyncpg  # noqa: F401

    # The change falls 12 hours from now, at its own wall time: a start is read in the zone's standard time (UTC-5), an end
    # in its daylight time (UTC-4). A fixed 02:00 on today's date had already passed once the zone's day was a few hours old.
    at = _now() + timedelta(hours=12) - timedelta(hours=5 if start == "spring" else 4)
    change = f"{at.timetuple().tm_yday - 1}/{at:%H:%M:%S}"
    far = f"{(at.timetuple().tm_yday - 1 + 180) % 365}/2"
    zone = f"EST5EDT,{change},{far}" if start == "spring" else f"EST5EDT,{far},{change}"
    if where == "person":  # a person's expiry is kept as it was sent
        want = _now() + timedelta(days=3)
        row = await _insert(db, _person_row(expires_at=want))
        assert (await _row(db, row))["expires_at"] == want
        return
    conn = await _pg()
    try:
        await conn.execute(f"SET TimeZone = '{zone}'")
        got = await conn.fetchrow(
            "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, expires_at) VALUES "
            f"('{DOMAIN}', '{KEY}', 'US', 'verified_retailer', 'lane_request', 'live', CURRENT_TIMESTAMP + 86400 * INTERVAL '1 second') "
            "RETURNING extract(epoch FROM expires_at) - extract(epoch FROM decided_at) AS life, "
            "extract(epoch FROM (now() + interval '1 day')) - extract(epoch FROM now()) AS a_day")
    finally:
        await conn.close()
    assert int(got["a_day"]) == (23 if start == "spring" else 25) * 3600, "the zone's clocks must change today"
    assert abs(float(got["life"]) - 86400) < 1e-3


@pytest.mark.parametrize("value", ["infinity", "-infinity"])
async def test_an_agents_expiry_is_a_moment(db, value):
    import asyncpg

    conn = await _pg()
    try:
        with pytest.raises(asyncpg.CheckViolationError) as caught:
            await conn.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, "
                               f"expires_at) VALUES ('{DOMAIN}', '{KEY}', 'US', 'verified_retailer', 'lane_request', 'live', '{value}')")
    finally:
        await conn.close()
    assert caught.value.constraint_name == "ck_seller_admissions_origin_agent_expiry"


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
async def test_the_writer_and_the_clear_work_whatever_isolation_the_role_defaults_to(writes, level):
    """304 refuses their writes above READ COMMITTED, so each names its own level."""
    name = await writes.fetch_val("SELECT current_database()")
    await writes.execute(f"ALTER DATABASE {name} SET default_transaction_isolation = '{level}'")
    try:
        await writes.disconnect()
        await writes.connect()
        assert await writes.fetch_val("SELECT current_setting('default_transaction_isolation')") == level
        out = await live()
        assert (out["show"], out["written"]) == (True, True)
        async with writes.transaction(isolation="read_committed"):
            await _insert(writes, _person_row(brand_key="brand beta", held_at=_now(), held_by="p", held_reason="r"))
        assert (await _clear(writes))["held_records"] == 1
    finally:
        await writes.execute(f"ALTER DATABASE {name} RESET default_transaction_isolation")
        await writes.disconnect()
        await writes.connect()


@pytest.mark.parametrize("style", ["ISO", "German", "SQL, DMY", "Postgres"])
async def test_the_time_of_a_clear_is_iso_whatever_the_session_prints(db, style):
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    async with db.transaction():
        await db.execute(f"SET LOCAL DateStyle = '{style}'")
        await db.execute("SET LOCAL TimeZone = 'Asia/Kolkata'")
        at = (await _clear(db))["cleared_at"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", at), at
    assert abs(datetime.strptime(at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc) - _now()) < timedelta(minutes=1)


@pytest.mark.parametrize("reason", ["x" * 19 + " ", " " * 30, " " + "x" * 19 + " "])
async def test_the_tables_own_check_measures_a_reason_without_the_spaces_around_it(db, reason):
    row = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    with pytest.raises(Exception, match="ck_seller_admission_clears_reason"):
        await _insert_clear(db, reason=reason, record_ids=[row])


async def test_a_table_that_inherits_the_records_is_never_attested(writes):
    await writes.execute("CREATE TABLE public.seller_admissions_child () INHERITS (public.seller_admissions)")
    try:
        await _unattested("no_child_table")
    finally:
        await writes.execute("DROP TABLE public.seller_admissions_child")


async def test_a_move_to_full_waits_for_an_exclusion_and_is_then_refused(db):
    """Its functions are VOLATILE: a STABLE one would answer from the snapshot its UPDATE took before the wait."""
    import asyncpg

    row = await _insert(db, _agent_row())
    person, mover = await _pg(), await _pg()
    try:
        tx = person.transaction()
        await tx.start()
        await person.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin) "
                             f"VALUES ('{DOMAIN}', '{KEY}', '*', 'excluded', 'person')")
        moving = mover.transaction()
        await moving.start()
        await mover.execute("SELECT set_config('pivota.seller_admission_stage_write', 'full', true)")
        move = asyncio.ensure_future(mover.execute(
            "UPDATE public.seller_admissions SET checks_stage = 'full', expires_at = decided_at + interval '700 hours' "
            "WHERE id = $1", row))
        await asyncio.sleep(0.3)
        waited = not move.done()
        await tx.commit()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await move
        assert waited and caught.value.constraint_name == "seller_admissions_agent_while_excluded"
    finally:
        await person.close()
        await mover.close()
    assert (await _row(db, row))["checks_stage"] == "live"


async def test_both_indexes_are_made(db):
    rows = await db.fetch_all("SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN ('ix_seller_admissions_key', "
                              "'ix_seller_admission_clears_domain') ORDER BY 1")
    assert [r["indexdef"] for r in rows] == [
        "CREATE INDEX ix_seller_admission_clears_domain ON public.seller_admission_seller_clears USING btree (selling_domain, cleared_at)",
        "CREATE INDEX ix_seller_admissions_key ON public.seller_admissions USING btree (selling_domain, brand_key, market)"]


async def test_a_row_written_at_the_right_time_does_not_lapse_early(db):
    row = await _insert(db, _agent_row())
    with pytest.raises(Exception, match="only an expired, unheld"):
        await _withdraw(db, row, by="agent:expired")


@pytest.mark.parametrize("change", ["evidence = '[{\"note\": \"read again\"}]'", "expires_at = now() + interval '1 day'",
                                    "reviewer = 'someone'", "owner_go_ref = 'a message'", "decided_at = now()", "updated_at = now()"])
async def test_what_a_person_decided_on_a_live_record_can_still_be_brought_up_to_date(db, change):
    row = await _insert(db, _person_row())
    await db.execute(f"UPDATE seller_admissions SET {change} WHERE id = :i", {"i": row})
    assert await _why_not(db, KEY) == "served_tier"


@pytest.mark.parametrize("change", ["tier = 'established'", "tier = 'unverified', market = 'US'", "brand_key = 'zz'",
                                    "covered_merchant_ids = '{}'", "covered_merchant_ids = '{m1,m2}'"])
async def test_a_live_exclusion_is_never_edited_into_anything_else(db, change):
    """It would be a lift with no record of it, or a served record nobody wrote."""
    row = await _insert(db, _person_row(tier="excluded", market="*", covered_merchant_ids=["m1"]))
    with pytest.raises(Exception, match="keeps its key, tier and merchant ids"):
        await db.execute(f"UPDATE seller_admissions SET {change} WHERE id = :i", {"i": row})
    assert await _why_not(db, KEY) == "excluded"
    assert await db.fetch_val("SELECT reason FROM public.seller_may_show(NULL, :b, 'US', 'm1')", {"b": KEY}) == "excluded"


@pytest.mark.parametrize("change", ["tier = 'established'", "market = 'SG'", "brand_key = 'brand beta'", "covered_merchant_ids = '{m9}'"])
async def test_a_persons_live_record_keeps_its_key_tier_and_merchant_ids(db, change):
    row = await _insert(db, _person_row(covered_merchant_ids=["m1"]))
    with pytest.raises(Exception, match="keeps its key, tier and merchant ids"):
        await db.execute(f"UPDATE seller_admissions SET {change} WHERE id = :i", {"i": row})


@pytest.mark.parametrize("tier,market", [("excluded", "*"), ("verified_retailer", "US")])
async def test_no_persons_record_moves_to_another_domain(db, tier, market):
    row = await _insert(db, _person_row(tier=tier, market=market))
    with pytest.raises(Exception, match="never moves to another seller"):
        await db.execute("UPDATE seller_admissions SET selling_domain = 'otherstore.test' WHERE id = :i", {"i": row})


async def _insert_stale(db, columns):
    """A record whose key the key function spelled this way when it was written, and no longer does."""
    await db.execute("ALTER TABLE seller_admissions DROP CONSTRAINT ck_seller_admissions_brand_key_normal_form")
    row = await _insert(db, columns)
    await db.execute("ALTER TABLE seller_admissions ADD CONSTRAINT ck_seller_admissions_brand_key_normal_form "
                     "CHECK (brand_key = '*' OR brand_key IS NOT DISTINCT FROM public.seller_brand_key(brand_key)) NOT VALID")
    return row


_MOVE = "UPDATE seller_admissions SET brand_key = public.seller_brand_key(brand_key) WHERE id = :i"


@pytest.mark.parametrize("stale", ["Brand  Alpha", "inc", "* Inc."])
@pytest.mark.parametrize("tier,market", [("excluded", "*"), ("verified_retailer", "US"), ("established", "US")])
async def test_a_stale_key_moves_nowhere_and_a_new_record_under_the_current_key_is_the_stop(db, stale, tier, market):
    """If the key function ever changed: no move at all (not to its current form, which may be NULL or '*' for every brand,
    not to anything else), no hold, no withdrawal, no lift; no question finds it. The stop is a new record."""
    row = await _insert_stale(db, _person_row(brand_key=stale, tier=tier, market=market))
    for to in ("public.seller_brand_key(brand_key)", "'brand alpha'", "'*'", "'brand beta'"):
        with pytest.raises(Exception, match="keeps its key, tier and merchant ids|null value in column"):
            await db.execute(f"UPDATE seller_admissions SET brand_key = {to} WHERE id = :i", {"i": row})
    for stop in (_hold, _withdraw):
        with pytest.raises(Exception, match="never held" if (tier, stop) == ("excluded", _hold)
                           else "ck_seller_admissions_brand_key_normal_form"):
            await stop(db, row)
    assert (await _row(db, row))["brand_key"] == stale
    assert await _why_not(db, KEY) == "no_served_tier" and await _why_not(db, "brand beta") == "no_served_tier"
    await _insert(db, _person_row(tier="excluded", market="*"))
    assert await _why_not(db, KEY) == "excluded"
    with pytest.raises(Exception, match="live exclusion"):
        await _insert(db, _agent_row())


async def test_a_stale_record_that_is_already_held_stays_where_it_is_and_still_stops_the_seller(db):
    """Its stop is the seller's: found by its domain, whatever its key says, and it can be cleared. A person's record of that
    brand is no longer stopped by it."""
    row = await _insert_stale(db, _person_row(brand_key="Brand  Alpha", held_at=_now(), held_by="p", held_reason="r"))
    with pytest.raises(Exception, match="keeps its key and tier"):
        await db.execute("UPDATE seller_admissions SET brand_key = public.seller_brand_key(brand_key) WHERE id = :i", {"i": row})
    assert await _why_not(db, "brand beta") == "held" and await _standing(db) == [row]
    with pytest.raises(Exception, match="withdrawn or is held"):
        await _insert(db, _agent_row())
    await _insert(db, _person_row(brand_key="*", tier="established"))
    assert await _why_not(db, KEY) == "served_tier"
    assert (await _clear(db))["record_ids"] == [row]


async def test_where_another_live_record_has_the_current_key_it_is_withdrawn_before_the_new_stop_is_written(db):
    await _insert_stale(db, _person_row(brand_key="Brand  Alpha", tier="excluded", market="*"))
    other = await _insert(db, _person_row(tier="established", market="*", brand_key=KEY))
    with pytest.raises(Exception, match="ux_seller_admissions_live_key"):
        await _insert(db, _person_row(tier="excluded", market="*"))
    assert await _why_not(db, KEY) == "served_tier"
    await _withdraw(db, other)
    await _insert(db, _person_row(tier="excluded", market="*"))
    assert await _why_not(db, KEY) == "excluded"


async def test_by_merchant_id_two_sellers_live_records_on_one_id_serve_and_a_later_record_of_the_withdrawn_one_too(db):
    a = await _insert(db, _person_row(covered_merchant_ids=["m1"]))
    z = await _insert(db, _person_row(selling_domain="otherstore.test", covered_merchant_ids=["m1"]))
    got = dict(await db.fetch_one("SELECT * FROM public.seller_may_show_detail(NULL, :b, 'US', 'm1')", {"b": KEY}))
    assert (got["reason"], got["record_id"]) == ("served_tier", a)
    await _withdraw(db, z)
    assert await _by_merchant(db) == "withdrawn"
    await _withdraw(db, a)
    again = await _insert(db, _person_row(selling_domain="otherstore.test", covered_merchant_ids=["m1"]))
    assert await _by_merchant(db) == "withdrawn"  # A's withdrawal is another seller's for Z's new record
    assert await db.fetch_val("SELECT reason FROM public.seller_may_show('otherstore.test', :b, 'US', NULL)", {"b": KEY}) == "served_tier"
    assert again


@pytest.mark.parametrize("leg", ["ahead", "expired"])
async def test_inside_one_statement_full_and_lapse_read_the_clock(db, leg):
    """A row that comes within 5 minutes, or expires, while one statement runs: the triggers see it as it is now."""
    import asyncpg

    row = await _insert(db, _agent_row())
    if leg == "ahead":
        await _past_the_triggers(db, "UPDATE seller_admissions SET decided_at = now() + interval '5 minutes 1 second', created_at = "
                                     "now() + interval '5 minutes 1 second', expires_at = now() + interval '10 hours'")
    else:
        await _past_the_triggers(db, "UPDATE seller_admissions SET expires_at = now() + interval '1 second'")
    conn = await _pg()
    try:
        with pytest.raises(asyncpg.RaiseError) as caught:
            await conn.execute(f"""DO $do$ DECLARE full_is text := 'moved'; lapse_is text := 'lapsed'; BEGIN
                PERFORM pg_sleep(1.5);
                PERFORM set_config('pivota.seller_admission_stage_write', 'full', true);
                BEGIN
                    UPDATE public.seller_admissions SET checks_stage = 'full', expires_at = decided_at + interval '700 hours' WHERE id = {row};
                    RAISE EXCEPTION 'undo';
                EXCEPTION WHEN check_violation THEN full_is := 'refused'; WHEN raise_exception THEN NULL; END;
                BEGIN
                    UPDATE public.seller_admissions SET withdrawn_at = now(), withdrawn_by = 'agent:expired', withdraw_reason = 'r' WHERE id = {row};
                EXCEPTION WHEN check_violation THEN lapse_is := 'refused'; END;
                RAISE EXCEPTION '% %', full_is, lapse_is; END $do$""")
    finally:
        await conn.close()
    assert str(caught.value) == ("moved refused" if leg == "ahead" else "refused lapsed")


async def test_the_writers_reads_are_the_clocks_inside_its_transaction(db):
    """A row that expires after the writer's transaction began is expired to it, and lapses."""
    from services.seller_admission import agent_admission as aa

    row = await _insert(db, _agent_row())
    await _past_the_triggers(db, "UPDATE seller_admissions SET expires_at = now() + interval '1 second'")
    async with db.transaction():
        await db.execute("SELECT 1")
        await asyncio.sleep(1.5)
        seen = dict(await db.fetch_one(aa._LIVE_ROW_FOR_UPDATE_SQL, {"d": DOMAIN, "b": KEY, "m": "US"}))
        assert seen["unexpired"] is False
        assert await db.fetch_val(aa._EXPIRE_SQL, {"id": row}) == row


@pytest.mark.parametrize("state", ["live", "held", "withdrawn", "agent"])
async def test_a_records_id_never_changes(db, state):
    """A clear names the records it cleared by it."""
    row = await _insert(db, _agent_row() if state == "agent" else _person_row())
    if state in ("held", "withdrawn"):
        await (_hold if state == "held" else _withdraw)(db, row)
    with pytest.raises(Exception, match="id never changes"):
        await db.execute("UPDATE seller_admissions SET id = id + 1000 WHERE id = :i", {"i": row})


_WORDS = {"withdrawn_by": "agent:expired", "withdraw_reason": "r", "withdraw_owner_go_ref": "g"}


@pytest.mark.parametrize("origin", ["person", "agent"])
@pytest.mark.parametrize("column", sorted(_WORDS))
async def test_a_withdrawals_words_are_written_with_its_time_or_not_at_all(db, column, origin):
    make = _person_row if origin == "person" else _agent_row
    with pytest.raises(Exception, match="written with its time or not at all"):
        await _insert(db, make(**{column: _WORDS[column]}))
    row = await _insert(db, make())
    with pytest.raises(Exception, match="written with its time or not at all"):
        await db.execute(f"UPDATE seller_admissions SET {column} = :v WHERE id = :i", {"v": _WORDS[column], "i": row})


@pytest.mark.parametrize("origin", ["person", "agent"])
@pytest.mark.parametrize("stop", ["hold", "withdraw"])
async def test_a_record_that_already_says_it_lapsed_can_still_be_stopped(db, origin, stop):
    """Restored or planted: the words alone must never stand in the way of a hold."""
    row = await _insert(db, _person_row() if origin == "person" else _agent_row())
    await _past_the_triggers(db, "UPDATE seller_admissions SET withdrawn_by = 'agent:expired' WHERE id = :i", {"i": row})
    await db.execute("UPDATE seller_admissions SET updated_at = now() WHERE id = :i", {"i": row})
    await (_hold if stop == "hold" else _withdraw)(db, row)
    assert await _why_not(db, KEY) == ("held" if stop == "hold" else "withdrawn")


async def test_an_exclusion_is_never_held(db):
    """Lifted later, it would take the hold with it. It already stops the seller."""
    with pytest.raises(Exception, match="an exclusion is never held"):
        await _insert(db, _person_row(tier="excluded", market="*", held_at=_now(), held_by="p", held_reason="r"))
    row = await _insert(db, _person_row(tier="excluded", market="*"))
    with pytest.raises(Exception, match="an exclusion is never held"):
        await _hold(db, row)


@pytest.mark.parametrize("origin", ["person", "agent"])
async def test_no_record_is_written_already_lapsed(db, origin):
    make = _person_row if origin == "person" else _agent_row
    with pytest.raises(Exception, match="only an expired, unheld agent row lapses"):
        await _insert(db, make(withdrawn_at=_now(), withdrawn_by="agent:expired", withdraw_reason="r"))


@pytest.mark.parametrize("level", ["repeatable_read", "serializable"])
@pytest.mark.parametrize("what", ["hold", "withdraw", "insert_held", "insert_withdrawn"])
async def test_a_record_is_held_or_withdrawn_at_read_committed_only(db, level, what):
    """Above it the clock reads what was there before the lock: a hold could be put behind a clear that committed since."""
    import asyncpg

    row = await _insert(db, _person_row())
    sql = {"hold": "UPDATE public.seller_admissions SET held_at = now(), held_by = 'p', held_reason = 'r' WHERE id = %d" % row,
           "withdraw": "UPDATE public.seller_admissions SET withdrawn_at = now(), withdrawn_by = 'p', withdraw_reason = 'r' "
                       "WHERE id = %d" % row,
           "insert_held": "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, held_at, held_by, "
                          "held_reason) VALUES ('%s', 'brand beta', 'US', 'established', 'person', now(), 'p', 'r')" % DOMAIN,
           "insert_withdrawn": "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, withdrawn_at, "
                               "withdrawn_by, withdraw_reason) VALUES ('%s', 'brand beta', 'US', 'established', 'person', now(), "
                               "'p', 'r')" % DOMAIN}[what]
    conn = await _pg()
    try:
        tx = conn.transaction(isolation=level)
        await tx.start()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await conn.execute(sql)
        assert caught.value.constraint_name == "seller_admissions_stop_read_committed"
        await tx.rollback()
        tx = conn.transaction(isolation=level)  # and a person's ordinary record is still taken
        await tx.start()
        await conn.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin) "
                           f"VALUES ('{DOMAIN}', 'brand gamma', 'US', 'established', 'person')")
        await tx.commit()
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.mark.parametrize("planted", ["294276-12-31 23:59:59.999999+00", "infinity", "-infinity"])
@pytest.mark.parametrize("which", ["cleared_at", "held_at"])
async def test_at_the_last_moment_a_timestamp_can_hold_a_stop_is_still_taken(db, planted, which):
    """Adding a microsecond there is an error, which would refuse the hold and leave the seller shown."""
    first = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    live = await _insert(db, _person_row(brand_key="brand beta"))
    if which == "cleared_at":
        await _clear(db)
        await _past_the_triggers(db, f"UPDATE seller_admission_seller_clears SET cleared_at = '{planted}'")
    else:
        await _past_the_triggers(db, f"UPDATE seller_admissions SET held_at = '{planted}' WHERE id = :i", {"i": first})
    await _hold(db, live)
    assert await _why_not(db, "brand gamma") == "held"
    if planted == "-infinity":
        await _clear(db)
        assert await _why_not(db, "brand gamma") == "no_served_tier"


async def test_a_clear_is_later_than_a_hold_whose_time_is_ahead(db):
    row = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    await _past_the_triggers(db, "UPDATE seller_admissions SET held_at = held_at + interval '1 hour'")
    await _clear(db)
    assert await db.fetch_val("SELECT cleared_at > (SELECT held_at FROM seller_admissions WHERE id = :i) "
                              "FROM seller_admission_seller_clears", {"i": row})
    assert await _standing(db) == []


async def test_one_stores_times_move_no_other_stores(db):
    other = await _insert(db, _person_row(selling_domain="otherstore.test", held_at=_now(), held_by="p", held_reason="r"))
    await _clear(db, "otherstore.test")
    await _insert(db, _person_row(selling_domain="otherstore.test", brand_key="brand beta"))
    await _past_the_triggers(db, "UPDATE seller_admissions SET held_at = held_at + interval '1 year', created_at = created_at + interval '1 year' "
                     "WHERE id = :i", {"i": other})
    await _past_the_triggers(db, "UPDATE seller_admission_seller_clears SET cleared_at = cleared_at + interval '2 years'")
    row = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    assert abs((await _row(db, row))["held_at"] - _now()) < timedelta(minutes=1)


@pytest.mark.parametrize("sent", ["2026-01-01", "2036-01-01"])
async def test_a_record_written_withdrawn_is_withdrawn_at_the_sellers_clock_whatever_time_is_sent(db, sent):
    row = await _insert(db, _person_row(withdrawn_at=datetime.fromisoformat(sent).replace(tzinfo=timezone.utc), withdrawn_by="p",
                                        withdraw_reason="r"))
    assert abs((await _row(db, row))["withdrawn_at"] - _now()) < timedelta(minutes=1)


async def test_a_held_record_inserted_behind_a_clear_is_later_than_it(db):
    """Its time is read after the lock: read before, it would be older than the clear it waited for, and stop nothing."""
    first = await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    clearer, holder = await _pg(), await _pg()
    try:
        tx = clearer.transaction()
        await tx.start()
        await clearer.execute("SELECT pg_advisory_xact_lock(hashtextextended('seller_admission:' || $1, 0))", DOMAIN)
        insert = asyncio.ensure_future(holder.execute(
            "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin, held_at, held_by, held_reason) "
            "VALUES ($1, 'brand beta', 'US', 'established', 'person', now(), 'p', 'r')", DOMAIN))
        await asyncio.sleep(0.3)
        assert not insert.done()
        await clearer.execute("INSERT INTO public.seller_admission_seller_clears (selling_domain, cleared_by, cleared_by_email, "
                              "reason, owner_go_ref, record_ids) VALUES ($1, 'p', 'p@e.test', $2, $3, $4)", DOMAIN, _WHY, _GO, [first])
        await tx.commit()
        await insert
    finally:
        await clearer.close()
        await holder.close()
    assert len(await _standing(db)) == 1 and await _why_not(db, "brand gamma") == "held"


async def test_a_clears_settings_do_not_outlive_it(db):
    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    async with db.connection():
        await _clear(db)
        assert await db.fetch_val("SELECT current_setting('lock_timeout')") == "0"
        assert await db.fetch_val("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()") == 0


async def test_a_reason_the_code_takes_is_one_the_table_takes(db):
    """Otherwise the refusal is the database's, and its log carries the whole row."""
    from services.seller_admission import hold_clear

    await _insert(db, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    samples = ["\ufdfa ab cd", "\ufdfa" * 6 + " ab cd ef gh ij", "ab cd ef gh" + " " * 20, "store page read and fine",
               "exactly twenty ab cd", "nineteen chars ab c", "word " * 10 + "y" * 1951, "ab cd ef gh " + "y" * 1988,
               "ab cd ef gh " + "y" * 1989, "\u5546\u5e97 \u9000\u8d27 \u9875\u9762 \u5df2\u7ecf \u91cd\u65b0 \u9605\u8bfb \u786e\u8ba4"]
    taken = 0
    for reason in samples:
        if not hold_clear.reason_is_typed(reason):
            continue
        taken += 1
        async with db.transaction(force_rollback=True):
            await _insert_clear(db, reason=reason)
    assert taken >= 3


async def test_a_full_check_where_a_persons_record_serves_the_key_gives_no_longer_life_and_no_fault(writes):
    """The gate says shown through the person's '*' record while the seller is stopped elsewhere."""
    out = await live()
    await _insert(writes, _person_row(brand_key="*", market="*", tier="established"))
    await _insert(writes, _person_row(brand_key="brand beta", held_at=_now(), held_by="p", held_reason="r"))
    res = await full_run(token=out["decision_token"])
    assert (res["show"], res["reason"], res["tier"], res["written"]) == (True, "person_record_serves", "established", False)
    assert (await _agent_rows(writes))[0]["checks_stage"] == "live"


@pytest.mark.parametrize("host", ["www.examplestore.test", "shop.examplestore.test", "EXAMPLESTORE.TEST", "a.b.examplestore.test"])
async def test_every_subdomain_of_a_held_store_is_the_same_seller(writes, host):
    await _insert(writes, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    from services.seller_admission import agent_admission as aa

    out = await aa.run_live_admission(mode="on", seller_host=host, brand="Brand Beta", market="SG", facts=facts(currency="SGD"))
    assert (out["show"], out["reason"], out["written"]) == (False, "held", False)


async def test_a_stores_myshopify_name_and_its_public_domain_are_two_keys_which_nothing_stored_pairs(writes):
    """A KNOWN GAP, pinned so that closing it is seen: a hold under one name does not stop the other. The two-key gate of
    part 2 asks with both; LIVE_LANE_SERVE=on stays refused until it exists."""
    from services.seller_admission import agent_admission as aa

    await _insert(writes, _person_row(selling_domain="examplestore.myshopify.com", held_at=_now(), held_by="p", held_reason="r"))
    out = await aa.run_live_admission(mode="report", seller_host="www.examplestore.myshopify.com", brand=BRAND, market="US",
                                      facts=facts())
    assert out["would"]["reason"] == "held"
    out = await aa.run_live_admission(mode="report", seller_host=HOST, brand=BRAND, market="US", facts=facts())
    assert out["would"]["reason"] == "live_checks_passed"


async def test_a_lapsed_agent_row_does_not_keep_the_seller_down(db):
    expired = await _plant_expired_agent(db)
    await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'agent:expired', "
                     "withdraw_reason = 'expired' WHERE id = :id", {"id": expired})
    await _insert(db, _agent_row())


async def test_a_concurrent_withdrawal_and_agent_insert_are_ordered_by_the_advisory_lock(db):
    """Two sessions: A withdraws a covering person row and has not committed; B's agent insert for the same seller
    waits on A's lock, then sees the withdrawal and is refused. Without the lock B would insert on A's stale view."""
    import asyncpg

    person = await _insert(db, _person_row(brand_key="*", market="*", tier="established"))
    url = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    a = await asyncpg.connect(url)
    b = await asyncpg.connect(url)
    try:
        tx = a.transaction()
        await tx.start()
        await a.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'reviewer-a', "
                        "withdraw_reason = 'retired' WHERE id = $1", person)

        async def agent_insert():
            now = _now()
            return await b.fetchval(
                "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, "
                "evidence, decided_at, expires_at) VALUES ($1, $2, 'US', 'verified_retailer', 'lane_request', 'live', "
                "$3::jsonb, $4, $5) RETURNING id", DOMAIN, KEY, json.dumps([item()]), now, now + timedelta(hours=23))

        task = asyncio.ensure_future(agent_insert())
        await asyncio.sleep(0.5)
        assert not task.done(), "the agent insert did not wait for the withdrawal's lock"
        await tx.commit()
        with pytest.raises(Exception) as caught:
            await asyncio.wait_for(task, timeout=10)
        assert "withdrawn or is held" in str(caught.value)
    finally:
        await a.close()
        await b.close()
    assert int(await db.fetch_val("SELECT COUNT(*) FROM seller_admissions WHERE origin <> 'person'")) == 0


async def test_an_agents_transaction_never_writes_a_persons_row(db):
    person = await _insert(db, _person_row(tier="unverified"))
    async with db.transaction():
        await db.fetch_val("SELECT set_config('pivota.seller_admission_actor', 'agent', true)")
        with pytest.raises(Exception) as caught:
            async with db.transaction():  # a savepoint, so the outer transaction survives the refusal
                await db.execute("UPDATE seller_admissions SET reviewer = 'x' WHERE id = :id", {"id": person})
        assert "never updates a person" in str(caught.value)
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await _insert(db, _person_row(market="SG"))
        assert "never writes a person" in str(caught.value)
        await _insert(db, _agent_row(market="SG"))  # its own row is fine
    # The mark is transaction-local: a person's own update afterwards is not refused.
    await db.execute("UPDATE seller_admissions SET reviewer = 'someone' WHERE id = :id", {"id": person})
    assert (await _row(db, person))["reviewer"] == "someone"


# ── seller_may_show, over the shared case file ───────────────────────────────────────────────────────────


async def _plant(db, spec: Dict[str, Any]) -> int:
    spec = dict(spec)
    held, withdrawn = spec.pop("held", False), spec.pop("withdrawn", False)
    expired, lapsed = spec.pop("expired", False), spec.pop("lapsed", False)
    days = spec.pop("decided_days_ago", None)
    now = _now()
    if spec.get("origin") != "person":
        spec.setdefault("evidence", json.dumps([item()]))
        if expired or lapsed:
            rid = await _plant_expired_agent(db, **{k: v for k, v in spec.items() if k != "evidence"})
        else:
            spec.setdefault("decided_at", now)
            spec.setdefault("expires_at", now + timedelta(hours=23))
            rid = await _insert(db, spec)
    else:
        spec.setdefault("evidence", "[]")
        if expired:
            spec["expires_at"] = now - timedelta(days=1)
        if days is not None:
            spec["decided_at"] = now - timedelta(days=days)
        rid = await _insert(db, spec)
    if lapsed:
        await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'agent:expired', "
                         "withdraw_reason = 'expired' WHERE id = :id", {"id": rid})
    if held:
        await db.execute("UPDATE seller_admissions SET held_at = CURRENT_TIMESTAMP, held_by = 'agent:live_checks', "
                         "held_reason = 'live_check_unreadable' WHERE id = :id", {"id": rid})
    if withdrawn:
        await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'r', "
                         "withdraw_reason = 'w' WHERE id = :id", {"id": rid})
    return rid


@pytest.mark.parametrize("case", _CASES["cases"], ids=[c["name"] for c in _CASES["cases"]])
async def test_seller_may_show_agrees_with_the_case_file(db, case):
    for spec in case["rows"]:
        await _plant(db, spec)
    ask = case["ask"]
    row = await db.fetch_one(
        "SELECT show, tier, reason FROM seller_may_show(CAST(:d AS TEXT), CAST(:b AS TEXT), CAST(:m AS TEXT), "
        "CAST(:mid AS TEXT))", {"d": ask["domain"], "b": ask["brand"], "m": ask["market"], "mid": ask["merchant_id"]})
    assert dict(row) == case["expect"]


def test_the_case_file_names_every_reason_and_invented_names_only():
    reasons = {c["expect"]["reason"] for c in _CASES["cases"]}
    assert reasons == {"excluded", "no_seller_key", "empty_brand_key", "invalid_market", "held", "withdrawn",
                       "served_tier", "no_served_tier"}
    domains = {r["selling_domain"] for c in _CASES["cases"] for r in c["rows"]}
    domains |= {c["ask"]["domain"] for c in _CASES["cases"]}
    assert all(d in (None, "", "com") or d.rstrip("/").split("/")[2 if "://" in d else 0].endswith(".test")
               for d in domains), domains


async def test_the_detail_names_the_deciding_records_origin(db):
    rid = await _insert(db, _agent_row())
    row = dict(await db.fetch_one("SELECT * FROM seller_may_show_detail('examplestore.test', 'Brand Alpha', 'US', NULL)"))
    assert row == {"show": True, "tier": "verified_retailer", "reason": "served_tier", "record_id": rid,
                   "origin": "lane_request"}


# ── the writer, on the real record ───────────────────────────────────────────────────────────────────────


def facts(**over: Any):
    from services.seller_admission import agent_admission as aa

    base = dict(store_answered=True, currency="USD", brand_listed=True, brand_in_stock=True, read_at=READ_AT)
    base.update(over)
    return aa.DoorFacts(**base)


def full(**over: Any):
    from services.seller_admission import agent_admission as aa

    out = {n: aa.FullCheckFact(True, f"https://{DOMAIN}/policies/{n.replace('_', '-')}", READ_AT)
           for n in aa.FULL_CHECKS}
    for name, found in over.items():
        out[name] = aa.FullCheckFact(found, out[name].source, READ_AT)
    return out


async def live(mode="on", host=HOST, brand=BRAND, market="US", **over):
    from services.seller_admission import agent_admission as aa

    return await aa.run_live_admission(mode=mode, seller_host=host, brand=brand, market=market, facts=facts(**over))


async def full_run(token, mode="on", host=HOST, market="US", **over):
    from services.seller_admission import agent_admission as aa

    return await aa.run_full_checks(mode=mode, seller_host=host, brand=BRAND, market=market, checks=full(**over),
                                    decision_token=token)


@pytest.fixture
def hold_mode(monkeypatch):
    """LIVE_CHECK_FAIL_ACTION switched to 'hold' (a code edit in real life): the held-row behaviour stays tested."""
    from services.seller_admission import agent_admission as aa

    monkeypatch.setattr(aa, "LIVE_CHECK_FAIL_ACTION", "hold")


@pytest.fixture
async def writes(db):
    """P1's admission_mode set to 'report', the mode under which `on` makes widening writes."""
    await db.execute("UPDATE seller_admission_settings SET admission_mode = 'report'")
    yield db


async def _agent_rows(db):
    return [dict(r) for r in await db.fetch_all(
        "SELECT * FROM seller_admissions WHERE origin <> 'person' ORDER BY id")]


def _evidence(row):
    return row["evidence"] if isinstance(row["evidence"], list) else json.loads(row["evidence"])


async def test_on_admits_with_a_24_hour_expiry_and_a_token_then_serves_it(writes):
    import hashlib

    out = await live()
    token = out.pop("decision_token")
    assert out == {"show": True, "tier": "verified_retailer", "reason": "live_checks_passed", "checks_stage": "live",
                   "mode": "on", "written": True}
    [row] = await _agent_rows(writes)
    assert (row["selling_domain"], row["brand_key"], row["market"], row["tier"], row["origin"], row["checks_stage"]) == (
        DOMAIN, KEY, "US", "verified_retailer", "lane_request", "live")
    assert row["expires_at"] - row["decided_at"] == timedelta(hours=24)
    assert row["decision_token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    assert row["reviewer"] is None and row["owner_go_ref"] is None and row["held_at"] is None
    assert [e["check"] for e in _evidence(row)] == [
        "store_answered", "currency", "brand_listed", "brand_in_stock", "not_quarantined", "not_test_merchant",
        "brand_list", "not_excluded"]
    assert {e["check"]: e["source"] for e in _evidence(row)}["brand_list"] == "brand_list.not_published"
    again = await live(currency="EUR")  # served now, and a live check of THIS call fails: not shown, the row stands
    assert (again["show"], again["reason"], again["written"]) == (False, "live_check_failed", False)
    again = await live()
    assert (again["show"], again["reason"], again["written"]) == (True, "served_tier", False)
    assert "decision_token" not in again
    assert len(await _agent_rows(writes)) == 1


@pytest.mark.parametrize("planted", [False, True], ids=["empty_shadow", "planted_shadow"])
@pytest.mark.parametrize("kind,over", [
    ("excluded", {"tier": "excluded", "market": "*"}),
    ("withdrawn", {"withdrawn_at": datetime(2026, 11, 1, tzinfo=timezone.utc), "withdrawn_by": "p", "withdraw_reason": "r"}),
    ("held", {"held_at": datetime(2026, 11, 1, tzinfo=timezone.utc), "held_by": "p", "held_reason": "r"}),
])
async def test_the_writer_never_shows_or_admits_a_stopped_seller_in_a_session_with_shadow_tables(writes, kind, over, planted):
    """A TEMP TABLE named like the record is searched before it. An empty one used to read 'no_served_tier', which is
    not a stop, so passing live checks admitted the seller (into the TEMP TABLE, past every guard) and showed it."""
    await _insert(writes, _person_row(**over))
    async with writes.connection():
        try:
            await writes.execute("CREATE TEMP TABLE seller_admissions (LIKE public.seller_admissions INCLUDING DEFAULTS)")
            await writes.execute("CREATE TEMP TABLE seller_admission_settings (LIKE public.seller_admission_settings)")
            await writes.execute("INSERT INTO pg_temp.seller_admission_settings SELECT * FROM public.seller_admission_settings")
            if planted:
                await writes.execute(
                    "INSERT INTO pg_temp.seller_admissions (selling_domain, brand_key, market, tier, origin, decided_at) "
                    f"VALUES ('{DOMAIN}', '*', '*', 'established', 'person', now())")
            out = await live()
            assert await writes.fetch_val("SELECT count(*) FROM pg_temp.seller_admissions") == int(planted)
        finally:
            await writes.execute("DROP TABLE IF EXISTS pg_temp.seller_admissions")
            await writes.execute("DROP TABLE IF EXISTS pg_temp.seller_admission_settings")
    assert (out["show"], out["reason"], out["written"]) == (False, kind, False)
    assert await _agent_rows(writes) == []


# ── the writer pins its path and attests the record ──────────────────────────────────────────────────────

async def test_the_pin_lasts_only_for_the_writers_transactions(writes):
    async with writes.connection():
        before = await writes.fetch_val("SHOW search_path")
        await live()
        assert await writes.fetch_val("SHOW search_path") == before


@pytest.fixture(autouse=True)
def _attest_afresh(monkeypatch):
    """The attestation is cached per process: each test starts before the first use."""
    from services.seller_admission import agent_admission as aa

    monkeypatch.setattr(aa, "_attestation", None)


async def _unattested(clause, call=live, **kw):
    from services.seller_admission import agent_admission as aa

    with pytest.raises(aa.NoDecision) as caught:
        await call(**kw)
    assert caught.value.reason == f"record_unattested:{clause}"


_T = "ALTER TABLE public.seller_admissions"
_PINNED = "SET search_path = pg_catalog, public, pg_temp"
_REST = "SET standard_conforming_strings = on SET row_security = off"
_BROKEN = [
    ("guards_are_on", f"{_T} DISABLE TRIGGER seller_admissions_guard_insert",
     f"{_T} ENABLE TRIGGER seller_admissions_guard_insert"),
    ("guards_are_on", f"{_T} ENABLE REPLICA TRIGGER seller_admissions_guard_update",
     f"{_T} ENABLE TRIGGER seller_admissions_guard_update"),
    ("guards_are_on", "SET session_replication_role = replica", "RESET session_replication_role"),
    ("functions_are_pinned", "ALTER FUNCTION public.seller_may_show_detail(text,text,text,text) RESET ALL",
     f"ALTER FUNCTION public.seller_may_show_detail(text,text,text,text) {_PINNED} {_REST}"),
    ("functions_are_pinned", "ALTER FUNCTION public.seller_admissions_guard_insert() SET search_path = public",
     f"ALTER FUNCTION public.seller_admissions_guard_insert() {_PINNED}"),
    *[("guards_are_on", f"ALTER TABLE public.seller_admission_seller_clears DISABLE TRIGGER seller_admission_clears_guard_{t}",
       f"ALTER TABLE public.seller_admission_seller_clears ENABLE TRIGGER seller_admission_clears_guard_{t}")
      for t in ("row", "truncate")],
    *[("functions_are_pinned", f"ALTER FUNCTION public.{f} RESET {setting}", f"ALTER FUNCTION public.{f} {_PINNED} {_REST}")
      for f in ("seller_admission_blocked_at(text,text,timestamptz,timestamptz)", "seller_admission_clears_guard()",
                "seller_admission_clock(text)", "seller_admission_standing_ids(text)",
                "seller_admission_refuse_agent(text,text,text)") for setting in ("search_path", "ALL")],
    *[("functions_are_pinned", f"ALTER FUNCTION public.seller_may_show(text,text,text,text) RESET {setting}",
       f"ALTER FUNCTION public.seller_may_show(text,text,text,text) {_PINNED} {_REST}")
      for setting in ("row_security", "standard_conforming_strings")],
    ("the_tables", "ALTER TABLE public.seller_admission_settings RENAME TO seller_admission_settings_real",
     "ALTER TABLE public.seller_admission_settings_real RENAME TO seller_admission_settings"),
]


@pytest.mark.parametrize("mode", ["on", "report"])
@pytest.mark.parametrize("clause,break_it,mend_it", _BROKEN, ids=[f"{c}-{i}" for i, (c, _b, _m) in enumerate(_BROKEN)])
async def test_no_decision_is_made_on_a_record_that_is_not_attested(writes, clause, break_it, mend_it, mode):
    async with writes.connection():
        await writes.execute(break_it)
        try:
            await _unattested(clause, mode=mode)
            await _unattested(clause, call=full_run, token="x" * 43, mode=mode)
        finally:
            await writes.execute(mend_it)
    assert await _count(writes) == 0


@pytest.mark.parametrize("table", ["seller_admission_seller_clears", "seller_admission_settings"])
async def test_row_security_on_another_table_of_the_record_is_not_attested(writes, table):
    role = f"seller_304_rls2_{os.getpid()}"
    async with writes.connection():
        await writes.execute(f"CREATE ROLE {role}")
        try:
            await writes.execute(f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {role}")
            await writes.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
            await writes.execute(f"SET ROLE {role}")
            await _unattested("no_row_is_hidden")
        finally:
            await writes.execute("RESET ROLE")
            await writes.execute(f"ALTER TABLE public.{table} DISABLE ROW LEVEL SECURITY")
            await writes.execute(f"DROP OWNED BY {role}")
            await writes.execute(f"DROP ROLE {role}")


async def test_row_security_that_hides_the_record_is_not_attested(writes):
    """With row security on and no policy the real record reads as empty to this role. 304's functions pin row_security =
    off, which errors instead of hiding, and the attestation refuses before they are asked."""
    role = f"seller_304_rls_{os.getpid()}"
    await _insert(writes, _person_row(tier="excluded", market="*"))
    async with writes.connection():
        await writes.execute(f"CREATE ROLE {role}")
        try:
            await writes.execute(f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {role}")
            await writes.execute(f"{_T} ENABLE ROW LEVEL SECURITY")
            await writes.execute(f"SET ROLE {role}")
            with pytest.raises(Exception, match="row-level security"):  # 304's functions refuse to read past it
                await writes.fetch_val("SELECT reason FROM public.seller_may_show(:d, :b, 'US', NULL)", {"d": DOMAIN, "b": KEY})
            await _unattested("no_row_is_hidden")
        finally:
            await writes.execute("RESET ROLE")
            await writes.execute(f"{_T} DISABLE ROW LEVEL SECURITY")
            await writes.execute(f"DROP OWNED BY {role}")
            await writes.execute(f"DROP ROLE {role}")


async def test_the_attestation_is_asked_at_first_use_and_then_only_when_it_is_five_minutes_old(writes, monkeypatch):
    from services.seller_admission import agent_admission as aa

    clock = [1000.0]
    monkeypatch.setattr(aa.time, "monotonic", lambda: clock[0])
    asked = []
    real = aa.database.fetch_one

    async def counting(query, *a, **k):
        asked.append(query == aa._ATTEST_SQL)
        return await real(query, *a, **k)

    monkeypatch.setattr(aa.database, "fetch_one", counting)
    assert aa.attestation_payload() == {"attested": None, "failed": [], "age_seconds": None}
    for at, times in ((1000.0, 1), (1000.0, 1), (1299.9, 1), (1300.0, 2), (1300.1, 2)):
        clock[0] = at
        await live(mode="report")
        assert sum(asked) == times, at
    clock[0] = 1310.0
    assert aa.attestation_payload() == {"attested": True, "failed": [], "age_seconds": 10}
    # A failed answer is kept for 30 seconds only, and one that passes later ends it.
    await writes.execute(f"{_T} DISABLE TRIGGER seller_admissions_guard_insert")
    clock[0] = 1600.0
    await _unattested("guards_are_on")
    clock[0] = 1630.0
    await _unattested("guards_are_on")
    assert sum(asked) == 4  # still failing: asked again after 30 seconds
    await writes.execute(f"{_T} ENABLE TRIGGER seller_admissions_guard_insert")
    clock[0] = 1659.9
    await _unattested("guards_are_on")
    assert sum(asked) == 4
    assert aa.attestation_payload() == {"attested": False, "failed": ["guards_are_on"], "age_seconds": 29}
    clock[0] = 1660.0
    await live(mode="report")
    assert sum(asked) == 5 and aa.attestation_payload()["attested"] is True


async def test_an_attestation_that_could_not_be_read_is_no_decision_and_is_not_kept(writes, monkeypatch):
    from services.seller_admission import agent_admission as aa

    with monkeypatch.context() as broken:
        broken.setattr(aa, "_ATTEST_SQL", "SELECT x FROM no_such_table_here")
        with pytest.raises(aa.NoDecision) as caught:
            await live()
        assert caught.value.reason.startswith("record_unattested:unreadable:")
        assert aa.attestation_payload()["attested"] is None
    assert (await live())["show"] is True


async def test_a_seller_with_no_store_of_ours_never_waits_on_the_test_merchant_policy(writes, monkeypatch):
    from services import test_merchant_policy as tmp

    async def never(*_a, **_k):
        raise AssertionError("read")

    monkeypatch.setattr(tmp, "get_excluded_merchant_ids", never)
    assert (await live())["show"] is True


async def test_the_writers_transaction_pins_its_path_in_its_first_statement(writes, monkeypatch):
    from services.seller_admission import agent_admission as aa

    await live(mode="report")  # the attestation is cached
    begun, sent = [], []
    real_tx, real_val = aa.database.transaction, aa.database.fetch_val
    monkeypatch.setattr(aa.database, "transaction", lambda *a, **k: (begun.append(1), real_tx(*a, **k))[1])

    async def val(query, *a, **k):
        sent.append((len(begun), query))
        return await real_val(query, *a, **k)

    monkeypatch.setattr(aa.database, "fetch_val", val)
    await live()
    assert len(begun) == 1
    first = [q for n, q in sent if n == 1][0]
    assert "set_config('search_path', 'pg_catalog, public, pg_temp', true)" in first


@pytest.mark.parametrize("state", ["first_seen_empty_record", "lifted_exclusion", "lapsed", "expired"])
async def test_a_seller_the_gate_legitimately_knows_nothing_of_is_still_admitted(writes, state):
    """Why neither 'it has a row' nor 'the table is empty' may stop a no_served_tier: each of these is a seller an agent
    may admit."""
    past = datetime(2026, 11, 1, tzinfo=timezone.utc)
    if state == "lifted_exclusion":
        await _insert(writes, _person_row(tier="excluded", market="*", withdrawn_at=past, withdrawn_by="p",
                                          withdraw_reason="lifted"))
    elif state == "lapsed":
        await _plant_expired_agent(writes, withdrawn_at=past, withdrawn_by="agent:expired", withdraw_reason="expired")
    elif state == "expired":
        await _plant_expired_agent(writes)
    visible = await _count(writes)
    assert visible == (0 if state == "first_seen_empty_record" else 1)
    assert await writes.fetch_val("SELECT reason FROM public.seller_may_show(:d, :b, 'US', NULL)",
                                  {"d": DOMAIN, "b": KEY}) == "no_served_tier"
    out = await live()
    assert (out["show"], out["reason"], out["written"]) == (True, "live_checks_passed", True)


@pytest.mark.parametrize("spelling", ["Brand Alpha.", "Brand Alpha!", "Brand-Alpha", "Brand Alpha Official", "Brand Beta"])
@pytest.mark.parametrize("mode", ["on", "report"])
async def test_a_held_seller_is_not_shown_under_another_spelling_of_the_brand(writes, spelling, mode):
    await _insert(writes, _person_row(held_at=_now(), held_by="p", held_reason="r"))
    from services.seller_admission import agent_admission as aa

    out = await aa.run_live_admission(mode=mode, seller_host=HOST, brand=spelling, market="US", facts=facts())
    answer = out["would"] if mode == "report" else out
    assert (answer["show"], answer["reason"], out["written"]) == (False, "held", False)
    assert await _count(writes) == 1


@pytest.mark.parametrize("row", ["person", "agent"])
async def test_a_served_seller_is_not_shown_when_a_live_check_of_this_call_fails_and_its_record_stands(writes, row):
    rid = await _insert(writes, _person_row() if row == "person" else _agent_row())
    before = await _row(writes, rid)
    for over in ({"currency": "SGD"}, {"brand_in_stock": False}, {"store_answered": False}):
        out = await live(**over)
        assert (out["show"], out["reason"], out["written"]) == (False, "live_check_failed", False), over
    out = await live(currency=None)  # unreadable: a person's decision stands, an agent's row has nothing left to stand on
    assert (out["show"], out["reason"]) == ((True, "served_tier") if row == "person" else (False, "live_check_unreadable"))
    assert await _row(writes, rid) == before
    assert (await live())["show"] is True


async def test_full_checks_move_it_to_30_days_from_the_decision(writes):
    token = (await live())["decision_token"]
    out = await full_run(token)
    assert (out["show"], out["checks_stage"], out["written"]) == (True, "full", True)
    [row] = await _agent_rows(writes)
    assert row["checks_stage"] == "full" and row["expires_at"] - row["decided_at"] == timedelta(days=30)
    assert [e["check"] for e in _evidence(row)][-4:] == ["legal_identity", "contact", "shipping_policy", "returns_policy"]
    assert (await full_run(token))["reason"] == "already_full"


@pytest.mark.parametrize("token", [None, "x" * 43, "wrong"])
async def test_full_checks_without_the_admissions_token_are_refused(writes, token):
    from services.seller_admission import agent_admission as aa

    await live()
    before = await _agent_rows(writes)
    for over in ({}, {"contact": False}, {"contact": None}):
        with pytest.raises(aa.TokenRefused):
            await full_run(token, **over)
    assert await _agent_rows(writes) == before


async def test_a_held_row_has_no_token_so_full_checks_on_it_are_refused(writes, hold_mode):
    from services.seller_admission import agent_admission as aa

    await live(brand_in_stock=None)
    with pytest.raises(aa.TokenRefused):
        await full_run("x" * 43)


async def test_a_full_check_not_found_withdraws_and_it_is_never_shown_again(writes):
    token = (await live())["decision_token"]
    out = await full_run(token, contact=False)
    assert (out["show"], out["reason"], out["written"]) == (False, "full_check_not_found", True)
    [row] = await _agent_rows(writes)
    assert (row["withdrawn_by"], row["withdraw_reason"]) == ("agent:full_checks", "full_check_not_found:contact")
    again = await live()  # the live checks pass again: still not shown, nothing written
    assert (again["show"], again["reason"], again["written"]) == (False, "withdrawn", False)
    assert len(await _agent_rows(writes)) == 1


async def test_an_unreadable_full_check_holds(writes):
    token = (await live())["decision_token"]
    out = await full_run(token, legal_identity=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "full_check_unreadable", True)
    [row] = await _agent_rows(writes)
    assert (row["held_by"], row["held_reason"]) == ("agent:full_checks", "full_check_unreadable:legal_identity")
    assert (await live())["reason"] == "held"


@pytest.mark.parametrize("over,named", [
    ({"currency": "EUR"}, "currency"), ({"brand_listed": False}, "brand_listed"),
    ({"brand_in_stock": False}, "brand_in_stock"), ({"store_answered": False}, "store_answered"),
    ({"brand_listed": False, "brand_in_stock": None}, "brand_listed"),
])
async def test_a_failing_live_check_writes_a_held_row_naming_it_in_hold_mode(writes, over, named, hold_mode):
    """Amendment 1 item 2: a check that fails is held for a person."""
    out = await live(**over)
    assert (out["show"], out["reason"], out["written"]) == (False, "live_check_failed", True)
    [row] = await _agent_rows(writes)
    assert (row["held_by"], row["held_reason"]) == ("agent:live_checks", f"live_check_failed:{named}")
    again = await live()
    assert (again["show"], again["reason"], again["written"]) == (False, "held", False)


async def test_an_unreadable_live_check_writes_a_held_row_that_is_never_shown_in_hold_mode(writes, hold_mode):
    out = await live(brand_in_stock=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "live_check_unreadable", True)
    [row] = await _agent_rows(writes)
    assert (row["held_by"], row["held_reason"]) == ("agent:live_checks", "live_check_unreadable:brand_in_stock")
    again = await live()
    assert (again["show"], again["reason"], again["written"]) == (False, "held", False)


async def test_a_quarantined_seller_is_held_in_hold_mode(writes, hold_mode):
    await writes.execute("INSERT INTO catalog_source_quarantine (match_type, match_value, created_by) "
                         "VALUES ('domain', :d, 'reviewer-a')", {"d": f"www.{DOMAIN}"})
    out = await live()
    assert (out["show"], out["reason"]) == (False, "live_check_failed")
    [row] = await _agent_rows(writes)
    assert row["held_reason"] == "live_check_failed:not_quarantined"


@pytest.mark.parametrize("how", ["demo_domain", "known_test_merchant"])
async def test_a_test_merchant_is_held_in_hold_mode(writes, how, hold_mode):
    from services import test_merchant_policy

    if how == "demo_domain":
        out = await live(host=f"{test_merchant_policy.DEMO_DOMAIN_PREFIX}-x.test")
    else:
        rig = sorted(test_merchant_policy.KNOWN_TEST_MERCHANT_IDS)[0]
        await writes.execute("INSERT INTO merchant_stores (store_id, merchant_id, domain) VALUES ('s1', :m, :d)",
                             {"m": rig, "d": DOMAIN})
        out = await live()
    assert (out["show"], out["reason"]) == (False, "live_check_failed")
    [row] = await _agent_rows(writes)
    assert row["held_reason"] == "live_check_failed:not_test_merchant"


@pytest.mark.parametrize("broken", ["quarantine", "merchant_stores"])
async def test_an_unreadable_standing_is_no_decision_and_writes_nothing(writes, monkeypatch, broken):
    """A transient read fault in the quarantine or test-merchant check must never become a hold."""
    from services import source_quarantine
    from services.seller_admission import agent_admission as aa

    async def boom(*_a, **_k):
        raise RuntimeError("connection reset")

    if broken == "quarantine":
        monkeypatch.setattr(source_quarantine, "is_source_quarantined", boom)
    else:
        monkeypatch.setattr(aa, "_STORE_MERCHANTS_SQL", "SELECT merchant_id FROM no_such_table_here WHERE :host = :domain AND :www_domain = ''")
    with pytest.raises(aa.NoDecision):
        await live()
    assert await _count(writes) == 0


async def test_a_marketplace_host_is_refused_live_and_a_persons_record_of_it_stays_shown(writes, monkeypatch):
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    await _insert(writes, _person_row(selling_domain=RETAILER, tier="established", market="*"))
    for over in ({}, {"currency": None}, {"brand_listed": False}):
        out = await live(host=f"https://www.{RETAILER}/", **over)
        assert (out["show"], out["reason"], out["written"]) == (False, "marketplace_host", False)
    assert await _agent_rows(writes) == []
    row = dict(await writes.fetch_one(f"SELECT * FROM seller_may_show('{RETAILER}', 'Brand Alpha', 'US', NULL)"))
    assert row == {"show": True, "tier": "established", "reason": "served_tier"}


@pytest.mark.parametrize("over,reason", [
    ({"currency": "EUR"}, "live_check_failed"), ({"brand_listed": False}, "live_check_failed"),
    ({"brand_in_stock": False}, "live_check_failed"), ({"store_answered": False}, "live_check_failed"),
    ({"currency": None}, "live_check_unreadable"), ({"brand_in_stock": None}, "live_check_unreadable")])
async def test_a_failed_live_check_writes_no_row_by_default(writes, over, reason):
    """The owner's decision (2026-11-29): refused in the answer; the row count is unchanged and no row is held."""
    from services.seller_admission import agent_admission as aa

    assert aa.LIVE_CHECK_FAIL_ACTION == "refuse"
    await _insert(writes, _person_row(market="SG", tier="established"))
    before = await _count(writes)
    out = await live(**over)
    assert (out["show"], out["reason"], out["written"]) == (False, reason, False)
    assert await _count(writes) == before
    assert await writes.fetch_val("SELECT COUNT(*) FROM seller_admissions WHERE held_at IS NOT NULL") == 0
    assert (await live())["reason"] == "live_checks_passed"  # nothing was held: a later passing read admits


async def test_an_agent_insert_is_refused_while_a_live_exclusion_covers_it(db):
    await _insert(db, _person_row(tier="excluded", market="*", brand_key="*"))
    with pytest.raises(Exception) as caught:
        await _insert(db, _agent_row())
    assert "a live exclusion covers" in str(caught.value)
    await _insert(db, _agent_row(selling_domain="otherstore.test"))


async def test_a_hold_resolved_in_one_transaction_serves_the_persons_new_row(db):
    """The documented resolve path, in ONE transaction: withdraw the held row, then write a person row. The person row's
    decision time is the wall clock under the lock, after the withdrawal, so it is a later decision and serves."""
    held = await _insert(db, _agent_row(held_at=_now(), held_by="agent:live_checks", held_reason="live_check_unreadable"))
    async with db.transaction():
        await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'reviewer-a', "
                         "withdraw_reason = 'resolved' WHERE id = :id", {"id": held})
        await asyncio.sleep(0.05)
        person = await _insert(db, _person_row())  # decided_at left to the database
    withdrawn = await db.fetch_val("SELECT withdrawn_at FROM seller_admissions WHERE id = :id", {"id": held})
    row = await _row(db, person)
    assert row["decided_at"] > withdrawn and row["created_at"] == row["decided_at"]
    shown = dict(await db.fetch_one("SELECT * FROM seller_may_show('examplestore.test', 'Brand Alpha', 'US', NULL)"))
    assert shown == {"show": True, "tier": "verified_retailer", "reason": "served_tier"}


async def test_a_person_rows_explicit_decision_time_is_kept_and_its_creation_time_is_the_wall_clock(db):
    async with db.transaction():
        started = await db.fetch_val("SELECT now()")
        await asyncio.sleep(0.3)
        explicit = await _insert(db, _person_row(decided_at=datetime(2026, 1, 2, tzinfo=timezone.utc)))
        at_start = await db.fetch_val(
            "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, decided_at) "
            "VALUES ('otherstore.test', 'brand alpha', 'US', 'established', 'person', CURRENT_TIMESTAMP) RETURNING id")
    assert (await _row(db, explicit))["decided_at"] == datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert (await _row(db, explicit))["created_at"] - started >= timedelta(milliseconds=250)
    assert (await _row(db, at_start))["decided_at"] - started >= timedelta(milliseconds=250)


async def test_the_30_day_bound_is_720_hours_in_a_dst_session(db):
    """Across a spring-forward in a New York session, '30 days' of calendar time is 719 hours; the writer's 2592000
    seconds must still be accepted, and one second more refused."""
    decided = datetime(2027, 3, 1, 17, 0, tzinfo=timezone.utc)  # 12:00 EST; DST starts 2027-03-14
    async with db.transaction():
        await db.execute("SET LOCAL TIME ZONE 'America/New_York'")
        await db.execute("SET LOCAL session_replication_role = replica")
        rid = await _insert(db, _agent_row(checks_stage="full", decided_at=decided, created_at=decided,
                                           expires_at=decided + timedelta(seconds=2592000)))
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await _insert(db, _agent_row(market="SG", checks_stage="full", decided_at=decided, created_at=decided,
                                             expires_at=decided + timedelta(seconds=2592001)))
        assert "ck_seller_admissions_origin_agent_expiry" in str(caught.value)
        live_ok = await _insert(db, _agent_row(market="JP", decided_at=decided, created_at=decided,
                                               expires_at=decided + timedelta(hours=24)))
    assert rid and live_ok


async def test_a_withdrawn_rows_covered_merchant_ids_never_move(db):
    """For a seller with no domain the merchant ids are its key: moving them would let a refused agent insert through."""
    rid = await _insert(db, _person_row(covered_merchant_ids=["merch_a"], withdrawn_at=_now(), withdrawn_by="reviewer-a",
                                        withdraw_reason="retired"))
    for value in (["merch_b"], [], ["merch_a", "merch_b"]):
        await _update_refused(db, "UPDATE seller_admissions SET covered_merchant_ids = CAST(:v AS TEXT[]) WHERE id = :id",
                              {"v": value, "id": rid}, "withdrawal is final")


async def test_a_withdrawn_rows_key_and_tier_never_move(db):
    """Moving a withdrawn row's key would let a refused agent insert through."""
    rid = await _insert(db, _person_row(withdrawn_at=_now(), withdrawn_by="reviewer-a", withdraw_reason="retired"))
    for column, value in (("selling_domain", "otherstore.test"), ("brand_key", "brand beta"), ("market", "SG"),
                          ("tier", "established")):
        await _update_refused(db, f"UPDATE seller_admissions SET {column} = :v WHERE id = :id", {"v": value, "id": rid},
                              "withdrawal is final")
    with pytest.raises(Exception) as caught:
        await _insert(db, _agent_row())
    assert "withdrawn or is held" in str(caught.value)


async def test_a_withdrawal_that_began_before_an_agent_insert_still_outranks_it(db):
    """Session A opens its transaction at T0; session B admits the seller and commits at T1; then A withdraws a covering
    person row. withdrawn_at is the wall clock under the lock (after T1), not A's transaction start (T0), so the agent row
    reads as decided BEFORE the withdrawal and does not undo it."""
    import asyncpg

    person = await _insert(db, _person_row(brand_key="*", market="*", tier="established",
                                           decided_at=_now() - timedelta(days=10)))
    url = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    a = await asyncpg.connect(url)
    b = await asyncpg.connect(url)
    try:
        tx = a.transaction()
        await tx.start()
        await a.fetchval("SELECT now()")  # A's transaction start is T0
        await asyncio.sleep(0.2)
        now = _now()
        await b.execute(
            "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, evidence, "
            "decided_at, expires_at) VALUES ($1, $2, 'US', 'verified_retailer', 'lane_request', 'live', $3::jsonb, $4, $5)",
            DOMAIN, KEY, json.dumps([item()]), now, now + timedelta(hours=23))
        await asyncio.sleep(0.2)
        await a.execute("UPDATE seller_admissions SET withdrawn_at = now(), withdrawn_by = 'reviewer-a', "
                        "withdraw_reason = 'retired' WHERE id = $1", person)
        await tx.commit()
    finally:
        await a.close()
        await b.close()
    withdrawn = await db.fetch_val("SELECT withdrawn_at FROM seller_admissions WHERE id = :id", {"id": person})
    decided = await db.fetch_val("SELECT decided_at FROM seller_admissions WHERE origin <> 'person'")
    assert withdrawn > decided
    row = dict(await db.fetch_one("SELECT * FROM seller_may_show('examplestore.test', 'Brand Alpha', 'US', NULL)"))
    assert row == {"show": False, "tier": "established", "reason": "withdrawn"}


async def test_an_agent_rows_decision_time_is_the_wall_clock_at_the_insert_not_the_transaction_start(db):
    async with db.transaction():
        started = await db.fetch_val("SELECT now()")
        await asyncio.sleep(0.4)
        rid = await _insert(db, _agent_row())
    row = await _row(db, rid)
    assert row["decided_at"] - started >= timedelta(milliseconds=350), (started, row["decided_at"])
    assert row["created_at"] == row["decided_at"]


async def test_a_held_lock_makes_the_writer_answer_no_decision_quickly(writes):
    """The writer's lock_timeout: a seller whose lock another session holds is no decision, not a wait."""
    import asyncpg
    import time

    from services.seller_admission import agent_admission as aa

    url = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    a = await asyncpg.connect(url)
    try:
        tx = a.transaction()
        await tx.start()
        await a.execute("SELECT pg_advisory_xact_lock(hashtextextended('seller_admission:' || $1, 0))", DOMAIN)
        started = time.monotonic()
        with pytest.raises(aa.NoDecision) as caught:
            await live()
        assert caught.value.reason == "lock_timeout"
        assert time.monotonic() - started < 3
        await tx.rollback()
    finally:
        await a.close()
    assert await _count(writes) == 0
    assert (await live())["written"] is True  # once the lock is free


async def test_an_excluded_seller_is_not_shown_and_nothing_is_written(writes):
    await _insert(writes, _person_row(tier="excluded", market="*"))
    out = await live()
    assert (out["show"], out["tier"], out["reason"], out["written"]) == (False, "excluded", "excluded", False)
    assert await _agent_rows(writes) == []


async def test_a_persons_row_is_never_written_and_its_tier_never_changed(writes, hold_mode):
    person = await _insert(writes, _person_row(tier="unverified"))
    before = await _row(writes, person)
    for over in ({}, {"currency": None}, {"brand_listed": False}):
        out = await live(**over)
        assert (out["show"], out["reason"], out["written"]) == (False, "person_record_stands", False)
    assert await _row(writes, person) == before
    for over in ({}, {"contact": False}, {"contact": None}):
        assert (await full_run("x" * 43, **over))["reason"] == "person_record_stands"
    assert await _row(writes, person) == before
    assert (await full_run("x" * 43, market="JP"))["reason"] == "no_agent_record"


async def test_the_writers_updates_never_reach_a_person_row(writes):
    from services.seller_admission import agent_admission as aa

    person = await _insert(writes, _person_row(tier="unverified", expires_at=_now() - timedelta(days=1)))
    store = aa.PostgresStore()
    async with store.agent_transaction():
        assert await store.hold(person, [item()], by="agent:live_checks", reason="x") is False
        assert await store.set_full(person, [item()]) is False
        assert await store.withdraw(person, [item()], by="agent:full_checks", reason="x") is False
        assert await store.expire(person) is False
    row = await _row(writes, person)
    assert (row["tier"], row["held_at"], row["withdrawn_at"]) == ("unverified", None, None)


async def test_the_writers_transaction_carries_the_agent_mark(writes):
    """Defence in depth: in store.agent_transaction() the database refuses a person's row."""
    from services.seller_admission import agent_admission as aa

    person = await _insert(writes, _person_row(tier="unverified"))
    store = aa.PostgresStore()
    with pytest.raises(Exception) as caught:
        async with store.agent_transaction():
            await writes.execute("UPDATE seller_admissions SET reviewer = 'x' WHERE id = :id", {"id": person})
    assert "never updates a person" in str(caught.value)
    with pytest.raises(Exception) as caught:
        async with store.agent_transaction():
            await _insert(writes, _person_row(market="SG"))
    assert "never writes a person" in str(caught.value)
    assert (await _row(writes, person))["tier"] == "unverified"


async def test_a_served_person_tier_is_shown_and_nothing_is_written(writes):
    await _insert(writes, _person_row(tier="established", brand_key="*", market="*"))
    out = await live()
    assert (out["show"], out["tier"], out["reason"], out["written"]) == (True, "established", "served_tier", False)
    assert await _agent_rows(writes) == []


async def test_an_expired_rows_failed_full_checks_still_withdraw_it_so_it_is_not_readmitted(writes):
    import hashlib

    token = "u" * 43
    await _plant_expired_agent(writes, decision_token_sha256=hashlib.sha256(token.encode()).hexdigest())
    out = await full_run(token, contact=False)
    assert (out["reason"], out["written"]) == ("full_check_not_found", True)
    again = await live()
    assert (again["show"], again["reason"], again["written"]) == (False, "withdrawn", False)
    assert len(await _agent_rows(writes)) == 1


async def test_an_expired_agent_row_lapses_and_a_fresh_one_is_admitted(writes):
    import hashlib

    token = "t" * 43
    old = await _plant_expired_agent(writes, checks_stage="full",
                                     decision_token_sha256=hashlib.sha256(token.encode()).hexdigest())
    assert (await full_run(token))["reason"] == "record_expired"
    out = await live()
    assert (out["show"], out["checks_stage"], out["written"]) == (True, "live", True)
    rows = await _agent_rows(writes)
    assert [r["id"] for r in rows][0] == old and len(rows) == 2
    assert (rows[0]["withdrawn_by"], rows[0]["withdraw_reason"]) == ("agent:expired", "expired")
    assert rows[1]["withdrawn_at"] is None and rows[1]["expires_at"] > _now()


async def test_report_writes_nothing(writes):
    for over in ({}, {"currency": None}, {"brand_listed": False}):
        out = await live(mode="report", **over)
        assert (out["show"], out["mode"], out["written"]) == (False, "report", False)
        assert "decision_token" not in out
    assert (await live(mode="report"))["would"]["reason"] == "live_checks_passed"
    assert await _count(writes) == 0
    token = (await live())["decision_token"]
    for over in ({}, {"contact": False}, {"contact": None}):
        assert (await full_run(token, mode="report", **over))["written"] is False
    [row] = await _agent_rows(writes)
    assert row["checks_stage"] == "live" and row["withdrawn_at"] is None and row["held_at"] is None


async def test_widening_writes_wait_for_p1s_mode_and_narrowing_ones_do_not(db):
    assert await db.fetch_val("SELECT admission_mode FROM seller_admission_settings") == "off"
    out = await live()
    assert (out["show"], out["reason"], out["written"]) == (False, "agent_writes_not_permitted", False)
    token = "w" * 43
    import hashlib
    rid = await _insert(db, _agent_row(market="AU", decision_token_sha256=hashlib.sha256(token.encode()).hexdigest()))
    held = await full_run(token, market="AU", contact=None)  # a hold is narrowing: made whatever the mode
    assert (held["reason"], held["written"]) == ("full_check_unreadable", True)
    assert (await _row(db, rid))["held_by"] == "agent:full_checks"
    await _insert(db, _person_row(tier="established", market="SG"))
    assert (await live(market="SG", currency="SGD"))["reason"] == "served_tier"  # a person's record still serves


@pytest.mark.parametrize("narrowing", ["withdraw", "hold"])
async def test_flipping_p1s_mode_off_hides_an_agent_row_and_still_lets_its_full_checks_narrow(writes, narrowing):
    token = (await live())["decision_token"]
    await writes.execute("UPDATE seller_admission_settings SET admission_mode = 'off'")
    out = await live()
    assert (out["show"], out["reason"], out["written"]) == (False, "agent_writes_not_permitted", False)
    assert (await full_run(token))["reason"] == "agent_writes_not_permitted"  # the move to full is widening
    [row] = await _agent_rows(writes)
    assert row["checks_stage"] == "live"
    result = await full_run(token, contact=False if narrowing == "withdraw" else None)
    assert result["written"] is True
    [row] = await _agent_rows(writes)
    if narrowing == "withdraw":
        assert row["withdrawn_by"] == "agent:full_checks"
    else:
        assert row["held_by"] == "agent:full_checks"


async def test_the_key_check_against_the_database_copies(writes):
    await writes.execute(
        "CREATE OR REPLACE FUNCTION seller_brand_key(p_raw text) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS "
        "$fn$ SELECT nullif(lower(btrim(p_raw)), '') $fn$")
    try:
        out = await live(brand="Brand Alpha Inc")
        assert (out["reason"], out["written"]) == ("key_mismatch_database", False)
        assert await _count(writes) == 0
    finally:
        await _apply(_M303)  # the real function again (303 is re-runnable)


async def test_the_log_names_no_domain_brand_or_market(writes, caplog, monkeypatch):
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    caplog.set_level(logging.DEBUG)
    token = (await live())["decision_token"]
    await live(brand_in_stock=None, market="SG", currency="SGD")
    await live(host=f"www.{RETAILER}")
    await full_run(token, contact=False)
    # Our own lines (the database driver's own debug lines echo bound values; they are not this module's).
    ours = ("services.seller_admission", "routes.internal_seller_admission")
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith(ours))
    for value in (DOMAIN, "examplestore", RETAILER, BRAND, KEY, "SGD", "https://", token):
        assert value.lower() not in text.lower(), value
    assert text.count("seller_agent_admission:") == 4


async def test_every_statement_of_the_writer_prepares(db):
    import asyncpg

    from services.seller_admission import agent_admission as aa

    statements = {n: v for n, v in vars(aa).items() if n.endswith("_SQL") and isinstance(v, str)}
    assert set(statements) == {"_MAY_SHOW_SQL", "_ADMISSION_MODE_SQL", "_MARK_AGENT_SQL", "_MARK_STAGE_SQL", "_LOCK_TIMEOUT_SQL",
                               "_LIVE_ROW_FOR_UPDATE_SQL", "_INSERT_ADMIT_SQL", "_INSERT_HELD_SQL", "_EXPIRE_SQL",
                               "_HOLD_SQL", "_FULL_SQL", "_WITHDRAW_SQL", "_STORE_MERCHANTS_SQL", "_PIN_PATH_SQL",
                               "_ATTEST_SQL"}
    bind = re.compile(r"(?<![:\w]):([a-zA-Z_][a-zA-Z0-9_]*)")
    conn = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    failures = []
    try:
        for name, sql in sorted(statements.items()):
            order: list = []

            def positional(match):
                if match.group(1) not in order:
                    order.append(match.group(1))
                return f"${order.index(match.group(1)) + 1}"

            try:
                await conn.prepare(bind.sub(positional, sql))
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
    finally:
        await conn.close()
    assert not failures, "\n".join(failures)


# ── the route, on a bare app ─────────────────────────────────────────────────────────────────────────────

GATEWAY_KEY = "ak_live_" + "3e" * 32
GATEWAY_AGENT = "agent_gateway_seller_admission_pg_test"


@pytest.fixture
async def client(writes, monkeypatch):
    import httpx
    from fastapi import FastAPI

    import routes.agent_auth as agent_auth
    from routes import internal_seller_admission as route

    async def get_agent_by_key(api_key, metrics_out=None):
        return {"agent_id": GATEWAY_AGENT, "agent_name": "Gateway", "is_active": True} if api_key == GATEWAY_KEY \
            else None

    async def ok(*_a, **_k):
        return True, 1, 1000

    async def stats(*_a, **_k):
        return None

    monkeypatch.setattr(agent_auth, "get_agent_by_key", get_agent_by_key)
    monkeypatch.setattr(agent_auth, "check_rate_limit", ok)
    monkeypatch.setattr(agent_auth, "check_daily_quota", ok)
    monkeypatch.setattr(agent_auth, "update_agent_stats", stats)
    monkeypatch.setenv("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", GATEWAY_AGENT)
    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.mark.parametrize("facts_over", [{"brand_listed": False}, {"currency": "EUR"}, {"brand_in_stock": None}])
async def test_a_failed_live_check_writes_nothing_through_the_route(client, writes, monkeypatch, facts_over):
    monkeypatch.setenv("SELLER_ADMISSION_AGENT", "on")
    body = {"request_id": "req_pg_2", "market": "US", "seller_host": HOST, "brand": BRAND,
            "door_facts": {"store_answered": True, "currency": "USD", "brand_listed": True, "brand_in_stock": True,
                           "read_at": "2026-11-29T08:30:15Z", **facts_over}}
    before = await _count(writes)
    res = await client.post("/internal/sellers/v1/live-admission", json=body, headers={"X-API-Key": GATEWAY_KEY})
    assert res.status_code == 200
    assert (res.json()["show"], res.json()["written"]) == (False, False)
    assert await _count(writes) == before
    assert await writes.fetch_val("SELECT COUNT(*) FROM seller_admissions WHERE held_at IS NOT NULL") == 0


async def test_the_route_decides_and_writes_in_on_and_hides_in_off(client, writes, monkeypatch):
    body = {"request_id": "req_pg_1", "market": "US", "seller_host": HOST, "brand": BRAND,
            "door_facts": {"store_answered": True, "currency": "USD", "brand_listed": True, "brand_in_stock": True,
                           "read_at": "2026-11-29T08:30:15Z"}}
    headers = {"X-API-Key": GATEWAY_KEY}
    monkeypatch.delenv("SELLER_ADMISSION_AGENT", raising=False)
    assert (await client.post("/internal/sellers/v1/live-admission", json=body, headers=headers)).status_code == 404
    monkeypatch.setenv("SELLER_ADMISSION_AGENT", "report")
    res = await client.post("/internal/sellers/v1/live-admission", json=body, headers=headers)
    assert res.status_code == 200 and res.json()["show"] is False and await _count(writes) == 0
    monkeypatch.setenv("SELLER_ADMISSION_AGENT", "on")
    res = await client.post("/internal/sellers/v1/live-admission", json=body, headers=headers)
    assert (res.status_code, res.json()["show"], res.json()["checks_stage"]) == (200, True, "live")
    token = res.json()["decision_token"]
    checks = {n: {"found": True, "source": "ucp_door.checkout_links", "read_at": "2026-11-29T08:31:00Z"}
              for n in ("legal_identity", "contact", "shipping_policy", "returns_policy")}
    checks["contact"]["found"] = False
    full_body = {**{k: body[k] for k in ("request_id", "market", "seller_host", "brand")}, "full_checks": checks}
    res = await client.post("/internal/sellers/v1/full-checks", json={**full_body, "decision_token": "y" * 43},
                            headers=headers)
    assert (res.status_code, res.json()) == (409, {"error": "decision_token_mismatch"})
    res = await client.post("/internal/sellers/v1/full-checks", json={**full_body, "decision_token": token},
                            headers=headers)
    assert (res.status_code, res.json()["reason"]) == (200, "full_check_not_found")
    res = await client.post("/internal/sellers/v1/live-admission", json=body, headers=headers)
    assert (res.json()["show"], res.json()["reason"]) == (False, "withdrawn")
