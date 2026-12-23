"""jobs/store_support_contact_check: how many stores publish a customer service contact.

The job is driven through its own entry point (`main`) against a fake network: an httpx MockTransport under the
job's real guard, robots, pacing and politeness layers, with an injected resolver, clock and sleep. No socket is
opened, no name is resolved, no database is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

from jobs import store_support_contact_check as job
from services import crawl_identity, crawl_ip_throttle, crawl_politeness, shopify_edge_pacer

A, B = "shop-a.example", "shop-b.example"
CONTACT_POLICY, REFUND_POLICY = job.PAGES["policy_contact"], job.PAGES["policy_refund"]
SHOPIFY = {"x-shopid": "1"}


class _Body(httpx.AsyncByteStream):
    """An unread body, as a real server's is."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        for start in range(0, len(self.data), 8192):
            yield self.data[start:start + 8192]


def answer(status: int = 200, body: str = "", **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    fixed = {"content-type": "text/html; charset=utf-8", **{k.replace("_", "-"): v for k, v in headers.items()}}
    return lambda request: httpx.Response(status, stream=_Body(body.encode()), headers=fixed)


def page(body: str, **headers: str):
    return answer(200, f"<html><body>{body}</body></html>", **headers)


def shopify(body: str, status: int = 200):
    return answer(status, f"<html><body>{body}</body></html>", x_shopid="1")


def redirect(location: str, status: int = 301, **headers: str):
    return answer(status, "", location=location, **headers)


ROBOTS_OPEN = answer(200, "User-agent: *\nDisallow: /cart\n", content_type="text/plain")


class Net:
    """Routes keyed by (host, path). robots.txt is open unless a test says otherwise; any other path is a 404."""

    def __init__(self, routes: Optional[Dict[Any, Any]] = None, private: Any = ()) -> None:
        self.routes = {k if isinstance(k, tuple) else (A, k): v for k, v in (routes or {}).items()}
        self.private = set(private)
        self.requests: List[httpx.Request] = []
        self.at: List[float] = []
        self.shared_slots = 0
        self.now = 1000.0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.at.append(self.now)
        path = request.url.path
        found = self.routes.get((request.url.host, path), ROBOTS_OPEN if path == "/robots.txt" else answer(404))
        if isinstance(found, BaseException):
            raise found
        return found(request)

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    async def shared_slot(self, *, max_wait: Optional[float] = None) -> float:
        self.shared_slots += 1
        return 0.0

    def pages(self, host: str = A) -> List[str]:
        return [r.url.path for r in self.requests if r.url.host == host and r.url.path != "/robots.txt"]


class Run:
    def __init__(self, code: int, lines: List[str]) -> None:
        self.code, self.lines = code, lines
        self.rows = [json.loads(x[len(job.ROW_PREFIX):]) for x in lines if x.startswith(job.ROW_PREFIX)]
        sums = [json.loads(x[len(job.SUM_PREFIX):]) for x in lines if x.startswith(job.SUM_PREFIX)]
        self.sum = sums[0] if sums else None

    @property
    def row(self) -> Dict[str, Any]:
        (only,) = self.rows
        return only


@asynccontextmanager
async def _db():
    yield


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(job.FLAG, "on")
    monkeypatch.setenv(job.CLOUD_JOB_ENV, "a-job")
    monkeypatch.setenv("CRAWL_SHOPIFY_EDGE_PACER_ENABLED", "true")
    monkeypatch.setenv("CRAWL_MIN_INTERVAL_SECONDS", "0")
    for name in ("CRAWL_ROBOTS_ENABLED", "CRAWL_WEB_BOT_AUTH_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for mod in (crawl_politeness, shopify_edge_pacer, crawl_ip_throttle):
        mod.reset_for_tests()
    yield
    for mod in (crawl_politeness, shopify_edge_pacer, crawl_ip_throttle):
        mod.reset_for_tests()


@pytest.fixture
def check(monkeypatch):
    def go(net: Net, *argv: str, **seams: Any) -> Run:
        monkeypatch.setattr(shopify_edge_pacer, "acquire", net.shared_slot)
        lines: List[str] = []
        seams = {"database": _db, "transport_factory": lambda: httpx.MockTransport(net.handler),
                 "resolver": lambda host: host not in net.private, "clock": lambda: net.now, "sleep": net.sleep, **seams}
        return Run(job.main(list(argv) or ["--domains", A], out=lines.append, **seams), lines)

    return go


# ── when it may run at all ──────────────────────────────────────────────────────────────────────────────────


def test_off_by_default_reads_nothing(monkeypatch, check):
    monkeypatch.delenv(job.FLAG)
    net = Net()
    ran = check(net, "--no-such-argument")
    assert (ran.code, ran.lines, net.requests) == (0, [job.DISABLED_LINE], [])


@pytest.mark.parametrize("env, value, why", [
    (job.CLOUD_JOB_ENV, None, "not_a_cloud_job"),
    ("CRAWL_SHOPIFY_EDGE_PACER_ENABLED", None, "shared_pacer_off"),
    ("CRAWL_ROBOTS_ENABLED", "false", "robots_off"),
])
def test_refuses_outside_the_crawl_job(monkeypatch, check, env, value, why):
    monkeypatch.delenv(env, raising=False) if value is None else monkeypatch.setenv(env, value)
    net = Net()
    ran = check(net)
    assert ran.code == job.EXIT_REFUSED and net.requests == []
    assert ran.lines[0].startswith(job.REFUSED_PREFIX + why) and len(ran.lines) == 1


@pytest.mark.parametrize("argv, why", [
    ([], "sources"),
    (["--domains", A, "--from-directory"], "sources"),
    (["--domains", A, "--budget-seconds", "0"], "bad_budget"),
    (["--domains", A, "--budget-seconds", "nan"], "bad_budget"),
    (["--domains", A, "--sample", "0"], "bad_sample"),
    (["--domains", A, "--sample", "301"], "bad_sample"),
    (["--domains-file", "/nonexistent/list"], "domains_file_unreadable"),
    (["--domains", ",".join(f"s{n}.example" for n in range(301))], "too_many_domains"),
])
def test_refuses_bad_arguments(check, argv, why):
    net = Net()
    ran = check(net, *(argv or ["--budget-seconds", "10"]))
    assert ran.code == job.EXIT_REFUSED and net.requests == []
    assert ran.lines == [ran.lines[0]] and ran.lines[0].startswith(job.REFUSED_PREFIX + why)


def test_refuses_without_the_database_and_with_an_unreadable_directory(check):
    @asynccontextmanager
    async def down():
        raise OSError("no")
        yield

    async def unreadable():
        raise RuntimeError("no")

    net = Net()
    assert check(net, database=down).lines[0].startswith(job.REFUSED_PREFIX + "database_unavailable error_type=OSError")
    ran = check(net, "--from-directory", directory=unreadable)
    assert ran.code == job.EXIT_REFUSED and "directory_unreadable" in ran.lines[0] and net.requests == []


def test_the_directory_is_sampled_the_same_way_every_time(check):
    async def directory():
        return [f"s{n}.example" for n in range(400)] + ["not a host"]

    first = check(Net(), "--from-directory", "--sample", "7", directory=directory)
    crawl_politeness.reset_for_tests()
    again = check(Net(), "--from-directory", "--sample", "7", directory=directory)
    names = [r["d"] for r in first.rows]
    assert first.code == 0 and len(set(names)) == 7 and names == [r["d"] for r in again.rows]
    # no order a name could bias: neither end of the alphabet, nor of the list as it came
    everything = [f"s{n}.example" for n in range(400)]
    for order in (sorted(everything), everything):
        places = [order.index(n) for n in names]
        assert min(places) < 200 < max(places) and places not in (sorted(places), sorted(places, reverse=True))


# ── what it asks, and how ───────────────────────────────────────────────────────────────────────────────────


def test_a_shopify_store_with_a_contact_policy(check):
    net = Net({CONTACT_POLICY: shopify("<p>Trade name: A</p><p>Email: Support@Shop-A.example</p>"),
               REFUND_POLICY: shopify('Write to <a href="mailto:support@shop-a.example?subject=x">us</a>')})
    ran = check(net)
    assert ran.code == 0 and ran.lines[-1] == job.DONE_LINE
    assert ran.row == {
        "d": A, "out": "email", "shopify": True, "pages": {"policy_contact": 200, "policy_refund": 200},
        "email": {"page": "policy_contact", "dom": "own", "role": "support", "how": "text"},
        "agree": True, "returns_page": True, "phone": False, "form": False, "hidden": False, "followed": False,
        "err": None}
    assert [r.url.path for r in net.requests] == ["/robots.txt", CONTACT_POLICY, REFUND_POLICY]


def test_no_address_is_ever_printed_or_logged(check, caplog, capsys):
    caplog.set_level("DEBUG")
    net = Net({CONTACT_POLICY: shopify("jane.roe@shop-a.example and zoe@agency.example tel +1 555 0100")})
    ran = check(net)
    printed = capsys.readouterr()
    text = "\n".join([*ran.lines, caplog.text, printed.out, printed.err]).lower()
    assert ran.row["out"] == "email"
    assert not any(leak in text for leak in ("@", "jane", "roe", "zoe", "agency", "0100"))


def test_every_request_is_paced_shared_declared_and_cookieless(check):
    cookie = {"set_cookie": "session=1; Path=/"}
    net = Net({CONTACT_POLICY: answer(404, "", x_shopid="1", **cookie), REFUND_POLICY: page("none", **cookie),
               "/pages/contact": page("none", **cookie)})
    check(net, "--domains", f"{A},{B}")
    assert len(net.requests) > 6
    assert net.shared_slots == len(net.requests)
    assert all(b - a >= 1.5 for a, b in zip(net.at, net.at[1:]))
    for request in net.requests:
        assert request.method == "GET" and request.url.scheme == "https" and not request.url.query
        assert request.headers["user-agent"] == crawl_identity.DECLARED_USER_AGENT
        assert "cookie" not in request.headers


def test_a_page_is_asked_uncompressed_and_cut_at_the_cap(monkeypatch, check):
    monkeypatch.setattr(job, "MAX_BODY_BYTES", 20_000)
    net = Net({CONTACT_POLICY: shopify("x" * 30_000 + " support@shop-a.example"), REFUND_POLICY: shopify("help@shop-a.example" + " x" * 30_000)})
    ran = check(net)
    assert ran.row["email"]["page"] == "policy_refund"
    assert {r.headers["accept-encoding"] for r in net.requests} == {"identity"}


def test_a_long_page_is_not_downloaded_past_the_cap(monkeypatch, check):
    sent: List[int] = []

    class Long(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(60):
                sent.append(65536)
                yield b"x" * 65536

    monkeypatch.setattr(job, "MAX_BODY_BYTES", 100_000)
    check(Net({CONTACT_POLICY: lambda request: httpx.Response(200, stream=Long(), headers={"content-type": "text/html"})}))
    assert 0 < sum(sent) <= 4 * 65536


def test_a_page_that_trickles_in_is_given_up(monkeypatch, check):
    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(300):
                yield b"x"
                await asyncio.sleep(0.01)

    monkeypatch.setattr(job, "TOTAL_TIMEOUT_S", 0.3)
    net = Net({CONTACT_POLICY: lambda request: httpx.Response(200, stream=Trickle(), headers={"content-type": "text/html"})})
    assert check(net).row["err"] == "timeout"


def test_an_internationalised_store_name(check):
    store = "xn--mnchen-3ya.example"
    net = Net({("münchen.example", CONTACT_POLICY): shopify(f"support@{store}")})
    ran = check(net, "--domains", store)
    assert ran.row["out"] == "email" and {r.url.raw_host.decode() for r in net.requests} == {store}


@pytest.mark.parametrize("url", ["http://shop-a.example/robots.txt", "https://shop-a.example:8443/robots.txt",
                                 "https://127.0.0.1/robots.txt", "https://localhost/robots.txt"])
def test_the_guard_sends_nothing_but_https_to_a_public_name(url):
    sent: List[Any] = []
    guard = job.GuardedTransport(httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)), lambda host: True)
    with pytest.raises(httpx.UnsupportedProtocol):
        asyncio.run(guard.handle_async_request(httpx.Request("GET", url)))
    assert sent == []


def test_a_store_that_is_not_shopify_is_asked_its_own_contact_pages(check):
    net = Net({"/contact-us": page("<form><textarea></textarea></form>")})
    ran = check(net)
    assert net.pages() == [CONTACT_POLICY, "/contact", "/contact-us", "/pages/contact"]
    assert (ran.row["out"], ran.row["shopify"], ran.row["returns_page"]) == ("form", False, None)


def test_the_refund_policy_is_asked_when_a_headless_shop_has_the_contact_policy(check):
    net = Net({CONTACT_POLICY: page("no address")})
    ran = check(net)
    assert net.pages()[:2] == [CONTACT_POLICY, REFUND_POLICY] and ran.row["returns_page"] is False


def test_contact_pages_are_asked_only_until_a_usable_address(check):
    net = Net({CONTACT_POLICY: shopify("ops@parent-company.example"), "/pages/contact": shopify("hello@shop-a.example"),
               "/pages/contact-us": shopify("support@shop-a.example")})
    ran = check(net)
    assert net.pages() == [CONTACT_POLICY, REFUND_POLICY, "/pages/contact"]
    assert ran.row["email"] == {"page": "pages_contact", "dom": "own", "role": "general", "how": "text"}
    assert ran.row["agree"] is None


def test_two_policy_pages_that_name_different_addresses(check):
    net = Net({CONTACT_POLICY: shopify("info@shop-a.example"), REFUND_POLICY: shopify("returns@shop-a.example")})
    ran = check(net)
    assert ran.row["agree"] is False and (ran.sum["agree"], ran.sum["disagree"]) == (0, 1)
    crawl_politeness.reset_for_tests()
    # they agree when they share one, even if each page's best is another
    both = {CONTACT_POLICY: shopify("info@shop-a.example"), REFUND_POLICY: shopify("returns@shop-a.example info@shop-a.example")}
    assert check(Net(both)).row["agree"] is True


# ── robots.txt and refusals ─────────────────────────────────────────────────────────────────────────────────


CLOSED_POLICIES = answer(200, "User-agent: *\nDisallow: /policies/\n", content_type="text/plain")


def test_a_page_robots_txt_closes_is_never_asked(check):
    net = Net({"/robots.txt": CLOSED_POLICIES, "/pages/contact": shopify("help@shop-a.example")})
    ran = check(net)
    assert not any(p.startswith("/policies") for p in net.pages())
    assert ran.row["pages"]["policy_contact"] == ran.row["pages"]["policy_refund"] == "robots_disallowed"
    assert (ran.row["out"], ran.row["returns_page"], ran.row["err"]) == ("email", None, None)


def test_stores_that_close_their_policy_pages_stay_in_the_count(check):
    """Ten Shopify stores, three with an address on /pages/contact: 3 of 10, not 3 of 3."""
    stores = [f"s{n}.example" for n in range(10)]
    form = shopify("<form><textarea></textarea></form>")
    net = Net({(s, "/robots.txt"): CLOSED_POLICIES for s in stores}
              | {(s, "/contact"): shopify("", 404) for s in stores}
              | {(s, "/pages/contact"): shopify(f"help@{s}") if n < 3 else form for n, s in enumerate(stores)})
    total = check(net, "--domains", ",".join(stores)).sum
    assert (total["asked"], total["answered"], total["email"], total["form"], total["unread"]) == (10, 10, 3, 7, 0)


def test_a_shopify_store_is_recognised_after_a_closed_policy_page(check):
    net = Net({"/robots.txt": CLOSED_POLICIES, "/contact": shopify("", 404), "/pages/contact": shopify("", 404),
               "/pages/contact-us": shopify("help@shop-a.example")})
    ran = check(net)
    assert net.pages() == ["/contact", "/pages/contact", "/pages/contact-us"] and ran.row["out"] == "email"


def test_a_closed_page_and_nothing_else(check):
    assert check(Net({"/robots.txt": CLOSED_POLICIES})).row["out"] == "closed"


class _Breaks(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"User-agent: *\n"
        raise httpx.ReadError("reset")


class _Endless(httpx.AsyncByteStream):
    sent = 0

    async def __aiter__(self):
        while True:
            type(self).sent += 65536
            yield b"#" * 65536


@pytest.mark.parametrize("robots", [
    lambda request: httpx.Response(200, stream=_Breaks()), answer(200, "User-agent: *\nDisallow: /", content_encoding="gzip"),
    lambda request: httpx.Response(200, stream=_Endless()),
    redirect("/cart/add?id=1"), redirect("https://sso.example/login?token=1"), redirect("/robots.txt?x=1"),
], ids=["breaks_off", "compressed", "endless", "to_the_cart", "to_a_login", "with_a_query"])
def test_a_robots_txt_not_read_whole_closes_the_store(check, robots):
    _Endless.sent = 0
    net = Net({"/robots.txt": robots, ("sso.example", "/login"): ROBOTS_OPEN, "/cart/add": ROBOTS_OPEN,
               CONTACT_POLICY: shopify("support@shop-a.example")})
    ran = check(net)
    assert ran.row["err"] == "robots_unread" and [str(r.url) for r in net.requests] == [f"https://{A}/robots.txt"]
    assert net.requests[0].headers["accept-encoding"] == "identity"
    assert _Endless.sent <= job.MAX_ROBOTS_BYTES + 2 * 65536


@pytest.mark.parametrize("robots", [
    answer(500), answer(403), redirect("https://loop.example/robots.txt"), httpx.ConnectTimeout("slow")])
def test_an_unread_robots_txt_closes_the_store(check, robots):
    net = Net({"/robots.txt": robots, ("loop.example", "/robots.txt"): redirect("https://loop.example/robots.txt"),
               CONTACT_POLICY: shopify("support@shop-a.example")})
    ran = check(net)
    assert net.pages() == [] and (ran.row["out"], ran.row["err"]) == ("unread", "robots_unread")


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_robots_txt_closes_nothing(check, status):
    ran = check(Net({"/robots.txt": answer(status), CONTACT_POLICY: shopify("support@shop-a.example")}))
    assert ran.row["out"] == "email"


@pytest.mark.parametrize("refusal, code", [
    (answer(401), "401"), (answer(403), "403"), (answer(429), "429"), (answer(500), "500"), (answer(503), "503"),
    (answer(403, "", cf_mitigated="challenge"), "challenge"), (answer(200, "x", cf_mitigated="challenge"), "challenge"),
    (redirect("/password", 302), "locked"), (httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectError("no"), "http_error"),
    (answer(200, "x", content_encoding="br"), "encoded_body"),
])
def test_any_refusal_ends_the_store_without_a_retry(check, refusal, code):
    net = Net({CONTACT_POLICY: refusal, "/contact": page("support@shop-a.example")})
    ran = check(net)
    assert net.pages() == [CONTACT_POLICY]
    assert (ran.row["out"], ran.row["err"], ran.code) == ("unread", code, 0)
    assert ran.sum["unread_why"] == {code: 1} and ran.sum["answered"] == 0


def test_a_refusal_after_an_address_keeps_the_address(check):
    ran = check(Net({CONTACT_POLICY: shopify("support@shop-a.example"), REFUND_POLICY: answer(503)}))
    assert (ran.row["out"], ran.row["err"], ran.row["returns_page"]) == ("email", "503", None)


def test_a_host_that_is_not_public_is_never_asked(check):
    net = Net({CONTACT_POLICY: shopify("support@shop-a.example")}, private=[A])
    assert check(net).row["out"] == "unread" and net.requests == []


def test_a_robots_redirect_to_an_inside_host_is_not_followed(check):
    net = Net({"/robots.txt": redirect("https://inside.example/robots.txt")}, private=["inside.example"])
    assert check(net).row["err"] == "robots_unread"
    assert {r.url.host for r in net.requests} == {A}


def test_five_throttled_stores_end_the_run(check):
    stores = [f"s{n}.example" for n in range(9)]
    net = Net({(s, CONTACT_POLICY): answer(429) for s in stores})
    ran = check(net, "--domains", ",".join(stores))
    assert ran.code == job.EXIT_PARTIAL and ran.sum["stopped"] == "ip_throttled"
    assert [r["out"] for r in ran.rows] == ["unread"] * 5 + ["not_asked"] * 4
    assert {r.url.host for r in net.requests} == set(stores[:5])


@pytest.mark.parametrize("where", ["/robots.txt", CONTACT_POLICY])
def test_eight_stores_that_challenge_us_end_the_run(check, where):
    stores = [f"s{n}.example" for n in range(12)]
    ran = check(Net({(s, where): answer(403, "", cf_mitigated="challenge") for s in stores}), "--domains", ",".join(stores))
    assert ran.code == job.EXIT_PARTIAL and ran.sum["stopped"] == "ip_throttled" and ran.sum["not_asked"] == 4


def test_throttled_stores_far_apart_do_not_end_the_run(monkeypatch, check):
    """The window is two minutes on the breaker's own clock, not the whole run."""
    stores = [f"s{n}.example" for n in range(9)]
    net = Net({(s, CONTACT_POLICY): answer(429) for s in stores})
    monkeypatch.setattr(crawl_ip_throttle, "_now", lambda: net.now * 11)  # each store now takes over 30 s
    assert check(net, "--domains", ",".join(stores)).sum["not_asked"] == 0
    for mod in (crawl_politeness, crawl_ip_throttle):
        mod.reset_for_tests()
    net = Net(net.routes)
    monkeypatch.setattr(crawl_ip_throttle, "_now", lambda: net.now * 7)  # and now about 20 s: five in two minutes
    assert check(net, "--domains", ",".join(stores)).sum["not_asked"] == 4


@pytest.mark.parametrize("budget", [str(n) for n in range(4, 17)])
def test_a_store_the_budget_cut_off_is_not_blamed(check, budget):
    """Whether the refused request was a robots.txt or a page, no store is said to have refused us."""
    ran = check(Net(), "--domains", ",".join(f"s{n}.example" for n in range(9)), "--budget-seconds", budget)
    assert ran.sum["stopped"] == "budget" and set(ran.sum["unread_why"]) <= {"budget"}


def test_the_budget_ends_the_run(check):
    stores = [f"s{n}.example" for n in range(9)]
    net = Net()
    ran = check(net, "--domains", ",".join(stores), "--budget-seconds", "10")
    assert ran.code == job.EXIT_PARTIAL and ran.sum["stopped"] == "budget"
    assert ran.sum["not_asked"] >= 6 and max(net.at) < 1010
    assert ran.sum["requests"] == len(net.requests) <= 7


def test_one_store_that_breaks_the_job_does_not_stop_it(monkeypatch, check):
    real = job.check_store

    async def broken(reader, store, *rest):
        if store == A:
            raise KeyError("bug")
        return await real(reader, store, *rest)

    monkeypatch.setattr(job, "check_store", broken)
    ran = check(Net({(B, CONTACT_POLICY): shopify("support@shop-b.example")}), "--domains", f"{A},bad host,{B}")
    assert [r["out"] for r in ran.rows] == ["unread", "invalid", "email"]
    assert ran.rows[0]["err"] == "crashed_KeyError" and ran.rows[1]["d"] is None


# ── redirects ───────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("location, target", [
    ("/pages/contact/", job.Where(A, "", True)),
    (f"https://www.{A}/pages/contact", job.Where(f"www.{A}")),
    (f"//www.{A}/pages/contact", job.Where(f"www.{A}")),
    (f"https://{A}/en-CA/pages/contact?x=1#y", job.Where(A, "/en-CA")),
    (f"https://www.{A}/", job.Where(f"www.{A}")),  # every old address goes to the front of the real host
    (f"http://www.{A}/pages/contact", job.Where(f"www.{A}")),  # rebuilt over https
    ("/", "home"), (f"https://{A}", "home"), ("/en-ca/", "home"), ("/404", "home"), ("/en/not-found.html", "home"),
    ("/password", "locked"), ("https://new-name.example/pages/contact", "other_domain"), ("https://new-name.example", "other_domain"),
    ("/contact", "contact"), ("/pages/contact-us/", "pages_contact_us"),
    ("/pages/help", job.Where(A, path="/pages/help")), ("/en-ca/pages/help-center?a=1#b", job.Where(A, path="/en-ca/pages/help-center")),
    ("https://help.shop-a.example/hc", job.Where("help.shop-a.example", path="/hc")),
    ("https://help.shop-a.example/", job.Where("help.shop-a.example", path="/")),
    ("https://shop-a.test/pages/contact/", job.Where("shop-a.test", "", True)), ("https://www.shop-a.test", job.Where("www.shop-a.test", leads=False)),
    ("https://shop-a.test/pages/customer-service", job.Where("shop-a.test", path="/pages/customer-service")),
    ("https://brand.zendesk.com/hc/en-us", "moved"), ("https://new-name.example/pages/help", "moved"),
    ("https://shop.shop-a.example/", job.Where("shop.shop-a.example", leads=False)), ("https://blog.shop-a.example/", "moved"),
    ("https://us.shop-a.test/pages/contact", job.Where("us.shop-a.test")), ("https://blog.shop-a.test/pages/contact", job.Where("blog.shop-a.test", path="/pages/contact")),
    ("https://the-shop-a.test/pages/contact", "other_domain"), ("https://account.shop-a.example/help", "moved"),
    ("https://checkout.shop-a.example/support", "moved"), ("/sign-in/help", "moved"), ("/myaccount/support", "moved"),
    ("https://help.shop-a.example/access/unauthenticated", "moved"), ("https://help.shop-a.example/oauth/authorize", "moved"),
    ("https://my.shop-a.example/help", "moved"), ("/members/support", "moved"), ("/pages/my-help", job.Where(A, path="/pages/my-help")),
    ("/customer/section/load", "moved"), ("/support/unsubscribe", "moved"), ("/pages/customer-service", job.Where(A, path="/pages/customer-service")),
    ("https://shop-a.test/collections/all", "moved"), ("/pages/skin-care", "moved"),
    ("/pages/about", "moved"), ("/account/login?return_to=/pages/contact", "moved"), ("/account/contact", "moved"), ("/search/help", "moved"),
    ("/pages/order-help", "moved"), ("/pages/help/../cart", "moved"), ("/pages/help%2fme", "moved"),
    ("/a/b/c/d/e/help", "moved"), ("/pages/" + "help-" * 20, "moved"), ("/pages/help.php", "moved"),
    ("https://shop-a.10.0.0.1/pages/contact", "other_domain"), ("https://shop-a.internal/pages/contact", "other_domain"),
    (f"https://{A}:8443/pages/contact", "moved"), (f"https://{A}:bad/", "moved"), ("ftp://shop-a.example/pages/contact", "moved"),
    (f"https://www.{A}.evil.example/pages/contact", "other_domain"), ("pages/contact", "moved"), ("", "moved"), ("https://[", "moved"),
])
def test_redirect_target(location, target):
    assert job.redirect_target(job.Where(A), "pages_contact", location) == target


