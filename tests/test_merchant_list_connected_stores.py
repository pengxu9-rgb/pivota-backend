"""GET /merchant/onboarding/all says which stores are connected, from merchant_stores.

The older `mcp_connected` flag on the account can miss a store, so the staff list showed "Not connected" beside a
connected store. The SQL runs on a real (SQLite) table here, so the status and key rules are the query's own.
"""
from __future__ import annotations

import sqlite3

import pytest

import routes.merchant_onboarding_routes as onb

STAFF = {"sub": "u-1", "role": "employee", "membership_type": "employee", "employee_id": "emp_1"}


class _Database:
    def __init__(self, stores, fail=False):
        self.fail, self.store_reads = fail, 0
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE merchant_stores (merchant_id TEXT, platform TEXT, status TEXT, api_key TEXT)")
        self.conn.executemany("INSERT INTO merchant_stores VALUES (?, ?, ?, ?)", stores)

    async def fetch_all(self, query, values=None):
        assert "merchant_stores" in query
        self.store_reads += 1
        if self.fail:
            raise RuntimeError("down")
        return self.conn.execute(query, values or {}).fetchall()

    async def fetch_one(self, query, values=None):
        if "products_cache" in query:
            return {"count": 0, "last_synced": None, "expired_count": 0}
        return None


@pytest.fixture
def listed(monkeypatch):
    class _Readiness:
        def model_dump(self):
            return {}

    async def _readiness(merchant_id):
        return _Readiness()

    async def _all(status=None, include_deleted=False):
        return [
            {"merchant_id": mid, "business_name": mid, "status": "approved", "created_at": None,
             "mcp_connected": mid == "flag_only", "mcp_platform": "wix" if mid == "flag_only" else None}
            for mid in ("two", "flag_only", "none")
        ]

    monkeypatch.setattr(onb, "build_readiness_summary", _readiness)
    monkeypatch.setattr(onb, "get_all_merchant_onboardings", _all)

    async def run(stores, fail=False):
        db = _Database(stores, fail)
        monkeypatch.setattr(onb, "database", db)
        body = await onb.list_all_onboardings(current_user=STAFF)
        assert db.store_reads == 1, "one read for the whole list, not one per merchant"
        return body, {m["merchant_id"]: m for m in body["merchants"]}

    return run


async def test_each_connected_store_is_listed_whatever_the_account_flag_says(listed):
    _, rows = await listed([("two", "Shopify", "active", "k"), ("two", "wix", " Connected ", "k"),
                            ("somebody_else", "wix", "active", "k")])
    assert rows["two"]["connected_store_platforms"] == ["shopify", "wix"]
    assert rows["two"]["mcp_connected"] is False
    assert rows["flag_only"]["connected_store_platforms"] == [] and rows["flag_only"]["mcp_connected"] is True
    assert rows["none"]["connected_store_platforms"] == []


@pytest.mark.parametrize("status,key", [
    ("deleted", "k"), ("disconnected", "k"), ("inactive", "k"), ("error", "k"), (None, "k"), ("active", ""), ("active", None),
])
async def test_a_store_that_is_not_live_or_has_no_key_is_not_connected(listed, status, key):
    _, rows = await listed([("two", "shopify", status, key)])
    assert rows["two"]["connected_store_platforms"] == []


async def test_a_failed_store_read_is_null_not_empty_and_keeps_the_list(listed):
    body, rows = await listed([], fail=True)
    assert body["count"] == 3 and "note" not in body
    assert {m["connected_store_platforms"] for m in rows.values()} == {None}
