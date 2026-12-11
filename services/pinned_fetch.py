"""One pinned HTTPS GET of a caller-picked URL, for the sandbox provision service's JWKS fetch.

Design: reports/sandbox_portal_provisioning_design_2026_12_10.md rev 2.3, section 4.1 "The JWKS fetch from
the sandbox" [C2], and build note 10 (a)/(b). ``issuer.put`` fetches a URL that a portal developer typed, from
inside the sandbox's network, so the URL is treated as hostile:

NAME CHECKS
  * ``https`` only, port 443 (absent or written as 443), no userinfo, no IP literal, an ASCII DNS name of the
    usual shape (no ``localhost``, ``*.local``, ``*.internal``, ``*.localhost``).
  * The host goes through ``config.sandbox_guard.names_prod_reference``: no host under Pivota's, AgenPaz's or
    Reap's zones that is not a sandbox host, no Railway host, no prod or staging project name.

ADDRESS CHECKS (the name is resolved ONCE)
  * Every address must be public: ``is_global`` and none of private, loopback, link-local (169.254.0.0/16, the
    metadata server), multicast, reserved, unspecified, CGNAT (100.64.0.0/10) or IPv6 ULA (fc00::/7).
  * IPv6 that carries an IPv4 address is refused whatever that address is: IPv4-mapped (``::ffff:0:0/96``),
    IPv4-compatible (``::/96``), 6to4 (``2002::/16``), Teredo (``2001::/32``) and NAT64 (``64:ff9b::/96``,
    ``64:ff9b:1::/48``).
  * Every address is also checked against REFUSED_LB_IP_DIGESTS, the salted scrypt digests of production's and
    staging's public load-balancer addresses. Name rules alone do not stop a foreign name that points at prod.
  * One bad address refuses the name, whatever the others are. More than MAX_ADDRESSES refuses it too.

CONNECT
  * To the first resolved address, by number, with TLS SNI and the ``Host`` header set to the name and the
    certificate checked against the name. There is no second lookup, so a rebinding answer cannot move the
    connection after the checks.
  * No redirect is followed (any status outside 2xx is a failure), no proxy is read from the environment, no
    compressed body is accepted (``Accept-Encoding: identity``; a ``Content-Encoding`` other than identity is a
    failure), HTTP/1.1 only.

CAPS
  * DEADLINE_SECONDS (5 s) for everything: resolve, connect, TLS, request and the whole body.
  * The body is capped at MAX_BODY_BYTES (64 KiB) while it streams: a declared ``Content-Length`` over the cap
    fails before reading, and a body without one fails at the first byte past it.
  * Every failure raises the same :class:`PinnedFetchRefused` with the same message. Its ``reason`` is for logs
    and tests only: it is never sent back to the caller (an endpoint that says WHY a fetch failed is an oracle
    on whatever the URL reached).

THE DIGEST LIST (design 10 b). The repository is public, so production's and staging's load-balancer addresses
are not written here, only their digests: ``lb_ip_digest(ip)`` = scrypt(canonical address, salt LB_IP_SALT,
N=2^14, r=8, p=1, 32 bytes), the same construction as the gateway's refused-project digests
(PIVOTA-Agent src/config/sandbox.js ``projectPartDigest``) with its own salt. To regenerate after an LB address
changes: list the global addresses of the prod and staging load balancers (``gcloud compute addresses list
--global`` in each project, an operator's read), run ``python -c "from services.pinned_fetch import
lb_ip_digest; print(lb_ip_digest('<address>'))"`` for each, and replace REFUSED_LB_IP_DIGESTS. Never commit the
addresses themselves.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
import socket
import ssl
from typing import Iterable, List, Optional, Tuple, Union
from urllib.parse import urlsplit

import httpcore

from config.sandbox_guard import names_prod_reference

logger = logging.getLogger(__name__)

DEADLINE_SECONDS = 5.0
MAX_BODY_BYTES = 64 * 1024
MAX_URL_LENGTH = 2048
MAX_ADDRESSES = 16
OPAQUE_MESSAGE = "the URL could not be fetched"

LB_IP_SALT = b"pivota-sandbox-refused-lb-ip:v1"
LB_IP_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
#: scrypt digests (lb_ip_digest) of production's and staging's public load-balancer addresses. EMPTY until an
#: operator fills it (the module docstring says how): while it is empty, the name and range rules above are the
#: whole check, and a foreign name pointing at a prod LB address is NOT refused. Filling it is rollout step 4's
#: pre-deploy item.
REFUSED_LB_IP_DIGESTS: Tuple[str, ...] = ()

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(r"(?:%s\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z" % _HOST_LABEL)
_LOCAL_SUFFIXES = (".local", ".internal", ".localhost")

_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_ULA = ipaddress.ip_network("fc00::/7")

Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


class PinnedFetchRefused(Exception):
    """Every failure of :func:`fetch`. ``str()`` is the same for all of them; ``reason`` is for logs only."""

    def __init__(self, reason: str):
        super().__init__(OPAQUE_MESSAGE)
        self.reason = reason


def lb_ip_digest(ip: str) -> str:
    """The salted scrypt digest (hex) of one address, in its canonical (compressed) text form."""
    canonical = str(ipaddress.ip_address(ip)).encode("ascii")
    return hashlib.scrypt(canonical, salt=LB_IP_SALT, **LB_IP_SCRYPT).hex()


# --- the URL --------------------------------------------------------------------------------------------------


def check_url(url: object) -> Tuple[str, str]:
    """``(host, target)`` for a URL that passes the name checks, else :class:`PinnedFetchRefused`. No I/O."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH or not url.isascii():
        raise PinnedFetchRefused("bad_url")
    # ASCII already; no whitespace, control character, DEL or backslash anywhere (the request target is then
    # printable ASCII with no space, as HTTP/1.1 needs).
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url) or "\\" in url:
        raise PinnedFetchRefused("bad_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise PinnedFetchRefused("bad_url") from None
    if parts.scheme != "https":
        raise PinnedFetchRefused("not_https")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise PinnedFetchRefused("userinfo")
    if port is not None and port != 443:
        raise PinnedFetchRefused("port")
    host = (parts.hostname or "").lower()
    if not host:
        raise PinnedFetchRefused("bad_host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise PinnedFetchRefused("ip_literal")
    if host.startswith("[") or not _HOST_RE.match(host) or len(host) > 253:
        raise PinnedFetchRefused("bad_host")
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        raise PinnedFetchRefused("local_host")
    if names_prod_reference(host) is not None:
        raise PinnedFetchRefused("prod_reference")
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return host, target


# --- the addresses --------------------------------------------------------------------------------------------


def _parse_address(raw: str) -> Address:
    try:
        return ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        raise PinnedFetchRefused("bad_address") from None


def address_refusal(addr: Address) -> Optional[str]:
    """Why ``addr`` may not be connected to, or None. The range rules only (the digest list is separate)."""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None or addr.sixtofour is not None or addr.teredo is not None:
            return "embedded_v4"
        if addr in _IPV4_COMPATIBLE or any(addr in net for net in _NAT64):
            return "embedded_v4"
        if addr in _ULA:
            return "not_global"
    elif addr in _CGNAT:
        return "not_global"
    if not addr.is_global:
        return "not_global"
    if (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved
            or addr.is_unspecified or getattr(addr, "is_site_local", False)):
        return "not_global"
    return None


def check_addresses(raw: Iterable[str]) -> List[str]:
    """The resolved addresses, in answer order without repeats, when EVERY one passes the range rules;
    otherwise :class:`PinnedFetchRefused`. The digest list is checked by :func:`_check_digests`."""
    out: List[str] = []
    for item in raw:
        addr = _parse_address(item)
        reason = address_refusal(addr)
        if reason is not None:
            raise PinnedFetchRefused(reason)
        text = str(addr)
        if text not in out:
            out.append(text)
    if not out:
        raise PinnedFetchRefused("no_address")
    if len(out) > MAX_ADDRESSES:
        raise PinnedFetchRefused("too_many_addresses")
    return out


def _check_digests(addresses: List[str]) -> None:
    refused = frozenset(REFUSED_LB_IP_DIGESTS)
    if not refused:
        return
    for text in addresses:
        if lb_ip_digest(text) in refused:
            raise PinnedFetchRefused("refused_lb_address")


async def _resolve(host: str) -> List[str]:
    """The name's addresses, from ONE call to the system resolver."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.run_in_executor(
            None, lambda: socket.getaddrinfo(host, 443, 0, socket.SOCK_STREAM, socket.IPPROTO_TCP))
    except (OSError, UnicodeError):
        raise PinnedFetchRefused("resolve_failed") from None
    return [info[4][0] for info in infos if info and len(info) > 4 and info[4]]


# --- the connection -------------------------------------------------------------------------------------------


def _ssl_context() -> ssl.SSLContext:
    import certifi

    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _network_backend() -> httpcore.AsyncNetworkBackend:
    return httpcore.AnyIOBackend()


def _header(headers: List[Tuple[bytes, bytes]], name: bytes) -> List[bytes]:
    return [v.strip() for k, v in headers if k.lower() == name]


async def _get(address: str, host: str, target: str) -> bytes:
    ip = ipaddress.ip_address(address)
    url = httpcore.URL(scheme=b"https", host=str(ip).encode("ascii"), port=443, target=target.encode("ascii"))
    timeouts = {"connect": DEADLINE_SECONDS, "read": DEADLINE_SECONDS, "write": DEADLINE_SECONDS,
                "pool": DEADLINE_SECONDS}
    headers = [(b"Host", host.encode("ascii")), (b"Accept", b"application/json"),
               (b"Accept-Encoding", b"identity"), (b"User-Agent", b"pivota-sandbox-provision/1"),
               (b"Connection", b"close")]
    async with httpcore.AsyncConnectionPool(ssl_context=_ssl_context(), http1=True, http2=False, retries=0,
                                            max_connections=1, network_backend=_network_backend()) as pool:
        async with pool.stream("GET", url, headers=headers,
                               extensions={"sni_hostname": host, "timeout": timeouts}) as response:
            if not 200 <= response.status < 300:
                raise PinnedFetchRefused("status")
            encodings = _header(response.headers, b"content-encoding")
            if any(e.lower() not in (b"", b"identity") for e in encodings):
                raise PinnedFetchRefused("encoded_body")
            for declared in _header(response.headers, b"content-length"):
                if not declared.isdigit() or int(declared) > MAX_BODY_BYTES:
                    raise PinnedFetchRefused("too_large")
            body = bytearray()
            async for chunk in response.aiter_stream():
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    raise PinnedFetchRefused("too_large")
            return bytes(body)


async def _fetch(url: str) -> bytes:
    host, target = check_url(url)
    addresses = check_addresses(await _resolve(host))
    await asyncio.to_thread(_check_digests, addresses)
    return await _get(addresses[0], host, target)


async def fetch(url: str) -> bytes:
    """The body of one pinned GET of ``url`` (see the module docstring), or :class:`PinnedFetchRefused`."""
    try:
        return await asyncio.wait_for(_fetch(url), timeout=DEADLINE_SECONDS)
    except PinnedFetchRefused as exc:
        logger.info("pinned_fetch refused reason=%s", exc.reason)
        raise
    except asyncio.TimeoutError:
        logger.info("pinned_fetch refused reason=deadline")
        raise PinnedFetchRefused("deadline") from None
    except Exception as exc:  # noqa: BLE001 - one opaque failure, whatever went wrong
        logger.info("pinned_fetch refused reason=error type=%s", type(exc).__name__)
        raise PinnedFetchRefused("error") from None
