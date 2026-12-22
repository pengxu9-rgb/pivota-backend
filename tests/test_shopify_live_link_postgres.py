"""Offline Storefront-backed purchase selection through the actual authenticated routes."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_agent_commerce_reap_routes_postgres import _db, _env, _no_network, client, app, AGENT
from shopify_live_link_cases import *
from shopify_live_link_cases import _answers, _buy_live, _market_response, _picture_of, _pictures
from db.database import IS_POSTGRES

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="separate real engine collector")


@pytest.fixture
def prepare_auth_app():
    return app


@pytest.fixture
def prepare_auth_agent():
    return AGENT


async def test_a_budget_write_cut_off_midway_leaves_the_purchase_its_connection(
        client, dynamic_shop, monkeypatch):
    """Another instance holds the store's budget row, so the picture's charge is cancelled by the budget's own limit,
    inside its open transaction, on the request's connection: the purchase that follows must still be written, whole,
    and the half-made charge must be gone."""
    import asyncpg

    from services.payment_orchestration import store_fetch_budget as budget

    d = dynamic_shop
    monkeypatch.setenv(live.ANY_ITEM, "1")
    monkeypatch.setenv(live.PRODUCT_IMAGE, "1")
    monkeypatch.setattr(budget, "TAKE_TIMEOUT_SECONDS", 0.5)
    _market_response(d.shop)
    _pictures(d.shop, {"url": HERO}, {"url": HERO})
    d.shop.pictures = _answers("main", "red")
    other = await asyncpg.connect(os.environ["DATABASE_URL"])
    take, waited = budget._take, []

    async def held(charges, db=None):
        if budget._lane() != "ucp_":
            return await take(charges, db)
        order = sorted(c.bucket for c in charges)
        shared = next(b for b in order if b.startswith("store_check:host:"))
        assert order.index(shared) > 0  # rows are charged before the one that blocks: the transaction has writes
        hold = other.transaction()
        await hold.start()
        assert await other.fetchval("SELECT 1 FROM crawl_egress_pacer WHERE bucket=$1 FOR UPDATE", shared) == 1
        try:
            return await take(charges, db)
        except BaseException as exc:
            waited.append((type(exc).__name__, order[0]))
            raise
        finally:
            await hold.rollback()

    monkeypatch.setattr(budget, "_take", held)
    try:
        pid = await _buy_live(client, d, "live-picture-held-budget")
        (cause, first), = waited
        assert cause == "CancelledError" and not d.shop.picture_calls
        assert await _picture_of(pid) is None
        # Seen by another connection: the purchase is committed, the cancelled charge is not.
        assert await other.fetchval("SELECT COUNT(*) FROM a2a_rail_purchases WHERE id=$1", pid) == 1
        assert await other.fetchval("SELECT COUNT(*) FROM a2a_shopify_link_evidence WHERE purchase_id=$1", pid) == 1
        assert await other.fetchval("SELECT COUNT(*) FROM crawl_egress_pacer WHERE bucket=$1", first) == 0
        assert await other.fetchval(
            "SELECT COUNT(*) FROM pg_stat_activity WHERE datname=current_database() AND state LIKE 'idle in%'") == 0
    finally:
        await other.close()
