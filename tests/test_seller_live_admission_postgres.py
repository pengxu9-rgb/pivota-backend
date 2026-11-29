"""Migration 304 (an agent's admission row, and seller_may_show) and its writer on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob. What only Postgres
can show:

  * MIGRATION 304 alters 303's table and drops nothing: it applies twice, fills `origin` with 'person' on the rows 303
    already holds and then drops the default (an insert that names no origin is refused), and its down file reverts it.
  * EVERY CHECK, one bad field at a time, on an otherwise valid agent row; the evidence shape held to the same cases as
    the Python check (tests/seller_live_admission_cases.py), byte cap included.
  * EVERY TRIGGER: origin never changes; a hold is never cleared; an agent row is refused while a withdrawn or held row
    of its key stands (a person may still insert); an agent's transaction never inserts or updates a person's row.
  * seller_may_show over every case of tests/fixtures/seller_may_show_cases_v1.json, and that it calls 303's
    seller_exclusion_for_row rather than restating it.
  * THE WRITER (services/seller_admission/agent_admission.py, the real PostgresStore): admit, served, fail, held,
    marketplace, excluded, withdrawn after the full checks and never shown again, a person's row never written, the
    expiries, report and P1's admission_mode; and the route on a bare app with the real switch and caller check.

This suite drops and rebuilds migrations 303 and 304's objects, so it runs only against a throwaway database:

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_seller_live_admission_test \\
        .venv/bin/python -m pytest tests/test_seller_live_admission_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one process).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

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
_CASES = json.loads((_REPO / "tests/fixtures/seller_may_show_cases_v1.json").read_text(encoding="utf-8"))
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_")

DOMAIN = "examplestore.test"
HOST = "www.shop.examplestore.test"
BRAND = "Brand Alpha"
KEY = "brand alpha"
RETAILER = "bigretailer-example.test"
READ_AT = datetime(2026, 11, 29, 8, 30, 15, tzinfo=timezone.utc)


def _assert_throwaway_database() -> None:
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(marker in dbname for marker in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop migration 303/304's tables in database {dbname!r}: throwaway databases only")


async def _apply(path: Path) -> None:
    from db.database import database
    from db.sql_migrations import split_statements

    for statement in split_statements(path.read_text("utf-8")):
        await database.execute(statement)


@pytest.fixture
async def db():
    """Migrations 303 then 304, freshly applied (both down files first: the never-deleted trigger refuses the DELETE a
    fixture would otherwise use). Left applied afterwards."""
    from db.database import database

    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await _apply(_M304_DOWN)
    await _apply(_M303_DOWN)
    await _apply(_M303)
    await _apply(_M304)
    yield database
    if not was_connected and database.is_connected:
        await database.disconnect()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _agent_row(**over: Any) -> Dict[str, Any]:
    now = _now()
    base = {
        "selling_domain": DOMAIN, "brand_key": KEY, "market": "US", "tier": "verified_retailer",
        "origin": "lane_request", "checks_stage": "live", "evidence": json.dumps([item()]),
        "decided_at": now, "expires_at": now + timedelta(hours=24),
    }
    base.update(over)
    return base


def _person_row(**over: Any) -> Dict[str, Any]:
    base = {"selling_domain": DOMAIN, "brand_key": KEY, "market": "US", "tier": "verified_retailer",
            "origin": "person", "evidence": "[]"}
    base.update(over)
    return base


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


_OMIT = object()


async def _refused_by(db, name: str, columns: Dict[str, Any]) -> None:
    with pytest.raises(Exception) as caught:
        await _insert(db, columns)
    assert name in str(caught.value), str(caught.value)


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
        "AND column_name IN ('origin', 'checks_stage', 'held_at', 'held_by', 'held_reason') ORDER BY ordinal_position")
    assert [tuple(dict(r).values()) for r in rows] == [
        ("origin", "text", "NO", None),
        ("checks_stage", "text", "YES", None),
        ("held_at", "timestamp with time zone", "YES", None),
        ("held_by", "text", "YES", None),
        ("held_reason", "text", "YES", None),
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


async def test_the_down_file_reverts_304_and_keeps_303s_rows(db):
    rid = await _insert(db, _person_row())
    await _apply(_M304_DOWN)
    cols = await db.fetch_all(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'seller_admissions' AND column_name IN ('origin','checks_stage','held_at','held_by','held_reason')")
    assert cols == []
    functions = await db.fetch_all(
        "SELECT proname FROM pg_proc WHERE proname IN ('seller_may_show', 'seller_admission_agent_evidence_ok', "
        "'seller_admissions_guard_update', 'seller_admissions_guard_insert')")
    assert functions == []
    assert await db.fetch_val("SELECT id FROM seller_admissions") == rid
    assert await db.fetch_val("SELECT seller_exclusion_for_row('examplestore.test', 'Brand Alpha', 'US', NULL)") is None
    await _apply(_M304)


async def test_seller_may_show_is_stable_and_the_evidence_check_immutable(db):
    rows = await db.fetch_all(
        "SELECT proname, CAST(provolatile AS TEXT) AS v FROM pg_proc WHERE proname IN "
        "('seller_may_show', 'seller_admission_agent_evidence_ok')")
    assert {r["proname"]: r["v"] for r in rows} == {"seller_may_show": "s", "seller_admission_agent_evidence_ok": "i"}


async def test_seller_may_show_calls_p1s_exclusion_lookup_and_restates_none_of_it(db):
    body = await db.fetch_val("SELECT prosrc FROM pg_proc WHERE proname = 'seller_may_show'")
    assert "seller_exclusion_for_row(p_selling_domain, p_brand_key, p_market, p_merchant_id)" in body
    assert "'excluded'" in body
    # The only other mention of the excluded tier is the "a lifted exclusion is not a withdrawn admission" rule.
    assert body.count("tier <> 'excluded'") == 2 and "tier = 'excluded'" not in body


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


async def test_an_agent_row_has_a_decision_time(db):
    await _refused_by(db, "ck_seller_admissions_origin_agent_decided", _agent_row(decided_at=None))


async def test_the_expiry_is_bounded_by_the_max_ttl(db):
    from services.seller_admission import agent_admission as aa

    decided = _now()
    await _refused_by(db, "ck_seller_admissions_origin_agent_expiry", _agent_row(expires_at=None))
    await _refused_by(db, "ck_seller_admissions_origin_agent_expiry",
                      _agent_row(decided_at=decided, expires_at=decided + aa.AGENT_ADMISSION_MAX_TTL
                                 + timedelta(seconds=1)))
    await _refused_by(db, "ck_seller_admissions_origin_agent_expiry",
                      _agent_row(decided_at=decided, expires_at=decided))
    await _insert(db, _agent_row(decided_at=decided, expires_at=decided + aa.AGENT_ADMISSION_MAX_TTL))
    await _insert(db, _person_row(market="SG", expires_at=decided + timedelta(days=400)))  # a person's is not bounded


@pytest.mark.parametrize("over", [{"checks_stage": None}, {"checks_stage": "partial"}])
async def test_an_agent_row_has_a_checks_stage(db, over):
    await _refused_by(db, "ck_seller_admissions_origin_checks_stage", _agent_row(**over))


@pytest.mark.parametrize("stage", ["live", "full"])
async def test_a_person_row_has_no_checks_stage(db, stage):
    await _refused_by(db, "ck_seller_admissions_origin_checks_stage", _person_row(checks_stage=stage))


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
        with pytest.raises(Exception) as caught:
            await db.execute("UPDATE seller_admissions SET origin = :o WHERE id = :id", {"o": to, "id": rid})
        assert "seller_admissions_origin_immutable" in str(caught.value) or "never changes" in str(caught.value)
    assert (await _row(db, agent))["origin"] == "lane_request" and (await _row(db, person))["origin"] == "person"


async def test_a_hold_is_never_released_or_rewritten(db):
    rid = await _insert(db, _agent_row(held_at=_now(), held_by="agent:live_checks", held_reason="marketplace_host"))
    for sql in ("UPDATE seller_admissions SET held_at = NULL, held_by = NULL, held_reason = NULL WHERE id = :id",
                "UPDATE seller_admissions SET held_reason = 'other' WHERE id = :id",
                "UPDATE seller_admissions SET held_at = CURRENT_TIMESTAMP - INTERVAL '1 day' WHERE id = :id"):
        with pytest.raises(Exception) as caught:
            await db.execute(sql, {"id": rid})
        assert "never released" in str(caught.value), sql
    # A person resolves it by withdrawing the row and writing a new person row.
    await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'reviewer-a', "
                     "withdraw_reason = 'resolved' WHERE id = :id", {"id": rid})
    await _insert(db, _person_row())
    assert (await _row(db, rid))["held_reason"] == "marketplace_host"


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
    await _insert(db, _agent_row(market="SG"))  # another key is free
    if state == "withdrawn":
        await _insert(db, _person_row())  # a person can still insert


async def test_a_withdrawn_person_row_also_stops_an_agent(db):
    await _insert(db, _person_row(withdrawn_at=_now(), withdrawn_by="reviewer-a", withdraw_reason="retired"))
    with pytest.raises(Exception) as caught:
        await _insert(db, _agent_row())
    assert "withdrawn or is held" in str(caught.value)


async def test_an_agents_transaction_never_writes_a_persons_row(db):
    person = await _insert(db, _person_row(tier="unverified"))
    async with db.transaction():
        await db.fetch_val("SELECT set_config('pivota.seller_admission_actor', 'agent', true)")
        with pytest.raises(Exception) as caught:
            async with db.transaction():  # a savepoint, so the outer transaction survives the refusal
                await db.execute("UPDATE seller_admissions SET tier = 'verified_retailer' WHERE id = :id",
                                 {"id": person})
        assert "never updates a person" in str(caught.value)
        with pytest.raises(Exception) as caught:
            async with db.transaction():
                await _insert(db, _person_row(market="SG"))
        assert "never writes a person" in str(caught.value)
        await _insert(db, _agent_row(market="SG"))  # its own row is fine
    # The mark is transaction-local: a person's own update afterwards is not refused.
    await db.execute("UPDATE seller_admissions SET tier = 'established' WHERE id = :id", {"id": person})
    assert (await _row(db, person))["tier"] == "established"


# ── seller_may_show, over the shared case file ───────────────────────────────────────────────────────────


async def _plant(db, spec: Dict[str, Any]) -> int:
    spec = dict(spec)
    held, withdrawn, expired = spec.pop("held", False), spec.pop("withdrawn", False), spec.pop("expired", False)
    now = _now()
    if spec.get("origin") != "person":
        decided = now - timedelta(days=2) if expired else now
        spec.setdefault("decided_at", decided)
        spec.setdefault("expires_at", decided + timedelta(hours=24))
        spec.setdefault("evidence", json.dumps([item()]))
    else:
        spec.setdefault("evidence", "[]")
        if expired:
            spec["expires_at"] = now - timedelta(days=1)
    rid = await _insert(db, spec)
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


async def aa_full_run_market(market: str):
    from services.seller_admission import agent_admission as aa

    return await aa.run_full_checks(mode="on", seller_host=HOST, brand=BRAND, market=market, checks=full())


async def full_run(mode="on", host=HOST, **over):
    from services.seller_admission import agent_admission as aa

    return await aa.run_full_checks(mode=mode, seller_host=host, brand=BRAND, market="US", checks=full(**over))


@pytest.fixture
async def writes(db):
    """P1's admission_mode set to 'report', the mode under which `on` writes."""
    await db.execute("UPDATE seller_admission_settings SET admission_mode = 'report'")
    yield db


