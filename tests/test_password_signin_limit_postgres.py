"""Every test of tests/test_password_signin_limit.py on Postgres, and the limits under real concurrency.

Each concurrent caller runs in an EMPTY context, so on its own connection (see test_login_otp_guess_limit_postgres).
"""

from __future__ import annotations

import asyncio
import contextvars
import os

import asyncpg
import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")
_DB = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
if _IS_PG and not ("_test" in _DB or "test_" in _DB or "dialect_check" in _DB):
    pytest.skip(f"refusing to empty shop_login_otps in {_DB!r}: throwaway only", allow_module_level=True)

from test_password_signin_limit import *  # noqa: E402,F401,F403
from test_password_signin_limit import _clear, _db, _slots  # noqa: E402,F401
from test_password_signin_limit import (  # noqa: E402
    BUSY, IP, KNOWN, NO_PASSWORD, RIGHT, UNKNOWN, WRONG, database, failed, is_, limit, login, pc, rows, set_password, signin, staff,  # noqa: F401
)


async def _together(*coros):
    pids, gate = set(), asyncio.Event()

    async def one(coro):
        await gate.wait()
        async with database.connection():
            pids.add(await database.fetch_val("SELECT pg_backend_pid()"))
            await asyncio.sleep(0.02)
        return await coro

    tasks = [asyncio.create_task(one(c), context=contextvars.Context()) for c in coros]
    gate.set()
    results = await asyncio.gather(*tasks)
    assert len(pids) >= min(4, len(coros)), f"not concurrent: {len(pids)} backend(s)"
    return results


@pytest.fixture
def patient(monkeypatch):
    """Waits that outlast a loaded machine: these tests are about the counts, not the refusals for waiting."""
    monkeypatch.setattr(limit, "_LOCK_TIMEOUT_SQL", "SET LOCAL lock_timeout = '60s'")
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 120.0)


def test_the_lock_wait_is_one_second():
    assert limit._LOCK_TIMEOUT_SQL == "SET LOCAL lock_timeout = '1s'"


@pytest.mark.parametrize("email", [KNOWN, NO_PASSWORD, UNKNOWN])
async def test_sixty_wrong_passwords_at_once_are_compared_ten_times(client, checks, patient, email):
    got = await _together(*(login(client, email, f"{WRONG} {n}") for n in range(60)))
    assert sorted(r.status_code for r in got) == [401] * 10 + [429] * 50
    assert len(checks) == 10 and len(await rows()) == 10


@pytest.mark.parametrize("email", [KNOWN, UNKNOWN])
async def test_a_hundred_addresses_at_once_are_compared_forty_times(client, checks, patient, email):
    got = await _together(*(login(client, email, f"{WRONG} {n}", ip=f"192.0.2.{n}") for n in range(100)))
    assert sorted(r.status_code for r in got) == [401] * 40 + [429] * 60
    assert len(checks) == 40


async def test_a_hundred_current_passwords_at_once_are_compared_ten_times(client, checks, patient):
    got = await _together(*(set_password(client, f"{WRONG} {n}") for n in range(100)))
    assert sorted(r.status_code for r in got) == [401] * 10 + [429] * 90
    assert len(checks) == 10


async def test_wrong_and_right_at_once_never_pass_the_limit(client, checks, patient):
    """Successes leave the count as they finish, so more than ten may be compared; never more than ten WRONG ones."""
    jobs = [login(client, KNOWN, RIGHT if n % 4 == 0 else WRONG) for n in range(60)]
    got = await _together(*jobs)
    assert {r.status_code for r in got} <= {200, 401, 429}
    assert len([p for p, _ in checks if p == WRONG]) <= 10
    assert len(await rows()) == len([p for p, _ in checks if p == WRONG])


@pytest.mark.parametrize("level", ["read committed", "repeatable read", "serializable"])
@pytest.mark.parametrize("which,kind,expect", [
    ("pair", limit.Kind("password", "portal", 5, 40, 300, 2000), 5),
    ("account", limit.Kind("password", "portal", 10, 7, 300, 2000), 7),
    ("address", limit.Kind("password", "portal", 10, 40, 11, 2000), 11),
    ("total", limit.Kind("password", "portal", 10, 40, 300, 13), 13),
    ("account only", limit.Kind("pwset", "pwset", 10, 6), 6),
])
async def test_each_limit_holds_at_every_default_isolation(patient, level, which, kind, expect):
    async def one(n):
        async with database.connection():
            await database.execute(f"SET default_transaction_isolation = '{level}'")
            try:
                await limit.take_attempt(
                    kind, account=KNOWN if which.split()[0] in ("account", "pair") else f"b{n}@example.com",
                    address=IP if which in ("address", "pair") else f"192.0.2.{n}")
                return None
            except limit.TooManyAttempts as exc:
                return exc.limit

    got = await _together(*(one(n) for n in range(30)))
    assert got.count(None) == expect
    assert set(got) == {None, which.split()[0]}
    assert len(await rows(kind.channel)) == expect


