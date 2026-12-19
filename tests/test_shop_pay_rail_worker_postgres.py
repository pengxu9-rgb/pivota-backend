"""The Shop Pay rail's worker and sender on real Postgres, over migration 316 as its kit applies it (the `db` fixture
of tests/test_shop_pay_rail_ledger_postgres.py), against the same fake store as the SQLite arm.

What only Postgres shows: the new writes' WHERE clauses and clocks (the create's marker, the buyer step, the token
erase, the stale-lease sweep's interval), and the 316 CHECKs and guard trigger letting each through.

    DATABASE_URL=postgresql://postgres@localhost:5432/shoppay_test_dialect_check \\
        python -m pytest tests/test_shop_pay_rail_worker_postgres.py
"""
from __future__ import annotations

from types import SimpleNamespace

import asyncio
import httpx
import pytest

from tests.test_shop_pay_rail_ledger_postgres import _IS_PG, db  # noqa: F401 - db is the fixture
from tests.test_shop_pay_rail_worker import (
    AGENT, CHECKOUT_ID, OWNER, STORE, FakeStore, _key_ring, checkout,
)

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from services.payment_orchestration import router
    from services.payment_orchestration import shop_pay_complete as store
    from services.payment_orchestration import shop_pay_login as login

    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.setenv(store.SENDER_ENABLED_ENV, "on")
    monkeypatch.delenv(store.KILL_SWITCH_ENV, raising=False)
    monkeypatch.setenv(store.MAX_TOTAL_ENV, "USD:10000")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_ENABLED_ENV, "on")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
    monkeypatch.delenv(router.SHOP_PAY_RAIL_MARKETS_ENV, raising=False)
    monkeypatch.delenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, raising=False)
    monkeypatch.setattr(store, "_resolve_public", lambda host: asyncio.sleep(0, result=["192.0.2.10"]))


@pytest.fixture
def fake(monkeypatch):
    from services.payment_orchestration import shop_pay_complete as store

    shop = FakeStore()
    real = httpx.AsyncClient
    monkeypatch.setattr(store, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real(transport=httpx.MockTransport(shop.handler), **{k: v for k, v in kw.items() if not (k == "transport" and type(v).__name__ == "_PinnedTransport")})))
    return shop


async def _all_due():
    from db.database import database

    await database.execute("UPDATE public.shop_pay_purchases SET next_poll_at = now() - interval '1 day'")


async def _tick():
    from services.payment_orchestration import shop_pay_rail_worker as worker

    return await worker.run_tick("sp-pg-worker-1")


