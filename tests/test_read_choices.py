"""A link without an item ID: the whole list of options, the one item, or an honest reason. Never a default."""
from copy import deepcopy
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from services.payment_orchestration import product_read as reader, read_choices, storefront_links as links
from services.payment_orchestration.storefront_contract import VerificationError
from services.reap_agentic_purchase import PurchaseRefused
from test_read_product_graph import CANON, ID, ITEM, OFFER, URL, group, option

HOST = "store.example"
CARTEL = '<meta name="generator" content="Big Cartel">'


def parse(*nodes, wanted=None, extra=""):
    body = CANON + extra + "".join(f'<script type="application/ld+json">{json.dumps(n)}</script>' for n in nodes)
    return reader.page_facts(body.encode(), URL, wanted)


def ambiguous(*args, **kwargs):
    with pytest.raises(VerificationError) as exc:
        parse(*args, **kwargs)
    assert exc.value.code == "product_ambiguous"


# ── a page's own option list ─────────────────────────────────────────────────────────────────────────────────────

def test_every_option_of_a_group_is_listed_with_the_price_its_exact_read_gives():
    root = group()
    root["hasVariant"][0].update(size="S", color="Blue")
    root["hasVariant"][1]["offers"]["availability"] = "OutOfStock"
    answer = parse(root)
    assert isinstance(answer, read_choices.Choices) and answer.title == "Blue shoe" and answer.product_id == "parent"
    assert answer.variants == (
        {"variant_id": "7", "variant_title": "7", "unit_price_minor": 100, "currency": "USD", "available": True,
         "options": [{"name": "Color", "value": "Blue"}, {"name": "Size", "value": "S"}]},
        {"variant_id": ID, "variant_title": "007", "unit_price_minor": 995, "currency": "USD", "available": False,
         "options": []})
    for listed in answer.variants:
        exact = parse(root, wanted=listed["variant_id"])
        assert (exact.item, exact.minor, exact.available) == (
            listed["variant_id"], listed["unit_price_minor"], listed["available"])
    assert answer.brands == ("Example",)


def test_big_cartel_options_are_listed_and_need_the_platform_evidence():
    item = dict(ITEM, sku="parent", offers=[option("7", "1"), option(ID, "9.95")])
    answer = parse(item, extra=CARTEL)
    assert [(v["variant_id"], v["variant_title"], v["unit_price_minor"]) for v in answer.variants] == [
        ("7", "Blue shoe (7)", 100), (ID, "Blue shoe (007)", 995)]
    with pytest.raises(ValueError):
        parse(item)


def test_one_option_that_cannot_be_proved_means_no_list_at_all():
    for change in ({"offers": dict(OFFER, priceCurrency="EUR")}, {"offers": dict(OFFER, lowPrice="1")},
                   {"offers": dict(OFFER, price="0")}, {"seller": "Other"}, {"brand": "Other"}, {"sku": "7"},
                   {"sku": "a b"}, {"sku": None}, {"url": URL + "?skuId=9"},
                   {"sku": "188ad7e4-2424-f0d0-9e49-dbe57a2c786c"},
                   # What sets it apart cannot be shown, or would go unsaid.
                   {"size": {"@type": "SizeSpecification", "name": "M"}}, {"size": "M\u200bL"}, {"color": ["Red", "Blue"]},
                   {"color": "<img src=x>"}, {"color": "see https://other.example"}, {"size": "x" * 256}, {"size": " "},
                   {"additionalProperty": [{"@type": "PropertyValue", "name": "Condition", "value": "Refurbished"}]},
                   {"weight": "500 g"}, {"offers": dict(OFFER, itemCondition="https://schema.org/UsedCondition")}):
        root = group()
        root["hasVariant"][1].update(change)
        ambiguous(root)
    ambiguous(group(), group())
    ambiguous(group(), {"@type": "CollectionPage"})
    ambiguous(group(), extra=CANON.replace(URL, URL + "x"))


def test_a_declared_difference_is_shown_whole_or_ends_the_list():
    root = group()
    for child, color, size in zip(root["hasVariant"], ("Red", "Blue"), ("10\u00a0ml", "500  ml")):
        child.update(color=color, size=size)
    # An odd space is still a space. The size is never dropped.
    assert [[o["value"] for o in v["options"]] for v in parse(root).variants] == [["Red", "10 ml"], ["Blue", "500 ml"]]
    for child, size in zip(root["hasVariant"], ("10 ml", "500 ml")):
        child.update(size=size, name="Blue shoe - " + size)
    assert len(parse(dict(root, variesBy="https://schema.org/size")).variants) == 2
    for named in ("https://schema.org/material", ["size", "flavor"], [{"@id": "size"}], 7):
        ambiguous(dict(root, variesBy=named))
        with pytest.raises(VerificationError, match="product_ambiguous"):
            read_choices._varies_by({"variesBy": named}, root["hasVariant"])
    read_choices._varies_by({"variesBy": ["size", "https://schema.org/color"]}, root["hasVariant"])
    # The same words on every option are not a difference.
    for child in root["hasVariant"]:
        child.update(weight="1 kg", additionalProperty=[{"@type": "PropertyValue", "name": "Origin", "value": "Here"}])
    assert len(parse(root).variants) == 2


@pytest.mark.parametrize("name,names,titles", [
    # Only a separator between the two names is cut. A sign, a longer word or a plain space belongs to the option.
    ("Daily Lens", ("Daily Lens -1.50", "Daily Lens +1.50"), ("Daily Lens -1.50", "Daily Lens +1.50")),
    ("Daily Lens", ("Daily Lens - -1.50", "Daily Lens - -2.50"), ("-1.50", "-2.50")),
    ("Shoe", ("Shoelace red", "Shoe / Blue"), ("Shoelace red", "Blue")),
    ("Salt &amp; Pepper", ("Salt &amp; Pepper - Small", "Salt &amp; Pepper – Large"), ("Small", "Large")),
])
def test_an_option_keeps_its_own_title(name, names, titles):
    root = dict(group(), name=name)
    for child, own in zip(root["hasVariant"], names):
        child["name"] = own
    answer = parse(root)
    assert tuple(v["variant_title"] for v in answer.variants) == titles
    assert answer.title == name.replace("&amp;", "&")


