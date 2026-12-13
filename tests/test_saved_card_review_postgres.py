"""Collect the review ledger and HTTP contract in the PostgreSQL dialect gate.

Each test uses the shared isolated_db fixture, which requires a disposable
database name and creates a fresh schema with its own search path.
"""

import pytest

from db.database import IS_POSTGRES
from tests.test_accounts_saved_card_review import *  # noqa: F401,F403
from tests.test_saved_card_reviews_db import *  # noqa: F401,F403

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
