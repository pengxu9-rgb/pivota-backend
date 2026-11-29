"""P5: a partner names the product to offers.resolve by GTIN, product URL or brand + name + variant.

services/offers_partner_input.py owns the rules; routes/agent_shop_gateway._handle_offers_resolve_entry
wires them in front of offers.resolve under OFFERS_RESOLVE_PARTNER_INPUT=on (read per call). What these
tests hold, in the order of the brief:

  - the GTIN rule (ASCII digits, 8/12/13/14, check digit, zero-padded to 14), as a table;
  - the URL normalisation, as a table, and that a URL is never fetched;
  - resolved / ambiguous / unresolved for each input, on EXACT matches only (a stored URL that merely
    contains the asked one is not it -- the fuzzy-fallback bug that once served another seller);
  - a product_id always wins (the partner inputs are not even validated);
  - off answers byte for byte as before;
  - malformed values are refused by name before any lookup.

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
EAN13 = "4006381333931"
EAN8 = "73513537"
UPCA = "036000291452"
GTIN14 = "10036000291459"
INVOKE = "/agent/shop/v1/invoke"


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


class FakeStore:
    """Answers the partner-input lookups like Postgres would from a few stored rows, and records every
    statement. Every other statement (offers.resolve's own lanes) answers no rows."""

    def __init__(self, *, products=(), skus=(), seeds=()):
        self.products = list(products)
        self.skus = list(skus)
        self.seeds = list(seeds)
        self.queries: List[str] = []
        self.values: List[Dict[str, Any]] = []

    @staticmethod
    def _like(pattern: str, value: Any) -> bool:
        if value is None:
            return False
        needle = pattern.strip("%").replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")
        return needle in str(value).lower()

    async def fetch_all(self, query: str, values: Any = None):
        q = str(query)
        v = dict(values or {})
        self.queries.append(q)
        self.values.append(v)
        live = [p for p in self.products if not p.get("suppression_reason")]
        scope = v.get("merchant_scope")
        if scope:
            live = [p for p in live if p["merchant_id"] == scope]
        if "FROM catalog_skus cs" in q:
            spellings = {val for key, val in v.items() if key.startswith("b")}
            keys = {p["product_key"] for p in live if p.get("gtin") in spellings}
            keys |= {s["product_key"] for s in self.skus if s.get("barcode") in spellings and not s.get("suppression_reason")}
            rows = [p for p in live if p["product_key"] in keys]
            return sorted(rows, key=lambda p: p["product_key"])[: opi.GTIN_LOOKUP_LIMIT]
        if "LOWER(canonical_url) LIKE :url_like" in q and "FROM catalog_products" in q:
            rows = [p for p in live if self._like(v["url_like"], p.get("canonical_url"))]
            return sorted(rows, key=lambda p: p["product_key"])[: opi.URL_PREFILTER_CAP]
        if "FROM external_product_seeds" in q and ":url_like" in q:
            rows = [
                s for s in self.seeds
                if s.get("status", "active") == "active"
                and (self._like(v["url_like"], s.get("canonical_url")) or self._like(v["url_like"], s.get("destination_url")))
            ]
            return sorted(rows, key=lambda s: s["id"])[: opi.URL_PREFILTER_CAP]
        if "source_ref = ANY(:seed_ids)" in q:
            return [
                p for p in self.products
                if not p.get("suppression_reason")
                and (p.get("source_ref") in v["seed_ids"] or p.get("source_product_id") in v["external_ids"])
            ]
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
        return {"status": "success", "input": {"product_id": pid}, "offers": [{"offer_id": f"of_{pid}"}], "offers_count": 1}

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


# ── URL normalisation ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("https://shop.invalid/products/serum", "https://shop.invalid/products/serum"),
        ("HTTPS://WWW.Shop.INVALID/products/Serum", "https://shop.invalid/products/Serum"),  # path case kept
        ("https://shop.invalid/products/serum/", "https://shop.invalid/products/serum"),
        ("https://shop.invalid/products/serum#reviews", "https://shop.invalid/products/serum"),
        ("https://shop.invalid/products/serum?utm_source=x&ref=y", "https://shop.invalid/products/serum"),
        ("https://shop.invalid/products/serum?utm_source=x&variant=42", "https://shop.invalid/products/serum?variant=42"),
        ("https://shop.invalid/p/?variant=42#x", "https://shop.invalid/p?variant=42"),
        ("https://shop.invalid/p?Variant=42", "https://shop.invalid/p"),  # the parameter name is exact
        ("http://shop.invalid/p", "http://shop.invalid/p"),               # the scheme is kept
        ("http://shop.invalid:80/p", "http://shop.invalid/p"),
        ("https://shop.invalid:443/p", "https://shop.invalid/p"),
        ("https://shop.invalid:8443/p", "https://shop.invalid:8443/p"),
        ("https://www.shop.invalid/", "https://shop.invalid"),
        ("https://shop.invalid:/p", "https://shop.invalid/p"),             # an empty port is no port
        ("https://shop.invalid:065535/p", "https://shop.invalid:65535/p"),
        ("https://shop..invalid/p", None),
        ("https://shop.invalid./p", None),
        ("https://-shop.invalid/p", None),
        ("https:shop.invalid/p", None),
        ("https://shop.invalid:8a/p", None),
        ("https://shop.invalid/a\u200bb", None),
        ("https://wwwshop.invalid/p", "https://wwwshop.invalid/p"),     # only a `www.` label is dropped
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


def test_url_length_limit_is_2048() -> None:
    base = "https://shop.invalid/"
    assert opi.normalize_product_url(base + "a" * (2048 - len(base))) is not None
    assert opi.normalize_product_url(base + "a" * (2049 - len(base))) is None


def test_the_like_prefilter_escapes_wildcards() -> None:
    assert opi.url_prefilter_pattern("https://shop.invalid/p/a_b%c") == "%shop.invalid/p/a\\_b\\%c%"


def test_the_module_never_fetches() -> None:
    import inspect

    source = inspect.getsource(opi)
    for client_name in ("httpx", "requests", "aiohttp", "urlopen", "urllib.request"):
        assert client_name not in source


# ── the decision ───────────────────────────────────────────────────────────────────────────────


def test_decide() -> None:
    assert opi.decide({}).status == "unresolved"
    assert opi.decide({"cp:a": None}).status == "unresolved"
    assert opi.decide({"cp:a": SIG_A}) == opi.SubjectOutcome("resolved", SIG_A, 1)
    assert opi.decide({"cp:a": SIG_A, "cp:b": SIG_B}).status == "ambiguous"
    assert opi.decide({"cp:a": SIG_A, "cp:b": None}).status == "ambiguous"
    assert opi.decide({"cp:a": SIG_A}, overflow=True).status == "ambiguous"
    assert opi.decide({}, overflow=True).status == "unresolved"


# ── switch off: byte for byte ──────────────────────────────────────────────────────────────────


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
    assert body["input"] == {"product_id": SIG_B}
    assert core_spy[0].product.product_id == SIG_B


# ── GTIN: resolved / ambiguous / unresolved ────────────────────────────────────────────────────


@pytest.mark.parametrize("asked", [EAN13, "0" + EAN13])
@pytest.mark.parametrize("stored_on", ["product", "sku_raw", "sku_14"])
def test_gtin_resolves_to_the_one_stored_product(switch_on, core_spy, store, client, asked, stored_on) -> None:
    products = [_product("k1", SIG_A, gtin=("0" + EAN13) if stored_on == "product" else None)]
    skus = []
    if stored_on != "product":
        skus = [{"product_key": "k1", "barcode": EAN13 if stored_on == "sku_raw" else "0" + EAN13}]
    fake = store(products=products, skus=skus)
    body = _invoke(client, {"product": {}, "gtin": asked})
    assert body["subject_resolution"] == {"by": "gtin", "status": "resolved"}
    assert "partner_anchor" not in body
    assert core_spy[-1].product.product_id == SIG_A
    assert body["offers"] == [{"offer_id": f"of_{SIG_A}"}]
    spellings = {val for key, val in fake.values[0].items() if key.startswith("b")}
    assert spellings == {"0" + EAN13, EAN13}


def test_gtin_resolved_is_the_product_id_answer_exactly(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    by_gtin = _invoke(client, {"product": {}, "gtin": EAN13, "market": "US", "limit": 4})
    by_id = _invoke(client, {"product": {"product_id": SIG_A}, "market": "US", "limit": 4})
    assert by_gtin.pop("subject_resolution") == {"by": "gtin", "status": "resolved"}
    assert by_id.pop("subject_resolution") == {"by": "product_id", "status": "resolved"}
    assert by_gtin == by_id
    a, b = core_spy
    assert a.model_dump(exclude={"gtin"}) == b.model_dump(exclude={"gtin"})


def test_gtin_resolved_through_the_real_offers_resolve_equals_the_product_id_call(switch_on, store, client) -> None:
    store(products=[_product("k1", SIG_A, gtin="0" + EAN13)])
    by_gtin = _invoke(client, {"product": {}, "gtin": EAN13, "limit": 4})
    by_id = _invoke(client, {"product": {"product_id": SIG_A}, "limit": 4})
    by_gtin.pop("subject_resolution")
    by_id.pop("subject_resolution")
    assert _strip_clock(by_gtin) == _strip_clock(by_id)
    assert by_gtin["input"]["product_id"] == SIG_A


def test_gtin_on_two_listings_is_ambiguous_and_serves_no_offer(switch_on, core_spy, store, client) -> None:
    store(
        products=[_product("k1", SIG_A, gtin="0" + EAN13), _product("k2", SIG_B, merchant="merch_two")],
        skus=[{"product_key": "k2", "barcode": EAN13}],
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


@pytest.mark.parametrize(
    "products, skus",
    [
        ([], []),
        ([_product("k1", SIG_A, gtin="0" + EAN8)], []),                      # another barcode
        ([_product("k1", SIG_A, gtin="0" + EAN13, suppression_reason="x")], []),  # suppressed
        ([_product("k1", None, gtin="0" + EAN13)], []),                      # one listing, no product id
        ([_product("k1", SIG_A)], [{"product_key": "k1", "barcode": EAN13, "suppression_reason": "x"}]),
    ],
)
def test_gtin_with_no_servable_match_is_unresolved(switch_on, core_spy, store, client, products, skus) -> None:
    store(products=products, skus=skus)
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "unresolved"}
    assert body["offers"] == [] and body["metadata"]["reason"] == "subject_unresolved"
    assert body["partner_anchor"] == {"gtin": EAN13}
    assert core_spy == []


def test_a_failed_lookup_resolves_nothing(switch_on, core_spy, client, monkeypatch) -> None:
    import routes.agent_shop_gateway as gateway

    async def boom(query, values=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(gateway.database, "fetch_all", boom)
    body = _invoke(client, {"product": {}, "gtin": EAN13})
    assert body["subject_resolution"] == {"by": "gtin", "status": "unresolved"}
    assert core_spy == []


# ── product_url: resolved / ambiguous / unresolved ─────────────────────────────────────────────

URL = "https://shop.invalid/products/serum"


@pytest.mark.parametrize(
    "asked",
    [URL, "https://www.SHOP.invalid/products/serum/", URL + "?utm_source=partner#top"],
)
def test_url_resolves_to_the_one_catalog_listing(switch_on, core_spy, store, client, asked) -> None:
    store(products=[_product("k1", SIG_A, url="https://www.shop.invalid/products/serum/?ref=feed")])
    body = _invoke(client, {"product": {}, "product_url": asked})
    assert body["subject_resolution"] == {"by": "product_url", "status": "resolved"}
    assert core_spy[-1].product.product_id == SIG_A


def test_url_matches_exactly_not_by_containment(switch_on, core_spy, store, client) -> None:
    # Each row CONTAINS the asked host+path (the prefilter returns it) and is another product.
    store(
        products=[
            _product("k1", SIG_A, url=URL + "-mini"),
            _product("k2", SIG_B, url=URL + "/refill"),
            _product("k3", "sig_" + "c" * 32, url="https://other.invalid/r?to=shop.invalid/products/serum"),
        ],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL + "-set", "destination_url": URL + "-set"}],
    )
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"] == {"by": "product_url", "status": "unresolved"}
    assert core_spy == []


def test_url_variant_parameter_is_part_of_the_product(switch_on, core_spy, store, client) -> None:
    store(products=[
        _product("k1", SIG_A, url=URL + "?variant=1"),
        _product("k2", SIG_B, url=URL + "?variant=2"),
    ])
    body = _invoke(client, {"product": {}, "product_url": URL + "?variant=2&utm_source=x"})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == SIG_B


def test_url_on_two_listings_is_ambiguous(switch_on, core_spy, store, client) -> None:
    store(products=[_product("k1", SIG_A, url=URL), _product("k2", SIG_B, merchant="merch_two", url=URL + "/")])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"] == {"by": "product_url", "status": "ambiguous"}
    assert body["offers"] == [] and body["partner_anchor"] == {"product_url": URL}
    assert core_spy == []


def test_url_on_a_mirrored_seed_is_its_listing(switch_on, core_spy, store, client) -> None:
    store(
        products=[_product("prod::external_seed::external_seed::ext_1", SIG_A, url=URL, source_ref="s1")],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL, "destination_url": URL + "?aff=1"}],
    )
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"] == {"by": "product_url", "status": "resolved"}
    assert core_spy[-1].product.product_id == SIG_A


