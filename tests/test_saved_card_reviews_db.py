"""The saved-card ledger writes once on both SQLite and PostgreSQL."""

import asyncio
import contextvars
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from databases import Database

from db import saved_card_reviews as ledger
from db.database import IS_POSTGRES
from db.sql_migrations import split_parts

_SCOPE = dict(purchase_id="pp_" + "a" * 24, agent_id="shopping_agent", owner_hash="b" * 64, session_hash="c" * 64)
_NEW = dict(**_SCOPE, rail_purchase_id="ap_" + "d" * 24, card_handle="e" * 24,
            facts_digest="f" * 64, offer_digest="1" * 64, currency="USD", total_minor=9600,
            terms_version="terms-v1", privacy_version="privacy-v2", now=100, expires_at=110)
_MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_UP = _MIGRATIONS / "321_saved_card_reviews.sql.disabled"
_DOWN = _MIGRATIONS / "down" / "321_saved_card_reviews_down.sql"


async def _apply(db, schema, path):
    (_, mode, statements), = split_parts(path.read_text(encoding="utf-8"))
    assert mode == "transaction"
    async with db.transaction():
        for sql in statements:
            await db.execute(sql.replace("public.saved_card_reviews", schema + ".saved_card_reviews"))


@pytest.fixture
async def isolated_db(tmp_path, monkeypatch):
    # Each PostgreSQL test gets its own schema, even if the suite shares a database.
    schema = "review_test_" + secrets.token_hex(8)
    if IS_POSTGRES:
        url = os.environ["DATABASE_URL"]
        if not any(marker in urlsplit(url).path for marker in ("_test", "dialect_check")):
            pytest.skip("requires a disposable Postgres test database")
        db = Database(url, server_settings={"search_path": schema})
    else:
        db = Database(f"sqlite+aiosqlite:///{tmp_path / 'reviews.sqlite'}")
    monkeypatch.setattr(ledger, "database", db)
    async with db:
        if IS_POSTGRES:
            await db.execute(f"CREATE SCHEMA {schema}")
        try:
            if IS_POSTGRES:
                await _apply(db, schema, _UP)
            await ledger.ensure_schema()
            yield db, schema
        finally:
            if IS_POSTGRES:
                await db.execute(f"DROP SCHEMA {schema} CASCADE")


async def race(*requests):
    # Model independent HTTP requests. databases 0.7 otherwise inherits the
    # fixture's Connection through a ContextVar, serializing both calls on it.
    tasks = [contextvars.Context().run(asyncio.create_task, request) for request in requests]
    return await asyncio.gather(*tasks)


def _decision(row, action="confirm", now=102):
    return dict(**_SCOPE, expected_digest=row["facts_digest"], review_id=row["review_id"], action=action, now=now)


async def test_issue_race_has_one_winner_and_cannot_replace_either_purchase_id(isolated_db):
    results = await race(ledger.issue(**_NEW), ledger.issue(**{**_NEW, "session_hash": "1" * 64}))
    row, = [r for r in results if r is not None]
    assert re.fullmatch(r"scr_[0-9a-f]{32}", row["review_id"])
    assert row["status"] == "pending" and row["issued_at"] == 100 and row["decided_at"] is None
    assert await ledger.issue(**{**_NEW, "purchase_id": "pp_" + "1" * 24}) is None
    assert await ledger.issue(**{**_NEW, "rail_purchase_id": "ap_" + "1" * 24}) is None
    assert await ledger.lookup(**{**_SCOPE, "session_hash": row["session_hash"]}) == row


async def test_wrong_owner_session_action_time_or_digest_cannot_change_review(isolated_db):
    row = await ledger.issue(**_NEW)
    for mismatch in (
        {"purchase_id": "pp_" + "1" * 24}, {"agent_id": "other_agent"},
        {"owner_hash": "1" * 64}, {"session_hash": "1" * 64},
    ):
        assert await ledger.lookup(**{**_SCOPE, **mismatch}) is None
        assert await ledger.decide(**{**_decision(row), **mismatch}) is None
    for mismatch in (
        {"review_id": "scr_" + "1" * 32}, {"expected_digest": "1" * 64},
        {"now": 99}, {"now": 110}, {"now": True}, {"action": "expire"}, {"action": "yes"},
    ):
        assert await ledger.decide(**{**_decision(row), **mismatch}) is None
    assert await ledger.lookup(**_SCOPE) == row


async def test_confirm_cancel_race_and_replay_cannot_reverse_the_winner(isolated_db):
    row = await ledger.issue(**_NEW)
    results = await race(
        ledger.decide(**_decision(row)), ledger.decide(**_decision(row, action="cancel"))
    )
    winner, = [r for r in results if r is not None]
    assert winner["status"] in ("confirmed", "cancelled")
    assert winner["decided_at"] == 102
    assert await ledger.decide(**_decision(row)) is None
    assert await ledger.decide(**_decision(row, action="cancel")) is None
    assert await ledger.issue(**_NEW) is None
    assert await ledger.lookup(**_SCOPE) == winner


@pytest.mark.parametrize(("action", "when", "status"), [
    ("confirm", 109, "confirmed"), ("cancel", 101, "cancelled"),
    ("invalidate", 102, "invalidated"), ("expire", 110, "expired"),
])
async def test_decisions_are_terminal(isolated_db, action, when, status):
    row = await ledger.issue(**_NEW)
    actual = await ledger.decide(**_decision(row, action=action, now=when))
    assert actual == {**row, "status": status, "decided_at": when}
    assert await ledger.decide(**_decision(row, action="expire", now=111)) is None
    assert await ledger.lookup(**_SCOPE) == actual


async def test_reject_display_digits_raw_identifiers_and_bad_expiry(isolated_db):
    for field, value in (
        ("currency", "GBP"), ("total_minor", True), ("total_minor", 0), ("offer_digest", "raw"),
        ("owner_hash", "email@example.invalid"), ("session_hash", "session"), ("facts_digest", "short"),
        ("card_handle", "1234"), ("card_handle", "4111111111111111"), ("terms_version", ""),
        ("privacy_version", "v 2"), ("now", True), ("expires_at", 100), ("expires_at", 2**63),
    ):
        assert await ledger.issue(**{**_NEW, field: value}) is None
    assert await ledger.lookup(**_SCOPE) is None


async def test_schema_refuses_inconsistent_decisions(isolated_db):
    db, _ = isolated_db
    row = await ledger.issue(**_NEW)
    for status, when in (("confirmed", None), ("pending", 100), ("confirmed", 110), ("expired", 109), ("paid", 101)):
        with pytest.raises(Exception, match="(?i)check constraint"):
            await db.execute("UPDATE saved_card_reviews SET status = :s, decided_at = :t", {"s": status, "t": when})
    assert await ledger.lookup(**_SCOPE) == row


@pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL migration")
async def test_postgres_up_and_down_are_reentrant_and_down_protects_recorded_evidence(isolated_db):
    db, schema = isolated_db
    for path in (_UP, _DOWN, _DOWN):
        await _apply(db, schema, path)
    # A partial table cannot protect against two different parent IDs naming one rail.
    await db.execute("CREATE TABLE saved_card_reviews (review_id TEXT PRIMARY KEY, purchase_id TEXT UNIQUE)")
    with pytest.raises(Exception, match="321 refused"):
        await _apply(db, schema, _UP)
    await db.execute("DROP TABLE saved_card_reviews")
    await _apply(db, schema, _UP)
    row = await ledger.issue(**_NEW)
    with pytest.raises(Exception, match="contains evidence"):
        await _apply(db, schema, _DOWN)
    assert await ledger.lookup(**_SCOPE) == row
