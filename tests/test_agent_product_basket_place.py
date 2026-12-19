"""jobs/agent_product_basket_place.py (ADR-035 D7, phase B2): the placing driver over the real ledger (SQLite or the
PostgreSQL gate) with a fake placer. Without a placer it opens nothing and only expires what ran out of time."""

import pytest

import jobs.agent_product_basket_place as job
from db import agent_product_baskets as ledger
from services import agent_basket_dial as dial
from services import agent_basket_placing as placing
from tests.test_agent_product_baskets_db import _PURCHASE_1, _PURCHASE_2, _approved, isolated_db  # noqa: F401

WINDOW_END = 1_200 + ledger.APPROVAL_SECONDS


@pytest.fixture(autouse=True)
def _dial_on(monkeypatch):
    # The job runs only while the basket dial is on; the dial's own cases below turn it off.
    monkeypatch.setenv(dial.ENABLED_ENV, "1")


class FakePlacer:
    def __init__(self):
        self.opens, self.outcomes, self.released = {}, {}, []
        self.release_ok = True
        self.calls = []

    async def open(self, basket, store, proof):
        # The placer opens only under the proof the store's limit names (ADR-035 D7.1).
        assert proof["presence_ref"] == store["limit_presence_ref"] and proof["basket_id"] == basket["basket_id"]
        self.calls.append(("open", store["store_no"], store["idempotency_key"], proof["presence_ref"], proof["store_no"]))
        return self.opens.get(store["store_no"])

    async def outcome(self, basket, store):
        self.calls.append(("outcome", store["store_no"], store["purchase_id"]))
        return self.outcomes.get(store["store_no"])

    async def release(self, basket):
        self.released.append(basket["basket_id"])
        return self.release_ok


class Gate:
    """The purchase-access gate the job asks before opening a store (the basket door's own,
    routes/agent_commerce_purchases._link_prepare_enabled, proven against migration 333's table in
    tests/test_agent_purchase_access.py). Open unless a test closes it."""

    def __init__(self):
        self.open, self.asked = True, []

    def __call__(self, agent_id):
        self.asked.append(agent_id)
        return self.open


@pytest.fixture
def gate(monkeypatch):
    from routes import agent_commerce_purchases as door

    g = Gate()
    monkeypatch.setattr(door, "_link_prepare_enabled", g)
    monkeypatch.delenv("AGENT_STARTER_CAPS_ENABLED", raising=False)
    return g


@pytest.fixture
def fake(monkeypatch, gate):
    placer = FakePlacer()
    monkeypatch.setattr(placing, "placer", lambda: placer)
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    return placer


async def _stores(basket):
    row = await ledger.read(basket_id=basket["basket_id"], agent_id=basket["agent_id"])
    return row["phase"], [(s["state"], s["reason"], s["asked_minor"]) for s in row["stores"]]


async def test_without_a_placer_nothing_is_opened_and_stores_expire_with_their_window(isolated_db, monkeypatch):
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    assert placing.placer() is None, "no production placer exists yet"
    basket = await _approved()
    result = await job.run_agent_product_basket_place(now=1_300)
    assert result == {"placer": False}
    assert await _stores(basket) == ("approved", [("approved", None, None), ("approved", None, None)])
    result = await job.run_agent_product_basket_place(now=WINDOW_END)
    assert result == {"placer": False, "basket_finished": 1, "store_skipped": 2}
    assert await _stores(basket) == ("finished", [("skipped", "approval_expired", None)] * 2)
    assert await ledger.due_for_placing() == []