def test_a_redirect_to_the_same_page_is_followed_under_the_other_hosts_robots(check):
    www = f"www.{A}"
    net = Net({CONTACT_POLICY: redirect(f"https://{www}{CONTACT_POLICY}?utm=1"),
               (www, CONTACT_POLICY): shopify("support@shop-a.example")})
    ran = check(net)
    assert ran.row["out"] == "email"
    assert [(r.url.host, str(r.url.path)) for r in net.requests] == [
        (A, "/robots.txt"), (A, CONTACT_POLICY), (www, "/robots.txt"), (www, CONTACT_POLICY), (www, REFUND_POLICY)]
    crawl_politeness.reset_for_tests()
    closed = Net({**net.routes, (www, "/robots.txt"): answer(200, "User-agent: PivotaAgent\nDisallow: /", content_type="text/plain")})
    assert check(closed).row["out"] == "closed" and closed.pages(www) == []


def test_two_redirects_at_most(check):
    www = f"www.{A}"
    net = Net({CONTACT_POLICY: redirect(f"https://{www}{CONTACT_POLICY}"),
               (www, CONTACT_POLICY): redirect(f"/en{CONTACT_POLICY}"), (www, f"/en{CONTACT_POLICY}"): redirect(f"/fr{CONTACT_POLICY}")})
    assert check(net).row["err"] == "redirect_loop" and net.pages(www) == [CONTACT_POLICY, f"/en{CONTACT_POLICY}"]


