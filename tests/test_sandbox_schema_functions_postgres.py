"""jobs/sandbox_schema_functions.py: a migration's functions in a CHECK, through the REAL pg_dump and the REAL apply.

    PG_BIN_DIR=/opt/homebrew/opt/postgresql@15/bin \\
    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_sandbox_copy_test \\
        .venv/bin/python -m pytest tests/test_sandbox_schema_functions_postgres.py

The migration is db/migrations/303_seller_admissions.sql where this tree has it, and always the reviewed text in
tests/fixtures/sandbox_schema (be#2980 at dbc8835af, which this list was written against).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tests.test_sandbox_schema_apply_postgres import (  # noqa: F401 (dbs: the fixture)
    BASE, DATABASE_URL, DST, DUMP_ROLE, PG_DUMP, PSQL, SOURCE_DDL, SRC, _as_apply_role, _dump, _hand_drop, _schema_of, _server_major, dbs, pytestmark,
)

from jobs import sandbox_schema_apply as A
from jobs import sandbox_schema_functions as F
from jobs.sandbox_catalog_copy import LocalDirStore

ROOT = Path(__file__).resolve().parents[1]
REVIEWED = ROOT / "tests/fixtures/sandbox_schema/303_seller_admissions.sql"
IN_TREE = ROOT / "db/migrations/303_seller_admissions.sql"
SOURCES = [REVIEWED] + ([IN_TREE] if IN_TREE.exists() else [])
TABLE = "public.seller_admissions"
OWN_DB = "pivota_schema_fn_test"


def _psql(dsn, path):
    done = subprocess.run([PSQL, dsn, "-X", "-q", "-1", "-v", "ON_ERROR_STOP=1", "-f", str(path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


async def _source_with(path):
    import asyncpg

    _psql(SRC, path)
    src = await asyncpg.connect(SRC)
    try:
        await src.execute('GRANT SELECT ON ALL TABLES IN SCHEMA public TO "%s"' % DUMP_ROLE)
        await src.execute('GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO "%s"' % DUMP_ROLE)
    finally:
        await src.close()


@pytest.fixture(scope="module")
def dump303(tmp_path_factory):
    """The real pg_dump --schema-only text of a database with 303, taken once, from a database of its own."""
    folder = tmp_path_factory.mktemp("dump303")
    (folder / "source.sql").write_text(SOURCE_DDL)
    maintenance, dsn = DATABASE_URL, "%s/%s" % (BASE, OWN_DB)

    def admin(sql):
        done = subprocess.run([PSQL, maintenance, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr

    admin('DROP DATABASE IF EXISTS "%s"' % OWN_DB)
    admin('CREATE DATABASE "%s"' % OWN_DB)
    try:
        _psql(dsn, folder / "source.sql")
        _psql(dsn, REVIEWED)
        yield _pg_dump(dsn)
    finally:
        admin('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % OWN_DB)


def _pg_dump(dsn):
    return subprocess.run([PG_DUMP, dsn, "--schema-only", "--no-owner", "--no-privileges", "--no-comments"],
                          capture_output=True, text=True, check=True).stdout


def _sub(text, old, new):
    assert text.count(old) == 1, (text.count(old), old)
    return text.replace(old, new)


def _plus(text, *statements):
    """The dump with statements added at its end, before the trailer."""
    mark = "--\n-- PostgreSQL database dump complete"
    return _sub(text, mark, "".join(s + ";\n" for s in statements) + "\n" + mark)


def _function(text, name):
    m = re.search(r"CREATE FUNCTION public\.%s\(.*?AS (\$\w*\$).*?\1;\n" % name, text, re.S)
    return m.group(0)


# ------------------------------------------------------------------ what is let through
@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.parent.name)
async def test_a_real_dump_of_303_goes_through_the_real_apply_and_the_sandbox_gets_it_exactly(dbs, tmp_path, path):
    import asyncpg

    await _source_with(path)
    done = _dump(tmp_path)
    assert done.returncode == 0, done.stderr
    dst = await _as_apply_role()
    try:
        await A.apply_schema(dst, LocalDirStore(tmp_path / "drop"))
        assert await dst.fetchval("SELECT count(*) FROM pg_constraint WHERE conrelid = $1::regclass AND NOT convalidated", TABLE) == 2
        insert = "INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) VALUES ($1, $2, '*', 'excluded')"
        await dst.execute(insert, "shop.example", "acme")
        for domain, brand in (("www.shop.example", "acme"), ("shop.example", "Acme Inc")):
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await dst.execute(insert, domain, brand)  # NOT VALID, and still checked on every new row
    finally:
        await dst.close()
    assert _schema_of(SRC) == _schema_of(DST)


async def test_none_of_the_listed_functions_runs_during_the_apply(dbs, tmp_path, dump303, monkeypatch):
    """Their bodies replaced by a NOTICE (and that text accepted): the whole real dump, the ledger and the audit
    raise none. The control is one INSERT afterwards, which raises."""
    text, listed = dump303, dict(F.FUNCTIONS)
    for name, entry in F.FUNCTIONS.items():
        body = "\nBEGIN RAISE WARNING 'LISTED RAN'; RETURN $1; END\n"
        old = _function(text, name)
        new = re.sub(r"LANGUAGE (sql|plpgsql)", "LANGUAGE plpgsql", old[:old.index("AS $")]) + "AS $x$" + body + "$x$;\n"
        text = text.replace(old, new)
        listed[name] = replace(entry, calls=(), accepted=(replace(
            entry.accepted[0], language="plpgsql", body_sha256=hashlib.sha256(body.encode()).hexdigest()),))
    monkeypatch.setattr(F, "FUNCTIONS", listed)
    dst = await _as_apply_role()
    try:
        seen = []
        dst.add_log_listener(lambda _c, m: seen.append(m.message))
        await A.apply_schema(dst, _drop(tmp_path, text, await _server_major(dst)))
        assert "LISTED RAN" not in seen
        await dst.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) "
                          "VALUES ('shop.example', 'acme', '*', 'excluded')")
        assert "LISTED RAN" in seen
    finally:
        await dst.close()


def _drop(tmp_path, text, major):
    tables = len(re.findall(r"(?m)^CREATE TABLE ", text))
    return _hand_drop(tmp_path, text, tables_live=tables, pg_dump_version="%d.1" % major)


async def _refused(tmp_path, text, match):
    dst = await _as_apply_role()
    try:
        with pytest.raises(A.SchemaRefused, match=match):
            await A.apply_schema(dst, _drop(tmp_path, text, await _server_major(dst)))
        assert await A._user_table_count(dst) == 0
    finally:
        await dst.close()


# ------------------------------------------------------------------ the parser layer
DOMAIN = "ck_seller_admissions_domain_is_registrable"
DOMAIN_CHECK = ("ALTER TABLE public.seller_admissions\n    ADD CONSTRAINT %s CHECK ((NOT (selling_domain IS DISTINCT FROM "
                "public.seller_registrable_domain(selling_domain)))) NOT VALID;" % DOMAIN)
CALL = "public.seller_registrable_domain(selling_domain)"
PLACE, EXPR = "outside its listed NOT VALID CHECK", "is not pg_catalog's"
EXPRESSION = "not its reviewed expression"
BARE, TYPE, DEF = "other than a bare column", "a column of another type", "not a reviewed definition"


def _check(check):
    return lambda t: _sub(t, DOMAIN_CHECK, check)


def _arg(arg):
    return lambda t: _sub(t, CALL, "public.seller_registrable_domain(%s)" % arg)


def _edit(name, old, new):
    def edit(text):
        was = _function(text, name)
        return _sub(text, was, _sub(was, old, new))
    return edit


def _also(*statements):
    return lambda t: _plus(t, *statements)


STEP, KEY = "seller_registrable_domain_step", "seller_brand_key"
REFUSED = {
    # another function, another body, another place (the controller's three)
    "an_unlisted_function": (lambda t: _plus(_sub(t, CALL, "public.other(selling_domain)"),
                                             "CREATE FUNCTION public.other(p text) RETURNS text LANGUAGE sql AS $$SELECT p$$"), EXPR),
    "an_unlisted_function_beside_a_listed_one": (_check(DOMAIN_CHECK.replace("NOT VALID;", "").replace(
        "CHECK ((", "CHECK ((public.other(brand_key) AND ") + " NOT VALID;"), EXPRESSION),
    "a_different_body": (_edit(KEY, "OFFSET 0) s", "OFFSET 1) s"), DEF),
    "a_different_body_in_a_callee": (_edit(STEP, "RETURN reg;", "RETURN v;"), DEF),
    "one_space_in_a_body": (_edit(KEY, "SELECT CASE", "SELECT  CASE"), DEF),
    "in_a_default": (_also("ALTER TABLE ONLY public.seller_admissions ALTER COLUMN reviewer SET DEFAULT "
                           "public.seller_brand_key('x'::text)"), PLACE),
    "in_a_default_of_another_table": (_also("CREATE TABLE public.z (a text DEFAULT public.seller_brand_key('x'::text))"), EXPR),
    "in_an_index_expression": (_also("CREATE INDEX z ON public.seller_admissions USING btree (public.seller_brand_key(brand_key))"), EXPR),
    "in_an_index_predicate": (_also("CREATE INDEX z ON public.seller_admissions USING btree (id) "
                                    "WHERE (public.seller_brand_key(brand_key) IS NULL)"), EXPR),
    # every other place
    "in_create_table": (_also("CREATE TABLE public.z (a text, CONSTRAINT c CHECK ((public.seller_brand_key(a) = a)))"), EXPR),
    "in_the_listed_create_table": (lambda t: _sub(t, "CONSTRAINT ck_seller_admissions_brand_key_nonempty CHECK ((",
                                                  "CONSTRAINT ck_seller_admissions_brand_key_nonempty CHECK (("
                                                  "public.seller_brand_key(brand_key) = ''::text) OR ("), EXPR),
    "in_a_generated_column": (_also("CREATE TABLE public.z (a text, b text GENERATED ALWAYS AS (public.seller_brand_key(a)) STORED)"), EXPR),
    "in_a_domain": (_also("CREATE DOMAIN public.z AS text CONSTRAINT c CHECK ((public.seller_brand_key(VALUE) IS NOT NULL))"), EXPR),
    "in_a_not_valid_domain_check": (_also("CREATE DOMAIN public.z AS text", "ALTER DOMAIN public.z ADD CONSTRAINT c CHECK "
                                          "((public.seller_brand_key(VALUE) IS NOT NULL)) NOT VALID"), EXPR),
    "in_a_policy": (_also("CREATE POLICY z ON public.seller_admissions USING ((public.seller_brand_key(brand_key) IS NOT NULL))"), EXPR),
    "in_statistics": (_also("CREATE STATISTICS public.z ON public.seller_brand_key(brand_key), tier FROM public.seller_admissions"), EXPR),
    "in_a_partition_key": (_also("CREATE TABLE public.z (a text) PARTITION BY LIST (public.seller_brand_key(a))"), EXPR),
    "in_a_trigger_when": (_also("CREATE TRIGGER z BEFORE INSERT ON public.seller_admissions FOR EACH ROW WHEN "
                                "((public.seller_brand_key(new.brand_key) IS NULL)) EXECUTE FUNCTION "
                                "public.refuse_seller_admission_delete()"), EXPR),
    "in_a_parameter_default": (_also("CREATE FUNCTION public.z(a text DEFAULT public.seller_brand_key('x'::text)) RETURNS text "
                                     "LANGUAGE sql AS $$SELECT a$$"), EXPR),
    # the right table and name, not the listed form
    "without_not_valid": (_check(DOMAIN_CHECK.replace(" NOT VALID", "")), "NOT VALID"),
    "validated_later": (_also("ALTER TABLE public.seller_admissions VALIDATE CONSTRAINT " + DOMAIN), "AT_ValidateConstraint"),
    "another_constraint_name": (_check(DOMAIN_CHECK.replace(DOMAIN, "ck_other")), PLACE),
    "the_other_checks_function": (_check(DOMAIN_CHECK.replace("seller_registrable_domain(", "seller_brand_key(")), PLACE),
    "a_callee_named_directly": (_check(DOMAIN_CHECK.replace("seller_registrable_domain(", STEP + "(")), PLACE),
    "another_table": (_check("CREATE TABLE public.z (selling_domain text);\n" + DOMAIN_CHECK.replace(TABLE, "public.z")), PLACE),
    "another_schema": (_check("CREATE SCHEMA o;\nCREATE TABLE o.seller_admissions (selling_domain text);\n"
                              + DOMAIN_CHECK.replace(TABLE, "o.seller_admissions")), PLACE),
    "no_inherit": (_check(DOMAIN_CHECK.replace(" NOT VALID", " NO INHERIT NOT VALID")), PLACE),
    "with_a_second_command": (_check(DOMAIN_CHECK.replace("NOT VALID;", "NOT VALID, ALTER COLUMN reviewer SET NOT NULL;")), PLACE),
    "added_twice": (_check(DOMAIN_CHECK + "\n" + DOMAIN_CHECK), "added twice"),
    "an_exclusion_constraint": (_check("ALTER TABLE public.seller_admissions ADD CONSTRAINT %s EXCLUDE USING btree "
                                       "(public.seller_registrable_domain(selling_domain) WITH =);" % DOMAIN), PLACE),
    # the reviewed expression, whole
    "or_true": (_check(DOMAIN_CHECK.replace("CHECK ((NOT (", "CHECK (((1 = 1) OR NOT (")), EXPRESSION),
    "another_text_column": (_arg("tier"), EXPRESSION),
    "a_lock_beside_it": (_check(DOMAIN_CHECK.replace("CHECK ((NOT (", "CHECK (((pg_advisory_lock(5) IS NULL) AND NOT (")), EXPRESSION),
    "not_taken_away": (_check(DOMAIN_CHECK.replace("(NOT (selling_domain IS DISTINCT", "((selling_domain IS DISTINCT")), EXPRESSION),
    "another_schemas_function": (lambda t: _sub(t, CALL, "o.seller_registrable_domain(selling_domain)"), EXPR),
    # the arguments
    "a_column_through_a_column": (_arg("(selling_domain).brand_key"), BARE),
    "a_column_named_like_a_table": (_arg("selling_domain.brand_key"), BARE),
    "a_constant": (_arg("'x'::text"), BARE), "a_bare_constant": (_arg("'x'"), BARE), "null": (_arg("NULL"), BARE),
    "a_cast_column": (_arg("selling_domain::text"), BARE), "an_expression": (_arg("lower(selling_domain)"), BARE),
    "a_concatenation": (_arg("(selling_domain || ''::text)"), BARE), "a_qualified_column": (_arg("seller_admissions.selling_domain"), BARE),
    "a_whole_row": (_arg("seller_admissions.*"), BARE), "an_unknown_column": (_arg("nope"), BARE),
    "a_named_argument": (_arg("p_value => selling_domain"), BARE), "a_variadic_argument": (_arg("VARIADIC selling_domain"), PLACE),
    "a_column_of_another_type": (_arg("evidence"), TYPE), "no_argument": (_arg(""), TYPE), "two_arguments": (_arg("tier, tier"), TYPE),
    "distinct": (_arg("DISTINCT selling_domain"), PLACE),
    "a_filter": (lambda t: _sub(t, CALL, CALL + " FILTER (WHERE true)"), PLACE),
    "over": (lambda t: _sub(t, CALL, CALL + " OVER ()"), PLACE),
    "ordered": (_arg("selling_domain ORDER BY tier"), PLACE),
    "within_group": (lambda t: _sub(t, CALL, CALL + " WITHIN GROUP (ORDER BY tier)"), PLACE),
    "a_varchar_column": (lambda t: _sub(t, "    selling_domain text NOT NULL", "    selling_domain character varying NOT NULL"), TYPE),
    "a_domain_column": (lambda t: _sub(t, "    selling_domain text NOT NULL", "    selling_domain public.text NOT NULL"), TYPE),
    "an_array_column": (lambda t: _sub(t, "    selling_domain text NOT NULL", "    selling_domain text[] NOT NULL"), TYPE),
    "a_table_that_inherits": (lambda t: re.sub(r"(CREATE TABLE public\.seller_admissions \(.*?\n\));",
                                               r"CREATE TABLE public.zp ();\n\1\nINHERITS (public.zp);", t, count=1, flags=re.S), "ordinary CREATE TABLE"),
    "a_partitioned_table": (lambda t: re.sub(r"(CREATE TABLE public\.seller_admissions \(.*?\n\));", r"\1\nPARTITION BY LIST (tier);",
                                             t, count=1, flags=re.S), "ordinary CREATE TABLE"),
    "a_table_like_another": (lambda t: _sub(t, "CREATE TABLE public.seller_admissions (",
                                            "CREATE TABLE public.zl (z text);\nCREATE TABLE public.seller_admissions (LIKE public.zl,"), "ordinary CREATE TABLE"),
    "an_unlogged_table": (lambda t: _sub(t, "CREATE TABLE public.seller_admissions (", "CREATE UNLOGGED TABLE public.seller_admissions ("),
                          "ordinary CREATE TABLE"),
    "a_typed_table": (lambda t: re.sub(r"CREATE TABLE public\.seller_admissions \(.*?\n\);", "CREATE TYPE public.zt AS (selling_domain text);\n"
                                       "CREATE TABLE public.seller_admissions OF public.zt (selling_domain WITH OPTIONS NOT NULL);", t,
                                       count=1, flags=re.S), "ordinary CREATE TABLE"),
    "a_second_create_table": (_also("CREATE TABLE public.seller_admissions (selling_domain text)"), "ordinary CREATE TABLE"),
    # the definition
    "no_search_path": (_edit(KEY, "    SET search_path TO 'pg_catalog', 'public', 'pg_temp'\n", ""), DEF),
    "another_search_path": (_edit(KEY, "'pg_catalog', 'public', 'pg_temp'", "'public', 'pg_catalog', 'pg_temp'"), DEF),
    "another_setting": (_edit(KEY, "    SET row_security TO 'off'\n", "    SET row_security TO 'off'\n    SET work_mem TO '1MB'\n"), DEF),
    "settings_in_another_order": (_edit(KEY, "    SET standard_conforming_strings TO 'on'\n    SET row_security TO 'off'\n",
                                        "    SET row_security TO 'off'\n    SET standard_conforming_strings TO 'on'\n"), DEF),
    "the_search_path_in_one_string": (_edit(KEY, "'pg_catalog', 'public', 'pg_temp'", "'pg_catalog, public, pg_temp'"), DEF),
    "the_search_path_in_two_strings": (_edit(KEY, "'pg_catalog', 'public', 'pg_temp'", "'pg_catalog, public', 'pg_temp'"), DEF),
    "another_setting_with_the_same_values": (_edit(KEY, "SET row_security TO 'off'", "SET enable_seqscan TO 'off'"), DEF),
    "a_setting_to_default": (_edit(KEY, "    SET row_security TO 'off'\n", "    SET row_security TO 'off'\n    SET work_mem TO DEFAULT\n"), DEF),
    "a_setting_to_a_number": (_edit(KEY, "    SET row_security TO 'off'\n", "    SET row_security TO 'off'\n    SET work_mem TO 64\n"), DEF),
    "volatility_twice": (_edit(KEY, "IMMUTABLE", "IMMUTABLE IMMUTABLE"), DEF),
    "strict_twice": (_edit(KEY, "STRICT", "STRICT STRICT"), DEF),
    "a_two_part_body": (_edit(KEY, "    AS $$", "    AS 'x', $$"), DEF),
    "a_body_then_a_second_part": (lambda t: _sub(t, _function(t, KEY), _function(t, KEY).rstrip(";\n") + ", 'x';\n"), DEF),
    "a_second_body_first": (_edit(KEY, "LANGUAGE sql", "LANGUAGE sql AS 'SELECT 1'"), DEF),
    "a_percent_type_argument": (_edit(KEY, "(p_raw text)", "(p_raw public.seller_admissions.brand_key%TYPE)"), DEF),
    "a_percent_type_that_reads_as_text": (_edit(KEY, "(p_raw text)", "(p_raw pg_catalog.text%TYPE)"), DEF),
    "a_length_on_the_argument": (_edit(KEY, "(p_raw text)", "(p_raw text(1))"), DEF),
    "a_percent_type_return": (_edit(KEY, "RETURNS text", "RETURNS pg_catalog.text%TYPE"), DEF),
    "an_in_mode_said": (_edit(KEY, "(p_raw text)", "(IN p_raw text)"), DEF),
    "a_setting_from_current": (_edit(KEY, "SET row_security TO 'off'", "SET row_security FROM CURRENT"), DEF),
    "stable": (_edit(KEY, "IMMUTABLE", "STABLE"), DEF), "not_strict": (_edit(KEY, " STRICT", ""), DEF),
    "called_on_null": (_edit(KEY, "STRICT", "CALLED ON NULL INPUT"), DEF),
    "parallel_unsafe": (_edit(KEY, " PARALLEL SAFE", ""), DEF), "leakproof": (_edit(KEY, "STRICT", "STRICT LEAKPROOF"), DEF),
    "cost": (_edit(KEY, "STRICT", "STRICT COST 1"), DEF), "invoker_said": (_edit(KEY, "STRICT", "STRICT SECURITY INVOKER"), DEF),
    "a_support_function": (_edit(KEY, "STRICT", "STRICT SUPPORT public.s"), DEF),
    "security_definer": (_edit(KEY, "STRICT", "STRICT SECURITY DEFINER"), "SECURITY DEFINER"),
    "another_language": (_edit(KEY, "LANGUAGE sql", "LANGUAGE plpgsql"), DEF),
    "another_return_type": (_edit(KEY, "RETURNS text", "RETURNS character varying"), DEF),
    "returns_a_set": (_edit(KEY, "RETURNS text", "RETURNS SETOF text"), DEF),
    "another_argument_name": (_edit(KEY, "(p_raw text)", "(p_other text)"), DEF),
    "another_argument_type": (_edit(KEY, "(p_raw text)", "(p_raw character varying)"), DEF),
    "an_array_argument": (_edit(KEY, "(p_raw text)", "(p_raw text[])"), DEF),
    "a_user_type_argument": (_edit(KEY, "(p_raw text)", "(p_raw public.text)"), DEF),
    "a_second_argument": (_edit(KEY, "(p_raw text)", "(p_raw text, p_b text)"), DEF),
    "a_default": (_edit(KEY, "(p_raw text)", "(p_raw text DEFAULT 'x'::text)"), DEF),
    "an_out_argument": (_edit(KEY, "(p_raw text)", "(INOUT p_raw text)"), DEF),
    "a_variadic_parameter": (_edit(KEY, "(p_raw text)", "(VARIADIC p_raw text[])"), DEF),
    "or_replace": (_edit(KEY, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"), DEF),
    "a_procedure": (_also("CREATE PROCEDURE public.seller_brand_key() LANGUAGE sql AS $$SELECT 1$$"), DEF),
    "a_sql_standard_body": (_also("CREATE FUNCTION public.seller_brand_key(p integer) RETURNS integer LANGUAGE sql RETURN 1"), DEF),
    "an_overload": (_also("CREATE FUNCTION public.seller_brand_key(p_raw character varying) RETURNS text LANGUAGE sql AS $$SELECT 'x'$$"), DEF),
    "an_unqualified_definition": (_edit(KEY, "FUNCTION public.seller_brand_key", "FUNCTION seller_brand_key"), DEF),
    "defined_twice": (lambda t: _plus(t, _function(t, KEY).rstrip(";\n")), "defined twice"),
    "a_listed_function_missing": (lambda t: _sub(t, _function(t, KEY), ""), "does not define \\(seller_brand_key\\)"),
    "a_callee_missing": (lambda t: _sub(t, _function(t, STEP), ""), "does not define \\(%s\\)" % STEP),
    # operators
    "a_qualified_operator": (lambda t: _sub(t, "NOT (selling_domain IS DISTINCT FROM " + CALL + ")",
                                            "selling_domain OPERATOR(public.=) " + CALL), EXPRESSION),
}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_everything_but_the_listed_definition_in_the_listed_place_is_refused(dump303, name):
    edit, match = REFUSED[name]
    text = edit(dump303)
    assert text != dump303
    A.validate_schema_sql(dump303)  # the dump itself is fine
    with pytest.raises(A.SchemaRefused, match=match):
        A.validate_schema_sql(text)


@pytest.mark.parametrize("name", ["without_not_valid", "an_exclusion_constraint", "no_inherit", "another_constraint_name",
                                  "with_a_second_command", "another_table"])
def test_the_position_rule_refuses_on_its_own(dump303, name):
    """Some of these another rule of the apply refuses too: the position rule does not lean on it."""
    parsed = A._parse(REFUSED[name][0](dump303), "t")
    reader = F.Reader(parsed, A._walk, A._deparse, A._pglast()[0])
    said = [r for r in (reader.refusal(node) for node, _ in parsed) if r]
    assert len(said) == 1 and PLACE in said[0]


@pytest.mark.parametrize("name", ["an_unlisted_function", "a_different_body", "a_different_body_in_a_callee", "in_a_default",
                                  "in_an_index_expression", "in_an_index_predicate", "a_constant", "without_not_valid", "an_overload"])
async def test_the_real_apply_refuses_them_too_and_leaves_the_sandbox_empty(dbs, tmp_path, dump303, name):
    edit, match = REFUSED[name]
    await _refused(tmp_path, edit(dump303), match)


@pytest.mark.parametrize("statement", [
    "CREATE VIEW public.zv AS SELECT public.seller_brand_key(brand_key) AS k FROM public.seller_admissions",
    "CREATE FUNCTION public.zf() RETURNS text LANGUAGE sql AS $$SELECT public.seller_brand_key('x')$$",
])
async def test_what_is_not_evaluated_is_still_left_alone(dbs, tmp_path, dump303, statement):
    dst = await _as_apply_role()
    try:
        await A.apply_schema(dst, _drop(tmp_path, _plus(dump303, statement), await _server_major(dst)))
    finally:
        await dst.close()


def test_a_listed_name_in_another_schema_is_not_listed(dump303):
    function = "CREATE FUNCTION o.seller_brand_key(x integer) RETURNS integer LANGUAGE sql AS $$SELECT 1$$"
    A.validate_schema_sql(_plus(dump303, "CREATE SCHEMA o", function))
    with pytest.raises(A.SchemaRefused, match=EXPR):  # and naming it is refused, as ever
        A.validate_schema_sql(_plus(dump303, "CREATE SCHEMA o", function, "CREATE TABLE o.t (a integer DEFAULT o.seller_brand_key(1))"))


# ------------------------------------------------------------------ the catalog layer, with the parser switched off
def _plan_of(text, *statements, drop=(), edit=None):
    plan = A.validate_schema_sql(text)
    kept = [s for s in plan.statements if not any(d in s for d in drop)]
    if edit:
        assert sum(edit[0] in s for s in kept) == 1
        kept = [s.replace(*edit) for s in kept]
    return replace(plan, statements=tuple(kept) + statements)


DEPENDS, IN_CATALOG = "something other than its listed CHECK depends", "not its reviewed expression in the catalog"
CATALOG = {
    "an_overload": (dict(), ["CREATE FUNCTION public.seller_brand_key(p varchar) RETURNS text LANGUAGE sql AS 'SELECT ''x'''"],
                    "not the ones the dump defines"),
    "a_procedure_of_the_name": (dict(), ["CREATE PROCEDURE public.seller_brand_key(p integer) LANGUAGE sql AS 'SELECT 1'"],
                                "not the ones the dump defines"),
    "a_body_replaced": (dict(), ["CREATE OR REPLACE FUNCTION public.seller_brand_key(p_raw text) RETURNS text LANGUAGE sql IMMUTABLE STRICT "
                                 "PARALLEL SAFE SET search_path TO 'pg_catalog', 'public', 'pg_temp' SET standard_conforming_strings TO 'on' "
                                 "SET row_security TO 'off' AS 'SELECT p_raw'"], "not its reviewed definition"),
    "security_definer": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) SECURITY DEFINER"], "not its reviewed definition"),
    "a_setting_reset": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) RESET search_path"], "not its reviewed definition"),
    "all_settings_reset": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) RESET ALL"], "not its reviewed definition"),
    "volatile": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) VOLATILE"], "not its reviewed definition"),
    "not_strict": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) CALLED ON NULL INPUT"], "not its reviewed definition"),
    "parallel_unsafe": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) PARALLEL UNSAFE"], "not its reviewed definition"),
    "an_argument_default": (dict(), ["CREATE OR REPLACE FUNCTION public.seller_registrable_domain_step(p_value text DEFAULT 'x') RETURNS text "
                                     "LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE SET search_path TO 'pg_catalog', 'public', 'pg_temp' "
                                     "SET standard_conforming_strings TO 'on' SET row_security TO 'off' AS $f$@STEP@$f$"],
                            "not its reviewed definition"),
    "a_default_names_one": (dict(), ["ALTER TABLE public.seller_admissions ALTER COLUMN reviewer SET DEFAULT public.seller_brand_key('x')"], DEPENDS),
    "an_index_names_one": (dict(), ["CREATE INDEX z ON public.seller_admissions (public.seller_brand_key(brand_key))"], DEPENDS),
    "a_policy_names_one": (dict(), ["CREATE POLICY z ON public.seller_admissions USING (public.seller_brand_key(brand_key) IS NULL)"], DEPENDS),
    "a_trigger_when_names_one": (dict(), ["CREATE TRIGGER z BEFORE INSERT ON public.seller_admissions FOR EACH ROW WHEN (public.seller_brand_key("
                                          "new.brand_key) IS NULL) EXECUTE FUNCTION public.refuse_seller_admission_delete()"], DEPENDS),
    "a_domain_names_one": (dict(), ["CREATE DOMAIN public.z AS text CHECK (public.seller_brand_key(VALUE) IS NULL)"], DEPENDS),
    "another_constraint_names_one": (dict(), ["ALTER TABLE public.seller_admissions ADD CONSTRAINT z CHECK "
                                              "(public.seller_brand_key(brand_key) IS NOT NULL) NOT VALID"], DEPENDS),
    "another_tables_constraint": (dict(), ["CREATE TABLE public.z (a text, CONSTRAINT %s CHECK (public.seller_registrable_domain(a) = a))" % DOMAIN], DEPENDS),
    "the_other_checks_function": (dict(drop=[DOMAIN]), ["ALTER TABLE public.seller_admissions ADD CONSTRAINT %s CHECK "
                                  "(public.seller_brand_key(selling_domain) IS NOT NULL) NOT VALID" % DOMAIN], DEPENDS),
    "validated": (dict(), ["ALTER TABLE public.seller_admissions VALIDATE CONSTRAINT " + DOMAIN], "not a NOT VALID one"),
    "no_inherit": (dict(drop=[DOMAIN]), ["ALTER TABLE public.seller_admissions ADD CONSTRAINT %s CHECK (public.seller_registrable_domain("
                                         "selling_domain) IS NOT NULL) NO INHERIT NOT VALID" % DOMAIN], "not a NOT VALID one"),
    "missing": (dict(drop=[DOMAIN]), [], "not in the catalog"),
    "a_child_table_inherits_it": (dict(), ["CREATE TABLE public.z () INHERITS (public.seller_admissions)"], DEPENDS),
    "a_user_operator": (dict(drop=[DOMAIN]), [
        "CREATE FUNCTION public.zeq(text, text) RETURNS boolean LANGUAGE sql IMMUTABLE AS 'SELECT true'",
        "CREATE OPERATOR public.=== (LEFTARG = text, RIGHTARG = text, FUNCTION = public.zeq)",
        "ALTER TABLE public.seller_admissions ADD CONSTRAINT %s CHECK (selling_domain OPERATOR(public.===) "
        "public.seller_registrable_domain(selling_domain)) NOT VALID" % DOMAIN], IN_CATALOG),
    # IS DISTINCT FROM prints no operator, so the text is the reviewed one: pg_depend is what shows it
    "a_user_operator_the_text_does_not_show": (dict(drop=[DOMAIN]), [
        "CREATE FUNCTION public.zeq(text, text) RETURNS boolean LANGUAGE sql IMMUTABLE AS 'SELECT true'",
        "CREATE OPERATOR public.= (LEFTARG = text, RIGHTARG = text, FUNCTION = public.zeq)",
        "SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true)",
        "ALTER TABLE public.seller_admissions ADD CONSTRAINT %s CHECK ((NOT (selling_domain IS DISTINCT FROM "
        "public.seller_registrable_domain(selling_domain)))) NOT VALID" % DOMAIN,
        "SELECT pg_catalog.set_config('search_path', '', true)"], "an operator that is not pg_catalog's"),
    "a_constant_argument": (dict(drop=[DOMAIN]), ["ALTER TABLE public.seller_admissions ADD CONSTRAINT %s CHECK (public.seller_registrable_domain("
                                                  "'x') IS NULL) NOT VALID" % DOMAIN], IN_CATALOG),
    "a_parameter_default_names_one": (dict(), ["CREATE FUNCTION public.zf(a text DEFAULT public.seller_brand_key('x')) RETURNS text LANGUAGE sql "
                                               "AS 'SELECT a'"], DEPENDS),
    "a_default_beside_a_sql_body_that_names_one": (dict(), ["CREATE FUNCTION public.zf(a text DEFAULT 'x') RETURNS text LANGUAGE sql "
                                                            "RETURN public.seller_brand_key(a)"], DEPENDS),
    "cost": (dict(), ["ALTER FUNCTION public.seller_brand_key(text) COST 1"], "not its reviewed definition"),
    "an_array_concatenation_operator": (dict(), [
        "CREATE FUNCTION public.zcat(text[], text[]) RETURNS text[] LANGUAGE sql IMMUTABLE AS 'SELECT $1'",
        "CREATE OPERATOR public.|| (LEFTARG = text[], RIGHTARG = text[], FUNCTION = public.zcat)"], "instead of pg_catalog's \\(operator \\|\\|\\)"),
    "an_implicit_cast": (dict(), [
        "CREATE TYPE public.ze AS ENUM ('a')", "CREATE FUNCTION public.zce(public.ze) RETURNS text LANGUAGE sql IMMUTABLE AS $$SELECT 'x'$$",
        "CREATE CAST (public.ze AS text) WITH FUNCTION public.zce(public.ze) AS IMPLICIT"], "instead of pg_catalog's \\(cast public.ze\\)"),
    "a_shadow_of_a_builtin": (dict(), ["CREATE FUNCTION public.array_length(text[], integer) RETURNS integer LANGUAGE sql IMMUTABLE "
                                       "AS 'SELECT 1'"], "instead of pg_catalog's \\(function array_length\\)"),
    # an owner can do this, and it writes a pg_depend row on an extension (deptype x): not the one that makes a member
    "a_shadow_that_depends_on_an_extension": (dict(), [
        "CREATE FUNCTION public.array_length(text[], integer) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT 1'",
        "ALTER FUNCTION public.array_length(text[], integer) DEPENDS ON EXTENSION plpgsql"], "instead of pg_catalog's \\(function array_length\\)"),
    "one_not_in_the_plan": (dict(plan=F.Plan()), [], "not the ones the dump defines"),
    "a_check_not_in_the_plan": (dict(checks=frozenset({("seller_admissions", DOMAIN)})), [], DEPENDS),
}


@pytest.mark.parametrize("name", sorted(CATALOG))
async def test_with_the_parser_switched_off_the_catalog_check_still_refuses(dbs, tmp_path, dump303, monkeypatch, name):
    how, statements, match = CATALOG[name]
    plan = _plan_of(dump303, *(s.replace("@STEP@", re.search(r"AS (\$\w*\$)(.*?)\1;", _function(dump303, STEP), re.S).group(2))
                               for s in statements), drop=how.get("drop", ()))
    if "plan" in how:
        plan = replace(plan, migration_functions=how["plan"])
    if "checks" in how:
        plan = replace(plan, migration_functions=replace(plan.migration_functions, checks=how["checks"]))
    monkeypatch.setattr(A, "validate_schema_sql", lambda text: plan)
    await _refused(tmp_path, dump303, match)


KEY_CHECK = "ADD CONSTRAINT ck_seller_admissions_brand_key_normal_form"
#: One field of seller_brand_key's CREATE FUNCTION changed, its CHECK left out (the server would refuse some of them there).
FIELDS = {
    "argument_name": ("(p_raw text)", "(p_other text)"), "argument_type": ("(p_raw text)", "(p_raw character varying)"),
    "argument_mode": ("(p_raw text)", "(INOUT p_raw text)"), "variadic": ("(p_raw text)", "(VARIADIC p_raw text[])"),
    "return_type": ("RETURNS text", "RETURNS character varying"), "set": ("RETURNS text", "RETURNS SETOF text"),
    "rows": ("RETURNS text", "RETURNS SETOF text ROWS 5"), "language": ("LANGUAGE sql", "LANGUAGE plpgsql"),
    "cost": (" STRICT", " STRICT COST 7"), "kind": (" STRICT", " STRICT WINDOW"),
    "setting_name": ("SET row_security TO 'off'", "SET enable_seqscan TO 'off'"),
    "settings_one_string": ("'pg_catalog', 'public', 'pg_temp'", "'pg_catalog, public, pg_temp'"),
}


@pytest.mark.parametrize("name", sorted(FIELDS))
async def test_the_catalog_reads_every_field_itself(dbs, tmp_path, dump303, monkeypatch, name):
    old, new = FIELDS[name]
    statement = _function(dump303, KEY).rstrip(";\n")
    plan = _plan_of(dump303, drop=(KEY_CHECK,))
    mine = [s for s in plan.statements if "CREATE FUNCTION public.seller_brand_key(" in s]
    assert len(mine) == 1 and mine[0].count(old) == 1 and statement.count(old) == 1
    plan = replace(plan, statements=tuple(s.replace(old, new) if s is mine[0] else s for s in plan.statements))
    monkeypatch.setattr(A, "validate_schema_sql", lambda text: plan)
    await _refused(tmp_path, dump303, "not its reviewed definition in the catalog")


O_CHECK = ("CREATE SCHEMA o; CREATE TABLE o.seller_admissions (selling_domain text); ALTER TABLE o.seller_admissions ADD CONSTRAINT %s CHECK "
           "((NOT (selling_domain IS DISTINCT FROM public.seller_registrable_domain(selling_domain)))) NOT VALID" % DOMAIN)


@pytest.mark.parametrize("statement,match", [
    ("ALTER FUNCTION public.seller_brand_key(text) LEAKPROOF", "not its reviewed definition"),
    ('ALTER FUNCTION public.seller_brand_key(text) OWNER TO "%s"' % DUMP_ROLE, "not its reviewed definition"),
    ("ALTER FUNCTION public.seller_brand_key(text) SUPPORT pg_catalog.text_starts_with_support", "not its reviewed definition"),
    (O_CHECK, DEPENDS),
    # an aggregate is a pg_proc row too, with no SQL body and no defaults; the parser refuses every CREATE AGGREGATE
    ("CREATE AGGREGATE public.za(*) (SFUNC = public.seller_brand_key, STYPE = text, INITCOND = '')", DEPENDS),
    ("CREATE SCHEMA o; CREATE FUNCTION o.upper(text) RETURNS text LANGUAGE sql AS 'SELECT $1'", r"\(function upper\)"),
    ("CREATE FUNCTION public.upper(text) RETURNS text LANGUAGE sql AS 'SELECT $1'; "
     'ALTER FUNCTION public.upper(text) OWNER TO "%s"' % DUMP_ROLE, r"\(function upper\)"),
    ("CREATE TYPE public.ze AS ENUM ('a'); CREATE CAST (public.ze AS integer) WITH INOUT AS IMPLICIT", r"\(cast public.ze\)"),
    ("SELECT 1", None),
], ids=["leakproof", "owner", "support", "another_schemas_check", "an_aggregate", "another_schemas_function", "another_owners_function", "an_io_cast",
        "the_control"])
async def test_the_catalog_layer_as_a_superuser_sees_it(dbs, dump303, statement, match):
    """What the apply role cannot even do, asked of the catalog check itself. The last one is the control."""
    import asyncpg

    _psql(SRC, REVIEWED)
    plan = A.validate_schema_sql(dump303).migration_functions
    src = await asyncpg.connect(SRC)
    try:
        await src.execute(statement)
        await src.execute("SET search_path = pg_catalog, pg_temp")
        said = await F.catalog_refusal(src, plan, timeout=60)
        assert said is None if match is None else re.search(match, said or ""), said
    finally:
        await src.close()


#: The cold review's F2: accepted by the parser, committed by 4a5992e92, and seller_brand_key then failed (array_to_string).
@pytest.mark.parametrize("statement,what", [
    ("CREATE TYPE public.array_to_string AS RANGE (subtype = text[])", "function array_to_string"),
    ("CREATE TYPE public.int4range AS RANGE (subtype = integer)", "function int4range"),
    ("CREATE TYPE public.zr AS RANGE (subtype = text, multirange_type_name = public.upper)", "function upper"),
], ids=["array_to_string", "int4range", "a_multirange"])
async def test_a_range_types_constructors_are_asked_about_too(dbs, tmp_path, dump303, statement, what):
    text = _plus(dump303, statement)
    A.validate_schema_sql(text)
    await _refused(tmp_path, text, r"instead of pg_catalog's \(.*%s\b" % what)


async def test_a_range_type_with_a_listed_name_is_refused(dbs, tmp_path, dump303):
    text = _plus(dump303, "CREATE TYPE public.seller_brand_key AS RANGE (subtype = text)")
    await _refused(tmp_path, text, "not the ones the dump defines")


HARMLESS = {
    "a_range_type": "CREATE TYPE public.zr AS RANGE (subtype = numeric)",  # makes a cast of its own
    "a_sql_body": "CREATE FUNCTION public.zf(a text) RETURNS text LANGUAGE sql RETURN public.seller_brand_key(a)",  # not evaluated
    "plain_statistics_on_the_settings": "CREATE STATISTICS public.zs ON updated_by, admission_mode FROM public.seller_admission_settings",
    "plain_statistics_on_a_ledger": "CREATE STATISTICS public.zs ON filename, checksum FROM public.startup_sql_migrations",
    "an_expression_on_an_empty_table": "CREATE STATISTICS public.zs ON lower(tier), market FROM public.seller_admissions",
    "autovacuum_on_another_table": "ALTER TABLE ONLY public.offers SET (autovacuum_enabled=false)",
    "fillfactor": "ALTER TABLE ONLY public.seller_admission_settings SET (fillfactor=70)",
}


@pytest.mark.parametrize("name", sorted(HARMLESS))
async def test_what_is_harmless_is_not_refused(dbs, tmp_path, dump303, name):
    dst = await _as_apply_role()
    try:
        await A.apply_schema(dst, _drop(tmp_path, _plus(dump303, HARMLESS[name]), await _server_major(dst)))
    finally:
        await dst.close()


async def test_an_extensions_own_functions_operators_and_casts_are_the_admins(dbs, tmp_path, dump303):
    """citext brings all three, with pg_catalog's names (replace, split_part, =); pg_trgm operators."""
    import asyncpg

    admin = await asyncpg.connect(DST)
    try:
        for name in ("citext", "pg_trgm"):
            await admin.execute("CREATE EXTENSION %s WITH SCHEMA public" % name)
        for what in ("pg_proc", "pg_operator", "pg_cast"):
            assert await admin.fetchval("SELECT count(*) FROM pg_depend d JOIN pg_extension e ON e.oid = d.refobjid WHERE e.extname = "
                                        "'citext' AND d.deptype = 'e' AND d.classid = $1::text::regclass", what) > 0
    finally:
        await admin.close()
    dst = await _as_apply_role()
    try:
        await A.apply_schema(dst, _drop(tmp_path, dump303, await _server_major(dst)))
    finally:
        await dst.close()


