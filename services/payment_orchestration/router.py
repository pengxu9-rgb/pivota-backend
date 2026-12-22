"""Which payment rail a new purchase goes to (payment orchestration P2c).

Two rails place merchant orders for a buyer (executor `rail_managed`): Reap, and the A2A token rail.
This module decides between them for ONE create request, before anything is written and before any
rail is called. It reads configuration and its arguments only: no database, no rail, no clock. The
route (routes/agent_commerce_purchases.py) reads the worker's heartbeat, passes it in, and acts on
the answer.

── THE RULES ────────────────────────────────────────────────────────────────────────────────

1. HARD FILTERS for the A2A rail, each a named reason when it fails:
     a2a_rail_disabled        the rail's client is off (A2A_RAIL_ENABLED) or creating is off
                              (A2A_RAIL_CREATE_ENABLED)
     agent_not_in_pilot       the calling agent is not on A2A_RAIL_PILOT_AGENT_IDS
     a2a_worker_unavailable   no worker tick has started within 15 minutes (the route reads the
                              worker's heartbeat, db/a2a_rail_ledger.worker_is_alive, for a pilot
                              agent only): a purchase opened now would never advance, expire or have
                              its contact purged. After the pilot check, so an agent outside the pilot
                              is told that, not that the worker is down (the route never reads the
                              heartbeat for it and passes False)
     item_source_unsupported  the rail takes a merchant cart link only (`item_source=cart_link`)
     offer_code_unsupported   the rail has no field for the buyer's offer code
     merchant_not_proven      Unless an AgenPaz product link passed guest-card admission and merchant veto checks,
                              while the run condition is off for A2A, (merchant, market) is not
                              on A2A_RAIL_MERCHANTS, the hand-kept list of merchants where a live order was
                              proven. While PARTNER_AGENT_RUN_CONDITION_RAILS names `a2a`, the list is not
                              read: the rail takes any merchant that publishes an agentic checkout (a fresh
                              stored UCP or ACP fact, no open challenge or block), the provider's own
                              requirement (owner decision 2026-12-11: the provider confirmed the rail
                              works on any store that supports UCP). Every other filter still applies,
                              and so does the create's own Tier B verdict
     currency_unsupported     the shown currency is not the currency of a market switched on for the
                              rail (a2a_markets.enabled_currencies, `A2A_RAIL_MARKETS`: USD only by
                              default; the rail's amount has no currency field)
     currency_unmeasured      the shown currency's market is switched on, but the rail's token step was never
                              measured to read that currency (it is neither USD nor in
                              a2a_rail.TOKEN_CURRENCY_FIELD): the worker would mint nothing for it
                              (`token_currency_unmeasured`), so the rail is not taken. With no choice the
                              request goes to Reap, as for a market that is off.
     currency_market_mismatch the shown currency is not the market's own (a2a_markets.currency_for): a CA
                              purchase shown in USD never takes the rail
     amount_limit_unset       A2A_RAIL_MAX_TOTAL_MINOR is SET but names no usable cap ("lots", "USD:0"): what
                              was meant cannot be told, so no rail. Unset or blank is no cap, not this.
     agent_run_condition_unmet  only while PARTNER_AGENT_RUN_CONDITION_RAILS names `a2a`: the merchant
                              does not meet ADR-030 D11's run condition for this rail's checkout agent
                              (no fresh stored "publishes an agentic checkout" fact, or an open
                              challenge or block on this rail). The route reads both records
                              (services/payment_orchestration/agent_run_condition.py) only for a request
                              that passes every filter above, and passes the answer in
   The amount itself is checked by the route once OUR catalog has priced the item (`amount_ok`),
   because the price is never the caller's. THE CAP IS OPTIONAL (the owner's decision: the buyer approves the
   amount and the card issuer authorises it, so the target is no cap of ours). `amount_ok` always refuses a
   number that cannot be a price (not a positive whole amount, or over AMOUNT_SANITY_MAX_MINOR) or a currency
   whose market is not on. While A2A_RAIL_MAX_TOTAL_MINOR is set, its per-currency cap still applies on top
   (`USD:3000,SGD:4000`; a currency with no entry is refused); unset or blank, there is none. Removing the
   value is the owner's flip.
2. AN EXPLICIT CHOICE WINS, and is never silently changed. `payment_preference.rail` = "a2a" on a
   request the A2A rail cannot take is REFUSED with that rail's reason, not sent to Reap; "reap" goes
   to Reap, whose route applies its own gates.
3. NO CHOICE: the A2A rail when it passes every filter, else Reap. Every rail not taken is recorded
   with its reason (`dropped`), so the purchase can say why it is where it is.
4. NO FALLBACK AFTER ROUTING. A request routed to the A2A rail that the A2A create then refuses (pricing, the
   Tier B verdict, the cap, the buyer's details) is refused with that reason, never retried on Reap.
5. NO FAILOVER AFTER THE FIRST WRITE. This runs once, before the purchase exists. Once a purchase is
   opened on a rail it stays there: it finishes or fails visibly, and a new purchase is a new
   request. A retried request with the same idempotency key replays the ORIGINAL purchase on its
   original rail, whatever this module would answer today (the route checks the key first).
6. THE SHOP PAY RAIL (ADR-036) IS TAKEN ON AN EXPLICIT CHOICE ONLY. It is never a candidate when no rail is
   chosen, so the no-choice rule above is unchanged and a decision without a choice never lists it in `dropped`.
   `payment_preference.rail` = "shop_pay" is taken when every filter passes, else REFUSED with the filter's name:
     shop_pay_rail_disabled       the rail (SHOP_PAY_RAIL_ENABLED) or creating on it (SHOP_PAY_RAIL_CREATE_ENABLED)
                                  is off
     agent_not_in_pilot           the calling agent is not on SHOP_PAY_RAIL_PILOT_AGENT_IDS
     shop_pay_worker_unavailable  the rail's worker has not ticked recently (the route's read)
     item_source_unsupported      the rail completes a Shopify store's cart (`item_source=cart_link`) only
     offer_code_unsupported       v1 sends no offer code
     market_unsupported           the market is not on SHOP_PAY_RAIL_MARKETS (the US only by default)
     currency_market_mismatch     the shown currency is not the market's own
     merchant_not_in_pilot        SHOP_PAY_RAIL_MERCHANTS is set and does not name the store. Unset or empty is
                                  no fence: a store qualifies when its own checkout offers Shop Pay, which the
                                  rail reads, not this module.
   Rule 6 changes no decision between Reap and A2A, so POLICY_VERSION is unchanged.
7. A STATED PAYMENT METHOD NARROWS THE CHOICE (`method_rails`, from payment_programs, the one table of which partner
   takes which card or wallet; dark: PAYMENT_METHOD_CHOICE_ENABLED). Only rails that take the method are asked, in the
   order set for it, each under its own filters above. An explicit choice of a rail that does not take it, or no rail
   left, is REFUSED as `payment_method_not_available`. Stating a wallet that is a rail of its own is the explicit
   choice of rule 6. No method stated: rules 1 to 6, unchanged. Recorded as `<policy>_method`.

Everything is off by default: with no configuration every request goes to Reap, exactly as before.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Optional, Sequence, Set, Tuple

from services.payment_orchestration import a2a_markets, a2a_rail, magento_acceptance, payment_programs

logger = logging.getLogger(__name__)

PAYMENT_ORCHESTRATOR_ENABLED_ENV = "PAYMENT_ORCHESTRATOR_ENABLED"
A2A_RAIL_CREATE_ENABLED_ENV = "A2A_RAIL_CREATE_ENABLED"
A2A_RAIL_PILOT_AGENT_IDS_ENV = "A2A_RAIL_PILOT_AGENT_IDS"
A2A_RAIL_MERCHANTS_ENV = "A2A_RAIL_MERCHANTS"
#: OPTIONAL per-currency cap (THE RULES, 1): unset or blank is no cap of ours.
A2A_RAIL_MAX_TOTAL_MINOR_ENV = "A2A_RAIL_MAX_TOTAL_MINOR"
#: The rails whose checkout agent must meet ADR-030 D11's run condition: a comma-separated list of
#: names from RAILS (`a2a`, `reap`, `reap,a2a`). Unset or empty: no rail, and nothing is read.
PARTNER_AGENT_RUN_CONDITION_RAILS_ENV = "PARTNER_AGENT_RUN_CONDITION_RAILS"

RAILS = ("reap", "a2a", "shop_pay")
#: The rails whose orders a PARTNER's checkout agent places (executor `rail_managed`): the ones ADR-030 D11's run
#: condition and the per-merchant blocks are about. The Shop Pay rail has no partner
#: agent (Pivota completes the store's checkout), so it is not one.
PARTNER_AGENT_RAILS = ("reap", "a2a")

SHOP_PAY_RAIL_ENABLED_ENV = "SHOP_PAY_RAIL_ENABLED"
SHOP_PAY_RAIL_CREATE_ENABLED_ENV = "SHOP_PAY_RAIL_CREATE_ENABLED"
SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV = "SHOP_PAY_RAIL_PILOT_AGENT_IDS"
SHOP_PAY_RAIL_MARKETS_ENV = "SHOP_PAY_RAIL_MARKETS"
SHOP_PAY_RAIL_MERCHANTS_ENV = "SHOP_PAY_RAIL_MERCHANTS"
#: The owner's decision (ADR-036 D6): the US first.
SHOP_PAY_DEFAULT_MARKETS = frozenset({"US"})
#: The name of THE RULES above. It is stored with every decision (`decision_record`), so a decision made
#: under a later rule set can be told from one made under this one. Change it when a rule changes.
POLICY_VERSION = "env_v1"
#: The same rules plus `agent_run_condition_unmet`: the name stored while the token rail's run
#: condition is enforced (`policy_version`).
POLICY_VERSION_RUN_CONDITION = "env_v2"
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def _on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in _TRUTHY


def is_enabled() -> bool:
    """The rail-neutral create route. Off: it answers 404 to everything, and callers keep using
    the Reap route directly."""
    return _on(PAYMENT_ORCHESTRATOR_ENABLED_ENV)


def _csv(name: str) -> FrozenSet[str]:
    return frozenset(p.strip() for p in (os.getenv(name) or "").split(",") if p.strip())


def env_pilot_agents() -> FrozenSet[str]:
    """A2A_RAIL_PILOT_AGENT_IDS alone: the emergency override, which admits an agent whatever its 333 row says."""
    return _csv(A2A_RAIL_PILOT_AGENT_IDS_ENV)


def pilot_agents() -> FrozenSet[str]:
    """A2A_RAIL_PILOT_AGENT_IDS (the emergency override, read per call) and the production agents approved in
    migration 333's table (purchase_access: a snapshot, empty while AGENT_PURCHASE_ACCESS_READ_ENABLED is off)."""
    from services.payment_orchestration import purchase_access

    return env_pilot_agents() | purchase_access.approved_agents("production")


