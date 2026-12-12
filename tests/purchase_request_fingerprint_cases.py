"""Keyed request fingerprints and their retention, through the real route and the real key table.

Collected twice, by tests/test_purchase_request_fingerprint.py (SQLite) and
tests/test_purchase_request_fingerprint_postgres.py (Postgres), each with its arm's own fixtures.

Pinned here:
  * the create route stores ONLY a keyed `h2:` value (never the unsalted digest of the request, which holds
    the buyer's email and address); a same-body retry replays it, a changed body is the 409;
  * a key written before the change (bare unsalted digest) is still judged: same body replays (create and
    recover), a changed body conflicts, and nothing rewrites it to an unsalted value;
  * with PURCHASE_REQUEST_HASH_KEY unset (or short) a NEW attempt is a 503 before any write, a pre-change
    key is still judged, and a keyed key is a 503, never a guess;
  * the retention spend overwrites exactly the eligible rows (terminal or never-opened, past 71 h; never a
    live purchase, a retirement fence or an unknown rail), and a spent key is a 409 naming its purchase.
"""
import hashlib
import json
from typing import Any, Dict

import pytest

import db.a2a_rail_ledger as a2a_ledger
import db.purchase_key_retention as key_retention
import db.reap_agentic_ledger as reap_ledger
import db.shop_pay_rail_ledger as shop_pay_ledger
import jobs.a2a_rail_contact_purge as purge_job
import routes.agent_commerce_reap as reap
import services.purchase_request_fingerprint as fp
from db.buyer_vault import hash_agent_user_ref
from db.database import IS_POSTGRES, database

if IS_POSTGRES:
    from test_agent_commerce_reap_routes_postgres import AGENT, BASE, USER_REF, _body, _error, _seed_all
else:
    from test_agent_commerce_reap_routes import AGENT, BASE, USER_REF, _body, _error, _seed_all

CREATE = f"{BASE}/purchases"
RECOVER = f"{BASE}/purchases/recover"
OWNER = hash_agent_user_ref(USER_REF)
WINDOW_MINUTES = purge_job.PURGE_AGE_SECONDS // 60


def _unsalted(body: Dict[str, Any]) -> str:
    """The pre-change stored value of `body`: sha256 of the canonical facts, built by hand from the
    documented fields (not through `_request_hash`), so a change there cannot move it."""
    buyer = reap.ReapBuyer.model_validate(body["buyer"])
    facts: Dict[str, Any] = {
        "merchant_domain": reap._merchant_domain_key(body["merchant_domain"].lower()),
        "product_key": body["product_key"],
        "variant_key": body.get("variant_key") or "",
        "quantity": int(body.get("quantity", 1)),
        "email": str(buyer.email or "").strip(),
        "shipping_address": {str(k): str(v) for k, v in reap._buyer_address_for_client(buyer).items()},
        "return_url": body.get("return_url") or reap._default_return_url(),
        "expected_unit_price_minor": body["expected_unit_price_minor"],
        "expected_currency": body["expected_currency"],
    }
    canonical = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _stored(key: str) -> str:
    return await database.fetch_val(
        "SELECT request_hash FROM reap_agentic_purchase_keys WHERE idempotency_key = :k", {"k": key})


async def _all_stored() -> Dict[str, str]:
    rows = await database.fetch_all("SELECT idempotency_key, request_hash FROM reap_agentic_purchase_keys")
    return {r["idempotency_key"]: r["request_hash"] for r in rows}


async def _counts() -> Dict[str, int]:
    return {t: int(await database.fetch_val(f"SELECT COUNT(*) FROM {t}"))
            for t in ("reap_agentic_purchase_keys", "reap_agentic_purchases", "reap_agentic_buyer_refs")}


def _changed(body: Dict[str, Any]) -> Dict[str, Any]:
    return {**body, "buyer": {**body["buyer"], "email": "grace@example.test"}}


async def _created(client, key: str) -> Dict[str, Any]:
    body = _body(idempotency_key=key)
    resp = await client.post(CREATE, json=body)
    assert resp.status_code == 202, resp.text
    return {"body": body, "purchase_id": resp.json()["purchase_id"]}


# ── the keyed value, through the real create route ──────────────────────────────────────────────


async def test_create_stores_only_a_keyed_value_and_judges_retries_by_it(client):
    await _seed_all()
    first = await _created(client, "fp-keyed")
    stored = await _stored("fp-keyed")
    assert fp.KEYED_RE.fullmatch(stored), stored
    assert stored != _unsalted(first["body"]) and _unsalted(first["body"]) not in stored
    assert not fp.LEGACY_RE.fullmatch(stored)

    replay = await client.post(CREATE, json=first["body"])
    assert replay.status_code == 202 and replay.json()["purchase_id"] == first["purchase_id"], replay.text
    conflict = await client.post(CREATE, json=_changed(first["body"]))
    assert conflict.status_code == 409 and _error(conflict) == "idempotency_conflict", conflict.text
    assert conflict.json()["detail"]["purchase_id"] == first["purchase_id"]
    assert await _stored("fp-keyed") == stored, "neither retry rewrote the key"


