"""Real purchase router and throwaway databases. No provider calls."""
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from db.database import IS_POSTGRES, database
from routes import offer_trace as routes
from services import offer_trace as svc
from tests.test_agent_commerce_purchase_create import (
    _db, _env, _no_network, _REAL_ASYNC_CLIENT, AGENT, BASE, CALLER, SHOP, USER_REF, VARIANT,
    app, body, client, stubs, hash_agent_user_ref,
)

pytestmark = pytest.mark.skipif(
    IS_POSTGRES and not any(x in os.getenv("DATABASE_URL", "").rsplit("/", 1)[-1].split("?")[0]
                            for x in ("_test", "test_", "dialect_check")),
    reason="requires an isolated database",
)
SECRET = "s" * 48
INTENT = "/agent/v2/commerce/offer-intents"
UI = "/internal/commerce/offer-trace"
APP = FastAPI()
APP.include_router(routes.router)


@pytest.fixture(autouse=True)
async def measurement(_db, monkeypatch, client):
    monkeypatch.setenv("OFFER_TRACE_ENABLED", "1")
    monkeypatch.setenv("OFFER_TRACE_INTERNAL_SECRET", SECRET)
    monkeypatch.setenv("OFFER_TRACE_AGENT_IDS", AGENT + ",agent_other")
    ddl = Path("db/migrations/320_offer_trace.sql").read_text()
    for statement in ddl.split(";"):
        if statement.strip():
            await database.execute(statement)
    for table in ("offer_payment_adjustments", "offer_payment_facts", "offer_checkout_bindings",
                  "offer_observations", "offer_intents", "offer_graph_grants"):
        await database.execute("DELETE FROM " + table)
    APP.dependency_overrides.update(app.dependency_overrides)
    yield
    APP.dependency_overrides.clear()


def trace(mode="external_link", **kw):
    return dict(request_id=str(uuid4()), action_id=str(uuid4()), entry_mode=mode, **kw)


async def post(url, data, secret=SECRET):
    async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=APP), base_url="http://test") as http:
        return await http.post(url, json=data, headers={"authorization": "Bearer " + secret})


async def count(table):
    return await database.fetch_val("SELECT count(*) FROM " + table)


@pytest.mark.parametrize("mode", ["recommendation", "external_link"])
async def test_authenticated_purchase(mode, client):
    t = trace(mode, market="US")
    for _ in range(2):
        assert (await post(INTENT, t)).status_code == 202
    purchase = await client.post(BASE, body(offer_trace=t))
    assert purchase.status_code == 202
    # Lost response replay cannot move the checkout to another intent.
    again = await client.post(BASE, body(offer_trace=trace()))
    assert again.json()["purchase_id"] == purchase.json()["purchase_id"]
    assert await count("offer_intents") == await count("offer_checkout_bindings") == 1
    row = dict(await database.fetch_one("SELECT * FROM offer_checkout_bindings"))
    assert row["rail_purchase_id"] == purchase.json()["purchase_id"]
    assert (row["merchant_domain"], row["variant_id"], row["unit_minor"]) == (SHOP, VARIANT, 2820)
    assert (row["owner_hash"],row["agent_id"]) == (hash_agent_user_ref(USER_REF), AGENT)
    assert row["request_id"] == t["request_id"] and row["action_id"] == t["action_id"]
    assert json.loads(row["route_decision"])["basis"] == "orchestrator_selected_rail"
    assert "@" not in str(row) and "https://" not in str(row) and USER_REF not in str(row)
    assert await database.fetch_val("SELECT entry_mode FROM offer_intents") == mode
    assert await count("offer_payment_facts") == 0


async def test_refused_demand_is_retained_but_not_a_checkout(client):
    t = trace()
    assert (await post(INTENT, t)).status_code == 202
    assert (await client.post(BASE, body(offer_trace=t, expected_unit_price_minor=789))).status_code != 202
    assert await count("offer_checkout_bindings") == 0
    CALLER.agent_id = "agent_other"
    assert (await post(INTENT, t)).status_code == 202
    CALLER.agent_user_ref = "other"
    assert (await post(INTENT, t)).status_code == 202
    CALLER.agent_user_ref = None
    assert (await post(INTENT, t)).status_code == 401
    assert await count("offer_intents") == 3


