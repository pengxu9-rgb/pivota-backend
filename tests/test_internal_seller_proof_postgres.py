"""Run the gateway batch tests against a throwaway Postgres database."""

from tests.test_internal_seller_proof import *  # noqa: F401,F403
from tests.test_internal_seller_proof import _db, _dials, _tables  # noqa: F401
from tests.test_seller_proof_check_postgres import pytestmark  # noqa: F401
