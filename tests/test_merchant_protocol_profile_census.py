"""jobs/merchant_protocol_profile_census: a read-only census of /.well-known/ucp and /.well-known/acp.json.

Every test drives the job's own entry point (`main`) or `run` with an injected httpx transport, an
injected resolver, and an injected clock and sleep. No socket is opened and no name is resolved.
The example documents are the specifications' own (tests/fixtures/merchant_protocol_profile).
"""

from __future__ import annotations

import asyncio
import copy
import json
import socket
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

from jobs import merchant_protocol_profile_census as census
from services import agent_card_issuance, crawl_identity

FIXTURES = Path(__file__).parent / "fixtures" / "merchant_protocol_profile"
MARKER = "LEAKMARKER"


def _fixture(name: str) -> Dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


UCP_0825 = _fixture("ucp_business_profile_2026_08_25.json")
UCP_EMPTY = _fixture("ucp_supported_versions_profile.json")
HANDLER_NT = _fixture("ucp_payment_handler_network_token_2026_08_25.json")
ACP_FULL = _fixture("acp_discovery_full.json")
ACP_MIN = _fixture("acp_discovery_minimal.json")


class _Body(httpx.AsyncByteStream):
    """An unread body, as a real server's is: httpx reads a Response built from `content=` at once."""

    def __init__(self, data: bytes, chunk: int = 8192) -> None:
        self.data, self.chunk, self.chunks = data, chunk, 0

    async def __aiter__(self):
        for start in range(0, len(self.data), self.chunk):
            self.chunks += 1
            yield self.data[start:start + self.chunk]


def _raw(status: int, body: bytes = b"", **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    """A route: builds a fresh, unread response for each request."""
    fixed = {k.replace("_", "-"): v for k, v in headers.items()}
    return lambda request: httpx.Response(status, stream=_Body(body), headers=fixed)


def _json(doc: Any, status: int = 200, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return _raw(status, json.dumps(doc).encode(), content_type="application/json", **headers)


def _redirect(location: str, status: int = 301, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return _raw(status, b"", location=location, **headers)


class Net:
    """The fake network: a route table keyed by (host, path), a request log and a resolver log."""

    def __init__(self, routes: Optional[Dict[Any, Any]] = None, private: Optional[set] = None) -> None:
        self.routes = routes or {}
        self.private = private or set()
        self.requests: List[httpx.Request] = []
        self.resolved: List[str] = []
        self.now = 1000.0
        self.sleeps: List[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get((request.url.host, request.url.path), _raw(404))
        if isinstance(answer, BaseException):
            raise answer
        return answer(request)

    def resolver(self, host: str) -> bool:
        self.resolved.append(host)
        return host not in self.private

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def seams(self, **extra: Any) -> Dict[str, Any]:
        return {
            "transport": httpx.MockTransport(self.handler), "resolver": self.resolver,
            "clock": self.clock, "sleep": self.sleep, **extra,
        }  # fmt: skip

    def urls(self) -> List[str]:
        return [str(r.url) for r in self.requests]

    def paths(self, host: str) -> List[str]:
        return [r.url.path for r in self.requests if r.url.host == host]


class Run:
    def __init__(self, code: int, lines: List[str]) -> None:
        self.code = code
        self.lines = lines
        self.rows = [json.loads(x[len(census.ROW_PREFIX):]) for x in lines if x.startswith(census.ROW_PREFIX)]
        sums = [json.loads(x[len(census.SUM_PREFIX):]) for x in lines if x.startswith(census.SUM_PREFIX)]
        self.summary = sums[0] if sums else None

    def row(self, domain: Optional[str]) -> Dict[str, Any]:
        (found,) = [r for r in self.rows if r["d"] == domain]
        return found


def _run(monkeypatch, net: Net, argv: List[str], flag: Optional[str] = "on", **extra: Any) -> Run:
    if flag is None:
        monkeypatch.delenv(census.FLAG, raising=False)
    else:
        monkeypatch.setenv(census.FLAG, flag)
    lines: List[str] = []
    code = census.main(argv, out=lines.append, **net.seams(**extra))
    return Run(code, lines)


def _census(monkeypatch, routes: Dict[Any, Any], domains: str = "shop-a.example", **kw: Any):
    net = Net(routes, private=kw.pop("private", None))
    return net, _run(monkeypatch, net, ["--domains", domains], **kw)


U, A, R = census.UCP_PATH, census.ACP_PATH, census.ROBOTS_PATH
SUMMARY_ZERO = {
    "domains": 0, "ucp_ok": 0, "with_checkout": 0, "with_order": 0, "with_discount": 0,
    "handlers_accepting_network_token": 0, "acp_ok": 0, "errors": 0,
    "robots_ok": 0, "robots_absent": 0, "robots_disallowed": 0, "robots_unavailable": 0, "deadline": 0,
}  # fmt: skip


def _robots(text: str, **headers: str):
    return _raw(200, text.encode(), content_type="text/plain", **headers)


class _FakeDirectoryDb:
    """Stands in for the process database's three calls the directory read makes (the repo's
    pattern: patch the methods of the real `db.database.database` object)."""

    def __init__(self, monkeypatch, tierb: List[Any], purchasability: List[Any], fail: Optional[str] = None) -> None:
        from db.database import database

        self.calls: List[str] = []
        self.rows = {"tierb_cart_link_eligibility": [{"shop_domain": v} for v in tierb],
                     "merchant_purchasability": [{"merchant_domain": v} for v in purchasability]}
        self.fail = fail
        # Another test file in the same process may have left the shared object connected; the
        # directory read connects only when nothing has, so pin the state it starts from.
        monkeypatch.setattr(database, "is_connected", False)
        monkeypatch.setattr(database, "connect", self.connect)
        monkeypatch.setattr(database, "disconnect", self.disconnect)
        monkeypatch.setattr(database, "fetch_all", self.fetch_all)
        for write in ("execute", "execute_many", "fetch_one", "fetch_val", "iterate", "transaction"):
            monkeypatch.setattr(database, write, self._never)

    def _never(self, *a: Any, **k: Any) -> None:
        raise AssertionError("the census made a database call other than its two reads")

    async def connect(self) -> None:
        self.calls.append("connect")
        if self.fail == "connect":
            raise OSError("no database")

    async def disconnect(self) -> None:
        self.calls.append("disconnect")

    async def fetch_all(self, query: Any, values: Any = None) -> List[Dict[str, Any]]:
        assert values is None
        self.calls.append(" ".join(str(query).split()))
        if self.fail == "read":
            raise RuntimeError(f"relation missing {MARKER}")
        (table,) = [t for t in self.rows if t in str(query)]
        return self.rows[table]


# ── the dial ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "0", "off", "false", "no", "maybe"],
                         ids=["unset", "empty", "zero", "off", "false", "no", "unknown-word"])
def test_flag_off_prints_one_line_and_touches_nothing(monkeypatch, tmp_path, value):
    def _no_dns(*a, **k):
        raise AssertionError("a name was resolved with the flag off")

    def _no_open(*a, **k):
        raise AssertionError("a file was opened with the flag off")

    db = _FakeDirectoryDb(monkeypatch, [], [])
    monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
    monkeypatch.setattr("builtins.open", _no_open)
    net = Net({("shop-a.example", U): _json(UCP_0825)})
    assert _run(monkeypatch, net, ["--from-directory"], flag=value).lines == [census.DISABLED_LINE]
    assert db.calls == []
    # Arguments that would be refused, or read a file, with the flag on: none of it is looked at.
    got = _run(monkeypatch, net, ["--domains", "shop-a.example", "--domains-file", str(tmp_path / "x"), "--bogus"],
               flag=value)
    assert got.code == 0
    assert got.lines == [census.DISABLED_LINE]
    assert net.requests == [] and net.resolved == [] and net.sleeps == []


def test_flag_default_is_off(monkeypatch):
    monkeypatch.delenv(census.FLAG, raising=False)
    assert census.FLAG == "MERCHANT_PROTOCOL_PROFILE_SWEEP_ENABLED"
    assert census.is_enabled() is False
    for on in ("1", "true", "on", "yes", " ON "):
        monkeypatch.setenv(census.FLAG, on)
        assert census.is_enabled() is True


# ── the two example documents ────────────────────────────────────────────────────────────────


def test_the_specs_example_documents_become_the_expected_row(monkeypatch):
    net, got = _census(monkeypatch, {("shop-a.example", U): _json(UCP_0825), ("shop-a.example", A): _json(ACP_FULL)})
    assert got.code == 0
    assert got.rows == [{
        "d": "shop-a.example",
        "robots": "absent",
        "ucp": 200,
        "ver": "2026-08-25",
        "supported": [],
        "svc": [
            {"name": "dev.ucp.shopping", "transport": "rest"},
            {"name": "dev.ucp.shopping", "transport": "mcp"},
            {"name": "dev.ucp.shopping", "transport": "a2a"},
            {"name": "dev.ucp.shopping", "transport": "embedded"},
        ],
        "cap": [
            "dev.ucp.shopping.checkout",
            "dev.ucp.shopping.fulfillment",
            "dev.ucp.shopping.discount",
            "dev.ucp.common.identity_linking",
        ],
        "ph": {"processor_tokenizer": ["card"]},
        "keys": 2,
        "acp": 200,
        "acp_ver": "2026-01-30",
        "acp_cap": ["checkout", "orders", "delegate_payment", "carts", "discount", "fulfillment"],
        "err": None,
    }]
    assert got.summary == {**SUMMARY_ZERO, "domains": 1, "ucp_ok": 1, "with_checkout": 1, "with_discount": 1,
                           "acp_ok": 1, "robots_absent": 1}
    assert got.lines[-1] == census.DONE_LINE
    assert net.urls() == ["https://shop-a.example/robots.txt", "https://shop-a.example/.well-known/ucp",
                          "https://shop-a.example/.well-known/acp.json"]


def test_row_keys_and_their_order_are_the_documented_ones(monkeypatch):
    _, got = _census(monkeypatch, {})
    (line,) = [x for x in got.lines if x.startswith(census.ROW_PREFIX)]
    assert list(json.loads(line[len(census.ROW_PREFIX):])) == [
        "d", "robots", "ucp", "ver", "supported", "svc", "cap", "ph", "keys", "acp", "acp_ver", "acp_cap", "err"]
    assert list(got.summary) == ["domains", "ucp_ok", "with_checkout", "with_order", "with_discount",
                                 "handlers_accepting_network_token", "acp_ok", "errors",
                                 "robots_ok", "robots_absent", "robots_disallowed", "robots_unavailable", "deadline"]
    assert " " not in line[len(census.ROW_PREFIX):]  # compact JSON


def test_minimal_acp_document_and_no_ucp_profile(monkeypatch):
    _, got = _census(monkeypatch, {("shop-a.example", A): _json(ACP_MIN)})
    row = got.row("shop-a.example")
    assert (row["ucp"], row["ver"], row["acp"], row["acp_ver"], row["acp_cap"]) == (
        404, None, 200, "2025-09-29", ["checkout"])
    assert row["err"] is None  # a merchant that publishes nothing is not an error
    assert (got.summary["ucp_ok"], got.summary["acp_ok"], got.summary["errors"]) == (0, 1, 0)


def test_network_token_handler_is_read_and_counted(monkeypatch):
    profile = copy.deepcopy(UCP_0825)
    profile["ucp"]["payment_handlers"]["com.example.second"] = [HANDLER_NT]
    profile["ucp"]["capabilities"]["dev.ucp.shopping.order"] = [{"version": "2026-08-25"}]
    _, got = _census(monkeypatch, {("shop-a.example", U): _json(profile), ("shop-b.example", U): _json(UCP_0825)},
                     domains="shop-a.example,shop-b.example")
    assert got.row("shop-a.example")["ph"] == {
        "processor_tokenizer": ["card"],
        "processor_tokenizer_1234": ["card", "pan", "network_token"],
    }
    assert got.summary["handlers_accepting_network_token"] == 1
    assert (got.summary["with_order"], got.summary["with_checkout"], got.summary["domains"]) == (1, 2, 2)


def test_handler_without_declared_instruments_maps_to_an_empty_list():
    facts = census.parse_ucp_profile({"ucp": {"version": "2026-08-25", "payment_handlers": {
        "com.example.pay": [{"id": "h1"}], "com.example.nameless": [{"config": {"k": MARKER}}]}}})
    assert facts["ph"] == {"h1": [], "com.example.nameless": []}


def test_empty_registries_and_a_version_this_job_has_never_seen(monkeypatch):
    _, got = _census(monkeypatch, {("shop-a.example", U): _json(UCP_EMPTY)})
    row = got.row("shop-a.example")
    assert row == {**census.empty_row("shop-a.example"), "robots": "absent", "ucp": 200, "ver": "2026-01-23",
                   "supported": ["2026-01-11"], "acp": 404}
    assert got.summary["ucp_ok"] == 1 and got.summary["with_checkout"] == 0


def test_the_2026_04_08_shape_is_read_too():
    # The differences the gateway's parser documents for 2026-04-08: signing keys in `signing_keys`
    # beside `ucp`, and `supported_versions` as a plain list.
    profile = copy.deepcopy(UCP_0825)
    profile["signing_keys"] = profile.pop("keys")
    profile["ucp"]["version"] = "2026-04-08"
    profile["ucp"]["supported_versions"] = ["2026-01-23", "2026-04-08", "nonsense", 7]
    facts = census.parse_ucp_profile(json.dumps(profile))
    assert (facts["ok"], facts["ver"], facts["supported"], facts["keys"]) == (True, "2026-04-08", ["2026-01-23"], 2)
    assert "dev.ucp.shopping.checkout" in facts["cap"]
    flat = {"ucp_version": "2026-04-08", "capabilities": ["dev.ucp.shopping.checkout", {"name": "dev.ucp.shopping.order"}],
            "services": [{"name": "dev.ucp.shopping", "transport": "MCP"}],
            "payment_handlers": [{"name": "com.example.pay", "id": "h1", "available_instruments": [{"type": "card"}]}]}
    facts = census.parse_ucp_profile(flat)
    assert facts["cap"] == ["dev.ucp.shopping.checkout", "dev.ucp.shopping.order"]
    assert facts["svc"] == [{"name": "dev.ucp.shopping", "transport": "mcp"}] and facts["ph"] == {"h1": ["card"]}


def test_a_capability_mapped_to_null_or_false_is_not_advertised():
    facts = census.parse_ucp_profile({"ucp": {"version": "2026-08-25", "capabilities": {
        "dev.ucp.shopping.checkout": None, "dev.ucp.shopping.order": False, "dev.ucp.shopping.discount": [],
        "dev.ucp.shopping.fulfillment": [{}], "dev.ucp.common.identity_linking": {}}}})
    assert facts["cap"] == ["dev.ucp.shopping.fulfillment", "dev.ucp.common.identity_linking"]


@pytest.mark.parametrize("doc, reason", [
    ({"ucp": {"version": "v9"}}, "version_invalid"),
    ({"ucp": {"version": "2026-08-25T00:00"}}, "version_invalid"),
    ({"ucp": {}}, "version_missing"),
    ({"ucp": {"version": 20260825}}, "version_missing"),
    ([1, 2], "not_an_object"),
    ("{not json", "not_json"),
    (b"\xff\xfe\x00", "not_json"),
    ("[" * 100_000, "not_json"),
    ("9" * 10_000, "not_json"),
    (" " * (census.MAX_BODY_BYTES + 1), "too_large"),
    (None, "not_an_object"),
], ids=["version-word", "version-timestamp", "version-absent", "version-number", "array", "broken-json",
        "bad-bytes", "deep-nesting", "huge-integer", "oversize-text", "none"])
def test_unreadable_ucp_documents_yield_a_reason(doc, reason):
    assert census.parse_ucp_profile(doc) == {"ok": False, "reason": reason}


NASTY = [
    None, 0, 1.5, True, "", "x", b"", [], {}, {"ucp": []}, {"ucp": {"version": []}}, {"ucp": {"version": {}}},
    {"ucp": {"version": "2026-08-25", "services": "x", "capabilities": 7, "payment_handlers": [1, None, {"id": {}}],
             "supported_versions": 3}, "keys": {}},
    {"ucp": {"version": "2026-08-25", "services": {"a": [1, None, {"transport": 5}, {"transport": "x" * 99}], "b": 2},
             "capabilities": [None, 1, {"name": []}, ["x"]],
             "payment_handlers": {"h": [{"id": "ok", "available_instruments": [1, {"type": []}, {"type": "card", "ucp": {
                 "request_constraints": [3, {"properties": {"credential": {"anyOf": [4, {"properties": {"type": {
                     "const": {}, "enum": [None, "network_token", {}]}}}]}}}]}}]}], "i": "str"}},
     "keys": [1, {"kid": 1, "kty": "EC"}, {"kid": "a", "kty": "EC"}]},
    {"ucp": {"version": "2026-08-25", "capabilities": {str(i): 1 for i in range(5000)},
             "services": {"s": [{"transport": "mcp"}] * 5000}}},
    {"protocol": []}, {"protocol": {"version": "2026-04-17"}, "capabilities": {"services": "x", "extensions": [1, {}, []]}},
    {1: 2},
]


@pytest.mark.parametrize("index", range(len(NASTY)), ids=[f"nasty-{i}" for i in range(len(NASTY))])
def test_neither_parser_raises_on_wrong_types(index):
    for parse in (census.parse_ucp_profile, census.parse_acp_discovery):
        facts = parse(NASTY[index])
        assert isinstance(facts, dict) and isinstance(facts["ok"], bool)
        assert facts["ok"] or isinstance(facts["reason"], str)
        json.dumps(facts)


def test_wrong_types_inside_a_readable_profile_are_skipped_not_fatal():
    facts = census.parse_ucp_profile(NASTY[13])
    assert facts["ok"] and facts["svc"] == [] and facts["cap"] == []
    assert facts["ph"] == {"ok": ["card", "network_token"]} and facts["keys"] == 1
    big = census.parse_ucp_profile(NASTY[14])
    assert len(big["cap"]) == 256 and len(big["svc"]) == 256


def test_a_parser_that_breaks_inside_still_returns_a_reason(monkeypatch):
    def _boom(doc):
        raise RuntimeError("boom")

    monkeypatch.setattr(census, "_read_ucp_profile", _boom)
    monkeypatch.setattr(census, "_read_acp_discovery", _boom)
    assert census.parse_ucp_profile({}) == {"ok": False, "reason": "unreadable"}
    assert census.parse_acp_discovery({}) == {"ok": False, "reason": "unreadable"}


@pytest.mark.parametrize("doc, reason", [
    ({"protocol": {"name": "acp"}}, "version_missing"),
    ({"protocol": {"version": "latest"}}, "version_invalid"),
    ("<html>", "not_json"),
    ([], "not_an_object"),
], ids=["no-version", "version-word", "html", "array"])
def test_unreadable_acp_documents_yield_a_reason(doc, reason):
    assert census.parse_acp_discovery(doc) == {"ok": False, "reason": reason}


# ── bodies ───────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("response, ucp, err", [
    (_raw(200, b"<html>shop</html>", content_type="text/html"), "not_json", "ucp_not_json"),
    (_raw(200, b"{broken", content_type="application/json"), 200, "ucp_not_json"),
    (_raw(200, b"[1,2]", content_type="application/json"), 200, "ucp_not_an_object"),
    (_raw(200, b"{}", content_type="application/json"), 200, "ucp_version_missing"),
    (_raw(200, b"x" * 2000, content_type="application/json", content_encoding="gzip"), "encoded_body", "ucp_encoded_body"),
    (_raw(500, b"{}", content_type="application/json"), 500, None),
    (_raw(304), 304, None),
], ids=["html", "broken-json", "json-array", "empty-object", "compressed-anyway", "server-error", "not-modified"])
def test_garbage_bodies_become_codes(monkeypatch, response, ucp, err):
    _, got = _census(monkeypatch, {("shop-a.example", U): response})
    row = got.row("shop-a.example")
    assert (row["ucp"], row["err"], row["ver"]) == (ucp, err, None)
    assert got.summary["ucp_ok"] == 0 and got.summary["errors"] == (1 if err else 0)


def test_json_served_without_a_json_content_type_is_still_read(monkeypatch):
    body = json.dumps(UCP_EMPTY).encode()
    _, got = _census(monkeypatch, {
        ("shop-a.example", U): _raw(200, body, content_type="application/octet-stream")})
    assert got.row("shop-a.example")["ver"] == "2026-01-23"


class _Endless(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.chunks = 0

    async def __aiter__(self):
        while self.chunks < 10_000:
            self.chunks += 1
            yield b"a" * 8192


def test_reading_stops_at_the_size_cap(monkeypatch):
    stream = _Endless()
    _, got = _census(monkeypatch, {
        ("shop-a.example", U): lambda r: httpx.Response(200, stream=stream, headers={"content-type": "application/json"})})
    assert (got.row("shop-a.example")["ucp"], got.row("shop-a.example")["err"]) == ("too_large", "ucp_too_large")
    # 256 KB is 32 chunks of 8 KB: the read stops right after the cap, not at the end of the body.
    assert census.MAX_BODY_BYTES == 256 * 1024
    assert 32 < stream.chunks <= 36


def test_a_body_of_exactly_the_cap_is_read_and_one_byte_more_is_not(monkeypatch):
    pad = census.MAX_BODY_BYTES - len(json.dumps(UCP_EMPTY))
    at_cap = json.dumps(UCP_EMPTY).encode() + b" " * pad
    for body, expect in ((at_cap, 200), (at_cap + b" ", "too_large")):
        _, got = _census(monkeypatch, {("shop-a.example", U): _raw(200, body, content_type="application/json")})
        assert got.row("shop-a.example")["ucp"] == expect
        assert (got.row("shop-a.example")["ver"] == "2026-01-23") is (expect == 200)


def test_a_declared_length_over_the_cap_is_refused_without_reading(monkeypatch):
    stream = _Endless()
    _, got = _census(monkeypatch, {("shop-a.example", U): lambda r: httpx.Response(
        200, stream=stream, headers={"content-type": "application/json", "content-length": str(census.MAX_BODY_BYTES + 1)})})
    assert got.row("shop-a.example")["ucp"] == "too_large" and stream.chunks == 0


# ── the address guard ────────────────────────────────────────────────────────────────────────


def test_the_guards_are_the_card_issuance_ones_not_copies():
    assert census.resolves_only_public is agent_card_issuance.resolves_only_public
    assert census.validate_merchant_domain is agent_card_issuance.validate_merchant_domain


def test_a_host_that_resolves_privately_is_never_requested(monkeypatch):
    net, got = _census(monkeypatch, {("shop-b.example", U): _json(UCP_EMPTY)},
                       domains="shop-a.example,shop-b.example", private={"shop-a.example"})
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"], row["err"]) == (
        "unavailable", "robots_unavailable", "robots_unavailable", "robots_not_public")
    assert all(r.url.host == "shop-b.example" for r in net.requests) and len(net.requests) == 3
    assert got.row("shop-b.example")["ver"] == "2026-01-23"
    # asked before EVERY request: robots, then once per path
    assert net.resolved == ["shop-a.example", "shop-b.example", "shop-b.example", "shop-b.example"]


def test_the_address_is_checked_again_before_each_well_known_request(monkeypatch):
    net = Net({("shop-a.example", U): _json(UCP_0825), ("shop-a.example", A): _json(ACP_FULL)})
    answers = iter([True, False, False])  # public for robots.txt, then it starts resolving inside

    def _rebinding(host):
        net.resolved.append(host)
        return next(answers)

    got = _run(monkeypatch, net, ["--domains", "shop-a.example"], resolver=_rebinding)
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"], row["err"]) == ("absent", "not_public", "not_public", "ucp_not_public")
    assert net.urls() == ["https://shop-a.example/robots.txt"] and len(net.resolved) == 3


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1", "192.168.1.9"],
                         ids=["rfc1918-10", "loopback", "link-local-metadata", "v6-loopback", "rfc1918-192"])
