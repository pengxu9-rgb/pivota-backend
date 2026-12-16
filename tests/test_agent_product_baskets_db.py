"""The basket ledger (migration 327, ADR-035 D7) on SQLite and PostgreSQL: one basket per client reference with one
row per store, CAS writes with one winner, the one approval written with every store's limit or not at all, a store
placed only inside its approval window, a paused store re-approved only upward, no contact data, purge."""

import asyncio
import contextvars
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from databases import Database

from db import agent_product_baskets as ledger
from db.database import IS_POSTGRES
from db.sql_migrations import split_parts

_MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_UP = _MIGRATIONS / "327_agent_product_baskets.sql.disabled"
_DOWN = _MIGRATIONS / "down" / "327_agent_product_baskets_down.sql"
_T = "agent_product_baskets"
_S = "agent_product_basket_stores"
_P = "agent_product_basket_proofs"

_SCOPE = dict(agent_id="agent_chance_us", agent_user_ref_hash="b" * 64, client_reference="chat-42/basket-1")
_NEW = dict(**_SCOPE, gateway_user_ref="usr_fixtureFixture01", merchant_domains=["goods.example", "shop.example"],
            now=1_000, expires_at=1_000 + 24 * 3600,
            data={"lines": [{"store_no": 1, "picks": {"Size": "M"}}, {"store_no": 2, "picks": {}}]})
_APPROVAL = dict(line_set_digest="a" * 64, display_hash="d" * 64, consent_version="agenpaz-basket-v1",
                 presence_kind="card_passkey")
_PURCHASE_1 = "ap_" + "1" * 24
_PURCHASE_2 = "ap_" + "2" * 24


async def _apply(db, schema, path):
    (_, mode, statements), = split_parts(path.read_text(encoding="utf-8"))
    assert mode == "transaction"
    async with db.transaction():
        for sql in statements:
            await db.execute(sql.replace(f"public.{_S}", f"{schema}.{_S}").replace(f"public.{_P}", f"{schema}.{_P}")
                             .replace(f"public.{_T}", f"{schema}.{_T}"))


@pytest.fixture
async def isolated_db(tmp_path, monkeypatch):
    schema = "basket_test_" + secrets.token_hex(8)
    if IS_POSTGRES:
        url = os.environ["DATABASE_URL"]
        if not any(marker in urlsplit(url).path for marker in ("_test", "dialect_check")):
            pytest.skip("requires a disposable Postgres test database")
        db = Database(url, server_settings={"search_path": schema})
    else:
        db = Database(f"sqlite+aiosqlite:///{tmp_path / 'baskets.sqlite'}")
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


def _move(basket, to_phase, now=1_100, **changes):
    return ledger.advance(basket_id=basket["basket_id"], agent_id=basket["agent_id"],
                          expected_version=basket["version"], to_phase=to_phase, now=now, **changes)


def _approve(basket, limits, now=1_200, **over):
    # Each basket's approval under its own proof of the buyer's presence (ADR-035 D7.1).
    proof = {"presence_ref": "vpk_" + basket["basket_id"][4:]}
    return ledger.approve(basket_id=basket["basket_id"], agent_id=basket["agent_id"],
                          expected_version=basket["version"], now=now, limits=limits, **{**_APPROVAL, **proof, **over})


def _store(basket, number, to_state, now=1_300, version=None, **kw):
    store = basket["stores"][number - 1] if version is None else {"version": version}
    return ledger.advance_store(basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=number,
                                expected_version=store["version"], to_state=to_state, now=now, **kw)


async def _read(basket):
    return await ledger.read(basket_id=basket["basket_id"], agent_id=basket["agent_id"])


async def _approved(limits=None, **over):
    basket = await _move(await _created(**over), "ready")
    return await _approve(basket, limits or {1: 2240, 2: 1920})


