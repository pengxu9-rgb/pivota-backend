"""jobs/woo_checkout_link_proof.py: who is asked, how often, and what is written.

Most tests fake the store-facing calls (the slug lookup and the preflight), our own reads, the writer and the
clock. The "real transport" section runs the REAL lookup and preflight through the job's own transports (polite,
then paced) against a fake store; tests/test_woo_cart_link_contract_postgres.py runs the whole job end to end on
Postgres, and tests/test_woo_slug_lookup.py / tests/test_woo_checkout_link_preflight.py pin the store calls.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

import jobs.woo_checkout_link_proof as job
from services.woo_checkout_link_preflight import LookupVerdict, Verdict, WooPreflightResult, WooSlugLookup

from tests.test_woo_checkout_link_preflight import Store, _json, cart_doc, product_doc

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
A, B = "shop-a.example", "shop-b.example"
ENV = {job.GATE_ENV: "1", job.MERCHANTS_ENV: f"{A},{B}"}


@pytest.fixture(autouse=True)
def _crawl_state(monkeypatch):
    """Every request passes services.crawl_politeness: no real robots.txt read and no per-host sleeping unless a
    test serves robots.txt itself, and no politeness or breaker state carried between tests."""
    from services import crawl_ip_throttle, crawl_politeness, shopify_edge_pacer

    monkeypatch.setenv("CRAWL_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("CRAWL_ROBOTS_ENABLED", "false")
    monkeypatch.setenv("CRAWL_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.delenv("CRAWL_SHOPIFY_EDGE_PACER_ENABLED", raising=False)
    for mod in (crawl_politeness, shopify_edge_pacer, crawl_ip_throttle):
        mod.reset_for_tests()
    yield
    for mod in (crawl_politeness, shopify_edge_pacer, crawl_ip_throttle):
        mod.reset_for_tests()


def pk(host: str, n: int) -> str:
    return f"prod::external_seed::external_seed::ext_{host.split('.')[0]}_{n}"


def found(pid: str = "4711", ptype: str = "simple", **kw: Any) -> WooSlugLookup:
    return WooSlugLookup(shop_domain=kw.pop("shop_domain", A), slug="x", verdict=LookupVerdict.FOUND,
                         product_id=pid, product_type=ptype, requests=1, **kw)


def lk(verdict: LookupVerdict, **kw: Any) -> WooSlugLookup:
    retryable = verdict in (LookupVerdict.BLOCKED_UNKNOWN, LookupVerdict.TRANSPORT_ERROR)
    return WooSlugLookup(shop_domain=A, slug="x", verdict=verdict, retryable=retryable, requests=1, **kw)


def pre(verdict: Verdict = Verdict.ELIGIBLE, **kw: Any) -> WooPreflightResult:
    base: Dict[str, Any] = dict(shop_domain=A, product_id="4711", verdict=verdict, product_type="simple",
                                price_minor=2075, currency="USD", card_available=True, requests=3,
                                guest_cart_maybe_created=verdict is Verdict.ELIGIBLE)
    base.update(kw)
    return WooPreflightResult(**base)


class World:
    """Fakes for everything `run` touches, with call logs."""

    def __init__(self, products: Optional[Dict[str, int]] = None, *, lookups: Any = None, preflights: Any = None,
                 skip: Optional[Dict[str, str]] = None, priors: Optional[Dict[str, List[Dict[str, Any]]]] = None,
                 present: bool = True, record_fails: bool = False, robots: Optional[Dict[str, bool]] = None) -> None:
        self.products = products if products is not None else {A: 1}
        self.lookups, self.preflights = lookups or {}, preflights or {}
        self.skip, self.priors, self.present, self.record_fails = skip or {}, priors or {}, present, record_fails
        self.lookup_calls: List[Dict[str, Any]] = []
        self.preflight_calls: List[Dict[str, Any]] = []
        self.records: List[Dict[str, Any]] = []
        self.candidate_calls: List[Any] = []
        self.sleeps: List[float] = []
        self.robots, self.robots_calls = robots or {}, []  # type: ignore[var-annotated]
        self.t = 0.0

    def _next(self, table: Dict[str, Any], key: str, default: Any) -> Any:
        value = table.get(key, default)
        if isinstance(value, list):
            return value.pop(0) if len(value) > 1 else value[0]
        return value

    async def candidates(self, host: str, *, limit: int) -> List[job.Candidate]:
        self.candidate_calls.append((host, limit))
        return [job.Candidate(product_key=pk(host, n), merchant_host=host, market="US")
                for n in range(min(self.products.get(host, 0), limit))]

    async def our_side(self, c: job.Candidate) -> job.Candidate:
        if c.product_key in self.skip:
            c.skipped = self.skip[c.product_key]
            return c
        c.storefront_host, c.slug, c.currency, c.our_price_minor = c.merchant_host, "linen-tote", "USD", 2075
        return c

    async def lookup(self, *, shop_domain: str, slug: str, client: Any) -> WooSlugLookup:
        self.lookup_calls.append({"shop_domain": shop_domain, "slug": slug})
        self.t += 2
        return self._next(self.lookups, shop_domain, found(shop_domain=shop_domain))

    async def preflight(self, **kw: Any) -> WooPreflightResult:
        self.preflight_calls.append(kw)
        self.t += 6
        return self._next(self.preflights, kw["shop_domain"], pre(shop_domain=kw["shop_domain"]))

    async def record(self, **fields: Any) -> None:
        if self.record_fails:
            raise RuntimeError("db down")
        self.records.append(fields)

    async def prior(self, product_key: str) -> List[Dict[str, Any]]:
        return self.priors.get(product_key, [])

    async def robots_allow(self, host: str) -> bool:
        self.robots_calls.append(host)
        return self.robots.get(host, True)

    async def is_present(self) -> bool:
        return self.present

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s

    def clock(self) -> float:
        return self.t

    def run(self, **kw: Any) -> job.RunSummary:
        lines: List[str] = []
        args: Dict[str, Any] = dict(
            environ=ENV, candidates_fn=self.candidates, our_side_fn=self.our_side, lookup_fn=self.lookup,
            preflight_fn=self.preflight, record_fn=self.record, prior_fn=self.prior, present_fn=self.is_present,
            robots_fn=self.robots_allow,
            transport=httpx.MockTransport(lambda r: pytest.fail(f"no raw request expected: {r.url}")),
            clock=self.clock, sleep=self.sleep, now_fn=lambda: NOW, emit=lines.append, stamp="20261210T120000Z")
        args.update(kw)
        summary = asyncio.run(job.run(**args))
        self.lines = lines
        return summary


# ── the gate, the list, the table ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "enabled", " 1 x"])
def test_with_the_gate_off_nothing_is_read_asked_or_written(value):
    env = {job.MERCHANTS_ENV: A} if value is None else {job.GATE_ENV: value, job.MERCHANTS_ENV: A}
    w = World()
    s = w.run(environ=env)
    assert (s.gate_enabled, s.exit_code, w.candidate_calls, w.lookup_calls, w.records) == (False, 0, [], [], [])
    s = w.run(environ=env, dry_run=True)
    assert (s.gate_enabled, w.candidate_calls, w.lookup_calls) == (False, [], [])


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_the_gate_takes_only_the_four_words(value):
    assert job.gate_enabled({job.GATE_ENV: value}) is True


def test_a_plan_reads_our_side_only_even_with_the_gate_off():
    w = World({A: 2})
    s = w.run(environ={job.MERCHANTS_ENV: A}, plan=True)
    assert (s.plan, s.products, w.lookup_calls, w.preflight_calls, w.records) == (True, 2, [], [], [])
    assert s.counts == {"PLANNED": 2} and s.exit_code == 0


def test_a_dry_run_asks_but_writes_nothing():
    w = World()
    s = w.run(dry_run=True)
    assert len(w.preflight_calls) == 1 and w.records == []
    assert (s.asked, s.written, s.definite) == (1, 0, 1) and "written=ELIGIBLE recorded=-" in w.lines[0]


@pytest.mark.parametrize("raw,want", [
    ("shop-a.example", ["shop-a.example"]),
    (" www.shop-a.example , shop-a.example,shop-b.example,", ["shop-a.example", "shop-b.example"]),
    ("SHOP-A.example", ["shop-a.example"]),
])
def test_the_store_list_is_folded_by_the_one_www_rule(raw, want):
    assert job.store_hosts({job.MERCHANTS_ENV: raw}) == want


@pytest.mark.parametrize("raw", ["", " , ", "shop-a.example:8443", "https://shop-a.example", "127.0.0.1",
                                 "shop a.example", ",".join(f"s{i}.example" for i in range(job.MAX_STORES + 1))])
def test_a_bad_store_list_asks_nothing_and_exits_2(raw):
    w = World()
    s = w.run(environ={job.GATE_ENV: "1", job.MERCHANTS_ENV: raw})
    assert (s.exit_code, w.candidate_calls, w.lookup_calls) == (job.EXIT_NOTHING_ASKED, [], [])
    assert s.error


def test_only_restricts_to_listed_stores_and_an_unlisted_one_asks_nothing():
    w = World({A: 1, B: 1})
    s = w.run(only=["www.shop-b.example"])
    assert [c[0] for c in w.candidate_calls] == [B] and s.stores == 1
    w = World({A: 1, B: 1})
    s = w.run(only=["other.example"])
    assert (s.exit_code, w.candidate_calls) == (job.EXIT_NOTHING_ASKED, [])


@pytest.mark.parametrize("mode", [{}, {"dry_run": True}, {"plan": True}], ids=["apply", "dry-run", "plan"])
def test_without_the_table_no_store_is_asked_and_it_exits_2(mode):
    """Review of 36b56525f, item 3: a dry run makes real carts too, and the candidate read orders by the proofs, so
    every mode needs the table (only a gate-off run reads nothing at all)."""
    w = World(present=False)
    s = w.run(**mode)
    assert (s.exit_code, w.candidate_calls, w.lookup_calls) == (job.EXIT_NOTHING_ASKED, [], [])
    assert "315" in s.error


# ── one product ──────────────────────────────────────────────────────────────────────────────


def test_an_eligible_simple_product_is_written_with_its_evidence():
    w = World()
    s = w.run()
    [call] = w.preflight_calls
    assert (call["shop_domain"], call["product_id"], call["expected_currency"], call["expected_price_minor"],
            call["quantity"]) == (A, "4711", "USD", 2075, 1)
    assert re.fullmatch(r"clk_[A-Za-z0-9_-]{6,64}", call["click_id"])
    [rec] = w.records
    assert rec == {"product_key": pk(A, 0), "sku_key": pk(A, 0) + "::canonical", "shop_host": A,
                   "woo_product_id": "4711", "product_type": "simple", "verdict": "ELIGIBLE", "price_minor": 2075,
                   "currency": "USD", "card_available": True, "checked_at": NOW}
    assert (s.exit_code, s.asked, s.written, s.guest_carts, s.counts) == (0, 1, 1, 1, {"ELIGIBLE": 1})


def test_every_click_id_is_distinct_and_fits_the_link_builder():
    from services.outbound_links_service import build_woo_checkout_link

    w = World({A: 3})
    w.run()
    ids = [c["click_id"] for c in w.preflight_calls]
    assert len(set(ids)) == 3
    assert all(build_woo_checkout_link(shop_domain=A, product_id="4711", click_id=i, quantity=1) for i in ids)


@pytest.mark.parametrize("verdict,over", [
    (Verdict.PRICE_DRIFT, {"price_minor": 2399, "price_drift_minor": 201, "card_available": None}),
    (Verdict.NO_CARD_PAYMENT, {"card_available": False}),
    (Verdict.CHECKOUT_LINK_ABSENT, {}), (Verdict.CHECKOUT_LINK_REFUSED, {}), (Verdict.CLICK_ID_DROPPED, {}),
    (Verdict.CURRENCY_MISMATCH, {"currency": "EUR", "card_available": None}),
    (Verdict.PRODUCT_UNAVAILABLE, {"card_available": None}), (Verdict.PRODUCT_GONE, {"product_type": None,
                                                                                     "price_minor": None,
                                                                                     "currency": None,
                                                                                     "card_available": None}),
    (Verdict.STORE_API_ABSENT, {"product_type": None, "price_minor": None, "currency": None, "card_available": None}),
    (Verdict.CARD_PAYMENT_UNVERIFIED, {"card_available": None}),
])
def test_a_definite_refusal_replaces_the_proof(verdict, over):
    w = World(preflights={A: pre(verdict, **over)})
    s = w.run()
    [rec] = w.records
    assert rec["verdict"] == verdict.value and rec["woo_product_id"] == "4711"
    expected = pre(verdict, **over)
    assert (rec["price_minor"], rec["currency"], rec["card_available"], rec["product_type"]) == (
        expected.price_minor, expected.currency, expected.card_available, expected.product_type)
    assert (s.definite, s.indefinite, s.exit_code) == (1, 0, 0)


@pytest.mark.parametrize("verdict", [Verdict.BLOCKED_UNKNOWN, Verdict.TRANSPORT_ERROR, Verdict.INVALID_INPUT])
def test_an_indefinite_answer_writes_nothing(verdict):
    w = World(preflights={A: pre(verdict, retryable=False, guest_cart_maybe_created=False)})
    s = w.run()
    assert w.records == [] and (s.indefinite, s.definite, s.written) == (1, 0, 0)


@pytest.mark.parametrize("ptype", ["variable", "grouped", "external", "bundle"])
def test_a_product_that_is_not_simple_is_unsupported_without_a_cart(ptype):
    w = World(lookups={A: found(ptype=ptype)})
    s = w.run()
    assert w.preflight_calls == []
    [rec] = w.records
    assert (rec["verdict"], rec["product_type"], rec["woo_product_id"], rec["price_minor"]) == (
        "PRODUCT_TYPE_UNSUPPORTED", ptype, "4711", None)
    assert (s.guest_carts, s.definite) == (0, 1)


@pytest.mark.parametrize("verdict,written", [
    (LookupVerdict.NOT_FOUND, "SLUG_NOT_FOUND"), (LookupVerdict.AMBIGUOUS, "SLUG_AMBIGUOUS"),
    (LookupVerdict.STORE_API_ABSENT, "STORE_API_ABSENT"),
])
def test_a_page_that_names_no_product_replaces_an_old_proof_under_its_old_id(verdict, written):
    old = {"product_key": pk(A, 0), "sku_key": pk(A, 0) + "::canonical", "woo_product_id": "4600",
           "verdict": "ELIGIBLE"}
    w = World(lookups={A: lk(verdict)}, priors={pk(A, 0): [old]})
    s = w.run()
    [rec] = w.records
    assert (rec["verdict"], rec["woo_product_id"], rec["price_minor"], rec["card_available"]) == (
        written, "4600", None, None)
    assert w.preflight_calls == [] and s.definite == 1
    assert len(w.lookup_calls) == 2 and w.sleeps == [job.RETRY_DELAY_S]  # said twice, RETRY_DELAY_S apart


@pytest.mark.parametrize("verdict", [LookupVerdict.NOT_FOUND, LookupVerdict.AMBIGUOUS, LookupVerdict.STORE_API_ABSENT])
def test_a_page_that_names_no_product_once_does_not_replace_a_good_proof(verdict):
    """Review of 36b56525f, item 4: one `200 []` (a cache, a plugin glitch) must not erase an ELIGIBLE proof."""
    old = {"product_key": pk(A, 0), "sku_key": pk(A, 0) + "::canonical", "woo_product_id": "4600",
           "verdict": "ELIGIBLE"}
    w = World(lookups={A: [lk(verdict), found()]}, priors={pk(A, 0): [old]})
    s = w.run()
    assert [r["verdict"] for r in w.records] == ["ELIGIBLE"] and len(w.preflight_calls) == 1
    assert s.outcomes[0].attempts == 3 and w.sleeps == [job.RETRY_DELAY_S]


def test_a_page_that_names_no_product_and_has_no_proof_writes_nothing():
    w = World(lookups={A: lk(LookupVerdict.NOT_FOUND)},
              priors={pk(A, 0): [{"sku_key": pk(A, 0) + "::v:1", "woo_product_id": "1"}]})
    s = w.run()
    assert w.records == [] and (s.definite, s.indefinite, s.exit_code) == (1, 0, 0)


@pytest.mark.parametrize("reason", ["market_not_a2a", "ours_row_unpriced", "slug_unsupported"])
def test_a_product_we_would_not_sell_is_never_asked_about(reason):
    w = World({A: 2}, skip={pk(A, 0): reason})
    s = w.run()
    assert len(w.lookup_calls) == 1 and s.skipped == 1 and s.counts["SKIPPED"] == 1
    assert f"skipped={reason}" in w.lines[0]


# ── the caps ─────────────────────────────────────────────────────────────────────────────────


def test_a_result_after_the_cart_step_is_never_retried():
    w = World(preflights={A: pre(Verdict.BLOCKED_UNKNOWN, retryable=True, guest_cart_maybe_created=True)})
    w.run()
    assert len(w.preflight_calls) == 1 and w.sleeps == []


@pytest.mark.parametrize("first,second", [
    (lk(LookupVerdict.BLOCKED_UNKNOWN), lk(LookupVerdict.NOT_FOUND)),
    (lk(LookupVerdict.TRANSPORT_ERROR), lk(LookupVerdict.AMBIGUOUS)),
    (lk(LookupVerdict.NOT_FOUND), lk(LookupVerdict.AMBIGUOUS)),
    (lk(LookupVerdict.AMBIGUOUS), lk(LookupVerdict.STORE_API_ABSENT)),
], ids=["503-then-empty", "transport-then-ambiguous", "empty-then-ambiguous", "ambiguous-then-no-route"])
def test_a_refusal_the_two_lookups_do_not_both_give_writes_nothing(first, second):
    """Review of 2b28f440e, M1: a refusal is written only when EVERY lookup gave that same refusal. A 503 then
    one `200 []`, or two different refusals, keep the ELIGIBLE proof and count as indefinite."""
    old = {"product_key": pk(A, 0), "sku_key": pk(A, 0) + "::canonical", "woo_product_id": "4600",
           "verdict": "ELIGIBLE"}
    w = World(lookups={A: [first, second]}, priors={pk(A, 0): [old]})
    s = w.run()
    assert w.records == [] and len(w.lookup_calls) == 2 and w.preflight_calls == []
    assert (s.indefinite, s.definite) == (1, 0)
    assert s.outcomes[0].lookup_verdicts == [first.verdict, second.verdict]


def test_a_retryable_failure_before_the_cart_is_asked_once_more_later():
    w = World(preflights={A: [pre(Verdict.TRANSPORT_ERROR, retryable=True, guest_cart_maybe_created=False),
                              pre(Verdict.ELIGIBLE)]})
    s = w.run()
    assert len(w.preflight_calls) == 2 and w.sleeps == [job.RETRY_DELAY_S]
    assert [r["verdict"] for r in w.records] == ["ELIGIBLE"] and s.outcomes[0].attempts == 3


def test_a_retry_is_asked_only_once():
    bad = pre(Verdict.TRANSPORT_ERROR, retryable=True, guest_cart_maybe_created=False)
    w = World(preflights={A: [bad, bad, bad]})
    w.run()
    assert len(w.preflight_calls) == job.MAX_ATTEMPTS == 2


def test_a_retryable_lookup_is_asked_once_more_and_a_definite_one_is_not():
    w = World(lookups={A: [lk(LookupVerdict.TRANSPORT_ERROR), found()]})
    w.run()
    assert len(w.lookup_calls) == 2 and len(w.preflight_calls) == 1
    assert w.sleeps == [job.RETRY_DELAY_S]  # asked again later, never at once
    w = World(lookups={A: found(ptype="variable")})
    w.run()
    assert len(w.lookup_calls) == 1 and w.sleeps == []


def test_a_throttled_lookup_ends_that_store_for_the_run_and_waits_for_nothing():
    w = World({A: 3, B: 2}, lookups={A: lk(LookupVerdict.BLOCKED_UNKNOWN, throttled="429")})
    s = w.run()
    assert [c["shop_domain"] for c in w.lookup_calls].count(A) == 1
    assert [c["shop_domain"] for c in w.lookup_calls].count(B) == 2
    assert (s.store_stopped, s.indefinite, w.sleeps) == (2, 1, [])
    assert s.counts["STORE_THROTTLED"] == 2


def test_a_throttled_preflight_is_not_retried_and_ends_the_store():
    w = World({A: 3}, preflights={A: pre(Verdict.BLOCKED_UNKNOWN, retryable=True, throttled="challenge_403",
                                         guest_cart_maybe_created=False)})
    s = w.run()
    assert len(w.preflight_calls) == 1 and w.sleeps == [] and s.counts["STORE_THROTTLED"] == 2


def test_at_most_the_cap_of_products_per_store_is_asked():
    w = World({A: 50})
    s = w.run(products_per_store=999)
    assert sorted(w.candidate_calls) == [(A, job.CANDIDATE_ROWS_PER_STORE), (B, job.CANDIDATE_ROWS_PER_STORE)]
    assert (s.asked, s.store_cap, len(w.preflight_calls)) == (job.MAX_PRODUCTS_PER_STORE, 30, job.MAX_PRODUCTS_PER_STORE)
    assert s.guest_carts == job.MAX_PRODUCTS_PER_STORE and s.counts["STORE_CAP"] == 30 and s.exit_code == 0


def test_a_product_skipped_on_our_side_does_not_use_up_the_cap():
    """Review of 36b56525f: the cap counts products ASKED, so a store whose first rows we would not sell is still
    asked about MAX_PRODUCTS_PER_STORE products."""
    w = World({A: 25}, skip={pk(A, n): "ours_row_unpriced" for n in range(5)})
    s = w.run()
    assert (s.skipped, s.asked, s.store_cap) == (5, job.MAX_PRODUCTS_PER_STORE, 0)


def test_two_products_in_a_row_without_an_answer_end_the_store():
    """Review of 36b56525f, item 5: a WAF's plain 403 or an outage is not a throttle; after two products in a row
    that got no definite answer the store is done for the run."""
    unknown = pre(Verdict.BLOCKED_UNKNOWN, retryable=False, guest_cart_maybe_created=False)
    w = World({A: 5, B: 1}, preflights={A: [unknown, pre(), unknown, unknown, pre()]})
    s = w.run()
    assert [c["shop_domain"] for c in w.preflight_calls].count(A) == 4  # a definite answer resets the count
    assert s.counts["STORE_UNREADABLE"] == 1 and s.store_stopped == 1
    assert [c["shop_domain"] for c in w.preflight_calls].count(B) == 1  # the other store goes on


def test_two_lookups_in_a_row_without_an_answer_end_the_store_too():
    w = World({A: 4}, lookups={A: lk(LookupVerdict.TRANSPORT_ERROR)})
    s = w.run()
    assert len(w.lookup_calls) == 2 * job.MAX_ATTEMPTS and w.preflight_calls == []
    assert (s.asked, s.indefinite, s.counts["STORE_UNREADABLE"]) == (2, 2, 2)


def test_a_store_whose_robots_txt_refuses_a_path_is_never_asked():
    w = World({A: 3, B: 1}, robots={A: False})
    s = w.run()
    assert [c["shop_domain"] for c in w.lookup_calls] == [B] and w.robots_calls.count(A) == 1
    assert (s.robots_refused, s.counts["STORE_ROBOTS_DISALLOWED"], [r["shop_host"] for r in w.records]) == (1, 2, [B])
    assert "polite=robots" in next(line for line in w.lines if A in line)


def test_a_store_whose_products_cannot_be_read_is_counted_and_the_others_go_on():
    w = World({A: 1, B: 1})
    real = w.candidates

    async def candidates(host: str, *, limit: int) -> List[job.Candidate]:
        if host == A:
            raise RuntimeError("statement timeout")
        return await real(host, limit=limit)

    s = w.run(candidates_fn=candidates)
    assert (s.store_errors, s.asked, s.exit_code) == (1, 1, job.EXIT_RECORD_FAILED)
    assert any("STORE_ERROR RuntimeError" in line for line in w.lines)


def test_the_store_order_turns_by_the_day():
    """A budget that runs short must not starve the same stores every day."""
    from datetime import timedelta

    orders = []
    for day in range(2):
        w = World({A: 1, B: 1})
        w.run(concurrency=1, now_fn=lambda d=day: NOW + timedelta(days=d))
        orders.append([c[0] for c in w.candidate_calls])
    assert sorted(orders) == [[A, B], [B, A]]


def test_a_product_starts_only_with_its_worst_case_left_in_the_budget():
    w = World({A: 5})
    budget = job.PRODUCT_RESERVE_S + 10  # the first product fits; after it (8 s) the second does not
    s = w.run(budget_s=budget)
    assert len(w.preflight_calls) == 1 + int((budget - job.PRODUCT_RESERVE_S) // 8)
    assert s.budget_stopped == 5 - len(w.preflight_calls) and s.exit_code == job.EXIT_BUDGET


def test_the_reserve_covers_a_products_worst_case():
    """Review of 36b56525f, item 2. Each request may take one apex/www hop. The lookup: 2 attempts = 4. The
    preflight: a first attempt that failed before the cart (product, cart read) = 4, then a full one = 6. Each
    waits behind every other store in flight for its pacing slot, then its polite slot, then its timeout; plus the
    two retry waits."""
    assert job.PRODUCT_MAX_REQUESTS == 2 * 2 + 2 * 2 + 3 * 2 == 14
    per_request = job.MAX_CONCURRENCY * job.MIN_REQUEST_INTERVAL_S + job.POLITE_MAX_WAIT_S + job.REQUEST_TIMEOUT_S
    assert job.PRODUCT_RESERVE_S >= job.PRODUCT_MAX_REQUESTS * per_request + 2 * job.RETRY_DELAY_S
    assert job.PRODUCT_RESERVE_S < job.DEFAULT_BUDGET_S  # a run can still ask something


def test_the_real_preflight_never_makes_more_requests_than_the_reserve_assumes():
    """The bound above, reached by the real lookup and preflight: every request is answered through a www hop; the
    first lookup fails retryably, the first preflight fails retryably at the cart read (before the cart), the
    second goes all the way through the checkout link."""
    from urllib.parse import urlencode

    hops: List[str] = []
    failed: set = set()
    routes = _store_routes(f"www.{A}")

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append(request.url.host)
        if not request.url.host.startswith("www."):
            return httpx.Response(301, headers={"location": f"https://www.{A}{request.url.raw_path.decode()}"})
        path = request.url.path
        if path in ("/wp-json/wc/store/v1/products", "/wp-json/wc/store/v1/cart") and path not in failed:
            failed.add(path)
            return httpx.Response(503, content=b"down")  # retryable, not a throttle (no Retry-After)
        if path == "/checkout-link/":
            kept = [(k, v) for k, v in request.url.params.multi_items() if k != "products"] + [("session", "t")]
            return httpx.Response(302, headers={"location": f"https://www.{A}/checkout/?{urlencode(kept)}"})
        return routes[(request.url.host, path)](request)

    w = World({A: 1})
    import functools
    import services.woo_checkout_link_preflight as wp

    store = Store({})
    s = w.run(only=[A], transport=httpx.MockTransport(handler),
              lookup_fn=functools.partial(wp.lookup_product_id, resolver=store.resolver),
              preflight_fn=functools.partial(wp.preflight, resolver=store.resolver))
    o = s.outcomes[0]
    assert (o.lookup.verdict, o.attempts, o.result.guest_cart_maybe_created) == (LookupVerdict.FOUND, 4, True), (
        o.lookup, o.result)
    assert s.requests == len(hops) == job.PRODUCT_MAX_REQUESTS, hops


def test_stores_run_side_by_side_at_most_three_at_once():
    seen: List[int] = []
    live = {"n": 0}
    w = World({f"s{i}.example": 1 for i in range(6)})

    async def slow_lookup(*, shop_domain: str, slug: str, client: Any) -> WooSlugLookup:
        live["n"] += 1
        seen.append(live["n"])
        await asyncio.sleep(0.01)
        live["n"] -= 1
        return lk(LookupVerdict.NOT_FOUND)

    env = {job.GATE_ENV: "1", job.MERCHANTS_ENV: ",".join(f"s{i}.example" for i in range(6))}
    w.run(environ=env, lookup_fn=slow_lookup, concurrency=50, sleep=asyncio.sleep)
    assert max(seen) == job.MAX_CONCURRENCY


# ── exit codes ───────────────────────────────────────────────────────────────────────────────


def test_a_failed_write_is_counted_and_exits_4():
    w = World({A: 2}, record_fails=True)
    s = w.run()
    assert (s.record_failures, s.written, s.exit_code) == (2, 0, job.EXIT_RECORD_FAILED)
    assert "recorded=FAILED" in w.lines[0]


def test_a_check_that_raises_is_counted_the_run_goes_on_and_exits_4():
    w = World({A: 2})

    async def boom(**kw: Any) -> WooPreflightResult:
        raise KeyError("bug")

    s = w.run(preflight_fn=boom)
    assert (s.crashed, s.exit_code, len(w.lines)) == (2, job.EXIT_RECORD_FAILED, 2)


def test_more_than_a_quarter_indefinite_exits_1():
    unknown = pre(Verdict.BLOCKED_UNKNOWN, retryable=False, guest_cart_maybe_created=False)
    w = World({A: 3, B: 1}, preflights={A: unknown})
    s = w.run()
    assert (s.asked, s.indefinite, s.store_stopped, s.exit_code) == (3, 2, 1, job.EXIT_INDEFINITE)
    w = World({A: 1, B: 3}, preflights={A: unknown})
    assert w.run().exit_code == 0  # exactly a quarter is not more than a quarter


# ── no leaks, no scheduler ───────────────────────────────────────────────────────────────────


def test_a_line_carries_codes_only():
    w = World(preflights={A: pre(Verdict.CHECKOUT_LINK_REFUSED, reason="redirect_off_store")})
    w.run()
    assert "https://" not in w.lines[0] and "redirect_off_store" in w.lines[0]
    assert set(w.run().to_dict()) >= {"exit_code", "asked", "written", "guest_carts", "requests", "counts"}


def test_the_job_is_never_a_scheduler_job():
    for path in (ROOT / "services" / "audit_scheduler.py", ROOT / "main.py"):
        if path.exists():
            assert "woo_checkout_link_proof" not in path.read_text(encoding="utf-8"), path


def test_the_job_reads_the_loaders_own_constants():
    import routes.agent_commerce_reap as reap_routes
    import routes.agent_commerce_woo_cart as woo_cart

    assert job.CANONICAL_SKU_SUFFIX == reap_routes._CANONICAL_SKU_SUFFIX
    assert job.MIRROR_SOURCE_SYSTEM == woo_cart.MIRROR_SOURCE_SYSTEM
    assert job.LOOKUP_REFUSALS.keys() == {LookupVerdict.NOT_FOUND, LookupVerdict.AMBIGUOUS,
                                          LookupVerdict.STORE_API_ABSENT}


def test_the_cli_refuses_a_dry_run_that_is_also_a_plan(capsys):
    with pytest.raises(SystemExit):
        job.main(["--dry-run", "--plan"])


# ── the real transport: the real lookup and preflight through the job's polite and paced transports ──────────


def _store_routes(host: str) -> Dict[Any, Any]:
    from urllib.parse import urlencode

    def link(request: httpx.Request) -> httpx.Response:
        kept = [(k, v) for k, v in request.url.params.multi_items() if k != "products"] + [("session", "tok1")]
        return httpx.Response(302, headers={"location": f"https://{host}/checkout/?{urlencode(kept)}"})

    return {
        (host, "/wp-json/wc/store/v1/products"): _json([{"id": 123, "slug": "linen-tote", "parent": 0, "type": "simple"}]),
        (host, "/wp-json/wc/store/v1/products/123"): _json(product_doc()),
        (host, "/wp-json/wc/store/v1/cart"): _json(cart_doc()),
        (host, "/checkout-link/"): link,
    }


class PacedClock:
    """A fake clock that only `sleep` moves; every request the store sees is stamped with it."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


