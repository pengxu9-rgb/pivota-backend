"""A search product can say what the shop lists: every option name, every value, and each variant's own.

The seed comes from the real import (curated_brand_feed -> ingestion) and is served by the real v1 builder
and v2 projection. Hosts, names and ids are made up.
"""
import copy
import json
import os
from pathlib import Path

import pytest

from routes import agent_api
from routes.agent_v2 import _canonicalize_search_product
from services import curated_brand_feed as feed
from services.catalog_enrichment_agent import ingestion
from services.seed_option_evidence import (
    LISTED_OPTIONS_FLAG, LISTED_OPTIONS_KEY, OPTION_EVIDENCE_FLAG, OPTION_EVIDENCE_KEY,
)

HOST = "option-shop.example"
BASE = 41_000_000_000_000


@pytest.fixture(autouse=True)
def switches(monkeypatch):
    async def allowed(row, **kwargs):
        return False, None

    monkeypatch.setattr(agent_api, "should_block_external_referral_runtime", allowed)
    monkeypatch.setenv(OPTION_EVIDENCE_FLAG, "1")
    monkeypatch.setenv(LISTED_OPTIONS_FLAG, "1")


def seed_row(axes, rows, **extra):
    """One stored seed row, built by the import from a `/products.json` product."""
    product = {
        "id": 8_100_000_001, "title": "Harbor Tee", "handle": "harbor-tee", "vendor": "Example Options",
        "product_type": "T-Shirt", "body_html": "<p>A soft cotton tee for everyday wear.</p>",
        "images": [{"src": "https://cdn.example/files/tee.jpg"}],
        "options": [{"name": n, "position": i + 1, "values": list(v)} for i, (n, v) in enumerate(axes)],
        "variants": [{"id": BASE + n, "title": " / ".join(values), "price": "24.00", "available": True,
                      "sku": f"S-{n}", **{f"option{i + 1}": (values[i] if i < len(values) else None)
                                          for i in range(3)}}
                     for n, values in enumerate(rows, 1)], **extra}
    record = feed.shopify_product_to_record(product, domain=HOST, category_path="apparel", currency="USD",
                                            brand_override="Example Options", emit_native_variants=True)
    [seed] = ingestion.ingest_validated_jsonl([record])["seeds"]
    return {**seed, "seed_data": json.loads(seed["seed_data"])}


def tee(**extra):
    return seed_row([("Color", ["Black", "Red"]), ("Size", ["S", "M"])],
                    [("Black", "S"), ("Black", "M"), ("Red", "S"), ("Red", "M")], **extra)


async def v1(row):
    req = type("FakeRequest", (), {"base_url": "https://api.example/"})()
    before = copy.deepcopy(row)
    out = await agent_api._build_external_seed_product(req=req, seed_row=row, allowed_domains=[HOST], for_search=True)
    assert row == before
    return out


EXPECTED = {
    "options": [{"name": "Color", "values": ["Black", "Red"]}, {"name": "Size", "values": ["S", "M"]}],
    "variants": {str(BASE + 1): ["Black", "S"], str(BASE + 2): ["Black", "M"],
                 str(BASE + 3): ["Red", "S"], str(BASE + 4): ["Red", "M"]},
    "all_values_seen": True,
}


def stable(product):
    """The product without what differs between any two builds (a fresh click id)."""
    drop = {"tracking", "external_redirect_url", "destination_url", "external_url"}
    return {k: v for k, v in product.items() if k not in drop}


@pytest.mark.asyncio
async def test_search_carries_what_the_import_read():
    product = await v1(tee())
    assert product[LISTED_OPTIONS_KEY] == EXPECTED
    out = _canonicalize_search_product(product)
    assert out[LISTED_OPTIONS_KEY] == EXPECTED
    assert [v["variant_id"] for v in out["variants"]] == list(EXPECTED["variants"])
    # Not coverage: the feed states no total.
    assert not {"variant_count", "snapshot_id", "variants_incomplete"} & (set(product) | set(out))


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "", "0", "false", "off"])
async def test_off_by_default_and_nothing_else_moves(monkeypatch, value):
    row = tee()
    on = await v1(row)
    on_v2 = _canonicalize_search_product(on)
    monkeypatch.delenv(LISTED_OPTIONS_FLAG) if value is None else monkeypatch.setenv(LISTED_OPTIONS_FLAG, value)
    off = await v1(row)
    assert LISTED_OPTIONS_KEY not in off
    assert {**stable(off), LISTED_OPTIONS_KEY: EXPECTED} == stable(on)
    off_v2 = _canonicalize_search_product(off)
    assert LISTED_OPTIONS_KEY not in off_v2
    assert {**off_v2, LISTED_OPTIONS_KEY: EXPECTED} == on_v2
    # A product cached while the switch was on.
    assert LISTED_OPTIONS_KEY not in _canonicalize_search_product(on)


