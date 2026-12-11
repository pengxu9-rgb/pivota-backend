"""The purchase door's request fingerprint: a KEYED hash, so a stored one is no fingerprint of the buyer.

`reap_agentic_purchase_keys.request_hash` (one key table, shared by the Reap and A2A rails through
`routes/agent_commerce_reap._request_hash`) is what turns a retry with the same idempotency key and a
different body into `409 idempotency_conflict`. Its input is the canonical request, and that includes the
buyer's email and shipping address. Until this module it was a bare sha256 of that JSON: anyone holding a
row and a guess (an email, a street) could confirm the guess offline, so the row was a stored copy of the
buyer's contact details in all but name. The owner's rule is that no buyer contact outlives its purchase.

THE STORED FORM, `h2:` + the first 61 hex of HMAC-SHA256(PURCHASE_REQUEST_HASH_KEY, domain || canonical).
64 characters, so it fits the existing VARCHAR(64) columns with no migration; 244 bits is far past any
collision concern for a per-(agent, buyer, key) comparison. Without the server key a stored value confirms
nothing. The prefix is the version: a value with it is keyed, a bare 64-hex value is the old unsalted form.

THE KEY, `PURCHASE_REQUEST_HASH_KEY`, read per call, at least 32 characters. Never logged, never in a
refusal. Rotating it makes every live key's stored value unverifiable (a same-body retry is then a 409
naming the purchase, never a second purchase): rotate only with no non-terminal purchase younger than the
retention window, or not at all.

KEY UNSET (or too short): FAIL CLOSED FOR NEW KEYS ONLY. `fingerprint()` still returns a value carrying the
old unsalted digest, so a retry of a key written before this change is judged exactly as before (replay or
conflict) and recovery of such a key still answers. What it cannot do is produce a value to WRITE, nor
judge a retry of a keyed row: both raise `FingerprintKeyUnavailable`, which the routes answer as
`503 request_fingerprint_unavailable` BEFORE any write. The other two shapes were refused: falling back to
the unsalted hash is the defect itself, and dropping the contact fields from the hash would let a retry
that changed the address replay a purchase shipping somewhere else (the failure the column exists to stop).

COMPATIBILITY: `matches()` compares a stored `h2:` value against the keyed digest, and a stored bare 64-hex
value against the unsalted digest. Nothing ever writes the unsalted digest again (`is_writable`, enforced at
the one writer, `routes.agent_commerce_reap._write_idempotency_key`).

SPENT: after the retention window (db/purchase_key_retention.py) a key whose purchase is terminal, or that
never opened one, keeps its row -- the row is what stops a second purchase under the same key -- but its
`request_hash` becomes `SPENT`, which matches nothing: any retry is then `409 idempotency_key_spent` (never
`idempotency_conflict`, whose remedy, resend the original body, could not succeed), naming the purchase when
the key opened one.

THE ONE EXCEPTION, KEPT ON PURPOSE: an operator's retirement (services/reap_unopened_attempt). Its two fence
rows (`refused:attempt_retired:<receipt>`) and its receipt row in `reap_unopened_attempt_retirements`
(`native_request_hash`, `cart_request_hash`) are never spent: recovery of a retired attempt re-checks the
fence against the receipt and the request, and spending either side would make a retired attempt
unrecoverable (and a deleted fence would revive it). Fences written since this change hold the keyed form, so
they confirm nothing without the key; fences written before it keep their unsalted digests until a
reviewed one-off re-keys them. The operator's retire flow computes the keyed form, so it needs
PURCHASE_REQUEST_HASH_KEY mounted where it runs (docs/runbooks/reap_agentic_purchase.md).

AT BOOT: `report_key_at_boot()` (main.app_lifespan) prints the missing-key ERROR once at startup, by name only,
so a deploy without the key says so before its first purchase is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

KEY_ENV = "PURCHASE_REQUEST_HASH_KEY"
MIN_KEY_CHARS = 32

#: The version prefix of a keyed value. A stored value without it is the pre-change unsalted form.
PREFIX = "h2:"
_DIGEST_HEX = 64 - len(PREFIX)
#: Domain separation: this key signs nothing else, and no other HMAC in the codebase can collide with it.
_DOMAIN = b"pivota/purchase-request-fingerprint/v2\x00"

KEYED_RE = re.compile(r"h2:[0-9a-f]{%d}" % _DIGEST_HEX)
LEGACY_RE = re.compile(r"[0-9a-f]{64}")

#: What a retired fingerprint is overwritten with: neither keyed nor hex, so it matches no request.
SPENT = "spent:v1"

#: The wire code (503) when a new key cannot be written or a keyed row cannot be judged.
REFUSAL = "request_fingerprint_unavailable"


class FingerprintKeyUnavailable(RuntimeError):
    """PURCHASE_REQUEST_HASH_KEY is unset or too short: no keyed value can be made."""


class RequestFingerprint(str):
    """The keyed value (the str itself; empty when no key is configured) plus the unsalted digest that
    is ONLY compared against rows written before the change, never stored."""

    keyed: Optional[str]
    legacy_sha256: str

    def __new__(cls, keyed: Optional[str], legacy_sha256: str) -> "RequestFingerprint":
        obj = super().__new__(cls, keyed or "")
        obj.keyed = keyed
        obj.legacy_sha256 = legacy_sha256
        return obj


_reported_missing = False


def _key() -> Optional[bytes]:
    global _reported_missing
    raw = (os.getenv(KEY_ENV) or "").strip()
    if len(raw) >= MIN_KEY_CHARS:
        return raw.encode("utf-8")
    if not _reported_missing:
        _reported_missing = True
        # The name and the rule only: never the value, nor its length.
        logger.error("%s is unset or shorter than %d characters: new purchase keys are refused (503 %s)",
                     KEY_ENV, MIN_KEY_CHARS, REFUSAL)
    return None


def key_configured() -> bool:
    return _key() is not None


def report_key_at_boot() -> bool:
    """The readiness line: one ERROR at startup, naming the env var (never its value or length), when the key
    is unset or too short; nothing when it is usable. True when usable. Never raises, never refuses the boot:
    without the key only NEW purchase keys are refused (503), and every other route keeps serving."""
    global _reported_missing
    _reported_missing = False
    return _key() is not None


def fingerprint(canonical: str) -> RequestFingerprint:
    """Both forms of one canonical request. The keyed one is None when no usable key is configured."""
    data = canonical.encode("utf-8")
    key = _key()
    keyed = None
    if key is not None:
        keyed = PREFIX + hmac.new(key, _DOMAIN + data, hashlib.sha256).hexdigest()[:_DIGEST_HEX]
    return RequestFingerprint(keyed, hashlib.sha256(data).hexdigest())


def is_writable(value: Any) -> bool:
    """The only shape any writer may store: a keyed value (never the unsalted digest, never SPENT)."""
    return isinstance(value, str) and KEYED_RE.fullmatch(value) is not None


def require_keyed(value: Any) -> str:
    """The value to WRITE for this request, or `FingerprintKeyUnavailable`."""
    keyed = getattr(value, "keyed", value)
    if not is_writable(keyed):
        raise FingerprintKeyUnavailable(REFUSAL)
    return str(keyed)


def matches(stored: Any, request: Any) -> bool:
    """Is `stored` (a key row's value) the fingerprint of `request`?

      * `h2:` row: the keyed digest, compared in constant time. With no key configured this cannot be
        judged either way, so `FingerprintKeyUnavailable` (never a guess: a False here would be a 409 for
        the caller's own same-body retry, a True a replay of a body nobody compared).
      * bare 64-hex row (written before the change): the unsalted digest. Only a `RequestFingerprint`
        carries one; a plain string (a stored value compared with a stored value) is compared as is.
      * anything else (SPENT, empty, damaged): no request matches it.
    """
    stored = str(stored or "")
    if stored.startswith(PREFIX):
        keyed = getattr(request, "keyed", request)
        if keyed is None:
            raise FingerprintKeyUnavailable(REFUSAL)
        return KEYED_RE.fullmatch(stored) is not None and _same(stored, str(keyed))
    if LEGACY_RE.fullmatch(stored):
        legacy = request.legacy_sha256 if isinstance(request, RequestFingerprint) else str(request or "")
        return _same(stored, legacy)
    return False


def _same(a: str, b: str) -> bool:
    """Constant time, over bytes (`compare_digest` refuses a non-ASCII str)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
