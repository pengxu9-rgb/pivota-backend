"""A password may be guessed ten times an hour per account, and nothing tells a known address from an unknown one.

services/signin_attempt_limit.py, password_login and set_password. tests/test_password_signin_limit_postgres.py runs
every test here on Postgres and adds the real concurrency.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient

import db.accounts as accounts
import routes.accounts_orders_api as api
import services.signin_attempt_limit as limit
import utils.password_check as pc
from db.accounts import shop_login_otps, shop_user_passwords, shop_users
from db.database import IS_POSTGRES, database, engine
from middleware.error_handler import request_validation_exception_handler

KNOWN, NO_PASSWORD, UNKNOWN = "known@example.com", "nopassword@example.com", "unknown@example.com"
RIGHT, WRONG = "correct horse battery", "incorrect horse battery"
IP, LB = "192.0.2.7", "198.51.100.1"
SECRET = "unit-test-signing-secret-0123456789abcdef"
FAST = bcrypt.hashpw(RIGHT.encode(), bcrypt.gensalt(4)).decode()      # cost 4: the suite makes hundreds of checks
FAST_DUMMY = bcrypt.hashpw(b"nobody has this", bcrypt.gensalt(4)).decode()
REAL_DUMMY = pc.DUMMY_HASH
REFUSED = {"detail": {"error": {"code": "INVALID_CREDENTIALS", "message": "Email or password is incorrect"}}}
LIMITED = {"detail": {"error": {"code": "RATE_LIMITED", "message": "Too many attempts. Please try again later."}}}
BUSY = {"detail": {"error": {"code": "TEMPORARY_UNAVAILABLE", "message": "Temporarily unavailable. Please retry shortly."}}}


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    for table in (shop_login_otps, shop_users, shop_user_passwords):
        table.create(engine, checkfirst=True)
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await _clear()
    for uid, email in (("u_known_pw", KNOWN), ("u_nopw_pw", NO_PASSWORD)):
        await database.execute(shop_users.insert().values(
            id=uid, email=email, email_normalized=email, primary_role="customer", is_guest=False))
    await database.execute(shop_user_passwords.insert().values(user_id="u_known_pw", password_hash=FAST))
    monkeypatch.setattr(limit, "require_jwt_secret", lambda: SECRET)
    monkeypatch.setattr(pc, "DUMMY_HASH", FAST_DUMMY)
    yield
    await _clear()
    if not was_connected and database.is_connected:
        await database.disconnect()


@pytest.fixture(autouse=True)
def _slots():
    pc._running.clear()
    pc._waiting.clear()
    yield
    assert pc._running == {} and not pc._waiting, "a slot was not given back"


async def _clear():
    await database.execute("DELETE FROM shop_login_otps")
    for table, column in (("shop_users", "id"), ("shop_user_passwords", "user_id")):
        await database.execute(f"DELETE FROM {table} WHERE {column} LIKE 'u!_%!_pw' ESCAPE '!'")
    for email in (KNOWN, NO_PASSWORD, UNKNOWN):  # whatever an interrupted run left, under any id
        await database.execute("DELETE FROM shop_users WHERE email_normalized = :e", {"e": email})


@pytest.fixture(autouse=True)
def after_sign_in(monkeypatch):
    """Everything after the password is accepted, stubbed; returns the password hashes handed on."""
    handed = []

    async def nothing(*_a, **_k):
        return None

    async def sync(_user, password_hash=None):
        handed.append(password_hash)

    async def session(user):
        assert "stored_password_hash" not in user
        return SimpleNamespace(dict=lambda: {"signed_in": user["email"]})

    monkeypatch.setattr(api, "_mark_email_verified_best_effort", nothing)
    monkeypatch.setattr(api, "sync_customer_auth_membership", sync)
    monkeypatch.setattr(api, "_build_user_session", session)
    return handed


@pytest.fixture
def checks(monkeypatch):
    """Every bcrypt made, as (password, hash)."""
    import routes.agent_account as agent
    import routes.auth as auth
    import routes.auth_routes as legacy

    made, real = [], pc.verify_password

    def recorded(p, h):
        made.append((p, h))
        return real(p, h)

    for module, name in ((pc, "verify_password"), (auth, "verify_password"), (legacy, "verify_bcrypt_password"),
                         (agent, "verify_password")):
        monkeypatch.setattr(module, name, recorded)
    return made


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(api.router)
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    app.dependency_overrides[api.get_accounts_principal] = lambda: SimpleNamespace(
        user_id="u_known_pw", amr="password", auth_time=None)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as c:
        yield c


async def login(client, email=KNOWN, password=WRONG, ip=IP, wrote="203.0.113.9"):
    return await client.post("/accounts/auth/password/login", json={"email": email, "password": password},
                             headers={"x-forwarded-for": f"{wrote}, {ip}, {LB}"})


async def set_password(client, current, new="another good password"):
    return await client.post("/accounts/auth/password/set", json={"new_password": new, "current_password": current},
                             headers={"x-forwarded-for": f"{IP}, {LB}"})


async def rows(channel="password"):
    """The rows of a counter: both sign-in channels, or the one named."""
    both = ("password", "portal") if channel == "password" else (channel, channel)
    return [dict(r._mapping) for r in await database.fetch_all(
        "SELECT * FROM shop_login_otps WHERE channel IN (:a, :b) ORDER BY id", {"a": both[0], "b": both[1]})]


async def failed(n, *, account=KNOWN, address=IP, minutes=0, kind=limit.PASSWORD):
    """`n` attempts counted `minutes` ago."""
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    for _ in range(n):
        await database.execute(shop_login_otps.insert().values(
            channel=kind.channel, email_normalized=limit.tag(kind, "account", account),
            ip_address=limit.tag(kind, "address", address), otp_code="habcdefghijk", created_at=at,
            expires_at=at + timedelta(minutes=10), attempt_count=1, max_attempts=1))


def is_(resp, status, body):
    assert (resp.status_code, resp.json()) == (status, body), resp.text
    assert "set-cookie" not in resp.headers
    return True


# --- limits -----------------------------------------------------------------------------------------------


def test_the_limits():
    assert limit.PASSWORD == limit.Kind("password", "portal", per_pair=10, per_account=40, per_address=300, total=2000)
    assert limit.PASSWORD_SET == limit.Kind("pwset", "pwset", per_pair=10, per_account=10, per_address=None, total=None)
    assert all(len(k.channel) <= shop_login_otps.c.channel.type.length for k in (limit.PASSWORD, limit.PASSWORD_SET))
    assert (pc.MAX_CHECKS, pc.MAX_CHECKS_PER_ADDRESS, pc.SLOT_WAIT_SECONDS) == (8, 4, 5.0)
    assert pc._pool._max_workers == 8
    assert limit.WINDOW_SECONDS == 3600
    for sql in (limit._FAILED_SQL, limit._FAILED_SQL_SQLITE, limit._TAKE_SQL, limit._TAKE_SQL_SQLITE):
        assert "3600 seconds" in sql


@pytest.mark.parametrize("email", [KNOWN, NO_PASSWORD, UNKNOWN])
async def test_ten_guesses_then_none_is_compared(client, checks, email):
    for _ in range(10):
        assert is_(await login(client, email), 401, REFUSED)
    for _ in range(5):
        assert is_(await login(client, email), 429, LIMITED)
    assert len(checks) == 10 and len(await rows()) == 10


async def test_after_ten_wrong_guesses_the_right_password_is_refused_too(client, checks):
    await failed(10)
    assert is_(await login(client, password=RIGHT), 429, LIMITED)
    assert checks == []


async def test_nine_wrong_guesses_and_the_right_password_signs_in(client):
    await failed(9)
    resp = await login(client, password=RIGHT)
    assert resp.status_code == 200 and resp.json() == {"signed_in": KNOWN}
    assert "acc_access_token" in resp.headers["set-cookie"]


async def test_a_success_uses_up_nothing(client, after_sign_in):
    for _ in range(15):
        assert (await login(client, password=RIGHT)).status_code == 200
    assert await rows() == []
    assert after_sign_in == [FAST] * 15


async def test_a_success_does_not_wipe_the_failures(client):
    await failed(7)
    assert (await login(client, password=RIGHT)).status_code == 200
    assert len(await rows()) == 7


async def test_the_case_of_the_email_is_one_account(client, checks):
    """Counted as what was typed, after the SAME normalisation as the lookup."""
    for n in range(10):
        assert is_(await login(client, ["known@example.com", "KNOWN@example.com", "Known@Example.com"][n % 3]), 401, REFUSED)
    assert is_(await login(client, "kNoWn@example.com", password=RIGHT), 429, LIMITED)


async def test_one_accounts_failures_do_not_touch_another(client):
    await failed(10)
    assert is_(await login(client, UNKNOWN), 401, REFUSED)


async def test_one_address_cannot_lock_an_account_for_another(client, checks):
    for _ in range(10):
        assert is_(await login(client, ip="192.0.2.66"), 401, REFUSED)
    assert is_(await login(client, ip="192.0.2.66", password=RIGHT), 429, LIMITED)
    assert (await login(client, password=RIGHT)).status_code == 200  # the owner, from their own address


@pytest.mark.parametrize("email", [KNOWN, NO_PASSWORD, UNKNOWN])
async def test_an_account_takes_forty_guesses_an_hour_from_however_many_addresses(client, checks, email):
    got = [(await login(client, email, ip=f"192.0.2.{n}")).status_code for n in range(6) for _ in range(10)]
    assert got == [401] * 40 + [429] * 20
    assert is_(await login(client, email, ip="192.0.2.99", password=RIGHT), 429, LIMITED)
    assert len(checks) == 40


@pytest.mark.parametrize("n,code", [(39, 401), (40, 429)])
async def test_the_account_limit_is_forty(client, n, code):
    for i in range(n):
        await failed(1, address=f"192.0.2.{i + 50}")
    assert (await login(client)).status_code == code


# --- the owner's way back -----------------------------------------------------------------------------------


async def test_clearing_frees_the_account_and_keeps_every_other_count(client):
    for n in range(8):
        await failed(5, address=f"192.0.2.{n + 50}")
    await failed(5, account=UNKNOWN)
    await failed(10, kind=limit.PASSWORD_SET)
    assert is_(await login(client, password=RIGHT), 429, LIMITED)
    assert is_(await set_password(client, WRONG), 429, LIMITED)
    await limit.clear_account(KNOWN)
    assert (await login(client, password=RIGHT)).status_code == 200
    assert (await set_password(client, WRONG)).status_code == 401
    stored = await rows()
    assert len(stored) == 45, "cleared, not deleted"
    theirs = [r for r in stored if r["email_normalized"] == limit.tag(limit.PASSWORD, "account", UNKNOWN)]
    assert [r["consumed_at"] for r in theirs] == [None] * 5


@pytest.mark.parametrize("which", ["address", "total"])
async def test_resetting_an_account_of_ones_own_washes_no_guess_away(client, monkeypatch, which):
    """Cleared rows go on counting for the address and over everyone."""
    monkeypatch.setattr(limit, "PASSWORD", limit.Kind("password", "portal", 99, 99, 6 if which == "address" else 99,
                                                      6 if which == "total" else 99))
    for n in range(6):
        await failed(1, account=KNOWN, address=IP if which == "address" else f"192.0.2.{n + 50}")
    await limit.clear_account(KNOWN)
    assert is_(await login(client, UNKNOWN), 429, LIMITED)


async def test_clearing_covers_both_sign_in_channels(staff):
    await failed(20, kind=limit.STAFF)
    await failed(20, address="192.0.2.50")
    with pytest.raises(limit.TooManyAttempts):
        await limit.take_attempt(limit.STAFF, account=KNOWN, address="192.0.2.77")
    await limit.clear_account(KNOWN)
    assert await limit.take_attempt(limit.STAFF, account=KNOWN, address="192.0.2.77")


@pytest.mark.parametrize("mine,other", [(limit.PASSWORD, limit.STAFF), (limit.STAFF, limit.PASSWORD)])
async def test_each_lane_has_a_total_of_its_own_and_shares_the_rest(mine, other):
    small = limit.Kind(mine.channel, mine.with_channel, 3, 3, 3, 3)
    for n in range(5):
        await failed(1, account=f"b{n}@example.com", address=f"192.0.2.{n + 50}", kind=other)
    assert await limit.take_attempt(small, account=KNOWN, address=IP)  # the other lane's five do not count in total
    await database.execute("DELETE FROM shop_login_otps")
    for n in range(3):
        await failed(1, account=f"b{n}@example.com", address=f"192.0.2.{n + 50}", kind=mine)
    with pytest.raises(limit.TooManyAttempts) as exc:
        await limit.take_attempt(small, account=KNOWN, address=IP)
    assert exc.value.limit == "total"
    for seeded, expect in ((dict(account=KNOWN), "pair"), (dict(account=KNOWN, address="192.0.2.50"), "account"),
                           (dict(account="b@example.com"), "address")):
        await database.execute("DELETE FROM shop_login_otps")
        await failed(3, kind=other, **seeded)
        tight = limit.Kind(mine.channel, mine.with_channel, 3 if expect == "pair" else 99, 3 if expect == "account" else 99,
                           3 if expect == "address" else 99, 99)
        with pytest.raises(limit.TooManyAttempts) as exc:
            await limit.take_attempt(tight, account=KNOWN, address=IP)
        assert exc.value.limit == expect


@pytest.mark.parametrize("channel", ["email", "pwset", "sms"])
async def test_rows_of_other_channels_count_for_nothing(channel):
    """Holding this very account's and address's tags, as no writer makes them."""
    at = datetime.now(timezone.utc)
    for _ in range(12):
        await database.execute(shop_login_otps.insert().values(
            channel=channel, email_normalized=limit.tag(limit.PASSWORD, "account", KNOWN), otp_code="habcdefghijk",
            ip_address=limit.tag(limit.PASSWORD, "address", IP), created_at=at, expires_at=at + timedelta(minutes=10),
            attempt_count=1, max_attempts=1))
    tiny = limit.Kind("password", "portal", 1, 1, 1, 1)
    v = _values(per_pair=1, per_account=1, per_address=1, most=1)
    assert len(await database.fetch_all(_sql("_TAKE_SQL"), v)) == 1
    await database.execute("DELETE FROM shop_login_otps WHERE channel = 'password'")
    assert await limit.take_attempt(tiny, account=KNOWN, address=IP)


async def test_clearing_twice_or_nothing_is_harmless():
    await limit.clear_account(UNKNOWN)
    await failed(2)
    await limit.clear_account(KNOWN)
    once = await rows()
    await limit.clear_account(KNOWN)
    assert await rows() == once


async def test_a_clear_that_fails_never_stops_the_owner(monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(database, "fetch_all", broken)
    await limit.clear_account(KNOWN)


async def test_signing_in_with_an_email_code_clears_the_account(client, monkeypatch):
    async def user(email, phone=None):
        return {"id": "u_known_pw", "email": email, "email_normalized": email, "primary_role": "customer"}

    monkeypatch.setattr(api, "create_or_get_shop_user", user)
    await failed(10)
    assert (await login(client, password=RIGHT)).status_code == 429
    await _code()
    wrong = await client.post("/accounts/auth/verify", json={"channel": "email", "email": KNOWN, "otp": "000000"})
    assert wrong.status_code == 400
    assert (await login(client, password=RIGHT)).status_code == 429, "a wrong code clears nothing"
    ok = await client.post("/accounts/auth/verify", json={"channel": "email", "email": "Known@example.com", "otp": "424242"})
    assert ok.status_code == 200
    assert (await login(client, password=RIGHT)).status_code == 200


@pytest.fixture
def resets(monkeypatch):
    """reset_password and forgot_password with their tables in memory; every statement they send is recorded."""
    import routes.auth as auth

    token = {"token": "t", "user_email": "Known@example.com", "portal": None, "used": False,
             "expires_at": datetime.utcnow() + timedelta(hours=1)}
    sent = []

    class Db:
        @staticmethod
        async def fetch_one(query, values=None):
            return token if "password_reset_tokens" in query and values.get("token") == "t" else None

        @staticmethod
        async def execute(query, values=None):
            sent.append(" ".join(str(query).split()))
            if "SET used = TRUE" in str(query):
                token["used"] = True

        fetch_val = fetch_all = staticmethod(lambda *_a, **_k: _none())

    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(auth, "database", Db)
    for name in ("_ensure_password_reset_tokens_table", "_safe_ensure_identity", "_fetch_active_employee_identity",
                 "_link_tenants_after_mailbox_proof"):
        monkeypatch.setattr(auth, name, _none)
    return token, sent


async def test_a_completed_reset_clears_the_account(client, resets):
    import routes.auth as auth

    await failed(10)
    assert (await login(client, password=RIGHT)).status_code == 429
    await auth.reset_password(auth.ResetPasswordRequest(token="t", new_password="Longenough1"))
    assert resets[0]["used"] is True
    assert (await login(client, password=RIGHT)).status_code == 200


@pytest.mark.parametrize("state", ["unknown", "used", "expired"])
async def test_a_refused_reset_clears_nothing(client, resets, state):
    import routes.auth as auth

    token, _sent = resets
    token["used"] = state == "used"
    if state == "expired":
        token["expires_at"] = datetime.utcnow() - timedelta(seconds=1)
    await failed(10)
    with pytest.raises(auth.HTTPException):
        await auth.reset_password(auth.ResetPasswordRequest(
            token="nope" if state == "unknown" else "t", new_password="Longenough1"))
    assert (await login(client, password=RIGHT)).status_code == 429


def test_only_a_completed_reset_and_a_code_sign_in_clear():
    """Read from the source: who calls clear_account, and after what."""
    import ast
    from pathlib import Path

    root, callers = Path(__file__).resolve().parents[1], {}
    for path in [*root.glob("routes/*.py"), *root.glob("services/*.py"), *root.glob("jobs/*.py"), root / "main.py"]:
        text = path.read_text("utf-8")
        if "clear_account" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name != "clear_account":
                body = ast.get_source_segment(text, node)
                if "clear_account(" in body:
                    callers[node.name] = body
    assert set(callers) == {"reset_password", "verify_login"}
    assert callers["reset_password"].index("SET used = TRUE") < callers["reset_password"].index("clear_account(")
    assert callers["verify_login"].index("consume_login_otp") < callers["verify_login"].index("clear_account(")


@pytest.mark.parametrize("n,code", [(299, 401), (300, 429)])
async def test_the_address_limit_is_the_one_the_load_balancer_saw(client, n, code):
    for i in range(n):
        await failed(1, account=f"b{i}@example.com")
    assert (await login(client, wrote="1.1.1.1")).status_code == code
    assert (await login(client, ip="192.0.2.99", wrote=IP)).status_code == 401


@pytest.mark.parametrize("n,code", [(1999, 401), (2000, 429)])
async def test_the_limit_over_everyone(client, monkeypatch, n, code):
    await database.execute_many(shop_login_otps.insert(), [dict(
        channel="password", email_normalized=f"pw:{i}", ip_address=f"pw:{i}", otp_code="habcdefghijk",
        created_at=datetime.now(timezone.utc), expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        attempt_count=1, max_attempts=1) for i in range(n)]) if not IS_POSTGRES else await database.execute(
        "INSERT INTO shop_login_otps (channel, email_normalized, ip_address, otp_code, created_at, expires_at, "
        "attempt_count, max_attempts) SELECT 'password', 'pw:' || g, 'pw:' || g, 'habcdefghijk', now(), "
        "now() + interval '10 minutes', 1, 1 FROM generate_series(1, CAST(:n AS int)) g", {"n": n})
    assert (await login(client)).status_code == code


@pytest.mark.parametrize("minutes,code", [(50, 429), (70, 401)])
@pytest.mark.parametrize("which", ["account", "address", "total"])
async def test_the_window_is_an_hour(client, monkeypatch, minutes, code, which):
    monkeypatch.setattr(limit, "PASSWORD", limit.Kind("password", "portal", 99 if which != "account" else 3, 3, 3, 3))
    for n in range(3):
        await failed(1, account=KNOWN if which == "account" else f"b{n}@example.com",
                     address=IP if which == "address" else f"192.0.2.{n + 50}", minutes=minutes)
    assert (await login(client)).status_code == code


async def test_a_refused_attempt_counts_nothing_so_a_lockout_ends(client):
    await failed(10, minutes=50)
    for _ in range(20):
        assert is_(await login(client), 429, LIMITED)
    assert len(await rows()) == 10


@pytest.mark.parametrize("which", ["account", "address", "total", None])
async def test_only_the_limit_over_everyone_writes_its_constant_line(client, monkeypatch, which):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    monkeypatch.setattr(limit, "PASSWORD", limit.Kind("password", "portal", 3, 3, 3 if which != "total" else 99, 3 if which == "total" else 99))
    for n in range(3 if which else 0):
        await failed(1, account=KNOWN if which == "account" else f"b{n}@example.com",
                     address=IP if which == "address" else f"192.0.2.{n + 50}")
    with root_as_in_prod(), capture_pivota_stdout() as out:
        resp = await login(client)
    assert resp.status_code == (429 if which else 401)
    lines = [line for line in pivota_lines(out) if "accounts_password_total_limit_refused" in line]
    assert len(lines) == (1 if which == "total" else 0)
    assert all(line.endswith("WARNING - accounts_password_total_limit_refused") for line in lines)


def _sql(name):
    return getattr(limit, name if IS_POSTGRES else name + "_SQLITE")


def _values(**over):
    return {"channel": "password", "with_channel": "portal", "account": limit.tag(limit.PASSWORD, "account", KNOWN),
            "address": limit.tag(limit.PASSWORD, "address", IP), "code": "habcdefghijk",
            "per_pair": 99, "per_account": 99, "per_address": 99, "most": 99, **over}


@pytest.mark.parametrize("over,limits_too", [
    (dict(per_pair=3), True), (dict(per_account=3), True), (dict(per_address=3), True), (dict(most=3), False)])
async def test_the_statement_counts_the_other_sign_in_channel_too_but_not_for_the_total(over, limits_too):
    await failed(3, kind=limit.STAFF)
    got = len(await database.fetch_all(_sql("_TAKE_SQL"), _values(**over)))
    assert got == (0 if limits_too else 1)


@pytest.mark.parametrize("over", [dict(per_pair=3), dict(per_account=3), dict(per_address=3), dict(most=3)])
async def test_the_statement_enforces_each_limit_by_itself(over):
    got = [len(await database.fetch_all(_sql("_TAKE_SQL"), _values(**over))) for _ in range(5)]
    assert got == [1, 1, 1, 0, 0]


@pytest.mark.parametrize("over,taken", [
    (dict(per_pair=3), 1), (dict(per_account=3), 1), (dict(per_address=3), 0), (dict(most=3), 0)])
async def test_cleared_rows_count_for_address_and_total_in_the_statement_and_in_the_look(over, taken):
    await failed(3)
    await limit.clear_account(KNOWN)
    assert len(await database.fetch_all(_sql("_TAKE_SQL"), _values(**over))) == taken
    await database.execute("DELETE FROM shop_login_otps WHERE consumed_at IS NULL")
    v = _values()
    sums = dict((await database.fetch_one(_sql("_FAILED_SQL"), {k: v[k] for k in ("channel", "with_channel", "account", "address")}))._mapping)
    assert {k: int(n) for k, n in sums.items()} == {"total": 3, "account": 0, "pair": 0, "address": 3}


async def test_a_row_lives_ten_minutes_like_a_code(client):
    """The job that deletes old codes goes by expires_at."""
    await login(client)
    row = await database.fetch_one(shop_login_otps.select())
    assert abs((row["expires_at"] - row["created_at"]) - timedelta(minutes=10)) < timedelta(seconds=2)


@pytest.mark.parametrize("kind,expect", [
    (limit.PASSWORD, ["account", "address", "all"]), (limit.STAFF, ["account", "address", "all"]),
    (limit.PASSWORD_SET, ["account"])])
async def test_the_locks_are_taken_in_one_order(monkeypatch, kind, expect):
    seen, real = [], limit._lock

    async def lock(k, what):
        seen.append(what.split(":")[0])
        await real(k, what)

    monkeypatch.setattr(limit, "_lock", lock)
    await limit.take_attempt(kind, account=KNOWN, address=IP)
    assert seen == expect


@pytest.mark.parametrize("answer", [True, False])
async def test_the_callers_own_comparison_is_the_one_used(answer):
    seen = []
    assert await pc.bcrypt_check("p", FAST, lambda p, h: seen.append((p, h)) or answer) is answer
    assert await pc.bcrypt_check("p", None, lambda p, h: True) is False
    assert seen == [("p", FAST)]


# --- nothing tells a known address from an unknown one ------------------------------------------------------


async def _trace(client, monkeypatch, email, password=WRONG):
    """What one sign-in did: statements (text), bcrypts, the answer."""
    seen = []
    for name in ("fetch_one", "fetch_all", "execute"):
        real = getattr(type(database), name)

        async def wrapped(*args, _real=real, _name=name, **kw):
            seen.append((_name, " ".join(str(args[0]).split())))
            return await _real(database, *args, **kw)

        monkeypatch.setattr(database, name, wrapped)
    made, real_check = [], pc.verify_password
    monkeypatch.setattr(pc, "verify_password", lambda p, h: made.append(p) or real_check(p, h))
    resp = await login(client, email, password)
    monkeypatch.undo()
    return seen, made, resp.status_code, resp.content, sorted(resp.headers.items())


@pytest.mark.parametrize("state", ["fresh", "account limit", "address limit", "total limit"])
async def test_known_without_password_and_unknown_do_the_same_and_answer_the_same(client, state):
    got = []
    for email in (KNOWN, NO_PASSWORD, UNKNOWN):
        await database.execute("DELETE FROM shop_login_otps")
        with pytest.MonkeyPatch.context() as m:
            m.setattr(limit, "require_jwt_secret", lambda: SECRET)
            m.setattr(pc, "DUMMY_HASH", FAST_DUMMY)
            m.setattr(limit, "PASSWORD", limit.Kind("password", "portal", 3, 3, 3 if state == "address limit" else 99,
                                                    3 if state == "total limit" else 99))
            if state == "account limit":
                await failed(3, account=email)
            elif state != "fresh":
                for n in range(3):
                    await failed(1, account=f"b{n}@example.com")
            with pytest.MonkeyPatch.context() as inner:
                got.append(await _trace(client, inner, email))
    assert got[0] == got[1] == got[2]
    statements, made, status_code, *_ = got[0]
    assert status_code == (401 if state == "fresh" else 429)
    assert len(made) == (1 if state == "fresh" else 0)
    assert len(statements) >= 1


async def test_the_lookup_is_one_statement_for_everyone(client):
    for email in (KNOWN, NO_PASSWORD, UNKNOWN):
        with pytest.MonkeyPatch.context() as m:
            m.setattr(limit, "require_jwt_secret", lambda: SECRET)
            m.setattr(pc, "DUMMY_HASH", FAST_DUMMY)
            statements, *_ = await _trace(client, m, email)
        assert len([s for _, s in statements if "shop_users" in s]) == 1


async def test_an_unknown_address_is_compared_with_a_real_hash_and_never_signs_in(client, checks):
    for email in (NO_PASSWORD, UNKNOWN):
        assert is_(await login(client, email, "nobody has this"), 401, REFUSED)  # the dummy's own password
    assert [h for _, h in checks] == [FAST_DUMMY] * 2


@pytest.mark.parametrize("stored", ["", None])
async def test_an_empty_stored_hash_is_no_password(checks, stored):
    async def lookup():
        return stored, "someone"

    assert await limit.check_password(limit.PASSWORD, account=KNOWN, address=IP, password="nobody has this", lookup=lookup) is None
    assert checks == [("nobody has this", FAST_DUMMY)]


def test_the_dummy_hash_costs_what_a_new_hash_costs():
    from utils.auth import hash_password

    cost = lambda h: h.split("$")[1:3]  # noqa: E731
    assert cost(REAL_DUMMY) == cost(hash_password("x")) == cost(bcrypt.gensalt().decode())
    assert len(REAL_DUMMY) == 60
    assert bcrypt.checkpw(b"x", REAL_DUMMY.encode()) is False  # a hash bcrypt works on, not one it refuses at once


@pytest.mark.parametrize("password,code", [
    ("x" * 72, 401), ("x" * 73, 400), ("é" * 36, 401), ("é" * 37, 400), ("x" * 7, 400), ("x" * 1025, 422), ("", 422),
    ("with\u0000nul byte", 401),
])
async def test_length_and_odd_bytes_answer_the_same_for_everyone(client, checks, password, code):
    """bcrypt reads 72 bytes: longer is refused before the account is looked at, for known and unknown alike."""
    got = [await login(client, email, password) for email in (KNOWN, NO_PASSWORD, UNKNOWN)]
    assert [r.status_code for r in got] == [code] * 3
    assert len({r.content for r in got}) == 1
    assert len(checks) == (3 if code == 401 else 0) == len(await rows())


BAD = '"\\ud800abcdefgh"'


@pytest.mark.parametrize("path,field,extra", [
    ("/api/auth/login", "password", {}), ("/auth/signin", "password", {}), ("/agent/account/login", "password", {}),
    ("/accounts/auth/password/login", "password", {}),
    ("/merchant/onboarding/register", "password", {"business_name": "b", "region": "US", "store_url": "https://b.example"}),
])
async def test_text_with_no_utf8_form_is_refused_before_anything_for_everyone(staff, checks, path, field, extra):
    """Same bytes for every kind of account, nothing counted, nothing looked up."""
    seen = set()
    for email in [*sorted(PEOPLE), KNOWN, NO_PASSWORD]:
        key = "contact_email" if "onboarding" in path else "email"
        fields = "".join(f',"{k}":"{v}"' for k, v in extra.items())
        resp = await staff.post(path, content=f'{{"{key}":"{email}","{field}":{BAD}{fields}}}',
                                headers={"content-type": "application/json", "x-forwarded-for": f"{IP}, {LB}"})
        seen.add((resp.status_code, resp.content))
    assert len(seen) == 1 and next(iter(seen))[0] in (400, 422), seen
    assert checks == [] and await rows() == []


@pytest.mark.parametrize("password,ok", [
    ("abc", True), ("", True), (None, True), ("é", True), ("\U0001f511", True), ("a\ud800", False), ("\udfff", False)])
def test_encodable(password, ok):
    assert pc.encodable(password) is ok
    assert pc.encodable("fine", password) is ok


async def test_set_and_change_password_refuse_it_too(client):
    import routes.auth as auth

    for field in ("current_password", "new_password"):
        other = "new_password" if field == "current_password" else "current_password"
        resp = await client.post("/accounts/auth/password/set", content=f'{{"{field}":{BAD},"{other}":"Another1good"}}',
                                 headers={"content-type": "application/json"})
        assert resp.status_code in (400, 422)
    with pytest.raises(auth.HTTPException) as exc:
        await auth.change_password_limited(
            SimpleNamespace(), auth.ChangePasswordRequest(current_password="\ud800x", new_password="Another1good"), {"email": KNOWN})
    assert exc.value.status_code == 400
    assert await rows("pwset") == []


# --- what is stored -----------------------------------------------------------------------------------------


async def test_the_row_holds_nothing_personal(client):
    await login(client, password=WRONG)
    (row,) = await rows()
    assert re.fullmatch(r"pw:[A-Za-z0-9_-]{22}", row["email_normalized"])
    assert re.fullmatch(r"pw:[A-Za-z0-9_-]{22}", row["ip_address"])
    assert re.fullmatch(r"h[A-Za-z0-9_-]{11}", row["otp_code"])
    for private in (KNOWN, IP, WRONG, "example.com"):
        assert not [v for v in row.values() if private in str(v)]
    assert (row["phone"], row["consumed_at"], row["attempt_count"], row["max_attempts"]) == (None, None, 1, 1)


async def test_the_tags_depend_on_value_use_channel_and_key(monkeypatch):
    tags = {limit.tag(limit.PASSWORD, "account", KNOWN), limit.tag(limit.PASSWORD, "account", UNKNOWN),
            limit.tag(limit.PASSWORD, "address", KNOWN), limit.tag(limit.PASSWORD_SET, "account", KNOWN)}
    assert limit.tag(limit.STAFF, "account", KNOWN) in tags  # one counter
    monkeypatch.setattr(limit, "require_jwt_secret", lambda: SECRET + "x")
    tags.add(limit.tag(limit.PASSWORD, "account", KNOWN))
    assert len(tags) == 5


async def test_rotating_the_secret_forgets_the_counts(client, monkeypatch):
    """Stated in the module: a rotation starts every count again."""
    await failed(10)
    assert is_(await login(client), 429, LIMITED)
    monkeypatch.setattr(limit, "require_jwt_secret", lambda: "another-unit-test-secret-0123456789abcdef")
    assert is_(await login(client), 401, REFUSED)


async def test_no_log_line_names_the_account(client, caplog):
    caplog.set_level("DEBUG")
    await failed(9)
    await login(client)
    await login(client)
    assert not [r for r in caplog.records for private in (KNOWN, WRONG, IP) if private in r.getMessage()
                and r.name.split(".")[0] not in ("httpx", "databases", "aiosqlite", "asyncio")]  # drivers at DEBUG, off in prod


# --- password rows and codes do not see each other ----------------------------------------------------------


async def _code(**kw):
    at = datetime.now(timezone.utc)
    return await database.execute(shop_login_otps.insert().values(
        channel="email", email_normalized=KNOWN, otp_code="424242", ip_address=IP, created_at=at,
        expires_at=at + timedelta(minutes=10), attempt_count=kw.get("attempts", 0), max_attempts=kw.get("most", 5)))


async def test_password_guesses_touch_no_code_and_no_code_limit(client):
    otp = await _code()
    await failed(10)
    await failed(10, kind=limit.PASSWORD_SET)
    # even rows holding the very email and address, as no writer makes them
    await database.execute(shop_login_otps.update().values(email_normalized=KNOWN, ip_address=IP).where(
        shop_login_otps.c.channel != "email"))
    assert await accounts.login_otp_email_guesses(KNOWN) == 0
    assert await accounts._login_otp_ip_guesses(IP) == 0
    assert (await accounts.take_login_otp_attempt(KNOWN))["id"] == otp
    assert await accounts.issue_login_otp(email_normalized=KNOWN, ip=IP, otp_code="1") is None


async def test_a_password_row_can_be_neither_taken_nor_used_as_a_code(client):
    await failed(1)
    (row,) = await rows()
    sql = accounts._TAKE_LOGIN_OTP_ATTEMPT_SQL if IS_POSTGRES else accounts._TAKE_LOGIN_OTP_ATTEMPT_SQL_SQLITE
    assert await database.fetch_all(sql, {"id": row["id"]}) == []
    assert await accounts.consume_login_otp(row["id"]) is False


async def test_codes_use_up_no_password_attempts(client):
    for _ in range(12):
        await _code(attempts=5)
    assert is_(await login(client), 401, REFUSED)


async def test_a_success_removes_only_its_own_row():
    await failed(2)
    otp = await _code()
    attempt = await limit.take_attempt(limit.PASSWORD, account=KNOWN, address=IP)
    await limit.attempt_succeeded(limit.PASSWORD, otp)            # a code's id
    await limit.attempt_succeeded(limit.PASSWORD_SET, attempt)    # the other channel
    assert len(await rows()) == 3
    await limit.attempt_succeeded(limit.PASSWORD, attempt)
    assert len(await rows()) == 2 and len(await rows("email")) == 1


# --- set_password -------------------------------------------------------------------------------------------


async def test_the_current_password_takes_ten_guesses(client, checks):
    for _ in range(10):
        resp = await set_password(client, WRONG)
        assert is_(resp, 401, {"detail": {"error": {"code": "INVALID_CREDENTIALS", "message": "Current password is incorrect"}}})
    assert is_(await set_password(client, WRONG), 429, LIMITED)
    assert is_(await set_password(client, RIGHT), 429, LIMITED)
    assert len(checks) == 10
    stored = await database.fetch_val("SELECT password_hash FROM shop_user_passwords WHERE user_id = 'u_known_pw'")
    assert stored == FAST


async def test_the_right_current_password_sets_the_new_one(client):
    await failed(9, kind=limit.PASSWORD_SET)
    assert (await set_password(client, RIGHT)).json() == {"status": "ok"}
    stored = await database.fetch_val("SELECT password_hash FROM shop_user_passwords WHERE user_id = 'u_known_pw'")
    assert bcrypt.checkpw(b"another good password", stored.encode())
    assert len(await rows("pwset")) == 9


async def test_sign_in_and_set_password_have_limits_of_their_own(client):
    await failed(10)
    assert (await set_password(client, WRONG)).status_code == 401
    await database.execute("DELETE FROM shop_login_otps")
    await failed(10, kind=limit.PASSWORD_SET)
    assert is_(await login(client), 401, REFUSED)


async def test_set_password_is_counted_under_the_account_only(client):
    for n in range(40):
        await failed(1, account=f"b{n}@example.com", kind=limit.PASSWORD_SET)
    assert (await set_password(client, WRONG)).status_code == 401
    (mine,) = [r for r in await rows("pwset") if r["email_normalized"] == limit.tag(limit.PASSWORD_SET, "account", KNOWN)]
    assert mine["attempt_count"] == 1


async def test_without_a_current_password_nothing_is_counted(client, checks):
    resp = await client.post("/accounts/auth/password/set", json={"new_password": "another good password"})
    assert resp.json()["detail"]["error"]["code"] == "CURRENT_PASSWORD_REQUIRED"
    assert checks == [] and await rows("pwset") == []


async def test_change_password_takes_ten_guesses_at_the_current_one(checks, monkeypatch):
    import routes.auth as auth

    class Db:
        fetch_all = staticmethod(lambda *_a: _rows())

    async def _rows():
        return [{"id": 1, "email": KNOWN, "password_hash": FAST, "role": "merchant"}]

    monkeypatch.setattr(auth, "database", Db)
    data = auth.ChangePasswordRequest(current_password=WRONG, new_password="Another1good")
    codes = []
    for _ in range(12):
        with pytest.raises(auth.HTTPException) as exc:
            await auth.change_password(data, {"email": KNOWN}, address=IP)
        codes.append((exc.value.status_code, exc.value.detail))
    assert codes == [(400, "Current password is incorrect")] * 10 + [(429, "Too many attempts. Please try again later.")] * 2
    assert len(checks) == 10 and len(await rows("pwset")) == 10
    # the same account key as the shopper's set_password
    assert {r["email_normalized"] for r in await rows("pwset")} == {limit.tag(limit.PASSWORD_SET, "account", KNOWN)}


# --- a database that fails refuses ----------------------------------------------------------------------------


@pytest.mark.parametrize("email", [KNOWN, UNKNOWN])
@pytest.mark.parametrize("name", ["_reached", "take_attempt", "_lock"])
async def test_an_attempt_that_cannot_be_counted_is_not_compared(client, checks, monkeypatch, name, email):
    async def broken(*_a, **_k):
        raise RuntimeError(f"secret detail {email}")

    monkeypatch.setattr(limit, name, broken)
    assert is_(await login(client, email, RIGHT), 503, BUSY)
    assert checks == []


async def test_a_lookup_that_fails_refuses_and_stays_counted(client, checks, monkeypatch):
    real = type(database).fetch_one

    async def broken(query, values=None):
        if "shop_users" in str(query):
            raise RuntimeError("database unavailable")
        return await real(database, query, values)

    monkeypatch.setattr(database, "fetch_one", broken)
    assert is_(await login(client, password=RIGHT), 503, BUSY)
    monkeypatch.undo()
    assert checks == []
    assert await database.fetch_val("SELECT COUNT(*) FROM shop_login_otps WHERE channel = 'password'") == 1


async def test_a_right_password_signs_in_even_if_its_row_cannot_be_removed(client, monkeypatch):
    async def broken(*_a):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(limit, "attempt_succeeded", broken)
    assert (await login(client, password=RIGHT)).status_code == 200
    assert len(await rows()) == 1


async def test_without_a_usable_key_nothing_is_compared(client, checks, monkeypatch):
    def refuse():
        raise RuntimeError("Refusing to sign or verify tokens")

    monkeypatch.setattr(limit, "require_jwt_secret", refuse)
    assert is_(await login(client, password=RIGHT), 503, BUSY)
    assert checks == []


# --- the routes staff sign in through -------------------------------------------------------------------------


STAFF_LINE = "auth_login_account_limit_reached"
PAIR_LINE = "auth_login_pair_limit_reached"
STAFF_LIMITED = {"detail": "Too many attempts. Please try again later."}
STAFF_BUSY = {"detail": "Temporarily unavailable. Please retry shortly."}
ROUTES = {"/api/auth/login": "Invalid email or password", "/auth/signin": "Invalid credentials",
          "/agent/account/login": "Invalid email or password"}
SHA = __import__("hashlib").sha256(f"{RIGHT}pivota_employee_salt_v1".encode()).hexdigest()
#: what each address is, in the stores the two routes read
PEOPLE = {
    "admin@example.com": dict(user=dict(id=1, role="admin", active=True)),
    "merchant@example.com": dict(user=dict(id=2, role="merchant", active=True)),
    "gone@example.com": dict(user=dict(id=3, role="merchant", active=False)),
    "nohash@example.com": dict(user=dict(id=4, role="merchant", active=True, password_hash=None)),
    "legacy@example.com": dict(employee=dict(employee_id="e1", role="employee")),
    "agent@example.com": dict(user=dict(id=5, role="agent", active=True)),
    UNKNOWN: {},
}


def claimed_store(url):
    return url


@pytest.fixture
async def staff(monkeypatch):
    """Both routes over HTTP, with users and employees in memory; the identity tables and the limit are real."""
    import db.auth_identity as identity
    import routes.agent_account as agent
    import routes.auth as auth
    import routes.auth_routes as legacy
    import routes.merchant_onboarding_routes as onboarding

    for table in (identity.auth_identities, identity.auth_credentials, identity.auth_memberships):
        table.create(engine, checkfirst=True)

    async def one(query, values):
        person = PEOPLE.get(str(values.get("email", "")).lower(), {})
        if "FROM employees" in query and "employee" in person:
            return dict(name="E", email=values["email"], password=SHA, status="active", permissions=None, **person["employee"])
        if "FROM users" in query and "user" in person:
            return {"email": values["email"], "password_hash": FAST, "full_name": "U", "merchant_id": "m1",
                    "created_at": None, **person["user"]}
        return None

    async def ready():
        return None

    monkeypatch.setattr(auth, "_auth_fetch_one", one)
    monkeypatch.setattr(auth, "_ensure_auth_database_ready", ready)

    async def execute(*_a):
        return None

    monkeypatch.setattr(auth, "_auth_execute", execute)
    async def none(*_a, **_k):
        return []

    monkeypatch.setattr(legacy, "database", SimpleNamespace(fetch_one=one))
    monkeypatch.setattr(agent, "database", SimpleNamespace(fetch_one=one, fetch_all=none, execute=none))
    monkeypatch.setattr(onboarding, "database", SimpleNamespace(fetch_one=one, fetch_all=none, execute=none))

    async def binding(email):
        person = PEOPLE.get(email, {})
        return {"email": email, "password_hash": FAST, "merchant_id": "m1", **person["user"]} if "user" in person else None

    async def nobody(*_a, **_k):
        return None

    async def claimed(*_a, **_k):
        raise onboarding.HTTPException(status_code=409, detail="past the password")

    monkeypatch.setattr(onboarding, "get_user_auth_binding", binding)
    monkeypatch.setattr(onboarding, "get_active_onboarding_by_email", nobody)
    monkeypatch.setattr(onboarding, "get_merchant_onboarding", nobody)
    monkeypatch.setattr(onboarding, "refuse_signup_at_claimed_address", claimed)
    monkeypatch.setattr(onboarding, "canonicalize_store_url", claimed_store)
    monkeypatch.setattr(auth.settings, "enable_internal_demo_fixtures", False)
    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(legacy.router)
    app.include_router(agent.router)
    app.include_router(onboarding.router)
    app.include_router(api.router)
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as c:
        yield c


async def signin(c, route, email, password=WRONG, ip=IP):
    return await c.post(route, json={"email": email, "password": password},
                        headers={"x-forwarded-for": f"203.0.113.9, {ip}, {LB}"})


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("email", sorted(PEOPLE))
async def test_five_guesses_for_any_address_real_or_not(staff, checks, route, email):
    got = [await signin(staff, route, email) for _ in range(8)]
    assert [r.status_code for r in got] == [401] * 5 + [429] * 3
    assert {r.content for r in got[:5]} == {f'{{"detail":"{ROUTES[route]}"}}'.encode()}
    assert all(r.json() == STAFF_LIMITED for r in got[5:])
    assert len(checks) == 5 * (2 if route == "/api/auth/login" else 1)


@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_every_address_costs_the_same_bcrypts_and_gets_the_same_bytes(staff, checks, route):
    seen = set()
    for email in sorted(PEOPLE):
        checks.clear()
        resp = await signin(staff, route, email)
        seen.add((resp.status_code, resp.content, len(checks)))
    assert len(seen) == 1, seen


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("email", ["merchant@example.com", "legacy@example.com"])
async def test_the_right_password_is_refused_once_the_account_is_locked(staff, route, email):
    await failed(5, account=email)
    assert (await signin(staff, route, email, RIGHT)).status_code == 429


@pytest.mark.parametrize("email", ["admin@example.com", "merchant@example.com", "legacy@example.com"])
async def test_a_right_password_on_the_legacy_route_signs_in_and_uses_up_nothing(staff, email):
    await failed(4, account=email)
    for _ in range(3):
        assert (await signin(staff, "/auth/signin", email, RIGHT)).status_code == 200
    assert len(await rows()) == 4


@pytest.mark.parametrize("email", ["gone@example.com"])
async def test_the_legacy_route_takes_the_attempt_back_before_a_403_too(staff, email):
    for _ in range(7):
        assert (await signin(staff, "/auth/signin", email, RIGHT)).status_code == 403
    assert await rows() == []


@pytest.mark.parametrize("email,portal,code", [
    ("gone@example.com", None, 403), ("merchant@example.com", "agent", 403), ("merchant@example.com", None, 200),
    ("admin@example.com", None, 200),
])
async def test_a_proven_password_uses_up_nothing_whatever_the_answer(staff, email, portal, code):
    """Deactivated, or no membership of that portal: the password was right, so it is no failed guess."""
    for _ in range(7):
        resp = await staff.post("/api/auth/login", json={"email": email, "password": RIGHT, "portal": portal},
                                headers={"x-forwarded-for": f"{IP}, {LB}"})
        assert resp.status_code == code, resp.text
    assert await rows() == []


@pytest.mark.parametrize("email", ["gone@example.com", "merchant@example.com", UNKNOWN])
async def test_a_wrong_password_never_answers_403(staff, email):
    """403 takes an attempt back: only a proven password gets one, whatever portal is asked for."""
    for portal in (None, "agent", "merchant", "employee"):
        resp = await staff.post("/api/auth/login", json={"email": email, "password": WRONG, "portal": portal},
                                headers={"x-forwarded-for": f"{IP}, {LB}"})
        assert resp.status_code == 401
    assert len(await rows()) == 4


async def test_one_counter_for_every_sign_in_route(staff):
    """An attempt on one route counts on all."""
    email, taken = "merchant@example.com", 0
    for n in range(40):
        route = ["/api/auth/login", "/auth/signin", "/accounts/auth/password/login", "/agent/account/login"][n % 4]
        taken += (await signin(staff, route, email)).status_code == 401
    assert taken == 10 and len(await rows()) == 10  # the staff routes stop at 5, the shopper route at 10, all told
    assert (await signin(staff, "/auth/signin", email, RIGHT)).status_code == 429


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("email", ["merchant@example.com", UNKNOWN])
async def test_a_lockout_writes_its_constant_line_once_for_anyone(staff, route, email):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    with root_as_in_prod(), capture_pivota_stdout() as out:
        for _ in range(9):
            await signin(staff, route, email)
    lines = [line.split("WARNING - ")[1] for line in pivota_lines(out) if "auth_login_" in line]
    assert lines == [PAIR_LINE]
    assert not [line for line in pivota_lines(out) for private in (email, IP) if private in line]


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("email", ["merchant@example.com", UNKNOWN])
async def test_the_whole_account_used_up_writes_its_own_line(staff, route, email):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    for n in range(39):
        await failed(1, account=email, address=f"192.0.2.{n + 50}")
    with root_as_in_prod(), capture_pivota_stdout() as out:
        for _ in range(4):
            await signin(staff, route, email)
    assert [line.split("WARNING - ")[1] for line in pivota_lines(out) if "auth_login_" in line] == [STAFF_LINE]


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("email", ["merchant@example.com", UNKNOWN])
async def test_one_address_locks_a_staff_account_for_itself_eight_lock_it_for_all(staff, route, email):
    for n in range(8):
        assert [(await signin(staff, route, email, ip=f"192.0.2.{n}")).status_code for _ in range(6)] == [401] * 5 + [429]
        if n < 7:
            assert (await signin(staff, "/auth/signin", email, RIGHT, ip="192.0.2.200")).status_code in (
                (200,) if email != UNKNOWN else (401,))
            await database.execute("DELETE FROM shop_login_otps WHERE ip_address = :a",
                                   {"a": limit.tag(limit.PASSWORD, "address", "192.0.2.200")})
    assert (await signin(staff, "/auth/signin", email, RIGHT, ip="192.0.2.200")).status_code == 429
    await limit.clear_account(email)
    assert (await signin(staff, "/auth/signin", email, RIGHT, ip="192.0.2.200")).status_code == (401 if email == UNKNOWN else 200)


async def test_the_shopper_route_writes_no_lockout_line(client):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    with root_as_in_prod(), capture_pivota_stdout() as out:
        for _ in range(12):
            await login(client)
    assert not [line for line in pivota_lines(out) if "auth_login_" in line]


@pytest.mark.parametrize("route", sorted(ROUTES))
async def test_the_limit_over_everyone_covers_the_staff_routes(staff, monkeypatch, route):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    monkeypatch.setattr(limit, "STAFF", limit.Kind("portal", "password", 5, 40, 300, 2, PAIR_LINE, STAFF_LINE))
    for n in range(2):
        await failed(1, account=f"b{n}@example.com", address=f"192.0.2.{n + 50}", kind=limit.STAFF)
    with root_as_in_prod(), capture_pivota_stdout() as out:
        resp = await signin(staff, route, UNKNOWN)
    assert (resp.status_code, resp.json()) == (429, STAFF_LIMITED)
    assert len([line for line in pivota_lines(out) if line.endswith("accounts_password_total_limit_refused")]) == 1


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("email", ["merchant@example.com", UNKNOWN])
async def test_staff_routes_refuse_when_an_attempt_cannot_be_counted(staff, checks, monkeypatch, route, email):
    async def broken(*_a, **_k):
        raise RuntimeError(f"secret detail {email}")

    monkeypatch.setattr(limit, "take_attempt", broken)
    resp = await signin(staff, route, email, RIGHT)
    assert (resp.status_code, resp.json()) == (503, STAFF_BUSY)
    assert checks == []


@pytest.mark.parametrize("route", [*sorted(ROUTES), "/merchant/onboarding/register"])
async def test_a_busy_process_answers_the_same_for_anyone(staff, checks, monkeypatch, route):
    """And never as if a password had been proven: a sign-up would then rewrite the account's password."""
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 0.1)
    gate = asyncio.Event()
    tasks = await _hold(IP, 5, gate)
    try:
        ask = (lambda email: register(staff, email, RIGHT)) if "onboarding" in route else (lambda email: signin(staff, route, email))
        got = [await ask(email) for email in ("merchant@example.com", UNKNOWN)] if "onboarding" not in route else \
            [await ask("merchant@example.com"), await ask("agent@example.com")]
        assert [(r.status_code, r.json()) for r in got] == [(503, STAFF_BUSY)] * 2
        assert await rows() == [] and checks == []
    finally:
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)


