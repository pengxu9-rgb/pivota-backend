"""Exercise the actual token relay and payment write journal using the offline checkout rail."""
import base64
import json
import os
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from db.database import IS_POSTGRES, database
from services.order_mail import checkout, store
from services.payment_orchestration import a2a_rail_worker as worker
from tests import test_a2a_rail_checkout as rail
from tests.test_a2a_rail_checkout import _db, _dials  # noqa: F401
from tests.test_order_mail_service import DDL

pytestmark = pytest.mark.skipif(
    IS_POSTGRES and not any(marker in os.getenv("DATABASE_URL", "").split("?")[0].rsplit("/", 1)[-1]
                            for marker in ("_test", "dialect_check")),
    reason="Only on disposable test databases",
)

PRODUCT = "shopify_live:v1:sf.100:123"
POLICY = dict(flow="tested_shopify_guest_one_time", final_contact_checked=True,
              sender="orders@merchant.example", support="help@merchant.example", currency="USD",
              merchant="merchant.example", product=PRODUCT, seller="merch_fixture",
              app="agent_w", owners=["h" * 64])


@pytest.fixture
async def pilot(monkeypatch, _db):
    for statement in DDL.read_text().split(";"):
        if statement.strip():
            await database.execute(statement)
    if IS_POSTGRES:
        from tests.store_check_fixtures import one_part
        for path in ("330_agenpaz_seller.sql.disabled", "338_order_mail_choice.sql.disabled"):
            async with database.transaction():
                for statement in one_part(DDL.parent / path):
                    await database.execute(statement)
    else:
        await database.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN order_mail_choice VARCHAR(64)")
    monkeypatch.setenv("ORDER_MAIL_DOMAIN", "relay.invalid")
    monkeypatch.setenv("ORDER_MAIL_KEY", base64.b64encode(b"z" * 32).decode())
    monkeypatch.setenv("ORDER_MAIL_CHECKOUT_ENABLED", "1")
    monkeypatch.setenv("ORDER_MAIL_ENROLL_ENABLED", "1")
    monkeypatch.setenv("ORDER_MAIL_PILOT_POLICY", json.dumps(POLICY))
    monkeypatch.delenv("AGENPAZ_SHOPIFY_CART_API_ENABLED", raising=False)
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_run_condition_unmet", AsyncMock(return_value=None))
    await store.heartbeat(store.Vault.configured())
    pid = await rail._open()
    await database.execute("""UPDATE a2a_rail_purchases SET product_key=:key,agenpaz_seller_id='merch_fixture'
                              WHERE id=:pid""", {"key": PRODUCT, "pid": pid})
    return checkout.Enrollment(pid, "agent_w", "h" * 64, "merchant.example", rail.EMAIL,
                               "verified1", "decision1", store.now(), "notice-v1")


async def approving(pilot):
    pid = pilot.purchase
    await checkout.enroll(pilot)
    alias = await checkout.resolve(await rail._row(pid))
    assert await rail._step(rail.Rail().on("payment.method-view#submit", rail._methods(rail.VISA)), pid) == "method_ready"
    await database.execute("UPDATE a2a_rail_purchases SET order_id=:o, quoted_total_minor=:t WHERE id=:i",
                           {"o": rail.ORDER, "t": rail.TOTAL, "i": pid})
    payments = rail.Rail().on("payment.method-view#submit", rail._methods(rail.VISA))
    payments.on("payment.token-setup#submit", rail._visa_page())
    assert await rail._step(payments, pid) == "approval_page_issued"
    assert alias not in str(payments.sent)
    await rail._ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, pid)
    return alias


def answer(alias, **changes):
    return rail._confirm_with({"shipping": {"email": alias}, "cardBrand": "visa",
                               "guest_checkout": True, **changes})


async def test_route_is_stable_only_shipping_changes_and_purge_continues(pilot, monkeypatch, caplog):
    await checkout.enroll(pilot)
    row = await rail._row(pilot.purchase)
    assert row["buyer_email"] == rail.EMAIL
    alias = await checkout.resolve(row)
    assert alias == await approving(pilot)
    pid = pilot.purchase
    before = await rail._row(pid)
    direct = worker._checkout_setup(before)
    assert direct.shipping["email"] == rail.EMAIL
    mock = rail._approved(rail.Rail(), answer(alias))
    assert await rail._step(mock, pid) == "placing"
    assert mock.payload("checkout.setup#submit")["shipping"] == {**direct.shipping, "email": alias}
    assert mock.payload("checkout.confirm#confirm") == {}
    assert mock.sent[-1]["pending"] == worker.CHECKOUT_CONFIRM_ACTION
    assert alias not in caplog.text + str(await rail._row(pid))
    monkeypatch.delenv("ORDER_MAIL_KEY")
    result = rail._checkout_result(status="confirmed", order_id="1234")
    poll = rail.Rail().on("checkout.await#poll", result)
    assert await rail._step(poll, pid) == "completed"
    after = await rail._row(pid)
    assert after["buyer_email"] is None and after["shipping_address"] is None
    assert poll.actions() == ["checkout.await#poll"]


