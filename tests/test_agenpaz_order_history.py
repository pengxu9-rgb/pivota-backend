"""The real purchase router, ledgers and buyer token verifiers. Only agent key and client lookup are stubbed."""
import hashlib
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request

from db import a2a_rail_ledger as rail, agent_purchase_ledger as ledger
from db.buyer_vault import hash_agent_user_ref
from db.database import IS_POSTGRES, database
from routes import agent_commerce_purchases as door, agent_user_auth
from services import agent_rollout, issuing_agent_assertion, mcp_oauth_as as oauth

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="Postgres runs the same cases from the _postgres module")
BASE = "/agent/v2/commerce/purchases"
PATH = BASE + "/history/recent"
AGENT, OTHER = "agent_history", "agent_history_other"
ISSUER = "https://orders.example"
RESOURCE = "https://commerce.example/mcp"
PLACED = datetime(2026, 1, 4, 1, 30, tzinfo=timezone.utc)
FLAG = "AGENPAZ_ORDER_HISTORY_ENABLED"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _direct(subject="ada", agent=AGENT):
    token = jwt.encode({"iss": ISSUER, "sub": subject, "aud": "pivota", "exp": int(time.time()) + 300},
                       KEY, algorithm="RS256", headers={"kid": "example"})
    return {"X-API-Key": agent, "X-Agent-User-JWT": token}


def _hosted(client="one", agent=AGENT, scope="pivota.checkout", subject="ada"):
    token = oauth.mint_access_token(subject=subject, audience=RESOURCE, scope=[scope], ttl_seconds=300,
                                    extra_claims={"client_id": client})
    return {"X-API-Key": agent, "X-Pivota-Purchase-OAuth": token}


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(ledger.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    monkeypatch.setenv("PIVOTA_ENV", "test")
    monkeypatch.setenv(agent_rollout.ROLLOUT, json.dumps([[a, "custom", "pilot_open", 25] for a in (AGENT, OTHER)]))
    monkeypatch.delenv(agent_rollout.PILOTS, raising=False)
    monkeypatch.delenv("AGENT_PURCHASE_ACCESS_READ_ENABLED", raising=False)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    jwk.update(kid="example", use="sig", alg="RS256")
    monkeypatch.setenv("AGENT_USER_JWKS_JSON", json.dumps({"keys": [jwk]}))
    monkeypatch.setenv("AGENT_USER_JWT_ISSUER", ISSUER)
    monkeypatch.setenv("AGENT_USER_JWT_AUDIENCE", "pivota")
    monkeypatch.delenv("AGENT_USER_JWT_ISSUERS", raising=False)
    monkeypatch.setattr(agent_user_auth, "resolve_agent_id_by_api_key", AsyncMock(return_value=AGENT))
    app = FastAPI()
    app.include_router(door.router)

    async def context(request: Request):
        return SimpleNamespace(agent_id=request.headers.get("x-api-key"), allowed_merchants=None)

    app.dependency_overrides[door.get_agent_context] = context
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        async with database.transaction(force_rollback=True):
            await rail.ensure_a2a_rail_schema()
            await ledger.ensure_agent_purchase_schema()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                yield http
    finally:
        if not was_connected:
            await database.disconnect()


async def _purchase(*, ref=ISSUER + ":ada", agent=AGENT, state="completed", placed=PLACED, parent=True, **changes):
    row = await rail.create_purchase(
        agent_id=agent, agent_user_ref_hash=hash_agent_user_ref(ref), merchant_domain="brand.example",
        checkout_url="https://brand.example/private", product_name="Glow Serum", variant_title="Blue",
        currency="USD", quantity=2, our_price_minor=1500, buyer_email="private@example.test",
        shipping_address={"addressLine1": "Private St"},
    )
    update = {"state": state, "terminal_at": placed, "final_total_minor": 3250, "merchant_order_id": "hidden",
              "merchant_order_status_url": "https://brand.example/private?token=secret", **changes}
    await database.execute(
        "UPDATE a2a_rail_purchases SET " + ", ".join(f"{c}=:{c}" for c in update) + " WHERE id=:id",
        {**update, "id": row["id"]},
    )
    return await ledger.ensure_a2a_parent(row["id"]) if parent else row["id"]


async def test_exact_projection_only_completed_owner_and_foreign_cursor(client):
    assert (await client.get(PATH, headers=_direct())).json() == {"orders": [], "next_before": None}
    pp = await _purchase()
    foreign = await _purchase(ref=ISSUER + ":grace")
    partner = await _purchase(agent=OTHER)
    for state in ("failed", "refused", "expired", "paying", "quoting"):
        await _purchase(state=state, placed=PLACED.replace(day=5))
    await _purchase(placed=PLACED.replace(day=5), pending_write="unresolved")
    r = await client.get(PATH + "?limit=1", headers=_direct())
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"orders": [{"order_id": pp, "status": "completed", "merchant_domain": "brand.example",
                                    "product_name": "Glow Serum", "variant_title": "Blue", "quantity": 2,
                                    "currency": "USD", "final_total_minor": 3250,
                                    "placed_at": "2026-01-04T01:30:00Z"}], "next_before": None}
    for cursor in (foreign, partner, "pp_" + "0" * 24):
        r = await client.get(PATH, params={"before": cursor}, headers=_direct())
        assert r.status_code == 400 and r.json() == {"error": "invalid_request"}
    assert (await client.get(PATH, params={"before": pp}, headers=_direct())).json()["orders"] == []


