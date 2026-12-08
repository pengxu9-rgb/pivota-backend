"""Every name in a migration 303 function body is qualified (the file's header says why: pg_restore runs the CHECKs
with an EMPTY search_path, and a session's TEMP tables come before every schema).

A FIRST LINE ONLY. It is a reader of text, and text can be written past it (a later ALTER FUNCTION ... RESET, a quoted
name, a comment between a name and its bracket, SECURITY DEFINER). What the database made of the file is asserted from
its catalogue in tests/test_seller_admission_m1_postgres.py, which is the check that decides.

This reads the file, so it runs in the SQLite suite. What it means on Postgres (an insert under an empty path, a
temp table of the same name, a real pg_dump and pg_restore) is in tests/test_seller_admission_m1_postgres.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SQL = (_REPO / "db/migrations/303_seller_admissions.sql").read_text("utf-8")
_DOWN = (_REPO / "db/migrations/down/303_seller_admissions_down.sql").read_text("utf-8")

_FUNCTIONS = {"seller_registrable_domain", "seller_registrable_domain_step", "seller_brand_key",
              "seller_brand_key_step", "seller_exclusion_for_row", "refuse_seller_admission_delete"}
# Words a body may write before '(' unqualified: SQL keywords, and the functions the pinned path finds in pg_catalog.
_KEYWORDS = {"any", "in", "coalesce", "nullif", "normalize", "substring", "from", "and", "or", "not", "select", "if"}
_BUILTINS = {"chr", "rtrim", "btrim", "lower", "upper", "strpos", "replace", "substr", "left", "split_part",
             "regexp_replace", "regexp_split_to_array", "length", "array_length", "array_to_string",
             "translate", "reverse"}
_PIN = "SET search_path = pg_catalog, public, pg_temp SET standard_conforming_strings = on SET row_security = off"
_CREATE = re.compile(r"CREATE OR REPLACE FUNCTION\s+([\w.]+)\s*\(([^)]*)\)(.*?)AS \$fn\$(.*?)\$fn\$;", re.S)


def _code(sql: str) -> str:
    """The SQL without line comments and without the insides of string literals."""
    return re.sub(r"'(?:[^']|'')*'|--[^\n]*", lambda m: "''" if m.group().startswith("'") else "", sql)


def _code_with_strings(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def body_problems(name: str, raw: str) -> list[str]:
    """What one function body names unqualified. The Postgres module runs it on the stored functions too."""
    out: list[str] = []
    body = _code(raw)
    for m in re.finditer(r'(?<![\w."])([a-z_]\w*)\s*\(', body, re.I):
        if m.group(1).lower() not in _KEYWORDS | _BUILTINS:
            out.append(f"{name}: unqualified call {m.group(1)}(")
    for m in re.finditer(r'(?<![\w"])([a-z_]\w*)\.([a-z_]\w*)\s*\(', body, re.I):
        if m.group(1).lower() not in ("public", "pg_catalog"):
            out.append(f"{name}: call into another schema {m.group(0)}")
    for m in re.finditer(r"(?<!DISTINCT )\b(?:FROM|JOIN|INTO|UPDATE|TABLE|ONLY)\s+([\w.\"]+)", body, re.I):
        if not m.group(1).startswith(("public.", "pg_catalog.")):
            out.append(f"{name}: unqualified relation {m.group(1)}")
    for m in re.finditer(r"\bCOLLATE\s+(\S+)", body, re.I):
        if not m.group(1).startswith('pg_catalog."'):
            out.append(f"{name}: unqualified collation {m.group(1)}")
    if "::" in body or re.search(r"\bCAST\b|\bEXECUTE\b|%(?:ROW)?TYPE\b", body, re.I):
        out.append(f"{name}: a cast, dynamic SQL or a row type, which this test does not read")
    return out


def _problems(sql: str) -> list[str]:
    out: list[str] = []
    found = _CREATE.findall(sql)
    if len(found) != len(re.findall(r"CREATE (?:OR REPLACE )?FUNCTION", _code(sql))):
        out.append("a CREATE FUNCTION this test cannot read")
    if {name for name, *_ in found} != {f"public.{f}" for f in _FUNCTIONS}:
        out.append(f"functions created: {sorted(name for name, *_ in found)}")
    for name, _args, options, raw in found:
        if " ".join(options.split()).count(_PIN + " ") + " ".join(options.split()).endswith(_PIN) != 1:
            out.append(f"{name}: not pinned with {_PIN}")
        out += body_problems(name, raw)
    rest = _code(_CREATE.sub("", sql))
    for f in _FUNCTIONS:
        for m in re.finditer(r"([\w.]*)\b%s\b" % f, rest):
            if m.group(1) != "public.":
                out.append(f"outside the bodies: {f} written without public.")
    return out


def test_every_name_in_a_function_body_is_qualified_and_every_function_is_pinned():
    assert _problems(_SQL) == []


def _block(sql: str, tag: str) -> str:
    return re.search(r"DO \$%s\$.*?\$%s\$;" % (tag, tag), sql, re.S).group()


def test_everything_but_the_functions_is_one_statement():
    """So a refusal cannot be walked past, and nothing is resolved on the applying session's own path."""
    from db.sql_migrations import split_statements

    kinds = [re.sub(r"\s+", " ", _code(st)).strip()[:33] for st in split_statements(_SQL)]
    assert kinds.count("DO $tables$ DECLARE session_path ") == 1
    assert all(k.startswith("CREATE OR REPLACE FUNCTION public") for k in kinds if not k.startswith("DO $tables$"))
    assert len(kinds) == len(_FUNCTIONS) + 1
    assert len(split_statements(_DOWN)) == 1


