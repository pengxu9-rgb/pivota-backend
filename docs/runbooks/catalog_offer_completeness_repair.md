# Catalog offer completeness repairs

Use stored, exact variant evidence. These tools do not fetch merchants, stamp a
price/cart proof, enable checkout, lift a withdrawal, or promote readiness.

## Targets and review

All commands default to staging and dry-run. The target database is named by the
job env, never on the command line or in this repo (it is public):
`EXPECTED_DB_PRIVATE_HOST` (the Cloud SQL private IP, in normalized text) and
`EXPECTED_DB_NAME`. Either unset or malformed refuses; the `DATABASE_URL` host and
database must equal them, and so must the server's own `inet_server_addr()` and
`current_database()` once connected. Production also requires explicit
`--environment production` and `PIVOTA_ENV=production`; its target is
`<prod-sql-private-ip>` / `<prod-db-name>`, staging's is `<staging-sql-private-ip>` /
`pivota` (values: infra/gcp/README.md, Private addresses). DSN target overrides and
server identity mismatches are refused.

Run each command as a one-off job that mounts the target by secret NAME, so no value
is typed or logged (the `EXPECTED_DB_PRIVATE_HOST` / `EXPECTED_DB_NAME` secrets exist
in each project; see infra/gcp/README.md):

```sh
ENV_VARS=PIVOTA_ENV=production,DB_STATEMENT_TIMEOUT_SECONDS=30,DB_COMMAND_TIMEOUT_SECONDS=600 \
SECRETS=DATABASE_URL=DATABASE_URL:latest,EXPECTED_DB_PRIVATE_HOST=EXPECTED_DB_PRIVATE_HOST:latest,EXPECTED_DB_NAME=EXPECTED_DB_NAME:latest \
  scripts/ops/run_oneoff_job.sh scripts/repair_missing_variant_offers.py --environment production --manifest
```

Run the desired command without `--apply`, review its complete manifest, and
record `plan_sha256`. Apply only after independent adversarial review and green
CI for the deployed code. A changed plan aborts before data changes; missing-offer
plans additionally revalidate each product under locks in one batch transaction.

```sh
python -m scripts.repair_missing_variant_offers --environment production --manifest
python -m scripts.repair_catalog_variant_prices --environment production
python -m scripts.repair_invalid_catalog_offer_links --environment production
```

Apply requires the reviewed hash and the tool's explicit contract:

```sh
python -m scripts.repair_missing_variant_offers --environment production --apply \
  --expect-contract missing-mirror-variant-offers-v1 --expect-plan-sha256 REVIEWED_SHA256
python -m scripts.repair_catalog_variant_prices --environment production --apply \
  --expect-contract repair-native-variant-money-v1 --expect-plan-sha256 REVIEWED_SHA256
python -m scripts.repair_invalid_catalog_offer_links --environment production --apply \
  --expect-contract withdraw-invalid-catalog-links-v1 --expect-plan-sha256 REVIEWED_SHA256
```

## Evidence and ownership

Missing mirror offers use their own variant amount, exact active seed attachment,
listing, seller and market. A deterministic canonical mirror offer remains a
valid listing template when its SKU was renamed; arbitrary sibling offers are
not templates. Existing and withdrawn offers are preserved.

Money repairs require exactly one active owned offer and either a consistent
current numeric variant ID or a unique bridge from the legacy numeric ID through
its stored SKU code to the current native variant. Conflicting numeric or string
aliases, duplicate codes, aggregate `offer_1` IDs, contradictory domains and
currency/market disagreement are refused. Never substitute the product amount.
SKU currency, money payload aliases, offer amounts and conservative stock state
change atomically. Existing market and readiness stay unchanged. Explicit
unavailability wins; this tool never upgrades stock. The price-age trigger must
be installed and enabled: a changed amount clears its old `price_checked_at`
instead of claiming a new read. Repairs retain their evidence fingerprint and
previous monetary values in payload provenance and writer audit records.

Generic link integrity is product/SKU identity and both suppression columns.
Offer sellers may legitimately differ from the product's anchor seller. Invalid
links are withdrawn with provenance; no seller deduplication or parent revival.

The former domain-based currency relabel tool is now an audit only. `--apply`
refuses before database or storefront access; its legacy SQL helper cannot write.
A store's base currency alone does not prove a captured amount's denomination.

## Verification and limits

Recount physical links, missing variants and positive offers in SKU currency;
check repaired payload aliases, explicit unavailable variants, price age and
unchanged withdrawals. Preserve the intentional `same_key_other_listing` and
`demo_retired_2026_07` withdrawals. Clean up temporary repair jobs after inspection.

Unverified source identities and contradictory captures remain unresolved rather
than inventing prices or routing. Repaired money is protected from legacy
canonical/promoter replays. A future native variant refresh must explicitly
supersede the reviewed evidence; this repair scan intentionally excludes already
healthy rows. Shared writer pre-read guards validate static physical links; the
repair transactions and canonical SQL add their own atomic checks, and this is
not a general concurrency guarantee for every catalog writer.

### Refresh protection after a reviewed repair

The attached-listing projection refuses offers carrying `price_repair`, including a marker added
between planning and the UPDATE. A generic product-page read or employee listing-price edit does
not supersede reviewed native-variant money. Supersession still requires a dedicated verified
native-variant receipt and a reviewed atomic SKU/offer update; this guard does not implement it.

For unprotected listing offers, projection refuses contradictory explicit listing URLs or seed
IDs, duplicate/conflicting variant identities, contradictory price/currency aliases, nonfinite
or unrepresentable prices, and a conflicting SKU currency. Numeric Shopify IDs and their GID
aliases are equivalent. The UPDATE compares the complete offer/SKU/product snapshots read during
planning; a change visible before the statement causes a counted `changed_since_read` refusal.
This is a compare-before-write guard, not a general serializable transaction guarantee.

The seed refresh also refuses single-variant fallback money/stock when explicit native IDs name
a different sibling, and refuses fallback money in a contradictory currency. Localized or
unparseable stored price text still counts as carried money: reading only stock cannot make that
price fresh. These changes neither perform additional merchant reads nor stamp stored repairs
as newly checked. Existing crawl gates and checkout admission controls remain applicable.
