"""SHOPLINE US full files. Only the two partner API routes on the configured `api_host` receive agent headers.

The API host is configuration (`api_host`), never code: the example config and the tests use reserved `.example`
names. The signing rule is the exact host and the exact two routes: `/v1/merchants` and
`/v1/markets/US/stores/<id>/products`.
"""

import hashlib
import ipaddress
import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from services import ucp_request_signing as signing

from . import contract as spec
from .contract import require
from .transport import FeedError, agent_headers, checked

ADAPTER = "shopline_direct"
PRODUCT_PATH = re.compile(r"/v1/markets/US/stores/([A-Za-z0-9_-][A-Za-z0-9._-]{0,255})/products")
ROSTER = "shopline-merchants"
MARKET = {"address_country": "US", "currency": "USD"}
#: The largest file one request reads (roster or one store's products), before any poll budget.
MAX_FILE_BYTES = 128 << 20
DEFAULT_MAX_MERCHANTS = 10_000
MAX_MERCHANTS_CEILING = 1_000_000
DEFAULT_MAX_BAD_ROSTER_RATIO = 0.05
DEFAULT_MAX_HOLD = "P7D"
#: A lowercase DNS name: no trailing dot, no port, no IP literal (the last label starts with a letter).
_DNS = re.compile(r"(?=.{4,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BOOLEANS = ("require_digest", "allow_empty_roster", "allow_empty_products")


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


def flag(cfg, name):
    return cfg.get(name, name == "require_digest")


def max_merchants(cfg):
    value = cfg.get("max_merchants", DEFAULT_MAX_MERCHANTS)
    require(type(value) is int and 1 <= value <= MAX_MERCHANTS_CEILING, "bad_max_merchants")
    return value


def max_bad_roster_ratio(cfg):
    value = cfg.get("max_bad_roster_ratio", DEFAULT_MAX_BAD_ROSTER_RATIO)
    require(type(value) in (int, float) and 0 <= value < 1, "bad_max_bad_roster_ratio")
    return float(value)


def interval(cfg):
    return spec.cadence(cfg.get("interval", "P1D"))


def max_hold(cfg):
    """Seconds a store's copy may go without being refreshed (published or re-verified) before it is retired."""
    return spec.cadence(cfg.get("max_hold", DEFAULT_MAX_HOLD))


def via_url(cfg):
    return cfg.get("delivery") == "download_url"


def validate(cfg, *, writing=False):
    spec.validate_source(cfg)
    require("US" in spec.terms_of(cfg)["scope_markets"], "shopline_out_of_scope")
    spec.limits_of(cfg)
    require(
        not {"business_profile", "list_endpoint", "merchant", "catalogs", "max_skipped_ratio"} & cfg.keys(),
        "mixed_feed_config",
    )
    require("allow_empty" not in cfg, "allow_empty_is_split")  # allow_empty_roster / allow_empty_products
    for name in _BOOLEANS:
        require(type(flag(cfg, name)) is bool, "bad_" + name)
    require(cfg.get("delivery", "direct") in ("direct", "download_url"), "bad_delivery")
    if via_url(cfg):
        require(cfg.get("file_hosts"), "missing_file_hosts")
        require(max_bad_roster_ratio(cfg) == 0, "partial_roster_forbidden")
        require(cfg.get("snapshot_order") in ("last_modified", "latest_full"), "bad_snapshot_order")
        field = cfg.get("download_url_field", "")
        require(isinstance(field, str) and re.fullmatch("[a-zA-Z0-9_]{0,64}", field), "bad_url_field")
        if writing and cfg["snapshot_order"] == "latest_full":
            require(cfg["terms"].get("latest_full_guaranteed") is True, "latest_full_not_confirmed")
    else:
        require(spec.require_digest(cfg) or not writing, "digest_required_for_copy")
    require(max_hold(cfg) > interval(cfg), "max_hold_not_above_interval")
    max_merchants(cfg)
    max_bad_roster_ratio(cfg)
    for key in ("merchant_encoding", "product_encoding"):
        require(cfg.get(key) in ("jsonl", "jsonl.gz"), "bad_shopline_encoding")
    api = api_host(cfg)
    hosts = cfg.get("file_hosts", [])
    require(isinstance(hosts, list) and len(set(map(str, hosts))) == len(hosts), "bad_file_hosts")
    for host in hosts:
        require(dns_name(host, "bad_file_hosts") != api, "bad_file_hosts")


_AMBIGUOUS_URL_KEYS = frozenset({
    "urls", "files", "items", "feeds", "next_cursor", "next_page", "next_url", "pagination",
})


def _contains_url(value):
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            lower = item.strip().lower()
            if lower.startswith(("http://", "https://")):
                return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def product_host(url, cfg):
    api = api_host(cfg)
    host, target = checked(url, [api, *cfg.get("file_hosts", [])])
    require(not via_url(cfg) or host == api, "unsigned_product_endpoint")
    if host == api:
        if via_url(cfg):
            parts = urlsplit(url)
            authority, wire_path, wire_query = signing.wire_components(url)
            require(
                not url.endswith("?")
                and host == authority
                and target == wire_path + (wire_query or "")
                and wire_path == parts.path
                and url == f"https://{api}{target}"
                and PRODUCT_PATH.fullmatch(parts.path),
                "bad_shopline_product_path",
            )
        else:
            require(url == f"https://{api}{target}" and PRODUCT_PATH.fullmatch(target), "bad_shopline_product_path")
    return host


def download_url(data, cfg):
    # No redirects, recursive URL discovery or forwarding the API signature to object storage.
    if data.content_digest is not None:
        spec.verify_digest(data, data.content_digest)
    try:
        raw = data.body.read(16385)
        require(len(raw) <= 16384, "url_response_too_large")
        text = raw.decode("utf-8").strip()
        require(bool(text), "bad_download_response")
        field = cfg.get("download_url_field")
        if field:
            parsed = json.loads(
                text,
                parse_constant=spec._no_constants,
                parse_float=spec._finite_float,
                object_pairs_hook=spec._unique_object,
            )
            require(isinstance(parsed, dict) and field in parsed, "bad_download_response")
            require(not (_AMBIGUOUS_URL_KEYS & set(parsed)), "bad_download_response")
            for other_key, other_val in parsed.items():
                if other_key != field:
                    require(not _contains_url(other_val), "bad_download_response")
            url = parsed[field]
            require(isinstance(url, str) and bool(url) and url == url.strip(), "bad_download_response")
        elif text.startswith('"'):
            url = json.loads(text, parse_constant=spec._no_constants)
            require(isinstance(url, str) and bool(url) and url == url.strip(), "bad_download_response")
        else:
            require(not text.startswith(("{", "[")) and not any(ch.isspace() for ch in text), "bad_download_response")
            url = text
    except FeedError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError):
        raise FeedError("bad_download_response") from None
    host, _ = checked(url, cfg["file_hosts"])
    require(urlsplit(url).path not in ("", "/"), "missing_file_path")
    return url, host