async def _awaiting_pay():
    from datetime import datetime, timedelta, timezone

    import db.shop_pay_rail_ledger as ledger
    from services.payment_orchestration import shop_pay_login as login

    row = await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                                       checkout_url=f"https://{STORE}/cart/4242:1", market="US", currency="USD",
                                       our_price_minor=1999)
    assert await _tick() == {"awaiting_shop_login": 1}
    sealed = login.token_cipher().encrypt("pg-buyer-token", aad=login.token_aad(row["id"], AGENT, OWNER))
    assert await ledger.record_buyer_token(row["id"], AGENT, OWNER, ciphertext=sealed,
                                           expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    assert await _tick() == {"building_checkout": 1}
    assert await _tick() == {"awaiting_pay": 1}
    return row["id"]


async def _tap(pid):
    import db.shop_pay_rail_ledger as ledger
    from services.payment_orchestration import shop_pay_complete as store

    view = store.read_checkout(checkout())
    assert await ledger.record_pay_confirm(pid, AGENT, OWNER, total_minor=view.total_minor, currency="USD",
                                           instrument_label=view.instrument.label,
                                           checkout_fingerprint=store.fingerprint(view), terms_version="v1")


async def test_one_purchase_completes_once_on_postgres(db, fake):  # noqa: F811
    import db.shop_pay_rail_ledger as ledger

    pid = await _awaiting_pay()
    await _tap(pid)
    await _all_due()
    assert await _tick() == {"completed": 1}
    row = await ledger.get_purchase_internal(pid)
    assert row["state"] == "completed" and row["store_checkout_id"] == CHECKOUT_ID
    assert row["buyer_token_ciphertext"] is None and row["complete_started_at"] is not None
    await _all_due()
    assert await _tick() == {}
    assert fake.tools() == ["create_checkout", "get_checkout", "complete_checkout"]


async def test_a_timed_out_complete_is_held_its_step_set_and_its_token_erased(db, fake):  # noqa: F811
    import db.shop_pay_rail_ledger as ledger
    from db.database import database

    pid = await _awaiting_pay()
    await _tap(pid)
    fake.answers["complete_checkout"] = httpx.ReadTimeout("slow")
    await _all_due()
    assert await _tick() == {"complete_outcome_unknown": 1}
    fake.answers["get_checkout"] = checkout(status="requires_escalation",
                                            continue_url=f"https://{STORE}/checkouts/c/1")
    await _all_due()
    assert await _tick() == {"waiting_on_buyer_step": 1}
    row = await ledger.get_purchase_internal(pid)
    assert (row["state"], row["buyer_action_kind"]) == ("completing", "authenticate")
    await database.execute("UPDATE public.shop_pay_purchases SET buyer_token_expires_at = now() - interval '1 second'")
    await _all_due()
    assert await _tick() == {"held_token_gone": 1}
    row = await ledger.get_purchase_internal(pid)
    assert row["state"] == "completing" and row["buyer_token_ciphertext"] is None
    assert fake.tools().count("complete_checkout") == 1


async def test_the_create_marker_and_the_stale_sweep_on_postgres(db, fake):  # noqa: F811
    import db.shop_pay_rail_ledger as ledger
    from db.database import database

    row = await ledger.create_purchase(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                                       checkout_url=f"https://{STORE}/cart/4242:1", market="US", currency="USD",
                                       our_price_minor=1999)
    pid = row["id"]
    await _tick()
    await database.execute("UPDATE public.shop_pay_purchases SET state = 'building_checkout', "
                           "buyer_action_kind = NULL, buyer_action_expires_at = NULL")
    await database.execute("UPDATE public.shop_pay_purchases SET claimed_by = 'w-pg', claimed_at = now()")
    assert await ledger.mark_create_sent_as_holder(pid, "w-pg") is not None
    assert await ledger.mark_create_sent_as_holder(pid, "w-pg") is None  # once
    assert await ledger.mark_create_sent_as_holder(pid, "someone") is None
    assert await ledger.release_stale_claims(max_age_seconds=600) == 0
    await database.execute("UPDATE public.shop_pay_purchases SET claimed_at = now() - interval '11 minutes'")
    assert await ledger.release_stale_claims(max_age_seconds=600) == 1
    await _all_due()
    assert await _tick() == {"failed": 1}
    row = await ledger.get_purchase_internal(pid)
    assert row["last_error_code"] == "create_outcome_unknown" and fake.calls == []
    assert await ledger.set_buyer_step_as_holder(pid, "w-pg", url=f"https://{STORE}/x") is None
    assert not await ledger.erase_token_as_holder(pid, "w-pg")


async def test_changed_quote_clears_only_the_unsubmitted_tap_postgres(db, fake):
    from datetime import datetime, timedelta, timezone
    import db.shop_pay_rail_ledger as ledger

    pid = await _awaiting_pay()
    await _tap(pid)
    await _all_due()
    fake.answers["get_checkout"] = checkout(totals=[{"type": "total", "amount": 2799}])
    assert await _tick() == {"checkout_changed": 1}
    row = await ledger.get_purchase_internal(pid)
    assert row["pay_confirmed_at"] is None and row["complete_started_at"] is None
    await _all_due()
    fake.answers["get_checkout"] = checkout()
    assert await _tick() == {"waiting": 1}
    assert "complete_checkout" not in fake.tools()

    await _tap(pid)
    await _all_due()
    [held] = await ledger.claim_due_purchases("test-promo-holder", limit=1)
    assert await ledger.discard_pay_confirm_as_holder(held, "different-holder") is None
    assert await ledger.begin_complete_as_holder(
        pid, "test-promo-holder", checkout_fingerprint=held["pay_checkout_fingerprint"],
        offer_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)) is None
    await _tap(pid)
    assert await ledger.discard_pay_confirm_as_holder(held, "test-promo-holder") is None
    current = await ledger.get_purchase_internal(pid)
    assert await ledger.begin_complete_as_holder(
        pid, "test-promo-holder", checkout_fingerprint=current["pay_checkout_fingerprint"],
        offer_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert await ledger.discard_pay_confirm_as_holder(current, "test-promo-holder") is None
