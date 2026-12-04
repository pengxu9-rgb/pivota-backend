"""The functions a MIGRATION defines that the schema apply lets a CHECK name, each by its exact definition AND by
the exact place it may be named. Used by jobs/sandbox_schema_apply.py only.

The apply's rule is that no dump-defined code is reachable while the schema is created: an expression may name
pg_catalog's functions only. Migration 303 stores two CHECKs that call its own key functions, so every dump of a
database with 303 would be refused. These functions are let through, and nothing else is:

* POSITION (parser, before anything runs): a listed function may be named in one place only, the listed constraint,
  whose whole statement is pinned: `ALTER TABLE <listed table> ADD CONSTRAINT <listed name> CHECK (...) NOT VALID`
  with the reviewed expression, every argument a bare column of exactly the listed type. The server does not run it
  there: NOT VALID reads no row, and with no constant argument the planner can fold nothing (a constant one DOES run,
  at a later VALIDATE and at a SET NOT NULL after it). VALIDATE CONSTRAINT is not in the apply's ALTER TABLE list.
* DEFINITION (parser, then catalog): every field of CREATE FUNCTION must equal an accepted definition, with all it
  calls, and no overload. After the load, in the same transaction, pg_proc must say the same; pg_depend must show the
  listed constraints, with their reviewed text, and nothing else depending on one; and nothing outside pg_catalog
  that is not an extension's may be picked INSTEAD of a built-in by a body whose text and search_path are untouched:
  no function of a pg_catalog name (a range type's constructors included), no operator, no cast. A body is resolved
  when it runs: public.array_length(text[], integer) would be chosen over pg_catalog's polymorphic one (tested).

WHAT THE CATALOG LAYER IS NOT: it re-checks the listed functions and what could stand in for their built-ins. It does
not re-read every expression the dump created, so alone it would miss a DEFAULT that names another function of the
dump's; the parser's rule is what refuses that. The offline `check` runs the parser layer only.

WHEN A LISTED FUNCTION WOULD CHANGE: 303 says its functions are never replaced; a change to a key is a NEW function
name and a NEW CHECK, so a new entry here, reviewed, in that migration's PR (tests/test_sandbox_schema_functions_postgres.py
applies the migration files and prints each definition), and in the sandbox image BEFORE the migration is applied to
prod: a dump with an unknown definition is refused. Nothing here is computed from the migration files at run time, on
purpose: editing a migration must not change what this gate accepts.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple


@dataclass(frozen=True)
class Definition:
    migration: str
    body_sha256: str  # of prosrc, byte for byte
    language: str
    volatility: str = "immutable"
    strict: bool = True
    parallel: str = "safe"
    settings: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()  # (name, its values), in order

    @property
    def config(self) -> Tuple[str, ...]:
        """As pg_proc.proconfig stores them (no listed value needs quoting)."""
        return tuple("%s=%s" % (name, ", ".join(values)) for name, values in self.settings)


@dataclass(frozen=True)
class Listed:
    arguments: Tuple[Tuple[str, str], ...]  # (name, pg_catalog type)
    returns: str
    accepted: Tuple[Definition, ...]
    calls: Tuple[str, ...] = ()  # the listed functions its body calls


SCHEMA = "public"
_SETTINGS = (("search_path", ("pg_catalog", "public", "pg_temp")), ("standard_conforming_strings", ("on",)), ("row_security", ("off",)))


def _303(sha256: str, language: str) -> Tuple[Definition, ...]:
    return (Definition("303", sha256, language, settings=_SETTINGS),)


#: public.<name>. A name has ONE signature: any other is refused as an overload.
FUNCTIONS: Mapping[str, Listed] = {
    "seller_registrable_domain": Listed((("p_value", "text"),), "text", _303("2a80b02cc67b7f8ed00806cd30e404bdb493145cd567058cf81a370b49cc063a", "sql"),
                                        calls=("seller_registrable_domain_step",)),
    "seller_registrable_domain_step": Listed((("p_value", "text"),), "text",
                                             _303("ccf5cbe4b54f253c21498d21c84ff9551fd29a7cb8cb217d03b5656d187cbdaf", "plpgsql")),
    "seller_brand_key": Listed((("p_raw", "text"),), "text", _303("90e25bfb2f433ce8d931bd2c46e3ba9a0e7ce6100c1b3a768298006827f7e006", "sql"),
                               calls=("seller_brand_key_step",)),
    "seller_brand_key_step": Listed((("p_raw", "text"),), "text", _303("4d792c29067c7038fb48a4ac1cab45cd3112f24b44d5172357fedc65b96399bd", "plpgsql")),
}
@dataclass(frozen=True)
class Check:
    functions: FrozenSet[str]
    expression: str  # as pg_dump and pg_get_constraintdef print it; compared parsed, so layout does not count


#: (public table, constraint): what its CHECK is, whole.
CHECKS: Mapping[Tuple[str, str], Check] = {
    ("seller_admissions", "ck_seller_admissions_domain_is_registrable"): Check(
        frozenset({"seller_registrable_domain"}),
        "CHECK ((NOT (selling_domain IS DISTINCT FROM public.seller_registrable_domain(selling_domain)))) NOT VALID"),
    ("seller_admissions", "ck_seller_admissions_brand_key_normal_form"): Check(
        frozenset({"seller_brand_key"}),
        "CHECK (((brand_key = '*'::text) OR (NOT (brand_key IS DISTINCT FROM public.seller_brand_key(brand_key))))) NOT VALID"),
}


@dataclass(frozen=True)
class Plan:
    """What the parser accepted: the catalog must show exactly this."""
    definitions: Tuple[Tuple[str, Definition], ...] = ()
    checks: FrozenSet[Tuple[str, str]] = frozenset()


def _kind(node) -> str:
    return type(node).__name__


def _parts(names) -> Tuple[str, ...]:
    return tuple(getattr(n, "sval", None) or "" for n in (names or ()))


def _plain_type(type_name) -> Optional[str]:
    """'text' for exactly pg_catalog's text (an unqualified name is, with search_path ''), else None."""
    parts = _parts(type_name.names)
    if type_name.setof or type_name.pct_type or type_name.typmods or type_name.arrayBounds:
        return None
    if len(parts) == 1 or (len(parts) == 2 and parts[0] == "pg_catalog"):
        return parts[-1]
    return None


