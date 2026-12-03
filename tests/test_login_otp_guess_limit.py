"""An email login code may be guessed five times, an email twenty times an hour, and a code signs in once.

db/accounts.take_login_otp_attempt / consume_login_otp and start_login / verify_login.
tests/test_login_otp_guess_limit_postgres.py runs every test here on Postgres and adds the real concurrency.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient

import db.accounts as accounts
import routes.accounts_orders_api as api
from db.accounts import shop_login_otps
from db.database import IS_POSTGRES, database, engine
from middleware.error_handler import request_validation_exception_handler
from utils import login_otp
from utils.edge_client_ip import edge_client_ip

EMAIL = "buyer@example.com"
OTHER = "other@example.com"
IP = "192.0.2.7"
CODE, WRONG = "424242", "424243"
REFUSED = {"detail": {"error": {"code": "INVALID_OTP", "message": "Invalid or expired verification code"}}}


@pytest.fixture(autouse=True)
async def _db():
    shop_login_otps.create(engine, checkfirst=True)
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await database.execute("DELETE FROM shop_login_otps")
    yield
    await database.execute("DELETE FROM shop_login_otps")
    if not was_connected and database.is_connected:
        await database.disconnect()


@pytest.fixture(autouse=True)
def mailed(monkeypatch):
    """The codes emailed. Everything after the code is accepted is stubbed."""
    sent = []
    monkeypatch.setattr(api, "_send_login_otp_email",
                        lambda email, code: sent.append(code) or SimpleNamespace(ok=True))

    async def user(email, phone=None):
        return {"id": "u_test", "email": email, "email_normalized": email, "primary_role": "customer"}

    async def nothing(*_a, **_k):
        return None

    async def session(_user):
        return SimpleNamespace(dict=lambda: {"signed_in": True})

    monkeypatch.setattr(api, "create_or_get_shop_user", user)
    monkeypatch.setattr(api, "_mark_email_verified_best_effort", nothing)
    monkeypatch.setattr(api, "sync_customer_auth_membership", nothing)
    monkeypatch.setattr(api, "_build_user_session", session)
    monkeypatch.setattr(api.settings, "dev_mode", False)
    return sent


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(api.router)
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)  # as main does
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as c:
        yield c


def now():
    return datetime.now(timezone.utc)


async def put(code=CODE, *, email=EMAIL, ip=IP, age=0.0, attempts=0, consumed=False, max_attempts=5, channel="email"):
    """A code issued `age` minutes ago; returns its id."""
    created = now() - timedelta(minutes=age)
    return await database.execute(shop_login_otps.insert().values(
        channel=channel, email_normalized=email, phone=None, otp_code=code, ip_address=ip, created_at=created,
        expires_at=created + timedelta(minutes=10), consumed_at=created if consumed else None,
        attempt_count=attempts, max_attempts=max_attempts))


async def row(otp_id):
    return dict((await database.fetch_one("SELECT * FROM shop_login_otps WHERE id = :i", {"i": otp_id}))._mapping)


async def verify(client, otp, email=EMAIL):
    return await client.post("/accounts/auth/verify", json={"channel": "email", "email": email, "otp": otp})


LB = "198.51.100.1"


async def start(client, email=EMAIL, ip=IP, wrote="203.0.113.9"):
    """As it arrives: earlier entries, then the two our load balancer appends."""
    chain = ", ".join(p for p in (wrote, ip, LB) if p)
    return await client.post("/accounts/auth/login", json={"channel": "email", "email": email},
                             headers={"x-forwarded-for": chain})


def refused(resp):
    assert (resp.status_code, resp.json()) == (400, REFUSED), resp.text
    assert "set-cookie" not in resp.headers
    return True


def test_the_limits():
    assert accounts.LOGIN_OTP_TTL_SECONDS == 600
    assert accounts.LOGIN_OTP_GUESS_WINDOW_SECONDS == 4200
    assert accounts.LOGIN_OTP_GUESSES_PER_EMAIL == 20
    assert accounts.LOGIN_OTP_GUESSES_PER_IP == 300
    assert (accounts.LOGIN_OTP_SENDS_PER_EMAIL_MINUTE, accounts.LOGIN_OTP_SENDS_PER_EMAIL_HOUR) == (6, 10)
    assert (accounts.LOGIN_OTP_SENDS_PER_IP_MINUTE, accounts.LOGIN_OTP_SENDS_PER_IP_HOUR) == (21, 100)
    assert accounts.LOGIN_OTP_SENDS_TOTAL_HOUR == 300
    assert shop_login_otps.c.max_attempts.server_default.arg == "5"


# --- one code ---------------------------------------------------------------------------------------------


async def test_a_code_takes_four_wrong_guesses_and_still_signs_in(client):
    otp = await put()
    for n in range(1, 5):
        assert refused(await verify(client, WRONG))
        assert (await row(otp))["attempt_count"] == n
    assert (await verify(client, CODE)).status_code == 200


async def test_after_five_wrong_guesses_the_right_code_is_refused_too(client):
    otp = await put()
    for _ in range(5):
        assert refused(await verify(client, WRONG))
    for _ in range(3):
        assert refused(await verify(client, CODE))
    after = await row(otp)
    assert (after["attempt_count"], after["consumed_at"]) == (5, None)


async def test_the_rows_own_limit_decides(client):
    await put(max_attempts=1)
    assert refused(await verify(client, WRONG))
    assert refused(await verify(client, CODE))


async def test_a_code_signs_in_once(client):
    await put()
    ok = await verify(client, f" {CODE} ")
    assert ok.status_code == 200 and "acc_access_token" in ok.headers["set-cookie"]
    assert refused(await verify(client, CODE))


@pytest.mark.parametrize("asked,typed", [
    ("Buyer@Example.com", "buyer@example.com"), ("buyer@example.com", "BUYER@example.com"),
])
async def test_the_case_of_the_email_does_not_matter_and_gives_no_extra_guesses(client, mailed, asked, typed):
    await start(client, email=asked)
    made = await database.fetch_one(shop_login_otps.select())
    assert made["email_normalized"] == EMAIL
    for n, email in enumerate([asked, typed, "bUyEr@example.com"], 1):
        assert refused(await verify(client, "nope", email=email))
        assert (await row(made["id"]))["attempt_count"] == n
    assert (await verify(client, mailed[0], email=typed)).status_code == 200


async def test_a_wrong_guess_never_touches_consumed_at(client):
    """A code that was used stays used, whatever is submitted after it."""
    otp = await put()
    assert (await verify(client, CODE)).status_code == 200
    used = (await row(otp))["consumed_at"]
    assert used is not None
    assert refused(await verify(client, WRONG))
    assert (await row(otp))["consumed_at"] == used
    assert refused(await verify(client, CODE))


async def test_a_wrong_guess_that_read_the_code_before_it_was_used_cannot_un_use_it(client, monkeypatch):
    otp = await put()
    real = api.take_login_otp_attempt
    inside = []

    async def slow(email):
        attempt = await real(email)
        if not inside:
            inside.append(True)
            assert (await verify(client, CODE)).status_code == 200  # used meanwhile
        return attempt

    monkeypatch.setattr(api, "take_login_otp_attempt", slow)
    assert refused(await verify(client, WRONG))
    assert (await row(otp))["consumed_at"] is not None
    assert refused(await verify(client, CODE))


async def test_the_comparison_is_compare_digest(client, monkeypatch):
    await put()
    seen, real = [], login_otp.hmac.compare_digest
    monkeypatch.setattr(login_otp.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or real(a, b))
    assert refused(await verify(client, WRONG))
    assert seen == [(CODE.encode(), WRONG.encode())]


@pytest.mark.parametrize("otp", ["٤٢٤٢٤٢", "\\ud800\\ud800\\ud800\\ud800", "4242424", "424242\\u0000"])
async def test_odd_input_is_refused_and_counted_and_never_an_error(client, otp):
    made = await put()
    body = '{"channel":"email","email":"%s","otp":"%s"}' % (EMAIL, otp)
    resp = await client.post("/accounts/auth/verify", content=body, headers={"content-type": "application/json"})
    if resp.status_code == 422:  # refused before the code is looked at
        assert (await row(made))["attempt_count"] == 0
    else:
        assert refused(resp) and (await row(made))["attempt_count"] == 1


@pytest.mark.parametrize("make,taken", [
    (dict(), True),
    (dict(attempts=4), True),
    (dict(attempts=5), False),
    (dict(attempts=1, max_attempts=1), False),
    (dict(attempts=2, max_attempts=1), False),
    (dict(attempts=5, max_attempts=7), True),
    (dict(consumed=True), False),
    (dict(age=10.1), False),
])
async def test_the_statement_alone_decides_whether_an_attempt_is_taken(make, taken):
    """The statement enforces the limit by itself."""
    sql = accounts._TAKE_LOGIN_OTP_ATTEMPT_SQL if IS_POSTGRES else accounts._TAKE_LOGIN_OTP_ATTEMPT_SQL_SQLITE
    otp = await put(**make)
    other = await put(email=OTHER)
    before = await row(otp)
    assert len(await database.fetch_all(sql, {"id": otp})) == int(taken)
    assert await row(otp) == {**before, "attempt_count": before["attempt_count"] + int(taken)}
    assert (await row(other))["attempt_count"] == 0


async def test_a_code_sent_lives_ten_minutes(client, mailed):
    await start(client)
    made = await database.fetch_one(shop_login_otps.select())
    assert made["expires_at"] - made["created_at"] == timedelta(minutes=10)
    assert (made["attempt_count"], made["max_attempts"]) == (0, 5)


# --- one answer for every reason --------------------------------------------------------------------------


@pytest.mark.parametrize("make", [
    None,
    dict(age=10.1),
    dict(consumed=True),
    dict(attempts=5),
    dict(attempts=20, max_attempts=50),              # the email is out of guesses
    dict(channel="sms"),
    dict(email=OTHER),
], ids=["no_code", "expired", "used", "out_of_attempts", "email_out_of_guesses", "other_channel", "other_email"])
async def test_every_refusal_is_the_same_whether_the_code_is_right_or_wrong(client, make):
    otp = None if make is None else await put(**make)
    before = None if otp is None else await row(otp)
    right, wrong = await verify(client, CODE), await verify(client, WRONG)
    assert refused(right) and refused(wrong)
    assert right.content == wrong.content
    assert otp is None or await row(otp) == before  # nothing taken, nothing written


# --- codes multiply, guesses do not -----------------------------------------------------------------------


async def test_only_the_newest_code_works(client, mailed):
    old = await put("111111")
    new = await put("222222")
    assert refused(await verify(client, "111111"))
    assert [(await row(i))["attempt_count"] for i in (old, new)] == [0, 1]
    assert (await verify(client, "222222")).status_code == 200
    assert refused(await verify(client, "111111"))  # a used newer code does not hand over to an older one


@pytest.mark.parametrize("ahead", [0, 5, 300, -5])
async def test_the_newest_code_is_the_one_issued_last_whatever_the_issuers_clock(client, ahead):
    """The newest is decided by id, not by an instance's clock."""
    at = now() + timedelta(seconds=ahead)
    for code, when in (("111111", at), ("222222", now())):
        await database.execute(shop_login_otps.insert().values(
            channel="email", email_normalized=EMAIL, otp_code=code, ip_address=IP, created_at=when,
            expires_at=when + timedelta(minutes=10), attempt_count=0, max_attempts=5))
    assert refused(await verify(client, "111111"))
    assert (await verify(client, "222222")).status_code == 200


