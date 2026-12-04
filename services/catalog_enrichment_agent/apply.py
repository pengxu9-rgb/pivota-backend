"""Shared DB executor for the catalog-enrichment ingest plan.

`ingestion.ingest_validated_jsonl` produces a PURE plan (row dicts); this module
executes it against the DB in FK order (merchants → products → [skus → offers] →
seeds) with the same upsert SQL the `run_catalog_enrichment.py` CLI used. Extracted
so the CLI and the programmatic runner share ONE code path (no SQL drift — the
playbook's explicit goal). Behaviour-preserving move of the CLI's apply block.

Two executors share one set of SQL constants:
  - `apply_ingest_plan(..., batch=False)` — the original per-row path, unchanged
    for every existing caller (default byte-for-byte identical behaviour);
  - `apply_ingest_plan(..., batch=True)` — a round-trip-eliminating path that
    upserts each stage in chunked multi-row VALUES statements (services.
    catalog_enrichment_agent.bulk_writer). Same SQL, same guard, same audit; a
    failed chunk replays row-by-row so the per-row skip contract is preserved.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from services.catalog_enrichment_agent.bulk_writer import bulk_upsert
from services.catalog_enrichment_agent.ingestion import (
    AGENT_VERSION, SEED_IMAGE_URLS_SOURCE_KEY, _domain_of, derive_offer_id,
)
from services.seed_served_url import canonical_for_destination
from services.catalog_offer_writer_guard import (
    WriterAuditAccumulator,
    guard_catalog_offer_rows,
    make_batch_id,
    write_writer_audit_log,
)

logger = logging.getLogger("catalog_enrichment_agent.apply")

from services.seed_reactivation_audit import log_upsert_revivals, read_seed_statuses  # noqa: E402


# --- Stage upsert SQL (ONE source of truth for both the per-row and batched paths).
#     Each is a single-row `INSERT ... VALUES (...) ON CONFLICT <natural key> ...`
#     upsert, so a partially-applied batch + per-row replay can never duplicate a
#     row (bulk_writer idempotency precondition).

_MERCHANT_UPSERT_SQL = """
                INSERT INTO catalog_merchants
                  (merchant_id, merchant_name, primary_platform, status,
                   source_system, source_ref, metadata_json)
                VALUES
                  (:merchant_id, :merchant_name, :primary_platform, :status,
                   :source_system, :source_ref, CAST(:metadata_json AS jsonb))
                ON CONFLICT (merchant_id) DO UPDATE SET
                  merchant_name = COALESCE(EXCLUDED.merchant_name, catalog_merchants.merchant_name),
                  primary_platform = COALESCE(EXCLUDED.primary_platform, catalog_merchants.primary_platform),
                  status = EXCLUDED.status,
                  source_ref = COALESCE(EXCLUDED.source_ref, catalog_merchants.source_ref),
                  -- MERGED, not replaced. `catalog_merchants.metadata_json` is a
                  -- union of independently-owned key namespaces —
                  -- `brand_relationship` belongs to
                  -- services/brand_claim_service.set_merchant_brand_direct (a
                  -- verified ownership proof, and the ONLY value
                  -- classify_offer_type trusts to surface a brand-direct offer),
                  -- `observed`/`minted_by`/`adr`/`seller_identity` to
                  -- services/seller_identity.py, `ingested_from` to
                  -- services/catalog_sync_service.py. `EXCLUDED.metadata_json`
                  -- destroys all of them to write this lane's two keys. PR #1857
                  -- fixed the same shape for `status` in catalog_sync_service and
                  -- #1862 fixed it for this column there; this is the third
                  -- writer of the same column, and it must agree with the other
                  -- two about who owns what.
                  --
                  -- Not currently a measured data loss: the rows this arm UPDATEs
                  -- are keyed `agent_seed::<slug>` (ingestion.derive_merchant_id),
                  -- a namespace disjoint from the tenant `merch_*` ids brand
                  -- claims are written against, and the observed seller-of-record
                  -- row rides `_ENSURE_MERCHANT_INSERT_SQL` (DO NOTHING) instead
                  -- of this statement. It is fixed because a replace here and a
                  -- merge there is precisely the disagreement that produced the
                  -- original bug, and because `routes/catalog_routes.py` takes
                  -- `merchant_id` from the request body with no tenant scoping —
                  -- so an `agent_seed::` id CAN be pushed through
                  -- ingest_standard_products, which (post-#1862) merges its own
                  -- key into exactly these rows.
                  --
                  -- Both COALESCEs are load-bearing: `NULL || x` and `x || NULL`
                  -- are both NULL in Postgres, which would ERASE the column
                  -- rather than merely clobber it.
                  metadata_json = COALESCE(catalog_merchants.metadata_json, CAST('{}' AS JSONB))
                                  || COALESCE(EXCLUDED.metadata_json, CAST('{}' AS JSONB)),
                  updated_at = NOW()
                """

_PDP_UPSERT_SQL = """
                INSERT INTO catalog_products
                  (product_key, merchant_id, platform, source_product_id,
                   pivota_signature_id, pivota_canonical_url, pivota_signature_minted_at,
                   catalog_track, truth_tier, readiness_tier, source_system, source_domain,
                   title, description, brand, product_type, category,
                   category_path, category_kind, category_confidence, category_label_source,
                   canonical_url, image_url, product_payload, tags,
                   price_tier, use_case_tags, lifestyle_tags, demographic,
                   pdp_lifecycle_stage,
                   pdp_scope, pdp_scope_source, pdp_scope_set_at,
                   content_key, gtin, rating_value, rating_count)
                VALUES
                  (:product_key, :merchant_id, :platform, :source_product_id,
                   :pivota_signature_id, :pivota_canonical_url, :pivota_signature_minted_at,
                   :catalog_track, :truth_tier, :readiness_tier, :source_system, :source_domain,
                   :title, :description, :brand, :product_type, :category,
                   :category_path, :category_kind, :category_confidence, :category_label_source,
                   :canonical_url, :image_url, CAST(:product_payload AS jsonb),
                   CAST(:tags AS jsonb),
                   :price_tier,
                   CAST(:use_case_tags AS jsonb),
                   CAST(:lifestyle_tags AS jsonb),
                   :demographic,
                   :pdp_lifecycle_stage,
                   :pdp_scope, :pdp_scope_source, NOW(),
                   :content_key, :gtin, :rating_value, :rating_count)
                ON CONFLICT (product_key) DO UPDATE SET
                  pivota_signature_id = COALESCE(catalog_products.pivota_signature_id, EXCLUDED.pivota_signature_id),
                  pivota_canonical_url = COALESCE(catalog_products.pivota_canonical_url, EXCLUDED.pivota_canonical_url),
                  pivota_signature_minted_at = COALESCE(catalog_products.pivota_signature_minted_at, EXCLUDED.pivota_signature_minted_at),
                  -- Preserve the reviewed SG gloss classification if a replay
                  -- carries the old depth-two crawl label. A newly corrected
                  -- source path can still replace it.
                  category_path = CASE
                    WHEN catalog_products.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                     AND catalog_products.category_label_source = 'meitu_sg_gloss_reviewed_0920'
                     AND EXCLUDED.category_path = 'beauty/makeup'
                    THEN catalog_products.category_path ELSE EXCLUDED.category_path END,
                  category_kind = COALESCE(EXCLUDED.category_kind, catalog_products.category_kind),
                  source_domain = EXCLUDED.source_domain,
                  category_confidence = CASE
                    WHEN catalog_products.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                     AND catalog_products.category_label_source = 'meitu_sg_gloss_reviewed_0920'
                     AND EXCLUDED.category_path = 'beauty/makeup'
                    THEN catalog_products.category_confidence ELSE EXCLUDED.category_confidence END,
                  category_label_source = CASE
                    WHEN catalog_products.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                     AND catalog_products.category_label_source = 'meitu_sg_gloss_reviewed_0920'
                     AND EXCLUDED.category_path = 'beauty/makeup'
                    THEN catalog_products.category_label_source ELSE EXCLUDED.category_label_source END,
                  canonical_url = EXCLUDED.canonical_url,
                  image_url = EXCLUDED.image_url,
                  product_payload = EXCLUDED.product_payload,
                  tags = EXCLUDED.tags,
                  price_tier = EXCLUDED.price_tier,
                  use_case_tags = EXCLUDED.use_case_tags,
                  lifestyle_tags = EXCLUDED.lifestyle_tags,
                  demographic = EXCLUDED.demographic,
                  pdp_lifecycle_stage = EXCLUDED.pdp_lifecycle_stage,
                  pdp_scope = EXCLUDED.pdp_scope,
                  pdp_scope_source = EXCLUDED.pdp_scope_source,
                  pdp_scope_set_at = NOW(),
                  content_key = COALESCE(EXCLUDED.content_key, catalog_products.content_key),
                  gtin = COALESCE(EXCLUDED.gtin, catalog_products.gtin),
                  -- Review signal: a fresh value wins, but a NULL re-derivation
                  -- (page dropped its aggregateRating) never blanks a captured one.
                  rating_value = COALESCE(EXCLUDED.rating_value, catalog_products.rating_value),
                  rating_count = COALESCE(EXCLUDED.rating_count, catalog_products.rating_count),
                  updated_at = NOW()
                """

# THE ARBITER IS THE IDENTITY INDEX, NOT THE PK. catalog_skus has TWO unique
# constraints — the PK `sku_key` and `idx_catalog_skus_source_identity_v2
# (merchant_id, platform, product_key, source_variant_id)` (migration 123) — and
# Postgres infers ONE; it does not fall through to the other. This upsert named
# the PK, so a re-ingest of a product whose variant already exists under
# `services/catalog_variant_promoter`'s spelling of the SAME identity
# (`<pk>::v::<vid>` vs this lane's `<pk>::v:<vid>`) inserted a rival row, the
# identity index raised 23505, and the row was logged-and-skipped: the SKU was
# never refreshed and its offers pointed at a key that does not exist. 4,286
# promoter rows were adopted by the 2026-09-08 variant-identity backfill and now
# carry live offers, so this is a live production case, not a hypothetical.
#
# The DO UPDATE deliberately touches NO identity column: not `sku_key`, not
# `product_key`, not `merchant_id`/`platform`/`source_variant_id`. Renaming a
# primary key here would orphan every catalog_offers row keyed on the old one
# (catalog_offers has no FK to catch it). `_adopt_existing_sku_identities` is
# what makes the planned row agree with the row already holding the identity,
# before we ever get here.
#
# Keep prose OUT of the span between `VALUES` and `ON CONFLICT`:
# `bulk_writer.split_upsert_sql` partitions on exactly those two markers, so a
# comment placed there is swallowed into the VALUES tuple and breaks the bulk
# path. `CAST(... AS jsonb)` rather than `::jsonb` for the same family of reason
# — a `::` cast reads as a bind param to the multi-row rewriter.
_SKU_UPSERT_SQL = """
                    INSERT INTO catalog_skus
                      (sku_key, product_key, merchant_id, platform,
                       source_product_id, source_variant_id, source_domain, sku, barcode,
                       title, currency, image_url,
                       visible_attributes, visible_option_labels, ingredient_ids,
                       sku_payload, readiness_tier)
                    VALUES
                      (:sku_key, :product_key, :merchant_id, :platform,
                       :source_product_id, :source_variant_id, :source_domain, :sku, :barcode,
                       :title, :currency, :image_url,
                       CAST(:visible_attributes AS jsonb),
                       CAST(:visible_option_labels AS jsonb),
                       CAST(:ingredient_ids AS jsonb),
                       CAST(:sku_payload AS jsonb), :readiness_tier)
                    ON CONFLICT (merchant_id, platform, product_key, source_variant_id)
                    DO UPDATE SET
                      source_domain = EXCLUDED.source_domain,
                      barcode = EXCLUDED.barcode,
                      title = EXCLUDED.title,
                      image_url = EXCLUDED.image_url,
                      ingredient_ids = EXCLUDED.ingredient_ids,
                      -- MERGE, never replace. The row we land on may be one the
                      -- variant-identity backfill stamped with `variant_id_provenance`
                      -- / `source_system`, or one the promoter stamped with its own
                      -- provenance; `EXCLUDED.sku_payload` would erase both. COALESCE
                      -- because `NULL || jsonb` is NULL and the column is nullable.
                      sku_payload = COALESCE(catalog_skus.sku_payload, CAST('{}' AS jsonb))
                                    || EXCLUDED.sku_payload,
                      -- `readiness_tier` IS INSERT-ONLY HERE, deliberately, and it
                      -- stays that way now that the promoter's DO UPDATE moves the
                      -- tier UPWARD. This lane's plan rows carry 'referral_only',
                      -- the FLOOR of that ladder, and the row we land on may be one
                      -- the promoter or the variant-identity backfill wrote as
                      -- 'commerce_ready'. Adding `readiness_tier = EXCLUDED...`
                      -- would DOWNGRADE a purchasable SKU on every content re-sync;
                      -- adding the promoter's upward-only CASE would be a no-op,
                      -- because a floor value can never advance anything. Dropping
                      -- the column entirely is the honest spelling of both: a tier
                      -- is promoted by the lane that can prove the checkout, never
                      -- by a description refresh.
                      updated_at = NOW()
                    """

#: Resolve planned SKU identities against the rows that already hold them, in ONE
#: round trip. Keyed on `product_key` (`idx_catalog_skus_product_key`) rather than
#: a row-constructor `IN`, because the 4-tuple is matched in Python afterwards and
#: this shape is one the PREPARE gate can plan. Every SKU a plan writes names a
#: product_key, and a product's SKU count is small, so the over-read is bounded.
#:
#: `suppressed_at IS NULL` IS LOAD-BEARING. A suppressed row is one a withdrawal
#: took out of supply; adopting its key would resurrect it under a fresh title and
#: hang live offers off it. Excluding it here means the planned row is never
#: rewritten onto it — and `_adopt_existing_sku_identities` then sees the identity
#: as unheld, which is exactly the state `_SKU_SUPPRESSED_IDENTITY_SQL` below is
#: read to explain (the identity index covers suppressed rows too, so the INSERT
#: could not have landed anyway).
_SKU_IDENTITY_LOOKUP_SQL = """
                SELECT sku_key, merchant_id, platform, product_key, source_variant_id
                FROM catalog_skus
                WHERE product_key = ANY(:product_keys)
                  AND suppressed_at IS NULL
                """

#: The MIRROR of the lookup above, from the key side: which planned `sku_key`s are
#: already held, and under WHICH identity tuple. Needed because the two unique
#: constraints fail in opposite directions — the identity lookup finds the row that
#: holds our tuple, this one finds the row that holds our primary key while
#: describing a different tuple (a legacy `source_variant_id = 'default'`, or a
#: `catalog_skus.merchant_id` that drifted from its product's). That row is the one
#: `_SKU_IDENTITY_HEAL_SQL` repairs. Top-level literal with a `= ANY(:sku_keys)`
#: predicate so the repo PREPARE gate can plan it.
_SKU_KEY_HOLDER_LOOKUP_SQL = """
                SELECT sku_key, merchant_id, platform, product_key, source_variant_id
                FROM catalog_skus
                WHERE sku_key = ANY(:sku_keys)
                  AND suppressed_at IS NULL
                """

#: The rows the two lookups above deliberately cannot see. THIS IS THE GUARD, not a
#: classifier: it is the ONLY thing standing between a planned row and the
#: suppressed row holding its identity. Delete it and the INSERT does not fail —
#: `ON CONFLICT (merchant_id, platform, product_key, source_variant_id) DO UPDATE`
#: lands ON the suppressed row, refreshing a SKU a withdrawal took out of supply:
#: title, payload and `updated_at` rewritten, `suppressed_at` left in place, and the
#: whole thing counted in `skus` as a successful write (measured with this lookup
#: stubbed out: `skus: 1`, title replaced). Nothing downstream reports it.
#: (When the suppressed row holds our KEY rather than our identity the INSERT does
#: fail — a PK collision the identity arbiter cannot absorb — but that is the other
#: half of the case, not the whole of it.) A planned row caught here is counted
#: `skus_skipped_suppressed_identity` and its offers are dropped.
_SKU_SUPPRESSED_IDENTITY_SQL = """
                SELECT sku_key, merchant_id, platform, product_key, source_variant_id
                FROM catalog_skus
                WHERE product_key = ANY(:product_keys)
                  AND suppressed_at IS NOT NULL
                """

#: Heal ONE column of a stored row's identity — its `source_variant_id` — in place,
#: keeping its primary key. This is the drift the heal exists for: a legacy
#: `source_variant_id = 'default'` written before variant ids were captured, on the
#: row INGESTION's own key names. The stored row keeps its `sku_key`, so the live
#: `catalog_offers` rows keyed on it (there is no FK) stay attached to a row that
#: exists — the whole reason this is an UPDATE rather than a re-key.
#:
#: WHAT THIS STATEMENT DELIBERATELY DOES NOT TOUCH: `merchant_id` and `platform`.
#: A CONTENT RE-SYNC IS NOT ENTITLED TO DECIDE THEM, and the plan's copies of them
#: are not the pinned values the previous revision of this comment claimed:
#: `_prepare_seller_of_record` step 1 pins the plan's merchant to the existing
#: `catalog_products` row, and then step 3 OVERRIDES it whenever a VERIFIED
#: `brand_claims` tenant exists for the domain (the live claimed-attach path,
#: flowerbeauty.com) — while `_PDP_UPSERT_SQL` never moves
#: `catalog_products.merchant_id`. So on that path the plan's merchant differs from
#: the product's BY CONSTRUCTION, this heal fired on exactly that disagreement, and
#: an unbounded `SET merchant_id` silently moved the stored SKU to the claimed tenant
#: — splitting it from its own product. `platform` was pinned by nothing at all: a
#: shopify SKU could be re-pointed at external_seed by a re-ingest.
#:
#: `AND product_key = :product_key` IS THE OTHER HALF. `_SKU_KEY_HOLDER_LOOKUP_SQL`
#: finds the holder of our key by `sku_key` ALONE, so the row it returns may sit
#: under a DIFFERENT product; without this predicate the heal stole it.
#: `RETURNING sku_key` is how the caller learns whether a row was actually repaired:
#: `databases` + asyncpg returns no rowcount from `execute()`, so a silent no-match
#: would otherwise be counted as a heal.
_SKU_IDENTITY_HEAL_SQL = """
                UPDATE catalog_skus
                SET source_variant_id = :source_variant_id,
                    updated_at = NOW()
                WHERE sku_key = :sku_key
                  AND product_key = :product_key
                RETURNING sku_key
                """

_OFFER_UPSERT_SQL = """
                    INSERT INTO catalog_offers
                      (offer_id, sku_key, product_key, merchant_id,
                       catalog_track, truth_tier, readiness_tier, offer_mode,
                       offer_type, is_first_party,
                       channel, availability, inventory_quantity, currency,
                       list_price, merchant_effective_price, estimated_best_price,
                       price_confidence, source_system, source_ref, source_domain, offer_payload)
                    VALUES
                      (:offer_id, :sku_key, :product_key, :merchant_id,
                       :catalog_track, :truth_tier, :readiness_tier, :offer_mode,
                       :offer_type, :is_first_party,
                       :channel, :availability, :inventory_quantity, :currency,
                       :list_price, :merchant_effective_price, :estimated_best_price,
                       :price_confidence, :source_system, :source_ref, :source_domain,
                       CAST(:offer_payload AS jsonb))
                    ON CONFLICT (offer_id) DO UPDATE SET
                      -- BACKFILL-ONLY, never clobber. A re-ingest fills a NULL left by a run
                      -- that predates this column, but an offer_type another lane (or the
                      -- classifier) already decided outranks this plan's view of the row.
                      offer_type = COALESCE(catalog_offers.offer_type, EXCLUDED.offer_type),
                      -- offer_mode MUST move with the type it is paired to. Backfilling the
                      -- type alone would leave rows written before this change stranded as
                      -- (retailer, external_referral) — a pair this writer never emits and
                      -- the serving arm never selects, so a re-ingest would "heal" a row
                      -- that stays invisible. Mirrors external_offer_dual_write's pairing.
                      offer_mode = CASE
                          WHEN COALESCE(catalog_offers.offer_type, EXCLUDED.offer_type) = 'retailer'
                              THEN 'redirect'
                          ELSE catalog_offers.offer_mode
                      END,
                      -- is_first_party travels WITH the type (resolve_offer_type sets them
                      -- together): it moves only when this upsert is the one filling a NULL
                      -- type. Without it a re-apply stored (brand_direct, FALSE), which the
                      -- gateway's own-offer read (is_first_party IS TRUE) never serves and
                      -- scripts/relabel_offer_seller_type (offer_type IS NULL) never repairs.
                      is_first_party = CASE
                          WHEN catalog_offers.offer_type IS NULL AND EXCLUDED.offer_type IS NOT NULL
                              THEN EXCLUDED.is_first_party
                          ELSE catalog_offers.is_first_party
                      END,
                      availability = EXCLUDED.availability,
                      inventory_quantity = EXCLUDED.inventory_quantity,
                      -- The attached seed and merchant variants were reviewed
                      -- at SGD 30. A stale replay of the old SGD 28.20 capture
                      -- must not undo that repair. A new price can still win.
                      list_price = CASE
                        WHEN catalog_offers.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                         AND catalog_offers.offer_payload->>'meitu_sg_price_reviewed_0920' = 'SGD30'
                         AND catalog_offers.list_price = 30 AND EXCLUDED.list_price = 28.20
                        THEN catalog_offers.list_price ELSE EXCLUDED.list_price END,
                      merchant_effective_price = CASE
                        WHEN catalog_offers.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                         AND catalog_offers.offer_payload->>'meitu_sg_price_reviewed_0920' = 'SGD30'
                         AND catalog_offers.merchant_effective_price = 30 AND EXCLUDED.merchant_effective_price = 28.20
                        THEN catalog_offers.merchant_effective_price ELSE EXCLUDED.merchant_effective_price END,
                      estimated_best_price = CASE
                        WHEN catalog_offers.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                         AND catalog_offers.offer_payload->>'meitu_sg_price_reviewed_0920' = 'SGD30'
                         AND catalog_offers.estimated_best_price = 30 AND EXCLUDED.estimated_best_price = 28.20
                        THEN catalog_offers.estimated_best_price ELSE EXCLUDED.estimated_best_price END,
                      price_confidence = EXCLUDED.price_confidence,
                      source_domain = EXCLUDED.source_domain,
                      -- REVIVAL. An offer the retailer lane's shade fold retired ('fold_superseded',
                      -- OFFER_FOLD_SUPERSEDED_REASON) is written again only when a later crawl sells it again
                      -- (the shade came back, the sale ended): it comes back live. Every other suppression is
                      -- left exactly as it is -- its own lane decides it.
                      suppressed_at = CASE WHEN catalog_offers.suppression_reason = 'fold_superseded'
                                           THEN NULL ELSE catalog_offers.suppressed_at END,
                      suppression_reason = CASE WHEN catalog_offers.suppression_reason = 'fold_superseded'
                                                THEN NULL ELSE catalog_offers.suppression_reason END,
                      -- WHO VOUCHED for the stored price (external_offer_dual_write.PRICE_READ_SOURCE_KEY, set
                      -- by the attached-listing lane) survives a write that read no price: this plan did not
                      -- date the price, so the stored stamp and its source stand together.
                      -- _offer_upsert_sql_with_price_read drops that arm: a write that READ the price dated it
                      -- itself, so the old source no longer describes the stamp.
                      offer_payload = CASE
                        WHEN catalog_offers.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', chr(58), chr(58), '66a3c8a4')
                         AND catalog_offers.offer_payload->>'meitu_sg_price_reviewed_0920' = 'SGD30'
                         AND catalog_offers.list_price = 30 AND EXCLUDED.list_price = 28.20
                        THEN catalog_offers.offer_payload
                        WHEN catalog_offers.offer_payload->'price_read_source' IS NOT NULL
                        THEN EXCLUDED.offer_payload
                             || jsonb_build_object('price_read_source', catalog_offers.offer_payload->'price_read_source')
                        ELSE EXCLUDED.offer_payload END,
                      updated_at = NOW()
                    -- Reviewed native shade rows require a new reviewed storefront
                    -- observation. A generic re-ingest cannot replace their money or proof.
                    WHERE catalog_offers.offer_payload->'exact_retailer_shade_v1' IS NULL
                       OR EXCLUDED.offer_payload->'exact_retailer_shade_v1' IS NOT NULL
                    """

#: The final suppression reason of an offer the retailer-ingest shade fold RETIRED: an offer of this lane that
#: the fold no longer writes (a canonical at another page, a variant no longer folded, a second offer at a
#: listing the plan writes), and its shopify_markets siblings. Not `*_pending`, not self-reviving: only the
#: offer upsert above lifts it, and only when a later plan writes that same offer again.
OFFER_FOLD_SUPERSEDED_REASON = "fold_superseded"

#: The retire of ONE stale offer, in the apply's own transaction, after its upserts. It takes the offer only when
#: (1) it is still live and of a named source_system -- a row another lane suppressed keeps that lane's reason;
#: (2) it names what replaces it -- FAIL CLOSED: an offer with no `requires` and no `requires_any` is never
#: retired -- and those replacements are LIVE now, after this transaction's upserts: EVERY offer in `requires`
#: (a base offer: the product's own canonical, or the offers at its listing) and AT LEAST ONE in `requires_any`
#: (a Markets sibling: its base's replacements' own siblings for that market). An upsert that failed, an offer the
#: guard dropped, or a planned row another lane keeps suppressed never leaves a page without its replacement;
#: and (3) with keep_last_live, the product keeps at least one live offer of these source_systems outside this
#: apply's retire set -- a backstop: the retire never takes a product's last live lane offer. `updated_at` is
#: left as it is: readers order by it, and a retire is not an update of the offer.
RETIRE_OFFER_SQL = """
UPDATE catalog_offers AS x
   SET suppressed_at = NOW(),
       suppression_reason = CAST(:reason AS text),
       suppression_metadata = coalesce(x.suppression_metadata, '{}'::jsonb) || CAST(:meta AS jsonb)
 WHERE x.offer_id = CAST(:offer_id AS text)
   AND x.source_system = ANY(:source_systems)
   AND x.suppressed_at IS NULL
   AND cardinality(CAST(:requires AS text[])) + cardinality(CAST(:requires_any AS text[])) > 0
   AND (SELECT count(*) FROM catalog_offers r WHERE r.offer_id = ANY(:requires) AND r.suppressed_at IS NULL)
       = cardinality(CAST(:requires AS text[]))
   AND (cardinality(CAST(:requires_any AS text[])) = 0 OR EXISTS (
        SELECT 1 FROM catalog_offers a WHERE a.offer_id = ANY(:requires_any) AND a.suppressed_at IS NULL))
   AND (NOT CAST(:keep_last_live AS boolean) OR EXISTS (
        SELECT 1 FROM catalog_offers o
         WHERE o.product_key = x.product_key
           AND o.source_system = ANY(:source_systems)
           AND o.suppressed_at IS NULL
           AND o.offer_id <> ALL(:retire_ids)))
