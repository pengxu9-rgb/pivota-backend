"""Run the same admin seller proof cases against a throwaway Postgres database."""

import os
from urllib.parse import urlsplit

import pytest

from tests.test_admin_seller_proof import *  # noqa: F401,F403

_url = urlsplit(os.getenv("DATABASE_URL", ""))
pytestmark = pytest.mark.skipif(
    _url.scheme not in {"postgres", "postgresql"} or
    not any(marker in _url.path for marker in ("dialect_check", "_test", "test_")),
    reason="needs a throwaway Postgres DATABASE_URL",
)
