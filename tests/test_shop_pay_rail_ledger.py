"""db/shop_pay_rail_ledger: the Shop Pay rail's purchases (ADR-036), on SQLite.

The money rules in the module docstring, each driven through the module's own writers, and each CHECK driven by a
raw write that goes around them. The same file's Postgres arm (migration 316 against the boot heal, the CHECKs on
PG, dump and restore) is tests/test_shop_pay_rail_ledger_postgres.py.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
import db.shop_pay_rail_ledger as ledger  # noqa: E402
from services.payment_orchestration import rails  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is the _postgres file")

AGENT = "agent_shoppay_test"
OWNER = "a" * 64
OTHER_OWNER = "b" * 64
FP = "f" * 64
OTHER_FP = "e" * 64
LABEL = "Shop Pay · Visa ending 4242"
TOKEN_CT = "tc1.k1.c2VhbGVk"
FUTURE = datetime(2999, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in ("shop_pay_purchases", "shop_pay_rail_worker_heartbeat", "shop_pay_rail_stops"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    yield


async def _open(**kw):
    args = dict(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
                checkout_url="https://brand.example/cart/123:1", market="US", currency="USD",
                our_price_minor=4650, product_name="Glow Serum", consent_version="v1")
    args.update(kw)
    return await ledger.create_purchase(**args)


async def _claimed(row, worker="w1"):
    target = None
    for got in await ledger.claim_due_purchases(worker, limit=50):
        if got["id"] == row["id"]:
            target = got
        else:
            await ledger.release_claim(got["id"], worker)
    assert target is not None, "the purchase was not claimable"
    return target


async def _to(row, to_state, worker="w1", **fields):
    got = await ledger.transition_as_holder(row["id"], worker, from_states=[row["state"]], to_state=to_state, **fields)
    assert got is not None, (row["state"], to_state)
    return got


async def _awaiting_pay(worker="w1"):
    """A purchase claimed by `worker`, with its checkout recorded, waiting for the buyer's Pay tap."""
    row = await _claimed(await _open(), worker)
    row = await _to(row, "awaiting_shop_login", worker, buyer_action_kind="wallet_sign_in")
    row = await _to(row, "building_checkout", worker)
    assert await ledger.record_checkout_once_as_holder(row["id"], worker, store_checkout_id="gid_1",
                                                       store_total_minor=5023, store_tax_minor=373)
    return await _to(row, "awaiting_pay", worker, buyer_action_kind="pay_confirm")


async def _tapped(row):
    got = await ledger.record_pay_confirm(row["id"], AGENT, OWNER, total_minor=5023, currency="USD",
                                          instrument_label=LABEL, checkout_fingerprint=FP, terms_version="t1")
    assert got is not None
    return got


async def _raw(sql, **values):
    await database.execute(sql, values)


async def _refused_by_a_check(sql, **values):
    """Refused by the schema: a CHECK, or the guard trigger (it runs BEFORE the row's CHECKs, for the moves a CHECK
    cannot see)."""
    with pytest.raises(Exception) as caught:
        await _raw(sql, **values)
    assert any(word in str(caught.value) for word in ("CHECK constraint failed", "shop_pay_purchases guard")), \
        caught.value


# ── the map ──────────────────────────────────────────────────────────────────────────────────────


def test_the_state_machine():
    assert set(ledger.ALLOWED_TRANSITIONS) == ledger.PURCHASE_STATES
    for state in ledger.TERMINAL_STATES:
        assert ledger.ALLOWED_TRANSITIONS[state] == frozenset()
    # Once the complete has begun, only the store's answer ends it.
    assert ledger.ALLOWED_TRANSITIONS["completing"] == {"completed", "failed"}
    # completing is entered from awaiting_pay only.
    assert {s for s, to in ledger.ALLOWED_TRANSITIONS.items() if "completing" in to} == {"awaiting_pay"}
    assert set(ledger.POLLABLE_STATES) == ledger.PURCHASE_STATES - ledger.TERMINAL_STATES


