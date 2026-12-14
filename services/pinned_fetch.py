"""One pinned HTTPS GET of a URL someone else picked: the sandbox provision service's JWKS fetch, and
production's use-time fetch of a registered buyer-token issuer's JWKS (services/agent_user_jwt.py).

Design: the sandbox portal provisioning design, rev 2.3, section 4.1 "The JWKS fetch from the sandbox" [C2],
and build note 10 (a)/(b). The URL is treated as hostile: a developer typed it, and the name's DNS can change
after it was registered.

TWO MODES, chosen by the caller with the required ``refuse_prod_targets`` argument (never read from the
environment, so a misconfigured env cannot switch a caller from one mode to the other):

  * ``refuse_prod_targets=True``: the sandbox's ``issuer.put`` (routes/sandbox_provision.py). Everything below
    applies, including the two "do not reach production from the sandbox" rules: the prod-reference HOST rule
    and the refused load-balancer DIGEST list.
  * ``refuse_prod_targets=False``: production web's federated-issuer fetch. Every name, address, connect and cap
    rule below applies; the two prod rules do not. In production a legitimately registered issuer may serve its
    JWKS from a Pivota or AgenPaz host behind production's own load balancer: that is a public address reached
    from production itself, not an internal one, so refusing it would break a working issuer and protect
    nothing.

NAME CHECKS
  * ``https`` only, port 443 (absent or written as 443), no userinfo, no IP literal, an ASCII DNS name of the
    usual shape (no ``localhost``, ``*.local``, ``*.internal``, ``*.localhost``).
  * [prod rule] The host goes through ``config.sandbox_guard.names_prod_reference``: no host under Pivota's,
    AgenPaz's or Reap's zones that is not a sandbox host, no Railway host, no prod or staging project name.

ADDRESS CHECKS (the name is resolved ONCE)
  * Every address must be public: ``is_global`` and none of private, loopback, link-local (169.254.0.0/16, the
    metadata server), multicast, reserved, unspecified, CGNAT (100.64.0.0/10) or IPv6 ULA (fc00::/7).
  * IPv6 that carries an IPv4 address is refused whatever that address is: IPv4-mapped (``::ffff:0:0/96``),
    IPv4-compatible (``::/96``), 6to4 (``2002::/16``), Teredo (``2001::/32``) and NAT64 (``64:ff9b::/96``,
    ``64:ff9b:1::/48``).
  * [prod rule] Every address is also checked against the refused load-balancer digests (below): the salted
    scrypt digests of production's and staging's public load-balancer addresses. Name rules alone do not stop a
    foreign name that points at prod.
  * One bad address refuses the name, whatever the others are. More than MAX_ADDRESSES refuses it too.

CONNECT
  * To a checked address, by number, with TLS SNI and the ``Host`` header set to the name and the certificate
    checked against the name. There is no second lookup, so a rebinding answer cannot move the connection after
    the checks. The addresses are tried in the resolver's order; only a failure to CONNECT (TCP or TLS, before
    any request byte is sent) moves on to the next checked address, each attempt but the last capped at
    CONNECT_ATTEMPT_SECONDS.
  * No redirect is followed (any status outside 2xx is a failure), no proxy is read from the environment, no
    compressed body is accepted (``Accept-Encoding: identity``; a ``Content-Encoding`` other than identity is a
    failure), HTTP/1.1 only.

CAPS
  * One deadline for everything: resolve, connect, TLS, request and the whole body. DEADLINE_SECONDS (5 s)
    unless the caller passes a shorter or longer one (at most MAX_DEADLINE_SECONDS).
  * The body is capped while it streams, at MAX_BODY_BYTES (64 KiB) unless the caller passes another cap (at
    most MAX_BODY_BYTES_LIMIT): a declared ``Content-Length`` over the cap fails before reading, and a body
    without one fails at the first byte past it.
  * Every failure raises the same :class:`PinnedFetchRefused` with the same message. Its ``reason`` is for logs
    and tests only: it is never sent back to the caller (an endpoint that says WHY a fetch failed is an oracle
    on whatever the URL reached).

THE REFUSED LOAD-BALANCER DIGESTS (design 10 b). The repository is public, so production's and staging's
load-balancer addresses are never written here, only their digests: ``lb_ip_digest(ip)`` = scrypt(the canonical
(compressed) text of the address, salt LB_IP_SALT, N=2^14, r=8, p=1, 32 bytes) as 64 lowercase hex characters,
the same construction as the gateway's refused-project digests (PIVOTA-Agent src/config/sandbox.js
``projectPartDigest``) with its own salt. The list in force is REFUSED_LB_IP_DIGESTS (in code, normally empty)
merged with the env setting SANDBOX_REFUSED_LB_IP_DIGESTS: comma-separated digests, each exactly 64 lowercase
hex characters; one malformed entry refuses every fetch in the prod-rule mode (and the provision service refuses
to start). Ops supply the setting, so no address enters the repository. To regenerate after an LB address
changes, an operator kit lists the global addresses of the prod and staging load balancers
(``gcloud compute addresses list --global`` in each project, an operator's read) and digests them locally:

    python -m services.pinned_fetch digest <address> [<address> ...]     (or the addresses on stdin)

which prints one digest per line, in input order (``| paste -sd, -`` gives the setting's value). Never commit
the addresses themselves.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import ipaddress
import logging
import os
import re
import socket
import ssl
import sys
from typing import FrozenSet, Iterable, List, Mapping, Optional, Sequence, TextIO, Tuple, Union
from urllib.parse import urlsplit

import httpcore

from config.sandbox_guard import names_prod_reference

logger = logging.getLogger(__name__)

DEADLINE_SECONDS = 5.0
MAX_DEADLINE_SECONDS = 30.0
#: Every connect attempt but the last (when a name has several checked addresses) gets at most this long.
CONNECT_ATTEMPT_SECONDS = 2.0
MAX_BODY_BYTES = 64 * 1024
MAX_BODY_BYTES_LIMIT = 1024 * 1024
MAX_URL_LENGTH = 2048
MAX_ADDRESSES = 16
OPAQUE_MESSAGE = "the URL could not be fetched"
USER_AGENTS = {True: b"pivota-sandbox-provision/1", False: b"pivota-jwks-fetch/1"}

LB_IP_SALT = b"pivota-sandbox-refused-lb-ip:v1"
LB_IP_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
#: The env setting ops fill with lb_ip_digest values (see the module docstring); merged with the tuple below.
REFUSED_LB_IP_DIGESTS_ENV = "SANDBOX_REFUSED_LB_IP_DIGESTS"
#: In-code digests (lb_ip_digest) of production's and staging's public load-balancer addresses. Normally empty:
#: ops supply the list through REFUSED_LB_IP_DIGESTS_ENV. While both are empty, the name and range rules are the
#: whole check and a foreign name pointing at a prod LB address is NOT refused; the provision service therefore
#: refuses to start enabled with an empty list (routes/sandbox_provision.check_start_settings).
REFUSED_LB_IP_DIGESTS: Tuple[str, ...] = ()
DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")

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


# --- the refused load-balancer digests ------------------------------------------------------------------------


@functools.lru_cache(maxsize=1024)
def _digest_of_canonical(canonical: str) -> str:
    return hashlib.scrypt(canonical.encode("ascii"), salt=LB_IP_SALT, **LB_IP_SCRYPT).hex()


def lb_ip_digest(ip: str) -> str:
    """The salted scrypt digest (64 lowercase hex) of one address, in its canonical (compressed) text form."""
    return _digest_of_canonical(str(ipaddress.ip_address(ip)))


def refused_lb_ip_digests(env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """REFUSED_LB_IP_DIGESTS merged with the env setting's comma-separated digests. Blank items are skipped; any
    other item that is not exactly 64 lowercase hex characters raises ValueError, whose text names the setting
    and the entry's position, never a value."""
    env = os.environ if env is None else env
    out = set(REFUSED_LB_IP_DIGESTS)
    for position, item in enumerate((env.get(REFUSED_LB_IP_DIGESTS_ENV) or "").split(","), start=1):
        item = item.strip()
        if not item:
            continue
        if not DIGEST_RE.match(item):
            raise ValueError("%s entry %d is not a 64-character lowercase hex lb_ip_digest"
                             % (REFUSED_LB_IP_DIGESTS_ENV, position))
        out.add(item)
    return frozenset(out)


