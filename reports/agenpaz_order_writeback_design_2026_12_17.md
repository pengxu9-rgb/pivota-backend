# AgenPaz post-order index write-back: design (2026-12-17)

Peng's rule (12-16): place the order without the offer being in our commerce index, then add the product and seller
to the index afterwards, with conversion tracking and other transaction data. The live read prices and proves every
purchase; the index is legacy and never a source of truth. Nothing on main writes anything back after an order yet.

## Decision: a new table, not upserts into `catalog_products` / `catalog_offers`

Writing into the catalog tables would change what later purchases do, because existing code reads those tables:

| Reader of catalog rows | What a written row would do |
|---|---|
| `shopify_link_evidence._known()` (dial-off lane, `market is None`) | Makes the item "known", so the unseen live path returns `None` and the purchase falls back to the indexed resolver, which prices from the catalog row. **That would make the index a price source.** |
| `_index_exclusion()` (under `ANY_ITEM`) | Adds the row's seller and brand to the exclusion check. Low risk, but it is still a gate fed by our own write. |
| Search, offers, `get_product`, PDP | Serve `catalog_offers` prices to agents as offers. |
| `KNOWN_ITEM` pointer SQL in `routes/agent_commerce_purchases.py` | Turns a written row into a pointer the route resolves. |

So the write-back goes to a **new table with no readers in any purchase, search or offer path**:
`agenpaz_order_outcomes`, migration **332** (hand-applied `.sql.disabled` plus a down file). 332 is free on main and on
every remote branch, as of 12-17. Promoting these pointers into catalog search, so items become discoverable, is a
separate step that needs its own decision, because it would expose a price to search. It is not part of this PR.

## What is written: one row per purchase