def test_a_title_every_option_shares_names_none_of_them():
    root = group()
    for child in root["hasVariant"]:
        child["name"] = "Blue shoe - Garden Shop"
    ambiguous(root)
    for child, size in zip(root["hasVariant"], ("S", "M")):
        child["size"] = size
    assert [(v["variant_title"], v["options"][0]["value"]) for v in parse(root).variants] == [(None, "S"), (None, "M")]


@pytest.mark.parametrize("name", ["<b>Shoe</b>", "Shoe https://other.example", "x" * 256, "Sh\u200boe", "", None, 7])
def test_a_product_name_that_cannot_be_shown_is_bad_page_data(name):
    with pytest.raises(VerificationError, match="product_metadata_invalid"):
        parse(dict(group(), name=name))


def test_grouped_items_without_a_parent_are_listed():
    children = [{"@type": "Product", "sku": sku, "productID": sku, "name": name, "brand": {"name": "Example"},
                 "inProductGroupWithID": "set", "offers": dict(OFFER, sku=sku, price=price, url=URL)}
                for sku, name, price in (("a1", "Trowel", "5"), ("a2", "Fork", "7"))]
    extra = ('<meta property="product:retailer_item_id" content="set"><meta property="product:brand" content="Example">')
    answer = parse({"@context": "https://schema.org", "name": "Garden set", "children": children}, extra=extra)
    assert [(v["variant_id"], v["variant_title"], v["unit_price_minor"]) for v in answer.variants] == [
        ("a1", "Trowel", 500), ("a2", "Fork", 700)]
    assert answer.product_id is None and answer.item == ("a1", "a2")


def test_a_hostile_page_cannot_buy_minutes_of_copying():
    import time
    root = group()
    rows = []
    for i in range(read_choices.LIMIT):
        row = deepcopy(root["hasVariant"][0])
        row.update(sku=f"s{i}", name=f"Blue shoe - s{i}", url=f"{URL}?skuId=s{i}",
                   image=[f"https://{HOST}/{i}/{n}.jpg" for n in range(8)])
        rows.append(row)
    assert len(parse(dict(root, hasVariant=rows)).variants) == read_choices.LIMIT
    filler = {"@type": "Thing", "x": [[] for _ in range(50_000)]}
    started = time.process_time()
    ambiguous(dict(root, hasVariant=rows), filler)
    assert time.process_time() - started < 2  # Copying it fifty times took over three seconds.


def test_an_address_of_many_unfinished_fields_is_read_in_one_pass():
    from services.payment_orchestration.read_form_options import ADDRESS
    started = time.process_time()
    assert ADDRESS.findall("?dwvar_a" * 8_000) == []
    assert time.process_time() - started < 1  # Going to the end from every field takes several seconds.


def test_options_a_buyer_cannot_tell_apart_are_not_a_choice():
    root = group()
    for child in root["hasVariant"]:
        child["name"] = "Blue shoe"
    ambiguous(root)
    for child, size in zip(root["hasVariant"], ("S", "M")):
        child["size"] = size
    assert [v["options"] for v in parse(root).variants] == [[{"name": "Size", "value": "S"}], [{"name": "Size", "value": "M"}]]
    assert all(v["variant_title"] is None for v in parse(root).variants)


def test_the_list_is_bounded():
    root = group()
    child = root["hasVariant"][0]

    def sized(count):
        rows = []
        for i in range(count):
            row = deepcopy(child)
            row.update(sku=f"s{i}", name=f"Blue shoe - s{i}", url=f"{URL}?skuId=s{i}")
            rows.append(row)
        return dict(root, hasVariant=rows)

    assert len(parse(sized(read_choices.LIMIT)).variants) == read_choices.LIMIT
    ambiguous(sized(read_choices.LIMIT + 1))
    # The exact read keeps its own, larger bound.
    assert parse(sized(read_choices.LIMIT + 1), wanted="s3").item == "s3"


def test_a_single_product_is_still_one_item():
    assert parse(ITEM).item == ID
    # A group that lists one option sells one item. It is read exactly as if its ID had been sent.
    root = group()
    root["hasVariant"].pop(0)
    assert parse(root) == parse(root, wanted=ID) and parse(root).item == ID
    root["hasVariant"][0]["offers"]["priceCurrency"] = "EUR"
    ambiguous(root)
    assert parse(dict(ITEM, hasVariant=[])).item == ID


# ── option controls in the product's own form ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("form,control", [
    ('<form method="post" action="/cart.php" data-cart-item-add>', '<select name="attribute[90]"></select>'),
    ('<form method="post" action="/cart.php" data-cart-item-add>', '<input type="radio" name="attribute[90]" value="1"><input type="radio" name="attribute[90]" value="2">'),
    ('<form method="post" action="/cart.php" data-cart-item-add>', '<div data-product-attribute="swatch"></div>'),
    ('<form id="product_addtocart_form">', '<select name="super_attribute[93]"></select>'),
    ('<form id="add-to-cart-or-refresh">', '<select name="group[1]"></select>'),
])
def test_an_unchosen_option_in_the_product_form_is_not_answered_with_the_default(form, control):
    ambiguous(ITEM, extra=form + control + "</form>")
    # Markup kept for scripts is not on the page. A shadow root is.
    assert parse(ITEM, extra="<template><template></template>" + form + control + "</form></template>").item == ID
    ambiguous(ITEM, extra='<template shadowrootmode="open">' + form + control + "</form></template>")
    ambiguous(ITEM, extra="<template></template>" + form + control + "</form>")
    # Outside that form it is a filter, a review box or another product's card.
    assert parse(ITEM, extra=form + "</form><form>" + control + "</form>").item == ID
    assert parse(ITEM, extra=form + '<input type="hidden" name="attribute[90]" value="1"></form>').item == ID
    # An exact ID is answered as before.
    assert parse(ITEM, wanted=ID, extra=form + control + "</form>").item == ID
    # A group that lists one option does not close the choice either.
    root = group()
    root["hasVariant"].pop(0)
    ambiguous(root, extra=form + control + "</form>")
    assert parse(root, wanted=ID, extra=form + control + "</form>").item == ID


