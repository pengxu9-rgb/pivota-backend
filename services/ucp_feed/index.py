"""One dedicated PostgreSQL session per poll. Stage outside the publication transaction."""

from contextlib import contextmanager
from pathlib import Path

import psycopg2
from psycopg2.extras import Json, execute_values

from .contract import require


def install(dsn):
    with session(dsn) as db, db.cursor() as cur:
        cur.execute(Path(__file__).with_name("schema.sql").read_text())


@contextmanager
def session(dsn):
    db = psycopg2.connect(dsn, connect_timeout=8, application_name="ucp_feed")
    try:
        db.autocommit = True
        yield db
    finally:
        db.close()  # also releases advisory lock and private staging table


class Index:
    def __init__(self, db, source):
        self.db = db
        self.source = source
        self.cur = db.cursor()

    def begin(self, contract):
        c = self.cur
        c.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('ucp_feed:' || %s, 0))",
            (self.source,),
        )
        if not c.fetchone()[0]:
            return None
        c.execute(
            """SELECT contract,validators,ceil(extract(epoch from next_at - now()))::bigint
                     FROM ucp_feed.polls WHERE source=%s""",
            (self.source,),
        )
        current = c.fetchone()
        if current:
            require(current[0] == contract, "source_configuration_changed")
            if current[2] > 0:
                return current[2]
        else:
            c.execute(
                "INSERT INTO ucp_feed.polls(source,contract,next_at) VALUES (%s,%s,now())",
                (self.source, contract),
            )
        c.execute("""CREATE TEMP TABLE incoming
                     (LIKE ucp_feed.records INCLUDING DEFAULTS, PRIMARY KEY (source,feed,record_id))
                     ON COMMIT PRESERVE ROWS""")
        c.execute(
            """SELECT feed,generated_at,context,format,manifest_hash,active
                     FROM ucp_feed.snapshots WHERE source=%s""",
            (self.source,),
        )
        self.previous = {r[0]: r[1:] for r in c.fetchall()}
        return current[1] if current else {}

    def defer(self, seconds):
        self.cur.execute(
            """UPDATE ucp_feed.polls SET next_at=greatest(next_at,now() + %s * interval '1 second')
                          WHERE source=%s""",
            (seconds, self.source),
        )

    def stage(self, feed, batch):
        execute_values(
            self.cur,
            """INSERT INTO incoming
            (source,feed,record_id,merchant_id,title,body,terms) VALUES %s""",
            [
                (
                    self.source,
                    feed,
                    rid,
                    mid,
                    title,
                    Json(record),
                    " ".join([title, rid, *terms])[:32000],
                )
                for rid, mid, title, terms, record in batch
            ],
            template="(%s,%s,%s,%s,%s,%s,to_tsvector('simple',%s))",
        )

    def publish(self, changed, removed, merchant, validators):
        # A corrupt file, absent seller or duplicate ID cannot partially retire the prior snapshot.
        c = self.cur
        with self.db:
            c.execute(
                "DELETE FROM ucp_feed.records WHERE source=%s AND feed=ANY(%s)",
                (self.source, list(changed) + list(removed)),
            )
            c.execute(
                "UPDATE ucp_feed.snapshots SET active=false WHERE source=%s AND feed=ANY(%s)",
                (self.source, list(removed)),
            )
            for feed, (entry, digest) in changed.items():
                c.execute(
                    """INSERT INTO ucp_feed.snapshots
                    (source,feed,generated_at,context,format,manifest_hash,merchant_feed,active)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,true)
                    ON CONFLICT(source,feed) DO UPDATE SET generated_at=excluded.generated_at,
                    context=excluded.context,format=excluded.format,manifest_hash=excluded.manifest_hash,active=true""",
                    (
                        self.source,
                        feed,
                        entry["generated_at"],
                        Json(entry["context"]),
                        entry["format"],
                        digest,
                        feed == merchant,
                    ),
                )
            c.execute("INSERT INTO ucp_feed.records SELECT * FROM incoming")
            count = c.rowcount
            # Reject unknown seller IDs in new product data. Unchanged products
            # with a withdrawn merchant are excluded by the search join below.
            if merchant:
                c.execute(
                    """SELECT 1 FROM incoming p WHERE p.source=%s AND p.feed<>%s
                    AND NOT EXISTS(SELECT 1 FROM ucp_feed.records m WHERE m.source=p.source
                    AND m.feed=%s AND m.record_id=p.merchant_id) LIMIT 1""",
                    (self.source, merchant, merchant),
                )
                require(c.fetchone() is None, "unknown_merchant")
            c.execute(
                "UPDATE ucp_feed.polls SET validators=%s,last_success=now() WHERE source=%s",
                (Json(validators), self.source),
            )
        return count


def search(dsn, source, query, *, feed=None, merchant=None, limit=20):
    """Read only this partner's materializations. Always return market and snapshot provenance."""
    require(query.strip() and 0 < limit <= 100, "invalid_search")
    with session(dsn) as db, db.cursor() as c:
        c.execute(
            """SELECT r.feed,r.merchant_id,m.title,s.context,s.generated_at,r.body
          FROM ucp_feed.records r JOIN ucp_feed.snapshots s USING(source,feed)
          LEFT JOIN ucp_feed.snapshots ms ON ms.source=r.source AND ms.merchant_feed AND ms.active
          LEFT JOIN ucp_feed.records m ON m.source=r.source AND m.feed=ms.feed AND m.record_id=r.merchant_id,
          plainto_tsquery('simple',%s) q
          WHERE r.source=%s AND s.active AND NOT s.merchant_feed AND r.terms @@ q
          AND (ms.feed IS NULL OR m.record_id IS NOT NULL)
          AND (%s IS NULL OR r.feed=%s) AND (%s IS NULL OR r.merchant_id=%s)
          ORDER BY ts_rank_cd(r.terms,q) DESC,r.feed,r.record_id LIMIT %s""",
            (query, source, feed, feed, merchant, merchant, limit),
        )
        return [
            dict(
                feed=f,
                merchant_id=mid,
                merchant_name=name,
                context=ctx,
                generated_at=ts.isoformat(),
                product=body,
                requires_live_check=True,
            )
            for f, mid, name, ctx, ts, body in c.fetchall()
        ]
