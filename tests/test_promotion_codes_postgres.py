"""A live agent read keeps the store's code on real Postgres: the insert, the `dlc_live_` prefix under retention's
LIKE, and a later crawl sighting that refreshes the same row. The rules themselves: tests/test_promotion_codes.py."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from services import deal_code_capture, deal_code_capture_writer as writer, deal_code_retention, deal_code_verifier
from services.payment_orchestration import promotion_codes as codes
from tests.test_deal_code_retention_postgres import _IS_PG, db  # noqa: F401 - the throwaway-database fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")]
URL = "https://store.example.org/products/serum"
PAGE = b'<meta property="og:price:currency" content="USD"><body><div class="announcement-bar">Use code HELLO15 for 15% off your first order</div></body>'


async def test_a_live_row_is_inserted_refreshed_by_the_crawl_and_expired_by_retention(db, monkeypatch):  # noqa: F811
    from db.deal_lane import observed_store_offers as offers

    for state in (codes._seen, codes._new_rows, codes._pending):
        state.clear()
    page = codes.read(PAGE, [], "USD")
    found = page.codes
    codes.keep(page, url=URL, market="US")
    await asyncio.gather(*list(codes._pending))
    row = await db.fetch_one(offers.select())
    assert row["deal_id"].startswith("dlc_live_") and row["code"] == "HELLO15" and row["new_customer_only"]

    await writer.record(found, url="https://crawled.example/p", final_url="https://crawled.example/p", market="US",
                        page_currency="USD")
    await db.execute(offers.update().where(offers.c.seller_id == "crawled.example").values(
        observed_at=datetime.now(timezone.utc) - timedelta(days=1)))
    candidates = await deal_code_verifier._candidates(datetime.now(timezone.utc))
    assert {c.seller for c in candidates} == {"crawled.example", "store.example.org"}
    monkeypatch.setattr(deal_code_verifier, "MAX_CANDIDATES", 1)
    candidates = await deal_code_verifier._candidates(datetime.now(timezone.utc))
    assert [c.seller for c in candidates] == ["crawled.example"], "crawled rows come first on this dialect too"
    await db.execute(offers.delete().where(offers.c.seller_id == "crawled.example"))

    old = datetime.now(timezone.utc) - timedelta(days=13)
    await db.execute(offers.update().values(observed_at=old))
    await writer.record(found, url=URL, final_url=URL, market="US", page_currency="USD")
    again = await db.fetch_all(offers.select())
    assert [r["deal_id"] for r in again] == [row["deal_id"]] and again[0]["observed_at"] > old
    assert deal_code_capture.stats()["writes"]["updated"] == 1

    await db.execute(offers.update().values(observed_at=old - timedelta(days=2)))
    await deal_code_retention.run()
    assert await db.fetch_all(offers.select()) == []