def _real_run(store: Store, w: World, clock: PacedClock, robots: Optional[Dict[str, str]] = None, **kw: Any):
    """The job with the REAL lookup and preflight, the REAL polite and paced transports, robots.txt (when given)
    served by `robots` through crawl_politeness's own robots fetch."""
    import functools
    import os

    import services.woo_checkout_link_preflight as wp

    stamped: List[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stamped.append(clock.t)
        return store.handler(request)

    robots_seen: List[httpx.Request] = []

    def robots_handler(request: httpx.Request) -> httpx.Response:
        robots_seen.append(request)
        stamped.append(clock.t)
        body = (robots or {}).get(request.url.host)
        return httpx.Response(200, text=body) if body is not None else httpx.Response(404)

    old = os.environ.get("CRAWL_ROBOTS_ENABLED")
    os.environ["CRAWL_ROBOTS_ENABLED"] = "true" if robots is not None else "false"
    try:
        s = w.run(transport=httpx.MockTransport(handler), clock=clock, sleep=clock.sleep,
                  robots_transport=lambda: httpx.MockTransport(robots_handler),
                  lookup_fn=functools.partial(wp.lookup_product_id, resolver=store.resolver),
                  preflight_fn=functools.partial(wp.preflight, resolver=store.resolver),
                  robots_fn=job.store_robots_allow, **kw)
    finally:
        if old is None:
            os.environ.pop("CRAWL_ROBOTS_ENABLED", None)
        else:
            os.environ["CRAWL_ROBOTS_ENABLED"] = old
    return s, stamped, robots_seen


def test_the_whole_run_is_paced_and_counts_every_request_it_sends():
    """Review of 36b56525f, item 1: the job's own pacing, end to end. Two stores side by side, the real lookup and
    preflight: the summary counts exactly the requests the stores saw, and no two started closer together than
    MIN_REQUEST_INTERVAL_S, whichever store they went to."""
    store = Store({**_store_routes(A), **_store_routes(B)})
    clock = PacedClock()
    w = World({A: 2, B: 2})
    s, stamped, _ = _real_run(store, w, clock)
    assert (s.asked, s.written, s.guest_carts, s.exit_code) == (4, 4, 4, 0), s.to_dict()
    assert s.requests == len(store.requests) == len(stamped) == 4 * 4
    assert {r.url.host for r in store.requests} == {A, B}
    gaps = [b - a for a, b in zip(stamped, stamped[1:])]
    assert gaps and min(gaps) >= job.MIN_REQUEST_INTERVAL_S - 1e-9, gaps
    assert [r["verdict"] for r in w.records] == ["ELIGIBLE"] * 4


def test_robots_txt_refusing_the_checkout_link_ends_the_store_before_any_request():
    """Review of 36b56525f, item 6: a common `Disallow: /checkout` covers `/checkout-link/`. The store is asked
    nothing at all (not even the product list), nothing is written, and the other store goes on."""
    store = Store({**_store_routes(A), **_store_routes(B)})
    w = World({A: 2, B: 1})
    s, _, robots_seen = _real_run(store, w, PacedClock(), robots={A: "User-agent: *\nDisallow: /checkout\n"})
    assert {r.url.host for r in store.requests} == {B} and A in {r.url.host for r in robots_seen}
    assert (s.robots_refused, s.counts["STORE_ROBOTS_DISALLOWED"], [r["shop_host"] for r in w.records]) == (1, 1, [B])


@pytest.mark.parametrize("sibling_robots", ["User-agent: *\nDisallow: /\n", "User-agent: PivotaBot\nDisallow: /\n",
                                            "User-agent: PivotaAgent\nDisallow: /\n"],
                         ids=["star", "pivotabot", "pivotaagent"])
def test_a_hop_to_a_sibling_whose_robots_txt_refuses_ends_the_store(sibling_robots):
    """The upfront check reads the listed host's robots.txt; a store that sends every request to its www sibling,
    whose robots.txt refuses us, is refused at the hop: never sent, not retried, nothing written, store done. The
    gate at the hop matches on our names (PivotaAgent, and the earlier PivotaBot) too."""
    def to_www(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": f"https://www.{A}{request.url.raw_path.decode()}"})

    store = Store({**{key: to_www for key in _store_routes(A)}, **_store_routes(f"www.{A}"), **_store_routes(B)})
    w = World({A: 2, B: 1})
    s, _, _ = _real_run(store, w, PacedClock(), robots={A: "User-agent: *\nAllow: /\n",
                                                        f"www.{A}": sibling_robots})
    assert [r.url.host for r in store.requests if r.url.host != B] == [A]  # the one hop request, nothing after
    assert (s.robots_refused, s.counts["STORE_ROBOTS_DISALLOWED"], s.not_sent) == (1, 1, 1)
    assert [r["shop_host"] for r in w.records] == [B]


def test_robots_txt_allowing_the_paths_lets_the_store_be_asked():
    store = Store(_store_routes(A))
    w = World({A: 1})
    s, _, robots_seen = _real_run(store, w, PacedClock(), robots={A: "User-agent: *\nDisallow: /wp-admin/\n"},
                                  only=[A])
    assert [r.url.host for r in robots_seen] == [A] and s.written == 1 and s.robots_refused == 0


def test_a_request_crawl_politeness_holds_back_is_never_sent_and_ends_the_store():
    """A Crawl-delay over crawl_politeness's cap: the request is answered locally (never sent, never counted as a
    request), nothing is retried or written, and the store is done for the run."""
    store = Store({**_store_routes(A), **_store_routes(B)})
    w = World({A: 2, B: 1})
    s, _, robots_seen = _real_run(store, w, PacedClock(), robots={A: "User-agent: *\nCrawl-delay: 100000\n"})
    assert {r.url.host for r in store.requests} == {B}
    assert (s.not_sent, s.counts["STORE_HELD"], s.requests) == (1, 1, len(store.requests) + len(robots_seen))
    assert [r["shop_host"] for r in w.records] == [B]
    assert "polite=held" in next(line for line in w.lines if A in line)


def test_every_answer_is_fed_back_to_crawl_politeness():
    """A store's 429 reaches crawl_politeness (its per-host backoff and the crawl IP breaker), as in the reap jobs."""
    from services import crawl_politeness

    seen: List[Any] = []
    real = crawl_politeness.note_response

    def spy(url: str, status: int, **kw: Any) -> None:
        seen.append((httpx.URL(url).host, status))
        real(url, status, **kw)

    store = Store({**_store_routes(A), (A, "/wp-json/wc/store/v1/products"): _json({}, 429, retry_after="60")})
    w = World({A: 2})
    crawl_politeness.note_response = spy  # type: ignore[assignment]
    try:
        s, _, _ = _real_run(store, w, PacedClock(), only=[A])
    finally:
        crawl_politeness.note_response = real  # type: ignore[assignment]
    assert seen == [(A, 429)] and s.counts["STORE_THROTTLED"] == 1



# ── robots.txt is matched on our product token (review of 2b28f440e, H1) ───────────────────────────────────


def test_the_robots_token_is_the_censuss():
    from jobs.merchant_protocol_profile_census import ROBOTS_TOKEN

    from services import crawl_identity

    assert job.ROBOTS_TOKEN == ROBOTS_TOKEN == crawl_identity.ROBOTS_PRODUCT_TOKEN == "PivotaAgent"


@pytest.mark.parametrize("name", ["PivotaAgent", "PivotaBot", "pivotaagent/1.0"])
@pytest.mark.parametrize("robots,status", [
    ("User-agent: {name}\nDisallow: /\n", "STORE_ROBOTS_DISALLOWED"),
    ("User-agent: {name}\nDisallow: /checkout\n", "STORE_ROBOTS_DISALLOWED"),
    ("User-agent: *\nAllow: /\n\nUser-agent: {name}\nDisallow: /wp-json/\n", "STORE_ROBOTS_DISALLOWED"),
    ("User-agent: {name}\nCrawl-delay: 30\n", "STORE_HELD"),
], ids=["everything", "checkout", "over-a-star-allow", "crawl-delay"])
def test_a_group_naming_us_is_obeyed_and_no_cart_is_made(robots, status, name):
    """The whole User-Agent starts with "Mozilla", all Python's parser would compare; matched on it, a group naming
    us was ignored and the store got guest carts. A group naming the declared name, the earlier PivotaBot, or a
    versioned one binds us. Each of these ends the store with no cart and no write."""
    robots = robots.format(name=name)
    store = Store({**_store_routes(A), **_store_routes(B)})
    w = World({A: 2, B: 1})
    s, _, _ = _real_run(store, w, PacedClock(), robots={A: robots})
    assert "/checkout-link/" not in [r.url.path for r in store.requests if r.url.host == A]
    assert [r["shop_host"] for r in w.records] == [B] and s.guest_carts == 1
    assert s.counts[status] >= 1


def test_a_star_group_is_obeyed_as_before():
    store = Store({**_store_routes(A), **_store_routes(B)})
    w = World({A: 1, B: 1})
    s, _, _ = _real_run(store, w, PacedClock(), robots={A: "User-agent: *\nDisallow: /checkout\n",
                                                        B: "User-agent: *\nDisallow: /wp-admin/\n"})
    assert [r["shop_host"] for r in w.records] == [B] and s.robots_refused == 1


@pytest.mark.parametrize("robots", [
    "User-agent: PivotaAgent\nAllow: /\n\nUser-agent: PivotaBot\nDisallow: /checkout\n",
    "User-agent: PivotaBot\nAllow: /\n\nUser-agent: PivotaAgent\nDisallow: /checkout\n",
], ids=["old-name-refuses", "new-name-refuses"])
def test_every_group_naming_one_of_our_names_must_allow(robots):
    """A group allowing one of our names does not undo another group refusing the other: the store is refused."""
    store = Store({**_store_routes(A), **_store_routes(B)})
    w = World({A: 1, B: 1})
    s, _, _ = _real_run(store, w, PacedClock(), robots={A: robots})
    assert "/checkout-link/" not in [r.url.path for r in store.requests if r.url.host == A]
    assert [r["shop_host"] for r in w.records] == [B] and s.robots_refused == 1


@pytest.mark.parametrize("robots", [
    "User-agent: OtherBot\nDisallow: /\n",
    "User-agent: PivotaAuditAgent\nDisallow: /\n\nUser-agent: PivotaAuditBot\nDisallow: /\n",
    "User-agent: OtherBot\nDisallow: /\n\nUser-agent: PivotaAgent\nAllow: /\n",
], ids=["another-bot", "our-audit-crawler", "named-allow-over-another-bot"])
def test_a_group_naming_another_agent_does_not_bind_us(robots):
    """Groups for other agents (our audit crawler included) are not ours: the store is asked and written."""
    store = Store(_store_routes(A))
    w = World({A: 1})
    s, _, _ = _real_run(store, w, PacedClock(), robots={A: robots})
    assert [r["shop_host"] for r in w.records] == [A] and s.robots_refused == 0


def test_robots_txt_is_read_with_the_declared_user_agent_paced_and_counted():
    """Review of 2b28f440e, L2: the robots read carries the declared User-Agent (never the bare token it is matched
    on), takes a slot of the run's pacer and is counted in `requests`."""
    from services import crawl_identity

    store = Store({**_store_routes(A), **_store_routes(B)})
    clock = PacedClock()
    w = World({A: 1, B: 1})
    s, stamped, robots_seen = _real_run(store, w, clock, robots={})
    assert {r.url.host for r in robots_seen} == {A, B}
    assert {r.headers["user-agent"] for r in robots_seen} == {crawl_identity.DECLARED_USER_AGENT}
    assert s.requests == len(store.requests) + len(robots_seen) == len(stamped)
    gaps = [b - a for a, b in zip(stamped, stamped[1:])]
    assert min(gaps) >= job.MIN_REQUEST_INTERVAL_S - 1e-9, gaps
    assert s.written == 2


def test_a_robots_txt_that_is_never_read_ends_the_store(monkeypatch):
    """Review of 2b28f440e, L1: a trickling robots.txt must not hold the run to its task timeout."""
    monkeypatch.setattr(job, "ROBOTS_WAIT_S", 0.05)

    async def never(host: str) -> bool:
        await asyncio.sleep(30)
        return True

    w = World({A: 2, B: 1})
    s = w.run(robots_fn=lambda host: never(host) if host == A else w.robots_allow(host))
    assert [c["shop_domain"] for c in w.lookup_calls] == [B] and [r["shop_host"] for r in w.records] == [B]
    assert (s.counts["STORE_ROBOTS_UNREAD"], s.indefinite) == (1, 1)
    assert "polite=robots_unread" in next(line for line in w.lines if A in line)


def test_a_siblings_robots_txt_that_is_never_read_ends_the_store_at_the_hop(monkeypatch):
    """The gate's own bound, as a backstop: both waits are shrunk here below the lookup's per-request wait, which
    in production (20 s) fires first and ends such a request as TRANSPORT_ERROR instead (see the docstring)."""
    monkeypatch.setattr(job, "ROBOTS_WAIT_S", 0.05)
    monkeypatch.setattr(job, "POLITE_MAX_WAIT_S", 0.05)

    def to_www(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": f"https://www.{A}{request.url.raw_path.decode()}"})

    store = Store({**{key: to_www for key in _store_routes(A)}, **_store_routes(f"www.{A}")})
    w = World({A: 2})
    import functools
    import os

    import services.woo_checkout_link_preflight as wp

    async def robots_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host.startswith("www."):
            await asyncio.sleep(30)
        return httpx.Response(404)

    monkeypatch.setitem(os.environ, "CRAWL_ROBOTS_ENABLED", "true")
    s = w.run(only=[A], transport=httpx.MockTransport(store.handler),
              robots_transport=lambda: httpx.MockTransport(robots_handler),
              lookup_fn=functools.partial(wp.lookup_product_id, resolver=store.resolver),
              preflight_fn=functools.partial(wp.preflight, resolver=store.resolver), robots_fn=job.store_robots_allow)
    assert [r.url.host for r in store.requests] == [A]  # the hop to www was never sent
    assert (s.counts["STORE_ROBOTS_UNREAD"], s.not_sent, w.records) == (1, 1, [])


def test_proof_fields_never_writes_an_unconfirmed_refusal_even_with_a_proof_to_replace():
    """M1 at the writer itself, not only through the run (which reads the old proof only for a confirmed refusal)."""
    c = job.Candidate(product_key=pk(A, 0), merchant_host=A, market="US", storefront_host=A, slug="x")
    prior = {"woo_product_id": "4600", "sku_key": c.sku_key}
    o = job.Outcome(candidate=c, lookup=lk(LookupVerdict.NOT_FOUND),
                    lookup_verdicts=[LookupVerdict.BLOCKED_UNKNOWN, LookupVerdict.NOT_FOUND])
    assert job.proof_fields(o, prior, NOW) is None
    o.lookup_verdicts = [LookupVerdict.NOT_FOUND, LookupVerdict.NOT_FOUND]
    assert job.proof_fields(o, prior, NOW)["verdict"] == "SLUG_NOT_FOUND"


# ── the robots transport the run installs is the run's alone ──────────────────────────────────────────────────


def _sentinel_factory() -> httpx.AsyncBaseTransport:
    raise AssertionError("the caller's factory must not be used by the run")


def test_the_run_puts_back_the_robots_factory_it_found():
    """Review of 93630669e: crawl_politeness.ROBOTS_TRANSPORT_FACTORY is a ContextVar, so it is checked in the SAME
    context as the run (a task's copy would hide a missing reset)."""
    from services import crawl_politeness

    async def body():
        token = crawl_politeness.ROBOTS_TRANSPORT_FACTORY.set(_sentinel_factory)
        try:
            w = World({A: 1})
            during: List[Any] = []

            async def lookup(**kw: Any) -> WooSlugLookup:
                during.append(crawl_politeness.ROBOTS_TRANSPORT_FACTORY.get())
                return await w.lookup(**kw)

            await job.run(environ={job.GATE_ENV: "1", job.MERCHANTS_ENV: A}, candidates_fn=w.candidates,
                          our_side_fn=w.our_side, lookup_fn=lookup, preflight_fn=w.preflight, record_fn=w.record,
                          prior_fn=w.prior, present_fn=w.is_present, robots_fn=w.robots_allow,
                          transport=httpx.MockTransport(lambda r: httpx.Response(500)), clock=w.clock, sleep=w.sleep,
                          now_fn=lambda: NOW, emit=lambda line: None)
            return during, crawl_politeness.ROBOTS_TRANSPORT_FACTORY.get()
        finally:
            crawl_politeness.ROBOTS_TRANSPORT_FACTORY.reset(token)

    during, after = asyncio.run(body())
    assert during and during[0] is not _sentinel_factory  # the run used its own
    assert after is _sentinel_factory


def test_a_cancelled_run_puts_back_the_robots_factory_too():
    from services import crawl_politeness

    async def body():
        token = crawl_politeness.ROBOTS_TRANSPORT_FACTORY.set(_sentinel_factory)
        started = asyncio.Event()
        try:
            w = World({A: 1})

            async def hang(**kw: Any) -> WooSlugLookup:
                started.set()
                await asyncio.sleep(3600)
                raise AssertionError("not reached")

            async def the_run():
                try:
                    await job.run(environ={job.GATE_ENV: "1", job.MERCHANTS_ENV: A}, candidates_fn=w.candidates,
                                  our_side_fn=w.our_side, lookup_fn=hang, preflight_fn=w.preflight,
                                  record_fn=w.record, prior_fn=w.prior, present_fn=w.is_present,
                                  robots_fn=w.robots_allow, transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                                  clock=w.clock, sleep=w.sleep, now_fn=lambda: NOW, emit=lambda line: None)
                except asyncio.CancelledError:
                    # read in the run's own context, after its finally ran
                    return "cancelled", crawl_politeness.ROBOTS_TRANSPORT_FACTORY.get()
                return "finished", None

            task = asyncio.ensure_future(the_run())
            await started.wait()
            task.cancel()
            return await task
        finally:
            crawl_politeness.ROBOTS_TRANSPORT_FACTORY.reset(token)

    how, after = asyncio.run(body())
    assert how == "cancelled" and after is _sentinel_factory
