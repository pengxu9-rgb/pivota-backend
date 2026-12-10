"""scripts/ops/index_eligible_recall_counts.py without a database: its gates, its query list, the
page comparison, and that each surface runs once with the flag off and once on (real search code is
replaced by a fake that answers by the flag). The Postgres file runs the real lane SQL."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "ops" / "index_eligible_recall_counts.py"

_spec = importlib.util.spec_from_file_location("index_eligible_recall_counts", SCRIPT)
counts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(counts)


def _item(key, *, citable=False):
    expl = {"lane": "citable_canonical", "content_key": "ck_" + key} if citable else {"content_key": "ck_" + key}
    return SimpleNamespace(match_explanation=expl, product=SimpleNamespace(product_key="pk_" + key))


# ── the job's own gates ──────────────────────────────────────────────────────────────────────────


def test_the_script_runs_as_a_file_from_another_directory_and_closes_its_gate(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("PIVOTA_ENV", "PYTHONPATH", "EXPECT_DB")}
    proc = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120)
    assert "ModuleNotFoundError" not in proc.stderr, proc.stderr
    assert proc.returncode == 3, (proc.returncode, proc.stdout, proc.stderr)
    assert proc.stdout.startswith("GATE_CLOSED "), proc.stdout


def test_no_at_sign_in_the_file():
    # run_oneoff_job.sh picks its --args delimiter from a fixed set that includes it.
    assert "@" not in SCRIPT.read_text()


@pytest.mark.parametrize(
    "env, reason",
    [
        ({"PIVOTA_ENV": "development"}, "PIVOTA_ENV"),
        ({"PIVOTA_ENV": "staging"}, "EXPECT_DB"),
        ({"PIVOTA_ENV": "staging", "EXPECT_DB": "x", "DATABASE_URL": "sqlite:///x.db"}, "Postgres"),
        ({"PIVOTA_ENV": "production", "EXPECT_DB": "x", "DATABASE_URL": "postgresql://h/x"}, "statement timeout"),
        ({"PIVOTA_ENV": "production", "EXPECT_DB": "x", "DATABASE_URL": "postgresql://h/x",
          "DB_STATEMENT_TIMEOUT_SECONDS": "nope"}, "statement timeout"),
    ],
)
def test_each_missing_precondition_closes_the_gate(monkeypatch, env, reason):
    for name in ("PIVOTA_ENV", "EXPECT_DB", "DATABASE_URL", "DB_STATEMENT_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(counts.GateClosed, match=reason):
        counts.check_env()


def test_staging_and_production_open_the_env_gate(monkeypatch):
    for env in ("staging", "production"):
        monkeypatch.setenv("PIVOTA_ENV", env)
        monkeypatch.setenv("EXPECT_DB", "the_db")
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://h/the_db")
        monkeypatch.setenv("DB_STATEMENT_TIMEOUT_SECONDS", "8")
        assert counts.check_env() == (env, "the_db")


def test_the_pool_is_made_read_only_without_dropping_its_statement_timeout():
    db = SimpleNamespace(_backend=SimpleNamespace(_options={"server_settings": {"statement_timeout": "8000"}}))
    counts.make_pool_read_only(db)
    assert db._backend._options["server_settings"] == {
        "statement_timeout": "8000", "default_transaction_read_only": "on"}
    with pytest.raises(counts.GateClosed, match="library changed"):
        counts.make_pool_read_only(SimpleNamespace())


# ── the query list ───────────────────────────────────────────────────────────────────────────────


def test_the_query_list():
    assert counts.parse_queries(None) == list(counts.DEFAULT_QUERIES)
    assert counts.parse_queries("  ;; ") == list(counts.DEFAULT_QUERIES)
    assert counts.parse_queries(" toner ; mascara;toner;") == ["toner", "mascara"]
    with pytest.raises(counts.GateClosed, match="over 200"):
        counts.parse_queries("x" * 201)
    with pytest.raises(counts.GateClosed, match="more than 50"):
        counts.parse_queries(";".join("q%d" % i for i in range(51)))
    assert len(counts.parse_queries(";".join("q%d" % i for i in range(50)))) == 50


# ── the comparison ───────────────────────────────────────────────────────────────────────────────


def test_a_citable_row_that_pushes_a_buyable_item_off_the_page_is_counted():
    off = [_item("a"), _item("b"), _item("c")]
    on = [_item("a"), _item("z", citable=True), _item("b")]
    assert counts.compare_pages(off, on) == {
        "off_total": 3, "on_total": 3, "off_citable": 0, "on_citable": 1,
        "off_buyable": 3, "on_buyable": 2, "buyable_displaced": 1,
    }


def test_reordering_alone_displaces_nothing():
    off = [_item("a"), _item("b")]
    on = [_item("b"), _item("a"), _item("z", citable=True)]
    assert counts.compare_pages(off, on)["buyable_displaced"] == 0


def test_percentile_is_nearest_rank():
    assert counts.percentile([], 50) is None
    assert counts.percentile([None, 3.0], 95) == 3.0
    vals = [float(i) for i in range(1, 21)]
    assert counts.percentile(vals, 50) == 10.0
    assert counts.percentile(vals, 95) == 19.0
    assert counts.percentile(vals, 100) == 20.0


# ── every surface, off then on ───────────────────────────────────────────────────────────────────


class _FakeDb:
    def __init__(self):
        self.savepoints = 0
        self.rolled_back = 0

    def transaction(self, **_):
        db = self

        class _Savepoint:
            async def start(self):
                db.savepoints += 1

            async def rollback(self):
                db.rolled_back += 1

        return _Savepoint()


@pytest.mark.asyncio
async def test_each_surface_runs_off_then_on_and_counts_what_the_flag_changed(monkeypatch):
    from services import pivot_query_service as pqs

    seen = []

    async def fake_search(request):
        flag = os.environ.get(counts.FLAG)
        seen.append((request.limit, request.strict_serving_mode, flag))
        if flag == "1":
            if request.limit == 7:  # the lane failed on the agent-search shape only
                pqs.logger.warning(counts.LANE_FAILED)
            return SimpleNamespace(items=[_item("a"), _item("z", citable=True)])
        return SimpleNamespace(items=[_item("a"), _item("b")])

    async def fake_citable(**kwargs):
        seen.append(("citable", kwargs["merchant_id"], os.environ.get(counts.FLAG)))
        return [{"content_key": "ck_z"}, {"content_key": "ck_y"}]

    monkeypatch.setattr(pqs, "search_pivot_catalog", fake_search)
    monkeypatch.setattr(pqs, "_fetch_citable_canonical_rows", fake_citable)
    db = _FakeDb()
    row = await counts.measure_query(db, "toner", agent_limit=7, agent_include_external=False,
                                     agent_include_incentives=False)

    assert seen == [("citable", None, "1"), (20, False, "0"), (20, False, "1"), (7, False, "0"), (7, False, "1")]
    assert db.savepoints == 5 and db.rolled_back == 5  # one savepoint per call, each rolled back
    assert row["citation_search"]["on_citable"] == 2 and row["citation_search"]["off_total"] == 0
    for surface in ("pivot_query", "agent_search"):
        assert row[surface]["off_citable"] == 0
        assert row[surface]["on_citable"] == 1
        assert row[surface]["buyable_displaced"] == 1
        assert row[surface]["error"] is None
    assert row["pivot_query"]["lane_failures"] == 0
    assert row["agent_search"]["lane_failures"] == 1
    summary = counts.summarize([row])
    assert summary["agent_search"]["lane_failures"] == 1
    assert summary["pivot_query"]["queries_with_displacement"] == 1
    assert summary["citation_search"]["citable_total"] == 2


@pytest.mark.asyncio
async def test_a_call_that_raises_is_recorded_and_the_run_goes_on(monkeypatch):
    from services import pivot_query_service as pqs

    async def boom(**_):
        raise RuntimeError("no")

    async def fine(request):
        return SimpleNamespace(items=[_item("a")])

    monkeypatch.setattr(pqs, "_fetch_citable_canonical_rows", boom)
    monkeypatch.setattr(pqs, "search_pivot_catalog", fine)
    row = await counts.measure_query(_FakeDb(), "toner", agent_limit=80, agent_include_external=True,
                                     agent_include_incentives=False)
    assert row["citation_search"]["error"] == "RuntimeError"
    assert row["pivot_query"]["error"] is None and row["pivot_query"]["off_total"] == 1
    assert counts.summarize([row])["citation_search"]["errors"] == 1


# ── what the run prints ──────────────────────────────────────────────────────────────────────────


class _FakeRunDb(_FakeDb):
    """Answers the gate's reads; the run's transaction and savepoints are the _FakeDb's."""

    async def fetch_val(self, sql):
        return {"SHOW transaction_read_only": "on", "SELECT current_database()": "the_db",
                "SHOW statement_timeout": "30s"}[sql]


