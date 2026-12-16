"""The hosted Token API client, against a fake transport only. Reply shapes are the ones the testing host sent on
2026-12-16 (field names and statuses measured; every value here is fake)."""
import json

import httpx
import pytest

from services.payment_orchestration import evonet_vic_token_client as tc
from services.payment_orchestration.evonet_vic_wire import SANDBOX_DEFAULT_STORE, Observation
from tests.test_evonet_vic_wire import EMPTIED, LINK, MEASURED_ROOT, ROOT, CHILD
from tests.test_vic_provider import CREATE, DRAW, REVOKE

KEY = "k" * 40
TEST_ORIGIN = "https://agent-testing.agenzo.com"
IDS = dict(member_id="pvm_member", method_id="pm_selected", provider_id=SANDBOX_DEFAULT_STORE)


def client(handler):
    calls = []

    def record(request):
        calls.append(request)
        return handler(request)

    return tc.TokenClient(TEST_ORIGIN, KEY, transport=httpx.MockTransport(record)), calls


def ok(data, status=200):
    return lambda _req: httpx.Response(status, json={"code": "0000", "message": "fixture", "data": data})


def refusal(message):
    return lambda _req: httpx.Response(400, json={"code": "1403", "message": message, "data": {"reason": "x"},
                                                  "error_code": "INVALID_PAYMENT_METHOD"})


# --- configuration -------------------------------------------------------------------------------------------------

def test_off_unless_switched_on(monkeypatch):
    monkeypatch.delenv(tc.ENABLED_ENV, raising=False)
    monkeypatch.setenv(tc.API_KEY_ENV, KEY)
    monkeypatch.setenv(tc.BASE_URL_ENV, TEST_ORIGIN)
    assert tc.from_env() is None


def test_outside_production_only_the_testing_host(monkeypatch):
    monkeypatch.setattr(tc, "is_production_runtime", lambda: False)
    monkeypatch.setenv(tc.ENABLED_ENV, "1")
    monkeypatch.setenv(tc.API_KEY_ENV, KEY)
    monkeypatch.setenv(tc.BASE_URL_ENV, TEST_ORIGIN)
    assert isinstance(tc.from_env(), tc.TokenClient)
    for bad in ("https://agent.agenzo.com", "https://example.com", "http://agent-testing.agenzo.com",
                TEST_ORIGIN + "/api", "https://u@agent-testing.agenzo.com", ""):
        monkeypatch.setenv(tc.BASE_URL_ENV, bad)
        with pytest.raises(tc.TokenClientConfigError):
            tc.from_env()


def test_in_production_only_the_production_host(monkeypatch):
    monkeypatch.setattr(tc, "is_production_runtime", lambda: True)
    monkeypatch.setenv(tc.ENABLED_ENV, "1")
    monkeypatch.setenv(tc.API_KEY_ENV, KEY)
    monkeypatch.setenv(tc.BASE_URL_ENV, "https://agent.agenzo.com")
    assert isinstance(tc.from_env(), tc.TokenClient)
    monkeypatch.setenv(tc.BASE_URL_ENV, TEST_ORIGIN)
    with pytest.raises(tc.TokenClientConfigError):
        tc.from_env()


def test_a_bad_key_is_an_error_that_does_not_echo_it(monkeypatch):
    monkeypatch.setattr(tc, "is_production_runtime", lambda: False)
    monkeypatch.setenv(tc.ENABLED_ENV, "1")
    monkeypatch.setenv(tc.BASE_URL_ENV, TEST_ORIGIN)
    for bad in ("", "short", "has space in it and is long"):
        monkeypatch.setenv(tc.API_KEY_ENV, bad)
        with pytest.raises(tc.TokenClientConfigError) as error:
            tc.from_env()
        assert str(error.value) == f"{tc.API_KEY_ENV} is missing or malformed"
    assert KEY not in repr(tc.TokenClient(TEST_ORIGIN, KEY))


# --- writes --------------------------------------------------------------------------------------------------------

