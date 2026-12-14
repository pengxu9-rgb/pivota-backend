"""The agent's admission of a seller found live (services/seller_admission/agent_admission.py) and its route
(routes/internal_seller_admission.py), on the test database (SQLite).

  * the constants migration 304 spells in SQL, held equal to the Python ones;
  * the evidence shape, item by item, and its caps;
  * the live checks and the full checks, and the order of the decision;
  * the writer's modes over a fake record store: report writes NOTHING, on writes only while P1's admission_mode
    permits it, a person's row is never written, and the log names no domain, brand or market;
  * the route through the real app: the switch (off is the app's own 404 for every caller), the real caller-key
    dependency and service-caller check, the body's caps and shape, and 503 when nothing can be decided (SQLite has
    no seller_may_show, so the real store answers no decision here).

Migration 304's CHECKs, triggers and seller_may_show, and the writer against the real record, are Postgres's:
tests/test_seller_live_admission_postgres.py.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

import routes.agent_auth as agent_auth
from db.database import IS_POSTGRES
from routes import internal_seller_admission as route
from services.seller_admission import agent_admission as aa
from tests.seller_live_admission_cases import EVIDENCE_CASES, item, sized_evidence

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; the Postgres arm is the _postgres file")

_REPO = Path(__file__).resolve().parents[1]
_M304 = (_REPO / "db/migrations/304_seller_admissions_agent_rows.sql").read_text("utf-8")

DOMAIN = "examplestore.test"
HOST = "www.shop.examplestore.test"
BRAND = "Brand Alpha"
RETAILER = "bigretailer-example.test"
READ_AT = datetime(2026, 11, 29, 8, 30, 15, 123456, tzinfo=timezone.utc)


CLEAN = aa.Standing(quarantined=False, test_merchant=False)


@pytest.fixture
def hold_mode(monkeypatch):
    """LIVE_CHECK_FAIL_ACTION switched to 'hold' (a code edit in real life): the held-row behaviour stays tested."""
    monkeypatch.setattr(aa, "LIVE_CHECK_FAIL_ACTION", "hold")
TOKEN = "T" * 43
TOKEN_SHA = __import__("hashlib").sha256(TOKEN.encode()).hexdigest()


def live_checks(market: str, f: "aa.DoorFacts", standing: "aa.Standing" = CLEAN) -> "aa.CheckOutcome":
    return aa.evaluate_live_checks(market, f, standing)


def facts(**over: Any) -> aa.DoorFacts:
    base = dict(store_answered=True, currency="USD", brand_listed=True, brand_in_stock=True, read_at=READ_AT)
    base.update(over)
    return aa.DoorFacts(**base)


def full(**over: Any) -> Dict[str, aa.FullCheckFact]:
    out = {name: aa.FullCheckFact(True, f"https://{DOMAIN}/policies/{name.replace('_', '-')}", READ_AT)
           for name in aa.FULL_CHECKS}
    for name, found in over.items():
        out[name] = aa.FullCheckFact(found, out[name].source, READ_AT)
    return out


# ── the constants, as migration 304 spells them ───────────────────────────────────────────────────────────


def test_the_max_ttl_is_the_interval_the_check_spells():
    assert aa.AGENT_ADMISSION_MAX_TTL == timedelta(days=30)
    assert aa.AGENT_ADMISSION_MAX_TTL == timedelta(hours=720)
    assert "expires_at <= decided_at + interval '720 hours'" in _M304
    assert "interval '30 days'" not in _M304 and "interval '1 day'" not in _M304, "calendar days move with DST"
    assert "OR expires_at <= decided_at + interval '24 hours'" in _M304
    assert f"set_config('{aa.STAGE_SETTING}', '{aa.STAGE_WRITE_FULL}', true)" in aa._MARK_STAGE_SQL
    assert f"current_setting('{aa.STAGE_SETTING}', true) IS NOT DISTINCT FROM '{aa.STAGE_WRITE_FULL}'" in _M304
    assert f"withdrawn_by = '{aa.WITHDRAWN_BY_EXPIRY}'" in aa._EXPIRE_SQL and f"'{aa.WITHDRAWN_BY_EXPIRY}'" in _M304
    assert aa.FULL_STAGE_TTL == aa.AGENT_ADMISSION_MAX_TTL
    assert aa.LIVE_STAGE_TTL == timedelta(hours=24)
    assert aa.LIVE_STAGE_TTL < aa.AGENT_ADMISSION_MAX_TTL


def test_the_evidence_caps_and_origins_are_the_migrations():
    assert "jsonb_array_length(p_evidence) > 16 OR octet_length(p_evidence::text) > 4096" in _M304
    assert (aa.EVIDENCE_MAX_ITEMS, aa.EVIDENCE_MAX_BYTES) == (16, 4096)
    assert "CHECK (origin IN ('person', 'lane_request', 'coverage_gap_check'))" in _M304
    assert aa.ORIGINS == ("person", "lane_request", "coverage_gap_check")
    assert "ARRAY['check', 'read_at', 'result', 'source']" in _M304
    assert f"current_setting('{aa.ACTOR_SETTING}', true) = '{aa.ACTOR_AGENT}'" in _M304
    assert f"set_config('{aa.ACTOR_SETTING}', '{aa.ACTOR_AGENT}', true)" in aa._MARK_AGENT_SQL


def test_the_item_patterns_are_the_migrations():
    for pattern in (aa._CHECK_RE, aa._SOURCE_TOKEN_RE, aa._SOURCE_LINK_RE, aa._READ_AT_RE):
        assert f"'^{pattern.pattern}$'" in _M304, pattern.pattern


def test_the_default_is_added_then_dropped_in_the_same_file():
    add = _M304.index("ADD COLUMN IF NOT EXISTS origin pg_catalog.text NOT NULL DEFAULT 'person'")
    drop = _M304.index("ALTER COLUMN origin DROP DEFAULT")
    assert add < drop
    assert "DROP TABLE" not in _M304 and "DROP COLUMN" not in _M304


# ── the evidence ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name,items,ok", EVIDENCE_CASES, ids=[c[0] for c in EVIDENCE_CASES])
def test_evidence_shape(name, items, ok):
    assert aa.evidence_ok(items) is ok


def test_the_byte_cap_is_measured_as_postgres_prints_jsonb():
    one = [item()]
    assert aa.evidence_size(one) == len('[{"check": "brand_listed", "source": "ucp_door.search_catalog", '
                                        '"read_at": "2026-11-29T08:30:15Z", "result": "pass"}]')
    at_cap = sized_evidence(aa.EVIDENCE_MAX_BYTES)
    over = sized_evidence(aa.EVIDENCE_MAX_BYTES + 1)
    assert aa.evidence_size(at_cap) == aa.EVIDENCE_MAX_BYTES and aa.evidence_size(over) == aa.EVIDENCE_MAX_BYTES + 1
    assert aa.evidence_ok(at_cap) and not aa.evidence_ok(over)


def test_capped_evidence_drops_the_oldest_items_first():
    older = [item(check=f"old_{i}") for i in range(14)]
    newer = [item(check=f"new_{i}") for i in range(4)]
    kept = aa.capped_evidence(older, newer)
    assert len(kept) == 16 and kept[-4:] == newer and kept[0]["check"] == "old_2"
    assert aa.evidence_ok(kept)


def test_a_read_at_must_carry_a_time_zone():
    with pytest.raises(ValueError):
        aa.utc_read_at(datetime(2026, 11, 29, 8, 30))
    assert aa.utc_read_at(datetime(2026, 11, 29, 16, 30, tzinfo=timezone(timedelta(hours=8)))) == "2026-11-29T08:30:00Z"


# ── the checks ────────────────────────────────────────────────────────────────────────────────────────────


def test_all_live_checks_pass():
    out = live_checks("US", facts())
    assert (out.result, out.failed, out.unreadable) == ("pass", (), ())
    assert out.passed == aa.LIVE_CHECKS + aa.STANDING_CHECKS
    assert [e["check"] for e in out.evidence] == list(aa.LIVE_CHECKS + aa.STANDING_CHECKS)
    assert {e["check"]: e["source"] for e in out.evidence}["brand_list"] == "brand_list.not_published"
    assert all(e["read_at"] == "2026-11-29T08:30:15Z" for e in out.evidence)
    assert aa.evidence_ok(list(out.evidence))


@pytest.mark.parametrize("market,currency,result", [
    ("US", "USD", "pass"), ("US", "usd", "pass"), ("SG", "SGD", "pass"), ("SG", "USD", "fail"),
    ("JP", "JPY", "pass"), ("US", "CAD", "fail")])
def test_prices_must_be_in_the_markets_currency(market, currency, result):
    assert live_checks(market, facts(currency=currency)).result == result


@pytest.mark.parametrize("field,value,failed,unreadable", [
    ("currency", None, (), ("currency",)),
    ("brand_listed", False, ("brand_listed",), ()),
    ("brand_listed", None, (), ("brand_listed",)),
    ("brand_in_stock", False, ("brand_in_stock",), ()),
    ("brand_in_stock", None, (), ("brand_in_stock",)),
])
def test_one_check_at_a_time(field, value, failed, unreadable):
    out = live_checks("US", facts(**{field: value}))
    assert (out.failed, out.unreadable) == (failed, unreadable)
    assert out.result == ("fail" if failed else "unreadable")


_served_by = lambda origin: aa.MayShow(True, "verified_retailer", "served_tier", 7, origin)  # noqa: E731


@pytest.mark.parametrize("origin", ["person", *aa.AGENT_ORIGINS])
@pytest.mark.parametrize("facts_over,standing", [({"store_answered": False}, None), ({"currency": "EUR"}, None),
                                                 ({"brand_listed": False}, None), ({"brand_in_stock": False}, None),
                                                 ({}, aa.Standing(True, False)), ({}, aa.Standing(False, True))])
def test_every_failed_check_hides_a_served_seller_in_this_answer_whoever_admitted_it(origin, facts_over, standing):
    checks = aa.evaluate_live_checks("US", facts(**facts_over), standing or CLEAN)
    assert checks.result == "fail"
    assert aa.decide_live(_served_by(origin), marketplace=False, checks=checks) == aa.Decision(
        "none", False, "verified_retailer", "live_check_failed")


@pytest.mark.parametrize("name", ["currency", "brand_listed", "brand_in_stock"])
@pytest.mark.parametrize("origin,shown", [("person", True), *[(o, False) for o in aa.AGENT_ORIGINS]])
def test_every_unreadable_check_hides_every_agents_row_and_no_persons(name, origin, shown):
    checks = live_checks("US", facts(**{name: None}))
    got = aa.decide_live(_served_by(origin), marketplace=False, checks=checks)
    assert (got.show, got.action) == (shown, "none")
    assert got.reason == ("served_tier" if shown else "live_check_unreadable")


def test_a_failure_outranks_an_unreadable_check():
    out = live_checks("US", facts(brand_listed=False, brand_in_stock=None))
    assert out.result == "fail"


def test_a_store_that_did_not_answer_fails_and_nothing_else_was_read():
    out = live_checks("US", facts(store_answered=False, currency="USD", brand_listed=True))
    assert out.result == "fail"
    assert out.failed == ("store_answered",)
    assert out.unreadable == ("currency", "brand_listed", "brand_in_stock")


@pytest.mark.parametrize("standing,failed", [
    (aa.Standing(quarantined=True, test_merchant=False), ("not_quarantined",)),
    (aa.Standing(quarantined=False, test_merchant=True), ("not_test_merchant",)),
    (aa.Standing(quarantined=True, test_merchant=True), ("not_quarantined", "not_test_merchant")),
])
def test_a_quarantined_seller_or_a_test_merchant_fails_the_live_checks(standing, failed):
    out = live_checks("US", facts(), standing)
    assert (out.result, out.failed) == ("fail", failed)


def test_full_checks():
    assert aa.decide_full(aa.evaluate_full_checks(full())) == aa.FULL_PASSED
    assert aa.decide_full(aa.evaluate_full_checks(full(contact=False))) == aa.FULL_NOT_FOUND
    assert aa.decide_full(aa.evaluate_full_checks(full(contact=None))) == aa.FULL_UNREADABLE
    assert aa.decide_full(aa.evaluate_full_checks(full(contact=None, returns_policy=False))) == aa.FULL_NOT_FOUND
    out = aa.evaluate_full_checks(full(legal_identity=None))
    assert [e["check"] for e in out.evidence] == list(aa.FULL_CHECKS)
    assert out.evidence[0]["result"] == "unreadable" and out.evidence[0]["source"].startswith("https://")


# ── the decision, in order ────────────────────────────────────────────────────────────────────────────────

PASS = live_checks("US", facts())
FAIL = live_checks("US", facts(brand_listed=False))
UNREADABLE = live_checks("US", facts(brand_in_stock=None))
NOT_SERVED = aa.MayShow(False, "unverified", "no_served_tier")
SERVED = aa.MayShow(True, "established", "served_tier", 1, "person")
SERVED_AGENT = aa.MayShow(True, "verified_retailer", "served_tier", 2, "lane_request")


@pytest.mark.parametrize("reason,tier", [
    ("excluded", "excluded"), ("held", "verified_retailer"), ("withdrawn", "verified_retailer"),
    ("no_seller_key", "unverified"), ("empty_brand_key", "unverified"), ("invalid_market", "unverified")])
@pytest.mark.parametrize("marketplace", [False, True])
def test_exclusion_held_and_withdrawn_stop_before_anything_else(reason, tier, marketplace):
    """Withdrawn or held is never shown, even when the live checks pass again (Amendment 2 item 1)."""
    out = aa.decide_live(aa.MayShow(False, tier, reason), marketplace=marketplace, checks=PASS)
    assert out == aa.Decision("none", False, tier, reason)


def test_a_marketplace_host_is_refused_whatever_its_tier_and_nothing_is_written():
    """A held row would hide a person's own record of the seller everywhere: the refusal is in the answer only."""
    for may in (SERVED, NOT_SERVED, SERVED_AGENT):
        for checks in (PASS, FAIL, UNREADABLE):
            assert aa.decide_live(may, marketplace=True, checks=checks) == aa.Decision(
                "none", False, "unverified", "marketplace_host")


