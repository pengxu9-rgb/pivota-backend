"""robots.txt groups are matched on our PRODUCT TOKENS, through the real call path.

Every robots caller passes `crawl_identity.robots_user_agent(...)` -- the full declared
User-Agent, "Mozilla/5.0 (compatible; PivotaAgent/1.0; ...)". `urllib.robotparser` keeps only the
text before the first "/" of the agent it is asked about, so that string matched as "Mozilla": a
group naming this crawler (Disallow or Crawl-delay) was never applied, only `*` groups were. And
the parser compares a group's WHOLE `User-agent:` value, so `PivotaAgent/1.0` never matched the
token either, where Google strips the version and applies the group.

Groups are now read by `services.robots_rules` (shared with the census job): names compared exactly,
groups of one name merged, the longest matching rule wins.

The crawler was named PivotaBot before it was PivotaAgent, and groups sites wrote for that name
still bind it. The rule (`services.robots_rules`, shared with the census job): every group naming PivotaAgent or
PivotaBot must allow a path; the `*` group decides only when neither is named; Crawl-delay is the
largest any binding group asks for.

Nothing here passes a literal token as the agent: it is the real DECLARED_USER_AGENT, as the
callers send it. Hosts are reserved example names.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest

from services import crawl_identity as ci
from services import crawl_politeness as cp
from services import robots_rules

#: What `jobs/reap_cart_proof_refresh.py`, `jobs/enrichment_cart_variant_proof.py` and
#: `services/external_offers_service.py` hand to `crawl_politeness` today.
REAL_AGENT = ci.robots_user_agent(ci.DECLARED_USER_AGENT)
#: The User-Agent this crawler declared before the rename (an EXTERNAL_OFFER_USER_AGENT override
#: may still send it).
OLD_AGENT = "Mozilla/5.0 (compatible; PivotaBot/1.0; +https://pivota.cc)"
#: The audit crawler's agent, a separate identity that must NOT pick up this crawler's groups
#: (what `services/external_seed_destination_liveness.py` sends).
AUDIT_AGENT = ci.audit_user_agent("checks that published product links still resolve")
#: The audit crawler's User-Agent before its rename.
OLD_AUDIT_AGENT = "PivotaAuditBot/1.0 (+https://pivota.cc/about/audit-bot; audits)"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    cp.reset_for_tests()
    ci.reset_for_tests()
    for name in ("CRAWL_ROBOTS_ENABLED", "CRAWL_MIN_INTERVAL_SECONDS", "CRAWL_MAX_WAIT_SECONDS",
                 "CRAWL_MAX_ROBOTS_DELAY_SECONDS", ci.FLAG_ENV, ci.KEY_ENV):
        monkeypatch.delenv(name, raising=False)
    yield
    cp.reset_for_tests()
    ci.reset_for_tests()


def _serve(monkeypatch: pytest.MonkeyPatch, bodies: Dict[str, str]) -> List[Tuple[str, Optional[str]]]:
    """Serve robots.txt per host; record (url, User-Agent header) of every robots fetch."""
    fetched: List[Tuple[str, Optional[str]]] = []

    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            self._ua = (kw.get("headers") or {}).get("User-Agent")

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def get(self, url: str) -> httpx.Response:
            fetched.append((url, self._ua))
            await asyncio.sleep(0)
            host = url.split("://", 1)[1].split("/", 1)[0]
            if host not in bodies:
                return httpx.Response(404, text="", request=httpx.Request("GET", url))
            return httpx.Response(200, text=bodies[host], request=httpx.Request("GET", url))

    monkeypatch.setattr(cp, "httpx", type("_httpx", (), {"AsyncClient": _Client}))
    return fetched


def _allows(monkeypatch: pytest.MonkeyPatch, robots: str, agent: str = REAL_AGENT,
            url: str = "https://shop.example/products/x") -> bool:
    cp.reset_for_tests()
    _serve(monkeypatch, {"shop.example": robots})
    return asyncio.run(cp.robots_allows(url, user_agent=agent))


def _delay(monkeypatch: pytest.MonkeyPatch, robots: str, agent: str = REAL_AGENT) -> Optional[float]:
    cp.reset_for_tests()
    _serve(monkeypatch, {"shop.example": robots})
    return asyncio.run(cp._load_robots("shop.example", agent))[1]


# --- the identity ----------------------------------------------------------------------------

def test_the_declared_identity_is_pivotaagent_and_its_token_is_derived_from_it() -> None:
    assert "(compatible; PivotaAgent/1.0;" in ci.DECLARED_USER_AGENT
    assert ci.ROBOTS_PRODUCT_TOKEN == "PivotaAgent" == ci.robots_product_token(ci.DECLARED_USER_AGENT)
    assert ci.ROBOTS_PRODUCT_TOKENS == ("PivotaAgent", "PivotaBot")


def test_which_names_an_agent_answers_to() -> None:
    assert ci.robots_tokens(REAL_AGENT) == ("PivotaAgent", "PivotaBot")
    assert ci.robots_tokens(OLD_AGENT) == ("PivotaAgent", "PivotaBot")
    assert ci.robots_tokens("pivotabot") == ("PivotaAgent", "PivotaBot")
    # another lane's crawler answers to its own name only
    assert ci.robots_product_token(AUDIT_AGENT) == "PivotaAuditAgent"
    assert ci.robots_tokens(AUDIT_AGENT) == ("PivotaAuditAgent", "PivotaAuditBot")
    assert ci.robots_tokens(OLD_AUDIT_AGENT) == ("PivotaAuditAgent", "PivotaAuditBot")
    assert ci.robots_tokens("Mozilla/5.0 (compatible; SomeoneElse/2.0)") == ("SomeoneElse",)


def test_the_census_uses_the_shared_tokens() -> None:
    from jobs import merchant_protocol_profile_census as census

    assert census.ROBOTS_TOKEN is ci.ROBOTS_PRODUCT_TOKEN
    assert census.ROBOTS_TOKENS is ci.ROBOTS_PRODUCT_TOKENS


def test_no_lane_default_still_declares_the_old_name() -> None:
    """The env-default User-Agents that used to repeat the old string now read the shared one."""
    from jobs import enrichment_cart_variant_proof as enrichment
    from services import external_offers_service as eos
    from services import live_offer_verification as live
    from services.retailer_ingest import sitemap_crawler

    for agent in (eos.DEFAULT_UA, enrichment.USER_AGENT, live._USER_AGENT, sitemap_crawler.USER_AGENT):
        assert agent == ci.DECLARED_USER_AGENT


# --- Disallow --------------------------------------------------------------------------------

@pytest.mark.parametrize("agent_line", ["PivotaAgent", "pivotaagent", "PivotaAgent/1.0", "PivotaAgent/*",
                                        "PivotaAgent/1.0 # our crawler"])
def test_a_pivotaagent_disallow_blocks(monkeypatch: pytest.MonkeyPatch, agent_line: str) -> None:
    assert _allows(monkeypatch, f"User-agent: *\nAllow: /\n\nUser-agent: {agent_line}\nDisallow: /\n") is False


@pytest.mark.parametrize("agent_line", ["PivotaBot", "PivotaBot/1.0", "PivotaBot/*"])
def test_a_pivotabot_only_disallow_still_blocks(monkeypatch: pytest.MonkeyPatch, agent_line: str) -> None:
    assert _allows(monkeypatch, f"User-agent: *\nAllow: /\n\nUser-agent: {agent_line}\nDisallow: /\n") is False


def test_a_pivotaagent_allow_does_not_lift_a_pivotabot_disallow(monkeypatch: pytest.MonkeyPatch) -> None:
    """DECIDED: blocked. The PivotaBot line was written for this crawler and nothing withdrew it."""
    for robots in ("User-agent: PivotaAgent\nAllow: /\n\nUser-agent: PivotaBot/1.0\nDisallow: /products/\n",
                   "User-agent: PivotaBot\nDisallow: /products/\n\nUser-agent: PivotaAgent/1.0\nAllow: /\n"):
        assert _allows(monkeypatch, robots) is False, robots
    # ...and a path neither group forbids stays allowed
    assert _allows(monkeypatch, "User-agent: PivotaAgent\nAllow: /\n\nUser-agent: PivotaBot\nDisallow: /products/\n",
                   url="https://shop.example/pages/about") is True


def test_a_pivotabot_allow_does_not_lift_a_pivotaagent_disallow(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _allows(monkeypatch, "User-agent: PivotaBot\nAllow: /\n\nUser-agent: PivotaAgent\nDisallow: /\n") is False


def test_the_old_agent_obeys_the_new_name_too(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _allows(monkeypatch, "User-agent: PivotaAgent\nDisallow: /\n", agent=OLD_AGENT) is False


def test_our_groups_do_not_reach_another_lanes_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    robots = "User-agent: *\nAllow: /\n\nUser-agent: PivotaAgent/1.0\nDisallow: /\n\nUser-agent: PivotaBot\nDisallow: /\n"
    assert _allows(monkeypatch, robots, agent=AUDIT_AGENT) is True


def test_before_request_raises_robots_disallowed_for_our_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate the batch jobs call (`before_request`), with the agent they pass."""
    _serve(monkeypatch, {"shop.example": "User-agent: PivotaAgent/1.0\nDisallow: /products/\n"})
    with pytest.raises(cp.RobotsDisallowed):
        asyncio.run(cp.before_request("https://shop.example/products/x", user_agent=REAL_AGENT, max_wait=0))