def _settings(option) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """One SET clause: its name and its values, each its own (a list in ONE string is one value), or None."""
    values = tuple(getattr(getattr(a, "val", None), "sval", None) for a in (option.args or ()))
    return None if not values or None in values else (option.name, values)


def _definition_of(node) -> Optional[Dict[str, Any]]:
    """Every field of a CREATE FUNCTION, or None when it carries anything a listed one never does (a SECURITY
    clause, COST, a parameter default, OUT parameters, a SQL-standard body, OR REPLACE, ...)."""
    if node.replace or node.returnType is None:  # a procedure has none; a SQL-standard body has no text to match
        return None
    arguments = []
    for p in node.parameters or ():
        if _kind(p) != "FunctionParameter" or p.mode.name != "FUNC_PARAM_DEFAULT" or p.defexpr is not None:
            return None
        arguments.append((p.name, _plain_type(p.argType)))
    out: Dict[str, Any] = {"arguments": tuple(arguments), "returns": _plain_type(node.returnType), "settings": [],
                           "volatility": "volatile", "strict": False, "parallel": "unsafe"}
    seen: List[str] = []
    for option in node.options or ():
        name, arg = option.defname, option.arg
        if name != "set" and name in seen:
            return None
        seen.append(name)
        if name == "set":
            out["settings"].append(_settings(arg))
        elif name == "strict":
            out["strict"] = arg.boolval
        elif name in ("language", "volatility", "parallel"):
            out[name] = arg.sval
        elif name == "as" and len(arg) == 1:
            out["body_sha256"] = hashlib.sha256(arg[0].sval.encode("utf-8")).hexdigest()
        else:
            return None
    out["settings"] = tuple(out["settings"])
    return out


def _accepted(name: str, found: Mapping[str, Any]) -> Optional[Definition]:
    listed = FUNCTIONS[name]
    if (found["arguments"], found["returns"]) != (listed.arguments, listed.returns):
        return None
    for d in listed.accepted:
        if (found.get("body_sha256"), found.get("language"), found["volatility"], found["strict"], found["parallel"],
                found["settings"]) == (d.body_sha256, d.language, d.volatility, d.strict, d.parallel, d.settings):
            return d
    return None


def _columns(node) -> Optional[Dict[str, Optional[str]]]:
    """{column: its plain type} of an ordinary table's CREATE TABLE, or None for one that takes columns or
    constraints from elsewhere."""
    if node.inhRelations or node.partspec or node.ofTypename or node.relation.relpersistence != "p":
        return None
    elements = node.tableElts or ()
    if any(_kind(e) not in ("ColumnDef", "Constraint") for e in elements):  # LIKE
        return None
    return {e.colname: _plain_type(e.typeName) for e in elements if _kind(e) == "ColumnDef"}


