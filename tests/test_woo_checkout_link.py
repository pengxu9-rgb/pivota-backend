"""build_woo_checkout_link: the WooCommerce checkout link a buyer agent opens to pay.

The link is `https://<store>/checkout-link/?products=<id>:<qty>&utm_source=pivota&utm_medium=agent
&utm_content=<click id>`. WooCommerce (>= 10.0, woocommerce/woocommerce#58140) fills the cart and
redirects to checkout, passing the utm_* through; core Order Attribution then stores utm_content on
the order, and the Woo conversion poller reads our click id back from it. The contract test below
feeds the click id this function puts on the link, minted by the real `new_click_id`, through the
real poller extractor.

Each refusal case differs from the valid call in exactly one argument.
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.commerce_attribution_service import new_click_id  # noqa: E402
from services.outbound_links_service import build_woo_checkout_link  # noqa: E402
from services.woocommerce_conversion_poller import extract_click_id_from_wc_order  # noqa: E402

CLICK = "clk_0123456789abcdef01234567"
VALID = {"shop_domain": "example-store.com", "product_id": "4821", "click_id": CLICK, "quantity": 1}


def _build(**over):
    args = dict(VALID)
    args.update(over)
    return build_woo_checkout_link(**args)


def test_valid_call_builds_the_exact_link():
    assert _build() == (
        "https://example-store.com/checkout-link/"
        "?products=4821:1&utm_source=pivota&utm_medium=agent&utm_content=" + CLICK
    )


def test_quantity_is_carried_as_asked():
    url = _build(quantity=3)
    assert parse_qs(urlsplit(url).query)["products"] == ["4821:3"]


def test_link_parts_parse_as_woocommerce_reads_them():
    parts = urlsplit(_build(shop_domain="www.example-store.com", product_id="77", quantity=2))
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "www.example-store.com", "/checkout-link/")
    query = parse_qs(parts.query, strict_parsing=True)
    assert query == {
        "products": ["77:2"],
        "utm_source": ["pivota"],
        "utm_medium": ["agent"],
        "utm_content": [CLICK],
    }


def test_surrounding_whitespace_and_case_are_normalised_not_refused():
    url = _build(shop_domain="  Example-Store.COM ", product_id=" 4821 ", click_id=f" {CLICK} ")
    assert url == _build()


@pytest.mark.parametrize(
    "field,value",
    [
        ("shop_domain", None),
        ("shop_domain", ""),
        ("shop_domain", "https://example-store.com"),
        ("shop_domain", "example-store.com/shop"),
        ("shop_domain", "example-store.com:8443"),
        ("shop_domain", "user@example-store.com"),
        ("shop_domain", "127.0.0.1"),
        ("shop_domain", "localhost"),
        ("product_id", None),
        ("product_id", ""),
        ("product_id", "0"),
        ("product_id", "-4821"),
        ("product_id", "4821a"),
        ("product_id", "48 21"),
        ("product_id", "٤٨"),  # Arabic-Indic digits: str.isdigit() is True
        ("product_id", 4821),  # catalog ids are text; an int is a caller bug
        ("product_id", "1" * 21),
        ("quantity", 0),
        ("quantity", 100),
        ("quantity", -1),
        ("quantity", True),
        ("quantity", 1.0),
        ("quantity", "1"),
        ("click_id", None),
        ("click_id", ""),
        ("click_id", "summer_sale"),  # a merchant campaign value, not our click
        ("click_id", "clk_"),
        ("click_id", "clk_abc"),  # under the minted length
        ("click_id", "clk_abc123&utm_content=x"),
        ("click_id", "clk_abc123#frag"),
    ],
)
def test_one_bad_argument_refuses_the_link(field, value):
    assert _build() is not None
    assert _build(**{field: value}) is None


def test_click_id_on_the_link_is_the_one_the_woo_poller_joins_on():
    """Real producer (new_click_id) -> link -> WooCommerce order meta -> real poller extractor."""
    click = new_click_id()
    url = _build(click_id=click)
    assert url is not None
    landed_utm_content = parse_qs(urlsplit(url).query)["utm_content"][0]
    order = {"meta_data": [{"key": "_wc_order_attribution_utm_content", "value": landed_utm_content}]}
    assert extract_click_id_from_wc_order(order) == click


def test_link_carries_no_buyer_fields():
    query = parse_qs(urlsplit(_build()).query)
    assert set(query) == {"products", "utm_source", "utm_medium", "utm_content"}
