"""Every statement on shop_login_otps names the channel it means.

The table holds codes (channel "email") and, since services/signin_attempt_limit.py, one row per counted password
guess ("password", "portal", "pwset"). A reader that forgets the channel would take a guess for a code, or count one as the
other. This reads the repository's own source, so a statement added later cannot forget.

What counts as naming the channel: `channel = <literal or bind>` or `channel IN (<literals or binds>)`, right after
WHERE or AND, outside CASE, FILTER and ORDER BY. A test of the channel anywhere else (a select list, a join's ON, an
ORDER BY) does not filter rows, so it does not count. A statement may not be built at run time (+, %, .format, an
f-string) unless it is one of those listed by name, and the table's name may not be split.

What this does NOT read: SQL in a variable assembled outside one literal, a raw driver connection, or a statement in a
file that is not in _FILES. The file list is what covers those: any file that names the table fails this test until it
is read and named.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SKIP = {"tests", ".git", ".venv", "venv", "node_modules", "__pycache__", "worktrees", ".claude"}
_USE = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE|ONLY|TRUNCATE|USING)\s+(?:public\.)?\"?shop_login_otps\b", re.I)
_NAME = re.compile(r"shop_login_otps", re.I)
#: What would let a statement past its own filter, or change a row's channel.
_LOOSE = re.compile(r"\bOR\b|--|/\*|\bSET\b(?:(?!\bWHERE\b)[\s\S])*\bchannel\s*=|\bTRUNCATE\b|\bUSING\b|\bNOT\s+IN\b|\bchannel\s*(?:<>|!=)", re.I)
_VALUE = r"(?:'[a-z]+'|:\w+|CAST\(:\w+\s+AS\s+varchar\))"
_FILTER = re.compile(rf"(?:\bWHERE|\bAND)\s+channel\s*(?:=\s*{_VALUE}|IN\s*\(\s*{_VALUE}(?:\s*,\s*{_VALUE})*\s*\))", re.I)
#: Where a channel test filters nothing: removed before the filters are counted.
_NOT_A_FILTER = [re.compile(p, re.I) for p in (r"\bCASE\b[\s\S]*?\bEND\b", r"\bFILTER\s*\([^)]*\)", r"\bORDER\s+BY\b[^)]*")]
#: Pieces of the name, as a split name would leave them.
_PIECE = re.compile(r"shop_login(?!_otps)|(?<!shop_)login_otps|^_?otps\b|\bshop_login_?o?t?p?$", re.I)
_INSERT = re.compile(r"INSERT\s+INTO\s+shop_login_otps\s*\(\s*channel\s*,", re.I)

#: Where the table may be named at all, and why.
_FILES = {
    "db/accounts.py": "the table, and the codes' statements",
    "services/signin_attempt_limit.py": "the counted password guesses",
    "main.py": "metadata.create_all",
    "jobs/sandbox_catalog_copy.py": "the list of tables never copied",
    "utils/login_otp.py": "says what otp_code holds",
    "scripts/clear_stored_login_otps.py": "the one-off for rows stored before codes were tags",
    "scripts/ops/reap_staging_preflight.py": "the staging census and scrub: names the table in its registry; its one "
                                             "write clears contact on every channel on purpose and ends codes only "
                                             "(channel IN ('email', 'sms')); staging only (pinned below)",
}
#: The one file whose registry text and live-row entry name the table as data, not as a statement: read as names.
_NAMES_ONLY = "scripts/ops/reap_staging_preflight.py"

#: The statements that go by the SHAPE of the stored value and not by channel, each by name. Nothing else may.
_BY_SHAPE = {
    ("db/accounts.py", "_DELETE_EXPIRED_LOGIN_OTPS_SQL"): "the purge: any tagged row past its use, whatever its channel",
    ("db/accounts.py", "_DELETE_EXPIRED_LOGIN_OTPS_SQL_SQLITE"): "the same on SQLite",
    ("scripts/clear_stored_login_otps.py", "_COUNT_SQL"): "the one-off's counts: untagged rows",
    ("scripts/clear_stored_login_otps.py", "_PICK"): "the one-off's pick: untagged rows",
    ("scripts/clear_stored_login_otps.py", "_DELETE_SQL"): "the one-off's delete: untagged rows",
}
_SHAPE = re.compile(r"\botp_code\s+(?:NOT\s+)?LIKE\s+:tag\b", re.I)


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


def _filters(text: str) -> int:
    for pattern in _NOT_A_FILTER:
        text = pattern.sub(" ", text)
    return len(_FILTER.findall(text))


def _folded(node: ast.AST):
    """The string a + of string constants makes, or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded(node.left), _folded(node.right)
        return None if left is None or right is None else left + right
    return None


