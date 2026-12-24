"""What counts as an open choice on a product page: each sign that asks something else stands here beside a real choice
of the same shape. Every page here is made up."""
import logging
import time
from unittest.mock import AsyncMock

import pytest

from services.payment_orchestration import product_read as reader, read_own_id, storefront_links as links
from services.payment_orchestration.storefront_contract import VerificationError
from test_read_product_graph import ID, URL
from test_url_reads_without_id import HOST, SHARED, STRUCTURED, beside, page, parsed, why

CART = '<form action="/cart/add" method="post"><input name="quantity" value="1"><button name="add">Add to cart</button></form>'


def radios(name, *values):
    return "".join(f'<input type="radio" name="{name}" value="{v}">' for v in values)


def pick(attrs, *values, prompt=""):
    return f"<select {attrs}>" + prompt + "".join(f'<option value="{v}">{v}</option>' for v in values) + "</select>"


def sold(extra):
    return page(STRUCTURED, canonical=SHARED, extra=extra)


def refused(extra):
    """The read and prepare without an ID both refuse, and the strict check gives no ID."""
    assert why(beside(extra)) == "product_ambiguous" and read_own_id.find(parsed(beside(extra))) is None
    with pytest.raises(VerificationError, match="product_ambiguous"):
        links._discovered_id(sold(extra), SHARED, False)


def answered(extra):
    assert read_own_id.find(parsed(beside(extra))) == ID
    assert reader.page_facts(beside(extra), URL, None) == reader.page_facts(beside(extra), URL, ID)
    assert links._discovered_id(sold(extra), SHARED, False) == ID


SLOT = '<div class="yCmsContentSlot page-details-variants-select add-to-cart-slot">'
WRAPPED = SLOT + '<div class="yComponentWrapper page-details-variants-select-component">'
CAFE = '<select option_product_no="12" id="product_option_id1" name="option1"><option value="*">- Choose -</option>' \
       '<option value="A">Plain</option><option value="B">Boxed</option></select>'
# What asks something else, and a real choice of the same shape.
PAIRS = {
    "an empty list of currencies": (pick('class="form-control__select" aria-label="Display prices in:"'),
                                    pick('class="form-control__select" aria-label="Size:"')),
    "a list of currencies": (pick('aria-label="Display prices in:"', "USD", "EUR"), pick('aria-label="Display:"', "Wood", "Metal")),
    "currencies under a text": ("<p>Our size chart</p><p>Display prices in:</p>" + pick(""), "<p>Display prices in: USD</p><p>Choose your size</p>" + pick("")),
    "a newsletter": (radios("newsletter_block", "newsletter_subscribe", "newsletter_unsubscribe"), radios("color_block", "red", "blue")),
    "a newsletter under another name": (radios("product_newsletter_id", "yes", "no"), radios("product_wood_id", "small", "large")),
    "how it comes": (radios("delivery-option", "storeId", "Standard_Ground"), radios("delivery-option", "email", "Standard_Mail")),
    "where it is picked up": (radios("pickup", "Pick up", "Ship to home"), radios("pickup", "Humbucker", "Single coil")),
    "a price alarm": (radios("wishlist_product[price_notification]", "any-change", "any-drop", "at-price"),
                      radios("wedding_product[price_engraving]", "any-change", "any-drop", "at-price")),
    "the consent of the buyer": (radios("gdpr_consent", "1", "0"), radios("gold_accent", "1", "0")),
    "cookies": (radios("cookie-consent", "all", "few"), radios("cookie", "oat", "nut")),
    "a payment": (radios("payment_method", "card", "bank"), radios("print_method", "ink", "thread")),
    "the shop's currency": (pick('name="customerCurrency"', "1", "2"), pick('name="customerMetal"', "1", "2")),
    "the sort of its reviews": (pick('name="review_sort"', "1", "2"), pick('name="wood_kind"', "1", "2")),
    "the stars of a review": (pick('name="revrating"', "1", "2"), pick('name="revgrating"', "1", "2")),
    "a country": (pick('name="country" aria-label="Your place"', "US", "CA"), pick('name="origin" aria-label="Your place"', "Kenya", "Peru")),
    "a region": (pick('name="region"', "US", "EU"), pick('name="option1" aria-label="Region"', "US", "EU")),
    "a list of another product": ("<script>var has_option = 'F';</script>" + CAFE, "<script>var has_option = 'T';</script>" + CAFE),
}