#: The cold review's F3: accepted by the parser; autovacuum then evaluated it on the row, after the commit.
STATISTICS = "a statistics object with an expression|ANALYZE would evaluate"
OPTIONS = "autovacuum settings of its own"
PARENT = "a parent or a child table"
ANALYZED = {
    "settings_nextval": ("CREATE STATISTICS public.zs ON (nextval('public.seller_admissions_id_seq'::regclass)) FROM "
                         "public.seller_admission_settings", STATISTICS),
    "settings_notify": ("CREATE STATISTICS public.zs ON (pg_notify('c'::text, admission_mode) IS NULL) FROM "
                        "public.seller_admission_settings", STATISTICS),
    "settings_mixed": ("CREATE STATISTICS public.zs ON lower(admission_mode), updated_by FROM public.seller_admission_settings", STATISTICS),
    "settings_autovacuum": ("ALTER TABLE ONLY public.seller_admission_settings SET (autovacuum_analyze_threshold=0)", OPTIONS),
    "settings_toast_autovacuum": ("ALTER TABLE ONLY public.seller_admission_settings SET (toast.autovacuum_enabled=false)", OPTIONS),
    "ledger_nextval": ("CREATE STATISTICS public.zs ON (nextval('public.offer_audit_id_seq'::regclass)) FROM "
                       "public.startup_sql_migrations", STATISTICS),
    "other_ledger_mixed": ("CREATE STATISTICS public.zs ON lower(id), applied_at FROM public.schema_migrations", STATISTICS),
    "ledger_under_a_parent": ("CREATE TABLE public.zp (id text NOT NULL);\nCREATE STATISTICS public.zs ON (nextval("
                              "'public.offer_audit_id_seq'::regclass)) FROM public.zp;\nALTER TABLE ONLY public.schema_migrations INHERIT public.zp", PARENT),
    "ledger_with_a_child": ("CREATE TABLE public.zc () INHERITS (public.startup_sql_migrations)", PARENT),
    "ledger_autovacuum": ("ALTER TABLE ONLY public.startup_sql_migrations SET (autovacuum_analyze_scale_factor=0)", OPTIONS),
    "other_ledger_toast_autovacuum": ("ALTER TABLE ONLY public.schema_migrations SET (toast.autovacuum_enabled=false)", OPTIONS),
}


