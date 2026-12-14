"""The sandbox provision service (routes/sandbox_provision.py, db/sandbox_provision_store.py) on real Postgres.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_sandbox_provision_postgres.py

Design: the sandbox portal provisioning design, rev 2.3, section 4.1. Each test gets a database
of its own (made on DATABASE_URL's server, dropped after) holding the tables the service touches, built from
the repo's own definitions (the agents model, the api_keys DDL, migrations 193, 224 and 312), and:

  * the service runs as a role with EXACTLY the design's grants (4.1 "DB role [R]") plus USAGE on the three
    serial sequences, through ``server_settings={"role": ...}``: a statement that needs more fails here;
  * an event trigger logs every DDL command any session runs (ddl_command_start), and the service's database
    handle records every statement it sends: "no CREATE/ALTER/DROP during startup or any op" is read off both.

Requests go through the real ASGI app (provision_app.app), signed with the shared contract and a test key.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from services import sandbox_provision_contract as c

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = urlsplit(DATABASE_URL).path.lstrip("/") if _IS_PG else ""

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

_REPO = Path(__file__).resolve().parents[1]
MIGRATIONS = [_REPO / "db/migrations/193_agent_identity_issuers.sql",
              _REPO / "db/migrations/224_reap_agentic_ledger.sql",
              _REPO / "db/migrations/312_sandbox_provision_tables.sql"]
# The api_keys DDL routes/agent_keys.py ensures (the shape the sandbox's restored schema has).
_API_KEYS_DDL = """
    CREATE TABLE IF NOT EXISTS public.api_keys (
        id SERIAL PRIMARY KEY,
        agent_id VARCHAR(255) NOT NULL,
        name VARCHAR(255) NOT NULL,
        key_hash VARCHAR(255) NOT NULL,
        key_prefix VARCHAR(20) NOT NULL,
        status VARCHAR(50) DEFAULT 'active',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_used TIMESTAMP,
        usage_count INTEGER DEFAULT 0,
        UNIQUE(key_hash)
    )
