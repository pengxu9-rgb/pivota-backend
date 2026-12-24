"""The kind of card the buyer is about to add (tests/test_agenpas_card_kind.py) on Postgres, through the REAL routes on an app of
its own: the two statements in this dialect, the kind and the terms together or neither, and one winner of two presses at once.
MUST NOT IMPORT `main` (the gate is one process).
"""

from __future__ import annotations

import asyncio
import contextvars
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_a2a_rail_card_consent import (  # noqa: F401
    ADD, AGENT, PRIVACY, TERMS, VIEW, _consent, _db, _empty, _row, _waiting, gate_on, ledger)
from tests.test_a2a_rail_worker import ADD_PAGE, EMAIL, Rail, _methods, _step, token_step_on  # noqa: F401
from tests.test_agenpas_card_consent_post_postgres import KEY, pytestmark, route  # noqa: F401

READ_KEY = "agenpas_internal_read_test_key_0123456789"
CARDS = [{"id": "pm_newest", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"}]


@pytest.fixture
async def kinds(route):  # noqa: F811
    from db.database import database
    from routes import agent_internal_commerce_purchases as internal
    from services.payment_orchestration import a2a_rail, payment_programs
    # Migration 342 is applied by hand, so no startup adds it.
    await database.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN IF NOT EXISTS stated_payment_method VARCHAR(32)")
    route.setenv(payment_programs.CARD_KIND_ENV, "1")
    route.setenv(a2a_rail.MC_FLAG, "1")
    route.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    route.setenv(internal.INTERNAL_KEY_ENV, READ_KEY)
    return route


async def _send(method, path, **kw):
    import httpx
    from fastapi import FastAPI
    from routes import agent_internal_commerce_purchases as internal
    app = FastAPI()
    app.include_router(internal.consent_router)
    app.dependency_overrides[internal._read_enabled] = lambda: None  # its dial has tests of its own
    app.include_router(internal.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.request(method, f"/agent/internal/commerce/purchases/{path}", **kw)


async def _press(pid, network):
    from services.payment_orchestration import purchase_consent
    issued = purchase_consent.issued_at_text(datetime.now(timezone.utc) - timedelta(seconds=10))
    body = {"step": "card_binding", "issued_at": issued, "terms_version": TERMS, "privacy_version": PRIVACY, "card_network": network,
            "offer_id": purchase_consent.offer_id(purchase_consent.config(), agent_id=AGENT, rail="a2a", rail_purchase_id=pid,
                                                  step="card_binding", epoch=0, issued_at=issued)}
    return await _send("POST", f"{pid}/consents", json=body, headers={"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT})


async def _consents(pid):
    from db.database import database
    return len(await database.fetch_all("SELECT id FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid}))


@pytest.mark.parametrize("network,sent", [("visa", {"user_email": EMAIL}), ("mastercard", {"brand": "mastercard_agentpay"})])
async def test_the_worker_asks_for_the_page_of_the_kind_pressed(kinds, network, sent):
    pid = await _waiting()
    answer = await _press(pid, network)
    assert answer.status_code == 201, answer.text
    assert (await _row(pid))["stated_payment_method"] == f"card:{network}"
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued"
    assert rail.actions() == [VIEW, ADD] and rail.sent[1][1] == sent


async def test_a_press_that_lands_after_the_worker_took_the_row_still_opens_its_page(kinds):
    from services.payment_orchestration import a2a_rail_worker as worker
    from tests.test_a2a_rail_worker import W, _claim, _client
    pid = await _waiting()
    claimed = await _claim(pid)
    assert claimed["stated_payment_method"] is None
    assert (await _press(pid, "mastercard")).status_code == 201
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await worker.step(_client(rail), claimed, W) == "binding_page_issued"
    assert rail.sent[1][1] == {"brand": "mastercard_agentpay"}


@pytest.mark.parametrize("name", ["A2A_RAIL_MC_AGENTPAY_ENABLED", "A2A_RAIL_CHECKOUT_STEP_ENABLED"])
@pytest.mark.parametrize("claimed_first", [False, True], ids=["pressed-first", "pressed-after-the-claim"])
async def test_on_at_web_and_off_at_the_worker_a_pressed_mastercard_opens_no_page(kinds, name, claimed_first):
    from services.payment_orchestration import a2a_rail_worker as worker
    from tests.test_a2a_rail_worker import W, _claim, _client
    pid = await _waiting()
    claimed = await _claim(pid) if claimed_first else None
    assert (await _press(pid, "mastercard")).status_code == 201
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    kinds.setenv(name, "0")
    assert (await worker.step(_client(rail), claimed, W) if claimed_first else await _step(rail, pid)) == "failed"
    row = await _row(pid)
    assert rail.actions() == [VIEW]
    assert (row["state"], row["last_error_code"], row["pending_write"], row["buyer_action_url"]) == ("failed", "mc_checkout_disabled", None, None)


async def test_two_presses_at_once_have_one_winner(kinds):
    pid = await _waiting()
    tasks = [asyncio.create_task(_press(pid, n), context=contextvars.Context()) for n in ("visa", "mastercard", "visa", "mastercard")]
    answers = await asyncio.wait_for(asyncio.gather(*tasks), 20)
    codes = [a.status_code for a in answers]
    assert sorted(codes) == [200, 201, 409, 409], [a.text for a in answers]
    won = {n for n, c in zip(("visa", "mastercard", "visa", "mastercard"), codes) if c < 300}
    assert {f"card:{n}" for n in won} == {(await _row(pid))["stated_payment_method"]} and await _consents(pid) == 1


async def test_a_consent_that_is_not_recorded_leaves_no_kind(kinds):
    from routes import agent_internal_commerce_purchases as internal
    pid = await _waiting()
    real = ledger.state_card_kind

    async def then_fails(*a):
        assert await real(*a) is True
        raise RuntimeError("after the write")

    with kinds.context() as m:
        m.setattr(internal.a2a_ledger, "state_card_kind", then_fails)
        assert (await _press(pid, "visa")).status_code == 503
    assert (await _row(pid))["stated_payment_method"] is None and await _consents(pid) == 0


async def test_a_new_card_of_a_kind_and_the_way_back(kinds):
    from db import agent_purchase_ledger as purchases
    from db.database import database
    pid = await _waiting()
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'quoting', card_options = :o, payment_method_id = 'pm_newest', "
        "last_error_code = 'card_choice_required', claimed_by = NULL, "
        "buyer_action_expires_at = clock_timestamp() + interval '30 minutes' WHERE id = :i",
        {"o": ledger.card_options_text(CARDS), "i": pid})
    await purchases.ensure_a2a_parent(pid, basis="backfill")
    await _consent(pid, step="approval", epoch=1)
    headers = {"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT}
    assert (await _send("GET", pid, headers=headers)).json()["card_networks"] == ["visa", "mastercard"]
    asked = await _send("POST", f"{pid}/card-choice", json={"new_card": True, "card_network": "mastercard"}, headers=headers)
    assert asked.status_code == 200, asked.text
    row = await _row(pid)
    assert row["stated_payment_method"] == "card:mastercard" and row["card_new_requested_at"] is not None
    back = await _send("POST", f"{pid}/card-choice", json={"saved_card": True}, headers=headers)
    assert back.status_code == 200, back.text
    row = await _row(pid)
    assert row["stated_payment_method"] is None and row["card_new_requested_at"] is None
