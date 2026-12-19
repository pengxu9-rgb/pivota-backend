"""Run 337 with the same disposable PostgreSQL setup and runner as the limit fence."""
from pathlib import Path

from tests.test_vic_checkout_migration_postgres import _a_row, _run, db, pytestmark  # noqa: F401

_ROOT = Path(__file__).resolve().parents[1] / "db/migrations"
_UP = _ROOT / "337_pilot_vic_evidence.sql.disabled"
_DOWN = _ROOT / "down/337_pilot_vic_evidence_down.sql"


async def test_pilot_migration_preserves_existing_purchases_and_refuses_unsafe_rollback(db):
    old = await _a_row(db)
    for _ in range(2):
        code, output = _run(_UP, options="-c search_path=")
        assert code == 0, output
    query = "SELECT vic_evidence_required FROM a2a_rail_purchases WHERE id=:id"
    assert (await db.fetch_one(query, {"id": old}))[0] is None
    assert _run(_DOWN)[0] == 0
    assert _run(_UP)[0] == 0
    new = await _a_row(db)
    await db.execute("UPDATE a2a_rail_purchases SET vic_evidence_required=TRUE WHERE id=:id", {"id": new})
    assert _run(_DOWN)[0] != 0
    assert (await db.fetch_one(query, {"id": new}))[0] is True
    assert (await db.fetch_one(query, {"id": old}))[0] is None


async def test_pilot_migration_rejects_wrong_shape(db):
    await db.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN vic_evidence_required BOOLEAN DEFAULT TRUE")
    assert _run(_UP)[0] != 0