def test_every_ledger_state_has_a_unified_state_and_the_rail_its_prefix():
    assert set(rails.SHOP_PAY_STATE_MAP) == ledger.PURCHASE_STATES
    assert rails.RAIL_EXECUTOR[ledger.RAIL] == ledger.EXECUTOR
    assert rails.RAIL_ID_PREFIX[ledger.ID_PREFIX] == ledger.RAIL
    assert ledger.new_purchase_id().startswith(ledger.ID_PREFIX)
    # The buyer's steps are named per rail; every kind the ledger may store is one of them.
    assert set(rails.RAIL_BUYER_ACTION_KIND[ledger.RAIL].values()) == set(ledger.BUYER_ACTION_KINDS)


def test_idempotency_keys_are_derived_from_the_id():
    pid = ledger.new_purchase_id()
    assert ledger.create_idempotency_key(pid) == f"pvt-{pid}-create"
    assert ledger.complete_idempotency_key(pid) == f"pvt-{pid}-complete"
    for bad in ("ap_" + "0" * 24, pid + "\n", pid.upper(), None):
        with pytest.raises(ValueError):
            ledger.complete_idempotency_key(bad)


# ── create ───────────────────────────────────────────────────────────────────────────────────────


async def test_create_opens_with_no_buyer_contact_anywhere():
    row = await _open()
    assert row["state"] == "opened" and row["id"].startswith("sp_") and row["next_poll_at"] is not None
    columns = {r["name"] for r in await database.fetch_all("PRAGMA table_info(shop_pay_purchases)")}
    assert not {c for c in columns if any(w in c for w in ("email", "phone", "address", "contact"))}, columns


@pytest.mark.parametrize("over", [
    {"checkout_url": "http://brand.example/cart/1:1"},
    {"checkout_url": "https://other.example/cart/1:1"},
    {"checkout_url": "https://user@brand.example/cart/1:1"},
    {"merchant_domain": "brand"},
    {"market": "us"}, {"market": "USA"},
    {"currency": "usd"},
    {"our_price_minor": 0}, {"our_price_minor": True},
    {"quantity": 0}, {"quantity": 100},
    {"agent_user_ref_hash": ""},
    {"consent_version": "v 1"},
])
async def test_create_refuses_what_it_cannot_store(over):
    with pytest.raises(ValueError):
        await _open(**over)


# ── transitions ──────────────────────────────────────────────────────────────────────────────────


async def test_completing_is_never_reached_by_a_plain_transition():
    row = await _awaiting_pay()
    with pytest.raises(ValueError):
        await ledger.transition_as_holder(row["id"], "w1", from_states=["awaiting_pay"], to_state="completing")


@pytest.mark.parametrize("to_state", ["refused", "expired", "awaiting_pay", "opened"])
async def test_from_completing_only_the_stores_answer(to_state):
    with pytest.raises(ValueError):
        await ledger.transition_as_holder("sp_" + "0" * 24, "w1", from_states=["completing"], to_state=to_state)


async def test_a_transition_needs_the_claim_and_the_state():
    row = await _claimed(await _open())
    assert await ledger.transition_as_holder(row["id"], "w2", from_states=["opened"], to_state="awaiting_shop_login") is None
    assert await ledger.transition_as_holder(
        row["id"], "w1", from_states=["building_checkout"], to_state="awaiting_pay") is None
    assert (await ledger.get_purchase_internal(row["id"]))["state"] == "opened"


async def test_only_an_authenticate_step_carries_a_url():
    row = await _claimed(await _open())
    with pytest.raises(ValueError):
        await ledger.transition_as_holder(row["id"], "w1", from_states=["opened"], to_state="awaiting_shop_login",
                                          buyer_action_kind="wallet_sign_in", buyer_action_url="https://shop.app/x")
    with pytest.raises(TypeError):
        await ledger.transition_as_holder(row["id"], "w1", from_states=["opened"], to_state="awaiting_shop_login",
                                          buyer_token_ciphertext=TOKEN_CT)


# ── one checkout, one tap, one complete ─────────────────────────────────────────────────────────


