"""Opt-in migration 345 on the same disposable PostgreSQL fixture as migration 344."""
import pytest

from tests.test_store_applied_discount_migration_postgres import (  # noqa: F401 - throwaway evidence table
    TABLE, _IS_PG, _ROOT, _purchase, _run, db,
)

UP = _ROOT / "db/migrations/345_shopify_selected_us_url.sql.disabled"
DOWN = _ROOT / "db/migrations/down/345_shopify_selected_us_url_down.sql"
postgres = pytest.mark.skipif(not _IS_PG, reason="needs throwaway Postgres")


def test_selected_url_migration_is_manual_and_rollback_is_one_statement():
    from db.sql_migrations import list_hand_applied_migration_files, list_migration_files, split_parts

    assert str(UP) in list_hand_applied_migration_files(str(_ROOT))
    assert str(UP) not in list_migration_files(str(_ROOT))
    assert [part[:2] for part in split_parts(UP.read_text())] == [("1-us_url_proof", "transaction")]
    [part] = split_parts(DOWN.read_text())
    assert part[1] == "transaction" and len(part[2]) == 1


@postgres
async def test_additive_and_repeatable_without_backfill_or_loss_of_evidence(db):
    pid = await _purchase(db)
    for options in ("", "-c search_path="):
        code, output = _run(UP, options=options)
        assert code == 0, output
    assert await db.fetch_val(f"SELECT us_url_proof FROM {TABLE} WHERE purchase_id = :id", {"id": pid}) is None
    with pytest.raises(Exception, match="ck_a2a_shopify_us_url_proof"):
        await db.execute(f"UPDATE {TABLE} SET us_url_proof = 'unknown' WHERE purchase_id = :id", {"id": pid})
    await db.execute(f"UPDATE {TABLE} SET us_url_proof = 'explicit_variant_v1' WHERE purchase_id = :id", {"id": pid})
    code, output = _run(DOWN)
    assert code != 0 and "345 down refused" in output, output
    assert await db.fetch_val(f"SELECT us_url_proof FROM {TABLE} WHERE purchase_id = :id",
                              {"id": pid}) == "explicit_variant_v1"
    await db.execute(f"DELETE FROM {TABLE} WHERE purchase_id = :id", {"id": pid})
    for _ in range(2):
        code, output = _run(DOWN)
        assert code == 0, output


@postgres
@pytest.mark.parametrize("shape", ["text", "boolean", "text DEFAULT 'explicit_variant_v1'"])
async def test_wrong_existing_proof_column_is_refused(db, shape):
    await _purchase(db)
    await db.execute(f"ALTER TABLE {TABLE} ADD COLUMN us_url_proof {shape}")
    code, output = _run(UP)
    assert code != 0 and "345 refused" in output, output
