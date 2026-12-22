"""A drain seed keeps the listing's own option axes and values, beside the one axis its variants show.

Runs the real producer (curated_brand_feed.shopify_product_to_record), ingestion and shade fold. Hosts,
names and ids are made up; the product shape is Shopify's `/products.json`.
"""
import copy
import json
import re

import pytest

from services import curated_brand_feed as feed
from services.catalog_enrichment_agent import ingestion
from services.seed_data_egress_projection import project_seed_data, strip_internal_seed_data
from services.seed_option_evidence import (
    MAX_VARIANTS, OPTION_EVIDENCE_FLAG, OPTION_EVIDENCE_KEY, option_evidence_for_seed,
    option_evidence_from_shopify_product, valid_option_evidence,
)

HOST = "option-shop.example"
BASE = 41_000_000_000_000


@pytest.fixture(autouse=True)
def evidence_on(monkeypatch):
    monkeypatch.setenv(OPTION_EVIDENCE_FLAG, "1")


def _variant(n, *values, price="24.00", **extra):
    return {"id": BASE + n, "title": " / ".join(values), "price": price, "available": True, "sku": f"S-{n}",
            **{f"option{i + 1}": (values[i] if i < len(values) else None) for i in range(3)}, **extra}


def _product(axes, variants, **extra):
    return {"id": 8_100_000_001, "title": "Harbor Tee", "handle": "harbor-tee", "vendor": "Example Options",
            "product_type": "T-Shirt", "body_html": "<p>A soft cotton tee for everyday wear.</p>",
            "images": [{"src": "https://cdn.example/files/tee.jpg"}],
            "options": [{"name": name, "position": i + 1, "values": list(values)}
                        for i, (name, values) in enumerate(axes)],
            "variants": variants, **extra}


def _tee(**extra):
    return _product([("Color", ["Black", "Red"]), ("Size", ["S", "M"])],
                    [_variant(1, "Black", "S"), _variant(2, "Black", "M"),
                     _variant(3, "Red", "S"), _variant(4, "Red", "M")], **extra)


TEE = {
    "source": "storefront_products_json",
    "options": [{"name": "Color", "values": ["Black", "Red"]}, {"name": "Size", "values": ["S", "M"]}],
    "variants": {str(BASE + 1): ["Black", "S"], str(BASE + 2): ["Black", "M"],
                 str(BASE + 3): ["Red", "S"], str(BASE + 4): ["Red", "M"]},
    "all_values_seen": True,
}


def _record(product, **kw):
    kw.setdefault("emit_native_variants", True)
    return feed.shopify_product_to_record(product, domain=HOST, category_path="apparel", currency="USD",
                                          brand_override="Example Options", **kw)


def _seeds(record):
    return [json.loads(s["seed_data"]) for s in ingestion.ingest_validated_jsonl([record])["seeds"]]


def _seed(product, **kw):
    [seed] = _seeds(_record(product, **kw))
    return seed


# ---- stored end to end ------------------------------------------------------------------------------------

def test_a_two_axis_product_keeps_both_axes_and_every_value():
    seed = _seed(_tee())
    assert seed[OPTION_EVIDENCE_KEY] == TEE
    # What the picker reads is what it was: Color repeats, so no variant is labelled.
    assert [v["options"] for v in seed["variants"]] == [[], [], [], []]


def test_nothing_but_the_new_key_changes_when_the_flag_is_on(monkeypatch):
    on = ingestion.ingest_validated_jsonl([_record(_tee())])
    monkeypatch.delenv(OPTION_EVIDENCE_FLAG)
    off = ingestion.ingest_validated_jsonl([_record(_tee())])
    assert OPTION_EVIDENCE_KEY not in json.dumps(off, default=str)
    data = json.loads(on["seeds"][0]["seed_data"])
    assert data.pop(OPTION_EVIDENCE_KEY) == TEE
    on["seeds"][0]["seed_data"] = json.dumps(data)

    def text(plan):  # but for the moment each plan was built
        return re.sub(r"\d{4}-\d\d-\d\d[T ][\d:.]+", "T", json.dumps(plan, sort_keys=True, default=str))

    assert text(on) == text(off)


@pytest.mark.parametrize("value", [None, "", "0", "off", "false"])
def test_off_by_default_even_for_a_replayed_record_that_carries_one(monkeypatch, value):
    record = _record(_tee())
    assert record["pdp"][OPTION_EVIDENCE_KEY] == TEE
    monkeypatch.delenv(OPTION_EVIDENCE_FLAG) if value is None else monkeypatch.setenv(OPTION_EVIDENCE_FLAG, value)
    assert OPTION_EVIDENCE_KEY not in _record(_tee())["pdp"]
    assert all(OPTION_EVIDENCE_KEY not in seed for seed in _seeds(record))


def test_a_variant_the_seed_drops_still_counts_as_one_the_shop_lists():
    product = _tee()
    product["variants"][3]["price"] = "0.00"
    seed = _seed(product)
    assert len(seed["variants"]) == 3
    assert seed[OPTION_EVIDENCE_KEY] == TEE  # four listed: a reader can see the seed kept three


def test_a_product_without_options_says_so():
    seed = _seed(_product([("Title", ["Default Title"])], [_variant(1, "Default Title")]))
    assert seed[OPTION_EVIDENCE_KEY] == {
        "source": "storefront_products_json", "options": [], "variants": {str(BASE + 1): []},
        "all_values_seen": True}