async def test_create_names_the_client_sends_the_key_and_idempotency_and_omits_the_store():
    c, calls = client(ok({"id": ROOT, "type": "network_token", "status": "PENDING", "payment_brand": "visa",
                          "payment_method_id": "pm_selected", "amount_cents": 1500, "currency": "USD",
                          "usage": "reusable", "payment_url": LINK, "payment_url_expires_in": 900}))
    observed = await c.send(CREATE, now=100, root_id=None, **IDS)
    assert observed == Observation(ROOT, "PENDING", LINK)
    request, = calls
    assert str(request.url) == TEST_ORIGIN + "/api/token/v1/payment-tokens/create"
    assert request.headers["user-agent"] == "pivota-backend"  # the edge 403s without one (measured)
    assert request.headers["x-api-key"] == KEY and request.headers["idempotency-key"] == CREATE.operation_id
    body = json.loads(request.content)
    assert "provider_id" not in body and body["visa"]["usage"] == "reusable"


async def test_a_measured_draw_answer_parses_and_keeps_no_credential():
    child = {**MEASURED_ROOT, "id": CHILD, "external_transaction_id": DRAW.purchase_id}
    c, calls = client(ok(child))
    observed = await c.send(DRAW, now=100, root_id=ROOT, **IDS)
    assert observed == Observation(CHILD, "ACTIVE")
    assert "TOKEN-FIXTURE" not in repr(observed)
    assert calls[0].url.path == "/api/token/v1/payment-tokens/ptk_root/visa/draw"


async def test_a_measured_revoke_answer_parses():
    c, _ = client(ok({**MEASURED_ROOT, "status": "REVOKED", "network_token": EMPTIED}))
    assert await c.send(REVOKE, now=100, root_id=ROOT, **IDS) == Observation(ROOT, "REVOKED")


@pytest.mark.parametrize("message,reason", [
    ("This purchase is more than the remaining authorized amount. Ask the cardholder to authorize again.",
     "over_limit"),
    ("The authorization token is not active.", "not_active"),
    ("This payment token is in a terminal state and cannot be modified.", "terminal"),
    ("Something else entirely.", "refused"),
])
async def test_a_4xx_json_answer_is_a_definite_refusal_with_a_fixed_reason(message, reason):
    c, _ = client(refusal(message))
    with pytest.raises(tc.Refused) as error:
        await c.send(DRAW, now=100, root_id=ROOT, **IDS)
    assert error.value.reason == reason and str(error.value) == reason  # a fixed word, never provider text


@pytest.mark.parametrize("handler", [
    lambda _r: httpx.Response(500, json={"code": "9999"}),
    lambda _r: httpx.Response(503, text="busy"),
    lambda _r: httpx.Response(408, json={"code": "1"}),
    lambda _r: httpx.Response(429, json={"code": "1"}),
    lambda _r: httpx.Response(403, text="<html>edge</html>", headers={"content-type": "text/html"}),
    lambda _r: httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
    lambda _r: httpx.Response(200, text="<html>", headers={"content-type": "text/html"}),
    lambda _r: httpx.Response(200, json={"code": "0000", "data": {**MEASURED_ROOT, "status": "REVOKED"}}),
    lambda _r: httpx.Response(200, content=b"x" * (tc.MAX_BODY + 1), headers={"content-type": "application/json"}),
    lambda _r: httpx.Response(200, json={"code": "0000"}, headers={"content-encoding": "gzip"}),
])
async def test_anything_short_of_a_definite_answer_is_outcome_unknown(handler):
    c, _ = client(handler)
    with pytest.raises(tc.OutcomeUnknown):
        await c.send(DRAW, now=100, root_id=ROOT, **IDS)


async def test_a_slow_or_broken_write_is_unknown_and_never_resent():
    for exc in (httpx.ReadTimeout("t"), httpx.ConnectError("c"), RuntimeError(KEY)):
        def boom(_r, exc=exc):
            raise exc
        c, calls = client(boom)
        with pytest.raises(tc.OutcomeUnknown) as error:
            await c.send(DRAW, now=100, root_id=ROOT, **IDS)
        assert len(calls) == 1 and error.value.__context__ is None and KEY not in repr(error.value)


async def test_a_write_waits_longer_than_a_read():
    seen = {}

    def capture(request):
        seen.setdefault(request.method, request.extensions["timeout"]["read"])
        return ok({**MEASURED_ROOT, "id": CHILD, "external_transaction_id": DRAW.purchase_id})(request)

    c, _ = client(capture)
    await c.send(DRAW, now=100, root_id=ROOT, **IDS)
    await c.read(DRAW, now=100, lookup_id=CHILD, root_id=ROOT, **IDS)
    assert seen["POST"] == tc.WRITE_READ_TIMEOUT_S > 20 > seen["GET"] == tc.READ_TIMEOUT_S


# --- reads ---------------------------------------------------------------------------------------------------------