async def _agent_rows(db):
    return [dict(r) for r in await db.fetch_all(
        "SELECT * FROM seller_admissions WHERE origin <> 'person' ORDER BY id")]


async def test_on_admits_with_a_24_hour_expiry_then_serves_it(writes):
    out = await live()
    assert out == {"show": True, "tier": "verified_retailer", "reason": "live_checks_passed", "checks_stage": "live",
                   "mode": "on", "written": True}
    [row] = await _agent_rows(writes)
    assert (row["selling_domain"], row["brand_key"], row["market"], row["tier"], row["origin"], row["checks_stage"]) == (
        DOMAIN, KEY, "US", "verified_retailer", "lane_request", "live")
    assert row["expires_at"] - row["decided_at"] == timedelta(hours=24)
    assert row["reviewer"] is None and row["owner_go_ref"] is None and row["held_at"] is None
    evidence = row["evidence"] if isinstance(row["evidence"], list) else json.loads(row["evidence"])
    assert [e["check"] for e in evidence] == ["store_answered", "currency", "brand_listed", "brand_in_stock",
                                              "not_excluded"]
    again = await live(currency="EUR")  # served now: this request's checks no longer decide
    assert (again["show"], again["reason"], again["written"]) == (True, "served_tier", False)
    assert len(await _agent_rows(writes)) == 1


