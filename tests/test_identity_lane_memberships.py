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
FP_D = "d" * 64
ANCHOR = "ext:test:serum-30ml"

#: The five versions a re-activation needs one of to have changed (ADR-032 Amendment 1 item 6).
VERSIONS = store.VERSION_COLUMNS
#: A changed value for each version, still well formed.
CHANGED = {"judge_version": "lj.v3", "matcher_model": "model-m-2", "sceptic_model": "model-s-2",
           "matcher_prompt_version": "p3", "sceptic_prompt_version": "p3"}
CAUSE_COLUMNS = ["reverted_reason", "reverted_fingerprint", "reverted_judge_version", "reverted_matcher_model",
                 "reverted_sceptic_model", "reverted_matcher_prompt_version", "reverted_sceptic_prompt_version"]
#: The cause's judge version, parsed (`<prefix>.v<int>`), so a rollback is never read as a change.
JUDGE_ORDER_COLUMNS = ["reverted_judge_prefix", "reverted_judge_seq"]

#: Every column the table has, in order. Keys, closed tokens, versions, a hash, a counter and times.
DECLARED_COLUMNS = [
    "id", "anchor_kind", "anchor_key", "seller_domain", "store_product_id", "store_variant_id", "market",
    "source", "found_by", "stage", "verdict", "grain", "fields_agreed", "judge_version",
    "matcher_model", "sceptic_model", "matcher_prompt_version", "sceptic_prompt_version",
    "input_fingerprint", "status", "first_verdict", "judgements", "previous_verdict", "previous_judged_at",
    "created_at", "last_judged_at", "reverted_at", "reverted_reason", "reverted_fingerprint",
    "reverted_judge_version", *JUDGE_ORDER_COLUMNS, "reverted_matcher_model", "reverted_sceptic_model",
    "reverted_matcher_prompt_version", "reverted_sceptic_prompt_version",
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
    found_by VARCHAR(16) NOT NULL CHECK (found_by IN ('door_search', 'catalog')),
    stage VARCHAR(32) NOT NULL CHECK (stage IN ('request_judge')),
    verdict VARCHAR(16) CHECK (verdict IN ('confirmed', 'likely')),
    grain VARCHAR(16) CHECK (grain IN ('variant', 'family')),
    fields_agreed VARCHAR(64) NOT NULL,
    judge_version VARCHAR(64) NOT NULL,
    matcher_model VARCHAR(64) NOT NULL,
    sceptic_model VARCHAR(64) NOT NULL,
    matcher_prompt_version VARCHAR(32) NOT NULL,
    sceptic_prompt_version VARCHAR(32) NOT NULL,
    input_fingerprint VARCHAR(64) NOT NULL CHECK (length(input_fingerprint) = 64),
    status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'reverted', 'withdrawn')),
    first_verdict VARCHAR(16) NOT NULL CHECK (first_verdict IN ('confirmed', 'likely', 'not_shown')),
    judgements INTEGER NOT NULL DEFAULT 1,
    previous_verdict VARCHAR(16) CHECK (previous_verdict IN ('confirmed', 'likely', 'not_shown')),
    previous_judged_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL,
    last_judged_at TIMESTAMP NOT NULL,
    reverted_at TIMESTAMP,
    reverted_reason VARCHAR(16) CHECK (reverted_reason IN ('veto', 'disagreed')),
    reverted_fingerprint VARCHAR(64),
    reverted_judge_version VARCHAR(64),
    reverted_judge_prefix VARCHAR(64),
    reverted_judge_seq INTEGER,
    reverted_matcher_model VARCHAR(64),
    reverted_sceptic_model VARCHAR(64),
    reverted_matcher_prompt_version VARCHAR(32),
    reverted_sceptic_prompt_version VARCHAR(32),
    CONSTRAINT ck_identity_lane_memberships_born_reverted
        CHECK ((verdict IS NOT NULL AND grain IS NOT NULL)
               OR (status = 'reverted' AND first_verdict = 'not_shown' AND judgements = 1)),
    CONSTRAINT ck_identity_lane_memberships_cause
        CHECK (status <> 'reverted'
               OR (reverted_reason IS NOT NULL AND reverted_fingerprint IS NOT NULL
                   AND reverted_judge_version IS NOT NULL AND reverted_matcher_model IS NOT NULL
                   AND reverted_sceptic_model IS NOT NULL AND reverted_matcher_prompt_version IS NOT NULL
                   AND reverted_sceptic_prompt_version IS NOT NULL)),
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
        anchor_kind="product_key", anchor_key=ANCHOR, seller_domain="seller-a.invalid",
        store_product_id="1001", store_variant_id="2001", market="US", found_by="door_search",
        verdict="confirmed", grain="variant",
        fields_agreed=("brand", "line", "size"), judge_version="lj.v2",
        matcher_model="model-m-1", sceptic_model="model-s-1",
        matcher_prompt_version="p2", sceptic_prompt_version="p2", input_fingerprint=FP_A,
    )
    return replace(base, **over)