#: The setting's raw values already warned about, so a misspelt value is logged once per process,
#: and again only when the value changes.
_RUN_CONDITION_WARNED: Set[str] = set()


def run_condition_rails() -> FrozenSet[str]:
    """The rails on PARTNER_AGENT_RUN_CONDITION_RAILS. An entry that is not a rail name is ignored
    (it enforces nothing), never widened to every rail, and logged as a WARNING: a misspelt list
    (`reap;a2a`, `reap a2a`, `a2a-rail`) would otherwise leave the filter silently off."""
    names = frozenset(name.lower() for name in _csv(PARTNER_AGENT_RUN_CONDITION_RAILS_ENV))
    rails = names & frozenset(PARTNER_AGENT_RAILS)
    unknown = names - rails
    if unknown:
        raw = os.getenv(PARTNER_AGENT_RUN_CONDITION_RAILS_ENV) or ""
        if raw not in _RUN_CONDITION_WARNED:
            _RUN_CONDITION_WARNED.add(raw)
            logger.warning(
                "router: %s has %d entr%s that %s not a rail name (rails are %s, comma-separated); "
                "enforced on: %s", PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, len(unknown),
                "y" if len(unknown) == 1 else "ies", "is" if len(unknown) == 1 else "are",
                ",".join(PARTNER_AGENT_RAILS), ",".join(sorted(rails)) or "no rail")
    return rails