async def test_full_checks_move_it_to_30_days(writes):
    await live()
    out = await full_run()
    assert (out["show"], out["checks_stage"], out["written"]) == (True, "full", True)
    [row] = await _agent_rows(writes)
    assert row["checks_stage"] == "full" and row["expires_at"] - row["decided_at"] == timedelta(days=30)
    evidence = row["evidence"] if isinstance(row["evidence"], list) else json.loads(row["evidence"])
    assert [e["check"] for e in evidence][-4:] == ["legal_identity", "contact", "shipping_policy", "returns_policy"]
    assert (await full_run())["reason"] == "already_full"


async def test_a_full_check_not_found_withdraws_and_it_is_never_shown_again(writes):
    await live()
    out = await full_run(contact=False)
    assert (out["show"], out["reason"], out["written"]) == (False, "full_check_not_found", True)
    [row] = await _agent_rows(writes)
    assert (row["withdrawn_by"], row["withdraw_reason"]) == ("agent:full_checks", "full_check_not_found:contact")
    assert row["withdrawn_at"] is not None
    again = await live()  # the live checks pass again: still not shown, nothing written
    assert (again["show"], again["reason"], again["written"]) == (False, "withdrawn", False)
    assert len(await _agent_rows(writes)) == 1


async def test_an_unreadable_full_check_holds(writes):
    await live()
    out = await full_run(legal_identity=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "full_check_unreadable", True)
    [row] = await _agent_rows(writes)
    assert (row["held_by"], row["held_reason"]) == ("agent:full_checks", "full_check_unreadable:legal_identity")
    assert (await live())["reason"] == "held"