CART = '<form class="variations_form cart" method="post">'


@pytest.mark.parametrize("extra", [
    CART + '<select name="attribute_pa_size"><option value="">Choose</option><option value="s">S</option><option value="m">M</option></select></form>',
    # The one size left in stock is still one of several.
    CART + '<select name="attribute_pa_size"><option value="s">S</option><option value="m" disabled>M</option></select></form>',
    '<form id="product_addtocart_form"><div class="swatch-opt" data-role="swatch-options"></div></form>',
    '<div id="product"><select name="option[227]"><option value="1">S</option><option value="2">M</option></select></div>',
    '<form id="product-details-form"><select name="product_attribute_12"><option value="1">S</option><option value="2">M</option></select></form>',
    '<form><input type="radio" name="product_data[7][product_options][3]" value="1"><input type="radio" name="product_data[7][product_options][3]" value="2"></form>',
    '<form action="/cart/add"><select name="gift_size"><option value="1">1</option><option value="2">2</option></select></form>',
    '<form action="/cart/add"><select name="pack_quantity"><option value="6">6</option><option value="12">12</option></select></form>',
    '<form action="/cart/add"><select name="Region / Plug type"><option value="uk">UK</option><option value="eu">EU</option></select></form>',
    '<form action="/cart/add"><input type="checkbox" name="option[3][]" value="1"></form>',
    '<form action="/cart/add"><select name="items[0][id]"><option value="1">S</option><option value="2">M</option></select></form>',
    '<form action="/cart/add"><template x-for="s in sizes"><input type="radio" name="size" :value="s"><input type="radio" name="size"></template></form>',
    '<form action="/cart/add"><input type="radio" name="size" value="s"><template x-if="more"><input type="radio" name="size" :value="m"></template></form>',
    # One looped control stands for any number of them.
    '<form id="product_addtocart_form"><select name="super_attribute[93]"><option value="">Choose</option>'
    '<template x-for="i in o"><option :value="i.id"></option></template></select></form>',
    '<form action="/cart/add"><select name="size"><template x-for="s in sizes"><option :value="s"></option></template></select></form>',
    '<form action="/cart/add"><template x-for="s in sizes"><input type="radio" name="size" :value="s"></template></form>',
    '<form action="/cart/add"><template x-for="s in sizes"><input type="radio" :name="s.group" :value="s.id"></template></form>',
    # Sold out and shown first is still a choice, unlike a prompt.
    '<form action="/cart/add"><select name="size"><option value="s" disabled selected>S sold out</option><option value="m">M</option></select></form>',
    '<form action="/cart/add"><select name="Quantity / Size"><option value="1">1 S</option><option value="2">1 M</option></select></form>',
    '<form action="/cart/add"><select name="items[size]"><option value="s">S</option><option value="m">M</option></select></form>',
    '<form action="/cart/add"><select name="variant_id"><option value="1">S</option><option value="2">M</option></select></form>',
    '<form action="/cart/add"><select id="size"></select></form>',
    '<form class="basket"><input type="radio" name="size" value="s"><input type="radio" name="size" value="m"></form>',
    '<select form="product_addtocart_form" name="super_attribute[93]"></select><form id="product_addtocart_form"></form>',
    '<form id="add-to-cart"><form id="inner"></form><select name="group[1]"></select>',
    '<form id="add-to-cart"><form id="inner"><select name="group[1]"></select></form>',
])
def test_an_open_choice_is_seen_however_the_cart_form_writes_it(extra):
    ambiguous(ITEM, extra=extra)
    assert parse(ITEM, wanted=ID, extra=extra).item == ID


@pytest.mark.parametrize("extra", [
    '<form action="/cart/add"><select name="quantity"><option value="1">1</option><option value="2">2</option></select></form>',
    '<form action="/cart"><select name="shipping_country"><option value="US">US</option><option value="CA">CA</option></select></form>',
    '<form action="/cart/add"><select name="size"><option value="">Size</option><option value="one">One size</option></select></form>',
    '<form action="/cart/add"><input type="radio" name="size" value="one"><input type="text" name="note"></form>',
    '<form action="/cart/add"><input type="hidden" name="attribute_pa_size" value="s"><input type="hidden" name="option[3]" value="4"></form>',
    CART + '<select name="attribute_pa_size"><option value="" disabled>Choose</option><option disabled selected>Size</option><option value="s">S</option></select></form>',
    '<form id="add-to-cart-or-refresh"><select name="group[1]"><option value="1" selected>S</option></select></form>',
    '<form action="/cart/add"><input type="text" name="option[3]"><textarea name="option[4]"></textarea></form>',
    '<form action="/cart"><select name="items[3]"><option value="1">1</option><option value="2">2</option></select>'
    '<select name="updates[]"><option value="1">1</option><option value="2">2</option></select></form>',
    *(f'<form action="/cart/add"><select name="{name}"><option value="1">1</option><option value="2">2</option></select></form>'
      for name in ("quantity-seed-tray", "cart[tray][qty]", "quantity_5eabcde12", "quantity_wanted", "items[0][quantity]", "shippingMethod",
                   "shipping[state]", "subscription_interval", "deliveryFrequency", "gift_wrapping", "country_id")),
    *(f'<form action="/cart/add"><select name="size"><option value="{prompt}" disabled selected>Choose</option><option value="s">S</option></select></form>'
      for prompt in ("0", "-1", "default", "Choose a size", "select-size", "-- Select --", "* Please choose")),
    # A looped quantity or delivery plan, a prompt built by a script, and a shadow root, which is the page as it stands.
    '<form action="/cart/add"><select name="qty"><template x-for="n in 9"><option :value="n"></option></template></select>'
    '<template x-for="p in plans"><input type="radio" name="selling_plan" :value="p"></template></form>',
    '<form action="/cart/add"><select name="size"><template x-if="ask"><option value="">Choose</option></template><option value="s">S</option></select></form>',
    '<form action="/cart/add"><div><template shadowrootmode="open"><input type="radio" name="size" value="s"></template></div></form>',
    '<form action="/cart/add"><template x-if="a"><b>x</b></template><input type="radio" name="size" value="s"></form>',
    '<form action="/cart/add"><select name="productQty"><option value="1">1</option><option value="2">2</option></select>'
    '<select id="quantity_62f1a0b3c"><option value="1">1</option><option value="2">2</option></select></form>',
    '<form action="/cart/add"><input type="radio" name="purchase_option" value="once"><input type="radio" name="purchase_option" value="sub">'
    '<input type="radio" name="selling_plan" value="1"><input type="radio" name="selling_plan" value="2"></form>',
    '<form action="/search"><select name="size"><option value="s">S</option><option value="m">M</option></select></form>',
    '<form action="/cart.php" data-cart-item-add-from-card><select name="attribute[1]"></select></form>',
    '<form action="/cart/add"></form><select name="sort"><option value="a">A</option><option value="b">B</option></select>',
])
def test_a_control_that_chooses_no_item_does_not_hide_a_single_product(extra):
    assert parse(ITEM, extra=extra).item == ID