"""
_DDL_CAPTURE = """
CREATE TABLE public.ddl_capture (tag text NOT NULL, username text NOT NULL, at timestamptz DEFAULT clock_timestamp());
CREATE FUNCTION public.ddl_capture_fn() RETURNS event_trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    INSERT INTO public.ddl_capture (tag, username) VALUES (tg_tag, session_user || '/' || current_user);
END;
$fn$;
CREATE EVENT TRIGGER ddl_capture_trg ON ddl_command_start EXECUTE FUNCTION public.ddl_capture_fn();
"""

SECRET = "0123456789abcdef" * 4
PRIV = ec.generate_private_key(ec.SECP256R1())
PEM = PRIV.public_key().public_bytes(serialization.Encoding.PEM,
                                     serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
OPERATOR_AGENT = "agent_00000000feedbeef"
JWKS = json.dumps({"keys": [{"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "kid": "k1"}]}).encode()
_DDL_WORDS = re.compile(r"^\s*(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|COMMENT)\b", re.IGNORECASE)


def _dsn(name: str) -> str:
    parts = urlsplit(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def owner_ref(sub: str) -> str:
    return hmac.new(SECRET.encode(), sub.encode(), hashlib.sha256).hexdigest()


def _recording_class():
    import databases

    class Recording(databases.Database):
        """The service's database handle: a real ``databases.Database`` that records every statement it sends
        (and ``<connect>`` for each connect, whichever path makes it)."""

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.statements = []

        async def execute(self, query, values=None):
            self.statements.append(str(query))
            return await super().execute(query, values)

        async def fetch_one(self, query, values=None):
            self.statements.append(str(query))
            return await super().fetch_one(query, values)

        async def fetch_all(self, query, values=None):
            self.statements.append(str(query))
            return await super().fetch_all(query, values)

        async def fetch_val(self, query, values=None, column=0):
            self.statements.append(str(query))
            return await super().fetch_val(query, values, column=column)

        async def execute_many(self, query, values):
            self.statements.append(str(query))
            return await super().execute_many(query, values)

        async def connect(self):
            self.statements.append("<connect>")
            return await super().connect()

    return Recording


class Env:
    def __init__(self, admin, svc, name, role):
        self.admin, self.svc, self.name, self.role = admin, svc, name, role
        self.client = None
        self.jtis = 0

    async def call(self, op, doc, *, sub="u:1", token_op=None, jti=None, now=None, body=None, token=None):
        raw = c.canonical_json(doc) if body is None else body
        if token is None:
            self.jtis += 1
            claims = c.build_claims(op=token_op or op, sub=sub, body=raw, now=int(now or __import__("time").time()),
                                    jti=jti or ("jti-%s-%06d" % (uuid.uuid4().hex[:12], self.jtis)))
            token = c.sign(claims, lambda data: PRIV.sign(data, ec.ECDSA(hashes.SHA256())))
        # Each request in a task with an EMPTY context, as uvicorn serves it: `databases` keeps a task's
        # connection in a ContextVar, which a task created here would otherwise inherit from this test's own.
        post = self.client.post(c.op_path(op), content=raw, headers={"Authorization": "Bearer " + token})
        return await asyncio.get_running_loop().create_task(post, context=contextvars.Context())

    async def ok(self, op, doc, **kw):
        r = await self.call(op, doc, **kw)
        assert r.status_code == 200, (r.status_code, r.text)
        return r.json()

    async def refused(self, op, doc, code, status, **kw):
        r = await self.call(op, doc, **kw)
        assert (r.status_code, r.json()) == (status, {"error": code}), r.text
        return r

    async def count(self, sql, *args):
        return await self.admin.fetchval(sql, *args)

    async def ddl_seen(self):
        return [tuple(r) for r in await self.admin.fetch("SELECT tag, username FROM public.ddl_capture")]


@pytest.fixture
async def env(monkeypatch):
    import asyncpg
    import databases
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    import db.agents as agents_db
    import provision_app
    from routes import sandbox_provision as route

    name = f"{_DBNAME}_sbprov_{uuid.uuid4().hex[:8]}"
    role = f"sbprov_svc_{uuid.uuid4().hex[:8]}"
    server = await asyncpg.connect(_dsn("postgres"))
    await server.execute(f'CREATE DATABASE "{name}"')
    admin = await asyncpg.connect(_dsn(name))
    svc = None
    try:
        await admin.execute(str(CreateTable(agents_db.agents, if_not_exists=True).compile(dialect=postgresql.dialect())))
        for index in agents_db.agents.indexes:
            await admin.execute(str(CreateIndex(index, if_not_exists=True).compile(dialect=postgresql.dialect())))
        await admin.execute(_API_KEYS_DDL)
        for f in MIGRATIONS:
            await admin.execute(f.read_text("utf-8"))
        await admin.execute(f'CREATE ROLE "{role}" NOLOGIN')
        await admin.execute(f"""
            GRANT USAGE ON SCHEMA public TO "{role}";
            GRANT SELECT, INSERT, UPDATE ON public.agents, public.api_keys, public.agent_identity_issuers TO "{role}";
            GRANT SELECT, INSERT ON public.sandbox_agent_owners TO "{role}";
            GRANT SELECT, INSERT, DELETE ON public.provision_requests, public.provision_idempotency TO "{role}";
            GRANT SELECT ON public.reap_agentic_purchases TO "{role}";
            GRANT USAGE ON SEQUENCE public.agents_id_seq, public.api_keys_id_seq,
                public.agent_identity_issuers_id_seq TO "{role}";
        """)
        await admin.execute(_DDL_CAPTURE)
        svc = _recording_class()(_dsn(name), server_settings={"role": role}, min_size=1, max_size=6)
        await svc.connect()
        monkeypatch.setattr(route, "database", svc)
        monkeypatch.setenv("SANDBOX_PROVISION_ENABLED", "true")
        monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_1", PEM)
        monkeypatch.delenv("SANDBOX_PROVISION_PUBLIC_KEY_2", raising=False)
        monkeypatch.setenv("SANDBOX_PROVISION_OWNER_SECRET", SECRET)
        for setting in route.REFUSED_AGENT_ID_SETTINGS:
            monkeypatch.delenv(setting, raising=False)
        e = Env(admin, svc, name, role)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=provision_app.app),
                                     base_url="http://provision.test") as client:
            e.client = client
            yield e
    finally:
        if svc is not None and svc.is_connected:
            await svc.disconnect()
        await admin.close()
        await server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await server.execute(f'DROP ROLE IF EXISTS "{role}"')
        await server.close()


async def _operator_agent(e, agent_id=OPERATOR_AGENT):
    """What scripts/sandbox/register_partner_agent.py makes: an agent and a key, and NO owner row."""
    await e.admin.execute(
        "INSERT INTO agents (agent_id, agent_name, agent_type, api_key, api_key_hash, is_active) "
        "VALUES ($1, 'Partner', 'basic', $2, $3, TRUE)", agent_id, "hashed-only:" + agent_id, "f" * 64)
    return await e.admin.fetchval(
        "INSERT INTO api_keys (agent_id, name, key_hash, key_prefix, status) "
        "VALUES ($1, 'sandbox partner key', $2, 'ak_test_ab', 'active') RETURNING id", agent_id, "e" * 64)


async def _new_agent(e, sub="u:1", idem=None):
    return await e.ok("agent.create", {"name": "My app", "idempotency_key": idem or ("app-" + uuid.uuid4().hex[:12])},
                      sub=sub)


async def _snapshot(e):
    rows = []
    for table in ("agents", "api_keys", "agent_identity_issuers", "sandbox_agent_owners", "provision_idempotency"):
        rows.append(sorted(tuple(map(str, r)) for r in await e.admin.fetch(f"SELECT * FROM public.{table}")))
    return rows


# --- agent.create ---------------------------------------------------------------------------------------------


async def test_agent_create_makes_the_agent_its_owner_row_and_one_key_shown_once(env, monkeypatch):
    r = await env.call("agent.create", {"name": "  My app  ", "idempotency_key": "app-1:first"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    out = r.json()
    assert out["result"] == "created" and set(out) == {"result", "agent_id", "key", "key_id", "prefix"}
    assert c.AGENT_ID_RE.match(out["agent_id"]) and c.TEST_KEY_RE.match(out["key"])
    assert out["prefix"] == out["key"][:10]
    key_hash = hashlib.sha256(out["key"].encode()).hexdigest()
    agent = await env.admin.fetchrow("SELECT * FROM agents WHERE agent_id = $1", out["agent_id"])
    assert (agent["agent_name"], agent["agent_type"], agent["is_active"]) == ("My app", "basic", True)
    assert agent["api_key"] == "redacted:" + out["agent_id"]  # a marker the auth lookups refuse, never a key
    assert agent["api_key_hash"] == key_hash
    key = await env.admin.fetchrow("SELECT * FROM api_keys WHERE agent_id = $1", out["agent_id"])
    assert (key["id"], key["key_hash"], key["key_prefix"], key["status"]) == (out["key_id"], key_hash,
                                                                              out["key"][:10], "active")
    assert await env.count("SELECT owner_ref FROM sandbox_agent_owners WHERE agent_id = $1",
                           out["agent_id"]) == owner_ref("u:1")
    idem = await env.admin.fetchrow("SELECT * FROM provision_idempotency")
    assert dict(idem) | {"created_at": None} == {
        "owner_ref": owner_ref("u:1"), "op": "agent.create", "idempotency_key": "app-1:first",
        "agent_id": out["agent_id"], "key_id": None, "request_sha256": c.request_fingerprint("agent.create"),
        "created_at": None}
    # Nothing stored anywhere but api_keys/agents carries the key, its hash or its prefix.
    for table in ("provision_idempotency", "provision_requests", "sandbox_agent_owners"):
        dump = json.dumps([list(map(str, r)) for r in await env.admin.fetch(f"SELECT * FROM {table}")])
        assert out["key"] not in dump and key_hash not in dump and out["key"][:10] not in dump

    # The key authenticates through the real lookup the sandbox web uses.
    from collections import OrderedDict

    import databases

    import db.agents as agents_db

    reader = databases.Database(_dsn(env.name))
    await reader.connect()
    try:
        monkeypatch.setattr(agents_db, "database", reader)
        monkeypatch.setattr(agents_db, "IS_POSTGRES", True)
        monkeypatch.setattr(agents_db, "_AGENT_AUTH_KEY_TABLE_MODE", "auto")
        monkeypatch.setattr(agents_db, "_AGENT_AUTH_KEY_TABLE_CACHE", {"table": None, "expires_at": 0.0})
        monkeypatch.setattr(agents_db, "_AGENT_AUTH_CACHE", OrderedDict())
        found = await agents_db.get_agent_by_key(out["key"])
        assert found and found["agent_id"] == out["agent_id"]
        assert await agents_db.get_agent_by_key("redacted:" + out["agent_id"]) is None
    finally:
        await reader.disconnect()


async def test_a_repeated_idempotency_key_answers_already_done_with_the_stored_ids_and_no_key(env):
    first = await env.ok("agent.create", {"name": "My app", "idempotency_key": "app-1:first"})
    again = await env.ok("agent.create", {"name": "Renamed app", "idempotency_key": "app-1:first"})
    assert again == {"result": "already_done", "agent_id": first["agent_id"], "key_id": first["key_id"]}
    assert await env.count("SELECT count(*) FROM agents") == 1
    assert await env.count("SELECT count(*) FROM api_keys") == 1


async def test_another_owners_identical_idempotency_key_is_its_own_record(env):
    a = await env.ok("agent.create", {"name": "A", "idempotency_key": "app-1:first"}, sub="u:1")
    b = await env.ok("agent.create", {"name": "B", "idempotency_key": "app-1:first"}, sub="u:2")
    assert a["result"] == b["result"] == "created" and a["agent_id"] != b["agent_id"]
    assert await env.count("SELECT count(*) FROM provision_idempotency") == 2


async def test_the_fourth_agent_is_refused_and_a_known_key_still_answers(env):
    made = [await _new_agent(env, idem="app-%d:first" % i) for i in range(3)]
    await env.refused("agent.create", {"name": "x", "idempotency_key": "app-9:first"}, "too_many_agents", 409)
    again = await env.ok("agent.create", {"name": "x", "idempotency_key": "app-0:first"})
    assert again["result"] == "already_done" and again["agent_id"] == made[0]["agent_id"]
    assert await env.count("SELECT count(*) FROM sandbox_agent_owners") == 3
    other = await _new_agent(env, sub="u:2")  # the limit is per owner
    assert other["result"] == "created"


async def test_two_concurrent_creates_at_two_agents_make_exactly_one(env, monkeypatch):
    """Design 4.1 [R]: the count and the insert run under the owner's advisory lock. A slowed insert makes the
    race certain without it: both requests would count 2 before either inserted."""
    from db import sandbox_provision_store as store

    await _new_agent(env)
    await _new_agent(env)
    real = store._insert_agent

    async def slow_insert(db, **kw):
        await asyncio.sleep(0.3)
        return await real(db, **kw)

    monkeypatch.setattr(store, "_insert_agent", slow_insert)
    rs = await asyncio.gather(env.call("agent.create", {"name": "x", "idempotency_key": "race-1:aaaa"}),
                              env.call("agent.create", {"name": "y", "idempotency_key": "race-2:bbbb"}))
    answers = sorted((r.status_code, r.json().get("result") or r.json().get("error")) for r in rs)
    assert answers == [(200, "created"), (409, "too_many_agents")]
    assert await env.count("SELECT count(*) FROM sandbox_agent_owners WHERE owner_ref = $1", owner_ref("u:1")) == 3


async def test_two_concurrent_first_visits_with_one_key_make_one_agent(env, monkeypatch):
    from db import sandbox_provision_store as store

    real = store._insert_agent

    async def slow_insert(db, **kw):
        await asyncio.sleep(0.3)
        return await real(db, **kw)

    monkeypatch.setattr(store, "_insert_agent", slow_insert)
    doc = {"name": "My app", "idempotency_key": "app-7:first"}
    rs = await asyncio.gather(env.call("agent.create", doc), env.call("agent.create", doc))
    results = sorted(r.json()["result"] for r in rs)
    assert results == ["already_done", "created"]
    assert len({r.json()["agent_id"] for r in rs}) == 1
    assert sum("key" in r.json() for r in rs) == 1
    assert await env.count("SELECT count(*) FROM agents") == 1


async def test_a_minted_id_that_exists_is_never_adopted(env, monkeypatch):
    """A forced collision with an operator-made agent (no owner row), an orphaned key, an issuer and a purchase
    under the id, and another owner's agent: each id is skipped, the next fresh id is used, nothing old moves."""
    from db import sandbox_provision_store as store

    theirs = await _new_agent(env, sub="u:2")
    await _operator_agent(env)
    orphan, issuer_only, purchase_only, owner_only = ("agent_" + d * 16 for d in "abce")
    await env.admin.execute("INSERT INTO sandbox_agent_owners (agent_id, owner_ref) VALUES ($1, $2)",
                            owner_only, owner_ref("u:9"))
    await env.admin.execute("INSERT INTO api_keys (agent_id, name, key_hash, key_prefix) VALUES ($1,'k',$2,'p')",
                            orphan, "d" * 64)
    await env.admin.execute("INSERT INTO agent_identity_issuers (agent_id, issuer, jwks_uri, audience) "
                            "VALUES ($1, 'https://idp.example', 'https://idp.example/jwks', 'aud')", issuer_only)
    await env.admin.execute("INSERT INTO reap_agentic_purchases (id, buyer_ref, agent_id, state) "
                            "VALUES ('rp_1', 'b', $1, 'failed')", purchase_only)
    before = await _snapshot(env)
    fresh = "agent_0123456789abcdef"
    ids = iter([OPERATOR_AGENT, theirs["agent_id"], fresh])
    monkeypatch.setattr(store, "mint_agent_id", lambda: next(ids))
    out = await env.ok("agent.create", {"name": "Mine", "idempotency_key": "app-1:first"})
    assert out["agent_id"] == fresh
    assert await env.count("SELECT count(*) FROM sandbox_agent_owners WHERE agent_id = $1", OPERATOR_AGENT) == 0
    assert await env.count("SELECT owner_ref FROM sandbox_agent_owners WHERE agent_id = $1",
                           theirs["agent_id"]) == owner_ref("u:2")
    for agent_id in (orphan, issuer_only, purchase_only, owner_only):
        ids = iter([agent_id, agent_id, agent_id])
        monkeypatch.setattr(store, "mint_agent_id", lambda: next(ids))
        await env.refused("agent.create", {"name": "x", "idempotency_key": "app-%s:x" % agent_id[-4:]},
                          "try_again", 503, sub="u:3")
    after = await _snapshot(env)
    # Only the fresh agent's rows were added; every row that was there is unchanged.
    for old, new in zip(before, after):
        assert set(old) <= set(new)
    assert await env.count("SELECT count(*) FROM api_keys WHERE agent_id = $1", OPERATOR_AGENT) == 1
    assert await env.count("SELECT count(*) FROM sandbox_agent_owners WHERE owner_ref = $1", owner_ref("u:3")) == 0
    for agent_id in (orphan, issuer_only, purchase_only, owner_only):
        assert await env.count("SELECT count(*) FROM agents WHERE agent_id = $1", agent_id) == 0


