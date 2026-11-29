"""P5: a partner names the product to offers.resolve by GTIN, product URL or brand + name + variant.

services/offers_partner_input.py owns the rules; routes/agent_shop_gateway._handle_offers_resolve_entry
wires them in front of offers.resolve under OFFERS_RESOLVE_PARTNER_INPUT=on (read per call). What these
tests hold:

  - the GTIN rule (ASCII digits, 8/12/13/14, check digit, zero-padded to 14), as a table;
  - the URL normalisation, as a table: tracking parameters dropped, every other parameter KEPT and
    sorted (a store that names its product in the query is two products for two values), a known
    listing host's keys only, no path = no listing; and that a URL is never fetched;
  - resolved / ambiguous / unresolved / unavailable for each input, on EXACT matches only (a stored URL
    that merely contains the asked one is not it -- the fuzzy-fallback bug that once served another
    seller; a seed's destination_url, the affiliate network's link, is never read);
  - a GTIN on a SKU is that variant; on two SKUs of one listing, ambiguous;
  - several listings resolve only as ONE resolved group, by its keeper, with group-siblings serving on;
  - a product_id always wins; off -- and on, for a request with no partner field -- answers byte for
    byte as before; malformed values are refused by name before any lookup.

The Postgres half (the SQL itself) is tests/test_offers_resolve_partner_input_postgres.py.
"""

from __future__ import annotations

import copy
import json
import socket
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from main import app
from services import offers_partner_input as opi