def test_an_agents_served_row_is_not_shown_when_a_check_cannot_be_read_and_a_persons_is():
    """An agent's row stands on checks and nothing else: when this call cannot repeat them there is nothing left to show it
    on. A person's row stands on a person's decision, which a check that cannot be read does not undo (one that
    fails, a store that does not answer among them, hides it in this answer)."""
    assert aa.decide_live(SERVED_AGENT, marketplace=False, checks=UNREADABLE) == aa.Decision(
        "none", False, "verified_retailer", "live_check_unreadable")
    assert aa.decide_live(aa.MayShow(True, "verified_retailer", "served_tier", 2, None), marketplace=False,
                          checks=UNREADABLE).show is False  # an unknown origin is not a person
    assert aa.decide_live(SERVED, marketplace=False, checks=UNREADABLE).show is True


def test_a_served_tier_is_shown_and_writes_nothing():
    for checks in (PASS, UNREADABLE):
        assert aa.decide_live(SERVED, marketplace=False, checks=checks) == aa.Decision(
            "none", True, "established", "served_tier")


@pytest.mark.parametrize("may", [SERVED, SERVED_AGENT], ids=["person", "agent"])
def test_a_served_tier_is_not_shown_when_a_live_check_of_this_call_fails_and_nothing_is_written(may):
    assert aa.decide_live(may, marketplace=False, checks=FAIL) == aa.Decision("none", False, may.tier, "live_check_failed")


def test_first_seen_runs_the_live_checks():
    """A failed live check (owner, 2026-11-29) and one that cannot be read (owner, 2026-12-01) are refused and nothing is
    written."""
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=PASS) == aa.Decision(
        "admit", True, "verified_retailer", "live_checks_passed")
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=FAIL) == aa.Decision(
        "none", False, "unverified", "live_check_failed")
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=UNREADABLE) == aa.Decision(
        "none", False, "unverified", "live_check_unreadable")


def test_hold_is_still_a_value_the_constant_can_take(hold_mode):
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=FAIL) == aa.Decision(
        "hold", False, "unverified", "live_check_failed")
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=UNREADABLE) == aa.Decision(
        "hold", False, "unverified", "live_check_unreadable")