def test_without_an_injected_resolver_the_real_guard_decides(monkeypatch, address):
    asked: List[str] = []

    def _fake_getaddrinfo(host, port, *a, **k):
        asked.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setenv(census.FLAG, "on")
    net = Net({("shop-a.example", U): _json(UCP_0825)})
    seams = net.seams()
    del seams["resolver"]
    lines: List[str] = []
    assert census.main(["--domains", "shop-a.example"], out=lines.append, **seams) == 0
    got = Run(0, lines)
    row = got.row("shop-a.example")
    assert (row["ucp"], row["err"]) == ("robots_unavailable", "robots_not_public") and net.requests == []
    assert asked == ["shop-a.example"] * 2  # the guard's lookup, then one more to name the refusal


def test_a_resolver_that_raises_or_hangs_costs_one_row(monkeypatch):
    def _raises(host):
        raise OSError("resolver down")

    net = Net({})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example"], resolver=_raises)
    assert got.row("shop-a.example")["err"] == "robots_fetch_failed" and net.requests == []
    assert got.lines[-1] == census.DONE_LINE


@pytest.mark.parametrize("host", ["203.0.113.7", "shop-a.internal", "localhost", "shop-a.example:8443", "Shop-A.example"],
                         ids=["ip-literal", "internal-suffix", "localhost", "port", "not-normalized"])
def test_the_fetcher_itself_refuses_a_host_that_is_not_a_bare_public_name(host):
    net = Net({})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(net.handler)) as client:
            pacer = census.Pacer(clock=net.clock, sleep=net.sleep)
            return await census.fetch_well_known(client, host, census.UCP_PATH, resolver=net.resolver, pacer=pacer)

    assert asyncio.run(go()) == census.Fetched("invalid_domain", None, None)
    assert net.requests == [] and net.resolved == []


# ── redirects ────────────────────────────────────────────────────────────────────────────────


def test_one_hop_to_the_www_sibling_is_followed(monkeypatch):
    net, got = _census(monkeypatch, {
        ("shop-a.example", U): _redirect("https://www.shop-a.example/.well-known/ucp?utm=1#frag",
                                         set_cookie=f"sid={MARKER}; Path=/"),
        ("www.shop-a.example", U): _json(UCP_EMPTY),
    })
    assert got.row("shop-a.example")["ver"] == "2026-01-23" and got.row("shop-a.example")["err"] is None
    assert net.urls() == ["https://shop-a.example/robots.txt", "https://shop-a.example/.well-known/ucp",
                          "https://www.shop-a.example/.well-known/ucp", "https://shop-a.example/.well-known/acp.json"]
    # the target is guarded too
    assert net.resolved == ["shop-a.example", "shop-a.example", "www.shop-a.example", "shop-a.example"]
    assert all("cookie" not in r.headers for r in net.requests)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308], ids=lambda s: f"status-{s}")
def test_every_redirect_status_is_handled_the_same_way(monkeypatch, status):
    net, got = _census(monkeypatch, {
        ("shop-a.example", U): _redirect("https://www.shop-a.example/.well-known/ucp", status),
        ("www.shop-a.example", U): _json(UCP_EMPTY)})
    assert got.row("shop-a.example")["ucp"] == 200
    net, got = _census(monkeypatch, {("shop-a.example", U): _redirect("https://other.example/.well-known/ucp", status)})
    assert got.row("shop-a.example")["ucp"] == "redirect_refused" and len(net.requests) == 3


def test_a_second_redirect_is_refused(monkeypatch):
    net, got = _census(monkeypatch, {
        ("shop-a.example", U): _redirect("https://www.shop-a.example/.well-known/ucp"),
        ("www.shop-a.example", U): _redirect("https://shop-a.example/.well-known/ucp"),
    })
    row = got.row("shop-a.example")
    assert (row["ucp"], row["err"]) == ("redirect_refused", "ucp_redirect_refused")
    assert [u for u in net.urls() if u.endswith("/ucp")] == [
        "https://shop-a.example/.well-known/ucp", "https://www.shop-a.example/.well-known/ucp"]


@pytest.mark.parametrize("location", [
    "https://shop-b.example/.well-known/ucp",
    "https://www.shop-b.example/.well-known/ucp",
    "https://shop-a.example.attacker.example/.well-known/ucp",
    "http://www.shop-a.example/.well-known/ucp",
    "https://www.shop-a.example:8443/.well-known/ucp",
    "https://www.shop-a.example/api/ucp/mcp",
    "https://www.shop-a.example/",
    "https://cdn.shop-a.example/.well-known/ucp",
    "https://203.0.113.7/.well-known/ucp",
    "//www.shop-a.example/.well-known/ucp",
    "/.well-known/acp.json",
    "",
], ids=["other-domain", "other-domain-www", "lookalike-suffix", "http-downgrade", "own-port", "other-path", "root",
        "other-subdomain", "ip-literal", "scheme-relative", "relative-other-path", "no-location"])
def test_any_other_redirect_is_refused_and_not_requested(monkeypatch, location):
    net, got = _census(monkeypatch, {("shop-a.example", U): _redirect(location)})
    row = got.row("shop-a.example")
    assert (row["ucp"], row["err"]) == ("redirect_refused", "ucp_redirect_refused")
    assert net.urls() == ["https://shop-a.example/robots.txt", "https://shop-a.example/.well-known/ucp",
                          "https://shop-a.example/.well-known/acp.json"]
    assert got.lines[-1] == census.DONE_LINE and MARKER not in "".join(got.lines)


def test_a_sibling_that_resolves_privately_is_not_requested(monkeypatch):
    net, got = _census(monkeypatch, {("shop-a.example", U): _redirect("https://www.shop-a.example/.well-known/ucp")},
                       private={"www.shop-a.example"})
    assert got.row("shop-a.example")["ucp"] == "not_public"
    assert all(r.url.host == "shop-a.example" for r in net.requests)


# ── input ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, expected", [
    ("shop-a.example", "shop-a.example"),
    ("  Shop-A.Example ", "shop-a.example"),
    ("www.shop-a.example", "shop-a.example"),
    ("WWW.shop-a.co.example", "shop-a.co.example"),
    ("https://shop-a.example", None),
    ("http://shop-a.example", None),
    ("//shop-a.example", None),
    ("shop-a.example/", None),
    ("shop-a.example/.well-known/ucp", None),
    ("shop-a.example:443", None),
    ("user@shop-a.example", None),
    ("user:pw@shop-a.example", None),
    ("shop-a.example?x=1", None),
    ("shop-a.example#x", None),
    ("203.0.113.7", None),
    ("127.1", None),
    ("0x7f.0.0.1", None),
    ("[2001:db8::1]", None),
    ("2001:db8::1", None),
    ("localhost", None),
    ("shop-a", None),
    ("shop-a.internal", None),
    ("shop-a.local", None),
    ("shop a.example", None),
    ("shop-a.example\nshop-b.example", None),
    ("shop%2da.example", None),
    ("-shop.example", None),
    ("www.", None),
    ("", None),
    (None, None),
    (7, None),
], ids=["bare", "case-and-space", "www", "www-upper", "https", "http", "scheme-relative", "trailing-slash", "path",
        "port", "userinfo", "userinfo-password", "query", "fragment", "ipv4", "short-ipv4", "hex-ipv4",
        "ipv6-bracket", "ipv6", "localhost", "single-label", "internal", "local", "inner-space", "newline",
        "percent", "leading-dash", "only-www", "empty", "none", "number"])
def test_domain_normalization_and_rejects(raw, expected):
    assert census.normalize_domain(raw) == expected


