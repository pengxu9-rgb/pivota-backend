"""Exercise the first-party Shopping Agent review, ledger and token HTTP contract offline."""
from __future__ import annotations

from dataclasses import asdict, replace
import json
import secrets

import httpx
import pytest

from services.payment_orchestration import evonet_vic as adapter
from services.payment_orchestration import vic_lifecycle as vic, vic_review_binding as bridge
from services.payment_orchestration.evonet_vic_wire import Observation
from tests.test_accounts_saved_card_review import case, ev, isolated_db  # noqa: F401
from tests.test_vic_approval import sign, vic_keys  # noqa: F401
from tests.test_vic_authorizations import _UP, _apply, _alias
from tests.test_vic_review_binding import _confirm, _second_review, visa  # noqa: F401

_PATH = "/api/token/v1/payment-tokens"
_ROOT, _CHILD = "ptk_first", "ptk_second"
_URL = "https://agent-testing.agenzo.com/confirm?ticket=fixture"
_PENDING = Observation(_ROOT, "PENDING", _URL)
_FIRST = Observation(_ROOT, "ACTIVE")
_NEXT = Observation(_CHILD, "ACTIVE")
_CLOSED = Observation(_ROOT, "REVOKED")


def _reply(observation):
    data = dict(id=observation.token_id, status=observation.status, type="network_token", payment_brand="visa")
    if observation.payment_url:
        data["payment_url"] = observation.payment_url
    if observation.status == "ACTIVE":
        data["network_token"] = {"cryptogram": "", "cvv": "private-test-value", "dynamic_data_type": "DAVV"}
    return httpx.Response(200, json={"code": "0000", "data": data})


class Broker:
    """Fixture for private provider records. Receipts never come from the HTTP response."""

    def __init__(self, member):
        self.member = member
        self.routes = {}
        self.ids = {}
        self.proofs = {}
        self.reviews = {}
        self.calls = []
        self.responses = []

    async def claim(self, request):
        key = request.operation_id
        if key in self.routes:
            raise ValueError
        root = None if request.operation == "create" else _ROOT
        route = adapter.Route(request, self.member, "pm_1", "store_1", self.reviews.get(request.purchase_id), root)
        self.routes[key] = route
        return route

    async def lookup(self, key):
        return (self.routes[key], self.ids[key]) if key in self.ids else None

    async def receipt(self, key):
        return self.proofs.get(key)

    def attest(self, route, observation, *, verified=False, revoked=False):
        req = route.request
        if observation.status == "PENDING":
            decision = vic.Response(req, "challenge", challenge_ref=_alias(8))
        elif observation.status == "REVOKED":
            decision = vic.Response(req, "revoked", authorization_ref=req.authorization_ref)
        else:
            decision = vic.Response(req, "issued", authorization_ref=_alias(1), passkey_verified=verified,
                                    credential_ref=_alias(2 if req.operation == "create" else 3))
        self.ids[req.operation_id] = observation.token_id
        self.proofs[req.operation_id] = adapter.Receipt(route, observation, decision, grant_revoked=revoked)

    async def respond(self, request):
        self.calls.append(request)
        return self.responses.pop(0)(request)


def _service(case, broker):
    return vic.Lifecycle(adapter.EvonetVIC(
        cookie=case.cookie, authority=broker, transport=httpx.MockTransport(broker.respond)))


@pytest.fixture
async def trial(case, visa, isolated_db, vic_keys, monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "test")
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    monkeypatch.delenv("A2A_RAIL_MAX_TOTAL_MINOR", raising=False)
    await _apply(case.db, isolated_db[1], _UP)
    monkeypatch.setattr(vic.ledger, "database", case.db)
    first = await ev.rail.get_purchase_internal(case.rid)
    broker = Broker(first["member_id"])
    scope = dict(cookie=case.cookie, authorization_id="vau_" + secrets.token_hex(16))
    grant_end = vic._now() + 900

    async def signed(review, operation):
        broker.reviews[review["purchase_id"]] = review["review_id"]
        async with bridge.locked_review(**review) as binding:
            now = vic._now()
            terms = vic.Approval(operation, scope["authorization_id"], 20000, grant_end, now, now + 60, b"", b"")
            return sign(binding, terms, *vic_keys)

    await _confirm(case, visa)
    return first, scope, broker, signed


