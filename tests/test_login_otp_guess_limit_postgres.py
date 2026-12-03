"""Every test of tests/test_login_otp_guess_limit.py on Postgres, and the limits under real concurrency.

Each concurrent request runs in an EMPTY context: databases 0.7 keeps its connection in a ContextVar that child
tasks inherit, so plain gather() would send every request down one connection and prove nothing. `_together`
checks that several backends really took part.

    DATABASE_URL=postgresql://localhost:5432/pivota_x_test pytest tests/test_login_otp_guess_limit_postgres.py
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

from test_login_otp_guess_limit import *  # noqa: E402,F401,F403
from test_login_otp_guess_limit import _db  # noqa: E402,F401
from test_login_otp_guess_limit import (  # noqa: E402
    CODE, EMAIL, IP, WRONG, accounts, api, database, put, refused, row, start, verify,
)


async def _together(*coros):
    """Run every coroutine at once, each on its own connection."""
    pids = set()
    gate = asyncio.Event()

    async def one(coro):
        await gate.wait()
        pids.add(await database.fetch_val("SELECT pg_backend_pid()"))
        async with database.connection():
            pids.add(await database.fetch_val("SELECT pg_backend_pid()"))
            await asyncio.sleep(0.02)  # hold it, so the others must check out their own
        return await coro

    tasks = [asyncio.create_task(one(c), context=contextvars.Context()) for c in coros]
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert len(pids) >= min(4, len(coros)), f"not concurrent: {len(pids)} backend(s)"
    return results


@pytest.fixture
def patient(monkeypatch):
    """A wait that outlasts a loaded machine: these tests are about the counts, not the 1 s refusal."""
    monkeypatch.setattr(accounts, "_LOGIN_OTP_LOCK_TIMEOUT_SQL", "SET LOCAL lock_timeout = '60s'")


def test_the_lock_wait_is_one_second():
    assert accounts._LOGIN_OTP_LOCK_TIMEOUT_SQL == "SET LOCAL lock_timeout = '1s'"


async def test_a_hundred_wrong_guesses_at_once_compare_five_times(client, monkeypatch, patient):
    otp = await put()
    compared = []
    real = api.hmac.compare_digest
    monkeypatch.setattr(api, "hmac", type("H", (), {
        "compare_digest": staticmethod(lambda a, b: compared.append(b) or real(a, b))}))
    codes = [f"{n:06d}" for n in range(100)]
    assert all(refused(r) for r in await _together(*(verify(client, c) for c in codes)))
    assert len(compared) == 5
    assert (await row(otp))["attempt_count"] == 5


@pytest.mark.parametrize("n", [2, 5])
async def test_concurrent_right_codes_give_one_session(client, n, patient):
    await put()
    got = await _together(*(verify(client, CODE) for _ in range(n)))
    assert sorted(r.status_code for r in got) == [200] + [400] * (n - 1)
    assert sum("set-cookie" in r.headers for r in got) == 1


async def test_two_right_codes_that_both_passed_the_comparison_still_give_one_session(client, monkeypatch, patient):
    """Both are held between the comparison and the use: the use itself decides."""
    await put()
    real, waiting, both = api.consume_login_otp, [], asyncio.Event()

    async def held(otp_id):
        waiting.append(otp_id)
        if len(waiting) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 10)
        return await real(otp_id)

    monkeypatch.setattr(api, "consume_login_otp", held)
    got = await _together(verify(client, CODE), verify(client, CODE))
    assert len(waiting) == 2
    assert sorted(r.status_code for r in got) == [200, 400]


async def test_wrong_guesses_racing_the_right_code_never_bring_it_back(client, patient):
    for _ in range(10):
        await database.execute("DELETE FROM shop_login_otps")
        otp = await put()
        got = await _together(verify(client, CODE), *(verify(client, WRONG) for _ in range(4)))
        assert sorted(r.status_code for r in got) == [200, 400, 400, 400, 400]
        assert (await row(otp))["consumed_at"] is not None
        assert refused(await verify(client, CODE))


async def test_the_email_limit_holds_while_new_codes_keep_coming(monkeypatch, patient):
    """Guesses and new codes at the same time: the email's limit is exact."""
    await put(age=1, attempts=12, max_attempts=50)

    async def guess():
        return await accounts.take_login_otp_attempt(EMAIL) is not None

    async def renew():
        await put(max_attempts=50)
        return False

    await put(max_attempts=50)
    got = await _together(*(renew() if n % 6 == 0 else guess() for n in range(60)))
    assert sum(got) == 8
    assert await accounts.login_otp_email_guesses(EMAIL) == 20