SIG_A = "sig_" + "a" * 32
SIG_B = "sig_" + "b" * 32
SIG_C = "sig_" + "c" * 32
EAN13 = "4006381333931"
EAN8 = "73513537"
UPCA = "036000291452"
GTIN14 = "10036000291459"
INVOKE = "/agent/shop/v1/invoke"
CK = "ck_" + "1" * 32


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """NO-FETCH: every test here fails if anything resolves a host or opens a network socket (a URL is never fetched)."""
    attempts: List[Any] = []
    real_connect = socket.socket.connect

    def guarded(self, address):  # type: ignore[no-untyped-def]
        if self.family == getattr(socket, "AF_UNIX", None):
            return real_connect(self, address)
        attempts.append(address)
        raise AssertionError(f"offers.resolve partner input opened a socket to {address!r}")

    def no_dns(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        attempts.append(host)
        raise AssertionError(f"offers.resolve partner input resolved the host {host!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    return attempts


@pytest.fixture(autouse=True)
def _no_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fakes below answer statements, not a connection: the bounded transaction (SET LOCAL
    statement_timeout) is the Postgres file's to test, whatever DATABASE_URL this run has."""
    monkeypatch.setattr(opi, "_supports_statement_timeout", lambda database: False)


@pytest.fixture(autouse=True)
def excluded(monkeypatch: pytest.MonkeyPatch) -> set:
    """The test-merchant exclusion set the entry reads (services/test_merchant_policy): empty unless a
    test adds to it."""
    import routes.agent_shop_gateway as gateway

    ids: set = set()

    async def fake_excluded(database=None, **_kwargs):
        return set(ids)

    monkeypatch.setattr(gateway, "get_excluded_merchant_ids", fake_excluded)
    return ids


def _invoke(client: TestClient, payload: Dict[str, Any]) -> Dict[str, Any]:
    res = client.post(
        INVOKE,
        json={"operation": "offers.resolve", "payload": payload, "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _strip_clock(body: Any) -> Any:
    """The answer without its wall-clock fields (latency), which differ between any two calls."""
    body = copy.deepcopy(body)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in list(node):
                if key in {"latency_ms"}:
                    node.pop(key)
                else:
                    walk(node[key])
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(body)
    return body


def _verdict(listing_pk: str) -> Dict[str, Any]:
    """A valid matcher verdict (routes/agent_shop_gateway._valid_matcher_verdict) for one moved listing."""
    return {"strategy": "cross_merchant_same_size", "same_size": True, "rule_version": "m4-t0-2026-10-16",
            "tier": "T0b", "size": {"value": 50, "unit": "ml", "pack": 1},
            "matched_offers": [{"offer_id": "of_x", "sku_key": f"{listing_pk}::v::of_x"}], "matched_seeds": []}


def _attach(listing_pk: str, keeper_pk: str, ck: str = CK, *, valid: bool = True) -> Dict[str, Any]:
    """An applied attach_membership proposal joining `listing_pk` to `keeper_pk`'s product."""
    verdict = _verdict(listing_pk) if valid else {**_verdict(listing_pk), "same_size": False}
    return {"content_key": ck, "kind": "attach_membership", "keeper_product_key": keeper_pk,
            "listing_product_key": listing_pk, "from_product_keys": None,
            "matcher_verdict": json.dumps(verdict), "proposer": "cross_merchant_same_size"}


class FakeStore:
    """Answers the partner-input lookups like Postgres would from a few stored rows, and records every
    statement. The resolved-group reads (`_read_resolved_members`) are answered from `proposals` and
    the products' `content_key`. Every other statement (offers.resolve's own lanes) answers no rows."""

    def __init__(self, *, products=(), skus=(), seeds=(), proposals=(), proposals_error=False):
        self.products = [{"sync_status": "live", "suppressed_at": None, **p} for p in products]
        self.skus = list(skus)
        self.seeds = [{"price_currency": "USD", **s} for s in seeds]
        self.proposals = list(proposals)
        self.proposals_error = proposals_error
        self.queries: List[str] = []
        self.values: List[Dict[str, Any]] = []

    @staticmethod
    def _like(pattern: str, value: Any) -> bool:
        if value is None:
            return False
        needle = pattern.strip("%").replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")
        return needle in str(value).lower()

    def _likes(self, q: str, v: Dict[str, Any], value: Any) -> bool:
        """Every LIKE conjunct the statement carries: the host+path one and each query pair's."""
        keys = ["url_like"] + sorted(k for k in v if k.startswith("url_q") and f":{k} " in q)
        return all(self._like(v[k], value) for k in keys)

    def _live(self, q: str, v: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The rows the statement's own predicates keep: each is applied only when the SQL says it."""
        excluded = set(v.get("excluded_merchants") or []) if ":excluded_merchants" in q else set()
        rows = [p for p in self.products
                if (not p.get("suppression_reason") or "suppression_reason IS NULL" not in q)
                and (p.get("suppressed_at") is None or "suppressed_at IS NULL" not in q)
                and (p.get("sync_status") == "live" or "sync_status = 'live'" not in q)
                and p["merchant_id"] not in excluded]
        if ":merchant_scope" in q and v.get("merchant_scope"):
            rows = [p for p in rows if p["merchant_id"] == v["merchant_scope"]]
        return rows

    async def fetch_all(self, query: str, values: Any = None):
        q = str(query)
        v = dict(values or {})
        self.queries.append(q)
        self.values.append(v)
        if "FROM catalog_skus cs" in q:
            assert "excluded_merchants" in v and "sync_status = 'live'" in q and "suppressed_at IS NULL" in q
            spellings = {val for key, val in v.items() if key.startswith("b") and key[1:].isdigit()}
            live = {p["product_key"]: p for p in self._live(q, v)}
            rows = [{**p, "sku_key": None, "source_variant_id": None} for p in live.values() if p.get("gtin") in spellings]
            for s in self.skus:
                if s.get("barcode") in spellings and not s.get("suppression_reason") and s["product_key"] in live:
                    rows.append({**live[s["product_key"]], "sku_key": s.get("sku_key", f"{s['product_key']}::v:{s['variant']}"),
                                 "source_variant_id": s["variant"]})
            rows.sort(key=lambda r: (r["product_key"], r["sku_key"] or ""))
            return rows[: opi.GTIN_ROW_CAP]
        if "LOWER(cp.canonical_url) LIKE :url_like" in q:
            rows = [p for p in self._live(q, v) if self._likes(q, v, p.get("canonical_url"))]
            return sorted(rows, key=lambda p: p["product_key"])[: opi.URL_PREFILTER_CAP]
        if "FROM external_product_seeds" in q and ":url_like" in q:
            assert "destination_url" not in q
            rows = [s for s in self.seeds
                    if s.get("status", "active") == "active" and self._likes(q, v, s.get("canonical_url"))]
            return sorted(rows, key=lambda s: s["id"])[: opi.URL_PREFILTER_CAP]
        if "source_ref = ANY(:seed_ids)" in q:
            assert "source_system = :mirror_system" in q
            return [p for p in self.products
                    if p.get("source_ref") in v["seed_ids"] and p.get("source_system") == v["mirror_system"]]
        if "id = ANY(:seed_ids)" in q and "FROM external_product_seeds" in q:  # the seed lane's own gates
            return [{"id": s["id"]} for s in self.seeds
                    if s["id"] in v["seed_ids"] and s.get("status", "active") == "active"
                    and (":serving_currency" not in q or str(s.get("price_currency") or "").upper() == v["serving_currency"])
                    and ("catalog_source_quarantine" not in q or not s.get("quarantined"))]
        if "cp.product_key = :keeper_key" in q:
            return [p for p in self._live(q, v) if p["product_key"] == v["keeper_key"]]
        if "SELECT s.product_key, s.source_ref, s.source_product_id" in q:  # _read_resolved_members' listings
            al = set(v["aliases"])
            cks = {p.get("content_key") for p in self.products if p["product_key"] in al and p.get("content_key")}
            out = sorted((p for p in self.products if p.get("content_key") in cks),
                         key=lambda p: (p["product_key"] not in al, p["product_key"]))
            return [{"product_key": p["product_key"], "source_ref": p.get("source_ref"),
                     "source_product_id": p.get("source_product_id"), "content_key": p["content_key"],
                     "is_anchor": p["product_key"] in al} for p in out][: v["limit"]]
        if "FROM identity_resolution_proposals" in q:
            if self.proposals_error:
                raise RuntimeError("proposals unreadable")
            return [p for p in self.proposals if p["content_key"] in v["cks"]]
        return []

    async def fetch_one(self, query: str, values: Any = None):
        self.queries.append(str(query))
        return None

    async def execute(self, query: str, values: Any = None):
        self.queries.append(str(query))
        return None

    def partner_queries(self) -> List[str]:
        return [q for q in self.queries if "FROM catalog_skus cs" in q or ":url_like" in q or ":seed_ids" in q]


def _product(key: str, sig: str | None, *, merchant: str = "merch_one", gtin: str | None = None,
             url: str | None = None, **extra: Any) -> Dict[str, Any]:
    return {"product_key": key, "merchant_id": merchant, "pivota_signature_id": sig, "gtin": gtin,
            "canonical_url": url, **extra}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch):
    import routes.agent_shop_gateway as gateway

    def install(**rows: Any) -> FakeStore:
        fake = FakeStore(**rows)
        monkeypatch.setattr(gateway.database, "fetch_all", fake.fetch_all)
        monkeypatch.setattr(gateway.database, "fetch_one", fake.fetch_one)
        monkeypatch.setattr(gateway.database, "execute", fake.execute)
        return fake

    return install


@pytest.fixture
def core_spy(monkeypatch: pytest.MonkeyPatch):
    """Stands in for offers.resolve itself: records the payload it is asked and answers by product id."""
    import routes.agent_shop_gateway as gateway

    calls: List[Any] = []

    async def fake_core(payload, request_metadata, background_tasks, caller_api_key=None, caller_assertion=None):
        calls.append(payload)
        pid = payload.product.product_id or payload.product.sku_id
        if not pid:
            return {"status": "error", "error": {"code": "MISSING_PRODUCT_REF", "message": "x"}}
        return {"status": "success", "input": {"product_id": payload.product.product_id, "sku_id": payload.product.sku_id},
                "offers": [{"offer_id": f"of_{pid}"}], "offers_count": 1}

    monkeypatch.setattr(gateway, "_handle_offers_resolve", fake_core)
    return calls


# ── GTIN rule ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        (EAN13, "0" + EAN13),
        (EAN8, "000000" + EAN8),
        (UPCA, "00" + UPCA),
        (GTIN14, GTIN14),
        ("0" + EAN13, "0" + EAN13),          # the same product spelt as GTIN-14
        (f"  {EAN13}\t", "0" + EAN13),       # surrounding whitespace trimmed
        ("4006381333932", None),             # check digit wrong
        ("73513538", None),                  # check digit wrong (8)
        ("036000291453", None),              # check digit wrong (12)
        ("10036000291458", None),            # check digit wrong (14)
        ("12345678905", None),               # 11 digits, check digit valid: length refused
        ("123456789012343", None),           # 15 digits, check digit valid: length refused
        ("97803064063", None),               # 11
        ("1234567", None),                   # 7
        ("00000000", None),                  # all zeros (check digit 0 would pass)
        ("4006-381333931", None),            # separators are not digits
        ("4006381 333931", None),
        ("40063813339a1", None),
        ("400638133393１", None),            # a full-width digit
        ("４００６３８１３３３９３１", None),  # full-width digits throughout
        ("٤٠٠٦٣٨١٣٣٣٩٣١", None),             # Arabic-Indic digits
        ("4006381333931\n", "0" + EAN13),   # trailing newline is outer whitespace
        (4006381333931, None),               # not a string
        (None, None),
        ("", None),
    ],
)
def test_gtin_rule_table(raw: Any, expected: str | None) -> None:
    assert opi.gtin14_or_none(raw) == expected


def test_unicode_digits_are_refused_although_python_reads_them_as_digits() -> None:
    arabic = "٤٠٠٦٣٨١٣٣٣٩٣١"
    assert arabic.isdigit() and int(arabic) == int(EAN13)
    assert opi.gtin14_or_none(arabic) is None


def _with_check_digit(body: str) -> str:
    weighted = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return body + str((10 - weighted % 10) % 10)


@pytest.mark.parametrize("body, restricted", [
    # EAN-13 / GTIN-13: prefix 02 and 20-29 are restricted circulation; 04 is the UPC-12 "4" below
    ("020123456789", True), ("200123456789", True), ("212345678901", True), ("250000000001", True),
    ("290000000001", True), ("400638133393", False), ("012345678901", False), ("300000000001", False),
    ("030000000001", False), ("190000000001", False),
    # UPC-12 starting 2 or 4 (as the GTIN-13 "02"/"04" in 14-digit form)
    ("21234567890", True), ("41234567890", True), ("03600029145", False), ("71234567890", False),
    # GTIN-8 starting 0 or 2
    ("0123456", True), ("2123456", True), ("7351353", False), ("9123456", False),
])
def test_restricted_circulation_gtins(body: str, restricted: bool) -> None:
    code = _with_check_digit(body)
    gtin14 = opi.gtin14_or_none(code)
    assert gtin14 is not None, code                       # valid input
    assert opi.gtin_is_restricted(gtin14) is restricted, code
    # Its zero-padded GTIN-14 (and, for a short code, the GTIN-13 form) is the same number.
    assert opi.gtin_is_restricted(opi.gtin14_or_none(code.zfill(14))) is restricted
    if len(code) < 13:
        assert opi.gtin_is_restricted(opi.gtin14_or_none(code.zfill(13))) is restricted


@pytest.mark.parametrize("body", ["020123456789", "250000000001", "41234567890", "0123456", "2123456"])
def test_a_restricted_gtin_is_accepted_and_never_matched(switch_on, core_spy, store, client, body) -> None:
    code = _with_check_digit(body)
    fake = store(products=[_product("k1", SIG_A, gtin=code.zfill(14))])
    response = _invoke(client, {"product": {}, "gtin": code})
    assert response["status"] == "success"
    assert response["subject_resolution"] == {"by": "gtin", "status": "unresolved", "reason": "restricted_gtin"}
    assert response["metadata"]["reason"] == "restricted_gtin"
    assert response["offers"] == [] and fake.partner_queries() == [] and core_spy == []


# ── URL normalisation ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("https://shop.invalid/products/serum", "https://shop.invalid/products/serum"),
        ("HTTPS://WWW.Shop.INVALID/products/Serum", "https://shop.invalid/products/Serum"),  # path case kept
        ("https://shop.invalid/products/serum/", "https://shop.invalid/products/serum"),
        ("https://shop.invalid/products/serum#reviews", "https://shop.invalid/products/serum"),
        # tracking parameters are dropped (by prefix and by key, case-folded) ...
        ("https://shop.invalid/p?utm_source=x&UTM_Medium=y&gclid=1&fbclid=2&msclkid=3&srsltid=4&mc_cid=5"
         "&_ga=6&igshid=7&yclid=8&dclid=9&ttclid=10", "https://shop.invalid/p"),
        # ... every other one is kept, sorted, with its exact key and value
        ("https://shop.invalid/p?variant=42&utm_source=x", "https://shop.invalid/p?variant=42"),
        ("https://shop.invalid/p?b=2&a=1", "https://shop.invalid/p?a=1&b=2"),
        ("https://shop.invalid/p?Variant=42", "https://shop.invalid/p?Variant=42"),
        ("https://shop.invalid/p?ref=partner", "https://shop.invalid/p?ref=partner"),   # may name a product
        ("https://shop.invalid/p?aff=1", "https://shop.invalid/p?aff=1"),
        # stores that name the product in the query (invented hosts)
        ("https://mall.invalid/product/detail?prdtNo=GA1&dataSource=search",
         "https://mall.invalid/product/detail?dataSource=search&prdtNo=GA1"),
        ("https://cafe.invalid/product/detail.html?product_no=12&cate_no=24",
         "https://cafe.invalid/product/detail.html?cate_no=24&product_no=12"),
        ("https://cart.invalid/index.php?route=product/product&product_id=50",
         "https://cart.invalid/index.php?product_id=50&route=product%2Fproduct"),
        ("http://shop.invalid/p", "http://shop.invalid/p"),               # the scheme is kept
        ("http://shop.invalid:80/p", "http://shop.invalid/p"),
        ("https://shop.invalid:443/p", "https://shop.invalid/p"),
        ("https://shop.invalid:8443/p", "https://shop.invalid:8443/p"),
        ("https://www.shop.invalid/", "https://shop.invalid"),
        ("https://shop.invalid:/p", "https://shop.invalid/p"),             # an empty port is no port
        ("https://shop.invalid:065535/p", "https://shop.invalid:65535/p"),
        ("https://wwwshop.invalid/p", "https://wwwshop.invalid/p"),     # only a `www.` label is dropped
        ("https://shop..invalid/p", None),
        ("https://shop.invalid./p", None),
        ("https://-shop.invalid/p", None),
        ("https:shop.invalid/p", None),
        ("https://shop.invalid:8a/p", None),
        ("https://shop.invalid/a​b", None),
        ("ftp://shop.invalid/p", None),
        ("javascript:alert(1)", None),
        ("shop.invalid/p", None),
        ("https://user:pw@shop.invalid/p", None),
        ("https://127.0.0.1/p", None),
        ("https://[::1]/p", None),
        ("https://localhost/p", None),
        ("https://shop.invalid:99999/p", None),
        ("https://shop.invalid/a b", None),
        ("https://shop.invalid/a\x00b", None),
        ("https://shöp.invalid/p", None),
        ("https://shop.invalid/" + "a" * 2100, None),
        (123, None),
        (None, None),
    ],
)
def test_url_normalisation_table(raw: Any, expected: str | None) -> None:
    assert opi.normalize_product_url(raw) == expected


