"""services/employee_orders.py and routes/employee_orders.py without a database: the rules this module restates
are held equal to their owners, no statement reads a buyer column, the cursor, each rail's row shape, and the
route's flag, staff check, filters and rate limit. The SQL itself runs in tests/test_employee_orders_postgres.py.
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services import agent_activity_report as report  # noqa: E402
from services import employee_orders as orders  # noqa: E402


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _statements():
    return {name: value for name, value in vars(orders).items()
            if name.endswith("_SQL") and isinstance(value, str)}


# ── restated rules equal their owners ────────────────────────────────────────────────────────


def _held_case(sql: str) -> str:
    flat = _flat(sql)
    return flat[flat.index("CASE WHEN (state IN"):flat.index(" THEN 1 ELSE 0 END AS held")]


@pytest.mark.parametrize("sql", [orders._REAP_LIST_SQL, orders._REAP_ONE_SQL], ids=["list", "one"])
def test_the_reap_held_rule_is_the_reports_and_so_the_ledgers(sql):
    assert _held_case(sql) == _held_case(report._REAP_ROWS_SQL)


def test_the_handoff_join_is_the_reports_own():
    def join(sql):
        flat = _flat(sql)
        return flat[flat.index("LEFT JOIN surface_click_events c"):flat.index(") e ON TRUE")]

    ours = join(orders._UCP_LIST_SQL).replace("x.order_id, ", "")
    assert ours == join(report._HANDOFF_ROWS_SQL)
    assert "AND h.created_at >= :since" in orders._UCP_LIST_SQL
    assert "h.click_id = :id" in orders._UCP_ONE_SQL and ":since" not in orders._UCP_ONE_SQL


def test_the_handoff_kind_and_surface_are_the_writers_own():
    from services import storefront_handoff_record as handoffs

    for sql in (orders._UCP_LIST_SQL, orders._UCP_ONE_SQL):
        assert f"surface = '{handoffs.HANDOFF_SURFACE}'" in sql
        assert f"context->>'kind' = '{handoffs.HANDOFF_SURFACE}'" in sql


def test_every_statement_names_its_columns_and_none_reads_buyer_data():
    statements = _statements()
    assert len(statements) >= 12
    for name, sql in statements.items():
        lowered = sql.lower()
        assert "select *" not in lowered and ".*" not in lowered, name
        for column in orders.NEVER_READ:
            assert column not in lowered, (name, column)


def test_the_a2a_operator_close_code_is_the_reports():
    assert orders.report.A2A_OPERATOR_CLOSED_CODE == "operator_confirmed_paid"


# ── the cursor and the search ────────────────────────────────────────────────────────────────


def test_a_cursor_round_trips_and_a_made_up_one_is_refused():
    made = orders.encode_cursor("2026-12-10T01:02:03.000004+00:00", "reap", "rp_1")
    moment, source, row_id = orders.decode_cursor(made)
    assert (moment, source, row_id) == (datetime(2026, 12, 10, 1, 2, 3, 4, tzinfo=timezone.utc), "reap", "rp_1")
    assert orders.decode_cursor(None) is None and orders.decode_cursor("") is None
    for bad in ("junk", orders.encode_cursor("2026-12-10T00:00:00+00:00", "nowhere", "x"),
                orders.encode_cursor("not a time", "a2a", "x"), orders.encode_cursor("2026-12-10T00:00:00Z", "a2a", "")):
        with pytest.raises(ValueError):
            orders.decode_cursor(bad)


def test_each_source_reads_the_rows_that_sort_after_the_cursor():
    window = report.Window(date(2026, 12, 1), date(2026, 12, 10))
    first = orders._cursor_values("a2a", None, window)
    assert first == {"ts": window.until, "tie_mode": 2, "tie_id": ""}
    at = datetime(2026, 12, 5, tzinfo=timezone.utc)
    cursor = (at, "reap", "rp_5")
    # Rows sort by (created_at, rank, id) descending; reap ranks below a2a, above ucp and the legacy table.
    assert orders._cursor_values("a2a", cursor, window) == {"ts": at, "tie_mode": 2, "tie_id": ""}
    assert orders._cursor_values("reap", cursor, window) == {"ts": at, "tie_mode": 0, "tie_id": "rp_5"}
    assert orders._cursor_values("ucp", cursor, window) == {"ts": at, "tie_mode": 1, "tie_id": ""}
    assert orders._cursor_values("integrated_psp", cursor, window) == {"ts": at, "tie_mode": 1, "tie_id": ""}


def test_a_typed_wildcard_is_matched_as_itself():
    assert orders.like_pattern("pp_e9") == "%pp!_e9%"
    assert orders.like_pattern("50%!") == "%50!%!!%"


def test_the_filters_pick_their_sources():
    assert orders._sources_for("all", "any") == orders.SOURCES
    assert orders._sources_for("vic", "any") == ("a2a",)
    assert orders._sources_for("all", "held") == ("a2a", "reap")
    assert orders._sources_for("ucp", "held") == ()
    assert orders._sources_for("all", "handed_to_store") == ("ucp",)
    assert orders._sources_for("all", "refunded") == ("ucp", "integrated_psp"), "rail refunds are not shown yet"


# ── one row per rail ─────────────────────────────────────────────────────────────────────────

_NAMES = {"agent_p": "Partner one"}
_AT = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)


def _a2a(**overrides):
    row = {"id": "pp_1", "agent_id": "agent_p", "state": "completed", "merchant_domain": "brand.example",
           "product_name": "Lip tint", "currency": "usd", "final_total_minor": 2198, "quoted_total_minor": 2100,
           "merchant_order_id": "1001", "last_error_code": None, "write_pending": 0, "card_network": "Visa",
           "card_is_current": 1, "created_at": _AT, "terminal_at": _AT, "parent_id": "ap_1",
           "audit_operator_ref": None}
    row.update(overrides)
    return row


def test_an_a2a_row_takes_its_rail_from_the_paying_cards_network():
    row = orders.a2a_row(_a2a(), _NAMES, frozenset())
    assert (row["rail"], row["state"], row["amount_minor"], row["amount_kind"], row["currency"]) == (
        "vic", "paid", 2198, "final_total", "USD")
    assert row["confirmed_by"] == {"kind": "our_rail", "audited": None, "operator": None}
    assert row["agent"] == {"id": "agent_p", "name": "Partner one", "internal": False}
    assert orders.a2a_row(_a2a(card_network="mastercard"), _NAMES, frozenset())["rail"] == "agent_pay"
    assert orders.a2a_row(_a2a(card_network="amex"), _NAMES, frozenset())["rail"] == "a2a_other"
    assert orders.a2a_row(_a2a(card_is_current=0), _NAMES, frozenset())["rail"] == "a2a_not_recorded"


def test_a_paid_close_by_hand_is_a_person_not_audited_and_a_declined_close_names_the_operator():
    hand = orders.a2a_row(_a2a(last_error_code="operator_confirmed_paid"), _NAMES, frozenset())
    assert hand["confirmed_by"] == {"kind": "person", "audited": False, "operator": None}
    declined = orders.a2a_row(_a2a(state="failed", audit_operator_ref="ops_1"), _NAMES, frozenset())
    assert (declined["state"], declined["confirmed_by"]) == (
        "failed", {"kind": "person", "audited": True, "operator": "ops_1"})


def test_an_open_a2a_row_is_held_by_the_scorecards_rule_or_in_progress():
    from services.payment_orchestration import a2a_rail_worker as worker

    hold = sorted(worker.held_checkout_codes())[0]
    held = orders.a2a_row(_a2a(state="paying", last_error_code=f"checkout:{hold}", final_total_minor=None,
                               terminal_at=None), _NAMES, frozenset())
    assert (held["state"], held["confirmed_by"], held["amount_kind"]) == ("held", None, "quoted_total")
    moving = orders.a2a_row(_a2a(state="quoting", final_total_minor=None, terminal_at=None), _NAMES, frozenset())
    assert moving["state"] == "in_progress"


def test_a_test_purchase_is_marked_by_its_own_id_or_its_parents():
    assert orders.a2a_row(_a2a(), _NAMES, frozenset({"ap_1"}))["is_test"] is True
    assert orders.a2a_row(_a2a(), _NAMES, frozenset({"pp_1"}))["is_test"] is True
    assert orders.a2a_row(_a2a(), _NAMES, frozenset({"other"}))["is_test"] is False


def _handoff(**overrides):
    row = {"handoff_id": "esh_1", "agent_id": "agent_p", "created_at": _AT, "issued_at": _AT,
           "dest_domain": "shop.example.com", "merchant_id": "merch_1", "referral_click_id": "clk_1",
           "quoted_total_minor": "2500", "quoted_currency": "USD", "is_test": 0,
           "referral_click_count": 0, "referral_last_click_at": None, "referral_surface": "find_products_multi",
           "edge_id": None, "edge_order_id": None, "edge_converted_at": None, "edge_created_at": None,
           "edge_currency": None, "edge_gross_cents": None, "edge_refund_cents": None, "edge_rail_sourced": 0}
    row.update(overrides)
    return row


def test_a_handoff_is_handed_to_store_until_the_store_reports_a_sale():
    waiting = orders.ucp_row(_handoff(), _NAMES)
    assert (waiting["state"], waiting["amount_minor"], waiting["amount_kind"], waiting["confirmed_by"]) == (
        "handed_to_store", 2500, "quoted_total", None)
    later = datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc)
    sold = orders.ucp_row(_handoff(referral_click_count=1, referral_last_click_at=later, edge_id="edge_1",
                                   edge_order_id="#5001", edge_converted_at=later, edge_currency="JPY",
                                   edge_gross_cents=300000), _NAMES)
    assert (sold["state"], sold["amount_minor"], sold["currency"], sold["store_order_id"]) == (
        "store_reported", 3000, "JPY", "#5001"), "the edge holds the total x 100 whatever the currency"
    assert sold["confirmed_by"]["kind"] == "store_report"
    refunded = orders.ucp_row(_handoff(referral_click_count=1, referral_last_click_at=later, edge_id="edge_1",
                                       edge_converted_at=later, edge_currency="USD", edge_gross_cents=2500,
                                       edge_refund_cents=2500), _NAMES)
    assert (refunded["state"], refunded["refunded_minor"]) == ("refunded", 2500)


def test_a_legacy_order_is_marked_and_its_money_is_in_minor_units():
    base = {"id": "ORD_1", "merchant_id": "merch_1", "store_id": None, "psp_used": "stripe", "psp_id": None,
            "agent_id": None, "status": "processing", "payment_status": "paid", "fulfillment_status": None,
            "total": "12.50", "total_refunded": "0", "currency": "USD", "shopify_order_id": None,
            "created_at": _AT, "paid_at": _AT, "shipped_at": None, "delivered_at": None, "cancelled_at": None}
    paid = orders.psp_row(base, _NAMES, frozenset())
    assert (paid["state"], paid["amount_minor"], paid["legacy"], paid["confirmed_by"]["kind"]) == (
        "paid", 1250, True, "psp")
    assert paid["agent"]["id"] == report.NO_AGENT
    yen = orders.psp_row({**base, "total": "1500", "currency": "JPY"}, _NAMES, frozenset())
    assert yen["amount_minor"] == 1500
    assert orders.psp_row({**base, "total_refunded": "12.50"}, _NAMES, frozenset())["state"] == "refunded"
    assert orders.psp_row({**base, "status": "cancelled", "payment_status": "unpaid"}, _NAMES, frozenset())["state"] == "cancelled"
    assert orders.psp_row({**base, "payment_status": "unpaid"}, _NAMES, frozenset())["state"] == "in_progress"


# ── the route ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_orders as route
    from utils.auth import get_current_user

    app = FastAPI()
    app.include_router(route.router)
    user = {"sub": "staff_1", "email": "staff@example.test", "role": "admin"}
    app.dependency_overrides[get_current_user] = lambda: dict(user)
    calls = []

    async def fake_list(window, **kwargs):
        calls.append(("list", window, kwargs))
        if kwargs.get("rail") not in orders.RAIL_FILTERS:
            raise ValueError("unknown rail")
        orders.decode_cursor(kwargs.get("cursor"))
        return {"rows": [], "filters": kwargs}

    async def fake_detail(source, order_id):
        calls.append(("detail", source, order_id))
        if order_id == "gone":
            return None
        if order_id == "broken":
            raise LookupError(source)
        return {"order": {"id": order_id, "source": source}}

    monkeypatch.setattr(orders, "build_list", fake_list)
    monkeypatch.setattr(orders, "build_detail", fake_detail)
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    route._reset_for_tests()
    transport = httpx.ASGITransport(app=app)
    yield httpx.AsyncClient(transport=transport, base_url="http://test"), user, calls, monkeypatch, route
    route._reset_for_tests()


async def test_the_routes_are_404_before_any_auth_while_the_flag_is_off(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_orders as route

    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        monkeypatch.setenv(route.ENABLED_ENV, "")
        for path in ("/employee/orders", "/employee/orders/a2a/pp_1"):
            assert (await http.get(path)).status_code == 404
            assert (await http.get(path, headers={"Authorization": "Bearer junk"})).status_code == 404
        monkeypatch.setenv(route.ENABLED_ENV, "true")
        assert (await http.get("/employee/orders")).status_code in (401, 403), "on: auth answers"


async def test_the_routes_are_staff_only_and_need_an_identity(client):
    http, user, calls, _, _ = client
    for role in ("merchant", "agent", "outsourced_support", ""):
        user["role"] = role
        assert (await http.get("/employee/orders")).status_code == 403, role
        assert (await http.get("/employee/orders/a2a/pp_1")).status_code == 403, role
    user["role"] = "admin"
    user.pop("sub")
    user.pop("email")
    assert (await http.get("/employee/orders")).status_code == 403
    assert calls == []


async def test_the_list_passes_its_filters_and_refuses_bad_ones(client):
    http, _, calls, _, _ = client
    got = await http.get("/employee/orders", params={"rail": "vic", "status": "paid", "q": "brand", "limit": 10})
    assert got.status_code == 200
    [(_, window, kwargs)] = calls
    assert kwargs == {"rail": "vic", "status": "paid", "q": "brand", "cursor": None, "limit": 10}
    assert window.days == report.DEFAULT_WINDOW_DAYS
    assert (await http.get("/employee/orders", params={"rail": "paypal"})).status_code == 400
    assert (await http.get("/employee/orders", params={"cursor": "junk"})).status_code == 400
    assert (await http.get("/employee/orders", params={"from": "2026-01-01", "to": "2026-12-01"})).status_code == 400
    assert (await http.get("/employee/orders", params={"limit": 101})).status_code == 422
    assert (await http.get("/employee/orders", params={"q": "x" * 101})).status_code == 422


async def test_one_order_answers_404_when_missing_and_503_when_its_source_cannot_be_read(client):
    http, _, _, _, _ = client
    assert (await http.get("/employee/orders/reap/rp_1")).json()["order"] == {"id": "rp_1", "source": "reap"}
    assert (await http.get("/employee/orders/nowhere/rp_1")).status_code == 404
    assert (await http.get("/employee/orders/reap/gone")).status_code == 404
    assert (await http.get("/employee/orders/reap/broken")).status_code == 503


async def test_staff_are_limited_per_minute_across_list_and_detail(client):
    http, _, _, _, route = client
    for i in range(route.RATE_LIMIT_PER_MINUTE):
        path = "/employee/orders" if i % 2 else "/employee/orders/a2a/pp_1"
        assert (await http.get(path)).status_code == 200
    assert (await http.get("/employee/orders")).status_code == 429
