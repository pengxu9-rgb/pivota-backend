"""Offline partner fixture. No live credentials or merchant traffic."""

import base64
import gzip
import hashlib
import io
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from services import ucp_request_signing as signing
from services.ucp_feed import contract as spec
from services.ucp_feed import transport
from services.ucp_feed.index import install, search, session
from services.ucp_feed.sync import inventory, sync
from services.ucp_feed.transport import Download, FeedError, RetryLater

CONFIG = Path(__file__).resolve().parents[1] / "docs/shopline-feed.example.json"
KEY = "test-feed"
DAY = "2026-12-17T10:00:00Z"
NEXT = "2026-12-18T10:00:00Z"


@pytest.fixture
def key(monkeypatch):
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    monkeypatch.setenv("UCP_AGENT_SIGNING_PRIVATE_KEY", pem)
    monkeypatch.setenv("UCP_AGENT_SIGNING_KEY_ID", KEY)
    monkeypatch.setenv(
        "UCP_AGENT_SIGNING_PUBLIC_JWK",
        json.dumps([dict(signing.public_jwk_of(private), kid=KEY)]),
    )
    return private.public_key()


def product(pid="p1", title="Amber Lip Balm", currency="USD"):
    price = {"amount": 1299, "currency": currency}
    return {
        "id": pid,
        "title": title,
        "description": "hydrating",
        "metadata": {"merchant_id": "merchant-1"},
        "price_range": {"min": price, "max": price},
        "variants": [
            {
                "id": "v-" + pid,
                "title": "Coral",
                "description": "Tinted",
                "price": price,
                "availability": {"available": True},
                "sku": "SKU-" + pid,
            }
        ],
    }


def envelope(kind=None):
    caps = {spec.COMMON: [{"version": "draft"}]}
    if kind:
        caps[kind] = [{"version": "draft", "extends": spec.COMMON}]
    return {"version": "draft", "capabilities": caps}


def download(data):
    return Download(io.BytesIO(data), hashlib.sha256(data).digest(), etag='"v1"')


def profile(cfg):
    keys = json.loads(os.environ["UCP_AGENT_SIGNING_PUBLIC_JWK"])
    return {
        "ucp": {**envelope(spec.CATALOG), "profile_url": cfg["agent_profile"]},
        "keys": keys,
        "signing_keys": keys,
    }


class Partner:
    def __init__(self):
        self.cfg = json.loads(CONFIG.read_text())
        self.cfg["list_endpoint"] += "?channel=test"
        self.calls = []
        self.entries = {}
        self.files = {}
        self.profile = envelope(spec.CATALOG)
        self.profile["capabilities"][spec.COMMON][0]["config"] = {
            "endpoint": self.cfg["list_endpoint"]
        }
        self.put("merchants", [[{"id": "merchant-1", "name": "Example Store"}]])
        self.put("us-en", [[product()], [product("p2", "Berry Tint")]])
        self.put("ca-en", [[product(currency="CAD")]])

    def put(self, name, parts, when=DAY):
        merchant = name == "merchants"
        kind = self.cfg["merchant"]["capability"] if merchant else spec.CATALOG
        fmt = self.cfg["merchant"]["format"] if merchant else spec.JSONL
        ctx = (
            {}
            if merchant
            else {
                "currency": "CAD" if name == "ca-en" else "USD",
                "language": "en",
                "address_country": name[:2].upper(),
            }
        )
        row = {"id": name, "context": ctx, "format": fmt, "generated_at": when}
        url = "https://cdn.example/" + name + "/" + when
        self.entries[name] = {**row, "interval": "PT2H", "manifest": url}
        files = []
        for i, part in enumerate(parts):
            blob = gzip.compress(
                b"".join(json.dumps(obj).encode() + b"\n" for obj in part)
            )
            path = url + f"/{i}.gz"
            self.files[path] = blob
            files.append({"url": path, "digest": signing.content_digest(blob)})
        self.files[url] = {
            **row,
            "ucp": envelope(kind),
            "files": files,
            "expires_at": "2027-02-01T00:00:00Z",
        }

    @asynccontextmanager
    async def get(self, url, *, hosts, headers=None, limit=None):
        spec.checked(url, hosts)
        self.calls.append((url, headers))
        if url == self.cfg["agent_profile"]:
            value = profile(self.cfg)
        elif url == self.cfg["business_profile"]:
            value = {"ucp": self.profile}
        elif url == self.cfg["list_endpoint"]:
            value = {"ucp": envelope(), "feeds": list(self.entries.values())}
        else:
            value = self.files[url]
        if isinstance(value, Exception):
            raise value
        yield download(
            value if isinstance(value, bytes) else json.dumps(value).encode()
        )


