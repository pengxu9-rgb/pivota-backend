"""services/agent_activity_report.py and routes/employee_agent_activity.py without a database: the rules this
module restates are held equal to their owners, the card-network mapping, the day buckets, and the route's
flag, staff check, window, rate limit and cache. The SQL itself runs in tests/test_agent_activity_report_postgres.py.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services import agent_activity_report as report  # noqa: E402


def _flat(sql: str) -> str:
    return " ".join(sql.split())


# ── restated rules equal their owners ────────────────────────────────────────────────────────


def test_the_reap_held_rule_is_the_ledgers_needs_a_human_predicate():
    import db.reap_agentic_ledger as reap

    ours = _flat(report._REAP_ROWS_SQL)
    ours = ours[ours.index("CASE WHEN ") + len("CASE WHEN "):ours.index(" THEN 1 ELSE 0 END AS held")]
    theirs = _flat(reap._COUNT_CHECKOUT_NEEDS_HUMAN_SQL)
    assert ours == theirs[theirs.index("WHERE ") + len("WHERE "):]


@pytest.mark.parametrize("sql,columns", [
    (report._HANDOFF_ROWS_SQL, ("c.context", "x.metadata", "h.context")),
    (report._CART_REFERRAL_ROWS_SQL, ("r.context",)),
])
def test_the_test_traffic_filters_are_services_test_traffics_own(sql, columns):
    from services.test_traffic import not_test_traffic_sql

    for column in columns:
        assert not_test_traffic_sql(column) in sql, column


def test_the_kinds_and_surface_are_the_writers_own():
    from services import storefront_cart_referral as referrals
    from services import storefront_handoff_record as handoffs

    assert f"surface = '{handoffs.HANDOFF_SURFACE}'" in report._HANDOFF_ROWS_SQL
    assert f"context->>'kind' = '{handoffs.HANDOFF_SURFACE}'" in report._HANDOFF_ROWS_SQL
    assert f"context->>'kind' = '{referrals.REFERRAL_KIND}'" in report._CART_REFERRAL_ROWS_SQL
    assert f"surface = '{handoffs.HANDOFF_SURFACE}'" in report._CART_REFERRAL_ROWS_SQL


def test_the_statement_timeout_literal_is_the_constant():
    assert report._STATEMENT_TIMEOUT_SQL == f"SET LOCAL statement_timeout = {report.STATEMENT_TIMEOUT_MS}"


def test_the_read_rails_are_every_rail_the_parent_check_allows_today():
    """A new rail in the parent's CHECK lands in other_rails until this module reads it: fail here so the
    reader is added on purpose."""
    from pathlib import Path

    migrations = sorted((Path(__file__).resolve().parent.parent / "db/migrations").glob("*.sql"))
    last = None
    for path in migrations:
        found = re.findall(r"ck_agent_purchases_rail CHECK \(rail IN \(([^)]*)\)\)", path.read_text(encoding="utf-8"))
        if found:
            last = found[-1]
    assert last is not None
    assert set(re.findall(r"'([a-z0-9_]+)'", last)) == set(report.READ_RAILS)
    assert "p.rail NOT IN ('a2a', 'reap')" in report._OTHER_RAILS_SQL


# ── the card network ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("network,current,expected", [
    ("visa", 1, ("vic", None)),
    ("Visa ", 1, ("vic", None)),
    (" VISA", 1, ("vic", None)),
    ("mastercard", 1, ("agent_pay", None)),
    ("MasterCard", 1, ("agent_pay", None)),
    ("amex", 1, ("other", "amex")),
    ("Discover", 1, ("other", "discover")),
    ("visa", 0, ("not_recorded", None)),          # a record left from an earlier card
    (None, 1, ("not_recorded", None)),
    ("", 1, ("not_recorded", None)),
    ("<script>", 1, ("not_recorded", None)),
    (42, 1, ("not_recorded", None)),
])
def test_the_card_network_maps_trimmed_and_case_insensitive_and_never_folds_others_in(network, current, expected):
    assert report.card_network_bucket(network, current) == expected


# ── the buckets ──────────────────────────────────────────────────────────────────────────────

WINDOW = report.Window(date(2026, 12, 1), date(2026, 12, 3))
IN_WINDOW = datetime(2026, 12, 2, 10, tzinfo=timezone.utc)
BEFORE = datetime(2026, 11, 20, tzinfo=timezone.utc)


def _row(**over):
    row = {"id": "a2a_1", "parent_id": None, "agent_id": "agent_p", "agent_user_ref_hash": "h1", "state": "completed",
           "currency": "USD", "final_total_minor": 2198, "last_error_code": None, "write_pending": 0,
           "card_network": "visa", "card_is_current": 1, "created_at": IN_WINDOW, "terminal_at": IN_WINDOW}
    row.update(over)
    return row


def _tally(rows, source="card_token_a2a", test_ids=frozenset()):
    tally = report._Tally()
    users = {}
    from collections import defaultdict

    users = defaultdict(set)
    report.tally_rail_rows(tally, source, rows, WINDOW, test_ids, users)
    return tally, users


def test_a_purchase_started_before_the_window_and_completed_in_it_counts_as_completed_not_started():
    tally, _ = _tally([_row(created_at=BEFORE)])
    got = tally.totals["card_token_a2a"]
    assert (got["started"], got["completed"], got["money"]) == (0, 1, {"USD": 2198})


def test_money_is_the_final_total_only_and_a_missing_one_is_counted_apart():
    tally, _ = _tally([_row(final_total_minor=None, quoted_total_minor=2379)])
    got = tally.totals["card_token_a2a"]
    assert (got["completed"], got["completed_total_unknown"], got["money"]) == (1, 1, {})


def test_a_test_purchase_is_left_out_by_its_own_id_or_its_parents():
    tally, users = _tally([_row(id="a2a_t"), _row(id="a2a_u", parent_id="ap_t"), _row(id="a2a_real")],
                          test_ids=frozenset({"a2a_t", "ap_t"}))
    assert tally.totals["card_token_a2a"]["completed"] == 1
    assert tally.test["card_token_a2a"]["completed"] == 2
    assert {agent: len(seen) for agent, seen in tally.test_agents.items()} == {"agent_p": 2}, "two purchases, once each"


def test_every_internal_trusted_key_is_one_row_and_a_missing_agent_is_named():
    tally, _ = _tally([_row(agent_id="agent_internal_trusted_aaa"), _row(agent_id="agent_internal_trusted_bbb"),
                       _row(agent_id=None)])
    assert set(tally.agents) == {"agent_internal_trusted_", report.NO_AGENT}
    assert tally.agents["agent_internal_trusted_"]["card_token_a2a"]["completed"] == 2


def test_an_unknown_currency_is_its_own_bucket():
    tally, _ = _tally([_row(currency=None), _row(currency="usd"), _row(currency="US")])
    assert tally.totals["card_token_a2a"]["money"] == {"UNKNOWN": 2 * 2198, "USD": 2198}


def test_a_rail_this_module_does_not_read_is_shown_started_never_dropped():
    tally = report._Tally()
    report.tally_other_rail_rows(tally, [
        {"id": "ap_1", "rail": "newrail", "rail_purchase_id": "n1", "agent_id": "agent_p", "created_at": IN_WINDOW},
        {"id": "ap_2", "rail": "newrail", "rail_purchase_id": "n2", "agent_id": "agent_p", "created_at": IN_WINDOW},
    ], frozenset({"n2"}))
    assert tally.totals["other_rails"] == {"newrail": {"started": 1, "status": "not_read"}}
    assert tally.test["other_rails"] == {"newrail": {"started": 1, "status": "not_read"}}


@pytest.mark.parametrize("cents,currency,minor", [
    (2500, "USD", 2500), (300000, "JPY", 3000), (12345, "KRW", 123), (999, None, 999), (None, "USD", None),
    (True, "USD", None), ("x", "USD", None)])
def test_edge_amounts_are_the_total_times_100_and_come_out_in_real_minor_units(cents, currency, minor):
    assert report.edge_cents_to_minor(cents, currency) == minor


# ── the window ───────────────────────────────────────────────────────────────────────────────


def test_the_window_defaults_to_30_days_and_refuses_more_than_92_or_backwards():
    today = date(2026, 12, 9)
    window = report.resolve_window(None, None, today=today)
    assert (window.start, window.end, window.days) == (date(2026, 11, 10), today, 30)
    assert report.resolve_window("2026-09-09", "2026-12-09", today=today).days == 92
    with pytest.raises(ValueError):
        report.resolve_window("2026-09-08", "2026-12-09", today=today)
    with pytest.raises(ValueError):
        report.resolve_window("2026-12-09", "2026-12-08", today=today)
    with pytest.raises(ValueError):
        report.resolve_window("12/09/2026", None, today=today)
    assert WINDOW.until - WINDOW.since == timedelta(days=3)


# ── the route ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_agent_activity as route
    from utils.auth import get_current_user

    app = FastAPI()
    app.include_router(route.router)
    user = {"sub": "staff_1", "email": "staff@example.test", "role": "admin"}
    app.dependency_overrides[get_current_user] = lambda: dict(user)
    calls = []

    async def fake_build(window, *, agent_id=None, now=None):
        calls.append((window, agent_id))
        return {"window": {"from": window.start.isoformat(), "to": window.end.isoformat()}, "agent_filter": agent_id}

    monkeypatch.setattr(report, "build_report", fake_build)
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    route._reset_for_tests()
    transport = httpx.ASGITransport(app=app)
    yield httpx.AsyncClient(transport=transport, base_url="http://test"), user, calls, monkeypatch, route
    route._reset_for_tests()


async def test_the_route_is_404_while_its_flag_is_off(client):
    http, _, calls, monkeypatch, route = client
    monkeypatch.setenv(route.ENABLED_ENV, "")
    assert (await http.get("/employee/agent-activity")).status_code == 404
    assert calls == []


async def test_the_route_is_404_before_any_auth_while_its_flag_is_off(monkeypatch):
    """No dependency override and no token: with the flag off the answer is the 404 of a missing route, not the
    401/403 the auth dependency would give (which would say the route exists)."""
    from fastapi import FastAPI

    from routes import employee_agent_activity as route

    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        monkeypatch.setenv(route.ENABLED_ENV, "")
        assert (await http.get("/employee/agent-activity")).status_code == 404
        assert (await http.get("/employee/agent-activity", headers={"Authorization": "Bearer junk"})).status_code == 404
        monkeypatch.setenv(route.ENABLED_ENV, "true")
        assert (await http.get("/employee/agent-activity")).status_code in (401, 403), "on: auth answers"


async def test_a_staff_user_with_no_identity_is_refused_not_pooled(client):
    http, user, calls, _, _ = client
    user.pop("sub")
    user.pop("email")
    assert (await http.get("/employee/agent-activity")).status_code == 403
    user["sub"] = "   "
    assert (await http.get("/employee/agent-activity")).status_code == 403
    assert calls == []


async def test_the_route_is_staff_only(client):
    http, user, calls, _, _ = client
    for role in ("merchant", "agent", "outsourced_support", ""):
        user["role"] = role
        assert (await http.get("/employee/agent-activity")).status_code == 403, role
    assert calls == []


async def test_a_bad_window_is_400(client):
    http, _, calls, _, _ = client
    assert (await http.get("/employee/agent-activity", params={"from": "2026-01-01", "to": "2026-12-01"})).status_code == 400
    assert calls == []


async def test_answers_are_cached_per_window_and_agent_and_staff_are_limited_per_minute(client):
    http, _, calls, _, route = client
    params = {"from": "2026-12-01", "to": "2026-12-03"}
    first = await http.get("/employee/agent-activity", params=params)
    assert first.status_code == 200 and first.json()["cached"] is False
    second = await http.get("/employee/agent-activity", params=params)
    assert second.json()["cached"] is True and len(calls) == 1
    other = await http.get("/employee/agent-activity", params={**params, "agent_id": "agent_p"})
    assert other.json()["cached"] is False and other.json()["agent_filter"] == "agent_p"
    for _ in range(route.RATE_LIMIT_PER_MINUTE - 3):
        assert (await http.get("/employee/agent-activity", params=params)).status_code == 200
    assert (await http.get("/employee/agent-activity", params=params)).status_code == 429
