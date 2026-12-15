"""The product-selection ledger (migration 325) on SQLite and PostgreSQL: one row per client reference, CAS writes
with one winner, phases only along their map, the approval written once, the open key fixed, no contact data, purge."""

import asyncio
import contextvars
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from databases import Database

from db import agent_product_selections as ledger
from db.database import IS_POSTGRES
from db.sql_migrations import split_parts

_MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_UP = _MIGRATIONS / "325_agent_product_selections.sql.disabled"
_DOWN = _MIGRATIONS / "down" / "325_agent_product_selections_down.sql"
_T = "agent_product_selections"

_SCOPE = dict(agent_id="agent_chance_us", agent_user_ref_hash="b" * 64, client_reference="chat-42/msg-7")
_NEW = dict(**_SCOPE, gateway_user_ref="usr_fixtureFixture01", merchant_domain="shop.example",
            product_url="https://shop.example/products/glow-serum", suggested_variant_id=None,
            now=1_000, expires_at=1_000 + 24 * 3600, data={"picks": {"Size": "30 ml"}})
_APPROVAL = {"variant_id": "101", "unit_minor": 2800, "display_hash": "d" * 64}


async def _apply(db, schema, path):
    (_, mode, statements), = split_parts(path.read_text(encoding="utf-8"))
    assert mode == "transaction"
    async with db.transaction():
        for sql in statements:
            await db.execute(sql.replace(f"public.{_T}", f"{schema}.{_T}"))


@pytest.fixture
async def isolated_db(tmp_path, monkeypatch):
    schema = "selection_test_" + secrets.token_hex(8)
    if IS_POSTGRES:
        url = os.environ["DATABASE_URL"]
        if not any(marker in urlsplit(url).path for marker in ("_test", "dialect_check")):
            pytest.skip("requires a disposable Postgres test database")
        db = Database(url, server_settings={"search_path": schema})
    else:
        db = Database(f"sqlite+aiosqlite:///{tmp_path / 'selections.sqlite'}")
    monkeypatch.setattr(ledger, "database", db)
    async with db:
        if IS_POSTGRES:
            await db.execute(f"CREATE SCHEMA {schema}")
        try:
            if IS_POSTGRES:
                await _apply(db, schema, _UP)
            await ledger.ensure_schema()
            yield db, schema
        finally:
            if IS_POSTGRES:
                await db.execute(f"DROP SCHEMA {schema} CASCADE")


async def race(*requests):
    # Independent requests: databases 0.7 otherwise shares the fixture's connection through a ContextVar.
    tasks = [contextvars.Context().run(asyncio.create_task, request) for request in requests]
    return await asyncio.gather(*tasks)


async def _created(**over):
    kind, row = await ledger.open_or_get(**{**_NEW, **over})
    assert kind == "created"
    return row


def _move(row, to_phase, now=1_100, **changes):
    return ledger.advance(selection_id=row["selection_id"], agent_id=row["agent_id"],
                          expected_version=row["version"], to_phase=to_phase, now=now, **changes)


async def test_open_mints_ids_once_and_a_replay_returns_the_same_row_unchanged(isolated_db):
    row = await _created()
    assert re.fullmatch(r"sel_[0-9a-f]{24}", row["selection_id"])
    assert re.fullmatch(r"psk_[0-9a-f]{36}", row["idempotency_key"])
    assert (row["phase"], row["version"], row["data"]) == ("choosing", 1, {"picks": {"Size": "30 ml"}})
    kind, again = await ledger.open_or_get(**{**_NEW, "now": 5_000, "expires_at": 90_000, "data": None})
    assert kind == "existing" and again == row
    kind, other = await ledger.open_or_get(**{**_NEW, "product_url": "https://shop.example/products/other"})
    assert kind == "conflict" and other == row
    assert await ledger.read_for_owner(**_SCOPE) == row


async def test_open_race_has_one_winner(isolated_db):
    results = await race(*(ledger.open_or_get(**_NEW) for _ in range(4)))
    kinds = sorted(kind for kind, _ in results)
    assert kinds == ["created", "existing", "existing", "existing"]
    assert len({row["selection_id"] for _, row in results}) == 1


async def test_rows_are_scoped_by_agent_and_buyer(isolated_db):
    row = await _created()
    assert await ledger.read(selection_id=row["selection_id"], agent_id="agent_other") is None
    other_buyer = await _created(agent_user_ref_hash="c" * 64)
    other_agent = await _created(agent_id="agent_other")
    assert len({row["selection_id"], other_buyer["selection_id"], other_agent["selection_id"]}) == 3
    assert await _move(row, "closed") is not None
    assert await ledger.advance(selection_id=other_buyer["selection_id"], agent_id="agent_other",
                                expected_version=1, to_phase="closed", now=1_100) is None


