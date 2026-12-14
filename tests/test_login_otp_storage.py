"""Email login codes: stored as a keyed tag, compared in constant time, deleted after use, old rows cleared once.

utils/login_otp.py, start_login / verify_login (routes/accounts_orders_api.py), jobs/login_otp_purge.py and
scripts/clear_stored_login_otps.py. tests/test_login_otp_storage_postgres.py runs every test here on Postgres
and adds what only Postgres has (locks, the column's width, a read-only dry run).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import db.accounts as accounts
import jobs.login_otp_purge as purge
import routes.accounts_orders_api as api
import scripts.clear_stored_login_otps as clear
from db.accounts import shop_login_otps
from db.database import IS_POSTGRES, database, engine
from utils import login_otp

EMAIL = "buyer@example.com"
OTHER = "other@example.com"
IP = "192.0.2.7"
SECRET = "unit-test-signing-secret-0123456789abcdef"
TAG = re.compile(r"h[A-Za-z0-9_-]{11}")


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    shop_login_otps.create(engine, checkfirst=True)
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await database.execute("DELETE FROM shop_login_otps")
    monkeypatch.delenv(purge.DISABLED_ENV, raising=False)
    monkeypatch.setattr(login_otp, "require_jwt_secret", lambda: SECRET)
    monkeypatch.setattr(clear, "PAUSE_SECONDS", 0)
    yield
    await database.execute("DELETE FROM shop_login_otps")
    if not was_connected and database.is_connected:
        await database.disconnect()


def now():
    return datetime.now(timezone.utc)


async def put(code, *, email=EMAIL, ip=IP, expired_minutes_ago=-10.0, consumed=False):
    """A row as the route writes it; `code` is the stored value. Default: issued just now."""
    expires = now() - timedelta(minutes=expired_minutes_ago)
    return await database.execute(shop_login_otps.insert().values(
        channel="email", email_normalized=email, phone=None, otp_code=code, ip_address=ip,
        created_at=expires - timedelta(minutes=10), expires_at=expires,
        consumed_at=now() if consumed else None, attempt_count=0, max_attempts=5))


async def rows():
    return [dict(r._mapping) for r in await database.fetch_all("SELECT * FROM shop_login_otps ORDER BY id")]


async def ids():
    return [r["id"] for r in await rows()]


def tag(code="424242", email=EMAIL):
    return login_otp.code_tag(email, code)


# --- the tag ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("drawn,code", [(0, "000000"), (7, "000007"), (999_999, "999999")])
def test_every_code_from_000000_to_999999_can_be_drawn(monkeypatch, drawn, code):
    bounds = []
    monkeypatch.setattr(login_otp.secrets, "randbelow", lambda n: bounds.append(n) or drawn)
    assert login_otp.new_code() == code
    assert bounds == [1_000_000]


def test_the_tag_is_pinned_so_two_revisions_agree():
    key = hmac.new(SECRET.encode(), b"pivota accounts: login otp tag key: v1", hashlib.sha256).digest()
    mac = hmac.new(key, b"email\x00buyer@example.com\x00424242", hashlib.sha256).digest()
    assert tag() == "h" + base64.urlsafe_b64encode(mac).decode()[:11]


def test_the_tag_fits_the_column_and_never_looks_like_a_code():
    for n in range(0, 1_000_000, 4999):
        value = tag(f"{n:06d}")
        assert TAG.fullmatch(value), value
        assert len(value) == shop_login_otps.c.otp_code.type.length == len(login_otp.TAG_LIKE)


def test_the_tag_depends_on_the_code_the_email_and_the_key(monkeypatch):
    base = tag()
    assert tag("424243") != base
    assert tag(email=OTHER) != base
    monkeypatch.setattr(login_otp, "require_jwt_secret", lambda: SECRET + "x")
    assert tag() != base


def test_the_tag_key_is_not_the_signing_secret_itself():
    mac = hmac.new(SECRET.encode(), b"email\x00buyer@example.com\x00424242", hashlib.sha256).digest()
    assert tag() != "h" + base64.urlsafe_b64encode(mac).decode()[:11]


@pytest.mark.parametrize("stored,submitted,ok", [
    ("tag", "424242", True),
    ("424242", "424242", True),          # a row an older revision wrote
    ("000000", "000000", True),
    ("tag", "424243", False),
    ("424242", "424243", False),
    ("tag", "tag", False),               # what the table holds is not a way in
    ("tag", "", False),
    ("", "", False),
    (None, "", False),
    ("None", "None", False),
    ("42424", "42424", False),           # only six digits are a legacy code
    ("4242424", "4242424", False),
    ("424242\n", "424242\n", False),
    ("٤٢٤٢٤٢", "٤٢٤٢٤٢", False),
    ("habcdefghijk", "habcdefghijk", False),
    ("424242", "٤٢٤٢٤٢", False),
    ("424242", "\ud800", False),         # a lone surrogate compares unequal and never raises
    ("tag", "\ud800", False),
    ("héééééééééé", "424242", False),
])
def test_code_matches(stored, submitted, ok):
    stored = tag() if stored == "tag" else stored
    submitted = tag() if submitted == "tag" else submitted
    assert login_otp.code_matches(stored, email_normalized=EMAIL, code=submitted) is ok


@pytest.mark.parametrize("stored", ["tag", "424242"])
@pytest.mark.parametrize("answer", [True, False])
def test_both_kinds_of_row_are_decided_by_compare_digest(monkeypatch, stored, answer):
    seen = []
    stored = tag() if stored == "tag" else stored
    monkeypatch.setattr(login_otp.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or answer)
    assert login_otp.code_matches(stored, email_normalized=EMAIL, code="424242") is answer
    assert [a for a, _ in seen] == [stored.encode()]


def test_a_tag_of_one_email_opens_nothing_for_another():
    assert login_otp.code_matches(tag(), email_normalized=OTHER, code="424242") is False


# --- production refuses DEV_MODE at boot ------------------------------------------------------------------


class _Booted(Exception):
    pass


async def _boot(monkeypatch, *, env, dev_mode):
    import main

    for key in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "PIVOTA_ENV"):
        monkeypatch.delenv(key, raising=False)
    if env:
        monkeypatch.setenv("PIVOTA_ENV", env)
    monkeypatch.setattr(login_otp.settings, "dev_mode", dev_mode)

    async def reached():
        raise _Booted

    monkeypatch.setattr(main, "startup_event", reached)
    async with main.app_lifespan(main.app):
        pass


@pytest.mark.parametrize("env", ["production", "prod", "live"])
async def test_a_production_boot_refuses_the_fixed_code_before_anything_starts(monkeypatch, env):
    with pytest.raises(RuntimeError, match="DEV_MODE is on in production"):
        await _boot(monkeypatch, env=env, dev_mode=True)


@pytest.mark.parametrize("env,dev_mode", [
    ("production", False),
    *[(env, on) for env in ("staging", "development", "test", None) for on in (True, False)],
])
async def test_every_other_boot_is_unchanged(monkeypatch, env, dev_mode):
    with pytest.raises(_Booted):
        await _boot(monkeypatch, env=env, dev_mode=dev_mode)


@pytest.mark.parametrize("value,refused", [
    ("true", True), ("TRUE", True), ("1", True), ("yes", True), ("on", True),
    ("false", False), ("0", False), (None, False),
])
def test_the_refusal_reads_dev_mode_as_the_route_does(value, refused):
    """In a fresh process: pydantic reads DEV_MODE itself, so "1" turns it on as "true" does."""
    env = {k: v for k, v in os.environ.items() if k not in ("DEV_MODE", "RAILWAY_ENVIRONMENT")}
    env.update(PIVOTA_ENV="production", **({} if value is None else {"DEV_MODE": value}))
    done = subprocess.run(
        [sys.executable, "-c", "from utils.login_otp import refuse_fixed_code_in_production as r; r()"],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == (1 if refused else 0), done.stderr
    assert ("DEV_MODE is on in production" in done.stderr) is refused


# --- start and verify -------------------------------------------------------------------------------------


@pytest.fixture
def mailed(monkeypatch):
    """The codes emailed. Everything after the code check is stubbed: this change does not touch it."""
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
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as c:
        yield c


async def start(client, email=EMAIL, ip=IP):
    return await client.post("/accounts/auth/login", json={"channel": "email", "email": email},
                             headers={"x-forwarded-for": f"{ip}, 198.51.100.1"})


async def verify(client, otp, email=EMAIL):
    return await client.post("/accounts/auth/verify", json={"channel": "email", "email": email, "otp": otp})


async def test_the_code_is_emailed_and_only_its_tag_is_stored(client, mailed):
    resp = await start(client)
    assert (resp.status_code, resp.json()) == (200, {"status": "sent"})
    (code,), (row,) = mailed, await rows()
    assert re.fullmatch(r"[0-9]{6}", code)
    assert row["otp_code"] == tag(code)
    assert code not in row["otp_code"]
    # the rate limit and verify still have what they read
    assert (row["email_normalized"], row["ip_address"], row["consumed_at"]) == (EMAIL, IP, None)


async def test_the_emailed_code_is_the_drawn_one(client, mailed, monkeypatch):
    monkeypatch.setattr(login_otp, "new_code", lambda: "031337")
    await start(client)
    assert mailed == ["031337"]
    assert [r["otp_code"] for r in await rows()] == [tag("031337")]


@pytest.mark.parametrize("asked,typed", [
    ("buyer@example.com", "Buyer@Example.com"), ("Buyer@Example.com", "buyer@example.com"),
    ("BUYER@example.com", "bUyEr@example.com"),
])
async def test_the_case_of_the_email_does_not_matter(client, mailed, asked, typed):
    """The tag is made and checked with the NORMALISED email, as the row is stored and found."""
    assert (await start(client, email=asked)).status_code == 200
    assert (await rows())[0]["otp_code"] == tag(mailed[0], email=EMAIL)
    assert (await verify(client, mailed[0], email=typed)).status_code == 200


async def test_a_code_signs_in_once(client, mailed):
    await start(client)
    ok = await verify(client, f" {mailed[0]} ")
    assert ok.status_code == 200, ok.text
    assert "acc_access_token" in ok.headers["set-cookie"]
    assert (await rows())[0]["consumed_at"] is not None
    assert (await verify(client, mailed[0])).status_code == 400


async def test_a_code_stored_in_clear_just_before_the_deploy_signs_in(client, mailed):
    await put("031337")
    assert (await verify(client, "031338")).status_code == 400
    assert (await verify(client, "031337")).status_code == 200


async def test_a_wrong_code_is_refused_and_counted(client, mailed):
    await put(tag("424242"))
    resp = await verify(client, "424243")
    assert resp.status_code == 400 and resp.json()["detail"]["error"]["code"] == "INVALID_OTP"
    assert (await rows())[0]["attempt_count"] == 1


async def test_the_stored_value_does_not_sign_in(client, mailed):
    await put(tag())
    assert (await verify(client, tag())).status_code == 400


async def test_a_tag_moved_to_another_emails_row_does_not_sign_in(client, mailed):
    await put(tag(email=OTHER))
    assert (await verify(client, "424242")).status_code == 400


@pytest.mark.parametrize("stored", ["tag", "424242"])
async def test_an_expired_code_is_refused_in_both_forms(client, mailed, stored):
    await put(tag() if stored == "tag" else stored, expired_minutes_ago=0.1)
    assert (await verify(client, "424242")).status_code == 400


async def test_dev_mode_still_echoes_its_fixed_code_and_stores_the_tag(client, mailed, monkeypatch):
    monkeypatch.setattr(api.settings, "dev_mode", True)
    resp = await start(client)
    assert resp.json() == {"status": "sent", "debug_otp": "123456"}
    assert [r["otp_code"] for r in await rows()] == [tag("123456")]
    assert (await verify(client, "123456")).status_code == 200


async def test_without_a_usable_key_nothing_is_stored_or_sent(client, mailed, monkeypatch):
    def refuse():
        raise RuntimeError("Refusing to sign or verify tokens")

    monkeypatch.setattr(login_otp, "require_jwt_secret", refuse)
    assert (await start(client)).status_code == 500
    assert (await rows(), mailed) == ([], [])


async def test_the_email_rate_limit_counts_tagged_rows(client, mailed):
    for n in range(6):
        assert (await start(client, ip=f"192.0.2.{n}")).status_code == 200
    assert (await start(client, ip="192.0.2.99")).status_code == 429
    assert (await start(client, email=OTHER, ip="192.0.2.99")).status_code == 200


async def test_the_ip_rate_limit_counts_tagged_rows_and_clear_ones(client, mailed):
    for n in range(21):
        await put(tag() if n % 2 else "424242", email=f"b{n}@example.com")
    assert (await start(client, email=OTHER)).status_code == 429
    assert (await start(client, email=OTHER, ip="192.0.2.99")).status_code == 200


async def test_a_purge_run_changes_neither_the_rate_limit_nor_a_live_code(client, mailed):
    for n in range(6):
        assert (await start(client, ip=f"192.0.2.{n}")).status_code == 200
    assert await purge.run_login_otp_purge() == {"deleted": 0, "batches": 1}
    assert (await start(client)).status_code == 429
    assert (await verify(client, mailed[-1])).status_code == 200


def test_the_limits():
    """Pinned here; the row tests keep wide margins, so a laptop asleep mid-test does not age a row past one."""
    assert purge.RETENTION_SECONDS == clear.EXPIRED_SECONDS_AGO == 4200
    assert accounts.LOGIN_OTP_MIN_AGE_SECONDS == 4200
    # a row goes only after the last moment its guesses count: never before issue + the guess window
    for kept in (purge.RETENTION_SECONDS, clear.EXPIRED_SECONDS_AGO, accounts.LOGIN_OTP_MIN_AGE_SECONDS):
        assert accounts.LOGIN_OTP_TTL_SECONDS + kept >= accounts.LOGIN_OTP_GUESS_WINDOW_SECONDS + 600


def test_the_bounds():
    assert (purge.BATCH, purge.MAX_BATCHES) == (500, 20)
    assert (clear.BATCH_DEFAULT, clear.BATCH_MAX) == (200, 1000)


@pytest.mark.parametrize("asked,used", [(1, 1), (500, 500), (1000, 1000), (1001, 1000), (10**9, 1000), (0, 1), (-5, 1)])
async def test_one_purge_statement_is_bounded_whatever_it_is_asked(monkeypatch, asked, used):
    seen = []

    async def fetch_all(_sql, values):
        seen.append(values["limit"])
        return []

    monkeypatch.setattr(accounts.database, "fetch_all", fetch_all)
    assert await accounts.delete_expired_login_otps(expired_seconds_ago=3600, limit=asked) == 0
    assert seen == [used]


@pytest.mark.parametrize("asked,used", [(4199, 4200), (4200, 4200), (4201, 4201), (0, 4200), (-1, 4200), (86400, 86400)])
async def test_one_purge_statement_never_reaches_a_younger_row(monkeypatch, asked, used):
    seen = []

    async def fetch_all(_sql, values):
        seen.append(values["age"])
        return []

    monkeypatch.setattr(accounts.database, "fetch_all", fetch_all)
    await accounts.delete_expired_login_otps(expired_seconds_ago=asked, limit=500)
    assert seen == [used]


# --- the purge job ----------------------------------------------------------------------------------------


async def test_on_by_default_it_deletes_tagged_rows_an_hour_past_expiry_and_nothing_else():
    gone = await put(tag(), expired_minutes_ago=71)
    used = await put(tag(), expired_minutes_ago=71, consumed=True)
    young = await put(tag(), expired_minutes_ago=40)
    used_alive = await put(tag(), consumed=True)
    alive = await put(tag())
    in_clear = await put("424242", expired_minutes_ago=99_999)
    assert await purge.run_login_otp_purge() == {"deleted": 2, "batches": 1}
    assert await ids() == [young, used_alive, alive, in_clear]
    assert gone and used
    assert await purge.run_login_otp_purge() == {"deleted": 0, "batches": 1}


async def test_deleting_a_used_code_never_revives_an_older_one(client, mailed):
    """verify reads the newest row: the used one must outlive every older code of that email."""
    await put(tag("111111"), expired_minutes_ago=-5)
    await put(tag("222222"), expired_minutes_ago=-9)
    assert (await verify(client, "222222")).status_code == 200
    await purge.run_login_otp_purge()
    assert (await verify(client, "111111")).status_code == 400


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", " TRUE "])
async def test_the_off_switch_stops_it(monkeypatch, value):
    monkeypatch.setenv(purge.DISABLED_ENV, value)
    await put(tag(), expired_minutes_ago=71)
    assert await purge.run_login_otp_purge() == {"skipped": "disabled"}
    assert len(await rows()) == 1


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no", "disabled"])
async def test_anything_else_leaves_it_running(monkeypatch, value):
    monkeypatch.setenv(purge.DISABLED_ENV, value)
    await put(tag(), expired_minutes_ago=71)
    assert await purge.run_login_otp_purge() == {"deleted": 1, "batches": 1}


async def test_a_backlog_is_bounded_per_run_oldest_first(monkeypatch):
    monkeypatch.setattr(purge, "BATCH", 2)
    monkeypatch.setattr(purge, "MAX_BATCHES", 2)
    newest = await put(tag(), expired_minutes_ago=71)
    for n in range(4):
        await put(tag(), expired_minutes_ago=100 + n)
    assert await purge.run_login_otp_purge() == {"deleted": 4, "batches": 2, "more": True}
    assert await ids() == [newest]
    assert await purge.run_login_otp_purge() == {"deleted": 1, "batches": 1}


async def test_a_mistaken_age_never_reaches_a_live_or_just_expired_code():
    kept = [await put(tag()), await put(tag(), expired_minutes_ago=40)]
    assert await accounts.delete_expired_login_otps(expired_seconds_ago=-99_999, limit=500) == 0
    assert await ids() == kept


async def test_the_run_prints_counts_only():
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    await put(tag(), expired_minutes_ago=71)
    with root_as_in_prod(), capture_pivota_stdout() as out:
        await purge.run_login_otp_purge()
    lines = pivota_lines(out)
    assert [line.split("login_otp_purge: ")[1] for line in lines] == ['{"batches":1,"deleted":1}']
    assert not [v for v in (EMAIL, IP, tag(), "424242") if any(v in line for line in lines)]


async def test_a_failed_delete_raises_for_the_runner_to_record(monkeypatch):
    async def broken(**_k):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(purge, "delete_expired_login_otps", broken)
    with pytest.raises(RuntimeError):
        await purge.run_login_otp_purge()


async def test_registered_on_the_worker_as_a_cron_with_a_deadline_and_run_now(monkeypatch):
    import routes.admin_scheduler_jobs as admin
    import services.audit_scheduler as sched

    class Recorder:
        def __init__(self, *_a, **_k):
            self.added = []

        def add_job(self, func, *a, **k):
            self.added.append((k.get("id"), a, k, func))

        def start(self):
            pass

        def get_jobs(self):
            return []

    for k in ("AUDIT_WORKER_ENABLED", "RAILWAY_ENVIRONMENT", "SCHEDULER_JOB_ALLOWLIST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RAILWAY_SERVICE_NAME", "web")
    monkeypatch.setattr(sched, "_SCHEDULER", None)
    rec = Recorder()
    monkeypatch.setattr("apscheduler.schedulers.asyncio.AsyncIOScheduler", lambda *a, **k: rec)
    await sched.start_scheduler()
    (args, kwargs, fn), = [(a, k, f) for jid, a, k, f in rec.added if jid == "login_otp_purge"]
    assert args == ("cron",) and kwargs["minute"] == "7,22,37,52"
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True
    assert getattr(fn, "__wrapped_job_id__", None) == "login_otp_purge"
    assert sched._JOB_RUN_DEADLINES["login_otp_purge"] == 120
    assert "login_otp_purge" in admin._RUNNABLE_JOB_IDS


@pytest.mark.parametrize("stored", ["tag", "424242"])
@pytest.mark.parametrize("age,counts,deleted", [
    (60, True, False), (69, True, False),
    (72, False, False), (77, False, False),    # no longer counted, not yet deleted: the ten minutes between
    (85, False, True),
])
async def test_a_row_is_deleted_only_after_its_guesses_stopped_counting(capsys, stored, age, counts, deleted):
    await database.execute(shop_login_otps.insert().values(
        channel="email", email_normalized=EMAIL, otp_code=tag() if stored == "tag" else stored, ip_address=IP,
        created_at=now() - timedelta(minutes=age), expires_at=now() - timedelta(minutes=age - 10),
        attempt_count=20, max_attempts=50))
    assert await accounts.login_otp_email_guesses(EMAIL) == (20 if counts else 0)
    if stored == "tag":
        await purge.run_login_otp_purge()
    else:
        await clear._delete_batch(200)
    assert len(await rows()) == (0 if deleted else 1)


# --- rows of counted password attempts -------------------------------------------------------------------------


async def attempt(*, kind=None, address="192.0.2.9", account="pw@example.com", minutes=0.0, cleared=False):
    """A real attempt row, made by the limit itself and then moved back in time."""
    import services.signin_attempt_limit as limit

    made = await limit.take_attempt(kind or limit.PASSWORD, account=account, address=address)
    at = now() - timedelta(minutes=minutes)
    await database.execute(shop_login_otps.update().where(shop_login_otps.c.id == made).values(
        created_at=at, expires_at=at + timedelta(minutes=10), consumed_at=at if cleared else None))
    return made


@pytest.fixture
def attempts_key(monkeypatch):
    import services.signin_attempt_limit as limit

    monkeypatch.setattr(limit, "require_jwt_secret", lambda: SECRET)


async def test_an_attempt_row_has_the_shape_of_a_tag(attempts_key):
    import services.signin_attempt_limit as limit

    for kind in (limit.PASSWORD, limit.STAFF, limit.PASSWORD_SET):
        for _ in range(5):
            await attempt(kind=kind, account=f"{kind.channel}{kind.per_pair}@example.com")
    assert all(TAG.fullmatch(r["otp_code"]) for r in await rows())
    tagged = await database.fetch_val(
        "SELECT COUNT(*) FROM shop_login_otps WHERE otp_code LIKE :tag", {"tag": login_otp.TAG_LIKE})
    assert tagged == len(await rows()) == 15


@pytest.mark.parametrize("cleared", [False, True])
@pytest.mark.parametrize("minutes,deleted", [(1, False), (55, False), (70, False), (78, False), (85, True)])
async def test_the_purge_deletes_attempt_rows_only_after_their_window(attempts_key, minutes, deleted, cleared):
    """Their window is 60 minutes; the purge takes them 80 after the attempt, so it gives none back."""
    await attempt(minutes=minutes, cleared=cleared)
    await purge.run_login_otp_purge()
    assert len(await rows()) == (0 if deleted else 1)


def test_the_purge_waits_longer_than_the_attempts_window():
    import services.signin_attempt_limit as limit

    for kept in (purge.RETENTION_SECONDS, accounts.LOGIN_OTP_MIN_AGE_SECONDS):
        assert 600 + kept >= limit.WINDOW_SECONDS + 600


async def test_the_one_off_neither_counts_nor_deletes_attempt_rows(attempts_key, capsys):
    import services.signin_attempt_limit as limit

    old, tagged = await _backlog()
    mine = [await attempt(minutes=600), await attempt(minutes=600, kind=limit.PASSWORD_SET, cleared=True), await attempt()]
    assert await clear.run(apply=False, expect_rows=None, batch=200) == 0
    counts = [e for e in _events(capsys)[1] if e["event"] == "counts"][0]
    assert (counts["total"], counts["not_tagged"], counts["eligible"]) == (11, 5, 5)
    assert await clear.run(apply=True, expect_rows=5, batch=200) == 0
    assert sorted(await ids()) == sorted(tagged + mine) and old


async def test_a_code_and_password_attempts_live_side_by_side(client, mailed, attempts_key):
    """Both on one table: the code is stored as a tag, opens one session, and forgets the account's failures."""
    import services.signin_attempt_limit as limit

    for _ in range(10):
        await attempt(account=EMAIL, address="192.0.2.9")
    with pytest.raises(limit.TooManyAttempts):
        await limit.take_attempt(limit.PASSWORD, account=EMAIL, address="192.0.2.9")
    await start(client)
    assert (await verify(client, mailed[0])).status_code == 200
    assert await limit.take_attempt(limit.PASSWORD, account=EMAIL, address="192.0.2.9")
    assert (await verify(client, mailed[0])).status_code == 400


