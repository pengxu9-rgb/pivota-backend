-- Reverses 315. The rows are re-derivable (the proof job reads them again from each store), so the table is dropped
-- with what it holds; a purchase then finds no proof and is refused.
DROP TABLE IF EXISTS public.woo_checkout_link_proofs;
