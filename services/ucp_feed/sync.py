"""One poll of an operator-configured UCP Bulk Feed source (the first: SHOPLINE). No request-supplied URLs.

Lane modes (SHOPLINE_FEED_LANE, read by jobs/shopline_feed.py): `shadow` fetches, verifies and counts, and writes
poll state and counts only; `on` writes the copy. Each feed of the list stands alone: one that fails keeps its last
copy and is retried after a short backoff, while the others, retirements and merchant withdrawals still apply.
"""

import gzip
import hashlib
import json
import logging
import uuid
import zlib
from collections import Counter
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit

import psycopg2

from . import contract as spec
from . import shopline
from .store import Store, session
from .transport import (
    TRANSPORT_ERRORS,
    FeedError,
    RetryLater,
    agent_headers,
    clean_validator,
    fetch,
    transport_code,
)

logger = logging.getLogger("services.ucp_feed")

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


async def published_profile(cfg, request, version):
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
    return published


@asynccontextmanager
async def feed_list(cfg, validators, request, version):
    agent = cfg["agent_profile"]
    published = await published_profile(cfg, request, version)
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


def is_direct(cfg):
    spec.require(isinstance(cfg, dict), "bad_config")
    spec.require("adapter" not in cfg or cfg["adapter"] == shopline.ADAPTER, "unknown_adapter")
    return "adapter" in cfg


