"""scripts/ops/count_deposit_gtin_strict.py: the read-only count for CONTENT_KEY_DEPOSIT_GTIN_STRICT.

The tally runs the real deposit gate (services.catalog_identity) with the flag off, and with the flag on
as the gate's no-barcode answer. The script prints counts only. It runs in a Cloud Run job as a file
(scripts/ops/ on sys.path, not the repo root), and closes its gate outside production or with the flag set.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ops import count_deposit_gtin_strict as count
from services.catalog_identity import make_content_key

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "ops" / "count_deposit_gtin_strict.py"
BRAND, TITLE, GTIN = "Example Brand", "Example Tint", "0012345678905"
FAMILY, FOLDED = make_content_key(BRAND, TITLE), make_content_key(BRAND, TITLE, GTIN)


def _row(ck, *, gtin=GTIN, conf=None, brand=BRAND, title=TITLE, pk="pk"):
    return {"product_key": pk, "brand": brand, "title": title, "content_key": ck, "gtin13": gtin,
            "identity_confidence": conf}


def test_the_tally_sorts_each_row_by_its_basis_today_and_with_the_flag_on(monkeypatch):
    monkeypatch.delenv(count.STRICT_FLAG, raising=False)
    t = count.tally_rows(count.new_tally(), [
        _row(FOLDED),                         # gtin basis, folded key: stays
        _row(FAMILY),                         # gtin basis today, family key: unresolved with the flag on
        _row(FAMILY, conf=0.95),              # ... identity_high_conf with the flag on (still depositable)
        _row(FAMILY, conf=0.2),               # ... unresolved
        _row(FAMILY, gtin=""),                # no barcode: not gtin today
        _row(FAMILY, brand=None, title=None),  # no brand/title: gtin today, cannot be checked: loses it
    ])
    assert t["rows_read"] == 6
    assert (t["gtin_basis_today"], t["not_gtin_basis_today"], t["stays_gtin"]) == (5, 1, 1)
    assert t["loses_gtin"] == {"identity_high_conf": 1, "reviewed": 0, "unresolved": 3}
    assert (t["loses_gtin_total"], t["loses_gtin_still_depositable"]) == (4, 1)


def test_the_output_holds_counts_only():
    t = count.tally_rows(count.new_tally(), [_row(FAMILY, pk="secret-key"), _row(FOLDED, pk="other")])
    text = json.dumps(t)
    for leak in ("secret-key", "other", BRAND, TITLE, GTIN, FAMILY, FOLDED):
        assert leak not in text, leak
    flat = [v for v in t.values() if not isinstance(v, dict)] + list(t["loses_gtin"].values())
    assert all(isinstance(v, int) for v in flat)


def _run_file(tmp_path, **env_overrides):
    env = {k: v for k, v in os.environ.items() if k not in ("PIVOTA_ENV", "PYTHONPATH", count.STRICT_FLAG,
                                                             "DATABASE_URL")}
    env.update(env_overrides)
    return subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True,
                          timeout=120)


def test_it_runs_as_a_file_and_closes_its_gate_outside_production(tmp_path):
    proc = _run_file(tmp_path)
    assert "ModuleNotFoundError" not in proc.stderr, proc.stderr
    assert proc.returncode == 3 and proc.stdout.startswith("GATE_CLOSED PIVOTA_ENV is not production"), proc.stdout


def test_it_closes_its_gate_when_the_flag_is_set(tmp_path):
    proc = _run_file(tmp_path, PIVOTA_ENV="production", CONTENT_KEY_DEPOSIT_GTIN_STRICT="1")
    assert proc.returncode == 3 and "CONTENT_KEY_DEPOSIT_GTIN_STRICT is set" in proc.stdout, proc.stdout


def test_it_closes_its_gate_without_a_database_url(tmp_path):
    proc = _run_file(tmp_path, PIVOTA_ENV="production")
    assert proc.returncode == 3 and "DATABASE_URL missing" in proc.stdout, proc.stdout


def test_the_file_has_no_at_sign():
    assert "@" not in SCRIPT.read_text()
