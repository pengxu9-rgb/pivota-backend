"""A2A_RAIL_STOP_BEFORE_CHECKOUT (services/payment_orchestration/a2a_rail, rule 9), through the real client and worker against the
fake provider of tests/test_a2a_rail_checkout.py: outside production a purchase takes the real path up to the card it would
send, and nothing goes to the checkout or to a store."""
import logging
from unittest.mock import AsyncMock

import pytest

import jobs.a2a_rail_purchase_poll as job
from services.payment_orchestration import a2a_rail, a2a_rail_worker as worker, guest_cart
from tests import test_a2a_mc_agentpay as mc, test_a2a_rail_checkout as base
from tests.test_a2a_rail_checkout import _db, _dials, _state_method  # noqa: F401 - the autouse fixtures

pytestmark = base.pytestmark
VISA_PAID, POLL, SETUP, CONFIRM = ("payment.visa-action-required#paid", "payment.await#poll", "checkout.setup#submit",
                                   "checkout.confirm#confirm")
STOPPED = "checkout_card_unavailable:stopped_before_checkout"


@pytest.fixture
def stop(monkeypatch):
    monkeypatch.setenv(a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV, "1")

    async def never(req):
        raise AssertionError("a cart was asked for")

    monkeypatch.setattr(guest_cart, "resolve", never)


async def _ended(rail, pid, sent):
    assert await base._step(rail, pid) == "failed"
    row = await base._row(pid)
    assert rail.actions() == sent
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("failed", STOPPED, None)
    assert not worker.held_for_a_person(row) and not worker.may_be_paid(row)
    assert base.DPAN not in await base._stored_text()


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("first", ["the token", "the page to poll"])
async def test_a_visa_ends_right_before_the_checkout(stop, monkeypatch, caplog, first, cart):
    # The synthetic purchase ID deliberately contains the fixture DAVV (CI shard 9).
    monkeypatch.setattr(base.ledger, "new_purchase_id", lambda: "ap_579897151f1f4a9f801b125f")
    pid = await base._approving()
    if cart:  # an item whose cart we would build at the store
        monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=None))
        await base.database.execute("UPDATE a2a_rail_purchases SET product_key = :k WHERE id = :i",
                                    {"k": guest_cart.FORM_PREFIX + "post.fixture:123", "i": pid})
    if first == "the page to poll":
        assert await base._step(base.Rail().on(VISA_PAID, base._await()), pid) == "waiting_on_buyer"
    key = VISA_PAID if first == "the token" else POLL
    with caplog.at_level(logging.WARNING):
        await _ended(base.Rail().on(key, base._token_result()), pid, [key])
    _check_stop_log(caplog.text, pid)


def _check_stop_log(text, pid):
    warning = f"approved token not relayable purchase={pid} reason=stopped_before_checkout"
    assert warning in text
    # Exempt only the known ID in the one expected warning. Scan the rest verbatim.
    checked = text.replace(warning, warning.replace(pid, "<purchase>"), 1)
    for secret in (base.DPAN, base.DAVV, "ptk_1", base.EMAIL):
        assert secret not in checked


async def test_a_davv_beside_the_expected_purchase_id_is_still_a_leak():
    pid = "ap_579897151f1f4a9f801b125f"
    warning = f"approved token not relayable purchase={pid} reason=stopped_before_checkout"
    _check_stop_log(warning, pid)
    with pytest.raises(AssertionError):
        _check_stop_log(f"{warning} cvv={base.DAVV}", pid)


async def test_the_buyer_may_buy_the_same_item_again(stop):
    first = await base._approving()
    await _ended(base.Rail().on(VISA_PAID, base._token_result()), first, [VISA_PAID])
    row = await base._row(first)
    assert await worker.purchase_in_progress(
        agent_id=row["agent_id"], owner=row["agent_user_ref_hash"], merchant_domain=row["merchant_domain"],
        checkout_url=row["checkout_url"], product_key=row["product_key"], variant_title=row["variant_title"]) is None
    second = await base._approving()
    assert second != first
    await _ended(base.Rail().on(VISA_PAID, base._token_result()), second, [VISA_PAID])  # not ended as a duplicate


