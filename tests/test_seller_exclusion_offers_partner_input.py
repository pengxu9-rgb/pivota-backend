"""ADR-033 P4: offers.resolve's partner input (a barcode or a product URL naming the product, migration 306's
lane) never lets an excluded seller's listing or seed name the product.

The lane resolves the SUBJECT and then answers through offers.resolve's own lanes, which P4 already filters; so an
excluded seller's offers were never served here. What this adds: its listing, its seed and its seed's mirror are
not matched at all, so a barcode or URL it shares with another seller's listing resolves to that one (not to
`ambiguous`), and an excluded seller's own URL resolves to nothing.

With SELLER_EXCLUSION off every statement is byte for byte the statement main builds (the fixture was rendered from
origin/main e6c6ee76f: tests/fixtures/seller_exclusion_partner_input_flag_off_sql_v1.json). With it on, each is
that statement plus the mark, and nothing else. The behaviour on real rows is in
tests/test_seller_admission_m4_postgres.py (the partner-input tests).
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "seller_exclusion_partner_input_flag_off_sql_v1.json"
GOLDEN = json.loads(FIXTURE.read_text("utf-8"))["statements"]
MARK = "excluded_by_admission_id"
_CP_MARK = " AND cp.excluded_by_admission_id IS NULL"
_SEED_MARK = "\n                  AND external_product_seeds.excluded_by_admission_id IS NULL"
_MIRROR_MARK = ", excluded_by_admission_id"


def _statements():
    from services import offers_partner_input as o

    st = {}
    for scoped in (False, True):
        st[f"keeper(scoped={scoped})"] = o.KEEPER_SQL_TEMPLATE.format(live=o._live_listing_clause("cp", scoped=scoped))
        for n in (1, 3):
            st[f"gtin_lookup_sql({n}, scoped={scoped})"] = o.gtin_lookup_sql(n, scoped=scoped)
        for n in (0, 2):
            st[f"catalog_url_prefilter_sql(scoped={scoped}, n_pairs={n})"] = o.catalog_url_prefilter_sql(
                scoped=scoped, n_pairs=n)
    st["SEED_MIRROR_SQL"] = o.seed_mirror_sql()
    st["seed_servable_sql()"] = o.seed_servable_sql()
    st["SEED_URL_PREFILTER_SQL"] = o.SEED_URL_PREFILTER_SQL
    return st


@pytest.mark.parametrize("value", [None, "", "off", "false", "0", "no", "enforce"])
def test_switch_off_every_statement_is_mains(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SELLER_EXCLUSION", raising=False)
    else:
        monkeypatch.setenv("SELLER_EXCLUSION", value)
    now = _statements()
    assert set(now) == set(GOLDEN)
    for key in GOLDEN:
        assert now[key] == GOLDEN[key], key
        assert MARK not in now[key], key


def test_switch_on_each_statement_is_mains_plus_the_mark_and_nothing_else(monkeypatch):
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    now = _statements()
    for key, off in GOLDEN.items():
        on = now[key]
        if key == "SEED_URL_PREFILTER_SQL":
            # Candidates only: a marked seed is dropped by its mirror's mark or by seed_servable_sql.
            assert on == off
            continue
        assert MARK in on, key
        stripped = on.replace(_CP_MARK, "").replace(_SEED_MARK, "").replace(_MIRROR_MARK, "")
        assert stripped == off, key


def test_switch_on_every_listing_arm_carries_the_mark(monkeypatch):
    """The barcode lookup has two arms (the listing's own gtin and a SKU's barcode): both, before the LIMIT."""
    monkeypatch.setenv("SELLER_EXCLUSION", "on")
    from services import offers_partner_input as o

    for scoped in (False, True):
        sql = o.gtin_lookup_sql(2, scoped=scoped)
        assert sql.count(_CP_MARK) == 2
        assert sql.rindex(_CP_MARK) < sql.rindex("LIMIT")
        url = o.catalog_url_prefilter_sql(scoped=scoped, n_pairs=1)
        assert url.count(_CP_MARK) == 1 and url.index(_CP_MARK) < url.index("LIMIT")


def _mirror(**kw):
    row = {"merchant_id": "merch_a", "sync_status": "live", "suppression_reason": None, "suppressed_at": None}
    row.update(kw)
    return row


@pytest.mark.parametrize("mark, allowed", [(None, True), (7, False)])
def test_a_marked_mirror_is_not_allowed(mark, allowed):
    from services.offers_partner_input import _mirror_allowed

    row = _mirror(excluded_by_admission_id=mark)
    assert _mirror_allowed(row, merchant_scope=None, excluded=frozenset()) is allowed


def test_a_mirror_read_with_the_switch_off_carries_no_mark_and_is_allowed():
    from services.offers_partner_input import _mirror_allowed

    assert _mirror_allowed(_mirror(), merchant_scope=None, excluded=frozenset()) is True
