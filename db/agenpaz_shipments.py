"""PostgreSQL shipment journal, independent of payment transitions and purchase webhooks.

Only a trusted adapter can call the worker below. Its Grant is server configuration,
never a field of the event. No production adapters are registered. Each call owns
its own short transaction on a dedicated worker connection, never the web pool.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from psycopg2.extras import Json, RealDictCursor

from db.database import database
from db.reap_agentic_ledger import _decode_json
from services.payment_orchestration.shipment_evidence import (
    EvidenceError, Grant, Parcel, TERMINAL, advance, digest, manifest_for, normalize, require, summary,
)


@contextmanager
def _transaction(connection):
    require(not connection.autocommit and connection.get_transaction_status() == 0, "non_idle_connection")
    with connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute("SET LOCAL lock_timeout='1s'")
        cursor.execute("SET LOCAL statement_timeout='2s'")
        yield cursor


class Journal:
    """One already authenticated authority, store and source kind. Verification is upstream."""

    def __init__(self, connection, grant: Grant):
        self.connection = connection
        self.grant = grant

    def bind(self, *, purchase_id: str, checkout_task: str, external_key: str,
             parcels: list[tuple[str, int]]) -> None:
        """Require both the original task and the exact store. Never accept a display order number."""
        require(isinstance(checkout_task, str) and bool(checkout_task.strip()))
        g = self.grant
        external = digest(external_key)
        with _transaction(self.connection) as c:
            c.execute("""
                SELECT a.id, a.quantity, a.terminal_at
                  FROM public.agent_purchases p
                  JOIN public.a2a_rail_purchases a ON p.rail='a2a' AND p.rail_purchase_id=a.id
                   AND p.agent_id=a.agent_id AND p.agent_user_ref_hash=a.agent_user_ref_hash
                 WHERE p.id=%s AND a.state='completed' AND a.pending_write IS NULL AND a.terminal_at IS NOT NULL
                   AND a.checkout_task_id=%s AND a.merchant_domain=%s AND a.final_total_minor >= 0
            """, (purchase_id, checkout_task, g.store_host))
            purchase = c.fetchone()
            require(purchase is not None, "checkout_mismatch")
            manifest = manifest_for(purchase["quantity"], parcels)
            c.execute("""
                INSERT INTO public.agenpaz_shipment_bindings
                    (purchase_id, rail_purchase_id, authority, store_host, source_kind,
                     external_digest, units, placed_at, manifest)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (purchase_id, purchase["id"], g.authority, g.store_host, g.source_kind,
                  external, purchase["quantity"], purchase["terminal_at"], Json(manifest)))
            if not c.rowcount:
                row = self._locked(c, external)
                require(row["purchase_id"] == purchase_id and row["rail_purchase_id"] == purchase["id"]
                        and row["manifest"] == manifest, "conflicting_binding")

    def _locked(self, c, external):
        g = self.grant
        c.execute("""
            SELECT * FROM public.agenpaz_shipment_bindings
             WHERE authority=%s AND store_host=%s AND source_kind=%s AND external_digest=%s
               AND revoked_at IS NULL FOR UPDATE
        """, (g.authority, g.store_host, g.source_kind, external))
        row = c.fetchone()
        require(row is not None, "unbound_order")
        return row

    def revoke(self, external_key: str) -> None:
        with _transaction(self.connection) as c:
            purchase = self._locked(c, digest(external_key))["purchase_id"]
            c.execute("UPDATE public.agenpaz_shipment_bindings SET revoked_at=clock_timestamp() WHERE purchase_id=%s",
                      (purchase,))

    def ingest(self, *, external_key: str, event_key: str, seq: int, parcels: list[Parcel],
               correction: bool = False, backfill: bool = False, subscribed: bool = False) -> str:
        """One complete snapshot. A gap stays pending until replay fills it.

        Stable, contiguous versions start at 1. A different fact at the same version
        is a source conflict. Corrections are explicit NEW versions. No network I/O.
        """
        require(type(seq) is int and 1 <= seq <= 10000)
        require(all(type(flag) is bool for flag in (correction, backfill, subscribed)))
        event = digest(event_key)
        with _transaction(self.connection) as c:
            row = self._locked(c, digest(external_key))
            purchase = row["purchase_id"]
            clean = normalize(row["manifest"], parcels, self.grant, row["placed_at"], datetime.now(timezone.utc))
            c.execute("""
                INSERT INTO public.agenpaz_shipment_events
                    (purchase_id,seq,event_digest,packages,correction,backfill,subscribed)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (purchase, seq, event, Json(clean), correction, backfill, subscribed))
            if not c.rowcount:
                c.execute("""
                    SELECT packages,correction FROM public.agenpaz_shipment_events
                     WHERE purchase_id=%s AND seq=%s AND event_digest=%s
                """, (purchase, seq, event))
                prior = c.fetchone()
                require(prior and prior["packages"] == clean and prior["correction"] == correction, "event_conflict")
                return "duplicate"
            # No notice on replay, gap healing or a previously buffered event.
            _, blocked = self._advance(c, row, max(seq, row["highest_seq"]), live_seq=seq)
            return "needs_correction" if blocked else "recorded"

    def reconcile(self, external_key: str) -> int | None:
        """Drain a bounded page. Return the next required version for a gap or correction."""
        with _transaction(self.connection) as c:
            row = self._locked(c, digest(external_key))
            return self._advance(c, row, row["highest_seq"], live_seq=None)[0]

    @staticmethod
    def _advance(c, row, highest, *, live_seq):
        purchase, last, revision = row["purchase_id"], row["last_seq"], row["revision"]
        processed = row["processed_seq"]
        c.execute("""
            SELECT seq, packages, observed_at, correction, backfill, subscribed
              FROM public.agenpaz_shipment_events
             WHERE purchase_id=%s AND (seq=%s OR seq > %s) ORDER BY seq LIMIT 101
        """, (purchase, last, processed))
        events = c.fetchall()
        previous = events.pop(0)["packages"] if last else []
        checked = row["last_checked_at"]
        for entry in events:
            if entry["seq"] != processed + 1:
                break
            blocked = processed != last
            processed = entry["seq"]
            if blocked and not entry["correction"]:
                continue
            try:
                changed = advance(previous, entry["packages"], entry["correction"])
            except EvidenceError:
                # Keep the valid prefix, including the gap-filler. The rejected
                # sequence is immutable. Future uncorrected versions remain hidden.
                continue
            previous, last = entry["packages"], processed
            checked = max(checked or entry["observed_at"], entry["observed_at"])
            if changed:
                revision += 1
                if last == highest == live_seq and entry["subscribed"] and not entry["backfill"]:
                    c.execute("""
                        INSERT INTO public.agenpaz_tracking_outbox (purchase_id,revision,event_id)
                        VALUES (%s,%s,%s)
                    """, (purchase, revision, str(uuid4())))
        c.execute("""
            UPDATE public.agenpaz_shipment_bindings
               SET last_seq=%s, processed_seq=%s, highest_seq=%s, revision=%s, last_checked_at=%s
             WHERE purchase_id=%s
        """, (last, processed, highest, revision, checked, purchase))
        return (processed + 1 if last < highest else None), processed != last


_READ = """
    SELECT b.authority, b.store_host, b.source_kind, b.revision, b.last_seq, b.highest_seq,
           b.last_checked_at, jsonb_array_length(b.manifest) AS package_count, e.packages
      FROM agenpaz_shipment_bindings b
      JOIN agenpaz_shipment_events e ON e.purchase_id=b.purchase_id AND e.seq=b.last_seq
     WHERE b.purchase_id=:purchase AND b.rail_purchase_id=:child AND b.units=:units
       AND b.store_host=:store AND b.revoked_at IS NULL
"""


async def read_summary(body, approved_sources):
    """After owner verification only. Both the original rail and the parent must match."""
    detail = body["detail"]
    row = await database.fetch_one(_READ, {"purchase": body["purchase_id"], "child": body["rail_purchase_id"],
                                        "units": detail["quantity"], "store": detail["merchant_domain"]})
    if not row or Grant(row["authority"], row["store_host"], row["source_kind"]) not in approved_sources:
        return None
    packages = _decode_json(row["packages"])
    require(len(packages) == row["package_count"] and all(p["source"] == row["source_kind"] for p in packages))
    stale = row["highest_seq"] != row["last_seq"] or (
        any(p["status"] not in TERMINAL for p in packages)
        and row["last_checked_at"] < datetime.now(timezone.utc) - timedelta(hours=24))
    return summary(packages, row["revision"], row["last_checked_at"], stale=stale)
