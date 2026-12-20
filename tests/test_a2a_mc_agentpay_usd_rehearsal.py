"""Offline producer envelopes through the actual rehearsal, transport, scrubber and relay."""
import hashlib
import json
from types import SimpleNamespace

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
        self.change = lambda action, response: response

    async def sleep(self, seconds):
        self.now += seconds

    def confirm(self, prompt, word):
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
        if key == PAID and self.calls.count(PAID) == 2:
            return _card("payment.token-result", dict(status="ACTIVE", paymentTokenId="ptk_private",
                                                      paymentBrand="mastercard", networkToken=NETWORK.copy()))
        if key in (PAID, POLL):
            return _card("payment.await", {"status": "ACTIVE" if self.now > 65 else "PENDING"})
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
                                    transport=httpx.MockTransport(self.request))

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
async def test_full_sequence(fake, setup, picker, caplog, capsys):
    fake.picker = picker
    await fake.run(setup)
    sequence = [ADD, BOUND, ui.ADD_WAIT + "#poll", VIEW, MINT] + [SELECT] * picker
    assert fake.calls == sequence + [PAID] + [POLL] * 7 + [PAID] + [SUBMIT, CANCEL] * setup
    assert fake.times[fake.calls.index(PAID)] == 35
    assert fake.opened[-1] == (65, BASE + "/approve_private")
    assert fake.mint.pop("external_transaction_id").startswith("usd_")
    assert fake.mint == dict(amount_cents=2198, payment_method_id=METHOD["id"], dynamic_data_type="DTVC")
    if picker:
        assert fake.select == dict(id=METHOD["id"], payment_brand="mastercard", dynamic_data_type="DTVC")
    assert fake.contexts[PAID] == fake.contexts[MINT] == fake.contexts[POLL] != fake.contexts[ADD]
    assert fake.last_client.validated
    if setup:
        assert fake.mapped and fake.contexts[SUBMIT] == fake.contexts[CANCEL] != fake.contexts[PAID]
        assert fake.prompts[-1] == "VERIFIED"
    output = "\n".join(record.getMessage().split(" elapsed_s=")[0] for record in caplog.records)
    output += "".join(capsys.readouterr())
    for secret in (DPAN, BASE, "private", MEMBER, SETUP.idempotency_key, SETUP.shipping["email"], "077", "1129"):
        assert secret not in output


def alter(fake, key, edit, occurrence=1):
    def change(action, answer):
        if key == action and fake.calls.count(key) == occurrence:
            edit(answer["result"]["history"][0]["parts"][0]["data"]["data"])
        return answer
    fake.change = change


@pytest.mark.parametrize("change", [
    {"dynamicDataType": "DAVV"}, {"dynamicDataType": "DSRP"}, {"cvv": "７７７"}, {"cvv": 123},
    {"brand": ""}, {"cvv": "12"}, {"expiryDate": "1329"}, {"value": "bad"}, {"brand": "visa"}, {"cryptogram": "nonempty"},
])
@pytest.mark.parametrize("setup", [True, False])
async def test_malformed_token_never_reaches_setup(fake, change, setup):
    alter(fake, PAID, lambda d: d["networkToken"].update(change), 2)
    with pytest.raises((ui.Stop, rail.ActionNotAllowed)):
        await fake.run(setup)
    assert fake.calls.count(PAID) == 2 and fake.calls[-1] == PAID
    assert not fake.last_client.validated


@pytest.mark.parametrize("change", [
    {"paymentTokenId": "other"}, {"paymentBrand": "visa"}, {"networkToken": None}, {"status": "PENDING"},
])
async def test_mismatched_result(fake, change):
    alter(fake, PAID, lambda d: d.update(change), 2)
    with pytest.raises(ui.Stop):
        await fake.run()
    assert fake.calls[-1] == PAID and fake.calls.count(PAID) == 2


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
    assert fake.calls[-1] == SUBMIT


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


