"""tests/test_catalog_connector_payload.py on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py`
glob. Every case of that file runs here, against a JSONB column.

THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one process).
"""

from __future__ import annotations

import os

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith(("postgresql://", "postgres://"))
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME for m in ("dialect_check", "_test", "test_")),
    reason="needs a throwaway Postgres DATABASE_URL",
)

if _IS_PG:
    from tests.test_catalog_connector_payload import *  # noqa: F401,F403,E402
    # A star import skips names with a leading underscore; the autouse fixture is one.
    from tests.test_catalog_connector_payload import _db, _post, _rows, _stored  # noqa: F401,E402


async def test_the_column_holds_a_json_object():
    from db.database import database

    await _post({"id": 1, "email": "jane@example.com"})
    kind = await database.fetch_val(
        "SELECT jsonb_typeof(payload_json) FROM catalog_sync_events WHERE merchant_id = :m", {"m": "merch_catpayload_1"}
    )
    assert kind == "object"


async def test_text_that_jsonb_cannot_hold_is_dropped_with_the_field_it_is_in():
    await _post(content=b'{"id": 1, "title": "a\\u0000b", "price": NaN}')
    assert (await _stored())["payload"] == {"id": 1, "pii_stripped": True, "pii_rule": 2}
