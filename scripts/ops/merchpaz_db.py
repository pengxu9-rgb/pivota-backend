"""Workflow-only job for the reviewed 345 transaction and a separate read-only verification.

The caller checks the protected merge, one-off gate and serving images. This job accepts
no SQL, file, connection or timeout arguments. It never runs 318, backfills or rolls back
a previously committed schema change.
"""

import hashlib
import os
from pathlib import Path
import re
import sys

import psycopg2


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "db/migrations/345_shopify_selected_us_url.sql.disabled"
INSPECTION = Path(__file__).with_name("merchpaz_inspect.sql")
MIGRATION_SHA = "4de44d29bf41958ba4e118a29bcfbb15db298428413a696ea4ca3f454a5c323f"
INSPECTION_SHA = "2c1a718746554d18e745d7b40c794614092c962fbf17e75b2347e944c2c2517c"


def _require(condition):
    if not condition:
        raise ValueError("345 precondition failed")


def _request(argv):
    mode, sha = argv
    _require(mode in ("migrate", "verify") and re.fullmatch(r"[0-9a-f]{40}", sha))
    _require(os.environ["PIVOTA_ENV"] == "production" and not os.getenv("K_SERVICE"))
    job = os.environ["CLOUD_RUN_JOB"]
    _require(re.fullmatch(r"merchpaz-345-[0-9]+-[0-9]+", job))
    _require(re.fullmatch(job + "-[a-z0-9]+", os.environ["CLOUD_RUN_EXECUTION"]))
    _require(os.environ["CLOUD_RUN_TASK_INDEX"] == "0" and os.environ["CLOUD_RUN_TASK_COUNT"] == "1")
    _require(os.environ["CLOUD_RUN_TASK_ATTEMPT"] == "0")
    _require((ROOT / ".image_commit_sha").read_text(encoding="ascii") == sha)

    # The release workflow validates the parent and the marker-only merge. Bind
    # this invocation to its canonical marker inside the exact same image.
    marker = ROOT / "scripts/ops/merchpaz-request.json"
    _require(not marker.is_symlink() and marker.is_file() and marker.stat().st_size <= 256)
    match = re.fullmatch(
        rb'\{"action":"(migrate-345|verify-345|preview)","base":"([0-9a-f]{40})","trial":"original-20261226"\}\n',
        marker.read_bytes(),
    )
    _require(match is not None and match[2] not in (sha.encode("ascii"), b"0" * 40))
    _require((match[1] == b"migrate-345") == (mode == "migrate"))
    return mode


def _pinned(path, digest):
    data = path.read_bytes()
    _require(hashlib.sha256(data).hexdigest() == digest)
    return data.decode("utf-8")


def _inspect(cur, sql, expected):
    cur.execute(sql)
    [(base, unfiltered, shape, drained, total, proofs)] = cur.fetchall()
    _require(base is True and unfiltered is True and shape == expected and drained is True)
    _require(type(total) is int and total >= 0 and type(proofs) is int and proofs == 0)
    return total


def _transaction(conn, mode):
    _require(mode in ("migrate", "verify") and conn.autocommit is False)
    inspect = _pinned(INSPECTION, INSPECTION_SHA)
    migration = _pinned(MIGRATION, MIGRATION_SHA)
    conn.set_session(readonly=mode == "verify", isolation_level="READ COMMITTED")
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        cur.execute("SET LOCAL row_security = off")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
        if mode == "verify":
            _inspect(cur, inspect, "expected")
            return

        cur.execute("SELECT pg_try_advisory_xact_lock(318, 345)")
        _require(cur.fetchall() == [(True,)])
        # Cheap refusal before blocking any writers. Never wait behind a purchase.
        before = _inspect(cur, inspect, "absent")
        cur.execute("LOCK TABLE public.a2a_rail_purchases, public.reap_agentic_purchases IN SHARE MODE NOWAIT")
        cur.execute("LOCK TABLE public.a2a_shopify_link_evidence IN ACCESS EXCLUSIVE MODE NOWAIT")
        _require(_inspect(cur, inspect, "absent") == before)
        cur.execute(migration)
        _require(_inspect(cur, inspect, "expected") == before)


def main(argv):
    try:
        mode = _request(argv)
        url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
        _require(url.startswith(("postgresql://", "postgres://")))
        conn = psycopg2.connect(url, connect_timeout=5, application_name="merchpaz-345")
        try:
            _transaction(conn, mode)
        finally:
            conn.close()
    except Exception:
        # Server diagnostics may include complete purchase rows or connection details.
        print("MERCHPAZ_345_HOLD", flush=True)
        return 1
    print(f"MERCHPAZ_345_{mode.upper()}_DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
