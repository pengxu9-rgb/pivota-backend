"""The granted-feed copy in public.ucp_feed_* (migration 335). One dedicated PostgreSQL session per poll.

No DDL here: the tables come only from the hand-applied migration. Nothing that serves buyers reads these tables, and
no other module writes them (tests/test_shopline_feed.py pins both). Every write is a short transaction with its own
statement_timeout and lock_timeout; a snapshot is written in batches under its own id, the active pointer flips in
one short transaction, and the replaced snapshot's rows are deleted in batches after it. A snapshot that fails, or a
poll that dies, leaves its id in `cleanup_ids`, and the next poll deletes those rows before anything else.
"""

from contextlib import contextmanager
from typing import NamedTuple

import psycopg2
import psycopg2.errors
from psycopg2.extras import Json, execute_values

from .contract import Merchant, instant, require
from .transport import FeedError

BATCH_ROWS = 500
STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "3s"
TABLES = ("ucp_feed_polls", "ucp_feed_snapshots", "ucp_feed_records", "ucp_feed_merchants")


def plain_dsn(dsn):
    for prefix in ("postgresql+asyncpg://", "postgres+asyncpg://"):
        if dsn.startswith(prefix):
            return "postgresql://" + dsn[len(prefix):]
    return dsn


@contextmanager
def session(dsn):
    db = psycopg2.connect(plain_dsn(dsn), connect_timeout=8, application_name="ucp_feed")
    try:
        yield db
    finally:
        db.close()  # also releases the source's advisory lock


class Pointer(NamedTuple):
    snapshot_id: object
    generated_at: object
    context: dict
    format: object
    manifest_hash: object
    merchant_feed: bool
    active: bool
    #: Seconds since the copy was last published, or re-verified unchanged by the direct adapter (`touch`), at the
    #: start of the poll; None when it never was.
    age: object = None