async def inventory(cfg, *, request=fetch):
    """One signed discovery request. Never emits manifest or file URLs and persists nothing."""
    if is_direct(cfg):
        shopline.validate(cfg)
        published = await published_profile(cfg, request, spec.version_of(cfg))
        budget = Budget(spec.limits_of(cfg))
        async with shopline.snapshot(request, cfg, published, budget) as data:
            roster = shopline.roster(data, budget, cfg).check(cfg)
        found = {"id": shopline.ROSTER, "merchants": len(roster.merchants), "market": "US"}
        if roster.skipped:
            found["skipped"] = dict(roster.skipped)
        return [found]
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
        return await self.publish(name, row, manifest, url_hash, seen, merchants)

    async def publish(self, name, row, payload, fingerprint, seen, merchants):
        """Stage and atomically replace a validated feed, with the same cleanup for either adapter."""
        is_merchant = name == self.merchant_feed
        market = currency = None
        if not is_merchant:
            market, currency = spec.market_of(row["context"])
        snapshot_id = uuid.uuid4().hex
        writing = self.mode == "on"
        flipped, old = False, None
        if writing:
            self.store.stage_begin(name, snapshot_id, is_merchant)
        try:
            kept, skipped, ids = await self.read(
                name, row, payload, snapshot_id, market, currency, merchants, writing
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
                    fingerprint,
                    is_merchant,
                    market,
                    currency,
                    kept,
                    dict(skipped),
                )
                flipped = True
        except BaseException:
            # Only a snapshot that never became active is discarded. Once the flip committed, the new snapshot is
            # the copy, whatever happens after.
            if writing and not flipped:
                try:
                    self.store.discard(name, snapshot_id)
                except psycopg2.Error:
                    pass  # its id stays in cleanup_ids; the next `on` poll deletes its rows
            raise
        if old:
            try:
                self.store.discard(name, old)
            except psycopg2.Error:
                # The replaced snapshot's id stays in cleanup_ids (the flip put it there); the next `on` poll
                # deletes its rows. Nothing reads rows outside the active pointer meanwhile.
                logger.warning(json.dumps({"code": "old_snapshot_cleanup_deferred"}))
        # The parsed instant, as `on` stores it: one precision for every comparison.
        if seen is not None:
            seen[name] = [
                spec.instant(row["generated_at"]).isoformat(),
                row["context"],
                row["format"],
                fingerprint,
            ]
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

        async with aclosing(self.projections(row, manifest, merchants, currency, is_merchant)) as stream:
            async for out in stream:
                if isinstance(out, spec.Skip):
                    skipped[out.code] += 1
                    continue
                key = out.merchant_id if is_merchant else out.product_id
                marker = hashlib.blake2b(key.encode(), digest_size=8).digest()
                spec.require(marker not in seen_ids, "duplicate_record")
                seen_ids.add(marker)
                kept += 1
                if is_merchant:
                    ids.add(key)
                if writing:
                    batch.append(out)
                    size += len(json.dumps(out if is_merchant else out.body, ensure_ascii=False))
                    if len(batch) >= STAGE_ROWS or size >= STAGE_BYTES:
                        flush()
        flush()
        return kept, skipped, ids

    async def projections(self, row, manifest, merchants, currency, is_merchant):
        keep_prices = self.terms["keep_prices"]
        for item in manifest["files"]:
            async with self.request(
                item["url"], hosts=self.cfg["file_hosts"], limit=128 << 20
            ) as data:
                self.budget.add("compressed_bytes", data.size)
                for record in spec.records(data, item, row["format"], self.budget):
                    self.budget.add("records", 1)
                    if isinstance(record, spec.Skip):
                        yield record
                        continue
                    try:
                        if is_merchant:
                            yield spec.project_merchant(record, self.cfg)
                        else:
                            yield spec.project(
                                record,
                                row,
                                self.cfg,
                                currency=currency,
                                merchants=merchants,
                                keep_prices=keep_prices,
                            )
                    except spec.Skip as skip:
                        yield skip

    async def isolated(self, name, row, seen, merchants):
        """One feed, on its own: any failure of it is its result, and the poll goes on with the others."""
        if self.budget.spent():
            return {"status": "failed", "code": "poll_cap_reached"}, None
        try:
            return await self.feed(name, row, seen, merchants)
        except RetryLater as wait:
            self.retry_after = max(self.retry_after, wait.seconds)
            code = "retry_later"
        except FeedError as error:
            code = str(error)
        except TRANSPORT_ERRORS as error:
            code = transport_code(error)
        except (EOFError, OSError, zlib.error) as error:  # a truncated or corrupt gzip stream, a socket
            code = "corrupt_file:" + type(error).__name__
        except (ValueError, RecursionError) as error:  # pyarrow's ArrowInvalid is a ValueError
            code = "unreadable_file:" + type(error).__name__
        except psycopg2.Error as error:
            try:
                self.store.db.rollback()
            except psycopg2.Error:
                pass
            code = "database:" + type(error).__name__
        return {"status": "failed", "code": code}, None

    async def run(self, validators):
        async with feed_list(
            self.cfg, validators, self.request, self.version
        ) as data:
            if data.unchanged:
                interval = max(
                    validators.get("interval", DEFAULT_INTERVAL), data.retry_after
                )
                if self.mode == "on" and self.merchant_feed:
                    # Nothing changed upstream, but a withdrawal is re-applied on every `on` poll.
                    held_ids = self.store.merchants(self.merchant_feed)
                    if held_ids is not None:
                        self.store.withdraw(held_ids)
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
        merchant_gone = (
            self.merchant_feed
            and self.merchant_feed not in feeds
            and self.merchant_feed not in failed
        )
        if merchant_gone:
            # The authenticated list is authoritative for this caller. Without the configured merchant feed no
            # product of the source may stay: every held feed is retired, a refused entry's included.
            feeds = {}
        seen = dict(validators.get("seen", {})) if self.mode == "shadow" else {}
        held = (
            {n for n, p in self.store.previous.items() if p.active}
            if self.mode == "on"
            else set(seen)
        )
        removed = sorted(
            n for n in held if n not in feeds and (merchant_gone or n not in failed)
        )
        merchants, withdrawn = None, 0
        if self.merchant_feed in feeds:
            results[self.merchant_feed], merchants = await self.isolated(
                self.merchant_feed, feeds[self.merchant_feed], seen, None
            )
        if self.merchant_feed and not merchant_gone:
            # Published this poll, else the active copy (None when there is none).
            active = (
                merchants
                if merchants is not None
                else (
                    self.store.merchants(self.merchant_feed)
                    if self.mode == "on"
                    else None
                )
            )
            merchants = active or set()
            if self.mode == "on" and active is not None:
                # On every poll, not only when the merchant feed changes: a withdrawal a failed poll did not finish
                # is finished by the next one.
                withdrawn = self.store.withdraw(active)
        for name in sorted(n for n in feeds if n != self.merchant_feed):
            results[name], _ = await self.isolated(name, feeds[name], seen, merchants)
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


def expire(store, cfg):
    """Retire every held copy of a direct source, the roster's included, not published or re-verified within
    `max_hold` (fail closed). The ages are read fresh, so what this poll refreshed or retired is already counted."""
    limit = shopline.max_hold(cfg)
    expired = 0
    for name, age in sorted(store.ages().items()):
        if age is None or age > limit:
            store.retire(name)
            expired += 1
    return expired


