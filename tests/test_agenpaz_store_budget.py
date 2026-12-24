"""The shared store budget (services/payment_orchestration/store_fetch_budget) and the live store verdicts
(db/agenpaz_store_verdicts) on the real statements, on whichever engine DATABASE_URL names. Offline: the store answers
are httpx.MockTransport ones; no store, prod, staging or cloud is reached."""
from __future__ import annotations

import email.utils

import httpx
import pytest

from db.database import IS_POSTGRES, database
from services.payment_orchestration import store_fetch_budget as budget
from tests.store_check_fixtures import reset_store_checks, verdict_rows

HOST = "shop.example"


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    for name in (budget.FIRST_SIGHT_SECONDS, budget.HOST_PER_MINUTE, budget.HOST_WORKER_RESERVE,
                 budget.AGENT_PER_HOUR, budget.AGENT_FIRST_SIGHTS_PER_HOUR, budget.READ_FIRST_SECONDS,
                 budget.READ_FIRST_BURST, "AGENPAZ_STORE_NEGATIVE_DAYS",
                 "AGENPAZ_STORE_POSITIVE_HOURS"):
        monkeypatch.delenv(name, raising=False)
    connected = database.is_connected
    if not connected:
        await database.connect()
    from db import crawl_egress_pacer

    crawl_egress_pacer.reset_for_tests()
    await reset_store_checks()
    try:
        yield
    finally:
        await reset_store_checks()
        if IS_POSTGRES and not connected:
            await database.disconnect()


class _Scoped:
    def __init__(self, agent=None, worker=False, *, reading=False):
        self.reading = reading
        self.agent, self.worker = agent, worker

    def __enter__(self):
        self.token = budget.enter(self.agent, worker=self.worker, product_read=self.reading)
        return budget.scope.get()

    def __exit__(self, *exc):
        budget.leave(self.token)


async def _leases(bucket):
    return await database.fetch_val("SELECT leases FROM crawl_egress_pacer WHERE bucket = :b", {"b": bucket})


async def _age(bucket, seconds):
    """Move a bucket's next free instant back by `seconds`, as the clock moving forward would."""
    await database.execute("UPDATE crawl_egress_pacer SET next_free_epoch = next_free_epoch - :s WHERE bucket = :b",
                           {"s": float(seconds), "b": bucket})


async def _tick(seconds=1.0):
    """The clock moves forward `seconds` for every store bucket."""
    await database.execute("UPDATE crawl_egress_pacer SET next_free_epoch = next_free_epoch - :s"
                           " WHERE bucket LIKE 'store_check:%'", {"s": float(seconds)})


# ── the per-host first sight ─────────────────────────────────────────────────────────────────────────────────────

async def test_one_first_sight_per_host_per_ten_minutes_with_www_folded():
    with _Scoped("agent_a") as scope:
        budget.need_first_sight("www." + HOST)
        await budget.spend(HOST)
        assert budget.took_first_sight("WWW." + HOST)
        await budget.spend("www." + HOST)  # the same scope's later requests are not first sights
    assert await _leases("store_check:first:" + HOST) == 1
    with _Scoped("agent_b"):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend("www." + HOST)
    assert refused.value.reason == "store_check_rate_limited" and 590 <= refused.value.retry_after <= 600
    with _Scoped("agent_b"):
        budget.need_first_sight("other.example")
        await budget.spend("other.example")  # another host is its own budget
    await _age("store_check:first:" + HOST, 601)
    with _Scoped("agent_b"):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
    assert await _leases("store_check:first:" + HOST) == 2


async def test_the_worker_never_starts_a_first_sight():
    with _Scoped("agent_a", worker=True):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
        assert not budget.took_first_sight(HOST)
    assert await _leases("store_check:first:" + HOST) is None


# ── the per-host minute, with the worker's reserve ───────────────────────────────────────────────────────────────

async def test_the_web_gets_eight_requests_a_minute_and_the_worker_the_last_four():
    with _Scoped("agent_a"):
        for _ in range(8):
            await budget.spend(HOST)
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend(HOST)
        # Until BOTH the shared minute and the web's own rate admit it (the web's: 7.5 s a request).
        assert 7 <= refused.value.retry_after <= 8
    # All or none: the agent's hour (charged before the host's minute) kept nothing of the refused take.
    assert await _leases("store_check:agent:agent_a") == 8
    with _Scoped("agent_a", worker=True):
        for _ in range(4):
            await budget.spend(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)
    assert await _leases("store_check:host:" + HOST) == 12
    await _tick(60)
    with _Scoped("agent_a"):
        await budget.spend(HOST)


async def test_a_whole_guest_cart_is_reserved_at_once_or_not_at_all():
    with _Scoped("agent_a", worker=True):
        await budget.spend(HOST, 6)
        await budget.spend(HOST, 6)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST, 6)
    assert await _leases("store_check:host:" + HOST) == 2


# ── the per-agent hour ───────────────────────────────────────────────────────────────────────────────────────────

async def test_an_agent_hour_is_its_own_counted_by_the_worker_and_all_or_none(monkeypatch):
    monkeypatch.setenv(budget.AGENT_PER_HOUR, "3")
    with _Scoped("agent_a"):
        for host in ("a.example", "b.example", "c.example"):
            await budget.spend(host)
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend("d.example")
        assert 1190 <= refused.value.retry_after <= 1200
    # All or none: the refused take charged no host.
    assert await _leases("store_check:host:d.example") is None
    with _Scoped("agent_b"):
        await budget.spend("d.example")
    # The worker's requests for agent_a's purchases are counted, never refused by the hour...
    with _Scoped("agent_a", worker=True):
        await budget.spend("e.example")
        await budget.spend("f.example")
    assert await _leases("store_check:agent:agent_a") == 5
    # ...and the agent's next web request waits for them too.
    await _age("store_check:agent:agent_a", 1200)
    with _Scoped("agent_a"):
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend("g.example")


