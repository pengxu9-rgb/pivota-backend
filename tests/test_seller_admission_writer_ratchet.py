"""ADR-033 S6 ("Every writer is listed"): the writer ratchet for the three tables the seller-admission
database rule guards: external_product_seeds, catalog_offers and catalog_products.

The rule rejects (in enforce mode) or logs (in report mode) a row whose seller is not admitted, so any
file that INSERTs or UPDATEs these tables is a writer the rule can trip. This module holds the exact
list of those files, per table, and fails both ways:

  * a file that writes one of the tables and is not listed fails (a new writer is reviewed against
    the rule before it reaches production);
  * a listed file that no longer writes the table fails (the list shrinks in the same change).

This is a LIST, not an allowlist of doors: ADR-011's door tripwire
(tests/test_catalog_products_writer_tripwire.py) is separate and unchanged. That one limits who may
INSERT a catalog_products row; this one records every INSERT and UPDATE of all three tables.

What is read: every TRACKED .py, .sql and .sh file (`git ls-files`; a filesystem walk only when git is
not available), outside the top-level tests/ directory. Untracked local one-offs never count, so a
laptop and CI see the same list. Migrations are their own group (MIGRATION_BASELINE): a new migration
that writes these tables is a writer too, and must still pass once the ADR-033 rule is enforced.

Each file is read three ways, and a write found in ANY of them counts (so a listed file stops counting
only when none of them finds it):

  1. the raw text;
  2. the text with SQL comments (`/* ... */` and `-- ...`) stripped inside SQL text only: in each Python
     string literal (by `tokenize`; a file it cannot read goes through a small string lexer), in .sql
     files, and in the SQL text of .sh files (heredoc bodies and `-c` / `--command` arguments; a glob
     elsewhere in a script is not a comment). Not stripped: a `--` that begins a flag (`--no-psqlrc`), a
     `--` or `/*` inside a '...' SQL literal as far as a toggle on `'` can tell, an unterminated `/*`;
  3. the text of 2 with `--word` also stripped (so `UPDATE t --note` + newline + `SET` is seen).

Stripping can therefore only ADD a match: a misread literal (E'\'', $q$...$q$, a piece that starts inside
a literal) cannot hide a write. The accepted cost: a write commented out inside a SQL string counts as
a write again (the raw text holds it), so the list may overstate. That fails closed. Each text is
whitespace-collapsed, so a statement split over lines, or a table name on the line after INSERT INTO /
UPDATE, is one string.

Write styles caught:

  1. raw SQL INSERT  : INSERT INTO [schema.]table ... (ON CONFLICT ... DO UPDATE is part of it)
  2. raw SQL UPDATE  : UPDATE [ONLY] [schema.]table [[AS] alias] SET ...; adjacent string literals
                       between the table and SET (`"UPDATE t " "SET ..."`) are allowed. SET is required
                       so prose ("does not UPDATE external_product_seeds.seed_data") does not count.
  3. SQLAlchemy core : insert(t) / update(t) / sa.insert(t) / _pg_insert(t) / pg_insert(t) /
                       _upsert_by_pk(t, ...) / any *insert*/*update*/*upsert* call whose first argument
                       is the Table object, and t.insert(...) / t.update(...). The Table object may be
                       an import alias (`catalog_products as cp`), an assignment alias
                       (`cp = catalog_products`), `catalog_products.alias(...)`, or a lightweight
                       `sa.table("catalog_offers", ...)` / `Table("catalog_offers", ...)`.
  4. f-string / %-format table names: a name that resolves (in the file, or by a
     `from module import NAME`) to exactly one table string is read as that table. A name bound more
     than once to different values, or also bound as a parameter, loop variable or non-literal, does
     not resolve. A table position that does not resolve (`UPDATE {table} SET`, `INSERT INTO %s.%s`,
     reflection over information_schema) is classified by hand in DYNAMIC_TABLE_WRITES, and every
     unresolved dynamic write in the repo must be listed there (with the guarded tables it can
     reach, possibly none).

Known blind spots (a write in one of these shapes is NOT seen):

  * mixed-case SQL keywords (`Insert Into`, `Update ... Set`): matching is upper or lower case only,
    so mixed-case prose stays out;
  * Python adjacent-literal joins that split the keyword from the table
    (`"UPDATE " "catalog_offers SET"`, `"INSERT " "INTO catalog_offers"`);
  * table names passed as strings to a helper (`_upsert_row(db, "catalog_offers", ...)`); the helper's
    own file is seen only if it writes in a shape above;
  * asyncpg `copy_records_to_table(...)` / COPY;
  * plpgsql `EXECUTE format(...)` inside SQL;
  * DELETE and TRUNCATE, out of scope by design (the rule guards rows entering or changing; three
    backend files only DELETE from these tables);
  * the list is per FILE: callers of a listed helper are not listed.
"""

from __future__ import annotations

import functools
import io
import re
import subprocess
import tokenize
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

TABLES = ("external_product_seeds", "catalog_offers", "catalog_products")

SOURCE_SUFFIXES = (".py", ".sql", ".sh")
SKIPPED_TOP_LEVEL = "tests"
MIGRATIONS_PREFIX = "db/migrations/"
#: Only for the filesystem fallback (no git): directories that are never source.
_WALK_SKIPPED_PARTS = {".git", "__pycache__", "venv", ".venv", "node_modules"}

# ── today's writers (2026-11-29), per table ─────────────────────────────────────────────────────────