@pytest.mark.asyncio
async def test_the_run_prints_whether_a_token_switch_is_set_and_never_its_value(monkeypatch):
    # Web mounts both switches from Secret Manager: a value in the job log would be a secret's value.
    from services import pivot_query_service as pqs

    marker = "zz-secret-marker-41"
    monkeypatch.setenv("CITABLE_TOKEN_MATCH", marker)
    monkeypatch.delenv("PIVOT_CANONICAL_TOKEN_MATCH", raising=False)

    async def search(request):
        return SimpleNamespace(items=[_item("a")])

    async def citable(**_):
        return []

    monkeypatch.setattr(pqs, "search_pivot_catalog", search)
    monkeypatch.setattr(pqs, "_fetch_citable_canonical_rows", citable)
    lines = []
    await counts.run(_FakeRunDb(), ["toner"], env="staging", expect_db="the_db",
                     emit=lambda line, flush=True: lines.append(line))

    assert lines[0].startswith("GATE_OPEN ") and lines[-1] == "DONE"
    assert not any(marker in line for line in lines)
    gate = json.loads(lines[0][len("GATE_OPEN "):])
    assert gate["citable_token_match_set"] is True
    assert gate["pivot_canonical_token_match_set"] is False
    assert not any(isinstance(v, str) and v == marker for v in gate.values())