async def test_no_scope_is_charged_to_the_host_only_at_the_web_limit():
    for _ in range(8):
        await budget.spend(HOST)
    with pytest.raises(budget.StoreCheckRateLimited):
        await budget.spend(HOST)
    rows = await database.fetch_all("SELECT bucket FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'"
                                    " ORDER BY bucket")
    assert [r[0] for r in rows] == ["store_check:host:" + HOST, "store_check:web:" + HOST]


# ── rows and dials that could strand a host ──────────────────────────────────────────────────────────────────────

async def test_a_poisoned_row_heals_instead_of_refusing_for_hours():
    with _Scoped("agent_a"):
        await budget.spend(HOST)
    await _age("store_check:host:" + HOST, -1_000_000)
    with _Scoped("agent_a"):
        await budget.spend(HOST)


async def test_the_edge_pacers_bucket_is_never_touched():
    from db import crawl_egress_pacer

    await crawl_egress_pacer.lease_slots("shopify_edge", slots=1, rate_per_s=2.0, horizon_s=60)
    before = await database.fetch_one("SELECT next_free_epoch, leases FROM crawl_egress_pacer WHERE bucket='shopify_edge'")
    with _Scoped("agent_a"):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
    after = await database.fetch_one("SELECT next_free_epoch, leases FROM crawl_egress_pacer WHERE bucket='shopify_edge'")
    assert tuple(after) == tuple(before)
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket='shopify_edge'")


@pytest.mark.parametrize("raw,value", [("0", 12), ("-3", 12), ("nan", 12), ("inf", 12), ("twelve", 12), ("", 12),
                                       ("6", 6), ("6.2", 7), ("100000", 120)])
def test_a_typo_never_means_unlimited(monkeypatch, raw, value):
    monkeypatch.setenv(budget.HOST_PER_MINUTE, raw)
    assert budget.dial(budget.HOST_PER_MINUTE) == value


def test_the_defaults():
    assert {name: budget.dial(name) for name in budget._DIALS} == {
        budget.FIRST_SIGHT_SECONDS: 600, budget.HOST_PER_MINUTE: 12, budget.HOST_WORKER_RESERVE: 4,
        budget.AGENT_PER_HOUR: 120, budget.AGENT_FIRST_SIGHTS_PER_HOUR: 30, budget.READ_FIRST_SECONDS: 600,
        budget.READ_FIRST_BURST: 3}


async def test_an_uncountable_budget_refuses_and_never_lets_a_request_out(monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(database, "fetch_one", broken)
    with _Scoped("agent_a"):
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend(HOST)
    assert refused.value.retry_after == budget.DB_FAILURE_RETRY_SECONDS


async def test_the_refusal_is_a_clean_429_with_retry_after():
    from routes.agent_commerce_reap import _refused

    response = _refused(budget.StoreCheckRateLimited(42, "detail never shown"))
    assert response.status_code == 429 and response.headers["Retry-After"] == "42"
    assert response.body == b'{"error":"store_check_rate_limited","retry_after_seconds":42}'


# ── the verdicts ─────────────────────────────────────────────────────────────────────────────────────────────────

async def _shift(seconds):
    shift = f"now() - interval '{int(seconds)} seconds'" if IS_POSTGRES else f"datetime('now', '-{int(seconds)} seconds')"
    await database.execute(f"UPDATE agenpaz_store_verdicts SET checked_at = {shift}")


@pytest.mark.parametrize("age,negative", [(0, "card_not_accepted"), (7 * 86400 - 60, "card_not_accepted"),
                                          (7 * 86400 + 60, None)])
async def test_a_negative_stands_for_seven_days(age, negative):
    from db import agenpaz_store_verdicts as verdicts

    assert await verdicts.record_negative("www." + HOST, "US", "card_not_accepted", source="first_sight",
                                          product="/products/one#1")
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight",
                                          product="/products/two#2")
    await _shift(age)
    assert (await verdicts.standing(HOST, "US")) == verdicts.Standing(negative=negative)


async def test_the_negative_window_is_a_dial(monkeypatch):
    from db import agenpaz_store_verdicts as verdicts

    monkeypatch.setenv(verdicts.NEGATIVE_DAYS, "1")
    assert await verdicts.record_negative(HOST, "US", "login_required", source="checkout")
    await _shift(86400 + 60)
    assert (await verdicts.standing(HOST, "US")).negative is None


@pytest.mark.parametrize("age,positive", [(0, True), (86400 - 60, True), (86400 + 60, False)])
async def test_a_positive_lets_through_for_its_ttl(age, positive):
    from db import agenpaz_store_verdicts as verdicts

    assert await verdicts.record_positive(HOST, "US", source="first_sight")
    await _shift(age)
    assert (await verdicts.standing(HOST, "US")) == verdicts.Standing(positive=positive)


