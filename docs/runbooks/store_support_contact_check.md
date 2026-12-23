# Store support contact check

`jobs/store_support_contact_check.py` answers one question: of the stores we can buy from, how many publish a
customer service contact a buyer could use after an order, and on which page? It is a one-off measure. It has no
schedule, stores nothing, and prints no address. The module docstring has the rules, the outcomes and the limits.

## Before a run

A run reads third-party stores from the crawl address every crawl job shares, so it needs its own go.

**When.** Start it at :28 past the hour, not between 01:00 and 05:00 UTC, with the default budget (2200 s). That ends
before the next purchasability sweep (:07) and stays clear of the daily crawls, whose windows are listed in
`infra/gcp/setup_merchant_purchasability_sweep_job.sh`. The store-audit probes (every 5 minutes) and the
retailer-ingest drain (every 10) cannot be avoided: they are why every request here takes a slot of the shared budget.
Check the live triggers first; that file is what was planned, not what is running.

The job refuses to read anything unless the switch, the pacer, robots.txt and the database are there. Create it as a
Cloud Run Job, never on a laptop:

| Setting | Value |
|---|---|
| Subnet | `pivota-crawl`, all traffic through the VPC. **The job cannot check this itself.** |
| `STORE_SUPPORT_CONTACT_CHECK_ENABLED` | `on` |
| `CRAWL_SHOPIFY_EDGE_PACER_ENABLED`, `CRAWL_SHOPIFY_EDGE_LEASE` | `true`, `2` |
| `CRAWL_SHOPIFY_EDGE_RPS` | **leave unset**: every job on the address must use the same rate |
| `CRAWL_ROBOTS_ENABLED` | leave unset |
| `DATABASE_URL` | the environment's own: the shared crawl budget lives there, as does the directory |
| `CRAWL_WEB_BOT_AUTH_ENABLED`, `WEB_BOT_AUTH_PRIVATE_KEY` | `true` and the secret, as on the Reap proof jobs: unsigned requests get Shopify's strictest limits (`crawl_identity.md`) |
| Task timeout, retries | 2400 s, no retries |

The only database write is the shared crawl budget's own row (`db/crawl_egress_pacer.py`), which every crawl job
updates. The directory is read with two SELECTs.

## The run

Start with a few stores you can check by eye, then the sample:

```
python -m jobs.store_support_contact_check --domains shop-a.example,shop-b.example
python -m jobs.store_support_contact_check --from-directory --sample 250
```

`--sample` picks the same stores every time. At one request every 1.5 seconds, 250 stores at about five requests each
take around 31 minutes. Whatever is left when the budget ends is reported as `not_asked`.

## Reading the answer

**Give the share of stores with a usable email as a range:** `email / asked` is what the run proves, and
`(email + unread) / asked` is the most it could be. A store that refused us is `unread`, which is not evidence that it
has no contact. `email / answered` is an estimate between the two, and it leans high: a store without an address is
asked more pages, so it gets more chances to refuse.

Within `email`, `email_role` says how firm it is. `support` and `general` (info@) are firm. `other` is a mailbox name
the job does not know, a person or a department: look at those before counting them.

| Outcome | What it is good for |
|---|---|
| `email` | the store's own contact can be shown on a completed order |
| `email_unsure` | a person has to look: an address on a domain we cannot tie to the store |
| `form`, `moved`, `hidden_email` | a link to the store's page can be shown, not an address |
| `nothing`, `closed`, `no_page`, `phone` | only the order page link, or a phone number |

- `has_followed` counts stores read where they had moved to: another domain of the same brand name, or a help page. In
  `unread_why`, `other_domain` is a store that sends its visitors to a domain of ANOTHER name; those are never followed.
- `disagree` counts stores whose two policy pages share no address. Open a few before trusting either page.
- Open ten `email` rows by hand (`d` plus the page named in `email.page`) and confirm the address is for customers.
- Exit 3, or a `stopped` that is not null, means the totals are partial. On `ip_throttled`, do not run it again the
  same day: the crawl address was being refused, and the scheduled crawl jobs need it.
