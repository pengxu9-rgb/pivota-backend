"""Private interface between a verified source adapter and the shipment journal.

The first adapter must establish an immutable order key and an exhaustive manifest
for a single-item checkout. Only contiguous, complete source snapshots are accepted.
There is no public parser for webhook bodies and no implicit 'paid' -> 'shipped'.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

STATES = frozenset({"label_created", "shipped", "in_transit", "out_for_delivery",
                    "delivered", "exception", "returned"})
TERMINAL = {"delivered", "returned"}
ORDERED = ("label_created", "shipped", "in_transit", "out_for_delivery", "delivered", "returned")
UTC = timezone.utc
CARRIER = re.compile(r"[A-Za-z][A-Za-z &'\-]{0,47}")
SOURCES = frozenset({"partner", "merchant", "carrier"})


class EvidenceError(ValueError):
    """A fixed reason only. Never report values from the source."""


def require(ok, reason="invalid_evidence"):
    if not ok:
        raise EvidenceError(reason)


def digest(key: str) -> str:
    require(type(key) is str and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key))
    return hashlib.sha256(key.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Grant:
    authority: str
    store_host: str
    source_kind: str

    def __post_init__(self):
        require(type(self.authority) is str and re.fullmatch(r"[a-z0-9_-]{1,64}", self.authority))
        require(type(self.source_kind) is str and self.source_kind in SOURCES)
        require(type(self.store_host) is str and len(self.store_host) <= 253 and "." in self.store_host)
        require(all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                    for part in self.store_host.split(".")))


@dataclass(frozen=True)
class Parcel:
    parcel_key: str
    status: str
    event_at: datetime
    carrier: str | None = None
    estimated_delivery_date: date | None = None


def manifest_for(units: int, parcels: list[tuple[str, int]]) -> list[dict]:
    require(1 <= len(parcels) <= 20 and type(units) is int and 1 <= units <= 99)
    require(all(type(n) is int and n > 0 for _, n in parcels))
    require(sum(n for _, n in parcels) == units, "incomplete_manifest")
    result = [{"key": digest(key), "units": count} for key, count in parcels]
    require(len({item["key"] for item in result}) == len(result), "duplicate_package")
    return result


def instant(value: datetime) -> datetime:
    require(type(value) is datetime and value.utcoffset() is not None)
    return value.astimezone(UTC)


def normalize(manifest: list[dict], parcels: list[Parcel], grant: Grant,
              placed_at: datetime, observed_at: datetime) -> list[dict]:
    require(1 <= len(parcels) == len(manifest) <= 20, "incomplete_snapshot")
    rows = {digest(p.parcel_key): p for p in parcels}
    require(len(rows) == len(manifest), "duplicate_package")
    result = []
    for index, slot in enumerate(manifest, start=1):
        p = rows.get(slot["key"])
        require(p is not None, "wrong_package")
        require(type(p.status) is str and p.status in STATES, "unknown_event")
        event_at = instant(p.event_at)
        require(instant(placed_at) <= event_at <= instant(observed_at), "event_time")
        row = {"package_id": f"pkg_{index:02d}", "status": p.status, "source": grant.source_kind,
               "event_at": event_at.isoformat().replace("+00:00", "Z")}
        if p.carrier is not None:
            require(type(p.carrier) is str and CARRIER.fullmatch(p.carrier))
            row["carrier"] = p.carrier
        if p.estimated_delivery_date is not None and p.status not in TERMINAL | {"exception"}:
            require(type(p.estimated_delivery_date) is date)
            row["estimated_delivery_date"] = p.estimated_delivery_date.isoformat()
        result.append(row)
    return result


def advance(previous: list[dict], current: list[dict], correction: bool) -> bool:
    """Reject contradictory updates for reconciliation. A return is a new fact after delivery."""
    if previous and not correction:
        require(len(previous) == len(current))
        for old, new in zip(previous, current):
            before, after = old["status"], new["status"]
            require(datetime.fromisoformat(new["event_at"]) >= datetime.fromisoformat(old["event_at"]),
                    "older_event_time")
            if before in TERMINAL:
                require(after == before or (before == "delivered" and after == "returned"), "terminal_conflict")
            if before in ORDERED and after in ORDERED:
                require(ORDERED.index(after) >= ORDERED.index(before), "regression")
    return previous != current


def summary(packages, revision, last_checked, *, stale):
    """Rebuild the public projection from named fields. No order-level completion on a partial manifest."""
    require(type(revision) is int and revision > 0 and 1 <= len(packages) <= 20)
    checked = instant(last_checked)
    states = {p["status"] for p in packages}
    require(bool(states) and states <= STATES)
    overall = (next(iter(states)) if len(states) == 1 else "exception" if "exception" in states
               else "partially_delivered" if "delivered" in states else "unknown")
    clean = []
    for index, p in enumerate(packages, start=1):
        require(p["package_id"] == f"pkg_{index:02d}")
        require(p["source"] in SOURCES)
        event_at = instant(datetime.fromisoformat(p["event_at"]))
        require(event_at <= checked and event_at.isoformat().replace("+00:00", "Z") == p["event_at"])
        row = {k: p[k] for k in ("package_id", "status", "event_at", "source")}
        if "carrier" in p:
            require(type(p["carrier"]) is str and CARRIER.fullmatch(p["carrier"]))
            row["carrier"] = p["carrier"]
        if not stale and p["status"] not in TERMINAL | {"exception"} and "estimated_delivery_date" in p:
            eta = date.fromisoformat(p["estimated_delivery_date"])
            require(eta.isoformat() == p["estimated_delivery_date"])
            row["estimated_delivery_date"] = eta.isoformat()
        clean.append(row)
    return {"coverage": "automatic", "order_state": "placed", "delivery_summary": overall,
            "revision": revision, "freshness": "stale" if stale else "current",
            "last_checked_at": instant(last_checked).isoformat().replace("+00:00", "Z"),
            "confirmed_package_count": len(clean), "packages": clean}
