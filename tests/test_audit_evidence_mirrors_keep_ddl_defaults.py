"""db/audit_evidence.py's SQLAlchemy tables mirror its own DDL, defaults included.

The tables live in the shared `db.database.metadata`. Any process that has imported
db.audit_evidence and then calls `metadata.create_all(...)` builds these tables from
the mirrors, not from the module's DDL. The PG gate's test_agent_product_detail_lookup
does exactly that, and a mirror without `created_at`'s `DEFAULT NOW()` made
verification_runs reject the next insert that leaves created_at to the database
(test_bind_parameter_types_postgres, be#3077 CI).

So every column the DDL gives a DEFAULT must have a server_default in its mirror.
"""

from __future__ import annotations

import re

import db.audit_evidence as ae

_CREATE = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*)\)\s*;", re.S)
_ADD = re.compile(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+) ([^;]*);", re.S)


def _ddl_defaults() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for stmt in ae._DDL_STATEMENTS:
        text = " ".join(str(stmt).split())
        m = _CREATE.search(text)
        if m:
            table, body = m.group(1), m.group(2)
            for part in body.split(","):
                words = part.strip().split()
                if len(words) > 1 and "DEFAULT" in (w.upper() for w in words):
                    found.add((table, words[0]))
        for table, col, rest in _ADD.findall(text):
            if "DEFAULT" in rest.upper().split():
                found.add((table, col))
    return found


def test_the_ddl_has_defaults_to_check():
    # The parser must see the created_at defaults, or the test below checks nothing.
    defaults = _ddl_defaults()
    for table in ("evidence_items", "execution_routes", "readiness_findings", "action_plan_items", "verification_runs"):
        assert (table, "created_at") in defaults, table
    assert ("verification_runs", "retry_count") in defaults


def test_every_ddl_default_is_in_its_table_mirror():
    tables = {t.name: t for t in (getattr(ae, n) for n in dir(ae)) if getattr(t, "name", None) and hasattr(t, "c")}
    missing = []
    for table, col in sorted(_ddl_defaults()):
        mirror = tables.get(table)
        if mirror is None or col not in mirror.c:
            continue  # a table or column the module does not mirror cannot be created from a mirror
        if mirror.c[col].server_default is None:
            missing.append(f"{table}.{col}")
    assert missing == []
