"""Unit and route tests for BACKEND_OFFERS_OLD_PRICE_WITHHOLD."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import app  # noqa: E402
from services import stored_price_freshness as spf  # noqa: E402


_NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
_FRESH_ISO = (_NOW - timedelta(days=3)).isoformat()
_STALE_ISO = (_NOW - timedelta(days=8)).isoformat()
_VERIFIED_DESTINATION = {
    "destination_checked_at": datetime.now(timezone.utc).isoformat(),
    "destination_http_status": 200,
    "destination_verdict": "live",
    "destination_failure_streak": 0,
}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _parse_withhold_logs(
    caplog: pytest.LogCaptureFixture,
    event: str = "backend_offers_old_price_withhold",
) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for rec in caplog.records:
        try:
            payload = json.loads(rec.getMessage())
        except Exception:
            continue
        if isinstance(payload, dict) and payload.get("event") == event:
            events.append(payload)
    return events


def _seed_row(
    seed_id: str,
    domain: str,
    *,
    price: float = 20.0,
    price_checked_at: Any = None,
    last_crawled_at: Any = None,
    snapshot_price_checked_at: Any = None,
    snapshot_extracted_at: Any = None,
    updated_at: Any = None,
    sku_id: Optional[str] = None,
) -> Dict[str, Any]:
    snapshot: Dict[str, Any] = {}
    if snapshot_price_checked_at is not None:
        snapshot["price_checked_at"] = snapshot_price_checked_at
    if snapshot_extracted_at is not None:
        snapshot["extracted_at"] = snapshot_extracted_at
    row: Dict[str, Any] = {
        "id": seed_id,
        "external_product_id": f"ext_{seed_id}",
        "market": "US",
        "tool": "*",
        "destination_url": f"https://{domain}/products/item-{seed_id}",
        "canonical_url": f"https://{domain}/products/item-{seed_id}",
        "domain": domain,
        "title": f"Item {seed_id}",
        "price_amount": price,
        "price_currency": "USD",
        "availability": "in_stock",
        "utm_template": None,
        "price_checked_at": price_checked_at,
        "last_crawled_at": last_crawled_at,
        "updated_at": updated_at,
        "seed_data": {
            "snapshot": snapshot,
            "brand": domain.split(".")[0].title(),
            "variants": [
                {
                    "variant_id": sku_id or f"SKU_{seed_id}",
                    "title": f"Variant {seed_id}",
                    "price_amount": price,
                    "price_currency": "USD",
                    "availability": "in_stock",
                }
            ],
        },
        "status": "active",
        **_VERIFIED_DESTINATION,
    }
    return row


def _internal_row(
    merchant_id: str = "merch_int_1",
    product_id: str = "prod_int_1",
    sku_id: str = "SKU_INT_1",
    price: float = 30.0,
) -> Dict[str, Any]:
    return {
        "merchant_id": merchant_id,
        "platform": "shopify",
        "platform_product_id": product_id,
        "product_data": {
            "id": product_id,
            "title": "Internal Item",
            "brand": "InternalBrand",
            "currency": "USD",
            "price": price,
            "inventory_quantity": 5,
            "merchant_name": "Internal Store",
            "variants": [{"id": sku_id, "price": price, "inventory_quantity": 5}],
        },
    }


def _catalog_row(
    offer_id: str,
    domain: str,
    *,
    is_first_party: bool = False,
    catalog_track: Optional[str] = "external_referral",
    price_checked_at: Any = None,
    price: float = 25.0,
    include_catalog_track: bool = True,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "offer_id": offer_id,
        "product_key": f"pk_{offer_id}",
        "content_key": "ck_1",
        "merchant_id": f"m_{offer_id}",
        "merchant_name": f"Merchant {offer_id}",
        "currency": "USD",
        "availability": "in_stock",
        "offer_type": "retailer",
        "is_first_party": is_first_party,
        "readiness_tier": "referral_only",
        "price_confidence": 0.9,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "price_checked_at": price_checked_at,
        "price_amount": price,
        "destination_url": f"https://{domain}/products/{offer_id}",
    }
    if include_catalog_track:
        row["catalog_track"] = catalog_track
    return row


def _invoke_offers_resolve(client: TestClient, payload: Dict[str, Any]) -> Dict[str, Any]:
    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": payload,
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    return body


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "off"),
        ("", "off"),
        ("   ", "off"),
        ("off", "off"),
        ("OFF", "off"),
        ("shadow", "shadow"),
        (" Shadow ", "shadow"),
        ("on", "on"),
        ("ON", "on"),
        ("true", "off"),
        ("enforce", "off"),
        ("unknown", "off"),
    ],
)
def test_switch_parsing_read_per_call(
    monkeypatch: pytest.MonkeyPatch, raw: Optional[str], expected: str
) -> None:
    if raw is None:
        monkeypatch.delenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", raising=False)
    else:
        monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", raw)
    assert spf.backend_offers_old_price_withhold_mode() == expected


def test_freshness_boundary_and_timestamp_parsing() -> None:
    exact_7d = _NOW - timedelta(seconds=7 * 86400)
    just_over_7d = _NOW - timedelta(seconds=7 * 86400 + 1)

    assert spf.classify_offer_price_standing({"price_checked_at": exact_7d}, now_utc=_NOW) == "fresh"
    assert spf.classify_offer_price_standing({"price_checked_at": just_over_7d}, now_utc=_NOW) == "stale"
    assert (
        spf.classify_offer_price_standing(
            {"price_checked_at": exact_7d.replace(tzinfo=None)}, now_utc=_NOW
        )
        == "fresh"
    )
    assert (
        spf.classify_offer_price_standing(
            {"price_checked_at": just_over_7d.isoformat().replace("+00:00", "Z")},
            now_utc=_NOW,
        )
        == "stale"
    )
    for bad in (None, "", "   ", True, False, 12345, "not-a-date"):
        assert spf.classify_offer_price_standing({"price_checked_at": bad}, now_utc=_NOW) == "undated"


def test_external_seed_timestamp_precedence_and_no_updated_at_fallback() -> None:
    now_iso = _NOW.isoformat()
    # price_checked_at beats last_crawled_at and snapshot.price_checked_at
    assert (
        spf.extract_external_seed_price_checked_at(
            {"price_checked_at": "2026-12-20T00:00:00Z", "last_crawled_at": now_iso},
            {"snapshot": {"price_checked_at": now_iso}},
        )
        == "2026-12-20T00:00:00Z"
    )
    # last_crawled_at beats snapshot.price_checked_at
    assert (
        spf.extract_external_seed_price_checked_at(
            {"price_checked_at": "  ", "last_crawled_at": "2026-12-21T00:00:00Z"},
            {"snapshot": {"price_checked_at": now_iso}},
        )
        == "2026-12-21T00:00:00Z"
    )
    # snapshot.price_checked_at used when columns null/blank
    assert (
        spf.extract_external_seed_price_checked_at(
            {"price_checked_at": None, "last_crawled_at": ""},
            {"snapshot": {"price_checked_at": "2026-12-22T00:00:00Z"}},
        )
        == "2026-12-22T00:00:00Z"
    )
    # Corrupt higher-precedence value stays authoritative (classifies undated, does not mask)
    bad_ts = spf.extract_external_seed_price_checked_at(
        {"price_checked_at": "bad-ts", "last_crawled_at": now_iso},
        {"snapshot": {"price_checked_at": now_iso}},
    )
    assert spf.parse_price_checked_at(bad_ts) is None
    # Never falls back to updated_at, created_at, destination_checked_at, or snapshot.extracted_at
    assert (
        spf.extract_external_seed_price_checked_at(
            {
                "updated_at": now_iso,
                "created_at": now_iso,
                "destination_checked_at": now_iso,
            },
            {"snapshot": {"extracted_at": now_iso}},
        )
        is None
    )


def test_exemption_rules_and_strip_preserves_published_price_checked_at() -> None:
    # Connected first-party internal checkout
    assert spf.classify_offer_price_standing({"purchase_route": "internal_checkout"}, now_utc=_NOW) == "exempt"
    assert spf.classify_offer_price_standing({"source": {"type": "internal_product"}}, now_utc=_NOW) == "exempt"
    # Live-verified strictly checks `is True`
    assert spf.classify_offer_price_standing({"merchant_price_verified": True}, now_utc=_NOW) == "exempt"
    assert spf.classify_offer_price_standing({"merchant_price_verified": "true"}, now_utc=_NOW) == "undated"
    assert spf.classify_offer_price_standing({"merchant_price_verified": 1}, now_utc=_NOW) == "undated"
    assert spf.classify_offer_price_standing({"merchant_price_verified": False}, now_utc=_NOW) == "undated"
    # internal_merchant vs external_referral mirror (seed_kind='self' sets is_first_party=True)
    assert (
        spf.classify_offer_price_standing(
            {"is_first_party": True, "catalog_track": "internal_merchant"}, now_utc=_NOW
        )
        == "exempt"
    )
    assert (
        spf.classify_offer_price_standing(
            {"is_first_party": True, "catalog_track": "external_referral", "price_checked_at": _STALE_ISO},
            now_utc=_NOW,
        )
        == "stale"
    )
    assert (
        spf.classify_offer_price_standing(
            {"is_first_party": True, "source": {"type": "external_seed"}, "price_checked_at": _STALE_ISO},
            now_utc=_NOW,
        )
        == "stale"
    )
    # Stripping removes only internal helper keys and preserves group-mode published price_checked_at
    cleaned = spf.strip_internal_freshness_fields(
        {
            "offer_id": "o1",
            "price_checked_at": _FRESH_ISO,
            "_old_price_checked_at": _FRESH_ISO,
            "_old_price_catalog_track": "external_referral",
            "_old_price_skip": True,
        }
    )
    assert cleaned == {"offer_id": "o1", "price_checked_at": _FRESH_ISO}


def test_off_mode_leaves_sql_offers_and_logs_unchanged(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import routes.agent_shop_gateway as gateway

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.delenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", raising=False)
    catalog_queries: List[str] = []

    stale_seed = _seed_row(
        "s_stale",
        "stale.example",
        last_crawled_at=(datetime.now(timezone.utc) - timedelta(days=12)).isoformat(),
    )
    stale_cat = _catalog_row("c_stale", "catstale.example", price_checked_at=_STALE_ISO)

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "JOIN catalog_offers" not in q:
            return [stale_seed]
        if "FROM catalog_offers" in q or "JOIN catalog_offers" in q:
            catalog_queries.append(q)
            return [stale_cat]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=1"))

    with caplog.at_level(logging.INFO, logger=spf.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": "prod_off"}, "limit": 10, "market": "US", "tool": "*"},
        )

    assert len(catalog_queries) == 1
    assert "o.catalog_track" not in catalog_queries[0]
    assert "o.price_checked_at" not in catalog_queries[0]
    assert body["offers_count"] == 2
    assert body["resolution_mode"] == "external_only"
    assert _parse_withhold_logs(caplog) == []
    for offer in body["offers"]:
        assert not any(k.startswith("_old_price_") for k in offer)


def test_shadow_mode_logs_counts_strips_helper_keys_and_returns_all_offers(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import routes.agent_shop_gateway as gateway

    now = datetime.now(timezone.utc)
    fresh_ts = (now - timedelta(days=2)).isoformat()
    stale_ts = (now - timedelta(days=9)).isoformat()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "shadow")

    seeds = [
        _seed_row("s_fresh", "fresh.example", last_crawled_at=fresh_ts),
        _seed_row("s_stale", "stale.example", last_crawled_at=stale_ts, updated_at=now.isoformat()),
        _seed_row(
            "s_undated",
            "undated.example",
            snapshot_extracted_at=now.isoformat(),
            updated_at=now.isoformat(),
        ),
    ]

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return seeds
        if "FROM products_cache" in q:
            return [_internal_row(product_id="prod_shadow")]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=s"))

    with caplog.at_level(logging.INFO, logger=spf.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": "prod_shadow"}, "limit": 10, "market": "US", "tool": "*"},
        )

    assert body["offers_count"] == 4
    assert body["resolution_mode"] == "exact_match"
    for offer in body["offers"]:
        assert not any(k.startswith("_old_price_") for k in offer)

    logs = _parse_withhold_logs(caplog)
    assert logs == [
        {
            "event": "backend_offers_old_price_withhold",
            "mode": "shadow",
            "total_offers": 4,
            "kept_offers": 2,
            "withheld_stale": 1,
            "withheld_undated": 1,
        }
    ]


def test_on_mode_withholds_stale_and_undated_and_keeps_exempt_and_fresh(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import routes.agent_shop_gateway as gateway

    now = datetime.now(timezone.utc)
    fresh_ts = (now - timedelta(days=1)).isoformat()
    stale_ts = (now - timedelta(days=10)).isoformat()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "ON")

    catalog_rows = [
        # Exempt connected first-party internal_merchant (even with NULL price_checked_at)
        _catalog_row(
            "cat_internal",
            "internal-cat.example",
            is_first_party=True,
            catalog_track="internal_merchant",
            price_checked_at=None,
        ),
        # Non-exempt seed_kind='self' mirror (is_first_party=True, catalog_track='external_referral')
        _catalog_row(
            "cat_self_stale",
            "self-stale.example",
            is_first_party=True,
            catalog_track="external_referral",
            price_checked_at=stale_ts,
        ),
        # Non-exempt retailer with fresh price_checked_at
        _catalog_row(
            "cat_retail_fresh",
            "retail-fresh.example",
            is_first_party=False,
            catalog_track="external_referral",
            price_checked_at=fresh_ts,
        ),
        # Non-exempt retailer with NULL price_checked_at
        _catalog_row(
            "cat_retail_undated",
            "retail-undated.example",
            is_first_party=False,
            catalog_track="external_referral",
            price_checked_at=None,
        ),
    ]
    seeds = [
        _seed_row(
            "s_snap_fresh",
            "snap-fresh.example",
            snapshot_price_checked_at=fresh_ts,
        ),
        _seed_row(
            "s_stale",
            "seed-stale.example",
            last_crawled_at=stale_ts,
            updated_at=now.isoformat(),
        ),
    ]

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "JOIN catalog_offers" not in q:
            return seeds
        if "FROM catalog_offers" in q or "JOIN catalog_offers" in q:
            return catalog_rows
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=on"))

    with caplog.at_level(logging.INFO, logger=spf.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": "prod_on"}, "limit": 10, "market": "US", "tool": "*"},
        )

    returned_ids = {o["offer_id"] for o in body["offers"]}
    assert returned_ids == {
        "of:catalog_offer:cat_internal",
        "of:catalog_offer:cat_retail_fresh",
        "of:external_seed:s_snap_fresh:SKU_s_snap_fresh",
    }
    assert body["offers_count"] == 3
    assert body["resolution_mode"] == "external_only"
    for offer in body["offers"]:
        assert not any(k.startswith("_old_price_") for k in offer)

    assert _parse_withhold_logs(caplog) == [
        {
            "event": "backend_offers_old_price_withhold",
            "mode": "on",
            "total_offers": 6,
            "kept_offers": 3,
            "withheld_stale": 2,
            "withheld_undated": 1,
        }
    ]


def test_on_mode_all_external_withheld_reconciles_to_not_servable(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import routes.agent_shop_gateway as gateway

    stale_ts = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "on")

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [_seed_row("s_only_stale", "onlystale.example", last_crawled_at=stale_ts)]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=0"))

    with caplog.at_level(logging.INFO, logger=spf.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": "prod_empty"}, "limit": 10, "market": "US", "tool": "*"},
        )

    assert body["offers"] == []
    assert body["offers_count"] == 0
    assert body["resolution_mode"] == "not_servable"
    assert body["resolved_target"] is None
    assert body["metadata"]["has_external"] is False
    assert body["metadata"]["has_internal"] is False
    assert _parse_withhold_logs(caplog) == [
        {
            "event": "backend_offers_old_price_withhold",
            "mode": "on",
            "total_offers": 1,
            "kept_offers": 0,
            "withheld_stale": 1,
            "withheld_undated": 0,
        }
    ]


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+23:00", "9999-12-31T23:59:59-23:00"])
def test_utc_overflow_is_undated(timestamp):
    assert spf.parse_price_checked_at(timestamp) is None
    assert spf.parse_price_checked_at(datetime.fromisoformat(timestamp)) is None


@pytest.mark.parametrize("verification", ["off", "empty", "timeout"])
def test_on_mode_drops_stale_before_limit_head_cut(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, verification: str
) -> None:
    import routes.agent_shop_gateway as gateway
    from services import live_offer_verification as live

    monkeypatch.setattr(live, "is_enabled", lambda: verification != "off")
    verify = AsyncMock(return_value={}, side_effect=TimeoutError() if verification == "timeout" else None)
    monkeypatch.setattr(live, "verify_offers", verify)

    now = datetime.now(timezone.utc)
    fresh_ts = (now - timedelta(days=1)).isoformat()
    stale_ts = (now - timedelta(days=10)).isoformat()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "on")

    # Stale offer is cheaper ($10 vs $50), so merit-first ranks it ahead of fresh.
    seeds = [
        _seed_row("s_stale_cheap", "cheapstale.example", price=10.0, last_crawled_at=stale_ts),
        _seed_row("s_fresh_pricey", "freshpricey.example", price=50.0, last_crawled_at=fresh_ts),
    ]

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return seeds
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=lim"))

    body = _invoke_offers_resolve(
        client,
        {"product": {"product_id": "prod_lim"}, "limit": 1, "market": "US", "tool": "*"},
    )

    assert [o["offer_id"] for o in body["offers"]] == [
        "of:external_seed:s_fresh_pricey:SKU_s_fresh_pricey"
    ]
    assert verify.await_count == int(verification != "off")


def test_on_mode_exempts_live_verified_offer_in_request(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import routes.agent_shop_gateway as gateway
    from services import live_offer_verification

    stale_ts = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "on")

    seeds = [
        _seed_row("s_verified", "verified.example", price=20.0, last_crawled_at=stale_ts),
        _seed_row("s_unverified", "unverified.example", price=22.0, last_crawled_at=stale_ts),
    ]

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return seeds
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    async def fake_verify(offers, **kwargs):
        return {}

    def fake_apply_verdicts(offers, verdicts):
        out = []
        for offer in offers:
            copy_offer = dict(offer)
            if offer["offer_id"].startswith("of:external_seed:s_verified:"):
                copy_offer["merchant_price_verified"] = True
            else:
                copy_offer["merchant_price_verified"] = False
            out.append(copy_offer)
        return out

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=lv"))
    monkeypatch.setattr(live_offer_verification, "is_enabled", lambda: True)
    monkeypatch.setattr(live_offer_verification, "verify_offers", fake_verify)
    monkeypatch.setattr(live_offer_verification, "apply_verdicts", fake_apply_verdicts)

    with caplog.at_level(logging.INFO, logger=spf.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": "prod_lv"}, "limit": 10, "market": "US", "tool": "*"},
        )

    assert [o["offer_id"] for o in body["offers"]] == [
        "of:external_seed:s_verified:SKU_s_verified"
    ]
    assert not any(k.startswith("_old_price_") for k in body["offers"][0])
    assert _parse_withhold_logs(caplog) == [
        {
            "event": "backend_offers_old_price_withhold",
            "mode": "on",
            "total_offers": 2,
            "kept_offers": 1,
            "withheld_stale": 1,
            "withheld_undated": 0,
        }
    ]


@pytest.mark.parametrize("schema_variant", ["missing_catalog_track", "missing_both"])
def test_catalog_missing_column_fallback_with_sqlite_errors(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    schema_variant: str,
) -> None:
    import routes.agent_shop_gateway as gateway

    stale_ts = (datetime.now(timezone.utc) - timedelta(days=12)).isoformat()
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    if schema_variant == "missing_catalog_track":
        conn.execute("CREATE TABLE catalog_offers (offer_id TEXT, price_checked_at TEXT)")
        conn.execute(
            "INSERT INTO catalog_offers VALUES (?, ?)", ("cat_sql_1", stale_ts)
        )
    else:
        conn.execute("CREATE TABLE catalog_offers (offer_id TEXT)")
        conn.execute("INSERT INTO catalog_offers VALUES (?)", ("cat_sql_1",))

    catalog_queries: List[str] = []
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "on")

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_offers" not in q and "JOIN catalog_offers" not in q:
            return []
        catalog_queries.append(q)
        # Validate referenced o.catalog_track / o.price_checked_at against real SQLite schema.
        cols = ["o.offer_id"]
        if "o.price_checked_at" in q:
            cols.append("o.price_checked_at")
        if "o.catalog_track" in q:
            cols.append("o.catalog_track")
        cur = conn.execute(f"SELECT {', '.join(cols)} FROM catalog_offers o")
        fetched = cur.fetchall()
        row = _catalog_row(
            fetched[0][0],
            "sqlite.example",
            is_first_party=False,
            price_checked_at=stale_ts if "o.price_checked_at" in q else None,
            include_catalog_track="o.catalog_track" in q,
        )
        return [row]

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=sq"))

    with caplog.at_level(logging.WARNING, logger=gateway.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": "prod_sq"}, "limit": 10, "market": "US", "tool": "*"},
        )

    assert "o.catalog_track" in catalog_queries[0]
    if schema_variant == "missing_catalog_track":
        # Retried with o.price_checked_at only, and still withheld the stale offer!
        assert len(catalog_queries) == 2
        assert "o.catalog_track" not in catalog_queries[1]
        assert "o.price_checked_at" in catalog_queries[1]
        assert body["offers"] == []
        assert body["resolution_mode"] == "not_servable"
    else:
        # Fell back to base query without falsely wiping catalog offers.
        assert len(catalog_queries) == 2
        assert "o.price_checked_at" not in catalog_queries[1]
        assert "o.catalog_track" not in catalog_queries[1]
        assert body["offers_count"] == 1
        assert not any(k.startswith("_old_price_") for k in body["offers"][0])
        warn_logs = _parse_withhold_logs(caplog, event="backend_offers_old_price_withhold_column_missing")
        assert warn_logs == [
            {
                "event": "backend_offers_old_price_withhold_column_missing",
                "mode": "on",
                "column": "price_checked_at",
            }
        ]
    conn.close()


def test_on_mode_exempts_connected_magento_referral(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    import routes.agent_shop_gateway as gateway
    from services import magento_catalog, magento_serving_offer

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setenv("BACKEND_OFFERS_OLD_PRICE_WITHHOLD", "on")

    scope = magento_catalog.MagentoScope(
        store_id="store_mag_1",
        store_url="https://mag.example",
        view="default",
        market="US",
        currency="USD",
        storage="durable",
        matching=True,
        live=False,
        discovery=True,
    )
    mag_pid = f"{scope.identity_prefix}-42"
    mag_row = {
        "merchant_id": "merch_mag_1",
        "platform": "magento",
        "platform_product_id": mag_pid,
        "product_data": {
            "id": mag_pid,
            "title": "Magento Serum",
            "currency": "USD",
            "price": 40.0,
            "inventory_quantity": 5,
            "online_store_url": "https://mag.example/products/serum",
            "merchant_name": "Magento Store",
            "platform_metadata": {
                "magento_store_id": "store_mag_1",
                "magento_entity_id": "42",
                "store_view_code": "default",
                "market": "US",
                "store_url": "https://mag.example",
                "canonical_url": "https://mag.example/products/serum",
            },
            "variants": [
                {"id": "mag_v1", "sku": "MAG-SKU-1", "price": 40.0, "inventory_quantity": 5}
            ],
        },
    }

    async def fake_fetch_all(query: str, values=None):
        if "FROM products_cache" in str(query):
            return [mag_row]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(magento_serving_offer, "serving_scope", AsyncMock(return_value=scope))
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=mag"))

    with caplog.at_level(logging.INFO, logger=spf.logger.name):
        body = _invoke_offers_resolve(
            client,
            {"product": {"product_id": mag_pid}, "limit": 10, "market": "US", "tool": "*"},
        )

    assert body["offers_count"] == 1
    assert body["offers"][0]["offer_id"] == f"of:catalog_offer:magento:merch_mag_1:{mag_pid}:mag_v1"
    assert not any(k.startswith("_old_price_") for k in body["offers"][0])
    assert _parse_withhold_logs(caplog) == [
        {
            "event": "backend_offers_old_price_withhold",
            "mode": "on",
            "total_offers": 1,
            "kept_offers": 1,
            "withheld_stale": 0,
            "withheld_undated": 0,
        }
    ]