class Store:
    def __init__(self, db, source):
        self.db = db
        self.source = source
        self.previous = {}
        self.saved = {}

    @contextmanager
    def tx(self):
        """One short transaction, bounded by its own statement and lock timeouts."""
        try:
            with self.db.cursor() as c:
                c.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT,))
                c.execute("SET LOCAL lock_timeout = %s", (LOCK_TIMEOUT,))
                yield c
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def lock(self):
        """The source's session advisory lock: one poll of a source at a time."""
        with self.tx() as c:
            c.execute(
                "SELECT pg_try_advisory_lock(hashtextextended('ucp_feed:' || %s, 0))",
                (self.source,),
            )
            return c.fetchone()[0]

    def begin(self, contract, mode, backoff):
        """The validators to send, or the seconds until the source is due. Clears what a dead poll left behind."""
        with self.tx() as c:
            c.execute(
                "SELECT pg_catalog.to_regclass('public.ucp_feed_polls') IS NOT NULL"
                " AND pg_catalog.to_regclass('public.ucp_feed_merchants') IS NOT NULL"
            )
            require(c.fetchone()[0], "feed_tables_missing")
            c.execute(
                """SELECT contract, mode, validators, ceil(extract(epoch FROM next_at - now()))::bigint
                     FROM public.ucp_feed_polls WHERE source = %s FOR UPDATE""",
                (self.source,),
            )
            current = c.fetchone()
            # The poll state as stored, whatever mode wrote it (the direct adapter keeps its roster memory across
            # mode changes); `validators` below is what this mode may send.
            self.saved = current[2] if current else {}
            if current:
                require(current[0] == contract, "source_configuration_changed")
                if current[3] > 0:
                    return current[3]
                validators = current[2] if current[1] == mode else {}
                # A poll that dies is retried after the short backoff, not at once.
                c.execute(
                    """UPDATE public.ucp_feed_polls SET next_at = now() + %s * interval '1 second',
                              updated_at = now() WHERE source = %s""",
                    (backoff, self.source),
                )
            else:
                validators = {}
                c.execute(
                    """INSERT INTO public.ucp_feed_polls (source, contract, mode, next_at)
                       VALUES (%s, %s, %s, now() + %s * interval '1 second')""",
                    (self.source, contract, mode, backoff),
                )
            c.execute(
                """SELECT feed, snapshot_id, generated_at, context, format, manifest_hash, merchant_feed, active,
                          extract(epoch FROM now() - published_at)::float8, cleanup_ids
                     FROM public.ucp_feed_snapshots WHERE source = %s""",
                (self.source,),
            )
            rows = c.fetchall()
        self.previous = {r[0]: Pointer(*r[1:9]) for r in rows}
        if mode != "on":
            # Shadow writes poll state only; what an earlier `on` poll left is deleted by the next `on` poll. Nothing
            # reads rows outside an active pointer, so leaving them meanwhile changes nothing that is read.
            return validators
        for feed, *_, cleanup in rows:
            for snapshot_id in cleanup:
                self.discard(feed, snapshot_id)
        return validators

    def merchants(self, feed):
        """The merchant ids of the active snapshot of the merchant feed, or None when there is none."""
        pointer = self.previous.get(feed)
        if not pointer or not pointer.active:
            return None
        with self.tx() as c:
            c.execute(
                """SELECT merchant_id FROM public.ucp_feed_merchants
                    WHERE source = %s AND feed = %s AND snapshot_id = %s""",
                (self.source, feed, pointer.snapshot_id),
            )
            return {r[0] for r in c.fetchall()}

    def merchant_rows(self, feed):
        """The active merchant feed snapshot's rows (merchant id -> Merchant), empty when there is none."""
        pointer = self.previous.get(feed)
        if not pointer or not pointer.active:
            return {}
        with self.tx() as c:
            c.execute(
                """SELECT merchant_id, name, seller_domain FROM public.ucp_feed_merchants
                    WHERE source = %s AND feed = %s AND snapshot_id = %s""",
                (self.source, feed, pointer.snapshot_id),
            )
            return {r[0]: Merchant(*r) for r in c.fetchall()}

    def feed_merchants(self):
        """For each active product feed of the source, the merchant id its rows carry (None for an empty copy).
        One row per feed, read through the primary key: never a scan of every record."""
        with self.tx() as c:
            c.execute(
                """SELECT s.feed, (SELECT r.merchant_id FROM public.ucp_feed_records r
                                    WHERE r.source = s.source AND r.feed = s.feed AND r.snapshot_id = s.snapshot_id
                                    LIMIT 1)
                     FROM public.ucp_feed_snapshots s
                    WHERE s.source = %s AND s.active AND NOT s.merchant_feed""",
                (self.source,),
            )
            return dict(c.fetchall())

    def clock(self):
        """The database's time (epoch seconds): the one clock every copy age is measured by."""
        with self.tx() as c:
            c.execute("SELECT extract(epoch FROM now())::float8")
            return c.fetchone()[0]

    def ages(self):
        """For each active snapshot of the source, the seconds since it was published or re-verified (None when
        never), read fresh: what this poll refreshed or retired is already counted."""
        with self.tx() as c:
            c.execute(
                """SELECT feed, extract(epoch FROM now() - published_at)::float8 FROM public.ucp_feed_snapshots
                    WHERE source = %s AND active""",
                (self.source,),
            )
            return dict(c.fetchall())

    def touch(self, feed, *, context=None):
        """The direct adapter re-read an unchanged active copy and found it current: it counts as refreshed.
        Clears any prior `last_attempt_failed` marker and atomically persists `context` when given."""
        with self.tx() as c:
            if context is None:
                c.execute(
                    """UPDATE public.ucp_feed_snapshots
                          SET published_at = now(), context = context - 'last_attempt_failed'
                        WHERE source = %s AND feed = %s AND active""",
                    (self.source, feed),
                )
            else:
                cleaned = {k: v for k, v in context.items() if k != "last_attempt_failed"}
                c.execute(
                    """UPDATE public.ucp_feed_snapshots
                          SET published_at = now(), context = %s
                        WHERE source = %s AND feed = %s AND active""",
                    (Json(cleaned), self.source, feed),
                )

    def mark_feed_failed(self, feed):
        """Persist that the latest attempt for this store feed failed; survives deferrals until a successful
        publish (`flip`) or verified unchanged refresh (`touch`) clears it."""
        with self.tx() as c:
            c.execute(
                """UPDATE public.ucp_feed_snapshots
                      SET context = context || '{"last_attempt_failed": true}'::jsonb
                    WHERE source = %s AND feed = %s AND active AND NOT merchant_feed""",
                (self.source, feed),
            )

    def stage_begin(self, feed, snapshot_id, merchant_feed):
        """Name the new snapshot for cleanup BEFORE its first row is written."""
        with self.tx() as c:
            c.execute(
                """INSERT INTO public.ucp_feed_snapshots (source, feed, merchant_feed, cleanup_ids)
                   VALUES (%s, %s, %s, ARRAY[%s]::text[])
                   ON CONFLICT (source, feed) DO UPDATE
                   SET cleanup_ids = public.ucp_feed_snapshots.cleanup_ids || EXCLUDED.cleanup_ids""",
                (self.source, feed, merchant_feed, snapshot_id),
            )

    def stage_products(self, feed, snapshot_id, market, currency, prices_kept, batch):
        self._insert(
            """INSERT INTO public.ucp_feed_records (source, feed, snapshot_id, market, currency, merchant_id,
                   seller_domain, product_id, variant_ids, gtins, title, description, body, prices_kept)
               VALUES %s""",
            [
                (self.source, feed, snapshot_id, market, currency, p.merchant_id, None, p.product_id,
                 p.variant_ids, p.gtins, p.title, p.description, Json(p.body), prices_kept)
                for p in batch
            ],
        )

    def stage_merchants(self, feed, snapshot_id, batch):
        self._insert(
            """INSERT INTO public.ucp_feed_merchants (source, feed, snapshot_id, merchant_id, name, seller_domain)
               VALUES %s""",
            [(self.source, feed, snapshot_id, m.merchant_id, m.name, m.seller_domain) for m in batch],
        )

    def _insert(self, sql, rows):
        try:
            with self.tx() as c:
                execute_values(c, sql, rows, page_size=BATCH_ROWS)
        except psycopg2.errors.UniqueViolation:
            raise FeedError("duplicate_record") from None
        except (psycopg2.errors.CheckViolation, psycopg2.DataError, ValueError):
            # A value Postgres refuses (a CHECK, text or json it cannot read, a NUL psycopg2 will not send) refuses
            # this feed's snapshot only.
            raise FeedError("record_refused_by_database") from None

    def flip(self, feed, snapshot_id, row, manifest_hash, merchant_feed, market, currency, count, skipped):
        """Make the staged snapshot the active one, in one short transaction. Never backwards.

        `generated_at` goes to Postgres as the parsed instant (microseconds, as Python keeps it), never as the raw
        string: Postgres would round extra fractional digits where Python truncates, and every later poll would
        then read as older than the copy."""
        generated_at = instant(row["generated_at"])
        with self.tx() as c:
            c.execute(
                """SELECT snapshot_id, active, generated_at > %s FROM public.ucp_feed_snapshots
                    WHERE source = %s AND feed = %s FOR UPDATE""",
                (generated_at, self.source, feed),
            )
            old_id, active, newer_held = c.fetchone()
            require(not newer_held, "stale_snapshot")
            old = old_id if old_id and old_id != snapshot_id else None
            c.execute(
                """UPDATE public.ucp_feed_snapshots
                      SET snapshot_id = %s, active = true, generated_at = %s, context = %s, format = %s,
                          manifest_hash = %s, merchant_feed = %s, market = %s, currency = %s, record_count = %s,
                          skipped = %s, published_at = now(),
                          cleanup_ids = array_remove(cleanup_ids, %s) || %s::text[]
                    WHERE source = %s AND feed = %s""",
                (snapshot_id, generated_at, Json(row["context"]), row["format"], manifest_hash,
                 merchant_feed, market, currency, count, Json(skipped), snapshot_id,
                 [old] if old else [], self.source, feed),
            )
        return old

    def retire(self, feed):
        """The feed left the authenticated list (or its scope): nothing of it stays."""
        with self.tx() as c:
            c.execute(
                """UPDATE public.ucp_feed_snapshots
                      SET active = false, record_count = 0,
                          cleanup_ids = cleanup_ids || CASE WHEN snapshot_id IS NULL THEN '{}'::text[]
                                                             ELSE ARRAY[snapshot_id] END
                    WHERE source = %s AND feed = %s RETURNING snapshot_id""",
                (self.source, feed),
            )
            found = c.fetchone()
        if found and found[0]:
            self.discard(feed, found[0])

    def discard(self, feed, snapshot_id):
        """Delete one snapshot's rows in batches, then forget its id."""
        for table, key in (("ucp_feed_records", "product_id"), ("ucp_feed_merchants", "merchant_id")):
            while True:
                with self.tx() as c:
                    c.execute(
                        f"""DELETE FROM public.{table}
                             WHERE source = %s AND feed = %s AND snapshot_id = %s
                               AND {key} = ANY(ARRAY(SELECT {key} FROM public.{table}
                                                      WHERE source = %s AND feed = %s AND snapshot_id = %s
                                                      LIMIT %s))""",
                        (self.source, feed, snapshot_id, self.source, feed, snapshot_id, BATCH_ROWS),
                    )
                    if c.rowcount < BATCH_ROWS:
                        break
        with self.tx() as c:
            c.execute(
                """UPDATE public.ucp_feed_snapshots SET cleanup_ids = array_remove(cleanup_ids, %s)
                    WHERE source = %s AND feed = %s""",
                (snapshot_id, self.source, feed),
            )

    def withdraw(self, merchants):
        """Delete, in batches, every product of this source whose merchant the merchant feed no longer lists."""
        keep = sorted(merchants)
        removed = 0
        while True:
            with self.tx() as c:
                c.execute(
                    """DELETE FROM public.ucp_feed_records
                        WHERE ctid = ANY(ARRAY(SELECT ctid FROM public.ucp_feed_records
                                                WHERE source = %s AND merchant_id <> ALL(%s::text[])
                                                LIMIT %s))""",
                    (self.source, keep, BATCH_ROWS),
                )
                removed += c.rowcount
                if c.rowcount < BATCH_ROWS:
                    break
        if removed:
            with self.tx() as c:
                c.execute(
                    """UPDATE public.ucp_feed_snapshots s
                          SET record_count = (SELECT count(*) FROM public.ucp_feed_records r
                                               WHERE r.source = s.source AND r.feed = s.feed
                                                 AND r.snapshot_id = s.snapshot_id)
                        WHERE s.source = %s AND s.active AND NOT s.merchant_feed""",
                    (self.source,),
                )
        return removed

    def finish(self, *, mode, validators, status, counts, next_seconds, success):
        """Poll state and counts only: codes and numbers, never record content or a URL."""
        with self.tx() as c:
            c.execute(
                """UPDATE public.ucp_feed_polls
                      SET mode = %s, validators = %s, last_status = %s, last_counts = %s,
                          next_at = now() + %s * interval '1 second',
                          last_success = CASE WHEN %s THEN now() ELSE last_success END, updated_at = now()
                    WHERE source = %s""",
                (mode, Json(validators), status, Json(counts), next_seconds, success, self.source),
            )

    def failed(self, code, seconds):
        try:
            self.db.rollback()
            with self.tx() as c:
                c.execute(
                    """UPDATE public.ucp_feed_polls
                          SET last_status = 'failed', last_counts = %s,
                              validators = validators - 'if-none-match' - 'if-modified-since',
                              next_at = now() + %s * interval '1 second', updated_at = now()
                        WHERE source = %s""",
                    (Json({"code": code}), seconds, self.source),
                )
        except psycopg2.Error:
            pass  # begin() already pushed next_at past the backoff
