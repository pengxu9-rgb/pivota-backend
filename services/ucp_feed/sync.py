"""One poll of an operator-configured SHOPLINE business. No request-supplied URLs."""

import gzip
import hashlib
import json
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from . import contract as spec
from .index import Index, session
from .transport import RetryLater, agent_headers, fetch


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def document(response):
    stream = response.body
    if stream.read(2) == b"\x1f\x8b":
        stream.seek(0)
        stream = gzip.GzipFile(fileobj=stream)
    else:
        stream.seek(0)
    raw = stream.read((8 << 20) + 1)
    spec.require(len(raw) <= 8 << 20, "document_too_large")
    return json.loads(raw)


async def stage_snapshot(index, cfg, row, request):
    async with request(row["manifest"], hosts=cfg["file_hosts"]) as data:
        manifest = document(data)
    spec.validate_manifest(manifest, row, cfg)
    batch = []
    size = 0
    for item in manifest["files"]:
        async with request(
            item["url"], hosts=cfg["file_hosts"], limit=128 << 20
        ) as data:
            for record in spec.records(data, item, row["format"]):
                batch.append((*spec.project(record, row, cfg), record))
                size += len(json.dumps(record, allow_nan=False))
                if len(batch) >= 200 or size >= 4 << 20:
                    index.stage(row["id"], batch)
                    size = 0
                    batch = []
    if batch:
        index.stage(row["id"], batch)


@asynccontextmanager
async def feed_list(cfg, validators, request):
    agent = cfg["agent_profile"]
    async with request(agent, hosts=[urlsplit(agent).hostname]) as data:
        published = document(data)
        spec.capabilities(published)
        spec.require(
            any(
                c.get("extends") == spec.COMMON
                for c in published["ucp"]["capabilities"][spec.CATALOG]
            ),
            "agent_catalog_feed_missing",
        )
    business = cfg["business_profile"]
    async with request(business, hosts=[urlsplit(business).hostname]) as data:
        endpoint = spec.discover(document(data), cfg)
    headers = agent_headers(endpoint, agent, published=published)
    headers.update(
        {
            k: validators[k]
            for k in ("if-none-match", "if-modified-since")
            if validators.get(k)
        }
    )
    async with request(
        endpoint, hosts=[urlsplit(endpoint).hostname], headers=headers
    ) as data:
        yield data


async def inventory(cfg, *, request=fetch):
    """One signed discovery request. Never emit bearer URLs or persist records."""
    spec.validate_config(cfg, discovery=True)
    async with feed_list(cfg, {}, request) as data:
        entries = spec.inventory(document(data))
        safe = ("id", "context", "format", "interval", "generated_at", "extends")
        return [
            {field: entry[field] for field in safe if field in entry}
            for entry in entries.values()
        ]


async def poll(index, cfg, validators, request):
    async with feed_list(cfg, validators, request) as data:
        if data.unchanged:
            index.defer(validators["interval"])
            return {"status": "unchanged"}
        feeds = spec.selected(document(data), cfg)
        interval = min(
            (spec.cadence(f["interval"]) for f in feeds.values()), default=3600
        )
        validators = {
            "interval": interval,
            "if-none-match": data.etag,
            "if-modified-since": data.modified,
        }
    index.defer(interval)
    merchant = cfg.get("merchant", {}).get("feed")
    if merchant and merchant not in feeds:
        # The authenticated list is authoritative for this caller. Without the
        # configured merchant feed no product may remain visible.
        feeds = {}
    changed = {}
    for name, row in feeds.items():
        url_hash = digest(row["manifest"])
        if name in index.previous:
            last, context, fmt, previous_hash, active = index.previous[name]
            now = spec.instant(row["generated_at"])
            spec.require(now >= last, "stale_snapshot")
            if now == last:
                spec.require(
                    (context, fmt, previous_hash)
                    == (row["context"], row["format"], url_hash),
                    "snapshot_identity_changed",
                )
                if active:
                    continue
            else:
                spec.require(previous_hash != url_hash, "manifest_url_reused")
        await stage_snapshot(index, cfg, row, request)
        changed[name] = (row, url_hash)
    removed = [
        name for name, prev in index.previous.items() if prev[-1] and name not in feeds
    ]
    count = index.publish(changed, removed, merchant, validators)
    return {
        "status": "published" if changed or removed else "unchanged",
        "snapshots": len(changed),
        "retired": len(removed),
        "indexed": count,
        "next_poll_seconds": interval,
    }


async def sync(dsn, cfg, *, request=fetch):
    spec.validate_config(cfg)
    contract = digest(json.dumps(cfg, sort_keys=True))
    with session(dsn) as db:
        index = Index(db, cfg["source"])
        state = index.begin(contract)
        if state is None:
            return {"status": "busy"}
        if isinstance(state, int):
            return {"status": "deferred", "seconds": state}
        try:
            return await poll(index, cfg, state, request)
        except RetryLater as e:
            index.defer(e.seconds)
            raise
        except Exception:
            index.defer(300)
            raise
