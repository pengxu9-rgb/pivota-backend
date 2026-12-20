# Internal guest order mail pilot

All checkout traffic stays direct by default. This is a private operator enrollment path for test purchases. It creates no new client or agent API. It neither sends consent emails nor changes the public approval UI. No production activation is part of this change.

## Explicit buyer decision

Use a separately authenticated pilot session. Verify control of the destination independently, then present the specific store, purchase, masked destination, direct option and the following notice before payment approval. Keep separate evidence of the buyer's decision and verification. If the buyer wants direct merchant mail, do not enroll. A card approval or consent to general purchase terms alone never supplies this permission.

> Use a private Pivota address for this guest order? Pivota will store the store's messages securely and send notices from Pivota to your verified email. Original emails and links are not forwarded. Contact pilot support for originals, returns or lookup. You can choose direct store emails instead.

> 这笔订单可以使用 Pivota 专属邮箱。Pivota 会加密保存商家邮件，只向你已验证的邮箱发送 Pivota 通知。原件和链接不会自动转发。如需原件、查单或退货，请联系试点客服。你也可以选择由商家直接向你的邮箱发送邮件。

No merchant HTML, attachments, private links or order alias are included in the notice. The support team needs a protected, audited recovery process for originals and for sharing the order contact with the verified buyer. The pilot must exclude any flow requiring immediate access to account codes or links. Payment confirmation has no shipment status or contact details.

## Controls

1. Verify [the mail service prerequisites](order-mail-service.md), staff access, buyer consent, merchant field usage, controlled mailbox delivery, access to originals, lookup and returns. Confirm the partner's review card reflects the merchant's actual final contact. A matching request echo alone cannot prove that. Keep the policy empty until the specific merchant and product path pass all checks. Exclude account, subscription, wallet, loyalty, billing-linked, challenge and unknown paths.
2. Apply the manual 337 and 338 migrations in order through the approved release process. All worker versions must understand the marker before enrollment. Never roll back to code ignoring the marker while a marked purchase is outstanding. Both gates below default off. A selected route remains selected if the flags change.
3. Configure the same ORDER_MAIL_DOMAIN and ORDER_MAIL_KEY as the worker. ORDER_MAIL_PILOT_POLICY permits exactly one tested merchant, seller, product, app and currency and a list of internal owner hashes. The following is synthetic.

```json
{
  "flow": "tested_shopify_guest_one_time",
  "final_contact_checked": true,
  "app": "pilot_app",
  "owners": ["internal_owner_hash"],
  "merchant": "shop.invalid",
  "seller": "test_seller",
  "product": "shopify_live:v1:sf.100:123",
  "currency": "USD",
  "sender": "orders@shop.invalid",
  "support": "help@shop.invalid"
}
```

4. ORDER_MAIL_CHECKOUT_ENABLED=1 permits existing marked purchases to use the configured pilot under the payment worker's own existing guards. ORDER_MAIL_ENROLL_ENABLED=1 independently allows the restricted operator job to record verified pilot decisions. Never put either flag on an unreviewed merchant. A fresh worker heartbeat is required at enrollment, checkout and final contact verification. It does not guarantee that a real message will arrive.
5. A privileged operator can run `python -m jobs.order_mail_enroll` with a protected JSON record on stdin. Supply the rail purchase ID in purchase, app ID in app, agent user reference hash in owner, exact merchant host in merchant, verified_destination, separate opaque verified_record and consent_record references, consent_at as Unix seconds and choice equal to notice-v1. Record references must come from a trusted review, never a buyer or agent request. The job trusts the operator to have reviewed those records. No secret or address belongs in argv, environment dumps, logs or the PR. Enrollment is allowed for an unclaimed opened or needs_payment_method row only, before a token or order, within 30 minutes of the decision. The operator should keep the private pilot purchase from advancing until enrollment is confirmed. If a worker already claimed it, enrollment fails without changing the existing direct purchase. Do not retry a payment to enroll.
6. Stop new enrollment by disabling only the enrollment flag. Keep existing inbox handling running. Revocation of a route or loss of the checkout policy pauses a marked pre-submission purchase. It cannot fall back to the buyer address. A missing or different email in the confirmation card takes the existing cancellation path. Mixed submission signals or an uncertain cancellation remain held. Existing pending writes and post-submission reads retain their own reconciliation rules even during a mail outage.

## Offline verification

Use a disposable database. Run `python -m pytest -q tests/test_order_mail_service.py tests/test_order_mail_checkout.py`. No browser, merchant, payment provider or mail provider network calls are made. The checkout fixture exercises the token transport and real write-ahead paths with intercepted partner responses. Seller admission is stubbed and seller changes are exercised explicitly. This cannot establish how a real merchant treats the email address.