async def test_a_collision_after_the_owner_row_undoes_that_try_only(env, monkeypatch):
    """The agents row appears between the taken check and the agents insert (a racer, played here by a trigger
    on the owner insert): that try's owner row is undone with it (a savepoint), the next fresh id is used."""
    from db import sandbox_provision_store as store

    raced, fresh = "agent_" + "9" * 16, "agent_0123456789abcdef"
    await env.admin.execute(f"""
        CREATE FUNCTION public.racer() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
        BEGIN
            IF NEW.agent_id = '{raced}' THEN
                INSERT INTO public.agents (agent_id, agent_name, agent_type, api_key, api_key_hash, is_active)
                VALUES (NEW.agent_id, 'Racer', 'basic', 'redacted:' || NEW.agent_id, repeat('f', 64), TRUE);
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER racer BEFORE INSERT ON public.sandbox_agent_owners FOR EACH ROW EXECUTE FUNCTION public.racer();
    """)
    ids = iter([raced, fresh])
    monkeypatch.setattr(store, "mint_agent_id", lambda: next(ids))
    out = await env.ok("agent.create", {"name": "Mine", "idempotency_key": "app-1:first"})
    assert out["agent_id"] == fresh
    assert await env.count("SELECT count(*) FROM sandbox_agent_owners WHERE agent_id = $1", raced) == 0
    assert await env.count("SELECT count(*) FROM api_keys WHERE agent_id = $1", raced) == 0
    assert [r["agent_id"] for r in await env.admin.fetch("SELECT agent_id FROM sandbox_agent_owners")] == [fresh]


