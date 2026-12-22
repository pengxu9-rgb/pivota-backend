"""The remembered browser on the A2A rail (AGENPAS_BROWSER_MEMORY_ENABLED; db/a2a_rail_ledger has the design): one person, two
assistants, one browser. Through the REAL consent route and the REAL worker step against a fake rail. SQLite here; the same
tests run on Postgres from the _postgres file. MUST NOT IMPORT `main`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from db.database import IS_POSTGRES, database
from tests.test_a2a_rail_card_consent import (  # noqa: F401
    ACTIVE, ADD, AGENT, OWNER, PRIVACY, TERMS, VIEW, Rail, _consent, _db, _empty, _methods, _open, _row, _step, _waiting,
    gate_on, ledger, token_step_on,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

CONSENT_KEY = "agenpas_consent_write_test_key_0123456789ab"
READ_KEY = "agenpas_internal_read_test_key_0123456789ab"
BROWSER, OTHER = "a" * 64, "b" * 64
SECOND_AGENT = "agent_second"


@pytest.fixture(autouse=True)
def memory_on(monkeypatch, gate_on):  # noqa: F811
    import db.agent_purchase_ledger as purchases
    from routes import agent_internal_commerce_purchases as internal
    from services.payment_orchestration import purchase_consent
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.WRITE_ENABLED_ENV, "1")
    monkeypatch.setenv(internal.CONSENT_KEY_ENV, CONSENT_KEY)
    monkeypatch.setenv(internal.INTERNAL_KEY_ENV, READ_KEY)
    monkeypatch.setenv(internal.AGENPAS_INTERNAL_READ_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.MIN_DWELL_ENV, "0")
    monkeypatch.setenv(ledger.BROWSER_MEMORY_ENABLED_ENV, "1")
    return monkeypatch


async def _http(method, path, *, key, agent, **kw):
    from fastapi import FastAPI
    from routes import agent_internal_commerce_purchases as internal
    app = FastAPI()
    app.include_router(internal.router)
    app.include_router(internal.consent_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.request(method, f"/agent/internal/commerce/purchases/{path}",
                                  headers={"X-Internal-Key": key, "X-Agenpas-Agent-Id": agent}, **kw)


async def _accept(pid, browser=BROWSER, *, agent=AGENT, step="card_binding", epoch=0):
    from services.payment_orchestration import purchase_consent
    issued = purchase_consent.issued_at_text(datetime.now(timezone.utc) - timedelta(seconds=10))
    body = {"step": step, "issued_at": issued, "terms_version": TERMS, "privacy_version": PRIVACY,
            "offer_id": purchase_consent.offer_id(purchase_consent.config(), agent_id=agent, rail="a2a", rail_purchase_id=pid,
                                                  step=step, epoch=epoch, issued_at=issued)}
    if browser is not None:
        body["browser_buyer"] = browser
    return await _http("POST", f"{pid}/consents", key=CONSENT_KEY, agent=agent, json=body)


async def _read(pid, agent=AGENT):
    from routes import agent_internal_commerce_purchases as internal
    assert await internal._healed_parent_id("a2a", pid, agent)  # the door writes this row; these purchases skipped the door
    return await _http("GET", pid, key=READ_KEY, agent=agent)


async def _set(pid, **columns):
    sets = ", ".join(f"{c} = :{c}" for c in columns)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :id", {**columns, "id": pid})


async def _consents(pid):
    rows = await database.fetch_all("SELECT rail_buyer_ref FROM agent_purchase_consents WHERE rail_purchase_id = :i", {"i": pid})
    return [r["rail_buyer_ref"] for r in rows]


async def test_a_card_added_through_one_assistant_is_there_for_the_next_in_the_same_browser():
    first = await _waiting()
    second = await _waiting(agent_id=SECOND_AGENT, agent_user_ref_hash="k" * 64)
    assert (await _row(first))["member_id"] != (await _row(second))["member_id"]
    one = await _accept(first)
    two = await _accept(second, agent=SECOND_AGENT)
    assert (one.status_code, one.json()["browser"]) == (201, "linked") and two.json()["browser"] == "linked"
    member = (await _row(first))["member_id"]
    assert (await _row(second))["member_id"] == member
    assert await _consents(first) == await _consents(second) == [member]  # the record names who it was given for
    # The next assistant's step finds the browser's card: no second card page, and the buyer still has to choose it.
    rail = Rail().on(VIEW, _methods(ACTIVE))
    assert await _step(rail, second) == "method_ready" and rail.actions() == [VIEW]
    assert ((await _row(second))["state"], (await _row(second))["card_confirmed_at"]) == ("quoting", None)


async def test_the_step_asks_the_rail_as_the_browser_and_opens_a_page_when_it_has_no_card(monkeypatch):
    from services.payment_orchestration import a2a_rail
    pid = await _waiting()
    before = (await _row(pid))["member_id"]
    await _accept(pid)
    seen = []
    mint = a2a_rail.A2ARailClient._mint

    async def minting(self, member_id):
        seen.append(member_id)
        return await mint(self, member_id)
    monkeypatch.setattr(a2a_rail.A2ARailClient, "_mint", minting)
    from tests.test_a2a_rail_worker import ADD_PAGE
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid) == "binding_page_issued"
    assert set(seen) == {(await _row(pid))["member_id"]} and before not in seen


async def test_only_that_purchase_moves_the_assistants_own_buyer_stays():
    pid = await _waiting()
    own = (await _row(pid))["member_id"]
    await _accept(pid)
    later = await _open()
    assert later["member_id"] == own and await ledger.browser_buyer_of(later["id"], AGENT) is None
    assert await ledger.browser_buyer_of(pid, AGENT) == BROWSER
    assert await ledger.browser_buyer_of(pid, SECOND_AGENT) is None


async def test_the_first_acceptance_decides_for_good():
    """The agent holds the link too: it can never move an accepted purchase, or its cards, to a browser of its own."""
    pid = await _waiting()
    await _accept(pid)
    member = (await _row(pid))["member_id"]
    again, taken = await _accept(pid), await _accept(pid, OTHER)
    assert (again.status_code, again.json()["browser"]) == (200, "linked")
    assert (taken.status_code, taken.json()["browser"]) == (200, "not_offered")
    assert (await _row(pid))["member_id"] == member and await _consents(pid) == [member]
    plain = await _waiting(agent_user_ref_hash="m" * 64)
    own = (await _row(plain))["member_id"]
    assert "browser" not in (await _accept(plain, None)).json()
    assert (await _accept(plain, OTHER)).json()["browser"] == "not_offered"
    assert (await _row(plain))["member_id"] == own


async def test_a_held_row_is_busy_and_nothing_is_recorded_then_the_same_call_works():
    pid = await _waiting()
    own = (await _row(pid))["member_id"]
    await _set(pid, claimed_by="w-busy")
    busy = await _accept(pid)
    assert (busy.status_code, busy.json()["error"]) == (409, "browser_busy")
    assert await _consents(pid) == [] and (await _row(pid))["member_id"] == own
    # Without the browser the same row is accepted as before.
    await _set(pid, claimed_by=None)
    assert (await _accept(pid)).json()["browser"] == "linked"


@pytest.mark.parametrize("columns", [
    {"payment_method_id": "pm_1"}, {"payment_token_id": "tok_1"}, {"pending_write": ADD},
])
async def test_a_row_with_a_card_a_token_or_a_write_is_never_moved(columns):
    pid = await _waiting()
    own = (await _row(pid))["member_id"]
    await _set(pid, **columns)
    async with database.transaction():
        assert await ledger.bind_browser_buyer(pid, AGENT, BROWSER) == "not_offered"
    assert (await _row(pid))["member_id"] == own


async def test_another_agent_cannot_move_it():
    pid = await _waiting()
    own = (await _row(pid))["member_id"]
    async with database.transaction():
        assert await ledger.bind_browser_buyer(pid, SECOND_AGENT, BROWSER) == "not_offered"
    assert (await _row(pid))["member_id"] == own


@pytest.mark.parametrize("off", ["the switch", "the card choice"])
async def test_switched_off_the_consent_is_recorded_for_the_assistants_buyer(memory_on, off):
    pid = await _waiting()
    memory_on.setenv(ledger.BROWSER_MEMORY_ENABLED_ENV if off == "the switch" else ledger.CARD_PICKER_ENABLED_ENV, "0")
    own = (await _row(pid))["member_id"]
    read = await _read(pid)
    assert read.status_code == 200 and "browser_memory" not in read.json()
    answer = await _accept(pid)
    assert (answer.status_code, answer.json()["browser"]) == (201, "not_offered")
    assert (await _row(pid))["member_id"] == own and await _consents(pid) == [own]


@pytest.mark.parametrize("value", ["", "A" * 64, "a" * 63, "a" * 65, "a" * 64 + "\n", 5, None])
async def test_a_malformed_browser_is_refused_and_records_nothing(value):
    pid = await _waiting()
    from services.payment_orchestration import purchase_consent
    issued = purchase_consent.issued_at_text(datetime.now(timezone.utc))
    answer = await _http("POST", f"{pid}/consents", key=CONSENT_KEY, agent=AGENT, json={
        "step": "card_binding", "issued_at": issued, "terms_version": TERMS, "privacy_version": PRIVACY,
        "offer_id": "offer0123456789abcdef0123456789ab", "browser_buyer": value})
    assert answer.status_code == 400 and await _consents(pid) == []


async def test_a_browser_is_taken_on_the_card_step_only():
    pid = await _waiting()
    assert (await _accept(pid, step="approval")).status_code == 400


async def test_a_fault_in_the_move_never_loses_the_acceptance(memory_on):
    pid = await _waiting()
    own = (await _row(pid))["member_id"]

    async def breaks(*a, **k):
        await database.execute("UPDATE a2a_rail_purchases SET no_such_column = 1")
    memory_on.setattr(ledger, "bind_browser_buyer", breaks)
    answer = await _accept(pid)
    assert (answer.status_code, answer.json()["browser"]) == (201, "not_offered")
    assert await _consents(pid) == [own]


async def test_the_page_is_told_only_until_someone_accepts():
    pid = await _waiting()
    assert (await _read(pid)).json()["browser_memory"] is True
    await _accept(pid)
    body = (await _read(pid)).json()
    assert "browser_memory" not in body and "browser_buyer" not in body  # no card on the body, so nobody is named


async def test_saved_cards_always_say_whose_browser_they_are_and_the_agents_read_never_does(memory_on):
    pid = await _waiting()
    await _accept(pid)
    await _step(Rail().on(VIEW, _methods(ACTIVE)), pid)
    cards = [{"id": ACTIVE["id"], "network": "visa", "last4": "4444", "added_at": "2026-11-20T00:00:00Z"}]
    until = datetime.now(timezone.utc) + timedelta(minutes=30)
    await _set(pid, card_options=ledger.card_options_text(cards), last_error_code="card_choice_required",
               buyer_action_expires_at=until if IS_POSTGRES else until.strftime("%Y-%m-%d %H:%M:%S"))
    memory_on.setenv(ledger.BROWSER_MEMORY_ENABLED_ENV, "0")  # switched off meanwhile: still named
    body = (await _read(pid)).json()
    assert body["card_choice"]["cards"][0]["last4"] == "4444" and body["browser_buyer"] == BROWSER

    # The agent's own read is built from the same row: neither the cards nor the browser is in it.
    from routes import agent_internal_commerce_purchases as internal
    parent = await internal._parent_for_agent(pid, AGENT)
    public, error = await internal.public._unified_for(parent, AGENT, OWNER)
    assert error is None and public["state"]
    assert "browser_buyer" not in repr(public) and BROWSER not in repr(public) and "card_choice'" not in repr(public).replace("'kind': 'card_choice'", "")

    async def breaks(*a, **k):
        raise RuntimeError("down")
    memory_on.setattr(ledger, "browser_buyer_of", breaks)
    blind = await _read(pid)
    assert blind.status_code == 200 and "card_choice" not in blind.json()  # not known whose: no cards at all


async def test_an_ordinary_purchases_cards_name_no_browser():
    pid = (await _open())["id"]
    await _set(pid, state="quoting", payment_method_id=ACTIVE["id"])
    assert await ledger.browser_buyer_of(pid, AGENT) is None