@pytest.mark.parametrize("draw_result", ["active", "lost", "pending"])
async def test_shopping_agent_two_signed_orders_and_revocation(case, visa, trial, caplog, draw_result):
    first, scope, broker, signed = trial
    service = _service(case, broker)
    assert not broker.calls and not broker.routes
    create = await signed(visa, "create")

    def challenge(request):
        broker.attest(broker.routes[request.headers["Idempotency-Key"]], _PENDING)
        return _reply(_PENDING)

    broker.responses.append(challenge)
    initial = await service.submit(**visa, approval=create)
    assert initial.status == "challenge" and not initial.payment_authorized
    assert await service.submit(**visa, approval=create) == initial
    assert (await service.balance(**scope))["reserved_minor"] == 9600
    route = broker.routes[initial.operation_id]
    recover = dict(cookie=case.cookie, purchase_id=case.pid)
    # A valid HTTP answer with no verified passkey cannot activate the grant.
    broker.attest(route, _FIRST)
    broker.responses.append(lambda _: _reply(_FIRST))
    assert (await service.recover(**recover)).status == "challenge"
    assert (await service.balance(**scope))["state"] == "pending"
    broker.attest(route, _FIRST, verified=True)
    broker.responses.append(lambda _: _reply(_FIRST))
    issued = await _service(case, broker).recover(**recover)
    assert issued.status == "issued" and not issued.payment_authorized
    assert (await service.balance(**scope))["remaining_minor"] == 10400

    second, before = await _second_review(case, first)
    draw = await signed(second, "draw")

    def draw_reply(request):
        route = broker.routes[request.headers["Idempotency-Key"]]
        if draw_result == "pending":
            pending = replace(_PENDING, token_id=_CHILD)
            broker.attest(route, pending)
            return _reply(pending)
        broker.attest(route, _NEXT)
        if draw_result == "lost":
            raise TimeoutError("private-test-value")
        return _reply(_NEXT)

    broker.responses.append(draw_reply)
    drawn = await service.submit(**second, approval=draw)
    assert drawn.operation_id != issued.operation_id and not drawn.payment_authorized
    assert await service.submit(**second, approval=draw) == drawn
    recovered = drawn
    if draw_result != "active":
        assert drawn.status == "unknown" and (await service.balance(**scope))["reserved_minor"] == 9600
        if draw_result == "pending":
            # The CLI has no draw challenge contract. Hold even with a
            # challenge-shaped proof and do not redirect or retry the buyer.
            assert len(broker.calls) == 4 and (await service.balance(**scope))["issued_minor"] == 9600
            return
        broker.responses.append(lambda _: _reply(_NEXT))
        recovered = await _service(case, broker).recover(cookie=case.cookie, purchase_id=second["purchase_id"])
    assert recovered.status == "issued" and not recovered.payment_authorized
    assert await service.submit(**second, approval=draw) == recovered
    assert (await service.balance(**scope))["remaining_minor"] == 800

    def token_revoked(request):
        broker.attest(broker.routes[request.headers["Idempotency-Key"]], _CLOSED)
        return _reply(_CLOSED)

    broker.responses.append(token_revoked)
    held = await service.revoke(**scope)
    assert held.status == "unknown" and (await service.balance(**scope))["state"] == "revoking"
    broker.attest(broker.routes[held.operation_id], _CLOSED, revoked=True)
    broker.responses.append(lambda _: _reply(_CLOSED))
    assert (await service.revoke(**scope)).status == "revoked"
    assert (await service.balance(**scope))["state"] == "revoked"

    calls = broker.calls
    assert [(c.method, c.url.path.removeprefix(_PATH)) for c in calls] == [
        ("POST", "/create"), ("GET", "/" + _ROOT), ("GET", "/" + _ROOT),
        ("POST", f"/{_ROOT}/visa/draw"),
        *([("GET", "/" + _CHILD)] if draw_result == "lost" else []),
        ("POST", f"/{_ROOT}/revoke"), ("GET", "/" + _ROOT)]
    assert all(c.headers["X-Api-Key"] == "offline-fixture-only" for c in calls)
    assert all(not c.content and "Idempotency-Key" not in c.headers for c in calls if c.method == "GET")
    assert [c.headers["Idempotency-Key"] for c in calls if c.method == "POST"] == [
        initial.operation_id, drawn.operation_id, held.operation_id]
    assert calls[-2].url.params["member_id"] == first["member_id"] and not calls[-2].content
    start, repeat = (json.loads(calls[i].content) for i in (0, 3))
    assert start["payment_method_id"] == "pm_1" and first["payment_method_id"] == "pm_2"
    assert start["visa"]["max_amount_cents"] == 20000
    assert start["visa"]["order_amount_cents"] == repeat["order_amount_cents"] == 9600
    assert start["external_transaction_id"] == case.pid
    assert repeat["external_transaction_id"] == second["purchase_id"]
    assert first == await ev.rail.get_purchase_internal(case.rid)
    assert before == await ev.rail.get_purchase_internal(before["id"])
    outputs = caplog.text + json.dumps([asdict(o) for o in (initial, issued, drawn, recovered, held)])
    rows = [dict(row) for row in await case.db.fetch_all("SELECT * FROM vic_operations")]
    assert len(rows) == 3 and {row["credential_ref"] for row in rows} == {_alias(2), _alias(3), None}
    for private in (case.cookie, _ROOT, _CHILD, _URL, "private-test-value", first["member_id"]):
        assert private not in outputs and private not in str(rows)
    assert "vault_" not in outputs