# --- the one-off ------------------------------------------------------------------------------------------


async def _backlog():
    """Five rows in clear to delete, and what must stay: the tagged rows FIRST, where a pick by id meets them."""
    tagged = [await put(tag(), expired_minutes_ago=5000), await put(tag())]
    old = [await put(f"00000{n}", expired_minutes_ago=100 + n, consumed=bool(n % 2)) for n in range(5)]
    return old, tagged + [await put(tag(), expired_minutes_ago=5000)]


def _events(capsys):
    out = capsys.readouterr().out
    for private in (EMAIL, IP, "00000", tag()):
        assert private not in out
    return out, [json.loads(line) for line in out.splitlines() if line.startswith("{")]


async def test_the_dry_run_counts_and_deletes_nothing(capsys):
    await _backlog()
    await put("424242", email=None, ip=None, expired_minutes_ago=100)
    await put("", expired_minutes_ago=100)  # an emptied code is not a tag either
    before = await rows()
    assert await clear.run(apply=False, expect_rows=None, batch=200) == 0
    assert await rows() == before
    out, (target, counts) = _events(capsys)
    assert target["event"] == "target" and target["env"] == "development"
    assert target["database"] == (os.environ["DATABASE_URL"].rsplit("/", 1)[-1] if IS_POSTGRES else "sqlite")
    assert counts == {"event": "counts", "apply": False, "total": 10, "not_tagged": 7, "eligible": 7,
                      "eligible_with_email": 6, "eligible_with_ip": 6, "not_tagged_not_yet_eligible": 0, "not_tagged_without_expiry": 0}
    assert out.splitlines()[-1] == clear.DONE