def cand(domain: str = "seller-a.invalid", product: str = "1001", variant: str = "2001") -> dict:
    return {"seller_domain": domain, "store_product_id": product, "store_variant_id": variant}


def veto(**over) -> store.Pair:
    return pair(verdict="not_shown", grain=None, fields_agreed=(), not_shown_reason="veto", **over)


def disagreed(**over) -> store.Pair:
    return pair(verdict="not_shown", grain=None, fields_agreed=(), not_shown_reason="disagreed", **over)


def not_run(**over) -> store.Pair:
    return pair(verdict="not_shown", grain=None, fields_agreed=(), not_shown_reason="not_run", **over)


async def _row(p: store.Pair = None):
    p = p or pair()
    row = await database.fetch_one(
        f"SELECT * FROM {TABLE} WHERE anchor_kind = :k AND anchor_key = :a AND seller_domain = :d "
        "AND store_product_id = :pid AND store_variant_id = :vid AND market = :m",
        {"k": p.anchor_kind, "a": p.anchor_key, "d": p.seller_domain, "pid": p.store_product_id,
         "vid": p.store_variant_id, "m": p.market})
    return dict(row) if row is not None else None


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


async def _reverted_on(fp: str = FP_B, reason=disagreed) -> None:
    """A row kept on FP_A, then reverted with cause `fp` under the default versions."""
    assert await store.record_pair(pair()) == store.INSERTED
    assert await store.record_pair(reason(input_fingerprint=fp)) == store.REVERTED_OUTCOME


class _StatementSpy:
    """Stands in for the module's `database`: records every statement, then runs it."""

    def __init__(self) -> None:
        self.statements = []

    async def fetch_one(self, sql, values=None):
        self.statements.append(sql)
        return await database.fetch_one(sql, values)

    async def fetch_all(self, sql, values=None):
        self.statements.append(sql)
        return await database.fetch_all(sql, values)


# ── kept verdicts ────────────────────────────────────────────────────────────────────────────