async def test_the_external_offer_fetch_obeys_a_pivotabot_group_while_signing(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through a real caller: signing makes `robots_user_agent` the declared agent,
    a group for the OLD name still stops it, and the page is never fetched."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from services import external_offers_service as eos

    monkeypatch.setenv(ci.FLAG_ENV, "1")
    monkeypatch.setenv(ci.KEY_ENV, Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode())
    monkeypatch.setattr(eos, "DEFAULT_UA", AUDIT_AGENT)
    assert ci.robots_user_agent(eos.DEFAULT_UA) == ci.DECLARED_USER_AGENT

    page_fetched: List[str] = []

    class _NoPage:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> "_NoPage":
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def get(self, url: str) -> httpx.Response:
            page_fetched.append(url)
            raise AssertionError("the page was fetched past a Disallow")

    monkeypatch.setattr(eos, "httpx", type("_httpx", (), {"AsyncClient": _NoPage, "Timeout": httpx.Timeout}))
    _serve(monkeypatch, {"shop.example": "User-agent: *\nAllow: /\n\nUser-agent: PivotaBot\nDisallow: /\n"})
    with pytest.raises(cp.RobotsDisallowed):
        await eos._fetch_html("https://shop.example/products/x", max_wait=0)
    assert page_fetched == []


# --- Crawl-delay -----------------------------------------------------------------------------

def test_a_pivotaagent_crawl_delay_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _delay(monkeypatch, "User-agent: *\nCrawl-delay: 1\n\nUser-agent: PivotaAgent/1.0\nCrawl-delay: 7\n") == 7.0


def test_a_pivotabot_crawl_delay_still_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _delay(monkeypatch, "User-agent: *\nCrawl-delay: 1\n\nUser-agent: PivotaBot/1.0\nCrawl-delay: 7\n") == 7.0


def test_the_crawl_delay_is_the_largest_of_our_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    both = "User-agent: PivotaAgent\nCrawl-delay: 2\n\nUser-agent: PivotaBot\nCrawl-delay: 9\n"
    assert _delay(monkeypatch, both) == 9.0
    flipped = "User-agent: PivotaAgent\nCrawl-delay: 9\n\nUser-agent: PivotaBot\nCrawl-delay: 2\n"
    assert _delay(monkeypatch, flipped) == 9.0
    # a binding group with no Crawl-delay adds none; `*` is not consulted once we are named
    assert _delay(monkeypatch, "User-agent: *\nDisallow: /tmp\nCrawl-delay: 30\n\nUser-agent: PivotaAgent\n"
                               "Disallow: /tmp\nCrawl-delay: 4\n\nUser-agent: PivotaBot\nDisallow: /cart\n") == 4.0


def test_a_crawl_delay_over_the_cap_refuses_in_before_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"shop.example": "User-agent: *\nAllow: /\n\nUser-agent: PivotaBot\nCrawl-delay: 86400\n"})
    with pytest.raises(cp.CrawlDelayTooLong):
        asyncio.run(cp.before_request("https://shop.example/products/x", user_agent=REAL_AGENT, max_wait=0))


