"""Offline replay of rows shaped like SHOPLINE's sample. Every GET is intercepted, all keys are ephemeral, every host
is a reserved `.example` name."""

import base64
import gzip
import json
import logging
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import psycopg2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from services.ucp_feed import shopline as sl
from services.ucp_feed.store import Store
from services.ucp_feed.sync import BACKOFF_SECONDS, DirectPoll, inventory, sync
from services.ucp_feed.transport import FeedError, RetryLater
from tests.test_shopline_feed import (
    ROOT,
    SOURCE,
    all_rows,
    contract_changed,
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
LATER = "Sat, 19 Dec 2026 10:00:00 GMT"
LAST = "Sun, 20 Dec 2026 10:00:00 GMT"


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
        self.cfg = json.loads(json.dumps(EXAMPLE))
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

    def serve(self, *merchants):
        self.files = {MERCHANTS_URL: lines(*merchants)}
        for m in merchants:
            self.files[m["product_feed_url"]] = compressed(product(m["merchant_id"].removeprefix("m-")))

    def feed(self, record):
        return sl.parse_merchant(record, self.cfg).feed

    def fetched(self):
        return [u for u, _ in self.calls if u not in (self.cfg["agent_profile"], MERCHANTS_URL)]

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


def backdate(dsn, days, feed=None):
    sql = "UPDATE public.ucp_feed_snapshots SET published_at = now() - %s * interval '1 day' WHERE source = %s"
    args = (days, SOURCE)
    if feed is not None:
        sql += " AND feed = %s"
        args += (feed,)
    q(dsn, sql, args)


def age_roster_memory(dsn, days):
    """Move back when every roster row was last seen valid, as `backdate` does for copies."""
    from psycopg2.extras import Json

    (validators,) = q(dsn, "SELECT validators FROM public.ucp_feed_polls WHERE source = %s", (SOURCE,))[0]
    for entry in validators["roster"].values():
        entry[0] -= days * 86400
    q(dsn, "UPDATE public.ucp_feed_polls SET validators = %s WHERE source = %s", (Json(validators), SOURCE))


def roster_memory(dsn, merchant_id):
    (validators,) = q(dsn, "SELECT validators FROM public.ucp_feed_polls WHERE source = %s", (SOURCE,))[0]
    return validators["roster"].get(sl.mark(merchant_id))


def roster_ids(dsn):
    return sorted(
        r[0]
        for r in q(
            dsn,
            """SELECT m.merchant_id FROM public.ucp_feed_merchants m JOIN public.ucp_feed_snapshots s
                 ON s.source = m.source AND s.feed = m.feed AND s.snapshot_id = m.snapshot_id AND s.active
                WHERE m.source = %s""",
            (SOURCE,),
        )
    )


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
        API.replace(API_HOST, API_HOST.upper()),
        API.replace(API_HOST, "user@" + API_HOST),
        MERCHANTS_URL,
        "https://127.0.0.1/p",
        None,
    ],
)
async def test_unapproved_product_route_never_requested(key, url):
    p = Partner()
    p.files[MERCHANTS_URL] = lines(dict(MERCHANT, product_feed_url=url))
    with pytest.raises(FeedError, match="roster_too_many_bad_rows"):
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
        {"file_hosts": [FILES_HOST, FILES_HOST]},
        {"file_hosts": ["192.0.2.10"]},
        {"api_host": None},
        {"api_host": "192.0.2.10"},
        {"api_host": API_HOST.upper()},
        {"api_host": API_HOST + "."},
        {"api_host": API_HOST + ":8443"},
        {"api_host": "feeds.internal"},
        {"product_encoding": "guess"},
        {"terms": dict(p.cfg["terms"], scope_markets=["CA"])},
        {"require_digest": False},
        {"terms": dict(p.cfg["terms"], keep=False)},
        {"interval": "PT0S"},
        {"max_hold": "P1D"},
        {"max_hold": "P1M"},
        {"max_merchants": 0},
        {"max_merchants": 10.5},
        {"max_bad_roster_ratio": 1},
        {"allow_empty": True},
        {"allow_empty_roster": "yes"},
        {"allow_empty_products": 1},
        {"catalogs": {}},
    ):
        with pytest.raises(FeedError):
            await sync("", {**p.cfg, **override}, mode="on", request=p.get)
    assert not p.calls
    monkeypatch.delenv("UCP_AGENT_SIGNING_PRIVATE_KEY")
    with pytest.raises(FeedError, match="missing_or_mismatched_agent_key"):
        await inventory(p.cfg, request=p.get)
    assert len(p.calls) == 1