BASELINE: Dict[str, FrozenSet[str]] = {
    "external_product_seeds": frozenset({
        "jobs/sandbox_catalog_copy.py",  # dynamic, see DYNAMIC_TABLE_WRITES
        "jobs/sandbox_catalog_proofs.py",  # sandbox only, two proof fields on an existing seed, same seller
        "routes/employee_products.py",
        "scripts/audit_crawl_seed_recall_scope.py",
        "scripts/backfill_agent_seed_variants.sql",
        "scripts/backfill_crawl_seed_variants.py",
        "scripts/backfill_seed_variant_id_provenance.py",
        "scripts/backfill_seller_of_record.py",
        "scripts/backfill_shopify_variant_ids.py",
        "scripts/cleanup_niacinamide_test_variants.py",
        "scripts/deactivate_lane4_ownist_mirror_seeds.py",
        "scripts/merge_duplicate_canonicals.py",
        "scripts/onboard_external_brand_from_crawl.py",
        "scripts/ops/repair_seed_main_lists.py",
        "scripts/ops/reset_unreadable_canonical_urls.py",
        "scripts/rederive_retailer_seed_seller_refs.py",
        "scripts/remediate_unpublished_crawl_rows.py",
        "scripts/repair_same_title_listings.py",
        "scripts/retire_superseded_brand_keys.py",
        "scripts/run_seed_content_audit.py",
        "scripts/step5_lane2_same_url_dedup.py",
        "scripts/withdraw_catalog_rows.py",
        "services/brand_relabel.py",
        "services/catalog_enrichment_agent/apply.py",
        "services/external_referral_readiness.py",
        "services/external_seed_destination_liveness.py",
        "services/external_seed_servability.py",
        "services/identity_resolution.py",
        "services/pdp_governance_service.py",
        "services/pdp_identity_recovery.py",
        "services/pdp_matcher/runner.py",
        "services/reap_price_writeback.py",
        "services/seed_data_writer.py",
        "services/seller_admission/backmark.py",  # ADR-033 P3: sets and clears the exclusion mark only
    }),
    "catalog_offers": frozenset({
        "jobs/sandbox_catalog_copy.py",  # dynamic
        "scripts/attach_retailer_offer.py",
        "scripts/audit_domainless_offer_currency.py",
        "scripts/backfill_canonical_chain_for_agent_seeds.py",
        "scripts/backfill_catalog_source_domain.py",  # dynamic
        "scripts/backfill_offer_market_currency.py",
        "scripts/backfill_offer_price_checked_at.py",
        "scripts/backfill_seller_of_record.py",  # dynamic
        "scripts/backfill_variant_identity_skus.py",
        "scripts/capture_us_market_offers.py",
        "scripts/cleanup_csv_import_market_inconsistencies.py",
        "scripts/dispose_sentinel_orphans.py",
        "scripts/fix_external_track_vocabulary.py",
        "scripts/merge_duplicate_canonicals.py",
        "scripts/onboard_external_brand_from_crawl.py",
        "scripts/ops/reap_local_e2e.py",
        "scripts/reconcile_catalog_offers.py",
        "scripts/relabel_offer_seller_type.py",
        "scripts/repair_meitu_metal_serum_gloss.py",
        "scripts/repair_orphan_shopify_offers.py",
        "scripts/repair_same_title_listings.py",
        "scripts/restamp_offer_market.py",
        "scripts/source_pdp_offer_image_repair.py",
        "scripts/withdraw_catalog_rows.py",  # dynamic
        "services/catalog_enrichment_agent/apply.py",
        "services/catalog_offer_link_repair.py",
        "services/catalog_offer_suppression.py",
        "services/catalog_sync_service.py",
        "services/catalog_variant_offer_projection.py",
        "services/catalog_variant_price_repair.py",
        "services/destination_dead_suppression.py",
        "services/external_offer_dual_write.py",
        "services/reap_price_writeback.py",
        "services/retailer_ingest/fold_retire_revert.py",
        "services/retailer_ingest/shopify_markets.py",
        "services/seller_admission/backmark.py",  # ADR-033 P3: sets and clears the exclusion mark only
        "services/storefront_read_price_writeback.py",  # refreshes price/availability/price_checked_at on unsuppressed external offers only
    }),
    "catalog_products": frozenset({
        "jobs/pdp_scope_backfill_cron.py",
        "jobs/sandbox_catalog_copy.py",  # dynamic
        "routes/merchant_audit_routes.py",
        "scripts/backfill_audit_seed_tier_labels.py",
        "scripts/backfill_brand_casing.py",
        "scripts/backfill_brand_official_descriptions.py",
        "scripts/backfill_catalog_products_gtin.py",
        "scripts/backfill_catalog_products_name_norm.py",
        "scripts/backfill_catalog_source_domain.py",  # dynamic
        "scripts/backfill_category_kind.py",
        "scripts/backfill_content_key.py",
        "scripts/backfill_external_seed_product_payload.py",
        "scripts/backfill_fashion_fields.py",
        "scripts/backfill_pdp_category_path.py",
        "scripts/backfill_pdp_category_path_llm.py",
        "scripts/backfill_pdp_lifecycle_stage.py",
        "scripts/backfill_pdp_scope.py",
        "scripts/backfill_pivota_canonical_pdp.py",
        "scripts/backfill_ratings_inci.py",
        "scripts/backfill_resolved_vertical.py",
        "scripts/backfill_seller_of_record.py",
        "scripts/cleanup_csv_import_market_inconsistencies.py",
        "scripts/cleanup_niacinamide_test_variants.py",
        "scripts/demote_merchant_owned_bucket_rows.py",
        "scripts/demote_unqualified_canonical_scopes.py",
        "scripts/merge_duplicate_canonicals.py",
        "scripts/mirror_external_seeds_to_catalog_products.py",
        "scripts/onboard_external_brand_from_crawl.py",
        "scripts/ops/reap_local_e2e.py",
        "scripts/rederive_crawl_descriptions.py",
        "scripts/remediate_makeup_category.py",
        "scripts/remediate_unpublished_crawl_rows.py",
        "scripts/repair_meitu_metal_serum_gloss.py",
        "scripts/repair_same_title_listings.py",
        "scripts/retire_retailer_chain_for_brand_official.py",
        "scripts/retire_superseded_brand_keys.py",
        "scripts/retire_test_rig_merch_efbc.py",
        "scripts/rollout_grounded_evidence.py",
        "scripts/run_pdp_label_agent.py",
        "scripts/run_seed_content_audit.py",
        "scripts/source_pdp_content_repair.py",
        "scripts/source_pdp_offer_image_repair.py",
        "scripts/standardize_off_taxonomy_category_paths.py",
        "scripts/step5_lane1_dedup_92sfrj.py",
        "scripts/step5_lane2_same_url_dedup.py",
        "scripts/step5_lane4_ownist_twin_cut.py",
        "scripts/step5_sweep_orphan_mirrors.py",
        "scripts/suppress_external_seed_rig_rows.py",
        "scripts/sweep_stale_catalog_products.py",
        "scripts/withdraw_catalog_rows.py",  # dynamic
        "services/agent_center_bd_report_service.py",
        "services/audit_index_intake.py",
        "services/audit_run_worker.py",
        "services/brand_authored_intake.py",
        "services/brand_relabel.py",
        "services/brand_verified_graduation.py",
        "services/catalog_enrichment_agent/apply.py",
        "services/catalog_sync_service.py",
        "services/claim_state.py",
        "services/destination_dead_suppression.py",
        "services/external_seed_destination_liveness.py",
        "services/fashion_field_authoring.py",
        "services/identity_resolution.py",
        "services/index_graduation_ladder.py",
        "services/pdp_identity_recovery.py",
        "services/pdp_renderability_store.py",
        "services/seller_admission/backmark.py",  # ADR-033 P3: sets and clears the exclusion mark only
        "services/shopify_products_sync.py",
    }),
}

#: Migrations that write the tables: their own group. A new migration that writes one of these tables is a
#: writer too: it is listed here, and it must still pass once the ADR-033 rule is enforced (a backfill that
#: touches the rows of a seller nobody admitted is refused like any other write).
MIGRATION_BASELINE: Dict[str, FrozenSet[str]] = {
    "external_product_seeds": frozenset({
        "db/migrations/146_deactivate_jumiso_niacinamide_dup_seeds.sql",
    }),
    "catalog_offers": frozenset({
        "db/migrations/149_catalog_offers_agent_decision_fields.sql",
    }),
    "catalog_products": frozenset({
        "db/migrations/073_pivota_signature_minted_at.sql",
        "db/migrations/138_catalog_products_content_changed_at.sql",
        "db/migrations/139_tombstone_cross_merchant_redundant_external_seed.sql",
        "db/migrations/146_deactivate_jumiso_niacinamide_dup_seeds.sql",
        "db/migrations/151_catalog_products_category_kind.sql",
        "db/migrations/173_catalog_products_resolved_vertical.sql",
        "db/migrations/down/139_tombstone_cross_merchant_redundant_external_seed_down.sql",
    }),
}