def test_the_crawl_delay_is_read_per_agent_not_cached_for_the_first_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lanes with different agents share the per-host robots cache. The audit lane asking first
    must not leave its `*` delay behind for us, nor ours for the audit lane."""
    fetched = _serve(monkeypatch, {"shop.example": "User-agent: *\nDisallow: /tmp\nCrawl-delay: 1\n\nUser-agent: PivotaAgent\nDisallow: /tmp\nCrawl-delay: 7\n"})

    async def both() -> Tuple[Optional[float], Optional[float], Optional[float]]:
        _p, audit = await cp._load_robots("shop.example", AUDIT_AGENT)
        _p, ours = await cp._load_robots("shop.example", REAL_AGENT)
        _p, audit_again = await cp._load_robots("shop.example", AUDIT_AGENT)
        return audit, ours, audit_again

    assert asyncio.run(both()) == (1.0, 7.0, 1.0)
    assert len(fetched) == 1, "the cache must still serve every agent from one fetch"


# --- `*` rules unchanged ---------------------------------------------------------------------

def test_wildcard_rules_still_apply_when_no_group_names_us(monkeypatch: pytest.MonkeyPatch) -> None:
    robots = "User-agent: OtherBot/2.0\nDisallow: /\n\nUser-agent: *\nDisallow: /cart\nCrawl-delay: 3\n"
    assert _allows(monkeypatch, robots, url="https://shop.example/cart") is False
    assert _allows(monkeypatch, robots) is True
    assert _delay(monkeypatch, robots) == 3.0
    # names that merely start like ours are other crawlers
    assert _allows(monkeypatch, "User-agent: PivotaAgentX\nDisallow: /\n\nUser-agent: *\nAllow: /\n") is True


@pytest.mark.parametrize("ours", ["PivotaAgent/1.0", "PivotaBot"])
def test_a_group_naming_us_replaces_the_wildcard_group(monkeypatch: pytest.MonkeyPatch, ours: str) -> None:
    """The most specific group wins: a `*` Disallow does not apply once a group names us."""
    robots = f"User-agent: *\nDisallow: /\n\nUser-agent: {ours}\nAllow: /\n"
    assert _allows(monkeypatch, robots) is True
    assert _allows(monkeypatch, robots, agent=AUDIT_AGENT) is False


# --- the fetch itself ------------------------------------------------------------------------

def test_the_robots_fetch_still_sends_the_full_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the MATCHING uses the tokens; the request carries the agent the lane declared."""
    fetched = _serve(monkeypatch, {"shop.example": "User-agent: *\nAllow: /\n"})
    assert asyncio.run(cp.robots_allows("https://shop.example/products/x", user_agent=REAL_AGENT)) is True
    assert fetched == [("https://shop.example/robots.txt", ci.DECLARED_USER_AGENT)]