async def test_a_failing_live_check_writes_nothing(writes):
    for over in ({"currency": "EUR"}, {"brand_listed": False}, {"brand_in_stock": False}, {"store_answered": False}):
        out = await live(**over)
        assert (out["show"], out["reason"], out["written"]) == (False, "live_check_failed", False)
    assert await _count(writes) == 0


async def test_an_unreadable_live_check_writes_a_held_row_that_is_never_shown(writes):
    out = await live(brand_in_stock=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "live_check_unreadable", True)
    [row] = await _agent_rows(writes)
    assert (row["held_by"], row["held_reason"]) == ("agent:live_checks", "live_check_unreadable:brand_in_stock")
    again = await live()
    assert (again["show"], again["reason"], again["written"]) == (False, "held", False)


async def test_a_marketplace_host_is_held_even_when_a_served_tier_covers_it(writes, monkeypatch):
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    await _insert(writes, _person_row(selling_domain=RETAILER, tier="established", market="*"))
    out = await live(host=f"https://www.{RETAILER}/")
    assert (out["show"], out["reason"], out["written"]) == (False, "marketplace_host", True)
    [row] = await _agent_rows(writes)
    assert (row["selling_domain"], row["held_reason"]) == (RETAILER, "marketplace_host")


async def test_an_excluded_seller_is_not_shown_and_nothing_is_written(writes):
    await _insert(writes, _person_row(tier="excluded", market="*"))
    out = await live()
    assert (out["show"], out["tier"], out["reason"], out["written"]) == (False, "excluded", "excluded", False)
    assert await _agent_rows(writes) == []


async def test_a_persons_row_is_never_written_and_its_tier_never_changed(writes):
    person = await _insert(writes, _person_row(tier="unverified"))
    before = await _row(writes, person)
    for over in ({}, {"currency": None}):
        out = await live(**over)
        assert (out["show"], out["reason"], out["written"]) == (False, "person_record_stands", False)
    assert await _row(writes, person) == before
    for over in ({}, {"contact": False}, {"contact": None}):
        assert (await full_run(**over))["reason"] == "person_record_stands"
    assert await _row(writes, person) == before
    await _insert(writes, _person_row(market="SG", tier="established"))
    assert (await full_run())["reason"] == "person_record_stands"
    # No live row of the key at all.
    assert (await aa_full_run_market("JP"))["reason"] == "no_agent_record"


async def test_the_writers_updates_never_reach_a_person_row(writes):
    from services.seller_admission import agent_admission as aa

    person = await _insert(writes, _person_row(tier="unverified"))
    store = aa.PostgresStore()
    async with store.agent_transaction():
        assert await store.hold(person, [item()], by="agent:live_checks", reason="x") is False
        assert await store.set_full(person, [item()]) is False
        assert await store.withdraw(person, [item()], by="agent:full_checks", reason="x") is False
        assert await store.refresh_live(person, [item()]) is False
    row = await _row(writes, person)
    assert (row["tier"], row["held_at"], row["withdrawn_at"]) == ("unverified", None, None)


