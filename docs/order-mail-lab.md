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
