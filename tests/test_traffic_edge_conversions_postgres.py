"""B3/B4 on real Postgres: an external order closed by the real conversion writer (no Pivota `orders` row)
is read back through the traffic page's own edge query at its gross; a `referred` edge is not a conversion.

    DATABASE_URL=postgresql://postgres@localhost:5432/traffic_b3b4_test_dialect_check \\
        python -m pytest tests/test_traffic_edge_conversions_postgres.py
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("_test", "dialect_check")
_TABLES = ("commerce_attribution_edges", "surface_click_events")


@pytest.fixture(autouse=True)
async def db(monkeypatch):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    from db.commerce_attribution import commerce_attribution_edges, surface_click_events
    from db.database import database
    from services import commerce_attribution_service as cas
    from services import traffic_analytics_service as tas

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()

    async def _event(*a, **k):
        return {"interaction_id": "int_stub"}

    async def none(**_):
        return []

    monkeypatch.setattr(cas, "record_commerce_event_best_effort", _event)
    monkeypatch.setattr(cas, "record_traffic_taxonomy", lambda **_: None)
    monkeypatch.setattr(tas, "_fetch_request_rows", none)
    monkeypatch.setattr(tas, "_fetch_click_rows", none)
    for table in _TABLES:
        await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    dialect = postgresql.dialect()
    for table in (surface_click_events, commerce_attribution_edges):
        await database.execute(str(CreateTable(table).compile(dialect=dialect)))
        for index in table.indexes:
            await database.execute(str(CreateIndex(index).compile(dialect=dialect)))
    # The page LEFT JOINs `orders` on order_id; an external order has no row there. Only the joined columns
    # are built when this throwaway database has no orders table.
    await database.execute(
        "CREATE TABLE IF NOT EXISTS orders (order_id VARCHAR(50) PRIMARY KEY, total NUMERIC(10,2), "
        "currency VARCHAR(8), created_at TIMESTAMPTZ, is_deleted BOOLEAN)")
    try:
        yield database
    finally:
        for table in _TABLES:
            await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        if not was_connected and database.is_connected:
            await database.disconnect()


async def test_an_external_order_counts_at_its_gross_and_a_referral_does_not_count(db):
    from db.commerce_attribution import commerce_attribution_edges
    from services import traffic_analytics_service as tas
    from services.commerce_attribution_service import close_external_order_conversion

    closed = await close_external_order_conversion(
        merchant_id="m_seller_b4", click_id=None, external_order_id="7001",
        gross_amount_cents=12_000, currency="USD", converting_shop_domain="brand.example")
    assert closed is not None
    stored = dict(await db.fetch_one(
        "SELECT state, gross_attributed_gmv_cents, order_id FROM commerce_attribution_edges "
        "WHERE external_order_id = '7001'"))
    assert (stored["state"], stored["gross_attributed_gmv_cents"]) == ("converted", 12_000)
    assert await db.fetch_one("SELECT 1 FROM orders WHERE order_id = :o", {"o": stored["order_id"]}) is None
    # No writer sets `referred` on main today (the CHECK allows it); the row is written as the T2 tests do.
    now = datetime.now(timezone.utc)
    await db.execute(commerce_attribution_edges.insert().values(
        edge_id="edge_b3_referred", merchant_id="m_seller_b4", order_id="ext_b3_referred", state="referred",
        gross_attributed_gmv_cents=5_000, currency="USD", refund_count=0, refunded_amount=0,
        created_at=now, updated_at=now))

    out = await tas.build_employee_traffic_overview(window="1d")
    assert (out["ordered_conversion"], out["referred_not_converted"]) == (1, 1)
    assert Decimal(out["gmv_total"]) == Decimal("120.00")
    assert Decimal(out["store_reported_gmv_total"]) == Decimal("120.00")
