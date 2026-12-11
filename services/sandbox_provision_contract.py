"""The wire contract between production's portal and the sandbox's `provision` service.

Design: reports/sandbox_portal_provisioning_design_2026_12_10.md rev 2.3, sections 4.1 and 4.2.

Production signs every request with a Cloud KMS ES256 key; the sandbox verifies it against two pinned
public keys and nothing else. Both sides import THIS module, so the path, the claims and the body hash
can't drift apart. It has no I/O: signing takes a callable (KMS on production, a local key in tests),
verifying takes the pinned public keys.

Wire format
-----------
* ``POST {PATH_PREFIX}/{op}`` with the JSON body as bytes (production sends ``canonical_json(body)``),
  and ``Authorization: Bearer <compact JWS>``. ``GET {PATH_PREFIX}/healthz`` takes no token.
* JWS header: exactly ``{"alg": "ES256", "typ": "JWT"}`` plus an optional ``kid``. Any other ``alg``
  (``none``, ``HS256``, ``RS256``, ``ES384``...), a ``crit``, or a header that is not an object is refused.
  ``jku``/``jwk``/``x5u``/``x5c`` are refused too: only the pinned keys verify.
* Signature: raw ``r || s``, 64 bytes (RFC 7518 3.4), never DER.
* Claims: ``iss`` = ISSUER, ``aud`` = AUDIENCE (a string, not a list), ``iat`` and ``exp`` integers with
  0 < exp - iat <= MAX_LIFETIME_SECONDS, within MAX_SKEW_SECONDS of the verifier's clock; ``op`` = the
  route's op; ``body_sha256`` = sha256 hex of the exact body bytes; ``sub`` = the production portal user
  (``u:<user id>``); ``jti`` = 16..64 of ``[A-Za-z0-9_-]`` (migration 312's CHECK).

Every refusal raises :class:`TokenRefused` with a short code for logs. The HTTP answer for any of them
is one opaque 401; the code is never sent back and the token is never logged.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

ISSUER = "pivota-portal-production"
AUDIENCE = "pivota-sandbox-provision"
PATH_PREFIX = "/_provision/v1"
HEALTHZ_PATH = PATH_PREFIX + "/healthz"
AUTH_HEADER = "authorization"
BEARER = "Bearer "

OPS = ("agent.create", "key.list", "key.create", "key.revoke", "issuer.put", "issuer.delete", "readiness.get")
#: The ops that make something and take an idempotency_key (migration 312's provision_idempotency.op).
IDEMPOTENT_OPS = ("agent.create", "key.create")

MAX_BODY_BYTES = 16 * 1024
MAX_TOKEN_BYTES = 4096
MAX_LIFETIME_SECONDS = 60
MAX_SKEW_SECONDS = 30
TOKEN_LIFETIME_SECONDS = 50  # what production asks for; under MAX_LIFETIME_SECONDS

#: The limits (Peng, design section 9.3). The sandbox enforces them; production only shows them.
MAX_AGENTS_PER_OWNER = 3
MAX_ACTIVE_KEYS_PER_AGENT = 2
MAX_REQUESTS_PER_MINUTE = 30

JTI_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
SUB_RE = re.compile(r"^u:[1-9][0-9]{0,18}$")
AGENT_ID_RE = re.compile(r"^agent_[0-9a-f]{16}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")
TEST_KEY_RE = re.compile(r"^ak_test_[0-9a-f]{64}$")

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*$")
_ALLOWED_HEADER_KEYS = frozenset({"alg", "typ", "kid"})
_REQUIRED_CLAIMS = ("iss", "aud", "iat", "exp", "op", "body_sha256", "sub", "jti")


class TokenRefused(Exception):
    """A request token that does not verify. ``code`` is for logs only."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class VerifiedRequest:
    op: str
    sub: str
    jti: str
    iat: int
    exp: int


def op_path(op: str) -> str:
    if op not in OPS:
        raise ValueError("unknown provision op")
    return "%s/%s" % (PATH_PREFIX, op)


def canonical_json(obj: Any) -> bytes:
    """The bytes production sends and hashes: sorted keys, no spaces, UTF-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def request_fingerprint(op: str, agent_id: Optional[str] = None) -> str:
    """Design 4.1 [R]: sha256 of the canonical JSON of the op and the arguments that choose what is
    made. ``agent.create`` -> ``{"op":"agent.create"}`` (the name is left out on purpose);
    ``key.create`` -> ``{"op":"key.create","agent_id":...}``."""
    if op == "agent.create":
        doc = {"op": op}
    elif op == "key.create":
        if not AGENT_ID_RE.match(agent_id or ""):
            raise ValueError("key.create's fingerprint needs its agent_id")
        doc = {"op": op, "agent_id": agent_id}
    else:
        raise ValueError("only agent.create and key.create are fingerprinted")
    return hashlib.sha256(canonical_json(doc)).hexdigest()


def sub_for_user(user_id: int) -> str:
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("user_id must be a positive int")
    return "u:%d" % user_id


def new_jti() -> str:
    return secrets.token_urlsafe(24)  # 32 characters of [A-Za-z0-9_-]


# --- base64url --------------------------------------------------------------------------------------


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Strict: the unpadded url-safe alphabet only, and a length a real encoding can have."""
    if not isinstance(text, str) or not _B64URL_RE.match(text) or len(text) % 4 == 1:
        raise TokenRefused("bad_base64")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise TokenRefused("bad_base64") from None
    if b64url_encode(raw) != text:  # non-canonical trailing bits
        raise TokenRefused("bad_base64")
    return raw