@pytest.mark.parametrize("change", [
    {"verified_destination": "wrong@example.invalid"}, {"app": "other"}, {"owner": "b" * 64},
    {"merchant": "other.invalid"}, {"choice": "direct"}, {"consent_at": 1},
    {"consent_record": ""}, {"verified_record": ""},
])
async def test_no_confused_deputy(pilot, change):
    with pytest.raises(store.Blocked):
        await checkout.enroll(replace(pilot, **change))
    assert not (await rail._row(pilot.purchase))["order_mail_choice"]


async def test_late_and_conflicting_reenrollment_refused(pilot):
    await checkout.enroll(pilot)
    with pytest.raises(store.Blocked):
        await checkout.enroll(replace(pilot, consent_record="different"))
    await approving(pilot)
    with pytest.raises(store.Blocked):
        await checkout.enroll(pilot)


@pytest.mark.parametrize("bad", ["disabled", "key", "revoked", "buyer", "other_shop", "policy", "heartbeat"])
async def test_sticky_order_never_falls_back_to_direct(pilot, monkeypatch, bad):
    await approving(pilot)
    if bad == "disabled":
        monkeypatch.setenv("ORDER_MAIL_CHECKOUT_ENABLED", "0")
    elif bad == "key":
        monkeypatch.delenv("ORDER_MAIL_KEY")
    elif bad == "revoked":
        await store.retire(store.digest("purchase", pilot.purchase))
    elif bad == "buyer":
        await database.execute("UPDATE a2a_rail_purchases SET buyer_email='other@example.invalid'")
    elif bad == "other_shop":
        await database.execute("UPDATE a2a_rail_purchases SET merchant_domain='other.example'")
    elif bad == "policy":
        monkeypatch.setenv("ORDER_MAIL_PILOT_POLICY", "{}")
    else:
        await database.execute("DELETE FROM order_mail_health")
    mock = rail.Rail()
    assert await rail._step(mock, pilot.purchase) == "order_contact_unavailable"
    assert not mock.actions()
    assert not (await rail._row(pilot.purchase))["pending_write"]


@pytest.mark.parametrize("problem", ["missing", "wrong", "duplicate", "amount", "wallet", "login", "seller"])
async def test_unverified_never_confirms(pilot, problem, monkeypatch):
    alias = await approving(pilot)
    setup = answer(alias)
    if problem == "missing":
        setup = answer(alias, shipping={})
    elif problem == "wrong":
        setup = answer(rail.EMAIL)
    elif problem == "duplicate":
        parts = setup["result"]["history"][0]["parts"]
        parts.append(parts[0])
    elif problem == "amount":
        setup = answer(alias, total="$9999.00")
    elif problem == "wallet":
        setup = answer(alias, wallet=True)
    elif problem == "login":
        setup = answer(alias, login_required=True)
    else:
        monkeypatch.setattr(worker, "_seller_cause", AsyncMock(side_effect=[None, "seller_excluded"]))
    mock = rail._approved(rail.Rail(), setup).on("checkout.confirm#cancel", rail.CANCELLED)
    await rail._step(mock, pilot.purchase)
    assert "checkout.confirm#confirm" not in mock.actions()
    assert mock.actions()[-1] == "checkout.confirm#cancel"
    assert (await rail._row(pilot.purchase))["state"] == "failed"


@pytest.mark.parametrize("failure", ["mixed", "timeout", "ambiguous_cancel"])
async def test_unseen_writes_never_retried(pilot, failure, monkeypatch):
    alias = await approving(pilot)
    setup = answer(alias)
    if failure == "mixed":
        setup["result"]["history"][0]["parts"].append(rail._card("checkout.await", {"task_id": "synthetic"}))
    if failure == "ambiguous_cancel":
        setup = answer(rail.EMAIL)
    mock = rail._approved(rail.Rail(), setup, httpx.Response(408)).on("checkout.confirm#cancel", httpx.Response(500))
    await rail._step(mock, pilot.purchase)
    assert mock.actions().count("checkout.confirm#confirm") == int(failure == "timeout")
    assert (await rail._row(pilot.purchase))["state"] == "paying"
    monkeypatch.delenv("ORDER_MAIL_KEY")
    followup = rail.Rail()
    await rail._step(followup, pilot.purchase)
    assert not set(followup.actions()).intersection({"checkout.setup#submit", "checkout.confirm#confirm",
                                                    "checkout.confirm#cancel"})


