"""Request-judge rows change NO existing identity reader, on POSTGRES.

The write-back of live get_offers keeps its memberships in their own table (migration 305), so the
readers that serve today must answer exactly as before when such rows exist, even rows anchored on the
very listings, signature and content_key a call names:

  * the group lane's resolved-group read and the catalog arm (routes/agent_shop_gateway
    `_read_resolved_members` / `_fetch_resolved_group` / `_catalog_offers_statement`), driven through the
    REAL offers.resolve handler with the group lane on and the catalog arm off and resolved-only;
  * the autogrouper's cluster read (services/product_group_autogrouper `_build_cluster_query`).

The scratch schema, rows and handler harness are the group-sibling Postgres suite's. Domains here are
`.invalid`; the suite's own listing hosts are its fixtures.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tests.test_offers_resolve_group_siblings_postgres import (  # noqa: F401  (schema_engine: the fixture)
    BRAND_PK,
    BRAND_SIG,
    CK,
    RETAILER2_PK,
    RETAILER_PK,
    RETAILER_SIG,
    _MIGRATIONS,
    _resolve,
    _rows,
    pytestmark,
    schema_engine,
)

ARM_FLAG = "OFFERS_CATALOG_ARM_RESOLVED_ONLY"
_SOURCE_KEYS = ("source", "status", "members", "resolved", "resolved_only", "rows")


def _build_tables(engine) -> None:
    with engine.begin() as c:
        c.exec_driver_sql((_MIGRATIONS / "045_product_groups.sql").read_text())
        c.exec_driver_sql((_MIGRATIONS / "305_identity_lane_memberships.sql").read_text())
        c.exec_driver_sql("DELETE FROM identity_lane_memberships")


def _lane_rows(engine) -> int:
    """Request-judge rows anchored on every key the calls below name, active, reverted and withdrawn."""
    from sqlalchemy import text

    anchors = [BRAND_PK, RETAILER_PK, RETAILER2_PK, RETAILER_SIG, BRAND_SIG, CK]
    n = 0
    with engine.begin() as c:
        for i, anchor in enumerate(anchors):
            for j, status in enumerate(("active", "reverted", "withdrawn")):
                c.execute(text(
                    "INSERT INTO identity_lane_memberships (anchor_kind, anchor_key, seller_domain, store_product_id,"
                    " store_variant_id, market, source, found_by, stage, verdict, grain, fields_agreed,"
                    " judge_version, matcher_model, sceptic_model, matcher_prompt_version, sceptic_prompt_version,"
                    " input_fingerprint, status, first_verdict, created_at, last_judged_at, reverted_reason,"
                    " reverted_fingerprint, reverted_judge_version, reverted_matcher_model, reverted_sceptic_model,"
                    " reverted_matcher_prompt_version, reverted_sceptic_prompt_version)"
                    " VALUES ('product_key', :a, :d, :pid, :vid, 'US', 'shopify_door', 'door_search', 'request_judge',"
                    "         'confirmed', 'variant', 'brand,size', 'lj.v2', 'model-m-1', 'model-s-1', 'p2', 'p2', :fp,"
                    "         :st, 'confirmed', NOW(), NOW(), :reason, :cfp, :cjv, :cm, :cs, :cmp, :csp)"
                ), {"a": anchor, "d": f"seller-{i}-{j}.invalid", "pid": str(1000 + i), "vid": str(2000 + j),
                    "fp": "e" * 64, "st": status,
                    # A reverted row carries its cause (the table's CHECK); the others carry none.
                    **({"reason": "veto", "cfp": "f" * 64, "cjv": "lj.v2", "cm": "model-m-1", "cs": "model-s-1",
                        "cmp": "p2", "csp": "p2"} if status == "reverted" else
                       {"reason": None, "cfp": None, "cjv": None, "cm": None, "cs": None, "cmp": None,
                        "csp": None})})
                n += 1
    return n


def _snapshot(engine, monkeypatch):
    from sqlalchemy import text

    from services.product_group_autogrouper import _build_cluster_query

    out = {}
    for ident in (RETAILER_SIG, RETAILER_PK, BRAND_SIG, CK):
        for arm in ("off", "on"):
            monkeypatch.setenv(ARM_FLAG, arm)
            res = _resolve(monkeypatch, ident, flag="1")
            out[(ident, arm)] = (
                sorted((o["offer_id"], o.get("price_comparable")) for o in res["offers"]),
                res.get("best_price_offer_id"),
                sorted(tuple(str(s.get(k)) for k in _SOURCE_KEYS) for s in res["metadata"]["sources"]),
            )
    sql, params = _build_cluster_query(content_key=CK, merchant_id=None, limit=50)
    with engine.connect() as c:
        out["autogrouper"] = [tuple(r) for r in c.execute(text(sql), params)]
    return out


def _check(engine, monkeypatch, *, resolved: bool) -> None:
    _rows(engine, retailer_checked=datetime.now(timezone.utc) - timedelta(days=1), resolved=resolved)
    _build_tables(engine)
    before = _snapshot(engine, monkeypatch)
    assert before["autogrouper"], "the cluster read sees the suite's listings"
    assert any(v[0] for k, v in before.items() if k != "autogrouper"), "the handler serves offers to compare"
    assert _lane_rows(engine) == 18
    after = _snapshot(engine, monkeypatch)
    assert after == before


def test_a_resolved_group_reads_the_same_with_request_judge_rows_present(schema_engine, monkeypatch):  # noqa: F811
    _check(schema_engine, monkeypatch, resolved=True)


def test_an_unresolved_group_reads_the_same_with_request_judge_rows_present(schema_engine, monkeypatch):  # noqa: F811
    _check(schema_engine, monkeypatch, resolved=False)