def test_url_on_an_unmirrored_seed_is_its_external_product_id(switch_on, core_spy, store, client) -> None:
    store(seeds=[{"id": "s1", "external_product_id": "ext_" + "1" * 24, "canonical_url": None, "destination_url": URL}])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "resolved"
    assert core_spy[-1].product.product_id == "ext_" + "1" * 24


def test_url_on_two_seeds_is_ambiguous(switch_on, core_spy, store, client) -> None:
    store(seeds=[
        {"id": "s1", "external_product_id": "ext_1", "canonical_url": URL, "destination_url": URL},
        {"id": "s2", "external_product_id": "ext_2", "canonical_url": URL + "#x", "destination_url": URL},
    ])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "ambiguous"
    assert core_spy == []


def test_url_under_a_merchant_scope_ignores_an_unmirrored_seed(switch_on, core_spy, store, client) -> None:
    store(seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL, "destination_url": URL}])
    body = _invoke(client, {"product": {"merchant_id": "merch_one"}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"


def test_inactive_seed_and_suppressed_listing_do_not_count(switch_on, core_spy, store, client) -> None:
    store(
        products=[_product("k1", SIG_A, url=URL, suppression_reason="x")],
        seeds=[{"id": "s1", "external_product_id": "ext_1", "canonical_url": URL, "destination_url": URL, "status": "paused"}],
    )
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"


def test_a_prefilter_at_its_cap_never_resolves(switch_on, core_spy, store, client) -> None:
    filler = [_product(f"k{i:03d}", f"sig_{i:032d}", url=f"{URL}-v{i}") for i in range(opi.URL_PREFILTER_CAP)]
    store(products=[*filler, _product("zz", SIG_A, url=URL)])
    body = _invoke(client, {"product": {}, "product_url": URL})
    assert body["subject_resolution"]["status"] == "unresolved"
    store(products=[_product("aa", SIG_A, url=URL), *filler])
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
    body = _invoke(client, {"product": {"title": "Serum"}, "gtin": f" {EAN13} ", "product_url": URL + "?utm=1#a"})
    assert body["partner_anchor"] == {"gtin": EAN13, "product_url": URL, "product": {"title": "Serum"}}


def test_nothing_named_keeps_the_missing_product_ref_answer(switch_on, store, client) -> None:
    store()
    body = _invoke(client, {"product": {}, "gtin": "  ", "product_url": "", "product_brand": None})
    assert body["status"] == "error" and body["error"]["code"] == "MISSING_PRODUCT_REF"
    assert body["subject_resolution"] == {"by": "none", "status": "unresolved"}
    assert body["partner_anchor"] == {}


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


def test_a_bad_market_is_refused_first_as_today(switch_on, core_spy, store, client) -> None:
    fake = store()
    body = _invoke(client, {"product": {}, "gtin": "bad", "market": "USA"})
    assert body["error"]["reason"] == "market_invalid" and "subject_resolution" not in body
    assert fake.queries == [] and core_spy == []


def test_the_vocabulary() -> None:
    assert set(opi.BY_VALUES) == {"product_id", "product_group_id", "gtin", "product_url", "product", "none"}
    assert set(opi.STATUS_VALUES) == {"resolved", "ambiguous", "unresolved"}
