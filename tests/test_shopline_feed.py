"""The SHOPLINE UCP Bulk Feed lane, offline: a synthetic partner on reserved example hosts, generated keys.

No live credentials, store or merchant traffic. The database tests need a throwaway Postgres DATABASE_URL (a database
whose name carries `_test` or `dialect_check`) and apply hand-applied migration 335 there; without one they skip
here, and tests/test_shopline_feed_postgres.py runs them in the Postgres dialect gate.

    DATABASE_URL=postgresql://postgres@127.0.0.1:5432/shopline_feed_test python -m pytest tests/test_shopline_feed.py
"""

import base64
import gzip
import hashlib
import io
import json
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from services import ucp_request_signing as signing
from services.ucp_feed import contract as spec
from services.ucp_feed import transport
from services.ucp_feed.sync import BACKOFF_SECONDS, inventory, sync
from services.ucp_feed.transport import Download, FeedError, RetryLater

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "docs/shopline-feed.example.json"
MIGRATION = ROOT / "db/migrations/335_ucp_feed_copy.sql.disabled"
DOWN = ROOT / "db/migrations/down/335_ucp_feed_copy_down.sql"
RUNNER = ROOT / "scripts/ops/apply_parted_migration.py"
TABLES = ("ucp_feed_merchants", "ucp_feed_records", "ucp_feed_snapshots", "ucp_feed_polls")
KEY = "test-feed"
DAY = "2026-12-17T10:00:00Z"
NEXT = "2026-12-18T10:00:00Z"
SOURCE = "shopline-sandbox"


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
    """A catalog Product shaped as the draft schema requires (shopping/types/product.json, variant.json):
    description objects, minor-unit prices in the snapshot's currency."""
    price = {"amount": 1299, "currency": currency}
    return {
        "id": pid,
        "title": title,
        "description": {"plain": "hydrating"},
        "metadata": {"merchant_id": "merchant-1"},
        "price_range": {"min": price, "max": price},
        "variants": [
            {
                "id": "v-" + pid,
                "title": "Coral",
                "description": {"html": "<p>Tinted <b>balm</b></p>"},
                "price": price,
                "list_price": {"amount": 1599, "currency": currency},
                "availability": {"available": True, "status": "in_stock"},
                "sku": "SKU-" + pid,
                "barcodes": [{"type": "GTIN", "value": "00012345678905"}],
            }
        ],
    }


def envelope(kind=None, version="draft"):
    caps = {spec.COMMON: [{"version": version}]}
    if kind:
        caps[kind] = [{"version": version, "extends": spec.COMMON}]
    return {"version": version, "capabilities": caps}


def download(data):
    return Download(
        io.BytesIO(data), hashlib.sha256(data).digest(), etag='"v1"', size=len(data)
    )


def jsonl(objs):
    return gzip.compress(b"".join(json.dumps(o).encode() + b"\n" for o in objs))


def profile(cfg):
    keys = json.loads(os.environ["UCP_AGENT_SIGNING_PUBLIC_JWK"])
    return {
        "ucp": {**envelope(spec.CATALOG), "profile_url": cfg["agent_profile"]},
        "keys": keys,
        "signing_keys": keys,
    }


class Partner:
    def __init__(self, **overrides):
        self.cfg = json.loads(CONFIG.read_text())
        self.cfg.update(overrides)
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

    def put(self, name, parts, when=DAY, raw=False):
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
            blob = part if raw else jsonl(part)
            path = url + f"/{i}.gz"
            self.files[path] = blob
            files.append({"url": path, "digest": signing.content_digest(blob)})
        self.files[url] = {
            **row,
            "ucp": envelope(kind),
            "files": files,
            "expires_at": "2027-02-01T00:00:00Z",
        }

    def manifest(self, name):
        return self.files[self.entries[name]["manifest"]]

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


# --- offline: the contract ----------------------------------------------------------------------------------------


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


def test_public_profile_mismatch_refuses_to_sign(key):
    cfg = Partner().cfg
    doc = profile(cfg)
    doc["keys"][0]["kid"] = "rotated"
    with pytest.raises(FeedError, match="public_profile"):
        transport.agent_headers(
            cfg["list_endpoint"], cfg["agent_profile"], published=doc
        )


def test_redirected_discovery_rejected():
    p = Partner()
    p.profile["capabilities"][spec.COMMON][0]["config"]["endpoint"] = (
        "https://other.example/ucp"
    )
    with pytest.raises(FeedError, match="unapproved"):
        spec.discover({"ucp": p.profile}, p.cfg, "draft")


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
    manifest = p.manifest("us-en")
    manifest["files"][0]["url"] = url
    with pytest.raises(FeedError):
        spec.validate_manifest(manifest, row, p.cfg, "draft")


@pytest.mark.parametrize("interval", ["PT0S", "P0D", "P-1D", "PT", "P1DT", "bogus", 7200])
def test_bad_interval(interval):
    with pytest.raises(FeedError):
        spec.cadence(interval)


def test_jsonl_and_context():
    p = Partner()
    row = p.entries["us-en"]
    manifest = p.manifest("us-en")
    spec.validate_manifest(manifest, row, p.cfg, "draft")
    item = manifest["files"][0]
    assert list(spec.records(download(p.files[item["url"]]), item, spec.JSONL)) == [
        product()
    ]
    with pytest.raises(spec.Skip, match="bad_money"):
        spec.project(
            product(currency="SGD"), row, p.cfg, currency="USD", merchants=None, keep_prices=True
        )
    with pytest.raises(FeedError, match="manifest_mismatch"):
        spec.validate_manifest({**manifest, "context": {}}, row, p.cfg, "draft")
    with pytest.raises(FeedError, match="wrong_record_type"):
        spec.validate_manifest(
            {**manifest, "ucp": envelope("org.example.unknown")}, row, p.cfg, "draft"
        )
    with pytest.raises(FeedError, match="wrong_record_type"):
        spec.validate_manifest({**manifest, "files": []}, row, p.cfg, "draft")
    feeds, failed = spec.selected({"ucp": envelope(), "feeds": [row, row]}, p.cfg, "draft")
    assert feeds == {} and failed == {"us-en": "duplicate_feed"}


def test_one_bad_list_entry_refuses_that_feed_only():
    p = Partner()
    p.entries["ca-en"]["interval"] = "P1M"
    p.entries["us-en"]["context"] = {"language": "en"}
    feeds, failed = spec.selected(
        {"ucp": envelope(), "feeds": list(p.entries.values())}, p.cfg, "draft"
    )
    assert set(feeds) == {"merchants"}
    assert failed == {"ca-en": "unsupported_interval", "us-en": "context_missing_market"}


def test_malformed_list_cannot_remove_records():
    with pytest.raises(FeedError, match="invalid_feed_list"):
        spec.selected({"ucp": envelope(), "feeds": {}}, Partner().cfg, "draft")
    with pytest.raises(FeedError, match="malformed_document"):
        spec.selected({"feeds": []}, Partner().cfg, "draft")