CASINGS = ["merchant@example.com", "MERCHANT@example.com", "Merchant@Example.com", "mErChAnT@EXAMPLE.COM", "merchanT@example.Com"]


@pytest.mark.parametrize("route", [*sorted(ROUTES), "/accounts/auth/password/login", "/merchant/onboarding/register"])
async def test_every_casing_of_an_address_is_one_account(staff, route):
    """A fresh counter per casing must be impossible: five casings, one after the other, on every route."""
    async def guess(email):
        if route == "/merchant/onboarding/register":
            return await register(staff, email, WRONG)
        return await signin(staff, route, email)

    for n in range(5):
        await guess(CASINGS[n])
    stored = await rows()
    assert len(stored) == 5
    assert {r["email_normalized"] for r in stored} == {limit.tag(limit.PASSWORD, "account", "merchant@example.com")}
    if route != "/accounts/auth/password/login":
        assert [(await guess(email)).status_code for email in CASINGS] == [429] * 5


@pytest.mark.parametrize("typed", [" merchant@example.com ", "MERCHANT@EXAMPLE.COM "])
async def test_the_legacy_route_counts_what_it_looks_up(staff, typed):
    await failed(5, account="merchant@example.com")
    assert (await signin(staff, "/auth/signin", typed)).status_code == 429