async def test_token_only_works_with_checkout_off_and_cannot_cancel(fake, monkeypatch):
    monkeypatch.delenv(rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV)
    await fake.run(False)
    monkeypatch.setenv(rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    client = fake.last_client
    for component, action in (("checkout.confirm", "cancel"), rail.MC_PAID, ui.POLL):
        with pytest.raises(rail.ActionNotAllowed):
            await client.send_action(member_id=MEMBER, context_id=fake.contexts[PAID],
                                     component=component, action=action)
    assert fake.calls[-1] == PAID and fake.calls.count(PAID) == 2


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


async def test_unverified_text_only_cancel_stops_without_retry(fake, monkeypatch):
    def operator(prompt, word):
        if word == "VERIFIED":
            raise ui.Stop("operator_stop")
    monkeypatch.setattr(ui, "confirm", operator)
    with pytest.raises(ui.Stop, match="operator_stop"):
        await fake.run()
    assert fake.calls[-1] == CANCEL and fake.calls.count(CANCEL) == 1
    with pytest.raises(rail.ActionNotAllowed):
        await fake.last_client.send_action(member_id=MEMBER, context_id=fake.contexts[CANCEL],
                                           component="checkout.confirm", action="cancel")
    assert fake.calls.count(CANCEL) == 1


@pytest.mark.parametrize("delay,reason", [(570, "continue_timeout"), (301, "approval_timeout")])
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


@pytest.mark.parametrize("mode", [ui.TOKEN_ONLY, ui.SETUP_CANCEL, "unexpected"])
def test_command_line_offline(fake, monkeypatch, mode, capsys):
    import asyncio
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(ui, "sys", SimpleNamespace(argv=["runner", mode], stdin=tty, stdout=tty, stderr=tty))
    monkeypatch.setattr(ui.asyncio, "run", asyncio.run, raising=False)
    monkeypatch.setenv(rail.A2A_RAIL_BASE_URL_ENV, BASE)
    monkeypatch.setenv(rail.A2A_RAIL_API_KEY_ENV, "private_api_key")
    real = rail.SandboxMCClient
    monkeypatch.setattr(rail, "SandboxMCClient",
                        lambda *a, **kw: real(*a, **kw, transport=httpx.MockTransport(fake.request)))
    fields = iter([MEMBER, "2198", "store.test", SETUP.checkout_url])
    def answer(prompt):
        if prompt.startswith("Test shipping "):
            return SETUP.shipping[prompt.removeprefix("Test shipping ")]
        return next(fields)
    monkeypatch.setattr(ui, "private", answer)
    assert ui.main() == (2 if mode == "unexpected" else 0)
    if mode == "unexpected":
        assert not fake.calls
    else:
        assert fake.calls[-1] == (CANCEL if mode == ui.SETUP_CANCEL else PAID)
        assert ("TOKEN-PASS" in fake.prompts) == (mode == ui.SETUP_CANCEL)
    assert "private" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("private secret")])
def test_cli_failure_never_prints_error_or_retries(fake, monkeypatch, capsys, error):
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(ui, "sys", SimpleNamespace(argv=["runner", ui.TOKEN_ONLY], stdin=tty, stdout=tty, stderr=tty))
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


@pytest.mark.parametrize("changes", [{"currency": "CAD"}, {"currency": "USD"}, {"currency": None},
                                      {"dynamic_data_type": "DAVV"}, {"amount_cents": 0}])
async def test_restricted_client_rejects_other_tokens(fake, changes):
    payload = dict(amount_cents=2198, external_transaction_id="test_order", payment_method_id=METHOD["id"],
                   dynamic_data_type="DTVC")
    payload.update(changes)
    client = fake.client(False)
    with pytest.raises(rail.ActionNotAllowed):
        await client.send_action(member_id=MEMBER, context_id=client.fresh_context(MEMBER, "test"),
                                 component="payment.token-setup", action="submit", payload=payload)
    assert not fake.calls
