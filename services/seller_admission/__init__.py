"""ADR-033 seller admission: the keys an admission record is stored under, and a person's exclusion.

  brand_key.seller_brand_key           the brand key (S1; Amendment 3 item 7: NFKC, then lower case)
  domain.seller_registrable_domain     the seller key: the storefront's registrable domain (S1)
  domain.is_international_domain       a domain whose key form is not chosen yet (Amendment 3 item 8)
  constants.BACKMARK_CAP_ROWS          the row count above which marking stops for review (Amendment 3 item 2)
  exclusions                           the dry run, the write and the lift behind routes/admin_seller_exclusions

Each key function has a database copy of the same name in migration 303. The two are held together by
tests/fixtures/seller_admission_key_cases_v1.json, which the SQLite suite runs through the Python copy and
the Postgres dialect gate through the SQL copy. Nothing here changes what is served.
"""