async def test_no_request_writes_an_unsalted_value(client):
    """Every row the door wrote in this test is keyed: no bare 64-hex value anywhere in the column."""
    await _seed_all()
    for key in ("fp-a", "fp-b", "fp-c"):
        await _created(client, key)
    values = await _all_stored()
    assert values and all(fp.KEYED_RE.fullmatch(v) for v in values.values()), values


async def test_a_pre_change_unsalted_key_still_replays_and_conflicts(client):
    await _seed_all()
    first = await _created(client, "fp-legacy")
    legacy = _unsalted(first["body"])
    await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :h WHERE idempotency_key = :k",
                           {"h": legacy, "k": "fp-legacy"})

    replay = await client.post(CREATE, json=first["body"])
    assert replay.status_code == 202 and replay.json()["purchase_id"] == first["purchase_id"], replay.text
    recovered = await client.post(RECOVER, json=first["body"])
    assert recovered.status_code == 200 and recovered.json()["id"] == first["purchase_id"], recovered.text
    for changed in (_changed(first["body"]), {**first["body"], "quantity": 2}):
        conflict = await client.post(CREATE, json=changed)
        assert conflict.status_code == 409 and _error(conflict) == "idempotency_conflict", conflict.text
    assert await _stored("fp-legacy") == legacy, "the pre-change row is left as it is (the spend retires it)"


@pytest.mark.parametrize("key_value", [None, "", "x" * (fp.MIN_KEY_CHARS - 1)])
async def test_without_a_usable_key_a_new_attempt_is_a_503_before_any_write(client, monkeypatch, key_value):
    await _seed_all()
    if key_value is None:
        monkeypatch.delenv(fp.KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(fp.KEY_ENV, key_value)
    before = await _counts()
    resp = await client.post(CREATE, json=_body(idempotency_key="fp-unkeyed"))
    assert resp.status_code == 503 and _error(resp) == fp.REFUSAL, resp.text
    assert await _counts() == before


async def test_without_the_key_a_pre_change_key_is_judged_and_a_keyed_one_is_a_503(client, monkeypatch):
    await _seed_all()
    keyed = await _created(client, "fp-keyed-row")
    old = await _created(client, "fp-old-row")
    await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :h WHERE idempotency_key = :k",
                           {"h": _unsalted(old["body"]), "k": "fp-old-row"})
    monkeypatch.delenv(fp.KEY_ENV, raising=False)
    before = await _all_stored()

    unjudged = await client.post(CREATE, json=keyed["body"])
    assert unjudged.status_code == 503 and _error(unjudged) == fp.REFUSAL, unjudged.text
    replay = await client.post(CREATE, json=old["body"])
    assert replay.status_code == 202 and replay.json()["purchase_id"] == old["purchase_id"], replay.text
    conflict = await client.post(CREATE, json=_changed(old["body"]))
    assert conflict.status_code == 409 and _error(conflict) == "idempotency_conflict", conflict.text
    assert await _all_stored() == before


async def test_the_one_writer_refuses_anything_but_a_keyed_value(client):
    await _seed_all()
    for value in ("a" * 64, fp.SPENT, "", "h2:" + "a" * 60, "H2:" + "a" * 61):
        with pytest.raises(reap.svc.PurchaseRefused) as refused:
            await reap._write_idempotency_key(agent_id=AGENT, agent_user_ref_hash=OWNER, idempotency_key="fp-w",
                                              purchase_id="rp_" + "0" * 24, request_hash=value)
        assert refused.value.reason == fp.REFUSAL
    assert await _stored("fp-w") is None


# ── retention: the spend ────────────────────────────────────────────────────────────────────────


async def _age_key(key: str, minutes: int) -> None:
    expr = ("now() - (:m * INTERVAL '1 minute')" if IS_POSTGRES
            else "datetime('now', '-' || :m || ' minutes')")
    await database.execute(f"UPDATE reap_agentic_purchase_keys SET created_at = {expr} WHERE idempotency_key = :k",
                           {"m": minutes, "k": key})


