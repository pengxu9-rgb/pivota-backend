"""Migration 307's frozen SQL and sets, pinned to the code they copy (SQLite suite; no database).

  * the seed market: the expression in seller_exclusion_seed_market is services.seed_serving.seed_row_market_sql('s')
    as generated today. A change to the generator (a market added to the registry, a currency rule) fails this test:
    the function is then replaced in a new migration, never edited in place;
  * the offer market: row_keys.offer_market_sql('p_currency'), the same way;
  * the affiliate hosts: services.outbound_warm_handoff.AFFILIATE_HOST_SUFFIXES, each its own registrable domain;
  * the seed brand paths: row_keys.SEED_BRAND_PATHS, which is the order routes/agent_api serves a seed's brand in,
    and the order the dry run's count SQL reads them in;
  * the trigger's column lists name no heartbeat column; db.sql_migrations.split_parts reads parts strictly;
  * the code copy's keys on the cases the Postgres gate also runs (tests/test_seller_admission_m2_postgres.py).
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.seller_admission import row_keys  # noqa: E402

_REPO = Path(__file__).resolve().parents[1]
MIGRATION = _REPO / "db/migrations/307_seller_exclusion_mark.sql.disabled"


def _between(label: str) -> str:
    text = MIGRATION.read_text(encoding="utf-8")
    match = re.search(rf"-- {re.escape(label)}:begin[^\n]*\n(.*?)\n\s*-- {re.escape(label)}:end", text, re.S)
    assert match, f"migration 307 has no `{label}` markers"
    return match.group(1).strip()


def test_the_seed_market_sql_is_the_generated_one_frozen():
    from services.seed_serving import seed_row_market_sql

    assert _between("seed market sql") == seed_row_market_sql("s")


def test_the_offer_market_sql_is_the_generated_one_frozen():
    assert _between("offer market sql") == row_keys.offer_market_sql("p_currency")


def test_the_affiliate_hosts_are_the_repos_list_and_each_is_its_own_key():
    from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES
    from services.seller_admission.domain import seller_registrable_domain

    spelled = re.findall(r"'([^']+)'", _between("affiliate hosts set"))
    assert spelled == list(AFFILIATE_HOST_SUFFIXES)
    assert row_keys.AFFILIATE_HOSTS == frozenset(AFFILIATE_HOST_SUFFIXES)
    for host in AFFILIATE_HOST_SUFFIXES:
        assert seller_registrable_domain(host) == host, host


def test_the_seed_brand_paths_match_the_migration_and_the_dry_run_counts():
    spelled = re.findall(r"'\{([^}]+)\}'", _between("seed brand paths"))
    assert [tuple(p.split(",")) for p in spelled] == list(row_keys.SEED_BRAND_PATHS)
    from services.seller_admission import exclusions

    for sql, form in ((exclusions._SEED_CANDIDATES_SQL_POSTGRES, r"seed_data #> '\{([^}]+)\}'\) = 'string'"),
                      (exclusions._SEED_CANDIDATES_SQL_SQLITE, r"json_type\(seed_data, '\$\.([\w.]+)'\) = 'text'")):
        paths = [tuple(p.replace(".", ",").split(",")) for p in re.findall(form, sql)]
        assert paths == list(row_keys.SEED_BRAND_PATHS), sql
        assert re.findall(r"END AS (b\d)", sql) == [f"b{i}" for i in range(len(row_keys.SEED_BRAND_PATHS))]


def test_the_seed_brand_paths_are_the_order_serving_reads_a_seeds_brand_in():
    """routes/agent_api._build_external_seed_product: `brand = (str(seed_data.get("brand") or snapshot.get(...` ."""
    tree = ast.parse((_REPO / "routes" / "agent_api.py").read_text(encoding="utf-8"))
    [fn] = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_build_external_seed_product"]
    [assign] = [n for n in ast.walk(fn) if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "brand" for t in n.targets)]
    calls = [n for n in ast.walk(assign.value) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "get" and isinstance(n.func.value, ast.Name)]
    order = []
    for call in sorted(calls, key=lambda c: (c.lineno, c.col_offset)):
        owner, key = call.func.value.id, call.args[0].value
        order.append((key,) if owner == "seed_data" else ("snapshot", key))
    assert tuple(order) == row_keys.SEED_BRAND_PATHS


def test_the_trigger_watches_no_heartbeat_column():
    text = MIGRATION.read_text(encoding="utf-8")
    lists = re.findall(r"BEFORE INSERT OR UPDATE OF (.*?)\n\s*ON public\.(\w+)", text, re.S)
    assert {table for _, table in lists} == {"external_product_seeds", "catalog_offers", "catalog_products"}
    for columns, table in lists:
        names = {c.strip() for c in columns.replace("\n", " ").split(",")}
        assert not names & {"last_crawled_at", "last_crawl_attempt_at", "last_page_read_at", "updated_at",
                            "price_checked_at", "status", "availability", "search_text"}, table
        assert "excluded_by_admission_id" in names, f"{table}: a cleared mark must be put back"


def test_307_is_hand_applied_schema_guard_exempt_and_out_of_the_boot_runner():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files

    assert is_hand_applied_migration(str(MIGRATION))
    assert MIGRATION.name.replace(".disabled", "") not in {Path(p).name for p in list_migration_files(str(_REPO))}
    assert "schema-guard-exempt:" in MIGRATION.read_text(encoding="utf-8")


def test_split_parts_reads_parts_strictly():
    from db.sql_migrations import split_parts

    assert split_parts("-- head\n-- @part a transaction\nSELECT 1;\n-- @part b autocommit\nSELECT 2; SELECT 3;") == [
        ("a", "transaction", ["SELECT 1"]), ("b", "autocommit", ["SELECT 2", "SELECT 3"])]
    for bad in ("SELECT 1;", "SELECT 0;\n-- @part a transaction\nSELECT 1;", "-- @part a later\nSELECT 1;",
                "-- @part a transaction\nSELECT 1;\n-- @part a transaction\nSELECT 2;",
                "-- @part a transaction\n-- nothing\n"):
        with pytest.raises(ValueError):
            split_parts(bad)


@pytest.mark.parametrize("cands, expected", [
    (["https://www.ExampleStore.test:8443/p?x=1"], "examplestore.test"),
    (["", None, "examplestore.test."], "examplestore.test"),
    (["https://click.linksynergy.com/x", "https://shop.example.co.uk/p"], "example.co.uk"),
    (["https://www.awin1.com/c"], None),
    (["myshopify.com", "tenant.myshopify.com"], "tenant.myshopify.com"),
    (["192.0.2.1", "localhost"], None),
])
def test_the_domain_key_takes_the_first_registrable_non_affiliate_candidate(cands, expected):
    assert row_keys.row_domain_key(cands) == expected


def test_the_seed_brand_is_the_first_non_empty_string():
    assert row_keys.seed_row_brand({"brand": "", "snapshot": {"brand": "S"}, "vendor": "V"}) == "S"
    assert row_keys.seed_row_brand({"brand": 5, "vendor": ["x"], "manufacturer": "M"}) == "M"
    assert row_keys.seed_row_brand('{"vendor": "V"}') == "V"
    assert row_keys.seed_row_brand({"snapshot": '{"brand": "in a string"}'}) is None
    assert row_keys.seed_row_brand({"product": {"brand": "not read"}}) is None
    assert row_keys.seed_row_brand(None) is None


def test_the_markets_come_from_currencies():
    assert row_keys.seed_row_market("SGD", {}) == "SG"
    assert row_keys.seed_row_market("AUD", {}) is None, "an acquisition market is never a seed's"
    assert row_keys.seed_row_market("USD", {"snapshot": {"price_currency": "SGD"}}) is None, "they disagree"
    assert row_keys.offer_row_market(" sgd ") == "SG"
    assert row_keys.offer_row_market("AUD") == "AU"
    assert row_keys.offer_row_market("EUR") is None, "several markets price in it"


def test_the_lookup_copy():
    records = [
        {"id": 7, "selling_domain": "examplestore.test", "brand_key": "*", "market": "*", "covered_merchant_ids": "{}"},
        {"id": 3, "selling_domain": "examplestore.test", "brand_key": "brand alpha", "market": "*",
         "covered_merchant_ids": "{}"},
        {"id": 9, "selling_domain": "merchantonly.test", "brand_key": "*", "market": "*",
         "covered_merchant_ids": "{merch_a,merch_b}"},
    ]
    assert row_keys.exclusion_for_row(records, "examplestore.test", "Brand Alpha Inc.", None, None) == 3
    assert row_keys.exclusion_for_row(records, "examplestore.test", "Brand Beta", "US", None) == 7
    assert row_keys.exclusion_for_row(records, None, None, None, "merch_b") == 9
    assert row_keys.exclusion_for_row(records, "otherstore.test", None, None, "merch_b") is None, \
        "a row with a domain is never looked up by merchant id"
