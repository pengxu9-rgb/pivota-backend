-- 305: THE WRITE-BACK OF LIVE get_offers (ADR-032 Amendment 1 item 7, M7, M8; ADR-031 D1 and
-- Amendment 1 items 3 and 7; ADR-033 Amendment 2 item 5).
--
-- After a get_offers answer the gateway sends the pairs its live search judged. One row here is ONE
-- request-judge membership: an anchor (our product key or signature, or the partner anchor's
-- fingerprint when the product is outside our base) and ONE candidate pointer from a store's DOOR
-- (registrable seller domain, the store's own product id and variant id, the market), with our
-- verdict, its grain, which fields agreed, the judge and model versions and a sha256 of the judged
-- inputs. A later call about the same product reads the active pointers back
-- (db/identity_lane_memberships.read_pointers) and the gateway re-reads price and stock live.
--
-- A SEPARATE TABLE, ON PURPOSE. Not product_group_members (its key is our merchant-scoped
-- (merchant_id, platform, platform_product_id); the agent UI, the autogrouper and the PDP read every
-- row of it) and not identity_resolution_proposals (its subjects are our product_keys; the engine's
-- apply and revert act on every row of it). No existing reader names this table, so the catalog arm,
-- the group lane and the autogrouper never see a request-judge row. A later switch may change that.
--
-- WHAT IS NOT HERE, BY RULE (ADR-031 D1, ADR-032 M3): no price, title, URL, image, description or
-- any other text or field value from the listing. Every column is a key, a closed-vocabulary token,
-- a version, a hash or a time. Nothing from a platform CATALOG is written (open dependency 1 is not
-- answered): `source` admits the door only. No seed, offer or catalog product row is written
-- (ADR-033 Amendment 2 item 5).
--
-- M7 UNDO: a not_shown verdict marks an existing row `reverted` (it is never deleted) and keeps the
-- fingerprint and judge version that reverted it. A reverted row is re-activated only by a later
-- request whose input fingerprint or judge version differs from those. `withdrawn` is terminal for
-- the intake.
--
-- THIS TABLE HAS NO STARTUP HEAL, ON PURPOSE. Nothing in db/schema_guard creates it. A PRODUCTION
-- boot skips db/migrations/, so there this file is applied once, by hand, as a gated one-off after
-- its PR has merged; until then the writer and the reader treat the missing table as "nothing
-- written" / "no pointers". A NON-PRODUCTION boot runs db/migrations/ and builds it.

CREATE TABLE IF NOT EXISTS identity_lane_memberships (
    id BIGSERIAL PRIMARY KEY,
    anchor_kind VARCHAR(16) NOT NULL
        CONSTRAINT ck_identity_lane_memberships_anchor_kind
        CHECK (anchor_kind IN ('product_key', 'partner_anchor')),
    anchor_key VARCHAR(255) NOT NULL,
    seller_domain VARCHAR(253) NOT NULL,
    store_product_id VARCHAR(20) NOT NULL,
    store_variant_id VARCHAR(20) NOT NULL,
    market VARCHAR(2) NOT NULL,
    source VARCHAR(32) NOT NULL
        CONSTRAINT ck_identity_lane_memberships_source
        CHECK (source IN ('shopify_door')),
    stage VARCHAR(32) NOT NULL
        CONSTRAINT ck_identity_lane_memberships_stage
        CHECK (stage IN ('request_judge')),
    verdict VARCHAR(16) NOT NULL
        CONSTRAINT ck_identity_lane_memberships_verdict
        CHECK (verdict IN ('confirmed', 'likely')),
    grain VARCHAR(16) NOT NULL
        CONSTRAINT ck_identity_lane_memberships_grain
        CHECK (grain IN ('variant', 'family')),
    fields_agreed VARCHAR(64) NOT NULL,
    judge_version VARCHAR(64) NOT NULL,
    matcher_model VARCHAR(64) NOT NULL,
    sceptic_model VARCHAR(64) NOT NULL,
    matcher_prompt_version VARCHAR(32) NOT NULL,
    sceptic_prompt_version VARCHAR(32) NOT NULL,
    input_fingerprint VARCHAR(64) NOT NULL
        CONSTRAINT ck_identity_lane_memberships_fingerprint
        CHECK (length(input_fingerprint) = 64),
    status VARCHAR(16) NOT NULL DEFAULT 'active'
        CONSTRAINT ck_identity_lane_memberships_status
        CHECK (status IN ('active', 'reverted', 'withdrawn')),
    created_at TIMESTAMPTZ NOT NULL,
    last_judged_at TIMESTAMPTZ NOT NULL,
    reverted_at TIMESTAMPTZ,
    reverted_fingerprint VARCHAR(64),
    reverted_judge_version VARCHAR(64),
    CONSTRAINT uq_identity_lane_memberships_pair
        UNIQUE (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market)
);

CREATE INDEX IF NOT EXISTS idx_identity_lane_memberships_active_anchor
    ON identity_lane_memberships (anchor_kind, anchor_key, market, last_judged_at DESC)
    WHERE status = 'active';