def test_live_check_fail_action_is_refuse_and_a_code_constant_no_env_switches(monkeypatch):
    import importlib

    assert aa.LIVE_CHECK_FAIL_ACTION == "refuse"
    source = Path(aa.__file__).read_text("utf-8")
    assert re.search(r"^LIVE_CHECK_FAIL_ACTION = \"refuse\"$", source, re.M)
    assert len(re.findall(r"LIVE_CHECK_FAIL_ACTION\s*=(?!=)", source)) == 1, "assigned once, at module level"
    assert not re.search(r"(getenv|environ|settings)[^\n]*FAIL_ACTION|FAIL_ACTION[^\n]*(getenv|environ)", source)
    for name in ("LIVE_CHECK_FAIL_ACTION", "SELLER_ADMISSION_LIVE_CHECK_FAIL_ACTION", "SELLER_ADMISSION_AGENT_FAIL_ACTION",
                 "SELLER_LIVE_CHECK_FAIL_ACTION"):
        monkeypatch.setenv(name, "hold")
    monkeypatch.setenv(aa.SWITCH, "on")
    reloaded = importlib.reload(aa)
    try:
        assert reloaded.LIVE_CHECK_FAIL_ACTION == "refuse"
        assert reloaded.decide_live(NOT_SERVED, marketplace=False, checks=FAIL).action == "none"
    finally:
        importlib.reload(aa)


def test_a_failed_live_check_follows_live_check_fail_action(monkeypatch):
    monkeypatch.setattr(aa, "LIVE_CHECK_FAIL_ACTION", "hold")
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=FAIL).action == "hold"
    monkeypatch.setattr(aa, "LIVE_CHECK_FAIL_ACTION", "refuse")
    assert aa.decide_live(NOT_SERVED, marketplace=False, checks=FAIL) == aa.Decision(
        "none", False, "unverified", "live_check_failed")
    monkeypatch.setattr(aa, "LIVE_CHECK_FAIL_ACTION", "maybe")
    with pytest.raises(ValueError):
        aa.decide_live(NOT_SERVED, marketplace=False, checks=FAIL)


def test_an_unknown_reason_or_a_served_tier_without_show_fails_closed():
    assert aa.decide_live(aa.MayShow(True, "established", "something_new"), marketplace=False, checks=PASS) == \
        aa.Decision("none", False, "unverified", "unknown_decision")
    assert aa.decide_live(aa.MayShow(False, "established", "served_tier"), marketplace=False, checks=PASS) == \
        aa.Decision("none", False, "unverified", "unknown_decision")
    assert aa.decide_live(aa.MayShow(True, "unverified", "served_tier"), marketplace=False, checks=PASS).show is False


# ── the key ───────────────────────────────────────────────────────────────────────────────────────────────


def test_the_key_comes_from_p1s_functions():
    key = aa.resolve_key("https://www.Shop.ExampleStore.test/p/1", "BRAND ALPHA Inc.", " us ")
    assert key == aa.SellerKey(DOMAIN, "brand alpha", "US")


@pytest.mark.parametrize("host,brand,market,reason", [
    (HOST, BRAND, "ZZ", "unknown_market"),
    (HOST, BRAND, "USA", "unknown_market"),
    (HOST, BRAND, "uſ", "unknown_market"),
    ("xn--exmple-cua.test", BRAND, "US", "international_domain"),
    ("myshopify.com", BRAND, "US", "shared_platform_host"),
    ("co.uk", BRAND, "US", "shared_platform_host"),
    ("192.0.2.10", BRAND, "US", "invalid_host"),
    ("bad_host.test", BRAND, "US", "invalid_host"),
    ("localhost", BRAND, "US", "invalid_host"),
    (HOST, "*", "US", "wildcard_brand"),
    (HOST, " * ", "US", "wildcard_brand"),
    (HOST, "Inc", "US", "empty_brand_key"),
])
def test_a_key_no_row_may_carry_is_refused(host, brand, market, reason):
    with pytest.raises(aa._KeyRefused) as caught:
        aa.resolve_key(host, brand, market)
    assert caught.value.reason == reason


# ── the writer, over a fake store ─────────────────────────────────────────────────────────────────────────


class FakeStore:
    def __init__(self, *, may: aa.MayShow = NOT_SERVED, admission_mode: Optional[str] = "report",
                 row: Optional[aa.LiveRow] = None, disagree: bool = False, writes_forbidden: bool = False):
        self.may, self.mode, self.row, self.disagree = may, admission_mode, row, disagree
        self.writes_forbidden = writes_forbidden
        self.calls: List[Any] = []
        self.writes: List[Any] = []

    standing_value = CLEAN

    async def database_keys_disagree(self, host, brand, key):
        self.calls.append("keys")
        return self.disagree

    async def standing(self, host, key):
        self.calls.append("standing")
        return self.standing_value

    async def admission_mode(self):
        self.calls.append("admission_mode")
        return self.mode

    async def may_show(self, key):
        self.calls.append(("may_show", key))
        if isinstance(self.may, list):  # one answer a call, the last one from then on
            return self.may.pop(0) if len(self.may) > 1 else self.may[0]
        return self.may

    async def attested(self):
        self.calls.append("attested")

    @asynccontextmanager
    async def agent_transaction(self):
        self.calls.append("transaction")
        yield

    async def live_row_for_update(self, key):
        self.calls.append("row")
        return self.row

    def _write(self, *what):
        if self.writes_forbidden:
            raise AssertionError(f"a write in a mode that writes nothing: {what[0]}")
        self.writes.append(what)

    async def insert_admitted(self, key, origin, evidence, token_sha256):
        assert re.fullmatch(r"[0-9a-f]{64}", token_sha256)
        self._write("insert_admitted", key, origin, list(evidence))
        self.token_sha256 = token_sha256
        return 1

    async def insert_held(self, key, origin, evidence, *, by, reason):
        self._write("insert_held", key, origin, list(evidence), by, reason)
        return 1

    async def expire(self, row_id):
        self._write("expire", row_id)
        return True

    async def hold(self, row_id, evidence, *, by, reason):
        self._write("hold", row_id, list(evidence), by, reason)
        return True

    async def set_full(self, row_id, evidence):
        self._write("set_full", row_id, list(evidence))
        return True

    async def withdraw(self, row_id, evidence, *, by, reason):
        self._write("withdraw", row_id, list(evidence), by, reason)
        return True


def agent_row(**over: Any) -> aa.LiveRow:
    base = dict(id=7, origin="lane_request", tier="verified_retailer", checks_stage="live", held=False,
                unexpired=True, evidence=tuple(PASS.evidence), token_sha256=TOKEN_SHA)
    base.update(over)
    return aa.LiveRow(**base)


async def live(store, mode="on", host=HOST, brand=BRAND, market="US", **fact_over):
    return await aa.run_live_admission(mode=mode, seller_host=host, brand=brand, market=market,
                                       facts=facts(**fact_over), store=store)


async def test_on_admits_and_writes_the_agents_row():
    store = FakeStore()
    out = await live(store)
    token = out.pop("decision_token")
    assert out == {"show": True, "tier": "verified_retailer", "reason": "live_checks_passed", "checks_stage": "live",
                   "mode": "on", "written": True}
    assert aa.token_matches(token, store.token_sha256), "the answered token is the one whose digest was stored"
    [(op, key, origin, evidence)] = store.writes
    assert (op, key, origin) == ("insert_admitted", aa.SellerKey(DOMAIN, "brand alpha", "US"), "lane_request")
    assert [e["check"] for e in evidence] == list(aa.LIVE_CHECKS + aa.STANDING_CHECKS) + ["not_excluded"]
    assert aa.evidence_ok(evidence)
    assert "transaction" in store.calls and store.calls.index("transaction") < store.calls.index(
        ("may_show", aa.SellerKey(DOMAIN, "brand alpha", "US"))), "the decision is read inside the write transaction"


@pytest.mark.parametrize("over", [{}, {"brand_listed": False}, {"brand_in_stock": None}, {"store_answered": False}])
@pytest.mark.parametrize("may", [NOT_SERVED, SERVED, aa.MayShow(False, "excluded", "excluded")])
async def test_report_decides_and_writes_nothing(over, may):
    store = FakeStore(may=may, writes_forbidden=True)
    out = await live(store, mode="report", **over)
    assert out["show"] is False and out["mode"] == "report" and out["written"] is False
    assert out["reason"] == "report_only"
    assert "transaction" not in store.calls and "admission_mode" not in store.calls
    assert store.writes == []