async def test_a_first_confirmed_pair_is_inserted_active_with_its_decision_only(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    row = await _row()
    assert (row["status"], row["verdict"], row["grain"], row["source"], row["stage"], row["found_by"]) == (
        "active", "confirmed", "variant", "shopify_door", "request_judge", "door_search")
    assert row["fields_agreed"] == "brand,line,size"
    assert (row["judge_version"], row["matcher_model"], row["sceptic_model"]) == ("lj.v2", "model-m-1", "model-s-1")
    assert (row["matcher_prompt_version"], row["sceptic_prompt_version"]) == ("p2", "p2")
    assert (row["input_fingerprint"], row["first_verdict"], row["judgements"]) == (FP_A, "confirmed", 1)
    assert row["created_at"] is not None and row["last_judged_at"] is not None
    assert row["previous_verdict"] is None and row["previous_judged_at"] is None
    assert all(row[c] is None for c in ["reverted_at", *CAUSE_COLUMNS, *JUDGE_ORDER_COLUMNS])
    assert await _count() == 1


async def test_the_upsert_is_idempotent_on_the_pair_key_and_counts_its_judgements(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    assert await store.record_pair(pair()) == store.UPDATED
    assert await store.record_pair(pair()) == store.UPDATED
    assert await _count() == 1 and (await _row())["judgements"] == 3
    # Each part of the key makes a different row.
    for over in ({"anchor_key": "ext:test:other"}, {"anchor_kind": "partner_anchor", "anchor_key": FP_C},
                 {"seller_domain": "seller-b.invalid"}, {"store_product_id": "1002"},
                 {"store_variant_id": "2002"}, {"market": "CA"}):
        assert await store.record_pair(pair(**over)) == store.INSERTED, over
    assert await _count() == 7


async def test_a_rejudge_updates_the_decision_and_keeps_the_one_before(_lane_db):
    assert await store.record_pair(pair()) == store.INSERTED
    await _age_all("last_judged_at", 30)
    await _age_all("created_at", 30)
    before = await _row()
    assert await store.record_pair(pair(verdict="likely", grain="family", fields_agreed=("brand",),
                                        input_fingerprint=FP_B, judge_version="lj.v3",
                                        found_by="catalog")) == store.UPDATED
    after = await _row()
    assert (after["verdict"], after["grain"], after["fields_agreed"], after["input_fingerprint"],
            after["judge_version"], after["status"], after["found_by"]) == (
        "likely", "family", "brand", FP_B, "lj.v3", "active", "catalog")
    assert str(after["last_judged_at"]) > str(before["last_judged_at"])
    assert str(after["created_at"]) == str(before["created_at"]), "created_at is the first judgement's"
    assert after["previous_verdict"] == "confirmed"
    assert str(after["previous_judged_at"]) == str(before["last_judged_at"])
    assert after["first_verdict"] == "confirmed"


async def test_a_kept_write_is_one_statement_with_no_status_read(_lane_db, monkeypatch):
    spy = _StatementSpy()
    monkeypatch.setattr(store, "database", spy)
    assert await store.record_pair(pair()) == store.INSERTED
    assert await store.record_pair(pair()) == store.UPDATED
    assert spy.statements == [store._UPSERT_SQL, store._UPSERT_SQL]


# ── not shown ────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("reason", [disagreed, veto], ids=["disagreed", "veto"])
async def test_a_not_shown_judgement_reverts_an_active_row_with_its_cause_and_keeps_the_state_before(_lane_db, reason):
    assert await store.record_pair(pair()) == store.INSERTED
    before = await _row()
    assert await store.record_pair(reason(input_fingerprint=FP_B)) == store.REVERTED_OUTCOME
    row = await _row()
    assert await _count() == 1, "an undo never deletes"
    assert row["status"] == "reverted" and row["reverted_at"] is not None
    assert [row[c] for c in CAUSE_COLUMNS] == [
        reason().not_shown_reason, FP_B, "lj.v2", "model-m-1", "model-s-1", "p2", "p2"]
    # The decision columns keep the state before the revert (M7).
    assert (row["verdict"], row["grain"], row["input_fingerprint"], row["fields_agreed"]) == (
        "confirmed", "variant", FP_A, "brand,line,size")
    assert row["previous_verdict"] == "confirmed"
    assert str(row["previous_judged_at"]) == str(before["last_judged_at"])
    assert row["judgements"] == 2


async def test_a_disagreement_on_a_pair_with_no_row_writes_nothing(_lane_db):
    assert await store.record_pair(disagreed()) == store.NOT_SHOWN_NO_ROW
    assert await _count() == 0


async def test_a_veto_on_first_sight_is_kept_as_a_row_born_reverted(_lane_db):
    assert await store.record_pair(veto(input_fingerprint=FP_B)) == store.INSERTED_REVERTED
    row = await _row()
    assert (row["status"], row["verdict"], row["grain"], row["first_verdict"], row["judgements"]) == (
        "reverted", None, None, "not_shown", 1)
    assert [row[c] for c in CAUSE_COLUMNS] == ["veto", FP_B, "lj.v2", "model-m-1", "model-s-1", "p2", "p2"]
    assert await store.read_lane("product_key", ANCHOR, "US", candidates=[cand()]) == {
        "pointers": [], "blocked": [cand()]}
    # The same judgement again is blocked; a confirm with new inputs AND a new version brings it to life.
    assert await store.record_pair(pair(input_fingerprint=FP_B)) == store.BLOCKED_REVERTED
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v3")) == store.REACTIVATED
    row = await _row()
    assert (row["status"], row["verdict"], row["grain"], row["previous_verdict"]) == (
        "active", "confirmed", "variant", "not_shown")


@pytest.mark.parametrize("seed", ["none", "active", "reverted"])
async def test_not_run_writes_nothing(_lane_db, seed):
    if seed != "none":
        assert await store.record_pair(pair()) == store.INSERTED
    if seed == "reverted":
        assert await store.record_pair(disagreed(input_fingerprint=FP_B)) == store.REVERTED_OUTCOME
    before = await _row()
    assert await store.record_pair(not_run(input_fingerprint=FP_C, judge_version="lj.v9")) == store.NOT_RUN_KEPT
    assert await _row() == before


@pytest.mark.parametrize("first,second", [(disagreed, disagreed), (disagreed, veto), (veto, disagreed), (veto, veto)],
                         ids=["dd", "dv", "vd", "vv"])
async def test_a_second_not_shown_never_overwrites_the_first_cause(_lane_db, first, second):
    await _reverted_on(FP_B, reason=first)
    before = await _row()
    assert await store.record_pair(second(input_fingerprint=FP_C, judge_version="lj.v9")) == store.ALREADY_REVERTED
    assert await _row() == before


async def test_alternating_fingerprints_cannot_step_around_the_rule(_lane_db):
    """Kept on A, reverted on B. A later not_shown on C does not move the cause to C, and no fingerprint
    (A, C or a new one) brings the pair back while every version is the one that reverted it."""
    await _reverted_on(FP_B)
    assert await store.record_pair(disagreed(input_fingerprint=FP_C)) == store.ALREADY_REVERTED
    for fp in (FP_A, FP_C, FP_D):
        assert await store.record_pair(pair(input_fingerprint=fp)) == store.BLOCKED_REVERTED, fp
    assert (await _row())["reverted_fingerprint"] == FP_B


async def test_a_disagreement_that_meets_a_concurrent_first_confirm_still_reverts_it(_lane_db, monkeypatch):
    """The interleaving a race produces, made certain: the revert finds no row, a first confirm lands
    before the status read, and the revert is sent again instead of being lost as `not_shown_no_row`."""
    real = store._status
    landed = []

    async def interleaved(p):
        if not landed:
            landed.append(await store.record_pair(pair()))
        return await real(p)

    monkeypatch.setattr(store, "_status", interleaved)
    assert await store.record_pair(disagreed(input_fingerprint=FP_B)) == store.REVERTED_OUTCOME
    assert landed == [store.INSERTED]
    row = await _row()
    assert (row["status"], row["reverted_fingerprint"]) == ("reverted", FP_B)


async def test_a_not_shown_write_is_one_statement_when_it_returns_a_row(_lane_db, monkeypatch):
    await store.record_pair(pair())
    spy = _StatementSpy()
    monkeypatch.setattr(store, "database", spy)
    assert await store.record_pair(disagreed(input_fingerprint=FP_B)) == store.REVERTED_OUTCOME
    assert await store.record_pair(veto(seller_domain="seller-b.invalid")) == store.INSERTED_REVERTED
    assert spy.statements == [store._REVERT_SQL, store._VETO_SQL]


# ── the re-activation matrix (ADR-032 Amendment 1 item 6: changed cause AND changed version) ────


async def test_a_new_fingerprint_under_the_same_versions_is_blocked(_lane_db):
    await _reverted_on(FP_B)
    assert await store.record_pair(pair(input_fingerprint=FP_C)) == store.BLOCKED_REVERTED
    assert (await _row())["status"] == "reverted"


async def test_back_to_the_old_kept_fingerprint_under_the_same_versions_is_blocked(_lane_db):
    await _reverted_on(FP_B)
    assert await store.record_pair(pair(input_fingerprint=FP_A)) == store.BLOCKED_REVERTED


@pytest.mark.parametrize("version", VERSIONS)
async def test_the_same_fingerprint_with_a_changed_version_is_blocked(_lane_db, version):
    await _reverted_on(FP_B)
    assert await store.record_pair(pair(input_fingerprint=FP_B, **{version: CHANGED[version]})) == store.BLOCKED_REVERTED
    assert (await _row())["status"] == "reverted"


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_new_fingerprint_with_one_changed_version_reactivates_and_clears_the_cause(_lane_db, version):
    await _reverted_on(FP_B)
    assert await store.record_pair(pair(verdict="likely", input_fingerprint=FP_C,
                                        **{version: CHANGED[version]})) == store.REACTIVATED
    row = await _row()
    assert (row["status"], row["verdict"], row["input_fingerprint"], row[version]) == (
        "active", "likely", FP_C, CHANGED[version])
    assert all(row[c] is None for c in ["reverted_at", *CAUSE_COLUMNS, *JUDGE_ORDER_COLUMNS]), "clears the cause"
    assert row["previous_verdict"] == "not_shown"
    # Reverted again later: a fresh cause, the same rule.
    assert await store.record_pair(disagreed(input_fingerprint=FP_D, **{version: CHANGED[version]})) == store.REVERTED_OUTCOME
    assert await store.record_pair(pair(input_fingerprint=FP_A, **{version: CHANGED[version]})) == store.BLOCKED_REVERTED


# ── the judge version is ordered: a rollback is no change ─────────────────────────────────────


@pytest.mark.parametrize("version,parsed", [("lj.v2", ("lj", 2)), ("rj.v10", ("rj", 10)), ("a.b.v3", ("a.b", 3)),
                                            ("lj2", (None, None)), ("lj.v", (None, None)), ("lj.vx", (None, None)),
                                            ("", (None, None)), (None, (None, None))])
def test_judge_order_parses_prefix_and_number(version, parsed):
    assert store.judge_order(version) == parsed


async def test_the_cause_records_its_parsed_judge_version(_lane_db):
    await _reverted_on(FP_B)
    row = await _row()
    assert (row["reverted_judge_prefix"], row["reverted_judge_seq"]) == ("lj", 2)


@pytest.mark.parametrize("judge_version", ["lj.v1", "lj.v2", "rj.v9", "lj-next", "lj.v0"])
async def test_a_judge_rollback_another_prefix_or_an_unparseable_version_is_no_change(_lane_db, judge_version):
    await _reverted_on(FP_B)
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version=judge_version)) == store.BLOCKED_REVERTED
    assert (await _row())["status"] == "reverted"


