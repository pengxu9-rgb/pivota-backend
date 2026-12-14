"""VIC issuance ledger against migration 322, without a provider or live accounts."""

import asyncio
import contextvars
import os
import secrets
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from databases import Database

from db import vic_authorizations as ledger
from db.database import IS_POSTGRES
from db.sql_migrations import split_parts
from services.payment_orchestration.vic_provider import Response

_MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_UP = _MIGRATIONS / "322_vic_reusable_authorizations.sql.disabled"
_DOWN = _MIGRATIONS / "down" / "322_vic_reusable_authorizations_down.sql"


async def _apply(db, schema, path):
    (_, mode, statements), = split_parts(path.read_text(encoding="utf-8"))
    assert mode == "transaction"
    async with db.transaction():
        for sql in statements:
            if not IS_POSTGRES and ("SET LOCAL " in sql or "DO $shape$" in sql):
                continue
            await db.execute(sql.replace("public.", schema + "." if IS_POSTGRES else ""))


@pytest.fixture
async def vic_db(tmp_path, monkeypatch):
    """Fresh ledger per case. Never modify public tables in the shared PG test database."""
    schema = "vic_test_" + secrets.token_hex(8)
    if IS_POSTGRES:
        url = os.environ["DATABASE_URL"]
        if not any(marker in urlsplit(url).path for marker in ("_test", "dialect_check")):
            pytest.skip("requires a disposable PostgreSQL database")
        db = Database(url, server_settings={"search_path": schema})
    else:
        db = Database(f"sqlite+aiosqlite:///{tmp_path / 'vic.sqlite'}")
    monkeypatch.setattr(ledger, "database", db)
    async with db:
        if IS_POSTGRES:
            await db.execute(f"CREATE SCHEMA {schema}")
        try:
            await _apply(db, schema, _UP)
            yield db
        finally:
            if IS_POSTGRES:
                await db.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture(autouse=True)
def vic_clock(monkeypatch):
    monkeypatch.setattr(ledger, "_now", lambda: 100)


async def race(*requests):
    # Separate requests must not inherit a shared databases.Connection.
    tasks = [contextvars.Context().run(asyncio.create_task, request) for request in requests]
    return await asyncio.gather(*tasks)


_ONE = ledger.Scope("psa", "a" * 64, "vau_" + "1" * 32)
_TWO = replace(_ONE, authorization_id="vau_" + "2" * 32)


def _alias(n):
    return f"vault_{n:032x}"


def _order(n, **edits):
    return {**dict(
        review=ledger.Review(f"ap_{n:024x}", f"scr_{n:032x}", 150),
        purchase_id=f"pp_{n:024x}", merchant="merchant.example", currency="USD",
        card_ref="b" * 64, facts_digest=f"{n:064x}", amount_minor=100,
    ), **edits}


def _first(n=1, **edits):
    return {**_order(n), "consent_digest": f"{n+100:064x}", "limit_minor": 1000, "expires_at": 200, **edits}


def _issued(req, n, verified=False):
    create = req.operation == "create"
    return Response(req, "issued", credential_ref=_alias(n),
                    authorization_ref=_alias(n + 100) if create else None, passkey_verified=create or verified)


async def _active(scope=_ONE, n=1):
    req = await ledger.start(scope, **_first(n))
    assert await ledger.record(req, _issued(req, n)) == "issued"
    return req


async def _try_start(scope, **order):
    try:
        return await ledger.start(scope, **order)
    except ledger.Conflict:
        return None