@pytest.mark.parametrize("cart", ["", CART], ids=["no cart form", "a cart form"])
@pytest.mark.parametrize("other", [p[0] for p in PAIRS.values()], ids=PAIRS)
def test_a_control_that_asks_something_else_is_no_choice(other, cart):
    answered(cart + other)


@pytest.mark.parametrize("real", [p[1] for p in PAIRS.values()], ids=PAIRS)
def test_a_real_choice_of_the_same_shape_is_one(real):
    refused(real)
    assert read_own_id.find(parsed(beside(CART + real))) is None
    # In the cart form it always was.
    if "has_option" not in real:
        refused('<form action="/cart/add">' + real + "</form>")


@pytest.mark.parametrize("real", [
    # The price on the page is one of several, or the item is.
    radios("payment_plan", "full", "3-monthly"), radios("payment_option", "full", "deposit"), radios("price_category", "adult", "child"),
    radios("delivery_method", "Print at home", "Ship by mail"), radios("delivery_option", "Ship assembled", "Ship flat packed"),
    radios("pickups", "Standard PAF", "Standard P90"), radios("gdpr_flag", "1", "0"), pick('name="wood_sort"', "1", "2"),
    # The label of a list tells less than its own name. Without one, only the words over the currencies count.
    pick('aria-label="Quantity"', "v1", "v2"), pick('id="bundle" aria-label="Quantity"', "v1", "v2"), pick('id="plan" aria-label="Payment"', "a", "b"),
    pick('name="tea" aria-label="Country"', "Kenya", "Peru"), pick('id="metal" aria-label="Display prices in:"', "1", "2"),
    pick('aria-label="Display prices in:" title="Metal"', "1", "2"), radios("customer_category", "adult", "child"),
    pick('name="category" aria-label="Size"', "1", "2"), pick('name="wood"'), pick('name="delivery"'),
    # The words over one list are not the next one's.
    "<p>Display prices in:</p>" + pick("") + pick("", "oak", "ash"),
])
def test_a_doubt_is_a_choice_for_the_strict_check(real):
    for extra in (real, CART + real, CART + "<form>" + real + "</form>"):
        assert read_own_id.find(parsed(beside(extra))) is None and why(beside(extra))


@pytest.mark.parametrize("cart", ["", CART], ids=["no cart form", "a cart form"])
def test_the_words_over_the_currencies_say_so_in_a_few_ways(cart):
    for words in ("Display prices in", "Show prices in:", "View all prices in", "See price in :"):
        for control in (pick(f'aria-label="{words}"', "1", "2"), f"<p>{words}</p>" + pick("", "1", "2")):
            answered(cart + control)
    for words in ("Display prices in wood", "Prices in:", "Show all"):
        assert controls(pick(f'aria-label="{words}"', "1", "2")).several


@pytest.mark.parametrize("cart", ["", CART], ids=["no cart form", "a cart form"])
def test_the_place_for_the_options_is_no_option(cart):
    for place in (SLOT, WRAPPED):
        answered(cart + place + "</div></div>")
        for control in ('<div class="variant-selector"></div>', '<span class="swatch"></span>', '<b class="page-details-variants-select-box"></b>'):
            assert read_own_id.find(parsed(beside(cart + place + control + "</div></div>"))) is None


# ── a shop system that draws each option in a box of its own ─────────────────────────────────────────────────────

def box(kind, name, *controls):
    return (f'<div class="product-details-module details-product-option details-product-option--{name} details-product-option--{kind}">'
            f'<div class="details-product-option__title">{name}</div><div class="product-details-module__content">'
            + "".join(controls) + "</div></div>")