def test_a_folded_product_has_no_single_listing_to_quote():
    def listing(n, title, handle):
        return _product([("Title", ["Default Title"])], [_variant(n, "Default Title")],
                        id=8_100_000_100 + n, title=title, handle=handle)

    products, _ = feed.fold_shade_listings([
        listing(1, "Harbor Lipstick", "harbor-lipstick"),
        listing(2, "Harbor Lipstick - Coral", "harbor-lipstick-coral"),
        listing(3, "Harbor Lipstick - Plum", "harbor-lipstick-plum")])
    [base] = products
    assert base[feed.FOLDED_INTO_KEY]
    record = _record(base, emit_variants=True)
    assert len(record["pdp"]["variants"]) == 2
    assert OPTION_EVIDENCE_KEY not in record["pdp"]


def test_a_run_that_emits_no_variants_stores_no_evidence():
    assert OPTION_EVIDENCE_KEY not in _seed(_tee(), emit_native_variants=False)


def test_agents_never_receive_the_block():
    seed = _seed(_tee())
    without = {k: v for k, v in seed.items() if k != OPTION_EVIDENCE_KEY}
    assert strip_internal_seed_data(seed) == strip_internal_seed_data(without)
    assert project_seed_data(seed) == project_seed_data(without)


# ---- what is claimed about the rest of the list -----------------------------------------------------------


@pytest.mark.parametrize("values", [["S", "M", "L"], ["S"], None, "S, M", ["S", 7]])
def test_listed_values_no_variant_carries_are_reported(values):
    product = _tee()
    product["options"][1]["values"] = values
    assert option_evidence_from_shopify_product(product) == {**TEE, "all_values_seen": False}


def test_a_missing_combination_is_never_reported_as_a_full_list():
    """Every value is seen, yet one combination is not there. The feed cannot say whether it exists, so the
    block carries no count and no end marker."""
    product = _tee()
    del product["variants"][3]
    got = option_evidence_from_shopify_product(product)
    assert got["all_values_seen"] is True and len(got["variants"]) == 3
    assert set(got) == {"source", "options", "variants", "all_values_seen"}


@pytest.mark.parametrize("n,stored", [(MAX_VARIANTS, True), (MAX_VARIANTS + 1, False)])
def test_a_list_over_the_cap_is_not_stored(n, stored):
    sizes = [f"Size {i}" for i in range(n)]
    got = option_evidence_from_shopify_product(
        _product([("Size", sizes)], [_variant(i + 1, s) for i, s in enumerate(sizes)]))
    assert (got is not None) is stored


# ---- one unreadable part, no block ------------------------------------------------------------------------

def _set(path, value):
    def change(product):
        target = product
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value
    return change


@pytest.mark.parametrize("change", [
    _set(["options"], None), _set(["options"], []), _set(["options"], ["Color", "Size"]),
    _set(["options", 0, "name"], ""), _set(["options", 0, "name"], "size"), _set(["options", 0, "name"], "x" * 129),
    _set(["options", 0, "position"], 2),
    _set(["options"], [{"name": n, "position": i + 1} for i, n in enumerate("ABCD")]),
    _set(["options"], [{"name": "Color", "position": 1, "values": ["Black", "Red"]}]),  # Size unnamed
    _set(["variants"], []), _set(["variants", 0], None),
    _set(["variants", 0, "id"], None), _set(["variants", 0, "id"], True), _set(["variants", 0, "id"], "harbor-tee:0"),
    _set(["variants", 0, "id"], BASE + 2), _set(["variants", 0, "option2"], None),
    _set(["variants", 0, "option2"], "M"),  # two variants with the same choice
    _set(["variants", 0, "option2"], 38), _set(["variants", 0, "option3"], "Tall"),
    _set(["variants", 0, "option2"], "S\x00"), _set(["variants", 0, "option2"], "S\ud83d"),
])
def test_one_unreadable_part_means_no_block(change):
    product = _tee()
    change(product)
    assert option_evidence_from_shopify_product(product) is None


def test_an_unreadable_value_never_costs_the_seed_its_row():
    product = _tee()
    product["variants"][0]["option2"] = "S\ud83d"
    seed = _seed(product)
    assert len(seed["variants"]) == 4 and OPTION_EVIDENCE_KEY not in seed


# ---- reading it back --------------------------------------------------------------------------------------

def test_a_stored_block_reads_back_in_any_key_order():
    shuffled = json.loads(json.dumps(TEE))
    shuffled["variants"] = dict(reversed(list(shuffled["variants"].items())))
    assert valid_option_evidence(shuffled) == TEE


@pytest.mark.parametrize("change", [
    _set(["source"], "guess"), _set(["options"], None), _set(["variants"], []), _set(["variants"], {}),
    _set(["all_values_seen"], None), _set(["all_values_seen"], 1),
    _set(["options", 0, "name"], "Size"), _set(["options", 0, "values"], ["Black"]),
    _set(["options", 0, "values"], ["Black", "Red", "Red"]), _set(["options", 0, "values"], ["Black", "Red", {}]),
    _set(["options"], []), _set(["variants", str(BASE + 1)], ["Black"]),
    _set(["variants", str(BASE + 1)], ["Black", "M"]), _set(["variants", "harbor-tee:0"], ["Blue", "S"]),
])
def test_a_changed_block_is_refused(change):
    block = copy.deepcopy(TEE)
    change(block)
    assert valid_option_evidence(block) is None


@pytest.mark.parametrize("raw", [None, [], "x", 3, {}])
def test_anything_else_is_not_a_block(raw):
    assert valid_option_evidence(raw) is None and option_evidence_from_shopify_product(raw) is None


def test_a_seed_with_a_variant_the_listing_did_not_name_gets_no_block():
    ids = list(TEE["variants"])
    assert option_evidence_for_seed(TEE, ids[:2]) == TEE
    assert option_evidence_for_seed(TEE, [*ids, "41999999999999"]) is None
    assert option_evidence_for_seed(TEE, []) is None
