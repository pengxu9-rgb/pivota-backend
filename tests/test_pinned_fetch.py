"""services/pinned_fetch.py: the provision service's JWKS fetch (design rev 2.3, 4.1 [C2], build note 10 a/b).

Every test goes through the REAL resolver path: ``socket.getaddrinfo`` itself is stubbed for the test name (any
other name, the loopback the test server listens on included, gets the real answer), so the module's own
resolve-once code, its address rules and its digest check all run. ``is_global`` is never stubbed.

The connection is real too: a local TLS server with a certificate for the test name, and a network backend that
records the address the fetch asked to connect to and carries the bytes to the local server instead. The
server records the SNI name and the Host header it saw. Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import socket
import ssl

import httpcore
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from services import pinned_fetch as pf

NAME = "jwks.example.com"
URL = "https://%s/.well-known/jwks.json" % NAME
PUBLIC = "93.184.216.34"
PUBLIC_2 = "151.101.1.67"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
JWKS = b'{"keys":[{"kty":"EC","crv":"P-256","x":"x","y":"y"}]}'
#: Names under Pivota's and AgenPaz's zones that are not sandbox hosts: the prod-reference host rule refuses them in
#: the sandbox mode; production's mode fetches them. The test certificate names them too.
PROD_NAMES = ("jwks.pivota.cc", "api.pivota.cc", "id.agenpaz.com")


# --- a local TLS server for NAME ------------------------------------------------------------------------------


def _cert(tmp_path, names=(NAME,)):
    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pinned-fetch test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
          .not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    ca_path, cert_path, key_path = tmp_path / "ca.pem", tmp_path / "leaf.pem", tmp_path / "leaf.key"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return ca_path, cert_path, key_path


class Server:
    def __init__(self):
        self.mode = "ok"
        self.body = JWKS
        self.sni = []
        self.requests = []
        self.port = None
        self._server = None

    async def start(self, cert_path, key_path):
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(cert_path, key_path)
        ctx.sni_callback = lambda sslobj, name, _ctx: self.sni.append(name)
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=ctx)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers = [tuple(x.strip() for x in line.split(":", 1)) for line in lines[1:] if ":" in line]
            self.requests.append({"line": lines[0], "headers": headers})
            await self._respond(writer)
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _respond(self, writer):
        mode, body = self.mode, self.body
        if mode == "redirect":
            writer.write(b"HTTP/1.1 302 Found\r\nLocation: https://jwks.example.com/other\r\n"
                         b"Content-Length: 0\r\nConnection: close\r\n\r\n")
        elif mode == "chunked":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n"
                         b"Connection: close\r\n\r\n")
            for i in range(0, len(body), 4096):
                part = body[i:i + 4096]
                writer.write(b"%x\r\n%s\r\n" % (len(part), part))
                await writer.drain()
            writer.write(b"0\r\n\r\n")
        elif mode == "slow":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body))
            await writer.drain()
            for byte in body:
                writer.write(bytes([byte]))
                await writer.drain()
                await asyncio.sleep(0.2)
        elif mode == "declares_too_much":
            # Declares one byte past the cap, then sends nothing: only the declared length can refuse it in time.
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                         % (pf.MAX_BODY_BYTES + 1))
            await writer.drain()
            await asyncio.sleep(3)
        elif mode == "gzip":
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: %d\r\n"
                         b"Connection: close\r\n\r\n%s" % (len(body), body))
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                         b"Connection: close\r\n\r\n%s" % (len(body), body))
        await writer.drain()


class Dns:
    """Stubbed answers for the names a test sets; the real resolver for every other name."""

    def __init__(self):
        self.answers = {}
        self.calls = []
        self.real = socket.getaddrinfo

    def __call__(self, host, port, *args, **kwargs):
        if host in self.answers:
            self.calls.append(host)
            queue = self.answers[host]
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(answer, Exception):
                raise answer
            out = []
            for ip in answer:
                if ipaddress.ip_address(ip).version == 6:
                    out.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0)))
                else:
                    out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)))
            return out
        return self.real(host, port, *args, **kwargs)


@pytest.fixture
async def net(tmp_path, monkeypatch):
    ca_path, cert_path, key_path = _cert(tmp_path, names=(NAME,) + PROD_NAMES)
    server = Server()
    await server.start(cert_path, key_path)
    dns = Dns()
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    connected = []

    server.unreachable, server.blackholed, server.connect_timeouts = set(), set(), []

    class Redirecting(httpcore.AnyIOBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            connected.append((host, port))
            server.connect_timeouts.append(timeout)
            if host in server.unreachable:
                raise httpcore.ConnectError("connection refused")
            if host in server.blackholed:
                await asyncio.sleep(timeout)
                raise httpcore.ConnectTimeout("timed out")
            return await super().connect_tcp("127.0.0.1", server.port, timeout=timeout)

    monkeypatch.setattr(pf, "_network_backend", Redirecting)
    monkeypatch.setattr(pf, "_ssl_context", lambda: ssl.create_default_context(cafile=str(ca_path)))
    monkeypatch.setattr(pf, "REFUSED_LB_IP_DIGESTS", ())
    monkeypatch.delenv(pf.REFUSED_LB_IP_DIGESTS_ENV, raising=False)
    dns.answers[NAME] = [[PUBLIC]]
    try:
        yield server, dns, connected
    finally:
        await server.stop()


async def _refused(url=URL, *, refuse_prod_targets=True, **kwargs):
    with pytest.raises(pf.PinnedFetchRefused) as info:
        await pf.fetch(url, refuse_prod_targets=refuse_prod_targets, **kwargs)
    assert str(info.value) == pf.OPAQUE_MESSAGE  # one opaque message, whatever the reason
    return info.value.reason


# --- it works, pinned -----------------------------------------------------------------------------------------


async def test_a_public_name_is_fetched_from_its_one_resolved_address_with_sni_and_host(net):
    server, dns, connected = net
    assert await pf.fetch(URL, refuse_prod_targets=True) == JWKS
    assert dns.calls == [NAME]  # resolved once
    assert connected == [(PUBLIC, 443)]  # by number, the address that was checked
    assert server.sni == [NAME]
    (request,) = server.requests
    assert request["line"] == "GET /.well-known/jwks.json HTTP/1.1"
    hosts = [v for k, v in request["headers"] if k.lower() == "host"]
    assert hosts == [NAME]
    assert ("Accept-Encoding", "identity") in request["headers"]


async def test_a_query_string_is_kept(net):
    server, _, _ = net
    await pf.fetch(URL + "?v=2", refuse_prod_targets=True)
    assert server.requests[0]["line"] == "GET /.well-known/jwks.json?v=2 HTTP/1.1"


async def test_a_public_ipv6_answer_is_connected_by_number(net):
    _, dns, connected = net
    dns.answers[NAME] = [[PUBLIC_V6]]
    assert await pf.fetch(URL, refuse_prod_targets=True) == JWKS
    assert connected == [(PUBLIC_V6, 443)]


async def test_explicit_port_443_is_the_same_url(net):
    assert await pf.fetch("https://%s:443/.well-known/jwks.json" % NAME, refuse_prod_targets=True) == JWKS


async def test_a_rebinding_answer_cannot_move_the_connection(net):
    """First lookup public, second private: the fetch must still connect to the first (it never looks again)."""
    _, dns, connected = net
    dns.answers[NAME] = [[PUBLIC], ["127.0.0.1"]]
    assert await pf.fetch(URL, refuse_prod_targets=True) == JWKS
    assert dns.calls == [NAME]
    assert connected == [(PUBLIC, 443)]


async def test_the_certificate_is_checked_against_the_name(net, tmp_path):
    """The server's certificate names jwks.example.com only; another name pointing at it is refused at TLS."""
    _, dns, connected = net
    dns.answers["other.example.com"] = [[PUBLIC]]
    assert await _refused("https://other.example.com/jwks.json") == "connect_failed"
    assert connected == [(PUBLIC, 443)]