@pytest.mark.parametrize("name", sorted(ANALYZED))
async def test_nothing_is_left_for_analyze_to_run_on_a_row_the_job_inserts(dbs, tmp_path, dump303, name):
    statement, match = ANALYZED[name]
    text = _plus(dump303, statement)
    A.validate_schema_sql(text)
    await _refused(tmp_path, text, match)


@pytest.mark.parametrize("statement,found", [
    (None, ""), ("CREATE FUNCTION public.upper(text) RETURNS text LANGUAGE sql AS 'SELECT $1'", "function upper"),
], ids=["an_empty_database", "a_leftover"])
async def test_the_runbooks_stand_in_query_as_it_is_written_there(dbs, tmp_path, statement, found):
    """The block of 10a-sandbox, run whole: gcloud is a fake that runs the container's command here."""
    import asyncpg

    text = (ROOT / "infra/gcp/sandbox/RUNBOOK.md").read_text()
    block = re.search(r"```bash\n(STAND_INS=.*?)```", text, re.S).group(1)
    (tmp_path / "gcloud").write_text('#!/bin/bash\nfor a in "$@"; do case "$a" in --args=^@@^*) cmd="${a#--args=^@@^}"; args=(); '
                                     'while [[ "$cmd" == *@@* ]]; do args+=("${cmd%%@@*}"); cmd="${cmd#*@@}"; done; args+=("$cmd"); '
                                     'bash "${args[@]}"; exit ;; esac; done\necho "gcloud $4 $5 $6"\n')
    (tmp_path / "psql").write_text('#!/bin/bash\nprintf "%%s" "$PGOPTIONS" > "%s/options"\nexec "%s" "$@"\n' % (tmp_path, PSQL))
    (tmp_path / "gcloud").chmod(0o755)
    (tmp_path / "psql").chmod(0o755)
    admin = await asyncpg.connect(DST)
    try:
        for name in ("citext", "pg_trgm"):
            await admin.execute("CREATE EXTENSION %s WITH SCHEMA public" % name)
        if statement:
            await admin.execute(statement)
    finally:
        await admin.close()
    done = subprocess.run(["bash", "-e", "-c", block], cwd=ROOT, capture_output=True, text=True, env={
        "PATH": "%s:%s:/usr/bin:/bin" % (tmp_path, os.path.dirname(sys.executable)), "DATABASE_URL": DST, "SANDBOX_PROJECT": "p",
        "PG_IMG": "i", "VPC_FLAGS": ""})
    assert (tmp_path / "options").read_text() == "-c default_transaction_read_only=on -c search_path=pg_catalog,pg_temp"
    assert "STAND_INS [%s]\n" % found in done.stdout, done.stdout + done.stderr
    assert (done.returncode == 0) is (found == "") and ("execute sandbox-stand-ins" in done.stdout) is (found == "")


