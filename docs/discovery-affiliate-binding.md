# Affiliate discovery provenance

An imported listing can be used for a referral only after a separate distribution decision at read time. The feed writer stores evidence of origin. It cannot approve a program or enroll a client.

## Feed contract

The approved adapter configuration in `options.feed` may supply `program_id` and `advertiser_id` together with its existing `network` value. Use the exact registry identifiers, including leading zeros. Never read those identifiers from an inbound CSV or product title. Either both are omitted or both pass validation. The feed URL stays in the existing secret reference.

For example, a validated offer from a US import can carry the following synthetic object in the existing JSON payload.

```json
{
  "affiliate_binding": {
    "program_id": "afp_000000000000000000000000",
    "network": "example",
    "advertiser_id": "007",
    "market": "US"
  }
}
```

The writer includes the normalized import market. No schema change, automatic reclassification or backfill is required. Rows with only a historic network stamp lack this evidence. Re-ingest through an authorized adapter after verifying the program. Old or different advertiser bindings cannot qualify by matching a merchant URL alone.

## Read contract and rollback

The gateway must check the current authenticated agent's explicit program, network, advertiser, domain and market entitlement, live registry, merchant and offer state, provenance, source availability, product identity and seller exclusions. Only canonical seller links may be shown by this source. Do not infer a Shopify variant, commission, stock, payable price or payment permission. No referral action or purchase is performed during discovery.

Withdraw the program or remove its gateway grant first. Do not rely on deleting a feed file or stopping future imports to revoke a previously authorized row. Disable affiliate reads before rolling back a writer. Check one allowed listing and one withdrawal in a disposable database, then verify the real program's distribution rights with its owner before any live enrollment. A fixture is insufficient evidence of an active partnership.
