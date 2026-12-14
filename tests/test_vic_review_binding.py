"""Review binding is dark by default and usable only with the real saved-card stack."""

from dataclasses import asdict
from importlib.util import find_spec
import json
import secrets
from types import SimpleNamespace

import pytest

from services.payment_orchestration import vic_review_binding as bridge

_HAS_REVIEW = find_spec("services.payment_orchestration.saved_card_evidence") is not None
if _HAS_REVIEW:
    from tests.test_vic_approval import sign, vic_keys  # noqa: F401
    from tests.test_accounts_saved_card_review import _cookie, case, ev, isolated_db  # noqa: F401


def test_fingerprint_is_scoped_to_agent_buyer_member_and_method():
    key = secrets.token_bytes(32)
    fields = dict(agent="psa", owner="a" * 64, member="member-1", method="pm_1")
    actual = bridge._fingerprint(key, **fields)
    assert len(bytes.fromhex(actual)) == 32 and actual == bridge._fingerprint(key, **fields)
    for name in fields:
        assert actual != bridge._fingerprint(key, **{**fields, name: "other"})
    assert actual != bridge._fingerprint(secrets.token_bytes(32), **fields)


@pytest.mark.parametrize("flag", ["", "true", "0", "1"])
async def test_disabled_missing_or_unverified_review_never_yields(monkeypatch, flag):
    monkeypatch.setenv(bridge.ENABLED, flag)
    monkeypatch.delenv("AGENPAS_PSA_REVIEW_ENABLED", raising=False)
    with pytest.raises(bridge.ReviewUnavailable) as error:
        async with bridge.locked_review(purchase_id="pp_" + "a" * 24, review_id="scr_" + "b" * 32,
                                        cookie="private-cookie"):
            pytest.fail("unavailable review yielded a binding")
    assert not str(error.value)


@pytest.fixture
async def visa(case, monkeypatch):
    monkeypatch.setenv(bridge.ENABLED, "1")
    monkeypatch.setenv(bridge.CARD_SECRET, secrets.token_hex(32))
    await case.accept()
    # Card 2 has the same digits, another brand, and is the purchase default.
    await case.db.execute("UPDATE a2a_rail_purchases SET payment_method_id='pm_2' WHERE id=:rid", {"rid": case.rid})
    buyer = await ev._buyer(case.cookie)
    handle = ev.rail.card_handle(case.rid, "pm_1", buyer.handle_key)
    view = (await case.send({"action": "prepare", "handle": handle})).json()
    assert view["network"] == "Visa"
    return dict(purchase_id=case.pid, review_id=view["review_id"], cookie=case.cookie)


async def _confirm(case, request):
    receipt = (await case.send({"action": "confirm", "review_id": request["review_id"]})).json()
    assert receipt["review_status"] == "confirmed" and not receipt["payment_authorized"]


