"""Plan and judge the `Postgres 17 Restore Check` (.github/workflows/postgres-17-restore-check.yml).

The Postgres Dialect Gate runs every tests/test_*_postgres.py on postgres:15; production, staging and
the sandbox are PostgreSQL 17. This runs the modules where the server's major version decides the
answer (dump and restore, the migration runner and boot DDL, triggers, down files) on 17.

    plan      the files to run: LISTED below, every gate file that names pg_dump or pg_restore, and
              every ADR-033 admission module (ADMISSION_GLOB; none is on main yet). A LISTED file that
              is gone is an error, so a rename cannot drop a module silently.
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

#: (file, why it is here). Keep it short: a module earns a line when a server major could change its answer.
LISTED: Tuple[Tuple[str, str], ...] = (
    # dump, restore, copy
    ("tests/test_sandbox_schema_apply_postgres.py", "real pg_dump of one database restored into another, dumps compared"),
    ("tests/test_sandbox_catalog_copy_postgres.py", "rows, sequences and locks of an export and its import"),
    ("tests/test_sandbox_catalog_export_role_postgres.py", "the export role's grants; its large-object checks exist on 17 only"),
    # the migration runner and the boot's DDL
    ("tests/test_sql_migrations_runner_postgres.py", "the db/migrations runner: transactions, CONCURRENTLY, ledger"),
    ("tests/test_startup_ddl_race_postgres.py", "first boot on an empty database; the race was seen on 17"),
    ("tests/test_schema_guard_boot_ddl_lock_postgres.py", "boot DDL: guards read the catalog, heals rebuild what the bare DDL built"),
    ("tests/test_schema_guard_boot_lock_postgres.py", "boot column heals and their lock_timeout"),
    ("tests/test_schema_guard_reap_audit_tables_postgres.py", "self-heal of the audit tables when a neighbouring statement fails"),
    # triggers
    ("tests/test_a2a_rail_decline_close_postgres.py", "296 up and down; pg_trigger state, append-only audit"),
    ("tests/test_offer_price_checked_at_postgres.py", "246's trigger, and the boot heal that installs the same one"),
    ("tests/test_catalog_products_own_name_norm_postgres.py", "260's trigger and its pg_trgm index"),
    ("tests/test_drain_structured_image_gallery_postgres.py", "138's content-change trigger under the real upserts"),
    ("tests/test_gmv_rollup_stale_day_sweep_postgres.py", "the production updated_at trigger; 237 up and down"),
    # up and down files
    ("tests/test_deal_lane_storage_postgres.py", "275 and 276 up and down, against create_all"),
    ("tests/test_shop_account_links_storage_postgres.py", "277 up and down, against create_all"),
    ("tests/test_admin_merchant_is_test_postgres.py", "282 up and down, and the boot heal"),
    ("tests/test_agent_pdp_view_market_prices_postgres.py", "the market price columns' down file"),
    ("tests/test_catalog_products_category_path_index_postgres.py", "243 up, down and again; the planner serves its index"),
    ("tests/test_intake_identity_barcode_lookup_postgres.py", "262's partial index up, down and again"),
)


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