def test_two_query_named_products_are_two_products() -> None:
    for a, b in [
        ("https://mall.invalid/product/detail?prdtNo=A", "https://mall.invalid/product/detail?prdtNo=B"),
        ("https://cafe.invalid/product/detail.html?product_no=12", "https://cafe.invalid/product/detail.html?product_no=13"),
        ("https://cart.invalid/index.php?route=product/product&product_id=50",
         "https://cart.invalid/index.php?route=product/product&product_id=51"),
    ]:
        assert opi.product_url_listing(a) != opi.product_url_listing(b)
        assert opi.product_url_listing(a) == opi.product_url_listing(a + "&utm_source=partner#top")


def test_a_known_listing_host_keeps_exactly_its_listing_keys() -> None:
    from services.catalog_enrichment_agent.ingestion import _LISTING_QUERY_KEYS

    host = next(iter(_LISTING_QUERY_KEYS))
    key = _LISTING_QUERY_KEYS[host][0]
    base = f"https://{host}/product/detail"
    assert opi.normalize_product_url(f"{base}?{key}=GA1&dataSource=search&b=1") == f"{base}?{key}=GA1"
    assert opi.product_url_listing(f"{base}?{key}=GA1&dataSource=x") == opi.product_url_listing(f"{base}?{key}=GA1")
    assert opi.product_url_listing(f"{base}?{key}=GA1") != opi.product_url_listing(f"{base}?{key}=GA2")
    # The key missing, blank or twice: no listing.
    for query in ("", f"?{key}=", f"?{key}=GA1&{key}=GA2", "?dataSource=x"):
        assert opi.product_url_listing(base + query) is None, query


@pytest.mark.parametrize("raw", [
    "https://shop.invalid", "https://shop.invalid/", "https://www.shop.invalid//", "https://shop.invalid/#/p/99",
    "https://shop.invalid/?product_no=12",
])
def test_a_url_with_no_path_names_no_listing(raw: str) -> None:
    assert opi.normalize_product_url(raw) is not None
    assert opi.product_url_listing(raw) is None


@pytest.mark.parametrize("raw", [
    "https://shop.invalid/index.html#/product/12", "https://shop.invalid/index.html#/product/99",
    "https://shop.invalid/shop#!/item/5", "https://shop.invalid/shop/#!/item/6", "https://shop.invalid/#/p/99",
    "https://shop.invalid/app?x=1#/p/7",
])
def test_a_fragment_route_names_no_listing(raw: str) -> None:
    # `#/product/12` and `#/product/99` would both be the router page `index.html`: never one listing.
    assert opi.normalize_product_url(raw) is not None
    assert opi.product_url_listing(raw) is None