async def test_issue_once_and_verify_both_scope_columns(vic_db):
    req = await ledger.start(_ONE, **_first())
    entry = await ledger.operation(_ONE, req.operation_id)
    assert entry == ledger.Entry(req, "sending", 150)
    assert await ledger.find_purchase(agent_id=_ONE.agent_id, owner_hash=_ONE.owner_hash,
                                      purchase_id=req.purchase_id) == entry
    assert await ledger.find_revoke(_ONE) is None
    for other in (replace(_ONE, owner_hash="f" * 64), replace(_ONE, agent_id="other")):
        assert await ledger.find_purchase(agent_id=other.agent_id, owner_hash=other.owner_hash,
                                          purchase_id=req.purchase_id) is None
    for scope in (replace(_ONE, owner_hash="f" * 64), replace(_ONE, agent_id="other"), _TWO):
        with pytest.raises(ledger.Conflict):
            await ledger.balance(scope)
        with pytest.raises(ledger.Conflict):
            await ledger.operation(scope, req.operation_id)
        with pytest.raises(ledger.Conflict):
            await ledger.stop(scope)
    assert await ledger.balance(_ONE) == dict(state="pending", currency="USD", limit_minor=1000,
        issued_minor=0, reserved_minor=100, remaining_minor=900, expires_at=200)
    assert await _try_start(_ONE, **_first()) is None
    assert await _try_start(_TWO, **_first(2, consent_digest=_first()["consent_digest"])) is None
    assert await vic_db.fetch_val("SELECT count(*) FROM vic_authorizations") == 1
    results = await race(*(ledger.record(req, _issued(req, 1)) for _ in range(3)))
    assert results == ["issued"] * 3
    assert await ledger.record(req, Response(req, "pending")) == "issued"
    assert await ledger.balance(_ONE) == dict(state="active", currency="USD", limit_minor=1000,
        issued_minor=100, reserved_minor=0, remaining_minor=900, expires_at=200)
    assert await vic_db.fetch_val("SELECT count(*) FROM vic_operations") == 1


@pytest.mark.parametrize("same", ["purchase_id", "rail_purchase_id", "review_id"])
async def test_duplicate_identifiers_rollback_losing_create_even_across_grants(vic_db, same):
    left, right = _first(), _first(2)
    if same == "purchase_id":
        right[same] = left[same]
    else:
        right["review"] = replace(right["review"], **{same: getattr(left["review"], same)})
    result = await race(_try_start(_ONE, **left), _try_start(_TWO, **right))
    assert sum(r is not None for r in result) == 1
    assert await vic_db.fetch_val("SELECT count(*) FROM vic_authorizations") == 1
    assert await vic_db.fetch_val("SELECT count(*) FROM vic_operations") == 1


async def test_duplicate_purchase_cannot_draw_from_two_grants(vic_db):
    await _active()
    await _active(_TWO, 2)
    result = await race(*(_try_start(scope, **_order(3)) for scope in (_ONE, _TWO)))
    winner, = [req for req in result if req]
    assert await vic_db.fetch_val("SELECT sum(reserved_minor) FROM vic_authorizations") == 100
    assert await ledger.record(winner, _issued(winner, 3)) == "issued"
    assert await _try_start(_ONE, **_order(3)) is None
    assert await _try_start(_TWO, **_order(3)) is None
    assert await vic_db.fetch_val("SELECT sum(reserved_minor) FROM vic_authorizations") == 0
    assert await vic_db.fetch_val("SELECT sum(issued_minor) FROM vic_authorizations") == 300


async def test_competing_draws_and_unresolved_writes_hold_the_limit(vic_db):
    await _active()
    results = await race(*(_try_start(_ONE, **_order(n, amount_minor=600)) for n in (2, 3)))
    req, = [r for r in results if r]
    assert req.authorization_ref == _alias(101)
    for status in ("pending", "unknown"):
        assert await ledger.record(req, Response(req, status)) == "unknown"
        assert (await ledger.balance(_ONE))["remaining_minor"] == 300
        assert await _try_start(_ONE, **_order(4)) is None
        assert (await ledger.operation(_ONE, req.operation_id)).request == req
    assert await ledger.record(req, _issued(req, 2)) == "issued"
    assert await _try_start(_ONE, **_order(5, amount_minor=301)) is None
    last = await ledger.start(_ONE, **_order(5, amount_minor=300))
    assert await ledger.record(last, _issued(last, 5)) == "issued"
    assert (await ledger.balance(_ONE))["remaining_minor"] == 0
    assert await _try_start(_ONE, **_order(6, amount_minor=1)) is None


