"""jobs/live_total_p0_measure.py: the P0 probe A runner. No store is contacted (the quote is faked)."""

from __future__ import annotations

import asyncio
import json

import pytest

from jobs import live_total_p0_measure as job
from tests.test_crawl_politeness import _serve_robots
from services import crawl_identity, crawl_politeness
from services import woo_store_api_cart_quote as q

TARGETS = json.dumps([{"host": "shop-a.example", "product_id": "101"}, {"host": "shop-b.example", "product_id": "7"}])
ADDRESS = json.dumps({"country": "US", "state": "CA", "postcode": "94000", "city": "Testville", "address_1": "1 Secret Rd"})


_REAL_ROBOTS_ALLOWS = crawl_politeness.robots_allows


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv(job.TARGETS_ENV, TARGETS)
    monkeypatch.setenv(job.ADDRESS_ENV, ADDRESS)
    monkeypatch.delenv(job.GATE_ENV, raising=False)
    calls = []

    async def fake_quote(host, pid, qty, address):
        calls.append((host, pid, qty, address))
        return q.WooCartQuote(host=host, product_id=pid, quantity=qty, stage="read")

    async def allow(url, *, user_agent):
        return True

    async def slot(url, *, user_agent, max_wait=None):
        return None

    monkeypatch.setattr(q, "quote", fake_quote)
    monkeypatch.setattr(crawl_politeness, "robots_allows", allow)
    monkeypatch.setattr(crawl_politeness, "await_slot", slot)
    monkeypatch.setattr(job, "STORE_GAP_S", 0.0)
    return calls


def _lines(out):
    return [l for l in out.splitlines() if l.strip()]


def test_plan_contacts_no_store_and_needs_no_gate(env, capsys):
    assert job.main(["--plan"]) == 0
    out = capsys.readouterr().out
    assert env == [] and "LIVE_TOTAL_P0_PLAN" in out and "LIVE_TOTAL_P0_DISABLED" not in out
    plan = json.loads(out.split("LIVE_TOTAL_P0_PLAN ", 1)[1].splitlines()[0])
    assert plan["targets"] == 2 and plan["hosts"] == ["shop-a.example", "shop-b.example"]


def test_the_gate_off_contacts_nobody(env, capsys):
    assert job.main([]) == 0
    assert env == [] and "LIVE_TOTAL_P0_DISABLED" in capsys.readouterr().out


def test_a_run_asks_each_store_once(env, capsys, monkeypatch):
    monkeypatch.setenv(job.GATE_ENV, "1")
    assert job.main(["--quantity", "2"]) == 0
    out = capsys.readouterr().out
    assert [(h, p, n) for h, p, n, _ in env] == [("shop-a.example", "101", 2), ("shop-b.example", "7", 2)]
    assert '"asked":2' in out and '"read":2' in out


def test_the_address_is_never_printed(env, capsys, monkeypatch):
    monkeypatch.setenv(job.GATE_ENV, "1")
    job.main([])
    out = capsys.readouterr()
    for secret in ("Secret Rd", "94000", "Testville"):
        assert secret not in out.out and secret not in out.err


def test_only_limits_to_one_store(env, monkeypatch, capsys):
    monkeypatch.setenv(job.GATE_ENV, "1")
    assert job.main(["--only", "shop-b.example"]) == 0
    assert [h for h, *_ in env] == ["shop-b.example"]
    assert job.main(["--only", "nope.example"]) == 2


def test_robots_disallow_skips_the_store(env, monkeypatch, capsys):
    async def deny(url, *, user_agent):
        assert user_agent == crawl_identity.DECLARED_USER_AGENT
        return "shop-a" not in url
    monkeypatch.setattr(crawl_politeness, "robots_allows", deny)
    asked, read, skipped = asyncio.run(job.run(json.loads(TARGETS), json.loads(ADDRESS), 1, gap_s=0.0, quote_fn=q.quote))
    assert (asked, read, skipped) == (1, 1, 1) and [h for h, *_ in env] == ["shop-b.example"]
    assert '"skipped":"robots"' in capsys.readouterr().out


def test_robots_get_the_full_declared_user_agent():
    assert job.ROBOTS_USER_AGENT == crawl_identity.DECLARED_USER_AGENT


@pytest.mark.parametrize("group", ["PivotaBot", "PivotaAgent"])
def test_a_real_robots_file_naming_us_skips_the_store(group, env, monkeypatch, capsys):
    """Through the real crawl_politeness rule: a Disallow aimed at our legacy name (or the current one)
    still skips the store, though the wildcard group allows everything."""
    crawl_politeness.reset_for_tests()
    monkeypatch.delenv("CRAWL_ROBOTS_ENABLED", raising=False)
    monkeypatch.setattr(crawl_politeness, "robots_allows", _REAL_ROBOTS_ALLOWS)
    _serve_robots(monkeypatch, {
        "shop-a.example": f"User-agent: *\nAllow: /\n\nUser-agent: {group}\nDisallow: /wp-json/wc/store/\n",
        "shop-b.example": "User-agent: *\nAllow: /\n\nUser-agent: SomeoneElse\nDisallow: /\n",
    })
    try:
        asked, read, skipped = asyncio.run(job.run(json.loads(TARGETS), json.loads(ADDRESS), 1, gap_s=0.0, quote_fn=q.quote))
    finally:
        crawl_politeness.reset_for_tests()
    assert (asked, read, skipped) == (1, 1, 1) and [h for h, *_ in env] == ["shop-b.example"]
    assert '"skipped":"robots"' in capsys.readouterr().out


def test_a_paced_store_is_skipped(env, monkeypatch, capsys):
    async def paced(url, *, user_agent, max_wait=None):
        raise crawl_politeness.CrawlPaced("x")
    monkeypatch.setattr(crawl_politeness, "await_slot", paced)
    assert asyncio.run(job.run(json.loads(TARGETS), json.loads(ADDRESS), 1, gap_s=0.0, quote_fn=q.quote)) == (0, 0, 2)
    assert env == []


@pytest.mark.parametrize("targets,address", [
    ("[]", ADDRESS),
    (json.dumps([{"host": "a.example", "product_id": "1"}] * 2), ADDRESS),
    (json.dumps([{"host": f"s{i}.example", "product_id": "1"} for i in range(4)]), ADDRESS),
    (json.dumps([{"host": "a.example", "product_id": "1", "x": 1}]), ADDRESS),
    (json.dumps([{"host": "http://a", "product_id": "1"}]), ADDRESS),
    ("not json", ADDRESS),
    (TARGETS, json.dumps({"country": "US", "state": "CA", "postcode": "1", "city": "c", "email": "a@b"})),
    (TARGETS, json.dumps({"country": "US", "state": "CA", "city": "c"})),
    (TARGETS, "nope"),
])
def test_bad_inputs_exit_2_before_any_store(env, monkeypatch, capsys, targets, address):
    monkeypatch.setenv(job.TARGETS_ENV, targets)
    monkeypatch.setenv(job.ADDRESS_ENV, address)
    monkeypatch.setenv(job.GATE_ENV, "1")
    assert job.main([]) == 2 and env == []


def test_quantity_is_one_or_two(env):
    with pytest.raises(SystemExit):
        job.main(["--plan", "--quantity", "3"])
