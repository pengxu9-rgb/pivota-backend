"""v32 producer envelopes through the real client, worker and ledger."""
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import db.a2a_rail_ledger as ledger
from services.payment_orchestration import a2a_purchase_view, purchase_reconciliation, purchase_view
from tests import test_a2a_rail_checkout as f
from tests.test_a2a_rail_checkout import _db, _dials, _state_method  # noqa: F401

rail, worker = f.a2a_rail, f.worker
pytestmark = f.pytestmark
PAID = "payment.mc-action-required#paid"
MINT = "payment.token-setup#submit"
SELECT = "payment.method-list#select-method"
POLL = "payment.await#poll"
SETUP = "checkout.setup#submit"
CONFIRM = "checkout.confirm#confirm"
# An Agent Pay card (B7: added on the Agent Pay page, so its row says card_program "agentpay").
METHOD = dict(f.VISA, payment_brand="mastercard", card_program="agentpay", supported_credentials=[])
PAGE = f._task(f._card("payment.mc-action-required", dict(paymentTokenId="ptk_1", authenticationUrl=f.APPROVAL)))


def token(**changes):
    data = dict(brand="Mastercard", dynamicDataType="DTVC", cvv="077")
    return f._token_result(brand="mastercard", network_token=f._network_token(**{**data, **changes}))


async def approval(monkeypatch, *, enabled=True, method=METHOD):
    monkeypatch.setenv(rail.MC_FLAG, "1" if enabled else "0")
    pid = await f._locked()
    provider = f.Rail().on("payment.method-view#submit", f._methods(method))
    mc = enabled and method == METHOD
    provider.on(MINT, f._methods(method)).on(SELECT, PAGE if mc else f._visa_page())
    assert await f._step(provider, pid) == "approval_page_issued"
    marker = "DTVC" if mc else "DAVV"
    # Every request names USD (measured 2026-12-24); only a Visa's says what the money is for (required since 2026-12-22).
    purpose = {"order_description": "1 item from merchant.example"} if method["payment_brand"] == "visa" else {}
    assert provider.payload(MINT) == dict(amount_cents=f.TOTAL, external_transaction_id=f.ORDER, currency="USD",
                                          payment_method_id=method["id"], dynamic_data_type=marker, **purpose)
    assert provider.payload(SELECT) == dict(id=method["id"], payment_brand=method["payment_brand"],
                                            dynamic_data_type=marker)
    assert (await f._row(pid))["buyer_action_url"] == f.APPROVAL
    await f._ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, pid)
    return pid


async def test_an_agent_pay_token_request_has_its_five_names_and_no_others(monkeypatch):
    # Without the currency it got its approval page on 2026-12-22, and on 2026-12-24 a text that asks for it and no page.
    monkeypatch.setenv(rail.MC_FLAG, "1")
    pid = await f._locked()
    provider = f.Rail().on("payment.method-view#submit", f._methods(METHOD)).on(MINT, PAGE)
    assert await f._step(provider, pid) == "approval_page_issued"
    assert provider.payload(MINT) == {"amount_cents": f.TOTAL, "external_transaction_id": f.ORDER,
                                      "payment_method_id": METHOD["id"], "dynamic_data_type": "DTVC", "currency": "USD"}


async def test_an_agent_pay_token_request_outside_usd_names_its_own_currency(monkeypatch):
    """No such purchase is minted today (MC_TOKEN_CURRENCIES is USD): the request it would send."""
    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setattr(worker, "MC_TOKEN_CURRENCIES", frozenset({"USD", "CAD"}))
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,CA")
    pid = await f._locked({**f.ADDRESS, "city": "Placeholder City", "region": "ON", "postalCode": "A1A 1A1",
                           "phone": "+14165550100", "country": "CA"})
    await f.database.execute("UPDATE a2a_rail_purchases SET currency = 'CAD' WHERE id = :i", {"i": pid})
    provider = f.Rail().on("payment.method-view#submit", f._methods(METHOD)).on(MINT, f._methods(METHOD)).on(SELECT, PAGE)
    assert await f._step(provider, pid) == "approval_page_issued"
    assert (provider.payload(MINT)["currency"], provider.payload(SELECT)) == (
        "CAD", {"id": METHOD["id"], "payment_brand": "mastercard", "dynamic_data_type": "DTVC", "currency": "CAD"})
    assert "order_description" not in provider.payload(MINT)


@pytest.mark.parametrize("enabled,method", [(False, METHOD), (True, METHOD), (True, f.VISA)])
async def test_map(monkeypatch, enabled, method):
    await approval(monkeypatch, enabled=enabled, method=method)


async def test_live_off(monkeypatch):
    provider = f.Rail()
    client = f._client(provider)
    monkeypatch.delenv(rail.MC_FLAG, raising=False)
    assert not rail.mc_enabled()
    for flag, action in [("1", "open"), ("0", "paid")]:
        monkeypatch.setenv(rail.MC_FLAG, flag)
        with pytest.raises(rail.ActionNotAllowed):
            await client.send_action(member_id=f.MEMBER, context_id=client.context_for(f.MEMBER, "r"),
                                     component=worker.MC_PAID[0], action=action)
    assert provider.sent == []
    assert not rail.has_card_code("DTVC 077")
    monkeypatch.setenv(rail.MC_FLAG, "1")
    assert rail.has_card_code("DTVC 077") and rail.davv_echo_matcher("077")("dtvc 77")


@pytest.mark.parametrize("changes", [dict(dynamicDataType="DAVV"), dict(dynamicDataType="DSRP"),
                                      dict(brand="visa"), dict(cvv=77), dict(cvv="１２３"), dict(cvv="0000")])
