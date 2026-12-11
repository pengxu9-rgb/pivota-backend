"""Production's sandbox links (db/sandbox_agent_links.py + routes/agent_sandbox.py setup) on a REAL Postgres.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_agent_sandbox_links_postgres.py

Design rev 2.3, 4.1 [R] Production: the link is written in a short transaction, with no HTTP call inside, that
takes pg_advisory_xact_lock(<link class>, user_id), counts the user's active links and inserts with ON CONFLICT
DO NOTHING on the one-active-per-app index. The tests here are the design's production-side ones:
  * two concurrent first visits for one app -> one sandbox agent (the fake sandbox honours idempotency like the
    real one), one link, the key in exactly one answer;
  * a user at 2 links with concurrent first visits for 2 more apps ends at 3; a user at 3 can't make a 4th;
  * the per-user lock is taken before the count (a held lock blocks record_link, on an advisory-lock wait);
  * no transaction is open while the sandbox is called; production stores no key, hash or prefix.

Each test gets a throwaway database (made from DATABASE_URL's server, dropped after) with migration 313 applied
exactly as the gated one-off applies it (the whole file, one simple-query batch), plus a two-column stand-in for
`agents` (the setup route reads the app's name from it).
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = urllib.parse.urlsplit(DATABASE_URL).path.lstrip("/")

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

_REPO = Path(__file__).resolve().parents[1]
MIGRATION = _REPO / "db/migrations/313_sandbox_agent_links.sql"
USER = 42
NOW = 1_800_000_000


def _dsn(name: str) -> str:
    parts = urllib.parse.urlsplit(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    return urllib.parse.urlunsplit(parts._replace(path="/" + name))


def _socket_host(dsn: str) -> Dict[str, str]:
    """`databases` hands asyncpg the URL's hostname, which can't carry a unix-socket path
    (postgresql://user@%2Fpath%2Fto%2Fsock/db); give it the decoded path explicitly."""
    host = urllib.parse.unquote(urllib.parse.urlsplit(dsn).netloc.rpartition("@")[2].split(":")[0])
    return {"host": host} if host.startswith("/") else {}


@pytest.fixture
async def pg(monkeypatch):
    """A fresh database with 313 applied; `db.sandbox_agent_links` and the routes use it. Dropped after."""
    import asyncpg
    import databases

    from db import sandbox_agent_links
    from routes import agent_sandbox

    name = f"{_DBNAME}_links_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(_dsn("postgres"))
    await admin.execute(f'CREATE DATABASE "{name}"')
    raw = await asyncpg.connect(_dsn(name))
    await raw.execute(MIGRATION.read_text("utf-8"))
    await raw.execute("CREATE TABLE public.agents (agent_id VARCHAR(50) PRIMARY KEY, agent_name TEXT)")
    db = databases.Database(_dsn(name), min_size=1, max_size=12, **_socket_host(_dsn(name)))
    await db.connect()
    monkeypatch.setattr(sandbox_agent_links, "database", db)
    monkeypatch.setattr(agent_sandbox, "database", db)

    class PG:
        pass

    p = PG()
    p.db, p.raw, p.name = db, raw, name
    try:
        yield p
    finally:
        await db.disconnect()
        await raw.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


def _agent(i: int) -> str:
    return "agent_%016x" % i


async def _links(raw) -> List[Dict[str, Any]]:
    return [dict(r) for r in await raw.fetch(
        "SELECT prod_agent_id, user_id, sandbox_agent_id, status FROM public.sandbox_agent_links ORDER BY id")]


def _fresh(coro):
    """A task with an EMPTY context: `databases` keeps its connection in a ContextVar, and a task copied from a
    context that already queried would share that connection (and its transaction) with its siblings."""
    return asyncio.get_running_loop().create_task(coro, context=contextvars.Context())


# --- record_link ------------------------------------------------------------------------------------------


async def test_record_link_outcomes(pg):
    from db import sandbox_agent_links as L

    got = await L.record_link("app_1", USER, _agent(1))
    assert got.outcome == L.INSERTED and got.link["sandbox_agent_id"] == _agent(1) and got.link["user_id"] == USER
    again = await L.record_link("app_1", USER, _agent(2))
    assert again.outcome == L.APP_ALREADY_LINKED and again.link["sandbox_agent_id"] == _agent(1)
    taken = await L.record_link("app_2", USER, _agent(1))
    assert (taken.outcome, taken.link) == (L.SANDBOX_AGENT_TAKEN, None)
    assert (await L.record_link("app_2", USER, _agent(2))).outcome == L.INSERTED
    assert (await L.record_link("app_3", USER, _agent(3))).outcome == L.INSERTED
    full = await L.record_link("app_4", USER, _agent(4))
    assert (full.outcome, full.link) == (L.LIMIT_REACHED, None)
    assert (await L.record_link("app_4", USER + 1, _agent(4))).outcome == L.INSERTED  # another user's own count
    assert await L.count_active_links(USER) == 3
    assert (await L.active_link_for_app("app_2"))["sandbox_agent_id"] == _agent(2)
    assert await L.active_link_for_app("app_9") is None

    # An unlinked link frees its slot and its app, but its sandbox agent is never handed on.
    await pg.raw.execute("UPDATE public.sandbox_agent_links SET status = 'unlinked', unlinked_at = now() "
                         "WHERE prod_agent_id = 'app_1'")
    assert await L.count_active_links(USER) == 2
    assert (await L.record_link("app_1", USER, _agent(1))).outcome == L.SANDBOX_AGENT_TAKEN
    assert (await L.record_link("app_1", USER, _agent(5))).outcome == L.INSERTED


async def test_ten_concurrent_record_links_for_one_user_insert_exactly_three(pg):
    from db import sandbox_agent_links as L

    tasks = [_fresh(L.record_link("app_%d" % i, USER, _agent(i))) for i in range(10)]
    outcomes = [t.outcome for t in await asyncio.gather(*tasks)]
    assert outcomes.count(L.INSERTED) == 3 and outcomes.count(L.LIMIT_REACHED) == 7
    assert await pg.raw.fetchval("SELECT count(*) FROM public.sandbox_agent_links WHERE user_id = $1", USER) == 3


async def test_the_per_user_lock_is_taken_before_anything_is_read(pg):
    """Hold the user's lock from another session: record_link must wait on it, as an advisory-lock wait, and
    insert nothing until it is released. A lock taken after the count would let it read and insert first."""
    from db import sandbox_agent_links as L

    await pg.raw.execute("SELECT pg_advisory_lock($1, $2)", L.LINK_LOCK_CLASS, USER)
    task = _fresh(L.record_link("app_1", USER, _agent(1)))
    try:
        waiting = 0
        for _ in range(50):
            await asyncio.sleep(0.05)
            waiting = await pg.raw.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = $1 AND wait_event_type = 'Lock' "
                "AND wait_event = 'advisory'", pg.name)
            if waiting:
                break
        assert waiting == 1 and not task.done()
        assert await _links(pg.raw) == []
        # Another user is not serialised behind this one.
        assert (await _fresh(L.record_link("app_2", USER + 1, _agent(2)))).outcome == L.INSERTED
    finally:
        await pg.raw.execute("SELECT pg_advisory_unlock($1, $2)", L.LINK_LOCK_CLASS, USER)
    assert (await task).outcome == L.INSERTED


