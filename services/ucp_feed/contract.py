"""UCP Bulk Feed reader rules: common.feed and catalog.feed of the configured UCP version.

Checked against the draft schemas (common/feed.json, shopping/catalog_feed.json, shopping/types/product.json and
variant.json, common/types/description.json, price.json, price_range.json). Snapshot-level problems raise FeedError
and refuse that feed's snapshot; a malformed RECORD raises Skip, is counted by its reason and the rest of the file is
read (the specification's "skip an individual malformed record"). The merchant record layout is provisioned per partner.
"""

import base64
import gzip
import hmac
import json
import math
import re
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, time
from decimal import Decimal
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import urlsplit

from .transport import FeedError, checked

COMMON = "dev.ucp.common.feed"
CATALOG = "dev.ucp.shopping.catalog.feed"
JSONL = "dev.ucp.shopping.catalog.jsonl"
PARQUET = "dev.ucp.shopping.catalog.parquet"
DEFAULT_VERSION = "draft"
MAX_RECORD = 4 << 20  # one JSON line
MAX_EXPANDED = 1024 << 20  # one file, decompressed
PARQUET_BATCH_ROWS = 256
PARQUET_BATCH_BYTES = 64 << 20
#: One row group or column chunk is decoded whole; its declared uncompressed size is checked BEFORE it is read.
PARQUET_ROW_GROUP_BYTES = 128 << 20
#: Blank lines read nothing but cost time: a file with more of them than this is refused.
MAX_BLANK_LINES = 10_000
MAX_AMOUNT = 9007199254740991  # common/types/amount.json
DEFAULT_MAX_SKIPPED_RATIO = 0.01
#: Per poll, across every feed of the source. A starting value; a config's `limits` may lower or raise each.
DEFAULT_LIMITS = {
    "files": 1000,
    "records": 5_000_000,
    "compressed_bytes": 4 << 30,
    "decompressed_bytes": 16 << 30,
}
#: What `keep_prices: false` removes after validation, before anything is written (ADR-031 Amendment 3 item 7).
PRODUCT_PRICE_FIELDS = ("price_range", "list_price_range")
VARIANT_PRICE_FIELDS = ("price", "list_price", "unit_price", "availability")
_GTIN_TYPES = ("GTIN", "UPC", "EAN", "JAN", "ISBN")


def require(ok, code):
    if not ok:
        raise FeedError(code)


class Skip(Exception):
    """One malformed record. Its message is a reason code; the record is counted, never logged."""

    @property
    def code(self):
        return str(self)


def reject(ok, reason):
    if not ok:
        raise Skip(reason)


@contextmanager
def shaped(code):
    """A document missing a member, or with one of the wrong type, refuses with a code rather than a KeyError."""
    try:
        yield
    except (KeyError, TypeError, AttributeError, IndexError, ValueError) as error:
        if isinstance(error, FeedError):
            raise
        raise FeedError(code) from None


def _identifier(value):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and "\x00" not in value
        and len(value.encode("utf-8", "surrogatepass")) <= 512
    )


def ident(value, code="bad_identifier"):
    require(_identifier(value), code)
    return value


def record_ident(value, reason="bad_identifier"):
    reject(_identifier(value), reason)
    return value


def field(record, path, reason="missing_field"):
    for part in path.split("."):
        reject(isinstance(record, dict) and part in record, reason)
        record = record[part]
    return record_ident(record, reason)


# --- configuration ---------------------------------------------------------------------------------------------


def version_of(cfg):
    """The UCP version literal this source speaks: `draft`, or a released YYYY-MM-DD version. One value, kept equal to
    the gateway's UCP_FEED_PROFILE_VERSION (the job checks it when that variable is set)."""
    value = cfg.get("ucp_version", DEFAULT_VERSION)
    ok = value == DEFAULT_VERSION
    if not ok and isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            date.fromisoformat(value)
            ok = True
        except ValueError:
            ok = False
    require(ok, "bad_ucp_version")
    return value