async def test_new_codes_do_not_multiply_the_guesses_of_an_email(client):
    taken = 0
    for n in range(10):
        await put(ip=f"192.0.2.{n}")
        for _ in range(6):
            taken += await accounts.take_login_otp_attempt(EMAIL) is not None
    assert taken == 20
    assert await accounts.login_otp_email_guesses(EMAIL) == 20
    await put()
    assert refused(await verify(client, CODE))
    await put(email=OTHER)
    assert (await verify(client, CODE, email=OTHER)).status_code == 200


@pytest.mark.parametrize("age,counted", [(1, True), (65, True), (80, False)])
async def test_the_window_is_the_last_hour_and_a_codes_life(client, age, counted):
    await put(age=age, attempts=20, max_attempts=50)
    await put()
    assert (await verify(client, CODE)).status_code == (400 if counted else 200)


@pytest.mark.parametrize("age,code", [(1, 400), (65, 400), (80, 200)])
async def test_the_address_window_is_the_same(client, age, code):
    await put(email=OTHER, age=age, attempts=300, max_attempts=900)
    await put()
    assert (await verify(client, CODE)).status_code == code


async def test_new_codes_for_many_emails_do_not_multiply_the_guesses_of_an_ip(client):
    for n in range(70):
        await put(email=f"b{n}@example.com")
    taken = 0
    for n in range(70):
        for _ in range(5):
            taken += await accounts.take_login_otp_attempt(f"b{n}@example.com") is not None
    assert taken == 300
    await put(email=OTHER, ip="192.0.2.99")
    assert (await verify(client, CODE, email=OTHER)).status_code == 200


