"""The Shop sign-in's one write (db/shop_pay_rail_ledger.record_buyer_token) and the whole chain, on real Postgres,
over migration 316 as its kit applies it (the `db` fixture of tests/test_shop_pay_rail_ledger_postgres.py).

What only Postgres shows: the timestamptz CAST and the clock in the write's WHERE, the token CHECK and the guard
trigger letting the write through and refusing what they refuse, and an ending clearing the sealed token.

    DATABASE_URL=postgresql://postgres@localhost:5432/shoppay_test_dialect_check \\
        python -m pytest tests/test_shop_pay_login_postgres.py
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.test_shop_pay_rail_ledger_postgres import _IS_PG, DATABASE_URL, db  # noqa: F401 - db is the fixture
from tests.test_shop_pay_login import (
    BUYER_TOKEN, ROUTE_KEY, SECRET, STATE_KEY, STORE, FakeShop, _key_ring,
)

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

AGENT, OWNER = "agent_shoppay_login_pg", "e" * 64


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from services.payment_orchestration import shop_pay_login as login

    monkeypatch.setenv(login.LOGIN_ENABLED_ENV, "on")
    monkeypatch.setenv(login.CLIENT_ID_ENV, "shop-client-test")
    monkeypatch.setenv(login.CLIENT_SECRET_ENV, SECRET)
    monkeypatch.setenv(login.REDIRECT_URI_ENV, "https://agenpas.example/agenpas/oauth/shop/callback")
    monkeypatch.setenv(login.STATE_KEY_ENV, STATE_KEY)
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.setenv("SHOP_PAY_LOGIN_INTERNAL_KEY", ROUTE_KEY)
    monkeypatch.setattr(login, "resolves_only_public", lambda host: True)
    login._shop_metadata_cache.clear()
    yield
    login._shop_metadata_cache.clear()


async def _waiting():
    import db.shop_pay_rail_ledger as ledger
    from db.database import database

    row = await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                                       checkout_url=f"https://{STORE}/cart/1:1", market="US", currency="USD",
                                       our_price_minor=4650)
    assert [r for r in await ledger.claim_due_purchases("w1") if r["id"] == row["id"]]
    row = await ledger.transition_as_holder(row["id"], "w1", from_states=["opened"], to_state="awaiting_shop_login",
                                            buyer_action_kind="wallet_sign_in")
    await ledger.release_claim(row["id"], "w1")
    await database.execute(
        "INSERT INTO public.agent_purchases (id, rail, executor, rail_purchase_id, agent_id, agent_user_ref_hash,"
        " routing_plan, created_at) VALUES (:id, 'shop_pay', 'ucp_complete', :rid, :agent, :owner,"
        " CAST('{}' AS JSONB), now())",
        {"id": "pp_" + row["id"][3:], "rid": row["id"], "agent": AGENT, "owner": OWNER})
    return row


async def test_the_token_is_written_once_and_ends_with_the_purchase(db):
    import db.shop_pay_rail_ledger as ledger

    row = await _waiting()
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    sealed = "tc1.k1." + "A" * 40
    assert not await ledger.record_buyer_token(row["id"], AGENT, "f" * 64, ciphertext=sealed, expires_at=later)
    assert not await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed,
                                               expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    # A naive expiry is UTC (db/reap_agentic_ledger._bind_dt), not the box's local time.
    assert await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed,
                                           expires_at=later.replace(tzinfo=None))
    got = await ledger.get_purchase_internal(row["id"])
    assert got["buyer_token_ciphertext"] == sealed and got["state"] == "awaiting_shop_login"
    assert abs(got["buyer_token_expires_at"] - later) < timedelta(seconds=1)
    assert not await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext="tc1.k1." + "B" * 40,
                                               expires_at=later)
    assert [r for r in await ledger.claim_due_purchases("w2") if r["id"] == row["id"]]
    ended = await ledger.transition_as_holder(row["id"], "w2", from_states=["awaiting_shop_login"], to_state="expired")
    assert ended["buyer_token_ciphertext"] is None and ended["buyer_token_expires_at"] is None
    assert not await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed, expires_at=later)


async def test_the_whole_chain_on_postgres(db, monkeypatch):
    import db.shop_pay_rail_ledger as ledger
    from services.payment_orchestration import shop_pay_login as login

    shop = FakeShop()
    monkeypatch.setattr(login, "_new_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(shop.handler), follow_redirects=False))
    row = await _waiting()
    started = await login.begin(row["id"], AGENT, OWNER)
    query = parse_qs(urlsplit(started.authorize_url).query)
    shop.challenge = query["code_challenge"][0]

    async def owner_for(purchase_id, agent_id):
        import db.agent_purchase_ledger as purchases

        parent = await purchases.get_by_rail_id_for_agent("shop_pay", purchase_id, agent_id)
        return (parent or {}).get("agent_user_ref_hash")

    done = await login.finish(state=query["state"][0], binding=started.binding, code="good-code", owner_for=owner_for)
    assert done.purchase_id == row["id"]
    got = await ledger.get_purchase_internal(row["id"])
    assert got["buyer_token_expires_at"].tzinfo is not None
    assert login.open_buyer_token(got) == BUYER_TOKEN
    with pytest.raises(login.LoginRefused) as caught:
        await login.finish(state=query["state"][0], binding=started.binding, code="good-code", owner_for=owner_for)
    assert caught.value.code == "login_closed"