async def test_the_writers_transaction_carries_the_agent_mark(writes):
    """Every write the writer makes runs in store.agent_transaction(), in which the database itself refuses a person's
    row: the mark is set there, not only promised by the statements' own WHERE."""
    from services.seller_admission import agent_admission as aa

    person = await _insert(writes, _person_row(tier="unverified"))
    store = aa.PostgresStore()
    with pytest.raises(Exception) as caught:
        async with store.agent_transaction():
            await writes.execute("UPDATE seller_admissions SET tier = 'verified_retailer' WHERE id = :id", {"id": person})
    assert "never updates a person" in str(caught.value)
    with pytest.raises(Exception) as caught:
        async with store.agent_transaction():
            await _insert(writes, _person_row(market="SG"))
    assert "never writes a person" in str(caught.value)
    assert (await _row(writes, person))["tier"] == "unverified"


async def test_a_served_person_tier_is_shown_and_nothing_is_written(writes):
    await _insert(writes, _person_row(tier="established", brand_key="*", market="*"))
    out = await live(currency="EUR")
    assert (out["show"], out["tier"], out["reason"], out["written"]) == (True, "established", "served_tier", False)
    assert await _agent_rows(writes) == []


async def test_an_expired_agent_row_is_refreshed_in_place(writes):
    decided = _now() - timedelta(days=2)
    rid = await _insert(writes, _agent_row(decided_at=decided, expires_at=decided + timedelta(hours=24),
                                           checks_stage="full"))
    assert (await full_run())["reason"] == "record_expired"
    out = await live()
    assert (out["show"], out["checks_stage"], out["written"]) == (True, "live", True)
    [row] = await _agent_rows(writes)
    assert row["id"] == rid and row["checks_stage"] == "live" and row["expires_at"] > _now()


async def test_report_writes_nothing(writes):
    for over in ({}, {"currency": None}, {"brand_listed": False}):
        out = await live(mode="report", **over)
        assert (out["show"], out["mode"], out["written"]) == (False, "report", False)
    assert (await live(mode="report"))["would"]["reason"] == "live_checks_passed"
    assert await _count(writes) == 0
    await live()
    for over in ({}, {"contact": False}, {"contact": None}):
        assert (await full_run(mode="report", **over))["written"] is False
    [row] = await _agent_rows(writes)
    assert row["checks_stage"] == "live" and row["withdrawn_at"] is None and row["held_at"] is None


async def test_on_writes_nothing_while_p1s_admission_mode_is_off(db):
    assert await db.fetch_val("SELECT admission_mode FROM seller_admission_settings") == "off"
    out = await live()
    assert (out["show"], out["reason"], out["written"]) == (False, "agent_writes_not_permitted", False)
    assert (await live(currency=None))["written"] is False
    assert await _count(db) == 0
    await _insert(db, _person_row(tier="established"))
    assert (await live())["reason"] == "served_tier"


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
    await live()
    await live(brand_in_stock=None, market="SG", currency="SGD")
    await live(host=f"www.{RETAILER}")
    await full_run(contact=False)
    # Our own lines (the database driver's own debug lines echo bound values; they are not this module's).
    ours = ("services.seller_admission", "routes.internal_seller_admission")
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith(ours))
    for value in (DOMAIN, "examplestore", RETAILER, BRAND, KEY, "SGD", "https://"):
        assert value.lower() not in text.lower(), value
    assert text.count("seller_agent_admission:") == 4


async def test_every_statement_of_the_writer_prepares(db):
    import asyncpg

    from services.seller_admission import agent_admission as aa

    statements = {n: v for n, v in vars(aa).items() if n.endswith("_SQL") and isinstance(v, str)}
    assert set(statements) == {"_MAY_SHOW_SQL", "_ADMISSION_MODE_SQL", "_MARK_AGENT_SQL", "_LIVE_ROW_FOR_UPDATE_SQL",
                               "_INSERT_ADMIT_SQL", "_INSERT_HELD_SQL", "_REFRESH_SQL", "_HOLD_SQL", "_FULL_SQL",
                               "_WITHDRAW_SQL"}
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
    checks = {n: {"found": True, "source": "ucp_door.checkout_links", "read_at": "2026-11-29T08:31:00Z"}
              for n in ("legal_identity", "contact", "shipping_policy", "returns_policy")}
    checks["contact"]["found"] = False
    res = await client.post("/internal/sellers/v1/full-checks",
                            json={**{k: body[k] for k in ("request_id", "market", "seller_host", "brand")},
                                  "full_checks": checks}, headers=headers)
    assert (res.status_code, res.json()["reason"]) == (200, "full_check_not_found")
    res = await client.post("/internal/sellers/v1/live-admission", json=body, headers=headers)
    assert (res.json()["show"], res.json()["reason"]) == (False, "withdrawn")