async def test_the_checkout_is_recorded_once():
    row = await _claimed(await _open())
    row = await _to(row, "awaiting_shop_login")
    # Not before building_checkout.
    assert await ledger.record_checkout_once_as_holder(row["id"], "w1", store_checkout_id="gid_0",
                                                       store_total_minor=1) is None
    row = await _to(row, "building_checkout")
    first = await ledger.record_checkout_once_as_holder(row["id"], "w1", store_checkout_id="gid_1",
                                                        store_total_minor=5023)
    assert first["store_checkout_id"] == "gid_1"
    assert await ledger.record_checkout_once_as_holder(row["id"], "w1", store_checkout_id="gid_2",
                                                       store_total_minor=5023) is None
    assert (await ledger.get_purchase_internal(row["id"]))["store_checkout_id"] == "gid_1"


async def test_the_pay_tap_is_the_buyers_own_and_is_stored_column_by_column():
    row = await _awaiting_pay()
    kw = dict(total_minor=5023, currency="USD", instrument_label=LABEL, checkout_fingerprint=FP, terms_version="t1")
    assert await ledger.record_pay_confirm(row["id"], "agent_other", OWNER, **kw) is None
    assert await ledger.record_pay_confirm(row["id"], AGENT, OTHER_OWNER, **kw) is None
    got = await ledger.record_pay_confirm(row["id"], AGENT, OWNER, **kw)
    assert (got["pay_total_minor"], got["pay_currency"], got["pay_instrument_label"],
            got["pay_checkout_fingerprint"], got["pay_terms_version"]) == (5023, "USD", LABEL, FP, "t1")
    assert got["pay_confirmed_at"] is not None
    for bad in ({"instrument_label": "<b>x</b>"}, {"checkout_fingerprint": "F" * 64}, {"total_minor": 0}):
        with pytest.raises(ValueError):
            await ledger.record_pay_confirm(row["id"], AGENT, OWNER, **{**kw, **bad})


async def test_the_complete_begins_once_for_the_version_the_buyer_tapped():
    row = await _awaiting_pay()
    # No tap yet: do not send.
    assert await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=FP) is None
    await _tapped(row)
    # The buyer confirmed another version of the checkout: do not send.
    assert await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=OTHER_FP) is None
    # Another worker: do not send.
    assert await ledger.begin_complete_as_holder(row["id"], "w2", checkout_fingerprint=FP) is None
    got = await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=FP)
    assert got["state"] == "completing" and got["complete_started_at"] is not None
    assert got["buyer_action_kind"] is None
    # Never twice.
    assert await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=FP) is None
    # A second tap after the journal changes nothing.
    assert await ledger.record_pay_confirm(row["id"], AGENT, OWNER, total_minor=1, currency="USD",
                                           instrument_label=LABEL, checkout_fingerprint=OTHER_FP,
                                           terms_version="t1") is None


async def test_after_the_journal_there_is_no_refusal_or_expiry():
    row = await _awaiting_pay()
    await _tapped(row)
    row = await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=FP)
    # The writer refuses the pair; a raw write is refused by the CHECK.
    for state in ("refused", "expired", "awaiting_pay"):
        await _refused_by_a_check("UPDATE shop_pay_purchases SET state = :s WHERE id = :id", s=state, id=row["id"])
    done = await _to(row, "completed", merchant_order_id="gid_order_1")
    assert done["state"] == "completed" and done["terminal_at"] is not None


async def test_a_refusal_racing_the_journal_is_a_lost_write():
    """The refusal was decided from a read taken before the journal: the row is not refused."""
    row = await _awaiting_pay()
    await _tapped(row)
    await ledger.begin_complete_as_holder(row["id"], "w1", checkout_fingerprint=FP)
    got = await ledger.transition_as_holder(row["id"], "w1", from_states=["awaiting_pay"], to_state="refused",
                                            refusal_reason="price_changed")
    assert got is None
    assert (await ledger.get_purchase_internal(row["id"]))["state"] == "completing"


# ── the CHECKs, around the writers ───────────────────────────────────────────────────────────────