def test_a_redirect_to_another_known_page_has_that_page_asked_once(check):
    net = Net({"/contact": redirect("/pages/contact-us"), "/contact-us": redirect("/contact"),
               "/pages/contact-us": page("care@shop-a.example")})
    ran = check(net)
    assert net.pages() == [CONTACT_POLICY, "/contact", "/pages/contact-us"]  # straight to where it points
    assert ran.row["pages"]["contact"] == "other_page" and ran.row["email"]["page"] == "pages_contact_us"


@pytest.mark.parametrize("policy, target", [(CONTACT_POLICY, "/contact-us"), (REFUND_POLICY, "/contact")])
def test_a_policy_page_that_redirects_to_a_contact_page_has_it_asked(check, policy, target):
    net = Net({CONTACT_POLICY: shopify("", 404), policy: redirect(target, x_shopid="1"), target: shopify("support@shop-a.example")})
    assert check(net).row["out"] == "email" and target in net.pages()


def test_pages_that_point_at_each_other_are_each_asked_once(check):
    net = Net({"/contact": redirect("/contact-us"), "/contact-us": redirect("/contact"), "/pages/contact": page("none")})
    assert check(net).row["out"] == "nothing" and net.pages() == [CONTACT_POLICY, "/contact", "/contact-us", "/pages/contact"]