def terms_of(cfg):
    """The source's terms block. Without it the lane does not run. `keep_prices` defaults to false for every source."""
    terms = cfg.get("terms")
    require(isinstance(terms, dict), "missing_terms")
    ident(terms.get("grant"), "missing_terms_grant")
    require(type(terms.get("keep")) is bool, "bad_terms_keep")
    keep_prices = terms.get("keep_prices", False)
    require(type(keep_prices) is bool, "bad_terms_keep_prices")
    markets = terms.get("scope_markets")
    require(
        isinstance(markets, list)
        and markets
        and all(isinstance(m, str) and re.fullmatch("[A-Z]{2}", m) for m in markets)
        and len(set(markets)) == len(markets),
        "bad_terms_scope_markets",
    )
    return {
        "grant": terms["grant"],
        "keep": terms["keep"],
        "keep_prices": keep_prices,
        "scope_markets": frozenset(markets),
    }


def limits_of(cfg):
    given = cfg.get("limits", {})
    require(isinstance(given, dict) and set(given) <= set(DEFAULT_LIMITS), "bad_limits")
    limits = {**DEFAULT_LIMITS, **given}
    require(all(type(v) is int and v > 0 for v in limits.values()), "bad_limits")
    return limits


def max_skipped_ratio(cfg):
    value = cfg.get("max_skipped_ratio", DEFAULT_MAX_SKIPPED_RATIO)
    require(type(value) in (int, float) and 0 <= value < 1, "bad_max_skipped_ratio")
    return float(value)


def require_digest(cfg):
    value = cfg.get("require_digest", True)
    require(type(value) is bool, "bad_require_digest")
    return value


def validate_source(cfg):
    require(isinstance(cfg, dict), "bad_config")
    with shaped("bad_config"):
        ident(cfg["source"])
        version_of(cfg)
        terms_of(cfg)
        agent = cfg["agent_profile"]
        agent_host, _ = checked(agent, {urlsplit(agent).hostname})
        path = "/.well-known/ucp-agent-feed"
        if cfg.get("adapter") == "shopline_direct" and cfg.get("delivery") == "download_url":
            slug = cfg.get("agent_slug")
            require(isinstance(slug, str) and re.fullmatch("[a-z][a-z0-9_-]{0,39}", slug), "bad_agent_slug")
            require(re.fullmatch(f"shopline-us:{slug}:[a-z0-9_-]+", cfg["source"]), "wrong_agent_source")
            path += "/" + slug
        else:
            require("agent_slug" not in cfg and not cfg["source"].startswith("shopline-us:"), "wrong_agent_source")
        require(
            urlsplit(agent).path == path and "?" not in agent and agent == f"https://{agent_host}{path}",
            "wrong_agent_profile",
        )


def validate_config(cfg, *, discovery=False):
    validate_source(cfg)
    with shaped("bad_config"):
        for k in ("business_profile", "list_endpoint"):
            url = cfg[k]
            checked(url, {urlsplit(url).hostname})
        if discovery:
            return
        limits_of(cfg)
        max_skipped_ratio(cfg)
        require_digest(cfg)
        require(
            isinstance(cfg["file_hosts"], list) and cfg["file_hosts"],
            "missing_file_hosts",
        )
        require(
            isinstance(cfg["catalogs"], dict) and cfg["catalogs"], "missing_catalogs"
        )
        merchant = cfg.get("merchant")
        if merchant:
            for k in ("feed", "capability", "format", "id_field", "name_field"):
                ident(merchant[k])
            if "domain_field" in merchant:
                ident(merchant["domain_field"])
            require(
                merchant["capability"] not in (COMMON, CATALOG)
                and merchant["format"] not in (JSONL, PARQUET)
                and merchant["feed"] not in cfg["catalogs"],
                "ambiguous_merchant_config",
            )
        for name, binding in cfg["catalogs"].items():
            ident(name)
            require(
                isinstance(binding, dict)
                and set(binding) in ({"merchant_id"}, {"merchant_field"}),
                "ambiguous_merchant_binding",
            )
            ident(next(iter(binding.values())))
            require(
                "merchant_id" in binding or merchant, "unverified_merchant_binding"
            )