async def test_marker(monkeypatch, changes):
    pid = await approval(monkeypatch)
    provider = f.Rail().on(PAID, token(**changes))
    assert await f._step(provider, pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == "checkout_card_unavailable:dtvc_missing"
    assert provider.actions() == [PAID]


@pytest.mark.parametrize("retry", [None, True, False])
async def test_paid(monkeypatch, retry):
    pid = await approval(monkeypatch)
    provider = f.Rail()
    if retry is not None:
        provider.on(PAID, f._task(f._card("payment.await", {"status": "PENDING"})))
        assert await f._step(provider, pid) == "waiting_on_buyer"
        provider.on("payment.await#poll", f._task(f._card("payment.await", {"status": "ACTIVE"})))
    provider.on(PAID, token() if retry is not False else f._task(f._card("payment.await", {"status": "ACTIVE"})))
    provider.on("checkout.setup#submit", f.CONFIRM_CARD).on("checkout.confirm#confirm", f._checkout_await())
    outcome = await f._step(provider, pid)
    if retry is not None:
        assert provider.actions().count(PAID) == 2
        assert provider.sent[2]["pending"] == worker.MC_FETCH
    if retry is False:
        assert outcome == "failed"
        assert (await f._row(pid))["last_error_code"] == "mc_token_unreadable"
    else:
        assert outcome == "placing"
        card = provider.payload("checkout.setup#submit")["card"]
        assert (card["brand"], card["cvv"]) == ("mastercard", "077")
        assert f.DPAN not in await f._stored_text()


async def link(pid):
    from services.payment_orchestration import a2a_purchase_view
    row = await f._row(pid)
    return row, a2a_purchase_view.build_view(row)


@pytest.mark.parametrize("paid", [False, True], ids=["page", "polling"])
async def test_link_offered_only_until_continue_can_still_be_clicked(monkeypatch, paid):
    """The buyer must click Continue by ~570 s: the link goes at 540 s after the page, the purchase does not."""
    pid = await approval(monkeypatch)
    provider = f.Rail()
    if paid:
        provider.on(PAID, waiting("PENDING"))
        assert await f._step(provider, pid) == "waiting_on_buyer"
    row, view = await link(pid)
    cutoff = row["state_entered_at"].replace(tzinfo=None) + timedelta(seconds=worker.MC_CONTINUE_SECONDS)
    assert view["hosted_url"] == f.APPROVAL
    assert view["hosted_url_expires_at"].replace(tzinfo=None) == cutoff
    assert cutoff < row["buyer_action_expires_at"].replace(tzinfo=None)
    await f._ago("state_entered_at", worker.MC_CONTINUE_SECONDS - 5, pid)
    row, view = await link(pid)
    assert "hosted_url" in view and "approval_link_closed" not in view
    await f._ago("state_entered_at", worker.MC_CONTINUE_SECONDS + 1, pid)
    row, view = await link(pid)
    assert "hosted_url" not in view and "hosted_url_expires_at" not in view
    # Said, with the purchase's own end: else nobody can tell "no page any more" from "no page yet".
    assert view["approval_link_closed"] == {"ends_at": row["buyer_action_expires_at"]}
    body = purchase_view.unified_body({"id": "pp_1", "rail": "a2a", "executor": "x", "rail_purchase_id": pid}, view)
    assert (body["state"], "next_action" in body) == ("awaiting_buyer_authorization", False)
    assert body["detail"]["approval_link_closed"] == view["approval_link_closed"]
    # Until the purchase has ended, which is a sweep after its deadline: else the last moment would look like the first again.
    late = row["buyer_action_expires_at"].replace(tzinfo=timezone.utc) + timedelta(seconds=40)
    assert a2a_purchase_view.build_view(row, now=late)["approval_link_closed"] == view["approval_link_closed"]
    assert "approval_link_closed" not in a2a_purchase_view.build_view({**row, "state": "expired"}, now=late)
    # Held for a person: nothing is said that reads like a step of the buyer's.
    held = {**row, "last_error_code": f"{row['last_error_code']}:money_result_seen"}
    assert worker.mc_link_cutoff(held) is not None and purchase_reconciliation.needs_reconciliation("a2a", held)
    assert "approval_link_closed" not in a2a_purchase_view.build_view(held)
    assert row["buyer_action_url"] == f.APPROVAL and row["state"] == "awaiting_authorization"
    # Not swept before the page's own deadline: a buyer who clicked in time still pays.
    assert await f.ledger.expire_overdue_purchases(max_age_seconds=3600, max_lifetime_seconds=3600) == 0
    checkout(provider.on(PAID, token()).on(POLL, token()))
    assert await f._step(provider, pid) == "placing"


async def test_visa_link_keeps_the_page_lifetime(monkeypatch):
    pid = await approval(monkeypatch, enabled=False)
    await f._ago("state_entered_at", worker.MC_CONTINUE_SECONDS + 1, pid)
    row, view = await link(pid)
    assert view["hosted_url"] == f.APPROVAL and view["hosted_url_expires_at"] == row["buyer_action_expires_at"]
    assert worker.mc_link_cutoff(row) is None and "approval_link_closed" not in view
    # Its page's end is the purchase's: said too, for the moment until the sweep has run.
    end = row["buyer_action_expires_at"].replace(tzinfo=timezone.utc)
    over = a2a_purchase_view.build_view(row, now=end)
    assert ("hosted_url" in over, over["approval_link_closed"]) == (False, {"ends_at": row["buyer_action_expires_at"]})


async def test_no_approval_page_no_word_about_its_end(monkeypatch):
    """A purchase paid from a spending limit has no page, and a card page is no approval page."""
    pid = await approval(monkeypatch)
    row = await f._row(pid)
    late = row["buyer_action_expires_at"].replace(tzinfo=timezone.utc) + timedelta(seconds=1)
    for other in ({"buyer_action_kind": None, "buyer_action_url": None, "buyer_action_expires_at": None},
                  {"state": "needs_payment_method", "buyer_action_kind": "card_binding"},
                  {"state": "paying"}, {"state": "quoting", "buyer_action_kind": None}):
        assert "approval_link_closed" not in a2a_purchase_view.build_view({**row, **other}, now=late)


def test_cutoff_never_extends_the_page():
    entered = datetime(2026, 12, 22, tzinfo=timezone.utc)
    row = {"state": "awaiting_authorization", "last_error_code": "paid_sent:0:mastercard", "state_entered_at": entered,
           "buyer_action_expires_at": entered + timedelta(seconds=300)}
    assert worker.mc_link_cutoff(row) is None
    assert worker.mc_link_cutoff({**row, "buyer_action_expires_at": None}) == entered + timedelta(
        seconds=worker.MC_CONTINUE_SECONDS)
    for other in ({"state": "paying"}, {"last_error_code": "paid_sent:1:await"}, {"state_entered_at": None}):
        assert worker.mc_link_cutoff({**row, "buyer_action_expires_at": None, **other}) is None


def waiting(status):
    # Measured: the await card carries its status and nothing else.
    return f._task(f._card("payment.await", {"status": status}))


async def polling(monkeypatch):
    """The sandbox sequence of 2026-12-21: paid answers PENDING, and so does the first poll."""
    pid = await approval(monkeypatch)
    provider = f.Rail().on(PAID, waiting("PENDING")).on(POLL, waiting("PENDING"))
    for sent in ([PAID], [PAID, POLL]):
        assert await f._step(provider, pid) == "waiting_on_buyer"
        assert provider.actions() == sent
        row = await f._row(pid)
        assert (row["last_error_code"], row["pending_write"]) == (f"paid_sent:1:{worker.MC_AWAIT}", None)
    return pid, provider


def checkout(provider):
    return provider.on(SETUP, f.CONFIRM_CARD).on(CONFIRM, f._checkout_await())


async def no_credential(caplog):
    # The database drivers log their own statements at DEBUG, which production does not enable.
    logs = "\n".join(r.getMessage() for r in caplog.records if r.name not in ("databases", "aiosqlite"))
    for text in (logs, await f._stored_text()):
        assert f.DPAN not in text and f.CRYPTO not in text and "networkToken" not in text
        # As a value only: the bare digits also turn up in random ids and timings.
        assert not any(form in text for form in ('"077"', "'077'", ": 077", "=077"))


async def test_poll_returns_the_token(monkeypatch, caplog):
    """The poll's own answer pays: one paid, one setup, and nothing asked for again."""
    caplog.set_level(logging.DEBUG)
    pid, provider = await polling(monkeypatch)
    checkout(provider.on(POLL, token()))
    assert await f._step(provider, pid) == "placing"
    assert provider.actions() == [PAID, POLL, POLL, SETUP, CONFIRM]
    # The setup marker is on the row before the poll goes out: a step cut there is held, never resent.
    assert provider.sent[2]["pending"] == provider.sent[3]["pending"] == worker.CHECKOUT_SETUP_ACTION
    card = provider.payload(SETUP)["card"]
    assert (card["number"], card["cvv"], card["brand"]) == (f.DPAN, "077", "mastercard")
    row = await f._row(pid)
    assert (row["state"], row["pending_write"], row["buyer_action_url"]) == ("paying", None, None)
    await no_credential(caplog)


@pytest.mark.parametrize("answer,code", [
    (token(dynamicDataType="DSRP", cvv="", cryptogram=f.CRYPTO), "checkout_card_unavailable:dtvc_missing"),
    (token(cryptogram=f.CRYPTO), "checkout_card_unavailable:dtvc_missing"),
    (token(brand="visa"), "checkout_card_unavailable:dtvc_missing"),
    (token(cvv=""), "checkout_card_unavailable:dtvc_missing"),
    (token(expiryDate="1329"), "checkout_card_unavailable:card_unmappable"),
    (f._token_result(brand="mastercard", network_token=False), "checkout_card_unavailable:dtvc_missing"),
    (f._token_result("ptk_2", brand="mastercard"), "token_mismatch"),
    (f._token_result(status="FAILED", brand="mastercard", network_token=False), "token_failed"),
], ids=["dsrp", "cryptogram", "visa", "no-cvv", "bad-expiry", "no-token", "other-id", "failed"])
async def test_poll_token_refused(monkeypatch, caplog, answer, code):
    """A token the form cannot take ends the purchase: no setup, and no second paid to ask for another."""
    caplog.set_level(logging.DEBUG)
    pid, provider = await polling(monkeypatch)
    provider.on(POLL, answer)
    assert await f._step(provider, pid) == "failed"
    assert provider.actions() == [PAID, POLL, POLL]
    row = await f._row(pid)
    assert (row["last_error_code"], row["pending_write"]) == (code, None)
    await no_credential(caplog)


async def test_why_a_mastercard_approval_failed_is_named_from_the_poll(monkeypatch, caplog):
    """Since the provider's v33 a Mastercard's final status comes on the token-result card, also a FAILED one (2026-12-20)."""
    pid, provider = await polling(monkeypatch)
    provider.on(POLL, f._task(f._card("payment.token-result", {
        "paymentTokenId": "ptk_1", "status": "FAILED", "paymentBrand": "mastercard", "failureCode": "AUTHENTICATION_EXPIRED"})))
    assert await f._step(provider, pid) == "failed"
    lines = [m for m in (r.getMessage() for r in caplog.records) if "said FAILED" in m]
    assert lines == [f"a2a_rail_worker: the provider said FAILED purchase={pid} page=approval_mastercard code=AUTHENTICATION_EXPIRED"]


@pytest.mark.parametrize("lost", [lambda: httpx.ReadTimeout("lost"), lambda: httpx.Response(502)], ids=["timeout", "502"])
@pytest.mark.parametrize("redelivered", [True, False])
async def test_lost_poll(monkeypatch, lost, redelivered):
    """A lost poll is only read again. UNMEASURED which answer the provider then gives, so both must work."""
    pid, provider = await polling(monkeypatch)
    provider.on(POLL, lost())
    assert await f._step(provider, pid) == "rail_read_failed"
    row = await f._row(pid)
    assert (row["state"], row["pending_write"]) == ("awaiting_authorization", None)
    assert worker._paid_state(row) == (1, worker.MC_AWAIT)
    if redelivered:
        provider.on(POLL, token())
    else:
        provider.on(POLL, waiting("ACTIVE")).on(PAID, token())
    assert await f._step(checkout(provider), pid) == "placing"
    fetch = [] if redelivered else [PAID]
    assert provider.actions() == [PAID, POLL, POLL, POLL, *fetch, SETUP, CONFIRM]


async def test_unread_paid_polls(monkeypatch):
    """An unread first paid sent nothing else: the row polls for the token, one paid in all."""
    pid = await approval(monkeypatch)
    provider = f.Rail().on(PAID, httpx.ReadTimeout("lost"))
    assert await f._step(provider, pid) == "waiting_on_buyer"
    row = await f._row(pid)
    assert (row["pending_write"], row["last_error_code"]) == (None, f"paid_sent:1:{worker.MC_AWAIT}:paid_unseen")
    checkout(provider.on(POLL, token()))
    assert await f._step(provider, pid) == "placing"
    assert provider.actions() == [PAID, POLL, SETUP, CONFIRM]


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("lost"), waiting("PENDING")], ids=["timeout", "pending"])
async def test_fetch_is_never_repeated(monkeypatch, answer):
    pid, provider = await polling(monkeypatch)
    provider.on(POLL, waiting("ACTIVE")).on(PAID, answer)
    assert await f._step(provider, pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == "mc_token_unreadable"
    assert provider.actions() == [PAID, POLL, POLL, PAID]


@pytest.mark.parametrize("answer,code", [
    (f._text_only("This Mastercard Agent Pay token (DTVC) cannot be charged here"), "mc_dtvc_charge_refused"),
    (f._task(f._card("error", {"upstream_code": "INVALID_PAYMENT_METHOD"})), "mc_invalid_payment_method"),
])
async def test_refusal(monkeypatch, answer, code):
    pid = await approval(monkeypatch)
    assert await f._step(f.Rail().on(PAID, answer), pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == code


INVALID = f._card("error", {"upstream_code": "INVALID_PAYMENT_METHOD"})
DTVC_CARD = f._card("error", {"message": "This Mastercard Agent Pay token (DTVC) cannot be charged here"})
DTVC_TEXT = {"kind": "text", "text": "This Mastercard Agent Pay token (DTVC) cannot be charged here"}
REFUSALS = [(INVALID, "mc_invalid_payment_method"), (DTVC_CARD, "mc_dtvc_charge_refused"), (DTVC_TEXT, "mc_dtvc_charge_refused")]
refusals = pytest.mark.parametrize("refusal,code", REFUSALS, ids=["invalid", "dtvc-card", "dtvc-text"])


def _parts(answer):
    return answer["result"]["history"][0]["parts"]


PROGRESS = {"await": _parts(f._checkout_await())[0], "result": _parts(f._checkout_result())[0],
            "confirm": _parts(f.CONFIRM_CARD)[0]}


def _beside(refusal, card, where):
    if where in ("before", "after"):
        return f._task(*((card, refusal) if where == "before" else (refusal, card)))
    answer = f._task(refusal)
    if where == "artifact":
        answer["result"]["artifacts"] = [{"parts": [card]}]
    else:
        answer["result"]["status"]["message"] = {"role": "agent", "parts": [card]}
    return answer


beside = pytest.mark.parametrize("where", ["before", "after", "artifact", "status"])


@refusals
@beside
@pytest.mark.parametrize("card", sorted(PROGRESS))
def test_a_refusal_beside_a_checkout_card_is_not_a_refusal(monkeypatch, refusal, code, card, where):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    result = rail.parse_response(_beside(refusal, PROGRESS[card], where))
    assert (result.kind, result.error_code, result.ok) == ("error_card", rail.MC_REFUSAL_BESIDE_CHECKOUT, False)
    assert (result.card(f"checkout.{card}") is not None) is (where in ("before", "after"))
    assert worker._mc_refusal(result) is None


@refusals
@beside
@pytest.mark.parametrize("card", sorted(PROGRESS))
async def test_a_setup_refused_beside_a_checkout_card_is_held(monkeypatch, refusal, code, card, where):
    """The order may be in: held, never failed (a failed purchase invites a second real one), and never confirmed."""
    pid = await approval(monkeypatch)
    provider = f.Rail().on(PAID, token()).on(SETUP, _beside(refusal, PROGRESS[card], where))
    assert await f._step(provider, pid) == "checkout_setup_unresolved"
    row = await f._row(pid)
    assert (row["state"], row["last_error_code"]) == ("paying", "checkout_setup_unresolved")
    # Parked: nothing more is ever sent for it.
    await f._step(provider, pid)
    assert provider.actions() == [PAID, SETUP]


@refusals
@pytest.mark.parametrize("extra", [(), (f._card("checkout.setup", {"missing_required": []}, kind="form"),)], ids=["alone", "form"])
async def test_a_setup_refused_with_no_sign_of_an_order_still_fails(monkeypatch, refusal, code, extra):
    pid = await approval(monkeypatch)
    provider = f.Rail().on(PAID, token()).on(SETUP, f._task(refusal, *extra))
    assert await f._step(provider, pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == code


@pytest.mark.parametrize("step", ["paid", "poll", "fetch"])
async def test_a_token_step_refused_beside_a_checkout_card_is_held(monkeypatch, step):
    mixed = _beside(INVALID, PROGRESS["result"], "after")
    if step == "paid":
        pid, provider = await approval(monkeypatch), f.Rail().on(PAID, mixed)
    else:
        pid, provider = await polling(monkeypatch)
        provider.on(POLL, mixed) if step == "poll" else provider.on(POLL, waiting("ACTIVE")).on(PAID, mixed)
    assert await f._step(provider, pid) == "checkout_setup_unresolved"
    row = await f._row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("paying", "checkout_setup_unresolved", None)
    assert SETUP not in provider.actions()


# A Visa purchase while Mastercard is on. `INVALID_PAYMENT_METHOD` names no network, so the same answer can meet a Visa.
VISA_PAID = "payment.visa-action-required#paid"
mastercard_on = pytest.mark.parametrize("on", [False, True], ids=["mc-off", "mc-on"])


async def _visa_approval(monkeypatch, on):
    if on:
        return await approval(monkeypatch, method=f.VISA)
    monkeypatch.delenv(rail.MC_FLAG, raising=False)
    pid = await f._approving()
    await f._ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, pid)
    return pid


@mastercard_on
@refusals
async def test_a_visa_checkout_error_is_held_never_a_mastercard_refusal(monkeypatch, caplog, on, refusal, code):
    """Whether anything was checked out is unknown: held, exactly as with Mastercard off, never failed."""
    pid = await _visa_approval(monkeypatch, on)
    provider = f.Rail().on(VISA_PAID, f._token_result()).on(SETUP, f._task(refusal))
    assert await f._step(provider, pid) == "checkout_setup_unresolved"
    row = await f._row(pid)
    assert (row["state"], row["last_error_code"]) == ("paying", "checkout_setup_unresolved")
    await f._step(provider, pid)
    assert provider.actions() == [VISA_PAID, SETUP]
    assert code not in caplog.text


@mastercard_on
@pytest.mark.parametrize("refusal", [INVALID, DTVC_CARD], ids=["invalid", "dtvc-card"])
@pytest.mark.parametrize("step", ["paid", "poll"])
async def test_a_visa_approval_error_still_waits_for_the_buyer(monkeypatch, on, refusal, step):
    pid = await _visa_approval(monkeypatch, on)
    provider = f.Rail()
    if step == "poll":
        assert await f._step(provider.on(VISA_PAID, waiting("PENDING")), pid) == "waiting_on_buyer"
    provider.on(VISA_PAID if step == "paid" else POLL, f._task(refusal))
    assert await f._step(provider, pid) == ("waiting_on_buyer" if step == "paid" else "rail_read_failed")
    row = await f._row(pid)
    assert (row["state"], row["pending_write"]) == ("awaiting_authorization", None)
    assert "mc_" not in row["last_error_code"]
    # The buyer can still finish.
    await f._ago("state_entered_at", worker.APPROVAL_SCHEDULE[1] + 1, pid)
    checkout(provider.on(VISA_PAID if step == "paid" else POLL, f._token_result()))
    assert await f._step(provider, pid) == "placing"


@refusals
@beside
@pytest.mark.parametrize("card", sorted(PROGRESS))
async def test_a_visa_refusal_beside_a_checkout_card_is_still_held(monkeypatch, refusal, code, card, where):
    pid = await approval(monkeypatch, method=f.VISA)
    provider = f.Rail().on(VISA_PAID, f._token_result()).on(SETUP, _beside(refusal, PROGRESS[card], where))
    assert await f._step(provider, pid) == "checkout_setup_unresolved"
    assert (await f._row(pid))["state"] == "paying"
    assert provider.actions() == [VISA_PAID, SETUP]


@pytest.mark.parametrize("state,code,network,limit,expected", [
    ("awaiting_authorization", "paid_sent:0:mastercard", "mastercard", False, True),
    ("awaiting_authorization", f"paid_sent:1:{worker.MC_AWAIT}:paid_unseen", None, False, True),
    ("awaiting_authorization", "paid_sent:0:visa", "visa", False, False),
    ("awaiting_authorization", "paid_sent:1:visa:error_card", None, False, False),
    ("paying", "checkout_placing", "mastercard", False, True),
    ("paying", "checkout_placing", None, False, True),
    ("paying", "checkout_placing", "Visa", False, False),
    ("paying", "checkout_placing", None, True, False),
    ("needs_payment_method", "bound_sent:0", None, False, False),
    ("opened", None, None, False, False),
])
async def test_which_purchase_may_read_a_mastercard_refusal(monkeypatch, state, code, network, limit, expected):
    """And it reaches the transport: only a purchase that cannot be a Mastercard's says so, only with Mastercard on."""
    sent = []

    class Client:
        def context_for(self, member, key):
            return key

        async def send_action(self, **kw):
            sent.append(kw)

    row = dict(id="ap_1", member_id=f.MEMBER, state=state, last_error_code=code, card_network=network)
    step = worker._Step(Client(), row, f.W)
    step.limit = limit
    for on in ("1", "0"):
        monkeypatch.setenv(rail.MC_FLAG, on)
        await step.send(worker.CHECKOUT_POLL)
    assert [kw.get("mastercard", True) for kw in sent] == [expected, True]


async def test_a_limit_checkout_error_is_never_a_mastercard_refusal(monkeypatch):
    from services.payment_orchestration.vic_autodraw import DrawnCredential

    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setenv(rail.VIC_CHECKOUT_ENABLED_ENV, "1")
    client = f._client(f._Provider(f._task(INVALID)))

    async def read():
        return DrawnCredential(number=f.DPAN, expiry_mmyy="1129", davv=f.DAVV, brand="visa")

    result = await client.relay_credential_to_checkout(
        member_id=f.MEMBER, checkout_context_id=client.context_for(f.MEMBER, "ap_x_c"),
        setup=f._setup(), read_credential=read)
    assert (result.checkout.kind, result.checkout.error_code) == ("error_card", "UNKNOWN")
    assert worker._mc_refusal(result.checkout) is None


def test_a_refusal_beside_a_checkout_card_reads_as_before_with_the_flag_off(monkeypatch):
    monkeypatch.delenv(rail.MC_FLAG, raising=False)
    result = rail.parse_response(_beside(DTVC_TEXT, PROGRESS["result"], "after"))
    assert (result.kind, result.error_code) == ("cards", None)


async def test_unmeasured_currency(monkeypatch):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    for key, value in f.JPY_ENV.items():
        monkeypatch.setenv(key, value)
    pid = await f._jp_unlocked()
    provider = f.Rail().on("payment.method-view#submit", f._methods(METHOD))
    assert await f._step(provider, pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == "token_currency_unmeasured"
    assert MINT not in provider.actions()


async def test_visa_cannot_take_dtvc(monkeypatch):
    pid = await approval(monkeypatch, method=f.VISA)
    provider = f.Rail().on("payment.visa-action-required#paid", token())
    assert await f._step(provider, pid) == "failed"
    assert "checkout.setup#submit" not in provider.actions()


async def test_mc_fetch_crash_is_held(monkeypatch):
    pid = await approval(monkeypatch)
    await f.database.execute("UPDATE a2a_rail_purchases SET pending_write = :k WHERE id = :id",
                             dict(k=worker.MC_FETCH, id=pid))
    provider = f.Rail()
    assert await f._step(provider, pid) == "checkout_setup_unresolved"
    assert provider.sent == []


async def test_picker_never_switches_to_another_mastercard(monkeypatch):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    pid = await f._locked()
    provider = f.Rail().on("payment.method-view#submit", f._methods(METHOD))
    provider.on(MINT, f._methods(dict(METHOD, id="pm_other")))
    assert await f._step(provider, pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == "mc_picker_mismatch"
    assert SELECT not in provider.actions()


async def test_flag_off_preserves_legacy_wire_bytes(monkeypatch):
    import json

    monkeypatch.delenv(rail.MC_FLAG, raising=False)
    pid = await f._locked()
    provider = f.Rail().on("payment.method-view#submit", f._methods(METHOD))
    provider.on(MINT, f._methods(METHOD)).on(SELECT, PAGE)
    assert await f._step(provider, pid) == "failed"
    assert (await f._row(pid))["last_error_code"] == "token_answer_unrecognised"
    for key, legacy in (
        # The currency last: named for every card since 2026-12-24 (measured, a2a_rail.TOKEN_CURRENCY_FIELD).
        (MINT, b'{"amount_cents":5149,"external_transaction_id":"ord_123","payment_method_id":"pm_visa",'
               b'"dynamic_data_type":"DAVV","currency":"USD"}'),
        (SELECT, b'{"id":"pm_visa","payment_brand":"mastercard","dynamic_data_type":"DAVV"}'),
    ):
        assert json.dumps(provider.payload(key), separators=(",", ":")).encode() == legacy


async def test_visa_limit_still_relays_davv(monkeypatch):
    from services.payment_orchestration.vic_autodraw import DrawnCredential

    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setenv(rail.VIC_CHECKOUT_ENABLED_ENV, "1")
    provider = f._Provider(f.CONFIRM_CARD)
    client = f._client(provider)

    async def read():
        return DrawnCredential(number=f.DPAN, expiry_mmyy="1129", davv=f.DAVV, brand="visa")

    result = await client.relay_credential_to_checkout(
        member_id=f.MEMBER, checkout_context_id=client.context_for(f.MEMBER, "ap_x_c"),
        setup=f._setup(), read_credential=read)
    assert result.refused is None
    assert provider.sent()[0]["payload"]["card"]["brand"] == "visa"


@pytest.mark.parametrize("polling", [False, True])
async def test_pausing_mc_keeps_the_schedule_without_sending(monkeypatch, polling):
    pid = await approval(monkeypatch)
    if polling:
        pending = f._task(f._card("payment.await", {"status": "PENDING"}))
        assert await f._step(f.Rail().on(PAID, pending), pid) == "waiting_on_buyer"
    before = await f._row(pid)
    monkeypatch.setenv(rail.MC_FLAG, "0")
    provider = f.Rail()
    assert await f._step(provider, pid) == "parked"
    assert provider.sent == []
    after = await f._row(pid)
    assert after["last_error_code"] == before["last_error_code"]
    assert after["pending_write"] is None
    monkeypatch.setenv(rail.MC_FLAG, "1")
    action = "payment.await#poll" if polling else PAID
    provider.on(action, f._task(f._card("payment.await", {"status": "FAILED"})))
    assert await f._step(provider, pid) == "failed"
    assert provider.actions() == [action]


# ── B7: adding an Agent Pay card ─────────────────────────────────────────────────────────────

VIEW, ADD, BOUND = "payment.method-view#submit", "payment.method-add#submit", "payment.method-add-required-card#bound"
SHARED, AGENTPAY = {"user_email": f.EMAIL}, {"brand": "mastercard_agentpay"}
#: A Mastercard added on the shared page: no `card_program` on its row (Evonet, 12-22).
REGULAR = {k: v for k, v in METHOD.items() if k != "card_program"} | {"id": "pm_regular"}


def _page(method, link="add"):
    return f._task(f._card("payment.method-add-required-card", {
        "linkUrl": f"https://{f.HOST}/{link}", "paymentMethodId": method, "status": "PENDING"}))


async def _wait(monkeypatch, *cards, mc=True, page=None):
    """A new purchase of a buyer with `cards`, stepped once: its id and the rail."""
    monkeypatch.setenv(rail.MC_FLAG, "1" if mc else "0")
    pid = await f._open()
    provider = f.Rail().on(VIEW, f._methods(*cards)).on(ADD, page or _page("pm_first"))
    return pid, provider, await f._step(provider, pid)


@pytest.mark.parametrize("cards,sent", [
    ([], SHARED), ([REGULAR], AGENTPAY), ([dict(REGULAR, card_program=None)], AGENTPAY),
    ([dict(REGULAR, status="DISABLED")], SHARED),
], ids=["no-card", "regular", "null-program", "disabled-regular"])
async def test_a_buyer_whose_only_card_is_a_regular_mastercard_gets_the_agentpay_page(monkeypatch, cards, sent):
    pid, provider, outcome = await _wait(monkeypatch, *cards)
    assert outcome == "binding_page_issued" and provider.payload(ADD) == sent
    row = await f._row(pid)
    assert (row["state"], row["payment_method_id"], row["buyer_action_url"]) == (
        "needs_payment_method", "pm_first", f"https://{f.HOST}/add")


@pytest.mark.parametrize("mc,cards,chosen", [
    (False, [REGULAR], "pm_regular"),                                   # flag off: exactly as before
    (True, [METHOD], METHOD["id"]),
    (True, [dict(REGULAR, created_at="2027-01-01T00:00:00Z"), dict(f.VISA, id="pm_v")], "pm_v"),
], ids=["flag-off", "agentpay", "visa-over-newer-regular"])
async def test_a_card_that_can_pay_is_used_and_no_page_is_asked_for(monkeypatch, mc, cards, chosen):
    pid, provider, outcome = await _wait(monkeypatch, *cards, mc=mc)
    assert outcome == "method_ready" and provider.actions() == [VIEW]
    assert (await f._row(pid))["payment_method_id"] == chosen


@pytest.mark.parametrize("stated", [None, "card:visa"])  # who said Visa and added a Mastercard is told why too
async def test_a_regular_mastercard_from_the_shared_page_is_added_again_once(monkeypatch, stated):
    pid, provider, _ = await _wait(monkeypatch)
    if stated:
        await _state_method(pid, stated)
    assert provider.payload(ADD) == SHARED
    first = dict(REGULAR, id="pm_first")
    from datetime import timedelta, timezone
    from services.payment_orchestration import a2a_purchase_view
    assert "card_step_reason" not in a2a_purchase_view.build_view(await f._row(pid))
    again = f.Rail().on(VIEW, f._methods(first)).on(ADD, _page("pm_second", "again"))
    assert await f._step(again, pid) == "binding_page_issued"
    view = a2a_purchase_view.build_view(await f._row(pid))
    assert (view["hosted_url"], view["card_step_reason"]) == (f"https://{f.HOST}/again", "add_mastercard_again")
    late = view["hosted_url_expires_at"].replace(tzinfo=timezone.utc) + timedelta(seconds=1)
    assert "card_step_reason" not in a2a_purchase_view.build_view(await f._row(pid), now=late)
    assert again.payload(ADD) == AGENTPAY
    row = await f._row(pid)
    assert (row["state"], row["payment_method_id"], row["buyer_action_url"], row["pending_write"]) == (
        "needs_payment_method", "pm_second", f"https://{f.HOST}/again", None)
    ready = f.Rail().on(VIEW, f._methods(dict(METHOD, id="pm_second")))
    assert await f._step(ready, pid) == "method_ready"
    row = await f._row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", "pm_second")
    assert "card_step_reason" not in a2a_purchase_view.build_view(row)


async def test_a_failed_read_before_any_bound_keeps_the_mark_of_the_agentpay_page(monkeypatch):
    pid, _, _ = await _wait(monkeypatch, REGULAR)
    assert (await f._row(pid))["last_error_code"] == "bound_sent:0:agentpay"
    assert await f._step(f.Rail().on(VIEW, httpx.Response(503)), pid) == "rail_read_failed"
    assert (await f._row(pid))["last_error_code"].startswith("bound_sent:0:agentpay:")
    last = f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_first"))).on(ADD, _page("pm_third"))
    assert await f._step(last, pid) == "failed" and last.actions() == [VIEW]


async def test_a_card_from_the_agentpay_page_that_is_not_agentpay_ends_the_purchase(monkeypatch):
    """The mark of the Agent Pay page survives the `bound` schedule and a failed read: never a third page."""
    pid, _, _ = await _wait(monkeypatch, REGULAR)
    pending = dict(REGULAR, id="pm_first", status="PENDING")
    await f._ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 1, pid)
    still = f._task(f._card("payment.method-add-await-card", {"status": "PENDING"}))
    assert await f._step(f.Rail().on(VIEW, f._methods(pending)).on(BOUND, still), pid) == "waiting_on_buyer"
    assert await f._step(f.Rail().on(VIEW, httpx.Response(503)), pid) == "rail_read_failed"
    row = await f._row(pid)
    assert row["last_error_code"].startswith("bound_sent:1:agentpay:")
    last = f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_first")))
    assert await f._step(last, pid) == "failed" and last.actions() == [VIEW]
    assert (await f._row(pid))["last_error_code"] == "mc_card_not_agentpay"


@pytest.mark.parametrize("card,outcome", [
    (dict(REGULAR, id="pm_first"), "binding_page_issued"), (dict(f.VISA, id="pm_first"), "method_ready")],
    ids=["regular", "visa"])
async def test_a_bound_answer_waits_for_the_card_list(monkeypatch, card, outcome):
    """`bound` says ACTIVE without the card's kind: the list decides, at the next poll."""
    pid, _, _ = await _wait(monkeypatch)
    await f._ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 1, pid)
    done = f._task(f._card("payment.method-add-await-card", {"status": "ACTIVE"}))
    bound = f.Rail().on(VIEW, f._methods(dict(card, status="PENDING"))).on(BOUND, done)
    assert await f._step(bound, pid) == "waiting_on_buyer"
    row = await f._row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == ("needs_payment_method", None, "bound_sent:1")
    assert await f._step(f.Rail().on(VIEW, f._methods(card)).on(ADD, _page("pm_second")), pid) == outcome


async def test_an_agentpay_card_that_was_not_added_is_asked_for_on_the_agentpay_page_again(monkeypatch):
    """Measured in the sandbox, 12-22: a passkey step that is not completed leaves the new card FAILED beside the old one."""
    from services.payment_orchestration import a2a_purchase_view
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    pid, _, _ = await _wait(monkeypatch, REGULAR)
    failed = dict(METHOD, id="pm_first", status="FAILED")
    again = f.Rail().on(VIEW, f._methods(REGULAR, failed)).on(ADD, _page("pm_second", "again"))
    assert await f._step(again, pid) == "binding_page_issued" and again.payload(ADD) == AGENTPAY
    row = await f._row(pid)
    assert (row["payment_method_id"], row["last_error_code"]) == ("pm_second", "bound_sent:0:agentpay:retry1")
    assert a2a_purchase_view.build_view(row)["card_step_reason"] == "card_not_added"
    ready = f.Rail().on(VIEW, f._methods(REGULAR, failed, dict(METHOD, id="pm_second")))
    assert await f._step(ready, pid) == "method_ready"
    assert (await f._row(pid))["payment_method_id"] == "pm_second"


async def test_why_a_card_was_not_added_names_the_agentpay_page(monkeypatch, caplog):
    pid, _, _ = await _wait(monkeypatch, REGULAR)
    failed = dict(METHOD, id="pm_first", status="FAILED", upstream={"code": "PASSKEY_NOT_CREATED", "message": "their own words"})
    assert await f._step(f.Rail().on(VIEW, f._methods(REGULAR, failed)), pid) == "failed"
    lines = [m for m in (r.getMessage() for r in caplog.records) if "said FAILED" in m]
    assert lines == [f"a2a_rail_worker: the provider said FAILED purchase={pid} page=card_mastercard code=PASSKEY_NOT_CREATED"]
    assert "their own words" not in caplog.text


@pytest.mark.parametrize("switch", [None, "1"])
async def test_a_lost_agentpay_request_is_no_try_after_a_failed_card(monkeypatch, switch):
    """Only a page asked for over a FAILED card is a try; with the switch off nothing ever says there was one."""
    if switch:
        monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, switch)
    pid, _, _ = await _wait(monkeypatch)
    lost = f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_first"))).on(ADD, httpx.Response(504))
    assert await f._step(lost, pid) == "outcome_unknown"
    failed = f._methods(dict(REGULAR, id="pm_first", status="FAILED"))
    assert await f._step(f.Rail().on(VIEW, failed), pid) == "reconciled"
    assert "retry" not in (await f._row(pid))["last_error_code"]
    then = f.Rail().on(VIEW, failed).on(ADD, _page("pm_2"))
    assert await f._step(then, pid) == ("binding_page_issued" if switch else "failed")
    assert then.actions() == ([VIEW, ADD] if switch else [VIEW])


async def test_the_agentpay_page_s_mark_survives_a_connection_lost_as_it_is_stored(monkeypatch):
    pid, _, _ = await _wait(monkeypatch)
    real = ledger.store_binding_page_as_holder

    async def lost(*args, **kwargs):
        await real(*args, **kwargs)
        raise RuntimeError("the connection was lost")

    monkeypatch.setattr(ledger, "store_binding_page_as_holder", lost)
    await f._ago("next_poll_at", 1, pid)
    await worker.run_tick(f._client(f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_first"))).on(ADD, _page("pm_2"))), "tick_mark")
    row = await f._row(pid)
    assert (row["payment_method_id"], row["last_error_code"]) == ("pm_2", "bound_sent:0:agentpay:again0:worker_error")


async def test_the_agent_is_told_when_a_mastercard_is_needed_once_more(monkeypatch):
    import hashlib
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import a2a_purchase_view, purchase_events
    monkeypatch.setenv(a2a_purchase_view.HOSTED_HOSTS_ENV, hashlib.sha256(f.HOST.encode()).hexdigest())
    pid, _, _ = await _wait(monkeypatch)
    parent = await parents.ensure_a2a_parent(pid)
    await purchase_events.detect()
    again = f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_first"))).on(ADD, _page("pm_2", "again"))
    assert await f._step(again, pid) == "binding_page_issued"
    for _ in range(2):
        await purchase_events.detect()
        rows = [dict(r) for r in await f.database.fetch_all(
            "SELECT payload FROM agent_purchase_events WHERE purchase_id = :p ORDER BY length(rail_state)", {"p": parent})]
        bodies = [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"] for r in rows]
        assert [(b["next_action"]["url"].rsplit("/", 1)[-1], b["detail"].get("card_step_reason")) for b in bodies][1:] == [
            ("again", "add_mastercard_again")]


def _reason(row):
    from services.payment_orchestration import a2a_purchase_view
    return a2a_purchase_view.build_view(row).get("card_step_reason")


async def test_tries_on_the_shared_page_count_on_the_agentpay_page_too(monkeypatch):
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    pid, _, _ = await _wait(monkeypatch)
    failed = dict(REGULAR, id="pm_first", status="FAILED")
    await f._step(f.Rail().on(VIEW, f._methods(failed)).on(ADD, _page("pm_2")), pid)
    to_agentpay = f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_2"))).on(ADD, _page("pm_3"))
    assert await f._step(to_agentpay, pid) == "binding_page_issued" and to_agentpay.payload(ADD) == AGENTPAY
    row = await f._row(pid)
    # The card just added WAS added: this page is for the Mastercard's setup, whatever failed before it.
    assert (row["last_error_code"], _reason(row)) == ("bound_sent:0:agentpay:again1", "add_mastercard_again")
    old = dict(REGULAR, id="pm_2")
    await f._step(f.Rail().on(VIEW, f._methods(old, dict(METHOD, id="pm_3", status="FAILED"))).on(ADD, _page("pm_4")), pid)
    row = await f._row(pid)
    assert (row["last_error_code"], _reason(row)) == ("bound_sent:0:agentpay:retry2", "card_not_added")
    last = f.Rail().on(VIEW, f._methods(old, dict(METHOD, id="pm_4", status="FAILED")))
    assert await f._step(last, pid) == "failed" and last.actions() == [VIEW]
    assert (await f._row(pid))["last_error_code"] == "card_binding_failed"


async def test_an_unseen_request_for_the_agentpay_page_is_read_then_asked_again(monkeypatch):
    pid, _, _ = await _wait(monkeypatch)
    cards = f._methods(dict(REGULAR, id="pm_first"))
    assert await f._step(f.Rail().on(VIEW, cards).on(ADD, httpx.Response(504)), pid) == "outcome_unknown"
    assert (await f._row(pid))["pending_write"] == ADD
    read = f.Rail().on(VIEW, cards)
    assert await f._step(read, pid) == "reconciled" and read.actions() == [VIEW]
    again = f.Rail().on(VIEW, cards).on(ADD, _page("pm_second"))
    assert await f._step(again, pid) == "binding_page_issued" and again.payload(ADD) == AGENTPAY


async def test_no_agentpay_page_for_a_purchase_mastercard_cannot_pay(monkeypatch):
    """Outside USD an Agent Pay card could not pay either: the shared page (a Visa can be added), then an end."""
    monkeypatch.setattr(worker, "MC_TOKEN_CURRENCIES", frozenset({"EUR"}))
    pid, provider, _ = await _wait(monkeypatch, REGULAR)
    assert provider.payload(ADD) == SHARED
    last = f.Rail().on(VIEW, f._methods(dict(REGULAR, id="pm_first")))
    assert await f._step(last, pid) == "failed" and last.actions() == [VIEW]
    assert (await f._row(pid))["last_error_code"] == "mc_card_not_agentpay"


async def test_a_regular_mastercard_chosen_before_the_flag_mints_nothing(monkeypatch):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    pid = await f._locked()
    provider = f.Rail().on(VIEW, f._methods(dict(REGULAR, id=f.VISA["id"])))
    assert await f._step(provider, pid) == "failed" and provider.actions() == [VIEW]
    assert (await f._row(pid))["last_error_code"] == "mc_card_not_agentpay"


def test_the_card_choice_offers_no_regular_mastercard(monkeypatch):
    cards = [REGULAR, dict(METHOD, id="pm_ap"), dict(f.VISA, id="pm_v")]
    for flag, offered in [("1", {"pm_ap", "pm_v"}), ("0", {"pm_regular", "pm_ap", "pm_v"})]:
        monkeypatch.setenv(rail.MC_FLAG, flag)
        assert {o["id"] for o in worker._card_options(cards)} == offered


@pytest.mark.parametrize("stated,cards,sent", [
    ("card:mastercard", [], AGENTPAY),                              # they said so: never the page that saves it as a regular one
    ("card:mastercard", [dict(REGULAR, payment_brand="visa")], AGENTPAY),
    ("card:mastercard", [REGULAR], AGENTPAY),
    ("card:visa", [REGULAR], SHARED), (None, [], SHARED),
])
async def test_a_buyer_who_said_mastercard_gets_the_page_it_can_pay_from_first(monkeypatch, stated, cards, sent):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    pid = await f._open()
    if stated:
        await _state_method(pid, stated)
    provider = f.Rail().on(VIEW, f._methods(*cards)).on(ADD, _page("pm_first"))
    assert await f._step(provider, pid) == "binding_page_issued" and provider.payload(ADD) == sent
    # "Add your Mastercard again" is for a buyer who was not asked how they pay.
    assert "card_step_reason" not in a2a_purchase_view.build_view(await f._row(pid))


# The kind is offered by `web` from its settings and opened here from this process's own: one of them off here only.
NO_MC_PAGE = pytest.mark.parametrize("name", [rail.MC_FLAG, rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV])


async def _ended_with_no_page(pid, provider, outcome):
    row = await f._row(pid)
    assert outcome == "failed" and ADD not in provider.actions() and set(provider.actions()) <= {VIEW}
    assert (row["state"], row["last_error_code"], row["pending_write"], row["buyer_action_url"], row["payment_token_id"]) == (
        "failed", "mc_checkout_disabled", None, None, None)


@NO_MC_PAGE
@pytest.mark.parametrize("cards", [[], [dict(REGULAR, payment_brand="visa")]], ids=["no-card", "a-visa"])
async def test_a_stated_mastercard_with_no_page_of_its_own_here_ends_before_any_page(monkeypatch, name, cards):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setenv(name, "0")
    pid = await f._open()
    await _state_method(pid, "card:mastercard")
    provider = f.Rail().on(VIEW, f._methods(*cards)).on(ADD, _page("pm_first"))
    await _ended_with_no_page(pid, provider, await f._step(provider, pid))


async def test_a_stated_mastercard_in_a_currency_its_page_does_not_take_ends_before_any_page(monkeypatch):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setattr(worker, "MC_TOKEN_CURRENCIES", frozenset({"EUR"}))
    pid = await f._open()
    await _state_method(pid, "card:mastercard")
    provider = f.Rail().on(VIEW, f._methods()).on(ADD, _page("pm_first"))
    await _ended_with_no_page(pid, provider, await f._step(provider, pid))


@NO_MC_PAGE
@pytest.mark.parametrize("stated", [None, "card:visa"])
async def test_who_said_visa_or_nothing_still_gets_the_shared_page(monkeypatch, name, stated):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setenv(name, "0")
    pid = await f._open()
    if stated:
        await _state_method(pid, stated)
    provider = f.Rail().on(VIEW, f._methods()).on(ADD, _page("pm_first"))
    assert await f._step(provider, pid) == "binding_page_issued" and provider.payload(ADD) == SHARED


@NO_MC_PAGE
async def test_another_try_after_a_failed_mastercard_page_never_opens_the_shared_one(monkeypatch, name):
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    monkeypatch.setenv(rail.MC_FLAG, "1")
    pid = await f._open()
    await _state_method(pid, "card:mastercard")
    provider = f.Rail().on(VIEW, f._methods()).on(ADD, _page("pm_first"))
    assert await f._step(provider, pid) == "binding_page_issued" and provider.payload(ADD) == AGENTPAY
    monkeypatch.setenv(name, "0")
    again = f.Rail().on(VIEW, f._methods(dict(METHOD, id="pm_first", status="FAILED"))).on(ADD, _page("pm_second"))
    outcome, row = await f._step(again, pid), await f._row(pid)
    assert outcome == "failed" and again.actions() == [VIEW]
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("failed", "mc_checkout_disabled", None)


@NO_MC_PAGE
@pytest.mark.parametrize("cards", [None, []], ids=["a-new-card", "every-saved-card-gone"])
async def test_from_the_card_choice_a_stated_mastercard_with_no_page_here_ends_too(monkeypatch, name, cards):
    """The two pages the choice opens: "Add a new card", and the one for who went back and has no saved card left."""
    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setenv(name, "0")
    monkeypatch.setattr(worker, "_card_choice_ready", lambda row: True)
    pid = await f._locked()
    await _state_method(pid, "card:mastercard")
    provider = f.Rail().on(ADD, _page("pm_first"))
    if cards is not None:
        provider.on(VIEW, f._methods(*cards))
        monkeypatch.setattr(ledger, "went_back", lambda text: 1)
    await f._ago("next_poll_at", 1, pid)
    [row] = [r for r in await ledger.claim_due_purchases(f.W, limit=50) if r["id"] == pid]
    row = {**dict(row), "card_new_requested_at": datetime.now(timezone.utc) if cards is None else None}
    await _ended_with_no_page(pid, provider, await worker._await_card_choice(worker._Step(f._client(provider), row, f.W)))


async def test_an_older_card_of_another_kind_never_answers_for_the_page_just_opened(monkeypatch):
    """`bound` names no card. The page is open beside the buyer's ACTIVE Mastercard, so its ACTIVE is not proof."""
    monkeypatch.setenv(rail.MC_FLAG, "0")
    pid = await f._open()
    await _state_method(pid, "card:visa")
    new = dict(REGULAR, id="pm_first", payment_brand="visa")
    provider = f.Rail().on(VIEW, f._methods(REGULAR), f._methods(REGULAR, dict(new, status="PENDING")),
                           f._methods(REGULAR, dict(new, status="PENDING")), f._methods(REGULAR, new)).on(
        ADD, _page("pm_first")).on(BOUND, f._task(f._card("payment.method-add-await-card", {"status": "ACTIVE"})))
    assert await f._step(provider, pid) == "binding_page_issued"
    await f._ago("state_entered_at", 100, pid)
    assert await f._step(provider, pid) == "waiting_on_buyer"      # `bound` said ACTIVE: read the list, do not believe it
    assert await f._step(provider, pid) == "waiting_on_buyer"
    assert (await f._row(pid))["state"] == "needs_payment_method"
    await f._step(provider, pid)
    row = await f._row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", "pm_first")


@pytest.mark.parametrize("stated,sent", [("card:mastercard", AGENTPAY), ("card:visa", SHARED), (None, SHARED)])
async def test_a_new_card_chosen_in_the_picker_opens_the_page_the_stated_one_can_pay_from(monkeypatch, stated, sent):
    monkeypatch.setenv(rail.MC_FLAG, "1")
    monkeypatch.setattr(worker, "_card_choice_ready", lambda row: True)
    pid = await f._locked()
    if stated:
        await _state_method(pid, stated)
    provider = f.Rail().on(ADD, _page("pm_first"))
    await f._ago("next_poll_at", 1, pid)
    [row] = [r for r in await ledger.claim_due_purchases(f.W, limit=50) if r["id"] == pid]
    row = {**dict(row), "card_new_requested_at": datetime.now(timezone.utc)}
    assert await worker._await_card_choice(worker._Step(f._client(provider), row, f.W)) == "binding_page_issued"
    assert provider.payload(ADD) == sent
