"""The ADR-033 seller key: the storefront's registrable domain (S1).

    seller_registrable_domain(x) = the registrable domain of x, by services.seller_identity.etld1's rule, with
                                   SELLER_SUFFIXES as its suffix set, kept only when it is plausible, is not
                                   itself a suffix, has no all-digit last label, and is its own key

Step by step, as the database copy (migration 303's `seller_registrable_domain(text)`) does it:

  * the host (`seller_host`): trimmed, lower case, every backslash read as a slash, cut at the first "/", "?" or "#" of
    a URL, of a value starting "//", or of the value itself; user info and port off, trailing dots off, one leading
    "www." off. Not `brand_claim_service.normalize_host`, which other code uses and which keeps its own rules;
  * etld1's rule: three or more labels whose last two are a suffix -> the last three labels; else the last two.
    The suffix set is SELLER_SUFFIXES: `brand_claim_service._PUBLIC_SUFFIXES` plus the shared hosting platforms of
    `deal_code_capture_writer.EXTRA_SHARED_HOSTS` (mybigcommerce.com, square.site, github.io, ...), so a tenant
    of a shared platform keys to its own host and an exclusion of one tenant never covers the platform.
    `seller_identity.etld1` itself is NOT changed: seller ids are minted from it;
  * `seller_identity._plausible_registrable`: the first label is not a generic registry label (com, co, net, ...),
    so an uncurated country domain (`examplestore.com.pe` -> `com.pe`) yields None;
  * a suffix given alone (`myshopify.com`, `co.uk`, `mybigcommerce.com`) yields None: it is no seller;
  * a result whose last label is a number, decimal or 0x hexadecimal, yields None: an IPv4 address as a browser reads
    one, or no domain (no top-level domain is a number). An IPv6 address never gets this far;
  * a result with anything but a-z, 0-9, "-", "_" and "." yields None, every non-ASCII letter included, and
    so does one with an empty label: a WRONG key would stop a row from falling to its next address and its merchant id, and no key does not;
  * the result must be its own key (`f(f(x)) == f(x)`), else None. This is what lets migration 303's CHECK
    (`selling_domain = seller_registrable_domain(selling_domain)`) accept every key the function returns: junk
    such as "./" (which reduces to ".") and "x.www.test" (whose "www.test" would lose its "www.") yields None.

The suffix sets and the generic labels are pinned in both copies by tests/test_seller_admission_keys.py.
"""

from __future__ import annotations

import re
from typing import Any, FrozenSet, Optional

from services.brand_claim_service import _PUBLIC_SUFFIXES, is_valid_public_hostname
from services.deal_code_capture_writer import EXTRA_SHARED_HOSTS
from services.seller_identity import _plausible_registrable

#: The suffixes under which each registration is its own seller, for this key only.
SELLER_SUFFIXES: FrozenSet[str] = frozenset(_PUBLIC_SUFFIXES) | frozenset(EXTRA_SHARED_HOSTS)

#: A last label that is a number, as a browser reads one in an IPv4 address: decimal, or 0x hexadecimal (empty too).
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")


#: Length guards (phase 1 P3 review): the reduction's later steps are quadratic in the length of what they read (64K
#: characters took 6.4 s in the SQL copy). The host as first cut from the input (a URL's netloc, else the text before
#: the first '/') longer than MAX_EXTRACTED_HOST_CHARS has no key, before the user-info step and everything after it;
#: a reduced host longer than MAX_HOST_CHARS (DNS's limit) has none either. The input itself is not capped, so an
#: offer whose only address is a long URL keeps its key; the steps before the cut are linear. The SQL copy (migration
#: 303's seller_registrable_domain_step) holds the same two numbers at the same two points.
MAX_EXTRACTED_HOST_CHARS = 1024
MAX_HOST_CHARS = 253


