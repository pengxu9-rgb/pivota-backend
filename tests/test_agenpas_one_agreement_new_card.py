"""One agreement for a new card (`also: "card_binding"` on the approval's consent; the owner's decision, 2026-12-23): offered only
while the buyer chooses a card on the A2A rail, and recorded as both steps' consents or as neither. On SQLite, over the REAL
app, with the consent gate's own fixtures; the transaction on Postgres is in tests/test_agenpas_one_agreement_new_card_postgres.py.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
import routes.agent_internal_commerce_purchases as internal_routes  # noqa: E402
from services.payment_orchestration import purchase_consent  # noqa: E402

# The gate's fixtures (autouse) and helpers; never a test function, so nothing is collected twice.
from tests.test_agenpas_consent_gate import (  # noqa: E402,F401
    AGENT, FUTURE, INTERNAL, READ_KEY, URLS, WRITE_KEY, _a2a, _db, _env, _internal, _mounted, _no_network, _offer, _post, _reap,
    _refused, _request, _rows, gate,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs from the _postgres file")

CARDS = [{"id": "pm_newest", "network": "visa", "last4": "4242", "added_at": "2026-11-20T00:00:00Z"},
         {"id": "pm_older", "network": "visa", "last4": "1881", "added_at": "2026-10-02T00:00:00Z"}]
BOTH = [("approval", 1), ("card_binding", 0)]


@pytest.fixture
def picker(gate):  # noqa: F811
    gate.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    return gate


async def _choosing(**columns) -> str:
    return await _a2a("quoting", card_options=a2a_ledger.card_options_text(CARDS), payment_method_id="pm_newest",
                      last_error_code="card_choice_required", buyer_action_expires_at=FUTURE, **columns)


def _both(rail_id, **kw):
    return {**_offer(rail_id, "approval", **kw), "also": "card_binding"}


async def _steps():
    return sorted((r["step"], r["approval_epoch"]) for r in await _rows())


async def _block(rail_id):
    """The read's consent block; always there for these purchases, so "not offered" is never an empty answer."""
    ensure = purchases.ensure_reap_parent if rail_id.startswith("rp_") else purchases.ensure_a2a_parent
    await ensure(rail_id, basis="backfill")
    return (await _internal(rail_id)).json()["consent"]


async def test_the_read_offers_it_and_one_write_records_both_steps(picker):
    rail_id = await _choosing()
    block = await _block(rail_id)
    assert (block["step"], block["satisfied"], block["also"]) == ("approval", False, "card_binding")
    first = await _post(rail_id, _both(rail_id))
    assert first.status_code == 201, first.text
    assert first.json()["also"] == "card_binding" and first.json()["consent"]["step"] == "approval"
    rows = {r["step"]: r for r in await _rows()}
    assert await _steps() == BOTH
    same = ("agent_id", "rail", "rail_purchase_id", "purchase_id", "terms_version", "privacy_version", "terms_url",
            "privacy_url", "evidence", "offer_issued_at")
    assert [rows["approval"][k] for k in same] == [rows["card_binding"][k] for k in same]
    # As the card step's own consent: it names the rail's card-side ref; the approval's names none.
    member = (await a2a_ledger.get_purchase_internal(rail_id))["member_id"]
    assert (rows["card_binding"]["rail_buyer_ref"], rows["approval"]["rail_buyer_ref"]) == (member, None)
    again = await _post(rail_id, _both(rail_id))
    assert again.status_code == 200 and again.json()["created"] is False and await _steps() == BOTH
    assert "also" not in await _block(rail_id)


