"""Every name in migration 304 and its writer says which schema it lives in. No database needed.

Why: a session's `pg_temp` is searched FIRST for tables and types unless the path names it, so an unqualified
`seller_admissions` in a function body reads a TEMP TABLE of that name (the gate then finds no exclusion, hold or
withdrawal), and pg_dump's restore runs with an empty search_path, where an unqualified name is not found at all. The
Postgres half (what each gate, guard and CHECK answers under those paths, and the restore itself) is
tests/test_seller_live_admission_search_path_postgres.py.

Two independent rules, each with its own mutants below: names are qualified, and every function pins its search_path.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_UP = _REPO / "db/migrations/304_seller_admissions_agent_rows.sql"
_DOWN = _REPO / "db/migrations/down/304_seller_admissions_agent_rows_down.sql"
_M303 = _REPO / "db/migrations/303_seller_admissions.sql"
_WRITER = _REPO / "services/seller_admission/agent_admission.py"

PIN = "SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off"
FUNCTIONS = {"seller_admission_agent_evidence_ok", "seller_admission_withdrawal_stays_down",
             "seller_admissions_guard_update", "seller_admissions_guard_insert", "seller_may_show_detail",
             "seller_may_show", "seller_admission_blocked_at", "seller_admission_clears_guard", "seller_admission_clock",
             "seller_admission_standing_ids", "seller_admission_refuse_agent"}
#: The only unqualified things a FROM or JOIN in these files may name: set-returning functions of pg_catalog.
_CATALOG_SOURCES = {"jsonb_array_elements", "jsonb_object_keys", "unnest"}


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _strip_literals(sql: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def _our_names(*texts: str) -> set:
    """Every table, index and function 303 and 304 create."""
    found = set()
    for text in texts:
        found |= {m.group(1) for m in re.finditer(
            r"CREATE (?:OR REPLACE )?(?:UNIQUE )?(?:TABLE|FUNCTION|INDEX)(?: IF NOT EXISTS)? (?:public\.)?([a-z_0-9]+)",
            _strip_comments(text))}
    return found


def unqualified(sql: str, names: set) -> list:
    """Every mention of one of our names, or of any table, that does not say its schema."""
    text = _strip_literals(_strip_comments(sql))
    # A trigger's own name takes no schema (it lives on its table), though ours share their functions' names.
    text = re.sub(r"\b(TRIGGER (?:IF EXISTS )?)seller_admission(?:s_guard_(?:update|insert)|_clears_guard_\w+)\b", r"\1_", text)
    out = []
    text = re.sub(r"\b(CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?)\w+", r"\1_", text)  # nor does a new index's
    for m in re.finditer(r"(?<![\w.])(%s)\b" % "|".join(sorted(names, key=len, reverse=True)), text, re.I):
        out.append(m.group(0))
    for m in re.finditer(r"\bDROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?([\w.]+)", text):
        if not m.group(1).startswith("public."):
            out.append(m.group(0))
    for m in re.finditer(r"\b(DISTINCT\s+)?(FROM|JOIN|UPDATE|INSERT\s+INTO|MERGE\s+INTO|DELETE\s+FROM|TRUNCATE|"
                         r"TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+(?:ONLY\s+)?([a-z_][\w.]*)", text, re.I):
        distinct, word, name = m.groups()
        if distinct or (word.upper() in ("UPDATE", "TRUNCATE") and name.lower() in ("on", "or")):
            continue
        if not name.startswith(("public.", "pg_catalog.", "information_schema.")) and name not in _CATALOG_SOURCES:
            out.append(f"{word} {name}")
    return out


def functions(sql: str) -> dict:
    """name -> (header, body) of every function the file creates."""
    out = {}
    for m in re.finditer(r"CREATE OR REPLACE FUNCTION (\S+?)\((.*?)AS \$fn\$(.*?)\$fn\$;", _strip_comments(sql), re.S):
        out[m.group(1)] = (m.group(2), m.group(3))
    return out


def _names() -> set:
    return _our_names(_M303.read_text("utf-8"), _UP.read_text("utf-8"))


def _writer_statements() -> dict:
    from services.seller_admission import agent_admission as aa

    return {n: v for n, v in vars(aa).items() if n.endswith("_SQL") and isinstance(v, str)}


def test_the_names_the_rule_knows_are_the_ones_the_migrations_create():
    assert FUNCTIONS | {"seller_admissions", "seller_admission_settings", "seller_exclusion_for_row",
                        "seller_registrable_domain", "seller_brand_key"} <= _names()


def test_304_creates_exactly_these_functions_each_in_public_and_pinned():
    found = functions(_UP.read_text("utf-8"))
    assert set(found) == {f"public.{n}" for n in FUNCTIONS}
    assert len(re.findall(r"CREATE\s+(?:OR REPLACE\s+)?FUNCTION", _strip_comments(_UP.read_text("utf-8")))) == len(FUNCTIONS)
    for name, (header, _body) in found.items():
        assert PIN in header, name


@pytest.mark.parametrize("name", sorted(FUNCTIONS))
def test_no_function_body_names_anything_unqualified(name):
    _header, body = functions(_UP.read_text("utf-8"))[f"public.{name}"]
    assert unqualified(body, _names()) == []


def test_every_refusal_of_304s_functions_is_a_check_violation_with_its_rules_name():
    """P1's write and lift name a table's refusal only when it is an integrity error: a plain RAISE is P0001, a fault."""
    for name, (_header, body) in functions(_UP.read_text("utf-8")).items():
        raises = re.findall(r"RAISE EXCEPTION(.*?);", re.sub(r"'(?:[^']|'')*'", lambda m: m.group(0).replace(";", ","), body), re.S)
        assert len(raises) == body.count("RAISE "), name
        for r in raises:
            assert re.search(r"USING ERRCODE = 'check_violation', CONSTRAINT = ", r), (name, r)
    assert sum(b.count("RAISE EXCEPTION") for _h, b in functions(_UP.read_text("utf-8")).values()) >= 25


def test_how_far_ahead_of_the_clock_an_agent_row_may_be_is_one_number_in_its_five_places():
    """304's gate, lapse and move to full, and the writer's row read and expiry, hold the same 5 minutes."""
    up, writer = _strip_comments(_UP.read_text("utf-8")), _WRITER.read_text("utf-8")
    found = re.findall(r"decided_at\s*(?:<=|>)\s*(\w+)\(\) \+ INTERVAL '([^']+)'", up + writer, re.I)
    # The clock itself where a function may read it; the gate is STABLE and reads its statement's time.
    assert found == [("clock_timestamp", "5 minutes")] * 2 + [("statement_timestamp", "5 minutes")] + [("clock_timestamp", "5 minutes")] * 2
    assert not re.search(r"(?:CURRENT_TIMESTAMP|\bnow\(\)) \+ INTERVAL '5", up + writer, re.I)


def test_no_rule_of_an_agent_rows_life_reads_the_transactions_start():
    """CURRENT_TIMESTAMP only where the writer's own CURRENT_TIMESTAMP is undone, or as the clears' column default."""
    up = _strip_comments(_UP.read_text("utf-8"))
    assert len(re.findall(r"CURRENT_TIMESTAMP|\bnow\(\)", up)) == 4
    for kept in ("IF NEW.decided_at IS NULL OR NEW.decided_at = CURRENT_TIMESTAMP THEN",
                 "(NEW.expires_at AT TIME ZONE 'UTC' - CURRENT_TIMESTAMP AT TIME ZONE 'UTC')",
                 "cleared_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP", "cleared_at timestamp with time zone true CURRENT_TIMESTAMP"):
        assert up.count(kept) == 1, kept


def _executed(sql: str) -> str:
    """The same text with each EXECUTE'd literal read as SQL: a name inside a literal is still a name."""
    return re.sub(r"EXECUTE '((?:[^']|'')*)'", lambda m: m.group(1).replace("''", "'"), _strip_comments(sql))