def run_condition_enforced(rail: str) -> bool:
    return rail in run_condition_rails()


def policy_version() -> str:
    """The rule set in force now: `env_v2` while the token rail's run condition is enforced, else
    `env_v1`. The Reap route's own filter is not a routing rule and does not change it."""
    return POLICY_VERSION_RUN_CONDITION if run_condition_enforced("a2a") else POLICY_VERSION


def proven_merchants() -> FrozenSet[Tuple[str, str]]:
    """(canonical domain, MARKET) pairs, from `domain:MARKET` entries, the domain folded by the one
    merchant-host canonicaliser (`www.` removed), as the route folds the request's. A malformed entry
    is ignored (it proves nothing), never widened."""
    from services.tierb_cart_link_merchants import canonical_merchant_domain

    out = set()
    for entry in _csv(A2A_RAIL_MERCHANTS_ENV):
        domain, sep, market = entry.rpartition(":")
        market = market.strip().upper()
        if not (sep and len(market) == 2 and market.isascii() and market.isalpha()):
            continue
        try:
            out.add((canonical_merchant_domain(domain.strip()), market))
        except ValueError:
            continue
    return frozenset(out)


#: NOT A SPENDING LIMIT: a bound against a broken number only, far above any real price in any market's currency,
#: in its minor units (yen and won are whole units): USD 10,000,000.00, JPY / KRW 1,000,000,000.
AMOUNT_SANITY_MAX_MINOR = 10 ** 9