@pytest.mark.asyncio
async def test_the_picker_keeps_its_own_options():
    row = seed_row([("Size", ["S", "M"])], [("S",), ("M",)])
    product = await v1(row)
    assert [v["options"] for v in product["variants"]] == [[{"name": "Size", "value": "S"}], [{"name": "Size", "value": "M"}]]
    assert product[LISTED_OPTIONS_KEY]["options"] == [{"name": "Size", "values": ["S", "M"]}]


@pytest.mark.asyncio
async def test_values_no_served_variant_shows_are_still_listed():
    """The response serves 30 variants. The shop's list has 40, and its values must say so."""
    colors, sizes = [f"Shade {i:02d}" for i in range(20)], ["S", "M"]
    product = await v1(seed_row([("Color", colors), ("Size", sizes)], [(c, s) for c in colors for s in sizes]))
    block = product[LISTED_OPTIONS_KEY]
    assert len(product["variants"]) == len(block["variants"]) == 30
    assert block["options"][0]["values"] == colors


@pytest.mark.asyncio
async def test_a_new_variant_past_the_display_cap_still_retires_the_list():
    colors, sizes = [f"Shade {i:02d}" for i in range(20)], ["S", "M"]
    row = seed_row([("Color", colors), ("Size", sizes)], [(c, s) for c in colors for s in sizes])
    row["seed_data"]["variants"].append(dict(row["seed_data"]["variants"][0], variant_id=str(BASE + 99), id=str(BASE + 99)))
    product = await v1(row)
    assert len(product["variants"]) == 30 and str(BASE + 99) not in json.dumps(product["variants"])
    assert LISTED_OPTIONS_KEY not in product


def _edit(**changes):
    def apply(data):
        data["variants"][0].update(changes)
    return apply


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    lambda d: d.pop(OPTION_EVIDENCE_KEY),
    lambda d: d[OPTION_EVIDENCE_KEY]["variants"].pop(str(BASE + 1)),
    # Another writer added a size the block never saw: its value list is short.
    lambda d: d["variants"].append(dict(d["variants"][0], variant_id=str(BASE + 9), id=str(BASE + 9))),
    lambda d: d["variants"].append(dict(d["variants"][0])),
    lambda d: d["variants"].append("not a variant"),
    # The shop now calls this variant something else.
    _edit(title="Red"),
    _edit(options=[{"name": "Color", "value": "Onyx"}]),
    _edit(options={"Size": "M"}),
    _edit(options={"Color": "S"}),
    _edit(options=[{"name": "Shade", "value": "Red"}]),
    # Sold on another listing.
    _edit(url="https://option-shop.example/products/other", url_source="shade_fold"),
], ids=["no-block", "unknown-id", "new-variant", "repeated-id", "malformed", "title-moved",
        "value-moved", "axis-moved", "right-value-on-the-wrong-axis", "renamed-axis-moved", "folded"])
async def test_a_block_that_no_longer_fits_the_seed_is_not_served(change):
    row = tee()
    change(row["seed_data"])
    product = await v1(row)
    assert LISTED_OPTIONS_KEY not in product
    assert LISTED_OPTIONS_KEY not in _canonicalize_search_product(product)


@pytest.mark.asyncio
async def test_the_same_label_written_another_way_still_fits():
    row = tee()
    row["seed_data"]["variants"][0].update(title="Harbor Tee - Black / S", options={"Shade": " black "})
    assert (await v1(row))[LISTED_OPTIONS_KEY] == EXPECTED


