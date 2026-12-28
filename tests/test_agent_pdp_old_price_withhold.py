"""Unit tests for BACKEND_PDP_OLD_PRICE_WITHHOLD in services.agent_pdp_view_assembler."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import routes.agent_pdp_v1 as agent_pdp_v1  # noqa: E402
from services import agent_pdp_view_assembler as assembler  # noqa: E402


EXPECTED_OFF_SQL_SUBSTRINGS = (
    "o.offer_id, o.sku_key, o.product_key, o.merchant_id,",
    "o.availability, o.currency, o.list_price,",
    "o.merchant_effective_price, o.estimated_best_price,",
    "o.market, o.offer_type, o.is_first_party,",
    "m.merchant_name",
)
EXPECTED_OFF_KEYS = {
    "offer_id",
    "sku_key",
    "product_key",
    "merchant_id",
    "availability",
    "currency",
    "list_price",
    "merchant_effective_price",
    "estimated_best_price",
    "market",
    "offer_type",
    "is_first_party",
    "merchant_name",
}


class _FakeDb:
    def __init__(self, rows: List[Dict[str, Any]], *, fail_with: Optional[List[Exception]] = None):
        self.rows = rows
        self.fail_with = list(fail_with or [])
        self.queries: List[str] = []
        self.params: List[Dict[str, Any]] = []

    async def fetch_all(self, query: str, values: Dict[str, Any]) -> List[Dict[str, Any]]:
        self.queries.append(query)
        self.params.append(values)
        if self.fail_with:
            err = self.fail_with.pop(0)
            if err is not None:
                raise err
        return list(self.rows)


class _MissingColumnError(Exception):
    def __init__(self, message: str, sqlstate: str = "42703"):
        super().__init__(message)
        self.sqlstate = sqlstate


class _SqliteOfferDb:
    """Minimal SQLite adapter implementing fetch_all for fallback verification."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.queries: List[str] = []

    async def fetch_all(self, query: str, values: Dict[str, Any]) -> List[Dict[str, Any]]:
        self.queries.append(query)
        keys = values.get("keys") or []
        placeholders = ", ".join(f":k{i}" for i in range(len(keys)))
        # Translate Postgres ANY(:keys) into SQLite IN (...) while preserving SELECT columns.
        sqlite_sql = query.replace("o.product_key = ANY(:keys)", f"o.product_key IN ({placeholders})")
        params = {f"k{i}": k for i, k in enumerate(keys)}
        cur = self.conn.execute(sqlite_sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _offer_row(
    offer_id: str,
    *,
    is_first_party: bool = False,
    catalog_track: Optional[str] = "external_referral",
    price_checked_at: Any = None,
    price: str = "24.00",
    offer_type: Optional[str] = "retailer",
    include_catalog_track: bool = True,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "offer_id": offer_id,
        "sku_key": f"sku_{offer_id}",
        "product_key": "pk_1",
        "merchant_id": f"m_{offer_id}",
        "availability": "in_stock",
        "currency": "USD",
        "list_price": Decimal(price),
        "merchant_effective_price": None,
        "estimated_best_price": None,
        "market": "US",
        "offer_type": offer_type,
        "is_first_party": is_first_party,
        "merchant_name": f"Merchant {offer_id}",
        "price_checked_at": price_checked_at,
    }
    if include_catalog_track:
        row["catalog_track"] = catalog_track
    return row


def _base_product() -> Dict[str, Any]:
    return {
        "product_key": "pk_1",
        "merchant_id": "m_1",
        "platform": "shopify",
        "source_product_id": "sp_1",
        "title": "Barrier Cream",
        "description": "Moisturizing barrier cream for daily use.",
        "brand": "Example",
        "product_payload": {},
        "pdp_lifecycle_stage": "published",
        "pivota_signature_id": "sig_" + "a" * 32,
        "canonical_url": "https://example.com/p/1",
        "sync_status": "live",
        "product_group_id": "grp_1",
        "group_is_primary": True,
    }


def _parse_withhold_logs(caplog: pytest.LogCaptureFixture) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for rec in caplog.records:
        try:
            payload = json.loads(rec.getMessage())
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("event") == "backend_pdp_old_price_withhold":
            records.append(payload)
    return records


def _setup_sqlite_offers_table(*, with_price_checked_at: bool, with_catalog_track: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    extra_cols = ""
    if with_catalog_track:
        extra_cols += ", catalog_track TEXT"
    if with_price_checked_at:
        extra_cols += ", price_checked_at TEXT"
    conn.execute(
        f"""
        CREATE TABLE catalog_offers (
          offer_id TEXT, sku_key TEXT, product_key TEXT, merchant_id TEXT,
          availability TEXT, currency TEXT, list_price REAL,
          merchant_effective_price REAL, estimated_best_price REAL,
          market TEXT, offer_type TEXT, is_first_party INTEGER,
          suppressed_at TEXT{extra_cols}
        )
        """
    )
    conn.execute("CREATE TABLE catalog_merchants (merchant_id TEXT, merchant_name TEXT)")
    conn.execute("INSERT INTO catalog_merchants VALUES ('m_1', 'Store 1')")
    return conn


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, "off"),
        ("", "off"),
        ("off", "off"),
        ("OFF", "off"),
        (" shadow ", "shadow"),
        ("SHADOW", "shadow"),
        ("on", "on"),
        ("On", "on"),
        ("true", "off"),
        ("1", "off"),
        ("invalid", "off"),
    ],
)
def test_mode_parsing_is_case_insensitive_and_fails_closed_to_off(monkeypatch, raw, expected) -> None:
    if raw is None:
        monkeypatch.delenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, raising=False)
    else:
        monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, raw)
    assert assembler.backend_pdp_old_price_withhold_mode() == expected