# --- the URL --------------------------------------------------------------------------------------------------


def check_url(url: object, *, refuse_prod_targets: bool) -> Tuple[str, str]:
    """``(host, target)`` for a URL that passes the name checks, else :class:`PinnedFetchRefused`. No I/O.
    The prod-reference host rule applies only when ``refuse_prod_targets`` is True."""
    if not isinstance(refuse_prod_targets, bool):
        raise TypeError("refuse_prod_targets must be True or False")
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
    if refuse_prod_targets and names_prod_reference(host) is not None:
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


def _check_digests(addresses: List[str], refused: FrozenSet[str]) -> None:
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


async def resolve_public_addresses(host: str) -> List[str]:
    """The name's addresses from ONE resolver call, when every one passes the range rules (``check_addresses``);
    otherwise :class:`PinnedFetchRefused`. For a caller that pins its own connection to them (the Shop Pay rail's
    store calls, services/payment_orchestration/shop_pay_complete)."""
    return check_addresses(await _resolve(str(host or "").lower()))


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


async def _get(address: str, host: str, target: str, *, connect_timeout: float, timeout: float, max_bytes: int,
               user_agent: bytes) -> bytes:
    ip = ipaddress.ip_address(address)
    url = httpcore.URL(scheme=b"https", host=str(ip).encode("ascii"), port=443, target=target.encode("ascii"))
    timeouts = {"connect": connect_timeout, "read": timeout, "write": timeout, "pool": timeout}
    headers = [(b"Host", host.encode("ascii")), (b"Accept", b"application/json"),
               (b"Accept-Encoding", b"identity"), (b"User-Agent", user_agent), (b"Connection", b"close")]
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
                if not declared.isdigit() or int(declared) > max_bytes:
                    raise PinnedFetchRefused("too_large")
            body = bytearray()
            async for chunk in response.aiter_stream():
                body += chunk
                if len(body) > max_bytes:
                    raise PinnedFetchRefused("too_large")
            return bytes(body)


