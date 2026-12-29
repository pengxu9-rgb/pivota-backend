"""Unit and route tests for transaction-verified offers (OFFERS_RESOLVE_TRANSACTION_OUTCOMES)."""

from __future__ import annotations

import ast
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from db import agenpaz_store_verdicts as store_verdicts  # noqa: E402
from db import database as db_core  # noqa: E402
from main import app  # noqa: E402
from services import offers_partner_input as opi  # noqa: E402
from services import transaction_verified_offers as tvo  # noqa: E402
from services.seller_admission import exclusion_check  # noqa: E402

INVOKE = "/agent/shop/v1/invoke"
_NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)


def _sqlite_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _make_sqlite_conn(*, with_outcomes: bool = True, with_verdicts: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if with_outcomes:
        conn.execute(
            """
            CREATE TABLE agenpaz_order_outcomes (
                purchase_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                outcome TEXT NOT NULL,
                outcome_code TEXT,
                ordered_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                store_host TEXT,
                shop_domain TEXT,
                seller_id TEXT NOT NULL,
                platform TEXT,
                product_key TEXT,
                product_id TEXT,
                product_path TEXT,
                variant_id TEXT,
                item_ref TEXT,
                product_title TEXT,
                variant_title TEXT,
                brand TEXT,
                market_country TEXT,
                currency TEXT,
                unit_minor INTEGER,
                quantity INTEGER,
                paid_total_minor INTEGER,
                read_at INTEGER,
                skip_reason TEXT,
                written_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    if with_verdicts:
        conn.execute(
            """
            CREATE TABLE agenpaz_store_verdicts (
                store_host TEXT NOT NULL,
                market_country TEXT NOT NULL,
                verdict TEXT NOT NULL,
                source TEXT NOT NULL,
                reason TEXT NOT NULL,
                product_ref TEXT NOT NULL DEFAULT '',
                checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (store_host, market_country, product_ref)
            )
            """
        )
    return conn


def _insert_outcome(
    conn: sqlite3.Connection,
    *,
    purchase_id: str,
    agent_id: str = "agent_secret_99",
    outcome: str = "completed",
    days_ago: float = 2.0,
    store_host: str = "merchant.example",
    seller_id: str = "merch_alpha",
    platform: str = "shopify",
    product_id: str = "7001",
    product_path: str = "lip-ink",
    variant_id: str = "40000000001",
    product_title: str = "Lip Ink",
    variant_title: str = "Ruby",
    brand: str = "Alpha Beauty",
    market_country: str = "US",
    currency: str = "USD",
    unit_minor: int = 4650,
    quantity: int = 1,
    paid_total_minor: int = 5150,
    skip_reason: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> None:
    ref_now = now_utc or datetime.now(timezone.utc)
    ended_at = _sqlite_iso(ref_now - timedelta(days=days_ago))
    ordered_at = _sqlite_iso(ref_now - timedelta(days=days_ago, hours=1))
    item = store_verdicts.item_ref(store_host, product_path, variant_id)
    item_ref = store_verdicts.product_ref(item) if item else None
    conn.execute(
        """
        INSERT INTO agenpaz_order_outcomes (
            purchase_id, agent_id, outcome, outcome_code, ordered_at, ended_at,
            store_host, shop_domain, seller_id, platform, product_key, product_id,
            product_path, variant_id, item_ref, product_title, variant_title, brand,
            market_country, currency, unit_minor, quantity, paid_total_minor, read_at,
            skip_reason
        ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1700000000, ?)
        """,
        (
            purchase_id,
            agent_id,
            outcome,
            ordered_at,
            ended_at,
            None if skip_reason else store_verdicts.fold(store_host),
            None if skip_reason else store_verdicts.fold(store_host),
            seller_id,
            None if skip_reason else platform,
            None if skip_reason else f"{platform}_live:v1:{store_host}:{product_id}",
            None if skip_reason else product_id,
            None if skip_reason else product_path,
            None if skip_reason else variant_id,
            None if skip_reason else item_ref,
            None if skip_reason else product_title,
            None if skip_reason else variant_title,
            None if skip_reason else brand,
            None if skip_reason else market_country,
            None if skip_reason else currency,
            None if skip_reason else unit_minor,
            None if skip_reason else quantity,
            None if skip_reason else paid_total_minor,
            skip_reason,
        ),
    )


def _insert_verdict(
    conn: sqlite3.Connection,
    *,
    store_host: str = "merchant.example",
    market_country: str = "US",
    verdict: str = "positive",
    source: str = "checkout",
    reason: str = "checkout_completed",
    product_ref: str = "",
    hours_ago: float = 1.0,
) -> None:
    checked_at = _sqlite_iso(datetime.now(timezone.utc) - timedelta(hours=hours_ago))
    conn.execute(
        """
        INSERT INTO agenpaz_store_verdicts (
            store_host, market_country, verdict, source, reason, product_ref, checked_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (store_verdicts.fold(store_host), market_country, verdict, source, reason, product_ref, checked_at),
    )


def _bind_named_sql(query: str, values: Optional[Dict[str, Any]]) -> tuple[str, List[Any]]:
    import re

    params: List[Any] = []
    val_map = dict(values or {})

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        params.append(val_map.get(name))
        return "?"

    bound = re.sub(r"(?<!:):([a-zA-Z_][a-zA-Z0-9_]*)", repl, str(query))
    return bound, params


class SQLiteAdapter:
    """Runs module SQLite statements against an in-memory sqlite3 DB."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.queries: List[str] = []

    async def fetch_all(self, query: str, values: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        self.queries.append(str(query))
        sql, params = _bind_named_sql(query, values)
        cur = self.conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    async def fetch_one(self, query: str, values: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        rows = await self.fetch_all(query, values)
        return rows[0] if rows else None

    async def execute(self, query: str, values: Optional[Dict[str, Any]] = None) -> Any:
        self.queries.append(str(query))
        sql, params = _bind_named_sql(query, values)
        return self.conn.execute(sql, params)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _sqlite_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_core, "IS_POSTGRES", False)
    monkeypatch.setattr(opi, "_supports_statement_timeout", lambda _db: False)
    exclusion_check.reset_state()
    monkeypatch.delenv("SELLER_EXCLUSION", raising=False)
    monkeypatch.delenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", raising=False)
    monkeypatch.delenv("PIVOTA_ENV", raising=False)
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")


def _invoke(client: TestClient, payload: Dict[str, Any]) -> Dict[str, Any]:
    res = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": payload, "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200, res.text
    return res.json()


# ── switch & sandbox gating ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, False),
        ("", False),
        ("off", False),
        ("shadow", False),
        ("1", False),
        ("true", False),
        ("on", True),
        (" ON ", True),
    ],
)
def test_switch_read_per_call_default_off(
    monkeypatch: pytest.MonkeyPatch, raw: Optional[str], expected: bool
) -> None:
    if raw is None:
        monkeypatch.delenv(tvo.TRANSACTION_OUTCOMES_ENV, raising=False)
    else:
        monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, raw)
    assert tvo.transaction_outcomes_enabled() is expected


def test_always_off_in_partner_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    assert tvo.transaction_outcomes_enabled() is False


# ── SQL prepare collector AST invariant ──────────────────────────────────────────────────────


def test_every_db_call_passes_a_module_level_sql_constant() -> None:
    source = (REPO / "services/transaction_verified_offers.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    module_constants = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    db_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"fetch_all", "fetch_one", "execute"}:
                db_calls.append(node)
                assert node.args, "database call must pass SQL as first positional argument"
                arg0 = node.args[0]
                assert isinstance(arg0, ast.Name) and arg0.id in module_constants, (
                    f"database.{node.func.attr} must pass a module-level SQL constant directly; "
                    f"got {ast.unparse(arg0)}"
                )
    assert len(db_calls) >= 6


# ── URL parsing & path normalization ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.Merchant.Example/products/lip-ink/?utm_source=ig#reviews",
         tvo.ProductUrlTarget("merchant.example", "/products/lip-ink", None)),
        ("https://merchant.example/products/lip-ink?variant=40000000001&gclid=abc",
         tvo.ProductUrlTarget("merchant.example", "/products/lip-ink", "40000000001")),
        ("https://merchant.example/shop/serum",
         tvo.ProductUrlTarget("merchant.example", "/shop/serum", None)),
        ("https://merchant.example/", None),
        ("https://merchant.example/products/lip-ink#/route", None),
        ("https://cafe.example/product/detail.html?product_no=12", None),
        ("https://merchant.example/products/lip-ink?variant=1&variant=2", None),
        ("ftp://merchant.example/products/lip-ink", None),
        ("https://merchant.example:8443/products/lip-ink", None),
    ],
)
def test_parse_product_url_target(raw: str, expected: Optional[tvo.ProductUrlTarget]) -> None:
    assert tvo.parse_product_url_target(raw) == expected


# ── core filtering, privacy, verdicts, staleness, fail-soft ──────────────────────────────────


async def test_filters_outcomes_market_currency_window_and_strips_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    # Two valid completed US/USD orders (newer price wins, count = 2).
    _insert_outcome(conn, purchase_id="ap_secret_1", agent_id="agent_secret_1", days_ago=5, unit_minor=4500, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_secret_2", agent_id="agent_secret_2", days_ago=2, unit_minor=4650, now_utc=now)
    # Must be excluded: unpaid outcome, skip row, >30 days old, wrong market/currency, other variant, other product.
    _insert_outcome(conn, purchase_id="ap_failed", outcome="failed", days_ago=1, unit_minor=1000, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_skip", skip_reason="no_pointer", days_ago=1, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_old", days_ago=31, unit_minor=1200, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_gb", market_country="GB", currency="GBP", days_ago=1, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_other_curr", market_country="US", currency="CAD", days_ago=1, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_other_prod", product_path="lip-ink-mini", days_ago=1, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_other_var", variant_id="40000000002", days_ago=1, unit_minor=4900, now_utc=now)
    _insert_verdict(conn, verdict="positive", hours_ago=2)
    adapter = SQLiteAdapter(conn)

    # Query with variant filter matches only 40000000001.
    offers = await tvo.resolve_for_product_url(
        adapter,
        "https://www.merchant.example/products/lip-ink?variant=40000000001&utm_source=test",
        market="us",
        now=now,
    )
    assert len(offers) == 1
    offer = offers[0]
    expected_day = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    assert offer["product_url"] == "https://merchant.example/products/lip-ink"
    assert offer["store_host"] == "merchant.example"
    assert offer["variant_id"] == "40000000001"
    assert offer["price"] == 46.5
    assert offer["unit_minor"] == 4650
    assert offer["currency"] == "USD"
    assert offer["price_stale"] is False
    assert offer["price_as_of"] == expected_day
    assert offer["last_paid_day"] == expected_day
    assert offer["completed_orders_30d"] == 2
    assert offer["last_paid_price"] == {
        "amount": 46.5,
        "unit_minor": 4650,
        "currency": "USD",
        "day": expected_day,
        "completed_orders_30d": 2,
    }
    assert offer["transaction_verified"] is True
    assert offer["merchant_price_verified"] is False
    assert offer["store_standing_verdict"] == "positive"
    assert "live_quote_required" not in offer

    # Zero buyer/purchase/agent identifiers or exact timestamps anywhere in output.
    serialized = json.dumps(offer)
    for forbidden in ("purchase_id", "agent_id", "ordered_at", "ended_at", "written_at", "read_at",
                      "ap_secret_1", "ap_secret_2", "agent_secret_1", "agent_secret_2"):
        assert forbidden not in serialized, forbidden


async def test_store_verdict_negative_withholds_and_expired_positive_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_1", store_host="neg.example", days_ago=1, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_2", store_host="exp.example", days_ago=1, now_utc=now)
    _insert_outcome(conn, purchase_id="ap_3", store_host="oldneg.example", days_ago=1, now_utc=now)
    _insert_verdict(conn, store_host="neg.example", verdict="negative", source="checkout",
                    reason="card_not_accepted", hours_ago=4)
    _insert_verdict(conn, store_host="exp.example", verdict="positive", source="checkout",
                    reason="checkout_completed", hours_ago=48)
    _insert_verdict(conn, store_host="oldneg.example", verdict="negative", source="checkout",
                    reason="card_not_accepted", hours_ago=24 * 10)
    adapter = SQLiteAdapter(conn)

    assert await tvo.resolve_for_product_url(adapter, "https://neg.example/products/lip-ink", market="US", now=now) == []
    [exp_offer] = await tvo.resolve_for_product_url(adapter, "https://exp.example/products/lip-ink", market="US", now=now)
    assert exp_offer["store_standing_verdict"] == "unverified"
    [oldneg_offer] = await tvo.resolve_for_product_url(adapter, "https://oldneg.example/products/lip-ink", market="US", now=now)
    assert oldneg_offer["store_standing_verdict"] == "unverified"


async def test_seller_admission_exclusion_and_excluded_merchants_withhold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_1", seller_id="merch_blocked")
    adapter = SQLiteAdapter(conn)

    assert await tvo.resolve_for_product_url(
        adapter, "https://merchant.example/products/lip-ink", market="US", excluded_merchants={"merch_blocked"}
    ) == []

    monkeypatch.setattr(
        exclusion_check,
        "excluded_verdicts",
        AsyncMock(return_value=[exclusion_check.SellerVerdict(True, 7, "live")]),
    )
    assert await tvo.resolve_for_product_url(adapter, "https://merchant.example/products/lip-ink", market="US") == []


@pytest.mark.parametrize("withhold_env", ["off", "on"])
async def test_stale_7_to_30_day_pricing_contract(
    monkeypatch: pytest.MonkeyPatch, withhold_env: str
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", withhold_env)
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_1", days_ago=12, unit_minor=3999, now_utc=now)
    adapter = SQLiteAdapter(conn)

    [offer] = await tvo.resolve_for_product_url(adapter, "https://merchant.example/products/lip-ink", market="US", now=now)
    expected_day = (now - timedelta(days=12)).strftime("%Y-%m-%d")
    assert offer["transaction_verified"] is True
    assert offer["merchant_price_verified"] is False
    assert offer["price_stale"] is True
    assert offer["live_quote_required"] is True
    assert offer["last_paid_day"] == expected_day
    assert offer["last_paid_price"] == {
        "amount": 39.99,
        "unit_minor": 3999,
        "currency": "USD",
        "day": expected_day,
        "completed_orders_30d": 1,
    }
    if withhold_env == "on":
        assert offer["price"] is None
        assert "unit_minor" not in offer
    else:
        assert offer["price"] == 39.99
        assert offer["unit_minor"] == 3999


async def test_storefront_full_product_path_and_zero_decimal_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    _insert_outcome(
        conn,
        purchase_id="ap_jp",
        store_host="shop.jp.example",
        platform="storefront",
        product_path="/shop/face-cream",
        variant_id="sku-jp-1",
        market_country="JP",
        currency="JPY",
        unit_minor=3200,
        days_ago=1,
        now_utc=now,
    )
    adapter = SQLiteAdapter(conn)
    [offer] = await tvo.resolve_for_product_url(
        adapter, "https://shop.jp.example/shop/face-cream", market="JP", now=now
    )
    assert offer["product_url"] == "https://shop.jp.example/shop/face-cream"
    assert offer["price"] == 3200
    assert offer["currency"] == "JPY"
    assert offer["last_paid_price"]["amount"] == 3200
    assert offer["last_paid_price"]["unit_minor"] == 3200


async def test_fails_soft_when_332_or_331_missing_or_query_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    # Missing 332 table -> []
    no_332 = SQLiteAdapter(_make_sqlite_conn(with_outcomes=False, with_verdicts=False))
    assert await tvo.resolve_for_product_url(no_332, "https://merchant.example/products/lip-ink", market="US") == []

    # Missing 331 table -> still serves outcome with store_standing_verdict == "unverified"
    conn = _make_sqlite_conn(with_outcomes=True, with_verdicts=False)
    _insert_outcome(conn, purchase_id="ap_1", days_ago=1)
    [offer] = await tvo.resolve_for_product_url(SQLiteAdapter(conn), "https://merchant.example/products/lip-ink", market="US")
    assert offer["store_standing_verdict"] == "unverified"

    # Unnamed market refuses to guess US
    assert await tvo.resolve_for_product_url(SQLiteAdapter(conn), "https://merchant.example/products/lip-ink", market=None) == []

    # Explicit DB timeout/error -> []
    class BoomDb:
        async def fetch_all(self, query: str, values: Any = None):
            raise TimeoutError("statement timeout")

    assert await tvo.resolve_for_product_url(BoomDb(), "https://merchant.example/products/lip-ink", market="US") == []


# ── route wiring: offers.resolve partner product_url fallback & enrichment ───────────────────


def test_partner_product_url_fallback_resolves_when_legacy_unresolved(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_live_1", days_ago=2, unit_minor=4650)
    _insert_verdict(conn, verdict="positive", hours_ago=1)
    adapter = SQLiteAdapter(conn)

    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    monkeypatch.setattr(gateway.database, "fetch_all", adapter.fetch_all)
    monkeypatch.setattr(gateway.database, "fetch_one", adapter.fetch_one)
    monkeypatch.setattr(gateway.database, "execute", adapter.execute)
    monkeypatch.setattr(gateway, "get_excluded_merchant_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        opi,
        "resolve_subject",
        AsyncMock(return_value=opi.SubjectOutcome("unresolved")),
    )

    body = _invoke(client, {"product": {}, "product_url": "https://merchant.example/products/lip-ink", "market": "US"})
    assert body["status"] == "success"
    assert body["resolution_mode"] == "external_only"
    assert body["subject_resolution"] == {"by": "product_url", "status": "resolved"}
    assert body["offers_count"] == 1
    assert body["metadata"]["has_external"] is True
    assert body["metadata"]["has_internal"] is False
    offer = body["offers"][0]
    assert offer["transaction_verified"] is True
    assert offer["merchant_price_verified"] is False
    assert offer["store_standing_verdict"] == "positive"
    assert offer["price"] == 46.5
    assert "purchase_id" not in json.dumps(body)
    assert "agent_id" not in json.dumps(body)


def test_partner_product_url_off_switch_stays_unresolved(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_live_1", days_ago=2, unit_minor=4650)
    adapter = SQLiteAdapter(conn)

    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    monkeypatch.delenv(tvo.TRANSACTION_OUTCOMES_ENV, raising=False)
    monkeypatch.setattr(gateway.database, "fetch_all", adapter.fetch_all)
    monkeypatch.setattr(gateway, "get_excluded_merchant_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(opi, "resolve_subject", AsyncMock(return_value=opi.SubjectOutcome("unresolved")))

    body = _invoke(client, {"product": {}, "product_url": "https://merchant.example/products/lip-ink", "market": "US"})
    assert body["subject_resolution"] == {"by": "product_url", "status": "unresolved"}
    assert body["offers"] == []
    assert adapter.queries == []


def test_handle_offers_resolve_enriches_matching_and_appends_unseen_variant(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_v1", variant_id="40000000001", unit_minor=4650, days_ago=1)
    _insert_outcome(conn, purchase_id="ap_v2", variant_id="40000000002", variant_title="Berry",
                    unit_minor=4800, days_ago=3)
    _insert_verdict(conn, verdict="positive", hours_ago=2)
    adapter = SQLiteAdapter(conn)

    seed_row = {
        "id": "s_lip",
        "external_product_id": "ext_lip",
        "market": "US",
        "tool": "*",
        "destination_url": "https://merchant.example/products/lip-ink",
        "canonical_url": "https://merchant.example/products/lip-ink",
        "domain": "merchant.example",
        "title": "Lip Ink",
        "price_amount": 45.0,
        "price_currency": "USD",
        "availability": "in_stock",
        "utm_template": None,
        "destination_checked_at": datetime.now(timezone.utc).isoformat(),
        "destination_http_status": 200,
        "destination_verdict": "live",
        "destination_failure_streak": 0,
        "seed_data": {
            "brand": "Alpha Beauty",
            "variants": [
                {
                    "variant_id": "40000000001",
                    "title": "Ruby",
                    "price_amount": 45.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                }
            ],
        },
        "status": "active",
    }

    async def fake_fetch_all(query: str, values: Any = None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [seed_row]
        if "agenpaz_order_outcomes" in q or "agenpaz_store_verdicts" in q:
            return await adapter.fetch_all(query, values)
        return []

    async def fake_gate(*_args, **_kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=1"))
    monkeypatch.setattr(gateway, "get_excluded_merchant_ids", AsyncMock(return_value=set()))

    body = _invoke(client, {"product": {"product_id": "ext_lip"}, "limit": 10, "market": "US", "tool": "*"})
    assert body["offers_count"] == 2
    by_variant = {str((o.get("source") or {}).get("variant_id") or o.get("variant_id")): o for o in body["offers"]}
    assert set(by_variant) == {"40000000001", "40000000002"}

    # Existing seed offer enriched in place (deduplicated; original seed price preserved).
    enriched = by_variant["40000000001"]
    assert enriched["offer_id"] == "of:external_seed:s_lip:40000000001"
    assert enriched["price"] == 45.0
    assert enriched["transaction_verified"] is True
    assert enriched["last_paid_price"]["amount"] == 46.5
    assert enriched["last_paid_price"]["completed_orders_30d"] == 1
    assert enriched["store_standing_verdict"] == "positive"

    # Unseen variant appended as standalone transaction-verified offer.
    appended = by_variant["40000000002"]
    assert appended["offer_id"].startswith("of:tx_verified:")
    assert appended["transaction_verified"] is True
    assert appended["merchant_price_verified"] is False
    assert appended["price"] == 48.0
    assert appended["store_standing_verdict"] == "positive"


# ── seller & variant attribution regressions (#3350 blocker) ─────────────────────────────────


async def test_never_merges_or_credits_across_mismatched_sellers_shops_or_products(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    _insert_outcome(
        conn,
        purchase_id="ap_seller_a1",
        store_host="merchant.example",
        seller_id="ags_seller_a",
        variant_id="40000000001",
        unit_minor=4500,
        days_ago=3,
        now_utc=now,
    )
    _insert_outcome(
        conn,
        purchase_id="ap_seller_b1",
        store_host="merchant.example",
        seller_id="ags_seller_b",
        variant_id="40000000001",
        unit_minor=4900,
        days_ago=1,
        now_utc=now,
    )
    adapter = SQLiteAdapter(conn)

    # Unscoped URL lookup fails closed when two distinct sellers claim the same URL.
    assert await tvo.resolve_for_product_url(
        adapter, "https://merchant.example/products/lip-ink", market="US", now=now
    ) == []

    # Scoped to a specific seller_id returns only that seller's orders (count = 1, never 2).
    [only_a] = await tvo.resolve_for_product_url(
        adapter,
        "https://merchant.example/products/lip-ink",
        market="US",
        merchant_scope="ags_seller_a",
        now=now,
    )
    assert only_a["merchant_id"] == "ags_seller_a"
    assert only_a["completed_orders_30d"] == 1
    assert only_a["price"] == 45.0

    # Existing offer belonging to merch_other is neither enriched nor given seller_a/seller_b appends.
    mismatched_offer = {
        "offer_id": "of:catalog_offer:other",
        "merchant_id": "merch_other",
        "price": 44.0,
        "currency": "USD",
        "url": "https://merchant.example/products/lip-ink",
        "variant_id": "40000000001",
        "source": {
            "type": "catalog_offer",
            "merchant_id": "merch_other",
            "destination_url": "https://merchant.example/products/lip-ink",
            "variant_id": "40000000001",
            "variant_match": "exact",
        },
    }
    unchanged = await tvo.enrich_or_append_offers(
        adapter, [mismatched_offer], market="US", now=now
    )
    assert unchanged == [mismatched_offer]
    assert "transaction_verified" not in unchanged[0]

    # Existing offer explicitly belonging to ags_seller_a gets only ags_seller_a's proof (count=1, 45.0).
    matching_seller_offer = {
        "offer_id": "of:seller_a:1",
        "merchant_id": "ags_seller_a",
        "price": 44.0,
        "currency": "USD",
        "product_url": "https://merchant.example/products/lip-ink",
        "variant_id": "40000000001",
        "source": {
            "canonical_url": "https://merchant.example/products/lip-ink",
            "variant_id": "40000000001",
        },
    }
    [enriched_a] = await tvo.enrich_or_append_offers(
        adapter, [matching_seller_offer], market="US", now=now
    )
    assert enriched_a["transaction_verified"] is True
    assert enriched_a["last_paid_price"]["amount"] == 45.0
    assert enriched_a["last_paid_price"]["completed_orders_30d"] == 1


async def test_connected_merchant_store_blocks_cross_seller_domain_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    conn.execute(
        """
        CREATE TABLE merchant_stores (
            store_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            domain TEXT,
            status TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO merchant_stores VALUES ('st_1', 'merch_connected_real', 'https://www.merchant.example/', 'active')"
    )
    _insert_outcome(
        conn,
        purchase_id="ap_dyn_1",
        store_host="merchant.example",
        seller_id="ags_dynamic_other",
        variant_id="40000000001",
        unit_minor=4650,
        days_ago=1,
        now_utc=now,
    )
    adapter = SQLiteAdapter(conn)

    assert await tvo.resolve_for_product_url(
        adapter, "https://merchant.example/products/lip-ink", market="US", now=now
    ) == []

    domain_only_seed_offer = {
        "offer_id": "of:external_seed:s1:40000000001",
        "merchant_id": "merchant.example",
        "price": 45.0,
        "currency": "USD",
        "source": {
            "type": "external_seed",
            "domain": "merchant.example",
            "canonical_url": "https://merchant.example/products/lip-ink",
            "destination_url": "https://merchant.example/products/lip-ink",
            "variant_id": "40000000001",
        },
    }
    out = await tvo.enrich_or_append_offers(adapter, [domain_only_seed_offer], market="US", now=now)
    assert out == [domain_only_seed_offer]


async def test_rejects_conflicting_variants_urls_fallback_synthetic_and_unrequested_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    _insert_outcome(
        conn,
        purchase_id="ap_v1",
        store_host="merchant.example",
        seller_id="merch_alpha",
        product_id="7001",
        variant_id="40000000001",
        unit_minor=4650,
        days_ago=1,
        now_utc=now,
    )
    _insert_outcome(
        conn,
        purchase_id="ap_v2",
        store_host="merchant.example",
        seller_id="merch_alpha",
        product_id="7001",
        variant_id="40000000002",
        unit_minor=4900,
        days_ago=2,
        now_utc=now,
    )
    adapter = SQLiteAdapter(conn)

    bad_offers = [
        # 1. Conflicting offer.variant_id vs URL ?variant=
        {
            "offer_id": "bad_url_var",
            "variant_id": "40000000001",
            "product_url": "https://merchant.example/products/lip-ink?variant=40000000002",
            "source": {"canonical_url": "https://merchant.example/products/lip-ink?variant=40000000002", "variant_id": "40000000001"},
        },
        # 2. Conflicting source.variant_id vs cart_url variant
        {
            "offer_id": "bad_cart_var",
            "execution_spec": {"cart_url": "https://merchant.example/cart/40000000002:1"},
            "source": {"canonical_url": "https://merchant.example/products/lip-ink", "variant_id": "40000000001"},
        },
        # 3. Conflicting canonical_url host vs destination_url host
        {
            "offer_id": "bad_host_conflict",
            "source": {
                "canonical_url": "https://merchant.example/products/lip-ink",
                "destination_url": "https://other-seller.example/products/lip-ink",
                "variant_id": "40000000001",
            },
        },
        # 4. Non-tracking query parameter (?product_no=99 or ?selling_plan=5) must not strip to /products/lip-ink
        {
            "offer_id": "bad_extra_query",
            "source": {
                "canonical_url": "https://merchant.example/products/lip-ink?selling_plan=5",
                "variant_id": "40000000001",
            },
        },
        # 5. Seed fallback offer (variant_match == 'fallback') copying requested variant_id
        {
            "offer_id": "bad_fallback_variant",
            "source": {
                "canonical_url": "https://merchant.example/products/lip-ink",
                "variant_id": "40000000001",
                "variant_match": "fallback",
            },
        },
        # 6. Synthetic / restated variant IDs
        {
            "offer_id": "bad_synthetic_default",
            "product_id": "ext_lip",
            "source": {
                "canonical_url": "https://merchant.example/products/lip-ink",
                "variant_id": "ext_lip-default",
            },
        },
        # 7. Replaced storefront product_id (7002 != 7001)
        {
            "offer_id": "bad_replaced_product",
            "source": {
                "canonical_url": "https://merchant.example/products/lip-ink",
                "product_id": "7002",
                "variant_id": "40000000001",
            },
        },
        # 8. Unmatched variant 40000000099 alone must NOT cause 40000000001/40000000002 to be appended
        {
            "offer_id": "unmatched_v99",
            "source": {
                "canonical_url": "https://merchant.example/products/lip-ink",
                "variant_id": "40000000099",
            },
        },
    ]

    for bad in bad_offers:
        res = await tvo.enrich_or_append_offers(adapter, [bad], market="US", now=now)
        assert res == [bad], f"unexpected enrichment or append for {bad['offer_id']}: {res}"

    # Variant-scoped request (requested_variant_id='40000000001') enriches 40000000001 and NEVER appends 40000000002.
    valid_v1 = {
        "offer_id": "of:seed:v1",
        "merchant_id": "merchant.example",
        "price": 45.0,
        "currency": "USD",
        "source": {
            "type": "external_seed",
            "domain": "merchant.example",
            "canonical_url": "https://merchant.example/products/lip-ink",
            "destination_url": "https://merchant.example/products/lip-ink",
            "variant_id": "gid://shopify/ProductVariant/40000000001",
            "variant_match": "exact",
        },
    }
    scoped_out = await tvo.enrich_or_append_offers(
        adapter,
        [valid_v1],
        market="US",
        requested_variant_id="40000000001",
        now=now,
    )
    assert len(scoped_out) == 1
    assert scoped_out[0]["offer_id"] == "of:seed:v1"
    assert scoped_out[0]["transaction_verified"] is True

    # Variant-pinned URL (?variant=40000000001) enriches 40000000001 and NEVER appends sibling 40000000002.
    pinned_v1 = {
        "offer_id": "of:seed:pinned_v1",
        "merchant_id": "merchant.example",
        "price": 45.0,
        "currency": "USD",
        "source": {
            "type": "external_seed",
            "domain": "merchant.example",
            "canonical_url": "https://merchant.example/products/lip-ink?variant=40000000001",
            "destination_url": "https://merchant.example/products/lip-ink?variant=40000000001",
            "variant_id": "40000000001",
        },
    }
    pinned_out = await tvo.enrich_or_append_offers(adapter, [pinned_v1], market="US", now=now)
    assert len(pinned_out) == 1
    assert pinned_out[0]["offer_id"] == "of:seed:pinned_v1"
    assert pinned_out[0]["transaction_verified"] is True


# ── Wave 5-6 recheck regressions (#3350) ─────────────────────────────────────────────────────


async def test_future_order_and_currency_mismatched_offer_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    conn = _make_sqlite_conn()
    _insert_outcome(conn, purchase_id="ap_future", days_ago=-7, now_utc=now)
    adapter = SQLiteAdapter(conn)
    assert await tvo.resolve_for_product_url(
        adapter, "https://merchant.example/products/lip-ink", market="US", now=now
    ) == []

    _insert_outcome(conn, purchase_id="ap_valid_usd", days_ago=1, currency="USD", market_country="US", now_utc=now)
    eur_offer = {
        "offer_id": "of:eur:1",
        "merchant_id": "merch_alpha",
        "product_url": "https://merchant.example/products/lip-ink",
        "variant_id": "40000000001",
        "currency": "EUR",
    }
    res = await tvo.enrich_or_append_offers(adapter, [eur_offer], market="US", now=now)
    assert res == [eur_offer]
    assert not res[0].get("transaction_verified")


async def test_catalog_suppression_retirement_excluded_seller_and_ownership_timeout_withhold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)

    for mode in ("suppressed", "retired", "excluded"):
        conn = _make_sqlite_conn()
        conn.execute(
            """
            CREATE TABLE catalog_products (
                product_key TEXT, merchant_id TEXT, canonical_url TEXT,
                suppression_reason TEXT, suppressed_at TEXT, sync_status TEXT
            )
            """
        )
        _insert_outcome(conn, purchase_id=f"ap_{mode}", days_ago=1, now_utc=now)
        conn.execute(
            "INSERT INTO catalog_products VALUES ('cp1', 'merch_alpha', 'https://merchant.example/products/lip-ink', ?, NULL, ?)",
            ("hidden" if mode == "suppressed" else None, "retired" if mode == "retired" else "live"),
        )
        adapter = SQLiteAdapter(conn)
        excluded = {"merch_alpha"} if mode == "excluded" else set()
        assert await tvo.resolve_for_product_url(
            adapter,
            "https://merchant.example/products/lip-ink",
            market="US",
            excluded_merchants=excluded,
            now=now,
        ) == []

    # Ownership lookup timeout fails closed rather than serving potentially cross-credited outcome
    conn_to = _make_sqlite_conn()
    conn_to.execute("CREATE TABLE merchant_stores (merchant_id TEXT, domain TEXT, status TEXT)")
    _insert_outcome(conn_to, purchase_id="ap_to", days_ago=1, now_utc=now)
    adapter_to = SQLiteAdapter(conn_to)
    orig_fetch_all = adapter_to.fetch_all

    async def timeout_on_merchant_stores(sql: str, values: Any = None):
        if "FROM merchant_stores" in sql:
            raise TimeoutError("simulated ownership deadline")
        return await orig_fetch_all(sql, values)

    monkeypatch.setattr(adapter_to, "fetch_all", timeout_on_merchant_stores)
    assert await tvo.resolve_for_product_url(
        adapter_to, "https://merchant.example/products/lip-ink", market="US", now=now
    ) == []


async def test_connected_store_ownership_states_verdict_timeout_and_veto_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(tvo.TRANSACTION_OUTCOMES_ENV, "on")
    now = datetime.now(timezone.utc)
    url = "https://merchant.example/products/lip-ink"

    # 1. Active merchant_stores ownership states: only single matching owner ('same') is allowed.
    for owner_mode, expected_ok in (("same", True), ("other", False), ("both", False), ("null", False)):
        conn = _make_sqlite_conn()
        conn.execute("CREATE TABLE merchant_stores (domain TEXT, status TEXT, merchant_id TEXT)")
        if owner_mode in ("same", "both"):
            conn.execute("INSERT INTO merchant_stores VALUES ('merchant.example', 'active', 'merch_alpha')")
        if owner_mode in ("other", "both"):
            conn.execute("INSERT INTO merchant_stores VALUES ('merchant.example', 'active', 'merch_new')")
        if owner_mode == "null":
            conn.execute("INSERT INTO merchant_stores VALUES ('merchant.example', 'active', NULL)")
        _insert_outcome(conn, purchase_id=f"ap_{owner_mode}", days_ago=1, now_utc=now)
        adapter = SQLiteAdapter(conn)

        outcome = await tvo.resolve_for_product_url_outcome(adapter, url, market="US", now=now)
        assert bool(outcome.offers) is expected_ok, owner_mode
        assert outcome.vetoed is (not expected_ok), owner_mode

        explicit_offer = {
            "offer_id": "of:exp",
            "merchant_id": "merch_alpha",
            "product_url": url,
            "variant_id": "40000000001",
            "currency": "USD",
        }
        domain_offer = {
            "offer_id": "of:dom",
            "merchant_id": "merchant.example",
            "product_url": url,
            "variant_id": "40000000001",
            "currency": "USD",
        }
        exp_out = await tvo.enrich_or_append_offers(adapter, [explicit_offer], market="US", now=now)
        dom_out = await tvo.enrich_or_append_offers(adapter, [domain_offer], market="US", now=now)
        assert bool(exp_out[0].get("transaction_verified")) is expected_ok, owner_mode
        assert bool(dom_out[0].get("transaction_verified")) is expected_ok, owner_mode
        conn.close()

    # 2. Multi-seller history and excluded-seller history set outcome.vetoed = True so URL ledger fallback cannot mask them.
    conn_amb = _make_sqlite_conn()
    _insert_outcome(conn_amb, purchase_id="ap_s1", seller_id="merch_alpha", days_ago=1, now_utc=now)
    _insert_outcome(conn_amb, purchase_id="ap_s2", seller_id="merch_beta", days_ago=2, now_utc=now)
    out_amb = await tvo.resolve_for_product_url_outcome(SQLiteAdapter(conn_amb), url, market="US", now=now)
    assert out_amb.offers == [] and out_amb.vetoed is True
    conn_amb.close()

    conn_excl = _make_sqlite_conn()
    _insert_outcome(conn_excl, purchase_id="ap_ex", seller_id="merch_alpha", days_ago=1, now_utc=now)
    out_excl = await tvo.resolve_for_product_url_outcome(
        SQLiteAdapter(conn_excl), url, market="US", excluded_merchants={"merch_alpha"}, now=now
    )
    assert out_excl.offers == [] and out_excl.vetoed is True
    conn_excl.close()

    # 3. Store verdict lookup timeout fails closed with vetoed = True.
    conn_vt = _make_sqlite_conn()
    _insert_outcome(conn_vt, purchase_id="ap_vt", days_ago=1, now_utc=now)
    _insert_verdict(conn_vt, verdict="negative", reason="login_required")
    adapter_vt = SQLiteAdapter(conn_vt)
    orig_vt_fetch = adapter_vt.fetch_all

    async def timeout_on_verdicts(sql: str, values: Any = None):
        if "FROM agenpaz_store_verdicts" in sql:
            raise TimeoutError("simulated verdict deadline")
        return await orig_vt_fetch(sql, values)

    monkeypatch.setattr(adapter_vt, "fetch_all", timeout_on_verdicts)
    out_vt = await tvo.resolve_for_product_url_outcome(adapter_vt, url, market="US", now=now)
    assert out_vt.offers == [] and out_vt.vetoed is True
    conn_vt.close()

    # 4. Outcomes history timeout and >200 outcome-row overflow both fail closed with vetoed = True.
    conn_ot = _make_sqlite_conn()
    _insert_outcome(conn_ot, purchase_id="ap_ot", days_ago=1, now_utc=now)
    adapter_ot = SQLiteAdapter(conn_ot)
    orig_ot_fetch = adapter_ot.fetch_all

    async def timeout_on_outcomes(sql: str, values: Any = None):
        if "FROM agenpaz_order_outcomes" in sql:
            raise TimeoutError("simulated history deadline")
        return await orig_ot_fetch(sql, values)

    monkeypatch.setattr(adapter_ot, "fetch_all", timeout_on_outcomes)
    out_ot = await tvo.resolve_for_product_url_outcome(adapter_ot, url, market="US", now=now)
    assert out_ot.offers == [] and out_ot.vetoed is True
    conn_ot.close()

    conn_ov = _make_sqlite_conn()
    for i in range(201):
        _insert_outcome(conn_ov, purchase_id=f"ap_ov_{i}", seller_id="merch_alpha", days_ago=1, now_utc=now)
    _insert_outcome(conn_ov, purchase_id="ap_ov_other", seller_id="merch_other", days_ago=4, now_utc=now)
    out_ov = await tvo.resolve_for_product_url_outcome(SQLiteAdapter(conn_ov), url, market="US", now=now)
    assert out_ov.offers == [] and out_ov.vetoed is True
    conn_ov.close()



