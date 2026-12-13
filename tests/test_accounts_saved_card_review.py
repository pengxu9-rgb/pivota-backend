"""An isolated ASGI app, signed account sessions and disposable, real ledgers."""
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from config.settings import settings
from db import a2a_rail_ledger as rail
from db import agent_purchase_consents, agent_purchase_ledger, buyer_vault, purchase_action_guard, schema_guard
from routes import accounts_saved_card_review as route
from services.payment_orchestration import a2a_ship_to, purchase_consent as consent, saved_card_evidence as ev
from tests.test_saved_card_reviews_db import isolated_db, race  # noqa: F401
from tests.test_saved_card_snapshot import snapshot_args
from utils.auth import create_access_token

ISSUER = "https://api.pivota.cc"
USER = "u_" + "a" * 16
HEADERS = {"Origin": "https://agent.pivota.cc", "X-Pivota-Review": "1", "Content-Type": "application/json"}


def _cookie(uid=USER, **change):
    payload = dict(sub=uid, user_id=uid, customer_user_id=uid, email="test@example.test", role="customer",
                   membership_type="customer", scope="accounts", aud="accounts", amr="otp",
                   auth_time=int(time.time()) - 5)
    return create_access_token({**payload, **change})


@pytest.fixture
async def case(monkeypatch, isolated_db):  # noqa: F811
    db, _ = isolated_db
    for module in (ev, rail, agent_purchase_consents, agent_purchase_ledger, buyer_vault, purchase_action_guard,
                   schema_guard):
        monkeypatch.setattr(module, "database", db)
    monkeypatch.setattr(settings, "jwt_secret_key", secrets.token_hex(32))
    sample = snapshot_args()
    for key, value in {
        ev.ENABLED: "1", ev.AGENT: "psa", ev.SECRET: secrets.token_hex(32),
        "MCP_OAUTH_AS_ISSUER": ISSUER, buyer_vault.BUYER_IDENTITY_HASH_SECRET_ENV: secrets.token_hex(32),
        buyer_vault.BUYER_IDENTITY_HASH_LEGACY_READ_ENV: "0", consent.READ_KEY_ENV: sample["handle_key"],
        consent.GATE_ENV: "1", rail.CARD_PICKER_ENABLED_ENV: "1", a2a_ship_to.ENABLED_ENV: "1",
        agent_purchase_ledger.AGENT_PURCHASE_LEDGER_ENABLED_ENV: "1", consent.OFFER_SECRET_ENV: secrets.token_hex(32),
        consent.TERMS_URL_ENV: "https://legal.example/terms", consent.PRIVACY_URL_ENV: "https://legal.example/policy",
        consent.TERMS_VERSION_ENV: "terms1", consent.PRIVACY_VERSION_ENV: "privacy1",
    }.items():
        monkeypatch.setenv(key, value)
    await rail.ensure_a2a_rail_schema()
    await agent_purchase_ledger.ensure_agent_purchase_schema()
    await agent_purchase_consents.ensure_agent_purchase_consents_schema()
    owner = await buyer_vault.resolve_agent_user_ref_hash("psa", f"{ISSUER}:{USER}")
    source = sample["rail"]
    purchase = await rail.create_purchase(agent_id="psa", agent_user_ref_hash=owner, **{
        k: source[k] for k in ("merchant_domain", "checkout_url", "currency", "product_key", "product_name",
                               "variant_title", "our_price_minor", "quantity", "buyer_email", "shipping_address")
    })
    rid = purchase["id"]
    pid = await agent_purchase_ledger.ensure_a2a_parent(rid)
    now = datetime.now(timezone.utc)
    worker = "review_fixture"
    assert [r["id"] for r in await rail.claim_due_purchases(worker)] == [rid]
    assert await rail.transition_as_holder(rid, worker, from_states=["opened"], to_state="quoting",
                                           payment_method_id="pm_1")
    assert await rail.record_quote_as_holder(rid, worker, quote_id="q_1", quoted_total_minor=9600,
                                             shipping_minor=500, tax_minor=100)
    assert await rail.park_for_card_choice_as_holder(
        rid, worker, options=rail.decode_card_options(source["card_options"]), default_method_id="pm_1",
        expires_at=now + timedelta(minutes=15), next_poll_at=now + timedelta(minutes=2))

    async def accept():
        policy = consent.config()
        await agent_purchase_consents.record(
            rail="a2a", rail_purchase_id=rid, agent_id="psa", step="approval", approval_epoch=1,
            terms_version=policy.terms_version, privacy_version=policy.privacy_version, terms_url=policy.terms_url,
            privacy_url=policy.privacy_url, purchase_id=pid, offer_issued_at=now)

    app = FastAPI()
    app.include_router(route.router)
    cookie = _cookie()
    handle = rail.card_handle(rid, "pm_2", sample["handle_key"])
    prepare = {"action": "prepare", "handle": handle}

    async def send(body=prepare, *, token=cookie, headers=HEADERS, path=pid):
        auth = {"Cookie": "acc_access_token=" + token} if token else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ISSUER) as http:
            response = await http.post(f"/accounts/purchases/{path}/saved-card-review", headers={**headers, **auth},
                                       content=body if isinstance(body, str) else json.dumps(body))
        assert "no-store" in response.headers["cache-control"]
        if token:
            assert token not in response.text
        return response

    async def start():
        await accept()
        result = await send()
        assert result.status_code == 200, result.text
        return result.json()

    return SimpleNamespace(send=send, start=start, db=db, rid=rid, pid=pid, prepare=prepare, cookie=cookie,
                           owner=owner, accept=accept, app=app)