async def test_open_refuses_malformed_input(isolated_db):
    for over in (
        {"agent_id": ""}, {"agent_user_ref_hash": "B" * 64}, {"client_reference": "has space"}, {"client_reference": ""},
        {"gateway_user_ref": "user_1"}, {"merchant_domain": "other.example"},
        {"product_url": "https://shop.example/products/Glow"}, {"product_url": "http://shop.example/products/a"},
        {"product_url": "https://shop.example/collections/x/products/a"},
        {"suggested_variant_id": "0"}, {"suggested_variant_id": 101},
        {"expires_at": 1_000}, {"expires_at": 1_000 + 8 * 24 * 3600}, {"now": 0},
        {"data": {"shipping_address": {"line1": "x"}}}, {"data": {"buyer": {"Email": "a@b.c"}}},
        {"data": {"blob": "x" * (64 * 1024)}}, {"data": ["not", "a", "mapping"]}, {"data": {"n": float("nan")}},
    ):
        assert await ledger.open_or_get(**{**_NEW, **over}) is None, over
    assert await ledger.read_for_owner(**_SCOPE) is None
    # www. on either side names the same store.
    assert (await ledger.open_or_get(**{**_NEW, "product_url": "https://www.shop.example/products/glow-serum"}))[0] \
        == "created"


async def test_cas_has_one_winner_and_a_stale_version_loses(isolated_db):
    row = await _created()
    a, b = await race(_move(row, "choosing", data={"picks": {"Size": "50 ml"}}),
                      _move(row, "choosing", data={"picks": {"Size": "30 ml"}}))
    winner, = [r for r in (a, b) if r is not None]
    assert winner["version"] == 2
    assert await _move(row, "verified") is None  # version 1 is stale
    current = await ledger.read(selection_id=row["selection_id"], agent_id=row["agent_id"])
    assert current == winner


async def test_phases_move_only_along_the_map(isolated_db):
    row = await _created()
    for bad in ("starting", "started", "review_required"):
        assert await _move(row, bad, **({"purchase_id": "pp_" + "1" * 24} if bad == "started" else {})) is None, bad
    verified = await _move(row, "verified", offer_expires_at=1_220)
    assert verified["phase"] == "verified" and verified["offer_expires_at"] == 1_220
    assert await _move(verified, "starting") is None, "no start without an approval"
    starting = await _move(verified, "starting", approval=_APPROVAL)
    assert (starting["approved_variant_id"], starting["approved_unit_minor"], starting["approved_at"]) \
        == ("101", 2800, 1_100)
    assert await _move(starting, "closed") is None, "a selection that may have opened a purchase cannot be cancelled"
    assert await _move(starting, "choosing") is None
    started = await _move(starting, "started", purchase_id="pp_" + "a" * 24)
    assert started["purchase_id"] == "pp_" + "a" * 24
    closed = await _move(started, "closed")
    assert closed["purchase_id"] == "pp_" + "a" * 24
    for target in ledger.PHASES:
        assert await _move(closed, target) is None, target


async def test_the_approval_is_written_once_and_the_open_retry_keeps_the_key(isolated_db):
    row = await _created()
    starting = await _move(await _move(row, "verified"), "starting", approval=_APPROVAL)
    # The retry after a lost answer or a crash: same phase, same key, approval untouched.
    retry = await _move(starting, "starting", now=999_999)
    assert retry["idempotency_key"] == row["idempotency_key"]
    assert retry["approved_unit_minor"] == 2800 and retry["approved_at"] == 1_100
    assert await _move(retry, "starting", approval={**_APPROVAL, "unit_minor": 1}) is None
    # A definite refusal sends the buyer back to choosing; the approval stays as evidence of what was refused.
    refused = await _move(retry, "review_required", now=1_000_000)
    again = await _move(refused, "choosing", now=1_200)
    assert again["approved_unit_minor"] == 2800
    assert again["idempotency_key"] == row["idempotency_key"]


async def test_expiry_stops_choosing_but_not_finishing(isolated_db):
    row = await _created()
    late = _NEW["expires_at"]
    assert await _move(row, "verified", now=late) is None
    starting = await _move(await _move(row, "verified"), "starting", approval=_APPROVAL)
    assert await _move(starting, "started", now=late + 10, purchase_id="pp_" + "b" * 24) is not None
    other = await _created(client_reference="other-ref")
    assert (await _move(other, "closed", now=late + 10))["phase"] == "closed"