async def test_a_first_sight_never_replaces_an_unexpired_negative_and_a_checkout_does():
    from db import agenpaz_store_verdicts as verdicts

    assert await verdicts.record_negative(HOST, "US", "no_guest_checkout", source="checkout")
    await verdicts.record_positive(HOST, "US", source="first_sight")
    assert await verdict_rows() == [(HOST, "US", "negative", "checkout", "no_guest_checkout")]
    await _shift(7 * 86400 + 60)
    await verdicts.record_positive(HOST, "US", source="first_sight")
    assert await verdict_rows() == [(HOST, "US", "positive", "first_sight", "first_sight_passed")]
    assert await verdicts.record_negative(HOST, "US", "checkout_pay_disabled", source="checkout")
    assert await verdicts.record_positive(HOST, "US", source="checkout")
    assert await verdict_rows() == [(HOST, "US", "positive", "checkout", "checkout_completed")]


@pytest.mark.parametrize("reason", ["timeout", "store_check_rate_limited", "row_variant_unverified", "seller_excluded"])
async def test_our_own_errors_are_never_store_negatives(reason):
    from db import agenpaz_store_verdicts as verdicts

    with pytest.raises(ValueError):
        await verdicts.record_negative(HOST, "US", reason, source="checkout")
    assert await verdict_rows() == []


async def test_an_unreadable_verdict_is_not_clear(monkeypatch):
    from services.payment_orchestration import agenpaz_eligibility as policy

    await database.execute("DROP TABLE agenpaz_store_verdicts")
    monkeypatch.setattr(policy, "safe_host", lambda host: True)
    monkeypatch.setattr(policy.sx, "seller_exclusion_enabled", lambda: True)

    async def enabled(*args):
        return False

    async def no_block(*args):
        return None

    monkeypatch.setattr(policy, "merchant_disabled", enabled)
    monkeypatch.setattr(policy.agent_run_condition, "block_cause", no_block)
    assert await policy.clear(HOST) is False


# ── the store's own refusals, as the real readers raise them ────────────────────────────────────────────────────

def _answer(status=200, body="", **headers):
    return httpx.Response(status, text=body, headers={"Content-Type": "text/html",
                                                      "Date": email.utils.formatdate(usegmt=True), **headers})


@pytest.mark.parametrize("status,store_side", [(401, True), (403, False), (405, False), (429, False), (503, False),
                                               (404, False)])
async def test_a_cart_action_refused_by_the_store_is_its_verdict_and_a_throttle_is_not(status, store_side):
    from services.payment_orchestration import guest_cart

    async def handler(request):
        return _answer(status)

    session = guest_cart._Session(httpx.MockTransport(handler), HOST)
    with pytest.raises(ValueError) as raised:
        await session.read("/cart/add", fields={"id": "1"}, cart_action=True)
    assert isinstance(raised.value, guest_cart.links.StoreSide) is store_side
    if store_side:
        assert raised.value.reason == "guest_cart_unavailable"


def test_a_password_box_on_the_cart_page_is_no_login_gate_and_a_redirect_tag_is_not_the_stores():
    from services.payment_orchestration import guest_cart

    page = guest_cart._CartPage(b'<form action="/account/login"><input type="password" name="p"></form>'
                                b'<a href="/checkout">Check out</a>')
    assert page.links == ["/checkout"]
    with pytest.raises(ValueError) as plain:
        guest_cart._CartPage(b'<meta http-equiv="refresh" content="0">')
    assert not isinstance(plain.value, guest_cart.links.StoreSide)


def test_an_offer_listing_no_card_is_the_stores_and_a_missing_list_defers():
    import json

    from services.payment_orchestration import storefront_links as links

    url = f"https://{HOST}/item/new-shade"
    offer = {"@type": "Offer", "price": "14.50", "priceCurrency": "USD", "availability": "https://schema.org/InStock",
             "checkoutPageURLTemplate": f"https://{HOST}/checkout?items={{VARIANT_ID_1}}:{{Quantity_1}}"}
    product = {"@context": "https://schema.org", "@type": "Product", "sku": "123", "name": "New Shade",
               "brand": {"name": "Example"}, "offers": offer}

    def page(doc):
        return (f'<link rel="canonical" href="{url}"><script type="application/ld+json">{json.dumps(doc)}</script>'
                ).encode()

    assert links._page_item(page(product), url, "123")[0] == "structured"
    offer["acceptedPaymentMethod"] = ["http://purl.org/goodrelations/v1#Cash", "ByBankTransferInAdvance"]
    with pytest.raises(links.StoreSide) as raised:
        links._page_item(page(product), url, "123")
    assert raised.value.reason == "card_not_accepted"


@pytest.mark.parametrize("change,reason", [({"login_required": True}, "login_required"),
                                           ({"guest_checkout": False}, "no_guest_checkout"),
                                           ({"card_available": False}, "card_not_accepted"),
                                           ({"merchant": "other.example"}, None), ({"cardLast4": "12"}, None),
                                           ({"missing_required": ["phone"]}, None), ({"errors": ["x"]}, None)])
def test_only_the_stores_own_refusal_on_the_confirm_card_is_a_verdict(change, reason):
    from types import SimpleNamespace

    from services.payment_orchestration import a2a_rail_worker as worker

    data = dict({"merchant": HOST, "cardBrand": "visa", "cardLast4": "3478"}, **change)
    card = SimpleNamespace(component="checkout.confirm", data=data, action_ids=lambda: ["confirm"])
    setup = SimpleNamespace(cards=[card])
    assert worker._guest_card_ready(setup, HOST) is False
    assert worker._guest_card_store_reason(setup, HOST) == reason
    assert worker._guest_card_store_reason(setup, "www." + HOST) == reason


# ── review follow-ups: the reserve as a rate, first sights, heal horizons, the reads' own charges ────────────────