def expire_anyway(store, cfg):
    """`expire` after a poll that raised: its own failure is logged, and the poll's own error is what propagates."""
    try:
        return expire(store, cfg)
    except Exception as error:
        logger.warning(json.dumps({"code": "max_hold_expiry_failed", "error": type(error).__name__}))
        return None


def _numbers(value):
    """A saved {key: epoch} map, keeping only well-formed entries (poll state is ours, but read defensively)."""
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and type(v) in (int, float)}


def _origin_version(pointer):
    """The last committed (origin_modified instant, origin_digest) recorded on a snapshot row, or (None, None)."""
    ctx = pointer.context if pointer and isinstance(pointer.context, dict) else {}
    raw = ctx.get("origin_modified")
    if not isinstance(raw, str):
        return None, None
    digest_hex = ctx.get("origin_digest") if isinstance(ctx.get("origin_digest"), str) else pointer.manifest_hash
    return spec.instant(raw), digest_hex


class DirectPoll(Poll):
    """One authenticated roster followed by one independent full snapshot per store.

    A refused roster row is skipped and counted; its merchant's held copy stays as it was. A store copy that has not
    been refreshed (published, or re-read unchanged) within `max_hold` is retired on every `on` poll, whatever the
    roster, a store, our own profile or the database did, so a stuck roster or store cannot keep old content and
    prices. Stores are tried least recently attempted first (never attempted first), success or failure alike, so
    with B stores fitting the poll's budget every store is reached within ceil(stores / B) polls, whatever others
    fail. Only a refused roster or a deferral (the budget did not cover the roster) shortens the next poll; a store
    that fails alone is reported (`partial`) and retried at the normal interval."""

    async def run(self, validators):
        self.merchant_feed = shopline.ROSTER
        try:
            results, accepted, retired, deferred, saved = await self.attempt(validators)
        except Exception:
            if self.mode == "on":
                expire_anyway(self.store, self.cfg)
            raise
        expired, expiry_error = 0, None
        if self.mode == "on":
            try:
                expired = expire(self.store, self.cfg)
            except Exception as error:
                logger.warning(json.dumps({"code": "max_hold_expiry_failed", "error": type(error).__name__}))
                expired, expiry_error = None, error
        failed = sum(r["status"] == "failed" for r in results.values())
        if not accepted:
            status = "failed"
        elif failed or deferred:
            status = "partial"
        elif retired or expired or any(r["status"] != "unchanged" for r in results.values()):
            status = "published" if self.mode == "on" else "checked"
        else:
            status = "unchanged"
        short = not accepted or deferred
        seconds = max(BACKOFF_SECONDS if short else shopline.interval(self.cfg), self.retry_after)
        counts = {
            "status": status,
            "feeds": results,
            "retired": retired,
            "expired": expired,
            "deferred": deferred,
            "failed": failed,
        }
        self.store.finish(
            mode=self.mode,
            validators=saved,
            status=status,
            counts=counts,
            next_seconds=seconds,
            success=not (failed or deferred),
        )
        if expiry_error is not None:
            raise expiry_error
        return {**counts, "mode": self.mode, "next_poll_seconds": seconds}

    async def attempt(self, validators):
        """The roster, retirements and the stores this poll's budget reaches: (results, accepted, retired, deferred,
        poll state to save)."""
        self.published = await published_profile(self.cfg, self.request, self.version)
        self.roster = self.memory = None
        self.now = self.store.clock()
        attempted = _numbers(validators.get("attempted"))
        # What a refused roster leaves as it was.
        saved = {k: validators[k] for k in ("attempted",) if isinstance(validators.get(k), dict)}
        if shopline.via_url(self.cfg):
            if isinstance(self.store.saved, dict) and self.store.saved.get("agent_profile") == self.cfg["agent_profile"]:
                saved["agent_profile"] = self.cfg["agent_profile"]
        memory = self.roster_memory()
        if memory:
            saved["roster"] = memory  # only an accepted roster in `on` replaces it
        results = {}
        results[self.merchant_feed], _ = await self.isolated(self.merchant_feed, None, {}, None)
        retired = deferred = 0
        accepted = results[self.merchant_feed]["status"] != "failed"
        if not accepted:
            return results, accepted, retired, deferred, saved
        if self.mode == "on":
            # Only an accepted full roster can retire a store. Replay after interrupted cleanup.
            kept = self.kept_feeds()
            for name, pointer in self.store.previous.items():
                if pointer.active and not pointer.merchant_feed and name not in kept:
                    self.store.retire(name)
                    retired += 1
            saved["roster"] = self.memory
        order = self.rotation(attempted)
        for index, name in enumerate(order):
            if self.budget.spent():
                deferred = len(order) - index
                break
            # Recorded before the try, success or failure alike: the store goes behind every store not yet tried.
            attempted[shopline.mark(name)] = self.now
            try:
                results[name], _ = await self.isolated(name, self.roster.merchants[name], {}, None)
            except Exception as error:
                # An error `isolated` does not expect (a bug on one store's data) fails that store only: the poll
                # goes on and its rotation record is saved. `publish` already discarded a snapshot that never became
                # active (or left its id in cleanup_ids for the next `on` poll).
                logger.warning(json.dumps({"code": "store_unexpected_error", "error": type(error).__name__}))
                try:
                    self.store.db.rollback()
                except psycopg2.Error:
                    pass
                results[name] = {"status": "failed", "code": "unexpected:" + type(error).__name__}
            if self.mode == "on" and shopline.via_url(self.cfg) and results[name]["status"] == "failed":
                self.store.mark_feed_failed(name)
        marks = {shopline.mark(n) for n in self.roster.merchants}
        if shopline.via_url(self.cfg):
            saved["agent_profile"] = self.cfg["agent_profile"]
        saved["attempted"] = {k: v for k, v in attempted.items() if k in marks}
        return results, accepted, retired, deferred, saved

    def kept_feeds(self):
        """Held store feeds an accepted roster keeps: its valid stores, and the held copy of every merchant a refused
        row names (until `max_hold` retires it)."""
        kept = set(self.roster.merchants)
        if self.roster.protected:
            for name, mid in self.store.feed_merchants().items():
                if mid in self.roster.protected:
                    kept.add(name)
        return kept

    def rotation(self, attempted):
        """The order stores are tried in: never attempted first, then the least recently attempted."""
        names = sorted(self.roster.merchants)
        return sorted(names, key=lambda n: (attempted.get(shopline.mark(n), float("-inf")), n))

    def roster_memory(self):
        """What the last `on` poll that accepted a roster saved about its rows. Kept across mode changes (`shadow`
        passes it on unchanged and never writes it), so a toggle can neither re-date nor drop a carried row."""
        stored = self.store.saved.get("roster") if isinstance(self.store.saved, dict) else None
        return stored if isinstance(stored, dict) else {}

    def held_memory(self, held_rows):
        """For each held roster row: (when it was last seen valid, its domain keys), from what the last `on` poll
        saved. A held row it did not save (a poll that died before saving, or a copy older than this rule) is not
        carried: fail closed, its merchant's row is dropped and its store copy follows the usual rules."""
        stored = self.roster_memory()
        memory = {}
        for mid, row in held_rows.items():
            entry = stored.get(shopline.mark(mid))
            if (
                isinstance(entry, list)
                and entry
                and type(entry[0]) in (int, float)
                and all(isinstance(k, str) for k in entry[1:])
            ):
                memory[mid] = (entry[0], frozenset(entry[1:]))
        return memory

    async def feed(self, name, merchant, seen, merchants):
        async with shopline.snapshot(self.request, self.cfg, self.published, self.budget, merchant=merchant) as data:
            held_ids = None
            if merchant is None:
                active = {n for n, p in self.store.previous.items() if p.active and not p.merchant_feed}
                roster = shopline.roster(data, self.budget, self.cfg, held=active)
                # In `shadow` too (read only), so shadow reports the refusals `on` would.
                held_rows = self.store.merchant_rows(name)
                memory = self.held_memory(held_rows)
                carried = roster.settle(held_rows, memory, self.now, shopline.max_hold(self.cfg))
                self.roster = roster.check(self.cfg)
                self.memory = roster.remember(carried, memory, self.now)
                items = [*(m.row for m in roster.merchants.values()), *carried.values()]
                held_ids = set(held_rows)
            else:
                items = shopline.products(data, self.budget, self.cfg, merchant)
            row = {
                "context": dict(shopline.MARKET) if merchant else {},
                "format": self.cfg["product_encoding" if merchant else "merchant_encoding"],
            }
            if merchant is None and shopline.via_url(self.cfg):
                # Commit the exact authorized store feed binding set atomically with the roster snapshot
                # so readers can never join a new roster to a superseded store feed before retirement.
                row["context"]["authorized_feeds"] = sorted(roster.merchants)
            fingerprint = data.digest.hex()
            result = None
            if self.mode == "on":
                # The source lock serializes polls. Only a separately granted latest-full
                # contract can order snapshots by observation in the absence of origin time.
                latest = shopline.via_url(self.cfg) and self.cfg["snapshot_order"] == "latest_full"
                held = self.store.previous.get(name)
                if latest:
                    timestamp = datetime.fromtimestamp(self.now, timezone.utc)
                    prev_origin, prev_origin_digest = _origin_version(held)
                    # Persist origin Last-Modified and its content digest atomically in the snapshot
                    # row's context (surviving crashes before Store.finish and across retire/reappear).
                    if data.modified:
                        origin_ts = shopline.modified(data)
                        if prev_origin is not None:
                            spec.require(origin_ts >= prev_origin, "stale_snapshot")
                            if origin_ts == prev_origin:
                                spec.require(prev_origin_digest == fingerprint, "snapshot_identity_changed")
                        row["context"]["origin_modified"] = origin_ts.isoformat()
                        row["context"]["origin_digest"] = fingerprint
                    elif prev_origin is not None:
                        # Once a feed supplies origin timestamps, changed bytes without a timestamp
                        # cannot be verified as newer than the recorded high-water mark.
                        spec.require(
                            held is not None and held.manifest_hash == fingerprint,
                            "missing_or_invalid_last_modified",
                        )
                        row["context"]["origin_modified"] = prev_origin.isoformat()
                        row["context"]["origin_digest"] = prev_origin_digest or fingerprint
                else:
                    timestamp = shopline.modified(data)
                row["generated_at"] = timestamp.isoformat()
                if held and held.generated_at is not None:
                    spec.require(timestamp >= held.generated_at, "stale_snapshot")
                    if timestamp == held.generated_at or (latest and held.manifest_hash == fingerprint):
                        spec.require(held.manifest_hash == fingerprint, "snapshot_identity_changed")
                        # The same roster bytes can still make another roster copy: a carried row lapsed, or an
                        # incumbent changed. Then the copy is rewritten under the same timestamp.
                        same = held_ids is None or {r.merchant_id for r in items} == held_ids
                        if held.active and same:
                            # The same bytes under the same binding, verified by digest: the copy is current.
                            # Atomically advance origin_modified in context if the file carries a newer date.
                            if latest and row["context"] != held.context:
                                self.store.touch(name, context=row["context"])
                            else:
                                self.store.touch(name)
                            result = {"status": "unchanged"}
            if result is None:
                result, _ = await self.publish(name, row, items, fingerprint, None, None)
            if merchant is None and roster.skipped:
                result["skipped"] = dict(roster.skipped)
            return result, None

    async def projections(self, row, items, merchants, currency, is_merchant):
        for item in items:
            yield item


