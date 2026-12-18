"""One poll of an operator-configured UCP Bulk Feed source (the first: SHOPLINE). No request-supplied URLs.

Lane modes (SHOPLINE_FEED_LANE, read by jobs/shopline_feed.py): `shadow` fetches, verifies and counts, and writes
poll state and counts only; `on` writes the copy. Each feed of the list stands alone: one that fails keeps its last
copy and is retried after a short backoff, while the others, retirements and merchant withdrawals still apply.
"""

import gzip
import hashlib
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import psycopg2

from . import contract as spec
from .store import Store, session
from .transport import FeedError, RetryLater, agent_headers, clean_validator, fetch

MODES = ("shadow", "on")
#: Seconds before a failed poll, or a poll with a failed feed, is tried again. The advertised interval is used only
#: after a poll in which every feed succeeded.
BACKOFF_SECONDS = 300
DEFAULT_INTERVAL = 3600
STAGE_ROWS = 500
STAGE_BYTES = 4 << 20


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def document(response):
    stream = response.body
    if stream.read(2) == b"\x1f\x8b":
        stream.seek(0)
        stream = gzip.GzipFile(fileobj=stream)
    else:
        stream.seek(0)
    try:
        raw = stream.read((8 << 20) + 1)
        spec.require(len(raw) <= 8 << 20, "document_too_large")
        value = json.loads(raw)
    except (EOFError, OSError, UnicodeDecodeError, ValueError):
        raise FeedError("malformed_document") from None
    spec.require(isinstance(value, dict), "malformed_document")
    return value


class Budget:
    """Per-poll caps on files, records and bytes, across every feed of the source."""

    def __init__(self, limits):
        self.limits = limits
        self.used = dict.fromkeys(limits, 0)

    def add(self, key, amount):
        self.used[key] += amount
        spec.require(self.used[key] <= self.limits[key], "poll_cap_" + key)

    def spent(self):
        return any(self.used[k] >= v for k, v in self.limits.items())


@asynccontextmanager
async def feed_list(cfg, validators, request, version):
    agent = cfg["agent_profile"]
    async with request(agent, hosts=[urlsplit(agent).hostname]) as data:
        published = document(data)
        spec.capabilities(published, version)
        with spec.shaped("agent_catalog_feed_missing"):
            spec.require(
                any(
                    c.get("extends") == spec.COMMON
                    for c in published["ucp"]["capabilities"][spec.CATALOG]
                ),
                "agent_catalog_feed_missing",
            )
    business = cfg["business_profile"]
    async with request(business, hosts=[urlsplit(business).hostname]) as data:
        endpoint = spec.discover(document(data), cfg, version)
    headers = agent_headers(endpoint, agent, published=published)
    for name in ("if-none-match", "if-modified-since"):
        value = clean_validator(validators.get(name) or "")
        if value:
            headers[name] = value
    async with request(
        endpoint, hosts=[urlsplit(endpoint).hostname], headers=headers
    ) as data:
        yield data


async def inventory(cfg, *, request=fetch):
    """One signed discovery request. Never emits manifest or file URLs and persists nothing."""
    spec.validate_config(cfg, discovery=True)
    version = spec.version_of(cfg)
    async with feed_list(cfg, {}, request, version) as data:
        entries, duplicates = spec.inventory(document(data), version)
        safe = ("id", "context", "format", "interval", "generated_at", "extends")
        rows = [
            {field: entry[field] for field in safe if field in entry}
            for entry in entries.values()
        ]
        return rows + [
            {"id": name, "refused": "duplicate_feed"} for name in sorted(duplicates)
        ]