async def test_dry_run_is_the_default(capsys):
    await _backlog()
    assert clear._parse(ENV).apply is False
    if not IS_POSTGRES:  # main() owns the connection; a pool reconnect is for the Postgres file
        before = await rows()
        await database.disconnect()
        assert await clear.main(ENV) == 0
        await database.connect()
        assert await rows() == before


async def test_apply_deletes_exactly_the_rows_in_clear(capsys):
    _old, tagged = await _backlog()
    assert await clear.run(apply=True, expect_rows=5, batch=2) == 0
    assert await ids() == tagged
    out, events = _events(capsys)
    assert [e["deleted"] for e in events if e["event"] == "batch"] == [2, 2, 1]
    assert events[-1]["not_tagged"] == 0 and events[-1]["deleted"] == 5
    assert out.splitlines()[-1] == clear.DONE


@pytest.mark.parametrize("expect", [None, 0, 4, 6])
async def test_apply_refuses_any_count_but_the_dry_runs(capsys, expect):
    await _backlog()
    before = await rows()
    assert await clear.run(apply=True, expect_rows=expect, batch=200) == 2
    assert await rows() == before
    out, events = _events(capsys)
    assert events[-1]["reason"] == "expect_rows_is_not_the_eligible_count"
    assert out.splitlines()[-1] == clear.REFUSED


