"""The VIC broker over migrations 322 + 324 and a fake Token API (shapes measured 2026-12-16, values fake)."""
import json
import os
from dataclasses import replace

import httpx
import pytest

from db import vic_authorizations as ledger, vic_provider_journal as store
from db.database import IS_POSTGRES
from services.payment_orchestration import evonet_vic_token_client as tokens, vic_broker
from services.payment_orchestration.evonet_vic import Receipt, Route
from services.payment_orchestration.evonet_vic_wire import Observation
from services.payment_orchestration.vic_provider import Response
from tests.test_vic_authorizations import _MIGRATIONS, _ONE, _apply, _first, _order, vic_clock, vic_db  # noqa: F401

_UP = _MIGRATIONS / "324_vic_provider_journal.sql.disabled"
_DOWN = _MIGRATIONS / "down" / "324_vic_provider_journal_down.sql"
MEMBER, METHOD = "pvm_" + "c" * 24, "pm_selected"
ROOT, CHILD, LEFTOVER = "ptk_" + "a1" * 16, "ptk_" + "b2" * 16, "ptk_" + "c3" * 16  # never digit runs (PAN-shaped)
LINK = "https://verify.example.test/challenge?ticket=private"
KEY = "e" * 64


class Buyer:
    agent_id, owner_hash, valid_until = _ONE.agent_id, _ONE.owner_hash, 10**10


async def _apply_324(db, schema):
    from db.sql_migrations import split_parts

    (_, mode, statements), = split_parts(_UP.read_text(encoding="utf-8"))
    assert mode == "transaction"
    async with db.transaction():
        for sql in statements:
            if not IS_POSTGRES and ("SET LOCAL " in sql or "$shape$" in sql or "$pin$" in sql or "TRIGGER" in sql):
                continue
            await db.execute(sql.replace("public.", schema + "." if IS_POSTGRES else ""))


@pytest.fixture
async def broker_db(vic_db, monkeypatch):
    schema = await vic_db.fetch_val("SELECT current_schema()") if IS_POSTGRES else ""
    await _apply_324(vic_db, schema)
    monkeypatch.setattr(store, "database", vic_db)
    for module in (store, vic_broker):
        monkeypatch.setattr(module, "_now", lambda: 100)
    monkeypatch.setenv(store.KEY_ENV, KEY)
    monkeypatch.setenv(vic_broker.PROVIDER_ENV, "@default")
    monkeypatch.setenv(vic_broker.ALLOW_DEFAULT_STORE_ENV, "1")

    async def buyer(_cookie):
        return Buyer

    async def card_for(req, rail_purchase_id, b):
        assert b is Buyer and rail_purchase_id == _order(1)["review"].rail_purchase_id
        return MEMBER, METHOD

    monkeypatch.setattr(vic_broker, "_buyer", buyer)
    monkeypatch.setattr(vic_broker, "_card_for", card_for)
    yield vic_db


class Provider:
    """The testing host's GET answers: one token by id, or the member's list."""

    def __init__(self):
        self.tokens, self.calls = {}, []

    def put(self, token_id, status, *, reference, amount=100, **extra):
        nt = {"brand": "Visa", "dynamic_data_type": "DAVV", "expiry_date": "12/30", "value": "", "cvv": "",
              "cryptogram": ""}
        if status == "PENDING":
            # Measured (be#3139): a status read before the passkey carries this exact empty placeholder.
            nt = dict(brand="", eci="", cryptogram="", expiry_date="", value="", dynamic_data_type="TAVV", cvv="")
        if status == "ACTIVE":
            nt.update(value="TOKEN-FIXTURE", cvv="CVV-FIXTURE")
        self.tokens[token_id] = dict(id=token_id, type="network_token", status=status, member_id=MEMBER,
                                     payment_method_id=METHOD, provider_id=None, usage="reusable", currency="USD",
                                     external_transaction_id=reference, preauth_total_cents=amount,
                                     payment_brand="visa", network_token=nt, **extra)

    def __call__(self, request):
        self.calls.append(request)
        assert request.method == "GET" and request.headers["user-agent"] == "pivota-backend"
        tail = request.url.path.rsplit("/", 1)[-1]
        if tail == "payment-tokens":
            data = [t for t in self.tokens.values() if t["member_id"] == request.url.params["member_id"]]
        elif tail in self.tokens:
            data = self.tokens[tail]
        else:
            return httpx.Response(404, json={"code": "1404"})
        return httpx.Response(200, json={"code": "0000", "message": "ok", "data": data})