# --- name refusals (nothing resolved) -------------------------------------------------------------------------


@pytest.mark.parametrize("url,reason", [
    ("http://%s/jwks.json" % NAME, "not_https"),
    ("ftp://%s/jwks.json" % NAME, "not_https"),
    ("https://%s:8443/jwks.json" % NAME, "port"),
    ("https://%s:80/jwks.json" % NAME, "port"),
    ("https://user:pw@%s/jwks.json" % NAME, "userinfo"),
    ("https://user@%s/jwks.json" % NAME, "userinfo"),
    ("https://93.184.216.34/jwks.json", "ip_literal"),
    ("https://[2606:2800:220:1::1]/jwks.json", "ip_literal"),
    ("https://localhost/jwks.json", "bad_host"),
    ("https://metadata.google.internal/jwks.json", "local_host"),
    ("https://printer.local/jwks.json", "local_host"),
    ("https://jwks.pivota.cc/jwks.json", "prod_reference"),
    ("https://api.pivota.cc/jwks.json", "prod_reference"),
    ("https://x.staging.pivota.cc/jwks.json", "prod_reference"),
    ("https://id.agenpaz.com/jwks.json", "prod_reference"),
    ("https://jwks.up.railway.app/jwks.json", "prod_reference"),
    ("https://pivota-prod.example.com/jwks.json", "prod_reference"),
    ("https://2130706433/jwks.json", "bad_host"),
    ("https://0x7f.1/jwks.json", "bad_host"),
    ("https://jwks.example.com./jwks.json", "bad_host"),
    ("https://jwks.exämple.com/jwks.json", "bad_url"),
    ("https://jwks.example.com/a b", "bad_url"),
    ("https://jwks.example.com\\@evil.example/", "bad_url"),
    ("", "bad_url"),
    ("https://jwks.example.com/" + "a" * 2048, "bad_url"),
])
async def test_each_name_refusal_on_its_own(net, url, reason):
    _, dns, connected = net
    assert await _refused(url) == reason
    assert dns.calls == [] and connected == []