class Poll:
    def __init__(self, store, cfg, mode, request):
        self.store = store
        self.cfg = cfg
        self.mode = mode
        self.request = request
        self.version = spec.version_of(cfg)
        self.terms = spec.terms_of(cfg)
        self.budget = Budget(spec.limits_of(cfg))
        self.max_skipped = spec.max_skipped_ratio(cfg)
        self.merchant_feed = cfg.get("merchant", {}).get("feed")
        self.retry_after = 0

    def previous(self, name, seen):
        """(generated_at, context, format, manifest_hash, active) held for a feed: the copy in `on`; in `shadow`,
        what the last shadow poll checked (never for the merchant feed, which shadow re-reads for its ids)."""
        if self.mode == "on":
            p = self.store.previous.get(name)
            if p and p.generated_at is not None:
                return p.generated_at, p.context, p.format, p.manifest_hash, p.active
            return None
        held = seen.get(name)
        if held and name != self.merchant_feed:
            return spec.instant(held[0]), held[1], held[2], held[3], True
        return None

    async def feed(self, name, row, seen, merchants):
        """One feed's snapshot: (result, merchant ids when it is the merchant feed). FeedError refuses this feed."""
        url_hash = digest(row["manifest"])
        held = self.previous(name, seen)
        if held:
            last, context, fmt, previous_hash, active = held
            now = spec.instant(row["generated_at"])
            spec.require(now >= last, "stale_snapshot")
            if now == last:
                spec.require(
                    (context, fmt, previous_hash)
                    == (row["context"], row["format"], url_hash),
                    "snapshot_identity_changed",
                )
                if active:
                    return {"status": "unchanged"}, None
            else:
                spec.require(previous_hash != url_hash, "manifest_url_reused")
        async with self.request(row["manifest"], hosts=self.cfg["file_hosts"]) as data:
            manifest = document(data)
        spec.validate_manifest(manifest, row, self.cfg, self.version)
        self.budget.add("files", len(manifest["files"]))
        is_merchant = name == self.merchant_feed
        market = currency = None
        if not is_merchant:
            market, currency = spec.market_of(row["context"])
        snapshot_id = uuid.uuid4().hex
        writing = self.mode == "on"
        if writing:
            self.store.stage_begin(name, snapshot_id, is_merchant)
        try:
            kept, skipped, ids = await self.read(
                name, row, manifest, snapshot_id, market, currency, merchants, writing
            )
            total = kept + sum(skipped.values())
            spec.require(
                not total or sum(skipped.values()) <= self.max_skipped * total,
                "too_many_malformed",
            )
            if writing:
                old = self.store.flip(
                    name,
                    snapshot_id,
                    row,
                    url_hash,
                    is_merchant,
                    market,
                    currency,
                    kept,
                    dict(skipped),
                )
                if old:
                    self.store.discard(name, old)
        except BaseException:
            if writing:
                try:
                    self.store.discard(name, snapshot_id)
                except psycopg2.Error:
                    pass  # its id stays in cleanup_ids; the next poll deletes its rows
            raise
        seen[name] = [row["generated_at"], row["context"], row["format"], url_hash]
        result = {"status": "published" if writing else "checked", "kept": kept}
        if skipped:
            result["skipped"] = dict(skipped)
        return result, (ids if is_merchant else None)

    async def read(
        self, name, row, manifest, snapshot_id, market, currency, merchants, writing
    ):
        is_merchant = name == self.merchant_feed
        keep_prices = self.terms["keep_prices"]
        kept, skipped, ids, seen_ids = 0, Counter(), set(), set()
        batch, size = [], 0

        def flush():
            nonlocal batch, size
            if writing and batch:
                if is_merchant:
                    self.store.stage_merchants(name, snapshot_id, batch)
                else:
                    self.store.stage_products(
                        name, snapshot_id, market, currency, keep_prices, batch
                    )
            batch, size = [], 0

        for item in manifest["files"]:
            async with self.request(
                item["url"], hosts=self.cfg["file_hosts"], limit=128 << 20
            ) as data:
                self.budget.add("compressed_bytes", data.size)
                for record in spec.records(data, item, row["format"], self.budget):
                    self.budget.add("records", 1)
                    if isinstance(record, spec.Skip):
                        skipped[record.code] += 1
                        continue
                    try:
                        if is_merchant:
                            out = spec.project_merchant(record, self.cfg)
                            key = out.merchant_id
                        else:
                            out = spec.project(
                                record,
                                row,
                                self.cfg,
                                currency=currency,
                                merchants=merchants,
                                keep_prices=keep_prices,
                            )
                            key = out.product_id
                    except spec.Skip as skip:
                        skipped[skip.code] += 1
                        continue
                    marker = hashlib.blake2b(key.encode(), digest_size=8).digest()
                    spec.require(marker not in seen_ids, "duplicate_record")
                    seen_ids.add(marker)
                    kept += 1
                    if is_merchant:
                        ids.add(key)
                    batch.append(out)
                    size += len(
                        json.dumps(out if is_merchant else out.body, ensure_ascii=False)
                    )
                    if len(batch) >= STAGE_ROWS or size >= STAGE_BYTES:
                        flush()
        flush()
        return kept, skipped, ids

    async def run(self, validators):
        async with feed_list(
            self.cfg, validators, self.request, self.version
        ) as data:
            if data.unchanged:
                interval = validators.get("interval", DEFAULT_INTERVAL)
                self.store.finish(
                    mode=self.mode,
                    validators=validators,
                    status="unchanged",
                    counts={"status": "unchanged"},
                    next_seconds=interval,
                    success=True,
                )
                return {
                    "status": "unchanged",
                    "mode": self.mode,
                    "next_poll_seconds": interval,
                }
            listing = document(data)
            etag, modified = data.etag, data.modified
        feeds, failed = spec.selected(listing, self.cfg, self.version)
        results = {
            name: {"status": "failed", "code": code} for name, code in failed.items()
        }
        for name, row in list(feeds.items()):
            if name != self.merchant_feed:
                country, _ = spec.market_of(row["context"])
                if country not in self.terms["scope_markets"]:
                    results[name] = {"status": "out_of_scope"}
                    del feeds[name]
        interval = min(
            (spec.cadence(f["interval"]) for f in feeds.values()),
            default=DEFAULT_INTERVAL,
        )
        if (
            self.merchant_feed
            and self.merchant_feed not in feeds
            and self.merchant_feed not in failed
        ):
            # The authenticated list is authoritative for this caller. Without the configured merchant feed no
            # product of the source may stay.
            feeds = {}
        seen = dict(validators.get("seen", {})) if self.mode == "shadow" else {}
        held = (
            {n for n, p in self.store.previous.items() if p.active}
            if self.mode == "on"
            else set(seen)
        )
        removed = sorted(n for n in held if n not in feeds and n not in failed)
        merchants, withdrawn = None, 0
        for name in sorted(feeds, key=lambda n: (n != self.merchant_feed, n)):
            if name != self.merchant_feed and self.merchant_feed and merchants is None:
                # The merchant feed did not change or did not pass: its active copy binds products, if there is one.
                held_ids = (
                    self.store.merchants(self.merchant_feed)
                    if self.mode == "on"
                    else None
                )
                merchants = held_ids or set()
            if self.budget.spent():
                results[name] = {"status": "failed", "code": "poll_cap_reached"}
                continue
            try:
                result, ids = await self.feed(name, feeds[name], seen, merchants)
            except RetryLater as wait:
                self.retry_after = max(self.retry_after, wait.seconds)
                result, ids = {"status": "failed", "code": "retry_later"}, None
            except FeedError as error:
                result, ids = {"status": "failed", "code": str(error)}, None
            except (EOFError, OSError) as error:  # a truncated or corrupt gzip stream
                result = {
                    "status": "failed",
                    "code": "corrupt_file:" + type(error).__name__,
                }
                ids = None
            results[name] = result
            if ids is not None:
                merchants = ids
                if self.mode == "on" and result["status"] == "published":
                    withdrawn = self.store.withdraw(ids)
        for name in removed:
            if self.mode == "on":
                self.store.retire(name)
            seen.pop(name, None)
            results[name] = {"status": "retired"}
        ok = not any(r["status"] == "failed" for r in results.values())
        next_seconds = max(interval if ok else BACKOFF_SECONDS, self.retry_after)
        # Keep the list's validators only when every feed succeeded: a 304 must never hide a feed still to retry.
        saved = {"interval": interval}
        if ok:
            saved.update({"if-none-match": etag, "if-modified-since": modified})
        if self.mode == "shadow":
            saved["seen"] = seen
        changed = withdrawn or any(
            r["status"] in ("published", "checked", "retired") for r in results.values()
        )
        status = "partial" if not ok else ("published" if changed else "unchanged")
        counts = {"status": status, "feeds": results, "withdrawn": withdrawn}
        self.store.finish(
            mode=self.mode,
            validators=saved,
            status=status,
            counts=counts,
            next_seconds=next_seconds,
            success=ok,
        )
        return {
            "status": status,
            "mode": self.mode,
            "feeds": results,
            "retired": len(removed),
            "withdrawn": withdrawn,
            "next_poll_seconds": next_seconds,
        }


async def sync(dsn, cfg, *, mode, request=fetch):
    spec.require(mode in MODES, "lane_off")
    spec.validate_config(cfg)
    terms = spec.terms_of(cfg)
    spec.require(mode != "on" or terms["keep"], "terms_forbid_keep")
    contract = digest(json.dumps(cfg, sort_keys=True))
    with session(dsn) as db:
        store = Store(db, cfg["source"])
        if not store.lock():
            return {"status": "busy"}
        state = store.begin(contract, mode, BACKOFF_SECONDS)
        if isinstance(state, int):
            return {"status": "deferred", "seconds": state}
        try:
            return await Poll(store, cfg, mode, request).run(state)
        except RetryLater as wait:
            store.failed("retry_later", max(wait.seconds, 1))
            raise
        except FeedError as error:
            store.failed(str(error), BACKOFF_SECONDS)
            raise
        except Exception as error:
            store.failed(type(error).__name__, BACKOFF_SECONDS)
            raise