# --- signatures ---------------------------------------------------------------------------------------


def der_to_raw(der: bytes) -> bytes:
    """A DER ECDSA signature (what Cloud KMS returns) as JWS's 64-byte r || s."""
    r, s = decode_dss_signature(der)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def raw_to_der(raw: bytes) -> bytes:
    if len(raw) != 64:
        raise TokenRefused("bad_signature_length")
    return encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))


def load_public_keys(pems: Sequence[str]) -> tuple:
    """The pinned verification keys: each an EC P-256 public key in PEM. Empty entries are skipped;
    anything else that is not a P-256 public key raises ValueError (a misconfigured slot is loud)."""
    keys = []
    for pem in pems:
        if not (pem or "").strip():
            continue
        key = serialization.load_pem_public_key(pem.strip().encode("ascii"))
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError("a pinned provision key is not an EC P-256 public key")
        keys.append(key)
    return tuple(keys)


def build_claims(*, op: str, sub: str, body: bytes, now: int, jti: Optional[str] = None,
                 lifetime: int = TOKEN_LIFETIME_SECONDS) -> dict:
    if op not in OPS:
        raise ValueError("unknown provision op")
    if not SUB_RE.match(sub or ""):
        raise ValueError("sub must be u:<user id>")
    jti = new_jti() if jti is None else jti
    if not JTI_RE.match(jti):
        raise ValueError("bad jti")
    if not 0 < lifetime <= MAX_LIFETIME_SECONDS:
        raise ValueError("bad lifetime")
    return {"iss": ISSUER, "aud": AUDIENCE, "iat": int(now), "exp": int(now) + lifetime, "op": op,
            "body_sha256": body_sha256(body), "sub": sub, "jti": jti}


def sign(claims: Mapping[str, Any], sign_der: Callable[[bytes], bytes], kid: Optional[str] = None) -> str:
    """A compact JWS over ``claims``. ``sign_der(signing_input)`` returns a DER ECDSA P-256/SHA-256
    signature of the bytes it is given (Cloud KMS asymmetricSign over their sha256 digest)."""
    header = {"alg": "ES256", "typ": "JWT"}
    if kid:
        header["kid"] = kid
    signing_input = (b64url_encode(canonical_json(header)) + "." + b64url_encode(canonical_json(dict(claims))))
    raw = der_to_raw(sign_der(signing_input.encode("ascii")))
    return signing_input + "." + b64url_encode(raw)


def _int_claim(claims: Mapping[str, Any], name: str) -> int:
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TokenRefused("bad_%s" % name)
    return value


def verify(token: Any, *, body: bytes, op: str, public_keys: Sequence[Any], now: int) -> VerifiedRequest:
    """The request's token, checked in the design's order: shape, signature against the pinned keys,
    then every claim. Touches nothing but its arguments."""
    if op not in OPS:
        raise TokenRefused("unknown_op")
    if not public_keys:
        raise TokenRefused("no_pinned_keys")
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_BYTES:
        raise TokenRefused("bad_token")
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenRefused("bad_token")
    try:
        header = json.loads(b64url_decode(parts[0]))
    except (ValueError, UnicodeDecodeError):
        raise TokenRefused("bad_header") from None
    if not isinstance(header, dict) or header.get("alg") != "ES256" or set(header) - _ALLOWED_HEADER_KEYS:
        raise TokenRefused("bad_header")
    if "typ" in header and header["typ"] != "JWT":
        raise TokenRefused("bad_header")
    der = raw_to_der(b64url_decode(parts[2]))
    signing_input = (parts[0] + "." + parts[1]).encode("ascii")
    for key in public_keys:
        try:
            key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
            break
        except InvalidSignature:
            continue
    else:
        raise TokenRefused("bad_signature")
    try:
        claims = json.loads(b64url_decode(parts[1]))
    except (ValueError, UnicodeDecodeError):
        raise TokenRefused("bad_claims") from None
    if not isinstance(claims, dict) or any(c not in claims for c in _REQUIRED_CLAIMS):
        raise TokenRefused("missing_claim")
    if claims["iss"] != ISSUER:
        raise TokenRefused("bad_iss")
    if claims["aud"] != AUDIENCE:
        raise TokenRefused("bad_aud")
    iat, exp = _int_claim(claims, "iat"), _int_claim(claims, "exp")
    if not 0 < exp - iat <= MAX_LIFETIME_SECONDS:
        raise TokenRefused("bad_lifetime")
    if iat > now + MAX_SKEW_SECONDS:
        raise TokenRefused("not_yet_valid")
    if exp <= now - MAX_SKEW_SECONDS:
        raise TokenRefused("expired")
    if claims["op"] != op:
        raise TokenRefused("wrong_op")
    if not isinstance(claims["body_sha256"], str) or claims["body_sha256"] != body_sha256(body):
        raise TokenRefused("body_mismatch")
    sub, jti = claims["sub"], claims["jti"]
    if not isinstance(sub, str) or not SUB_RE.match(sub):
        raise TokenRefused("bad_sub")
    if not isinstance(jti, str) or not JTI_RE.match(jti):
        raise TokenRefused("bad_jti")
    return VerifiedRequest(op=op, sub=sub, jti=jti, iat=iat, exp=exp)
