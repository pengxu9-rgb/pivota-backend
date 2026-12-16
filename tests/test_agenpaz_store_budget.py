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
                 budget.AGENT_PER_HOUR, "AGENPAZ_STORE_NEGATIVE_DAYS", "AGENPAZ_STORE_POSITIVE_HOURS"):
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
    def __init__(self, agent=None, worker=False):
        self.agent, self.worker = agent, worker

    def __enter__(self):
        self.token = budget.enter(self.agent, worker=self.worker)
        return budget.scope.get()

    def __exit__(self, *exc):
        budget.leave(self.token)


async def _leases(bucket):
    return await database.fetch_val("SELECT leases FROM crawl_egress_pacer WHERE bucket = :b", {"b": bucket})


async def _age(bucket, seconds):
    """Move a bucket's next free instant back by `seconds`, as the clock moving forward would."""
    await database.execute("UPDATE crawl_egress_pacer SET next_free_epoch = next_free_epoch - :s WHERE bucket = :b",
                           {"s": float(seconds), "b": bucket})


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
        assert 1 <= refused.value.retry_after <= 5
    # All or none: the agent's hour (charged before the host's minute) kept nothing of the refused take.
    assert await _leases("store_check:agent:agent_a") == 8
    with _Scoped("agent_a", worker=True):
        for _ in range(4):
            await budget.spend(HOST)
        with pytest.raises(budget.StoreCheckRateLimited):
            await budget.spend(HOST)
    assert await _leases("store_check:host:" + HOST) == 12
    await _age("store_check:host:" + HOST, 60)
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
    rows = await database.fetch_all("SELECT bucket FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
    assert [r[0] for r in rows] == ["store_check:host:" + HOST]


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
        budget.AGENT_PER_HOUR: 120}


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

    assert await verdicts.record_negative("www." + HOST, "US", "card_not_accepted", source="first_sight")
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


@pytest.mark.parametrize("status,store_side", [(403, True), (401, True), (405, True), (429, False), (503, False),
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


def test_a_sign_in_on_the_cart_page_is_the_stores_and_a_redirect_tag_is_not():
    from services.payment_orchestration import guest_cart

    with pytest.raises(guest_cart.links.StoreSide) as raised:
        guest_cart._CartPage(b'<form><input type="password" name="p"></form>')
    assert raised.value.reason == "login_required"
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
    offer["acceptedPaymentMethod"] = ["http://purl.org/goodrelations/v1#PayPal"]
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
    assert worker._guest_card_store_reason(setup) == reason
