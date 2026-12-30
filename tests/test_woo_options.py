"""WooCommerce products with options: the list, the buyer's pick and its proof. Every network, database and seller call
uses local fixtures. The shop is tests/woo_shop.py."""
import email.utils
import json
import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

from services.payment_orchestration import live_product_picture, product_read as reader, storefront_links as links
from services.payment_orchestration import woo_options
from services.payment_orchestration.storefront_contract import VerificationError
from services.reap_agentic_purchase import PurchaseRefused
from tests.woo_shop import API, COLOR, SIZE, Shop as _Shop

HOST = "plant.example.org"
URL = "https://" + HOST + "/product/canvas-tote/"


def Shop(*args, **kw):
    return _Shop(HOST, *args, **kw)

@pytest.fixture
def shop(monkeypatch):
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "1")
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    monkeypatch.delenv("AGENPAZ_UCP_CATALOG_FIRST", raising=False)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    for name, value in (("_known", AsyncMock(return_value=False)), ("_public_host", lambda *a, **kw: True),
                        ("_index_exclusion", AsyncMock()), ("any_item", lambda: True)):
        monkeypatch.setattr(links.live, name, value)
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    monkeypatch.setattr(links.pinned_fetch, "resolve_public_addresses", AsyncMock(return_value=["93.184.215.14"]))
    monkeypatch.setattr(links.pinned_fetch, "refused_lb_ip_digests", lambda: set())
    monkeypatch.setattr(links.store_fetch_budget, "spend", AsyncMock())
    client, box = httpx.AsyncClient, [Shop()]
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(lambda request: box[0].answer(request))))

    def use(new):
        box[0] = new
        return new
    use.now = lambda: box[0]
    return use


async def listed():
    return await links.select(HOST, URL, None, 1, discover=True)


async def picked(item, **kw):
    return await links.select(HOST, URL, item, 1, **kw)


async def read(wanted=None):
    return (await reader._observe(HOST, URL, "/product/canvas-tote/", wanted, "US", "USD"))[0]


async def reason(call):
    """Why this was refused, as the agent is told."""
    try:
        result = await call
    except VerificationError as exc:
        return exc.code
    except PurchaseRefused as exc:
        return getattr(exc, "verification_reason", None) or exc.reason
    raise AssertionError(result)


OPTIONS = [("11", "Deep Blue / Small", 2400, True), ("12", "Deep Blue / Large", 2950, True),
           ("13", "Red & White / Small", 2400, False), ("14", "Red & White / Large", 2400, False)]


async def test_a_link_lists_every_option_in_two_reads_and_never_picks_one(shop):
    options = await listed()
    assert not isinstance(options, links.live.Selection) and not hasattr(options, "variant_id")
    assert (options.platform, options.currency, options.product_name) == ("woocommerce", "USD", "Canvas Tote")
    assert [(v["variant_id"], v["variant_title"], v["unit_price_minor"], v["available"]) for v in options.variants] == OPTIONS
    assert options.variants[3]["options"] == [{"name": "Color", "value": "Red & White"}, {"name": "Size", "value": "Large"}]
    assert all(set(v) == {"variant_id", "variant_title", "options", "unit_price_minor", "currency", "available"}
               for v in options.variants)
    first, second = shop.now().requests
    assert first == API + "?slug=canvas-tote" and second.startswith(API + "?type=variation&parent=10&")
    # Refused for the same indexed rows as naming any one option is, and for the product's own.
    call = links.live._index_exclusion.await_args
    assert call.args[2:4] == (("11", "12", "13", "14"), ("10", "11", "12", "13", "14"))
    assert links.policy.require_seller.await_args.kwargs["brand"] == "Demo Brand"


async def test_the_read_tool_lists_the_same_options_and_reads_each_one(shop):
    choices = await read()
    assert isinstance(choices, reader.read_choices.Choices) and choices.brands == ("Demo Brand",)
    assert (choices.title, choices.product_id) == ("Canvas Tote", "10")
    assert list(choices.variants) == list((await listed()).variants)
    for item, title, minor, available in OPTIONS:
        fact = await read(item)
        assert (fact.item, fact.minor, fact.available, fact.product_id) == (item, minor, available, "10")
        assert fact.title == "Canvas Tote - " + title and fact.brands == ("Demo Brand",)