@pytest.mark.skipif(not _HAS_REVIEW, reason="requires the first-party saved-card review integration")
class TestConfirmedReview:
    async def test_only_selected_visa_and_no_sensitive_fields(self, case, visa):
        with pytest.raises(bridge.ReviewUnavailable):
            async with bridge.locked_review(**visa):
                pytest.fail("pending review accepted")
        await _confirm(case, visa)
        before = await ev.rail.get_purchase_internal(case.rid)
        async with bridge.locked_review(**visa) as binding:
            assert (binding.agent_id, binding.owner_hash, binding.rail_purchase_id) == ("psa", case.owner, case.rid)
            assert (binding.total_minor, binding.currency, binding.merchant) == (9600, "USD", "brand.example")
            assert binding.quote_id == before["quote_id"] and binding.decided_at < binding.expires_at
            key = bridge._card_key(ev, await ev._buyer(case.cookie))
            assert binding.card_fingerprint == bridge._fingerprint(
                key, agent="psa", owner=case.owner, member=before["member_id"], method="pm_1")
            for private in (case.cookie, "Main St", "pm_1", "pm_2", before["member_id"], "@example.test"):
                assert private not in json.dumps(asdict(binding))
            assert case.owner not in repr(binding)
        assert before == await ev.rail.get_purchase_internal(case.rid)

    async def test_mastercard_is_ineligible_even_with_matching_digits(self, case, monkeypatch):
        monkeypatch.setenv(bridge.ENABLED, "1")
        monkeypatch.setenv(bridge.CARD_SECRET, secrets.token_hex(32))
        review = await case.start()
        assert review["network"] == "Mastercard"
        await _confirm(case, review)
        with pytest.raises(bridge.ReviewUnavailable):
            async with bridge.locked_review(purchase_id=case.pid, review_id=review["review_id"], cookie=case.cookie):
                pytest.fail("Mastercard accepted by a Visa-only integration")

    async def test_session_subject_review_and_purchase_are_bound(self, case, visa):
        await _confirm(case, visa)
        for change in ({"cookie": _cookie(amr="password")}, {"cookie": _cookie("u_" + "c" * 16)},
                       {"purchase_id": "pp_" + "b" * 24}, {"review_id": "scr_" + "c" * 32}):
            with pytest.raises(bridge.ReviewUnavailable):
                async with bridge.locked_review(**{**visa, **change}):
                    pytest.fail("unrelated review accepted")

    @pytest.mark.parametrize("statement", [
        "UPDATE a2a_rail_purchases SET payment_token_id='already_started'",
        "UPDATE a2a_rail_purchases SET last_error_code='money_result_seen'",
        "UPDATE a2a_rail_purchases SET claimed_by='worker'",
        "UPDATE a2a_rail_purchases SET ceiling_source='allowance_v1'",
        "UPDATE a2a_rail_purchases SET shipping_minor=600, quoted_total_minor=9700",
        "UPDATE a2a_rail_purchases SET quote_id='replacement'",
        "UPDATE a2a_rail_purchases SET buyer_email='new@example.test'",
        "UPDATE saved_card_reviews SET total_minor=1",
        "UPDATE saved_card_reviews SET facts_digest=:digest",
    ])
    async def test_post_confirmation_changes_block_reservation(self, case, visa, statement):
        await _confirm(case, visa)
        await case.db.execute(statement, {"digest": "0" * 64} if ":digest" in statement else None)
        with pytest.raises(bridge.ReviewUnavailable):
            async with bridge.locked_review(**visa):
                pytest.fail("changed evidence accepted")

    async def test_expired_or_rotated_policy_secret_and_gate_refused(self, case, visa, monkeypatch):
        await _confirm(case, visa)
        async with bridge.locked_review(**visa) as binding:
            expiry = binding.expires_at
        for name, value in ((bridge.CARD_SECRET, ""), (bridge.CARD_SECRET, "weak"),
                            (bridge.CARD_SECRET, (await ev._buyer(case.cookie)).secret.hex()),
                            (ev.consent.TERMS_VERSION_ENV, "new"), (ev.consent.PRIVACY_URL_ENV, "https://new.example/p"),
                            (ev.consent.GATE_ENV, "0"), (ev.rail.CARD_PICKER_ENABLED_ENV, "0")):
            with monkeypatch.context() as m, pytest.raises(bridge.ReviewUnavailable):
                m.setenv(name, value)
                async with bridge.locked_review(**visa):
                    pytest.fail("invalid secret, gate or policy accepted")
        monkeypatch.setattr(bridge, "time", SimpleNamespace(time=lambda: expiry))
        with pytest.raises(bridge.ReviewUnavailable):
            async with bridge.locked_review(**visa):
                pytest.fail("expired review accepted")

    async def test_expiry_rolls_back_reservation_and_caller_errors_propagate(self, case, visa, monkeypatch):
        await _confirm(case, visa)
        await case.db.execute("CREATE TABLE reservation_probe (amount INTEGER)")
        with pytest.raises(RuntimeError, match="caller failure"):
            async with bridge.locked_review(**visa):
                await case.db.execute("INSERT INTO reservation_probe VALUES (1)")
                raise RuntimeError("caller failure")
        with pytest.raises(bridge.ReviewUnavailable):
            async with bridge.locked_review(**visa) as binding:
                await case.db.execute("INSERT INTO reservation_probe VALUES (1)")
                monkeypatch.setattr(bridge, "time", SimpleNamespace(time=lambda: binding.expires_at))
        assert await case.db.fetch_val("SELECT count(*) FROM reservation_probe") == 0

    async def test_two_real_reviews_one_passkey_then_draw_and_revoke(
        self, case, visa, isolated_db, vic_keys, monkeypatch,
    ):
        from services.payment_orchestration import vic_lifecycle as vic
        from tests.test_vic_authorizations import _UP, _apply, _alias, _issued

        await _apply(case.db, isolated_db[1], _UP)
        monkeypatch.setattr(vic.ledger, "database", case.db)
        monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
        monkeypatch.delenv("A2A_RAIL_MAX_TOTAL_MINOR", raising=False)
        calls = []

        class Provider:
            async def create_reusable(self, request):
                calls.append(("create", request))
                return vic.Response(request, "challenge", challenge_ref=_alias(5))

            async def reconcile(self, request):
                calls.append(("reconcile", request))
                return _issued(request, 1)  # provider verified the initial passkey

            async def draw(self, request):
                calls.append(("draw", request))
                return _issued(request, 2)  # fresh credential under the same authorization

            async def revoke(self, request):
                calls.append(("revoke", request))
                return vic.Response(request, "revoked", authorization_ref=request.authorization_ref)

        service = vic.Lifecycle(Provider())
        scope = dict(cookie=case.cookie, authorization_id="vau_" + secrets.token_hex(16))
        grant_end = vic._now() + 900

        async def signed(review, operation):
            async with bridge.locked_review(**review) as binding:
                now = vic._now()
                terms = vic.Approval(operation, scope["authorization_id"], 20000, grant_end, now, now + 60, b"", b"")
                return sign(binding, terms, *vic_keys)

        first = await ev.rail.get_purchase_internal(case.rid)
        await _confirm(case, visa)
        assert await case.db.fetch_val("SELECT count(*) FROM vic_operations") == 0
        assert not calls and first == await ev.rail.get_purchase_internal(case.rid)
        create = await signed(visa, "create")
        with pytest.raises(vic.Unavailable):
            await service.submit(**{**visa, "cookie": _cookie(amr="password")}, approval=create)
        assert not calls
        challenge = await service.submit(**visa, approval=create)
        assert challenge.status == "challenge" and not challenge.payment_authorized
        assert (await service.balance(**scope))["reserved_minor"] == 9600
        issued = await service.recover(cookie=case.cookie, purchase_id=case.pid)
        assert issued.status == "issued" and not issued.payment_authorized
        assert await service.submit(**visa, approval=create) == issued
        assert (await service.balance(**scope))["remaining_minor"] == 10400

        second, before = await _second_review(case, first)
        with pytest.raises(vic.Unavailable):
            await service.submit(**second, approval=create)
        draw = await signed(second, "draw")
        credential = await service.submit(**second, approval=draw)
        assert credential.status == "issued" and not credential.payment_authorized
        assert await service.submit(**second, approval=draw) == credential
        assert credential.operation_id != issued.operation_id
        assert (await service.balance(**scope))["remaining_minor"] == 800
        assert (await service.revoke(**scope)).status == "revoked"
        assert (await service.balance(**scope))["state"] == "revoked"
        assert [op for op, _ in calls] == ["create", "reconcile", "draw", "revoke"]
        assert calls[0][1].card_ref == calls[2][1].card_ref
        assert first == await ev.rail.get_purchase_internal(case.rid)
        assert before == await ev.rail.get_purchase_internal(before["id"])