# --- documents -------------------------------------------------------------------------------------------------


def cadence(s):
    # Positive ISO week or day/time durations. Never guess the length of calendar months.
    require(isinstance(s, str), "unsupported_interval")
    m = re.fullmatch(
        r"P(?:(\d+)W|(?:(\d+)D)?(?:T(?=\d)(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?)",
        s,
    )
    require(m, "unsupported_interval")
    w, d, h, minutes, seconds = (float(x or 0) for x in m.groups())
    total = math.ceil((w * 7 + d) * 86400 + h * 3600 + minutes * 60 + seconds)
    require(0 < total <= 366 * 86400, "bad_interval")
    return total


def instant(raw):
    require(isinstance(raw, str) and "T" in raw, "bad_time")
    with shaped("bad_time"):
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    require(value.tzinfo is not None, "missing_timezone")
    return value


def capabilities(document, version):
    with shaped("malformed_document"):
        require(
            not any(
                m.get("type") == "error" or m.get("severity") == "error"
                for m in document.get("messages", [])
            ),
            "feed_error_message",
        )
        caps = document["ucp"]["capabilities"]
        require(
            isinstance(caps, dict)
            and document["ucp"]["version"] == version
            and COMMON in caps,
            "unsupported_common_feed",
        )
        require(
            len(caps[COMMON]) == 1 and caps[COMMON][0]["version"] == version,
            "bad_common_version",
        )
    return caps


def discover(doc, cfg, version):
    caps = capabilities(doc, version)
    with shaped("malformed_business_profile"):
        require(
            any(
                c.get("extends") == COMMON and c["version"] == version
                for c in caps[CATALOG]
            ),
            "catalog_feed_not_advertised",
        )
        endpoint = caps[COMMON][0]["config"]["endpoint"]
    require(endpoint == cfg["list_endpoint"], "unapproved_list_endpoint")
    return endpoint


def inventory(doc, version):
    """Every entry by id. Two entries with one id are neither consumed (returned as `duplicates`), nor removed."""
    capabilities(doc, version)
    require(isinstance(doc.get("feeds"), list), "invalid_feed_list")
    available, duplicates = {}, set()
    for entry in doc["feeds"]:
        require(isinstance(entry, dict), "invalid_feed_list")
        name = ident(entry.get("id"), "invalid_feed_list")
        if name in available:
            duplicates.add(name)
        available[name] = entry
    for name in duplicates:
        del available[name]
    return available, duplicates


def market_of(context):
    """A catalog feed's market: its country and currency, both required (ADR-031 Amendment 3 item 8)."""
    country, currency = context.get("address_country"), context.get("currency")
    require(
        isinstance(country, str) and re.fullmatch("[A-Z]{2}", country),
        "context_missing_market",
    )
    require(
        isinstance(currency, str) and re.fullmatch("[A-Z]{3}", currency),
        "context_missing_currency",
    )
    return country, currency


def check_entry(row, cfg):
    """One selected feed list entry; FeedError refuses this feed only."""
    merchant = cfg.get("merchant", {})
    name = row["id"]
    with shaped("malformed_feed_entry"):
        require("extends" not in row, "supplement_requires_composition")
        require(
            isinstance(row["context"], dict)
            and all(isinstance(x, str) for x in row["context"].values()),
            "bad_context",
        )
        formats = (
            (merchant["format"],) if name == merchant.get("feed") else (JSONL, PARQUET)
        )
        require(row["format"] in formats, "unsupported_format")
        checked(row["manifest"], cfg["file_hosts"])
        instant(row["generated_at"])
        cadence(row["interval"])
        if name != merchant.get("feed"):
            market_of(row["context"])