@pytest.mark.parametrize("minutes", [-10, 0, 40])
async def test_apply_refuses_while_a_revision_still_writes_clear_text(capsys, minutes):
    await _backlog()
    await put("000009", expired_minutes_ago=minutes)
    before = await rows()
    assert await clear.run(apply=True, expect_rows=5, batch=200) == 2
    assert await rows() == before
    assert _events(capsys)[1][-1]["reason"] == "rows_in_clear_were_written_recently"


async def test_it_never_deletes_more_than_the_agreed_count(capsys, monkeypatch):
    """Rows that become eligible between the check and the delete stay, and the run says it is not clean."""
    await _backlog()
    real = clear._delete_batch
    asked = []

    async def late(limit):
        asked.append(limit)
        if len(asked) == 1:
            await put("000008", expired_minutes_ago=500)
        return await real(limit)

    monkeypatch.setattr(clear, "_delete_batch", late)
    assert await clear.run(apply=True, expect_rows=5, batch=3) == 1
    assert asked == [3, 2]
    assert len([r for r in await rows() if r["otp_code"].startswith("0000")]) == 1


async def test_a_batch_that_matches_more_than_its_limit_is_rolled_back(monkeypatch):
    await _backlog()
    before = await rows()
    monkeypatch.setattr(clear, "_DELETE_SQL", clear._DELETE_SQL.replace("LIMIT :limit", "LIMIT :limit + 1"))
    with pytest.raises(RuntimeError, match="rolled back"):
        await clear.run(apply=True, expect_rows=5, batch=2)
    assert await rows() == before