def test_user_agent_values_are_cut_to_their_token_and_compared_exactly() -> None:
    text = ("User-agent: PivotaAgent/1.0 # ours\n\nuser-agent:Other/*\nUser-agent: *\n"
            "Disallow: /a/b/c\nAllow: /x/1.0\nSitemap: https://shop.example/s.xml\n")
    got = robots_rules.parse(text, ci.ROBOTS_PRODUCT_TOKENS)
    # blank lines do not end a group: the three agent lines are one group, and its rules are each name's
    assert got.named == {"pivotaagent", "*"}
    assert got.rules["pivotaagent"] == got.rules["*"] == [(False, "/a/b/c"), (True, "/x/1.0")]
    assert robots_rules.agent_name("PivotaBot/*") == "pivotabot"


# --- the review's cases: merged groups, groups of several names, exact names, longest match ---

@pytest.mark.parametrize("first, second", [
    ("PivotaAgent", "PivotaAgent"),
    ("PivotaBot/1.0", "PivotaBot"),
    ("pivotaagent", "PivotaAgent/2.0"),
], ids=["same-name", "versioned-then-bare", "case-and-version"])
def test_several_groups_for_one_name_are_merged(monkeypatch: pytest.MonkeyPatch, first: str, second: str) -> None:
    """RFC 9309 2.2.1. The stdlib parser applied only the FIRST group naming us, so a later
    Disallow for the same name was lost; cutting `/1.0` off made such pairs out of distinct lines."""
    robots = f"User-agent: {first}\nAllow: /\n\nUser-agent: {second}\nDisallow: /products/\n"
    assert _allows(monkeypatch, robots) is False
    assert _allows(monkeypatch, robots, url="https://shop.example/about") is True
    # with `*` also disallowing, the base parser blocked through `*`; ours must still block
    assert _allows(monkeypatch, robots + "\nUser-agent: *\nDisallow: /products/\n") is False