def selected(doc, cfg, version):
    """(feeds, failed): the configured entries that pass, and the configured entries refused, with their codes."""
    available, duplicates = inventory(doc, version)
    wanted = set(cfg["catalogs"]) | {cfg.get("merchant", {}).get("feed")}
    feeds, failed = {}, {name: "duplicate_feed" for name in duplicates & wanted}
    for name, row in available.items():
        if name not in wanted:
            continue
        try:
            check_entry(row, cfg)
        except FeedError as error:
            failed[name] = str(error)
            continue
        feeds[name] = row
    return feeds, failed


def validate_manifest(doc, row, cfg, version):
    with shaped("malformed_manifest"):
        for attr in ("id", "format", "context", "generated_at"):
            require(doc[attr] == row[attr], "manifest_mismatch")
        require(
            "extends" not in doc
            and instant(doc["expires_at"]) > instant(doc["generated_at"]),
            "invalid_snapshot",
        )
        caps = capabilities(doc, version)
        merchant = cfg.get("merchant", {})
        kind = merchant["capability"] if row["id"] == merchant.get("feed") else CATALOG
        require(
            kind in caps and isinstance(doc["files"], list) and doc["files"],
            "wrong_record_type",
        )
        for name, entries in caps.items():
            if name == COMMON:
                continue
            require(entries, "empty_capability")
            for entry in entries:
                parent = entry["extends"]
                if name == kind:
                    require(
                        parent == COMMON
                        and (name != CATALOG or entry["version"] == version),
                        "wrong_record_parent",
                    )
                else:
                    require(
                        parent == kind
                        or isinstance(parent, list)
                        and kind in parent
                        and COMMON not in parent,
                        "unknown_record_type",
                    )
        urls = set()
        must_digest = require_digest(cfg)
        for item in doc["files"]:
            require(isinstance(item, dict), "malformed_manifest")
            checked(item["url"], cfg["file_hosts"])
            require(item["url"] not in urls, "duplicate_file")
            require(not must_digest or "digest" in item, "missing_digest")
            urls.add(item["url"])


# --- files -----------------------------------------------------------------------------------------------------


def verify_digest(download, value):
    """RFC 9530 Content-Digest dictionary: the sha-256 member must match. No sha-256 member is unverifiable."""
    require(isinstance(value, str) and value.isascii(), "unverifiable_digest")
    members = {}
    for member in value.split(","):
        key, sep, val = member.strip().partition("=")
        require(sep and key, "unverifiable_digest")
        members[key.strip().lower()] = val.strip()
    expected = ":" + base64.b64encode(download.digest).decode() + ":"
    require("sha-256" in members, "unverifiable_digest")
    require(hmac.compare_digest(expected, members["sha-256"]), "digest_mismatch")


class _BadNumber(ValueError):
    pass


def _no_constants(name):
    raise _BadNumber(name)


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):  # 1e400 parses to inf, which jsonb refuses
        raise _BadNumber(text)
    return value


