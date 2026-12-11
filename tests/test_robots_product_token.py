"""robots.txt groups are matched on our PRODUCT TOKENS, through the real call path.

Every robots caller passes `crawl_identity.robots_user_agent(...)` -- the full declared
User-Agent, "Mozilla/5.0 (compatible; PivotaAgent/1.0; ...)". `urllib.robotparser` keeps only the
text before the first "/" of the agent it is asked about, so that string matched as "Mozilla": a
group naming this crawler (Disallow or Crawl-delay) was never applied, only `*` groups were. And
the parser compares a group's WHOLE `User-agent:` value, so `PivotaAgent/1.0` never matched the
token either, where Google strips the version and applies the group.

The crawler was named PivotaBot before it was PivotaAgent, and groups sites wrote for that name
still bind it. The rule (`crawl_politeness._binding_tokens`): every group naming PivotaAgent or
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

#: What `jobs/reap_cart_proof_refresh.py`, `jobs/enrichment_cart_variant_proof.py` and
#: `services/external_offers_service.py` hand to `crawl_politeness` today.
REAL_AGENT = ci.robots_user_agent(ci.DECLARED_USER_AGENT)
#: The User-Agent this crawler declared before the rename (an EXTERNAL_OFFER_USER_AGENT override
#: may still send it).
OLD_AGENT = "Mozilla/5.0 (compatible; PivotaBot/1.0; +https://pivota.cc)"
#: A lane's own unsigned agent (the audit lanes'), which must NOT pick up this crawler's groups.
AUDIT_AGENT = "PivotaAuditBot/1.0 (+https://pivota.cc/about/audit-bot; audits)"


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
    assert ci.robots_product_token(AUDIT_AGENT) == "PivotaAuditBot"
    assert ci.robots_tokens(AUDIT_AGENT) == ("PivotaAuditBot",)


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
    assert _delay(monkeypatch, "User-agent: *\nCrawl-delay: 30\n\nUser-agent: PivotaAgent\nCrawl-delay: 4\n\n"
                               "User-agent: PivotaBot\nDisallow: /cart\n") == 4.0


def test_a_crawl_delay_over_the_cap_refuses_in_before_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"shop.example": "User-agent: *\nAllow: /\n\nUser-agent: PivotaBot\nCrawl-delay: 86400\n"})
    with pytest.raises(cp.CrawlDelayTooLong):
        asyncio.run(cp.before_request("https://shop.example/products/x", user_agent=REAL_AGENT, max_wait=0))


def test_the_crawl_delay_is_read_per_agent_not_cached_for_the_first_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lanes with different agents share the per-host robots cache. The audit lane asking first
    must not leave its `*` delay behind for us, nor ours for the audit lane."""
    fetched = _serve(monkeypatch, {"shop.example": "User-agent: *\nCrawl-delay: 1\n\nUser-agent: PivotaAgent\nCrawl-delay: 7\n"})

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


def test_only_user_agent_values_are_cut_to_their_token() -> None:
    lines = ["User-agent: PivotaAgent/1.0 # ours", "", "user-agent:Other/*", "User-agent: *",
             "Disallow: /a/b/c", "Allow: /x/1.0", "Sitemap: https://shop.example/s.xml"]
    assert cp._product_token_agent_lines(lines) == [
        "User-agent: PivotaAgent", "", "User-agent: Other", "User-agent: *",
        "Disallow: /a/b/c", "Allow: /x/1.0", "Sitemap: https://shop.example/s.xml"]
