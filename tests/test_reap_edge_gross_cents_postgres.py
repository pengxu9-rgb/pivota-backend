"""The Reap edge writer stores the store total x 100 in EVERY currency, on real Postgres.

`commerce_attribution_edges.gross_attributed_gmv_cents` is the total x 100 by house convention:
every other edge writer multiplies by 100 and every reader divides by 100 or sums it as cents.
The Reap rail's own columns hold TRUE minor units, which for a zero-decimal currency are the
major units (JPY 3000 is 3000). The writer used to hand those over unchanged, so a JPY 3000 sale
landed as 3000 and every reader showed JPY 30.

These tests drive the REAL writer (`reap_agentic_purchase._close_attribution` through the real
`close_external_order_conversion`), then read the edge back through the real readers: outcome
aggregation (`gross / 100 AS gmv_units`) and the daily GMV rollup that invoicing bills from.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        .venv/bin/python -m pytest tests/test_reap_edge_gross_cents_postgres.py
"""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
# Rebuilt here in a reduced shape and DROPPED at teardown (as the partner-adjustment gate file
# does), so no later file inherits this shape.
_TABLES = ("gmv_attribution_daily", "commerce_attribution_edges", "surface_click_events", "invoices",
           "billing_runs")
_ROLLUP_DDL = Path(__file__).resolve().parent.parent / "db/migrations/110_gmv_attribution_daily.sql"

MERCHANT = "zd-gross.example"
BILLED_AT = datetime.now(timezone.utc) - timedelta(days=3)


def _assert_throwaway_database():
    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname or m in DATABASE_URL for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")


async def _build_schema(database):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from db.commerce_attribution import commerce_attribution_edges, surface_click_events
    from db.orders import orders
    from db.sql_migrations import split_statements
    from services.outcome_aggregation_service import ensure_aggregated_outcomes_table

    for table in _TABLES:
        await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    for table in (surface_click_events, commerce_attribution_edges):
        await database.execute(str(CreateTable(table).compile(dialect=postgresql.dialect())))
    # Migration 109's columns, and the unique guard the closure's ON CONFLICT targets.
    await database.execute(
        "ALTER TABLE commerce_attribution_edges "
        "ADD COLUMN channel_partner_id BIGINT, ADD COLUMN take_rate_applied_bp SMALLINT, "
        "ADD COLUMN refund_amount_cents BIGINT NOT NULL DEFAULT 0, ADD COLUMN refunded_at TIMESTAMPTZ"
    )
    await database.execute(
        "CREATE UNIQUE INDEX uq_edges_merchant_external_order "
        "ON commerce_attribution_edges (merchant_id, external_order_id)"
    )
    ddl = _ROLLUP_DDL.read_text(encoding="utf-8").replace(
        "REFERENCES channel_partners(id) ON DELETE SET NULL", ""
    )
    for stmt in split_statements(ddl):
        await database.execute(stmt)
    # Only the columns the rollup's invoiced-day guard reads.
    await database.execute(
        "CREATE TABLE invoices (id BIGSERIAL PRIMARY KEY, merchant_id VARCHAR(50) NOT NULL, billing_run_id BIGINT, "
        "billing_period_start DATE NOT NULL, billing_period_end DATE NOT NULL, status TEXT)"
    )
    await database.execute(
        "CREATE TABLE billing_runs (id BIGSERIAL PRIMARY KEY, period_start TIMESTAMPTZ NOT NULL, "
        "period_end TIMESTAMPTZ NOT NULL, status TEXT NOT NULL DEFAULT 'running')"
    )
    # The merchant outcome query UNIONs `orders`. It is shared with every other gate file, so it
    # is built from the model only when absent and never dropped.
    try:
        await database.execute(str(CreateTable(orders).compile(dialect=postgresql.dialect())))
    except Exception:  # noqa: BLE001 - another gate file already built it from the same model
        pass
    await ensure_aggregated_outcomes_table()
    await database.execute("DELETE FROM aggregated_outcomes WHERE subject_key = :m", {"m": MERCHANT})