async def test_names_prod_reference_is_the_guards_public_rule():
    from config import sandbox_guard

    assert pf.names_prod_reference is sandbox_guard.names_prod_reference
    assert sandbox_guard._prod_reference_rule is sandbox_guard.names_prod_reference
    assert sandbox_guard.names_prod_reference("jwks.pivota.cc")
    assert sandbox_guard.names_prod_reference("sandbox.mcp.pivota.cc") is None


# --- address refusals (resolved once, never connected) --------------------------------------------------------


@pytest.mark.parametrize("answer,reason", [
    (["10.0.0.5"], "not_global"),
    (["172.16.4.4"], "not_global"),
    (["192.168.1.10"], "not_global"),
    (["100.64.1.1"], "not_global"),             # CGNAT
    (["169.254.169.254"], "not_global"),        # the metadata server
    (["127.0.0.1"], "not_global"),
    (["0.0.0.0"], "not_global"),
    (["224.0.0.251"], "not_global"),            # multicast
    (["240.0.0.1"], "not_global"),              # reserved
    (["192.0.2.10"], "not_global"),             # documentation
    (["fd00::1"], "not_global"),                # IPv6 ULA
    (["fe80::1"], "not_global"),                # link-local
    (["::1"], "embedded_v4"),                  # inside ::/96, refused before the loopback rule
    (["::ffff:10.0.0.1"], "embedded_v4"),       # IPv4-mapped, private inside
    (["::ffff:169.254.169.254"], "embedded_v4"),
    (["::ffff:93.184.216.34"], "embedded_v4"),  # mapped is refused whatever it carries
    (["2002:a00:1::1"], "embedded_v4"),         # 6to4 of 10.0.0.1
    (["2002:5db8:d822::1"], "embedded_v4"),     # 6to4 of a public v4: refused all the same
    (["64:ff9b::a00:1"], "embedded_v4"),        # NAT64 of 10.0.0.1
    (["64:ff9b:1::a9fe:a9fe"], "embedded_v4"),  # local-use NAT64 of 169.254.169.254
    (["2001:0:4136:e378:8000:63bf:3fff:fdd2"], "embedded_v4"),  # Teredo
    (["::a00:1"], "embedded_v4"),               # IPv4-compatible
])
async def test_each_address_refusal_on_its_own(net, answer, reason):
    _, dns, connected = net
    dns.answers[NAME] = [answer]
    assert await _refused() == reason
    assert dns.calls == [NAME] and connected == []