async def _ahead(bucket):
    row = await database.fetch_one(budget._sql(budget._READ), {"bucket": bucket})
    return float(row["next_free_epoch"]) - float(row["db_now"])


async def test_two_minutes_of_web_load_at_full_rate_still_lets_the_worker_cart_through():
    """The web asks every second for two simulated minutes. Its own bucket holds it to 8 a minute, so the worker's
    whole guest cart (6 requests at once) gets through within the run, and the web keeps its 8 a minute."""
    web = 0
    cart_at = None
    for second in range(120):
        with _Scoped("agent_web"):
            try:
                await budget.spend(HOST)
                web += 1
            except budget.StoreCheckRateLimited:
                pass
        if cart_at is None:
            with _Scoped("agent_cart", worker=True):
                try:
                    await budget.spend(HOST, 6)
                    cart_at = second
                except budget.StoreCheckRateLimited:
                    pass
        await _tick()
    assert cart_at is not None and cart_at < 60, cart_at
    # The web's burst of 8, then one each 7.5 s, less the few seconds the cart held the shared minute.
    assert 18 <= web <= 24, web


@pytest.mark.parametrize("reserve,web", [("50", 1), ("12", 1), ("0", 12)])
async def test_the_reserve_is_clamped_so_the_web_keeps_one_request(monkeypatch, reserve, web):
    monkeypatch.setenv(budget.HOST_WORKER_RESERVE, reserve)
    admitted = 0
    with _Scoped("agent_a"):
        for _ in range(13):
            try:
                await budget.spend(HOST)
                admitted += 1
            except budget.StoreCheckRateLimited:
                pass
    assert admitted == web


async def test_the_worker_reserves_its_whole_guest_cart_in_one_take(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from services.payment_orchestration import a2a_rail_worker as worker, guest_cart

    assert worker.GUEST_CART_REQUESTS == budget.LARGEST_UNITS == 6
    monkeypatch.setattr(guest_cart, "required", lambda row: True)
    step = SimpleNamespace(row={"merchant_domain": "www." + HOST}, id="ap_fixture", release=AsyncMock())
    with _Scoped("agent_a", worker=True):
        assert await worker._guest_cart_budget(step) is None
    assert 29 <= await _ahead("store_check:host:" + HOST) <= 30  # six requests of 5 s each
    assert await _leases("store_check:host:" + HOST) == 1


async def test_a_take_larger_than_a_guest_cart_is_never_made():
    with pytest.raises(ValueError):
        await budget.spend(HOST, budget.LARGEST_UNITS + 1)


async def test_a_whole_cart_on_a_one_a_minute_host_is_not_healed_away(monkeypatch):
    """At 1 a minute a cart is 6 minutes ahead, past twice the minute window: the heal horizon covers it."""
    monkeypatch.setenv(budget.HOST_PER_MINUTE, "1")
    with _Scoped("agent_a", worker=True):
        await budget.spend(HOST, 6)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST, 6)


async def test_the_workers_counted_requests_never_hand_the_agent_its_hour_back(monkeypatch):
    monkeypatch.setenv(budget.AGENT_PER_HOUR, "1")
    charge = budget._agent_charge("agent_a", True, 1)
    with _Scoped("agent_a", worker=True):
        for n in range(9):
            await budget.spend(f"h{n}.example")
    # Nine hours counted, filled only to just inside the heal horizon (tolerance 0 + seven units = 7 h): never past it.
    assert budget._heal(charge) - 3601 <= await _ahead("store_check:agent:agent_a") <= budget._heal(charge) - 3599
    with _Scoped("agent_a"):
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend("e.example")


async def test_a_first_sight_is_given_back_when_the_store_never_answered():
    async def silent(answered):
        raise httpx.ConnectError("no route")

    async def answers(answered):
        answered()
        raise httpx.ReadTimeout("slow body")

    with _Scoped("agent_a"):
        budget.need_first_sight(HOST)
        with pytest.raises(httpx.ConnectError):
            await budget.metered(HOST, silent, 2.25)
        assert not budget.took_first_sight(HOST)
    with _Scoped("agent_b"):
        budget.need_first_sight(HOST)
        with pytest.raises(httpx.ReadTimeout):
            await budget.metered(HOST, answers, 2.25)  # the slot is free again; this time the store answered
        assert budget.took_first_sight(HOST)
    with _Scoped("agent_c"):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)


async def test_a_silent_second_request_does_not_give_back_a_first_sight_the_store_used():
    """The store answered this scope's first request. Whatever happens to the next one, the store was checked."""
    async def answers(answered):
        answered()

    async def silent(answered):
        raise httpx.ConnectTimeout("a slow page")

    with _Scoped("agent_a"):
        budget.need_first_sight(HOST)
        await budget.metered(HOST, answers, 2.25)
        with pytest.raises(httpx.ConnectTimeout):
            await budget.metered(HOST, silent, 2.25)
        assert budget.took_first_sight(HOST)
    with _Scoped("agent_b"):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)


async def test_one_agent_cannot_lock_many_stores_first_sights(monkeypatch):
    monkeypatch.setenv(budget.AGENT_FIRST_SIGHTS_PER_HOUR, "2")
    with _Scoped("agent_a"):
        for host in ("a.example", "b.example"):
            budget.need_first_sight(host)
            await budget.spend(host)
        budget.need_first_sight("c.example")
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend("c.example")
        await budget.spend("a.example")  # a host it already saw is no first sight
    assert await _leases("store_check:first:c.example") is None
    with _Scoped("agent_b"):
        budget.need_first_sight("c.example")
        await budget.spend("c.example")


