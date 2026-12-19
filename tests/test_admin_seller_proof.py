"""Admin-only inspection and audited block removal. The Postgres arm uses migration 336."""

from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from db.database import IS_POSTGRES, database
from routes import admin_seller_proof as route
from services import seller_proof_state as sps
from tests.test_seller_proof_writer import _apply_336, _drop
from utils.auth import get_current_user

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="Postgres collects these from the _postgres file")
BODY = {"canonical_domain": "merchant.example", "market": "US", "reason": "Checked corrected merchant pricing evidence"}
LIFT = route.PREFIX + "/lift"


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setenv(sps.MODE_ENV, "report")
    if not database.is_connected:
        await database.connect()
    await _drop()
    await _apply_336()
    if not IS_POSTGRES:
        await database.execute("""CREATE TABLE seller_proof_lifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, canonical_domain TEXT NOT NULL, market TEXT NOT NULL,
            blocked_code TEXT NOT NULL, reason TEXT NOT NULL, lifted_by TEXT NOT NULL,
            lifted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    app = FastAPI()
    app.include_router(route.router)
    app.add_middleware(route.SellerProofDarkMiddleware)
    principal = {"sub": "admin_53", "role": "admin", "email": "ignored@example.com"}
    app.dependency_overrides[get_current_user] = lambda: principal
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            yield http, principal
    finally:
        await _drop()
        if IS_POSTGRES:
            await database.disconnect()


async def _block(market="US"):
    await database.execute("""INSERT INTO seller_proof_state
        (canonical_domain, market, state, good_orders, blocked_code, blocked_at)
        VALUES ('merchant.example', :m, 'blocked', 3, 'pulled', CURRENT_TIMESTAMP)""", {"m": market})


@pytest.mark.parametrize("mode", ["report", "on"])
async def test_lift_keeps_count_and_logs_old_code_and_admin_id_once(client, monkeypatch, mode):
    http, _ = client
    monkeypatch.setenv(sps.MODE_ENV, mode)
    await _block()
    await _block("CA")
    if IS_POSTGRES:
        await database.execute("ALTER SEQUENCE seller_proof_lifts_id_seq RESTART WITH 73")
    response = await http.post(LIFT, json=BODY)
    assert response.status_code == 200, response.text
    assert response.json() == {"domain": "merchant.example", "market": "US", "state": "trial",
                               "good_orders": 3, "lift_id": 73 if IS_POSTGRES else 1}
    assert (await http.post(LIFT, json=BODY)).status_code == 409
    assert (await http.post(LIFT, json={**BODY, "market": "SG"})).status_code == 409
    audit = await database.fetch_all("SELECT * FROM seller_proof_lifts")
    assert len(audit) == 1
    assert dict(audit[0]) == {**BODY, "id": response.json()["lift_id"], "blocked_code": "pulled",
                              "lifted_by": "admin_53", "lifted_at": audit[0]["lifted_at"]}
    trial, = (await http.get(route.PREFIX, params={"state": "trial"})).json()
    assert trial["blocked_at"] is None and trial["blocked_code"] is None and trial["good_orders"] == 3
    assert trial["market"] == "US"
    blocked, = (await http.get(route.PREFIX, params={"state": "blocked"})).json()
    assert blocked["market"] == "CA"


async def test_list_filters_orders_limits_and_projects_only_state(client):
    http, _ = client
    await _block()
    await _block("AU")
    await database.execute("UPDATE seller_proof_state SET updated_at = '2020-01-01' WHERE market = 'AU'")
    result = await http.get(route.PREFIX, params={"state": "blocked", "limit": 1})
    row, = result.json()
    assert row["market"] == "US"
    assert set(row) == {"domain", "market", "state", "good_orders", "blocked_code", "blocked_at", "updated_at"}
    assert (await http.get(route.PREFIX, params={"state": "invalid"})).status_code == 422
    assert (await http.get(route.PREFIX, params={"limit": 0})).status_code == 422


async def test_bad_reason_or_spoofed_actor_is_rejected(client):
    http, _ = client
    await _block()
    for fields in ({"reason": "  123456789  "}, {"reason": "x" * 2001}, {"lifted_by": "someone"}):
        assert (await http.post(LIFT, json={**BODY, **fields})).status_code == 422
    assert await database.fetch_val("SELECT count(*) FROM seller_proof_lifts") == 0


@pytest.mark.parametrize("reason", [
    "Reviewed the store", "x" * 50, "hold hold hold hold hold",
    "TODO replace with actual investigation", "Verified the corrected\nstore amount",
])
async def test_filler_reasons_cannot_clear_a_block(client, reason):
    http, _ = client
    await _block()
    assert (await http.post(LIFT, json={**BODY, "reason": reason})).status_code == 422
    assert await database.fetch_val("SELECT state FROM seller_proof_state") == "blocked"
    assert await database.fetch_val("SELECT count(*) FROM seller_proof_lifts") == 0


async def test_non_admin_and_missing_actor(client):
    http, principal = client
    principal["role"] = "merchant"
    assert (await http.get(route.PREFIX)).status_code == 403
    assert (await http.post(LIFT, json=BODY)).status_code == 403
    principal.update(role="admin", sub="")
    assert (await http.post(LIFT, json=BODY)).status_code == 403


@pytest.mark.parametrize("sub,email", [("admin_key", "a@example.com"), ("test-user", "b@example.com"),
                                        ("person", "admin_key@local"), ("person", "")])
async def test_only_personal_admin_accounts_may_lift(client, sub, email):
    http, principal = client
    principal.update(sub=sub, email=email)
    await _block()
    assert (await http.post(LIFT, json=BODY)).status_code == 403
    assert await database.fetch_val("SELECT count(*) FROM seller_proof_lifts") == 0


async def test_off_no_query_even_for_a_malformed_body(client, monkeypatch):
    http, _ = client
    monkeypatch.delenv(sps.MODE_ENV)
    with monkeypatch.context() as ctx:
        untouched = Mock(side_effect=AssertionError("off consulted the database"))
        ctx.setattr(database, "transaction", untouched)
        ctx.setattr(database, "fetch_all", untouched)
        assert (await http.get(route.PREFIX)).status_code == 404
        assert (await http.post(LIFT, json=BODY)).status_code == 404
        assert (await http.post(LIFT, content="{", headers={"content-type": "application/json"})).status_code == 404
        untouched.assert_not_called()


async def test_failure_after_audit_rolls_back_both_changes(client, monkeypatch):
    http, _ = client
    await _block()
    monkeypatch.setattr(route, "_UPDATE", "UPDATE seller_proof_state SET good_orders = -1"
                        " WHERE canonical_domain = :domain AND market = :market AND :state = 'trial'"
                        " RETURNING good_orders")
    response = await http.post(LIFT, json=BODY)
    assert response.status_code == 503 and BODY["reason"] not in response.text
    assert await database.fetch_val("SELECT count(*) FROM seller_proof_lifts") == 0
    assert await database.fetch_val("SELECT state FROM seller_proof_state") == "blocked"