GRIND = box("select", "Grind", pick('class="form-control__select" aria-label="Grind"', "whole", "coarse",
                                    prompt='<option value="">Please choose</option>'))
PACK = box("radio", "Pack", *(f'<div class="form-control details-product-option--{v}">{radios("Pack", v)}</div>' for v in ("bag", "tin")))
ONE_PACK = box("radio", "Pack", radios("Pack", "bag"))
BOXES = {
    "a list": GRIND, "buttons": PACK, "both": GRIND + PACK, "one weight and a list": ONE_PACK + GRIND,
    "a list that a script fills": box("select", "Grind", pick('aria-label="Grind"')),
    "an option with the name of a country": box("select", "Country", pick('aria-label="Country"', "Kenya", "Peru")),
    "a list in the cart form": f'<form action="/cart/add">{GRIND}</form>',
    "beside the cart form": CART + PACK,
}


@pytest.mark.parametrize("extra", BOXES.values(), ids=BOXES)
def test_an_option_in_a_box_is_open_with_and_without_the_id(extra, caplog):
    refused(extra)
    # The page's one ID is the whole product's. It does not say which grind the buyer wants.
    assert why(beside(extra), wanted=ID) == "product_ambiguous"
    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(VerificationError, match="product_ambiguous"):
        links._page_item(sold(extra), SHARED, ID)
    assert [r.getMessage() for r in caplog.records] == ["agent_purchases: open_choice seen=box"]


@pytest.mark.parametrize("extra", [
    ONE_PACK, ONE_PACK + box("select", "Grind", pick('aria-label="Grind"', "whole")),
    box("textfield", "Note", '<input type="text" name="Note"><textarea name="More"></textarea>'),
    "<template>" + GRIND + PACK + "</template>",
    # How often it comes, beside the options.
    ONE_PACK + '<div class="details-product-purchase">' + radios("subscription", "ONE_TIME_PURCHASE", "SUBSCRIPTION") + "</div>",
])
def test_a_box_with_one_value_leaves_nothing_to_choose(extra):
    # The strict check still stops at the name of the box: a kind of option that we don't know has it too.
    assert parsed(beside(extra)).options.several is None and parsed(beside(extra)).options.open is None
    assert links._discovered_id(sold(extra), SHARED, False) == ID
    assert reader.page_facts(beside(extra), URL, ID).item == ID
    assert links._page_item(sold(extra), SHARED, ID)[3] == 995


@pytest.mark.parametrize("extra", [
    box("checkbox", "Extras", '<input type="checkbox" name="Extras" value="card">'),
    '<form action="/cart/add"><template x-for="s in sizes">' + box("radio", "Size", radios("Size", "x")) + "</template></form>",
])
def test_an_extra_in_a_box_is_open_only_without_the_id(extra):
    refused(extra)
    assert reader.page_facts(beside(extra), URL, ID).item == ID and links._page_item(sold(extra), SHARED, ID)[3] == 995


async def test_a_box_on_a_page_that_a_browser_draws_is_open_too(monkeypatch):
    asked = AsyncMock(side_effect=ValueError("the browser is asked"))
    monkeypatch.setenv("AGENPAZ_BROWSER_CART_MODE", "portable")
    monkeypatch.setattr(links.browser_cart, "inspect_product", asked)
    shell = f'<link rel="canonical" href="{SHARED}"><script src="/app.js"></script>'
    for extra, reason, calls in ((GRIND, "product_ambiguous", 0), (ONE_PACK, "checkout_unverified", 1)):
        with pytest.raises(VerificationError, match=reason):
            await links._select_page((shell + extra).encode(), SHARED, HOST, "/products/blue-shoe", ID, None)
        assert asked.await_count == calls


# ── a list outside every cart form ───────────────────────────────────────────────────────────────────────────────

SIZE = pick('name="size"', "S", "M")
WOOD = pick('name="wood"', "oak", "ash")