async def sync(dsn, cfg, *, mode, request=fetch):
    spec.require(mode in MODES, "lane_off")
    direct = is_direct(cfg)
    if direct:
        shopline.validate(cfg, writing=mode == "on")
    else:
        spec.validate_config(cfg)
    terms = spec.terms_of(cfg)
    spec.require(mode != "on" or terms["keep"], "terms_forbid_keep")
    contract = digest(json.dumps(cfg, sort_keys=True))
    with session(dsn) as db:
        store = Store(db, cfg["source"])
        if not store.lock():
            return {"status": "busy"}
        try:
            state = store.begin(contract, mode, BACKOFF_SECONDS)
        except FeedError as error:
            if direct and mode == "on" and str(error) == "source_configuration_changed":
                # The poll is refused until the source is reset, but nothing held may outlive `max_hold` meanwhile.
                expire_anyway(store, cfg)
            raise
        if isinstance(state, int):
            return {"status": "deferred", "seconds": state}
        try:
            poll = DirectPoll if direct else Poll
            return await poll(store, cfg, mode, request).run(state)
        except RetryLater as wait:
            store.failed("retry_later", max(wait.seconds, 1))
            raise
        except FeedError as error:
            store.failed(str(error), BACKOFF_SECONDS)
            raise
        except Exception as error:
            store.failed(type(error).__name__, BACKOFF_SECONDS)
            raise