def test_a_group_naming_pivotabot_and_the_wildcard_binds_us_as_pivotabot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stdlib parser filed a group naming `*` as the default entry only, dropping the PivotaBot
    name, so a PivotaAgent Allow then lifted a PivotaBot Disallow."""
    robots = "User-agent: PivotaAgent\nAllow: /\n\nUser-agent: PivotaBot\nUser-agent: *\nDisallow: /products/\n"
    assert _allows(monkeypatch, robots) is False
    assert _allows(monkeypatch, robots, url="https://shop.example/about") is True
    assert _allows(monkeypatch, robots, agent=AUDIT_AGENT) is False  # through `*`
    reversed_names = "User-agent: *\nUser-agent: PivotaBot\nDisallow: /products/\n\nUser-agent: PivotaAgent\nAllow: /\n"
    assert _allows(monkeypatch, reversed_names) is False


@pytest.mark.parametrize("name", ["bot", "Pivota", "Agent", "PivotaAgentX", "PivotaBots", "Mozilla"])
def test_a_name_that_only_contains_or_is_contained_in_ours_does_not_bind_us(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The stdlib parser matched by substring: `User-agent: bot` bound every crawler named *bot*."""
    assert _allows(monkeypatch, f"User-agent: {name}\nDisallow: /\n") is True
    assert _delay(monkeypatch, f"User-agent: {name}\nCrawl-delay: 9\n") is None


@pytest.mark.parametrize("rules, path, allowed", [
    ("Disallow: /\nAllow: /products/", "/products/x", True),
    ("Allow: /products/\nDisallow: /", "/products/x", True),
    ("Disallow: /\nAllow: /products/", "/cart", False),
    ("Allow: /\nDisallow: /products/", "/products/x", False),
    ("Disallow: /products/x\nAllow: /products/x", "/products/x", True),
    ("Disallow: /*?variant=", "/products/x?variant=1", False),
    ("Disallow: /*?variant=", "/products/x", True),
    ("Disallow: /*.json$", "/products/x.json", False),
    ("Disallow: /*.json$", "/products/x.json?y=1", True),
    ("Disallow: /products/*/reviews", "/products/x/reviews", False),
], ids=["longer-allow-after", "longer-allow-before", "root-disallow-elsewhere", "longer-disallow",
        "tie-allow-wins", "star-query", "star-query-miss", "anchored", "anchored-miss-with-query", "star-middle"])
def test_the_longest_matching_rule_decides_through_robots_allows(
    monkeypatch: pytest.MonkeyPatch, rules: str, path: str, allowed: bool,
) -> None:
    assert _allows(monkeypatch, f"User-agent: PivotaAgent\n{rules}\n", url=f"https://shop.example{path}") is allowed


def test_more_rules_than_the_reader_takes_allows_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """As in the census: reading part of the file could allow what the rest forbids."""
    assert robots_rules.MAX_RULES == 5000
    ours = "User-agent: PivotaAgent\n" + "Disallow: /cart\n" * 5000
    assert _allows(monkeypatch, ours) is True
    assert _allows(monkeypatch, ours + "Disallow: /checkout\n") is False
    # another crawler's rules are not read, so they are not counted
    assert _allows(monkeypatch, "User-agent: otherbot\n" + "Disallow: /\n" * 6000) is True


