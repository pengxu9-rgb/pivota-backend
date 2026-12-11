"""services/rails_report.py on real Postgres: its A2A statements run against the schema the A2A ledger builds,
with rows written through that ledger (the activity report's Postgres helpers), and its MCP statement reads
`commerce_kv` rows merged the way the gateway's rollup merges them (two instances flushing the same hour sum).
The UCP statements are the activity report's own, proven in tests/test_agent_activity_report_postgres.py.

    DATABASE_URL=postgresql://postgres@localhost:5432/rails_test_dialect_check \\
        python -m pytest tests/test_rails_report_postgres.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests import test_agent_activity_report_postgres as base  # noqa: E402

pytestmark = base.pytestmark
db = base.db  # the activity report's fixture: rail and click tables built, partner agent written

#: The gateway's merge (its rollup's flush): counts add up per bucket key, first/last seen widen. Restated
#: here because the gateway is another repository; the contract test below pins the shape it must write.
_GATEWAY_MERGE_SQL = """
    INSERT INTO commerce_kv (ns, k, v)
    VALUES (:ns, :k, CAST(:v AS jsonb))
    ON CONFLICT (ns, k) DO UPDATE SET v = jsonb_build_object(
      'schema',     1,
      'total',      COALESCE((commerce_kv.v->>'total')::bigint, 0) + COALESCE((CAST(:v AS jsonb)->>'total')::bigint, 0),
      'synthetic',  COALESCE((commerce_kv.v->>'synthetic')::bigint, 0)
                      + COALESCE((CAST(:v AS jsonb)->>'synthetic')::bigint, 0),
      'buckets',    COALESCE(commerce_kv.v->'buckets', '{}'::jsonb) || (
                      SELECT COALESCE(jsonb_object_agg(kk, COALESCE((commerce_kv.v->'buckets'->>kk)::bigint, 0)
                                                       + vv::bigint), '{}'::jsonb)
                      FROM jsonb_each_text(CAST(:v AS jsonb)->'buckets') AS t(kk, vv)),
      'first_seen', LEAST(COALESCE(commerce_kv.v->>'first_seen', CAST(:v AS jsonb)->>'first_seen'),
                          CAST(:v AS jsonb)->>'first_seen'),
      'last_seen',  GREATEST(COALESCE(commerce_kv.v->>'last_seen', CAST(:v AS jsonb)->>'last_seen'),
                             CAST(:v AS jsonb)->>'last_seen'))
"""


@pytest.fixture
async def kv(db):
    """The gateway's `commerce_kv` (its migration 052), made only if no earlier file in the shard made it."""
    made = not await db.fetch_val("SELECT to_regclass('public.commerce_kv') IS NOT NULL")
    if made:
        await db.execute("CREATE TABLE commerce_kv (ns text NOT NULL, k text NOT NULL, v jsonb NOT NULL, "
                         "expires_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (ns, k))")
    await db.execute("DELETE FROM commerce_kv WHERE ns IN ('mcp_tool_call_rollup', 'rails_pg_other_ns')")
    try:
        yield db
    finally:
        await db.execute("DELETE FROM commerce_kv WHERE ns IN ('mcp_tool_call_rollup', 'rails_pg_other_ns')")
        if made:
            await db.execute("DROP TABLE IF EXISTS commerce_kv")


async def _flush(db, k, buckets, *, synthetic=0, first, last=None, ns="mcp_tool_call_rollup"):
    total = sum(n for key, n in buckets.items() if key.startswith("c|"))
    v = {"schema": 1, "total": total, "synthetic": synthetic, "buckets": buckets,
         "first_seen": first, "last_seen": last or first}
    await db.execute(_GATEWAY_MERGE_SQL, {"ns": ns, "k": k, "v": json.dumps(v)})