async def test_the_guard_and_the_tightened_checks_refuse_the_moves_the_review_found():
    """The SQLite side of tests/test_shop_pay_rail_ledger_postgres.py's proof (F4 of the 12-11 review)."""
    live = await _awaiting_pay()
    await _tapped(live)
    other = await _open(checkout_url="https://brand.example/cart/2:1")
    await _refused_by_a_check("UPDATE shop_pay_purchases SET store_checkout_id = 'gid_9' WHERE id = :id", id=live["id"])
    with pytest.raises(Exception, match="UNIQUE constraint failed"):
        await _raw("UPDATE shop_pay_purchases SET store_checkout_id = 'gid_1' WHERE id = :id", id=other["id"])
    await _refused_by_a_check("UPDATE shop_pay_purchases SET state = 'failed' WHERE id = :id", id=other["id"])
    await _refused_by_a_check("UPDATE shop_pay_purchases SET terminal_at = CURRENT_TIMESTAMP WHERE id = :id",
                              id=other["id"])
    live = await ledger.begin_complete_as_holder(live["id"], "w1", checkout_fingerprint=FP)
    for column in ("pay_checkout_fingerprint", "pay_total_minor", "pay_currency"):
        await _refused_by_a_check(f"UPDATE shop_pay_purchases SET {column} = NULL WHERE id = :id", id=live["id"])
    for state in ("refused", "awaiting_pay"):
        await _refused_by_a_check("UPDATE shop_pay_purchases SET state = :s, complete_started_at = NULL WHERE id = :id",
                                  s=state, id=live["id"])
    done = await _to(live, "completed", merchant_order_id="gid_order_1")
    await _refused_by_a_check("UPDATE shop_pay_purchases SET state = 'failed' WHERE id = :id", id=done["id"])
    await _refused_by_a_check("UPDATE shop_pay_purchases SET state = 'completing', terminal_at = NULL WHERE id = :id",
                              id=done["id"])
    # A checkout a complete was sent for stays on its row (SQLite has no session setting: the scrub's exception is
    # Postgres-only), and an ended row takes no checkout.
    await _refused_by_a_check("UPDATE shop_pay_purchases SET store_checkout_id = NULL WHERE id = :id", id=done["id"])
    await _raw("UPDATE shop_pay_purchases SET store_checkout_id = 'gid_5' WHERE id = :id", id=other["id"])
    await _raw("UPDATE shop_pay_purchases SET state = 'expired', terminal_at = CURRENT_TIMESTAMP, "
               "buyer_token_ciphertext = NULL WHERE id = :id", id=other["id"])
    await _refused_by_a_check("UPDATE shop_pay_purchases SET store_checkout_id = 'gid_6' WHERE id = :id",
                              id=other["id"])
    # Cleared from an ended row no complete was sent for: the staging scrub's change.
    await _raw("UPDATE shop_pay_purchases SET store_checkout_id = NULL WHERE id = :id", id=other["id"])
    assert (await ledger.get_purchase_internal(other["id"]))["store_checkout_id"] is None
    await _refused_by_a_check("UPDATE shop_pay_purchases SET store_checkout_id = 'gid_5' WHERE id = :id",
                              id=other["id"])