async def test_report_says_what_on_would_have_answered():
    out = await live(FakeStore(writes_forbidden=True), mode="report")
    assert out["would"] == {"show": True, "tier": "verified_retailer", "reason": "live_checks_passed",
                            "checks_stage": "live"}


async def test_report_with_a_marketplace_host_writes_no_hold(monkeypatch):
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    out = await live(FakeStore(writes_forbidden=True), mode="report", host=f"www.{RETAILER}")
    assert out["would"]["reason"] == "marketplace_host" and out["written"] is False


@pytest.mark.parametrize("mode_value", ["off", None, "unknown"])
async def test_on_writes_only_while_p1s_admission_mode_permits_it(mode_value):
    store = FakeStore(admission_mode=mode_value, writes_forbidden=True)
    out = await live(store)
    assert out == {"show": False, "tier": "unverified", "reason": "agent_writes_not_permitted", "checks_stage": None,
                   "mode": "on", "written": False}
    assert "row" not in store.calls, "an admission it may not write is not even prepared"


async def test_a_persons_served_tier_is_still_shown_when_writes_are_not_permitted():
    out = await live(FakeStore(may=SERVED, admission_mode="off", writes_forbidden=True))
    assert (out["show"], out["reason"], out["written"]) == (True, "served_tier", False)


async def test_an_agents_own_row_does_not_serve_while_writes_are_not_permitted():
    out = await live(FakeStore(may=SERVED_AGENT, admission_mode="off", writes_forbidden=True))
    assert (out["show"], out["reason"], out["written"]) == (False, "agent_writes_not_permitted", False)
    assert (await live(FakeStore(may=SERVED_AGENT, admission_mode="report")))["show"] is True


@pytest.mark.parametrize("over,reason", [({"currency": None}, "live_check_unreadable"),
                                         ({"brand_listed": False}, "live_check_failed")])
@pytest.mark.parametrize("mode_value", ["off", None])
async def test_a_hold_is_written_whatever_p1s_mode(over, reason, mode_value, hold_mode):
    store = FakeStore(admission_mode=mode_value)
    out = await live(store, **over)
    assert (out["show"], out["reason"], out["written"]) == (False, reason, True)
    assert [w[0] for w in store.writes] == ["insert_held"]


async def test_an_unreadable_admission_setting_permits_nothing():
    class Broken(FakeStore):
        async def admission_mode(self):
            raise RuntimeError("no such table")

    out = await live(Broken(writes_forbidden=True))
    assert out["reason"] == "agent_writes_not_permitted"


@pytest.mark.parametrize("over,named", [
    ({"brand_listed": False}, "live_check_failed:brand_listed"),
    ({"currency": "EUR"}, "live_check_failed:currency"),
    ({"store_answered": False}, "live_check_failed:store_answered"),
    ({"brand_listed": False, "brand_in_stock": None}, "live_check_failed:brand_listed"),
])
async def test_a_failing_live_check_writes_a_held_row_naming_it(over, named, hold_mode):
    """Amendment 1 item 2: a check that fails is held for a person, not dropped."""
    store = FakeStore()
    out = await live(store, **over)
    assert (out["show"], out["reason"], out["written"]) == (False, "live_check_failed", True)
    [(op, _key, origin, evidence, by, reason)] = store.writes
    assert (op, origin, by, reason) == ("insert_held", "lane_request", "agent:live_checks", named)
    assert aa.evidence_ok(evidence)


async def test_a_quarantined_or_test_seller_is_held(hold_mode):
    for standing, named in ((aa.Standing(True, False), "live_check_failed:not_quarantined"),
                            (aa.Standing(False, True), "live_check_failed:not_test_merchant")):
        store = FakeStore()
        store.standing_value = standing
        out = await live(store)
        assert (out["show"], out["reason"]) == (False, "live_check_failed")
        assert store.writes[0][-1] == named


async def test_an_unreadable_standing_is_no_decision():
    class Broken(FakeStore):
        async def standing(self, host, key):
            raise aa.NoDecision("standing_unreadable")

    with pytest.raises(aa.NoDecision):
        await live(Broken(writes_forbidden=True))


async def test_an_unreadable_check_writes_a_held_row(hold_mode):
    store = FakeStore()
    out = await live(store, currency=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "live_check_unreadable", True)
    [(op, _key, origin, evidence, by, reason)] = store.writes
    assert (op, origin, by, reason) == ("insert_held", "lane_request", "agent:live_checks",
                                        "live_check_unreadable:currency")
    assert aa.evidence_ok(evidence)


async def test_a_marketplace_host_is_refused_and_writes_nothing(monkeypatch):
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    for may in (SERVED, NOT_SERVED):
        store = FakeStore(may=may, writes_forbidden=True)
        out = await live(store, host=f"https://www.{RETAILER}/")
        assert (out["show"], out["reason"], out["written"]) == (False, "marketplace_host", False)
        assert "row" not in store.calls


@pytest.mark.parametrize("over,reason", [
    ({"brand_listed": False}, "live_check_failed"), ({"brand_in_stock": False}, "live_check_failed"),
    ({"currency": "EUR"}, "live_check_failed"), ({"store_answered": False}, "live_check_failed"),
    ({"currency": None}, "live_check_unreadable"), ({"brand_listed": None}, "live_check_unreadable")])
async def test_a_failed_or_unreadable_live_check_writes_no_row(over, reason):
    """The default (owner, 2026-11-29): refused in the answer, nothing written, no row even prepared."""
    for mode_value in ("report", "off"):
        store = FakeStore(writes_forbidden=True, admission_mode=mode_value)
        out = await live(store, **over)
        assert (out["show"], out["reason"], out["written"]) == (False, reason, False)
        assert "row" not in store.calls


async def test_a_quarantined_or_test_seller_writes_no_row_by_default():
    for standing in (aa.Standing(True, False), aa.Standing(False, True)):
        store = FakeStore(writes_forbidden=True)
        store.standing_value = standing
        out = await live(store)
        assert (out["show"], out["reason"], out["written"]) == (False, "live_check_failed", False)


async def test_a_lock_wait_past_the_timeout_is_no_decision():
    class Locked(FakeStore):
        @asynccontextmanager
        async def agent_transaction(self):
            raise RuntimeError("LockNotAvailableError: canceling statement due to lock timeout")
            yield  # pragma: no cover

    with pytest.raises(aa.NoDecision) as caught:
        await live(Locked())
    assert caught.value.reason == "lock_timeout"
    with pytest.raises(aa.NoDecision):
        await aa.run_full_checks(mode="on", seller_host=HOST, brand=BRAND, market="US", checks=full(),
                                 decision_token=TOKEN, store=Locked(row=agent_row()))
    with pytest.raises(RuntimeError):  # any other fault propagates (the route answers 503 without a reason)
        class Broken(FakeStore):
            @asynccontextmanager
            async def agent_transaction(self):
                raise RuntimeError("something else")
                yield  # pragma: no cover
        await live(Broken())


@pytest.mark.parametrize("reason", ["excluded", "held", "withdrawn"])
async def test_stopped_sellers_are_never_written(reason):
    store = FakeStore(may=aa.MayShow(False, "verified_retailer", reason), writes_forbidden=True)
    out = await live(store)
    assert (out["show"], out["reason"], out["written"]) == (False, reason, False)
    assert "row" not in store.calls


@pytest.mark.parametrize("over", [{}, {"currency": None}])
async def test_a_persons_live_row_is_never_written(over, monkeypatch, hold_mode):
    """The writer never updates a person row and never changes its tier: it does not even try."""
    store = FakeStore(row=agent_row(origin="person", tier="unverified", checks_stage=None), writes_forbidden=True)
    out = await live(store, **over)
    assert (out["show"], out["reason"], out["written"]) == (False, "person_record_stands", False)


async def test_a_held_live_row_is_not_written_again():
    store = FakeStore(row=agent_row(held=True), writes_forbidden=True)
    assert (await live(store))["reason"] == "held"


async def test_an_expired_agent_row_lapses_and_a_fresh_one_is_admitted():
    store = FakeStore(row=agent_row(unexpired=False, checks_stage="full"))
    out = await live(store)
    assert (out["show"], out["checks_stage"], out["written"]) == (True, "live", True)
    assert [w[0] for w in store.writes] == ["expire", "insert_admitted"]
    assert store.writes[0][1] == 7


