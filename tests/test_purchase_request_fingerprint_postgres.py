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