def product_link_checked(url, domains, *, code="bad_product_url"):
    """Validate a product or variant PDP URL against the merchant's domains, preserving valid query and fragment."""
    require(isinstance(url, str) and bool(url), code)
    base, sep, frag = url.partition("#")
    if sep:
        require(not any(ord(c) <= 0x20 or ord(c) == 0x7F for c in frag), code)
    checked(base, domains)


@asynccontextmanager
async def snapshot(request, cfg, published, budget, *, merchant=None):
    # Never derive a URL from merchant_id, store_id or the merchant's profile.
    url = merchants_url(cfg) if merchant is None else merchant.url
    host = api_host(cfg) if merchant is None else product_host(url, cfg)
    headers = agent_headers(url, cfg["agent_profile"], published=published) if host == api_host(cfg) else None
    budget.add("files", 1)
    remaining = budget.limits["compressed_bytes"] - budget.used["compressed_bytes"]
    require(remaining > 0, "poll_cap_compressed_bytes")
    if via_url(cfg):
        async with request(url, hosts=[host], headers=headers, limit=min(remaining, 16384)) as control:
            budget.add("compressed_bytes", control.size)
            url, host = download_url(control, cfg)
            remaining -= control.size
            require(remaining > 0, "poll_cap_compressed_bytes")
        headers = None
    async with request(url, hosts=[host], headers=headers, limit=min(remaining, MAX_FILE_BYTES)) as data:
        budget.add("compressed_bytes", data.size)
        if data.content_digest is not None:
            spec.verify_digest(data, data.content_digest)
        else:
            require(not spec.require_digest(cfg), "missing_digest")
            if via_url(cfg):
                encoding = cfg["product_encoding" if merchant else "merchant_encoding"]
                require(data.length_verified or encoding == "jsonl.gz", "unverified_transfer")
        yield data