async def _get_first_reachable(addresses: Sequence[str], host: str, target: str, *, ends_at: float,
                               max_bytes: int, user_agent: bytes) -> bytes:
    """GET from the first checked address that accepts a connection. A connect failure (TCP or TLS: nothing of
    the request has been sent) moves on to the next checked address; any other failure ends the fetch."""
    loop = asyncio.get_running_loop()
    for index, address in enumerate(addresses):
        remaining = max(ends_at - loop.time(), 0.001)
        connect_timeout = remaining if index == len(addresses) - 1 else min(remaining, CONNECT_ATTEMPT_SECONDS)
        try:
            return await _get(address, host, target, connect_timeout=connect_timeout, timeout=remaining,
                              max_bytes=max_bytes, user_agent=user_agent)
        except (httpcore.ConnectError, httpcore.ConnectTimeout):
            continue
    raise PinnedFetchRefused("connect_failed")


async def _fetch(url: str, *, refuse_prod_targets: bool, deadline: float, max_bytes: int) -> bytes:
    ends_at = asyncio.get_running_loop().time() + deadline
    host, target = check_url(url, refuse_prod_targets=refuse_prod_targets)
    refused: FrozenSet[str] = frozenset()
    if refuse_prod_targets:
        try:
            refused = refused_lb_ip_digests()
        except ValueError:
            raise PinnedFetchRefused("digest_setting") from None
    addresses = check_addresses(await _resolve(host))
    if refused:
        await asyncio.to_thread(_check_digests, addresses, refused)
    return await _get_first_reachable(addresses, host, target, ends_at=ends_at, max_bytes=max_bytes,
                                      user_agent=USER_AGENTS[refuse_prod_targets])