async def test_a_picked_option_is_proved_by_its_own_record_and_its_product(shop):
    one = await picked("12")
    assert (one.variant_id, one.product_id, one.unit_minor, one.brand) == ("12", "12", 2950, "Demo Brand")
    assert (one.product_name, one.variant_title, one.platform) == ("Canvas Tote", "Deep Blue / Large", "woocommerce")
    assert shop.now().requests == [API + "/12", API + "/10"]
    link = links.checkout_url(one, "clk_aaaaaaaa")
    assert link.startswith(f"https://{HOST}/checkout-link/?products=12:1&")
    assert links.live._index_exclusion.await_args.args[2:4] == ("12", ("10", "12"))
    assert (await picked("11")).product_key != one.product_key


async def test_a_sold_out_pick_says_so_after_one_read(shop):
    for item in ("13", "14"):
        shop.now().requests.clear()
        assert await reason(picked(item)) == "out_of_stock"
        assert shop.now().requests == [API + "/" + item]


async def test_the_products_own_id_is_no_option(shop):
    assert await reason(picked("10")) == "variant_mismatch"
    assert await reason(read("10")) == "variant_mismatch"
    assert shop.now().requests == [API + "/10"] * 2


async def test_another_products_option_is_refused(shop):
    now = shop.now()
    now.rows[0] = (11, now.rows[0][1], "2400", {"permalink": f"https://{HOST}/product/other/?attribute_pa_color=red"})
    assert await reason(picked("11")) == "product_url_mismatch"
    assert now.requests == [API + "/11"]
    now.rows[0] = (11, {"attribute_pa_color": "deep-blue", "attribute_pa_size": "small"}, "2400", {"parent": 12})
    assert await reason(picked("11")) == "product_url_mismatch"  # Another option, not a product.
    now.rows[0] = (11, now.rows[0][1], "2400", {})
    now.product = {"type": "variable-subscription"}
    assert await reason(picked("11")) == "product_metadata_invalid"
    assert await reason(listed()) == "product_metadata_invalid"


ANY = [(11, {"attribute_pa_color": "red", "attribute_pa_size": ""}, "1200", {}),
       (12, {"attribute_pa_color": "deep-blue", "attribute_pa_size": "large"}, "1300", {})]


async def test_an_open_choice_is_never_listed_or_bought(shop):
    """WooCommerce's checkout link takes no size beside the ID, and refuses such an option."""
    shop(Shop(rows=ANY))
    for call in (listed(), read(), picked("11"), read("11")):
        assert await reason(call) == "product_ambiguous"
    # An option that states every choice can still be named.
    assert (await picked("12")).variant_title == "Deep Blue / Large"


async def test_two_options_with_the_same_choices_are_never_listed(shop):
    """The buyer cannot tell them apart. WooCommerce takes either one by its ID, at its own price."""
    shop(Shop(rows=[(9, ANY[1][1], "9900", {}), ANY[1]]))
    for call in (listed(), read()):
        assert await reason(call) == "product_ambiguous"
    assert (await picked("12")).unit_minor == 1300


async def test_an_options_own_record_decides_what_it_is_not_the_products_copy(shop):
    now = shop.now()
    # As it was before the shop's change: the choices that another option has now.
    now.cached[11] = {"attribute_pa_color": "red", "attribute_pa_size": "small"}
    assert (await listed()).variants[0]["variant_title"] == "Deep Blue / Small"
    assert (await picked("11")).variant_title == "Deep Blue / Small"
    assert (await picked("12")).variant_title == "Deep Blue / Large"


async def test_an_option_changed_after_the_buyers_approval_is_another_item(shop):
    now = shop.now()
    approved = await picked("11")
    recheck = dict(existing=True, original_platform="woocommerce")
    same = await picked("11", **recheck)
    assert (same.product_key, same.store.store_id, same.unit_minor) == (
        approved.product_key, approved.store.store_id, approved.unit_minor)
    now.rows[0] = (11, {"attribute_pa_color": "deep-blue", "attribute_pa_size": "large"}, "2400", {})
    now.rows[1] = (12, {"attribute_pa_color": "deep-blue", "attribute_pa_size": "small"}, "2950", {})
    changed = await picked("11", **recheck)
    assert changed.product_key != approved.product_key and changed.unit_minor == approved.unit_minor


async def test_an_option_that_shares_the_products_name_in_a_link(shop):
    now = shop.now()
    now.rows[0] = (*now.rows[0][:3], {"slug": "canvas-tote"})
    assert len((await listed()).variants) == 4 and len((await read()).variants) == 4