def jsonable(value):
    """A Parquet value as JSON would carry it. NULL means absent, so a None member is dropped."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        reject(math.isfinite(value), "bad_number")
        return value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, Decimal):
        reject(value.is_finite(), "bad_number")
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            raise Skip("bad_bytes") from None
    raise Skip("bad_value")


def _parquet_rows(download, budget):
    try:
        import pyarrow.parquet as pq
    except ImportError:
        raise FeedError("parquet_requires_pyarrow") from None
    parquet = pq.ParquetFile(
        download.body,
        arrow_extensions_enabled=False,
        thrift_string_size_limit=16 << 20,
        thrift_container_size_limit=100000,
    )
    meta = parquet.metadata
    expanded = 0
    for i in range(parquet.num_row_groups):
        group = meta.row_group(i)
        declared = sum(
            group.column(j).total_uncompressed_size for j in range(group.num_columns)
        )
        require(
            max(declared, group.total_byte_size) <= PARQUET_ROW_GROUP_BYTES,
            "parquet_row_group_too_large",
        )
        expanded += max(declared, group.total_byte_size)
    require(expanded <= MAX_EXPANDED, "parquet_too_large")
    for batch in parquet.iter_batches(
        batch_size=PARQUET_BATCH_ROWS, use_threads=False
    ):
        require(batch.nbytes <= PARQUET_BATCH_BYTES, "parquet_batch_too_large")
        if budget is not None:
            budget.add("decompressed_bytes", batch.nbytes)
        for row in batch.to_pylist():
            try:
                yield jsonable(row)
            except Skip as skip:
                yield skip


class _DuplicateKey(ValueError):
    pass


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _DuplicateKey()
    return obj


def jsonl_rows(download, budget, *, compressed=True, unique_keys=False, bom=False):
    """Each JSON line, or a Skip for one that cannot be read. `unique_keys` skips a line that repeats a member
    (`duplicate_json_key`); `bom` drops one UTF-8 byte order mark at the start of the file."""
    if compressed:
        require(download.body.read(2) == b"\x1f\x8b", "not_gzip")
    download.body.seek(0)
    blank = 0
    first = bom
    with (gzip.GzipFile(fileobj=download.body) if compressed else nullcontext(download.body)) as stream:
        while line := stream.readline(MAX_RECORD + 1):
            if first:
                line, first = line.removeprefix(b"\xef\xbb\xbf"), False
            require(
                len(line) <= MAX_RECORD and stream.tell() <= MAX_EXPANDED,
                "jsonl_too_large",
            )
            if budget is not None:
                budget.add("decompressed_bytes", len(line))
            if not line.strip():
                blank += 1
                require(blank <= MAX_BLANK_LINES, "jsonl_too_many_blank_lines")
                continue
            try:
                yield json.loads(
                    line.decode("utf-8"),
                    parse_constant=_no_constants,
                    parse_float=_finite_float,
                    object_pairs_hook=_unique_object if unique_keys else None,
                )
            except _BadNumber:
                yield Skip("bad_number")
            except _DuplicateKey:
                yield Skip("duplicate_json_key")
            except (UnicodeDecodeError, ValueError, RecursionError):
                yield Skip("bad_json")


def records(download, item, fmt, budget=None):
    """Each record of one file, or a Skip for one that cannot be read. Digest first, before any byte is parsed."""
    if "digest" in item:
        verify_digest(download, item["digest"])
    if fmt == PARQUET:
        yield from _parquet_rows(download, budget)
    else:
        yield from jsonl_rows(download, budget)


# --- records ---------------------------------------------------------------------------------------------------


def bad_value(value):
    """The skip code when any key or string holds a NUL or a lone surrogate ("bad_string"), or a number is not
    finite ("bad_number"): neither survives a Postgres text or jsonb. None when every value does."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float):
            if not math.isfinite(item):
                return "bad_number"
        elif isinstance(item, str):
            if "\x00" in item:
                return "bad_string"
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return "bad_string"
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


def check_values(record):
    code = bad_value(record)
    if code:
        raise Skip(code)


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def description_text(value, *, optional=False):
    """common/types/description.json: an object with at least one of plain, html, markdown. The copy keeps plain
    text: `plain`, else `html` with its tags stripped, else `markdown` as written."""
    if optional and (value is None or value == "" or value == {}):
        return ""
    reject(isinstance(value, dict) and value, "bad_description")
    given = {k: value[k] for k in ("plain", "html", "markdown") if k in value}
    reject(given and all(isinstance(v, str) for v in given.values()), "bad_description")
    if "plain" in given:
        text = given["plain"]
    elif "html" in given:
        parser = _Text()
        parser.feed(given["html"])
        parser.close()
        text = " ".join(parser.parts)
    else:
        text = given["markdown"]
    return " ".join(text.split())