# --- merchant sign-up, where a password is compared on the way -----------------------------------------------------


async def register(c, email, password, ip=IP):
    return await c.post("/merchant/onboarding/register", json={
        "business_name": "b", "region": "US", "store_url": "https://b.example", "contact_email": email, "password": password,
    }, headers={"x-forwarded-for": f"{ip}, {LB}"})


async def test_a_sign_ups_comparison_is_counted_before_it_is_made(staff, monkeypatch):
    seen = []
    real = limit.take_attempt

    async def take(*a, **k):
        seen.append("counted")
        return await real(*a, **k)

    real_check = pc.verify_password
    monkeypatch.setattr(limit, "take_attempt", take)
    monkeypatch.setattr(pc, "verify_password", lambda p, h: seen.append("compared") or real_check(p, h))
    assert (await register(staff, "merchant@example.com", WRONG)).status_code == 409
    assert seen == ["counted", "compared"]


@pytest.mark.parametrize("email", ["merchant@example.com", "agent@example.com"])
async def test_a_wrong_password_at_sign_up_is_refused_for_each_kind_of_account(staff, email):
    resp = await register(staff, email, WRONG)
    assert resp.status_code == 409 and len(await rows()) == 1


async def test_a_sign_up_takes_five_guesses_and_shares_the_counter(staff):
    codes = [(await register(staff, "merchant@example.com", WRONG)).status_code for _ in range(7)]
    assert codes == [409] * 5 + [429] * 2
    assert (await signin(staff, "/api/auth/login", "merchant@example.com", RIGHT)).status_code == 429
    assert (await register(staff, "merchant@example.com", RIGHT)).status_code == 429


