"""SHOPLINE US full files. Only the two partner API routes on the configured `api_host` receive agent headers.

The API host is configuration (`api_host`), never code: the example config and the tests use reserved `.example`
names. The signing rule is the exact host and the exact two routes: `/v1/merchants` and
`/v1/markets/US/stores/<id>/products`.
"""

import hashlib
import ipaddress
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
PRODUCT_PATH = re.compile(r"/v1/markets/US/stores/([A-Za-z0-9_-][A-Za-z0-9._-]{0,255})/products")
ROSTER = "shopline-merchants"
MARKET = {"address_country": "US", "currency": "USD"}
#: The largest file one request reads (roster or one store's products), before any poll budget.
MAX_FILE_BYTES = 128 << 20
#: A lowercase DNS name: no trailing dot, no port, no IP literal (the last label starts with a letter).
_DNS = re.compile(r"(?=.{4,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")


def dns_name(value, code):
    require(isinstance(value, str) and _DNS.fullmatch(value), code)
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        raise FeedError(code)
    try:
        checked(f"https://{value}/", [value])  # pinned_fetch's own name rules (no local suffix)
    except FeedError:
        raise FeedError(code) from None
    return value


def api_host(cfg):
    return dns_name(cfg.get("api_host"), "bad_api_host")


def merchants_url(cfg):
    return f"https://{api_host(cfg)}/v1/merchants"


def validate(cfg, *, writing=False):
    spec.validate_source(cfg)
    require("US" in spec.terms_of(cfg)["scope_markets"], "shopline_out_of_scope")
    spec.limits_of(cfg)
    spec.cadence(cfg.get("interval", "P1D"))
    require(spec.require_digest(cfg) or not writing, "digest_required_for_copy")
    require(type(cfg.get("allow_empty", False)) is bool, "bad_allow_empty")
    for key in ("merchant_encoding", "product_encoding"):
        require(cfg.get(key) in ("jsonl", "jsonl.gz"), "bad_shopline_encoding")
    api = api_host(cfg)
    hosts = cfg.get("file_hosts", [])
    require(isinstance(hosts, list) and len(set(map(str, hosts))) == len(hosts), "bad_file_hosts")
    for host in hosts:
        require(dns_name(host, "bad_file_hosts") != api, "bad_file_hosts")
    require(
        not {"business_profile", "list_endpoint", "merchant", "catalogs", "max_skipped_ratio"} & cfg.keys(),
        "mixed_feed_config",
    )


def product_host(url, cfg):
    api = api_host(cfg)
    host, path = checked(url, [api, *cfg.get("file_hosts", [])])
    if host == api:
        require(url == f"https://{api}{path}" and PRODUCT_PATH.fullmatch(path), "bad_shopline_product_path")
    return host


@asynccontextmanager
async def snapshot(request, cfg, published, budget, *, merchant=None):
    # Never derive a URL from merchant_id, store_id or the merchant's profile.
    url = merchants_url(cfg) if merchant is None else merchant.url
    host = api_host(cfg) if merchant is None else product_host(url, cfg)
    headers = agent_headers(url, cfg["agent_profile"], published=published) if host == api_host(cfg) else None
    budget.add("files", 1)
    remaining = budget.limits["compressed_bytes"] - budget.used["compressed_bytes"]
    require(remaining > 0, "poll_cap_compressed_bytes")
    async with request(url, hosts=[host], headers=headers, limit=min(remaining, MAX_FILE_BYTES)) as data:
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
    for record in spec.jsonl_rows(data, budget, compressed=encoding == "jsonl.gz", unique_keys=True, bom=True):
        budget.add("records", 1)
        if isinstance(record, spec.Skip):
            raise FeedError(record.code)
        require(isinstance(record, dict), "bad_shopline_record")
        count += 1
        yield record
    require(count or (cfg.get("allow_empty") and data.content_digest), "empty_shopline_file")


def fold(host):
    """The form two merchants' domains are compared in: lowercase, no trailing dot, one leading `www.` dropped."""
    host = host.lower().removesuffix(".")
    return host.removeprefix("www.")


@dataclass(frozen=True)
class Merchant:
    row: spec.Merchant
    domains: tuple[str, ...]
    profile: str
    url: str
    store_id: str | None = None

    @property
    def binding(self):
        """The product file without its query: signed tickets rotate in the query, the path is the binding."""
        parts = urlsplit(self.url)
        return f"https://{parts.hostname}{parts.path}"

    @property
    def feed(self):
        # A new store, product file path, domain set or profile is a new binding: the old copy is retired, never
        # moved. Only a query (a signed ticket) may change while the copy stays.
        identity = (self.row.merchant_id, self.domains, self.profile, self.binding, self.store_id)
        return "shopline-us-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def parse_merchant(record, cfg):
    require(isinstance(record, dict), "bad_shopline_record")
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
    store_id = None
    if "store_id" in record:
        store_id = spec.ident(record["store_id"], "conflicting_store")
    if host == api_host(cfg):
        from_url = PRODUCT_PATH.fullmatch(urlsplit(url).path)[1]
        require(store_id in (None, from_url), "conflicting_store")
        store_id = from_url
    return Merchant(row._replace(seller_domain=seller), tuple(sorted(normalized)), profile, url, store_id)


def roster(data, budget, cfg):
    """Validate the entire roster before any withdrawal, staging or product request."""
    merchants, owners = {}, {}
    for record in records(data, budget, cfg, cfg["merchant_encoding"]):
        require(len(merchants) < budget.limits["files"] - 1, "poll_cap_files")
        merchant = parse_merchant(record, cfg)
        # Two rows never share a merchant id, a product file (without its query) or a domain (the profile host is one
        # of its domains).
        keys = {("merchant_id", merchant.row.merchant_id), ("path", merchant.binding)}
        keys |= {("domain", fold(d)) for d in merchant.domains}
        for kind, value in keys:
            require((kind, value) not in owners, "conflicting_" + kind)
        owners.update(dict.fromkeys(keys))
        merchants[merchant.feed] = merchant
    return merchants


def products(data, budget, cfg, merchant):
    mid = merchant.row.merchant_id
    name = merchant.feed
    binding = {"catalogs": {name: {"merchant_id": mid}}}
    prices = spec.terms_of(cfg)["keep_prices"]
    for record in records(data, budget, cfg, cfg["product_encoding"]):
        for block in (record, record.get("metadata")):
            if isinstance(block, dict):
                require(block.get("merchant_id", mid) == mid, "conflicting_merchant")
                if merchant.store_id is not None:
                    require(block.get("store_id", merchant.store_id) == merchant.store_id, "conflicting_store")
        # Every product names its page, on one of this merchant's domains: a file served under another merchant's
        # binding cannot be taken for this one's.
        require(isinstance(record.get("url"), str), "bad_product_missing_url")
        checked(record["url"], merchant.domains)
        try:
            yield spec.project(
                record, {"id": name}, binding, currency=MARKET["currency"], merchants={mid}, keep_prices=prices
            )
        except spec.Skip as error:
            raise FeedError("bad_product_" + error.code) from None