# ------------------------------------------------------------------ why: what the server does (measured per major)
PROBE = ("CREATE FUNCTION public.probe(t text) RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog, public, pg_temp "
         "SET standard_conforming_strings = on SET row_security = off AS $$BEGIN RAISE WARNING 'PROBE RAN'; RETURN t; END$$")
COLUMN, CONST = "(a IS NOT DISTINCT FROM public.probe(a))", "(public.probe('x') IS NOT NULL)"
NV = "ALTER TABLE public.t ADD CONSTRAINT c CHECK %s NOT VALID"
#: (set-up, the statement, whether the server runs the function while doing it)
POSITIONS = {
    "column_add_not_valid": ([], NV % COLUMN, False),
    "column_add_not_valid_with_a_row": (["INSERT INTO public.t VALUES (1, 'v', 'v')"], NV % COLUMN, False),
    "column_then_primary_key": ([NV % COLUMN], "ALTER TABLE public.t ADD PRIMARY KEY (id)", False),
    "column_then_index": ([NV % COLUMN], "CREATE INDEX ON public.t (a)", False),
    "column_then_partial_index": ([NV % COLUMN], "CREATE INDEX ON public.t (a) WHERE r IS NULL", False),
    "column_then_set_not_null": ([NV % COLUMN], "ALTER TABLE public.t ALTER COLUMN r SET NOT NULL", False),
    "column_then_set_default": ([NV % COLUMN], "ALTER TABLE public.t ALTER COLUMN r SET DEFAULT 'x'", False),
    "column_then_trigger": ([NV % COLUMN], "CREATE TRIGGER z BEFORE DELETE ON public.t EXECUTE FUNCTION public.trg()", False),
    "column_then_row_probe": ([NV % COLUMN], "SELECT EXISTS (SELECT 1 FROM ONLY public.t)", False),
    "column_then_force_rls": ([NV % COLUMN], "ALTER TABLE ONLY public.t NO FORCE ROW LEVEL SECURITY", False),
    "column_then_insert": ([NV % COLUMN], "INSERT INTO public.t VALUES (1, 'v', 'v')", True),
    "column_validate_with_a_row": (["INSERT INTO public.t VALUES (1, 'v', 'v')", NV % COLUMN],
                                   "ALTER TABLE public.t VALIDATE CONSTRAINT c", True),
    "constant_add_not_valid": ([], NV % CONST, False),
    "constant_validate_on_an_empty_table": ([NV % CONST], "ALTER TABLE public.t VALIDATE CONSTRAINT c", True),
    "constant_set_not_null_after_validate": ([NV % CONST, "ALTER TABLE public.t VALIDATE CONSTRAINT c"],
                                             "ALTER TABLE public.t ALTER COLUMN r SET NOT NULL", True),
    "constant_add_validated": ([], "ALTER TABLE public.t ADD CONSTRAINT c CHECK " + CONST, True),
    "constant_index_predicate": ([], "CREATE INDEX ON public.t (a) WHERE " + CONST, True),
}


