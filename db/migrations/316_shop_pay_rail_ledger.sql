-- 316: THE SHOP PAY RAIL'S LEDGER (ADR-036), and the parent ledger's rail AND executor vocabularies widened to admit
-- it: rail 'shop_pay', executor 'ucp_complete' (Pivota completes the store's own UCP checkout with the buyer's saved
-- Shop Pay instrument, from one backend function).
--
-- shop_pay_purchases:              one row per purchase attempt, a state machine in a column. Its money rules are
--                                  CHECKs as well as code (db/shop_pay_rail_ledger, the module docstring): a
--                                  `completing` row has its journal stamp, its checkout and the buyer's Pay tap; a
--                                  `completed` row has its journal stamp; no `refused`/`expired` after the journal;
--                                  no token on a terminal row. No buyer contact is stored.
-- shop_pay_rail_worker_heartbeat:  ONE row, the rail worker's last tick, read by the create route.
--
-- The same DDL is in db/shop_pay_rail_ledger (`ensure_shop_pay_rail_schema`), run at boot on both dialects
-- (db/schema_guard.ensure_required_schema_light); tests/test_shop_pay_rail_ledger_postgres.py proves the two build
-- the same schema. Two new, empty tables lock nothing that exists.
--
-- THE PARENT'S CHECKS. agent_purchases.ck_agent_purchases_rail and ck_agent_purchases_executor are dropped and
-- re-added (named in 264 for exactly this). Each locks agent_purchases briefly (ACCESS EXCLUSIVE, a validating scan
-- of a small table); the lock_timeout bounds the wait instead of queueing writers behind it. The boot heal
-- (db/agent_purchase_ledger.ensure_agent_purchase_schema) does it on a live table in two guarded steps instead.
--
-- Each list CHECK, the parent's two included, is written `col::text IN (...)`, as in 311 and 313: the one spelling
-- PostgreSQL prints back the same after a dump and restore. (264's `rail IN (...)` printed back as another text
-- after a restore, so the boot heal of a restored copy never matched it and re-did the ALTER on every boot.)
--
-- schema-guard-exempt: this migration adds no column to an existing table.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS public.shop_pay_purchases (
    id VARCHAR(40) PRIMARY KEY,
    agent_id VARCHAR(128) NOT NULL,
    agent_user_ref_hash VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'opened' CONSTRAINT ck_shop_pay_purchases_state CHECK (state::text IN (
        'opened', 'awaiting_shop_login', 'building_checkout', 'awaiting_pay', 'completing',
        'completed', 'failed', 'refused', 'expired')),
    merchant_domain VARCHAR(253) NOT NULL,
    checkout_url TEXT NOT NULL,
    product_key VARCHAR(255),
    product_name TEXT,
    variant_title TEXT,
    quantity INTEGER NOT NULL DEFAULT 1 CONSTRAINT ck_shop_pay_purchases_quantity CHECK (quantity > 0),
    market VARCHAR(2) NOT NULL,
    currency VARCHAR(3) NOT NULL,
    our_price_minor BIGINT NOT NULL CONSTRAINT ck_shop_pay_purchases_price CHECK (our_price_minor > 0),
    consent_version VARCHAR(32),
    store_checkout_id VARCHAR(128),
    store_total_minor BIGINT,
    store_shipping_minor BIGINT,
    store_tax_minor BIGINT,
    pay_confirmed_at TIMESTAMPTZ,
    pay_total_minor BIGINT,
    pay_currency VARCHAR(3),
    pay_instrument_label TEXT,
    pay_checkout_fingerprint VARCHAR(64),
    pay_terms_version VARCHAR(32),
    complete_started_at TIMESTAMPTZ,
    buyer_action_kind VARCHAR(24) CONSTRAINT ck_shop_pay_purchases_action CHECK (
        buyer_action_kind IS NULL OR buyer_action_kind::text IN ('wallet_sign_in', 'pay_confirm', 'authenticate')),
    buyer_action_url TEXT,
    buyer_action_expires_at TIMESTAMPTZ,
    merchant_order_id VARCHAR(128),
    merchant_order_status_url TEXT,
    refusal_reason VARCHAR(64),
    last_error_code VARCHAR(64),
    buyer_token_ciphertext TEXT,
    buyer_token_expires_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_poll_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_by VARCHAR(64),
    claimed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    state_entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    terminal_at TIMESTAMPTZ,
    CONSTRAINT ck_shop_pay_purchases_journal CHECK (
        complete_started_at IS NULL OR state::text IN ('completing', 'completed', 'failed')),
    CONSTRAINT ck_shop_pay_purchases_completing CHECK (
        state <> 'completing' OR (complete_started_at IS NOT NULL AND store_checkout_id IS NOT NULL
                                  AND pay_confirmed_at IS NOT NULL)),
    CONSTRAINT ck_shop_pay_purchases_completed CHECK (state <> 'completed' OR complete_started_at IS NOT NULL),
    CONSTRAINT ck_shop_pay_purchases_token_ends CHECK (terminal_at IS NULL OR buyer_token_ciphertext IS NULL)
);

CREATE INDEX IF NOT EXISTS idx_shop_pay_purchases_owner
    ON public.shop_pay_purchases (agent_id, agent_user_ref_hash, created_at);

CREATE INDEX IF NOT EXISTS idx_shop_pay_purchases_due
    ON public.shop_pay_purchases (state, next_poll_at);

CREATE TABLE IF NOT EXISTS public.shop_pay_rail_worker_heartbeat (
    id SMALLINT PRIMARY KEY CONSTRAINT ck_shop_pay_rail_worker_heartbeat_one CHECK (id = 1),
    ticked_at TIMESTAMPTZ NOT NULL
);

ALTER TABLE public.agent_purchases DROP CONSTRAINT IF EXISTS ck_agent_purchases_rail;
ALTER TABLE public.agent_purchases ADD CONSTRAINT ck_agent_purchases_rail CHECK (rail::text IN ('reap', 'a2a', 'shop_pay'));
ALTER TABLE public.agent_purchases DROP CONSTRAINT IF EXISTS ck_agent_purchases_executor;
ALTER TABLE public.agent_purchases ADD CONSTRAINT ck_agent_purchases_executor CHECK (executor::text IN ('rail_managed', 'ucp_complete'));
