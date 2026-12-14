"""Run migration 322 and the concurrent VIC ledger tests in the PostgreSQL dialect gate."""

import pytest

from db.database import IS_POSTGRES
from tests.test_vic_authorizations import *  # noqa: F401,F403

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