_CAP_RE = re.compile(r"^([A-Z]{3}):([1-9][0-9]{0,11})$")


def cap_set() -> bool:
    """Whether A2A_RAIL_MAX_TOTAL_MINOR is set to anything but blank: then its caps apply (`max_total_minor`)."""
    return bool((os.getenv(A2A_RAIL_MAX_TOTAL_MINOR_ENV) or "").strip())


def max_total_minor() -> Dict[str, int]:
    """Currency -> cap in minor units, from `CUR:amount` entries. Malformed entries are ignored."""
    caps: Dict[str, int] = {}
    for entry in _csv(A2A_RAIL_MAX_TOTAL_MINOR_ENV):
        match = _CAP_RE.match(entry.replace(" ", "").upper())
        if match:
            caps[match[1]] = int(match[2])
    return caps


def amount_ok(total_minor: int, currency: str) -> bool:
    """True when `total_minor` is a positive whole amount in minor units, at most AMOUNT_SANITY_MAX_MINOR, in the
    currency of a market switched on (a2a_markets.enabled_currencies), and, only while A2A_RAIL_MAX_TOTAL_MINOR is
    set, within its cap for that currency (none for the currency: False). Unset: no spending cap of ours."""
    code = str(currency or "").upper()
    if not (type(total_minor) is int and 0 < total_minor <= AMOUNT_SANITY_MAX_MINOR
            and code in a2a_markets.enabled_currencies()):
        return False
    if not cap_set():
        return True
    cap = max_total_minor().get(code)
    return cap is not None and total_minor <= cap


