"""The gateway statement copied into tests/test_seller_exclusion_trust_guard_postgres.py is the gateway's.

That module pins the copy by sha and runs migration 310's guard against it on Postgres. This one compares the copy with
a PIVOTA-Agent checkout beside this repo, at the pinned commit and at the checkout's current tree. It lives outside
the Postgres gate because it skips where there is no checkout (CI), and the gate counts a skip as a failure.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from tests.test_seller_exclusion_trust_guard_postgres import (
    GATEWAY_COMMIT,
    GATEWAY_UPSERT_SQL,
    GATEWAY_UPSERT_SQL_SHA256,
)

_REPO = Path(__file__).resolve().parents[1]


def _gateway_checkout() -> Optional[Path]:
    for root in (_REPO.parent, _REPO.parent.parent):
        candidate = root / "PIVOTA-Agent"
        if (candidate / "src" / "services" / "catalogRowTrustUpserter.js").exists():
            return candidate
    return None


def _upsert_sql_of(js: str) -> str:
    [sql] = re.findall(r"const UPSERT_SQL = `(.*?)`;", js, re.DOTALL)
    return sql


def test_the_copied_gateway_statement_is_the_gateways():
    assert GATEWAY_UPSERT_SQL_SHA256  # the pin itself is checked in the Postgres module
    checkout = _gateway_checkout()
    if checkout is None:
        pytest.skip("no PIVOTA-Agent checkout beside this repo (CI): the sha pin in the Postgres module is the check")
    shown = subprocess.run(["git", "-C", str(checkout), "show", f"{GATEWAY_COMMIT}:src/services/catalogRowTrustUpserter.js"],
                           capture_output=True, text=True)
    if shown.returncode != 0:
        pytest.skip(f"the checkout has no commit {GATEWAY_COMMIT}: fetch it to compare")
    assert _upsert_sql_of(shown.stdout) == GATEWAY_UPSERT_SQL, f"not the gateway's UPSERT_SQL at {GATEWAY_COMMIT}"
    current = (checkout / "src" / "services" / "catalogRowTrustUpserter.js").read_text("utf-8")
    assert _upsert_sql_of(current) == GATEWAY_UPSERT_SQL, (
        "the gateway checkout's UPSERT_SQL differs from the copy pinned here: re-run the Postgres module's contract "
        "against the new statement, then re-copy it and re-pin its sha and commit")