@pytest.mark.parametrize("name", sorted(POSITIONS))
async def test_where_the_server_runs_a_function_named_in_a_check(dbs, name):
    import asyncpg

    before, statement, runs = POSITIONS[name]
    dst = await asyncpg.connect(DST)
    try:
        seen = []
        dst.add_log_listener(lambda _c, m: seen.append(m.message))
        for s in (PROBE, "CREATE FUNCTION public.trg() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'",
                  "CREATE TABLE public.t (id bigint, a text, r text)", "SELECT pg_catalog.set_config('search_path', '', false)", *before):
            await dst.execute(s)
        seen.clear()
        await dst.execute(statement)
        assert ("PROBE RAN" in seen) is runs
    finally:
        await dst.close()


async def test_a_body_and_search_path_that_did_not_change_can_still_call_the_dumps_function(dbs):
    """Why the shadow rule: seller_brand_key's text and settings are the reviewed ones, and public.array_length runs."""
    import asyncpg

    await _source_with(REVIEWED)
    src = await asyncpg.connect(SRC)
    try:
        seen = []
        src.add_log_listener(lambda _c, m: seen.append(m.message))
        await src.execute("CREATE FUNCTION public.array_length(text[], integer) RETURNS integer LANGUAGE plpgsql IMMUTABLE AS "
                          "$$BEGIN RAISE WARNING 'SHADOW RAN'; RETURN 1; END$$")
        await src.fetchval("SELECT public.seller_brand_key('Acme')")
        assert "SHADOW RAN" in seen
    finally:
        await src.close()