async def test_a_lock_wait_is_bounded(pg):
    from db import sandbox_agent_links as L
    import asyncpg

    await pg.raw.execute("SELECT pg_advisory_lock($1, $2)", L.LINK_LOCK_CLASS, USER)
    try:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(asyncpg.LockNotAvailableError):
            # wait_for: without the lock_timeout this would wait for ever; fail instead of hanging the suite.
            await asyncio.wait_for(_fresh(L.record_link("app_1", USER, _agent(1))), 10)
        assert 2.5 < loop.time() - started < 6
    finally:
        await pg.raw.execute("SELECT pg_advisory_unlock($1, $2)", L.LINK_LOCK_CLASS, USER)
    assert await _links(pg.raw) == []


async def test_another_users_link_landing_first_is_read_back_not_raised(pg):
    """Two users on one app are not serialised by the per-user lock: the one-active-per-app index is. Another
    session inserts the app's link and holds its transaction open; record_link's insert waits on the index,
    then ON CONFLICT DO NOTHING answers nothing and the re-read finds the winner's row."""
    from db import sandbox_agent_links as L

    tx = pg.raw.transaction()
    await tx.start()
    await pg.raw.execute("INSERT INTO public.sandbox_agent_links (prod_agent_id, user_id, sandbox_agent_id) "
                         "VALUES ('app_1', $1, $2)", USER + 1, _agent(1))
    task = _fresh(L.record_link("app_1", USER, _agent(2)))
    await asyncio.sleep(0.3)
    assert not task.done()  # waiting on the other session's unique-index entry
    await tx.commit()
    got = await task
    assert got.outcome == L.APP_ALREADY_LINKED
    assert (got.link["user_id"], got.link["sandbox_agent_id"]) == (USER + 1, _agent(1))
    assert len(await _links(pg.raw)) == 1


