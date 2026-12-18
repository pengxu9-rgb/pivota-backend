"""Offline replay of rows shaped like SHOPLINE's sample. Every GET is intercepted, all keys are ephemeral, every host
is a reserved `.example` name."""

import base64
import gzip
import json
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from services.ucp_feed import shopline as sl
from services.ucp_feed.sync import BACKOFF_SECONDS, inventory, sync
from services.ucp_feed.transport import FeedError, RetryLater
from tests.test_shopline_feed import (
    ROOT,
    SOURCE,
    all_rows,
    download,
    dsn,
    due,
    key,
    profile,
    q,
    rows,  # noqa: F401
)

SAMPLE = ROOT / "tests/fixtures/shopline"
MERCHANT = json.loads((SAMPLE / "shopline-merchant.jsonl").read_text())
PRODUCT = json.loads((SAMPLE / "shopline-product.jsonl").read_text())
EXAMPLE = json.loads((ROOT / "docs/shopline-direct.example.json").read_text())
API_HOST = EXAMPLE["api_host"]
FILES_HOST = urlsplit(MERCHANT["product_feed_url"]).hostname
MERCHANTS_URL = f"https://{API_HOST}/v1/merchants"
CDN = MERCHANT["product_feed_url"]
API = f"https://{API_HOST}/v1/markets/US/stores/9988/products"
OTHER = dict(
    MERCHANT,
    merchant_id="different-id",
    name="Other Shop",
    product_feed_url=API,
    ucp_profile="https://other-shop.example.com/.well-known/ucp",
    domains=["www.other-shop.example.com", "OTHER-SHOP.EXAMPLE.COM"],
)
OTHER_PRODUCT = dict(PRODUCT, url="https://other-shop.example.com/products/classic-tee")
DAY = "Thu, 17 Dec 2026 10:00:00 GMT"
NEXT = "Fri, 18 Dec 2026 10:00:00 GMT"


def lines(*items):
    return b"".join(json.dumps(item).encode() + b"\n" for item in items)


def compressed(*items):
    return gzip.compress(lines(*items), mtime=0)


def merchant(tag, **extra):
    domain = f"{tag}.example.com"
    return {
        "merchant_id": f"m-{tag}",
        "name": f"Shop {tag}",
        "domains": [domain],
        "ucp_profile": f"https://{domain}/.well-known/ucp",
        "product_feed_url": f"https://{FILES_HOST}/{tag}.jsonl.gz",
        **extra,
    }


def product(tag, **extra):
    return dict(PRODUCT, id=f"{tag}-1", url=f"https://{tag}.example.com/products/x", **extra)


class Partner:
    def __init__(self):
        self.cfg = json.loads((ROOT / "docs/shopline-direct.example.json").read_text())
        self.cfg.update(source=SOURCE, file_hosts=[FILES_HOST])
        self.cfg["terms"].update(grant="example-test", keep=True, keep_prices=True)
        self.files = {
            MERCHANTS_URL: lines(MERCHANT, OTHER),
            CDN: compressed(PRODUCT),
            API: compressed(OTHER_PRODUCT),
        }
        self.calls = []
        self.modified = DAY
        self.digests = {}

    @asynccontextmanager
    async def get(self, url, *, hosts, headers=None, limit=None):
        self.calls.append((url, headers))
        assert hosts == [urlsplit(url).hostname]
        if url == self.cfg["agent_profile"]:
            assert headers is None
            yield download(json.dumps(profile(self.cfg)).encode())
            return
        raw = self.files[url]
        if isinstance(raw, Exception):
            raise raw
        data = download(raw)
        data.modified = self.modified
        digest = "sha-256=:" + base64.b64encode(data.digest).decode() + ":"
        data.content_digest = self.digests.get(url, digest)
        yield data

    async def poll(self, dsn, mode="on"):
        return await sync(dsn, self.cfg, mode=mode, request=self.get)


def verify(public, url, headers):
    assert set(headers) == {"ucp-agent", "signature-input", "signature"}
    params = headers["signature-input"].removeprefix("sig1=")
    assert params.startswith('("@method" "@authority" "@path" "ucp-agent")')
    base = "\n".join(
        [
            '"@method": GET',
            f'"@authority": {API_HOST}',
            f'"@path": {urlsplit(url).path}',
            '"ucp-agent": ' + headers["ucp-agent"],
            '"@signature-params": ' + params,
        ]
    )
    raw = base64.b64decode(headers["signature"][6:-1])
    assert len(raw) == 64
    signature = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public.verify(signature, base.encode(), ec.ECDSA(hashes.SHA256()))