@pytest.mark.parametrize("edits", [
    {"card_ref": "d" * 64}, {"currency": "CAD"}, {"merchant": "different.example"},
    {"expires_at": 300}, {"limit_minor": 2000}, {"amount_minor": 901},
    {"review": ledger.Review("ap_" + "a"*24, "scr_" + "a"*32, 100)},
])
async def test_prohibited_draw_leaves_ledger_unchanged(vic_db, edits):
    await _active()
    initial = await ledger.balance(_ONE)
    assert await _try_start(_ONE, **_order(3, **edits)) is None
    for unauthenticated in (replace(_ONE, agent_id="other"), replace(_ONE, owner_hash="c" * 64)):
        assert await _try_start(unauthenticated, **_order(3)) is None
    assert await ledger.balance(_ONE) == initial
    assert await vic_db.fetch_val("SELECT count(*) FROM vic_operations") == 1


async def test_mismatched_echo_and_forged_request_leave_issue_reserved(vic_db):
    req = await ledger.start(_ONE, **_first())
    altered = replace(req, amount_minor=101)
    with pytest.raises(ValueError):
        await ledger.record(req, _issued(altered, 1))
    with pytest.raises(ledger.Conflict):
        await ledger.record(altered, _issued(altered, 1))
    with pytest.raises(ValueError):
        await ledger.record(req, replace(_issued(req, 1), passkey_verified=False))
    assert (await ledger.operation(_ONE, req.operation_id)).status == "sending"
    assert (await ledger.balance(_ONE))["reserved_minor"] == 100
    assert await ledger.record(req, Response(req, "declined")) == "declined"
    assert (await ledger.balance(_ONE))["state"] == "declined"
    assert (await ledger.balance(_ONE))["reserved_minor"] == 0
    assert await ledger.stop(_ONE) is None


async def test_challenge_survives_unknown_read_and_requires_verified_resolution(vic_db):
    await _active()
    req = await ledger.start(_ONE, **_order(2))
    assert await ledger.record(req, Response(req, "challenge", challenge_ref=_alias(9))) == "challenge"
    assert await ledger.record(req, Response(req, "unknown")) == "challenge"
    with pytest.raises(ledger.Conflict):
        await ledger.record(req, _issued(req, 2))
    assert (await ledger.balance(_ONE))["reserved_minor"] == 100
    assert await ledger.record(req, _issued(req, 2, verified=True)) == "issued"
    assert await vic_db.fetch_val("SELECT count(*) FROM vic_operations WHERE challenge_ref IS NOT NULL") == 0
    failed = await ledger.start(_ONE, **_order(3))
    assert await ledger.record(failed, Response(failed, "declined")) == "declined"
    assert (await ledger.balance(_ONE))["remaining_minor"] == 800


