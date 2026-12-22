"""The live product read keeps the store's own code on the server; the agent hears only that a code offer exists."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services import deal_code_capture as capture, deal_code_capture_writer as writer
from services.payment_orchestration import promotion_codes as codes, promotion_hints, promotion_preview as preview
from services.payment_orchestration import store_fetch_budget as budget, storefront_links
from tests.test_deal_code_capture_writer import db, rows  # noqa: F401 - the writer's own database fixture

HOST = "store.example.org"
URL = f"https://{HOST}/products/serum"
OFFER = json.loads((Path(__file__).parents[1] / "contracts/agenpaz-promotion-v1.schema.json").read_text()
                   )["definitions"]["offer"]


def conforms(promotion):
    """The shared contract's rules, which the gateway enforces by dropping the whole block."""
    assert set(promotion) == {"status", "checkout_verified", "currency", "offers"}
    assert 1 <= len(promotion["offers"]) <= 8
    for offer in promotion["offers"]:
        assert set(offer) <= set(OFFER["properties"]) and offer["kind"] in OFFER["properties"]["kind"]["enum"]
        assert ("boundary" in offer) == ("threshold_minor" in offer)
        limits = offer.get("restrictions", ["code"])
        assert limits and len(set(limits)) == len(limits)
        assert set(limits) <= set(OFFER["properties"]["restrictions"]["items"]["enum"])


def bar(text, currency="USD"):
    head = f'<head><meta property="og:price:currency" content="{currency}"></head>' if currency else ""
    return f'{head}<body><div class="announcement-bar"><p>{text}</p></div><h1>Serum</h1></body>'.encode()


# The storefront reader does not understand this line (a greeting it cannot place), the crawl reads its code.
NEW_CUSTOMER = bar("Welcome to the family! Use code HELLO15 for 15% off your first order over $50")
HINT = {"kind": "coupon", "restrictions": ["code", "first_order", "exclusions"]}


@pytest.fixture(autouse=True)
async def scope(monkeypatch):
    monkeypatch.setenv(preview.FLAG, "1")
    monkeypatch.setenv(codes.FLAG, "1")
    monkeypatch.setattr(storefront_links, "_read", AsyncMock(return_value=(b"", 1)))
    for state in (codes._seen, codes._new_rows, codes._pending):
        state.clear()
    token = budget.enter("agent_a")
    try:
        yield
        await settle()
    finally:
        budget.leave(token)


async def settle():
    await asyncio.gather(*list(codes._pending))


async def observe(body, *, market="US", currency="USD", cached=False):
    with preview.preview(URL):
        preview.remember(URL, body, cached=cached)
        result = await preview.enrich(HOST, market, currency, "123")
    if result:
        conforms(result["promotion"])
    await settle()
    return result


@pytest.mark.asyncio
async def test_the_code_is_kept_and_the_agent_hears_only_that_one_exists(db, caplog):
    caplog.set_level(logging.INFO)
    result = await observe(NEW_CUSTOMER)
    assert result["promotion"]["offers"] == [
        HINT]
    assert "HELLO15" not in json.dumps(result) and "HELLO15" not in caplog.text
    (row,) = await rows(db)
    assert row["deal_id"].startswith("dlc_live_")
    assert (row["seller_id"], row["market"], row["code"], row["kind"], float(row["value"])) == (
        HOST, "US", "HELLO15", "percent", 15.0)
    assert row["source"] == "merchant_published" and row["source_url"] == URL
    assert row["new_customer_only"] and not row["eligibility_known"]


@pytest.mark.asyncio
async def test_flag_off_changes_neither_the_answer_nor_the_table(db, monkeypatch):
    monkeypatch.delenv(codes.FLAG)
    monkeypatch.setattr(codes, "read", lambda *args: pytest.fail("the page was read for codes"))
    assert await observe(NEW_CUSTOMER) == {}
    assert await rows(db) == []