def test_a_disallow_too_large_to_evaluate_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _allows(monkeypatch, "User-agent: PivotaAgent\nDisallow: /" + "x" * 600 + "\n") is False


# --- Crawl-delay through the shared reader ---------------------------------------------------

def test_a_named_group_without_a_crawl_delay_drops_the_wildcard_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """RFC-correct and intended: the `*` group does not bind us once a group names us."""
    assert _delay(monkeypatch, "User-agent: *\nDisallow: /tmp\nCrawl-delay: 9\n\nUser-agent: PivotaAgent\nDisallow: /cart\n") is None
    assert _delay(monkeypatch, "User-agent: *\nCrawl-delay: 9\n") == 9.0


def test_crawl_delays_of_merged_groups_and_decimal_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    robots = "User-agent: PivotaAgent\nCrawl-delay: 2.5\n\nUser-agent: PivotaAgent/1.0\nCrawl-delay: 4\n"
    assert _delay(monkeypatch, robots) == 4.0
    larger_first = "User-agent: PivotaAgent\nCrawl-delay: 4\n\nUser-agent: PivotaAgent/1.0\nCrawl-delay: 2.5\n"
    assert _delay(monkeypatch, larger_first) == 4.0
    assert _delay(monkeypatch, "User-agent: PivotaAgent\nCrawl-delay: 2.5\n") == 2.5
    for junk in ("nan", "inf", "-3", "1e9", "soon"):
        assert _delay(monkeypatch, f"User-agent: PivotaAgent\nCrawl-delay: {junk}\n") is None, junk


@pytest.mark.parametrize("leader, follower, leader_delay, follower_delay", [
    (AUDIT_AGENT, REAL_AGENT, 3.0, 7.0),
    (REAL_AGENT, AUDIT_AGENT, 7.0, 3.0),
], ids=["audit-leads", "ours-leads"])
def test_a_caller_waiting_on_the_in_flight_fetch_gets_its_own_crawl_delay(
    monkeypatch: pytest.MonkeyPatch, leader: str, follower: str, leader_delay: float, follower_delay: float,
) -> None:
    """The follower path in `_load_robots`: a concurrent first caller adopts the leader's fetch and
    must still read the delay for ITS agent, not None and not the leader's."""
    robots = "User-agent: PivotaAgent\nDisallow: /tmp\nCrawl-delay: 7\n\nUser-agent: *\nCrawl-delay: 3\n"
    fetched: List[str] = []

    async def go() -> Tuple[Any, Any]:
        release = asyncio.Event()

        class _Slow:
            def __init__(self, *a: Any, **kw: Any) -> None:
                pass

            async def __aenter__(self) -> "_Slow":
                return self

            async def __aexit__(self, *a: Any) -> None:
                return None

            async def get(self, url: str) -> httpx.Response:
                fetched.append(url)
                await release.wait()
                return httpx.Response(200, text=robots, request=httpx.Request("GET", url))

        monkeypatch.setattr(cp, "httpx", type("_httpx", (), {"AsyncClient": _Slow}))
        first = asyncio.create_task(cp._load_robots("shop.example", leader))
        while not fetched:
            await asyncio.sleep(0)
        second = asyncio.create_task(cp._load_robots("shop.example", follower))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not second.done(), "the follower must wait on the leader's fetch"
        release.set()
        return await first, await second

    (_, got_leader), (_, got_follower) = asyncio.run(go())
    assert fetched == ["https://shop.example/robots.txt"]
    assert (got_leader, got_follower) == (leader_delay, follower_delay)


# --- round 2: a linear matcher, a path cap, and Crawl-delay inside an agent list ---------------

