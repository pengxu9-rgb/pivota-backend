"""The card step's consent POST (routes/agent_internal_commerce_purchases.record_purchase_consent) against the expiry sweep on
another connection, on Postgres, through the REAL route on an app of its own: the sweep runs between any two of the POST's
statements and never ends a purchase whose buyer has just accepted. MUST NOT IMPORT `main` (the gate is one process).
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_a2a_rail_card_consent import AGENT, PRIVACY, TERMS, _consent, _db, _row, _waiting, gate_on, ledger  # noqa: F401
from tests.test_a2a_rail_worker import EMAIL, token_step_on  # noqa: F401

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)
KEY = "agenpas_consent_write_test_key_0123456789ab"


@pytest.fixture
def route(monkeypatch, gate_on):  # noqa: F811
    import db.agent_purchase_ledger as purchases
    from routes import agent_internal_commerce_purchases as internal
    from services.payment_orchestration import purchase_consent
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    monkeypatch.setenv(internal.CONSENT_KEY_ENV, KEY)
    monkeypatch.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    return monkeypatch


async def _post(pid):
    import httpx
    from fastapi import FastAPI
    from routes import agent_internal_commerce_purchases as internal
    from services.payment_orchestration import purchase_consent
    app = FastAPI()
    app.include_router(internal.consent_router)
    issued = purchase_consent.issued_at_text(datetime.now(timezone.utc) - timedelta(seconds=10))
    body = {"step": "card_binding", "issued_at": issued, "terms_version": TERMS, "privacy_version": PRIVACY,
            "offer_id": purchase_consent.offer_id(purchase_consent.config(), agent_id=AGENT, rail="a2a", rail_purchase_id=pid,
                                                  step="card_binding", epoch=0, issued_at=issued)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.post(f"/agent/internal/commerce/purchases/{pid}/consents", json=body,
                               headers={"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT})


async def _overdue_in(pid, seconds):
    from db.database import database
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = clock_timestamp() + (:s * interval '1 second')"
                           " WHERE id = :i", {"s": seconds, "i": pid})


class Sweeper:
    """The expiry sweep, both statements of it, on a connection of its own."""

    def __init__(self):
        self.ended = []

    async def start(self):
        import asyncpg
        conn = await asyncpg.connect(DATABASE_URL)

        async def run():
            try:
                for sql in (ledger._EXPIRE_WITH_CONSENT_SQL, ledger._EXPIRE_SQL):
                    sql = (sql.replace(":max_age_seconds", "86400").replace(":max_lifetime_seconds", "172800")
                           .replace(":limit", "100"))
                    self.ended += [r["id"] for r in await conn.fetch(sql)]
            finally:
                await conn.close()
        self.task = asyncio.ensure_future(run())
        await asyncio.sleep(0.4)  # it has run, or it waits on the row


@pytest.mark.parametrize("between", ["before the consent", "after the consent", "after the deadline"])
async def test_the_sweep_between_the_posts_statements_never_ends_an_accepting_purchase(route, between):
    from routes import agent_internal_commerce_purchases as internal
    pid = await _waiting()
    sweeper = Sweeper()
    record, accept = internal.consents_db.record, ledger.accept_card_consent

    async def recording(**kw):
        if between == "before the consent":
            await _sweep_now()
        out = await record(**kw)
        if between == "after the consent":
            await _sweep_now()
        return out

    async def accepting(*a, **k):
        out = await accept(*a, **k)
        if between == "after the deadline":
            await _sweep_now()
        return out

    async def _sweep_now():
        await asyncio.sleep(0.5)  # the deadline passes while the POST is in flight
        await sweeper.start()

    route.setattr(internal.consents_db, "record", recording)
    route.setattr(ledger, "accept_card_consent", accepting)
    await _overdue_in(pid, 0.35)
    answer = await _post(pid)
    assert answer.status_code == 201, answer.text
    await asyncio.wait_for(sweeper.task, 10)
    row = await _row(pid)
    assert sweeper.ended == [] and (row["state"], row["buyer_email"]) == ("needs_payment_method", EMAIL), between
    left = (row["buyer_action_expires_at"] - datetime.now(timezone.utc)).total_seconds()
    assert 580 <= left <= 601


async def test_a_sweep_that_got_there_first_ends_it_and_the_post_still_answers(route):
    from services.payment_orchestration import a2a_expiry
    pid = await _waiting()
    await _overdue_in(pid, -5)
    assert await a2a_expiry.expire_overdue_purchases() == 1
    answer = await _post(pid)
    assert answer.status_code == 409  # no longer in the step
    assert (await _row(pid))["last_error_code"] == ledger.CARD_CONSENT_EXPIRED


async def test_two_posts_at_once_are_one_consent_and_neither_waits_for_ever(route):
    from db.database import database
    pid = await _waiting()
    # Each in a context of its own, as two requests are: `databases` keeps a connection in a ContextVar, which tasks of one test
    # would share (and two transactions on one connection end out of order).
    import contextvars
    tasks = [asyncio.create_task(_post(pid), context=contextvars.Context()) for _ in range(4)]
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 20)
    assert sorted(a.status_code for a in answers) == [200, 200, 200, 201]
    rows = await database.fetch_all("SELECT id FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})
    assert len(rows) == 1


async def _locked(pid):
    import asyncpg
    other = await asyncpg.connect(DATABASE_URL)
    await other.execute("BEGIN")
    await other.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pid)
    return other


async def _consents(pid):
    from db.database import database
    return await database.fetch_all("SELECT id FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})


async def test_a_row_somebody_else_holds_is_not_waited_for_longer_than_two_seconds(route):
    """The real lock, the real limit, no statement timeout to help: 503 with Retry-After and nothing recorded. Retries give one
    consent, and the wait's deadline with it."""
    import time
    pid = await _waiting()
    await _overdue_in(pid, 60)
    other = await _locked(pid)
    try:
        t0 = time.monotonic()
        answer = await asyncio.wait_for(_post(pid), 10)
        took = time.monotonic() - t0
        assert (answer.status_code, answer.json(), answer.headers["retry-after"]) == (503, {"error": "temporarily_unavailable"}, "2")
        assert 1.8 <= took <= 3.5 and await _consents(pid) == []
    finally:
        await other.execute("ROLLBACK")
        await other.close()
    assert [(await _post(pid)).status_code for _ in range(2)] == [201, 200] and len(await _consents(pid)) == 1
    left = ((await _row(pid))["buyer_action_expires_at"] - datetime.now(timezone.utc)).total_seconds()
    assert 580 <= left <= 601