@pytest.mark.asyncio
async def test_an_offer_that_already_says_code_is_not_repeated_but_its_code_is_kept(db):
    result = await observe(bar("20% off with code SAVE20"))
    assert result["promotion"]["offers"] == [{"kind": "percent_off", "percent_bps": 2000, "restrictions": ["code"]}]
    assert [r["code"] for r in await rows(db)] == ["SAVE20"]


OFFER_LINE = "Use code HELLO15 for 15% off your first order"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    OFFER_LINE + ". Ends Friday", "Expired: use code HELLO15 for 15% off your first order", OFFER_LINE + " in Canada",
    "In-store only: use code HELLO15 for 15% off your first order", "Sold out: " + OFFER_LINE,
    OFFER_LINE + "</p><p>Valid until 12/20", "Welcome! " + OFFER_LINE + "</p><p>Free shipping</p><p>Ends 11/28",
    OFFER_LINE + " 11/25 - 11/29", OFFER_LINE + " December 1", "Our sale is over. " + OFFER_LINE,
    "EU customers: " + OFFER_LINE, "Canadian shoppers " + OFFER_LINE, "Shipping to Germany! " + OFFER_LINE,
    "At our boutique " + OFFER_LINE, OFFER_LINE + ", show this at the register", "Wholesale accounts: " + OFFER_LINE,
    "Welcome! " + OFFER_LINE + " with PayPal", "Subscribe: " + OFFER_LINE, OFFER_LINE + " on 3 items", OFFER_LINE + " été",
    "🇨🇦 " + OFFER_LINE + " now", "Promo over! " + OFFER_LINE, OFFER_LINE + " today", "For Plus customers: " + OFFER_LINE,
    *["Welcome! " + OFFER_LINE + "</p><p>" + beside for beside in (
        "For our Canadian shoppers", "Shipping to the UK?", "EU customers", "VIP members", "Student discount",
        "Refer a friend and they get", "Subscribe & save", "At our New York boutique", "This offer has closed",
        "Last chance: 24 hours left", "Expiration: 28th", "2025-11-24 - 2025-11-28",
        "Free returns</p><p>Free shipping</p><p>Enjoy</p><p>Ends 11/28")],
])
async def test_a_dated_limited_or_unread_line_is_kept_for_later_but_not_announced(db, text):
    assert await observe(bar(text)) == {}
    assert [r["code"] for r in await rows(db)] == ["HELLO15"]


@pytest.mark.parametrize("before,after", [
    (["This promotion has ended", "Hello"], []), ([], ["EU customers"]), ([], ["VIP members"]),
    (["For our Canadian shoppers"], []), ([], ["Hello", "Ends 11/28"]), ([], ["Valid until Friday"]),
])
def test_a_line_outside_the_bar_can_take_the_offer_back(before, after):
    assert codes._hint({"HELLO15"}, [*before, OFFER_LINE, *after], [OFFER_LINE], "USD") is None
    assert codes._hint({"HELLO15"}, ["Hello", OFFER_LINE, "Free shipping over $50"], [OFFER_LINE], "USD") == HINT


@pytest.mark.parametrize("text", [
    "Welcome! Use code BIG100 for $100 off orders over $1,000", "Enjoy 15% off your entire order. Enter code HELLO15",
    "Get an extra 10% off sitewide with code EXTRA10 at checkout</p><p>Free shipping on orders over $50",
])
def test_a_plain_offer_is_announced_without_any_amount(text):
    _, lines = promotion_hints.read_page(bar(text), "USD", "US")
    assert codes.read(bar(text), lines, "USD").offer == {"kind": "coupon", "restrictions": ["code", "exclusions"]}


@pytest.mark.parametrize("text", [
    "Enter code AB1234 from your box to verify authenticity", "Enter code TRK2024 to track your parcel",
    "Enter code WIN2024 to join our giveaway", "Use code HELLO15 at checkout",
])
def test_a_code_with_no_stated_discount_is_neither_kept_nor_announced(text):
    _, lines = promotion_hints.read_page(bar(text), "USD", "US")
    assert codes.read(bar(text), lines, "USD") == codes.PageCodes()