def test_a_refused_entry_gets_a_row_without_echoing_it_and_the_run_goes_on(monkeypatch):
    net, got = _census(monkeypatch, {("shop-b.example", U): _json(UCP_EMPTY)},
                       domains=f"https://user:{MARKER}@shop-a.example/x,shop-b.example")
    assert got.rows[0] == {**census.empty_row(None), "err": "invalid_domain"}
    assert got.row("shop-b.example")["ver"] == "2026-01-23"
    assert MARKER not in "".join(got.lines) and all(r.url.host == "shop-b.example" for r in net.requests)
    assert (got.summary["domains"], got.summary["errors"]) == (2, 1)


def test_domains_come_from_the_argument_and_the_file_without_duplicates(monkeypatch, tmp_path):
    path = tmp_path / "domains.txt"
    path.write_text("# a comment\n\nshop-b.example\nwww.shop-a.example\r\n  shop-c.example  \n", encoding="utf-8")
    net = Net({})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example, shop-b.example,", "--domains-file", str(path)])
    assert [r["d"] for r in got.rows] == ["shop-a.example", "shop-b.example", "shop-c.example"]
    assert len(net.requests) == 9


@pytest.mark.parametrize("argv, line", [
    ([], "UCPPROF_REFUSED no_domains"),
    (["--domains", " , "], "UCPPROF_REFUSED no_domains"),
    (["--domains-file", "/nonexistent/census/domains.txt"], "UCPPROF_REFUSED domains_file_unreadable"),
], ids=["no-arguments", "blank-list", "missing-file"])
def test_a_run_with_nothing_to_read_is_refused(monkeypatch, argv, line):
    net = Net({})
    got = _run(monkeypatch, net, argv)
    assert (got.code, got.lines) == (census.EXIT_REFUSED, [line])
    assert net.requests == [] and net.resolved == []


def test_more_than_300_domains_is_refused_before_anything_is_read(monkeypatch, tmp_path):
    assert census.MAX_DOMAINS == 300
    path = tmp_path / "domains.txt"
    path.write_text("\n".join(f"shop-{i}.example" for i in range(301)), encoding="utf-8")
    net = Net({})
    got = _run(monkeypatch, net, ["--domains-file", str(path)])
    assert got.code == census.EXIT_REFUSED != 0
    assert got.lines == ["UCPPROF_REFUSED too_many_domains n=301 max=300; nothing was read"]
    assert net.requests == [] and net.resolved == []


def test_exactly_300_domains_run(monkeypatch):
    net = Net({})
    got = _run(monkeypatch, net, ["--domains", ",".join(f"shop-{i}.example" for i in range(300))])
    assert got.code == 0 and len(got.rows) == 300 and got.summary["domains"] == 300
    assert len(net.requests) == 900  # three per domain, never more
    assert len(net.sleeps) == 899 and got.lines[-1] == census.DONE_LINE


# ── requests ─────────────────────────────────────────────────────────────────────────────────


def test_pacing_sleeps_one_second_between_requests(monkeypatch):
    net, got = _census(monkeypatch, {("shop-a.example", U): _redirect("https://www.shop-a.example/.well-known/ucp")},
                       domains="shop-a.example,shop-b.example")
    assert len(net.requests) == 7  # the redirect hop is a request and is paced like any other
    assert net.sleeps == [1.0] * 6
    assert census.MIN_SECONDS_BETWEEN_REQUESTS == 1.0


def test_pacing_counts_time_already_spent(monkeypatch):
    net = Net({})

    def handler(request):
        net.now += 0.4  # the request itself took 0.4 s
        return net.handler(request)

    monkeypatch.setenv(census.FLAG, "on")
    seams = net.seams(transport=httpx.MockTransport(handler))
    census.main(["--domains", "shop-a.example"], out=lambda line: None, **seams)
    assert net.sleeps == [pytest.approx(0.6), pytest.approx(0.6)]
    slow = Net({})

    def slower(request):
        slow.now += 3.0
        return slow.handler(request)

    census.main(["--domains", "shop-a.example"], out=lambda line: None,
                **slow.seams(transport=httpx.MockTransport(slower)))
    assert slow.sleeps == []


def test_every_request_is_a_get_to_one_of_the_two_paths_over_https(monkeypatch):
    net, got = _census(monkeypatch, {
        ("shop-a.example", U): _json(UCP_0825), ("shop-a.example", A): _json(ACP_FULL),
        ("shop-b.example", U): _redirect("https://www.shop-b.example/.well-known/ucp"),
        ("shop-c.example", A): _redirect("https://www.shop-c.example/.well-known/acp.json"),
        ("www.shop-c.example", A): _json(ACP_MIN),
    }, domains="shop-a.example,shop-b.example,shop-c.example")
    assert len(net.requests) == 11
    for request in net.requests:
        assert request.method == "GET"
        assert request.url.scheme == "https" and request.url.port is None
        assert request.url.path in {"/robots.txt", "/.well-known/ucp", "/.well-known/acp.json"}
        assert request.url.query == b"" and request.url.userinfo == b"" and request.content == b""
        assert request.headers["user-agent"] == crawl_identity.DECLARED_USER_AGENT
        assert request.headers["accept"] == ("text/plain" if request.url.path == "/robots.txt" else "application/json")
        assert request.headers["accept-encoding"] == "identity"
        assert not {"cookie", "authorization", "proxy-authorization"} & set(request.headers)
    assert got.row("shop-c.example")["acp_ver"] == "2025-09-29"
    per_domain: Dict[str, int] = {}
    for request in net.requests:
        key = request.url.host.removeprefix("www.")
        per_domain[key] = per_domain.get(key, 0) + 1
    assert per_domain == {"shop-a.example": 3, "shop-b.example": 4, "shop-c.example": 4}


def test_the_only_url_builder_refuses_everything_else():
    assert census.well_known_url("shop-a.example", census.UCP_PATH) == "https://shop-a.example/.well-known/ucp"
    assert census.well_known_url("shop-a.example", census.ACP_PATH) == "https://shop-a.example/.well-known/acp.json"
    assert census.well_known_url("shop-a.example", census.ROBOTS_PATH) == "https://shop-a.example/robots.txt"
    assert (census.UCP_PATH, census.ACP_PATH, census.ROBOTS_PATH) == (
        "/.well-known/ucp", "/.well-known/acp.json", "/robots.txt")
    for path in ("/api/ucp/mcp", "/", "", "/.well-known/ucp?x=1", "/.well-known/ucp/", "/cart.js"):
        with pytest.raises(ValueError):
            census.well_known_url("shop-a.example", path)
    for host in ("shop-a.example/x", "shop-a.example:8443", "u@shop-a.example", "203.0.113.7", "Shop-A.example",
                 "localhost", "", None):
        with pytest.raises(ValueError):
            census.well_known_url(host, census.UCP_PATH)


def test_a_failing_domain_does_not_stop_the_run(monkeypatch):
    def _explodes(request):
        raise RuntimeError(f"boom {MARKER}")

    net, got = _census(monkeypatch, {
        ("shop-a.example", U): httpx.ConnectError(f"refused {MARKER}"),
        ("shop-a.example", A): httpx.ReadTimeout("slow"),
        ("shop-b.example", U): _explodes,
        ("shop-c.example", U): _raw(200, b"\x00\x01", content_type="application/json"),
        ("shop-d.example", U): _json(UCP_0825),
    }, domains="shop-a.example,shop-b.example,shop-c.example,shop-d.example")
    assert got.code == 0
    a, b, c, d = (got.row(f"shop-{x}.example") for x in "abcd")
    assert (a["ucp"], a["acp"], a["err"]) == ("http_error", "timeout", "ucp_http_error")
    assert (b["ucp"], b["acp"], b["err"]) == ("fetch_failed", 404, "ucp_fetch_failed")
    assert (c["ucp"], c["err"]) == (200, "ucp_not_json")
    assert d["ver"] == "2026-08-25" and d["err"] is None
    assert got.summary == {**SUMMARY_ZERO, "domains": 4, "ucp_ok": 1, "with_checkout": 1, "with_discount": 1,
                           "errors": 3, "robots_absent": 4}
    assert got.lines[-1] == census.DONE_LINE and MARKER not in "".join(got.lines)
    assert len(net.requests) == 12  # no retry


def test_a_row_that_cannot_be_built_does_not_stop_the_run(monkeypatch):
    real = census.build_row

    def _build(domain, *rest):
        if domain == "shop-a.example":
            raise RuntimeError("boom")
        return real(domain, *rest)

    monkeypatch.setattr(census, "build_row", _build)
    _, got = _census(monkeypatch, {("shop-b.example", U): _json(UCP_EMPTY)}, domains="shop-a.example,shop-b.example")
    assert got.row("shop-a.example") == {**census.empty_row("shop-a.example"), "err": "row_failed"}
    assert got.row("shop-b.example")["ver"] == "2026-01-23" and got.summary["errors"] == 1


def test_the_five_second_limit_covers_the_whole_request(monkeypatch):
    assert census.REQUEST_TIMEOUT_SECONDS == 5.0

    async def _slow(request):
        if request.url.path != R or request.url.host == "shop-b.example":
            await asyncio.sleep(0.5)
        return _json(UCP_0825)(request) if request.url.path != R else _raw(404)(request)

    net = Net({})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example,shop-b.example"],
               transport=httpx.MockTransport(_slow), timeout=0.02)
    row = got.row("shop-a.example")
    assert (row["ucp"], row["acp"], row["err"]) == ("timeout", "timeout", "ucp_timeout")
    row = got.row("shop-b.example")  # a robots.txt that does not answer in time allows nothing
    assert (row["robots"], row["ucp"], row["err"]) == ("unavailable", "robots_unavailable", "robots_timeout")


# ── output ───────────────────────────────────────────────────────────────────────────────────


def test_output_lines_are_prefixed_and_carry_no_body_text(monkeypatch):
    profile = copy.deepcopy(UCP_0825)
    ucp = profile["ucp"]
    ucp["services"]["dev.ucp.shopping"][0]["endpoint"] = f"https://shop-a.example/ucp?token={MARKER}"
    ucp["services"][f"bad name {MARKER}"] = [{"transport": "mcp"}]
    ucp["services"]["dev.ucp.shopping"].append({"transport": f"mcp {MARKER}"})
    ucp["capabilities"][f"cap/{MARKER}?x=1"] = [{}]
    ucp["payment_handlers"]["com.example.processor_tokenizer"][0]["config"]["merchant_id"] = MARKER
    ucp["payment_handlers"]["com.example.processor_tokenizer"][0]["available_instruments"].append(
        {"type": f"https://x.example/?{MARKER}"})
    ucp["payment_handlers"][f"h {MARKER}"] = [{"id": f"id {MARKER}"}]
    ucp["supported_versions"] = {f"2026-01-23?{MARKER}": f"https://shop-a.example/{MARKER}"}
    profile["keys"][0]["kid"] = MARKER
    profile[MARKER] = MARKER
    acp = copy.deepcopy(ACP_FULL)
    acp["api_base_url"] = f"https://shop-a.example/api?key={MARKER}"
    acp["capabilities"]["services"].append(f"svc {MARKER}")
    acp["capabilities"]["extensions"].append({"name": f"ext?{MARKER}", "spec": f"https://x.example/{MARKER}"})
    _, got = _census(monkeypatch, {("shop-a.example", U): _json(profile, x_secret=MARKER),
                                   ("shop-a.example", A): _json(acp)})
    row = got.row("shop-a.example")
    assert row["err"] is None and row["keys"] == 2 and row["ph"] == {"processor_tokenizer": ["card"]}
    assert [s["name"] for s in row["svc"]] == ["dev.ucp.shopping"] * 4 + [None]
    assert len(got.lines) == 4 and got.lines[0].startswith("UCPPROF_PLAN {")
    assert got.lines[1].startswith("UCPPROF_ROW {") and got.lines[2].startswith("UCPPROF_SUM {")
    assert got.lines[3] == "UCPPROF_DONE"
    text = "\n".join(got.lines)
    for forbidden in (MARKER, "http", "?", "token=", "token_retrieval", "/ucp/v1", "poqkLGiymh", "psp.example", "accounts.example"):
        assert forbidden not in text, forbidden


def test_main_prints_to_stdout_by_default(monkeypatch, capsys):
    monkeypatch.delenv(census.FLAG, raising=False)
    assert census.main([]) == 0
    assert capsys.readouterr().out == census.DISABLED_LINE + "\n"


# ── robots.txt ───────────────────────────────────────────────────────────────────────────────

BOTH = {("shop-a.example", U): _json(UCP_0825), ("shop-a.example", A): _json(ACP_FULL)}


def test_the_robots_token_is_the_product_name_inside_the_declared_user_agent():
    assert census.ROBOTS_TOKEN == "PivotaAgent" == crawl_identity.ROBOTS_PRODUCT_TOKEN
    # the old name still binds: a group written for it was written for this crawler
    assert census.ROBOTS_TOKENS == ("PivotaAgent", "PivotaBot")
    assert f"{census.ROBOTS_TOKEN}/" in census.USER_AGENT and census.USER_AGENT == crawl_identity.DECLARED_USER_AGENT


@pytest.mark.parametrize("text, ucp, acp, asked", [
    ("User-agent: PivotaBot\nDisallow: /.well-known/ucp\n", "robots_disallowed", 200, [R, A]),
    ("User-agent: pivotabot\nDisallow: /.well-known/acp.json\n", 200, "robots_disallowed", [R, U]),
    ("User-agent: PivotaBot\nDisallow: /.well-known/\n", "robots_disallowed", "robots_disallowed", [R]),
    ("User-agent: PivotaBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n", "robots_disallowed", "robots_disallowed", [R]),
    ("User-agent: *\nDisallow: /\n", "robots_disallowed", "robots_disallowed", [R]),
    ("User-agent: *\nDisallow: /.well-known/ucp\n", "robots_disallowed", 200, [R, A]),
    ("\ufeffUser-agent: *\r\nDisallow: /.well-known\r\n", "robots_disallowed", "robots_disallowed", [R]),
    ("User-agent: *\nDisallow: /*.json$\n", 200, "robots_disallowed", [R, U]),
    ("User-agent: *\nDisallow: /.well-known/*\n", "robots_disallowed", "robots_disallowed", [R]),
    ("User-agent: otherbot\nUser-agent: PivotaBot/1.0\nDisallow: /.well-known/ucp$\n", "robots_disallowed", 200, [R, A]),
    ("User-agent: PivotaAgent\nDisallow: /.well-known/ucp\n", "robots_disallowed", 200, [R, A]),
    ("User-agent: PivotaAgent/1.0\nDisallow: /.well-known/\n\nUser-agent: *\nAllow: /\n", "robots_disallowed", "robots_disallowed", [R]),
    ("User-agent: PivotaAgent\nAllow: /\n\nUser-agent: PivotaBot\nDisallow: /.well-known/acp.json\n", 200, "robots_disallowed", [R, U]),
], ids=["our-token-ucp", "our-token-lowercase-acp", "our-token-directory", "our-token-beats-star-allow", "star-everything",
        "star-ucp", "bom-and-crlf", "wildcard-suffix", "wildcard-directory", "shared-group-anchored",
        "new-token-ucp", "new-token-versioned-beats-star-allow", "new-token-allow-does-not-lift-old-token-disallow"])
def test_a_path_robots_disallows_is_never_requested(monkeypatch, text, ucp, acp, asked):
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): _robots(text)})
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"]) == ("disallowed", ucp, acp)
    assert net.paths("shop-a.example") == asked
    assert row["err"] == ("ucp_robots_disallowed" if ucp != 200 else "acp_robots_disallowed")
    assert (got.summary["robots_disallowed"], got.summary["ucp_ok"]) == (1, 1 if ucp == 200 else 0)
    assert got.lines[-1] == census.DONE_LINE