class Reader:
    """One dump, in order. ``refusal(node)`` is asked about every statement; ``allowed`` holds the ids of the
    FuncCall nodes the expression rule may let through; ``finish()`` is the whole-dump part."""

    def __init__(self, parsed: Sequence[Tuple[Any, str]], walk, deparse, parse_sql):
        self._walk, self._deparse = walk, deparse
        self._pinned = {key: deparse(parse_sql("ALTER TABLE %s.%s ADD CONSTRAINT %s %s" % (SCHEMA, key[0], key[1], c.expression))[0].stmt)
                        for key, c in CHECKS.items()}
        self._tables: Dict[str, Optional[Dict[str, Optional[str]]]] = {}
        self._definitions: Dict[str, Definition] = {}
        self._checks: Dict[Tuple[str, str], FrozenSet[str]] = {}
        self.allowed: set = set()
        wanted = {table for table, _ in CHECKS}
        for node, _ in parsed:
            if _kind(node) == "CreateStmt" and node.relation.schemaname == SCHEMA and node.relation.relname in wanted:
                name = node.relation.relname
                self._tables[name] = None if name in self._tables else _columns(node)

    def refusal(self, node) -> Optional[str]:
        if _kind(node) == "CreateFunctionStmt":
            return self._function(node)
        if _kind(node) == "AlterTableStmt":
            return self._check(node)
        return None

    def _function(self, node) -> Optional[str]:
        parts = _parts(node.funcname)
        if parts[-1] not in FUNCTIONS or (len(parts) == 2 and parts[0] != SCHEMA):
            return None
        name = parts[-1]
        found = _definition_of(node) if len(parts) == 2 else None
        definition = _accepted(name, found) if found else None
        if definition is None:
            return "a listed migration function that is not a reviewed definition (%s.%s)" % (SCHEMA, name)
        if name in self._definitions:
            return "a listed migration function defined twice (%s.%s)" % (SCHEMA, name)
        self._definitions[name] = definition
        return None

    def _check(self, node) -> Optional[str]:
        calls = [c for cmd in node.cmds for c in self._listed_calls(cmd)]
        table = node.relation
        key = (table.relname, next((c.def_.conname for c in node.cmds if _kind(getattr(c, "def_", None)) == "Constraint"
                                    and c.def_.conname), ""))
        if not calls:
            return None
        where = "a listed migration function outside its listed NOT VALID CHECK (%s)" % ".".join(_parts(calls[0].funcname))
        if len(node.cmds) != 1 or node.objtype.name != "OBJECT_TABLE" or table.catalogname or table.schemaname != SCHEMA:
            return where
        cmd = node.cmds[0]
        constraint = cmd.def_
        if cmd.subtype.name != "AT_AddConstraint" or _kind(constraint) != "Constraint" \
                or constraint.contype.name != "CONSTR_CHECK" or not constraint.skip_validation \
                or constraint.is_no_inherit or constraint.deferrable or constraint.initdeferred or key not in CHECKS:
            return where
        if key in self._checks:
            return "a listed CHECK added twice (%s)" % key[1]
        columns = self._tables.get(table.relname)
        if columns is None:
            return "a listed CHECK on a table that is not one ordinary CREATE TABLE in the dump (%s)" % table.relname
        for call in calls:
            name = _parts(call.funcname)[1]
            if name not in CHECKS[key].functions:
                return where
            if call.agg_order or call.agg_filter or call.over or call.agg_star \
                    or call.agg_distinct or call.func_variadic:
                return where
            types = []
            for argument in call.args or ():
                fields = _parts(argument.fields) if _kind(argument) == "ColumnRef" else ()
                if len(fields) != 1 or fields[0] not in columns:
                    return "a listed migration function called with something other than a bare column (%s)" % name
                types.append(columns[fields[0]])
            if tuple(types) != tuple(t for _, t in FUNCTIONS[name].arguments):
                return "a listed migration function called with a column of another type (%s)" % name
        if self._deparse(node) != self._pinned[key]:
            return "a listed CHECK that is not its reviewed expression (%s)" % key[1]
        self._checks[key] = frozenset(_parts(c.funcname)[1] for c in calls)
        self.allowed.update(id(c) for c in calls)
        return None

    def _listed_calls(self, node) -> List[Any]:
        return [n for n in self._walk(node) if _kind(n) == "FuncCall" and len(_parts(n.funcname)) == 2
                and _parts(n.funcname)[0] == SCHEMA and _parts(n.funcname)[1] in FUNCTIONS]

    def finish(self) -> Tuple[Optional[str], Plan]:
        needed, queue = set(), [name for names in self._checks.values() for name in names]
        while queue:
            name = queue.pop()
            if name not in needed:
                needed.add(name)
                queue.extend(FUNCTIONS[name].calls)
        missing = sorted(needed - set(self._definitions))
        if missing:
            return "a listed CHECK whose functions the dump does not define (%s)" % ", ".join(missing), Plan()
        return None, Plan(tuple(sorted(self._definitions.items())), frozenset(self._checks))


