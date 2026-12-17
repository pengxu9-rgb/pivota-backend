"""routes/agent_go_live.py over HTTP: the partner's Go live answer and the staff Approve / Suspend gate (migration 333).

The rows are written by the real store (db/agent_purchase_access.record_checks, the job's writer); only the login is
replaced (get_current_user returns the token's claims).
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from db import agent_purchase_access as store
from db.database import IS_POSTGRES, database
from routes import agent_go_live as go_live
from tests.agent_purchase_access_fixtures import drop_333, reset_333
from utils.auth import get_current_user

AGENT = "agent_golive_route1"
OTHER = "agent_golive_route2"
OWNER = {"role": "agent", "agent_id": AGENT, "email": "dev@partner.test", "user_id": 7}
STRANGER = {"role": "agent", "agent_id": OTHER, "email": "dev@other.test", "user_id": 8}
ADMIN = {"role": "admin", "email": "lead@pivota.test", "membership_type": "employee"}
EMPLOYEE = {"role": "employee", "email": "ops@pivota.test", "membership_type": "employee"}
MERCHANT_TOKEN_ADMIN = {"role": "admin", "email": "x@shop.test", "membership_type": "merchant"}

ALL_OK = [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]]
CALLER = {"user": OWNER}


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    if not database.is_connected:
        await database.connect()
    monkeypatch.setenv(go_live.ROUTES_ENABLED_ENV, "true")
    # The staff list names each agent from agents (production's table; a gate database may already have it).
    await database.execute("CREATE TABLE IF NOT EXISTS agents (agent_id VARCHAR(50) PRIMARY KEY, agent_name TEXT)")
    await reset_333()
    CALLER["user"] = OWNER
    try:
        yield
    finally:
        if IS_POSTGRES:
            await database.disconnect()


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(go_live.router)
    app.include_router(go_live.employee_router)
    app.dependency_overrides[get_current_user] = lambda: CALLER["user"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_dark_every_route_is_404_before_the_login(client, monkeypatch):
    monkeypatch.delenv(go_live.ROUTES_ENABLED_ENV)
    CALLER["user"] = None  # not even looked at
    for method, path in (("GET", f"/agents/{AGENT}/go-live"), ("GET", "/employee/go-live/agents"),
                         ("POST", f"/employee/go-live/agents/{AGENT}/approve"),
                         ("POST", f"/employee/go-live/agents/{AGENT}/suspend")):
        assert (await client.request(method, path)).status_code == 404, path


async def test_a_partner_with_no_row_yet_sees_not_ready_and_where_to_fix_each_check(client):
    resp = await client.get(f"/agents/{AGENT}/go-live")
    assert resp.status_code == 200
    out = resp.json()
    assert (out["status"], out["checked_at"], out["next_check_within_minutes"]) == ("not_ready", None, 30)
    assert [(c["name"], c["passed"], c["reason"], c["fix"]) for c in out["checks"]] == [
        ("agent_active_key", False, "not_checked_yet", "api_keys"),
        ("issuer_registered", False, "not_checked_yet", "buyer_identity"),
        ("sandbox_issuer", False, "not_checked_yet", "sandbox"),
        ("sandbox_purchase_completed", False, "not_checked_yet", "sandbox")]


async def test_a_partner_sees_in_review_then_live_then_paused(client):
    now = datetime.now(timezone.utc)
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=now)
    out = (await client.get(f"/agents/{AGENT}/go-live")).json()
    assert out["status"] == "in_review" and all(c["passed"] and c["reason"] == "ok" for c in out["checks"])
    assert out["checked_at"] is not None
    await store.approve(AGENT, by="lead@pivota.test")
    assert (await client.get(f"/agents/{AGENT}/go-live")).json()["status"] == "live"
    await store.suspend(AGENT, by="lead@pivota.test")
    out = (await client.get(f"/agents/{AGENT}/go-live")).json()
    assert out["status"] == "paused" and "approved_by" not in out and "suspended_by" not in out


async def test_a_partner_cannot_read_another_agents_page(client):
    CALLER["user"] = STRANGER
    assert (await client.get(f"/agents/{AGENT}/go-live")).status_code == 403


async def test_before_333_the_routes_say_unavailable(client):
    await drop_333()
    assert (await client.get(f"/agents/{AGENT}/go-live")).status_code == 503


async def test_staff_approve_is_admin_only_needs_passing_checks_and_records_who(client):
    await store.record_checks(AGENT, store.PRODUCTION, [*ALL_OK[:3], store.CheckResult(
        store.SANDBOX_PURCHASE_COMPLETED, "no_completed_purchase")])
    for user in (OWNER, EMPLOYEE, MERCHANT_TOKEN_ADMIN):
        CALLER["user"] = user
        assert (await client.post(f"/employee/go-live/agents/{AGENT}/approve")).status_code == 403
    CALLER["user"] = ADMIN
    assert (await client.post(f"/employee/go-live/agents/{OTHER}/approve")).status_code == 404
    resp = await client.post(f"/employee/go-live/agents/{AGENT}/approve")
    assert resp.status_code == 409 and resp.json()["detail"] == "not_ready"
    listed = (await client.get("/employee/go-live/agents")).json()["agents"]
    assert [(a["agent_id"], a["status"], a["can_approve"]) for a in listed] == [(AGENT, "not_ready", False)]
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    listed = (await client.get("/employee/go-live/agents?status=ready_for_review")).json()["agents"]
    assert [(a["agent_id"], a["can_approve"]) for a in listed] == [(AGENT, True)]
    resp = await client.post(f"/employee/go-live/agents/{AGENT}/approve")
    assert resp.status_code == 200
    out = resp.json()
    assert (out["status"], out["approved_by"], out["can_approve"]) == ("approved", "lead@pivota.test", False)
    assert out["approved_at"] is not None
    assert (await client.get("/employee/go-live/agents?status=bogus")).status_code == 422


async def test_any_staff_may_suspend_and_a_partner_may_not(client):
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    await store.approve(AGENT, by="lead@pivota.test")
    CALLER["user"] = OWNER
    assert (await client.post(f"/employee/go-live/agents/{AGENT}/suspend")).status_code == 403
    CALLER["user"] = EMPLOYEE
    out = (await client.post(f"/employee/go-live/agents/{AGENT}/suspend")).json()
    assert (out["status"], out["suspended_by"]) == ("suspended", "ops@pivota.test")
    assert await store.approved_agent_ids(store.PRODUCTION) == []


def test_the_staff_routes_are_not_under_employee_agents_where_an_agent_id_route_would_shadow_them():
    from routes.employee_agent_mgmt import router as employee_agents

    shadowing = [r.path for r in employee_agents.routes if r.path == "/employee/agents/{agent_id}"]
    assert shadowing, "the route this module avoids still exists"
    assert all(not r.path.startswith("/employee/agents/") for r in go_live.employee_router.routes)


def test_main_mounts_both_routers():
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parents[1] / "main.py").read_text())
    mounted = {a.id for node in ast.walk(tree) if isinstance(node, ast.Call)
               and getattr(node.func, "attr", "") == "include_router" for a in node.args if isinstance(a, ast.Name)}
    assert {"agent_go_live_router", "agent_go_live_employee_router"} <= mounted