def test_get_es256_binds_profile_path_and_query(key):
    cfg = Partner().cfg
    headers = transport.agent_headers(
        cfg["list_endpoint"], cfg["agent_profile"], published=profile(cfg)
    )
    assert set(headers) == {"ucp-agent", "signature", "signature-input"}
    params = headers["signature-input"].removeprefix("sig1=")
    assert params.startswith('("@method" "@authority" "@path" "@query" "ucp-agent")')
    # Reconstruct independently of the signer, with no request body or digest.
    base = "\n".join(
        [
            '"@method": GET',
            '"@authority": business.example',
            '"@path": /ucp/feeds',
            '"@query": ?channel=test',
            '"ucp-agent": profile="' + cfg["agent_profile"] + '"',
            '"@signature-params": ' + params,
        ]
    )
    raw = base64.b64decode(headers["signature"][6:-1])
    assert len(raw) == 64
    signature = utils.encode_dss_signature(
        int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
    )
    key.verify(signature, base.encode(), ec.ECDSA(hashes.SHA256()))


def test_no_unsigned_fallback(key, monkeypatch):
    cfg = Partner().cfg
    published = profile(cfg)
    for value in ("", "[]"):
        monkeypatch.setenv("UCP_AGENT_SIGNING_PUBLIC_JWK", value)
        with pytest.raises(FeedError):
            transport.agent_headers(
                cfg["list_endpoint"], cfg["agent_profile"], published=published
            )


def test_redirected_discovery_rejected():
    p = Partner()
    p.profile["capabilities"][spec.COMMON][0]["config"]["endpoint"] = (
        "https://other.example/ucp"
    )
    with pytest.raises(FeedError, match="unapproved"):
        spec.discover({"ucp": p.profile}, p.cfg)


@pytest.mark.parametrize(
    "url",
    [
        "https://other.example/file",
        "http://cdn.example/file",
        "https://cdn.example/file#frag",
    ],
)
def test_refuses_unapproved_file(url):
    p = Partner()
    row = p.entries["us-en"]
    manifest = p.files[row["manifest"]]
    manifest["files"][0]["url"] = url
    with pytest.raises((FeedError, transport.pinned_fetch.PinnedFetchRefused)):
        spec.validate_manifest(manifest, row, p.cfg)


@pytest.mark.parametrize("interval", ["PT0S", "P0D", "P-1D", "PT", "P1DT", "bogus"])
def test_bad_interval(interval):
    with pytest.raises(FeedError):
        spec.cadence(interval)


def test_jsonl_and_context():
    p = Partner()
    row = p.entries["us-en"]
    manifest = p.files[row["manifest"]]
    spec.validate_manifest(manifest, row, p.cfg)
    item = manifest["files"][0]
    assert list(spec.records(download(p.files[item["url"]]), item, spec.JSONL)) == [
        product()
    ]
    with pytest.raises(FeedError, match="bad_money"):
        spec.project(product(currency="SGD"), row, p.cfg)
    with pytest.raises(FeedError, match="manifest_mismatch"):
        spec.validate_manifest({**manifest, "context": {}}, row, p.cfg)
    with pytest.raises(FeedError, match="wrong_record_type"):
        spec.validate_manifest(
            {**manifest, "ucp": envelope("org.example.unknown")}, row, p.cfg
        )
    with pytest.raises(FeedError, match="duplicate_feed"):
        spec.selected({"ucp": envelope(), "feeds": [row, row]}, p.cfg)


def test_parquet():
    arrow = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    buf = io.BytesIO()
    pq.write_table(arrow.Table.from_pylist([product()]), buf)
    assert list(spec.records(download(buf.getvalue()), {}, spec.PARQUET)) == [product()]


