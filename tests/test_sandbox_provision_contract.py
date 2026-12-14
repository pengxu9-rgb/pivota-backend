"""services/sandbox_provision_contract.py: the signed-request contract between production and the sandbox's
provision service (design rev 2.3, 4.1-4.2). Each refusal is tested on its own, against a token that is
otherwise valid."""

import base64
import hashlib
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from services import sandbox_provision_contract as c

NOW = 1_800_000_000
BODY = c.canonical_json({"agent_id": "agent_0123456789abcdef", "idempotency_key": "app-1:first"})


def _key(curve=None):
    return ec.generate_private_key(curve or ec.SECP256R1())


def _pem(priv):
    return priv.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


def _signer(priv):
    return lambda data: priv.sign(data, ec.ECDSA(hashes.SHA256()))


PRIV = _key()
KEYS = c.load_public_keys([_pem(PRIV)])


def _token(priv=PRIV, *, op="key.create", body=BODY, now=NOW, **over):
    claims = c.build_claims(op=op, sub="u:42", body=body, now=now, jti="j" * 20)
    claims.update(over)
    for k in [k for k, v in over.items() if v is _DROP]:
        claims.pop(k)
    return c.sign(claims, _signer(priv))


_DROP = object()


def _raw_token(header, claims, priv=PRIV):
    si = c.b64url_encode(json.dumps(header).encode()) + "." + c.b64url_encode(json.dumps(claims).encode())
    return si + "." + c.b64url_encode(c.der_to_raw(priv.sign(si.encode(), ec.ECDSA(hashes.SHA256()))))


def _claims(**over):
    d = c.build_claims(op="key.create", sub="u:42", body=BODY, now=NOW, jti="j" * 20)
    d.update(over)
    return d


def _refused(code, token, **kw):
    args = dict(body=BODY, op="key.create", public_keys=KEYS, now=NOW)
    args.update(kw)
    with pytest.raises(c.TokenRefused) as e:
        c.verify(token, **args)
    assert e.value.code == code


def test_a_signed_request_verifies():
    v = c.verify(_token(), body=BODY, op="key.create", public_keys=KEYS, now=NOW)
    assert (v.op, v.sub, v.jti, v.exp - v.iat) == ("key.create", "u:42", "j" * 20, c.TOKEN_LIFETIME_SECONDS)


def test_the_second_pinned_slot_verifies_and_an_unpinned_key_does_not():
    other = _key()
    both = c.load_public_keys([_pem(other), _pem(PRIV)])
    assert c.verify(_token(), body=BODY, op="key.create", public_keys=both, now=NOW).sub == "u:42"
    _refused("bad_signature", _token(other))


def test_no_pinned_keys_refuses():
    _refused("no_pinned_keys", _token(), public_keys=())


@pytest.mark.parametrize("alg", ["none", "HS256", "RS256", "ES384", "es256", None])
def test_any_other_alg_is_refused(alg):
    h = {"typ": "JWT"} if alg is None else {"alg": alg, "typ": "JWT"}
    _refused("bad_header", _raw_token(h, _claims()))


@pytest.mark.parametrize("extra", [{"crit": ["exp"]}, {"jku": "https://x"}, {"jwk": {}}, {"x5u": "https://x"},
                                   {"x5c": []}, {"typ": "JOSE"}])
def test_header_extras_are_refused(extra):
    h = {"alg": "ES256", "typ": "JWT"}
    h.update(extra)
    _refused("bad_header", _raw_token(h, _claims()))


def test_header_with_kid_verifies():
    t = c.sign(_claims(), _signer(PRIV), kid="slot-1")
    assert c.verify(t, body=BODY, op="key.create", public_keys=KEYS, now=NOW).jti == "j" * 20


def test_a_hmac_token_keyed_with_the_public_pem_is_refused():
    # the classic alg-confusion attack: HS256 with the public key as the secret
    import hmac
    h = c.b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = c.b64url_encode(json.dumps(_claims()).encode())
    sig = hmac.new(_pem(PRIV).encode(), (h + "." + p).encode(), hashlib.sha256).digest()
    _refused("bad_header", h + "." + p + "." + c.b64url_encode(sig))


@pytest.mark.parametrize("token", ["", "a.b", "a.b.c.d", 7, None, "x" * (c.MAX_TOKEN_BYTES + 1)])
def test_malformed_tokens_are_refused(token):
    with pytest.raises(c.TokenRefused):
        c.verify(token, body=BODY, op="key.create", public_keys=KEYS, now=NOW)


def test_padded_or_standard_base64_is_refused():
    t = _token()
    h, p, s = t.split(".")
    _refused("bad_base64", h + "=." + p + "." + s)
    _refused("bad_base64", h + "." + p + "." + s[:-1] + "+")


def test_a_der_signature_on_the_wire_is_refused():
    t = _token()
    h, p, _ = t.split(".")
    der = PRIV.sign((h + "." + p).encode(), ec.ECDSA(hashes.SHA256()))
    _refused("bad_signature_length", h + "." + p + "." + c.b64url_encode(der))


