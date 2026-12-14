"""Provider selection can take time. Recheck the actual Shopping Agent review after it finishes."""

import secrets
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from db import vic_authorizations as ledger
from services.payment_orchestration import evonet_vic_review as guard, vic_lifecycle as vic
from services.payment_orchestration import vic_review_binding as reviews
from tests.test_vic_authorizations import _UP, _apply, _issued
from tests.test_vic_review_binding import (
    _confirm, _cookie, _second_review, case, ev, isolated_db, sign, vic_keys, visa,  # noqa: F401
)


@pytest.fixture
async def reserved(case, visa, isolated_db, vic_keys, monkeypatch):  # noqa: F811
    await _apply(case.db, isolated_db[1], _UP)
    monkeypatch.setattr(ledger, "database", case.db)
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    monkeypatch.delenv("A2A_RAIL_MAX_TOTAL_MINOR", raising=False)
    await _confirm(case, visa)
    first = await ev.rail.get_purchase_internal(case.rid)
    scope = ledger.Scope("psa", case.owner, "vau_" + secrets.token_hex(16))
    expiry = int(time.time()) + 600
    service = vic.Lifecycle(object())

    async def intercept(request, *, send, deadline):
        # Stop exactly after the coordinator commits, before any external I/O.
        assert send and not case.db.connection()._transaction_stack
        assert await ledger.claim_write(request)
        return request, deadline

    monkeypatch.setattr(service, "_observe", intercept)

    async def reserve(review, kind):
        async with reviews.locked_review(**review) as binding:
            now = int(time.time())
            terms = vic.Approval(kind, scope.authorization_id, 20000, expiry, now, now + 60, b"", b"")
            approved = sign(binding, terms, *vic_keys)
        req, deadline = await service.submit(**review, approval=approved)
        args = dict(cookie=case.cookie, review_id=review["review_id"], member_id=first["member_id"], method_id="pm_1")
        return SimpleNamespace(req=req, args=args, deadline=deadline, first=first, scope=scope, reserve=reserve)

    return await reserve(visa, "create")


async def _blocked(req, args):
    with pytest.raises(reviews.ReviewUnavailable) as exc:
        await guard.check_dispatch(req, **args)
    assert not str(exc.value) and exc.value.__cause__ is None


async def test_recheck_is_scoped_to_the_selected_method_and_committed_request(case, reserved):  # noqa: F811
    r = reserved
    assert await guard.check_dispatch(r.req, **r.args) == r.deadline
    assert not case.db.connection()._transaction_stack
    async with case.db.transaction():
        await _blocked(r.req, r.args)
    for changes in (dict(cookie=_cookie(amr="password")), dict(member_id="pvm_" + "0" * 24),
                    dict(method_id="pm_2"), dict(review_id="scr_" + "1" * 32)):
        await _blocked(r.req, {**r.args, **changes})
    for changes in (dict(merchant="other.example"), dict(facts_digest="f" * 64), dict(card_ref="0" * 64),
                    dict(amount_minor=9600.0), dict(amount_minor=9599), dict(limit_minor=20001),
                    dict(operation_id="vop_" + "2" * 32), dict(expires_at=r.req.expires_at + 1)):
        await _blocked(replace(r.req, **changes), r.args)
    assert await ledger.operation(r.scope, r.req.operation_id) == ledger.Entry(r.req, "unknown", r.deadline)
    assert await ev.rail.get_purchase_internal(case.rid) == r.first


@pytest.mark.parametrize("statement", [
    "UPDATE a2a_rail_purchases SET quote_id='replacement'",
    "UPDATE a2a_rail_purchases SET claimed_by='worker'",
    "DELETE FROM agent_purchase_consents",
    "UPDATE vic_operations SET review_id='different'",
    "UPDATE vic_operations SET rail_purchase_id='different'",
    "UPDATE vic_operations SET review_expires_at=review_expires_at+600",
    "UPDATE vic_operations SET status='sending'",
    "UPDATE vic_authorizations SET reserved_minor=1",
])
async def test_late_changes_invalidate_dispatch(case, reserved, statement):  # noqa: F811
    await case.db.execute(statement)
    await _blocked(reserved.req, reserved.args)


async def test_deadline_and_runtime_gates_are_rechecked(reserved, monkeypatch):
    for name, value in ((reviews.ENABLED, "0"), (ev.ENABLED, "0"), ("A2A_RAIL_MARKETS", "CA"),
                        ("A2A_RAIL_MAX_TOTAL_MINOR", "USD:9599"), (reviews.CARD_SECRET, secrets.token_hex(32))):
        with monkeypatch.context() as m:
            m.setenv(name, value)
            await _blocked(reserved.req, reserved.args)
    monkeypatch.setattr(guard, "time", SimpleNamespace(time=lambda: reserved.deadline))
    await _blocked(reserved.req, reserved.args)


async def test_terminal_create_and_revoking_draw_do_not_dispatch(case, reserved):  # noqa: F811
    await ledger.record(reserved.req, _issued(reserved.req, 1))
    await _blocked(reserved.req, reserved.args)
    second, _ = await _second_review(case, reserved.first)
    draw = await reserved.reserve(second, "draw")
    assert await guard.check_dispatch(draw.req, **draw.args) == draw.deadline
    assert (await ledger.stop(draw.scope)).operation == "revoke"
    await _blocked(draw.req, draw.args)
    assert (await ledger.balance(draw.scope))["reserved_minor"] == draw.req.amount_minor
