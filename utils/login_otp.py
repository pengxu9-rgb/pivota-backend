"""What `shop_login_otps.otp_code` holds: a keyed tag of the email login code, never the code.

The tag is an HMAC-SHA256 of the normalised email and the code under a key derived for this purpose only (an HMAC of a
fixed label under the JWT secret, read through require_jwt_secret(), which refuses a weak secret on a real server).
Rotating the JWT secret costs whoever holds an unused code one new code; it also ends every session.

The column is VARCHAR(12) and stays so: the tag is "h" plus the first 11 base64url characters of the MAC, 66 bits. A
tag never looks like a six-digit code, nor the reverse. The email is in the MAC, so a tag belongs to one email.

A row an older revision wrote is still accepted. A tag submitted as a code is refused. Keep the traffic switch short.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

from config.platform import is_production
from config.settings import require_jwt_secret, settings

# Colons and a space: no JWT signing input and no base64url payload this secret signs can spell it.
_KEY_LABEL = b"pivota accounts: login otp tag key: v1"

TAG_PREFIX = "h"
_TAG_BODY = 11
#: SQL LIKE pattern for a tag: "h" and exactly eleven more characters ("_" is LIKE's one-character wildcard).
TAG_LIKE = TAG_PREFIX + "_" * _TAG_BODY
_LEGACY_CODE = re.compile(r"[0-9]{6}")


def new_code() -> str:
    """A uniformly random code, 000000 through 999999, both included."""
    return f"{secrets.randbelow(1_000_000):06d}"


def refuse_fixed_code_in_production() -> None:
    """Called at boot: DEV_MODE is for dev, test and staging, and a production process refuses to come up with it."""
    if settings.dev_mode and is_production():
        raise RuntimeError(
            "Refusing to boot: DEV_MODE is on in production, which fixes the email login code. Unset DEV_MODE."
        )


def _key() -> bytes:
    return hmac.new(require_jwt_secret().encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()


def code_tag(email_normalized: str, code: str) -> str:
    """The 12 characters to store for `code` sent to `email_normalized`."""
    # surrogatepass: a lone surrogate in a submitted code must compare unequal, not raise.
    message = f"email\x00{email_normalized}\x00{code}".encode("utf-8", "surrogatepass")
    mac = hmac.new(_key(), message, hashlib.sha256).digest()
    return TAG_PREFIX + base64.urlsafe_b64encode(mac).decode("ascii")[:_TAG_BODY]


def code_matches(stored: str, *, email_normalized: str, code: str) -> bool:
    """True when `code` is the one `stored` was made from. Constant-time in the stored value.

    Anything but a tag or a legacy six-digit code (an emptied value, say) matches nothing.
    """
    stored = str(stored or "")
    if _LEGACY_CODE.fullmatch(stored):
        return hmac.compare_digest(stored.encode("ascii"), code.encode("utf-8", "surrogatepass"))
    if len(stored) != 1 + _TAG_BODY or not stored.startswith(TAG_PREFIX):
        return False
    return hmac.compare_digest(
        stored.encode("utf-8", "surrogatepass"),
        code_tag(email_normalized, code).encode("ascii"),
    )
