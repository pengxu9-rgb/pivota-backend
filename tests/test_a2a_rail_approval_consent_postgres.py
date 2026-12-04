"""The approval-consent tests on Postgres: the SAME tests as tests/test_a2a_rail_approval_consent.py, collected here so the
Postgres dialect gate runs them, plus the statement's PREPARE.
"""

from __future__ import annotations

import os
import re

import pytest

from tests.test_a2a_rail_approval_consent import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_approval_consent import _db, gate_on_picker_off, ledger  # noqa: F401 - fixtures

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def test_the_statement_prepares():
    import asyncpg
    seen = {}
    sql = re.sub(r"(?<!:):([a-z_]+)", lambda m: seen.setdefault(m.group(1), f"${len(seen) + 1}"),
                 ledger._MARK_WITH_APPROVAL_CONSENT_SQL)
    a = await asyncpg.connect(DATABASE_URL)
    try:
        await a.prepare(sql)
    finally:
        await a.close()