def test_a_page_that_redirects_to_itself_is_unread_but_the_next_is_asked(check):
    routes = {"/contact": redirect("/contact?lang=en"), "/contact-us": page("help@shop-a.example")}
    assert check(Net(routes)).row["out"] == "email"
    crawl_politeness.reset_for_tests()
    ran = check(Net({"/contact": routes["/contact"]}))
    assert (ran.row["out"], ran.row["err"]) == ("unread", "redirect_loop")


NEW = "shop-a.test"


def test_a_store_whose_name_is_a_help_word_is_no_help_site():
    assert job.redirect_target(job.Where("support.example"), "pages_contact", "/collections/all") == "moved"


def test_our_budget_ending_at_a_moved_page_is_our_budget_ending(check):
    net = Net({CONTACT_POLICY: shopify("none", 404), "/pages/contact-us": redirect("https://help.shop-a.example/hc")})
    ran = check(net, "--domains", A, "--budget-seconds", "7")
    assert ran.row["pages"]["pages_contact_us"] == "budget" and ran.code == 3


def test_the_refund_policy_is_never_looked_for_elsewhere():
    assert job.redirect_target(job.Where(A), "policy_refund", "/pages/help") == "moved"


def test_a_store_that_moved_to_its_own_new_domain_is_read_there(check):
    net = Net({CONTACT_POLICY: redirect(f"https://{NEW}{CONTACT_POLICY}"), (NEW, CONTACT_POLICY): shopify("none"),
               REFUND_POLICY: redirect(f"https://{NEW}{REFUND_POLICY}"), "/pages/contact": redirect(f"https://{NEW}/pages/contact"),
               (NEW, "/pages/contact"): shopify(f"help@{NEW}")})
    ran = check(net)
    assert (ran.row["out"], ran.row["err"], ran.row["followed"]) == ("email", None, True)
    assert ran.row["email"] == {"page": "pages_contact", "dom": "brand", "role": "support", "how": "text"}
    assert net.pages() == net.pages(NEW) == [CONTACT_POLICY, REFUND_POLICY, "/pages/contact"]
    assert NEW not in "".join(ran.lines) and '"has_followed":1' in "".join(ran.lines)