async def test_malformed_transitions_are_refused(isolated_db):
    row = await _created()
    verified = await _move(row, "verified")
    for kwargs in (
        {"to_phase": "nowhere"}, {"to_phase": "choosing", "phase": "started"},
        {"to_phase": "choosing", "product_url": "https://shop.example/products/x"},
        {"to_phase": "choosing", "approval": _APPROVAL},
        {"to_phase": "starting", "approval": {**_APPROVAL, "unit_minor": 0}},
        {"to_phase": "starting", "approval": {**_APPROVAL, "extra": 1}},
        {"to_phase": "choosing", "purchase_id": "pp_" + "1" * 24},
        {"to_phase": "choosing", "offer_expires_at": "soon"},
        {"to_phase": "choosing", "data": {"phone": "1"}},
        {"to_phase": "choosing", "from_phases": ["bogus"]},
        {"to_phase": "choosing", "from_phases": ["choosing"]},
    ):
        to_phase = kwargs.pop("to_phase")
        assert await ledger.advance(selection_id=verified["selection_id"], agent_id=verified["agent_id"],
                                    expected_version=verified["version"], to_phase=to_phase, now=1_100,
                                    **kwargs) is None, kwargs
    assert await ledger.read(selection_id=verified["selection_id"], agent_id=verified["agent_id"]) == verified


async def test_schema_refuses_rows_the_code_would_never_write(isolated_db):
    db, _ = isolated_db
    row = await _created()
    for sql in (
        f"UPDATE {_T} SET phase = 'started' WHERE selection_id = :id",
        f"UPDATE {_T} SET phase = 'starting' WHERE selection_id = :id",
        f"UPDATE {_T} SET approved_at = 5 WHERE selection_id = :id",
        f"UPDATE {_T} SET purchase_id = 'pp_x' WHERE selection_id = :id",
        f"UPDATE {_T} SET phase = 'done' WHERE selection_id = :id",
        f"UPDATE {_T} SET idempotency_key = 'short' WHERE selection_id = :id",
    ):
        with pytest.raises(Exception):
            await db.execute(sql, {"id": row["selection_id"]})


async def test_purge_clears_snapshots_and_deletes_only_unused_rows(isolated_db):
    unused = await _created(client_reference="unused")
    opened = await _created(client_reference="opened")
    opened = await _move(await _move(await _move(opened, "verified"), "starting", approval=_APPROVAL),
                         "started", purchase_id="pp_" + "c" * 24)
    stuck = await _created(client_reference="stuck")
    stuck = await _move(await _move(stuck, "verified"), "starting", approval=_APPROVAL)
    fresh = await _created(client_reference="fresh", now=500_000, expires_at=500_000 + 3600)

    before = _NEW["expires_at"] + ledger.RETENTION_SECONDS - 1
    assert await ledger.purge(now=before) == {"deleted": 0, "cleared": 0}
    after = _NEW["expires_at"] + ledger.RETENTION_SECONDS
    assert await ledger.purge(now=after) == {"deleted": 1, "cleared": 1}
    read = lambda r: ledger.read(selection_id=r["selection_id"], agent_id=r["agent_id"])  # noqa: E731
    assert await read(unused) is None
    kept = await read(opened)
    assert kept["data"] is None and kept["purchase_id"] == "pp_" + "c" * 24
    assert (await read(stuck))["data"] == {"picks": {"Size": "30 ml"}}, "never purge under an open retry"
    assert (await read(fresh))["data"] is not None
    assert await ledger.purge(now=after) == {"deleted": 0, "cleared": 0}


@pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL migration shape")
async def test_postgres_up_and_down_are_reentrant_and_down_refuses_a_nonempty_table(isolated_db):
    db, schema = isolated_db
    for path in (_UP, _DOWN, _DOWN):
        await _apply(db, schema, path)
    await db.execute(f"CREATE TABLE {_T} (selection_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE)")
    with pytest.raises(Exception, match="325 refused"):
        await _apply(db, schema, _UP)
    await db.execute(f"DROP TABLE {_T}")
    await _apply(db, schema, _UP)
    await _apply(db, schema, _UP)
    await _created()
    with pytest.raises(Exception, match="325 down refused"):
        await _apply(db, schema, _DOWN)


@pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL search_path")
async def test_postgres_writes_under_an_empty_search_path(isolated_db):
    # pg_restore and some callers run with search_path = ''. The table's CHECKs call only built-ins.
    db, schema = isolated_db
    row = await _created()
    await db.execute("SET search_path = ''")
    try:
        await db.execute(f"UPDATE {schema}.{_T} SET version = version + 1 WHERE selection_id = :id",
                         {"id": row["selection_id"]})
    finally:
        await db.execute(f"SET search_path = {schema}")


async def test_a_purchase_is_recorded_from_any_phase_a_refusal_moved_an_approved_row_to(isolated_db):
    """be#3145 review: a purchase the key opened while a concurrent refusal moved the row on is still recorded, past
    expiry too; a row that was never approved cannot be `started` from anywhere."""
    row = await _created()
    verified = await _move(row, "verified")
    assert await _move(verified, "started", purchase_id="pp_" + "1" * 24) is None, "never approved"
    starting = await _move(verified, "starting", approval=_APPROVAL)
    refused = await _move(starting, "review_required")
    late = _NEW["expires_at"] + 10
    started = await _move(refused, "started", now=late, purchase_id="pp_" + "c" * 24)
    assert started["phase"] == "started" and started["purchase_id"] == "pp_" + "c" * 24