async def test_a_slow_budget_is_a_retry_never_the_reads_timeout(monkeypatch):
    import asyncio

    from services.payment_orchestration import storefront_links as links

    async def slow(charges, db=None):
        await asyncio.sleep(5)

    async def never(*args, **kwargs):
        raise AssertionError("no store read after an uncounted budget")

    monkeypatch.setattr(budget, "TAKE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(budget, "_take", slow)
    monkeypatch.setattr(links, "_get", never)
    with pytest.raises(budget.StoreCheckRateLimited) as refused:
        await links._read(HOST, "/products/one", "text/html")
    assert refused.value.retry_after == budget.DB_FAILURE_RETRY_SECONDS


def test_the_shipped_limit_is_short_and_other_tests_do_not_run_under_it(shipped_store_budget_limit):
    # tests/conftest.py raises the limit for the whole suite, so only this test sees the production value.
    assert 0 < shipped_store_budget_limit <= 2.0
    assert budget.TAKE_TIMEOUT_SECONDS == 60.0


async def test_a_storefront_page_read_is_charged_before_it_goes_out(monkeypatch):
    from services.payment_orchestration import storefront_links as links

    async def get(host, path, mime, answered, seconds=2):
        assert await _leases("store_check:host:" + HOST) == 1
        answered()
        return b"<html></html>", 0

    monkeypatch.setattr(links, "_get", get)
    with _Scoped("agent_a"):
        assert await links._read(HOST, "/products/one", "text/html") == (b"<html></html>", 0)
    assert await _leases("store_check:agent:agent_a") == 1


async def test_a_browser_inspection_is_charged_before_it_goes_out(monkeypatch):
    import time

    from services.payment_orchestration import browser_cart as bridge

    proof = {"name": "Shade", "brand": "Brand", "unit": 1450, "control": "a" * 64, "variant": "123",
             "currency": "USD", "quantity": 1, "observed": int(time.time())}

    async def call(kind, payload):
        assert await _leases("store_check:host:" + HOST) == 1
        return proof

    monkeypatch.setattr(bridge, "strategy", lambda: "browserlink")
    monkeypatch.setattr(bridge, "_call", call)
    with _Scoped("agent_a"):
        result, observed = await bridge.inspect_product(HOST, "/products/one", "123")
    assert result[0] == "browserlink" and observed == proof["observed"]


# ── review follow-ups: what is and is not the store's verdict ────────────────────────────────────────────────────

async def test_an_items_signal_is_the_stores_only_on_a_second_distinct_item():
    from db import agenpaz_store_verdicts as verdicts
    from tests.store_check_fixtures import product_rows

    assert not await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight")  # no item
    assert await verdict_rows() == [] and await product_rows() == []
    for _ in range(3):
        assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight",
                                              product="/products/one#1")
    assert await verdict_rows() == [] and await verdicts.standing(HOST, "US") == verdicts.Standing()
    assert await verdicts.record_negative("www." + HOST, "US", "guest_cart_unavailable", source="checkout",
                                          product="/products/two#2")
    assert await verdict_rows() == [(HOST, "US", "negative", "checkout", "guest_cart_unavailable")]
    # Another market's item does not count toward this one.
    assert await verdicts.record_negative(HOST, "CA", "card_not_accepted", source="first_sight",
                                          product="/products/one#1")
    assert (await verdicts.standing(HOST, "CA")).negative is None


async def test_a_store_wide_reason_needs_no_second_item():
    from db import agenpaz_store_verdicts as verdicts

    assert await verdicts.record_negative(HOST, "US", "login_required", source="checkout", product="/x#1")
    assert (await verdicts.standing(HOST, "US")).negative == "login_required"


async def test_a_first_sight_negative_never_replaces_a_checkout_positive():
    from db import agenpaz_store_verdicts as verdicts

    assert await verdicts.record_positive(HOST, "US", source="checkout")
    assert await verdicts.record_negative(HOST, "US", "login_required", source="first_sight")
    assert await verdict_rows() == [(HOST, "US", "positive", "checkout", "checkout_completed")]
    assert await verdicts.record_negative(HOST, "US", "login_required", source="checkout")  # a checkout's own does
    assert await verdict_rows() == [(HOST, "US", "negative", "checkout", "login_required")]
    await database.execute("DELETE FROM agenpaz_store_verdicts")
    assert await verdicts.record_positive(HOST, "US", source="checkout")
    await _shift(86400 + 60)  # an expired checkout positive is as if absent: a first-sight negative writes
    assert await verdicts.record_negative(HOST, "US", "login_required", source="first_sight")
    assert await verdict_rows() == [(HOST, "US", "negative", "first_sight", "login_required")]


@pytest.mark.parametrize("location,gate", [("/account/login", True), ("https://shop.example/account/login?x=1", True),
                                           ("/customer/account/login/", True), ("/login", True),
                                           ("/cart", False), ("/pages/login-help", False),
                                           ("https://other.example/account/login", False)])
@pytest.mark.parametrize("cart_action", [True, False])
async def test_only_a_redirect_to_the_stores_sign_in_is_a_login_gate(location, gate, cart_action):
    from services.payment_orchestration import guest_cart

    async def handler(request):
        return _answer(302, Location=location)

    session = guest_cart._Session(httpx.MockTransport(handler), HOST)
    if gate:
        with pytest.raises(guest_cart.links.StoreSide) as raised:
            await session.read("/checkout", cart_action=cart_action)
        assert raised.value.reason == "login_required"
    elif cart_action:
        assert (await session.read("/cart/add", fields={"id": "1"}, cart_action=True))[0] == location
    else:
        with pytest.raises(ValueError) as plain:
            await session.read("/checkout")
        assert not isinstance(plain.value, guest_cart.links.StoreSide)