async def test_a_locked_account_is_not_compared_at_sign_up(staff, checks):
    await failed(5, account="merchant@example.com", kind=limit.STAFF)
    assert (await register(staff, "merchant@example.com", RIGHT)).status_code == 429
    assert checks == []


async def test_a_sign_up_that_compares_nothing_counts_nothing(staff, checks):
    for _ in range(8):
        assert (await register(staff, "brand-new@example.com", RIGHT)).json()["detail"] == "past the password"
    assert (await register(staff, "merchant@example.com", None)).status_code == 409
    assert await rows() == [] and checks == []


async def test_a_right_password_at_sign_up_uses_up_nothing(staff):
    await failed(4, account="merchant@example.com", kind=limit.STAFF)
    for _ in range(3):
        assert (await register(staff, "merchant@example.com", RIGHT)).status_code != 429
    assert len(await rows()) == 4


async def test_a_sign_up_refuses_when_the_attempt_cannot_be_counted(staff, checks, monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(limit, "take_attempt", broken)
    resp = await register(staff, "merchant@example.com", RIGHT)
    assert (resp.status_code, resp.json()) == (503, STAFF_BUSY) and checks == []


# --- an attempt is taken back only where a password was proven ------------------------------------------------------


@pytest.mark.parametrize("error", ["500", "403", "404", "409", "crash"])
@pytest.mark.parametrize("proved", [True, False])
async def test_only_a_proven_password_takes_an_attempt_back_whatever_else_happens(error, proved):
    import services.signin_guard as signin_guard
    from starlette.requests import Request

    async def sign_in(attempt):
        if proved:
            limit.proven(attempt)
        if error == "crash":
            raise RuntimeError("boom")
        raise signin_guard.HTTPException(status_code=int(error), detail="x")

    request = Request({"type": "http", "headers": [], "client": (IP, 1)})
    with pytest.raises(signin_guard.HTTPException):
        await signin_guard.sign_in_guarded(request, account=KNOWN, password="p", sign_in=sign_in)
    assert len(await rows()) == (0 if proved else 1)


@pytest.mark.parametrize("email", ["admin@example.com", "merchant@example.com", "gone@example.com"])
async def test_agent_login_says_agents_only_after_a_proven_password_only(staff, email):
    for _ in range(3):
        wrong = await signin(staff, "/agent/account/login", email, WRONG)
        assert (wrong.status_code, wrong.json()) == (401, {"detail": "Invalid email or password"})
    right = await signin(staff, "/agent/account/login", email, RIGHT)
    assert right.status_code == 403 and len(await rows()) == 3
    await failed(2, account=email, kind=limit.STAFF)
    locked = [await signin(staff, "/agent/account/login", email, p) for p in (RIGHT, WRONG)]
    assert [(r.status_code, r.json()) for r in locked] == [(429, STAFF_LIMITED)] * 2


async def test_self_registration_hashes_off_the_loop_and_only_so_many_at_once(monkeypatch):
    import routes.auth as auth
    from starlette.requests import Request

    async def none(*_a, **_k):
        return None

    monkeypatch.setattr(auth, "database", SimpleNamespace(fetch_one=none, fetch_val=none))
    for name in ("_email_claims_existing_tenant", "_safe_ensure_identity"):
        monkeypatch.setattr(auth, name, none)
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(auth, "hash_password", lambda p: pytest.fail("hashed on the event loop"))
    names = []
    monkeypatch.setattr(pc, "hash_password", lambda p: names.append(__import__("threading").current_thread().name) or FAST)
    request = Request({"type": "http", "headers": [(b"x-forwarded-for", f"{IP}, {LB}".encode())], "client": None})
    data = auth.RegisterRequest(email=UNKNOWN, password="Longenough1", role="merchant")
    assert (await auth.register(data, None, request)).success
    assert names and all(n.startswith("password-check") for n in names)
    gate = asyncio.Event()
    tasks = await _hold(IP, 4, gate)
    try:
        with pytest.raises(auth.HTTPException) as exc:
            await auth.register(data, None, request)
        assert exc.value.status_code == 503
    finally:
        gate.set()
        await asyncio.gather(*tasks)


def test_the_staff_limit():
    assert limit.STAFF == limit.Kind("portal", "password", 5, 40, 300, 2000, PAIR_LINE, STAFF_LINE)
    assert {limit.STAFF.channel, limit.STAFF.with_channel} == {limit.PASSWORD.channel, limit.PASSWORD.with_channel}


def test_the_routed_functions_are_the_limited_ones():
    import routes.agent_account as agent
    import routes.auth as auth
    import routes.auth_routes as legacy
    import routes.merchant_onboarding_routes as onboarding

    routed = {(r.path, m): r.endpoint.__name__ for x in (auth.router, legacy.router, api.router, agent.router, onboarding.router) for r in x.routes
              for m in getattr(r, "methods", ())}
    assert routed[("/api/auth/login", "POST")] == "login_limited"
    assert routed[("/auth/signin", "POST")] == "signin_limited"
    assert routed[("/agent/account/login", "POST")] == "login_agent_limited"
    assert routed[("/merchant/onboarding/register", "POST")] == "register_merchant_limited"
    assert routed[("/api/auth/change-password", "POST")] == "change_password_limited"
    assert routed[("/accounts/auth/password/login", "POST")] == "password_login"


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("which", ["pair", "account", "address"])
async def test_only_the_total_writes_the_total_line_on_the_staff_routes(staff, route, which):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    for n in range({"pair": 5, "account": 40, "address": 300}[which]):
        await failed(1, account=f"b{n}@example.com" if which == "address" else UNKNOWN,
                     address=f"192.0.2.{n + 50}" if which == "account" else IP)
    with root_as_in_prod(), capture_pivota_stdout() as out:
        assert (await signin(staff, route, UNKNOWN)).status_code == 429
    assert not [line for line in pivota_lines(out) if "total_limit" in line or "auth_login_" in line]


@pytest.mark.parametrize("status,password,ok", [
    ("active", RIGHT, True), ("active", WRONG, False), ("inactive", RIGHT, False), ("suspended", RIGHT, False)])
async def test_only_an_active_identity_is_signed_in_by_its_password(staff, checks, status, password, ok):
    import db.auth_identity as identity

    email = f"id-{status}@example.com"
    made = await identity.ensure_identity(email=email, full_name="I")
    await identity.upsert_credential_hash(identity_id=made["identity_id"], password_hash=FAST, source="test")
    await database.execute(identity.auth_identities.update().where(
        identity.auth_identities.c.identity_id == made["identity_id"]).values(status=status))
    checks.clear()
    try:
        got = await identity.verify_identity_password(email, password)
        assert (got is not None) is ok and len(checks) == 1
    finally:
        for table in (identity.auth_credentials, identity.auth_identities):
            await database.execute(table.delete().where(table.c.identity_id == made["identity_id"]))


async def test_an_identity_with_no_credential_costs_a_bcrypt_too(staff, checks):
    import db.auth_identity as identity

    for email in (UNKNOWN, "merchant@example.com"):
        checks.clear()
        assert await identity.verify_identity_password(email, WRONG) is None
        assert len(checks) == 1


# --- slots ----------------------------------------------------------------------------------------------------


async def _hold(address, n, gate):
    async def one():
        async with pc.password_slot(address):
            await gate.wait()

    tasks = [asyncio.create_task(one()) for _ in range(n)]
    await asyncio.sleep(0.05)
    return tasks


@pytest.mark.parametrize("email", [KNOWN, NO_PASSWORD, UNKNOWN])
async def test_one_address_can_hold_four_slots_and_never_starve_another(client, monkeypatch, email):
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 0.1)
    gate = asyncio.Event()
    tasks = await _hold(IP, 50, gate)
    try:
        assert pc._running == {IP: 4}
        assert is_(await login(client, email), 503, BUSY)                  # that address waits for itself
        assert is_(await login(client, email, ip="192.0.2.99"), 401, REFUSED)
        assert len(await rows()) == 1                                      # refused before it was counted
    finally:
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("email", [KNOWN, NO_PASSWORD, UNKNOWN])
async def test_eight_at_most_in_all(client, monkeypatch, email):
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 0.1)
    gate = asyncio.Event()
    tasks = [t for n in range(2) for t in await _hold(f"192.0.2.{n + 100}", 4, gate)]
    try:
        assert sum(pc._running.values()) == 8
        assert is_(await login(client, email), 503, BUSY)
    finally:
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert is_(await login(client, email), 401, REFUSED)


