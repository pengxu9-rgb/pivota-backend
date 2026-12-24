"""services/payment_orchestration/order_description.py: the one line a Visa token request says the money is for."""

from __future__ import annotations

import unicodedata

import pytest

from services.payment_orchestration.order_description import MAX_CHARS, order_description

STORE = "store.example"


def _purchase(**over):
    return {"merchant_domain": STORE, "product_name": "Rose Balm", "variant_title": "30 ml", "quantity": 1, **over}


@pytest.mark.parametrize("over, line", [
    ({}, "1 x Rose Balm, 30 ml, from store.example"),
    ({"quantity": 3}, "3 x Rose Balm, 30 ml, from store.example"),
    ({"variant_title": None}, "1 x Rose Balm, from store.example"),
    ({"variant_title": "Default Title"}, "1 x Rose Balm, from store.example"),  # the store's word for "no options"
    ({"variant_title": "rose balm"}, "1 x Rose Balm, from store.example"),  # the option only repeats the name
    ({"product_name": None}, "1 item from store.example"),  # an option without its item says nothing
    ({"product_name": " \u200b\n", "quantity": 2}, "2 items from store.example"),
    ({"product_name": 7, "variant_title": ["x"]}, "1 item from store.example"),
    ({"quantity": None}, "1 x Rose Balm, 30 ml, from store.example"),
    ({"quantity": True}, "1 x Rose Balm, 30 ml, from store.example"),
    ({"quantity": 0}, "1 x Rose Balm, 30 ml, from store.example"),
    ({"product_name": "玫瑰润唇膏", "variant_title": "30 毫升"}, "1 x 玫瑰润唇膏, 30 毫升, from store.example"),
])
def test_the_line_says_what_how_many_and_where(over, line):
    assert order_description(_purchase(**over)) == line


def test_an_empty_row_still_gives_a_line():
    assert order_description({}) == "1 item from the store"


@pytest.mark.parametrize("raw", ["Rose\r\nBalm", "Rose\tBalm", "Rose\x00Balm", "Rose\u2028Balm", "  Rose \u00a0 Balm  "])
def test_the_line_is_one_line_of_visible_text(raw):
    line = order_description(_purchase(product_name=raw))
    assert line == "1 x Rose Balm, 30 ml, from store.example"


def test_direction_and_invisible_characters_are_removed():
    # A right-to-left override could show the cardholder another text than the one sent.
    line = order_description(_purchase(product_name="Rose\u202e Balm\u200b\ud800\ufeff", variant_title="\u206630 ml\u2069"))
    assert line == "1 x Rose Balm, 30 ml, from store.example"
    assert not [c for c in line if unicodedata.category(c)[0] == "C"]


@pytest.mark.parametrize("char", ["a", "玫", "\U0001f339"])
def test_the_longest_line_stays_inside_the_providers_limit(char):
    line = order_description(_purchase(
        product_name=char * 5000, variant_title=char * 4000, merchant_domain="s" * 240 + ".example", quantity=99))
    # In characters, and as UTF-16 counts them (a flower is two there).
    assert 1 <= len(line) <= MAX_CHARS and len(line.encode("utf-16-le")) // 2 <= MAX_CHARS
    # Every part is still there: the item, the option and the store, each cut with an ellipsis.
    assert line.startswith("99 x " + char) and line.count("…") == 3 and ", from sss" in line


def test_a_name_at_the_limit_is_whole_and_one_more_is_cut():
    assert "x " + "a" * 60 + "," in order_description(_purchase(product_name="a" * 60))
    assert "x " + "a" * 59 + "…," in order_description(_purchase(product_name="a" * 61))


def test_nothing_about_the_buyer_the_price_or_the_link_is_in_it():
    line = order_description(_purchase(
        buyer_email="buyer@example.com", shipping_address={"firstName": "Pat", "addressLine1": "1 Example St"},
        checkout_url="https://store.example/cart/1:1", quoted_total_minor=5149, order_id="ord_123",
        id="pp_1", member_id="pvm_1", payment_method_id="pm_1"))
    assert line == "1 x Rose Balm, 30 ml, from store.example"
