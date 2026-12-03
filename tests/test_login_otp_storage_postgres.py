"""Every test of tests/test_login_otp_storage.py on Postgres, and what only Postgres has.

    DATABASE_URL=postgresql://localhost:5432/pivota_login_otp_test pytest tests/test_login_otp_storage_postgres.py
"""

from __future__ import annotations

import asyncio
import os
import re

import asyncpg
import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")
_DB = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
if _IS_PG and not ("_test" in _DB or "test_" in _DB or "dialect_check" in _DB):
    pytest.skip(f"refusing to empty shop_login_otps in {_DB!r}: throwaway only", allow_module_level=True)

from test_login_otp_storage import *  # noqa: E402,F401,F403
from test_login_otp_storage import _backlog, _db  # noqa: E402,F401
from test_login_otp_storage import accounts, clear, database, ids, login_otp, purge, put, rows, tag  # noqa: E402


async def test_the_tag_fits_the_real_column():
    width = await database.fetch_val(
        "SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_name = 'shop_login_otps' AND column_name = 'otp_code'")
    assert width == 12
    await put(tag())
    assert (await rows())[0]["otp_code"] == tag()


async def _holding(row_id):
    """A second session holding the row's lock."""
    conn = await asyncpg.connect(DATABASE_URL)
    tx = conn.transaction()
    await tx.start()
    await conn.execute("SELECT 1 FROM shop_login_otps WHERE id = $1 FOR UPDATE", row_id)
    return conn, tx


async def test_the_purge_skips_a_locked_row_and_takes_it_next_time():
    held = await put(tag(), expired_minutes_ago=90)
    await put(tag(), expired_minutes_ago=80)
    conn, tx = await _holding(held)
    try:
        assert await purge.run_login_otp_purge() == {"deleted": 1, "batches": 1}
        assert await ids() == [held]
    finally:
        await tx.rollback()
        await conn.close()
    assert await purge.run_login_otp_purge() == {"deleted": 1, "batches": 1}


async def test_the_one_off_gives_up_on_a_locked_row_instead_of_waiting():
    old, _tagged = await _backlog()
    conn, tx = await _holding(old[0])
    try:
        with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
            await clear.run(apply=True, expect_rows=5, batch=200)
        assert len(await rows()) == 8  # the batch is one transaction
    finally:
        await tx.rollback()
        await conn.close()
    assert await clear.run(apply=True, expect_rows=5, batch=200) == 0


async def test_the_dry_run_cannot_write(monkeypatch):
    await _backlog()
    monkeypatch.setattr(clear, "_COUNT_SQL", f"WITH d AS ({clear._DELETE_SQL.replace(':limit', '500')}) "
                        "SELECT COUNT(*) AS not_tagged, COUNT(*) AS eligible FROM d")
    with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
        await clear.run(apply=False, expect_rows=None, batch=200)
    assert len(await rows()) == 8


async def test_the_lock_timeout_does_not_outlive_the_batch():
    await _backlog()
    async with database.connection():
        before = await database.fetch_val("SHOW lock_timeout")
        assert await clear._delete_batch(1) == 1
        assert await database.fetch_val("SHOW lock_timeout") == before


# --- the batch limit under every join the planner may pick --------------------------------------------------
#
# `id IN (SELECT ... LIMIT n FOR UPDATE)` deletes past n when the planner rescans the subquery per row (a nested
# loop). It picks that plan by the table's statistics, so a test that takes the plan it is given proves nothing.

_PLANS = {
    "as_planned": (),
    "nested_loop": ("enable_hashjoin", "enable_mergejoin", "enable_hashagg", "enable_material", "enable_sort"),
    "merge_join": ("enable_hashjoin", "enable_nestloop"),
    "hash_join": ("enable_mergejoin", "enable_nestloop"),
}


@pytest.fixture(params=sorted(_PLANS))
async def plan(request):
    """Every statement of the test on one connection, with the other joins switched off."""
    async with database.connection():
        for name in _PLANS[request.param]:
            await database.execute(f"SET {name} = off")
        yield request.param
        for name in _PLANS[request.param]:
            await database.execute(f"RESET {name}")


@pytest.mark.parametrize("sql", [clear._DELETE_SQL, accounts._DELETE_EXPIRED_LOGIN_OTPS_SQL], ids=["one_off", "purge"])
async def test_the_subquery_that_picks_the_rows_runs_once_under_any_plan(plan, sql):
    """An InitPlan runs once; joined, it may run per row. Says so whatever the planner prefers today."""
    values = {"tag": login_otp.TAG_LIKE, "age": 3600, "limit": 2}
    text = "\n".join(r[0] for r in await database.fetch_all("EXPLAIN (COSTS OFF) " + sql, values))
    assert "InitPlan" in text, text
    assert not re.search(r"Join|Nested Loop|SubPlan", text), text


async def test_the_one_off_never_passes_its_limit(plan):
    old, tagged = await _backlog()
    assert await clear._delete_batch(2) == 2
    assert await ids() == sorted(old[2:] + tagged)


async def test_the_purge_never_passes_its_limit(plan):
    made = [await put(tag(), expired_minutes_ago=200 - n) for n in range(5)]
    assert await accounts.delete_expired_login_otps(expired_seconds_ago=3600, limit=2) == 2
    assert await ids() == made[2:]


async def test_the_deletes_do_not_wait_for_a_locked_table():
    """A migration's lock on the table: both give up after 3 s instead of queueing every sign-in behind them."""
    assert accounts._LOGIN_OTP_PURGE_LOCK_TIMEOUT_SQL == "SET LOCAL lock_timeout = '3s'"
    await _backlog()
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("LOCK TABLE shop_login_otps IN ACCESS EXCLUSIVE MODE")
            for run in (accounts.delete_expired_login_otps(expired_seconds_ago=3600, limit=5), clear._delete_batch(5)):
                with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                    await asyncio.wait_for(run, 20)
    finally:
        await conn.close()


@pytest.mark.parametrize("run", [
    lambda: accounts.delete_expired_login_otps(expired_seconds_ago=3600, limit=5), lambda: clear._delete_batch(5)],
    ids=["purge", "one_off"])
async def test_a_deletes_lock_timeout_ends_with_its_transaction(run):
    async with database.connection():
        before = await database.fetch_val("SHOW lock_timeout")
        await run()
        assert await database.fetch_val("SHOW lock_timeout") == before


async def test_a_row_without_an_expiry_is_counted_apart(monkeypatch):
    """Prod's column may be nullable; here it is made so, inside a transaction that is rolled back."""
    await _backlog()
    transaction = await database.transaction()
    try:
        await database.execute("ALTER TABLE shop_login_otps ALTER COLUMN expires_at DROP NOT NULL")
        await database.execute("UPDATE shop_login_otps SET expires_at = NULL WHERE otp_code = '000003'")
        counts = {k: int(v) for k, v in dict((await database.fetch_one(clear._COUNT_SQL, clear._SCOPE))._mapping).items()}
    finally:
        await transaction.rollback()
    assert (counts["not_tagged"], counts["eligible"], counts["not_tagged_without_expiry"]) == (5, 4, 1)