async def test_a_lock_let_go_in_time_is_waited_for(route):
    pid = await _waiting()
    other = await _locked(pid)

    async def let_go():
        await asyncio.sleep(0.6)
        await other.execute("ROLLBACK")
        await other.close()
    task = asyncio.ensure_future(let_go())
    answer = await asyncio.wait_for(_post(pid), 10)
    await task
    assert answer.status_code == 201 and len(await _consents(pid)) == 1


async def test_the_limit_is_the_transactions_own(route):
    """Nothing is left on the connection: the pool's next user waits as it always did."""
    from db.database import database
    from routes import agent_internal_commerce_purchases as internal
    seen = []
    real = internal.consents_db.record

    async def record(**kw):
        seen.append((await database.fetch_one("SELECT current_setting('lock_timeout') AS t"))["t"])
        return await real(**kw)
    route.setattr(internal.consents_db, "record", record)
    before = (await database.fetch_one("SELECT current_setting('lock_timeout') AS t"))["t"]
    assert (await _post(await _waiting())).status_code == 201
    assert seen == ["2s"] and (await database.fetch_one("SELECT current_setting('lock_timeout') AS t"))["t"] == before != "2s"
    # On one connection, held: the pool resets one it takes back, which would hide a limit that outlives the transaction.
    async with database.connection():
        async with database.transaction():
            await ledger.bound_lock_waits(2000)
            assert (await database.fetch_one("SELECT current_setting('lock_timeout') AS t"))["t"] == "2s"
        assert (await database.fetch_one("SELECT current_setting('lock_timeout') AS t"))["t"] == before
    for bad in (0, -1, 60001, True, "2000", None, 1.5):
        with pytest.raises(ValueError):
            await ledger.bound_lock_waits(bad)


async def test_a_hold_that_cannot_be_taken_never_loses_the_consent(route):
    """Another transaction sits on the row: the hold is cut short by the statement's own limit, the consent still lands."""
    import asyncpg
    from db.database import database
    pid = await _waiting()
    other = await asyncpg.connect(DATABASE_URL)
    await other.execute("BEGIN")
    await other.execute("SELECT 1 FROM a2a_rail_purchases WHERE id = $1 FOR UPDATE", pid)
    real = ledger.hold_card_consent_wait

    async def limited(*a, **k):
        await database.execute("SET LOCAL statement_timeout = '400ms'")
        return await real(*a, **k)

    async def skipped(*a, **k):
        return False
    route.setattr(ledger, "hold_card_consent_wait", limited)
    route.setattr(ledger, "accept_card_consent", skipped)
    try:
        answer = await asyncio.wait_for(_post(pid), 10)
    finally:
        await other.execute("ROLLBACK")
        await other.close()
    assert answer.status_code == 201, answer.text
    rows = await database.fetch_all("SELECT id FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})
    assert len(rows) == 1


async def test_the_hold_changes_nothing_and_is_for_a_waiting_row_of_its_agent():
    pid = await _waiting()
    before = await _row(pid)
    assert await ledger.hold_card_consent_wait(pid, AGENT) is True and await _row(pid) == before
    assert await ledger.hold_card_consent_wait(pid, "agent_other") is False
    assert await ledger.hold_card_consent_wait("not-an-id", AGENT) is False
    # Its own row only, and only while it waits.
    await _waiting()
    from db.database import database
    held = await database.fetch_all(ledger._HOLD_CARD_CONSENT_WAIT_SQL, {"id": pid, "agent_id": AGENT})
    assert [r["id"] for r in held] == [pid]
    for column, value in (*[("state", v) for v in sorted(ledger.PURCHASE_STATES - {"needs_payment_method"})],
                          ("buyer_action_kind", "card_binding"), ("buyer_action_url", "https://x.example/p")):
        await database.execute(f"UPDATE a2a_rail_purchases SET {column} = :v WHERE id = :i", {"v": value, "i": pid})
        assert await ledger.hold_card_consent_wait(pid, AGENT) is False, (column, value)
        await database.execute(f"UPDATE a2a_rail_purchases SET {column} = :v WHERE id = :i", {"v": before[column], "i": pid})
    assert await ledger.hold_card_consent_wait(pid, AGENT) is True


async def test_this_module_does_not_import_main():
    import sys
    assert "main" not in sys.modules