@pytest.fixture
def dsn():
    name = os.getenv("SHOPLINE_FEED_TEST_DSN")
    if not name:
        pytest.skip("requires a dedicated disposable feed database")
    with session(name) as db, db.cursor() as cur:
        cur.execute("SELECT current_database()")
        assert cur.fetchone()[0] == "shopline_feed_test"
        install(name)
        for table in ("records", "snapshots", "polls"):
            cur.execute(
                "DELETE FROM ucp_feed." + table + " WHERE source='shopline-sandbox'"
            )
    return name


def due(dsn):
    with session(dsn) as db, db.cursor() as c:
        c.execute(
            "UPDATE ucp_feed.polls SET next_at=now() WHERE source='shopline-sandbox'"
        )


async def test_full_cycle(dsn, key):
    p = Partner()
    result = await sync(dsn, p.cfg, request=p.get)
    assert result["indexed"] == 4
    assert [url for url, h in p.calls if h] == [p.cfg["list_endpoint"]]
    hits = search(dsn, p.cfg["source"], "Coral", feed="us-en")
    assert len(hits) == 2 and hits[0]["merchant_name"] == "Example Store"
    assert hits[0]["requires_live_check"]
    assert not search(dsn, "other", "Coral")
    assert (await sync(dsn, p.cfg, request=p.get))["status"] == "deferred"
    due(dsn)
    p.calls.clear()
    assert (await sync(dsn, p.cfg, request=p.get))["status"] == "unchanged"
    assert len(p.calls) == 3 and p.calls[-1][1]["if-none-match"] == '"v1"'
    due(dsn)
    p.put("us-en", [[product("p3", "Satin Tint")]], NEXT)
    assert (await sync(dsn, p.cfg, request=p.get))["indexed"] == 1
    assert not search(dsn, p.cfg["source"], "Amber", feed="us-en")
    assert len(search(dsn, p.cfg["source"], "Amber", feed="ca-en")) == 1
    due(dsn)
    del p.entries["ca-en"]
    assert (await sync(dsn, p.cfg, request=p.get))["retired"] == 1
    assert not search(dsn, p.cfg["source"], "Amber")
    assert len(search(dsn, p.cfg["source"], "Satin")) == 1


@pytest.mark.parametrize(
    "failure", ["digest", "retry", "orphan", "stale", "duplicate", "truncated"]
)
async def test_atomic_rollback(dsn, key, failure):
    p = Partner()
    await sync(dsn, p.cfg, request=p.get)
    due(dsn)
    p.put("ca-en", [[product("p4", "New Shade", "CAD")]], NEXT)
    last = product("p3")
    if failure == "orphan":
        last["metadata"]["merchant_id"] = "unknown"
    when = "2026-01-01T00:00:00Z" if failure == "stale" else NEXT
    p.put("us-en", [[product()], [product() if failure == "duplicate" else last]], when)
    f = p.files[p.entries["us-en"]["manifest"]]["files"][1]
    if failure == "digest":
        p.files[f["url"]] = b"damaged"
    if failure == "retry":
        p.files[f["url"]] = RetryLater(10000)
    if failure == "truncated":
        del f["digest"]
        p.files[f["url"]] = p.files[f["url"]][:-6]
    from psycopg2.errors import UniqueViolation

    with pytest.raises((FeedError, UniqueViolation, EOFError)):
        await sync(dsn, p.cfg, request=p.get)
    assert len(search(dsn, p.cfg["source"], "Amber")) == 2
    assert not search(dsn, p.cfg["source"], "Shade")
    if failure == "retry":
        assert (await sync(dsn, p.cfg, request=p.get))["seconds"] >= 9999


async def test_inventory_does_not_fetch_or_disclose_files(key):
    partner = Partner()
    cfg = {
        k: partner.cfg[k]
        for k in ["source", "agent_profile", "business_profile", "list_endpoint"]
    }
    rows = await inventory(cfg, request=partner.get)
    assert {r["id"] for r in rows} == set(partner.entries)
    assert "cdn.example" not in json.dumps(rows)
    assert len(partner.calls) == 3
    assert "signature-input" in partner.calls[-1][1]
    assert all(headers is None for _, headers in partner.calls[:-1])


def test_public_profile_mismatch_refuses_to_sign(key):
    cfg = Partner().cfg
    doc = profile(cfg)
    doc["keys"][0]["kid"] = "rotated"
    with pytest.raises(FeedError, match="public_profile"):
        transport.agent_headers(
            cfg["list_endpoint"], cfg["agent_profile"], published=doc
        )