@pytest.mark.parametrize("ip", [None, ""])
async def test_rows_without_an_address_share_no_ip_limit(client, ip):
    await put(email="x@example.com", ip=ip, attempts=500, max_attempts=900)
    await put(ip=ip)
    assert (await verify(client, CODE)).status_code == 200


async def test_other_channels_do_not_count(client):
    await put(channel="sms", attempts=500, max_attempts=900)
    await put()
    assert (await verify(client, CODE)).status_code == 200


async def test_an_email_out_of_guesses_is_told_so_before_a_code_is_sent(client, mailed):
    await put(age=5, attempts=20, max_attempts=50, ip="x")
    resp = await start(client)
    assert resp.status_code == 429
    assert resp.json()["detail"]["error"] == {
        "code": "RATE_LIMITED", "message": "Too many login attempts for this email. Please try again later."}
    assert mailed == []
    assert (await start(client, email=OTHER)).status_code == 200


async def test_one_guess_short_of_the_limit_still_gets_a_code_and_one_guess(client, mailed):
    await put(age=5, attempts=19, max_attempts=50)
    assert (await start(client)).status_code == 200
    assert refused(await verify(client, "not-it"))
    assert refused(await verify(client, mailed[-1]))
    assert (await start(client)).status_code == 429


async def test_start_then_verify_signs_in(client, mailed):
    assert (await start(client)).status_code == 200
    assert (await verify(client, mailed[0])).status_code == 200


