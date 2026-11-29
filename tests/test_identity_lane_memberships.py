"""db/identity_lane_memberships: request-judge memberships, the write-back of live get_offers (migration 305).

The store on the process database (SQLite here; the same cases run on Postgres through
tests/test_identity_lane_memberships_postgres.py, which star-imports this module), plus the text checks
that keep every existing identity reader away from the new table and the listing's content out of it.

Every row a test ages is aged with the DATABASE's clock (a relative UPDATE), never a pinned datetime.
Fixtures name no real store, brand or person: domains are `.invalid`.
"""

from __future__ import annotations

import os
import re
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from pathlib import Path

import pytest

from db import identity_lane_memberships as store
from db.database import IS_POSTGRES, database

_REPO = Path(__file__).resolve().parents[1]
_MIGRATION = _REPO / "db/migrations/305_identity_lane_memberships.sql"
_DOWN = _REPO / "db/migrations/down/305_identity_lane_memberships_down.sql"
TABLE = store.TABLE

FP_A = "a" * 64
FP_B = "b" * 64
FP_C = "c" * 64

#: Every column the table has, in order. Keys, closed tokens, versions, a hash and times: nothing else.
DECLARED_COLUMNS = [
    "id", "anchor_kind", "anchor_key", "seller_domain", "store_product_id", "store_variant_id", "market",
    "source", "stage", "verdict", "grain", "fields_agreed", "judge_version",
    "matcher_model", "sceptic_model", "matcher_prompt_version", "sceptic_prompt_version",
    "input_fingerprint", "status", "created_at", "last_judged_at",
    "reverted_at", "reverted_fingerprint", "reverted_judge_version",
]
#: Words a column carrying listing content would be named with. None may appear in any column name.
LISTING_CONTENT_WORDS = ("title", "name", "url", "link", "image", "price", "amount", "currency",
                         "description", "text", "body", "html", "stock", "availability", "brand", "shade",
                         "size", "value", "gtin", "barcode", "sku")

#: The SQLite copy of migration 305's table, for these suites only. Nothing in the application builds one.
_CREATE_SQL_SQLITE = """
CREATE TABLE IF NOT EXISTS identity_lane_memberships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor_kind VARCHAR(16) NOT NULL CHECK (anchor_kind IN ('product_key', 'partner_anchor')),
    anchor_key VARCHAR(255) NOT NULL,
    seller_domain VARCHAR(253) NOT NULL,
    store_product_id VARCHAR(20) NOT NULL,
    store_variant_id VARCHAR(20) NOT NULL,
    market VARCHAR(2) NOT NULL,
    source VARCHAR(32) NOT NULL CHECK (source IN ('shopify_door')),
    stage VARCHAR(32) NOT NULL CHECK (stage IN ('request_judge')),
    verdict VARCHAR(16) NOT NULL CHECK (verdict IN ('confirmed', 'likely')),
    grain VARCHAR(16) NOT NULL CHECK (grain IN ('variant', 'family')),
    fields_agreed VARCHAR(64) NOT NULL,
    judge_version VARCHAR(64) NOT NULL,
    matcher_model VARCHAR(64) NOT NULL,
    sceptic_model VARCHAR(64) NOT NULL,
    matcher_prompt_version VARCHAR(32) NOT NULL,
    sceptic_prompt_version VARCHAR(32) NOT NULL,
    input_fingerprint VARCHAR(64) NOT NULL CHECK (length(input_fingerprint) = 64),
    status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'reverted', 'withdrawn')),
    created_at TIMESTAMP NOT NULL,
    last_judged_at TIMESTAMP NOT NULL,
    reverted_at TIMESTAMP,
    reverted_fingerprint VARCHAR(64),
    reverted_judge_version VARCHAR(64),
    CONSTRAINT uq_identity_lane_memberships_pair
        UNIQUE (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market)
)
"""

_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_")