async def test_own_choices_with_names_that_wordpress_rewrites(shop):
    size = ("Shoe Size (US) &amp; Fit", None, {"8.5 / Wide": "8.5 / Wide", "9": "9"}, "shoe-size-us-fit")
    shop(Shop((size,), [(11, {"attribute_shoe-size-us-fit": "8.5 / Wide"}, "1800", {}),
                        (12, {"attribute_shoe-size-us-fit": "9"}, "1900", {})]))
    options = await listed()
    assert [v["options"] for v in options.variants] == [
        [{"name": "Shoe Size (US) & Fit", "value": "8.5 / Wide"}], [{"name": "Shoe Size (US) & Fit", "value": "9"}]]
    assert (await picked("11")).variant_title == "8.5 / Wide"


async def test_values_in_any_language(shop):
    """WordPress stores the short name of a shared value percent-encoded, and the permalink encodes that again."""
    color = ("Color", "pa_color", {"%e7%ba%a2": "红", "bleu-fonce": "Bleu foncé"})
    fit = ("Fit", None, {"Größe M": "Größe M", "50% off": "50% off"}, "fit")
    shop(Shop((color, fit), [(11, {"attribute_pa_color": "%e7%ba%a2", "attribute_fit": "Größe M"}, "1800", {}),
                             (12, {"attribute_pa_color": "bleu-fonce", "attribute_fit": "50% off"}, "1900", {})]))
    assert [v["variant_title"] for v in (await listed()).variants] == ["红 / Größe M", "Bleu foncé / 50% off"]
    assert (await picked("11")).variant_title == "红 / Größe M"


@pytest.mark.parametrize("name, field", [
    ("Women\u2019s Size", "womens-size"), ("Größe", "groesse"), ("尺寸", "%e5%b0%ba%e5%af%b8"), ("Size \u2013 US", "size-us"),
    ("100% cotton", "100-cotton"), ("Size &amp;eacute; fit", "size-fit"), ("()", "")])
async def test_one_choice_whose_name_wordpress_spells_its_own_way(shop, name, field):
    """No other choice has the field that is left. Two such names cannot be told apart, and are refused."""
    rows = [(11, {"attribute_pa_color": "red", "attribute_" + field: "S"}, "1800", {}),
            (12, {"attribute_pa_color": "red", "attribute_" + field: "M"}, "1900", {})]
    now = shop(Shop((COLOR, (name, None, {"S": "S", "M": "M"}, field)), rows))
    assert [v["variant_title"] for v in (await listed()).variants] == ["Red & White / S", "Red & White / M"]
    assert (await picked("12")).unit_minor == 1900
    # The product's own copy has to state the same. Here it is as it was before a change.
    now.cached[11] = rows[1][1]
    assert await reason(picked("11")) == await reason(listed()) == "product_ambiguous"
    now.cached.clear()
    link = URL + "?attribute_pa_color=red"
    for permalink in (link, link + "&attribute_other=XL", link + "&addon=S",
                      now.record(now.rows[0])["permalink"] + "&attribute_other=S"):
        rows[0] = (*rows[0][:3], {"permalink": permalink})
        assert await reason(picked("11")) == await reason(listed()) == "product_ambiguous", permalink
    shop(Shop(((name, None, {"S": "S"}, field), ("Länge", None, {"L": "L"}, "laenge")),
              [(11, {"attribute_" + field: "S", "attribute_laenge": "L"}, "1800", {})]))
    assert await reason(picked("11")) == "product_ambiguous"


async def test_a_deleted_choice_never_stands_in_for_an_open_one(shop):
    """An option keeps the choices that the shop has deleted, and its permalink still states them. `attribute_pa_old` is one."""
    size = ("Größe", None, {"S": "S", "M": "M"}, "groesse")
    now = shop(Shop((COLOR, size), [(11, {"attribute_pa_color": "red", "attribute_groesse": "", "attribute_pa_old": "M"}, "1800", {}),
                                    (12, {"attribute_pa_color": "red", "attribute_groesse": "M"}, "1900", {})]))
    assert "attribute_pa_old=M" in now.record(now.rows[0])["permalink"]
    for call in (picked("11"), picked("11", existing=True, original_platform="woocommerce"), read("11"), listed(), read()):
        assert await reason(call) == "product_ambiguous"
    assert (await picked("12")).variant_title == "Red & White / M"
    # The product's copy is from before size M was opened. A choice that products shared is no choice of its own.
    now.cached[11] = {"attribute_pa_color": "red", "attribute_groesse": "M"}
    assert await reason(picked("11")) == await reason(listed()) == "product_ambiguous"