def _decision(view, action="confirm"):
    return {"action": action, "review_id": view["review_id"]}


async def test_review_and_explicit_decision_are_not_worker_authority(case):
    assert (await case.send()).status_code == 409  # no approval-step consent
    before = await rail.get_purchase_internal(case.rid)
    view = await case.start()
    assert view["review_status"] == "pending" and not view["payment_authorized"]
    assert (view["network"], view["last4"], view["total_minor"]) == ("Mastercard", "4242", 9600)
    assert view["quantity"] == 2 and view["shipping_minor"] == 500 and view["tax_minor"] == 100
    assert (await case.send()).json() == view
    assert (await case.send(_decision(view, "status"))).json() == view
    decision = _decision(view)
    response = await case.send(decision)
    assert response.status_code == 200
    receipt = response.json()
    assert receipt == {"review_id": view["review_id"], "review_status": "confirmed", "decided_at": receipt["decided_at"],
                       "expires_at": view["expires_at"], "payment_authorized": False}
    assert receipt["decided_at"] <= int(time.time()) < receipt["expires_at"]
    assert (await case.send(decision)).json() == (await case.send(_decision(view, "status"))).json() == receipt
    assert (await case.send(_decision(view, "cancel"))).status_code == 409
    assert (await case.send()).status_code == 409
    assert before == await rail.get_purchase_internal(case.rid)
    row = dict(await case.db.fetch_one("SELECT * FROM saved_card_reviews"))
    assert row["purchase_id"] == case.pid and row["rail_purchase_id"] == case.rid
    assert row["owner_hash"] == case.owner and row["status"] == "confirmed"
    assert row["currency"] == "USD" and row["total_minor"] == 9600
    for item in (case.cookie, row["offer_digest"], "pm_2", "@example.test", "+1 555", "click=private", case.owner, row["facts_digest"],
                 row["session_hash"], case.prepare["handle"], case.rid):
        assert item not in json.dumps(view)
    for item in (case.cookie, "pm_2", "@example.test", "Main St", "click=private", "buyer_email", "last4"):
        assert item not in json.dumps(row)
    assert not case.app.openapi()["paths"]


async def test_wrong_account_new_session_agent_or_link_is_never_the_buyer(case, monkeypatch):
    view = await case.start()
    body = _decision(view)
    for invalid in ("", "link", case.cookie[:-8] + "bad", _cookie(scope="accounts_refresh"), _cookie(amr="guest"),
                    _cookie(role="staff"), _cookie(aud="agent"), _cookie(auth_time=int(time.time()) - 901),
                    _cookie(auth_time=True), _cookie(customer_user_id="u_" + "b" * 16)):
        assert (await case.send(body, token=invalid)).status_code == 401
    for token in (_cookie("u_" + "c" * 16), _cookie(amr="password")):
        assert (await case.send(body, token=token)).status_code == 404
    assert (await case.send(body, path="pp_" + "f" * 24)).status_code == 404
    assert (await case.send({**body, "review_id": "scr_" + "d" * 32})).status_code == 404
    monkeypatch.setenv(ev.AGENT, "other")
    assert (await case.send(body)).status_code == 404
    assert await case.db.fetch_val("SELECT status FROM saved_card_reviews") == "pending"


async def test_strict_browser_contract_no_chat_or_agent_commands(case):
    body = _decision(await case.start())
    for headers in ({}, {**HEADERS, "Origin": "https://agent.pivota.cc.evil.test"},
                    {**HEADERS, "X-Pivota-Review": ""}, {**HEADERS, "Authorization": "Bearer test"},
                    {**HEADERS, "Content-Type": "text/plain"}):
        assert (await case.send(body, headers=headers)).status_code == 403
    for invalid in ("yes", '{"action":"cancel","action":"confirm","review_id":"' + body["review_id"] + '"}',
                    "x" * 257, [], {"action": "prepare", "handle": "4242"}, {**body, "last4": "4242"},
                    {**body, "agent_id": "psa"}, {**body, "amount": 1}, {**body, "action": "yes"},
                    {**body, "action": "verify"}, {**body, "review_id": ["invalid"]}):
        assert (await case.send(invalid)).status_code == 400
    assert await case.db.fetch_val("SELECT status FROM saved_card_reviews") == "pending"