async def test_pagination_stable_ties_and_newer_attempts(client):
    oldest = await _purchase(placed=PLACED.replace(day=1))
    ties = sorted([await _purchase() for _ in range(6)], reverse=True)
    result = (await client.get(PATH, headers=_direct())).json()
    assert [o["order_id"] for o in result["orders"]] == ties[:5]
    assert result["next_before"] == ties[4]
    await _purchase(placed=PLACED.replace(day=6))
    page = (await client.get(PATH, params={"before": result["next_before"]}, headers=_direct())).json()
    assert [o["order_id"] for o in page["orders"]] == [ties[5], oldest]
    assert page["next_before"] is None


async def test_receipt_labels_omit_secrets_and_urls(client):
    await _purchase(product_name="https://example.test/token", variant_title=" 4111 1111 1111 1111 ")
    await _purchase(product_name="a@example.test", variant_title="x\nnext")
    result = (await client.get(PATH, headers=_direct())).json()
    assert len(result["orders"]) == 2
    assert all(o["product_name"] is None and o["variant_title"] is None for o in result["orders"])


async def test_vic_zero_and_largest_safe_total_survive_history(client):
    await _purchase(placed=PLACED.replace(day=1), final_total_minor=2**53 - 1)
    vic = await _purchase(order_id="vic:example", final_total_minor=0)
    r = await client.get(PATH, headers=_direct())
    assert r.status_code == 200
    orders = r.json()["orders"]
    assert [o["final_total_minor"] for o in orders] == [0, 2**53 - 1]
    assert orders[0]["order_id"] == vic and orders[0]["status"] == "completed"
    assert "vic:example" not in r.text


@pytest.mark.parametrize("total", [-1, 2**53])
async def test_negative_or_unsafe_total_is_unavailable(client, total):
    await _purchase(final_total_minor=total)
    r = await client.get(PATH, headers=_direct())
    assert r.status_code == 503 and r.json() == {"error": "ledger_unavailable"}


def test_do_not_coerce_non_integer_totals():
    # SQL integer columns may coerce values on insert. Test this boundary before JSON serialization.
    row = {"terminal_at": PLACED, "order_id": "pp_" + "a" * 24, "merchant_domain": "brand.example",
           "currency": "USD", "quantity": 1, "product_name": None, "variant_title": None}
    for total in (False, True, "0", 0.0):
        with pytest.raises(ValueError, match="Invalid receipt"):
            door.order_history._receipt({**row, "final_total_minor": total})


async def test_incomplete_or_mismatched_parent_is_an_outage_and_does_not_heal(client):
    pid = await _purchase(parent=False)
    r = await client.get(PATH, headers=_direct())
    assert r.status_code == 503 and pid not in r.text
    assert await database.fetch_val("SELECT id FROM agent_purchases WHERE rail_purchase_id=:id", {"id": pid}) is None
    pp = await ledger.ensure_a2a_parent(pid)
    await database.execute("UPDATE agent_purchases SET agent_id=:agent WHERE id=:pp", {"agent": OTHER, "pp": pp})
    assert (await client.get(PATH, headers=_direct())).status_code == 503
    assert (await client.get(PATH, headers=_direct(agent=OTHER))).json()["orders"] == []


async def test_bad_receipt_or_failed_ledger_is_not_empty_history(client, monkeypatch):
    await _purchase(final_total_minor=None)
    assert (await client.get(PATH, headers=_direct())).status_code == 503
    monkeypatch.setattr(door.order_history, "recent_orders", AsyncMock(side_effect=RuntimeError("private-error")))
    r = await client.get(PATH, headers=_direct())
    assert r.status_code == 503 and r.headers["cache-control"] == "no-store" and "private-error" not in r.text