async def test_an_unexpired_agent_row_found_under_the_lock_is_served():
    store = FakeStore(row=agent_row(), may=[NOT_SERVED, SERVED_AGENT], writes_forbidden=True)
    out = await live(store)
    assert (out["show"], out["reason"], out["checks_stage"], out["written"]) == (True, "served_tier", "live", False)


@pytest.mark.parametrize("stop", ["held", "withdrawn", "excluded"])
async def test_an_unexpired_agent_row_found_under_the_lock_is_not_shown_when_the_seller_was_stopped_since(stop):
    store = FakeStore(row=agent_row(), may=[NOT_SERVED, aa.MayShow(False, "verified_retailer", stop, 9, "person")],
                      writes_forbidden=True)
    out = await live(store)
    assert (out["show"], out["reason"], out["checks_stage"], out["written"]) == (False, stop, None, False)


async def test_an_unreadable_check_holds_an_existing_agent_row(hold_mode):
    store = FakeStore(row=agent_row(unexpired=False))
    out = await live(store, brand_in_stock=None)
    assert out["written"] is True
    [(op, row_id, evidence, by, reason)] = store.writes
    assert (op, row_id, by, reason) == ("hold", 7, "agent:live_checks", "live_check_unreadable:brand_in_stock")
    assert aa.evidence_ok(evidence)


async def test_a_lost_insert_race_is_not_shown():
    class Racing(FakeStore):
        async def insert_admitted(self, key, origin, evidence, token_sha256):
            raise aa._Concurrent()

    out = await live(Racing())
    assert (out["show"], out["reason"], out["written"]) == (False, "concurrent_write", False)


@pytest.mark.parametrize("mode", ["on", "report"])
@pytest.mark.parametrize("host,brand,market,reason", [
    (HOST, BRAND, "ZZ", "unknown_market"), ("myshopify.com", BRAND, "US", "shared_platform_host"),
    ("bad_host.test", BRAND, "US", "invalid_host"),
    (HOST, "*", "US", "wildcard_brand"), (HOST, "LLC", "US", "empty_brand_key"),
    ("xn--exmple-cua.test", BRAND, "US", "international_domain")])
async def test_a_refused_key_decides_nothing_and_reads_nothing(mode, host, brand, market, reason):
    store = FakeStore(writes_forbidden=True)
    out = await live(store, mode=mode, host=host, brand=brand, market=market)
    assert out["show"] is False and out["written"] is False
    assert (out["would"]["reason"] if mode == "report" else out["reason"]) == reason
    assert store.calls == []


async def test_the_shared_reads_are_made_before_the_transaction_and_report_opens_none():
    store = FakeStore()
    await live(store)
    assert store.calls[:4] == ["attested", "keys", "standing", "transaction"]
    for run in (lambda st: live(st, mode="report"), lambda st: full_run(st, mode="report")):
        store = FakeStore(row=agent_row(), writes_forbidden=True)
        await run(store)
        assert "transaction" not in store.calls and store.calls[:2] == ["attested", "keys"]


async def test_a_key_the_database_spells_differently_decides_nothing():
    store = FakeStore(disagree=True, writes_forbidden=True)
    out = await live(store)
    assert out["reason"] == "key_mismatch_database" and store.calls == ["attested", "keys"]


async def test_the_writer_refuses_a_person_origin_and_off():
    with pytest.raises(ValueError):
        await aa.run_live_admission(mode="on", seller_host=HOST, brand=BRAND, market="US", facts=facts(),
                                    origin="person", store=FakeStore())
    with pytest.raises(ValueError):
        await live(FakeStore(), mode="off")


# ── the full checks, over a fake store ────────────────────────────────────────────────────────────────────


async def full_run(store, mode="on", token=TOKEN, **over):
    return await aa.run_full_checks(mode=mode, seller_host=HOST, brand=BRAND, market="US", checks=full(**over),
                                    decision_token=token, store=store)


async def test_all_found_moves_the_row_to_full():
    store = FakeStore(row=agent_row(), may=SERVED_AGENT)
    out = await full_run(store)
    assert out == {"show": True, "tier": "verified_retailer", "reason": "full_checks_passed", "checks_stage": "full",
                   "mode": "on", "written": True}
    [(op, row_id, evidence)] = store.writes
    assert (op, row_id) == ("set_full", 7)
    assert [e["check"] for e in evidence][-4:] == list(aa.FULL_CHECKS) and aa.evidence_ok(evidence)


async def test_a_check_not_found_withdraws():
    store = FakeStore(row=agent_row())
    out = await full_run(store, shipping_policy=False, legal_identity=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "full_check_not_found", True)
    [(op, _id, _e, by, reason)] = store.writes
    assert (op, by, reason) == ("withdraw", "agent:full_checks", "full_check_not_found:shipping_policy")


async def test_an_unreadable_full_check_holds():
    store = FakeStore(row=agent_row())
    out = await full_run(store, legal_identity=None, contact=None)
    assert (out["show"], out["reason"], out["written"]) == (False, "full_check_unreadable", True)
    [(op, _id, _e, by, reason)] = store.writes
    assert (op, by, reason) == ("hold", "agent:full_checks", "full_check_unreadable:legal_identity,contact")


@pytest.mark.parametrize("row,reason", [
    (None, "no_agent_record"),
    (agent_row(origin="person", checks_stage=None), "person_record_stands"),
    (agent_row(held=True), "held"),
])
@pytest.mark.parametrize("over", [{}, {"contact": False}, {"contact": None}])
async def test_full_checks_write_only_the_agents_live_row(row, reason, over):
    store = FakeStore(row=row, writes_forbidden=True)
    out = await full_run(store, **over)
    assert (out["show"], out["reason"], out["written"]) == (False, reason, False)


async def test_an_expired_row_is_not_moved_to_full_but_is_still_narrowed():
    """So the next live call cannot re-admit a seller whose full checks failed after its row expired."""
    store = FakeStore(row=agent_row(unexpired=False), writes_forbidden=True)
    assert (await full_run(store))["reason"] == "record_expired"
    for over, op in (({"contact": False}, "withdraw"), ({"contact": None}, "hold")):
        store = FakeStore(row=agent_row(unexpired=False))
        out = await full_run(store, **over)
        assert out["written"] is True and [w[0] for w in store.writes] == [op]


async def test_the_full_checks_answer_is_what_seller_may_show_says_after_the_write():
    store = FakeStore(row=agent_row(), may=[SERVED_AGENT, NOT_SERVED])
    out = await full_run(store)
    assert (out["reason"], out["written"], out["show"]) == ("full_checks_passed", True, False)
    assert ("may_show", aa.SellerKey(DOMAIN, "brand alpha", "US")) in store.calls


@pytest.mark.parametrize("stop", ["held", "withdrawn", "excluded", "no_served_tier"])
async def test_a_seller_stopped_since_its_admission_is_not_moved_to_full(stop):
    store = FakeStore(row=agent_row(), may=aa.MayShow(False, "verified_retailer", stop, 9, "person"), writes_forbidden=True)
    out = await full_run(store)
    assert (out["show"], out["reason"], out["checks_stage"], out["written"]) == (False, stop, None, False)


async def test_full_checks_say_nothing_of_the_agents_row_when_a_persons_record_serves_the_key():
    store = FakeStore(row=agent_row(), may=SERVED, writes_forbidden=True)
    out = await full_run(store)
    assert (out["show"], out["reason"], out["tier"], out["checks_stage"], out["written"]) == (
        True, "person_record_serves", "established", None, False)


async def test_full_checks_on_a_full_row_pass_without_a_write_and_still_withdraw_on_a_failure():
    store = FakeStore(row=agent_row(checks_stage="full"), writes_forbidden=True)
    assert (await full_run(store))["reason"] == "already_full"
    store = FakeStore(row=agent_row(checks_stage="full"))
    assert (await full_run(store, returns_policy=False))["reason"] == "full_check_not_found"
    assert [w[0] for w in store.writes] == ["withdraw"]


@pytest.mark.parametrize("over", [{}, {"contact": False}, {"contact": None}])
async def test_full_checks_in_report_write_nothing(over):
    store = FakeStore(row=agent_row(), writes_forbidden=True)
    out = await full_run(store, mode="report", **over)
    assert (out["show"], out["reason"], out["mode"], out["written"]) == (False, "report_only", "report", False)
    assert store.calls == ["attested", "keys"]