def test_fixtures_are_spec_shaped():
    """Every fixture record carries what the draft Product and Variant schemas require, in their shapes."""
    record = product()
    assert {"id", "title", "description", "price_range", "variants"} <= set(record)
    assert set(record["description"]) <= {"plain", "html", "markdown"} and record["description"]
    for variant in record["variants"]:
        assert {"id", "title", "description", "price"} <= set(variant)
        assert isinstance(variant["description"], dict)
        assert type(variant["price"]["amount"]) is int
        assert re.fullmatch("[A-Z]{3}", variant["price"]["currency"])
    for name in ("us-en", "ca-en"):
        manifest = Partner().manifest(name)
        assert {"ucp", "id", "format", "context", "generated_at", "expires_at", "files"} <= set(manifest)
        assert set(manifest["context"]) == {"address_country", "language", "currency"}


@pytest.mark.parametrize(
    "value,text",
    [
        ({"plain": "  hydrating\n balm "}, "hydrating balm"),
        ({"html": "<p>Tinted <b>balm</b><script>alert(1)</script></p>"}, "Tinted balm"),
        ({"markdown": "**Tinted** balm"}, "**Tinted** balm"),
        ({"plain": "first", "html": "<p>second</p>"}, "first"),
    ],
)
def test_description_is_the_spec_object_and_the_copy_keeps_plain_text(value, text):
    assert spec.description_text(value) == text


@pytest.mark.parametrize("value", ["hydrating", {}, {"plain": 3}, {"rich": "x"}, None, ["x"]])
def test_a_description_that_is_not_the_spec_object_skips_the_record(value):
    with pytest.raises(spec.Skip, match="bad_description"):
        spec.description_text(value)


@pytest.mark.parametrize("bad", ["x\u0000y", "x\ud800y"])
@pytest.mark.parametrize("where", ["title", "key", "variant"])
def test_nul_or_lone_surrogate_anywhere_skips_the_record(bad, where):
    p = Partner()
    record = product()
    if where == "title":
        record["title"] = bad
    elif where == "key":
        record["metadata"][bad] = "1"
    else:
        record["variants"][0]["sku"] = bad
    # As JSON carries them: an escaped NUL or lone surrogate parses into the string.
    line = gzip.compress(json.dumps(record).encode() + b"\n")
    (parsed,) = spec.records(download(line), {}, spec.JSONL)
    with pytest.raises(spec.Skip, match="bad_string"):
        spec.project(parsed, p.entries["us-en"], p.cfg, currency="USD", merchants=None, keep_prices=True)


def test_unreadable_lines_are_skips_not_refusals():
    blob = gzip.compress(b'{"id": 1}\nnot json\n\n{"a": NaN}\n\xff\xfe\n')
    out = list(spec.records(download(blob), {}, spec.JSONL))
    assert out[0] == {"id": 1}
    assert [s.code for s in out[1:]] == ["bad_json", "bad_number", "bad_json"]


def test_a_number_json_cannot_hold_finitely_skips_the_record():
    # 1e400 is valid JSON but parses to inf, which jsonb refuses: a skip, not a refusal of the whole poll.
    good = json.dumps(product()).encode()
    blob = gzip.compress(good + b"\n" + good.replace(b'"title"', b'"weight": 1e400, "title"') + b"\n")
    out = list(spec.records(download(blob), {}, spec.JSONL))
    assert out[0] == product() and isinstance(out[1], spec.Skip) and out[1].code == "bad_number"
    p = Partner()
    for bad in (float("inf"), float("-inf"), float("nan")):
        record = product()
        record["variants"][0]["weight"] = {"value": bad}
        with pytest.raises(spec.Skip, match="bad_number"):
            spec.project(record, p.entries["us-en"], p.cfg, currency="USD", merchants=None, keep_prices=True)


def test_blank_lines_count_toward_a_cap(monkeypatch):
    # Blank lines read no record but cost a loop each: a file of them is refused, not read to its expanded limit.
    monkeypatch.setattr(spec, "MAX_BLANK_LINES", 100)
    ok = gzip.compress(json.dumps(product()).encode() + b"\n" * 100)
    assert list(spec.records(download(ok), {}, spec.JSONL)) == [product()]
    bomb = gzip.compress(b"\n" * 101 + json.dumps(product()).encode() + b"\n")
    with pytest.raises(FeedError, match="jsonl_too_many_blank_lines"):
        list(spec.records(download(bomb), {}, spec.JSONL))


def test_a_newline_bomb_stops_at_the_expanded_limit(monkeypatch):
    monkeypatch.setattr(spec, "MAX_BLANK_LINES", 1 << 30)
    monkeypatch.setattr(spec, "MAX_EXPANDED", 1 << 20)
    with pytest.raises(FeedError, match="jsonl_too_large"):
        list(spec.records(download(gzip.compress(b"\n" * (2 << 20), 9)), {}, spec.JSONL))


def test_keep_prices_false_strips_price_and_stock_after_validation():
    p = Partner()
    row = p.entries["us-en"]
    kept = spec.project(product(), row, p.cfg, currency="USD", merchants=None, keep_prices=True)
    assert kept.body == product()
    stripped = spec.project(product(), row, p.cfg, currency="USD", merchants=None, keep_prices=False)
    assert "price_range" not in stripped.body and "list_price_range" not in stripped.body
    for variant in stripped.body["variants"]:
        assert not {"price", "list_price", "unit_price", "availability"} & set(variant)
        assert variant["sku"] == "SKU-p1"
    assert (stripped.product_id, stripped.merchant_id, stripped.title) == ("p1", "merchant-1", "Amber Lip Balm")
    assert (stripped.description, stripped.variant_ids, stripped.gtins) == ("hydrating", ["v-p1"], ["00012345678905"])
    # Validation runs before the strip: a bad price is still refused.
    bad = product()
    bad["variants"][0]["price"]["amount"] = -1
    with pytest.raises(spec.Skip, match="bad_money"):
        spec.project(bad, row, p.cfg, currency="USD", merchants=None, keep_prices=False)


def test_unknown_merchant_is_a_skip():
    p = Partner()
    with pytest.raises(spec.Skip, match="unknown_merchant"):
        spec.project(product(), p.entries["us-en"], p.cfg, currency="USD", merchants={"m2"}, keep_prices=True)


def test_terms_block_is_required_and_keep_prices_defaults_off():
    cfg = Partner().cfg
    assert spec.terms_of(cfg)["keep_prices"] is True  # the SHOPLINE example sets it
    del cfg["terms"]["keep_prices"]
    assert spec.terms_of(cfg)["keep_prices"] is False
    for broken, code in [
        (None, "missing_terms"),
        ({"keep": True, "scope_markets": ["US"]}, "missing_terms_grant"),
        ({"grant": "g", "keep": "yes", "scope_markets": ["US"]}, "bad_terms_keep"),
        ({"grant": "g", "keep": True, "scope_markets": []}, "bad_terms_scope_markets"),
        ({"grant": "g", "keep": True, "scope_markets": ["us"]}, "bad_terms_scope_markets"),
        ({"grant": "g", "keep": True, "keep_prices": 1, "scope_markets": ["US"]}, "bad_terms_keep_prices"),
    ]:
        cfg["terms"] = broken
        with pytest.raises(FeedError, match=code):
            spec.validate_config(cfg, discovery=True)


