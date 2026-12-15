# Sandbox catalog copy (design step 6)

Code: `jobs/sandbox_catalog_copy.py`. Tests: `tests/test_sandbox_catalog_copy.py`,
`tests/test_sandbox_catalog_copy_streaming.py`, `tests/test_sandbox_catalog_copy_postgres.py`.

```
prod (pivota-prod)                       GCS                                sandbox (pivota-sandbox)
python -m jobs.sandbox_catalog_copy      gs://pivota-sandbox-catalog-drop/  python -m jobs.sandbox_catalog_copy
  export                          ---->    catalog/<YYYYmmddTHHMMZ>/  ---->   import
  READ ONLY snapshot, create-only          <table>.csv.gz ... _MANIFEST.json  one transaction, behind the guard
```

* Env on both jobs: `CATALOG_COPY_GCS_URI` (e.g. `gs://pivota-sandbox-catalog-drop/catalog`) and
  `DATABASE_URL` (prod's on the export, the sandbox's on the import). Nothing else.
* Export refuses unless `PIVOTA_ENV` resolves to production; import refuses unless it is `sandbox`
  and `config.sandbox_guard` passes. Exit code 2 on a refusal, 0 on success, one `DONE {...}` line.
* The export's service account needs `roles/storage.objectCreator` on the bucket only; it writes
  resumable uploads created with `ifGenerationMatch=0` and never reads back. The import's needs
  `objectViewer` (it reads each object's generation, then its bytes).
* The manifest is written last. The import takes the newest stamp that has one.
* Prices keep their values. The gateway marks sandbox answers `sandbox: true` and treats copied
  prices as fresh (decision 4).

## Tables copied (50)

Whole rows, minus the dropped columns. The export reads prod's own column list (and types) at run
time and **refuses**, before anything is uploaded:

* any column not classified in `jobs/sandbox_catalog_columns.py` (S3: fail closed). Every copied
  column is listed there with a class (key, text, url, num, flag, time, json, replaced); 790 columns
  over 50 tables, taken from both repos' DDL parsed with PostgreSQL's own parser (pivota-backend main
  and the gateway's main e62b57681, which creates 18 of the tables). A column prod has and neither
  repo declares stops the copy, naming the table and column;
* any column whose name looks like personal data or a secret (email(s), phone(s), token, secret,
  api/access/secret/private/signing key, contact, address, customer, buyer, employee, notes, comment,
  `*_by*`, user_id/user_name/user_agent, session/session_id, cookie, authorization, bearer, jwt,
  username, reviewer, actor, passport, card_number, cvv/cvc, pan, tax_id, webhook_url, raw_payload,
  headers, ...) unless the spec drops, replaces or allows it;
* a JSON-typed column that is not classified JSON, or the other way round.

**JSON columns** (113) each carry the reason they are catalog data. The export reads each table
with `COPY ... (FORMAT csv, NULL <a random token>)` and scrubs it in Python before anything is
uploaded (`scrub_csv`):

* at any depth, a key that names a person, a secret, a request or free text (`*by` / `*_by_*` such as
  reviewed_by, createdBy, signed_by_name; `*mail*`, `*address*`, `*phone*`, mobile*; token, secret,
  api_key, session/request/trace id; user, customer_*, employee_*, reviewer*, contact*, name, handle;
  notes, comments, reason, rationale; card fields, raw_payload, headers, webhook_url, ...; and any
  key longer than 256 characters, which no catalog attribute is) has a
  string value replaced by `"redacted"` (a string: the gateway serves a `product_evidence` claim
  only when `reviewed_by` is a non-empty string) and ANY other value, objects and arrays included,
  by null. A JSON column of product data keeps `name` and `handle` at the product level, in the
  items of a top-level array, and under option paths (options, variants, values, breadcrumb, ...);
  elsewhere (reviews[].name, seller.handle) they are redacted;
* email- and phone-shaped parts of every other JSON string, every JSON key and every text column
  become `[redacted]` (a brand's support address in a description, a contact under a catalog-named
  key); a JSON object with a repeated key is always rewritten from its parsed value;
* the export then checks its own output and refuses on anything left, and on an email-shaped value
  in any other column (a key or URL); the manifest's `email_like_values` is 0 by construction and
  the import refuses one that is not;
* a rewritten JSON cell keeps its numbers' own text (2.50 stays 2.50); an untouched cell keeps its
  bytes. NULL and the empty string stay distinct;
* an array of JSON or a domain over JSON is refused (review it first).

The import checks every file again before touching the database. The manifest (format 2) lists
each table's `json_columns`; the import refuses format 1 (an export from before the scrub).
`aurora_ingredient_research_kb` copies only `status = 'ready'` rows with a `query_norm` of at most 64
characters (it is built from a user's ingredient query).

| table | why | dropped / restricted |
|---|---|---|
| catalog_merchants | sellers; every search lane joins it | |
| catalog_products | products | |
| catalog_skus | variants; get_product and the Reap quote | |
| catalog_offers | price, currency, stock; get_offers and the Reap quote | |
| catalog_payment_incentives | incentives on offers | `card_network` classified (a scheme) |
| catalog_offer_incentive_links | incentive ↔ offer | |
| catalog_incentive_rules | incentive rules | |
| beauty_product_profiles, beauty_sku_ingredients, beauty_usage_guides, beauty_shades, beauty_content_assets, beauty_compatibility_rules | beauty attributes on search and PDP | `concentration_notes_json` classified |
| external_product_seeds | reviewed external listings: search, offers, Reap quote | drops `notes`, `created_by_employee_id` |
| products_cache | search and get_product | |
| product_group_members | grouping get_offers expands | |
| identity_resolution_proposals (optional) | applied identity merges | drops `decided_by` |
| catalog_row_trust | the serving verdict the gateway's catalog, seed-fastpath and canonical-PDP lanes INNER JOIN on `serving_decision='public'` (empty = the sandbox serves nothing); keys, states, timestamps only | |
| agent_pdp_view | the view search serves | |
| index_pipeline_state | index readiness | |
| x402_exchange_rates (optional) | FX reference rates | |
| product_quality_snapshot | ranking | |
| product_enrichment (optional) | ranking | drops `updated_by_employee_id`, `updated_by_email` |
| brand_claims (optional) | verified-brand status | drops `challenge_token`, `proof_ref`, `created_by_user_id` |
| merchant_purchasability (optional) | can a merchant take an agent purchase | `card_available` classified |
| tierb_cart_link_eligibility (optional) | Reap cart-link eligibility | |
| reap_agentic_eligibility (optional) | reviewed Reap merchant allowlist | |
| enrichment_cart_variant_proofs (optional) | variant price witnesses | |
| merchant_onboarding | ids, names, domains, status | **keep-list only**: `id, merchant_id, business_name, store_url, operating_mode, website, region, status, psp_connected, psp_type, mcp_connected, mcp_platform, mcp_shop_domain, created_at, updated_at, verified_at, is_test`; `contact_email` (NOT NULL) = `sandbox-merchant@example.invalid`. Never `mcp_access_token, api_key, api_key_hash, psp_sandbox_key, contact_phone, kyc_documents, rejection_reason, signup_source` |
| merchant_stores | ids, platforms, domains | **keep-list only**: `store_id, merchant_id, platform, name, domain, status, connected_at, last_sync, product_count, is_primary, created_at, query_ttl_seconds`; `realtime_enabled` forced false. Never `api_key` (the store credential), `api_endpoint`, `support_email`, writeback order ids |

### Read directly by the gateway (22, from the sandbox gateway session's list, 25 Nov)

| table | why | dropped / classified |
|---|---|---|
| content_canonical_election | canonical listing per content key | |
| catalog_source_quarantine | quarantined sources stay hidden | drops `revoked_by`; `reason` (ops free text) and `created_by` (staff, NOT NULL) = placeholders; the import fills `created_by` when an older export lacks it |
| merchant_product_overlay | approved PDP content overlays | drops `approved_by` |
| product_evidence | claims and required disclaimers | |
| pdp_identity_listing (optional) | the PDP identity graph | `matched_by_rule` classified (a rule name) |
| pdp_identity_override (optional) | identity overrides | drops `created_by` |
| product_beauty_attributes (optional) | beauty attributes | drops `audit_notes` |
| relationship_candidate_labels (optional) | the relationship graph, as the serving view returns it | only the rows and columns `product_relationship_edges` returns (approved, unexpired; no `human_review`, `reason_flags`, `source_report`, `reviewed_at`, `prefilter_reasons`, `review_priority`); JSON scrubbed |
| relgraph_reviewed_ingredient_evidence, relgraph_reviewed_seller_evidence (optional) | the relationship graph's reviewed evidence | JSON scrubbed |
| aurora_product_intel_kb, aurora_ingredient_research_kb, aurora_travel_context_kb (optional) | product KBs | |
| aurora_dupe_kb (optional) | dupe KB | drops `verified_by` |
| taxonomy_view, taxonomy_view_category, canonical_category, category_localization (optional) | category taxonomy | `replaced_by_id` classified |
| merchant_category_mapping, ops_category_override (optional) | category mapping and ops pins | drops `updated_by`; `ops_category_override.reason` = a placeholder |

Two names on the gateway's list are not copied: `product_relationship_edges` is a VIEW over
`relationship_candidate_labels` (gateway migrations 046/051; it arrives with them, and an import
cannot write a view), and `brands` is a CTE name inside one gateway query, not a table. Serving reads
`relationship_candidate_labels` only through that view (every direct reader of the table is a
relationship-graph producer or audit job, which the sandbox does not run), so the copy holds the
view's rows, by the view's own predicate at the export's snapshot, and the view's columns. Copied
labels expire in the sandbox on their own schedule: nothing there renews them.

`agent_pdp_view.refreshed_by_proposal_id` is classified (a proposal id); a DDL-wide check found it.

"Optional" = created at runtime (a backend schema guard or the gateway's own migrations); absent in
prod is recorded in the manifest instead of failing. **Present in the export but absent in the
sandbox DB fails the import**, so the gateway's migrations (`node src/db/cli.js migrate`) must run
on the sandbox DB before the first import.

## Not copied (read on the serving path, excluded on purpose)

orders and order_events (buyers; search personalisation falls back to empty), agents and
agent_identity_issuers (step 7 syncs test identities), buyer_identity_links, shop_users,
reap_agentic_buyer_refs (buyers), reap_agentic_purchases, agent_purchase_ledger, a2a_rail_ledger
(ledgers), agent_purchase_consents (consents), commerce_attribution_edges and conversion_click_claims
(buyer-linked), merchant_psps (PSP secret keys), merchant_tasks (internal ops), creator_picks
(creators are real people), product_reviews, media_assets, commissions.

Read by the gateway but not copied: pdp_identity_review_queue (free-text reviewer notes),
reco_label_suggestions (session ids), creator_category_override (keyed by creator), external_seed_corrections
(ops ledger), external_offers_cache (a cache of live store reads), external_offer_snapshots (ops
inspector only), products_cache_embeddings and its fallback (pgvector, size; vector lane is a
follow-up), every aurora_* consumer table and the services/bookings tables (people). The gateway's
runtime tables (commerce_kv, gateway_caller_limit_*, external_seed_image_cache_jobs,
relationship_graph_anchor_attempts) start empty and are never copied; they must exist.

## Import semantics

The sandbox's catalog tables are a **mirror**: rows prod no longer has are deleted (children
first), the rest upserted (parents first), serial/identity sequences bumped past the copied ids,
and each table's row count must equal the manifest's or the whole import rolls back. A sandbox row
in a table that references a copied one (for example a test order on a merchant) survives while
prod keeps that merchant; if prod removes the merchant, the FK's own `ON DELETE` rule applies.

The importer does not trust the export: it re-checks the manifest against the same column rules,
verifies sha256, gzip framing, row count and the scrub per file in one streamed read before touching
the database, and re-applies the placeholder and `realtime_enabled=false` itself. The load then
streams the same object generation into COPY and checks its sha256 again at the end; a mismatch
raises inside the COPY and rolls the import back.

## Refresh checks

The two reviewed evidence tables, `relgraph_reviewed_ingredient_evidence` and
`relgraph_reviewed_seller_evidence`, are append-only. Each requires the complete
column set and an `evidence_id` primary key. The importer inserts new IDs only.
It compares **all** staged values, including nulls, with the resulting table.
Changes, omissions and duplicate IDs fail the import and leave existing evidence intact.

Before a full copy, inventory dependent foreign keys on mutable catalog tables.
In particular, a removed merchant can still cascade to sandbox data. Check the source
observation times as well as the export time. Merchant eligibility and variant proof
expire independently. A successful search or an HTTP 200 does not prove checkout works.

### Refresh checkout examples without replacing the catalog

Use a recent, complete scrubbed export from the existing catalog drop. On the sandbox
import job with the new image, pass the same UTC folder stamp for both commands.
The first reads the staged examples and the sandbox in read-only mode. Check
`would_change` and confirm the intended seed IDs before applying.

```bash
python -m jobs.sandbox_catalog_proofs --stamp "$STAMP" --seed-id "$SEED"
python -m jobs.sandbox_catalog_proofs --stamp "$STAMP" --seed-id "$SEED" --apply
```

Repeat `--seed-id` for up to 20 active US examples with named variants. The importer
checks the manifest, pinned file generation, digest, row count and scrub. It copies
only a matching named proof and buyer-selected proof observed together in the past
48 hours. Variant identity, URL, title, currency, price, stock and other proof fields
must all agree with the sandbox record. A missing or changed match aborts the batch.
Use the full review process for changed products or expired merchant eligibility.
A second dry run against the same source should report zero changes.

After refresh, use a sandbox key to look up a currently offered variant and confirm
price and stock. Use a registered sandbox buyer to run `start_purchase`. Inspect
`result.isError` and the tool result, complete the hosted test flow, poll `get_order`
as instructed and verify both `completed` and the portal's `test_purchase_completed`.
Keep store egress off and do not renew evidence by changing timestamps.

## Prod load and memory (S5)

Nothing holds a table in memory, on either side. COPY's output is cut into whole CSV records
(`RecordSplitter`), scrubbed and checked, gzipped and sent as a GCS resumable upload in 8 MiB
pieces. The import reads 1 MiB at a time and inflates at most 1 MiB per step, so a small file that
inflates hugely is still processed in bounded pieces. One record is the largest unit either side
holds; a record over 256 MiB (`MAX_RECORD_BYTES`) is refused.

On prod the export runs in one `REPEATABLE READ, READ ONLY` transaction with these `SET LOCAL`
limits, which end with it:

| Setting | Default | Why |
|---|---|---|
| `statement_timeout` | 20min (prod run: 30min, from `CATALOG_EXPORT_STATEMENT_TIMEOUT`) | bounds each chunk's COPY (and its count); a table under 128 MiB is one chunk |
| `lock_timeout` | 5s | never queue behind a migration's `ACCESS EXCLUSIVE` request, which would stall every query queued behind it |
| `idle_in_transaction_session_timeout` | 2min | a stalled job gives its snapshot back |
| `client_connection_check_interval` (PG 14+) | 5s | a terminated session stops even inside a scan that sends nothing |
| `application_name` | `sandbox_catalog_export` | visible in `pg_stat_activity` |

**Chunks.** A plain table bigger than `EXPORT_CHUNK_BYTES` (128 MiB of heap plus TOAST on disk) is read
in ctid ranges of about that size: each range is its own `COPY (SELECT ... WHERE ctid >= '(a,0)' AND
ctid < '(b,0)')` and its own `count(*)` over the same range, in the same transaction, so every chunk
reads the same snapshot. The ranges cover the table from page 0, and the last one has no end. A row
version the snapshot sees cannot be moved or removed by vacuum while the snapshot is held, so each
such row is read exactly once. A spec's `where` is put in parentheses and ANDed with the range. The
chunks of a table still land in one file, so the manifest and the import do not change. This needs
PostgreSQL 14+ (TID Range Scan); on an older server, and for a partitioned parent, each table stays
one statement. Chunking bounds each statement, not the whole run: the deadline below still bounds
the total.

**Progress.** The export writes a line to stderr (`sandbox_catalog_copy export: ...`) when the
preflight passes, as each table starts (with its chunk count) and ends (rows, gzip bytes, seconds),
as each chunk of a chunked table ends, and when the manifest is written. The lines hold table names,
counts, sizes and seconds, never a value, so a refusal's last line names the table it was reading.

A client-side deadline (45 min by default, at most 2 h; `CATALOG_EXPORT_DEADLINE_SECONDS` sets it, and the prod run script sets
75 min with a 90 min Cloud Run task timeout, from the 11-27 sizing) **terminates** the connection, which ends the session,
its transaction and its snapshot on the server at once. The deadline bounds the source, not the
job: a block already being scrubbed in its worker thread runs to its end (one COPY chunk's records,
at most one 256 MiB record), is dropped unwritten, and then the job refuses. A limit reached on the server is a refusal
naming it. Either way nothing is written: every file is an unfinished upload until the last table
has passed, and only then are the uploads committed and the manifest written. A failure during
that commit (an upload refused at its final piece, say) can leave some of the stamp's files in
place without a manifest. The import only reads a stamp that has a manifest, so it never imports
them; delete them by hand.

What the run line should still weigh:

* The snapshot holds `ACCESS SHARE` on every table it has read until it commits. A migration that
  needs `ACCESS EXCLUSIVE` on one of them waits until the export ends (up to the deadline), and
  queries queued behind that migration wait too. Run the export outside a deploy window.
* A long snapshot holds back vacuum's horizon for its duration.
* `DATABASE_URL` can name a read replica instead of the primary; nothing in the code changes. On a
  hot standby a long query can be cancelled by a recovery conflict (`max_standby_streaming_delay`),
  which shows up as a refusal or an error and writes nothing; rerun it.
* A refusal inside a table (a scrub finding) lets that table's COPY run to its end with the rest of
  its output dropped unread. asyncpg 0.31 stalls a connection whose COPY sink raises mid-stream, so
  the sink keeps the refusal and the export raises it after the COPY. `statement_timeout` and the
  deadline bound that COPY.

## Prod run: the catalog-only role (infra Q3)

The export never runs on the app's `DATABASE_URL`. It reads prod as `sandbox_catalog_export`: CONNECT,
USAGE on `public`, a read-only default, and SELECT on the catalog tables that exist, granted only for the
run. The export itself refuses a catalog table it cannot read whole (no table-level SELECT, row-level
security, or not a plain table), so a missing or partial grant is a refusal, never a short copy.

Which database: RUNBOOK 10a-role's rule. No step takes the name from a file; the controller gives it when the
step is armed, and each compares it with what the server says, and with tables of the live database owned by the app's login.
"Reads nothing outside the list" is about that database only, while PUBLIC has CONNECT on the instance's others:
what the checks show for the WHOLE instance is the grants made to the role by name (`pg_shdepend`).

Once, by the owner in an admin psql (in SQL, not `gcloud sql users create`, which would make it a member
of `cloudsqlsuperuser`):
```bash
psql -X -v role=sandbox_catalog_export -v expect=<database:owner, given when armed> -f infra/gcp/sandbox/sql/create_prod_role.sql
```
and the secret, with no version and no binding:
`gcloud secrets create CATALOG_EXPORT_DATABASE_URL --project pivota-prod --replication-policy=automatic`.

Per run, in order, each a gated step through the PR controller:

| Step | Who | What |
|---|---|---|
| R3 | a one-off as the catalog tables' OWNER (the app's `DATABASE_URL`), with `EXPECT_DATABASE` | `python -m jobs.sandbox_catalog_export_role grant`: one transaction that checks that it is in the expected, live database and that the role holds no grant in any other, that the role reads nothing yet (the last R6 finished), that no catalog table is readable by PUBLIC, and that this connection owns every catalog table; then grants SELECT on each, then runs checks 1 to 10 (no membership or dangerous attribute, no write or create, no other role setting, owns nothing, no large object, reads nothing outside the list, every catalog entry a plain table it can read, no row-level security) and check 11 (over the whole instance, the role holds CONNECT here, USAGE on one schema here, the catalog tables, and nothing else). Any failure rolls the grants back: exit 3. |
| R4 | the owner, psql | `\password sandbox_catalog_export`, `ALTER ROLE ... LOGIN`, then `read -rs DSN && printf %s "$DSN" \| gcloud secrets versions add CATALOG_EXPORT_DATABASE_URL --project pivota-prod --data-file=-`; note the version NUMBER |
| R5 | operator | `APPLY=1 infra/gcp/sandbox/catalog_export_prod.sh <backend image by digest> <version number> <database:owner>`: grants `sa-sandbox-export` the secret, deploys and executes `python -m jobs.sandbox_catalog_copy export` with `DATABASE_URL=CATALOG_EXPORT_DATABASE_URL:<number>`, and, from an EXIT trap on every path, removes the grant first, then cancels the job's executions (`--async`) if the run failed or was interrupted, then deletes the job; a dry run reads nothing on prod, not even the executions listing; a second ^C or TERM during that cleanup is ignored |
| R6, always | the owner, psql; then a one-off as the owner | `ALTER ROLE sandbox_catalog_export NOLOGIN PASSWORD NULL;` and `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'sandbox_catalog_export';` (needs `pg_signal_backend`), then `python -m jobs.sandbox_catalog_export_role revoke` (with `EXPECT_DATABASE`): REVOKE on each catalog table by name (by the same owner, or it does nothing), committed, then a hard re-read (nothing readable, no session, LOGIN off, and no grant left in any database but CONNECT and USAGE here; else exit 3 and the next run is blocked); then `gcloud secrets versions disable <number> --secret CATALOG_EXPORT_DATABASE_URL --project pivota-prod` |

Checks 4 (SECURITY DEFINER functions it can execute), 5b (database-wide settings) and 8d are printed for a
person to read. 8d lists the two views of the extension `pg_stat_statements`: its own script makes them readable by
PUBLIC, so every role reads them, and "reads nothing" leaves out exactly those two, while the role reads them through
PUBLIC alone (no privilege or ownership of its own or of a role it is a member of). They show statistics; another
role's query text is hidden from a role outside `pg_read_all_stats`, which check 1 refuses. Check 2 names MAINTAIN, which PostgreSQL 17 added, and `grant` refuses an older server; checks 7 and
8b read each large object's owner and ACL, so they run on any version.
Tests: `tests/test_sandbox_catalog_export_role_postgres.py` (each refusal on a real PostgreSQL) and the
catalog-export section of `tests/test_sandbox_infra.py` (the script, against a fake gcloud).

## Known limits

* The scrub knows people by key names and by email/phone shapes. A person's name under a
  catalog-named key (free text that is neither) is not caught; the key list is broad for that reason.
* A first prod export may refuse on a column the classification does not list (prod drift), on a
  risky name, or on a person key holding an object; that is the rule working. Classify, drop or
  scrub it in its own reviewed change.
* Phones are recognised only with context: an international number written with "+", or a number
  right after a phone word (tel, phone, call, mobile, fax, whatsapp, contact, and the Korean, Japanese
  and Chinese words). A bare digit group (a SKU, GTIN, year, size or price) is never redacted, so a
  phone written that way in free text is not caught. Emails exclude image names such as `hero@2x.png`.
* No markets filter yet (decision 5 is open): the copy carries every market.
