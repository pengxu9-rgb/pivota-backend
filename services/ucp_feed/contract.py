"""UCP draft common.feed and catalog.feed. Merchant record layout is provisioned per partner."""

import base64
import gzip
import hmac
import json
import math
import re
from datetime import datetime
from urllib.parse import urlsplit

from .transport import FeedError, checked

COMMON = "dev.ucp.common.feed"
CATALOG = "dev.ucp.shopping.catalog.feed"
JSONL = "dev.ucp.shopping.catalog.jsonl"
PARQUET = "dev.ucp.shopping.catalog.parquet"
MAX_RECORD = 4 << 20
MAX_EXPANDED = 1024 << 20


def require(ok, code):
    if not ok:
        raise FeedError(code)


def ident(value):
    require(
        isinstance(value, str)
        and value.strip()
        and len(value.encode()) <= 512
        and "\x00" not in value,
        "bad_identifier",
    )
    return value


def field(record, path):
    for part in path.split("."):
        require(isinstance(record, dict) and part in record, "missing_field")
        record = record[part]
    return ident(record)


def validate_config(cfg, *, discovery=False):
    ident(cfg["source"])
    for k in ("business_profile", "list_endpoint", "agent_profile"):
        url = cfg[k]
        checked(url, {urlsplit(url).hostname})
    require(
        urlsplit(cfg["agent_profile"]).path == "/.well-known/ucp-agent-feed"
        and not urlsplit(cfg["agent_profile"]).query,
        "wrong_agent_profile",
    )
    if discovery:
        return
    require(
        isinstance(cfg["file_hosts"], list) and cfg["file_hosts"], "missing_file_hosts"
    )
    require(isinstance(cfg["catalogs"], dict) and cfg["catalogs"], "missing_catalogs")
    merchant = cfg.get("merchant")
    if merchant:
        for k in ("feed", "capability", "format", "id_field", "name_field"):
            ident(merchant[k])
        require(
            merchant["capability"] not in (COMMON, CATALOG)
            and merchant["format"] not in (JSONL, PARQUET)
            and merchant["feed"] not in cfg["catalogs"],
            "ambiguous_merchant_config",
        )
    for name, binding in cfg["catalogs"].items():
        ident(name)
        require(
            set(binding) in ({"merchant_id"}, {"merchant_field"}),
            "ambiguous_merchant_binding",
        )
        ident(next(iter(binding.values())))
        require("merchant_id" in binding or merchant, "unverified_merchant_binding")


def cadence(s):
    # Positive ISO week or day/time durations. Never guess the length of calendar months.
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
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    require(value.tzinfo is not None, "missing_timezone")
    return value


def capabilities(document):
    require(
        not any(
            m.get("type") == "error" or m.get("severity") == "error"
            for m in document.get("messages", [])
        ),
        "feed_error_message",
    )
    caps = document["ucp"]["capabilities"]
    require(
        document["ucp"]["version"] == "draft" and COMMON in caps,
        "unsupported_common_feed",
    )
    require(
        len(caps[COMMON]) == 1 and caps[COMMON][0]["version"] == "draft",
        "bad_common_version",
    )
    return caps


def discover(doc, cfg):
    caps = capabilities(doc)
    require(
        any(
            c.get("extends") == COMMON and c["version"] == "draft"
            for c in caps[CATALOG]
        ),
        "catalog_feed_not_advertised",
    )
    endpoint = caps[COMMON][0]["config"]["endpoint"]
    require(endpoint == cfg["list_endpoint"], "unapproved_list_endpoint")
    return endpoint


def inventory(doc):
    capabilities(doc)
    require(isinstance(doc["feeds"], list), "invalid_feed_list")
    available = {}
    for entry in doc["feeds"]:
        name = ident(entry["id"])
        require(name not in available, "duplicate_feed")
        available[name] = entry
    return available


def selected(doc, cfg):
    feeds = {}
    merchant = cfg.get("merchant", {})
    for name, row in inventory(doc).items():
        if name not in cfg["catalogs"] and name != merchant.get("feed"):
            continue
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
        feeds[name] = row
    return feeds


