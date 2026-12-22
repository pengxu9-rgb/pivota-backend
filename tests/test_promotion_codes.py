"""The live product read keeps the store's own code on the server; the agent hears only that a code offer exists."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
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


def bar(text):
    return f'<body><div class="announcement-bar"><p>{text}</p></div><h1>Serum</h1></body>'.encode()


# The storefront reader does not understand this line (a greeting it cannot place), the crawl reads its code.
NEW_CUSTOMER = bar("Welcome to the family! Use code HELLO15 for 15% off your first order over $50")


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
        {"kind": "coupon", "threshold_minor": 5000, "boundary": "unknown",
         "restrictions": ["code", "first_order", "exclusions"]}]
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
    monkeypatch.setattr(codes, "read", lambda raw: pytest.fail("the page was read for codes"))
    assert await observe(NEW_CUSTOMER) == {}
    assert await rows(db) == []


@pytest.mark.asyncio
async def test_an_offer_that_already_says_code_is_not_repeated_but_its_code_is_kept(db):
    result = await observe(bar("20% off with code SAVE20"))
    assert result["promotion"]["offers"] == [{"kind": "percent_off", "percent_bps": 2000, "restrictions": ["code"]}]
    assert [r["code"] for r in await rows(db)] == ["SAVE20"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Use code HELLO15 for 15% off your first order. Ends Friday", "Expired: use code HELLO15 for 15% off your first order",
    "Sold out: use code HELLO15 for 15% off your first order",
    "Use code HELLO15 for 15% off your first order in Canada", "In-store only: use code HELLO15 for 15% off your first order",
    "Use code HELLO15 for 15% off your first order</p><p>Valid until 12/20",
])
async def test_a_dated_or_misplaced_code_is_kept_for_later_but_not_announced(db, text):
    assert await observe(bar(text)) == {}
    assert [r["code"] for r in await rows(db)] == ["HELLO15"]


@pytest.mark.asyncio
async def test_a_hidden_slide_is_not_announced(db):
    page = NEW_CUSTOMER.replace(b"<p>", b"<p hidden>")
    assert await observe(page) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["USE CODE THROUGH MIDNIGHT", "Enter code 48HRS at the door", "code SAVE20 15% off"])
async def test_text_the_crawl_would_not_store_is_neither_kept_nor_announced(db, text):
    captured = capture.capture_codes(bar(text).decode())
    assert captured, "the crawl sees a token here; the storage rules refuse it"
    assert codes.read(bar(text)) == []


@pytest.mark.asyncio
async def test_a_stale_page_keeps_nothing(db):
    assert await observe(NEW_CUSTOMER, cached=True) == {}
    assert await rows(db) == []


@pytest.mark.asyncio
async def test_a_market_the_currency_does_not_prove_keeps_nothing(db):
    result = await observe(NEW_CUSTOMER, market="CA", currency="CAD")
    assert result["promotion"]["offers"] == [{"kind": "coupon", "restrictions": ["code", "first_order", "exclusions"]}]
    assert await rows(db) == []


@pytest.mark.asyncio
async def test_an_opted_out_store_is_never_written(db):
    from db.deal_lane import deal_lane_optout

    await db.execute(deal_lane_optout.insert().values(
        seller_id=HOST, requested_at=datetime.now(timezone.utc), recorded_by="test"))
    capture.reset_stats()
    await observe(NEW_CUSTOMER)
    assert await rows(db) == []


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
    record = AsyncMock()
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

    def broken(raw):
        raise ValueError
    monkeypatch.setattr(codes, "read", broken)
    assert (await observe(b"<p>Free shipping over $59</p>"))["promotion"]["offers"] == shipping

    import time
    monkeypatch.setattr(codes, "read", lambda raw: time.sleep(1.6) or [])
    started = time.monotonic()
    assert (await observe(b"<p>Free shipping over $59</p>"))["promotion"]["offers"] == shipping
    assert time.monotonic() - started < 1.5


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
    (captured,) = codes.read(NEW_CUSTOMER)
    await writer.record([captured], url=URL, final_url=URL, market="US", page_currency="USD", deal_id_prefix="live_")
    assert await rows(db) == []


def test_at_most_eight_offers_and_the_code_only_when_none_says_so():
    page = NEW_CUSTOMER
    _, lines = promotion_hints.read_page(page, "USD", "US")
    found = codes.read(page)
    full = [{"kind": "quantity", "minimum_quantity": n + 2} for n in range(8)]
    assert codes.with_code_offer(full, found, lines, currency="USD", market="US") == full
    assert len(codes.with_code_offer(full[:7], found, lines, currency="USD", market="US")) == 8