@pytest.mark.asyncio
async def test_off_mode_keeps_sql_and_output_byte_identical(monkeypatch, caplog) -> None:
    monkeypatch.delenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, raising=False)
    base_row = _offer_row("stale")
    base_row.pop("price_checked_at")
    base_row.pop("catalog_track")
    db = _FakeDb([dict(base_row)])

    with caplog.at_level(logging.INFO, logger=assembler.logger.name):
        offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)

    assert len(db.queries) == 1
    sql = db.queries[0]
    for fragment in EXPECTED_OFF_SQL_SUBSTRINGS:
        assert fragment in sql
    assert "price_checked_at" not in sql
    assert "catalog_track" not in sql
    assert offers == [base_row]
    assert set(offers[0].keys()) == EXPECTED_OFF_KEYS
    assert _parse_withhold_logs(caplog) == []


@pytest.mark.asyncio
async def test_unknown_env_value_falls_back_to_off_without_altering_sql(monkeypatch) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "enabled")
    base_row = _offer_row("stale")
    base_row.pop("price_checked_at")
    base_row.pop("catalog_track")
    db = _FakeDb([dict(base_row)])

    offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)

    assert "price_checked_at" not in db.queries[0]
    assert "catalog_track" not in db.queries[0]
    assert offers == [base_row]


@pytest.mark.asyncio
async def test_empty_product_keys_short_circuits_in_all_modes(monkeypatch, caplog) -> None:
    for mode in ("off", "shadow", "on"):
        monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, mode)
        db = _FakeDb([])
        with caplog.at_level(logging.INFO, logger=assembler.logger.name):
            assert await assembler.fetch_offers_for_keys([], db=db) == []
        assert db.queries == []
    assert _parse_withhold_logs(caplog) == []


@pytest.mark.asyncio
async def test_shadow_mode_logs_counts_strips_internal_keys_and_returns_all_offers(monkeypatch, caplog) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "SHADOW")
    now = datetime.now(timezone.utc)
    rows = [
        _offer_row("fresh", price_checked_at=now - timedelta(days=3)),
        _offer_row("stale", price_checked_at=now - timedelta(days=8)),
        _offer_row("undated", price_checked_at=None),
        _offer_row("first_party", is_first_party=True, catalog_track="internal_merchant", price_checked_at=None),
    ]
    db = _FakeDb(rows)

    with caplog.at_level(logging.INFO, logger=assembler.logger.name):
        offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)

    assert "o.price_checked_at" in db.queries[0]
    assert "o.catalog_track" in db.queries[0]
    assert [o["offer_id"] for o in offers] == ["fresh", "stale", "undated", "first_party"]
    for offer in offers:
        assert set(offer.keys()) == EXPECTED_OFF_KEYS
        assert "price_checked_at" not in offer
        assert "catalog_track" not in offer

    logs = _parse_withhold_logs(caplog)
    assert logs == [
        {
            "event": "backend_pdp_old_price_withhold",
            "mode": "shadow",
            "total_offers": 4,
            "kept_offers": 2,
            "withheld_stale": 1,
            "withheld_undated": 1,
        }
    ]