async def test_open_place_pause_reapprove_place_release_finish(isolated_db, fake):
    basket = await _approved()
    fake.opens = {1: placing.Opened(_PURCHASE_1), 2: placing.Opened(_PURCHASE_2)}
    await job.run_agent_product_basket_place(now=1_300)
    assert await _stores(basket) == ("placing", [("placing", None, None), ("placing", None, None)])
    keys = [c[2] for c in fake.calls if c[0] == "open"]
    assert len(set(keys)) == 2 and all(len(k) == 40 for k in keys), "each store opens under its own key"

    fake.outcomes = {1: placing.Placed(), 2: placing.OverLimit(2110)}
    await job.run_agent_product_basket_place(now=1_400)
    assert await _stores(basket) == ("placing", [("placed", None, None), ("paused", "over_limit", 2110)])
    await job.run_agent_product_basket_place(now=1_500)
    assert fake.released == [], "a paused store is not final: nothing is released yet"

    paused = (await ledger.read(basket_id=basket["basket_id"], agent_id=basket["agent_id"]))["stores"][1]
    assert await ledger.reapprove_store(basket_id=basket["basket_id"], agent_id=basket["agent_id"], store_no=2,
                                        expected_version=paused["version"], now=1_600, limit_minor=2110,
                                        presence_kind="card_passkey", presence_ref="vpk_store2_again")
    fake.outcomes = {1: placing.Placed(), 2: None}
    await job.run_agent_product_basket_place(now=1_700)
    phase, states = await _stores(basket)
    assert states[1] == ("placing", None, None)
    fake.outcomes = {2: placing.Placed()}
    await job.run_agent_product_basket_place(now=1_800)
    assert await _stores(basket) == ("finished", [("placed", None, None), ("placed", None, None)])
    assert fake.released == [basket["basket_id"]]
    whole = "vpk_" + basket["basket_id"][4:]
    opens = [c for c in fake.calls if c[0] == "open"]
    assert [c for c in opens if c[1] == 1] == [("open", 1, keys[0], whole, 0)], "placed stores rest"
    assert [c[3:] for c in opens if c[1] == 2] == [(whole, 0), ("vpk_store2_again", 2)], \
        "store 2 opened first under the basket's proof, then only under its own re-approval's"


async def test_a_store_whose_proof_cannot_be_read_leaves_uncharged(isolated_db, fake, monkeypatch):
    basket = await _approved()
    real = ledger.proof

    async def missing(*, basket_id, presence_ref):
        return None

    monkeypatch.setattr(ledger, "proof", missing)
    await job.run_agent_product_basket_place(now=1_300)
    monkeypatch.setattr(ledger, "proof", real)
    assert not [c for c in fake.calls if c[0] == "open"], "nothing is opened without the buyer's proof"
    assert await _stores(basket) == ("finished", [("skipped", "presence_missing", None)] * 2)
    assert fake.released == [basket["basket_id"]], "released (nothing drawable) before it finished"


async def test_a_store_that_opened_nothing_leaves_and_the_basket_waits_for_the_release(isolated_db, fake):
    basket = await _approved()
    fake.opens = {1: placing.Refused("merchant_not_purchasable"), 2: None}
    result = await job.run_agent_product_basket_place(now=1_300)
    assert result["store_skipped"] == 1 and result["store_open_unknown"] == 1
    assert await _stores(basket) == ("approved", [("skipped", "merchant_not_purchasable", None), ("approved", None, None)])
    fake.opens = {2: placing.Opened(_PURCHASE_2)}
    fake.outcomes = {2: placing.Failed("checkout_declined")}
    await job.run_agent_product_basket_place(now=1_400)
    fake.release_ok = False
    result = await job.run_agent_product_basket_place(now=1_500)
    assert result["release_pending"] == 1
    assert (await _stores(basket))[0] == "placing", "never finished before the authorization is released"
    fake.release_ok = True
    await job.run_agent_product_basket_place(now=1_600)
    assert await _stores(basket) == ("finished", [("skipped", "merchant_not_purchasable", None),
                                                   ("failed", "checkout_declined", None)])


