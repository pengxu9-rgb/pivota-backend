"""Migration 344 (the discount a store applied by itself, on the live evidence row) on real Postgres.

What only Postgres shows: that the file, as its gated one-off applies it (scripts/ops/apply_parted_migration.py), adds
exactly the nullable BIGINT and its CHECK, runs twice, holds under an empty search_path and refuses a column of another
shape with nothing changed; that the relay's write keeps, replaces and clears a discount for the purchase's own holder
only, and refuses the cart when one cannot be kept; that the down file is one statement and refuses while a purchase
keeps one; and that a real pg_dump and pg_restore brings the column back as it was.

    DATABASE_URL=postgresql://postgres@localhost:5432/discount_test_dialect_check \\
        python -m pytest tests/test_store_applied_discount_migration_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.store_check_fixtures import add_evidence
from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin
from tests.test_vic_checkout_migration_postgres import _IS_PG, _a_row, _ROOT, _run, _SAFE_DB_MARKERS, _url, DATABASE_URL

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_UP = _ROOT / "db/migrations/344_store_applied_discount.sql.disabled"
_DOWN = _ROOT / "db/migrations/down/344_store_applied_discount_down.sql"
TABLE = "a2a_shopify_link_evidence"
BUILT = ("bigint | YES", "CHECK (((store_discount_minor > 0) AND (store_discount_minor < (unit_minor * quantity))))")
_SHAPE = """
    SELECT (SELECT concat_ws(' | ', data_type, is_nullable, column_default) FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'a2a_shopify_link_evidence'
               AND column_name = 'store_discount_minor') AS c,
           (SELECT pg_get_constraintdef(oid) FROM pg_constraint
             WHERE conname = 'ck_a2a_shopify_link_evidence_store_discount') AS k"""


@pytest.fixture
async def db():
    from db.a2a_rail_ledger import ensure_a2a_rail_schema
    from db.database import database

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to change tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await ensure_a2a_rail_schema()
        await database.execute(f"DROP TABLE IF EXISTS public.{TABLE}")
        yield database
    finally:
        try:
            await database.execute("DELETE FROM a2a_rail_purchases WHERE agent_id = 'agent_m'")
            await database.execute(f"DROP TABLE IF EXISTS public.{TABLE}")
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _purchase(db):
    pid = await _a_row(db)
    await add_evidence(pid, "merchant.example", "serum", "123")  # 1450 a unit, one unit
    await db.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', claimed_by = 'holder' "
                     "WHERE id = :i", {"i": pid})
    return pid


async def _shape(db):
    row = await db.fetch_one(_SHAPE)
    return row["c"], row["k"]


async def _kept(db, pid):
    return (await db.fetch_one(f"SELECT store_discount_minor AS v FROM {TABLE} WHERE purchase_id = :i", {"i": pid}))["v"]


def _request(pid, worker="holder"):
    from services.payment_orchestration import guest_cart

    return guest_cart.CartRequest(pid, worker, "k", "merchant.example", "a")


async def _keep(pid, discount, item=None, *, worker="holder", required=True):
    from services.payment_orchestration import guest_cart

    await guest_cart._keep_store_discount(_request(pid, worker), item or ITEM, discount, required=required)


ITEM = {"variant_id": "123", "unit_minor": 1450}


def test_344_is_hand_applied_one_part_and_never_read_at_boot():
    from db.sql_migrations import list_hand_applied_migration_files, list_migration_files, split_parts, split_statements

    text = _UP.read_text("utf-8")
    assert text.startswith("-- HAND-APPLIED ONLY") and "schema-guard-exempt:" in text
    assert [p[:2] for p in split_parts(text)] == [("1-store_discount", "transaction")]
    assert _UP.name in {Path(f).name for f in list_hand_applied_migration_files(str(_ROOT))}
    assert _UP.name not in {Path(f).name for f in list_migration_files(str(_ROOT))}
    down = "\n".join(line for line in _DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(down) if s.strip()]) == 1 and down.strip().startswith("DO $down$")


async def test_344_adds_the_column_runs_twice_and_holds_under_an_empty_search_path(db):
    await _purchase(db)
    for options in ("", "", "-c search_path="):
        code, printed = _run(_UP, options=options)
        assert code == 0, printed
        assert await _shape(db) == BUILT


async def test_344_without_its_table_fails_and_adds_nothing(db):
    code, printed = _run(_UP)
    assert code != 0, printed
    assert await _shape(db) == (None, None)


@pytest.mark.parametrize("shape", ["INTEGER", "BIGINT", "BIGINT NOT NULL DEFAULT 1", "BIGINT CHECK (store_discount_minor > 0)",
                                   "BIGINT CONSTRAINT ck_a2a_shopify_link_evidence_store_discount CHECK (store_discount_minor > 0)"])
async def test_344_refuses_a_column_of_another_shape(db, shape):
    await _purchase(db)
    await db.execute(f"ALTER TABLE {TABLE} ADD COLUMN store_discount_minor {shape}")
    before = await _shape(db)
    code, printed = _run(_UP)
    assert code != 0 and "344 refused" in printed, printed
    assert await _shape(db) == before


async def test_the_relay_keeps_replaces_and_clears_a_discount_for_its_own_holder_only(db):
    from services.payment_orchestration import guest_cart

    pid = await _purchase(db)
    # Before 344 no discount can be kept: a cart that needs it is refused, a cart at the full price goes on.
    await _keep(pid, 0, required=False)
    await _keep(pid, 145, required=False)
    with pytest.raises(ValueError):
        await _keep(pid, 145)
    assert await guest_cart.store_discount(pid, 1450, 1) == 0
    assert _run(_UP)[0] == 0
    for refused in (_keep(pid, 145, worker="other"), _keep("ap_none", 145), _keep(pid, 145, {**ITEM, "variant_id": "124"}),
                    _keep(pid, 145, {**ITEM, "unit_minor": 1451}), _keep(pid, 1450)):  # the last by the CHECK
        with pytest.raises(ValueError):
            await refused
    assert await _kept(db, pid) is None
    await _keep(pid, 145)
    assert await guest_cart.store_discount(pid, 1450, 1) == 145
    assert [await guest_cart.store_discount(*other) for other in ((pid, 1449, 1), (pid, 1450, 2), ("ap_none", 1450, 1))] == [0, 0, 0]
    await _keep(pid, 200)
    assert await _kept(db, pid) == 200
    await _keep(pid, 0, required=False)  # a later cart, with no discount now
    assert await _kept(db, pid) is None
    await db.execute("UPDATE a2a_rail_purchases SET state = 'paying' WHERE id = :i", {"i": pid})
    with pytest.raises(ValueError):
        await _keep(pid, 145)


@pytest.mark.parametrize("migrated", [True, False])
@pytest.mark.parametrize("kind", ["item", "order", "none"])
async def test_the_whole_cart_step_keeps_the_discount_before_it_hands_over_the_checkout(db, monkeypatch, kind, migrated):
    from unittest.mock import AsyncMock

    import httpx
    from services.payment_orchestration import guest_cart
    from tests.test_shopify_cart_discount import allocation, answer

    monkeypatch.setenv(guest_cart.STORE_DISCOUNT, "1")
    monkeypatch.setenv("AGENPAZ_SHOPIFY_CART_API_ENABLED", "1")
    pid = await _purchase(db)
    if migrated:
        assert _run(_UP)[0] == 0
    listed = {"item": {"line": [allocation(145)]}, "order": {"cart": [allocation(145)]}, "none": {}}[kind]
    doc = answer(unit=1450, click="clk_fixture", **listed)
    target = "https://merchant.example/cart/c/abcdefgh1234?key=secret"
    doc["data"]["cartCreate"]["cart"]["checkoutUrl"] = target
    item = {**ITEM, "click_id": "clk_fixture", "store_id": "sf.7", "product_id": "9", "merchant_id": "m", "vendor": "v"}

    async def respond(request):
        from email.utils import formatdate
        return httpx.Response(200, json=doc, headers={"Date": formatdate(usegmt=True),
                                                      "X-Shopify-API-Version": guest_cart.live._VERSION})

    monkeypatch.setattr(guest_cart, "_evidence", AsyncMock(return_value=item))
    monkeypatch.setattr(guest_cart.live, "_public_host", lambda *a, **k: True)
    monkeypatch.setattr(guest_cart.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(guest_cart.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(guest_cart, "_PinnedTransport", lambda pins: httpx.MockTransport(respond))
    request = guest_cart.CartRequest(pid, "holder", guest_cart.live.PREFIX + "sf.7:9", "merchant.example", "a")
    if kind == "item" and not migrated:
        with pytest.raises(ValueError):
            await guest_cart.resolve(request)
        return
    assert await guest_cart.resolve(request) == target
    assert await guest_cart.store_discount(pid, 1450, 1) == (145 if migrated and kind != "none" else 0)


async def test_344_down_refuses_while_a_discount_is_kept_and_then_drops_the_column(db):
    pid = await _purchase(db)
    assert _run(_UP)[0] == 0
    await db.execute(f"UPDATE {TABLE} SET store_discount_minor = 145 WHERE purchase_id = :i", {"i": pid})
    code, printed = _run(_DOWN)
    assert code != 0 and "344 down refused" in printed, printed
    assert await _shape(db) == BUILT
    await db.execute(f"UPDATE {TABLE} SET store_discount_minor = NULL WHERE purchase_id = :i", {"i": pid})
    code, printed = _run(_DOWN, options="-c default_transaction_isolation=serializable")
    assert code != 0 and "READ COMMITTED" in printed, printed
    code, printed = _run(_DOWN, options="-c search_path=")
    assert code == 0, printed
    assert await _shape(db) == (None, None)
    assert _run(_DOWN)[0] == 0
    await db.execute(f"DROP TABLE {TABLE}")
    assert _run(_DOWN)[0] == 0


async def test_344_survives_a_real_pg_dump_and_pg_restore(db):
    import asyncpg

    pid = await _purchase(db)
    assert _run(_UP)[0] == 0
    await db.execute(f"UPDATE {TABLE} SET store_discount_minor = 145 WHERE purchase_id = :i", {"i": pid})
    server = int((await db.fetch_one("SHOW server_version_num"))["server_version_num"]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    base, _, name = _url().rpartition("/")
    name, _, query = name.partition("?")
    query = f"?{query}" if query else ""
    dst = f"{name}_344dst"
    admin = await asyncpg.connect(f"{base}/postgres{query}")
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.execute(f'CREATE DATABASE "{dst}"')
        blob = subprocess.run([os.path.join(bin_dir, "pg_dump"), "-Fc", "--no-owner", "--no-privileges",
                               "-t", f"public.{TABLE}", f"{base}/{name}{query}"], capture_output=True, check=True).stdout
        done = subprocess.run([os.path.join(bin_dir, "pg_restore"), "--no-owner", "--no-privileges",
                               "-d", f"{base}/{dst}{query}"], input=blob, capture_output=True)
        conn = await asyncpg.connect(f"{base}/{dst}{query}")
        try:
            row = await conn.fetchrow(_SHAPE)
            assert (row["c"], row["k"]) == BUILT, done.stderr
            assert await conn.fetchval(f"SELECT store_discount_minor FROM public.{TABLE} WHERE purchase_id = $1", pid) == 145
        finally:
            await conn.close()
        assert _run(_UP, url=f"{base}/{dst}{query}")[0] == 0
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        await admin.close()