async def test_discover_roster_only(key):
    p = Partner()
    assert await inventory(p.cfg, request=p.get) == [{"id": sl.ROSTER, "merchants": 2, "market": "US"}]
    assert len(p.calls) == 2
    verify(key, *p.calls[-1])
    assert p.calls[-1][0] == MERCHANTS_URL


@pytest.mark.parametrize(
    "url",
    [
        API + "?token=not-allowed",
        API + "#fragment",
        API.replace("US", "CA"),
        API.replace("9988", ".."),
        API.replace("9988", "%2F"),
        API.replace("9988", "id/path"),
        API.replace(API_HOST, API_HOST + ".example"),
        API.replace(API_HOST, "user@" + API_HOST),
        MERCHANTS_URL,
        "https://127.0.0.1/p",
        None,
    ],
)
async def test_unapproved_product_route_never_requested(key, url):
    p = Partner()
    p.files[MERCHANTS_URL] = lines(dict(MERCHANT, product_feed_url=url))
    with pytest.raises(FeedError):
        await inventory(p.cfg, request=p.get)
    assert len(p.calls) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"domains": "acme.example.com"},
        {"domains": ["other.example.com"]},
        {"domains": []},
        {"ucp_profile": "https://acme.example.com/checkout"},
        {"merchant_id": ""},
        {"product_feed_url": None},
        {"store_id": ""},
    ],
)
def test_identity_is_required(change):
    with pytest.raises(FeedError):
        sl.parse_merchant(dict(MERCHANT, **change), Partner().cfg)


async def test_direct_contract_refusals_before_network_or_database(key, monkeypatch):
    p = Partner()
    for override in (
        {"adapter": "typo"},
        {"file_hosts": [API_HOST]},
        {"file_hosts": [API_HOST + "."]},
        {"file_hosts": [FILES_HOST.upper()]},
        {"file_hosts": ["192.0.2.10"]},
        {"api_host": None},
        {"api_host": "192.0.2.10"},
        {"api_host": API_HOST.upper()},
        {"api_host": API_HOST + ":8443"},
        {"api_host": "feeds.internal"},
        {"product_encoding": "guess"},
        {"terms": dict(p.cfg["terms"], scope_markets=["CA"])},
        {"require_digest": False},
        {"terms": dict(p.cfg["terms"], keep=False)},
        {"interval": "PT0S"},
        {"catalogs": {}},
    ):
        with pytest.raises(FeedError):
            await sync("", {**p.cfg, **override}, mode="on", request=p.get)
    assert not p.calls
    monkeypatch.delenv("UCP_AGENT_SIGNING_PRIVATE_KEY")
    with pytest.raises(FeedError, match="missing_or_mismatched_agent_key"):
        await inventory(p.cfg, request=p.get)
    assert len(p.calls) == 1


async def test_dual_route_copy_and_signed_paths(dsn, key):
    p = Partner()
    result = await p.poll(dsn)
    assert result["status"] == "published" and result["next_poll_seconds"] == 86400
    assert [u for u, _ in p.calls] == [p.cfg["agent_profile"], MERCHANTS_URL, CDN, API]
    verify(key, *p.calls[1])
    verify(key, *p.calls[3])
    assert p.calls[2][1] is None
    assert len({f for f, _, _ in rows(dsn)}) == 2
    assert {(pid, mid) for _, pid, mid in rows(dsn)} == {("Product/123", m["merchant_id"]) for m in (MERCHANT, OTHER)}
    found = q(dsn, "SELECT body, market, currency FROM public.ucp_feed_records ORDER BY merchant_id")
    assert found == [(PRODUCT, "US", "USD"), (OTHER_PRODUCT, "US", "USD")]
    assert sorted(q(dsn, "SELECT seller_domain FROM public.ucp_feed_merchants")) == [
        ("acme.example.com",),
        ("other-shop.example.com",),
    ]
    assert (await p.poll(dsn))["status"] == "deferred"
    due(dsn)
    assert (await p.poll(dsn))["status"] == "unchanged"
    assert len(p.calls) == 8  # unchanged roster must never hide a new product snapshot