# --- what may be sent -------------------------------------------------------------------------------------


async def test_the_code_is_stored_under_the_address_the_load_balancer_saw(client, mailed):
    assert (await start(client, wrote="1.1.1.1, 2.2.2.2")).status_code == 200
    assert (await database.fetch_one("SELECT ip_address FROM shop_login_otps"))["ip_address"] == IP
    assert (await verify(client, mailed[0])).status_code == 200


async def test_changing_what_the_caller_writes_does_not_reset_the_address_limit(client, mailed):
    got = [(await start(client, email=f"b{n}@example.com", wrote=f"10.0.{n}.1")).status_code for n in range(25)]
    assert got == [200] * 21 + [429] * 4
    assert len(mailed) == 21
    assert (await start(client, email=OTHER, ip="192.0.2.99")).status_code == 200


async def test_changing_the_address_does_not_reset_the_email_limit(client, mailed):
    got = [(await start(client, ip=f"192.0.2.{n}")).status_code for n in range(8)]
    assert got == [200] * 6 + [429] * 2
    assert (await start(client, email=OTHER, ip="192.0.2.1")).status_code == 200


async def test_the_case_of_an_email_does_not_reset_its_limits(client, mailed):
    got = [(await start(client, email=e, ip=f"192.0.2.{n}")).status_code
           for n, e in enumerate(["buyer@example.com", "BUYER@example.com", "Buyer@Example.com"] * 3)]
    assert got == [200] * 6 + [429] * 3