async def test_a_greater_judge_version_under_the_same_prefix_is_a_change(_lane_db):
    await _reverted_on(FP_B)
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v10")) == store.REACTIVATED


async def test_an_unparseable_cause_judge_version_is_never_moved_past_by_the_judge_alone(_lane_db):
    assert await store.record_pair(pair(judge_version="legacy")) == store.INSERTED
    assert await store.record_pair(disagreed(input_fingerprint=FP_B, judge_version="legacy")) == store.REVERTED_OUTCOME
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v9")) == store.BLOCKED_REVERTED
    # A model change still counts on any change.
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v9",
                                        matcher_model="model-m-2")) == store.REACTIVATED


async def test_a_rollback_does_not_count_even_beside_an_unchanged_model(_lane_db):
    """Reverted under lj.v3; then lj.v2 with every model and prompt unchanged: blocked."""
    assert await store.record_pair(pair(judge_version="lj.v3")) == store.INSERTED
    assert await store.record_pair(disagreed(input_fingerprint=FP_B, judge_version="lj.v3")) == store.REVERTED_OUTCOME
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v2")) == store.BLOCKED_REVERTED
    assert await store.record_pair(pair(input_fingerprint=FP_C, judge_version="lj.v4")) == store.REACTIVATED


# ── revert only: a pair that may not create a row still reverts one ──────────────────────────