@pytest.mark.parametrize("revoke_first", [True, False])
async def test_stop_immediately_freezes_allowance_and_reconciles_late_issue(vic_db, monkeypatch, revoke_first):
    if revoke_first:
        req = await ledger.start(_ONE, **_first())
    else:
        await _active()
        req = await ledger.start(_ONE, **_order(2))
    started = await ledger.stop(_ONE)
    assert (started is None) == revoke_first  # pending create has no known root
    assert (await ledger.balance(_ONE))["state"] == "revoking"
    with pytest.raises((ledger.Conflict, ValueError)):
        await ledger.start(_ONE, **_order(3))
    monkeypatch.setattr(ledger, "_now", lambda: 201)
    assert await ledger.record(req, _issued(req, 2)) == "issued"
    balance = await ledger.balance(_ONE)
    assert balance["state"] == "revoking" and balance["issued_minor"] == (100 if revoke_first else 200)
    answers = await race(ledger.stop(_ONE), ledger.stop(_ONE))
    revocation, = [r for r in (started, *answers) if r]
    assert revocation.operation == "revoke"
    assert await ledger.record(revocation, Response(revocation, "declined")) == "unknown"
    assert await ledger.stop(_ONE) is None
    assert await ledger.find_revoke(_ONE) == ledger.Entry(revocation, "unknown", None)
    with pytest.raises(ledger.Conflict):
        await ledger.find_revoke(replace(_ONE, agent_id="other"))
    result = Response(revocation, "revoked", authorization_ref=revocation.authorization_ref)
    assert await ledger.record(revocation, result) == "revoked"
    assert await ledger.stop(_ONE) is None
    assert (await ledger.balance(_ONE))["state"] == "revoked"


async def test_expiry_is_exclusive_and_does_not_free_a_late_issue(vic_db, monkeypatch):
    await _active()
    req = await ledger.start(_ONE, **_order(2))
    monkeypatch.setattr(ledger, "_now", lambda: 200)
    assert (await ledger.balance(_ONE))["state"] == "expired"
    assert await ledger.record(req, _issued(req, 2)) == "issued"
    with pytest.raises((ledger.Conflict, ValueError)):
        await ledger.start(_ONE, **_order(3, review=ledger.Review("ap_"+"3"*24, "scr_"+"3"*32, 250)))
    balance = await ledger.balance(_ONE)
    assert balance["state"] == "expired" and balance["issued_minor"] == 200


@pytest.mark.parametrize("duplicate", ["authorization_ref", "credential_ref"])
async def test_duplicate_reference_rolls_back_even_after_balance_update(vic_db, duplicate):
    await _active()
    req = await ledger.start(_TWO, **_first(2))
    bad = replace(_issued(req, 2), **{duplicate: _alias(101 if duplicate == "authorization_ref" else 1)})
    with pytest.raises(Exception, match="(?i)unique|duplicate|VIC operation unavailable"):
        await ledger.record(req, bad)
    balance = await ledger.balance(_TWO)
    assert (balance["issued_minor"], balance["reserved_minor"], balance["state"]) == (0, 100, "pending")
    assert (await ledger.operation(_TWO, req.operation_id)).status == "sending"
    assert await ledger.record(req, _issued(req, 2)) == "issued"


@pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL down migration")
async def test_migration_reentry_and_rollback_guard(vic_db):
    schema = await vic_db.fetch_val("SELECT current_schema()")
    for path in (_UP, _DOWN, _DOWN, _UP):
        await _apply(vic_db, schema, path)
    await vic_db.execute("ALTER TABLE vic_operations DROP CONSTRAINT vic_operations_review_id_key")
    with pytest.raises(Exception, match="322 refused"):
        await _apply(vic_db, schema, _UP)
    await _apply(vic_db, schema, _DOWN)
    await _apply(vic_db, schema, _UP)
    req = await _active()
    with pytest.raises(Exception, match="322 refused"):
        await _apply(vic_db, schema, _DOWN)
    assert (await ledger.operation(_ONE, req.operation_id)).status == "issued"

@pytest.mark.parametrize("case", ["other_credential", "other_outcome", "issue_after_refusal"])
async def test_terminal_conflict_blocks_further_draws_without_reversing_history(vic_db, case, caplog):
    await _active()
    req = await ledger.start(_ONE, **_order(2))
    issued = _issued(req, 2)
    declined = Response(req, "declined")
    first = declined if case == "issue_after_refusal" else issued
    second = declined if case == "other_outcome" else _issued(req, 3)
    await ledger.record(req, first)
    before = await ledger.balance(_ONE)
    assert await ledger.record(req, second) == "conflict"
    assert (await ledger.balance(_ONE)) == {**before, "state": "revoking"}
    assert (await ledger.operation(_ONE, req.operation_id)).status == first.status
    assert await _try_start(_ONE, **_order(3)) is None
    assert "vic_conflicting_terminal_outcomes" in caplog.text and "vault_" not in caplog.text