@pytest.mark.parametrize("extra", [
    SIZE, "<form>" + SIZE + "</form>", '<form action="/order">' + WOOD + "</form>", radios("wood", "oak", "ash"),
    pick('class="a"', "oak", "ash"), pick('name="size"'), "<label>Size</label>" + pick(""),
    # A word of a shop's own lists beside one that is none: a price, a pack, the part of a car.
    radios("payment_plan", "full", "monthly"), radios("amount", "25", "50"), pick('name="pack_quantity"', "6", "12"), radios("spring_rate", "1", "2"),
    radios("plug_region", "uk", "eu"), radios("customer_kind", "adult", "child"),
    # The words before a list count only when they say nothing else, and only for the next list.
    *(f"<p>{said}</p>" + pick("", "oak", "ash") for said in ("Free shipping", "12 reviews", "4.8 stars", "Tax included.", "In stock at our store")),
    "<span>Currency:</span>" + pick("", "1", "2") + pick("", "oak", "ash"),
    # The product has a cart form, and a script keeps the choice in it.
    CART + pick('name="size" id="product-page-size"', "S", "M"), CART + pick('aria-label="Size (see size chart)"', "S", "M"),
    CART + pick('name="attr(Size)"', "S", "M"), CART + "<p>1. Choose your size</p>" + pick("", "S", "M"), CART + "<p>Option 1</p>" + pick("", "S", "M"),
    CART + radios("text-color", "red", "blue"), CART + '<div class="product-tile"><div>' + SIZE,
    '<form id="aspnetForm"><input type="email">' + pick('name="ctl00$PageContent$ddlSize"', "S", "M") + "</form>",
    CART + SIZE, CART + radios("item-color", "red", "blue"), CART + pick('id="variant-list"'), CART + pick('name="product_option_1"', "1", "2"), CART + pick('name="a" title="Shoe size"', "1", "2"),
    CART + "<b>Choose your size:</b>" + pick("", "S", "M"),
    # A form that is not called a cart, but has the product's quantity or button.
    *(f'<form>{field}{WOOD}</form>' for field in (
        '<input name="qty">', '<input name="quantity_12">', '<input name="product_data[123][amount]">', '<button name="add-to-cart">Add</button>',
        '<input name="addtocart_12.EnteredQuantity">')),
    '<form id="aspnetForm"><input name="ctl00$NewsletterEmail">' + pick('name="ctl00$Main$ddlSize"', "S", "M") + "</form>",
    # A review has the product's ID too, and is no form of the product.
    '<form action="/more"><input type="hidden" name="product_id" value="7"></form>' + WOOD,
    '<form><input name="qty">' + SIZE + "</form>", '<form class="wishlist"><input name="qty"></form>' + WOOD,
    CART + "<p>Size</p>\n  <b> </b>" + pick("", "S", "M"),
    # The same names with values that a buyer chooses. A switch in the cart form, or on a page without one, is a choice as before.
    CART + radios("product_variant", "oak", "ash"), CART + radios("product_variant", "yes", "oak"), CART + pick('name="product_variant"'),
    radios("engraved", "yes", "no"), radios("product_variant", "yes", "no"),
    CART + radios("size", "0", "1"), CART + radios("color", "Y", "N"),
    # The small cart in the page's head is no form of the product.
    '<form id="mini-cart" action="/cart"><button>Checkout</button></form>' + WOOD,
])
def test_a_list_outside_every_cart_form_is_a_choice(extra, caplog):
    with caplog.at_level(logging.WARNING):
        refused(extra)
    assert "agent_purchases: open_choice seen=list" in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("extra", [
    pick('name="size"', "S"), radios("wood", "oak"),
    # Another form, or a list that no word calls an option, beside the product's own form.
    CART + "<form>" + SIZE + "</form>", CART + WOOD, CART + pick(""), CART + radios("size-units", "in", "cm"),
    CART + pick('name="size-filter"', "S", "M"), CART + pick('name="store-options"', "1", "2"), CART + pick('id="font-size"', "1", "2"), CART + "<p>Our shoes come in one size</p>" + pick("", "1", "2"),
    CART + "<p>Our " + "product " * 8 + "size</p>" + pick("", "1", "2"),
    # Without one, a form that is for something else, or that asks who the buyer is.
    *(f'<form {attrs}>{SIZE}</form>' for attrs in ('action="/search"', 'id="review-form"', 'class="filter"', 'action="/account/login.php?a=1"')),
    '<form action="/more">' + pick('name="month"', "1", "2") + '<input type="email" name="mail"></form>',
    '<form action="/more"><input name="customerEmail">' + pick('name="topic"', "1", "2") + "</form>",
    '<form action="/more">' + radios("title", "Ms", "Mr") + '<input type="password"></form>',
    '<form action="/more">' + radios("title", "Ms", "Mr") + '<input name="newPassword"></form>',
    # The shop in another language, and how many to a page.
    pick('name="language"', "English", "French"), pick('name="language_id"', "1", "2"), pick('id="lang-list"', "/en/shoes", "/de/shoes"),
    pick('aria-label="Delivery method"', "Standard", "Express"),
    pick('name="m" aria-label="Payment method"', "1", "2"), pick('aria-label="Ship to"', "US", "CA"), pick('name="limit"', "12", "24"), pick('name="view"', "grid", "list"), pick('aria-label="Quantity:"', "a", "b"),
    pick('name="metal" aria-label="Display prices in:"', "1", "2"), pick('name="birthMonth"', "1", "2"),
    '<form action="/contact-us">' + pick('name="reason"', "a", "b") + "</form>",
    "<script>var has_option = 'F'</script>" + '<ul option_product_no="12"><li option_value="A">a</li><li option_value="B">b</li></ul>',
    # Beside the product's form, a name that says that it is for something else.
    CART + pick('name="size" id="reviews-filter-size"', "S", "M"), CART + radios("text-size", "a", "b"), CART + pick('name="pageSize"', "1", "2"), CART + pick('name="fbt-variant-id"', "1", "2"),
    # A theme's own settings, which a shop left on its pages.
    *(CART + radios("product_variant", *switch) for switch in (("yes", "no"), ("true", "false"), ("On", " off "), ("oui", "non"), ("ja", "nein"),
                                                               ("ja", "nee"), ("ja", "nej"), ("Sí", "No"), ("si", "no"), ("sim", "não"), ("sim", "nao"), ("tak", "nie"))),
    CART + pick('aria-label="Product color variant"', "Yes", "No"),
    # Without a cart form that we know: the shop's own lists, as common platforms and themes name them.
    radios("post_data[rating_value]", "1", "2"), radios("AddProductReview.Rating", "1", "2"), radios("star-rating", "1", "2"),
    pick('name="customerTaxType"', "0", "1"), pick('name="StateProvinceId"', "1", "2"), pick('name="currency-switcher"', "1", "2"),
    pick('aria-label="Choose your currency"', "1", "2"), "<span>Currency:</span>" + pick("", "1", "2"), pick('name="money"', "USD", "EUR"),
    pick('aria-labelledby="currency-selector-label"', "1", "2"), pick('aria-label="Country calling code"', "1", "44"), radios("tabs", "one", "two"),
    pick('name="radius"', "5", "10"), pick('name="payment_methods"', "a", "b"), radios("delivery", "Standard", "express delivery"),
    '<form class="searchform">' + pick('name="product_kind"', "a", "b") + "</form>", '<form role="search">' + SIZE + "</form>",
    # Two carts whose forms are not called one: how many, and lists elsewhere on the page.
    '<form name="product_form_123">' + pick('name="product_data[123][amount]"', "1", "2") + "</form><form>" + pick('name="wood"', "a", "b") + "</form>",
    '<form id="product-details-form">' + pick('name="addtocart_12.EnteredQuantity"', "1", "2") + "</form>" + pick('name="wood"', "a", "b"),
    # Another product's card.
    '<div class="product-tile"><div>' + SIZE + radios("wood", "oak", "ash") + "</div></div>",
    '<form data-cart-item-add-from-card action="/cart.php">' + SIZE + "</form>",
])
def test_a_list_that_belongs_to_something_else_is_no_certain_choice(extra):
    assert parsed(beside(extra)).options.open is None
    assert "option_product_no" not in extra or parsed(beside(extra)).options.several is None
    assert links._discovered_id(sold(extra), SHARED, False) == ID


