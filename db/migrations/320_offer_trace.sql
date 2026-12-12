-- Additive, initially dark. Only backend code can write financial or execution facts.
-- owner_hash is meaningful only within (channel, agent_id). Never export it.
CREATE TABLE IF NOT EXISTS offer_intents (
    channel TEXT NOT NULL CHECK(channel IN ('agent','shopping')),
    agent_id TEXT NOT NULL, owner_hash TEXT NOT NULL, request_id TEXT NOT NULL,
    entry_mode TEXT NOT NULL CHECK(entry_mode IN ('external_link','recommendation','unattributed')),
    provider TEXT, market TEXT, decision_id TEXT,
    identity_basis TEXT NOT NULL CHECK(identity_basis IN ('agent_asserted','account','guest')),
    is_test BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(channel, agent_id, owner_hash, request_id)
);
CREATE INDEX IF NOT EXISTS ix_offer_intents_cohort ON offer_intents(channel, agent_id, created_at);

-- HMAC identifiers from the Shopping Agent proxy only. No purchase authority.
CREATE TABLE IF NOT EXISTS offer_observations (
    channel TEXT NOT NULL CHECK(channel='shopping'),
    agent_id TEXT NOT NULL, owner_hash TEXT NOT NULL, request_id TEXT NOT NULL,
    action_id TEXT NOT NULL, event TEXT NOT NULL CHECK(event IN
        ('requested','delivered','rendered','selected','checkout_started','outbound')),
    prior_action_id TEXT, choice_action_id TEXT, provider TEXT,
    offer_ref TEXT, merchant_ref TEXT, product_ref TEXT, variant_ref TEXT,
    rank INTEGER, price_minor BIGINT, currency TEXT, quantity INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(channel, agent_id, owner_hash, request_id, action_id, event),
    FOREIGN KEY(channel,agent_id,owner_hash,request_id)
      REFERENCES offer_intents(channel,agent_id,owner_hash,request_id) ON DELETE CASCADE
);

-- One immutable, server-resolved offer snapshot per winning checkout. Unknown
-- origin is kept apart from the two attributable acquisition cohorts.
CREATE TABLE IF NOT EXISTS offer_checkout_bindings (
    channel TEXT NOT NULL CHECK(channel='agent'),
    agent_id TEXT NOT NULL, owner_hash TEXT NOT NULL, request_id TEXT NOT NULL,
    action_id TEXT NOT NULL, snapshot_id TEXT NOT NULL UNIQUE,
    rail TEXT NOT NULL, rail_purchase_id TEXT NOT NULL,
    merchant_domain TEXT NOT NULL, product_key TEXT NOT NULL, variant_id TEXT NOT NULL,
    platform TEXT NOT NULL, market TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(quantity>0),
    unit_minor BIGINT NOT NULL CHECK(unit_minor>0), currency TEXT NOT NULL,
    route_decision TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(rail,rail_purchase_id),
    FOREIGN KEY(channel,agent_id,owner_hash,request_id)
      REFERENCES offer_intents(channel,agent_id,owner_hash,request_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_offer_bindings_intent ON offer_checkout_bindings(agent_id,owner_hash,request_id);
CREATE INDEX IF NOT EXISTS ix_offer_bindings_agent_time ON offer_checkout_bindings(agent_id,created_at);

CREATE TABLE IF NOT EXISTS offer_payment_facts (
    rail TEXT NOT NULL, rail_purchase_id TEXT NOT NULL,
    submission_key TEXT NOT NULL, fact TEXT NOT NULL CHECK(fact IN
      ('dispatched','rail_completed','held','failed','declined','paid','receipt_matched','conflict','adjustment_conflict')),
    provider TEXT NOT NULL, executor TEXT NOT NULL, amount_minor BIGINT, currency TEXT,
    receipt_key TEXT, occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(rail,rail_purchase_id,submission_key,fact),
    UNIQUE(receipt_key,fact),
    FOREIGN KEY(rail,rail_purchase_id) REFERENCES offer_checkout_bindings(rail,rail_purchase_id) ON DELETE CASCADE
);
-- No implicit rights. A store must have a current explicit grant for this
-- exact source and use. Removing a grant removes its graph rows immediately.
CREATE TABLE IF NOT EXISTS offer_graph_grants (
    agent_id TEXT NOT NULL, merchant_domain TEXT NOT NULL,
    evidence_ref TEXT NOT NULL CHECK(length(evidence_ref)>0),
    valid_from TIMESTAMPTZ NOT NULL, valid_until TIMESTAMPTZ NOT NULL,
    CHECK(valid_until>valid_from), PRIMARY KEY(agent_id,merchant_domain)
);

-- Verified cumulative refund snapshots. Repeated observations are idempotent.
CREATE TABLE IF NOT EXISTS offer_payment_adjustments (
    rail TEXT NOT NULL, rail_purchase_id TEXT NOT NULL, receipt_key TEXT NOT NULL,
    refunded_minor BIGINT NOT NULL CHECK(refunded_minor>=0),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(rail,rail_purchase_id,receipt_key,refunded_minor),
    FOREIGN KEY(rail,rail_purchase_id) REFERENCES offer_checkout_bindings(rail,rail_purchase_id) ON DELETE CASCADE
);