RETURNING x.offer_id
"""

#: Why RETIRE_OFFER_SQL left an offer: read in the same transaction, right after it declined.
RETIRE_DECLINED_SQL = """
SELECT (x.suppressed_at IS NULL) AS live,
       ((SELECT count(*) FROM catalog_offers r WHERE r.offer_id = ANY(:requires) AND r.suppressed_at IS NULL)
        = cardinality(CAST(:requires AS text[]))
        AND (cardinality(CAST(:requires_any AS text[])) = 0 OR EXISTS (
             SELECT 1 FROM catalog_offers a WHERE a.offer_id = ANY(:requires_any) AND a.suppressed_at IS NULL))
       ) AS replacement_live,
       EXISTS (SELECT 1 FROM catalog_offers o
                WHERE o.product_key = x.product_key
                  AND o.source_system = ANY(:source_systems)
                  AND o.suppressed_at IS NULL
                  AND o.offer_id <> ALL(:retire_ids)) AS other_live
  FROM catalog_offers x
 WHERE x.offer_id = CAST(:offer_id AS text)
   AND x.source_system = ANY(:source_systems)
"""


async def _retire_one(database: Any, *, offer_id: str, systems: List[str], requires: List[str],
                      requires_any: List[str], reason: str, meta: str, keep_last_live: bool,
                      retire_ids: List[str]) -> Optional[str]:
    """Retire one offer under RETIRE_OFFER_SQL: None when retired, else why it was left. An offer naming no
    replacement at all is never written to (no_replacement) -- the statement refuses it as well."""
    values = {"offer_id": offer_id, "source_systems": systems, "requires": requires, "requires_any": requires_any,
              "retire_ids": retire_ids}
    if requires or requires_any:
        if await database.fetch_all(RETIRE_OFFER_SQL, {**values, "reason": reason, "meta": meta,
                                                      "keep_last_live": keep_last_live}):
            return None
    row = await database.fetch_one(RETIRE_DECLINED_SQL, values)
    if row is None or not row["live"]:
        return "not_live"
    if not (requires or requires_any):
        return "no_replacement"
    if not row["replacement_live"]:
        return "replacement_not_live"
    return "kept_last_live"


async def _retire_offers(database: Any, retire: Dict[str, Any], *, landed: Any = ()) -> Dict[str, Any]:
    """Retire the stale offers a caller classified, per offer, only behind their replacements.

    `retire`: reason, meta, source_systems, sibling_source_systems, and `offers` -- each {offer_id, requires: the
    offer_ids that replace it, siblings: [{offer_id, requires_any}]}. `landed`: the offer_ids this transaction's
    upserts wrote. An offer that names no replacement is left (no_replacement: fail closed). An offer whose
    replacement did not land here is left (replacement_not_written), so one failed row never retires the offer it
    was meant to replace, and never stops the rest of the host either. A sibling is retired only behind its
    retired base AND only when one of its `requires_any` (its base's replacements' own siblings for that market)
    is live: otherwise the market keeps the page it still sells (sibling_replacement_not_live). Returns what was
    retired and, by reason, what was left."""
    landed = set(landed or ())
    reason, systems = retire["reason"], sorted(set(retire.get("source_systems") or []))
    sibling_systems = sorted(set(retire.get("sibling_source_systems") or []))
    offers = sorted(retire.get("offers") or [], key=lambda o: str(o["offer_id"]))
    retire_ids = sorted(str(o["offer_id"]) for o in offers)
    out: Dict[str, Any] = {"reason": reason, "offer_ids": [], "sibling_offer_ids": [], "left": {}}

    def stamp(extra: Dict[str, Any]) -> str:
        return json.dumps({"fold_retire": {**(retire.get("meta") or {}), **extra}}, ensure_ascii=False,
                          sort_keys=True, default=str)

    for o in offers:
        offer_id, requires = str(o["offer_id"]), sorted(set(str(r) for r in o.get("requires") or ()))
        if not requires:
            out["left"].setdefault("no_replacement", []).append(offer_id)
            continue
        if not set(requires) <= landed:
            out["left"].setdefault("replacement_not_written", []).append(offer_id)
            continue
        why = await _retire_one(database, offer_id=offer_id, systems=systems, requires=requires, requires_any=[],
                                reason=reason, meta=stamp({"why": o.get("why")}), keep_last_live=True,
                                retire_ids=retire_ids)
        if why:
            out["left"].setdefault(why, []).append(offer_id)
            continue
        out["offer_ids"].append(offer_id)
        for sib in o.get("siblings") or ():
            sib_requires_any = sorted(set(str(r) for r in sib.get("requires_any") or ()))
            sib_why = await _retire_one(database, offer_id=str(sib["offer_id"]), systems=sibling_systems,
                                        requires=[], requires_any=sib_requires_any, reason=reason,
                                        meta=stamp({"why": "sibling", "base_offer_id": offer_id}),
                                        keep_last_live=False, retire_ids=retire_ids)
            if sib_why is None:
                out["sibling_offer_ids"].append(str(sib["offer_id"]))
            elif sib_why != "not_live":  # a capture never ran for that market: nothing to retire
                out["left"].setdefault(f"sibling_{sib_why}", []).append(str(sib["offer_id"]))
    return out


def _offer_upsert_sql_with_market(sql: str) -> str:
    """`_OFFER_UPSERT_SQL` with `market` as an INSERT column: the statement for offer rows whose
    writer DECLARED a destination market (ingestion._build_offer_inserts(market=...); the
    retailer_ingest lane, multi-market storefronts ADR section 3.4 item 3).

    Derived from the one statement rather than spelled twice, so the two can never drift, and
    refused unless it changed exactly the two places it must. `market` is written on INSERT only,
    like `currency`: ON CONFLICT refreshes neither, so a re-ingest never restamps an existing row's
    market (a legacy row this plan collides with keeps its stamp -- the retailer_ingest readback then
    reports the disagreement instead of hiding it; scripts/restamp_offer_market.py is the reviewed way to
    move an existing row's market, e.g. the SG stores' default-'US' offers).
    Rows that declare no market keep using `_OFFER_UPSERT_SQL` itself, byte for byte."""
    cols_old = "offer_type, is_first_party,\n"
    vals_old = ":offer_type, :is_first_party,\n"
    if sql.count(cols_old) != 1 or sql.count(vals_old) != 1:
        raise RuntimeError("_OFFER_UPSERT_SQL changed shape; update _offer_upsert_sql_with_market")
    return (sql.replace(cols_old, "offer_type, is_first_party, market,\n")
               .replace(vals_old, ":offer_type, :is_first_party, :market,\n"))


_OFFER_UPSERT_MARKET_SQL = _offer_upsert_sql_with_market(_OFFER_UPSERT_SQL)


def _offer_upsert_sql_with_price_read(sql: str) -> str:
    """`sql` that also dates the price it writes: `price_checked_at = NOW()` (migration 246).

    ONLY for a plan whose caller read every offer price from the merchant in this execution
    (`apply_ingest_plan(price_read=True)`: the retailer_ingest drain's storefront crawl). Every
    other caller -- a Gemini answer, a replayed JSONL plan, an affiliate feed, a seed rebuild --
    keeps the statement it ran before, byte for byte; for those rows the 246 trigger still clears
    the stamp whenever the price moves without one.

    Under the reviewed SGD 30 hold above, the stored price is kept rather than this run's read, so
    the stored stamp is kept with it: a price this run did not write is not a price this run dated.

    A row stored in ANOTHER currency is never dated. The upsert writes `currency` on insert only, so
    this run's amount lands under the stored label (the post-apply readback then fails the job, after
    the commit): that amount is not a price read in the row's currency, so its stamp is NULL -- what
    the 246 trigger would have left -- never NOW().

    NOW() is the WRITE time. The read it dates happened earlier in the same execution, before the
    catalog write lock (at most WRITE_LOCK wait, ~10 min): a stamp can overstate freshness by that much.

    Derived from the one statement, like `_offer_upsert_sql_with_market`, and refused unless it
    changed exactly the places it must (and dropped the price_read_source keep-arm: this write dated the
    price itself)."""
    cols_old = "source_domain, offer_payload)\n"
    vals_old = "CAST(:offer_payload AS jsonb))\n"
    set_old = "                      updated_at = NOW()\n"
    keep_source = ("                        WHEN catalog_offers.offer_payload->'price_read_source' IS NOT NULL\n"
                   "                        THEN EXCLUDED.offer_payload\n"
                   "                             || jsonb_build_object('price_read_source', "
                   "catalog_offers.offer_payload->'price_read_source')\n")
    if any(sql.count(old) != 1 for old in (cols_old, vals_old, set_old, keep_source)):
        raise RuntimeError("_OFFER_UPSERT_SQL changed shape; update _offer_upsert_sql_with_price_read")
    hold = ("catalog_offers.product_key = concat('ext', chr(58), 'jungsaemmool-lip-pression-metal-serum-gloss', "
            "chr(58), chr(58), '66a3c8a4')\n"
            "                         AND catalog_offers.offer_payload->>'meitu_sg_price_reviewed_0920' = 'SGD30'\n"
            "                         AND catalog_offers.list_price = 30 AND EXCLUDED.list_price = 28.20")
    # Matched whole, anchored on the list_price CASE that applies it (offer_payload repeats the predicate):
    # an edit to any of its lines must stop this derivation, not leave the stamp keyed to a stale hold.
    if sql.count("list_price = CASE\n                        WHEN " + hold + "\n") != 1:
        raise RuntimeError("_OFFER_UPSERT_SQL's reviewed-price hold changed; update _offer_upsert_sql_with_price_read")
    return (sql.replace(keep_source, "")
               .replace(cols_old, "source_domain, offer_payload, price_checked_at)\n")
               .replace(vals_old, "CAST(:offer_payload AS jsonb), NOW())\n")
               .replace(set_old, "                      price_checked_at = CASE\n"
                                 f"                        WHEN {hold}\n"
                                 "                        THEN catalog_offers.price_checked_at\n"
                                 "                        WHEN catalog_offers.currency IS DISTINCT FROM EXCLUDED.currency THEN NULL\n"
                                 "                        ELSE EXCLUDED.price_checked_at END,\n"
                        + set_old))


_OFFER_UPSERT_PRICE_READ_SQL = _offer_upsert_sql_with_price_read(_OFFER_UPSERT_SQL)
_OFFER_UPSERT_MARKET_PRICE_READ_SQL = _offer_upsert_sql_with_price_read(_OFFER_UPSERT_MARKET_SQL)


def _offer_sql_for(row: Dict[str, Any], *, price_read: bool = False) -> str:
    """The upsert for one offer row: with `market` only when its writer declared one, and dating
    the price only when the plan's caller read it (`_offer_upsert_sql_with_price_read`)."""
    if row.get("market") is not None:
        return _OFFER_UPSERT_MARKET_PRICE_READ_SQL if price_read else _OFFER_UPSERT_MARKET_SQL
    return _OFFER_UPSERT_PRICE_READ_SQL if price_read else _OFFER_UPSERT_SQL


async def _offer_price_check_present(database: Any) -> bool:
    """Does THIS database's catalog_offers carry price_checked_at? Never raises: a failed read
    (SQLite has no pg_attribute) is "absent", and the apply writes the statement it wrote before 246.
    Asked of the apply's own connection, outside its write transaction (external_offer_dual_write asks
    the global one)."""
    from services.external_offer_dual_write import PRICE_CHECK_COLUMN_SQL
    try:
        row = await database.fetch_one(PRICE_CHECK_COLUMN_SQL)
        return bool(row and row["present"])
    except Exception:  # noqa: BLE001
        return False


def _refuse_offer_market_currency_mismatch(plan: Dict[str, Any]) -> None:
    """Currency = market at the write chokepoint, before ANY row of the plan is written: an offer
    row that declares a market must be priced in that market's currency (region_pricing.
    require_market_currency, the same rule ingestion applies when it builds the row). A plan built
    or edited anywhere else cannot reach the table with USD money stamped 'AU'. Raises ValueError."""
    from services.region_pricing import require_market_currency

    for offer in plan.get("offers") or []:
        if offer.get("market") is not None:
            try:
                require_market_currency(offer["market"], offer.get("currency"))
            except ValueError as exc:
                raise ValueError(f"offer {offer.get('offer_id')}: {exc}") from None


def _with_offer_write_defaults(rows: list) -> list:
    """Guarantee every bind `_OFFER_UPSERT_SQL` names, for rows built elsewhere.

    `offer_type` and `is_first_party` became INSERT columns so curated retailer offers land
    servable (the gateway's catalog_offers arm selects on `offer_type='retailer'`). Any
    producer that assembles offer rows without them — a caller predating this, a script
    building a plan by hand — would otherwise fail the whole statement on a missing bind.

    `offer_type` defaults to NULL, which is not a guess but the truth: an unknown seller
    type stays unknown (`services/offer_seller_identity` refuses to infer one), and the
    column is nullable precisely to carry that. `is_first_party` defaults FALSE, matching
    the column's own server default — it is a claim, and an unmade claim is false.

    `market` is deliberately NOT bound by this statement. It is NOT NULL DEFAULT 'US'
    (db/catalog.py:300), so binding it buys nothing and costs a way to write NULL into a
    NOT NULL column: each offer writes inside its own SAVEPOINT, so such a row is dropped
    and merely logged — offers of unrelated producers vanishing while `counts` still reads
    plausible. CI caught exactly that (18 real-Postgres failures, every one "offers: 0").

    NOTE the asymmetry: `offer_type` uses setdefault (NULL is a legal, meaningful value)
    while `is_first_party` coerces a present-but-None value too. Rows here are not only
    plan rows — `tests/test_sku_identity_upserts_postgres._full_row` and any producer that
    mirrors the bind list supply every name the statement binds with value None, so a
    setdefault would leave None in a NOT NULL column and drop the row.
    """
    for row in rows:
        row.setdefault("offer_type", None)
        if row.get("is_first_party") is None:
            row["is_first_party"] = False
    return rows


