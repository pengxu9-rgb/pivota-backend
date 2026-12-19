"""Run the same worker-code guard and proof rules in the PostgreSQL gate."""

from tests.test_seller_proof_state import *  # noqa: F401,F403
from tests.test_seller_proof_check_postgres import pytestmark  # noqa: F401