@pytest.mark.parametrize("sql", [_SQL, _DOWN], ids=["up", "down"])
def test_the_files_have_no_block_comments(sql):
    """This reader takes out line comments and literals. A block comment holding an apostrophe would make it read code
    as a literal."""
    assert "/*" not in sql and "*/" not in sql


@pytest.mark.parametrize("sql", [_SQL, _DOWN], ids=["up", "down"])
def test_no_colon_is_read_as_a_bind_parameter(sql):
    """SQLAlchemy's text() and the databases library read ":name" as a parameter, in literals and comments too."""
    assert re.findall(r"(?<![:\w\\]):[A-Za-z_]\w*(?!:)", sql) == []


def test_nothing_is_granted_or_switched_off():
    code = _code(_SQL).upper()
    assert not re.search(r"\b(GRANT|REVOKE|SECURITY DEFINER|DISABLE|RESET|OWNER TO|ALTER FUNCTION|ALTER DEFAULT)\b", code)


def test_no_pattern_has_a_backslash():
    """Under standard_conforming_strings = off a backslash in a plain literal is taken away. The pin decides; this is
    so that a body pasted elsewhere without it still means the same."""
    assert "\\" not in _code_with_strings(_SQL)


def test_the_functions_argument_and_return_types_are_written_out():
    for header in re.findall(r"CREATE OR REPLACE FUNCTION [^$]*?\bLANGUAGE", _SQL):
        types = re.findall(r"p_\w+ ([\w.]+)|RETURNS ([\w.]+)", header)
        assert types and all((a or b).startswith("pg_catalog.") for a, b in types), header


def test_the_one_block_sets_its_path_first_names_public_and_puts_the_path_back():
    block = _code(_block(_SQL, "tables"))
    raw = _block(_SQL, "tables")
    pin = "PERFORM pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true);"
    assert raw.split("BEGIN", 1)[1].lstrip().startswith(pin)
    # Read into constants before any of them is changed, and put back last, the path after everything else.
    declared = dict(re.findall(r"(session_\w+) CONSTANT pg_catalog\.text := pg_catalog\.current_setting\('(\w+)'\);", raw.split("BEGIN", 1)[0]))
    assert declared == {"session_path": "search_path", "session_timeout": "lock_timeout",
                        "session_quoting": "quote_all_identifiers"}
    back = re.findall(r"PERFORM pg_catalog\.set_config\('(\w+)', (session_\w+), true\);", raw)
    assert {v: k for k, v in back} == declared and back[-1] == ("search_path", "session_path")
    assert re.search(r"PERFORM pg_catalog\.set_config\('search_path', session_path, true\);\s*END\s*\$tables\$;$", raw)
    relations = re.findall(r"(?:CREATE TABLE IF NOT EXISTS|INSERT INTO|\bON|FROM)\s+(?!CONFLICT|UPDATE)([\w.]+)", block)
    assert relations and all(r.startswith(("public.", "pg_catalog.")) for r in relations
                              if not re.match(r"[a-z]\.", r)), relations  # "ON d.x = ..." is a join on an alias


def test_the_down_file_drops_by_qualified_name_and_only_in_execute_strings():
    drops = re.findall(r"EXECUTE 'DROP \w+ IF EXISTS ([\w.]+)(?:\(([^)]*)\))?';", _DOWN)
    assert len(drops) == len(_FUNCTIONS) + 2 and all(d.startswith("public.") for d, _ in drops)
    assert all(a == "pg_catalog.text" for _, args in drops for a in args.split(", ") if a)
    code = _code(_DOWN)  # string contents gone: no piece of the file, split on ';', is a drop or a lock
    assert "DROP" not in code and "LOCK TABLE" not in code
    locks = re.findall(r"EXECUTE 'LOCK TABLE (\S+) IN ACCESS EXCLUSIVE MODE';", _DOWN)
    assert locks == ["public.seller_admissions", "public.seller_admission_settings"]