def test_the_binding_is_the_file_path_not_its_ticket():
    cfg = Partner().cfg
    base = sl.parse_merchant(MERCHANT, cfg).feed
    assert sl.parse_merchant(dict(MERCHANT, product_feed_url=CDN + "?ticket=one"), cfg).feed == base
    assert sl.parse_merchant(dict(MERCHANT, product_feed_url=CDN.replace("acme-store-001", "x")), cfg).feed != base
    assert sl.parse_merchant(dict(MERCHANT, store_id="s-1"), cfg).feed != base


async def test_dual_route_copy_and_signed_paths(dsn, key):
    p = Partner()
    result = await p.poll(dsn)
    assert result["status"] == "published" and result["next_poll_seconds"] == 86400
    assert [u for u, _ in p.calls[:2]] == [p.cfg["agent_profile"], MERCHANTS_URL]
    assert sorted(p.fetched()) == sorted([CDN, API])
    for url, headers in p.calls[1:]:
        exact = url == MERCHANTS_URL or (
            urlsplit(url).hostname == API_HOST and sl.PRODUCT_PATH.fullmatch(urlsplit(url).path)
        )
        assert (headers is not None) == bool(exact), url
        if exact:
            verify(key, url, headers)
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
    p.cfg["interval"] = "PT1H"  # a store's Retry-After longer than the interval is kept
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
    p.modified = LATER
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
        (lines(OTHER) + b"{", NEXT),  # one bad row in two: above the default 5%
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
        assert result["retired"] == result["expired"] == 0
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
        # One store failing alone is reported, and retried at the normal interval: no short backoff.
        assert result["status"] == "partial" and result["next_poll_seconds"] == sl.interval(p.cfg)
        assert result["failed"] == 1
        assert rows(dsn) == baseline and all_rows(dsn) == 2
    for value in (None, "sha-256=:bogus:"):
        due(dsn)
        p.digests[API] = value
        p.files[API] = compressed(dict(OTHER_PRODUCT, id="Product/125"))
        assert (await p.poll(dsn))["status"] == "partial"
        assert rows(dsn) == baseline


async def test_empty_files_need_their_own_flag(dsn, key):
    p = Partner()
    p.files[API] = compressed()
    result = await p.poll(dsn)
    assert result["status"] == "partial"
    assert result["feeds"][p.feed(OTHER)] == {"status": "failed", "code": "empty_shopline_file"}
    p.cfg["allow_empty_products"] = True
    contract_changed(dsn, p.cfg)
    due(dsn)
    p.modified = NEXT
    result = await p.poll(dsn)
    assert result["status"] == "published" and result["feeds"][p.feed(OTHER)] == {"status": "published", "kept": 0}
    p.files[MERCHANTS_URL] = b""
    p.modified = LATER
    due(dsn)
    assert (await p.poll(dsn))["status"] == "failed"
    assert all_rows(dsn) == 1
    p.cfg["allow_empty_roster"] = True
    contract_changed(dsn, p.cfg)
    due(dsn)
    assert (await p.poll(dsn))["retired"] == 2
    assert all_rows(dsn) == all_rows(dsn, "ucp_feed_merchants") == 0


