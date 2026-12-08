"""Apply a hand-applied migration cut into parts (`-- @part <name> <mode>`), each part in its declared mode.

The one-off runner for files such as db/migrations/307_seller_exclusion_mark.sql.disabled and its down file. A
file in parts must not be sent whole, or as autocommit statements because it holds CREATE INDEX CONCURRENTLY: then
every `SET LOCAL lock_timeout` in it is a no-op and an ACCESS EXCLUSIVE wait is unbounded. This runner reads the
parts with db.sql_migrations.split_parts and runs:

  transaction  the part's statements in ONE transaction, after the runner's own `SET LOCAL lock_timeout` (the part
               may set it again) and `SET LOCAL statement_timeout`; a part with a VALIDATE CONSTRAINT gets no
               statement timeout (its scan takes as long as the table). A failure rolls the part back.
  autocommit   statement by statement outside any transaction, with no statement or lock timeout for the session
               (a CREATE INDEX CONCURRENTLY cut short leaves an INVALID index; the file's last part checks for one).

DRY RUN BY DEFAULT: it prints each part, its mode, its statements' first words and the timeouts it would set, and
connects to nothing. With --apply it connects to DATABASE_URL and runs the parts in file order. A failed part stops
the run: the parts before it stay applied, the failed one is rolled back (or, autocommit, stopped at the failing
statement), and the last line names it with the command that resumes from it (--from-part). Every part of 307 and
its down file can run again, so a resume may also start earlier. --only runs just the named parts (repeatable), for
instance 307's grants and verification after a new writing role appears.

    scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/307_seller_exclusion_mark.sql.disabled
    scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/307_seller_exclusion_mark.sql.disabled --apply
    ... --apply --from-part 2b-offers-validate
    ... --apply --only 5-grants --only 7-verify

THE SERVER'S NOTICES are printed for each part (`NOTICE <part>: ...`) and kept in the summary: a GRANT the
applying role holds no grant option for is only a WARNING, and it must not be lost.

Exit 0 when every part ran (or on a dry run), 1 when a part failed, 2 on a usage error (no parts, an unknown part).
The last line is `PARTED_MIGRATION_DONE <json>` (DONE_MARKER for scripts/ops/run_oneoff_job.sh).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from db.sql_migrations import split_parts  # noqa: E402

DEFAULT_LOCK_TIMEOUT = "3s"
DEFAULT_STATEMENT_TIMEOUT = "60s"
_VALIDATE = re.compile(r"\bVALIDATE\s+CONSTRAINT\b", re.IGNORECASE)
_DURATION = re.compile(r"^[0-9]+(ms|s|min)?$")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


def part_settings(mode: str, statements: Sequence[str], *, lock_timeout: str, statement_timeout: str) -> List[str]:
    """The SET statements the runner sends before a part's own."""
    if mode == "autocommit":
        return ["SET statement_timeout = 0", "SET lock_timeout = 0"]
    validate = any(_VALIDATE.search(s) for s in statements)
    return [f"SET LOCAL lock_timeout = '{lock_timeout}'",
            "SET LOCAL statement_timeout = 0" if validate else f"SET LOCAL statement_timeout = '{statement_timeout}'"]


def select_parts(parts: List[Tuple[str, str, List[str]]], *, from_part: Optional[str],
                 only: Sequence[str]) -> List[Tuple[str, str, List[str]]]:
    names = [name for name, _, _ in parts]
    for wanted in ([from_part] if from_part else []) + list(only):
        if wanted not in names:
            raise ValueError(f"no part named {wanted!r}; the parts are {names}")
    if only:
        return [p for p in parts if p[0] in set(only)]
    if from_part:
        return parts[names.index(from_part):]
    return parts


def _first_words(statement: str) -> str:
    lines = [ln for ln in statement.splitlines() if ln.strip() and not ln.strip().startswith("--")]
    return " ".join(" ".join(lines).split()[:6])