def modified(data):
    """Use the origin's file timestamp, never the time this process happened to fetch it."""
    try:
        timestamp = parsedate_to_datetime(data.modified)
    except (ValueError, TypeError, OverflowError):
        raise FeedError("missing_or_invalid_last_modified") from None
    require(timestamp.tzinfo is not None, "missing_or_invalid_last_modified")
    return timestamp


def lines_of(data, budget, encoding):
    for record in spec.jsonl_rows(data, budget, compressed=encoding == "jsonl.gz", unique_keys=True, bom=True):
        budget.add("records", 1)
        yield record


def empty_allowed(cfg, name, data):
    """An empty full file withdraws everything it covers: only when configured, and only with a verified digest."""
    require(flag(cfg, name) and data.content_digest is not None, "empty_shopline_file")


def records(data, budget, cfg, encoding):
    # A skipped line in a store's full file would silently withdraw that product: the whole file is refused.
    count = 0
    for record in lines_of(data, budget, encoding):
        if isinstance(record, spec.Skip):
            raise FeedError(record.code)
        require(isinstance(record, dict), "bad_shopline_record")
        count += 1
        yield record
    if not count:
        empty_allowed(cfg, "allow_empty_products", data)


def fold(host):
    """The form two merchants' domains are compared in: lowercase, no trailing dot, one leading `www.` dropped."""
    host = host.lower().removesuffix(".")
    return host.removeprefix("www.")


def mark(value):
    """A short one-way key for a merchant id, domain or feed name in poll state, which keeps no record content."""
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def domain_key(host):
    return mark("domain:" + fold(host))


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


@dataclass
class Roster:
    """An accepted roster: its valid merchants, and what was refused row by row.

    A refused row is skipped and counted by code. A merchant id named by a refused row (`protected`) is not withdrawn:
    its held store copy stays as it was (neither retired nor refreshed, so `max_hold` still retires it), and its held
    roster row is carried only while that row was last seen valid within `max_hold`. A refused row whose merchant id
    cannot be read protects no one: a held merchant no valid row names is dropped as usual."""

    merchants: dict = field(default_factory=dict)
    skipped: Counter = field(default_factory=Counter)
    protected: set = field(default_factory=set)
    total: int = 0

    def refuse(self, code, merchant_id=None):
        self.skipped[code] += 1
        if spec._identifier(merchant_id):
            self.protected.add(merchant_id)

    def ids(self):
        return {m.row.merchant_id for m in self.merchants.values()}

    def settle(self, held, memory, now, limit):
        """Held merchant rows (merchant id -> spec.Merchant) to carry into the new roster copy.

        `memory` maps a held merchant id to (when its row was last seen valid, its folded domain keys). A protected
        merchant's row is carried while `now - seen <= limit`, and then claims every one of its domains: a valid row
        that claims one is refused too (`conflicting_held_domain`), until nothing overlaps. Past the limit the row is
        not carried and its claim lapses."""
        while True:
            carried = {
                mid: row
                for mid, row in held.items()
                if mid in self.protected and mid in memory and now - memory[mid][0] <= limit
            }
            claimed = set().union(*(memory[mid][1] for mid in carried))
            clash = [n for n, m in self.merchants.items() if claimed & {domain_key(d) for d in m.domains}]
            if not clash:
                return carried
            for name in clash:
                self.refuse("conflicting_held_domain", self.merchants.pop(name).row.merchant_id)

    def remember(self, carried, memory, now):
        """What the next poll needs to carry a row: per merchant (keyed by `mark`), when its row was last seen valid
        (now for a valid row; the original time for a carried one) and its domain keys."""
        kept = {
            mark(m.row.merchant_id): [now, *sorted({domain_key(d) for d in m.domains})] for m in self.merchants.values()
        }
        for mid in carried:
            seen, keys = memory[mid]
            kept[mark(mid)] = [seen, *sorted(keys)]
        return kept

    def check(self, cfg):
        """More than the configured fraction of rows refused refuses the whole roster."""
        bad = sum(self.skipped.values())
        require(bad <= max_bad_roster_ratio(cfg) * self.total, "roster_too_many_bad_rows")
        return self


