"""No guest cart. One already-authorized inspection may include closed-format banner hints."""
import time
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import browser_cart as bridge, product_read, promotion_preview as preview
from services.payment_orchestration import store_fetch_budget as budget


HOST = "store.example.org"
PATH = "/shop/serum"
URL = f"https://{HOST}{PATH}"
RAW = b'<script src="/app.js"></script>'
FLAG = "AGENPAZ_BROWSER_PROMOTION_HINTS_ENABLED"
HINTS = [{"kind": "free_shipping", "threshold_minor": 5900, "boundary": "inclusive"},
         {"kind": "quantity", "minimum_quantity": 4, "percent_bps": 1000},
         {"kind": "gift", "restrictions": ["noncash"]}]


def proof(**extra):
    return dict(name="Serum", brand="Example", variant="123", quantity=1, unit=1450, control="a" * 64,
                currency="USD", observed=int(time.time()), **extra)


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setenv(preview.FLAG, "1")
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    monkeypatch.setenv("AGENPAZ_BROWSER_INSPECT_KEY", "x" * 48)
    monkeypatch.delenv("AGENPAZ_BROWSER_OPEN_KEY", raising=False)
    monkeypatch.setattr(budget, "spend", AsyncMock())
    monkeypatch.setattr(bridge, "_call", AsyncMock(return_value=proof()))
    token = budget.enter("agent_a")
    try:
        with preview.preview(URL):
            preview.remember(URL, RAW)
            yield bridge._call
    finally:
        budget.leave(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [True, False])
async def test_read_and_prepare_share_one_inspection_with_unchanged_item_and_no_cart(browser, read_only):
    if read_only:
        browser.side_effect = [{"variant": "123"}, proof(promotion_hints=HINTS)]
        facts = await product_read._render_shell(RAW, HOST, URL, PATH, None, False)
        assert facts.minor == 1450 and facts.item == "123"
        assert browser.await_args_list[0].args == ("discover", dict(host=HOST, path=PATH, strategy=bridge.PORTABLE))
        assert browser.await_count == 2
    else:
        browser.return_value = proof(promotion_hints=HINTS)
        item, _ = await bridge.inspect_product(HOST, PATH, "123")
        assert item == (bridge.PORTABLE, "Serum", "Example", 1450, "123", "a" * 64)
        assert browser.await_count == 1
    assert browser.await_args.args == ("inspect", dict(host=HOST, path=PATH, variant="123",
                                                       strategy=bridge.PORTABLE, promotion_hints=True))
    assert (await preview.enrich(HOST, "US", "USD", "123")) == {"promotion": {
        "status": "conditional", "currency": "USD", "offers": HINTS, "checkout_verified": False}}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["flag_off", "worker", "another_path", "another_context", "cached"])
async def test_extension_never_leaks_into_other_requests(browser, monkeypatch, case):
    if case == "flag_off":
        monkeypatch.delenv(FLAG)
    if case == "cached":
        preview.remember(URL, RAW, cached=True)
    path = "/shop/other" if case == "another_path" else PATH
    token = budget.enter("agent_a", worker=case == "worker")
    try:
        if case == "another_context":
            with preview.preview(URL + "-elsewhere"):
                await bridge.inspect_product(HOST, path, "123")
        else:
            await bridge.inspect_product(HOST, path, "123")
    finally:
        budget.leave(token)
    browser.assert_awaited_once_with("inspect", dict(host=HOST, path=path, variant="123", strategy=bridge.PORTABLE))


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, {}, "free shipping", HINTS * 3,
                                     [dict(HINTS[0], threshold_minor=True)], [dict(HINTS[0], code="SECRET")],
                                     [{"kind": "bogo", "minimum_quantity": 2}],
                                     [{"kind": "percent_off", "percent_bps": 10001}],
                                     [dict(HINTS[1], minimum_quantity=-1)], [dict(HINTS[2], restrictions=[])]])
async def test_legacy_missing_or_untrusted_extension_cannot_change_money_or_surface(browser, invalid):
    browser.return_value = proof(**({} if invalid is None else {"promotion_hints": invalid}))
    item, _ = await bridge.inspect_product(HOST, PATH, "123")
    assert item[3] == 1450
    assert await preview.enrich(HOST, "US", "USD", "123") == {}


@pytest.mark.asyncio
async def test_unrequested_extra_field_is_still_a_contract_failure(browser, monkeypatch):
    monkeypatch.delenv(FLAG)
    browser.return_value = proof(promotion_hints=HINTS)
    with pytest.raises(ValueError):
        await bridge.inspect_product(HOST, PATH, "123")