@pytest.fixture
def provider():
    return Provider()


def make(provider):
    return vic_broker.Broker(cookie="session", client=tokens.TokenClient(
        "https://agent-testing.agenzo.com", "k" * 40, transport=httpx.MockTransport(provider)))


async def _claimed_create():
    req = await ledger.start(_ONE, **_first())
    assert await ledger.claim_write(req) is True
    return req


async def _granted(broker, provider):
    """Create → PENDING journaled → passkey → ACTIVE verified → ledger active. Returns the create request."""
    req = await _claimed_create()
    await broker.claim(req)
    provider.put(ROOT, "PENDING", reference=req.purchase_id, payment_url=LINK)
    assert await broker.journal(req.operation_id, Observation(ROOT, "PENDING", LINK)) is True
    provider.put(ROOT, "ACTIVE", reference=req.purchase_id)
    receipt = await broker.receipt(req.operation_id)
    assert await ledger.record(req, receipt.decision) == "issued"
    return req, receipt


async def _claimed_draw(n=2):
    order = _order(n)
    req = await ledger.start(_ONE, **{k: v for k, v in order.items()})
    assert await ledger.claim_write(req) is True
    return req


# --- create --------------------------------------------------------------------------------------------------------

async def test_create_route_comes_from_our_records_and_is_claimed_once(broker_db, provider):
    broker = make(provider)
    req = await _claimed_create()
    route = await broker.claim(req)
    assert route == Route(request=req, member_id=MEMBER, method_id=METHOD, provider_id="@default",
                          review_id=_order(1)["review"].review_id, root_id=None)
    with pytest.raises(vic_broker.BrokerRefused):
        await broker.claim(req)  # never re-claim an uncertain attempt
    assert provider.calls == []


async def test_claim_refuses_before_the_ledger_claim_another_buyer_or_a_forged_request(broker_db, provider,
                                                                                       monkeypatch):
    broker = make(provider)
    req = await ledger.start(_ONE, **_first())
    with pytest.raises(vic_broker.BrokerRefused):
        await broker.claim(req)  # still 'sending': the ledger has not consumed the write
    assert await ledger.claim_write(req) is True
    with pytest.raises(Exception):
        await broker.claim(replace(req, amount_minor=99))

    class Other(Buyer):
        owner_hash = "f" * 64

    async def other(_cookie):
        return Other

    monkeypatch.setattr(vic_broker, "_buyer", other)
    with pytest.raises(vic_broker.BrokerRefused):
        await broker.claim(req)
    assert await broker_db.fetch_val("SELECT count(*) FROM vic_provider_journal") == 0