async def test_the_ip_limit_holds_across_emails(monkeypatch, patient):
    monkeypatch.setattr(accounts, "LOGIN_OTP_GUESSES_PER_IP", 17)
    for n in range(40):
        await put(email=f"b{n}@example.com")

    async def guess(n):
        return await accounts.take_login_otp_attempt(f"b{n}@example.com") is not None

    assert sum(await _together(*(guess(n) for n in range(40)))) == 17


async def test_different_emails_do_not_wait_for_each_other():
    """Only the same email or the same address queues."""
    await put()
    await put(email="free@example.com", ip="192.0.2.50")
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:email:{EMAIL}")
            assert await accounts.take_login_otp_attempt("free@example.com") is not None
    finally:
        await conn.close()


@pytest.mark.parametrize("key", [f"email:{EMAIL}", f"ip:{IP}"])
async def test_a_lock_that_is_not_had_refuses_the_sign_in_and_takes_no_attempt(client, key):
    otp = await put()
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:{key}")
            resp = await verify(client, CODE)
    finally:
        await conn.close()
    assert resp.status_code == 503 and "set-cookie" not in resp.headers
    assert (await row(otp))["attempt_count"] == 0
    assert (await verify(client, CODE)).status_code == 200


async def test_a_code_out_of_attempts_is_refused_without_waiting_for_the_lock(client):
    await put(attempts=5)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:email:{EMAIL}")
            assert refused(await verify(client, CODE))
    finally:
        await conn.close()


async def test_the_statement_itself_stops_at_the_limit_without_the_lock():
    """The limit does not rest on the advisory lock: the UPDATE alone never counts past max_attempts."""
    otp = await put()

    async def bare():
        return len(await database.fetch_all(accounts._TAKE_LOGIN_OTP_ATTEMPT_SQL, {"id": otp}))

    assert sum(await _together(*(bare() for _ in range(40)))) == 5
    assert (await row(otp))["attempt_count"] == 5


async def test_a_code_that_expires_while_the_request_waits_is_refused(client):
    """clock_timestamp(), not now(): now() is the start of the transaction, before the wait."""
    otp = await put()
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:email:{EMAIL}")
        await database.execute("UPDATE shop_login_otps SET expires_at = clock_timestamp() + interval '300 ms' WHERE id = :i",
                               {"i": otp})
        waiting = asyncio.create_task(verify(client, CODE), context=contextvars.Context())
        await asyncio.sleep(0.6)
        await tx.rollback()
        assert refused(await waiting)
        assert (await row(otp))["attempt_count"] == 0  # no attempt taken, not merely no session
    finally:
        await conn.close()