def _assert_throwaway_database() -> None:
    if not IS_POSTGRES:
        return
    url = (os.getenv("DATABASE_URL") or "").strip()
    dbname = url.rsplit("/", 1)[-1].split("?")[0]
    if not any(marker in dbname for marker in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to clear {TABLE} in database {dbname!r}: throwaway databases only")


async def create_table() -> None:
    """Postgres: migration 305 itself, split the way the migration runner splits it. SQLite: the copy."""
    if IS_POSTGRES:
        from db.sql_migrations import split_statements

        for statement in split_statements(_MIGRATION.read_text("utf-8")):
            await database.execute(statement)
    else:
        await database.execute(_CREATE_SQL_SQLITE)


@pytest.fixture
async def _lane_db():
    """The membership table, empty, on the process database."""
    _assert_throwaway_database()
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await create_table()
    await database.execute(f"DELETE FROM {TABLE}")
    yield
    await create_table()
    await database.execute(f"DELETE FROM {TABLE}")
    if not was_connected and database.is_connected:
        await database.disconnect()


def pair(**over) -> store.Pair:
    base = store.Pair(
        anchor_kind="product_key", anchor_key="ext:test:serum-30ml", seller_domain="seller-a.invalid",
        store_product_id="1001", store_variant_id="2001", market="US", verdict="confirmed", grain="variant",
        fields_agreed=("brand", "line", "size"), judge_version="lj.v2",
        matcher_model="model-m-1", sceptic_model="model-s-1",
        matcher_prompt_version="p2", sceptic_prompt_version="p2", input_fingerprint=FP_A,
    )
    return replace(base, **over)


async def _row(p: store.Pair = None):
    p = p or pair()
    return await database.fetch_one(
        f"SELECT * FROM {TABLE} WHERE anchor_kind = :k AND anchor_key = :a AND seller_domain = :d "
        "AND store_product_id = :pid AND store_variant_id = :vid AND market = :m",
        {"k": p.anchor_kind, "a": p.anchor_key, "d": p.seller_domain, "pid": p.store_product_id,
         "vid": p.store_variant_id, "m": p.market})


async def _count() -> int:
    return int(await database.fetch_val(f"SELECT COUNT(*) FROM {TABLE}"))


async def _age_all(column: str, minutes: int, where: str = "1 = 1", values=None) -> None:
    """Move one timestamp `minutes` into the past, by the database's own clock."""
    assert column in {"last_judged_at", "created_at", "reverted_at"}
    if IS_POSTGRES:
        past = "CURRENT_TIMESTAMP - (CAST(:mins AS INTEGER) * INTERVAL '1 minute')"
    else:
        past = "datetime('now', '-' || CAST(:mins AS INTEGER) || ' minutes')"
    await database.execute(f"UPDATE {TABLE} SET {column} = {past} WHERE {where}", {"mins": minutes, **(values or {})})


# ── the write rules ──────────────────────────────────────────────────────────────────────────


async def test_a_first_confirmed_pair_is_inserted_active_with_its_decision_only(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    row = await _row()
    assert (row["status"], row["verdict"], row["grain"], row["source"], row["stage"]) == (
        "active", "confirmed", "variant", "shopify_door", "request_judge")
    assert row["fields_agreed"] == "brand,line,size"
    assert (row["judge_version"], row["matcher_model"], row["sceptic_model"]) == ("lj.v2", "model-m-1", "model-s-1")
    assert (row["matcher_prompt_version"], row["sceptic_prompt_version"]) == ("p2", "p2")
    assert row["input_fingerprint"] == FP_A
    assert row["created_at"] is not None and row["last_judged_at"] is not None
    assert row["reverted_at"] is None and row["reverted_fingerprint"] is None
    assert await _count() == 1


async def test_the_upsert_is_idempotent_on_the_pair_key(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    assert await store.record_pair(pair()) == store.UPDATED
    assert await store.record_pair(pair()) == store.UPDATED
    assert await _count() == 1
    # Each part of the key makes a different row.
    for over in ({"anchor_key": "ext:test:other"}, {"anchor_kind": "partner_anchor", "anchor_key": FP_C},
                 {"seller_domain": "seller-b.invalid"}, {"store_product_id": "1002"},
                 {"store_variant_id": "2002"}, {"market": "CA"}):
        assert await store.record_pair(pair(**over)) == store.INSERTED, over
    assert await _count() == 7


async def test_a_rejudge_with_a_new_fingerprint_updates_verdict_fingerprint_and_time(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    await _age_all("last_judged_at", 30)
    await _age_all("created_at", 30)
    before = await _row()
    assert await store.record_pair(pair(verdict="likely", grain="family", fields_agreed=("brand",),
                                        input_fingerprint=FP_B, judge_version="lj.v3")) == store.UPDATED
    after = await _row()
    assert (after["verdict"], after["grain"], after["fields_agreed"], after["input_fingerprint"],
            after["judge_version"], after["status"]) == ("likely", "family", "brand", FP_B, "lj.v3", "active")
    assert str(after["last_judged_at"]) > str(before["last_judged_at"])
    assert str(after["created_at"]) == str(before["created_at"]), "created_at is the first judgement's"


async def test_not_shown_on_an_active_row_reverts_it_and_keeps_the_state_before(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    assert await store.record_pair(pair(verdict="not_shown", grain=None, fields_agreed=(),
                                        input_fingerprint=FP_B)) == store.REVERTED_OUTCOME
    row = await _row()
    assert await _count() == 1, "an undo never deletes"
    assert row["status"] == "reverted" and row["reverted_at"] is not None
    assert (row["reverted_fingerprint"], row["reverted_judge_version"]) == (FP_B, "lj.v2")
    # The decision columns keep the state before the revert (M7).
    assert (row["verdict"], row["grain"], row["input_fingerprint"], row["fields_agreed"]) == (
        "confirmed", "variant", FP_A, "brand,line,size")


async def test_not_shown_with_no_row_writes_nothing(_lane_db):
    assert await store.record_pair(pair(verdict="not_shown", grain=None)) == store.NOT_SHOWN_NO_ROW
    assert await _count() == 0


async def test_a_reverted_pair_is_not_reactivated_by_the_same_inputs_and_judge(_lane_db):
    """M7 cannot-link: the same fingerprint under the same judge version leaves it reverted."""
    await store.record_pair(pair())
    await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B))
    for verdict in ("confirmed", "likely"):
        assert await store.record_pair(pair(verdict=verdict, input_fingerprint=FP_B)) == store.BLOCKED_REVERTED
    row = await _row()
    assert row["status"] == "reverted" and row["verdict"] == "confirmed" and row["input_fingerprint"] == FP_A


async def test_a_reverted_pair_is_reactivated_by_a_changed_fingerprint(_lane_db):
    await store.record_pair(pair())
    await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B))
    assert await store.record_pair(pair(verdict="likely", input_fingerprint=FP_C)) == store.REACTIVATED
    row = await _row()
    assert (row["status"], row["verdict"], row["input_fingerprint"]) == ("active", "likely", FP_C)
    # The last revert stays on the row as history.
    assert row["reverted_fingerprint"] == FP_B


async def test_a_reverted_pair_is_reactivated_by_a_changed_judge_version(_lane_db):
    await store.record_pair(pair())
    await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B))
    assert await store.record_pair(pair(input_fingerprint=FP_B, judge_version="lj.v3")) == store.REACTIVATED
    row = await _row()
    assert (row["status"], row["judge_version"], row["input_fingerprint"]) == ("active", "lj.v3", FP_B)