@pytest.mark.parametrize("key", [ev.ENABLED, ev.AGENT, ev.SECRET, consent.GATE_ENV, a2a_ship_to.ENABLED_ENV,
                                 rail.CARD_PICKER_ENABLED_ENV, buyer_vault.BUYER_IDENTITY_HASH_SECRET_ENV])
async def test_feature_off_or_unconfigured_always_fails_closed(case, key, monkeypatch):
    await case.accept()
    monkeypatch.delenv(key)
    assert (await case.send()).status_code in (404, 503)
    assert await case.db.fetch_val("SELECT count(*) FROM saved_card_reviews") == 0


@pytest.mark.parametrize("statement", [
    "quoted_total_minor=9700, tax_minor=200", "quote_id='q_2'", "ceiling_source='allowance_v1'",
    "claimed_by='worker'", "last_error_code='money_result_seen'", "payment_token_id='token_test'",
    "buyer_email='changed@example.test'", "product_key='different'", "card_options=NULL",
    "checkout_url='https://brand.example/cart/1:2?click=other'", "card_confirmed_at=CURRENT_TIMESTAMP",
])
async def test_changed_or_held_facts_end_the_review_without_an_action(case, statement):
    view = await case.start()
    await case.db.execute(f"UPDATE a2a_rail_purchases SET {statement} WHERE id=:rid", {"rid": case.rid})
    before = await rail.get_purchase_internal(case.rid)
    result = (await case.send(_decision(view))).json()
    assert result["review_status"] == "invalidated" and not result["payment_authorized"]
    assert "ship_to" not in result
    assert (await case.send(_decision(view))).status_code == 409
    assert before == await rail.get_purchase_internal(case.rid)


async def test_ceiling_never_becomes_an_exact_quote(case):
    await case.accept()
    await case.db.execute("UPDATE a2a_rail_purchases SET ceiling_source='allowance_v1' WHERE id=:id",
                          {"id": case.rid})
    result = await case.send()
    assert result.status_code == 409 and "last4" not in result.text
    assert await case.db.fetch_val("SELECT count(*) FROM saved_card_reviews") == 0


async def test_policy_rotation_invalidates_and_cannot_repeat(case, monkeypatch):
    decision = _decision(await case.start())
    monkeypatch.setenv(consent.TERMS_VERSION_ENV, "next")
    assert (await case.send(decision)).json()["review_status"] == "invalidated"
    monkeypatch.setenv(consent.TERMS_VERSION_ENV, "terms1")
    assert (await case.send(decision)).status_code == 409


async def test_expiry_cannot_slide_and_matched_retry_returns_only_a_receipt(case, monkeypatch):
    view = await case.start()
    monkeypatch.setattr(ev, "_now", lambda: view["expires_at"] - 1)
    assert (await case.send()).json() == view
    monkeypatch.setattr(ev, "_now", lambda: view["expires_at"])
    expired = (await case.send(_decision(view))).json()
    assert expired["review_status"] == "expired"
    assert (await case.send(_decision(view, "status"))).json() == expired
    assert (await case.send()).status_code == 409


async def test_simultaneous_choice_and_cancel_are_serialized(case):
    await case.accept()
    first, retry = await race(case.send(), case.send())
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json()
    choices = [_decision(first.json(), a) for a in ("confirm", "cancel")]
    responses = await race(*(case.send(body) for body in choices))
    assert sorted(r.status_code for r in responses) == [200, 409]
    winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
    receipt = responses[winner].json()
    assert receipt["review_status"] == ("confirmed", "cancelled")[winner]
    assert (await case.send(choices[winner])).json() == receipt
    assert await case.db.fetch_val("SELECT count(*) FROM saved_card_reviews") == 1


async def test_ambiguous_failure_does_not_expose_data_or_mutate_the_rail(case, monkeypatch):
    view = await case.start()
    before = await rail.get_purchase_internal(case.rid)
    original = ev.reviews.decide

    async def fail(**kwargs):
        await original(**kwargs)
        raise RuntimeError("private-card-data")

    with monkeypatch.context() as m:
        m.setattr(ev.reviews, "decide", fail)
        result = await case.send(_decision(view))
        assert result.status_code == 503 and result.json() == {"error": "review_unavailable"}
    assert (await case.send(_decision(view, "status"))).json() == view
    assert before == await rail.get_purchase_internal(case.rid)