async def test_a_request_that_waited_guesses_the_code_that_is_newest_now(client):
    """A new code sent during the wait replaces the old one for that request too."""
    old = await put("111111")
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        tx = conn.transaction()
        await tx.start()
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:email:{EMAIL}")
        waiting = asyncio.create_task(verify(client, "111111"), context=contextvars.Context())
        for _ in range(200):  # until it has had its first look and waits
            if await conn.fetchval("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("the request never waited")
        new = await put("222222")
        await tx.rollback()
        assert refused(await waiting)
    finally:
        await conn.close()
    assert [(await row(i))["attempt_count"] for i in (old, new)] == [0, 1]


async def test_the_locks_end_with_the_transaction():
    """Not with the connection: a pooled connection goes on to serve someone else."""
    await put()
    async with database.connection():
        assert await accounts.take_login_otp_attempt(EMAIL) is not None
        assert await database.fetch_val(
            "SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()") == 0


async def test_the_email_limit_is_as_exact_for_codes_without_an_address(patient):
    """No address, no second lock and no look after it: the look under the email's lock is the only one."""
    await put(ip=None, age=1, attempts=12, max_attempts=50)
    await put(ip=None, max_attempts=50)

    async def guess():
        return await accounts.take_login_otp_attempt(EMAIL) is not None

    assert sum(await _together(*(guess() for _ in range(40)))) == 8
    assert await accounts.login_otp_email_guesses(EMAIL) == 20


async def test_the_statement_reads_the_clock_not_the_start_of_its_transaction():
    otp = await put()
    async with database.transaction():
        await database.execute(
            "UPDATE shop_login_otps SET expires_at = clock_timestamp() + interval '200 ms' WHERE id = :i", {"i": otp})
        await asyncio.sleep(0.4)
        assert await database.fetch_all(accounts._TAKE_LOGIN_OTP_ATTEMPT_SQL, {"id": otp}) == []
        assert await accounts.consume_login_otp(otp) is False


async def test_a_take_that_took_nothing_hands_out_no_code(monkeypatch):
    """Whatever the looks before it said, without a row from the UPDATE there is nothing to compare with."""
    otp = await put(attempts=5)

    async def says_open(_email):
        return {"id": otp, "ip_address": None, "open": True}

    monkeypatch.setattr(accounts, "_login_otp_guessable", says_open)
    assert await accounts.take_login_otp_attempt(EMAIL) is None


async def test_the_lock_timeout_ends_with_the_transaction():
    async with database.connection():
        before = await database.fetch_val("SHOW lock_timeout")
        await put()
        assert await accounts.take_login_otp_attempt(EMAIL) is not None
        assert await database.fetch_val("SHOW lock_timeout") == before


async def test_concurrent_start_and_verify_do_not_deadlock(client, mailed, patient):
    await put()
    got = await _together(*(start(client, ip=f"192.0.2.{n}") if n % 3 == 0 else verify(client, WRONG) for n in range(15)))
    assert {r.status_code for r in got} <= {200, 400, 429}


@pytest.mark.parametrize("make", [dict(age=30), dict(attempts=20, max_attempts=50), dict(ip="192.0.2.50")],
                         ids=["expired", "email_over", "address_over"])
async def test_hammering_a_code_that_cannot_be_used_waits_for_nobody(client, make):
    """Someone else holds the locks: every request is answered, none waits, no connection is pinned."""
    await put(email="o@example.com", ip="192.0.2.50", attempts=300, max_attempts=900)
    await put(**make)
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            for key in (f"email:{EMAIL}", f"ip:{IP}", "ip:192.0.2.50"):
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:{key}")
            assert all(refused(r) for r in await _together(*(verify(client, CODE) for _ in range(60))))
    finally:
        await conn.close()


async def test_issue_and_take_for_one_email_and_one_address_never_deadlock(monkeypatch, patient):
    for name in ("SENDS_PER_EMAIL_MINUTE", "SENDS_PER_EMAIL_HOUR", "SENDS_PER_IP_MINUTE", "SENDS_PER_IP_HOUR",
                 "GUESSES_PER_EMAIL", "GUESSES_PER_IP"):
        monkeypatch.setattr(accounts, f"LOGIN_OTP_{name}", 10**6)
    await put(max_attempts=10**6)
    got = await _together(*(accounts.issue_login_otp(email_normalized=EMAIL, ip=IP, otp_code=CODE) if n % 2
                            else accounts.take_login_otp_attempt(EMAIL) for n in range(40)))
    assert got[1::2] == [None] * 20  # every issue succeeded; a deadlock or a lock time-out would have raised
    # A take may find the newest code, issued a moment ago by another call, already out of its five attempts.
    ids = [g["id"] for g in got[::2] if g]
    assert ids
    for otp in set(ids):
        assert ids.count(otp) <= (await row(otp))["max_attempts"]


# --- sends under real concurrency ---------------------------------------------------------------------------


async def _sent(**kw):
    return await accounts.issue_login_otp(otp_code=CODE, **kw)


@pytest.mark.parametrize("limit,kwargs,allowed", [
    ("email", lambda n: dict(email_normalized=EMAIL, ip=f"192.0.2.{n}"), 6),
    ("ip", lambda n: dict(email_normalized=f"b{n}@example.com", ip=IP), 21),
    ("total", lambda n: dict(email_normalized=f"b{n}@example.com", ip=f"192.0.2.{n}"), 13),
])
async def test_the_send_limits_hold_when_all_ask_at_once(monkeypatch, patient, limit, kwargs, allowed):
    monkeypatch.setattr(accounts, "LOGIN_OTP_SENDS_TOTAL_HOUR", 13 if limit == "total" else 300)
    got = await _together(*(_sent(**kwargs(n)) for n in range(40)))
    assert got.count(None) == allowed
    assert set(got) == {None, limit}
    assert await database.fetch_val("SELECT COUNT(*) FROM shop_login_otps") == allowed


async def test_forty_invented_first_entries_do_not_get_forty_codes(client, mailed, patient):
    """The address limit is keyed on the load balancer's entry, for concurrent sends too."""
    got = await _together(*(start(client, email=f"b{n}@example.com", wrote=f"10.9.{n}.1") for n in range(40)))
    assert sorted(r.status_code for r in got) == [200] * 21 + [429] * 19
    assert len(mailed) == 21


@pytest.mark.parametrize("key", [f"email:{EMAIL}", f"ip:{IP}", "all"])
async def test_a_send_that_cannot_get_a_lock_is_refused_and_stores_nothing(client, mailed, key):
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"login_otp:{key}")
            assert (await start(client)).status_code == 503
    finally:
        await conn.close()
    assert mailed == [] and await database.fetch_val("SELECT COUNT(*) FROM shop_login_otps") == 0