@pytest.mark.asyncio
async def test_on_mode_withholds_stale_and_undated_external_and_keeps_fresh_and_connected_first_party(
    monkeypatch, caplog
) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "on")
    now = datetime.now(timezone.utc)
    rows = [
        _offer_row("fresh", price_checked_at=now - timedelta(days=6, hours=23)),
        _offer_row("boundary_exact_ok", price_checked_at=now - timedelta(days=7) + timedelta(seconds=10)),
        _offer_row("stale", price_checked_at=now - timedelta(days=7, seconds=60)),
        _offer_row("undated_none", price_checked_at=None),
        _offer_row("undated_bad", price_checked_at="not-a-timestamp"),
        _offer_row(
            "connected_1p",
            is_first_party=True,
            catalog_track="internal_merchant",
            offer_type="brand_direct",
            price_checked_at=None,
        ),
        _offer_row(
            "external_self_seed_stale",
            is_first_party=True,
            catalog_track="external_referral",
            offer_type="brand_direct",
            price_checked_at=now - timedelta(days=10),
        ),
    ]
    db = _FakeDb(rows)

    with caplog.at_level(logging.INFO, logger=assembler.logger.name):
        offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)

    assert [o["offer_id"] for o in offers] == ["fresh", "boundary_exact_ok", "connected_1p"]
    for offer in offers:
        assert set(offer.keys()) == EXPECTED_OFF_KEYS

    logs = _parse_withhold_logs(caplog)
    assert logs == [
        {
            "event": "backend_pdp_old_price_withhold",
            "mode": "on",
            "total_offers": 7,
            "kept_offers": 3,
            "withheld_stale": 2,
            "withheld_undated": 2,
        }
    ]


@pytest.mark.asyncio
async def test_on_mode_all_offers_withheld_assembles_empty_price_pdp_safely(monkeypatch) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "on")
    now = datetime.now(timezone.utc)
    db = _FakeDb(
        [
            _offer_row("stale", price_checked_at=now - timedelta(days=14)),
            _offer_row("undated", price_checked_at=None),
        ]
    )

    offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)
    assert offers == []

    row = assembler.assemble_row(
        content_key="ck_" + "a" * 32,
        products=[_base_product()],
        skus=[],
        offers=offers,
        external_seed=None,
    )
    assert row is not None
    assert row["currency"] is None
    assert row["price_min"] is None
    assert row["price_max"] is None
    assert row["offer_count"] == 0
    assert row["seller_count"] == 0
    assert row["offers"] is None

    product = agent_pdp_v1._row_as_product(agent_pdp_v1._row_to_dict(row))
    assert "price" not in product
    assert product["offers"] == []


def test_timestamp_parsing_handles_naive_utc_aware_iso_and_boundary() -> None:
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    exact_7d = now - timedelta(days=7)
    over_7d = now - timedelta(days=7, seconds=1)

    cases = [
        # (price_checked_at, expected_standing)
        (exact_7d, "fresh"),
        (over_7d, "stale"),
        (exact_7d.replace(tzinfo=None), "fresh"),
        (over_7d.replace(tzinfo=None), "stale"),
        ("2026-12-21T12:00:00Z", "fresh"),
        ("2026-12-21T11:59:59z", "stale"),
        ("2026-12-21 12:00:00", "fresh"),
        ("2026-12-21T07:00:00-05:00", "fresh"),  # == 12:00:00Z
        ("2026-12-21T06:59:59-05:00", "stale"),  # == 11:59:59Z
        ("", "undated"),
        ("   ", "undated"),
        ("bad-date", "undated"),
        (None, "undated"),
        (True, "undated"),
        (123456789, "undated"),
    ]
    for ts, expected in cases:
        row = _offer_row("x", price_checked_at=ts)
        assert assembler._classify_offer_price_standing(row, now_utc=now) == expected, f"failed for {ts!r}"

    # Naive `now` is also normalized as UTC.
    assert assembler._classify_offer_price_standing(
        _offer_row("x", price_checked_at=exact_7d), now_utc=now.replace(tzinfo=None)
    ) == "fresh"

    # Minimal row omitting catalog_track falls back to bool(is_first_party).
    assert assembler._classify_offer_price_standing(
        _offer_row("fp_minimal", is_first_party=True, price_checked_at=None, include_catalog_track=False),
        now_utc=now,
    ) == "exempt"


