"""The hosted reusable-Visa path end to end in the PostgreSQL dialect gate."""

import pytest

from db.database import IS_POSTGRES
from tests.test_evonet_vic_hosted import *  # noqa: F401,F403

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