@pytest.mark.parametrize("text", [
    "User-agent: *\nDisallow: /cart\nDisallow: /checkout\nAllow: /\n",
    "User-agent: otherbot\nDisallow: /\n",
    "User-agent: *\nDisallow: /\n\nUser-agent: PivotaBot\nAllow: /\n",
    "User-agent: *\nDisallow: /\n\nUser-agent: PivotaAgent/1.0\nAllow: /\n",
    "User-agent: *\nDisallow:\n",
    "User-agent: *\nDisallow: /*?preview=\nSitemap: https://shop-a.example/sitemap.xml\n",
    "<html><body>not a robots file</body></html>",
    "User-agent: otherbot\nDisallow: /.well-known/*\n",
    "Disallow: /\n",
    "User-agent: *\nDisallow: /.well-known/ucp/\nDisallow: /.well-known/acp.jsonl$\nDisallow: /.WELL-KNOWN/\n",
], ids=["other-paths", "other-bot-only", "our-token-allowed-by-name", "new-token-versioned-allowed-by-name", "empty-disallow", "unrelated-wildcard", "html",
        "other-bot-wildcard", "rule-before-any-group", "near-misses"])
def test_a_robots_file_that_allows_both_paths(monkeypatch, text):
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): _robots(text)})
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"], row["err"]) == ("ok", 200, 200, None)
    assert net.paths("shop-a.example") == [R, U, A] and got.summary["robots_ok"] == 1


@pytest.mark.parametrize("route", [_raw(404), _raw(410), _robots(""), _robots("  \n\n")],
                         ids=["404", "410", "empty", "blank-lines"])
def test_no_robots_file_means_nothing_to_obey(monkeypatch, route):
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): route})
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"], row["err"]) == ("absent", 200, 200, None)
    assert net.paths("shop-a.example") == [R, U, A] and got.summary["robots_absent"] == 1


@pytest.mark.parametrize("route, why", [
    (_raw(500), "robots_500"),
    (_raw(503), "robots_503"),
    (_raw(403), "robots_403"),
    (_raw(401), "robots_401"),
    (_raw(429), "robots_429"),
    (_raw(204), "robots_204"),
    (_robots("User-agent: *\nAllow: /\n" + "# pad\n" * 60_000), "robots_too_large"),
    (_raw(200, b"User-agent: *\nAllow: /\n\xff\xfe\x00", content_type="text/plain"), "robots_undecodable"),
    (_robots("User-agent: *\nAllow: /\n", content_encoding="gzip"), "robots_encoded_body"),
    (_redirect("https://other.example/robots.txt"), "robots_redirect_refused"),
    (_redirect("https://www.other.example/robots.txt"), "robots_redirect_refused"),
    (_redirect("http://www.shop-a.example/robots.txt"), "robots_redirect_refused"),
    (_redirect("https://www.shop-a.example/"), "robots_redirect_refused"),
    (httpx.ConnectError("refused"), "robots_http_error"),
    (httpx.ReadTimeout("slow"), "robots_timeout"),
], ids=["500", "503", "403", "401", "429", "204", "oversize", "undecodable", "compressed-anyway", "redirect-off-domain",
        "redirect-off-domain-www", "redirect-http", "redirect-other-path", "connect-error", "timeout"])
def test_an_unreadable_robots_file_fails_closed(monkeypatch, route, why):
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): route, ("shop-b.example", U): _json(UCP_EMPTY)},
                       domains="shop-a.example,shop-b.example")
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"], row["err"]) == (
        "unavailable", "robots_unavailable", "robots_unavailable", why)
    assert row["ver"] is None and net.paths("shop-a.example") == [R]  # neither well-known path was asked
    assert all(r.url.host in {"shop-a.example", "shop-b.example"} for r in net.requests)
    assert got.row("shop-b.example")["ver"] == "2026-01-23"  # and the run went on
    assert (got.summary["robots_unavailable"], got.summary["robots_absent"], got.summary["errors"]) == (1, 1, 1)


def test_a_robots_redirect_to_the_www_sibling_is_followed_once_and_obeyed(monkeypatch):
    net, got = _census(monkeypatch, {
        **BOTH,
        ("shop-a.example", R): _redirect("https://www.shop-a.example/robots.txt"),
        ("www.shop-a.example", R): _robots("User-agent: *\nDisallow: /.well-known/acp.json\n"),
        ("www.shop-a.example", U): _json(UCP_EMPTY),
    })
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["ver"], row["acp"]) == ("disallowed", 200, "2026-01-23", "robots_disallowed")
    # the host that answered robots.txt is asked directly: no second redirect is paid for
    assert net.urls() == ["https://shop-a.example/robots.txt", "https://www.shop-a.example/robots.txt",
                          "https://www.shop-a.example/.well-known/ucp"]
    net, got = _census(monkeypatch, {
        **BOTH,
        ("shop-a.example", R): _redirect("https://www.shop-a.example/robots.txt"),
        ("www.shop-a.example", R): _redirect("https://shop-a.example/robots.txt"),
    })
    assert got.row("shop-a.example")["err"] == "robots_redirect_refused" and len(net.requests) == 2


def test_the_robots_parser_is_given_text_and_fetches_nothing(monkeypatch):
    import urllib.request

    def _no_fetch(*a, **k):
        raise AssertionError("the robots parser tried to fetch")

    monkeypatch.setattr(urllib.request, "urlopen", _no_fetch)
    state, allowed, why = census.read_robots("shop-a.example", (200, b"User-agent: *\nDisallow: /.well-known/ucp\n"))
    assert (state, allowed, why) == ("disallowed", {U: False, A: True}, None)


@pytest.mark.parametrize("fetched", [(200, None), (None, None), ("timeout", None), (200, 7), (301, b""), None, (200,)],
                         ids=["no-body", "no-status", "code", "body-not-bytes", "redirect-status", "none", "short-tuple"])
def test_read_robots_never_raises_and_allows_nothing_it_could_not_read(fetched):
    state, allowed, why = census.read_robots("shop-a.example", fetched)
    assert state == "unavailable" and allowed == {U: False, A: False} and isinstance(why, str)


def test_a_robots_reader_that_breaks_allows_nothing(monkeypatch):
    def _boom(text):
        raise RuntimeError("boom")

    monkeypatch.setattr(census, "_robots_rules", _boom)
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): _robots("User-agent: *\nAllow: /\n")})
    assert got.row("shop-a.example")["err"] == "robots_unparseable" and net.paths("shop-a.example") == [R]


def test_a_run_leaves_the_http_library_log_levels_as_it_found_them(monkeypatch):
    """The job quiets httpx/httpcore for its own run. Left quiet, every later test in the same
    process that asserts on those loggers' records sees none."""
    import logging

    before = {}
    for name, level in (("httpx", logging.DEBUG), ("httpcore", logging.NOTSET)):
        before[name] = logging.getLogger(name).level
        logging.getLogger(name).setLevel(level)
    try:
        _, got = _census(monkeypatch, {})
        assert got.code == 0
        assert logging.getLogger("httpx").level == logging.DEBUG
        assert logging.getLogger("httpcore").level == logging.NOTSET
    finally:
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)


# ── the directory population ─────────────────────────────────────────────────────────────────


def test_the_two_directory_statements_are_selects_on_the_directory_tables():
    assert " ".join(census._DIRECTORY_TIERB_DOMAINS_SQL.split()) == (
        "SELECT DISTINCT shop_domain FROM tierb_cart_link_eligibility")
    assert " ".join(census._DIRECTORY_PURCHASABILITY_DOMAINS_SQL.split()) == (
        "SELECT DISTINCT merchant_domain FROM merchant_purchasability")


def test_from_directory_reads_both_tables_normalizes_sorts_and_writes_nothing(monkeypatch):
    db = _FakeDirectoryDb(monkeypatch, ["WWW.Shop-C.example", "shop-a.example", None, ""],
                          ["shop-b.example", "shop-a.example", f"https://{MARKER}@shop-d.example/x", "www.shop-c.example"])
    net = Net({("shop-b.example", U): _json(UCP_EMPTY)})
    got = _run(monkeypatch, net, ["--from-directory"])
    assert got.code == 0
    assert [r["d"] for r in got.rows] == ["shop-a.example", "shop-b.example", "shop-c.example", None]
    assert got.rows[-1]["err"] == "invalid_domain" and MARKER not in "".join(got.lines)
    assert got.row("shop-b.example")["ver"] == "2026-01-23"
    assert db.calls == ["connect", "SELECT DISTINCT shop_domain FROM tierb_cart_link_eligibility",
                        "SELECT DISTINCT merchant_domain FROM merchant_purchasability", "disconnect"]
    assert len(net.requests) == 9 and got.summary["domains"] == 4


@pytest.mark.parametrize("extra", [["--domains", "shop-a.example"], ["--domains-file", "/nonexistent/census/x.txt"]],
                         ids=["with-domains", "with-domains-file"])
def test_from_directory_cannot_be_combined_with_a_typed_population(monkeypatch, extra):
    db = _FakeDirectoryDb(monkeypatch, ["shop-a.example"], [])
    net = Net({})
    got = _run(monkeypatch, net, ["--from-directory", *extra])
    assert got.code == census.EXIT_REFUSED and len(got.lines) == 1
    assert got.lines[0].startswith("UCPPROF_REFUSED conflicting_sources")
    assert db.calls == [] and net.requests == [] and net.resolved == []


@pytest.mark.parametrize("fail, calls", [("connect", ["connect"]), ("read", 3)], ids=["cannot-connect", "cannot-read"])
def test_an_unreadable_directory_refuses_the_run(monkeypatch, fail, calls):
    db = _FakeDirectoryDb(monkeypatch, ["shop-a.example"], [], fail=fail)
    net = Net({})
    got = _run(monkeypatch, net, ["--from-directory"])
    assert got.code == census.EXIT_REFUSED
    assert got.lines == [f"UCPPROF_REFUSED directory_unreadable error_type={'OSError' if fail == 'connect' else 'RuntimeError'}"]
    assert net.requests == [] and net.resolved == []
    if fail == "read":
        assert db.calls[0] == "connect" and db.calls[-1] == "disconnect" and len(db.calls) == calls
    else:
        assert db.calls == calls


def test_an_empty_directory_and_an_oversize_one_are_refused(monkeypatch):
    _FakeDirectoryDb(monkeypatch, [], [None, ""])
    net = Net({})
    assert _run(monkeypatch, net, ["--from-directory"]).lines == ["UCPPROF_REFUSED no_domains"]
    _FakeDirectoryDb(monkeypatch, [f"shop-{i}.example" for i in range(200)], [f"www.shop-{i}.example" for i in range(100, 301)])
    got = _run(monkeypatch, net, ["--from-directory"])
    assert got.code == census.EXIT_REFUSED
    assert got.lines == ["UCPPROF_REFUSED too_many_domains n=301 max=300; nothing was read"]
    _FakeDirectoryDb(monkeypatch, [f"shop-{i}.example" for i in range(200)], [f"www.shop-{i}.example" for i in range(100, 300)])
    got = _run(monkeypatch, net, ["--from-directory"])
    assert got.code == 0 and len(got.rows) == 300
    assert [r["d"] for r in got.rows] == sorted(f"shop-{i}.example" for i in range(300))


def test_the_typed_population_never_touches_the_database(monkeypatch):
    db = _FakeDirectoryDb(monkeypatch, ["shop-z.example"], [])
    net = Net({})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example"])
    assert got.code == 0 and db.calls == [] and [r["d"] for r in got.rows] == ["shop-a.example"]


# ── robots patterns: linear, bounded, longest match ──────────────────────────────────────────


@pytest.mark.parametrize("pattern, path, expected", [
    ("/", "/.well-known/ucp", True),
    ("/.well-known", "/.well-known/ucp", True),
    ("/.well-known/ucp", "/.well-known/ucp", True),
    ("/.well-known/ucp", "/.well-known/ucpx", True),
    ("/.well-known/ucp/", "/.well-known/ucp", False),
    ("/.well-known/acp", "/.well-known/ucp", False),
    ("/*/ucp", "/.well-known/ucp", True),
    ("/.well*ucp", "/.well-known/ucp", True),
    ("/*.json", "/.well-known/acp.json", True),
    ("/*.json", "/.well-known/acp.json5", True),
    ("/*.json$", "/.well-known/acp.json", True),
    ("/*.json$", "/.well-known/acp.json5", False),
    ("/*.json$", "/.well-known/ucp", False),
    ("/.well-known/ucp$", "/.well-known/ucp", True),
    ("/.well-known/ucp$", "/.well-known/ucp/x", False),
    ("/.well-known$", "/.well-known/ucp", False),
    ("*", "/.well-known/ucp", True),
    ("*$", "/.well-known/ucp", True),
    ("$", "/.well-known/ucp", False),
    ("", "/.well-known/ucp", True),
    ("/a*b*c*d", "/.well-known/ucp", False),
    ("/*k*n*w*n/*", "/.well-known/ucp", True),
    ("/.well-known/u$cp", "/.well-known/u$cp", True),
    ("/.well-known/u$cp", "/.well-known/ucp", False),
    ("/.well%2Dknown/ucp", "/.well-known/ucp", False),
    ("/.well%2Dknown/ucp", "/.well%2Dknown/ucp", True),
    ("/.Well-Known/ucp", "/.well-known/ucp", False),
    (".well-known", "/.well-known/ucp", False),
], ids=["root", "prefix", "exact", "prefix-longer-path", "longer-than-path", "other-prefix", "star-middle",
        "star-inside-segment", "star-suffix", "star-suffix-is-prefix", "anchored-suffix", "anchored-suffix-miss",
        "anchored-other", "anchored-exact", "anchored-exact-miss", "anchored-prefix-miss", "lone-star",
        "lone-star-anchored", "lone-anchor", "empty", "many-stars-miss", "many-stars-hit", "inner-dollar-literal",
        "inner-dollar-miss", "percent-encoding-as-written", "percent-encoding-literal", "case-sensitive",
        "no-leading-slash"])
def test_robots_pattern_semantics(pattern, path, expected):
    assert census.glob_matches(pattern, path) is expected


def _timed(text: str):
    import time as _time

    started = _time.perf_counter()
    result = census.read_robots("shop-a.example", (200, text.encode()))
    return result, _time.perf_counter() - started


@pytest.mark.parametrize("stars", [12, 20, 5000], ids=["stars-12", "stars-20", "stars-5000"])
def test_a_run_of_stars_costs_no_more_than_one(stars):
    (state, allowed, _), elapsed = _timed("User-agent: *\nDisallow: /" + "*" * stars + "Z$\n")
    assert (state, allowed) == ("ok", {U: True, A: True})  # the run collapses to one `*`; `/*Z$` matches neither
    assert elapsed < 0.5, elapsed
    (state, allowed, _), second = _timed("User-agent: *\nDisallow: /" + "*" * stars + "n$\n")
    assert (state, allowed) == ("disallowed", {U: True, A: False}) and second < 0.5


@pytest.mark.parametrize("line, expected", [
    ("Disallow: /" + "a" * 200_000, {U: False, A: False}),
    ("Disallow: /" + "*a" * 100_000, {U: False, A: False}),
    ("Allow: /" + "*a" * 100_000, {U: True, A: True}),
    ("Disallow: " + "*" * 200_000, {U: False, A: False}),
], ids=["literal", "alternating-stars", "allow-alternating-stars", "only-stars"])
def test_a_200_kb_single_line_pattern_returns_at_once(line, expected):
    (state, allowed, why), elapsed = _timed("User-agent: *\n" + line + "\n")
    assert allowed == expected and why is None
    assert elapsed < 0.5, elapsed


