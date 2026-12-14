"""A refresh can re-price a selected shade, but cannot replace it with the whole SKU list."""

import pytest

from tests.test_external_seed_refresh_writes_variants import _offer, _page, _refresh, _seed_row


VID = "49819267301653"
SKU = "6978647800885"


def _child():
    option = {"variant_id": VID, "sku": SKU, "title": "07 BURGUNDY INK", "price_amount": 13.99,
              "price_currency": "USD", "availability": "in_stock"}
    row = _seed_row(variants=[option], price=13.99, availability="in_stock",
                    snapshot_variants=[{**option, "shopify_variant_id": VID}])
    row["seed_data"]["selected_variant_id"] = VID
    return row


@pytest.mark.parametrize("stamped", [True, False])
def test_only_a_stamped_selected_option_resists_page_wide_replacement(monkeypatch, stamped):
    row = _child()
    if not stamped:
        del row["seed_data"]["snapshot"]["variants"][0]["shopify_variant_id"]
    offers = [_offer(13.99, name="01 PETAL INK", sku="6978647800823"),
              _offer(13.99, name="07 BURGUNDY INK", sku=SKU)]
    _, stored = _refresh(monkeypatch, row, _page(offers))
    ids = [v["variant_id"] for v in stored["seed_data"]["variants"]]
    assert ids == ([VID] if stamped else ["6978647800823", SKU])


def test_refresh_still_reprices_the_selected_variant(monkeypatch):
    _, stored = _refresh(monkeypatch, _child(), _page([
        _offer(18, name="01 PETAL INK", sku="49819267170581"),
        _offer(15, name="07 BURGUNDY INK", sku=VID),
    ]))
    [shade] = stored["seed_data"]["variants"]
    assert shade["variant_id"] == VID
    assert shade["price_amount"] == 15