# --- the setup route, concurrently, against a fake sandbox ------------------------------------------------


class IdempotentSandbox:
    """agent.create as the sandbox does it: one agent per (owner, idempotency_key); the repeat answers
    already_done without a key. Requests are verified with the contract, then held so they overlap."""

    def __init__(self, raw, dbname, priv, *, delay=0.3):
        from cryptography.hazmat.primitives import serialization

        from services import sandbox_provision_contract as c

        self.c = c
        self.public_keys = c.load_public_keys([priv.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")])
        self.raw, self.dbname, self.delay = raw, dbname, delay
        self.lock = asyncio.Lock()
        self.raw_lock = asyncio.Lock()
        self.agents: Dict[tuple, str] = {}
        self.made: List[str] = []
        self.open_transactions_seen: List[int] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def __call__(self, request):
        import httpx

        token = request.headers["authorization"][len(self.c.BEARER):]
        v = self.c.verify(token, body=request.content, op="agent.create", public_keys=self.public_keys, now=NOW)
        body = json.loads(request.content)
        # No production transaction may be open while the sandbox is being asked.
        async with self.raw_lock:  # one asyncpg connection takes one query at a time
            self.open_transactions_seen.append(await self.raw.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = $1 AND state LIKE 'idle in transaction%'",
                self.dbname))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            async with self.lock:
                k = (v.sub, body["idempotency_key"])
                if k in self.agents:
                    return httpx.Response(200, json={"result": "already_done", "agent_id": self.agents[k],
                                                     "key_id": 1})
                agent = "agent_%016x" % (0xA000 + len(self.made))
                self.agents[k] = agent
                self.made.append(agent)
                key = "ak_test_" + hashlib.sha256(agent.encode()).hexdigest()
                return httpx.Response(200, json={"result": "created", "agent_id": agent, "key": key,
                                                 "key_id": len(self.made), "prefix": key[:12]})
        finally:
            self.in_flight -= 1


@pytest.fixture
def portal(pg, monkeypatch):
    import httpx
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from fastapi import FastAPI

    from routes import agent_sandbox
    from services import sandbox_provision_client as sp
    from utils.auth import get_current_user

    monkeypatch.setenv(sp.ENABLED_ENV, "true")
    priv = ec.generate_private_key(ec.SECP256R1())
    sandbox = IdempotentSandbox(pg.raw, pg.name, priv)
    monkeypatch.setattr(agent_sandbox, "_client", lambda: sp.SandboxProvisionClient(
        base_url="https://sandbox.example.test", signer=lambda d: priv.sign(d, ec.ECDSA(hashes.SHA256())),
        kid="1", transport=httpx.MockTransport(sandbox), clock=lambda: NOW))
    app = FastAPI()
    app.include_router(agent_sandbox.router)
    current = contextvars.ContextVar("user")
    async def _user():
        return current.get()

    app.dependency_overrides[get_current_user] = _user

    async def visit(prod_agent_id: str, user_id: int = USER):
        async def go():
            current.set({"sub": "i", "email": "d@example.com", "role": "agent", "membership_type": "agent",
                         "agent_id": prod_agent_id, "user_id": str(user_id)})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://portal.test") as h:
                return await h.post("/agents/me/sandbox/%s/setup" % prod_agent_id)
        return await _fresh(go())

    return sandbox, visit


async def test_two_concurrent_first_visits_make_one_sandbox_agent_and_one_link(pg, portal):
    sandbox, visit = portal
    await pg.raw.execute("INSERT INTO public.agents VALUES ('app_1', 'App One')")
    first, second = await asyncio.gather(visit("app_1"), visit("app_1"))
    assert sandbox.max_in_flight == 2  # both visits were at the sandbox at once
    assert (first.status_code, second.status_code) == (200, 200)
    answers = [first.json(), second.json()]
    assert len(sandbox.made) == 1
    assert [a["sandbox_agent_id"] for a in answers] == sandbox.made * 2
    with_key = [a for a in answers if a["key"]]
    assert len(with_key) == 1 and with_key[0]["result"] == "created"
    assert [a["result"] for a in answers if not a["key"]] in (["already_done"], ["already_set_up"])
    assert await _links(pg.raw) == [{"prod_agent_id": "app_1", "user_id": USER, "sandbox_agent_id": sandbox.made[0],
                                     "status": "active"}]
    assert sandbox.open_transactions_seen == [0, 0]


async def test_a_user_at_two_links_ends_at_three_whatever_the_concurrency(pg, portal):
    from db import sandbox_agent_links as L

    sandbox, visit = portal
    for i in (1, 2):
        assert (await L.record_link("old_%d" % i, USER, _agent(i))).outcome == L.INSERTED
    answers = await asyncio.gather(*(visit("app_%d" % i) for i in range(3, 7)))
    assert sandbox.max_in_flight >= 2  # visits passed the pre-check together; the locked count decides
    codes = sorted(a.status_code for a in answers)
    assert codes == [200, 409, 409, 409]
    assert all(a.json() == {"detail": {"error": "too_many_agents"}} for a in answers if a.status_code == 409)
    assert await pg.raw.fetchval("SELECT count(*) FROM public.sandbox_agent_links WHERE user_id = $1 "
                                 "AND status = 'active'", USER) == 3


async def test_a_user_at_three_links_cannot_make_a_fourth(pg, portal):
    from db import sandbox_agent_links as L

    sandbox, visit = portal
    for i in (1, 2, 3):
        await L.record_link("old_%d" % i, USER, _agent(i))
    answers = await asyncio.gather(*(visit("app_%d" % i) for i in range(4, 7)))
    assert all((a.status_code, a.json()) == (409, {"detail": {"error": "too_many_agents"}}) for a in answers)
    assert not sandbox.made and len(await _links(pg.raw)) == 3


async def test_production_stores_no_key_hash_or_prefix(pg, portal):
    sandbox, visit = portal
    resp = await visit("app_1")
    key = resp.json()["key"]
    assert key and resp.headers["cache-control"] == "no-store"
    columns = [r["column_name"] for r in await pg.raw.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'sandbox_agent_links' ORDER BY ordinal_position")]
    assert columns == ["id", "prod_agent_id", "user_id", "sandbox_agent_id", "status", "created_at", "unlinked_at"]
    dump = json.dumps([[str(v) for v in r.values()] for r in await pg.raw.fetch(
        "SELECT * FROM public.sandbox_agent_links")])
    for secret in (key, key[:12], hashlib.sha256(key.encode()).hexdigest()):
        assert secret not in dump
    # Nothing else in this database was written either: only the link row exists.
    assert await pg.raw.fetchval("SELECT count(*) FROM public.sandbox_agent_links") == 1
    assert await pg.raw.fetchval("SELECT count(*) FROM public.agents") == 0