@pytest.mark.parametrize("pattern, disallowed", [
    ("/x" + "*y" * 16, False),
    ("/x" + "*y" * 17, True),
    ("/x" + "**y" * 16, False),
    ("/" + "x" * 511, False),
    ("/" + "x" * 512, True),
], ids=["16-stars", "17-stars", "16-runs-of-stars", "512-chars", "513-chars"])
def test_a_pattern_too_large_to_evaluate_disallows(pattern, disallowed):
    assert (census.MAX_ROBOTS_PATTERN_STARS, census.MAX_ROBOTS_PATTERN_CHARS) == (16, 512)
    state, allowed, _ = census.read_robots("shop-a.example", (200, f"User-agent: *\nDisallow: {pattern}\n".encode()))
    assert allowed == {U: not disallowed, A: not disallowed}
    # the same pattern as an Allow is ignored, so it cannot lift a Disallow
    text = f"User-agent: *\nDisallow: /.well-known/\nAllow: {pattern}\n"
    assert census.read_robots("shop-a.example", (200, text.encode()))[1] == {U: False, A: False}


def test_more_rules_than_the_reader_takes_fails_closed(monkeypatch):
    assert census.MAX_ROBOTS_RULES == 5000
    lines = "User-agent: *\n" + "Disallow: /p\n" * 5000
    assert census.read_robots("shop-a.example", (200, lines.encode()))[0] == "ok"
    state, allowed, why = census.read_robots("shop-a.example", (200, (lines + "Disallow: /q\n").encode()))
    assert (state, allowed, why) == ("unavailable", {U: False, A: False}, "too_many_rules")
    # rules of groups that are not ours are not counted (and not read)
    other = "User-agent: otherbot\n" + "Disallow: /\n" * 6000 + "User-agent: *\nDisallow: /cart\n"
    assert census.read_robots("shop-a.example", (200, other.encode()))[0] == "ok"
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): _robots(lines + "Disallow: /q\n")})
    assert got.row("shop-a.example")["err"] == "robots_too_many_rules" and net.paths("shop-a.example") == [R]


@pytest.mark.parametrize("group", ["*", "PivotaAgent", "PivotaBot"], ids=["star-group", "our-group", "our-old-name-group"])
@pytest.mark.parametrize("rules, ucp, acp", [
    ("Allow: /\nDisallow: /.well-known/ucp", False, True),
    ("Disallow: /.well-known/ucp\nAllow: /", False, True),
    ("Disallow: /\nAllow: /.well-known/", True, True),
    ("Allow: /.well-known/\nDisallow: /", True, True),
    ("Disallow: /.well-known/\nAllow: /.well-known/acp.json", False, True),
    ("Disallow: /.well-known/ucp\nAllow: /.well-known/ucp", True, True),
    ("Allow: /.well-known/ucp\nDisallow: /.well-known/ucp", True, True),
    ("Allow: /.well-known/*\nDisallow: /.well-known/acp.json$", True, False),
    ("Disallow: /*.json\nAllow: /.well-known/acp", True, True),
], ids=["allow-root-then-disallow-path", "disallow-path-then-allow-root", "disallow-root-allow-directory",
        "allow-directory-disallow-root", "longer-allow", "tie-disallow-first", "tie-allow-first",
        "longer-anchored-disallow", "longer-allow-over-wildcard"])
def test_the_longest_matching_rule_decides(monkeypatch, group, rules, ucp, acp):
    text = f"User-agent: {group}\n{rules}\n"
    net, got = _census(monkeypatch, {**BOTH, ("shop-a.example", R): _robots(text)})
    row = got.row("shop-a.example")
    assert (row["ucp"] == 200, row["acp"] == 200) == (ucp, acp)
    assert net.paths("shop-a.example") == [R] + ([U] if ucp else []) + ([A] if acp else [])


def test_our_group_is_used_alone_when_it_exists_and_groups_of_one_name_add_up():
    def read(text):
        return census.read_robots("shop-a.example", (200, text.encode()))[1]

    assert read("User-agent: *\nDisallow: /\n\nUser-agent: PivotaBot\nDisallow: /cart\n") == {U: True, A: True}
    assert read("User-agent: PivotaBot\nDisallow: /cart\n\nUser-agent: *\nDisallow: /\n") == {U: True, A: True}
    assert read("User-agent: PivotaBot\nAllow: /\n\nUser-agent: pivotabot\nDisallow: /.well-known/ucp\n") == {U: False, A: True}
    assert read("User-agent: *\nAllow: /\n\nUser-agent: *\nDisallow: /.well-known/acp.json\n") == {U: True, A: False}
    assert read("User-agent: PivotaBot\n\nUser-agent: *\nDisallow: /\n") == {U: False, A: False}  # one group, two names
    assert read("User-agent: PivotaBotX\nDisallow: /\n") == {U: True, A: True}  # another crawler's name
    assert read("User-agent: PivotaAgentX\nDisallow: /\n") == {U: True, A: True}
    # both of our names: each named group must allow; `*` is not consulted once either is named
    assert read("User-agent: PivotaAgent\nAllow: /\n\nUser-agent: PivotaBot\nDisallow: /.well-known/ucp\n") == {U: False, A: True}
    assert read("User-agent: PivotaBot\nAllow: /\n\nUser-agent: PivotaAgent\nDisallow: /.well-known/ucp\n") == {U: False, A: True}
    assert read("User-agent: PivotaAgent\nDisallow: /cart\n\nUser-agent: *\nDisallow: /\n") == {U: True, A: True}
    # a group that names us and disallows nothing is still OUR group: the `*` group is not consulted
    assert read("User-agent: PivotaBot\nDisallow:\n\nUser-agent: *\nDisallow: /\n") == {U: True, A: True}
    assert read("User-agent: *\nCrawl-delay: 5\nSitemap: https://shop-a.example/s.xml\nDisallow: /.well-known/ucp # no\n") == {
        U: False, A: True}


# ── strict tokens, capped rows ───────────────────────────────────────────────────────────────


def test_a_token_with_a_trailing_newline_is_not_a_token():
    facts = census.parse_ucp_profile({"ucp": {
        "version": "2026-08-25",
        "supported_versions": ["2026-01-11\n", "2026-01-23"],
        "services": {"dev.ucp.shopping\n": [{"transport": "mcp"}], "dev.ucp.shopping": [{"transport": "rest"}]},
        "capabilities": {"dev.ucp.shopping.checkout\n": [{}], "dev.ucp.shopping.order": [{}]},
        "payment_handlers": {"com.example.pay": [{"id": "h1\n", "available_instruments": [{"type": "card\n"}, {"type": "card"}]}]},
    }})
    assert facts["supported"] == ["2026-01-23"] and facts["cap"] == ["dev.ucp.shopping.order"]
    assert facts["svc"] == [{"name": None, "transport": "mcp"}, {"name": "dev.ucp.shopping", "transport": "rest"}]
    assert facts["ph"] == {"com.example.pay": ["card"]}
    assert census.parse_ucp_profile({"ucp": {"version": "2026-08-25\nx"}}) == {"ok": False, "reason": "version_invalid"}
    assert census.parse_acp_discovery({"protocol": {"version": "2026-04-17"}, "capabilities": {
        "services": ["checkout\n", "orders"], "extensions": [{"name": "discount\n"}]}})["cap"] == ["orders"]
    for pattern in (census._VERSION_RE, census._NAME_RE, census._TRANSPORT_RE, census._TLD_RE):
        assert pattern.fullmatch("a1\n") is None and pattern.fullmatch("2026-01-11\n") is None
    assert census._name("card\n") is None and census._version("2026-01-11\n") is None


def test_the_client_ignores_the_environment_and_never_follows_redirects_itself(monkeypatch):
    seen: List[Dict[str, Any]] = []
    real = httpx.AsyncClient

    class _Recording(real):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(census.httpx, "AsyncClient", _Recording)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example:3128")
    net, got = _census(monkeypatch, BOTH)
    assert got.row("shop-a.example")["ucp"] == 200
    (kwargs,) = seen
    assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
    assert "proxy" not in kwargs and "proxies" not in kwargs and "auth" not in kwargs and "cookies" not in kwargs
    assert kwargs.get("verify", True) is True


def test_every_list_in_a_printed_row_is_capped_and_says_so(monkeypatch):
    assert census.MAX_ROW_LIST == 32
    old = {f"2025-01-{d:02d}": "x" for d in range(1, 29)}
    old.update({f"2025-03-{d:02d}": "x" for d in range(1, 29)})
    handlers = {f"com.example.h{i}": [{"id": f"h{i}"}] for i in range(40)}
    handlers["com.example.nt"] = [{"id": "zz", "available_instruments": [{"type": "network_token"}]}]
    handlers["com.example.wide"] = [{"id": "h0", "available_instruments": [{"type": f"type{i}"} for i in range(40)]}]
    capabilities = {f"com.example.cap{i}": [{}] for i in range(40)}
    capabilities["dev.ucp.shopping.checkout"] = [{}]
    profile = {"ucp": {
        "version": "2026-08-25", "supported_versions": old, "capabilities": capabilities, "payment_handlers": handlers,
        "services": {"dev.ucp.shopping": [{"transport": f"t{i}"} for i in range(40)]},
    }}
    acp = {"protocol": {"version": "2026-04-17"}, "capabilities": {"services": [f"svc{i}" for i in range(40)]}}
    _, got = _census(monkeypatch, {("shop-a.example", U): _json(profile), ("shop-a.example", A): _json(acp),
                                   ("shop-b.example", U): _json(UCP_0825)}, domains="shop-a.example,shop-b.example")
    row = got.row("shop-a.example")
    assert row["truncated"] is True and list(row)[-1] == "truncated"
    assert [len(row[k]) for k in ("supported", "svc", "cap", "ph", "acp_cap")] == [32] * 5
    assert len(row["ph"]["h0"]) == 32 and row["cap"][0] == "com.example.cap0"
    assert "truncated" not in got.row("shop-b.example")
    # the totals are counted before the cut: the 41st capability and the 41st handler still count
    assert (got.summary["with_checkout"], got.summary["handlers_accepting_network_token"]) == (2, 1)
    assert max(len(line) for line in got.lines) < 8000


@pytest.mark.parametrize("key", ["supported", "svc", "cap", "acp_cap", "ph", "ph-types"],
                         ids=["supported", "svc", "cap", "acp-cap", "handlers", "handler-types"])
def test_each_list_is_capped_on_its_own(key):
    row = census.empty_row("shop-a.example")
    if key == "ph":
        row["ph"] = {f"h{i}": [] for i in range(33)}
    elif key == "ph-types":
        row["ph"] = {"h": [f"t{i}" for i in range(33)]}
    else:
        row[key] = [f"x{i}" for i in range(33)]
    printed = census.printable_row(row)
    assert printed["truncated"] is True
    assert max([len(printed[k]) for k in ("supported", "svc", "cap", "acp_cap", "ph")]
               + [len(v) for v in printed["ph"].values()]) == 32
    at_cap = census.empty_row("shop-a.example")
    at_cap.update(supported=["x"] * 32, svc=["x"] * 32, cap=["x"] * 32, acp_cap=["x"] * 32,
                  ph={f"h{i}": ["t"] * 32 for i in range(32)})
    assert census.printable_row(at_cap) == at_cap


# ── unresolvable is not "not public" ─────────────────────────────────────────────────────────


def test_a_name_that_does_not_resolve_has_its_own_code_and_is_not_retried_elsewhere(monkeypatch):
    net = Net(BOTH)

    def _resolver(host):
        net.resolved.append(host)
        return "unresolvable"

    got = _run(monkeypatch, net, ["--domains", "shop-a.example"], resolver=_resolver)
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["err"]) == ("unavailable", "robots_unavailable", "robots_unresolvable")
    assert net.requests == [] and net.resolved == ["shop-a.example"]  # no www retry