async def test_a_shared_choice_with_a_name_in_another_alphabet(shop):
    size = ("Größe", "pa_größe", {"s": "S", "m": "M"}, None)
    rows = [(11, {"attribute_pa_größe": "s"}, "1800", {}), (12, {"attribute_pa_größe": "m"}, "1900", {})]
    now = shop(Shop((size,), rows))
    assert [v["options"][0]["value"] for v in (await listed()).variants] == ["S", "M"]
    rows[0] = (11, {"attribute_other": "s"}, "1800", {})
    now.cached[11] = {"attribute_pa_größe": "s"}
    assert await reason(picked("11")) == await reason(listed()) == "product_ambiguous"
    # Whether a choice is one that products share is its own fact, whatever other choice comes before or after it.
    own = ("Größe", None, {"s": "S", "m": "M"}, "groesse")
    for odd, field in ((size, "attribute_pa_größe"), (own, "attribute_groesse")):
        for choices in ((odd, COLOR), (COLOR, odd)):
            shop(Shop(choices, [(11, {"attribute_pa_color": "red", field: "s"}, "1800", {}),
                                (12, {"attribute_pa_color": "red", field: "m"}, "1900", {})]))
            assert {o["name"]: o["value"] for o in (await listed()).variants[1]["options"]} == {
                "Color": "Red & White", "Größe": "M"}
    now = shop(Shop((size,), rows))
    # Sold out, and hidden from the shop's page.
    rows[0] = (11, {"attribute_pa_größe": "s"}, "1800", {"is_in_stock": False})
    now.hidden = {11}
    assert await reason(picked("11")) == await reason(read("11")) == "out_of_stock"


def _changed(index, **changes):
    def change(now):
        row = now.rows[index]
        now.rows[index] = (*row[:3], {**row[3], **changes})
    return change


def _price(**changes):
    return lambda now: _changed(1, prices={**now.record(now.rows[1])["prices"], **changes})(now)


#: (the change, what the list answers, what naming option 12 answers: None when it stays for sale)
CHANGES = [
    (_price(currency_code="CAD"), "price_unverified", "price_unverified"),
    (_price(currency_minor_unit=0), "price_unverified", "price_unverified"),
    (_price(price="29.50"), "product_metadata_invalid", "product_metadata_invalid"),
    (_price(price="0"), "price_unverified", "product_metadata_invalid"),
    (_changed(1, is_password_protected=True), "product_metadata_invalid", "product_metadata_invalid"),
    (_changed(1, permalink=URL + "?attribute_pa_color=deep-blue&attribute_pa_size=large&addon=1"), "product_ambiguous", "product_ambiguous"),
    (_changed(1, permalink=URL + "?attribute_pa_color=deep-blue&attribute_pa_size=large&attribute_pa_size=small"),
     "product_ambiguous", "product_ambiguous"),
    (_changed(1, permalink=URL + "?attribute_pa_color=deep-blue&attribute_pa_size=huge"), "product_ambiguous", "product_ambiguous"),
    (_changed(1, permalink=URL), "product_ambiguous", "product_ambiguous"),
    (_changed(1, parent=99), "variant_mismatch", "store_response_invalid"),
    (_changed(1, type="simple"), "product_ambiguous", "product_url_mismatch"),
    (lambda now: now.rows.append((15, now.rows[0][1], "2400", {})), "product_ambiguous", None),
    (lambda now: now.product.update(is_password_protected=True), "product_metadata_invalid", "product_metadata_invalid"),
    (lambda now: now.product.update(brands=[]), "product_metadata_invalid", "product_metadata_invalid"),
    (lambda now: now.product.update(permalink=f"https://{HOST}/product/other/"), "product_url_mismatch", "product_url_mismatch"),
    (lambda now: now.product.update(variations=[]), "product_ambiguous", "product_ambiguous"),
    (lambda now: now.product.update(variations=[], is_in_stock=False), "out_of_stock", "out_of_stock"),
    (lambda now: now.product.update(variations=[*now.parent()["variations"], {"id": 77, "attributes": []}]),
     "product_ambiguous", None),
    (_price(price_range={"min_amount": "1", "max_amount": "2950"}), "price_unverified", "price_unverified"),
]