async def test_a_paused_store_the_buyer_never_answers_expires_but_money_in_flight_does_not(isolated_db, fake):
    basket = await _approved()
    fake.opens = {1: placing.Opened(_PURCHASE_1), 2: placing.Opened(_PURCHASE_2)}
    await job.run_agent_product_basket_place(now=1_300)
    fake.outcomes = {2: placing.OverLimit(2110)}
    await job.run_agent_product_basket_place(now=1_400)
    fake.outcomes = {}
    await job.run_agent_product_basket_place(now=WINDOW_END + 60)
    assert (await _stores(basket))[1] == [("placing", None, None), ("skipped", "approval_expired", None)]


async def test_the_off_switch_and_a_missing_table(isolated_db, monkeypatch):
    monkeypatch.setenv(job.DISABLED_ENV, "1")
    assert await job.run_agent_product_basket_place(now=1_300) == {"skipped": "disabled"}
    monkeypatch.delenv(job.DISABLED_ENV)

    async def absent():
        return False

    monkeypatch.setattr(job, "_installed", absent)
    assert await job.run_agent_product_basket_place(now=1_300) == {"skipped": "not_installed"}


async def test_one_failing_basket_does_not_stop_the_others(isolated_db, fake):
    first = await _approved()
    second = await _approved(client_reference="second")
    calls = []

    async def open_(basket, store, proof):
        calls.append(basket["basket_id"])
        if basket["basket_id"] == first["basket_id"]:
            raise RuntimeError("placer down")
        return placing.Opened(("ap_" + "4" * 24) if store["store_no"] == 1 else ("ap_" + "5" * 24))

    fake.open = open_
    result = await job.run_agent_product_basket_place(now=1_300)
    assert result["errors"] == 1 and result["store_placing"] == 2
    assert (await _stores(second))[0] == "placing"


# ── the basket dial (AGENT_PRODUCT_BASKET_ENABLED): the job is dark with the routes ─────────────────────────────

class _NoDatabase:
    """Any read or write, the install check included, fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"the job touched the database ({name}) with the dial off")


@pytest.mark.parametrize("value", [None, "", " ", "0", "false", "off", "no", "2", "enabled", "y", "t", "tru e",
                                   "on1", "1 1", "yes please", "\u200b1"])
async def test_with_the_dial_off_it_reads_and_writes_nothing(isolated_db, fake, monkeypatch, value):
    basket = await _approved()
    before = await _stores(basket)
    if value is None:
        monkeypatch.delenv(dial.ENABLED_ENV, raising=False)
    else:
        monkeypatch.setenv(dial.ENABLED_ENV, value)
    real = ledger.database
    monkeypatch.setattr(ledger, "database", _NoDatabase())

    def no_placer():
        raise AssertionError("the job asked for a placer with the dial off")

    monkeypatch.setattr(placing, "placer", no_placer)
    assert await job.run_agent_product_basket_place(now=WINDOW_END) == {"skipped": "dial_off"}
    monkeypatch.setattr(ledger, "database", real)
    assert await _stores(basket) == before, "a store past its window is not expired while the dial is off"


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", " TRUE ", "On", "YES"])
async def test_with_the_dial_plainly_on_it_runs_as_before(isolated_db, monkeypatch, value):
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    monkeypatch.setenv(dial.ENABLED_ENV, value)
    basket = await _approved()
    assert await job.run_agent_product_basket_place(now=WINDOW_END) == {
        "placer": False, "basket_finished": 1, "store_skipped": 2}
    assert await _stores(basket) == ("finished", [("skipped", "approval_expired", None)] * 2)


async def test_its_own_off_switch_still_wins_with_the_dial_on(isolated_db, monkeypatch):
    monkeypatch.setenv(job.DISABLED_ENV, "1")
    monkeypatch.setattr(ledger, "database", _NoDatabase())
    assert await job.run_agent_product_basket_place(now=WINDOW_END) == {"skipped": "disabled"}


async def test_the_job_and_the_routes_read_the_one_dial(isolated_db, monkeypatch):
    """Not a copy: whatever services.agent_basket_dial answers, the routes and the job both follow."""
    from fastapi import FastAPI

    import routes.agent_product_baskets as route

    assert route.ENABLED_ENV == dial.ENABLED_ENV == "AGENT_PRODUCT_BASKET_ENABLED"
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    monkeypatch.setenv(dial.ENABLED_ENV, "1")
    monkeypatch.setattr(dial, "is_enabled", lambda: False)
    assert route.mount(FastAPI()) is False
    assert await job.run_agent_product_basket_place(now=WINDOW_END) == {"skipped": "dial_off"}
    monkeypatch.delenv(dial.ENABLED_ENV)
    monkeypatch.setattr(dial, "is_enabled", lambda: True)
    assert route.mount(FastAPI()) is True
    assert (await job.run_agent_product_basket_place(now=WINDOW_END))["placer"] is False


async def test_an_agent_the_purchase_access_gate_refuses_opens_nothing_and_its_stores_leave(isolated_db, fake, gate):
    """A suspended (or never approved) agent: its buyer's approved basket opens no store, uncharged."""
    basket = await _approved()
    gate.open = False
    result = await job.run_agent_product_basket_place(now=1_300)
    assert gate.asked == [basket["agent_id"]] * 2, "asked at the moment of each open"
    assert not [c for c in fake.calls if c[0] == "open"]
    assert result["store_skipped"] == 2
    assert await _stores(basket) == ("finished", [("skipped", "not_available", None)] * 2)