# ---------------------------------------------------------------------------------------------
# After the load, in the same transaction, before the ledger rows
# ---------------------------------------------------------------------------------------------
_FUNCTIONS_SQL = """
SELECT p.oid, p.proname::pg_catalog.text AS name, p.prokind::pg_catalog.text AS kind, p.prosecdef, p.proleakproof,
       p.proretset, p.provolatile::pg_catalog.text AS volatility, p.proisstrict, p.proparallel::pg_catalog.text AS parallel,
       p.pronargdefaults, p.provariadic::pg_catalog.int8 AS variadic, p.prosupport::pg_catalog.oid::pg_catalog.int8 AS support,
       l.lanname::pg_catalog.text AS language, p.prosrc, p.probin, p.prosqlbody IS NOT NULL AS has_sql_body,
       p.procost, p.prorows, coalesce(p.proconfig, '{}'::pg_catalog.text[]) AS config, p.proargmodes IS NOT NULL AS has_modes,
       coalesce(p.proargnames, '{}'::pg_catalog.text[]) AS argnames, p.prorettype::pg_catalog.int8 AS rettype,
       ARRAY(SELECT t.oid::pg_catalog.int8 FROM pg_catalog.unnest(p.proargtypes::pg_catalog.oid[]) WITH ORDINALITY a (o, i)
               JOIN pg_catalog.pg_type t ON t.oid = a.o ORDER BY a.i) AS argtypes,
       p.proowner = (SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = CURRENT_USER) AS mine
  FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_language l ON l.oid = p.prolang
 WHERE p.pronamespace = (SELECT n.oid FROM pg_catalog.pg_namespace n WHERE n.nspname = $1)
   AND p.proname = ANY ($2::pg_catalog.name[])
"""
_TYPES_SQL = """
SELECT typname::pg_catalog.text AS name, oid::pg_catalog.int8 AS oid FROM pg_catalog.pg_type
 WHERE typnamespace = 'pg_catalog'::pg_catalog.regnamespace AND typname = ANY ($1::pg_catalog.name[])
"""
#: What depends on a listed function. A view's query (pg_rewrite) and a function's SQL-standard body are not evaluated
#: when created and are left alone, as the parser leaves them; a function's parameter default is not.
_DEPENDENTS_SQL = """
SELECT d.classid::pg_catalog.regclass::pg_catalog.text AS class, p.proname::pg_catalog.text AS function,
       d.deptype::pg_catalog.text AS deptype, n.nspname::pg_catalog.text AS schema, c.relname::pg_catalog.text AS "table",
       k.conname::pg_catalog.text AS constraint, k.contype::pg_catalog.text AS contype, k.convalidated, k.conislocal,
       k.coninhcount, k.connoinherit, pg_catalog.pg_get_constraintdef(k.oid) AS def,
       (SELECT pg_catalog.count(*) FROM pg_catalog.pg_depend o WHERE o.classid = d.classid AND o.objid = d.objid
           AND o.refclassid = 'pg_catalog.pg_operator'::pg_catalog.regclass) AS operators
  FROM pg_catalog.pg_depend d
  JOIN pg_catalog.pg_proc p ON p.oid = d.refobjid
  LEFT JOIN pg_catalog.pg_constraint k ON d.classid = 'pg_catalog.pg_constraint'::pg_catalog.regclass AND k.oid = d.objid
  LEFT JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
  LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
 WHERE d.refclassid = 'pg_catalog.pg_proc'::pg_catalog.regclass AND d.refobjid = ANY ($1::pg_catalog.oid[])
   AND d.classid <> 'pg_catalog.pg_rewrite'::pg_catalog.regclass
   AND NOT (d.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass
            AND EXISTS (SELECT 1 FROM pg_catalog.pg_proc f WHERE f.oid = d.objid AND f.prosqlbody IS NOT NULL AND f.pronargdefaults = 0))
"""
#: What a listed body could pick INSTEAD of a pg_catalog function, operator or cast. By what it is and where, never by
#: its owner (a range type's constructors are not the creating role's); an extension's members are the admin's.
_STAND_INS_SQL = """
WITH members AS (SELECT classid, objid FROM pg_catalog.pg_depend WHERE deptype = 'e')
SELECT 'function ' || p.proname::pg_catalog.text AS what FROM pg_catalog.pg_proc p
  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
   AND EXISTS (SELECT 1 FROM pg_catalog.pg_proc b WHERE b.proname = p.proname
                  AND b.pronamespace = 'pg_catalog'::pg_catalog.regnamespace)
   AND ('pg_catalog.pg_proc'::pg_catalog.regclass, p.oid) NOT IN (SELECT classid, objid FROM members)
UNION
SELECT 'operator ' || o.oprname::pg_catalog.text FROM pg_catalog.pg_operator o
 WHERE o.oprnamespace <> 'pg_catalog'::pg_catalog.regnamespace
   AND ('pg_catalog.pg_operator'::pg_catalog.regclass, o.oid) NOT IN (SELECT classid, objid FROM members)
UNION
-- 16384 is the first OID that is not initdb's; a range type makes its own cast to its multirange (deptype i)
SELECT 'cast ' || pg_catalog.format_type(k.castsource, NULL) FROM pg_catalog.pg_cast k
 WHERE k.oid::pg_catalog.int8 >= 16384
   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_catalog.pg_cast'::pg_catalog.regclass
                      AND d.objid = k.oid AND d.deptype IN ('e', 'i'))
 ORDER BY 1
"""
_VOLATILITY = {"immutable": "i", "stable": "s", "volatile": "v"}
_PARALLEL = {"safe": "s", "restricted": "r", "unsafe": "u"}