def _connect(url: str):
    import psycopg2

    conn = psycopg2.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    conn.autocommit = True
    conn.set_client_encoding("UTF8")
    return conn


def run(argv: Optional[Sequence[str]] = None, *, out: Callable[[str], None] = print,
        url: Optional[str] = None) -> int:
    parser = argparse.ArgumentParser(prog="apply_parted_migration", description=__doc__.splitlines()[0])
    parser.add_argument("path", help="the migration (or down) file, in parts")
    parser.add_argument("--apply", action="store_true", help="connect and run the parts (default: a dry run)")
    parser.add_argument("--from-part", help="start at this part (resume after a failure)")
    parser.add_argument("--only", action="append", default=[], help="run only this part (repeatable)")
    parser.add_argument("--lock-timeout", default=DEFAULT_LOCK_TIMEOUT)
    parser.add_argument("--statement-timeout", default=DEFAULT_STATEMENT_TIMEOUT)
    args = parser.parse_args(argv)
    summary: Dict[str, Any] = {"path": args.path, "apply": args.apply, "parts": [], "status": None}

    def done(status: str, code: int, **extra: Any) -> int:
        summary.update(status=status, **extra)
        out("PARTED_MIGRATION_DONE " + json.dumps(summary, sort_keys=True))
        return code

    for value in (args.lock_timeout, args.statement_timeout):
        if not _DURATION.match(value):
            return done("usage", EXIT_USAGE, error=f"not a duration: {value!r}")
    try:
        parts = select_parts(split_parts(Path(args.path).read_text(encoding="utf-8")),
                             from_part=args.from_part, only=args.only)
    except (OSError, ValueError) as exc:
        return done("usage", EXIT_USAGE, error=str(exc))

    for name, mode, statements in parts:
        sets = part_settings(mode, statements, lock_timeout=args.lock_timeout,
                             statement_timeout=args.statement_timeout)
        out(f"PART {name} {mode}: {len(statements)} statement(s); {'; '.join(sets)}")
        for statement in statements:
            out(f"    {_first_words(statement)}")
    if not args.apply:
        summary["parts"] = [name for name, _, _ in parts]
        return done("dry_run", EXIT_OK)

    conn = _connect(url or os.environ["DATABASE_URL"])
    summary["notices"] = {}

    def flush_notices(part: str) -> None:
        notices = [n.strip() for n in conn.notices]
        del conn.notices[:]
        for notice in notices:
            out(f"NOTICE {part}: {notice}")
        if notices:
            summary["notices"][part] = notices

    try:
        for name, mode, statements in parts:
            sets = part_settings(mode, statements, lock_timeout=args.lock_timeout,
                                 statement_timeout=args.statement_timeout)
            try:
                if mode == "transaction":
                    conn.autocommit = False
                    try:
                        with conn.cursor() as cur:
                            for statement in sets + list(statements):
                                cur.execute(statement)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                    finally:
                        conn.autocommit = True
                else:
                    with conn.cursor() as cur:
                        for statement in sets:
                            cur.execute(statement)
                        for statement in statements:
                            cur.execute(statement)
                        cur.execute("RESET statement_timeout")
                        cur.execute("RESET lock_timeout")
            except Exception as exc:  # noqa: BLE001 - the part is named and the run stops
                flush_notices(name)
                error = f"{type(exc).__name__}: {str(exc).strip().splitlines()[0] if str(exc).strip() else ''}"
                out(f"PART_FAILED {name}: {error}")
                resume = f"scripts/ops/apply_parted_migration.py {args.path} --apply --from-part {name}"
                return done("failed", EXIT_FAILED, failed_part=name, error=error[:500], resume=resume)
            flush_notices(name)
            summary["parts"].append(name)
            out(f"PART_DONE {name}")
    finally:
        conn.close()
    return done("applied", EXIT_OK)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(run())
