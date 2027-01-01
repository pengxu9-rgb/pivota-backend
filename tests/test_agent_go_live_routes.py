"""routes/agent_go_live.py over HTTP: the partner's Go live answer and the staff list, Suspend and Lift suspension
(migration 333, rev 2: approval is automatic, there is no Approve route).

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
from tests.agent_purchase_access_fixtures import agents_table, drop_333, put_agent, reset_333
from utils.auth import get_current_user

AGENT = "agent_golive_route1"
OTHER = "agent_golive_route2"
OWNER = {"role": "agent", "agent_id": AGENT, "email": "dev@partner.test", "user_id": 7}
STRANGER = {"role": "agent", "agent_id": OTHER, "email": "dev@other.test", "user_id": 8}
# Employee-portal logins carry their employee_id (utils.auth.get_current_employee requires it).
ADMIN = {"role": "admin", "email": "lead@pivota.test", "membership_type": "employee", "employee_id": "emp_lead"}
EMPLOYEE = {"role": "employee", "email": "ops@pivota.test", "membership_type": "employee", "employee_id": "emp_ops"}
EMPLOYEE_NO_ID = {"role": "employee", "email": "ops@pivota.test", "membership_type": "employee"}
MERCHANT_TOKEN_ADMIN = {"role": "admin", "email": "x@shop.test", "membership_type": "merchant"}

ALL_OK = [store.CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]]
CALLER = {"user": OWNER}


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    if not database.is_connected:
        await database.connect()
    monkeypatch.setenv(go_live.ROUTES_ENABLED_ENV, "true")
    monkeypatch.delenv("AGENT_STARTER_CAPS_ENABLED", raising=False)  # off unless a test turns it on
    # The staff list names each agent from agents (production's table; a gate database may already have it).
    await agents_table()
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
    app.include_router(go_live.public_router)
    app.include_router(go_live.employee_router)
    app.dependency_overrides[get_current_user] = lambda: CALLER["user"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_dark_every_route_is_404_before_the_login(client, monkeypatch):
    monkeypatch.delenv(go_live.ROUTES_ENABLED_ENV)
    CALLER["user"] = None  # not even looked at
    for method, path in (("GET", f"/agents/{AGENT}/go-live"), ("GET", "/employee/go-live/agents"),
                         ("GET", f"/agents/{AGENT}/go-live/terms"), ("POST", f"/agents/{AGENT}/go-live/terms"),
                         ("POST", f"/employee/go-live/agents/{AGENT}/suspend"),
                         ("POST", f"/employee/go-live/agents/{AGENT}/lift-suspension")):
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
        ("sandbox_purchase_completed", False, "not_checked_yet", "sandbox"),
        ("owner_terms_accepted", False, "not_checked_yet", "partner_terms")]
    assert out["starter_limits"] is None


async def test_chance_waiver_preserves_partner_contract_without_passing_stale_checks(client, monkeypatch):
    agent = "agent_e20b4b3d56563d4f"
    CALLER["user"] = {**OWNER, "agent_id": agent}
    before = [store.CheckResult(c.name, "sandbox_not_set_up") if c.name.startswith("sandbox_") else c
              for c in ALL_OK]
    await store.record_checks(agent, store.PRODUCTION, before)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    await store.record_checks(agent, store.PRODUCTION, [ALL_OK[0], ALL_OK[1], ALL_OK[4]])
    out = (await client.get(f"/agents/{agent}/go-live")).json()
    assert out["status"] == "live"
    assert [c["name"] for c in out["checks"]] == list(store.CHECKS[store.PRODUCTION])
    assert [c["name"] for c in out["checks"] if c.get("waived")] == ["sandbox_issuer", "sandbox_purchase_completed"]
    for c in out["checks"][2:4]:
        assert not c["passed"] and c["checked_at"] is None and c["reason"] == "not_checked_yet"
    CALLER["user"] = EMPLOYEE
    [staff] = (await client.get("/employee/go-live/agents")).json()["agents"]
    assert [c["name"] for c in staff["checks"]] == ["agent_active_key", "issuer_registered", "owner_terms_accepted"]
    assert staff["history"][0]["detail"] == "sandbox_waived=2"


async def test_a_partner_sees_live_with_starter_limits_then_paused_then_not_ready(client, monkeypatch):
    monkeypatch.setenv("AGENT_STARTER_CAPS_ORDERS_PER_DAY", "4")
    monkeypatch.setenv("AGENT_STARTER_CAPS_ENABLED", "true")
    terms_missing = [*ALL_OK[:4], store.CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_not_accepted")]
    await store.record_checks(AGENT, store.PRODUCTION, terms_missing)
    out = (await client.get(f"/agents/{AGENT}/go-live")).json()
    assert out["status"] == "not_ready" and out["checks"][-1] == {
        **out["checks"][-1], "passed": False, "reason": "terms_not_accepted", "fix": "partner_terms"}
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    out = (await client.get(f"/agents/{AGENT}/go-live")).json()
    assert out["status"] == "live" and all(c["passed"] and c["reason"] == "ok" for c in out["checks"])
    assert out["starter_limits"] == {"orders_per_day": 4, "lift_after_clean_orders": 20, "spend_per_day_minor": {
        "USD": 50000, "CAD": 70000, "SGD": 70000, "AUD": 75000}}
    await store.lift_caps(AGENT)
    assert (await client.get(f"/agents/{AGENT}/go-live")).json()["starter_limits"] is None
    await store.suspend(AGENT, by=store.AUTO_SIGNALS, reason="refusal_spike")
    out = (await client.get(f"/agents/{AGENT}/go-live")).json()
    assert out["status"] == "paused" and out["starter_limits"] is None
    for hidden in ("approved_by", "suspended_by", "suspend_reason", "history", "on_env_list"):
        assert hidden not in out, hidden


async def test_a_partner_cannot_read_another_agents_page(client):
    CALLER["user"] = STRANGER
    assert (await client.get(f"/agents/{AGENT}/go-live")).status_code == 403


async def test_before_333_the_routes_say_unavailable(client):
    await drop_333()
    assert (await client.get(f"/agents/{AGENT}/go-live")).status_code == 503


async def test_there_is_no_approve_route(client):
    CALLER["user"] = ADMIN
    await store.record_checks(AGENT, store.PRODUCTION, [*ALL_OK[:4], store.CheckResult(
        store.OWNER_TERMS_ACCEPTED, "terms_not_accepted")])
    assert (await client.post(f"/employee/go-live/agents/{AGENT}/approve")).status_code in (404, 405)
    assert not [r for r in go_live.employee_router.routes if "approve" in r.path]
    assert (await store.get(AGENT, store.PRODUCTION))["status"] == store.NOT_READY


async def test_with_the_caps_switch_off_no_limit_is_shown_to_the_partner_and_staff_see_it_off(client, monkeypatch):
    monkeypatch.delenv("AGENT_STARTER_CAPS_ENABLED", raising=False)
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    out = (await client.get(f"/agents/{AGENT}/go-live")).json()
    assert (out["status"], out["starter_limits"]) == ("live", None), "nothing enforced: nothing shown"
    CALLER["user"] = EMPLOYEE
    assert (await client.get("/employee/go-live/agents")).json()["starter_caps_enabled"] is False
    monkeypatch.setenv("AGENT_STARTER_CAPS_ENABLED", "true")
    assert (await client.get("/employee/go-live/agents")).json()["starter_caps_enabled"] is True
    CALLER["user"] = OWNER
    assert (await client.get(f"/agents/{AGENT}/go-live")).json()["starter_limits"] is not None


async def test_staff_list_shows_status_reason_history_and_an_env_list_conflict(client, monkeypatch):
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    await store.suspend(AGENT, by=store.AUTO_SIGNALS, reason="outcome_unknown_spike")
    await store.record_checks(OTHER, store.PRODUCTION, ALL_OK[:4] + [store.CheckResult(
        store.OWNER_TERMS_ACCEPTED, "terms_not_accepted")])
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", AGENT)
    for user in (OWNER, MERCHANT_TOKEN_ADMIN, EMPLOYEE_NO_ID):
        CALLER["user"] = user
        assert (await client.get("/employee/go-live/agents")).status_code == 403
    CALLER["user"] = EMPLOYEE
    listed = {a["agent_id"]: a for a in (await client.get("/employee/go-live/agents")).json()["agents"]}
    a = listed[AGENT]
    assert (a["status"], a["suspended_by"], a["suspend_reason"], a["on_env_list"]) == (
        "suspended", "auto:signals", "outcome_unknown_spike", True), "suspended, yet the env list still admits it"
    assert [(h["event"], h["actor"], h["reason"]) for h in a["history"]] == [
        ("suspended", "auto:signals", "outcome_unknown_spike"), ("approved", "auto:checks", "checks_passed")]
    assert (listed[OTHER]["status"], listed[OTHER]["on_env_list"], listed[OTHER]["history"]) == ("not_ready", False, [])
    only = (await client.get("/employee/go-live/agents?status=suspended")).json()["agents"]
    assert [x["agent_id"] for x in only] == [AGENT]
    assert (await client.get("/employee/go-live/agents?status=ready_for_review")).status_code == 422


async def test_any_staff_may_suspend_only_admins_lift_and_a_partner_may_do_neither(client):
    await put_agent(AGENT, "Aurora")
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    for user in (OWNER, STRANGER, MERCHANT_TOKEN_ADMIN, EMPLOYEE_NO_ID):
        CALLER["user"] = user
        assert (await client.post(f"/employee/go-live/agents/{AGENT}/suspend")).status_code == 403
    CALLER["user"] = EMPLOYEE
    resp = await client.post("/employee/go-live/agents/agent_not_an_agent/suspend")
    assert resp.status_code == 404 and resp.json()["detail"] == "unknown_agent"
    out = (await client.post(f"/employee/go-live/agents/{AGENT}/suspend")).json()
    assert (out["status"], out["suspended_by"], out["suspend_reason"]) == ("suspended", "ops@pivota.test", "staff")
    assert await store.approved_agent_ids(store.PRODUCTION) == []
    for user in (OWNER, EMPLOYEE, MERCHANT_TOKEN_ADMIN):
        CALLER["user"] = user
        assert (await client.post(f"/employee/go-live/agents/{AGENT}/lift-suspension")).status_code == 403
    CALLER["user"] = ADMIN
    out = (await client.post(f"/employee/go-live/agents/{AGENT}/lift-suspension")).json()
    assert (out["status"], out["suspended_by"], out["approved_by"]) == ("not_ready", None, None)
    assert out["history"][0] == {**out["history"][0], "event": "suspension_lifted", "actor": "lead@pivota.test"}
    resp = await client.post(f"/employee/go-live/agents/{AGENT}/lift-suspension")
    assert resp.status_code == 409 and resp.json()["detail"] == "not_suspended"
    assert (await client.post(f"/employee/go-live/agents/{OTHER}/lift-suspension")).status_code == 404


async def test_staff_block_an_agent_before_its_first_check_and_the_job_never_approves_it(client):
    await put_agent(OTHER, "Bramble")
    assert await store.get(OTHER, store.PRODUCTION) is None, "never checked yet"
    CALLER["user"] = EMPLOYEE
    out = (await client.post(f"/employee/go-live/agents/{OTHER}/suspend")).json()
    assert (out["status"], out["suspended_by"]) == ("suspended", "ops@pivota.test")
    assert {c["reason"] for c in out["checks"]} == {"not_checked_yet"}
    assert [(h["event"], h["actor"]) for h in out["history"]] == [("suspended", "ops@pivota.test")]
    assert await store.record_checks(OTHER, store.PRODUCTION, ALL_OK) == store.SUSPENDED, "all passing: still blocked"
    assert await store.approved_agent_ids(store.PRODUCTION) == []
    assert [e["event"] for e in await store.pending_notices(store.PRODUCTION)] == ["suspended"]


async def test_a_suspend_an_env_list_would_ignore_is_refused_and_writes_nothing(client, monkeypatch):
    await put_agent(AGENT, "Aurora")
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK)
    CALLER["user"] = EMPLOYEE
    for env in ("A2A_RAIL_PILOT_AGENT_IDS", "AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS"):
        monkeypatch.setenv(env, AGENT)
        resp = await client.post(f"/employee/go-live/agents/{AGENT}/suspend")
        assert resp.status_code == 409 and resp.json()["detail"] == "on_env_list", env
        monkeypatch.delenv(env)
    row = await store.get(AGENT, store.PRODUCTION)
    assert row["status"] == store.APPROVED
    assert [e["event"] for e in await store.events(AGENT, store.PRODUCTION)] == ["approved"]


# --- partner terms ----------------------------------------------------------------------------------------------


@pytest.fixture
async def owner(monkeypatch):
    """The agent's portal owner through the real membership writer; the caller's token carries its identity_id, as
    routes/agent_account.login_agent's does."""
    from services import agent_partner_terms as partner_terms
    from tests.agent_purchase_access_fixtures import make_owner, owner_tables

    monkeypatch.delenv(partner_terms.VERSION_ENV, raising=False)
    await owner_tables()
    identity_id = await make_owner(AGENT, "owner-route-0001@partner.test")
    CALLER["user"] = {**OWNER, "identity_id": identity_id}
    return identity_id