async def test_unenrolled_checkout_does_not_need_mail(pilot, monkeypatch):
    monkeypatch.delenv("ORDER_MAIL_KEY")
    row = await rail._row(pilot.purchase)
    assert row["order_mail_choice"] is None
    step = worker._Step(rail._client(rail.Rail()), row, rail.W)
    assert worker._checkout_inputs(step).shipping["email"] == rail.EMAIL


async def test_enrolled_binding_still_uses_original_buyer(pilot, monkeypatch):
    await checkout.enroll(pilot)
    monkeypatch.delenv("AGENPAS_CONSENT_GATE", raising=False)
    mock = rail.Rail().on("payment.method-view#submit", rail._methods())
    await rail._step(mock, pilot.purchase)
    assert mock.payload("payment.method-add#submit") == {"user_email": rail.EMAIL}


async def test_late_approval_preserves_alias_and_write_ahead(pilot, monkeypatch):
    alias = await approving(pilot)
    monkeypatch.setenv("ORDER_MAIL_ENROLL_ENABLED", "0")
    waiting = rail.Rail().on("payment.visa-action-required#paid", rail._await())
    assert await rail._step(waiting, pilot.purchase) == "waiting_on_buyer"
    mock = rail.Rail().on("payment.await#poll", rail._token_result()).on(
        "checkout.setup#submit", answer(alias)).on("checkout.confirm#confirm", rail._checkout_await())
    assert await rail._step(mock, pilot.purchase) == "placing"
    assert mock.payload("checkout.setup#submit")["shipping"]["email"] == alias
    assert [s["pending"] for s in mock.sent] == [
        worker.CHECKOUT_SETUP_ACTION, worker.CHECKOUT_SETUP_ACTION, worker.CHECKOUT_CONFIRM_ACTION]


async def test_revoked_between_setup_and_confirm_cancels(pilot, monkeypatch):
    alias = await approving(pilot)
    mock = rail._approved(rail.Rail(), answer(alias)).on("checkout.confirm#cancel", rail.CANCELLED)
    handler = mock.handler

    async def revoke(request):
        response = await handler(request)
        if mock.actions()[-1:] == ["checkout.setup#submit"]:
            await store.retire(store.digest("purchase", pilot.purchase))
        return response

    monkeypatch.setattr(mock, "handler", revoke)
    assert await rail._step(mock, pilot.purchase) == "failed"
    assert mock.actions()[-1] == "checkout.confirm#cancel"
    assert "checkout.confirm#confirm" not in mock.actions()


@pytest.mark.parametrize("policy_change", [
    {"final_contact_checked": False}, {"flow": "account"}, {"owners": []},
    {"merchant": "shop.merchant.example"}, {"product": "other"}, {"seller": "other"},
])
async def test_unknown_eligibility_denied(pilot, policy_change, monkeypatch):
    monkeypatch.setenv("ORDER_MAIL_PILOT_POLICY", json.dumps({**POLICY, **policy_change}))
    with pytest.raises(store.Blocked):
        await checkout.enroll(pilot)
    assert (await rail._row(pilot.purchase))["order_mail_choice"] is None


async def test_exclude_limit_and_other_payment_routes(pilot, monkeypatch):
    await checkout.enroll(pilot)
    row = await rail._row(pilot.purchase)
    step = worker._Step(rail._client(rail.Rail()), dict(row, payment_mode="limit"), rail.W)
    assert not await worker._prepare_order_contact(step)
    step.row = row
    monkeypatch.setattr(worker, "_vic_on", lambda _: True)
    assert not await worker._prepare_order_contact(step)


async def test_no_concurrent_opt_in_for_worker_claim(pilot):
    await rail._ago("next_poll_at", 1, pilot.purchase)
    rows = await rail.ledger.claim_due_purchases(rail.W)
    assert any(row["id"] == pilot.purchase for row in rows)
    with pytest.raises(store.Blocked):
        await checkout.enroll(pilot)
    assert (await rail._row(pilot.purchase))["order_mail_choice"] is None