@pytest.mark.parametrize("raw, listing", [
    ("https://shop.invalid/p/serum#reviews", "https://shop.invalid/p/serum"),
    ("https://shop.invalid/p/serum#", "https://shop.invalid/p/serum"),
    ("https://shop.invalid/p/serum#section/2", "https://shop.invalid/p/serum"),
])
def test_a_plain_fragment_is_dropped(raw: str, listing: str) -> None:
    assert opi.product_url_listing(raw) == listing


def test_url_length_limit_is_2048() -> None:
    base = "https://shop.invalid/"
    assert opi.normalize_product_url(base + "a" * (2048 - len(base))) is not None
    assert opi.normalize_product_url(base + "a" * (2049 - len(base))) is None


def test_the_like_prefilter_escapes_wildcards() -> None:
    assert opi.url_prefilter_pattern("https://shop.invalid/p/a_b%c?x=1") == "%shop.invalid/p/a\\_b\\%c%"


def test_the_tracking_keys_include_the_destination_liveness_ones() -> None:
    from services import external_seed_destination_liveness as live

    assert set(live._IDENTITY_IGNORED_QUERY_PREFIXES) <= set(opi.TRACKING_QUERY_PREFIXES)
    assert live._IDENTITY_IGNORED_QUERY_KEYS - {"variant"} <= opi.TRACKING_QUERY_KEYS


def test_the_module_never_fetches() -> None:
    import inspect

    source = inspect.getsource(opi)
    for client_name in ("httpx", "requests", "aiohttp", "urlopen", "urllib.request"):
        assert client_name not in source


# ── the decision ───────────────────────────────────────────────────────────────────────────────


async def test_decide() -> None:
    L = opi.Listing
    assert (await opi.decide({})).status == "unresolved"
    assert (await opi.decide({"cp:a": L(None, "a")})).status == "unresolved"
    assert await opi.decide({"cp:a": L(SIG_A, "a")}) == opi.SubjectOutcome("resolved", SIG_A, None, 1)
    assert await opi.decide({"cp:a": L(SIG_A, "a", None, frozenset({"v1"}))}) == opi.SubjectOutcome("resolved", SIG_A, "v1", 1)
    assert (await opi.decide({"cp:a": L(SIG_A, "a", None, frozenset({"v1", "v2"}))})).status == "ambiguous"
    assert (await opi.decide({"cp:a": L(SIG_A, "a"), "cp:b": L(SIG_B, "b")})).status == "ambiguous"
    assert (await opi.decide({"cp:a": L(SIG_A, "a"), "cp:b": L(None, "b")})).status == "ambiguous"
    assert (await opi.decide({"cp:a": L(SIG_A, "a")}, overflow=True)).status == "ambiguous"
    assert (await opi.decide({}, overflow=True)).status == "unresolved"


# ── switch off, and on without a partner field: byte for byte ─────────────────────────────────


def test_switch_reads_on_only(monkeypatch: pytest.MonkeyPatch) -> None:
    for value, on in (("on", True), (" ON ", True), ("off", False), ("", False), ("1", False), ("true", False)):
        monkeypatch.setenv(opi.PARTNER_INPUT_ENV, value)
        assert opi.partner_input_enabled() is on
    monkeypatch.delenv(opi.PARTNER_INPUT_ENV)
    assert opi.partner_input_enabled() is False


@pytest.mark.parametrize(
    "base",
    [
        {"product": {"product_id": SIG_A}, "limit": 5},
        {"product": {}, "limit": 5},
        {"product": {}, "limit": 5, "market": "USA"},
    ],
)
def test_off_answers_byte_for_byte_as_before(client: TestClient, store, monkeypatch: pytest.MonkeyPatch, base) -> None:
    monkeypatch.delenv(opi.PARTNER_INPUT_ENV, raising=False)
    fake = store()
    plain = _invoke(client, base)
    extra = _invoke(client, {
        **base,
        "gtin": EAN13,
        "product_url": "https://shop.invalid/p",
        "product": {**base["product"], "brand": "Brand X", "title": "Serum", "variant_title": "30 ml"},
    })
    assert _strip_clock(extra) == _strip_clock(plain)
    assert "subject_resolution" not in json.dumps(extra)
    assert fake.partner_queries() == []
    # A malformed value is not refused either: off, nothing reads it.
    bad = _invoke(client, {**base, "gtin": "nope", "product_url": "ftp://x", "product": {**base["product"], "title": 5}})
    assert _strip_clock(bad) == _strip_clock(plain)


@pytest.mark.parametrize(
    "base",
    [
        {"product": {"product_id": SIG_A}, "limit": 5},
        {"product": {"sku_id": "sku_1"}, "limit": 5, "market": "US"},
        {"product": {"product_id": SIG_A, "merchant_id": "merch_one"}, "limit": 2, "commerce_surface": "agent_api"},
        {"product": {}, "limit": 5},
        {"product": {}, "limit": 5, "gtin": "  ", "product_url": "", "product_url_conflict": False},
    ],
)
def test_on_a_request_with_no_partner_field_answers_byte_for_byte_as_off(client, store, monkeypatch, base) -> None:
    fake = store()
    monkeypatch.delenv(opi.PARTNER_INPUT_ENV, raising=False)
    off = _invoke(client, base)
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "on")
    on = _invoke(client, base)
    assert _strip_clock(on) == _strip_clock(off)
    assert "subject_resolution" not in on and "partner_anchor" not in on
    assert fake.partner_queries() == []


def test_off_hands_offers_resolve_the_same_payload_and_returns_its_answer(core_spy, client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv(opi.PARTNER_INPUT_ENV, "off")
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body == {"status": "error", "error": {"code": "MISSING_PRODUCT_REF", "message": "x"}}
    assert len(core_spy) == 1 and core_spy[0].product.product_id is None and core_spy[0].gtin == EAN13


# ── precedence ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("named", [{"product_id": SIG_B}, {"sku_id": "sku_1"}, {"product_id": SIG_B, "sku_id": "sku_1"}])
def test_a_product_id_wins_and_the_partner_inputs_are_not_read(switch_on, core_spy, store, client, named) -> None:
    fake = store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    body = _invoke(client, {"product": {**named, "title": 5}, "gtin": "bad", "product_url": "ftp://x"})
    assert body["status"] == "success"
    assert body["subject_resolution"] == {"by": "product_id", "status": "resolved"}
    assert "partner_anchor" not in body
    assert core_spy[0].product.product_id == named.get("product_id")
    assert fake.partner_queries() == []


def test_a_product_id_beside_a_valid_gtin_is_still_the_product(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    body = _invoke(client, {"product": {"product_id": SIG_B}, "gtin": EAN13})
    assert body["input"]["product_id"] == SIG_B
    assert core_spy[0].product.product_id == SIG_B


# ── GTIN: resolved / ambiguous / unresolved / unavailable ──────────────────────────────────────


@pytest.mark.parametrize("asked", [EAN13, "0" + EAN13])
def test_gtin_on_the_listing_resolves_to_it_with_no_variant(switch_on, core_spy, store, client, asked) -> None:
    fake = store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    body = _invoke(client, {"product": {}, "gtin": asked})
    assert body["subject_resolution"] == {"by": "gtin", "status": "resolved"}
    assert "partner_anchor" not in body
    assert core_spy[-1].product.product_id == SIG_A and core_spy[-1].product.sku_id is None
    spellings = {val for key, val in fake.values[0].items() if key.startswith("b") and key[1:].isdigit()}
    assert spellings == {"0" + EAN13, EAN13}


@pytest.mark.parametrize("stored", [EAN13, "0" + EAN13])
def test_gtin_on_a_sku_names_that_variant(switch_on, core_spy, store, client, stored) -> None:
    store(products=[_product("k1", SIG_A)],
          skus=[{"product_key": "k1", "variant": "v_30ml", "barcode": stored},
                {"product_key": "k1", "variant": "v_50ml", "barcode": UPCA}])
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "resolved"}
    assert (core_spy[-1].product.product_id, core_spy[-1].product.sku_id) == (SIG_A, "v_30ml")
    assert body["input"] == {"product_id": SIG_A, "sku_id": "v_30ml"}


def test_gtin_on_two_skus_of_one_listing_is_ambiguous(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)],
          skus=[{"product_key": "k1", "variant": "v1", "barcode": EAN13}, {"product_key": "k1", "variant": "v2", "barcode": EAN13}])
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "ambiguous"}
    assert core_spy == []