async def test_the_owner_reads_the_terms_in_page_and_accepts_exactly_what_was_shown(client, owner, monkeypatch):
    from db import agent_purchase_access as access
    from services import agent_partner_terms as partner_terms

    shown = (await client.get(f"/agents/{AGENT}/go-live/terms")).json()
    assert (shown["terms_version"], shown["placeholder"], shown["accepted_at"], shown["can_accept"]) == (
        "placeholder-2026-12-17", True, None, True)
    assert shown["text"] == partner_terms.PLACEHOLDER_TEXT and shown["text_sha256"] == partner_terms.sha256(shown["text"])
    stale = {"terms_version": shown["terms_version"], "text_sha256": "f" * 64,
             "business_legal_name": "Example Partner Ltd", "authorized": True}
    resp = await client.post(f"/agents/{AGENT}/go-live/terms", json=stale)
    assert resp.status_code == 409 and resp.json()["detail"] == "terms_changed"
    body = {"terms_version": shown["terms_version"], "text_sha256": shown["text_sha256"],
            "business_legal_name": "  Example Partner Ltd ", "authorized": True}
    # The authority statement must be ticked and the business named; a refusal writes nothing.
    for bad, code in (({**body, "authorized": False}, "authorization_required"),
                      ({**body, "business_legal_name": "   "}, "business_legal_name_invalid"),
                      ({**body, "business_legal_name": "Example\u202ePartner"}, "business_legal_name_invalid"),
                      ({**body, "business_legal_name": "x" * 201}, "business_legal_name_invalid")):
        resp = await client.post(f"/agents/{AGENT}/go-live/terms", json=bad)
        assert (resp.status_code, resp.json()["detail"]) == (422, code), bad
    for missing in ("business_legal_name", "authorized"):
        resp = await client.post(f"/agents/{AGENT}/go-live/terms", json={k: v for k, v in body.items() if k != missing})
        assert resp.status_code == 422, missing
    assert await database.fetch_val("SELECT COUNT(*) FROM agent_terms_acceptances") == 0
    accepted = (await client.post(f"/agents/{AGENT}/go-live/terms", json=body)).json()
    assert accepted["accepted_at"] is not None and accepted["terms_version"] == shown["terms_version"]
    assert accepted["business_legal_name"] == "Example Partner Ltd"
    row = dict(await database.fetch_one(
        "SELECT agent_id, identity_id, business_legal_name, terms_version, text_sha256, accepted_at "
        "FROM agent_terms_acceptances"))
    assert row.pop("accepted_at") is not None, "when"
    # N4: the same acceptance again answers 200 with the first one and writes no row.
    repeat = await client.post(f"/agents/{AGENT}/go-live/terms", json=body)
    assert repeat.status_code == 200 and repeat.json()["accepted_at"] == accepted["accepted_at"]
    assert await database.fetch_val("SELECT COUNT(*) FROM agent_terms_acceptances") == 1
    assert row == {"agent_id": AGENT, "identity_id": owner, "business_legal_name": "Example Partner Ltd",
                   "terms_version": shown["terms_version"], "text_sha256": shown["text_sha256"]}, (
        "all six: the account (agent), the accepting portal identity (never an email), the name as typed (outer "
        "spaces trimmed), the version, the text's hash, the time")
    # A new version: the page shows the new text, not yet accepted, and the old body is refused.
    monkeypatch.setitem(partner_terms.TEXTS, "terms-2027-01", "Real partner terms (test text).\n")
    monkeypatch.setenv(partner_terms.VERSION_ENV, "terms-2027-01")
    again = (await client.get(f"/agents/{AGENT}/go-live/terms")).json()
    assert (again["terms_version"], again["placeholder"], again["accepted_at"]) == ("terms-2027-01", False, None)
    assert (await client.post(f"/agents/{AGENT}/go-live/terms", json=body)).status_code == 409
    monkeypatch.setenv(partner_terms.VERSION_ENV, "terms-not-in-this-build")
    assert (await client.get(f"/agents/{AGENT}/go-live/terms")).status_code == 503
    assert access.ACCEPTANCES_TABLE == "agent_terms_acceptances"