def _check_limits(deadline: Optional[float], max_bytes: Optional[int]) -> Tuple[float, int]:
    seconds = DEADLINE_SECONDS if deadline is None else deadline
    # NaN and infinity fail the range comparison too.
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= MAX_DEADLINE_SECONDS:
        raise ValueError("deadline must be a number of seconds in (0, %s]" % MAX_DEADLINE_SECONDS)
    cap = MAX_BODY_BYTES if max_bytes is None else max_bytes
    if isinstance(cap, bool) or not isinstance(cap, int) or not 0 < cap <= MAX_BODY_BYTES_LIMIT:
        raise ValueError("max_bytes must be an integer in (0, %d]" % MAX_BODY_BYTES_LIMIT)
    return float(seconds), cap


async def fetch(url: str, *, refuse_prod_targets: bool, deadline: Optional[float] = None,
                max_bytes: Optional[int] = None) -> bytes:
    """The body of one pinned GET of ``url`` (see the module docstring), or :class:`PinnedFetchRefused`.

    ``refuse_prod_targets`` is required: True adds the prod-reference host rule and the refused load-balancer
    digests (the sandbox), False leaves them out (production). ``deadline`` (seconds, default DEADLINE_SECONDS)
    bounds the whole fetch; ``max_bytes`` (default MAX_BODY_BYTES) caps the body. A bad ``deadline``,
    ``max_bytes`` or ``refuse_prod_targets`` is the caller's bug and raises ValueError / TypeError at once."""
    if not isinstance(refuse_prod_targets, bool):
        raise TypeError("refuse_prod_targets must be True or False")
    seconds, cap = _check_limits(deadline, max_bytes)
    try:
        return await asyncio.wait_for(
            _fetch(url, refuse_prod_targets=refuse_prod_targets, deadline=seconds, max_bytes=cap), timeout=seconds)
    except PinnedFetchRefused as exc:
        logger.info("pinned_fetch refused reason=%s", exc.reason)
        raise
    except asyncio.TimeoutError:
        logger.info("pinned_fetch refused reason=deadline")
        raise PinnedFetchRefused("deadline") from None
    except Exception as exc:  # noqa: BLE001 - one opaque failure, whatever went wrong
        logger.info("pinned_fetch refused reason=error type=%s", type(exc).__name__)
        raise PinnedFetchRefused("error") from None


# --- the digest command (no network) --------------------------------------------------------------------------


_USAGE = "usage: python -m services.pinned_fetch digest <address> [<address> ...]   (or the addresses on stdin)"


def main(argv: Optional[Sequence[str]] = None, *, stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None,
         stderr: Optional[TextIO] = None) -> int:
    """``digest``: print lb_ip_digest of each address given (argv, else whitespace- or comma-separated on stdin,
    ``#`` starting a comment line), one per line in input order. Reads nothing else and makes no connection.
    A value that is not an IP address stops it with exit 2 and the item's position (the value is not echoed)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if not argv or argv[0] != "digest":
        print(_USAGE, file=stderr)
        return 2
    items = argv[1:]
    if not items:
        items = [token for line in stdin.read().splitlines() if not line.lstrip().startswith("#")
                 for token in line.replace(",", " ").split()]
    if not items:
        print("no address given\n" + _USAGE, file=stderr)
        return 2
    addresses = []
    for position, item in enumerate(items, start=1):
        try:
            addr = ipaddress.ip_address(item)
        except ValueError:
            print("item %d is not an IP address" % position, file=stderr)
            return 2
        if address_refusal(addr) is not None:
            print("note: item %d is not a public address; the fetch refuses it before any digest" % position,
                  file=stderr)
        addresses.append(addr)
    for addr in addresses:
        print(lb_ip_digest(str(addr)), file=stdout)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main() and one subprocess test
    sys.exit(main())