async def test_passkey_counts_only_after_we_saw_pending_then_active(broker_db, provider):
    broker = make(provider)
    req = await _claimed_create()
    await broker.claim(req)
    provider.put(ROOT, "PENDING", reference=req.purchase_id)  # measured: a read of PENDING carries no link
    assert await broker.journal(req.operation_id, Observation(ROOT, "PENDING", LINK)) is True
    challenge = await broker.receipt(req.operation_id)
    assert challenge.observation == Observation(ROOT, "PENDING")
    assert type(challenge) is Receipt and challenge.decision.status == "challenge"
    alias = challenge.decision.challenge_ref
    assert alias.startswith("vault_") and await store.challenge_link(req.operation_id, alias) == LINK
    raw = await broker_db.fetch_one("SELECT * FROM vic_provider_journal")
    assert LINK.encode() not in bytes(raw["challenge_cipher"]) and LINK not in json.dumps(
        {k: v for k, v in dict(raw).items() if k != "challenge_cipher"})

    provider.put(ROOT, "ACTIVE", reference=req.purchase_id)
    # The adapter's reconcile journals what its own read saw before asking for the receipt.
    assert await broker.journal(req.operation_id, Observation(ROOT, "ACTIVE")) is True
    issued = await broker.receipt(req.operation_id)
    d = issued.decision
    assert (d.status, d.passkey_verified, issued.grant_revoked) == ("issued", True, False)
    assert d.authorization_ref.startswith("vault_") and d.credential_ref.startswith("vault_")
    assert d.authorization_ref != d.credential_ref
    assert "TOKEN-FIXTURE" not in repr(issued) and ROOT not in repr(d)
    assert await store.challenge_link(req.operation_id, alias) is None  # dropped once verified


async def test_a_create_first_seen_active_is_never_passkey_proof(broker_db, provider):
    broker = make(provider)
    req = await _claimed_create()
    await broker.claim(req)
    provider.put(ROOT, "ACTIVE", reference=req.purchase_id)
    assert await broker.journal(req.operation_id, Observation(ROOT, "ACTIVE")) is True
    assert await broker.receipt(req.operation_id) is None


async def test_a_second_token_for_one_operation_is_unresolved_never_overwritten(broker_db, provider):
    broker = make(provider)
    req = await _claimed_create()
    await broker.claim(req)
    assert await broker.journal(req.operation_id, Observation(ROOT, "PENDING", LINK)) is True
    assert await broker.journal(req.operation_id, Observation(CHILD, "PENDING", LINK)) is False
    row = await store.row(req.operation_id)
    assert (row["token_id"], row["state"], row["challenge_cipher"]) == (ROOT, "unresolved", None)
    assert await broker.lookup(req.operation_id) is None and await broker.receipt(req.operation_id) is None


async def test_a_receipt_needs_the_read_to_match_the_request(broker_db, provider):
    broker = make(provider)
    req = await _claimed_create()
    await broker.claim(req)
    assert await broker.journal(req.operation_id, Observation(ROOT, "PENDING", LINK)) is True
    for edit in (dict(member_id="pvm_" + "d" * 24), dict(payment_method_id="pm_other"),
                 dict(external_transaction_id="pp_" + "9" * 24), dict(usage="single")):
        provider.put(ROOT, "PENDING", reference=req.purchase_id, payment_url=LINK)
        provider.tokens[ROOT].update(edit)
        assert await broker.receipt(req.operation_id) is None, edit
    del provider.tokens[ROOT]
    assert await broker.receipt(req.operation_id) is None


# --- draw ----------------------------------------------------------------------------------------------------------

async def test_a_draw_is_routed_to_the_verified_grant_and_its_child(broker_db, provider):
    broker = make(provider)
    create, issued = await _granted(broker, provider)
    req = await _claimed_draw()
    assert req.authorization_ref == issued.decision.authorization_ref
    route = await broker.claim(req)
    assert (route.member_id, route.method_id, route.root_id) == (MEMBER, METHOD, ROOT)
    assert await broker.journal(req.operation_id, Observation(ROOT, "ACTIVE")) is False  # the root is no child


async def test_draw_receipt_and_credential_alias(broker_db, provider):
    broker = make(provider)
    await _granted(broker, provider)
    req = await _claimed_draw()
    await broker.claim(req)
    provider.put(CHILD, "ACTIVE", reference=req.purchase_id)
    assert await broker.journal(req.operation_id, Observation(CHILD, "ACTIVE")) is True
    receipt = await broker.receipt(req.operation_id)
    d = receipt.decision
    assert (d.status, d.authorization_ref, d.passkey_verified) == ("issued", req.authorization_ref, False)
    assert d.credential_ref.startswith("vault_") and "TOKEN-FIXTURE" not in repr(receipt)