def test_the_new_domains_robots_txt_decides(check):
    closed = answer(200, "User-agent: *\nDisallow: /", content_type="text/plain")
    net = Net({CONTACT_POLICY: redirect(f"https://{NEW}/"), (NEW, "/robots.txt"): closed})
    assert check(net).row["out"] in ("closed", "no_page") and net.pages(NEW) == []


def test_a_new_domain_at_a_private_address_is_never_asked(check):
    net = Net({CONTACT_POLICY: redirect(f"https://{NEW}{CONTACT_POLICY}")}, private={NEW})
    assert check(net).row["out"] == "unread" and [r for r in net.requests if r.url.host == NEW] == []


def test_a_contact_page_that_moved_is_read_where_it_went(check):
    helps = "help.shop-a.example"
    net = Net({CONTACT_POLICY: shopify("none", 404), "/pages/contact": redirect(f"https://{helps}/hc?utm=1"),
               (helps, "/hc"): page("care@shop-a.example")})
    ran = check(net)
    assert ran.row["email"]["page"] == "pages_contact" and ran.row["followed"] is True and net.pages(helps) == ["/hc"]
    assert [str(r.url) for r in net.requests if r.url.host == helps] == [f"https://{helps}/robots.txt", f"https://{helps}/hc"]


@pytest.mark.parametrize("given,code", [
    (answer(404), "moved"), (redirect("/login"), "moved"), (answer(403), "moved_unread"), (answer(429), "moved_unread"),
    (answer(200, "{}", content_type="application/json"), "moved_unread"), (httpx.ReadTimeout("slow"), "moved_unread")])
def test_help_pages_elsewhere_that_give_nothing_do_not_end_the_store(check, given, code):
    helps = "help.shop-a.example"
    net = Net({CONTACT_POLICY: shopify("none", 404), "/pages/contact": redirect(f"https://{helps}/hc"), (helps, "/hc"): given,
               "/pages/contact-us": shopify("help@shop-a.example")})
    ran = check(net)
    assert ran.row["pages"]["pages_contact"] == code and ran.row["err"] is None and ran.row["email"]["page"] == "pages_contact_us"


@pytest.mark.parametrize("given,code", [(answer(429), "429"), (answer(403), "403"), (httpx.ReadTimeout("slow"), "timeout")])
def test_a_store_that_refuses_its_own_moved_page_is_asked_nothing_more(check, given, code):
    net = Net({CONTACT_POLICY: shopify("none", 404), "/pages/contact": redirect("/pages/help"), "/pages/help": given})
    ran = check(net)
    assert ran.row["err"] == code and net.pages()[-1] == "/pages/help"


def test_a_new_domain_that_refuses_its_moved_page_is_asked_nothing_more(check):
    net = Net({CONTACT_POLICY: redirect(f"https://{NEW}{CONTACT_POLICY}", x_shopid="1"), (NEW, CONTACT_POLICY): redirect("/pages/help"),
               (NEW, "/pages/help"): answer(429)})
    assert check(net).row["err"] == "429" and net.pages(NEW) == [CONTACT_POLICY, "/pages/help"] and net.pages() == [CONTACT_POLICY]


@pytest.mark.parametrize("to", ["https://platform.test/", f"https://platform.test{CONTACT_POLICY}", "https://bar.platform.test/", "https://platform.test/help"])
def test_a_shop_on_a_shared_domain_is_not_followed_to_the_platform(to):
    assert job.redirect_target(job.Where("foo.platform.test"), "policy_contact", to) in ("other_domain", "moved")


def test_a_moved_page_is_asked_once_and_two_at_most(check):
    to = {CONTACT_POLICY: "/pages/help", "/pages/contact": "/pages/help", "/pages/contact-us": "/pages/support"}
    net = Net({**{p: redirect(t, x_shopid="1") for p, t in to.items()}, "/pages/help": shopify("none"), "/pages/support": shopify("none")})
    check(net)
    assert net.pages().count("/pages/help") == net.pages().count("/pages/support") == 1
    crawl_politeness.reset_for_tests()
    many = Net({CONTACT_POLICY: redirect("/pages/help"), "/contact": redirect("/pages/support"), "/contact-us": redirect("/pages/faq"),
                "/pages/help": page("none"), "/pages/support": page("none"), "/pages/faq": page("help@shop-a.example")})
    ran = check(many)  # our limit, so what the third shows is not known
    assert ran.row["pages"]["contact_us"] == "moved_unread" and ran.row["out"] == "moved" and "/pages/faq" not in many.pages()


def test_a_store_is_never_asked_on_more_than_five_hosts(check):
    www, new_www, helps, more = f"www.{A}", f"www.{NEW}", f"help.{A}", f"support.{A}"
    net = Net({CONTACT_POLICY: redirect(f"https://{www}{CONTACT_POLICY}"), (www, CONTACT_POLICY): redirect(f"https://{NEW}{CONTACT_POLICY}"),
               (NEW, CONTACT_POLICY): shopify("none"), REFUND_POLICY: redirect(f"https://{NEW}{REFUND_POLICY}"),
               (NEW, REFUND_POLICY): redirect(f"https://{new_www}{REFUND_POLICY}"), (new_www, REFUND_POLICY): shopify("none"),
               "/pages/contact": redirect(f"https://{helps}/hc"), (helps, "/hc"): page("none"),
               "/pages/contact-us": redirect(f"https://{more}/hc"), (more, "/hc"): page("none")})
    ran = check(net)
    assert list(dict.fromkeys(r.url.host for r in net.requests)) == [A, www, NEW, new_www, helps]
    assert ran.row["pages"]["pages_contact_us"] == "moved_unread" and job.MAX_HOSTS_PER_STORE == 5