async def test_stopping_short_is_a_failure_and_ends(capsys, monkeypatch):
    await _backlog()

    async def none(_limit):
        return 0

    monkeypatch.setattr(clear, "_delete_batch", none)
    assert await clear.run(apply=True, expect_rows=5, batch=3) == 1
    assert len(await rows()) == 8


async def test_running_it_again_finds_nothing(capsys):
    await _backlog()
    assert await clear.run(apply=True, expect_rows=5, batch=200) == 0
    assert await clear.run(apply=True, expect_rows=5, batch=200) == 2
    assert await clear.run(apply=True, expect_rows=0, batch=200) == 0


ENV = ["--expect-env", "development"]


@pytest.mark.parametrize("argv", [
    [*ENV, "--batch", "0"], [*ENV, "--batch", "1001"], [*ENV, "--batch", "-1"], [*ENV, "--expect-rows", "5"],
    [*ENV, "--yes"], [],
    [*ENV, "--app"], [*ENV, "--apply", "--expect-row", "5"], ["--expect-e", "development"],  # no abbreviations
    ["--expect-env", "production"], ["--expect-env", "staging"], ["--expect-env", ""], ["--expect-env", "dev"],
])
async def test_bad_arguments_stop_before_the_database(argv, monkeypatch):
    async def never():
        raise AssertionError("connected")

    monkeypatch.setattr(clear.database, "connect", never)
    with pytest.raises(SystemExit) as stop:
        await clear.main(argv)
    assert stop.value.code == 2


