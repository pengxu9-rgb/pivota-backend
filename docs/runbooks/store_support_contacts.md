# Store support contacts

How a buyer reaches the store that sold them an order. `jobs/store_support_contact_refresh.py` reads each store's own
public contact pages and saves what an agent may give out; the agent's read of one completed order then carries it as
`store_support`. The rules are in the docstrings of that job, `db/store_support_contacts.py` and
`services/payment_orchestration/store_support.py`.

Everything is off. Each step below needs its own go, in this order:

| Step | What | Undo |
|---|---|---|
| 1 | Apply migration 343 by hand | its down file (refuses while a row exists) |
| 2 | One saving run | delete the rows |
| 3 | **Open about ten saved pages by hand** (below) | withhold a wrong one |
| 4 | Deploy the first gateway version that knows `AGENT_STORE_SUPPORT_CONTACT_ENABLED`, with that switch still off | see below |
| 5 | `STORE_SUPPORT_CONTACT_READ_ENABLED=on` on this service | unset it: the answer is what it was |
| 6 | `AGENT_STORE_SUPPORT_CONTACT_ENABLED=1` on the gateway, which gives the contact to agents | unset it |
| 7 | Say in the developer portal that agents get this contact | take the text out first |
| 8 | The run after purchases (below), any time after step 3 | pause its trigger |

The sandbox follows the same order, with its own database and switches.

**Never step 5 before step 4 is live.** An older gateway hands this service's raw `store_support` straight to agents, without
its own checks and without its switch. For the same reason, going back is in the other order: **turn
`STORE_SUPPORT_CONTACT_READ_ENABLED` off here before the gateway goes back to a version that does not know its own switch**, an emergency
rollback included.

## Apply the migration

```
scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/343_store_support_contacts.sql.disabled
scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py db/migrations/343_store_support_contacts.sql.disabled --apply
```

The first is a dry run. It adds one table and touches no other.

## A saving run

Create it as the Cloud Run Job that [the check](store_support_contact_check.md) describes (subnet, shared pacer, database,
signing, 2400 s, no retries), with `STORE_SUPPORT_CONTACT_SAVE_ENABLED=on` instead of the check's own switch. Read that
page's "Before a run" too: a run shares the crawl address with every crawl job, so check the live triggers for a free
start.

```
python -m jobs.store_support_contact_refresh --domains shop-a.example,shop-b.example
python -m jobs.store_support_contact_refresh
```

The first reads only the named stores, due or not: start there. The second reads the stores that are due, at most 300:
those with a completed order first, then the merchant directory. A store is due again 90 days after a whole read, and one
day after one it refused. A contact is served for 365 days after it was last seen. Stores seldom change this address, so
the whole directory is not read again on a schedule: the run after purchases keeps the contacts buyers need.

`SUPSAVE_SUM` has the totals. `left` above 0 means another run is needed. Exit 3 means the run ended early or a write
failed. On `ip_throttled`, do not run it again the same day. The log names stores, so keep it out of this repository.

The job drops an address whose domain cannot receive mail (it does not exist, names no mail server, or says it takes no
mail) and keeps the store's contact page. `no_mail` counts those stores. `mail_unknown` counts the stores whose address was
kept although the lookup failed: a few are normal, but if it is close to `with_email`, the lookup does not work from the
job, and nothing was checked. A contact saved before the job did this is only corrected when its store is read again.

## The run after purchases

```
infra/gcp/setup_store_support_contact_job.sh prod <40-hex sha>            # makes the job, its trigger paused
infra/gcp/setup_store_support_contact_job.sh prod <40-hex sha> --enable   # starts it; without --enable again, stops it
```

Every ten minutes it asks the database which stores had an order completed in the last 7 days and are due by the rule
above, and reads only those (`--after-orders`). With nothing bought, no store is contacted. A store that refuses is tried once
a day for those 7 days. So a store outside the directory has its contact about ten minutes after its first order, and the agent
gets it the next time it reads that order: nothing is pushed.

## Look before any agent sees a contact

Ten saved contacts, spread over the list and the same ones every time:

```sql
SELECT concat_ws(' | ', store_host, email, email_page, page_url)
  FROM store_support_contacts
 WHERE email IS NOT NULL AND withheld_at IS NULL
 ORDER BY md5(store_host) LIMIT 10;
```

Open each page in your own browser: `email_page` names it (`PAGES` in `jobs/store_support_contact_check.py`). The address must
be the one the store gives its customers, and `page_url` must open a page a buyer can use. Do the same for a few rows
with a `page_url` and no email.

A store that moved to another domain keeps its own `page_url`, which forwards the buyer. Open a few of those, and check
that both sites are the same business: the job compares only the name in the two domains.

A store whose help site always refuses us is never read whole: it is tried again a day later while it has a new order, and
an address it changes elsewhere replaces the old one only after 90 days.

Then look at **every** address that is kept only because the store publishes it (another domain, a free mailbox, or a mailbox
name that says neither support nor general), or at the first thirty if there are more:

```sql
SELECT concat_ws(' | ', store_host, email, email_domain, email_role, email_page)
  FROM store_support_contacts
 WHERE withheld_at IS NULL AND (email_domain IN ('free', 'unsure') OR email_role = 'other')
 ORDER BY md5(store_host) LIMIT 30;
```

An address of a company that only serves the store (payment, delivery, reviews) is wrong: withhold it, and add the
company to `_OTHER_COMPANIES` in `jobs/store_support_contact_check.py`.

## Withhold a wrong contact

```sql
UPDATE store_support_contacts SET withheld_at = now() WHERE store_host = 'shop.example';
```

Nothing is given out for that store from then on, and no run clears the mark. Setting it back to `NULL` ends it.

## What an agent gets

On `GET /agent/v2/commerce/purchases/{id}`, for a completed order with no hold and no step left to the buyer:

```json
{"store_support": {"email": "help@shop.example", "page_url": "https://shop.example/policies/contact-information",
                   "source": "store_page", "checked_at": "2026-01-31T09:00:00Z"}}
```

`email` or `page_url` may be missing, never both. **No `store_support` key means there is nothing to give**: send the buyer
to the store's order page and its confirmation email. The purchase list, recent orders, purchase events and the AgenPaz page
never carry it.

## Limits

- A contact drawn by a script (a chat widget) is not seen, and a store outside Shopify seldom has a page this job knows.
- A "not found" page that answers 200 and shows a phone link in its footer counts as a contact page.
- The address is the store's own word. Nobody has written to it.
- A store that connected to Pivota may have typed a support address there. It is not used yet: how each kind of
  connection proves that the store is theirs has to be settled first.