async def test_observations_are_isolated_and_idempotent(client, monkeypatch):
    t = trace("recommendation")
    o = {**t, "market":"US", "is_test":True, "event": "selected", "actor_alias": "e"*64, "offer_ref": "a"*64, "rank": 1}
    assert (await post(UI, o, "wrong")).status_code == 404
    for extra in ({"event":"paid"}, {"url":"https://example.org"}, {"actor_alias":"raw"},
                  {"agent_id":"other"}, {"rank":True}, {"quantity":0}):
        bad = await post(UI, {**o, **extra})
        assert bad.status_code == 400 and "example.org" not in bad.text
    assert (await post(UI, {**o, "url": "x"*4096})).status_code == 413
    for _ in range(2):
        assert (await post(UI, o)).status_code == 202
    assert (await post(INTENT, t)).status_code == 202
    assert await count("offer_observations") == 1
    assert await count("offer_intents") == 2
    assert await count("offer_checkout_bindings") == await count("offer_payment_facts") == 0
    monkeypatch.delenv("OFFER_TRACE_ENABLED")
    assert (await post(UI, o)).status_code == (await post(INTENT,t)).status_code == 404
    assert (await client.post(BASE, body(offer_trace=t))).status_code == 202
    assert await count("offer_checkout_bindings") == 0


async def test_bad_trace_cannot_change_purchase_or_claim_attribution(client):
    assert (await client.post(BASE, body(offer_trace={"entry_mode": "external_link"}))).status_code == 202
    assert await database.fetch_val("SELECT entry_mode FROM offer_intents") == "unattributed"


async def test_outage_does_not_abort_outer_transaction(client, monkeypatch):
    async def fault(**kw):
        await database.execute("SELECT * FROM nonexistent_offer_test_table")
    monkeypatch.setattr(svc, "_intent", fault)
    first = await client.post(BASE, body(offer_trace=trace()))
    assert first.status_code == 202
    again = await client.post(BASE, body(offer_trace=trace()))
    assert first.json()["purchase_id"] == again.json()["purchase_id"]
    assert await count("offer_checkout_bindings") == 0


async def metric(channel="agent", hours=168, test=False):
    from services import offer_scorecard, agent_activity_report
    return await offer_scorecard.report(channel=channel,
        agent_id=AGENT if channel == "agent" else "shopping-agent",
        window=agent_activity_report.resolve_window(None,None), hours=hours, test=test)


async def record(pid, fact, action="one", key=None):
    await database.execute("""
        INSERT INTO offer_payment_facts
          (rail,rail_purchase_id,submission_key,fact,provider,executor,amount_minor,currency,receipt_key)
        VALUES ('a2a', :pid, :action, :fact, 'a2a', 'rail_managed', :amount, 'USD', :receipt)
    """, {"pid":pid,"action":action,"fact":fact,"amount":3100 if key else None,"receipt":key})


async def test_rates_include_refusals_and_ignore_non_submissions(client, monkeypatch):
    t = trace()
    assert (await post(INTENT,trace())).status_code == 202
    pid = (await client.post(BASE, body(offer_trace=t))).json()["purchase_id"]
    await record(pid, "failed", "before_dispatch")
    await record(pid, "dispatched")
    await record(pid, "paid", key="ref")
    result = (await metric())["by_entry"]["external_link"]
    assert result["first_submission_success"]["rate"] == 1
    assert result["submission_success"]["denominator"] == 1
    assert result["request_conversion"]["rate"] == 0
    assert result["paid_without_confirmation"]["rate"] == 1
    assert result["reconciliation_required"] == 1
    await record(pid, "receipt_matched", key="ref")
    report = await metric()
    result = report["by_entry"]["external_link"]
    assert result["graph"] == []
    assert result["request_conversion"]["rate"] == 0.5
    assert result["buyer_conversion"]["rate"] == 1
    assert result["accepted_choice_conversion"]["rate"] == 1
    assert result["submission_success"]["denominator"] == 1
    assert result["reconciliation_required"] == 0
    for private in (pid, USER_REF, hash_agent_user_ref(USER_REF), t["request_id"], t["action_id"], SHOP):
        assert private not in str(report)
    await record(pid, "conflict")
    result = (await metric())["by_entry"]["external_link"]
    assert result["request_conversion"]["rate"] == result["submission_success"]["rate"] == 0
    assert result["unresolved_submissions"]["rate"] == result["reconciliation_required"] == 1
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", pid)
    assert (await metric())["by_entry"]["external_link"]["requests"] == 1


async def test_graph_requires_rights_and_refunds_do_not_rewrite_conversions(client):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    pids = []
    for i in range(5):
        t = trace("recommendation")
        res = await client.post(BASE, body(offer_trace=t, idempotency_key="new-"+str(i)))
        pid = res.json()["purchase_id"]
        pids.append(pid)
        await record(pid, "dispatched")
        await record(pid, "paid", key="order-"+str(i))
        await record(pid, "receipt_matched", key="order-"+str(i))
    assert (await metric())["by_entry"]["recommendation"]["graph"] == []
    await database.execute("""
        INSERT INTO offer_graph_grants VALUES (:agent,:store,'grant-example',:start,:end)
    """, {"agent":AGENT,"store":SHOP,"start":now-timedelta(days=1),"end":now+timedelta(days=1)})
    for minor in [300,800]:
        await database.execute("""
            INSERT INTO offer_payment_adjustments (rail,rail_purchase_id,receipt_key,refunded_minor)
            VALUES ('a2a',:pid,'order-0',:amount)
        """, {"pid":pids[0],"amount":minor})
    result = (await metric())["by_entry"]["recommendation"]
    assert result["graph"] == [{"store":SHOP,"product":"pk_1","variant":VARIANT,"market":"US",
        "currency":"USD","orders":5,"units":5,"gross_minor":15500,"refunded_minor":800,"net_minor":14700}]
    assert result["submission_success"]["rate"] == 1
    await record(pids[0], "adjustment_conflict")
    updated = (await metric())["by_entry"]["recommendation"]
    assert updated["graph"] == [] and updated["request_conversion"]["numerator"] == 5
    await database.execute("DELETE FROM offer_graph_grants")
    assert (await metric())["by_entry"]["recommendation"]["graph"] == []