@pytest.mark.parametrize("count,age,email,ip,code", [
    (9, 30, EMAIL, "x", 200), (10, 30, EMAIL, "x", 429), (10, 65, EMAIL, "x", 200),    # an email, an hour
    (5, 0, EMAIL, "x", 200), (6, 0, EMAIL, "x", 429), (9, 2, EMAIL, "x", 200),         # an email, a minute
    (99, 30, None, IP, 200), (100, 30, None, IP, 429), (100, 65, None, IP, 200),       # an address, an hour
    (20, 0, None, IP, 200), (21, 0, None, IP, 429), (99, 2, None, IP, 200),            # an address, a minute
    (299, 30, None, None, 200), (300, 30, None, None, 429), (300, 65, None, None, 200),  # everyone, an hour
])
async def test_each_send_limit(client, mailed, count, age, email, ip, code):
    for n in range(count):
        await put(email=email or f"b{n}@example.com", ip=ip or f"10.1.{n // 250}.{n % 250}", age=age)
    resp = await start(client)
    assert resp.status_code == code, resp.text
    assert len(mailed) == (code == 200)
    if code == 429:
        assert resp.json()["detail"]["error"]["code"] == "RATE_LIMITED"


async def test_rows_of_other_channels_count_as_no_send(client, mailed, monkeypatch):
    monkeypatch.setattr(accounts, "LOGIN_OTP_SENDS_TOTAL_HOUR", 5)
    for _ in range(30):
        await put(channel="sms")
    assert (await start(client)).status_code == 200


async def test_a_refused_send_counts_nothing_so_the_lockout_ends(client, mailed):
    for _ in range(10):
        await put(age=30, ip="x")
    for _ in range(20):
        assert (await start(client)).status_code == 429
    assert await database.fetch_val("SELECT COUNT(*) FROM shop_login_otps") == 10


@pytest.mark.parametrize("limit", ["total", "email", "ip", None])
async def test_the_limit_over_everyone_says_so_in_one_constant_line(client, mailed, monkeypatch, limit):
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    monkeypatch.setattr(accounts, "LOGIN_OTP_SENDS_TOTAL_HOUR", 2 if limit == "total" else 300)
    for n in range({"total": 2, "email": 10, "ip": 100, None: 0}[limit]):
        await put(age=30, email=EMAIL if limit == "email" else f"b{n}@example.com", ip=IP if limit == "ip" else f"x{n}")
    with root_as_in_prod(), capture_pivota_stdout() as out:
        resp = await start(client)
    assert resp.status_code == (200 if limit is None else 429)
    lines = [line for line in pivota_lines(out) if "accounts_login_send_total_limit_refused" in line]
    assert len(lines) == (1 if limit == "total" else 0)
    for line in lines:
        assert line.endswith("WARNING - accounts_login_send_total_limit_refused")
    assert not [line for line in pivota_lines(out) for private in (EMAIL, IP) if private in line]
    if limit == "total":
        assert resp.json()["detail"]["error"] == {
            "code": "RATE_LIMITED", "message": "Too many login attempts. Please try again later."}


@pytest.mark.parametrize("known", [True, False])
async def test_the_answer_does_not_say_whether_the_account_exists(client, mailed, monkeypatch, known):
    """start never looks: both cases run the same statements and answer the same bytes."""
    from db.accounts import shop_users

    shop_users.create(engine, checkfirst=True)
    await database.execute(shop_users.delete().where(shop_users.c.id == "u_known_test"))
    if known:
        await database.execute(shop_users.insert().values(
            id="u_known_test", email=EMAIL, email_normalized=EMAIL, primary_role="customer", is_guest=False))
    try:
        assert (await start(client)).content == b'{"status":"sent"}'
        assert refused(await verify(client, "nope"))
        for _ in range(6):
            last = await start(client)
        assert last.status_code == 429 and last.json()["detail"]["error"] == {
            "code": "RATE_LIMITED", "message": "Too many login attempts for this email. Please try again later."}
    finally:
        await database.execute(shop_users.delete().where(shop_users.c.id == "u_known_test"))


async def test_a_failed_delivery_does_not_pass_on_what_the_provider_said(client, monkeypatch):
    monkeypatch.setattr(api, "_send_login_otp_email", lambda *_a: SimpleNamespace(
        ok=False, provider="p", error="recipient on the suppression list", details={"known": True}))
    resp = await start(client)
    assert resp.status_code == 503
    assert resp.json() == {"detail": {"error": {
        "code": "EMAIL_DELIVERY_FAILED", "message": "Unable to deliver login code email. Please retry shortly."}}}


