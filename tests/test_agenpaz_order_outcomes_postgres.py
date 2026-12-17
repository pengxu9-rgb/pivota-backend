"""The post-order write-back's tests on Postgres: the SAME tests as tests/test_agenpaz_order_outcomes.py (one source,
dialect-aware), collected here so the Postgres dialect gate runs them.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_agenpaz_order_outcomes_postgres.py
"""

from __future__ import annotations

import os

import pytest

from tests.test_agenpaz_order_outcomes import *  # noqa: F401,F403 - the tests
from tests.test_agenpaz_order_outcomes import _db, _dials, _outcomes  # noqa: F401 - the autouse fixtures

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]

# Replaces the imported SQLite-arm mark: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)