def test_the_down_files_guards_write_out_every_name_type_and_operator():
    """The block judges a session's path, so nothing in it may follow it. (IS DISTINCT FROM and IN look up '='.)"""
    code = _code(_DOWN)
    problems = [m.group() for m in re.finditer(
        r"(?<![\w.(\[])(?!(?:EXISTS|IF|WHERE|AND|OR|ALL|coalesce|NOT)\b)[A-Za-z_]\w*\s*\((?=[^)])", code)
        if not m.group().startswith("OPERATOR")]
    problems += [m.group() for m in re.finditer(r"::(?!pg_catalog\.)\w+", code)]
    problems += re.findall(r"\bDISTINCT FROM\b|\bIN \(|\bBETWEEN\b|\bLIKE\b", code)
    problems += re.findall(r"[^\s]*\s(?:=|<>|<|>|!=|~|\|\|)\s", re.sub(r"OPERATOR\(pg_catalog\.[^)]+\)", "", code))
    problems += [m.group() for m in re.finditer(r"\bFROM\s+(?!public\.|pg_catalog\.)\w+", code)]
    assert problems == []


@pytest.mark.parametrize("good, bad, says", [
    ("CASE WHEN public.seller_brand_key_step(s.k)", "CASE WHEN seller_brand_key_step(s.k)", "unqualified call"),
    ("(SELECT public.seller_registrable_domain_step(p_value)", "(SELECT seller_registrable_domain_step(p_value)",
     "unqualified call"),
    ("JOIN public.seller_admissions a", "JOIN seller_admissions a", "unqualified relation"),
    ("JOIN public.seller_admissions a", "JOIN pg_temp.seller_admissions a", "unqualified relation"),
    ("coalesce(public.seller_brand_key(", "coalesce(other.seller_brand_key(", "another schema"),
    ('t := lower(t COLLATE pg_catalog."und-x-icu")', 't := lower(t COLLATE "und-x-icu")', "unqualified collation"),
    ("LANGUAGE sql STABLE PARALLEL SAFE\n" + _PIN + "\n", "LANGUAGE sql STABLE PARALLEL SAFE\n", "not pinned"),
    (", pg_temp SET standard", " SET standard", "not pinned"),
    (" SET standard_conforming_strings = on", "", "not pinned"),
    (" SET row_security = off", "", "not pinned"),
    ("    RETURN nullif(t, '');", "    RETURN nullif(t::citext, '');", "does not read"),
    ("    RETURN nullif(t, '');", "    RETURN unaccent(t);", "unqualified call"),
    ("FUNCTION public.seller_brand_key(p_raw", "FUNCTION seller_brand_key(p_raw", "functions created"),
    ("DISTINCT FROM public.seller_brand_key(brand_key)", "DISTINCT FROM seller_brand_key(brand_key)", "outside the"),
    ("EXECUTE FUNCTION public.refuse", "EXECUTE FUNCTION refuse", "outside the"),
])
def test_the_check_sees_each_kind_of_unqualified_name(good, bad, says):
    assert good in _SQL
    assert any(says in p for p in _problems(_SQL.replace(good, bad, 1)))


def test_the_check_reads_code_only():
    """An unqualified name in a comment, or inside a literal, is not a problem."""
    body = "    RETURN nullif(t, '');"
    assert _problems(_SQL.replace(body, "    -- FROM seller_admissions a, seller_brand_key(x)\n" + body, 1)) == []


_M307 = (_REPO / "db/migrations/307_seller_exclusion_mark.sql.disabled").read_text("utf-8")


def test_every_307_function_is_written_public_and_pinned():
    """A first line for migration 307 too: each function it makes is named public.* and carries the three settings.
    What the database made of it is asserted from its catalogue in tests/test_seller_admission_m2_postgres.py."""
    made = re.findall(r"CREATE OR REPLACE FUNCTION\s+([\w.]+)\s*\(", _M307)
    assert len(made) == 14 and all(name.startswith("public.seller_exclusion_") for name in made), made
    headers = re.findall(r"CREATE OR REPLACE FUNCTION\s+public\.\w+\s*\((?:[^()]|\([^()]*\))*\)[^$]*?AS \$fn\$", _M307)
    assert len(headers) == 14
    definers = sorted(re.findall(r"CREATE OR REPLACE FUNCTION\s+public\.(\w+)\(\) RETURNS pg_catalog\.trigger\n"
                                 r"LANGUAGE plpgsql SECURITY DEFINER\n", _M307))
    assert definers == ["seller_exclusion_enqueue_remark", "seller_exclusion_mark_offer", "seller_exclusion_mark_product",
                        "seller_exclusion_mark_seed"], definers
    assert _M307.count("SECURITY DEFINER\n") == 4
    for header in headers:
        assert _PIN in header, header.splitlines()[0]
    for statement in re.findall(r"(?m)^(?:ALTER TABLE|CREATE TABLE IF NOT EXISTS|DROP TRIGGER IF EXISTS \w+ ON|"
                                r"GRANT SELECT ON)\s+([\w.]+)", _M307):
        assert statement.startswith("public."), statement