@pytest.mark.parametrize("answer, code", [
    (socket.gaierror(8, "nodename nor servname provided"), "robots_unresolvable"),
    ([], "robots_unresolvable"),
    ([(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))], "robots_not_public"),
    ([(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443)),
      (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.9", 443))], "robots_not_public"),
], ids=["lookup-fails", "no-answer", "private-answer", "mixed-answer"])
def test_the_default_resolver_names_why_the_guard_refused(monkeypatch, answer, code):
    def _fake_getaddrinfo(host, port, *a, **k):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setenv(census.FLAG, "on")
    net = Net(BOTH)
    seams = net.seams()
    del seams["resolver"]
    lines: List[str] = []
    assert census.main(["--domains", "shop-a.example"], out=lines.append, **seams) == 0
    assert Run(0, lines).row("shop-a.example")["err"] == code and net.requests == []


@pytest.mark.parametrize("answer", [None, 1, "yes", "public", [True], 0, ""],
                         ids=["none", "one", "yes", "word", "list", "zero", "empty"])
def test_only_a_plain_true_from_the_resolver_lets_a_request_out(monkeypatch, answer):
    net = Net(BOTH)
    got = _run(monkeypatch, net, ["--domains", "shop-a.example"], resolver=lambda host: answer)
    assert got.row("shop-a.example")["err"] == "robots_not_public" and net.requests == []


# ── the host robots.txt answered on is reused ────────────────────────────────────────────────

WWW = "www.shop-a.example"


def test_a_www_canonical_shop_costs_four_requests_not_six(monkeypatch):
    net, got = _census(monkeypatch, {
        ("shop-a.example", R): _redirect(f"https://{WWW}/robots.txt"),
        ("shop-a.example", U): _redirect(f"https://{WWW}/.well-known/ucp"),
        ("shop-a.example", A): _redirect(f"https://{WWW}/.well-known/acp.json"),
        (WWW, R): _robots("User-agent: *\nDisallow: /cart\n"),
        (WWW, U): _json(UCP_0825), (WWW, A): _json(ACP_MIN),
    })
    row = got.row("shop-a.example")
    assert (row["d"], row["robots"], row["ucp"], row["ver"], row["acp"], row["err"]) == (
        "shop-a.example", "ok", 200, "2026-08-25", 200, None)
    assert net.urls() == ["https://shop-a.example/robots.txt", f"https://{WWW}/robots.txt",
                          f"https://{WWW}/.well-known/ucp", f"https://{WWW}/.well-known/acp.json"]
    assert net.resolved == ["shop-a.example", WWW, WWW, WWW]  # the reused host is guarded before each request
    assert net.sleeps == [1.0] * 3


def test_the_reused_host_is_checked_again_and_refused_if_it_now_resolves_inside(monkeypatch):
    net = Net({("shop-a.example", R): _redirect(f"https://{WWW}/robots.txt"), (WWW, R): _raw(404),
               (WWW, U): _json(UCP_0825), (WWW, A): _json(ACP_MIN)})
    answers = iter([True, True, False, "unresolvable"])  # apex, www for robots, then www turns private, then gone

    def _resolver(host):
        net.resolved.append(host)
        return next(answers)

    got = _run(monkeypatch, net, ["--domains", "shop-a.example"], resolver=_resolver)
    row = got.row("shop-a.example")
    assert (row["robots"], row["ucp"], row["acp"], row["err"]) == ("absent", "not_public", "unresolvable", "ucp_not_public")
    assert net.urls() == ["https://shop-a.example/robots.txt", f"https://{WWW}/robots.txt"]
    assert net.resolved == ["shop-a.example", WWW, WWW, WWW]


def test_from_the_reused_host_the_one_hop_rule_still_holds(monkeypatch):
    net, got = _census(monkeypatch, {
        ("shop-a.example", R): _redirect(f"https://{WWW}/robots.txt"), (WWW, R): _raw(404),
        (WWW, U): _redirect("https://shop-a.example/.well-known/ucp"),  # back to the apex: the sibling, one hop
        ("shop-a.example", U): _json(UCP_EMPTY),
        (WWW, A): _redirect("https://cdn.shop-a.example/.well-known/acp.json"),
    })
    row = got.row("shop-a.example")
    assert (row["ucp"], row["ver"], row["acp"], row["err"]) == (200, "2026-01-23", "redirect_refused", "acp_redirect_refused")
    assert len(net.requests) == 5 <= census.MAX_REQUESTS_PER_DOMAIN
    assert {r.url.host for r in net.requests} == {"shop-a.example", WWW}


def test_an_unavailable_robots_after_a_redirect_reuses_nothing(monkeypatch):
    net, got = _census(monkeypatch, {("shop-a.example", R): _redirect(f"https://{WWW}/robots.txt"), (WWW, R): _raw(503),
                                     (WWW, U): _json(UCP_0825)})
    assert got.row("shop-a.example")["err"] == "robots_503" and len(net.requests) == 2


# ── the plan line and the run deadline ───────────────────────────────────────────────────────


def test_the_plan_is_printed_before_the_first_request(monkeypatch):
    net = Net({})
    lines: List[str] = []
    resolved_after: List[int] = []

    def _resolver(host):
        resolved_after.append(len(lines))
        return True

    monkeypatch.setenv(census.FLAG, "on")
    code = census.main(["--domains", "shop-a.example,https://x,shop-b.example"], out=lines.append,
                       **net.seams(resolver=_resolver))
    assert code == 0 and resolved_after[0] == 1  # one line was out before the first name was even resolved
    assert lines[0] == 'UCPPROF_PLAN {"domains":3,"max_requests":12,"pace_seconds":1,"deadline_seconds":1500}'
    assert census.DEFAULT_DEADLINE_SECONDS == 1500 and census.MAX_REQUESTS_PER_DOMAIN == 6


@pytest.mark.parametrize("value", ["0", "-5", "nan", "inf", "86401"],
                         ids=["zero", "negative", "nan", "infinite", "over-a-day"])
def test_a_deadline_that_is_not_a_usable_number_refuses_the_run(monkeypatch, value):
    net = Net({})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example", f"--deadline-seconds={value}"])
    assert got.code == census.EXIT_REFUSED and len(got.lines) == 1
    assert got.lines[0].startswith("UCPPROF_REFUSED bad_deadline") and net.requests == [] and net.resolved == []


FOUR = "shop-a.example,shop-b.example,shop-c.example,shop-d.example"


def _deadline_run(monkeypatch, seconds: str, **kw: Any):
    routes = {(f"shop-{x}.example", path): (_json(UCP_EMPTY) if path == U else _json(ACP_MIN))
              for x in "abcd" for path in (U, A)}
    net = Net(routes)
    got = _run(monkeypatch, net, ["--domains", FOUR, "--deadline-seconds", seconds], **kw)
    return net, got


def test_past_the_deadline_every_remaining_domain_gets_a_deadline_row(monkeypatch):
    # The fake clock moves only when the pacer sleeps: request k (from 0) goes out at second k.
    net, got = _deadline_run(monkeypatch, "5.5")  # a: 0,1,2  b: 3,4,5  c: its robots.txt would be second 6
    assert got.code == 0 and len(net.requests) == 6
    assert [r["err"] for r in got.rows] == [None, None, "deadline", "deadline"]
    for late in got.rows[2:]:
        assert late == {**census.empty_row(late["d"]), "err": "deadline"}
    assert got.summary == {**SUMMARY_ZERO, "domains": 4, "ucp_ok": 2, "acp_ok": 2, "robots_absent": 2,
                           "errors": 2, "deadline": 2}
    assert got.lines[0].endswith('"deadline_seconds":5.5}') and got.lines[-1] == census.DONE_LINE
    assert len(got.lines) == 1 + 4 + 2
    assert {r.url.host for r in net.requests} == {"shop-a.example", "shop-b.example"}


@pytest.mark.parametrize("seconds, sent, row_b", [
    ("3.5", 4, {"robots": "absent"}),
    ("4.5", 5, {"robots": "absent", "ucp": 200, "ver": "2026-01-23", "supported": ["2026-01-11"]}),
], ids=["after-robots-before-ucp", "between-ucp-and-acp"])
def test_a_deadline_in_the_middle_of_a_domain_keeps_what_was_read(monkeypatch, seconds, sent, row_b):
    net, got = _deadline_run(monkeypatch, seconds)  # b: robots.txt at second 3, ucp at 4, acp at 5
    assert got.code == 0
    assert len(net.requests) == sent  # nothing is sent once the deadline has passed
    assert net.paths("shop-b.example") == [R, U, A][:sent - 3]
    b = got.row("shop-b.example")
    assert b == {**census.empty_row("shop-b.example"), **row_b, "err": "deadline"}
    assert b["acp"] is None and b["acp_ver"] is None
    assert got.row("shop-a.example")["err"] is None
    for later in ("shop-c.example", "shop-d.example"):
        assert got.row(later) == {**census.empty_row(later), "err": "deadline"}
    assert not net.paths("shop-c.example") and not net.paths("shop-d.example")
    assert (got.summary["deadline"], got.summary["errors"], got.summary["domains"]) == (3, 3, 4)
    assert got.summary["ucp_ok"] == (2 if "ucp" in row_b else 1) and got.summary["robots_absent"] == 2
    assert got.lines[-2].startswith(census.SUM_PREFIX) and got.lines[-1] == census.DONE_LINE


def test_a_deadline_passed_while_a_request_was_in_flight_stops_before_the_next_lookup(monkeypatch):
    net = Net({})

    def handler(request):
        if request.url.host == "shop-b.example" and request.url.path == R:
            net.now += 100.0  # this answer took a very long time
        return net.handler(request)

    got = _run(monkeypatch, net, ["--domains", FOUR, "--deadline-seconds", "50"], transport=httpx.MockTransport(handler))
    assert len(net.requests) == 4 and got.code == 0
    # not one more name is resolved and not one more pace is waited for
    assert net.resolved == ["shop-a.example"] * 3 + ["shop-b.example"] and net.sleeps == [1.0] * 3
    assert got.row("shop-b.example") == {**census.empty_row("shop-b.example"), "robots": "absent", "err": "deadline"}
    assert [r["err"] for r in got.rows] == [None, "deadline", "deadline", "deadline"]
    assert got.summary["deadline"] == 3 and got.lines[-1] == census.DONE_LINE


def test_a_deadline_overrides_an_earlier_error_in_the_same_row_and_spares_refused_entries(monkeypatch):
    net = Net({("shop-a.example", U): _raw(200, b"{broken", content_type="application/json")})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example,https://x,shop-b.example", "--deadline-seconds", "1.5"])
    assert got.rows[0]["ucp"] == 200 and got.rows[0]["err"] == "deadline"
    assert [r["err"] for r in got.rows] == ["deadline", "invalid_domain", "deadline"]
    assert (got.summary["deadline"], got.summary["errors"]) == (2, 3)


# ── --woo: the WordPress REST namespace check (2026-12-10) ───────────────────────────────────

W = "/wp-json/"  # the path part of census.WP_JSON_PATH, which is how the fake network keys routes
WP_WOO = {"namespaces": ["oembed/1.0", "wc/v3", "wc/store/v1", "wp/v2"]}


def _woo_census(monkeypatch, routes: Dict[Any, Any], domains: str = "shop-a.example", woo: bool = True):
    net = Net(routes)
    argv = ["--domains", domains] + (["--woo"] if woo else [])
    return net, _run(monkeypatch, net, argv)


def test_without_woo_nothing_changes(monkeypatch):
    net, got = _woo_census(monkeypatch, {("shop-a.example", W): _json(WP_WOO)}, woo=False)
    assert all("wp-json" not in u for u in net.urls())
    assert list(got.row("shop-a.example")) == [
        "d", "robots", "ucp", "ver", "supported", "svc", "cap", "ph", "keys", "acp", "acp_ver", "acp_cap", "err"]
    assert list(got.summary) == list(SUMMARY_ZERO)
    (plan,) = [x for x in got.lines if x.startswith(census.PLAN_PREFIX)]
    assert json.loads(plan[len(census.PLAN_PREFIX):])["max_requests"] == 6


def test_a_woocommerce_store_is_found_after_the_two_well_known_paths(monkeypatch):
    net, got = _woo_census(monkeypatch, {("shop-a.example", W): _json(WP_WOO)})
    assert net.urls() == ["https://shop-a.example/robots.txt", "https://shop-a.example/.well-known/ucp",
                          "https://shop-a.example/.well-known/acp.json",
                          "https://shop-a.example/wp-json/?_fields=namespaces"]
    row = got.row("shop-a.example")
    assert list(row)[-3:] == ["wp", "woo", "wc_ucp"]
    assert (row["wp"], row["woo"], row["wc_ucp"], row["err"]) == (200, True, False, None)
    assert {k: got.summary[k] for k in ("woo_yes", "woo_no", "woo_unread", "wc_ucp")} == {
        "woo_yes": 1, "woo_no": 0, "woo_unread": 0, "wc_ucp": 0}
    (plan,) = [x for x in got.lines if x.startswith(census.PLAN_PREFIX)]
    assert json.loads(plan[len(census.PLAN_PREFIX):])["max_requests"] == 8


def test_woocommerce_ucp_namespace_is_reported(monkeypatch):
    doc = {"namespaces": ["wc/store/v1", "wc/ucp/v1"]}
    _, got = _woo_census(monkeypatch, {("shop-a.example", W): _json(doc)})
    row = got.row("shop-a.example")
    assert (row["woo"], row["wc_ucp"]) == (True, True)
    assert got.summary["wc_ucp"] == 1


@pytest.mark.parametrize("names", [
    ["wp/v2", "oembed/1.0"],
    ["wc/store/v10", " wc/store/v1", "WC/STORE/V1", "wc/store"],
    [["wc/store/v1"], {"wc/store/v1": 1}, 1],
], ids=["wordpress-without-woo", "near-miss-strings", "wrong-types"])
def test_only_the_exact_store_api_namespace_counts(monkeypatch, names):
    _, got = _woo_census(monkeypatch, {("shop-a.example", W): _json({"namespaces": names})})
    row = got.row("shop-a.example")
    assert (row["wp"], row["woo"], row["wc_ucp"]) == (200, False, False)


@pytest.mark.parametrize("route,wp,woo", [
    (_raw(404), 404, False),
    (_raw(410), 410, False),
    (_raw(403), 403, None),
    (_raw(500), 500, None),
    (_raw(200, b"<html>blocked</html>", content_type="text/html"), "not_json", None),
    (_json({"routes": {}}), "wp_no_namespaces", None),
    (_json(["wc/store/v1"]), "wp_no_namespaces", None),
], ids=["404", "410", "403", "500", "html", "no-namespaces-key", "a-list"])
def test_answers_that_do_not_list_namespaces(monkeypatch, route, wp, woo):
    _, got = _woo_census(monkeypatch, {("shop-a.example", W): route})
    row = got.row("shop-a.example")
    assert (row["wp"], row["woo"], row["wc_ucp"]) == (wp, woo, woo)
    assert row["err"] is None  # the woo keys never feed err


def test_robots_that_disallow_wp_json_keep_it_unasked_and_leave_robots_state_alone(monkeypatch):
    net, got = _woo_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\nDisallow: /wp-json/\n"),
        ("shop-a.example", W): _json(WP_WOO),
    })
    assert all("wp-json" not in u for u in net.urls())
    row = got.row("shop-a.example")
    assert (row["robots"], row["err"]) == ("ok", None)
    assert (row["wp"], row["woo"], row["wc_ucp"]) == ("robots_disallowed", None, None)
    assert got.summary["woo_unread"] == 1


def test_unreadable_robots_asks_nothing_and_settles_nothing(monkeypatch):
    net, got = _woo_census(monkeypatch, {("shop-a.example", R): _raw(503), ("shop-a.example", W): _json(WP_WOO)})
    assert net.urls() == ["https://shop-a.example/robots.txt"]
    row = got.row("shop-a.example")
    assert (row["wp"], row["woo"]) == ("robots_unavailable", None)


def test_the_one_www_hop_is_followed_and_the_query_is_rebuilt_from_the_constant(monkeypatch):
    net, got = _woo_census(monkeypatch, {
        ("shop-a.example", W): _redirect("https://www.shop-a.example/wp-json/?_fields=everything&x=1"),
        ("www.shop-a.example", W): _json(WP_WOO),
    })
    assert net.urls()[-2:] == ["https://shop-a.example/wp-json/?_fields=namespaces",
                               "https://www.shop-a.example/wp-json/?_fields=namespaces"]
    assert got.row("shop-a.example")["woo"] is True


def test_a_redirect_elsewhere_is_refused(monkeypatch):
    net, got = _woo_census(monkeypatch, {
        ("shop-a.example", W): _redirect("https://shop-a.example/wp-json/wc/store/v1"),
    })
    assert got.row("shop-a.example")["wp"] == "redirect_refused"
    assert sum(1 for u in net.urls() if "wp-json" in u) == 1


def test_every_row_has_the_woo_keys_even_an_invalid_domain(monkeypatch):
    _, got = _woo_census(monkeypatch, {}, domains="shop-a.example,not a host")
    assert all({"wp", "woo", "wc_ucp"} <= set(r) for r in got.rows)
    assert got.summary["woo_no"] + got.summary["woo_unread"] == len(got.rows)


@pytest.mark.parametrize("doc", [None, b"", b"{", b"[]", "{}", 7, {"namespaces": None},
                                 b'{"namespaces": "wc/store/v1"}', b"\xff\xfe"])
def test_the_namespace_parser_never_raises(doc):
    facts = census.parse_wp_namespaces(doc)
    assert facts["ok"] is False and isinstance(facts["reason"], str)


def test_the_url_builder_takes_the_wp_constant_and_nothing_near_it():
    assert census.well_known_url("shop-a.example", census.WP_JSON_PATH) == (
        "https://shop-a.example/wp-json/?_fields=namespaces")
    for path in ("/wp-json/", "/wp-json/?_fields=namespaces&x=1", "/wp-json/wc/store/v1"):
        with pytest.raises(ValueError):
            census.well_known_url("shop-a.example", path)


# ── --woo: a 400 beside a readable UCP profile is "not found here" (2026-12-11) ───────────────


@pytest.mark.parametrize("ucp_route,woo", [
    (_json(UCP_0825), False),
    (_raw(404), None),
    (_raw(401), None),
    (_raw(200, b"<html>shop</html>", content_type="text/html"), None),
    (_json({"ucp": "not a profile"}), None),
], ids=["profile-read", "no-profile", "profile-401", "profile-html", "profile-unparseable"])
def test_a_400_settles_only_beside_a_readable_ucp_profile(monkeypatch, ucp_route, woo):
    _, got = _woo_census(monkeypatch, {("shop-a.example", U): ucp_route, ("shop-a.example", W): _raw(400)})
    row = got.row("shop-a.example")
    assert (row["wp"], row["woo"], row["wc_ucp"]) == (400, woo, woo)
    assert got.summary["woo_no" if woo is False else "woo_unread"] == 1
    assert got.summary["woo_yes"] == 0


@pytest.mark.parametrize("code", [401, 403, 429, 500, 503])
def test_other_refusals_beside_a_readable_profile_still_settle_nothing(monkeypatch, code):
    _, got = _woo_census(monkeypatch, {("shop-a.example", U): _json(UCP_0825), ("shop-a.example", W): _raw(code)})
    row = got.row("shop-a.example")
    assert (row["wp"], row["woo"], row["wc_ucp"]) == (code, None, None)


def test_a_readable_profile_never_hides_a_listed_store_api(monkeypatch):
    _, got = _woo_census(monkeypatch, {("shop-a.example", U): _json(UCP_0825), ("shop-a.example", W): _json(WP_WOO)})
    row = got.row("shop-a.example")
    assert (row["wp"], row["woo"]) == (200, True)


def test_a_profile_on_a_different_host_does_not_count(monkeypatch):
    # The profile and the 400 must be the same host's: here the UCP path redirects off-host
    # (refused), so no profile was read and the 400 settles nothing.
    _, got = _woo_census(monkeypatch, {
        ("shop-a.example", U): _redirect("https://elsewhere.example/.well-known/ucp"),
        ("elsewhere.example", U): _json(UCP_0825),
        ("shop-a.example", W): _raw(400),
    })
    row = got.row("shop-a.example")
    assert (row["ucp"], row["wp"], row["woo"]) == ("redirect_refused", 400, None)