async def test_three_collisions_refuse_and_write_nothing(env, monkeypatch):
    from db import sandbox_provision_store as store

    await _operator_agent(env)
    monkeypatch.setattr(store, "mint_agent_id", lambda: OPERATOR_AGENT)
    before = await _snapshot(env)
    await env.refused("agent.create", {"name": "x", "idempotency_key": "app-1:first"}, "try_again", 503)
    assert await _snapshot(env) == before


async def test_ids_on_the_never_lists_are_skipped(env, monkeypatch):
    from db import sandbox_provision_store as store

    listed = ["agent_" + d * 16 for d in "123"]
    for setting, agent_id in zip(("A2A_RAIL_PILOT_AGENT_IDS", "ISSUING_AGENT_EXCLUDED_AGENT_IDS",
                                  "ISSUING_ASSERTION_VOUCHER_AGENT_IDS"), listed):
        monkeypatch.setenv(setting, "agent_ffffffffffffffff, %s" % agent_id)
    for agent_id in listed:
        ids = iter([agent_id, "agent_0123456789abcdef" if agent_id == listed[0] else agent_id, agent_id])
        monkeypatch.setattr(store, "mint_agent_id", lambda: next(ids))
        r = await env.call("agent.create", {"name": "x", "idempotency_key": "app-%s:x" % agent_id[-3:]})
        if agent_id == listed[0]:
            assert r.json()["agent_id"] == "agent_0123456789abcdef"
        else:
            assert (r.status_code, r.json()) == (503, {"error": "try_again"})
    assert await env.count("SELECT count(*) FROM agents WHERE agent_id = ANY($1::text[])", listed) == 0


# --- ownership ------------------------------------------------------------------------------------------------


def _op_docs(agent_id, key_id=1):
    return [
        ("key.list", {"agent_id": agent_id}),
        ("key.create", {"agent_id": agent_id, "idempotency_key": "key-1:first"}),
        ("key.revoke", {"agent_id": agent_id, "key_id": key_id}),
        ("issuer.put", {"agent_id": agent_id, "issuer": "https://idp.example", "jwks_uri": "https://idp.example/j",
                        "audience": "aud"}),
        ("issuer.delete", {"agent_id": agent_id, "issuer_id": 1}),
        ("readiness.get", {"agent_id": agent_id}),
    ]


async def test_every_op_on_an_operator_made_agent_is_refused_not_owner(env, monkeypatch):
    from services import pinned_fetch

    async def never(url, *, refuse_prod_targets):
        raise AssertionError("no fetch for an agent the caller does not own")

    monkeypatch.setattr(pinned_fetch, "fetch", never)
    key_id = await _operator_agent(env)
    await env.admin.execute("INSERT INTO agent_identity_issuers (agent_id, issuer, jwks_uri, audience) "
                            "VALUES ($1, 'https://p.example', 'https://p.example/jwks', 'aud')", OPERATOR_AGENT)
    before = await _snapshot(env)
    for op, doc in _op_docs(OPERATOR_AGENT, key_id):
        await env.refused(op, doc, "not_owner", 403)
    assert await _snapshot(env) == before


async def test_one_owner_cannot_act_on_another_owners_agent(env, monkeypatch):
    from services import pinned_fetch

    async def never(url, *, refuse_prod_targets):
        raise AssertionError("no fetch for an agent the caller does not own")

    monkeypatch.setattr(pinned_fetch, "fetch", never)
    theirs = await _new_agent(env, sub="u:2")
    before = await _snapshot(env)
    for op, doc in _op_docs(theirs["agent_id"], theirs["key_id"]):
        await env.refused(op, doc, "not_owner", 403, sub="u:1")
    await env.refused("key.list", {"agent_id": "agent_9999999999999999"}, "not_owner", 403)  # no such agent
    assert await _snapshot(env) == before


