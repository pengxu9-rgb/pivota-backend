-- 315: stored proof that a catalog product can be bought through a WooCommerce checkout link (db/woo_checkout_link_proofs.py).
--
-- The A2A rail buys a product on a WooCommerce store through its `/checkout-link/` URL (WooCommerce >= 10.0),
-- built by services.outbound_links_service.build_woo_checkout_link. Nothing in the catalog names the store's own
-- product id, says the product is still for sale at our price, that the store takes a card, or that its checkout link
-- lands on checkout with our click id. services.woo_checkout_link_preflight reads all of that from the store's public
-- Store API; this table keeps its result, one row per catalog (product_key, sku_key), so a purchase reads a stored
-- fact and never calls the store. `verdict` is a woo_checkout_link_preflight.Verdict value; only 'ELIGIBLE' lets a
-- purchase through, and every other verdict is kept so the writer can tell "refused" from "never checked".
-- price_minor is in our minor unit of `currency` (utils.money.AGREED_MINOR_EXPONENTS: cents for USD, yen for JPY).
--
-- Nothing writes this table yet (the proof job is a later change). The reader is the A2A create path's WooCommerce
-- branch (routes/agent_commerce_woo_cart.py), which runs only while A2A_WOO_CHECKOUT_LINK_ENABLED is on and the host is
-- listed in A2A_WOO_MERCHANTS; an empty table refuses every such purchase.
--
-- Every name is schema-qualified (public.), so the file means the same under any search_path (restore runs with an
-- empty one). The CHECKs call only pg_catalog functions (length, ltrim) and the ~ operator.
-- Every CHECK is a flat AND/OR of comparisons (no BETWEEN, no nested AND): PostgreSQL prints that the same way
-- after pg_dump/pg_restore, so a restored copy reads as exactly this table (a BETWEEN inside an AND does not).
--
-- Migrations do not self-apply in prod; ensure_table() in db/woo_checkout_link_proofs.py runs the identical CREATE at
-- first use. This file is the record, and what the SQL gates plan against.

CREATE TABLE IF NOT EXISTS public.woo_checkout_link_proofs (
  product_key     TEXT NOT NULL,
  sku_key         TEXT NOT NULL,
  shop_host       TEXT NOT NULL CHECK (length(shop_host) >= 1 AND length(shop_host) <= 255),
  woo_product_id  TEXT NOT NULL CHECK (
    length(woo_product_id) >= 1 AND length(woo_product_id) <= 20 AND ltrim(woo_product_id, '0123456789') = ''
    AND woo_product_id NOT LIKE '0%'
  ),
  product_type    TEXT,
  verdict         TEXT NOT NULL,
  price_minor     BIGINT CHECK (price_minor IS NULL OR price_minor >= 0),
  currency        TEXT CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
  card_available  BOOLEAN,
  checked_at      TIMESTAMPTZ NOT NULL,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT ck_woo_checkout_link_proofs_eligible_has_evidence CHECK (
    verdict <> 'ELIGIBLE' OR (
      price_minor IS NOT NULL AND price_minor > 0 AND currency IS NOT NULL
      AND card_available IS NOT NULL AND card_available = TRUE
      AND product_type IS NOT NULL AND product_type IN ('simple', 'variation')
    )
  ),
  PRIMARY KEY (product_key, sku_key)
);