@pytest.mark.asyncio
async def test_missing_price_checked_at_column_falls_back_gracefully_in_sqlite(monkeypatch, caplog) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "on")
    monkeypatch.setenv("CANONICAL_SEED_PROJECTED_OFFER_CURRENCY_GUARD", "off")
    monkeypatch.setenv("SELLER_EXCLUSION", "off")
    conn = _setup_sqlite_offers_table(with_price_checked_at=False, with_catalog_track=False)
    conn.execute(
        """
        INSERT INTO catalog_offers VALUES (
          'o1', 'sku_1', 'pk_1', 'm_1', 'in_stock', 'USD', 20.0, NULL, NULL,
          'US', 'retailer', 0, NULL
        )
        """
    )
    db = _SqliteOfferDb(conn)

    with caplog.at_level(logging.WARNING, logger=assembler.logger.name):
        offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)

    assert len(db.queries) == 3
    assert "o.catalog_track" in db.queries[0]
    assert "o.price_checked_at" in db.queries[1] and "o.catalog_track" not in db.queries[1]
    assert "price_checked_at" not in db.queries[2] and "catalog_track" not in db.queries[2]
    assert [o["offer_id"] for o in offers] == ["o1"]
    assert set(offers[0].keys()) == EXPECTED_OFF_KEYS
    assert any("price_checked_at" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_sqlite_with_price_checked_at_only_retries_without_catalog_track(monkeypatch, caplog) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "on")
    monkeypatch.setenv("CANONICAL_SEED_PROJECTED_OFFER_CURRENCY_GUARD", "off")
    monkeypatch.setenv("SELLER_EXCLUSION", "off")
    now = datetime.now(timezone.utc)
    fresh_iso = (now - timedelta(days=1)).isoformat()
    stale_iso = (now - timedelta(days=9)).isoformat()
    conn = _setup_sqlite_offers_table(with_price_checked_at=True, with_catalog_track=False)
    conn.execute(
        """
        INSERT INTO catalog_offers VALUES (
          'o_fresh', 'sku_1', 'pk_1', 'm_1', 'in_stock', 'USD', 20.0, NULL, NULL,
          'US', 'retailer', 0, NULL, ?
        )
        """,
        (fresh_iso,),
    )
    conn.execute(
        """
        INSERT INTO catalog_offers VALUES (
          'o_stale', 'sku_2', 'pk_1', 'm_1', 'in_stock', 'USD', 18.0, NULL, NULL,
          'US', 'retailer', 0, NULL, ?
        )
        """,
        (stale_iso,),
    )
    conn.execute(
        """
        INSERT INTO catalog_offers VALUES (
          'o_fp', 'sku_3', 'pk_1', 'm_1', 'in_stock', 'USD', 25.0, NULL, NULL,
          'US', 'brand_direct', 1, NULL, NULL
        )
        """
    )
    db = _SqliteOfferDb(conn)

    with caplog.at_level(logging.INFO, logger=assembler.logger.name):
        offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)

    assert len(db.queries) == 2
    assert "o.catalog_track" in db.queries[0]
    assert "o.price_checked_at" in db.queries[1] and "o.catalog_track" not in db.queries[1]
    assert [o["offer_id"] for o in offers] == ["o_fresh", "o_fp"]
    for offer in offers:
        assert set(offer.keys()) == EXPECTED_OFF_KEYS
    assert _parse_withhold_logs(caplog) == [
        {
            "event": "backend_pdp_old_price_withhold",
            "mode": "on",
            "total_offers": 3,
            "kept_offers": 2,
            "withheld_stale": 1,
            "withheld_undated": 0,
        }
    ]


@pytest.mark.asyncio
async def test_postgres_missing_price_checked_at_falls_back_directly_and_other_errors_raise(monkeypatch) -> None:
    monkeypatch.setenv(assembler.BACKEND_PDP_OLD_PRICE_WITHHOLD_ENV, "on")
    base_row = _offer_row("o1")
    base_row.pop("price_checked_at")
    base_row.pop("catalog_track")
    db = _FakeDb(
        [dict(base_row)],
        fail_with=[_MissingColumnError("column o.price_checked_at does not exist")],
    )

    offers = await assembler.fetch_offers_for_keys(["pk_1"], db=db)
    assert len(db.queries) == 2
    assert "o.price_checked_at" in db.queries[0]
    assert "price_checked_at" not in db.queries[1]
    assert offers == [base_row]

    failing_db = _FakeDb([], fail_with=[RuntimeError("connection lost")])
    with pytest.raises(RuntimeError, match="connection lost"):
        await assembler.fetch_offers_for_keys(["pk_1"], db=failing_db)