@pytest.mark.parametrize("env", ["production", "staging", "sandbox"])
def test_the_expected_environment_is_the_one_it_runs_in(monkeypatch, env):
    monkeypatch.setenv("PIVOTA_ENV", env)
    assert clear._parse(["--expect-env", env]).expect_env == env
    with pytest.raises(SystemExit):
        clear._parse(ENV)


@pytest.mark.parametrize("env", ["production", "staging", "development"])
def test_the_expected_environment_must_be_said(monkeypatch, env):
    """No default: not even in the environment it is meant for."""
    monkeypatch.setenv("PIVOTA_ENV", env)
    for argv in ([], ["--apply", "--expect-rows", "5"]):
        with pytest.raises(SystemExit):
            clear._parse(argv)


@pytest.mark.parametrize("sums,expect", [
    (dict(total=9, not_tagged=7, eligible=4, not_tagged_without_expiry=1), 2),
    (dict(total=9, not_tagged=7, eligible=7, not_tagged_without_expiry=0), 0),
    (dict(total=9, not_tagged=7, eligible=0, not_tagged_without_expiry=7), 0),
])
async def test_what_is_not_yet_eligible_is_the_rest(monkeypatch, sums, expect):
    async def fetch_one(*_a):
        return {**sums, "eligible_with_email": 0, "eligible_with_ip": 0}

    monkeypatch.setattr(clear.database, "fetch_one", fetch_one)
    if IS_POSTGRES:
        async def execute(*_a):
            return None

        monkeypatch.setattr(clear.database, "execute", execute)
    assert (await clear._counts())["not_tagged_not_yet_eligible"] == expect