def roster(data, budget, cfg, held=frozenset()):
    """Read and check the whole roster before any withdrawal, staging or product request.

    File-level problems refuse the whole roster (digest, size, encoding, more rows than `max_merchants`, empty
    without `allow_empty_roster`); one malformed or conflicting row is refused alone (`Roster.refuse`). `held` names
    the active store copies: a valid row whose binding is unchanged from one is the incumbent of its domains."""
    cap = max_merchants(cfg)
    result, candidates = Roster(), []
    for record in lines_of(data, budget, cfg["merchant_encoding"]):
        result.total += 1
        require(result.total <= cap, "roster_over_max_merchants")
        if isinstance(record, spec.Skip):
            result.refuse("row_" + record.code)
            continue
        try:
            candidates.append(parse_merchant(record, cfg))
        except FeedError as error:
            result.refuse(str(error), record.get("merchant_id") if isinstance(record, dict) else None)
    if not result.total:
        empty_allowed(cfg, "allow_empty_roster", data)
    # Every key two rows must not share: the merchant id, the product file (without its query), and each domain
    # (the profile host is one of its domains). Every row of a clash is refused; none wins by its order. One
    # exception: when exactly one row of a domain clash is an incumbent (its whole binding is that of a held copy),
    # the others are refused alone (`conflicting_held_domain`) and the incumbent stays.
    owners = {}
    for index, merchant in enumerate(candidates):
        keys = [("merchant_id", merchant.row.merchant_id), ("path", merchant.binding)]
        keys += [("domain", fold(d)) for d in merchant.domains]
        for key in set(keys):
            owners.setdefault(key, set()).add(index)
    clashes = {}
    for (kind, _), indexes in sorted(owners.items()):
        if len(indexes) > 1:
            incumbents = {i for i in indexes if candidates[i].feed in held} if kind == "domain" else set()
            if len(incumbents) == 1:
                for index in indexes - incumbents:
                    clashes.setdefault(index, "conflicting_held_domain")
            else:
                for index in indexes:
                    clashes.setdefault(index, "conflicting_" + kind)
    for index, merchant in enumerate(candidates):
        mid = merchant.row.merchant_id
        if index in clashes:
            result.refuse(clashes[index], mid)
        elif mid in result.protected:
            # A refused row named the same merchant id: the valid one does not win either.
            result.refuse("conflicting_merchant_id", mid)
        else:
            result.merchants[merchant.feed] = merchant
    return result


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
        # binding cannot be taken for this one's. Preserve valid query and fragment; validate variant URLs too.
        require(isinstance(record.get("url"), str), "bad_product_missing_url")
        product_link_checked(record["url"], merchant.domains, code="bad_product_missing_url")
        try:
            projected = spec.project(
                record, {"id": name}, binding, currency=MARKET["currency"], merchants={mid},
                keep_prices=prices, optional_descriptions=via_url(cfg),
            )
        except spec.Skip as error:
            raise FeedError("bad_product_" + error.code) from None
        for variant in record["variants"]:
            if "url" in variant and variant["url"] is not None:
                product_link_checked(variant["url"], merchant.domains, code="bad_variant_url")
        yield projected
