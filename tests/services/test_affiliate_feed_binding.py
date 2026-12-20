"""A job can carry a registry identity. Feed data alone cannot grant access."""
import json

import pytest

from services.catalog_enrichment_agent.ingestion import ingest_validated_jsonl
from services.retailer_ingest import affiliate_feed as af

BINDING = {"program_id": "afp_" + "a" * 24, "advertiser_id": "0007", "network": "impact"}
FEED = {
    **BINDING, "url_env": "AFFILIATE_FEED_FIXTURE", "format": "json",
    "retailer_host": "shop.example", "link_hosts": ["track.example"],
    "fields": {key: key for key in af.REQUIRED_FIELDS},
}
ROW = {
    "id": "987654321", "title": "Berry balm", "brand": "Fruit",
    "product_url": "https://shop.example/products/berry",
    "link": "https://track.example/ref/source", "price": "10.00", "currency": "USD",
    "program_id": "afp_" + "b" * 24, "advertiser_id": "not-the-source",
}


def records(feed):
    return af.feed_rows_to_records([ROW], feed, vendors=["Fruit"], category_path="beauty", currency="USD")


def test_only_job_binding_and_declared_market_enter_offer_provenance():
    items = records(af.validate_feed_options(FEED))
    payload = ingest_validated_jsonl(items, market="US")
    [offer] = payload["offers"]
    data = json.loads(offer["offer_payload"])
    assert data["affiliate_binding"] == {**BINDING, "market": "US"}
    assert data["validated_at"] == "affiliate_feed:impact"
    assert data["canonical_url"] == ROW["product_url"]
    assert data["destination_url"] == ROW["link"]
    assert BINDING["program_id"] not in json.dumps(payload["seeds"], default=str)
    assert BINDING["program_id"] not in json.dumps(payload["pdps"], default=str)
    assert "affiliate_binding" not in json.loads(ingest_validated_jsonl(items)["offers"][0]["offer_payload"])


def test_legacy_job_preserves_feed_shape_but_cannot_supply_entitlement():
    feed = {k: v for k, v in FEED.items() if k not in ("program_id", "advertiser_id")}
    items = records(af.validate_feed_options(feed))
    assert "affiliate_binding" not in items[0]["offers"][0]
    payload = ingest_validated_jsonl(items, market="US")
    assert "affiliate_binding" not in json.loads(payload["offers"][0]["offer_payload"])


@pytest.mark.parametrize("key,value", [
    ("network", "impact "), ("network", "Impact"), ("program_id", "afp_SHORT"),
    ("program_id", None), ("advertiser_id", None), ("advertiser_id", "a" * 65),
    ("advertiser_id", "*"), ("advertiser_id", 7), ("advertiser_id", " 7"),
])
def test_explicit_provenance_is_all_or_nothing(key, value):
    bad = {**FEED, key: value}
    if value is None:
        del bad[key]
    with pytest.raises(af.FeedError):
        af.validate_feed_options(bad)
    with pytest.raises(af.FeedError):
        records(bad)


def test_mismatched_feed_stamp_does_not_survive_replanning():
    items = records(FEED)
    items[0]["offers"][0]["validated_at"] = "affiliate_feed:cj"
    with pytest.raises(af.FeedError):
        ingest_validated_jsonl(items, market="US")