def test_a_list_in_another_products_card_hides_none_with_the_same_name():
    card = '<div class="product-tile"><div>' + SIZE + radios("wood", "oak", "ash") + "</div></div>"
    for extra in (SIZE + card, card + SIZE, radios("wood", "oak", "ash") + card, card + card + radios("wood", "oak", "ash")):
        refused(extra)
    assert read_own_id.find(parsed(beside(card))) is None  # The strict check does not ask whose list it is.


@pytest.mark.parametrize("option", [radios("with_engraving", "yes", "no"), radios("group[3]", "oui", "non"), pick('name="variant"', "yes", "no"),
                                    pick('name="extra" aria-label="Gift box"', "yes", "no")])
def test_a_switch_in_the_products_form_is_a_choice(option):
    page = f'<form action="/cart/add"><input name="qty">{option}</form>'
    refused(page)
    assert controls(page).open == "form"


# As a shop left its theme's demo settings on every page, behind the product.
SETTINGS = (
    '<form id="searchbox" method="get" action="/search">' + pick('name="search_category" id="search_category"', "all", "5", "51") + "</form>"
    '<form action="/cart" method="post" id="add-to-cart-or-refresh"><input type="hidden" name="id_product" value="7">'
    '<div class="product-variants js-product-variants">%s<div class="qtyprogress">Only 3 left</div></div>'
    '<input type="text" name="qty" value="1"><button data-button-action="add-to-cart" type="submit">Add to cart</button></form>'
    '<form id="post-product-comment-form" action="/module/comments/post" method="POST"><input name="comment_title"></form>'
    '<div class="demo-panel"><div class="control_label">Body font</div>' + pick('name="bodyFont" id="bodyFont"', "Arial", "Georgia")
    + pick('name="bodyFontSize" id="bodyFontSize"', "14px", "20px") + radios("switch_layout", "boxlayout", "widelayout")
    + radios("sticky_header", "yes", "no") + '<div class="control_label">Product Color Variant</div><div class="switchOption">'
    + radios("product_variant", "no", "yes") + "</div></div>")