async def _keyed_row(key: str, purchase_id: str) -> None:
    """A key row through the real writer, with a real keyed value."""
    value = reap._request_hash(merchant_domain="brand.example", product_key=key, variant_key=None, quantity=1,
                               email="ada@example.test", shipping_address={"city": "Springfield"},
                               return_url="https://return.example/")
    assert await reap._write_idempotency_key(agent_id=AGENT, agent_user_ref_hash=OWNER, idempotency_key=key,
                                             purchase_id=purchase_id, request_hash=value)


async def _a2a(state: str) -> str:
    row = await a2a_ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
        checkout_url="https://brand.example/cart/1:1", currency="USD", our_price_minor=1500,
        product_name="Test Serum", consent_version="v1", buyer_email="ada@example.test",
        shipping_address={"addressLine1": "1 Example Way", "city": "Springfield"})
    if state != "opened":
        await database.execute("UPDATE a2a_rail_purchases SET state = :s WHERE id = :i", {"s": state, "i": row["id"]})
    return row["id"]


async def _shop_pay(state: str, monkeypatch) -> str:
    """A Shop Pay rail purchase (ADR-036, migration 316) through its real writer, then put in `state`."""
    monkeypatch.setenv(shop_pay_ledger.SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV, "1")
    await shop_pay_ledger.ensure_shop_pay_rail_schema()
    row = await shop_pay_ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
        checkout_url="https://brand.example/cart/1:1", market="US", currency="USD", our_price_minor=1500,
        product_name="Test Serum", consent_version="v1")
    if state != "opened":
        # A terminal row carries its terminal_at (ck_shop_pay_purchases_terminal), a live one none.
        ended = state in shop_pay_ledger.TERMINAL_STATES
        await database.execute("UPDATE shop_pay_purchases SET state = :s, terminal_at = "
                               + ("CURRENT_TIMESTAMP" if ended else "NULL") + " WHERE id = :i", {"s": state, "i": row["id"]})
    return row["id"]


async def _spend_all() -> int:
    return await key_retention.spend_stale_request_hashes(max_age_seconds=purge_job.PURGE_AGE_SECONDS)


async def test_the_spend_overwrites_exactly_the_eligible_rows(client, monkeypatch):
    await _seed_all()
    if IS_POSTGRES:
        await a2a_ledger.ensure_a2a_rail_schema()
    await database.execute("DELETE FROM a2a_rail_purchases")
    shop_pay_terminal, shop_pay_live = await _shop_pay("expired", monkeypatch), await _shop_pay("opened", monkeypatch)
    outside, inside = WINDOW_MINUTES + 2, WINDOW_MINUTES - 2
    cases = {}  # key -> (minutes old, expected spent)

    for key, minutes, terminal in (("reap-terminal-old", outside, True), ("reap-terminal-young", inside, False),
                                   ("reap-live-old", outside * 2, False)):
        made = await _created(client, key)
        if key != "reap-live-old":
            assert await reap_ledger.transition(made["purchase_id"], from_states=("resolving",), to_state="refused",
                                                refusal_reason="duplicate_idempotency_key") is not None
        cases[key] = (minutes, terminal)
    # A pre-change unsalted value on a terminal purchase is spent like any other.
    legacy = await _created(client, "reap-legacy-terminal-old")
    await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :h WHERE idempotency_key = :k",
                           {"h": _unsalted(legacy["body"]), "k": "reap-legacy-terminal-old"})
    await reap_ledger.transition(legacy["purchase_id"], from_states=("resolving",), to_state="failed", last_error_code="test_failed")
    cases["reap-legacy-terminal-old"] = (outside, True)

    for key, purchase_id, minutes, spent in (
            ("a2a-terminal-old", await _a2a("expired"), outside, True),
            ("a2a-live-old", await _a2a("opened"), outside * 2, False),
            ("shop-pay-terminal-old", shop_pay_terminal, outside, True),
            ("shop-pay-live-old", shop_pay_live, outside * 2, False),
            ("orphan-sp-old", "sp_" + "0" * 24, outside, True),
            ("tombstone-old", "refused:merchant_not_eligible", outside, True),
            ("tombstone-young", "refused:merchant_not_eligible", inside, False),
            ("retirement-old", "refused:attempt_retired:" + "a" * 32, outside * 2, False),
            ("orphan-rp-old", "rp_" + "0" * 24, outside, True),
            ("orphan-ap-old", "ap_" + "0" * 24, outside, True),
            ("unknown-rail-old", "zz_" + "0" * 24, outside * 2, False)):
        await _keyed_row(key, purchase_id)
        cases[key] = (minutes, spent)
    for key, (minutes, _spent) in cases.items():
        await _age_key(key, minutes)
    before = await _all_stored()

    assert await _spend_all() == sum(1 for _m, spent in cases.values() if spent)
    after = await _all_stored()
    for key, (_minutes, spent) in cases.items():
        if spent:
            assert after[key] == fp.SPENT, key
        else:
            assert after[key] == before[key] and after[key] != fp.SPENT, key
    assert await _spend_all() == 0, "a spent row is never counted again"


