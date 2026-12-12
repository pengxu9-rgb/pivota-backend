"""Postgres collector of tests/purchase_request_fingerprint_cases.py: the keyed fingerprint and the spend's
SQL (the CTE, FOR UPDATE SKIP LOCKED, the interval cutoff) on the production dialect.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_reap_wp4b_test \\
        pytest tests/test_purchase_request_fingerprint_postgres.py
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_agent_commerce_reap_routes_postgres import _db, _env, _no_network, client  # noqa: E402,F401
from purchase_request_fingerprint_cases import *  # noqa: E402,F401,F403
from db.database import IS_POSTGRES  # noqa: E402

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="Postgres arm; needs a Postgres DATABASE_URL")


# ── an operator's retirement written BEFORE the keyed fingerprint (Postgres only: migration 255) ──────────
if IS_POSTGRES:
    from test_agent_commerce_reap_routes_postgres import (  # noqa: E402
        BASE, _body, _error, _retirement_args, _seed_atomic_request_lane)
    from db.database import database  # noqa: E402
    import services.purchase_request_fingerprint as fp  # noqa: E402


@pytest.mark.parametrize("key_set", [True, False], ids=["key_set", "key_unset"])
async def test_a_pre_change_retirement_fence_still_recovers_and_still_refuses_create(client, monkeypatch, key_set):
    """A retirement applied before this change stored the UNSALTED digests, in both fences and in its receipt.
    Recovery re-checks fence, receipt and request against each other: with the key or without it, a retired
    attempt must still recover as retired, and its key must still open nothing."""
    from services import reap_unopened_attempt as r

    await _seed_atomic_request_lane(monkeypatch, "cart_link")
    args = await _retirement_args()
    applied = await r.retire_unopened_attempt(**args, dry_run=False)
    # Storage exactly as the pre-change code left it: the bare sha256 of the same canonical request.
    for source in ("native", "cart"):
        keyed = args[source + "_request_hash"]
        assert fp.KEYED_RE.fullmatch(keyed) and fp.LEGACY_RE.fullmatch(keyed.legacy_sha256)
        await database.execute("UPDATE reap_agentic_purchase_keys SET request_hash = :h WHERE idempotency_key = :k",
                               {"h": keyed.legacy_sha256, "k": args[source + "_key"]})
        await database.execute(f"UPDATE reap_unopened_attempt_retirements SET {source}_request_hash = :h "
                               "WHERE receipt_id = :r", {"h": keyed.legacy_sha256, "r": applied["reconciliation_id"]})
    if not key_set:
        monkeypatch.delenv(fp.KEY_ENV, raising=False)
    assert fp.key_configured() is key_set
    for lane, name in (("reap_variant", "native_key"), ("cart_link", "cart_key")):
        body = _body(item_source=lane, idempotency_key=args[name])
        legacy = {k: v for k, v in body.items() if not k.startswith("expected_")}
        recovered = await client.post(f"{BASE}/purchases/recover", json=legacy)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json() == {"recovery_status": "retired", "reconciliation_id": applied["reconciliation_id"]}
        created = await client.post(f"{BASE}/purchases", json=legacy)
        assert created.status_code == 409 and _error(created) == "attempt_retired", created.text
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 0
    # Nothing re-keyed or spent the fences: they are the documented exception.
    stored = {row["request_hash"] for row in await database.fetch_all(
        "SELECT request_hash FROM reap_agentic_purchase_keys WHERE idempotency_key IN (:a, :b)",
        {"a": args["native_key"], "b": args["cart_key"]})}
    assert stored == {args["native_request_hash"].legacy_sha256, args["cart_request_hash"].legacy_sha256}