@pytest.mark.parametrize("reason", [veto, disagreed], ids=["veto", "disagreed"])
async def test_a_revert_only_judgement_reverts_an_existing_active_row(_lane_db, reason):
    assert await store.record_pair(pair(found_by="door_search")) == store.INSERTED
    before = await _row()
    assert await store.record_pair(reason(input_fingerprint=FP_B, found_by="catalog", revert_only=True)) == store.REVERTED_OUTCOME
    row = await _row()
    assert (row["status"], row["reverted_reason"], row["reverted_fingerprint"]) == (
        "reverted", reason().not_shown_reason, FP_B)
    assert row["found_by"] == before["found_by"] == "door_search", "a revert changes status and cause only"
    assert (row["verdict"], row["input_fingerprint"]) == (before["verdict"], before["input_fingerprint"])


@pytest.mark.parametrize("reason", [veto, disagreed], ids=["veto", "disagreed"])
async def test_a_revert_only_judgement_never_inserts(_lane_db, reason):
    assert await store.record_pair(reason(found_by="catalog", revert_only=True)) == store.NOT_SHOWN_NO_ROW
    assert await _count() == 0


async def test_a_revert_only_kept_verdict_is_refused_not_written(_lane_db):
    assert await store.record_pair(pair(found_by="catalog", revert_only=True)) == store.STORE_ERROR
    assert await _count() == 0


# ── the merchant directory (found_by = door_search) ──────────────────────────────────────────

_DIRECTORY_DOMAINS = ("held-a.invalid", "shop.held-b.invalid", "www.held-c.invalid", "held-d.invalid")


@pytest.fixture
async def _directory_db(_lane_db):
    """The two directory tables, with a few `.invalid` rows; removed afterwards."""
    from tests.schema_guard_tables import schema_guard_tables

    async def clean():
        for d in _DIRECTORY_DOMAINS:
            await database.execute("DELETE FROM tierb_cart_link_eligibility WHERE shop_domain = :d", {"d": d})
            await database.execute("DELETE FROM merchant_purchasability WHERE merchant_domain = :d", {"d": d})

    if IS_POSTGRES:
        from db.sql_migrations import split_statements

        for name in ("228_tierb_cart_link_eligibility.sql", "231_merchant_purchasability.sql"):
            for statement in split_statements((_REPO / "db/migrations" / name).read_text("utf-8")):
                await database.execute(statement)
        guard = None
    else:
        guard = schema_guard_tables(required=["tierb_cart_link_eligibility", "merchant_purchasability"])
        await guard.__aenter__()
        if not database.is_connected:
            await database.connect()
    await clean()
    await database.execute("INSERT INTO tierb_cart_link_eligibility (shop_domain, market) VALUES ('held-a.invalid', 'US')")
    await database.execute("INSERT INTO tierb_cart_link_eligibility (shop_domain, market) VALUES ('shop.held-b.invalid', 'US')")
    await database.execute("INSERT INTO merchant_purchasability (merchant_domain, market_country, vantage) "
                           "VALUES ('www.held-c.invalid', 'US', 'v')")
    await database.execute("INSERT INTO merchant_purchasability (merchant_domain, market_country, vantage) "
                           "VALUES ('held-d.invalid', 'CA', 'v')")
    try:
        yield
    finally:
        await clean()
        if guard is not None:
            await guard.__aexit__(None, None, None)


async def test_the_directory_verifies_on_the_registrable_form_in_one_statement(_directory_db, monkeypatch):
    spy = _StatementSpy()
    monkeypatch.setattr(store, "database", spy)
    asked = ["held-a.invalid", "held-b.invalid", "held-c.invalid", "held-d.invalid", "stranger.invalid",
             "a.invalid", "eld-a.invalid"]
    got = await store.verified_seller_domains(asked)
    assert got == {"held-a.invalid", "held-b.invalid", "held-c.invalid", "held-d.invalid"}
    assert spy.statements == [store._DIRECTORY_SQL], "one read for the whole call"