@pytest.fixture(autouse=True)
async def db(monkeypatch):
    from db.database import database
    from services import commerce_attribution_service as cas
    from services import gmv_aggregation_service as gmv
    from services import outcome_aggregation_service as outcomes

    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()

    async def _no_event(*a, **k):
        return {"interaction_id": "int_stub"}

    async def _flat_rate(merchant_id):
        return 1000  # 10%; the promo lookup reads tables this test does not build

    monkeypatch.setattr(cas, "record_commerce_event_best_effort", _no_event)
    monkeypatch.setattr(gmv, "_take_rate_bp_for_merchant", _flat_rate)
    # "Table made" is remembered per process, not per database: an earlier file that refreshed a view
    # in its own private database leaves it set, and the table is then missing in this one.
    monkeypatch.setattr(outcomes, "_DDL_READY", False)
    try:
        # Inside the try: a setup that fails must still disconnect, or every later file that uses the
        # shared `database` meets a pool of a closed event loop.
        await _build_schema(database)
        yield database
    finally:
        try:
            await database.execute("DELETE FROM aggregated_outcomes WHERE subject_key = :m", {"m": MERCHANT})
        except Exception:  # noqa: BLE001 -- best-effort cleanup must not mask the test result
            pass
        for table in _TABLES:
            try:
                await database.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            except Exception:  # noqa: BLE001
                continue
        if not was_connected and database.is_connected:
            await database.disconnect()


def _purchase(n: int, minor: int, currency: str) -> dict:
    """A completed variant-lane purchase row, as the Reap rail stores it (TRUE minor units)."""
    return {
        "id": f"rp_zd_{n}", "merchant_domain": MERCHANT, "reap_order_id": f"ord_zd_{n}",
        "reap_checkout_id": f"chk_zd_{n}", "agent_id": "agent_zd", "click_id": f"clk_zd_{n}",
        "final_total_minor": minor, "currency": currency,
    }


async def _click(db, purchase: dict) -> None:
    """The Pivota click the order carries, so the edge is click-matched and outcomes count it."""
    from db.commerce_attribution import surface_click_events

    now = datetime.now(timezone.utc)
    await db.execute(surface_click_events.insert().values(
        click_id=purchase["click_id"], merchant_id=MERCHANT, surface="agent",
        canonical_product_id=f"prodcanon_{purchase['id']}", click_count=1, impression_count=0,
        created_at=now, updated_at=now,
    ))


async def _close(db, purchase: dict, *, strict: bool = False) -> bool:
    import services.reap_agentic_purchase as svc

    return await svc._close_attribution(purchase, strict=strict)


async def _edge(db, purchase: dict) -> dict:
    row = await db.fetch_one(
        "SELECT gross_attributed_gmv_cents, currency, metadata->>'click_matched' AS matched "
        "FROM commerce_attribution_edges WHERE external_order_id = :o",
        {"o": purchase["reap_order_id"]},
    )
    assert row is not None, "the real writer wrote no edge"
    return dict(row)


async def _merchant_gmv_units(db):
    """The outcome reader's own expression, run as written (`gross / 100 AS gmv_units`)."""
    from services.outcome_aggregation_service import (
        REFUNDED_STATUSES, TRANSACTED_STATUSES, _merchant_sql,
    )

    rows = await db.fetch_all(_merchant_sql("all_time"), {
        "transacted": list(TRANSACTED_STATUSES), "refunded": list(REFUNDED_STATUSES)})
    mine = [dict(r) for r in rows if dict(r)["subject_key"] == MERCHANT]
    assert len(mine) == 1, mine
    return mine[0]