async def test_open_mints_one_row_per_store_in_order_and_a_replay_returns_the_same_basket(isolated_db):
    basket = await _created()
    assert basket["basket_id"].startswith("bsk_") and len(basket["basket_id"]) == 28
    assert basket["phase"] == "choosing" and basket["version"] == 1 and basket["store_count"] == 2
    assert [(s["store_no"], s["merchant_domain"], s["state"]) for s in basket["stores"]] == [
        (1, "goods.example", "pending"), (2, "shop.example", "pending")]
    keys = {s["idempotency_key"] for s in basket["stores"]}
    assert len(keys) == 2 and all(k.startswith("bpk_") and len(k) == 40 for k in keys)
    kind, again = await ledger.open_or_get(**{**_NEW, "now": 2_000, "expires_at": 2_000 + 3600,
                                              "data": {"lines": []}})
    assert kind == "existing" and again == basket
    kind, other = await ledger.open_or_get(**{**_NEW, "merchant_domains": ["goods.example", "else.example"]})
    assert kind == "conflict" and other["basket_id"] == basket["basket_id"]


async def test_open_race_has_one_winner(isolated_db):
    results = await race(*(ledger.open_or_get(**_NEW) for _ in range(4)))
    kinds = sorted(kind for kind, _ in results)
    assert kinds == ["created", "existing", "existing", "existing"]
    assert len({row["basket_id"] for _, row in results}) == 1


async def test_baskets_are_scoped_by_agent(isolated_db):
    basket = await _created()
    assert await ledger.read(basket_id=basket["basket_id"], agent_id="agent_other") is None
    assert await ledger.advance(basket_id=basket["basket_id"], agent_id="agent_other",
                                expected_version=1, to_phase="ready", now=1_100) is None
    ready = await _move(basket, "ready")
    assert await ledger.approve(basket_id=ready["basket_id"], agent_id="agent_other", expected_version=ready["version"],
                                now=1_200, limits={1: 100, 2: 100}, presence_ref="vpk_scoped01", **_APPROVAL) is None
    assert await ledger.read_for_owner(**_SCOPE) == ready


async def test_open_refuses_malformed_input(isolated_db):
    for over in (
        {"merchant_domains": []},
        {"merchant_domains": [f"s{i}.example" for i in range(6)]},
        {"merchant_domains": ["shop.example", "www.shop.example"]},
        {"merchant_domains": "shop.example"},
        {"merchant_domains": ["Shop.Example"]},
        {"gateway_user_ref": "someone"},
        {"expires_at": 1_000},
        {"expires_at": 1_000 + ledger.MAX_LIFETIME_SECONDS + 1},
        {"data": {"lines": [{"email": "x@example.com"}]}},
        {"data": {"blob": "x" * (ledger.MAX_DATA_BYTES + 1)}},
    ):
        assert await ledger.open_or_get(**{**_NEW, **over}) is None, over


async def test_phases_move_only_along_the_map_and_a_stale_version_loses(isolated_db):
    basket = await _created()
    assert await _move(basket, "approved") is None, "only approve() writes the approval"
    assert await _move(basket, "placing") is None
    ready = await _move(basket, "ready", data={"lines": [{"store_no": 1, "picks": {"Size": "L"}}]})
    assert ready["phase"] == "ready" and ready["version"] == 2
    assert await _move(basket, "ready") is None, "stale version"
    winners = [r for r in await race(*(_move(ready, "choosing") for _ in range(3))) if r is not None]
    assert len(winners) == 1


async def test_expiry_stops_choosing_but_still_closes(isolated_db):
    basket = await _created()
    late = _NEW["expires_at"]
    assert await _move(basket, "ready", now=late) is None
    assert (await _move(basket, "closed", now=late))["phase"] == "closed"


async def test_the_approval_writes_every_store_limit_and_the_total_once(isolated_db):
    basket = await _approved()
    assert basket["phase"] == "approved" and basket["approved_at"] == 1_200
    assert basket["total_limit_minor"] == 4160 and basket["line_set_digest"] == "a" * 64
    assert basket["approval_expires_at"] == 1_200 + ledger.APPROVAL_SECONDS
    assert [(s["state"], s["limit_minor"], s["limit_approved_at"]) for s in basket["stores"]] == [
        ("approved", 2240, 1_200), ("approved", 1920, 1_200)]
    assert await _approve(basket, {1: 1, 2: 1}) is None, "written once"