def test_the_scrub_sets_the_one_setting_the_guard_reads():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts/ops/reap_staging_preflight.py"
    spec = importlib.util.spec_from_file_location("reap_staging_preflight_setting_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._SHOP_PAY_SCRUB_SETTING == f"SET LOCAL {ledger.SCRUB_CLEARS_CHECKOUTS_SETTING} = 'on'"
    # Read through coalesce: an unset setting is NULL, and NULL in the exception would let every clear through.
    assert f"coalesce(current_setting('{ledger.SCRUB_CLEARS_CHECKOUTS_SETTING}', true), '') = 'on'" in \
        ledger._GUARD_FUNCTION_PG


async def test_the_checks_refuse_what_the_writers_never_write():
    row = await _awaiting_pay()
    bad = [
        # completing without the journal, the checkout or the tap
        "UPDATE shop_pay_purchases SET state = 'completing' WHERE id = :id",
        # a journal stamp outside completing/completed/failed
        "UPDATE shop_pay_purchases SET complete_started_at = CURRENT_TIMESTAMP WHERE id = :id",
        # completed with no journal
        "UPDATE shop_pay_purchases SET state = 'completed' WHERE id = :id",
        # an ended row holding the buyer's token
        "UPDATE shop_pay_purchases SET buyer_token_ciphertext = 'tc1.k.x', terminal_at = CURRENT_TIMESTAMP "
        "WHERE id = :id",
        "UPDATE shop_pay_purchases SET buyer_action_kind = 'click_here' WHERE id = :id",
        "UPDATE shop_pay_purchases SET state = 'paying' WHERE id = :id",
    ]
    for sql in bad:
        await _refused_by_a_check(sql, id=row["id"])
    assert (await ledger.get_purchase_internal(row["id"]))["state"] == "awaiting_pay"


# ── the token ends with the purchase, and never leaves through the owner read ───────────────────


@pytest.mark.parametrize("ending", ["expired", "refused", "failed"])
async def test_every_ending_clears_the_buyers_token(ending):
    row = await _awaiting_pay()
    await _raw("UPDATE shop_pay_purchases SET buyer_token_ciphertext = :t, buyer_token_expires_at = :e WHERE id = :id",
               t=TOKEN_CT, e="2999-01-01 00:00:00", id=row["id"])
    assert (await ledger.get_purchase_internal(row["id"]))["buyer_token_ciphertext"] == TOKEN_CT
    got = await _to(row, ending, last_error_code="test_ending")
    assert got["buyer_token_ciphertext"] is None and got["buyer_token_expires_at"] is None
    assert got["claimed_by"] is None and got["buyer_action_kind"] is None and got["terminal_at"] is not None


async def test_the_owner_read_is_scoped_and_drops_the_token():
    row = await _awaiting_pay()
    await _raw("UPDATE shop_pay_purchases SET buyer_token_ciphertext = :t WHERE id = :id", t=TOKEN_CT, id=row["id"])
    mine = await ledger.get_purchase_for_owner(row["id"], AGENT, OWNER)
    assert mine["id"] == row["id"] and "buyer_token_ciphertext" not in mine
    assert await ledger.get_purchase_for_owner(row["id"], AGENT, OTHER_OWNER) is None
    assert await ledger.get_purchase_for_owner(row["id"], "agent_other", OWNER) is None
    assert await ledger.get_purchase_for_owner("ap_" + row["id"][3:], AGENT, OWNER) is None


# ── the claim and the heartbeat ──────────────────────────────────────────────────────────────────


async def test_a_held_purchase_is_not_claimed_twice_and_waiting_on_the_buyer_costs_no_attempt():
    row = await _claimed(await _open())
    assert row["attempts"] == 1
    assert [r["id"] for r in await ledger.claim_due_purchases("w2")] == []
    row = await _to(row, "awaiting_shop_login", buyer_action_kind="wallet_sign_in")
    assert await ledger.release_claim(row["id"], "w2") is None
    released = await ledger.release_claim(row["id"], "w1", last_error_code="waiting_on_buyer")
    assert released["claimed_by"] is None and released["state_entered_at"] == row["state_entered_at"]
    again = await _claimed(released, "w2")
    assert again["attempts"] == 1


async def test_a_future_poll_and_an_ended_row_are_not_claimed():
    later = await _claimed(await _open())
    await ledger.release_claim(later["id"], "w1", next_poll_at=FUTURE)
    ended = await _claimed(await _open())
    await _to(ended, "refused", refusal_reason="market_unsupported")
    assert await ledger.claim_due_purchases("w3") == []


async def test_the_heartbeat():
    assert await ledger.worker_is_alive() is False
    await ledger.record_worker_heartbeat()
    await ledger.record_worker_heartbeat()
    assert await ledger.worker_is_alive() is True
    assert len(await database.fetch_all("SELECT * FROM shop_pay_rail_worker_heartbeat")) == 1
