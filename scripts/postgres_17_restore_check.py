"""Plan and judge the `Postgres 17 Restore Check` (.github/workflows/postgres-17-restore-check.yml).

The Postgres Dialect Gate runs every tests/test_*_postgres.py on postgres:15; production, staging and
the sandbox are PostgreSQL 17. This runs the modules where the server's major version decides the
answer (dump and restore, the migration runner and boot DDL, triggers, down files) on 17.

    plan      the files to run: those listed in postgres_17_restore_modules.txt, every gate file that
              names pg_dump or pg_restore, and every ADR-033 admission module (ADMISSION_GLOB; none is
              on main yet). A listed file that is gone is an error, so a rename cannot drop a module
              silently.
    versions  the server, pg_dump, pg_restore and psql must all be the wanted major; prints each.
    verify    the JUnit of the run: no failure, no error, no skip, and at least one executed test in
              every planned module; prints the count of each.

`versions` needs asyncpg (the workflow installs requirements.txt); the rest is stdlib.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

GATE_GLOB = "tests/test_*_postgres.py"
ADMISSION_GLOB = "tests/test_seller_*admission*_postgres.py"
DUMP_WORDS = re.compile(r"\bpg_(?:dump|restore)\b")
TOOLS = ("pg_dump", "pg_restore", "psql")

LIST_FILE = Path(__file__).resolve().with_name("postgres_17_restore_modules.txt")


def read_list(text: str) -> Tuple[Tuple[str, str], ...]:
    """(file, why it is here) of every line that is not blank or a comment. A line that is not
    `<file> | <why>`, a file listed twice and an empty list are errors: none may drop a module silently."""
    listed = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        file, sep, why = (part.strip() for part in line.partition("|"))
        if not (file and sep and why):
            raise ValueError(f"line {n} is not `<file> | <why>`: {line!r}")
        listed.append((file, why))
    files = [f for f, _ in listed]
    if not files or len(set(files)) != len(files):
        raise ValueError("the list is empty or names a file twice")
    return tuple(listed)


LISTED = read_list(LIST_FILE.read_text(encoding="utf-8"))


def plan(root: Path) -> List[str]:
    """Every file to run, sorted, each once. Raises ValueError naming any LISTED file that is missing."""
    gone = [f for f, _ in LISTED if not (root / f).is_file()]
    if gone:
        raise ValueError("listed module(s) not in this checkout: " + ", ".join(gone))
    files = {f for f, _ in LISTED}
    files.update(p.relative_to(root).as_posix() for p in root.glob(ADMISSION_GLOB) if p.is_file())
    files.update(p.relative_to(root).as_posix() for p in root.glob(GATE_GLOB)
                 if p.is_file() and DUMP_WORDS.search(p.read_text(encoding="utf-8")))
    return sorted(files)


def version_problems(major: int, server_num: str, tools: Dict[str, str]) -> List[str]:
    """Every reason the server (`server_version_num`) or a tool (`--version`) is not `major`."""
    problems = []
    if not server_num.isdigit() or int(server_num) // 10000 != major:
        problems.append(f"the server is not PostgreSQL {major}: server_version_num={server_num!r}")
    for name in TOOLS:
        got = re.match(rf"{name} \(PostgreSQL\) ([0-9]+)", tools.get(name, ""))
        if not got or int(got.group(1)) != major:
            problems.append(f"{name} is not {major}.x: {tools.get(name, '')!r}")
    return problems


async def _server(url: str) -> Tuple[str, str]:
    import asyncpg

    conn = await asyncpg.connect(url)
    try:
        return await conn.fetchval("SHOW server_version_num"), await conn.fetchval("SELECT version()")
    finally:
        await conn.close()


def junit_problems(junit: Path, files: Sequence[str]) -> Tuple[List[str], Dict[str, int]]:
    """(every reason the run is not a pass, tests executed per planned module)."""
    ran = {Path(f).stem: 0 for f in files}
    if not ran:
        return ["no module was planned"], ran
    try:
        cases = list(ET.parse(junit).getroot().iter("testcase"))
    except (OSError, ET.ParseError) as exc:
        return [f"could not read {junit}: {exc}"], ran
    problems: List[str] = []
    for case in cases:
        name = "%s::%s" % (case.get("classname") or "", case.get("name") or "")
        bad = [kind for kind in ("failure", "error", "skipped") if case.find(kind) is not None]
        problems += [f"{kind}: {name}" for kind in bad]
        # An exact part of the dotted classname: `test_a_postgres` must not count for `test_aa_postgres`.
        parts = (case.get("classname") or "").split(".")
        if "skipped" not in bad:
            for module in ran:
                ran[module] += module in parts
    problems += [f"executed no test: {m}" for m, n in sorted(ran.items()) if not n]
    return problems, ran


def main(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--root", default=".")
    v = sub.add_parser("versions")
    v.add_argument("--major", type=int, required=True)
    v.add_argument("--bin", required=True, help="directory of pg_dump, pg_restore and psql")
    j = sub.add_parser("verify")
    j.add_argument("--root", default=".")
    j.add_argument("--junit", required=True)
    args = ap.parse_args(argv)

    if args.cmd == "versions":
        num, text = asyncio.run(_server(os.environ["DATABASE_URL"]))
        tools = {}
        for name in TOOLS:
            try:
                tools[name] = subprocess.run([os.path.join(args.bin, name), "--version"], capture_output=True,
                                             text=True, timeout=10).stdout.strip()
            except (OSError, subprocess.SubprocessError) as exc:
                tools[name] = str(exc)
        print(f"server_version_num={num}\nserver: {text}")
        for name in TOOLS:
            print(f"client: {tools[name]}")
        problems = version_problems(args.major, num, tools)
    else:
        try:
            files = plan(Path(args.root))
        except ValueError as exc:
            print(f"::error::{exc}", file=sys.stderr)
            return 1
        if args.cmd == "plan":
            print("\n".join(files))
            return 0
        problems, ran = junit_problems(Path(args.junit), files)
        for module, n in sorted(ran.items()):
            print(f"{n:5d}  {module}")
        print(f"modules={len(ran)} tests={sum(ran.values())} problems={len(problems)}")
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
