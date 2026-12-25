"""`store_support` on the agent's read of one completed order, over the real app, and on no other surface."""
import asyncio
import re
import time

import pytest

import services.payment_orchestration.store_support as store_support
from db import store_support_contacts as contacts
from db.database import IS_POSTGRES, database
from tests import store_support_contact_cases as cases
from tests.test_agent_internal_commerce_purchases import (  # noqa: F401
    AGENT, INTERNAL, PUBLIC, USER_REF, hash_agent_user_ref, purchases,
    _a2a, _db, _env, _get, _headers, _mounted, _no_network, _public, _reap,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="app integration on SQLite")
HELP = "help@merchant.example"
PAGE = "https://merchant.example/policies/contact-information"
CONTACT = contacts.Contact(email=HELP, email_domain="own", email_role="support", email_page="policy_contact", page_url=PAGE)


@pytest.fixture(autouse=True)
async def _contacts(_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv(store_support.FLAG, "on")
    await database.execute(cases.DROP)
    await cases.apply_343()
    yield
    await database.execute(cases.DROP)


async def _order(rail=_a2a, state="completed", domain="merchant.example"):
    rid = await rail(state=state)
    table = "a2a_rail_purchases" if rail is _a2a else "reap_agentic_purchases"
    await database.execute(f"UPDATE {table} SET merchant_domain = :d WHERE id = :id", {"d": domain, "id": rid})
    return rid


@pytest.mark.parametrize("rail", [_a2a, _reap])
async def test_a_completed_order_says_how_to_reach_the_store(rail):
    rid = await _order(rail)
    await contacts.save_read("www.merchant.example", CONTACT, outcome="email")
    answer = await _public(f"{PUBLIC}/{rid}")
    found = answer.json()["store_support"]
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    # The gateway passes the contact on only in exactly this spelling, and only the store's own page.
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", found.pop("checked_at"))
    assert answer.json()["detail"]["merchant_domain"] == "merchant.example"
    assert found == {"email": HELP, "page_url": PAGE, "source": "store_page"}


async def test_only_the_agents_read_of_one_order_carries_it():
    rid = await _order()
    await contacts.save_read("merchant.example", CONTACT, outcome="email")
    parent = await purchases.get_by_rail_id_for_owner("a2a", rid, AGENT, hash_agent_user_ref(USER_REF))
    assert "store_support" in (await _public(f"{PUBLIC}/{parent['id']}")).json()
    for other in (await _public(PUBLIC), await _get(f"{INTERNAL}/{parent['id']}", headers=_headers())):
        assert other.status_code == 200 and "store_support" not in other.text and HELP not in other.text


@pytest.mark.parametrize("value", [None, "", "off", "0"])
async def test_off_unless_switched_on_and_then_nothing_is_read(monkeypatch, value):
    monkeypatch.delenv(store_support.FLAG) if value is None else monkeypatch.setenv(store_support.FLAG, value)
    rid = await _order()
    await contacts.save_read("merchant.example", CONTACT, outcome="email")

    async def never(_host):
        raise AssertionError("read while off")

    monkeypatch.setattr(contacts, "contact_for", never)
    monkeypatch.setattr(store_support.logger, "warning", lambda *a, **k: pytest.fail("read while off"))
    assert "store_support" not in (await _public(f"{PUBLIC}/{rid}")).json()


@pytest.mark.parametrize("prepare", ["nothing_saved", "another_store", "too_old", "withheld", "no_table"])
async def test_nothing_to_give_is_an_absent_key(prepare):
    rid = await _order()
    if prepare != "nothing_saved":
        await contacts.save_read("other.example" if prepare == "another_store" else "merchant.example",
                                 contacts.Contact(email=HELP, email_domain="brand", email_role="support", email_page="contact"),
                                 outcome="email")
    if prepare == "too_old":
        await cases.age("merchant.example", 366, "checked_at")
    if prepare == "withheld":
        await database.execute("UPDATE store_support_contacts SET withheld_at = CURRENT_TIMESTAMP")
    if prepare == "no_table":
        await database.execute(cases.DROP)
    answer = await _public(f"{PUBLIC}/{rid}")
    assert answer.status_code == 200 and answer.json()["state"] == "completed" and "store_support" not in answer.json()


async def test_an_order_that_is_not_placed_carries_none(monkeypatch):
    await contacts.save_read("merchant.example", CONTACT, outcome="email")
    for state in ("opened", "failed"):
        assert "store_support" not in (await _public(f"{PUBLIC}/{await _order(state=state)}")).json()
    detail = {"state": "completed", "merchant_domain": "merchant.example"}
    placed = {"rail": "a2a", "state": "completed", "rail_state": "completed", "detail": detail}
    assert "store_support" in await store_support.with_store_support(placed)
    for change in ({"reconciliation_required": True}, {"retry_allowed": False}, {"next_action": {"kind": "card_choice"}},
                   {"state": "processing"}, {"detail": {**detail, "buyer_step": {}}}, {"detail": {"state": "completed"}},
                   {"detail": None}):
        assert "store_support" not in await store_support.with_store_support({**placed, **change}), change


@pytest.mark.parametrize("fault", ["error", "slow"])
async def test_a_contact_that_cannot_be_read_never_costs_the_receipt(monkeypatch, caplog, fault):
    rid = await _order()

    async def broken(_host):
        if fault == "slow":
            await asyncio.sleep(30)
        raise RuntimeError(f"cannot read {HELP}")

    monkeypatch.setattr(contacts, "contact_for", broken)
    monkeypatch.setattr(store_support, "READ_TIMEOUT_S", 0.05)
    started = time.monotonic()
    answer = await _public(f"{PUBLIC}/{rid}")
    assert time.monotonic() - started < 20  # the read above would take thirty
    assert answer.status_code == 200 and answer.json()["state"] == "completed" and "store_support" not in answer.json()
    assert "contact not read" in caplog.text and HELP not in caplog.text