async def test_a_lost_draw_answer_is_found_by_our_reference_only(broker_db, provider):
    broker = make(provider)
    await _granted(broker, provider)
    req = await _claimed_draw()
    await broker.claim(req)
    # Measured: an over-limit refusal leaves a PENDING token under the draw's reference; others are not ours.
    provider.put(LEFTOVER, "PENDING", reference=req.purchase_id)
    provider.put("ptk_" + "d4" * 16, "ACTIVE", reference="pp_" + "e" * 24)
    assert await broker.lookup(req.operation_id) is None  # nothing yet: not a verdict
    provider.put(CHILD, "ACTIVE", reference=req.purchase_id)
    route, token = await broker.lookup(req.operation_id)
    assert token == CHILD and route.root_id == ROOT
    assert (await broker.receipt(req.operation_id)).decision.status == "issued"


async def test_two_candidates_for_one_reference_are_unresolved(broker_db, provider):
    broker = make(provider)
    await _granted(broker, provider)
    req = await _claimed_draw()
    await broker.claim(req)
    provider.put(CHILD, "ACTIVE", reference=req.purchase_id)
    provider.put("ptk_" + "e5" * 16, "ACTIVE", reference=req.purchase_id)
    assert await broker.lookup(req.operation_id) is None
    assert (await store.row(req.operation_id))["state"] == "unresolved"


async def test_a_draw_whose_grant_alias_is_not_the_journaled_one_gets_no_route(broker_db, provider):
    broker = make(provider)
    await _granted(broker, provider)
    req = await _claimed_draw()
    await broker_db.execute("UPDATE vic_authorizations SET authorization_ref = :a", dict(a="vault_" + "f" * 32))
    with pytest.raises(vic_broker.BrokerRefused):
        await broker.claim(replace(req, authorization_ref="vault_" + "f" * 32))
    assert await broker_db.fetch_val("SELECT count(*) FROM vic_provider_journal WHERE kind = 'draw'") == 0


async def test_a_drawn_credential_read_back_revoked_is_no_receipt(broker_db, provider):
    broker = make(provider)
    await _granted(broker, provider)
    req = await _claimed_draw()
    await broker.claim(req)
    assert await broker.journal(req.operation_id, Observation(CHILD, "ACTIVE")) is True
    provider.put(CHILD, "REVOKED", reference=req.purchase_id)
    assert await broker.receipt(req.operation_id) is None
    assert (await store.row(req.operation_id))["state"] == "journaled"


async def test_no_draw_without_a_verified_grant(broker_db, provider):
    broker = make(provider)
    create = await _claimed_create()
    await broker.claim(create)
    assert await broker.journal(create.operation_id, Observation(ROOT, "PENDING", LINK)) is True
    # The ledger thinks the grant is active (forged here), but the journal never verified its passkey.
    assert await ledger.record(create, Response(create, "issued", authorization_ref="vault_" + "a" * 32,
                                                credential_ref="vault_" + "b" * 32, passkey_verified=True)) == "issued"
    with pytest.raises(vic_broker.BrokerRefused):
        await broker.claim(await _claimed_draw())


# --- revoke --------------------------------------------------------------------------------------------------------

async def test_revoke_reads_the_root_and_reports_the_grant_revoked(broker_db, provider):
    broker = make(provider)
    await _granted(broker, provider)
    req = await ledger.stop(_ONE)
    assert await ledger.claim_write(req) is True
    route = await broker.claim(req)
    assert route.review_id is None and route.root_id == ROOT
    assert await broker.lookup(req.operation_id) == (route, ROOT)
    assert await broker.journal(req.operation_id, Observation(CHILD, "REVOKED")) is False  # only the root
    provider.put(ROOT, "REVOKED", reference=_first()["purchase_id"])
    receipt = await broker.receipt(req.operation_id)  # its answer was lost: the root is read anyway
    assert receipt.grant_revoked is True and receipt.decision.status == "revoked"
    assert receipt.decision.authorization_ref == req.authorization_ref


# --- the card the create may use ---------------------------------------------------------------------------------