@dataclass(frozen=True)
class RailChoice:
    """The decision. `rail` is None only when an explicit choice was refused (`refusal`)."""

    rail: Optional[str]
    #: Who decided: "buyer_selected_rail" (an explicit choice) or "orchestrator_selected_rail".
    basis: str
    #: Every rail not taken, with the named reason it was not.
    dropped: Dict[str, str] = field(default_factory=dict)
    #: For an explicit choice that cannot be honoured: the reason, and nothing was routed.
    refusal: Optional[str] = None
    #: The stated payment method the choice was narrowed by (rule 7), set by the route. The A2A and Reap rails store it on
    #: the purchase's own row; a wallet that is a rail of its own is said by the rail.
    stated_method: Optional[str] = None


def decision_record(choice: RailChoice, *, market_country: str) -> Dict[str, object]:
    """What the purchase ledger stores for a decision made here (db/agent_purchase_ledger.py, the
    parent's `routing_plan`): who decided, every rail not taken with its named reason, the rule set, and
    the buyer's market. The market is here because the A2A rail's own row keeps none, and "which rail,
    for which merchant, in which market" is the question a routing decision is later judged by.
    The keys are `ensure_reap_parent` / `ensure_a2a_parent`'s keyword arguments.

    NOT DURABLE. The parent row is written after the purchase commits, best-effort, and the first write
    wins: when a heal or the backfill writes it first, the plan says `basis="backfill"` and this record
    is lost. It is evidence for a report, never a fact a later decision may depend on.

    A choice narrowed by a stated payment method is a rule set of its own (`env_v1_method`). The method itself is on
    the purchase's own row (`stated_payment_method`), written with it."""
    return {
        "basis": choice.basis, "dropped": dict(choice.dropped),
        "policy": policy_version() + ("_method" if choice.stated_method else ""),
        "market": str(market_country or "").upper(),
    }


def a2a_create_dials_on() -> bool:
    """Both of the rail's create dials. The route reads the worker's heartbeat only when they are on."""
    return a2a_rail.is_enabled() and _on(A2A_RAIL_CREATE_ENABLED_ENV)


def a2a_unavailable_reason(
    *, agent_id: str, merchant_domain: str, market_country: str, item_source: str, currency: str,
    worker_alive: bool, has_offer_code: bool = False, agent_may_run: bool = True, guest_card_allowed: bool = False,
) -> Optional[str]:
    """None when the A2A rail may take this request (before pricing); else the named reason.
    `agent_may_run` is the route's run-condition read (True when it did not read: the filter is off,
    or an earlier reason answers first)."""
    if not a2a_create_dials_on():
        return "a2a_rail_disabled"
    if str(agent_id or "") not in pilot_agents():
        return "agent_not_in_pilot"
    if worker_alive is not True:
        return "a2a_worker_unavailable"
    if item_source != "cart_link":
        return "item_source_unsupported"
    if has_offer_code:
        return "offer_code_unsupported"
    # Guest-card links enforce merchant blocks independently. Otherwise, with
    # the run condition on for this rail, that stored fact decides (`agent_run_condition_unmet`, below).
    if guest_card_allowed is not True and not run_condition_enforced("a2a") and (
            (str(merchant_domain or "").lower(), str(market_country or "").upper()) not in proven_merchants()):
        return "merchant_not_proven"
    if str(currency or "").upper() not in a2a_markets.enabled_currencies():
        return "currency_unsupported"
    if str(currency).upper() != "USD" and str(currency).upper() not in a2a_rail.TOKEN_CURRENCY_FIELD:
        # The market is on, but the rail's token step was never measured to read this currency
        # (a2a_rail.TOKEN_CURRENCY_FIELD): the worker would refuse it only after the purchase was opened, a card
        # bound and perhaps the buyer's choice awaited. Dropped here instead, before anything is written.
        return "currency_unmeasured"
    if a2a_markets.currency_for(market_country) != str(currency or "").upper():
        return "currency_market_mismatch"
    if cap_set() and not max_total_minor():
        return "amount_limit_unset"
    if agent_may_run is not True and (guest_card_allowed or run_condition_enforced("a2a")):
        return "agent_run_condition_unmet"
    return None