@pytest.mark.parametrize("bad", ["10.0.0.5", "169.254.169.254", "::ffff:10.0.0.1", "fd00::1"])
@pytest.mark.parametrize("position", [0, 1, 2])
async def test_one_bad_address_among_several_refuses_them_all(net, bad, position):
    _, dns, connected = net
    answer = [PUBLIC, PUBLIC_2]
    answer.insert(position, bad)
    dns.answers[NAME] = [answer]
    assert await _refused() in ("not_global", "embedded_v4")
    assert connected == []


async def test_too_many_addresses_is_refused(net):
    _, dns, connected = net
    dns.answers[NAME] = [["93.184.%d.1" % i for i in range(pf.MAX_ADDRESSES + 1)]]
    assert await _refused() == "too_many_addresses"
    assert connected == []


async def test_a_name_with_no_answer_is_refused(net):
    _, dns, connected = net
    dns.answers[NAME] = [socket.gaierror(socket.EAI_NONAME, "no such name")]
    assert await _refused() == "resolve_failed"
    dns.answers[NAME] = [[]]
    assert await _refused() == "no_address"
    assert connected == []


async def test_an_address_on_the_refused_list_is_refused_by_its_digest(net, monkeypatch):
    """A foreign name pointing at an address on the refused list: public, so only the digest list stops it.
    The listed address must be a globally routable one (a documentation range would be refused earlier, as
    not global); the test's own stand-in public address is used, not any real load balancer's."""
    _, dns, connected = net
    listed = PUBLIC_2
    monkeypatch.setattr(pf, "REFUSED_LB_IP_DIGESTS", (pf.lb_ip_digest(listed),))
    dns.answers[NAME] = [[PUBLIC, listed]]
    assert await _refused() == "refused_lb_address"
    assert connected == []
    dns.answers[NAME] = [[PUBLIC]]  # an address not on the list still fetches with the list in force
    assert await pf.fetch(URL, refuse_prod_targets=True) == JWKS


def test_the_digest_is_salted_scrypt_of_the_canonical_address():
    import hashlib

    want = hashlib.scrypt(b"2606:2800:220:1::1", salt=b"pivota-sandbox-refused-lb-ip:v1", n=16384, r=8, p=1,
                          dklen=32).hex()
    assert pf.lb_ip_digest("2606:2800:0220:0001:0000:0000:0000:0001") == want
    assert pf.LB_IP_SCRYPT == {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}


def test_no_plain_address_list_ships_only_digests():
    """Build note 10 b: the list holds 64-hex digests only, and the module says where they are regenerated."""
    import re
    from pathlib import Path

    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in pf.REFUSED_LB_IP_DIGESTS)
    source = Path(pf.__file__).read_text("utf-8")
    assert "gcloud compute addresses list" in source and "lb_ip_digest" in source


# --- response refusals ----------------------------------------------------------------------------------------


async def test_a_redirect_is_not_followed(net):
    server, _, _ = net
    server.mode = "redirect"
    assert await _refused() == "status"
    assert len(server.requests) == 1