async def test_the_move_to_full_waits_for_p1s_mode_and_a_withdrawal_or_hold_does_not():
    store = FakeStore(row=agent_row(), admission_mode="off", writes_forbidden=True)
    assert (await full_run(store))["reason"] == "agent_writes_not_permitted"
    for over, op in (({"contact": False}, "withdraw"), ({"contact": None}, "hold")):
        store = FakeStore(row=agent_row(), admission_mode="off")
        out = await full_run(store, **over)
        assert out["written"] is True and [w[0] for w in store.writes] == [op]


@pytest.mark.parametrize("token", [None, "", "x" * 43, TOKEN[:-1], TOKEN + "x", 43])
@pytest.mark.parametrize("over", [{}, {"contact": False}, {"contact": None}])
async def test_full_checks_need_the_admissions_token(token, over):
    store = FakeStore(row=agent_row(), writes_forbidden=True)
    with pytest.raises(aa.TokenRefused):
        await full_run(store, token=token, **over)
    store = FakeStore(row=agent_row(token_sha256=None), writes_forbidden=True)
    with pytest.raises(aa.TokenRefused):
        await full_run(store, **over)


def test_the_decision_token_is_random_and_only_its_digest_is_kept():
    a, a_sha = aa.new_decision_token()
    b, _ = aa.new_decision_token()
    assert a != b and aa.DECISION_TOKEN_RE.fullmatch(a) and re.fullmatch(r"[0-9a-f]{64}", a_sha)
    assert aa.token_matches(a, a_sha) and not aa.token_matches(b, a_sha) and not aa.token_matches(a, None)


# ── the log ───────────────────────────────────────────────────────────────────────────────────────────────


async def test_one_log_line_per_call_with_counts_and_reasons_only(caplog, monkeypatch):
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    secret_brand = "Brand Zeta Sentinel"
    caplog.set_level(logging.DEBUG)
    runs = [
        lambda: live(FakeStore(), brand=secret_brand),
        lambda: live(FakeStore(), brand=secret_brand, currency=None),
        lambda: live(FakeStore(), host=f"www.{RETAILER}", brand=secret_brand),
        lambda: live(FakeStore(writes_forbidden=True), mode="report", brand=secret_brand, market="SG"),
        lambda: aa.run_full_checks(mode="on", seller_host=HOST, brand=secret_brand, market="US",
                                   checks=full(contact=False), decision_token=TOKEN, store=FakeStore(row=agent_row())),
    ]
    for run in runs:
        caplog.clear()
        await run()
        lines = [r.getMessage() for r in caplog.records if r.name == aa.logger.name]
        assert len(lines) == 1, lines
        line = lines[0]
        for value in (DOMAIN, "examplestore", RETAILER, "bigretailer", secret_brand, "brand zeta", "Zeta",
                      "https://", "ucp_door", "USD", " SG", "=SG", TOKEN):
            assert value.lower() not in line.lower(), (value, line)
        assert re.fullmatch(
            r"seller_agent_admission: kind=(live|full) mode=(on|report) reason=[a-z_]+ action=[a-z_]+ written=[01] "
            r"checks_passed=\d+ checks_failed=\d+ checks_unreadable=\d+", line), line


# ── the route, through the real app ───────────────────────────────────────────────────────────────────────

GATEWAY_KEY = "ak_live_" + "1c" * 32
PARTNER_KEY = "ak_live_" + "2d" * 32
GATEWAY_AGENT = "agent_gateway_seller_admission_test"
PARTNER_AGENT = "agent_seller_admission_partner"
AGENTS = {GATEWAY_AGENT: {"agent_id": GATEWAY_AGENT, "agent_name": "Gateway", "is_active": True},
          PARTNER_AGENT: {"agent_id": PARTNER_AGENT, "agent_name": "Partner", "is_active": True}}
KEYS = {GATEWAY_KEY: GATEWAY_AGENT, PARTNER_KEY: PARTNER_AGENT}


def live_body(**over: Any) -> Dict[str, Any]:
    body = {"request_id": "req_0001", "market": "US", "seller_host": HOST, "brand": BRAND,
            "door_facts": {"store_answered": True, "currency": "USD", "brand_listed": True, "brand_in_stock": True,
                           "read_at": "2026-11-29T08:30:15Z"}}
    body.update(over)
    return body


def full_body(**over: Any) -> Dict[str, Any]:
    checks = {name: {"found": True, "source": f"https://{DOMAIN}/policies/x", "read_at": "2026-11-29T08:31:00Z"}
              for name in aa.FULL_CHECKS}
    body = {"request_id": "req_0001", "market": "US", "seller_host": HOST, "brand": BRAND, "full_checks": checks,
            "decision_token": TOKEN}
    body.update(over)
    return body


@pytest.fixture
async def client(monkeypatch):
    from main import app

    async def get_agent_by_key(api_key, metrics_out=None):
        agent_id = KEYS.get(api_key)
        return dict(AGENTS[agent_id]) if agent_id else None

    async def rate(agent_id, rate_limit=None):
        return True, 1, 60

    async def quota(agent_id, daily_quota=None):
        return True, 1, 1000

    async def stats(agent_id, increment_requests=1, **_):
        return None

    monkeypatch.setattr(agent_auth, "get_agent_by_key", get_agent_by_key)
    monkeypatch.setattr(agent_auth, "check_rate_limit", rate)
    monkeypatch.setattr(agent_auth, "check_daily_quota", quota)
    monkeypatch.setattr(agent_auth, "update_agent_stats", stats)
    monkeypatch.setenv("ISSUING_ASSERTION_VOUCHER_AGENT_IDS", GATEWAY_AGENT)
    monkeypatch.setenv(aa.SWITCH, "on")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _store(monkeypatch, store: Any) -> Any:
    monkeypatch.setattr(aa, "default_store", lambda: store)
    return store


def _untouchable(monkeypatch) -> None:
    def refuse():
        raise AssertionError("the store was reached")

    monkeypatch.setattr(aa, "default_store", refuse)


async def post(c, path, body: Any, *, key: Optional[str] = GATEWAY_KEY, raw: Optional[bytes] = None, **headers):
    out = {"Content-Type": "application/json", **headers}
    if key is not None:
        out["X-API-Key"] = key
    return await c.post(path, content=raw if raw is not None else json.dumps(body).encode(), headers=out)


def detail(res) -> Any:
    body = res.json()
    return body["detail"] if isinstance(body, dict) and isinstance(body.get("detail"), dict) else body


def test_both_paths_are_mounted_behind_the_switch_then_the_caller_key():
    from main import app

    for path in (route.LIVE_PATH, route.FULL_PATH):
        [mounted] = [r for r in app.routes if getattr(r, "path", None) == path]
        assert mounted.methods == {"POST"}
        calls = [d.call for d in mounted.dependant.dependencies]
        assert calls[0] is route._require_enabled, "the switch runs first, so off hides the surface"
        assert agent_auth.get_agent_context in calls


@pytest.mark.parametrize("value", [None, "", "off", "OFF", "1", "true", "yes", "enabled"])
@pytest.mark.parametrize("key", [None, GATEWAY_KEY, PARTNER_KEY])
@pytest.mark.parametrize("path", [route.LIVE_PATH, route.FULL_PATH])
async def test_off_is_the_apps_own_404_for_every_caller(client, monkeypatch, value, key, path):
    if value is None:
        monkeypatch.delenv(aa.SWITCH, raising=False)
    else:
        monkeypatch.setenv(aa.SWITCH, value)
    _untouchable(monkeypatch)
    res = await post(client, path, None, key=key, raw=b"{not json")
    assert res.status_code == 404


async def test_the_switch_is_read_per_call(client, monkeypatch):
    store = _store(monkeypatch, FakeStore())
    monkeypatch.setenv(aa.SWITCH, "off")
    assert (await post(client, route.LIVE_PATH, live_body())).status_code == 404
    monkeypatch.setenv(aa.SWITCH, " Report ")
    res = await post(client, route.LIVE_PATH, live_body())
    assert res.status_code == 200 and res.json()["mode"] == "report" and store.writes == []
    monkeypatch.setenv(aa.SWITCH, "on")
    res = await post(client, route.LIVE_PATH, live_body())
    assert res.json()["mode"] == "on" and [w[0] for w in store.writes] == ["insert_admitted"]