@pytest.mark.parametrize("change, answer, pick", CHANGES)
async def test_one_unproved_option_and_there_is_no_list(shop, change, answer, pick):
    change(shop.now())
    assert await reason(listed()) == answer
    if pick:
        assert await reason(picked("12")) == pick
    else:
        assert (await picked("12")).unit_minor == 2950


@pytest.mark.parametrize("change", [{"is_purchasable": False}, {"add_to_cart": {"minimum": 2, "maximum": 9999, "multiple_of": 2}},
                                    {"add_to_cart": {"minimum": 1, "maximum": 3, "multiple_of": 2}},
                                    {"add_to_cart": {"minimum": 1, "maximum": 0, "multiple_of": 1}}])
async def test_an_option_that_one_buyer_cannot_take_alone_is_listed_as_not_for_sale(shop, change):
    _changed(1, **change)(shop.now())
    assert [v["available"] for v in (await listed()).variants] == [True, False, False, False]
    assert (await read("12")).available is False
    assert await reason(picked("12")) == "product_metadata_invalid"


@pytest.mark.parametrize("change,code", [
    ({"is_in_stock": False}, "out_of_stock"), ({"is_on_backorder": True}, "out_of_stock"),
    ({"is_purchasable": False}, "product_metadata_invalid"), ({"is_purchasable": 1}, "product_metadata_invalid"),
    ({"add_to_cart": {"minimum": 2, "maximum": 3}}, "product_metadata_invalid"),
    ({"add_to_cart": {"minimum": 1, "maximum": 0}}, "product_metadata_invalid"),
])
async def test_parent_veto_applies_even_with_a_purchasable_child(shop, change, code):
    shop.now().product.update(change)
    assert await reason(listed()) == code
    assert await reason(picked("12")) == code


async def test_only_an_options_record_is_an_option(shop):
    now = shop.now()
    whole, record = woo_options.parent(now.parent(), URL), now.record(now.rows[0])
    assert woo_options.option(record, whole, URL).item == "11"
    for change, answer in (({"type": "simple"}, "variant_mismatch"), ({"parent": 12}, "variant_mismatch"),
                           ({"brands": [{"id": 7, "name": "Unchecked Brand"}]}, "product_ambiguous")):
        with pytest.raises(VerificationError, match=answer):
            woo_options.option({**record, **change}, whole, URL)
    now.rows[1][3]["brands"] = [{"id": 7, "name": "Unchecked Brand"}]
    assert await reason(listed()) == await reason(picked("12")) == "product_ambiguous"


async def test_an_option_may_repeat_its_products_brand(shop):
    """WooCommerce's import writes the brand on every row, options too."""
    now = shop.now()
    now.rows[1][3]["brands"] = now.parent()["brands"]
    assert len((await listed()).variants) == 4 and (await picked("12")).brand == "Demo Brand"
    assert (await read("12")).brands == ("Demo Brand",)


async def test_a_product_that_was_part_of_a_group_is_still_a_product(shop):
    now = shop.now()
    simple = {**now.record(now.rows[0]), "type": "simple", "parent": 77, "slug": "canvas-tote", "permalink": URL,
              "brands": now.parent()["brands"]}
    now.rows, now.hidden = [(11, {}, "2400", simple)], set()
    now.product = {"slug": "elsewhere"}
    assert (await listed()).variant_id == "11" and (await read()).title == "Canvas Tote"


async def test_every_stated_brand_is_checked_for_a_list_and_for_a_pick(shop):
    now = shop.now()
    now.product["brands"] = [*now.parent()["brands"], {"id": 6, "name": "Other", "slug": "other",
                                                       "link": f"https://{HOST}/brand/demo/other/"}]
    for run in (listed, lambda: picked("12")):
        links.policy.require_seller.reset_mock()
        await run()
        assert {c.kwargs["brand"] for c in links.policy.require_seller.await_args_list} == {"Demo Brand", "Other"}


async def test_a_picture_that_may_show_another_color_is_left_out(shop, monkeypatch):
    monkeypatch.setenv(links.live.PRODUCT_IMAGE, "1")
    _changed(1, images=[{"id": 902, "src": f"https://{HOST}/large.jpg"}])(shop.now())
    assert (await picked("11")).image_url is None
    assert (await picked("12")).image_url == f"https://{HOST}/large.jpg"