# ── choices that a platform marks as its own, outside every form ─────────────────────────────────────────────────

def vtex(*values, option="color"):
    """The buttons of VTEX's public `SKUSelector` component."""
    side = "vtex-store-components-3-x-"
    return (f'<div class="{side}skuSelectorSubcontainer {side}skuSelectorSubcontainer--{option} flex flex-column mb7">'
            + "".join(f'<div role="button" tabindex="0" class="{side}skuSelectorItem {side}skuSelectorItem--{v} '
                      f'{side + "skuSelectorItem--selected " if not i else ""}relative di pointer valueWrapper">'
                      f'<div class="{side}skuSelectorInternalBox"><div class="{side}skuSelectorItemTextValue">{v}</div></div></div>'
                      for i, v in enumerate(values)) + "</div>")


def salesforce(option, *values, tag="button"):
    if tag == "select":
        return (f'<div class="row" data-attr="{option}"><select class="custom-select select-{option}" id="{option}-1"><option value="/v?x=">Select</option>'
                + "".join(f'<option value="/v?{option}={v}" data-attr-value="{v}">{v}</option>' for v in values) + "</select></div>")
    return (f'<div class="row" data-attr="{option}">' + "".join(
        f'<button class="{option}-attribute" data-url="/v?{option}={v}"><span data-attr-value="{v}" class="swatch-value"></span></button>'
        for v in values) + "</div>")


OWN = {
    "salesforce buttons": salesforce("color", "red", "blue"),
    "salesforce list": salesforce("size", "S", "M", tag="select"),
    "one color, two sizes": salesforce("color", "red") + salesforce("size", "S", "M", tag="select"),
    "vtex buttons": vtex("red", "blue"),
    "vtex, one color and two sizes": vtex("red") + vtex("s", "m", option="size"),
    "vtex without names": '<div class="x-skuSelectorItem"></div><div class="x-skuSelectorItem"></div>',
    "cafe24 list": '<select option_product_no="12" id="product_option_id1" name="option1" class="ProductOption0">'
                   '<option value="*">- Choose -</option><option value="A">S</option><option value="B">M</option></select>',
    "cafe24 buttons": '<ul option_product_no="12" class="ec-product-button"><li option_value="A">S</li><li option_value="B">M</li></ul>',
    "cafe24 script": "<script>var option_type = 'T'; var has_option = 'T';</script>",
    "squarespace list": '<select data-variant-option-name="Size"><option value="">Select Size</option><option value="S">S</option>'
                        '<option value="M">M</option></select>',
    "volusion radio": '<form action="/ProductDetails.asp"><input type="radio" name="RADIO___AB-1___3" value="1">'
                      '<input type="radio" name="RADIO___AB-1___3" value="2"></form>',
    # The option's own field, whatever word the product's code holds.
    "volusion code with another word": '<select name="SELECT___COUNTRY___3"><option value="1">S</option>'
                                       '<option value="2">M</option></select>',
    "salesforce addresses": '<select class="select-size"><option value="/v?dwvar_007_size=S">S</option>'
                            '<option value="/v?dwvar_007_size=M">M</option></select>',
    # The address of the chosen one takes the choice back.
    "salesforce swatches": '<ul class="swatches color"><li><a class="swatchanchor" href="/v?pid=007&amp;dwvar_007_color=">Red</a></li>'
                           '<li><a class="swatchanchor" href="/v?pid=007&amp;dwvar_007_color=blue">Blue</a></li></ul>',
    "salesforce swatches in a list of another name": '<ul><li><a class="swatchanchor">Red</a></li><li><a class="swatchanchor">Blue</a></li></ul>',
    "a card that the page never closes": '<div class="product-tile"><div>' + salesforce("size", "S", "M"),
    "one of each, then two": salesforce("color", "red") + '<div data-attr-value="blue"></div><div data-attr-value="green"></div>',
    "a numbered cafe24 list": '<ol option_product_no="12"><li option_value="A">S</li></ol>',
    "volusion box": '<form action="/ProductDetails.asp"><input type="checkbox" name="CHECKBOX___AB-1___3" value="1"></form>',
    "volusion box with a code of its own": '<form action="/ShoppingCart.asp"><input type="checkbox" name="CHECKBOX___A B___3" value="1"></form>',
    "salesforce fields": '<div data-attr="size"><input type="radio" data-attr-value="S"><input type="radio" data-attr-value="M"></div>',
    "after another product's card": '<div class="product-tile"><div></div><a></a></div>' + salesforce("size", "S", "M"),
    "after a card that need not be closed": '<ul><li class="product-tile"><b></b></ul>' + salesforce("size", "S", "M"),
    "in a part of the page with a similar name": '<div class="product-summary">' + salesforce("size", "S", "M") + '</div>',
    "in a list of cards": '<div class="product-tiles product-tile-list">' + salesforce("size", "S", "M") + '</div>',
    "volusion list": '<select name="SELECT___AB-1___3"><option value="1">S</option><option value="2">M</option></select>',
}