async def test_only_the_owner_accepts_never_staff_another_agent_or_a_login_without_the_membership(client, owner):
    from services import agent_partner_terms as partner_terms

    terms = partner_terms.current()
    body = {"terms_version": terms.version, "text_sha256": terms.text_sha256,
            "business_legal_name": "Example Partner Ltd", "authorized": True}
    for user, code in ((ADMIN, 403), (EMPLOYEE, 403), (STRANGER, 403),
                       ({**OWNER, "identity_id": "identity_not_a_member"}, 403), (OWNER, 403)):
        CALLER["user"] = user
        resp = await client.post(f"/agents/{AGENT}/go-live/terms", json=body)
        assert resp.status_code == code, (user, resp.text)
    CALLER["user"] = ADMIN  # staff may read the page, and are told they cannot accept
    shown = (await client.get(f"/agents/{AGENT}/go-live/terms")).json()
    assert shown["can_accept"] is False
    assert await database.fetch_val("SELECT COUNT(*) FROM agent_terms_acceptances") == 0


async def test_the_public_copy_needs_no_login_shows_any_real_version_and_never_a_placeholder(client, monkeypatch):
    from services import agent_partner_terms as partner_terms

    CALLER["user"] = None  # no login at all
    monkeypatch.delenv(partner_terms.VERSION_ENV, raising=False)  # readable whether or not it is in force
    resp = await client.get("/partner-terms/2026-12-17")
    assert resp.status_code == 200 and resp.headers["cache-control"] == "public, max-age=300"
    assert resp.json() == {"version": "2026-12-17", "text": partner_terms.TERMS_2026_12_17,
                           "sha256": partner_terms.sha256(partner_terms.TERMS_2026_12_17)}
    newer = (await client.get("/partner-terms/2026-12-18")).json()
    assert newer == {"version": "2026-12-18", "text": partner_terms.TERMS_2026_12_18,
                     "sha256": partner_terms.sha256(partner_terms.TERMS_2026_12_18)}
    for version in (partner_terms.PLACEHOLDER_VERSION, "2099-01-01", "..%2F..%2Fetc"):
        assert (await client.get(f"/partner-terms/{version}")).status_code == 404, version
    monkeypatch.delenv(go_live.ROUTES_ENABLED_ENV)
    assert (await client.get("/partner-terms/2026-12-17")).status_code == 404, "dark like the rest"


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