async def test_a_product_without_a_brand_is_read_and_not_sold(shop):
    now = shop.now()
    now.product["brands"] = []
    assert (await read()).brands == () and (await read("11")).brands == ()
    assert await reason(listed()) == await reason(picked("11")) == "product_metadata_invalid"
    now.product["attributes"] = [*now.parent()["attributes"], {
        "id": 0, "name": "Brand", "taxonomy": None, "has_variations": False, "terms": [{"id": 0, "name": "Own", "slug": "Own"}]}]
    assert (await read()).brands == ("Own",) and (await picked("11")).brand == "Own"


async def test_what_the_shops_page_hides_is_not_offered(shop):
    now = shop.now()
    now.rows.append((15, {"attribute_pa_color": "red", "attribute_pa_size": "large"}, "", {}))  # No price.
    now.rows[3] = (14, {"attribute_pa_color": "red", "attribute_pa_size": "large"}, "", {})
    now.hidden = {13, 15}
    assert [v["variant_id"] for v in (await listed()).variants] == ["11", "12"]
    assert await reason(picked("13")) == "out_of_stock"
    now.rows[2] = (13, now.rows[2][1], "2400", {})
    assert await reason(picked("13")) == "variant_mismatch"
    assert await reason(picked("14")) == "product_metadata_invalid"


async def test_a_single_option_is_listed_for_the_buyer_and_read_with_its_name(shop):
    """The shop hides what is sold out. A buyer who wants another size has to see which one is left."""
    now = shop.now()
    now.hidden = {12, 13, 14}
    only, = (await listed()).variants
    assert (only["variant_id"], only["variant_title"]) == ("11", None) and only["options"][1]["value"] == "Small"
    fact = await read()
    assert (fact.item, fact.title, fact.product_id) == ("11", "Canvas Tote - Deep Blue / Small", "10")
    suffix = " - Deep Blue / Small"
    name = now.product["name"] = "T" * (255 - len(suffix))
    assert (await read()).title == (await read("11")).title == name + suffix
    # One letter more is too long. The buyer who picked this option knows which one it is. The one with a link does not.
    name = now.product["name"] = name + "T"
    assert (await read("11")).title == name
    with pytest.raises(ValueError):
        await read()


@pytest.mark.parametrize("count", [50, 51])
async def test_the_list_is_whole_or_none(shop, count):
    sizes = {str(n): str(n) for n in range(count)}
    shop(Shop((("Size", "pa_size", sizes),),
              [(100 + n, {"attribute_pa_size": str(n)}, "1000", {}) for n in range(count)]))
    if count == 50:
        assert [v["variant_title"] for v in (await listed()).variants] == list(sizes)
    else:
        assert await reason(listed()) == await reason(read()) == "product_ambiguous"
        assert not any("type=variation" in r for r in shop.now().requests[:1])
    # An exact option can always be named.
    assert (await picked(str(99 + count))).variant_title == str(count - 1)


async def test_the_list_is_refused_when_the_store_leaves_an_offered_option_out(shop):
    sizes = {str(n): str(n) for n in range(120)}
    now = shop(Shop((("Size", "pa_size", sizes),),
                    [(100 + n, {"attribute_pa_size": str(n)}, "1000", {}) for n in range(120)]))
    now.hidden = set(range(103, 220))  # The page offers the three oldest. The store answers its newest hundred.
    assert await reason(listed()) == "product_ambiguous"


@pytest.mark.parametrize("off", ["any_item", "woocommerce"])
async def test_nothing_changes_while_a_switch_is_off(shop, monkeypatch, off):
    if off == "any_item":
        monkeypatch.setattr(links.live, "any_item", lambda: False)
        assert await reason(listed()) == "row_variant_unverified"
        assert not shop.now().requests
        # The same answers as before options were read.
        assert await reason(picked("11")) == "product_url_mismatch"
        assert await reason(picked("10")) == "product_metadata_invalid"
        assert shop.now().requests == [API + "/11", API + "/10"]
        # A purchase opened while the switch was on is still checked, by both of its IDs.
        links.live._known.reset_mock()
        assert (await picked("11", existing=True, original_platform="woocommerce")).variant_id == "11"
        assert links.live._known.await_args.args[2:4] == ("11", "10")
        return
    monkeypatch.setenv("A2A_WOO_CHECKOUT_LINK_ENABLED", "0")
    monkeypatch.setenv("AGENPAZ_STRUCTURED_LINK_ENABLED", "0")
    monkeypatch.setenv("AGENPAZ_BIGCOMMERCE_LINK_ENABLED", "0")
    assert await reason(listed()) == await reason(picked("11")) == "checkout_disabled"
    assert not shop.now().requests