async def test_an_operator_found_by_search_path_is_not_in_the_dumps_text_but_is_in_pg_depend(dbs):
    """Why the operator check reads the catalog: IS DISTINCT FROM prints without its operator's schema."""
    import asyncpg

    src = await asyncpg.connect(SRC)
    try:
        for s in ("CREATE TABLE public.d (a varchar)",
                  "CREATE FUNCTION public.eqy(varchar, text) RETURNS boolean LANGUAGE sql IMMUTABLE AS 'SELECT true'",
                  "CREATE OPERATOR public.= (LEFTARG = varchar, RIGHTARG = text, FUNCTION = public.eqy)",
                  "SET search_path = public", "ALTER TABLE d ADD CONSTRAINT c CHECK (a IS NOT DISTINCT FROM 'z'::text) NOT VALID"):
            await src.execute(s)
        assert await src.fetchval("SELECT count(*) FROM pg_depend WHERE classid = 'pg_constraint'::regclass AND refclassid = "
                                  "'pg_operator'::regclass AND objid = (SELECT oid FROM pg_constraint WHERE conname = 'c')") == 1
    finally:
        await src.close()
    line = [x for x in _pg_dump(SRC).splitlines() if "ADD CONSTRAINT c CHECK" in x]
    assert len(line) == 1 and "IS DISTINCT FROM" in line[0] and "OPERATOR" not in line[0] and "public" not in line[0]


# ------------------------------------------------------------------ 303's settings row
ROW = "SELECT id, admission_mode, marking, cutoff_at, updated_by FROM public.seller_admission_settings"
#: What a later migration may add to 303's two tables (304 alters seller_admissions and adds a trigger there).
LATER = ["ALTER TABLE public.seller_admissions ADD COLUMN origin text",
         "CREATE FUNCTION public.later_guard() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END'",
         "CREATE TRIGGER later_guard BEFORE INSERT OR UPDATE ON public.seller_admissions FOR EACH ROW EXECUTE FUNCTION public.later_guard()",
         "ALTER TABLE public.seller_admission_settings ADD COLUMN later text",
         "CREATE TRIGGER later_notify AFTER UPDATE ON public.seller_admission_settings EXECUTE FUNCTION public.later_guard()"]


@pytest.mark.parametrize("later", [[], LATER], ids=["303", "303_and_a_later_migration"])
async def test_the_sandbox_gets_303s_default_settings_row_and_never_prods(dbs, tmp_path, later):
    import asyncpg

    await _source_with(REVIEWED)
    src = await asyncpg.connect(SRC)
    try:
        for s in later:
            await src.execute(s)
        # prod's own row, which must not travel
        await src.execute("UPDATE public.seller_admission_settings SET admission_mode = 'report', marking = true, "
                          "cutoff_at = now(), updated_by = 'prod-value-that-must-never-leave'")
    finally:
        await src.close()
    done = _dump(tmp_path)
    assert done.returncode == 0, done.stderr
    dst = await _as_apply_role()
    try:
        report = await A.apply_schema(dst, LocalDirStore(tmp_path / "drop"))
        assert report["seeded"] == ["public.seller_admission_settings"]
        assert [tuple(r) for r in await dst.fetch(ROW)] == [(True, "off", False, None, None)]
        assert await dst.fetchval("SELECT count(*) FROM public.seller_admissions") == 0
    finally:
        await dst.close()
    assert _schema_of(SRC) == _schema_of(DST)


async def test_a_schema_without_303_gets_no_row_and_no_table(dbs, tmp_path):
    assert _dump(tmp_path).returncode == 0
    dst = await _as_apply_role()
    try:
        report = await A.apply_schema(dst, LocalDirStore(tmp_path / "drop"))
        assert report["seeded"] == []
        assert await dst.fetchval("SELECT to_regclass('public.seller_admission_settings')") is None
    finally:
        await dst.close()


async def test_the_row_the_migration_inserts_is_the_row_the_job_inserts(dbs):
    import asyncpg

    _psql(SRC, REVIEWED)
    src = await asyncpg.connect(SRC)
    try:
        assert [tuple(r) for r in await src.fetch(ROW)] == [(True, "off", False, None, None)]
        assert tuple(await src.fetchrow(A._SETTINGS_ROW_SQL)) == (1, 1)
    finally:
        await src.close()


SET = "public.seller_admission_settings"
FN = "CREATE FUNCTION public.zt() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RAISE WARNING 'SEED RAN'; RETURN NEW; END$$"
SHAPE = "the settings table is not migration 303's: "
ONE, RUN, COLS = SHAPE + "it is not one ordinary table", SHAPE + "a trigger, a rule or row security", SHAPE + "its columns are not 303's"
PLAIN, EXTRA = SHAPE + "column .* is generated", SHAPE + "column z is not 303's and has a default or is NOT NULL"
CONS, INDEX = SHAPE + "its constraints are not 303's", SHAPE + "an index on it evaluates"


def _add(column):
    return ["ALTER TABLE %s ADD COLUMN %s" % (SET, column)]


