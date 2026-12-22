"""Production's portal routes -> the REAL client -> the sandbox's REAL provision app, each on its own real Postgres.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_sandbox_provision_end_to_end_postgres.py

The producer/consumer pair is tested as it ships: routes/agent_sandbox.py calls services/sandbox_provision_client
(SandboxProvisionClient, signing with a local EC P-256 key where production uses Cloud KMS), whose requests go
through ``httpx.ASGITransport`` into provision_app.app (routes/sandbox_provision.py, db/sandbox_provision_store.py)
with SANDBOX_PROVISION_ENABLED=true and that key's PEM pinned in SANDBOX_PROVISION_PUBLIC_KEY_1. Nothing on
either side is faked but the portal user and, for issuer.put, the JWKS host: ``socket.getaddrinfo`` answers a
public address for it and the connection is carried to a local TLS server (tests/test_pinned_fetch.py's ``net``),
so services/pinned_fetch.py runs its own resolve, address and TLS code. Nothing leaves the machine.

Two throwaway databases per test, made on DATABASE_URL's server and dropped after:
  * production: migration 313 plus a two-column stand-in for ``agents`` (the setup route reads the app's name);
  * sandbox: the tables the provision service touches, built as tests/test_sandbox_provision_postgres.py builds
    them (the agents model, the api_keys DDL, migrations 193, 224 and 312), the service running as a role with
    exactly the design's grants.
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
from typing import Any, Dict

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from services import sandbox_provision_contract as c

# The pinned-fetch test's local TLS server, stubbed resolver and redirecting backend (a pytest fixture).
from test_pinned_fetch import NAME as JWKS_HOST  # noqa: E402
from test_pinned_fetch import PUBLIC as JWKS_HOST_ADDRESS  # noqa: E402
from test_pinned_fetch import net  # noqa: F401,E402

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = urllib.parse.urlsplit(DATABASE_URL).path.lstrip("/")

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

_REPO = Path(__file__).resolve().parents[1]
PROD_MIGRATION = _REPO / "db/migrations/313_sandbox_agent_links.sql"
SANDBOX_MIGRATIONS = [_REPO / "db/migrations/193_agent_identity_issuers.sql",
                      _REPO / "db/migrations/224_reap_agentic_ledger.sql",
                      _REPO / "db/migrations/312_sandbox_provision_tables.sql"]
# The api_keys DDL routes/agent_keys.py ensures (as tests/test_sandbox_provision_postgres.py builds it).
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
OWNER_SECRET = "fedcba9876543210" * 4
USER = 42
APP = "app_e2e_one"
BASE = "/agents/me/sandbox/" + APP
JWKS_URI = "https://%s/.well-known/jwks.json" % JWKS_HOST
ISSUER = {"issuer": "https://%s" % JWKS_HOST, "jwks_uri": JWKS_URI, "audience": "my-app", "algs": ["ES256"]}


def _dsn(name: str) -> str:
    parts = urllib.parse.urlsplit(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    return urllib.parse.urlunsplit(parts._replace(path="/" + name))


def _socket_host(dsn: str) -> Dict[str, str]:
    """`databases` hands asyncpg the URL's hostname, which can't carry a unix-socket path; pass it decoded."""
    host = urllib.parse.unquote(urllib.parse.urlsplit(dsn).netloc.rpartition("@")[2].split(":")[0])
    return {"host": host} if host.startswith("/") else {}


def _pem(key) -> str:
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def _signer(key):
    return lambda data: key.sign(data, ec.ECDSA(hashes.SHA256()))


def _fresh(coro):
    """A task with an EMPTY context, as uvicorn serves a request: `databases` keeps its connection in a
    ContextVar, which a task copied from this test's context would otherwise share."""
    return asyncio.get_running_loop().create_task(coro, context=contextvars.Context())


class World:
    def __init__(self):
        self.prod_raw = self.sandbox_raw = None
        self.signing_key = ec.generate_private_key(ec.SECP256R1())
        self.app = None
        self.current = contextvars.ContextVar("portal_user")

    async def portal(self, method: str, path: str, *, user_id: int = USER, app_id: str = APP, **kw):
        async def go():
            self.current.set({"sub": "d", "email": "d@example.com", "role": "agent", "membership_type": "agent",
                              "agent_id": app_id, "user_id": str(user_id)})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                         base_url="http://portal.test") as h:
                return await h.request(method, path, **kw)

        return await _fresh(go())

    async def ok(self, method: str, path: str, **kw) -> Any:
        r = await self.portal(method, path, **kw)
        assert r.status_code == 200, (r.status_code, r.text)
        assert r.headers["cache-control"] == "no-store"
        return r.json()

    async def refused(self, method: str, path: str, status: int, code: str, **kw) -> None:
        r = await self.portal(method, path, **kw)
        assert (r.status_code, r.json()) == (status, {"detail": {"error": code}}), r.text

    async def sandbox_rows(self, table: str):
        return [dict(r) for r in await self.sandbox_raw.fetch(f"SELECT * FROM public.{table} ORDER BY 1")]


