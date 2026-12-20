"""All parcels, sources and times in these tests are synthetic."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from services.payment_orchestration.shipment_evidence import (
    EvidenceError, Grant, Parcel, advance, manifest_for, normalize, summary,
)

GRANT = Grant("fixture", "orders.example", "partner")
T = datetime(2026, 1, 3, 11, 30, tzinfo=timezone.utc)
PLACED = T - timedelta(days=1)
CHECKED = T + timedelta(hours=1)
ITEM = Parcel("unit_a", "in_transit", T, "Example Carrier", date(2026, 1, 6))
MANIFEST = manifest_for(1, [("unit_a", 1)])


def snapshot(**changes):
    return normalize(MANIFEST, [replace(ITEM, **changes)], GRANT, PLACED, CHECKED)


@pytest.mark.parametrize("changes", [
    {"parcel_key": "other"}, {"parcel_key": "https://example.org/private"},
    {"status": "fulfilled"}, {"status": "paid"}, {"event_at": T.replace(tzinfo=None)},
    {"event_at": PLACED - timedelta(seconds=1)}, {"event_at": CHECKED + timedelta(seconds=1)},
    {"carrier": "support@example.org"}, {"carrier": "Tracking 123456789"},
    {"estimated_delivery_date": "tomorrow"},
])
def test_wrong_or_unverifiable_facts_fail_closed(changes):
    with pytest.raises(EvidenceError):
        snapshot(**changes)


@pytest.mark.parametrize("slots", [[], [("a", 1)], [("a", 1), ("a", 1)], [("a", True), ("b", 1)]])
def test_incomplete_or_ambiguous_manifest(slots):
    with pytest.raises(EvidenceError):
        manifest_for(2, slots)


@pytest.mark.parametrize("end", ["delivered", "returned", "exception"])
def test_no_estimate_on_terminal_or_exception_and_no_echo(end):
    raw = snapshot(status=end)
    raw[0].update(tracking_number="sensitive", address="sensitive", estimated_delivery_date="2026-01-06")
    result = summary(raw, 1, CHECKED, stale=False)
    assert "sensitive" not in str(result) and "estimated_delivery_date" not in str(result)
    assert result["delivery_summary"] == end


@pytest.mark.parametrize("changes", [
    {"package_id": "unit_a"}, {"source": "click"}, {"carrier": "123456"},
    {"event_at": (CHECKED + timedelta(minutes=1)).isoformat()}, {"status": "fulfilled"},
])
def test_read_projection_revalidates_stored_fields(changes):
    row = {**snapshot()[0], **changes}
    with pytest.raises(EvidenceError):
        summary([row], 1, CHECKED, stale=False)


def test_time_order_corrections_and_returns():
    prior = snapshot(event_at=T - timedelta(minutes=1))
    current = snapshot()
    assert advance(prior, current, False)
    assert not advance(current, current, False)
    with pytest.raises(EvidenceError, match="older_event_time"):
        advance(current, prior, False)
    delivered = snapshot(status="delivered")
    returned = snapshot(status="returned")
    assert advance(delivered, returned, False)
    with pytest.raises(EvidenceError, match="terminal_conflict"):
        advance(returned, delivered, False)
    assert advance(returned, delivered, True)
    assert "estimated_delivery_date" not in str(summary(current, 2, CHECKED, stale=True))