async def test_shopping_observations_never_count_as_paid():
    t = trace("recommendation")
    for event in ("requested","rendered","selected","outbound"):
        assert (await post(UI, {**t, "market":"US", "is_test":True, "event":event, "product_ref":"c"*64})).status_code == 202
    assert (await post(UI,trace("recommendation",event="requested",market="US"))).status_code == 400
    assert (await metric("shopping"))["by_entry"] == {}
    result = (await metric("shopping",test=True))["by_entry"]["recommendation"]
    assert result["requests"] == 1 and result["events"]["selected"] == 1
    assert result["authority"] == "observation_only" and "submission_success" not in result


async def test_opt_in_and_explicit_staff_canary(monkeypatch,client):
    from routes import employee_agent_activity
    from utils.auth import get_current_user
    monkeypatch.delenv("OFFER_TRACE_AGENT_IDS")
    assert (await post(INTENT,trace())).status_code == 404
    assert (await client.post(BASE,body(offer_trace=trace()))).status_code == 202
    assert await count("offer_checkout_bindings") == 0
    monkeypatch.setenv("OFFER_TRACE_AGENT_IDS",AGENT)
    monkeypatch.setenv("OFFER_TRACE_TEST_AGENT_IDS",AGENT)
    monkeypatch.setenv("EMPLOYEE_AGENT_ACTIVITY_ENABLED","1")
    assert (await post(INTENT,trace())).status_code == 202
    staff = FastAPI()
    staff.include_router(employee_agent_activity.router)
    actor = {"sub":"sample","role":"merchant"}
    staff.dependency_overrides[get_current_user] = lambda: dict(actor)
    url = "/employee/offer-scorecard?agent_id=" + AGENT
    employee_agent_activity._reset_for_tests()
    async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=staff),base_url="http://test") as http:
        assert (await http.get(url)).status_code == 403
        actor["role"] = "admin"
        assert (await http.get(url)).json()["by_entry"] == {}
        result = (await http.get(url+"&test=true")).json()
        assert result["is_test"] is True
        summary = result["by_entry"]["external_link"]
        assert summary["requests"] == 1 and summary["submission_success"]["rate"] is None
        assert "graph" not in summary
        assert (await http.get(url+"&hours=2")).status_code == 400
    employee_agent_activity._reset_for_tests()


async def test_cohort_window_and_pending_retry(client):
    from datetime import datetime,timedelta,timezone
    pid = (await client.post(BASE, body(offer_trace=trace()))).json()["purchase_id"]
    await database.execute("UPDATE offer_intents SET created_at=:old",
                           {"old":datetime.now(timezone.utc)-timedelta(hours=30)})
    await record(pid,"dispatched")
    await record(pid,"paid",key="late")
    await record(pid,"receipt_matched",key="late")
    assert (await metric(hours=24))["by_entry"]["external_link"]["request_conversion"]["rate"] == 0
    assert (await metric())["by_entry"]["external_link"]["request_conversion"]["rate"] == 1
    await record(pid,"dispatched",action="pending")
    result = (await metric())["by_entry"]["external_link"]
    assert result["submission_success"]["rate"] == 0.5
    assert result["request_conversion"]["rate"] == 0 and result["reconciliation_required"] == 1


async def test_orphan_completion_needs_review_without_manufacturing_a_submission(client):
    pid = (await client.post(BASE, body(offer_trace=trace()))).json()["purchase_id"]
    await record(pid, "rail_completed")
    result = (await metric())["by_entry"]["external_link"]
    assert result["evidence_without_dispatch"] == result["reconciliation_required"] == 1
    assert result["submission_success"]["denominator"] == 0
    assert result["request_conversion"]["numerator"] == 0
    await record(pid, "dispatched")
    next_result = (await metric())["by_entry"]["external_link"]
    assert next_result["evidence_without_dispatch"] == 0
    assert next_result["unresolved_submissions"]["numerator"] == 1
    assert next_result["reconciliation_required"] == 1