async def test_a_freed_slot_is_had_by_whoever_waits(client):
    gate = asyncio.Event()
    tasks = await _hold(IP, 4, gate)
    waiting = asyncio.create_task(login(client))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    gate.set()
    assert is_(await waiting, 401, REFUSED)
    await asyncio.gather(*tasks)


async def test_slots_are_handed_out_first_come_first_served():
    """A request that waits is not overtaken by one that came later, except by one whose address has room."""
    order, gate = [], asyncio.Event()
    tasks = [t for n in range(2) for t in await _hold(f"192.0.2.{n + 100}", 4, gate)]

    async def late(name, address):
        async with pc.password_slot(address):
            order.append(name)
            await asyncio.sleep(0.01)

    waiting = []
    for n in range(12):
        waiting.append(asyncio.create_task(late(n, f"192.0.2.{n}")))
        await asyncio.sleep(0)
    assert order == []
    gate.set()
    await asyncio.gather(*tasks, *waiting)
    assert order == list(range(12))


async def test_one_address_waiting_does_not_hold_up_the_next():
    gate, done = asyncio.Event(), []
    tasks = await _hold(IP, 4, gate)

    async def use(address):
        async with pc.password_slot(address):
            done.append(address)

    mine = [asyncio.create_task(use(IP)) for _ in range(3)]
    await asyncio.sleep(0)
    await asyncio.wait_for(use("192.0.2.99"), 1)
    assert done == ["192.0.2.99"]
    gate.set()
    await asyncio.gather(*tasks, *mine)