@pytest.mark.parametrize("call", ["listed", "picked"])
async def test_an_excluded_brand_or_product_is_refused(shop, monkeypatch, call):
    run = {"listed": listed, "picked": lambda: picked("11")}[call]
    monkeypatch.setattr(links.live, "_index_exclusion", AsyncMock(side_effect=PurchaseRefused("seller_excluded")))
    assert await reason(run()) == "seller_excluded"
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock(side_effect=PurchaseRefused("not_available_on_this_rail")))
    assert await reason(run()) == "not_available_on_this_rail"


@pytest.mark.parametrize("age, answer", [("0", None), ("5", "store_response_stale")])
async def test_both_reads_must_be_fresh(shop, age, answer):
    now, answers = shop.now(), []
    plain = now.answer

    def second_is_old(request):
        reply = plain(request)
        answers.append(reply)
        if len(answers) == 2:
            reply.headers["Age"] = age
        return reply
    now.answer = second_is_old
    for run in (listed, lambda: picked("11")):
        answers.clear()
        if answer:
            assert await reason(run()) == answer
        else:
            assert await run()


@pytest.mark.parametrize("older", [0, 1])
async def test_an_answer_is_as_old_as_its_older_read(shop, older):
    now, answers, moment = shop.now(), [], int(time.time())
    plain = now.answer

    def dated(request):
        reply = plain(request)
        answers.append(reply)
        reply.headers["Date"] = email.utils.formatdate(moment - (len(answers) == older + 1), usegmt=True)
        return reply
    now.answer = dated
    for run in (listed, lambda: picked("11")):
        answers.clear()
        assert (await run()).observed_at == moment - 1


async def test_a_list_that_took_too_long_is_not_shown(shop, monkeypatch):
    def late(self):
        raise links.unverified("store_response_stale")
    monkeypatch.setattr(links.Options, "require_fresh", late)
    assert await reason(listed()) == "store_response_stale"


async def test_the_reads_share_one_deadline_and_each_is_metered(shop, monkeypatch):
    began = []
    real = links._within_budget

    async def bounded(started, *args, **kw):
        began.append(started)
        return await real(started, *args, **kw)
    monkeypatch.setattr(links, "_within_budget", bounded)
    for run in (listed, lambda: picked("11")):
        began.clear()
        links.store_fetch_budget.spend.reset_mock()
        await run()
        assert len(began) == 2 and len(set(began)) == 1
        assert links.store_fetch_budget.spend.await_count == 2


def test_the_picture_is_the_options_own_or_none():
    now = Shop()
    parent, own = now.parent(), now.record(now.rows[0])
    whole = woo_options.parent(parent, URL)

    def shown(option, product, choices=whole):
        return live_product_picture.woo_option_picture(json.dumps(option).encode(), json.dumps(product).encode(), choices)
    assert shown(own, parent) is None  # The product's main picture can show another color.
    blue = {**own, "images": [{"id": 901, "src": f"https://{HOST}/blue.jpg"}]}
    assert shown(blue, parent) == f"https://{HOST}/blue.jpg"
    sizes = Shop((SIZE,), [(11, {"attribute_pa_size": "small"}, "100", {}), (12, {"attribute_pa_size": "large"}, "100", {})])
    assert shown(own, sizes.parent(), woo_options.parent(sizes.parent(), URL)) == f"https://{HOST}/main.jpg"
    assert shown({**own, "images": []}, parent) is None


def test_the_listing_asks_only_for_what_is_read():
    """Fifty whole records pass the size limit of one answer."""
    now = Shop()
    whole = woo_options.parent(now.parent(), URL)
    fields = parse_qs(woo_options.listing_path(whole).partition("?")[2])["_fields"][0].split(",")
    for row in now.rows:
        record = now.record(row)
        assert woo_options.option({k: record[k] for k in fields}, whole, URL) == woo_options.option(record, whole, URL)