async def test_a_transient_database_state_is_retried_once(client, mailed, monkeypatch):
    real, calls = api.issue_login_otp, []

    async def flaky(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError("cannot perform operation: another operation is in progress")
        return await real(**kw)

    monkeypatch.setattr(api, "issue_login_otp", flaky)
    assert (await start(client)).status_code == 200
    assert len(calls) == 2 and calls[0] == calls[1]
    assert await database.fetch_val("SELECT COUNT(*) FROM shop_login_otps") == 1


@pytest.mark.parametrize("lines,peer,seen", [
    (["192.0.2.7, 198.51.100.1"], "10.0.0.1", "192.0.2.7"),
    (["1.1.1.1, 192.0.2.7, 198.51.100.1"], "10.0.0.1", "192.0.2.7"),
    (["192.0.2.7", "198.51.100.1"], "10.0.0.1", "192.0.2.7"),                     # two lines, one entry each
    (["1.1.1.1, 2.2.2.2"], "10.0.0.1", "1.1.1.1"),  # two entries: the first of them
    (["1.1.1.1", "2.2.2.2, 192.0.2.7, 198.51.100.1"], "10.0.0.1", "192.0.2.7"),   # two header lines
    ([" 192.0.2.7 ,198.51.100.1 "], "10.0.0.1", "192.0.2.7"),
    (["192.0.2.7, , 198.51.100.1,"], "10.0.0.1", "192.0.2.7"),
    (["192.0.2.7"], "10.0.0.1", "unknown"),            # one entry: not through the load balancer
    ([""], "10.0.0.1", "unknown"),
    ([" , "], "10.0.0.1", "unknown"),
    (["junk, 198.51.100.1"], "10.0.0.1", "unknown"),
    (["192.0.2.7:443, 198.51.100.1"], "10.0.0.1", "unknown"),
    (["[2001:db8::1], 198.51.100.1"], "10.0.0.1", "unknown"),
    (["6.6.6.6, junk, 198.51.100.1"], "6.6.6.6", "unknown"),
    ([], "10.0.0.1", "10.0.0.1"),                      # no header: not through the load balancer
    ([], "testclient", "unknown"),
    ([], None, "unknown"),
    (["junk, 198.51.100.1"], None, "unknown"),
    (["9" * 300 + ", 198.51.100.1"], None, "unknown"),
    (["::ffff:192.0.2.7, 198.51.100.1"], "10.0.0.1", "192.0.2.7"),
    (["2001:db8:1:2:3:4:5:6, 198.51.100.1"], "10.0.0.1", "2001:db8:1:2::"),
    (["2001:db8:1:2:ffff::1, 198.51.100.1"], "10.0.0.1", "2001:db8:1:2::"),
    (["2001:db8:1:3::1, 198.51.100.1"], "10.0.0.1", "2001:db8:1:3::"),
])
def test_the_edge_address(lines, peer, seen):
    from starlette.requests import Request

    got = edge_client_ip(Request({
        "type": "http", "headers": [(b"x-forwarded-for", v.encode()) for v in lines],
        "client": (peer, 1) if peer else None}))
    assert got == seen and len(got) <= 45


async def test_under_the_real_server_no_chain_lets_the_caller_choose():
    """Real uvicorn with the image's own flags."""
    import asyncio
    import json
    import re
    import socket
    from pathlib import Path

    import uvicorn

    dockerfile = (Path(__file__).resolve().parents[1] / "infra/gcp/Dockerfile").read_text()
    flags = re.search(r"^CMD .*uvicorn main:app.*$", dockerfile, re.M).group(0)
    assert "--proxy-headers" in flags and "--forwarded-allow-ips='*'" in flags

    app = FastAPI()

    @app.get("/")
    async def seen(request: api.Request):
        return {"edge": edge_client_ip(request), "client": request.client.host}

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, proxy_headers=True, forwarded_allow_ips="*", log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)

    async def ask(*lines):
        reader, writer = await asyncio.open_connection(*sock.getsockname())
        writer.write(("GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n"
                      + "".join(f"X-Forwarded-For: {v}\r\n" for v in lines) + "\r\n").encode())
        body = (await reader.read()).decode().split("\r\n\r\n", 1)[1]
        writer.close()
        return json.loads(body)

    try:
        assert (await ask("6.6.6.6"))["client"] == "6.6.6.6", "the premise: the server hands on the caller's text"
        for lines, expect in [
            (["6.6.6.6"], "unknown"), (["6.6.6.6, junk, 198.51.100.1"], "unknown"),
            (["7.7.7.7, 192.0.2.7:443, 198.51.100.1"], "unknown"), (["6.6.6.6, , "], "unknown"),
            (["6.6.6.6, 192.0.2.7, 198.51.100.1"], "192.0.2.7"),
            (["6.6.6.6", "192.0.2.7, 198.51.100.1"], "192.0.2.7"),
            (["192.0.2.7, 198.51.100.1"], "192.0.2.7"), ([], "127.0.0.1"),
        ]:
            assert (await ask(*lines))["edge"] == expect, lines
    finally:
        server.should_exit = True
        await task