def test_malformed_list_cannot_remove_records():
    with pytest.raises(FeedError, match="invalid_feed_list"):
        spec.selected({"ucp": envelope(), "feeds": {}}, Partner().cfg)


async def test_overlap_and_not_modified(dsn, key):
    from services.ucp_feed.index import Index
    from services.ucp_feed.sync import digest

    partner = Partner()
    with session(dsn) as db:
        Index(db, partner.cfg["source"]).begin(
            digest(json.dumps(partner.cfg, sort_keys=True))
        )
        assert (await sync(dsn, partner.cfg, request=partner.get))["status"] == "busy"
        assert not partner.calls
    await sync(dsn, partner.cfg, request=partner.get)
    due(dsn)

    @asynccontextmanager
    async def conditional(url, **kwargs):
        if url == partner.cfg["list_endpoint"]:
            assert kwargs["headers"]["if-none-match"] == '"v1"'
            yield Download(None, b"", unchanged=True)
        else:
            assert url in (
                partner.cfg["business_profile"],
                partner.cfg["agent_profile"],
            )
            async with partner.get(url, **kwargs) as data:
                yield data

    assert (await sync(dsn, partner.cfg, request=conditional))["status"] == "unchanged"
    assert len(search(dsn, partner.cfg["source"], "Amber")) == 2


async def test_download_pins_tls_origin_and_raw_bytes(monkeypatch):
    host = "cdn.example"
    data = gzip.compress(b"test")

    class Response:
        status = 200
        headers = ((b"content-encoding", b"gzip"),)

        async def aiter_stream(self):
            yield data[:2]
            yield data[2:]

    @asynccontextmanager
    async def stream(self, method, url, headers, extensions):
        assert (
            method == "GET"
            and url.host == b"192.0.2.2"
            and url.target == b"/part?ticket=abc"
        )
        assert (
            extensions["sni_hostname"] == host
            and dict(headers)[b"Host"] == host.encode()
        )
        assert not {b"ucp-agent", b"signature", b"authorization"} & {
            k.lower() for k, v in headers
        }
        yield Response()

    async def resolver(name):
        assert name == host
        return ["192.0.2.2"]

    monkeypatch.setattr(transport.pinned_fetch, "resolve_public_addresses", resolver)
    monkeypatch.setattr(transport.httpcore.AsyncConnectionPool, "stream", stream)
    url = "https://cdn.example/part?ticket=abc"
    async with transport.fetch(url, hosts=[host]) as blob:
        assert blob.body.read() == data and blob.digest == hashlib.sha256(data).digest()
    Response.status = 302
    with pytest.raises(FeedError, match="http_302"):
        async with transport.fetch(url, hosts=[host]):
            pytest.fail()
    Response.status = 429
    Response.headers = [(b"retry-after", b"3600")]
    with pytest.raises(RetryLater) as delay:
        async with transport.fetch(url, hosts=[host]):
            pytest.fail()
    assert delay.value.seconds == 3600


async def test_merchant_withdrawal_hides_unchanged_stock(dsn, key):
    partner = Partner()
    source = partner.cfg["source"]
    await sync(dsn, partner.cfg, request=partner.get)
    assert len(search(dsn, source, "Amber")) == 2
    due(dsn)
    partner.put("merchants", [[{"id": "m2", "name": "Other Store"}]], NEXT)
    assert (await sync(dsn, partner.cfg, request=partner.get))["indexed"] == 1
    assert not search(dsn, source, "Amber")
    due(dsn)
    del partner.entries["merchants"]
    assert (await sync(dsn, partner.cfg, request=partner.get))["retired"] == 3
    assert not search(dsn, source, "Amber")


async def test_large_multi_file_market_search(dsn, key):
    p = Partner()
    p.put(
        "us-en",
        [
            [product(str(i), f"Shade {i}") for i in range(start, start + 401)]
            for start in (0, 401, 802)
        ],
    )
    assert (await sync(dsn, p.cfg, request=p.get))["indexed"] == 1205
    match = search(
        dsn, p.cfg["source"], "Shade 1199", merchant="merchant-1", feed="us-en"
    )
    assert [hit["product"]["id"] for hit in match] == ["1199"]
    assert not search(dsn, p.cfg["source"], "Shade 1199", merchant="other")
    assert len(search(dsn, p.cfg["source"], "Shade", limit=7)) == 7