def _two_pointer_reference(pattern: str, path: str) -> bool:
    """The matcher this module had before (two pointers and one remembered `*`), kept here only
    as the reference the linear one must agree with."""
    if pattern.endswith("$"):
        pattern = pattern[:-1]
    elif not pattern.endswith("*"):
        pattern += "*"
    p = t = 0
    star, mark = -1, 0
    while t < len(path):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif p < len(pattern) and pattern[p] == path[t]:
            p += 1
            t += 1
        elif star >= 0:
            mark += 1
            p, t = star + 1, mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def test_the_linear_matcher_agrees_with_the_two_pointer_one() -> None:
    import random

    rng = random.Random(9309)
    for _ in range(50_000):
        pattern = "".join(rng.choice("ab*$/") for _ in range(rng.randint(0, 8)))
        path = "".join(rng.choice("ab$/") for _ in range(rng.randint(0, 10)))
        assert robots_rules.glob_matches(pattern, path) is _two_pointer_reference(pattern, path), (pattern, path)


def test_hostile_patterns_and_a_long_path_answer_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round-2 review: 1000 `Disallow: /*aaa...b` lines (each under the 512-char and 16-star caps)
    and a 2000-char path held the event loop for ~57 s under the quadratic matcher. The file is
    cached, so every new path would have paid it again."""
    import time

    hostile = "User-agent: *\n" + ("Disallow: /*" + "a" * 505 + "b\n") * 1000
    cp.reset_for_tests()
    _serve(monkeypatch, {"shop.example": hostile})
    started = time.perf_counter()
    for length in (1000, 2000, 8000):
        url = "https://shop.example/" + "a" * length
        assert asyncio.run(cp.robots_allows(url, user_agent=REAL_AGENT)) is True
    url = "https://shop.example/" + "a" * 1999 + "b"
    assert asyncio.run(cp.robots_allows(url, user_agent=REAL_AGENT)) is False
    assert time.perf_counter() - started < 1.0


def test_a_path_longer_than_the_cap_is_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert robots_rules.MAX_PATH_CHARS == 8192
    robots = "User-agent: *\nDisallow: /cart\n"
    at_cap = "https://shop.example/" + "a" * (robots_rules.MAX_PATH_CHARS - 1)
    assert _allows(monkeypatch, robots, url=at_cap) is True
    assert _allows(monkeypatch, robots, url=at_cap + "a") is False
    assert _allows(monkeypatch, robots, url="https://shop.example/a?" + "q" * 8190) is False  # the query counts


@pytest.mark.parametrize("gap", ["", "\n"], ids=["no-blank-line", "blank-line"])
def test_a_crawl_delay_line_does_not_end_the_agent_list(monkeypatch: pytest.MonkeyPatch, gap: str) -> None:
    """Only Allow/Disallow end the agent list: this is ONE group naming PivotaBot and `*`."""
    from jobs import merchant_protocol_profile_census as census

    robots = f"User-agent: PivotaBot\nCrawl-delay: 5\n{gap}User-agent: *\nDisallow: /.well-known/\n"
    assert _allows(monkeypatch, robots, url="https://shop.example/.well-known/ucp") is False
    assert _allows(monkeypatch, robots, url="https://shop.example/about") is True
    assert census.read_robots("shop.example", (200, robots.encode()))[0] == "disallowed"
    assert _delay(monkeypatch, robots) == 5.0
    # the group's delay reaches an agent named after the Crawl-delay line too
    assert _delay(monkeypatch, robots, agent=AUDIT_AGENT) == 5.0


def test_a_group_with_only_a_crawl_delay_runs_on_into_the_next_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cost of the rule above, pinned so it is a decision and not a surprise: with no Allow or
    Disallow between them, a delay-only group and the agent lines after it are ONE group. It errs
    toward obeying -- slower, or blocked -- never toward a path a site meant to close."""
    # a `*` delay followed by another crawler's ban: the ban reaches `*`, so it binds us too
    assert _allows(monkeypatch, "User-agent: *\nCrawl-delay: 10\n\nUser-agent: otherbot\nDisallow: /\n") is False
    # a `*` delay followed by our own group: the delay is ours too
    assert _delay(monkeypatch, "User-agent: *\nCrawl-delay: 30\n\nUser-agent: PivotaAgent\nAllow: /\n") == 30.0
    # an Allow or Disallow between them ends the first group, as before
    assert _allows(monkeypatch, "User-agent: *\nDisallow: /tmp\nCrawl-delay: 10\n\nUser-agent: otherbot\nDisallow: /\n") is True


