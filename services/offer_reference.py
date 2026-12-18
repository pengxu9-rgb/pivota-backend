"""Signed offer references for a live seller's offer (ADR-029 Amendment 3, item 2). Mint and verify only.

WHY. Amendment 3 lets an agent buy a live seller inside the agent, on an automatic buyable rule. The item an
agent hands to `start_purchase` must be something WE served, not a raw store variant the agent typed: so the
backend mints one reference per served live offer, in the serving call, and `start_purchase` accepts a live
item only as that reference. This module is the reference itself. It does not serve, buy, or read anything.

THE TOKEN (this service signs AND verifies; the gateway only carries it):

    v1.<b64url(JSON claims)>.<b64url(HMAC-SHA256(secret, "offer_reference.v1." + part1))>

The existing v1 signed-claim format (services/offer_live_verification.py) with its own purpose label, so a
live-verification token can never be replayed as an offer reference or the other way round. base64url without
padding; the MAC is checked over the RECEIVED part1 bytes, in constant time, BEFORE the claims are parsed.

CLAIMS (all required, short keys; Amendment 3 item 2):

    v    1
    ag   the agent id the offer was served to (the bound agent)
    an   the anchor: our product key, or a partner line's fingerprint
    sd   the seller domain (bare host, lower case, no www.)
    pid  the store's product id
    vid  the store's variant id
    fp   the identity fingerprint of the door read the offer was built from (`identity_fingerprint`)
    m    the market, ISO-2 upper case
    c    the market's currency, ISO-4217 upper case
    up   the served unit price, in MINOR units (int > 0)
    ml   the match level: "confirmed" or "likely"
    st   when the offer was served (unix seconds)
    iat, exp   unix seconds; exp = iat + LIFETIME_SECONDS

KEY. One kept secret of the backend, OFFER_REFERENCE_SECRET (>= 32 bytes), and NOT on the gateway. The owner
creates its value; no session reads it. With no usable secret nothing is minted and every reference is refused,
so the lane is inert until the secret is provisioned.

AT PURCHASE every check is made again (signature and lifetime here; the bound agent, serve list, switches, pair,
admission and a fresh door read's fingerprint by the caller, with `binds`). Any failure is ONE public code,
`offer_no_longer_available` (PUBLIC_REFUSAL); the specific reason is for the log only.

Nothing here is stored and nothing reads this module yet: the serving call that mints and the start_purchase
path that verifies are separate changes, each behind its own switch.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

SECRET_ENV = "OFFER_REFERENCE_SECRET"
MIN_SECRET_BYTES = 32

#: The one public refusal for any reference that does not verify or no longer binds (Amendment 3 item 2).
PUBLIC_REFUSAL = "offer_no_longer_available"

_VERSION = "v1"
_MAC_DOMAIN = "offer_reference.v1."

#: Amendment 3 item 2: 15 minutes (starting value).
LIFETIME_SECONDS = 15 * 60
MAX_FUTURE_SKEW_SECONDS = 30
#: Per reference, in characters (ASCII).
MAX_TOKEN_CHARS = 4096

MATCH_LEVELS = frozenset({"confirmed", "likely"})

_B64URL_PART = re.compile(r"^[A-Za-z0-9_-]+$")
_MARKET = re.compile(r"^[A-Z]{2}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
_MAX_ID_CHARS = 256

# Verification reasons (log only; the caller answers PUBLIC_REFUSAL for every one but OK).
OK = "ok"
NO_SECRET = "no_secret"
NOT_A_STRING = "not_a_string"
TOO_LARGE = "too_large"
MALFORMED = "malformed"
BAD_MAC = "bad_mac"
MALFORMED_CLAIMS = "malformed_claims"
EXPIRED = "expired"
LIFETIME_TOO_LONG = "lifetime_too_long"
ISSUED_IN_FUTURE = "issued_in_future"
# Binding reasons (`binds`).
OTHER_AGENT = "other_agent"
FINGERPRINT_CHANGED = "fingerprint_changed"
MARKET_CHANGED = "market_changed"


@dataclass(frozen=True)
class OfferReferenceClaims:
    agent_id: str
    anchor: str
    seller_domain: str
    store_product_id: str
    store_variant_id: str
    fingerprint: str
    market: str
    currency: str
    unit_price_minor: int
    match_level: str
    served_at: int
    issued_at: int
    expires_at: int

    def wire(self) -> dict:
        """The claims as signed: short keys, in a fixed order."""
        return {
            "v": 1,
            "ag": self.agent_id,
            "an": self.anchor,
            "sd": self.seller_domain,
            "pid": self.store_product_id,
            "vid": self.store_variant_id,
            "fp": self.fingerprint,
            "m": self.market,
            "c": self.currency,
            "up": self.unit_price_minor,
            "ml": self.match_level,
            "st": self.served_at,
            "iat": self.issued_at,
            "exp": self.expires_at,
        }


def seller_domain(value: Any) -> str:
    """A bare lower-case host, www. dropped (www and apex are one store), as store_host in
    offer_live_verification."""
    raw = str(value or "").strip().lower()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    raw = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split("@")[-1].split(":")[0].strip(".")
    return raw[4:] if raw.startswith("www.") else raw


def identity_fingerprint(
    *, seller: Any, store_product_id: Any, store_variant_id: Any, handle: Any = None
) -> str:
    """A one-way fingerprint of a door read's identity fields: sha256 of one canonical form (ADR-031 Amendment
    4 item 3). Identity only: the seller domain, the store's product and variant ids and the product handle,
    never a price, stock, title or image, so a price change does not change it and a different item does."""
    canonical = json.dumps(
        [
            "offer_identity.v1",
            seller_domain(seller),
            str(store_product_id or "").strip(),
            str(store_variant_id or "").strip(),
            str(handle or "").strip().lower(),
        ],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def reference_secret(env: Optional[Mapping[str, str]] = None) -> Optional[bytes]:
    """The signing secret, or None when unset or shorter than MIN_SECRET_BYTES."""
    source = os.environ if env is None else env
    value = (source.get(SECRET_ENV) or "").strip().encode("utf-8")
    return value if len(value) >= MIN_SECRET_BYTES else None


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _mac(secret: bytes, part1: str) -> bytes:
    return hmac.new(secret, (_MAC_DOMAIN + part1).encode("ascii"), hashlib.sha256).digest()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _id_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= _MAX_ID_CHARS


def _claims_of(payload: Any) -> Optional[OfferReferenceClaims]:
    if not isinstance(payload, dict) or not _is_int(payload.get("v")) or payload.get("v") != 1:
        return None
    for key in ("ag", "an", "sd", "pid", "vid"):
        if not _id_str(payload.get(key)):
            return None
    if not isinstance(payload.get("fp"), str) or not _FINGERPRINT.match(payload["fp"]):
        return None
    if not isinstance(payload.get("m"), str) or not _MARKET.match(payload["m"]):
        return None
    if not isinstance(payload.get("c"), str) or not _CURRENCY.match(payload["c"]):
        return None
    if not _is_int(payload.get("up")) or payload["up"] <= 0:
        return None
    if payload.get("ml") not in MATCH_LEVELS:
        return None
    for key in ("st", "iat", "exp"):
        if not _is_int(payload.get(key)):
            return None
    return OfferReferenceClaims(
        agent_id=payload["ag"], anchor=payload["an"], seller_domain=payload["sd"],
        store_product_id=payload["pid"], store_variant_id=payload["vid"], fingerprint=payload["fp"],
        market=payload["m"], currency=payload["c"], unit_price_minor=payload["up"], match_level=payload["ml"],
        served_at=payload["st"], issued_at=payload["iat"], expires_at=payload["exp"],
    )


def mint_offer_reference(
    *,
    agent_id: str,
    anchor: str,
    seller: str,
    store_product_id: str,
    store_variant_id: str,
    fingerprint: str,
    market: str,
    currency: str,
    unit_price_minor: int,
    match_level: str,
    served_at: int,
    now: int,
    secret: Optional[bytes],
) -> Optional[str]:
    """A reference for one served live offer, or None when there is no usable secret or a claim is not
    well-formed (a served offer without a reference is simply not buyable inside the agent). Never raises."""
    try:
        if not secret or len(secret) < MIN_SECRET_BYTES:
            return None
        claims = OfferReferenceClaims(
            agent_id=str(agent_id or "").strip(),
            anchor=str(anchor or "").strip(),
            seller_domain=seller_domain(seller),
            store_product_id=str(store_product_id or "").strip(),
            store_variant_id=str(store_variant_id or "").strip(),
            fingerprint=str(fingerprint or "").strip().lower(),
            market=str(market or "").strip().upper(),
            currency=str(currency or "").strip().upper(),
            unit_price_minor=unit_price_minor,
            match_level=str(match_level or "").strip().lower(),
            served_at=served_at,
            issued_at=int(now),
            expires_at=int(now) + LIFETIME_SECONDS,
        )
        if _claims_of(claims.wire()) is None:
            return None
        part1 = _b64url_encode(json.dumps(claims.wire(), separators=(",", ":"), ensure_ascii=True).encode("ascii"))
        return f"{_VERSION}.{part1}.{_b64url_encode(_mac(secret, part1))}"
    except Exception:  # noqa: BLE001 -- no reference, never a failed serve
        return None


def verify_offer_reference(
    token: Any, *, now: float, secret: Optional[bytes]
) -> Tuple[Optional[OfferReferenceClaims], str]:
    """(claims, "ok") for a well-formed, correctly signed, unexpired reference; (None, reason) otherwise.
    Never raises. The reason is for the log; the public answer is always PUBLIC_REFUSAL."""
    try:
        if not secret or len(secret) < MIN_SECRET_BYTES:
            return None, NO_SECRET
        if not isinstance(token, str):
            return None, NOT_A_STRING
        if len(token) > MAX_TOKEN_CHARS:
            return None, TOO_LARGE
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _VERSION:
            return None, MALFORMED
        if not _B64URL_PART.match(parts[1]) or not _B64URL_PART.match(parts[2]):
            return None, MALFORMED
        if not hmac.compare_digest(_mac(secret, parts[1]), _b64url_decode(parts[2])):
            return None, BAD_MAC
        try:
            payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None, MALFORMED_CLAIMS
        claims = _claims_of(payload)
        if claims is None:
            return None, MALFORMED_CLAIMS
        if claims.expires_at <= now:
            return None, EXPIRED
        if claims.expires_at - claims.issued_at > LIFETIME_SECONDS:
            return None, LIFETIME_TOO_LONG
        if claims.issued_at > now + MAX_FUTURE_SKEW_SECONDS:
            return None, ISSUED_IN_FUTURE
        return claims, OK
    except Exception:  # noqa: BLE001 -- a malformed reference is "no reference"
        return None, MALFORMED


def binds(
    claims: OfferReferenceClaims, *, calling_agent_id: Any, fresh_fingerprint: Any, market: Any = None
) -> str:
    """Whether a verified reference still binds THIS purchase: OK, or the first reason it does not. The calling
    agent must be the bound one, and a fresh door read's fingerprint must equal the bound one. When the purchase
    names a market, it must be the reference's. The serve list, switches, pair, admission and proof state are
    the caller's checks (Amendment 3 items 2 and 5)."""
    if not isinstance(calling_agent_id, str) or not hmac.compare_digest(
        calling_agent_id.encode("utf-8"), claims.agent_id.encode("utf-8")
    ):
        return OTHER_AGENT
    if not isinstance(fresh_fingerprint, str) or fresh_fingerprint.strip().lower() != claims.fingerprint:
        return FINGERPRINT_CHANGED
    if market is not None and str(market).strip().upper() != claims.market:
        return MARKET_CHANGED
    return OK