def shop_pay_create_dials_on() -> bool:
    """Both of the Shop Pay rail's create dials. The route reads its worker's heartbeat only when they are on."""
    return _on(SHOP_PAY_RAIL_ENABLED_ENV) and _on(SHOP_PAY_RAIL_CREATE_ENABLED_ENV)


def shop_pay_pilot_agents() -> FrozenSet[str]:
    return _csv(SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV)


def shop_pay_markets() -> FrozenSet[str]:
    """The markets switched on for the Shop Pay rail: SHOP_PAY_RAIL_MARKETS, two-letter codes; unset or with no
    well-formed code, the US only. A malformed entry is ignored, never widened."""
    raw = (os.getenv(SHOP_PAY_RAIL_MARKETS_ENV) or "").strip()
    if not raw:
        return SHOP_PAY_DEFAULT_MARKETS
    codes = frozenset(c.upper() for c in _csv(SHOP_PAY_RAIL_MARKETS_ENV)
                      if len(c) == 2 and c.isascii() and c.isalpha())
    return codes or SHOP_PAY_DEFAULT_MARKETS


def shop_pay_merchants() -> FrozenSet[str]:
    """The optional pilot fence: canonical store domains (`www.` removed). Empty is no fence."""
    from services.tierb_cart_link_merchants import canonical_merchant_domain

    out = set()
    for entry in _csv(SHOP_PAY_RAIL_MERCHANTS_ENV):
        try:
            out.add(canonical_merchant_domain(entry))
        except ValueError:
            continue
    return frozenset(out)


def canonical_shop_pay_merchant(value: Any) -> Optional[str]:
    """The fence's key for a store domain: canonical (lower case, `www.` removed), so `www.store.com` and
    `store.com` are one store (L2). None for a domain that cannot be read: it is in no fence."""
    from services.tierb_cart_link_merchants import canonical_merchant_domain

    try:
        return canonical_merchant_domain(value) or None
    except (ValueError, TypeError, AttributeError):
        return None


def shop_pay_unavailable_reason(
    *, agent_id: str, merchant_domain: str, market_country: str, item_source: str, currency: str,
    worker_alive: bool, has_offer_code: bool = False,
) -> Optional[str]:
    """None when the Shop Pay rail may take this explicitly chosen request; else the named reason (rule 6)."""
    if not shop_pay_create_dials_on():
        return "shop_pay_rail_disabled"
    if str(agent_id or "") not in shop_pay_pilot_agents():
        return "agent_not_in_pilot"
    if worker_alive is not True:
        return "shop_pay_worker_unavailable"
    if item_source != "cart_link":
        return "item_source_unsupported"
    if has_offer_code:
        return "offer_code_unsupported"
    market = str(market_country or "").upper()
    if market not in shop_pay_markets():
        return "market_unsupported"
    if a2a_markets.currency_for(market) != str(currency or "").upper():
        return "currency_market_mismatch"
    fence = shop_pay_merchants()
    if fence and canonical_shop_pay_merchant(merchant_domain) not in fence:
        return "merchant_not_in_pilot"
    return None


