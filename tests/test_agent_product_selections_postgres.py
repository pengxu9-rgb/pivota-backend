"""Collect the product-selection ledger tests in the PostgreSQL dialect gate.

Each test uses the module's isolated_db fixture, which requires a disposable database name and creates a fresh
schema with its own search path.
"""

import pytest

from db.database import IS_POSTGRES
from tests.test_agent_product_selections_db import *  # noqa: F401,F403
from tests.test_agent_product_selections_routes import *  # noqa: F401,F403
from tests.test_agent_product_selections_approve import *  # noqa: F401,F403
from tests.test_product_selection_chat import *  # noqa: F401,F403
from tests.test_agent_product_selections_approve import _db, _env, _no_network  # noqa: F401 - autouse fixtures

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