async def test_the_approval_writes_nothing_unless_every_store_is_listed_or_skipped(isolated_db):
    ready = await _move(await _created(), "ready")
    assert await _approve(ready, {1: 2240}) is None, "store 2 is neither listed nor skipped"
    assert await _approve(ready, {1: 2240, 2: 1920, 3: 100}) is None, "no store 3"
    assert await _approve(ready, {1: 0, 2: 1920}) is None
    unchanged = await _read(ready)
    assert unchanged["phase"] == "ready" and unchanged["approved_at"] is None
    assert [s["state"] for s in unchanged["stores"]] == ["pending", "pending"]

    choosing = await _move(ready, "choosing")
    skipped = await _store(choosing, 2, "skipped", reason="sold_out")
    assert skipped["state"] == "skipped" and skipped["reason"] == "sold_out"
    ready = await _move(await _read(choosing), "ready")
    approved = await _approve(ready, {1: 2240})
    assert approved["total_limit_minor"] == 2240
    assert [s["state"] for s in approved["stores"]] == ["approved", "skipped"]


async def test_concurrent_approvals_have_one_winner(isolated_db):
    ready = await _move(await _created(), "ready")
    results = await race(*(_approve(ready, {1: 2240, 2: 1920}) for _ in range(3)))
    assert len([r for r in results if r is not None]) == 1


async def test_no_approval_after_expiry(isolated_db):
    ready = await _move(await _created(), "ready")
    assert await _approve(ready, {1: 2240, 2: 1920}, now=_NEW["expires_at"]) is None


async def test_a_store_is_placed_only_inside_its_window_and_ends_once(isolated_db):
    basket = await _approved()
    assert await _store(basket, 1, "placing", purchase_id=_PURCHASE_1,
                        now=1_200 + ledger.APPROVAL_SECONDS) is None, "the window closed"
    assert await _store(basket, 1, "placing") is None, "placing names its purchase"
    placing = await _store(basket, 1, "placing", purchase_id=_PURCHASE_1)
    assert placing["state"] == "placing" and placing["purchase_id"] == _PURCHASE_1
    assert await _store(basket, 1, "placing", purchase_id=_PURCHASE_1) is None, "stale version"
    placed = await _store(basket, 1, "placed", version=placing["version"])
    assert placed["state"] == "placed"
    for to in ("failed", "paused", "skipped"):
        assert await _store(basket, 1, to, version=placed["version"], reason="x") is None


async def test_a_paused_store_takes_only_a_higher_limit_through_its_own_approval(isolated_db):
    basket = await _approved()
    placing = await _store(basket, 2, "placing", purchase_id=_PURCHASE_2)
    assert await _store(basket, 2, "paused", version=placing["version"], asked_minor=2110) is None, "names its reason"
    assert await _store(basket, 2, "paused", version=placing["version"], reason="over_limit") is None, "and the ask"
    assert await _store(basket, 2, "paused", version=placing["version"], reason="over_limit",
                        asked_minor=1920) is None, "only an ask above the limit pauses"
    paused = await _store(basket, 2, "paused", version=placing["version"], reason="over_limit", asked_minor=2110)
    assert (paused["reason"], paused["asked_minor"]) == ("over_limit", 2110)
    reapprove = lambda limit, version=paused["version"]: ledger.reapprove_store(  # noqa: E731
        basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=2, expected_version=version,
        now=5_000, limit_minor=limit, presence_kind="card_passkey", presence_ref="vpk_store2_first")
    assert await reapprove(1920) is None and await reapprove(1000) is None, "only upward"
    assert await reapprove(2000) is None, "and at least what the store asked"
    again = await reapprove(2110)
    assert again["state"] == "approved" and again["limit_minor"] == 2110 and again["limit_approved_at"] == 5_000
    assert again["reason"] is None and again["asked_minor"] is None and again["purchase_id"] == _PURCHASE_2
    assert again["limit_presence_ref"] == "vpk_store2_first", "the store's new limit is under its own proof"
    late_for_basket = 1_200 + ledger.APPROVAL_SECONDS + 10
    placing2 = await _store(basket, 2, "placing", version=again["version"], purchase_id="ap_" + "3" * 24,
                            now=late_for_basket)
    assert placing2 is not None, "the re-approval restarted this store's window"


async def test_skips_before_and_after_the_approval(isolated_db):
    basket = await _created()
    assert await _store(basket, 1, "skipped") is None, "a skip names its reason"
    approved = await _approved(client_reference="approved")
    assert (await _store(approved, 2, "skipped", reason="buyer_skipped"))["state"] == "skipped"
    other = await _created(client_reference="other")
    finished = await _move(await _move(await _move(other, "ready"), "closed"), "closed")
    assert finished is None


