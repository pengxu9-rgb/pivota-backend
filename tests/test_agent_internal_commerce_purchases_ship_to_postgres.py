"""a2a_ship_to on Postgres: the row as the production driver hands it over (the address from JSONB) shows the same members.
The route itself is tested on SQLite. MUST NOT IMPORT `main` (tests/test_agent_internal_commerce_purchases_postgres.py)."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_URL = (os.getenv("DATABASE_URL") or "").strip()
pytestmark = pytest.mark.skipif(not _URL.startswith(("postgresql://", "postgres://")), reason="needs a Postgres DATABASE_URL")

ADDRESS = {"firstName": "Zqfirst", "lastName": "Zqlast", "phone": "+1 555 010 7731", "addressLine1": "7731 Zqline One",
           "city": "Zqcity", "region": "ZQ", "postalCode": "Q7731Z", "country": "US"}
OWNER = "z" * 64


async def test_the_row_from_jsonb_shows_the_checkouts_own_values():
    from db.database import database
    import db.a2a_rail_ledger as ledger
    from db.schema_guard import ensure_required_schema_light
    from services.payment_orchestration import a2a_ship_to, a2a_rail_worker as worker

    if not database.is_connected:
        await database.connect()
    try:
        await ensure_required_schema_light()
        ap = (await ledger.create_purchase(
            agent_id="agent_ship_to_pg", agent_user_ref_hash=OWNER, merchant_domain="merchant.example",
            checkout_url="https://merchant.example/cart/1:1", currency="USD", our_price_minor=4650,
            buyer_email="zq@example.test", shipping_address=ADDRESS))["id"]
        try:
            for state in ("quoting", "awaiting_authorization"):
                await database.execute("UPDATE a2a_rail_purchases SET state = :s, next_poll_at = clock_timestamp() + interval '1 day'"
                                       " WHERE id = :i", {"s": state, "i": ap})
                row = await ledger.get_purchase_for_owner(ap, "agent_ship_to_pg", OWNER)
                assert a2a_ship_to.for_row(row) == {"token_requested": False, "ship_to": {
                    "first_name": "Zqfirst", "last_name": "Zqlast", "line1": "7731 Zqline One", "city": "Zqcity", "region": "ZQ",
                    "postal_code": "Q7731Z", "country": "US"}}
                shipping = dict(worker._checkout_setup(row).shipping)
                assert shipping.pop("email") == "zq@example.test" and shipping.pop("phone") == ADDRESS["phone"]
                assert shipping == worker.checkout_ship_to(row)
        finally:
            await database.execute("DELETE FROM a2a_rail_purchases WHERE id = :i", {"i": ap})
            await database.execute("DELETE FROM a2a_rail_buyer_refs WHERE agent_id = :a", {"a": "agent_ship_to_pg"})
    finally:
        await database.disconnect()