#: Every file with an INSERT or UPDATE whose table name is not resolvable from the source, and which of
#: the three tables it can reach (read by hand). A new unresolved dynamic write anywhere fails until it
#: is classified here; an entry whose dynamic write is gone fails until it is removed.
DYNAMIC_TABLE_WRITES: Dict[str, FrozenSet[str]] = {
    # copies the catalog into a sandbox database; INSERT INTO %s.%s over CATALOG_TABLES, which names all three
    "jobs/sandbox_catalog_copy.py": frozenset(TABLES),
    # _update_table_from_mapping(table_name) is fenced to catalog_products, catalog_skus, catalog_offers
    "scripts/backfill_catalog_source_domain.py": frozenset({"catalog_offers", "catalog_products"}),
    # re-subject cascade reflects information_schema for merchant_id/product_key tables; catalog_offers is in it
    # (catalog_products and external_product_seeds are denylisted from the cascade and written by literal SQL)
    "scripts/backfill_seller_of_record.py": frozenset({"catalog_offers"}),
    # UPDATE {table} over _SUPPRESSIBLE_TABLES = catalog_products, catalog_skus, catalog_offers
    "scripts/withdraw_catalog_rows.py": frozenset({"catalog_offers", "catalog_products"}),
    # below: dynamic writes that reach none of the three tables
    "jobs/click_buyer_data_retention.py": frozenset(),  # outbound/surface click event tables
    "scripts/denoise_evidence_claims.py": frozenset(),  # agent_pdp_view, beauty_product_profiles
    "scripts/sandbox/register_gateway_service_agent.py": frozenset(),  # agent key tables in the sandbox
    "scripts/sandbox/register_partner_agent.py": frozenset(),  # agent key tables in the sandbox
    "services/agent_decision_event_store.py": frozenset(),  # agent decision event tables (_SPEC)
}

# ── the scan ─────────────────────────────────────────────────────────────────────────────────────────

_SCHEMA_PREFIX = r"(?:(?:\w+|\"\w+\"|\{[^{}]*\}|%s)\s*\.\s*)?"
# Table position that is not a literal name: {expr}, {}, %s, %(name)s, or a string closed and concatenated.
_PLACEHOLDER = r"(?:\{[^{}]*\}|%s|%\(\w+\)s|[\"']\s*\+\s*[\w.\[\]'\"]+)"
_UPDATE_TAIL_UPPER = r"(?:\s+(?:AS\s+)?(?!SET\b)[A-Za-z_]\w*)?[\s\"'+fFrRbB]*SET\b"
_UPDATE_TAIL_LOWER = r"(?:\s+(?:as\s+)?(?!set\b)[A-Za-z_]\w*)?[\s\"'+fFrRbB]*set\b"
_WRITE_WORD = re.compile(r"insert|update|upsert", re.I)
_DYNAMIC_HINT = re.compile(
    r"(?:INSERT\s+INTO|insert\s+into|UPDATE|update)\s+(?:/\*[^*]*\*/\s*)*(?:[\w\"{}%]+\s*\.\s*)?"
    r"(?:\{|%s|%\(|[\"']\s*\+)")


def _sql_target_patterns(target: str) -> Tuple[re.Pattern, ...]:
    """INSERT / UPDATE patterns whose table position is `target` (a regex). Case-consistent on purpose:
    `INSERT INTO` or `insert into`, never prose like "INSERT into"."""
    return (
        re.compile(r"INSERT\s+INTO\s+" + target),
        re.compile(r"(?<![\w.])insert\s+into\s+" + target),
        re.compile(r"(?<![\w.])UPDATE\s+(?:ONLY\s+)?" + target + _UPDATE_TAIL_UPPER),
        re.compile(r"(?<![\w.])update\s+(?:only\s+)?" + target + _UPDATE_TAIL_LOWER),
    )


def _table_patterns(table: str) -> Tuple[re.Pattern, ...]:
    return _sql_target_patterns(_SCHEMA_PREFIX + r'"?' + re.escape(table) + r'"?\b')


_CALL = r"\b\w*(?:insert|update|upsert)\w*\(\s*"


def _core_patterns(name: str) -> Tuple[re.Pattern, ...]:
    """SQLAlchemy-style writes of a Table object called `name` (the table itself or an alias)."""
    n = re.escape(name)
    return (
        # insert(t), update(t), sa.insert(t), _pg_insert(t), pg_insert(t), _upsert_by_pk(t, ...), ...
        re.compile(_CALL + r"(?:\w+\.)*" + n + r"\b(?!\s*[.=])"),
        # insert(t.alias(...))
        re.compile(_CALL + r"(?:\w+\.)*" + n + r"\s*\.\s*alias\s*\("),
        # t.insert(...), t.update(...)
        re.compile(r"(?<![\w.])(?:\w+\.)*" + n + r"\s*\.\s*(?:insert|update)\s*\("),
    )


def _string_table_patterns(table: str) -> Tuple[re.Pattern, ...]:
    t = re.escape(table)
    lit = r"[\"'](?:public\.)?" + t + r"[\"']"
    return (
        # metadata.tables["t"].insert()
        re.compile(r"tables\[\s*" + lit + r"\s*\]\s*\.\s*(?:insert|update)\s*\("),
        # insert(sa.table("t", ...)), update(Table("t", metadata, ...))
        re.compile(_CALL + r"(?:\w+\.)*(?:table|Table)\(\s*" + lit),
    )


_TABLE_PATTERNS = {t: _table_patterns(t) for t in TABLES}
_STRING_TABLE_PATTERNS = {t: _string_table_patterns(t) for t in TABLES}
_DYNAMIC_PATTERNS = _sql_target_patterns(_SCHEMA_PREFIX + r"(?P<table>" + _PLACEHOLDER + r")(?!\s*\.)")
_SIMPLE_PLACEHOLDER = re.compile(r"\{\s*([A-Za-z_]\w*)\s*\}")
_PURE_LITERAL = re.compile(r"""^(['"])([\w.]+)\1\s*(?:#.*)?$""")
_FROM_IMPORT_PAREN_RE = re.compile(r"(?m)^\s*from\s+([\w.]+)\s+import\s*\(([^)]*)\)")
_FROM_IMPORT_LINE_RE = re.compile(r"(?m)^\s*from\s+([\w.]+)\s+import\s+([^(\n]+)$")

# ── SQL comments ──

_STRING_HEAD = re.compile(r"^([rRbBuUfF]*)('''|\"\"\"|'|\")")
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)
# A heredoc body, and the quoted argument of `-c` / `--command`, are the SQL text of a shell script.
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1[^\n]*\n(?:(?P<body>.*?)\n)??[ \t]*\2[ \t]*(?=\n|$)", re.S)
_DASH_C = re.compile(r"(?<![\w-])(?:-c|--command)(?:\s+|=)(?:\"(?P<dq>(?:[^\"\\]|\\.)*)\"|'(?P<sq>[^']*)')", re.S)


