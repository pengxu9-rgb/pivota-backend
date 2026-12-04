# Clear a whole seller (seller holds)

A hold or a withdrawal of one brand stops a seller for agents in every brand and market (migration 304; owner, 2026-12-01:
"Hold whole seller"). This clears it for the seller's other brands.

What it does not do:

- The brand that was held or withdrawn stays down for agents in every market, for good (owner, 2026-12-01: "brand-wide").
  Only a person's record serves it, market by market: a person deciding one market does not decide another. Another
  spelling that gives another brand key is another brand here and comes back with the rest.
- A record of every brand (`*`) stays down in its own market only.
- A store's myshopify name and its public domain are two sellers here: clear both.
- It does not undo a withdrawal. A person's record whose decision is brought up to date with an UPDATE does not serve over
  a later withdrawal: withdraw it and write a new one (which is a withdrawal: see below).
- It is not lasting. Any later hold or withdrawal stops the whole seller again, and replacing a person's record is a
  withdrawal (one live record per key), so it needs another clear.

1. Decide the held brand first: withdraw the held record, and write the person's new record if it is admitted. Done after
   the clear, that withdrawal stops the whole seller again.
2. The owner's go, for this store, in writing. Keep the link to that message, or its UTC minute and where it is: that is
   `owner_go_ref`. Nobody but the owner can give it.
3. Read what stands (read-only, gated), and read each record: `SELECT id, brand_key, market, held_at, held_by, held_reason,
   withdrawn_at, withdrawn_by, withdraw_reason FROM public.seller_admissions WHERE id = ANY
   (public.seller_admission_standing_ids('examplestore.test'))`. Their ids are `record_ids`.
4. The controller sets `SELLER_HOLD_CLEAR_WRITE=true` on the backend web service, as any other env change. The owner's go for
   step 2 is not a go for this one.
5. A signed-in admin, in their own name, sends `POST /admin/seller-holds/clear` with `domain`, `reason` (at least 20
   characters and four different words, about this store, no template text), `owner_go_ref` and `record_ids`. The shared
   admin key is refused. `409 records_changed`: other records stand than were read; go back to step 3. `503`: nothing was
   cleared, or the answer was lost: look (step 6) before sending it again. The code checks that the token names someone,
   not that it is the caller's own: use your own sign-in, never one made for this. Everything goes in the body: the app's
   request log keeps the path and the query string of every request. At log level DEBUG the database library prints every
   statement with its values: the service must not run at DEBUG while the switch is on.
6. Check the record (read-only, gated): `SELECT * FROM public.seller_admission_seller_clears ORDER BY id DESC LIMIT 1`.
7. The controller unsets `SELLER_HOLD_CLEAR_WRITE` the same day, whether or not step 5 worked, and checks that the route
   answers 404 again, to a GET as well as a POST. It is never left on between clears.

There is no undo. To stop the seller again, withdraw one of its live records that is not an exclusion (withdrawing an
exclusion lifts it and stops nothing), or write a new person record that is held. At READ COMMITTED, which is what psql and
the app use: the database refuses a hold or a withdrawal at any other level. A held record keeps its key and tier. A
record that is already withdrawn cannot be held (the database refuses it: it would stop nothing), and one already held
cannot be held again.

A person's live record keeps its key, tier and merchant ids: withdraw it and write a new one. If a hold, a withdrawal or a
lift is refused by `ck_seller_admissions_brand_key_normal_form`, the key function has changed since the record was written:
that record cannot be changed at all, and no question finds it any more. Write the stop as a NEW record under the key the
brand has now (`SELECT public.seller_brand_key('the brand as the store writes it')`): an exclusion, or a person's record that
is held. Name the old record's id in the new one's evidence and leave the old one. If another live record of that seller and
market already has the new key, it is the one that decides: hold it, or withdraw it (both stop the seller) before writing
the new one. A stale record that was already held still stops the seller's agents, but no longer a person's record of that
brand.

BY MERCHANT ID (a seller with no domain): another seller's withdrawal that covers the id is undone by no record, so these
stay `withdrawn` for good, until a later change gives a person a recorded way to clear them: both sellers withdrawn and
written again; a wrong merchant id corrected by withdrawing the record and writing a right one; a withdrawn record of another
domain, of any tier. Nothing looks a seller up by merchant id yet.

If a hold or a withdrawal of an agent's record is refused by `ck_seller_admissions_origin_agent_evidence`, the record's
evidence no longer passes the rule it was written under: send `evidence = '[]'` in the same UPDATE. The stop must not wait.