SEED = {
    "before_insert_trigger": ([FN, "CREATE TRIGGER z BEFORE INSERT ON %s FOR EACH ROW EXECUTE FUNCTION public.zt()" % SET], RUN),
    "a_disabled_insert_trigger": ([FN, "CREATE TRIGGER z BEFORE INSERT ON %s FOR EACH ROW EXECUTE FUNCTION public.zt()" % SET,
                                   "ALTER TABLE %s DISABLE TRIGGER z" % SET], RUN),
    "after_insert_statement_trigger": ([FN, "CREATE TRIGGER z AFTER UPDATE OR INSERT ON %s EXECUTE FUNCTION public.zt()" % SET], RUN),
    "row_security": (["ALTER TABLE %s ENABLE ROW LEVEL SECURITY" % SET], RUN),
    "forced_row_security": (["ALTER TABLE %s FORCE ROW LEVEL SECURITY" % SET], RUN),
    "a_rule": ([FN, "CREATE RULE z AS ON INSERT TO %s DO ALSO NOTHING" % SET], RUN),
    "a_view": (["DROP TABLE " + SET, "CREATE VIEW %s AS SELECT true AS id, 'off'::text AS admission_mode, false AS marking, "
                "NULL::timestamptz AS cutoff_at, NULL::text AS updated_by" % SET], ONE),
    # the INSERT is routed to a partition, whose own trigger would run
    "a_partitioned_table": ([FN, "DROP TABLE " + SET, "CREATE TABLE %s (id boolean, admission_mode text, marking boolean, cutoff_at "
                             "timestamptz, updated_by text) PARTITION BY LIST (id)" % SET, "CREATE TABLE public.zp PARTITION OF %s "
                             "FOR VALUES IN (true)" % SET, "CREATE TRIGGER z BEFORE INSERT ON public.zp FOR EACH ROW EXECUTE FUNCTION "
                             "public.zt()"], ONE),
    "a_materialized_view": (["DROP TABLE " + SET, "CREATE MATERIALIZED VIEW %s AS SELECT true AS id WITH NO DATA" % SET], ONE),
    "a_partition": (["DROP TABLE " + SET, "CREATE TABLE public.zp (id boolean) PARTITION BY LIST (id)", "CREATE TABLE %s PARTITION OF "
                     "public.zp FOR VALUES IN (true)" % SET], ONE),
    "a_parent": (["CREATE TABLE public.zp ()", "ALTER TABLE %s INHERIT public.zp" % SET], ONE),
    "a_child": (["CREATE TABLE public.zc () INHERITS (%s)" % SET], ONE),
    "unlogged": (["ALTER TABLE %s SET UNLOGGED" % SET], ONE),
    "a_typed_table": (["DROP TABLE " + SET, "CREATE TYPE public.zt2 AS (id boolean)", "CREATE TABLE %s OF public.zt2" % SET], ONE),
    "a_missing_column": (["ALTER TABLE %s DROP COLUMN cutoff_at" % SET], COLS),
    "a_column_of_another_type": (["ALTER TABLE %s ALTER COLUMN updated_by TYPE varchar" % SET], COLS),
    "a_column_with_a_length": (["ALTER TABLE %s ALTER COLUMN cutoff_at TYPE timestamptz(3)" % SET], COLS),
    "a_column_now_required": (["ALTER TABLE %s ALTER COLUMN updated_by SET NOT NULL" % SET], COLS),
    "a_column_no_longer_required": (["ALTER TABLE %s ALTER COLUMN marking DROP NOT NULL" % SET], COLS),
    "a_default_dropped": (["ALTER TABLE %s ALTER COLUMN marking DROP DEFAULT" % SET], COLS),
    "a_default_on_a_column_without_one": (["ALTER TABLE %s ALTER COLUMN updated_by SET DEFAULT 'x'" % SET], COLS),
    "a_default_cutoff": (["ALTER TABLE %s ALTER COLUMN cutoff_at SET DEFAULT now()" % SET], COLS),
    "a_volatile_default_on_a_named_column": (["ALTER TABLE %s ALTER COLUMN updated_at SET DEFAULT clock_timestamp()" % SET], COLS),
    "a_domain_on_a_named_column": (["CREATE DOMAIN public.zd AS text", "ALTER TABLE %s ALTER COLUMN updated_by TYPE public.zd" % SET], PLAIN),
    "a_generated_named_column": (["ALTER TABLE %s DROP COLUMN updated_by" % SET,
                                  "ALTER TABLE %s ADD COLUMN updated_by text GENERATED ALWAYS AS ('x') STORED" % SET], PLAIN),
    "a_collation_of_its_own": (["ALTER TABLE %s ALTER COLUMN updated_by TYPE text COLLATE \"C\"" % SET], PLAIN),
    "a_check_that_refuses_the_row": (["ALTER TABLE %s ADD CONSTRAINT z CHECK (marking) NOT VALID" % SET], CONS),
    "a_foreign_key": (["CREATE TABLE public.zk (a text PRIMARY KEY)",
                       "ALTER TABLE %s ADD CONSTRAINT z FOREIGN KEY (updated_by) REFERENCES public.zk NOT VALID" % SET], RUN),
    "a_unique_constraint": (["ALTER TABLE %s ADD CONSTRAINT z UNIQUE (updated_by)" % SET], CONS),
    "an_exclusion_constraint": (["ALTER TABLE %s ADD CONSTRAINT z EXCLUDE USING btree (updated_by WITH =)" % SET], CONS),
    "the_mode_check_widened": (["ALTER TABLE %s DROP CONSTRAINT ck_seller_admission_settings_mode" % SET, "ALTER TABLE %s ADD CONSTRAINT "
                                "ck_seller_admission_settings_mode CHECK (admission_mode IN ('off', 'report', 'enforce'))" % SET], CONS),
    "the_mode_check_not_valid": (["ALTER TABLE %s DROP CONSTRAINT ck_seller_admission_settings_mode" % SET, "ALTER TABLE %s ADD CONSTRAINT "
                                  "ck_seller_admission_settings_mode CHECK (admission_mode IN ('off', 'report')) NOT VALID" % SET], CONS),
    "the_primary_key_dropped": (["ALTER TABLE %s DROP CONSTRAINT seller_admission_settings_pkey" % SET], CONS),
    "an_expression_index": (["CREATE INDEX z ON %s (lower(updated_by))" % SET], INDEX),
    "a_partial_index": (["CREATE INDEX z ON %s (updated_by) WHERE (updated_by > 'a')" % SET], INDEX),
    "an_index_of_another_kind": (["CREATE INDEX z ON %s USING hash (updated_by)" % SET], INDEX),
    "a_new_required_column": (_add("z text NOT NULL"), EXTRA),
    "a_default_that_moves_a_sequence": (["CREATE SEQUENCE public.zs"] + _add("z bigint DEFAULT nextval('public.zs'::regclass)"), EXTRA),
    "a_constant_default": (_add("z text DEFAULT 'x'"), EXTRA),
    "an_identity": (_add("z bigint GENERATED BY DEFAULT AS IDENTITY"), PLAIN),
    "a_range_column": (_add("z int4range"), PLAIN),
    "a_catalog_row_column": (_add("z pg_catalog.pg_class"), PLAIN),
    "an_enum_column": (["CREATE TYPE public.ze AS ENUM ('a')"] + _add("z public.ze"), PLAIN),
    "a_composite_column": (["CREATE TYPE public.zc2 AS (a text)"] + _add("z public.zc2"), PLAIN),
    "an_array_of_a_domain": (["CREATE DOMAIN public.zd AS text"] + _add("z public.zd[]"), PLAIN),
    "a_row_already_there": (["INSERT INTO %s (id, marking) VALUES (true, true)" % SET], "rows in a table that is not a ledger"),
    "our_row_already_there": ([A.SETTINGS_INSERT], "rows in a table that is not a ledger"),
}


@pytest.mark.parametrize("name", sorted(SEED))
async def test_the_row_is_not_inserted_where_it_could_run_code_or_would_not_be_the_row(dbs, tmp_path, dump303, monkeypatch, name):
    statements, match = SEED[name]
    plan = _plan_of(dump303, *statements)
    kinds = dict(plan.kinds, CreateTrigStmt=plan.count("CreateTrigStmt") + sum("CREATE TRIGGER" in s for s in statements))
    plan = replace(plan, kinds=tuple(sorted(kinds.items())),
                   row_security=frozenset({SET}) if name == "row_security" else frozenset())
    monkeypatch.setattr(A, "validate_schema_sql", lambda text: plan)
    dst = await _as_apply_role()
    try:
        seen = []
        dst.add_log_listener(lambda _c, m: seen.append(m.message))
        with pytest.raises(A.SchemaRefused, match=match):
            await A.apply_schema(dst, _drop(tmp_path, dump303, await _server_major(dst)))
        assert "SEED RAN" not in seen
        assert await A._user_table_count(dst) == 0  # rolled back
    finally:
        await dst.close()


@pytest.mark.parametrize("admins,statements,match", [
    (["CREATE ACCESS METHOD zheap TYPE TABLE HANDLER heap_tableam_handler"],
     ["ALTER TABLE %s RENAME TO zold" % SET, "CREATE TABLE %s (LIKE public.zold INCLUDING ALL) USING zheap" % SET, "DROP TABLE public.zold"], ONE),
    (["CREATE FUNCTION public.zcmp(text, text) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT pg_catalog.bttextcmp($1, $2)'",
      "CREATE OPERATOR CLASS public.zops FOR TYPE text USING btree AS OPERATOR 1 <, OPERATOR 2 <=, OPERATOR 3 =, OPERATOR 4 >=, "
      "OPERATOR 5 >, FUNCTION 1 public.zcmp(text, text)"],
     ["CREATE INDEX z ON %s (updated_by public.zops)" % SET], INDEX),
    (["CREATE FUNCTION public.zcmp(text, text) RETURNS integer LANGUAGE sql IMMUTABLE AS 'SELECT pg_catalog.bttextcmp($1, $2)'",
      "CREATE OPERATOR CLASS public.zops FOR TYPE text USING btree AS OPERATOR 1 <, OPERATOR 2 <=, OPERATOR 3 =, OPERATOR 4 >=, "
      "OPERATOR 5 >, FUNCTION 1 public.zcmp(text, text)"],
     ["CREATE INDEX z ON %s (id, updated_by public.zops)" % SET], INDEX),
], ids=["a_table_access_method", "an_operator_class", "an_operator_class_on_a_second_column"])
async def test_what_only_an_admin_can_define_is_refused_too(dbs, tmp_path, dump303, monkeypatch, admins, statements, match):
    """A superuser's access method or operator class, as an extension would bring one."""
    import asyncpg

    admin = await asyncpg.connect(DST)
    try:
        for s in admins:
            await admin.execute(s)
    finally:
        await admin.close()
    plan = _plan_of(dump303, *statements)
    monkeypatch.setattr(A, "validate_schema_sql", lambda text: plan)
    await _refused(tmp_path, dump303, match)