async def test_malformed_store_moves_are_refused(isolated_db):
    basket = await _approved()
    assert await _store(basket, 1, "approved") is None
    assert await _store(basket, 1, "placing", purchase_id="pp_short") is None
    assert await _store(basket, 1, "placed", purchase_id=_PURCHASE_1) is None
    assert await ledger.advance_store(basket_id=basket["basket_id"], agent_id="agent_other", store_no=1,
                                      expected_version=2, to_state="placing", now=1_300,
                                      purchase_id=_PURCHASE_1) is None
    assert await _store(basket, 1, "failed", reason="Not A Code") is None


async def test_schema_refuses_rows_the_code_would_never_write(isolated_db):
    db, _ = isolated_db
    basket = await _created()
    for table, sql in (
        (_T, "UPDATE {t} SET phase = 'approved' WHERE basket_id = :id"),
        (_T, "UPDATE {t} SET approved_at = 5 WHERE basket_id = :id"),
        (_T, "UPDATE {t} SET store_count = 6 WHERE basket_id = :id"),
        (_S, "UPDATE {t} SET state = 'placing' WHERE basket_id = :id"),
        (_S, "UPDATE {t} SET state = 'failed' WHERE basket_id = :id"),
        (_S, "UPDATE {t} SET purchase_id = 'ap_x' WHERE basket_id = :id"),
        (_S, "UPDATE {t} SET limit_minor = 5 WHERE basket_id = :id"),
        (_S, "UPDATE {t} SET state = 'done' WHERE basket_id = :id"),
    ):
        with pytest.raises(Exception):
            await db.execute(sql.format(t=table), {"id": basket["basket_id"]})


async def test_purge_clears_snapshots_and_deletes_only_unapproved_baskets(isolated_db):
    unused = await _created(client_reference="unused")
    approved = await _approved()
    for number, purchase in ((1, _PURCHASE_1), (2, _PURCHASE_2)):
        placing = await _store(approved, number, "placing", purchase_id=purchase)
        await _store(approved, number, "placed", version=placing["version"])
    finished = await _move(await _read(approved), "finished", now=1_400)
    fresh = await _created(client_reference="fresh", now=500_000, expires_at=500_000 + 3600)

    before = _NEW["expires_at"] + ledger.RETENTION_SECONDS - 1
    assert await ledger.purge(now=before) == {"deleted": 0, "cleared": 0}
    after = _NEW["expires_at"] + ledger.RETENTION_SECONDS
    assert await ledger.purge(now=after) == {"deleted": 1, "cleared": 1}
    assert await _read(unused) is None
    kept = await _read(finished)
    assert kept["data"] is None and [s["purchase_id"] for s in kept["stores"]] == [_PURCHASE_1, _PURCHASE_2]
    assert (await _read(fresh))["data"] is not None
    assert await ledger.purge(now=after) == {"deleted": 0, "cleared": 0}


@pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL migration shape")
async def test_postgres_up_and_down_are_reentrant_and_down_refuses_nonempty_tables(isolated_db):
    db, schema = isolated_db
    for path in (_UP, _DOWN, _DOWN):
        await _apply(db, schema, path)
    await db.execute(f"CREATE TABLE {_T} (basket_id TEXT PRIMARY KEY)")
    with pytest.raises(Exception, match="327 refused"):
        await _apply(db, schema, _UP)
    await db.execute(f"DROP TABLE {_T} CASCADE")
    await _apply(db, schema, _UP)
    await _apply(db, schema, _UP)
    basket = await _created()
    with pytest.raises(Exception, match="327 down refused: agent_product_basket_stores is not empty"):
        await _apply(db, schema, _DOWN)
    # A refusal rolls back whole: the stores table is still there. Empty it, and the baskets table refuses on its own.
    await db.execute(f"DELETE FROM {_S} WHERE basket_id = :id", {"id": basket["basket_id"]})
    with pytest.raises(Exception, match="327 down refused: agent_product_baskets is not empty"):
        await _apply(db, schema, _DOWN)
    assert await db.fetch_val(f"SELECT count(*) FROM {_T}") == 1
    await db.execute(f"DELETE FROM {_T}")
    await _apply(db, schema, _DOWN)


@pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL search_path")
async def test_postgres_writes_under_an_empty_search_path(isolated_db):
    # pg_restore and some callers run with search_path = ''. The tables' CHECKs call only built-ins.
    db, schema = isolated_db
    basket = await _created()
    await db.execute("SET search_path = ''")
    try:
        await db.execute(f"UPDATE {schema}.{_T} SET version = version + 1 WHERE basket_id = :id",
                         {"id": basket["basket_id"]})
        await db.execute(f"UPDATE {schema}.{_S} SET version = version + 1 WHERE basket_id = :id",
                         {"id": basket["basket_id"]})
    finally:
        await db.execute(f"SET search_path = {schema}")


async def test_the_scheduled_purge_skips_until_installed_and_honours_its_off_switch(isolated_db, monkeypatch):
    import time

    import jobs.agent_product_basket_purge as job

    db, _ = isolated_db
    monkeypatch.setattr(job.baskets, "database", db)
    unused = await _created(client_reference="job-unused")
    monkeypatch.setattr(time, "time", lambda: _NEW["expires_at"] + ledger.RETENTION_SECONDS + 0.5)
    monkeypatch.setenv(job.DISABLED_ENV, "1")
    assert await job.run_agent_product_basket_purge() == {"skipped": "disabled"}
    monkeypatch.delenv(job.DISABLED_ENV)
    assert await job.run_agent_product_basket_purge() == {"deleted": 1, "cleared": 0}
    assert await _read(unused) is None

    async def absent():
        return False
    monkeypatch.setattr(job, "_installed", absent)
    assert await job.run_agent_product_basket_purge() == {"skipped": "not_installed"}


async def test_skipping_a_paused_store_clears_its_ask(isolated_db):
    basket = await _approved()
    placing = await _store(basket, 2, "placing", purchase_id=_PURCHASE_2)
    paused = await _store(basket, 2, "paused", version=placing["version"], reason="over_limit", asked_minor=2110)
    skipped = await _store(basket, 2, "skipped", version=paused["version"], reason="buyer_skipped")
    assert (skipped["state"], skipped["reason"], skipped["asked_minor"]) == ("skipped", "buyer_skipped", None)


async def test_the_placing_driver_sees_only_approved_and_placing_baskets(isolated_db):
    assert await ledger.due_for_placing() == []
    created = await _created()
    approved = await _approved(client_reference="approved")
    due = await ledger.due_for_placing()
    assert [d["basket_id"] for d in due] == [approved["basket_id"]] and created["basket_id"] not in str(due)
    assert await ledger.due_for_placing(limit=0) == [] and await ledger.due_for_placing(limit="5") == []


async def _proofs(db, basket_id=None):
    sql = f"SELECT presence_ref, basket_id, store_no, kind, limit_minor FROM {_P}"
    rows = await db.fetch_all(sql + (" WHERE basket_id = :id" if basket_id else "") + " ORDER BY presence_ref",
                              {"id": basket_id} if basket_id else {})
    return [tuple(dict(r).values()) for r in rows]


async def _tables(db):
    """Every row of all three tables: what a refusal must leave exactly as it was."""
    out = []
    for table, key in ((_T, "basket_id"), (_S, "basket_id, store_no"), (_P, "presence_ref")):
        out.append([tuple(dict(r).items()) for r in await db.fetch_all(f"SELECT * FROM {table} ORDER BY {key}")])
    assert out[0], "the readback sees rows (a refusal compared against nothing would prove nothing)"
    return out


async def test_the_approval_writes_its_proof_and_every_store_limit_names_it(isolated_db):
    db, _ = isolated_db
    basket = await _approved()
    ref = "vpk_" + basket["basket_id"][4:]
    assert await _proofs(db, basket["basket_id"]) == [(ref, basket["basket_id"], 0, "card_passkey", 2240 + 1920)]
    assert [s["limit_presence_ref"] for s in basket["stores"]] == [ref, ref]
    assert (await ledger.proof(basket_id=basket["basket_id"], presence_ref=ref))["store_no"] == 0
    assert await ledger.proof(basket_id="bsk_" + "f" * 24, presence_ref=ref) is None, "only in its own basket"