| Group | Columns | Source |
|---|---|---|
| Key | `purchase_id` (PK) | `a2a_rail_purchases.id` |
| Seller and store | `store_host` (www folded, the verdicts' `fold`), `shop_domain`, `seller_id` (`agenpaz_seller_id`, migration 330), `platform` (`shopify` or `storefront`) | the purchase row and its live evidence (migration 318) |
| Product and variant | `product_key` (live key), `product_id`, `product_path` (handle or path), `variant_id`, `item_ref` (the 16-hex digest `agenpaz_store_verdicts` uses, so the two tables join), `product_title`, `variant_title`, `brand` | the live evidence and the purchase row |
| Price proven at order time | `unit_minor`, `quantity`, `currency`, `market_country` (`a2a_markets.market_for_currency`), `read_at` (the live read's epoch, `observed_at`) | the evidence. The worker re-proves `unit_minor = our_price_minor` before it sends anything. |
| Outcome and conversion | `outcome` (completed, failed, refused or expired), `outcome_code` (`refusal_reason`, else `last_error_code`; code-shaped or NULL), `paid_total_minor` (`final_total_minor`, completed only; a CHECK enforces this), `ordered_at` (`created_at`), `ended_at` (`terminal_at`), `agent_id` (the partner agent that sent it) | the purchase row |
| Bookkeeping | `written_at` | `now()` |

Conversion rates per seller, store, product or agent are aggregate queries over this table. There are no counter
columns, so a retried write cannot double-count.

## Where and when

- **Who writes it:** a new module, `db/agenpaz_order_outcomes.py`, called by **one sweep at the end of every A2A
  rail worker tick** (`a2a_rail_worker.run_tick`). The sweep runs after the claimed steps, so a terminal move in a
  tick is written back in that same tick.
- **Why a sweep instead of a hook at each terminal write:** terminal states are written in several places. The
  worker's `transition_as_holder`, the expiry sweep (`expire_overdue_purchases`), `operator_fail_held_checkout`,
  `close_declined` and the contact purge can all end a purchase. A sweep over terminal rows catches every producer,
  including a write that was lost.
- **Which purchases:** a terminal state, `agenpaz_seller_id IS NOT NULL` (dynamic AgenPaz), and a live-evidence row
  (an inner join, so only live-path purchases), with `terminal_at` in the last 30 days and no row in the table yet.
  The query is driven from the evidence table, which is small, and joins the purchase on its primary key. At most
  25 rows per tick.
- **Off the request path:** it runs only in the worker job, never in a web request.
- **Best-effort:** every error is logged by type only (no values) and the sweep returns. It runs after the steps
  and outside their try/finally, so it cannot change a purchase, a lease or the tick's step counts. A tick that is
  cut short skips it, and the next tick catches up.
- **Switch:** `AGENPAZ_ORDER_WRITEBACK_ENABLED`, OFF by default. While it is off, the sweep issues no query at all.
  Apply migration 332 before turning it on. If the switch is on and the table is missing, the sweep logs a warning
  and continues.

## Added after the controller's review (12-17)

Peng confirmed the separate table ("yes, separate table for now"). The controller's conditions, and how each is met:

- **Retention:** rows are kept 395 days (13 months) after the purchase ended, then purged by the same sweep, at most
  500 per tick, using a new `ended_at` index.
- **Bounded:** on Postgres each statement runs in its own transaction with its own `statement_timeout` (2 s for
  reads, 1 s for writes). No write starts after a 3 s budget. Nothing is cancelled from the client.
- **Index-backed:** migration 332 part 2 adds a partial index, built `CONCURRENTLY`:
  `ix_a2a_rail_purchases_agenpaz_ended ON a2a_rail_purchases (terminal_at, id) WHERE agenpaz_seller_id IS NOT NULL
  AND state IN (completed, failed, refused, expired)`. Part 3 checks that both indexes exist and are valid. The read
  now starts from the purchases, through this index, with a `now()` cutoff (`clock_timestamp()` is volatile and
  cannot bound an index). It reaches the evidence and the outcomes table by primary key. A Postgres test shows the
  planner's own plan with 20k ended legacy purchases.
- **Columns:** a test asserts that the INSERT's column list, plus `written_at`, equals the table's columns.

## Added after the controller's second review (12-17): no head-of-line stall

The due read is oldest first, 25 a tick, and selects purchases with no row yet. A purchase that could never be
written stayed due on every tick, so 25 of them at the head would have stopped every newer write for up to 30 days.

- **Every due purchase now leads to exactly one row.** When no pointer can be named (`outcome_row` returns None), or
  the database refuses the row for its data (SQLSTATE class 22 data exception or 23 integrity constraint: a value
  too long, a CHECK), the sweep writes a SKIP row: purchase, agent, seller, outcome, outcome code, times, and
  `skip_reason` = `no_pointer` or `unwritable`. Every pointer and evidence column is NULL.
- **Migration 332:** those columns are now nullable. A new CHECK, `ck_agenpaz_order_outcomes_written`, requires a
  row to be either all pointers and evidence (`skip_reason` NULL) or a skip with none of them, never part of each.
  `ck_agenpaz_order_outcomes_skip_reason` allows only the two reasons. The shape check now expects eight CHECKs.
- **A skip row cannot itself be refused for its data:** each value comes from a purchases column no wider than its
  own (id 40, agent 128, seller 50, terminal state, `created_at` and `terminal_at` NOT NULL in the due read).
- **Transient failures are not skipped:** a timeout, a lost connection or a missing table leaves the purchase due,
  and the next tick tries again.
- **Tests:** 26 unwritable purchases (13 with no pointer, 13 refused by a CHECK) end before a good one. The first
  sweep skips 25, the second skips 1 and writes the good one, and the third reads nothing. On Postgres a value one
  character over its column is skipped as `unwritable`. A lost connection is retried, not skipped. The CHECKs refuse a
  skip with a pointer, a written row missing one, and an unknown reason.
- **Part 2's lock waits are bounded:** part 2 now sets `lock_timeout = '1min'` (a plain SET: the part runs outside
  any transaction; the parted runner RESETs it after the part). Checked on PG 17: it cuts the build's wait for an
  older open transaction, which leaves an INVALID index. The apply kit names that state and refuses, and gives the
  fix: `DROP INDEX CONCURRENTLY`, then apply again.

## Idempotency key

`purchase_id`, which is the primary key. Writes are `INSERT ... ON CONFLICT (purchase_id) DO NOTHING`, and the sweep
also skips purchases that already have a row (`NOT EXISTS`). A terminal state has no transition out of it
(`ALLOWED_TRANSITIONS`), so the first write is final. Two workers racing on the same purchase write one row.

## PII check

- **Never selected:** the sweep's SELECT is an explicit column list. It never names `buyer_email`,
  `shipping_address`, `agent_user_ref_hash`, `member_id`, any `card_*` or `payment_*` column, `checkout_url`,
  `buyer_action_url`, `merchant_order_id`, `merchant_order_status_url` or the evidence's `click_id`.
- **No such column in the table:** the table holds store, product, price and outcome data only. `agent_id` is the
  partner agent's id, not the buyer's.
- **Tests:** a test asserts that the SELECT text and the table's columns contain none of the names above. A test that
  runs the real worker on a purchase opened with a buyer email and a full address asserts that no part of either
  appears anywhere in the written row.
- **Staging pre-flight registry:** one line, no buyer marks. The reap registry tests confirm it.

## "Pointers plus evidence, never truth": the guards

1. **No readers.** A folder-scanning test finds the table's name in exactly one non-test source file, the writer
   (plus the staging registry line and the migration files). Any reader added later fails that test and has to be
   reviewed.
2. **No catalog writes.** The writer issues no SQL against `catalog_*`, `external_product_seeds` or
   `merchant_purchasability`. A test asserts this on its source.
3. **Nothing gates on it.** `_known`, `_index_exclusion`, `agenpaz_eligibility` and the routes are unchanged.

## Tests (the real producer)

They use the `test_a2a_rail_checkout.py` harness: the real worker and the real client on a mock rail, on SQLite
and Postgres (a `_postgres` companion file).

- A dynamic live purchase taken to **completed** by the worker's own steps, then `run_tick` with the switch on:
  one row, `paid_total_minor` equal to the final total, `unit_minor` equal to the evidence price.
- **Refused** and **failed** by the worker's own transitions, and **expired** by the real expiry sweep inside
  `run_tick`.
- A second tick writes nothing new, and an insert that races the first leaves one row.
- With the switch **off**, no query is issued and no row is written.
- A legacy purchase (no `agenpaz_seller_id`) or a purchase with no evidence writes no row.
- A missing table or a database error: the tick's counts and the purchase are unchanged.
- The PII, no-reader and no-catalog-write tests described above.

Migration checks: a reap pre-flight registry line, both `reap_staging_preflight` tests, a PG17 dump and restore of 332
and its down file, the hand-applied count in `tests/test_repo_sql_prepare_postgres.py` (20 to 21), and every
folder-scanning test.

## Out of scope (follow-ups)

- Promoting these pointers into catalog search or offers. This needs a decision on how a pointer is served without a
  stored price.
- Reap and Shop Pay rail purchases. `agenpaz_seller_id` exists only on the A2A rail today.