def test_a_tampered_payload_is_refused_as_a_signature():
    h, p, s = _token().split(".")
    forged = c.b64url_encode(json.dumps(_claims(sub="u:43")).encode())
    _refused("bad_signature", h + "." + forged + "." + s)


@pytest.mark.parametrize("claim,code", [(k, "missing_claim") for k in
                                        ("iss", "aud", "iat", "exp", "op", "body_sha256", "sub", "jti")])
def test_each_missing_claim_is_refused(claim, code):
    claims = _claims()
    claims.pop(claim)
    _refused(code, _raw_token({"alg": "ES256", "typ": "JWT"}, claims))


@pytest.mark.parametrize("over,code", [
    ({"iss": "pivota-portal-staging"}, "bad_iss"),
    ({"aud": ["pivota-sandbox-provision"]}, "bad_aud"),
    ({"aud": "pivota-sandbox"}, "bad_aud"),
    ({"iat": "1800000000"}, "bad_iat"),
    ({"exp": True}, "bad_exp"),
    ({"exp": NOW + 61, "iat": NOW}, "bad_lifetime"),
    ({"exp": NOW, "iat": NOW}, "bad_lifetime"),
    ({"exp": NOW - 5, "iat": NOW}, "bad_lifetime"),
    ({"iat": NOW + 31, "exp": NOW + 60}, "not_yet_valid"),
    ({"iat": NOW - 80, "exp": NOW - 30}, "expired"),
    ({"op": "key.revoke"}, "wrong_op"),
    ({"body_sha256": hashlib.sha256(b"{}").hexdigest()}, "body_mismatch"),
    ({"body_sha256": None}, "body_mismatch"),
    ({"sub": "42"}, "bad_sub"),
    ({"sub": "u:0"}, "bad_sub"),
    ({"sub": 42}, "bad_sub"),
    ({"jti": "short"}, "bad_jti"),
    ({"jti": "a" * 65}, "bad_jti"),
    ({"jti": "has space here ok?"}, "bad_jti"),
])
def test_each_bad_claim_is_refused(over, code):
    _refused(code, _token(**over))


def test_skew_edges():
    # iat 30 s ahead is fine; exp 29 s ago is fine (skew 30)
    assert c.verify(_token(iat=NOW + 30, exp=NOW + 60), body=BODY, op="key.create", public_keys=KEYS, now=NOW)
    assert c.verify(_token(iat=NOW - 60, exp=NOW - 29), body=BODY, op="key.create", public_keys=KEYS, now=NOW)
    _refused("expired", _token(iat=NOW - 60, exp=NOW - 30))


def test_a_token_for_another_route_is_refused():
    _refused("wrong_op", _token(op="key.revoke"))


def test_the_body_must_be_the_exact_bytes_signed():
    reordered = json.dumps({"idempotency_key": "app-1:first", "agent_id": "agent_0123456789abcdef"}).encode()
    _refused("body_mismatch", _token(), body=reordered)


def test_load_public_keys_refuses_another_curve_and_skips_empty_slots():
    assert len(c.load_public_keys(["", "  ", _pem(PRIV)])) == 1
    with pytest.raises(ValueError):
        c.load_public_keys([_pem(_key(ec.SECP384R1()))])


def test_der_raw_round_trip():
    der = PRIV.sign(b"x", ec.ECDSA(hashes.SHA256()))
    raw = c.der_to_raw(der)
    assert len(raw) == 64 and c.raw_to_der(raw) == der


def test_request_fingerprint_matches_the_design():
    assert c.request_fingerprint("agent.create") == hashlib.sha256(b'{"op":"agent.create"}').hexdigest()
    assert c.request_fingerprint("key.create", "agent_0123456789abcdef") == hashlib.sha256(
        b'{"agent_id":"agent_0123456789abcdef","op":"key.create"}').hexdigest()
    assert c.request_fingerprint("key.create", "agent_0123456789abcdef") != c.request_fingerprint(
        "key.create", "agent_fedcba9876543210")
    with pytest.raises(ValueError):
        c.request_fingerprint("key.revoke")
    with pytest.raises(ValueError):
        c.request_fingerprint("key.create")


def test_build_claims_refuses_bad_inputs():
    for kw in ({"op": "agent.delete"}, {"sub": "42"}, {"jti": "x"}, {"lifetime": 61}, {"lifetime": 0}):
        args = dict(op="key.create", sub="u:1", body=b"{}", now=NOW)
        args.update(kw)
        with pytest.raises(ValueError):
            c.build_claims(**args)


def test_paths_and_ids():
    assert c.op_path("key.create") == "/_provision/v1/key.create"
    assert c.HEALTHZ_PATH == "/_provision/v1/healthz"
    with pytest.raises(ValueError):
        c.op_path("../admin")
    assert c.sub_for_user(42) == "u:42"
    for bad in (0, -1, True, "42"):
        with pytest.raises(ValueError):
            c.sub_for_user(bad)
    assert c.JTI_RE.match(c.new_jti())
    assert c.canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'.encode("utf-8")
