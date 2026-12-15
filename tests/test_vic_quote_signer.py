"""The quote attestation (services/payment_orchestration/vic_quote_signer.py) against the REAL verifier
(vic_approval.verify_approval): what it signs is exactly what is verified; it signs only a limit purchase whose exact
total the checkout relay enforces, re-read from the rail row; any tamper (total, expiry, key) is refused. SQLite;
tests/test_vic_quote_signer_postgres.py runs the same on Postgres.
"""

from __future__ import annotations

import dataclasses
import os
import secrets
import sys
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from db import agent_purchase_ledger  # noqa: E402
from services.payment_orchestration import a2a_rail, vic_approval, vic_quote_signer as signer  # noqa: E402
from services.payment_orchestration.vic_approval import Approval, approval_message  # noqa: E402
from services.payment_orchestration.vic_review_binding import ReviewBinding  # noqa: E402

from tests.test_vic_checkout import AGENT, OWNER, TOTAL, _choose, _db, _dials, _waiting, limit_on  # noqa: E402,F401

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")


def _public(key):
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


@pytest.fixture(autouse=True)
def keys(monkeypatch, limit_on):  # noqa: F811
    seed = secrets.token_hex(32)
    buyer = Ed25519PrivateKey.generate()
    monkeypatch.setenv(signer.SIGNING_KEY_ENV, seed)
    monkeypatch.setenv(vic_approval.QUOTE_KEY_ENV, _public(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed))))
    monkeypatch.setenv(vic_approval.BUYER_KEY_ENV, _public(buyer))
    for name in signer._OTHER_SECRETS:
        monkeypatch.delenv(name, raising=False)
    return {"seed": seed, "buyer": buyer}


async def _binding(**over):
    pid = await _waiting()
    assert await _choose(pid) == "chosen"
    parent = await agent_purchase_ledger.ensure_a2a_parent(pid)
    now = int(time.time())
    fields = dict(
        agent_id=AGENT, owner_hash=OWNER, purchase_id=parent, rail_purchase_id=pid, review_id="scr_" + "1" * 32,
        card_fingerprint="c" * 64, merchant="merchant.example", offer_digest="d" * 64, facts_digest="e" * 64,
        currency="USD", total_minor=TOTAL, expires_at=now + 900, quote_id="q_1", decided_at=now - 5)
    fields.update(over)
    return ReviewBinding(**fields)


def _approval(binding, quote_expires_at, **over):
    now = int(time.time())
    fields = dict(operation="create", authorization_id="vau_" + "2" * 32, limit_minor=20000,
                  expires_at=now + 86400 * 30, approved_at=now - 1, quote_expires_at=quote_expires_at,
                  buyer_signature=b"\0" * 64, quote_signature=b"\0" * 64)
    fields.update(over)
    return Approval(**fields)


def _buyer_signed(keys, binding, approval, quote_signature):
    approval = dataclasses.replace(approval, quote_signature=quote_signature)
    return dataclasses.replace(approval, buyer_signature=keys["buyer"].sign(approval_message(binding, approval)))


async def test_sign_then_verify_accepts(keys):
    binding = await _binding()
    expires = int(time.time()) + 600
    approval = _approval(binding, expires)
    signature = await signer.sign(binding, approval, expires)
    assert isinstance(signature, bytes) and len(signature) == 64
    signed = _buyer_signed(keys, binding, approval, signature)
    assert vic_approval.verify_approval(binding, signed, now=int(time.time()))


@pytest.mark.parametrize("tamper", ["total", "expiry", "quote", "merchant"])
async def test_a_tampered_approval_is_refused_by_the_verifier(keys, tamper):
    binding = await _binding()
    expires = int(time.time()) + 600
    approval = _approval(binding, expires)
    signature = await signer.sign(binding, approval, expires)
    if tamper == "total":
        binding = dataclasses.replace(binding, total_minor=TOTAL - 1)
    elif tamper == "expiry":
        approval = dataclasses.replace(approval, quote_expires_at=expires + 60)
    elif tamper == "quote":
        binding = dataclasses.replace(binding, quote_id="q_9")
    else:
        binding = dataclasses.replace(binding, merchant="other.example")
    signed = _buyer_signed(keys, binding, approval, signature)
    with pytest.raises(ValueError):
        vic_approval.verify_approval(binding, signed, now=int(time.time()))


