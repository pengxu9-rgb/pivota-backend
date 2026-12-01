# Clear a whole seller (seller holds)

A hold or a withdrawal of one brand stops a seller for agents in every brand and market (migration 304; owner, 2026-12-01:
"Hold whole seller"). This clears it for the seller's other brands. The held brand itself stays down until a person decides
it, and a later hold stops the seller again. A store's myshopify name and its public domain are two sellers here: clear both.

1. The owner's go, for this store, in writing. Keep the link to that message, or its UTC minute and where it is: that is
   `owner_go_ref`. Nobody but the owner can give it.
2. The controller sets `SELLER_HOLD_CLEAR_WRITE=true` on the backend web service, as any other env change. The owner's go for
   step 1 is not a go for this one.
3. A signed-in admin, in their own name, sends `POST /admin/seller-holds/clear` with `domain`, `reason` (at least 20
   characters, about this store, no template text) and `owner_go_ref`. The shared admin key is refused.
4. Check the record: `SELECT * FROM seller_admission_seller_clears ORDER BY id DESC LIMIT 1` (read-only, gated).
5. The controller unsets `SELLER_HOLD_CLEAR_WRITE` the same day, whether or not step 3 worked, and checks that the route
   answers 404 again. It is never left on between clears.

There is no undo: to stop the seller again, hold or withdraw one of its records.
