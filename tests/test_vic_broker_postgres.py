"""Run migration 324 and the VIC broker tests in the PostgreSQL dialect gate (trigger, rollback refusal)."""

import pytest

from db.database import IS_POSTGRES
from tests.test_vic_broker import *  # noqa: F401,F403

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
