# Order mail lab

Run from the backend root with Python 3.11. The demonstrations use the standard library. The test suite uses the repository test environment.

## P0-B · Receive, forward and reply

```sh
python -m scripts.order_mail.demo
python -m pytest -q tests/test_order_mail_relay.py
```

The demo allocates one synthetic guest order address. A temporary delivery failure precedes a successful retry and a buyer reply to the configured support mailbox. Expect two delivered messages in three attempts. Inspect the MIME wrappers in a test through `Relay.outbox(binding)`. Diagnostics contain counts only.

This is an offline, single-writer simulator. It has no sockets, provider callbacks, credentials, database, real recipient domains, registration in the app or checkout paths. All state including the recovery outbox disappears on restart. Use invented data only.

* A trusted fixture supplies the exact buyer, client, purchase and merchant binding, verified destination, routing consent, screening result and authenticated sender. The simulator does not perform provider authentication. Untrusted input must never be allowed to supply these facts.
* Only one recipient is supported. Matching From and To headers are additional checks. The simulated adapter supplies normalized headers without Return-Path. Queue the original bytes as an attachment in a fresh wrapper. A reply requires a delivered thread and the authenticated buyer. Only simple ASCII text replies are supported. Rebuild routing headers and pin support independently of Reply-To. Buyers can still disclose information in their own reply text.
* Delivery attempts use the same queued bytes. A temporary rejection permits up to three total attempts. A bounce, exhaustion or unknown outcome moves the job to recovery. Never replay successful or uncertain sends. Receipt replay keys are scoped to the envelope recipient. Conflicting bytes are refused.
* Stop new allocations separately from retiring a route. Retiring a route moves outstanding deliveries to recovery. Disabling extraction clears its pending items and leaves delivery active. Payment state and checkout contact retention are outside this lab.

Before a live pilot, test authenticated provider callbacks, spam and malware screening, durable encrypted queues, concurrency, quotas, private recovery, abuse protection, actual mail deliverability, buyer consent and deletion. Verify merchant lookup, returns and replies with the checkout partner. Do not wire the simulator to production.

## P0-C · Extract private order and parcel candidates

```sh
python -m scripts.order_mail.replay
python -m pytest -q tests/test_order_mail_relay.py tests/test_order_mail_candidates.py
```

The replay models the timing of a Judydoll-style purchase using entirely invented messages. A checkout confirmation arrives first, then a package label, a numbered merchant receipt and a separate dispatch. Each run should report three true checks and two packages. No actual merchant templates, order numbers, addresses or private links are used.

Only opted-in merchant messages queued by the relay reach the consumer. A case belongs to one immutable binding. The simulator assumes one case per binding and one relay instance throughout the test. Read snapshots locally, never from an API. The caller independently models whether payment has been resolved. A hold yields a buffered snapshot. Disagreement between merchant numbers or between order links suppresses the snapshot for review. Preserve each parcel observation independently. A label alone makes no claim about pickup. Nothing here can publish a shipment, authorize a payment, change a checkout reference or claim delivery of the whole order.

The parser deliberately recognizes just two fixture subjects from one synthetic sender. It accepts bounded plain text and a narrow HTML grammar, checks alternative parts for agreement and excludes attachments and reply history. Unknown templates are ignored. Unhandled parse errors leave the input pending for private retry while delivery can proceed. Exact host and path patterns for the two .invalid domains exclude redirects, credentials, query strings and ambiguous links. No fetches, external models or active rendering.

Real merchant adapters need representative authorized samples, reviewed sender and URL policies, secure retention, conflict handling, durable provenance and a verified order binding. A single shipment notice does not establish a complete manifest. Live ingestion and customer-facing status changes remain outside this lab.