def test_the_settings_of_a_theme_do_not_hide_the_product_or_its_options():
    page = beside(SETTINGS % "")
    assert parsed(page).options.open is None and links._discovered_id(sold(SETTINGS % ""), SHARED, False) == ID
    for option in (pick('name="group[1]" id="group_1"', "1", "2"), radios("group[2]", "8", "9"), radios("group[3]", "yes", "no")):
        refused(SETTINGS % option)


def test_many_lists_and_many_cards_take_no_time_together():
    page = "".join(f"<select name=a{i}></select>" for i in range(20000)) + "<b class=product-tile></b>" * 20000
    started = time.process_time()
    assert controls(page).open is None
    assert time.process_time() - started < 5  # Under one second. Work for each pair of them takes more than ten.


def test_a_card_that_the_page_never_closes_hides_no_list():
    refused('<div class="product-tile"><div>' + SIZE)


# ── the log ──────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra, seen, withheld", [
    ('<form action="/cart/add">' + SIZE + "</form>", "form", "control:form"),
    (GRIND, "box", "control:box"),
    ("<script>var has_option = 'T'</script>", "mark", "control:mark"),
    (WOOD, "list", "control:list"),
    (CART + WOOD, None, "control:any"),
    ('<div data-product-attribute="set-radio"></div>', None, "control:marked"),
    ('<i class="swatch"></i><button>S</button><button>M</button>', None, "hint:buttons+sizes+swatch"),
    ('<div role="radiogroup" aria-label="Fit"></div>', None, "hint:role"),
    ('<div class="size-picker"></div>', None, "hint:control"),
    ("<legend>Color</legend>", None, "hint:heading"),
    ('<a href="?color=red">Red</a>', None, "hint:link"),
    ('<i data-sku="a"></i><i data-size="38"></i><i data-size="39"></i><i data-color="b"></i>', None, "hint:named"),
    ('<i class="size-btn"></i><i class="size-btn"></i>', None, "hint:values"),
])
def test_the_log_says_where_a_choice_was_seen_and_nothing_of_the_store(extra, seen, withheld, caplog):
    with caplog.at_level(logging.WARNING):
        why(beside(extra))
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["agent_purchases: own_item_id withheld=" + withheld] + [f"agent_purchases: open_choice seen={seen}"] * bool(seen)