@pytest.mark.parametrize("when", ["waiting", "granted", "inside"])
async def test_a_request_cancelled_at_any_moment_gives_its_slot_back(when):
    gate = asyncio.Event()
    tasks = await _hold(IP, 4, gate) if when != "inside" else []

    async def use():
        async with pc.password_slot(IP):
            await asyncio.Event().wait()

    task = asyncio.create_task(use())
    await asyncio.sleep(0.02)
    if when == "granted":  # handed a slot in the same step it is cancelled in, before it could run
        gate.set()
        for t in tasks:
            t.cancel()
        while not any(a == IP and f.done() for a, f in [*pc._waiting]) and pc._running.get(IP, 0) > 1:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert pc._running == {} and not pc._waiting


async def test_those_who_time_out_leave_the_queue(monkeypatch):
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 0.05)
    gate = asyncio.Event()
    tasks = await _hold(IP, 4, gate)

    async def use():
        async with pc.password_slot(IP):
            return True

    got = await asyncio.gather(*(use() for _ in range(10)), return_exceptions=True)
    assert all(isinstance(g, pc.Busy) for g in got) and not pc._waiting and pc._running == {IP: 4}
    gate.set()
    await asyncio.gather(*tasks)
    assert await use()


async def test_the_limits_hold_under_churn(monkeypatch):
    """Hundreds of requests coming, waiting, timing out and being cancelled: never over 8, never over 4 for one address."""
    import random

    rnd, worst = random.Random(7), {"all": 0, "one": 0}
    monkeypatch.setattr(pc, "SLOT_WAIT_SECONDS", 0.02)

    async def use(address):
        async with pc.password_slot(address):
            worst["all"] = max(worst["all"], sum(pc._running.values()))
            worst["one"] = max(worst["one"], max(pc._running.values()))
            await asyncio.sleep(rnd.random() / 100)

    tasks = []
    for n in range(400):
        tasks.append(asyncio.create_task(use(f"192.0.2.{rnd.randrange(5)}")))
        if rnd.random() < 0.3:
            rnd.choice(tasks).cancel()
        if n % 7 == 0:
            await asyncio.sleep(rnd.random() / 200)
    await asyncio.gather(*tasks, return_exceptions=True)
    assert worst == {"all": 8, "one": 4}
    assert pc._running == {} and not pc._waiting


