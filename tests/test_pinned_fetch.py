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
    ca_path, cert_path, key_path = _cert(tmp_path)
    server = Server()
    await server.start(cert_path, key_path)
    dns = Dns()
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    connected = []

    class Redirecting(httpcore.AnyIOBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            connected.append((host, port))
            return await super().connect_tcp("127.0.0.1", server.port, timeout=timeout)

    monkeypatch.setattr(pf, "_network_backend", Redirecting)
    monkeypatch.setattr(pf, "_ssl_context", lambda: ssl.create_default_context(cafile=str(ca_path)))
    monkeypatch.setattr(pf, "REFUSED_LB_IP_DIGESTS", ())
    dns.answers[NAME] = [[PUBLIC]]
    try:
        yield server, dns, connected
    finally:
        await server.stop()


async def _refused(url=URL):
    with pytest.raises(pf.PinnedFetchRefused) as info:
        await pf.fetch(url)
    assert str(info.value) == pf.OPAQUE_MESSAGE  # one opaque message, whatever the reason
    return info.value.reason


# --- it works, pinned -----------------------------------------------------------------------------------------


async def test_a_public_name_is_fetched_from_its_one_resolved_address_with_sni_and_host(net):
    server, dns, connected = net
    assert await pf.fetch(URL) == JWKS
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
    await pf.fetch(URL + "?v=2")
    assert server.requests[0]["line"] == "GET /.well-known/jwks.json?v=2 HTTP/1.1"


async def test_a_public_ipv6_answer_is_connected_by_number(net):
    _, dns, connected = net
    dns.answers[NAME] = [[PUBLIC_V6]]
    assert await pf.fetch(URL) == JWKS
    assert connected == [(PUBLIC_V6, 443)]


async def test_explicit_port_443_is_the_same_url(net):
    assert await pf.fetch("https://%s:443/.well-known/jwks.json" % NAME) == JWKS


async def test_a_rebinding_answer_cannot_move_the_connection(net):
    """First lookup public, second private: the fetch must still connect to the first (it never looks again)."""
    _, dns, connected = net
    dns.answers[NAME] = [[PUBLIC], ["127.0.0.1"]]
    assert await pf.fetch(URL) == JWKS
    assert dns.calls == [NAME]
    assert connected == [(PUBLIC, 443)]


async def test_the_certificate_is_checked_against_the_name(net, tmp_path):
    """The server's certificate names jwks.example.com only; another name pointing at it is refused at TLS."""
    _, dns, connected = net
    dns.answers["other.example.com"] = [[PUBLIC]]
    assert await _refused("https://other.example.com/jwks.json") == "error"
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
    assert await pf.fetch(URL) == JWKS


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
    assert await pf.fetch(URL) == server.body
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