async def test_the_directory_answers_nothing_for_no_domains_and_fails_closed(_directory_db, monkeypatch):
    assert await store.verified_seller_domains([]) == set()
    assert await store.verified_seller_domains([f"d{i}.invalid" for i in range(store.MAX_DIRECTORY_DOMAINS + 1)]) is None
    monkeypatch.setattr(store, "_DIRECTORY_SQL", store._DIRECTORY_SQL.replace("tierb_cart_link_eligibility", "no_such_table"))
    assert await store.verified_seller_domains(["held-a.invalid"]) is None


# ── withdrawn: the SQL guards, with nothing in Python to help them ───────────────────────────


@pytest.mark.parametrize("write", ["kept", "kept_new_inputs", "disagreed", "veto"])
async def test_a_withdrawn_row_is_never_touched_by_the_intake(_lane_db, write):
    await store.record_pair(pair())
    await database.execute(f"UPDATE {TABLE} SET status = 'withdrawn'")
    before = await _row()
    p = {"kept": pair(), "kept_new_inputs": pair(input_fingerprint=FP_C, judge_version="lj.v9"),
         "disagreed": disagreed(input_fingerprint=FP_B), "veto": veto(input_fingerprint=FP_B)}[write]
    assert await store.record_pair(p) == store.WITHDRAWN_KEPT
    assert await _row() == before


@pytest.mark.parametrize("write", ["kept", "disagreed", "veto"])
async def test_the_withdrawn_guard_is_the_statements_own(_lane_db, monkeypatch, write):
    """The status read only labels: claim the withdrawn row is `active` there, and the statement's own
    WHERE must still leave the row as it is (the write then reads as a race, never as a change)."""
    await store.record_pair(pair())
    await database.execute(f"UPDATE {TABLE} SET status = 'withdrawn'")
    before = await _row()
    monkeypatch.setattr(store, "_SELECT_STATUS_SQL", store._SELECT_STATUS_SQL.replace("SELECT status", "SELECT 'active' AS status"))
    p = {"kept": pair(input_fingerprint=FP_C, judge_version="lj.v9"),
         "disagreed": disagreed(input_fingerprint=FP_B), "veto": veto(input_fingerprint=FP_B)}[write]
    assert await store.record_pair(p) == store.RACED
    assert await _row() == before


async def test_the_reverted_guard_is_the_statements_own(_lane_db, monkeypatch):
    await _reverted_on(FP_B)
    before = await _row()
    monkeypatch.setattr(store, "_SELECT_STATUS_SQL", store._SELECT_STATUS_SQL.replace("SELECT status", "SELECT 'active' AS status"))
    assert await store.record_pair(pair(input_fingerprint=FP_C)) == store.RACED
    assert await store.record_pair(veto(input_fingerprint=FP_C)) == store.RACED
    assert await store.record_pair(disagreed(input_fingerprint=FP_C)) == store.RACED
    assert await _row() == before


async def test_a_pair_the_route_would_never_send_is_refused_not_written(_lane_db):
    assert await store.record_pair(pair(verdict="maybe")) == store.STORE_ERROR
    assert await store.record_pair(pair(grain=None)) == store.STORE_ERROR
    assert await store.record_pair(pair(not_shown_reason="veto")) == store.STORE_ERROR
    assert await store.record_pair(pair(verdict="not_shown", grain=None)) == store.STORE_ERROR
    assert await store.record_pair(pair(verdict="not_shown", grain=None, not_shown_reason="later")) == store.STORE_ERROR
    assert await _count() == 0


async def test_a_missing_table_is_a_store_error_and_an_unreadable_read(_lane_db):
    await database.execute(f"DROP TABLE {TABLE}")
    assert await store.record_pair(pair()) == store.STORE_ERROR
    assert await store.record_pair(veto()) == store.STORE_ERROR
    assert await store.read_lane("product_key", ANCHOR, "US") is None
    assert await store.read_pointers("product_key", ANCHOR, "US") is None


# ── the read ─────────────────────────────────────────────────────────────────────────────────