@pytest.mark.parametrize("batch", ["1", "1000"])
def test_the_batch_bounds_are_inclusive(batch):
    assert clear._parse([*ENV, "--batch", batch]).batch == int(batch)


async def test_one_batch_takes_only_rows_in_clear_past_use_wherever_they_lie():
    """Both filters, with the rows they must skip FIRST, where a pick by id would take them."""
    kept = [await put(tag(), expired_minutes_ago=9000), await put("000001", expired_minutes_ago=40),
            await put("000002"), await put(tag())]
    gone = [await put("000003", expired_minutes_ago=100), await put("", expired_minutes_ago=100)]
    assert await clear._delete_batch(1) == 1
    assert await ids() == kept + gone[1:]
    assert await clear._delete_batch(1000) == 1
    assert await ids() == kept
    assert await clear._delete_batch(1000) == 0


async def test_rows_in_clear_without_an_expiry_are_named_and_refused(capsys, monkeypatch):
    await _backlog()
    real = clear._counts

    async def one_without():  # the column is NOT NULL in the model; prod's is not known to be
        counts = await real()
        return {**counts, "not_tagged": counts["not_tagged"] + 1, "not_tagged_without_expiry": 1}

    monkeypatch.setattr(clear, "_counts", one_without)
    before = await rows()
    assert await clear.run(apply=True, expect_rows=5, batch=200) == 2
    assert await rows() == before
    assert _events(capsys)[1][-1]["reason"] == "rows_in_clear_have_no_expiry"