def test_the_synthetic_canonical_sku_names_no_variant(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)],
          skus=[{"product_key": "k1", "variant": "canonical", "sku_key": "k1::canonical", "barcode": EAN13},
                {"product_key": "k1", "variant": "v1", "barcode": EAN13}])
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.sku_id == "v1"


def test_gtin_resolved_is_the_product_id_answer_exactly(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    by_gtin = _invoke(client, {"product": {}, "gtin": EAN13, "market": "US", "limit": 4})
    by_id = _invoke(client, {"product": {"product_id": SIG_A}, "market": "US", "limit": 4})
    assert by_gtin.pop("subject_resolution") == {"by": "gtin", "status": "resolved"}
    assert "subject_resolution" not in by_id
    assert by_gtin == by_id
    a, b = core_spy
    assert a.model_dump(exclude={"gtin"}) == b.model_dump(exclude={"gtin"})


def test_gtin_resolved_through_the_real_offers_resolve_equals_the_product_id_call(switch_on, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    by_gtin = _invoke(client, {"product": {}, "gtin": EAN13, "limit": 4})
    by_id = _invoke(client, {"product": {"product_id": SIG_A}, "limit": 4})
    by_gtin.pop("subject_resolution")
    assert _strip_clock(by_gtin) == _strip_clock(by_id)
    assert by_gtin["input"]["product_id"] == SIG_A


def test_gtin_on_two_listings_is_ambiguous_and_serves_no_offer(switch_on, core_spy, store, client) -> None:
    store(
        products=[_product("k1", SIG_A, gtin="0" + EAN13), _product("k2", SIG_B, merchant="merch_two")],
        skus=[{"product_key": "k2", "variant": "v1", "barcode": EAN13}],
    )
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "ambiguous"}
    assert body["offers"] == [] and body["offers_count"] == 0
    assert body["partner_anchor"] == {"gtin": EAN13}
    assert SIG_A not in json.dumps(body) and SIG_B not in json.dumps(body) and "merch_" not in json.dumps(body)
    assert core_spy == []


def test_gtin_scoped_to_a_merchant_picks_that_merchants_listing(switch_on, core_spy, store, client) -> None:
    fake = store(products=[_product("k1", SIG_A, gtin="0" + EAN13), _product("k2", SIG_B, merchant="merch_two", gtin="0" + EAN13)])
    body = _invoke(client, {"product": {"merchant_id": "merch_two"}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "resolved"}
    assert core_spy[-1].product.product_id == SIG_B and core_spy[-1].product.merchant_id == "merch_two"
    assert fake.values[0]["merchant_scope"] == "merch_two"


def test_a_test_merchants_listing_is_neither_matched_nor_counted(switch_on, core_spy, store, client, excluded) -> None:
    excluded.add("merch_rig")
    fake = store(products=[_product("k1", SIG_A, gtin="0" + EAN13), _product("k2", SIG_B, merchant="merch_rig", gtin="0" + EAN13)])
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == SIG_A
    assert "merch_rig" in fake.values[0]["excluded_merchants"]


@pytest.mark.parametrize(
    "products, skus",
    [
        ([], []),
        ([_product("k1", SIG_A, gtin="0" + EAN8)], []),                      # another barcode
        ([_product("k1", SIG_A, gtin="0" + EAN13, suppression_reason="x")], []),  # suppressed
        ([_product("k1", SIG_A, gtin="0" + EAN13, suppressed_at="2026-11-01")], []),
        ([_product("k1", SIG_A, gtin="0" + EAN13, sync_status="archived")], []),  # not live
        ([_product("k1", None, gtin="0" + EAN13)], []),                      # one listing, no product id
        ([_product("k1", SIG_A)], [{"product_key": "k1", "variant": "v1", "barcode": EAN13, "suppression_reason": "x"}]),
    ],
)
def test_gtin_with_no_servable_match_is_unresolved(switch_on, core_spy, store, client, products, skus) -> None:
    store(products=products, skus=skus)
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "unresolved"}
    assert body["offers"] == [] and body["metadata"]["reason"] == "subject_unresolved"
    assert body["partner_anchor"] == {"gtin": EAN13}
    assert core_spy == []


def test_gtin_at_the_row_cap_never_resolves(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A)],
          skus=[{"product_key": "k1", "variant": f"v{i:02d}", "barcode": EAN13} for i in range(opi.GTIN_ROW_CAP)])
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_failed_lookup_is_unavailable_and_retriable(switch_on, core_spy, client, monkeypatch) -> None:
    import routes.agent_shop_gateway as gateway

    async def boom(query, values=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(gateway.database, "fetch_all", boom)
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "unavailable", "retriable": True}
    assert body["metadata"]["reason"] == "subject_lookup_unavailable"
    assert body["metadata"]["sources"][0]["status"] == "error"
    assert body["offers"] == [] and body["partner_anchor"] == {"gtin": EAN13}
    assert core_spy == []


def test_a_timed_out_lookup_is_unavailable(switch_on, core_spy, client, monkeypatch) -> None:
    import asyncio

    import routes.agent_shop_gateway as gateway

    monkeypatch.setattr(opi, "LOOKUP_DEADLINE_SECONDS", 0.15)

    async def slow(query, values=None):
        await asyncio.sleep(1)
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", slow)
    body = _invoke(client, {"product": {}, "product_url": "https://shop.invalid/p/serum"})
    assert body["subject_resolution"]["status"] == "unavailable"
    assert core_spy == []


def test_the_whole_lookup_has_one_deadline(switch_on, core_spy, client, monkeypatch) -> None:
    """Each statement is quick enough alone; together they pass the ONE deadline: unavailable, on time."""
    import asyncio
    import time

    import routes.agent_shop_gateway as gateway

    monkeypatch.setattr(opi, "LOOKUP_DEADLINE_SECONDS", 0.8)
    statements: List[str] = []

    async def each_0_4s(query, values=None):
        statements.append(str(query))
        await asyncio.sleep(0.4)
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", each_0_4s)
    started = time.perf_counter()
    body = _invoke(client, {"product": {}, "product_url": "https://shop.invalid/p/serum"})
    assert body["subject_resolution"]["status"] == "unavailable"
    assert time.perf_counter() - started < 1.1
    assert len(statements) == 2  # the catalog read finished in 0.4 s; the seed read ran out of the 0.8 s