@pytest.fixture
async def world(monkeypatch):
    import asyncpg
    import databases
    from fastapi import FastAPI
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    import db.agents as agents_db
    import provision_app
    from db import sandbox_agent_links
    from routes import agent_sandbox
    from routes import sandbox_provision
    from services import sandbox_provision_client as sp
    from utils.auth import get_current_user

    suffix = uuid.uuid4().hex[:8]
    prod_name, sandbox_name = f"{_DBNAME}_e2e_prod_{suffix}", f"{_DBNAME}_e2e_sbx_{suffix}"
    role = f"sbprov_e2e_{suffix}"
    server = await asyncpg.connect(_dsn("postgres"))
    w = World()
    prod_db = sandbox_db = None
    made = []
    try:
        for name in (prod_name, sandbox_name):
            await server.execute(f'CREATE DATABASE "{name}"')
            made.append(name)

        # Production: 313 as the gated one-off applies it, and the app's name.
        w.prod_raw = await asyncpg.connect(_dsn(prod_name))
        await w.prod_raw.execute(PROD_MIGRATION.read_text("utf-8"))
        await w.prod_raw.execute("CREATE TABLE public.agents (agent_id VARCHAR(50) PRIMARY KEY, agent_name TEXT)")
        await w.prod_raw.execute("INSERT INTO public.agents VALUES ($1, 'My e2e app'), ('app_e2e_two', 'Two')", APP)
        prod_db = databases.Database(_dsn(prod_name), min_size=1, max_size=6, **_socket_host(_dsn(prod_name)))
        await prod_db.connect()
        monkeypatch.setattr(sandbox_agent_links, "database", prod_db)
        monkeypatch.setattr(agent_sandbox, "database", prod_db)

        # The sandbox: its tables, and the service's role with exactly the design's grants.
        w.sandbox_raw = await asyncpg.connect(_dsn(sandbox_name))
        await w.sandbox_raw.execute(str(CreateTable(agents_db.agents, if_not_exists=True)
                                        .compile(dialect=postgresql.dialect())))
        for index in agents_db.agents.indexes:
            await w.sandbox_raw.execute(str(CreateIndex(index, if_not_exists=True)
                                            .compile(dialect=postgresql.dialect())))
        await w.sandbox_raw.execute(_API_KEYS_DDL)
        for f in SANDBOX_MIGRATIONS:
            await w.sandbox_raw.execute(f.read_text("utf-8"))
        await w.sandbox_raw.execute(f'CREATE ROLE "{role}" NOLOGIN')
        await w.sandbox_raw.execute(f"""
            GRANT USAGE ON SCHEMA public TO "{role}";
            GRANT SELECT, INSERT, UPDATE ON public.agents, public.api_keys, public.agent_identity_issuers TO "{role}";
            GRANT SELECT, INSERT ON public.sandbox_agent_owners TO "{role}";
            GRANT SELECT, INSERT, DELETE ON public.provision_requests, public.provision_idempotency TO "{role}";
            GRANT SELECT ON public.reap_agentic_purchases TO "{role}";
            GRANT USAGE ON SEQUENCE public.agents_id_seq, public.api_keys_id_seq,
                public.agent_identity_issuers_id_seq TO "{role}";
        """)
        sandbox_db = databases.Database(_dsn(sandbox_name), server_settings={"role": role}, min_size=1, max_size=6,
                                        **_socket_host(_dsn(sandbox_name)))
        await sandbox_db.connect()
        monkeypatch.setattr(sandbox_provision, "database", sandbox_db)
        monkeypatch.setenv("SANDBOX_PROVISION_ENABLED", "true")
        monkeypatch.setenv("SANDBOX_PROVISION_PUBLIC_KEY_1", _pem(w.signing_key))
        monkeypatch.delenv("SANDBOX_PROVISION_PUBLIC_KEY_2", raising=False)
        monkeypatch.setenv("SANDBOX_PROVISION_OWNER_SECRET", OWNER_SECRET)
        for setting in sandbox_provision.REFUSED_AGENT_ID_SETTINGS:
            monkeypatch.delenv(setting, raising=False)

        # Production's side: the portal flag, and the client as client_from_env builds it but for the signer.
        monkeypatch.setenv(sp.ENABLED_ENV, "true")
        w.client_key = w.signing_key
        monkeypatch.setattr(agent_sandbox, "_client", lambda: sp.SandboxProvisionClient(
            base_url=sp.DEFAULT_URL, signer=_signer(w.client_key), kid="1",
            transport=httpx.ASGITransport(app=provision_app.app)))
        w.app = FastAPI()
        w.app.include_router(agent_sandbox.router)

        async def _user():
            return w.current.get()

        w.app.dependency_overrides[get_current_user] = _user
        yield w
    finally:
        for handle in (prod_db, sandbox_db):
            if handle is not None and handle.is_connected:
                await handle.disconnect()
        for raw in (w.prod_raw, w.sandbox_raw):
            if raw is not None:
                await raw.close()
        for name in made:
            await server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await server.execute(f'DROP ROLE IF EXISTS "{role}"')
        await server.close()