# --- keys -----------------------------------------------------------------------------------------------------


async def test_key_create_list_revoke(env):
    agent = await _new_agent(env)
    aid = agent["agent_id"]
    second = await env.ok("key.create", {"agent_id": aid, "idempotency_key": "key-2:aaaa"})
    assert second["result"] == "created" and c.TEST_KEY_RE.match(second["key"]) and second["agent_id"] == aid
    assert second["prefix"] == second["key"][:10]
    await env.refused("key.create", {"agent_id": aid, "idempotency_key": "key-3:aaaa"}, "too_many_keys", 409)
    await env.admin.execute("UPDATE api_keys SET last_used = '2026-12-11 10:00:00' WHERE id = $1", agent["key_id"])
    listed = await env.ok("key.list", {"agent_id": aid})
    assert listed["result"] == "ok"
    assert [(k["key_id"], k["prefix"], k["status"]) for k in listed["keys"]] == [
        (agent["key_id"], agent["prefix"], "active"), (second["key_id"], second["prefix"], "active")]
    want = await env.count("SELECT CAST(last_used AS timestamptz) FROM api_keys WHERE id = $1", agent["key_id"])
    assert listed["keys"][0]["last_used"] == want.astimezone(__import__("datetime").timezone.utc).isoformat()
    assert listed["keys"][1]["last_used"] is None and listed["keys"][1]["created_at"]
    assert set(listed["keys"][0]) == {"key_id", "prefix", "status", "created_at", "last_used"}
    assert await env.ok("key.revoke", {"agent_id": aid, "key_id": agent["key_id"]}) == {
        "result": "revoked", "key_id": agent["key_id"]}
    assert (await env.ok("key.revoke", {"agent_id": aid, "key_id": agent["key_id"]}))["result"] == "revoked"
    await env.refused("key.revoke", {"agent_id": aid, "key_id": 999999}, "key_not_found", 404)
    third = await env.ok("key.create", {"agent_id": aid, "idempotency_key": "key-3:aaaa"})
    assert third["result"] == "created"
    statuses = [k["status"] for k in (await env.ok("key.list", {"agent_id": aid}))["keys"]]
    assert statuses == ["revoked", "active", "active"]


async def test_a_key_of_another_agent_of_the_same_owner_is_not_found(env):
    a = await _new_agent(env)
    b = await _new_agent(env)
    await env.refused("key.revoke", {"agent_id": a["agent_id"], "key_id": b["key_id"]}, "key_not_found", 404)
    assert await env.count("SELECT status FROM api_keys WHERE id = $1", b["key_id"]) == "active"


async def test_a_key_idempotency_key_used_for_agent_a_never_answers_for_agent_b(env):
    a = await _new_agent(env)
    b = await _new_agent(env)
    made = await env.ok("key.create", {"agent_id": a["agent_id"], "idempotency_key": "key-1:first"})
    await env.refused("key.create", {"agent_id": b["agent_id"], "idempotency_key": "key-1:first"},
                      "idempotency_key_reused", 409)
    again = await env.ok("key.create", {"agent_id": a["agent_id"], "idempotency_key": "key-1:first"})
    assert again == {"result": "already_done", "agent_id": a["agent_id"], "key_id": made["key_id"]}
    assert await env.count("SELECT count(*) FROM api_keys WHERE agent_id = $1", b["agent_id"]) == 1
    row = await env.admin.fetchrow("SELECT * FROM provision_idempotency WHERE op = 'key.create'")
    assert (row["agent_id"], row["key_id"], row["request_sha256"]) == (
        a["agent_id"], made["key_id"], c.request_fingerprint("key.create", a["agent_id"]))
    # Another owner's identical key is its own record.
    theirs = await _new_agent(env, sub="u:2")
    other = await env.ok("key.create", {"agent_id": theirs["agent_id"], "idempotency_key": "key-1:first"},
                         sub="u:2")
    assert other["result"] == "created"


async def test_two_concurrent_key_creates_at_one_active_key_make_exactly_one(env, monkeypatch):
    from db import sandbox_provision_store as store

    agent = await _new_agent(env)
    real = store._insert_key

    async def slow_insert(db, agent_id, key):
        await asyncio.sleep(0.3)
        return await real(db, agent_id, key)

    monkeypatch.setattr(store, "_insert_key", slow_insert)
    rs = await asyncio.gather(*(env.call("key.create", {"agent_id": agent["agent_id"], "idempotency_key": k})
                                for k in ("key-1:aaaa", "key-2:bbbb")))
    assert sorted(r.status_code for r in rs) == [200, 409]
    assert await env.count("SELECT count(*) FROM api_keys WHERE status = 'active'") == 2


# --- issuers and readiness ------------------------------------------------------------------------------------


async def test_issuer_put_and_delete(env, monkeypatch):
    from services import pinned_fetch

    fetched = []

    async def fake_fetch(url, *, refuse_prod_targets):
        fetched.append((url, refuse_prod_targets))
        return JWKS

    monkeypatch.setattr(pinned_fetch, "fetch", fake_fetch)
    agent = await _new_agent(env)
    aid = agent["agent_id"]
    doc = {"agent_id": aid, "issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks.json",
           "audience": "my-app", "algs": ["ES256"]}
    out = await env.ok("issuer.put", doc)
    # The sandbox's fetch is the prod-refusing mode (the prod-reference host rule and the LB digest list).
    assert out["result"] == "registered" and fetched == [("https://idp.example/jwks.json", True)]
    row = await env.admin.fetchrow("SELECT * FROM agent_identity_issuers WHERE id = $1", out["issuer_id"])
    assert (row["agent_id"], row["status"], row["algs"]) == (aid, "active", ["ES256"])
    assert row["last_jwks_ok_at"] is not None
    again = await env.ok("issuer.put", dict(doc, audience="my-app-2"))
    assert again["issuer_id"] == out["issuer_id"]
    assert await env.count("SELECT audience FROM agent_identity_issuers WHERE id = $1", out["issuer_id"]) == "my-app-2"
    assert (await env.ok("readiness.get", {"agent_id": aid}))["issuer_registered"] is True
    assert await env.ok("issuer.delete", {"agent_id": aid, "issuer_id": out["issuer_id"]}) == {
        "result": "removed", "issuer_id": out["issuer_id"]}
    await env.refused("issuer.delete", {"agent_id": aid, "issuer_id": out["issuer_id"]}, "issuer_not_found", 404)
    assert (await env.ok("readiness.get", {"agent_id": aid}))["issuer_registered"] is False


