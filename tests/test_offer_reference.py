"""services/offer_reference.py: the signed offer reference of ADR-029 Amendment 3 item 2."""

from __future__ import annotations

import base64
import json

import pytest

from services import offer_live_verification as olv
from services import offer_reference as ref

SECRET = b"s" * 40
NOW = 1_800_000_000


def _fp():
    return ref.identity_fingerprint(seller="https://www.Example-Store.com/x", store_product_id="111",
                                    store_variant_id="222", handle="Serum")


def _mint(**over):
    args = dict(
        agent_id="agent_0123456789abcdef", anchor="pk_abc", seller="www.example-store.com",
        store_product_id="111", store_variant_id="222", fingerprint=_fp(), market="us", currency="usd",
        unit_price_minor=2599, match_level="likely", served_at=NOW - 2, now=NOW, secret=SECRET,
    )
    args.update(over)
    return ref.mint_offer_reference(**args)


def test_round_trip_carries_every_claim():
    token = _mint()
    claims, reason = ref.verify_offer_reference(token, now=NOW + 1, secret=SECRET)
    assert reason == ref.OK
    assert claims.agent_id == "agent_0123456789abcdef"
    assert claims.seller_domain == "example-store.com"
    assert (claims.store_product_id, claims.store_variant_id) == ("111", "222")
    assert (claims.market, claims.currency) == ("US", "USD")
    assert claims.unit_price_minor == 2599 and claims.match_level == "likely"
    assert claims.expires_at - claims.issued_at == ref.LIFETIME_SECONDS == 900


def test_no_secret_mints_nothing_and_refuses_everything():
    assert _mint(secret=None) is None
    assert _mint(secret=b"short") is None
    assert ref.verify_offer_reference(_mint(), now=NOW, secret=None) == (None, ref.NO_SECRET)
    assert ref.reference_secret({}) is None
    assert ref.reference_secret({ref.SECRET_ENV: "x" * 31}) is None
    assert ref.reference_secret({ref.SECRET_ENV: "x" * 32}) == b"x" * 32


@pytest.mark.parametrize("over", [
    {"unit_price_minor": 0}, {"unit_price_minor": 12.5}, {"unit_price_minor": True},
    {"match_level": "maybe"}, {"market": "USA"}, {"currency": "US"}, {"fingerprint": "abc"},
    {"agent_id": ""}, {"store_variant_id": " "},
])
def test_bad_claims_mint_nothing(over):
    assert _mint(**over) is None


def test_expiry_lifetime_and_future_issue():
    token = _mint()
    assert ref.verify_offer_reference(token, now=NOW + ref.LIFETIME_SECONDS, secret=SECRET)[1] == ref.EXPIRED
    future = _mint(now=NOW + 120)
    assert ref.verify_offer_reference(future, now=NOW, secret=SECRET)[1] == ref.ISSUED_IN_FUTURE


def test_a_tampered_claim_fails_the_mac():
    v, part1, mac = _mint().split(".")
    claims = json.loads(base64.urlsafe_b64decode(part1 + "=" * (-len(part1) % 4)))
    claims["up"] = 1
    forged = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).rstrip(b"=").decode()
    assert ref.verify_offer_reference(f"{v}.{forged}.{mac}", now=NOW, secret=SECRET) == (None, ref.BAD_MAC)
    assert ref.verify_offer_reference(_mint(), now=NOW, secret=b"t" * 40) == (None, ref.BAD_MAC)


def test_a_live_verification_token_is_never_an_offer_reference():
    """Same v1 format, different purpose label: a token signed for one purpose never verifies for the other."""
    other = olv.sign_offer_live_verification({"v": 1}, SECRET.decode())
    assert ref.verify_offer_reference(other, now=NOW, secret=SECRET) == (None, ref.BAD_MAC)
    secrets = (SECRET,)
    assert olv.verify_offer_live_verification(_mint(), now=NOW, secrets=secrets) == (None, olv.BAD_MAC)


@pytest.mark.parametrize("token,reason", [
    (None, ref.NOT_A_STRING), ("x" * 5000, ref.TOO_LARGE), ("v2.a.b", ref.MALFORMED),
    ("v1.a+b.c", ref.MALFORMED), ("v1.onlytwo", ref.MALFORMED),
])
def test_malformed_tokens(token, reason):
    assert ref.verify_offer_reference(token, now=NOW, secret=SECRET) == (None, reason)


def test_binds_agent_fingerprint_and_market():
    claims, _ = ref.verify_offer_reference(_mint(), now=NOW, secret=SECRET)
    assert ref.binds(claims, calling_agent_id="agent_0123456789abcdef", fresh_fingerprint=_fp()) == ref.OK
    assert ref.binds(claims, calling_agent_id="agent_ffffffffffffffff", fresh_fingerprint=_fp()) == ref.OTHER_AGENT
    assert ref.binds(claims, calling_agent_id=None, fresh_fingerprint=_fp()) == ref.OTHER_AGENT
    other = ref.identity_fingerprint(seller="example-store.com", store_product_id="111", store_variant_id="223")
    assert ref.binds(claims, calling_agent_id="agent_0123456789abcdef", fresh_fingerprint=other) == ref.FINGERPRINT_CHANGED
    assert ref.binds(claims, calling_agent_id="agent_0123456789abcdef", fresh_fingerprint=_fp(), market="sg") == ref.MARKET_CHANGED
    assert ref.binds(claims, calling_agent_id="agent_0123456789abcdef", fresh_fingerprint=_fp(), market="us") == ref.OK


def test_fingerprint_is_identity_only():
    a = ref.identity_fingerprint(seller="https://www.shop.com/p", store_product_id=" 1 ", store_variant_id="2", handle="X")
    b = ref.identity_fingerprint(seller="shop.com", store_product_id="1", store_variant_id="2", handle="x")
    assert a == b and len(a) == 64
    assert a != ref.identity_fingerprint(seller="shop.com", store_product_id="1", store_variant_id="3", handle="x")