async def _links(w):
    return [dict(r) for r in await w.prod_raw.fetch(
        "SELECT prod_agent_id, user_id, sandbox_agent_id, status FROM public.sandbox_agent_links ORDER BY id")]


# --- every op, through the portal routes ----------------------------------------------------------------------


async def test_every_op_from_the_portal_routes_to_the_sandbox_and_back(world, net):
    server, dns, connected = net
    w = world

    # Setup: the sandbox makes the agent, its owner row and its first key; production records the link only.
    first = await w.ok("POST", BASE + "/setup")
    assert first["result"] == "created" and set(first) == {"result", "sandbox_agent_id", "key_id", "key", "prefix"}
    agent_id = first["sandbox_agent_id"]
    assert c.AGENT_ID_RE.match(agent_id) and c.TEST_KEY_RE.match(first["key"])
    assert first["prefix"] == first["key"][:10]
    assert await _links(w) == [{"prod_agent_id": APP, "user_id": USER, "sandbox_agent_id": agent_id,
                                "status": "active"}]
    agent = (await w.sandbox_rows("agents"))[0]
    assert (agent["agent_id"], agent["agent_name"]) == (agent_id, "My e2e app")
    owners = await w.sandbox_rows("sandbox_agent_owners")
    assert [o["agent_id"] for o in owners] == [agent_id]
    key_hash = hashlib.sha256(first["key"].encode()).hexdigest()
    assert [(k["id"], k["key_hash"], k["status"]) for k in await w.sandbox_rows("api_keys")] == [
        (first["key_id"], key_hash, "active")]

    again = await w.ok("POST", BASE + "/setup")
    assert again == {"result": "already_set_up", "sandbox_agent_id": agent_id, "key_id": None, "key": None,
                     "prefix": None}
    assert await w.ok("GET", BASE) == {"set_up": True, "sandbox_agent_id": agent_id}

    # Keys: list, make up to the limit, refused past it, revoke, revoke one that is not there.
    listed = await w.ok("GET", BASE + "/keys")
    assert listed["max_active_keys"] == c.MAX_ACTIVE_KEYS_PER_AGENT == 2
    assert [(k["key_id"], k["prefix"], k["status"], k["last_used"]) for k in listed["keys"]] == [
        (first["key_id"], first["prefix"], "active", None)]
    assert listed["keys"][0]["created_at"]
    second = await w.ok("POST", BASE + "/keys", json={"idempotency_key": "key:e2e-second"})
    assert second["result"] == "created" and second["sandbox_agent_id"] == agent_id
    assert c.TEST_KEY_RE.match(second["key"]) and second["key"] != first["key"]
    repeat = await w.ok("POST", BASE + "/keys", json={"idempotency_key": "key:e2e-second"})
    assert (repeat["result"], repeat["key_id"], repeat["key"]) == ("already_done", second["key_id"], None)
    await w.refused("POST", BASE + "/keys", 409, "too_many_keys", json={})
    assert await w.ok("DELETE", BASE + "/keys/%d" % first["key_id"]) == {"result": "revoked",
                                                                         "key_id": first["key_id"]}
    await w.refused("DELETE", BASE + "/keys/%d" % (second["key_id"] + 1000), 404, "key_not_found")
    third = await w.ok("POST", BASE + "/keys", json={})
    assert third["result"] == "created"
    statuses = [(k["key_id"], k["status"]) for k in (await w.ok("GET", BASE + "/keys"))["keys"]]
    assert statuses == [(first["key_id"], "revoked"), (second["key_id"], "active"), (third["key_id"], "active")]

    # Issuers: a field the sandbox refuses comes back named; then registered, read by readiness, removed.
    assert await w.ok("GET", BASE + "/readiness") == {"issuer_registered": False, "test_purchase_completed": False}
    await w.refused("PUT", BASE + "/issuers", 422, "invalid_algs", json=dict(ISSUER, algs=["HS256"]))
    assert server.requests == []  # refused before any fetch
    server.mode = "redirect"  # pinned_fetch follows no redirect: the JWKS is unreachable, and the portal says so
    await w.refused("PUT", BASE + "/issuers", 422, "jwks_unreachable", json=ISSUER)
    assert len(server.requests) == 1 and await w.sandbox_rows("agent_identity_issuers") == []
    server.mode = "ok"
    put = await w.ok("PUT", BASE + "/issuers", json=ISSUER)
    assert put["result"] == "registered" and isinstance(put["issuer_id"], int) and set(put) == {"result",
                                                                                                "issuer_id"}
    assert dns.calls == [JWKS_HOST] * 2 and connected == [(JWKS_HOST_ADDRESS, 443)] * 2
    assert server.sni == [JWKS_HOST] * 2 and len(server.requests) == 2
    rows = await w.sandbox_rows("agent_identity_issuers")
    assert [(r["id"], r["agent_id"], r["status"], r["jwks_uri"]) for r in rows] == [
        (put["issuer_id"], agent_id, "active", JWKS_URI)]
    assert await w.ok("GET", BASE + "/readiness") == {"issuer_registered": True, "test_purchase_completed": False}
    removed = await w.ok("DELETE", BASE + "/issuers/%d" % put["issuer_id"])
    assert removed == {"result": "removed", "issuer_id": put["issuer_id"]}
    await w.refused("DELETE", BASE + "/issuers/%d" % put["issuer_id"], 404, "issuer_not_found")
    assert await w.ok("GET", BASE + "/readiness") == {"issuer_registered": False, "test_purchase_completed": False}

    # Production stored the link and nothing else: no key, hash or prefix anywhere in its database.
    dump = json.dumps([[str(v) for v in r.values()] for r in await w.prod_raw.fetch(
        "SELECT * FROM public.sandbox_agent_links")])
    for key in (first["key"], second["key"], third["key"]):
        for secret in (key, key[:10], hashlib.sha256(key.encode()).hexdigest()):
            assert secret not in dump