@pytest.mark.parametrize("mode", ["ok", "chunked"])
async def test_a_body_of_64_kib_is_read_and_one_byte_more_is_refused(net, mode):
    server, _, _ = net
    server.mode = mode
    server.body = b"x" * pf.MAX_BODY_BYTES
    assert await pf.fetch(URL, refuse_prod_targets=True) == server.body
    server.body = b"x" * (pf.MAX_BODY_BYTES + 1)
    assert await _refused() == "too_large"
    assert pf.MAX_BODY_BYTES == 64 * 1024


async def test_a_declared_length_over_the_cap_is_refused_before_any_body_arrives(net):
    server, _, _ = net
    server.mode = "declares_too_much"
    assert await _refused() == "too_large"


async def test_a_compressed_body_is_refused(net):
    server, _, _ = net
    server.mode = "gzip"
    assert await _refused() == "encoded_body"


async def test_the_deadline_covers_the_whole_fetch(net, monkeypatch):
    server, _, _ = net
    server.mode = "slow"  # headers at once, then one byte every 0.2 s: no single read times out
    monkeypatch.setattr(pf, "DEADLINE_SECONDS", 0.6)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await _refused() == "deadline"
    assert loop.time() - started < 2.0


async def test_the_deadline_also_bounds_a_hung_resolver(net, monkeypatch):
    _, dns, _ = net
    import time

    def hang(host, port, *a, **k):
        if host == NAME:
            time.sleep(1.5)
        return dns(host, port, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", hang)
    monkeypatch.setattr(pf, "DEADLINE_SECONDS", 0.3)
    assert await _refused() == "deadline"


def test_the_shipped_deadline_is_five_seconds():
    assert pf.DEADLINE_SECONDS == 5.0



# --- the two modes: refuse_prod_targets -----------------------------------------------------------------------


async def test_the_mode_is_a_required_boolean(net):
    _, dns, connected = net
    with pytest.raises(TypeError):
        await pf.fetch(URL)  # no default: every caller says which mode it wants
    for bad in (None, 1, "true", "false"):
        with pytest.raises(TypeError):
            await pf.fetch(URL, refuse_prod_targets=bad)
        with pytest.raises(TypeError):
            pf.check_url(URL, refuse_prod_targets=bad)
    assert dns.calls == [] and connected == []


@pytest.mark.parametrize("host", PROD_NAMES)
async def test_production_mode_fetches_a_pivota_or_agenpaz_host_the_sandbox_mode_refuses(net, host):
    """A registered issuer may serve its JWKS from a Pivota or AgenPaz host: production fetches it (pinned, every
    address rule in force); the sandbox refuses the same URL by name, before any lookup."""
    server, dns, connected = net
    url = "https://%s/.well-known/jwks.json" % host
    dns.answers[host] = [[PUBLIC]]
    assert await _refused(url, refuse_prod_targets=True) == "prod_reference"
    assert dns.calls == [] and connected == []
    assert await pf.fetch(url, refuse_prod_targets=False) == JWKS
    assert dns.calls == [host] and connected == [(PUBLIC, 443)]
    assert server.sni == [host]
    assert ("User-Agent", "pivota-jwks-fetch/1") in server.requests[0]["headers"]


async def test_the_sandbox_mode_names_itself_in_the_user_agent(net):
    server, _, _ = net
    await pf.fetch(URL, refuse_prod_targets=True)
    assert ("User-Agent", "pivota-sandbox-provision/1") in server.requests[0]["headers"]


@pytest.mark.parametrize("url,reason", [
    ("http://%s/jwks.json" % NAME, "not_https"),
    ("https://%s:8443/jwks.json" % NAME, "port"),
    ("https://user@%s/jwks.json" % NAME, "userinfo"),
    ("https://93.184.216.34/jwks.json", "ip_literal"),
    ("https://localhost/jwks.json", "bad_host"),
    ("https://metadata.google.internal/jwks.json", "local_host"),
    ("https://jwks.example.com\\@evil.example/", "bad_url"),
])
async def test_production_mode_keeps_every_name_rule_but_the_prod_one(net, url, reason):
    _, dns, connected = net
    assert await _refused(url, refuse_prod_targets=False) == reason
    assert dns.calls == [] and connected == []


@pytest.mark.parametrize("answer,reason", [
    (["10.0.0.5"], "not_global"),
    (["100.64.1.1"], "not_global"),
    (["169.254.169.254"], "not_global"),
    (["127.0.0.1"], "not_global"),
    (["fd00::1"], "not_global"),
    (["::ffff:10.0.0.1"], "embedded_v4"),
    (["2002:a00:1::1"], "embedded_v4"),
    (["64:ff9b::a00:1"], "embedded_v4"),
    ([PUBLIC, "192.168.1.10"], "not_global"),
])
async def test_production_mode_keeps_every_address_rule(net, answer, reason):
    """The rebinding case production exists for: a registered name whose DNS now answers an internal address."""
    _, dns, connected = net
    dns.answers[NAME] = [answer]
    assert await _refused(refuse_prod_targets=False) == reason
    assert connected == []


async def test_production_mode_never_resolves_twice(net):
    _, dns, connected = net
    dns.answers[NAME] = [[PUBLIC], ["169.254.169.254"]]
    assert await pf.fetch(URL, refuse_prod_targets=False) == JWKS
    assert dns.calls == [NAME] and connected == [(PUBLIC, 443)]


async def test_the_digest_list_binds_the_sandbox_mode_only(net, monkeypatch):
    """Production's own load balancer is a public address production may reach (a first-party issuer's JWKS);
    the digest list exists to keep the SANDBOX away from it."""
    _, dns, connected = net
    monkeypatch.setenv(pf.REFUSED_LB_IP_DIGESTS_ENV, pf.lb_ip_digest(PUBLIC))
    assert await _refused(refuse_prod_targets=True) == "refused_lb_address"
    assert connected == []
    assert await pf.fetch(URL, refuse_prod_targets=False) == JWKS


async def test_a_malformed_digest_setting_refuses_every_sandbox_fetch_and_no_production_one(net, monkeypatch):
    _, dns, connected = net
    monkeypatch.setenv(pf.REFUSED_LB_IP_DIGESTS_ENV, "not-a-digest")
    assert await _refused(refuse_prod_targets=True) == "digest_setting"
    assert dns.calls == [] and connected == []
    assert await pf.fetch(URL, refuse_prod_targets=False) == JWKS


# --- the refused digests from the env -------------------------------------------------------------------------


D1 = pf.lb_ip_digest("192.0.2.1")
D2 = pf.lb_ip_digest("2001:db8::7")


def test_the_env_digests_merge_with_the_in_code_list(monkeypatch):
    monkeypatch.setattr(pf, "REFUSED_LB_IP_DIGESTS", (D1,))
    assert pf.refused_lb_ip_digests({}) == frozenset({D1})
    assert pf.refused_lb_ip_digests({pf.REFUSED_LB_IP_DIGESTS_ENV: " %s ,\n%s, " % (D2, D1)}) == frozenset({D1, D2})
    monkeypatch.setattr(pf, "REFUSED_LB_IP_DIGESTS", ())
    assert pf.refused_lb_ip_digests({pf.REFUSED_LB_IP_DIGESTS_ENV: ""}) == frozenset()
    assert pf.refused_lb_ip_digests({pf.REFUSED_LB_IP_DIGESTS_ENV: " , ,"}) == frozenset()
    assert pf.REFUSED_LB_IP_DIGESTS_ENV == "SANDBOX_REFUSED_LB_IP_DIGESTS"


def test_the_env_digests_are_read_from_the_process_env_by_default(monkeypatch):
    monkeypatch.setattr(pf, "REFUSED_LB_IP_DIGESTS", ())
    monkeypatch.setenv(pf.REFUSED_LB_IP_DIGESTS_ENV, D2)
    assert pf.refused_lb_ip_digests() == frozenset({D2})


@pytest.mark.parametrize("bad", [
    D1.upper(), D1[:-1], D1 + "0", "g" + D1[1:], "192.0.2.1", "2001:db8::7", D1[:32] + " " + D1[32:],
])
def test_each_malformed_digest_is_refused_by_position_never_by_value(bad):
    with pytest.raises(ValueError) as info:
        pf.refused_lb_ip_digests({pf.REFUSED_LB_IP_DIGESTS_ENV: "%s,%s" % (D1, bad)})
    message = str(info.value)
    assert "SANDBOX_REFUSED_LB_IP_DIGESTS entry 2 " in message
    assert bad not in message and D1 not in message


def test_the_digest_is_cached_and_still_canonical():
    pf._digest_of_canonical.cache_clear()
    first = pf.lb_ip_digest("2001:0db8:0000:0000:0000:0000:0000:0007")
    assert pf.lb_ip_digest("2001:db8::7") == first == D2
    assert pf._digest_of_canonical.cache_info().hits >= 1
    with pytest.raises(ValueError):
        pf.lb_ip_digest("not-an-address")


# --- the digest command ---------------------------------------------------------------------------------------


def _run_main(argv, stdin_text=""):
    import io

    out, err = io.StringIO(), io.StringIO()
    code = pf.main(argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_the_digest_command_prints_one_digest_per_address_in_order():
    code, out, err = _run_main(["digest", "2001:0db8::0007", "192.0.2.1"])
    assert code == 0
    assert out.splitlines() == [D2, D1]
    assert "192.0.2.1" not in err + out and "2001:db8" not in err + out


def test_the_digest_command_reads_stdin_when_no_address_is_given():
    code, out, _ = _run_main(["digest"], "# the prod LB\n192.0.2.1, 2001:db8::7\n\n  # staging\n")
    assert code == 0 and out.splitlines() == [D1, D2]


def test_the_digest_command_notes_a_non_public_address_but_still_digests_it():
    code, out, err = _run_main(["digest", "192.0.2.1"])
    assert code == 0 and out.splitlines() == [D1]
    assert "item 1 is not a public address" in err


def test_a_public_address_gets_no_note():
    code, out, err = _run_main(["digest", PUBLIC])
    assert code == 0 and out.splitlines() == [pf.lb_ip_digest(PUBLIC)] and err == ""


@pytest.mark.parametrize("argv,stdin_text", [
    ([], ""), (["hash", "192.0.2.1"], ""), (["digest"], ""), (["digest"], "# only a comment\n"),
    (["digest", "192.0.2.1", "example.com"], ""), (["digest", "192.0.2.300"], ""),
])
def test_the_digest_command_refuses_bad_input_without_echoing_it(argv, stdin_text):
    code, out, err = _run_main(argv, stdin_text)
    assert code == 2 and out == ""
    assert "example.com" not in err and "192.0.2.300" not in err


def test_the_digest_command_names_the_bad_item_by_position():
    code, _, err = _run_main(["digest", "192.0.2.1", "example.com"])
    assert code == 2 and "item 2 is not an IP address" in err


def test_the_digest_command_runs_as_a_module():
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(pf.__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_PROXY", "_proxy"))}
    env["PYTHONPATH"] = str(repo)
    out = subprocess.run([sys.executable, "-m", "services.pinned_fetch", "digest", "198.51.100.7"], cwd=str(repo),
                         env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.splitlines() == [pf.lb_ip_digest("198.51.100.7")]


# --- connect: the next checked address, only on a connect failure ---------------------------------------------


async def test_a_refused_connect_moves_on_to_the_next_checked_address(net):
    server, dns, connected = net
    dns.answers[NAME] = [[PUBLIC, PUBLIC_2]]
    server.unreachable.add(PUBLIC)
    assert await pf.fetch(URL, refuse_prod_targets=False) == JWKS
    assert connected == [(PUBLIC, 443), (PUBLIC_2, 443)]
    assert dns.calls == [NAME] and len(server.requests) == 1


async def test_a_blackholed_address_gets_the_attempt_cap_not_the_whole_deadline(net, monkeypatch):
    server, dns, connected = net
    monkeypatch.setattr(pf, "CONNECT_ATTEMPT_SECONDS", 0.2)
    dns.answers[NAME] = [[PUBLIC, PUBLIC_2]]
    server.blackholed.add(PUBLIC)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await pf.fetch(URL, refuse_prod_targets=False, deadline=3.0) == JWKS
    assert loop.time() - started < 2.0
    assert connected == [(PUBLIC, 443), (PUBLIC_2, 443)]
    first, last = server.connect_timeouts
    assert first == pytest.approx(0.2) and 2.0 < last <= 3.0  # the last attempt gets what is left


async def test_when_no_checked_address_connects_the_fetch_is_refused(net):
    server, dns, connected = net
    dns.answers[NAME] = [[PUBLIC, PUBLIC_2]]
    server.unreachable.update({PUBLIC, PUBLIC_2})
    assert await _refused(refuse_prod_targets=False) == "connect_failed"
    assert connected == [(PUBLIC, 443), (PUBLIC_2, 443)]


async def test_a_failure_after_connecting_does_not_try_another_address(net):
    server, dns, connected = net
    dns.answers[NAME] = [[PUBLIC, PUBLIC_2]]
    server.mode = "redirect"
    assert await _refused(refuse_prod_targets=False) == "status"
    assert connected == [(PUBLIC, 443)] and len(server.requests) == 1


# --- the caller's deadline and body cap -----------------------------------------------------------------------


async def test_the_callers_deadline_bounds_the_whole_fetch(net):
    server, _, _ = net
    server.mode = "slow"
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await _refused(refuse_prod_targets=False, deadline=0.6) == "deadline"
    assert loop.time() - started < 2.0


async def test_the_callers_body_cap_replaces_the_default(net):
    server, _, _ = net
    server.body = b"x" * (pf.MAX_BODY_BYTES + 1)
    assert await pf.fetch(URL, refuse_prod_targets=False, max_bytes=pf.MAX_BODY_BYTES + 1) == server.body
    assert await _refused(refuse_prod_targets=False, max_bytes=pf.MAX_BODY_BYTES) == "too_large"
    server.body = b"x" * 11
    assert await _refused(refuse_prod_targets=False, max_bytes=10) == "too_large"


@pytest.mark.parametrize("kwargs", [
    {"deadline": 0}, {"deadline": -1}, {"deadline": pf.MAX_DEADLINE_SECONDS + 0.001}, {"deadline": float("nan")},
    {"deadline": float("inf")}, {"deadline": True}, {"deadline": "5"},
    {"max_bytes": 0}, {"max_bytes": pf.MAX_BODY_BYTES_LIMIT + 1}, {"max_bytes": 1.5}, {"max_bytes": True},
])
async def test_a_bad_deadline_or_cap_is_the_callers_bug_and_raises_before_any_io(net, kwargs):
    _, dns, connected = net
    with pytest.raises(ValueError):
        await pf.fetch(URL, refuse_prod_targets=False, **kwargs)
    assert dns.calls == [] and connected == []


async def test_the_limits_at_their_edges_are_accepted(net):
    assert await pf.fetch(URL, refuse_prod_targets=False, deadline=pf.MAX_DEADLINE_SECONDS,
                          max_bytes=pf.MAX_BODY_BYTES_LIMIT) == JWKS
    assert pf.MAX_DEADLINE_SECONDS == 30.0 and pf.MAX_BODY_BYTES_LIMIT == 1024 * 1024
    assert pf.CONNECT_ATTEMPT_SECONDS == 2.0