async def test_issuer_put_refusals(env, monkeypatch):
    from services import pinned_fetch

    answers = {}
    fetched = []

    async def fake_fetch(url, *, refuse_prod_targets):
        fetched.append(url)
        result = answers.get(url, JWKS)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(pinned_fetch, "fetch", fake_fetch)
    monkeypatch.setenv("AGENT_IDENTITY_RESERVED_ISSUERS", "https://accounts.pivota.example")
    mine = (await _new_agent(env))["agent_id"]
    theirs = (await _new_agent(env, sub="u:2"))["agent_id"]
    base = {"issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks.json", "audience": "aud"}
    await env.ok("issuer.put", dict(base, agent_id=theirs), sub="u:2")
    fetched.clear()
    await env.refused("issuer.put", dict(base, agent_id=mine), "issuer_taken", 409)
    assert fetched == []  # an issuer held by another agent is refused before any outbound fetch
    await env.refused("issuer.put", dict(base, agent_id=mine, issuer="https://accounts.pivota.example/"),
                      "invalid_issuer", 422)
    await env.refused("issuer.put", dict(base, agent_id=mine, issuer="https://b.example",
                                         jwks_uri="http://b.example/jwks"), "invalid_jwks_uri", 422)
    await env.refused("issuer.put", dict(base, agent_id=mine, issuer="https://b.example", algs=["HS256"]),
                      "invalid_algs", 422)
    answers["https://c.example/jwks"] = pinned_fetch.PinnedFetchRefused("not_global")
    await env.refused("issuer.put", dict(base, agent_id=mine, issuer="https://c.example",
                                         jwks_uri="https://c.example/jwks"), "jwks_unreachable", 422)
    answers["https://d.example/jwks"] = json.dumps({"keys": [{"kty": "oct", "k": "AAAA"}]}).encode()
    await env.refused("issuer.put", dict(base, agent_id=mine, issuer="https://d.example",
                                         jwks_uri="https://d.example/jwks"), "jwks_unreachable", 422)
    answers["https://e.example/jwks"] = b"not json"
    await env.refused("issuer.put", dict(base, agent_id=mine, issuer="https://e.example",
                                         jwks_uri="https://e.example/jwks"), "jwks_unreachable", 422)
    await env.refused("issuer.put", dict(base, agent_id=mine, extra=1), "bad_request", 400)
    assert await env.count("SELECT count(*) FROM agent_identity_issuers WHERE agent_id = $1", mine) == 0


async def test_issuer_taken_by_the_unique_index_when_the_precheck_raced(env, monkeypatch):
    """Two owners racing for one issuer: the pre-check passes for both, the partial unique index decides."""
    from db import agent_identity_issuers as issuers
    from services import pinned_fetch

    async def fake_fetch(url, *, refuse_prod_targets):
        return JWKS

    monkeypatch.setattr(pinned_fetch, "fetch", fake_fetch)
    mine = (await _new_agent(env))["agent_id"]
    theirs = (await _new_agent(env, sub="u:2"))["agent_id"]
    base = {"issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks.json", "audience": "aud"}
    await env.ok("issuer.put", dict(base, agent_id=theirs), sub="u:2")

    async def nobody(issuer, *, db=None):
        return None

    monkeypatch.setattr(issuers, "find_active_owner_row", nobody)
    await env.refused("issuer.put", dict(base, agent_id=mine), "issuer_taken", 409)


async def test_the_store_rechecks_the_holder_under_the_lock_before_writing(env, monkeypatch):
    """The route's pre-check saw no holder, but one registered before the lock: the store's own look under the
    lock refuses, and no issuer write is even tried."""
    from db import agent_identity_issuers as issuers
    from services import pinned_fetch

    async def fake_fetch(url, *, refuse_prod_targets):
        return JWKS

    monkeypatch.setattr(pinned_fetch, "fetch", fake_fetch)
    mine = (await _new_agent(env))["agent_id"]
    theirs = (await _new_agent(env, sub="u:2"))["agent_id"]
    base = {"issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks.json", "audience": "aud"}
    await env.ok("issuer.put", dict(base, agent_id=theirs), sub="u:2")
    real = issuers.find_active_owner_row
    looks = []

    async def first_look_sees_nobody(issuer, *, db=None):
        looks.append(issuer)
        return None if len(looks) == 1 else await real(issuer, db=db)

    monkeypatch.setattr(issuers, "find_active_owner_row", first_look_sees_nobody)
    env.svc.statements.clear()
    await env.refused("issuer.put", dict(base, agent_id=mine), "issuer_taken", 409)
    assert len(looks) == 2
    assert not [q for q in env.svc.statements if "agent_identity_issuers" in q and
                q.lstrip().upper().startswith(("INSERT", "UPDATE", "WITH"))]