def _strip_sql_comments(text: str, in_string: bool = False, flags: bool = False) -> str:
    """`text` without its SQL comments: `/* ... */`, and `--` to the end of the line (in a string literal,
    also to a `\\n` escape). Not comments: a `--` that begins a flag (`--no-psqlrc`, `--word`) unless
    `flags` is set, anything inside a '...' SQL literal (as far as a toggle on `'` can tell), and an
    unterminated `/*`. This reading can be wrong (E'\\'', $q$...$q$, a piece that starts inside a literal);
    that is why scan_source also matches the raw text: stripping can only add a match."""
    if "--" not in text and "/*" not in text:
        return text
    out: List[str] = []
    i, n, in_literal = 0, len(text), False
    while i < n:
        c = text[i]
        if in_literal:
            in_literal = c != "'"
        elif c == "'":
            in_literal = True
        elif c == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j >= 0:
                out.append(" ")
                i = j + 2
                continue
        elif c == "-" and text.startswith("--", i) and (
                flags or not (i + 2 < n and (text[i + 2].isalnum() or text[i + 2] == "_"))):
            j = i + 2
            while j < n and text[j] != "\n" and not (in_string and text.startswith("\\n", j)):
                j += 1
            out.append(" ")
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _strip_in_string(body: str, flags: bool = False) -> str:
    return _strip_sql_comments(body, in_string=True, flags=flags)


def _strip_spans(text: str, spans: Iterable[Tuple[int, int]], flags: bool = False) -> str:
    out, pos = [], 0
    for start, end in sorted(spans):
        if start < pos:
            continue
        out.append(text[pos:start])
        out.append(_strip_sql_comments(text[start:end], flags=flags))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _shell_sql_spans(source: str) -> List[Tuple[int, int]]:
    """(start, end) of the SQL text of a shell script: heredoc bodies (an empty one has none) and the
    quoted argument of `-c` / `--command`."""
    spans = [m.span("body") for m in _HEREDOC.finditer(source) if m.group("body") is not None]
    for m in _DASH_C.finditer(source):
        spans.append(m.span("dq") if m.group("dq") is not None else m.span("sq"))
    return spans


def _strip_sql_comments_in_shell(source: str, flags: bool = False) -> str:
    """Only the SQL text of a shell script loses its comments: a glob like `ls /tmp/*.log ... for d in */`
    elsewhere in the script is not a comment."""
    if "--" not in source and "/*" not in source:
        return source
    return _strip_spans(source, _shell_sql_spans(source), flags)


def _python_string_spans(source: str) -> List[Tuple[int, int]]:
    """(start, end) of each string literal's body, by a small lexer: # comments are skipped, a one-quote
    string ends at a newline. The fallback for a file `tokenize` cannot read."""
    spans: List[Tuple[int, int]] = []
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        if c == "#":
            j = source.find("\n", i)
            i = n if j < 0 else j
            continue
        if c in "'\"":
            quote = c * 3 if source.startswith(c * 3, i) else c
            j = i + len(quote)
            while j < n and not source.startswith(quote, j) and (len(quote) == 3 or source[j] != "\n"):
                j += 2 if source[j] == "\\" else 1
            spans.append((i + len(quote), min(j, n)))
            i = j + len(quote) if j < n and source.startswith(quote, j) else j
            continue
        i += 1
    return spans