@pytest.mark.parametrize("to", ["https://help.com/contact", "https://gethelp.com/", "https://help.com/", "https://support.com/contact"])
def test_a_help_site_never_leads_to_another_company(check, to):
    helps, other = f"help.{A}", to.split("/")[2]
    net = Net({"/contact": redirect(f"https://{helps}/"), (helps, "/"): redirect(to), (other, "/contact"): page(f"support@{other}"),
               "/contact-us": page(f"care@{A}")})
    ran = check(net)
    assert not [r for r in net.requests if r.url.host == other]
    assert (ran.row["pages"]["contact"], ran.row["email"]["page"], ran.row["err"]) == ("moved", "contact_us", None)


@pytest.mark.parametrize("store,host,ours", [
    (A, f"www.{A}", True), (A, f"any.{A}", True), (A, NEW, True), (A, f"help.{NEW}", True), ("us.shop-a.example", "shop-a.example", True),
    ("us.shop-a.example", "www.shop-a.example", True), ("us.platform.test", "victim.platform.test", False), ("us.platform.test", "platform.example", False),
    ("emea.acme.example", "emea.test", False), ("foo.platform.test", "platform.test", False), ("foo.platform.test", "help.foo.platform.test", True),
    ("body.example", "bodyshop.test", False), ("body.example", "thebody.test", False), (A, "10.0.0.1", False), (A, f"{A}.evil.example", False)])
def test_whose_host_it_is(store, host, ours):
    assert job._is_ours(host, store) is ours


def test_an_unknown_page_sent_to_another_domain_does_not_move_the_store(check):
    net = Net({CONTACT_POLICY: redirect(f"https://{NEW}/"), "/contact": page(f"help@{A}")})
    ran = check(net)
    assert ran.row["email"]["page"] == "contact" and net.pages(NEW) == [CONTACT_POLICY] and net.pages() == [CONTACT_POLICY, "/contact"]


def test_a_slash_added_by_a_help_site_does_not_move_the_store(check):
    site = f"support.{A}"
    net = Net({"/contact": redirect(f"https://{site}/contact"), (site, "/contact"): redirect("/contact/"),
               (site, "/contact/"): page("<form><textarea></textarea></form>"), "/contact-us": page(f"help@{A}")})
    ran = check(net)
    assert ran.row["email"]["page"] == "contact_us" and net.pages(site) == ["/contact", "/contact/"]


def test_a_slash_is_not_a_second_moved_page(check):
    net = Net({"/contact": redirect("/pages/help"), "/pages/help": redirect("/pages/help/"), "/pages/help/": page("none"),
               "/contact-us": redirect("/pages/support"), "/pages/support": page(f"help@{A}")})
    assert check(net).row["email"]["page"] == "contact_us"


def test_a_help_page_at_an_outside_help_desk_does_not_end_the_store(check):
    net = Net({"/contact": redirect("/pages/help"), "/pages/help": redirect("https://shop-a.zendesk.com/"), "/contact-us": page(f"help@{A}")})
    ran = check(net)
    assert (ran.row["pages"]["contact"], ran.row["out"], ran.row["err"]) == ("moved", "email", None)


@pytest.mark.parametrize("back,code", [(f"https://{A}/", "moved"), (f"https://{A}/contact-us", "other_page"), (f"https://{A}/404", "moved")])
def test_a_help_site_may_send_us_back(check, back, code):
    helps = f"help.{A}"
    net = Net({"/contact": redirect(f"https://{helps}/hc"), (helps, "/hc"): redirect(back), "/contact-us": page(f"help@{A}")})
    ran = check(net)
    assert ran.row["pages"]["contact"] == code and ran.row["email"]["page"] == "contact_us" and net.pages(NEW) == []


@pytest.mark.parametrize("via", ["/pages/help", f"https://help.{A}/hc"])
def test_a_moved_page_that_leads_back_to_where_it_was_is_not_known(check, via):
    host, path = (f"help.{A}", "/hc") if "hc" in via else (A, "/pages/help")
    net = Net({"/contact": redirect(via), (host, path): redirect(f"https://{A}/contact")})
    ran = check(net)
    assert ran.row["pages"]["contact"] == "moved_unread" and net.pages().count("/contact") == 1


def test_a_page_renamed_on_the_new_domain_is_read_there(check):
    net = Net({"/contact": redirect(f"https://{NEW}/contact"), (NEW, "/contact"): redirect("/contact-us"), (NEW, "/contact-us"): page(f"help@{NEW}")})
    ran = check(net)
    assert ran.row["email"]["page"] == "contact" and net.pages(NEW) == ["/contact", "/contact-us"]


def test_a_help_site_is_not_reached_past_the_limit_by_way_of_another_page(check):
    stores = [f"shop-{n}.example" for n in range(9)]
    routes = {}
    for s in stores:
        routes.update({(s, "/contact"): redirect("/pages/help"), (s, "/pages/help"): redirect(f"https://help.{s}/hc"), (f"help.{s}", "/hc"): answer(429),
                       (s, "/contact-us"): page(f"help@{s}")})
    net = Net(routes)
    assert check(net, "--domains", ",".join(stores)).code == 0
    assert len([r for r in net.requests if r.url.path == "/hc"]) == job.MAX_HELP_REFUSALS


def test_a_help_site_that_does_not_answer_is_no_refusal(check):
    stores = [f"shop-{n}.example" for n in range(6)]
    routes = {(s, "/contact"): redirect(f"https://help.{s}/hc") for s in stores}
    routes.update({(f"help.{s}", "/hc"): httpx.ReadTimeout("slow") if n < 4 else page(f"help@{s}") for n, s in enumerate(stores)})
    net = Net(routes, private={f"help.{stores[0]}"})
    check(net, "--domains", ",".join(stores))
    assert {r.url.host for r in net.requests if r.url.path == "/hc"} == {f"help.{s}" for s in stores[1:]}


def test_a_page_that_leads_back_to_itself_at_the_new_domain_is_asked_there_once(check):
    net = Net({CONTACT_POLICY: redirect(f"https://{NEW}/"), (NEW, CONTACT_POLICY): redirect(CONTACT_POLICY)})
    assert check(net).row["pages"]["policy_contact"] == "redirect_loop" and net.pages(NEW) == [CONTACT_POLICY]


def test_help_sites_that_refuse_do_not_end_the_run(check):
    stores = [f"shop-{n}.example" for n in range(9)]
    challenged = answer(403, "", cf_mitigated="challenge", server="cloudflare")
    routes = {}
    for s in stores:
        routes.update({(s, "/contact"): redirect(f"https://help.{s}/hc"), (f"help.{s}", "/hc"): challenged, (s, "/contact-us"): page(f"help@{s}")})
    net = Net(routes)
    ran = check(net, "--domains", ",".join(stores))
    assert ran.code == 0 and len([r for r in net.requests if r.url.path == "/hc"]) == job.MAX_HELP_REFUSALS == 3
    assert job.MAX_HELP_REFUSALS < job.THROTTLED_HOSTS_STOP < job.CHALLENGED_HOSTS_STOP


def test_only_a_help_page_can_be_built_as_a_moved_page():
    assert job.page_url(job.Where(A, path="/pages/help"), "pages_contact") == f"https://{A}/pages/help"
    for where, name in ((job.Where(A, path="/cart"), "contact"), (job.Where(A, path="/pages/help?x=1"), "contact"),
                        (job.Where(A, path="/pages/help"), "policy_refund"), (job.Where(A, "/en", path="/pages/help"), "contact"),
                        (job.Where(A, path="/pages/help"), "cart"), (job.Where("127.0.0.1", path="/pages/help"), "contact")):
        with pytest.raises(ValueError):
            job.page_url(where, name)


def test_a_domain_with_the_country_in_its_name_is_not_followed(check):
    to = "lumenleafsg.com"
    ran = check(Net({("lumenleaf.sg", CONTACT_POLICY): redirect(f"https://{to}{CONTACT_POLICY}")}), "--domains", "lumenleaf.sg")
    assert ran.row["err"] == "other_domain" and ran.row["followed"] is False