def test_a_store_that_names_products_in_the_query_resolves_among_60(switch_on, core_spy, store, client) -> None:
    base = "https://cafe.invalid/product/detail.html"
    rows = [_product(f"k{i:02d}", f"sig_{i:032d}", url=f"{base}?product_no={i}&cate_no=24") for i in range(1, 61)]
    fake = store(products=rows)
    body = _invoke(client, {"product": {}, "product_url": f"{base}?cate_no=24&product_no=37&utm_source=x"})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == f"sig_{37:032d}"
    catalog = next(v for q, v in zip(fake.queries, fake.values) if "LOWER(cp.canonical_url) LIKE :url_like" in q)
    assert sorted(v for k, v in catalog.items() if k.startswith("url_q")) == ["%cate\\_no=24%", "%product\\_no=37%"]


def test_a_mirror_is_only_the_mirrors_own_row(switch_on, core_spy, store, client) -> None:
    # Another writer's row carrying the seed's external id as its source_product_id is not its mirror.
    store(products=[_product("prod::other", SIG_B, source_product_id="ext_1", source_ref="s1", source_system="crawl_v1")],
          seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL}])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == "ext_1"


@pytest.mark.parametrize("seed, market, status", [
    ({"price_currency": "GBP"}, None, "unresolved"),       # a US buyer is never served a GBP seed
    ({"price_currency": "GBP"}, "GB", "resolved"),
    ({"price_currency": None}, None, "unresolved"),
    ({"quarantined": True}, None, "unresolved"),
    ({}, "ZZ", None),                                      # a market nothing is priced in: refused first
])
def test_an_unmirrored_seed_resolves_only_when_the_seed_lane_would_serve_it(
    switch_on, core_spy, store, client, seed, market, status,
) -> None:
    store(seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL, **seed}])
    body = _invoke(client, {"product": {}, "product_url": URL, **({"market": market} if market else {})})
    if status is None:
        assert body["error"]["reason"] == "market_not_priced"
        return
    assert body["subject_resolution"]["status"] == status