# --- the audit crawler: PivotaAuditAgent, and PivotaAuditBot before it -------------------------

def test_the_audit_identity_is_pivotaauditagent_and_every_audit_lane_sends_it() -> None:
    from services import brand_product_discovery, co_occurrence_finder, external_seed_destination_liveness
    from services import official_domain_liveness

    assert ci.AUDIT_ROBOTS_PRODUCT_TOKEN == "PivotaAuditAgent" == ci.robots_product_token(ci.audit_user_agent("x"))
    assert ci.AUDIT_ROBOTS_PRODUCT_TOKENS == ("PivotaAuditAgent", "PivotaAuditBot")
    assert not set(n.lower() for n in ci.AUDIT_ROBOTS_PRODUCT_TOKENS) & set(n.lower() for n in ci.ROBOTS_PRODUCT_TOKENS)
    for agent in (brand_product_discovery._USER_AGENT, co_occurrence_finder._USER_AGENT,
                  external_seed_destination_liveness.USER_AGENT, official_domain_liveness.USER_AGENT):
        assert agent.startswith(ci.AUDIT_USER_AGENT_PREFIX) and "PivotaAuditBot" not in agent
        assert ci.robots_tokens(agent) == ci.AUDIT_ROBOTS_PRODUCT_TOKENS


@pytest.mark.parametrize("agent", [AUDIT_AGENT, OLD_AUDIT_AGENT], ids=["new-audit-agent", "old-audit-agent"])
@pytest.mark.parametrize("agent_line", ["PivotaAuditAgent", "PivotaAuditAgent/1.0", "PivotaAuditBot", "pivotaauditbot/*"])
def test_an_audit_group_by_either_name_binds_the_audit_lane(monkeypatch: pytest.MonkeyPatch, agent: str, agent_line: str) -> None:
    robots = f"User-agent: *\nAllow: /\n\nUser-agent: {agent_line}\nDisallow: /products/\n"
    assert _allows(monkeypatch, robots, agent=agent) is False
    assert _allows(monkeypatch, robots, agent=agent, url="https://shop.example/about") is True


def test_an_audit_agent_allow_does_not_lift_an_audit_bot_disallow(monkeypatch: pytest.MonkeyPatch) -> None:
    robots = "User-agent: PivotaAuditAgent\nAllow: /\n\nUser-agent: PivotaAuditBot\nDisallow: /products/\n"
    assert _allows(monkeypatch, robots, agent=AUDIT_AGENT) is False
    assert _delay(monkeypatch, "User-agent: PivotaAuditAgent\nDisallow: /tmp\nCrawl-delay: 2\n\n"
                               "User-agent: PivotaAuditBot\nCrawl-delay: 6\n", agent=AUDIT_AGENT) == 6.0


@pytest.mark.parametrize("ours", ["PivotaAgent", "PivotaBot"])
@pytest.mark.parametrize("audit", ["PivotaAuditAgent", "PivotaAuditBot"])
def test_neither_identity_is_bound_by_the_others_groups(monkeypatch: pytest.MonkeyPatch, ours: str, audit: str) -> None:
    ours_closed = f"User-agent: *\nAllow: /\n\nUser-agent: {ours}\nDisallow: /\nCrawl-delay: 9\n"
    assert _allows(monkeypatch, ours_closed) is False
    assert _allows(monkeypatch, ours_closed, agent=AUDIT_AGENT) is True
    assert _allows(monkeypatch, ours_closed, agent=OLD_AUDIT_AGENT) is True
    assert _delay(monkeypatch, ours_closed, agent=AUDIT_AGENT) is None
    audit_closed = f"User-agent: *\nAllow: /\n\nUser-agent: {audit}\nDisallow: /\nCrawl-delay: 9\n"
    assert _allows(monkeypatch, audit_closed, agent=AUDIT_AGENT) is False
    assert _allows(monkeypatch, audit_closed) is True
    assert _allows(monkeypatch, audit_closed, agent=OLD_AGENT) is True
    assert _delay(monkeypatch, audit_closed) is None