def test_a_store_that_moved_to_a_domain_of_another_name_says_nothing(check):
    net = Net({CONTACT_POLICY: redirect(f"https://new-name.example{CONTACT_POLICY}")})
    ran = check(net)
    assert (ran.row["out"], ran.row["err"]) == ("unread", "other_domain") and len(net.requests) == 2


def test_only_known_addresses_can_be_built():
    assert job.page_url(job.Where(A, "/en-ca", True), "contact") == f"https://{A}/en-ca/contact/"
    for where in (job.Where("127.0.0.1"), job.Where(f"{A}/x"), job.Where(A, "/en/../cart"), job.Where(A, "x")):
        with pytest.raises(ValueError):
            job.page_url(where, "contact")
    with pytest.raises(KeyError):
        job.page_url(job.Where(A), "/cart")


# ── what a page says ────────────────────────────────────────────────────────────────────────────────────────


def read(markup: str) -> job.PageFacts:
    return job.read_page(markup.encode())


@pytest.mark.parametrize("markup, expected", [
    ('<a href="mailto:Care@A.com?subject=Hi">x</a>', [("care@a.com", "mailto")]),
    ("<a href='mailto:care%40a.com'>x</a>", [("care@a.com", "mailto")]),
    ("<a href=mailto:care@a.com>x</a>", [("care@a.com", "mailto")]),
    ("<p>Email:<b>care@a.com</b>Phone: 1</p>", [("care@a.com", "text")]),
    ("write to care@a.com.", [("care@a.com", "text")]),
    ("care&#64;a.com", [("care@a.com", "text")]),
    ("care@<wbr>a.com", [("care@a.com", "text")]),
    ('<script type="application/ld+json">{"@graph":[{"contactPoint":{"email":"mailto:care@a.com"}}]}</script>',
     [("care@a.com", "jsonld")]),
    ('<script type="application/ld+json; charset=utf-8">{"d":"a\nb","email":"care@a.com"}</script>', [("care@a.com", "jsonld")]),
    ('<a href="mailto:care@a.com">care@a.com</a>', [("care@a.com", "mailto")]),
    ("<script>var e='x@a.com'</script><style>x@b.com</style><!-- x@c.com --><noscript>x@d.com</noscript>", []),
    ("<!-- never closed x@a.com", []), ("<script>never closed x@a.com", []),
    ('<script type="application/ld+json">{"email": broken}</script>', []),
    ("a@b, @a.com, care@a, care@.com, care@a.c, x@y@a.com", []),
    ("<p title='1 > 0'>care@a.com</p>", [("care@a.com", "text")]),
    ("care@\u200ba.com or he\u00adlp@a.com", [("care@a.com", "text"), ("help@a.com", "text")]),
    # an address in an attribute is not text a visitor reads, however long the attribute or whatever it holds
    ('<div data-x="<b>app@a.com</b>">hi</div>', []), ('<div data-x="' + "x" * 9000 + ' app@a.com">hi</div>', []),
    ("<p title=it's>care@a.com</p>", [("care@a.com", "text")]), ('<p title="never closed>care@a.com</p>', [("care@a.com", "text")]),
    # cut up by tags: counted as hidden, never put together
    ("care<i>@</i>a.com", []), ("care<b style='display:none'>null</b>@a.com", []),
    ("&#" + "9" * 5000 + "; care@a.com", [("care@a.com", "text")]),
], ids=lambda v: v[:40] if isinstance(v, str) else "")
def test_emails_on_a_page(markup, expected):
    assert [(e.address, e.how) for e in read(markup).emails] == expected


def test_forms_phones_and_hidden_addresses():
    assert read("<form action='/x'><textarea name=body></textarea></form>").form
    assert read("<form action='/contact#c'><input type=hidden name=form_type value=contact></form>").form
    # Shopify's newsletter box posts to /contact too, and a text box outside a form sends nothing
    assert not read("<form action='/contact#f'><input name=form_type value=customer><input type=email></form><textarea>").form
    assert read("<a href='tel:+15550100'>").phone and not read("<a href='tel:'>").phone
    assert read('<a href="/cdn-cgi/l/email-protection" class="__cf_email__" data-cfemail="543136">[email&#160;protected]</a>').hidden
    assert read("write to help [at] a.com").hidden and read("help (at) a (dot) com").hidden
    assert not read("pay in store (at checkout)").hidden
    assert read("care<i>@</i>a.com").hidden and read("care@<strong>a.com</strong>").hidden
    assert not read("<a>Instagram</a>@brand <span>@</span>brand").hidden and not read("<b>care@a.com</b>").hidden


def test_a_hidden_address_is_counted_and_never_decoded(check):
    encoded = "".join(f"{b ^ 0x42:02x}" for b in b"support@shop-a.example")
    net = Net({CONTACT_POLICY: shopify(f'<span class="__cf_email__" data-cfemail="42{encoded}">[email protected]</span>')})
    row = check(net).row
    assert (row["out"], row["email"], row["hidden"]) == ("hidden_email", None, True)


@pytest.mark.parametrize("markup", [
    "<" * 2_000_000, "<a" * 1_000_000, "<svg>" * 400_000, "<!--" * 500_000, "a." * 1_000_000, "a@" * 1_000_000,
    "a [" * 660_000, "&" * 2_000_000, "<a " + "x=" * 1_000_000, "<p " + "a " * 4000 + ">" + "<script " * 200_000,
    '<script type="application/ld+json">' + "[" * 200_000 + "</script>", "<a x=\"" * 330_000, "<a x='y=\"" * 250_000,
    "<a x=\"" + "<b y='" * 330_000, "a\x1f" * 1_000_000, "a@<b>" * 400_000,
], ids=["lt", "open_tags", "svg", "comments", "dots", "ats", "brackets", "amps", "attributes", "scripts", "jsonld", "quotes",
        "mixed_quotes", "one_quote", "marks", "cuts"])
def test_a_hostile_page_costs_little(markup):
    started = time.process_time()
    read(markup)
    assert time.process_time() - started < 20  # CPU seconds; quadratic work on 2 MB takes many minutes


@pytest.mark.parametrize("domain, kind", [
    ("shop.com", "own"), ("mail.shop.com", "own"), ("shop.co.uk", "brand"), ("shop.zendesk.com", "helpdesk"),
    ("gmail.com", "free"), ("yahoo.co.jp", "free"), ("agency.com", "unsure"), ("notshop.com", "unsure"),
    ("shop.com.evil.net", "unsure"), ("co.uk", "unsure"), ("live.com", "free"), ("t-online.de", "free"),
    ("live.agency", "unsure"), ("web.agency", "unsure"), ("me.uk", "unsure"),
])
def test_domain_kind(domain, kind):
    assert job.domain_kind(domain, "shop.com") == kind


@pytest.mark.parametrize("domain, store, kind", [
    ("lumenleaf.example", "shoplumenleaf.example", "brand"), ("brandname.com", "brand-name.com", "brand"),
    ("brandofficial.com", "brand.com", "brand"), ("shop.com", "shopabc.com", "unsure"), ("abc.com", "shopabc.com", "unsure")])
def test_a_brand_written_another_way(domain, store, kind):
    assert job.domain_kind(domain, store) == kind


