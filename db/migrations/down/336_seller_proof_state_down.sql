-- Reverses 336 (the seller proof state), ONE statement. Set SELLER_PROOF_STATE=off first. Dropping it loses the
-- proof state and the lift audit rows; take a copy first if a seller is `blocked` or `proven`.
-- Applied like 336, as a gated one-off under its own go, by scripts/ops/apply_parted_migration.py (dry run first).

-- @part 1-down transaction
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog, pg_temp;
DROP TABLE IF EXISTS public.seller_proof_lifts, public.seller_proof_orders, public.seller_proof_state;
