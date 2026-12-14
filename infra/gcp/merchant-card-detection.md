# Merchant card detection

This optional fallback belongs only on the merchant purchasability Cloud Run job on crawl egress. Leave it disabled on web, payment workers and general crawlers.

Build infra/gcp/Dockerfile.merchant-render with the repository as context, BASE_IMAGE set to the matching backend build and COMMIT_SHA set to the Git revision. Enable MERCHANT_RENDER_CARD_CHECK=1 on the sweep. Disable by removing that variable. The image requires the headless shell and the separate Playwright installation. Test with a disposable checkout and no buyer in a job without database credentials before promotion.

The US probe requires a trusted cart-link merchant and a verified checkout with unresolved payment terms. It reuses the fetched page in a fresh browser, without buyer input or any payment interaction. The check can leave an abandoned checkout. Visible card branding and the three editable Shopify PCI fields supply evidence that a card form is offered. No inference is made about an issuer, authorization, payment completion, eligibility of other products or success at another address. Hosted fields on another provider, a consent prompt or a checkout that needs an address can return unknown.

Monitor the worker evidence age, unknowns, positive count, duration, breaker trips and memory. Never promote unknowns based on names of payment gateways. The sweep retains its existing expiry, pacing, negative evidence, blocking and budget rules. The separate protocol and cart-link checks and final live item verification still apply.