def _statements(source: str, names: set[str]) -> dict[str, ast.AST]:
    """The module-level assignments of those names."""
    return {t.id: node.value for node in ast.parse(source).body if isinstance(node, ast.Assign)
            for t in node.targets if isinstance(t, ast.Name) and t.id in names}


def problems(source: str, *, defines: bool = False, lists: bool = False,
             by_shape: frozenset[str] = frozenset(), names_only: bool = False) -> list[str]:
    """`defines`: the one file where the table is made, as Table("shop_login_otps", ...). `lists`: the file that names
    it in a set of table names. `by_shape`: the statements of this file listed in _BY_SHAPE. `names_only`: the staging
    census, whose `_REGISTRY_TEXT` and Work("...", "shop_login_otps", ...) name the table as data (nothing else of it
    is skipped; its statements are built at run time from those names, and are pinned by a test of their own)."""
    tree, found = ast.parse(source), []
    skip = _docstrings(tree)
    if names_only:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_REGISTRY_TEXT"
                                                    for t in node.targets):
                skip.add(id(node.value))
            if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Work" and len(node.args) > 1
                    and getattr(node.args[1], "value", None) == "shop_login_otps"):
                skip.add(id(node.args[1]))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in by_shape for t in node.targets):
            text = _text(node.value) or ""
            if not _USE.search(text) or not _SHAPE.search(text):
                found.append(f"{node.targets[0].id} is listed as going by shape and does not")
            elif _LOOSE.search(text):
                found.append(f"a filter that can be got around: {' '.join(text.split())[:80]}")
            skip.update(id(part) for part in ast.walk(node))
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in node.values)  # its own text; what it formats in is read by itself
        if defines and isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Table" and node.args:
            skip.add(id(node.args[0]))
        if lists and isinstance(node, ast.Set):
            skip.update(id(e) for e in node.elts)
    inserts = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "insert"}
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        # SQL: every mention is a use this reads, every use names a channel, and nothing loosens it.
        text = None if id(node) in skip else _text(node)
        if text and _NAME.search(text):
            uses, named = len(_USE.findall(text)), _filters(text) + len(_INSERT.findall(text))
            short = " ".join(text.split())[:80]
            if uses != len(_NAME.findall(text)):
                found.append(f"the table is named in a way this does not read: {short}")
            elif named < uses:
                found.append(f"{uses} use(s) of the table, {named} naming a channel: {short}")
            elif _LOOSE.search(text):
                found.append(f"a filter that can be got around: {short}")
        # Built at run time: whatever is added could loosen what this read.
        if isinstance(node, ast.JoinedStr) and _NAME.search(_text(node) or "") and id(node) not in skip:
            found.append(f"a statement on the table built at run time (f-string), line {node.lineno}")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            parts = [_text(side) or "" for side in (node.left, node.right)]
            if any(_NAME.search(p) for p in parts) or _NAME.search(_folded(node) or ""):
                found.append(f"a statement on the table built at run time (+ or %), line {node.lineno}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" \
                and _NAME.search(_text(node.func.value) or ""):
            found.append(f"a statement on the table built at run time (.format), line {node.lineno}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip \
                and _PIECE.search(node.value):
            found.append(f"a piece of the table's name, line {node.lineno}")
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
        # A code is inserted as a code: shop_login_otps.insert().values(channel="email", ...), and only so.
        if isinstance(node, ast.Attribute) and node.attr == "insert" and getattr(node.value, "id", "") == "shop_login_otps":
            call = parents.get(id(node))
            values = parents.get(id(call)) if call is not None else None
            outer = parents.get(id(values)) if values is not None else None
            ok = (isinstance(call, ast.Call) and call.func is node and not call.args and not call.keywords
                  and isinstance(values, ast.Attribute) and values.attr == "values"
                  and isinstance(outer, ast.Call) and outer.func is values and not outer.args
                  and all(k.arg is not None for k in outer.keywords)
                  and [getattr(k.value, "value", None) for k in outer.keywords if k.arg == "channel"] == ["email"])
            if not ok:
                found.append(f"an insert of something else than a code, line {node.lineno}")
    return found


def _tracked(root: Path, suffixes: tuple[str, ...]) -> list[Path]:
    """The files git tracks under `root` with one of those suffixes, outside _SKIP. Tracked only: CI writes files of
    its own into the checkout (a shard manifest, say), and those are not the repository's statements."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True).stdout
    paths = [Path(name) for name in out.decode("utf-8").split("\0") if name]
    return [root / rel for rel in paths if rel.suffix in suffixes and not _SKIP.intersection(rel.parts)]


def _sources():
    for path in _tracked(ROOT, (".py",)):
        text = path.read_text("utf-8", errors="replace")
        if "shop_login_otps" in text:
            yield path.relative_to(ROOT).as_posix(), text


def test_every_statement_names_its_channel():
    seen = dict(_sources())
    assert set(seen) == set(_FILES), "a new file uses shop_login_otps: check its channel, then name it in _FILES"
    by_shape = {name: frozenset(n for f, n in _BY_SHAPE if f == name) for name in seen}
    assert {name: found for name, text in seen.items() if (found := problems(
        text, defines=name == "db/accounts.py", lists=name == "jobs/sandbox_catalog_copy.py",
        by_shape=by_shape[name], names_only=name == _NAMES_ONLY))} == {}


def test_the_statements_that_go_by_shape_exist_and_are_all_of_them():
    seen = dict(_sources())
    for name in {f for f, _ in _BY_SHAPE}:
        listed = {n for f, n in _BY_SHAPE if f == name}
        assert set(_statements(seen[name], listed)) == listed
        # without the list, exactly these are refused
        assert len([p for p in problems(seen[name], defines=name == "db/accounts.py") if "naming a channel" in p]) == len(listed)


@pytest.mark.parametrize("source", [
    'X = "DELETE FROM shop_login_otps WHERE id = :id"',                                 # listed, but not by shape
    'X = "SELECT 1"',                                                                   # listed, but not on the table
    'Y = "DELETE FROM shop_login_otps WHERE otp_code LIKE :tag"',                       # by shape, but not listed
    'def f():\n    X = "DELETE FROM shop_login_otps WHERE otp_code LIKE :tag"',         # only module-level names count
    'X = "DELETE FROM shop_login_otps WHERE otp_code LIKE :tag OR TRUE"',               # listed, and loosened
])
def test_the_list_lets_through_only_what_it_names(source):
    assert problems(source, by_shape=frozenset({"X"}))


def test_the_list_lets_through_what_it_names():
    assert problems('X = "DELETE FROM shop_login_otps WHERE otp_code LIKE :tag"', by_shape=frozenset({"X"})) == []


def test_codes_are_inserted_in_one_place():
    assert {name: text.count("shop_login_otps.insert(") for name, text in _sources() if "shop_login_otps.insert(" in text} == {
        "db/accounts.py": 1}


def test_no_other_kind_of_file_reads_the_table():
    names = _tracked(ROOT, (".sql", ".sh", ".js", ".yml", ".yaml", ".json"))
    assert len(names) > 100
    assert [p.relative_to(ROOT).as_posix() for p in names
            if "shop_login_otps" in p.read_text("utf-8", errors="replace")
            and p.relative_to(ROOT).as_posix() != ".github/workflows/postgres-dialect-gate.yml"] == []


def test_only_tracked_files_are_read(tmp_path):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "tracked.json").write_text('{"t": "shop_login_otps"}')
    (tmp_path / "tracked.py").write_text('X = "SELECT 1 FROM shop_login_otps"')
    subprocess.run([*git, "add", "tracked.json", "tracked.py"], cwd=tmp_path, check=True)
    (tmp_path / "sweep-shard-5.manifest.json").write_text('["tests/test_shop_login_otps_channel_pin.py"]')
    (tmp_path / "untracked.py").write_text('X = "SELECT 1 FROM shop_login_otps"')
    assert {p.name for p in _tracked(tmp_path, (".json", ".py"))} == {"tracked.json", "tracked.py"}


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
    # the channel tested where it filters nothing
    "Q = \"SELECT SUM(CASE WHEN channel = 'email' THEN 1 END) FROM shop_login_otps WHERE email_normalized = :e\"",
    "Q = \"SELECT COUNT(*) FILTER (WHERE channel = 'email'), COUNT(*) FROM shop_login_otps\"",
    "Q = \"SELECT id FROM shop_login_otps ORDER BY channel = 'email'\"",
    "Q = \"SELECT 1 FROM shop_users u JOIN shop_login_otps o ON u.channel = 'email'\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE o.channel = 'email'\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel = (channel)\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel IN (SELECT DISTINCT channel FROM x)\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE email_normalized = :e OR channel = 'email'\"",
    # built at run time
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel = :c\" + \" OR TRUE\"",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel = :c {x}\".format(x='OR TRUE')",
    "Q = \"SELECT 1 FROM shop_login_otps WHERE channel = :c %s\" % extra",
    "Q = f\"SELECT 1 FROM shop_login_otps WHERE channel = :c {extra}\"",
    # the name split
    "T = 'shop_login_' + 'otps'",
    "T = 'shop_' + 'login_otps'",
    "T = 'shop_login_o' + 'tps'",
    # inserts that are not a code's
    "database.execute(shop_login_otps.insert(), {'channel': 'portal'})",
    "q = shop_login_otps.insert().from_select(['channel'], s)",
    "q = shop_login_otps.insert().values({'channel': 'portal'})",
    "q = shop_login_otps.insert(values={'channel': 'portal'})",
    "q = shop_login_otps.insert().values(channel='email', **more)",
    "q = shop_login_otps.insert()",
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
    "Q = \"SELECT SUM(CASE WHEN channel = 'x' THEN 1 END) FROM shop_login_otps WHERE channel IN (CAST(:a AS varchar), :b)\"",
    "Q = \"UPDATE shop_login_otps SET n = 1 WHERE id = :id AND channel = 'email'\"",
    "K = 'login_otp:email'",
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


def test_the_staging_census_ends_codes_only_and_runs_on_staging_only():
    """What the scan above can no longer see in the staging census, pinned here instead: its one live-row entry on this
    table ends codes and never a counted guess, and the program refuses any target but staging before it connects."""
    import asyncio
    import importlib.util

    spec = importlib.util.spec_from_file_location("staging_preflight_pin", ROOT / _NAMES_ONLY)
    preflight = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preflight)
    work = [w for w in preflight.WORK if w.table == "shop_login_otps"]
    assert len(work) == 1 and work[0].predicate == "channel IN ('email', 'sms') AND consumed_at IS NULL", work
    assert [column for column, _ in work[0].sets] == ["consumed_at"]
    connected = []

    async def connect(**_kw):
        connected.append(1)
        raise AssertionError("it connected")

    async def staging() -> str:
        return preflight.STAGING_PROJECT  # every other check passes: only the environment's refuses

    from tests.sandbox_test_addresses import STAGING_DB_IP

    url = "postgresql://u:pw" + chr(64) + STAGING_DB_IP + ":5432/" + preflight.EXPECTED_DB
    target = {"EXPECTED_DB_PRIVATE_HOST": STAGING_DB_IP, "EXPECTED_DB_NAME": preflight.EXPECTED_DB}
    for env in ({**target, "PIVOTA_ENV": "production", "DATABASE_URL": url}, {**target, "DATABASE_URL": url}):
        lines: list = []
        code = asyncio.run(preflight.main(["scrub", "--apply"], env, connect=connect, project_id=staging,
                                          out=lines.append))
        assert code == preflight.EXIT_ABORT and not connected, lines
        assert any("PIVOTA_ENV" in line for line in lines), lines
    # The control: with PIVOTA_ENV=staging the same call gets as far as connecting.
    asyncio.run(preflight.main(["census"], {**target, "PIVOTA_ENV": "staging", "DATABASE_URL": url}, connect=connect,
                               project_id=staging, out=[].append))
    assert connected
    # And the census itself, on staging, would read it: the pin is about the same program the scan names.
    assert (ROOT / _NAMES_ONLY).read_text(encoding="utf-8").count("shop_login_otps") == 2