async def test_a_jpy_3000_reap_sale_reads_back_as_jpy_3000(db):
    from services.outcome_aggregation_service import get_merchant_outcomes, refresh_all_outcomes

    p = _purchase(1, 3000, "JPY")
    await _click(db, p)
    assert await _close(db, p)

    edge = await _edge(db, p)
    # The total x 100, as every other edge writer stores it.
    assert edge["gross_attributed_gmv_cents"] == 300000
    assert edge["currency"] == "JPY" and edge["matched"] == "true"

    merchant = await _merchant_gmv_units(db)
    assert merchant["gmv_units"] == 3000 and merchant["currency"] == "JPY"

    counts = await refresh_all_outcomes()
    assert -1 not in counts.values(), counts
    outcome = await get_merchant_outcomes(MERCHANT)
    assert outcome["currency"] == "JPY"
    assert outcome["gmv_cents"] == 300000  # JPY 3000 in the reader's x100 space
    assert outcome["transacted_count"] == 1


async def test_a_usd_reap_sale_is_unchanged(db):
    """CONTROL: a two-decimal currency's minor units already are the total x 100."""
    p = _purchase(2, 4550, "USD")
    await _click(db, p)
    assert await _close(db, p)
    assert (await _edge(db, p))["gross_attributed_gmv_cents"] == 4550
    merchant = await _merchant_gmv_units(db)
    assert merchant["gmv_units"] == pytest.approx(45.50) and merchant["currency"] == "USD"


async def test_the_daily_rollup_invoicing_reads_bills_jpy_3000(db):
    from services.gmv_aggregation_service import aggregate_daily

    p = _purchase(3, 3000, "JPY")
    await _click(db, p)
    assert await _close(db, p)
    await db.execute("UPDATE commerce_attribution_edges SET created_at = :d", {"d": BILLED_AT})
    await aggregate_daily(BILLED_AT.date())
    row = await db.fetch_one(
        "SELECT gross_attributed_gmv_cents g, net_attributed_gmv_cents n, take_amount_cents t "
        "FROM gmv_attribution_daily WHERE date = :d AND merchant_id = :m",
        {"d": BILLED_AT.date(), "m": MERCHANT},
    )
    assert dict(row) == {"g": 300000, "n": 300000, "t": 30000}


async def test_a_strict_replay_of_a_jpy_close_verifies_against_the_same_unit(db):
    """The idempotency check compares the stored edge with what the close would write. Both must
    be the total x 100, or every audited re-close of a JPY purchase would report a conflict."""
    p = _purchase(4, 3000, "JPY")
    await _click(db, p)
    assert await _close(db, p)
    assert await _close(db, p, strict=True)
    assert (await _edge(db, p))["gross_attributed_gmv_cents"] == 300000
    count = await db.fetch_one("SELECT count(*) c FROM commerce_attribution_edges")
    assert count["c"] == 1


async def test_a_strict_replay_over_a_legacy_true_minor_edge_fails_closed(db):
    """An edge written before the fix holds 3000 for JPY 3000. A strict re-close never repairs or
    overwrites it: it refuses, so the row waits for an explicit backfill."""
    p = _purchase(5, 3000, "JPY")
    await _click(db, p)
    assert await _close(db, p)
    await db.execute(
        "UPDATE commerce_attribution_edges SET gross_attributed_gmv_cents = 3000 "
        "WHERE external_order_id = :o", {"o": p["reap_order_id"]})
    with pytest.raises(RuntimeError, match="manual_attribution_persisted_edge_conflict"):
        await _close(db, p, strict=True)
    assert (await _edge(db, p))["gross_attributed_gmv_cents"] == 3000


@pytest.mark.parametrize("minor,currency,cents", [
    (3000, "JPY", 300000), (51000, "KRW", 5100000), (1999, "ISK", 199900),
    (4550, "USD", 4550), (1, "SGD", 1), (0, "JPY", 0),
])
def test_the_unit_conversion_uses_the_rails_own_exponent(minor, currency, cents):
    """ISK is zero-decimal on this rail (and in `services.reap_webhooks`), so it is scaled the
    same way the rail scaled it, never by a second currency list."""
    import services.reap_agentic_purchase as svc

    assert svc._edge_gross_cents(minor, currency) == cents


@pytest.mark.parametrize("bad", [None, True, "3000", 30.0])
def test_a_non_int_amount_converts_to_none(bad):
    import services.reap_agentic_purchase as svc

    assert svc._edge_gross_cents(bad, "JPY") is None