def _row_matches(row, listed: Listed, d: Definition, types: Mapping[str, int]) -> bool:
    return (
        row["mine"] and row["kind"] == "f" and not row["prosecdef"] and not row["proleakproof"] and not row["proretset"]
        and row["pronargdefaults"] == 0 and row["variadic"] == 0 and row["support"] == 0 and row["probin"] is None
        and not row["has_sql_body"] and not row["has_modes"]
        and row["volatility"] == _VOLATILITY[d.volatility] and row["proisstrict"] is d.strict
        and row["parallel"] == _PARALLEL[d.parallel] and row["language"] == d.language
        and tuple(row["config"]) == d.config and row["procost"] == 100 and row["prorows"] == 0
        and tuple(row["argnames"]) == tuple(n for n, _ in listed.arguments)
        and tuple(row["argtypes"]) == tuple(types[t] for _, t in listed.arguments)
        and row["rettype"] == types[listed.returns]
        and hashlib.sha256(row["prosrc"].encode("utf-8")).hexdigest() == d.body_sha256)


async def catalog_refusal(conn, plan: Plan, *, timeout: float) -> Optional[str]:
    """What the catalogs show that the parser did not accept, or None. Runs under the apply's own search_path."""
    rows = await conn.fetch(_FUNCTIONS_SQL, SCHEMA, list(FUNCTIONS), timeout=timeout)
    definitions = dict(plan.definitions)
    if sorted(r["name"] for r in rows) != sorted(definitions):  # an overload is a second row of the name
        return "the listed migration functions in the catalog are not the ones the dump defines"
    if not rows:
        return None
    names = {t for listed in FUNCTIONS.values() for t in (listed.returns, *(a for _, a in listed.arguments))}
    types = {r["name"]: r["oid"] for r in await conn.fetch(_TYPES_SQL, sorted(names), timeout=timeout)}
    for row in rows:
        if not _row_matches(row, FUNCTIONS[row["name"]], definitions[row["name"]], types):
            return "a listed migration function is not its reviewed definition in the catalog (%s)" % row["name"]
    found = set()
    for row in await conn.fetch(_DEPENDENTS_SQL, [r["oid"] for r in rows], timeout=timeout):
        key = (row["table"], row["constraint"])
        if row["schema"] != SCHEMA or key not in plan.checks or row["function"] not in CHECKS[key].functions or row["contype"] != "c":
            return "something other than its listed CHECK depends on a listed migration function (%s)" % row["function"]
        if row["deptype"] != "n" or row["convalidated"] or not row["conislocal"] or row["coninhcount"] or row["connoinherit"]:
            return "a listed CHECK is not a NOT VALID one of its own table (%s)" % row["constraint"]
        if row["def"] != CHECKS[key].expression:
            return "a listed CHECK is not its reviewed expression in the catalog (%s)" % row["constraint"]
        if row["operators"]:
            return "a listed CHECK uses an operator that is not pg_catalog's (%s)" % row["constraint"]
        found.add(key)
    if found != set(plan.checks):
        return "a listed CHECK the dump adds is not in the catalog"
    found = [r["what"] for r in await conn.fetch(_STAND_INS_SQL, timeout=timeout)]
    if found:
        return "the database holds something a listed body could pick instead of pg_catalog's (%s)" % ", ".join(found[:5])
    return None
