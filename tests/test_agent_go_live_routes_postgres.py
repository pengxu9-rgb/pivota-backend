"""The go-live route tests on Postgres: the SAME tests as tests/test_agent_go_live_routes.py (one source,
dialect-aware), collected here so the Postgres dialect gate runs them on migration 333 as its one-off applies it.

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_golive_dialect_check \\
        python -m pytest tests/test_agent_go_live_routes_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""
from __future__ import annotations

import os

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("dialect_check", "_test")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

if _IS_PG:
    from tests.test_agent_go_live_routes import *  # noqa: F401,F403 - the tests
    from tests.test_agent_go_live_routes import _db, client  # noqa: F401 - the fixtures