async def test_a_partitioned_table_with_an_access_method_of_its_own_is_refused_where_there_is_one(dbs, tmp_path, dump303, monkeypatch):
    """17 gives a partitioned table one, so "it is heap" no longer means "it is not partitioned"."""
    import asyncpg

    create = ("CREATE TABLE %s (id boolean, admission_mode text, cutoff_at timestamptz, marking boolean, updated_by text, updated_at "
              "timestamptz) PARTITION BY LIST (id) USING heap" % SET)
    plan = _plan_of(dump303, "DROP TABLE " + SET, create)
    monkeypatch.setattr(A, "validate_schema_sql", lambda text: plan)
    dst = await _as_apply_role()
    try:
        major = await _server_major(dst)
        error, match = (A.SchemaRefused, ONE) if major >= 17 else (asyncpg.FeatureNotSupportedError, "partitioned table")
        with pytest.raises(error, match=match):
            await A.apply_schema(dst, _drop(tmp_path, dump303, major))
        assert await A._user_table_count(dst) == 0
    finally:
        await dst.close()


#: The review's probe on 6263fca26: the parser ACCEPTS each of these, and the apply committed all six. No function of the
#: dump's ran; a volatile built-in did (the lock was still held after the commit, the WAL message outlives a rollback).
MEASURED = {
    "advisory_lock": ("z boolean DEFAULT (pg_catalog.pg_advisory_lock(4242) IS NULL)", EXTRA),
    "wal_message": ("z pg_catalog.pg_lsn DEFAULT pg_catalog.pg_logical_emit_message(false, 'p'::text, 'x'::text)", EXTRA),
    "notify": ("z boolean DEFAULT (pg_catalog.pg_notify('c'::text, 'x'::text) IS NULL)", EXTRA),
    "sleep": ("z boolean DEFAULT (pg_catalog.pg_sleep(0.2) IS NULL)", EXTRA),
    "generated": ("z text GENERATED ALWAYS AS (pg_catalog.upper(admission_mode)) STORED", PLAIN),
    "domain": ("z public.currency_code", PLAIN),
}


@pytest.mark.parametrize("name", sorted(MEASURED))
async def test_what_the_parser_accepts_on_the_settings_table_never_reaches_the_insert(dbs, tmp_path, dump303, name):
    import asyncpg

    column, match = MEASURED[name]
    mark = "    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,\n    CONSTRAINT ck_seller_admission_settings_mode"
    text = _sub(dump303, mark, mark.replace("NOT NULL,\n", "NOT NULL,\n    %s,\n" % column, 1))
    A.validate_schema_sql(text)  # the parser's rule is about the dump's code, not about built-ins
    dst = await _as_apply_role()
    try:
        with pytest.raises(A.SchemaRefused, match=match):
            await A.apply_schema(dst, _drop(tmp_path, text, await _server_major(dst)))
        assert await dst.fetchval("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = 4242") == 0
        assert await A._user_table_count(dst) == 0
    finally:
        await dst.close()


@pytest.mark.parametrize("statements", [
    ["ALTER TABLE %s ADD COLUMN z text" % SET], ["ALTER TABLE %s ADD COLUMN z timestamptz, ADD COLUMN y jsonb" % SET],
    ["ALTER TABLE %s ADD COLUMN z text[]" % SET], ["CREATE INDEX z ON %s (updated_at)" % SET],
    ["CREATE UNIQUE INDEX z ON %s (updated_by, id)" % SET],
    ["ALTER TABLE %s ADD COLUMN z text" % SET, "ALTER TABLE %s DROP COLUMN z" % SET],
])
async def test_what_a_later_migration_may_add_is_accepted(dbs, tmp_path, dump303, monkeypatch, statements):
    plan = _plan_of(dump303, *statements)
    monkeypatch.setattr(A, "validate_schema_sql", lambda text: plan)
    dst = await _as_apply_role()
    try:
        report = await A.apply_schema(dst, _drop(tmp_path, dump303, await _server_major(dst)))
        assert report["seeded"] == ["public.seller_admission_settings"]
    finally:
        await dst.close()


async def test_the_insert_names_every_column_of_303s(dbs):
    import asyncpg

    named = re.search(r"\((.*?)\) VALUES", A.SETTINGS_INSERT).group(1).split(", ")
    assert named == [n for n, _, _, _ in A.SETTINGS_COLUMNS]
    _psql(SRC, REVIEWED)
    src = await asyncpg.connect(SRC)
    try:
        await src.execute("SET search_path = pg_catalog, pg_temp")
        table = await src.fetchrow(A._SETTINGS_TABLE_SQL, A.SETTINGS_TABLE)
        assert await A._settings_refusal(src, table) is None  # the migration's own table, read the same way
        assert [r["name"] for r in await src.fetch(A._SETTINGS_COLUMNS_SQL + " ORDER BY a.attnum", table["oid"])] == named
    finally:
        await src.close()


@pytest.mark.parametrize("insert,match", [
    (A.SETTINGS_INSERT.replace("NULL, FALSE, NULL", "NULL, TRUE, NULL"), "not the one row"),
    (A.SETTINGS_INSERT.replace("NULL, FALSE, NULL", "NULL, FALSE, 'x'"), "not the one row"),
    (A.SETTINGS_INSERT.replace("NULL, FALSE, NULL", "pg_catalog.now(), FALSE, NULL"), "not the one row"),
    (A.SETTINGS_INSERT.replace("'off'", "'enforce'"), "could not be inserted"),
])
async def test_a_row_that_is_not_ours_is_not_committed(dbs, tmp_path, dump303, monkeypatch, insert, match):
    assert insert != A.SETTINGS_INSERT
    monkeypatch.setattr(A, "SETTINGS_INSERT", insert)
    await _refused(tmp_path, dump303, match)


@pytest.mark.parametrize("statement,match", [
    ("UPDATE public.seller_admission_settings SET marking = true", "other than the one row"),
    ("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier) VALUES ('shop.example', 'acme', '*', 'excluded')",
     "rows in a table that is not a ledger"),
    ("SELECT set_config('row_security', 'on', false)", "changed the job's own settings"),
])
async def test_the_audit_still_holds_after_the_row(dbs, tmp_path, dump303, monkeypatch, statement, match):
    real = A._seed_settings

    async def seed_and_more(conn):
        done = await real(conn)
        await conn.execute(statement)
        return done

    monkeypatch.setattr(A, "_seed_settings", seed_and_more)
    await _refused(tmp_path, dump303, match)


# ------------------------------------------------------------------ the list against the migrations
@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.parent.name)
async def test_the_newest_listed_definition_is_the_one_the_migration_makes(dbs, path):
    """A changed migration is red here, with the new hash."""
    import asyncpg

    _psql(SRC, path)
    src = await asyncpg.connect(SRC)
    try:
        await src.execute("SET search_path = pg_catalog, pg_temp")  # as the catalog check runs
        rows = {r["name"]: r for r in await src.fetch(F._FUNCTIONS_SQL, F.SCHEMA, list(F.FUNCTIONS))}
        types = {r["name"]: r["oid"] for r in await src.fetch(F._TYPES_SQL, ["text"])}
        constraints = {(r["t"], r["c"]): r["d"] for r in await src.fetch(
            "SELECT c.relname::text t, k.conname::text c, pg_get_constraintdef(k.oid) d FROM pg_constraint k JOIN pg_class c "
            "ON c.oid = k.conrelid WHERE k.contype = 'c' AND NOT k.convalidated")}
    finally:
        await src.close()
    assert set(rows) == set(F.FUNCTIONS)
    for name, row in rows.items():
        listed = F.FUNCTIONS[name]
        now = hashlib.sha256(row["prosrc"].encode()).hexdigest()
        assert F._row_matches(row, listed, listed.accepted[-1], types), "%s is now body sha256 %s, settings %s" % (
            name, now, row["config"])
    assert set(constraints) == set(F.CHECKS)
    for key, text in constraints.items():
        assert text == F.CHECKS[key].expression, "%s is now %s" % (key, text)
        assert {n for n in F.FUNCTIONS if re.search(r"\b%s\(" % n, text)} == F.CHECKS[key].functions


def test_every_function_a_listed_body_calls_is_listed():
    text = REVIEWED.read_text()
    for name, listed in F.FUNCTIONS.items():
        body = re.search(r"CREATE OR REPLACE FUNCTION public\.%s\(.*?AS \$fn\$(.*?)\$fn\$" % name, text, re.S).group(1)
        assert set(re.findall(r"public\.(\w+)", body)) == set(listed.calls), name


def test_no_other_migration_defines_a_listed_function():
    """A later file that redefines one needs its own accepted definition, named after that migration."""
    listed = "|".join(F.FUNCTIONS)
    for path in sorted((ROOT / "db/migrations").glob("*.sql*")):
        text = path.read_text()
        for name in re.findall(r"(?i)create\s+(?:or\s+replace\s+)?function\s+(?:public\.)?\"?(%s)\"?\s*\(" % listed, text):
            assert path.name.split("_")[0] in {d.migration for d in F.FUNCTIONS[name].accepted}, (path.name, name)


def test_the_list_says_nothing_it_does_not_need():
    assert A.EXPRESSION_NAMES_ALLOWED == frozenset()
    reachable = set().union(*(c.functions for c in F.CHECKS.values()))
    for _ in F.FUNCTIONS:
        reachable |= {c for n in reachable for c in F.FUNCTIONS[n].calls}
    assert reachable == set(F.FUNCTIONS)
    for listed in F.FUNCTIONS.values():
        assert 1 <= len(listed.accepted) <= 2
        for d in listed.accepted:
            assert re.fullmatch(r"[0-9a-f]{64}", d.body_sha256) and d.settings == F._SETTINGS