@pytest.mark.parametrize("first", ["the token", "its status alone"])
async def test_a_mastercard_too_also_when_its_token_is_fetched(stop, monkeypatch, first):
    pid = await mc.approval(monkeypatch)
    await base._ago("state_entered_at", 31, pid)
    if first == "the token":
        await _ended(base.Rail().on(mc.PAID, mc.token()), pid, [mc.PAID])
    else:
        assert await base._step(base.Rail().on(mc.PAID, base._await()), pid) == "waiting_on_buyer"
        await _ended(base.Rail().on(POLL, base._await(status="ACTIVE")).on(mc.PAID, mc.token()), pid, [POLL, mc.PAID])


@pytest.mark.parametrize("answer,code", [
    (base._token_result(network_token=False), "checkout_card_unavailable:network_token_missing"),
    (base._token_result(network_token=base._network_token(cvv="")), "checkout_card_unavailable:davv_missing"),
    (base._token_result(status="FAILED"), "token_failed"),
])
async def test_the_code_says_that_the_approval_could_have_paid(stop, answer, code):
    """Whatever is missing before that is named as ever, never as the stop."""
    pid = await base._approving()
    rail = base.Rail().on(VISA_PAID, answer)
    assert await base._step(rail, pid) == "failed" and rail.actions() == [VISA_PAID]
    assert (await base._row(pid))["last_error_code"] == code


async def test_the_limit_checkout_has_no_way_around_it(monkeypatch):
    """A purchase paid from a stored limit goes to the checkout through a relay of its own."""
    monkeypatch.setenv(a2a_rail.VIC_CHECKOUT_ENABLED_ENV, "1")
    assert not a2a_rail.limit_checkout_refused_in_production()
    monkeypatch.setenv(a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV, "1")
    assert a2a_rail.limit_checkout_refused_in_production()
    provider, drawn = base.Rail(), AsyncMock()
    client = base._client(provider)
    with pytest.raises(a2a_rail.CheckoutStepRefused):
        await client.relay_credential_to_checkout(
            member_id=base.MEMBER, checkout_context_id=client.context_for(base.MEMBER, "ap_x_c"), setup=base._setup(),
            read_credential=drawn)
    assert provider.sent == [] and not drawn.await_count
    assert worker._limit_relay_problem({"currency": "USD"}) == worker.LIMIT_REFUSED_PRODUCTION  # back to the card choice


async def test_an_approval_that_is_still_open_goes_on_waiting(stop):
    pid = await base._approving()
    assert await base._step(base.Rail().on(VISA_PAID, base._await()), pid) == "waiting_on_buyer"


async def test_in_production_the_setting_does_nothing(monkeypatch):
    monkeypatch.setenv(a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV, "1")
    pid = await base._approving()
    monkeypatch.setattr(a2a_rail, "_platform_is_production", lambda: True)
    assert not a2a_rail.stops_before_checkout()
    rail = base._approved(base.Rail())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [VISA_PAID, SETUP, CONFIRM]


@pytest.mark.parametrize("value", [None, "", " ", "0", "false", "No", "OFF"])
async def test_off_the_purchase_goes_on_as_ever(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV, value)
    pid = await base._approving()
    rail = base._approved(base.Rail())
    assert await base._step(rail, pid) == "placing" and rail.actions() == [VISA_PAID, SETUP, CONFIRM]


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", "ture", "2", "stop"])
def test_any_other_value_stops_it_outside_production_only(monkeypatch, value):
    """A typing mistake must not send a test on to a store."""
    monkeypatch.setenv(a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV, value)
    assert a2a_rail.stops_before_checkout()
    monkeypatch.setattr(a2a_rail, "_platform_is_production", lambda: True)
    assert not a2a_rail.stops_before_checkout()


@pytest.mark.parametrize("value,production,said", [("1", False, 1), ("1", True, 0), ("0", False, 0), (None, False, 0)])
def test_the_worker_says_once_that_it_is_on(monkeypatch, caplog, value, production, said):
    monkeypatch.setattr(job, "_client", None)
    monkeypatch.setattr(a2a_rail, "from_env", lambda: object())
    monkeypatch.setattr(a2a_rail, "_platform_is_production", lambda: production)
    if value is not None:
        monkeypatch.setenv(a2a_rail.A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV, value)
    with caplog.at_level(logging.WARNING):
        assert job._get_client() is job._get_client()
    assert [r.getMessage() for r in caplog.records if "A2A_RAIL_STOP_BEFORE_CHECKOUT is on" in r.getMessage()] == [
        "a2a_rail_purchase_poll: A2A_RAIL_STOP_BEFORE_CHECKOUT is on: an approved purchase ends before its cart and its "
        "checkout, nothing reaches a store"] * said
