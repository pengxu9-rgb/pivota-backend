"""The product-link lane's market gate follows the A2A rail's markets (`A2A_RAIL_MARKETS`), each in its own
registry currency only (routes/agent_commerce_purchases._link_market_enabled)."""
import pytest

import routes.agent_commerce_purchases as unified


@pytest.mark.parametrize("markets, market, currency, taken", [
    (None, "US", "USD", True),            # unset: the US only, as before
    (None, "CA", "CAD", False),
    ("US", "CA", "CAD", False),           # CA not switched on: dark
    ("US,CA", "CA", "CAD", True),         # CA on: CA in CAD
    ("US,CA", "CA", "USD", False),        # never CA in USD
    ("US,CA", "US", "USD", True),
    ("US,CA", "US", "CAD", False),
    ("CA", "US", "USD", False),           # the US switched off
    ("CA", "CA", "CAD", True),
    ("US,CA", "CA", None, False),
    ("US,CA", "CA", "cad", False),        # the exact ISO code only
    ("US,CA,GB", "GB", "GBP", False),     # not an A2A market
    ("US,CA", "", "USD", False),
])
def test_the_link_lane_takes_the_enabled_markets_in_their_own_currency(monkeypatch, markets, market, currency, taken):
    if markets is None:
        monkeypatch.delenv("A2A_RAIL_MARKETS", raising=False)
    else:
        monkeypatch.setenv("A2A_RAIL_MARKETS", markets)
    assert unified._link_market_enabled(market, currency) is taken


def test_each_market_the_rail_can_take_is_taken_in_its_registry_currency_only(monkeypatch):
    from services.payment_orchestration import a2a_markets

    monkeypatch.setenv("A2A_RAIL_MARKETS", ",".join(a2a_markets.MARKETS))
    for market in a2a_markets.MARKETS:
        own = a2a_markets.currency_for(market)
        assert unified._link_market_enabled(market, own) is True, market
        for other in {a2a_markets.currency_for(m) for m in a2a_markets.MARKETS} - {own}:
            assert unified._link_market_enabled(market, other) is False, (market, other)
