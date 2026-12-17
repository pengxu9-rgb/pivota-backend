"""The partner terms an agent's portal owner accepts before its production purchases open (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md, section 3a (Peng 12-17: "yes, build it with a
placeholder version").

THE CURRENT VERSION is AGENT_PARTNER_TERMS_VERSION (read per call), default PLACEHOLDER_VERSION. Its text is TEXTS[version],
kept in this file, so a version always names exactly one text and the SHA-256 recorded with an acceptance is the hash
of what the page showed. A version with no text here is not offered (the go-live terms route answers 503).

A PLACEHOLDER (any version starting "placeholder-") NEVER satisfies the production check: there the fifth check
answers `terms_placeholder` until Peng supplies the real text and version (added to TEXTS, then the env set). Accepting
a placeholder is still recorded, so the flow can be tried end to end; it opens nothing in production. The sandbox has
no terms check (nothing is charged there).

A NEW VERSION (or edited text) means earlier acceptances no longer count: the check answers `terms_not_accepted`, and
an approved production agent drops back to not_ready (an `unapproved` / `terms_changed` event, with a notice).
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Dict, Optional

VERSION_ENV = "AGENT_PARTNER_TERMS_VERSION"
PLACEHOLDER_PREFIX = "placeholder-"
PLACEHOLDER_VERSION = "placeholder-2026-12-17"

PLACEHOLDER_TEXT = """PLACEHOLDER: these are not Pivota's partner terms.

Pivota has not published its partner terms for agents yet. This text stands in for them so the acceptance step can be
built and tried. Accepting it is recorded, but it does not open live purchases. When the real terms are published,
the account owner is asked to accept them here.
"""

#: The first real partner terms (Peng 12-17, via the controller: "no fees for now, use option A", Carvanaut Limited,
#: Hong Kong law). Byte-identical to reports/partner_terms_2026_12_17_final.txt (81 lines, one final newline): never
#: reflow, strip or edit it; tests/test_agent_partner_terms_text.py pins its SHA-256. In force once
#: AGENT_PARTNER_TERMS_VERSION=2026-12-17 is set (its own go); the code's default stays the placeholder.
TERMS_2026_12_17_VERSION = "2026-12-17"
TERMS_2026_12_17 = """PIVOTA PARTNER TERMS (version 2026-12-17)

These terms are between Carvanaut Limited, which operates Pivota and AgenPaz ("Pivota", "we"), and the organization that
operates the agent registered to this account ("Partner", "you"). By accepting them, you confirm that you may bind
that organization. They apply to every agent and API key on this account when it uses Pivota in production,
including the AgenPaz checkout.

1. What you get
You may use Pivota's tools to search products, read live product details, prepare purchases and send buyers to
checkout on behalf of your users. We may change, limit or end any tool. Where we can, we tell you before an end or
change that affects you.

2. The buyer decides every purchase
- Start a purchase only when your user asked for it.
- Every payment is confirmed by the buyer on an AgenPaz page with a passkey or wallet sign-in. Never confirm for the
  buyer, and never automate, hide, frame over, auto-fill or alter that page.
- Show the buyer the AgenPaz page as we provide it. Where we ask you to open it in the buyer's browser rather than
  inside your app, do so.
- An agent's "yes" is never a payment confirmation.

3. Show what the store says
- Show prices, variants, stock and delivery details as our tools return them. The live read from the store decides;
  older information must not be shown as current.
- Let the buyer choose the variant.
- Make clear that the store is the seller. Do not present Pivota, AgenPaz or yourself as the seller.

4. Keys and buyer identity
- Keep your API keys and signing keys secret. You are responsible for all use made with them. Rotate a key at once if
  it may be exposed, and tell us within 24 hours of any suspected compromise.
- The buyer tokens you sign must identify a real buyer in a real, current session in your app. Publish their public
  keys only at the key-list address you registered with us.

5. Buyer data
- Send us only what a purchase needs. We do not keep buyers' email addresses or phone numbers beyond what the
  purchase itself needs, and we delete them on our published schedule.
- You handle your own users' data under your own privacy notice and the law that applies to you. You need your
  users' consent before you send us their data, and you tell us which consent version they accepted.

6. Catalog results from third parties
Some search results come from third-party catalogs, such as Shopify's. Use them only to help a buyer shop in the
conversation in which they were returned:
- keep them no longer than the cache times we give you;
- keep the tracking and click IDs that come with them;
- do not store them, index them, resell them, or use them to train or improve any model.

7. What you must not do
- Copy our results to build a catalog, index or dataset.
- Train or improve machine-learning models with them.
- Resell or share access with anyone else.
- Get around exclusions, blocks, limits or buyer confirmation, or try to.
- Load-test or probe our systems without our written consent.
- Buy, or help others buy, anything unlawful, or use Pivota for fraud.

8. Limits, suspension and ending
- We may set or change limits on orders and spending, and we may suspend or end your access at any time, including
  automatically, to protect buyers, stores or our systems, or if these terms are broken.
- Where it is safe to do so, we tell you why.
- You may stop using Pivota at any time. Sections 4 to 7, 10 and 11 continue after access ends.

9. Orders and after-sales
- A purchase is a contract between the buyer and the store. Payments are processed by our payment partners.
- Refunds, returns and delivery problems go through the after-sales tools we provide or the store's own channels.
- Pass on buyer complaints you receive about an order to us promptly.

10. Fees
No fees are charged to the Partner under this version. Fees, if any, will be agreed in writing or in a later version
of these terms.

11. No warranties; limits on liability
- Pivota is provided "as is". We do not promise that any store, product, price or delivery will be available or
  correct, or that the service will run without interruption.
- To the extent the law allows, neither side is liable for indirect or consequential loss. Each side's total
  liability under these terms is limited to the greater of the fees paid under them in the 12 months before the claim
  or USD 100.
- None of this limits liability that cannot be limited by law.

12. Changes and law
- We may publish new versions of these terms. A new version applies once you accept it. Production purchases pause
  for your agents until you do.
- These terms are governed by the laws of the Hong Kong Special Administrative Region, and the courts of Hong Kong
  have exclusive jurisdiction.
"""

#: Every offered version and its exact text. A new version is added here, never edited in place: a change of text is a
#: new version.
TEXTS: Dict[str, str] = {PLACEHOLDER_VERSION: PLACEHOLDER_TEXT, TERMS_2026_12_17_VERSION: TERMS_2026_12_17}


@dataclass(frozen=True)
class Terms:
    version: str
    text: str
    text_sha256: str

    @property
    def placeholder(self) -> bool:
        return is_placeholder(self.version)


def is_placeholder(version: str) -> bool:
    return str(version or "").startswith(PLACEHOLDER_PREFIX)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current() -> Optional[Terms]:
    """The terms in force, or None when the configured version has no text here (nothing is offered)."""
    version = (os.getenv(VERSION_ENV) or "").strip() or PLACEHOLDER_VERSION
    text = TEXTS.get(version)
    if text is None:
        return None
    return Terms(version=version, text=text, text_sha256=sha256(text))