def _money(obj, currency):
    reject(
        isinstance(obj, dict)
        and type(obj.get("amount")) is int
        and 0 <= obj["amount"] <= MAX_AMOUNT
        and isinstance(obj.get("currency"), str)
        and re.fullmatch("[A-Z]{3}", obj["currency"])
        and obj["currency"] == currency,
        "bad_money",
    )
    return obj["amount"]


def _range(obj, currency):
    reject(isinstance(obj, dict), "bad_money")
    low, high = _money(obj.get("min"), currency), _money(obj.get("max"), currency)
    reject(low <= high, "inverted_range")
    return low, high


def _gtins(variant):
    found = set()
    codes = variant.get("barcodes")
    for code in codes if isinstance(codes, list) else []:
        if not isinstance(code, dict):
            continue
        kind, value = code.get("type"), code.get("value")
        if (
            isinstance(kind, str)
            and kind.upper().replace("-", "").startswith(_GTIN_TYPES)
            and isinstance(value, str)
            and re.fullmatch(r"\d{8,14}", value)
        ):
            found.add(value)
    return found


def strip_prices(record):
    """A copy of the record without price, list price, unit price or availability, product or variant."""
    body = {k: v for k, v in record.items() if k not in PRODUCT_PRICE_FIELDS}
    body["variants"] = [
        {k: v for k, v in variant.items() if k not in VARIANT_PRICE_FIELDS}
        for variant in record["variants"]
    ]
    return body


class Product(NamedTuple):
    product_id: str
    merchant_id: str
    title: str
    description: str
    variant_ids: list
    gtins: list
    body: dict


class Merchant(NamedTuple):
    merchant_id: str
    name: str
    seller_domain: object


def project(record, row, cfg, *, currency, merchants, keep_prices, optional_descriptions=False):
    """Validate one catalog Product against the draft schema's required members, the snapshot's currency and the
    source's merchants, and return what the copy keeps. Never manufactures stock, major units or eligibility."""
    reject(isinstance(record, dict), "not_object")
    check_values(record)
    binding = cfg["catalogs"][row["id"]]
    mid = binding.get("merchant_id") or field(
        record, binding["merchant_field"], "missing_merchant"
    )
    if merchants is not None:
        reject(mid in merchants, "unknown_merchant")
    pid = record_ident(record.get("id"))
    title = record.get("title")
    reject(isinstance(title, str) and title.strip(), "bad_title")
    description = description_text(record.get("description"), optional=optional_descriptions)
    variants = record.get("variants")
    reject(isinstance(variants, list) and variants, "bad_variants")
    low, high = _range(record.get("price_range"), currency)
    if "list_price_range" in record:
        _range(record["list_price_range"], currency)
    ids, gtins = [], set()
    for variant in variants:
        reject(isinstance(variant, dict), "bad_variant")
        vid = record_ident(variant.get("id"), "bad_variant")
        reject(
            vid not in ids and isinstance(variant.get("title"), str), "bad_variant"
        )
        description_text(variant.get("description"), optional=optional_descriptions)
        amount = _money(variant.get("price"), currency)
        reject(low <= amount <= high, "variant_price_outside_range")
        if "list_price" in variant:
            _money(variant["list_price"], currency)
        ids.append(vid)
        gtins |= _gtins(variant)
    body = record if keep_prices else strip_prices(record)
    return Product(pid, mid, title, description, ids, sorted(gtins), body)


def project_merchant(record, cfg):
    reject(isinstance(record, dict), "not_object")
    check_values(record)
    merchant = cfg["merchant"]
    mid = field(record, merchant["id_field"])
    name = field(record, merchant["name_field"])
    domain = None
    if "domain_field" in merchant:
        try:
            raw = field(record, merchant["domain_field"]).strip().lower().rstrip(".")
        except Skip:
            raw = ""
        if re.fullmatch(r"[a-z0-9.-]{1,253}", raw) and "." in raw:
            domain = raw
    return Merchant(mid, name, domain)