async def test_the_read_returns_active_pointers_and_blocked_pairs_of_that_anchor_and_market_only(_lane_db):
    await store.record_pair(pair(seller_domain="seller-a.invalid"))
    await store.record_pair(pair(seller_domain="seller-b.invalid", verdict="likely", grain="family"))
    await store.record_pair(pair(seller_domain="seller-c.invalid"))
    await store.record_pair(disagreed(seller_domain="seller-c.invalid", input_fingerprint=FP_B))
    await store.record_pair(veto(seller_domain="seller-h.invalid", store_variant_id="2009"))
    await store.record_pair(pair(seller_domain="seller-d.invalid"))
    await database.execute(f"UPDATE {TABLE} SET status = 'withdrawn' WHERE seller_domain = 'seller-d.invalid'")
    await store.record_pair(pair(seller_domain="seller-e.invalid", market="CA"))
    await store.record_pair(veto(seller_domain="seller-e2.invalid", market="CA"))
    await store.record_pair(pair(seller_domain="seller-f.invalid", anchor_key="ext:test:other"))
    await store.record_pair(pair(seller_domain="seller-g.invalid", anchor_kind="partner_anchor", anchor_key=ANCHOR))
    asked = [cand("seller-c.invalid"), cand("seller-h.invalid", variant="2009"), cand("seller-a.invalid"),
             cand("seller-e2.invalid"), cand("seller-z.invalid"), cand("seller-d.invalid")]
    lane = await store.read_lane("product_key", ANCHOR, "US", candidates=asked)
    assert set(lane) == {"pointers", "blocked"}
    got = lane["pointers"]
    assert sorted(p["seller_domain"] for p in got) == ["seller-a.invalid", "seller-b.invalid"]
    for p in got:
        assert set(p) == {"seller_domain", "store_product_id", "store_variant_id", "verdict", "grain",
                          "input_fingerprint", "judged_at"}
        assert p["input_fingerprint"] == FP_A
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", p["judged_at"]), p
    [b] = [p for p in got if p["seller_domain"] == "seller-b.invalid"]
    assert (b["verdict"], b["grain"], b["store_product_id"], b["store_variant_id"]) == ("likely", "family", "1001", "2001")
    # EXACTLY the reverted candidates of this anchor and market, in the candidates' order: not the active
    # one, not the CA veto, not the unknown seller, not the withdrawn row.
    assert lane["blocked"] == [cand("seller-c.invalid"), cand("seller-h.invalid", variant="2009")]
    assert (await store.read_lane("product_key", ANCHOR, "US"))["blocked"] == [], "no candidates, nothing blocked"
    assert await store.read_pointers("product_key", ANCHOR, "US") == got


async def test_the_read_is_capped_at_eight_newest_judged_first(_lane_db):
    for i in range(10):
        await store.record_pair(pair(seller_domain=f"seller-{i}.invalid"))
        # seller-0 judged longest ago, seller-9 most recently.
        await _age_all("last_judged_at", 100 - i, "seller_domain = :d", {"d": f"seller-{i}.invalid"})
    got = await store.read_pointers("product_key", ANCHOR, "US")
    assert [p["seller_domain"] for p in got] == [f"seller-{i}.invalid" for i in range(9, 1, -1)]
    assert len(await store.read_pointers("product_key", ANCHOR, "US", limit=50)) == store.MAX_POINTERS
    assert len(await store.read_pointers("product_key", ANCHOR, "US", limit=3)) == 3
    # A re-judge moves a pointer to the front.
    await store.record_pair(pair(seller_domain="seller-0.invalid", input_fingerprint=FP_B))
    got = await store.read_pointers("product_key", ANCHOR, "US")
    assert got[0]["seller_domain"] == "seller-0.invalid"


async def test_blocked_is_the_exact_subset_of_the_candidates_with_no_cap_and_no_recency_rule(_lane_db):
    """Twelve reverted pairs, the OLDEST eight asked about: all eight come back, though eight newer
    reverted rows exist; one id off by one digit, or another variant, is not blocked."""
    for i in range(12):
        await store.record_pair(veto(seller_domain=f"seller-{i}.invalid"))
        await _age_all("last_judged_at", 100 - i, "seller_domain = :d", {"d": f"seller-{i}.invalid"})
    oldest = [cand(f"seller-{i}.invalid") for i in range(8)]
    lane = await store.read_lane("product_key", ANCHOR, "US", candidates=oldest, limit=1)
    assert lane["blocked"] == oldest and lane["pointers"] == []
    near = [cand("seller-0.invalid", product="10010"), cand("seller-0.invalid", variant="2002"),
            cand("seller-0.invalid", product="1001", variant="200"), cand("seller-00.invalid")]
    assert (await store.read_lane("product_key", ANCHOR, "US", candidates=near))["blocked"] == []


async def test_more_candidates_than_the_cap_is_an_unreadable_read(_lane_db):
    many = [cand(f"seller-{i}.invalid") for i in range(store.MAX_CANDIDATES + 1)]
    assert await store.read_lane("product_key", ANCHOR, "US", candidates=many) is None


async def test_the_pointer_read_leaves_out_catalog_found_rows_unless_asked_and_blocked_never_does(_lane_db):
    await store.record_pair(pair(seller_domain="seller-a.invalid", found_by="door_search"))
    await store.record_pair(pair(seller_domain="seller-b.invalid", found_by="catalog"))
    await store.record_pair(veto(seller_domain="seller-c.invalid", found_by="catalog"))
    asked = [cand("seller-a.invalid"), cand("seller-b.invalid"), cand("seller-c.invalid")]
    off = await store.read_lane("product_key", ANCHOR, "US", candidates=asked)
    assert [p["seller_domain"] for p in off["pointers"]] == ["seller-a.invalid"]
    assert off["blocked"] == [cand("seller-c.invalid")]
    on = await store.read_lane("product_key", ANCHOR, "US", candidates=asked, include_catalog_found=True)
    assert sorted(p["seller_domain"] for p in on["pointers"]) == ["seller-a.invalid", "seller-b.invalid"]
    assert on["blocked"] == [cand("seller-c.invalid")]