async def test_readiness_reads_the_rail_row_state(env):
    aid = (await _new_agent(env))["agent_id"]
    assert await env.ok("readiness.get", {"agent_id": aid}) == {
        "result": "ok", "issuer_registered": False, "test_purchase_completed": False}
    for i, state in enumerate(("failed", "refused", "expired", "processing")):
        await env.admin.execute("INSERT INTO reap_agentic_purchases (id, buyer_ref, agent_id, state) "
                                "VALUES ($1, 'b', $2, $3)", "rp_%d" % i, aid, state)
    assert (await env.ok("readiness.get", {"agent_id": aid}))["test_purchase_completed"] is False
    other = (await _new_agent(env))["agent_id"]
    await env.admin.execute("INSERT INTO reap_agentic_purchases (id, buyer_ref, agent_id, state) "
                            "VALUES ('rp_x', 'b', $1, 'completed')", other)
    assert (await env.ok("readiness.get", {"agent_id": aid}))["test_purchase_completed"] is False
    await env.admin.execute("INSERT INTO reap_agentic_purchases (id, buyer_ref, agent_id, state) "
                            "VALUES ('rp_y', 'b', $1, 'completed')", aid)
    assert (await env.ok("readiness.get", {"agent_id": aid}))["test_purchase_completed"] is True
    await env.admin.execute("INSERT INTO agent_identity_issuers (agent_id, issuer, jwks_uri, audience, status) "
                            "VALUES ($1, 'https://z.example', 'https://z.example/j', 'a', 'disabled')", aid)
    assert (await env.ok("readiness.get", {"agent_id": aid}))["issuer_registered"] is False


# --- replay, rate, order --------------------------------------------------------------------------------------


async def test_a_replayed_token_is_refused(env):
    agent = await _new_agent(env)
    doc = {"agent_id": agent["agent_id"]}
    raw = c.canonical_json(doc)
    import time

    claims = c.build_claims(op="key.list", sub="u:1", body=raw, now=int(time.time()), jti="replay-me-0123456789")
    token = c.sign(claims, lambda data: PRIV.sign(data, ec.ECDSA(hashes.SHA256())))
    assert (await env.call("key.list", doc, token=token)).status_code == 200
    await env.refused("key.list", doc, "replayed", 409, token=token)
    row = await env.admin.fetchrow("SELECT * FROM provision_requests WHERE jti = 'replay-me-0123456789'")
    assert (row["owner_ref"], row["op"], int(row["exp"].timestamp())) == (owner_ref("u:1"), "key.list", claims["exp"])


async def test_a_token_for_another_op_is_refused_before_the_database(env):
    agent = await _new_agent(env)
    before = await env.count("SELECT count(*) FROM provision_requests")
    env.svc.statements.clear()
    await env.refused("key.create", {"agent_id": agent["agent_id"], "idempotency_key": "key-1:first"},
                      "unauthorized", 401, token_op="key.revoke")
    assert env.svc.statements == []
    assert await env.count("SELECT count(*) FROM provision_requests") == before


async def test_the_request_insert_prunes_at_most_a_hundred_old_rows_of_each_table(env):
    ref = owner_ref("u:5")
    await env.admin.execute(
        "INSERT INTO provision_requests (jti, owner_ref, op, exp, created_at) "
        "SELECT 'old-jti-' || lpad(g::text, 10, '0'), $1, 'key.list', now() - interval '2 hours', "
        "now() - interval '2 hours' FROM generate_series(1, 150) g", ref)
    await env.admin.execute(
        "INSERT INTO provision_requests (jti, owner_ref, op, exp) "
        "SELECT 'young-jti-' || lpad(g::text, 10, '0'), $1, 'key.list', now() - interval '30 minutes' "
        "FROM generate_series(1, 5) g", ref)
    await env.admin.execute(
        "INSERT INTO provision_idempotency (owner_ref, op, idempotency_key, agent_id, key_id, request_sha256, "
        "created_at) SELECT $1, 'agent.create', 'old-key-' || g, 'agent_' || lpad(to_hex(g), 16, '0'), NULL, $2, "
        "now() - interval '25 hours' FROM generate_series(1, 150) g", ref, "a" * 64)
    await env.admin.execute(
        "INSERT INTO provision_idempotency (owner_ref, op, idempotency_key, agent_id, key_id, request_sha256, "
        "created_at) VALUES ($1, 'agent.create', 'fresh-key-1', 'agent_ffffffffffffffff', NULL, $2, "
        "now() - interval '23 hours')", ref, "a" * 64)
    await _new_agent(env)
    assert await env.count("SELECT count(*) FROM provision_requests WHERE jti LIKE 'old-jti-%'") == 50
    assert await env.count("SELECT count(*) FROM provision_requests WHERE jti LIKE 'young-jti-%'") == 5
    assert await env.count("SELECT count(*) FROM provision_idempotency WHERE idempotency_key LIKE 'old-key-%'") == 50
    assert await env.count("SELECT count(*) FROM provision_idempotency WHERE idempotency_key = 'fresh-key-1'") == 1
    await _new_agent(env)
    assert await env.count("SELECT count(*) FROM provision_requests WHERE jti LIKE 'old-jti-%'") == 0
    assert await env.count("SELECT count(*) FROM provision_idempotency WHERE idempotency_key LIKE 'old-key-%'") == 0
    # Inside their windows (exp less than an hour ago; created less than a day ago) they are never pruned.
    assert await env.count("SELECT count(*) FROM provision_requests WHERE jti LIKE 'young-jti-%'") == 5
    assert await env.count("SELECT count(*) FROM provision_idempotency WHERE idempotency_key = 'fresh-key-1'") == 1


async def test_the_thirty_first_request_in_a_minute_is_slow_down(env):
    agent = await _new_agent(env)  # request 1
    doc = {"agent_id": agent["agent_id"]}
    for _ in range(c.MAX_REQUESTS_PER_MINUTE - 1):  # requests 2..30
        await env.ok("key.list", doc)
    await env.refused("key.list", doc, "slow_down", 429)
    await env.refused("readiness.get", doc, "slow_down", 429)  # every op, refused ones keep counting
    other = await _new_agent(env, sub="u:2")  # another owner is not slowed
    assert other["result"] == "created"
    await env.admin.execute("UPDATE provision_requests SET created_at = now() - interval '61 seconds' "
                            "WHERE owner_ref = $1", owner_ref("u:1"))
    assert (await env.ok("key.list", doc))["result"] == "ok"