@pytest.mark.asyncio
async def test_a_hidden_offer_is_not_announced_through_another_mention_of_its_token(db):
    page = bar("Use code SPRING24 for 24% off").replace(b"<p>", b"<p hidden>")
    assert await observe(page.replace(b"<h1>", b"<p>Shop the SPRING24 collection</p><h1>")) == {}


@pytest.mark.asyncio
async def test_a_hidden_slide_is_not_announced(db):
    page = NEW_CUSTOMER.replace(b"<p>", b"<p hidden>")
    assert await observe(page) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["USE CODE THROUGH MIDNIGHT", "Enter code 48HRS at the door", "code SAVE20 15% off"])
async def test_text_the_crawl_would_not_store_is_neither_kept_nor_announced(db, text):
    captured = capture.capture_codes(bar(text).decode())
    assert captured, "the crawl sees a token here; the storage rules refuse it"
    assert codes.read(bar(text), [text], "USD") == codes.PageCodes()


@pytest.mark.asyncio
async def test_a_stale_page_keeps_nothing(db):
    assert await observe(NEW_CUSTOMER, cached=True) == {}
    assert await rows(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("market,asked,page_says,stored", [
    ("US", "USD", "USD", "US"), ("SG", "SGD", "SGD", "SG"), ("SG", "SGD", "USD", None), ("US", "USD", "CAD", None),
    ("US", "USD", None, None), ("CA", "CAD", "CAD", None),
])
async def test_only_the_pages_own_currency_proves_the_market(db, market, asked, page_says, stored):
    result = await observe(bar("Welcome to the family! " + OFFER_LINE, page_says), market=market, currency=asked)
    if page_says in (None, asked):
        assert result["promotion"]["offers"] == [HINT]
    else:
        assert result == {}, "the page itself says these are another market's prices"
    assert [r["market"] for r in await rows(db)] == ([stored] if stored else [])


def test_the_pages_currency_statements_must_agree():
    assert codes._page_currency('<script>Shopify.currency = {"active":"SGD","rate":"1.0"}; {"priceCurrency": "SGD"}') == "SGD"
    assert codes._page_currency('Shopify.currency = {"active":"SGD"} "priceCurrency":"USD"') == ""
    assert codes._page_currency("<p>$5</p>") is None
    assert codes._page_currency('<meta content="usd" property="product:price:currency">') == "USD"


@pytest.mark.parametrize("html,currency", [
    ('<meta itemprop="priceCurrency" content="USD" />', "USD"), ("<meta itemprop='priceCurrency' content='AUD' />", "AUD"),
    ('<meta content="usd" itemprop="priceCurrency">', "USD"), ("<meta itemprop=priceCurrency content=USD>", "USD"),
    ('<span itemprop="priceCurrency">USD</span>', "USD"), ('<span itemprop="priceCurrency" content="SGD">S$</span>', "SGD"),
    ('<META\nITEMPROP="priceCurrency"\nCONTENT="USD">', "USD"), ("<meta property='og:price:currency' content='USD'>", "USD"),
    # stated, but not readable or not in agreement: no evidence, and no claim to an agent either
    ('<span itemprop="priceCurrency">$</span>', ""), ('<meta itemprop="priceCurrency" content="">', ""),
    ('<meta itemprop="priceCurrency" content="USD"><meta itemprop="priceCurrency" content="CAD">', ""),
    ('<meta itemprop="priceCurrency" content="USD"><script>{"priceCurrency":"CAD"}</script>', ""),
    # not a statement at all
    ('<p>itemprop="priceCurrency" content="USD"</p>', None),
    ('<p>itemprop="priceCurrency" content="USD"> is what to write', None),
    ('<meta itemprop="price" content="USD">', None),
    ('<meta itemprop="priceCurrency"' + " " * 400 + 'content="USD">', None),
    ('<a data-name="og:price:currency" content="USD">', None), ('<meta itemprop="priceCurrency" <b content="USD">', None),
])
def test_the_page_may_state_its_currency_in_microdata(html, currency):
    assert codes._page_currency(html) == currency


@pytest.mark.asyncio
async def test_a_microdata_page_keeps_its_code(db):
    page = bar(OFFER_LINE, None).replace(b"<h1>", b'<meta itemprop="priceCurrency" content="USD"><h1>')
    await observe(page)
    assert [(r["code"], r["market"]) for r in await rows(db)] == [("HELLO15", "US")]


@pytest.mark.asyncio
async def test_an_opted_out_store_is_never_written(db):
    from db.deal_lane import deal_lane_optout

    await db.execute(deal_lane_optout.insert().values(
        seller_id=HOST, requested_at=datetime.now(timezone.utc), recorded_by="test"))
    capture.reset_stats()
    await observe(NEW_CUSTOMER)
    assert await rows(db) == []
    assert capture.stats()["writes"] == {"skipped_optout": 1}


@pytest.mark.asyncio
async def test_a_failed_write_is_tried_again_on_the_next_read(db, monkeypatch):
    healthy = writer._opted_out
    monkeypatch.setattr(writer, "_opted_out", AsyncMock(side_effect=RuntimeError))
    await observe(NEW_CUSTOMER)
    assert await rows(db) == []
    monkeypatch.setattr(writer, "_opted_out", healthy)
    await observe(NEW_CUSTOMER)
    assert len(await rows(db)) == 1


@pytest.mark.asyncio
async def test_failed_inserts_give_their_slots_back_and_a_capped_code_is_not_forgotten(db, monkeypatch):
    monkeypatch.setattr(codes, "MAX_NEW_ROWS_PER_HOST_PER_HOUR", 1)
    monkeypatch.setattr(writer.uuid, "uuid4", lambda: 1 / 0)
    for _ in range(3):
        await observe(NEW_CUSTOMER)
    assert not codes._new_rows and not codes._seen
    monkeypatch.undo()
    monkeypatch.setenv(preview.FLAG, "1")
    monkeypatch.setenv(codes.FLAG, "1")
    monkeypatch.setattr(codes, "MAX_NEW_ROWS_PER_HOST_PER_HOUR", 0)
    await observe(NEW_CUSTOMER)
    assert await rows(db) == [] and not codes._seen
    monkeypatch.setattr(codes, "MAX_NEW_ROWS_PER_HOST_PER_HOUR", 1)
    await observe(NEW_CUSTOMER)
    assert len(await rows(db)) == 1


@pytest.mark.asyncio
async def test_one_failing_code_neither_frees_nor_forgets_the_others(db, monkeypatch):
    page = bar("</p><p>".join(f"Use code SAVE{n} for {n}% off" for n in (10, 15, 20)))
    real = writer.row_values

    def fails_for_one(captured, **kwargs):
        values = real(captured, **kwargs)
        return {**values, "kind": "not a kind"} if captured.code == "SAVE15" else values  # the table refuses it
    monkeypatch.setattr(writer, "row_values", fails_for_one)
    for _ in range(2):
        await observe(page)
        assert sorted(r["code"] for r in await rows(db)) == ["SAVE10", "SAVE20"]
        assert len(codes._new_rows) == 2, "each stored row keeps its slot; the failed one gives its slot back"
        assert sorted(key[2] for key in codes._seen) == ["SAVE10", "SAVE20"]


@pytest.mark.asyncio
async def test_a_cap_forgets_only_the_codes_it_refused(db, monkeypatch):
    monkeypatch.setattr(codes, "MAX_NEW_ROWS_PER_HOST_PER_HOUR", 2)
    await observe(bar("</p><p>".join(f"Use code SAVE{n} for {n}% off" for n in (10, 15, 20))))
    assert len(await rows(db)) == len(codes._new_rows) == 2
    assert {key[2] for key in codes._seen} == {r["code"] for r in await rows(db)}


@pytest.mark.asyncio
async def test_a_write_that_times_out_is_tried_again(db, monkeypatch):
    healthy = writer._opted_out

    async def stuck(seller):
        await asyncio.sleep(30)
    monkeypatch.setattr(codes, "WRITE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(writer, "_opted_out", stuck)
    await observe(NEW_CUSTOMER)
    assert await rows(db) == [] and not codes._seen
    monkeypatch.setattr(codes, "WRITE_TIMEOUT_SECONDS", 30)
    monkeypatch.setattr(writer, "_opted_out", healthy)
    await observe(NEW_CUSTOMER)
    assert len(await rows(db)) == 1


@pytest.mark.asyncio
async def test_live_rows_never_crowd_crawled_rows_out_of_the_verifier(db, monkeypatch):
    from services import deal_code_verifier as verifier

    page = codes.read(NEW_CUSTOMER, [], "USD")
    await writer.record(page.codes, url="https://crawled.example/p", final_url="https://crawled.example/p",
                        market="US", page_currency="USD")
    await observe(NEW_CUSTOMER)
    both = await verifier._candidates(datetime.now(timezone.utc))
    assert [c.seller for c in both] == ["crawled.example", HOST], "the live row is newer, and still goes last"
    monkeypatch.setattr(verifier, "MAX_CANDIDATES", 1)
    assert [c.seller for c in await verifier._candidates(datetime.now(timezone.utc))] == ["crawled.example"]


@pytest.mark.asyncio
async def test_retention_deletes_a_live_row_like_a_crawled_one(db):
    from db.deal_lane import deal_code_refusals, observed_store_offers as offers
    from db.database import engine, metadata
    from services import deal_code_retention

    metadata.create_all(engine, tables=[deal_code_refusals])
    await observe(NEW_CUSTOMER)
    old = datetime.now(timezone.utc) - timedelta(days=15)
    await db.execute(offers.update().values(observed_at=old, created_at=old, updated_at=old))
    await deal_code_retention.run()
    assert await rows(db) == []


@pytest.mark.asyncio
async def test_a_page_read_again_within_the_hour_writes_once(monkeypatch):
    record = AsyncMock(return_value=True)
    monkeypatch.setattr(writer, "record", record)
    await observe(NEW_CUSTOMER)
    await observe(NEW_CUSTOMER)
    assert record.await_count == 1
    for key in codes._seen:
        codes._seen[key] -= codes.RESEEN_SECONDS
    await observe(NEW_CUSTOMER)
    assert record.await_count == 2


@pytest.mark.asyncio
async def test_the_answer_never_waits_for_the_write_and_a_full_queue_drops_it(monkeypatch):
    gate = asyncio.Event()

    async def slow(*args, **kwargs):
        assert budget.scope.get() is None, "the write carries none of the request's context"
        await gate.wait()
        return True

    record = AsyncMock(side_effect=slow)
    monkeypatch.setattr(writer, "record", record)
    for n in range(codes.MAX_PENDING + 2):
        with preview.preview(URL):
            preview.remember(URL, NEW_CUSTOMER.replace(b"HELLO15", b"HELLO%d" % (20 + n)))
            assert await asyncio.wait_for(preview.enrich(HOST, "US", "USD", "123"), 2)
    await asyncio.sleep(0)
    assert record.await_count == codes.MAX_PENDING
    gate.set()
    await settle()
    assert not codes._pending


@pytest.mark.asyncio
async def test_a_failed_or_slow_code_reading_leaves_the_offers_already_read(monkeypatch):
    shipping = [{"kind": "free_shipping", "threshold_minor": 5900, "boundary": "exclusive"}]

    def broken(*args):
        raise ValueError
    monkeypatch.setattr(codes, "read", broken)
    assert (await observe(b"<p>Free shipping over $59</p>"))["promotion"]["offers"] == shipping


@pytest.mark.asyncio
async def test_reading_codes_never_blocks_the_loop_or_outlives_the_allowance(monkeypatch):
    """The whole second reading runs in a thread, under the time left."""
    release, reader = threading.Event(), []

    def slow(*args):
        reader.append(threading.current_thread())
        release.wait(30)
        return codes.PageCodes(offer=HINT)
    monkeypatch.setattr(codes, "read", slow)
    try:
        offers = [{"kind": "quantity", "minimum_quantity": 2}]
        assert await preview._with_codes(offers, [], b"", URL, "USD", "US", 0.05) == offers
        assert reader[0] is not threading.main_thread()
    finally:
        release.set()


def test_a_hostile_page_costs_a_bounded_number_of_line_readings(monkeypatch):
    names = " ".join(f"code SAVE{n}" for n in range(10, 30))
    lines = [f"Use {names} for 15% off ends"] * 1490
    calls = []
    real = capture.codes_in_region
    monkeypatch.setattr(capture, "codes_in_region", lambda text: calls.append(1) or real(text))
    assert codes._hint({f"SAVE{n}" for n in range(10, 30)}, lines, [], "USD") is None
    assert len(calls) == codes.MAX_HINT_LINES
    checked = []
    plain = codes._plain
    monkeypatch.setattr(codes, "_plain", lambda text, *rest: checked.append(1) or plain(text, *rest))
    regions = [OFFER_LINE] * 126 + [OFFER_LINE + " in Canada"]
    assert codes._hint({"HELLO15"}, [OFFER_LINE] * 30, regions, "USD") is None
    assert len(checked) <= len(regions) + codes.MAX_HINT_LINES
    assert codes.read("<" * 20001 + NEW_CUSTOMER.decode(), [], "USD") == codes.PageCodes()


@pytest.mark.asyncio
async def test_new_rows_have_their_own_budget_not_the_refresh_runs(db, monkeypatch):
    monkeypatch.setattr(codes, "MAX_NEW_ROWS_PER_HOST_PER_HOUR", 1)
    await observe(NEW_CUSTOMER)
    await observe(NEW_CUSTOMER.replace(b"HELLO15", b"HELLO25"))
    assert [r["code"] for r in await rows(db)] == ["HELLO15"]
    assert capture._WRITE_HOSTS == {}
    codes._new_rows[0] = (codes._new_rows[0][0] - 3601, HOST)
    await observe(NEW_CUSTOMER.replace(b"HELLO15", b"HELLO35"))
    assert len(await rows(db)) == 2


@pytest.mark.asyncio
async def test_a_prefix_retention_would_not_see_is_refused(db):
    found = codes.read(NEW_CUSTOMER, [], "USD").codes
    assert not await writer.record(found, url=URL, final_url=URL, market="US", page_currency="USD",
                                   deal_id_prefix="live_")
    assert await rows(db) == []


def test_the_line_must_show_exactly_one_code_and_it_must_come_from_a_promo_region():
    assert codes._hint({"HELLO15"}, [OFFER_LINE], [OFFER_LINE], "USD") == HINT
    assert codes._hint({"OTHER15"}, [OFFER_LINE], [OFFER_LINE], "USD") is None
    # Plain in the (hidden) bar, but the visible line carries a condition.
    assert codes._hint({"HELLO15"}, ["At our boutique " + OFFER_LINE], [OFFER_LINE], "USD") is None
    both = "Use code SAVE10 for 10% off, use code SAVE15 for 15% off"
    assert codes._hint({"SAVE10", "SAVE15"}, [both], [both], "USD") is None


@pytest.mark.parametrize("text", ["Welcome! Use code UK10 for £10 off orders over £50", "Get €10 off your order with code EUR10"])
def test_an_amount_in_another_currency_is_not_announced(text):
    code = "UK10" if "UK10" in text else "EUR10"
    assert codes._hint({code}, [text], [text], "USD") is None
    assert codes._hint({code}, [text], [text], "GBP" if code == "UK10" else "EUR")


def test_at_most_eight_offers_and_the_code_only_when_none_says_so():
    full = [{"kind": "quantity", "minimum_quantity": n + 2} for n in range(8)]
    assert codes.with_code_offer(full, HINT) == full
    assert codes.with_code_offer(full[:7], HINT) == full[:7] + [HINT]
    assert codes.with_code_offer([{"kind": "coupon"}], HINT) == [{"kind": "coupon"}]
    assert codes.with_code_offer([], None) == []
