"""routes/agent_internal_shop_pay_checkout: the buyer page's review read and Pay tap (ADR-036, S1 PR 4b), on SQLite.

The purchase is walked to `awaiting_pay` by the rail's real worker against the fake store of
tests/test_shop_pay_rail_worker.py; the review then reads that store live, and the tap is checked by the real sender.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import db.shop_pay_rail_ledger as ledger  # noqa: E402
from routes import agent_internal_shop_pay_checkout as routes  # noqa: E402
from services.payment_orchestration import purchase_consent, router  # noqa: E402
from services.payment_orchestration import shop_pay_complete as store  # noqa: E402
from services.payment_orchestration import shop_pay_login as login  # noqa: E402
from services.payment_orchestration import shop_pay_rail_worker as worker  # noqa: E402
from tests.test_shop_pay_rail_worker import (  # noqa: E402
    AGENT, BUYER_TOKEN, CHECKOUT_ID, OWNER, STORE, STREET, FakeStore, _key_ring, checkout,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm")

KEY = "k" * 40
TERMS = "terms-2026-12"
OTHER_AGENT = "agent_shoppay_routes_other"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(routes.ROUTES_ENABLED_ENV, "on")
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, KEY)
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "on")
    monkeypatch.setenv(store.SENDER_ENABLED_ENV, "on")
    monkeypatch.setenv(store.MAX_TOTAL_ENV, "USD:10000")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_ENABLED_ENV, "on")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
    monkeypatch.delenv(router.SHOP_PAY_RAIL_MARKETS_ENV, raising=False)
    monkeypatch.delenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, raising=False)
    monkeypatch.setattr(store, "_resolve_public", lambda host: asyncio.sleep(0, result=["192.0.2.10"]))
    monkeypatch.setattr(purchase_consent, "config", lambda: SimpleNamespace(terms_version=TERMS))


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in ("shop_pay_purchases", "shop_pay_rail_worker_heartbeat", "shop_pay_rail_stops"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    await purchases.ensure_agent_purchase_schema()
    await database.execute("DELETE FROM agent_purchases WHERE agent_id IN (:a, :b)", {"a": AGENT, "b": OTHER_AGENT})
    yield


@pytest.fixture
def fake(monkeypatch):
    shop = FakeStore()
    real = httpx.AsyncClient
    monkeypatch.setattr(store, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real(transport=httpx.MockTransport(shop.handler), **{k: v for k, v in kw.items() if not (k == "transport" and type(v).__name__ == "_PinnedTransport")})))
    return shop


async def _tick():
    return await worker.run_tick("sp-route-test-1")


async def _awaiting_pay():
    from datetime import datetime, timedelta, timezone

    row = await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                                       checkout_url=f"https://{STORE}/cart/4242:1", market="US", currency="USD",
                                       our_price_minor=1999, product_name="Test Serum", variant_title="30 ml")
    parent = purchases.new_purchase_id()
    await database.execute(
        "INSERT INTO agent_purchases (id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash,"
        " routing_plan, created_at) VALUES (:id, 'shop_pay', 'ucp_complete', :rid, :agent, :owner, '{}',"
        " CURRENT_TIMESTAMP)", {"id": parent, "rid": row["id"], "agent": AGENT, "owner": OWNER})
    await _tick()
    sealed = login.token_cipher().encrypt(BUYER_TOKEN, aad=login.token_aad(row["id"], AGENT, OWNER))
    assert await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed,
                                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    await _tick()
    assert await _tick() == {"awaiting_pay": 1}
    return row["id"], parent


def _app():
    app = FastAPI()
    assert routes.mount(app)
    return app


async def _call(method, path, *, key=KEY, agent=AGENT, body=None, raw=None):
    headers = {"X-Internal-Key": key} if key is not None else {}
    if agent is not None:
        headers["X-Agenpas-Agent-Id"] = agent
    content = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://backend") as client:
        return await client.request(method, path, headers=headers, content=content)


def _review(pid, **kw):
    return _call("GET", f"/agent/internal/commerce/purchases/{pid}/shop-pay/review", **kw)


def _pay(pid, body, **kw):
    return _call("POST", f"/agent/internal/commerce/purchases/{pid}/shop-pay/pay", body=body, **kw)


def _tap_from(review):
    return {k: review[k] for k in ("total_minor", "currency", "checkout_fingerprint", "terms_version")} | {
        "instrument_label": review["pay_with"]}


async def test_review_then_tap_then_the_sender_completes(fake, caplog):
    caplog.set_level(logging.DEBUG)
    sp, parent = await _awaiting_pay()
    answer = await _review(parent)
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    review = answer.json()
    assert review["purchase_id"] == parent and review["store_domain"] == STORE
    assert (review["total_minor"], review["subtotal_minor"], review["shipping_minor"], review["tax_minor"]) == (
        2599, 1999, 500, 100)
    assert review["currency"] == "USD" and review["pay_with"] == "Shop Pay · Visa •••• 4242"
    assert review["ship_to"]["street_address"] == STREET and review["ship_to"]["address_country"] == "US"
    assert review["item"] == {"name": "Test Serum", "variant": "30 ml", "quantity": 1}
    assert review["terms_version"] == TERMS and review["pay_by"]
    assert BUYER_TOKEN not in answer.text
    row = await ledger.get_purchase_internal(sp)
    assert STREET not in json.dumps(row, default=str)  # read through, never stored
    assert fake.calls[-1]["tool"] == "get_checkout"
    assert fake.calls[-1]["headers"]["authorization"] == f"Bearer {BUYER_TOKEN}"

    paid = await _pay(sp, _tap_from(review))  # the sp_ id works as the pp_ id does
    assert paid.status_code == 202 and paid.json() == {"purchase_id": parent, "accepted": True}
    row = await ledger.get_purchase_internal(sp)
    assert row["pay_checkout_fingerprint"] == review["checkout_fingerprint"] and row["pay_terms_version"] == TERMS
    assert "complete_checkout" not in fake.tools()  # the tap itself sends nothing
    assert await _tick() == {"completed": 1}
    assert fake.tools().count("complete_checkout") == 1
    assert STREET not in caplog.text and BUYER_TOKEN not in caplog.text


async def test_a_tap_on_a_stale_review_is_not_completed(fake):
    sp, parent = await _awaiting_pay()
    review = (await _review(parent)).json()
    fake.answers["get_checkout"] = checkout(totals=[{"type": "total", "amount": 2799}])
    assert (await _pay(parent, _tap_from(review))).status_code == 202
    assert await _tick() == {"checkout_changed": 1}
    assert "complete_checkout" not in fake.tools()
    assert (await _review(parent)).json()["total_minor"] == 2799  # the page re-reads and shows the new total


async def test_another_agent_or_no_purchase_is_the_same_404(fake):
    sp, parent = await _awaiting_pay()
    for pid, agent in ((parent, OTHER_AGENT), (sp, OTHER_AGENT), ("pp_" + "0" * 24, AGENT)):
        assert (await _review(pid, agent=agent)).json() == {"error": "purchase_not_found"}
        assert (await _pay(pid, {"x": 1}, agent=agent)).status_code == 404
    assert (await _review(parent, agent=None)).json() == {"error": "agent_id_required"}


async def test_a_row_held_to_its_owner(fake):
    sp, parent = await _awaiting_pay()
    await database.execute("UPDATE agent_purchases SET agent_user_ref_hash = :o WHERE id = :id",
                           {"o": "d" * 64, "id": parent})
    assert (await _review(parent)).status_code == 404


async def test_the_key_and_the_dial(fake, monkeypatch):
    sp, parent = await _awaiting_pay()
    assert (await _review(parent, key=None)).status_code == 401
    assert (await _review(parent, key="x" * 40)).status_code == 401
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, "short")
    assert (await _review(parent, key="short")).status_code == 503
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, KEY)
    app = _app()
    monkeypatch.delenv(routes.ROUTES_ENABLED_ENV)
    assert not routes.mount(FastAPI())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b") as client:
        off = await client.get(f"/agent/internal/commerce/purchases/{parent}/shop-pay/review",
                               headers={"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT})
    assert off.status_code == 404 and fake.tools().count("get_checkout") == 0


async def test_review_closed_outside_awaiting_pay_or_without_a_token(fake):
    sp, parent = await _awaiting_pay()
    await database.execute("UPDATE shop_pay_purchases SET buyer_token_expires_at = '2000-01-01 00:00:00'")
    assert (await _review(parent)).json() == {"error": "review_closed"}
    await database.execute("UPDATE shop_pay_purchases SET state = 'building_checkout'")
    assert (await _review(parent)).json() == {"error": "review_closed"}
    assert fake.tools().count("get_checkout") == 0


@pytest.mark.parametrize("answer, code, status", [
    (httpx.ReadTimeout("slow"), "review_unavailable", 503),
    (checkout(id="gid://shopify/Checkout/other"), "checkout_changed", 409),
    (checkout(status="incomplete"), "checkout_changed", 409),
    (checkout(currency="CAD"), "checkout_changed", 409),
])
async def test_a_review_the_store_will_not_back_is_refused(fake, answer, code, status):
    sp, parent = await _awaiting_pay()
    fake.answers["get_checkout"] = answer
    got = await _review(parent)
    assert (got.status_code, got.json()) == (status, {"error": code})


@pytest.mark.parametrize("mutate", [
    lambda b: b | {"extra": 1},
    lambda b: {k: v for k, v in b.items() if k != "terms_version"},
    lambda b: b | {"total_minor": "2599"},
    lambda b: b | {"total_minor": True},
    lambda b: b | {"terms_version": "terms-old"},
    lambda b: b | {"checkout_fingerprint": "nothex"},
    lambda b: b | {"instrument_label": "<b>x</b>"},
    lambda b: b | {"currency": "usd"},
    lambda b: b | {"total_minor": 0},
])
async def test_a_tap_that_is_not_exactly_a_tap_is_refused(fake, mutate):
    sp, parent = await _awaiting_pay()
    review = (await _review(parent)).json()
    got = await _pay(parent, mutate(_tap_from(review)))
    assert (got.status_code, got.json()) == (400, {"error": "pay_invalid"})
    assert (await ledger.get_purchase_internal(sp))["pay_confirmed_at"] is None


async def test_a_parent_on_another_rail_is_not_found(fake):
    sp, parent = await _awaiting_pay()
    await database.execute("UPDATE agent_purchases SET rail = 'reap' WHERE id = :id", {"id": parent})
    assert (await _review(parent)).json() == {"error": "purchase_not_found"}


async def test_a_tap_body_over_two_kilobytes_or_not_json_is_refused(fake):
    sp, parent = await _awaiting_pay()
    review = (await _review(parent)).json()
    padded = json.dumps(_tap_from(review), indent=400).encode()
    assert len(padded) > 2048 and json.loads(padded) == _tap_from(review)
    for raw in (padded, b"not json", b"[]"):
        got = await _call("POST", f"/agent/internal/commerce/purchases/{parent}/shop-pay/pay", raw=raw)
        assert got.json() == {"error": "pay_invalid"}
    assert (await ledger.get_purchase_internal(sp))["pay_confirmed_at"] is None


async def test_a_tap_after_the_complete_began_is_closed(fake):
    sp, parent = await _awaiting_pay()
    review = (await _review(parent)).json()
    assert (await _pay(parent, _tap_from(review))).status_code == 202
    fake.answers["complete_checkout"] = httpx.ReadTimeout("slow")
    assert await _tick() == {"complete_outcome_unknown": 1}
    again = await _pay(parent, _tap_from(review))
    assert (again.status_code, again.json()) == (409, {"error": "pay_closed"})
    assert (await _review(parent)).json() == {"error": "review_closed"}


def _promo_store():
    from datetime import datetime, timedelta, timezone

    payload = checkout()
    payload["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    payload["totals"] = [{"type": name, "amount": amount} for name, amount in (
        ("subtotal", 1999), ("items_discount", -200), ("fulfillment", 500), ("discount", -500),
        ("tax", 100), ("total", 1899))]
    payload["discounts"] = {"codes": ["opaque-code"], "applied": [
        {"title": "Private voucher", "code": "opaque-code", "amount": 200,
         "allocations": [{"path": "$.line_items[0]", "amount": 200}]},
        {"title": "Shipping", "automatic": True, "amount": 500,
         "allocations": [{"path": '$.totals[?@.type == "fulfillment"]', "amount": 500}]}]}
    payload["fulfillment"]["methods"][0].update(id="ship", line_item_ids=["line-1"])
    payload["fulfillment"]["methods"][0]["groups"] = [
        {"id": "box", "line_item_ids": ["line-1"], "selected_option_id": "ground",
         "options": [{"id": service, "totals": [{"type": "total", "amount": 0}]}
                     for service in ("ground", "other")]}]
    return payload


@pytest.mark.parametrize("pause", ["incomplete", "timeout", 429, 503])
async def test_unchanged_itemized_tap_survives_a_transient_read(fake, monkeypatch, pause):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED", "1")
    sp, parent = await _awaiting_pay()
    doc = _promo_store()
    fake.answers["get_checkout"] = doc
    review = (await _review(parent)).json()
    assert (await _pay(sp, _tap_from(review))).status_code == 202
    tapped = await ledger.get_purchase_internal(sp)
    if pause == "incomplete":
        doc["status"] = "incomplete"
        expected = "checkout_not_ready"
    elif pause == "timeout":
        fake.answers["get_checkout"] = httpx.ReadTimeout("temporary")
        expected = "pre_complete_read_unreachable"
    else:
        fake.answers["get_checkout"] = httpx.Response(pause, stream=httpx.ByteStream(b""))
        expected = f"pre_complete_read_http_{pause}"
    assert await _tick() == {expected: 1}
    waiting = await ledger.get_purchase_internal(sp)
    assert waiting["pay_confirmed_at"] == tapped["pay_confirmed_at"]
    assert waiting["pay_checkout_fingerprint"] == review["checkout_fingerprint"]
    assert waiting["complete_started_at"] is None and "complete_checkout" not in fake.tools()
    # An independent ready read of the same terms can have a new session deadline.
    fake.answers["get_checkout"] = doc
    doc["status"] = "ready_for_complete"
    doc["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat()
    fake.answers["complete_checkout"] = {**doc, "status": "completed", "order": {"id": "gid://shopify/Order/9"}}
    await database.execute("UPDATE shop_pay_purchases SET next_poll_at = '2000-01-01 00:00:00' WHERE id = :id",
                           {"id": sp})
    assert await _tick() == {"completed": 1}
    assert fake.tools().count("get_checkout") == 3 and fake.tools().count("complete_checkout") == 1


async def test_itemized_duplicate_tap_and_lost_submit_response_never_send_twice(fake, monkeypatch):
    monkeypatch.setenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED", "1")
    sp, parent = await _awaiting_pay()
    doc = _promo_store()
    fake.answers["get_checkout"] = doc
    tap = _tap_from((await _review(parent)).json())
    assert (await _pay(parent, tap)).status_code == 202
    assert (await _pay(sp, tap)).status_code == 202
    fake.answers["complete_checkout"] = httpx.ReadTimeout("lost reply")
    assert await _tick() == {"complete_outcome_unknown": 1}
    assert (await _pay(parent, tap)).status_code == 409
    assert (await ledger.get_purchase_internal(sp))["complete_started_at"] is not None
    # A rollback and a delayed store result cannot turn reconciliation into a new submission.
    monkeypatch.delenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED")
    fake.answers["get_checkout"] = {**doc, "status": "completed", "order": {"id": "gid://shopify/Order/9"}}
    await database.execute("UPDATE shop_pay_purchases SET next_poll_at = '2000-01-01 00:00:00' WHERE id = :id",
                           {"id": sp})
    assert await _tick() == {"completed": 1}
    assert fake.tools()[-1] == "get_checkout" and fake.tools().count("complete_checkout") == 1


@pytest.mark.parametrize("cutoff", ["buyer", "session", "offer"])
async def test_itemized_journal_uses_the_earliest_deadline(fake, monkeypatch, cutoff):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED", "1")
    sp, parent = await _awaiting_pay()
    doc = _promo_store()
    fake.answers["get_checkout"] = doc
    soon = (datetime.now(timezone.utc) + timedelta(seconds=60)).replace(microsecond=0)
    if cutoff == "buyer":
        await database.execute("UPDATE shop_pay_purchases SET buyer_action_expires_at=:until WHERE id=:id",
                               {"until": soon.strftime("%Y-%m-%d %H:%M:%S"), "id": sp})
    if cutoff == "offer":
        doc["discounts"]["applied"][0]["expires_at"] = soon.isoformat()
    review = (await _review(parent)).json()
    if cutoff != "session":
        assert review["pay_by"] == soon.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (await _pay(sp, _tap_from(review))).status_code == 202
    if cutoff == "session":
        doc["expires_at"] = soon.isoformat()
    calls = []

    async def observe_deadline(*args, **kwargs):
        calls.append(kwargs.get("offer_expires_at"))
        return None

    monkeypatch.setattr(ledger, "begin_complete_as_holder", observe_deadline)
    assert await _tick() == {"journal_not_written": 1}
    assert calls == [soon] and "complete_checkout" not in fake.tools()


@pytest.mark.parametrize("deadline", [None, "2000-01-01 00:00:00"])
async def test_itemized_review_requires_a_live_buyer_deadline(fake, monkeypatch, deadline):
    monkeypatch.setenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED", "1")
    sp, parent = await _awaiting_pay()
    fake.answers["get_checkout"] = _promo_store()
    await database.execute("UPDATE shop_pay_purchases SET buyer_action_expires_at=:until WHERE id=:id",
                           {"until": deadline, "id": sp})
    assert (await _review(parent)).json() == {"error": "checkout_changed"}


@pytest.mark.parametrize("mutation", ["service", "substitute", "drop", "expire", "rollback", "unreadable", "gone", "same",
                                      "tax_up", "tax_down", "shipping_for_tax", "item_discount_for_shipping",
                                      "changed_while_incomplete", "instrument_while_incomplete", "offer_window"])
async def test_promotions_rechecked_on_the_actual_pre_submit_read(fake, monkeypatch, mutation):
    monkeypatch.setenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED", "1")
    sp, parent = await _awaiting_pay()
    doc = _promo_store()
    fake.answers["get_checkout"] = doc
    response = await _review(parent)
    assert response.status_code == 200, response.text
    review = response.json()
    expected = json.loads((Path(__file__).parents[1] / "contracts/agenpaz-promotion-checkout-v1.json").read_text())
    assert review["promotion_breakdown"] == expected
    assert review["pay_by"] == doc["expires_at"][:19] + "Z"
    assert "opaque-code" not in response.text and "Private voucher" not in response.text
    assert (await _pay(sp, _tap_from(review))).status_code == 202
    if mutation in ("service", "changed_while_incomplete"):
        doc["fulfillment"]["methods"][0]["groups"][0]["selected_option_id"] = "other"
        if mutation == "changed_while_incomplete":
            doc["status"] = "incomplete"
    elif mutation == "instrument_while_incomplete":
        doc["status"] = "incomplete"
        doc["payment"]["instruments"][0]["id"] = "spw_instr_other"
    elif mutation == "offer_window":
        doc["discounts"]["applied"][0]["expires_at"] = doc["expires_at"]
    elif mutation == "substitute":
        doc["discounts"]["applied"][0]["code"] = "other"
        doc["discounts"]["codes"] = ["other"]
    elif mutation in ("tax_up", "tax_down", "shipping_for_tax", "item_discount_for_shipping"):
        # Valid quotes below the cap. The last two preserve the exact delivered total.
        totals = {t["type"]: t for t in doc["totals"]}
        if mutation in ("tax_up", "tax_down"):
            delta = 1 if mutation == "tax_up" else -1
            totals["tax"]["amount"] += delta
            totals["total"]["amount"] += delta
        else:
            selected = doc["fulfillment"]["methods"][0]["groups"][0]["options"][0]
            selected["totals"][0]["amount"] = 1
            if mutation == "shipping_for_tax":
                totals["fulfillment"]["amount"] += 1
                totals["tax"]["amount"] -= 1
            else:
                for field, entry, delta in zip(("items_discount", "discount"), doc["discounts"]["applied"], (1, -1)):
                    totals[field]["amount"] -= delta
                    entry["amount"] += delta
                    entry["allocations"][0]["amount"] += delta
        row = await ledger.get_purchase_internal(sp)
        assert store.payable_refusal(store.read_checkout(doc, row=row), row) is None
    elif mutation == "drop":
        fake.answers["get_checkout"] = checkout()
    elif mutation == "expire":
        doc["expires_at"] = "2000-01-01T00:00:00Z"
    elif mutation == "gone":
        fake.answers["get_checkout"] = httpx.Response(410, stream=httpx.ByteStream(b""))
    elif mutation == "unreadable":
        fake.answers["get_checkout"] = {"jsonrpc": "2.0", "result": {"structuredContent": {"ucp": {"status": "error"}}}}
    elif mutation == "rollback":
        monkeypatch.delenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED")
    else:
        fake.answers["complete_checkout"] = {**doc, "status": "completed", "order": {"id": "gid://shopify/Order/9"}}
        await _tick()
        assert fake.tools().count("complete_checkout") == 1
        return
    code = {"unreadable": "pre_complete_read_unreadable", "gone": "pre_complete_read_http_410"}.get(
        mutation, "checkout_changed")
    assert await _tick() == {code: 1}
    assert "complete_checkout" not in fake.tools()
    row = await ledger.get_purchase_internal(sp)
    assert row["pay_confirmed_at"] is None and row["complete_started_at"] is None
    # A later observation returning the original offer must never revive the old approval.
    fake.answers["get_checkout"] = _promo_store()
    await database.execute("UPDATE shop_pay_purchases SET next_poll_at = '2000-01-01 00:00:00' WHERE id = :id",
                           {"id": sp})
    assert await _tick() == {"waiting": 1}
    assert "complete_checkout" not in fake.tools()


@pytest.mark.parametrize("mutation", ["line", "allocation", "quantity", "expiry", "discount_sign",
                                      "shipping", "service", "message", "cap", "total", "currency", "duplicate"])
async def test_incomplete_or_ambiguous_promotion_cannot_be_approved(fake, monkeypatch, mutation):
    monkeypatch.setenv("AGENPAZ_PROMOTION_CHECKOUT_ENABLED", "1")
    _, parent = await _awaiting_pay()
    doc = _promo_store()
    if mutation == "line":
        doc["line_items"][0]["item"]["price"] = 1799
    elif mutation == "allocation":
        doc["discounts"]["applied"][1]["allocations"][0]["amount"] = 499
    elif mutation == "quantity":
        doc["line_items"][0]["quantity"] = 2
    elif mutation == "expiry":
        del doc["expires_at"]
    elif mutation == "discount_sign":
        doc["totals"][1]["amount"] = 200
    elif mutation == "shipping":
        doc["totals"].pop(2)
    elif mutation == "service":
        del doc["fulfillment"]["methods"][0]["groups"][0]["selected_option_id"]
    elif mutation == "message":
        doc["messages"] = [{"type": "warning", "code": "shipping_estimated"}]
    elif mutation == "cap":
        monkeypatch.setenv(store.MAX_TOTAL_ENV, "USD:2000")
    elif mutation == "total":
        doc["totals"][-1]["amount"] += 1
    elif mutation == "currency":
        doc["currency"] = "CAD"
    else:
        doc["totals"].append(doc["totals"][1])
    fake.answers["get_checkout"] = doc
    assert (await _review(parent)).json() == {"error": "checkout_changed"}
    assert "complete_checkout" not in fake.tools()