@pytest.mark.parametrize("version,ok", [("draft", True), ("2026-12-17", True), ("2026-13-01", False),
                                        ("2026-04", False), ("", False), (20261217, False)])
def test_the_ucp_version_is_one_config_value(version, ok):
    cfg = Partner(ucp_version=version).cfg
    if not ok:
        with pytest.raises(FeedError, match="bad_ucp_version"):
            spec.version_of(cfg)
        return
    assert spec.version_of(cfg) == version
    spec.capabilities({"ucp": envelope(version=version)}, version)
    other = "draft" if version != "draft" else "2026-12-17"
    with pytest.raises(FeedError):
        spec.capabilities({"ucp": envelope(version=other)}, version)


def test_digest_is_required_on_every_file_by_default():
    p = Partner()
    row, manifest = p.entries["us-en"], p.manifest("us-en")
    del manifest["files"][0]["digest"]
    with pytest.raises(FeedError, match="missing_digest"):
        spec.validate_manifest(manifest, row, p.cfg, "draft")
    p.cfg["require_digest"] = False
    spec.validate_manifest(manifest, row, p.cfg, "draft")


def test_digest_is_read_as_an_rfc9530_dictionary():
    blob = b"bytes"
    good = signing.content_digest(blob).split("=", 1)[1]
    spec.verify_digest(download(blob), "sha-512=:AAAA:, sha-256=" + good)
    with pytest.raises(FeedError, match="unverifiable_digest"):
        spec.verify_digest(download(blob), "sha-512=:AAAA:")
    with pytest.raises(FeedError, match="digest_mismatch"):
        spec.verify_digest(download(b"other"), "sha-256=" + good)


def test_parquet_values_become_json_values():
    when = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    row = {"id": "p1", "at": when, "price": Decimal("1299"), "rating": Decimal("4.5"),
           "raw": b"text", "gone": None, "map": [("k", "v")]}
    assert spec.jsonable(row) == {"id": "p1", "at": when.isoformat(), "price": 1299, "rating": 4.5,
                                  "raw": "text", "map": [["k", "v"]]}
    for bad, code in [(b"\xff", "bad_bytes"), (float("nan"), "bad_number"), (Decimal("Infinity"), "bad_number"),
                      (object(), "bad_value")]:
        with pytest.raises(spec.Skip, match=code):
            spec.jsonable({"x": bad})


def test_parquet():
    arrow = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    buf = io.BytesIO()
    pq.write_table(arrow.Table.from_pylist([product(), product("p2")]), buf)
    out = list(spec.records(download(buf.getvalue()), {}, spec.PARQUET))
    assert out == [product(), product("p2")]