@pytest.mark.parametrize("path", [route.LIVE_PATH, route.FULL_PATH])
async def test_no_key_is_401(client, monkeypatch, path):
    _untouchable(monkeypatch)
    assert (await post(client, path, live_body(), key=None)).status_code == 401


@pytest.mark.parametrize("path", [route.LIVE_PATH, route.FULL_PATH])
async def test_an_unknown_key_is_refused(client, monkeypatch, path):
    _untouchable(monkeypatch)
    assert (await post(client, path, live_body(), key="ak_live_" + "99" * 32)).status_code in (401, 403)


@pytest.mark.parametrize("path", [route.LIVE_PATH, route.FULL_PATH])
async def test_an_agent_that_is_not_a_pivota_service_is_403(client, monkeypatch, path):
    _untouchable(monkeypatch)
    res = await post(client, path, live_body(), key=PARTNER_KEY)
    assert (res.status_code, detail(res)) == (403, {"error": "service_caller_required"})


async def test_the_gateway_gets_the_decision(client, monkeypatch):
    store = _store(monkeypatch, FakeStore())
    res = await post(client, route.LIVE_PATH, live_body())
    assert res.status_code == 200
    answer = res.json()
    assert aa.DECISION_TOKEN_RE.fullmatch(answer.pop("decision_token"))
    assert answer == {"show": True, "tier": "verified_retailer", "reason": "live_checks_passed",
                          "checks_stage": "live", "mode": "on", "written": True}
    assert store.writes[0][1] == aa.SellerKey(DOMAIN, "brand alpha", "US")


@pytest.mark.parametrize("facts_over", [{"brand_listed": False}, {"currency": "EUR"}, {"brand_in_stock": None}])
async def test_a_failed_live_check_writes_nothing_through_the_route(client, monkeypatch, facts_over):
    store = _store(monkeypatch, FakeStore(writes_forbidden=True))
    body = live_body()
    body["door_facts"].update(facts_over)
    res = await post(client, route.LIVE_PATH, body)
    assert res.status_code == 200
    out = res.json()
    assert (out["show"], out["written"]) == (False, False) and out["reason"] in ("live_check_failed", "live_check_unreadable")
    assert "decision_token" not in out and store.writes == []


async def test_full_checks_through_the_route(client, monkeypatch):
    store = _store(monkeypatch, FakeStore(row=agent_row()))
    body = full_body()
    body["full_checks"]["contact"]["found"] = None
    res = await post(client, route.FULL_PATH, body)
    assert res.status_code == 200 and res.json()["reason"] == "full_check_unreadable"
    assert [w[0] for w in store.writes] == ["hold"]


async def test_full_checks_with_another_token_are_409_and_write_nothing(client, monkeypatch):
    store = _store(monkeypatch, FakeStore(row=agent_row(), writes_forbidden=True))
    res = await post(client, route.FULL_PATH, full_body(decision_token="z" * 43))
    assert (res.status_code, detail(res)) == (409, {"error": "decision_token_mismatch"})
    assert store.writes == []


async def test_an_oversize_body_is_413_before_it_is_read(client, monkeypatch):
    _untouchable(monkeypatch)
    big = json.dumps(live_body(brand="x" * 100)).encode() + b" " * route.MAX_REQUEST_BYTES
    res = await post(client, route.LIVE_PATH, None, raw=big)
    assert (res.status_code, detail(res)) == (413, {"error": "payload_too_large"})


async def test_a_declared_oversize_body_is_413_and_never_read(client, monkeypatch):
    _untouchable(monkeypatch)

    async def never(_request):
        raise AssertionError("an oversize declared body was read")

    monkeypatch.setattr(route, "_read_capped", never)
    res = await post(client, route.LIVE_PATH, None, raw=b"{}",
                     **{"Content-Length": str(route.MAX_REQUEST_BYTES + 1)})
    assert (res.status_code, detail(res)) == (413, {"error": "payload_too_large"})


async def test_a_chunked_body_stops_at_the_cap(client, monkeypatch):
    """No Content-Length: the body is read as a stream and reading stops once it passes the cap."""
    _untouchable(monkeypatch)
    sent = []

    async def chunks():
        for _ in range(64):
            sent.append(1)
            yield b" " * 1024

    res = await client.post(route.LIVE_PATH, content=chunks(),
                            headers={"Content-Type": "application/json", "X-API-Key": GATEWAY_KEY})
    assert (res.status_code, detail(res)) == (413, {"error": "payload_too_large"})


def _without(body: Dict[str, Any], *path: str) -> Dict[str, Any]:
    copy = json.loads(json.dumps(body))
    target = copy
    for part in path[:-1]:
        target = target[part]
    target.pop(path[-1])
    return copy


def _with(body: Dict[str, Any], value: Any, *path: str) -> Dict[str, Any]:
    copy = json.loads(json.dumps(body))
    target = copy
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    return copy


BAD_LIVE = [
    ("an_unknown_member", _with(live_body(), "x", "verdict")),
    ("an_unknown_fact", _with(live_body(), True, "door_facts", "admitted")),
    ("no_request_id", _without(live_body(), "request_id")),
    ("a_request_id_with_a_space", _with(live_body(), "req 1", "request_id")),
    ("no_door_facts", _without(live_body(), "door_facts")),
    ("store_answered_as_a_string", _with(live_body(), "true", "door_facts", "store_answered")),
    ("brand_listed_as_a_number", _with(live_body(), 1, "door_facts", "brand_listed")),
    ("a_currency_that_is_not_three_letters", _with(live_body(), "US$", "door_facts", "currency")),
    ("a_missing_currency", _without(live_body(), "door_facts", "currency")),
    ("a_read_at_with_no_zone", _with(live_body(), "2026-11-29T08:30:15", "door_facts", "read_at")),
    ("an_empty_brand", _with(live_body(), "", "brand")),
    ("a_long_host", _with(live_body(), "a" * 254, "seller_host")),
]


@pytest.mark.parametrize("name,body", BAD_LIVE, ids=[c[0] for c in BAD_LIVE])
async def test_a_malformed_live_body_is_400_naming_only_the_member(client, monkeypatch, name, body):
    _untouchable(monkeypatch)
    res = await post(client, route.LIVE_PATH, body)
    assert res.status_code == 400, res.text
    out = detail(res)
    assert out["error"] == "invalid_body"
    assert BRAND not in res.text and DOMAIN not in res.text


@pytest.mark.parametrize("reason,error", [("record_unattested:guards_are_on", "record_unattested"),
                                          ("record_unattested:unreadable:OSError", "record_unattested"),
                                          ("lock_timeout", "no_decision")])
async def test_no_decision_is_503_and_names_only_whether_the_record_was_attested(client, monkeypatch, reason, error):
    async def none(**_kw):
        raise aa.NoDecision(reason)

    monkeypatch.setattr(aa, "run_live_admission", none)
    monkeypatch.setattr(aa, "run_full_checks", none)
    for path, body in ((route.LIVE_PATH, live_body()), (route.FULL_PATH, full_body())):
        res = await post(client, path, body)
        assert (res.status_code, detail(res)) == (503, {"error": error})


async def _get(c, path, *, key=GATEWAY_KEY):
    return await c.get(path, headers={"X-API-Key": key} if key else {})


@pytest.mark.parametrize("mode", ["report", "on"])
@pytest.mark.parametrize("action", ["refuse", "hold"])
async def test_the_mode_read_says_the_mode_and_the_fail_action_and_nothing_else(client, monkeypatch, mode, action):
    _untouchable(monkeypatch)
    monkeypatch.setenv(aa.SWITCH, mode)
    monkeypatch.setattr(aa, "LIVE_CHECK_FAIL_ACTION", action)
    res = await _get(client, route.MODE_PATH)
    assert (res.status_code, res.json()) == (200, {"mode": mode, "live_check_fail_action": action})


@pytest.mark.parametrize("value", [None, "", "off", "1", "true", "shadow"])
async def test_the_mode_read_is_404_when_off(client, monkeypatch, value):
    _untouchable(monkeypatch)
    monkeypatch.delenv(aa.SWITCH, raising=False)
    if value is not None:
        monkeypatch.setenv(aa.SWITCH, value)
    for key in (None, PARTNER_KEY, GATEWAY_KEY):
        assert (await _get(client, route.MODE_PATH, key=key)).status_code == 404


