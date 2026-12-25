"""Offline producer envelopes through the actual rehearsal, transport, scrubber and relay."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from scripts.ops import a2a_mc_agentpay_usd_rehearsal as ui
from tests.test_a2a_rail_client import _card, _task, _text

rail = ui.rail
BASE = "https://rail-dev.test"
MEMBER = "test_member_private"
DPAN = "4895370012003478"  # synthetic Luhn-valid token from the checkout contract tests
NETWORK = dict(brand="mastercard", value=DPAN, expiryDate="1129", cvv="077", dynamicDataType="DTVC", cryptogram="")
METHOD = dict(id="pm_private", payment_brand="mastercard", status="ACTIVE", supported_credentials=[])
SETUP = rail.CheckoutSetup("https://store.test/cart/fixture",
                           dict(first_name="Test", last_name="Buyer", email="buyer@example.test", country="US",
                                city="Test", address1="Test Street", phone="0000000000", state="NY", zip_code="00000"),
                           "Test Buyer", "test_order_private", 2198, "USD")
ADD = "payment.method-add#submit"
BOUND = "payment.method-add-required-card#bound"
VIEW = "payment.method-view#submit"
MINT = "payment.token-setup#submit"
SELECT = "payment.method-list#select-method"
PAID = "payment.mc-action-required#paid"
POLL = "payment.await#poll"
SUBMIT = "checkout.setup#submit"
CANCEL = "checkout.confirm#cancel"


class Fake:
    def __init__(self):
        self.now = 0
        self.calls = []
        self.times = []
        self.contexts = {}
        self.opened = []
        self.prompts = []
        self.picker = True
        self.direct_at = None
        self.change = lambda action, response: response

    async def sleep(self, seconds):
        self.now += seconds

    def confirm(self, prompt, word):
        if word == "CONTINUED":
            assert self.calls[-1] == POLL and self.now >= 65
        self.prompts.append(word)

    def answer(self, key, payload):
        if key == ADD:
            assert payload == {"brand": "mastercard_agentpay"}
            return _card("payment.method-add-required-card",
                         dict(linkUrl=BASE + "/bind_private", paymentMethodId=METHOD["id"]))
        if key == BOUND:
            return _card(ui.ADD_WAIT, {"status": "PENDING"})
        if key == ui.ADD_WAIT + "#poll":
            return _card(ui.ADD_WAIT, {"status": "ACTIVE"})
        if key == VIEW or (key == MINT and self.picker):
            return _card("payment.method-list", {"methods": [METHOD.copy()]})
        if key in (MINT, SELECT):
            return _card("payment.mc-action-required",
                         dict(authenticationUrl=BASE + "/approve_private", paymentTokenId="ptk_private"))
        if ((key == PAID and self.calls.count(PAID) == 2)
                or (key == POLL and self.calls.count(POLL) == self.direct_at)):
            return _card("payment.token-result", dict(status="ACTIVE", paymentTokenId="ptk_private",
                                                      paymentBrand="mastercard", networkToken=NETWORK.copy()))
        if key in (PAID, POLL):
            return _card("payment.await", {"status": "ACTIVE" if self.now > 65 and not self.direct_at else "PENDING"})
        if key == SUBMIT:
            return _card("checkout.confirm", dict(merchant="store.test", cardBrand="mastercard",
                                                   shipping=payload["shipping"], cardLast4=DPAN[-4:]),
                         ("confirm", "cancel", "edit"), kind="confirm")
        if key == CANCEL:
            return _text("private cancellation message")
        pytest.fail("Unexpected action")

    def request(self, request):
        assert request.url.host == "rail-dev.test"
        if request.url.path == rail.TOKEN_PATH:
            self.member = json.loads(request.content)["member_id"]
            self.key = json.loads(request.content)["api_key"]
            return httpx.Response(200, json={"access_token": "private_bearer", "expires_in": 3600})
        assert request.url.path == rail.MESSAGE_PATH
        msg = json.loads(request.content)["params"]["message"]
        data = msg["parts"][0]["data"]
        key = data["component"] + "#" + data["action"]
        self.calls.append(key)
        self.times.append(self.now)
        self.contexts[key] = msg["contextId"]
        if key == MINT:
            self.mint = data["payload"]
        if key == SELECT:
            self.select = data["payload"]
        if key == SUBMIT:
            card = data["payload"]["card"]
            self.mapped = card == dict(number=DPAN, cvv="077", expiry="11/29", name="Test Buyer", brand="mastercard")
        if key in (PAID, POLL, CANCEL):
            assert data["payload"] == {}
        answer = _task(self.answer(key, data["payload"]))
        answer["result"]["contextId"] = msg["contextId"]
        answer["result"]["history"][0]["contextId"] = msg["contextId"]
        return httpx.Response(200, json=self.change(key, answer))

    def client(self, setup):
        return rail.SandboxMCClient(BASE, "private_api_key", with_setup=setup,
                                    transport=httpx.MockTransport(self.request), clock=lambda: self.now)

    def run(self, setup=True):
        self.last_client = self.client(setup)
        return ui.Rehearsal(self.last_client, MEMBER, 2198, SETUP if setup else None).run()


@pytest.fixture
def fake(monkeypatch):
    for flag in (rail.MC_FLAG, rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV,
                 rail.A2A_RAIL_ENABLED_ENV, "A2A_RAIL_TOKEN_STEP_ENABLED"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    sandbox, other = [hashlib.sha256(host).hexdigest() for host in (b"rail-dev.test", b"rail.test")]
    monkeypatch.setattr(rail, "SANDBOX_HOST_SHA256", sandbox)
    monkeypatch.setattr(rail, "ALLOWED_HOST_SHA256", frozenset({sandbox, other}))
    provider = Fake()
    monkeypatch.setattr(ui, "browser", lambda url=None: provider.opened.append((provider.now, url)))
    monkeypatch.setattr(ui, "confirm", provider.confirm)
    monkeypatch.setattr(ui, "time", SimpleNamespace(monotonic=lambda: provider.now))
    monkeypatch.setattr(ui, "asyncio", SimpleNamespace(sleep=provider.sleep))
    return provider


@pytest.mark.parametrize("setup", [False, True])
@pytest.mark.parametrize("picker", [False, True])
@pytest.mark.parametrize("direct_at", [None, 7, 12])
async def test_full_sequence(fake, setup, picker, caplog, capsys, direct_at):
    fake.picker = picker
    fake.direct_at = direct_at
    await fake.run(setup)
    sequence = [ADD, BOUND, ui.ADD_WAIT + "#poll", VIEW, MINT] + [SELECT] * picker
    approval = [PAID] + [POLL] * (direct_at or 7) + ([] if direct_at else [PAID])
    assert fake.calls == sequence + approval + [SUBMIT, CANCEL] * setup
    assert fake.times[fake.calls.index(PAID)] == 35
    assert fake.opened[-1] == (5, BASE + "/approve_private")
    assert fake.mint.pop("external_transaction_id").startswith("usd_")
    assert fake.mint == dict(amount_cents=2198, payment_method_id=METHOD["id"], dynamic_data_type="DTVC", currency="USD")
    if picker:
        assert fake.select == dict(id=METHOD["id"], payment_brand="mastercard", dynamic_data_type="DTVC")
    assert fake.contexts[PAID] == fake.contexts[MINT] == fake.contexts[POLL] != fake.contexts[ADD]
    assert fake.last_client.validated
    if setup:
        assert fake.mapped and fake.contexts[SUBMIT] == fake.contexts[CANCEL] != fake.contexts[PAID]
        assert fake.last_client.checkout_counts == (1, 1, 0)
        assert fake.prompts == ["BOUND", "CONTINUED"]
    output = "\n".join(record.getMessage().split(" elapsed_s=")[0] for record in caplog.records)
    output += "".join(capsys.readouterr())
    assert ("source=poll" if direct_at else "source=post_active_paid") in output
    assert "Response " not in output
    for secret in (DPAN, BASE, "private", MEMBER, SETUP.idempotency_key, SETUP.shipping["email"], "077", "1129"):
        assert secret not in output


@pytest.mark.parametrize("setup", [True, False])
@pytest.mark.parametrize("occurrence", [1, 6])
async def test_even_a_valid_token_before_continue_stops(fake, setup, occurrence):
    fake.direct_at = occurrence
    with pytest.raises(ui.Stop, match="response_not_ok"):
        await fake.run(setup)
    assert fake.prompts == ["BOUND"] and fake.calls[-1] == POLL
    assert fake.calls.count(PAID) == 1 and not fake.last_client.validated


@pytest.mark.parametrize("setup", [True, False])
@pytest.mark.parametrize("case", ["valid", "context", "multiple", "failed", "scrubbed", "expired", "wrong_id"])
async def test_direct_result_consumes_poll_and_cannot_be_refetched(fake, setup, case):
    fake.direct_at = 7

    def change(action, answer):
        if action == POLL and fake.calls.count(POLL) == 7:
            task = answer["result"]
            parts = task["history"][0]["parts"]
            if case == "context":
                task["contextId"] = "other"
            elif case == "multiple":
                parts.append(_card("payment.await", {"status": "ACTIVE"}))
            elif case == "failed":
                task["status"]["state"] = "failed"
            elif case == "scrubbed":
                parts.append(_text("private message CVV 123"))
            elif case == "expired":
                fake.now += 300
            elif case == "wrong_id":
                parts[0]["data"]["data"]["paymentTokenId"] = "other"
        return answer

    fake.change = change
    if case == "valid":
        await fake.run(setup)
    else:
        with pytest.raises(ui.Stop):
            await fake.run(setup)
        assert not fake.last_client.validated and SUBMIT not in fake.calls
    client = fake.last_client
    assert fake.calls.count(PAID) == 1 and fake.calls.count(POLL) == 7
    before = list(fake.calls)
    for component, action in (ui.POLL, rail.MC_PAID):
        args = dict(member_id=MEMBER, context_id=fake.contexts[POLL], component=component, action=action)
        with pytest.raises(rail.ActionNotAllowed):
            if setup:
                await client.relay_token_to_checkout(**args, expected_marker="DTVC", expected_token_id="ptk_private",
                                                     checkout_context_id=client.fresh_context(MEMBER, "cart"), setup=SETUP)
            else:
                await client.send_action(**args)
    assert fake.calls == before


@pytest.mark.parametrize("direct", [True, False])
async def test_acknowledgment_requires_delayed_pending_and_same_context(fake, direct):
    fake.direct_at = 3 if direct else None
    client = fake.client(False)
    run = ui.Rehearsal(client, MEMBER, 2198, None)
    await run.request_page(METHOD["id"])
    fake.now = 30
    await run.send(run.pay, rail.MC_PAID, "payment.await")
    fake.now = 59
    await run.send(run.pay, ui.POLL, "payment.await")
    fake.now = 60
    with pytest.raises(rail.ActionNotAllowed):
        client.acknowledge_continue(run.pay, 360)
    await run.send(run.pay, ui.POLL, "payment.await")
    with pytest.raises(rail.ActionNotAllowed):
        client.acknowledge_continue(run.enroll, 360)
    client.acknowledge_continue(run.pay, 360)
    with pytest.raises(rail.ActionNotAllowed):
        client.acknowledge_continue(run.pay, 360)
    fake.now = 70
    await run.credential_step(ui.POLL, "ptk_private")
    assert client.validated is direct
    if not direct:
        await run.credential_step(rail.MC_PAID, "ptk_private")
    assert client.validated and fake.calls.count(PAID) == (1 if direct else 2)


async def test_direct_late_setup_response_still_cancels(fake):
    fake.direct_at = 7

    def slow(action, answer):
        if action == SUBMIT:
            fake.now += 300
        return answer

    fake.change = slow
    await fake.run()
    assert fake.calls[-3:] == [POLL, SUBMIT, CANCEL]
    assert fake.last_client.checkout_counts == (1, 1, 0)


def alter(fake, key, edit, occurrence=1):
    def change(action, answer):
        if key == action and fake.calls.count(key) == occurrence:
            edit(answer["result"]["history"][0]["parts"][0]["data"]["data"])
        return answer
    fake.change = change


@pytest.mark.parametrize("key", [VIEW, MINT])
@pytest.mark.parametrize("receipt", [None, {}, {"networkToken": NETWORK, "authentication": "private_receipt"}])
async def test_method_receipts_are_discarded_and_still_counted(fake, key, receipt, monkeypatch, capsys, caplog):
    alter(fake, key, lambda data: data.update(methods=[
        dict(METHOD, upstream_card_info=receipt), dict(METHOD, id="other", upstream_card_info=None)]))
    original = ui.single
    checked = []

    def inspect(result, context, *components):
        if fake.calls[-1] == key:
            assert result.credential_fields_stripped == 2
            assert result.cards[0].data == {"methods": [METHOD, dict(METHOD, id="other")]}
            checked.append(True)
        return original(result, context, *components)

    monkeypatch.setattr(ui, "single", inspect)
    await fake.run(setup=False)
    assert checked == [True] and fake.last_client.validated
    assert fake.calls.count(SELECT) == 1 and fake.calls[-1] == PAID
    output = "".join(capsys.readouterr()) + caplog.text
    assert "Discarded payment.method-list upstream_card_info" in output
    assert "private" not in output and DPAN not in output


@pytest.mark.parametrize("key", [VIEW, MINT])
@pytest.mark.parametrize("extra", [
    {"cvv": "private_value"}, {"networkToken": NETWORK}, {"other": {"upstream_card_info": {}}},
    {"upstreamCardInfo": None}, {"upstream_card_info_extra": {}}, {"note": "CVV 123"},
    {"upstream_card_info": "private_value"}, {"upstream_card_info": []},
])
async def test_method_receipt_never_excuses_other_removals_or_invalid_types(fake, key, extra):
    alter(fake, key, lambda d: d["methods"][0].update({"upstream_card_info": {}, **extra}))
    with pytest.raises(ui.Stop, match="(credential_fields_stripped|card_code_scrubbed)"):
        await fake.run()
    assert fake.calls[-1] == key and SELECT not in fake.calls
    if key == MINT:
        with pytest.raises(rail.ActionNotAllowed):
            await fake.last_client.send_action(
                member_id=MEMBER, context_id=fake.contexts[MINT], component="payment.method-list",
                action="select-method", payload=dict(id=METHOD["id"], payment_brand="mastercard",
                                                    dynamic_data_type="DTVC"))
        assert SELECT not in fake.calls


@pytest.mark.parametrize("key", [VIEW, MINT])
@pytest.mark.parametrize("change", [
    {"id": "other"}, {"payment_brand": "visa"}, {"status": "PENDING"}, {"duplicate": True},
])
async def test_receipt_does_not_replace_unique_active_mastercard_match(fake, key, change):
    row = dict(METHOD, upstream_card_info={})
    rows = [row, row] if "duplicate" in change else [{**row, **change}]
    alter(fake, key, lambda d: d.update(methods=rows))
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == key


@pytest.mark.parametrize("key", [ADD, BOUND, SELECT, PAID, POLL])
async def test_receipt_shaped_data_on_other_components_is_refused(fake, key):
    alter(fake, key, lambda d: d.update(methods=[dict(METHOD, upstream_card_info=None)]))
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == key


@pytest.mark.parametrize("change", [
    {"dynamicDataType": "DAVV"}, {"dynamicDataType": "DSRP"}, {"cvv": "７７７"}, {"cvv": 123},
    {"brand": ""}, {"cvv": "12"}, {"expiryDate": "1329"}, {"value": "bad"}, {"brand": "visa"}, {"cryptogram": "nonempty"},
])
@pytest.mark.parametrize("setup", [True, False])
@pytest.mark.parametrize("direct", [True, False])
async def test_malformed_token_never_reaches_setup(fake, change, setup, direct):
    fake.direct_at = 7 if direct else None
    alter(fake, POLL if direct else PAID, lambda d: d["networkToken"].update(change), 7 if direct else 2)
    with pytest.raises((ui.Stop, rail.ActionNotAllowed)):
        await fake.run(setup)
    assert fake.calls.count(PAID) == (1 if direct else 2) and fake.calls[-1] == (POLL if direct else PAID)
    assert not fake.last_client.validated


@pytest.mark.parametrize("change", [
    {"paymentTokenId": "other"}, {"paymentBrand": "visa"}, {"networkToken": None}, {"status": "PENDING"},
])
@pytest.mark.parametrize("direct", [True, False])
async def test_mismatched_result(fake, change, direct):
    fake.direct_at = 7 if direct else None
    alter(fake, POLL if direct else PAID, lambda d: d.update(change), 7 if direct else 2)
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == (POLL if direct else PAID) and fake.calls.count(PAID) == (1 if direct else 2)


@pytest.mark.parametrize("key,change", [
    (BOUND, {"paymentMethodId": "other"}), (ui.ADD_WAIT + "#poll", {"paymentMethodId": "other"}),
    (VIEW, {"methods": []}), (SELECT, {"paymentTokenId": None}),
    (MINT, {"methods": [METHOD, METHOD]}), (MINT, {"methods": [dict(METHOD, status="PENDING")]}),
    (POLL, {"networkToken": NETWORK}), (POLL, {"status": "FAILED"}), (POLL, {"status": "ACTIVE"}),
    (PAID, {"status": "ACTIVE"}), (POLL, {"other": "unrecognized"}),
])
async def test_unexpected_responses_stop_at_once(fake, key, change):
    alter(fake, key, lambda d: d.update(change))
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == key and fake.calls.count(PAID) <= 1


@pytest.mark.parametrize("first", [True, False])
async def test_immediate_token_or_second_await_is_not_success(fake, first):
    def change(action, answer):
        if action == PAID and fake.calls.count(action) == (1 if first else 2):
            part = (_card("payment.token-result", dict(status="ACTIVE", networkToken=NETWORK, paymentTokenId="ptk_private"))
                    if first else _card("payment.await", {"status": "ACTIVE"}))
            answer["result"]["history"][0]["parts"] = [part]
        return answer
    fake.change = change
    with pytest.raises((ui.Stop, rail.ActionNotAllowed)):
        await fake.run()
    assert fake.calls[-1] == PAID and fake.calls.count(PAID) == (1 if first else 2)


@pytest.mark.parametrize("key", [PAID, POLL, SUBMIT, CANCEL])
async def test_transport_failure_never_retries(fake, key):
    def change(action, answer):
        if action == key:
            raise httpx.ReadTimeout("private_failure")
        return answer
    fake.change = change
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == key and fake.calls.count(key) == 1


@pytest.mark.parametrize("change", [
    {"merchant": "other.test"}, {"cardLast4": "9999"}, {"cardBrand": "visa"}, {"shipping": {}},
    {"cvv": "077"}, {"errors": ["test"]},
])
async def test_wrong_checkout_stops(fake, change):
    alter(fake, SUBMIT, lambda d: d.update(change))
    with pytest.raises(ui.Stop):
        await fake.run()
    if "cardLast4" in change or "cvv" in change:
        assert fake.calls[-1] == SUBMIT and CANCEL not in fake.calls
    else:
        assert fake.calls[-2:] == [SUBMIT, CANCEL] and fake.calls.count(CANCEL) == 1


@pytest.mark.parametrize("url", ["http://rail-dev.test/auth", "https://sub.rail-dev.test/auth",
                                 "https://rail-dev.test@else.test/auth", "https://rail-dev.test:443/auth",
                                 "https://rail-dev.test.evil.test/auth", "https://rail-dev.test\\@evil.test/"])
async def test_origin_before_browser(fake, url):
    alter(fake, SELECT, lambda d: d.update(authenticationUrl=url))
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == SELECT and all(u != url for _, u in fake.opened)


@pytest.mark.parametrize("env", ["production", "sandbox", "development", "test", ""])
def test_refuse_before_io(fake, monkeypatch, env):
    monkeypatch.setenv("PIVOTA_ENV", env)
    with pytest.raises(rail.ActionNotAllowed):
        fake.client(True)
    assert not fake.calls


@pytest.mark.parametrize("pair", [("checkout.confirm", "confirm"), ("checkout.result", "retry"),
                                  ("payment.charge-token", "submit"), ("order", "pay"),
                                  ("checkout.setup", "submit"), ("checkout.confirm", "cancel"),
                                  ("payment.method-remove", "submit"), rail.MC_PAID])
async def test_action_boundary_even_if_runner_requests_it(fake, pair):
    client = fake.client(True)
    with pytest.raises(rail.ActionNotAllowed):
        await client.send_action(member_id=MEMBER, context_id=client.context_for(MEMBER, "test"),
                                 component=pair[0], action=pair[1])
    assert not fake.calls


@pytest.mark.parametrize("flag", [rail.MC_FLAG, rail.A2A_RAIL_ENABLED_ENV, "A2A_RAIL_TOKEN_STEP_ENABLED",
                                  rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV])
def test_missing_flag_blocks_setup_mode(fake, monkeypatch, flag):
    monkeypatch.delenv(flag)
    with pytest.raises(rail.ActionNotAllowed):
        fake.client(True)


@pytest.mark.parametrize("direct", [False, True])
async def test_token_only_works_with_checkout_off_and_cannot_cancel(fake, monkeypatch, direct):
    fake.direct_at = 7 if direct else None
    monkeypatch.delenv(rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV)
    await fake.run(False)
    monkeypatch.setenv(rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    client = fake.last_client
    for component, action in (("checkout.confirm", "cancel"), rail.MC_PAID, ui.POLL):
        with pytest.raises(rail.ActionNotAllowed):
            await client.send_action(member_id=MEMBER, context_id=fake.contexts[PAID],
                                     component=component, action=action)
    assert fake.calls[-1] == (POLL if direct else PAID) and fake.calls.count(PAID) == (1 if direct else 2)


def test_other_allowlisted_api_origin_is_refused(fake):
    with pytest.raises(rail.A2ARailConfigError):
        rail.SandboxMCClient("https://rail.test", "fake", with_setup=False)


@pytest.mark.parametrize("key", [ADD, PAID, POLL, SUBMIT, CANCEL])
async def test_conversation_change_stops(fake, key):
    def change(action, answer):
        if key == action:
            answer["result"]["contextId"] = "other"
        return answer
    fake.change = change
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == key and "VERIFIED" not in fake.prompts


async def test_final_paid_requires_matching_context_before_setup(fake):
    def change(action, answer):
        if action == PAID and fake.calls.count(PAID) == 2:
            answer["result"]["contextId"] = "other"
        return answer
    fake.change = change
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == PAID and SUBMIT not in fake.calls


@pytest.mark.parametrize("bad", ["checkout.await", "checkout.result", "error"])
async def test_ambiguous_cancellation_cannot_be_attested(fake, bad):
    def change(action, answer):
        if action == CANCEL:
            answer["result"]["history"][0]["parts"].append(_card(bad, {}))
        return answer
    fake.change = change
    with pytest.raises(ui.Stop, match="cancel_unresolved"):
        await fake.run()
    assert fake.calls.count(CANCEL) == 1 and "VERIFIED" not in fake.prompts


async def test_expected_cancel_is_counted_without_attestation_or_retry(fake, capsys):
    await fake.run()
    assert "PASS setup=1 cancel=1 confirm=0" in capsys.readouterr().out
    assert fake.prompts == ["BOUND", "CONTINUED"]
    assert fake.calls[-1] == CANCEL and fake.calls.count(CANCEL) == 1
    with pytest.raises(rail.ActionNotAllowed):
        await fake.last_client.send_action(member_id=MEMBER, context_id=fake.contexts[CANCEL],
                                           component="checkout.confirm", action="cancel")
    assert fake.calls.count(CANCEL) == 1


@pytest.mark.parametrize("delay,reason", [(510, "continue_timeout"), (570, "continue_timeout")])
async def test_operator_deadlines(fake, monkeypatch, delay, reason):
    def slow(prompt, word):
        if word == "CONTINUED":
            fake.now += delay
    monkeypatch.setattr(ui, "confirm", slow)
    with pytest.raises(ui.Stop, match=reason):
        await fake.run()
    assert fake.calls.count(PAID) == 1 and SUBMIT not in fake.calls


async def test_stop_when_approval_stays_pending(fake):
    def pending(action, answer):
        if action == POLL:
            answer["result"]["history"][0]["parts"][0]["data"]["data"] = {"status": "PENDING"}
        return answer
    fake.change = pending
    with pytest.raises(ui.Stop, match="approval_timeout"):
        await fake.run()
    assert fake.now <= 365 and fake.calls.count(PAID) == 1


async def test_read_live_dials_before_second_paid(fake, monkeypatch):
    def pause(action, answer):
        if action == POLL and fake.now > 65:
            monkeypatch.setenv(rail.MC_FLAG, "0")
        return answer
    fake.change = pause
    with pytest.raises(rail.ActionNotAllowed):
        await fake.run()
    assert fake.calls[-1] == POLL and fake.calls.count(PAID) == 1


def test_browser_uses_stdin_without_url_on_command_line(monkeypatch):
    seen = {}

    def spy(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ui.subprocess, "run", spy)
    url = BASE + '/private_link?a="dangerous"'
    ui.browser(url)
    assert json.dumps(url) in seen["input"] and url not in str(seen["cmd"])
    assert "about:blank" in seen["input"] and seen["env"] == {}
    assert seen["stderr"] == seen["stdout"] == ui.subprocess.DEVNULL


def mock_caffeinate(monkeypatch):
    guard = MagicMock()
    guard.__enter__.return_value = guard
    guard.poll.return_value = None
    battery = SimpleNamespace(returncode=0, stdout="Now drawing from 'Battery Power'")
    monkeypatch.setattr(ui, "subprocess", SimpleNamespace(
        DEVNULL=ui.subprocess.DEVNULL, Popen=MagicMock(return_value=guard), run=MagicMock(return_value=battery)))
    return guard


def prepare_cli(fake, monkeypatch, mode):
    import asyncio
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(ui, "sys", SimpleNamespace(argv=["runner", mode], stdin=tty, stdout=tty, stderr=tty))
    monkeypatch.setattr(ui.asyncio, "run", asyncio.run, raising=False)
    monkeypatch.setenv(rail.A2A_RAIL_BASE_URL_ENV, BASE)
    monkeypatch.setenv(rail.A2A_RAIL_API_KEY_ENV, "ignored")
    guard = mock_caffeinate(monkeypatch)
    real = rail.SandboxMCClient
    monkeypatch.setattr(rail, "SandboxMCClient",
                        lambda *a, **kw: real(*a, **kw, transport=httpx.MockTransport(fake.request),
                                              clock=lambda: fake.now))
    fields = iter(["2198", "store.test", SETUP.checkout_url])
    def answer(prompt):
        if prompt == "Testing API key":
            return "private_prompt_key"
        if prompt.startswith("Test shipping "):
            return SETUP.shipping[prompt.removeprefix("Test shipping ")]
        return next(fields)
    monkeypatch.setattr(ui, "private", answer)
    return guard


@pytest.mark.parametrize("key,stage", [(VIEW, "method_view"), (MINT, "token_setup")])
@pytest.mark.parametrize("reason", [
    "unexpected_card_count", "context_mismatch", "unexpected_task_state", "response_not_ok",
    "credential_fields_stripped", "card_code_scrubbed",
])
def test_list_stop_diagnostics_are_fixed_and_do_not_retry(fake, monkeypatch, capsys, key, stage, reason):
    prepare_cli(fake, monkeypatch, ui.TOKEN_ONLY)

    def change(action, answer):
        if action != key:
            return answer
        task = answer["result"]
        parts = task["history"][0]["parts"]
        data = parts[0]["data"]["data"]
        data["methods"][0]["upstream_card_info"] = {"authentication": "private_receipt"}
        if reason == "unexpected_card_count":
            parts.append(_card("private_component", {}))
        elif reason == "context_mismatch":
            task["contextId"] = "private_context"
        elif reason == "unexpected_task_state":
            task["status"]["state"] = "working"
        elif reason == "response_not_ok":
            task["status"]["state"] = "failed"
        elif reason == "credential_fields_stripped":
            data["upstream_card_info"] = None  # wrong location, in addition to the valid receipt
        else:
            parts.append(_text("private message CVV 123"))
        return answer

    fake.change = change
    assert ui.main() == 1
    assert fake.calls[-1] == key and fake.calls.count(key) == 1
    output = "".join(capsys.readouterr())
    assert f"STOP {stage} {reason} Do not retry an uncertain action." in output
    assert "private" not in output and "123" not in output and "Discarded" not in output


@pytest.mark.parametrize("case,expected", [
    ("failed", "http_status=200 task_state=failed kind=cards components=payment.await"),
    ("error", "http_status=200 task_state=completed kind=error_card components=error,other"),
    ("text", "http_status=200 task_state=completed kind=unexpected_text components=none"),
    ("rpc", "http_status=200 task_state=none kind=protocol_error components=none"),
    ("timeout", "http_status=none task_state=none kind=timeout components=none"),
    ("transport", "http_status=none task_state=none kind=transport components=none"),
    ("http", "http_status=503 task_state=none kind=http_error components=none"),
    ("token", "http_status=200 task_state=completed kind=protocol_error components=payment.token-result(cleared)"),
])
def test_failed_approval_poll_diagnostic(fake, monkeypatch, capsys, caplog, case, expected):
    original = fake.request

    def request(req):
        response = original(req)
        if case == "http" and fake.calls.count(POLL) == 7:
            return httpx.Response(503, text="private body")
        return response

    def change(action, answer):
        if action != POLL or fake.calls.count(POLL) != 7:  # first poll after Continue
            return answer
        task = answer["result"]
        parts = task["history"][0]["parts"]
        if case == "failed":
            task["status"].update(state="failed", message="private message")
        elif case == "error":
            parts[:] = [_card("error", {"code": "PRIVATE_CODE", "message": BASE, "networkToken": NETWORK}),
                        _card("private_component", {"private_field": "private_value"})]
        elif case == "text":
            parts[:] = [_text("private message CVV 123")]
        elif case == "rpc":
            return {"error": {"message": "private failure"}}
        elif case == "timeout":
            raise httpx.ReadTimeout("private timeout")
        elif case == "transport":
            raise httpx.ConnectError("private failure")
        elif case == "token":
            parts[:] = [_card("payment.token-result", dict(status="ACTIVE", networkToken=NETWORK,
                                                         paymentTokenId="wrong_private"))]
        return answer

    monkeypatch.setattr(fake, "request", request)
    fake.change = change
    prepare_cli(fake, monkeypatch, ui.TOKEN_ONLY)
    assert ui.main() == 1
    output = "".join(capsys.readouterr())
    assert output.count("Response ") == 1 and "Response " + expected in output
    assert "STOP approval response_not_ok Do not retry an uncertain action." in output
    assert fake.calls[-1] == POLL and fake.calls.count(POLL) == 7 and fake.calls.count(PAID) == 1
    assert SUBMIT not in fake.calls and CANCEL not in fake.calls
    assert "private_component" not in caplog.text
    assert not any(secret in output for secret in ("private", "PRIVATE_CODE", "123", DPAN, BASE, "077", "1129"))
    if case in ("error", "text", "token"):
        assert "stripped=True" in output
    if case == "text":
        assert "text=True" in output and "card_codes=True" in output


@pytest.mark.parametrize("mode", [ui.TOKEN_ONLY, ui.SETUP_CANCEL])
def test_first_paid_early_token_keeps_only_a_fixed_signal(fake, monkeypatch, capsys, mode):
    prepare_cli(fake, monkeypatch, mode)
    original = ui.single
    seen = []

    def inspect(result, context, *components):
        if fake.calls[-1] == PAID:
            assert not result.ok and result.kind == "protocol_error"
            assert result.may_write and not result.resend_safe
            assert result.cards == [] and result.credential_fields_stripped > 0
            seen.append(True)
        return original(result, context, *components)

    def change(action, answer):
        if action == PAID:
            answer["result"]["history"][0]["parts"] = [
                _card("payment.token-result", dict(status="ACTIVE", paymentTokenId="ptk_private",
                                                    networkToken=NETWORK, extra="private_echo"))]
        return answer

    monkeypatch.setattr(ui, "single", inspect)
    fake.change = change
    assert ui.main() == 1
    assert seen == [True] and fake.calls[-1] == PAID and fake.calls.count(PAID) == 1
    output = "".join(capsys.readouterr())
    assert "components=payment.token-result(cleared)" in output and "STOP first_paid response_not_ok" in output
    assert "private" not in output and DPAN not in output


def test_first_paid_timeout_is_an_uncertain_write(fake, monkeypatch, capsys):
    prepare_cli(fake, monkeypatch, ui.TOKEN_ONLY)

    def change(action, answer):
        if action == PAID:
            raise httpx.ReadTimeout("private timeout")
        return answer

    fake.change = change
    assert ui.main() == 1
    assert fake.calls.count(PAID) == 1 and fake.calls[-1] == PAID
    output = "".join(capsys.readouterr())
    assert "Response http_status=none task_state=none kind=outcome_unknown components=none" in output
    assert "STOP first_paid response_not_ok" in output and "private" not in output


@pytest.mark.parametrize("status", [True, 99, 600, "503", 500.0, "private_status\nPASS"])
def test_response_diagnostic_bounds_and_redacts_unknown_values(status, capsys):
    cards = [rail.Card("private_component", "private_kind", {"key": "private_data"}, ())] * 50
    result = rail.A2AResult(kind="private_kind", cards=cards, task_state="private_state",
                            http_status=status, context_id="private_context", error_code="PRIVATE_CODE")
    with pytest.raises(ui.Stop, match="^response_not_ok$"):
        ui.single(result, "private_context", "payment.await")
    assert capsys.readouterr().out == (
        "Response http_status=none task_state=other kind=other components=other,other,other,other,more "
        "text=False stripped=False card_codes=False\n")


@pytest.mark.parametrize("mode", [ui.TOKEN_ONLY, ui.SETUP_CANCEL])
def test_direct_token_with_prose_never_leaks_or_refetches(fake, monkeypatch, capsys, caplog, mode):
    prepare_cli(fake, monkeypatch, mode)
    fake.direct_at = 9

    def change(action, answer):
        if action == POLL and fake.calls.count(POLL) == fake.direct_at:
            parts = answer["result"]["history"][0]["parts"]
            parts.append(_text("private token summary " + DPAN))
        return answer

    fake.change = change
    assert ui.main() == 0
    assert fake.calls.count(PAID) == 1 and fake.calls.count(POLL) == 9
    assert fake.calls[fake.calls.index(PAID) + 10:] == ([SUBMIT, CANCEL] if mode == ui.SETUP_CANCEL else [])
    output = "".join(capsys.readouterr()) + caplog.text
    assert "source=poll" in output and "post_active_paid" not in output
    assert "private" not in output and DPAN not in output and BASE not in output


@pytest.mark.parametrize("mode", [ui.TOKEN_ONLY, ui.SETUP_CANCEL, "unexpected"])
def test_command_line_offline(fake, monkeypatch, mode, capsys):
    guard = prepare_cli(fake, monkeypatch, mode)
    assert ui.main() == (2 if mode == "unexpected" else 0)
    ui.subprocess.run.assert_not_called()  # neither mode probes the power source
    if mode == "unexpected":
        ui.subprocess.Popen.assert_not_called()
        assert not fake.calls
    else:
        ui.subprocess.Popen.assert_called_once()
        assert ui.subprocess.Popen.call_args.args[0] == ["/usr/bin/caffeinate", "-i", "-w", str(ui.os.getpid())]
        guard.terminate.assert_called_once()
        assert fake.calls[-1] == (CANCEL if mode == ui.SETUP_CANCEL else PAID)
        assert ("TOKEN-PASS" in fake.prompts) == (mode == ui.SETUP_CANCEL)
        assert fake.member.startswith("mc_test_") and fake.key == "private_prompt_key"
    output = "".join(capsys.readouterr())
    assert "private" not in output and "mc_test_" not in output


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("private secret")])
def test_cli_failure_never_prints_error_or_retries(fake, monkeypatch, capsys, error):
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(ui, "sys", SimpleNamespace(argv=["runner", ui.TOKEN_ONLY], stdin=tty, stdout=tty, stderr=tty))
    monkeypatch.setattr(ui, "private", lambda prompt: "test_only")
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(rail, "SandboxMCClient", fail)
    assert ui.main() == 1
    output = "".join(capsys.readouterr())
    assert "STOP" in output and "private" not in output and not fake.calls


def test_card_shaped_signed_context_is_replaced_before_io(fake, monkeypatch):
    client = fake.client(False)
    safe = client.context_for(MEMBER, "safe")
    ids = iter(["pvt-usd_" + DPAN + "-abcdefabcdefabcd", safe])
    monkeypatch.setattr(client, "context_for", lambda member, ref: next(ids))
    assert client.fresh_context(MEMBER, "usd") == safe
    assert not fake.calls


@pytest.mark.parametrize("changes", [{"currency": "CAD"}, {"currency": "usd"}, {"currency": None},
                                      {"order_description": "x"}, {"dynamic_data_type": "DAVV"}, {"amount_cents": 0}])
async def test_restricted_client_rejects_other_tokens(fake, changes):
    payload = dict(amount_cents=2198, external_transaction_id="test_order", payment_method_id=METHOD["id"],
                   dynamic_data_type="DTVC", currency="USD")
    payload.update(changes)
    client = fake.client(False)
    with pytest.raises(rail.ActionNotAllowed):
        await client.send_action(member_id=MEMBER, context_id=client.fresh_context(MEMBER, "test"),
                                 component="payment.token-setup", action="submit", payload=payload)
    assert not fake.calls


@pytest.mark.parametrize("change", [{"merchant": "other.test"}, {"shipping": {}}, {"cardBrand": None}])
def test_cli_cancels_before_reporting_echo_mismatch(fake, monkeypatch, capsys, change):
    prepare_cli(fake, monkeypatch, ui.SETUP_CANCEL)
    alter(fake, SUBMIT, lambda d: d.update(change))
    assert ui.main() == 1
    assert fake.calls[-2:] == [SUBMIT, CANCEL] and fake.calls.count(CANCEL) == 1
    output = capsys.readouterr().out
    assert "STOP setup_echo checkout_mismatch" in output and "PASS setup=" not in output


@pytest.mark.parametrize("counts", [(1, 1, 1), (1, 0, 0), (0, 1, 0)])
async def test_counts_required_even_with_completed_text(fake, monkeypatch, counts):
    monkeypatch.setattr(rail.SandboxMCClient, "checkout_counts", property(lambda self: counts))
    with pytest.raises(ui.Stop, match="cancel_unresolved"):
        await fake.run()
    assert fake.calls.count(CANCEL) == 1


async def test_page_closes_both_mint_paths_before_first_paid(fake):
    fake.picker = False
    client = fake.client(False)
    run = ui.Rehearsal(client, MEMBER, 2198, None)
    await run.request_page(METHOD["id"])
    for component, action, payload in (
        ("payment.token-setup", "submit", fake.mint),
        ("payment.method-list", "select-method",
         dict(id=METHOD["id"], payment_brand="mastercard", dynamic_data_type="DTVC")),
    ):
        with pytest.raises(rail.ActionNotAllowed):
            await client.send_action(member_id=MEMBER, context_id=run.pay,
                                     component=component, action=action, payload=payload)
    assert fake.calls == [MINT]


def test_validation_cannot_be_set_by_caller(fake):
    client = fake.client(True)
    with pytest.raises(AttributeError):
        client.validated = True
    assert not client.validated


def test_browser_check_only_needs_blank_tab(fake, monkeypatch, capsys):
    monkeypatch.setattr(ui, "sys", SimpleNamespace(argv=["runner", "--check-browser"]))
    monkeypatch.setattr(ui, "private", lambda _: pytest.fail("No prompt expected"))
    monkeypatch.setattr(rail, "SandboxMCClient", lambda *a, **k: pytest.fail("No client expected"))
    assert ui.main() == 0
    assert fake.opened == [(0, None)] and not fake.calls
    assert "regular window, not Private Browsing" in capsys.readouterr().out


def test_buyer_changes_per_run(fake, monkeypatch):
    members = set()
    for _ in range(2):
        provider = Fake()
        with monkeypatch.context() as m:
            m.setattr(ui, "time", SimpleNamespace(monotonic=lambda: provider.now))
            m.setattr(ui, "asyncio", SimpleNamespace(sleep=provider.sleep))
            m.setattr(ui, "confirm", provider.confirm)
            prepare_cli(provider, m, ui.TOKEN_ONLY)
            assert ui.main() == 0
        members.add(provider.member)
    assert len(members) == 2


def test_caffeinate_released_on_interrupt(monkeypatch):
    guard = mock_caffeinate(monkeypatch)
    with pytest.raises(KeyboardInterrupt), ui.stay_awake():
        raise KeyboardInterrupt
    guard.terminate.assert_called_once()


def test_failed_caffeinate_stops_before_enrollment(fake, monkeypatch):
    guard = prepare_cli(fake, monkeypatch, ui.TOKEN_ONLY)
    guard.poll.return_value = 1
    assert ui.main() == 1
    assert not fake.calls and not hasattr(fake, "member")
    guard.terminate.assert_not_called()


async def test_pending_must_last_through_sixty_seconds(fake):
    alter(fake, POLL, lambda d: d.update(status="ACTIVE"), 6)
    with pytest.raises(ui.Stop, match="unexpected_early_approval"):
        await fake.run()
    assert fake.now == 65 and "CONTINUED" not in fake.prompts
    assert fake.calls.count(PAID) == 1


async def test_delayed_continue_still_has_time_for_mastercard(fake, monkeypatch):
    def operator(prompt, word):
        if word == "CONTINUED":
            fake.now += 400
    monkeypatch.setattr(ui, "confirm", operator)
    await fake.run(False)
    assert fake.calls.count(PAID) == 2 and fake.now < 905


async def test_picker_authorization_is_bound_to_mint_context(fake):
    client = fake.client(False)
    pay = client.fresh_context(MEMBER, "usd")
    await client.send_action(member_id=MEMBER, context_id=pay, component="payment.token-setup", action="submit",
                             payload=dict(amount_cents=2198, external_transaction_id="order",
                                          payment_method_id=METHOD["id"], dynamic_data_type="DTVC", currency="USD"))
    with pytest.raises(rail.ActionNotAllowed):
        await client.send_action(member_id=MEMBER, context_id=client.fresh_context(MEMBER, "other"),
                                 component="payment.method-list", action="select-method",
                                 payload=dict(id=METHOD["id"], payment_brand="mastercard", dynamic_data_type="DTVC"))
    assert fake.calls == [MINT]


def test_browser_check_refusal_never_starts_a_run(fake, monkeypatch, capsys):
    monkeypatch.setattr(ui, "sys", SimpleNamespace(argv=["runner", "--check-browser"]))
    def unavailable():
        raise RuntimeError("private failure")
    monkeypatch.setattr(ui, "browser", unavailable)
    assert ui.main() == 1
    output = capsys.readouterr().out
    assert "STOP browser check" in output and "private failure" not in output
    assert not fake.calls