# ── every word that the rules know ───────────────────────────────────────────────────────────────────────────────

def controls(extra):
    return parsed(beside(extra)).options


@pytest.mark.parametrize("name", """newsletter newsletters_block wishlist wishlists notify notification notifications_id review reviews
    revratings reviewrating gdpr consent cookies_consent cookie_consent captcha payment_method paymentMethods price-notification
    price_notify customerCurrency customer_currency sort_by rating product_qty""".split())
def test_a_name_that_the_strict_check_knows_is_no_choice(name):
    assert controls(pick(f'name="{name}"', "a", "b")).several is None and controls(radios(name, "a", "b")).several is None
    assert controls(pick(f'name="{name}_wood"', "a", "b")).several and controls(radios(name + "_wood", "a", "b")).several


@pytest.mark.parametrize("value", """store storeId store-pickup in-store Pickup|pick_up|Pick up in store|curbside|Curbside pickup|bopis|courier|freight|ship
    shipping|Ship to home|ship to me|Deliver to store|delivery|home|Home delivery|Standard|standard_ground|ground|Express shipping|overnight delivery"""
                         .replace("\n    ", "|").replace("store storeId store-pickup in-store ", "store|storeId|store-pickup|in-store|").split("|"))
def test_a_way_to_ship_or_pick_up_is_no_choice_and_anything_else_is_one(value):
    for name in ("delivery", "deliveries", "pickup", "pick-up", "fulfillment", "fulfilment_method"):
        assert controls(radios(name, value, "bopis" if value == "store" else "store")).several is None
        assert controls(radios(name, value, "Ship by mail")).several == "list"
    assert controls(radios("wood", value, "bopis" if value == "store" else "store")).several == "list"


@pytest.mark.parametrize("word", """currency currencies country countries state states province provinces zip postal postcode lang language languages
    locale sort sorting orderby rating ratings star stars review reviews revrating cat category categories department manufacturer manufacturers
    search searchbox newsletter newsletters wishlist wishlists notify notification notifications gdpr consent captcha subscribe subscription frequency
    birth birthday""".split())
def test_a_word_of_the_shops_own_lists_is_no_certain_choice(word):
    # Beside a word that we don't know, it is one for the strict check. An option's name counts for more than the word.
    extra = pick(f'name="wood-{word}"', "a", "b")
    assert controls(extra).open is None and controls(extra).several == "any" and controls(CART + extra).open is None
    others = word in ("rating", "ratings", "review", "reviews")  # The color of a review.
    assert controls(pick(f'name="color" aria-label="{word}"', "a", "b")).open == (None if others else "list")


@pytest.mark.parametrize("word", """rate region regions ship shipping store stores radius tax limit view tab tabs tabset accordion slide
    slides slider carousel menu nav""".split())
def test_a_common_word_is_a_shops_own_list_only_with_words_that_say_nothing(word):
    for name in (word, f"product-{word}", f"your_{word}_id", f"customer-{word}", f"shop_{word}_switcher", f"show-{word}", f"display-{word}"):
        assert controls(pick(f'name="{name}"', "a", "b")).open is None, name
    assert controls(pick(f'name="wood-{word}"', "a", "b")).open == "list"