async def test_shadow_and_redaction(dsn, key):
    p = Partner()
    p.cfg.update(merchant_encoding="jsonl.gz", product_encoding="jsonl", interval="PT6H")
    p.cfg["terms"]["keep_prices"] = False
    url = CDN + "?ticket=do-not-log"
    p.files = {MERCHANTS_URL: compressed(dict(MERCHANT, product_feed_url=url)), url: lines(PRODUCT)}
    result = await p.poll(dsn, "shadow")
    assert result["status"] == "checked" and result["next_poll_seconds"] == 21600
    assert not all_rows(dsn) and not all_rows(dsn, "ucp_feed_snapshots") and not all_rows(dsn, "ucp_feed_merchants")
    state = str(q(dsn, "SELECT * FROM public.ucp_feed_polls")) + str(result)
    for fragment in ("do-not-log", "example.com", "acme-store-001", "Classic Tee", FILES_HOST, API_HOST):
        assert fragment not in state
    due(dsn)
    assert (await p.poll(dsn))["status"] == "published"
    body = q(dsn, "SELECT body FROM public.ucp_feed_records")[0][0]
    assert "price_range" not in body and "price" not in body["variants"][0]
    assert "availability" not in body["variants"][0]
    assert body["variants"][0]["sku"] == "TEE-RED-S"


async def test_partial_retry_and_withdrawal(dsn, key):
    p = Partner()
    await p.poll(dsn)
    due(dsn)
    p.files[CDN] = RetryLater(7200)
    p.files[API] = compressed(dict(OTHER_PRODUCT, id="Product/124"))
    p.modified = NEXT
    result = await p.poll(dsn)
    assert result["status"] == "partial" and result["next_poll_seconds"] == 7200
    assert {(pid, mid) for _, pid, mid in rows(dsn)} == {
        ("Product/123", "acme-store-001"),
        ("Product/124", "different-id"),
    }
    due(dsn)
    p.modified = "Sat, 19 Dec 2026 10:00:00 GMT"
    p.files[MERCHANTS_URL] = lines(OTHER)
    result = await p.poll(dsn)
    assert result["retired"] == 1
    assert all_rows(dsn) == all_rows(dsn, "ucp_feed_merchants") == 1
    assert rows(dsn)[0][2] == "different-id"


async def test_invalid_roster_never_withdraws(dsn, key):
    p = Partner()
    await p.poll(dsn)
    baseline = rows(dsn)
    for raw, timestamp in [
        (b"", NEXT),
        (lines(OTHER) + b"{", NEXT),
        (lines(OTHER, OTHER), NEXT),
        (lines(OTHER, dict(OTHER, merchant_id="third")), NEXT),
        (lines(OTHER), DAY),
        (lines(OTHER), "Wed, 16 Dec 2026 10:00:00 GMT"),
        (lines(OTHER), ""),
    ]:
        due(dsn)
        p.files[MERCHANTS_URL] = raw
        p.modified = timestamp
        p.calls.clear()
        result = await p.poll(dsn)
        assert result["status"] == "failed" and len(p.calls) == 2
        assert rows(dsn) == baseline and all_rows(dsn, "ucp_feed_merchants") == 2


async def test_invalid_store_keeps_last_copy_even_after_staging(dsn, key, monkeypatch):
    monkeypatch.setattr("services.ucp_feed.sync.STAGE_ROWS", 1)
    p = Partner()
    await p.poll(dsn)
    p.modified = NEXT
    baseline = rows(dsn)
    no_url = {k: v for k, v in OTHER_PRODUCT.items() if k != "url"}
    for raw in (
        compressed(OTHER_PRODUCT)[:-4],
        compressed(),
        compressed(OTHER_PRODUCT, OTHER_PRODUCT),
        compressed(dict(OTHER_PRODUCT, merchant_id="other")),
        compressed(dict(OTHER_PRODUCT, store_id="1234")),
        compressed(dict(OTHER_PRODUCT, url="https://other.example/p")),
        compressed(PRODUCT),  # another merchant's page
        compressed(OTHER_PRODUCT, dict(no_url, id="Product/9")),
        compressed(OTHER_PRODUCT, {}),
        gzip.compress(lines(OTHER_PRODUCT) + b"broken"),
    ):
        due(dsn)
        p.files[API] = raw
        result = await p.poll(dsn)
        assert result["status"] == "partial" and result["next_poll_seconds"] == BACKOFF_SECONDS
        assert rows(dsn) == baseline and all_rows(dsn) == 2
    for value in (None, "sha-256=:bogus:"):
        due(dsn)
        p.digests[API] = value
        p.files[API] = compressed(dict(OTHER_PRODUCT, id="Product/125"))
        assert (await p.poll(dsn))["status"] == "partial"
        assert rows(dsn) == baseline


async def test_explicit_empty_with_digest_and_file_cap(dsn, key):
    p = Partner()
    p.cfg.update(allow_empty=True, limits={"files": 2})
    result = await p.poll(dsn)
    assert result["status"] == "failed" and len(p.calls) == 2
    p.files[MERCHANTS_URL] = lines(OTHER)
    due(dsn)
    assert (await p.poll(dsn))["status"] == "published"
    assert all_rows(dsn) == 1
    p.modified = NEXT
    p.files[MERCHANTS_URL] = b""
    due(dsn)
    assert (await p.poll(dsn))["retired"] == 1
    assert all_rows(dsn) == all_rows(dsn, "ucp_feed_merchants") == 0


