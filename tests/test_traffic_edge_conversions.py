"""services/traffic_analytics_service: a `referred` edge is not a conversion (B3), and an order with no Pivota
`orders` row is counted at the edge's own gross (B4). Fetchers are replaced; the SQL and the real external
conversion writer run in tests/test_traffic_edge_conversions_postgres.py.
"""

from __future__ import annotations

import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services import traffic_analytics_service as tas  # noqa: E402

EDGES = [
    # a Pivota order: its own total, as before
    {"order_id": "ord_internal", "state": None, "order_total": "10.00", "gross_attributed_gmv_cents": 999,
     "source_channel": "agent", "latest_refund_id": None, "refunded_amount": 0},
    # a store-reported order: no orders row, the edge's gross (total x 100)
    {"order_id": "ext_usd", "state": "converted", "order_total": None, "gross_attributed_gmv_cents": 2500,
     "source_channel": "agent", "latest_refund_id": "re_1", "refunded_amount": "5.00"},
    # a referral nobody has reported an order for: not a conversion, not money
    {"order_id": "ext_referred", "state": "referred", "order_total": None, "gross_attributed_gmv_cents": 7700,
     "source_channel": "agent", "latest_refund_id": None, "refunded_amount": 0},
    # a converted edge with no amount at all
    {"order_id": "ext_none", "state": "converted", "order_total": None, "gross_attributed_gmv_cents": None,
     "source_channel": "chat", "latest_refund_id": None, "refunded_amount": 0},
]


@pytest.fixture(autouse=True)
def _fetchers(monkeypatch):
    async def none(**_):
        return []

    async def edges(**_):
        return [dict(e) for e in EDGES]

    monkeypatch.setattr(tas, "_fetch_request_rows", none)
    monkeypatch.setattr(tas, "_fetch_click_rows", none)
    monkeypatch.setattr(tas, "_fetch_edge_rows", edges)


async def test_the_overview_counts_converted_edges_and_store_reported_money():
    out = await tas.build_employee_traffic_overview(window="30d")
    assert out["ordered_conversion"] == 3
    assert out["referred_not_converted"] == 1
    assert Decimal(out["gmv_total"]) == Decimal("35.00")
    assert Decimal(out["store_reported_gmv_total"]) == Decimal("25.00")
    assert out["refunded_orders"] == 1 and Decimal(out["refunded_amount_total"]) == Decimal("5.00")


async def test_the_breakdown_does_the_same_per_slice():
    out = await tas.build_employee_traffic_breakdown(group_by="source_channel", window="30d")
    slices = {s["key"]: s for s in out["slices"]}
    agent = slices["agent"]
    assert (agent["ordered_conversion"], agent["referred_not_converted"]) == (2, 1)
    assert Decimal(agent["gmv_total"]) == Decimal("35.00")
    assert Decimal(agent["store_reported_gmv_total"]) == Decimal("25.00")
    assert (slices["chat"]["ordered_conversion"], Decimal(slices["chat"]["gmv_total"])) == (1, Decimal("0"))


@pytest.mark.parametrize("row,gmv", [
    ({"order_total": "10.00", "gross_attributed_gmv_cents": 999}, Decimal("10.00")),
    ({"order_total": None, "gross_attributed_gmv_cents": 300000}, Decimal("3000")),
    ({"order_total": None, "gross_attributed_gmv_cents": None}, Decimal("0")),
    ({"order_total": None, "gross_attributed_gmv_cents": True}, Decimal("0")),
    ({"order_total": None, "gross_attributed_gmv_cents": "junk"}, Decimal("0")),
])
def test_an_edges_money_is_its_orders_total_else_its_gross_over_100(row, gmv):
    assert tas._edge_gmv(row) == gmv


def test_the_referred_state_is_the_writers_constant():
    from services.commerce_attribution_service import EDGE_STATE_REFERRED

    assert tas.EDGE_STATE_REFERRED == EDGE_STATE_REFERRED
