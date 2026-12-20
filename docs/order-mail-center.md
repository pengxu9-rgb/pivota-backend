# Private order messages · offline review

**Do not activate.** The owner has withheld approval for any live use. This router is intentionally **unmounted**. No current startup path registers it. Setting a variable alone cannot expose it. No inbox, service, DNS record, worker, payment or user setting is changed by the page. Keep mail intake, enrollment, checkout substitution, delivery and this page disabled. Any future activation requires explicit owner approval after the privacy review and a separate reviewed change through the normal deployment process.

## Human access

The isolated test app mounts a server-rendered page at /accounts/order-messages. The test harness supplies ORDER_MAIL_CENTER_ENABLED and ORDER_MAIL_CENTER_PILOT only to its own process. The pilot binding pins the exact HTTPS host, customer account ID, app and agent owner hash. A recent customer OTP session (five minutes), a current non-guest shop account, an identity link established before the purchase, both matching ledgers, completed checkout, unchanged verified destination and a valid encrypted route must all agree. A buyer known only to an agent has no access. Do not create or link buyer identities by matching email.

The page never accepts an order ID, email or agent-provided identity. Signed-in reads and changes use same-origin forms and five-minute encrypted tickets bound to the exact session, action and order. It has no API schema entry. Every ticket is checked against live ownership. Access to an individual order, private fields, address reveal and withdrawal require successful private audit writes. The list is limited to the latest 50 marked purchases and each order to its latest 50 notices. Use pilot support for older records.

## What is shown

The inbox contains the merchant and purchase time. The order page lists receipt times. The strict preview supports only narrowly recognized plain-text receipt and shipment fields. It does not establish payment, delivery, order ownership or verified tracking. Unknown messages, MIME alternatives, attachments, raw HTML and quoted content stay hidden. The sender's words never go to an agent. The optional store link comes only from a stored HTTPS merchant order path on the exact domain. There is no outbound fetch. The alias is available only through an intentional separate action. The confirmation page is unchanged.

Stopping notices closes the route and removes buyer access, including new replies. It cannot recall a send already in progress or change the merchant's contact. A separate option records a deletion request in the private buyer audit log for manual review. This is not automatic deletion. Do not launch without a monitored request queue, access revocation and deletion procedures covering provider copies, quarantine and backups. Never copy originals, tickets or URLs to support logs.

## Review before any decision to launch

- Test tenant isolation and account recovery using independent controlled accounts. Ensure the destination is still controlled by the verified owner. Require a new decision after an ownership change.
- Independently verify mail provider policy, sender identity, forwarding behavior, deliverability, support replies, complaints, returns, checkout contact readback and handling of missing messages.
- Verify private recovery for unsupported content, deletion request processing, in-flight withdrawal behavior, retention, and customer support ownership. Demonstrate an incident workflow for a misdirected notice.
- Confirm that review builds never emit real mail. Review logging, request capture, authentication, cookie scope, CSP, reverse proxies and cache behavior on the actual target host. Obtain separate explicit approval before connecting any live data.

Run the synthetic HTTP tests with `python -m pytest -q tests/test_order_mail_center.py`. The router is mounted only inside these tests.
