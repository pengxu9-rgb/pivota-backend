"""Coordinator contract on real ledgers, synthetic locked reviews and an offline provider."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from db import vic_authorizations as ledger
from db.database import IS_POSTGRES
from services.payment_orchestration import vic_lifecycle as lifecycle
from services.payment_orchestration.vic_provider import Response
from tests.test_vic_approval import APPROVAL, BINDING, sign, vic_keys  # noqa: F401
from tests.test_vic_authorizations import race, vic_db  # noqa: F401

_AUTH = "vault_" + "a" * 32
_GRANT = dict(cookie="buyer", authorization_id=APPROVAL.authorization_id)


class Fake:
    def __init__(self):
        self.calls = []
        self.answers = []
        self.in_transaction = []

    async def _respond(self, method, request):
        self.calls.append((method, request.operation_id))
        self.in_transaction.append(bool(ledger.database.connection()._transaction_stack))
        outcome = self.answers.pop(0) if self.answers else "issued"
        if outcome == "timeout":
            raise TimeoutError("private provider answer")
        if outcome == "cancel":
            raise asyncio.CancelledError
        if outcome == "wrong":
            return Response(replace(request, amount_minor=1), "declined")
        if outcome == "challenge":
            return Response(request, outcome, challenge_ref="vault_" + "c" * 32)
        if outcome == "revoked":
            return Response(request, outcome, authorization_ref=_AUTH)
        if outcome in ("issued", "unverified", "verified"):
            return Response(request, "issued", credential_ref="vault_" + request.operation_id[4:],
                            passkey_verified=(request.operation == "create" and outcome != "unverified"
                                              or outcome == "verified"),
                            authorization_ref=_AUTH if request.operation == "create" else None)
        return Response(request, outcome)

    async def create_reusable(self, request):
        return await self._respond("create", request)

    async def draw(self, request):
        return await self._respond("draw", request)

    async def revoke(self, request):
        return await self._respond("revoke", request)

    async def reconcile(self, request):
        return await self._respond("read", request)


@pytest.fixture
async def rig(vic_db, vic_keys, monkeypatch):  # noqa: F811
    fake = Fake()
    now = [100]
    service = lifecycle.Lifecycle(fake)
    monkeypatch.setenv(lifecycle.reviews.ENABLED, "1")
    monkeypatch.setenv(lifecycle.ev.ENABLED, "1")
    monkeypatch.delenv(lifecycle.REMEDIATION_ENABLED, raising=False)
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    monkeypatch.delenv("A2A_RAIL_MAX_TOTAL_MINOR", raising=False)
    for mod in (ledger, lifecycle):
        monkeypatch.setattr(mod, "_now", lambda: now[0])

    async def owner(cookie):
        lifecycle._gate(remediation=True)
        return BINDING.agent_id, BINDING.owner_hash if cookie == "buyer" else "6" * 64

    bindings = {}

    @asynccontextmanager
    async def locked_review(*, purchase_id, review_id, cookie):
        b = bindings[purchase_id]
        assert review_id == b.review_id and cookie == "buyer"
        async with vic_db.transaction():
            if not IS_POSTGRES:
                await vic_db.execute("UPDATE vic_authorizations SET updated_at = updated_at WHERE 1=0")
            yield b

    monkeypatch.setattr(lifecycle, "_owner", owner)
    monkeypatch.setattr(lifecycle.reviews, "locked_review", locked_review)

    def order(n=1, amount=100, terms=None, **patch):
        b = replace(BINDING, purchase_id=f"pp_{n:024x}", rail_purchase_id=f"ap_{n:024x}",
                    review_id=f"scr_{n:032x}", facts_digest=f"{n:064x}", total_minor=amount, **patch)
        bindings[b.purchase_id] = b
        proposal = terms or replace(APPROVAL, operation="create" if n == 1 else "draw")
        return dict(purchase_id=b.purchase_id, review_id=b.review_id, cookie="buyer",
                    approval=sign(b, proposal, *vic_keys))

    return SimpleNamespace(fake=fake, now=now, api=service, db=vic_db, order=order)


async def test_first_order_challenge_then_draw_and_revoke(rig):
    rig.fake.answers = ["challenge", "verified", "issued", "revoked"]
    first = rig.order(amount=1000)
    start = await rig.api.submit(**first)
    assert start.status == "challenge"
    assert (await rig.api.balance(**_GRANT))["reserved_minor"] == 1000
    assert await rig.api.submit(**first) == start
    ready = await rig.api.recover(cookie="buyer", purchase_id=first["purchase_id"])
    assert ready.status == "issued" and ready.operation_id == start.operation_id
    draw = rig.order(2, amount=4000)
    second = await rig.api.submit(**draw)
    assert second.status == "issued" and second.operation_id != ready.operation_id
    assert (await rig.api.balance(**_GRANT))["remaining_minor"] == 0
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.submit(**rig.order(3))
    end = await rig.api.revoke(**_GRANT)
    assert end.status == "revoked" and await rig.api.revoke(**_GRANT) == end
    assert [call for call, _ in rig.fake.calls] == ["create", "read", "draw", "revoke"]
    assert not any(rig.fake.in_transaction)
    for result in (start, ready, second, end):
        assert not result.payment_authorized
        assert set(asdict(result)) == {"authorization_id", "operation_id", "status", "payment_authorized"}
        assert "vault_" not in str(asdict(result))


@pytest.mark.parametrize("outcome", ["timeout", "unknown", "wrong", "unverified", "pending"])
async def test_unknown_reserves_and_can_only_be_read_back(rig, outcome):
    rig.fake.answers = [outcome, "issued"]
    first = rig.order()
    held = await rig.api.submit(**first)
    assert held.status == "unknown" and (await rig.api.balance(**_GRANT))["reserved_minor"] == 100
    assert await rig.api.submit(**first) == held
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.submit(**rig.order(2))
    again = await rig.api.recover(cookie="buyer", purchase_id=first["purchase_id"])
    assert again.status == "issued"
    assert await rig.api.recover(cookie="buyer", purchase_id=first["purchase_id"]) == again
    assert rig.fake.calls == [("create", held.operation_id), ("read", held.operation_id)]


async def test_crash_does_not_resend_and_stale_success_never_authorizes_payment(rig):
    rig.fake.answers = ["cancel", "issued"]
    first = rig.order()
    with pytest.raises(asyncio.CancelledError):
        await rig.api.submit(**first)
    assert (await rig.api.submit(**first)).status == "unknown"
    rig.now[0] = APPROVAL.expires_at
    late = await rig.api.recover(cookie="buyer", purchase_id=first["purchase_id"])
    assert late.status == "issued" and not late.payment_authorized
    balance = await rig.api.balance(**_GRANT)
    assert balance["state"] == "expired" and balance["issued_minor"] == 100
    assert rig.fake.calls == [("create", late.operation_id), ("read", late.operation_id)]


async def test_revoke_freezes_draws_while_answer_unclear_and_survives_revoke_timeout(rig):
    rig.fake.answers = ["issued", "timeout", "timeout", "issued", "revoked"]
    await rig.api.submit(**rig.order())
    second = rig.order(2)
    draw = await rig.api.submit(**second)
    waiting = await rig.api.revoke(**_GRANT)
    assert waiting.status == "unknown"
    assert (await rig.api.balance(**_GRANT))["state"] == "revoking"
    await rig.api.recover(cookie="buyer", purchase_id=second["purchase_id"])
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.submit(**rig.order(3))
    assert (await rig.api.revoke(**_GRANT)).status == "revoked"
    assert rig.fake.calls[-3:] == [
        ("revoke", waiting.operation_id), ("read", draw.operation_id), ("read", waiting.operation_id)]


async def test_foreign_buyer_cannot_recover_or_revoke(rig):
    first = rig.order()
    await rig.api.submit(**first)
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.recover(cookie="stranger", purchase_id=first["purchase_id"])
    for method in (rig.api.balance, rig.api.revoke):
        with pytest.raises(lifecycle.Unavailable):
            await method(**{**_GRANT, "cookie": "stranger"})
    assert len(rig.fake.calls) == 1


async def test_invalid_budget_signature_quote_market_and_outer_transaction_never_dispatch(rig, monkeypatch):
    first = rig.order()
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.submit(**{**first, "approval": replace(first["approval"], limit_minor=6000)})
    for key, value in ((lifecycle.reviews.ENABLED, "0"), ("A2A_RAIL_MARKETS", "CA"),
                       ("A2A_RAIL_MAX_TOTAL_MINOR", "USD:50")):
        with monkeypatch.context() as m, pytest.raises(lifecycle.Unavailable):
            m.setenv(key, value)
            await rig.api.submit(**first)
    async with rig.db.transaction():
        with pytest.raises(lifecycle.Unavailable):
            await rig.api.submit(**first)
    rig.now[0] = APPROVAL.quote_expires_at
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.submit(**first)
    assert await rig.db.fetch_val("SELECT count(*) FROM vic_operations") == 0
    assert rig.fake.calls == []


async def test_draw_cannot_change_grant_or_card_even_when_signed(rig):
    await rig.api.submit(**rig.order())
    for edits in (dict(merchant="other.example"), dict(card_fingerprint="7"*64),
                  dict(terms=replace(APPROVAL, operation="draw", limit_minor=6000)),
                  dict(terms=replace(APPROVAL, operation="draw", expires_at=999))):
        with pytest.raises(lifecycle.Unavailable):
            await rig.api.submit(**rig.order(2, **edits))
    assert len(rig.fake.calls) == 1
    assert (await rig.api.balance(**_GRANT))["reserved_minor"] == 0


async def test_concurrent_repeats_never_submit_twice(rig):
    first = rig.order()

    async def submit():
        try:
            return await rig.api.submit(**first)
        except lifecycle.Unavailable:
            return None

    results = await race(*(submit() for _ in range(4)))
    assert len(rig.fake.calls) == 1
    assert {result.operation_id for result in results if result} == {rig.fake.calls[0][1]}
    assert (await rig.api.balance(**_GRANT))["issued_minor"] == 100


async def _pause_before_claim(rig, monkeypatch, kind):
    captured = []

    async def pause(request, *, send, deadline=None):
        assert send
        captured.append((request, deadline))
        return lifecycle.Outcome(request.authorization_id, request.operation_id, "unknown")

    if kind != "create":
        await rig.api.submit(**rig.order())
    rig.fake.calls.clear()
    with monkeypatch.context() as m:
        m.setattr(rig.api, "_observe", pause)
        if kind == "revoke":
            await rig.api.revoke(**_GRANT)
        else:
            await rig.api.submit(**rig.order(1 if kind == "create" else 2))
    request, = captured
    return request


@pytest.mark.parametrize("kind", ["create", "draw", "revoke"])
async def test_same_committed_operation_gets_one_provider_write(rig, monkeypatch, kind):
    req, deadline = await _pause_before_claim(rig, monkeypatch, kind)
    # A concurrent status request in the commit-to-claim gap cannot
    # consume the only send or mistake an absent token for a refusal.
    if kind == "revoke":
        before = await rig.api.revoke(**_GRANT)
    else:
        before = await rig.api.recover(cookie="buyer", purchase_id=req.purchase_id)
    assert before.status == "unknown" and not rig.fake.calls
    rig.fake.answers = ["timeout"]

    async def submit_again():
        return await rig.api._observe(req, send=True, deadline=deadline)

    results = await race(*(submit_again() for _ in range(4)))
    assert {r.status for r in results} == {"unknown"}
    assert rig.fake.calls == [(kind, req.operation_id)]
    assert not any(rig.fake.in_transaction)
    assert (await submit_again()).status == "unknown"
    balance = await rig.api.balance(**_GRANT)
    assert balance["reserved_minor"] == (req.amount_minor or 0)
    rig.fake.answers = ["revoked" if kind == "revoke" else "issued"]
    if kind == "revoke":
        resolved = await rig.api.revoke(**_GRANT)
    else:
        resolved = await rig.api.recover(cookie="buyer", purchase_id=req.purchase_id)
    assert resolved.status == ("revoked" if kind == "revoke" else "issued")
    assert (await submit_again()).status == "unknown"
    assert rig.fake.calls == [(kind, req.operation_id), ("read", req.operation_id)]


@pytest.mark.parametrize("change", ["stop", "expired", "terminal", "unknown", "challenge"])
async def test_stale_send_cannot_steal_a_hold_or_send_after_stop(rig, monkeypatch, change):
    req, deadline = await _pause_before_claim(rig, monkeypatch, "draw")
    if change == "stop":
        rig.fake.answers = ["revoked"]
        pending = await rig.api.revoke(**_GRANT)
        assert pending.status == "revoking" and rig.fake.calls == [("revoke", pending.operation_id)]
        rig.fake.calls.clear()
    elif change == "expired":
        rig.now[0] = deadline
        deadline += 500  # An erroneous caller cannot extend the persisted quote.
    elif change == "terminal":
        await ledger.record(req, Response(req, "declined"))
    elif change == "challenge":
        await ledger.record(req, Response(req, "challenge", challenge_ref="vault_" + "c" * 32))
    else:
        await ledger.record(req, Response(req, "unknown"))
    outcome = await rig.api._observe(req, send=True, deadline=deadline)
    assert not outcome.payment_authorized and not rig.fake.calls
    balance = await rig.api.balance(**_GRANT)
    assert balance["reserved_minor"] == (100 if change in ("unknown", "challenge") else 0)
    assert balance["issued_minor"] == 100
    if change == "stop":
        assert balance["state"] == "revoked"
    scope = ledger.Scope(req.agent_id, req.owner_hash, req.authorization_id)
    assert (await ledger.operation(scope, req.operation_id)).status == (
        change if change in ("unknown", "challenge") else "declined")


async def test_wrong_scope_or_outer_transaction_cannot_consume_write_claim(rig, monkeypatch):
    req, deadline = await _pause_before_claim(rig, monkeypatch, "create")
    for swapped in (replace(req, amount_minor=99), replace(req, owner_hash="8" * 64)):
        with pytest.raises(ledger.Conflict):
            await ledger.claim_write(swapped)
    async with rig.db.transaction():
        with pytest.raises(ledger.Conflict):
            await ledger.claim_write(req)
    result = await rig.api._observe(req, send=True, deadline=deadline)
    assert result.status == "issued" and len(rig.fake.calls) == 1


@pytest.mark.parametrize("stage", ["abandoned", "claimed", "unconfirmed"])
async def test_remote_revocation_is_not_blocked_by_a_stranded_draw(rig, monkeypatch, stage):
    draw, deadline = await _pause_before_claim(rig, monkeypatch, "draw")
    if stage == "claimed":
        assert await ledger.claim_write(draw)  # process stops before provider I/O
    elif stage == "unconfirmed":
        rig.fake.answers = ["timeout"]
        await rig.api._observe(draw, send=True, deadline=deadline)
        rig.fake.calls.clear()
    rig.fake.answers = ["revoked", "unknown", "declined"]
    frozen = await rig.api.revoke(**_GRANT)
    assert frozen.status == "revoking" and not frozen.payment_authorized
    assert await rig.api.revoke(**_GRANT) == frozen
    assert rig.fake.calls == [("revoke", frozen.operation_id)]
    recover = dict(cookie="buyer", purchase_id=draw.purchase_id)
    assert (await rig.api.recover(**recover)).status == "unknown"
    assert (await rig.api.balance(**_GRANT))["reserved_minor"] == draw.amount_minor
    assert (await rig.api.recover(**recover)).status == "declined"
    assert (await rig.api.revoke(**_GRANT)).status == "revoked"
    assert (await rig.api.balance(**_GRANT))["reserved_minor"] == 0
    assert rig.fake.calls == [("revoke", frozen.operation_id), ("read", draw.operation_id), ("read", draw.operation_id)]


@pytest.mark.parametrize("switch", [lifecycle.reviews.ENABLED, lifecycle.ev.ENABLED])
async def test_remediation_is_default_off_scoped_and_can_never_issue(rig, monkeypatch, switch):
    rig.fake.answers = ["issued", "timeout", "revoked", "issued"]
    await rig.api.submit(**rig.order())
    draw = await rig.api.submit(**rig.order(2))
    monkeypatch.setenv(switch, "0")
    for value in ("", "0", "true"):
        monkeypatch.setenv(lifecycle.REMEDIATION_ENABLED, value)
        with pytest.raises(lifecycle.Unavailable):
            await rig.api.revoke(**_GRANT)
    monkeypatch.setenv(lifecycle.REMEDIATION_ENABLED, "1")
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.submit(**rig.order(3))
    with pytest.raises(lifecycle.Unavailable):
        await rig.api.revoke(**{**_GRANT, "cookie": "stranger"})
    assert (await rig.api.balance(**_GRANT))["state"] == "active"
    revoke = await rig.api.revoke(**_GRANT)
    assert revoke.status == "revoking"
    result = await rig.api.recover(cookie="buyer", purchase_id=rig.order(2)["purchase_id"])
    assert result.status == "issued" and not result.payment_authorized
    assert (await rig.api.balance(**_GRANT))["state"] == "revoked"
    assert rig.fake.calls[2:] == [("revoke", revoke.operation_id), ("read", draw.operation_id)]


async def test_shutdown_between_issue_claim_and_send_blocks_provider_write(rig, monkeypatch):
    request, deadline = await _pause_before_claim(rig, monkeypatch, "draw")
    claim = ledger.claim_write

    async def shutdown(req):
        eligible = await claim(req)
        monkeypatch.setenv(lifecycle.reviews.ENABLED, "0")
        monkeypatch.setenv(lifecycle.REMEDIATION_ENABLED, "1")
        return eligible

    monkeypatch.setattr(ledger, "claim_write", shutdown)
    assert (await rig.api._observe(request, send=True, deadline=deadline)).status == "unknown"
    assert not rig.fake.calls
    assert (await rig.api.balance(**_GRANT))["reserved_minor"] == 100