_SEED_UPSERT_SQL = """
                INSERT INTO external_product_seeds
                  (id, external_product_id, market, tool, title, image_url,
                   price_amount, price_currency, destination_url,
                   canonical_url, domain, attached_product_key, status,
                   availability, seed_data, seller_ref, seed_kind, created_by_employee_id)
                VALUES
                  (:id, :external_product_id, :market, :tool, :title, :image_url,
                   :price_amount, :price_currency, :destination_url,
                   :canonical_url, :domain, :attached_product_key, :status,
                   :availability, CAST(:seed_data AS jsonb), :seller_ref, :seed_kind,
                   'system/catalog_enrichment_agent')
                ON CONFLICT (id) DO UPDATE SET
                  external_product_id = EXCLUDED.external_product_id,
                  attached_product_key = EXCLUDED.attached_product_key,
                  destination_url = EXCLUDED.destination_url,
                  canonical_url = EXCLUDED.canonical_url,
                  image_url = EXCLUDED.image_url,
                  price_amount = EXCLUDED.price_amount,
                  -- REFRESHED BECAUSE `seed_data` IS. `seed_data = EXCLUDED.seed_data` below
                  -- rewrites the nested `variants[].currency`, so leaving this column at its
                  -- first-written value splits the row against its own JSON --
                  -- `external_seed_audit.detect_price_currency_mismatch` compares exactly those
                  -- two, `price_currency_mismatch` is a BLOCKER anomaly, and a blocked seed makes
                  -- `_build_external_seed_product` return None. Measured: first ingest with an
                  -- unreadable /meta.json writes USD, the next successful one writes SGD variants,
                  -- and the seed leaves the agent surface -- unrepairable, since no other lane
                  -- writes this column.
                  --
                  -- The cost is the opposite direction: a flaky read can write USD over a proved
                  -- SGD. That is TRANSIENT and self-heals on the next good ingest, where a
                  -- split-brain row is permanent. Preferring the recoverable failure is the whole
                  -- of the trade; a per-row conditional cannot live in this arm anyway, because
                  -- `bulk_writer.split_upsert_sql` suffixes VALUES binds per row while this tail
                  -- is shared.
                  price_currency = EXCLUDED.price_currency,
                  status = EXCLUDED.status,
                  availability = EXCLUDED.availability,
                  seed_data = EXCLUDED.seed_data,
                  -- Fresh derivation wins; a NULL re-derivation (unresolvable —
                  -- already logged loudly) never degrades an existing seller.
                  seller_ref = COALESCE(EXCLUDED.seller_ref, external_product_seeds.seller_ref),
                  seed_kind = COALESCE(EXCLUDED.seed_kind, external_product_seeds.seed_kind),
                  updated_at = NOW()
                """


def _seed_with_served_canonical(seed: Dict[str, Any]) -> Dict[str, Any]:
    """The plan's seed row with a `canonical_url` that IS its `destination_url`, or the row as is.

    `canonical_url` is the served URL (`destination_of` reads it first) and `_SEED_UPSERT_SQL`
    overwrites it -- and `destination_url` -- on every re-apply. A plan offer whose canonical
    names another page (a sibling shade, another host or locale) would make the seed serve one
    page, send buyers to `destination_url`, and never be re-read by the seed refresh. Applied at
    the WRITE, not in the plan builder, so a stored plan replayed later gets the same rule.
    Same rule as seed creation and CSV import (`services.seed_served_url`). When the canonical
    is replaced, `domain` follows it the way the builder derives it (`_domain_of`).
    """
    dest = seed.get("destination_url")
    canonical = seed.get("canonical_url")
    if not canonical or not dest:
        return seed
    served = canonical_for_destination(dest, canonical)
    if served == canonical:
        return seed
    logger.warning(
        "enrichment seed %s: canonical_url %s is not its destination; storing %s",
        seed.get("id"), canonical, served,
    )
    return {**seed, "canonical_url": served, "domain": _domain_of(served)}


