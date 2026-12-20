"""Exercise the dedicated registry and the same OAuth store used on the web service."""

import asyncio
import base64
import hashlib
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import psycopg2
import pytest

from db import mcp_open_discovery as registry
from db.database import DATABASE_URL, IS_POSTGRES, database
from db.sql_migrations import split_parts
from routes.mcp_oauth_as import PostgresStore
from services import mcp_oauth_flow as flow, mcp_open_discovery as discovery

pytestmark = pytest.mark.skipif(
    not IS_POSTGRES or not any(m in urlsplit(DATABASE_URL).path for m in ("dialect_check", "_test", "test_")),
    reason="disposable PostgreSQL database only",
)
MIGRATIONS = Path(__file__).resolve().parents[1] / "db/migrations"
RESOURCE = "https://gateway.example/discovery/mcp"
REDIRECT = "https://client.example/redirect"
BODY = {"redirect_uris": [REDIRECT]}
ORIGIN = "a" * 64


def migrate(conn, *, down=False):
    name = "down/339_mcp_open_discovery_down.sql" if down else "339_mcp_open_discovery.sql.disabled"
    [(_, mode, statements)] = split_parts((MIGRATIONS / name).read_text())
    assert mode == "transaction"
    with conn, conn.cursor() as c:
        for sql in statements:
            c.execute(sql)


