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
    lists = re.findall(r"BEFORE INSERT OR UPDATE OF (.*?)\n\s*ON (\w+)", text, re.S)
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


# ── the length guards (phase 1 P3 review) ──────────────────────────────────────────────────────────────────────

M303 = _REPO / "db/migrations/303_seller_admissions.sql"
_GUARD_EXTRACTED = ("    v := regexp_replace(v, '^.*@', '');\n",
                    "    IF length(v) > 1024 THEN\n        RETURN NULL;\n    END IF;\n"
                    "    v := regexp_replace(v, '^.*@', '');\n")
_GUARD_HOST = ("    IF left(v, 4) = 'www.' THEN\n        v := substr(v, 5);\n    END IF;\n",
               "    IF left(v, 4) = 'www.' THEN\n        v := substr(v, 5);\n    END IF;\n"
               "    IF length(v) > 253 THEN\n        RETURN NULL;\n    END IF;\n")


def _step_function(text: str) -> str:
    start = text.index("CREATE OR REPLACE FUNCTION seller_registrable_domain_step(p_value text)")
    return text[start:text.index("$fn$;", start) + len("$fn$;")]


def test_307s_registrable_domain_step_is_303s_with_exactly_the_two_length_guards():
    """307 replaces 303's function (303 may already be applied when 307 is): the same text, the two guards added: the
    extracted host capped right after it is cut from the input and before the user-info step, the reduced host at
    253. The input itself is not capped."""
    original = _step_function(M303.read_text(encoding="utf-8"))
    guarded = _step_function(_between("registrable domain step with guards"))
    assert original.count(_GUARD_EXTRACTED[0]) == 1 and original.count(_GUARD_HOST[0]) == 1
    assert guarded == original.replace(*_GUARD_EXTRACTED).replace(*_GUARD_HOST)
    assert "length(p_value)" not in guarded, "no cap on the raw input"


def test_the_length_guards_match_the_sql_numbers():
    from services.seller_admission import domain

    assert (domain.MAX_EXTRACTED_HOST_CHARS, domain.MAX_HOST_CHARS) == (1024, 253)
    assert "length(v) > 1024" in _GUARD_EXTRACTED[1] and "length(v) > 253" in _GUARD_HOST[1]


def test_the_host_reduction_is_normalize_hosts_on_the_case_file():
    """seller_host spells out brand_claim_service.normalize_host's steps (to place the guards between them): the same
    host on every case-file input."""
    import json

    from services.brand_claim_service import normalize_host
    from services.seller_admission.domain import seller_host

    cases = json.loads((_REPO / "tests/fixtures/seller_admission_key_cases_v1.json").read_text("utf-8"))["domains"]
    for case in cases:
        raw = case["raw"]
        if isinstance(raw, str):
            assert seller_host(raw) == (normalize_host(raw.strip().rstrip(".")) or None), case["name"]


def test_the_length_guards_bound_the_work_and_keep_long_urls():
    import time

    from services.seller_admission.domain import seller_registrable_domain as key

    host_253 = "x" * 249 + ".com"
    assert len(host_253) == 253 and key(host_253) == host_253
    assert key("x" * 250 + ".com") is None, "a host over 253 characters has no key"
    assert key("https://www." + host_253 + "/") == host_253, "'www.' comes off before the host is measured"
    long_url = "https://www.examplestore.test/products/" + "p" * 500_000 + "?q=" + "@" * 1000
    assert key(long_url) == "examplestore.test", "a long URL with a short host keeps its key"
    # Over 1024 as cut from the URL, though user info and port come off to a short host: no key.
    assert key("https://" + "u" * 1100 + "@examplestore.test:443/") is None, "an extracted host over 1024"
    assert key("https://" + "u" * 900 + "@examplestore.test:443/") == "examplestore.test"
    start = time.perf_counter()
    for size in (64_000, 500_000, 5_000_000):
        assert key("a" * size + ".com") is None
        assert key("https://" + "a." * (size // 2) + "com/") is None
        assert key("https://examplestore.test/" + "p" * size) == "examplestore.test"
    assert time.perf_counter() - start < 1.0, "linear: no step reads past the extracted-host guard"