async def test_bom_at_the_start_of_a_file_is_accepted(dsn, key):
    p = Partner()
    p.files[MERCHANTS_URL] = b"\xef\xbb\xbf" + lines(MERCHANT, OTHER)
    p.files[CDN] = gzip.compress(b"\xef\xbb\xbf" + lines(PRODUCT))
    assert (await p.poll(dsn))["status"] == "published"
    assert all_rows(dsn) == 2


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


async def test_duplicate_json_key_and_store_conflict_are_refused_rows(key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.5
    p.files[MERCHANTS_URL] = lines(MERCHANT) + b'{"merchant_id":"wrong",' + lines(OTHER)[1:]
    found = await inventory(p.cfg, request=p.get)
    assert found[0]["merchants"] == 1 and found[0]["skipped"] == {"row_duplicate_json_key": 1}
    p.files[MERCHANTS_URL] = lines(MERCHANT, dict(OTHER, store_id="not-the-store"))
    found = await inventory(p.cfg, request=p.get)
    assert found[0]["merchants"] == 1 and found[0]["skipped"] == {"conflicting_store": 1}


async def test_more_than_the_bad_row_fraction_refuses_the_roster(key):
    p = Partner()
    good = [merchant(f"s{i}") for i in range(20)]
    bad = dict(merchant("bad"), domains="bad.example.com")
    p.files[MERCHANTS_URL] = lines(*good, bad)  # 1 in 21: within the default 5%
    found = await inventory(p.cfg, request=p.get)
    assert found[0]["merchants"] == 20 and found[0]["skipped"] == {"bad_shopline_domains": 1}
    p.files[MERCHANTS_URL] = lines(*good[:10], bad)  # 1 in 11
    with pytest.raises(FeedError, match="roster_too_many_bad_rows"):
        await inventory(p.cfg, request=p.get)


async def test_roster_cap_is_its_own_not_the_file_budget(key):
    p = Partner()
    p.cfg["limits"] = {"files": 2}
    assert (await inventory(p.cfg, request=p.get))[0]["merchants"] == 2
    p.cfg["max_merchants"] = 1
    with pytest.raises(FeedError, match="roster_over_max_merchants"):
        await inventory(p.cfg, request=p.get)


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
    p.cfg["max_bad_roster_ratio"] = 0.9
    p.files[MERCHANTS_URL] = lines(merchant("a"), merchant("b", **claim), merchant("c"))
    found = await inventory(p.cfg, request=p.get)
    assert found[0]["merchants"] == 1 and found[0]["skipped"] == {"conflicting_domain": 2}


async def test_cdn_path_swap_never_moves_products_between_merchants(dsn, key):
    p = Partner()
    a, b = merchant("a"), merchant("b")
    p.serve(a, b)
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


async def test_one_bad_roster_row_skips_only_its_merchant(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.5
    a, b = merchant("a"), merchant("b")
    p.serve(a, b)
    await p.poll(dsn)
    held_b = rows(dsn, p.feed(b))
    due(dsn)
    p.modified = NEXT
    p.calls.clear()
    p.files[MERCHANTS_URL] = lines(a, dict(b, ucp_profile="https://www.b.example.com/.well-known/ucp"))
    p.files[a["product_feed_url"]] = compressed(product("a", title="New title"))
    result = await p.poll(dsn)
    assert result["status"] == "published" and result["retired"] == 0
    assert result["feeds"][sl.ROSTER]["skipped"] == {"url_outside_feed_contract": 1}
    assert b["product_feed_url"] not in p.fetched() and a["product_feed_url"] in p.fetched()
    assert rows(dsn, p.feed(b)) == held_b
    assert q(dsn, "SELECT title FROM public.ucp_feed_records WHERE merchant_id = 'm-a'") == [("New title",)]
    assert roster_ids(dsn) == ["m-a", "m-b"]  # the refused merchant's held row is carried
    # A refused row whose merchant cannot be read protects no one: a held merchant no row names is dropped.
    due(dsn)
    p.modified = LATER
    p.files[MERCHANTS_URL] = lines(a) + b"not json\n"
    result = await p.poll(dsn)
    assert result["retired"] == 1 and result["feeds"][sl.ROSTER]["skipped"] == {"row_bad_json": 1}
    assert rows(dsn, p.feed(b)) == [] and roster_ids(dsn) == ["m-a"]


async def test_a_held_merchants_domain_cannot_be_claimed_while_its_row_is_refused(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, c = merchant("a"), merchant("c")
    p.serve(a, c)
    await p.poll(dsn)
    held_a = rows(dsn, p.feed(a))
    due(dsn)
    p.modified = NEXT
    p.calls.clear()
    claimant = merchant("d", domains=["a.example.com"], ucp_profile="https://a.example.com/.well-known/ucp")
    p.files[MERCHANTS_URL] = lines(dict(a, domains="a.example.com"), claimant, c)
    p.files[claimant["product_feed_url"]] = compressed(product("a"))
    result = await p.poll(dsn)
    assert result["feeds"][sl.ROSTER]["skipped"] == {"bad_shopline_domains": 1, "conflicting_held_domain": 1}
    assert claimant["product_feed_url"] not in p.fetched()
    assert rows(dsn, p.feed(a)) == held_a and roster_ids(dsn) == ["m-a", "m-c"]


async def test_max_hold_retires_copies_not_refreshed(dsn, key):
    p = Partner()
    await p.poll(dsn)
    backdate(dsn, 8, p.feed(OTHER))
    due(dsn)
    p.modified = "Wed, 16 Dec 2026 10:00:00 GMT"  # a stale roster: the poll fails, the hold still applies
    result = await p.poll(dsn)
    assert result["status"] == "failed" and result["expired"] == 1
    assert {mid for _, _, mid in rows(dsn)} == {MERCHANT["merchant_id"]}
    # Re-reading an unchanged file refreshes its copy: a held copy older than the hold is kept once re-verified.
    backdate(dsn, 8)
    due(dsn)
    p.modified = DAY
    result = await p.poll(dsn)
    assert result["status"] == "published" and result["expired"] == 0
    assert result["feeds"][p.feed(MERCHANT)] == {"status": "unchanged"}
    assert all_rows(dsn) == 2
    fresh = "SELECT count(*) FROM public.ucp_feed_snapshots WHERE active AND published_at > now() - interval '1 hour'"
    assert q(dsn, fresh) == [(3,)]
    # A refused row keeps its merchant's copy only within the hold.
    p.cfg["max_bad_roster_ratio"] = 0.5
    contract_changed(dsn, p.cfg)
    backdate(dsn, 8, p.feed(OTHER))
    due(dsn)
    p.files[MERCHANTS_URL] = lines(MERCHANT, dict(OTHER, domains="other-shop.example.com"))
    p.modified = NEXT
    result = await p.poll(dsn)
    assert result["retired"] == 0 and result["expired"] == 1
    assert {mid for _, _, mid in rows(dsn)} == {MERCHANT["merchant_id"]}


async def test_the_file_budget_rotates_through_the_roster(dsn, key):
    p = Partner()
    p.cfg["limits"] = {"files": 2}  # the roster and one store per poll
    order = sorted([p.feed(MERCHANT), p.feed(OTHER)])
    url = {p.feed(MERCHANT): CDN, p.feed(OTHER): API}
    for expected in (order[0], order[1], order[0], order[1]):
        p.calls.clear()
        result = await p.poll(dsn)
        assert result["status"] == "partial" and result["deferred"] == 1
        assert result["next_poll_seconds"] == BACKOFF_SECONDS
        assert p.fetched() == [url[expected]]
        due(dsn)
    assert len({f for f, _, _ in rows(dsn)}) == 2


async def test_shadow_rotates_by_last_attempt(dsn, key):
    p = Partner()
    p.cfg["limits"] = {"files": 2}
    order = sorted([p.feed(MERCHANT), p.feed(OTHER)])
    url = {p.feed(MERCHANT): CDN, p.feed(OTHER): API}
    for expected in (order[0], order[1], order[0]):
        p.calls.clear()
        result = await p.poll(dsn, "shadow")
        assert result["deferred"] == 1 and p.fetched() == [url[expected]]
        due(dsn)
    assert not all_rows(dsn, "ucp_feed_snapshots")


async def test_failing_stores_never_starve_a_healthy_one(dsn, key):
    """Stores are tried least recently attempted first, success or failure alike: with one store per poll, a healthy
    store among three is reached every third poll however often the other two fail, and its copy never expires."""
    p = Partner()
    a, x, y = merchant("a"), merchant("x"), merchant("y")
    p.serve(a)
    await p.poll(dsn)
    p.cfg["limits"] = {"files": 2}  # the roster and one store per poll
    contract_changed(dsn, p.cfg)
    p.files[MERCHANTS_URL] = lines(a, x, y)
    p.files[x["product_feed_url"]] = FeedError("http_503")
    p.files[y["product_feed_url"]] = FeedError("http_503")
    seen = []
    for date in ("Fri, 18", "Sat, 19", "Sun, 20", "Mon, 21", "Tue, 22", "Wed, 23", "Thu, 24", "Fri, 25", "Sat, 26"):
        backdate(dsn, 2, p.feed(a))  # a day of real time per poll would age it the same way
        due(dsn)
        p.modified = f"{date} Dec 2026 10:00:00 GMT"
        p.calls.clear()
        result = await p.poll(dsn)
        assert result["deferred"] == 2 and result["next_poll_seconds"] == BACKOFF_SECONDS
        (fetched,) = p.fetched()
        seen.append(fetched)
        assert result["expired"] == 0 and rows(dsn, p.feed(a))
    urls = [m["product_feed_url"] for m in (a, x, y)]
    for start in range(0, len(seen), 3):
        assert sorted(seen[start:start + 3]) == sorted(urls)  # each store once in every ceil(3 / 1) polls
    assert seen[0] != a["product_feed_url"]  # x and y were never attempted: they went first


async def test_a_store_failing_alone_keeps_the_normal_interval(dsn, key):
    p = Partner()
    a, x = merchant("a"), merchant("x")
    p.serve(a, x)
    p.files[x["product_feed_url"]] = FeedError("http_503")
    result = await p.poll(dsn)
    assert result["status"] == "partial" and result["failed"] == 1 and result["deferred"] == 0
    assert result["next_poll_seconds"] == sl.interval(p.cfg)
    assert q(dsn, "SELECT last_status, last_success IS NULL FROM public.ucp_feed_polls") == [("partial", True)]
    # A refused roster still backs off briefly.
    due(dsn)
    p.files[MERCHANTS_URL] = b"{"
    p.modified = NEXT
    result = await p.poll(dsn)
    assert result["status"] == "failed" and result["next_poll_seconds"] == BACKOFF_SECONDS


@pytest.mark.parametrize("failure", ["profile", "kept_feeds", "configuration"])
async def test_max_hold_applies_when_the_poll_itself_raises(dsn, key, monkeypatch, failure):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.5
    await p.poll(dsn)
    assert len(rows(dsn)) == 2
    backdate(dsn, 30)
    due(dsn)
    p.modified = NEXT
    request = p.get
    if failure == "profile":
        real = p.get

        @asynccontextmanager
        async def request(url, **kw):
            if url == p.cfg["agent_profile"]:
                raise FeedError("http_503")
            async with real(url, **kw) as data:
                yield data

        expected = FeedError
    elif failure == "kept_feeds":
        p.files[MERCHANTS_URL] = lines(MERCHANT, dict(OTHER, domains="other-shop.example.com"))

        def boom(self):
            raise RuntimeError("kept_feeds")

        monkeypatch.setattr(DirectPoll, "kept_feeds", boom)
        expected = RuntimeError
    else:
        p.cfg["interval"] = "PT12H"  # not re-registered: the source refuses with source_configuration_changed
        expected = FeedError
    with pytest.raises(expected):
        await sync(dsn, p.cfg, mode="on", request=request)
    assert rows(dsn) == []  # every store copy, 30 days old, expired although the poll raised
    # The roster copy expired too, except where this poll had already re-published it before raising.
    assert roster_ids(dsn) == ([MERCHANT["merchant_id"], OTHER["merchant_id"]] if failure == "kept_feeds" else [])


async def test_a_failing_expiry_is_logged_and_raised(dsn, key, monkeypatch, caplog):
    p = Partner()
    await p.poll(dsn)
    due(dsn)

    def broken(self):
        raise psycopg2.OperationalError("expiry")

    monkeypatch.setattr(Store, "ages", broken)
    caplog.set_level(logging.WARNING, logger="services.ucp_feed")
    with pytest.raises(psycopg2.OperationalError):
        await p.poll(dsn)
    assert "max_hold_expiry_failed" in caplog.text
    assert q(dsn, "SELECT last_status FROM public.ucp_feed_polls") == [("failed",)]
    # After a poll that raised, the poll's own error is what propagates; the expiry failure is only logged.
    caplog.clear()
    due(dsn)

    async def failing_attempt(self, validators):
        raise FeedError("profile_down")

    monkeypatch.setattr(DirectPoll, "attempt", failing_attempt)
    with pytest.raises(FeedError, match="profile_down"):
        await p.poll(dsn)
    assert "max_hold_expiry_failed" in caplog.text


async def test_an_unreadable_row_protects_no_held_merchant(dsn, key):
    """One unattributed junk row a poll used to carry every absent merchant (and its domain claim) forever."""
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, b = merchant("a"), merchant("b")
    p.serve(a, b)
    await p.poll(dsn)
    e = merchant("e", domains=["b.example.com"], ucp_profile="https://b.example.com/.well-known/ucp")
    p.files[e["product_feed_url"]] = compressed(product("b"))
    due(dsn)
    p.modified = NEXT
    p.files[MERCHANTS_URL] = lines(a, e) + b"{not json\n"
    result = await p.poll(dsn)
    assert result["retired"] == 1 and result["feeds"][sl.ROSTER]["skipped"] == {"row_bad_json": 1}
    assert rows(dsn, p.feed(b)) == [] and roster_ids(dsn) == ["m-a", "m-e"]
    assert result["feeds"][p.feed(e)]["status"] == "published"


async def test_a_carried_row_lapses_after_max_hold_and_its_claim_with_it(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, b = merchant("a"), merchant("b")
    p.serve(a, b)
    await p.poll(dsn)
    first = roster_memory(dsn, "m-b")
    e = merchant("e", domains=["b.example.com"], ucp_profile="https://b.example.com/.well-known/ucp")
    p.files[e["product_feed_url"]] = compressed(product("b"))
    p.files[MERCHANTS_URL] = lines(a, dict(b, domains="b.example.com"), e)
    due(dsn)
    p.modified = NEXT
    p.calls.clear()
    result = await p.poll(dsn)
    assert result["feeds"][sl.ROSTER]["skipped"] == {"bad_shopline_domains": 1, "conflicting_held_domain": 1}
    assert e["product_feed_url"] not in p.fetched() and roster_ids(dsn) == ["m-a", "m-b"]
    assert roster_memory(dsn, "m-b") == first  # carried: its ORIGINAL last-seen time, not this poll's
    # The same roster bytes once b's row was last seen valid more than max_hold ago: b is no longer carried, its
    # domain claim lapses, e is accepted, and the roster copy is rewritten under the same Last-Modified.
    age_roster_memory(dsn, 8)
    backdate(dsn, 8, p.feed(b))  # b's file was not read since its row went bad
    due(dsn)
    p.calls.clear()
    result = await p.poll(dsn)
    assert result["feeds"][sl.ROSTER]["status"] == "published"
    assert result["feeds"][sl.ROSTER]["skipped"] == {"bad_shopline_domains": 1}
    assert result["feeds"][p.feed(e)]["status"] == "published" and result["expired"] == 1
    assert roster_ids(dsn) == ["m-a", "m-e"] and rows(dsn, p.feed(b)) == []
    assert roster_memory(dsn, "m-b") is None


async def test_a_carried_row_claims_every_one_of_its_domains(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, b = merchant("a"), merchant("b", domains=["b.example.com", "b2.example.com"])
    p.serve(a, b)
    await p.poll(dsn)
    claimant = merchant("d", domains=["www.b2.example.com"], ucp_profile="https://www.b2.example.com/.well-known/ucp")
    p.files[claimant["product_feed_url"]] = compressed(product("d"))
    p.files[MERCHANTS_URL] = lines(a, dict(b, domains="b.example.com"), claimant)
    due(dsn)
    p.modified = NEXT
    p.calls.clear()
    result = await p.poll(dsn)
    assert result["feeds"][sl.ROSTER]["skipped"] == {"bad_shopline_domains": 1, "conflicting_held_domain": 1}
    assert claimant["product_feed_url"] not in p.fetched() and roster_ids(dsn) == ["m-a", "m-b"]


async def test_the_incumbent_keeps_its_domain_against_a_newcomer(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, c = merchant("a"), merchant("c")
    p.serve(a, c)
    await p.poll(dsn)
    d = merchant("d", domains=["www.a.example.com"], ucp_profile="https://www.a.example.com/.well-known/ucp")
    p.files[d["product_feed_url"]] = compressed(product("a"))
    p.files[MERCHANTS_URL] = lines(a, c, d)
    for i, date in enumerate((NEXT, LATER, LAST)):
        backdate(dsn, 4 * (i + 1), p.feed(a))
        due(dsn)
        p.modified = date
        p.calls.clear()
        result = await p.poll(dsn)
        assert result["feeds"][sl.ROSTER]["skipped"] == {"conflicting_held_domain": 1}
        assert a["product_feed_url"] in p.fetched() and d["product_feed_url"] not in p.fetched()
        assert result["expired"] == 0 and rows(dsn, p.feed(a)) and roster_ids(dsn) == ["m-a", "m-c"]
    # Two new rows sharing a domain are both refused: neither is an incumbent.
    f = merchant("f", domains=["f.example.com", "shared.example.com"])
    g = merchant("g", domains=["g.example.com", "www.shared.example.com"])
    p.files[MERCHANTS_URL] = lines(a, c, f, g)
    due(dsn)
    p.modified = "Mon, 21 Dec 2026 10:00:00 GMT"
    result = await p.poll(dsn)
    assert result["feeds"][sl.ROSTER]["skipped"] == {"conflicting_domain": 2}
    assert roster_ids(dsn) == ["m-a", "m-c"]


async def test_shadow_reports_the_refusals_on_would(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, c = merchant("a"), merchant("c")
    p.serve(a, c)
    await p.poll(dsn)
    claimant = merchant("d", domains=["a.example.com"], ucp_profile="https://a.example.com/.well-known/ucp")
    p.files[MERCHANTS_URL] = lines(dict(a, domains="a.example.com"), claimant, c)
    p.files[claimant["product_feed_url"]] = compressed(product("a"))
    p.modified = NEXT
    found = {}
    for mode in ("shadow", "on"):
        due(dsn)
        found[mode] = (await p.poll(dsn, mode))["feeds"][sl.ROSTER]["skipped"]
    assert found["shadow"] == found["on"] == {"bad_shopline_domains": 1, "conflicting_held_domain": 1}


async def test_an_unexpected_error_in_one_store_fails_that_store_only(dsn, key, monkeypatch, caplog):
    """A bug on one store's data (an error `isolated` does not expect) used to end the poll before the rotation record
    was saved: that store went first on every poll and the stores behind it were never reached."""
    monkeypatch.setattr("services.ucp_feed.sync.STAGE_ROWS", 1)
    p = Partner()
    a, b, c = merchant("a"), merchant("b"), merchant("c")
    p.serve(a, b, c)
    real = sl.products

    def products(data, budget, cfg, m):
        yield from real(data, budget, cfg, m)  # a's one product is staged before the error
        if m.row.merchant_id == "m-a":
            raise TypeError("a bug on this store's data")

    monkeypatch.setattr(sl, "products", products)
    caplog.set_level(logging.WARNING, logger="services.ucp_feed")
    result = await p.poll(dsn)
    assert result["status"] == "partial" and result["failed"] == 1
    assert result["feeds"][p.feed(a)] == {"status": "failed", "code": "unexpected:TypeError"}
    assert {mid for _, _, mid in rows(dsn)} == {"m-b", "m-c"}
    assert '"code": "store_unexpected_error"' in caplog.text and "example" not in caplog.text
    # The staged snapshot that never became active is gone, rows and cleanup ids alike.
    assert q(dsn, "SELECT count(*) FROM public.ucp_feed_records WHERE merchant_id = 'm-a'") == [(0,)]
    assert q(dsn, "SELECT active, cleanup_ids FROM public.ucp_feed_snapshots WHERE feed = %s", (p.feed(a),)) == [
        (False, [])
    ]
    # With one store per poll, the failing store goes behind the others: each is reached once in three polls.
    p.cfg["limits"] = {"files": 2}
    contract_changed(dsn, p.cfg)
    seen = []
    for date in (NEXT, LATER, LAST):
        due(dsn)
        p.modified = date
        p.calls.clear()
        assert (await p.poll(dsn))["deferred"] == 2
        seen += p.fetched()
    assert sorted(seen) == sorted(m["product_feed_url"] for m in (a, b, c))


async def test_a_mode_toggle_neither_re_dates_nor_drops_a_carried_row(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, b = merchant("a"), merchant("b")
    p.serve(a, b)
    await p.poll(dsn)
    p.files[MERCHANTS_URL] = lines(a, dict(b, domains="b.example.com"))  # b's row refused: carried
    due(dsn)
    p.modified = NEXT
    await p.poll(dsn)
    age_roster_memory(dsn, 6)
    before = roster_memory(dsn, "m-b")
    for mode in ("shadow", "on"):
        due(dsn)
        await p.poll(dsn, mode)
        assert roster_memory(dsn, "m-b") == before  # kept as it was across the toggle: not re-dated
    assert "m-b" in roster_ids(dsn)
    age_roster_memory(dsn, 2)  # now 8 days since b's row was last seen valid
    due(dsn)
    await p.poll(dsn)
    assert roster_ids(dsn) == ["m-a"] and roster_memory(dsn, "m-b") is None


async def test_a_held_row_without_saved_memory_is_not_carried(dsn, key):
    p = Partner()
    p.cfg["max_bad_roster_ratio"] = 0.7
    a, b = merchant("a"), merchant("b")
    p.serve(a, b)
    await p.poll(dsn)
    q(dsn, "UPDATE public.ucp_feed_polls SET validators = validators - 'roster' WHERE source = %s", (SOURCE,))
    p.files[MERCHANTS_URL] = lines(a, dict(b, domains="b.example.com"))
    due(dsn)
    p.modified = NEXT
    result = await p.poll(dsn)
    assert result["feeds"][sl.ROSTER]["skipped"] == {"bad_shopline_domains": 1}
    assert roster_ids(dsn) == ["m-a"]  # fail closed: not carried
    assert rows(dsn, p.feed(b))  # its store copy follows the usual rules: a refused row's copy is held to max_hold