@pytest.mark.parametrize("word", """size sizes color colors colour colours flavor flavors flavour flavours scent scents shade shades style styles material
    materials finish finishes fabric fabrics grind grinds variant variants variation variations swatch swatches option options attribute attributes""".split())
def test_the_name_of_an_option_is_a_choice_beside_the_products_form(word):
    for attrs in (f'name="{word}"', f'id="{word}"', f'name="{word}_1"', f'name="x1" aria-label="Choose your {word}:"'):
        assert controls(CART + pick(attrs, "1", "2")).open == "list", attrs
    for said in (f"Available {word}", f"Please choose the {word}", f"Pick your {word}", f"This {word}", f"Its {word}", f"Preferred {word}"):
        assert controls(CART + f"<p>{said}</p>" + pick("", "1", "2")).open == "list", said
    certain = word[:6] not in ("option", "attrib")
    assert controls(CART + pick(f'name="wood-{word}"', "1", "2")).open == ("list" if certain else None)
    for other in """filter filters facet facets guide chart unit units scheme theme mode finder calculator review reviews rating ratings recommended
            related fbt sort compare""".split():
        assert controls(CART + pick(f'name="{word}-{other}"', "1", "2")).open is None, other


@pytest.mark.parametrize("other", "filter filters facet facets review reviews rating ratings recommend recommended related fbt".split())
def test_a_size_that_is_someone_elses_by_any_of_its_names_is_no_choice(other):
    assert controls(CART + pick(f'name="size" id="{other}-1"', "1", "2")).open is None
    assert controls(CART + pick('name="font-size"', "1", "2") + pick('name="page_sizes"', "1", "2") + pick('id="textSize"', "1", "2")).open is None


@pytest.mark.parametrize("word", """account comment comments contact currency facets filter filters language locale login newsletter notify register review
    reviews search searchform signin signup sort subscribe subscription wishlist""".split())
def test_a_form_for_something_else_offers_no_option(word):
    for attrs in (f'id="{word}"', f'class="a {word}-b"', f'name="the_{word}"', f'action="/x/{word}.php?a=1"', f'action="/x/{word}/"', f'role="{word}"'):
        assert controls(f"<form {attrs}>{SIZE}</form>").open is None, attrs
        assert controls(f"<form {attrs}></form>{SIZE}").open == "list"
    assert controls(f'<form action="/{word}/x">{SIZE}</form>').open == "list"


@pytest.mark.parametrize("field, cart, other", [
    # The name of a field, whether it makes a form that is called a cart the product's, and any other one.
    *((name, True, True) for name in ("add-to-cart", "add_to_bag", "addtobasket", "addtocart_12.EnteredQuantity", "qty", "quantity", "quantity_7", "cart_quantity",
                                      "product_data[7][amount]")),
    *((name, True, False) for name in ("add", "product", "product_id", "item-code", "variant", "variation_id", "sku", "skuNo", "pid", "productNumber",
                                       "id_product")),
    *((name, False, False) for name in ("updates[7]", "note", "coupon", "address", "id")),
])
def test_the_fields_that_make_a_form_the_products_own(field, cart, other):
    # Beside the product's own form, a list that says nothing is no certain choice.
    field = f'<input name="{field}">'
    for attrs, own in (('action="/cart"', cart), ("", other)):
        assert controls(f"<form {attrs}>{field}</form>" + WOOD).open == (None if own else "list")
    assert controls(f"<form>{field}</form><form>{WOOD}</form>").open == (None if other else "list")


@pytest.mark.parametrize("attrs, own", [('action="/cart/add"', True), ('class="variations_form cart"', True), ('class="cart variation_form"', True),
                                        ('id="product-basket"', True), ('id="cart-drawer"', False), ("data-cart-item-add", True)])
def test_the_name_that_makes_a_cart_form_the_products_own(attrs, own):
    assert controls(f"<form {attrs}></form>" + WOOD).open == (None if own else "list")
    assert controls(f"<form {attrs}>{WOOD}</form>").open == "form"