def _offer_page(offer, *, sku="123", url=f"https://{HOST}/item/new-shade"):
    import json

    product = {"@context": "https://schema.org", "@type": "Product", "sku": sku, "name": "New Shade",
               "brand": {"name": "Example"}, "offers": offer}
    return (f'<link rel="canonical" href="{url}"><script type="application/ld+json">{json.dumps(product)}</script>'
            ).encode(), url


def _offer(**changes):
    return dict({"@type": "Offer", "price": "14.50", "priceCurrency": "USD",
                 "availability": "https://schema.org/InStock",
                 "checkoutPageURLTemplate": f"https://{HOST}/checkout?items={{VARIANT_ID_1}}:{{Quantity_1}}"}, **changes)


@pytest.mark.parametrize("methods", [["VISA"], ["Credit Card"], "credit_card", ["http://schema.org/CreditCard"],
                                     [{"@type": "CreditCard"}], ["Cash", "Visa"], ["MasterCard"], ["Debit card"],
                                     ["gr:AmericanExpress"]])
def test_any_card_name_in_any_spelling_takes_a_card(methods):
    from services.payment_orchestration import storefront_links as links

    raw, url = _offer_page(_offer(acceptedPaymentMethod=methods))
    assert links._page_item(raw, url, "123")[0] == "structured"


@pytest.mark.parametrize("methods", [["PayPal"], ["Gift voucher"], [7], ["Cash", "Something new"], []])
def test_a_method_we_cannot_place_is_unsure_and_never_the_stores_verdict(methods):
    from services.payment_orchestration import storefront_links as links

    raw, url = _offer_page(_offer(acceptedPaymentMethod=methods))
    with pytest.raises(ValueError) as raised:
        links._page_item(raw, url, "123")
    assert not isinstance(raised.value, links.StoreSide)


@pytest.mark.parametrize("change", [{"availability": "https://schema.org/OutOfStock"}, {"sku": "999"}])
def test_the_card_list_speaks_only_for_the_matched_variant_in_stock(change):
    from services.payment_orchestration import storefront_links as links

    offer = _offer(acceptedPaymentMethod=["Cash"], **{k: v for k, v in change.items() if k != "sku"})
    raw, url = _offer_page(offer, sku=change.get("sku", "123"))
    with pytest.raises(ValueError) as raised:
        links._page_item(raw, url, "123")
    assert not isinstance(raised.value, links.StoreSide)
    raw, url = _offer_page(_offer(acceptedPaymentMethod=["Cash"]))
    with pytest.raises(links.StoreSide):
        links._page_item(raw, url, "123")


def test_a_confirm_card_for_another_merchant_is_never_our_stores_verdict():
    from types import SimpleNamespace

    from services.payment_orchestration import a2a_rail_worker as worker

    for change in ({"login_required": True}, {"guest_checkout": False}, {"card_available": False}):
        data = dict({"merchant": "other.example", "cardBrand": "visa", "cardLast4": "3478"}, **change)
        card = SimpleNamespace(component="checkout.confirm", data=data, action_ids=lambda: ["confirm"])
        assert worker._guest_card_store_reason(SimpleNamespace(cards=[card]), HOST) is None
        data["merchant"] = None
        assert worker._guest_card_store_reason(SimpleNamespace(cards=[card]), HOST) is None



async def test_a_completed_checkout_clears_the_item_signals_before_it():
    from db import agenpaz_store_verdicts as verdicts
    from tests.store_check_fixtures import product_rows

    one, two = verdicts.item_ref(HOST, "/item/one", "1"), verdicts.item_ref(HOST, "/item/two", "2")
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight", product=one)
    assert await verdicts.record_negative(HOST, "CA", "card_not_accepted", source="first_sight", product=one)
    assert await verdicts.record_positive(HOST, "US", source="checkout")
    assert await product_rows() == [(HOST, "CA", "card_not_accepted")]  # only this market's are cleared
    # The old item again, then a new one: one item after the checkout each time, never the store's negative...
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="checkout", product=one)
    assert (await verdicts.standing(HOST, "US")).negative is None
    assert await verdicts.record_positive(HOST, "US", source="checkout")
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="checkout", product=two)
    assert (await verdicts.standing(HOST, "US")).negative is None
    # ...until a second item after it.
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="checkout", product=one)
    assert (await verdicts.standing(HOST, "US")).negative == "card_not_accepted"


async def test_mixed_item_reasons_give_the_store_the_one_most_items_gave():
    from db import agenpaz_store_verdicts as verdicts

    refs = [verdicts.item_ref(HOST, f"/item/{n}", str(n)) for n in range(1, 4)]
    assert await verdicts.record_negative(HOST, "US", "guest_cart_unavailable", source="checkout", product=refs[0])
    assert await verdicts.record_negative(HOST, "US", "guest_cart_unavailable", source="checkout", product=refs[1])
    await _shift(60)  # the cart refusals are older
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight", product=refs[2])
    assert (await verdicts.standing(HOST, "US")).negative == "guest_cart_unavailable"