def test_robots_disallowing_wp_json_beside_a_profile_still_settles_nothing(monkeypatch):
    net, got = _woo_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\nDisallow: /wp-json/\n"),
        ("shop-a.example", U): _json(UCP_0825),
        ("shop-a.example", W): _raw(400),
    })
    assert all("wp-json" not in u for u in net.urls())
    assert (got.row("shop-a.example")["wp"], got.row("shop-a.example")["woo"]) == ("robots_disallowed", None)


@pytest.mark.parametrize("fetched,read,woo", [
    ((400, b"{}"), True, False),
    ((400, b"{}"), False, None),
    ((400, None), True, False),
    (("timeout", None), True, None),
    ((403, None), True, None),
    ((404, None), False, False),
])
def test_woo_fields_400_rule(fetched, read, woo):
    got = census.woo_fields(fetched, ucp_profile_read=read)
    assert (got["woo"], got["wc_ucp"]) == (woo, woo)


def test_woo_fields_needs_a_real_true_for_the_400_rule():
    # Only `True` counts: a truthy stand-in (a dict, 1) is not a read profile.
    for stand_in in ({"ok": True}, 1, "yes"):
        assert census.woo_fields((400, None), ucp_profile_read=stand_in)["woo"] is None


# ── --market: the currency a store charges a visitor from where the job runs (2026-12-15) ─────

H, WP = census.HOME_PATH, "/wp-json/wc/store/v1/products"  # WP: the path part of WOO_PRICES_PATH


def _home(currency: Optional[str] = "CAD", rate: Any = "1.0", country: Optional[str] = "CA",
          shop: bool = True, extra: str = "", status: int = 200, content_type: str = "text/html; charset=utf-8",
          **headers: str):
    parts = ["<html><head>"]
    if shop:
        parts.append('<script>Shopify.shop = "shop-a.myshopify.com";')
        if currency is not None:
            parts.append(f"Shopify.currency = {json.dumps({'active': currency, 'rate': rate})};")
        if country is not None:
            parts.append(f'Shopify.country = "{country}";')
        parts.append("</script>")
    parts.append(extra + "</head><body>shop</body></html>")
    return _raw(status, "".join(parts).encode(), content_type=content_type, **headers)


def _market_census(monkeypatch, routes: Dict[Any, Any], domains: str = "shop-a.example",
                   market: str = "CA", woo: bool = False, pin: bool = False):
    net = Net(routes)
    argv = (["--domains", domains] + (["--woo"] if woo else []) + (["--market", market] if market else [])
            + (["--pin-country"] if pin else []))
    return net, _run(monkeypatch, net, argv)


def _plan(got: Run) -> Dict[str, Any]:
    (plan,) = [x for x in got.lines if x.startswith(census.PLAN_PREFIX)]
    return json.loads(plan[len(census.PLAN_PREFIX):])


def _mkt(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: row[k] for k in census.MARKET_KEYS}


def test_without_market_nothing_changes(monkeypatch):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _home()}, market="")
    assert all(r.url.path != "/" for r in net.requests)
    assert list(got.row("shop-a.example")) == [
        "d", "robots", "ucp", "ver", "supported", "svc", "cap", "ph", "keys", "acp", "acp_ver", "acp_cap", "err"]
    assert list(got.summary) == list(SUMMARY_ZERO)
    assert _plan(got) == {"domains": 1, "max_requests": 6, "pace_seconds": 1, "deadline_seconds": 1500}


def test_a_shopify_store_at_its_own_currency_is_domestic(monkeypatch):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _home()})
    assert net.urls() == ["https://shop-a.example/robots.txt", "https://shop-a.example/.well-known/ucp",
                          "https://shop-a.example/.well-known/acp.json", "https://shop-a.example/"]
    row = got.row("shop-a.example")
    assert list(row)[-9:] == list(census.MARKET_KEYS)
    assert _mkt(row) == {"mkt_home": 200, "mkt_loc": None, "plat": "shopify", "cur": "CAD", "rate": "1.0",
                         "seen": "CA", "page_cur": [], "woo_cur": None, "mkt": "domestic"}
    assert row["err"] is None and row["robots"] == "absent"
    assert {k: got.summary[k] for k in ("mkt_domestic", "mkt_converted", "mkt_other", "mkt_unread",
                                        "shopify", "seen_market", "seen_other")} == {
        "mkt_domestic": 1, "mkt_converted": 0, "mkt_other": 0, "mkt_unread": 0,
        "shopify": 1, "seen_market": 1, "seen_other": 0}
    assert _plan(got) == {"domains": 1, "max_requests": 12, "pace_seconds": 1, "deadline_seconds": 1500,
                          "market": "CA", "currency": "CAD"}


@pytest.mark.parametrize("currency,rate,country,kind,seen", [
    ("CAD", "1.36135", "CA", "converted", "seen_market"),   # Shopify's conversion of another base currency
    ("CAD", 1, "CA", "domestic", "seen_market"),            # a number, as some themes write it
    ("USD", "1.0", "US", "other", "seen_other"),            # the job was seen as a US visitor
    ("CAD", "1e3", None, "unread", None),                   # a rate that is not a plain number is not read,
    ("CAD", None, "CA", "unread", "seen_market"),           # nor a missing one, nor 0: CAD, but domestic or
    ("CAD", "0", "CA", "unread", "seen_market"),            # converted cannot be told (review of 2026-12-15)
    ("USD", "1e3", "US", "other", "seen_other"),            # another currency is other whatever its rate
    (None, "1.0", "CA", "unread", "seen_market"),
])
def test_how_a_shopify_page_is_classed(monkeypatch, currency, rate, country, kind, seen):
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home(currency, rate, country)})
    row = got.row("shop-a.example")
    assert row["mkt"] == kind
    assert got.summary[f"mkt_{kind}"] == 1
    if seen:
        assert got.summary[seen] == 1
    else:
        assert got.summary["seen_market"] == got.summary["seen_other"] == 0
    if rate in ("1e3", None):
        assert row["rate"] is None
    if currency == "CAD" and kind == "unread":
        assert row["cur"] == "CAD"  # the currency read is still printed


def test_a_page_that_is_not_shopify_is_unread_but_its_price_currencies_are_listed(monkeypatch):
    extra = ('<meta property="og:price:currency" content="CAD"><script type="application/ld+json">'
             '{"offers":[{"priceCurrency":"USD"},{"priceCurrency":"CAD"},{"priceCurrency":"EUR"},'
             '{"priceCurrency":"GBP"},{"priceCurrency":"AUD"},{"priceCurrency":"cad"}]}</script>')
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home(shop=False, extra=extra)})
    row = got.row("shop-a.example")
    assert (row["plat"], row["cur"], row["mkt"]) == (None, None, "unread")
    assert row["page_cur"] == ["USD", "CAD", "EUR", "GBP"]  # distinct, in order, at most four


@pytest.mark.parametrize("meta,expected", [
    ('<meta property="og:price:currency" content="CAD">', ["CAD"]),
    ('<meta content="CAD" property="og:price:currency">', ["CAD"]),    # content first (review of 2026-12-15)
    ("<meta content='CAD' name='og:price:currency'>", ["CAD"]),
    ('<meta content="cad" property="og:price:currency">', []),
    ('<meta content="CAD" property="og:price:amount">', []),
])
def test_og_price_currency_is_read_in_either_attribute_order(monkeypatch, meta, expected):
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home(shop=False, extra=meta)})
    assert got.row("shop-a.example")["page_cur"] == expected


def test_a_market_subfolder_redirect_is_followed_once_and_rebuilt(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect("https://shop-a.example/en-ca/?utm=1#x", status=302),
        ("shop-a.example", "/en-ca/"): _home(),
    })
    # Asked as the redirect wrote it, trailing slash kept (a store that serves only "/en-ca/" would
    # otherwise answer "/en-ca" with a second redirect, refused); query and fragment dropped.
    assert net.urls()[-2:] == ["https://shop-a.example/", "https://shop-a.example/en-ca/"]
    assert _mkt(got.row("shop-a.example"))["mkt_loc"] == "en-ca"
    assert got.row("shop-a.example")["mkt"] == "domestic"


@pytest.mark.parametrize("location,asked", [
    ("/en-ca", "https://shop-a.example/en-ca"),
    ("/en-ca/", "https://shop-a.example/en-ca/"),
    ("/fr-ca/?country=CA", "https://shop-a.example/fr-ca/"),
    ("/ca", "https://shop-a.example/ca"),
])
def test_a_relative_subfolder_redirect_is_this_hosts_and_is_followed(monkeypatch, location, asked):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect(location),
        ("shop-a.example", asked.split("shop-a.example", 1)[1]): _home(),
    })
    assert net.urls()[-2:] == ["https://shop-a.example/", asked]
    assert got.row("shop-a.example")["mkt"] == "domestic"
    assert got.row("shop-a.example")["mkt_loc"] == asked.rstrip("/").rsplit("/", 1)[1]


def test_the_www_sibling_root_is_followed_after_its_own_robots(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect("https://www.shop-a.example/"),
        ("www.shop-a.example", H): _home(),
    })
    # The row read shop-a.example's robots.txt; the sibling's is read before its home page.
    assert net.urls()[-3:] == ["https://shop-a.example/", "https://www.shop-a.example/robots.txt",
                               "https://www.shop-a.example/"]
    assert got.row("shop-a.example")["mkt"] == "domestic"


@pytest.mark.parametrize("sibling_robots,location,code", [
    (_robots("User-agent: *\nDisallow: /$\n"), "https://www.shop-a.example/", "robots_disallowed"),
    (_robots("User-agent: *\nDisallow: /en-ca\n"), "https://www.shop-a.example/en-ca", "robots_disallowed"),
    (_raw(500), "https://www.shop-a.example/", "robots_unavailable"),
    (_redirect("https://elsewhere.example/robots.txt"), "https://www.shop-a.example/en-ca/", "robots_unavailable"),
])
def test_the_siblings_robots_decide_its_home_page(monkeypatch, sibling_robots, location, code):
    # shop-a.example's own robots.txt allows everything (404); the sibling's does not, or cannot be read.
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect(location),
        ("www.shop-a.example", R): sibling_robots,
        ("www.shop-a.example", H): _home(), ("www.shop-a.example", "/en-ca"): _home(),
        ("www.shop-a.example", "/en-ca/"): _home(),
    })
    assert "https://www.shop-a.example/robots.txt" in net.urls()
    assert net.urls()[-1] != location
    assert all(u != location for u in net.urls())
    assert (got.row("shop-a.example")["mkt_home"], got.row("shop-a.example")["mkt"]) == (code, "unread")


def test_a_hop_to_the_host_whose_robots_the_row_read_reads_none_again(monkeypatch):
    # robots.txt redirected to www, so www answered it for both names: www's home page redirecting to
    # the apex asks for no robots.txt again, and neither does a subfolder on the same host.
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _redirect("https://www.shop-a.example/robots.txt"),
        ("www.shop-a.example", R): _robots("User-agent: *\nAllow: /\n"),
        ("www.shop-a.example", H): _redirect("https://shop-a.example/en-ca"),
        ("shop-a.example", "/en-ca"): _home(),
    })
    assert sum(1 for u in net.urls() if u.endswith("/robots.txt")) == 2  # the first and its one hop
    assert net.urls()[-2:] == ["https://www.shop-a.example/", "https://shop-a.example/en-ca"]
    assert got.row("shop-a.example")["mkt"] == "domestic"
    net, _ = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect("/en-ca"), ("shop-a.example", "/en-ca"): _home()})
    assert sum(1 for u in net.urls() if u.endswith("/robots.txt")) == 1
    # ...and www, which answered robots.txt, redirecting to its own subfolder reads none again either.
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _redirect("https://www.shop-a.example/robots.txt"),
        ("www.shop-a.example", R): _robots("User-agent: *\nAllow: /\n"),
        ("www.shop-a.example", H): _redirect("/en-ca/"),
        ("www.shop-a.example", "/en-ca/"): _home(),
    })
    assert sum(1 for u in net.urls() if u.endswith("/robots.txt")) == 2
    assert net.urls()[-1] == "https://www.shop-a.example/en-ca/"
    assert got.row("shop-a.example")["mkt"] == "domestic"


def test_the_siblings_robots_at_the_deadline_asks_nothing_more(monkeypatch):
    net = Net({("www.shop-a.example", H): _home()})

    def home_then_late(request: httpx.Request) -> httpx.Response:
        net.now += 10_000  # the deadline passes while the first home page answers
        return _redirect("https://www.shop-a.example/")(request)

    net.routes[("shop-a.example", H)] = home_then_late
    monkeypatch.setenv(census.FLAG, "on")
    lines: List[str] = []
    census.main(["--domains", "shop-a.example", "--market", "CA"], out=lines.append, **net.seams())
    row = Run(0, lines).row("shop-a.example")
    assert "https://www.shop-a.example/robots.txt" not in net.urls()
    assert "https://www.shop-a.example/" not in net.urls()
    assert (row["mkt_home"], row["mkt"]) == (None, "unread")


@pytest.mark.parametrize("location", [
    "https://other-shop.example/en-ca", "http://shop-a.example/en-ca", "https://shop-a.example:8443/en-ca",
    "https://shop-a.example/collections/all", "https://shop-a.example/en-ca/collections",
    "https://shop-a.example/EN-CA", "https://shop-a.example/en_ca", "https://shop-a.example/",
    "https://shop-a.example/cart", "//shop-a.example/en-ca", "", "https://user@other.example/en-ca",
    "/", "/cart", "/en-ca/collections", "en-ca", "/EN-CA", "/en-ca//", "//other.example/en-ca", "///en-ca",
])
def test_any_other_home_redirect_is_refused_and_not_requested(monkeypatch, location):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _redirect(location)})
    assert sum(1 for r in net.requests if r.url.path not in (R, U, A)) == 1
    assert got.row("shop-a.example")["mkt_home"] == "redirect_refused"
    assert got.row("shop-a.example")["mkt"] == "unread"


@pytest.mark.parametrize("location,loc", [
    ("https://shop-a.example/en-us", "en-us"), ("/en-us/", "en-us"), ("/us", "us"), ("/fr", "fr"),
    ("https://www.shop-a.example/en-gb", "en-gb"), ("/ca-fr", "ca-fr"),
])
def test_another_markets_subfolder_is_recorded_and_not_asked(monkeypatch, location, loc):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _redirect(location),
                                            ("shop-a.example", "/" + loc): _home("USD")})
    assert sum(1 for r in net.requests if r.url.path not in (R, U, A)) == 1  # the home page only
    row = got.row("shop-a.example")
    assert (row["mkt_home"], row["mkt_loc"], row["mkt"]) == ("redirect_other_market", loc, "unread")


@pytest.mark.parametrize("location", ["/ca", "/en-ca", "/fr-ca/"])
def test_this_markets_subfolders_are_followed(monkeypatch, location):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _redirect(location),
                                            ("shop-a.example", location): _home()})
    assert net.urls()[-1] == "https://shop-a.example" + location
    assert got.row("shop-a.example")["mkt"] == "domestic"


@pytest.mark.parametrize("second", ["https://www.shop-a.example/en-ca", "https://www.shop-a.example/en-us"])
def test_a_second_redirect_reads_nothing_about_its_target(monkeypatch, second):
    # home -> /en-ca -> www/en-ca: the one hop is spent, so www's robots.txt (which would disallow) is not read,
    # nothing more is asked, and the row says what is true: the redirect was refused (review of 2026-12-15).
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect("/en-ca"),
        ("shop-a.example", "/en-ca"): _redirect(second),
        ("www.shop-a.example", R): _robots("User-agent: *\nDisallow: /\n"),
        ("www.shop-a.example", "/en-ca"): _home(), ("www.shop-a.example", "/en-us"): _home(),
    })
    assert all("www.shop-a.example" not in u for u in net.urls())
    row = got.row("shop-a.example")
    assert (row["mkt_home"], row["mkt_loc"], row["mkt"]) == ("redirect_refused", "en-ca", "unread")