async def _derive_seed_seller_for_plan_row(
    seed: Dict[str, Any], *, verified_storefront_domain: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Derive `(seller_ref, seed_kind)` for one enrichment plan seed row (ADR-009
    D3). Brand comes from the seed_data JSON (`_build_seed_inserts` stores it),
    the destination from `domain`/`destination_url`, and the anchor from
    `attached_product_key` (synthetic here → no tenant anchor → CROSS, unless the
    seed's destination is the VERIFIED brand storefront of the planned row it
    attaches to: see `_verified_storefronts_by_key`)."""
    import json as _json

    from services.seller_identity import (
        anchor_merchant_from_product_key,
        derive_seed_seller,
    )

    seed_data_raw = seed.get("seed_data")
    brand: Optional[str] = None
    if isinstance(seed_data_raw, str) and seed_data_raw.strip():
        try:
            brand = (_json.loads(seed_data_raw) or {}).get("brand")
        except Exception:  # noqa: BLE001 — brand is best-effort; NULL is honest
            brand = None
    elif isinstance(seed_data_raw, dict):
        brand = seed_data_raw.get("brand")
    return await derive_seed_seller(
        anchor_merchant_id=anchor_merchant_from_product_key(seed.get("attached_product_key")),
        brand=brand,
        destination_domain=seed.get("domain") or seed.get("destination_url"),
        source_system=str(seed.get("tool") or AGENT_VERSION),
        verified_storefront_domain=verified_storefront_domain,
    )


def brand_official_label(brand: Any) -> str:
    """One brand's label as the drain's domain proof keys it: whitespace collapsed, casefolded. NOT
    normalize_brand, which strips every non-ASCII letter (설화수 and 헤라 would share one label, and one
    acceptance would pass both). The proof (retailer_ingest.pipeline.brand_official_domain_review) and
    the consumer below (_verified_storefronts_by_key) both call this; neither restates it."""
    return " ".join(str(brand or "").split()).casefold()


@dataclass(frozen=True)
class VerifiedBrandStorefront:
    """A storefront the retailer-ingest drain PROVED is the brand's own, for these brands only.

    Built by retailer_ingest.pipeline.verified_brand_storefront from the run's
    checks.brand_official_evidence: a brand is in `brand_labels` when Tier A (the domain's name is the
    brand) or Tier B (the store's /meta.json names it for the market) admitted it, or a human accepted
    its brand_official_domain_unproven flag. source_role=brand_official alone is NOT proof: the curated
    onboard queue defaults a role-less job to brand_official and auto-applies with no domain check, and
    is_known_retailer misses resellers (luxiface.com, tripletraders.com, perfumania.com ...)."""

    host: str
    brand_labels: FrozenSet[str]


def _verified_storefronts_by_key(
    pdps: List[Dict[str, Any]], verified: Optional[VerifiedBrandStorefront],
) -> Dict[str, str]:
    """product_key -> verified storefront host, for the planned rows a PROVEN brand storefront writes.

    A seed attaches to its planned row by attached_product_key, and is looked up by its OWN row's key:
    a cohort can hold rows of a brand the drain did not prove on the same host (a multi-brand store),
    and those keep 'cross'. A row qualifies only when it is source_role=brand_official, sits on the
    verified host, and its brand is one the drain proved. With no proof (every caller but the drain's
    apply) the map is empty and every seed derives exactly as before: 'cross'.

    Measured 2026-09-28: all 3,540 IDENTITY_LIVE_READ_DISABLED rows were merch_obs_ + 'cross', 1,937 of
    them the brand's own store, because Path C's synthetic pk_<hash> never has a tenant anchor.

    MIXED KINDS UNDER ONE KEY: a verified row can also carry a seed on another registrable domain (the
    brand's second storefront attaching its offer, _guard_canonical_owner); that seed stays 'cross'.
    catalog_row_trust reads ONE seed per minted row (catalog_row_trust_upserter.minted_seed_one: a seed
    with an identity listing first, then SEED_PICK_ORDER), so such a row's trust follows that pick."""
    if verified is None or not verified.host or not verified.brand_labels:
        return {}
    out: Dict[str, str] = {}
    for pdp in pdps or []:
        key = str(pdp.get("product_key") or "")
        if (
            key
            and _is_brand_official_pdp(pdp)
            and _storefront_host(pdp.get("source_domain")) == verified.host
            and brand_official_label(pdp.get("brand")) in verified.brand_labels
        ):
            out[key] = verified.host
    return out


def _label_verified_storefront_offers(
    plan: Dict[str, Any], verified: Optional[VerifiedBrandStorefront],
) -> tuple[Dict[str, Any], Dict[str, int]]:
    """Label brand_direct the unlabelled offers a PROVEN brand storefront sells on its own host.

    ingestion.resolve_offer_type sees only the listing (domain + brand), so it finds evidence only when
    the domain's name IS the brand: a brand on "<brand>beauty.com", "<brand>cosmetics.com" or
    "<brand>-usa.com" comes back unknown_no_evidence and lands offer_type NULL. The gateway's own-offer
    read selects `offer_type = 'brand_direct' AND is_first_party`, so the brand's own store then never
    serves a price for its own product. Prod census 2026-10-13: every NULL-typed lane offer written since
    10-01 came from a drain run that HAD this proof; #2437 handed it to the seeds only.

    The rule still decides, with the verified host as its official_domain (a known retailer host still
    wins), exactly as scripts/relabel_offer_seller_type does for an attested domain. Only NULL is
    filled: a type the plan already carries is never changed. An offer is labelled only when its row
    is one _verified_storefronts_by_key maps (proven brand, brand_official, on the verified host) AND
    the buyer is sent to that same host -- an offer whose destination is elsewhere stays unlabelled."""
    from services.offer_seller_identity import (
        OFFER_TYPE_BRAND_DIRECT,
        derive_offer_seller_identity,
        host_from_url,
    )

    pdps = plan.get("pdps") or []
    own = _verified_storefronts_by_key(pdps, verified)
    if not own:
        return plan, {}
    pdp_by_key = {str(p.get("product_key") or ""): p for p in pdps}
    labelled = 0
    offers: List[Dict[str, Any]] = []
    for offer in plan.get("offers") or []:
        key = str(offer.get("product_key") or "")
        host = own.get(key)
        if host and offer.get("offer_type") is None:
            payload = offer.get("offer_payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = None
            destination = (payload.get("destination_url") if isinstance(payload, dict) else None) \
                or offer.get("source_ref")
            if _storefront_host(host_from_url(destination)) == host:
                pdp = pdp_by_key[key]
                # The proof already decided brand_direct; the rule is here for its known-retailer
                # guard (a retailer host never becomes a brand's own store, whatever the proof says)
                # and so this label is exactly what the relabel tool would write for an attestation.
                verdict = derive_offer_seller_identity(
                    domain=pdp.get("source_domain"), canonical_url=pdp.get("canonical_url"),
                    brand=pdp.get("brand"), official_domain=host,
                )
                if verdict["offer_type"] == OFFER_TYPE_BRAND_DIRECT and verdict["is_first_party"]:
                    offer = {**offer, "offer_type": OFFER_TYPE_BRAND_DIRECT, "is_first_party": True}
                    labelled += 1
        offers.append(offer)
    return {**plan, "offers": offers}, {"offers_labelled_verified_storefront": labelled}


def _note_pdp_refusal(
    refusals: Optional[Dict[str, Dict[str, Any]]], pdp: Dict[str, Any], reason: str, **detail: Any,
) -> None:
    """Record WHY one planned PDP (and so its children) did not land, keyed by product_key.

    The counters (`pdps_skipped_identity`, `pdps_skipped_insert`, `product_groups_failed`)
    say how many; this says which and why, and it is what a partial apply report prints.
    Without it the only per-row trace was a logger.info line that never reaches a Cloud
    Run job's stdout — on 2026-09-18 five Haruharu Wonder rows at ohlolly.com were
    deliberately skipped by the brand-host guard and read as swallowed DB writes. The
    first refusal recorded for a product wins: a later stage never sees a refused row.
    """
    key = str(pdp.get("product_key") or "")
    if refusals is None or not key or key in refusals:
        return
    refusals[key] = {
        "product_key": key, "reason": reason,
        **{k: v for k, v in detail.items() if v is not None},
    }


def _exc_detail(exc: BaseException) -> Dict[str, Any]:
    """A refused row's error: class, SQLSTATE when the driver has one, bounded message."""
    return {
        "error": type(exc).__name__,
        "sqlstate": getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None),
        "message": str(exc)[:160] or None,
    }


def _skipped_products(refusals: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [refusals[k] for k in sorted(refusals)]


def _plan_variants_by_product(skus: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """The plan's planned SKU rows per product_key, as the identity gate's `variants`.

    F2 (2026-10-10): the crawl lane promotes a variant barcode to the product `gtin` only for a
    product with exactly one barcoded variant, so a family's barcodes reach catalog_skus.barcode
    and nowhere else -- and Tier-0a never saw them. The SKU rows are passed exactly as planned
    (barcode as the source gave it, the shade title, sku_key): intake_identity canonicalizes the
    barcode and skips the synthetic `::canonical` row itself."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for sku in skus or []:
        key = str(sku.get("product_key") or "")
        if key and sku.get("barcode"):
            out.setdefault(key, []).append(sku)
    return out


async def _apply_pdp_identity_gate(
    pdp: Dict[str, Any], *, identity_gate_on: bool,
    group_targets: Optional[Dict[str, str]] = None,
    refusals: Optional[Dict[str, Dict[str, Any]]] = None,
    variants: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Shared pre-insert step for a PDP row (both executors). Mutates `pdp` in
    place: canonicalizes the source barcode into the `gtin` match-attribute column
    (ADR-011 — never folded into content_key) and, when the identity gate is on,
    resolves-or-attaches the content identity. Returns True when the PDP should be
    inserted, False when the identity gate SKIPs it (brand conflict — review
    enqueued) or cannot resolve it; `refusals`, when given, records which and why."""
    from services.intake_identity import (
        ACTION_SKIP,
        DOOR_CATALOG_ENRICHMENT,
        canonical_gtin,
        resolve_or_attach_content_identity,
    )

    pdp["gtin"] = canonical_gtin(pdp.get("gtin") or pdp.get("barcode"))
    if not identity_gate_on:
        return True
    # ADR-011 resolve-or-attach (flag-gated). This door was previously UNGUARDED —
    # R1 makes the primitive its required pre-insert step, which also extends the
    # ADR-008/P1.4 brand guard to this door (observed retailer data → a brand
    # conflict SKIPs the mint).
    ident = await resolve_or_attach_content_identity(
        brand=pdp.get("brand"),
        title=pdp.get("title"),
        gtin=pdp.get("gtin"),
        canonical_url=pdp.get("canonical_url"),
        source_product_id=pdp.get("source_product_id"),
        door=DOOR_CATALOG_ENRICHMENT,
        merchant_ctx={
            "merchant_id": pdp.get("merchant_id"),
            "platform": pdp.get("platform"),
            "source_domain": pdp.get("source_domain"),
            "product_key": pdp.get("product_key"),
            "strict_group_resolution": True,
        },
        variants=variants,
    )
    # The shared resolver serves legacy doors that may return an error-shaped
    # MINT. This primary writer cannot publish that substituted identity.
    from services.intake_identity import ACTION_ATTACH, ACTION_FLAG, ACTION_MINT
    evidence = ident.get("evidence") if isinstance(ident, dict) else None
    detail = evidence.get("evidence") if isinstance(evidence, dict) else None
    failed = isinstance(detail, dict) and detail.get("reason") == "error"
    action = ident.get("action") if isinstance(ident, dict) else None
    content_key = ident.get("content_key") if isinstance(ident, dict) else None
    matcher = evidence.get("matcher") if isinstance(evidence, dict) else None
    if (failed or action not in {ACTION_SKIP, ACTION_ATTACH, ACTION_FLAG, ACTION_MINT}
            or (action != ACTION_SKIP and (not isinstance(content_key, str) or not content_key.strip()))):
        logger.error("apply_ingest_plan: identity resolution incomplete for product_key=%s; refusing PDP and children",
                     pdp.get("product_key"))
        _note_pdp_refusal(
            refusals, pdp, "identity_resolution_incomplete",
            action=action, matcher=matcher,
            detail="resolver_error" if failed else ("no_content_key" if action in {
                ACTION_ATTACH, ACTION_FLAG, ACTION_MINT} else "unknown_action"),
            message=str(detail.get("error"))[:160] if failed and detail.get("error") else None,
        )
        return False
    if action == ACTION_SKIP:
        skip = detail if isinstance(detail, dict) else {}
        logger.info(
            "apply_ingest_plan: identity gate skipped product_key=%s matcher=%s "
            "conflict_product_key=%s conflict_merchant_id=%s (review enqueued)",
            pdp.get("product_key"), matcher,
            skip.get("conflict_product_key"), skip.get("conflict_merchant_id"),
        )
        _note_pdp_refusal(
            refusals, pdp, "identity_skip", matcher=matcher, detail=skip.get("reason"),
            conflict_product_key=skip.get("conflict_product_key"),
            conflict_merchant_id=skip.get("conflict_merchant_id"),
        )
        return False
    from services.intake_identity import MATCHER_ENGINE_MOVED_UNVERIFIED
    if matcher == MATCHER_ENGINE_MOVED_UNVERIFIED:
        # The resolver kept an engine-moved listing's stored key but could not read its group: keep the
        # EXISTING membership (no target; _ensure_primary_retailer_group never overwrites one) rather
        # than refuse the row, which would fail the store's whole apply. The reason is in provenance.
        logger.warning("apply_ingest_plan: kept engine-moved identity unverified for product_key=%s (%s)",
                       pdp.get("product_key"), (detail or {}).get("unverified") if isinstance(detail, dict) else None)
        pdp["content_key"] = content_key
        return True
    if str(pdp.get("product_key") or "").startswith("ext:retailer:") and group_targets is not None:
        target = ident.get("product_group_id")
        if not isinstance(target, str) or not target.strip():
            logger.error("primary retailer identity returned no group for product_key=%s", pdp.get("product_key"))
            _note_pdp_refusal(refusals, pdp, "identity_resolution_incomplete",
                              action=action, matcher=matcher, detail="no_product_group")
            return False
        group_targets[pdp["product_key"]] = target
    pdp["content_key"] = content_key
    return True


async def _ensure_singleton_pg(pdp: Dict[str, Any]) -> None:
    """ADR-009 decision 1 (no-fallback): stamp the deterministic SINGLETON
    product_group_id so this enriched product carries a pg (offer path keys on pg
    with zero branching). ON CONFLICT DO NOTHING — never overwrites a real/curated
    group. content_key NULL → pg-NULL + observable log."""
    try:
        from services.product_group_autogrouper import (
            ensure_singleton_group_membership,
        )

        await ensure_singleton_group_membership(
            merchant_id=str(pdp.get("merchant_id") or ""),
            platform=str(pdp.get("platform") or ""),
            source_product_id=str(pdp.get("source_product_id") or ""),
            content_key=pdp.get("content_key"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("singleton pg mint failed for product_key=%s — %s",
                       pdp.get("product_key"), str(exc)[:200])


async def _ensure_primary_retailer_group(
    pdp: Dict[str, Any], *, database: Any, target: Optional[str] = None,
    refusals: Optional[Dict[str, Dict[str, Any]]] = None,
    member_is_primary: bool = True,
) -> bool:
    """Persist primary retailer group evidence on the writer's own DB, or refuse.

    Existing membership is never overwritten. A selected resolver's group must
    match what was persisted; flag-off callers accept an existing curated group.
    """
    from services.product_group_autogrouper import (
        _UPSERT_SINGLETON_MEMBER_SQL, make_singleton_product_group_id,
    )

    try:
        group_id = target or make_singleton_product_group_id(pdp.get("content_key"))
        params = {
            "product_group_id": group_id,
            "merchant_id": str(pdp.get("merchant_id") or ""),
            "platform": str(pdp.get("platform") or ""),
            "platform_product_id": str(pdp.get("source_product_id") or ""),
        }
        statement = _UPSERT_SINGLETON_MEMBER_SQL
        if not member_is_primary:
            statement = statement.replace("TRUE, NOW()", "FALSE, NOW()")
        await database.execute(statement, params)
        stored = await database.fetch_one(
            """SELECT product_group_id, is_primary FROM product_group_members
               WHERE merchant_id=:merchant_id AND platform=:platform
                 AND platform_product_id=:platform_product_id""",
            {k: v for k, v in params.items() if k != "product_group_id"},
        )
        actual = str(dict(stored).get("product_group_id") or "").strip() if stored else ""
        if not actual or (target and actual != target):
            raise ValueError("primary group membership missing or disagrees with resolved identity")
        if not member_is_primary and stored["is_primary"]:
            raise ValueError("retailer cannot replace the canonical group primary")
        return True
    except Exception as exc:  # noqa: BLE001 — counted refusal, never a success substitute
        logger.error("primary retailer group persistence failed for product_key=%s: %s",
                     pdp.get("product_key"), str(exc)[:200])
        _note_pdp_refusal(refusals, pdp, "product_group_failed", **_exc_detail(exc))
        return False


def _filter_children_of_skipped(
    skipped_product_keys: set,
    *,
    skus: list,
    offers: list,
    seeds: list,
) -> tuple[list, list, list]:
    """A PDP the identity gate skipped OR whose insert failed must not leave orphan
    child rows (catalog_offers has NO foreign keys — an offer for a missing product
    is a fake offer). Drop its dependent skus/offers/seeds before those stages."""
    if not skipped_product_keys:
        return skus, offers, seeds
    skus = [s for s in skus if s.get("product_key") not in skipped_product_keys]
    offers = [o for o in offers if o.get("product_key") not in skipped_product_keys]
    seeds = [
        s for s in seeds
        if s.get("attached_product_key") not in skipped_product_keys
    ]
    return skus, offers, seeds


async def _adopt_existing_sku_identities(
    skus: list,
    offers: list,
    *,
    database: Any,
) -> tuple[list, list, Dict[str, int]]:
    """Reconcile every planned catalog_skus row with the rows that ALREADY hold its
    key or its identity, BEFORE the upsert runs. Returns
    `(skus, offers, counts)` — the lists are FILTERED, never the caller's originals.

    catalog_skus is keyed twice: by `sku_key` (PK) and by the identity tuple
    (merchant_id, platform, product_key, source_variant_id) —
    `idx_catalog_skus_source_identity_v2`. Postgres INFERS one arbiter from an
    `ON CONFLICT` clause and never falls through to the other, so whichever
    constraint the statement does not name is a hard 23505. Both directions are
    live: two writers spell the same identity with different keys (this lane's
    `ingestion.derive_variant_sku_key` gives `<pk>::v:<vid>`,
    `services/catalog_variant_promoter._derive_sku_key` gives `<pk>::v::<vid>`),
    and stored rows carry tuples that have since drifted from their product's
    (a legacy `source_variant_id = 'default'`, a `merchant_id` re-resolved by W2).

    FIVE OUTCOMES, in this precedence:

    (c) the plan's key is held by a row with a DIFFERENT tuple **and** the plan's
        identity is held by ANOTHER row. Two real rows, and no move satisfies both
        constraints: adopting the identity holder would leave the key holder still
        claiming a key this product derives, healing the key holder's tuple would
        collide with the identity holder. Counted `skus_identity_conflict`, logged
        with both rows, and REFUSED — the only outcome that does not guess which of
        two real rows the plan means.
    (a) the identity is held by a live row under a DIFFERENT key → adopt that key.
        Adoption, not renaming the stored row, is the only safe direction:
        catalog_offers has no foreign key to catalog_skus, so a `sku_key` rewrite
        would silently orphan the live offers hanging off the 4,286 rows the
        2026-09-08 variant-identity backfill adopted.
    (d) the identity (or the key) is held by a SUPPRESSED row. Writing onto a row a
        withdrawal took out of supply would resurrect it under a fresh title and
        hang live offers off it. THERE ARE TWO GUARDS AND THEY CLOSE DIFFERENT
        DOORS: `AND suppressed_at IS NULL` in `_SKU_IDENTITY_LOOKUP_SQL` keeps a
        suppressed row from ever being ADOPTED at (a), and
        `_SKU_SUPPRESSED_IDENTITY_SQL` is THE GUARD ON THE WRITE — not a
        classifier. Remove it and the planned row goes to the upsert, whose
        `ON CONFLICT (merchant_id, platform, product_key, source_variant_id)
        DO UPDATE` lands ON the suppressed row: a successful write, counted in
        `skus`, that rewrites a withdrawn SKU's title, payload and `updated_at`
        while leaving `suppressed_at` in place. (The claim that "both unique constraints cover suppressed rows so the
        INSERT cannot land" is true only when the suppressed row holds our KEY —
        that one is a PK collision the identity arbiter cannot absorb. When it
        holds our IDENTITY the INSERT lands very happily.) The outcome is
        `skus_skipped_suppressed_identity`, and its offers are dropped.
    (b0) the identity is unheld and the plan's key is held by a live row UNDER THIS
        PRODUCT that agrees on `platform` and `source_variant_id` and differs ONLY
        on `merchant_id` → THE PLANNED **SKU** FOLLOWS THE STORED ONE. The planned
        SKU's merchant is re-pointed at the stored row's, so the upsert resolves
        through the identity index onto that very row and refreshes it. Counted
        `skus_adopted_stored_merchant`. NOTHING ABOUT THE STORED ROW IS MOVED —
        this is a re-point of the PLAN, not of the database.

        This is the same reasoning `_heal_drifted_sku_identity` states and it has to
        reach the WRITE, not just the heal: on the live claimed-attach path
        (flowerbeauty.com) `_prepare_seller_of_record` step 3 rewrites the plan's
        `merchant_id` to the verified `brand_claims` tenant while `_PDP_UPSERT_SQL`
        never moves `catalog_products.merchant_id`, so the plan and the stored SKU
        disagree about the merchant BY CONSTRUCTION, on every nightly run, for ever.
        If that disagreement is "manufactured at apply time, not evidence the stored
        row is wrong" — and it is — then refusing the write is not conservatism, it
        is a permanent refusal: the row 23505s on the PK, is counted
        `skus_identity_conflict`, its offer is dropped, and the SKU's title, image,
        payload and its offer's price and availability stop refreshing FOREVER,
        with only a log line. Before the identity arbiter, `ON CONFLICT (sku_key)
        DO UPDATE` refreshed exactly this row for free and left its merchant alone;
        adopting the stored merchant restores that outcome by the one move that is
        consistent with the heal's own premise.

        THE ADOPTION IS SKU-ONLY, AND THAT BOUND IS THE ADR-009 D2 ONE. The two
        tables do different things here:

          - `catalog_skus`: the plan's merchant is re-pointed, and the write lands
            on a row that ALREADY EXISTS under that merchant. No row is created
            there. This is rule 1 ("existing rows win") one table further down, so
            the tripwire `_prepare_seller_of_record` step 2 arms — it refuses the
            CREATION of a product/sku row under the banned bucket — has nothing to
            fire on.
          - `catalog_offers`: NOT re-pointed. The offer keeps the per-brand seller
            `_prepare_seller_of_record` produced (`merch_obs_…`), because
            `_OFFER_UPSERT_SQL` conflicts on `offer_id` alone and `merchant_id` is
            an INSERT column — so an offer re-pointed at the stored merchant is a
            BRAND-NEW `catalog_offers` row under it. On the sibling case below the
            stored merchant IS the sentinel, so re-pointing minted a fresh
            `external_seed` offer on every mirror refresh: exactly the write
            ADR-009 D2 bans ("the shared `external_seed` bucket is banned";
            `seller_identity.ensure_observed_seller_of_record` raises rather than
            mint it, and `scripts/verify_seller_rekey.orphan_failures` reports a
            product-scoped sentinel row as `orphan_residue:catalog_offers=N` the
            moment `catalog_products` is clean). A counter that grows a bucket a
            backfill is draining is not conservatism, it is a self-sustaining
            sentinel.

        CONSEQUENCE, STATED: a SKU may therefore be filed under one merchant while
        its own offers are filed under another. Checked at round 5 — NO reader
        joins `catalog_offers.merchant_id` to `catalog_skus.merchant_id`, or to
        `catalog_products.merchant_id`. Offer readers join on `product_key` /
        `sku_key` and take the merchant from the offer row alone
        (`pivot_query_service`, `agent_pdp_view_assembler`,
        `payment_offer_evidence_service`, `catalog_invariant_checks`,
        `routes/agent_shop_gateway`, `routes/employee_products`;
        `merchant_catalog_listing_fallback_service` filters on the PRODUCT's
        merchant and never reads the offer's). Two readers scope by the SKU's own
        merchant — `agent_center_bd_report_service` (the representative SKU for a
        BD report) and `routes/audit_runs_routes` (audit targets) — so a canonical
        row parked under the sentinel is invisible to the brand tenant in both;
        that is the pre-existing state of those rows, not something this branch
        changes, and `backfill_seller_of_record` is the lane that re-keys them.
        The one query that reads an offer's merchant against another table is
        `scripts/repair_orphan_shopify_offers` (`products_cache.merchant_id =
        o.merchant_id`), which is scoped to `source_system='shopify_products_sync'`
        and so never sees a Path C offer. Counted `offers_kept_plan_seller_on_adoption`
        so the divergence is visible in the log line rather than inferred.

        The sibling case is a `<pk>::canonical` row
        `scripts/repair_external_seed_offer_mainline.py` wrote under
        `merchant_id='external_seed'` while Path C's plan carries the per-brand
        `merch_obs_…` for the same product and platform: the SKU adopts the
        sentinel row that exists, its offer stays on `merch_obs_…`.
    (b) the identity is unheld and the plan's key is held by a live row UNDER THIS
        PRODUCT whose `source_variant_id` has drifted → re-point that one column,
        in place, keeping the key (`_SKU_IDENTITY_HEAL_SQL`). The case this exists
        for is the legacy `source_variant_id = 'default'`: without it the row 23505s
        on INSERT, is counted-and-skipped FOREVER, and its offers are written onto a
        stale row — precisely what `ON CONFLICT (sku_key) DO UPDATE` used to refresh
        for free.

        THE HEAL DOES NOT MOVE `merchant_id` OR `platform`, and does not reach a row
        under another product_key. The plan's merchant is NOT the pinned truth the
        first cut of this branch assumed: `_prepare_seller_of_record` step 1 pins it
        to the `catalog_products` row, and step 3 then OVERRIDES it for a VERIFIED
        `brand_claims` tenant while the product upsert leaves
        `catalog_products.merchant_id` where it was. On that live claimed-attach
        path the plan's merchant differs from the product's by construction, which
        is exactly the disagreement this branch triggers on — so an unbounded heal
        moved stored SKUs onto the claimed tenant, splitting them from their own
        product, on a run that reported nothing but `skus_identity_healed`. A row
        that disagrees on merchant or platform is therefore LEFT ALONE and refused
        downstream (`skus_identity_conflict`, offers dropped), which is a state a
        human can see.

    THE OFFER ID LANDS ON THE BACKFILL'S OWN. Both writers derive it from the same
    triple: `derive_offer_id(product_key, sku_key, destination)`. Ingestion stores
    that destination in `source_ref` (`ingestion._build_offer_inserts`), and
    `scripts/backfill_variant_identity_skus.py` derives its offer id from
    `(product_key, written_key, destination)` where `written_key` is the ADOPTED
    key. Re-keying to the adopted key with the offer's own `source_ref` therefore
    reproduces the backfill's offer_id exactly, so the offer UPSERTs that row
    instead of standing a second, differently-keyed offer beside it.

    An offer whose SKU was refused is DROPPED (`offers_dropped_for_refused_sku`):
    catalog_offers has no FK, so an offer naming a sku_key we did not write is a
    fake offer, not a pending one.

    Best-effort by construction: a failed lookup logs and adopts nothing, which
    leaves the pre-existing behaviour (the upsert's own conflict handling plus the
    executors' refused-row filter) intact.
    """
    counts = {
        "skus_adopted_existing_identity": 0,
        "skus_adopted_stored_merchant": 0,
        "offers_rekeyed_to_adopted_sku": 0,
        "offers_kept_plan_seller_on_adoption": 0,
        "skus_identity_healed": 0,
        "skus_identity_conflict": 0,
        "skus_skipped_suppressed_identity": 0,
        "skus_deduped_same_identity": 0,
        "skus_deduped_after_adoption": 0,
        "offers_dropped_for_refused_sku": 0,
        "offers_deduped_after_rekey": 0,
    }
    if not skus:
        return skus, offers, counts

    #: planned sku_key -> the key the row will actually be written under. Chained,
    #: because a de-duplicated row's survivor may itself go on to adopt another key.
    remap: Dict[str, str] = {}
    #: planned sku_key -> the merchant_id the SKU will actually be written under,
    #: for the (b0) rows that follow their stored SKU's merchant. READ ONLY TO
    #: COUNT: the offers of such a row deliberately do NOT follow it (see (b0) —
    #: an offer re-pointed at the stored merchant is a NEW `catalog_offers` row
    #: under it, and on the sibling case that merchant is ADR-009 D2's banned
    #: bucket). This map is what makes the resulting SKU/offer seller divergence a
    #: reported number instead of an inference.
    merchant_adoptions: Dict[str, str] = {}
    #: planned sku_keys whose row will NOT be written at all.
    refused: set = set()

    # 1. DE-DUPLICATE BY IDENTITY. Two planned rows carrying the same tuple are one
    #    SKU: the second silently UPDATEs the first through the identity arbiter, so
    #    `counts["skus"]` would report two writes where one row exists. Keep the
    #    first, count the rest, and point the loser's offers at the survivor's key
    #    (same identity == same row, so those offers are not orphans).
    deduped: list = []
    first_key_for_identity: Dict[tuple, str] = {}
    for sku in skus:
        identity = _identity_tuple(sku)
        planned_key = str(sku.get("sku_key") or "")
        kept_key = first_key_for_identity.get(identity)
        if kept_key is None:
            first_key_for_identity[identity] = planned_key
            deduped.append(sku)
            continue
        counts["skus_deduped_same_identity"] += 1
        if planned_key and planned_key != kept_key:
            remap[planned_key] = kept_key
        logger.info(
            "apply_ingest_plan: two planned SKUs share identity (merchant_id=%s, "
            "platform=%s, product_key=%s, source_variant_id=%s) — keeping sku_key=%s, "
            "dropping the duplicate planned %s (its offers follow the survivor)",
            sku.get("merchant_id"), sku.get("platform"), sku.get("product_key"),
            sku.get("source_variant_id"), kept_key, planned_key,
        )
    skus = deduped

    product_keys = sorted({
        str(row.get("product_key") or "") for row in skus if row.get("product_key")
    })
    planned_keys = sorted({
        str(row.get("sku_key") or "") for row in skus if row.get("sku_key")
    })
    if not product_keys:
        return skus, _resolve_offer_keys(offers, remap, merchant_adoptions, refused, counts), counts

    try:
        identity_rows = await database.fetch_all(
            _SKU_IDENTITY_LOOKUP_SQL, {"product_keys": product_keys}
        )
        key_rows = await database.fetch_all(
            _SKU_KEY_HOLDER_LOOKUP_SQL, {"sku_keys": planned_keys}
        )
        suppressed_rows = await database.fetch_all(
            _SKU_SUPPRESSED_IDENTITY_SQL, {"product_keys": product_keys}
        )
    except Exception as exc:  # noqa: BLE001 — the upsert still has its own conflict handling
        logger.warning(
            "sku identity pre-resolve failed for %d product_key(s) — writing planned "
            "keys unchanged: %s", len(product_keys), str(exc)[:200],
        )
        return skus, _resolve_offer_keys(offers, remap, merchant_adoptions, refused, counts), counts

    held_by_identity: Dict[tuple, str] = {}
    for row in identity_rows or []:
        data = dict(row)
        held_by_identity[_identity_tuple(data)] = str(data.get("sku_key") or "")
    identity_of_key: Dict[str, tuple] = {}
    for row in key_rows or []:
        data = dict(row)
        identity_of_key[str(data.get("sku_key") or "")] = _identity_tuple(data)
    suppressed_identities: set = set()
    suppressed_keys: set = set()
    for row in suppressed_rows or []:
        data = dict(row)
        suppressed_identities.add(_identity_tuple(data))
        suppressed_keys.add(str(data.get("sku_key") or ""))

    kept: list = []
    for sku in skus:
        planned_key = str(sku.get("sku_key") or "")
        identity = _identity_tuple(sku)
        held_key = held_by_identity.get(identity)
        holder_identity = identity_of_key.get(planned_key)
        key_taken_by_another = (
            holder_identity is not None and holder_identity != identity
        )

        # (c) both constraints point at DIFFERENT existing rows.
        if held_key and held_key != planned_key and key_taken_by_another:
            counts["skus_identity_conflict"] += 1
            refused.add(planned_key)
            logger.error(
                "catalog_skus row refused (identity conflict): planned sku_key=%s is "
                "held by identity=%s while this row's identity (merchant_id=%s, "
                "platform=%s, product_key=%s, source_variant_id=%s) is held by "
                "sku_key=%s — two existing rows, no move satisfies both unique "
                "constraints; row skipped, its offers dropped",
                planned_key, holder_identity, sku.get("merchant_id"),
                sku.get("platform"), sku.get("product_key"),
                sku.get("source_variant_id"), held_key,
            )
            continue

        # (a) the identity is already held, under another key — adopt it.
        if held_key:
            if held_key != planned_key:
                logger.info(
                    "apply_ingest_plan: identity (merchant_id=%s, platform=%s, "
                    "product_key=%s, source_variant_id=%s) is already held by "
                    "sku_key=%s — adopting it instead of inserting the planned %s",
                    sku.get("merchant_id"), sku.get("platform"),
                    sku.get("product_key"), sku.get("source_variant_id"),
                    held_key, planned_key,
                )
                sku["sku_key"] = held_key
                remap[planned_key] = held_key
                counts["skus_adopted_existing_identity"] += 1
            kept.append((planned_key, sku))
            continue

        # (d) the identity looked UNHELD only because a SUPPRESSED row holds it (or
        #     holds our key). THIS BRANCH IS THE GUARD ON THE WRITE: with the
        #     identity held by a suppressed row the upsert does NOT fail, it
        #     DO UPDATEs that row through the identity arbiter — the withdrawn row's
        #     content is rewritten and counted in `skus` as a success. `_SKU_IDENTITY_LOOKUP_SQL`'s own
        #     `suppressed_at IS NULL` closes a DIFFERENT door — it keeps the
        #     suppressed row from being ADOPTED at (a) — which is why this branch
        #     sits below the adoption: `held_key` can only ever name a live row.
        if identity in suppressed_identities or planned_key in suppressed_keys:
            counts["skus_skipped_suppressed_identity"] += 1
            refused.add(planned_key)
            logger.warning(
                "catalog_skus row refused (suppressed row holds it): planned "
                "sku_key=%s, identity=(merchant_id=%s, platform=%s, product_key=%s, "
                "source_variant_id=%s) — a suppressed row holds that key or identity "
                "and both unique constraints cover suppressed rows; row skipped, its "
                "offers dropped rather than hung off a withdrawn SKU",
                planned_key, sku.get("merchant_id"), sku.get("platform"),
                sku.get("product_key"), sku.get("source_variant_id"),
            )
            continue

        if key_taken_by_another:
            # (b0) the holder is THIS product's row and the ONLY thing it disagrees
            #      about is the merchant — the disagreement `_prepare_seller_of_record`
            #      step 3 manufactures on every claimed-attach run. The planned SKU
            #      follows the stored row. Nothing about the stored row moves; the
            #      re-pointed plan simply resolves through the identity index onto
            #      it, so the content re-sync lands instead of 23505ing on the PK
            #      for ever. THE OFFERS DO NOT FOLLOW — an offer under the stored
            #      merchant would be a NEW row there, which on the canonical case
            #      is the ADR-009 D2 sentinel bucket.
            stored_merchant = _stored_merchant_to_adopt(sku, holder_identity)
            if stored_merchant is not None:
                logger.info(
                    "apply_ingest_plan: sku_key=%s is stored under merchant_id=%s "
                    "while this plan carries %s — same product_key=%s, platform=%s "
                    "and source_variant_id=%s, so the disagreement is the one "
                    "_prepare_seller_of_record manufactures at apply time, not "
                    "evidence the stored row is wrong. The PLANNED SKU adopts the "
                    "stored merchant and refreshes that row; the stored row's "
                    "merchant_id is NOT moved, and its offers keep the plan's "
                    "per-brand seller",
                    planned_key, stored_merchant, sku.get("merchant_id"),
                    sku.get("product_key"), sku.get("platform"),
                    sku.get("source_variant_id"),
                )
                sku["merchant_id"] = stored_merchant
                merchant_adoptions[planned_key] = stored_merchant
                counts["skus_adopted_stored_merchant"] += 1
                kept.append((planned_key, sku))
                continue

            # (b) the identity is unheld and our key is held by a row whose
            #     source_variant_id has drifted — re-point THAT ONE COLUMN. A holder
            #     that disagrees on merchant_id/platform, or that sits under another
            #     product, is left alone (see `_heal_drifted_sku_identity`) and the
            #     planned row is refused by the upsert instead.
            healed = await _heal_drifted_sku_identity(
                sku, planned_key, holder_identity, database=database
            )
            if healed:
                counts["skus_identity_healed"] += 1
        kept.append((planned_key, sku))

    # 3. DE-DUPLICATE AGAIN, ON THE RESOLVED KEY. Step 1 collapsed rows sharing the
    #    identity the plan CARRIED — but (a) and (b0) both rewrite that identity
    #    afterwards, in opposite directions: one row adopts the stored KEY, another
    #    adopts the stored MERCHANT, and two rows step 1 saw as distinct come out
    #    naming the SAME stored row. Left alone the executor upserts that row twice
    #    and `counts["skus"]` reports two writes where one row exists — the same lie
    #    step 1 exists to prevent, one resolution later. The loser's offers follow
    #    the survivor's key through `remap`, exactly as at step 1.
    #
    #    NOT REACHABLE FROM `ingest_validated_jsonl` TODAY: its plan carries one
    #    merchant per product_key (rule 1 pins it), so no two planned rows can
    #    differ on `merchant_id` alone and (b0) cannot fire beside (a). That makes
    #    this a bound on a resolution step, not a fix for a live count — which is
    #    why it is pinned by a test that builds the convergence directly rather
    #    than asserted to be impossible.
    deduped_kept: list = []
    survivor_keys: set = set()
    for planned_key, sku in kept:
        written_key = str(sku.get("sku_key") or "")
        if written_key and written_key in survivor_keys:
            counts["skus_deduped_after_adoption"] += 1
            if planned_key and planned_key != written_key:
                remap[planned_key] = written_key
            logger.info(
                "apply_ingest_plan: planned sku_key=%s resolved onto sku_key=%s, "
                "which another planned row in this batch also resolved onto "
                "(identity: merchant_id=%s, platform=%s, product_key=%s, "
                "source_variant_id=%s) — one stored row is one write; the "
                "duplicate is dropped and its offers follow the survivor",
                planned_key, written_key, sku.get("merchant_id"),
                sku.get("platform"), sku.get("product_key"),
                sku.get("source_variant_id"),
            )
            continue
        if written_key:
            survivor_keys.add(written_key)
        deduped_kept.append(sku)

    return (
        deduped_kept,
        _resolve_offer_keys(offers, remap, merchant_adoptions, refused, counts),
        counts,
    )


def _identity_tuple(row: Dict[str, Any]) -> tuple:
    """The 4 columns `idx_catalog_skus_source_identity_v2` is built on, stringified
    so a planned row (Python str) and a fetched row compare equal."""
    return (
        str(row.get("merchant_id") or ""),
        str(row.get("platform") or ""),
        str(row.get("product_key") or ""),
        str(row.get("source_variant_id") or ""),
    )


def _stored_merchant_to_adopt(
    sku: Dict[str, Any], stored_identity: tuple
) -> Optional[str]:
    """The stored row's `merchant_id`, when following it is the ONLY move needed.

    Returns the merchant to re-point the PLANNED SKU at (never its offers — see
    branch (b0) and `_resolve_offer_keys`) when the row already
    holding the plan's `sku_key` sits under THIS product_key, agrees on `platform`
    and on `source_variant_id`, and differs from the plan on `merchant_id` alone.
    `None` in every other shape — anything else needs a second decision (which
    variant, which product, which platform) that a content re-sync is not entitled
    to make, and those keep falling through to the heal or to the refusal.

    WHY FOLLOWING IS RIGHT HERE, and refusing is not. The disagreement this admits
    is one this lane MANUFACTURES: `_prepare_seller_of_record` step 3 rewrites the
    plan's `merchant_id` to a VERIFIED `brand_claims` tenant while
    `_PDP_UPSERT_SQL` never moves `catalog_products.merchant_id`, so on the live
    claimed-attach path the plan's merchant differs from the stored SKU's on EVERY
    run, by construction, until the R3 migration moves the products.
    `_heal_drifted_sku_identity` already says so and declines to move the stored
    row for it — but declining there sent the row to the upsert, where the identity
    index is free, the PK is not, and the 23505 is a PERMANENT refusal: content and
    offer frozen, one log line, no end state. Following the stored merchant is the
    only move that keeps the heal's premise (the stored row is not wrong) and still
    writes: the re-pointed plan resolves through the identity index onto that exact
    row, whose `merchant_id` the DO UPDATE does not touch.

    Bounded on purpose. `_SKU_KEY_HOLDER_LOOKUP_SQL` matches on `sku_key` ALONE, so
    the holder it returns can belong to a different product — the `product_key`
    check is what stops this adopting a foreign row's merchant, the same bound
    `_SKU_IDENTITY_HEAL_SQL` carries. `platform` and `source_variant_id` must agree
    because a row differing on those is a different variant or a different lane, not
    the same SKU under another seller."""
    stored_merchant, stored_platform, stored_product, stored_variant = stored_identity
    if stored_product != str(sku.get("product_key") or ""):
        return None
    if stored_platform != str(sku.get("platform") or ""):
        return None
    if stored_variant != str(sku.get("source_variant_id") or ""):
        return None
    if not stored_merchant or stored_merchant == str(sku.get("merchant_id") or ""):
        return None
    return stored_merchant


async def _heal_drifted_sku_identity(
    sku: Dict[str, Any],
    planned_key: str,
    stored_identity: tuple,
    *,
    database: Any,
) -> bool:
    """Re-point a stored row's `source_variant_id` at the plan's, keeping its key.

    SCOPE, deliberately one column. The drift this repairs is the legacy
    `source_variant_id = 'default'` on the row ingestion's own key names. It does
    NOT repair a `merchant_id` or a `platform` disagreement: the plan's merchant is
    NOT pinned to `catalog_products` on the claimed-attach path (see
    `_SKU_IDENTITY_HEAL_SQL`), so "the plan and the stored row disagree about the
    merchant" is a state this lane MANUFACTURES at apply time, not evidence the
    stored row is wrong. A row that disagrees on either of those columns is left
    exactly as it is and falls through to the upsert, where the PK collision is
    counted `skus_identity_conflict` and its offers are dropped — refused, not
    silently rewritten.

    Best-effort: a failed UPDATE leaves the planned row alone, so the upsert's own
    23505 handling (counted, skipped, offers dropped) still applies — the same
    outcome as before this healing existed."""
    planned_variant_id = str(sku.get("source_variant_id") or "")
    if stored_identity[3] == planned_variant_id:
        # The only column this heal may write already agrees; whatever else the
        # stored row disagrees about is not ours to decide.
        logger.warning(
            "catalog_skus identity NOT healed: sku_key=%s carries %s and the plan "
            "says (merchant_id=%s, platform=%s, product_key=%s, source_variant_id=%s)"
            " — they agree on source_variant_id, and merchant_id/platform are not a "
            "content re-sync's to move; leaving the row to the upsert's own conflict "
            "handling",
            planned_key, stored_identity, sku.get("merchant_id"),
            sku.get("platform"), sku.get("product_key"), planned_variant_id,
        )
        return False
    try:
        healed_row = await database.fetch_one(
            _SKU_IDENTITY_HEAL_SQL,
            {
                "sku_key": planned_key,
                "product_key": sku.get("product_key"),
                "source_variant_id": sku.get("source_variant_id"),
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "catalog_skus identity heal failed for sku_key=%s (stored identity %s "
            "-> planned (merchant_id=%s, platform=%s, product_key=%s, "
            "source_variant_id=%s)) — leaving the row to the upsert's own conflict "
            "handling: %s",
            planned_key, stored_identity, sku.get("merchant_id"),
            sku.get("platform"), sku.get("product_key"),
            sku.get("source_variant_id"), str(exc)[:200],
        )
        return False
    if healed_row is None:
        # The key holder is not under this product — `_SKU_KEY_HOLDER_LOOKUP_SQL`
        # matches on `sku_key` alone, so it can name a row belonging to a different
        # product. Not ours to move; the upsert refuses the planned row instead.
        logger.warning(
            "catalog_skus identity NOT healed: sku_key=%s is held by %s, which is "
            "not a row under product_key=%s — the heal is bounded to this product; "
            "leaving the row to the upsert's own conflict handling",
            planned_key, stored_identity, sku.get("product_key"),
        )
        return False
    logger.warning(
        "catalog_skus source_variant_id healed: sku_key=%s carried %s, its "
        "source_variant_id re-pointed to the plan's %r (merchant_id and platform "
        "left as stored — a content re-sync does not decide them). The key is kept "
        "so live offers stay attached",
        planned_key, stored_identity, planned_variant_id,
    )
    return True


def _resolve_offer_keys(
    offers: list,
    remap: Dict[str, str],
    merchant_adoptions: Dict[str, str],
    refused: set,
    counts: Dict[str, int],
) -> list:
    """Point every offer at the KEY its SKU was actually written under, drop the
    offers of SKUs that were not written at all, and count — never follow — a (b0)
    merchant adoption.

    THE KEY IS FOLLOWED; THE MERCHANT IS NOT. A `sku_key` remap has to reach the
    offers or they name a row that does not exist (catalog_offers has no FK). The
    (b0) MERCHANT adoption is the opposite case: `_OFFER_UPSERT_SQL` conflicts on
    `offer_id` alone and never updates `merchant_id`, so re-pointing an offer at
    the stored SKU's merchant does not move an existing row — it INSERTS a new
    `catalog_offers` row under that merchant. On the `<pk>::canonical` sibling the
    stored merchant is `external_seed`, ADR-009 D2's banned bucket, and that write
    minted a fresh sentinel-bucket offer on every mirror refresh
    (`verify_seller_rekey.orphan_failures` reports exactly this as
    `orphan_residue:catalog_offers=N`). So offers keep the per-brand seller
    `_prepare_seller_of_record` produced, and the divergence between a SKU's
    merchant and its offers' is REPORTED
    (`offers_kept_plan_seller_on_adoption`) rather than written away."""
    if not remap and not merchant_adoptions and not refused:
        return offers
    kept: list = []
    for offer in offers:
        planned_key = str(offer.get("sku_key") or "")
        target = planned_key
        seen: set = set()
        while target in remap and target not in seen:
            seen.add(target)
            target = remap[target]
        if target in refused or planned_key in refused:
            counts["offers_dropped_for_refused_sku"] += 1
            logger.warning(
                "catalog_offers row dropped: its SKU (sku_key=%s) was not written "
                "— an offer naming a sku_key that does not exist is a fake offer",
                planned_key,
            )
            continue
        if target != planned_key:
            offer["sku_key"] = target
            offer["offer_id"] = derive_offer_id(
                str(offer.get("product_key") or ""),
                target,
                str(offer.get("source_ref") or ""),
            )
            counts["offers_rekeyed_to_adopted_sku"] += 1
        # (b0): the offer does NOT follow its SKU's adopted merchant — see this
        # function's docstring. Counted so the divergence is legible.
        adopted_merchant = merchant_adoptions.get(planned_key)
        if adopted_merchant and str(offer.get("merchant_id") or "") != adopted_merchant:
            counts["offers_kept_plan_seller_on_adoption"] += 1
            logger.info(
                "catalog_offers row keeps its plan seller: sku_key=%s adopted the "
                "stored merchant_id=%s while this offer stays under %s — "
                "_OFFER_UPSERT_SQL conflicts on offer_id and never updates "
                "merchant_id, so re-pointing it would CREATE a row under the "
                "stored merchant (ADR-009 D2 bans that for the 'external_seed' "
                "bucket). No reader joins an offer's merchant to its SKU's",
                planned_key, adopted_merchant, offer.get("merchant_id"),
            )
        kept.append(offer)
    return _dedupe_offers_by_id(kept, counts)


def _dedupe_offers_by_id(offers: list, counts: Dict[str, int]) -> list:
    """ONE ROW PER `offer_id`, after the re-keying above.

    `ingest_validated_jsonl` de-duplicates its offer rows by `offer_id` — but that
    happens BEFORE this function re-derives the id from the ADOPTED `sku_key`. Two
    planned SKUs that were de-duplicated onto one identity, or that adopted the
    same stored key, carry offers whose destinations (`source_ref`) are the same,
    so `derive_offer_id(product_key, adopted_key, destination)` collapses them onto
    one id AFTER the plan's own dedupe has run. Left alone, the per-row executor
    upserts the same id twice and counts two offers where one row exists, and the
    bulk executor's multi-row VALUES raises 21000 ("ON CONFLICT DO UPDATE command
    cannot affect row a second time") and falls back to a row-by-row replay that
    reports the same inflated number. Keep the first, count the rest."""
    by_id: Dict[str, Any] = {}
    dropped = 0
    for offer in offers:
        offer_id = str(offer.get("offer_id") or "")
        if not offer_id:
            # No id to collapse on; leave it to the writer's own error handling.
            by_id[f"__no_id__{len(by_id)}"] = offer
            continue
        if offer_id in by_id:
            dropped += 1
            logger.info(
                "catalog_offers row dropped as a duplicate: offer_id=%s is already "
                "carried by this plan after re-keying (sku_key=%s, source_ref=%s) "
                "— one destination on one SKU is one offer",
                offer_id, offer.get("sku_key"), offer.get("source_ref"),
            )
            continue
        by_id[offer_id] = offer
    if dropped:
        counts["offers_deduped_after_rekey"] = (
            counts.get("offers_deduped_after_rekey", 0) + dropped
        )
    return list(by_id.values())


def _drop_offers_of_refused_skus(
    offers: list, refused_sku_keys: set, counts: Dict[str, int]
) -> list:
    """Post-write filter for the SKUs the pre-resolve could not foresee (a race, a
    suppressed row under another product's key, any write failure at all). Same
    rule as `_filter_children_of_skipped` applies to a skipped PDP: catalog_offers
    has NO foreign key, so an offer whose SKU was refused is an orphan the database
    will never catch."""
    if not refused_sku_keys:
        return offers
    kept = [o for o in offers if str(o.get("sku_key") or "") not in refused_sku_keys]
    dropped = len(offers) - len(kept)
    if dropped:
        counts["offers_dropped_for_refused_sku"] = (
            counts.get("offers_dropped_for_refused_sku", 0) + dropped
        )
        logger.warning(
            "catalog_offers: %d offer(s) dropped because their SKU was refused by "
            "the write (sku_key(s)=%s)", dropped, sorted(refused_sku_keys),
        )
    return kept


def _is_unique_violation(exc: BaseException) -> bool:
    """True for a Postgres unique violation (SQLSTATE 23505).

    Matched the way `routes/billing_routes._is_unique_violation` does — on the
    driver's `sqlstate`/`pgcode`, with the class name as fallback, NEVER on the
    message text (a text match would swallow every other constraint failure and
    report it as an identity conflict). The cause/context chain is walked because
    a wrapper can hide the driver error.
    """
    seen: set = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = getattr(cur, "sqlstate", None) or getattr(cur, "pgcode", None)
        if code == "23505":
            return True
        if "uniqueviolation" in type(cur).__name__.lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _note_sku_write_failure(
    exc: BaseException, row: Dict[str, Any], counts: Dict[str, int]
) -> None:
    """Classify ONE failed catalog_skus upsert; never raises, never aborts a batch.

    The identity arbiter plus `_adopt_existing_sku_identities` closes the common
    collision, but the table's OTHER unique constraint is still reachable from the
    opposite direction: the same `sku_key` under a DIFFERENT identity tuple — a
    product whose merchant_id was re-resolved (W2 remapping, a claimed-attach)
    keeps its derived key while its tuple moves. That row cannot be written
    without deciding which of two real rows wins, so it is counted and logged with
    BOTH keys rather than guessed at.
    """
    if _is_unique_violation(exc):
        counts["skus_identity_conflict"] = counts.get("skus_identity_conflict", 0) + 1
        logger.error(
            "catalog_skus upsert refused (unique violation, SQLSTATE 23505): "
            "sku_key=%s vs identity=(merchant_id=%s, platform=%s, product_key=%s, "
            "source_variant_id=%s) — the key and the identity tuple name different "
            "rows; row skipped, batch continues: %s",
            row.get("sku_key"), row.get("merchant_id"), row.get("platform"),
            row.get("product_key"), row.get("source_variant_id"), str(exc)[:200],
        )
        return
    logger.exception("insert sku failed for sku_key=%s — %s", row.get("sku_key"), exc)


async def _apply_inci_rows(
    inci_rows: list,
    *,
    database: Any,
    skipped_product_keys: set,
) -> Dict[str, int]:
    """Write each captured INCI list into beauty_sku_ingredients via the canonical
    INCI intake (source-precedence + verified-actives + serving recompute). Runs
    AFTER products + skus land so the intake can resolve the product's canonical
    SKU. INCI is OPTIONAL: a row for a skipped/failed product is dropped, a
    non-INCI blob is rejected by the intake, and any per-row failure is logged and
    counted — never aborts the apply."""
    counts = {"inci_written": 0, "inci_skipped": 0}
    if not inci_rows:
        return counts
    from services.canonical_inci_intake import ingest_canonical_inci

    for row in inci_rows:
        pk = row.get("product_key")
        if not pk or pk in skipped_product_keys:
            counts["inci_skipped"] += 1
            continue
        try:
            res = await ingest_canonical_inci(
                pk,
                str(row.get("raw_inci") or ""),
                str(row.get("source") or "reseller_listing"),
                db=database,
            )
            if res.get("status") == "ok" and res.get("written_skus"):
                counts["inci_written"] += 1
            else:
                counts["inci_skipped"] += 1
        except Exception as exc:  # noqa: BLE001 — INCI is best-effort; products/offers already landed
            counts["inci_skipped"] += 1
            logger.warning("apply_ingest_plan INCI write failed for product_key=%s — %s",
                           pk, str(exc)[:200])
    return counts


_ENSURE_MERCHANT_INSERT_SQL = """
                INSERT INTO catalog_merchants
                  (merchant_id, merchant_name, primary_platform, status,
                   source_system, source_ref, metadata_json)
                VALUES
                  (:merchant_id, :merchant_name, :primary_platform, :status,
                   :source_system, :source_ref, CAST(:metadata_json AS jsonb))
                ON CONFLICT (merchant_id) DO NOTHING
                """


async def _prepare_seller_of_record(plan: Dict[str, Any], database: Any) -> Dict[str, Any]:
    """W2 apply-time seller handling, applied to BOTH executors.

    1. EXISTING ROWS WIN (derive from the row): the product upsert never
       updates merchant_id, so for a product_key that already exists the plan
       rows are remapped to the DB row's actual merchant — legacy sentinel
       included. Anything else writes group-membership singletons and observed
       merchant rows for an ownership the catalog does not actually have
       (phantom rows the first re-run over the legacy population would have
       minted at scale). Legacy rows migrate in R3, with parity — never as a
       side effect of a content re-sync.
    2. TRIPWIRE (ADR-009 D2, write boundary): refuse the plan if any NEW
       product/sku row would be created under the banned 'external_seed'
       bucket. Existing sentinel rows remapped by rule 1 are not new writes.
    3. `_ensure_only` merchant rows (the observed sellers of record):
       - attach beats mint: a VERIFIED brand_claims tenant for the registrable
         domain takes the rows — but only when that tenant already has a
         catalog_merchants row; serving surfaces INNER-JOIN it, so remapping
         onto a missing row would silently hide the products. Missing ->
         attach is DEFERRED loudly and the observed identity stands.

    STEP 3 OVERRIDES STEP 1, AND `catalog_products` DOES NOT FOLLOW. A claimed
    attach rewrites `merchant_id` on the plan's pdps AND skus, on top of the pin
    rule 1 just applied — while `_PDP_UPSERT_SQL` never updates
    `catalog_products.merchant_id` (that is rule 1's whole premise). So on this
    path a plan row's merchant is NOT the merchant of the product row it names, by
    construction, until the R3 migration moves the products. Nothing downstream may
    read a plan-vs-stored merchant disagreement as evidence that the STORED row is
    wrong: `_heal_drifted_sku_identity` did, and silently moved live SKUs onto the
    claimed tenant. Live case: flowerbeauty.com.
       - otherwise insert-if-missing (ON CONFLICT DO NOTHING). Never the
         clobbering upsert: its `status = EXCLUDED.status` would downgrade a
         merchant that has graduated beyond 'observed'. A transient insert
         failure is logged and skipped (the plan contract is per-row
         fail-soft); the merchant heals on the next run.
    """
    from db.brand_claims import STATUS_VERIFIED
    from services.seller_identity import BANNED_BUCKET_MERCHANT_ID, etld1

    pdps = plan.get("pdps") or []
    skus = plan.get("skus") or []

    # 1. Existing rows win.
    product_keys = sorted({str(r.get("product_key") or "") for r in pdps if r.get("product_key")})
    existing_by_key: Dict[str, str] = {}
    if product_keys:
        rows = await database.fetch_all(
            "SELECT product_key, merchant_id FROM catalog_products WHERE product_key = ANY(:keys)",
            {"keys": product_keys},
        )
        for row in rows or []:
            data = dict(row)
            existing_by_key[str(data.get("product_key") or "")] = str(data.get("merchant_id") or "")
    planned_by_key: Dict[str, str] = {}
    for row in list(pdps) + list(skus):
        key = str(row.get("product_key") or "")
        existing_merchant = existing_by_key.get(key)
        if existing_merchant:
            planned_by_key.setdefault(key, str(row.get("merchant_id") or ""))
            row["merchant_id"] = existing_merchant
            row["_existing_row"] = True

    # 2. Tripwire on NEW writes only.
    for row in list(pdps) + list(skus):
        if row.pop("_existing_row", False):
            continue
        if str(row.get("merchant_id") or "") == BANNED_BUCKET_MERCHANT_ID:
            raise RuntimeError(
                "ADR-009 D2 violation: refusing to CREATE a product/sku row "
                f"under the banned '{BANNED_BUCKET_MERCHANT_ID}' bucket "
                f"(product_key={row.get('product_key')!r})"
            )

    # 3. Observed seller rows.
    referenced = {str(r.get("merchant_id") or "") for r in list(pdps) + list(skus)}
    merchants = plan.get("merchants") or []
    passthrough: list = []
    claim_memo: Dict[str, Optional[str]] = {}
    for merchant in merchants:
        if not merchant.get("_ensure_only"):
            passthrough.append(merchant)
            continue
        observed_id = str(merchant.get("merchant_id") or "")
        if observed_id not in referenced:
            continue  # every row that named it was remapped to an existing merchant
        registrable = str(merchant.get("source_ref") or "")
        claimed = None
        if registrable:
            if registrable in claim_memo:
                claimed = claim_memo[registrable]
            else:
                # Server-side registrable match against VERIFIED claims — the
                # database handle THIS plan runs on (never the module-global,
                # which diverges under db overrides), and no Python-side scan
                # cap (the old LIMIT-200 scan silently missed claim #201).
                # Column names are brand_claims' REAL ones (`verification_status`,
                # `verified_at`; db/brand_claims.py). Until 2026-09-04 this read
                # `status`/`updated_at`, neither of which exists, so the
                # best-effort except below swallowed a `column does not exist`
                # on EVERY apply and no verified claim ever attached
                # (prod: catalog-curated-brand-onboard-xlv56, flowerbeauty.com).
                # tests/test_w2_claimed_attach_query_postgres.py pins it.
                try:
                    row = await database.fetch_one(
                        """
                        SELECT merchant_id FROM brand_claims
                        WHERE verification_status = :verified
                          AND (
                            lower(coalesce(brand_domain, '')) = :reg
                            OR lower(coalesce(brand_domain, '')) LIKE '%.' || :reg
                          )
                        ORDER BY verified_at DESC NULLS LAST, created_at DESC
                        LIMIT 1
                        """,
                        {"reg": registrable, "verified": STATUS_VERIFIED},
                    )
                    claimed = str(dict(row).get("merchant_id") or "").strip() or None if row else None
                except Exception as exc:  # noqa: BLE001 — attach is best-effort; mint is the honest state
                    logger.warning("W2 claimed-attach lookup failed for %s: %s", registrable, str(exc)[:200])
                    claimed = None
                claim_memo[registrable] = claimed
        if claimed and claimed != observed_id:
            claimed_exists = await database.fetch_one(
                "SELECT 1 FROM catalog_merchants WHERE merchant_id = :mid",
                {"mid": claimed},
            )
            if claimed_exists:
                for row in list(pdps) + list(skus):
                    if row.get("merchant_id") == observed_id:
                        row["merchant_id"] = claimed
                continue  # tenant identity attaches; no observed row is written
            logger.warning(
                "W2 claimed-attach DEFERRED for %s -> %s: claimed merchant has no "
                "catalog_merchants row (serving INNER-JOINs it); observed identity stands",
                registrable, claimed,
            )
        params = {k: v for k, v in merchant.items() if k != "_ensure_only"}
        try:
            await database.execute(_ENSURE_MERCHANT_INSERT_SQL, params)
        except Exception as exc:  # noqa: BLE001 — per-row fail-soft, heals next run
            logger.warning("W2 observed-merchant insert failed for %s: %s", observed_id, str(exc)[:200])
    plan = dict(plan)
    plan["merchants"] = passthrough
    return plan


#: Every row on a planned listing's host. Shared by the apply guard and the dry-run
#: preflight (`find_legacy_retailer_listing_owners`) so that the preflight reports
#: exactly the rows the apply will refuse on. The WHERE clause deliberately does NOT exclude
#: suppressed rows: a suppressed owner still blocks unless its WHOLE chain is retired -- the
#: seed / offer columns feed `legacy_chain_retired` (see `_refuse_parallel_retailer_listings`).
_LEGACY_LISTING_OWNERS_SQL = """
        SELECT cp.product_key, cp.source_domain, cp.canonical_url, cp.suppressed_at, cp.suppression_reason,
               -- "this row's seed" is either link, as identity_resolution's DEACTIVATE_SEEDS_SQL reads it: the
               -- attach back-link, OR the mirror's provenance (source_ref = seed id) -- older mirror rows were
               -- written without the back-link, and such a seed serves while it is active (review of #2448).
               -- "Active" is the SERVING predicate's (services/pdp_renderability.py, acceptable_only): a NULL,
               -- blank or padded status serves too, so it is never evidence of retirement (queue review of #2448).
               EXISTS (SELECT 1 FROM external_product_seeds s
                        WHERE (s.attached_product_key = cp.product_key OR s.id = cp.source_ref)
                         AND coalesce(lower(trim(s.status)), '') IN ('', 'active')) AS has_active_seed,
               EXISTS (SELECT 1 FROM catalog_offers o WHERE o.product_key = cp.product_key
                         AND o.suppressed_at IS NULL) AS has_live_offer
        FROM catalog_products cp
        WHERE lower(split_part(regexp_replace(cp.canonical_url,
                             '^https?://(www[.])?', '', 'i'), '/', 1)) = ANY(:hosts)
        """


#: Suppressions their own lane lifts again, so never a retirement (review of #2448): catalog_sync_service clears a
#: `stale_after_sync` tombstone on the next re-sync (STALE_AFTER_SYNC), and identity_resolution.revert_run revives
#: every `d2_<strategy>` row of the run it reverts, seeds included. Admitting a new listing onto either URL would
#: leave two live listings on it the moment that lane runs.
SELF_REVIVING_SUPPRESSION_REASONS = ("stale_after_sync",)
SELF_REVIVING_SUPPRESSION_PREFIXES = ("d2_",)


def legacy_chain_retired(row: Dict[str, Any]) -> bool:
    """The legacy owner's WHOLE chain is retired: the product suppressed WITH a reason no lane lifts on its own, no
    active seed (attached to it, or its source_ref), no live offer. A suppressed product row alone proves nothing
    (its seeds carry their own status, its offers their own suppression) -- this checks each link. Measured
    2026-09-29: cocomo.sg's 421 old brand-style rows (suppressed 09-27, reason sg_retailer_filed_under_us_partition)
    had 421 inactive seeds and 491 suppressed offers, and still blocked the store's SG re-file on 286 URLs."""
    reason = str(row.get("suppression_reason") or "").strip()
    if not reason or reason in SELF_REVIVING_SUPPRESSION_REASONS or reason.startswith(SELF_REVIVING_SUPPRESSION_PREFIXES):
        return False
    return (row.get("suppressed_at") is not None
            and row.get("has_active_seed") is False and row.get("has_live_offer") is False)


def planned_retailer_listings(plan: Dict[str, Any]) -> Dict[str, str]:
    """Listing identity -> planned `ext:retailer:` product_key. Pure; no DB."""
    from services.catalog_enrichment_agent.ingestion import retailer_listing_identity

    listings = {}
    for pdp in plan.get("pdps") or []:
        if str(pdp.get("product_key") or "").startswith("ext:retailer:"):
            identity = retailer_listing_identity(pdp.get("source_domain"), pdp.get("canonical_url"))
            listings[identity] = pdp["product_key"]
    return listings


async def find_legacy_retailer_listing_owners(
    plan: Dict[str, Any], database: Any, *, listing_aliases: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Every existing row the apply guard would refuse on, in the order it would meet them.

    SELECT-only: the only call made on `database` is one `fetch_all`. Each finding is
    either `kind="conflict"` (another product_key owns a planned listing URL) or
    `kind="identity_unproven"` (an existing row on the host whose URL cannot be turned
    into a listing identity; the guard raises that ValueError as-is). The apply raises
    on the FIRST finding, so order is preserved rather than grouped.
    """
    from urllib.parse import urlsplit

    from services.catalog_enrichment_agent.ingestion import retailer_listing_identity

    listings = planned_retailer_listings(plan)
    listings.update(listing_aliases or {})
    if not listings:
        return []
    rows = await database.fetch_all(
        _LEGACY_LISTING_OWNERS_SQL,
        {"hosts": sorted({listing.split("/", 1)[0] for listing in listings})},
    )
    findings: List[Dict[str, Any]] = []
    for row in rows or []:
        row = dict(row)
        # The candidate's URL owns this comparison. Missing source metadata on
        # an unrelated old listing must not block every product on its host.
        url = row.get("canonical_url") or ""
        try:
            identity = retailer_listing_identity(urlsplit(url).hostname, url)
        except ValueError as exc:
            findings.append({"kind": "identity_unproven", "legacy_product_key": row.get("product_key"),
                             "canonical_url": url, "error": str(exc)})
            continue
        if identity in listings and row.get("product_key") != listings[identity]:
            findings.append({
                # A retired chain is reported, never refused: nothing of it can serve, so the new listing is the
                # URL's only live row. Anything short of that -- a live row, an active seed, a live offer, a
                # suppression without a reason -- is still the conflict it always was.
                "kind": "retired_owner" if legacy_chain_retired(row) else "conflict",
                "listing": identity,
                "planned_product_key": listings[identity],
                "legacy_product_key": row.get("product_key"),
                "suppressed": row.get("suppressed_at") is not None,
                "suppression_reason": row.get("suppression_reason"),
            })
    return findings


_LIVE_RETAILER_LISTINGS_ON_HOST_SQL = """
        SELECT product_key, canonical_url FROM catalog_products
        WHERE product_key LIKE 'ext:retailer:%' AND suppressed_at IS NULL
          AND lower(split_part(regexp_replace(canonical_url, '^https?://(www[.])?', '', 'i'), '/', 1)) = :host
        """


async def live_retailer_listing_owner(database: Any, canonical_url: Optional[str]) -> Optional[str]:
    """The live `ext:retailer:` product that now owns this URL's listing, or None. A tool that REVERTS a retired
    legacy chain asks this first: the apply admitted a new listing on that URL (legacy_chain_retired), so
    reviving the old row would put two live listings on one URL (review of #2448). Cost: one scan of the host's
    live `ext:retailer:` rows per call (the host is an expression, not indexed) -- fine for a revert's handful of
    rows, not for a bulk loop."""
    from urllib.parse import urlsplit

    from services.catalog_enrichment_agent.ingestion import retailer_listing_identity

    url = str(canonical_url or "")
    try:  # a malformed legacy URL ("https://[bad/") must not abort the caller's revert loop
        host = (urlsplit(url).hostname or "").lower()
        host = host[4:] if host.startswith("www.") else host
        identity = retailer_listing_identity(host, url) if host else None
    except ValueError:
        return None
    if not host or identity is None:
        return None
    for row in await database.fetch_all(_LIVE_RETAILER_LISTINGS_ON_HOST_SQL, {"host": host}) or []:
        row = dict(row)
        try:
            if retailer_listing_identity(host, row.get("canonical_url") or "") == identity:
                return row["product_key"]
        except ValueError:
            continue
    return None


def legacy_listing_refusal(finding: Dict[str, Any]) -> str:
    """The message the apply guard raises for this finding (the dry run quotes it)."""
    if finding["kind"] == "identity_unproven":
        return str(finding["error"])
    return (
        "retailer_listing_migration_required: existing product "
        f"{finding['legacy_product_key']} owns {finding['listing']}; migrate/rekey or remove its full legacy chain before onboarding"
    )


async def _refuse_parallel_retailer_listings(plan: Dict[str, Any], database: Any) -> None:
    """A new listing key must not silently leave an older same-URL row eligible.

    The reviewed cohort migration owns retiring old children and seed rows. Both
    executors refuse before any merchant or catalog write when that work remains.

    A SUPPRESSED legacy owner still refuses -- unless its WHOLE chain is proven retired (legacy_chain_retired:
    suppressed with a reason no lane lifts on its own, no active seed, no live offer; 2026-09-29).
    `catalog_products.suppressed_at` is reversible and says nothing about the row's seed/sku/offer chain
    (external_product_seeds carries its own `status`), so a suppressed product row alone is not proof.
    Reviving an admitted chain would put two live listings on one URL. The product-row revivers are closed:
      - catalog_sync re-sync (`stale_after_sync`) and identity_resolution.revert_run (`d2_*`): those reasons
        never count as retired (SELF_REVIVING_SUPPRESSION_*);
      - scripts/withdraw_catalog_rows.py, remediate_unpublished_crawl_rows.py and retire_superseded_brand_keys.py
        reverts skip a row whose URL a live listing now owns (live_retailer_listing_owner).
    KNOWN LIMITS (review of #2448), each needing the new listing retired first:
      - a hand-run revert (e.g. the SQL in scripts/step5_*.py docstrings);
      - a SEED revived without its product -- the seed lane serves without joining catalog_products: a
        revert_run reactivating a d2 loser's seed that is also this row's source_ref, or
        onboard_external_brand_from_crawl re-run on the legacy store (its upsert sets status 'active');
      - a new offer catalog_sync inserts under the suppressed product (it then reads as a live link);
      - a mirror seed linked only by external_product_id is not followed (the mirror insert is DO NOTHING).
    """
    findings = [f for f in await find_legacy_retailer_listing_owners(plan, database) if f["kind"] != "retired_owner"]
    if findings:
        raise ValueError(legacy_listing_refusal(findings[0]))


#: Multi-market storefronts ADR section 3.4 item 4 (approved by the owner 2026-09-26). A brand may run one
#: brand-official storefront per market (us.frankbody.com and frankbody.com are separate Shopify stores),
#: and both land on ONE product row: a brand_official product_key is ext:<brand-title>::<sha1>, no host
#: in it. Exactly one storefront owns that row's canonical copy -- the canonical market's -- and a
#: storefront of any OTHER market attaches its offers (they are per destination URL, so they never
#: collide) WITHOUT overwriting that copy. Without this guard such an apply re-points the row's
#: source_domain / canonical_url / payload at itself and re-labels its INCI.
#:
#: LIVE since the ADR's Phase 2: a retailer_ingest job for an acquisition market (AU/JP) is off the
#: canonical market for every brand, so frankbody.com's AU crawl attaches AUD offers under
#: us.frankbody.com's copy. A second storefront in the SAME market is deliberately not guarded
#: (review of #2353). Keeping the owner's
#: canonical_url there makes the apply gate read back another host's URL (report_for_another_host)
#: and fail the job after its offers were written, on every retry.
DEFAULT_CANONICAL_MARKET = "US"

#: What an offer-only apply keeps from the stored row. Each is filled from the plan only when the
#: stored value is blank. (title and description are not in _PDP_UPSERT_SQL's DO UPDATE at all.)
CANONICAL_OWNER_COLUMNS = ("source_domain", "canonical_url", "image_url", "product_payload")
#: Rows named in counts["canonical_owner_kept"], a DISPLAY sample; the count itself is always complete, and
#: so is counts["canonical_owner_kept_by_host"], the per-(owner, writer) tally the apply gate decides on
#: (scripts/curated_apply_gate.py). Never decide anything on the sample: a brand whose US store owns more
#: than this many products would fail its AU apply after the writes (review of #2358, D2).
CANONICAL_OWNER_KEPT_CAP = 50

_CANONICAL_OWNER_SQL = """
                SELECT product_key, brand, source_domain, canonical_url, image_url, product_payload
                FROM catalog_products
                WHERE product_key = ANY(:keys)
                """


def canonical_market(brand: Optional[str]) -> str:
    """The market whose brand-official storefront owns a brand's canonical product copy: the index's
    primary served market for every brand, until a per-brand decision exists (ADR open question 1)."""
    return DEFAULT_CANONICAL_MARKET


def _storefront_host(value: Any) -> str:
    """A host as storefronts are told apart: lowercased, `www.` dropped. A SUBDOMAIN is kept --
    us.frankbody.com is a different store from frankbody.com (curated_brand_feed._same_storefront_host)."""
    return str(value or "").strip().lower().rstrip(".").removeprefix("www.")


def _enrichment_meta(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    meta = payload.get("enrichment_meta") if isinstance(payload, dict) else None
    return meta if isinstance(meta, dict) else {}


def _is_brand_official_pdp(pdp: Dict[str, Any]) -> bool:
    """A planned row a brand's own storefront writes (ingestion stamps enrichment_meta.source_role; a
    retailer listing is stamped "retailer" and keyed ext:retailer:<listing>, so it never gets here)."""
    return _enrichment_meta(pdp.get("product_payload")).get("source_role") == "brand_official"


def canonical_owner_of(row: Dict[str, Any]) -> Optional[str]:
    """The host of the brand-official storefront whose copy a STORED product row holds, or None.

    A row stamped enrichment_meta.source_role = brand_official is owned by its source_domain. A row
    written before that stamp existed (no source_role) counts as brand-owned only when its domain's name
    IS its brand (offer_seller_identity.brand_owns_domain, Tier A) and it is not a known retailer: a
    legacy copy taken from a reseller's listing has no owner, and the brand's store may replace it
    (ADR-001: the brand's own copy is the canonical anchor)."""
    host = _storefront_host(row.get("source_domain"))
    if not host:
        return None
    role = _enrichment_meta(row.get("product_payload")).get("source_role")
    if role == "brand_official":
        return host
    if role is None:
        from services.offer_seller_identity import brand_owns_domain, is_known_retailer
        if brand_owns_domain(row.get("brand"), host) and not is_known_retailer(host):
            return host
    return None


def _seed_without_gallery(seed: Dict[str, Any]) -> Dict[str, Any]:
    """The seed with its `seed_data.image_urls` cut back to its one image, exactly as the seed writer stores
    it for a seed with no structured gallery (ingestion._build_seed_inserts). For a seed attached to a product
    another brand store owns: the PDP view takes one seed per content_key cluster and appends its images, so
    this store's gallery would land on the owner's page. A seed without a gallery is returned as it is."""
    raw = seed.get("seed_data")
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return seed
    if not isinstance(data, dict) or len(data.get("image_urls") or []) < 2:
        return seed
    data["image_urls"] = [seed["image_url"]] if seed.get("image_url") else []
    data.pop(SEED_IMAGE_URLS_SOURCE_KEY, None)  # no structured gallery left, so no stamp: as main writes it
    return {**seed, "seed_data": json.dumps(data)}


async def _guard_canonical_owner(
    plan: Dict[str, Any], database: Any, *, market: str,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Keep a product row's canonical copy with its canonical-market storefront (see
    DEFAULT_CANONICAL_MARKET). Returns (plan, counts).

    ONLY when the job's `market` is not the brand's canonical_market (the ADR's rule, literally): a
    planned brand_official row whose stored row is owned by a DIFFERENT brand-official storefront is
    applied OFFER-ONLY -- CANONICAL_OWNER_COLUMNS keep the stored values and the plan's INCI for it is
    dropped, while its SKUs and offers still land (the row is still upserted, so the apply's counts and
    the primary-apply gate see every planned product); its seed lands too, with its one image and never this
    store's structured gallery (_seed_without_gallery). A canonical-market apply is never touched and
    triggers no lookup.

    An off-market row with no stored copy is created as today and counted canonical_created_off_market
    for review (the ADR's flag).

    `counts` carries a key only when the guard changed or flagged something, so an apply it had nothing
    to say about reports exactly what it did before."""
    counts: Dict[str, Any] = {}
    pdps = plan.get("pdps") or []
    # Case-blind on both sides: "us" is the US market (pipeline.validate_options and scope_key agree).
    from services.region_pricing import normalize_region
    job_market = normalize_region(market)
    planned = {str(p.get("product_key")): p for p in pdps
               if _is_brand_official_pdp(p) and job_market != normalize_region(canonical_market(p.get("brand")))}
    if not planned:
        return plan, counts
    rows = await database.fetch_all(_CANONICAL_OWNER_SQL, {"keys": sorted(planned)})
    stored_by_key = {}
    for row in rows or []:
        data = dict(row)
        stored_by_key[str(data.get("product_key") or "")] = data
    kept: List[Dict[str, Any]] = []
    out_pdps = []
    for pdp in pdps:
        key = str(pdp.get("product_key") or "")
        if key not in planned:
            out_pdps.append(pdp)
            continue
        stored = stored_by_key.get(key)
        if stored is None:
            counts["canonical_created_off_market"] = counts.get("canonical_created_off_market", 0) + 1
            logger.warning("canonical_created_off_market: %s created by a %s-market apply from %s",
                           key, market, pdp.get("source_domain"))
            out_pdps.append(pdp)
            continue
        owner = canonical_owner_of(stored)
        writer = _storefront_host(pdp.get("source_domain"))
        if owner is None or owner == writer:
            out_pdps.append(pdp)
            continue
        row = dict(pdp)
        for column in CANONICAL_OWNER_COLUMNS:
            value = stored.get(column)
            if value not in (None, ""):
                row[column] = json.dumps(value) if isinstance(value, (dict, list)) else value
        out_pdps.append(row)
        kept.append({"product_key": key, "owner": owner, "writer": writer, "market": market})
    if not kept:
        return plan, counts
    offer_only = {k["product_key"] for k in kept}
    incis = plan.get("incis") or []
    plan = dict(plan)
    plan["pdps"] = out_pdps
    plan["incis"] = [r for r in incis if str(r.get("product_key") or "") not in offer_only]
    if plan.get("seeds"):
        plan["seeds"] = [_seed_without_gallery(s) if str(s.get("attached_product_key") or "") in offer_only else s
                         for s in plan["seeds"]]
    counts["pdps_offer_only_canonical_owner"] = len(kept)
    counts["incis_skipped_canonical_owner"] = len(incis) - len(plan["incis"])
    counts["canonical_owner_kept"] = kept[:CANONICAL_OWNER_KEPT_CAP]
    tally: Dict[tuple, int] = {}
    for k in kept:
        tally[(k["owner"], k["writer"])] = tally.get((k["owner"], k["writer"]), 0) + 1
    counts["canonical_owner_kept_by_host"] = [{"owner": o, "writer": w, "count": n}
                                              for (o, w), n in sorted(tally.items())]
    logger.warning("apply_ingest_plan: %d product(s) applied offer-only, their canonical copy kept with its "
                   "owning storefront: %s", len(kept), kept[:CANONICAL_OWNER_KEPT_CAP])
    return plan, counts


#: What the upsert KEEPS on an existing row: `_PDP_UPSERT_SQL`'s DO UPDATE never sets title or description,
#: so a re-crawl leaves the stored copy (e.g. a description a backfill filled from the product page) in place.
#: A SUPPRESSED row is left out: a thin re-crawl must not re-stage a tombstone from its stored copy (the
#: description backfill refuses them for the same reason, #2429); it keeps the plan's stage as before.
_KEPT_COPY_SQL = """
                SELECT product_key, title, description
                FROM catalog_products
                WHERE product_key = ANY(:keys) AND suppressed_at IS NULL
                """


async def _stage_from_kept_copy(
    plan: Dict[str, Any], database: Any,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Judge each existing row's lifecycle stage by the copy the upsert will actually leave on it. Returns
    (plan, counts).

    WHY. The plan's pdp_lifecycle_stage is computed at ingest from the CRAWLED body
    (ingestion._lifecycle_stage_for_agent_pdp), but `_PDP_UPSERT_SQL` keeps the stored title and
    description and writes that stage. A store whose body_html is its title plus images (koolseoul,
    tartecosmetics.com) therefore re-crawled a backfilled row -- stored copy 140+ chars, published --
    back to draft, and nothing restores it: the description backfill selects only rows under 50 chars.
    Measured 2026-09-29: 279 rows filled that day were one re-crawl from that.

    The stage is recomputed with compute_lifecycle_stage over the planned row with the STORED title and
    description, for rows that exist. Everything else stays the plan's -- image, category, tags -- so a
    product that loses its image or its category still drops, and the ingest's own category rule is
    kept: a planned row whose category does not resolve stays draft whatever its copy. A new row, or one
    whose stored copy is the planned copy, is untouched and triggers nothing but the one lookup.

    `counts["pdp_stage_from_kept_copy_planned"]` tallies PLANNED rows whose stage changed (a row the identity
    gate or an insert failure later skips is still counted); it is present only when a stage changed, so an
    apply with nothing to say reports as before.

    Measured before shipping (prod, 2026-09-29, 15,301 live ingest rows): 0 rows are under-staged against
    their stored copy (nothing to restore), and 0 rows at candidate or above hold a blank title or a
    description under 50 chars (nothing this demotes on its next re-crawl). The 2,128 stored rows whose stage
    exceeds what their copy earns all fail only ingestion's category rule, which this does not change."""
    counts: Dict[str, Any] = {}
    pdps = plan.get("pdps") or []
    keys = sorted({str(p.get("product_key")) for p in pdps if p.get("product_key")})
    if not keys:
        return plan, counts
    rows = await database.fetch_all(_KEPT_COPY_SQL, {"keys": keys})
    stored_by_key = {str(dict(r).get("product_key") or ""): dict(r) for r in rows or []}
    if not stored_by_key:
        return plan, counts
    from services.category_path_aliases import resolve
    from services.pdp_lifecycle import compute_lifecycle_stage

    changed: Dict[str, int] = {}
    out_pdps = []
    for pdp in pdps:
        stored = stored_by_key.get(str(pdp.get("product_key") or ""))
        if stored is None or not resolve(pdp.get("category_path")):
            out_pdps.append(pdp)
            continue
        kept_title, kept_description = stored.get("title"), stored.get("description")
        if kept_title == pdp.get("title") and kept_description == pdp.get("description"):
            out_pdps.append(pdp)
            continue
        stage = compute_lifecycle_stage({**pdp, "title": kept_title, "description": kept_description})
        if stage != pdp.get("pdp_lifecycle_stage"):
            key = f"{pdp.get('pdp_lifecycle_stage')}->{stage}"
            changed[key] = changed.get(key, 0) + 1
            pdp = {**pdp, "pdp_lifecycle_stage": stage}
        out_pdps.append(pdp)
    if not changed:
        return plan, counts
    plan = dict(plan)
    plan["pdps"] = out_pdps
    counts["pdp_stage_from_kept_copy_planned"] = dict(sorted(changed.items()))
    return plan, counts


#: The stored content_key of each planned row the identity ENGINE moved onto it: an applied, not
#: reverted, attach_membership / merge_content_key proposal targeting that key -- the resolver's
#: intake_identity.ENGINE_MOVED_ONTO_SQL, here for a whole plan in one round trip (M3). As in the
#: resolver, the stored key is kept even if the membership has gone missing since.
_GROUPED_STORED_CONTENT_KEY_SQL = """
                SELECT cp.product_key, cp.content_key
                FROM catalog_products cp
                WHERE cp.product_key = ANY(:keys)
                  AND cp.content_key IS NOT NULL
                  AND EXISTS (
                        SELECT 1 FROM identity_resolution_proposals p
                        WHERE p.content_key = cp.content_key
                          AND p.status = 'applied'
                          AND p.kind IN ('attach_membership', 'merge_content_key')
                          AND (p.evidence->>'listing_product_key' = cp.product_key
                               OR p.evidence->'from_product_keys' @> jsonb_build_array(cp.product_key)))
                """


_STORED_CONTENT_KEY_SQL = """
                SELECT product_key, content_key FROM catalog_products
                WHERE product_key = ANY(:keys) AND content_key IS NOT NULL
                """


async def _keep_grouped_content_keys(
    plan: Dict[str, Any], database: Any,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """With the intake identity gate OFF and INTAKE_IDENTITY_ENGINE_MOVE_GUARD on, a row the identity
    engine moved keeps its stored content_key. Returns (plan, counts). Every other
    row is written exactly as before, so a title or brand fix still re-keys it.

    WHY (M3, 2026-10-16). `_PDP_UPSERT_SQL` writes `COALESCE(EXCLUDED.content_key, stored)`, so a re-crawl
    with the gate off writes the plan's make_content_key(brand, title) over the stored key. For a listing
    the identity engine moved onto another product (attach_membership, merge_content_key) that is the
    OLD key: the listing snaps back onto its old family while its membership stays in the new group.
    With the gate ON the resolver chooses the key (and keeps a grouped listing's stored key itself,
    intake_identity._engine_moved_listing_identity), so this runs only with the gate off. The
    statement keeps its single shared DO UPDATE arm (bulk_writer cannot carry a per-row condition
    there), so the guard rewrites the planned row instead.

    `counts["pdp_content_key_kept_for_grouped_row"]` is present only when a planned key was replaced."""
    counts: Dict[str, Any] = {}
    pdps = plan.get("pdps") or []
    keys = sorted({str(p.get("product_key")) for p in pdps if p.get("product_key")})
    if not keys:
        return plan, counts
    count_key = "pdp_content_key_kept_for_grouped_row"
    try:
        rows = await database.fetch_all(_GROUPED_STORED_CONTENT_KEY_SQL, {"keys": keys})
    except Exception as exc:  # noqa: BLE001 -- never fail the store's apply on the guard's own read
        # Unsure which rows the engine moved: keep EVERY stored row's key (fail closed per row, as the
        # resolver's engine_moved_listing_kept_unverified), write new rows as planned, and count it.
        logger.warning("apply_ingest_plan: engine-move lookup failed, keeping stored content_keys: %s",
                       str(exc)[:200])
        count_key = "pdp_content_key_kept_unverified"
        counts["engine_move_lookup_failed"] = 1
        try:
            rows = await database.fetch_all(_STORED_CONTENT_KEY_SQL, {"keys": keys})
        except Exception as exc2:  # noqa: BLE001 -- nothing readable: the plan as is (origin/main's write)
            logger.warning("apply_ingest_plan: stored content_key read failed too: %s", str(exc2)[:200])
            return plan, counts
    stored = {str(dict(r).get("product_key") or ""): dict(r).get("content_key") for r in rows or []}
    kept = 0
    out = []
    for pdp in pdps:
        ck = stored.get(str(pdp.get("product_key") or ""))
        if ck and pdp.get("content_key") != ck:
            pdp = {**pdp, "content_key": ck}
            kept += 1
        out.append(pdp)
    if not kept:
        return plan, counts
    plan = dict(plan)
    plan["pdps"] = out
    counts[count_key] = kept
    return plan, counts


async def apply_ingest_plan(
    plan: Dict[str, Any],
    *,
    batch_label: str,
    db: Any = None,
    batch: bool = False,
    primary_readiness: bool = False,
    market: str = DEFAULT_CANONICAL_MARKET,
    verified_storefront: Optional[VerifiedBrandStorefront] = None,
    price_read: bool = False,
    retire_offers: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persist an ingest plan, optionally handing curated rows to serving policy.

    `retire_offers` (the retailer-ingest shade fold, _retire_offers): stale offers to retire in the SAME
    transaction as the plan's SKU and offer upserts; what was retired is counts["offers_retired"].

    Curated CLI/queue callers select primary_readiness explicitly. Every other
    existing door retains the original counts and best-effort persistence path.
    A failed handoff leaves its persisted counts on the typed exception so an
    operator can retry the same identities without calling a partial run done.

    `market`: the buyer market the plan's offers are priced for (the retailer_ingest job's); it decides
    whether a brand_official plan is its brand's canonical-market storefront (_guard_canonical_owner).

    `price_read`: the caller vouches that every offer price in the plan was read from the merchant in
    this execution, in the currency it is written in. The offer upsert then stamps
    `catalog_offers.price_checked_at = NOW()` (`_offer_upsert_sql_with_price_read`). Default False:
    nothing is dated.
    """
    from db.database import database as global_db
    from services.catalog_enrichment_agent.primary_ingestion import require_primary_plan, require_primary_apply
    from services.exact_retailer_cohorts import (
        COHORT_B_BARE_LISTING_KEY, RETAILER_COHORT_A, RETAILER_COHORT_B, RETAILER_COHORT_C,
    )

    planned_keys = {row.get("product_key") for section in ("pdps", "skus", "offers") for row in plan.get(section) or []}
    planned_keys.update(row.get("attached_product_key") for row in plan.get("seeds") or [])
    if COHORT_B_BARE_LISTING_KEY in planned_keys:
        raise ValueError("the unlocalized cohort B listing is reserved for the observed US product")
    for scope in (RETAILER_COHORT_A, RETAILER_COHORT_B, RETAILER_COHORT_C):
        if (scope is not None and planned_keys.intersection(scope.listings)
                and plan.get("reviewed_secondary_group") != scope.canonical_group_id):
            raise ValueError("reviewed listings require the scoped retailer writer")

    preflight = require_primary_plan(plan) if primary_readiness else None
    counts = await _apply_ingest_plan(plan, batch_label=batch_label, db=db, batch=batch, market=market,
                                      verified_storefront=verified_storefront, price_read=price_read,
                                      retire_offers=retire_offers)
    if not primary_readiness:
        return counts
    from services.catalog_enrichment_agent.primary_readiness import (
        PrimaryReadinessIncomplete, materialize_primary_readiness,
    )
    try:
        require_primary_apply(preflight, counts)
        if int(counts.get("seeds") or 0) != len(plan.get("seeds") or []):
            raise ValueError("incomplete_primary_seed_writes")
    except Exception as exc:
        report = {"status": "failed", "failed_stage": "persistence", "error": str(exc)[:300]}
        raise PrimaryReadinessIncomplete(report, counts) from exc
    try:
        counts["primary_readiness"] = await materialize_primary_readiness(plan, db=db or global_db)
    except PrimaryReadinessIncomplete as exc:
        exc.persisted_counts = dict(counts)
        raise
    return counts


async def _apply_ingest_plan(
    plan: Dict[str, Any],
    *,
    batch_label: str,
    db: Any = None,
    batch: bool = False,
    market: str = DEFAULT_CANONICAL_MARKET,
    verified_storefront: Optional[VerifiedBrandStorefront] = None,
    price_read: bool = False,
    retire_offers: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """Execute an ingest plan (from `ingest_validated_jsonl`) against the DB in FK
    order. Returns counts. Per-row failures are logged and skipped (never abort the
    batch); the offer write goes through `guard_catalog_offer_rows`.

    `batch=True` selects the round-trip-eliminating executor (identical SQL, guard,
    and audit; chunked multi-row upserts with per-row fallback). Default is False —
    byte-for-byte the legacy per-row path for every existing caller."""
    from db.database import database as _global_db

    _refuse_offer_market_currency_mismatch(plan)  # pure: before the connection, before any write
    if plan.get("pdps"):  # ADR-032 M11 item 2: warn only; the plan is written exactly as before
        from services.intake_identity import DOOR_CATALOG_ENRICHMENT as _DOOR, warn_if_door_off_in_production

        warn_if_door_off_in_production(_DOOR, writer="apply_ingest_plan")
    if retire_offers and batch:
        # The retire must share the offers' transaction; the batched executor has none to share.
        raise ValueError("retire_offers needs the per-row executor (batch=False)")
    database = db or _global_db
    if not getattr(database, "is_connected", False):
        await database.connect()

    await _refuse_parallel_retailer_listings(plan, database)
    # Asked here, outside any write transaction. A vouched read on a database without the column
    # writes the pre-246 statement rather than failing every offer.
    price_read = bool(price_read) and await _offer_price_check_present(database)
    plan = await _prepare_seller_of_record(plan, database)
    # BOTH executors: the guard rewrites the planned rows before either one writes them.
    plan, owner_counts = await _guard_canonical_owner(plan, database, market=market)
    # BOTH executors too: the stage the upsert writes must describe the copy the upsert keeps.
    plan, stage_counts = await _stage_from_kept_copy(plan, database)
    # BOTH executors: with the identity gate off, a row the identity engine moved keeps its stored
    # content_key (M3, INTAKE_IDENTITY_ENGINE_MOVE_GUARD, default off: no lookup at all).
    from services.intake_identity import (DOOR_CATALOG_ENRICHMENT, engine_move_guard_enabled,
                                          intake_identity_enabled)

    if engine_move_guard_enabled() and not intake_identity_enabled(DOOR_CATALOG_ENRICHMENT):
        plan, kept_counts = await _keep_grouped_content_keys(plan, database)
        stage_counts = {**stage_counts, **kept_counts}
    # Pure, and after the owner guard: label against the rows and keys that will actually be written.
    plan, label_counts = _label_verified_storefront_offers(plan, verified_storefront)
    owner_counts = {**owner_counts, **stage_counts, **label_counts}

    if batch:
        if plan.get("reviewed_secondary_group"):
            raise ValueError("reviewed secondary retailer apply requires the transactional writer")
        counts = await _apply_ingest_plan_batched(plan, batch_label=batch_label, database=database,
                                                  verified_storefront=verified_storefront, price_read=price_read)
        counts.update(owner_counts)
        return counts

    pdps = plan.get("pdps") or []
    skus = plan.get("skus") or []
    merchants = plan.get("merchants") or []
    offers = plan.get("offers") or []
    seeds = plan.get("seeds") or []
    audit_reasons = plan.get("audit_reasons") or {}

    counts = {"merchants": 0, "pdps": 0, "skus": 0, "offers": 0, "seeds": 0, "offers_skipped": 0}
    counts.update(owner_counts)
    audit = WriterAuditAccumulator(
        writer_name=AGENT_VERSION,
        batch_id=make_batch_id(AGENT_VERSION, batch_label),
    )
    audit.record_info(audit_reasons)

    # 1. catalog_merchants — UPSERT by merchant_id (FK target for offers).
    for merchant in merchants:
        try:
            await database.execute(_MERCHANT_UPSERT_SQL, merchant)
            counts["merchants"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("insert merchant failed for merchant_id=%s — %s", merchant.get("merchant_id"), exc)

    from services.intake_identity import (
        DOOR_CATALOG_ENRICHMENT,
        intake_identity_enabled,
    )

    identity_gate_on = intake_identity_enabled(DOOR_CATALOG_ENRICHMENT)
    plan_variants = _plan_variants_by_product(skus)
    group_targets: Dict[str, str] = {}
    counts["product_groups_failed"] = 0
    counts["pdps_skipped_identity"] = 0
    skipped_product_keys: set = set()
    refusals: Dict[str, Dict[str, Any]] = {}

    # 2. catalog_products — UPSERT by product_key.
    for pdp in pdps:
        if not await _apply_pdp_identity_gate(pdp, identity_gate_on=identity_gate_on, group_targets=group_targets,
                                              refusals=refusals,
                                              variants=plan_variants.get(str(pdp.get("product_key") or ""))):
            counts["pdps_skipped_identity"] += 1
            skipped_product_keys.add(pdp.get("product_key"))
            continue
        try:
            await database.execute(_PDP_UPSERT_SQL, pdp)
            counts["pdps"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("insert pdp failed for product_key=%s — %s", pdp.get("product_key"), exc)
            _note_pdp_refusal(refusals, pdp, "insert_failed", **_exc_detail(exc))

        if str(pdp.get("product_key") or "").startswith("ext:retailer:"):
            target = group_targets.get(pdp["product_key"])
            secondary_group = plan.get("reviewed_secondary_group")
            if secondary_group and (target != secondary_group or not identity_gate_on):
                raise ValueError("reviewed retailer no longer resolves to the approved canonical group")
            if not await _ensure_primary_retailer_group(
                pdp, database=database, target=target, refusals=refusals,
                member_is_primary=not secondary_group,
            ):
                counts["product_groups_failed"] += 1
                skipped_product_keys.add(pdp.get("product_key"))
        else:
            await _ensure_singleton_pg(pdp)

    skus, offers, seeds = _filter_children_of_skipped(
        skipped_product_keys, skus=skus, offers=offers, seeds=seeds
    )

    # 2b. Reconcile every planned SKU with the rows that already hold its key or
    #     its identity (adopt / heal / refuse), and re-key or drop its offers,
    #     BEFORE the upserts run.
    counts["skus_identity_conflict"] = 0
    counts["offers_dropped_for_refused_sku"] = 0
    skus, offers, adoption_counts = await _adopt_existing_sku_identities(
        skus, offers, database=database
    )
    counts.update(adoption_counts)

    async with database.transaction():
        # 3. catalog_skus — INSERT one synthetic 'canonical' SKU per PDP.
        refused_sku_keys: set = set()
        for sku in skus:
            try:
                # SAVEPOINT per row. The residual dual-unique trap raises 23505,
                # and an error inside a Postgres transaction ABORTS it — every
                # later statement (the whole offers stage) would then fail with
                # 25P02, so "logged and skipped" was only ever true off Postgres.
                # The nested transaction rolls back this row alone.
                async with database.transaction():
                    await database.execute(_SKU_UPSERT_SQL, sku)
                counts["skus"] += 1
            except Exception as exc:  # noqa: BLE001
                _note_sku_write_failure(exc, sku, counts)
                refused_sku_keys.add(str(sku.get("sku_key") or ""))

        # A SKU that was refused must not leave an offer behind. catalog_offers has
        # NO foreign key to catalog_skus, so an offer naming a sku_key we did not
        # write is not a pending offer, it is a fake one — the same orphan rule
        # `_filter_children_of_skipped` applies to the children of a skipped PDP.
        offers = _drop_offers_of_refused_skus(offers, refused_sku_keys, counts)

        accepted_offers, skip_reasons, _rejected_offers = await guard_catalog_offer_rows(offers, require_live_links=True)
        if skip_reasons:
            audit.record_skips(skip_reasons)
            counts["offers_skipped"] = sum(skip_reasons.values())

        # 4. catalog_offers — INSERT one row per validated retailer offer.
        landed_offer_ids: set = set()
        for offer in _with_offer_write_defaults(accepted_offers):
            try:
                # SAVEPOINT per row, for the SAME reason the SKU loop above has
                # one. This loop runs INSIDE the transaction opened at the top of
                # this stage; an error inside a Postgres transaction ABORTS it, so
                # without the nested transaction one bad offer turned every later
                # statement into a 25P02 and degraded the enclosing COMMIT to a
                # ROLLBACK — throwing away the SKUs and the offers that had already
                # succeeded, while `counts` went on reporting them as written. The
                # nested transaction rolls back this offer alone.
                async with database.transaction():
                    await database.execute(_offer_sql_for(offer, price_read=price_read), offer)
                counts["offers"] += 1
                landed_offer_ids.add(str(offer.get("offer_id")))
                audit.record_applied(1)
            except Exception as exc:  # noqa: BLE001
                logger.exception("insert offer failed for offer_id=%s — %s", offer.get("offer_id"), exc)

        # 4b. The stale offers the caller classified, retired in THIS transaction, each only behind the
        #     replacement offers that landed above (_retire_offers): they commit together or not at all. An
        #     error here rolls the stage back and raises.
        if retire_offers:
            counts["offers_retired"] = await _retire_offers(database, retire_offers, landed=landed_offer_ids)

    # 5. external_product_seeds — audit + legacy compatibility.
    own_storefronts = _verified_storefronts_by_key(pdps, verified_storefront)
    for seed in seeds:
        try:
            # ADR-009 D3 (docs/adr/ADR-009-seller-of-record-identity.md; IDENTITY
            # _REFERENCE §4): derive the seller-of-record at write time. Enrichment
            # seeds attach to a synthetic `pk_<hash>` (no tenant anchor) → they
            # resolve CROSS to an observed seller, except a seed on the brand-
            # official storefront of its own planned row, which is SELF. NULL only
            # when unmintable (derive logs loudly).
            seed = _seed_with_served_canonical(seed)
            seller_ref, seed_kind = await _derive_seed_seller_for_plan_row(
                seed, verified_storefront_domain=own_storefronts.get(str(seed.get("attached_product_key") or "")),
            )
            # `status = EXCLUDED.status` re-asserts a planned `active` over a seed someone took down: logged
            # (docs/runbooks/seed_reactivation_outside_approval.md). The read never raises, never blocks.
            prior_statuses = await read_seed_statuses(database, [seed.get("id")])
            await database.execute(
                _SEED_UPSERT_SQL,
                {**seed, "seller_ref": seller_ref, "seed_kind": seed_kind},
            )
            log_upsert_revivals(prior_statuses, [seed], tool="catalog_enrichment_agent")
            counts["seeds"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("insert seed failed for id=%s — %s", seed.get("id"), exc)

    # 6. beauty_sku_ingredients — optional INCI capture (after skus exist).
    counts.update(
        await _apply_inci_rows(
            plan.get("incis") or [],
            database=database,
            skipped_product_keys=skipped_product_keys,
        )
    )

    counts["skipped_products"] = _skipped_products(refusals)
    await write_writer_audit_log(audit)
    # The list can be thousands of rows; one log entry past 256 KiB is dropped by Cloud Logging.
    logger.info("apply_ingest_plan applied: %s", {**counts, "skipped_products": len(counts["skipped_products"])})
    return counts


async def _apply_ingest_plan_batched(
    plan: Dict[str, Any],
    *,
    batch_label: str,
    database: Any,
    verified_storefront: Optional[VerifiedBrandStorefront] = None,
    price_read: bool = False,
) -> Dict[str, int]:
    """Round-trip-eliminating executor. Same SQL constants, same offer guard, same
    WriterAuditAccumulator as the per-row path; each stage upserts in chunked
    multi-row VALUES statements with a per-row replay fallback (bulk_writer).

    Unlike the per-row path this does NOT wrap skus+offers in one explicit
    transaction: each multi-row chunk is atomic on its own, and dropping the outer
    transaction is what lets a failed chunk replay row-by-row without a poisoned
    (aborted) Postgres transaction. Every statement is an idempotent ON CONFLICT
    upsert, so a partial commit + replay heals on re-run rather than duplicating."""
    pdps = plan.get("pdps") or []
    skus = plan.get("skus") or []
    merchants = plan.get("merchants") or []
    offers = plan.get("offers") or []
    seeds = plan.get("seeds") or []
    audit_reasons = plan.get("audit_reasons") or {}

    counts: Dict[str, int] = {
        "merchants": 0, "pdps": 0, "skus": 0, "offers": 0, "seeds": 0,
        "offers_skipped": 0, "pdps_skipped_identity": 0, "pdps_skipped_insert": 0,
        "products_fully_skipped": 0, "seeds_skipped_derivation": 0,
    }
    audit = WriterAuditAccumulator(
        writer_name=AGENT_VERSION,
        batch_id=make_batch_id(AGENT_VERSION, batch_label),
    )
    audit.record_info(audit_reasons)

    # 1. catalog_merchants.
    counts["merchants"], _, _ = await bulk_upsert(
        database, _MERCHANT_UPSERT_SQL, merchants, label="merchants"
    )

    from services.intake_identity import (
        DOOR_CATALOG_ENRICHMENT,
        intake_identity_enabled,
    )

    identity_gate_on = intake_identity_enabled(DOOR_CATALOG_ENRICHMENT)
    plan_variants = _plan_variants_by_product(skus)
    group_targets: Dict[str, str] = {}
    counts["product_groups_failed"] = 0
    skipped_product_keys: set = set()
    refusals: Dict[str, Dict[str, Any]] = {}

    # 2. catalog_products — run the per-row identity gate first (it may SKIP rows
    #    and may itself round-trip when enabled), then bulk-upsert the survivors.
    insertable_pdps = []
    for pdp in pdps:
        if not await _apply_pdp_identity_gate(pdp, identity_gate_on=identity_gate_on, group_targets=group_targets,
                                              refusals=refusals,
                                              variants=plan_variants.get(str(pdp.get("product_key") or ""))):
            counts["pdps_skipped_identity"] += 1
            skipped_product_keys.add(pdp.get("product_key"))
            continue
        insertable_pdps.append(pdp)

    def _note_pdp_insert_failure(row: Dict[str, Any], exc: BaseException) -> None:
        # Replaces bulk_upsert's generic per-row log line, so it logs as that did.
        logger.error("bulk_upsert[pdps] row skipped (product_key=%s) — %s", row.get("product_key"), str(exc)[:200])
        _note_pdp_refusal(refusals, row, "insert_failed", **_exc_detail(exc))

    counts["pdps"], counts["pdps_skipped_insert"], pdp_skipped_rows = await bulk_upsert(
        database, _PDP_UPSERT_SQL, insertable_pdps, label="pdps", on_row_error=_note_pdp_insert_failure,
    )
    for row in pdp_skipped_rows:
        # A row rejected before bind never reaches on_row_error; it was still not written.
        _note_pdp_refusal(refusals, row, "insert_failed")
    # Orphan prevention: a PDP whose insert failed joins the skip set so its
    # children are excluded from every later stage (no fake offers/skus/seeds).
    failed_pdp_keys = {r.get("product_key") for r in pdp_skipped_rows}
    skipped_product_keys |= failed_pdp_keys
    inserted_pdps = [p for p in insertable_pdps if p.get("product_key") not in failed_pdp_keys]

    # Singleton product_group memberships — only for PDPs that actually landed and
    # carry a content_key (no side effects for skipped rows). ON CONFLICT DO NOTHING.
    from services.product_group_autogrouper import (
        _UPSERT_SINGLETON_MEMBER_SQL,
        make_singleton_product_group_id,
    )

    for pdp in inserted_pdps:
        if str(pdp.get("product_key") or "").startswith("ext:retailer:"):
            if not await _ensure_primary_retailer_group(
                pdp, database=database, target=group_targets.get(pdp["product_key"]), refusals=refusals,
            ):
                counts["product_groups_failed"] += 1
                skipped_product_keys.add(pdp.get("product_key"))

    singleton_rows = [
        {
            "product_group_id": make_singleton_product_group_id(str(p.get("content_key")).strip()),
            "merchant_id": str(p.get("merchant_id") or ""),
            "platform": str(p.get("platform") or ""),
            "platform_product_id": str(p.get("source_product_id") or ""),
        }
        for p in inserted_pdps if (p.get("content_key") or "").strip()
        and not str(p.get("product_key") or "").startswith("ext:retailer:")
    ]
    try:
        await bulk_upsert(database, _UPSERT_SINGLETON_MEMBER_SQL, singleton_rows, label="pg_singleton")
    except Exception as exc:  # noqa: BLE001 — best-effort, mirrors per-row path
        logger.warning("batched singleton pg mint failed (best-effort): %s", str(exc)[:200])

    if skipped_product_keys:
        logger.info(
            "apply_ingest_plan(batch): %d product(s) fully skipped (children excluded): %s",
            len(skipped_product_keys), sorted(k for k in skipped_product_keys if k),
        )
    counts["products_fully_skipped"] = len(skipped_product_keys)

    skus, offers, seeds = _filter_children_of_skipped(
        skipped_product_keys, skus=skus, offers=offers, seeds=seeds
    )

    # 3. catalog_skus — same identity adoption as the per-row path (ONE helper), then
    #    the same upsert. `bulk_upsert` classifies a failed multi-row chunk as a data
    #    error (a 23505 is not a transport error) and replays the chunk row by row, so
    #    only the genuinely-conflicting row is skipped; `on_row_error` is where that
    #    row's SQLSTATE gets classified and counted.
    counts["skus_identity_conflict"] = 0
    counts["offers_dropped_for_refused_sku"] = 0
    skus, offers, adoption_counts = await _adopt_existing_sku_identities(
        skus, offers, database=database
    )
    counts.update(adoption_counts)
    counts["skus"], _, sku_skipped_rows = await bulk_upsert(
        database, _SKU_UPSERT_SQL, skus, label="skus",
        on_row_error=lambda row, exc: _note_sku_write_failure(exc, row, counts),
    )
    # `bulk_upsert`'s THIRD return is the orphan guard — the same use the PDP stage
    # above makes of it via `_filter_children_of_skipped`. A SKU the replay skipped
    # was not written, so its offers would name a sku_key that does not exist.
    offers = _drop_offers_of_refused_skus(
        offers,
        {str(r.get("sku_key") or "") for r in sku_skipped_rows},
        counts,
    )

    # 4. catalog_offers — SAME guard + audit as the per-row path.
    accepted_offers, skip_reasons, _rejected_offers = await guard_catalog_offer_rows(offers, require_live_links=True)
    if skip_reasons:
        audit.record_skips(skip_reasons)
        counts["offers_skipped"] = sum(skip_reasons.values())
    # One statement per bind shape: rows whose writer declared a market carry the `market` bind,
    # the rest do not (a multi-row VALUES needs one column list). A plan normally has one shape.
    offer_rows = _with_offer_write_defaults(accepted_offers)
    applied_offers = offers_insert_skipped = 0
    shapes = ((_OFFER_UPSERT_PRICE_READ_SQL, _OFFER_UPSERT_MARKET_PRICE_READ_SQL) if price_read
              else (_OFFER_UPSERT_SQL, _OFFER_UPSERT_MARKET_SQL))
    for sql in shapes:
        shaped = [r for r in offer_rows if _offer_sql_for(r, price_read=price_read) is sql]
        if shaped:
            applied, skipped, _osr = await bulk_upsert(database, sql, shaped, label="offers")
            applied_offers += applied
            offers_insert_skipped += skipped
    counts["offers"] = applied_offers
    counts["offers_skipped_insert"] = offers_insert_skipped
    audit.record_applied(applied_offers)

    # 5. external_product_seeds — per-row seller derivation (ADR-009 D3), then bulk.
    seed_rows = []
    own_storefronts = _verified_storefronts_by_key(pdps, verified_storefront)
    for seed in seeds:
        seed = _seed_with_served_canonical(seed)
        try:
            seller_ref, seed_kind = await _derive_seed_seller_for_plan_row(
                seed, verified_storefront_domain=own_storefronts.get(str(seed.get("attached_product_key") or "")),
            )
        except Exception as exc:  # noqa: BLE001 — same skip semantics as the per-row
            # path: one seed's derivation failure must not abort the apply AFTER
            # pdps/skus/offers are committed, nor lose the writer-audit row below.
            logger.exception(
                "seed seller derivation failed for id=%s — seed skipped: %s",
                seed.get("id"), exc,
            )
            counts["seeds_skipped_derivation"] += 1
            continue
        seed_rows.append({**seed, "seller_ref": seller_ref, "seed_kind": seed_kind})
    # As the per-row path: a planned `active` over a seed someone took down is logged (never raises, never blocks).
    prior_statuses = await read_seed_statuses(database, [r.get("id") for r in seed_rows])
    counts["seeds"], _, _ = await bulk_upsert(database, _SEED_UPSERT_SQL, seed_rows, label="seeds")
    log_upsert_revivals(prior_statuses, seed_rows, tool="catalog_enrichment_agent")

    # 6. beauty_sku_ingredients — optional INCI capture (after skus exist). Uses
    #    the same per-row canonical intake as the non-batched path (precedence +
    #    verified actives + serving recompute); best-effort, never aborts.
    counts.update(
        await _apply_inci_rows(
            plan.get("incis") or [],
            database=database,
            skipped_product_keys=skipped_product_keys,
        )
    )

    counts["skipped_products"] = _skipped_products(refusals)
    await write_writer_audit_log(audit)
    # The list can be thousands of rows; one log entry past 256 KiB is dropped by Cloud Logging.
    logger.info("apply_ingest_plan(batch) applied: %s", {**counts, "skipped_products": len(counts["skipped_products"])})
    return counts


_CURRENT_LISTINGS_SQL = """
                SELECT product_key, canonical_url, source_domain FROM catalog_products
                WHERE product_key = ANY(:product_keys)
                """


async def current_listings(product_keys: List[str], *, db: Any) -> Dict[str, Any]:
    """product_key -> (host, listing, canonical_url): the listing its catalog row names today
    (ingestion.content_listing of its canonical_url) and that URL as stored. The listing is
    ingestion.elect_listing_keeper's tie-break: a re-ingest keeps the listing a row already names -- the
    one scripts/repair_same_title_listings.py aligned it to -- unless a stronger rule says otherwise. The
    URL's host spelling (`www.` or not) is the one a re-ingest writes (ingestion.respell_listing_host).
    Read-only; keys with no row or no readable URL are absent."""
    stored = await _stored_rows(product_keys, db=db)
    return _listings_of({k: url for k, (url, _source_domain) in stored.items()})


def _listings_of(stored: Dict[str, str]) -> Dict[str, Any]:
    from services.catalog_enrichment_agent.ingestion import content_listing

    out = {}
    for key, url in stored.items():
        listing = content_listing(url)
        if listing:
            out[key] = (*listing, url)
    return out


async def _stored_rows(product_keys: List[str], *, db: Any) -> Dict[str, Tuple[str, Optional[str]]]:
    """product_key -> (canonical_url, source_domain) as stored (one SELECT); keys with no row or no URL are
    absent, and source_domain is None when the row has none."""
    keys = sorted({str(k) for k in product_keys if k})
    if not keys:
        return {}
    rows = await db.fetch_all(_CURRENT_LISTINGS_SQL, {"product_keys": keys})
    return {str(row["product_key"]): (str(row["canonical_url"]).strip(),
                                      str(row["source_domain"] or "").strip() or None)
            for row in rows if str(row["canonical_url"] or "").strip()}


def content_keys_of(plan: Dict[str, Any]) -> List[str]:
    """Every content-keyed row a plan writes (a row a listing was left out of keeps another; `ext:retailer:`
    rows are keyed by their URL and never move)."""
    keys = {str(p.get("product_key") or "") for p in plan.get("pdps") or []}
    return sorted(k for k in keys if k and not k.startswith("ext:retailer:"))


def retailer_keys_of(plan: Dict[str, Any]) -> List[str]:
    """Every `ext:retailer:` row a plan writes: its listing never moves, but the host spelling its offers and
    seeds were minted under still matters (ingestion.ingest_validated_jsonl `listing_spellings`)."""
    keys = {str(p.get("product_key") or "") for p in plan.get("pdps") or []}
    return sorted(k for k in keys if k.startswith("ext:retailer:"))


async def plan_with_current_listings(records: List[Dict[str, Any]], *, db: Any, market: Optional[str] = None,
                                     source_jsonl: Optional[str] = None,
                                     allow_moves: Any = (), planner: Any = None,
                                     include_reviewed_cohort_a: bool = False,
                                     reviewed_retailer_keys: tuple[str, ...] = ()) -> Dict[str, Any]:
    """ingestion.ingest_validated_jsonl with the listing each of its rows names today, so the plan never
    moves a row off it (`listing_moves`) -- the one way every lane that holds a catalog handle plans.
    `current_listings.status` says what was read for the content-keyed rows; `listing_spellings.status` says
    the same of the `ext:retailer:` rows, read only for the host spelling their offers, seeds and variant SKUs
    already use -- canonical_url and source_domain as stored (never for a listing: those rows cannot move).
    One SELECT serves both. `planner` is the caller's own
    ingest_validated_jsonl (the name its tests patch)."""
    from services.catalog_enrichment_agent.ingestion import ingest_validated_jsonl

    planner = planner or ingest_validated_jsonl
    records = list(records)
    given = {k: v for k, v in (("market", market), ("source_jsonl", source_jsonl)) if v is not None}
    if include_reviewed_cohort_a:
        given["include_reviewed_cohort_a"] = True
    if reviewed_retailer_keys:
        given["reviewed_retailer_keys"] = reviewed_retailer_keys
    first = planner(records, **given)
    content, retailer = content_keys_of(first), retailer_keys_of(first)
    if not content and not retailer:
        return {**first, "current_listings": {"status": "not_applicable"},
                "listing_spellings": {"status": "not_applicable"}}
    stored = await _stored_rows(content + retailer, db=db)
    current = _listings_of({k: stored[k][0] for k in content if k in stored})
    spellings = {k: stored[k] for k in retailer if k in stored}
    statuses = {"current_listings": {"status": "read", "rows": len(current)} if content else {"status": "not_applicable"},
                "listing_spellings": {"status": "read", "rows": len(spellings)} if retailer else {"status": "not_applicable"}}
    if not content and not spellings:
        return {**first, **statuses}  # first ingests only: nothing to re-spell, nothing that could move
    replanned = planner(records, **given, current_listings=current, allow_moves=allow_moves,
                        **({"listing_spellings": spellings} if spellings else {}))
    return {**replanned, **statuses}