def validate_manifest(doc, row, cfg):
    for attr in ("id", "format", "context", "generated_at"):
        require(doc[attr] == row[attr], "manifest_mismatch")
    require(
        "extends" not in doc
        and instant(doc["expires_at"]) > instant(doc["generated_at"]),
        "invalid_snapshot",
    )
    caps = capabilities(doc)
    merchant = cfg.get("merchant", {})
    kind = merchant["capability"] if row["id"] == merchant.get("feed") else CATALOG
    require(kind in caps and isinstance(doc["files"], list), "wrong_record_type")
    for name, entries in caps.items():
        if name == COMMON:
            continue
        require(entries, "empty_capability")
        for entry in entries:
            parent = entry["extends"]
            if name == kind:
                require(
                    parent == COMMON
                    and (name != CATALOG or entry["version"] == "draft"),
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
    for item in doc["files"]:
        checked(item["url"], cfg["file_hosts"])
        require(item["url"] not in urls, "duplicate_file")
        urls.add(item["url"])


def records(download, item, fmt):
    if "digest" in item:
        expected = "sha-256=:" + base64.b64encode(download.digest).decode() + ":"
        require(hmac.compare_digest(expected, item["digest"]), "digest_mismatch")
    if fmt == PARQUET:
        try:
            import pyarrow.parquet as pq
        except ImportError:
            raise FeedError("install_pyarrow_for_parquet") from None
        parquet = pq.ParquetFile(
            download.body,
            arrow_extensions_enabled=False,
            thrift_string_size_limit=16 << 20,
            thrift_container_size_limit=100000,
        )
        require(
            sum(
                parquet.metadata.row_group(i).total_byte_size
                for i in range(parquet.num_row_groups)
            )
            <= MAX_EXPANDED,
            "parquet_too_large",
        )
        for batch in parquet.iter_batches(batch_size=256, use_threads=False):
            yield from batch.to_pylist()
    else:
        require(download.body.read(2) == b"\x1f\x8b", "not_gzip")
        download.body.seek(0)
        with gzip.GzipFile(fileobj=download.body) as stream:
            while line := stream.readline(MAX_RECORD + 1):
                require(
                    len(line) <= MAX_RECORD and stream.tell() <= MAX_EXPANDED,
                    "jsonl_too_large",
                )
                yield json.loads(line.decode("utf-8"))


def price(obj, currency):
    require(
        type(obj["amount"]) is int
        and obj["amount"] >= 0
        and re.fullmatch("[A-Z]{3}", obj["currency"])
        and (not currency or currency == obj["currency"]),
        "bad_money",
    )


def project(record, row, cfg):
    """Create index fields without manufacturing stock, major units, consent or checkout eligibility."""
    merchant = cfg.get("merchant", {})
    if row["id"] == merchant.get("feed"):
        mid = field(record, merchant["id_field"])
        return mid, mid, field(record, merchant["name_field"]), []
    binding = cfg["catalogs"][row["id"]]
    mid = binding.get("merchant_id") or field(record, binding["merchant_field"])
    pid = ident(record["id"])
    require(
        isinstance(record["description"], str)
        and isinstance(record["variants"], list)
        and record["variants"]
        and isinstance(record["title"], str)
        and record["title"].strip(),
        "bad_product",
    )
    currency = (
        row["context"].get("currency") or record["price_range"]["min"]["currency"]
    )
    for bound in ("min", "max"):
        price(record["price_range"][bound], currency)
    require(
        record["price_range"]["min"]["amount"]
        <= record["price_range"]["max"]["amount"],
        "inverted_range",
    )
    ids = set()
    terms = [record["title"], record["description"]]
    for v in record["variants"]:
        vid = ident(v["id"])
        require(
            vid not in ids
            and isinstance(v["title"], str)
            and isinstance(v["description"], str),
            "bad_variant",
        )
        ids.add(vid)
        price(v["price"], currency)
        require(
            record["price_range"]["min"]["amount"]
            <= v["price"]["amount"]
            <= record["price_range"]["max"]["amount"],
            "variant_price_outside_range",
        )
        terms.extend([v["title"], v.get("sku") or "", vid])
    return pid, mid, record["title"], terms
