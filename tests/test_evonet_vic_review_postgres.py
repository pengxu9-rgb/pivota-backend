"""Run the dispatch preflight against disposable PostgreSQL schemas."""
import pytest

from db.database import IS_POSTGRES
from tests.test_evonet_vic_review import *  # noqa: F401,F403

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
