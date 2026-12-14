"""The review read and Pay tap on real Postgres, over migration 316 as its kit applies it: the parent lookup, the
unscoped rail read held to its owner, and the owner-scoped tap write, then the real sender."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import asyncio
import httpx
import pytest
from fastapi import FastAPI

from tests.test_shop_pay_rail_ledger_postgres import _IS_PG, db  # noqa: F401 - db is the fixture
from tests.test_shop_pay_rail_worker import AGENT, BUYER_TOKEN, OWNER, STORE, STREET, FakeStore, _key_ring

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")
KEY = "k" * 40


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    import db.agent_purchase_ledger as purchases
    from routes import agent_internal_shop_pay_checkout as routes
    from services.payment_orchestration import purchase_consent, router
    from services.payment_orchestration import shop_pay_complete as store
    from services.payment_orchestration import shop_pay_login as login

    monkeypatch.setenv(routes.ROUTES_ENABLED_ENV, "on")
    monkeypatch.setenv(routes.INTERNAL_KEY_ENV, KEY)
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "on")
    monkeypatch.setenv(store.SENDER_ENABLED_ENV, "on")
    monkeypatch.setenv(store.MAX_TOTAL_ENV, "USD:10000")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_ENABLED_ENV, "on")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
    monkeypatch.setattr(store, "_resolve_public", lambda host: asyncio.sleep(0, result=["192.0.2.10"]))
    monkeypatch.setattr(purchase_consent, "config", lambda: SimpleNamespace(terms_version="terms-pg"))


async def test_review_and_tap_on_postgres(db, monkeypatch):  # noqa: F811
    import db.shop_pay_rail_ledger as ledger
    from db.database import database
    from routes import agent_internal_shop_pay_checkout as routes
    from services.payment_orchestration import shop_pay_complete as store
    from services.payment_orchestration import shop_pay_login as login
    from services.payment_orchestration import shop_pay_rail_worker as worker

    shop = FakeStore()
    real = httpx.AsyncClient
    monkeypatch.setattr(store, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real(transport=httpx.MockTransport(shop.handler), **{k: v for k, v in kw.items() if not (k == "transport" and type(v).__name__ == "_PinnedTransport")})))
    row = await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                                       checkout_url=f"https://{STORE}/cart/4242:1", market="US", currency="USD",
                                       our_price_minor=1999)
    parent = "pp_" + row["id"][3:]
    await database.execute(
        "INSERT INTO public.agent_purchases (id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash,"
        " routing_plan, created_at) VALUES (:id, 'shop_pay', 'ucp_complete', :rid, :agent, :owner,"
        " CAST('{}' AS JSONB), now())", {"id": parent, "rid": row["id"], "agent": AGENT, "owner": OWNER})
    await worker.run_tick("sp-pg-routes")
    sealed = login.token_cipher().encrypt(BUYER_TOKEN, aad=login.token_aad(row["id"], AGENT, OWNER))
    assert await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed,
                                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    await worker.run_tick("sp-pg-routes")
    assert await worker.run_tick("sp-pg-routes") == {"awaiting_pay": 1}
    app = FastAPI()
    assert routes.mount(app)
    headers = {"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT}
    async with real(transport=httpx.ASGITransport(app=app), base_url="http://backend") as client:
        review = (await client.get(f"/agent/internal/commerce/purchases/{parent}/shop-pay/review",
                                   headers=headers)).json()
        assert review["ship_to"]["street_address"] == STREET and review["total_minor"] == 2599
        tap = {k: review[k] for k in ("total_minor", "currency", "checkout_fingerprint", "terms_version")}
        tap["instrument_label"] = review["pay_with"]
        paid = await client.post(f"/agent/internal/commerce/purchases/{parent}/shop-pay/pay", headers=headers,
                                 content=__import__("json").dumps(tap).encode())
    assert paid.status_code == 202
    assert await worker.run_tick("sp-pg-routes") == {"completed": 1}
    assert shop.tools().count("complete_checkout") == 1
