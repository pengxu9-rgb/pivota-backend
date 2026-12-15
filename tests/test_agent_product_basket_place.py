"""jobs/agent_product_basket_place.py (ADR-035 D7, phase B2): the placing driver over the real ledger (SQLite or the
PostgreSQL gate) with a fake placer. Without a placer it opens nothing and only expires what ran out of time."""

import pytest

import jobs.agent_product_basket_place as job
from db import agent_product_baskets as ledger
from services import agent_basket_placing as placing
from tests.test_agent_product_baskets_db import _PURCHASE_1, _PURCHASE_2, _approved, isolated_db  # noqa: F401

WINDOW_END = 1_200 + ledger.APPROVAL_SECONDS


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


@pytest.fixture
def fake(monkeypatch):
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