async def test_an_issuer_another_agent_holds_is_issuer_taken(world, net):
    server, _dns, _connected = net
    w = world
    await w.ok("POST", BASE + "/setup")
    assert (await w.ok("PUT", BASE + "/issuers", json=ISSUER))["result"] == "registered"
    other = "/agents/me/sandbox/app_e2e_two"
    await w.ok("POST", other + "/setup", app_id="app_e2e_two")
    await w.refused("PUT", other + "/issuers", 409, "issuer_taken", app_id="app_e2e_two", json=ISSUER)
    assert len(server.requests) == 1  # the holder check refused it before any fetch


async def test_another_users_app_link_is_not_theirs(world):
    """The portal's own refusal: the sandbox is never asked for an app linked to another user."""
    w = world
    await w.ok("POST", BASE + "/setup")
    before = await w.sandbox_rows("provision_requests")
    await w.refused("GET", BASE + "/keys", 403, "not_link_owner", user_id=USER + 1)
    assert await w.sandbox_rows("provision_requests") == before


# --- product-URL purchases: the sandbox worker approves what the portal set up -----------------------------------


def _use_profile(monkeypatch, svc: str) -> None:
    """The purchase settings of the sandbox's committed profile for ``svc``, and nothing left from another one."""
    for line in (_REPO / f"infra/gcp/sandbox/env/{svc}.yaml").read_text().splitlines():
        name, sep, value = line.partition(": ")
        if sep and name.startswith(("AGENT_PURCHASE_", "REAP_AGENTIC_", "PAYMENT_ORCHESTRATOR_", "PIVOTA_ENV",
                                    "GOOGLE_CLOUD_PROJECT")):
            monkeypatch.setenv(name, value.strip('"').replace("@@SANDBOX_PROJECT@@", "pivota-sandbox"))