async def test_a_bad_body_after_a_good_token_is_bad_request_and_spends_the_jti(env):
    agent = await _new_agent(env)
    cases = [
        ("key.list", {"agent_id": agent["agent_id"], "x": 1}),
        ("key.list", {}),
        ("key.list", {"agent_id": "agent_XYZ"}),
        ("key.revoke", {"agent_id": agent["agent_id"], "key_id": "1"}),
        ("key.revoke", {"agent_id": agent["agent_id"], "key_id": True}),
        ("key.revoke", {"agent_id": agent["agent_id"], "key_id": 0}),
        ("key.revoke", {"agent_id": agent["agent_id"], "key_id": 2 ** 31}),
        ("issuer.delete", {"agent_id": agent["agent_id"], "issuer_id": -1}),
        ("key.create", {"agent_id": agent["agent_id"], "idempotency_key": "short"}),
        ("agent.create", {"name": "", "idempotency_key": "app-1:first"}),
        ("agent.create", {"name": "x" * 121, "idempotency_key": "app-1:first"}),
        ("agent.create", {"name": "bad\nname", "idempotency_key": "app-1:first"}),
        ("agent.create", {"name": 5, "idempotency_key": "app-1:first"}),
    ]
    for op, doc in cases:
        await env.refused(op, doc, "bad_request", 400)
    for raw in (b"[]", b"not json", b"\xff\xfe"):
        await env.refused("key.list", {}, "bad_request", 400, body=raw)


# --- no DDL, anywhere -----------------------------------------------------------------------------------------


async def test_no_ddl_in_any_op(env, monkeypatch):
    from services import pinned_fetch

    async def fake_fetch(url, *, refuse_prod_targets):
        return JWKS

    monkeypatch.setattr(pinned_fetch, "fetch", fake_fetch)
    agent = await _new_agent(env)
    aid = agent["agent_id"]
    key = await env.ok("key.create", {"agent_id": aid, "idempotency_key": "key-1:first"})
    await env.ok("key.list", {"agent_id": aid})
    await env.ok("key.revoke", {"agent_id": aid, "key_id": key["key_id"]})
    put = await env.ok("issuer.put", {"agent_id": aid, "issuer": "https://idp.example",
                                      "jwks_uri": "https://idp.example/j", "audience": "a"})
    await env.ok("issuer.delete", {"agent_id": aid, "issuer_id": put["issuer_id"]})
    await env.ok("readiness.get", {"agent_id": aid})
    await env.refused("agent.create", {"name": "x", "idempotency_key": "app-1:first"}, "unauthorized", 401,
                      token="x.y.z")
    assert env.svc.statements, "the capture saw nothing"
    assert [s for s in env.svc.statements if _DDL_WORDS.match(s)] == []
    assert await env.ddl_seen() == []
    # The capture works: a DDL statement from anyone is seen.
    await env.admin.execute("CREATE TEMP TABLE capture_probe (x int)")
    assert [t for t, _ in await env.ddl_seen()] == ["CREATE TABLE"]


async def test_the_lifespan_starts_with_every_main_starter_raising_and_runs_no_ddl(env, monkeypatch):
    """Design 4.1 [C3]: the lifespan does the platform check, the guard, the connect, the disconnect, and
    nothing of main's. Every starter main's lifespan calls is made to raise; the app still starts."""
    import main
    import provision_app
    from config import platform as P

    def boom(*a, **k):
        raise AssertionError("provision_app called a main starter")

    patched = []
    for module in (main,) + tuple(m for m in _starter_modules()):
        for attr in dir(module):
            if attr in _STARTER_NAMES or attr.startswith("start_"):
                if callable(getattr(module, attr)):
                    monkeypatch.setattr(module, attr, boom)
                    patched.append("%s.%s" % (module.__name__, attr))
    for want in ("main.startup_event", "main.startup", "main.start_agent_webhook_retry_worker",
                 "main.start_merchant_webhook_retry_worker", "main.start_photo_cleanup_loop",
                 "main.run_database_reconnect_supervisor", "services.audit_scheduler.start_scheduler",
                 "routes.agent_shop_gateway.start_group_shadow_arming", "db.agents.start_key_last_used_drainer"):
        assert want in patched, want
    guard_calls = []
    monkeypatch.setattr(provision_app, "enforce_sandbox_guard", lambda: guard_calls.append(1) or True)
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    # The start check (routes/sandbox_provision.check_start_settings) for an enabled service.
    monkeypatch.setenv("AGENT_IDENTITY_RESERVED_ISSUERS", "https://sandbox.mcp.pivota.cc")
    monkeypatch.setenv("SANDBOX_REFUSED_LB_IP_DIGESTS", "ab" * 32)
    P.reset_platform_state()
    await env.svc.disconnect()
    env.svc.statements.clear()
    try:
        async with provision_app.app.router.lifespan_context(provision_app.app):
            assert env.svc.is_connected and guard_calls == [1]
            out = await env.ok("agent.create", {"name": "x", "idempotency_key": "app-1:first"})
            assert out["result"] == "created"
        assert not env.svc.is_connected
    finally:
        P.reset_platform_state()
        await env.svc.connect()
    assert [s for s in env.svc.statements if _DDL_WORDS.match(s)] == []
    assert await env.ddl_seen() == []


#: Where every starter main.app_lifespan / startup_event / startup calls lives (main.py imports each by name).
_STARTER_MODULES = ("routes.photos", "services.audit_scheduler", "routes.agent_shop_gateway", "db.agents",
                    "services.merchant_webhook_service", "services.agent_webhook_service",
                    "utils.database_readiness")
_STARTER_NAMES = ("startup_event", "startup", "start_scheduler", "run_database_reconnect_supervisor")


def _starter_modules():
    import importlib

    return [importlib.import_module(name) for name in _STARTER_MODULES]


async def test_logs_carry_op_result_agent_and_latency_only(env, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    out = await env.ok("agent.create", {"name": "x", "idempotency_key": "app-1:first"})
    key2 = await env.ok("key.create", {"agent_id": out["agent_id"], "idempotency_key": "key-1:first"})
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (out["key"], out["prefix"], key2["key"], key2["prefix"], hashlib.sha256(out["key"].encode()).hexdigest(),
                   owner_ref("u:1"), "u:1", SECRET):
        assert secret not in text
    lines = [r.getMessage() for r in caplog.records if r.name == "sandbox_provision"]
    assert any(re.fullmatch(r"sandbox_provision op=agent\.create result=created agent_id=%s latency_ms=\d+"
                            % out["agent_id"], line) for line in lines), lines