async def test_a_capped_starter_agent_opens_only_what_its_caps_allow_and_off_they_refuse_nothing(isolated_db, fake,
                                                                                             monkeypatch):
    """starter_caps.enforce, with each store's approved limit as its spend (baskets are USD only). Only while
    AGENT_STARTER_CAPS_ENABLED is on; off, the same agent opens both stores."""
    from services.payment_orchestration import purchase_access, starter_caps

    monkeypatch.setattr(purchase_access, "starter", lambda agent_id: True)  # approved by the table, caps not lifted
    monkeypatch.setattr(purchase_access, "current_environment", lambda: "production")
    monkeypatch.setenv(starter_caps.SPEND_ENV, "USD:2000")  # store 1's limit is 2240, store 2's 1920
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")
    basket = await _approved()
    fake.opens = {1: placing.Opened(_PURCHASE_1), 2: placing.Opened(_PURCHASE_2)}
    await job.run_agent_product_basket_place(now=1_300)
    assert [c[1] for c in fake.calls if c[0] == "open"] == [2]
    assert await _stores(basket) == ("placing", [("skipped", "agent_daily_limit_reached", None),
                                                 ("placing", None, None)])

    monkeypatch.setenv(starter_caps.ENABLED_ENV, "false")
    other = await _approved(client_reference="chat-42/basket-2")
    fake.opens = {1: placing.Opened("ap_" + "3" * 24), 2: placing.Opened("ap_" + "4" * 24)}
    fake.calls.clear()
    await job.run_agent_product_basket_place(now=1_400)
    assert sorted(c[1] for c in fake.calls if c[0] == "open") == [1, 2], "switch off: nothing refused"
    assert (await _stores(other))[1] == [("placing", None, None)] * 2


async def test_pilot_stop_blocks_new_stores_but_still_polls_an_open_purchase(isolated_db, fake, monkeypatch):
    import json
    basket = await _approved()
    monkeypatch.delenv("MCP_PILOT_BUYERS_JSON", raising=False)
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[basket["agent_id"], "custom", "pilot_open", 1]]))
    fake.opens[1] = placing.Opened(_PURCHASE_1)
    await job.run_agent_product_basket_place(now=1_300)
    fake.calls.clear()
    monkeypatch.setenv("MCP_AGENT_ROLLOUT_JSON", json.dumps([[basket["agent_id"], "custom", "off", 1]]))
    await job.run_agent_product_basket_place(now=1_310)
    assert [call[0] for call in fake.calls] == ["outcome"]
    assert (await _stores(basket))[1][1] == ("skipped", "not_available", None)