async def test_the_rule_compares_with_the_inputs_that_reverted_not_the_ones_kept_before(_lane_db):
    """Kept on A, reverted on B: B again is blocked; A (a change from the reverting inputs) may return."""
    await store.record_pair(pair(input_fingerprint=FP_A))
    await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B))
    assert await store.record_pair(pair(input_fingerprint=FP_B)) == store.BLOCKED_REVERTED
    assert await store.record_pair(pair(input_fingerprint=FP_A)) == store.REACTIVATED


async def test_a_second_not_shown_moves_the_cannot_link_to_its_inputs(_lane_db):
    await store.record_pair(pair())
    await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B))
    assert await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_C)) == store.REVERTED_OUTCOME
    row = await _row()
    assert row["status"] == "reverted" and row["reverted_fingerprint"] == FP_C
    assert await store.record_pair(pair(input_fingerprint=FP_C)) == store.BLOCKED_REVERTED
    assert await store.record_pair(pair(input_fingerprint=FP_B)) == store.REACTIVATED


async def test_a_withdrawn_row_is_never_touched_by_the_intake(_lane_db):
    await store.record_pair(pair())
    await database.execute(f"UPDATE {TABLE} SET status = 'withdrawn'")
    before = dict(await _row())
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v9")) == store.WITHDRAWN_KEPT
    assert await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B)) == store.WITHDRAWN_KEPT
    assert dict(await _row()) == before