async def _a2a_held(code_with_prefix, *, network="visa", age=None):
    import db.a2a_rail_ledger as ledger

    pid = (await base._a2a_open())["id"]
    await base._claim(pid)
    assert await ledger.transition_as_holder(pid, "w1", from_states=["opened"], to_state="quoting",
                                             payment_method_id="pm_h")
    assert await ledger.record_payment_card_as_holder(pid, "w1", method_id="pm_h", network=network, last4="4242")
    assert await ledger.transition_as_holder(pid, "w1", from_states=["quoting"], to_state="awaiting_authorization")
    assert await ledger.transition_as_holder(pid, "w1", from_states=["awaiting_authorization"], to_state="paying",
                                             last_error_code=code_with_prefix)
    await ledger.release_claim(pid, "w1")
    if age:
        # The ledger stamps created_at itself; an old hold is made by moving the stamp back.
        from db.database import database

        await database.execute("UPDATE a2a_rail_purchases SET created_at = :at WHERE id = :id",
                               {"at": datetime.now(timezone.utc) - age, "id": pid})
    return pid


async def test_a2a_counts_by_network_with_reasons_and_holds_of_any_age(db, monkeypatch):
    import db.a2a_rail_ledger as ledger
    from services import rails_report as rails
    from services.payment_orchestration import a2a_rail_worker as worker

    await base._a2a_completed(network="visa", final=2198)
    await base._a2a_completed(network="mastercard", final=1500, last_error_code="operator_confirmed_paid")
    tested = await base._a2a_completed(network="visa", final=9999)
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", tested)

    declined = (await base._a2a_open())["id"]
    await base._claim(declined)
    assert await ledger.transition_as_holder(declined, "w1", from_states=["opened"], to_state="failed",
                                             last_error_code="vic_authorization_declined:card")
    await ledger.release_claim(declined, "w1")

    hold = sorted(worker.held_checkout_codes())[0]
    await _a2a_held(f"checkout:{hold}")
    await _a2a_held(f"checkout:{hold}", network="mastercard", age=timedelta(days=3))

    out = await rails.build_rails(datetime.now(timezone.utc))
    assert "a2a" not in out["sources_unavailable"] and "a2a_held" not in out["sources_unavailable"]
    nets = out["a2a"]["networks"]
    vic, agent_pay = nets["vic"], nets["agent_pay"]
    assert (vic["started"], vic["reached_payment"], vic["completed"], vic["held"]) == (2, 2, 1, 1)
    assert vic["money"] == {"USD": 2198} and vic["operator_closed"] == 0
    assert vic["held_codes"] == {hold: 1}
    assert (agent_pay["started"], agent_pay["completed"], agent_pay["operator_closed"]) == (1, 1, 1)
    assert agent_pay["held"] == 1, "a hold three days old is still waiting for a person"
    assert nets["not_recorded"]["ended"] == 1, "declined before any card was recorded"
    assert nets["not_recorded"]["ended_reasons"] == {"vic_authorization_declined": 1}
    assert out["a2a"]["test_rows_excluded"] == {"window": 1, "held": 0}
    assert base.OWNER not in repr(out), "no buyer hash leaves the answer"


async def test_tokens_made_counts_purchases_holding_a_token(db):
    from db.database import database
    from services import rails_report as rails

    pid = await base._a2a_completed(network="visa", final=100)
    await database.execute("UPDATE a2a_rail_purchases SET payment_token_id = 'tok_rails_pg' WHERE id = :id",
                           {"id": pid})
    out = await rails.build_rails(datetime.now(timezone.utc))
    assert out["a2a"]["networks"]["vic"]["tokens_made"] == 1