@pytest.mark.parametrize("over", [
    {"presence_kind": "partner_signed"}, {"presence_kind": "site_passkey"}, {"presence_kind": "vic_passkey"},
    {"presence_kind": None}, {"presence_ref": "short"},
    {"presence_ref": None}, {"presence_ref": "x" * 65}, {"presence_ref": "bad ref with spaces"},
])
async def test_no_approval_without_a_well_formed_proof(isolated_db, over):
    db, _ = isolated_db
    ready = await _move(await _created(), "ready")
    before = await _tables(db)
    assert await _approve(ready, {1: 2240, 2: 1920}, **over) is None
    assert await _tables(db) == before, "a refused approval leaves no row and changes nothing"


async def test_a_proof_backs_one_approval_or_one_reapproval_only(isolated_db):
    db, _ = isolated_db
    first = await _approved()
    used = "vpk_" + first["basket_id"][4:]
    other = await _move(await _created(client_reference="second"), "ready")
    before = await _tables(db)
    assert await _approve(other, {1: 2240, 2: 1920}, presence_ref=used) is None, "another basket cannot reuse it"
    assert await _tables(db) == before, "and the refusal wrote nothing: the basket is still ready, no limit, no proof"

    placing = await _store(first, 2, "placing", purchase_id=_PURCHASE_2)
    paused = await _store(first, 2, "paused", version=placing["version"], reason="over_limit", asked_minor=2110)

    def reapprove(ref, limit=2110, version=None):
        return ledger.reapprove_store(basket_id=first["basket_id"], agent_id=first["agent_id"], store_no=2,
                                      expected_version=version or paused["version"], now=5_000, limit_minor=limit,
                                      presence_kind="card_passkey", presence_ref=ref)

    before = await _tables(db)
    assert await reapprove(used) is None, "the basket's own proof cannot raise a store's limit"
    assert await reapprove("vpk_store2_fresh", limit=2000) is None, "a refused re-approval..."
    assert await _tables(db) == before, "...leaves no proof row behind (the proof insert rolls back)"
    again = await reapprove("vpk_store2_fresh")
    assert again["limit_presence_ref"] == "vpk_store2_fresh"
    assert (await _proofs(db, first["basket_id"]))[-1] == ("vpk_store2_fresh", first["basket_id"], 2, "card_passkey", 2110)
    placing = await _store(first, 2, "placing", version=again["version"], purchase_id="ap_" + "3" * 24, now=5_100)
    paused = await _store(first, 2, "paused", version=placing["version"], reason="over_limit", asked_minor=2500,
                          now=5_200)
    before = await _tables(db)
    assert await reapprove("vpk_store2_fresh", limit=2500, version=paused["version"]) is None, "nor twice"
    assert await _tables(db) == before
    assert (await reapprove("vpk_store2_third", limit=2500, version=paused["version"]))["state"] == "approved"


async def test_the_schema_holds_the_proof_rules_on_its_own(isolated_db):
    db, _ = isolated_db
    basket = await _approved()
    ref = "vpk_" + basket["basket_id"][4:]
    for sql in (
        f"UPDATE {_S} SET limit_presence_ref = NULL WHERE basket_id = :id",                    # a limit without proof
        f"INSERT INTO {_P} (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
        f"VALUES ('{ref}', :id, 1, 'card_passkey', 5, 1)",                                      # the same proof twice
        f"INSERT INTO {_P} (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
        f"VALUES ('vpk_second_whole', :id, 0, 'card_passkey', 5, 1)",                           # a second approval proof
        f"INSERT INTO {_P} (presence_ref, basket_id, store_no, kind, limit_minor, created_at) "
        f"VALUES ('vpk_partner_sig', :id, 1, 'partner_signed', 5, 1)",                         # a kind not admitted
    ):
        with pytest.raises(Exception):
            await db.execute(sql, {"id": basket["basket_id"]})
    if IS_POSTGRES:  # SQLite runs with foreign keys off
        other = await _approved(client_reference="other")
        with pytest.raises(Exception):
            await db.execute(f"UPDATE {_S} SET limit_presence_ref = :ref WHERE basket_id = :id",
                             {"ref": "vpk_" + other["basket_id"][4:], "id": basket["basket_id"]})