async def test_a_pair_without_a_kept_verdict_or_grain_is_refused_not_written(_lane_db):
    assert await store.record_pair(pair(verdict="maybe")) == store.STORE_ERROR
    assert await store.record_pair(pair(grain=None)) == store.STORE_ERROR
    assert await _count() == 0


async def test_a_missing_table_is_a_store_error_and_an_unreadable_read(_lane_db):
    await database.execute(f"DROP TABLE {TABLE}")
    assert await store.record_pair(pair()) == store.STORE_ERROR
    assert await store.read_pointers("product_key", "ext:test:serum-30ml", "US") is None


# ── the read ─────────────────────────────────────────────────────────────────────────────────


async def test_the_read_returns_active_pointers_of_that_anchor_and_market_only(_lane_db):
    await store.record_pair(pair(seller_domain="seller-a.invalid"))
    await store.record_pair(pair(seller_domain="seller-b.invalid", verdict="likely", grain="family"))
    await store.record_pair(pair(seller_domain="seller-c.invalid"))
    await store.record_pair(pair(seller_domain="seller-c.invalid", verdict="not_shown", grain=None, input_fingerprint=FP_B))
    await store.record_pair(pair(seller_domain="seller-d.invalid"))
    await database.execute(f"UPDATE {TABLE} SET status = 'withdrawn' WHERE seller_domain = 'seller-d.invalid'")
    await store.record_pair(pair(seller_domain="seller-e.invalid", market="CA"))
    await store.record_pair(pair(seller_domain="seller-f.invalid", anchor_key="ext:test:other"))
    await store.record_pair(pair(seller_domain="seller-g.invalid", anchor_kind="partner_anchor",
                                 anchor_key="ext:test:serum-30ml"))
    got = await store.read_pointers("product_key", "ext:test:serum-30ml", "US")
    assert sorted(p["seller_domain"] for p in got) == ["seller-a.invalid", "seller-b.invalid"]
    for p in got:
        assert set(p) == {"seller_domain", "store_product_id", "store_variant_id", "verdict", "grain", "judged_at"}
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", p["judged_at"]), p
    [b] = [p for p in got if p["seller_domain"] == "seller-b.invalid"]
    assert (b["verdict"], b["grain"], b["store_product_id"], b["store_variant_id"]) == ("likely", "family", "1001", "2001")


async def test_the_read_is_capped_at_eight_newest_judged_first(_lane_db):
    for i in range(10):
        await store.record_pair(pair(seller_domain=f"seller-{i}.invalid"))
        # seller-0 judged longest ago, seller-9 most recently.
        await _age_all("last_judged_at", 100 - i, "seller_domain = :d", {"d": f"seller-{i}.invalid"})
    got = await store.read_pointers("product_key", "ext:test:serum-30ml", "US")
    assert [p["seller_domain"] for p in got] == [f"seller-{i}.invalid" for i in range(9, 1, -1)]
    assert len(await store.read_pointers("product_key", "ext:test:serum-30ml", "US", limit=50)) == store.MAX_POINTERS
    assert len(await store.read_pointers("product_key", "ext:test:serum-30ml", "US", limit=3)) == 3
    # A re-judge moves a pointer to the front.
    await store.record_pair(pair(seller_domain="seller-0.invalid", input_fingerprint=FP_B))
    got = await store.read_pointers("product_key", "ext:test:serum-30ml", "US")
    assert got[0]["seller_domain"] == "seller-0.invalid"


async def test_a_reactivated_pointer_is_read_again_and_a_reverted_one_is_not(_lane_db):
    await store.record_pair(pair())
    await store.record_pair(pair(verdict="not_shown", grain=None, input_fingerprint=FP_B))
    assert await store.read_pointers("product_key", "ext:test:serum-30ml", "US") == []
    await store.record_pair(pair(input_fingerprint=FP_C))
    assert [p["seller_domain"] for p in await store.read_pointers("product_key", "ext:test:serum-30ml", "US")] == [
        "seller-a.invalid"]


# ── no text, and no existing reader ───────────────────────────────────────────────────────────