@pytest.mark.parametrize("domain, store, kind", [
    ("lumenleafsg.com", "lumenleaf.sg", "brand"), ("lumenleaf-sg.com", "lumenleaf.sg", "brand"),
    ("mail.lumenleafsg.com", "www.lumenleaf.sg", "brand"), ("lumenleaf.sg", "lumenleafsg.com", "brand"),
    ("lumenleafuk.com", "lumenleaf.co.uk", "brand"),
    ("lumenleafau.com", "lumenleaf.sg", "unsure"),  # another country's letters
    ("lumenleafsg.com", "lumenleaf.com", "unsure"),  # the store names no country
    ("lumenleafcom.com", "lumenleaf.com", "unsure"), ("lumenleafsgp.com", "lumenleaf.sg", "unsure"),
    ("mylumenleafsg.com", "lumenleaf.sg", "unsure"), ("abcsg.com", "abc.sg", "unsure")])  # too short to tell
def test_a_brand_with_its_country_in_the_name(domain, store, kind):
    assert job.domain_kind(domain, store) == kind


@pytest.mark.parametrize("domain,store,kind", [
    ("foo.bigcartel.com", "foo.bigcartel.com", "own"), ("bar.square.site", "foo.square.site", "unsure"),
    ("platform.example", "foo.platform.example", "unsure"), ("brand.example", "shop.brand.example", "own"),
    ("brand.example", "us.shop.brand.example", "own"), ("mail.brand.co.uk", "shop.brand.co.uk", "own"),
    ("other.co.uk", "shop.co.uk", "unsure"), ("other.myshopify.com", "us.myshopify.com", "unsure"),
    ("other.com.pe", "shop.com.pe", "unsure"), ("brand.com", "brand.com.pe", "brand"),
    ("brand.com", "brand.co.uk", "brand"), ("shop.zendesk.com", "shop.com", "helpdesk")])
def test_a_neighbour_on_a_shared_domain_is_not_the_store(domain, store, kind):
    assert job.domain_kind(domain, store) == kind


@pytest.mark.parametrize("address", ["support@bigcartel.com", "support@zendesk.com", "help@co.uk"])
def test_a_platforms_own_address_is_never_a_candidate(address):
    assert job.candidates([job.Email(address, "mailto")], "foo.bigcartel.com") == []


def test_loading_the_job_loads_no_database():
    code = "import sys, jobs.store_support_contact_check as job; job.main([]); sys.exit('db.database' in sys.modules)"
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", job.FLAG)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and job.DISABLED_LINE in done.stdout, done.stderr


def test_domain_kind_of_a_store_on_a_subdomain():
    assert job.domain_kind("brand.com", "us.brand.com") == "own"
    assert job.domain_kind("co.uk", "brand.co.uk") == "unsure"


@pytest.mark.parametrize("local, role", [
    ("support", "support"), ("customer.service", "support"), ("customercare-us", "support"), ("order", "support"),
    ("kundenservice", "support"), ("hello", "general"), ("info2", "general"), ("jane.roe", "other"), ("a", "other"),
    ("privacy", None), ("no-reply", None), ("do_not_reply", None), ("press.office", None), ("wholesale", None),
    ("careers", None), ("dpo", None), ("b2b", None), ("no_reply_orders", None), ("privacyofficer", None),
    ("legalteam", None), ("wholesaleorders", None), ("pressoffice", None), ("presse", None), ("datenschutz", None),
    ("mailer-daemon", None), ("suppliers", None), ("accounts", None), ("your.email", None), ("johndoe", None),
])
def test_role_of(local, role):
    assert job.role_of(local) == role


@pytest.mark.parametrize("addresses, best", [
    (["info@shop.com", "support@shop.com"], "support@shop.com"),
    (["support@agency.com", "jane@shop.com"], "jane@shop.com"),
    (["shop@gmail.com", "info@shop.com"], "info@shop.com"),
    (["support@agency.com"], "support@agency.com"),
    (["privacy@shop.com", "you@example.com", "logo@2x.png", "photo@2x.heic", "name@yourcompany.com", "help@shopify.com", "x@o1.ingest.sentry.io"], None),
    ([], None),
])
def test_the_best_address_on_a_page(addresses, best):
    picked = job.candidates([job.Email(a, "text") for a in addresses], "shop.com")
    assert (picked[0].address if picked else None) == best


# ── the outcome and the totals ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("routes, out", [
    ({CONTACT_POLICY: shopify("x@agency.example")}, "email_unsure"),
    ({CONTACT_POLICY: shopify("privacy@shop-a.example")}, "nothing"),
    ({"/contact": page("<form><textarea></textarea></form><a href='tel:+1555'>")}, "form"),
    ({"/contact": page("<a href='tel:+1555'>")}, "phone"),
    ({"/contact": redirect("https://help.shop-a.example/")}, "moved"),
    # only a CONTACT page that moved is one a buyer could be sent to
    ({CONTACT_POLICY: shopify("", 404), REFUND_POLICY: redirect("/pages/returns")}, "no_page"),
    ({CONTACT_POLICY: redirect("/shop/"), "/contact": page("call us")}, "nothing"),
    # a store that sends every unknown address to one place has not moved its contact page there
    ({p: redirect("/shop/") for p in job.PAGES.values()}, "no_page"),
    ({"/contact": page("call us")}, "nothing"),
    ({"/contact": redirect("/"), "/contact-us": answer(410)}, "no_page"),
    ({"/contact": answer(200, "%PDF support@shop-a.example", content_type="application/pdf")}, "no_page"),
    # a form on a policy page is the theme's, not a contact form
    ({CONTACT_POLICY: shopify("<form><textarea></textarea></form>")}, "nothing"),
    # a form was seen, but a page after it could not be read: no claim that there is no address
    ({"/contact": page("<form><textarea></textarea></form>"), "/contact-us": answer(503)}, "unread"),
])
def test_outcomes(check, routes, out):
    assert check(Net(routes)).row["out"] == out


def test_the_totals_add_up(check):
    stores = [f"s{n}.example" for n in range(4)]
    net = Net({(stores[0], CONTACT_POLICY): shopify("support@s0.example"), (stores[1], CONTACT_POLICY): answer(403),
               (stores[2], "/contact"): page("<form><textarea></textarea></form>")})
    ran = check(net, "--domains", ",".join([*stores, "not a host"]))
    total = ran.sum
    assert total["domains"] == 5 == sum(total[o] for o in job.OUTCOMES)
    assert (total["answered"], total["email"], total["form"], total["no_page"], total["unread"], total["invalid"]) == (3, 1, 1, 1, 1, 1)
    assert total["email_page"]["policy_contact"] == total["email_dom"]["own"] == total["email_role"]["support"] == 1
    assert total["requests"] == len(net.requests) and total["stopped"] is None


def test_no_store_can_cost_more_than_the_plan_says(check):
    """The longest route there is: every page redirects twice, on two hosts, and each robots.txt three times."""
    www = f"www.{A}"
    routes: Dict[Any, Any] = {}
    for host in (A, www):
        routes[(host, "/robots.txt")] = redirect(f"https://r1-{host}/robots.txt")
        routes[(f"r1-{host}", "/robots.txt")] = redirect(f"https://r2-{host}/robots.txt")
        routes[(f"r2-{host}", "/robots.txt")] = redirect(f"https://r3-{host}/robots.txt")
        routes[(f"r3-{host}", "/robots.txt")] = ROBOTS_OPEN
    for path in job.PAGES.values():
        routes[(A, path)] = redirect(f"https://{www}{path}")
        routes[(www, path)] = redirect(f"/en{path}")
        routes[(www, f"/en{path}")] = shopify("nothing here")
    net = Net(routes)
    ran = check(net)
    plan = json.loads(ran.lines[0][len(job.PLAN_PREFIX):])
    assert ran.row["out"] == "nothing" and 8 < len(net.requests) <= plan["max_requests"] == job.MAX_REQUESTS_PER_STORE
