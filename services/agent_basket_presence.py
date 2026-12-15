"""The buyer's presence at a basket's money step (ADR-035 D7.1): the seam to the passkey or wallet sign-in.

THE RULE. No store limit is written or raised without a passkey or a wallet sign-in by the buyer. Holding the basket
link (the page token, its session, any Origin) never completes an approval or a re-approval: the agent always holds a
live link, and could call the page's actions server to server. The backend, not the page, enforces it.

`verifier()` returns the configured PresenceVerifier, or None. Today it is ALWAYS None: no rail's verifier exists yet,
so the start answers `buyer_presence_unavailable`, every approval and re-approval is refused with
`buyer_presence_required`, and nothing is written. Verifiers to come:
  - card_passkey: the card network's own passkey, run through the A2A rail provider (Evonet), which is the agentic
    token enabler for both networks: Visa Intelligent Commerce for a Visa card, Mastercard Agent Pay for a
    Mastercard. Pivota calls neither network itself. For the basket's approval, one instruction with a mandate per
    store; for a re-approval, a single-store instruction. Its proof is the broker's rule (the reusable VIC build,
    reused, never forked; the Mastercard path the same way): Pivota's own read of the rail saw the create journaled
    PENDING and later ACTIVE (`passkey_seen_at`); a create first seen ACTIVE never counts.
    A passkey Pivota or AgenPaz registers itself NEVER counts: there are no buyer accounts, so it would be enrolled
    through the basket link the agent also holds, and the agent could enrol its own. Only a passkey the network or
    the card's issuer bound to the card, outside our link, proves the buyer.
  - wallet_sign_in: Shop Pay / Link, the wallet's own sign-in for that purchase.
  - partner_signed (a SEAM ONLY, not built): a partner that owns the buyer's session signs the basket id, the line-set
    digest, each store's limit, the total and an expiry (AP2 style); the verifier checks it against the key
    registered for that partner. It needs its own ADR amendment, a migration widening the kind check
    (agent_product_basket_proofs.kind) and the owner's go.

THE CONTRACT a verifier keeps (routes/agent_product_baskets.py relies on it):
  start(scope)                 create the provider-side step for EXACTLY `scope` (the instruction and its mandates)
                               and answer Challenge(presence_ref, kind, step), where `step` is what the page needs to
                               hand the buyer to the provider (never a card number or a secret); Refused(reason) when
                               nothing was created; None when unknown (the page may ask again).
  confirm(scope, presence_ref) Verified(presence_ref, kind) ONLY when Pivota's own read of the provider shows that
                               `presence_ref` was created by start() for this same scope (basket, store, every limit,
                               merchant and the window) and its passkey or sign-in completed. Anything else:
                               Refused(reason). Never trusts a flag the page or the agent sends.
The ledger (agent_product_basket_proofs) then keeps each proof single-use: a reference is a primary key, so it can
back one approval or one re-approval, never a second.

The placing driver opens a store's purchase only under the instruction its limit's proof names
(services/agent_basket_placing.StorePlacer.open receives it).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, Union

#: The kinds migration 327 admits (agent_product_basket_proofs.kind). `partner_signed` is not one of them.
KINDS = ("card_passkey", "wallet_sign_in")


@dataclass(frozen=True)
class Scope:
    """What the buyer confirms. store_no 0: the basket's one approval (every store's limit); 1-5: that store's own
    re-approval (`limits` then has that one store)."""

    basket_id: str
    agent_id: str
    store_no: int
    limits: Mapping[int, int]
    merchants: Mapping[int, str]
    total_minor: int
    window_seconds: int
    line_set_digest: Optional[str] = None
    display_hash: Optional[str] = None


@dataclass(frozen=True)
class Challenge:
    presence_ref: str
    kind: str
    step: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Verified:
    presence_ref: str
    kind: str


@dataclass(frozen=True)
class Refused:
    reason: str


StartResult = Optional[Union[Challenge, Refused]]
ConfirmResult = Optional[Union[Verified, Refused]]


class PresenceVerifier(Protocol):
    async def start(self, scope: Scope) -> StartResult: ...

    async def confirm(self, scope: Scope, presence_ref: str) -> ConfirmResult: ...


def verifier() -> Optional[PresenceVerifier]:
    """The configured verifier. None until a rail's verifier exists (see the module docstring)."""
    return None