async def test_no_identity_overrides_or_ambiguous_query(client):
    for query in ("limit=0", "limit=11", "limit=1.5", "limit=1&limit=1", "limit=", "before=",
                  "before=ap_" + "a"*24, "agent_id=other", "buyer_ref=other", "before=pp_%00"):
        assert (await client.get(PATH + "?" + query, headers=_direct())).status_code == 400


async def test_disabled_and_unapproved_buyers_cannot_enumerate_but_known_read_survives(client, monkeypatch):
    pp = await _purchase()
    for env, value in ((FLAG, ""), (ledger.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "0"), ("PIVOTA_ENV", "sandbox")):
        with monkeypatch.context() as change:
            change.setenv(env, value)
            assert (await client.get(PATH, headers=_direct())).status_code == 404
    for registry in (None, "[]", "invalid", *(json.dumps([[AGENT, "custom", mode, 25]])
                                              for mode in ("off", "review", "discovery", "pilot"))):
        if registry is None:
            monkeypatch.delenv(agent_rollout.ROLLOUT, raising=False)
        else:
            monkeypatch.setenv(agent_rollout.ROLLOUT, registry)
        assert (await client.get(PATH, headers=_direct())).status_code == 404
        assert (await client.get(f"{BASE}/{pp}", headers=_direct())).status_code == 200
    now = int(time.time())
    key = agent_rollout.fingerprint("buyer-v1", AGENT, ISSUER, "direct", "ada")
    monkeypatch.setenv(agent_rollout.PILOTS, json.dumps([[key, now - 60, now + 60, True]]))
    assert (await client.get(PATH, headers=_direct())).status_code == 200
    assert (await client.get(PATH, headers=_direct("other"))).status_code == 404


async def test_direct_guest_missing_mixed_and_duplicate_credentials(client, monkeypatch):
    direct = list(_direct().items())
    for headers in (direct[:1], direct[1:], direct + direct, direct + [direct[1]], _direct("mcpguest_123"),
                    direct + [("Authorization", "Bearer other")], direct + [("X-Pivota-Buyer-Token", "other")],
                    direct + [("X-Buyer-Ref", "other")], direct + [("X-Agent-API-Key", "other")],
                    direct + [("X-Checkout-Token", "other")], direct + [("X-Pivota-Purchase-OAuth", "invalid")]):
        assert (await client.get(PATH, headers=headers)).status_code in {401, 404}
    monkeypatch.setenv("ISSUING_AGENT_EXCLUDED_AGENT_IDS", AGENT)
    assert (await client.get(PATH, headers=direct)).status_code == 404


async def test_oauth_subject_client_scope_and_revocation(client, monkeypatch):
    pem = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    for name, value in {
        "MCP_OAUTH_AS_PRIVATE_KEY_PEM": pem, "MCP_OAUTH_AS_ISSUER": "https://auth.example",
        "MCP_OAUTH_AS_ALLOWED_RESOURCES": RESOURCE, "MCP_PURCHASE_RESOURCE": RESOURCE,
        "MCP_PURCHASE_CLIENT_ID": "one", "MCP_PURCHASE_AGENT_ID": AGENT, "MCP_PURCHASE_OAUTH_ENABLED": "1",
        "MCP_PURCHASE_CLIENTS_JSON": json.dumps([["two", OTHER, "SECOND"]]),
    }.items():
        monkeypatch.setenv(name, value)
    lookup = AsyncMock(return_value=AGENT)
    monkeypatch.setattr(issuing_agent_assertion, "agent_for_oauth_client", lookup)
    ref = "mcp_" + hashlib.sha256(json.dumps([oauth.issuer(), "one", "ada"]).encode()).hexdigest()
    order = await _purchase(ref=ref)
    assert (await client.get(PATH, headers=_hosted())).json()["orders"][0]["order_id"] == order
    assert (await client.get(PATH, headers=list(_hosted().items()) * 2)).status_code == 401
    assert (await client.get(PATH, headers=_hosted(subject="grace"))).json()["orders"] == []
    assert (await client.get(PATH, headers=_direct())).json()["orders"] == []
    assert (await client.get(PATH, headers=_hosted(scope="pivota.discovery"))).status_code == 404
    assert (await client.get(PATH, headers=_hosted(client="two"))).status_code == 401
    lookup.return_value = OTHER
    assert (await client.get(PATH, headers=_hosted("two", OTHER))).json()["orders"] == []
    assert (await client.get(PATH, headers=_hosted())).status_code == 401
    lookup.return_value = AGENT
    monkeypatch.setenv(agent_rollout.ROLLOUT, json.dumps([[AGENT, "chatgpt", "review", 25]]))
    assert (await client.get(PATH, headers=_hosted())).status_code == 404
    assert (await client.get(f"{BASE}/{order}", headers=_hosted())).status_code == 200