@pytest.mark.parametrize("extra", OWN.values(), ids=OWN)
def test_a_choice_that_the_platform_marks_is_open_wherever_it_stands(extra):
    ambiguous(ITEM, extra=extra)
    assert parse(ITEM, wanted=ID, extra=extra).item == ID
    if "<script" not in extra:
        assert parse(ITEM, extra="<template>" + extra + "</template>").item == ID


@pytest.mark.parametrize("extra", [
    salesforce("color", "red") + salesforce("size", "S", tag="select"),
    '<select><option value="/v?dwvar_007_size=S">S</option></select><select><option value="/v?dwvar_007_color=red">Red</option></select>',
    '<select><option value="/v?dwvar_007_size=S">S</option><option value="/v?dwvar_007_size=S&amp;pid=1">S</option></select>',
    # The same buttons for a phone and for a desk.
    salesforce("color", "red") + salesforce("color", "red"),
    vtex("red") + vtex("s", option="size"),
    vtex("red") + vtex("red"),
    # Only the picture and the text of one button.
    '<div class="x-skuSelectorItem--red x-skuSelectorItem x-skuSelectorItemImage"><img class="x-skuSelectorItemImageValue"></div>',
    "<script>var has_option = 'F'; var note = \"has_option\";</script>",
    "<p>var has_option = 'T';</p>",
    '<select data-variant-option-name="Size"><option value="S">S</option></select>',
    # One color and one size, both chosen. Each address keeps the other one.
    '<ul class="swatches color"><li><a class="swatchanchor" href="/v?dwvar_007_size=S&amp;dwvar_007_color=">Red</a></li></ul>'
    '<ul class="swatches size"><li><a class="swatchanchor" href="/v?dwvar_007_size=&amp;dwvar_007_color=red">S</a></li></ul>',
    '<a class="swatchanchor" href="/v">Red</a><a class="swatchanchor" href="/v">M</a>',
    '<ul><a class="swatchanchor" href="/v">Red</a></ul><a class="swatchanchor" href="/v">Blue</a>',
    '<ul><li class="product-tile"><img class="product-tile-image"></li></ul>' + salesforce("size", "S"),
    '<div class="vtex-product-summary-2-x-element"><img class="vtex-product-summary-2-x-imageNormal">'
    + salesforce("size", "S", "M") + "</div>",
    '<div data-attr="color"><b data-attr-value="1"></b></div><b data-attr-value="2"></b>',
    '<ul><li class="product-tile"><i></i>' + salesforce("size", "S", "M") + '</li></ul>',
    '<fieldset data-variant-option-name="Size"><input type="radio" value="S"></fieldset>',
    "<select><option value='/v?dwvar_007_size='>Size</option><option value='/v?dwvar_007_size=S'>S</option></select>",
    '<a href="/v?dwvar_007_color=red">Red</a><a href="/v?dwvar_007_color=blue">A blue shoe on another page</a>',
    # Another product's card, and Cafe24's own word that this product has no options.
    '<div class="grid"><div class="product-tile" data-pid="8"><div></div>' + salesforce("color", "red", "blue") + '</div></div>',
    '<section class="vtex-product-summary-2-x-container"><img><div></div>' + vtex("red", "blue") + '</section>',
    "<script>var has_option = 'F';</script>" + OWN["cafe24 list"],
    OWN["cafe24 buttons"] + "<script>has_option = \"F\"</script>",
    '<div data-attr="tab"><a>One</a></div><div data-attr="tab2"><a>Two</a></div>',
    '<input type="hidden" name="SELECT___AB-1___3" value="1">',
])
def test_one_value_of_each_option_leaves_nothing_to_choose(extra):
    assert parse(ITEM, extra=extra).item == ID


# ── one item ID for read, prepare and start ──────────────────────────────────────────────────────────────────────

BC = "https://shop.example.org/seed-tray/"
BC_ITEM = {"@context": "https://schema.org/", "@type": "Product", "name": "Seed Tray", "sku": "A_00-9", "url": BC,
           "brand": {"@type": "Brand", "name": "Garden"},
           "offers": {"@type": "Offer", "price": "1.25", "priceCurrency": "USD", "availability": "https://schema.org/InStock", "url": BC}}
BC_FORM = ('<form data-cart-item-add method="post" action="/cart.php"><input type="hidden" name="action" value="add">'
           '<input type="hidden" name="product_id" value="15"/><input type="text" name="qty[]" value="1"></form>')


NATIVE = '<meta name="generator" content="BigCommerce">'


def bigcommerce(form=BC_FORM, item=BC_ITEM, extra="", native=NATIVE):
    return (native + f'<link rel="canonical" href="{BC}"><meta property="og:type" content="product"><meta property="og:url" content="{BC}">'
            f'<script type="application/ld+json">{json.dumps(item)}</script>{form}{extra}').encode()


def test_the_read_answers_with_the_id_that_prepare_takes():
    # Prepare's own parser accepts the form's product ID and refuses the SKU.
    native = bigcommerce()
    assert links._page_item(native, BC, "15")[:4] == ("bigcommerce", "Seed Tray", "Garden", 125)
    with pytest.raises(VerificationError, match="variant_mismatch"):
        links._page_item(native, BC, "A_00-9")
    for wanted, requested in ((None, None), ("15", None), ("A_00-9", "A_00-9")):
        facts = reader.page_facts(native, BC, wanted)
        assert (facts.item, facts.requested, facts.minor) == ("15", requested, 125)
        assert facts.product_id == "A_00-9"  # Both IDs reach the exclusion check.
        assert facts.listed == "A_00-9"
    with pytest.raises(VerificationError, match="variant_mismatch"):
        reader.page_facts(native, BC, "other")


