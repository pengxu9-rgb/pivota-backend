"""Run the journal and review boundary on disposable PostgreSQL with no outbound HTTP."""
import pytest

from db.database import IS_POSTGRES
from tests.test_evonet_vic_sandbox import (  # noqa: F401
    case, isolated_db, sandbox, trial, vic_keys, visa,
    test_account_flow_through_real_transport_with_mocked_socket,
    test_cannot_swap_offline_transport_without_a_journal,
)

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="requires a disposable PostgreSQL database")