@pytest.mark.parametrize("path", [_UP, _DOWN], ids=["up", "down"])
def test_no_statement_of_the_migration_names_anything_unqualified(path):
    assert unqualified(_executed(path.read_text("utf-8")), _names()) == []


def test_the_down_file_is_one_statement_that_locks_before_it_looks_and_looks_before_it_drops():
    from db.sql_migrations import split_statements

    assert len([s for s in split_statements(_DOWN.read_text("utf-8")) if _strip_comments(s).strip(" ;\n")]) == 1
    text = _strip_comments(_DOWN.read_text("utf-8"))
    assert "current_schema" not in text
    order = [text.index(w) for w in (
        "'search_path', 'pg_catalog, public, pg_temp', true", "'lock_timeout', '5s', true", "'transaction_isolation'",
        "LOCK TABLE public.seller_admissions IN ACCESS EXCLUSIVE MODE", "origin <> ''person''", "held_at IS NOT NULL",
        "'public.seller_admission_clears_guard()'", "LOCK TABLE public.seller_admission_seller_clears IN ACCESS EXCLUSIVE MODE",
        "SELECT 1 FROM public.seller_admission_seller_clears", "DROP ")]
    assert order == sorted(order)
    # Every drop is an EXECUTE'd literal: no fragment a splitter makes is a drop that runs by itself.
    assert not re.search(r"\b(DROP|ALTER|TRUNCATE|DELETE)\b", _strip_literals(text))
    assert len(re.findall(r"EXECUTE '(?:DROP|ALTER)", text)) == 34