@pytest.mark.parametrize("stop_while_pending", [False, True])
async def test_late_create_after_refusal_can_only_be_revoked(vic_db, monkeypatch, caplog, stop_while_pending):
    req = await ledger.start(_ONE, **_first())
    if stop_while_pending:
        assert await ledger.stop(_ONE) is None
    assert await ledger.record(req, Response(req, "declined")) == "declined"
    assert (await ledger.balance(_ONE))["state"] == ("revoked" if stop_while_pending else "declined")
    assert await ledger.stop(_ONE) is None
    before = await ledger.operation(_ONE, req.operation_id)
    if stop_while_pending:
        monkeypatch.setattr(ledger, "_now", lambda: 201)
    issued = _issued(req, 1)
    with pytest.raises(ValueError):
        await ledger.record(req, replace(issued, passkey_verified=False))
    assert await ledger.stop(_ONE) is None
    assert await race(*(ledger.record(req, issued) for _ in range(3))) == ["conflict"] * 3
    # A second contradictory root must never replace the first verified alias.
    assert await ledger.record(req, _issued(req, 2)) == "conflict"
    held = await ledger.balance(_ONE)
    assert held == dict(state="revoking", issued_minor=100, reserved_minor=0,
                        remaining_minor=900, limit_minor=1000, currency="USD", expires_at=200)
    assert await _try_start(_ONE, **_order(3)) is None
    assert await ledger.operation(_ONE, req.operation_id) == before
    with pytest.raises(ledger.Conflict):
        await ledger.stop(replace(_ONE, owner_hash="f" * 64))
    requests = await race(ledger.stop(_ONE), ledger.stop(_ONE))
    revoke, = [r for r in requests if r]
    assert revoke.operation == "revoke" and revoke.authorization_ref == issued.authorization_ref
    assert await ledger.record(revoke, Response(
        revoke, "revoked", authorization_ref=revoke.authorization_ref)) == "revoked"
    assert await ledger.record(req, issued) == "conflict"
    assert await ledger.stop(_ONE) is None
    assert (await ledger.balance(_ONE)) == {**held, "state": "revoked"}
    assert await ledger.operation(_ONE, req.operation_id) == before
    assert "vic_conflicting_terminal_outcomes" in caplog.text and "vault_" not in caplog.text


async def test_late_create_cannot_adopt_another_grants_alias(vic_db, caplog):
    await _active()
    req = await ledger.start(_TWO, **_first(2))
    assert await ledger.record(req, Response(req, "declined")) == "declined"
    with pytest.raises(ledger.Conflict) as exc:
        await ledger.record(req, replace(_issued(req, 2), authorization_ref=_alias(101)))
    assert exc.value.__context__ is None and "vault_" not in str(exc.value) + caplog.text
    assert (await ledger.balance(_TWO))["state"] == "declined"
    assert (await ledger.balance(_ONE))["state"] == "active"
    assert await ledger.stop(_TWO) is None
    assert await ledger.record(req, _issued(req, 2)) == "conflict"
    assert (await ledger.stop(_TWO)).authorization_ref == _alias(102)