async def test_another_quote_key_is_refused(keys, monkeypatch):
    binding = await _binding()
    expires = int(time.time()) + 600
    approval = _approval(binding, expires)
    signature = await signer.sign(binding, approval, expires)
    monkeypatch.setenv(vic_approval.QUOTE_KEY_ENV, _public(Ed25519PrivateKey.generate()))
    with pytest.raises(ValueError):
        vic_approval.verify_approval(binding, _buyer_signed(keys, binding, approval, signature), now=int(time.time()))
    # And the signer itself refuses while the verifier's key is not its own.
    with pytest.raises(signer.QuoteRefused):
        await signer.sign(binding, approval, expires)


@pytest.mark.parametrize("env", ["missing", "upper", "short", "same_as_buyer", "buyer_is_seed", "shared_secret"])
async def test_an_unsound_key_signs_nothing(keys, monkeypatch, env):
    binding = await _binding()
    expires = int(time.time()) + 600
    seed = keys["seed"]
    if env == "missing":
        monkeypatch.delenv(signer.SIGNING_KEY_ENV)
    elif env == "upper":
        monkeypatch.setenv(signer.SIGNING_KEY_ENV, seed.upper())
    elif env == "short":
        monkeypatch.setenv(signer.SIGNING_KEY_ENV, seed[:62])
    elif env == "same_as_buyer":
        monkeypatch.setenv(vic_approval.BUYER_KEY_ENV, os.environ[vic_approval.QUOTE_KEY_ENV])
    elif env == "buyer_is_seed":
        monkeypatch.setenv(vic_approval.BUYER_KEY_ENV, seed)
    else:
        monkeypatch.setenv("AGENPAS_VIC_CARD_BINDING_SECRET", seed)
    with pytest.raises(signer.QuoteRefused):
        await signer.sign(binding, _approval(binding, expires), expires)


@pytest.mark.parametrize("change", [
    "switch_off", "checkout_off", "not_limit", "token", "total", "quote_id", "currency", "merchant", "lock",
    "pending", "terminal", "expired", "past_review", "too_long", "owner", "contact",
])
async def test_it_signs_only_what_the_checkout_will_enforce(monkeypatch, change):
    binding = await _binding()
    pid = binding.rail_purchase_id
    expires = int(time.time()) + 600
    sql = {
        "not_limit": "payment_mode = NULL",
        "token": "payment_token_id = 'ptk_x'",
        "total": "quoted_total_minor = quoted_total_minor + 1",
        "quote_id": "quote_id = 'q_other'",
        "currency": "currency = 'CAD'",
        "merchant": "merchant_domain = 'other.example'",
        "lock": "order_id = 'ord_1', ceiling_source = 'allowance_v1'",
        "pending": "pending_write = 'checkout.relay#limit'",
        "terminal": "state = 'failed'",
        "contact": "buyer_email = NULL",
    }.get(change)
    if sql:
        await database.execute(f"UPDATE a2a_rail_purchases SET {sql} WHERE id = :i", {"i": pid})
    if change == "switch_off":
        monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    if change == "checkout_off":
        monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0")
    if change == "expired":
        expires = int(time.time()) - 1
    if change == "past_review":
        expires = binding.expires_at + 1
    if change == "too_long":
        binding = dataclasses.replace(binding, expires_at=int(time.time()) + 7200)
        expires = int(time.time()) + signer.QUOTE_MAX_SECONDS + 60
    if change == "owner":
        binding = dataclasses.replace(binding, owner_hash="b" * 64)
    with pytest.raises(signer.QuoteRefused):
        await signer.sign(binding, _approval(binding, expires), expires)


async def test_the_draws_own_write_ahead_still_signs(keys):
    binding = await _binding()
    await database.execute("UPDATE a2a_rail_purchases SET pending_write = 'vic.limit#draw' WHERE id = :i",
                           {"i": binding.rail_purchase_id})
    expires = int(time.time()) + 600
    assert len(await signer.sign(binding, _approval(binding, expires), expires)) == 64


async def test_nothing_secret_is_in_a_refusal(keys, monkeypatch):
    binding = await _binding()
    monkeypatch.setenv(vic_approval.QUOTE_KEY_ENV, "0" * 64)
    try:
        await signer.sign(binding, _approval(binding, int(time.time()) + 600), int(time.time()) + 600)
    except signer.QuoteRefused as exc:
        assert str(exc) == "" and keys["seed"] not in repr(exc)
    else:  # pragma: no cover
        raise AssertionError("signed with a mismatched key")