def test_no_body_of_304_holds_a_backslash():
    """A body's '\\.' is read under the SESSION's standard_conforming_strings when the function is first compiled."""
    for name, (_header, body) in functions(_UP.read_text("utf-8")).items():
        assert "\\" not in body, name


def test_304_replaces_no_function_of_303():
    made = lambda p: {m.group(1) for m in re.finditer(r"FUNCTION (?:public\.)?(\w+)\(", "\n".join(  # noqa: E731
        l for l in _strip_comments(p.read_text("utf-8")).splitlines() if l.startswith("CREATE")))}
    assert made(_UP) == FUNCTIONS and not (made(_UP) & made(_M303))


def test_no_statement_of_the_clear_names_anything_unqualified():
    from services.seller_admission import hold_clear

    for sql in (hold_clear._STANDING_SQL, hold_clear._CLEAR_SQL):
        assert unqualified(sql, _names()) == []


def test_the_up_file_bounds_its_wait_before_it_takes_any_lock():
    """Everything that locks a table is in the one DO block, which sets its own lock_timeout first."""
    text = _strip_comments(_UP.read_text("utf-8"))
    before, block = text[:text.index("DO $clears$")], text[text.index("DO $clears$"):]
    assert not re.search(r"\b(ALTER TABLE|CREATE TABLE|CREATE INDEX|CREATE UNIQUE INDEX|CREATE TRIGGER|LOCK TABLE)\b", before)
    order = [block.index(w) for w in ("set_config('lock_timeout', '5s', true)", "pg_advisory_xact_lock(304, 1)", "ALTER TABLE")]
    assert order == sorted(order)


def test_no_statement_of_the_writer_names_anything_unqualified():
    statements = _writer_statements()
    assert len(statements) == 15
    assert all(q in statements["_LOCK_TIMEOUT_SQL"] for q in ("pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true)",))
    for name, sql in statements.items():
        assert unqualified(sql, _names()) == [], name


# ── the rule itself: one broken line each ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("sql", [
    "SELECT 1 FROM seller_admissions a",
    "SELECT 1 FROM public.seller_admissions a JOIN seller_admission_settings s ON true",
    "SELECT 1 FROM some_other_table",
    "IF seller_exclusion_for_row(a, b, c, d) IS NOT NULL THEN",
    "v text := seller_brand_key(p)",
    "INSERT INTO seller_admissions (id) VALUES (1)",
    "INSERT INTO some_other_table (id) VALUES (1)",
    "UPDATE seller_admissions SET tier = 1",
    "ALTER TABLE seller_admissions ADD COLUMN x int",
    "ALTER TABLE IF EXISTS seller_admissions DROP COLUMN x",
    "CREATE TRIGGER t BEFORE INSERT ON seller_admissions",
    "FOR EACH ROW EXECUTE FUNCTION seller_admissions_guard_insert()",
    "DROP TRIGGER IF EXISTS seller_admissions_guard_insert ON seller_admissions",
    "SELECT 1 FROM pg_temp.seller_admissions",
    "DROP INDEX IF EXISTS ix_seller_admissions_key",
    "DROP INDEX ix_seller_admissions_key",
    "SELECT 1 FROM Seller_Admissions",
    "select 1 from some_other_table",
    "SELECT 1 FROM ONLY some_other_table",
    "MERGE INTO some_other_table t USING public.x ON true",
    "TRUNCATE some_other_table",
])
def test_the_rule_names_an_unqualified_mention(sql):
    assert unqualified(sql, _names()) != []


@pytest.mark.parametrize("sql", [
    "SELECT 1 FROM public.seller_admissions a WHERE a.x IS DISTINCT FROM b",
    "IF public.seller_exclusion_for_row(a, b, c, d) IS NOT NULL THEN",
    "-- FROM seller_admissions",
    "RAISE EXCEPTION 'seller_admissions.origin never changes'",
    "CREATE TRIGGER seller_admissions_guard_insert BEFORE INSERT ON public.seller_admissions",
    "FOR item IN SELECT value FROM jsonb_array_elements(p) LOOP",
])
def test_the_rule_passes_a_qualified_mention(sql):
    assert unqualified(sql, _names()) == []