async def test_a_cancelled_request_gives_its_slot_back():
    started = asyncio.Event()

    async def stuck():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(limit.check_password(
        limit.PASSWORD, account=KNOWN, address=IP, password=WRONG, lookup=stuck))
    await started.wait()
    assert pc._running == {IP: 1}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pc._running == {}


async def test_bcrypt_does_not_run_on_the_event_loop(client, monkeypatch):
    import threading

    names = []
    monkeypatch.setattr(pc, "verify_password", lambda p, h: names.append(threading.current_thread().name) or False)
    monkeypatch.setattr(pc, "hash_password", lambda p: names.append(threading.current_thread().name) or FAST)
    await login(client)
    await pc.hash_in_thread("x")
    assert len(names) == 2 and all(n.startswith("password-check") for n in names)


# --- the admin reset of an employee's password -------------------------------------------------------------------


@pytest.mark.parametrize("body,code", [
    ({}, 422), ({"new_password": ""}, 422), ({"new_password": None}, 422), ({"new_password": "x" * 11}, 422),
    ({"new_password": "x" * 73}, 422), ({"new_password": "x" * 12}, 200), ({"new_password": "x" * 72}, 200)])
async def test_the_admin_reset_needs_a_password_that_was_chosen(monkeypatch, body, code):
    import routes.admin_reset_employee as reset

    sent = []

    async def one(*_a, **_k):
        return {"employee_id": "e1", "name": "E", "email": "e@example.com", "status": "active"}

    async def execute(query, values=None):
        sent.append(values)

    monkeypatch.setattr(reset, "database", SimpleNamespace(fetch_one=one, execute=execute))
    app = FastAPI()
    app.include_router(reset.router)
    app.dependency_overrides[reset.require_admin_or_key] = lambda: {"role": "admin"}
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as c:
        resp = await c.post("/admin/employees/reset-password", json={"email": "e@example.com", **body})
    assert resp.status_code == code
    assert len(sent) == (1 if code == 200 else 0)


def test_the_admin_reset_has_no_default_password():
    import routes.admin_reset_employee as reset

    assert reset.ResetPasswordRequest.model_fields["new_password"].is_required()
