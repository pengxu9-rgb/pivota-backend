"""Every statement on shop_login_otps names the channel it means.

The table holds codes (channel "email") and, since services/signin_attempt_limit.py, one row per counted password
guess ("password", "pwset"). A reader that forgets the channel would take a guess for a code, or count one as the
other. This reads the repository's own source, so a statement added later cannot forget.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SKIP = {"tests", ".git", ".venv", "venv", "node_modules", "__pycache__", "worktrees", ".claude"}
_USE = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE|ONLY|TRUNCATE|USING)\s+(?:public\.)?\"?shop_login_otps\b", re.I)
_NAME = re.compile(r"shop_login_otps", re.I)
#: What would let a statement past its own filter, or change a row's channel.
_LOOSE = re.compile(r"\bOR\b|--|/\*|\bSET\b(?:(?!\bWHERE\b)[\s\S])*\bchannel\s*=|\bTRUNCATE\b|\bUSING\b|\bNOT\s+IN\b|\bchannel\s*(?:<>|!=)", re.I)
_FILTER = re.compile(r"\bchannel\s*(?:=|IN\b)\s*(?:'|:|CAST\(:|\()", re.I)
_INSERT = re.compile(r"INSERT\s+INTO\s+shop_login_otps\s*\(\s*channel\s*,", re.I)

#: Where the table may be named at all, and why.
_FILES = {
    "db/accounts.py": "the table, and the codes' statements",
    "services/signin_attempt_limit.py": "the counted password guesses",
    "main.py": "metadata.create_all",
    "jobs/sandbox_catalog_copy.py": "the list of tables never copied",
}


def _text(node: ast.AST):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
    return None


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body:
            if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def problems(source: str, *, defines: bool = False, lists: bool = False) -> list[str]:
    """`defines`: the one file where the table is made, as Table("shop_login_otps", ...). `lists`: the file that names
    it in a set of table names."""
    tree, found = ast.parse(source), []
    skip = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in node.values)  # its own text; what it formats in is read by itself
        if defines and isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Table" and node.args:
            skip.add(id(node.args[0]))
        if lists and isinstance(node, ast.Set):
            skip.update(id(e) for e in node.elts)
    inserts = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "insert"}
    for node in ast.walk(tree):
        # SQL: every mention is a use this reads, every use names a channel, and nothing loosens it.
        text = None if id(node) in skip else _text(node)
        if text and _NAME.search(text):
            uses, named = len(_USE.findall(text)), len(_FILTER.findall(text)) + len(_INSERT.findall(text))
            short = " ".join(text.split())[:80]
            if uses != len(_NAME.findall(text)):
                found.append(f"the table is named in a way this does not read: {short}")
            elif named < uses:
                found.append(f"{uses} use(s) of the table, {named} naming a channel: {short}")
            elif _LOOSE.search(text):
                found.append(f"a filter that can be got around: {short}")
        # Python: the table object is only imported, defined, and inserted into. A select, update, delete, alias or
        # attribute of another module could not be read for its channel here: write SQL.
        if isinstance(node, ast.Name) and node.id == "shop_login_otps" and isinstance(node.ctx, ast.Load):
            if id(node) not in inserts:
                found.append(f"shop_login_otps used other than to insert, line {node.lineno}")
        if isinstance(node, ast.Attribute) and node.attr == "shop_login_otps":
            found.append(f"shop_login_otps reached through another name, line {node.lineno}")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(a.name == "shop_login_otps" and a.asname not in (None, a.name) for a in node.names):
                found.append("shop_login_otps imported under another name")
        # A code is inserted as a code.
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "values":
            made = node.func.value
            if isinstance(made, ast.Call) and isinstance(made.func, ast.Attribute) and made.func.attr == "insert" \
                    and getattr(made.func.value, "id", "") == "shop_login_otps":
                channels = [k.value for k in node.keywords if k.arg == "channel"]
                if not (len(channels) == 1 and getattr(channels[0], "value", None) == "email"):
                    found.append("an insert of something else than a code")
    return found


def _sources():
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT)
        if not _SKIP.intersection(rel.parts):
            text = path.read_text("utf-8", errors="replace")
            if "shop_login_otps" in text:
                yield rel.as_posix(), text


def test_every_statement_names_its_channel():
    seen = dict(_sources())
    assert set(seen) == set(_FILES), "a new file uses shop_login_otps: check its channel, then name it in _FILES"
    assert {name: found for name, text in seen.items() if (found := problems(
        text, defines=name == "db/accounts.py", lists=name == "jobs/sandbox_catalog_copy.py"))} == {}


def test_codes_are_inserted_in_one_place():
    assert {name: text.count("shop_login_otps.insert(") for name, text in _sources() if "shop_login_otps.insert(" in text} == {
        "db/accounts.py": 1}


def test_no_other_kind_of_file_reads_the_table():
    names = [p for pattern in ("*.sql", "*.sh", "*.js", "*.yml", "*.yaml", "*.json") for p in ROOT.rglob(pattern)
             if not _SKIP.intersection(p.relative_to(ROOT).parts)]
    assert len(names) > 100
    assert [p.relative_to(ROOT).as_posix() for p in names
            if "shop_login_otps" in p.read_text("utf-8", errors="replace")
            and p.relative_to(ROOT).as_posix() != ".github/workflows/postgres-dialect-gate.yml"] == []


def test_the_pin_found_the_statements_it_is_about():
    text = dict(_sources())
    assert len(_USE.findall(text["db/accounts.py"])) >= 11
    assert len(_USE.findall(text["services/signin_attempt_limit.py"])) == 8


@pytest.mark.parametrize("source", [
    'Q = "SELECT * FROM shop_login_otps WHERE email_normalized = :e"',
    'Q = "SELECT COUNT(*) FROM shop_login_otps"',
    'Q = "UPDATE shop_login_otps SET attempt_count = 1 WHERE id = :id"',
    'Q = "DELETE FROM shop_login_otps WHERE id = :id"',
    'Q = "DELETE FROM public.shop_login_otps WHERE id = :id"',
    'Q = "SELECT 1 FROM x JOIN shop_login_otps o ON o.id = x.id"',
    'Q = f"SELECT * FROM shop_login_otps WHERE {where}"',
    'Q = "SELECT * FROM shop_login_otps WHERE channel = :c AND id IN (SELECT id FROM shop_login_otps)"',
    'Q = "INSERT INTO shop_login_otps (email_normalized, channel) VALUES (:e, :c)"',
    'Q = "select channel from shop_login_otps"',
    "q = shop_login_otps.select()",
    "q = shop_login_otps.update().where(1)",
    "q = shop_login_otps.c.id",
    'Q = "TRUNCATE shop_login_otps"',
    'Q = "TRUNCATE TABLE shop_login_otps"',
    "Q = \"DELETE FROM x USING shop_login_otps o WHERE o.id = x.id AND o.channel = 'email'\"",
    "Q = \"SELECT 1 FROM x, shop_login_otps o WHERE o.channel = 'email'\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel = 'email' OR TRUE\"",
    "Q = \"SELECT 1 FROM shop_login_otps -- WHERE channel = 'email'\"",
    "Q = \"SELECT 1 FROM shop_login_otps /* channel = 'email' */\"",
    "Q = \"UPDATE shop_login_otps SET channel = 'email' WHERE channel = 'portal'\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel = 'email' AND channel <> 'x'\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel NOT IN ('email') AND channel = 'x'\"",
    "q = select([shop_login_otps])",
    "q = delete(shop_login_otps)",
    "q = sqlalchemy.update(shop_login_otps).values(x=1)",
    "t = shop_login_otps",
    "t = shop_login_otps.alias()",
    "q = accounts.shop_login_otps.select()",
    "from db.accounts import shop_login_otps as t",
    "t = metadata.tables['shop_login_otps']",
    "T = 'shop_login_otps'",
    "Q = 'SELECT * FROM ' + 'shop_login_otps'",
    "Q = f\"SELECT * FROM {'shop_login_otps'}\"",
    'q = shop_login_otps.insert().values(channel="password")',
    "q = shop_login_otps.insert().values(**row)",
    'q = shop_login_otps.insert().values(channel=kind)',
    'T = Table("shop_login_otps", metadata)',
])
def test_the_pin_refuses(source):
    assert problems(source)


@pytest.mark.parametrize("source", [
    '''Q = "SELECT * FROM shop_login_otps WHERE channel = 'email' AND id = :id"''',
    'Q = "SELECT * FROM shop_login_otps WHERE channel = :channel"',
    'Q = "INSERT INTO shop_login_otps (channel, email_normalized) VALUES (:c, :e)"',
    "q = shop_login_otps.insert().values(channel='email')",
    "from db.accounts import shop_login_otps",
    "Q = 'SELECT * FROM shop_login_otps WHERE channel IN (:a, :b)'",
    '"""Rows of shop_login_otps hold codes."""',
])
def test_the_pin_accepts(source):
    assert problems(source) == []


def test_the_table_is_still_never_copied_to_the_sandbox():
    from jobs.sandbox_catalog_copy import NEVER_COPY_TABLES, never_copy

    assert "shop_login_otps" in NEVER_COPY_TABLES and never_copy("shop_login_otps")


def test_no_column_was_added():
    from db.accounts import shop_login_otps

    assert [c.name for c in shop_login_otps.columns] == [
        "id", "channel", "email_normalized", "phone", "otp_code", "ip_address", "created_at", "expires_at",
        "consumed_at", "attempt_count", "max_attempts"]