def test_a_form_id_is_used_only_when_the_page_proves_it_is_this_item():
    for raw in (bigcommerce(BC_FORM + BC_FORM.replace('"15"', '"16"')), bigcommerce(BC_FORM.replace('"15"', '"abc"')),
                bigcommerce(item={**BC_ITEM, "offers": {k: v for k, v in BC_ITEM["offers"].items() if k != "url"}})):
        assert reader.page_facts(raw, BC, "A_00-9").item == "A_00-9"
        with pytest.raises(ValueError):
            reader.page_facts(raw, BC, "15")
    # The product's own form lacks the theme's marker and another product's form has it, or nothing says that this
    # store is one whose form ID prepare takes. Prepare refuses both, so the read never offers the form's ID.
    upsell = BC_FORM.replace(" data-cart-item-add", "") + BC_FORM.replace('"15"', '"16"')
    for raw in (bigcommerce(upsell), bigcommerce(native="")):
        assert [reader.page_facts(raw, BC, wanted).item for wanted in (None, "A_00-9")] == ["A_00-9"] * 2
        for listed in ("15", "16"):
            with pytest.raises(VerificationError):
                links._page_item(raw, BC, listed)
    # A theme can name its platform only at the end of the page. The item's own printed SKU is still its SKU.
    late = (bigcommerce(native="", extra='<div itemscope itemtype="http://schema.org/Product"><dd itemprop="sku">{}</dd></div>')
            + b'<script src="https://cdn11.bigcommerce.com/s-x/stencil/theme.js"></script>')
    assert links._page_item(late.replace(b"{}", b"A_00-9"), BC, "15")[3] == 125
    assert [reader.page_facts(late.replace(b"{}", b"A_00-9"), BC, wanted).item for wanted in (None, "A_00-9", "15")] == ["15"] * 3
    for wanted in (None, "A_00-9", "15"):
        with pytest.raises(ValueError):
            reader.page_facts(late.replace(b"{}", b"A_00-8"), BC, wanted)
    # A theme that prints the form's ID there was always readable by that ID, and only by it.
    assert reader.page_facts(late.replace(b"{}", b"15"), BC, "15").item == "15"
    for wanted in (None, "A_00-9"):
        with pytest.raises(ValueError):
            reader.page_facts(late.replace(b"{}", b"15"), BC, wanted)
    # An option is still open: the form's ID is the whole product, not the SKU that was asked for.
    options = bigcommerce(BC_FORM.replace("</form>", '<select name="attribute[9]"></select></form>'))
    assert reader.page_facts(options, BC, "A_00-9").item == "A_00-9"
    # Prepare takes no item from a page that describes the product twice. The read then keeps the page's own SKU.
    twice = bigcommerce(extra='<div itemscope itemtype="http://schema.org/Product"><meta itemprop="sku" content="{}"></div>')
    assert reader.page_facts(twice.replace(b"{}", b"A_00-9"), BC, None).item == "A_00-9"
    with pytest.raises(ValueError):
        reader.page_facts(twice.replace(b"{}", b"A_00-9"), BC, "15")
    with pytest.raises(ValueError):
        reader.page_facts(twice.replace(b"{}", b"A_00-8"), BC, None)


def test_a_variable_catalog_product_is_open_and_not_bad_data():
    doc = {"id": 123, "name": "Tray", "permalink": f"https://{HOST}/product/tray/", "type": "variable", "has_options": True,
           "variations": [{"id": 124}], "is_in_stock": True, "prices": {}}
    for product in (doc, {**doc, "type": "simple"}, {**doc, "variations": []}):
        with pytest.raises(VerificationError, match="product_ambiguous"):
            reader.woo_facts(json.dumps(product), doc["permalink"], None)
    with pytest.raises(ValueError) as exc:
        reader.woo_facts(json.dumps(doc), doc["permalink"], "123")
    assert not isinstance(exc.value, VerificationError)  # Its parent ID names no option.


# ── the Shopify catalog read ─────────────────────────────────────────────────────────────────────────────────────

SHOP_URL = f"https://{HOST}/products/new-shade"


def shopify(count=2, more=False, **changes):
    nodes = [{"id": f"gid://shopify/ProductVariant/{i}", "title": f"Shade {i}", "availableForSale": i % 2 == 1,
              "currentlyNotInStock": False,
              "price": {"amount": f"{i}.50", "currencyCode": "USD"}, "selectedOptions": [{"name": "Shade", "value": str(i)}]}
             for i in range(1, count + 1)]
    return {"shop": {"id": "gid://shopify/Shop/1", "name": "Shop", "primaryDomain": {"host": HOST}},
            "localization": {"country": {"isoCode": "US", "currency": {"isoCode": "USD"}}},
            "product": {"id": "gid://shopify/Product/9", "handle": "new-shade", "title": "Lip colour", "vendor": "Garden",
                        "onlineStoreUrl": SHOP_URL, "availableForSale": True, "requiresSellingPlan": False,
                        "variants": {"pageInfo": {"hasNextPage": more}, "nodes": nodes}, **changes}}