@pytest.mark.parametrize("email", [KNOWN, UNKNOWN])
@pytest.mark.parametrize("what", ["account", "address", "all"])
async def test_a_lock_that_is_not_had_refuses_and_compares_nothing(client, checks, what, email):
    value = email if what == "account" else IP
    key = "signin:password:all" if what == "all" else f"signin:password:{what}:{limit.tag(limit.PASSWORD, what, value)}"
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", key)
            assert is_(await login(client, email, RIGHT), 503, BUSY)
    finally:
        await conn.close()
    assert checks == [] and await rows() == []


async def test_over_a_limit_nobody_waits_for_a_lock(client):
    await failed(10)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('signin:password:all', 0))")
            assert (await login(client)).status_code == 429
    finally:
        await conn.close()


async def test_the_locks_and_the_lock_timeout_end_with_the_transaction():
    async with database.connection():
        before = await database.fetch_val("SHOW lock_timeout")
        await limit.take_attempt(limit.PASSWORD, account=KNOWN, address=IP)
        assert await database.fetch_val("SHOW lock_timeout") == before
        assert await database.fetch_val(
            "SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()") == 0


async def test_the_attempt_is_committed_before_the_password_is_compared(client, monkeypatch):
    """Another session sees the row while bcrypt runs: a crash there leaves the attempt counted."""
    import threading

    running, go = threading.Event(), threading.Event()

    def slow(_p, _h):
        running.set()
        go.wait(20)
        return False

    monkeypatch.setattr(pc, "verify_password", slow)
    task = asyncio.create_task(login(client), context=contextvars.Context())
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await asyncio.get_running_loop().run_in_executor(None, running.wait, 20)
        assert await conn.fetchval("SELECT COUNT(*) FROM shop_login_otps WHERE channel = 'password'") == 1
        assert await conn.fetchval(
            "SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND state LIKE 'idle in transaction%'") == 0
    finally:
        go.set()
        await conn.close()
    assert (await task).status_code == 401


async def test_two_kinds_do_not_wait_for_each_other():
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('signin:password:all', 0))")
            assert await limit.take_attempt(limit.PASSWORD_SET, account=KNOWN, address=IP)
    finally:
        await conn.close()


@pytest.mark.parametrize("route", ["/api/auth/login", "/auth/signin"])
@pytest.mark.parametrize("email", ["merchant@example.com", UNKNOWN])
async def test_sixty_guesses_at_once_on_a_staff_route_are_five(staff, checks, patient, route, email):
    got = await _together(*(signin(staff, route, email, f"{WRONG} {n}") for n in range(60)))
    assert sorted(r.status_code for r in got) == [401] * 5 + [429] * 55
    assert len(await rows()) == 5


@pytest.mark.parametrize("email", ["merchant@example.com", UNKNOWN])
async def test_eighty_addresses_at_once_on_a_staff_route_are_forty(staff, checks, patient, email):
    got = await _together(*(signin(staff, "/auth/signin", email, f"{WRONG} {n}", ip=f"192.0.2.{n}") for n in range(80)))
    assert sorted(r.status_code for r in got) == [401] * 40 + [429] * 40


@pytest.mark.parametrize("which", ["pair", "account"])
async def test_both_sign_in_channels_share_one_account_under_concurrency(patient, which):
    """Shopper and portal attempts on one account at once: one lock, one count."""
    async def one(n):
        kind = limit.PASSWORD if n % 2 else limit.STAFF
        try:
            await limit.take_attempt(kind, account=KNOWN, address=IP if which == "pair" else f"192.0.2.{n}")
            return True
        except limit.TooManyAttempts:
            return False

    got = await _together(*(one(n) for n in range(60)))
    # pair: the portal stops at 5 and the shopper at 10 of the same count; account: 40 in all
    assert sum(got) == (10 if which == "pair" else 40)
    assert len(await rows()) == sum(got)


@pytest.mark.parametrize("held", ["account", "address"])
@pytest.mark.parametrize("kind", [limit.PASSWORD, limit.STAFF])
async def test_both_sign_in_channels_wait_for_the_same_account_and_address_lock(kind, held):
    """Whichever channel holds the account's or the address's lock, the other waits for it (and gives up after 1 s)."""
    value = KNOWN if held == "account" else IP
    key = f"signin:password:{held}:{limit.tag(limit.PASSWORD, held, value)}"
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", key)
            with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                await limit.take_attempt(kind, account=KNOWN, address=IP)
    finally:
        await conn.close()
    assert await rows() == []


async def test_each_channel_has_its_own_total_lock():
    """The totals are separate, so their locks are too: one lane's flood does not queue the other."""
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('signin:portal:all', 0))")
            assert await limit.take_attempt(limit.PASSWORD, account=KNOWN, address=IP)
            with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                await limit.take_attempt(limit.STAFF, account=UNKNOWN, address="192.0.2.99")
    finally:
        await conn.close()
