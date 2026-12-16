"""Actual PostgreSQL round-trip of a checkout example's store page through the product-URL lane."""
import os
import sys
import pytest
sys.path.insert(0, os.path.dirname(__file__))
from test_agent_commerce_reap_routes_postgres import _db, _env, _no_network, client
from sandbox_checkout_examples_url_cases import *
from db.database import IS_POSTGRES
pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="separate real engine collector")