@pytest.fixture
def store(monkeypatch):
    state = SimpleNamespace(data=shopify(), fetch=AsyncMock(), seller=AsyncMock(), exclusion=AsyncMock())
    state.fetch.side_effect = lambda *a: (state.data, 1)
    monkeypatch.setattr(reader.live, "_fetch", state.fetch)
    monkeypatch.setattr(reader.live, "_public_host", lambda *a, **k: True)
    monkeypatch.setattr(reader.live, "_index_exclusion", state.exclusion)
    monkeypatch.setattr(reader.policy, "require_seller", state.seller)
    monkeypatch.setattr(reader.policy, "eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(reader, "enabled", lambda agent: True)
    monkeypatch.setattr(reader, "_catalog", AsyncMock(return_value=None))
    monkeypatch.setattr(reader.live, "market_currency", lambda market: "USD")

    async def read(variant=None, url=SHOP_URL):
        fields = {"variant_id"} if variant else set()
        return await reader.read(SimpleNamespace(
            merchant_domain=HOST, product_url=url, variant_id=variant, market_country="US", quantity=1,
            model_fields_set=fields), "agent")

    async def reason(*args, **kwargs):
        with pytest.raises(PurchaseRefused) as exc:
            await read(*args, **kwargs)
        return exc.value.verification_reason

    state.read, state.reason = read, reason
    return state


async def test_several_variants_are_a_list_and_one_is_an_item(store):
    answer = await store.read()
    assert answer == {"product_options": {
        "merchant_domain": HOST, "product_url": SHOP_URL, "market": "US", "source": "shopify",
        "product_name": "Lip colour", "currency": "USD", "variants": [
            {"variant_id": "1", "variant_title": "Shade 1", "options": [{"name": "Shade", "value": "1"}],
             "unit_price_minor": 150, "currency": "USD", "available": True},
            {"variant_id": "2", "variant_title": "Shade 2", "options": [{"name": "Shade", "value": "2"}],
             "unit_price_minor": 250, "currency": "USD", "available": False}]}}
    assert store.fetch.await_count == 1
    assert store.seller.await_count >= 1 and store.exclusion.await_count == 1
    assert store.exclusion.await_args.args[2] == ("1", "2")  # The index is asked about every option shown.
    store.data = shopify(1)
    assert (await store.read())["product_read"]["variant_id"] == "1"


async def test_only_one_in_stock_is_still_the_buyers_choice(store):
    store.data = shopify(2)
    assert [v["available"] for v in (await store.read())["product_options"]["variants"]] == [True, False]


async def test_an_option_the_store_would_send_later_is_not_shown_as_in_stock(store):
    """Shopify still sells a backordered option. Prepare refuses it, so the list must not offer it as available."""
    first, second = store.data["product"]["variants"]["nodes"]
    first["currentlyNotInStock"] = second["currentlyNotInStock"] = False
    second["availableForSale"] = True
    assert [v["available"] for v in (await store.read())["product_options"]["variants"]] == [True, True]
    second["currentlyNotInStock"] = True
    assert [v["available"] for v in (await store.read())["product_options"]["variants"]] == [True, False]
    assert (await store.read("2"))["product_read"]["available"] is False
    assert (await store.read("1"))["product_read"]["available"] is True


def test_every_list_of_options_asks_what_is_only_sold_for_later():
    for query in (reader.live._OPTIONS_QUERY, reader.live._MARKET_QUERY):
        options = query[query.index("variants(first: 50)"):]
        assert "availableForSale currentlyNotInStock" in options[:options.index("price")]


async def test_a_wrong_or_unlisted_id_names_its_reason(store):
    assert (await store.read("2"))["product_read"]["observed_price_minor"] == 250
    assert await store.reason("3") == "variant_mismatch"
    store.data = shopify(50, more=True)
    # The list goes on: not "every option", and an ID that is not on this page is not proved absent.
    assert await store.reason() == "product_ambiguous"
    assert await store.reason("51") == "product_ambiguous"
    assert (await store.read("50"))["product_read"]["variant_id"] == "50"


async def test_an_option_the_catalog_reader_left_out_is_never_missing_in_silence(store):
    for node in store.data["product"]["variants"]["nodes"]:
        node["selectedOptions"].append({"name": "Size", "value": "10\u200bml"})
    assert "product_options" in await store.read()  # The variant's own title still tells the two apart.
    store.data["product"]["variants"]["nodes"][0]["title"] = None
    assert await store.reason() == "product_ambiguous"


async def test_a_trailing_slash_page_without_a_shopify_answer_is_read_as_a_page(store, monkeypatch):
    from services.payment_orchestration.storefront_contract import unverified
    body = b"<html>page</html>"
    page = AsyncMock(return_value=SimpleNamespace(body=body, currency=None, cached_at=None))
    monkeypatch.setattr(reader.pages, "read_html", page)
    monkeypatch.setattr(reader, "page_facts", lambda *a: reader.Facts("Tray", "15", 125, True, ("Garden",)))
    for code in ("store_response_invalid", "store_timeout"):
        store.fetch.side_effect = unverified(code)
        assert (await store.read("15", SHOP_URL + "/"))["product_read"]["source"] == "structured_page"
        assert await store.reason("15") == code  # Shopify's own address: as before.
    # A reset connection, and a store that has no such product at that address, say nothing about this page either.
    store.fetch.side_effect = httpx.ReadError("reset")
    assert (await store.read("15", SHOP_URL + "/"))["product_read"]["variant_id"] == "15"
    assert await store.reason("15") == "store_response_invalid"
    store.fetch.side_effect = lambda *a: ({**shopify(), "product": None}, 1)
    assert (await store.read("15", SHOP_URL + "/"))["product_read"]["variant_id"] == "15"
    assert await store.reason("15") == "product_metadata_invalid"
    # Its own answer about this product is final.
    store.fetch.side_effect = lambda *a: (shopify(), 1)
    assert await store.reason("15", SHOP_URL + "/") == "variant_mismatch"
    for refusal in (unverified("store_response_too_large"), PurchaseRefused("seller_excluded")):
        store.fetch.side_effect = refusal
        with pytest.raises(PurchaseRefused):
            await store.read("15", SHOP_URL + "/")


async def test_a_trailing_slash_is_the_same_shopify_page(store):
    answer = (await store.read("1", SHOP_URL + "/"))["product_read"]
    assert answer["product_url"] == SHOP_URL + "/" and store.fetch.await_args.args[2] == "new-shade"


async def test_the_seller_check_is_asked_about_every_id_of_what_is_shown(store, monkeypatch):
    async def asked(facts, wanted=None):
        store.exclusion.reset_mock()
        monkeypatch.setattr(reader, "_observe", AsyncMock(return_value=(facts, "structured_page")))
        await store.read(wanted)
        return [call.args[2:4] for call in store.exclusion.await_args_list]

    # One item under two IDs: the index may know either one, as a product or as a SKU.
    both = ("15", "A_00-9")
    for wanted, requested in ((None, None), ("15", None), ("A_00-9", "A_00-9")):
        facts = reader.Facts("Seed Tray", "15", 125, True, ("Garden",), "A_00-9", requested=requested, listed="A_00-9")
        assert await asked(facts, wanted) == [(both, both)]
    assert await asked(reader.Facts("Tray", "7", 125, True, ("Garden",), "p", additional_ids=("q",))) == [("7", "p"), ("7", "q")]
    # Items that a page groups have no parent product. An exact read of one asks about its own ID as a product.
    pair = ({"variant_id": "a1"}, {"variant_id": "a2"})
    assert await asked(read_choices.Choices("Kit", pair, ("Garden",))) == [(("a1", "a2"), ("a1", "a2"))]
    assert await asked(read_choices.Choices("Tray", pair, ("Garden",), "p")) == [(("a1", "a2"), "p")]


async def test_the_pages_offers_are_matched_by_the_listed_sku_unless_the_caller_named_the_item(store, monkeypatch):
    named = []
    monkeypatch.setattr(reader.promotion_preview, "listed_as", named.append)
    body, url = bigcommerce().replace(b"shop.example.org", HOST.encode()), BC.replace("shop.example.org", HOST)
    monkeypatch.setattr(reader.pages, "read_html", AsyncMock(return_value=SimpleNamespace(body=body, currency=None, cached_at=None)))
    for wanted, seen in ((None, ["A_00-9"]), ("A_00-9", ["A_00-9"]), ("15", [])):
        named.clear()
        assert (await store.read(wanted, url))["product_read"]["variant_id"] == "15"
        assert named == seen


@pytest.mark.parametrize("known_as", ["15", "A_00-9"])
@pytest.mark.parametrize("wanted, existing", [("15", False), (None, False), ("15", True)])
async def test_prepare_asks_about_both_ids_of_one_item(monkeypatch, known_as, wanted, existing):
    monkeypatch.setenv("AGENPAZ_GUEST_CART_ENABLED", "1")
    monkeypatch.delenv("AGENPAZ_BROWSER_CART_MODE", raising=False)
    monkeypatch.setattr(links, "enabled", lambda platform: True)
    monkeypatch.setattr(links, "_require_evidence_storage", AsyncMock())
    monkeypatch.setattr(links.store_fetch_budget, "spend", AsyncMock())
    monkeypatch.setattr(links, "_get", AsyncMock(return_value=(bigcommerce(), int(time.time()))))
    monkeypatch.setattr(links.live, "any_item", lambda: True)
    monkeypatch.setattr(links.live, "_public_host", lambda *a, **kw: True)
    monkeypatch.setattr(links.policy, "require_seller", AsyncMock())
    calls = []

    async def exclusion(store, handle, variant, product, **kwargs):
        calls.append((variant, product, kwargs["worker"]))
        if known_as in variant and known_as in product:
            raise PurchaseRefused("seller_excluded")

    monkeypatch.setattr(links.live, "_index_exclusion", exclusion)
    platform = {"original_platform": "bigcommerce", "existing": True} if existing else {}
    with pytest.raises(PurchaseRefused, match="seller_excluded"):
        await links.select("shop.example.org", BC, wanted, 1, discover=wanted is None, **platform)
    assert calls == [(("15", "A_00-9"), ("15", "A_00-9"), existing)]


@pytest.mark.parametrize("path, product", [
    ("/products/basket-tote", True), ("/products/order-book/", True), ("/products/order_of-the-phoenix", True), ("/products/Basket-Tote", False), ("/products/addto-cart", False), ("/products/tray", True),
    ("/products/profile-sneaker", True), ("/products/cart-add", False), ("/products/checkout-now", False), ("/products/order-1234", False), ("/products/2024-planner", True), ("/products/add_to_cart", False),
    ("/products/basket", False), ("/products/orders/", False), ("/products/user", False), ("/products/-", False), ("/products/", False),
    ("/en-us/products/tray", False), ("/products/tray/checkout", False), ("/products/tray?x=1", False), ("/cart/basket-tote", False),
])
def test_a_product_name_may_hold_an_action_word_and_is_never_only_that(path, product):
    assert links.product_handle(path) is product


async def test_a_product_named_after_a_basket_is_read_and_a_cart_action_is_not(store, monkeypatch):
    url = f"https://{HOST}/products/basket-tote"
    store.data = shopify(1, handle="basket-tote", onlineStoreUrl=url)
    assert (await store.read(url=url))["product_read"]["variant_id"] == "1"
    store.fetch.reset_mock()
    for handle in ("cart-add", "checkout-now", "basket"):
        with pytest.raises(PurchaseRefused, match="invalid_request"):
            await store.read(url=f"https://{HOST}/products/{handle}")
    store.fetch.assert_not_awaited()
    # A store that is not Shopify is not asked for such a page: prepare would refuse it.
    page = AsyncMock()
    monkeypatch.setattr(reader.pages, "read_html", page)
    store.fetch.side_effect = reader.live.StorefrontApiAbsent("row_variant_unverified")
    assert await store.reason(url=url) == "checkout_disabled"
    assert await store.reason("SKU-1", url=url) == "checkout_disabled"
    # An outage is an outage, with or without a slash at the end.
    store.fetch.side_effect = links.unverified("store_response_invalid")
    assert await store.reason(url=url) == await store.reason(url=url + "/") == "store_response_invalid"
    page.assert_not_awaited()


async def test_an_excluded_seller_gets_no_list(store):
    store.exclusion.side_effect = PurchaseRefused("seller_excluded")
    with pytest.raises(PurchaseRefused, match="seller_excluded"):
        await store.read()


async def test_a_dated_page_list_carries_its_age(store, monkeypatch):
    choices = read_choices.Choices("Tray", ({"variant_id": "7"}, {"variant_id": "8"}), ("Garden",), "p",
                                   cached_at=int(time.time()) - 60)
    monkeypatch.setattr(reader, "_observe", AsyncMock(return_value=(choices, "structured_page")))
    assert (await store.read())["product_options"]["observation_age_seconds"] in (60, 61)


async def test_the_second_id_is_named_when_the_caller_sent_the_sku(store, monkeypatch):
    facts = reader.Facts("Seed Tray", "15", 125, True, ("Garden",), "A_00-9", requested="A_00-9")
    monkeypatch.setattr(reader, "_observe", AsyncMock(return_value=(facts, "structured_page")))
    answer = (await store.read("A_00-9"))["product_read"]
    assert (answer["variant_id"], answer["requested_variant_id"]) == ("15", "A_00-9")
    monkeypatch.setattr(reader, "_observe", AsyncMock(return_value=(
        reader.Facts("Seed Tray", "15", 125, True, ("Garden",), "A_00-9"), "structured_page")))
    assert "requested_variant_id" not in (await store.read())["product_read"]
