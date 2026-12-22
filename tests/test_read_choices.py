"""A link without an item ID: the whole list of options, the one item, or an honest reason. Never a default."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
        ("7", "(7)", 100), (ID, "(007)", 995)]
    with pytest.raises(ValueError):
        parse(item)


def test_one_option_that_cannot_be_proved_means_no_list_at_all():
    for change in ({"offers": dict(OFFER, priceCurrency="EUR")}, {"offers": dict(OFFER, lowPrice="1")},
                   {"offers": dict(OFFER, price="0")}, {"seller": "Other"}, {"brand": "Other"}, {"sku": "7"},
                   {"sku": "a b"}, {"sku": None}, {"url": URL + "?skuId=9"},
                   {"sku": "188ad7e4-2424-f0d0-9e49-dbe57a2c786c"}):
        root = group()
        root["hasVariant"][1].update(change)
        ambiguous(root)
    ambiguous(group(), group())
    ambiguous(group(), {"@type": "CollectionPage"})
    ambiguous(group(), extra=CANON.replace(URL, URL + "x"))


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
    ('<form method="post" action="/cart.php" data-cart-item-add>', '<input type="radio" name="attribute[90]" value="1">'),
    ('<form method="post" action="/cart.php" data-cart-item-add>', '<div data-product-attribute="swatch"></div>'),
    ('<form id="product_addtocart_form">', '<select name="super_attribute[93]"></select>'),
    ('<form id="add-to-cart-or-refresh">', '<select name="group[1]"></select>'),
])
def test_an_unchosen_option_in_the_product_form_is_not_answered_with_the_default(form, control):
    ambiguous(ITEM, extra=form + control + "</form>")
    # Outside that form it is a filter, a review box or another product's card.
    assert parse(ITEM, extra=form + "</form><form>" + control + "</form>").item == ID
    assert parse(ITEM, extra=form + '<input type="hidden" name="attribute[90]" value="1"></form>').item == ID
    # An exact ID is answered as before.
    assert parse(ITEM, wanted=ID, extra=form + control + "</form>").item == ID


# ── one item ID for read, prepare and start ──────────────────────────────────────────────────────────────────────

BC = "https://shop.example.org/seed-tray/"
BC_ITEM = {"@context": "https://schema.org/", "@type": "Product", "name": "Seed Tray", "sku": "A_00-9", "url": BC,
           "brand": {"@type": "Brand", "name": "Garden"},
           "offers": {"@type": "Offer", "price": "1.25", "priceCurrency": "USD", "availability": "https://schema.org/InStock", "url": BC}}
BC_FORM = ('<form data-cart-item-add method="post" action="/cart.php"><input type="hidden" name="action" value="add">'
           '<input type="hidden" name="product_id" value="15"/><input type="text" name="qty[]" value="1"></form>')


def bigcommerce(form=BC_FORM, item=BC_ITEM, extra=""):
    return (f'<link rel="canonical" href="{BC}"><meta property="og:type" content="product"><meta property="og:url" content="{BC}">'
            f'<script type="application/ld+json">{json.dumps(item)}</script>{form}{extra}').encode()


def test_the_read_answers_with_the_id_that_prepare_takes():
    # Prepare's own parser accepts the form's product ID and refuses the SKU.
    native = b'<meta name="generator" content="BigCommerce">' + bigcommerce()
    assert links._page_item(native, BC, "15")[:4] == ("bigcommerce", "Seed Tray", "Garden", 125)
    with pytest.raises(VerificationError, match="variant_mismatch"):
        links._page_item(native, BC, "A_00-9")
    for wanted, requested in ((None, None), ("15", None), ("A_00-9", "A_00-9")):
        facts = reader.page_facts(native, BC, wanted)
        assert (facts.item, facts.requested, facts.minor) == ("15", requested, 125)
        assert facts.product_id == "A_00-9"  # Both IDs reach the exclusion check.
    with pytest.raises(VerificationError, match="variant_mismatch"):
        reader.page_facts(native, BC, "other")


def test_a_form_id_is_used_only_when_the_page_proves_it_is_this_item():
    for raw in (bigcommerce(BC_FORM + BC_FORM.replace('"15"', '"16"')), bigcommerce(BC_FORM.replace('"15"', '"abc"')),
                bigcommerce(item={**BC_ITEM, "offers": {k: v for k, v in BC_ITEM["offers"].items() if k != "url"}})):
        assert reader.page_facts(raw, BC, "A_00-9").item == "A_00-9"
        with pytest.raises(ValueError):
            reader.page_facts(raw, BC, "15")
    # An option is still open: the form's ID is the whole product, not the SKU that was asked for.
    options = bigcommerce(BC_FORM.replace("</form>", '<select name="attribute[9]"></select></form>'))
    assert reader.page_facts(options, BC, "A_00-9").item == "A_00-9"
    corroborated = bigcommerce(extra='<div itemscope itemtype="http://schema.org/Product"><meta itemprop="sku" content="{}"></div>')
    assert reader.page_facts(corroborated.replace(b"{}", b"A_00-9"), BC, None).item == "15"
    with pytest.raises(ValueError):
        reader.page_facts(corroborated.replace(b"{}", b"A_00-8"), BC, None)


# ── the Shopify catalog read ─────────────────────────────────────────────────────────────────────────────────────

SHOP_URL = f"https://{HOST}/products/new-shade"


def shopify(count=2, more=False, **changes):
    nodes = [{"id": f"gid://shopify/ProductVariant/{i}", "title": f"Shade {i}", "availableForSale": i % 2 == 1,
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
    assert store.exclusion.await_args.args[2] is None  # No item was picked.
    store.data = shopify(1)
    assert (await store.read())["product_read"]["variant_id"] == "1"


async def test_only_one_in_stock_is_still_the_buyers_choice(store):
    store.data = shopify(2)
    assert [v["available"] for v in (await store.read())["product_options"]["variants"]] == [True, False]


async def test_a_wrong_or_unlisted_id_names_its_reason(store):
    assert (await store.read("2"))["product_read"]["observed_price_minor"] == 250
    assert await store.reason("3") == "variant_mismatch"
    store.data = shopify(50, more=True)
    # The list goes on: not "every option", and an ID that is not on this page is not proved absent.
    assert await store.reason() == "product_ambiguous"
    assert await store.reason("51") == "product_ambiguous"
    assert (await store.read("50"))["product_read"]["variant_id"] == "50"


async def test_a_trailing_slash_is_the_same_shopify_page(store):
    answer = (await store.read("1", SHOP_URL + "/"))["product_read"]
    assert answer["product_url"] == SHOP_URL + "/" and store.fetch.await_args.args[2] == "new-shade"


async def test_an_excluded_seller_gets_no_list(store):
    store.exclusion.side_effect = PurchaseRefused("seller_excluded")
    with pytest.raises(PurchaseRefused, match="seller_excluded"):
        await store.read()


async def test_a_dated_page_list_carries_its_age(store, monkeypatch):
    import time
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
