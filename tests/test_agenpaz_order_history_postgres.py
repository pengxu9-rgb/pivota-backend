"""Exercise the same history query and credentials against throwaway Postgres."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from db.database import DATABASE_URL, IS_POSTGRES
from tests.test_agenpaz_order_history import *  # noqa: F401,F403
from tests.test_agenpaz_order_history import _direct, _purchase

pytestmark = pytest.mark.skipif(
    not IS_POSTGRES or not any(m in urlsplit(DATABASE_URL).path for m in ("dialect_check", "_test", "test_")),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def test_documented_history_preflight_distinguishes_missing_from_conflicting_parents(client):
    guide = Path(__file__).resolve().parents[1] / "docs" / "agenpaz-order-history.md"
    sql = guide.read_text().split("~~~sql\n", 1)[1].split("~~~", 1)[0]
    await _purchase(order_id="vic:free", final_total_minor=0)
    await _purchase(parent=False)
    conflict = await _purchase()
    await database.execute(
        "UPDATE agent_purchases SET agent_user_ref_hash=NULL WHERE id=:id", {"id": conflict},
    )
    await _purchase(placed=None, final_total_minor=2**53)
    await _purchase(parent=False, state="paying")
    await _purchase(parent=False, agent=OTHER)

    async def counts():
        return dict(await database.fetch_one(sql, {"agent_id": AGENT}))

    before = {"eligible_rows": 4, "missing_parents": 1, "mismatched_owners": 1,
              "missing_completion_times": 1, "invalid_totals": 1}
    assert await counts() == before
    assert (await client.get(PATH, headers=_direct())).status_code == 503
    assert await counts() == before
    owner = hash_agent_user_ref(ISSUER + ":ada")
    assert await ledger.heal_a2a_parents_for_owner(AGENT, owner) == 2
    assert await counts() == {**before, "missing_parents": 0}
