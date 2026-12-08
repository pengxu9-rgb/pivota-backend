"""preview_serving_decisions asks migration 310's rule only where its trigger is live.

The Postgres behaviour (the rule's answer, the trigger's) runs in tests/test_seller_exclusion_trust_guard_postgres.py;
these hold the helper's gates with a recording handle: no keys, a database that is not Postgres, no live trigger.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services import catalog_row_trust_upserter as up  # noqa: E402


class _Db:
    def __init__(self, dialect: str, *, ready=True, blocked=(), fail_on=None):
        self.url = SimpleNamespace(dialect=dialect)
        self.ready = ready
        self.blocked = list(blocked)
        self.fail_on = fail_on
        self.calls = []

    async def fetch_one(self, sql, values):
        self.calls.append(("one", sql, values))
        if self.fail_on == "ready":
            raise RuntimeError("read failed")
        return {"ready": self.ready}

    async def fetch_all(self, sql, values):
        self.calls.append(("all", sql, values))
        if self.fail_on == "keys":
            raise RuntimeError("permission denied for function seller_exclusion_trust_blocks")
        return [{"subject_key": k} for k in self.blocked if k in values["subject_keys"]]


async def test_no_keys_reads_nothing():
    db = _Db("postgresql")
    assert await up._seller_exclusion_trust_blocked_keys(db, []) == []
    assert db.calls == []


@pytest.mark.parametrize("dialect", ["sqlite", "", "mysql"])
async def test_a_database_that_is_not_postgres_reads_nothing(dialect):
    db = _Db(dialect, blocked=["k1"])
    assert await up._seller_exclusion_trust_blocked_keys(db, ["k1"]) == []
    assert db.calls == []


@pytest.mark.parametrize("handle", [
    pytest.param(object(), id="no_url"),
    pytest.param(SimpleNamespace(url=SimpleNamespace()), id="url_without_dialect"),
    pytest.param(SimpleNamespace(url=SimpleNamespace(dialect=None)), id="dialect_none"),
    pytest.param(SimpleNamespace(url="postgresql://x/y"), id="url_is_a_string"),
])
async def test_a_handle_whose_dialect_it_cannot_tell_raises_rather_than_failing_open(handle):
    with pytest.raises(TypeError, match="cannot tell the database's dialect"):
        await up._seller_exclusion_trust_blocked_keys(handle, ["k1"])


async def test_the_preview_itself_raises_on_such_a_handle(monkeypatch):
    async def fake_fetch_all(db, sql, values):
        return [{"product_key": "k1"}]

    async def nothing(*_a, **_k):
        return None

    async def no_quarantines(db):
        return []

    monkeypatch.setattr(up, "_fetch_all", fake_fetch_all)
    monkeypatch.setattr(up, "_load_active_quarantines", no_quarantines)
    monkeypatch.setattr(up, "_crawl_fresh_by_key", nothing)
    monkeypatch.setattr(up, "_joined_row_to_inputs", lambda row, q, now, crawl_fresh=None: {"subject_key": "k1"})
    monkeypatch.setattr(up, "derive_trust", lambda inputs: {"serving_decision": "public"})
    with pytest.raises(TypeError):
        await up.preview_serving_decisions(db=object(), product_keys=["k1"])


@pytest.mark.parametrize("ready", [False, None])
async def test_no_live_trigger_asks_only_the_catalog(ready):
    db = _Db("postgresql", ready=ready, blocked=["k1"])
    assert await up._seller_exclusion_trust_blocked_keys(db, ["k1"]) == []
    assert [c[0] for c in db.calls] == ["one"]
    assert db.calls[0][1] == up._SELLER_EXCLUSION_TRUST_GUARD_READY_SQL


async def test_a_live_trigger_asks_the_rule_for_exactly_the_keys_given():
    db = _Db("postgresql", blocked=["k2"])
    assert await up._seller_exclusion_trust_blocked_keys(db, ["k1", "k2"]) == ["k2"]
    assert db.calls[1] == ("all", up._SELLER_EXCLUSION_TRUST_BLOCKED_KEYS_SQL, {"subject_keys": ["k1", "k2"]})


@pytest.mark.parametrize("fail_on", ["ready", "keys"])
async def test_a_failed_read_raises_as_the_preview_does(fail_on):
    db = _Db("postgresql", blocked=["k1"], fail_on=fail_on)
    with pytest.raises(RuntimeError):
        await up._seller_exclusion_trust_blocked_keys(db, ["k1"])


def test_the_statements_name_the_migrations_objects():
    migration = open(os.path.join(os.path.dirname(__file__), "..", "db", "migrations",
                                  "310_seller_exclusion_trust_guard.sql.disabled"), encoding="utf-8").read()
    assert "'zz_catalog_row_trust_exclusion_guard'" in up._SELLER_EXCLUSION_TRUST_GUARD_READY_SQL
    assert "CREATE TRIGGER zz_catalog_row_trust_exclusion_guard" in migration
    assert "t.tgenabled IN ('O', 'A')" in up._SELLER_EXCLUSION_TRUST_GUARD_READY_SQL
    assert "t.tgenabled IN ('O', 'A')" in migration  # part 5's enabled rule, the same
    assert "public.seller_exclusion_trust_preview(CAST(:subject_keys AS text[]))" in up._SELLER_EXCLUSION_TRUST_BLOCKED_KEYS_SQL
    assert "FUNCTION public.seller_exclusion_trust_preview(p_subject_keys pg_catalog.text[])" in migration


async def test_the_preview_overrides_only_non_blocked_keys(monkeypatch):
    """The policy's verdicts, then 'blocked' for the keys the rule names; a key already blocked is not asked."""
    asked = []

    async def fake_fetch_all(db, sql, values):
        return [{"product_key": k} for k in values["product_keys"]] if sql is up._SELECT_BY_PRODUCT_KEYS_SQL else []

    async def fake_quarantines(db):
        return []

    async def fake_crawl(db, rows, now):
        return None

    verdicts = {"k1": "public", "k2": "shadow", "k3": "blocked"}

    def fake_inputs(row, quarantines, now, crawl_fresh=None):
        return {"subject_key": row["product_key"]}

    def fake_derive(inputs):
        return {"serving_decision": verdicts[inputs["subject_key"]]}

    async def fake_blocked(db, keys):
        asked.append(sorted(keys))
        return ["k2"]

    monkeypatch.setattr(up, "_fetch_all", fake_fetch_all)
    monkeypatch.setattr(up, "_load_active_quarantines", fake_quarantines)
    monkeypatch.setattr(up, "_crawl_fresh_by_key", fake_crawl)
    monkeypatch.setattr(up, "_joined_row_to_inputs", fake_inputs)
    monkeypatch.setattr(up, "derive_trust", fake_derive)
    monkeypatch.setattr(up, "_seller_exclusion_trust_blocked_keys", fake_blocked)
    out = await up.preview_serving_decisions(db=object(), product_keys=["k1", "k2", "k3"])
    assert out == {"k1": "public", "k2": "blocked", "k3": "blocked"}
    assert asked == [["k1", "k2"]]
