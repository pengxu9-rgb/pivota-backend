"""Placing a basket's stores under its one approval (ADR-035 D7, phase B2): the seam to the payment side.

The placing driver (jobs/agent_product_basket_place.py) moves each approved store through its purchase; this module is
the one place that talks to the purchase and payment code for it. `placer()` returns the configured StorePlacer, or
None. Today it is ALWAYS None: no production placer exists yet, so nothing is opened, drawn or charged, and the driver
only expires what can no longer be placed.

A production placer waits on three things (see the shared basket build notes and ADR-035 amendment 2):
  1. the A2A/VIC provider's answers: several Visa mandates on one authorization, one per store (its cap, merchant and
     end time), each draw naming its mandate; revoke cancels the instruction;
  2. a purchase that carries several lines of one store (ADR-035 D1: only once the rail's quote names every line;
     today every purchase is one line). Until then a store can only carry one line;
  3. the reusable VIC token build (draw single/reusable, revoke), owned by another session: reused, never forked.

THE CONTRACT a placer keeps (the driver relies on it):
  open(basket, store, proof)
                          open the store's purchase under the store's own limit and ONLY under the instruction its
                          `proof` names (agent_product_basket_proofs: the buyer's passkey or wallet sign-in the
                          presence verifier confirmed, ADR-035 D7.1), idempotent on the store's
                          `idempotency_key` (a lost answer opens nothing new). Opened(purchase_id), or
                          Refused(reason) when NOTHING was opened (the store leaves the basket, uncharged), or None
                          when the outcome is unknown (the driver asks again next run).
  outcome(basket, store)  where the store's purchase stands. Placed(); Failed(reason) (nothing charged, or charged and
                          refunded by the purchase's own path); OverLimit(asked_minor): the store's checkout total is
                          above its limit and NOTHING was charged (M4: the store pauses for the buyer's own approval);
                          None while it is still going.
  release(basket)         make sure nothing more can be drawn under the basket's authorization (revoke). Idempotent.
                          True once released; the basket finishes only after it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, Union


@dataclass(frozen=True)
class Opened:
    purchase_id: str


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Placed:
    pass


@dataclass(frozen=True)
class Failed:
    reason: str


@dataclass(frozen=True)
class OverLimit:
    asked_minor: int


OpenResult = Optional[Union[Opened, Refused]]
Outcome = Optional[Union[Placed, Failed, OverLimit]]


class StorePlacer(Protocol):
    async def open(self, basket: Mapping[str, Any], store: Mapping[str, Any],
                   proof: Mapping[str, Any]) -> OpenResult: ...

    async def outcome(self, basket: Mapping[str, Any], store: Mapping[str, Any]) -> Outcome: ...

    async def release(self, basket: Mapping[str, Any]) -> bool: ...


def placer() -> Optional[StorePlacer]:
    """The configured placer. None until a production placer exists (see the module docstring)."""
    return None