async def test_a_read_of_a_pending_token_may_omit_the_link_but_a_create_answer_may_not():
    pending = {k: v for k, v in MEASURED_ROOT.items() if k != "network_token"} | {"status": "PENDING"}
    c, _ = client(ok(pending))
    assert await c.read(CREATE, now=100, lookup_id=ROOT, root_id=None, **IDS) == Observation(ROOT, "PENDING")
    with pytest.raises(tc.OutcomeUnknown):
        await c.send(CREATE, now=100, root_id=None, **IDS)
    c, _ = client(ok(pending | {"payment_url": "not a link"}))
    with pytest.raises(tc.Inconclusive):
        await c.read(CREATE, now=100, lookup_id=ROOT, root_id=None, **IDS)


async def test_read_checks_the_token_against_its_operation():
    c, calls = client(ok(MEASURED_ROOT))
    assert await c.read(CREATE, now=100, lookup_id=ROOT, root_id=None, **IDS) == Observation(ROOT, "ACTIVE")
    assert calls[0].method == "GET" and calls[0].url.path == "/api/token/v1/payment-tokens/ptk_root"
    c, _ = client(ok({**MEASURED_ROOT, "member_id": "someone_else"}))
    with pytest.raises(tc.Inconclusive):
        await c.read(CREATE, now=100, lookup_id=ROOT, root_id=None, **IDS)


def listing(*items):
    return ok(list(items))


async def test_find_by_reference_returns_only_our_reference_reduced():
    ours = {**MEASURED_ROOT, "id": CHILD, "external_transaction_id": DRAW.purchase_id, "preauth_total_cents": 1500}
    c, calls = client(listing(MEASURED_ROOT, ours, {**MEASURED_ROOT, "id": "ptk_other", "external_transaction_id": "x",
                                                    "usage": "single"}))
    found = await c.find_by_reference(member_id="pvm_member", reference=DRAW.purchase_id)
    assert [(f.token_id, f.status, f.usage, f.preauth_total_cents) for f in found] == [
        (CHILD, "ACTIVE", "reusable", 1500)]
    assert "TOKEN-FIXTURE" not in repr(found)
    assert calls[0].url.params["member_id"] == "pvm_member" and calls[0].url.params["page_size"] == "50"


async def test_the_pending_token_an_over_limit_refusal_leaves_is_found_by_its_reference():
    # Measured 12-16: a refused over-limit draw left a PENDING reusable token (preauth = the refused amount) under
    # the draw's reference, network_token holding only the data type.
    leftover = {"id": "ptk_leftover", "status": "PENDING", "usage": "reusable", "member_id": "pvm_member",
                "external_transaction_id": DRAW.purchase_id, "preauth_total_cents": 1000,
                "network_token": {"dynamic_data_type": "DAVV", "value": "", "cvv": "", "cryptogram": ""}}
    c, _ = client(listing(MEASURED_ROOT, leftover))
    found = await c.find_by_reference(member_id="pvm_member", reference=DRAW.purchase_id)
    assert [(f.token_id, f.status, f.preauth_total_cents) for f in found] == [("ptk_leftover", "PENDING", 1000)]


async def test_no_match_is_an_empty_list_not_a_verdict():
    c, _ = client(listing(MEASURED_ROOT))
    assert await c.find_by_reference(member_id="pvm_member", reference=DRAW.purchase_id) == []


@pytest.mark.parametrize("item", [
    {**MEASURED_ROOT, "external_transaction_id": "REF", "member_id": "someone_else"},
    {**MEASURED_ROOT, "external_transaction_id": "REF", "id": "not_a_token"},
    {**MEASURED_ROOT, "external_transaction_id": "REF", "status": "PAID"},
    {**MEASURED_ROOT, "external_transaction_id": "REF", "status": "REVOKED"},  # credential not emptied
    "not an object",
])
async def test_a_doubtful_listing_is_inconclusive(item):
    c, _ = client(listing(item))
    with pytest.raises(tc.Inconclusive):
        await c.find_by_reference(member_id="pvm_member", reference="REF")


@pytest.mark.parametrize("member,reference", [("pvm/../x", "REF"), ("pvm_member", "a&member_id=other"), ("", "REF")])
async def test_find_refuses_unsafe_query_values_before_any_request(member, reference):
    c, calls = client(listing())
    with pytest.raises(tc.Inconclusive):
        await c.find_by_reference(member_id=member, reference=reference)
    assert calls == []
