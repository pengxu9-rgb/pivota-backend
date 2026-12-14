"""register_partner_agent against real Postgres: the rows it writes on the agents table the app's own
model builds, read back through the real auth lookup (db.agents.get_agent_by_key), and the issuer
mode through the real issuer store.

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_partner_test \\
        .venv/bin/python -m pytest tests/test_register_partner_agent_postgres.py
"""

import hashlib
import json
import os
from collections import OrderedDict

import pytest

from tests.test_register_partner_agent import FakeStore

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
AGENT = "agent_00000000feedbeef"
OTHER = "agent_00000000feedbee0"
SECRET = "SANDBOX_PARTNER_KEY_" + AGENT

# Same DDL routes/agent_keys.py ensures before it touches api_keys.
_API_KEYS_DDL = """
    CREATE TABLE IF NOT EXISTS api_keys (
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


def _dsn():
    return DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


async def _delete_own_rows(database):
    ids = {"a": AGENT, "b": OTHER}
    exists = await database.fetch_one("SELECT to_regclass('public.agent_identity_issuers') AS t")
    if exists and dict(exists).get("t"):
        await database.execute("DELETE FROM agent_identity_issuers WHERE agent_id IN (:a, :b)", ids)
    await database.execute("DELETE FROM api_keys WHERE agent_id IN (:a, :b)", ids)
    await database.execute("DELETE FROM agents WHERE agent_id IN (:a, :b)", ids)


@pytest.fixture(autouse=True)
async def db(monkeypatch):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    import db.agents as agents_db
    from db.database import database

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to write test rows to {dbname!r}; throwaway only")
    monkeypatch.setattr(agents_db, "IS_POSTGRES", True)
    monkeypatch.setattr(agents_db, "_AGENT_AUTH_KEY_TABLE_MODE", "auto")
    monkeypatch.setattr(agents_db, "_AGENT_AUTH_KEY_TABLE_CACHE", {"table": None, "expires_at": 0.0})
    monkeypatch.setattr(agents_db, "_AGENT_AUTH_CACHE", OrderedDict())
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    # Create-if-absent, never drop: the dialect gate shares one database across test_*_postgres.py.
    await database.execute(str(CreateTable(agents_db.agents, if_not_exists=True).compile(dialect=postgresql.dialect())))
    for index in agents_db.agents.indexes:
        await database.execute(str(CreateIndex(index, if_not_exists=True).compile(dialect=postgresql.dialect())))
    await database.execute(_API_KEYS_DDL)
    await _delete_own_rows(database)
    try:
        yield database
    finally:
        try:
            await _delete_own_rows(database)
        except Exception:  # noqa: BLE001
            pass
        if not was_connected and database.is_connected:
            await database.disconnect()


async def _register(store, *, apply=True, agent_id=AGENT, secret=SECRET, name="Partner One"):
    import asyncpg

    from scripts.sandbox import register_partner_agent as P

    conn = await asyncpg.connect(_dsn())
    try:
        return await P.register_partner(conn, agent_id=agent_id, agent_name=name, secret=secret, store=store,
                                        apply=apply)
    finally:
        await conn.close()


async def _count(db, agent_id=AGENT):
    a = await db.fetch_one("SELECT count(*) AS n FROM agents WHERE agent_id = :a", {"a": agent_id})
    k = await db.fetch_one("SELECT count(*) AS n FROM api_keys WHERE agent_id = :a", {"a": agent_id})
    return dict(a)["n"], dict(k)["n"]


async def test_the_minted_key_authenticates_as_the_new_agent_and_only_its_hash_is_stored(db):
    from db.agents import get_agent_by_key

    store = FakeStore()
    out = await _register(store)
    key = store.added
    assert out == {"mode": "key", "agent_id": AGENT, "secret": SECRET, "apply": True, "agent_row": "create",
                   "key_row": "create", "secret_version": 1, "done": True}
    assert store.calls == [("add_version", SECRET)]
    agent = await get_agent_by_key(key)
    assert agent is not None and agent["agent_id"] == AGENT
    row = dict(await db.fetch_one("SELECT * FROM agents WHERE agent_id = :a", {"a": AGENT}))
    assert row["agent_type"] == "basic" and row["is_active"] is True and row["allowed_merchants"] is None
    assert row["api_key"] == "hashed-only:" + AGENT and row["api_key_hash"] == hashlib.sha256(key.encode()).hexdigest()
    keys = [dict(r) for r in await db.fetch_all("SELECT * FROM api_keys WHERE agent_id = :a", {"a": AGENT})]
    assert len(keys) == 1 and keys[0]["status"] == "active" and keys[0]["key_prefix"] == key[:10]
    text = json.dumps(out) + json.dumps(row, default=str) + json.dumps(keys, default=str)
    assert key not in text and key[10:] not in text
    assert hashlib.sha256(key.encode()).hexdigest() not in json.dumps(out)


async def test_a_dry_run_writes_nothing_and_touches_no_secret(db):
    store = FakeStore()
    out = await _register(store, apply=False)
    assert out["apply"] is False and "done" not in out and out["secret_version"] == "add 1"
    assert store.calls == [] and await _count(db) == (0, 0)


@pytest.mark.parametrize("version_name", ["projects/1/secrets/s/versions/2", "", "projects/1/secrets/s/versions/11"])
async def test_a_version_other_than_1_rolls_everything_back(db, version_name):
    from scripts.sandbox import register_partner_agent as P

    with pytest.raises(P.Refused, match="version 1"):
        await _register(FakeStore(version_name=version_name))
    assert await _count(db) == (0, 0)


async def test_a_secret_manager_refusal_rolls_everything_back(db):
    from scripts.sandbox import register_partner_agent as P

    class Refusing(FakeStore):
        def add_version(self, secret, payload):
            raise P.Refused("Secret Manager answered 403 adding a version to %s" % secret)

    with pytest.raises(P.Refused, match="403"):
        await _register(Refusing())
    assert await _count(db) == (0, 0)


async def test_an_existing_agent_is_refused_and_left_alone(db):
    from scripts.sandbox import register_partner_agent as P

    await _register(FakeStore())
    before = [dict(r) for r in await db.fetch_all("SELECT key_hash FROM api_keys WHERE agent_id = :a", {"a": AGENT})]
    store = FakeStore()
    with pytest.raises(P.Refused, match="already exists"):
        await _register(store)
    assert store.calls == []
    after = [dict(r) for r in await db.fetch_all("SELECT key_hash FROM api_keys WHERE agent_id = :a", {"a": AGENT})]
    assert before == after


async def test_a_stray_key_row_for_the_id_is_refused(db):
    from scripts.sandbox import register_partner_agent as P

    await db.execute("INSERT INTO api_keys (agent_id, name, key_hash, key_prefix) VALUES (:a, 'x', 'h', 'p')",
                     {"a": AGENT})
    with pytest.raises(P.Refused, match="api_keys row"):
        await _register(FakeStore())
    assert await _count(db) == (0, 1)


async def test_two_partners_get_two_different_working_keys(db):
    from db.agents import get_agent_by_key

    one, two = FakeStore(), FakeStore()
    await _register(one)
    await _register(two, agent_id=OTHER, secret="SANDBOX_PARTNER_KEY_" + OTHER, name="Partner Two")
    assert one.added != two.added
    assert (await get_agent_by_key(one.added))["agent_id"] == AGENT
    assert (await get_agent_by_key(two.added))["agent_id"] == OTHER


def _issuer_body(**changes):
    body = {"issuer": "https://id.partner.example", "jwks_uri": "https://id.partner.example/jwks.json",
            "audience": "pivota-sandbox", "algs": None, "authorized_party": None, "required_scopes": None}
    body.update(changes)
    return body


@pytest.fixture
def public_jwks(monkeypatch):
    from db import agent_identity_issuers as store

    fetched = []

    async def fake_jwks(uri):
        fetched.append(uri)
        return {"keys": [{"kty": "RSA", "n": "x", "e": "AQAB"}]}

    monkeypatch.setattr(store, "host_resolves_public_only", lambda host: True)
    monkeypatch.setattr(store, "dereference_jwks", fake_jwks)
    return fetched


async def test_the_issuer_mode_registers_through_the_portal_store(db, public_jwks):
    from db import agent_identity_issuers as store
    from scripts.sandbox import register_partner_agent as P

    await _register(FakeStore())
    dry = await P.register_issuer(agent_id=AGENT, body=_issuer_body(), apply=False)
    assert dry == {"mode": "issuer", "agent_id": AGENT, "issuer": "https://id.partner.example", "apply": False,
                   "issuer_row": "create"}
    assert await store.find_active_owner("https://id.partner.example") is None
    done = await P.register_issuer(agent_id=AGENT, body=_issuer_body(), apply=True)
    assert done["done"] is True and public_jwks == ["https://id.partner.example/jwks.json"] * 2
    assert await store.find_active_owner("https://id.partner.example") == AGENT
    again = await P.register_issuer(agent_id=AGENT, body=_issuer_body(audience="other"), apply=True)
    assert again["issuer_row"] == "replace"


async def test_the_issuer_mode_refuses_another_agents_issuer_and_bad_shapes(db, public_jwks):
    from scripts.sandbox import register_partner_agent as P

    await _register(FakeStore())
    await _register(FakeStore(), agent_id=OTHER, secret="SANDBOX_PARTNER_KEY_" + OTHER)
    await P.register_issuer(agent_id=AGENT, body=_issuer_body(), apply=True)
    with pytest.raises(P.Refused, match="another agent"):
        await P.register_issuer(agent_id=OTHER, body=_issuer_body(), apply=True)
    with pytest.raises(P.Refused, match="jwks_uri"):
        await P.register_issuer(agent_id=OTHER, body=_issuer_body(issuer="https://b.example", jwks_uri="http://b.example/j"),
                                apply=True)
    with pytest.raises(P.Refused, match="issuer"):
        await P.register_issuer(agent_id=OTHER, body=_issuer_body(issuer=None), apply=True)


async def test_the_issuer_mode_needs_an_existing_active_agent(db, public_jwks):
    from scripts.sandbox import register_partner_agent as P

    with pytest.raises(P.Refused, match="does not exist or is not active"):
        await P.register_issuer(agent_id=AGENT, body=_issuer_body(), apply=True)
    await _register(FakeStore())
    await db.execute("UPDATE agents SET is_active = FALSE WHERE agent_id = :a", {"a": AGENT})
    with pytest.raises(P.Refused, match="does not exist or is not active"):
        await P.register_issuer(agent_id=AGENT, body=_issuer_body(), apply=True)
    assert public_jwks == []


async def test_the_issuer_mode_refuses_an_unreachable_jwks(db, monkeypatch):
    from db import agent_identity_issuers as store
    from scripts.sandbox import register_partner_agent as P

    async def unreachable(uri):
        raise store.IssuerValidationError("jwks_uri", "JWKS could not be used")

    monkeypatch.setattr(store, "host_resolves_public_only", lambda host: True)
    monkeypatch.setattr(store, "dereference_jwks", unreachable)
    await _register(FakeStore())
    with pytest.raises(P.Refused, match="jwks_uri"):
        await P.register_issuer(agent_id=AGENT, body=_issuer_body(), apply=True)
    assert await store.find_active_owner("https://id.partner.example") is None


# ── on agents as the sandbox database has it (the model + migration 018's CHECK) ─────────────────

PROD_SHAPED = "sbx_partner_prod_shaped_t"


@pytest.fixture
async def prod_shaped(db):
    import asyncpg

    from tests import sandbox_prod_shaped_agents as shape

    conn = await asyncpg.connect(_dsn())
    try:
        await shape.build(conn, PROD_SHAPED)
        yield conn
    finally:
        await shape.drop(conn, PROD_SHAPED)
        await conn.close()


async def test_the_prod_shaped_agents_table_holds_018s_check_and_refuses_other_types(prod_shaped):
    import asyncpg

    from tests import sandbox_prod_shaped_agents as shape

    assert "basic" in await shape.agent_type_check(prod_shaped, PROD_SHAPED)
    for bad in ("custom", "service", "standard"):  # the scripts wrote the first two before
        with pytest.raises(asyncpg.CheckViolationError):
            await prod_shaped.execute(
                "INSERT INTO %s.agents (agent_id, agent_name, agent_type, api_key, api_key_hash, is_active) "
                "VALUES ('agent_x', 'x', $1, 'k', 'h', TRUE)" % PROD_SHAPED, bad)


async def test_apply_writes_on_the_prod_shaped_tables(prod_shaped):
    from scripts.sandbox import register_partner_agent as P

    store = FakeStore()
    out = await P.register_partner(prod_shaped, agent_id=AGENT, agent_name="Partner One", secret=SECRET, store=store,
                                   apply=True, schema=PROD_SHAPED)
    assert out["done"] is True
    row = await prod_shaped.fetchrow("SELECT agent_type, is_active, api_key_hash FROM %s.agents WHERE agent_id = $1"
                                     % PROD_SHAPED, AGENT)
    assert row["agent_type"] == "basic" and row["is_active"] is True
    assert row["api_key_hash"] == hashlib.sha256(store.added.encode()).hexdigest()
    keys = await prod_shaped.fetch("SELECT status FROM %s.api_keys WHERE agent_id = $1" % PROD_SHAPED, AGENT)
    assert [k["status"] for k in keys] == ["active"]