async def test_a_send_over_its_limit_is_refused_without_waiting_for_a_lock(client, mailed):
    for _ in range(10):
        await put(age=30, ip="x")
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('login_otp:all', 0))")
            assert (await start(client)).status_code == 429
    finally:
        await conn.close()


async def test_the_send_locks_end_with_the_transaction():
    async with database.connection():
        assert await _sent(email_normalized=EMAIL, ip=IP) is None
        assert await database.fetch_val(
            "SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()") == 0


# --- isolation ----------------------------------------------------------------------------------------------
#
# Each request runs on a connection whose DEFAULT is the level under test, as a role or database default would set it.


@pytest.mark.parametrize("level", ["read committed", "repeatable read", "serializable"])
@pytest.mark.parametrize("what", ["email guesses", "ip guesses", "email sends", "total sends"])
async def test_the_limits_hold_whatever_isolation_the_connection_defaults_to(monkeypatch, patient, level, what):
    monkeypatch.setattr(accounts, "LOGIN_OTP_SENDS_TOTAL_HOUR", 9 if what == "total sends" else 300)
    monkeypatch.setattr(accounts, "LOGIN_OTP_GUESSES_PER_IP", 11 if what == "ip guesses" else 300)
    if what == "email guesses":
        await put(age=1, attempts=12, max_attempts=50)
        await put(max_attempts=50)
    for n in range(30 if what == "ip guesses" else 0):
        await put(email=f"b{n}@example.com")

    async def one(n):
        async with database.connection():
            await database.execute(f"SET default_transaction_isolation = '{level}'")
            if what == "email guesses":
                return await accounts.take_login_otp_attempt(EMAIL) is not None
            if what == "ip guesses":
                return await accounts.take_login_otp_attempt(f"b{n}@example.com") is not None
            email = EMAIL if what == "email sends" else f"b{n}@example.com"
            return await accounts.issue_login_otp(email_normalized=email, ip=f"192.0.2.{n}", otp_code=CODE) is None

    got = await _together(*(one(n) for n in range(30)))
    assert sum(got) == {"email guesses": 8, "ip guesses": 11, "email sends": 6, "total sends": 9}[what]


async def test_the_isolation_is_set_before_anything_is_read(monkeypatch):
    """SET TRANSACTION after a read is an error in Postgres, so this is also what makes the two calls work at all."""
    await put()
    async with database.connection():
        await database.execute("SET default_transaction_isolation = 'serializable'")
        seen = []
        real = accounts._login_otp_lock

        async def lock(key):
            seen.append(await database.fetch_val("SHOW transaction_isolation"))
            await real(key)

        monkeypatch.setattr(accounts, "_login_otp_lock", lock)
        assert await accounts.take_login_otp_attempt(EMAIL) is not None
        assert await accounts.issue_login_otp(email_normalized="n@example.com", ip=IP, otp_code=CODE) is None
        assert len(seen) == 5 and set(seen) == {"read committed"}