async def _second_review(case, first):
    """A separate purchase with the same scoped buyer and card, but a new quote and card handle."""
    from datetime import datetime, timedelta, timezone
    from db import agent_purchase_consents

    now = datetime.now(timezone.utc)
    purchase = await ev.rail.create_purchase(**{k: first[k] for k in (
        "agent_id", "agent_user_ref_hash", "merchant_domain", "checkout_url", "currency", "product_key",
        "product_name", "variant_title", "our_price_minor", "quantity", "buyer_email", "shipping_address")})
    rid = purchase["id"]
    pid = await ev.purchases.ensure_a2a_parent(rid)
    worker = "second_order_fixture"
    assert [r["id"] for r in await ev.rail.claim_due_purchases(worker)] == [rid]
    assert await ev.rail.transition_as_holder(rid, worker, from_states=["opened"], to_state="quoting",
                                              payment_method_id="pm_1")
    assert await ev.rail.record_quote_as_holder(rid, worker, quote_id="q_2", quoted_total_minor=9600,
                                                shipping_minor=500, tax_minor=100)
    before = await ev.rail.park_for_card_choice_as_holder(
        rid, worker, options=ev.rail.decode_card_options(first["card_options"]), default_method_id="pm_1",
        expires_at=now + timedelta(minutes=15), next_poll_at=now + timedelta(minutes=2))
    policy = ev.consent.config()
    await agent_purchase_consents.record(
        rail="a2a", rail_purchase_id=rid, agent_id=first["agent_id"], step="approval", approval_epoch=1,
        terms_version=policy.terms_version, privacy_version=policy.privacy_version, terms_url=policy.terms_url,
        privacy_url=policy.privacy_url, purchase_id=pid, offer_issued_at=now)
    handle = ev.rail.card_handle(rid, "pm_1", (await ev._buyer(case.cookie)).handle_key)
    view = (await case.send({"action": "prepare", "handle": handle}, path=pid)).json()
    receipt = (await case.send({"action": "confirm", "review_id": view["review_id"]}, path=pid)).json()
    assert receipt["review_status"] == "confirmed" and not receipt["payment_authorized"]
    return dict(cookie=case.cookie, review_id=view["review_id"], purchase_id=pid), before