async def test_mixed_item_reasons_on_a_tie_give_the_latest():
    from db import agenpaz_store_verdicts as verdicts

    one, two = verdicts.item_ref(HOST, "/item/one", "1"), verdicts.item_ref(HOST, "/item/two", "2")
    assert await verdicts.record_negative(HOST, "US", "guest_cart_unavailable", source="checkout", product=one)
    await _shift(60)
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight", product=two)
    assert (await verdicts.standing(HOST, "US")).negative == "card_not_accepted"


def test_one_item_has_one_name_whoever_sees_it():
    from db import agenpaz_store_verdicts as verdicts

    name = verdicts.item_ref(HOST, "/products/lip-ink", "123")
    assert name == verdicts.item_ref("WWW." + HOST + ".", "/products/lip-ink/", " 123 ")
    assert name == verdicts.item_ref("www." + HOST, "lip-ink", "123")  # a Shopify handle is its /products/ page
    assert name != verdicts.item_ref(HOST, "/products/lip-ink", "124")
    assert verdicts.item_ref(HOST, "", "1") is None and verdicts.item_ref(HOST, "/x", None) is None



async def test_a_checkout_positive_that_was_not_written_clears_nothing(monkeypatch):
    from db import agenpaz_store_verdicts as verdicts
    from tests.store_check_fixtures import product_rows

    one = verdicts.item_ref(HOST, "/item/one", "1")
    assert await verdicts.record_negative(HOST, "US", "card_not_accepted", source="first_sight", product=one)

    async def lost(*args, **kwargs):
        return False

    monkeypatch.setattr(verdicts, "_write", lost)
    assert not await verdicts.record_positive(HOST, "US", source="checkout")
    assert await product_rows() == [(HOST, "US", "card_not_accepted")]


async def test_read_burst_is_bounded_across_callers_and_refills_one_at_a_time():
    for agent in ("a", "b", "c"):
        with _Scoped(agent, reading=True):
            budget.need_first_sight(HOST)
            await budget.spend("www." + HOST)
    with _Scoped("d", reading=True):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend(HOST)
        assert 590 <= refused.value.retry_after <= 600
        await _tick(601)
        await budget.spend(HOST)
    with _Scoped("e", reading=True):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)
    assert await _leases("store_check:first:" + HOST) is None


@pytest.mark.parametrize("cap", [budget.AGENT_FIRST_SIGHTS_PER_HOUR, budget.AGENT_PER_HOUR])
async def test_product_read_cannot_starve_its_agents_purchase(monkeypatch, cap):
    monkeypatch.setenv(cap, "1")
    with _Scoped("agent", reading=True):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
        budget.need_first_sight("other.example")
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend("other.example")
    with _Scoped("agent"):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
    for prefix in ("read_agent:", "read_agentfirst:", "agent:", "agentfirst:"):
        assert await _leases("store_check:" + prefix + "agent") == 1


async def test_browse_burst_preserves_web_and_worker_capacity():
    with _Scoped("a", reading=True):
        for _ in range(6):
            await budget.spend(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)
    with _Scoped("a"):
        with budget.catalog_comparison(), pytest.raises(budget.DiagnosticCapacity):
            await budget.spend("www." + HOST)
        for _ in range(2):
            await budget.spend(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)
    with _Scoped("worker", worker=True):
        for _ in range(4):
            await budget.spend(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)
    assert await _leases("store_check:ucp_agent:a") is None
    assert await _leases("store_check:host:" + HOST) == 12


async def test_probe_never_consumes_native_first_sight_or_agent_quota(monkeypatch):
    monkeypatch.setenv(budget.AGENT_PER_HOUR, "1")
    with _Scoped("a") as parent:
        budget.need_first_sight(HOST)
        with budget.catalog_comparison():
            await budget.spend(HOST)
            with pytest.raises(budget.DiagnosticCapacity):
                await budget.spend(HOST)
        assert budget.scope.get() is parent and not budget.took_first_sight(HOST)
        await budget.spend(HOST)
        assert budget.took_first_sight(HOST)
    for key in ("agent:a", "ucp_agent:a", "first:" + HOST, "agentfirst:a"):
        assert await _leases(budget.PREFIX + key) == 1


async def test_read_refund_does_not_credit_purchase_slot():
    with _Scoped("a"):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
    with _Scoped("a", reading=True):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
        await budget.refund_first_sight(HOST)
        for name in ("read_first:" + HOST, "read_agentfirst:a"):
            assert await _ahead(budget.PREFIX + name) <= 0.1
    for name in ("first:" + HOST, "agentfirst:a"):
        assert await _ahead(budget.PREFIX + name) > 100


async def test_one_web_slot_skips_diagnostic_and_keeps_worker_reserve(monkeypatch):
    monkeypatch.setenv(budget.HOST_PER_MINUTE, "5")
    with _Scoped("a"):
        with budget.catalog_comparison(), pytest.raises(budget.DiagnosticCapacity):
            await budget.spend(HOST)
    with _Scoped("a", reading=True):
        await budget.spend(HOST)
    with _Scoped("worker", worker=True):
        await budget.spend(HOST, 4)


async def test_sustained_browsing_shares_a_ceiling_with_comparisons():
    admitted = 0
    for second in range(60):
        with _Scoped("a", reading=True):
            try:
                await budget.spend(HOST)
                admitted += 1
            except budget.StoreCheckRateLimited:
                pass
        with _Scoped("a"), budget.catalog_comparison():
            try:
                await budget.spend(HOST)
                admitted += 1
            except budget.DiagnosticCapacity:
                pass
        await _tick()
    assert 11 <= admitted <= 12
    with _Scoped("a"):
        await budget.spend(HOST, 2)
    with _Scoped("worker", worker=True):
        await budget.spend(HOST, 4)


