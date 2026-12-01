"""Render the SQL statements ADR-033 P4 changed, as text, for tests/test_seller_exclusion_flag_off_sql.py.

Two kinds of statement:

  LITERAL  a string literal (plain or f-string) in a module, found by AST. Rendered as its constant text, with the
           P4 exclusion fragments (FRAGMENT_NAMES) rendered as "" (what each returns with SELLER_EXCLUSION off: the
           test holds that too), and every other embedded expression as `{<its source>}`, so the rendering is a
           deterministic picture of the statement's template. A literal counts when it reads one of the three
           marked tables (TABLES) and names SELECT; its id is its ordinal among those in the file.
  DRIVEN   a statement only a call builds (a composition of fragments): rendered by calling the real code with
           SELLER_EXCLUSION off (`driven_statements`).

tests/fixtures/seller_exclusion_flag_off_sql_v1.json was written by running `python tests/seller_exclusion_sql_render.py
--write <fixture>` against the tree P4 started from (claude/adr033-p3-exclusion-mark, f51f18019), with the site list
the P4 tree gives (`--sites`). The test renders the same statements in this tree with the switch off and compares.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import pathlib
import sys
from typing import Any, Dict, List

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

TABLES = ("external_product_seeds", "catalog_offers", "catalog_products")
FILES = (
    "routes/agent_shop_gateway.py",
    "routes/agent_api.py",
    "services/agent_pdp_view_assembler.py",
    "services/pivot_query_service.py",
)
#: The P4 fragments, by the name a literal calls them under.
FRAGMENT_NAMES = (
    "_seed_exclusion_clause",
    "offer_exclusion_clause",
    "product_exclusion_clause",
    "mark_clause",
    "_offer_exclusion",
)


def _is_fragment(node: ast.AST) -> bool:
    src = ast.unparse(node)
    return any(name in src for name in FRAGMENT_NAMES)


def _literals(relpath: str) -> List[ast.AST]:
    tree = ast.parse((REPO / relpath).read_text("utf-8"))
    inner = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for v in node.values:
                inner.add(id(v))
                if isinstance(v, ast.FormattedValue):
                    for sub in ast.walk(v):
                        inner.add(id(sub))
    out = []
    for node in ast.walk(tree):
        if id(node) in inner:
            continue
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value for v in node.values if isinstance(v, ast.Constant))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if "SELECT" in text and any(t in text for t in TABLES):
            out.append(node)
    out.sort(key=lambda n: (n.lineno, n.col_offset))
    return out


def render_literal(node: ast.AST) -> str:
    if isinstance(node, ast.Constant):
        return node.value
    parts = []
    for v in node.values:
        if isinstance(v, ast.Constant):
            parts.append(v.value)
        elif _is_fragment(v.value):
            parts.append("")
        else:
            parts.append("{" + ast.unparse(v.value) + "}")
    return "".join(parts)


def fragment_sites() -> Dict[str, List[int]]:
    """Per file, the ordinals of the literals that carry a P4 fragment (in THIS tree)."""
    out: Dict[str, List[int]] = {}
    for relpath in FILES:
        lits = _literals(relpath)
        out[relpath] = [i for i, node in enumerate(lits)
                        if isinstance(node, ast.JoinedStr)
                        and any(isinstance(v, ast.FormattedValue) and _is_fragment(v.value) for v in node.values)]
    return out


def render_sites(sites: Dict[str, List[int]]) -> Dict[str, str]:
    out = {}
    for relpath, ordinals in sites.items():
        lits = _literals(relpath)
        for i in ordinals:
            out[f"{relpath}#{i}"] = render_literal(lits[i])
    return out


def render_seed_sites(relpath: str):
    """Each f-string seed statement of `relpath` (line, SQL): the quarantine fragment, the P4 exclusion fragment
    and the serving column list rendered for real (the exclusion fragment as the switch now says), every other
    expression as `1=1` (tests/test_seed_raw_query_quarantine.py's method)."""
    from services.external_seed_search import (
        EXTERNAL_SEED_SERVING_SELECT_LIST,
        build_seed_quarantine_anti_join,
        seed_exclusion_clause,
    )

    out = []
    for node in ast.walk(ast.parse((REPO / relpath).read_text("utf-8"))):
        if not isinstance(node, ast.JoinedStr):
            continue
        literal = "".join(v.value for v in node.values if isinstance(v, ast.Constant))
        if "external_product_seeds" not in literal or "FROM" not in literal:
            continue
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(v.value)
                continue
            src = ast.unparse(v.value)
            if "_seed_exclusion_clause" in src:
                parts.append(seed_exclusion_clause())
            elif "_seed_quarantine_clause" in src:
                parts.append(build_seed_quarantine_anti_join())
            elif "_EXTERNAL_SEED_SERVING_SELECT_LIST" in src:
                parts.append(EXTERNAL_SEED_SERVING_SELECT_LIST)
            else:
                parts.append("1=1")
        out.append((node.lineno, "".join(parts)))
    return out


class _CaptureDb:
    def __init__(self):
        self.sql: List[str] = []

    async def fetch_all(self, query, values=None):
        self.sql.append(query if isinstance(query, str) else str(query))
        return []

    async def fetch_one(self, query, values=None):
        self.sql.append(query if isinstance(query, str) else str(query))
        return None

    async def fetch_val(self, query, values=None):
        self.sql.append(query if isinstance(query, str) else str(query))
        return 0

    async def execute(self, query, values=None):
        self.sql.append(query if isinstance(query, str) else str(query))
        return None


def _compile(stmt) -> str:
    from sqlalchemy.dialects import postgresql

    return str(stmt.compile(dialect=postgresql.dialect()))


def driven_statements() -> Dict[str, str]:
    """The statements a call composes, rendered with SELLER_EXCLUSION off (it is popped for the call)."""
    saved = os.environ.pop("SELLER_EXCLUSION", None)
    try:
        return asyncio.run(_driven())
    finally:
        if saved is not None:
            os.environ["SELLER_EXCLUSION"] = saved


async def _driven() -> Dict[str, str]:
    out: Dict[str, str] = {}
    from services import external_seed_search as ess

    db = _CaptureDb()
    for kwargs in ({"query": "serum"}, {"query": "vitamin c serum", "fast_multiterm": True},
                   {"query": None, "include_total_count": False}):
        before = len(db.sql)
        try:
            await ess.fetch_external_seed_rows(database=db, market="US", limit=10, **kwargs)
        except Exception as exc:  # noqa: BLE001 - a capture that fails is recorded as such
            db.sql.append(f"<error {type(exc).__name__}>")
        for j, sql in enumerate(db.sql[before:]):
            out[f"fetch_external_seed_rows[{kwargs!r}]#{j}"] = sql

    from routes import agent_shop_gateway as gw

    for resolved_only in (False, True):
        out[f"_catalog_offers_statement(resolved_only={resolved_only})"] = gw._catalog_offers_statement(
            "", "", resolved_only=resolved_only)
        out[f"_catalog_offers_statement(price, resolved_only={resolved_only})"] = gw._catalog_offers_statement(
            " price_select,", " price_order,", resolved_only=resolved_only)

    from jobs import agent_pdp_view_reconciler_cron as rc

    out["_truth_cte"] = rc._truth_cte()

    from services import canonical_sitemap_candidates as csc

    for widen in (False, True):
        out[f"sitemap_candidate_filter(widen={widen})"] = _compile(csc.sitemap_candidate_filter(widen=widen))
        out[f"sitemap_electable_filter(widen={widen})"] = _compile(csc.sitemap_electable_filter(widen=widen))

    from routes import pivota_canonical_routes as pcr

    captured: List[Any] = []

    async def _fetch_one(query, *a, **k):
        captured.append(query)
        return {"product_key": "pk"}

    async def _bounded(awaitable, operation):
        return await awaitable

    orig_fetch, orig_bounded = pcr.database.fetch_one, pcr._bounded_db
    pcr.database.fetch_one, pcr._bounded_db = _fetch_one, _bounded
    try:
        try:
            await pcr.get_canonical_pdp_by_signature("sig_abc123")
        except Exception:  # noqa: BLE001 - the shaping after the read may refuse the fake row; the read is captured
            pass
    finally:
        pcr.database.fetch_one, pcr._bounded_db = orig_fetch, orig_bounded
    if captured:
        out["get_canonical_pdp_by_signature#0"] = _compile(captured[0])
    return out


def render_all(sites: Dict[str, List[int]]) -> Dict[str, str]:
    return {**render_sites(sites), **driven_statements()}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--sites"]:
        print(json.dumps(fragment_sites(), indent=1, sort_keys=True))
    elif sys.argv[1:2] == ["--write"]:
        target = pathlib.Path(sys.argv[2])
        sites = json.loads(pathlib.Path(sys.argv[3]).read_text("utf-8"))
        target.write_text(json.dumps({"sites": sites, "statements": render_all(sites)}, indent=1, sort_keys=True)
                          + "\n", "utf-8")
    else:
        raise SystemExit("usage: --sites | --write <fixture> <sites.json>")