def test_a_second_home_redirect_is_refused(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect("https://shop-a.example/en-ca"),
        ("shop-a.example", "/en-ca"): _redirect("https://shop-a.example/fr-ca"),
        ("shop-a.example", "/fr-ca"): _home(),
    })
    assert "https://shop-a.example/fr-ca" not in net.urls()
    assert got.row("shop-a.example")["mkt_home"] == "redirect_refused"


def test_robots_that_disallow_the_home_page_keep_it_unasked(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\nDisallow: /$\n"), ("shop-a.example", H): _home()})
    assert "https://shop-a.example/" not in net.urls()
    row = got.row("shop-a.example")
    assert (row["robots"], row["mkt_home"], row["mkt"], row["err"]) == ("ok", "robots_disallowed", "unread", None)


def test_robots_that_disallow_the_subfolder_keep_the_hop_unasked(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\nDisallow: /en-ca\n"),
        ("shop-a.example", H): _redirect("https://shop-a.example/en-ca"),
        ("shop-a.example", "/en-ca"): _home(),
    })
    assert "https://shop-a.example/en-ca" not in net.urls()
    assert (got.row("shop-a.example")["mkt_home"], got.row("shop-a.example")["mkt_loc"]) == (
        "robots_disallowed", "en-ca")


@pytest.mark.parametrize("rule,location,asked", [
    ("Disallow: /en-ca/\n", "/en-ca/", False),
    ("Disallow: /en-ca$\n", "/en-ca/", True),   # the path asked is the one robots.txt is asked about
    ("Disallow: /en-ca/\n", "/en-ca", True),
])
def test_robots_is_asked_about_the_subfolder_as_it_will_be_requested(monkeypatch, rule, location, asked):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\n" + rule),
        ("shop-a.example", H): _redirect(location),
        ("shop-a.example", location): _home(),
    })
    assert (("https://shop-a.example" + location) in net.urls()) is asked
    assert got.row("shop-a.example")["mkt_home"] == (200 if asked else "robots_disallowed")


def test_unreadable_robots_asks_no_home_page(monkeypatch):
    net, got = _market_census(monkeypatch, {("shop-a.example", R): _raw(500), ("shop-a.example", H): _home()})
    assert net.urls() == ["https://shop-a.example/robots.txt"]
    assert got.row("shop-a.example")["mkt_home"] == "robots_unavailable"


def test_a_long_home_page_is_cut_at_the_cap_and_still_read(monkeypatch):
    head = (b'<html><head><script>Shopify.shop = "s.myshopify.com"; Shopify.currency = {"active": "CAD", '
            b'"rate": "1.0"}; Shopify.country = "CA";</script></head>')

    class _Long(httpx.AsyncByteStream):
        chunks = 0

        async def __aiter__(self):
            yield head
            while True:
                _Long.chunks += 1
                yield b" " * 8192

    _, got = _market_census(monkeypatch, {("shop-a.example", H): lambda r: httpx.Response(
        200, stream=_Long(), headers={"content-type": "text/html", "content-length": str(10 * census.MAX_BODY_BYTES)})})
    assert got.row("shop-a.example")["mkt"] == "domestic"
    assert _Long.chunks <= 34  # stopped at the cap, not at the end


@pytest.mark.parametrize("content_type", ["application/json", "text/plain", ""])
def test_a_home_page_not_served_as_html_is_not_read(monkeypatch, content_type):
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home(content_type=content_type)})
    assert (got.row("shop-a.example")["mkt_home"], got.row("shop-a.example")["mkt"]) == ("not_html", "unread")


def test_home_requests_ask_for_html_and_send_no_cookie_on_the_hop(monkeypatch):
    net, _ = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect("https://shop-a.example/en-ca", set_cookie="localization=CA; Path=/"),
        ("shop-a.example", "/en-ca"): _home(),
    })
    homes = [r for r in net.requests if r.url.path in ("/", "/en-ca")]
    assert [r.headers["accept"] for r in homes] == ["text/html", "text/html"]
    assert all("cookie" not in r.headers for r in net.requests)


def test_with_woo_a_store_api_product_gives_the_currency(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", W): _json(WP_WOO),
        ("shop-a.example", H): _home(shop=False),
        ("shop-a.example", WP): _json([{"id": 7, "prices": {"currency_code": "CAD", "price": "1999"}}]),
    }, woo=True)
    assert net.urls()[-1] == "https://shop-a.example/wp-json/wc/store/v1/products?per_page=1&_fields=prices"
    assert _mkt(got.row("shop-a.example")) == {
        "mkt_home": 200, "mkt_loc": None, "plat": "woocommerce", "cur": "CAD", "rate": None, "seen": None,
        "page_cur": [], "woo_cur": "CAD", "mkt": "domestic"}
    assert _plan(got)["max_requests"] == 14


@pytest.mark.parametrize("woo,wp_route", [(False, _json(WP_WOO)), (True, _raw(404))])
def test_the_store_api_is_asked_only_with_woo_on_a_store_that_lists_it(monkeypatch, woo, wp_route):
    net, got = _market_census(monkeypatch, {("shop-a.example", W): wp_route, ("shop-a.example", H): _home(shop=False),
                                            ("shop-a.example", WP): _json([{"prices": {"currency_code": "CAD"}}])},
                              woo=woo)
    assert all("/wc/store/" not in u for u in net.urls())
    assert got.row("shop-a.example")["woo_cur"] is None


@pytest.mark.parametrize("doc,expected", [
    ([{"prices": {"currency_code": "CAD"}}], "CAD"), ([], None), ({"prices": {"currency_code": "CAD"}}, None),
    ([{"prices": {"currency_code": "cad"}}], None), ([{"prices": "CAD"}], None), ([7], None),
    (b"[", None), (b"\xff", None), (None, None),
])
def test_the_store_api_parser(doc, expected):
    raw = doc if isinstance(doc, (bytes, type(None))) else json.dumps(doc).encode()
    assert census.parse_woo_prices(raw) == expected


@pytest.mark.parametrize("body", [None, b"", b"\xff\xfe", "text", 7,
                                  b"Shopify.currency = {not json};Shopify.country = 'ca';",
                                  b'Shopify.currency = {"active": ["CAD"], "rate": {}};'])
def test_the_home_parser_never_raises(body):
    facts = census.parse_home(body)
    assert set(facts) == {"plat", "cur", "rate", "seen", "page_cur"}
    assert facts["cur"] is None and facts["seen"] is None


@pytest.mark.parametrize("market", ["XX", "usa", "C A", "ﬁ"])
def test_a_market_the_registry_does_not_list_is_refused_before_any_request(monkeypatch, market):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _home()}, market=market)
    assert net.requests == [] and net.resolved == []
    assert got.code == census.EXIT_REFUSED
    assert any(x.startswith(f"{census.REFUSED_PREFIX}bad_market") for x in got.lines)


def test_market_with_store_is_refused_before_anything_is_read(monkeypatch):
    net = Net({("shop-a.example", H): _home()})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example", "--market", "CA", "--store"])
    assert net.requests == [] and net.resolved == []
    assert got.code == census.EXIT_REFUSED
    assert got.lines == [f"{census.REFUSED_PREFIX}market_with_store --market is a measure and is not taken with "
                         "--store; nothing was read"]


def test_a_lower_case_market_is_its_registry_entry(monkeypatch):
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home("SGD", "1.0", "SG")}, market="sg")
    assert _plan(got)["market"] == "SG" and _plan(got)["currency"] == "SGD"
    assert got.row("shop-a.example")["mkt"] == "domestic" and got.summary["seen_market"] == 1


def test_every_row_has_the_market_keys_even_an_invalid_domain_and_a_deadline(monkeypatch):
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home()}, domains="shop-a.example,not a host")
    assert all(set(census.MARKET_KEYS) <= set(r) for r in got.rows)
    assert sum(got.summary[f"mkt_{k}"] for k in ("domestic", "converted", "other", "unread")) == len(got.rows)
    net = Net({("shop-a.example", H): _home()})
    monkeypatch.setenv(census.FLAG, "on")
    lines: List[str] = []
    census.main(["--domains", "shop-a.example", "--market", "CA", "--deadline-seconds", "0.5"],
                out=lines.append, **net.seams(sleep=_big_sleep(net)))
    deadline_row = Run(0, lines).row("shop-a.example")
    assert deadline_row["mkt"] == "unread" and deadline_row["err"] == census.CODE_DEADLINE


def _big_sleep(net: Net):
    async def sleep(seconds: float) -> None:
        net.sleeps.append(seconds)
        net.now += 10

    return sleep


def test_the_home_url_builder_takes_the_root_and_market_subfolders_only():
    assert census.home_url("shop-a.example") == "https://shop-a.example/"
    assert census.home_url("shop-a.example", "fr-ca") == "https://shop-a.example/fr-ca"
    assert census.home_url("shop-a.example", "fr-ca", True) == "https://shop-a.example/fr-ca/"
    assert census.home_url("shop-a.example", "fr-ca", "yes") == "https://shop-a.example/fr-ca"  # only True
    for locale in ("en-ca/x", "EN-CA", "en_ca", "..", "en-ca?x=1", "", "eng", "e"):
        with pytest.raises(ValueError):
            census.home_url("shop-a.example", locale)
    with pytest.raises(ValueError):
        census.home_url("shop-a.example/x")
    with pytest.raises(ValueError):
        census.well_known_url("shop-a.example", census.HOME_PATH)
    assert census.well_known_url("shop-a.example", census.WOO_PRICES_PATH) == (
        "https://shop-a.example/wp-json/wc/store/v1/products?per_page=1&_fields=prices")


def test_market_keys_never_touch_the_stored_fact(monkeypatch):
    plain = census.checkout_check({**census.empty_row("shop-a.example"), "ucp": 404, "acp": 404})
    marked = census.checkout_check({**census.empty_row("shop-a.example"), "ucp": 404, "acp": 404,
                                    "mkt": "domestic", "cur": "CAD", "plat": "shopify"})
    assert plain == marked


# ── --pin-country: the home page asked as /?country=<market> (2026-12-15) ─────────────────────


def test_a_pinned_run_asks_the_home_page_with_the_country_and_says_so_in_the_plan(monkeypatch):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _home()}, pin=True)
    homes = [r for r in net.requests if r.url.path == "/"]
    assert [str(r.url) for r in homes] == ["https://shop-a.example/?country=CA"]
    assert all("cookie" not in {k.lower() for k in r.headers} for r in net.requests)
    assert all(r.method == "GET" for r in net.requests)
    plan = _plan(got)
    assert (plan["market"], plan["currency"], plan["pin"]) == ("CA", "CAD", "CA")
    assert plan["max_requests"] == _plan(_market_census(monkeypatch, {}, pin=False)[1])["max_requests"]
    assert got.row("shop-a.example")["mkt"] == "domestic" and got.summary["seen_market"] == 1


def test_an_unpinned_market_run_asks_the_bare_root_and_has_no_pin(monkeypatch):
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _home()})
    assert "https://shop-a.example/" in net.urls()
    assert not any("country=" in u for u in net.urls())
    assert "pin" not in _plan(got)


@pytest.mark.parametrize("location,asked", [
    ("/en-ca", "https://shop-a.example/en-ca?country=CA"),
    ("https://shop-a.example/en-ca/?country=CA&utm=1", "https://shop-a.example/en-ca/?country=CA"),
    ("https://www.shop-a.example/", "https://www.shop-a.example/?country=CA"),
])
def test_the_pinned_hop_carries_the_country_too(monkeypatch, location, asked):
    path = asked.split(".example", 1)[1].split("?", 1)[0]
    host = asked.split("//", 1)[1].split("/", 1)[0]
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", H): _redirect(location), (host, path): _home()}, pin=True)
    assert net.urls()[-1] == asked
    assert got.row("shop-a.example")["mkt_home"] == 200


def test_a_pinned_page_that_redirects_to_its_own_bare_root_is_refused(monkeypatch):
    # A store that drops the query by sending the visitor back to "/" (with a cookie we never send)
    # is a loop: recorded, not followed.
    net, got = _market_census(monkeypatch, {("shop-a.example", H): _redirect("/")}, pin=True)
    assert [u for u in net.urls() if "robots" not in u and "well-known" not in u] == [
        "https://shop-a.example/?country=CA"]
    assert got.row("shop-a.example")["mkt_home"] == "redirect_refused"


@pytest.mark.parametrize("rule,asked", [
    ("Disallow: /*?country=\n", False),
    ("Disallow: /*country=\n", False),
    ("Disallow: /$\n", True),          # the bare root only: "/?country=CA" is another path
    ("Disallow: /cart\n", True),
])
def test_robots_is_asked_about_the_pinned_path_with_its_query(monkeypatch, rule, asked):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\n" + rule), ("shop-a.example", H): _home()}, pin=True)
    assert ("https://shop-a.example/?country=CA" in net.urls()) is asked
    assert got.row("shop-a.example")["mkt_home"] == (200 if asked else "robots_disallowed")


def test_robots_is_asked_about_the_pinned_hop_with_its_query(monkeypatch):
    net, got = _market_census(monkeypatch, {
        ("shop-a.example", R): _robots("User-agent: *\nDisallow: /en-ca?country=\n"),
        ("shop-a.example", H): _redirect("/en-ca"),
        ("shop-a.example", "/en-ca"): _home(),
    }, pin=True)
    assert not any("/en-ca" in u for u in net.urls())
    assert (got.row("shop-a.example")["mkt_home"], got.row("shop-a.example")["mkt_loc"]) == (
        "robots_disallowed", "en-ca")


def test_pin_without_market_is_refused_before_anything_is_read(monkeypatch):
    net = Net({("shop-a.example", H): _home()})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example", "--pin-country"])
    assert net.requests == [] and net.resolved == []
    assert got.code == census.EXIT_REFUSED
    assert got.lines == [f"{census.REFUSED_PREFIX}pin_without_market --pin-country is taken only with --market; "
                         "nothing was read"]


def test_pin_with_store_is_refused_before_anything_is_read(monkeypatch):
    net = Net({("shop-a.example", H): _home()})
    got = _run(monkeypatch, net, ["--domains", "shop-a.example", "--market", "CA", "--pin-country", "--store"])
    assert net.requests == [] and net.resolved == []
    assert got.code == census.EXIT_REFUSED


def test_a_pinned_store_that_does_not_serve_the_market_is_seen_elsewhere(monkeypatch):
    _, got = _market_census(monkeypatch, {("shop-a.example", H): _home("USD", "1.0", "US")}, pin=True)
    row = got.row("shop-a.example")
    assert (row["seen"], row["cur"], row["mkt"]) == ("US", "USD", "other")
    assert got.summary["seen_other"] == 1


def test_the_home_path_builder_pins_only_a_two_letter_country():
    assert census.home_path() == "/"
    assert census.home_path(None, False, "CA") == "/?country=CA"
    assert census.home_path("en-ca", False, "CA") == "/en-ca?country=CA"
    assert census.home_path("en-ca", True, "CA") == "/en-ca/?country=CA"
    assert census.home_url("shop-a.example", None, False, "CA") == "https://shop-a.example/?country=CA"
    for bad in ("ca", "CAN", "C", "", "C&", "CA&x=1", "ＣＡ", 1):
        with pytest.raises(ValueError):
            census.home_path(None, False, bad)


def test_run_refuses_a_pin_without_a_market():
    with pytest.raises(ValueError):
        asyncio.run(census.run([], out=lambda _: None, pin_country=True))
