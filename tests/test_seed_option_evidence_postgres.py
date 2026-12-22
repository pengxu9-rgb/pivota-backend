"""A seed's option evidence through both apply executors on real PostgreSQL. Never run against production."""
import copy
import json
import os

import pytest

from tests.test_curated_primary_readiness_postgres import readiness_db  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL", "").startswith("postgres"), reason="requires test PostgreSQL"
)


@pytest.mark.parametrize("batch", [False, True])
async def test_the_block_survives_jsonb_and_leaves_with_the_flag(readiness_db, batch, monkeypatch):  # noqa: F811
    from services.catalog_enrichment_agent.apply import apply_ingest_plan
    from services.catalog_enrichment_agent.ingestion import ingest_validated_jsonl
    from services.curated_brand_feed import shopify_product_to_record
    from services.seed_option_evidence import OPTION_EVIDENCE_FLAG, OPTION_EVIDENCE_KEY, valid_option_evidence

    ids = [450000093000109, 45000009300011, 450000093000101, 450000093000102]  # jsonb sorts keys by length
    pairs = [("Fig", "3 g"), ("Fig", "1 g"), ("Rosé", "3 g"), ("Rosé", "1 g")]
    product = {
        "id": 930000201, "handle": "option-lip-balm", "vendor": "Example Options", "title": "Option Lip Balm",
        "product_type": "Lip Balm", "tags": ["Lip"],
        "body_html": "<p>A tinted lip balm with a soft finish. Apply to clean lips morning and night. For "
                     "external use only.</p>",
        "images": [{"src": "https://cdn.example/files/balm.jpg"}],
        "options": [{"name": "Shade", "position": 1, "values": ["Fig", "Rosé"]},
                    {"name": "Size", "position": 2, "values": ["3 g", "1 g"]}],
        "variants": [{"id": i, "price": "24.00", "available": True, "title": " / ".join(p),
                      "option1": p[0], "option2": p[1], "option3": None} for i, p in zip(ids, pairs)],
    }

    async def stored():
        record = shopify_product_to_record(product, domain="option-store.example", category_path="beauty",
                                           currency="USD", brand_override="Example Options",
                                           emit_native_variants=True)
        plan = ingest_validated_jsonl([record], market="US")
        await apply_ingest_plan(copy.deepcopy(plan), db=readiness_db, batch=batch, batch_label="options_pg")
        row = await readiness_db.fetch_val(
            "SELECT seed_data FROM external_product_seeds WHERE attached_product_key = :k",
            {"k": plan["pdps"][0]["product_key"]})
        return json.loads(row)

    monkeypatch.setenv(OPTION_EVIDENCE_FLAG, "1")
    seed = await stored()
    got = valid_option_evidence(seed[OPTION_EVIDENCE_KEY])
    assert got["options"] == [{"name": "Shade", "values": ["Fig", "Rosé"]}, {"name": "Size", "values": ["3 g", "1 g"]}]
    assert got["variants"] == {str(i): list(p) for i, p in zip(ids, pairs)}
    assert got["all_values_seen"] is True
    assert {v["variant_id"] for v in seed["variants"]} == set(got["variants"])

    monkeypatch.delenv(OPTION_EVIDENCE_FLAG)
    assert OPTION_EVIDENCE_KEY not in await stored()