async def test_without_the_shop_pay_table_an_sp_key_is_left_alone(client, monkeypatch):
    """Migration 316 is hand-applied: until it is, the statement never names the table, and an `sp_` key (which
    could only be there if it were) is never guessed terminal. Every other branch still spends."""
    await _seed_all()
    await _keyed_row("sp-no-table", "sp_" + "1" * 24)
    await _keyed_row("tombstone-no-table", "refused:merchant_not_eligible")
    for key in ("sp-no-table", "tombstone-no-table"):
        await _age_key(key, WINDOW_MINUTES + 2)

    async def missing() -> bool:
        return False

    monkeypatch.setattr(key_retention, "_shop_pay_table_exists", missing)
    assert "shop_pay_purchases" not in key_retention.spend_sql(postgres=IS_POSTGRES, shop_pay=False)
    assert await _spend_all() == 1
    stored = await _all_stored()
    assert stored["tombstone-no-table"] == fp.SPENT and stored["sp-no-table"] != fp.SPENT


async def test_a_spent_key_is_its_own_refusal_naming_its_purchase_never_a_second_purchase(client, monkeypatch):
    """`idempotency_key_spent`, not `idempotency_conflict`: the conflict's remedy (resend the original body) can
    never succeed against a spent value, so a client following the docs would loop. Same body, changed body,
    create, recovery, and create switched off: one answer, naming the caller's purchase."""
    await _seed_all()
    made = await _created(client, "fp-spent")
    await reap_ledger.transition(made["purchase_id"], from_states=("resolving",), to_state="failed", last_error_code="test_failed")
    await _age_key("fp-spent", WINDOW_MINUTES + 2)
    assert await _spend_all() == 1
    before = await _counts()
    names = (made["purchase_id"], "reap")
    for url, body in ((CREATE, made["body"]), (CREATE, _changed(made["body"])), (RECOVER, made["body"])):
        resp = await client.post(url, json=body)
        assert resp.status_code == 409 and _error(resp) == "idempotency_key_spent", (url, resp.text)
        assert (resp.json()["detail"]["purchase_id"], resp.json()["detail"]["rail"]) == names, resp.text
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "0")
    resp = await client.post(CREATE, json=made["body"])
    assert resp.status_code == 409 and _error(resp) == "idempotency_key_spent", resp.text
    assert (resp.json()["detail"]["purchase_id"], resp.json()["detail"]["rail"]) == names, resp.text
    assert await _counts() == before, "no second purchase under the spent key"


async def test_a_spent_tombstone_names_no_purchase(client):
    await _seed_all()
    await _keyed_row("fp-spent-tombstone", "refused:merchant_not_eligible")
    await _age_key("fp-spent-tombstone", WINDOW_MINUTES + 2)
    assert await _spend_all() == 1
    resp = await client.post(CREATE, json=_body(idempotency_key="fp-spent-tombstone"))
    assert resp.status_code == 409 and _error(resp) == "idempotency_key_spent", resp.text
    assert "purchase_id" not in resp.json()["detail"] and "rail" not in resp.json()["detail"]


async def test_contact_resume_of_a_pre_change_key_restores_against_the_stored_value(client):
    """Resume re-checks the key row inside its compare-and-set: it must name the value STORED (the
    pre-change unsalted one here), not the request's keyed one, or a paused pre-change purchase could
    never be resumed."""
    await _seed_all()
    made = await _created(client, "fp-resume-legacy")
    pid = made["purchase_id"]
    expr = ("clock_timestamp() - INTERVAL '1000 seconds'" if IS_POSTGRES else "datetime('now', '-1000 seconds')")
    await database.execute(f"UPDATE reap_agentic_purchases SET created_at = {expr} WHERE id = :id", {"id": pid})
    assert await reap_ledger.scrub_reconciling_purchase_pii() == [pid]
    legacy = _unsalted(made["body"])
    await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :h WHERE idempotency_key = :k",
                           {"h": legacy, "k": "fp-resume-legacy"})
    resp = await client.post(f"{BASE}/purchases/{pid}/resume", json=made["body"])
    assert resp.status_code == 200 and resp.json()["contact_reentry_required"] is False, resp.text
    assert (await reap_ledger.get_purchase_internal(pid))["contact_revision"] == 1
    changed = await client.post(f"{BASE}/purchases/{pid}/resume", json=_changed(made["body"]))
    assert changed.status_code == 409 and _error(changed) == "idempotency_conflict", changed.text
    assert await _stored("fp-resume-legacy") == legacy