@pytest.mark.parametrize("terminal", ["issued", "declined"])
@pytest.mark.parametrize("order", ["revoke_first", "draw_first", "concurrent"])
async def test_revoke_and_held_draw_settle_independently(vic_db, terminal, order):
    await _active()
    draw = await ledger.start(_ONE, **_order(2))
    assert await ledger.claim_write(draw)
    await ledger.record(draw, Response(draw, "unknown"))
    replies = await race(ledger.stop(_ONE), ledger.stop(_ONE))
    revoke, = [r for r in replies if r]
    assert await ledger.claim_write(revoke)
    with pytest.raises(ledger.Conflict):
        await ledger.claim_write(revoke)
    closed = Response(revoke, "revoked", authorization_ref=revoke.authorization_ref)
    result = _issued(draw, 2) if terminal == "issued" else Response(draw, "declined")
    if order == "revoke_first":
        assert await ledger.record(revoke, closed) == "revoked"
        assert await ledger.stop(_ONE) is None
        assert (await ledger.find_revoke(_ONE)).status == "revoked"
        held = await ledger.balance(_ONE)
        assert held["reserved_minor"] == 100 and held["state"] == "revoking"
        assert await ledger.record(draw, Response(draw, "unknown")) == "unknown"
        assert await ledger.balance(_ONE) == held
        await ledger.record(draw, result)
    elif order == "draw_first":
        await ledger.record(draw, result)
        assert (await ledger.balance(_ONE))["state"] == "revoking"
        await ledger.record(revoke, closed)
    else:
        assert await race(ledger.record(draw, result), ledger.record(revoke, closed)) == [terminal, "revoked"]
    assert await ledger.record(draw, result) == terminal
    assert await ledger.record(revoke, closed) == "revoked"
    final = await ledger.balance(_ONE)
    assert final["reserved_minor"] == 0 and final["state"] == "revoked"
    assert final["issued_minor"] == (200 if terminal == "issued" else 100)
    assert await _try_start(_ONE, **_order(3)) is None


@pytest.mark.parametrize("damage", ["amount", "state", "revoke_state", "lost_update"])
async def test_claim_refuses_inconsistent_or_lost_reservation(vic_db, monkeypatch, damage):
    await _active()
    if damage == "revoke_state":
        request = await ledger.stop(_ONE)
        await vic_db.execute("UPDATE vic_authorizations SET state = 'active'")
    else:
        request = await ledger.start(_ONE, **_order(2))
        if damage == "amount":
            await vic_db.execute("UPDATE vic_authorizations SET reserved_minor = 99")
        elif damage == "state":
            await vic_db.execute("UPDATE vic_authorizations SET state = 'pending'")
        else:
            fetch = vic_db.fetch_one

            async def lost_update(sql, values=None):
                if sql == ledger._CLAIM:
                    return None
                return await fetch(sql, values)

            monkeypatch.setattr(vic_db, "fetch_one", lost_update)
    with pytest.raises(ledger.Conflict):
        await ledger.claim_write(request)
    assert (await ledger.operation(_ONE, request.operation_id)).status == "sending"


@pytest.mark.skipif(not IS_POSTGRES, reason="requires independent PostgreSQL grant locks")
async def test_stop_cannot_overtake_claim_before_commit(vic_db, monkeypatch):
    from asyncpg.exceptions import LockNotAvailableError

    await _active()
    req = await ledger.start(_ONE, **_order(2))
    entry = ledger._entry
    locked, resume = asyncio.Event(), asyncio.Event()

    async def pause(grant, operation_id):
        # Hold the claim after its grant read and before its operation update.
        locked.set()
        await resume.wait()
        return await entry(grant, operation_id)

    monkeypatch.setattr(ledger, "_entry", pause)
    claimant = contextvars.Context().run(asyncio.create_task, ledger.claim_write(req))
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        # A missing FOR UPDATE on the claim would let stop() commit here.
        with pytest.raises(LockNotAvailableError):
            async with vic_db.transaction():
                await vic_db.execute("SET LOCAL lock_timeout = '200ms'")
                await ledger.stop(_ONE)
    finally:
        resume.set()
        assert await asyncio.wait_for(claimant, timeout=5)
    revoke = await ledger.stop(_ONE)
    assert revoke.operation == "revoke" and (await ledger.balance(_ONE))["reserved_minor"] == 100