def test_parquet_row_group_size_is_checked_from_metadata_before_reading(monkeypatch):
    arrow = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    buf = io.BytesIO()
    table = arrow.table({"id": [str(i) for i in range(64)], "blob": ["a" * 4096] * 64})
    pq.write_table(table, buf, compression="zstd", row_group_size=64, use_dictionary=False)
    monkeypatch.setattr(spec, "PARQUET_ROW_GROUP_BYTES", 64 * 4096 // 2)
    read = []
    monkeypatch.setattr(pq.ParquetFile, "iter_batches", lambda *a, **k: read.append(1) or iter(()))
    with pytest.raises(FeedError, match="parquet_row_group_too_large"):
        list(spec.records(download(buf.getvalue()), {}, spec.PARQUET))
    assert not read, "refused before any row group is decoded"


def test_parquet_without_pyarrow_fails_closed(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", None)
    with pytest.raises(FeedError, match="parquet_requires_pyarrow"):
        list(spec.records(download(b"PAR1"), {}, spec.PARQUET))


def test_pyarrow_stays_out_of_requirements():
    assert "pyarrow" not in (ROOT / "requirements.txt").read_text().lower()


# --- offline: transport -------------------------------------------------------------------------------------------


def test_retry_after_is_clamped_to_a_day_and_logged(caplog):
    caplog.set_level(logging.WARNING, logger="services.ucp_feed")
    assert transport.retry_seconds("3600") == 3600
    assert transport.retry_seconds("99999999") == transport.MAX_RETRY_AFTER == 86400
    assert "retry_after_capped" in caplog.text
    assert transport.retry_seconds("Wed, 21 Oct 2015 07:28:00 GMT") == 1
    assert transport.retry_seconds("Wed, 21 Oct 2099 07:28:00 GMT") == 86400
    assert transport.retry_seconds("soon") == 300


@pytest.mark.parametrize(
    "value,kept",
    [('"v1"', True), ('W/"abc-123"', True), ("Wed, 21 Oct 2026 07:28:00 GMT", True),
     ("café", False), ('"a"\r\nX-Injected: 1', False), (" padded", False), ("x" * 513, False), ("", False)],
)
def test_validators_are_saved_only_as_visible_ascii(value, kept):
    assert transport.clean_validator(value) == (value if kept else "")


async def test_download_pins_tls_origin_and_raw_bytes(monkeypatch):
    import ssl

    host = "cdn.example"
    data = gzip.compress(b"test")
    contexts = []
    real_context = transport.pinned_fetch._ssl_context

    def context():
        contexts.append(real_context())
        return contexts[-1]

    class Response:
        status = 200
        headers = ((b"content-encoding", b"gzip"), (b"etag", '"café"'.encode("latin1")))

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
    monkeypatch.setattr(transport.pinned_fetch, "_ssl_context", context)
    monkeypatch.setattr(transport.httpcore.AsyncConnectionPool, "stream", stream)
    url = "https://cdn.example/part?ticket=abc"
    async with transport.fetch(url, hosts=[host]) as blob:
        assert blob.body.read() == data and blob.digest == hashlib.sha256(data).digest()
        assert blob.size == len(data) and blob.etag == ""  # a non-ASCII ETag is not kept
    assert contexts and contexts[0].minimum_version == ssl.TLSVersion.TLSv1_2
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


def _wire(monkeypatch, addresses, respond):
    """Fake resolver and connection pool: respond(address) returns a response object or raises."""
    tried = []

    async def resolver(name):
        return list(addresses)

    @asynccontextmanager
    async def stream(self, method, url, headers, extensions):
        tried.append(url.host.decode())
        yield respond(url.host.decode())

    monkeypatch.setattr(transport.pinned_fetch, "resolve_public_addresses", resolver)
    monkeypatch.setattr(transport.httpcore.AsyncConnectionPool, "stream", stream)
    return tried


class _Response:
    def __init__(self, status=200, headers=(), data=b""):
        self.status, self.headers, self.data = status, list(headers), data

    async def aiter_stream(self):
        yield self.data


@pytest.mark.parametrize(
    "error,code",
    [
        ("ReadError", "transport_read_error"),
        ("RemoteProtocolError", "transport_remote_protocol_error"),
        ("ConnectError", "transport_connect_error"),
        ("ReadTimeout", "transport_read_timeout"),
    ],
)
async def test_every_connection_failure_is_a_feed_error(monkeypatch, error, code):
    def respond(address):
        raise getattr(transport.httpcore, error)("reset")

    _wire(monkeypatch, ["192.0.2.2"], respond)
    with pytest.raises(FeedError, match=code):
        async with transport.fetch("https://cdn.example/f", hosts=["cdn.example"]):
            pytest.fail()


async def test_every_resolved_address_is_tried_when_one_does_not_connect(monkeypatch):
    data = gzip.compress(b"x")

    def respond(address):
        if address == "192.0.2.2":
            raise transport.httpcore.ConnectError("refused")
        return _Response(data=data)

    tried = _wire(monkeypatch, ["192.0.2.2", "192.0.2.3"], respond)
    async with transport.fetch("https://cdn.example/f", hosts=["cdn.example"]) as blob:
        assert blob.body.read() == data
    assert tried == ["192.0.2.2", "192.0.2.3"]

    def read_fails(address):
        raise transport.httpcore.ReadError("reset")  # a response began: no other address is tried

    tried = _wire(monkeypatch, ["192.0.2.2", "192.0.2.3"], read_fails)
    with pytest.raises(FeedError, match="transport_read_error"):
        async with transport.fetch("https://cdn.example/f", hosts=["cdn.example"]):
            pytest.fail()
    assert tried == ["192.0.2.2"]


async def test_a_304_with_retry_after_is_unchanged_and_waits(monkeypatch):
    _wire(monkeypatch, ["192.0.2.2"], lambda a: _Response(304, [(b"retry-after", b"3600")]))
    url = "https://cdn.example/list"
    async with transport.fetch(url, hosts=["cdn.example"], headers={"if-none-match": '"v1"'}) as data:
        assert data.unchanged and data.retry_after == 3600
    # Without a conditional request a 304 is not "unchanged"; a 429's Retry-After still means retry later.
    _wire(monkeypatch, ["192.0.2.2"], lambda a: _Response(429, [(b"retry-after", b"60")]))
    with pytest.raises(RetryLater):
        async with transport.fetch(url, hosts=["cdn.example"], headers={"if-none-match": '"v1"'}):
            pytest.fail()


async def test_inventory_does_not_fetch_or_disclose_files(key):
    partner = Partner()
    cfg = {
        k: partner.cfg[k]
        for k in ["source", "agent_profile", "business_profile", "list_endpoint", "terms"]
    }
    rows = await inventory(cfg, request=partner.get)
    assert {r["id"] for r in rows} == set(partner.entries)
    assert "cdn.example" not in json.dumps(rows)
    assert len(partner.calls) == 3
    assert "signature-input" in partner.calls[-1][1]
    assert all(headers is None for _, headers in partner.calls[:-1])
    del cfg["terms"]
    with pytest.raises(FeedError, match="missing_terms"):
        await inventory(cfg, request=partner.get)


# --- offline: the lane switch and the CLI -------------------------------------------------------------------------


@pytest.mark.parametrize("value,mode", [(None, "off"), ("", "off"), ("off", "off"), ("shadow", "shadow"),
                                        ("on", "on"), (" on ", "on"), ("ON", "off"), ("1", "off"),
                                        ("true", "off")])
def test_lane_mode_is_off_unless_exactly_shadow_or_on(value, mode):
    from jobs.shopline_feed import lane_mode

    assert lane_mode({} if value is None else {"SHOPLINE_FEED_LANE": value}) == mode


@pytest.mark.parametrize("command", ["discover", "sync", "watch"])
def test_every_command_refuses_while_the_lane_is_off(command, monkeypatch, capsys):
    from jobs import shopline_feed

    monkeypatch.delenv("SHOPLINE_FEED_LANE", raising=False)
    assert shopline_feed.main([command, str(CONFIG)]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "lane_off"


@pytest.mark.parametrize("command", ["init", "search"])
def test_there_is_no_ddl_or_search_command(command):
    from jobs import shopline_feed

    with pytest.raises(SystemExit):
        shopline_feed.main([command])


def test_the_cli_refuses_a_config_without_terms_or_another_profile(monkeypatch, capsys, tmp_path):
    from jobs import shopline_feed

    cfg = json.loads(CONFIG.read_text())
    monkeypatch.setenv("SHOPLINE_FEED_LANE", "shadow")
    monkeypatch.setenv("UCP_FEED_PROFILE_URL", cfg["agent_profile"])
    path = tmp_path / "feed.json"
    path.write_text(json.dumps({k: v for k, v in cfg.items() if k != "terms"}))
    assert shopline_feed.main(["sync", str(path)]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "missing_terms"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("UCP_FEED_PROFILE_VERSION", "2026-12-17")
    assert shopline_feed.main(["discover", str(path)]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "profile_version_mismatch"
    monkeypatch.setenv("UCP_FEED_PROFILE_VERSION", "draft")
    monkeypatch.setenv("UCP_FEED_PROFILE_URL", "https://other.example/.well-known/ucp-agent-feed")
    assert shopline_feed.main(["discover", str(path)]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "profile_url_mismatch"
    monkeypatch.setenv("UCP_FEED_PROFILE_URL", cfg["agent_profile"])
    monkeypatch.setenv("DATABASE_URL", "sqlite:///x.db")
    assert shopline_feed.main(["sync", str(path)]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "missing_feed_database"


# --- offline: where the copy may and may not be read --------------------------------------------------------------

_TABLE_NAME = re.compile(r"\bucp_feed_[a-z_]+")
#: Who may name the copy's tables. Nothing that serves buyers is here (ADR-031 Amendment 3 item 7).
_ALLOWED = {
    "services/ucp_feed/",  # the lane itself
    "jobs/shopline_feed.py",  # its job
    "db/migrations/335_ucp_feed_copy.sql.disabled",  # the tables
    "db/migrations/down/335_ucp_feed_copy_down.sql",
    # The staging scrub's table registry: it must list every table to count it; it reads no content.
    "scripts/ops/reap_staging_preflight.py",
}
_SKIP_DIRS = {".git", "node_modules", "tests", "__pycache__", ".venv", "venv", ".claude", "probe_out"}


def test_no_module_outside_the_lane_names_the_feed_copy_tables():
    """A new reader of public.ucp_feed_* fails here (ADR-031 Amendment 3 item 7: a test fails when one appears)."""
    found = []
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if (
            path.suffix not in (".py", ".sql", ".disabled", ".js", ".ts")
            or _SKIP_DIRS & set(rel.parts)
            or not path.is_file()
        ):
            continue
        name = rel.as_posix()
        if any(name == a or (a.endswith("/") and name.startswith(a)) for a in _ALLOWED):
            continue
        if _TABLE_NAME.search(path.read_text("utf-8", errors="replace")):
            found.append(name)
    assert not found, f"only the feed lane may name the ucp_feed_ tables: {found}"


def test_the_lane_runs_no_ddl_and_has_no_search():
    assert not (ROOT / "services/ucp_feed/schema.sql").exists()
    assert not (ROOT / "services/ucp_feed/index.py").exists()
    ddl = re.compile(r"\b(CREATE|ALTER|DROP|TRUNCATE)\s+(TABLE|SCHEMA|INDEX|TEMP|TEMPORARY)\b", re.I)
    for path in [*(ROOT / "services/ucp_feed").glob("*.py"), ROOT / "jobs/shopline_feed.py"]:
        text = path.read_text("utf-8")
        assert not ddl.search(text), path
        assert "def search" not in text and "def install" not in text, path


def test_migration_335_is_hand_applied_and_never_read_by_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files, split_statements

    assert is_hand_applied_migration(str(MIGRATION))
    assert MIGRATION.name not in {Path(p).name for p in list_migration_files(str(ROOT))}
    body = "\n".join(line for line in DOWN.read_text("utf-8").splitlines() if not line.startswith("--"))
    assert len([s for s in split_statements(body) if s.strip()]) == 1
    assert body.strip().startswith("DO $down$")


# --- the database: hand-applied 335 on a throwaway Postgres --------------------------------------------------------

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://", "postgresql+asyncpg://"))
_SAFE = ("_test", "dialect_check")


def apply(path, url=None, options=""):
    """Run a migration file as its gated one-off does (scripts/ops/apply_parted_migration.py --apply)."""
    import importlib.util
    from urllib.parse import quote

    loaded = importlib.util.spec_from_file_location("apply_parted_migration", RUNNER)
    runner = importlib.util.module_from_spec(loaded)
    loaded.loader.exec_module(runner)
    url = (url or DATABASE_URL).replace("postgresql+asyncpg://", "postgresql://")
    if options:
        url = f"{url}{'&' if '?' in url else '?'}options={quote(options)}"
    lines = []
    code = runner.run([str(path), "--apply"], url=url, out=lines.append)
    return code, "\n".join(lines)


def q(dsn, sql, args=()):
    from services.ucp_feed.store import session

    with session(dsn) as db:
        with db.cursor() as c:
            c.execute(sql, args or None)
            found = c.fetchall() if c.description else None
        db.commit()
    return found


def drop_tables(dsn):
    for table in TABLES:
        q(dsn, f"DROP TABLE IF EXISTS public.{table}")


@pytest.fixture
def dsn():
    name = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not _IS_PG or not any(m in name for m in _SAFE):
        pytest.skip("needs a throwaway Postgres DATABASE_URL")
    url = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    drop_tables(url)
    code, printed = apply(MIGRATION, url)
    assert code == 0, printed
    yield url
    drop_tables(url)


def due(dsn):
    q(dsn, "UPDATE public.ucp_feed_polls SET next_at = now() WHERE source = %s", (SOURCE,))


def contract_changed(dsn, cfg):
    """A test that edits the config after a poll re-registers it, as a new source would be."""
    q(dsn, "UPDATE public.ucp_feed_polls SET contract = %s",
      (hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest(),))


def rows(dsn, feed=None):
    sql = """SELECT r.feed, r.product_id, r.merchant_id FROM public.ucp_feed_records r
               JOIN public.ucp_feed_snapshots s ON s.source = r.source AND s.feed = r.feed
                AND s.snapshot_id = r.snapshot_id AND s.active
              WHERE r.source = %s"""
    found = q(dsn, sql, (SOURCE,))
    return sorted((f, p, m) for f, p, m in found if feed is None or f == feed)


def all_rows(dsn, table="ucp_feed_records"):
    return q(dsn, f"SELECT count(*) FROM public.{table}")[0][0]


def next_in(dsn):
    return q(dsn, "SELECT extract(epoch FROM next_at - now())::int FROM public.ucp_feed_polls WHERE source = %s",
             (SOURCE,))[0][0]


async def test_full_cycle(dsn, key):
    p = Partner()
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["status"] == "published", result
    assert {n: r["kept"] for n, r in result["feeds"].items()} == {"merchants": 1, "us-en": 2, "ca-en": 1}
    assert [url for url, h in p.calls if h] == [p.cfg["list_endpoint"]]
    assert rows(dsn) == [("ca-en", "p1", "merchant-1"), ("us-en", "p1", "merchant-1"), ("us-en", "p2", "merchant-1")]
    (stored,) = q(dsn, """SELECT market, currency, seller_domain, variant_ids, gtins, title, description,
                                 body, prices_kept FROM public.ucp_feed_records WHERE feed = 'ca-en'""")
    assert stored == ("CA", "CAD", None, ["v-p1"], ["00012345678905"], "Amber Lip Balm", "hydrating",
                      product(currency="CAD"), True)
    assert q(dsn, "SELECT merchant_id, name FROM public.ucp_feed_merchants") == [("merchant-1", "Example Store")]
    assert 7100 < next_in(dsn) <= 7200  # the advertised PT2H, after a full success
    assert (await sync(dsn, p.cfg, mode="on", request=p.get))["status"] == "deferred"
    due(dsn)
    p.calls.clear()
    assert (await sync(dsn, p.cfg, mode="on", request=p.get))["status"] == "unchanged"
    assert len(p.calls) == 3 and p.calls[-1][1]["if-none-match"] == '"v1"'
    due(dsn)
    p.put("us-en", [[product("p3", "Satin Tint")]], NEXT)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "published", "kept": 1}
    assert result["feeds"]["ca-en"] == {"status": "unchanged"}
    assert rows(dsn) == [("ca-en", "p1", "merchant-1"), ("us-en", "p3", "merchant-1")]
    assert all_rows(dsn) == 2  # the replaced snapshot's rows are gone, not just unpointed
    due(dsn)
    del p.entries["ca-en"]
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["retired"] == 1 and result["feeds"]["ca-en"] == {"status": "retired"}
    assert rows(dsn) == [("us-en", "p3", "merchant-1")] and all_rows(dsn) == 1
    assert not q(dsn, "SELECT 1 FROM public.ucp_feed_snapshots WHERE cardinality(cleanup_ids) > 0")


@pytest.mark.parametrize(
    "failure",
    ["digest", "retry", "orphan", "stale", "duplicate", "truncated", "no_digest", "description_string"],
)
async def test_a_failing_feed_keeps_its_copy_while_the_others_publish(dsn, key, failure):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    due(dsn)
    p.put("ca-en", [[product("p4", "New Shade", "CAD")]], NEXT)
    last = product("p3")
    if failure == "orphan":
        last["metadata"]["merchant_id"] = "unknown"
    if failure == "description_string":
        last["description"] = "a bare string is not the draft shape"
    when = "2026-01-01T00:00:00Z" if failure == "stale" else NEXT
    p.put("us-en", [[product()], [product() if failure == "duplicate" else last]], when)
    f = p.manifest("us-en")["files"][1]
    if failure == "digest":
        p.files[f["url"]] = b"damaged"
    if failure == "retry":
        p.files[f["url"]] = RetryLater(10000)
    if failure == "truncated":
        p.cfg["require_digest"] = False
        contract_changed(dsn, p.cfg)
        del f["digest"]
        p.files[f["url"]] = p.files[f["url"]][:-6]
    if failure == "no_digest":
        del f["digest"]
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["status"] == "partial", result
    assert result["feeds"]["us-en"]["status"] == "failed"
    code = result["feeds"]["us-en"]["code"]
    assert code == {"digest": "digest_mismatch", "retry": "retry_later", "orphan": "too_many_malformed",
                    "stale": "stale_snapshot", "duplicate": "duplicate_record", "truncated": "corrupt_file:EOFError",
                    "no_digest": "missing_digest", "description_string": "too_many_malformed"}[failure]
    # The failed feed keeps its last copy; the other feed's new snapshot is published.
    assert rows(dsn, "us-en") == [("us-en", "p1", "merchant-1"), ("us-en", "p2", "merchant-1")]
    assert rows(dsn, "ca-en") == [("ca-en", "p4", "merchant-1")]
    assert all_rows(dsn) == 3, "no staged row of the refused snapshot is left"
    # A failure retries on the short backoff, never at the advertised interval; a Retry-After is obeyed.
    wait = next_in(dsn)
    if failure == "retry":
        assert 9990 < wait <= 10000
    else:
        assert BACKOFF_SECONDS - 10 < wait <= BACKOFF_SECONDS
    validators = q(dsn, "SELECT validators FROM public.ucp_feed_polls")[0][0]
    assert "if-none-match" not in validators, "a 304 must not hide the feed still to retry"


async def test_malformed_records_are_skipped_and_counted_up_to_the_threshold(dsn, key):
    p = Partner()
    good = [product(f"g{i}", f"Shade {i}") for i in range(300)]
    nul, surrogate = product("bad1"), product("bad2")
    nul["title"] = "x\u0000"
    surrogate["variants"][0]["title"] = "x\ud800"
    p.put("us-en", [good, [nul, surrogate]])
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "published", "kept": 300, "skipped": {"bad_string": 2}}
    assert q(dsn, "SELECT record_count, skipped FROM public.ucp_feed_snapshots WHERE feed = 'us-en'") == [
        (300, {"bad_string": 2})]
    due(dsn)
    p.put("us-en", [good[:50], [nul]], NEXT)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "failed", "code": "too_many_malformed"}
    assert len(rows(dsn, "us-en")) == 300
    due(dsn)
    p.cfg["max_skipped_ratio"] = 0.05
    contract_changed(dsn, p.cfg)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"]["kept"] == 50


async def test_shadow_counts_and_writes_no_copy(dsn, key):
    p = Partner()
    result = await sync(dsn, p.cfg, mode="shadow", request=p.get)
    assert result["status"] == "published" and result["mode"] == "shadow"
    assert {n: r["status"] for n, r in result["feeds"].items()} == {
        "merchants": "checked", "us-en": "checked", "ca-en": "checked"}
    for table in ("ucp_feed_records", "ucp_feed_snapshots", "ucp_feed_merchants"):
        assert all_rows(dsn, table) == 0, table
    (status, counts, mode) = q(dsn, "SELECT last_status, last_counts, mode FROM public.ucp_feed_polls")[0]
    assert (status, mode) == ("published", "shadow") and counts["feeds"]["us-en"]["kept"] == 2
    due(dsn)
    p.put("us-en", [[product("p2")]], NEXT)
    result = await sync(dsn, p.cfg, mode="shadow", request=p.get)
    assert result["feeds"]["ca-en"] == {"status": "unchanged"}
    assert result["feeds"]["us-en"] == {"status": "checked", "kept": 1}
    # Switching to `on` ignores what shadow saw: the whole copy is written.
    due(dsn)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert {n: r["status"] for n, r in result["feeds"].items()} == {
        "merchants": "published", "us-en": "published", "ca-en": "published"}
    assert len(rows(dsn)) == 2


async def test_on_needs_terms_that_allow_keeping(dsn, key):
    p = Partner()
    p.cfg["terms"]["keep"] = False
    with pytest.raises(FeedError, match="terms_forbid_keep"):
        await sync(dsn, p.cfg, mode="on", request=p.get)
    with pytest.raises(FeedError, match="lane_off"):
        await sync(dsn, p.cfg, mode="off", request=p.get)
    assert (await sync(dsn, p.cfg, mode="shadow", request=p.get))["status"] == "published"
    assert all_rows(dsn) == 0


async def test_without_keep_prices_no_price_or_stock_is_written(dsn, key):
    p = Partner()
    p.cfg["terms"]["keep_prices"] = False
    await sync(dsn, p.cfg, mode="on", request=p.get)
    stored = q(dsn, "SELECT body, prices_kept FROM public.ucp_feed_records")
    assert len(stored) == 3
    for body, kept in stored:
        assert kept is False
        text = json.dumps(body)
        assert "price" not in text and "availability" not in text and "1299" not in text
        assert body["title"] and body["variants"][0]["id"]


async def test_a_market_outside_the_grant_is_not_kept(dsn, key):
    p = Partner()
    p.cfg["terms"]["scope_markets"] = ["US"]
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["ca-en"] == {"status": "out_of_scope"} and result["status"] == "published"
    assert {f for f, _, _ in rows(dsn)} == {"us-en"}


async def test_merchant_withdrawal_deletes_its_products(dsn, key):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    assert len(rows(dsn)) == 3
    due(dsn)
    p.put("merchants", [[{"id": "m2", "name": "Other Store"}]], NEXT)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["withdrawn"] == 3 and rows(dsn) == [] and all_rows(dsn) == 0
    assert q(dsn, "SELECT sum(record_count) FROM public.ucp_feed_snapshots WHERE NOT merchant_feed")[0][0] == 0
    due(dsn)
    del p.entries["merchants"]
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["retired"] == 3
    assert not q(dsn, "SELECT feed FROM public.ucp_feed_snapshots WHERE active")


async def test_a_failing_feed_does_not_block_a_withdrawal(dsn, key):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    due(dsn)
    p.put("merchants", [[{"id": "m2", "name": "Other Store"}]], NEXT)
    p.put("ca-en", [[product(currency="CAD")]], "2026-01-01T00:00:00Z")  # stale: refused
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["ca-en"] == {"status": "failed", "code": "stale_snapshot"}
    assert result["withdrawn"] == 3 and rows(dsn) == []


async def test_overlapping_polls_and_not_modified(dsn, key):
    from services.ucp_feed.store import Store, session

    partner = Partner()
    with session(dsn) as db:
        assert Store(db, SOURCE).lock()
        assert (await sync(dsn, partner.cfg, mode="on", request=partner.get))["status"] == "busy"
        assert not partner.calls
    await sync(dsn, partner.cfg, mode="on", request=partner.get)
    due(dsn)

    @asynccontextmanager
    async def conditional(url, **kwargs):
        if url == partner.cfg["list_endpoint"]:
            assert kwargs["headers"]["if-none-match"] == '"v1"'
            yield Download(None, b"", unchanged=True)
        else:
            async with partner.get(url, **kwargs) as data:
                yield data

    result = await sync(dsn, partner.cfg, mode="on", request=conditional)
    assert result["status"] == "unchanged" and result["next_poll_seconds"] == 7200
    assert len(rows(dsn)) == 3


async def test_a_changed_configuration_is_refused(dsn, key):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    due(dsn)
    p.cfg["file_hosts"] = ["cdn.example", "cdn2.example"]
    with pytest.raises(FeedError, match="source_configuration_changed"):
        await sync(dsn, p.cfg, mode="on", request=p.get)


async def test_never_backwards_at_the_flip_and_each_batch_is_bounded(dsn, key):
    from services.ucp_feed.store import Store, session

    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    with session(dsn) as db:
        store = Store(db, SOURCE)
        store.stage_begin("us-en", "0" * 32, False)
        with pytest.raises(FeedError, match="stale_snapshot"):
            store.flip("us-en", "0" * 32, {**p.entries["us-en"], "generated_at": "2026-01-01T00:00:00Z"},
                       "a" * 64, False, "US", "USD", 0, {})
        with store.tx() as c:
            c.execute("SHOW statement_timeout")
            assert c.fetchone()[0] == "30s"
            c.execute("SHOW lock_timeout")
            assert c.fetchone()[0] == "3s"
    assert len(rows(dsn, "us-en")) == 2


async def test_what_a_dead_poll_left_is_deleted_by_the_next(dsn, key):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    orphan = "f" * 32
    q(dsn, "UPDATE public.ucp_feed_snapshots SET cleanup_ids = cleanup_ids || %s::text[] WHERE feed = 'us-en'",
      ([orphan],))
    q(dsn, """INSERT INTO public.ucp_feed_records (source, feed, snapshot_id, market, currency, merchant_id,
              product_id, variant_ids, title, body, prices_kept)
              SELECT source, feed, %s, market, currency, merchant_id, product_id, variant_ids, title, body, prices_kept
                FROM public.ucp_feed_records WHERE feed = 'us-en'""", (orphan,))
    assert all_rows(dsn) == 5
    due(dsn)
    await sync(dsn, p.cfg, mode="on", request=p.get)
    assert all_rows(dsn) == 3
    assert not q(dsn, "SELECT 1 FROM public.ucp_feed_snapshots WHERE cardinality(cleanup_ids) > 0")


async def test_per_poll_caps(dsn, key):
    p = Partner(limits={"files": 2})
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    # merchants (1 file) then ca-en (1 file) fit; us-en's 2 files do not.
    assert result["feeds"]["us-en"] == {"status": "failed", "code": "poll_cap_reached"}
    assert {f for f, _, _ in rows(dsn)} == {"ca-en"}
    for table in ("ucp_feed_records", "ucp_feed_merchants", "ucp_feed_snapshots", "ucp_feed_polls"):
        q(dsn, f"DELETE FROM public.{table}")
    p = Partner(limits={"records": 2})
    p.put("ca-en", [[product(currency="CAD"), product("p9", currency="CAD")]])
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["ca-en"] == {"status": "failed", "code": "poll_cap_records"}
    assert result["feeds"]["us-en"] == {"status": "failed", "code": "poll_cap_reached"}
    assert rows(dsn) == [] and all_rows(dsn) == 0


async def test_large_multi_file_snapshot_in_batches(dsn, key):
    p = Partner()
    p.put(
        "us-en",
        [
            [product(str(i), f"Shade {i}") for i in range(start, start + 401)]
            for start in (0, 401, 802)
        ],
    )
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"]["kept"] == 1203
    assert len(rows(dsn, "us-en")) == 1203
    due(dsn)
    p.put("us-en", [[product("only")]], NEXT)
    await sync(dsn, p.cfg, mode="on", request=p.get)
    assert rows(dsn, "us-en") == [("us-en", "only", "merchant-1")] and all_rows(dsn) == 2


async def test_parquet_feed_end_to_end(dsn, key):
    arrow = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    p = Partner()
    buf = io.BytesIO()
    pq.write_table(arrow.Table.from_pylist([product("pq1"), product("pq2")]), buf)
    p.put("us-en", [buf.getvalue()], raw=True)
    p.entries["us-en"]["format"] = p.manifest("us-en")["format"] = spec.PARQUET
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "published", "kept": 2}


# --- review regressions (each was a probe that failed on 15745e318) -----------------------------------------------


async def test_a_failed_delete_of_the_replaced_snapshot_keeps_the_new_one_active(dsn, key, monkeypatch, caplog):
    import psycopg2.errors

    from services.ucp_feed import store as storemod

    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    (old,) = q(dsn, "SELECT snapshot_id FROM public.ucp_feed_snapshots WHERE feed = 'us-en'")[0]
    due(dsn)
    p.put("us-en", [[product("p3", "Satin Tint")]], NEXT)
    real = storemod.Store.discard

    def timed_out(self, feed, snapshot_id):
        if snapshot_id == old:
            raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
        return real(self, feed, snapshot_id)

    monkeypatch.setattr(storemod.Store, "discard", timed_out)
    caplog.set_level(logging.WARNING, logger="services.ucp_feed")
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "published", "kept": 1}
    assert rows(dsn, "us-en") == [("us-en", "p3", "merchant-1")], "the active snapshot keeps its rows"
    assert "old_snapshot_cleanup_deferred" in caplog.text
    assert q(dsn, "SELECT cleanup_ids FROM public.ucp_feed_snapshots WHERE feed = 'us-en'") == [([old],)]
    assert all_rows(dsn) == 4  # ca-en 1, us-en new 1, us-en replaced 2 (still listed for cleanup)
    monkeypatch.setattr(storemod.Store, "discard", real)
    due(dsn)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "unchanged"}
    assert rows(dsn, "us-en") == [("us-en", "p3", "merchant-1")] and all_rows(dsn) == 2
    assert not q(dsn, "SELECT 1 FROM public.ucp_feed_snapshots WHERE cardinality(cleanup_ids) > 0")


async def test_a_number_postgres_cannot_store_is_a_skip_in_shadow_and_on(dsn, key):
    p = Partner()
    p.cfg["max_skipped_ratio"] = 0.9
    good = json.dumps(product(currency="CAD")).encode()
    bad = json.dumps(product("p9", currency="CAD")).encode().replace(b'"title"', b'"weight": 1e400, "title"')
    p.put("ca-en", [gzip.compress(good + b"\n" + bad + b"\n")], raw=True)
    shadow = await sync(dsn, p.cfg, mode="shadow", request=p.get)
    assert shadow["feeds"]["ca-en"] == {"status": "checked", "kept": 1, "skipped": {"bad_number": 1}}
    q(dsn, "DELETE FROM public.ucp_feed_polls")
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["status"] == "published", result
    assert result["feeds"]["ca-en"] == {"status": "published", "kept": 1, "skipped": {"bad_number": 1}}
    assert rows(dsn, "ca-en") == [("ca-en", "p1", "merchant-1")]


async def test_a_value_the_database_refuses_fails_that_feed_only(dsn, key, monkeypatch):
    from services.ucp_feed import contract

    p = Partner()
    # Whatever slips past validation and is refused by Postgres (here: the value check disabled). A NUL in the
    # jsonb body is refused by the server (a DataError); one in a text column by psycopg2 itself (a ValueError).
    monkeypatch.setattr(contract, "check_values", lambda record: None)
    in_body, in_title = product("p9"), product("p8")
    in_body["metadata"]["note"] = "x\u0000y"
    in_title["title"] = "x\u0000y"
    p.put("us-en", [[in_body]])
    p.put("ca-en", [[in_title]])
    p.entries["ca-en"]["context"]["currency"] = "USD"
    p.manifest("ca-en")["context"]["currency"] = "USD"
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["status"] == "partial", result
    for feed in ("us-en", "ca-en"):
        assert result["feeds"][feed] == {"status": "failed", "code": "record_refused_by_database"}
    assert result["feeds"]["merchants"]["status"] == "published"
    assert rows(dsn) == [] and all_rows(dsn) == 0, "no staged row of a refused snapshot is left"


async def test_generated_at_with_more_than_microseconds_reads_unchanged_on_the_next_poll(dsn, key):
    p = Partner()
    p.put("us-en", [[product()]], "2026-12-17T10:00:00.1234567Z")
    first = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert first["feeds"]["us-en"]["status"] == "published"
    (held,) = q(dsn, "SELECT generated_at FROM public.ucp_feed_snapshots WHERE feed = 'us-en'")[0]
    assert held == datetime(2026, 12, 17, 10, 0, 0, 123456, tzinfo=timezone.utc)
    due(dsn)
    second = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert second["feeds"]["us-en"] == {"status": "unchanged"} and second["status"] == "unchanged"


@pytest.mark.parametrize("damage", ["corrupt_deflate", "read_error", "connect_error", "recursion"])
async def test_any_file_failure_fails_that_feed_and_the_poll_goes_on(dsn, key, monkeypatch, damage):
    import httpcore

    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    due(dsn)
    del p.entries["us-en"]  # retired by this same poll, whatever happens to ca-en
    url = None
    if damage == "corrupt_deflate":
        good = gzip.compress(json.dumps(product(currency="CAD")).encode() + b"\n" * 1000)
        bad = bytearray(good)
        bad[20:40] = b"\xff" * 20
        p.put("ca-en", [bytes(bad)], NEXT, raw=True)
    else:
        p.put("ca-en", [[product("p4", currency="CAD")]], NEXT)
        url = p.manifest("ca-en")["files"][0]["url"]
        if damage == "read_error":
            p.files[url] = httpcore.ReadError("connection reset")
        elif damage == "connect_error":
            p.files[url] = httpcore.ConnectError("refused")
        else:
            p.files[url] = RecursionError("maximum recursion depth exceeded")
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["status"] == "partial", result
    assert result["feeds"]["us-en"] == {"status": "retired"} and rows(dsn, "us-en") == []
    code = result["feeds"]["ca-en"]["code"]
    if damage == "corrupt_deflate":
        assert code.startswith("corrupt_file:"), code
    else:
        assert code == {"read_error": "transport_read_error",
                        "connect_error": "transport_connect_error",
                        "recursion": "unreadable_file:RecursionError"}[damage]
    assert rows(dsn, "ca-en") == [("ca-en", "p1", "merchant-1")], "the failed feed keeps its last copy"


async def test_a_withdrawal_a_failed_poll_did_not_finish_is_finished_by_the_next(dsn, key, monkeypatch):
    import psycopg2.errors

    from services.ucp_feed import store as storemod

    p = Partner()
    p.put("merchants", [[{"id": "merchant-1", "name": "Example Store"}, {"id": "m2", "name": "Other Store"}]])
    other = product("p2", "Berry Tint")
    other["metadata"]["merchant_id"] = "m2"
    p.put("us-en", [[product()], [other]])
    await sync(dsn, p.cfg, mode="on", request=p.get)
    assert ("us-en", "p2", "m2") in rows(dsn)
    due(dsn)
    p.put("merchants", [[{"id": "merchant-1", "name": "Example Store"}]], NEXT)
    real = storemod.Store.withdraw

    def interrupted(self, merchants):
        raise psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")

    monkeypatch.setattr(storemod.Store, "withdraw", interrupted)
    with pytest.raises(psycopg2.errors.QueryCanceled):
        await sync(dsn, p.cfg, mode="on", request=p.get)
    # The merchant feed's flip committed before the withdrawal failed.
    assert q(dsn, "SELECT merchant_id FROM public.ucp_feed_merchants") == [("merchant-1",)]
    assert ("us-en", "p2", "m2") in rows(dsn)
    monkeypatch.setattr(storemod.Store, "withdraw", real)
    due(dsn)
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["merchants"] == {"status": "unchanged"}
    assert result["withdrawn"] == 1 and ("us-en", "p2", "m2") not in rows(dsn)

    # A 304 poll re-applies it too.
    q(dsn, """INSERT INTO public.ucp_feed_records (source, feed, snapshot_id, market, currency, merchant_id,
              product_id, variant_ids, title, body, prices_kept)
              SELECT source, feed, snapshot_id, market, currency, 'm2', 'p2', variant_ids, title, body, prices_kept
                FROM public.ucp_feed_records WHERE feed = 'us-en' AND product_id = 'p1'""")
    due(dsn)

    @asynccontextmanager
    async def not_modified(url, **kwargs):
        if url == p.cfg["list_endpoint"]:
            yield Download(None, b"", unchanged=True, retry_after=9000)
        else:
            async with p.get(url, **kwargs) as data:
                yield data

    result = await sync(dsn, p.cfg, mode="on", request=not_modified)
    assert result["status"] == "unchanged" and result["next_poll_seconds"] == 9000
    assert ("us-en", "p2", "m2") not in rows(dsn)


async def test_without_the_merchant_feed_a_refused_catalog_is_retired_too(dsn, key):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    due(dsn)
    del p.entries["merchants"]
    p.entries["us-en"]["interval"] = "P1M"  # refused by the list check: lands in `failed`, not in feeds
    result = await sync(dsn, p.cfg, mode="on", request=p.get)
    assert result["feeds"]["us-en"] == {"status": "retired"}
    assert result["feeds"]["ca-en"] == {"status": "retired"}
    assert rows(dsn) == [] and all_rows(dsn) == 0
    assert not q(dsn, "SELECT feed FROM public.ucp_feed_snapshots WHERE active")


async def test_shadow_leaves_cleanup_to_the_next_on_poll(dsn, key):
    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    orphan = "e" * 32
    q(dsn, "UPDATE public.ucp_feed_snapshots SET cleanup_ids = cleanup_ids || %s::text[] WHERE feed = 'us-en'",
      ([orphan],))
    q(dsn, """INSERT INTO public.ucp_feed_records (source, feed, snapshot_id, market, currency, merchant_id,
              product_id, variant_ids, title, body, prices_kept)
              SELECT source, feed, %s, market, currency, merchant_id, product_id, variant_ids, title, body, prices_kept
                FROM public.ucp_feed_records WHERE feed = 'us-en'""", (orphan,))
    due(dsn)
    await sync(dsn, p.cfg, mode="shadow", request=p.get)
    assert all_rows(dsn) == 5, "shadow deletes nothing"
    due(dsn)
    await sync(dsn, p.cfg, mode="on", request=p.get)
    assert all_rows(dsn) == 3