def test_an_id_that_serves_nothing_is_not_reported_resolved(switch_on, store, client, monkeypatch) -> None:
    import routes.agent_shop_gateway as gateway

    store()

    async def core_without_offers(payload, *args, **kwargs):
        return {"status": "success", "input": {"product_id": payload.product.product_id}, "offers": [], "offers_count": 0}

    monkeypatch.setattr(gateway, "_handle_offers_resolve", core_without_offers)
    body = _invoke(client, {"product": {"product_id": SIG_A}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "product_id", "status": "unresolved"}


# ── GTIN / URL on several listings of one resolved group ──────────────────────────────────────


@pytest.fixture
def group_on(monkeypatch: pytest.MonkeyPatch) -> None:
    import routes.agent_shop_gateway as gateway

    monkeypatch.setenv(gateway.OFFERS_RESOLVE_GROUP_SEED_SIBLINGS_ENV, "on")


def _group_rows(*, valid: bool = True, keeper: str = "k1", ck2: str = CK) -> Dict[str, Any]:
    products = [
        _product("k1", SIG_A, gtin="0" + EAN13, url="https://brand.invalid/p/serum", content_key=CK),
        _product("k2", SIG_B, merchant="merch_two", gtin="0" + EAN13, url="https://brand.invalid/p/serum/", content_key=ck2),
    ]
    return {"products": products, "proposals": [_attach("k2", keeper, valid=valid)]}


@pytest.mark.parametrize("ask", [{"gtin": EAN13}, {"product_url": "https://brand.invalid/p/serum"}])
def test_several_listings_of_one_resolved_group_resolve_to_its_keeper(switch_on, group_on, core_spy, store, client, ask) -> None:
    store(**_group_rows())
    body = _invoke(client, {"product": {}, **ask})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == SIG_A


def test_a_resolved_group_resolves_only_while_group_siblings_serving_is_on(switch_on, core_spy, store, client, monkeypatch) -> None:
    import routes.agent_shop_gateway as gateway

    for mode in ("off", "shadow", ""):
        monkeypatch.setenv(gateway.OFFERS_RESOLVE_GROUP_SEED_SIBLINGS_ENV, mode)
        store(**_group_rows())
        assert _invoke(client, {"product": {}, "gtin": EAN13})["subject_resolution"]["status"] == "ambiguous", mode
    assert core_spy == []


@pytest.mark.parametrize("rows", [
    _group_rows(valid=False),          # no valid matcher verdict: content_key equality alone is not a group
    _group_rows(ck2="ck_" + "2" * 32),  # two content keys
    {"products": _group_rows()["products"], "proposals": []},
])
def test_listings_that_are_not_one_resolved_group_stay_ambiguous(switch_on, group_on, core_spy, store, client, rows) -> None:
    store(**rows)
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_group_with_two_keepers_or_a_dead_keeper_does_not_answer(switch_on, group_on, core_spy, store, client) -> None:
    # Two keepers named on one key (k1 and k2): not one keeper.
    rows = _group_rows()
    rows["products"].append(_product("k3", SIG_C, merchant="merch_three", gtin="0" + EAN13, content_key=CK))
    rows["proposals"].append(_attach("k3", "k2"))
    store(**rows)
    assert _invoke(client, {"product": {}, "gtin": EAN13})["subject_resolution"]["status"] == "ambiguous"
    # One keeper, the keeper's own listing archived (so it is no match either, and the group answers nothing).
    rows = _group_rows()
    rows["products"][0]["sync_status"] = "archived"
    rows["products"].append(_product("k3", SIG_C, merchant="merch_three", gtin="0" + EAN13, content_key=CK))
    rows["proposals"].append(_attach("k3", "k1"))
    store(**rows)
    assert _invoke(client, {"product": {}, "gtin": EAN13})["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_unreadable_group_evidence_is_unavailable_not_ambiguous(switch_on, group_on, core_spy, store, client) -> None:
    store(**_group_rows(), proposals_error=True)
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "unavailable", "retriable": True}
    assert core_spy == []


def test_a_suppressed_keeper_does_not_answer(switch_on, group_on, core_spy, store, client) -> None:
    rows = _group_rows(keeper="k3")
    rows["products"].append(_product("k3", SIG_C, merchant="merch_three", content_key=CK, suppression_reason="dup"))
    rows["proposals"] = [_attach("k1", "k3"), _attach("k2", "k3")]
    store(**rows)
    assert _invoke(client, {"product": {}, "gtin": EAN13})["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_keeper_that_moved_to_another_content_key_does_not_answer(switch_on, group_on, core_spy, store, client) -> None:
    # The verdicts on CK still name k3 as keeper, but k3 is now a listing of another key: not a member
    # of this group, however live it is.
    rows = _group_rows(keeper="k3")
    rows["products"].append(_product("k3", SIG_C, merchant="merch_three", content_key="ck_" + "9" * 32))
    rows["proposals"] = [_attach("k1", "k3"), _attach("k2", "k3")]
    store(**rows)
    assert _invoke(client, {"product": {}, "gtin": EAN13})["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_listings_of_two_different_resolved_groups_stay_ambiguous(switch_on, group_on, core_spy, store, client) -> None:
    ck2 = "ck_" + "2" * 32
    store(
        products=[
            _product("k1", SIG_A, gtin="0" + EAN13, content_key=CK),
            _product("kk1", "sig_" + "4" * 32, merchant="merch_four", content_key=CK),
            _product("k2", SIG_B, merchant="merch_two", gtin="0" + EAN13, content_key=ck2),
            _product("kk2", "sig_" + "5" * 32, merchant="merch_five", content_key=ck2),
        ],
        proposals=[_attach("k1", "kk1", CK), _attach("k2", "kk2", ck2)],
    )
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_group_keeper_of_another_merchant_never_answers_a_scoped_call(switch_on, group_on, core_spy, store, client) -> None:
    rows = _group_rows(keeper="k3")
    rows["products"] = [dict(p, merchant_id="merch_x") for p in rows["products"]]
    rows["products"].append(_product("k3", SIG_C, merchant="merch_y", content_key=CK))
    rows["proposals"] = [_attach("k2", "k3"), _attach("k1", "k3")]
    store(**rows)
    body = _invoke(client, {"product": {"merchant_id": "merch_x"}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_group_with_a_variant_needs_the_keepers_own_variant(switch_on, group_on, core_spy, store, client) -> None:
    rows = _group_rows()
    for p in rows["products"]:
        p["gtin"] = None
    store(**rows, skus=[{"product_key": "k2", "variant": "v2", "barcode": EAN13}, {"product_key": "k1", "variant": "v1", "barcode": EAN13}])
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"]["status"] == "resolved"
    assert (core_spy[-1].product.product_id, core_spy[-1].product.sku_id) == (SIG_A, "v1")
    # The keeper matched on its own gtin only, the other listing on a SKU: the keeper's variant is unknown.
    rows["products"][0]["gtin"] = "0" + EAN13
    store(**rows, skus=[{"product_key": "k2", "variant": "v2", "barcode": EAN13}])
    assert _invoke(client, {"product": {}, "gtin": EAN13})["subject_resolution"]["status"] == "ambiguous"


# ── product_url: resolved / ambiguous / unresolved ─────────────────────────────────────────────

URL = "https://shop.invalid/products/serum"


@pytest.mark.parametrize(
    "asked",
    [URL, "https://www.SHOP.invalid/products/serum/", URL + "?utm_source=partner#top"],
)
def test_url_resolves_to_the_one_catalog_listing(switch_on, core_spy, store, client, asked) -> None:
    store(products=[_product("k1", SIG_A, url="https://www.shop.invalid/products/serum/?gclid=feed")])
    body = _invoke(client, {"product": {}, "product_url": asked})
    assert body["subject_resolution"] == {"by": "product_url", "status": "resolved"}
    assert core_spy[-1].product.product_id == SIG_A


def test_url_matches_exactly_not_by_containment(switch_on, core_spy, store, client) -> None:
    # Each row CONTAINS the asked host+path (the prefilter returns it) and is another product.
    store(
        products=[
            _product("k1", SIG_A, url=URL + "-mini"),
            _product("k2", SIG_B, url=URL + "/refill"),
            _product("k3", SIG_C, url="https://other.invalid/r?to=shop.invalid/products/serum"),
            _product("k4", "sig_" + "d" * 32, url=URL + "?size=mini"),
        ],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL + "-set"}],
    )
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"] == {"by": "product_url", "status": "unresolved"}
    assert core_spy == []


@pytest.mark.parametrize("url_a, url_b", [
    ("https://mall.invalid/product/detail?prdtNo=A", "https://mall.invalid/product/detail?prdtNo=B"),
    ("https://cafe.invalid/product/detail.html?product_no=12", "https://cafe.invalid/product/detail.html?product_no=13"),
    ("https://cart.invalid/index.php?route=product/product&product_id=50",
     "https://cart.invalid/index.php?route=product/product&product_id=51"),
    (URL + "?variant=1", URL + "?variant=2"),
])
def test_url_query_named_products_resolve_to_their_own_listing(switch_on, core_spy, store, client, url_a, url_b) -> None:
    store(products=[_product("k1", SIG_A, url=url_a + "&utm_source=feed"), _product("k2", SIG_B, url=url_b)])
    body = _invoke(client, {"product": {}, "product_url": url_b + "&gclid=x"})
    assert body["subject_resolution"]["status"] == "resolved", url_b
    assert core_spy[-1].product.product_id == SIG_B


@pytest.mark.parametrize("asked", ["https://shop.invalid/", "https://shop.invalid/#/p/99", "https://shop.invalid?product_no=1"])
def test_a_url_with_no_path_is_unresolved_never_the_homepage_row(switch_on, core_spy, store, client, asked) -> None:
    fake = store(products=[_product("k1", SIG_A, url="https://shop.invalid/"), _product("k2", SIG_B, url="https://shop.invalid")])
    body = _invoke(client, {"product": {}, "product_url": asked})
    assert body["subject_resolution"] == {"by": "product_url", "status": "unresolved"}
    assert fake.partner_queries() == [] and core_spy == []


def test_a_stored_homepage_url_never_matches(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, url="https://shop.invalid/#/products/serum")],
          seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": "https://shop.invalid/"}])
    assert _invoke(client, {"product": {}, "product_url": URL})["subject_resolution"]["status"] == "unresolved"


def test_url_on_two_listings_is_ambiguous(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, url=URL), _product("k2", SIG_B, merchant="merch_two", url=URL + "/")])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"] == {"by": "product_url", "status": "ambiguous"}
    assert body["offers"] == [] and body["partner_anchor"] == {"product_url": URL}
    assert core_spy == []


def test_url_on_a_mirrored_seed_is_its_listing(switch_on, core_spy, store, client) -> None:
    store(
        products=[_product("prod::external_seed::external_seed::ext_1", SIG_A, url=URL, source_ref="s1", source_system="external_product_seeds_mirror_v1")],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL}],
    )
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"] == {"by": "product_url", "status": "resolved"}
    assert core_spy[-1].product.product_id == SIG_A


def test_url_on_an_unmirrored_seed_is_its_external_product_id(switch_on, core_spy, store, client) -> None:
    store(seeds=[{"id": "s1", "external_product_id": "ext_" + "1" * 24, "canonical_url": URL + "/"}])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == "ext_" + "1" * 24


def test_one_seed_product_in_two_markets_is_one_product(switch_on, core_spy, store, client) -> None:
    store(seeds=[
        {"id": "s_us", "external_product_id": "ext_1", "canonical_url": URL},
        {"id": "s_gb", "external_product_id": "ext_1", "canonical_url": URL + "#x"},
    ])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == "ext_1"


def test_url_on_two_seed_products_is_ambiguous(switch_on, core_spy, store, client) -> None:
    store(seeds=[
        {"id": "s1", "external_product_id": "ext_1", "canonical_url": URL},
        {"id": "s2", "external_product_id": "ext_2", "canonical_url": URL + "#x"},
    ])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_seeds_destination_url_is_never_matched(switch_on, core_spy, store, client) -> None:
    # Every seed of one affiliate network normalises alike on its tracking link.
    aff = "https://click.network.invalid/deeplink"
    store(seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": None, "destination_url": aff + "?id=1"}])
    body = _invoke(client, {"product": {}, "product_url": aff + "?id=1"})
    assert body["subject_resolution"]["status"] == "unresolved"
    assert core_spy == []


def test_a_seed_found_by_its_canonical_url_never_matches_on_its_destination(switch_on, core_spy, store, client) -> None:
    # The prefilter returns the row (its canonical_url contains the asked host+path); only its destination
    # equals the asked URL.
    store(seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL + "-set", "destination_url": URL}])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"
    assert core_spy == []