async def test_a_reactivated_pointer_is_read_again_and_a_reverted_one_is_not(_lane_db):
    await _reverted_on(FP_B)
    assert await store.read_pointers("product_key", ANCHOR, "US") == []
    await store.record_pair(pair(input_fingerprint=FP_C, sceptic_model="model-s-2"))
    lane = await store.read_lane("product_key", ANCHOR, "US", candidates=[cand()])
    assert [p["seller_domain"] for p in lane["pointers"]] == ["seller-a.invalid"] and lane["blocked"] == []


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
        return [m.group(1) for m in re.finditer(r"^\s{4}([a-z_]+) [A-Z]", body, re.M)]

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
        "DROP INDEX IF EXISTS idx_identity_lane_memberships_reverted_anchor;",
        f"DROP TABLE IF EXISTS {TABLE};",
    ]


#: The only files that may name the table in SQL: its migration pair and its store.
_ALLOWED = {
    "db/migrations/305_identity_lane_memberships.sql",
    "db/migrations/down/305_identity_lane_memberships_down.sql",
    "db/identity_lane_memberships.py",
}
#: The table named where SQL would name it (a module path like `db/identity_lane_memberships` is not a read).
_SQL_REFERENCE = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?|EXISTS)\s+"
                            r"identity_lane_memberships\b", re.I)
#: Not application code: tests (they name the table on purpose), and what is not ours to scan.
_NOT_SCANNED = {"tests", "node_modules", "_worktrees", "__pycache__"}


def _application_files():
    """Every .py, .sql, .sh and .js file of every top-level directory (bar tests and hidden ones), and
    every top-level .py and .sh file: not a fixed list, so a new package is scanned the day it appears."""
    for top in sorted(_REPO.iterdir()):
        if top.name.startswith(".") or top.name in _NOT_SCANNED:
            continue
        if top.is_file():
            if top.suffix in (".py", ".sh", ".js"):
                yield top
            continue
        for path in sorted(top.rglob("*")):
            if (path.suffix in (".py", ".sql", ".sh", ".js") and "__pycache__" not in path.parts
                    and "node_modules" not in path.parts and path.is_file()):
                yield path


def test_the_scan_covers_the_readers_it_protects():
    scanned = {p.relative_to(_REPO).as_posix() for p in _application_files()}
    for rel in ("routes/agent_shop_gateway.py", "services/product_group_autogrouper.py",
                "services/identity_resolution.py", "main.py", "db/identity_lane_memberships.py"):
        assert rel in scanned, rel
    assert not any(p.startswith("tests/") for p in scanned)


def test_no_existing_reader_names_the_table():
    """The catalog arm and the group lane (routes/agent_shop_gateway.py), the autogrouper
    (services/product_group_autogrouper.py), the identity engine and every other module: none reads
    request-judge rows. Only the store, through the internal route, does."""
    offenders = []
    for path in _application_files():
        rel = path.relative_to(_REPO).as_posix()
        if rel in _ALLOWED:
            continue
        if _SQL_REFERENCE.search(path.read_text("utf-8", errors="replace")):
            offenders.append(rel)
    assert offenders == [], offenders


def test_the_store_is_imported_only_by_the_intake_route():
    importers = []
    for path in _application_files():
        if path.suffix != ".py":
            continue
        text = path.read_text("utf-8", errors="replace")
        if re.search(r"^\s*(from db import identity_lane_memberships|import db\.identity_lane_memberships"
                     r"|from db\.identity_lane_memberships import)", text, re.M):
            importers.append(path.relative_to(_REPO).as_posix())
    assert importers == ["routes/identity_lane_intake.py"]


#: The request-judge stage as a value: a quoted literal, which is how a writer would set it. A module or
#: name that only contains the words (`services/identity_request_judge`, `identity_request_judge_router`)
#: is not a stage, and main.py mounts the judge's route by that name.
_STAGE_LITERAL = re.compile(r"""["']request_judge["']""")


def test_the_stage_literal_is_what_the_store_and_its_migration_write():
    # So the scan below is not vacuous: it matches the real producer's own spelling of the stage.
    for rel in ("db/identity_lane_memberships.py", "db/migrations/305_identity_lane_memberships.sql"):
        assert _STAGE_LITERAL.search((_REPO / rel).read_text("utf-8")), rel


def test_the_existing_membership_writers_are_not_given_a_request_judge_stage():
    """The two existing membership stores keep their own writers: nothing writes a request-judge row
    into product_group_members or identity_resolution_proposals. The stage value is named only by
    this table's migration pair and its store."""
    for path in _application_files():
        rel = path.relative_to(_REPO).as_posix()
        if rel in _ALLOWED:
            continue
        assert not _STAGE_LITERAL.search(path.read_text("utf-8", errors="replace")), rel