@pytest.fixture
async def store(monkeypatch):
    for name, value in {
        "MCP_OAUTH_AS_ENABLED": "1", "MCP_OPEN_DISCOVERY_ENABLED": "1",
        "MCP_OAUTH_AS_ISSUER": "https://auth.example", "MCP_OAUTH_AS_ALLOW_EPHEMERAL_KEY": "1",
        "MCP_OAUTH_AS_ALLOWED_RESOURCES": "https://gateway.example/mcp",
        "MCP_OPEN_DISCOVERY_RESOURCE": RESOURCE, "MCP_OAUTH_AS_REQUEST_SECRET": "local-test-secret",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MCP_OAUTH_AS_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setattr(discovery, "is_deployed", lambda: False)
    db_was_connected = database.is_connected
    if not db_was_connected:
        await database.connect()
    conn = psycopg2.connect(DATABASE_URL)
    store = PostgresStore()
    await store._ensure()
    with conn, conn.cursor() as c:
        c.execute("SELECT to_regclass('public.mcp_open_discovery_clients')")
        installed = c.fetchone()[0] is not None
    if not installed:
        migrate(conn)
    else:
        with conn, conn.cursor() as c:
            c.execute("SELECT EXISTS (SELECT FROM public.mcp_open_discovery_clients) OR "
                      "EXISTS (SELECT FROM public.mcp_open_discovery_quotas)")
            occupied = c.fetchone()[0]
        if occupied:
            conn.close()
            if not db_was_connected:
                await database.disconnect()
            pytest.skip("needs an empty disposable discovery registry")
    try:
        yield store, conn
    finally:
        with conn, conn.cursor() as c:
            for name in ("mcp_oauth_codes", "mcp_oauth_refresh"):
                c.execute(f"DELETE FROM {name} WHERE client_id IN (SELECT client_id FROM public.mcp_open_discovery_clients)")
            c.execute("DELETE FROM public.mcp_open_discovery_grants")
            c.execute("DELETE FROM public.mcp_open_discovery_clients")
            c.execute("DELETE FROM public.mcp_open_discovery_quotas")
        if not installed:
            migrate(conn, down=True)
        conn.close()
        if not db_was_connected:
            await database.disconnect()


async def test_client_lifecycle_revocation_and_no_legacy_lookup(store):
    db, conn = store
    registration = await flow.register_client(
        db, {**BODY, "token_endpoint_auth_method": "client_secret_basic"}, discovery_origin=ORIGIN,
    )
    cid, secret = registration["client_id"], registration["client_secret"]
    assert (await db.get_client(cid))["client_secret_hash"] == hashlib.sha256(secret.encode()).hexdigest()
    assert not await database.fetch_one("SELECT 1 FROM mcp_oauth_clients WHERE client_id=:cid", {"cid": cid})
    verifier = "x" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    validated = await flow.validate_authorization_request(db, {
        "client_id": cid, "response_type": "code", "resource": RESOURCE,
        "redirect_uri": REDIRECT, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    with conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS public.shop_users "
                    "(id TEXT PRIMARY KEY, email TEXT, email_normalized TEXT, primary_role TEXT, is_guest BOOLEAN)")
    assert await registry.ready()
    with conn.cursor() as cur:
        cur.execute((MIGRATIONS.parents[1] / "scripts/ops/open_discovery_preflight.sql").read_text())
    buyer = cid + "_b"
    await database.execute(
        "INSERT INTO public.shop_users (id,email,email_normalized,primary_role,is_guest) "
        "VALUES (:id,:email,:email,'customer',false)", {"id": buyer, "email": buyer + "@buyer.example"})
    code = await flow.issue_authorization_code(db, validated=validated, subject=buyer)
    granted = await flow.exchange_authorization_code(
        db, params={"client_id": cid, "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier},
        client_secret=secret,
    )
    assert granted["scope"] == discovery.SCOPE and granted["expires_in"] == 900
    [app] = await db.discovery_apps(buyer)
    assert await db.discovery_account(cid, app["grant_id"]) == buyer
    await database.execute("UPDATE public.shop_users SET is_guest = true WHERE id=:id", {"id": buyer})
    with pytest.raises(flow.OAuthFlowError, match="invalid_grant"):
        await flow.exchange_refresh_token(
            db, params={"client_id": cid, "refresh_token": granted["refresh_token"]}, client_secret=secret)
    await db.revoke_discovery(buyer, cid, app["grant_id"])
    assert not await db.discovery_apps(buyer)
    await database.execute("DELETE FROM public.shop_users WHERE id=:id", {"id": buyer})
    await database.execute(
        "UPDATE public.mcp_open_discovery_clients SET disabled_at = now() WHERE client_id=:cid", {"cid": cid}
    )
    assert await db.get_client(cid) is None
    with pytest.raises(flow.OAuthFlowError) as exc:
        await flow.exchange_refresh_token(
            db, params={"client_id": cid, "refresh_token": granted["refresh_token"]}, client_secret=secret,
        )
    assert exc.value.error == "invalid_client"
    with pytest.raises(psycopg2.errors.RaiseException, match="339 down refused"):
        migrate(conn, down=True)


@pytest.mark.parametrize("dimension", ["minute", "day", "origin", "origin_day"])
async def test_atomic_caps_across_connections_and_refusal_does_not_debit_other_buckets(store, monkeypatch, dimension):
    db, _ = store
    monkeypatch.setattr(discovery, "LIMITS", {
        key: (86400, 2 if key == dimension else 10) for key in discovery.LIMITS
    })

    async def worker(i):
        origin = ORIGIN if dimension.startswith("origin") else f"{i:064x}"
        try:
            await flow.register_client(db, BODY, discovery_origin=origin)
        except registry.RegistrationLimited as exc:
            return str(exc)
        return "ok"

    results = await asyncio.gather(*(worker(i) for i in range(6)))
    assert sorted(results) == sorted(["ok"] * 2 + [dimension] * 4)
    assert await database.fetch_val("SELECT COUNT(*) FROM public.mcp_open_discovery_clients") == 2
    assert await database.fetch_val("SELECT SUM(hits) FROM public.mcp_open_discovery_quotas") == 8
    with pytest.raises(asyncpg.UniqueViolationError):
        existing = await database.fetch_val("SELECT client_id FROM public.mcp_open_discovery_clients LIMIT 1")
        await database.execute("UPDATE public.mcp_open_discovery_quotas SET window_id = 0")
        await registry.register(await db.get_client(existing), ORIGIN)
    assert await database.fetch_val("SELECT SUM(hits) FROM public.mcp_open_discovery_quotas") == 8
    assert await worker(7) == "ok"
    assert await database.fetch_val("SELECT COUNT(*) FROM public.mcp_open_discovery_quotas") == 4