# --- a database that fails refuses ------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["take_login_otp_attempt", "consume_login_otp"])
async def test_verify_refuses_when_the_database_fails(client, monkeypatch, name):
    await put()

    async def broken(*_a):
        raise RuntimeError(f"secret detail {EMAIL}")

    monkeypatch.setattr(api, name, broken)
    resp = await verify(client, CODE)
    assert resp.status_code == 503 and "set-cookie" not in resp.headers
    assert resp.json()["detail"]["error"]["code"] == "TEMPORARY_UNAVAILABLE"
    assert "secret detail" not in resp.text


async def test_verify_reconnects_a_lost_database_first(client, monkeypatch):
    calls = []

    async def ensure():
        calls.append(True)

    monkeypatch.setattr(api, "_ensure_database_connected", ensure)
    await verify(client, CODE)
    assert calls == [True]


async def test_the_locks_are_taken_in_one_order(monkeypatch):
    """email, address, everyone, by both paths."""
    keys, real = [], accounts._login_otp_lock

    async def lock(key):
        keys.append(key)
        await real(key)

    monkeypatch.setattr(accounts, "_login_otp_lock", lock)
    assert await accounts.issue_login_otp(email_normalized=EMAIL, ip=IP, otp_code=CODE) is None
    assert keys == [f"email:{EMAIL}", f"ip:{IP}", "all"]
    keys.clear()
    assert await accounts.take_login_otp_attempt(EMAIL) is not None
    assert keys == [f"email:{EMAIL}", f"ip:{IP}"]


@pytest.mark.parametrize("make", [
    dict(age=10.1), dict(age=60), dict(consumed=True), dict(attempts=5), dict(attempts=20, max_attempts=50),
    dict(ip="192.0.2.50"), None,
], ids=["expired", "long_expired", "used", "out_of_attempts", "email_over", "address_over", "no_code"])
async def test_what_must_be_refused_is_refused_before_any_lock(client, monkeypatch, make):
    """A request that cannot succeed takes no lock."""
    await put(email=OTHER, ip="192.0.2.50", attempts=300, max_attempts=900)
    if make is not None:
        await put(**make)

    async def lock(key):
        raise AssertionError(f"locked {key}")

    monkeypatch.setattr(accounts, "_login_otp_lock", lock)
    assert refused(await verify(client, CODE))


@pytest.mark.parametrize("consumed", [False, None])
async def test_verify_refuses_when_the_code_was_used_in_between(client, monkeypatch, consumed):
    await put()

    async def lost(_id):
        return consumed

    monkeypatch.setattr(api, "consume_login_otp", lost)
    assert refused(await verify(client, CODE))


@pytest.mark.parametrize("name", ["_login_otp_send_refusal", "login_otp_email_guesses", "_login_otp_lock"])
async def test_start_refuses_when_the_database_fails(client, mailed, monkeypatch, name):
    async def broken(*_a):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(accounts, name, broken)
    assert (await start(client)).status_code == 503
    assert mailed == []
    assert await database.fetch_val("SELECT COUNT(*) FROM shop_login_otps") == 0


async def test_consume_answers_true_once_and_never_for_an_expired_code():
    otp, late = await put(), await put(age=11)
    assert [await accounts.consume_login_otp(otp) for _ in range(3)] == [True, False, False]
    assert await accounts.consume_login_otp(late) is False
    assert await accounts.consume_login_otp(-1) is False
