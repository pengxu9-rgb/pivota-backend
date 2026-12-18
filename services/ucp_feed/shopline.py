"""SHOPLINE US full files. Only the two partner API routes can receive agent headers."""

import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from . import contract as spec
from .contract import require
from .transport import FeedError, agent_headers, checked

ADAPTER = "shopline_direct"
HOST = "feeds-sg.myshopline.com"
MERCHANTS = f"https://{HOST}/v1/merchants"
PRODUCT_PATH = re.compile(r"/v1/markets/US/stores/([A-Za-z0-9_-][A-Za-z0-9._-]{0,255})/products")
ROSTER = "shopline-merchants"
MARKET = {"address_country": "US", "currency": "USD"}


def validate(cfg, *, writing=False):
    spec.validate_source(cfg)
    require("US" in spec.terms_of(cfg)["scope_markets"], "shopline_out_of_scope")
    spec.limits_of(cfg)
    spec.cadence(cfg.get("interval", "P1D"))
    require(spec.require_digest(cfg) or not writing, "digest_required_for_copy")
    require(type(cfg.get("allow_empty", False)) is bool, "bad_allow_empty")
    for key in ("merchant_encoding", "product_encoding"):
        require(cfg.get(key) in ("jsonl", "jsonl.gz"), "bad_shopline_encoding")
    hosts = cfg.get("file_hosts", [])
    require(isinstance(hosts, list), "bad_file_hosts")
    for host in hosts:
        require(isinstance(host, str) and host != HOST, "bad_file_hosts")
        checked(f"https://{host}/", [host])
    require(
        not {"business_profile", "list_endpoint", "merchant", "catalogs", "max_skipped_ratio"} & cfg.keys(),
        "mixed_feed_config",
    )


def product_host(url, cfg):
    host, path = checked(url, [HOST, *cfg.get("file_hosts", [])])
    if host == HOST:
        require(url == f"https://{HOST}{path}" and PRODUCT_PATH.fullmatch(path), "bad_shopline_product_path")
    return host


@asynccontextmanager
async def snapshot(request, cfg, published, budget, *, merchant=None):
    # Never derive a URL from merchant_id, store_id or the merchant's profile.
    url = MERCHANTS if merchant is None else merchant.url
    host = HOST if merchant is None else product_host(url, cfg)
    headers = agent_headers(url, cfg["agent_profile"], published=published) if host == HOST else None
    budget.add("files", 1)
    remaining = budget.limits["compressed_bytes"] - budget.used["compressed_bytes"]
    require(remaining > 0, "poll_cap_compressed_bytes")
    async with request(url, hosts=[host], headers=headers, limit=min(remaining, 128 << 20)) as data:
        budget.add("compressed_bytes", data.size)
        if data.content_digest is not None:
            spec.verify_digest(data, data.content_digest)
        else:
            require(not spec.require_digest(cfg), "missing_digest")
        yield data


def modified(data):
    """Use the origin's file timestamp, never the time this process happened to fetch it."""
    try:
        timestamp = parsedate_to_datetime(data.modified)
    except (ValueError, TypeError, OverflowError):
        raise FeedError("missing_or_invalid_last_modified") from None
    require(timestamp.tzinfo is not None, "missing_or_invalid_last_modified")
    return timestamp


def records(data, budget, cfg, encoding):
    # A skipped line in a full file would silently withdraw that row.
    count = 0
    for record in spec.jsonl_rows(data, budget, compressed=encoding == "jsonl.gz", unique_keys=True):
        budget.add("records", 1)
        require(isinstance(record, dict), "bad_shopline_record")
        count += 1
        yield record
    require(count or (cfg.get("allow_empty") and data.content_digest), "empty_shopline_file")


@dataclass(frozen=True)
class Merchant:
    row: spec.Merchant
    domains: tuple[str, ...]
    profile: str
    url: str

    @property
    def feed(self):
        # A new API store is a new binding. CDN object paths and tickets can rotate daily.
        host = urlsplit(self.url).hostname
        identity = (self.row.merchant_id, self.domains, self.profile, self.url if host == HOST else host)
        return "shopline-us-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def parse_merchant(record, cfg):
    try:
        row = spec.project_merchant(record, {"merchant": {"id_field": "merchant_id", "name_field": "name"}})
    except spec.Skip as error:
        raise FeedError("bad_merchant_" + error.code) from None
    domains = record.get("domains")
    require(isinstance(domains, list) and 1 <= len(domains) <= 64, "bad_shopline_domains")
    normalized = set()
    for value in domains:
        require(isinstance(value, str) and value.isascii() and "." in value, "bad_shopline_domains")
        host = value.lower().removesuffix(".")
        checked(f"https://{host}/", [host])
        normalized.add(host)
    profile = record.get("ucp_profile")
    seller, target = checked(profile, normalized)
    require(target == "/.well-known/ucp" and "?" not in profile, "bad_merchant_profile")
    url = record.get("product_feed_url")
    host = product_host(url, cfg)
    if host == HOST and "store_id" in record:
        require(record["store_id"] == PRODUCT_PATH.fullmatch(urlsplit(url).path)[1], "conflicting_store")
    return Merchant(row._replace(seller_domain=seller), tuple(sorted(normalized)), profile, url)


def roster(data, budget, cfg):
    """Validate the entire roster before any withdrawal, staging or product request."""
    merchants, ids, paths = {}, set(), set()
    for record in records(data, budget, cfg, cfg["merchant_encoding"]):
        require(len(merchants) < budget.limits["files"] - 1, "poll_cap_files")
        merchant = parse_merchant(record, cfg)
        path = merchant.url.partition("?")[0]
        require(merchant.row.merchant_id not in ids and path not in paths, "duplicate_shopline_binding")
        ids.add(merchant.row.merchant_id)
        paths.add(path)
        merchants[merchant.feed] = merchant
    return merchants


def products(data, budget, cfg, merchant):
    mid = merchant.row.merchant_id
    name = merchant.feed
    binding = {"catalogs": {name: {"merchant_id": mid}}}
    prices = spec.terms_of(cfg)["keep_prices"]
    target = urlsplit(merchant.url)
    store_id = PRODUCT_PATH.fullmatch(target.path)[1] if target.hostname == HOST else None
    for record in records(data, budget, cfg, cfg["product_encoding"]):
        for block in (record, record.get("metadata")):
            if isinstance(block, dict):
                require(block.get("merchant_id", mid) == mid, "conflicting_merchant")
                if store_id is not None:
                    require(block.get("store_id", store_id) == store_id, "conflicting_store")
        if "url" in record:
            checked(record["url"], merchant.domains)
        try:
            yield spec.project(
                record, {"id": name}, binding, currency=MARKET["currency"], merchants={mid}, keep_prices=prices
            )
        except spec.Skip as error:
            raise FeedError("bad_product_" + error.code) from None