def choose_rail(
    *, agent_id: str, merchant_domain: str, market_country: str, item_source: str, currency: str,
    worker_alive: bool, has_offer_code: bool = False, preferred: Optional[str] = None,
    agent_may_run: bool = True, shop_pay_worker_alive: bool = False,
    magento_refusals: Optional[Dict[str, str]] = None, guest_card_allowed: bool = False,
    method_rails: Optional[Sequence[str]] = None,
) -> RailChoice:
    """See the module docstring. `merchant_domain` is the canonical merchant (lower case, no `www.`),
    `currency` the one the buyer was shown, `worker_alive` the A2A worker's heartbeat, `agent_may_run` the
    run-condition read and `shop_pay_worker_alive` the Shop Pay worker's heartbeat (the route's reads).
    `method_rails`: the rails that take the stated payment method, in the order to ask them
    (payment_programs.rails_for); None when none was stated, and then nothing below differs from before it existed.
    A rail outside it is never taken, not even on an explicit choice."""
    if method_rails is not None and preferred is not None and preferred not in method_rails:
        return RailChoice(rail=None, basis="buyer_selected_rail", refusal=payment_programs.NOT_AVAILABLE)
    if preferred == "shop_pay":
        reason = shop_pay_unavailable_reason(
            agent_id=agent_id, merchant_domain=merchant_domain, market_country=market_country,
            item_source=item_source, currency=currency, worker_alive=shop_pay_worker_alive,
            has_offer_code=has_offer_code)
        if reason is not None:
            return RailChoice(rail=None, basis="buyer_selected_rail", refusal=reason)
        return RailChoice(rail="shop_pay", basis="buyer_selected_rail",
                          dropped={"reap": "not_selected", "a2a": "not_selected"})
    if item_source == magento_acceptance.ITEM_SOURCE:
        # Neither partner can resume this Magento API cart. In particular an
        # explicit Reap preference must never hit its legacy variant fallback.
        # Partner rails only: rule 6 keeps the Shop Pay rail out of `dropped`.
        dropped = {rail: (magento_refusals or {}).get(rail) or "merchant_program_acceptance_unverified"
                   for rail in PARTNER_AGENT_RAILS}
        basis = "buyer_selected_rail" if preferred else "orchestrator_selected_rail"
        return RailChoice(rail=None, basis=basis, dropped=dropped,
                          refusal=dropped.get(preferred, "magento_partner_checkout_unavailable"))
    a2a_reason = a2a_unavailable_reason(
        agent_id=agent_id, merchant_domain=merchant_domain, market_country=market_country, item_source=item_source,
        currency=currency, worker_alive=worker_alive, has_offer_code=has_offer_code, agent_may_run=agent_may_run,
        guest_card_allowed=guest_card_allowed)
    if preferred == "a2a":
        if a2a_reason is not None:
            return RailChoice(rail=None, basis="buyer_selected_rail", refusal=a2a_reason)
        return RailChoice(rail="a2a", basis="buyer_selected_rail", dropped={"reap": "not_selected"})
    if preferred == "reap":
        return RailChoice(rail="reap", basis="buyer_selected_rail", dropped={"a2a": "not_selected"})
    if method_rails is not None:
        return _first_for_method([r for r in method_rails if r in PARTNER_AGENT_RAILS], a2a_reason)
    if a2a_reason is None:
        return RailChoice(rail="a2a", basis="orchestrator_selected_rail", dropped={"reap": "a2a_preferred"})
    return RailChoice(rail="reap", basis="orchestrator_selected_rail", dropped={"a2a": a2a_reason})


def _first_for_method(rails: Sequence[str], a2a_reason: Optional[str]) -> RailChoice:
    """The first of `rails` that may take the request. Reap has no filter here (its own route refuses). None of them:
    refused by name, never sent to a rail that does not take the method. Rule 6: only partner rails are in `dropped`."""
    dropped = {rail: "payment_method_unsupported" for rail in PARTNER_AGENT_RAILS if rail not in rails}
    for at, rail in enumerate(rails):
        if rail == "a2a" and a2a_reason is not None:
            dropped[rail] = a2a_reason
            continue
        dropped.update({later: f"{rail}_preferred" for later in rails[at + 1:]})
        return RailChoice(rail=rail, basis="orchestrator_selected_rail", dropped=dropped)
    return RailChoice(rail=None, basis="orchestrator_selected_rail", dropped=dropped,
                      refusal=payment_programs.NOT_AVAILABLE)