def page_read(row, *titles):
    """The variants as a page refresh stores them: the same ids, the shop's whole label, no `options`."""
    row["seed_data"]["variants"] = [
        {"variant_id": str(BASE + n), "title": title, "price": "24.00", "currency": "USD", "availability": "in_stock"}
        for n, title in enumerate(titles, 1)]
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("titles", [
    ("Black / S", "Black / M", "Red / S", "Red / M"),
    ("S / Black", "M / Black", "S / Red", "M / Red"),
    ("Harbor Tee - Black / S", "Harbor Tee - Black / M", "Harbor Tee - Red / S", "Harbor Tee - Red / M"),
])
async def test_a_page_read_that_changed_no_label_keeps_the_list(titles):
    assert (await v1(page_read(tee(), *titles)))[LISTED_OPTIONS_KEY] == EXPECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("titles", [
    # Black became Onyx, and the variants kept their ids.
    ("Onyx / S", "Onyx / M", "Red / S", "Red / M"),
    # The shop swapped two labels: every word is still one the block lists.
    ("Red / S", "Red / M", "Black / S", "Black / M"),
    ("Black / M", "Black / S", "Red / S", "Red / M"),
    # One renamed variant is enough.
    ("Black / S", "Black / M", "Red / S", "Crimson / M"),
    # A label that leaves out an option cannot show that it is unchanged.
    ("S", "M", "S", "M"),
    ("Harbor Tee - S", "Harbor Tee - M", "Harbor Tee - S", "Harbor Tee - M"),
    # One that says more than the block does.
    ("Black / S / Slim", "Black / M / Slim", "Red / S / Slim", "Red / M / Slim"),
    ("Black / S / S", "Black / M", "Red / S", "Red / M"),
    ("Blackish / S", "Black / M", "Red / S", "Red / M"),
    ("Blacks", "Black / M", "Red / S", "Red / M"),
    ("Harbor Tee", "Harbor Tee", "Harbor Tee", "Harbor Tee"),
    ("", "", "", ""),
], ids=["renamed", "swapped-color", "swapped-size", "one-renamed", "size-only", "size-only-after-the-title", "extra-option",
        "repeated", "longer-word", "no-separator", "title-only", "no-label"])
async def test_a_renamed_or_swapped_option_retires_the_list(titles):
    product = await v1(page_read(tee(), *titles))
    assert [v["variant_id"] for v in product["variants"]] == list(EXPECTED["variants"])
    assert LISTED_OPTIONS_KEY not in product
    assert LISTED_OPTIONS_KEY not in _canonicalize_search_product(product)


