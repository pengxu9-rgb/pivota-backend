"""Pure checks for the internal VIC port. All references are synthetic."""

from dataclasses import FrozenInstanceError, replace

import pytest

from services.payment_orchestration.vic_provider import (
    Request,
    Response,
    checked_response,
    validate_request,
)

AUTH = "vault_" + "a" * 32
CHILD = "vault_" + "b" * 32
CHALLENGE = "vault_" + "c" * 32
CREATE = Request(
    operation="create", operation_id="vop_" + "1" * 32, authorization_id="vau_" + "2" * 32,
    agent_id="psa", owner_hash="3" * 64, card_ref="4" * 64, merchant="example.test",
    limit_minor=9000, currency="USD", expires_at=200,
    purchase_id="pp_" + "5" * 24, amount_minor=1500, facts_digest="6" * 64,
)
DRAW = replace(CREATE, operation="draw", operation_id="vop_" + "7" * 32,
               authorization_ref=AUTH, purchase_id="pp_" + "8" * 24, facts_digest="9" * 64)
REVOKE = replace(DRAW, operation="revoke", operation_id="vop_" + "a" * 32,
                 purchase_id=None, amount_minor=None, facts_digest=None)
FIRST = Response(CREATE, "issued", authorization_ref=AUTH, credential_ref=CHILD, passkey_verified=True)
NEXT = Response(DRAW, "issued", credential_ref=CHILD)
END = Response(REVOKE, "revoked", authorization_ref=AUTH)


@pytest.mark.parametrize("answer", [
    FIRST, NEXT, replace(NEXT, authorization_ref=AUTH), replace(NEXT, passkey_verified=True), END,
    Response(CREATE, "challenge", challenge_ref=CHALLENGE),
    Response(DRAW, "challenge", authorization_ref=AUTH, challenge_ref=CHALLENGE),
    Response(CREATE, "declined"), Response(DRAW, "declined", authorization_ref=AUTH),
    Response(REVOKE, "pending"), Response(DRAW, "unknown"),
])
def test_valid_observations(answer):
    assert validate_request(answer.request, now=199) is None
    assert checked_response(answer.request, answer, now=199) is answer


@pytest.mark.parametrize("field,value", [
    ("agent_id", "psa\n"), ("operation_id", "vop_bad"), ("operation", "charge"),
    ("authorization_id", AUTH), ("merchant", "https://example.test"),
    ("merchant", "example.test/path"), ("merchant", "example.test."), ("merchant", "192.0.2.1"),
    ("merchant", "example..test"), ("merchant", "localhost"), ("merchant", "EXAMPLE.TEST"),
    ("limit_minor", 1499), ("limit_minor", 2**53), ("currency", "CAD"), ("currency", None),
    ("card_ref", "4242"), ("owner_hash", "unknown"), ("expires_at", False), ("expires_at", 1.2),
    ("purchase_id", "order"), ("amount_minor", True), ("amount_minor", 1500.0),
    ("amount_minor", 0), ("amount_minor", -1), ("facts_digest", None),
])
def test_malformed_request_or_observation_fails_closed(field, value):
    bad = replace(CREATE, **{field: value})
    with pytest.raises(ValueError):
        validate_request(bad, now=100)
    with pytest.raises(ValueError):
        checked_response(CREATE, replace(FIRST, request=bad), now=100)


@pytest.mark.parametrize("request_data", [
    replace(CREATE, authorization_ref=AUTH), replace(DRAW, authorization_ref=None),
    replace(DRAW, authorization_ref="raw_provider_id"), replace(REVOKE, authorization_ref=None),
    replace(REVOKE, amount_minor=0), replace(REVOKE, purchase_id=DRAW.purchase_id),
    replace(REVOKE, facts_digest=DRAW.facts_digest),
])
def test_reject_confused_operations(request_data):
    with pytest.raises(ValueError):
        validate_request(request_data, now=100)


@pytest.mark.parametrize("field,value", [
    ("operation_id", CREATE.operation_id), ("authorization_id", "vau_" + "f" * 32),
    ("purchase_id", CREATE.purchase_id), ("owner_hash", "f" * 64), ("card_ref", "f" * 64),
    ("agent_id", "other"), ("merchant", "other.test"), ("limit_minor", 9001),
    ("expires_at", 201), ("amount_minor", 1501), ("facts_digest", CREATE.facts_digest),
    ("authorization_ref", CHALLENGE),
])
def test_valid_but_unrelated_observation_has_no_authority(field, value):
    swapped = replace(DRAW, **{field: value})
    validate_request(swapped, now=100)
    with pytest.raises(ValueError):
        checked_response(DRAW, replace(NEXT, request=swapped), now=100)


@pytest.mark.parametrize("answer", [
    replace(FIRST, authorization_ref=None), replace(FIRST, passkey_verified=False),
    replace(FIRST, passkey_verified=1), replace(FIRST, status="paid"),
    replace(FIRST, authorization_ref="ptk_raw"), replace(FIRST, challenge_ref=CHALLENGE),
    replace(FIRST, credential_ref=AUTH), replace(NEXT, authorization_ref=CHALLENGE),
    replace(NEXT, credential_ref=AUTH), replace(NEXT, credential_ref="credential"),
    replace(NEXT, credential_ref=None), replace(NEXT, status="declined"),
    replace(END, authorization_ref=CHILD), replace(END, authorization_ref=None),
    replace(END, status="issued", credential_ref=CHILD), replace(END, request=DRAW),
    Response(DRAW, "pending", passkey_verified=True), Response(DRAW, "challenge"),
    Response(DRAW, "challenge", challenge_ref=AUTH),
    Response(CREATE, "challenge", challenge_ref="https://example.test/verify"),
    Response(CREATE, "declined", authorization_ref=AUTH),
    Response(REVOKE, "challenge", challenge_ref=CHALLENGE),
    Response(REVOKE, "unknown", challenge_ref=CHALLENGE),
])
def test_contradictory_or_untrusted_answers_must_be_reconciled(answer):
    with pytest.raises(ValueError):
        checked_response(answer.request, answer, now=100)


@pytest.mark.parametrize("answer", [FIRST, NEXT])
def test_expiry_blocks_dispatch_and_challenge_but_keeps_readback_and_revocation(answer):
    binding = answer.request
    with pytest.raises(ValueError):
        validate_request(binding, now=200)
    with pytest.raises(ValueError):
        checked_response(binding, Response(binding, "challenge", challenge_ref=CHALLENGE), now=200)
    validate_request(binding, now=201, reconciliation=True)
    assert checked_response(binding, answer, now=201) is answer
    validate_request(REVOKE, now=201)
    assert checked_response(REVOKE, END, now=201) is END


def test_aliases_are_private_and_errors_do_not_echo_payloads():
    for field in (AUTH, CHILD, CREATE.owner_hash, CREATE.card_ref):
        assert field not in repr(FIRST) + repr(CREATE)
    with pytest.raises(FrozenInstanceError):
        FIRST.status = "pending"
    with pytest.raises(ValueError) as error:
        checked_response(CREATE, {"secret": "sensitive"}, now=100)
    assert "sensitive" not in str(error.value)
    with pytest.raises(ValueError):
        validate_request(CREATE, now=True)
    with pytest.raises(ValueError):
        validate_request(CREATE, now=201, reconciliation="1")