async def test_capacity_skip_never_masks_unreadable_storage(monkeypatch):
    from db import crawl_egress_pacer

    async def unavailable():
        raise RuntimeError("unavailable")

    with monkeypatch.context() as patch, _Scoped("agent"), budget.catalog_comparison():
        patch.setattr(crawl_egress_pacer, "ensure_table", unavailable)
        with pytest.raises(budget.StoreCheckRateLimited) as failure:
            await budget.spend(HOST)
        assert not isinstance(failure.value, budget.DiagnosticCapacity)


# ── the product-read first-sight dials ───────────────────────────────────────────────────────────────────────────


def _first_sight_charges():
    """The first-sight charge each lane would make for HOST: purchase, product read, catalog comparison."""
    with _Scoped("a"):
        purchase = budget._first_sight_charge(HOST)
        with budget.catalog_comparison():
            comparison = budget._first_sight_charge(HOST)
    with _Scoped("a", reading=True):
        read = budget._first_sight_charge(HOST)
    return purchase, read, comparison


@pytest.mark.parametrize("first_sight", [None, "60"])
def test_unset_read_dials_keep_three_then_one_per_first_sight_seconds(monkeypatch, first_sight):
    if first_sight:
        monkeypatch.setenv(budget.FIRST_SIGHT_SECONDS, first_sight)
    seconds = float(first_sight or 600)
    assert _first_sight_charges() == (
        budget._Charge("store_check:first:" + HOST, seconds, 0.0, seconds),
        budget._Charge("store_check:read_first:" + HOST, seconds, 2 * seconds, seconds),
        budget._Charge("store_check:ucp_first:" + HOST, seconds, 0.0, seconds))


async def test_unset_read_dials_follow_the_first_sight_dial_end_to_end(monkeypatch):
    monkeypatch.setenv(budget.FIRST_SIGHT_SECONDS, "60")
    for agent in ("a", "b", "c"):
        with _Scoped(agent, reading=True):
            budget.need_first_sight(HOST)
            await budget.spend(HOST)
    with _Scoped("d", reading=True):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend(HOST)
        assert 50 <= refused.value.retry_after <= 60
        await _tick(60)
        await budget.spend(HOST)


async def test_read_dials_give_twenty_back_to_back_then_one_per_five_seconds(monkeypatch):
    monkeypatch.setenv(budget.READ_FIRST_BURST, "20")
    monkeypatch.setenv(budget.READ_FIRST_SECONDS, "5")
    monkeypatch.setenv(budget.HOST_PER_MINUTE, "120")  # so only the first-sight bucket limits these reads
    for n in range(20):
        with _Scoped(f"a{n}", reading=True):
            budget.need_first_sight(HOST)
            await budget.spend(HOST)
            assert budget.took_first_sight(HOST)
    for n in range(3):
        with _Scoped(f"b{n}", reading=True):
            budget.need_first_sight(HOST)
            with pytest.raises(budget.StoreCheckRateLimited) as refused:
                await budget.spend(HOST)
            assert 4 <= refused.value.retry_after <= 5
            await _tick(5)
            await budget.spend(HOST)
            assert budget.took_first_sight(HOST)
    assert await _leases("store_check:read_first:" + HOST) == 23
    assert await _leases("store_check:first:" + HOST) is None


async def test_read_dials_leave_purchase_and_comparison_first_sight_unchanged(monkeypatch):
    unset = _first_sight_charges()
    monkeypatch.setenv(budget.READ_FIRST_BURST, "20")
    monkeypatch.setenv(budget.READ_FIRST_SECONDS, "5")
    purchase, read, comparison = _first_sight_charges()
    assert (purchase, comparison) == (unset[0], unset[2])
    assert read == budget._Charge("store_check:read_first:" + HOST, 5.0, 95.0, 5.0)
    with _Scoped("a"):
        budget.need_first_sight(HOST)
        await budget.spend(HOST)
    with _Scoped("b"):
        budget.need_first_sight(HOST)
        with pytest.raises(budget.StoreCheckRateLimited) as refused:
            await budget.spend(HOST)
        assert 590 <= refused.value.retry_after <= 600
    with _Scoped("c", reading=True):  # the reads' bucket is untouched by the purchase's
        budget.need_first_sight(HOST)
        await budget.spend(HOST)


@pytest.mark.parametrize("raw,value", [("0", 3), ("-3", 3), ("nan", 3), ("inf", 3), ("twenty", 3), ("", 3),
                                       ("1", 1), ("19.2", 20), ("100000", 120)])
def test_a_read_burst_typo_is_the_default(monkeypatch, raw, value):
    monkeypatch.setenv(budget.READ_FIRST_BURST, raw)
    assert budget.dial(budget.READ_FIRST_BURST) == value


@pytest.mark.parametrize("raw,value", [("0", 120), ("-3", 120), ("nan", 120), ("inf", 120), ("five", 120),
                                       ("", 120), ("0.4", 1), ("5", 5), ("100000", 86400)])
def test_a_read_seconds_typo_is_the_first_sight_dial(monkeypatch, raw, value):
    monkeypatch.setenv(budget.FIRST_SIGHT_SECONDS, "120")
    monkeypatch.setenv(budget.READ_FIRST_SECONDS, raw)
    assert budget.dial(budget.READ_FIRST_SECONDS) == value