@functools.lru_cache(maxsize=8)
def _python_body_spans(source: str) -> Tuple[Tuple[int, int], ...]:
    """(start, end) of the body of each string literal that holds `--` or `/*`, by `tokenize`; a file it
    cannot read goes through the small lexer instead. Cached: each file is stripped twice."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return tuple(_python_string_spans(source))
    offsets = [0]
    for line in io.StringIO(source).readlines():
        offsets.append(offsets[-1] + len(line))
    spans = []
    for tok in tokens:
        if tok.type != tokenize.STRING and (_FSTRING_MIDDLE is None or tok.type != _FSTRING_MIDDLE):
            continue
        if "--" not in tok.string and "/*" not in tok.string:
            continue
        start = offsets[tok.start[0] - 1] + tok.start[1]
        end = offsets[tok.end[0] - 1] + tok.end[1]
        if tok.type == tokenize.STRING:
            head = _STRING_HEAD.match(source[start:end])
            if not head or end - start < len(head.group(0)) + len(head.group(2)):
                continue
            start, end = start + len(head.group(0)), end - len(head.group(2))
        spans.append((start, end))
    return tuple(spans)


def _strip_sql_comments_in_python_strings(source: str, flags: bool = False) -> str:
    """The source with SQL comments removed from inside each string literal; code and # comments are
    untouched."""
    if "--" not in source and "/*" not in source:
        return source
    out, pos = [], 0
    for start, end in _python_body_spans(source):
        out.append(source[pos:start])
        out.append(_strip_in_string(source[start:end], flags))
        pos = end
    out.append(source[pos:])
    return "".join(out)


def _prepare(rel: str, source: str, flags: bool = False) -> str:
    if rel.endswith(".sql"):
        return _strip_sql_comments(source, flags=flags)
    if rel.endswith(".sh"):
        return _strip_sql_comments_in_shell(source, flags)
    return _strip_sql_comments_in_python_strings(source, flags)


def _collapse(source: str) -> str:
    """Whitespace, and the \\n / \\t / \\r escapes written inside string literals, become one space."""
    return re.sub(r"(?:\s|\\[nrt])+", " ", source)


# ── names ──


def _imported_names(source: str) -> Dict[str, Tuple[str, str]]:
    """{local name: (module, name)} for `from module import name [as local]`."""
    out = {}
    found = _FROM_IMPORT_PAREN_RE.findall(source) + _FROM_IMPORT_LINE_RE.findall(source)
    for module, names in found:
        for part in re.sub(r"#[^\n]*", "", names).replace("\n", " ").split(","):
            bits = part.strip().split()
            if not bits:
                continue
            name = bits[0]
            local = bits[2] if len(bits) >= 3 and bits[1] == "as" else name
            out[local] = (module, name)
    return out


def _bindings(name: str, source: str) -> Tuple[Set[str], bool]:
    """(the string literals `name` is assigned in this file, whether it is ALSO bound some other way:
    a non-literal value, a parameter, a loop or `as` target)."""
    n = re.escape(name)
    values: Set[str] = set()
    other = False
    for m in re.finditer(r"(?m)^[ \t]*" + n + r"[ \t]*(?::[^=\n]+)?=(?!=)[ \t]*(.*)$", source):
        lit = _PURE_LITERAL.match(m.group(1).strip())
        if lit:
            values.add(lit.group(2))
        else:
            other = True
    if re.search(r"\bfor\s+[\w\s,()]*\b" + n + r"\b[\w\s,()]*\bin\b", source):
        other = True
    if re.search(r"\bas\s+" + n + r"\b", source):
        other = True
    # A parameter: inside a def's own parentheses (which a lazy scan cannot leave: it matches no bare
    # parenthesis), or between `lambda` and its colon. Not a call argument further down the function body.
    if re.search(r"\bdef\s+\w+\s*\((?:[^()]|\([^()]*\))*?\b" + n + r"\b\s*[,=:)]", source):
        other = True
    if re.search(r"\blambda\b[^:\n]*?\b" + n + r"\b\s*[,=:]", source):
        other = True
    if re.search(r"(?m)^[ \t]*(?:[\w\[\]]+\s*,\s*)*" + n + r"\s*,[^=\n]*=(?!=)"
                 r"|^[ \t]*(?:[\w\[\]]+\s*,\s*)+" + n + r"\s*=(?!=)", source):
        other = True  # tuple unpacking
    return values, other


def _resolve_constant(name: str, source: str, sources: Mapping[str, str]) -> Optional[str]:
    """The one string `name` stands for, or None when it does not resolve to exactly one value."""
    values, other = _bindings(name, source)
    imported = _imported_names(source).get(name)
    if imported:
        module, original = imported
        other_source = sources.get(module.replace(".", "/") + ".py")
        value = _resolve_constant(original, other_source, {}) if other_source is not None else None
        if value is None:
            other = True
        else:
            values.add(value)
    if other or len(values) != 1:
        return None
    return next(iter(values))


def _table_aliases(source: str, table: str) -> Set[str]:
    """Names bound to the Table object: `import ... table as x`, `x = [mod.]table`,
    `x = table.alias(...)`, `x = sa.table("table", ...)` / `Table("table", ...)`."""
    t = re.escape(table)
    aliases = {table}
    for local, (_module, name) in _imported_names(source).items():
        if name == table:
            aliases.add(local)
    for pattern in (
        r"(?m)^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*(?:\w+\.)*" + t + r"\s*(?:#.*)?$",
        r"(?m)^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*(?:\w+\.)*" + t + r"\s*\.\s*alias\s*\(",
        r"(?m)^\s*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*(?:\w+\.)*(?:table|Table)\(\s*[\"'](?:public\.)?" + t + r"[\"']",
    ):
        aliases.update(m.group(1) for m in re.finditer(pattern, source))
    return aliases


def _bare_table(value: str) -> str:
    return value.split(".")[-1].strip('"')


class _Variants:
    """The texts a write is looked for in: the raw source, the source with SQL comments stripped, and
    the same with `--word` also read as a comment. A write found in ANY of them counts, so stripping can
    only add a match, never remove one. The stripped texts are built only when the raw one is not enough
    (speed), and only when the file has a comment marker at all."""

    def __init__(self, rel: str, source: str):
        self._rel, self._source = rel, source
        self._texts = [_collapse(source)]
        self._built = "--" not in source and "/*" not in source

    def __iter__(self):
        yield self._texts[0]
        if not self._built:
            self._built = True
            for flags in (False, True):
                text = _collapse(_prepare(self._rel, self._source, flags=flags))
                if text not in self._texts:
                    self._texts.append(text)
        yield from self._texts[1:]


def _variants(rel: str, source: str) -> List[str]:
    return list(_Variants(rel, source))


def scan_source(rel: str, source: str, sources: Optional[Mapping[str, str]] = None) -> Tuple[Set[str], bool]:
    """(tables this file writes, whether it has an unresolved dynamic-table write)."""
    if not _WRITE_WORD.search(source):
        return set(), False
    # Only a file that names a table can match a static pattern; only one with a placeholder after
    # INSERT INTO / UPDATE can hold a dynamic write. The rest are not tokenized (speed).
    mentioned = [t for t in TABLES if t in source]
    if not mentioned and not _DYNAMIC_HINT.search(source):
        return set(), False
    sources = sources or {}
    is_python = rel.endswith(".py")
    texts = _Variants(rel, source)
    written: Set[str] = set()
    for table in mentioned:
        if any(p.search(text) for text in texts for p in _TABLE_PATTERNS[table]):
            written.add(table)
            continue
        if not is_python:
            continue
        if any(p.search(text) for text in texts for p in _STRING_TABLE_PATTERNS[table]):
            written.add(table)
            continue
        for alias in _table_aliases(source, table):
            if any(p.search(text) for text in texts for p in _core_patterns(alias)):
                written.add(table)
                break
    unresolved = False
    for pattern in _DYNAMIC_PATTERNS:
        for m in (m for text in texts for m in pattern.finditer(text)):
            simple = _SIMPLE_PLACEHOLDER.fullmatch(m.group("table"))
            resolved = _resolve_constant(simple.group(1), source, sources) if simple and is_python else None
            if resolved is None:
                unresolved = True
            elif _bare_table(resolved) in TABLES:
                written.add(_bare_table(resolved))
    return written, unresolved


def _tracked_files() -> Optional[List[str]]:
    try:
        done = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, check=True,
                              timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    files = [f for f in done.stdout.decode("utf-8", "replace").split("\0") if f]
    return files or None


def _walked_files() -> List[str]:
    out = []
    for path in REPO_ROOT.rglob("*"):
        rel = path.relative_to(REPO_ROOT)
        if any(part in _WALK_SKIPPED_PARTS for part in rel.parts) or not path.is_file():
            continue
        out.append(rel.as_posix())
    return out


def _in_scope(rel: str) -> bool:
    return rel.endswith(SOURCE_SUFFIXES) and rel.split("/", 1)[0] != SKIPPED_TOP_LEVEL


def _repo_sources() -> Dict[str, str]:
    files = _tracked_files()
    if files is None:
        files = _walked_files()
    out = {}
    for rel in files:
        path = REPO_ROOT / rel
        if _in_scope(rel) and path.is_file():
            out[rel] = path.read_text(encoding="utf-8", errors="replace")
    return out


def scan(sources: Mapping[str, str],
         dynamic: Mapping[str, Iterable[str]] = DYNAMIC_TABLE_WRITES) -> Tuple[Dict[str, Set[str]], Set[str]]:
    """({table: writer files}, files with an unresolved dynamic write). A dynamic file's hand-classified
    tables are added to its writers."""
    writers: Dict[str, Set[str]] = {t: set() for t in TABLES}
    dynamic_files: Set[str] = set()
    for rel, source in sources.items():
        written, unresolved = scan_source(rel, source, sources)
        if unresolved:
            dynamic_files.add(rel)
            written |= set(dynamic.get(rel, ()))
        for table in written:
            writers[table].add(rel)
    return writers, dynamic_files


def expected_writers() -> Dict[str, Set[str]]:
    return {t: set(BASELINE[t]) | set(MIGRATION_BASELINE[t]) for t in TABLES}


def drift(writers: Mapping[str, Set[str]],
          expected: Optional[Mapping[str, Set[str]]] = None) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """({table: new writers not listed}, {table: listed files that no longer write it})."""
    expected = expected if expected is not None else expected_writers()
    new = {t: set(writers[t]) - set(expected[t]) for t in TABLES}
    gone = {t: set(expected[t]) - set(writers[t]) for t in TABLES}
    return {t: s for t, s in new.items() if s}, {t: s for t, s in gone.items() if s}


@pytest.fixture(scope="module")
def repo_scan():
    return scan(_repo_sources())


# ── the ratchet ──────────────────────────────────────────────────────────────────────────────────────


def test_every_writer_of_the_three_tables_is_listed_and_every_listed_file_still_writes(repo_scan):
    writers, _ = repo_scan
    new, gone = drift(writers)
    assert not new, (
        f"New writer(s) of an ADR-033 guarded table: {new}. The seller-admission database rule (S6) "
        "applies to every INSERT and UPDATE of these tables; review the write against it, then add the "
        "file to BASELINE (or MIGRATION_BASELINE for a migration) in this change."
    )
    assert not gone, (
        f"Listed file(s) no longer write the table: {gone}. Remove them from BASELINE / "
        "MIGRATION_BASELINE in this change, so the list stays exact."
    )


def test_every_unresolved_dynamic_write_is_classified(repo_scan):
    _, dynamic_files = repo_scan
    unlisted = dynamic_files - set(DYNAMIC_TABLE_WRITES)
    stale = set(DYNAMIC_TABLE_WRITES) - dynamic_files
    assert not unlisted, (
        f"INSERT/UPDATE with a table name the scan cannot resolve: {sorted(unlisted)}. Add each file to "
        "DYNAMIC_TABLE_WRITES with the guarded tables it can reach (frozenset() for none)."
    )
    assert not stale, f"DYNAMIC_TABLE_WRITES entries with no dynamic write left: {sorted(stale)}"


def test_the_lists_are_well_formed():
    for table in TABLES:
        assert all(rel.startswith(MIGRATIONS_PREFIX) for rel in MIGRATION_BASELINE[table]), table
        assert not any(rel.startswith(MIGRATIONS_PREFIX) for rel in BASELINE[table]), table
        for rel in set(BASELINE[table]) | set(MIGRATION_BASELINE[table]):
            assert (REPO_ROOT / rel).is_file(), (table, rel)
            assert _in_scope(rel), (table, rel)
    expected = expected_writers()
    for rel, tables in DYNAMIC_TABLE_WRITES.items():
        assert set(tables) <= set(TABLES), rel
        for table in tables:
            assert rel in expected[table], (rel, table)


# ── the ratchet bites both ways (built from the lists, so a real drift fails only the test above) ────


def test_a_new_writer_file_fails_the_ratchet():
    grown = expected_writers()
    found, _ = scan({"services/new_writer.py": "db.execute('UPDATE catalog_offers SET price = :p WHERE id = :id')"})
    for table, files in found.items():
        grown[table] |= files
    assert drift(grown) == ({"catalog_offers": {"services/new_writer.py"}}, {})


def test_a_listed_file_that_stops_writing_fails_the_ratchet():
    shrunk = expected_writers()
    shrunk["external_product_seeds"].discard("services/seed_data_writer.py")
    assert drift(shrunk) == ({}, {"external_product_seeds": {"services/seed_data_writer.py"}})


def test_an_unclassified_dynamic_write_is_reported():
    sources = {"scripts/x.py": "for table in TABLES:\n    await db.execute(f\"UPDATE {table} SET a = 1\")\n"}
    _, dynamic_files = scan(sources, dynamic={})
    assert dynamic_files == {"scripts/x.py"}
    writers, _ = scan(sources, dynamic={"scripts/x.py": frozenset({"catalog_offers"})})
    assert writers["catalog_offers"] == {"scripts/x.py"}


def test_only_the_top_level_tests_directory_is_skipped():
    assert not _in_scope("tests/test_x.py")
    assert _in_scope("services/tests/x.py") and _in_scope("scripts/test/x.sh") and _in_scope("observability/q.sql")
    assert not _in_scope("services/x.md")


def test_tracked_files_are_read_and_untracked_ones_are_not():
    tracked = _tracked_files()
    if tracked is None:
        assert not (REPO_ROOT / ".git").exists(), "git ls-files failed in a git checkout"
        pytest.skip("git is not available; the scan walks the filesystem")
    assert "services/seed_data_writer.py" in tracked
    read = _repo_sources()
    assert set(read) <= set(tracked)
    assert "tests/test_seller_admission_writer_ratchet.py" not in read


# ── guard tests: each write style is still caught (and prose is not) ─────────────────────────────────

_STYLE_CASES = [
    # raw SQL INSERT, one line, lower case, schema-prefixed, quoted, table on the next line
    ("db.execute('INSERT INTO external_product_seeds (id) VALUES (:id)')", "external_product_seeds"),
    ("db.execute('insert into catalog_offers (offer_id) values (:id)')", "catalog_offers"),
    ("db.execute('INSERT INTO public.catalog_products (product_key) VALUES (:k)')", "catalog_products"),
    ('db.execute(\'INSERT INTO "catalog_offers" (offer_id) VALUES (:id)\')', "catalog_offers"),
    ("db.execute('''\n    INSERT INTO\n        external_product_seeds\n        (id) VALUES (:id)''')",
     "external_product_seeds"),
    ("conn.execute('INSERT INTO %s.catalog_offers (offer_id) VALUES ($1)' % schema)", "catalog_offers"),
    # upsert / ON CONFLICT
    ("db.execute('''INSERT INTO catalog_offers (offer_id) VALUES (:id)\n"
     "  ON CONFLICT (offer_id) DO UPDATE SET price = EXCLUDED.price''')", "catalog_offers"),
    # raw SQL UPDATE: one line, multi-line, alias, AS alias, lower case, ONLY, concatenated literals, CTE
    ("db.execute('UPDATE catalog_products SET title = :t WHERE product_key = :k')", "catalog_products"),
    ("db.execute('''\n    UPDATE\n        external_product_seeds\n    SET status = 'inactive' ''')",
     "external_product_seeds"),
    ("db.execute('UPDATE catalog_offers o SET price = 1 WHERE o.offer_id = :id')", "catalog_offers"),
    ("db.execute('UPDATE public.external_product_seeds AS s SET seed_data = :d')", "external_product_seeds"),
    ("db.execute('update catalog_products set title = :t')", "catalog_products"),
    ("db.execute('UPDATE ONLY catalog_offers SET price = 1')", "catalog_offers"),
    ("db.execute(\n    \"UPDATE catalog_offers \"\n    \"   SET price = :p \"\n    \"WHERE offer_id = :id\")",
     "catalog_offers"),
    ("db.execute(\n    f\"UPDATE catalog_products cp \"\n    f\"SET title = {x}\")", "catalog_products"),
    ("db.execute('WITH u AS (UPDATE catalog_offers SET price = 1 RETURNING offer_id) SELECT 1')",
     "catalog_offers"),
    # SQL comments between the parts of a statement
    ("db.execute('UPDATE /* why */ catalog_offers SET price = 1')", "catalog_offers"),
    ("db.execute('''UPDATE catalog_products -- the title only\n    SET title = :t''')", "catalog_products"),
    ("db.execute('UPDATE external_product_seeds -- the status\\n SET status = :s')", "external_product_seeds"),
    ("db.execute('INSERT INTO\\n  catalog_offers (offer_id)\\nVALUES (:id)')", "catalog_offers"),
    ("db.execute('INSERT INTO /* x */ catalog_products (k) VALUES (1)')", "catalog_products"),
    # SQLAlchemy core on the Table objects
    ("stmt = insert(catalog_products).values(product_key='k')", "catalog_products"),
    ("stmt = sa.update(catalog_offers).where(catalog_offers.c.offer_id == 'o').values(price=1)",
     "catalog_offers"),
    ("stmt = update(\n    catalog_products\n).values(title='t')", "catalog_products"),
    ("stmt = _pg_insert(catalog_products).values(**v).on_conflict_do_update(index_elements=['k'], set_={})",
     "catalog_products"),
    ("stmt = pg_insert(catalog_offers).values(**v)", "catalog_offers"),
    ("row = await _upsert_by_pk(\n    catalog_products,\n    'product_key', values)", "catalog_products"),
    ("stmt = catalog_products.update().where(catalog_products.c.product_key == k)", "catalog_products"),
    ("stmt = catalog_offers.insert().values(offer_id='o')", "catalog_offers"),
    ("stmt = insert(catalog.catalog_offers).values(offer_id='o')", "catalog_offers"),
    ("stmt = metadata.tables['catalog_offers'].update().values(price=1)", "catalog_offers"),
    # other forms of the Table object
    ("from db.catalog import catalog_products as cp\nstmt = update(cp).values(title='t')", "catalog_products"),
    ("from db.catalog import (\n    catalog_merchants,\n    catalog_offers as co,\n)\nstmt = co.insert()",
     "catalog_offers"),
    ("t = catalog_products\nstmt = t.update().values(title='t')", "catalog_products"),
    ("cp = catalog_products.alias('cp')\nstmt = update(cp).values(title='t')", "catalog_products"),
    ("stmt = update(catalog_products.alias('cp')).values(title='t')", "catalog_products"),
    ("offers = sa.table('catalog_offers', sa.column('price'))\nstmt = offers.update().values(price=1)",
     "catalog_offers"),
    ("stmt = insert(sa.table(\"external_product_seeds\", sa.column('id'))).values(id=1)",
     "external_product_seeds"),
    # f-string table names that resolve to one constant
    ("SEEDS = 'external_product_seeds'\ndb.execute(f\"UPDATE {SEEDS} SET status = 'inactive'\")",
     "external_product_seeds"),
    ("_TABLE: str = \"public.catalog_offers\"\ndb.execute(f\"INSERT INTO {_TABLE} (offer_id) VALUES (:id)\")",
     "catalog_offers"),
    # shell: psql -c with its flags kept
    ("psql --no-psqlrc -c \"UPDATE catalog_products SET title = 'x' WHERE product_key = 'k'\"",
     "catalog_products"),
]


@pytest.mark.parametrize("source,table", _STYLE_CASES)
def test_each_write_style_is_caught(source, table):
    rel = "scripts/x.sh" if source.startswith("psql") else "services/x.py"
    written, unresolved = scan_source(rel, source)
    assert written == {table}, (source, written)
    assert not unresolved, source


def test_a_constant_imported_from_another_module_resolves():
    sources = {
        "services/tables.py": "OFFERS_TABLE = \"catalog_offers\"\n",
        "scripts/y.py": "from services.tables import OFFERS_TABLE\n"
                        "db.execute(f\"UPDATE {OFFERS_TABLE} SET price = 1\")\n",
    }
    writers, dynamic_files = scan(sources, dynamic={})
    assert writers["catalog_offers"] == {"scripts/y.py"} and not dynamic_files


def test_a_constant_for_another_table_is_neither_a_writer_nor_dynamic():
    written, unresolved = scan_source(
        "services/x.py", "TABLE = 'reap_audit'\ndb.execute(f\"INSERT INTO {TABLE} (a) VALUES (1)\")")
    assert written == set() and not unresolved


@pytest.mark.parametrize("source", [
    # two values in one file: neither is "the" value
    "def a():\n    TABLE = 'catalog_offers'\n    db.execute(f\"UPDATE {TABLE} SET a = 1\")\n"
    "def b():\n    TABLE = 'reap_audit'\n    db.execute(f\"UPDATE {TABLE} SET a = 1\")\n",
    # a literal and a parameter of the same name
    "table = 'reap_audit'\ndef f(table):\n    db.execute(f\"UPDATE {table} SET a = 1\")\n",
    # a literal and a loop variable
    "table = 'reap_audit'\nfor table in TABLES:\n    db.execute(f\"UPDATE {table} SET a = 1\")\n",
    # a literal and a non-literal value
    "TABLE = 'reap_audit'\nTABLE = pick()\ndb.execute(f\"UPDATE {TABLE} SET a = 1\")\n",
    # a literal and a parameter on a later line of a multi-line signature
    "table = 'reap_audit'\ndef f(a: int,\n      table: str) -> None:\n    db.execute(f\"UPDATE {table} SET a = 1\")\n",
    # a literal and a lambda parameter
    "table = 'reap_audit'\nrun = lambda db, table: db.execute(f\"UPDATE {table} SET a = 1\")\n",
])
def test_a_name_bound_more_than_one_way_does_not_resolve(source):
    written, unresolved = scan_source("services/x.py", source)
    assert unresolved and written == set(), source


def test_an_imported_name_also_bound_locally_does_not_resolve():
    sources = {
        "services/tables.py": "TABLE = 'reap_audit'\n",
        "scripts/y.py": "from services.tables import TABLE\nTABLE = 'catalog_offers'\n"
                        "db.execute(f\"UPDATE {TABLE} SET a = 1\")\n",
    }
    _, dynamic_files = scan(sources, dynamic={})
    assert dynamic_files == {"scripts/y.py"}


@pytest.mark.parametrize("source", [
    "f\"UPDATE {table} SET a = 1\"",
    "\"UPDATE {} SET a = 1\".format(table)",
    "\"INSERT INTO %s (a) VALUES (1)\" % table",
    "\"INSERT INTO %s.%s (a) VALUES (1)\" % (schema, table)",
    "\"UPDATE \" + table + \" SET a = 1\"",
    "f\"\"\"\n    UPDATE {t['table']}\n    SET a = 1\"\"\"",
])
def test_an_unresolved_table_name_is_flagged_dynamic(source):
    written, unresolved = scan_source("services/x.py", source)
    assert unresolved and written == set(), source


def test_sql_files_are_also_read_without_their_comments():
    assert scan_source("db/migrations/900_x.sql", "UPDATE catalog_products SET a = 1 WHERE b;")[0] == {
        "catalog_products"}
    assert scan_source("db/migrations/900_x.sql", "UPDATE catalog_offers\n-- why\nSET a = 1;")[0] == {
        "catalog_offers"}
    assert scan_source("db/migrations/900_x.sql", "UPDATE /* why */ catalog_offers SET a = 1;")[0] == {
        "catalog_offers"}


@pytest.mark.parametrize("source", [
    "\"\"\"The mirror does INSERT into catalog_products through the door.\"\"\"",  # mixed-case prose
    "# It deliberately does not UPDATE external_product_seeds.seed_data directly.",
    "\"\"\"45 code paths INSERT/UPDATE catalog_products, 32 of them scripts.\"\"\"",
    "db.fetch_all('SELECT * FROM catalog_offers WHERE offer_id = :id')",
    "db.execute('INSERT INTO catalog_offers_staging (a) VALUES (1)')",  # another table
    "db.execute('UPDATE catalog_products_claim_state SET a = 1')",  # another table
    "db.execute('INSERT INTO t (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET a = EXCLUDED.a')",
    "stmt = select(catalog_products.c.product_key).where(catalog_products.c.title == 't')",
    "p = catalog_products\nrows = await database.fetch_all(select(p.c.canonical_url))",
    "cp = catalog_products.alias('cp')\nrows = await database.fetch_all(select(cp.c.title))",
    "offers = sa.table('catalog_offers', sa.column('price'))\nrows = await db.fetch_all(select(offers))",
    "print(f\"About to UPDATE {count} catalog_skus rows\")",
])
def test_reads_and_prose_are_not_writes(source):
    written, unresolved = scan_source("services/x.py", source)
    assert written == set() and not unresolved, source


@pytest.mark.parametrize("rel,source", [
    ("services/x.py", "db.execute('''SELECT 1;\n-- UPDATE catalog_offers SET price = 1\n''')"),
    ("services/x.py", "db.execute('SELECT 1 /* UPDATE catalog_products SET title = 1 */')"),
    ("db/migrations/900_x.sql", "-- UPDATE catalog_products SET a = 1\nSELECT 1;"),
    ("scripts/x.sh", "psql <<SQL\n-- UPDATE catalog_offers SET a = 1;\nSQL\n"),
])
def test_a_commented_out_write_counts_as_a_write_the_accepted_cost(rel, source):
    """The raw text is always read too, so a write commented out inside SQL text still counts: the list may
    overstate, which fails closed. Stripping only ever adds matches."""
    assert scan_source(rel, source)[0] != set(), source


def test_a_shell_flag_before_a_heredoc_is_not_a_comment():
    assert scan_source("scripts/x.sh", "psql --set ON_ERROR_STOP=1 <<SQL\nUPDATE catalog_offers SET a = 1;\nSQL\n")[0] == {
        "catalog_offers"}


# ── the comment stripping cannot hide a writer (each case has exactly one shape that once did) ────────

_STILL_CAUGHT = [
    # a shell glob pair (/* ... */) outside the SQL text
    ("scripts/x.sh", "ls /tmp/*.log\npsql -c \"UPDATE catalog_offers SET a = 1\"\nfor d in */; do :; done\n"),
    # a Python string glob pair around the write
    ("services/x.py", "paths = glob('data/*.json')\ndb.execute('UPDATE catalog_offers SET a = 1')\nmore = glob('*/x')\n"),
    # a --flag before the SQL inside one string
    ("services/x.py", "run(\"psql --no-psqlrc -c 'UPDATE catalog_offers SET a = 1'\")"),
    # a '--' SQL literal before the write inside one string
    ("services/x.py", "db.execute(\"INSERT INTO t (a) VALUES ('--'); UPDATE catalog_offers SET a = 1\")"),
    # a file tokenize cannot read, with a comment inside the write
    ("services/x.py", "db.execute('UPDATE /* x */ catalog_offers SET a = 1')\nx = '''never closed\n"),
    # a '/*' ... '*/' pair of SQL string values in a .sql file
    ("db/migrations/900_x.sql", "SELECT '/*';\nUPDATE catalog_offers SET a = 1;\nSELECT '*/';\n"),
    # an unterminated /* before the write
    ("db/migrations/900_x.sql", "SELECT 1; /* never closed\nUPDATE catalog_offers SET a = 1;\n"),
    # a comment inside a shell -c argument is still stripped, so the write reads through it
    ("scripts/x.sh", "psql -c \"UPDATE /* x */ catalog_offers SET a = 1\"\n"),
    # a comment inside a heredoc is still stripped, so the write reads through it
    ("scripts/x.sh", "psql <<'SQL'\nUPDATE catalog_offers -- why\nSET a = 1;\nSQL\n"),
]


@pytest.mark.parametrize("rel,source", _STILL_CAUGHT)
def test_comment_stripping_cannot_hide_a_writer(rel, source):
    assert scan_source(rel, source)[0] == {"catalog_offers"}, source


def test_the_untokenizable_case_really_does_not_tokenize():
    source = _STILL_CAUGHT[4][1]
    with pytest.raises((tokenize.TokenError, SyntaxError)):
        list(tokenize.generate_tokens(io.StringIO(source).readline))


@pytest.mark.parametrize("text,stripped", [
    ("a -- b", "a  "),
    ("a --flag b", "a --flag b"),
    ("'--' b", "'--' b"),
    ("'/*' b '*/'", "'/*' b '*/'"),
    ("a /* never closed", "a /* never closed"),
    ("a /* x */ b", "a   b"),
])
def test_what_counts_as_a_sql_comment(text, stripped):
    assert _strip_sql_comments(text) == stripped


# ── a misread literal or flag cannot hide a writer: the raw text and the --word reading are read too ──

_MISREAD_CASES = [
    # C1: an E'\'' escape flips a toggle on ', so the real '--' value after it reads as a comment
    ("db/migrations/900_x.sql", "INSERT INTO t (a, b) VALUES (E'\\'', '--'); UPDATE catalog_offers SET a = 1;\n"),
    ("services/x.py", "db.execute(\"INSERT INTO t (a, b) VALUES (E'\\\\'', '--'); UPDATE catalog_offers SET a = 1\")"),
    # D2: a dollar-quoted body holding a ' flips it the same way
    ("db/migrations/900_x.sql", "INSERT INTO t (a, b) VALUES ($q$it's$q$, '--'); UPDATE catalog_offers SET a = 1;\n"),
    # T1: an f-string piece that starts inside a literal ('{a}')
    ("services/x.py", "db.execute(f\"INSERT INTO t (a, b) VALUES ('{a}', '--'); UPDATE catalog_offers SET a = 1\")"),
    # T3: a +-joined piece that starts inside a literal
    ("services/x.py", "db.execute(\"INSERT INTO t (a, b) VALUES ('\" + a + \"', '--'); UPDATE catalog_offers SET a = 1\")"),
    # --word read as a flag hides SET on the next line: in a .sql file and in a string
    ("db/migrations/900_x.sql", "UPDATE catalog_offers --note\nSET a = 1;\n"),
    ("services/x.py", "db.execute('UPDATE catalog_offers --note\\n SET a = 1')"),
    # an empty heredoc before the heredoc that holds the write
    ("scripts/x.sh", "cat <<EOF\nEOF\npsql <<EOF\nUPDATE catalog_offers -- why\nSET a = 1;\nEOF\n"),
]


@pytest.mark.parametrize("rel,source", _MISREAD_CASES)
def test_a_misread_literal_or_flag_cannot_hide_a_writer(rel, source):
    assert scan_source(rel, source)[0] == {"catalog_offers"}, source


def test_the_misread_cases_really_are_misread_by_the_strip_alone():
    """Proves each case above exercises the fallback: the comment-stripped reading alone loses the write,
    and the raw or --word reading finds it."""
    pattern = _TABLE_PATTERNS["catalog_offers"]
    for rel, source in _MISREAD_CASES[:7]:
        if rel.endswith(".py") and "{a}" in source:
            continue  # one f-string token in Python 3.11: no split there, kept as a guard for 3.12
        stripped = _collapse(_prepare(rel, source))
        assert not any(p.search(stripped) for p in pattern), source


def test_an_empty_heredoc_has_no_span_and_the_next_one_is_exact():
    source = _MISREAD_CASES[-1][1]
    assert [source[a:b] for a, b in _shell_sql_spans(source)] == ["UPDATE catalog_offers -- why\nSET a = 1;"]


def test_a_constant_assigned_after_a_function_still_resolves():
    """A module constant assigned below a function is not that function's parameter. be#3012 bound its audit table
    after a def, and the old rule scanned from the def's parameters through the body to `NAME =` and called it bound
    twice; the table is written through `public.{NAME}`."""
    source = (
        "def close(purchase_id: str, *, fence: Mapping[str, Any],\n          audit: Mapping[str, Any]) -> bool:\n"
        '    """End one row."""\n    return True\n'
        '#: the close\'s record\nAUDIT_TABLE = "a2a_rail_held_wait_close_audit"\n'
        '_SQL = f"INSERT INTO public.{AUDIT_TABLE} (a) VALUES (1)"\n'
        "async def ready():\n    return await check(AUDIT_TABLE, f\"public.{AUDIT_TABLE}\")\n"
    )
    assert scan_source("db/example.py", source) == (set(), False)
    assert scan_source("db/example.py", source.replace("a2a_rail_held_wait_close_audit", "catalog_offers")) == (
        {"catalog_offers"}, False)
