"""Private fixture evidence. No merchant lookup, order writes or public shipment states."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser

from .relay import Binding, Relay

# Closed vocabulary for the cosmetics.invalid lab. A real merchant needs a reviewed adapter.
RECEIPT = "Your order is confirmed"
SHIPMENT = "Your shipment update"
SENDER = "orders@cosmetics.invalid"
ORDER_LINK = re.compile(r"https://cosmetics\.invalid/orders/[a-zA-Z0-9_-]{8,64}")
TRACKING = re.compile(r"TEST[0-9]{8,16}")
TYPES = {"Order number", "View order"}
PARCEL_TYPES = {"Carrier", "Tracking number", "Track package", "Shipment status"}


class Unsupported(ValueError):
    pass


def _check(ok):
    if not ok:
        raise Unsupported("unsupported_template")


@dataclass(frozen=True, repr=False)
class Parcel:
    tracking: str
    carrier: str
    link: str | None
    reported: str


@dataclass(frozen=True, repr=False)
class Candidate:
    number: str | None
    order_url: str | None
    parcel: Parcel | None


def _bodies(part, depth=0):
    _check(depth <= 2 and not part.defects)
    for key in ("Content-Type", "Content-Transfer-Encoding", "Content-Disposition"):
        _check(len(part.get_all(key, [])) <= 1)
        if key in part:
            _check(not part[key].defects)
    _check(not part.get_filename() and part.get_content_disposition() in (None, "inline"))
    kind = part.get_content_type()
    if kind == "multipart/mixed":
        # Only the first part can be the body. Never use an attached or embedded message.
        parts = list(part.iter_parts())
        _check(1 <= len(parts) <= 6)
        _check(all(p.is_attachment() or p.get_content_maintype() == "message" for p in parts[1:]))
        return _bodies(parts[0], depth + 1)
    if kind == "multipart/alternative":
        parts = list(part.iter_parts())
        _check([p.get_content_type() for p in parts] == ["text/plain", "text/html"])
        return [_bodies(p, depth + 1)[0] for p in parts]
    _check(kind in ("text/plain", "text/html"))
    _check(part.get_content_charset() in (None, "utf-8", "us-ascii"))
    _check(part.get("Content-Transfer-Encoding", "7bit").lower() in
           ("7bit", "8bit", "base64", "quoted-printable"))
    data = part.get_payload(decode=True)
    _check(not part.defects and data and len(data) <= 8192 and data.isascii())
    lines = data.decode("ascii").strip().splitlines()
    _check(len(lines) <= 24)
    result = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if kind == "text/html":
            # Exact, line-oriented HTML fixture grammar. Reject hidden or active markup.
            paragraph = re.fullmatch(r"<p>([^<>]+)</p>", line)
            link = re.fullmatch(r'<a href="([^"<>]+)">(View order|Track package)</a>', line)
            _check(paragraph or link)
            line = paragraph[1] if paragraph else f"{link[2]}: {link[1]}"
        else:
            if line.startswith(">"):
                break
        result.append(line)
    return [result]


def _fields(subject, lines):
    allowed = TYPES if subject == RECEIPT else TYPES | PARCEL_TYPES
    fields = {}
    for line in lines:
        name, sep, value = line.partition(": ")
        _check(sep and name in allowed and name not in fields and value)
        fields[name] = value
    number = fields.get("Order number")
    _check(number is None or re.fullmatch(r"#[0-9]{4,10}", number))
    link = fields.get("View order", "")
    order_url = link if ORDER_LINK.fullmatch(link) else None
    parcel = None
    if subject == SHIPMENT:
        tracking = fields.get("Tracking number", "")
        carrier = fields.get("Carrier")
        status = fields.get("Shipment status")
        _check(carrier == "Fixture Express" and TRACKING.fullmatch(tracking))
        _check(status in ("Label created", "Dispatched"))
        tracking_url = fields.get("Track package")
        if tracking_url != f"https://carrier.invalid/track/{tracking}":
            tracking_url = None
        parcel = Parcel(tracking, carrier, tracking_url, status)
    _check(number or order_url or parcel)
    return Candidate(number, order_url, parcel)


def _parse(raw):
    # Bound the size and MIME containers before recursively parsing untrusted content.
    _check(len(raw) <= 65536 and raw.lower().count(b"content-type") <= 12)
    msg = BytesParser(policy=policy.strict).parsebytes(raw)
    _check("In-Reply-To" not in msg and "References" not in msg)
    _check(len(msg.get_all("Subject", [])) == 1 and msg["Subject"] in (RECEIPT, SHIPMENT))
    versions = [_fields(msg["Subject"], lines) for lines in _bodies(msg)]
    _check(len(set(versions)) == 1)
    return versions[0]


@dataclass(repr=False)
class Case:
    """One private case per immutable binding. Retain independent provenance on conflict."""

    binding: Binding
    checkout_reference: str | None
    _events: dict[str, Candidate] = field(default_factory=dict, init=False, repr=False)

    def consume(self, relay: Relay):
        counts = {"accepted": 0, "ignored": 0, "failed": 0}
        for item in relay.pending(self.binding):
            try:
                _check(item.binding.merchant_sender == SENDER)
                candidate = _parse(item.raw)
            except Unsupported:
                counts["ignored"] += 1
            except Exception:
                # No exception text, payload or identifiers. Keep the item for a private retry.
                counts["failed"] += 1
                continue
            else:
                self._events[item.event] = candidate
                counts["accepted"] += 1
            relay.acknowledge(item)
        return counts

    def snapshot(self, *, purchase_resolved: bool):
        """For local review only. A caller simulates resolution independently of the email."""
        if purchase_resolved is not True:
            return Snapshot("buffered")
        numbers = {c.number for c in self._events.values() if c.number}
        links = {c.order_url for c in self._events.values() if c.order_url}
        if len(numbers) > 1 or len(links) > 1:
            return Snapshot("review")
        parcels = {}
        for event in self._events.values():
            parcel = event.parcel
            if parcel:
                parcels.setdefault((parcel.carrier, parcel.tracking), set()).add(parcel)
        return Snapshot("candidate" if self._events else "empty", next(iter(numbers), None),
                        next(iter(links), None), {k: frozenset(v) for k, v in parcels.items()})


@dataclass(frozen=True, repr=False)
class Snapshot:
    disposition: str
    number: str | None = None
    order_url: str | None = None
    # Keep individual observations. No whole-order status or chronological inference.
    packages: dict[tuple[str, str], frozenset[Parcel]] = field(default_factory=dict)