async def test_a_new_portal_agent_may_buy_by_url_once_its_issuer_is_registered_and_not_before(world, net, monkeypatch):
    """Portal set-up -> the real provision service -> the worker's job over the rows it wrote -> web's gate, with the
    committed sandbox profiles' settings. No agent id is written into any setting."""
    import databases

    from db import agent_purchase_access as access
    from jobs import agent_purchase_access_check as job
    from routes import agent_account
    from routes import agent_commerce_purchases as door
    from services.payment_orchestration import purchase_access

    server, _dns, _connected = net
    w = world
    async with w.sandbox_raw.transaction():
        await w.sandbox_raw.execute(
            (_REPO / "db/migrations/333_agent_purchase_access.sql.disabled").read_text("utf-8"))
    dsn = _dsn(await w.sandbox_raw.fetchval("SELECT current_database()"))
    worker_db = databases.Database(dsn, min_size=1, max_size=4, **_socket_host(dsn))
    await worker_db.connect()
    for module in (access, job, agent_account):
        monkeypatch.setattr(module, "database", worker_db)
    monkeypatch.setattr("db.database.database", worker_db)  # purchase_access reads it at call time

    ready = (await w.ok("POST", BASE + "/setup"))["sandbox_agent_id"]
    other = "/agents/me/sandbox/app_e2e_two"
    unready = (await w.ok("POST", other + "/setup", app_id="app_e2e_two"))["sandbox_agent_id"]
    assert (await w.ok("PUT", BASE + "/issuers", json=ISSUER))["result"] == "registered"

    async def tick():
        """One run of the worker's job, then what web admits: {agent: may buy by URL}."""
        purchase_access.reset_for_tests()
        _use_profile(monkeypatch, "worker")
        ran = await _fresh(job.run_agent_purchase_access_check())
        monkeypatch.delenv(job.ENABLED_ENV)
        _use_profile(monkeypatch, "web")

        async def ask():
            await purchase_access.ensure_fresh()
            return {a: door._link_prepare_enabled(a) for a in (ready, unready)}

        assert ran["environment"] == "sandbox" and ran["errors"] == 0, ran
        return await _fresh(ask())

    async def reason(agent_id):
        row = await _fresh(access.get(agent_id, access.SANDBOX))
        return row["status"], {c["name"]: c["reason"] for c in row["checks"]}

    try:
        assert await tick() == {ready: True, unready: False}
        assert await reason(ready) == ("approved", {"agent_active_key": "ok", "issuer_registered": "ok"})
        assert await reason(unready) == ("not_ready", {"agent_active_key": "ok", "issuer_registered": "no_issuer"})
        server.mode = "redirect"  # the JWKS stops reading: the approval is taken back, then given again
        assert await tick() == {ready: False, unready: False}
        assert (await reason(ready))[1]["issuer_registered"] == "jwks_unreachable"
        server.mode = "ok"
        assert await tick() == {ready: True, unready: False}
        for key in (await w.ok("GET", BASE + "/keys"))["keys"]:
            await w.ok("DELETE", BASE + "/keys/%d" % key["key_id"])
        assert await tick() == {ready: False, unready: False}
        assert (await reason(ready))[1]["agent_active_key"] == "no_live_key"
    finally:
        purchase_access.reset_for_tests()
        await worker_db.disconnect()


# --- the sandbox unavailable or not trusting production ---# --- the sandbox unavailable or not trusting production -------------------------------------------------------


async def test_a_dark_sandbox_is_sandbox_unavailable_and_records_nothing(world, monkeypatch):
    w = world
    monkeypatch.delenv("SANDBOX_PROVISION_ENABLED")
    await w.refused("POST", BASE + "/setup", 503, "sandbox_unavailable")
    assert await _links(w) == [] and await w.sandbox_rows("agents") == []
    assert await w.sandbox_rows("provision_requests") == []
    # Turned on again, the same app sets up.
    monkeypatch.setenv("SANDBOX_PROVISION_ENABLED", "true")
    assert (await w.ok("POST", BASE + "/setup"))["result"] == "created"


async def test_a_token_signed_with_an_unpinned_key_is_sandbox_error_and_records_nothing(world):
    w = world
    w.client_key = ec.generate_private_key(ec.SECP256R1())  # production signs with a key the sandbox has not pinned
    await w.refused("POST", BASE + "/setup", 502, "sandbox_error")
    assert await _links(w) == [] and await w.sandbox_rows("agents") == []
    assert await w.sandbox_rows("provision_requests") == []  # refused at the token, before the replay table