async def test_the_table_has_the_declared_columns_and_none_for_listing_content(_lane_db):
    if IS_POSTGRES:
        rows = await database.fetch_all(
            "SELECT column_name FROM information_schema.columns WHERE table_name = :t ORDER BY ordinal_position",
            {"t": TABLE})
        names = [r["column_name"] for r in rows]
    else:
        names = [r["name"] for r in await database.fetch_all(f"PRAGMA table_info({TABLE})")]
    assert names == DECLARED_COLUMNS
    for name in names:
        for word in LISTING_CONTENT_WORDS:
            assert word not in name.split("_"), (name, word)


def test_the_migration_and_the_sqlite_copy_declare_the_same_columns():
    def columns(sql: str):
        body = sql[sql.index("(") + 1:]
        return [m.group(1) for m in re.finditer(r"^\s{4}([a-z_]+) [A-Z]", body, re.M) if m.group(1) != "constraint"]

    text = "\n".join(l for l in _MIGRATION.read_text("utf-8").splitlines() if not l.lstrip().startswith("--"))
    create = text[text.index("CREATE TABLE"):text.index("CREATE INDEX")]
    assert columns(create) == DECLARED_COLUMNS
    assert columns(_CREATE_SQL_SQLITE) == DECLARED_COLUMNS
    assert not re.search(r"\bTEXT\b", create.upper()), "no unbounded text column"
    assert "'shopify_global_catalog'" not in create, "the catalog's source can never be stored"


def test_the_pair_record_has_no_member_for_listing_content():
    names = [f.name for f in dataclass_fields(store.Pair)]
    for name in names:
        for word in LISTING_CONTENT_WORDS:
            assert word not in name.split("_"), (name, word)


def test_the_down_migration_drops_only_this_table():
    statements = [l for l in _DOWN.read_text("utf-8").splitlines() if l.strip() and not l.lstrip().startswith("--")]
    assert statements == [
        "DROP INDEX IF EXISTS idx_identity_lane_memberships_active_anchor;",
        f"DROP TABLE IF EXISTS {TABLE};",
    ]


#: The only files that may name the table: its migration pair, its store, and tests.
_ALLOWED = {
    "db/migrations/305_identity_lane_memberships.sql",
    "db/migrations/down/305_identity_lane_memberships_down.sql",
    "db/identity_lane_memberships.py",
}
#: The table named where SQL would name it (a module path like `db/identity_lane_memberships` is not a read).
_SQL_REFERENCE = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?|EXISTS)\s+"
                            r"identity_lane_memberships\b", re.I)
_SCANNED_DIRS = ("routes", "services", "db", "jobs", "scripts", "adapters", "orchestrator", "core", "models",
                 "middleware", "utils", "config")


def test_no_existing_reader_names_the_table():
    """The catalog arm and the group lane (routes/agent_shop_gateway.py), the autogrouper
    (services/product_group_autogrouper.py), the identity engine and every other module: none reads
    request-judge rows. Only the store, through the internal route, does."""
    offenders = []
    for top in _SCANNED_DIRS:
        for path in sorted((_REPO / top).rglob("*")):
            if path.suffix not in (".py", ".sql") or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(_REPO).as_posix()
            if rel in _ALLOWED:
                continue
            if _SQL_REFERENCE.search(path.read_text("utf-8", errors="replace")):
                offenders.append(rel)
    for rel in ("main.py",):
        if _SQL_REFERENCE.search((_REPO / rel).read_text("utf-8")):
            offenders.append(rel)
    assert offenders == [], offenders


def test_the_store_is_imported_only_by_the_intake_route():
    importers = []
    for top in _SCANNED_DIRS + ("tests",):
        for path in sorted((_REPO / top).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text("utf-8", errors="replace")
            if re.search(r"\bidentity_lane_memberships\b", text) and re.search(
                    r"^\s*(from db import identity_lane_memberships|import db\.identity_lane_memberships"
                    r"|from db\.identity_lane_memberships import)", text, re.M):
                importers.append(path.relative_to(_REPO).as_posix())
    assert [p for p in importers if not p.startswith("tests/")] == ["routes/identity_lane_intake.py"]


def test_the_existing_membership_writers_are_not_given_a_request_judge_stage():
    """The two existing membership stores keep their own writers: nothing writes a request-judge row
    into product_group_members or identity_resolution_proposals."""
    for path in sorted((_REPO / "services").rglob("*.py")) + sorted((_REPO / "routes").rglob("*.py")):
        text = path.read_text("utf-8", errors="replace")
        assert "request_judge" not in text or path.name == "identity_lane_intake.py", path