async def test_mcp_reads_the_hours_of_the_window_and_two_flushes_sum(kv):
    from services import rails_report as rails

    now = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
    inside = "2026-12-11T12"
    await _flush(kv, inside, {"c|search_catalog|public_mcp|ok|-|agent:agent_activity_pg_partner": 20,
                              "l|search_catalog|le_100": 20}, synthetic=3, first="2026-12-11T12:01:00.000Z")
    await _flush(kv, inside, {"c|search_catalog|public_mcp|ok|-|agent:agent_activity_pg_partner": 5,
                              "c|get_offers|mcp|refused|HTTP_429|agent:agent_activity_pg_partner": 2,
                              "l|search_catalog|le_400": 5}, first="2026-12-11T12:00:30.000Z",
                 last="2026-12-11T12:29:00.000Z")
    await _flush(kv, "2026-12-10T12", {"c|t|mcp|ok|-|agent:a": 1}, first="2026-12-10T12:00:00.000Z")   # first hour
    await _flush(kv, "2026-12-10T11", {"c|t|mcp|ok|-|agent:a": 100}, first="2026-12-10T11:00:00.000Z")  # too old
    await _flush(kv, inside, {"c|t|mcp|ok|-|agent:a": 100}, first="2026-12-11T12:00:00.000Z", ns="rails_pg_other_ns")

    out = await rails.build_rails(now)
    mcp = out["mcp"]
    assert "mcp" not in out["sources_unavailable"]
    assert mcp["recorded"] and mcp["hours_read"] == 2
    assert mcp["calls"] == 28 and mcp["synthetic_calls_excluded"] == 3
    assert mcp["first_seen"] == "2026-12-10T12:00:00.000Z" and mcp["last_seen"] == "2026-12-11T12:29:00.000Z"
    assert mcp["failures"] == {"rate_limited": 2} and mcp["errors"] == 0
    assert mcp["top_partners"][0] == {"caller": "agent:agent_activity_pg_partner", "kind": "agent",
                                      "name": "Partner one", "calls": 27}
    assert mcp["slowest_tool_p95"]["tool"] == "search_catalog" and mcp["slowest_tool_p95"]["p95_le_ms"] == 400


async def test_no_rollup_rows_is_not_recorded(kv):
    from services import rails_report as rails

    out = await rails.build_rails(datetime.now(timezone.utc))
    assert out["mcp"] == {"recorded": False} and "mcp" not in out["sources_unavailable"]


async def test_without_the_gateways_table_mcp_is_unavailable_not_zero(db):
    from services import rails_report as rails

    if await db.fetch_val("SELECT to_regclass('public.commerce_kv') IS NOT NULL"):
        pytest.skip("another file in this shard made commerce_kv")
    out = await rails.build_rails(datetime.now(timezone.utc))
    assert "mcp" in out["sources_unavailable"] and out["mcp"] == {"recorded": False}


async def test_every_statement_runs_in_the_window_with_no_source_unavailable(kv):
    from services import rails_report as rails

    out = await rails.build_rails(datetime.now(timezone.utc) - timedelta(minutes=1))
    assert out["sources_unavailable"] == []


async def test_ucp_paid_with_and_advertised_come_through_the_shared_handoff_read(db):
    # The writers of these two values are a separate change (backend feat/ucp-payment-methods): until both land,
    # this stores them the way those writers do (a JSON list in the hand-off context and in the edge metadata).
    from services import rails_report as rails
    from services import storefront_handoff_record as handoffs

    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    sold, browsed = "clk_" + "v" * 24, "clk_" + "w" * 24
    await base._referral_click(sold, base.PARTNER, clicked_at=later)
    await base._referral_click(browsed, base.PARTNER, clicked_at=later)
    for record_id, referral in (("esh_" + "P" * 22, sold), ("esh_" + "Q" * 22, browsed)):
        assert await handoffs.record_handoff(base._handoff(record_id, referral)) == "recorded"
    await db.execute(
        "UPDATE surface_click_events SET context = CAST(context AS jsonb) || CAST(:extra AS jsonb) WHERE click_id = :c",
        {"c": "esh_" + "P" * 22,
         "extra": json.dumps({"payment_handlers": ["dev.shopify.shop_pay", "com.google.pay"], "payment_handlers_source": "cart"})},
    )
    await base._edge("edge_paid", sold, at=later, gross=2500, agent_id=base.PARTNER,
                     metadata={"payment_methods": ["shopify_payments"], "payment_gateways": ["shopify_payments"]})

    out = await rails.build_rails(datetime.now(timezone.utc) + timedelta(minutes=10))
    assert "ucp_handoffs" not in out["sources_unavailable"]
    ucp = out["ucp"]
    assert ucp["handed_off"] == 2 and ucp["store_reported"] == 1
    assert ucp["paid_with"] == {"methods": {"shopify_payments": 1}, "not_reported": 0}
    assert ucp["advertised"] == {
        "handlers": {"dev.shopify.shop_pay": 1, "com.google.pay": 1}, "handoffs_with_handlers": 1, "sources": {"cart": 1},
    }