async def test_the_mode_read_is_for_the_service_key_only(client, monkeypatch):
    monkeypatch.setenv(aa.SWITCH, "report")
    for key, status in ((None, 401), (PARTNER_KEY, 403), (GATEWAY_KEY, 200)):
        assert (await _get(client, route.MODE_PATH, key=key)).status_code == status, key


@pytest.mark.parametrize("path,body", [(route.LIVE_PATH, live_body), (route.FULL_PATH, full_body)], ids=["live", "full"])
async def test_a_caller_that_may_only_measure_is_never_answered_by_the_writer(client, monkeypatch, path, body):
    store = _store(monkeypatch, FakeStore(row=agent_row()))
    monkeypatch.setenv(aa.SWITCH, "on")
    res = await post(client, path, {**body(), "require_mode": "report"})
    assert (res.status_code, detail(res)) == (409, {"error": "mode_mismatch"})
    assert store.calls == [] and store.writes == []
    monkeypatch.setenv(aa.SWITCH, "report")
    assert (await post(client, path, {**body(), "require_mode": "report"})).status_code == 200
    assert store.writes == []


async def test_the_mode_required_and_the_mode_run_under_are_one_read(client, monkeypatch):
    """The switch moves to `on` after the dependency's read: the call is refused, never run as the writer."""
    store = _store(monkeypatch, FakeStore())
    answers = iter(["report", "report", "on", "on", "on"])  # the middleware's, the dependency's, the decision's
    monkeypatch.setattr(aa, "agent_mode", lambda env=None: next(answers))
    res = await post(client, route.LIVE_PATH, {**live_body(), "require_mode": "report"})
    assert (res.status_code, detail(res)) == (409, {"error": "mode_mismatch"}) and store.calls == []


@pytest.mark.parametrize("path,body", [(route.LIVE_PATH, live_body), (route.FULL_PATH, full_body)], ids=["live", "full"])
@pytest.mark.parametrize("required", [True, False])
async def test_the_switch_moving_to_on_after_the_decisions_read_never_makes_it_the_writer(client, monkeypatch, path, body, required):
    """Read by the middleware, the dependency and the decision as `report`, and `on` from then on: no later read decides."""
    store = _store(monkeypatch, FakeStore(row=agent_row(), writes_forbidden=True))
    reads = ["report"] * 3
    monkeypatch.setattr(aa, "agent_mode", lambda env=None: reads.pop(0) if reads else "on")
    res = await post(client, path, {**body(), **({"require_mode": "report"} if required else {})})
    assert res.status_code == 200 and res.json()["mode"] == "report" and res.json()["show"] is False
    assert store.writes == [] and reads == []


async def test_the_mode_read_says_404_when_the_switch_goes_off_after_the_dependency_read_it(client, monkeypatch):
    reads = ["report", "report"]  # the middleware's and the dependency's
    monkeypatch.setattr(aa, "agent_mode", lambda env=None: reads.pop(0) if reads else "off")
    assert (await _get(client, route.MODE_PATH)).status_code == 404


@pytest.mark.parametrize("path,body", [(route.LIVE_PATH, live_body), (route.FULL_PATH, full_body)], ids=["live", "full"])
async def test_an_unknown_members_name_is_not_echoed(client, monkeypatch, caplog, path, body):
    _untouchable(monkeypatch)
    monkeypatch.setenv(aa.SWITCH, "on")
    caplog.set_level("DEBUG")
    inner = "door_facts" if "door_facts" in body() else "full_checks"
    for payload in ({**body(), "secret@mail.test typed sentence": 1},
                    {**body(), inner: {**body()[inner], "secret@mail.test typed sentence": 1}}):
        res = await post(client, path, payload)
        assert res.status_code == 400 and "extra_forbidden" in res.text
        assert "typed sentence" not in res.text and "typed sentence" not in caplog.text


@pytest.mark.parametrize("length", ["\u00b2", "9" * 4301, "9" * 10, "-1", "1e3", " "])
async def test_a_strange_content_length_is_no_fault(monkeypatch, length):
    """Read straight from the header: a superscript two is a digit to str.isdigit and no number to int()."""
    from starlette.requests import Request as Req

    async def yes(_key):
        return True

    async def receive():
        return {"type": "http.request", "body": json.dumps(live_body()).encode(), "more_body": False}

    monkeypatch.setattr(route.agent_auth, "_is_service_caller", yes)
    req = Req({"type": "http", "method": "POST", "path": route.LIVE_PATH, "query_string": b"",
               "headers": [(b"content-length", length.encode("latin-1"))]}, receive)
    got = await route._guarded_body(req, route.LiveAdmissionBody)
    if length.startswith("9"):
        assert got.status_code == 413
    else:
        assert isinstance(got, route.LiveAdmissionBody)


@pytest.mark.parametrize("path,body", [(route.LIVE_PATH, live_body), (route.FULL_PATH, full_body)], ids=["live", "full"])
async def test_an_explicit_null_is_not_the_same_as_requiring_nothing(client, monkeypatch, path, body):
    _untouchable(monkeypatch)
    monkeypatch.setenv(aa.SWITCH, "on")
    assert (await post(client, path, {**body(), "require_mode": None})).status_code == 400
    raw = json.dumps(body())[:-1] + ', "require_mode": "report", "require_mode": null}'
    res = await client.post(path, content=raw, headers={"X-API-Key": GATEWAY_KEY, "content-type": "application/json"})
    assert res.status_code == 400


@pytest.mark.parametrize("value", ["on", "off", "", "Report", True, 1, ["report"]])
async def test_only_report_can_be_required(client, monkeypatch, value):
    _untouchable(monkeypatch)
    monkeypatch.setenv(aa.SWITCH, "on")
    res = await post(client, route.LIVE_PATH, {**live_body(), "require_mode": value})
    assert res.status_code == 400


BAD_FULL = [
    ("a_missing_check", _without(full_body(), "full_checks", "contact")),
    ("an_extra_check", _with(full_body(), {"found": True, "source": "x", "read_at": "2026-11-29T08:31:00Z"},
                             "full_checks", "reviews")),
    ("a_source_with_a_query", _with(full_body(), "https://examplestore.test/p?email=a", "full_checks", "contact",
                                    "source")),
    ("a_source_with_a_capital_host", _with(full_body(), "https://ExampleStore.test/p", "full_checks", "contact",
                                           "source")),
    ("found_as_a_string", _with(full_body(), "yes", "full_checks", "contact", "found")),
    ("no_decision_token", _without(full_body(), "decision_token")),
    ("a_short_decision_token", _with(full_body(), "abc", "decision_token")),
    ("a_percent_encoded_source", _with(full_body(), "https://examplestore.test/p/a%40b.test", "full_checks", "contact",
                                       "source")),
]


@pytest.mark.parametrize("name,body", BAD_FULL, ids=[c[0] for c in BAD_FULL])
async def test_a_malformed_full_body_is_400(client, monkeypatch, name, body):
    _untouchable(monkeypatch)
    res = await post(client, route.FULL_PATH, body)
    assert res.status_code == 400, res.text
    assert "email=a" not in res.text


async def test_not_json_is_400(client, monkeypatch):
    _untouchable(monkeypatch)
    res = await post(client, route.LIVE_PATH, None, raw=b"{not json")
    assert (res.status_code, detail(res)) == (400, {"error": "invalid_body", "fields": []})


async def test_sqlite_has_no_decision_function_so_the_answer_is_no_decision(client, caplog):
    caplog.set_level(logging.DEBUG)
    res = await post(client, route.LIVE_PATH, live_body())
    assert (res.status_code, detail(res)) == (503, {"error": "no_decision"})
    assert all(DOMAIN not in r.getMessage() and BRAND not in r.getMessage() for r in caplog.records)


async def test_an_unexpected_error_is_no_decision_and_logs_no_value(client, monkeypatch, caplog):
    class Exploding(FakeStore):
        async def may_show(self, key):
            raise RuntimeError(f"boom {key.selling_domain}")

    _store(monkeypatch, Exploding())
    caplog.set_level(logging.DEBUG)
    res = await post(client, route.LIVE_PATH, live_body())
    assert (res.status_code, detail(res)) == (503, {"error": "no_decision"})
    assert all(DOMAIN not in r.getMessage() for r in caplog.records)