def test_url_under_a_merchant_scope_ignores_an_unmirrored_seed(switch_on, core_spy, store, client) -> None:
    store(seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL}])
    body = _invoke(client, {"product": {"merchant_id": "merch_one"}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"


def test_a_seed_mirrored_to_another_merchant_never_resolves_under_a_scope(switch_on, core_spy, store, client) -> None:
    """M2: under merchant X's scope, a seed mirrored to merchant Y's listing must not resolve to Y."""
    store(
        products=[_product("prod::y", SIG_B, merchant="merch_y", url=None, source_ref="s1", source_system="external_product_seeds_mirror_v1")],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL}],
    )
    body = _invoke(client, {"product": {"merchant_id": "merch_x"}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"
    assert core_spy == []


@pytest.mark.parametrize("mirror", [{"suppression_reason": "dup"}, {"sync_status": "archived"}, {"merchant": "merch_rig"}])
def test_a_seed_whose_only_mirror_is_not_servable_does_not_resolve_by_its_external_id(
    switch_on, core_spy, store, client, excluded, mirror,
) -> None:
    excluded.add("merch_rig")
    extra = {k: v for k, v in mirror.items() if k != "merchant"}
    store(products=[_product("prod::m", SIG_A, merchant=mirror.get("merchant", "merch_one"), source_ref="s1", source_system="external_product_seeds_mirror_v1", **extra)],
          seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL}])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved", mirror
    assert core_spy == []


def test_inactive_seed_and_suppressed_listing_do_not_count(switch_on, core_spy, store, client) -> None:
    store(
        products=[_product("k1", SIG_A, url=URL, suppression_reason="x")],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL, "status": "paused"}],
    )
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"


def test_a_catalog_prefilter_at_its_cap_never_resolves(switch_on, core_spy, store, client) -> None:
    filler = [_product(f"k{i:03d}", f"sig_{i:032d}", url=f"{URL}-v{i}") for i in range(opi.URL_PREFILTER_CAP)]
    store(products=[*filler, _product("zz", SIG_A, url=URL)])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"
    store(products=[_product("aa", SIG_A, url=URL), *filler])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_a_seed_prefilter_at_its_cap_with_a_hidden_second_match_is_ambiguous(switch_on, core_spy, store, client) -> None:
    """M1: more than 50 seed rows match the prefilter; the first exact match is read, a second one is
    past the cap. Never resolved to the first."""
    filler = [{"id": f"s_{i:03d}", "external_product_id": f"ext_f{i}", "canonical_url": f"{URL}-v{i}"}
              for i in range(1, opi.URL_PREFILTER_CAP + 5)]
    store(seeds=[{"id": "s_000", "external_product_id": "ext_a", "canonical_url": URL}, *filler,
                 {"id": "s_zzz", "external_product_id": "ext_b", "canonical_url": URL}])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_gtin_comes_before_url(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13), _product("k2", SIG_B, url=URL)])
    body = _invoke(client, {"product": {}, "gtin": EAN13, "product_url": URL})
    assert body["subject_resolution"]["by"] == "gtin"
    assert core_spy[-1].product.product_id == SIG_A


# ── product (brand + name + variant): never resolved by text ───────────────────────────────────


def test_product_description_is_unresolved_and_echoed(switch_on, core_spy, store, client) -> None:
    fake = store(products=[_product("k1", SIG_A, title="Serum")])
    body = _invoke(client, {"product": {
        "brand": "  Brand\x00 X ", "title": "Hydra​  Serum\n", "variant_title": "30 ml", "merchant_id": "merch_one",
    }})
    assert body["subject_resolution"] == {"by": "product", "status": "unresolved"}
    assert body["partner_anchor"] == {"product": {"brand": "Brand X", "title": "Hydra Serum", "variant_title": "30 ml"}}
    assert body["offers"] == []
    assert core_spy == [] and fake.partner_queries() == []


def test_partner_anchor_echoes_every_input_given(switch_on, store, client) -> None:
    store()
    body = _invoke(client, {"product": {"title": "Serum"}, "gtin": f" {EAN13} ", "product_url": URL + "?utm_x=1&ref=a#a"})
    assert body["partner_anchor"] == {"gtin": EAN13, "product_url": URL + "?ref=a", "product": {"title": "Serum"}}


# ── refusals by name ───────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "payload, reason",
    [
        ({"gtin": "4006381333932"}, "gtin_invalid"),
        ({"gtin": 4006381333931}, "gtin_invalid"),
        ({"gtin": "٤٠٠٦٣٨١٣٣٣٩٣١"}, "gtin_invalid"),
        ({"gtin": ["4006381333931"]}, "gtin_invalid"),
        ({"product_url": "ftp://shop.invalid/p"}, "product_url_invalid"),
        ({"product_url": "https://shop.invalid/" + "a" * 2100}, "product_url_invalid"),
        ({"productUrl": "not a url"}, "product_url_invalid"),
        ({"product_url": {"href": URL}}, "product_url_invalid"),
        ({"product_url": URL, "productUrl": URL + "-mini"}, "product_url_invalid"),  # two different URLs
        ({"product": {"title": 5}}, "product_invalid"),
        ({"product": {"brand": "b" * 301}}, "product_invalid"),
        ({"product": {"variant_title": ["30 ml"]}}, "product_invalid"),
        ({"gtin": "bad", "product_url": "ftp://x"}, "gtin_invalid"),  # the first malformed one is named
    ],
)
def test_malformed_values_are_refused_by_name_before_any_lookup(switch_on, core_spy, store, client, payload, reason) -> None:
    fake = store(products=[_product("k1", SIG_A, gtin="0" + EAN13, url=URL)])
    body = _invoke(client, {"product": {}, **payload})
    assert body["status"] == "error"
    assert body["error"]["reason"] == reason and body["error"]["code"] == reason.upper()
    assert body["offers"] == [] and "subject_resolution" not in body and "partner_anchor" not in body
    assert "4006381333932" not in json.dumps(body) and "ftp://" not in json.dumps(body)
    assert fake.queries == [] and core_spy == []


def test_the_same_url_under_both_spellings_is_one_url(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, url=URL)])
    body = _invoke(client, {"product": {}, "product_url": URL, "productUrl": URL})
    assert body["subject_resolution"]["status"] == "resolved"


def test_a_bad_market_is_refused_first_as_today(switch_on, core_spy, store, client) -> None:
    fake = store()
    body = _invoke(client, {"product": {}, "gtin": "bad", "market": "USA"})
    assert body["error"]["reason"] == "market_invalid" and "subject_resolution" not in body
    assert fake.queries == [] and core_spy == []


def test_the_vocabulary() -> None:
    assert set(opi.BY_VALUES) == {"product_id", "product_group_id", "gtin", "product_url", "product", "none"}
    assert set(opi.STATUS_VALUES) == {"resolved", "ambiguous", "unresolved", "unavailable"}