@pytest.mark.asyncio
async def test_a_new_title_beside_an_old_option_pair_retires_the_list():
    row = tee()
    row["seed_data"]["variants"][0]["title"] = "Onyx / S"
    assert LISTED_OPTIONS_KEY not in await v1(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("axes,rows", [
    ([("Size", ["S", "M"]), ("Color", ["Black", "Red"])], [("S", "Black"), ("M", "Red")]),
    # The picker shows neither option, so the import stores no pair.
    ([("Material", ["Oak"]), ("Finish", ["Matte", "Gloss"])], [("Oak", "Matte"), ("Oak", "Gloss")]),
    # A value with the separator inside it.
    ([("Color", ["Black / White", "White / Black"]), ("Size", ["S"])], [("Black / White", "S"), ("White / Black", "S")]),
])
async def test_every_label_the_import_or_a_page_read_writes_keeps_the_list(axes, rows):
    wanted = {str(BASE + n): list(values) for n, values in enumerate(rows, 1)}
    row = seed_row(axes, rows)
    assert (await v1(row))[LISTED_OPTIONS_KEY]["variants"] == wanted
    assert (await v1(page_read(row, *(" / ".join(v) for v in rows))))[LISTED_OPTIONS_KEY]["variants"] == wanted


@pytest.mark.asyncio
async def test_only_a_search_product_carries_the_list():
    req = type("FakeRequest", (), {"base_url": "https://api.example/"})()
    detail = await agent_api._build_external_seed_product(req=req, seed_row=tee(), allowed_domains=[HOST])
    assert detail["variants"] and LISTED_OPTIONS_KEY not in detail


@pytest.mark.asyncio
async def test_the_search_loader_asks_for_the_list(monkeypatch):
    async def fetch(**kwargs):
        return {"rows": [tee()], "total_count": 1, "query_ms": 1, "query_timeout": False, "table_missing": False}

    monkeypatch.setattr(agent_api, "fetch_external_seed_rows", fetch)
    req = type("FakeRequest", (), {"base_url": "https://api.example/"})()
    [product] = await agent_api._load_external_seed_products_for_search(req=req, query="harbor tee black", limit=8)
    assert product[LISTED_OPTIONS_KEY] == EXPECTED


@pytest.mark.asyncio
async def test_a_cached_product_loses_the_list_when_the_switch_goes_off(monkeypatch):
    product = await v1(tee())
    monkeypatch.setitem(agent_api._EXTERNAL_SEED_SEARCH_CACHE, "k", {"expires_at": float("inf"), "products": [product]})
    assert agent_api._get_cached_external_seed_products("k") == [product]
    monkeypatch.delenv(LISTED_OPTIONS_FLAG)
    [cached] = agent_api._get_cached_external_seed_products("k")
    assert cached == {k: v for k, v in product.items() if k != LISTED_OPTIONS_KEY}
    assert LISTED_OPTIONS_KEY in product


@pytest.mark.asyncio
@pytest.mark.parametrize("length,kept", [(60, True), (120, False)])
async def test_a_very_large_list_is_not_served(length, kept):
    colors = [f"{i:02d} " + "x" * (length - 3) for i in range(40)]
    block = (await v1(seed_row([("Color", colors)], [(c,) for c in colors]))).get(LISTED_OPTIONS_KEY)
    assert bool(block) is kept
    if block:
        assert len(json.dumps(block, ensure_ascii=False).encode()) <= 8 * 1024


@pytest.mark.asyncio
async def test_a_product_without_options_has_none_to_list():
    row = seed_row([("Title", ["Default Title"])], [("Default Title",)])
    assert row["seed_data"][OPTION_EVIDENCE_KEY]["options"] == []
    assert LISTED_OPTIONS_KEY not in await v1(row)


@pytest.mark.asyncio
async def test_a_price_that_needs_a_live_check_carries_no_options(monkeypatch):
    row = tee()
    served = await v1(row)
    monkeypatch.setattr(agent_api, "external_referral_live_verification_reasons", lambda status: ["stale_snapshot"])
    withheld = await v1(row)
    assert withheld["commerce_verification"]["required"] is True
    for product in (withheld, dict(served, commerce_verification=withheld["commerce_verification"])):
        assert LISTED_OPTIONS_KEY not in _canonicalize_search_product(product)
    assert LISTED_OPTIONS_KEY not in withheld


@pytest.mark.asyncio
async def test_v2_drops_the_block_when_it_serves_other_variants():
    product = await v1(tee())
    for variants in (product["variants"][1:], product["variants"] + [{"variant_id": "x"}], []):
        assert LISTED_OPTIONS_KEY not in _canonicalize_search_product(dict(product, variants=variants))
    for bad in ("text", [], {"variants": []}):
        assert LISTED_OPTIONS_KEY not in _canonicalize_search_product(dict(product, **{LISTED_OPTIONS_KEY: bad}))


# ---- the contract with the gateway ------------------------------------------------------------------------

#: The same file is checked in to the gateway (tests/fixtures/search_listed_options_v2.json), whose tests
#: read it as the backend's answer. Regenerate both with UPDATE_SEARCH_CONTRACT=1 and copy it over.
CONTRACT = Path(__file__).parent / "fixtures" / "search_listed_options_v2.json"


async def _contract_products():
    shades = [f"Shade {i:02d}" for i in range(1, 21)]
    rows = {
        "every_combination": tee(),
        # Black / M is not in the list the shop sent.
        "missing_combination": seed_row([("Color", ["Black", "Red"]), ("Size", ["S", "M"])],
                                        [("Black", "S"), ("Red", "S"), ("Red", "M")]),
        # The shop lists a size no variant has: some variant is missing.
        "value_without_variant": seed_row([("Color", ["Black", "Red"]), ("Size", ["S", "M", "L"])],
                                          [("Black", "S"), ("Black", "M"), ("Red", "S"), ("Red", "M")]),
        "over_the_display_cap": seed_row([("Color", shades), ("Size", ["S", "M"])],
                                         [(c, s) for c in shades for s in ("S", "M")]),
    }
    out = {}
    for name, row in rows.items():
        product = _canonicalize_search_product(await v1(row))
        # A read time is the only thing that differs between two runs.
        product["provenance"]["freshness_ts"] = None
        for offer in product["offers"]:
            offer["freshness_ts"] = None
        out[name] = product
    return json.loads(json.dumps(out))


@pytest.mark.asyncio
async def test_the_gateway_fixture_is_what_search_serves():
    products = await _contract_products()
    if os.getenv("UPDATE_SEARCH_CONTRACT") == "1":
        CONTRACT.write_text(json.dumps(products, indent=1, sort_keys=True) + "\n")
    assert json.loads(CONTRACT.read_text()) == products
    assert [p[LISTED_OPTIONS_KEY]["all_values_seen"] for p in products.values()] == [True, True, False, True]
