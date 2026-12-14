"""services/rails_report.py and routes/employee_rails.py without a database: the A2A split by network with its
window, hold and reason rules; the UCP counts; the MCP rollup reading (reasons, partners, p95, schema); and the
route's flag, staff check, rate limit and cache. The SQL itself runs in tests/test_rails_report_postgres.py.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services import rails_report as rails  # noqa: E402

NOW = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
SINCE, UNTIL = rails.window_bounds(NOW)
IN = NOW - timedelta(hours=2)
BEFORE = NOW - timedelta(hours=30)


def _a2a(**kw):
    row = {"id": "a2a_1", "state": "opened", "last_error_code": None, "refusal_reason": None, "currency": "USD",
           "final_total_minor": None, "write_pending": 0, "card_network": "visa", "card_is_current": 1,
           "has_token": 0, "has_task": 0, "created_at": IN, "terminal_at": None, "parent_id": None}
    row.update(kw)
    return row


# ── the window ───────────────────────────────────────────────────────────────────────────────


def test_the_window_is_the_24_hours_before_now():
    assert UNTIL == NOW and SINCE == NOW - timedelta(hours=24)


def test_the_hour_key_is_the_gateways_utc_hour():
    assert rails.hour_key(NOW) == "2026-12-11T12"
    assert rails.hour_key(datetime(2026, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-5)))) == "2027-01-01T04"


# ── A2A ──────────────────────────────────────────────────────────────────────────────────────


def test_visa_is_vic_and_mastercard_is_agent_pay_and_others_stay_apart():
    rows = [_a2a(id="v", card_network="visa", has_token=1),
            _a2a(id="m", card_network=" MasterCard ", has_token=1),
            _a2a(id="x", card_network="amex"),
            _a2a(id="n", card_network=None),
            _a2a(id="old", card_network="visa", card_is_current=0)]
    out = rails.tally_a2a(rows, [], SINCE, UNTIL, frozenset())
    nets = out["networks"]
    assert nets["vic"]["started"] == 1 and nets["vic"]["tokens_made"] == 1
    assert nets["agent_pay"]["started"] == 1 and nets["agent_pay"]["tokens_made"] == 1
    assert nets["other"]["started"] == 1 and out["other_network_codes"] == {"amex": 1}
    assert nets["not_recorded"]["started"] == 2, "no network, or one left from an earlier card"


def test_both_card_rails_are_answered_even_when_quiet():
    out = rails.tally_a2a([], [], SINCE, UNTIL, frozenset())
    for network in ("vic", "agent_pay"):
        assert out["networks"][network]["started"] == 0
        assert out["networks"][network]["held"] == 0


def test_started_counts_the_window_and_ended_counts_when_it_ended():
    rows = [
        _a2a(id="new", has_task=1),
        _a2a(id="paying", state="paying"),
        _a2a(id="old_done", created_at=BEFORE, state="completed", terminal_at=IN, final_total_minor=2198),
        _a2a(id="old_fail", created_at=BEFORE, state="failed", terminal_at=IN,
             last_error_code="vic_authorization_declined:card"),
        _a2a(id="refused", state="refused", terminal_at=IN, refusal_reason="buyer_approval_missing"),
        _a2a(id="ended_before", created_at=BEFORE, state="failed", terminal_at=BEFORE),
    ]
    vic = rails.tally_a2a(rows, [], SINCE, UNTIL, frozenset())["networks"]["vic"]
    assert vic["started"] == 3, "created in the window: new, paying, refused"
    assert vic["reached_payment"] == 2, "a task sent, or paying/completed; never a refusal"
    assert vic["completed"] == 1 and vic["money"] == {"USD": 2198}
    assert vic["operator_closed"] == 0, "completed by the worker, not closed by hand"
    assert vic["ended"] == 2
    assert vic["ended_reasons"] == {"vic_authorization_declined": 1, "buyer_approval_missing": 1}


def test_a_hand_close_is_counted_as_operator_closed():
    rows = [_a2a(state="completed", terminal_at=IN, last_error_code="operator_confirmed_paid", final_total_minor=5)]
    vic = rails.tally_a2a(rows, [], SINCE, UNTIL, frozenset())["networks"]["vic"]
    assert vic["completed"] == 1 and vic["operator_closed"] == 1


def test_held_is_now_whatever_the_age_by_the_workers_hold_codes():
    from services.payment_orchestration import a2a_rail_worker as worker

    checkout_hold = sorted(worker.held_checkout_codes())[0]
    order_hold = sorted(worker._VIC_HOLD_CODES)[0]
    open_rows = [
        _a2a(id="h1", state="paying", created_at=BEFORE - timedelta(days=9), last_error_code=f"a2a:{checkout_hold}"),
        _a2a(id="h2", state="awaiting_authorization", card_network="mastercard", last_error_code=order_hold),
        _a2a(id="busy", state="paying", last_error_code=None),
        _a2a(id="crash", state="quoting", last_error_code="x:worker_error", write_pending=1),
    ]
    nets = rails.tally_a2a([], open_rows, SINCE, UNTIL, frozenset())["networks"]
    assert nets["vic"]["held"] == 2 and nets["vic"]["held_codes"] == {checkout_hold: 1, "worker_error": 1}
    assert nets["agent_pay"]["held"] == 1 and nets["agent_pay"]["held_codes"] == {order_hold: 1}


def test_an_ended_row_among_open_rows_is_never_held():
    from services.payment_orchestration import a2a_rail_worker as worker

    code = sorted(worker._VIC_HOLD_CODES)[0]
    out = rails.tally_a2a([], [_a2a(state="failed", last_error_code=code)], SINCE, UNTIL, frozenset())
    assert out["networks"]["vic"]["held"] == 0


def test_test_purchases_are_counted_apart_by_id_or_parent():
    from services.payment_orchestration import a2a_rail_worker as worker

    code = sorted(worker._VIC_HOLD_CODES)[0]
    rows = [_a2a(id="t1", has_token=1), _a2a(id="real", parent_id="p_real"), _a2a(id="t2", parent_id="p_test")]
    held = [_a2a(id="t1", state="paying", last_error_code=code)]
    out = rails.tally_a2a(rows, held, SINCE, UNTIL, frozenset({"t1", "p_test"}))
    assert out["networks"]["vic"]["started"] == 1 and out["networks"]["vic"]["tokens_made"] == 0
    assert out["networks"]["vic"]["held"] == 0
    assert out["test_rows_excluded"] == {"window": 2, "held": 1}


def test_a_reason_code_that_is_not_a_plain_code_is_other():
    rows = [_a2a(state="failed", terminal_at=IN, last_error_code="Bad Code!:x")]
    assert rails.tally_a2a(rows, [], SINCE, UNTIL, frozenset())["networks"]["vic"]["ended_reasons"] == {"other": 1}


# ── UCP ──────────────────────────────────────────────────────────────────────────────────────


def _handoff(**kw):
    row = {"handoff_id": "h1", "agent_id": "agent_a", "created_at": IN, "issued_at": IN, "referral_click_id": "ref1",
           "catalog_attributed": 0, "referral_click_count": 0, "referral_last_click_at": None,
           "referral_surface": "ucp_storefront_handoff", "edge_id": None, "edge_converted_at": None,
           "edge_created_at": None, "edge_currency": None, "edge_gross_cents": None, "edge_refund_cents": None,
           "edge_rail_sourced": 0}
    row.update(kw)
    return row


def test_ucp_counts_handoffs_follows_and_store_reported_sales_once():
    later = IN + timedelta(minutes=5)
    rows = [
        _handoff(handoff_id="h1"),
        _handoff(handoff_id="h2", referral_click_count=1, referral_last_click_at=later),
        _handoff(handoff_id="h3", referral_click_count=1, referral_last_click_at=later, edge_id="e1",
                 edge_converted_at=later, edge_currency="USD", edge_gross_cents=2500),
        _handoff(handoff_id="h4", created_at=IN + timedelta(minutes=1), referral_click_count=1,
                 referral_last_click_at=later, edge_id="e1", edge_converted_at=later, edge_currency="USD",
                 edge_gross_cents=2500),
        _handoff(handoff_id="h5", edge_id="e2", edge_converted_at=later, edge_rail_sourced=1),
        _handoff(handoff_id="h6", edge_id="e3", edge_converted_at=later, edge_currency="JPY", edge_gross_cents=150000),
    ]
    out = rails.tally_ucp(rows, [{"click_count": 0}, {"click_count": 2}])
    assert out["handed_off"] == 6
    assert out["buyer_followed_link"] == 3
    assert out["store_reported"] == 2, "e1 once, e3; e2 belongs to its rail"
    assert out["rail_sale_excluded"] == 1
    assert out["money"] == {"USD": 2500, "JPY": 1500}
    assert out["cart_referred"] == 2 and out["cart_followed"] == 1


def test_a_sale_before_the_handoff_is_not_the_stores_report_of_it():
    rows = [_handoff(edge_id="e1", edge_converted_at=IN - timedelta(minutes=1), edge_currency="USD",
                     edge_gross_cents=100)]
    assert rails.tally_ucp(rows, [])["store_reported"] == 0


def test_ucp_counts_what_was_advertised_per_handoff_and_paid_with_per_sale():
    later = IN + timedelta(minutes=5)
    sale = dict(referral_click_count=1, referral_last_click_at=later, edge_converted_at=later, edge_currency="USD",
                edge_gross_cents=100)
    rows = [
        _handoff(handoff_id="h1", payment_handlers_json='["dev.shopify.shop_pay", "com.google.pay"]',
                 payment_handlers_source="cart", edge_id="e1", edge_payment_methods_json='["gift_card", "shopify_payments"]',
                 **sale),
        # the same sale reached by a second hand-off: its method counted once, the hand-off's handlers again
        _handoff(handoff_id="h2", created_at=IN + timedelta(minutes=1), payment_handlers_json='["dev.shopify.shop_pay"]',
                 payment_handlers_source="profile", edge_id="e1", edge_payment_methods_json='["gift_card"]', **sale),
        _handoff(handoff_id="h3", edge_id="e2", edge_payment_methods_json=None, **sale),
        _handoff(handoff_id="h4", payment_handlers_json='["dev.shopify.shop_pay"]', payment_handlers_source=None),
        _handoff(handoff_id="h5", payment_handlers_json='{"dev.shopify.shop_pay": {"config": {"shop_id": "1"}}}',
                 payment_handlers_source="cart"),
        _handoff(handoff_id="h6", payment_handlers_json='["gpay", "Dev.X.Y", "dev.x.y", "dev.x.y"]', payment_handlers_source="cart",
                 edge_id="e3", edge_payment_methods_json='["Visa 4242", "paypal", "not json', **sale),
    ]
    out = rails.tally_ucp(rows, [])
    assert out["store_reported"] == 3
    assert out["paid_with"] == {"methods": {"gift_card": 1, "shopify_payments": 1}, "not_reported": 2}
    assert out["advertised"] == {
        "handlers": {"dev.shopify.shop_pay": 2, "com.google.pay": 1, "dev.x.y": 1},
        "handoffs_with_handlers": 3,
        "sources": {"cart": 2, "profile": 1},
    }


def test_ucp_with_nothing_recorded_yet_counts_zero_and_names_no_method():
    out = rails.tally_ucp([_handoff()], [])
    assert out["paid_with"] == {"methods": {}, "not_reported": 0}
    assert out["advertised"] == {"handlers": {}, "handoffs_with_handlers": 0, "sources": {}}


# ── MCP ──────────────────────────────────────────────────────────────────────────────────────


def _hour(k, buckets, total=None, synthetic=0, schema=1, first="2026-12-11T01:00:00.000Z", last=None):
    calls = sum(n for key, n in buckets.items() if key.startswith("c|") and type(n) is int)
    return {"k": k, "v": {"schema": schema, "total": calls if total is None else total, "synthetic": synthetic,
                          "buckets": buckets, "first_seen": first, "last_seen": last or first}}


@pytest.mark.parametrize("outcome,code,reason", [
    ("ok", "-", None),
    ("refused", "HTTP_429", "rate_limited"),
    ("refused", "HTTP_401", "invalid_key"),
    ("refused", "HTTP_403", "invalid_key"),
    ("refused", "HTTP_413", "refused_other"),
    ("shed", "MCP_CALLER_SHED", "shed"),
    ("tool_error", "UPSTREAM_TIMEOUT", "tool_error"),
    ("rpc_error", "JSONRPC_INVALID_PARAMS", "rpc_error"),
    ("internal_error", "HTTP_500", "internal_error"),
    ("unknown", "-", "unknown"),
])
def test_each_outcome_reads_as_one_reason(outcome, code, reason):
    assert rails.mcp_reason(outcome, code) == reason


def test_no_rollup_rows_is_not_recorded_never_zero():
    assert rails.tally_mcp([], {}) == {"recorded": False}
    assert rails.tally_mcp([_hour("2026-12-11T10", {}, schema=2)], {}) == {"recorded": False}, "unknown schema"


def test_the_rollup_sums_hours_partners_errors_and_failures():
    rows = [
        _hour("2026-12-11T10", {
            "c|search_catalog|public_mcp|ok|-|agent:agent_a": 30,
            "c|search_catalog|public_mcp|refused|HTTP_429|agent:agent_a": 2,
            "c|get_offers|mcp|tool_error|UPSTREAM_TIMEOUT|oauth:client_9": 3,
            "c|get_offers|mcp|refused|HTTP_401|tier:unauthenticated": 4,
        }, synthetic=7, first="2026-12-11T10:02:00.000Z", last="2026-12-11T10:59:00.000Z"),
        _hour("2026-12-11T11", {
            "c|search_catalog|public_mcp|ok|-|agent:agent_a": 10,
            "c|create_checkout_session|mcp|internal_error|HTTP_500|agent:agent_b": 1,
            "c|get_product|mcp|shed|MCP_CALLER_SHED|agent:agent_b": 1,
        }, first="2026-12-11T11:00:00.000Z", last="2026-12-11T11:40:00.000Z"),
    ]
    out = rails.tally_mcp(rows, {"agent_a": "Agent A", "agent_b": None})
    assert out["recorded"] and out["hours_read"] == 2
    assert out["calls"] == 51 and out["synthetic_calls_excluded"] == 7
    assert out["first_seen"] == "2026-12-11T10:02:00.000Z" and out["last_seen"] == "2026-12-11T11:40:00.000Z"
    assert out["partners"] == 3, "agent_a, agent_b, oauth client_9; a tier is no partner"
    assert out["top_partners"][0] == {"caller": "agent:agent_a", "kind": "agent", "name": "Agent A", "calls": 42}
    assert out["unidentified_calls"] == 4
    assert out["over_cap_calls"] == {"agent": 0, "other": 0}
    assert out["errors"] == 5, "tool 3 + internal 1 + shed 1; refusals are not errors"
    assert out["failures"] == {"invalid_key": 4, "tool_error": 3, "rate_limited": 2, "internal_error": 1, "shed": 1}
    assert out["tool_error_codes"] == {"UPSTREAM_TIMEOUT": 3}
    assert out["calls_by_tool"]["search_catalog"] == 42


def test_calls_over_the_gateways_caller_caps_are_not_calls_with_no_key():
    # The review's case: 36 calls from verified callers, most past the gateway's caller cap.
    rows = [_hour("2026-12-11T10", {
        "c|search_catalog|mcp|ok|-|agent:agent_a": 5,
        "c|search_catalog|mcp|ok|-|overflow_agent": 21,
        "c|search_catalog|mcp|ok|-|oauth:client_9": 5,
        "c|search_catalog|mcp|ok|-|overflow": 5,
        "c|search_catalog|mcp|refused|HTTP_401|tier:unauthenticated": 3,
    })]
    out = rails.tally_mcp(rows, {})
    assert out["calls"] == 39
    assert out["unidentified_calls"] == 3, "only the tier caller had no key"
    assert out["over_cap_calls"] == {"agent": 21, "other": 5}
    assert out["partners"] == 2 and all(not p["caller"].startswith("overflow") for p in out["top_partners"])


def test_a_row_stored_as_text_is_read_and_junk_is_skipped():
    row = _hour("2026-12-11T10", {"c|t|mcp|ok|-|agent:a": 2, "c|bad": 5, "c|t|mcp|ok|-|agent:a|x": 9,
                                  "c|t|mcp|ok|-|agent:b": "junk", "c|t|mcp|ok|-|agent:c": True})
    row["v"] = json.dumps(row["v"])
    out = rails.tally_mcp([row], {})
    assert out["calls_by_tool"] == {"t": 2} and out["partners"] == 1


def test_p95_is_the_edge_the_95th_call_falls_under_and_needs_enough_calls():
    slow = {"l|get_offers|le_200": 90, "l|get_offers|le_1600": 10}
    fast = {"l|search_catalog|le_50": 100}
    few = {"l|get_product|inf": 5}
    out = rails.tally_mcp([_hour("2026-12-11T10", {"c|x|mcp|ok|-|agent:a": 1, **slow, **fast, **few})], {})
    assert out["slowest_tool_p95"] == {"tool": "get_offers", "calls": 100, "p95_edge": "le_1600",
                                       "p95_le_ms": 1600, "above_ms": None}


def test_p95_above_the_last_edge_says_so():
    out = rails.tally_mcp([_hour("2026-12-11T10", {"c|x|mcp|ok|-|agent:a": 1, "l|t|inf": 40})], {})
    assert out["slowest_tool_p95"]["p95_edge"] == "inf"
    assert out["slowest_tool_p95"]["above_ms"] == 25600 and out["slowest_tool_p95"]["p95_le_ms"] is None


def test_p95_exactly_at_the_95th_call():
    histogram = {"le_25": 95, "le_50": 5}
    assert rails._p95_edge(histogram) == (100, "le_25")
    histogram = {"le_25": 94, "le_50": 6}
    assert rails._p95_edge(histogram) == (100, "le_50")


# ── build_rails without a database ───────────────────────────────────────────────────────────


async def test_off_postgres_every_source_is_unavailable_and_mcp_is_not_recorded(monkeypatch):
    monkeypatch.setattr("db.database.IS_POSTGRES", False)
    out = await rails.build_rails(NOW)
    assert out["sources_unavailable"] == ["a2a", "a2a_held", "mcp", "ucp_cart_referrals", "ucp_handoffs"]
    assert out["mcp"] == {"recorded": False}
    assert out["ucp"]["not_recorded"] == ["stores_answered_search", "checkouts_created_at_store", "failure_codes"]
    assert out["window"] == {"since": SINCE.isoformat(), "until": UNTIL.isoformat(), "hours": 24}
    assert out["counts_only"] is True


# ── the route ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_rails as route
    from utils.auth import get_current_user

    app = FastAPI()
    app.include_router(route.router)
    user = {"sub": "staff_1", "email": "staff@example.test", "role": "admin"}
    app.dependency_overrides[get_current_user] = lambda: dict(user)
    calls = []

    async def fake_build(now=None):
        calls.append(now)
        return {"window": {"hours": 24}, "n": len(calls)}

    monkeypatch.setattr(rails, "build_rails", fake_build)
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    route._reset_for_tests()
    transport = httpx.ASGITransport(app=app)
    yield httpx.AsyncClient(transport=transport, base_url="http://test"), user, calls, monkeypatch, route
    route._reset_for_tests()


async def test_the_route_is_404_while_its_flag_is_off(client):
    http, _, calls, monkeypatch, route = client
    monkeypatch.setenv(route.ENABLED_ENV, "")
    assert (await http.get("/employee/rails")).status_code == 404
    assert calls == []


async def test_the_route_is_404_before_any_auth_while_its_flag_is_off(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_rails as route

    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        monkeypatch.setenv(route.ENABLED_ENV, "")
        assert (await http.get("/employee/rails")).status_code == 404
        assert (await http.get("/employee/rails", headers={"Authorization": "Bearer junk"})).status_code == 404
        monkeypatch.setenv(route.ENABLED_ENV, "true")
        assert (await http.get("/employee/rails")).status_code in (401, 403), "on: auth answers"


async def test_the_route_is_staff_only(client):
    http, user, calls, _, _ = client
    for role in ("merchant", "agent", "outsourced_support", ""):
        user["role"] = role
        assert (await http.get("/employee/rails")).status_code == 403, role
    assert calls == []


async def test_a_staff_user_with_no_identity_is_refused_not_pooled(client):
    http, user, calls, _, _ = client
    user.pop("sub")
    user.pop("email")
    assert (await http.get("/employee/rails")).status_code == 403
    assert calls == []


async def test_one_answer_is_cached_for_a_minute(client, monkeypatch):
    http, _, calls, _, route = client
    clock = [1000.0]
    monkeypatch.setattr(route.time, "monotonic", lambda: clock[0])
    first = (await http.get("/employee/rails")).json()
    second = (await http.get("/employee/rails")).json()
    assert first["cached"] is False and second["cached"] is True and len(calls) == 1
    clock[0] += route.CACHE_SECONDS
    third = (await http.get("/employee/rails")).json()
    assert third["cached"] is False and len(calls) == 2


async def test_the_route_is_rate_limited_per_user(client, monkeypatch):
    http, user, _, _, route = client
    monkeypatch.setattr(route.time, "monotonic", lambda: 5000.0)
    codes = [(await http.get("/employee/rails")).status_code for _ in range(route.RATE_LIMIT_PER_MINUTE + 1)]
    assert codes[:-1] == [200] * route.RATE_LIMIT_PER_MINUTE and codes[-1] == 429
    user["sub"] = "staff_2"
    assert (await http.get("/employee/rails")).status_code == 200, "another user has their own allowance"