async def test_card_for_uses_the_real_fingerprint_and_one_visa_match(monkeypatch):
    from db import a2a_rail_ledger as rail
    from services.payment_orchestration import saved_card_evidence as ev, vic_review_binding as reviews

    key = bytes(32)
    monkeypatch.setattr(reviews, "_card_key", lambda _ev, _buyer: key)
    options = [dict(id="pm_one", network="Visa", last4="4242"), dict(id="pm_two", network="Visa", last4="1111"),
               dict(id="pm_mc", network="Mastercard", last4="5454")]
    row = dict(member_id=MEMBER, card_options=rail.card_options_text(options))

    async def purchase(rid, agent, owner):
        assert (agent, owner) == (Buyer.agent_id, Buyer.owner_hash)
        return row

    monkeypatch.setattr(ev.rail, "get_purchase_for_owner", purchase)
    ref = reviews._fingerprint(key, agent=Buyer.agent_id, owner=Buyer.owner_hash, member=MEMBER, method="pm_two")
    req = replace(await_free_request(), card_ref=ref)
    assert await vic_broker._card_for(req, "ap_x", Buyer) == (MEMBER, "pm_two")
    mc = reviews._fingerprint(key, agent=Buyer.agent_id, owner=Buyer.owner_hash, member=MEMBER, method="pm_mc")
    for bad in (replace(req, card_ref="0" * 64), replace(req, card_ref=mc)):
        with pytest.raises(vic_broker.BrokerRefused):
            await vic_broker._card_for(bad, "ap_x", Buyer)
    row["member_id"] = "not-a-member"
    with pytest.raises(vic_broker.BrokerRefused):
        await vic_broker._card_for(req, "ap_x", Buyer)


def await_free_request():
    from tests.test_vic_provider import CREATE

    return CREATE


# --- migration -----------------------------------------------------------------------------------------------------

@pytest.mark.skipif(not IS_POSTGRES, reason="trigger and DO blocks are PostgreSQL")
async def test_pinned_fields_and_the_refusing_rollback(broker_db, provider):
    broker = make(provider)
    req = await _claimed_create()
    await broker.claim(req)
    assert await broker.journal(req.operation_id, Observation(ROOT, "PENDING", LINK)) is True
    for column, value in (("token_id", CHILD), ("member_id", "pvm_" + "d" * 24), ("method_id", "pm_x")):
        with pytest.raises(Exception):
            await broker_db.execute(f"UPDATE vic_provider_journal SET {column} = :v", dict(v=value))
    from db.sql_migrations import split_parts

    schema = await broker_db.fetch_val("SELECT current_schema()")
    (_, _, statements), = split_parts(_DOWN.read_text(encoding="utf-8"))
    with pytest.raises(Exception, match="324 refused"):
        async with broker_db.transaction():
            for sql in statements:
                await broker_db.execute(sql.replace("public.", schema + "."))
    await _apply_324(broker_db, schema)  # re-entry is a no-op


async def test_the_store_is_explicit_or_the_opted_in_default(broker_db, provider, monkeypatch):
    broker = make(provider)
    for value, allow, ok in (("store_1", "", True), ("@default", "1", True), ("@default", "", False),
                             ("@default", "true", False), ("", "1", False), ("a b", "1", False)):
        monkeypatch.setenv(vic_broker.PROVIDER_ENV, value)
        monkeypatch.setenv(vic_broker.ALLOW_DEFAULT_STORE_ENV, allow)
        if ok:
            assert vic_broker._store_route() == value
        else:
            with pytest.raises(vic_broker.BrokerRefused):
                vic_broker._store_route()
    monkeypatch.setenv(vic_broker.PROVIDER_ENV, "@default")
    monkeypatch.setenv(vic_broker.ALLOW_DEFAULT_STORE_ENV, "")
    req = await _claimed_create()
    with pytest.raises(vic_broker.BrokerRefused):
        await broker.claim(req)
    assert await broker_db.fetch_val("SELECT count(*) FROM vic_provider_journal") == 0
