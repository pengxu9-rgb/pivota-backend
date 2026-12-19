"""Verify both real GET surfaces and their separation from list and event projections."""
import pytest

from db.database import database, IS_POSTGRES
from services.payment_orchestration import order_tracking, purchase_view
from tests.test_agent_internal_commerce_purchases import (  # noqa: F401
    AGENT, INTERNAL, PUBLIC, OTHER_AGENT, USER_REF, hash_agent_user_ref, purchases,
    _a2a, _db, _env, _get, _headers, _mounted, _no_network, _public, _reap,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="app integration on SQLite")
URL = "https://orders.merchant.example/status?key=private-value"


@pytest.mark.parametrize("reference", ["1048", None])
@pytest.mark.parametrize("url,link", [
    (URL, True), ("https://merchant.example.evil.test/1", False), ("https://merchant.example:444/1", False),
    ("https://foo..merchant.example/status", False), ("https://.merchant.example/status", False), ("https://merchant.example:/status", False),
    ("https://merchant.example/%ZZ", False), ("https://[invalid", False), ("https://bad.example\\x.merchant.example/status", False), (None, False),
])
async def test_private_destination_and_receipt_only(monkeypatch, url, link, reference):
    monkeypatch.setenv("AGENPAZ_ORDER_TRACKING_ENABLED", "1")
    ap = await _a2a(state="completed")
    await database.execute("""UPDATE a2a_rail_purchases SET merchant_order_id=:ref,
        merchant_order_status_url=:url, terminal_at=CURRENT_TIMESTAMP, final_total_minor=4650
        WHERE id=:ap""", {"url": url, "ap": ap, "ref": reference})
    owner = hash_agent_user_ref(USER_REF)
    parent = await purchases.get_by_rail_id_for_owner("a2a", ap, AGENT, owner)
    original, _ = await purchase_view.unified_purchase(parent, agent_id=AGENT, agent_user_ref_hash=owner)
    pp = parent["id"]
    assert "tracking" not in original
    response = await _public(f"{PUBLIC}/{pp}")
    internal = await _get(f"{INTERNAL}/{pp}", headers=_headers())
    for r in (response, internal):
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        assert r.json()["poll_after_seconds"] is None and r.json()["state"] == "completed"
    assert "tracking" not in internal.json() and "tracking" not in internal.json()["detail"]
    assert response.json()["tracking"] == {"order_state": "placed", "packages": [],
        "coverage": "store_link" if link else "receipt_only", "delivery_summary": "unknown"}
    assert internal.json()["detail"].get("merchant_order_status_url") == (url if link else None)
    assert "private-value" not in response.text and "merchant_order_status_url" not in response.text
    history = await _public(PUBLIC)
    assert "tracking" not in history.json()["purchases"][0]
    assert "merchant_order_status_url" not in history.text
    assert (await _get(f"{INTERNAL}/{pp}", headers=_headers(agent=OTHER_AGENT))).status_code == 404
    monkeypatch.delenv("AGENPAZ_ORDER_TRACKING_ENABLED")
    off = await _public(f"{PUBLIC}/{ap}")
    assert "tracking" not in off.json() and "merchant_order_status_url" not in off.text


async def test_old_event_loses_bearer_url_without_mutation():
    from services.payment_orchestration import purchase_consent
    payload = {"rail": "a2a", "state": "completed", "merchant_order_status_url": URL,
               "detail": {"state": "completed", "merchant_order_status_url": URL}}
    safe = await purchase_consent.gate_stored_payload(payload, agent_id=AGENT)
    assert "private-value" not in str(safe)
    assert payload["detail"]["merchant_order_status_url"] == URL


async def test_unrelated_rails_attempts_and_hold(monkeypatch):
    monkeypatch.setenv("AGENPAZ_ORDER_TRACKING_ENABLED", "1")
    for rid in (await _a2a(), await _reap(state="completed")):
        r = await _public(f"{PUBLIC}/{rid}")
        assert r.status_code == 200 and "tracking" not in r.json()
    body = dict(rail="a2a", state="completed", rail_state="completed", detail=dict(state="completed"))
    for pause in ({"buyer_step": {}}, {"retry_allowed": False}, {"reconciliation_required": True}, {"next_action": {"kind": "card_choice"}}):
        assert "tracking" not in (await order_tracking.with_tracking({**body, **pause}))


async def test_optional_store_failure_cannot_erase_receipt(monkeypatch):
    from db import agenpaz_shipments
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AGENPAZ_ORDER_TRACKING_ENABLED", "1")
    monkeypatch.setenv("AGENPAZ_SHIPMENT_READ_ENABLED", "1")
    read = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(agenpaz_shipments, "read_summary", read)
    ap = await _a2a(state="completed")
    assert (await _public(f"{PUBLIC}/{ap}")).json()["tracking"]["coverage"] == "receipt_only"
    read.assert_not_called()  # flags alone cannot enable a fixture source
    monkeypatch.setattr(order_tracking, "APPROVED_SOURCES", frozenset({"fixture"}))
    parent = await purchases.get_by_rail_id_for_owner("a2a", ap, AGENT, hash_agent_user_ref(USER_REF))
    internal = await _get(f"{INTERNAL}/{parent['id']}", headers=_headers())
    assert internal.status_code == 200 and "tracking" not in internal.json()
    read.assert_not_called()  # A reopened receipt cannot fetch shipment data, even when enabled.
    result = await _public(f"{PUBLIC}/{ap}")
    read.assert_awaited_once()
    assert result.status_code == 200 and result.json()["tracking"]["delivery_summary"] == "unknown"