async def test_then_the_new_cards_page_comes_without_terms_of_its_own_and_not_without_it(picker):
    for body, seen in ((_both, True), (lambda r: _offer(r, "approval"), False)):
        rail_id = await _choosing()
        assert (await _post(rail_id, body(rail_id))).status_code == 201
        asked = await _request("POST", f"{INTERNAL}/{rail_id}/card-choice", agent=False, json={"new_card": True},
                               headers={"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT})
        assert asked.status_code == 200, asked.text
        # What the worker writes when the card page is there.
        await database.execute(
            "UPDATE a2a_rail_purchases SET state = 'needs_payment_method', buyer_action_kind = 'card_binding', "
            "buyer_action_url = :u, buyer_action_expires_at = :d WHERE id = :i", {"u": URLS["A_bind"], "d": FUTURE, "i": rail_id})
        read = await _internal(rail_id)
        assert (URLS["A_bind"] in read.text) is seen
        assert (read.json()["consent"]["step"], read.json()["consent"]["satisfied"]) == ("card_binding", seen)


async def test_without_it_the_approval_is_recorded_alone_as_before(picker):
    rail_id = await _choosing()
    answer = await _post(rail_id, _offer(rail_id, "approval"))
    assert answer.status_code == 201 and set(answer.json()) == {"created", "consent"}
    assert await _steps() == [("approval", 1)]


@pytest.mark.parametrize("columns", [
    {"card_confirmed_at": "2026-12-01 00:00:00"}, {"card_new_requested_at": "2026-12-01 00:00:00"}, {"payment_token_id": "ptk_1"},
])
async def test_once_a_card_is_settled_it_is_neither_offered_nor_taken(picker, columns):
    rail_id = await _choosing(**columns)
    assert "also" not in await _block(rail_id)
    await _refused(rail_id, _both(rail_id), 409, "consent_stale")
    assert await _rows() == []


async def test_an_approval_with_no_card_to_choose_neither_offers_nor_takes_it(picker):
    for rail_id in (await _a2a("quoting"), await _a2a("awaiting_authorization", buyer_action_kind="approval",
                                                      buyer_action_url=URLS["A_approve"], buyer_action_expires_at=FUTURE)):
        assert (await _block(rail_id))["step"] == "approval" and "also" not in await _block(rail_id)
        await _refused(rail_id, _both(rail_id), 409, "consent_stale")
    assert await _rows() == []


async def test_the_reap_rail_never_offers_or_takes_it(picker):
    rail_id = await _reap("R", "quoting")
    assert (await _block(rail_id))["step"] == "approval" and "also" not in await _block(rail_id)
    await _refused(rail_id, _both(rail_id), 409, "consent_stale")
    choice = {"confirmed": False, "new_card": False}
    assert purchase_consent.new_card_step("a2a", "approval", choice, frozenset(), "x") is True
    assert purchase_consent.new_card_step("reap", "approval", choice, frozenset(), "x") is False
    assert purchase_consent.new_card_step("a2a", "card_binding", choice, frozenset(), "x") is False


async def test_the_picker_or_the_gate_off_takes_nothing(picker):
    rail_id = await _choosing()
    body = _both(rail_id)
    picker.delenv(a2a_ledger.CARD_PICKER_ENABLED_ENV)
    assert "also" not in await _block(rail_id)
    await _refused(rail_id, body, 409, "consent_stale")
    picker.setenv(a2a_ledger.CARD_PICKER_ENABLED_ENV, "1")
    picker.delenv(purchase_consent.GATE_ENV)
    await _refused(rail_id, body, 409, "consent_stale")
    assert await _rows() == []


async def test_a_card_step_already_accepted_is_not_asked_for_again(picker):
    rail_id = await _choosing()
    await internal_routes.consents_db.record(
        rail="a2a", rail_purchase_id=rail_id, agent_id=AGENT, step="card_binding", approval_epoch=0, terms_version="t",
        privacy_version="p", terms_url="https://legal.example/terms", privacy_url="https://legal.example/privacy",
        offer_issued_at=purchase_consent.parse_issued_at("2026-12-01T00:00:00Z"))
    assert "also" not in await _block(rail_id)


@pytest.mark.parametrize("both", [False, True])
async def test_a_new_card_from_the_choice_was_never_linked_to_a_browser_so_one_agreement_loses_nothing(picker, both):
    """Browser memory on: the purchase already has a buyer's cards, so asking for one more never moves it to a browser, with
    the card step's own terms (as before) or with one agreement for both."""
    picker.setenv(a2a_ledger.BROWSER_MEMORY_ENABLED_ENV, "1")
    rail_id = await _choosing()
    member = (await a2a_ledger.get_purchase_internal(rail_id))["member_id"]
    assert (await _block(rail_id))["also"] == "card_binding"
    assert (await _post(rail_id, _both(rail_id) if both else _offer(rail_id, "approval"))).status_code == 201
    asked = await _request("POST", f"{INTERNAL}/{rail_id}/card-choice", agent=False, json={"new_card": True},
                           headers={"X-Internal-Key": READ_KEY, "X-Agenpas-Agent-Id": AGENT})
    assert asked.status_code == 200, asked.text
    # The worker goes from the choice to the card page in one write (its kind and url together).
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'needs_payment_method', buyer_action_kind = 'card_binding', "
        "buyer_action_url = :u, buyer_action_expires_at = :d WHERE id = :i", {"u": URLS["A_bind"], "d": FUTURE, "i": rail_id})
    assert "browser_memory" not in (await _internal(rail_id)).json()
    answer = await _post(rail_id, {**_offer(rail_id, "card_binding"), "browser_buyer": "a" * 64})
    assert answer.status_code == (200 if both else 201) and answer.json()["browser"] == "not_offered"
    assert (await a2a_ledger.get_purchase_internal(rail_id))["member_id"] == member
    assert await a2a_ledger.browser_buyer_of(rail_id, AGENT) is None


@pytest.mark.parametrize("change", [{"also": "approval"}, {"also": "shipping_address"}, {"also": True}, {"also": ""}])
async def test_any_other_value_is_refused(picker, change):
    rail_id = await _choosing()
    await _refused(rail_id, {**_both(rail_id), **change}, 400, "consent_refused")
    assert await _rows() == []


async def test_only_the_approvals_offer_carries_it(picker):
    rail_id = await _a2a("needs_payment_method", buyer_action_kind="card_binding", buyer_action_url=URLS["A_bind"],
                         buyer_action_expires_at=FUTURE)
    await _refused(rail_id, {**_offer(rail_id, "card_binding"), "also": "card_binding"}, 400, "consent_refused")
    choosing = await _choosing()
    await _refused(choosing, {**_both(choosing), "offer_id": "0" * 64}, 400, "consent_refused")
    assert await _rows() == []


async def test_a_second_record_that_fails_leaves_neither(picker):
    rail_id = await _choosing()
    real = internal_routes.consents_db.record

    async def failing(**kw):
        if kw["step"] == "card_binding":
            raise RuntimeError("the table went away")
        return await real(**kw)

    with picker.context() as m:
        m.setattr(internal_routes.consents_db, "record", failing)
        assert (await _post(rail_id, _both(rail_id))).status_code == 503
    assert await _rows() == []
    assert (await _post(rail_id, _both(rail_id))).status_code == 201 and await _steps() == BOTH


async def test_a_choice_that_cannot_be_read_records_nothing(picker):
    rail_id = await _choosing()

    async def boom(*a, **k):
        raise RuntimeError("read fault")

    with picker.context() as m:
        m.setattr(a2a_ledger, "get_card_choice_for_owner", boom)
        assert (await _post(rail_id, _both(rail_id))).status_code == 503
    assert await _rows() == []
