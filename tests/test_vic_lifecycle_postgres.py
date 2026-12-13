"""VIC coordinator races and confirmed-review checks on disposable PostgreSQL."""
import pytest

from db.database import IS_POSTGRES
from tests.test_vic_lifecycle import *  # noqa: F401,F403
from tests.test_vic_review_binding import *  # noqa: F401,F403

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