#: Python's whitespace (str.strip's set) and the other ASCII control characters: trimmed from both ends of a value.
C0 = "".join(chr(c) for c in (*range(1, 9), *range(14, 28)))
_TRIM = "".join(chr(c) for c in (
    *range(9, 14), *range(28, 33), 0x85, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
)) + C0
_URL_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:")
_HOST_END = re.compile(r"[/?#]")
#: A label that starts "xn--", wherever a label can start.
_PUNYCODE = re.compile(r"(?:^|[^a-z0-9-])xn--")
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_.")


def seller_host(value: Any) -> Optional[str]:
    """The host the key is taken from, or None. Migration 303's step, step by step (its comment lists them). Not urllib:
    its rules move with the Python version, and it refuses netlocs the database copy does not."""
    if not isinstance(value, str):
        return None
    v = value.strip(_TRIM).rstrip(".").strip(_TRIM).lower().replace("\\", "/")
    if "://" in v:
        v = v.replace("\t", "").replace("\n", "").replace("\r", "")
        scheme = _URL_SCHEME.match(v)
        rest = v[scheme.end():] if scheme else v
        v = _HOST_END.split(rest[2:], maxsplit=1)[0] if rest.startswith("//") else ""
        if "[" in v or "]" in v:
            return None
    else:
        v = _HOST_END.split(v[2:] if v.startswith("//") else v, maxsplit=1)[0]
    if len(v) > MAX_EXTRACTED_HOST_CHARS:
        return None
    v = v.split("@")[-1].split(":")[0].rstrip(".")
    host = v[4:] if v.startswith("www.") else v
    if len(host) > MAX_HOST_CHARS:
        return None
    return host or None


def _registrable_step(value: Any) -> Optional[str]:
    host = seller_host(value)
    if not host or "." not in host:
        return None
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in SELLER_SUFFIXES:
        registrable = ".".join(labels[-3:])
    else:
        registrable = ".".join(labels[-2:])
    if not _plausible_registrable(registrable):
        return None
    if registrable in SELLER_SUFFIXES or _NUMERIC_LABEL.fullmatch(registrable.rsplit(".", 1)[-1]):
        return None
    # A wrong key stops a row from falling to its next address and its merchant id; no key does not (migration 303).
    if not _PLAIN.issuperset(registrable):
        return None
    # An empty label: every "x..com" would have the one key ".com". It can only be the first (migration 303 says why).
    if registrable.startswith("."):
        return None
    return registrable


def seller_registrable_domain(host_or_url: Any) -> Optional[str]:
    """The registrable domain of a host or URL, or None when it has none we can stand behind."""
    registrable = _registrable_step(host_or_url)
    if registrable is None or _registrable_step(registrable) != registrable:
        return None
    return registrable


def is_seller_suffix(value: Any) -> bool:
    """True when the host of `value` is itself a public suffix or a shared hosting platform (no seller)."""
    host = seller_host(value)
    return bool(host) and host in SELLER_SUFFIXES


def is_valid_seller_host(value: Any) -> bool:
    """True when the host of `value` is a well-formed public host name: labels of a-z, 0-9 and '-', 1 to 63
    characters, no leading or trailing '-', at least two labels, an alphabetic top-level domain
    (brand_claim_service.is_valid_public_hostname)."""
    host = seller_host(value)
    return bool(host) and is_valid_public_hostname(host)


def is_international_domain(value: Any) -> bool:
    """True when the host of `value` carries a non-ASCII character or an `xn--` (punycode) label.

    Amendment 3 item 8: this code keeps such a domain in Unicode, the gateway in punycode, and the database can
    convert neither, so an exclusion for one is refused in phase 1 until the key's form is chosen."""
    if not isinstance(value, str):
        return False
    # The same host the key is taken from; where there is none, the text itself, so nothing is let past for being odd.
    host = seller_host(value) or ""
    if "." not in host:
        host = value.strip(_TRIM).lower()
    return not host.isascii() or _PUNYCODE.search(host) is not None