async def test_transport_verifies_full_download(monkeypatch):
    from services.ucp_feed.transport import fetch
    from tests.test_shopline_feed import _wire, _Response

    response = _Response(headers=[(b"content-digest", b"sha-256=:example:")], data=b"row")
    _wire(monkeypatch, ["192.0.2.1"], lambda _: response)
    async with fetch(CDN, hosts=[FILES_HOST]) as data:
        assert data.content_digest == "sha-256=:example:"
    for header, code in [
        ((b"content-range", b"bytes 0-2/5"), "partial_content"),
        ((b"content-length", b"5"), "incomplete_download"),
    ]:
        response.headers = [header]
        with pytest.raises(FeedError, match=code):
            async with fetch(CDN, hosts=[FILES_HOST]):
                pytest.fail()


async def test_duplicate_json_key_and_store_conflict_refused(key):
    p = Partner()
    p.files[MERCHANTS_URL] = b'{"merchant_id":"wrong",' + lines(OTHER)[1:]
    with pytest.raises(FeedError, match="duplicate_json_key"):
        await inventory(p.cfg, request=p.get)
    p.files[MERCHANTS_URL] = lines(dict(OTHER, store_id="not-the-store"))
    with pytest.raises(FeedError, match="conflicting_store"):
        await inventory(p.cfg, request=p.get)


def test_the_binding_is_the_file_path_not_its_ticket():
    cfg = Partner().cfg
    base = sl.parse_merchant(MERCHANT, cfg).feed
    assert sl.parse_merchant(dict(MERCHANT, product_feed_url=CDN + "?ticket=one"), cfg).feed == base
    assert sl.parse_merchant(dict(MERCHANT, product_feed_url=CDN.replace("acme-store-001", "x")), cfg).feed != base
    assert sl.parse_merchant(dict(MERCHANT, store_id="s-1"), cfg).feed != base


@pytest.mark.parametrize(
    "claim",
    [
        {"domains": ["a.example.com", "b.example.com"]},
        {"domains": ["A.Example.COM.", "b.example.com"]},
        {"domains": ["www.a.example.com", "b.example.com"]},
        {"domains": ["a.example.com"], "ucp_profile": "https://a.example.com/.well-known/ucp"},
    ],
)
async def test_two_merchants_never_share_a_domain(key, claim):
    p = Partner()
    p.files[MERCHANTS_URL] = lines(merchant("a"), merchant("b", **claim))
    with pytest.raises(FeedError, match="conflicting_domain"):
        await inventory(p.cfg, request=p.get)


async def test_cdn_path_swap_never_moves_products_between_merchants(dsn, key):
    p = Partner()
    a, b = merchant("a"), merchant("b")
    p.files = {MERCHANTS_URL: lines(a, b)}
    for m in (a, b):
        p.files[m["product_feed_url"]] = compressed(product(m["merchant_id"].removeprefix("m-")))
    assert (await p.poll(dsn))["status"] == "published"
    assert sorted((pid, mid) for _, pid, mid in rows(dsn)) == [("a-1", "m-a"), ("b-1", "m-b")]
    due(dsn)
    p.modified = NEXT
    p.files[MERCHANTS_URL] = lines(
        dict(a, product_feed_url=b["product_feed_url"]), dict(b, product_feed_url=a["product_feed_url"])
    )
    result = await p.poll(dsn)
    # A changed path is a new binding: both old copies are retired, and neither file passes for the other merchant.
    assert result["retired"] == 2 and result["status"] == "partial"
    assert {r.get("code") for n, r in result["feeds"].items() if n != sl.ROSTER} == {"url_outside_feed_contract"}
    assert rows(dsn) == []


async def test_query_ticket_rotation_keeps_the_copy_on_failure(dsn, key):
    p = Partner()
    await p.poll(dsn)
    before = rows(dsn)
    due(dsn)
    new_url = CDN + "?ticket=private"
    p.files[MERCHANTS_URL] = lines(dict(MERCHANT, product_feed_url=new_url), OTHER)
    p.files[new_url] = FeedError("http_503")
    p.modified = NEXT
    result = await p.poll(dsn)
    assert result["status"] == "partial" and result["retired"] == 0
    assert rows(dsn) == before
    assert "private" not in str(result)
    assert (new_url, None) in p.calls