@pytest.mark.parametrize("initial_status", ["challenge", "unknown"])
async def test_pending_status_read_without_link_preserves_hold_until_verified(case, visa, trial, initial_status):
    _, scope, broker, signed = trial
    client = adapter.EvonetVIC(cookie=case.cookie, authority=broker, transport=httpx.MockTransport(broker.respond))
    service = vic.Lifecycle(client)
    approval = await signed(visa, "create")

    def create(request):
        key = request.headers["Idempotency-Key"]
        # The broker always recorded the ID, even if its initial proof was unavailable.
        broker.ids[key] = _ROOT
        if initial_status == "challenge":
            broker.attest(broker.routes[key], _PENDING)
        return _reply(_PENDING)

    broker.responses.append(create)
    initial = await service.submit(**visa, approval=approval)
    assert initial.status == initial_status and not initial.payment_authorized
    route = broker.routes[initial.operation_id]
    pending = Observation(_ROOT, "PENDING")
    # Even an independently supplied challenge-shaped receipt for this URL-less
    # response cannot cause a new challenge to be created or displayed.
    broker.attest(route, pending)
    broker.responses.extend([lambda _: _reply(pending), lambda _: _reply(pending)])
    assert await client.reconcile(route.request) == vic.Response(route.request, "pending")
    recover = dict(cookie=case.cookie, purchase_id=case.pid)
    assert await service.recover(**recover) == initial
    assert await service.submit(**visa, approval=approval) == initial
    balance = await service.balance(**scope)
    assert balance["state"] == "pending" and balance["reserved_minor"] == 9600 and balance["issued_minor"] == 0
    broker.attest(route, _FIRST, verified=True)
    broker.responses.append(lambda _: _reply(_FIRST))
    issued = await service.recover(**recover)
    assert issued.status == "issued" and not issued.payment_authorized
    assert await service.recover(**recover) == issued
    assert (await service.balance(**scope))["remaining_minor"] == 10400
    assert [(c.method, c.url.path) for c in broker.calls] == [
        ("POST", _PATH + "/create"), *[("GET", _PATH + "/" + _ROOT)] * 3,
    ]


@pytest.mark.parametrize("fault", ["lost", "redirect", "response_mismatch", "untrusted_origin",
                                   "wrong_card", "gate_closed", "expiry", "oversize", "early_active",
                                   "swapped_proof", "missing_proof", "mismatched_route", "missing_challenge_url"])
async def test_no_credential_no_release_no_repeat_write(case, visa, trial, monkeypatch, fault):
    _, scope, broker, signed = trial
    service = _service(case, broker)
    create = await signed(visa, "create")

    def response(request):
        if fault == "lost":
            raise TimeoutError
        if fault == "redirect":
            return httpx.Response(307, headers={"location": "https://wrong.example/"})
        if fault == "oversize":
            return httpx.Response(200, content=b" " * 65537)
        route = broker.routes[request.headers["Idempotency-Key"]]
        if fault == "untrusted_origin":
            bad = replace(_PENDING, payment_url="https://agent-testing.agenzo.com.evil.example/t")
            broker.attest(route, bad)
            return _reply(bad)
        if fault == "missing_challenge_url":
            bad = replace(_PENDING, payment_url=None)
            broker.attest(route, bad)
            return _reply(bad)
        if fault == "early_active":
            broker.attest(route, _FIRST, verified=True)
            return _reply(_FIRST)
        if fault == "missing_proof":
            return _reply(_PENDING)
        if fault == "mismatched_route":
            broker.attest(replace(route, provider_id="unrelated_store"), _PENDING)
            return _reply(_PENDING)
        if fault == "swapped_proof":
            broker.attest(replace(route, request=replace(route.request, amount_minor=1)), _PENDING)
            return _reply(_PENDING)
        broker.attest(route, _PENDING)
        return _reply(replace(_PENDING, token_id="ptk_wrong"))

    broker.responses.append(response)
    if fault == "wrong_card":
        broker.member = "other_member"
    if fault == "gate_closed":
        monkeypatch.setenv("PIVOTA_ENV", "production")
    if fault == "expiry":
        monkeypatch.setattr(adapter, "_now", lambda: create.quote_expires_at)
    outcome = await service.submit(**visa, approval=create)
    assert outcome.status == "unknown" and not outcome.payment_authorized
    assert await service.submit(**visa, approval=create) == outcome
    assert len(broker.calls) == (0 if fault in {"wrong_card", "gate_closed", "expiry"} else 1)
    assert (await service.balance(**scope))["reserved_minor"] == 9600
    for invalid in (None, ""):
        broker.ids[outcome.operation_id] = invalid
        assert (await service.recover(cookie=case.cookie, purchase_id=case.pid)).status == "unknown"
    assert len(broker.calls) == (0 if fault in {"wrong_card", "gate_closed", "expiry"} else 1)


def test_socket_transports_have_no_entry_point():
    with pytest.raises(ValueError, match="offline VIC transport required"):
        adapter.EvonetVIC(cookie="test", authority=object(), transport=object())
