"""The ADR-033 seller key: the storefront's registrable domain (S1).

    seller_registrable_domain(x) = services.seller_identity.etld1(x), kept only when it passes
                                   services.seller_identity._plausible_registrable

exactly as `seller_identity.make_observed_retailer_id` takes it: `etld1` reduces a host or URL with
`brand_claim_service.normalize_host` (scheme, user info, port and path removed, lower case, one leading "www."
removed) and the curated `brand_claim_service._PUBLIC_SUFFIXES`, so a tenant of a storefront platform
(`x.myshopify.com`) is its own registrable domain. The plausibility check turns the bare suffix an uncurated
country domain yields (`examplestore.com.vn` -> `com.vn`) into None, so one exclusion can never cover a whole registry.

Two refusals of its own, beyond etld1 (decided for phase 1 P1 on 2026-11-29), in both copies:
  * a curated public suffix given alone (`myshopify.com`, `co.uk`) is no seller and yields None;
  * an IP literal yields None. IPv4: a result whose last label is all digits. IPv6: bracketed, urllib refuses it or
    leaves "[" as the host; bare, the text before its first ":" has no ".". Either way there is no registrable domain.

The database copy is migration 303's `seller_registrable_domain(text)`; the suffix set and the generic
second-level labels are pinned in both by tests/test_seller_admission_keys.py.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from services.brand_claim_service import _PUBLIC_SUFFIXES, normalize_host
from services.seller_identity import _plausible_registrable, etld1

#: A last label of ASCII digits only: an IPv4 address, or no domain at all (no top-level domain is numeric).
_NUMERIC_LABEL = re.compile(r"[0-9]+")


def seller_registrable_domain(host_or_url: Any) -> Optional[str]:
    """The registrable domain of a host or URL, or None when it has none we can stand behind."""
    if not isinstance(host_or_url, str):
        return None
    try:
        registrable = etld1(host_or_url.strip().rstrip("."))
    except ValueError:  # urlparse refuses some netlocs (an unbalanced "[", for one)
        return None
    if not _plausible_registrable(registrable):
        return None
    if registrable in _PUBLIC_SUFFIXES or _NUMERIC_LABEL.fullmatch(registrable.rsplit(".", 1)[-1]):
        return None
    return registrable


def is_international_domain(value: Any) -> bool:
    """True when the host of `value` carries a non-ASCII character or an `xn--` (punycode) label.

    Amendment 3 item 8: this code keeps such a domain in Unicode, the gateway in punycode, and the database can
    convert neither, so an exclusion for one is refused in phase 1 until the key's form is chosen."""
    if not isinstance(value, str):
        return False
    try:
        host = normalize_host(value.strip())
    except ValueError:
        host = value.strip().lower()
    if any(ord(ch) > 127 for ch in host):
        return True
    return any(label.startswith("xn--") for label in host.split("."))
